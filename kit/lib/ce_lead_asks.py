"""Read the os lead's asks from Orca's Run mailbox: mail sent as `--type question`, nothing guessed."""

from contextlib import closing
import json
import os
import re
import sqlite3
import subprocess

from ce_core import _open_orca_db_ro, _parse_utc_timestamp
import ce_core as core

ASKS_SINCE = 1797868800     # Dec 22, 2026, 00:00 China: questions sent earlier are settled history (#1317)
ISSUE = re.compile(r'(?<!\w)#([1-9][0-9]*)\b')


def _handles(conn, run):
    return {row[0] for row in conn.execute(
        'SELECT coordinator_handle FROM runs WHERE id = ? AND legacy = 0 UNION '
        'SELECT terminal_handle FROM run_coordinator_handles WHERE run_id = ?', (run, run)) if row[0]}


def _sender_runs(conn, sender):
    return {row[0] for row in conn.execute(
        'SELECT id FROM runs WHERE coordinator_handle = ? AND legacy = 0 UNION '
        'SELECT run_id FROM run_coordinator_handles WHERE terminal_handle = ?', (sender, sender))}


def _live_terminals():
    """Complete set of local Orca terminal handles, or None when the inventory cannot be read."""
    from ce_admin_fam_pod import inventory_handles
    try:
        if os.geteuid() == 0:
            from ce_admin_fam_pod import Native
            from ce_peer import Refusal
            try:
                reply = Native('os').orca(
                    'terminal', 'list', '--environment', 'local', '--limit', '1000',
                    timeout=5, bounded_read=True)
            except Refusal:
                return None
        else:
            cli = core.HOME / '.local/bin/orca-ide'
            result = subprocess.run(
                [cli, 'terminal', 'list', '--environment', 'local', '--limit', '1000', '--json'],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=3, check=True)
            reply = json.loads(result.stdout)
        if not isinstance(reply, dict) or reply.get('ok') is not True:
            return None
        return inventory_handles(reply.get('result'))
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return None


def project(conn, lead, director=None, *, ask_id=None, live_terminals=None):
    """Return chronological asks, including answered rows for matching unread previews."""
    lead_handles = _handles(conn, lead)
    director_handles = _handles(conn, director) if director else set()
    answerers = lead_handles | director_handles
    sender_cache = {}
    result = []
    clause, args = (' AND id = ?', (ask_id,)) if ask_id is not None else ('', ())
    for row in conn.execute(
            "SELECT * FROM messages WHERE run_id = ? AND to_handle = ? AND delivery_contract = 'current_delivery' "
            "AND type = 'question' AND reply_to IS NULL" + clause
            + " ORDER BY sequence", (lead, 'run:' + lead, *args)):
        ident, sender, subject, body = (row[key] for key in ('id', 'from_handle', 'subject', 'body'))
        if sender in lead_handles or not sender.startswith('term_'):
            continue
        sent = _parse_utc_timestamp(row['created_at'])
        if sent is None or sent < ASKS_SINCE:
            continue
        delivered = _parse_utc_timestamp(row['delivered_at'])
        if delivered is not None and delivered < sent:
            delivered = None
        if sender not in sender_cache:
            sender_cache[sender] = _sender_runs(conn, sender)
        sender_runs = sender_cache[sender]
        # A seat without a Run can only be answered at its own terminal.
        recipients = {'run:' + run for run in sender_runs} or {sender}
        state = 'open'
        ambiguous_reply = False
        # thread_id is the root and indexes the conversation. Only reply_to identifies a direct answer.
        for reply in conn.execute(
                "SELECT * FROM messages WHERE thread_id IN (?, ?) AND sequence > ? "
                "AND delivery_contract = 'current_delivery' ORDER BY sequence",
                (row['thread_id'] or ident, ident, row['sequence'])):
            if reply['reply_to'] != ident or reply['from_handle'] not in answerers:
                continue
            if (reply['to_handle'] not in recipients
                    or sender_runs and reply['run_id'] != reply['to_handle'].removeprefix('run:')):
                ambiguous_reply |= reply['to_handle'] == sender
                continue
            if not reply['body'].startswith('Held:'):
                state = 'answered'
                break
            if reply['body'][len('Held:'):].strip():
                state = 'held'
        if state in ('open', 'held') and not sender_runs and live_terminals is not None and sender not in live_terminals:
            state = 'settled'
        issue = ISSUE.search(subject) or ISSUE.search(body)
        result.append(dict(id=ident, sender=sender, issue=int(issue[1]) if issue else None, sent=sent,
                           delivered=delivered, read=bool(row['read']), director=sender in director_handles,
                           state=state, ambiguous_reply=ambiguous_reply, has_run=bool(sender_runs),
                           sender_run=next(iter(sender_runs)) if len(sender_runs) == 1 else None))
    return result


def read(lead, director=None, *, db=None, ask_id=None, live_terminals=None):
    if lead:
        try:
            with closing(_open_orca_db_ro(db or core.HOME / '.config/orca/orchestration.db')) as conn:
                conn.execute('BEGIN')
                rows = project(conn, lead, director, ask_id=ask_id, live_terminals=live_terminals)
        except (OSError, sqlite3.Error):
            return None
        if (live_terminals is None
                and any(row['state'] in ('open', 'held') and not row['has_run'] for row in rows)):
            terminals = _live_terminals()
            for row in rows:
                if row['state'] in ('open', 'held') and not row['has_run']:
                    if terminals is None:
                        # No proof of a reply address. Preserve unread previews and the original question state.
                        row['sender_unverified'] = row['read'] or row['state'] == 'held'
                    elif row['sender'] not in terminals:
                        row['state'] = 'settled'
        return rows
    return None


def exposed_at(row, shown):
    return min((at for at in (row['delivered'], shown.get(row['id'])) if at is not None and at >= row['sent']),
               default=None)


def due_at(row, shown):
    exposed = exposed_at(row, shown)
    return exposed + 600 if exposed is not None else row['sent'] + 1200


def unanswered(rows):
    return [row for row in rows if row['state'] in ('open', 'held') and not row.get('sender_unverified')]


def overdue(rows, shown, now):
    """The seats' asks past their reply deadline. The same rule fences each send."""
    return [row for row in unanswered(rows) if not row['director'] and now >= due_at(row, shown)]


def listing(rows, now, shown, *, limit=15):
    lines = ['Waiting on the lead']
    ambiguous = sum(row.get('ambiguous_reply', False) and row['state'] == 'open' for row in rows)
    if ambiguous:
        lines.append(f'{ambiguous} replay ambiguous (original form): a direct reply went to a terminal.')
    for row in rows[:limit]:
        age = max(0, int((now - row['sent']) // 60))
        delivered = exposed_at(row, shown) is not None or row['read']
        status = row['state'] if row['state'] != 'open' else 'delivered' if delivered else 'queued'
        if row.get('ambiguous_reply') and row['state'] == 'open':
            status += ' · replay ambiguous (original form)'
        issue = f"#{row['issue']}" if row['issue'] else 'issue unlisted'
        lines.append(f"- {row['id']} · {row['sender']} · {issue} · {age}m · {status}")
    if limit is not None and len(rows) > limit:
        lines.append(f'{len(rows) - limit} more open asks.')
    return '\n'.join(lines)
