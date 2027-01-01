"""Coordinator route policy and two retained lead task record readers.

The adapter that commissioned Pod 0.21 coordinators (`tasks lead`) is removed; leads start coordinators directly
with Pod 0.22. The direct launcher and Orca recovery share the route rule. The remaining readers cover
an open operation a lead requested and the last cleanup receipts.
"""
from __future__ import annotations

import re

import om_admin_store as st

def excluded(agent, model) -> bool:
    """Admit Codex, Antigravity, and versioned Claude Opus, Fable and Sonnet routes."""
    if agent == 'claude':
        return re.fullmatch(r'claude-(opus|fable|sonnet)(-[0-9]+)+', model, re.IGNORECASE) is None
    if agent in ('antigravity', 'agy'):
        return re.search(r'(^|[-._])(haiku|luna)([-._]|$)', model, re.IGNORECASE) is not None
    return agent != 'codex' or re.search(r'(^|[-._])(claude|haiku|luna)([-._]|$)', model, re.IGNORECASE) is not None


def cleanup_pending(store, project, *, operations=None):
    """An operation this project's lead requested has not ended: the lead is not idle and is not parked.

    Cleanup notices and task cleanup records an earlier release left are records only. The engine that settled
    them is gone, so they hold no lead, no archive and no task name."""
    operations = operations if operations is not None else store.list(strict=True)
    return any(op.get('state') not in st.TERMINAL
        and ((op.get('verified_caller') or {}).get('caller') or {}).get('role') == 'lead'
        and (((op.get('verified_caller') or {}).get('caller') or {}).get('target') or {}).get('project') == project
        for op in operations)


def retained_overview(store, project=None, *, operations=None):
    """Latest observed retained material from settled receipts, independent of task retention.

    Clearing receipts remain referenced while an older kept receipt exists, so
    operation pruning cannot resurrect an obsolete kept row. No live read or
    cleanup authority is inferred from this historical projection.
    """
    operations = operations if operations is not None else store.list(strict=True)
    latest, retained, ever, scopes = {}, {}, set(), {}
    for op in sorted(operations, key=lambda row: (row.get('created_at', ''), row['id'])):
        result = op.get('cleanup') or {}
        if op.get('capability') != 'dev.projects.cleanup' or not result.get('lead_cleanup'):
            continue
        rows = {row['resource']: row for row in result.get('lead_retained') or []}
        ever.update(rows)
        for resource in set(result.get('lead_observed') or []) | rows.keys():
            if project is not None and resource.partition('|')[0] != project:
                continue
            latest[resource] = op['id']
            retained.pop(resource, None)
            if resource in rows:
                retained[resource] = dict(rows[resource], project=resource.partition('|')[0], operation=op['id'],
                    observed_at=op.get('updated_at'), next_actor='lead')
        facts = (op.get('plan') or {}).get('facts') or {}
        scope = st.digest({k: facts.get(k) for k in ('projects', 'exact_paths', 'remote', 'all_branches')})
        if project is None or project in (facts.get('projects') or result.get('projects') or []):
            scopes[scope] = (op['id'], result.get('lead_retained_omitted', 0)
                             + result.get('lead_observed_omitted', 0))
        if len(latest) > 4096:
            raise st.StoreError('Retained cleanup projection exceeds its bound; keep its operation evidence.')
    rows = [row for _, row in sorted(retained.items())]
    omitted = max(0, len(rows) - 128) + sum(count for _, count in scopes.values())
    references = {latest[key] for key in ever & latest.keys()} | {ident for ident, count in scopes.values() if count}
    return {'items': rows[:128], 'omitted': omitted, 'next_actor': 'lead' if rows or omitted else 'none',
            'source': 'last validated cleanup receipts; current filesystem state is not inferred',
            'operation_references': sorted(references)}


