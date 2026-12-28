"""The project contract: one set of invariants, inspected once, enforced everywhere.

The home layout, the authority files and the generated Orca policy are checked
here as data-bearing findings. The commands that can damage the layout (registry
and worktree changes, policy generation, activation) call `enforce()` themselves,
so protection never depends on someone running `omctl projects check`
first. The doctor renders the same findings; it does not own the rules.

Every finding names the capabilities it blocks. A condition blocks an operation
only when that operation would make it worse or depend on it: a misplaced
worktree stops another worktree being created, but it must never stop the policy
reconcile that has nothing to do with it, and stale generated policy must never
block its own repair. That matrix is `MATRIX`, and it is data so tests can walk it.

Read-only. Nothing here moves, deletes or writes anything.
"""
from __future__ import annotations

import io
import json
import os
import re
import pathlib
import shlex
import stat
import subprocess
from dataclasses import dataclass, asdict

import ce_core as c
from ce_policy import orca_dropins, RETIRED_ORCA_DROPINS

DROPINS = c.ORCA_DROPINS
AUTHORITY_FILES = (c.AUTHORITY,)
FORBIDDEN_ROOTS = ('Dev', 'repos', 'Worktrees', '.ce-systems')
DEEP_SKIP = {'node_modules', 'vendor', '.git', 'ms-playwright', 'npm', 'pnpm', 'pip', 'uv'}

# Domains
LAYOUT, AUTHORITY, RUNTIME_POLICY, ADVISORY = 'layout', 'authority', 'runtime_policy', 'advisory'
DOMAINS = (LAYOUT, AUTHORITY, RUNTIME_POLICY, ADVISORY)

# Statuses. DRIFT is a known divergence between generated policy and its canonical
# rendering, with operation-specific consequences: neither "ignore it" nor "the
# layout is broken".
PASS, INFO, WARN, DRIFT, FAIL, NOT_TESTED = 'PASS', 'INFO', 'WARN', 'DRIFT', 'FAIL', 'NOT_TESTED'
SEVERITY = {PASS: 0, INFO: 0, WARN: 1, NOT_TESTED: 1, DRIFT: 1, FAIL: 2}

# Capabilities: the operations a finding can block.
REGISTRY_MUTATION = 'workspace_registry_mutation'
WORKTREE_MUTATION = 'worktree_mutation'
POLICY_GENERATION = 'workspace_policy_generation'
POLICY_RECONCILE = 'workspace_policy_reconcile'
ORCA_ACTIVATION = 'orca_activation'
ALL = (REGISTRY_MUTATION, WORKTREE_MUTATION, POLICY_GENERATION, POLICY_RECONCILE, ORCA_ACTIVATION)
TOPOLOGY = (REGISTRY_MUTATION, WORKTREE_MUTATION)

STAGE_POLICY = 'sudo omctl host orca stage apply'
RELEASE_APPLY = 'sudo omctl host update apply'

#: finding id -> (domain, statuses that block, capabilities blocked, repair hint).
#: A finding blocks its capabilities only while its status is one of the blocking
#: statuses; an INFO or PASS row of the same id blocks nothing.
MATRIX = {
    'workspace-parent':         (LAYOUT, (FAIL,), ALL, RELEASE_APPLY),
    'mutable-workspace-parent': (AUTHORITY, (FAIL,), ALL, RELEASE_APPLY),
    'mutable-authority':        (AUTHORITY, (FAIL,), ALL, RELEASE_APPLY),
    'authority-missing':        (AUTHORITY, (FAIL,), ALL, RELEASE_APPLY),
    'unexpected-home-entry':    (ADVISORY, (), (), 'owner review; never relocate to silence a checker'),
    'unregistered-dev':         (LAYOUT, (FAIL,), TOPOLOGY, 'sudo omctl projects add NAME apply, or owner review'),
    'unregistered-worktrees':   (LAYOUT, (FAIL,), TOPOLOGY, 'sudo omctl projects add NAME apply, or owner review'),
    'registered-root':          (LAYOUT, (FAIL,), TOPOLOGY, RELEASE_APPLY + ' recreates missing registered roots'),
    'misplaced-worktree':       (LAYOUT, (FAIL,), TOPOLOGY, 'reviewed migration; omctl tasks add creates worktrees in place'),
    'forbidden-root':           (LAYOUT, (FAIL,), TOPOLOGY, 'owner review'),
    'git-worktrees':            (LAYOUT, (), (), ''),
    'git-in-tool-state':        (ADVISORY, (), (), ''),
    'registered-root-state':    (ADVISORY, (), (), ''),
    'orca-invariant-policy':    (RUNTIME_POLICY, (FAIL,), (REGISTRY_MUTATION, ORCA_ACTIVATION), STAGE_POLICY),
    'orca-workspace-policy':    (RUNTIME_POLICY, (DRIFT,), (REGISTRY_MUTATION,), STAGE_POLICY),
    'orca-policy-activation':   (RUNTIME_POLICY, (), (), 'sudo omctl host orca activate apply'),
    'workspace':                (LAYOUT, (), (), ''),
    'sidebar':                  (ADVISORY, (), (), ''),
}


@dataclass(frozen=True)
class Finding:
    id: str
    domain: str
    status: str
    detail: str
    subject: str = ''
    blocks: tuple = ()
    repairable_by: str = ''

    def as_dict(self) -> dict:
        d = asdict(self)
        d['blocks'] = list(self.blocks)
        return d


def finding(fid: str, status: str, detail: str, subject: str = '', *, repairable_by: str = '') -> Finding:
    domain, blocking, caps, repair = MATRIX[fid]
    blocks = tuple(caps) if status in blocking else ()
    return Finding(fid, domain, status, detail, subject, blocks,
                   repairable_by or (repair if blocks or status == DRIFT else ''))


# ---------- inspection ----------

def _git_worktree_paths(root: pathlib.Path):
    """Reported worktree paths, or None when git could not answer.

    Through as_owner: under sudo, root reading a j3w1-owned checkout hits git's
    dubious-ownership refusal, and a guard that fails closed on that would refuse
    every registry mutation an owner shell runs.
    """
    return c.git_worktrees(root)


def _worktree_porcelain(output: bytes):
    if not output.endswith(b'\0\0'):
        return None
    paths = []
    for record in output[:-2].split(b'\0\0'):
        first, *fields = record.split(b'\0')
        path = pathlib.Path(os.fsdecode(first.removeprefix(b'worktree ')))
        if not first.startswith(b'worktree ') or not path.is_absolute():
            return None
        if fields != [b'bare']:
            if len(fields) < 2:
                return None
            head, ref, *flags = fields
            if not re.fullmatch(rb'HEAD (?:[0-9a-f]{40}|[0-9a-f]{64})', head) or not (
                    ref == b'detached' or ref.startswith(b'branch refs/') and len(ref) > len(b'branch refs/')):
                return None
            if any(flag.partition(b' ')[0] not in (b'locked', b'prunable') for flag in flags):
                return None
        paths.append(path)
    return paths


def _git_worktree_batch(roots):
    """One owner confinement. Each checkout's byte payload and exit status have their own frame."""
    if not roots:
        return {}
    script = """
import subprocess
import sys

for root in sys.argv[1:]:
    payload = b''
    try:
        answer = subprocess.run(['/usr/bin/git', '-C', root, 'worktree', 'list', '--porcelain', '-z'],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2)
        if answer.returncode == 0:
            payload = answer.stdout
    except (OSError, subprocess.TimeoutExpired):
        pass
    sys.stdout.buffer.write(len(payload).to_bytes(4, 'big'))
    sys.stdout.buffer.write(payload)
"""
    command = c.as_owner(['/usr/bin/python3', '-I', '-c', script, *map(str, roots)])
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=3 * len(roots) + 5)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode:
        return {}
    frames = io.BytesIO(result.stdout)
    reported = {}
    for root in roots:
        length = frames.read(4)
        if len(length) != 4:
            return {}
        size = int.from_bytes(length, 'big')
        payload = frames.read(size)
        if len(payload) != size:
            return {}
        reported[root] = _worktree_porcelain(payload)
    return {} if frames.read(1) else reported


def inspect(deep: bool = False, *, home=None, cfg=None, dropins=None, authority=None,
            trusted_uids=(0,), policy=None, batch_worktrees=False) -> list:
    """Every finding about the project contract, layout first.

    The keyword arguments exist for tests and for callers that already hold a
    configuration document; production callers pass nothing and the live host is
    inspected. `trusted_uids` is who may own the project parents and the authority
    files: root on the appliance, the test account under a temporary home. `policy`
    is a ce_orca.policy_state() document; None asks the live service. Never takes
    a lock.
    """
    home = pathlib.Path(home) if home is not None else c.HOME
    cfg = cfg if cfg is not None else c.config()
    dropins = pathlib.Path(dropins) if dropins is not None else DROPINS
    authority = tuple(authority) if authority is not None else AUTHORITY_FILES + (c.CONFIG,)
    out: list[Finding] = []
    add = out.append

    allowed = set(cfg['home_entries'])
    for p in sorted(home.iterdir()):
        if p.name not in allowed:
            add(finding('unexpected-home-entry', WARN, str(p), str(p)))
    for parent in ('dev', 'worktrees'):
        top = home / parent
        if top.is_symlink() or not top.is_dir():
            add(finding('workspace-parent', FAIL, str(top) + ' missing or symlinked', str(top)))
            continue
        st = top.stat()
        if st.st_uid not in trusted_uids or st.st_mode & 0o022:
            add(finding('mutable-workspace-parent', FAIL, str(top), str(top)))
        for p in sorted(top.iterdir()):
            if p.name not in cfg['repos']:
                add(finding('unregistered-' + parent, FAIL, str(p), str(p)))
    states = {}
    worktrees = None
    if batch_worktrees:
        roots = [home / 'dev' / r for r in cfg['repos']]
        worktrees = _git_worktree_batch([p for p in roots if not p.is_symlink() and (p / '.git').exists()])
    for r in cfg['repos']:
        for parent in ('dev', 'worktrees'):
            q = home / parent / r
            if q.is_symlink() or not q.is_dir():
                add(finding('registered-root', FAIL, str(q) + ' missing or symlinked', str(q)))
        p = home / 'dev' / r
        if p.is_symlink() or not p.is_dir():
            continue
        if not (p / '.git').exists():
            states[r] = 'EMPTY' if not any(p.iterdir()) else 'NONEMPTY / NOT GIT'
            continue
        states[r] = 'GIT'
        reported = _git_worktree_paths(p) if worktrees is None else worktrees.get(p)
        if reported is None:
            add(finding('git-worktrees', NOT_TESTED, r + ': cannot inspect', r))
            continue
        for wp in reported:
            wp = wp.resolve()
            if wp != p.resolve() and wp.parent != (home / 'worktrees' / r).resolve():
                add(finding('misplaced-worktree', FAIL, str(wp), str(wp)))
    for name_ in FORBIDDEN_ROOTS:
        if (home / name_).exists():
            add(finding('forbidden-root', FAIL, str(home / name_), str(home / name_)))
    for p in authority:
        p = pathlib.Path(p)
        try:
            st = p.stat()
        except FileNotFoundError:
            add(finding('authority-missing', FAIL, str(p) + ' is missing', str(p)))
            continue
        if st.st_uid not in trusted_uids or st.st_mode & 0o022:
            add(finding('mutable-authority', FAIL, str(p), str(p)))
    if deep:
        out.extend(tool_state_git(home))
    if not out:
        add(finding('workspace', PASS,
                    'Registered roots, Git worktree locations, and policy ownership match.'))
    add(finding('registered-root-state', INFO, json.dumps(states, sort_keys=True)))
    if dropins.exists():
        wanted = orca_dropins(cfg, home)
        for filename in RETIRED_ORCA_DROPINS:
            p = dropins / filename
            if p.exists() or p.is_symlink():
                add(finding('orca-invariant-policy', FAIL, filename + ' is retired; stage trusted-owner '
                            'policy, never remove a live setting by hand.', filename))
        for filename,text in wanted.items():
            p=dropins/filename
            if p.is_symlink() or not p.is_file() or p.read_text()!=text:
                add(finding('orca-invariant-policy', FAIL, filename+' differs from generated Orca policy.',filename))
        out.extend(activation_findings(cfg, policy))
    return out


def bound_seats(tabs, inventory, projects) -> tuple[dict, list]:
    """({terminal handle: seat}, projects whose records were unreadable) from protected bindings, never a title.

    Root's standing-role and Pod-start records (`ce_cleanup_state presentation`) bind a Director, lead or Pod
    coordinator terminal; a verified direct Coordinator launch receipt binds a direct coordinator. A bare shell and
    a Pod worker have neither."""
    import ce_coordinator_launch as launch
    import ce_orca_names as names
    seats, unread = {}, []
    for project in sorted(projects):
        try:
            rows = launch._read_standing_roles(project)
        except launch.Refused:
            unread.append(project)
            continue
        for row in rows:
            handle, role = row.get('terminal'), row.get('role')
            if isinstance(handle, str) and handle and role in names._TAB_PREFIX:
                seats[handle] = role if seats.get(handle, role) == role else None    # two roles: unbound
    for tab in tabs:
        handle = tab.get('handle') if isinstance(tab, dict) else None
        if not isinstance(handle, str) or handle in seats:
            continue
        try:
            _tree, where = launch.coordinator_workspace(tab, inventory)
            if where is not None and launch.read_coordinator_launch(tab, where) is not None:
                seats[handle] = 'coordinator'
        except (OSError, ValueError, KeyError, TypeError, launch.Refused):
            pass
    return {handle: seat for handle, seat in seats.items() if seat}, unread


def _is_live_terminal(tab) -> bool:
    """Return True only when Orca's terminal row positively reports a live local terminal."""
    if not isinstance(tab, dict):
        return False
    return (tab.get('executionHostId', 'local') == 'local'
            and tab.get('connected') is True
            and tab.get('orphaned') is False)


SIDEBAR_WORKER_READ_SECONDS = 25


def sidebar_worker_run_plan(objectives):
    """Build eligible Pod Runs and coordinator worktree paths across all open objectives.

    Every open objective on a Run contributes its path before filtering by implement assignments,
    so a shared/multi-objective Run is never misattributed to a single coordinator worktree.
    """
    all_run_paths = {}
    impl_runs = set()
    objective_paths = set()
    complete = objectives is not None
    for obj in objectives or ():
        if obj.problem:
            complete = False
            continue
        if isinstance(obj.worktree, str) and obj.worktree:
            objective_paths.add(obj.worktree)
        if obj.run:
            all_run_paths.setdefault(obj.run, set()).add(obj.worktree)
            if obj.assignment_records is None or any(
                    isinstance(record, dict) and record.get('role') == 'implement' and record.get('void') is not True
                    for record in obj.assignment_records):
                impl_runs.add(obj.run)
    runs = {run: set(all_run_paths[run]) for run in impl_runs}
    return runs, objective_paths, complete


def sidebar_worker_worktree_id(worker, objective_paths=()):
    """Return a worker's child worktreeId only when its resource is active/retained and not a coordinator worktree."""
    resource = worker.get('resource')
    if not isinstance(resource, dict):
        return None
    if (resource.get('ownershipState') == 'released'
            and resource.get('releaseState') == 'released'
            and not resource.get('retainedReason')):
        return None
    wid = resource.get('worktreeId')
    if not isinstance(wid, str) or not wid:
        return None
    wt_path = wid.split('::', 1)[1] if '::' in wid else wid
    if wt_path in objective_paths:
        return None
    return wid


def sidebar_worker_parents(read, objectives, *, runtime=None):
    """Read each Pod Run directly, including retained workers whose terminals have already exited.

    Native worker resources carry their workspace independently of live terminal inventory.
    A Run with several objective paths cannot prove the intended coordinator, and already-released
    historical workers or coordinator objective worktrees are never mapped as another objective's child.
    """
    runs, objective_paths, complete = sidebar_worker_run_plan(objectives)
    by_worktree = {}
    for run, paths in sorted(runs.items()):
        if len(paths) != 1:
            complete = False
            continue
        reply = read('orchestration', 'worker-list', '--environment', 'local', '--run', run, '--limit', '100')
        result = reply.get('result')
        scope = result.get('scope') if isinstance(result, dict) else None
        observed = (reply.get('_meta') or {}).get('runtimeId')
        if (reply.get('ok') is not True or (runtime and observed != runtime)
                or scope != {'source': 'flag', 'run': run} or c.orca_worker_page_problem(result)
                or result['page']['hasMore']):
            complete = False
            continue
        for worker in result['workers']:
            if worker.get('runId') != run:
                complete = False
                continue
            wid = sidebar_worker_worktree_id(worker, objective_paths)
            if wid:
                by_worktree.setdefault(wid, set()).update(paths)
    return ({wid: next(iter(paths)) for wid, paths in by_worktree.items() if len(paths) == 1},
            complete and all(len(paths) == 1 for paths in by_worktree.values()))


def _sidebar_workers():
    """Read the host's supervised workers and Pod objectives for the CLI audit."""
    import time
    from ce_hermes_broker import pod_command
    from ce_orca_names import orca
    from ce_pod_reads import Problem, objectives

    deadline = time.monotonic() + SIDEBAR_WORKER_READ_SECONDS

    def read(*words):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {}
        try:
            return {'ok': True, 'result': orca(*words, '--full', local=True, timeout=remaining)}
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return {}

    try:
        status = subprocess.run(pod_command('status', '--all', '--json'), cwd=c.HOME,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        return sidebar_worker_parents(read, objectives(status.returncode, status.stdout))
    except (OSError, ValueError, subprocess.TimeoutExpired, Problem):
        return {}, False


def sidebar_placement(trees, repos, *, home=None, worker_parents=None, worker_coverage=True):
    """Named placement findings from one local Orca inventory. Never grants write authority."""
    from ce_admin_fam_pod import clean
    from ce_coordinator_launch import ANALYSTS_ROOT_REL
    from ce_orca_names import lead_label
    from ce_roles_thin import resolve_lead_parent

    home = pathlib.Path(home) if home is not None else c.HOME
    root = home / 'worktrees'
    director = root / 'os/director'
    lab = home.joinpath(*ANALYSTS_ROOT_REL)
    worker_parents = worker_parents or {}
    if not worker_coverage:
        yield finding('sidebar', INFO, 'Pod worker placement could not be fully verified.')
    local = [row for row in trees if isinstance(row, dict) and row.get('hostId') == 'local'
             and row.get('isArchived') is not True]

    def native_id(row):
        return row.get('worktreeId') or row.get('id')

    by_path = {}
    by_id = {}
    reported_director_problems = set()
    for row in local:
        if isinstance(row.get('path'), str):
            by_path.setdefault(pathlib.Path(row['path']), []).append(row)
        rid = native_id(row)
        if isinstance(rid, str) and rid:
            by_id[rid] = row

    reported_director_problems = set()
    for row in local:
        if row.get('isMainWorktree') is not False or not isinstance(row.get('path'), str):
            continue
        path = pathlib.Path(row['path'])
        repo = path.parent.name
        lead = path.parent.parent == root and repo in repos and path.name == 'lead'
        wid = native_id(row)
        parent = row.get('parentWorktreeId')
        parent_path = worker_parents.get(wid)
        ordinary_task = False
        if lead:
            info = resolve_lead_parent(repo, home=home, trees=local, repos=repos)
            if info['problem']:
                if repo not in reported_director_problems:
                    reported_director_problems.add(repo)
                    display = ' '.join(clean(row.get('displayName'), 160).split()) or clean(path.name, 160)
                    yield finding('sidebar', WARN, f"{display}: {info['problem']} Lead was not moved.", str(path))
                continue
            expected = pathlib.Path(info['path'])
            label = '★ Director' if info['scope'] == 'global' else f'{repo} Director'
        elif parent_path and path != pathlib.Path(parent_path):
            expected, label = pathlib.Path(parent_path), 'its Pod coordinator'
        elif path == director:
            if parent:
                yield finding('sidebar', WARN, '★ Director has an Orca parent; expected a top-level row.', str(path))
            continue
        elif path.parent.parent == root and repo in repos and path.name == 'director':
            info = resolve_lead_parent(repo, home=home, trees=local, repos=repos)
            if info['problem']:
                if repo not in reported_director_problems:
                    reported_director_problems.add(repo)
                    yield finding('sidebar', WARN, f"{info['problem']} Lead was not moved.", str(path))
            elif parent:
                yield finding('sidebar', WARN, f'{repo} Director has an Orca parent; expected a top-level row.', str(path))
            continue
        elif lab == path or lab in path.parents:
            expected, label = lab, 'Lab'
        elif path.parent.parent == root and repo in repos:
            expected, label = path.parent / 'lead', lead_label(repo)
            ordinary_task = not parent_path
        else:
            continue
        display = ' '.join(clean(row.get('displayName'), 160).split()) or clean(path.name, 160)
        subject = str(path)
        candidates = [item for item in by_path.get(expected, ()) if item.get('isMainWorktree') is (expected == lab)]
        expected_row = candidates[0] if len(candidates) == 1 else {}
        expected_id = native_id(expected_row)
        parent_repair = ''
        if lead and expected_id and len(by_path[path]) == 1:
            parent_repair = _lead_sidebar_repair(row, '--parent-worktree', 'id:' + expected_id)
        parent_row = by_id.get(parent)
        parent_is_repo_row = (
            isinstance(parent_row, dict)
            and parent_row.get('isMainWorktree') is True
            and isinstance(parent_row.get('path'), str)
            and pathlib.Path(parent_row['path']) != lab
        )
        if not parent:
            reason = ''
            if ordinary_task:
                reason = ' An explicit no-parent choice and an accidental omission can look identical.'
            target = f' Expected {label}.' if worker_coverage or not ordinary_task else ''
            yield finding('sidebar', WARN, f'{display} has no Orca parent.{target}{reason}', subject,
                          repairable_by=parent_repair)
        elif ordinary_task and not worker_coverage and parent != expected_id and not parent_is_repo_row:
            yield finding('sidebar', INFO, f'{display} has a parent but its expected parent could not be verified.',
                          subject)
        elif not expected_id:
            yield finding('sidebar', WARN, f'{display} has an Orca parent but {label} is unavailable for verification.',
                          subject)
        elif parent != expected_id or (
                row.get('parentWorktreeInstanceId') is not None
                and row['parentWorktreeInstanceId'] != (
                    expected_row.get('worktreeInstanceId') or expected_row.get('instanceId'))):
            yield finding('sidebar', WARN, f'{display} is under a different Orca parent. Expected {label}.', subject,
                          repairable_by=parent_repair)


def _lead_sidebar_repair(row, option, value):
    address = row.get('address')
    selector = address.get('worktree') if isinstance(address, dict) else None
    if not isinstance(selector, str) or not selector.startswith('identity:'):
        return ''
    return shlex.join(['orca', 'worktree', 'set', '--environment', 'local', '--worktree',
                       selector, option, value, '--json'])


def _visual_layout_titles(terminal_inventory) -> dict[str, str]:
    """Map terminal handle -> real tab title from `orca terminal list --include-visual-layouts`."""
    titles = {}
    if not isinstance(terminal_inventory, dict):
        return titles

    def walk(node, tab_title=None):
        if isinstance(node, dict):
            if node.get('type') == 'terminal':
                handle = node.get('handle')
                if isinstance(handle, str) and handle and isinstance(tab_title, str) and tab_title:
                    titles[handle] = tab_title
            elif isinstance(node.get('tabs'), list):
                for tab in node['tabs']:
                    if isinstance(tab, dict):
                        walk(tab.get('panes'), tab.get('title'))
            else:
                for value in node.values():
                    walk(value, tab_title)
        elif isinstance(node, list):
            for item in node:
                walk(item, tab_title)

    walk(terminal_inventory.get('visualLayouts'))
    return titles


def sidebar_findings(*, home=None, cfg=None, native=None, seats=None, worker_parents=None,
                     worker_coverage=True) -> list:
    """Advisory Sidebar-rule rows (docs/agents/ORCA.md#sidebar) for `omctl projects check` only; never part of `inspect()`.

    Task worktrees of registered repositories with no Orca parent or a raw name, seat tabs whose title breaks the
    `<Role> │ model/effort[ │ job]` format, and any other live tab whose title is not in that standard format. A
    tab's seat comes from its protected binding (``bound_seats``) before its title, so a seat whose title hides its
    role is still checked; unbound tabs whose title names a seat follow the seat rules; all other positively live
    tabs are checked by title shape alone without claiming worker or dispatch ownership. WARN rows only report:
    they block nothing, rename nothing and do not change the exit status of `projects check`."""
    import ce_orca_names as names
    from ce_admin_fam_pod import clean
    home = pathlib.Path(home) if home is not None else c.HOME
    repos = set((cfg if cfg is not None else c.config())['repos'])
    read = native or (lambda *argv: names.orca(*argv, local=True))
    try:
        inventory = read('worktree', 'ps', '--limit', str(names.ORCA_SNAPSHOT_LIMIT))
        trees = names._rows(inventory, 'worktrees')
        term_inventory = read('terminal', 'list', '--include-visual-layouts')
        tabs = names._rows(term_inventory, 'terminals')
    except (OSError, ValueError, subprocess.TimeoutExpired):   # Orca absent, refused or incomplete: said, never guessed
        return [finding('sidebar', INFO, 'Orca was not read; the Sidebar rule was not checked.')]
    visual_titles = _visual_layout_titles(term_inventory)
    out, shown = [], {}
    coverage = worker_coverage
    if native is None and worker_parents is None:
        worker_parents, coverage = _sidebar_workers()
    out.extend(sidebar_placement(trees, repos, home=home, worker_parents=worker_parents, worker_coverage=coverage))
    for row in trees:
        path = pathlib.Path(str(row.get('path') or '')) if isinstance(row, dict) else pathlib.Path()
        if (not isinstance(row, dict) or row.get('hostId') != 'local' or row.get('isMainWorktree') is not False
                or row.get('isArchived') is True or path.parent.parent != home / 'worktrees'
                or path.parent.name not in repos):
            continue
        name = ' '.join(str(row.get('displayName') or '').split())
        repo = path.parent.name
        shown[str(path)] = (name, repo)
        if path.name == 'lead':
            expected_name = names.lead_label(repo)
            if row.get('displayName') != expected_name:
                rename = _lead_sidebar_repair(row, '--display-name', expected_name)
                display = clean(name, 160) or path.name
                out.append(finding('sidebar', WARN, f'{display} should be named {expected_name}.', str(path),
                                   repairable_by=rename))
            chip = row.get('repo')
            if not isinstance(chip, str) or not chip:
                out.append(finding('sidebar', INFO, f'{expected_name}: Orca did not report the repository chip label.',
                                   str(path)))
            elif chip != repo:
                inspect_repo = shlex.join(['orca', 'repo', 'show', '--environment', 'local', '--repo',
                                           'path:' + str(home / 'dev' / repo), '--json'])
                out.append(finding('sidebar', WARN, f'{expected_name} has repository chip label {clean(chip, 160)!r}. '
                                   f'Expected {repo!r}. Inspect its Orca registration with `{inspect_repo}`.',
                                   str(path)))
        elif not name or name == path.name or names.is_branch_slug(name) or names.raw_name(name):
            out.append(finding('sidebar', WARN, str(path) + ' shows a raw name: ' + (name or '(none)') + '.', str(path)))
    projects = {pathlib.Path(str(tab.get('worktreePath'))).parent.name for tab in tabs
                if isinstance(tab, dict) and str(tab.get('worktreePath')) in shown}
    bound, unread = (seats or bound_seats)(tabs, inventory, projects)
    for project in unread:
        out.append(finding('sidebar', INFO, 'The seat records of ' + project + ' were not read; its tabs were '
                           'checked by title only.', project))
    prefixes = {prefix: seat for seat, prefix in names._TAB_PREFIX.items()}
    for tab in tabs:
        if not isinstance(tab, dict):
            continue
        handle = tab.get('handle')
        title = visual_titles[handle] if isinstance(handle, str) and handle in visual_titles else str(tab.get('title') or '')
        seat = bound.get(handle)
        seat = seat or prefixes.get(title.split(' │ ', 1)[0].split(' · ', 1)[0].strip())
        if seat is not None:
            workspace, repo = shown.get(str(tab.get('worktreePath')), (None, None))
            problems = names.title_problems(title, seat, workspace=workspace, repo=repo)
            if problems:
                out.append(finding('sidebar', WARN, 'Tab ' + repr(title) + ' breaks the tab format ('
                                   + ', '.join(problems) + ').', str(handle or '')))
            continue
        if _is_live_terminal(tab) and not names.is_standard_tab_title(title):
            out.append(finding('sidebar', WARN, 'Tab ' + repr(title) + ' has a title not in the standard format.',
                               str(handle or '')))
    return out or [finding('sidebar', PASS,
                           'Task worktrees have parents and names; live and seat tab titles follow the format.')]


#: Where tools keep the Git caches they manage, relative to the owner's home, with the role marker that
#: layout carries. INFO for one of these means "the layout this tool writes", never "verified content": a
#: tool updating its cache (a new commit, a moved HEAD, changed files) changes nothing here and needs no CE
#: review. CODEX_HOME comes from ce_core.env_values(); Orca keeps a managed Codex home of its own.
CODEX_MARKETPLACE = ('Codex plugin marketplace cache', '.agents/plugins/marketplace.json')
#: ce_install.RETIRED_PROFILE: task output that once lived in CE's own state (tests keep the two equal).
RETIRED_TASKS = '.local/state/ce-dev/tasks'
#: The Git configuration an ordinary cache layout carries: what `git init` writes, line for line. A tool's cache
#: holds only core settings (and, for a SHA-256 repository, its object format), one per line, in the form Git
#: writes them: a bare [core] or [extensions] header, then `key = value` with the value a tool writes. That
#: form is a strict subset of Git's syntax, which Git reads one way only. Anything else is not this layout and
#: stays a WARN that names it, even a spelling Git would accept: a remote, a branch, a subsection, a quote,
#: an escape, a comment, a carriage return, a byte order mark (SEAL #97 R11).
_BOOL = r'true|false'
ORDINARY_GIT_CONFIG = {'core': {'repositoryformatversion': r'[01]', 'bare': r'false', 'filemode': _BOOL,
                                'logallrefupdates': _BOOL, 'ignorecase': _BOOL, 'precomposeunicode': _BOOL,
                                'symlinks': _BOOL},
                       'extensions': {'objectformat': r'sha1|sha256'}}
#: Keys every ordinary layout writes.
REQUIRED_GIT_KEYS = (('core', 'repositoryformatversion'), ('core', 'bare'))
GIT_CONFIG_LIMIT = 65536
_GIT_HEADER = re.compile(r'\[([a-z]+)\]')
#: A value of characters Git reads literally (no quote, escape, comment or space), so the key is named first and
#: the value is then held to that key's written form.
_GIT_SETTING = re.compile(r'[ \t]*([A-Za-z][A-Za-z0-9]*)[ \t]*=[ \t]*([A-Za-z0-9._/:+-]*)')


def tool_caches(home: pathlib.Path) -> dict:
    """{absolute cache path: (role, role marker)} for the configured tool caches under `home`."""
    codex = pathlib.Path(c.env_values()['CODEX_HOME']).relative_to(c.HOME)
    return {home / codex / '.tmp/plugins': CODEX_MARKETPLACE,
            home / '.config/orca/codex-runtime-home/home/.tmp/plugins': (CODEX_MARKETPLACE[0]
                                                                         + ' (Orca-managed Codex home)',
                                                                         CODEX_MARKETPLACE[1])}


def git_config_lines(text: str) -> list:
    """[(section, key, value)] of a configuration in the ordinary form above, with (section, None, None) for
    each header where it stands, so an empty section is seen too; ValueError names the first line that is not
    in the form. Empty lines are allowed; keys are read without case, as Git reads them."""
    lines, section = [], None
    for number, line in enumerate(text.split('\n'), 1):
        if line == '':
            continue
        header = _GIT_HEADER.fullmatch(line)
        if header:
            section = header.group(1)
            lines.append((section, None, None))
            continue
        setting = _GIT_SETTING.fullmatch(line)
        if setting is None or section is None:
            raise ValueError('line ' + str(number) + ' is not in the form Git writes')
        lines.append((section, setting.group(1).lower(), setting.group(2)))
    return lines


def git_config_entries(text: str) -> list:
    """[(section, key, value)]: the settings of git_config_lines, as Git lists them."""
    return [line for line in git_config_lines(text) if line[1] is not None]


def _git_config_problem(path: pathlib.Path, owner=None):
    """Why .git/config is not an ordinary cache layout's configuration, or None. Read as text, size-bounded,
    against an allow list: no Git is run and no include is followed. The file is opened without following a
    link and checked on the open descriptor, so what is read is what was checked."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or (owner is not None and st.st_uid != owner) or st.st_mode & 0o022:
            return '.git/config is not a plain file of the home owner\'s'
        data = f.read(GIT_CONFIG_LIMIT + 1)
    if len(data) > GIT_CONFIG_LIMIT:
        return 'its Git configuration is larger than ' + str(GIT_CONFIG_LIMIT) + ' bytes'
    try:
        lines = git_config_lines(data.decode('ascii'))
    except (UnicodeDecodeError, ValueError) as e:
        return 'its Git configuration is not in the form Git writes for a tool cache (' + str(e)[:80] + ')'
    entries = [line for line in lines if line[1] is not None]
    seen = set()
    for section, key, value in lines:
        if section in ('include', 'includeif'):
            return 'its Git configuration includes other files'
        if section not in ORDINARY_GIT_CONFIG:        # checked where the header stands, even with no keys under it
            return 'its Git configuration has a [' + section + '] section, which an ordinary cache layout does not'
        if key is None:
            continue
        name = section + '.' + key
        allowed = ORDINARY_GIT_CONFIG[section]
        if key not in allowed:
            return 'its Git configuration sets ' + name + ', which an ordinary cache layout does not'
        if not re.fullmatch(allowed[key], value):
            return ('its Git configuration writes ' + name + ' as ' + repr(value[:40])
                    + ', not as an ordinary cache layout writes it')
        if (section, key) in seen:
            return 'its Git configuration sets ' + name + ' more than once'
        seen.add((section, key))
    for section, key in REQUIRED_GIT_KEYS:
        if (section, key) not in seen:
            return 'its Git configuration does not set ' + section + '.' + key + ', as an ordinary cache layout does'
    if any(section == 'extensions' for section, _ in seen) and \
            not any((s, k, v) == ('core', 'repositoryformatversion', '1') for s, k, v in entries):
        return 'its Git configuration sets an extension without repository format version 1'
    return None


def _plain(p: pathlib.Path, owners, *, directory: bool):
    """Why one path is not an ordinary owned entry (a link, the wrong kind, a foreign owner, writable by
    group or others), or None."""
    st = os.lstat(p)
    if stat.S_ISLNK(st.st_mode):
        return str(p) + ' is a symbolic link'
    if not (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)):
        return str(p) + ' is not a ' + ('directory' if directory else 'regular file')
    if st.st_uid not in owners:
        return str(p) + ' is not owned by the home owner'
    if st.st_mode & 0o022:
        return str(p) + ' is writable by group or others'
    return None


#: Entries a cache's .git may hold before it is too large to classify here.
GIT_METADATA_LIMIT = 200000
#: Metadata that makes a repository share objects or refs with another one.
SHARED = {'commondir', 'gitdir', 'objects/info/alternates', 'objects/info/http-alternates'}


def _git_metadata_problem(git: pathlib.Path, owner):
    """Why a repository's own metadata is not plain and self-contained, or None. Every entry under .git, at
    any depth, is a directory or regular file of the home owner's that is not writable by group or others;
    nothing in it shares objects or refs with another repository; HEAD, config, objects and refs exist. A
    folder that cannot be read is an observation error, never an absent file. lstat only, bounded."""
    def fail(error):
        raise error
    seen, count = set(), 0
    for dirpath, dirs, files in os.walk(git, onerror=fail):
        for name in dirs + files:
            count += 1
            if count > GIT_METADATA_LIMIT:
                return '.git holds more than ' + str(GIT_METADATA_LIMIT) + ' entries to classify'
            path = pathlib.Path(dirpath) / name
            rel = str(path.relative_to(git))
            seen.add(rel)
            if rel in SHARED:
                return '.git/' + rel + ' shares objects or refs with another repository'
            problem = _plain(path, (owner,), directory=name in dirs)
            if problem:
                return problem
    problem = _plain(git, (owner,), directory=True)
    if problem:
        return problem
    for rel, directory in (('HEAD', False), ('config', False), ('objects', True), ('refs', True)):
        if rel not in seen:
            return '.git/' + rel + ' is missing'
        problem = _plain(git / rel, (owner,), directory=directory)     # the right kind, not only plain
        if problem:
            return problem
    return None


def _recognised_problem(home: pathlib.Path, root: pathlib.Path, marker: str):
    """Why a configured cache location does not have its tool's ordinary layout, or None. lstat and
    size-bounded reads only: every folder from the home down, the repository's own metadata and the role
    marker are plain, owned and not writable by others."""
    owner = os.lstat(home).st_uid
    problem = _plain(home, (owner,), directory=True)
    if problem:
        return problem
    here = home
    for part in root.relative_to(home).parts:
        here = here / part
        problem = _plain(here, (owner, 0), directory=True)     # the installer owns ~/.local itself
        if problem:
            return problem
    git = root / '.git'
    if os.path.islink(git) or not os.path.isdir(git):
        return '.git is a pointer file or symbolic link, not the repository itself'
    problem = _git_metadata_problem(git, owner)
    if problem:
        return problem
    problem = _git_config_problem(git / 'config', owner)
    if problem:
        return problem
    parts = pathlib.Path(marker).parts
    for depth in range(1, len(parts) + 1):
        here = root.joinpath(*parts[:depth])
        if not os.path.lexists(here):
            return 'its role marker ' + marker + ' is missing'
        problem = _plain(here, (owner,), directory=depth < len(parts))
        if problem:
            return problem
    return None


def classify_tool_git(home: pathlib.Path, root: pathlib.Path, caches=None) -> Finding:
    """One Git repository found in tool state: INFO when it is a configured tool cache with that tool's
    ordinary layout, otherwise WARN with the reason and what to do. Executes nothing; changes nothing."""
    home, root = pathlib.Path(home), pathlib.Path(root)
    caches = tool_caches(home) if caches is None else caches
    subject = str(root)
    try:
        if root in caches:
            role, marker = caches[root]
            problem = _recognised_problem(home, root, marker)
            if problem is None:
                return finding('git-in-tool-state', INFO, subject + ' — recognised layout: ' + role
                               + '; the tool updates it, and this is not a content or snapshot verification',
                               subject)
            return finding('git-in-tool-state', WARN, subject + ' — the ' + role + ' location, but ' + problem
                           + '; inspect it before the tool or anything else uses it', subject)
        git = root / '.git'
        if git.is_symlink() or not git.is_dir():
            return finding('git-in-tool-state', WARN, subject + ' — redirected Git metadata (.git is a pointer '
                           'file or symbolic link); inspect where it points, it is not a self-contained clone',
                           subject)
        try:
            inside = root.relative_to(home / RETIRED_TASKS)
        except ValueError:
            inside = None
        if inside is not None:
            return finding('git-in-tool-state', WARN, subject + ' — a project checkout in OS\'s retired task '
                           'location; task scratch belongs in ~/.cache/ce-dev/tasks/REPO/TASK, evidence in '
                           '~/evidence/REPO/TASK and retained archives in ~/archive/REPO. Dispose of it through a '
                           'reviewed cleanup; never move it to silence this check', subject)
        tool = root.relative_to(home).parts[:3]
        return finding('git-in-tool-state', WARN, subject + ' — not a recognised tool cache (under '
                       + '/'.join(tool) + '); projects belong in ~/dev or ~/worktrees. Identify the tool '
                       'that wrote it before removing anything', subject)
    except OSError as e:
        return finding('git-in-tool-state', WARN, subject + ' — Git metadata unreadable (' + type(e).__name__
                       + '); an observation error, not a clean result', subject)


def tool_state_git(home: pathlib.Path) -> list:
    """Every Git repository under the owner's tool folders, classified by layout. Nested repositories,
    repositories at skipped cache-folder names and configured caches reached through a link are all
    still reported."""
    home = pathlib.Path(home)
    caches = tool_caches(home)
    seen, out = set(), []

    def report(root: pathlib.Path):
        if root not in seen:
            seen.add(root)
            out.append(classify_tool_git(home, root, caches))

    for start in (home / '.config', home / '.local/state', home / '.local/share'):
        for root, dirs, files in os.walk(start):
            here = pathlib.Path(root)
            if '.git' in dirs or '.git' in files:
                report(here)
            if any(here == cache or cache in here.parents for cache in caches):
                # Inside a recognised cache nothing is skipped: a repository nested anywhere in it is reported.
                dirs[:] = [x for x in dirs if x != '.git']
                continue
            for x in dirs:
                if x != '.git' and x in DEEP_SKIP and os.path.lexists(os.path.join(root, x, '.git')):
                    report(here / x)
            dirs[:] = [x for x in dirs if x not in DEEP_SKIP]
    for root in caches:   # os.walk follows no links: a cache reached through one is still classified
        if os.path.lexists(root / '.git'):
            report(root)
    return out


def activation_findings(cfg, policy=None) -> list:
    """Pending activation is not drift: disk is right, the live process is older."""
    if policy is None:
        try:
            import ce_orca
            policy = ce_orca.policy_state(cfg)
        except Exception as e:   # a refused probe or an uninstalled Orca proves nothing
            return [finding('orca-policy-activation', NOT_TESTED,
                            'running policy generation not inspectable: ' + type(e).__name__)]
    state = policy.get('state')
    running = (policy.get('running') or {}).get('generation')
    if state == 'PENDING_ACTIVATION':
        return [finding('orca-policy-activation', WARN, 'generated policy ' + str(policy.get('disk'))
                        + ' is staged; the running invocation still uses ' + str(running)
                        + '. Activation ends live sessions, so it waits for you.')]
    if state == 'CURRENT':
        return [finding('orca-policy-activation', PASS, 'running generation ' + str(running) + ' is current')]
    if state == 'STOPPED':
        return [finding('orca-policy-activation', INFO, 'service not running; policy on disk applies at the next start')]
    if state == 'NOT_TESTED':
        return [finding('orca-policy-activation', NOT_TESTED, 'running policy generation unknown; '
                        'the next OS-performed start records it')]
    return []   # DRIFT and UNCONFIGURED are already reported by the file comparison


# ---------- grading ----------

def worst(findings, domain=None) -> str:
    rows = [f for f in findings if domain is None or f.domain == domain]
    if not rows:
        return PASS
    return max(rows, key=lambda f: SEVERITY[f.status]).status


def summary(findings) -> dict:
    return {d: worst(findings, d) for d in DOMAINS}


def exit_code(findings) -> int:
    """2 when the layout or authority is broken; 1 for anything worth a look."""
    if any(f.status == FAIL and f.domain in (LAYOUT, AUTHORITY) for f in findings):
        return 2
    return 1 if any(SEVERITY[f.status] >= 1 for f in findings) else 0


def blockers(findings, capability: str) -> list:
    if capability not in ALL:
        raise ValueError('Unknown project capability: ' + capability)
    return [f for f in findings if capability in f.blocks]


def enforce(capability: str, *, findings=None, deep: bool = False) -> list:
    """Refuse `capability` when a finding blocks it; return the findings otherwise.

    Raised as ce_dev.model.Refused so the entry point reports it as a
    precondition, not a crash, and the message names what to inspect.
    """
    findings = inspect(deep) if findings is None else findings
    blocked = blockers(findings, capability)
    if blocked:
        from ce_dev.model import Refused
        lines = ['Workspace contract blocks ' + capability + ':']
        for f in blocked:
            lines.append('  ' + f.status + ' ' + f.id + ': ' + f.detail)
            if f.repairable_by:
                lines.append('    repair: ' + f.repairable_by)
        lines.append('Inspect with: omctl projects check')
        raise Refused('\n'.join(lines))
    return findings


# ---------- renderers ----------

DOMAIN_TITLES = {LAYOUT: 'HOME / PROJECT LAYOUT', AUTHORITY: 'AUTHORITY',
                 RUNTIME_POLICY: 'ORCA PROJECT POLICY', ADVISORY: 'ADVISORIES'}
GLYPH = c.GLYPHS_BY_LEVEL


def payload(findings) -> dict:
    return {'schema_version': 2, 'summary': summary(findings),
            'findings': [f.as_dict() for f in findings]}


def _said(f) -> str:
    """A finding's detail as a sentence. The root-state advisory carries a JSON map for
    `--json` and the console; read aloud, it is counts, naming only what is not GIT."""
    if f.id != 'registered-root-state':
        return f.detail
    try:
        states = json.loads(f.detail)
    except ValueError:
        return f.detail
    kinds = {}
    for repo, state in sorted(states.items()):
        kinds.setdefault(state, []).append(repo)
    parts = [str(len(repos)) + ' ' + state + ('' if state == 'GIT' else ' (' + ', '.join(repos) + ')')
             for state, repos in sorted(kinds.items(), key=lambda kv: (kv[0] != 'GIT', kv[0]))]
    return str(len(states)) + ' registered roots: ' + '; '.join(parts)


def render(findings, style=None) -> str:
    """The doctor as text; plain unless a styled ce_dev.style.Style is given."""
    from ce_dev.style import PLAIN, decorate
    style = style or PLAIN
    lines = ['OS PROJECT CHECK']
    for d in DOMAINS:
        rows = [f for f in findings if f.domain == d]
        lines += ['', DOMAIN_TITLES[d]]
        if not rows:
            lines.append('  ' + style.mark(PASS, GLYPH[PASS]) + ' no findings')
        for f in rows:
            lines.append('  ' + style.mark(f.status, GLYPH[f.status]) + ' ' + f.id + ': ' + _said(f))
            if f.id == 'sidebar' and f.repairable_by:
                lines.append('    repair: ' + f.repairable_by)
    s = summary(findings)
    lines += ['', 'Summary',
              '  Layout:         ' + s[LAYOUT],
              '  Authority:      ' + s[AUTHORITY],
              '  Runtime policy: ' + s[RUNTIME_POLICY]]
    blocked = sorted({cap for f in findings for cap in f.blocks})
    if blocked:
        lines += ['', 'Blocked operations: ' + ', '.join(blocked)]
    else:
        lines += ['', 'No operation is blocked.']
    return decorate('\n'.join(lines), style)


def rows(findings) -> list:
    """The {level, check, detail} rows the doctor and console render."""
    rows = []
    for f in findings:
        detail = json.loads(f.detail) if f.id == 'registered-root-state' else f.detail
        rows.append({'level': f.status, 'check': f.id, 'detail': detail})
    return rows


# ---------- ADMIN session audit ----------

def baseline(findings) -> dict:
    """Compact structural state for a session record: ids that were wrong at the time."""
    return {'summary': summary(findings),
            'violations': sorted({(f.id, f.subject) for f in findings
                                  if f.status in (FAIL, DRIFT) and f.domain != ADVISORY})}


def new_violations(before: dict, after: dict) -> list:
    known = {tuple(v) for v in before.get('violations', [])}
    return [list(v) for v in after.get('violations', []) if tuple(v) not in known]
