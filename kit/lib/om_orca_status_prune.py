"""Offline Orca status-cache maintenance (#444). SQLite opens only in the owner's process."""
from __future__ import annotations

import collections
import contextlib
import hashlib
import json
import os
import pathlib
import re
import select
import sqlite3
import stat
import subprocess
import sys
import time


DOMAINS = ('workspaceSession', 'workspaceSessionsByHostId')
STATUS_VERSION = '202'  # Orca v1.4.261 last-status-saved-rows.ts, independent of SQLite user_version.
PROFILE_VERSION = 3
RESTART_SETTING = 'nativeChatResumeWorkOnRestart'
MAX_BYTES = 32 * 1024 * 1024
MAX_PARTS = 20_000
MAX_ROWS = 1000
DEADLINE_S = 10
TAB = re.compile(r'[A-Za-z0-9_.:-]{1,128}\Z')
WORKTREE_SUFFIX = (r'/(?:worktrees/([A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100})'
                   r'|dev/([A-Za-z0-9_.-]{1,100}))\Z')


def _fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate JSON key')
    return result


def _loads(raw):
    if not isinstance(raw, str) or len(raw) > MAX_BYTES:
        raise ValueError('unreadable or oversized JSON')
    return json.loads(raw, object_pairs_hook=_fields)


def _hash(raw):
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _deadline(db):
    until = time.monotonic() + DEADLINE_S
    db.set_progress_handler(lambda: time.monotonic() >= until, 1000)


def _db(path, mode):
    for name in (path.name, path.name + '-wal', path.name + '-shm', path.name + '-journal'):
        try:
            info = path.with_name(name).lstat()
        except FileNotFoundError:
            if name == path.name:
                raise
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_size > MAX_BYTES):
            raise ValueError('unsafe Orca database file')
    db = sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, timeout=0)
    db.execute('PRAGMA trusted_schema=OFF')
    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_BYTES)
    _deadline(db)
    return contextlib.closing(db)


def _assemble(rows, depth):
    """Reassemble Orca's depth-first profile-state parts, preserving the hashed JSON bytes."""
    if not rows or len(rows) > MAX_PARTS or sum(len(row[2]) for row in rows) > MAX_BYTES:
        raise ValueError('incomplete workspace session parts')
    root = {}
    for key, ordinal, payload, digest in rows:
        path = _loads(key)
        if (not isinstance(path, list) or len(path) > depth or any(not isinstance(k, str) for k in path)
                or type(ordinal) is not int or ordinal < 0 or _hash(payload) != digest):
            raise ValueError('invalid workspace session part')
        if not path:
            if len(rows) == 1:
                return payload
            raise ValueError('ambiguous workspace session root')
        node = root
        for part in path[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise ValueError('overlapping workspace session parts')
        if path[-1] in node:
            raise ValueError('duplicate workspace session part')
        node[path[-1]] = payload

    def render(node):
        if isinstance(node, str):
            return node
        return '{' + ','.join(json.dumps(k, ensure_ascii=False) + ':' + render(v) for k, v in node.items()) + '}'
    return render(root)


def _document(db, domain, depth):
    row = db.execute('SELECT payload, domain_version, revision, content_hash FROM profile_state_documents '
                     'WHERE domain = ?', (domain,)).fetchone()
    if not row or row[1] != 1 or type(row[2]) is not int or row[2] < 1:
        raise ValueError('unknown workspace session version')
    payload, _, revision, digest = row
    parts = db.execute('SELECT domain_version, legacy_revision, content_hash '
                       'FROM profile_state_document_parts_meta WHERE domain = ?', (domain,)).fetchone()
    if parts:
        if parts[0] != 1 or (parts[1] is not None and (type(parts[1]) is not int or parts[1] < 1)):
            raise ValueError('unknown workspace session parts version')
        if parts[1] == revision:
            rows = db.execute('SELECT part_key, ordinal, payload, content_hash FROM profile_state_document_parts '
                              'WHERE domain = ? ORDER BY ordinal LIMIT ?', (domain, MAX_PARTS + 1)).fetchall()
            payload, digest = _assemble(rows, depth), parts[2]
    if not isinstance(payload, str) or _hash(payload) != digest:
        raise ValueError('workspace session hash mismatch')
    return _loads(payload)


def _tab(value):
    if not isinstance(value, str) or not TAB.fullmatch(value):
        raise ValueError('unreadable tab identity')
    return value


def _session_tabs(session):
    if not isinstance(session, dict) or not isinstance(session.get('tabsByWorktree'), dict):
        raise ValueError('unreadable workspace tabs')
    tabs = set()
    for field in ('tabsByWorktree', 'unifiedTabs'):
        trees = session.get(field, {})
        if not isinstance(trees, dict):
            raise ValueError('unreadable workspace tab map')
        for entries in trees.values():
            if not isinstance(entries, list) or any(not isinstance(e, dict) for e in entries):
                raise ValueError('unreadable workspace tab list')
            for entry in entries:
                tabs.add(_tab(entry['id']))
                if field == 'unifiedTabs' and entry.get('contentType') == 'terminal':
                    tabs.add(_tab(entry['entityId']))
    for field in ('terminalLayoutsByTabId', 'remoteSessionIdsByTabId', 'closedTerminalTabTombstonesByTabId',
                  'localOnlyScrollbackByTabId', 'terminalPtyIncarnationsByPaneKey', 'sleepingAgentSessionsByPaneKey',
                  'closedTerminalPanesByPaneKey', 'terminalSurfaceTombstonesByPaneKey'):
        identities = session.get(field, {})
        if not isinstance(identities, dict):
            raise ValueError('unreadable workspace terminal map')
        tabs.update(_tab(key.partition(':')[0] if field.endswith('ByPaneKey') else key)
                    for key in identities)
    tabs.update(_tab(tab) for tab in session.get('activeTabIdByWorktree', {}).values() if tab is not None)
    if session.get('activeTabId') is not None:
        tabs.add(_tab(session['activeTabId']))
    for groups in session.get('tabGroups', {}).values():
        for group in groups:
            tabs.update(_tab(tab) for field in ('tabOrder', 'recentTabIds') for tab in group.get(field, []))
            if group.get('activeTabId') is not None:
                tabs.add(_tab(group['activeTabId']))
    return tabs


def _sqlite_authority(profile):
    try:
        fd = os.open(profile.with_suffix('.db.authority'), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise ValueError('SQLite authority is not verified') from None
    with os.fdopen(fd, 'rb') as marker:
        info = os.fstat(marker.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o022 or marker.read(8) not in (b'sqlite', b'sqlite\n')):
            raise ValueError('SQLite authority is not verified')


def _saved_sessions(profile):
    _sqlite_authority(profile)
    with _db(profile, 'ro') as db:
        db.execute('BEGIN')
        if db.execute('PRAGMA user_version').fetchone() != (PROFILE_VERSION,):
            raise ValueError('unknown profile database version')
        local, hosts = (_document(db, domain, i) for i, domain in enumerate(DOMAINS, 2))
        if not isinstance(hosts, dict):
            raise ValueError('unreadable host-partitioned workspace sessions')
        return local, list(hosts.values())


def _saved_tabs(profiles):
    if not profiles or len(profiles) > 8:
        raise ValueError('incomplete Orca profile selection')
    tabs = set()
    for profile in profiles:
        local, hosts = _saved_sessions(profile)
        for session in (local, *hosts):
            tabs.update(_session_tabs(session))
    return tabs


def _saved_leaves(node):
    if isinstance(node, dict) and node.get('type') == 'leaf' and isinstance(node.get('leafId'), str) and node['leafId']:
        return [node['leafId']]
    if isinstance(node, dict) and node.get('type') == 'split':
        return _saved_leaves(node.get('first')) + _saved_leaves(node.get('second'))
    raise ValueError('unreadable saved pane layout')


def saved_panes(profile=None):
    """Every saved leaf of each local tab in the active profile, including leaves Orca's listing omits, and the
    provider conversation Orca saved for a pane, by pane key.

    Orca's `visualLayouts` drops a saved leaf that has no terminal row, so only this session proves a tab
    has one pane. Raises ValueError, OSError or sqlite3.Error when the saved session cannot be verified."""
    if profile is None:
        import om_orca
        profile = om_orca.profile_path().parent / 'profile-state.db'
    try:
        local, hosts = _saved_sessions(profile)
        _session_tabs(local)
        elsewhere = set().union(*(_session_tabs(session) for session in hosts))
        layouts, tabs = local.get('terminalLayoutsByTabId', {}), {}
        for worktree, entries in local['tabsByWorktree'].items():
            for entry in entries:
                if entry['id'] in tabs or entry['id'] in elsewhere:
                    raise ValueError('saved tab has more than one owner')
                layout = layouts.get(entry['id'])
                root = layout.get('root') if isinstance(layout, dict) else None
                tabs[entry['id']] = (worktree, _saved_leaves(root) if root is not None else [])
        conversations = {key: (row.get('providerSession') or {}).get('id')
                         for key, row in (local.get('sleepingAgentSessionsByPaneKey') or {}).items()}
        return {'tabs': tabs, 'revisions': dict(local.get('terminalTopologyRevisionByRepoId') or {}),
                'conversations': conversations}
    except (KeyError, TypeError, AttributeError, RecursionError) as error:
        raise ValueError('unreadable saved pane layout') from error


def saved_single_pane(saved, listing, term):
    """Why the saved session does not prove `term` is its tab's only pane, or '' when it does.

    `listing` is the `terminal list` result read before `saved`. Equal topology revisions tie the two together."""
    worktree = term.get('worktreeId')
    revisions = listing.get('topologyRevisions')
    listed = revisions.get(worktree) if isinstance(revisions, dict) and isinstance(worktree, str) else None
    if type(listed) is not int or saved['revisions'].get(worktree.partition('::')[0], 0) != listed:
        return 'saved layout does not match the listed topology revision'
    if saved['tabs'].get(term.get('tabId')) != (worktree, [term.get('leafId')]):
        return 'saved layout is missing or contains another pane'
    return ''


def prune_database(status, profiles, live, backup, authorize, *, owner_home):
    """One bounded transaction. Commit only after a durable copy and a final stop/authority check."""
    if not isinstance(live, (list, tuple)) or len(live) > MAX_ROWS:
        raise ValueError('incomplete last live tab inventory')
    home = pathlib.PurePosixPath(owner_home)
    if not home.is_absolute() or '..' in home.parts:
        raise ValueError('invalid configured owner home')
    worktree = re.compile(re.escape(str(home)) + WORKTREE_SUFFIX)
    protected = {_tab(tab) for tab in live} | _saved_tabs(profiles)
    with _db(status, 'rw') as db, db:
        db.execute('BEGIN IMMEDIATE')
        schema = set(db.execute("SELECT type, name FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"))
        if (schema != {('table', 'meta'), ('table', 'rows')}
                or db.execute('PRAGMA user_version').fetchone() != (0,)
                or db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone() != (STATUS_VERSION,)):
            raise ValueError('unknown last-status database schema')
        rows = db.execute('SELECT key, value FROM rows LIMIT ?', (MAX_ROWS + 1,)).fetchall()
        if len(rows) > MAX_ROWS:
            raise ValueError('last-status row limit exceeded')
        keys, affected = [], collections.Counter()
        for key, raw in rows:
            if not isinstance(key, str) or not key.startswith('entry\x00'):
                continue  # Authority commitments and the exit list are separate native rows.
            row = _loads(raw)
            if not isinstance(row, dict):
                raise ValueError('unreadable last-status entry')
            tab = row.get('tabId')
            if not isinstance(tab, str) or not TAB.fullmatch(tab) or tab in protected or row.get('connectionId') is not None:
                continue  # A row without a verified tab locator is never a deletion candidate.
            ident = row.get('worktreeId')
            match = worktree.fullmatch(ident.partition('::')[2]) if isinstance(ident, str) else None
            if match is None:
                continue
            keys.append((key,))
            affected[match[1] or match[2]] += 1
        if keys:
            data = db.serialize()
            if len(data) > MAX_BYTES:
                raise ValueError('last-status copy exceeds its evidence bound')
            backup.write(data)
            backup.flush()
            os.fsync(backup.fileno())
            if not authorize():
                raise ValueError('stop or maintenance authority changed')
            _deadline(db)
            deleted = db.executemany('DELETE FROM rows WHERE key = ?', keys).rowcount
            if deleted != len(keys):
                raise ValueError('last-status row count changed')
    return {'state': 'pruned' if keys else 'none', 'removed': len(keys),
            'worktrees': dict(sorted(affected.items()))}


def maintenance_prune(window, live, check):
    """Run the fixed SQLite code as j3w1. Only the root caller can let the transaction commit."""
    from om_admin_store import StoreError
    import om_core as c
    import om_orca
    path = pathlib.Path(window['path']).with_suffix('.last-status-before.db')
    result = {'state': 'held', 'reason': 'last live tab inventory unverified', 'removed': 0}
    if live is None:
        return result
    go = copied = created = False
    try:
        check()
        active = om_orca.profile_path().parent
        profiles = sorted(p / 'profile-state.db' for p in om_orca.PROFILES.iterdir() if not p.name.startswith('.'))
        if active / 'profile-state.db' not in profiles or len(profiles) > 8:
            raise ValueError('incomplete Orca profile selection')
        uid, gid = c.uidgid()
        db = c.HOME / '.config/orca/agent-hooks/last-status.db'
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        created = True
        with os.fdopen(fd, 'wb') as evidence:
            argv = ['/usr/bin/python3', '-I', __file__, str(fd), str(db), json.dumps(live), *map(str, profiles)]
            with subprocess.Popen(argv, user=uid, group=gid, extra_groups=(), pass_fds=(fd,),
                                  env={'HOME': str(c.HOME), 'PATH': '/usr/bin'},
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
                try:
                    if not select.select([child.stdout], [], [], DEADLINE_S)[0]:
                        raise ValueError('last-status inspection timed out')
                    line = child.stdout.readline()
                    if line == b'copied\n':
                        directory = os.open(path.parent, os.O_DIRECTORY | os.O_CLOEXEC)
                        try:
                            os.fsync(directory)
                        finally:
                            os.close(directory)
                        copied = True
                        check()
                        go = True
                        line, _ = child.communicate(b'commit\n', timeout=DEADLINE_S)
                    else:
                        child.wait(timeout=DEADLINE_S)
                    result = json.loads(line)
                    state = result.get('state') if isinstance(result, dict) else None
                    if (child.returncode != 0 or state not in ('pruned', 'none', 'held', 'unknown')
                            or state != 'unknown' and type(result.get('removed')) is not int):
                        raise ValueError('last-status receipt is unreadable')
                finally:
                    if child.poll() is None:
                        child.kill()
    except (OSError, ValueError, StoreError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as error:
        reason = 'offline last-status inspection or authority unverified (' + type(error).__name__ + ')'
        result = {'state': 'unknown', 'reason': reason} if go else {'state': 'held', 'reason': reason, 'removed': 0}
    if created:
        try:
            if path.stat().st_size:
                result['backup' if copied else 'partial_copy'] = str(path)
            else:
                path.unlink()
        except OSError:
            result['backup_note'] = 'window backup could not be inspected'
    return result


def _as_owner(what, profile=None):
    """One read of a profile (default: the active one) in a child of its owner: `_db` refuses a file that is not
    the caller's."""
    import om_core as c
    import om_orca
    uid, gid = c.uidgid()
    owner = {'user': uid, 'group': gid, 'extra_groups': ()} if os.geteuid() == 0 else {}
    reply = subprocess.run(
        ['/usr/bin/python3', '-I', __file__, what, str(profile or om_orca.profile_path().parent / 'profile-state.db')],
        **owner, env={'HOME': str(c.HOME), 'PATH': '/usr/bin'},
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=DEADLINE_S)
    if reply.returncode != 0:
        raise ValueError('The saved Orca profile could not be read.')
    return json.loads(reply.stdout)


def _documents(profile, *domains):
    _sqlite_authority(profile)
    with _db(profile, 'ro') as db:
        db.execute('BEGIN')
        if db.execute('PRAGMA user_version').fetchone() != (PROFILE_VERSION,):
            raise ValueError('unknown profile database version')
        return [_document(db, domain, 1) for domain in domains]


def _restart_setting(profile):
    value = _documents(profile, 'settings')[0].get(RESTART_SETTING, False)  # Orca acts only on an explicit true.
    if type(value) is not bool:
        raise ValueError('unreadable Orca restart setting')
    return value


def _workspace_settings(profile):
    settings, repos = _documents(profile, 'settings', 'repos')
    if not isinstance(settings, dict) or not isinstance(repos, list) or any(not isinstance(r, dict) for r in repos):
        raise ValueError('unreadable Orca workspace settings')
    # Only what the worktree-folder check needs leaves the child.
    return {'settings': {key: settings.get(key) for key in ('workspaceDir', 'hostSettingOverrides')},
            'repos': [{key: repo.get(key) for key in ('kind', 'worktreeBasePath')} for repo in repos]}


def workspace_settings(profile):
    """Orca's own worktree-folder settings and each repository's base, from the profile database at `profile`.
    Raises ValueError, OSError or SubprocessError when unproved."""
    return _as_owner('workspace-settings', profile)


def orca_resumes_work():
    """Whether Orca itself continues agents after a restart: True, False, or None when that cannot be read.

    Orca keeps its settings in profile-state.db; the orca-data.json beside it is an old copy."""
    try:
        value = _as_owner('restart-setting')
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return value if type(value) is bool else None


def owner_saved_panes():
    """`saved_panes` for a caller that may be root. Raises ValueError, OSError or SubprocessError when unproved."""
    saved = _as_owner('saved-panes')
    return {'tabs': {tab: (worktree, leaves) for tab, (worktree, leaves) in saved['tabs'].items()},
            'revisions': saved['revisions'], 'conversations': saved['conversations']}


def _main():
    reads = {'restart-setting': _restart_setting, 'saved-panes': saved_panes, 'workspace-settings': _workspace_settings}
    if sys.argv[1] in reads:
        print(json.dumps(reads[sys.argv[1]](pathlib.Path(sys.argv[2]))))
        return
    granted = False

    def authorize():
        nonlocal granted
        print('copied', flush=True)
        granted = sys.stdin.readline() == 'commit\n'
        return granted

    fd, status, live, *profiles = sys.argv[1:]
    try:
        with os.fdopen(int(fd), 'wb') as backup:
            result = prune_database(pathlib.Path(status), list(map(pathlib.Path, profiles)), _loads(live),
                                    backup, authorize, owner_home=os.environ['HOME'])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error, RecursionError) as error:
        reason = (str(error) if type(error) is ValueError else getattr(error, 'sqlite_errorname', type(error).__name__))
        result = {'state': 'unknown', 'reason': reason} if granted else {'state': 'held', 'reason': reason, 'removed': 0}
    print(json.dumps(result), flush=True)


if __name__ == '__main__':
    _main()
