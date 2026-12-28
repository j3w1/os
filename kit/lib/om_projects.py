"""Repository registry, and the project placement audit.

`audit()` is the project placement check. Keeping it here lets the machine
doctor call the same implementation in process rather than relying on a command
resolved through `$PATH`. om_core is imported as `c`, so the local config
variable is `cfg`.
"""
import argparse,difflib,json,os,pathlib,shlex,stat
from omctl.style import echo,stdout as styled_stdout
import om_core as c
from om_policy import RETIRED_ORCA_DROPINS
DROPINS=c.ORCA_DROPINS
# Root-owned, outside every writable profile, for the same reason the standalone boundary
# record is: a completed cutover must be proved by a record the migrated agent cannot write.
MIGRATIONS=c.VAR/'project-migrations.jsonl'
# The account that must own that record and its directory. Root, because an agent able to
# author it could certify that its own migration was already finished.
MIGRATIONS_OWNER=0


def directories(repo):
    return c.repo_roots(repo)


# How each inspect_repo() state reads on a terminal: a clone is the normal case, an
# empty registered root is waiting for `projects clone`, anything else needs a look.
_STATE_ROLE={'GIT / HEAD PRESENT':'ok','REGISTERED / EMPTY':'muted','INITIALIZED / NO HEAD':'warn',
             'NONEMPTY / NOT GIT':'error'}


def render_list(rows,st=None):
    """`projects list` as a table: the words are inspect_repo()'s, the colour its meaning."""
    from omctl.style import PLAIN,decorate
    st=st or PLAIN
    width=max([len(x['repo']) for x in rows]+[7])+2
    lines=[st.paint('PROJECT'.ljust(width)+'STATE','muted') if not st.plain else 'PROJECT'.ljust(width)+'STATE']
    lines+=[x['repo'].ljust(width)+st.paint(x['state'],_STATE_ROLE.get(x['state'],'warn')) for x in rows]
    empty=[x['repo'] for x in rows if x['state']=='REGISTERED / EMPTY']
    if empty:
        lines+=['',decorate(str(len(empty))+' registered but empty; clone one with: omctl projects clone PROJECT apply',st)]
    return '\n'.join(lines)


def inspect_repo(repo):
    root=directories(repo)[0]
    if not root.exists(): return 'MISSING'
    if root.is_symlink(): return 'SYMLINK — REFUSED'
    if not any(root.iterdir()): return 'REGISTERED / EMPTY'
    rc,_=c.capture(['git','-C',str(root),'rev-parse','--verify','HEAD'])
    if rc==0:return 'GIT / HEAD PRESENT'
    return 'INITIALIZED / NO HEAD' if (root/'.git').exists() else 'NONEMPTY / NOT GIT'


def plan(action,repo,cfg,new=None):
    c.name(repo,c.REPO)
    if action=='add-repo':
        if repo in cfg['repos']:return {'action':'noop','reason':'Already registered; no files or services changed.','repo':repo}
        case_matches=[r for r in cfg['repos'] if r.casefold()==repo.casefold()]
        if case_matches:raise ValueError('Repository spelling/case conflicts with '+case_matches[0]+'. Use the registered exact name; no second root created.')
        for p in directories(repo):
            if p.exists() or p.is_symlink():raise ValueError('Unregistered destination already exists: '+str(p)+'; inspect/adopt explicitly.')
        return {'action':action,'repo':repo,'suggestions':difflib.get_close_matches(repo,cfg['repos'],n=3,cutoff=.72),'paths':[str(p) for p in directories(repo)]}
    if repo not in cfg['repos']:raise ValueError('Not registered: '+repo)
    if action not in ('rename','unregister'):raise ValueError('Unknown action')
    if action=='rename':
        c.name(new,c.REPO)
        if new==repo:return {'action':'noop','repo':repo,'reason':'Same name.'}
        if new in cfg['repos']:raise ValueError('Target '+new+' is already registered. For an empty typo, unregister '+repo+' instead; never merge directories.')
        for p in directories(new):
            if p.exists() or p.is_symlink():raise ValueError('Target exists: '+str(p))
    # Deliberately bounded: typo cleanup has no force / recursive-deletion option.
    for p in directories(repo):
        if p.is_symlink():raise ValueError('Refusing symlink '+str(p))
        if p.exists() and any(p.iterdir()):raise ValueError('Nonempty: '+str(p)+'. Preserve the data; finish Git worktree/archive migration before changing registration.')
    return {'action':action,'repo':repo,'new':new,'paths':[str(p) for p in directories(repo)],'data_policy':'empty roots only; no recursive deletion'}


def assert_unused(*repos,live_ok=False):
    """Nothing may still use these registrations. Rename and migrate move folders, so Orca must be
    stopped and no CE worker may run. For unregister, a CE worker inside the roots refuses even
    though the roots are empty. Orca's own workspaces are checked separately."""
    for d in c.records(c.LOCAL_REG):
        if d.get('project') in repos:raise ValueError('Preview '+d['id']+' still uses this project.')
    if not live_ok:
        # Do not revoke/move paths under a running Orca namespace.
        rc,state=c.capture(['systemctl','is-active',c.ORCA_UNIT])
        if not c.inspectable(rc,state):
            raise ValueError('Cannot determine whether Orca is running ('+state+'); migration refused.')
        if state.strip() not in ('inactive','failed'):
            raise ValueError('Stop/drain Orca first: omctl host orca stop apply. Paired clients are preserved.')
    rc,out,units=c.list_agent_units()
    if rc:raise ValueError('Cannot verify active OS worker state.')
    if not live_ok:
        if units:raise ValueError('OS worker units exist. Finish/stop them before rename or unregister.')
        return
    roots=[str(r) for repo in repos for r in c.repo_roots(repo)]
    for unit in units:
        rc,where=c.capture(['systemctl','show','-p','WorkingDirectory','--value',unit])
        if rc:raise ValueError('Cannot read where '+unit+' works; unregister refused.')
        where=where.strip()
        if any(where==r or where.startswith(r+'/') for r in roots):
            raise ValueError(unit+' works in '+where+'. Finish/stop it before unregister.')


def _orca_unregister(repo, read):
    """Return the matched setup ID (or an owed lookup) and whether deletion is safe."""
    roots = directories(repo)
    result = read('project', 'setups', '--host', 'local', '--environment', 'local').get('result', {})
    setups = result.get('setups')
    complete = isinstance(setups, list) and not result.get('truncated')
    matches = []
    for setup in setups if isinstance(setups, list) else ():
        if (not isinstance(setup, dict) or not isinstance(setup.get('path'), str)
                or not isinstance(setup.get('id'), str) or not setup['id']):
            complete = False
        elif setup.get('hostId') == 'local' and setup['path'] == str(roots[0]):
            matches.append(setup)
        elif setup.get('hostId') is None:
            complete = False
    if len(matches) > 1:
        raise ValueError('Found several Orca setups for ' + str(roots[0]) + ': '
                         + ', '.join(s['id'] for s in matches) + '. Unregister refused.')
    setup = matches[0] if matches else {}
    setup_id = setup.get('id') if complete else 'ID'
    identities = tuple(value for value in (setup.get('id'), setup.get('repoId')) if value)

    for group, host, path, identity in (('worktree', 'hostId', 'path', 'id'),
                                        ('terminal', 'executionHostId', 'worktreePath', 'handle')):
        result = read(group, 'list', '--limit', '1000', '--environment', 'local').get('result', {})
        rows = result.get(group + 's')
        if not isinstance(rows, list):
            complete = False
            continue
        scope = result.get('hostScope')
        complete = (complete and result.get('truncated') is False
                    and type(result.get('totalCount')) is int and result['totalCount'] == len(rows)
                    and isinstance(scope, dict)
                    and isinstance(scope.get('hostIds'), list) and 'local' in scope['hostIds']
                    and isinstance(scope.get('omittedHostIds'), list) and 'local' not in scope['omittedHostIds'])
        for row in rows:
            if not isinstance(row, dict) or not all(isinstance(row.get(k), str)
                                                    for k in (host, path, identity)):
                complete = False
                continue
            where = pathlib.PurePath(row[path])
            worktree_id = row.get('worktreeId', '')
            if row[host] == 'local' and (
                any(where.is_relative_to(root) for root in roots)
                or row.get('repoId') in identities or row.get('projectHostSetupId') in identities
                or isinstance(worktree_id, str) and worktree_id.partition('::')[0] in identities
            ):
                raise ValueError('Orca ' + group + ' ' + row[identity] + ' still uses ' + repo
                                 + ' at ' + str(where) + '. Finish or remove it before unregistering.')
    return setup_id, complete


def update(cfg,change):
    if change['action']=='noop':return False
    role=change['action'];r=change['repo'];new=change.get('new')
    if role in ('rename','unregister'):assert_unused(r,live_ok=role=='unregister')
    if not _policy_is_current(cfg):
        raise ValueError('Orca policy is unsafe or retired; run omctl host orca stage apply before a registry update.')
    if role == 'unregister':
        from om_orca_maintenance import owner_reader
        read_orca = owner_reader(timeout=10)
        setup_id, safe = _orca_unregister(r, read_orca)
    before=json.dumps(cfg,indent=2)+'\n'
    changed_dirs=[]
    try:
        if role=='add-repo':
            for p in directories(r): c.user_dir(p);changed_dirs.append(p)
            cfg['repos'].append(r)
        elif role=='rename':
            for a,b in zip(directories(r),directories(new)):
                if a.exists():a.rename(b);changed_dirs.append((a,b))
            cfg['repos']=[new if x==r else x for x in cfg['repos']]
        else:
            # Remove empty roots last, after all checks; never rm -rf.
            cfg['repos'].remove(r)
        c.atomic(c.CONFIG,json.dumps(cfg,indent=2)+'\n')
        if role=='unregister':
            for p in directories(r):
                if p.exists():p.rmdir();changed_dirs.append(p)
    except Exception:
        c.atomic(c.CONFIG,before)
        for item in reversed(changed_dirs):
            if role=='add-repo' and item.exists():item.rmdir()
            elif role=='rename':item[1].rename(item[0])
            elif role=='unregister':c.user_dir(item)
        raise
    if role == 'unregister' and setup_id is not None:
        command = ('project', 'setup-delete', '--setup', setup_id, '--host', 'local', '--environment', 'local')
        if (safe and not any(p.exists() or p.is_symlink() for p in directories(r))
                and read_orca(*command, '--force').get('ok')):
            echo('Removed Orca setup ' + setup_id + '.')
        else:
            import om_settings
            reason = ' The Orca inventory was incomplete.' if not safe else ''
            echo('Orca cleanup still owed for ' + str(directories(r)[0]) + '.' + reason
                 + f" As {om_settings.core_snapshot()['linux_user']}, recheck with orca project setups --host local --environment local --json."
                 + ' If the exact setup remains, follow the checks in docs/run/PROJECTS.md#advanced-registration'
                 + ' before running ' + shlex.join(('orca', *command)) + ' with the verified setup ID.')
    return True


def git_worktrees(root):
    """Every worktree Git reports for a repository; an unreadable or stale list refuses.

    `as_owner` because a root login shell without SUDO_UID is not j3w1: git then refuses the
    owner's checkout as dubiously owned, which is a calling-context refusal, not a verdict.
    A `prunable` entry is metadata `git worktree repair` cannot fix, so it is refused before
    anything moves rather than surfacing as a failure in the middle of the transaction.
    """
    rc, out = c.capture(c.as_owner(['git', '-C', str(root), 'worktree', 'list', '--porcelain']))
    if rc: raise ValueError('Cannot inspect Git worktrees for ' + str(root) + ': ' + out.strip())
    paths, stale, current = [], [], None
    for line in out.splitlines():
        if line.startswith('worktree '):
            current = line.split(' ', 1)[1]; paths.append(current)
        elif line.startswith('prunable') and current is not None:
            stale.append(current)
    if stale:
        raise ValueError('Git still lists stale worktrees for ' + str(root) + ': ' + ', '.join(stale)
                         + '. Run git -C ' + str(root) + ' worktree prune first; this command will not '
                         'move a repository whose worktree metadata is already broken.')
    return paths


def _reported_dir(out):
    """The absolute directory in a merged stdout/stderr capture, or None."""
    for line in out.splitlines():
        candidate = line.strip()
        if candidate.startswith('/'):
            try:
                if pathlib.Path(candidate).is_dir(): return candidate
            except OSError: continue
    return None


def recorded_migrations():
    """Completed cutovers this machine recorded, newest last; an unsafe ledger refuses.

    The record exists so a replay claim rests on evidence, so it is held to the rule the
    standalone boundary record is held to: owned by the account that owns the state
    directory it lives in — root on this machine — and not writable by group or other.
    """
    parent = MIGRATIONS.parent
    if parent.is_symlink() or not parent.is_dir():
        raise ValueError('Migration ledger directory is missing or unsafe: ' + str(parent))
    directory = parent.stat()
    if directory.st_uid != MIGRATIONS_OWNER or directory.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise ValueError('Migration ledger directory is not owned exclusively by uid '
                         + str(MIGRATIONS_OWNER) + ': ' + str(parent))
    if MIGRATIONS.is_symlink(): raise ValueError('Migration ledger is a symlink: ' + str(MIGRATIONS))
    if not MIGRATIONS.is_file(): return []
    info = MIGRATIONS.stat()
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise ValueError('Migration ledger is group/other writable: ' + str(MIGRATIONS))
    if info.st_uid != MIGRATIONS_OWNER:
        raise ValueError('Migration ledger is not owned by uid ' + str(MIGRATIONS_OWNER) + ': '
                         + str(MIGRATIONS) + '; refusing to read it as evidence.')
    try: text = MIGRATIONS.read_text()
    except OSError as exc:
        raise ValueError('Cannot read the migration ledger ' + str(MIGRATIONS) + ': ' + str(exc))
    entries = []
    for line in text.splitlines():
        if not line.strip(): continue
        try: entries.append(json.loads(line))
        except ValueError: raise ValueError('Migration ledger is malformed: ' + str(MIGRATIONS))
    return entries


def record_migration(repo, new):
    """Record the finished cutover, so a replay is proved rather than guessed.

    The moved root's device and inode are recorded with the names. A name can be retired and
    registered again for an unrelated project; the directory this migration actually produced
    cannot be, so the identity is what a replay claim is checked against.
    """
    info = os.lstat(c.HOME / 'dev' / new)
    entries = recorded_migrations() + [{'from': repo, 'to': new, 'at': c.iso_now().isoformat(),
                                        'root_dev': info.st_dev, 'root_ino': info.st_ino}]
    c.atomic(MIGRATIONS, ''.join(json.dumps(e, sort_keys=True) + '\n' for e in entries), mode=0o644)


def daemon_reload(check=True):
    """Reload systemd's view of the regenerated drop-in; separated so tests never touch it.

    Rollback cannot afford to abort on a reload, so it asks for the return code instead of an
    exception — and then reports it, because a restored file is not a reloaded unit.
    """
    if check: c.run(['systemctl', 'daemon-reload']); return 0
    return c.capture(['systemctl', 'daemon-reload'])[0]


def _managed_parent(path):
    """Prove every parent below HOME is a real directory, not a path escape."""
    try: relative = path.relative_to(c.HOME)
    except ValueError: raise ValueError('Managed root escapes the owner home: ' + str(path))
    current = c.HOME
    for part in relative.parts[:-1]:
        current /= part
        if current.is_symlink() or not current.is_dir():
            raise ValueError('Unsafe managed-root parent: ' + str(current))


def _root_state(path):
    """Return absent/empty/nonempty after rejecting links and non-directories."""
    _managed_parent(path)
    try: info = os.lstat(path)
    except FileNotFoundError: return 'absent', None
    if stat.S_ISLNK(info.st_mode): raise ValueError('Refusing symlink target root: ' + str(path))
    if not stat.S_ISDIR(info.st_mode): raise ValueError('Refusing non-directory target root: ' + str(path))
    if path.is_mount(): raise ValueError('Refusing mounted target root: ' + str(path))
    uid, gid = c.uidgid()
    if (info.st_uid, info.st_gid) != (uid, gid):
        import om_settings
        raise ValueError(f"Refusing managed root not owned by {om_settings.core_snapshot()['linux_user']}: " + str(path))
    try: occupied = any(path.iterdir())
    except OSError as exc: raise ValueError('Cannot inspect managed root ' + str(path) + ': ' + str(exc))
    return ('nonempty' if occupied else 'empty'), info


def _dedupe(items):
    return list(dict.fromkeys(items))


def converged_profiles(cfg, repo, new):
    renamed = []
    for entry in cfg.get('writable_profiles', []):
        parts = entry.split('/')
        renamed.append('/'.join(parts[:-1] + [new]) if parts[-1] == repo else entry)
    return _dedupe(renamed)


def _worktree_targets(repo, linked, previous):
    """Translate the plan's original linked paths forward, or retain them on rollback."""
    destination = c.HOME / 'worktrees' / repo
    former = c.HOME / 'worktrees' / previous
    targets = []
    for raw in linked:
        path = pathlib.Path(raw)
        if path.parent == destination:
            targets.append(path)
        elif path.parent == former:
            targets.append(destination / path.name)
        else:
            raise ValueError('Linked worktree lives outside the registered root: ' + str(path))
    return targets


def _worktree_key(path):
    """Name a worktree independently of which registration currently holds it."""
    path = pathlib.Path(path)
    return 'root' if path.parent == c.HOME / 'dev' else 'linked:' + path.name


def worktree_heads(paths):
    """The commit each worktree is on before the move, or None for a proved unborn branch.

    A failure to read HEAD is not evidence of an unborn branch: a timeout or a refused probe
    fails the same way, and recording that as "unborn" would quietly weaken the check made
    after the move. Only a HEAD that resolves to no commit while still being a readable
    symbolic ref is unborn; anything else refuses here, before a single path is touched.
    """
    heads = {}
    for path in paths:
        rc, out = c.capture(c.as_owner(['git', '-C', str(path), 'rev-parse', '--verify', 'HEAD']))
        head = c.object_id(out) if not rc else None
        if head is None:
            rc, _ = c.capture(c.as_owner(['git', '-C', str(path), 'symbolic-ref', '--quiet', 'HEAD']))
            if rc: raise ValueError('Cannot read the current commit of ' + str(path)
                                    + '; migration refused before anything moves: ' + out.strip())
        heads[_worktree_key(path)] = head
    return heads


def verify_worktrees(repo, expected, heads=None):
    """Verify Git's complete worktree set, common directory, and HEAD.

    With `heads` from the plan, every worktree must still be on the exact commit it was on
    before the move, and one that was on an unborn branch must still have a readable HEAD ref.
    Without it — the replay path, which has no before-state to compare — a readable HEAD or a
    valid unborn HEAD is all that can honestly be asked.
    """
    root = c.HOME / 'dev' / repo
    reported = [pathlib.Path(x) for x in git_worktrees(root)]
    wanted = [root, *map(pathlib.Path, expected)]
    if set(reported) != set(wanted) or len(reported) != len(wanted):
        raise ValueError('Git worktree set differs after migration: expected '
                         + ', '.join(map(str, wanted)) + '; found ' + ', '.join(map(str, reported)))
    common_wanted = (root / '.git').resolve()
    for target in wanted:
        if target.is_symlink() or not target.is_dir():
            raise ValueError('Migrated worktree is missing or unsafe: ' + str(target))
        rc, common = c.capture(c.as_owner(['git', '-C', str(target), 'rev-parse',
                                           '--path-format=absolute', '--git-common-dir']))
        reported = _reported_dir(common)
        try: common_path = pathlib.Path(reported).resolve() if reported else pathlib.Path()
        except (OSError, RuntimeError): common_path = pathlib.Path()
        if rc or common_path != common_wanted:
            raise ValueError('Worktree ' + str(target)
                             + ' still points outside the migrated repository: ' + common.strip())
        rc, out = c.capture(c.as_owner(['git', '-C', str(target), 'rev-parse', '--verify', 'HEAD']))
        head = c.object_id(out) if not rc else None
        recorded = heads.get(_worktree_key(target)) if heads is not None else None
        if recorded is not None:
            if head != recorded:
                raise ValueError('Worktree ' + str(target) + ' no longer carries the commit it had '
                                 'before the migration: expected ' + recorded + ', found '
                                 + (head or out.strip() or 'no readable HEAD'))
        elif head is None:
            # A checkout on an unborn branch has no commit to name yet. Its HEAD is still a
            # readable ref, and refusing it would refuse to migrate a fresh clone's own work.
            rc, _ = c.capture(c.as_owner(['git', '-C', str(target), 'symbolic-ref', '--quiet', 'HEAD']))
            if rc: raise ValueError('Worktree ' + str(target) + ' has no readable HEAD')


def unaccounted_worktree_entries(repo, linked):
    """Entries under the registered worktree root that Git does not call worktrees of it.

    Everything under the root moves with it, but only the worktrees Git reports are repaired,
    so anything else would arrive with back-pointers nobody fixes.
    """
    root = c.HOME / 'worktrees' / repo
    if not root.is_dir(): return []
    known = {pathlib.Path(w) for w in linked}
    return sorted(str(path) for path in root.iterdir() if path not in known)


def _policy_is_current(cfg):
    if not DROPINS.exists(): return True
    if DROPINS.is_symlink() or not DROPINS.is_dir(): return False
    return not any((DROPINS/n).exists() or (DROPINS/n).is_symlink() for n in RETIRED_ORCA_DROPINS)


def _completed_replay(repo, new, cfg):
    old_states = [_root_state(path)[0] for path in directories(repo)]
    if old_states != ['absent'] * len(old_states):
        raise ValueError('Ambiguous partial migration: OLD is unregistered but managed OLD roots remain.')
    new_states = [_root_state(path)[0] for path in directories(new)]
    if any(state not in ('empty', 'nonempty') for state in new_states):
        raise ValueError('Ambiguous partial migration: NEW is registered but its managed roots are incomplete.')
    if new_states[0] != 'nonempty':
        raise ValueError('Ambiguous partial migration: NEW has no occupied canonical repository.')
    all_worktrees = git_worktrees(c.HOME / 'dev' / new)
    root = c.HOME / 'dev' / new
    linked = [pathlib.Path(x) for x in all_worktrees if pathlib.Path(x) != root]
    outside = [str(path) for path in linked if path.parent != c.HOME / 'worktrees' / new]
    if outside:
        raise ValueError('Ambiguous partial migration: NEW has worktrees outside its registered root: '
                         + ', '.join(outside))
    strangers = unaccounted_worktree_entries(new, linked)
    if strangers:
        raise ValueError('Ambiguous partial migration: the registered worktree root holds entries Git '
                         'does not list as worktrees of ' + str(root) + ': ' + ', '.join(strangers))
    verify_worktrees(new, linked)
    if profile_changes(cfg, repo, new):
        raise ValueError('Ambiguous partial migration: writable_profiles still names OLD.')
    if cfg.get('writable_profiles', []) != _dedupe(cfg.get('writable_profiles', [])):
        raise ValueError('Ambiguous partial migration: writable_profiles is not converged uniquely.')
    if not _policy_is_current(cfg):
        raise ValueError('Ambiguous partial migration: generated project policy does not match config.')


def migrate_plan(repo, new, cfg):
    """An occupied registration moves with its Git metadata; it is never merged or emptied.

    `rename` deliberately refuses a non-empty root, because emptying one loses work. A real
    cutover needs the opposite: move everything, then repair the Git back-pointers that a
    bare directory move would break.
    """
    c.name(repo, c.REPO); c.name(new, c.REPO)
    if new == repo: return {'action': 'noop', 'repo': repo, 'reason': 'Same name.'}
    source_registered = repo in cfg['repos']
    target_registered = new in cfg['repos']
    if not source_registered:
        if not target_registered: raise ValueError('Not registered: ' + repo)
        # What this command itself did is all a replay may claim. The record is written last,
        # after every verification, so a matching record proves the cutover finished — and the
        # two things it cannot prove are checked here: that OLD really is gone, and that NEW
        # still holds a populated repository. Drift acquired later is a question for the
        # doctor, not a reason to call a finished migration partial.
        old_states = [_root_state(path)[0] for path in directories(repo)]
        if old_states != ['absent'] * len(old_states):
            raise ValueError('Ambiguous partial migration: OLD is unregistered but managed OLD '
                             'roots remain.')
        state, root = _root_state(c.HOME / 'dev' / new)
        if state != 'nonempty':
            raise ValueError('Ambiguous partial migration: NEW has no occupied canonical repository.')
        # Absent OLD plus a healthy registered NEW is also what a mistyped OLD name looks like,
        # and a retired-then-reused NEW name looks like it too. Only this machine's own record
        # of the finished cutover, bound to the directory it produced, tells them apart.
        if not any(e.get('from') == repo and e.get('to') == new
                   and e.get('root_dev') == root.st_dev and e.get('root_ino') == root.st_ino
                   for e in recorded_migrations()):
            # No record: say as precisely as possible what is wrong with the state instead.
            _completed_replay(repo, new, cfg)
            raise ValueError('Not registered: ' + repo + '. No completed ' + repo + ' to ' + new
                             + ' migration of the present ' + str(c.HOME / 'dev' / new) + ' is '
                             'recorded in ' + str(MIGRATIONS) + ', so this is not a replay; refusing '
                             'to report an unrelated registration as finished work.')
        return {'action': 'noop', 'repo': repo, 'new': new,
                'reason': 'Exact migration already complete; OLD is absent and NEW holds the '
                          'recorded repository. This says nothing about later drift.',
                'target_registration': 'registered_completed', 'target_action': 'none',
                'data_merge': False}

    source_states = [_root_state(path)[0] for path in directories(repo)]
    if any(state not in ('empty', 'nonempty') for state in source_states):
        raise ValueError('Registered source has missing managed roots; migration refused as ambiguous.')
    if source_states[0] != 'nonempty':
        raise ValueError('Source canonical repository is empty. Use the empty-registration rename command.')

    target_states = [_root_state(path)[0] for path in directories(new)]
    if target_registered:
        if target_states != ['empty'] * len(target_states):
            populated = [str(path) for path, state in zip(directories(new), target_states)
                         if state == 'nonempty']
            missing = [str(path) for path, state in zip(directories(new), target_states)
                       if state == 'absent']
            detail = (' Managed data exists: ' + ', '.join(populated) + '.' if populated else '')
            detail += (' Registered placeholder roots are missing: ' + ', '.join(missing) + '.'
                       if missing else '')
            raise ValueError('Target ' + new + ' is registered but is not a complete empty placeholder.'
                             + detail + ' Never merge two registrations.')
        target_registration, target_action = 'registered_empty_placeholder', 'absorb'
    else:
        if target_states != ['absent'] * len(target_states):
            raise ValueError('Unregistered target has existing managed roots; migration refused: '
                             + ', '.join(str(path) for path, state in zip(directories(new), target_states)
                                        if state != 'absent'))
        target_registration, target_action = 'absent', 'populate'
    moves = []
    for a, b in zip(directories(repo), directories(new)):
        moves.append((a, b))
    source = c.HOME / 'dev' / repo
    all_worktrees = git_worktrees(source)
    if source not in map(pathlib.Path, all_worktrees):
        raise ValueError('Canonical source is missing from its Git worktree list: ' + str(source))
    linked = [w for w in all_worktrees if pathlib.Path(w) != source]
    outside = [w for w in linked if pathlib.Path(w).parent != c.HOME / 'worktrees' / repo]
    if outside:
        raise ValueError('Linked worktrees live outside the registered root: ' + ', '.join(outside)
                         + '. Move or remove them first; this command will not guess their new home.')
    strangers = unaccounted_worktree_entries(repo, linked)
    if strangers:
        raise ValueError('The registered worktree root holds entries Git does not list as worktrees of '
                         + str(source) + ': ' + ', '.join(strangers) + '. Move or remove them first; '
                         'this command repairs only the worktrees of the repository it moves.')
    rc, dirty = c.capture(c.as_owner(['git', '-C', str(source), 'status', '--porcelain']))
    return {'action': 'migrate', 'repo': repo, 'new': new,
            'moves': [[str(a), str(b)] for a, b in moves],
            'linked_worktrees': linked,
            'worktree_heads': worktree_heads([source, *map(pathlib.Path, linked)]),
            'source_dirty': bool(dirty.strip()) if rc == 0 else 'unknown',
            'profiles': profile_changes(cfg, repo, new),
            'profile_result': converged_profiles(cfg, repo, new),
            'target_registration': target_registration,
            'target_action': target_action,
            'data_merge': False,
            'data_policy': ('moves every OLD path intact; an absorb removes only the independently '
                            'verified empty placeholder roots; no user data is merged or discarded')}


def profile_changes(cfg, repo, new):
    """Writable profile entries named after the repository being renamed, and their new names."""
    changes = []
    for entry in cfg.get('writable_profiles', []):
        parts = entry.split('/')
        if parts[-1] == repo:
            changes.append([entry, '/'.join(parts[:-1] + [new])])
    return changes


def migrate(cfg, change):
    """Move one registration in a rollback-safe transaction; never merge its data."""
    if change['action'] == 'noop': return False
    repo, new = change['repo'], change['new']
    if c.CONFIG.is_symlink() or not c.CONFIG.is_file():
        raise ValueError('Configuration is missing or unsafe: ' + str(c.CONFIG))
    before = c.CONFIG.read_text()
    try: original_cfg = json.loads(before)
    except ValueError as exc: raise ValueError('Configuration is malformed: ' + str(exc))
    if original_cfg != cfg:
        raise ValueError('Configuration changed since it was read; migration refused.')
    if DROPINS.exists() and (DROPINS.is_symlink() or not DROPINS.is_dir()):
        raise ValueError('Orca policy directory is unsafe: ' + str(DROPINS))
    # The public plan is advisory. Everything consequential is derived again while the
    # caller holds /run/om-workspace.lock, immediately before the first rmdir/rename.
    change = migrate_plan(repo, new, cfg)
    if change['action'] == 'noop': return False
    assert_unused(repo, new)
    if not _policy_is_current(cfg):
        raise ValueError('Orca policy is unsafe or retired; run omctl host orca stage apply before migration.')

    candidate = json.loads(json.dumps(cfg))
    candidate['repos'] = _dedupe([new if item == repo else item for item in cfg['repos']])
    candidate['writable_profiles'] = converged_profiles(cfg, repo, new)
    source_metadata = {}
    for source in directories(repo):
        info = os.lstat(source)
        source_metadata[str(source)] = (info.st_dev, info.st_ino)
    placeholder_metadata = []
    moved = []
    try:
        if change['target_action'] == 'absorb':
            for target in directories(new):
                state, info = _root_state(target)
                if state != 'empty':
                    raise ValueError('Target placeholder changed before absorption: ' + str(target))
                target.rmdir()
                placeholder_metadata.append((target, info))
        for a, b in (map(pathlib.Path, pair) for pair in change['moves']):
            move_path(a, b); moved.append((a, b))
        c.atomic(c.CONFIG, json.dumps(candidate, indent=2) + '\n')
        repair_worktrees(new, change['linked_worktrees'], repo, heads=change['worktree_heads'])

        for old, fresh in zip(directories(repo), directories(new)):
            if old.exists() or old.is_symlink():
                raise ValueError('Final source path still exists: ' + str(old))
            state, info = _root_state(fresh)
            if state not in ('empty', 'nonempty') or (info.st_dev, info.st_ino) != source_metadata[str(old)]:
                raise ValueError('Final target path is not the intact moved source: ' + str(fresh))
        if json.loads(c.CONFIG.read_text()) != candidate:
            raise ValueError('Final registry/profile config does not match the migration.')
        if not _policy_is_current(candidate):
            raise ValueError('Orca policy changed during migration.')
        verify_worktrees(new, _worktree_targets(new, change['linked_worktrees'], repo),
                         change['worktree_heads'])
    except Exception as failure:
        rollback_errors, unverified = [], []
        for a, b in reversed(moved):
            try:
                if a.exists() or a.is_symlink():
                    raise ValueError('original path already exists: ' + str(a))
                move_path(b, a)
            except Exception as exc: rollback_errors.append('move ' + str(b) + ' -> ' + str(a) + ': ' + str(exc))
        if moved and not rollback_errors:
            # Repair and verification are reported apart here. A source whose Git metadata could
            # not be verified before the attempt must not be described as a failed restoration.
            try: repair_worktrees(repo, change['linked_worktrees'], new, verify=False)
            except Exception as exc: rollback_errors.append('Git repair: ' + str(exc))
            else:
                try: verify_worktrees(repo, _worktree_targets(repo, change['linked_worktrees'], new),
                                      change['worktree_heads'])
                except Exception as exc: unverified.append('Git metadata: ' + str(exc))
        for target, info in placeholder_metadata:
            try:
                if target.exists() or target.is_symlink():
                    raise ValueError('target already exists')
                target.mkdir()
                os.chmod(target, stat.S_IMODE(info.st_mode))
                os.chown(target, info.st_uid, info.st_gid)
            except Exception as exc: rollback_errors.append('placeholder ' + str(target) + ': ' + str(exc))
        try: c.atomic(c.CONFIG, before)
        except Exception as exc: rollback_errors.append('config: ' + str(exc))
        cfg.clear(); cfg.update(original_cfg)
        unverified_detail = ('; restored but not verified: ' + '; '.join(unverified)) if unverified else ''
        if rollback_errors:
            raise RuntimeError(str(failure) + '; rollback incomplete: ' + '; '.join(rollback_errors)
                               + unverified_detail) from failure
        if unverified:
            raise RuntimeError(str(failure) + '; every moved path, the placeholder directories, the exact '
                               'configuration were restored, but what was restored '
                               'did not verify: ' + '; '.join(unverified)) from failure
        raise
    try: record_migration(repo, new)
    except Exception as exc:
        raise RuntimeError('The migration completed and verified, and nothing was rolled back, but the '
                           'completed-migration record could not be written (' + str(exc) + '). The machine '
                           'is migrated; no repair is needed. The only consequence is that repeating this '
                           'command refuses instead of reporting a no-op. Verify the end state with the '
                           'documented checks rather than re-running the migration.') from exc
    cfg.clear(); cfg.update(candidate)
    return True


def move_path(source, target):
    """Single-filesystem directory rename, split out for failure-injection tests."""
    source.rename(target)


def repair_worktrees(repo, linked, previous, verify=True, heads=None):
    """Point every worktree's Git metadata at the new location, and prove it took.

    A directory move leaves .git back-pointers naming the old path. `git worktree repair`
    fixes them, and every retained worktree is then re-read: identity, HEAD and remote.
    Rollback passes verify=False so that restoring the paths and judging their metadata stay
    two separately reported outcomes.
    """
    root = c.HOME / 'dev' / repo
    linked_targets = _worktree_targets(repo, linked, previous)
    targets = [str(root), *map(str, linked_targets)]
    rc, out = c.capture(c.as_owner(['git', '-C', str(root), 'worktree', 'repair'] + targets[1:]))
    if rc: raise ValueError('git worktree repair failed: ' + out.strip())
    if verify: verify_worktrees(repo, linked_targets, heads)
    echo(('Repaired and verified ' if verify else 'Restored the Git back-pointers of ')
          + str(len(targets)) + ' worktree(s) under ' + str(root))


def main(argv=None):
    ap=argparse.ArgumentParser(prog='omctl projects',description=__doc__)
    sp=ap.add_subparsers(dest='action',required=True)
    for act in ('add-repo','rename','unregister','migrate'):
        a=sp.add_parser(act);a.add_argument('repo')
        if act in ('rename','migrate'):a.add_argument('new')
        a.add_argument('--allow-similar',action='store_true')
    a=sp.add_parser('list');a.add_argument('--json',action='store_true')
    a=sp.add_parser('clone');a.add_argument('repo');a.add_argument('--json',action='store_true')
    argv,applied=c.take_apply(argv)
    if argv[:1]==['clone']:
        # One clone: registration if needed, the checks and the verification live there.
        import om_project_create
        return om_project_create.main(argv+(['apply'] if applied else []))
    a=ap.parse_args(argv);a.apply=applied;cfg=c.config();c.require_host(c.DEV_HOST,root=False)
    if a.action=='list':
        rows=[{'repo':r,'state':inspect_repo(r),'path':str(c.HOME/'dev'/r)} for r in cfg['repos']]
        if a.json:print(json.dumps(rows,indent=2))
        else:print(render_list(rows,styled_stdout()))
        return 0
    # Even an already-completed apply replay is an owner operation. Do not let its
    # no-op return bypass the same authority gate used by a mutating migration.
    if a.apply:c.require_host(c.DEV_HOST)
    planner=migrate_plan if a.action=='migrate' else plan
    change=(planner(a.repo,a.new,cfg) if a.action=='migrate'
            else planner(a.action,a.repo,cfg,getattr(a,'new',None)))
    print(json.dumps(change,indent=2))
    if change['action']=='noop':return 0
    if not a.apply:echo('PLAN ONLY. Repeat with apply at the end.');return 0
    if change.get('suggestions') and not a.allow_similar:raise ValueError('Similar registered names found. Choose the intended exact name, or explicitly add --allow-similar.')
    # The layout is enforced here, by the mutation, not by whoever remembered to run
    # the doctor first. Same findings, same matrix; the doctor only renders them.
    import om_project_contract as contract
    contract.enforce(contract.REGISTRY_MUTATION,findings=contract.inspect(dropins=DROPINS))
    with c.lock('/run/om-workspace.lock'):
        cfg=c.config()
        changed=(migrate(cfg,migrate_plan(a.repo,a.new,cfg)) if a.action=='migrate'
                 else update(cfg,plan(a.action,a.repo,cfg,getattr(a,'new',None))))
    if not changed:echo('Nothing to do: the state under the lock already matched the plan.');return 0
    if a.action=='unregister':
        echo('Unregistered '+a.repo+'.')
        return 0
    echo('Registration updated. No agent restart was performed. Additions reach running Orca only after a drained omctl host orca restart apply.')
    return 0


def audit(deep=False):
    """Project placement audit: {level, check, detail} rows, worst-first grading
    left to the caller. Read-only; it never moves or deletes anything.

    The checks live in om_project_contract; this is the row shape the doctor and
    the console read, rendered from the same findings the mutation guards enforce."""
    import om_project_contract as contract
    return contract.rows(contract.inspect(deep, dropins=DROPINS))


def audit_main(argv=None) -> int:
    import om_project_contract as contract
    ap = argparse.ArgumentParser(prog='omctl projects check')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--deep', action='store_true')
    a = ap.parse_args(argv)
    findings = contract.inspect(a.deep, dropins=DROPINS)
    shown = findings + contract.sidebar_findings()      # advisory rows are shown, never graded into the exit status
    if a.json:
        print(json.dumps(contract.payload(shown), indent=2))
    else:
        from omctl import style
        print(contract.render(shown, style.stdout()))
    return contract.exit_code(findings)
