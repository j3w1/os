"""Pod 0.22's list read and route read, parsed strictly: what every OS reader of Pod shares.

`pod status --all --json` (schema `pod-objectives/v1`) lists every open objective on this host with
its repository, worktree, branch, Run, pull request, target and unaccepted assignments; an objective
whose log Pod cannot read is listed as exactly {objective, repository, problem}. Pod 0.23.10 adds
`browser_scope` to each unaccepted assignment. Existing CE readers still receive three-tuples.
Pod 0.23.27 adds paired `assignment_records` and `events` lists to each readable row. Pod 0.23.39
adds optional top-level `coordinator_refusals` (bounded list of objects), and Pod 0.23.45 adds
optional top-level `waits` (bounded list of `{objective, type, value, at}` objects referencing
listed objectives); Pod 0.23.86 (pod#499) adds each wait's `repository`, read with and without it, and any other
field is ignored: the wait still counts; both optional lists are accepted independently while `objectives()` keeps
returning `list[Row]` (attaching validated `Wait` tuples to `Row.waits`, or `None` for an
objective whose own waits are unreadable or ambiguous).
OS asks Pod for nothing. Pure: no CE imports and no I/O; the caller runs Pod and passes its exit code and
output. Anything this module cannot read with certainty raises Problem with one code, and absence
from the list never means closed. `routes` reads `pod config --json` the same way (see below).
"""
from __future__ import annotations

import dataclasses
import datetime
import json
import math
import os
import pathlib
import re
import stat
import unicodedata

SCHEMA = 'pod-objectives/v1'
OBJECTIVE_LOG_SCHEMA = 'pod-objective-jsonl/v1'
OBJECTIVE_ENTRY_KINDS = frozenset({'objective', 'criterion', 'assignment', 'fact', 'effect'})
LIMIT = 2 * 1024 * 1024
ROWS = 4096
#: Pod 0.23.39 (pod#406) adds optional top-level coordinator_refusals; Pod 0.23.45 (pod#419) adds optional waits.
_LIST_KEYS = (
    {'schema', 'objectives'},
    {'schema', 'objectives', 'coordinator_refusals'},
    {'schema', 'objectives', 'waits'},
    {'schema', 'objectives', 'coordinator_refusals', 'waits'},
)
FIELDS = ('objective', 'repository', 'worktree', 'branch', 'run', 'pr', 'target', 'opened', 'unaccepted')
PROBLEM_FIELDS = ('objective', 'repository', 'problem')
WAIT_FIELDS = ('objective', 'type', 'value', 'at')
_WAIT_FIELDS = frozenset(WAIT_FIELDS)
WAIT_TYPES = frozenset({'release', 'owner', 'designer', 'issue', 'parked'})
_WAIT_VALUE_LIMIT = 120
_WAIT_REJECT_CATEGORIES = frozenset({'Cc', 'Cf', 'Cs'})
BROWSER_SCOPES = frozenset({'none', 'readonly', 'full'})
_UNACCEPTED_BASE_FIELDS = frozenset({'assignment', 'task', 'dispatch'})
_UNACCEPTED_SCOPED_FIELDS = frozenset({'assignment', 'task', 'dispatch', 'browser_scope'})
NAME = re.compile(r'[a-z0-9][a-z0-9._-]{0,79}\Z')               # Pod's objective and log-directory names
SLUG = re.compile(r'[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}\Z')
RUN = re.compile(r'run_[A-Za-z0-9_-]{1,96}\Z')
CODE = re.compile(r'[a-z][a-z0-9_]{0,63}\Z')
_SKIPPED_ROUTE = re.compile(r'[a-z][a-z0-9_-]{0,39}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[a-z][a-z0-9_-]{0,31}\Z')
_MAX_ROUTE_SKIPS = 32
INSTANCE_UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z', re.I)
FOLDER_NAMESPACE = re.compile(r'folder-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\Z')
_LOG_ENTRY_AT = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z')


class Problem(ValueError):
    """Pod's list could not be read with certainty; `code` says why and the text carries it."""

    def __init__(self, code, message):
        super().__init__(code + ': ' + message)
        self.code = code


def _unique(pairs):
    """An object with one value per key; JSON's last-key-wins is never a fact OS relies on."""
    value = {}
    for name, item in pairs:
        if name in value:
            raise ValueError('duplicate key ' + str(name)[:80])
        value[name] = item
    return value


_INT_MAX_DIGITS = 32
_OVERSIZED_INT_TAG = '<oversized-int>'


def _bounded_int(token: str):
    """Parse an ordinary JSON integer, replacing oversized tokens with a small per-token JSON-safe unusable value."""
    digits = token[1:] if token.startswith('-') else token
    if len(digits) > _INT_MAX_DIGITS:
        return [_OVERSIZED_INT_TAG]
    return int(token)


def loads(raw, *, parse_int=None):
    """Pod's JSON output, refusing duplicate keys at every depth (ValueError), so two conflicting bindings
    (a schema, a pull request) can never both be read as one."""
    return json.loads(raw, object_pairs_hook=_unique, parse_int=parse_int)


def successful_status(rc, raw):
    """A bounded, successful Pod detail read with no duplicate JSON keys or unbounded integer parsing."""
    if rc != 0 or not isinstance(raw, (bytes, str)) or len(raw) > LIMIT:
        return None
    try:
        value = loads(raw, parse_int=_bounded_int)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def valid_status_decisions(detail) -> bool:
    """Check Pod's single-objective decision fields when present."""
    if not isinstance(detail, dict):
        return False
    pending = detail.get('pending_decisions', [])
    decisions = detail.get('decisions', [])
    if not isinstance(pending, list) or len(pending) > 1 or not isinstance(decisions, list):
        return False
    for point in pending:
        if (not isinstance(point, dict) or 'kind' not in point
                or not set(point) <= {'kind', 'recommendation', 'failed_reviews'}
                or point['kind'] != 'review_cap'):
            return False
        if 'recommendation' in point:
            recommendation = point['recommendation']
            if (not isinstance(recommendation, str) or not 1 <= len(recommendation) <= 600
                    or recommendation != recommendation.strip()):
                return False
        if 'failed_reviews' in point:
            failures = point['failed_reviews']
            if (not isinstance(failures, list) or not 1 <= len(failures) <= 64
                    or not all(isinstance(ref, str) and 1 <= len(ref) <= 200 and ref.strip() and ref.isprintable()
                               for ref in failures)
                    or len(set(failures)) != len(failures)):
                return False
    for decision in decisions:
        if not isinstance(decision, dict):
            return False
        if decision.get('by') == 'person':
            if (set(decision) != {'by', 'text', 'words'}
                    or not isinstance(decision['text'], str) or len(decision['text']) > 600
                    or not isinstance(decision['words'], str) or len(decision['words']) > 1000
                    or not decision['words'].strip()):
                return False
        elif (set(decision) != {'by', 'kind', 'window', 'superseded'} or decision['by'] != 'delegated'
              or decision['kind'] not in ('one-more-round', 'split', 'scope', 'park')
              or type(decision['superseded']) is not bool or not _valid_decision_window(decision['window'])):
            return False
    return True


def _valid_decision_window(window) -> bool:
    limits = {'id': 200, 'started_at': 64, 'start_words': 1000}
    if (not isinstance(window, dict) or window.keys() != limits.keys()
            or not all(isinstance(window[key], str) and 1 <= len(window[key]) <= limit
                       for key, limit in limits.items())
            or window['id'] != window['id'].lstrip()
            or not window['started_at'].strip()):
        return False
    # Pod may truncate verified values when it projects older records into status.
    if ((len(window['id']) < limits['id'] and window['id'] != window['id'].rstrip())
            or (len(window['start_words']) < limits['start_words'] and not window['start_words'].strip())):
        return False
    try:
        for key in limits:
            window[key].encode('utf-8')
        started = window['started_at']
        return len(started) == limits['started_at'] or datetime.datetime.fromisoformat(started).tzinfo is not None
    except ValueError:
        return False


@dataclasses.dataclass(frozen=True)
class Wait:
    """One validated structured wait from `pod status --all --json`."""
    objective: str
    type: str
    value: str
    at: int | float


@dataclasses.dataclass(frozen=True)
class Row:
    """One listed objective. A row with `problem` names only its objective and Pod's repository key."""
    objective: str
    repository: str
    worktree: str | None = None
    branch: str | None = None
    run: str | None = None
    pr: int | None = None
    target: str | None = None
    opened: str | None = None
    unaccepted: tuple = ()
    problem: str | None = None
    assignment_records: tuple | None = dataclasses.field(default=None, repr=False, compare=False)
    events: tuple | None = dataclasses.field(default=None, repr=False, compare=False)
    waits: tuple[Wait, ...] | None = dataclasses.field(default=(), repr=False, compare=False)


def key(repository: str) -> str:
    """Pod's log-directory key for a GitHub `owner/name` (its gitio.repository rule)."""
    return re.sub(r'[^a-z0-9._-]', '-', repository.lower().replace('/', '--'))


def _text(value, limit=256):
    return isinstance(value, str) and 0 < len(value) <= limit and not any(ord(ch) < 32 for ch in value)


def _row(value) -> Row:
    if not isinstance(value, dict):
        raise Problem('pod_row_malformed', 'Pod listed an objective that is not an object.')
    if set(value) == set(PROBLEM_FIELDS):
        if (not isinstance(value['objective'], str) or not NAME.fullmatch(value['objective'])
                or not isinstance(value['repository'], str) or not NAME.fullmatch(value['repository'])
                or not isinstance(value['problem'], str) or not CODE.fullmatch(value['problem'])):
            raise Problem('pod_row_malformed', 'Pod listed an unreadable objective log in a shape OS cannot read.')
        return Row(objective=value['objective'], repository=value['repository'], problem=value['problem'])
    fields = set(FIELDS)
    if set(value) not in (fields, fields | {'assignment_records', 'events'}):
        raise Problem('pod_row_malformed', 'Pod listed an objective with other fields than ' + SCHEMA + ' names.')
    pending = value['unaccepted']
    if (not isinstance(value['objective'], str) or not NAME.fullmatch(value['objective'])
            or not isinstance(value['repository'], str)
            or not (SLUG.fullmatch(value['repository']) or NAME.fullmatch(value['repository']))
            or not _text(value['worktree'], 4096) or not value['worktree'].startswith('/')
            or not (value['branch'] is None or _text(value['branch']))
            or not (value['run'] is None or isinstance(value['run'], str) and RUN.fullmatch(value['run']))
            or not (value['pr'] is None or type(value['pr']) is int and 1 <= value['pr'] <= 2**53)
            or not _text(value['target']) or not _text(value['opened'], 64)
            or not isinstance(pending, list) or len(pending) > 256
            or any(not isinstance(item, dict)
                   or set(item) not in (_UNACCEPTED_BASE_FIELDS, _UNACCEPTED_SCOPED_FIELDS)
                   or not _text(item['assignment'], 80)
                   or any(item[name] is not None and not _text(item[name], 128) for name in ('task', 'dispatch'))
                   or ('browser_scope' in item
                       and (not isinstance(item['browser_scope'], str)
                            or item['browser_scope'] not in BROWSER_SCOPES))
                   for item in pending)):
        raise Problem('pod_row_malformed', 'Pod listed objective ' + str(value.get('objective'))[:80]
                      + ' with a field OS cannot read.')
    records, events = value.get('assignment_records'), value.get('events')
    # The assignment detail is optional for inventory callers. Workboard treats absent or
    # unreadable detail as unavailable, including on older Pod versions.
    records_ok = (isinstance(records, list) and len(records) <= ROWS
                  and isinstance(events, list) and len(events) <= ROWS
                  and all(isinstance(event, dict) and event.get('kind') == 'merged'
                          and _bounded_epoch(event.get('at')) and isinstance(event.get('detail'), str)
                          for event in events))
    return Row(**{name: value[name] for name in FIELDS if name != 'unaccepted'},
               unaccepted=tuple((item['assignment'], item['task'], item['dispatch']) for item in pending),
               assignment_records=tuple(records) if records_ok else None,
               events=tuple(events) if records_ok else None)


def _wait_value(value) -> bool:
    """Match Pod 0.23.45 wait value rules: non-empty <=120 chars, no whitespace or Unicode Cc/Cf/Cs."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= _WAIT_VALUE_LIMIT
        and value.splitlines() == [value]
        and not any(ch.isspace() or unicodedata.category(ch) in _WAIT_REJECT_CATEGORIES for ch in value)
    )


def _wait(value, readable) -> tuple[Wait, list]:
    """One wait and the listed (repository key, objective) it can belong to: one, or several when Pod names none."""
    if not isinstance(value, dict):
        raise Problem('pod_wait_malformed', 'Pod listed a wait that is not an object.')
    if not _WAIT_FIELDS <= set(value):
        raise Problem('pod_wait_malformed', 'Pod listed a wait without a field that ' + SCHEMA + ' names.')
    objective = value['objective']
    if not isinstance(objective, str) or not NAME.fullmatch(objective):
        raise Problem('pod_wait_malformed', 'Pod listed a wait for an unlisted or invalid objective.')
    owners = [identity for identity in readable if identity[1] == objective]
    if 'repository' in value:
        repository = value['repository']
        # The same two forms as in a row: `owner/name`, or the log-directory name of a folder job.
        if not isinstance(repository, str) or not (SLUG.fullmatch(repository) or NAME.fullmatch(repository)):
            raise Problem('pod_wait_malformed', 'Pod listed a wait with an invalid repository.')
        owners = [identity for identity in owners if identity[0] == key(repository)]
    if not owners:
        raise Problem('pod_wait_malformed', 'Pod listed a wait for an unlisted or invalid objective.')
    wait_type = value['type']
    if not isinstance(wait_type, str) or wait_type not in WAIT_TYPES:
        raise Problem('pod_wait_malformed', 'Pod listed a wait with an unknown type.')
    if not _wait_value(value['value']):
        raise Problem('pod_wait_malformed', 'Pod listed a wait with an invalid value.')
    if not _bounded_epoch(value['at']):
        raise Problem('pod_wait_malformed', 'Pod listed a wait with an invalid timestamp.')
    return Wait(objective=objective, type=wait_type, value=value['value'], at=value['at']), owners


def objectives(rc, out) -> list[Row]:
    """Every row of one `pod status --all --json` answer (its exit code and standard output), or Problem."""
    if rc is None:
        raise Problem('pod_unavailable', 'Pod did not answer the list read.')
    if not isinstance(out, (bytes, str)) or len(out) > LIMIT:
        raise Problem('pod_report_unreadable', 'Pod\'s list is missing or larger than OS reads.')
    try:
        value = loads(out)
    except (ValueError, RecursionError):
        value = None
    if rc == 127 and value == {'status': 'unavailable', 'blocker': 'pod_executable_missing'}:
        raise Problem('pod_executable_missing', 'The Pod launcher is not installed for j3w1.')
    if rc == 126:
        raise Problem('pod_launcher_blocked', 'The Pod launcher could not be executed.')
    refused = value.get('refused') if isinstance(value, dict) and set(value) == {'refused'} else None
    if rc == 2 and isinstance(refused, dict) and isinstance(refused.get('code'), str) and CODE.fullmatch(refused['code']):
        raise Problem('pod_refused:' + refused['code'], 'Pod refused the list read.')
    if rc != 0:
        raise Problem('pod_unavailable', 'Pod ended the list read with exit ' + str(rc) + '.')
    if not isinstance(value, dict):
        raise Problem('pod_report_unreadable', 'Pod\'s list is not one JSON object.')
    if value.get('schema') != SCHEMA or set(value) not in _LIST_KEYS:
        raise Problem('pod_schema_mismatch', 'Pod\'s list is not ' + SCHEMA + '.')
    refusals = value.get('coordinator_refusals', [])
    if not isinstance(refusals, list) or len(refusals) > ROWS or not all(isinstance(r, dict) for r in refusals):
        raise Problem('pod_report_unreadable', 'Pod\'s list holds no bounded list of coordinator refusals.')
    if not isinstance(value['objectives'], list) or len(value['objectives']) > ROWS:
        raise Problem('pod_report_unreadable', 'Pod\'s list holds no bounded list of objectives.')
    waits = value.get('waits', [])
    if not isinstance(waits, list) or len(waits) > ROWS:
        raise Problem('pod_report_unreadable', 'Pod\'s list holds no bounded list of waits.')
    rows, seen = {}, set()
    for item in value['objectives']:
        row = _row(item)
        identity = (key(row.repository) if row.problem is None else row.repository, row.objective)
        if identity in seen:
            raise Problem('pod_row_malformed', 'Pod listed objective ' + row.objective + ' twice in one repository.')
        seen.add(identity)
        rows[identity] = row
    readable = [identity for identity, row in rows.items() if row.problem is None]
    # Pod lists no waits of a log it cannot read, and before 0.23.86 a wait names no repository. That leaves the waits
    # of these objectives unknown, and of no other (#1304: one shared name had held every coordinator).
    broken = {row.objective for row in rows.values() if row.problem is not None}
    unknown = {identity for identity in rows if identity[1] in broken}
    owned = {}
    for wait, owners in [_wait(item, readable) for item in waits]:
        if len(owners) != 1:
            unknown.update(owners)
        for identity in owners:
            owned.setdefault(identity, []).append(wait)
    unknown |= {identity for identity, items in owned.items() if len({(w.type, w.value) for w in items}) != len(items)}
    return [dataclasses.replace(row, waits=None if identity in unknown else tuple(owned.get(identity, ())))
            for identity, row in rows.items()]


def _in(row: Row, repository: str) -> bool:
    return row.repository in (repository, key(repository))


def listed(rows, repository) -> list[Row]:
    """Every open objective of `repository`, or Problem. Pod lists open objectives only, so an empty answer says
    none is open there. A problem row in the repository is never absence: the unreadable log may be an open one."""
    if not isinstance(repository, str) or not SLUG.fullmatch(repository):
        raise Problem('pod_repository_mismatch', 'OS names no GitHub owner/name repository to look up.')
    if any(_in(row, repository) and row.problem for row in rows):
        raise Problem('pod_log_unreadable', 'Pod cannot read an objective log of ' + repository + '.')
    return [row for row in rows if _in(row, repository)]


ASSIGNMENT_ID = re.compile(r'a[1-9][0-9]*\Z')
_REFUSED_VOID = 'void (refused)'
_VOID_STATES = ('void', _REFUSED_VOID)
_ASSIGNMENT_LINE = re.compile(
    r'(a[1-9][0-9]*) (implement|review|investigate)(?: \(follows a[1-9][0-9]*\))? '
    r'(running|finished, not accepted|not read|start unknown|void(?: \(refused\))?|'
    r'idle, no report \(next: pod accept \1 --refused\|--discarded\)|'
    r'accepted \((?:integrated|read|discarded), (?:succeeded|failed|unknown)\)): (.*)'
)
_ACCEPTED_STATE = re.compile(r'accepted \((integrated|read|discarded), (succeeded|failed|unknown)\)\Z')
_ROLE_NAMES = {'implement': 'implementer', 'review': 'reviewer', 'investigate': 'scout'}
_ACTIVE_STATES = frozenset({'running', 'finished, not accepted', 'not read', 'idle, no report'})
_PARTIAL_UNAVAILABLE_PREFIX = 'pod_assignment_unavailable:'


def _assignment_route(value, *, reason_limit=200):
    """Validate one Pod assignment_records route object, returning (ok, parsed_or_none)."""
    if value is None:
        return True, None
    if not isinstance(value, dict):
        return False, None
    keys = set(value)
    if (not {'agent', 'model', 'effort'} <= keys
            or not keys <= {'agent', 'model', 'effort', 'fallback_tag', 'fallback_reason'}):
        return False, None
    import om_agents
    agent, model, effort = value['agent'], value['model'], value['effort']
    if (not _text(agent, 40) or not om_agents.is_agent(agent)
            or not _text(model, 100) or not (effort is None or _text(effort, 32))):
        return False, None
    parsed = {'agent': om_agents.normalize(agent), 'model': model, 'effort': effort}
    for name, limit in (('fallback_tag', 64), ('fallback_reason', reason_limit)):
        if name in value and value[name] is not None:
            if not _text(value[name], limit):
                return False, None
            parsed[name] = value[name]
    return True, parsed


def _assignment_route_skips(value):
    """Read Pod 0.23.40's optional display evidence without invalidating the launch record."""
    if not isinstance(value, list) or len(value) > _MAX_ROUTE_SKIPS:
        return None
    parsed = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {'route', 'code', 'detail'}:
            return None
        route, code, detail = item['route'], item['code'], item['detail']
        if (not isinstance(route, str) or not _SKIPPED_ROUTE.fullmatch(route)
                or not isinstance(code, str) or not CODE.fullmatch(code)
                or not _text(detail, 200) or not detail.strip() or not detail.isprintable()):
            return None
        parsed.append({'route': route, 'code': code, 'detail': detail})
    return parsed


def _bounded_epoch(value):
    """Validate a bounded epoch timestamp (seconds) before any float conversion or math.isfinite call."""
    if type(value) is int:
        return 0 < value < 10**11
    return type(value) is float and math.isfinite(value) and 0 < value < 10**11


def _assignment_dispatched_at(events):
    """Return (ok, dispatched_at) from Pod assignment_records[].events; fail closed on missing, malformed, or duplicate times."""
    if not isinstance(events, list) or len(events) > 256:
        return False, None
    dispatched = []
    for event in events:
        if not isinstance(event, dict):
            return False, None
        if event.get('kind') == 'dispatched':
            at = event.get('at')
            if not _bounded_epoch(at):
                return False, None
            dispatched.append(at)
    if len(dispatched) != 1:
        return False, None
    return True, dispatched[0]


@dataclasses.dataclass(frozen=True)
class AssignmentEvidence:
    """Per-assignment typed outcome from one exact `pod status --objective --local --json` payload."""
    state: str   # 'positive', 'absent', 'missing', 'unavailable'
    reason: str = ''


@dataclasses.dataclass(frozen=True)
class AssignmentRead:
    """Private typed outcome of parsing one exact `pod status --objective --local --json` payload."""
    ok: bool
    roles: dict
    reason: str = ''
    evidence: dict = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class AssignmentChronology:
    """One verified assignment's dated Pod chronology from a batch inventory row.

    Installed Pod 0.23.34 exposes `dispatched` (confirmed Orca dispatch) and `accepted`
    (coordinator result acceptance), not separate worker execution start or finish timestamps.
    """
    assignment: str
    role: str
    dispatched_at: int | float | None = None
    accepted_at: int | float | None = None
    decision: str | None = None
    outcome: str | None = None
    active: bool = False


@dataclasses.dataclass(frozen=True)
class ChronologyRead:
    """Typed outcome of reading verifiable dated chronology from one open Pod inventory row."""
    ok: bool
    assignments: tuple[AssignmentChronology, ...] = ()
    merged_at: tuple[int | float, ...] = ()
    reason: str = ''
    reviews: dict = dataclasses.field(default_factory=dict)


def unavailable_assignments_from_reason(reason: str) -> frozenset[str]:
    """Decode per-assignment unavailable IDs carried through a partial-unavailable read reason."""
    if not isinstance(reason, str) or not reason.startswith(_PARTIAL_UNAVAILABLE_PREFIX):
        return frozenset()
    parts = reason[len(_PARTIAL_UNAVAILABLE_PREFIX):].split(',')
    if not parts or any(not ASSIGNMENT_ID.fullmatch(part) for part in parts):
        return frozenset()
    return frozenset(parts)


def _valid_provider_refusal(rec, expected_task, expected_dispatch):
    """Validate Pod 0.23.36's provider_refusal object on a voided assignment record."""
    refusal = rec.get('refusal')
    if not isinstance(refusal, dict) or refusal.get('kind') != 'provider_refusal':
        return False
    task, dispatch, why = refusal.get('task'), refusal.get('dispatch'), refusal.get('why')
    # Pod preserves the optional explanation verbatim. Only its type matters here.
    if not (_text(task, 128) and _text(dispatch, 128) and (why is None or isinstance(why, str))):
        return False
    if rec.get('task') is not None and task != rec['task']:
        return False
    if rec.get('dispatch') is not None and dispatch != rec['dispatch']:
        return False
    if expected_task is not None and task != expected_task:
        return False
    if expected_dispatch is not None and dispatch != expected_dispatch:
        return False
    return True


def _review_refusal_hop(record, records_by_id, summaries, prior_tasks, prior_dispatches):
    """Bind a live review's hop to a settled refusal in the same Pod fold."""
    link = record.get('refusal_of')
    if not isinstance(link, dict) or set(link) != {'assignment', 'task', 'dispatch'}:
        return False
    prior = link['assignment']
    if not isinstance(prior, str) or prior == record['assignment']:
        return False
    source = records_by_id.get(prior, ())
    if len(source) != 1:
        return False
    source = source[0]
    summary = summaries.get(prior)
    return (
        summary is not None and summary['state'] in _VOID_STATES and source.get('void') is True
        and source.get('role') == record.get('role') == 'review'
        and source.get('profile') == record.get('profile')
        and _text(link['task'], 128) and _text(link['dispatch'], 128)
        and _valid_provider_refusal(source, link['task'], link['dispatch'])
        and _assignment_dispatched_at(source.get('events'))[0]
        and _validate_record_consistency(source, summary, prior_tasks.get(prior), prior_dispatches.get(prior))[0]
    )


def _validate_record_consistency(rec, summary, expected_task, expected_dispatch):
    """Validate bidirectional same-fold consistency between one typed record and its summary line."""
    if summary is None:
        return False, 'record_without_summary'
    role_name = rec.get('role')
    if not isinstance(role_name, str) or role_name not in _ROLE_NAMES or _ROLE_NAMES[role_name] != summary['role']:
        return False, 'record_role_invalid'
    if 'task' in rec and rec['task'] is not None:
        if (not isinstance(rec['task'], str) or not rec['task']
                or (expected_task is not None and rec['task'] != expected_task)):
            return False, 'record_task_mismatch'
    if 'dispatch' in rec and rec['dispatch'] is not None:
        if (not isinstance(rec['dispatch'], str) or not rec['dispatch']
                or (expected_dispatch is not None and rec['dispatch'] != expected_dispatch)):
            return False, 'record_dispatch_mismatch'
    if ('void' in rec and type(rec['void']) is not bool
            or 'accepted' in rec and rec['accepted'] is not None and type(rec['accepted']) is not bool):
        return False, 'record_flag_invalid'
    raw_events = rec.get('events') if 'events' in rec else None
    events_valid = (
        isinstance(raw_events, list) and len(raw_events) <= 256
        and all(isinstance(ev, dict) for ev in raw_events)
    )
    dict_events = raw_events if events_valid else []
    has_void_event = any(ev.get('kind') in ('void', 'voided') for ev in dict_events)
    accepted_events = [ev for ev in dict_events if ev.get('kind') == 'accepted']
    has_accepted_event = bool(accepted_events)
    has_dispatched_event = any(ev.get('kind') == 'dispatched' for ev in dict_events)
    rec_void = rec.get('void') is True or has_void_event
    rec_accepted_flag = rec.get('accepted') is True
    if ((rec_void and (rec_accepted_flag or has_accepted_event))
            or (rec.get('void') is False and has_void_event)
            or (rec.get('accepted') is False and has_accepted_event)
            or (rec_accepted_flag and not has_accepted_event)):
        return False, 'record_state_contradiction'
    text_state = summary['state']
    if not events_valid:
        return False, 'record_events_invalid'
    if text_state in _VOID_STATES:
        if not rec_void or has_accepted_event or rec_accepted_flag:
            return False, 'record_state_contradiction'
        if text_state == _REFUSED_VOID or rec.get('effective_route') is not None:
            if not _valid_provider_refusal(rec, expected_task, expected_dispatch):
                return False, 'record_state_contradiction'
            if not has_dispatched_event:
                return False, 'record_dispatched_missing'
            if not _assignment_dispatched_at(dict_events)[0]:
                return False, 'record_events_invalid'
            if not _assignment_route(rec.get('effective_route'))[0]:
                return False, 'record_route_invalid'
        return True, 'void'
    accepted_match = _ACCEPTED_STATE.fullmatch(text_state)
    if accepted_match:
        if not has_accepted_event or rec_void or rec_accepted_flag:
            return False, 'record_state_contradiction'
        expected_detail = accepted_match.group(1) + ', ' + accepted_match.group(2)
        for ev in accepted_events:
            detail_text = ev.get('detail')
            if not isinstance(detail_text, str) or detail_text != expected_detail:
                return False, 'record_outcome_contradiction'
            if not _bounded_epoch(ev.get('at')):
                return False, 'record_events_invalid'
        if rec.get('effective_route') is not None:
            if not has_dispatched_event:
                return False, 'record_dispatched_missing'
            ev_ok, _ = _assignment_dispatched_at(dict_events)
            if not ev_ok:
                return False, 'record_events_invalid'
            eff_ok, _ = _assignment_route(rec['effective_route'])
            if not eff_ok:
                return False, 'record_route_invalid'
        elif has_dispatched_event and not _assignment_dispatched_at(dict_events)[0]:
            return False, 'record_events_invalid'
        return True, 'accepted'
    if text_state == 'start unknown':
        if rec_void or has_accepted_event or rec_accepted_flag:
            return False, 'record_state_contradiction'
        if has_dispatched_event or rec.get('dispatch') is not None or rec.get('effective_route') is not None:
            return False, 'record_start_unknown_contradiction'
        return True, 'start_unknown'
    if rec_void or has_accepted_event or rec_accepted_flag:
        return False, 'record_state_contradiction'
    if not has_dispatched_event:
        return False, 'record_dispatched_missing'
    return True, 'ok'


def assignment_roles_result(pod, detail) -> AssignmentRead:
    """Parse one exact Pod objective detail read with per-assignment positive/absent/missing/unavailable evidence."""
    if not isinstance(detail, dict):
        return AssignmentRead(ok=False, roles={}, reason='pod_detail_unavailable')
    if not valid_status_decisions(detail):
        return AssignmentRead(ok=False, roles={}, reason='pod_status_decisions_invalid')
    if any(detail.get(key) != getattr(pod, key) for key in ('objective', 'run', 'branch')):
        return AssignmentRead(ok=False, roles={}, reason='pod_detail_mismatch')
    pod_state = detail.get('state')
    if pod_state in ('closed', 'dropped'):
        reason = 'objective_' + pod_state
        closed_evidence = {
            row_a: AssignmentEvidence('absent', reason)
            for row_a, _row_t, _row_d in getattr(pod, 'unaccepted', ())
            if isinstance(row_a, str) and ASSIGNMENT_ID.fullmatch(row_a)
        }
        return AssignmentRead(ok=True, roles={}, reason=reason, evidence=closed_evidence)
    if pod_state != 'open':
        return AssignmentRead(ok=False, roles={}, reason='pod_detail_state_invalid')
    if 'assignments' not in detail:
        if ('assignment_records' in detail and isinstance(detail['assignment_records'], list)
                and len(detail['assignment_records']) == 0):
            assigned = []
        else:
            return AssignmentRead(ok=False, roles={}, reason='pod_assignments_invalid')
    else:
        assigned = detail['assignments']
        if not isinstance(assigned, list) or len(assigned) > ROWS:
            return AssignmentRead(ok=False, roles={}, reason='pod_assignments_invalid')
    roles = {}
    for value in assigned:
        match = (_ASSIGNMENT_LINE.fullmatch(value)
                 if isinstance(value, str) and len(value) <= 1024 else None)
        if not match:
            return AssignmentRead(ok=False, roles={}, reason='pod_assignments_malformed')
        assignment, role, state, title = match.groups()
        if assignment in roles:
            return AssignmentRead(ok=False, roles={}, reason='pod_assignments_duplicate')
        # Pod adds the next command to the idle state; the state itself is the part before it.
        roles[assignment] = {'role': _ROLE_NAMES[role], 'title': title, 'state': state.partition(' (next: ')[0]}

    return _assignment_roles_from_summaries(pod, roles, detail)


def batch_assignment_roles_result(pod: Row, repository: str) -> AssignmentRead:
    """Read Workboard labels and launch evidence from one exact open row of the batch inventory."""
    if (pod.problem or not _in(pod, repository) or not pod.branch or not pod.run):
        return AssignmentRead(ok=False, roles={}, reason='pod_detail_mismatch')
    if pod.assignment_records is None:
        return AssignmentRead(ok=False, roles={}, reason='pod_detail_unavailable')
    return _assignment_roles_from_summaries(
        pod, {}, {'assignment_records': list(pod.assignment_records)}, batch=True,
    )


def batch_objective_chronology(pod: Row, repository: str) -> ChronologyRead:
    """Read verifiable dated assignment and merge chronology from one exact open batch inventory row.

    Fails closed on missing, legacy, malformed, mismatched, duplicate or contradictory records.
    Never invents a start when `dispatched` is absent or voided.
    """
    if (not isinstance(pod, Row) or pod.problem
            or not isinstance(repository, str) or not (SLUG.fullmatch(repository) or NAME.fullmatch(repository))
            or not _in(pod, repository)
            or not isinstance(pod.run, str) or not RUN.fullmatch(pod.run)
            or not _text(pod.branch)):
        return ChronologyRead(ok=False, reason='pod_detail_mismatch')
    if pod.assignment_records is None or pod.events is None:
        return ChronologyRead(ok=False, reason='pod_detail_unavailable')
    if not isinstance(pod.events, (tuple, list)) or len(pod.events) > ROWS:
        return ChronologyRead(ok=False, reason='pod_events_invalid')
    merged_at = []
    for event in pod.events:
        if (not isinstance(event, dict) or event.get('kind') != 'merged'
                or not _bounded_epoch(event.get('at')) or not isinstance(event.get('detail'), str)):
            return ChronologyRead(ok=False, reason='pod_events_invalid')
        merged_at.append(event['at'])

    if not isinstance(pod.unaccepted, (tuple, list)) or len(pod.unaccepted) > 256:
        return ChronologyRead(ok=False, reason='pod_assignment_state_inconsistent')
    unaccepted_by_id = {}
    seen_tasks, seen_dispatches = set(), set()
    for item in pod.unaccepted:
        if not isinstance(item, tuple) or len(item) != 3:
            return ChronologyRead(ok=False, reason='pod_assignment_state_inconsistent')
        aid, task, dispatch = item
        if not isinstance(aid, str) or not ASSIGNMENT_ID.fullmatch(aid) or aid in unaccepted_by_id:
            return ChronologyRead(ok=False, reason='pod_assignment_state_inconsistent')
        if task is not None:
            if not isinstance(task, str) or not task or task in seen_tasks:
                return ChronologyRead(ok=False, reason='pod_assignment_state_inconsistent')
            seen_tasks.add(task)
        if dispatch is not None:
            if not isinstance(dispatch, str) or not dispatch or dispatch in seen_dispatches:
                return ChronologyRead(ok=False, reason='pod_assignment_state_inconsistent')
            seen_dispatches.add(dispatch)
        unaccepted_by_id[aid] = (task, dispatch)

    if not isinstance(pod.assignment_records, (tuple, list)) or len(pod.assignment_records) > ROWS:
        return ChronologyRead(ok=False, reason='pod_assignment_records_invalid')
    by_id = {}
    chronology = []
    reviews = {}
    for rec in pod.assignment_records:
        if not isinstance(rec, dict):
            return ChronologyRead(ok=False, reason='pod_assignment_records_invalid')
        aid = rec.get('assignment')
        if not isinstance(aid, str) or not ASSIGNMENT_ID.fullmatch(aid) or aid in by_id:
            return ChronologyRead(ok=False, reason='pod_assignment_records_invalid')
        by_id[aid] = rec
        role = rec.get('role')
        if not isinstance(role, str) or role not in _ROLE_NAMES:
            return ChronologyRead(ok=False, reason='pod_assignment_records_invalid')
        if type(rec.get('void')) is not bool:
            return ChronologyRead(ok=False, reason='pod_assignment_records_invalid')
        if 'accepted' in rec and rec['accepted'] is not None and type(rec['accepted']) is not bool:
            return ChronologyRead(ok=False, reason='pod_assignment_records_invalid')
        if 'requested_route' in rec and not _assignment_route(rec['requested_route'], reason_limit=1000)[0]:
            return ChronologyRead(ok=False, reason='pod_assignment_records_invalid')
        route_ok, route = _assignment_route(rec.get('effective_route'), reason_limit=1000)
        if not route_ok:
            return ChronologyRead(ok=False, reason='pod_assignment_records_invalid')
        events = rec.get('events')
        if (not isinstance(events, list) or len(events) > 256
                or any(not isinstance(ev, dict)
                       or ev.get('kind') not in ('dispatched', 'accepted', 'review_verdict')
                       or not _bounded_epoch(ev.get('at'))
                       or not isinstance(ev.get('detail'), str)
                       for ev in events)):
            return ChronologyRead(ok=False, reason='pod_assignment_records_invalid')
        for key_name in ('task', 'dispatch'):
            if key_name in rec and rec[key_name] is not None:
                if not isinstance(rec[key_name], str) or not rec[key_name]:
                    return ChronologyRead(ok=False, reason='pod_assignment_records_invalid')
        if aid in unaccepted_by_id:
            expected_task, expected_dispatch = unaccepted_by_id[aid]
            if (('task' in rec and rec['task'] != expected_task)
                    or ('dispatch' in rec and rec['dispatch'] != expected_dispatch)):
                return ChronologyRead(ok=False, reason='pod_assignment_state_inconsistent')

        dispatched = [ev for ev in events if ev['kind'] == 'dispatched']
        accepted = [ev for ev in events if ev['kind'] == 'accepted']
        if ((rec.get('accepted') is True and not accepted)
                or (rec.get('accepted') is False and accepted)):
            return ChronologyRead(ok=False, reason='pod_assignment_records_invalid')
        if rec['void'] is True:
            if aid in unaccepted_by_id or accepted or rec.get('effective_route') is not None:
                return ChronologyRead(ok=False, reason='pod_assignment_state_inconsistent')
            continue
        verdicts = [ev for ev in events if ev['kind'] == 'review_verdict']
        if role == 'review':
            reviews[aid] = {'route': route} if route else {}
        if aid in unaccepted_by_id:
            if accepted:
                return ChronologyRead(ok=False, reason='pod_assignment_state_inconsistent')
            expected_task, expected_dispatch = unaccepted_by_id[aid]
            if expected_task is None or expected_dispatch is None:
                if dispatched or rec.get('effective_route') is not None:
                    return ChronologyRead(ok=False, reason='pod_assignment_state_inconsistent')
                continue
            if len(dispatched) != 1:
                return ChronologyRead(ok=False, reason='pod_assignment_records_invalid')
            chronology.append(AssignmentChronology(
                assignment=aid, role=role, dispatched_at=dispatched[0]['at'], active=True,
            ))
            continue
        if len(accepted) != 1 or len(dispatched) > 1:
            return ChronologyRead(ok=False, reason='pod_assignment_state_inconsistent')
        match_acc = _ACCEPTED_STATE.fullmatch(f"accepted ({accepted[0]['detail']})")
        if not match_acc:
            return ChronologyRead(ok=False, reason='pod_assignment_records_invalid')
        dispatched_at = dispatched[0]['at'] if dispatched else None
        accepted_at = accepted[0]['at']
        if dispatched_at is not None and dispatched_at > accepted_at:
            return ChronologyRead(ok=False, reason='pod_assignment_records_invalid')
        if (role == 'review' and match_acc.groups() == ('read', 'succeeded') and len(verdicts) == 1
                and verdicts[0]['detail'] in ('pass', 'fail') and verdicts[0]['at'] >= accepted_at):
            reviews[aid].update(verdict=verdicts[0]['detail'], verdict_at=verdicts[0]['at'])
        chronology.append(AssignmentChronology(
            assignment=aid, role=role, dispatched_at=dispatched_at, accepted_at=accepted_at,
            decision=match_acc.group(1), outcome=match_acc.group(2), active=False,
        ))

    if any(aid not in by_id for aid in unaccepted_by_id):
        return ChronologyRead(ok=False, reason='pod_assignment_state_inconsistent')
    return ChronologyRead(ok=True, assignments=tuple(chronology), merged_at=tuple(merged_at),
                          reason='ok', reviews=reviews)


def _batch_assignment_summary(record, *, pending, task, dispatch):
    """The fields shown by Pod's local status summary, derived from a typed record in the same fold."""
    title, role, events = record.get('title'), record.get('role'), record.get('events')
    # Settled refused attempts have no unaccepted join. Consistency validation checks their IDs against the refusal.
    settled_routed_void = not pending and record.get('void') is True and record.get('effective_route') is not None
    if (not isinstance(title, str) or '\n' in title[:80]
            or not isinstance(role, str) or role not in _ROLE_NAMES or type(record.get('void')) is not bool
            or not isinstance(events, list) or len(events) > 256
            or any(not isinstance(ev, dict) or ev.get('kind') not in ('accepted', 'dispatched', 'review_verdict')
                   or not isinstance(ev.get('detail'), str) for ev in events)):
        return None
    if not settled_routed_void and any(
        key in record and record[key] != value for key, value in (('task', task), ('dispatch', dispatch))
    ):
        return None
    accepted = [ev for ev in events if ev['kind'] == 'accepted']
    if pending:
        if record['void'] or accepted:
            return None
        state = 'not read' if dispatch else 'start unknown'
    elif record['void']:
        state = 'void'
    elif len(accepted) == 1:
        state = f"accepted ({accepted[0]['detail']})"
        if not _ACCEPTED_STATE.fullmatch(state):
            return None
    else:
        return None
    return {'role': _ROLE_NAMES[role], 'title': title[:80], 'state': state}


def _assignment_roles_from_summaries(pod, roles, detail, *, batch=False) -> AssignmentRead:
    assignment_counts, task_counts, dispatch_counts = {}, {}, {}
    unaccepted_task_by_id, unaccepted_dispatch_by_id = {}, {}
    for row_a, row_t, row_d in pod.unaccepted:
        if isinstance(row_a, str):
            assignment_counts[row_a] = assignment_counts.get(row_a, 0) + 1
        if isinstance(row_t, str) and row_t:
            task_counts[row_t] = task_counts.get(row_t, 0) + 1
        if isinstance(row_d, str) and row_d:
            dispatch_counts[row_d] = dispatch_counts.get(row_d, 0) + 1
    for row_a, row_t, row_d in pod.unaccepted:
        if isinstance(row_a, str) and assignment_counts.get(row_a) == 1:
            unaccepted_task_by_id[row_a] = row_t if isinstance(row_t, str) else None
            unaccepted_dispatch_by_id[row_a] = row_d if isinstance(row_d, str) else None
    unaccepted_targets = {
        row_a for row_a, row_t, row_d in pod.unaccepted
        if (isinstance(row_a, str) and isinstance(row_t, str) and isinstance(row_d, str)
            and row_t and row_d
            and assignment_counts.get(row_a) == 1
            and task_counts.get(row_t) == 1
            and dispatch_counts.get(row_d) == 1)
    }

    records_present = 'assignment_records' in detail
    if not records_present and 'events' in detail:
        return AssignmentRead(ok=False, roles={}, reason='pod_assignment_records_invalid')
    records_by_id = {}
    records_envelope_malformed = False
    if records_present:
        raw_records = detail.get('assignment_records')
        if not isinstance(raw_records, list) or len(raw_records) > ROWS:
            records_envelope_malformed = True
        else:
            for rec in raw_records:
                if not isinstance(rec, dict):
                    records_envelope_malformed = True
                    continue
                aid = rec.get('assignment')
                if not isinstance(aid, str) or not ASSIGNMENT_ID.fullmatch(aid):
                    records_envelope_malformed = True
                    continue
                records_by_id.setdefault(aid, []).append(rec)

    if records_envelope_malformed and (
        batch or not unaccepted_targets
        or any(roles.get(a, {}).get('state') not in _ACTIVE_STATES for a in unaccepted_targets)
    ):
        return AssignmentRead(ok=False, roles={}, reason='pod_assignment_records_invalid')

    if batch:
        for aid, recs in records_by_id.items():
            if len(recs) == 1:
                summary = _batch_assignment_summary(
                    recs[0], pending=aid in unaccepted_task_by_id,
                    task=unaccepted_task_by_id.get(aid), dispatch=unaccepted_dispatch_by_id.get(aid),
                )
                if summary is not None:
                    roles[aid] = summary

    from om_reviewer_routes import design_check_title
    live, evidence = {}, {}
    receipts = detail.get('reviewer_exceptions')
    if not isinstance(receipts, list) or len(receipts) > 256:
        receipts = []

    if records_present and not records_envelope_malformed:
        for aid in set(records_by_id) | set(roles):
            if aid in unaccepted_targets:
                continue
            summary = roles.get(aid)
            recs = records_by_id.get(aid, [])
            if not recs:
                evidence[aid] = AssignmentEvidence('unavailable', 'assignment_record_missing')
                continue
            if len(recs) != 1:
                evidence[aid] = AssignmentEvidence('unavailable', 'assignment_record_duplicate')
                continue
            ok_rec, rec_reason = _validate_record_consistency(
                recs[0], summary, unaccepted_task_by_id.get(aid), unaccepted_dispatch_by_id.get(aid)
            )
            if not ok_rec:
                evidence[aid] = AssignmentEvidence('unavailable', rec_reason)
            elif summary['state'] in _ACTIVE_STATES:
                evidence[aid] = AssignmentEvidence('positive', 'ok')
            else:
                evidence[aid] = AssignmentEvidence('absent', rec_reason)

    for assignment, task, dispatch in pod.unaccepted:
        if assignment not in unaccepted_targets:
            continue
        summary = roles.get(assignment)
        recs = records_by_id.get(assignment, [])
        if summary is None:
            if recs or batch:
                reason = 'record_without_summary' if recs else 'assignment_record_missing'
                evidence[assignment] = AssignmentEvidence('unavailable', reason)
            else:
                evidence[assignment] = AssignmentEvidence('missing', 'assignment_missing')
            continue

        text_state = summary['state']
        if text_state not in _ACTIVE_STATES:
            absent_reason = ('void' if text_state in _VOID_STATES
                             else 'start_unknown' if text_state == 'start unknown'
                             else 'accepted')
            if records_present:
                if not recs:
                    evidence[assignment] = AssignmentEvidence('unavailable', 'assignment_record_missing')
                elif len(recs) != 1:
                    evidence[assignment] = AssignmentEvidence('unavailable', 'assignment_record_duplicate')
                else:
                    ok_rec, rec_reason = _validate_record_consistency(recs[0], summary, task, dispatch)
                    if ok_rec:
                        evidence[assignment] = AssignmentEvidence('absent', absent_reason)
                    else:
                        evidence[assignment] = AssignmentEvidence('unavailable', rec_reason)
            elif text_state == _REFUSED_VOID:
                evidence[assignment] = AssignmentEvidence('unavailable', 'assignment_record_missing')
            else:
                evidence[assignment] = AssignmentEvidence('absent', absent_reason)
            continue

        record_meta = {}
        ev_reason = 'no_launch_record'
        if records_present:
            if records_envelope_malformed:
                record_meta['assignment_record_invalid'] = True
                ev_reason = 'assignment_record_invalid'
            else:
                bad_reason = None
                for rec in recs:
                    ok_rec, rec_reason = _validate_record_consistency(rec, summary, task, dispatch)
                    if not ok_rec:
                        bad_reason = rec_reason
                        break
                if bad_reason is not None:
                    evidence[assignment] = AssignmentEvidence('unavailable', bad_reason)
                    continue
                if len(recs) != 1:
                    record_meta['assignment_record_invalid'] = True
                    ev_reason = 'assignment_record_duplicate' if len(recs) > 1 else 'assignment_record_missing'
                else:
                    rec = recs[0]
                    if rec.get('void') is not False or 'requested_route' not in rec or 'effective_route' not in rec:
                        record_meta['assignment_record_invalid'] = True
                        ev_reason = 'assignment_record_invalid'
                    else:
                        req_ok, req_route = _assignment_route(rec['requested_route'])
                        eff_ok, eff_route = _assignment_route(rec['effective_route'])
                        ev_ok, dispatched_at = _assignment_dispatched_at(rec['events'])
                        raw_profile = rec.get('profile')
                        prof_ok = raw_profile is None or _text(raw_profile, 80)
                        if req_ok and eff_ok and ev_ok and prof_ok:
                            record_meta = {'assignment_record': True,
                                           'requested_route': req_route,
                                           'effective_route': eff_route,
                                           'dispatched_at': dispatched_at}
                            skips = _assignment_route_skips(rec.get('route_skips'))
                            if skips is not None:
                                record_meta['route_skips'] = skips
                            ev_reason = 'ok'
                        else:
                            record_meta['assignment_record_invalid'] = True
                            ev_reason = 'assignment_record_invalid'
        evidence[assignment] = AssignmentEvidence('positive', ev_reason)
        live_role = summary['role']
        if (record_meta.get('assignment_record') is True
                and live_role == 'implementer'
                and len(recs) == 1
                and recs[0].get('role') == 'implement'
                and recs[0].get('profile') == 'ui-design'):
            live_role = 'designer'
        role = live[assignment] = {'role': live_role, 'title': summary['title'], 'task': task, 'dispatch': dispatch,
                                   **record_meta}
        if role['role'] != 'reviewer':
            continue
        if record_meta.get('assignment_record') and _review_refusal_hop(
            recs[0], records_by_id, roles, unaccepted_task_by_id, unaccepted_dispatch_by_id,
        ):
            role['reviewer_exception'] = 'provider_refusal'
            continue
        if design_check_title(role['title']):
            role['reviewer_exception'] = 'ui_design_match'
            continue
        # Preserve the exception for words scoped to this exact Task/Dispatch.
        matches = [r for r in receipts if isinstance(r, dict) and r.get('assignment') == assignment]
        if len(matches) != 1:
            continue
        receipt = matches[0]
        if (set(receipt) == {'assignment', 'task', 'dispatch', 'kind', 'evidence'}
                and (receipt['task'], receipt['dispatch']) == (task, dispatch)
                and receipt['kind'] == 'j3w1'
                and isinstance(receipt['evidence'], str)
                and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', receipt['evidence'])):
            role['reviewer_exception'] = receipt['kind']

    unavailable_targets = sorted(
        a for a in unaccepted_targets
        if evidence.get(a) is not None and evidence[a].state == 'unavailable'
    )
    if unavailable_targets:
        if len(unavailable_targets) == len(unaccepted_targets):
            return AssignmentRead(ok=False, roles={}, reason='pod_assignment_records_invalid', evidence=evidence)
        return AssignmentRead(
            ok=True, roles=live,
            reason=_PARTIAL_UNAVAILABLE_PREFIX + ','.join(unavailable_targets),
            evidence=evidence,
        )
    return AssignmentRead(ok=True, roles=live, reason='ok', evidence=evidence)


def assignment_roles(pod, detail):
    """Assignment labels, validated assignment_records routes/timing, and any exception for the exact live attempt."""
    return assignment_roles_result(pod, detail).roles


def match(rows, *, repository, run=None, worktree=None, objective=None) -> Row | None:
    """The one open objective of `repository` with every given property, None when Pod lists none, or Problem.

    A problem row in the repository holds every lookup there: the unreadable log may be the one asked for.
    A Run or worktree that Pod lists in another repository is a mismatch, never absence.
    """
    listed(rows, repository)
    def wanted(row):
        return row.problem is None and all(given is None or getattr(row, name) == given for name, given in
                                           (('run', run), ('worktree', worktree), ('objective', objective)))
    found = [row for row in rows if wanted(row)]
    if (run is not None or worktree is not None) and any(not _in(row, repository) for row in found):
        raise Problem('pod_repository_mismatch', 'Pod lists that ' + ('Run' if run is not None else 'worktree')
                      + ' in another repository than ' + repository + '.')
    found = [row for row in found if _in(row, repository)]
    if len(found) > 1:
        if run is not None:
            raise Problem('pod_run_ambiguous', 'Pod lists several open objectives on Run ' + run + '.')
        raise Problem('pod_worktree_ambiguous', 'Pod lists several open objectives in ' + str(worktree)[:200] + '.')
    return found[0] if found else None


def report_target(rows, *, repository, worktree, objective):
    """Match a named status target and say whether its Run serves more than one objective here."""
    target = match(rows, repository=repository, worktree=worktree, objective=objective)
    if not target or not target.run:
        return target, False
    sharing = [row for row in rows if row.run == target.run]
    if any(not _in(row, repository) for row in sharing):
        raise Problem('pod_repository_mismatch', 'Pod lists that Run in another repository than ' + repository + '.')
    return target, len(sharing) > 1


# `pod config --json`: j3w1's preference file as Pod read it. Pod exits 0 even when the file is absent or invalid,
# so only `status == "ok"` with a well-formed `enabled` list is a route read; nothing is ever substituted for it.
ROUTES = 512
AGENT = r'[a-z][a-z0-9_-]{0,31}'
LABEL = re.compile('(' + AGENT + r')/([A-Za-z0-9][A-Za-z0-9._-]{0,119})/(' + AGENT + r')\Z')


@dataclasses.dataclass(frozen=True)
class Routes:
    """The routes j3w1 enabled in Pod (exact `agent/model/effort` labels), Pod's Preferred route and its Pin.

    The Pin binds Pod's own worker and reviewer routes; OS shows it and never applies it to a coordinator or to
    a lead's own route. `paused_agents` holds any host-wide paused providers (FF-1).
    """
    enabled: frozenset
    preferred: str | None = None
    pinned: str | None = None
    paused_agents: frozenset = frozenset()

    def has(self, agent, model, effort) -> bool:
        """Whether this exact route is enabled (every part a string; nothing is matched loosely)."""
        return all(isinstance(part, str) for part in (agent, model, effort)) and \
            agent + '/' + model + '/' + effort in self.enabled

    def rows(self) -> list:
        """Every enabled route as {'agent', 'model', 'effort'}, sorted by label."""
        return [dict(zip(('agent', 'model', 'effort'), label.split('/'))) for label in sorted(self.enabled)]


def routes(value) -> Routes | None:
    """The route read of one `pod config --json` object, or None when it is not one OS can trust.

    None unless `status` is "ok", `enabled` is a bounded list of distinct exact `agent/model/effort` labels, and
    `preferred` and `pinned` are each present and null or an enabled label. Pod's loader already promises the last
    part; it is checked again here.
    """
    if not isinstance(value, dict) or value.get('status') != 'ok' or 'preferred' not in value or 'pinned' not in value:
        return None
    enabled = value.get('enabled')
    if (not isinstance(enabled, list) or len(enabled) > ROUTES
            or any(not isinstance(label, str) or not LABEL.fullmatch(label) for label in enabled)
            or len(set(enabled)) != len(enabled)):
        return None
    if any(value[name] is not None and value[name] not in enabled for name in ('preferred', 'pinned')):
        return None
    paused = value.get('paused_agents')
    if paused is None:
        paused_set = frozenset()
    elif (isinstance(paused, list) and len(paused) <= 16
          and all(isinstance(item, str) and re.fullmatch(AGENT, item) for item in paused)):
        paused_set = frozenset(paused)
    else:
        return None
    return Routes(frozenset(enabled), value['preferred'], value['pinned'], paused_set)


def pod_objectives_home(*, env=None, home=None) -> pathlib.Path:
    """Pod 0.23.5/0.23.6 objective log root (`POD_STATE_HOME` or XDG/default `~/.local/state/pod/objectives`)."""
    source = os.environ if env is None else env
    override = source.get('POD_STATE_HOME')
    if override is not None:
        if not isinstance(override, str) or not override or not os.path.isabs(override):
            raise Problem('pod_state_home_invalid', 'POD_STATE_HOME must be an absolute directory path.')
        return pathlib.Path(override) / 'objectives'
    xdg = source.get('XDG_STATE_HOME')
    if isinstance(xdg, str) and xdg and os.path.isabs(xdg):
        return pathlib.Path(xdg) / 'pod' / 'objectives'
    base = pathlib.Path(home) if home is not None else pathlib.Path.home()
    return base / '.local' / 'state' / 'pod' / 'objectives'


def _open_no_follow_regular(target: pathlib.Path, *, limit: int = LIMIT, owner_uid: int | None = None) -> bytes:
    """Open an absolute regular file walking every component with O_NOFOLLOW (never follows symlinks)."""
    if not target.is_absolute() or any(part in ('', '.', '..') for part in target.parts[1:]):
        raise Problem('pod_log_unreadable', 'Pod objective log path is not a canonical absolute path.')
    try:
        dir_fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        raise Problem('pod_log_unreadable', 'Could not open filesystem root for Pod objective log.') from None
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
        raise Problem('pod_log_missing', 'Pod objective log file does not exist.') from None
    except OSError:
        raise Problem('pod_log_unreadable', 'Pod objective log path could not be opened safely without symlinks.') from None
    finally:
        os.close(dir_fd)
    try:
        with os.fdopen(file_fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            expected_uid = os.getuid() if owner_uid is None else owner_uid
            if not stat.S_ISREG(info.st_mode) or info.st_uid != expected_uid or info.st_size <= 0 or info.st_size > limit:
                raise Problem('pod_log_unreadable', 'Pod objective log is not a bounded owner-owned regular file.')
            raw = stream.read(limit + 1)
    except Problem:
        raise
    except OSError:
        raise Problem('pod_log_unreadable', 'Pod objective log could not be read.') from None
    if len(raw) > limit:
        raise Problem('pod_log_unreadable', 'Pod objective log exceeds OS read bound.')
    return raw


def _resolve_objectives_dir(*, state_home=None, env=None, home=None) -> pathlib.Path:
    if state_home is not None:
        state_path = pathlib.Path(state_home)
        if not state_path.is_absolute():
            raise Problem('pod_state_home_invalid', 'Pod state home must be an absolute path.')
        return state_path / 'objectives'
    return pod_objectives_home(env=env, home=home)


def _read_objective_log_entries(objectives_dir: pathlib.Path, repo_dir: str, objective: str, *,
                                literal_lf: bool = False, owner_uid: int | None = None) -> list[dict]:
    """Read and parse committed JSONL entries from one bounded owner-owned objective log without symlinks."""
    raw = _open_no_follow_regular(objectives_dir / repo_dir / f'{objective}.jsonl', owner_uid=owner_uid)
    if literal_lf:
        lines = raw.split(b'\n')[:-1]  # Ignore only the final fragment lacking literal LF (Pod crash tail).
    else:
        lines = []
        for line in raw.splitlines(keepends=True):
            if not line.endswith(b'\n'):
                break  # Partial trailing line from crash is not a committed entry (matches Pod log._entries).
            lines.append(line)
    entries = []
    for line in lines:
        try:
            entry = loads(line)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise Problem('pod_log_unreadable', 'Pod objective log contains malformed JSON.') from None
        if not isinstance(entry, dict):
            raise Problem('pod_log_unreadable', 'Pod objective log entry is not a JSON object.')
        kind = entry.get('kind')
        if kind not in OBJECTIVE_ENTRY_KINDS:
            raise Problem('pod_log_unreadable', 'Pod objective log contains an unknown entry kind.')
        entries.append(entry)
    if not entries:
        raise Problem('pod_log_unreadable', 'Pod objective log contains no committed entries.')
    return entries


def _canonical_abs_path(value) -> bool:
    return (
        _text(value, 4096)
        and value.startswith('/')
        and not value.startswith('//')
        and value != '/'
        and os.path.normpath(value) == value
    )


def objective_title_context(row: Row, *, home, owner_uid) -> tuple[tuple[str, int], int | None]:
    """Return a listed objective's last binding or resume and its source issue number."""
    entries = _read_objective_log_entries(
        pod_objectives_home(home=home), key(row.repository), row.objective, literal_lf=True, owner_uid=owner_uid,
    )
    first = entries[0]
    if (first.get('kind') != 'objective' or first.get('id') != row.objective
            or first.get('worktree') != row.worktree or first.get('repository') != row.repository):
        raise Problem('pod_binding_mismatch', 'Pod objective log does not match the listed objective.')
    issue = re.fullmatch(r'issue-([1-9][0-9]{0,6})', row.objective)
    source = first.get('source')
    number = None
    if isinstance(source, dict) and source.get('kind') == 'issue' and source.get('repository') == row.repository:
        value = source.get('number')
        if type(value) is int and 1 <= value <= 9_999_999:
            number = value
    if issue and number != int(issue[1]):
        raise Problem('pod_binding_mismatch', 'Pod objective source does not match the listed issue.')
    run, rank = None, (first.get('at'), 0)
    for index, entry in enumerate(entries):
        binding = entry.get('kind') == 'objective' and 'run' in entry
        resumed = (entry.get('kind') == 'fact' and entry.get('fact') == 'takeover'
                   and run is not None and entry.get('run') == run)
        if binding or resumed or index == 0:
            _validate_folder_log_stamp(entry, index)
        if binding:
            run, rank = entry['run'], (entry['at'], 0)
        elif resumed:
            generation = entry.get('generation')
            rank = (entry['at'], generation if type(generation) is int else 0)
        if entry.get('kind') == 'objective' and entry.get('dropped'):
            raise Problem('pod_objective_dropped', 'Pod objective closed after inventory.')
    if run != row.run:
        raise Problem('pod_binding_mismatch', 'Pod objective Run changed after inventory.')
    return rank, number


def _valid_folder_workspace_binding(ws_id, ws_inst, *, project_uuid: str, worktree: str) -> bool:
    if not isinstance(ws_id, str) or not isinstance(ws_inst, str) or not INSTANCE_UUID.fullmatch(ws_inst):
        return False
    root_selector = f'id:{project_uuid}::{worktree}'
    non_root_selector = f'{root_selector}::workspace:{ws_inst}'
    return ws_id in (root_selector, non_root_selector)


def read_objective_delivery_proof(repository: str, objective: str, *, expected_worktree: str,
                                  expected_run: str, state_home=None, env=None, home=None) -> dict:
    """Narrow bounded read-only compatibility reader for Pod 0.23.5/0.23.6 objective JSONL `delivery=none` proof.

    Never writes Pod's files and never follows symlinks. Fails closed on missing, malformed,
    duplicate-key, dropped, mismatched, or delivery-enabled objectives.
    """
    if not isinstance(repository, str) or not (SLUG.fullmatch(repository) or NAME.fullmatch(repository)):
        raise Problem('pod_repository_mismatch', 'Invalid Pod repository identifier.')
    if not isinstance(objective, str) or not NAME.fullmatch(objective):
        raise Problem('pod_row_malformed', 'Invalid Pod objective identifier.')
    if not _text(expected_worktree, 4096) or not expected_worktree.startswith('/'):
        raise Problem('pod_row_malformed', 'Invalid expected worktree path.')
    if not isinstance(expected_run, str) or not RUN.fullmatch(expected_run):
        raise Problem('pod_row_malformed', 'Invalid expected Run identifier.')

    repo_dir = key(repository) if SLUG.fullmatch(repository) else repository
    if not NAME.fullmatch(repo_dir):
        raise Problem('pod_repository_mismatch', 'Invalid Pod repository directory key.')
    objectives_dir = _resolve_objectives_dir(state_home=state_home, env=env, home=home)
    entries = _read_objective_log_entries(objectives_dir, repo_dir, objective)

    first = entries[0]
    if (first.get('kind') != 'objective' or first.get('n') != 0
            or first.get('id') != objective or first.get('delivery') != 'none'):
        raise Problem('pod_delivery_not_none', 'First authoritative Pod objective record does not prove delivery=none.')

    folded = {}
    for entry in entries:
        if entry.get('kind') == 'objective':
            folded.update({k: v for k, v in entry.items() if k not in ('kind', 'n', 'at')})

    if folded.get('id') != objective or folded.get('delivery') != 'none':
        raise Problem('pod_delivery_not_none', 'Folded Pod objective record does not prove delivery=none.')
    if folded.get('dropped'):
        raise Problem('pod_objective_dropped', 'Pod objective record is dropped.')
    if folded.get('worktree') != expected_worktree or folded.get('run') != expected_run:
        raise Problem('pod_binding_mismatch', 'Pod objective record does not match expected worktree and Run.')

    recorded_repo = folded.get('repository')
    if SLUG.fullmatch(repository):
        if not isinstance(recorded_repo, str) or (recorded_repo != repository and key(recorded_repo) != repo_dir):
            raise Problem('pod_repository_mismatch', 'Pod objective record repository does not match expected repository.')
    elif recorded_repo is not None:
        if not isinstance(recorded_repo, str) or (recorded_repo != repository and key(recorded_repo) != repo_dir):
            raise Problem('pod_repository_mismatch', 'Pod objective record repository key does not match.')

    return {
        'schema': OBJECTIVE_LOG_SCHEMA,
        'objective': objective,
        'repository': recorded_repo or repo_dir,
        'worktree': folded['worktree'],
        'run': folded['run'],
        'delivery': 'none',
    }


def _validate_folder_log_stamp(entry: dict, expected_n: int) -> None:
    """Validate one Pod 0.23.8 log.Writer stamp: contiguous zero-based non-bool int `n` and UTC ISO `at` with Z."""
    seq = entry.get('n')
    if type(seq) is not int or seq != expected_n:
        raise Problem(
            'pod_log_unreadable',
            f'Pod folder objective log entry {expected_n} has missing or non-contiguous sequence number.',
        )
    at = entry.get('at')
    if not isinstance(at, str) or not _LOG_ENTRY_AT.fullmatch(at):
        raise Problem(
            'pod_log_unreadable',
            f'Pod folder objective log entry {expected_n} has missing or malformed UTC timestamp.',
        )
    try:
        datetime.datetime.strptime(at, '%Y-%m-%dT%H:%M:%SZ')
    except ValueError:
        raise Problem(
            'pod_log_unreadable',
            f'Pod folder objective log entry {expected_n} has an invalid calendar timestamp.',
        ) from None


def read_folder_objective_binding(repository: str, objective: str, *, expected_worktree: str,
                                  expected_run: str | None, assignment: str | None = None,
                                  state_home=None, env=None, home=None, include_ended=False) -> dict:
    """Narrow bounded read-only reader for one Pod 0.23.8 folder objective's native workspace binding.

    Inspects only the exact OM-owner log under `folder-<project uuid>` without following symlinks.
    Validates every committed entry's log.Writer stamp (`n`, `at`), initial and folded folder identity,
    null Git fields, exact workspace selector/instance binding, and final Run match (including None or
    a legitimate Run update). When `assignment` is named, also extracts and validates that assignment's
    initial ledger attributes (including optional `reason`) and folded state from the same log. Fails
    closed on any absent, malformed, dropped, mismatched, contradictory, or foreign record.
    `include_ended` reports the state for verified cross-workspace reads.
    """
    repo_match = FOLDER_NAMESPACE.fullmatch(repository) if isinstance(repository, str) else None
    if repo_match is None or not NAME.fullmatch(repository):
        raise Problem('pod_repository_mismatch', 'Pod folder objective repository must be exact folder-<project uuid>.')
    project_uuid = repo_match.group(1)
    if not isinstance(objective, str) or not NAME.fullmatch(objective):
        raise Problem('pod_row_malformed', 'Invalid Pod objective identifier.')
    if not _canonical_abs_path(expected_worktree):
        raise Problem('pod_row_malformed', 'Expected folder worktree must be a canonical absolute path.')
    if expected_run is not None and (not isinstance(expected_run, str) or not RUN.fullmatch(expected_run)):
        raise Problem('pod_row_malformed', 'Invalid expected Run identifier.')
    if assignment is not None and (not isinstance(assignment, str) or not ASSIGNMENT_ID.fullmatch(assignment)):
        raise Problem('pod_row_malformed', 'Invalid Pod assignment identifier.')

    from om_core import uidgid

    objectives_dir = _resolve_objectives_dir(state_home=state_home, env=env, home=home)
    entries = _read_objective_log_entries(objectives_dir, repository, objective,
                                          literal_lf=True, owner_uid=uidgid()[0])
    for index, entry in enumerate(entries):
        _validate_folder_log_stamp(entry, index)

    first = entries[0]
    if first.get('kind') != 'objective':
        raise Problem('pod_log_unreadable', 'First committed Pod folder objective entry is not objective n=0.')
    if first.get('dropped'):
        raise Problem('pod_objective_dropped', 'Pod folder objective record is dropped.')
    if first.get('delivery') != 'none':
        raise Problem('pod_delivery_not_none', 'First authoritative Pod folder objective record does not prove delivery=none.')
    if first.get('repository') != repository:
        raise Problem('pod_repository_mismatch', 'Pod folder objective record repository does not match expected namespace.')
    if (first.get('id') != objective
            or first.get('worktree') != expected_worktree
            or first.get('workspace_kind') != 'folder'):
        raise Problem('pod_binding_mismatch', 'Initial Pod folder objective identity does not match expected folder binding.')
    for null_field in ('branch', 'target', 'pr', 'base'):
        if null_field not in first or first[null_field] is not None:
            raise Problem('pod_binding_mismatch', f'Initial Pod folder objective record must store {null_field}=null.')
    if 'run' not in first:
        raise Problem('pod_binding_mismatch', 'Initial Pod folder objective record omitted run.')
    first_run = first['run']
    if first_run is not None and (not isinstance(first_run, str) or not RUN.fullmatch(first_run)):
        raise Problem('pod_binding_mismatch', 'Initial Pod folder objective record has an invalid Run.')
    initial_ws_id = first.get('workspace_id')
    initial_ws_inst = first.get('workspace_instance_id')
    if not _valid_folder_workspace_binding(initial_ws_id, initial_ws_inst, project_uuid=project_uuid,
                                           worktree=expected_worktree):
        raise Problem('pod_binding_mismatch', 'Initial Pod folder objective workspace selector/instance binding is invalid.')

    folded = {}
    for index, entry in enumerate(entries):
        if entry.get('kind') != 'objective':
            continue
        if index > 0:
            if entry.get('dropped') and not include_ended:
                raise Problem('pod_objective_dropped', 'Pod folder objective record is dropped.')
            if 'delivery' in entry and entry['delivery'] != 'none':
                raise Problem('pod_delivery_not_none', 'Later Pod folder objective entry contradicts delivery=none.')
            if 'repository' in entry and entry['repository'] != repository:
                raise Problem('pod_repository_mismatch', 'Later Pod folder objective entry contradicts repository namespace.')
            if ('id' in entry and entry['id'] != objective
                    or 'worktree' in entry and entry['worktree'] != expected_worktree
                    or 'workspace_kind' in entry and entry['workspace_kind'] != 'folder'
                    or 'workspace_id' in entry and entry['workspace_id'] != initial_ws_id
                    or 'workspace_instance_id' in entry and entry['workspace_instance_id'] != initial_ws_inst):
                raise Problem('pod_binding_mismatch', 'Later Pod folder objective entry contradicts initial identity.')
            for null_field in ('branch', 'target', 'pr', 'base'):
                if null_field in entry and entry[null_field] is not None:
                    raise Problem('pod_binding_mismatch', f'Later Pod folder objective entry sets non-null {null_field}.')
            if 'run' in entry:
                updated_run = entry['run']
                if not isinstance(updated_run, str) or not RUN.fullmatch(updated_run):
                    raise Problem('pod_binding_mismatch', 'Later Pod folder objective entry has an invalid Run.')
        folded.update({k: v for k, v in entry.items() if k not in ('kind', 'n', 'at')})

    if folded.get('dropped') and not include_ended:
        raise Problem('pod_objective_dropped', 'Folded Pod folder objective record is dropped.')
    if folded.get('delivery') != 'none':
        raise Problem('pod_delivery_not_none', 'Folded Pod folder objective record does not prove delivery=none.')
    if folded.get('repository') != repository:
        raise Problem('pod_repository_mismatch', 'Folded Pod folder objective repository does not match expected namespace.')
    if (folded.get('id') != objective
            or folded.get('worktree') != expected_worktree
            or folded.get('workspace_kind') != 'folder'
            or folded.get('workspace_id') != initial_ws_id
            or folded.get('workspace_instance_id') != initial_ws_inst
            or not _valid_folder_workspace_binding(folded.get('workspace_id'), folded.get('workspace_instance_id'),
                                                   project_uuid=project_uuid, worktree=expected_worktree)
            or any(folded.get(field) is not None for field in ('branch', 'target', 'pr', 'base'))
            or folded.get('run') != expected_run):
        raise Problem('pod_binding_mismatch', 'Folded Pod folder objective binding does not match expected folder state.')

    result = {
        'workspace_id': initial_ws_id,
        'workspace_instance_id': initial_ws_inst,
        'workspace_kind': 'folder',
        'run': folded['run'],
        'objective': objective,
    }
    if include_ended:
        criteria = {}
        for entry in entries:
            if entry['kind'] == 'effect' and entry.get('effect') != 'cleanup':
                raise Problem('pod_binding_mismatch', 'Unexpected delivery effect in a no-delivery folder objective.')
            if entry['kind'] == 'criterion' and 'state' in entry:
                criterion_id = entry.get('id')
                state = entry['state']
                if not isinstance(criterion_id, str) or state not in ('open', 'met', 'dropped'):
                    raise Problem('pod_log_unreadable', 'Malformed Pod folder criterion state.')
                criteria[criterion_id] = state
        if folded.get('dropped') is True:
            result['state'] = 'dropped'
        elif 'open' not in criteria.values():
            result['state'] = 'closed'
        else:
            result['state'] = 'open'
    if assignment is not None:
        asg_entries = [
            entry for entry in entries
            if entry.get('kind') == 'assignment' and entry.get('id') == assignment
        ]
        if not asg_entries:
            raise Problem('pod_assignment_missing', f'Pod folder objective log has no assignment {assignment}.')
        first_asg = asg_entries[0]
        initial_role = first_asg.get('role')
        initial_title = first_asg.get('title')
        initial_route = first_asg.get('route')
        initial_profile = first_asg.get('profile')
        if (not isinstance(initial_role, str) or initial_role not in _ROLE_NAMES
                or not isinstance(initial_title, str) or len(initial_title) > 1024
                or any(ord(ch) < 32 for ch in initial_title)
                or not _text(initial_route, 256) or not LABEL.fullmatch(initial_route)
                or (initial_profile is not None and not _text(initial_profile, 80))):
            raise Problem('pod_assignment_records_invalid',
                          f'Initial Pod folder assignment entry for {assignment} is malformed.')
        if 'reason' in first_asg:
            raw_reason = first_asg['reason']
            if not _text(raw_reason, 500):
                raise Problem('pod_assignment_records_invalid',
                              f'Initial Pod folder assignment entry for {assignment} has an invalid reason field.')
            initial_reason = raw_reason
        else:
            initial_reason = None
        if 'void' in first_asg and type(first_asg['void']) is not bool:
            raise Problem('pod_assignment_records_invalid',
                          f'Initial Pod folder assignment entry for {assignment} has an invalid void flag.')
        folded_void = first_asg.get('void', False)
        folded_task = first_asg.get('task')
        if folded_task is not None and not _text(folded_task, 128):
            raise Problem('pod_assignment_records_invalid',
                          f'Initial Pod folder assignment entry for {assignment} has an invalid task binding.')
        folded_dispatch = first_asg.get('dispatch')
        if folded_dispatch is not None and not _text(folded_dispatch, 128):
            raise Problem('pod_assignment_records_invalid',
                          f'Initial Pod folder assignment entry for {assignment} has an invalid dispatch binding.')
        for later in asg_entries[1:]:
            if 'reason' in later:
                raise Problem('pod_assignment_records_invalid',
                              f'Later Pod folder assignment entry for {assignment} rewrites reason.')
            for field, init_val in (('role', initial_role), ('title', initial_title),
                                    ('route', initial_route), ('profile', initial_profile)):
                if field in later and later[field] != init_val:
                    raise Problem('pod_assignment_records_invalid',
                                  f'Later Pod folder assignment entry for {assignment} contradicts {field}.')
            if 'void' in later:
                if type(later['void']) is not bool or (folded_void and later['void'] is False):
                    raise Problem('pod_assignment_records_invalid',
                                  f'Later Pod folder assignment entry for {assignment} has an invalid void state.')
                folded_void = later['void']
            if 'task' in later and later['task'] is not None:
                if not _text(later['task'], 128) or (folded_task is not None and later['task'] != folded_task):
                    raise Problem('pod_assignment_records_invalid',
                                  f'Later Pod folder assignment entry for {assignment} has an invalid task binding.')
                folded_task = later['task']
            if 'dispatch' in later and later['dispatch'] is not None:
                if (not _text(later['dispatch'], 128)
                        or (folded_dispatch is not None and later['dispatch'] != folded_dispatch)):
                    raise Problem('pod_assignment_records_invalid',
                                  f'Later Pod folder assignment entry for {assignment} has an invalid dispatch binding.')
                folded_dispatch = later['dispatch']
        accepted = any(
            entry.get('kind') == 'fact' and entry.get('fact') == 'result' and entry.get('assignment') == assignment
            for entry in entries
        )
        result['assignment'] = {
            'id': assignment,
            'role': initial_role,
            'profile': initial_profile,
            'title': initial_title,
            'route': initial_route,
            'reason': initial_reason,
            'void': folded_void,
            'accepted': accepted,
            'task': folded_task,
            'dispatch': folded_dispatch,
        }
    return result


def unaccepted_assignments(row: Row, detail: dict) -> list[dict]:
    """Join Pod 0.23.5/0.23.6 `status --all` unaccepted task/dispatch bindings with `status --objective` assignment_records.

    Fails closed (raises Problem) when `assignment_records` is missing, malformed, or inconsistent
    with `row.unaccepted` (never silently returns an empty list). Accepted events are never unsettled.
    """
    if (not isinstance(detail, dict) or detail.get('state') != 'open'
            or detail.get('objective') != row.objective or detail.get('run') != row.run):
        raise Problem('pod_status_mismatch', 'Pod objective status does not match the listed open objective.')
    if not valid_status_decisions(detail):
        raise Problem('pod_status_decisions_invalid', 'Pod objective status contains malformed decision fields.')
    if 'assignment_records' not in detail:
        raise Problem('pod_assignment_records_missing', 'Pod objective status omitted assignment_records.')
    raw_records = detail.get('assignment_records')
    if not isinstance(raw_records, list) or len(raw_records) > ROWS:
        raise Problem('pod_assignment_records_invalid', 'Pod assignment_records is not a bounded list.')

    by_id = {}
    for rec in raw_records:
        if not isinstance(rec, dict):
            raise Problem('pod_assignment_records_invalid', 'Pod assignment_records entry is not an object.')
        aid = rec.get('assignment')
        if not isinstance(aid, str) or not ASSIGNMENT_ID.fullmatch(aid) or aid in by_id:
            raise Problem('pod_assignment_records_invalid', 'Pod assignment_records contains invalid or duplicate id.')
        events = rec.get('events')
        if not isinstance(events, list) or len(events) > 256 or any(not isinstance(ev, dict) for ev in events):
            raise Problem('pod_assignment_records_invalid', 'Pod assignment_records events are malformed.')
        by_id[aid] = rec

    unaccepted_by_id = {}
    seen_tasks, seen_dispatches = set(), set()
    for aid, task, dispatch in row.unaccepted:
        if not isinstance(aid, str) or not ASSIGNMENT_ID.fullmatch(aid) or aid in unaccepted_by_id:
            raise Problem('pod_assignment_state_inconsistent', 'Pod unaccepted list contains invalid or duplicate id.')
        if task is not None:
            if not isinstance(task, str) or not task or task in seen_tasks:
                raise Problem('pod_assignment_state_inconsistent', 'Pod unaccepted list contains invalid or duplicate task id.')
            seen_tasks.add(task)
        if dispatch is not None:
            if not isinstance(dispatch, str) or not dispatch or dispatch in seen_dispatches:
                raise Problem('pod_assignment_state_inconsistent', 'Pod unaccepted list contains invalid or duplicate dispatch id.')
            seen_dispatches.add(dispatch)
        unaccepted_by_id[aid] = (task, dispatch)

    # Every non-void, non-accepted assignment_record must appear in row.unaccepted; accepted must NOT.
    for aid, rec in by_id.items():
        if 'void' in rec and type(rec['void']) is not bool:
            raise Problem('pod_assignment_records_invalid', f'Assignment {aid} has non-boolean void flag.')
        if 'accepted' in rec and rec['accepted'] is not None and type(rec['accepted']) is not bool:
            raise Problem('pod_assignment_records_invalid', f'Assignment {aid} has non-boolean accepted flag.')
        voided = rec.get('void') is True or any(ev.get('kind') in ('void', 'voided') for ev in rec['events'])
        if voided:
            if aid in unaccepted_by_id:
                raise Problem('pod_assignment_state_inconsistent', f'Void assignment {aid} still listed as unaccepted.')
            continue
        accepted_events = [ev for ev in rec['events'] if ev.get('kind') == 'accepted']
        has_accepted_event = bool(accepted_events)
        if rec.get('accepted') is True and not has_accepted_event:
            raise Problem('pod_assignment_records_invalid', f'Assignment {aid} sets nonnative accepted flag without accepted event.')
        if rec.get('accepted') is False and has_accepted_event:
            raise Problem('pod_assignment_records_invalid', f'Assignment {aid} has contradictory accepted flag and event.')
        if has_accepted_event:
            if any('at' in ev and not _bounded_epoch(ev['at']) for ev in accepted_events):
                raise Problem('pod_assignment_records_invalid', f'Accepted assignment {aid} has invalid event timestamp.')
            if aid in unaccepted_by_id:
                raise Problem('pod_assignment_state_inconsistent', f'Accepted assignment {aid} still listed as unaccepted.')
            continue
        if aid not in unaccepted_by_id:
            raise Problem('pod_assignment_state_inconsistent', f'Unsettled assignment {aid} missing from status --all unaccepted.')

    joined = []
    for aid, (task, dispatch) in unaccepted_by_id.items():
        rec = by_id.get(aid)
        if rec is None:
            raise Problem('pod_assignment_state_inconsistent', f'Unaccepted assignment {aid} missing from assignment_records.')
        joined.append({
            'assignment': aid,
            'task': task,
            'dispatch': dispatch,
            'role': rec.get('role'),
            'profile': rec.get('profile'),
            'title': rec.get('title'),
            'requested_route': rec.get('requested_route'),
            'effective_route': rec.get('effective_route'),
            'events': list(rec['events']),
        })
    return joined


def assignment_effective_route(detail: dict, assignment_id: str) -> tuple[bool, dict | None]:
    """Validate and extract the observed typed `effective_route` for one exact assignment from `pod status --json`."""
    if not valid_status_decisions(detail) or not isinstance(assignment_id, str) or not ASSIGNMENT_ID.fullmatch(assignment_id):
        return False, None
    raw_records = detail.get('assignment_records')
    if not isinstance(raw_records, list) or len(raw_records) > ROWS:
        return False, None
    matches = [rec for rec in raw_records if isinstance(rec, dict) and rec.get('assignment') == assignment_id]
    if len(matches) != 1:
        return False, None
    rec = matches[0]
    if rec.get('void') is True or 'effective_route' not in rec:
        return False, None
    return _assignment_route(rec.get('effective_route'))


ACCEPTED_DECISIONS = frozenset({'integrated', 'read', 'discarded'})
OBJECTIVE_LOG_STREAM_LIMIT = 64 * 1024 * 1024
OBJECTIVE_LOG_LINE_LIMIT = 2 * 1024 * 1024
MAX_OBJECTIVE_LOGS = 8192


def unwrap_refusal(rc: int, out: str, err: str = '') -> tuple[str, str] | None:
    """Unwrap Pod's JSON refusal envelope (`{"refused": {"code", "message"}}`), or None."""
    if rc == 0:
        return None
    for candidate in (out, err):
        if not isinstance(candidate, str):
            continue
        raw = candidate.strip()
        if not raw or len(raw) > LIMIT:
            continue
        try:
            parsed = loads(raw, parse_int=_bounded_int)
        except (ValueError, RecursionError):
            continue
        if not isinstance(parsed, dict):
            continue
        nested = parsed.get('refused')
        if isinstance(nested, dict) and isinstance(nested.get('code'), str) and CODE.fullmatch(nested['code']):
            msg = str(nested.get('message') or nested.get('detail') or '')
            return nested['code'], msg
        if isinstance(parsed.get('code'), str) and CODE.fullmatch(parsed['code']):
            msg = str(parsed.get('message') or parsed.get('detail') or '')
            return parsed['code'], msg
    return None


def _structured_source(raw_source) -> dict | None:
    """Validate Pod's typed objective source dict (`issue` or `text`); anything else returns None."""
    if not isinstance(raw_source, dict):
        return None
    kind = raw_source.get('kind')
    if kind == 'issue':
        repo = raw_source.get('repository')
        num = raw_source.get('number')
        if isinstance(repo, str) and SLUG.fullmatch(repo) and type(num) is int and 1 <= num <= 2**53:
            out = {'kind': 'issue', 'repository': repo, 'number': num}
            if isinstance(raw_source.get('title'), str):
                out['title'] = raw_source['title']
            return out
        return None
    if kind == 'text':
        text_val = raw_source.get('text')
        if isinstance(text_val, str) and text_val.strip():
            return {'kind': 'text', 'text': text_val}
        return None
    return None


def _open_dir_no_follow(target: pathlib.Path) -> int | None:
    """Open an absolute directory walking every component with O_NOFOLLOW.

    Returns an open directory fd, or None when the directory does not exist.
    Raises Problem('pod_log_unreadable', ...) on symlinks, non-directories, or I/O errors.
    """
    if not target.is_absolute() or any(part in ('', '.', '..') for part in target.parts[1:]):
        raise Problem('pod_log_unreadable', 'Pod objectives path is not a canonical absolute path.')
    try:
        dir_fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        raise Problem('pod_log_unreadable', 'Could not open filesystem root for Pod objective logs.') from None
    for part in target.parts[1:]:
        try:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
        except FileNotFoundError:
            os.close(dir_fd)
            return None
        except OSError:
            os.close(dir_fd)
            raise Problem('pod_log_unreadable',
                          'Pod objectives directory could not be opened safely without symlinks.') from None
        os.close(dir_fd)
        dir_fd = next_fd
    return dir_fd


class _ObjectiveFolder:
    """Incremental read-only folder for one Pod objective JSONL log (matches Pod `state.fold()`)."""

    def __init__(self, *, namespace: str = '', expected_objective: str | None = None,
                 include_launches: bool = False):
        self.namespace = namespace
        self.expected_objective = expected_objective
        self.first_seen = False
        self.obj_id: str = ''
        self.obj: dict = {}
        self.criteria: dict[str, dict] = {}
        self.assignments: dict[str, dict] = {}
        self.results: dict[str, dict] = {}
        self.effects: dict[str, dict] = {}
        self.opened: str = ''
        self.last_at: str = ''
        self.launches: dict[str, dict] | None = {} if include_launches else None

    def feed(self, entry) -> None:
        if not isinstance(entry, dict):
            raise Problem('pod_log_unreadable', 'Pod objective log entry is not a JSON object.')
        kind = entry.get('kind')
        if kind not in OBJECTIVE_ENTRY_KINDS:
            raise Problem('pod_log_unreadable', 'Pod objective log contains an unknown entry kind.')
        at = entry.get('at')
        if isinstance(at, str) and at:
            self.last_at = at
        if not self.first_seen:
            self.first_seen = True
            if kind != 'objective':
                raise Problem('pod_log_unreadable', 'Pod objective log does not begin with an objective entry.')
            obj_id = entry.get('id')
            if not isinstance(obj_id, str) or not NAME.fullmatch(obj_id):
                raise Problem('pod_log_unreadable', 'Pod objective log has an invalid objective id.')
            if self.expected_objective is not None and obj_id != self.expected_objective:
                raise Problem('pod_binding_mismatch', 'Pod objective log id does not match filename.')
            self.obj_id = obj_id
            self.opened = at if isinstance(at, str) else ''

        if kind == 'objective':
            if 'folders' in entry and (not isinstance(entry['folders'], list) or any(not isinstance(f, str) or not f.startswith('/') for f in entry['folders'])):
                raise Problem('pod_log_unreadable', 'Pod objective folders field is malformed.')
            for field in ('id', 'repository', 'worktree', 'branch', 'target', 'run', 'pr',
                          'delivery', 'seat', 'workspace_kind', 'dropped', 'source', 'folders'):
                if field in entry:
                    self.obj[field] = entry[field]
        elif kind == 'criterion':
            cid = entry.get('id')
            if not isinstance(cid, str) or not cid:
                raise Problem('pod_log_unreadable', 'Pod criterion entry has no id.')
            prev = self.criteria.get(cid, {})
            state_val = entry.get('state', prev.get('state'))
            if state_val not in ('open', 'met', 'dropped'):
                raise Problem('pod_log_unreadable', f'Pod criterion {cid} has invalid state.')
            self.criteria[cid] = {
                'id': cid,
                'state': state_val,
                'after_merge': bool(entry.get('after_merge', prev.get('after_merge', False))),
            }
        elif kind == 'assignment':
            aid = entry.get('id')
            if not isinstance(aid, str) or not ASSIGNMENT_ID.fullmatch(aid):
                raise Problem('pod_log_unreadable', 'Pod assignment entry has invalid id.')
            prev = self.assignments.get(aid, {})
            self.assignments[aid] = {
                'assignment': aid,
                'role': entry.get('role', prev.get('role')),
                'task': entry.get('task', prev.get('task')),
                'dispatch': entry.get('dispatch', prev.get('dispatch')),
                'void': entry.get('void', prev.get('void', False)),
            }
            if self.launches is not None:
                launch = self.launches.setdefault(aid, {})
                for field in ('profile', 'route', 'effective', 'effective_seen', 'effective_unknown', 'follows'):
                    if field in entry:
                        launch[field] = entry[field]
                if entry.get('dispatch') and 'at' not in launch:
                    launch['at'] = at
        elif kind == 'fact':
            if entry.get('fact') == 'result':
                aid = entry.get('assignment')
                if isinstance(aid, str) and ASSIGNMENT_ID.fullmatch(aid):
                    decision = entry.get('decision')
                    self.results[aid] = {
                        'decision': decision,
                        'outcome': entry.get('outcome'),
                    }
                    if decision == 'refused' and entry.get('refusal') and aid in self.assignments:
                        self.assignments[aid]['void'] = True
                        if self.launches is not None:
                            self.launches[aid]['provider_refusal'] = True
        elif kind == 'effect':
            eid = entry.get('id')
            if isinstance(eid, str) and eid:
                slot = self.effects.setdefault(eid, {'effect': None, 'outcome_seen': False, 'merged': False})
                if entry.get('phase') == 'outcome':
                    slot['outcome_seen'] = True
                    slot['merged'] = entry.get('merged') is True
                    if isinstance(entry.get('merge_commit'), str):
                        slot['merge_commit'] = entry['merge_commit']
                else:
                    slot['effect'] = entry.get('effect')
                    if 'pr' in entry and entry['pr'] is not None and type(entry['pr']) is not int:
                        raise Problem('pod_log_unreadable', 'Pod effect pr field must be an integer.')
                    for k in ('pr', 'head', 'target'):
                        if k in entry: slot[k] = entry[k]

    def finalize(self) -> dict | None:
        if not self.first_seen:
            return None
        dropped = bool(self.obj.get('dropped'))
        merges = [slot for slot in self.effects.values() if slot.get('effect') == 'merge']
        has_open_criteria = any(item['state'] == 'open' for item in self.criteria.values())
        if dropped:
            closed = True
        elif has_open_criteria or any(not slot['outcome_seen'] for slot in merges):
            closed = False
        else:
            closed = any(slot['merged'] for slot in merges) or self.obj.get('delivery') == 'none'
        lifecycle = 'dropped' if dropped else ('closed' if closed else 'open')

        unsettled = []
        accepted = []
        for aid, row in sorted(self.assignments.items()):
            if row.get('void') is True:
                continue
            res = self.results.get(aid)
            if res is None:
                unsettled.append({
                    'assignment': aid,
                    'role': row.get('role'),
                    'task': row.get('task'),
                    'dispatch': row.get('dispatch'),
                })
            elif res.get('decision') in ACCEPTED_DECISIONS:
                dispatch = row.get('dispatch')
                if isinstance(dispatch, str) and dispatch:
                    accepted.append({
                        'assignment': aid,
                        'role': row.get('role'),
                        'task': row.get('task'),
                        'dispatch': dispatch,
                        'decision': res['decision'],
                        'outcome': res.get('outcome'),
                    })

        raw_wt = self.obj.get('worktree')
        wt = raw_wt if isinstance(raw_wt, str) and raw_wt.startswith('/') else None
        raw_br = self.obj.get('branch')
        branch = raw_br if isinstance(raw_br, str) and raw_br else None
        raw_run = self.obj.get('run')
        run_id = raw_run if isinstance(raw_run, str) and RUN.fullmatch(raw_run) else None
        raw_repo = self.obj.get('repository')
        repo = raw_repo if isinstance(raw_repo, str) and raw_repo else self.namespace
        met_count = sum(1 for item in self.criteria.values() if item['state'] == 'met')
        result = {
            'objective': self.obj_id,
            'namespace': self.namespace,
            'repository': repo,
            'worktree': wt,
            'folders': list(self.obj.get('folders') or ()),
            'merges': [{'pr': s.get('pr') if type(s.get('pr')) is int else None, 'head': s.get('head'),
                        'target': s.get('target'), 'merge_commit': s.get('merge_commit')}
                       for s in merges if s['outcome_seen'] and s['merged']],
            'pending_merge_prs': [s['pr'] for s in merges if not s['outcome_seen'] and type(s.get('pr')) is int],
            'branch': branch,
            'target': self.obj.get('target'),
            'run': run_id,
            'pr': self.obj.get('pr') if type(self.obj.get('pr')) is int else None,
            'delivery': self.obj.get('delivery'),
            'seat': bool(self.obj.get('seat')),
            'workspace_kind': self.obj.get('workspace_kind'),
            'state': lifecycle,
            'dropped': dropped,
            'closed': closed,
            'opened': self.opened,
            'last_at': self.last_at,
            'source': _structured_source(self.obj.get('source')),
            'criteria': {cid: dict(item) for cid, item in self.criteria.items()},
            'criteria_count': len(self.criteria),
            'criteria_met_count': met_count,
            'criteria_all_met': bool(self.criteria) and met_count == len(self.criteria),
            'unsettled_assignments': unsettled,
            'accepted_dispatches': accepted,
        }
        if self.launches is not None:
            launches = []
            for aid, launch in self.launches.items():
                assignment = self.assignments[aid]
                if (not assignment.get('dispatch') or launch.get('follows')
                        or (assignment.get('void') and not launch.get('provider_refusal'))
                        or launch.get('effective_unknown') is True):
                    continue
                label = launch.get('effective')
                if label is None and launch.get('effective_seen') is True:
                    label = launch.get('route')
                profile, at = launch.get('profile'), launch.get('at')
                if (isinstance(label, str) and LABEL.fullmatch(label)
                        and isinstance(profile, str) and NAME.fullmatch(profile)
                        and isinstance(at, str) and _LOG_ENTRY_AT.fullmatch(at)):
                    launches.append({'profile': profile, 'route': label, 'at': at})
            result['launches'] = launches
        return result


def fold_objective_stream(stream, *, namespace: str = '',
                          expected_objective: str | None = None,
                          include_launches: bool = False,
                          max_bytes: int = OBJECTIVE_LOG_STREAM_LIMIT,
                          max_line_bytes: int = OBJECTIVE_LOG_LINE_LIMIT) -> dict | None:
    """Stream-fold one committed Pod JSONL objective log read-only with bounded memory.

    Returns None when the file has zero committed literal-LF entries (valid empty file left by a
    refused `pod open`, matching Pod's `log._entries`). Handles real multi-MB ledgers cleanly.
    """
    folder = _ObjectiveFolder(namespace=namespace, expected_objective=expected_objective,
                              include_launches=include_launches)
    total_bytes = 0
    while True:
        raw_line = stream.readline(max_line_bytes + 1)
        if not raw_line:
            break
        if len(raw_line) > max_line_bytes:
            raise Problem('pod_log_unreadable', 'Pod objective log line exceeds OS read bound.')
        total_bytes += len(raw_line)
        if total_bytes > max_bytes:
            raise Problem('pod_log_unreadable', 'Pod objective log exceeds OS stream read bound.')
        if not raw_line.endswith(b'\n'):
            break  # Uncommitted trailing crash fragment (matches Pod log._entries).
        try:
            entry = loads(raw_line, parse_int=_bounded_int)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise Problem('pod_log_unreadable', 'Pod objective log contains malformed JSON.') from None
        folder.feed(entry)
    return folder.finalize()


def _stream_objective_from_dir_fd(dir_fd: int, filename: str, *, namespace: str,
                                  objective: str, expected_uid: int,
                                  include_launches: bool = False) -> dict | None:
    """Open and stream-fold one owner-owned regular `.jsonl` file inside `dir_fd` without symlinks."""
    try:
        file_fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    except FileNotFoundError:
        raise Problem('pod_log_missing', 'Pod objective log file does not exist.') from None
    except OSError:
        raise Problem('pod_log_unreadable', 'Pod objective log path could not be opened safely without symlinks.') from None
    try:
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != expected_uid:
            raise Problem('pod_log_unreadable', 'Pod objective log is not an owner-owned regular file.')
        if info.st_size == 0:
            # Legitimate zero-byte file left by a refused Pod open (non-objective, not an error).
            return None
        if info.st_size > OBJECTIVE_LOG_STREAM_LIMIT:
            raise Problem('pod_log_unreadable', 'Pod objective log exceeds OS stream read bound.')
        with os.fdopen(file_fd, 'rb') as stream:
            file_fd = -1
            return fold_objective_stream(stream, namespace=namespace, expected_objective=objective,
                                         include_launches=include_launches)
    except Problem:
        raise
    except OSError:
        raise Problem('pod_log_unreadable', 'Pod objective log could not be read.') from None
    finally:
        if file_fd >= 0:
            os.close(file_fd)


def read_objective_log(objectives_dir: pathlib.Path, namespace: str, objective: str, *,
                       owner_uid: int | None = None, allow_empty: bool = False) -> dict | None:
    """Stream-read and fold one Pod objective JSONL log safely without symlinks or Pod writes.

    Supports multi-MB ledgers via bounded streaming (up to `OBJECTIVE_LOG_STREAM_LIMIT`). When
    `allow_empty` is True, returns None for a legitimate zero-byte / empty file; otherwise raises
    Problem('pod_log_empty', ...).
    """
    if not isinstance(namespace, str) or not NAME.fullmatch(namespace):
        raise Problem('pod_repository_mismatch', 'Invalid Pod objective namespace.')
    if not isinstance(objective, str) or not NAME.fullmatch(objective):
        raise Problem('pod_row_malformed', 'Invalid Pod objective identifier.')
    ns_path = pathlib.Path(objectives_dir) / namespace
    dir_fd = _open_dir_no_follow(ns_path)
    if dir_fd is None:
        raise Problem('pod_log_missing', 'Pod objective namespace directory does not exist.')
    expected_uid = os.getuid() if owner_uid is None else owner_uid
    try:
        folded = _stream_objective_from_dir_fd(
            dir_fd, f'{objective}.jsonl', namespace=namespace, objective=objective, expected_uid=expected_uid,
        )
    finally:
        os.close(dir_fd)
    if folded is None:
        if allow_empty:
            return None
        raise Problem('pod_log_empty', 'Pod objective log contains no committed entries.')
    return folded


def read_all_objective_logs(objectives_dir: pathlib.Path, *,
                            owner_uid: int | None = None,
                            include_launches: bool = False) -> tuple[list[dict], list[dict]]:
    """Stream-read and fold every Pod objective JSONL log across all namespaces without symlinks or writes.

    Returns `(folded_logs, problems)`. Legitimate zero-byte files (from a refused `pod open`) are
    skipped cleanly without error, and real-size (>2 MiB) ledgers are streamed within bounded memory.
    Symlinks, wrong-owner files, and malformed logs are recorded in `problems` so callers fail closed.
    """
    root = pathlib.Path(objectives_dir)
    if not root.is_absolute():
        raise Problem('pod_state_home_invalid', 'Pod objectives root must be an absolute path.')
    root_fd = _open_dir_no_follow(root)
    if root_fd is None:
        return [], []

    expected_uid = os.getuid() if owner_uid is None else owner_uid
    folded: list[dict] = []
    problems: list[dict] = []
    try:
        try:
            ns_names = sorted(os.listdir(root_fd))
        except OSError as exc:
            raise Problem('pod_log_unreadable', f'Cannot scan Pod objectives root: {exc}') from None
        for ns_name in ns_names:
            try:
                ns_st = os.lstat(ns_name, dir_fd=root_fd)
            except OSError as exc:
                if NAME.fullmatch(ns_name):
                    problems.append({'namespace': ns_name, 'objective': '*',
                                     'code': 'pod_log_unreadable', 'message': f'Cannot stat namespace: {exc}'})
                continue
            if stat.S_ISLNK(ns_st.st_mode):
                if NAME.fullmatch(ns_name):
                    problems.append({'namespace': ns_name, 'objective': '*',
                                     'code': 'pod_log_unreadable', 'message': 'Namespace directory is a symlink.'})
                continue
            if not stat.S_ISDIR(ns_st.st_mode) or not NAME.fullmatch(ns_name):
                continue
            try:
                ns_fd = os.open(ns_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root_fd)
            except OSError as exc:
                problems.append({'namespace': ns_name, 'objective': '*',
                                 'code': 'pod_log_unreadable', 'message': f'Cannot open namespace safely: {exc}'})
                continue
            try:
                try:
                    file_names = sorted(os.listdir(ns_fd))
                except OSError as exc:
                    problems.append({'namespace': ns_name, 'objective': '*',
                                     'code': 'pod_log_unreadable', 'message': f'Cannot list namespace: {exc}'})
                    continue
                count = 0
                for fname in file_names:
                    if not fname.endswith('.jsonl'):
                        continue
                    count += 1
                    if count > MAX_OBJECTIVE_LOGS:
                        problems.append({'namespace': ns_name, 'objective': fname[:-6][:80],
                                         'code': 'pod_report_unreadable',
                                         'message': 'Namespace exceeds bounded log count.'})
                        break
                    obj_id = fname[:-6]
                    if not NAME.fullmatch(obj_id):
                        problems.append({'namespace': ns_name, 'objective': obj_id[:80],
                                         'code': 'pod_row_malformed', 'message': 'Invalid objective filename.'})
                        continue
                    try:
                        rec = _stream_objective_from_dir_fd(
                            ns_fd, fname, namespace=ns_name, objective=obj_id, expected_uid=expected_uid,
                            include_launches=include_launches,
                        )
                        if rec is not None:
                            folded.append(rec)
                    except Problem as exc:
                        problems.append({'namespace': ns_name, 'objective': obj_id,
                                         'code': exc.code, 'message': str(exc)})
            finally:
                os.close(ns_fd)
    finally:
        os.close(root_fd)
    return folded, problems
