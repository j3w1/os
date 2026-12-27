"""Read-only candidate evidence for stale Orca sidebar entries."""
from pathlib import Path
import stat

from om_admin_fam_pod import complete_local_scope, inventory_handles


def _rows(reply, kind):
    result = reply.get('result')
    if reply.get('ok') is not True or not isinstance(result, dict):
        raise ValueError('Orca inventory unavailable.')
    rows = result.get(kind)
    if (not isinstance(rows, list) or not complete_local_scope(result.get('hostScope'))
            or result.get('truncated') is not False or type(result.get('totalCount')) is not int
            or len(rows) != result['totalCount'] or any(not isinstance(row, dict) for row in rows)):
        raise ValueError('Orca inventory incomplete.')
    return rows


def _runtime(reply):
    meta = reply.get('_meta')
    return meta.get('runtimeId') if isinstance(meta, dict) else None


def _canonical_path(raw):
    if not isinstance(raw, str) or not raw.startswith('/') or '\0' in raw:
        raise ValueError('Orca entry has no absolute path.')
    path = Path(raw)
    if str(path) != raw or '..' in path.parts or path.anchor != '/':
        raise ValueError('Orca entry has an ambiguous path.')
    return path


def _gone(path):
    """Require an existing real parent chain and ENOENT on the final component."""
    try:
        path.lstat()
    except FileNotFoundError:
        try:
            return all(stat.S_ISDIR(parent.lstat().st_mode) for parent in reversed(path.parents))
        except OSError:
            return False
    except OSError:
        pass
    return False


def observe(worktree_reply, terminal_reply, boot):
    """Return one observation, keyed on runtime, boot and exact workspace incarnation."""
    runtime = _runtime(worktree_reply)
    if not isinstance(runtime, str) or not runtime or runtime != _runtime(terminal_reply) or not boot:
        raise ValueError('Orca lists do not share a known runtime and boot.')
    worktrees = _rows(worktree_reply, 'worktrees')
    terminals = _rows(terminal_reply, 'terminals')
    if len(inventory_handles(terminal_reply['result'])) != len(terminals):
        raise ValueError('Orca lists duplicate terminal handles.')
    occupied_ids, occupied_paths = set(), set()
    for row in terminals:
        host, ident = row.get('executionHostId'), row.get('worktreeId')
        if not isinstance(host, str) or not host or not isinstance(ident, str) or not ident:
            raise ValueError('Orca terminal has no host or workspace identity.')
        if host == 'local':
            # A disconnected endpoint can still be resumable or have unverified exit state.
            occupied_ids.add(ident)
            occupied_paths.add(_canonical_path(row.get('worktreePath')))

    seen, entries = set(), []
    for row in worktrees:
        host, ident, incarnation = (row.get(key) for key in ('hostId', 'id', 'instanceId'))
        if not isinstance(host, str) or not host:
            raise ValueError('Orca entry has no host.')
        if host != 'local':
            continue
        if not all(isinstance(value, str) and value for value in (ident, incarnation)) or ident in seen:
            raise ValueError('Orca entry identity is missing or duplicated.')
        seen.add(ident)
        path = _canonical_path(row.get('path'))
        if (row.get('isMainWorktree') is False and ident not in occupied_ids
                and path not in occupied_paths and _gone(path)):
            entries.append([ident, incarnation, str(path)])
    return {'boot': boot, 'runtime': runtime, 'entries': entries}


def confirmed(current, previous):
    """An unavailable check, changed runtime, or changed incarnation breaks confirmation."""
    if not isinstance(previous, dict) or any(previous.get(key) != current[key] for key in ('boot', 'runtime')):
        return []
    old = previous.get('entries')
    if not isinstance(old, list):
        return []
    return sorted({path for ident, incarnation, path in current['entries'] if [ident, incarnation, path] in old})
