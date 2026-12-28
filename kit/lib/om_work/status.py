"""Generated OS status status, refreshed by the existing monitor; never an authority.

Adapted from the former Workboard build.py's GitHub, requests and release gathering.
Curated rows, step files, screen/process guesses and artifact publishing are excluded.
All output is replaceable projection of the named sources, with explicit reading gaps.
"""
from __future__ import annotations

import collections
import concurrent.futures
from contextlib import contextmanager
from contextvars import ContextVar
import datetime as dt
import fcntl
from functools import cached_property, partial
from hashlib import sha256
from html import escape, unescape
import json
import math
import os
import pathlib
import re
import stat
import time
from types import SimpleNamespace
from urllib.parse import quote, unquote

import om_admin_store as st
import om_agents
import om_core as c
import om_settings
from om_redact import credential_literals, sanitize
from om_pod_reads import (LIMIT as POD_READ_LIMIT, Problem, Row, assignment_roles, assignment_roles_result,
                          batch_assignment_roles_result, loads as pod_loads, valid_status_decisions)
from om_shared_fmt import LEGACY_STORAGE_TZ, MONTHS, TIME_FORWARD_SKEW, _ROLLOUT_NAME, display_tz, short_time, zone_suffix

CHINA = display_tz()

MAX_AGE = 360  # six-minute freshness contract for the shared snapshot
DIGEST_OUTCOMES = {'succeeded': 'completed', 'completed-after-cancel': 'completed', 'failed': 'failed',
                   'interrupted': 'interrupted', 'unknown': 'outcome unknown'}
ROOT = c.VAR / 'monitor'
ISSUE_FIELDS = 'number,title,url,repository,createdAt,updatedAt'
CLOSED_ISSUE_LIMIT = 1000      # GitHub answers no more for one search
CLOSED_PAGE_ROWS = 100         # GitHub's largest page
QUIET_SECONDS = 600
PANE_BATCH = 4
PANE_BUDGET = 29
RELEASE_NOTE_LIMIT = 1024
RELEASE_RECEIPT_LIMIT = 512
SNAPSHOT_MAX_BYTES = 4 * 1024 * 1024
RELEASE_VERSION = r'[0-9]{1,4}(?:\.[0-9]{1,4}){2}(?:[-+][0-9A-Za-z.-]{1,32})?'
RELEASE_ISSUE = re.compile(r'(?<![\w./-])((?:[\w.-]+/[\w.-]+|pod)?#[1-9][0-9]{0,6})(?!\d)', re.I)
PANE_GAP = 'Pod pane activity: some current bindings or explanations could not be verified'
PRIVATE_WHY = re.compile(
    r'''(?ix)
    \b[\w.-]*(?:password|passwd|passphrase|token|secret|api[_-]?key|private[_-]?key|access[_-]?key)["']?\s*[:=]
    | \b(?:proxy-authorization|authorization|x-api-key|x-auth-token|api-key|private-token|x-access-token|cookie|set-cookie)\s*[:=]
    | [?&](?:[\w-]*signature|sig|x-amz-credential|x-goog-credential|x-amz-security-token|access_token|token|code|key)\s*=
    ''')
PRIVATE_CARD_TEXT = re.compile(
    r'(?i)\b(?:ce[12q]:|oq-[a-f\d]{24}\b|op-[a-f\d]{12}\b|(?:term|run|ctx|task)_[\w-]+|tg://|'
    r'(?:t|telegram)\.me/)|/home/[^/\s]+/(?:worktrees|dev)/')


def _is_private_card_text(plain: str) -> bool:
    """True when text contains private IDs or worktree/dev paths under /home or the configured home."""
    if PRIVATE_CARD_TEXT.search(plain):
        return True
    home_str = str(c.validated_home(om_settings.core_snapshot()['home']))
    return bool(re.search(re.escape(home_str) + r'/(?:worktrees|dev)/', plain))
ISSUE_WHY = (
    r'map(.why = ((.body // "") | split("\n") | map(sub("\r$"; "")) | '
    r'[range(length) as $i | .[$i] as $line | '
    r'if ($line | test("(?i)^why:[[:space:]]*")) then ($line | sub("(?i)^why:[[:space:]]*"; "")) '
    r'elif ($line | test("(?i)^#{1,6}[[:space:]]+why( it exists)?[[:space:]]*$")) '
    r'then (.[$i + 1:] | join("\n") | ltrimstr("\n") | split("\n\n")[0] | split("\n#")[0]) '
    r'else empty end] | if length == 1 and (.[0] | utf8bytelength) <= 480 then .[0] else "" end) | del(.body))'
)
CLOSED_ISSUE_PAGE = (            # no total when GitHub itself cut the search short
    '{total: (if .incomplete_results then null else .total_count end), '
    'rows: (.items | map({number, title, url: .html_url, '
    'repository: (.repository_url | split("/") | {name: .[-1], nameWithOwner: (.[-2:] | join("/"))}), '
    'createdAt: .created_at, updatedAt: .updated_at, closedAt: .closed_at, body}) | ' + ISSUE_WHY + ')}'
)


def line(value, limit=200):
    text = sanitize(' '.join(str(value or '').split()))[0]
    if len(text) <= limit:
        return text
    head = text[:limit - 1]
    return (head.rsplit(' ', 1)[0] if ' ' in head else head) + '…'


def _is_valid_utf8(value):
    """True only for strings that encode cleanly as UTF-8 without coercing surrogates."""
    if not isinstance(value, str):
        return False
    try:
        value.encode('utf-8')
        return True
    except UnicodeEncodeError:
        return False


def _valid_utf8_text(value):
    """Strip unpaired surrogates so display strings encode cleanly as UTF-8."""
    if not isinstance(value, str):
        return ''
    try:
        value.encode('utf-8')
        return value
    except UnicodeEncodeError:
        return value.encode('utf-8', errors='ignore').decode('utf-8')


def _utf8_line(value, limit=200):
    """Sanitize one display string to valid UTF-8 single-line text."""
    return line(_valid_utf8_text(value), limit)


def issue_why(value):
    if not isinstance(value, str):
        return ''
    # Markdown delimiters can hide an inline assignment from the general literal detector.
    plain = unescape(unquote(value)).replace(chr(96), '').replace('\\', '')
    clean = sanitize(value)[0]
    if PRIVATE_WHY.search(plain) or credential_literals(plain) or clean != value:
        return ''
    return line(clean, 300)


def bound_pane(item, read):
    """Correlate the Run and exact local native terminal in one Orca runtime."""
    reply = read('orchestration', 'run-show', '--id', item['run'])
    runtime = _dict(reply.get('_meta')).get('runtimeId')
    run = _dict(_dict(reply.get('result')).get('run')) if reply.get('ok') is True else {}
    generation = run.get('consumer_generation')
    if (run.get('id') != item['run'] or not isinstance(runtime, str) or not runtime
            or type(generation) is not int or generation < 0):
        return None
    handle = run.get('coordinator_handle')
    if not isinstance(handle, str) or not re.fullmatch(r'term_[A-Za-z0-9-]{1,96}', handle):
        return None
    if item.get('terminal', handle) != handle or item.get('orca_runtime', runtime) != runtime:
        return False
    reply = read('terminal', 'show', '--terminal', handle)
    pane = _dict(_dict(reply.get('result')).get('terminal')) if reply.get('ok') is True else {}
    if (_dict(reply.get('_meta')).get('runtimeId') != runtime
            or type(pane.get('connected')) is not bool
            or any(not isinstance(pane.get(k), str) or not pane[k]
                   for k in ('handle', 'incarnationId', 'worktreePath', 'executionHostId', 'tabId', 'leafId'))):
        return None
    if (pane['handle'] != handle or pane['worktreePath'] != item['worktree'] or pane['executionHostId'] != 'local'
            or pane['incarnationId'] != item.get('incarnation', pane['incarnationId'])
            or pane['connected'] and pane.get('orphaned') is not False
            or pane['connected'] and item.get('agent') and item['agent'] != pane.get('agentIdentity')
            or item.get('branch') and str(pane.get('branch')).removeprefix('refs/heads/') != item['branch']):
        return False
    return pane, runtime, generation


def _dict(value):
    return value if isinstance(value, dict) else {}


def _unique_native_ids(rows, key):
    ids = [_dict(row).get(key) for row in rows]
    return all(isinstance(ident, str) and ident for ident in ids) and len(set(ids)) == len(ids)


def _pane_incarnation(terminal):
    values = (terminal.get('ptyId'), terminal.get('incarnationId'))
    return ':'.join(values) if all(isinstance(value, str) and value for value in values) else ''


ANALYST_WORKER_RELEASE_STATES = {
    'active': ('not_requested',),
    'reclaimable': ('not_requested',),
    'retained': ('not_requested', 'retained'),
    'release_pending': ('requested', 'releasing'),
}


def _owned_analyst_worker(listed, task, detail, runtime):
    endpoint = _dict(detail.get('terminal'))
    worker = _dict(detail.get('worker'))
    dispatch = _dict(detail.get('dispatch'))
    resource = _dict(detail.get('terminalResource'))
    listed_resource = _dict(listed.get('resource'))
    options = _dict(worker.get('startOptions'))
    routes = _dict(options.get('launch'))
    agent = endpoint.get('agentIdentity')
    task_status = task.get('status')
    ident, handle, worktree = listed['dispatchId'], endpoint.get('handle'), endpoint.get('worktreeId')
    incarnation = _pane_incarnation(endpoint)
    release = ANALYST_WORKER_RELEASE_STATES.get(listed['terminalState'], ())
    requested, effective = routes.get('requested'), routes.get('effective')
    reused_terminal = (options.get('terminal') == handle and 'agent' in options and options['agent'] is None
                       and requested == {'agent': None, 'model': None, 'effort': None})
    if reused_terminal:
        provider_matches = _dict(effective).get('agent') == agent
    else:
        provider_matches = (options.get('agent') == agent
                            and all(route is None or _dict(route).get('agent') == agent
                                    for route in (requested, effective)))
    return (bool(handle and worktree and incarnation and resource.get('id'))
            and isinstance(agent, str) and bool(agent) and provider_matches
            and _dict(detail.get('observation')).get('status') == 'live'
            and _dict(_dict(detail.get('projection')).get('liveness')).get('verdict') == 'live'
            and worker.get('dispatchId') == resource.get('ownerDispatchId') == dispatch.get('id') == ident
            and listed.get('dispatchStatus') == dispatch.get('status') == task.get('status')
            and listed.get('agentTerminalHandle') == worker.get('agentTerminalHandle') == resource.get('terminalHandle')
            == dispatch.get('assigneeHandle') == handle
            and (task.get('assignee_handle') == handle
                 or task_status in ('completed', 'failed') and task.get('assignee_handle') is None)
            and worker.get('worktreeId') == resource.get('worktreeId') == worktree
            and worker.get('runtimeEpoch') == resource.get('endpointId') == runtime
            and resource.get('endpointIncarnation') == dispatch.get('processIncarnation') == incarnation
            and resource.get('ownershipState') == 'owned'
            and resource.get('releaseState') in release
            and all(resource.get(key) == listed_resource.get(key) for key in (
                'id', 'ownerDispatchId', 'terminalHandle', 'worktreeId', 'endpointId', 'endpointIncarnation',
                'ownershipState', 'releaseState')))


def _analyst_worker_inventory(read, run, limit):
    workers = []
    for state in ANALYST_WORKER_RELEASE_STATES:
        listed = read('orchestration', 'worker-list', '--run', run, '--terminal-state', state,
                      '--limit', str(max(1, limit - len(workers))))
        if (c.orca_worker_page_problem(listed) or listed['page']['hasMore']
                or _dict(listed.get('scope')).get('run') != run
                or any(worker.get('terminalState') != state for worker in listed['workers'])):
            return [], {}
        workers.extend(listed['workers'])
        if len(workers) > limit:
            return [], {}
    if (not workers or not all(_unique_native_ids(workers, key) for key in ('dispatchId', 'agentTerminalHandle', 'taskId'))
            or not _unique_native_ids([worker.get('resource') for worker in workers], 'id')):
        return [], {}
    tasks = []
    for state in {worker.get('dispatchStatus') for worker in workers} & {'dispatched', 'completed', 'failed'}:
        result = read('orchestration', 'task-list', '--run', run, '--status', state, '--brief')
        rows = result.get('tasks')
        if (result.get('runId') != run or not isinstance(rows, list) or len(rows) > 64
                or type(result.get('count')) is not int or result['count'] != len(rows)
                or any(result.get(key) is not None and result[key] is not False for key in ('truncated', 'hasMore'))
                or result.get('nextCursor') is not None or result.get('partialHostErrors') not in (None, [])
                or not _unique_native_ids(rows, 'id') or any(row.get('status') != state for row in rows)):
            return [], {}
        tasks.extend(rows)
    if (not _unique_native_ids(tasks, 'id')
            or not _unique_native_ids([task for task in tasks if task.get('dispatch_id') is not None], 'dispatch_id')):
        return [], {}
    by_task = {task['id']: task for task in tasks}
    for worker in workers:
        task = by_task.get(worker['taskId'], {})
        if task.get('run_id') != run or task.get('status') != worker.get('dispatchStatus'):
            return [], {}
    return workers, by_task


def _dated(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


@contextmanager
def _record_read_lock(store, *, wait=True):
    """Read a coherent overlay, optionally giving up immediately when a writer holds the store."""
    fd = os.open(store.lock_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('Store lock unavailable')
        fcntl.flock(fd, fcntl.LOCK_SH if wait else fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


_CARD_HTML_TAG = re.compile(r'</?(?:b|i|code)>', re.I)
_LEADING_CARD_BOLD = re.compile(r'^\s*<b>(.*?)</b>', re.I | re.S)
_SHORT_NAME_TRAILING = frozenset({
    'a', 'an', 'and', 'at', 'by', 'for', 'from', 'in', 'of', 'on', 'or', 'the', 'to', 'with',
})


def _plain_card_text(value):
    """Strip flat Telegram card HTML tags into plain words while preserving non-tag text."""
    raw = str(value or '').strip()
    if not raw:
        return ''
    from om_owner_requests import Refused, render_owner_html
    try:
        return render_owner_html(raw, limit=max(2400, len(raw)))[1]
    except Refused:
        return _CARD_HTML_TAG.sub('', raw)


def _card_headline(value):
    """Extract the short Workboard title from an opted-in HTML card."""
    raw = str(value or '').strip()
    if not raw:
        return ''
    match = _LEADING_CARD_BOLD.match(raw)
    if match and match.group(1).strip():
        return ' '.join(_plain_card_text(match.group(1)).split())
    plain = _plain_card_text(raw)
    first = next((part.strip() for part in plain.splitlines() if part.strip()), '')
    if not first:
        return ''
    head = re.split(r'(?<=[.!?])\s+', first, maxsplit=1)[0]
    return ' '.join(head.split())


def _short_name(value, max_words=5):
    """Derive a clean 2-5 word plain name from an existing title without mid-word truncation."""
    text = sanitize(' '.join(str(value or '').split()))[0]
    if not text:
        return ''
    for sep in (': ', ' — ', ' - '):
        if sep in text:
            prefix = text.split(sep, 1)[0].strip(' :;,-–—')
            words = prefix.split()
            if 2 <= len(words) <= max_words:
                return ' '.join(words)
    words = text.split()[:max_words]
    while len(words) > 2 and words[-1].rstrip('.,:;!?-–—').casefold() in _SHORT_NAME_TRAILING:
        words.pop()
    if words:
        words[-1] = words[-1].rstrip(':,;-–—')
    return ' '.join(w for w in words if w)


def _ref_label(row):
    ident = sanitize(str(row.get('id') or ''))[0]
    short = _short_name(row.get('item') or row.get('title') or '')
    return f'{ident} ({short})' if ident and short else ident


def _owner_card_title(row, decision, *, full=False):
    from om_owner_requests import text

    question = text(row.get('question'))
    # A confirmation's body includes private operation args, bindings and the sender's quoted reason.
    # Its sealed capability has already passed the same validator that the relay uses.
    if decision.get('type') == 'confirm':
        return ('Settle an operation whose outcome is unknown' if decision['capability'] == 'admin.resolve'
                else 'Confirm ' + decision['capability'])
    plain = unescape(unquote(question)).replace(chr(96), '').replace('\\', '')
    if not issue_why(question) or _is_private_card_text(plain):
        raise ValueError('Owner card question cannot be displayed')
    card = row['card']
    sender = _dict(_dict(row.get('source')).get('observed'))
    private = [card['nonce'], row['delivery']['retry_id'],
               *(sender.get(key) for key in ('handle', 'incarnationId', 'worktreePath', 'tabId', 'leafId'))]
    if (any(isinstance(value, str) and value and value in plain for value in private)
            or re.search(r'(?<!\d)' + str(card['owner']) + r'(?!\d)', plain)):
        raise ValueError('Owner card question contains private data')
    if full:
        if row.get('html') is True:
            from om_owner_requests import render_owner_html
            wire, question = render_owner_html(question)
            if match := _LEADING_CARD_BOLD.match(wire):
                if headline := unescape(match.group(1)).strip():
                    return ' '.join(headline.split())
        return ' '.join(question.strip().splitlines()[0].split())
    headline = _card_headline(question) if row.get('html') is True else question.splitlines()[0]
    return line(headline, 160)


def _live_owner_card(row, epoch, now, afk_answered=frozenset()):
    """Return only display facts from an open owner-facing record, before matching the current owner."""
    from om_owner_requests import IDENT, RETIRED_DECISIONS, STATES, consulting, missing_card_receipt

    kind, state = row.get('kind'), row.get('state')
    if kind in ('notice', 'result_owed') or state in STATES[1:]:
        return None
    if (kind not in ('question', 'decision') or state != 'open' or row.get('schema') != 1
            or not isinstance(row.get('id'), str) or not IDENT.fullmatch(row['id'])):
        raise ValueError('Owner request unreadable')
    thread, decision = _dict(row.get('thread')), _dict(row.get('decision'))
    if (row.get('silent') or row.get('followup_of') or row.get('answer_in_tab') or thread.get('route') == 'pod'
            or decision.get('type') in RETIRED_DECISIONS or consulting(row) or row['id'] in afk_answered
            or row.get('decision_origin') in ('om-derived', 'om-lead')):
        return None
    if type(row.get('epoch')) is not int or 'answer' not in row or 'answer_source' not in row:
        raise ValueError('Owner card settlement unavailable')
    if (row['epoch'] != epoch or row['answer'] is not None or row['answer_source'] is not None
            or row.get('answered_at') is not None or row.get('answer_option') is not None):
        return None
    if thread.get('route') not in (('standalone',) if kind == 'question' else ('standalone', 'admin')):
        raise ValueError('Owner card scope unavailable')
    opened, expires = row.get('created_at'), row.get('expires_at')
    if not _dated(opened) or not opened <= now or 'expires_at' not in row or (
            expires is not None and (not _dated(expires) or expires <= opened)):
        raise ValueError('Owner card timing unavailable')
    if expires is not None and expires <= now:
        return None
    card, delivery = _dict(row.get('card')), _dict(row.get('delivery'))
    if delivery.get('final') or delivery.get('invalidated'):
        return None
    if missing_card_receipt(row, now):
        from om_admin import owner_telegram_id

        configured = owner_telegram_id()
        if (not isinstance(configured, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', configured)
                or card.get('owner') not in (None, int(configured))
                or card['status'] == 'sent' and card.get('owner') != int(configured)
                or not isinstance(card.get('nonce'), str) or not re.fullmatch(r'[A-Za-z0-9_-]{22}', card['nonce'])
                or not isinstance(delivery.get('retry_id'), str) or not delivery['retry_id']
                or 'receipt' not in delivery or delivery['receipt'] is not None or delivery.get('attempted_at')):
            raise ValueError('Owner card failure unavailable')
        title = _owner_card_title(dict(row, card=dict(card, owner=int(configured))), decision)
        return {'kind': kind, 'title': title, 'opened_at': opened, 'expires_at': expires, 'work_id': None,
                'not_delivered': True}
    if card.get('status') in ('unsent', 'refused', 'not_required'):
        return None
    followup = _dict(card.get('followup'))
    if ('followup' in card and not isinstance(card['followup'], dict)
            or followup.get('answer_source') and followup.get('state') != 'delivered'
            or followup.get('state') in ('answered', 'unknown')):
        raise ValueError('Owner card follow-up settlement unavailable')
    if (card.get('status') != 'sent' or card.get('edited_state') not in (None, 'open')
            or not isinstance(card.get('nonce'), str) or not re.fullmatch(r'[A-Za-z0-9_-]{22}', card['nonce'])
            or any(type(card.get(key)) is not int or card[key] <= 0 for key in ('message_id', 'owner'))
            or not isinstance(delivery.get('retry_id'), str) or not delivery['retry_id']
            or 'receipt' not in delivery or delivery['receipt'] is not None or delivery.get('attempted_at')
            or 'confirm_operation' in row or 'confirm_refused' in row):
        raise ValueError('Owner card delivery unavailable')
    if 'parts' in card:
        parts = _dict(card['parts'])
        messages = parts.get('message_ids')
        if (parts.get('state') != 'sent' or not isinstance(messages, list) or not messages
                or messages[0] != card['message_id'] or any(type(mid) is not int or mid <= 0 for mid in messages)):
            raise ValueError('Owner card continuation unavailable')
    ship_confirm = (kind == 'question' and row.get('decision_origin') == 'owner-card'
                    and decision.get('type') == 'confirm' and decision.get('capability') == 'dev.release.install')
    if kind == 'decision' or ship_confirm:
        import om_decisions as decisions

        expected_options = decisions.SHIP_OPTIONS if ship_confirm else ['Approve', 'Decline']
        if (decision.get('type') not in ('confirm', 'default') or row.get('decision_origin') != 'owner-card'
                or row.get('options') != expected_options or row.get('decision_seal') != st.digest(decision)
                or expires is None
                or row.get('question') != decisions.render(decision, task=thread.get('task'), issue=thread.get('issue'))):
            raise ValueError('Owner decision unavailable')
        duration = (decisions.confirm_row(decision['capability'], decision['args'])[0]
                    if decision['type'] == 'confirm' else 7 * 86400)
        if row.get('expires_in_s') != duration or abs(expires - opened - duration) > 1:
            raise ValueError('Owner decision expiry unavailable')
    facts = {'kind': kind, 'title': _owner_card_title(row, decision), 'opened_at': opened,
             'expires_at': expires, 'work_id': None}
    if kind == 'decision' or ship_confirm:
        if 'parts' in row:
            raise ValueError('Owner card parts unavailable')
        facts['options'] = list(row['options'])
    elif 'parts' in row:
        from om_owner_requests import Refused as PartRefused
        from om_work.parts import normalized_forms, part_texts, validate_parts

        try:
            checked_parts = validate_parts(row['parts'])
        except PartRefused as error:
            raise ValueError('Owner card parts unavailable') from error
        source = _dict(row.get('source'))
        sender = _dict(source.get('observed'))
        private = [row['id'], card['nonce'], row['delivery']['retry_id'], source.get('answer_run'),
                   _dict(row.get('delivery')).get('rebound_run'), _dict(row.get('delivery')).get('rebound_from_run'),
                   *(sender.get(key) for key in ('handle', 'incarnationId', 'tabId', 'leafId'))]
        owner_re = re.compile(r'(?<!\d)' + str(card['owner']) + r'(?!\d)')
        for piece in part_texts(checked_parts):
            if any(any(isinstance(value, str) and value and value in form for value in private)
                   or owner_re.search(form)
                   for form in normalized_forms(piece)):
                raise ValueError('Owner card parts contain private data')
        facts['parts'] = checked_parts
    return facts


ANSWER_OVERDUE_SECONDS = 15 * 60


def _owner_card_proof(row):
    """Match displays of the same validated card binding across independent reads."""
    card = row['card']
    return sha256(st.canonical(['workboard-owner-card-v1', row['id'], card['nonce'],
                                card['owner'], card['message_id']])).hexdigest()


class _OwnerAnswerRecipientMismatch(ValueError):
    pass


def _owner_answer_text(row, value):
    from om_owner_requests import text

    # Validate as the writer does, then check for private display content. Keep the stored bytes.
    text(value)
    plain = unescape(unquote(value)).replace(chr(96), '').replace('\\', '')
    card, source = row['card'], row['source']
    sender = _dict(source.get('observed'))
    private = (card['nonce'], _dict(row.get('delivery')).get('retry_id'), source.get('answer_run'),
               _dict(row.get('delivery')).get('rebound_run'), _dict(row.get('delivery')).get('rebound_from_run'),
               *(sender.get(key) for key in ('handle', 'incarnationId', 'worktreePath', 'tabId', 'leafId')))
    if (not _is_valid_utf8(value) or sanitize(value)[0] != value or sanitize(plain)[0] != plain
            or PRIVATE_WHY.search(plain) or _is_private_card_text(plain)
            or any(isinstance(item, str) and item and item in plain for item in private)
            or re.search(r'(?<!\d)' + str(card['owner']) + r'(?!\d)', plain)):
        raise ValueError('Owner answer text is private or unreadable')
    return value


def _owner_answer_delivery(row, answered_at, now):
    delivery, state = _dict(row.get('delivery')), row['state']
    retry, attempted = delivery.get('retry_id'), delivery.get('attempted_at')
    if (not isinstance(retry, str) or not retry or 'receipt' not in delivery
            or type(delivery.get('final', False)) is not bool
            or delivery.get('invalidated') not in (None, 'closed', 'expired', 'superseded')
            or (attempted is not None and (not _dated(attempted) or not answered_at <= attempted <= now))):
        return 'unavailable'
    receipt = delivery['receipt']
    if state == 'delivered':
        if delivery.get('afk_confirmed') is True and receipt is None:
            return 'delivered'          # the asking agent got this same answer from AFK mode (#1334)
        # The writer supports both the older terminal receipts and the current Run mailbox receipt.
        if not isinstance(receipt, dict) or receipt.get('request_id') != retry:
            return 'unavailable'
        stage = receipt.get('stage')
        if stage == 'successor_takeover':
            takeover = _dict(row.get('orphan_takeover'))
            if (isinstance(receipt.get('terminal'), str) and receipt['terminal']
                    and isinstance(receipt.get('incarnation'), str) and receipt['incarnation']
                    and takeover.get('terminal') == receipt['terminal']
                    and takeover.get('incarnation') == receipt['incarnation']):
                return 'delivered'
            return 'unavailable'
        if attempted is None:
            return 'unavailable'
        if stage == 'turn_started':
            return 'delivered'
        if stage == 'asker_acknowledged':
            sender = _dict(row['source'].get('observed'))
            if all(isinstance(receipt.get(key), str) and receipt[key] and receipt[key] == sender.get(field)
                   for key, field in (('terminal', 'handle'), ('incarnation', 'incarnationId'))):
                return 'delivered'
        if stage == 'mailbox_delivered':
            target, mail = receipt.get('to'), _dict(delivery.get('mail'))
            recorded_run = row['source'].get('answer_run')
            target_run = target.removeprefix('run:') if isinstance(target, str) else ''
            rebound_ok = (isinstance(delivery.get('rebound_run'), str)
                          and delivery.get('rebound_run') == target_run
                          and delivery.get('rebound_from_run') == recorded_run)
            if (isinstance(target, str) and re.fullmatch(r'run:run_[A-Za-z0-9_-]{1,64}', target)
                    and 'message' in receipt and mail.get('to') == target and mail.get('retry_request') == retry
                    and (recorded_run in (None, target_run) or rebound_ok)):
                return 'delivered'
        return 'unavailable'
    if receipt is not None:
        return 'unavailable'
    if state == 'unknown':
        return 'unknown' if attempted is not None else 'unavailable'
    if state == 'superseded' and isinstance(row.get('orphan_retirement'), dict):
        return 'retired'
    if state == 'answered' and isinstance(delivery.get('orphaned'), dict) and delivery.get('final') is True:
        return 'undelivered'
    if attempted is not None or delivery.get('invalidated') is not None:
        return 'unavailable'
    return 'pending' if state == 'answered' and not delivery.get('final') else 'undelivered'


def _stored_owner_answer(row, epoch, owner, now):
    from om_owner_requests import KINDS, STATES, Refused, consulting, ordinary_reply_card, reply_source_valid

    kind, state = row.get('kind'), row.get('state')
    if kind not in KINDS or state not in STATES or type(row.get('schema')) is not int or row['schema'] != 1:
        raise ValueError('Owner request is unreadable')
    if (kind != 'question' or row.get('decision') is not None or row.get('decision_origin')
            or row.get('silent') or row.get('followup_of') or row.get('answer_in_tab') or row.get('compacted_at')):
        return None
    thread, sender = _dict(row.get('thread')), _dict(row.get('source'))
    if thread.get('route') == 'pod':
        return None
    if thread.get('route') != 'standalone' or sender.get('kind') != 'orca':
        raise ValueError('Owner answer scope is unreadable')
    if not ordinary_reply_card(row) or consulting(row):
        return None
    if type(row.get('epoch')) is not int or row['epoch'] < 1 or row['epoch'] > epoch:
        raise ValueError('Owner answer epoch is unreadable')
    if row['epoch'] != epoch:
        return None
    value, source, answered_at = row['answer'], row['answer_source'], row.get('answered_at')
    if value is None and source is None and answered_at is None and state in ('open', 'closed', 'superseded', 'expired'):
        return None
    # Telegram freshness is checked at ingress. Persistence can occur later than that check.
    if (state == 'open' or not reply_source_valid(source) or not _dated(row.get('created_at'))
            or not _dated(answered_at) or not row['created_at'] <= answered_at <= now):
        raise ValueError('Owner answer evidence is incomplete')
    card = _dict(row.get('card'))
    message, recipient = card.get('message_id'), card.get('owner')
    if (card.get('status') != 'sent' or not isinstance(card.get('nonce'), str)
            or not re.fullmatch(r'[A-Za-z0-9_-]{22}', card['nonce'])
            or type(recipient) is not int or recipient <= 0 or type(message) is not int or message <= 0
            or source['message_id'] < message):
        raise ValueError('Owner answer recipient is unproved')
    if source['message_id'] == message and (not isinstance(row.get('options'), list) or value not in row['options']):
        raise ValueError('Owner answer does not match an offered option')
    media = row.get('answer_media_paths')
    if (value == '' and source['message_id'] > message and isinstance(media, list)
            and len(media) == 1 and isinstance(media[0], str) and media[0]):
        return None  # A photo with no caption has no answer text to display.
    if recipient != owner:
        raise _OwnerAnswerRecipientMismatch
    answer = _owner_answer_text(row, value)
    try:
        question = _owner_answer_text(row, row.get('question'))
        title = line(_card_headline(question) if row.get('html') is True else question.splitlines()[0], 160)
    except (ValueError, Refused):
        title = None
    delivery = _owner_answer_delivery(row, answered_at, now)
    overdue = (None if delivery == 'unavailable'
               else delivery not in ('delivered', 'retired') and now - answered_at >= ANSWER_OVERDUE_SECONDS)
    return {'title': title, 'answer': answer, 'answered_at': answered_at, 'state': state,
            'delivery_status': delivery, 'overdue': overdue, 'card_proof': _owner_card_proof(row)}


def stored_owner_answers(store, *, clock=time.time):
    """Read one current-owner store observation for the Browser Controllers' private answers request.

    Coverage is complete, partial, or unavailable. Unavailable includes a fixed reason. An answer may retain
    safe text even when its title or delivery evidence is unavailable. A null overdue flag means unproved facts.
    """
    from om_admin import owner_telegram_id
    from om_owner_requests import Requests, Refused

    result = {'answers': [], 'coverage': 'unavailable', 'omitted_answers': 0}
    requests = Requests(store)
    reason = 'store'
    try:
        with _record_read_lock(store, wait=False):
            reason = 'control'
            control = _dict(st.read_json(store.state_path, strict=True))
            epoch, mode = control.get('epoch'), control.get('mode')
            if (control.get('schema') != st.SCHEMA or type(epoch) is not int or epoch < 1
                    or mode not in st.MODES or store.foreign()):
                return dict(result, reason=reason)
            if mode == 'stopped':
                return dict(result, reason='stopped')
            reason = 'owner'
            owner = owner_telegram_id()
            if not isinstance(owner, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', owner):
                return dict(result, reason=reason)
            reason = 'store'
            now = clock()
            rows, omitted, mismatched = [], 0, False
            paths = requests.root.iterdir() if requests._directory(create=False) else ()
            for path in paths:
                if not path.name.startswith('oq-') or path.suffix != '.json':
                    continue
                try:
                    row = requests._read(path.stem, strict=True)
                    if row.get('id') != path.stem:
                        raise ValueError('Owner request identity is unproved')
                    if (display := _stored_owner_answer(row, epoch, int(owner), now)) is not None:
                        rows.append((display, row['card']['message_id'], path.stem))
                except _OwnerAnswerRecipientMismatch:
                    mismatched = True
                    omitted += 1
                except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, st.StoreError, Refused):
                    omitted += 1
            reason = 'owner'
            if rows and owner_telegram_id() != owner:
                return dict(result, reason=reason)
    except BlockingIOError:
        return dict(result, reason='busy' if reason == 'store' else reason)
    except (OSError, ValueError, TypeError, RecursionError, st.StoreError, Refused):
        return dict(result, reason=reason)
    messages = collections.Counter(message for _, message, _ in rows)
    rows.sort(key=lambda entry: (entry[0]['delivery_status'] == 'delivered', entry[0]['overdue'] is not True,
                                 -entry[0]['answered_at'], entry[2]))
    answers = [display for display, message, _ in rows if messages[message] == 1]
    if mismatched and not answers:
        return dict(result, reason='owner')
    omitted += len(rows) - len(answers)
    partial = omitted or any(row['title'] is None or row['delivery_status'] == 'unavailable' for row in answers)
    return {'answers': answers, 'coverage': 'partial' if partial else 'complete', 'omitted_answers': omitted}


def _activity(inventory, item, holder):
    from om_admin_fam_pod import complete_local_scope

    pane, runtime, _ = holder
    trees = inventory.get('worktrees')
    if (inventory.get('runtime') != runtime or inventory.get('truncated') is not False
            or not complete_local_scope(inventory.get('hostScope')) or not isinstance(trees, list)
            or inventory.get('totalCount') != len(trees) or any(not isinstance(tree, dict) for tree in trees)):
        return {}
    found = [tree for tree in trees if tree.get('path') == item['worktree'] and tree.get('hostId') == 'local']
    agent = om_agents.normalize(pane.get('agentIdentity'))
    if len(found) != 1 or agent not in om_agents.AGENTS:
        return {}
    return _pane(found[0], {'tab': pane['tabId'], 'leaf': pane['leafId'], 'agent': agent})


def _quiet_pane(pane, activity, at):
    output = pane.get('lastOutputAt')
    if not _dated(output) or output > at * 1000:
        return None
    if pane['connected']:
        started = activity.get('stateStartedAt')
        if activity.get('state') == 'idle' and _dated(started) and started <= at * 1000:
            return ['idle', started, output]
    else:
        cause = _dict(pane.get('exitCause')).get('kind')
        if cause in ('exited', 'signal', 'signaled', 'killed', 'operator_close'):
            return ['ended', cause, output]
    return None


def request_lines(rows, limit=330):
    # Notices ask nothing; answered requests belong to the agent, not j3w1. The handle comes first and only the
    # question is trimmed, so a long question never loses its request id and Telegram card.
    return [line(f"[request {r['id']}; Telegram card {r.get('message_id') or 'not delivered'}] "
                 f"{r.get('project')}/{r.get('task')}:") + ' ' + line(r.get('question'), limit)
            for r in rows if r.get('state') == 'open' and r.get('kind') in ('question', 'decision')]


def finished_line(operations, now, hours=12):
    # Twelve hours is the time between two digests. Reads (class O) are not work done; a refused or safely stopped
    # operation changed nothing. Derived from the operation records alone: no digest history is kept.
    done, failed = 0, collections.Counter()
    for op in operations:
        try:
            age = now - dt.datetime.fromisoformat(op['updated_at']).timestamp()
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if op.get('class') != 'O' and 0 <= age <= hours * 3600:
            done += op.get('state') in ('succeeded', 'completed-after-cancel')
            if op.get('state') in ('failed', 'interrupted', 'unknown') and not st.role_settlement_label(op):
                failed[line(op.get('capability') or 'unnamed', 60)] += 1
    # The two capabilities that failed most make the count actionable without a list.
    top = ', '.join(f'{name} {count}' for name, count in failed.most_common(2))
    return (f'Operations finished in the last {hours} hours: {done} done, {sum(failed.values())} failed or unknown '
            f"({top + '; ' if top else ''}reads not counted).")


def gateway_reading(operations, edge):
    """Latest summary for the accepted target. An unreadable new result supersedes an older observation."""
    if not isinstance(edge, dict) or set(edge) != {'address', 'user', 'host_key'}:
        return None
    latest, reading = None, None
    expected = dict(edge=edge, api_version=c.EDGE_API, capability='edge.health', hostname=None)
    for op in operations:
        if (not isinstance(op, dict) or op.get('capability') != 'edge.health'
                or _dict(op.get('plan')).get('facts') != expected):
            continue
        at = _transition_time(op) or _record_time(op.get('updated_at'))
        if at is None:
            return None
        # A shared ZoneInfo compares wall clocks across a fold. Order observations by instant.
        if latest and at.timestamp() < latest.timestamp():
            continue
        if latest and at.timestamp() == latest.timestamp():
            reading = None
            continue
        latest, reading = at, None
        steps = op.get('steps')
        step = _dict(steps[-1]) if isinstance(steps, list) and steps else {}
        native = _dict(step.get('native'))
        version, ident = native.get('version'), _operation_id(op)
        if (op.get('state') == 'succeeded' and step.get('state') == 'succeeded' and ident
                and isinstance(native.get('checks'), dict)
                and isinstance(version, str) and re.fullmatch(r'[0-9]+[.][0-9]+[.][0-9]+', version)):
            reading = (at, version, ident)
    return reading or ((latest, None, None) if latest else None)


def _gateway_unknown(at):
    return f'unknown (last attempt {MONTHS[at.month - 1]} {at.day} at {at:%H:%M}{zone_suffix()})'


def release_lines(dev, operations, edge=None):
    reading = gateway_reading(operations, edge)
    gateway = 'Gateway version unknown'
    if reading:
        at, version, _ = reading
        if version:
            gateway = f'Gateway {version} observed by edge.health on {MONTHS[at.month - 1]} {at.day} at {at:%H:%M}{zone_suffix()}'
        else:
            gateway = 'Gateway version ' + _gateway_unknown(at)
    installed = _version(dev.get('version')) if dev.get('state') == 'ok' else None
    return ['Dev ' + (installed or 'unknown') + ' · ' + gateway]



def _record_time(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        at = dt.datetime.fromisoformat(value)
        return at.astimezone(display_tz()) if at.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _transition_time(op):
    history = op.get('history')
    transition = _dict(history[-1]) if isinstance(history, list) and history else {}
    return _record_time(transition.get('at')) if transition.get('state') == op.get('state') else None


def _version(value):
    return value if isinstance(value, str) and re.fullmatch(RELEASE_VERSION, value) else None


def _hex(value, length):
    return value if isinstance(value, str) and re.fullmatch(r'[0-9a-f]{%s}' % length, value) else None


def _release_fact(state='unknown', *, version=None, commit=None, tree=None, manifest_digest=None,
                  at=None, source=None, record=None):
    return dict(state=state, version=version, commit=commit, tree=tree, manifest_digest=manifest_digest,
                date=at.date().isoformat() if at else None, source=source, record=record)


def _operation_id(op):
    ident = op.get('id')
    return ident if isinstance(ident, str) and st.OP_ID.fullmatch(ident) else None


def _dev_receipt(op):
    steps = op.get('steps')
    step = _dict(steps[-1]) if isinstance(steps, list) and steps else {}
    native = _dict(step.get('native'))
    facts = _dict(_dict(op.get('plan')).get('facts'))
    release, tx = _dict(native.get('release')), _dict(native.get('transaction'))
    version, commit, tree = _version(release.get('version')), _hex(release.get('commit'), 40), _hex(release.get('tree'), 40)
    digest = _hex(tx.get('manifest_sha256'), 64)
    sha = tx.get('source_sha')
    at = _transition_time(op) or _record_time(tx.get('completed_at'))
    ident = _operation_id(op)
    if (op.get('state') not in ('succeeded', 'completed-after-cancel') or step.get('state') != 'succeeded'
            or not (version and commit and at and ident) or facts.get('commit') != commit
            or facts.get('version') != version or tx.get('status') != 'complete' or tx.get('to_version') != version
            or not isinstance(sha, str) or sha not in (commit[:12], commit)
            or tx.get('manifest_sha256') is not None and digest is None):
        return None
    return at, _release_fact('verified', version=version, commit=commit, tree=tree, manifest_digest=digest,
                             at=at, source='dev.release.install', record=ident)


def _dev_history(dev, operations, tx, gaps):
    dev = _dict(dev) if _dict(dev).get('state') == 'ok' else {}
    version, commit = _version(dev.get('version')), _hex(dev.get('source_commit'), 40)
    tree, digest = _hex(dev.get('source_tree'), 40), _hex(dev.get('manifest_digest'), 64)
    current, prior, matching = _release_fact(), [], []
    tx = _dict(tx)
    for op in operations:
        if op.get('capability') != 'dev.release.install':
            continue
        found = _dev_receipt(op)
        if not found:
            continue
        at, receipt = found
        if commit and receipt['commit'] == commit:
            if (receipt['version'] != version or tree and receipt['tree'] and tree != receipt['tree']
                    or digest and receipt['manifest_digest'] and digest != receipt['manifest_digest']):
                gaps.append('Dev install receipts: conflicting release identity')
                continue
            if version and digest:
                matching.append(found)
                continue
        prior.append(found)
    if version and commit and digest:
        current = _release_fact('verified', version=version, commit=commit, tree=tree, manifest_digest=digest,
                                source='release.json')
        newer = max((at.timestamp() for at, _ in prior), default=None)
        at, ident, sha = _record_time(tx.get('completed_at')), _hex(tx.get('id'), 32), tx.get('source_sha')
        tx_digest, tx_version = _hex(tx.get('manifest_sha256'), 64), _version(tx.get('to_version'))
        if (at and ident and tx.get('role') == 'dev' and tx.get('status') == 'complete' and tx_digest and tx_version
                and (_hex(sha, 12) or _hex(sha, 40))):
            if sha in (commit[:12], commit) and tx_version == version and tx_digest == digest:
                matching.append((at, _release_fact('verified', at=at, source='release-update-status.json', record=ident)))
            elif newer is None or at.timestamp() > newer:
                newer = at.timestamp()
        matching.sort(key=lambda row: row[0].timestamp(), reverse=True)
        if matching and (newer is None or matching[0][0].timestamp() > newer):
            _, receipt = matching.pop(0)
            current.update({k: receipt[k] for k in ('date', 'source', 'record')})
        else:
            gaps.append('Dev current release: no matching dated install receipt')
        prior.extend(row for row in matching if row[1]['source'] == 'dev.release.install')
    elif version:
        current = _release_fact('observed', version=version, source='release.json')
        gaps.append('Dev current release: full installed identity unavailable')
    else:
        gaps.append('Dev current release: installed identity unavailable')
    return current, prior


def _age_text(seconds):
    whole = max(0, int(seconds))
    if whole < 60:
        return f'{whole}s'
    if whole < 3600:
        minutes, rem = divmod(whole, 60)
        return f'{minutes}m {rem}s' if rem else f'{minutes}m'
    if whole < 86400:
        hours, rem = divmod(whole, 3600)
        minutes = rem // 60
        return f'{hours}h {minutes}m' if minutes else f'{hours}h'
    days, rem = divmod(whole, 86400)
    hours = rem // 3600
    return f'{days}d {hours}h' if hours else f'{days}d'


def _release_history(dev, operations, dev_receipt=None):
    """Keep dated dev receipts independent of release publication and gateway observations."""
    gaps = ['Release notes unavailable', 'Dev install history: limited to retained native receipts']
    if not isinstance(operations, list):
        gaps.append('Release operations: retained records unavailable')
        operations = []
    current, prior = _dev_history(dev, [op for op in operations if isinstance(op, dict)], dev_receipt, gaps)
    if len(prior) > RELEASE_RECEIPT_LIMIT:
        gaps.append('Dev install history: receipt limit reached')
    prior.sort(key=lambda row: row[0].timestamp(), reverse=True)
    return dict(notes=[], current={'dev': current},
                history={'dev': [receipt for _, receipt in prior[:RELEASE_RECEIPT_LIMIT]]},
                gaps=list(dict.fromkeys(gaps)))



def _read_dev_receipt(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC), 'rb') as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('Unprotected release transaction')
        raw = f.read(128 * 1024 + 1)
        if len(raw) > 128 * 1024:
            raise ValueError('Oversize release transaction')
        return json.loads(raw)


def _dev_install_days(now):
    """Read bounded recent dev receipts. Days before the first receipt have no install coverage."""
    from om_release import read_sweep_ready

    marker = read_sweep_ready() or {}
    today = dt.datetime.fromtimestamp(now, display_tz()).date()
    window = today - dt.timedelta(days=13)
    installs = collections.defaultdict(dict)
    first, complete = today, True
    for entry in marker.get('history', []):
        row = _dict(entry)
        at = _record_time(row.get('completed_at'))
        commit = _hex(row.get('source_commit'), 40)
        if not (at and at.timestamp() <= now and commit and _version(row.get('version'))):
            complete = False
            continue
        day = at.date()
        first = min(first, day)
        if day >= window:
            installs[day][commit] = row['version']
    if not installs and first == today:
        return {}
    return {day.isoformat(): {'count': len(installs[day]) if complete or installs[day] else None,
                              'versions': list(installs[day].values()), 'lower_bound': not complete or day == first}
            for i in range(14) if (day := window + dt.timedelta(days=i)) >= first}


ORCA_SERVICE_PROCS = pathlib.Path('/sys/fs/cgroup/om.slice/om-workloads.slice/orca-serve.service/cgroup.procs')


def running_orca_release(procs=ORCA_SERVICE_PROCS, root=None):
    """The Orca version the Orca service runs, read without starting a process: om_orca_update's `current` link names
    a release under `releases/`, its VERSION marker agrees, and a process of the service's cgroup runs that release's
    `orca-ide`. None when any of them does not hold."""
    import om_orca_update
    root = pathlib.Path(root) if root is not None else pathlib.Path(om_orca_update.ROOT)
    try:
        link = root / 'current'
        target = link.resolve(strict=True)
        if not link.is_symlink() or target.parent != root / 'releases':
            return None
        tag = target.name
        if (root / 'VERSION').read_text(encoding='utf-8').strip() != tag:
            return None
        expected = (target / 'orca-ide').resolve(strict=True)
        pids = pathlib.Path(procs).read_text(encoding='ascii').split()
    except (OSError, ValueError):
        return None
    for raw in pids[:4096]:
        try:
            if raw.isdigit() and pathlib.Path('/proc', raw, 'exe').resolve(strict=True) == expected:
                return _version(tag.removeprefix('v'))
        except OSError:
            continue
    return None


def _verified_pod_versions():
    from om_toolchain import observe

    try:
        observation = observe('pod', execute=False)
    except RecursionError:  # malformed install record
        return {}
    version = _version(observation['value']) if observation['state'] == 'present' else None
    return {'Pod': version} if version else {}


def _os_catalog(native):
    """Read only on the slow timer. Keep remote prose out of the shared snapshot."""
    import om_kit
    from om_monitor import Monitor
    releases = om_kit.release_catalog()
    if not releases:
        raise ValueError('No published OS release found')
    latest = None
    if any(row.get('prerelease') is False for row in releases):
        latest = _dict(om_kit._release_api('releases/latest')).get('tag_name')
        if not any(r['tag_name'] == latest and r.get('prerelease') is False for r in releases):
            raise ValueError('Inconsistent GitHub Latest release')
    rows = []
    for item in releases[:RELEASE_NOTE_LIMIT]:
        version = item['tag_name'][1:]
        at = _record_time(item.get('published_at'))
        commit = _hex(item.get('target_commitish'), 40)
        if not at or type(item.get('prerelease')) is not bool or not commit:
            raise ValueError('Incomplete GitHub release identity')
        label = 'Pre-release' if item['prerelease'] else 'Latest' if item['tag_name'] == latest else 'Published'
        rows.append(dict(version=version, commit=commit, label=label, date=at.date().isoformat()))
    installed = om_kit.installed_release()
    if installed['state'] == 'ok' and _hex(installed.get('source_commit'), 40):
        main = om_kit.release_ref('heads/main')
        live = main == installed['source_commit']
        if not live:
            live = Monitor._release_commit_live(native, main, {'installed': installed})
        rows[0].update(main=main, installed=installed['source_commit'],
                       disposition='released' if live else 'merged' if live is False else 'not checked')
    return rows


def _add_os_catalog(board, rows, current, gap):
    """Only a verified local receipt can mark a catalog row as installed."""
    installed = current.get('version') if current.get('state') == 'verified' else None
    catalog = []
    for row in rows:
        if (not isinstance(row, dict) or not _version(row.get('version')) or not _hex(row.get('commit'), 40)
                or not isinstance(row.get('date'), str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', row['date'])):
            continue
        version = row['version']
        label = row.get('label')
        if label not in ('Latest', 'Published', 'Pre-release'):
            continue
        active = installed == version and current.get('commit') == row['commit']
        if installed == version and not active:
            board['release_catalog_gap'] = 'Release catalog: installed commit differs from GitHub.'
            continue
        title = ('Last seen as ' if gap else '') + label + ' · ' + row['commit'][:12]
        if (not gap and installed and row.get('installed') == current.get('commit')
                and _hex(row.get('main'), 40) and row.get('disposition') in ('merged', 'released', 'not checked')):
            title += ' · main ' + row['main'][:12] + ' ' + row['disposition']
        entry = dict(id='os:' + version, product='OS', version=version, date=row.get('date'),
                     title=title, summary=title, issues=[], dev='now' if active else None)
        if not gap:
            entry['publication'] = 'prepared' if label == 'Pre-release' else 'published'
            entry['prerelease'] = label == 'Pre-release'
        catalog.append(entry)
    if any(row['dev'] == 'now' for row in catalog):
        board['release_rows'] = [row for row in board['release_rows'] if row['product'] != 'OS']
    board['release_rows'].extend(catalog)


class Sources:
    # The retired report API still returns an empty compatibility mapping.
    idle_reports_available = False
    _native_halted = False
    _native_halt_unit = None
    _halt_lock = None
    _cached_inputs = None
    _cache_now = None
    refresh_coordinator_titles = False
    closed_known = ()            # the last good reading's closed issues, so a refresh asks only for what changed

    def __init__(self, admin, *, page=False, cached_inputs=None, now=None):
        from om_admin_fam_pod import Native
        self.admin, self.native = admin, Native('os')
        self.page = page
        self._native_halted = False
        self._native_halt_unit = None
        self._halt_lock = threading.Lock()
        self._cached_inputs = cached_inputs
        self._cache_now = now
        self._cache_gaps = []
        self._cache_gap_lock = threading.Lock()

    def _record_cache_gap(self, gap):
        if not gap:
            return
        with self._cache_gap_lock:
            if gap not in self._cache_gaps:
                self._cache_gaps.append(gap)

    def _now_ts(self):
        return time.time() if self._cache_now is None else float(self._cache_now)

    def _mark_cleanup_unknown_unit(self, unit=None):
        name = _observe_unit(unit)
        lock = getattr(self, '_halt_lock', None)
        if lock is not None:
            with lock:
                self._native_halted = True
                if name is not None and self._native_halt_unit is None:
                    self._native_halt_unit = name
        else:
            self._native_halted = True
            if name is not None and self._native_halt_unit is None:
                self._native_halt_unit = name

    def _mark_cleanup_unknown(self, error):
        self._mark_cleanup_unknown_unit(getattr(error, 'unit', None))

    def _native_call(self, argv, *, native=None, **kwargs):
        from om_hermes_broker import ReadCleanupUnknown

        if self._native_halted:
            raise ValueError('Native reads halted')
        target = self.native if native is None else native
        try:
            return target.call(argv, **kwargs)
        except ReadCleanupUnknown as error:
            self._mark_cleanup_unknown(error)
            raise

    def _native_orca(self, *words, native=None, **kwargs):
        from om_hermes_broker import ReadCleanupUnknown

        if self._native_halted:
            raise ValueError('Native reads halted')
        target = self.native if native is None else native
        try:
            return target.orca(*words, **kwargs)
        except ReadCleanupUnknown as error:
            self._mark_cleanup_unknown(error)
            raise

    def _reads(self, native=None, board=None):
        target = self.native if native is None else native
        return Reads(
            target,
            {'gaps': []} if board is None else board,
            on_halt=self._mark_cleanup_unknown_unit,
            is_halted=lambda: self._native_halted,
        )

    def command(self, argv):
        rc, out, _ = self._native_call(argv, timeout=12, bounded_read=True)
        if rc != 0 or len(out) > 1024 * 1024:
            raise ValueError('Source unavailable')
        return json.loads(out)

    def release_tool_versions(self):
        from om_hermes_broker import ReadCleanupUnknown

        installed = {}
        if not self._native_halted:
            try:
                rc, raw, _ = self._native_call(self.native.hb.pod_command('--version'), timeout=3, bounded_read=True)
                if type(rc) is int and rc == 0 and isinstance(raw, (bytes, bytearray)) and len(raw) <= 64:
                    installed['Pod'] = _version(raw.decode().strip())
            except ReadCleanupUnknown:
                raise
            except Exception:
                pass
        if not self._native_halted:
            try:
                reply = self._native_orca('status', timeout=3, bounded_read=True)
                runtime = _dict(_dict(reply.get('result')).get('runtime'))
                if (reply.get('ok') is True and runtime.get('reachable') is True and runtime.get('runtimeId')
                        and runtime['runtimeId'] == _dict(reply.get('_meta')).get('runtimeId')):
                    installed['Orca'] = _version(line(runtime.get('appVersion'), 64).removeprefix('v'))
            except ReadCleanupUnknown:
                raise
            except Exception:
                pass
        if not installed.get('Orca'):
            # the confined status read has about a second of the read budget, often too little for a fresh unit and
            # Orca's CLI: then the running release is read without starting anything (running_orca_release)
            running = running_orca_release()
            if running:
                installed['Orca'] = running
        if not installed.get('Pod'):
            installed.update(_verified_pod_versions())
        return installed

    @cached_property
    def owner_requests(self):
        from om_owner_requests import Requests
        return Requests(self.admin.store).rows()

    @cached_property
    def page_owner_requests(self):
        from om_owner_requests import Requests

        requests = Requests(self.admin.store)
        if not requests._directory(create=False):
            return []
        with _record_read_lock(requests.store, wait=not self.page):
            return requests._rows()

    def owner_wait_requests(self, idents):
        """Read owner-request records for active owner:<oq> waits; isolate per-file corruption from healthy records."""
        from om_owner_requests import IDENT, Requests

        want = sorted({ident for ident in idents if isinstance(ident, str) and IDENT.fullmatch(ident)})
        if not want:
            return {}
        try:
            rows = self.page_owner_requests if self.page else self.owner_requests
        except (OSError, ValueError, KeyError, TypeError, AttributeError, st.StoreError):
            pass
        else:
            if isinstance(rows, list):
                return rows
        requests = Requests(self.admin.store)
        try:
            if not requests._directory(create=False):
                return {}
            with _record_read_lock(requests.store, wait=not self.page):
                out = {}
                for ident in want:
                    try:
                        out[ident] = requests._read(ident, strict=True)
                    except (OSError, ValueError, KeyError, TypeError, st.StoreError):
                        out[ident] = None
                return out
        except (OSError, ValueError, KeyError, TypeError, AttributeError, st.StoreError):
            return None

    def live_owner_cards(self, now):
        """Page only. Keep private records in process for exact association and report incomplete readings."""
        from om_admin import owner_telegram_id
        from om_owner_requests import afk_delivered

        try:
            rows = self.page_owner_requests
            if not isinstance(rows, list):
                raise ValueError('Owner requests unavailable')
            if not rows:
                return [], 'complete'
            store = self.admin.store
            control = st.read_json(store.state_path)
            epoch, mode = _dict(control).get('epoch'), _dict(control).get('mode')
            if type(epoch) is not int or epoch < 1 or mode not in st.MODES or store.foreign():
                raise ValueError('Owner request epoch unavailable')
        except (OSError, ValueError, KeyError, TypeError, AttributeError, st.StoreError):
            return [], 'unavailable'
        if mode == 'stopped':
            return [], 'complete'
        cards, coverage, owner = [], 'complete', None
        afk_answered = afk_delivered(rows)
        messages = collections.Counter()
        for row in rows:
            try:
                display = _live_owner_card(_dict(row), epoch, now, afk_answered)
                if display is None:
                    continue
                if display.get('not_delivered'):
                    mid = row['card'].get('message_id')
                    if type(mid) is int and mid > 0:
                        messages[mid] += 1
                    cards.append((display, row))
                    continue
                if owner is None:
                    configured = owner_telegram_id()
                    if not isinstance(configured, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', configured):
                        raise ValueError('Owner identity unavailable')
                    owner = int(configured)
                if row['card']['owner'] != owner:
                    raise ValueError('Owner card belongs to a different recipient')
                cards.append((display, row))
                messages[row['card']['message_id']] += 1
            except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, st.StoreError):
                coverage = 'partial'
        if any(count > 1 for count in messages.values()):
            coverage = 'partial'
            cards = [(card, row) for card, row in cards
                     if card.get('not_delivered') or messages[row['card']['message_id']] == 1]
        cards.sort(key=lambda entry: (entry[0]['opened_at'], entry[1]['id']))
        return cards, coverage

    @cached_property
    def owner_card_tasks(self):
        return ()

    @cached_property
    def recovery_records(self):
        from om_orca_resume import _manifests
        return _manifests(self.admin.store.root / 'orca-resume')

    @cached_property
    def wakes(self):
        try:
            rows = st.read_json(self.admin.store.root / 'watch.json')['rows']
        except FileNotFoundError:
            return {}
        if not isinstance(rows, dict) or any(not isinstance(row, dict) for row in rows.values()):
            raise ValueError('Wake inventory unreadable')
        return {key: row for key, row in rows.items() if key.startswith('wake:')}

    @cached_property
    def stale_waits(self):
        root = getattr(getattr(self.admin, 'store', None), 'root', None)
        if root is None:
            return None
        try:
            doc = st.read_json(pathlib.Path(root) / 'watch.json')
        except FileNotFoundError:
            return None
        if not isinstance(doc, dict):
            raise ValueError('Watch record unreadable')
        report = doc.get('stale_waits')
        control = self.admin.store.state()
        if control.get('mode') != 'normal' or not isinstance(report, dict) or report.get('epoch') != control.get('epoch'):
            return None
        return report

    @cached_property
    def watch_weekly_counters(self):
        root = getattr(getattr(self.admin, 'store', None), 'root', None)
        if root is None:
            return None
        try:
            doc = st.read_json(pathlib.Path(root) / 'watch.json')
        except (FileNotFoundError, OSError, ValueError, st.StoreError):
            return None
        if not isinstance(doc, dict):
            return None
        counters = doc.get('weekly_counters')
        return counters if isinstance(counters, dict) else None

    @cached_property
    def delivery_weekly_counters(self):
        import om_delivery_admission as admission
        from om_start_ready import StartReadyEnv

        try:
            owner_uid = c.uidgid()[0]
        except (KeyError, OSError):
            owner_uid = None
        path = StartReadyEnv().resolved_state_dir() / admission.WEEKLY_COUNTERS
        return admission.read_weekly_counters_file(path, owner_uid=owner_uid)

    def issues(self, args, fields, *, open_issues=False):
        try:
            rows = self.command(args + ['--json', fields + ',body', '--jq', ISSUE_WHY])
        except ValueError:
            if self._native_halted:
                raise
            rows = self.command(args + ['--json', fields])
        result = self._issue_rows(rows)
        if open_issues:
            self.github_at = time.time()
        return result

    @staticmethod
    def _issue_rows(rows):
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError('Malformed GitHub issue list')
        return [dict({key: value for key, value in row.items() if key != 'body'}, why=issue_why(row.get('why')))
                for row in rows]

    def closed_issues(self, since):
        """The issues closed since this day, last changed first, one GitHub page per bounded read (#1356).

        One question for a whole busy week outlasts the running time a bounded read has. The pages end at the rows
        already known, once known and new rows together are exactly as many as GitHub counts."""
        known = {row['url']: row for row in self.closed_known if (row['closedAt'] or '') >= since}
        rows, total = {}, 0
        for page in range(1, CLOSED_ISSUE_LIMIT // CLOSED_PAGE_ROWS + 1):
            reply = self.command(['gh', 'api', '-X', 'GET', 'search/issues',
                                  '-f', f'q=user:{c.GITHUB_USER} type:issue state:closed closed:>={since}',
                                  '-f', 'sort=updated', '-f', 'order=desc',
                                  '-F', f'per_page={CLOSED_PAGE_ROWS}', '-F', f'page={page}', '--jq', CLOSED_ISSUE_PAGE])
            if not isinstance(reply, dict) or type(reply.get('total')) is not int:
                raise ValueError('Malformed GitHub issue list')
            total = reply['total']
            # A row that moved between two pages counts once.
            found = {row.get('url'): row for row in self._issue_rows(reply.get('rows'))}
            rows.update(found)
            if len(known | rows) == total and any(known.get(url) == row for url, row in found.items()):
                rows = known | rows
            if page * CLOSED_PAGE_ROWS >= total or len(rows) == total:
                break
        self.closed_missing = max(0, total - len(rows))
        return list(rows.values())

    def idle_sender(self, item, deadline):
        """Whether Orca still binds this live incarnation to the report's Run."""
        from om_hermes_broker import ReadCleanupUnknown

        if self._native_halted:
            return None

        def read(*args):
            remaining = deadline - time.monotonic()
            if remaining < 0.001 or self._native_halted:
                return {}
            try:
                reply = self.native.orca(
                    *args, timeout=min(2, remaining), bounded_read=True,
                    deadline=deadline, min_timeout=0.001,
                )
            except ReadCleanupUnknown as error:
                self._mark_cleanup_unknown(error)
                raise
            except (OSError, ValueError, TimeoutError):
                return {}
            return reply['result'] if reply.get('ok') and isinstance(reply.get('result'), dict) else {}

        run = read('orchestration', 'run-show', '--id', item['run']).get('run')
        if not isinstance(run, dict) or run.get('id') != item['run']:
            return None
        if run.get('coordinator_handle') != item['terminal']:
            return False
        pane = read('terminal', 'show', '--terminal', item['terminal']).get('terminal')
        if not isinstance(pane, dict) or type(pane.get('connected')) is not bool:
            return None
        # An explicitly selected objective retains the verified caller pane separately.
        pane_worktree = item.get('pane_worktree', item['worktree']) if item.get('role') == 'coordinator' else item['worktree']
        return (pane['connected'] and pane.get('worktreePath') == pane_worktree
                and pane.get('handle') == item['terminal'] and pane.get('incarnationId') == item['incarnation'])

    def holder(self, item, deadline):
        from om_hermes_broker import ReadCleanupUnknown

        if self._native_halted:
            return None

        def read(*args):
            remaining = deadline - time.monotonic()
            if remaining < MIN_READ_SECONDS or self._native_halted:
                return {}
            try:
                return self.native.orca(
                    *args, timeout=min(2.5, remaining), bounded_read=True,
                    deadline=deadline, min_timeout=MIN_READ_SECONDS,
                )
            except ReadCleanupUnknown as error:
                self._mark_cleanup_unknown(error)
                raise
            except (OSError, ValueError, TimeoutError):
                return {}

        return bound_pane(item, read)

    def activity(self, *, timeout=12):
        from om_hermes_broker import ReadCleanupUnknown
        from om_orca_names import ORCA_SNAPSHOT_LIMIT
        if self._native_halted:
            raise ValueError('Orca activity halted')
        try:
            reply = self.native.orca('worktree', 'ps', '--limit', str(ORCA_SNAPSHOT_LIMIT),
                                     timeout=timeout, bounded_read=True)
        except ReadCleanupUnknown as error:
            self._mark_cleanup_unknown(error)
            raise
        if reply.get('ok') is not True or not isinstance(reply.get('result'), dict):
            raise ValueError('Orca activity unavailable')
        return dict(reply['result'], runtime=_dict(reply.get('_meta')).get('runtimeId'))

    def agent_terminals(self, *, deadline=None):
        if self._native_halted:
            return [], None, False
        reads = self._reads()
        if deadline is not None:
            reads.deadline = min(reads.deadline, deadline)
        inventory = _inventory(reads, 'terminals')
        self.agent_terminals_at = time.time()
        return inventory

    def agent_run_holders(self, runtime, runs, *, deadline=None):
        if self._native_halted:
            return {}
        reads = self._reads()
        if deadline is not None:
            reads.deadline = min(reads.deadline, deadline)
        reads.runtime = runtime
        return {run: reads.run_coordinator(run) for run in runs}

    def coordinator_objective_context(self, row):
        from om_pod_reads import objective_title_context

        return objective_title_context(row, home=c.HOME, owner_uid=c.uidgid()[0])

    def rename_coordinator_tab(self, project, pane, title, runtime, reads):
        from om_admin_fam_pod import Native
        from om_work.board import _same_agent_terminal
        from om_orca_names import apply

        reply = reads.orca('terminal', 'show', '--environment', 'local', '--terminal', pane['handle'])
        current = _dict(_dict(reply.get('result')).get('terminal'))
        if (reply.get('ok') is not True or _dict(reply.get('_meta')).get('runtimeId') != runtime
                or not _same_agent_terminal(pane, current) or current.get('title') != pane['title']):
            return
        try:
            state = self.admin.store.state()
        except st.StoreError:
            return
        remaining = reads.remaining()
        if not state.get('setup') or state.get('mode') != 'normal' or remaining < MIN_READ_SECONDS:
            return

        def write(*args):
            result = Native(project).orca(*args, '--environment', 'local', write=True, timeout=min(5, remaining))
            if result.get('ok') is not True:
                raise ValueError('Orca refused the coordinator title.')

        apply(pane['worktreePath'], {'tab_title': title}, terminal=pane['handle'], orca=write)

    def agent_assignment_roles(self, pod, project):
        """Project the assignment detail carried by the current Pod inventory row."""
        if self._native_halted:
            return _PodAssignmentRoles({}, read_ok=False, read_reason='native_halted')
        return _display_assignment_roles(batch_assignment_roles_result(pod, c.owner_repo(project)))

    def agent_worker(self, dispatch, *, timeout=2, deadline=None):
        from om_hermes_broker import ReadCleanupUnknown

        if self._native_halted:
            return {}
        kwargs = {'timeout': max(0.1, float(timeout)), 'bounded_read': True}
        if deadline is not None:
            rem = deadline - time.monotonic()
            call_timeout = min(float(timeout), rem)
            if not (call_timeout >= MIN_READ_SECONDS):
                return {}
            kwargs.update(timeout=call_timeout, deadline=deadline, min_timeout=MIN_READ_SECONDS)
        try:
            return self.native.orca('orchestration', 'worker-show', '--dispatch', dispatch, **kwargs)
        except ReadCleanupUnknown as error:
            self._mark_cleanup_unknown(error)
            raise

    def agent_roster(self, *, roster_path=None, orca_db=None, now=None):
        """Read the existing resident native roster if its private companion contract verifies cleanly.

        Zero SQLite connections, zero subprocesses, zero new store/cache. Fails closed (returns None)
        on missing, inaccessible, malformed, stale, future, replaced/changed DB, or mid-read-changed state.
        """
        from om_work import live_feed
        from om_work import wake

        if self._native_halted:
            return None
        if roster_path is not None:
            rpath = pathlib.Path(roster_path)
        else:
            store_root = getattr(getattr(getattr(self, 'admin', None), 'store', None), 'root', None)
            if store_root is None:
                return None
            if pathlib.Path(store_root) != (c.VAR / 'admin'):
                rpath = pathlib.Path(store_root).parent / 'monitor' / 'roster.json'
            else:
                rpath = live_feed.ROSTER_PATH
        odb = pathlib.Path(orca_db) if orca_db is not None else live_feed.ORCA_DB_PATH
        now_ts = self._now_ts() if now is None else float(now)
        return wake.read_verified_roster(rpath, orca_db=odb, now=now_ts)

    def agent_analyst_run(self, runtime, handle, topic=None, *, timeout=2, deadline=None):
        from om_coordinator_launch import analyst_run_binding
        from om_hermes_broker import ReadCleanupUnknown

        if self._native_halted:
            return None
        if timeout is None:
            return None
        budget_timeout = min(2.0, float(timeout))
        if not (budget_timeout >= MIN_READ_SECONDS):
            return None
        if deadline is None:
            effective_deadline = time.monotonic() + budget_timeout
            call_timeout = budget_timeout
        else:
            rem = deadline - time.monotonic()
            if not (rem >= MIN_READ_SECONDS):
                return None
            effective_deadline = deadline
            call_timeout = min(budget_timeout, rem)
        try:
            reply = self.native.orca(
                'orchestration', 'run-current', '--from', handle,
                timeout=call_timeout, bounded_read=True,
                deadline=effective_deadline, min_timeout=MIN_READ_SECONDS,
            )
        except ReadCleanupUnknown as error:
            self._mark_cleanup_unknown(error)
            raise
        if reply.get('ok') is True and _dict(reply.get('_meta')).get('runtimeId') == runtime:
            return analyst_run_binding(_dict(_dict(reply.get('result')).get('run')), handle, topic)
        return None

    def agent_analyst_workers(self, runtime, analysts, *, deadline=None):
        from om_coordinator_launch import analyst_run_binding
        from om_work.board import _same_agent_terminal

        if self._native_halted:
            return []
        reads = self._reads()
        if deadline is not None:
            reads.deadline = min(reads.deadline, deadline)

        def observed(reply):
            return (_dict(reply.get('result')) if reply.get('ok') is True
                    and _dict(reply.get('_meta')).get('runtimeId') == runtime else {})

        def read(*words):
            return observed(reads.orca(*words, timeout=2))

        remaining, found = 8, []
        for parent, terminal, topic, adopted in analysts[:8]:
            if self._native_halted:
                break
            handle = terminal['handle']
            def current_run():
                result = read('orchestration', 'run-current', '--from', handle)
                binding = analyst_run_binding(_dict(result.get('run')), handle, None if adopted else topic)
                return binding if adopted is None or binding == adopted else None

            owner = current_run()
            if self._native_halted:
                break
            incarnation = _pane_incarnation(terminal)
            if owner is None or not incarnation:
                continue
            run, generation = owner
            workers, by_task = _analyst_worker_inventory(read, run, remaining)
            if self._native_halted:
                break
            if not workers or not by_task:
                continue
            pane = terminal['tabId'] + ':' + terminal['leafId']
            matched = []
            for worker in workers:
                if self._native_halted:
                    break
                task = by_task.get(worker['taskId'], {})
                dispatch = worker['dispatchId']
                task_dispatch = task.get('dispatch_id')
                if (worker.get('runId') != run or task.get('run_id') != run
                        or (task_dispatch != dispatch
                            and not (task.get('status') in ('completed', 'failed') and task_dispatch is None))
                        or task.get('created_by_terminal_handle') != handle or task.get('created_by_pane_key') != pane
                        or task.get('created_by_process_incarnation') != incarnation
                        or type(task.get('created_by_run_generation')) is not int
                        or task['created_by_run_generation'] != generation
                        or not re.fullmatch(r'ctx_[A-Za-z0-9-]{1,96}', dispatch)):
                    continue
                reply = reads.orca('orchestration', 'worker-show', '--dispatch', dispatch, timeout=2)
                if self._native_halted:
                    break
                if _owned_analyst_worker(worker, task, observed(reply), runtime):
                    matched.append((parent, terminal, run, task['id'], dispatch, task.get('task_title'), reply))
                remaining -= 1
            if self._native_halted:
                break
            current = _dict(read('terminal', 'show', '--terminal', handle).get('terminal'))
            if self._native_halted:
                break
            if (_same_agent_terminal(terminal, current) and current.get('worktreeId') == terminal.get('worktreeId')
                    and _pane_incarnation(current) == incarnation and current_run() == owner):
                found.extend(matched)
            if not remaining:
                break
        return found

    def digest_observation(self, now):
        return _digest_display(now)

    def pool_config(self):
        from om_hermes_broker import ReadCleanupUnknown

        read = getattr(self.native, 'eligible_routes', None)
        if self._native_halted or read is None:
            return None
        try:
            return read(timeout=2, bounded_read=True)
        except ReadCleanupUnknown as error:
            self._mark_cleanup_unknown(error)
            return None

    @cached_property
    def work_snapshot(self):
        return None

    def status_history(self, item):
        return []

    def observe_pod(self, item, inventory, deadline):
        """Check the exact listed Pod 0.22 objective between two reads of the same Orca holder."""
        from om_admin_fam_pod import Native
        from om_hermes_broker import ReadCleanupUnknown

        if self._native_halted:
            return {}
        before = self.holder(item, deadline)
        remaining = deadline - time.monotonic()
        if not before or remaining < .001 or self._native_halted:
            return {}
        # The retained CE start can still prove a holder while Pod's objective read is unavailable.
        unknown = {'holder': before, 'state': 'unknown'} if item.get('start_operation') else {}
        native = self.native if item['project'] == self.native.project else Native(item['project'])
        argv = native.hb.pod_command('status', '--objective', item['objective'], '--local', '--json')
        try:
            rc, out, _ = native.call(argv, cwd=str(c.HOME / 'dev' / item['project']),
                                     timeout=min(12, remaining), bounded_read=True)
        except ReadCleanupUnknown as error:
            self._mark_cleanup_unknown(error)
            raise
        if rc != 0 or len(out) > POD_READ_LIMIT or time.monotonic() >= deadline:
            return unknown
        try:
            pod = _dict(pod_loads(out))
        except (ValueError, RecursionError):
            return unknown
        if not valid_status_decisions(pod) or any(pod.get(key) != item[key] for key in ('objective', 'run', 'branch')):
            return unknown
        pod_state = pod.get('state')
        if pod_state not in ('open', 'closed', 'dropped'):
            return unknown

        pane = before[0]
        fresh = {}
        if pod_state == 'open' and pane['connected']:
            remaining = deadline - time.monotonic()
            if remaining < .001:
                return unknown
            fresh = self.activity(timeout=min(5, remaining))
        after = self.holder(item, deadline)
        keys = ('handle', 'incarnationId', 'tabId', 'leafId', 'agentIdentity', 'connected', 'exitCause')
        if (not after or time.monotonic() >= deadline or before[1:] != after[1:]
                or any(pane.get(k) != after[0].get(k) for k in keys)):
            return {}
        if pod_state != 'open':
            return {'state': 'closed'}
        result = {'holder': after, 'state': 'unknown'}
        if isinstance(pod.get('assignment_records'), list):
            result['review_evidence'] = st.digest([pod.get('target'), pod['assignment_records']])
            raw_notes = pod.get('reviewer_notes')
            notes = {}
            for note in raw_notes[:10] if isinstance(raw_notes, list) else ():
                parsed = re.fullmatch(r'- (a[1-9][0-9]*) \((pass|fail)\): ([^\r\n]{1,300})', note) if isinstance(note, str) else None
                if parsed:
                    aid, verdict, reason = parsed.groups()
                    notes[aid] = None if aid in notes else (verdict, reason)
            result['review_notes'] = notes
        rounds = _dict(pod.get('review_rounds'))
        if (all(type(rounds.get(k)) is int for k in ('failed', 'cap', 'rescope_left', 'auto_round_left'))
                and rounds['failed'] >= rounds['cap'] > 0
                and rounds['rescope_left'] in (0, 1) and rounds['auto_round_left'] in (0, 1)
                and 'review_evidence' in result):
            result['review_limit'] = {k: rounds[k] for k in ('failed', 'cap', 'rescope_left', 'auto_round_left')}
        at = time.time()
        state = {}
        if pane['connected']:
            state = _activity(fresh, item, after)
            earlier = _activity(inventory, item, before)
            if not state or any(state.get(k) != earlier.get(k) for k in ('state', 'stateStartedAt', 'waitingOn')):
                return result
            started = state.get('stateStartedAt')
            if not _dated(started) or started > at * 1000:
                return result
            if state.get('state') == 'working':
                return dict(result, state='working')
            if state.get('state') == 'waiting':
                waiting = state.get('waitingOn')
                if isinstance(waiting, str) and waiting.strip().lower() not in ('', 'unknown', 'none'):
                    return dict(result, state='explained')
                return result
        elif not item.get('start_operation'):
            return result
        if pane.get('lastOutputAt') != after[0].get('lastOutputAt'):
            return result
        quiet = _quiet_pane(after[0], state, at)
        if quiet:
            result.update(state=quiet[0], at=at, quiet=quiet)
        return result

    def explained(self, item, holder, now):
        """An exact owner request, an existing Run wake, or protected recovery for this same objective."""
        from om_orca_resume import Hold, coordinator_binding, owed, source_binding
        from om_owner_requests import same_sender

        pane = holder[0]
        if not pane['connected'] and not pane.get('agentIdentity'):
            pane = dict(pane, agentIdentity=item.get('agent'))
        epoch = self.admin.state().get('epoch')
        if type(epoch) is not int or epoch < 1:
            return None
        for row in self.owner_requests:
            source = _dict(row.get('source'))
            expiry = row.get('expires_at')
            sender = _dict(source.get('observed'))
            if (row.get('epoch') == epoch and row.get('state') == 'open' and row.get('kind') in ('question', 'decision')
                    and (expiry is None or _dated(expiry) and expiry > now)
                    and source.get('kind') == 'orca' and source.get('answer_run') in (None, item['run'])
                    and same_sender(sender, pane) and all(sender.get(k) == pane[k] for k in ('tabId', 'leafId'))):
                return True
        for row in self.wakes.values():
            if row.get('epoch') == epoch and (
                    row.get('run') == item['run'] or row.get('to') == 'run:' + item['run']):
                if row.get('state') == 'waiting' and (_dated(row.get('due')) or
                        isinstance(row.get('ci_run'), str) and _dated(row.get('expires')) and row['expires'] > now):
                    return True
                if row.get('state') == 'sending' and str(row.get('subject', '')).startswith('Watch: your wake · '):
                    return True
                return None
        for manifest in self.recovery_records:
            if manifest.get('epoch') != epoch or not owed(manifest):
                continue
            if manifest.get('capture_error'):
                return None
            for entry in manifest['entries']:
                if (entry.get('state') in ('verified', 'left_to_coordinator') or entry.get('disposition') == 'duplicate'
                        or (entry.get('worktree'), entry.get('handle'), entry.get('incarnation')) !=
                           (item['worktree'], pane['handle'], pane['incarnationId'])):
                    continue
                binding = entry['binding']
                if binding.get('run') != item['run']:
                    continue
                if coordinator_binding(entry):
                    objective = binding['objective']
                    if (objective['objective'], objective['branch']) != (item['objective'], item['branch']):
                        continue
                elif entry.get('kind') != 'coordinator' or binding.get('operation') != item.get('start_operation'):
                    return None
                try:
                    source_binding(self.admin, manifest, entry)
                except Hold:
                    return None
                return True
        return False

    def __call__(self, name):
        if name == 'releases':
            if self._cached_inputs is not None or self._native_halted:
                raise ValueError('Release reads require the slow refresh')
            return _os_catalog(self.native)
        if name == 'github':
            if self._cached_inputs is not None:
                from om_work import slow_inputs
                rows, obs, gap = slow_inputs.read_github(self._cached_inputs, self._now_ts())
                if rows is None:
                    raise ValueError('GitHub cache unavailable')
                self.github_at = obs
                self._record_cache_gap(gap)
                return rows
            return self.issues(['gh', 'search', 'issues', '--owner', c.GITHUB_USER, '--state', 'open', '--limit', '1000'],
                               ISSUE_FIELDS + ',labels', open_issues=True)
        if name == 'closed':           # the Workboard's done lane (#362): the last week's closed issues
            if self._cached_inputs is not None:
                from om_work import slow_inputs
                rows, _obs, gap = slow_inputs.read_closed(self._cached_inputs, self._now_ts())
                if rows is None:
                    raise ValueError('GitHub closed cache unavailable')
                self._record_cache_gap(gap)
                return rows
            from om_work.board import closure_cutoff
            since = dt.datetime.fromtimestamp(closure_cutoff(self._now_ts()), dt.timezone.utc).date().isoformat()
            from om_work.slow_inputs import closed_missing_gap
            rows = self.closed_issues(since)
            self._record_cache_gap(closed_missing_gap(self.closed_missing))
            return rows
        if name == 'pod':
            from om_hermes_broker import ReadCleanupUnknown
            if self._native_halted:
                raise ValueError('Pod read halted')
            try:
                return self.native.pod_objectives(timeout=12)
            except ReadCleanupUnknown as error:
                self._mark_cleanup_unknown(error)
                raise
        if name == 'orca':
            return self.activity()
        if name == 'requests':
            from om_owner_requests import needs_you
            return needs_you(self.owner_requests)
        if name == 'roles':
            from om_roles_thin import RoleRecords
            records = RoleRecords(self.admin.store)
            root = getattr(records, 'root', None)
            if isinstance(root, pathlib.Path):
                try:
                    info = root.stat()
                except FileNotFoundError:
                    info = None
                if info is not None:
                    if not stat.S_ISDIR(info.st_mode):
                        raise NotADirectoryError('roles')
                    for path in sorted(root.iterdir(), key=lambda p: p.name):
                        if not path.name.endswith('.json'):
                            continue
                        try:
                            row = st.read_json(path)
                        except FileNotFoundError:
                            continue
                        if not isinstance(row, dict):
                            raise ValueError('Malformed role record')
            return records.rows()
        if name == 'operations':
            return self.admin.store.list(strict=True)
        if name == 'work':
            return []
        if name == 'idle-reports':
            return {}
        if name == 'recovery':
            from om_orca_resume import owed
            try:
                return [row['id'] for row in self.recovery_records if owed(row)]
            except (AttributeError, RecursionError):
                raise ValueError('Malformed recovery manifest') from None
        if name == 'stale_waits':
            return self.stale_waits
        if name == 'watch_weekly_counters':
            return self.watch_weekly_counters
        if name == 'delivery_weekly_counters':
            return self.delivery_weekly_counters
        if name == 'dev':
            from om_kit import installed_release
            return installed_release()
        if name == 'edge':
            from om_admin_fam_edge import check_target
            return check_target((self.admin.policy or {}).get('edge'))
        if name == 'dev-release-receipt':
            from om_release import RECORD
            return _read_dev_receipt(RECORD)
        if name == 'dev-install-days':
            return _dev_install_days(self._now_ts())
        raise ValueError('Unknown source')


def _sanitize_pod_route(route):
    if not isinstance(route, dict):
        return None
    clean = dict(route)
    if 'fallback_tag' in clean:
        clean['fallback_tag'] = line(clean['fallback_tag'], 64)
    if 'fallback_reason' in clean:
        clean['fallback_reason'] = line(clean['fallback_reason'], 200)
    return clean


class _PodAssignmentRoles(dict):
    """Private typed dict carrying exact Pod objective detail read status while staying dict-compatible."""
    __slots__ = ('read_ok', 'read_reason')

    def __init__(self, roles=(), *, read_ok: bool, read_reason: str = ''):
        super().__init__(roles)
        self.read_ok = bool(read_ok)
        self.read_reason = str(read_reason or '')


def _pod_assignment_roles(pod, detail):
    return _display_assignment_roles(assignment_roles_result(pod, detail))


def _display_assignment_roles(parsed):
    if not parsed.ok:
        return _PodAssignmentRoles({}, read_ok=False, read_reason=parsed.reason)
    out = {}
    for assignment, role in parsed.roles.items():
        entry = dict(role, title=line(issue_why(role['title']), 160))
        if 'requested_route' in entry:
            entry['requested_route'] = _sanitize_pod_route(entry['requested_route'])
        if 'effective_route' in entry:
            entry['effective_route'] = _sanitize_pod_route(entry['effective_route'])
        if 'route_skips' in entry:
            entry['route_skips'] = [
                dict(skip, route=line(skip['route'], 174), detail=line(skip['detail'], 200))
                for skip in entry['route_skips']
            ]
        out[assignment] = entry
    return _PodAssignmentRoles(out, read_ok=True, read_reason=parsed.reason)


def generate(read, *, now=None, previous=None, silent_proofs=None):
    now = time.time() if now is None else now
    data, gaps = {}, []
    names = ('github', 'pod', 'orca', 'closed', 'requests', 'roles', 'operations', 'dev')
    # Four bounded readers; no model, transcript or new operation is started.
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        futures = {name: pool.submit(read, name) for name in names}
        for name, future in futures.items():
            if name == 'closed':
                # Workboard history reads share the bounded source pool with open issues.
                # Keep a failed reading so the renderer won't repeat it.
                try:
                    value = future.result()
                    data[name] = value if isinstance(value, list) else None
                except Exception:
                    data[name] = None
                continue
            try:
                value = future.result()
                expected = dict if name in ('orca', 'dev') else list
                if not isinstance(value, expected):
                    raise ValueError('Unknown source shape')
                data[name] = value
            except Problem as error:
                gaps.append('Pod: ' + line(error.code))
            except Exception as exc:
                if name == 'roles':
                    from om_work.live_feed import safe_role_error
                    gaps.append(safe_role_error(exc))
                else:
                    gaps.append(('GitHub' if name == 'github' else name.title()) + ': unknown')
    cache_gaps = getattr(read, '_cache_gaps', None)
    if isinstance(cache_gaps, list) and cache_gaps:
        lock = getattr(read, '_cache_gap_lock', None)
        if lock is not None:
            with lock:
                copied_gaps = list(cache_gaps)
        else:
            copied_gaps = list(cache_gaps)
        for gap in copied_gaps:
            if gap not in gaps:
                gaps.append(gap)
    owner = str(om_settings.core_snapshot()['owner_name'])
    needs_heading = f'Needs {owner}'
    sections = {needs_heading: [], 'Running / open': [], 'Paused / held': [], 'Versions': []}
    brief = []
    try:
        sections[needs_heading] = request_lines(data['requests'])
        brief = request_lines(data['requests'], 140)
    except (KeyError, TypeError):
        pass
    # A source that could not be read is already one gap above; only a source that was read can have a wrong shape.
    if 'orca' in data:
        rows = data['orca'].get('worktrees')
        if not isinstance(rows, list):
            gaps.append('Orca: unknown shape')
        else:
            from om_admin_fam_pod import complete_local_scope
            if data['orca'].get('truncated') is not False or not complete_local_scope(data['orca'].get('hostScope')):
                gaps.append('Orca: incomplete')
            malformed = False
            for row in rows:
                if not isinstance(row, dict):
                    malformed = True
                    continue
                raw_agents = row.get('agents')
                if raw_agents is not None and (not isinstance(raw_agents, list)
                                               or any(not isinstance(agent, dict) for agent in raw_agents)):
                    malformed = True
                if not any(row.get(key) for key in ('agents', 'liveTerminalCount', 'unverifiableTerminalCount')):
                    continue
                repo = _valid_utf8_text(row.get('repo')) if isinstance(row.get('repo'), str) else row.get('repo')
                display = (_valid_utf8_text(row.get('displayName'))
                           if isinstance(row.get('displayName'), str) else row.get('displayName'))
                raw_status = row.get('status')
                row_status = (_valid_utf8_text(raw_status).strip() or 'unknown') if isinstance(
                    raw_status, str) else (raw_status or 'unknown')
                raw_verdict = row.get('terminalVerdict')
                verdict = (_valid_utf8_text(raw_verdict).strip() or 'unknown') if isinstance(
                    raw_verdict, str) else (raw_verdict or 'unknown')
                count = row.get('unverifiableTerminalCount')
                shown_count = (_valid_utf8_text(count).strip() or 'unknown') if isinstance(count, str) else (
                    count if count is not None else 'unknown')
                sections['Running / open'].append(_utf8_line(
                    f'{repo}: {display} '
                    f'(Orca status={row_status}; terminal={verdict}; unverifiable={shown_count})'))
            if malformed:
                gaps.append('Orca: unknown shape')
    if 'pod' in data:
        try:
            pod = data['pod']
            if any(not isinstance(row, Row) for row in pod):
                raise ValueError('Pod inventory shape')
            for row in pod:
                if row.problem:
                    gaps.append('Pod: ' + line(row.objective + ' ' + row.problem))
                else:
                    sections['Running / open'].append(line(f"{row.repository}: Pod {row.objective} "
                        f"[open; Run {row.run or 'unknown'}; PR {row.pr or 'none'}]"))
        except (TypeError, ValueError):
            gaps.append('Pod: unknown shape')
    for row in data.get('roles', []):
        if row.get('state') in ('parked', 'unknown', 'failed'):
            sections['Paused / held'].append(line(f"{row.get('project') or 'programme'} {row.get('role')}: "
                f"{row.get('state')} (role record; reason {row.get('reason') or 'not recorded'})"))
    for row in data.get('operations', []):
        if row.get('state') in ('running', 'starting', 'requested', 'planned'):
            sections['Running / open'].append(line(f"{row['id']}: {row.get('capability')} — {row['state']}"))
        elif row.get('state') in ('unknown', 'cancel-requested'):
            sections['Paused / held'].append(line(f"{row['id']}: {row.get('capability')} — {row['state']} "
                                                  '(operation record; no automatic replay)'))
    try:
        edge = read('edge')             # the accepted policy's gateway target
    except Exception:
        edge = None
    sections['Versions'] = release_lines(data.get('dev', {}), data.get('operations', []), edge=edge)
    stamp = dt.datetime.fromtimestamp(now, display_tz())
    lines = [f'OS status — {MONTHS[stamp.month - 1]} {stamp.day} {stamp:%H:%M}{zone_suffix()}']
    for title, rows in sections.items():
        lines.append(title + ':')
        lines.extend('- ' + row for row in rows[:512])
        if len(rows) > 512:
            lines.append(f'- {len(rows) - 512} more; consult authoritative source.')
        if not rows:
            lines.append('- None in available readings; see gaps below.')
    finished = [finished_line(data['operations'], now)] if 'operations' in data else []
    lines.extend(finished)
    github = data.get('github', [])
    if len(github) >= 1000:
        gaps.append('GitHub: incomplete (1000 result limit)')
    # One line per repository: the view is about status, and the backlog itself is one `gh` call away.
    repos = collections.Counter(line((r.get('repository') or {}).get('nameWithOwner')) for r in github)
    lines.append(f'GitHub: {len(github)} open issues read; issue closure is not deployment evidence.')
    lines.extend(f'- {name}: {count} open' for name, count in sorted(repos.items()))
    lines.append('Reading gaps: ' + ('; '.join(dict.fromkeys(gaps)) or 'none'))
    # The digest: at most eight lines, so a stale-age line and Hermes's six-line job wrapper still fit in 15.
    paused = sections['Paused / held']
    needs = [f'{needs_heading} {i}/{len(brief)}: {row}' for i, row in enumerate(brief[:2], 1)]
    digest = [lines[0], *(needs or [f'{needs_heading}: none recorded.']),
              f"Running / open: {len(sections['Running / open'])}; the list is on the Workboard at /.",
              f'Paused / held: {len(paused)}' + ('; ' + line(paused[0], 180) if paused else '.'),
              sections['Versions'][0], *finished, line(lines[-1], 300)]
    dev, receipt = data.get('dev', {}), None
    if dev.get('state') == 'ok' and _hex(dev.get('source_commit'), 40) and _hex(dev.get('manifest_digest'), 64):
        try:
            receipt = read('dev-release-receipt')
        except Exception:
            pass
    data['release_history'] = _release_history(dev, data.get('operations'), receipt)
    from om_work.board import project     # the Workboard's rows, from this same reading; the text above is unchanged
    board = project(read, data, edge, now=now, gaps=gaps, previous=previous, silent_proofs=silent_proofs)
    try:
        board['dev_install_days'] = read('dev-install-days')
    except (OSError, ValueError, KeyError):
        pass
    try:
        github_at = getattr(read, 'github_at', None)
        if _dated(github_at) and github_at <= now + TIME_FORWARD_SKEW:
            board['github_at'] = dt.datetime.fromtimestamp(github_at, display_tz()).isoformat(timespec='seconds')
    except Exception as error:
        board.setdefault('gaps', []).append('GitHub reading time unavailable: ' + type(error).__name__)
    if getattr(getattr(read, 'admin', None), 'registered', None) and getattr(read, 'digest_observation', None):
        try:
            digest_display = read.digest_observation(now)
            if isinstance(digest_display, dict):
                board['digest'] = digest_display
                gaps = board.setdefault('gaps', [])
                if 'next_at' not in digest_display:
                    gaps.append('Digest: next slot unavailable')
                if 'last_sent_at' not in digest_display:
                    gaps.append('Digest: no recent confirmed delivery receipt')
        except Exception as error:
            board.setdefault('gaps', []).append('Digest reading unavailable: ' + type(error).__name__)
    if (read_config := getattr(read, 'pool_config', None)) is not None:
        try:
            if (evidence := _pool_routability(read_config(), now)) is not None:
                board['pool_routability'] = evidence
        except (OSError, ValueError):
            pass
    result = {'generated_at': now, 'text': '\n'.join(lines), 'digest': '\n'.join(digest), 'board': board}
    return result


def _relay_public_bot():
    """Sample the existing control status from the monitor's root service."""
    from om_telegram_relay import control, current_public_bot

    try:
        reply = control({'v': 1, 'op': 'status'}, timeout=0.25)
    except (OSError, ValueError, RecursionError):
        return None
    if (isinstance(reply, dict) and reply.get('ok') is True
            and reply.get('identity') == 'ok' and reply.get('token') == 'accepted'):
        return current_public_bot(reply.get('public_bot'), time.time())
    return None


def _last_digest_receipt(receipts, now):
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    from om_telegram_relay import MAX_CONTROL, NOTICE_TTL, OM_DIGEST_KEY, Relay, telegram_parts

    tz = display_tz()
    matched = []
    for key, value in _dict(receipts).items():
        match = OM_DIGEST_KEY.fullmatch(key) if isinstance(key, str) else None
        if not match:
            continue
        receipt = _dict(value)
        stamp, text, messages = (receipt.get(field) for field in ('since', 'digest_html', 'messages'))
        if (not _dated(stamp) or not 0 <= now - stamp <= NOTICE_TTL or receipt.get('layout') != 2
                or receipt.get('uncertain') is not False or not isinstance(text, str) or not 0 < len(text) <= MAX_CONTROL
                or not isinstance(messages, list) or not messages or len(messages) > 32
                or not all(type(mid) is int and mid > 0 for mid in messages) or len(set(messages)) != len(messages)):
            continue
        try:
            slot_tz = ZoneInfo(match.group('zone')) if match.group('zone') else LEGACY_STORAGE_TZ
            slot = dt.datetime.fromisoformat(match.group('slot')).replace(tzinfo=slot_tz)
            weekday = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')[slot.weekday()]
            heading = f'🗞 <b>OS digest · {weekday} {slot:%H:%M}</b>'
            if (not 0 <= stamp - slot.timestamp() < 600 or text.partition('\n')[0] != heading
                    or receipt.get('fingerprint') != Relay._notice_fingerprint(text, False, None)):
                continue
            if len(messages) == sum(1 + len(files) for _, files in telegram_parts(text)):
                matched.append((stamp, slot.timestamp()))
        except (ValueError, OverflowError, RecursionError, ZoneInfoNotFoundError):
            continue
    if not matched:
        return None
    stamp, slot_ts = max(matched)
    return (
        dt.datetime.fromtimestamp(stamp, tz).isoformat(timespec='seconds'),
        dt.datetime.fromtimestamp(slot_ts, tz).isoformat(timespec='seconds'),
    )


def _last_digest_sent(receipts, now):
    pair = _last_digest_receipt(receipts, now)
    return pair[0] if pair else None


def _digest_display(now):
    import pwd
    from om_hermes_broker import read_next_om_digest
    from om_hermes_paths import USER
    from om_hermes_state import read_user_env
    from om_telegram_relay import STATE, USER as RELAY_USER

    result = {}
    try:
        upcoming = read_next_om_digest(pwd.getpwnam(USER).pw_uid, now)
        if upcoming:
            result['next_at'] = upcoming.isoformat(timespec='seconds')
    except Exception:
        pass
    try:
        stored = read_user_env(STATE / 'notices.json', pwd.getpwnam(RELAY_USER).pw_uid, limit=4 * 1024 * 1024)
        if last := _last_digest_receipt(json.loads(stored), now):
            result['last_sent_at'], result['last_slot_at'] = last
    except Exception:
        pass
    return result


_QUOTA_TAIL_BYTES = 256 * 1024


def _weekly_quota(percent, reset, read_at, now):
    if (type(percent) in (int, float) and 0 <= percent <= 100 and _dated(reset)
            and now < reset < read_at + 8 * 86400):
        return {'used_percent': percent, 'resets_at': reset}
    return None


def _claude_weekly(quota, now):
    from om_claude_usage import FRESH, SOURCE

    quota = _dict(quota)
    reading = _dict(quota.get('reading'))
    at = reading.get('observed_at')
    if (quota.get('status') != 'observed' or reading.get('source') != SOURCE
            or not _dated(at) or not 0 <= now - at <= FRESH + MAX_AGE):
        return None
    weekly = _dict(_dict(reading.get('windows')).get('seven_day'))
    fact = _weekly_quota(weekly.get('used_percentage'), weekly.get('resets_at'), at, now)
    return {'source': SOURCE, 'observed_at': at, 'windows': {'seven_day': fact}, 'stale': now - at > FRESH} if fact else None


def _codex_weekly_file(path, owner, registered, now):
    from om_hermes_state import _open_dir

    match = _ROLLOUT_NAME.fullmatch(path.name)
    if not match:
        return None
    try:
        parent = _open_dir(path.parent)
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        finally:
            os.close(parent)
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1 or info.st_mode & 0o022):
                return None
            head = handle.readline(65537)
            meta = _dict(json.loads(head)) if head.endswith(b'\n') and len(head) <= 65536 else {}
            session = _dict(meta.get('payload'))
            cwd = session.get('cwd')
            if (meta.get('type') != 'session_meta' or session.get('id') != match[1]
                    or not isinstance(cwd, str) or not cwd.startswith('/')):
                return None
            place = pathlib.Path(cwd)
            if '..' in place.parts or place.parent.parent != c.WORKTREES or place.parent.name not in registered:
                return None
            offset = max(len(head), info.st_size - _QUOTA_TAIL_BYTES)
            handle.seek(offset)
            tail = handle.read(max(0, info.st_size - offset))
    except (OSError, ValueError, RecursionError):
        return None
    if offset > len(head):
        tail = tail.partition(b'\n')[2]
    latest = None
    for raw in tail.split(b'\n')[:-1]:
        if b'"token_count"' not in raw:
            continue
        try:
            event = _dict(json.loads(raw))
        except (ValueError, RecursionError):
            continue
        payload = _dict(event.get('payload'))
        limits = _dict(payload.get('rate_limits'))
        at = _record_time(event.get('timestamp'))
        if (event.get('type') != 'event_msg' or payload.get('type') != 'token_count' or limits.get('limit_id') != 'codex'
                or not at or not 0 <= now - at.timestamp() <= 7 * 86400):
            continue
        stamp = at.timestamp()
        windows = [_dict(limits.get(name)) for name in ('primary', 'secondary')]
        weekly = [window for window in windows if type(window.get('window_minutes')) is int and window['window_minutes'] == 10080]
        if len(weekly) == 1:
            fact = _weekly_quota(weekly[0].get('used_percent'), weekly[0].get('resets_at'), stamp, now)
            if fact and (not latest or stamp > latest['quota_observed_at']):
                latest = {'project': place.parent.name, 'observed_at': stamp, 'quota_observed_at': stamp,
                          'quota_stale': now - stamp > 600, 'windows': {'seven_day': fact}}
    return latest


def _codex_weekly_projects(sessions, registered, now, owner):
    from om_hermes_state import _open_dir

    date = dt.datetime.fromtimestamp(now, display_tz()).date()
    candidates = []
    for days in range(-1, 8):
        day = sessions / (date - dt.timedelta(days=days)).strftime('%Y/%m/%d')
        try:
            directory = _open_dir(day)
            try:
                with os.scandir(directory) as entries:
                    for index, entry in enumerate(entries):
                        if index >= 512:
                            break
                        if _ROLLOUT_NAME.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                            candidates.append((entry.stat(follow_symlinks=False).st_mtime, day / entry.name))
            finally:
                os.close(directory)
        except OSError:
            continue
    projects = {}
    for _, path in sorted(candidates, reverse=True)[:32]:
        if fact := _codex_weekly_file(path, owner, registered, now):
            repo = fact['project']
            if repo not in projects or fact['quota_observed_at'] > projects[repo]['quota_observed_at']:
                projects[repo] = fact
    return sorted(projects.values(), key=lambda row: row['quota_observed_at'], reverse=True)[:16]


def workboard_usage(quota, sessions, registered, now, *, owner, antigravity_dispatches=None,
                    antigravity_by_pool=None):
    def iso(at):
        return dt.datetime.fromtimestamp(at, display_tz()).isoformat(timespec='seconds')

    usage = {'read_at': iso(now), 'providers': [], 'gaps': []}
    if claude := _claude_weekly(quota, now):
        usage['claude'] = claude
    else:
        usage['gaps'].append('Claude quota: no current weekly observation')
    projects = _codex_weekly_projects(sessions, registered, now, owner)
    if projects:
        usage['codex'] = {'source': 'codex-rollout', 'projects': projects, 'coverage': 'recent-session-samples'}
    else:
        usage['gaps'].append('Codex quota: no current attributable weekly observation')
    for provider, reading in (('claude', claude), ('codex', projects[0] if projects else None)):
        if not reading:
            continue
        weekly = reading['windows']['seven_day']
        end = weekly['resets_at']
        item = {'provider': provider, 'used_percent': weekly['used_percent'], 'resets_at': iso(end),
                'read_at': iso(reading['observed_at']), 'source': 'exact'}
        if provider == 'claude':
            item.update(stop_percent=99, stale=reading['stale'])
        else:
            item.update(project=reading['project'], stale=reading['quota_stale'])
        usage['providers'].append(item)
        if 'week_end' not in usage:
            usage.update(week_start=iso(end - 7 * 86400), week_end=iso(end))
    if type(antigravity_dispatches) is int and antigravity_dispatches >= 0:
        agy_row = {
            'provider': 'antigravity',
            'used_percent': None,
            'dispatches_today': antigravity_dispatches,
            'read_at': iso(now),
            'source': 'pod-orca',
        }
        if isinstance(antigravity_by_pool, dict):
            agy_row['dispatches_by_pool'] = {k: int(v) for k, v in antigravity_by_pool.items()}
        usage['providers'].append(agy_row)
    usage['gaps'].append('Antigravity quota: unavailable (no provider quota endpoint)')
    usage['gaps'].append('Usage history, pace, API value and project shares are unavailable here')
    return usage


def read_paused_agents(config_path=None):
    from om_work.projection import read_paused_agents as _paused
    return _paused(config_path=config_path)


def read_soft_drained_agents(config_path=None):
    from om_work.projection import read_soft_drained_agents as _drained
    return _drained(config_path=config_path)


def _pool_routability(config, at):
    """Project the pool facts that can be proved by one Pod config observation."""
    from om_pod_reads import routes
    from om_quota_handoff import parse_pod_config_holds
    from om_work.projection import AGY_POOLS, POOLS, pool_of

    preferences = routes(config)
    holds = parse_pod_config_holds(config, now=at)
    if preferences is None or not holds['ok']:
        return None
    enabled = (preferences.pinned,) if preferences.pinned else preferences.enabled
    enabled_pools = {pool_of(*label.split('/')[:2]) for label in enabled}
    fresh_until = at + MAX_AGE
    pools = {}
    for pool in POOLS:
        provider = 'antigravity' if pool in AGY_POOLS else 'claude' if pool == 'claude-max' else pool
        deadlines = [
            dt.datetime.fromisoformat(hold['until']).timestamp() if hold['until'] else fresh_until
            for key in ('paused_meta', 'soft_drained_meta')
            for target in {pool, provider}
            if (hold := holds[key].get(target)) is not None
        ]
        if deadlines:
            pools[pool] = {'state': 'held', 'fresh_until': min(fresh_until, max(deadlines))}
        elif pool in enabled_pools:
            pools[pool] = {'state': 'routable', 'fresh_until': fresh_until}
    return {'observed_at': at, 'pools': pools} if pools else None


def sleeping_work_summary(registered, *, dev_root=None, worktrees_root=None, open_worktrees=None):
    from om_work.projection import sleeping_work_summary as _sleeping
    return _sleeping(registered, dev_root=dev_root, worktrees_root=worktrees_root, open_worktrees=open_worktrees)



def concierge_agent(registered, *, probe_runtime=True):
    """Only the owner-selected route and the current verified Hermes gateway phase."""
    from subprocess import TimeoutExpired

    from om_admin import hermes_runtime
    from om_hermes_paths import read_settings

    try:
        settings = _dict(read_settings(registered))
    except (OSError, ValueError, RecursionError):
        settings = {}
    if probe_runtime:
        try:
            runtime = _dict(hermes_runtime())
        except (OSError, ValueError, TimeoutExpired):
            runtime = {}
    else:
        runtime = {}
    busy = runtime.get('busy')
    phase = ('idle' if busy is False else 'unknown' if busy is not True else
             'waiting' if runtime.get('phase') == 'provider wait' else 'working')
    return {'id': 'role:concierge', 'who': 'OM Hermes', 'project': '', 'agent': 'hermes',
            'model': settings.get('model_id', ''), 'effort': settings.get('effort', ''), 'state': phase,
            'source': 'Hermes owner setting'}


_REFRESH_COORDINATOR_TITLES = ContextVar('refresh_coordinator_titles', default=False)


@contextmanager
def coordinator_title_refresh():
    """Enable Orca title writes only during the monitor's refresh."""
    token = _REFRESH_COORDINATOR_TITLES.set(True)
    try:
        yield
    finally:
        _REFRESH_COORDINATOR_TITLES.reset(token)


def _pop_optional_field(entry, key):
    """Remove an optional key from a JSON object and return its exact canonical UTF-8 byte reduction."""
    if not isinstance(entry, dict) or key not in entry:
        return 0
    val = entry.pop(key)
    return (1 if entry else 0) + len(st.canonical(key)) + 1 + len(st.canonical(val))


def _fit_snapshot_wire_limit(result, *, limit=SNAPSHOT_MAX_BYTES):
    """Enforce om_admin_store.read_json's wire limit before writing om-status.json.

    Normal-sized snapshots are returned unchanged. When over the limit, trim only the new optional
    release metadata (issue_names, then title), preferring recent rows, with exact byte accounting
    and no per-row full serialization loops. Raises StoreError if the underlying snapshot still
    exceeds the limit so the last readable snapshot on disk is preserved.
    """
    snapshot = st.canonical(result)
    size = len(snapshot)
    if size <= limit:
        return snapshot
    board = _dict(result.get('board'))
    history = _dict(board.get('release_history'))
    notes = history.get('notes') if isinstance(history.get('notes'), list) else ()
    rows = board.get('release_rows') if isinstance(board.get('release_rows'), list) else ()
    row_versions_with_names = {
        ver for row in rows
        if isinstance(row, dict) and row.get('product') == 'OS'
        and isinstance(row.get('issue_names'), dict) and row['issue_names']
        and (ver := _version(row.get('version')))
    }
    # 1. Drop duplicated issue_names from notes (oldest first) when release_rows carries them.
    for note in reversed(notes):
        if size <= limit:
            break
        if isinstance(note, dict) and _version(note.get('version')) in row_versions_with_names:
            size -= _pop_optional_field(note, 'issue_names')
    # 2. Drop remaining optional issue_names (notes oldest-first, then release_rows oldest-first).
    for collection in (notes, rows):
        for entry in reversed(collection):
            if size <= limit:
                break
            size -= _pop_optional_field(entry, 'issue_names')
    # 3. If still over limit, drop optional release title metadata (notes oldest-first, then release_rows oldest-first).
    for collection in (notes, rows):
        for entry in reversed(collection):
            if size <= limit:
                break
            size -= _pop_optional_field(entry, 'title')
    snapshot = st.canonical(result)
    if len(snapshot) > limit:
        raise st.StoreError(f'OM status snapshot exceeds {limit} byte store limit ({len(snapshot)} bytes)')
    return snapshot


def refresh(admin, *, now=None, read=None, root=None, silent_proofs=None, quota=None, cached_inputs=None):
    """Write the OM snapshots, then append qualifying managed Pod proofs to the optional in-memory list."""
    from om_work import slow_inputs

    admin = admin() if callable(admin) else admin
    root = pathlib.Path(root) if root is not None else admin.store.root.parent / 'monitor'
    try:
        previous = _dict(st.read_json(root / 'om-status.json')).get('board')
    except (OSError, ValueError, st.StoreError):
        previous = None
    pending = [] if silent_proofs is not None else None
    effective_cache = cached_inputs if cached_inputs is not None else slow_inputs.current_cache()
    source = read or (Sources(admin, cached_inputs=effective_cache, now=now) if effective_cache is not None else Sources(admin))
    if read is None:
        source.refresh_coordinator_titles = _REFRESH_COORDINATOR_TITLES.get()
    result = generate(source, now=now, previous=previous, silent_proofs=pending)
    if read is None and not getattr(source, '_native_halted', False) and (public_bot := _relay_public_bot()) is not None:
        result['board']['public_bot'] = public_bot
    if read is None and getattr(admin, 'registered', None):
        at = result['generated_at']
        try:
            from om_work.projection import antigravity_dispatches_by_pool
            from om_roles_thin import CODEX_SESSIONS

            agy_pools = antigravity_dispatches_by_pool(result['board'].get('agents') or (), at)
            agy_count = agy_pools['total'] if isinstance(result['board'].get('agents'), list) else None
            result['board']['usage'] = workboard_usage(
                quota, CODEX_SESSIONS, admin.registered, at,
                owner=c.uidgid()[0],
                antigravity_dispatches=agy_count,
                antigravity_by_pool={'agy-gemini': agy_pools['agy-gemini'], 'agy-claude': agy_pools['agy-claude']},
            )
        except Exception as error:
            result['board']['usage'] = {'read_at': dt.datetime.fromtimestamp(at, display_tz()).isoformat(timespec='seconds'),
                                       'providers': [], 'gaps': ['Usage unavailable: ' + type(error).__name__]}
        try:
            paused = read_paused_agents()
            if paused:
                result['board']['paused_agents'] = paused
            # the Agent Map's pool chips read both from every board read, not only from the Agents tab's own read
            drained = read_soft_drained_agents()
            if drained:
                result['board']['soft_drained_agents'] = drained
        except Exception:
            pass
        try:
            open_wt = {row.get('worktree') for row in result['board'].get('work', ())
                       if isinstance(row, dict) and row.get('worktree')}
            if effective_cache is not None:
                sleeping = slow_inputs.sleeping_work_for(
                    effective_cache, admin.registered, at, open_worktrees=open_wt,
                )
            else:
                from om_work.projection import load_cached_sleeping_work

                root.mkdir(parents=True, mode=0o700, exist_ok=True)
                def _halted_sleeping_builder(*_args, **_kwargs):
                    raise ValueError('Native reads halted')

                sleeping = load_cached_sleeping_work(
                    admin.registered, root, at, builder=_halted_sleeping_builder if getattr(source, '_native_halted', False) else sleeping_work_summary,
                    open_worktrees=open_wt,
                )
            if sleeping.get('total'):
                result['board']['sleeping_work'] = sleeping
        except Exception:
            pass
        if isinstance(result['board'].get('agents'), list):
            try:
                row = (concierge_agent(admin.registered, probe_runtime=False)
                       if getattr(source, '_native_halted', False)
                       else concierge_agent(admin.registered))
            except Exception:
                row = {'id': 'role:concierge', 'who': 'OM Hermes', 'project': '', 'agent': 'hermes',
                       'model': '', 'effort': '', 'state': 'unknown', 'source': ''}
            result['board']['agents'].append(row)
        board = result['board']
        catalog, gap = slow_inputs.read_releases(effective_cache, at)
        if gap:
            board['release_catalog_gap'] = gap
        try:
            tools = source.release_tool_versions()
            installed = {key: tools.get(key) for key in ('Pod', 'Orca')}
        except Exception:
            board['release_catalog_gap'] = ((gap or '') + ' Tool versions unavailable.').strip()
            installed = _verified_pod_versions() if getattr(source, '_native_halted', False) else {}
        current = _dict(_dict(_dict(board.get('release_history')).get('current')).get('dev'))
        if current.get('state') == 'verified':
            installed['OS'] = current.get('version')
        board['release_rows'] = [
            {'id': product.lower() + ':' + version, 'product': product, 'version': version,
             'summary': 'Installed version', 'issues': [], 'dev': 'now'}
            for product, version in installed.items() if _version(version)
        ]
        _add_os_catalog(board, catalog, current, gap)
    halted = bool(getattr(source, '_native_halted', False))
    halt_unit = _observe_unit(getattr(source, '_native_halt_unit', None)) if halted else None
    if halted:
        _gap(result['board'], _cleanup_unknown_gap(halt_unit))
    snapshot = _fit_snapshot_wire_limit(result)
    text = (result['text'] + '\n').encode()
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    # Publish the reader's shared snapshot only after the text sidecar succeeds.
    st.write_atomic(root / 'om-status.txt', text)
    st.write_atomic(root / 'om-status.json', snapshot)
    if silent_proofs is not None:
        silent_proofs.extend(pending)
    out = {'status': 'generated', 'at': result['generated_at']}
    if halted:
        out['native_halted'] = True
        if halt_unit is not None:
            out['native_halt_unit'] = halt_unit
    return out


def read_text(root=ROOT, *, now=None, digest=False):
    now = time.time() if now is None else now
    try:
        row = st.read_json(pathlib.Path(root) / 'om-status.json')
        stamp = row['generated_at']
        text = row['digest' if digest else 'text']
        if (type(stamp) not in (int, float) or not math.isfinite(stamp)
                or not isinstance(text, str) or len(text) > 1024 * 1024):
            raise ValueError('Invalid generated status')
        age = int(now - stamp)
        return ('' if 0 <= now - stamp <= MAX_AGE else f'STALE — age {age}s; current state unknown.\n') + text
    except (OSError, ValueError, KeyError, TypeError, st.StoreError):
        return 'OS status status unavailable; no current reading. The existing monitor generates it.'


def telegram_text(root=ROOT, *, now=None):
    # The digest fits Telegram; the full generated text remains the Director's restart input.
    import html
    text = read_text(root, now=now, digest=True)
    escaped = ''
    for char in text:
        next_char = html.escape(char)
        if len((escaped + next_char).encode('utf-16-le')) > 7800:
            return escaped + '…'
        escaped += next_char
    return escaped


def due_digest_steps(steps, version):
    """Use the same open step and release prerequisites as the Workboard's Steps view."""
    from om_work.board import STEP_ID, step_blocker

    for step in steps:
        if (isinstance(step, dict) and step.get('status') == 'open' and isinstance(step.get('id'), str)
                and STEP_ID.fullmatch(step['id']) and not step_blocker(step, version)):
            yield step


def _digest_window(slot, last_sent_at, *, last_slot_at=None):
    if last_slot_at:
        previous = _record_time(last_slot_at)
        if previous and previous.timestamp() < slot.timestamp():
            return previous
    sent = _record_time(last_sent_at)
    if sent and sent.hour in (9, 21) and sent.minute < 10:
        previous = sent.replace(minute=0, second=0, microsecond=0)
        if previous.timestamp() < slot.timestamp():
            # Each digest covered facts through its slot, including when delivery took a few minutes.
            return previous
    return slot - dt.timedelta(hours=12)


def _digest_plans(read, gaps):
    from om_hermes_broker import ReadCleanupUnknown
    from om_work.analyst_plans import live_analyst_plans, read_open_plans

    try:
        plans = read_open_plans(c.HOME / 'evidence', owner_uid=c.uidgid()[0])
    except (KeyError, OSError, ValueError):
        gaps.append('Open Analyst plans unavailable.')
        return None
    orca_call = getattr(read, '_native_orca', None)
    live_plans = None
    if callable(orca_call):
        live_plans = live_analyst_plans(orca_call)
        if live_plans is None:
            gaps.append('Live Analyst workspaces unavailable.')
    malformed_plans = [plan for plan in plans if not plan.status_complete]
    stale_plans = [
        plan for plan in plans
        if plan.status_complete and live_plans is not None and (plan.project, plan.slug) not in live_plans
    ]
    open_plans = [
        plan for plan in plans
        if plan.status_complete and (live_plans is None or (plan.project, plan.slug) in live_plans)
    ]
    if malformed_plans:
        gaps.append('Some plans have malformed Status markers.')
    refs = list(dict.fromkeys(ref for plan in open_plans for ref in plan.touches))
    result = {}
    if refs:
        # One bounded GitHub read also covers old closures outside the Workboard's Done history.
        selected = refs[:100]
        fields = []
        for index, (repo, number) in enumerate(selected):
            owner, name = repo.split('/', 1)
            fields.append(f'r{index}:repository(owner:{json.dumps(owner)},name:{json.dumps(name)})'
                          f'{{issue(number:{number}){{number title state}}}}')
        try:
            rc, raw, _ = read._native_call(['gh', 'api', 'graphql', '-f', 'query={' + ' '.join(fields) + '}'],
                                           timeout=5, bounded_read=True)
            if rc in (0, 1) and len(raw) <= 1024 * 1024:
                data = _dict(_dict(json.loads(raw)).get('data'))
                for index, ref in enumerate(selected):
                    issue = _dict(_dict(data.get(f'r{index}')).get('issue'))
                    state = issue.get('state')
                    if issue.get('number') == ref[1] and state in ('OPEN', 'CLOSED'):
                        result[ref] = (issue.get('title'), state.lower())
        except (OSError, ValueError, ReadCleanupUnknown):
            pass
    if len(result) < len(refs):
        gaps.append('Some plan issue states are unavailable.')
    if any(not plan.touches_complete for plan in open_plans):
        gaps.append('Some open plans have missing or incomplete Touches lines.')
    display = []
    for plan in open_plans:
        issues = []
        for repo, number in plan.touches:
            title, state = result.get((repo, number), ('', 'unknown'))
            ident = c.strip_owner_repo(repo) + '#' + str(number)
            fallback = 'Title unavailable'
            label = _ref_label({'id': ident, 'item': title if isinstance(title, str) and title else fallback})
            issues.append((label, state))
        display.append((f"{plan.slug.replace('-', ' ')} ({plan.project})", issues))
    for plan in stale_plans:
        display.append((f"{plan.slug.replace('-', ' ')} ({plan.project})", [], 'stale'))
    for plan in malformed_plans:
        display.append((f"{plan.slug.replace('-', ' ')} ({plan.project})", [], 'malformed'))
    return display


def _digest_host_items(records, start, slot, now, gaps):
    from om_browser_ui.system_view import read_monitor_findings

    findings = read_monitor_findings(now=now)
    if not findings['available'] or findings['incomplete']:
        gaps.append('Monitor warnings unavailable or incomplete.')
    items = [(row['words'], {'FAIL': 'Failure', 'WARN': 'Warning'}[row['level']])
             for row in findings['items'] if row['level'] in ('FAIL', 'WARN')]
    changes = []
    for op in records:
        at = _transition_time(op)
        if not (at and start.timestamp() < at.timestamp() <= slot.timestamp() and _operation_id(op)
                and op.get('state') in ('succeeded', 'completed-after-cancel')):
            continue
        caller = _dict(_dict(op.get('verified_caller')).get('caller'))
        project = _dict(caller.get('target')).get('project')
        if caller.get('role') != 'lead' or not isinstance(project, str) or not c.REPO.fullmatch(project):
            continue
        cap = op.get('capability')
        if cap == 'dev.hermes.restart':
            changes.append(('Hermes restarted', project + ' lead'))
        elif cap == 'dev.orca.maintain' and _dict(op.get('args')).get('action') in ('restart', 'update'):
            changes.append(('Orca restarted', project + ' lead'))
        elif cap == 'dev.projects.cleanup' and _dict(op.get('cleanup')).get('lead_cleanup') is True:
            changes.append(('Cleanup completed', project + ' lead'))
    if not changes:
        changes.append(('No verified lead restart or cleanup receipts', ''))
    return items + list(dict.fromkeys(changes))


def scheduled_digest(admin, slot, now):
    """Read the existing Workboard snapshot and verify live owner obligations at dispatch."""
    from om_admin import fixed_label
    from om_admin_callers import DIRECTOR_DUTY
    from om_admin_capabilities import BY_ID
    from om_work.board import Board, OWNER_CARD_GAPS, _cached, _page_work, _view_owner_cards

    board, stamp = _cached(admin)
    stale = stamp is None or not 0 <= now - stamp <= MAX_AGE
    gaps = list(board.get('gaps', ()))
    if stale:
        gaps.append('Current Workboard reading unavailable.')
    work = [] if stale else board['work']
    digest_info = _dict(board.get('digest'))
    last_sent = digest_info.get('last_sent_at')
    window = _digest_window(slot, last_sent, last_slot_at=digest_info.get('last_slot_at'))
    if not last_sent:
        gaps.append('Previous digest delivery unverified. Showing events since the previous scheduled slot.')
    read = Sources(admin)
    # Read the installed version and the latest gateway observation at send time.
    dev_info = {}
    try:
        dev_info = read('dev')
    except Exception:
        gaps.append('Current dev release version unavailable.')
    if (isinstance(dev_info, dict) and dev_info.get('state') == 'ok'
            and _version(dev_info.get('version'))
            and _hex(dev_info.get('source_commit'), 40)
            and _hex(dev_info.get('manifest_digest'), 64)):
        verified_dev = dev_info['version']
    else:
        verified_dev = None
    versions = {'dev': verified_dev or 'unknown', 'edge': 'unknown'}

    needs = _view_owner_cards(read, work, now=now, stale=stale, for_digest=True) or {}
    if gap := OWNER_CARD_GAPS.get(needs.get('coverage')):
        gaps.append(gap)
    try:
        # Board.read takes the existing protected store lock and adds no new write.
        steps = list(due_digest_steps(Board(admin.store).read()['steps'], verified_dev))
    except Exception:
        steps = []
        gaps.append('Current Steps unavailable.')

    operations, installs = [], {}
    start = slot.timestamp() - 12 * 3600
    window_ts, slot_ts = window.timestamp(), slot.timestamp()
    ops_ok = True
    try:
        records = read('operations')
    except (OSError, ValueError, st.StoreError):
        records = []
        ops_ok = False
        gaps.append('Recent operation records unavailable.')
    try:
        edge_target = read('edge')
    except Exception:
        edge_target = None
    if ops_ok and (reading := gateway_reading(records, edge_target)):
        versions['edge'] = reading[1] or _gateway_unknown(reading[0])
    for op in records:
        capability = op.get('capability')
        at, outcome, ident = _transition_time(op), DIGEST_OUTCOMES.get(op.get('state')), _operation_id(op)
        cap = BY_ID.get(capability)
        if not (ident and cap and cap.cls != 'O' and cap.cls == op.get('class') and outcome and at and at.timestamp() <= slot_ts):
            continue
        stamp = at.timestamp()
        title = fixed_label(capability, _dict(op.get('args'))) or cap.summary.partition(':')[0].rstrip('.')
        delegated = _dict(_dict(op.get('verified_caller')).get('authority')) == {'duty': DIRECTOR_DUTY}
        if start < stamp:
            operations.append((stamp, {'id': ident, 'title': title, 'outcome': outcome, 'delegated': delegated}))
        if stamp <= window_ts:
            continue
        receipt = _dev_receipt(op) if capability == 'dev.release.install' else None
        if receipt:
            key = ('dev', receipt[1]['version'])
            installs[key] = max(stamp, installs.get(key, stamp))
    # The protected host receipt can also prove a dev install.
    if verified_dev:
        try:
            tx = read('dev-release-receipt')
            dev, _ = _dev_history(dev_info, records, tx, gaps)
            at = _record_time(_dict(tx).get('completed_at'))
            if at and window_ts < at.timestamp() <= slot_ts and dev['source'] == 'release-update-status.json':
                installs[('dev', verified_dev)] = at.timestamp()
        except (OSError, ValueError, TypeError, KeyError, AttributeError, st.StoreError):
            gaps.append('Current dev install receipt unavailable.')
    rows = None if stale else _page_work(work, {'stale': stale})
    work_ids = {row['id'] for row in work}
    if not stale and any(op['delegated'] and op['id'] not in work_ids for _, op in operations):
        gaps.append('Some delegated decisions have no Workboard row yet.')
    host_items = _digest_host_items(records, window, slot, now, gaps)
    plans = _digest_plans(read, gaps)
    weekly_delivery = _digest_weekly_delivery(read, now) if slot.hour == 9 else None
    return scheduled_html(slot, rows, needs.get('cards', []), steps, versions,
                          [op for _, op in sorted(operations, key=lambda pair: pair[0])],
                          [{'host': host, 'version': version} for host, version in sorted(installs, key=installs.get)],
                          list(dict.fromkeys(gaps)), window=window, plans=plans, host_items=host_items,
                          weekly_delivery=weekly_delivery)


def _digest_weekly_delivery(read, now):
    """Build the bounded weekly delivery counters view for the 09:00 digest (never raising on unavailable reads)."""
    import om_delivery_admission as admission

    return admission.weekly_view_from_reader(read, now)


def scheduled_html(slot, rows, cards, steps, releases, operations, installs, gaps,
                   *, window=None, plans=None, host_items=(), weekly_delivery=None):
    """Present the due slot and its display facts as one Bot API HTML message with one expandable group."""
    from om_telegram_relay import WORKBOARD, _TelegramHTML, _utf16_len, telegram_code, telegram_link

    scheduled = window is not None
    window = window or slot - dt.timedelta(hours=12)
    current = rows is not None
    rows = rows or []
    row_ids = {row['id'] for row in rows}
    max_utf16 = 4096

    def rendered_len(html_text):
        return _utf16_len(_TelegramHTML(html_text).text)

    def link(label, row=None, tab='now'):
        clean = sanitize(str(label))[0]
        if not row:
            if tab in ('plans', 'host', 'weekly'):
                return escape(clean)
            path = {'steps': 'steps', 'shipped': 'releases', 'releases': 'releases'}.get(tab, '')
            return telegram_link(WORKBOARD + path, clean)
        if row.startswith('release:'):
            # A digest link to an installed release opens Releases with the Machine evidence fold (a2.7).
            return telegram_link(WORKBOARD + 'releases#evidence', clean)
        if tab == 'steps' and row.startswith('owner:'):
            return telegram_link(WORKBOARD + 'steps/' + quote(row.removeprefix('owner:'), safe=''), clean)
        # The digest reads work before the Dashboard fit. It cannot establish a selectable target.
        return escape(clean)

    def entry_line(label, suffix='', row=None, tab='now', sep=' · '):
        head = '<b>' + link(label, row, tab) + '</b>'
        clean = sanitize(str(suffix or ''))[0]
        return head + (sep + escape(clean) if clean else '')

    slot_ts = slot.timestamp()

    def card_line(card):
        headline = card['title']
        opened = card.get('opened_at')
        suffix = (f'card waiting {_age_text(slot_ts - opened)}'
                  if _dated(opened) and opened <= slot_ts else 'card waiting')
        if ': ' in headline:
            subject, ask = headline.split(': ', 1)
            subject = subject.strip()
            ask = ask.strip()
            if subject and ask:
                return ('<b>' + link(subject, card.get('work_id'), 'steps') + '</b>: '
                        + escape(sanitize(ask)[0]) + ' · ' + suffix)
        return entry_line(headline, suffix, card.get('work_id'), 'steps')

    needs = [card_line(card) for card in cards if not card.get('not_delivered')]
    for step in steps:
        needs.append(entry_line(step['title'], f"ready for {om_settings.core_snapshot()['owner_name']}", 'owner:' + step['id'], 'steps'))

    blocked = [entry_line(card['title'], 'Telegram card not delivered', card.get('work_id'), 'steps')
               for card in cards if card.get('not_delivered')]
    for row in rows:
        silent = row['status'] == 'Silent'
        if silent or row['status'] == 'Blocked':
            reason = ('Silent since ' + row['silent_short'] if silent
                      else 'Blocked: ' + (row.get('blocker') or 'Reason unavailable.'))
            blocked.append(entry_line(_ref_label(row), reason, row['id']))

    delivered = []
    for row in rows:
        if row.get('kind') != 'issue' or row['stage'] != 'done':
            continue
        at = _record_time(row.get('closed_at'))
        if at and window.timestamp() < at.timestamp() <= slot.timestamp():
            delivered.append(entry_line(_ref_label(row), 'issue closed', row['id']))
    delivered.extend(
        entry_line(f"OS {entry['version']} installed on {entry['host']}", '',
                   f"release:{entry['host']}:{entry['version']}", 'shipped')
        for entry in installs if entry['host'] == 'dev')
    plan_lines = []
    stale_plan_lines = []
    for item in plans or ():
        label, issues = item[0], item[1]
        state_tag = item[2] if len(item) > 2 else 'open'
        if state_tag == 'stale':
            stale_plan_lines.append(entry_line(label, 'stale (no Analyst)'))
            continue
        if state_tag == 'malformed':
            stale_plan_lines.append(entry_line(label, 'malformed Status marker'))
            continue
        counts = collections.Counter(state for _, state in issues)
        summary = f"{counts['open']} open, {counts['closed']} closed"
        if counts['unknown']:
            summary += f", {counts['unknown']} unknown"
        plan_lines.append(entry_line(label, summary))
        plan_lines.extend(entry_line(issue, state) for issue, state in issues)
    host_lines = [entry_line(label, detail) for label, detail in host_items]
    weekly_lines = []
    if isinstance(weekly_delivery, dict) and isinstance(weekly_delivery.get('weeks'), list):
        for wk_row in weekly_delivery['weeks']:
            if isinstance(wk_row, dict) and isinstance(wk_row.get('summary'), str):
                wk_label = wk_row.get('week') or 'Week'
                detail_text = wk_row['summary'].removeprefix(f'{wk_label}: ')
                weekly_lines.append(entry_line(wk_label, detail_text, tab='weekly'))

    next_up = [entry_line(_ref_label(row), row['next'], row['id']) for row in rows
               if row.get('next') and row['status'] in ('Working', 'In review', 'Paused', 'Queued')
               and not row.get('holder_gap') and row.get('kind') != 'operation']
    delegated = [entry_line(op['title'], op['outcome'], op['id'], 'shipped')
                 for op in operations if op['delegated'] and op['id'] in row_ids]
    results = [entry_line(op['title'], op['outcome'], op['id'], 'shipped')
               for op in operations if not op['delegated'] and op['id'] in row_ids]

    weekday = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')[slot.weekday()]
    heading = f'🗞 <b>OS digest · {weekday} {slot:%H:%M}</b>'
    shipped_title = 'Delivered since ' + (short_time(window.timestamp(), slot_ts)
                    if slot - window > dt.timedelta(hours=12) else f'{window:%H:%M}')
    sections = [section for section in (
            ('🟡', 'Needs you', needs, 2, 'steps'),
            ('⛔', 'Blocked or Silent', blocked, 1, 'now'),
            ('✅', shipped_title, delivered, 1, 'shipped'),
            ('📋', 'Open plans', plan_lines, 1, 'plans'),
            ('⚠️', 'Stale plans', stale_plan_lines, 1, 'plans'),
            ('⚠️', 'Host and seat items', host_lines, 0, 'host'),
            ('📊', 'Weekly delivery counters', weekly_lines, 0, 'weekly'),
            ('→', 'Next per repository', next_up, 0, 'next'),
            ('⚙️', 'Actions in the last 12 hours', results, 0, 'shipped'),
            ('✓', 'Handled by Director', delegated, 0, 'shipped')) if section[2]]

    working = sum(row['status'] in ('Working', 'In review') for row in rows) if current else 'unknown'
    paused = sum(row['stage'] == 'paused' for row in rows) if current else 'unknown'
    status_lines = [
        '',
        f'🔵 {link(f"Running {working}", tab="now")} · ⏸ {link(f"Paused {paused}", tab="now")}',
        '📦 ' + ' · '.join(f'<b>{host}</b> {telegram_code(releases.get(host) or "unknown")}'
                           for host in ('dev', 'edge')) + ' · ' + link('Releases', tab='shipped'),
    ]
    if scheduled and not delivered:
        status_lines.append(f'✅ {link(shipped_title, tab="shipped")} · No verified events in available readings')
    if scheduled and not plan_lines:
        status_lines.append('📋 ' + ('Open plans unavailable' if plans is None else 'No open plans found'))

    footer = []
    if operations:
        completed = sum(op['outcome'] == 'completed' for op in operations)
        failed = sum(op['outcome'] == 'failed' for op in operations)
        interrupted = sum(op['outcome'] == 'interrupted' for op in operations)
        unknown = sum(op['outcome'] == 'outcome unknown' for op in operations)
        other = len(operations) - completed - failed - interrupted - unknown
        parts = []
        if completed or len(operations) == completed:
            parts.append(f'{completed} done')
        if failed:
            parts.append(f'{failed} failed')
        if interrupted:
            parts.append(f'{interrupted} stopped')
        if unknown:
            parts.append(f'{unknown} outcome unknown')
        if other:
            parts.append(f'{other} not completed')
        noun = 'action' if len(operations) == 1 else 'actions'
        footer.append(link(f'{len(operations)} {noun} in 12 h ({", ".join(parts)})', tab='shipped'))
    if gaps:
        noun = 'check' if len(gaps) == 1 else 'checks'
        footer.append(link(f'{len(gaps)} status {noun} unavailable', tab='now'))
    delegated_count = sum(op['delegated'] for op in operations)
    if delegated_count:
        footer.append(link(f'{delegated_count} handled by Director', tab='shipped'))
    if footer:
        status_lines.append(' · '.join(footer))

    def preview_lines():
        lines = [heading]
        number = 0
        for (icon, title, entries, _, tab), count in zip(sections, preview_counts):
            if not count:
                continue
            omitted = len(entries) - count
            label = f"{title} · {count}" + (f" (+{omitted} more)" if omitted else "")
            lines.extend(("", f"{icon} <b>{link(label, tab=tab)}</b>"))
            lines.extend(f"{index}. {row}" for index, row in enumerate(entries[:count], number + 1))
            number += count
        return lines + status_lines

    def detail_lines():
        lines = []
        number = sum(preview_counts)
        for (icon, title, entries, _, tab), shown, kept in zip(sections, preview_counts, detail_counts):
            omitted = len(entries) - shown - kept
            more = ' omitted' if tab in ('plans', 'host', 'weekly') else ' more on Workboard'
            if not kept:
                if omitted and not shown:
                    lines.extend(("", f"{icon} {link(f'{title} · +{omitted}{more}', tab=tab)}"))
                continue
            lines.append("")
            if not shown:
                label = f"{title} · {kept}" + (f" (+{omitted} more)" if omitted else "")
                lines.append(f"{icon} <b>{link(label, tab=tab)}</b>")
            lines.extend(f"{index}. {row}" for index, row in enumerate(entries[shown:shown + kept], number + 1))
            if shown and omitted:
                remainder = ' omitted' if tab in ('plans', 'host', 'weekly') else ' on Workboard'
                lines.append(link(f"{title} · {kept} more (+{omitted}{remainder})", tab=tab))
            number += kept
        if gap_count:
            omitted = len(gaps) - gap_count
            label = f"Status checks unavailable · {gap_count}" + (f" (+{omitted} more)" if omitted else "")
            lines.extend(("", f"<b>{link(label)}</b>", *(escape(sanitize(gap)[0]) for gap in gaps[:gap_count])))
        elif gaps:
            lines.extend(("", link(f"+{len(gaps)} status checks unavailable on Workboard")))
        return lines

    fold_prefix = '\n\n<blockquote expandable><b>More detail</b>\n'
    fold_overhead = rendered_len(fold_prefix)

    def detail_size(lines):
        return fold_overhead + rendered_len('\n'.join(lines)) if lines else 0

    # Reserve the status lines and overflow links while picking the preview. At this stage the
    # folded lists are empty, so the reserve covers the links even if no more rows will fit.
    preview_counts = [0] * len(sections)
    detail_counts = [0] * len(sections)
    gap_count = 0
    for section_index, (_, _, entries, limit, _) in enumerate(sections):
        for count in range(1, min(len(entries), limit) + 1):
            preview_counts[section_index] = count
            if rendered_len('\n'.join(preview_lines())) + detail_size(detail_lines()) > max_utf16:
                preview_counts[section_index] = count - 1
                break

    preview = '\n'.join(preview_lines())
    remaining = max_utf16 - rendered_len(preview)
    for section_index, (_, _, entries, _, _) in enumerate(sections):
        for count in range(1, len(entries) - preview_counts[section_index] + 1):
            detail_counts[section_index] = count
            if detail_size(detail_lines()) > remaining:
                detail_counts[section_index] = count - 1
                break
    for count in range(1, len(gaps) + 1):
        gap_count = count
        if detail_size(detail_lines()) > remaining:
            gap_count = count - 1
            break
    detail = detail_lines()
    return preview + fold_prefix + '\n'.join(detail) + '</blockquote>' if detail else preview


def _work_line(v, limit=240):
    import om_telegram_results as _tr
    return _tr.line(v, limit)


# ---------- Consolidated passive Orca read helpers (carried from R5) ----------
import copy
import threading

READ_SECONDS = 30
MIN_READ_SECONDS = 1
READ_POOL = 4
MAX_TASKS = 100
MAX_AGENTS = 200
RUN_PAGE = 100
RUN_PAGES = 500 // RUN_PAGE
OBSERVE_UNIT = re.compile(r'(?:om-hermes-observe-[0-9a-f]{12}(?:\.service)?|om-observe-[a-z0-9-]{1,64}\.service)\Z')


def _observe_unit(unit):
    return unit if isinstance(unit, str) and OBSERVE_UNIT.fullmatch(unit) else None


def _cleanup_unknown_gap(unit=None):
    name = _observe_unit(unit)
    return ('A bounded public read could not be confirmed stopped'
            + (f' ({name})' if name else '') + '; remaining agents are unknown.')
FIXED_ROLES = ('director', 'lead')
STATES = frozenset({'working', 'waiting', 'blocked', 'paused', 'error', 'unknown'})
FRESH_SECONDS = 15


def _rows(value):
    return value if isinstance(value, list) else []


def _gap(board, text):
    gaps = board.setdefault('gaps', [])
    if text not in gaps:
        gaps.append(text)


def _line(value, limit=240):
    if not isinstance(value, str):
        return ''
    text = ' '.join(value.split())
    return text[:limit]


def _timestamp(value):
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except (ValueError, OverflowError):
            return None
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        return None
    return value / 1000 if value > 100_000_000_000 else value

class Reads:
    def __init__(self, native, board, *, on_halt=None, is_halted=None):
        self.native, self.board = native, board
        self.deadline = time.monotonic() + READ_SECONDS
        self._runs, self._status, self.runtime = None, None, None
        self._gate, self._halted = threading.Lock(), False
        self._on_halt, self._is_halted = on_halt, is_halted

    def run_coordinator(self, run, *, pages=RUN_PAGES, run_pages=None):
        """One coherent phase cache: complete unique paged Run facts from the terminal inventory's runtime.
        Partial, malformed or contradictory pages publish no attribution, including earlier matching rows.
        A page-cap failure can hand its validated prefix to the later title lookup. A complete early
        inventory and other failures leave the later lookup independent.
        """
        if self._runs is None:
            self._runs = {}
            pending, cursor, cursors = {}, None, set()
            if not self.runtime:
                _gap(self.board, 'Run attribution has no verified terminal-inventory runtime.')
                return None
            prefix = {}
            for _ in range(pages):
                page_cursor = cursor
                reply = run_pages.get(page_cursor) if run_pages is not None else None
                if reply is None:
                    reply = self.orca('orchestration', 'run-list', '--limit', str(RUN_PAGE),
                                      *(('--cursor', page_cursor) if page_cursor else ()))
                elif not self.available():
                    break
                result = _dict(reply.get('result'))
                rows = result.get('runs')
                if (reply.get('ok') is not True or _dict(reply.get('_meta')).get('runtimeId') != self.runtime
                        or not isinstance(rows, list) or len(rows) > RUN_PAGE or result.get('truncated') is True
                        or any(key in result and type(result[key]) is not bool for key in ('truncated', 'hasMore'))):
                    _gap(self.board, 'The public Run inventory is unavailable, partial or from another runtime.')
                    break
                valid = True
                for row in rows:
                    if (not isinstance(row, dict) or not _line(row.get('id'), 120) or row['id'] in pending
                            or row.get('coordinator_handle') is not None and not _line(row['coordinator_handle'], 120)):
                        valid = False
                        break
                    pending[row['id']] = row.get('coordinator_handle')
                if not valid:
                    _gap(self.board, 'The public Run inventory has malformed or duplicate Run identities.')
                    break
                cursor = result.get('nextCursor')
                complete = cursor is None and result.get('hasMore') is not True
                if not complete and (not _line(cursor, 512) or cursor in cursors):
                    _gap(self.board, 'The public Run inventory has an invalid or repeated page cursor.')
                    break
                if run_pages is not None:
                    prefix[page_cursor] = reply
                if complete:
                    self._runs = pending
                    break
                cursors.add(cursor)
            else:
                if run_pages is not None:
                    run_pages.update(prefix)
                _gap(self.board, 'The public Run inventory exceeds its bounded read; attribution is unknown.')
        return self._runs.get(run)

    def refresh_runs(self):
        self._runs = None

    def parallel(self, fn, items):
        """fn over items with at most READ_POOL running at once, results in order. Every native read inside fn still
        checks the budget and a halt itself, so nothing new starts after either; an error propagates as it would."""
        items = list(items)
        if READ_POOL <= 1 or len(items) <= 1:
            return [fn(item) for item in items]
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(READ_POOL, len(items))) as pool:
            return list(pool.map(fn, items))

    def remaining(self):
        return max(0, self.deadline - time.monotonic())

    def available(self):
        """Whether another bounded read may start; past the budget or a halt, remaining facts stay unknown. The check
        and halt() share one lock, so under the pool no read is admitted after a halt; at most READ_POOL - 1 reads
        admitted just before it may still be running."""
        with self._gate:
            if self._halted or (self._is_halted is not None and self._is_halted()):
                self._halted = True
                return False
            if self.remaining() < MIN_READ_SECONDS:
                _gap(self.board, 'Public read budget reached; remaining agents are unknown.')
                return False
            return True

    def halt(self, unit=None):
        """A bounded read's unit could not be confirmed stopped: start no further native read of any kind and keep
        the rest unknown. The note names that observation unit (only CE's own unit-name shape) for inspection."""
        with self._gate:
            self._halted = True
            self.deadline = time.monotonic()
        if self._on_halt is not None:
            self._on_halt(unit)
        _gap(self.board, _cleanup_unknown_gap(unit))

    def orca(self, *words, timeout=5):
        from om_hermes_broker import ReadCleanupUnknown
        if not self.available():
            return {}
        if words == ('status',) and self._status is not None:
            return copy.deepcopy(self._status)  # one Orca status per board read (#217)
        rem = self.remaining()
        if rem < MIN_READ_SECONDS:
            _gap(self.board, 'Public read budget reached; remaining agents are unknown.')
            return {}
        try:
            value = self.native.orca(
                *words, timeout=min(timeout, rem), bounded_read=True,
                deadline=self.deadline, min_timeout=MIN_READ_SECONDS,
            )
            if words == ('status',) and isinstance(value, dict) and value.get('ok') is True:
                self._status = copy.deepcopy(value)
            return value if isinstance(value, dict) else {}
        except ReadCleanupUnknown as error:
            self.halt(getattr(error, 'unit', None))
            return {}
        except (OSError, ValueError, KeyError, TypeError, TimeoutError):
            _gap(self.board, 'A public Orca read is unavailable.')
            return {}

def _inventory(reads, kind):
    words = ('worktree', 'ps', '--limit', str(MAX_TASKS + 1)) if kind == 'worktrees' else (
        'terminal', 'list', '--limit', str(MAX_AGENTS + 1))
    reply = reads.orca(*words)
    result = _dict(reply.get('result'))
    rows = result.get(kind)
    scope = _dict(result.get('hostScope'))
    limit = MAX_TASKS if kind == 'worktrees' else MAX_AGENTS
    valid = (reply.get('ok') is True and isinstance(rows, list)
             and result.get('truncated') is False and type(result.get('totalCount')) is int
             and result['totalCount'] == len(rows) <= limit
             and all(isinstance(row, dict) for row in rows)
             and scope.get('hostIds') == ['local'] and scope.get('omittedHostIds') == [])
    rows = [r for r in (rows[:limit] if isinstance(rows, list) else []) if isinstance(r, dict)]
    field = 'path' if kind == 'worktrees' else 'handle'
    if kind == 'worktrees':
        from om_coordinator_launch import _is_analysts_root_path

        seen_keys = set()
        for r in rows:
            path_val = _line(r.get('path'), 512)
            if not path_val:
                valid = False
                continue
            if _is_analysts_root_path(path_val):
                wid_val = _line(r.get('worktreeId'), 512)
                if not wid_val:
                    valid = False
                    continue
                key = (path_val, wid_val)
            else:
                key = path_val
            if key in seen_keys:
                valid = False
            seen_keys.add(key)
    elif len({_line(r.get(field), 512) for r in rows}) != len(rows) or any(not _line(r.get(field), 512) for r in rows):
        valid = False
    rows = [r for r in rows if _line(r.get(field), 512)]
    if not valid:
        _gap(reads.board, 'Public ' + kind + ' coverage is incomplete.')
    return rows, _dict(reply.get('_meta')).get('runtimeId'), valid

def _record_binding(task, operations):
    """A CE start's recorded incarnation, never its requested/effective launch model."""
    from om_shared_fmt import ANALYST_KINDS

    task = _dict(task)
    if task.get('kind') in ANALYST_KINDS:
        one = _dict(task.get('one_off'))
        return {'terminal': one.get('terminal'), 'incarnation': one.get('incarnation'),
                'agent': om_agents.normalize(one.get('agent')) or 'codex',
                'branch': task.get('branch'),
                'host': one.get('host'), 'worktree': task.get('worktree'),
                'provider_session': one.get('provider_session'), 'run': one.get('run')}
    op = _dict(_dict(operations).get(task.get('start_operation')))
    pod = _dict(op.get('pod'))
    links = _dict(pod.get('links'))
    terminal = _dict(links.get('terminal'))
    effective = _dict(_dict(pod.get('route')).get('effective'))
    return {'terminal': terminal.get('handle'), 'incarnation': terminal.get('incarnation_id'),
            'host': 'local' if terminal.get('incarnation_id') else None, 'worktree': pod.get('worktree'),
            'branch': pod.get('branch'),
            'agent': effective.get('agent'), 'provider_session': effective.get('provider_session'),
            'run': _dict(links.get('run')).get('run')}

def _pane(location, binding):
    rows = [row for row in _rows(location.get('agents')) if isinstance(row, dict)
            and row.get('paneKey') == binding['tab'] + ':' + binding['leaf']
            and row.get('agentType') == binding['agent']]
    return rows[0] if len(rows) == 1 else {}

def fixed_role_reports(roles, reports, now, gap):
    """Accepted display records for the exact retained role, independently of a native observation."""
    from om_shared_fmt import AGENT_STATES
    from om_telegram_results import target_ref

    try:
        if not isinstance(reports, dict):
            raise ValueError('Unknown report records')
        unique = {}
        for role in roles:
            if role.get('role') in FIXED_ROLES:
                key = 'role:' + role['role'] + ':' + role['project']
                unique[key] = None if key in unique else role
    except Exception as error:
        gap('Reported role status unavailable: ' + type(error).__name__)
        return {}
    result = {}
    for key, role in unique.items():
        if not role or key not in reports or role.get('state') not in ('running', 'parked') or role.get('pending') or role.get('exit_proof'):
            continue
        try:
            report = reports[key]
            at = report.get('updated_at') if isinstance(report, dict) else None
            at = at if type(at) in (int, float) and 0 <= at < float('inf') else None
            state = report.get('state')
            incarnation = role.get('incarnation')
            if (at is None or at > now or state not in AGENT_STATES
                    or not isinstance(incarnation, str) or not re.fullmatch(r'[!-~]{1,128}', incarnation)):
                continue
            expected = dict(target_ref(role), id=key, incarnation=incarnation)
            if report.get('item') != expected:
                continue
            result[key] = {'state': state, 'note': _work_line(report['reason']), 'at': at}
        except Exception as error:
            gap('Reported role status unavailable: ' + type(error).__name__)
    return result
