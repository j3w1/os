"""Tests for read-only seat recovery report (`omctl tasks roles report [--json]`, #660/#663).

Exercises the public CLI through real standing-role (`om_roles_thin.lifecycle`),
Lab Analyst (`om_coordinator_launch.write_analyst_launch`), and Pod list/state
readers (`om_admin_fam_pod.Native`, `om_pod_reads`), with mocked native transport.
"""
from __future__ import annotations

import support  # noqa: F401
import contextlib
import datetime as dt
import functools
import hashlib
import io
import json
import os
import pathlib
import sqlite3
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import om_admin_fam_pod as pod_fam  # noqa: E402
import om_admin_store as st  # noqa: E402
import om_coordinator_launch as coord  # noqa: E402
import om_hermes_broker as hb  # noqa: E402
import om_roles_thin as roles  # noqa: E402
import om_seat_report as sr  # noqa: E402
from omctl import cli  # noqa: E402

RT1 = '1f720fbd-de0e-4cb9-af55-7d49155b31c3'
RT2 = '2a831ace-ef1f-4dc0-bf66-8e5a266c42d4'
ANALYST_REPO_ID = 'df0aecfd-6b6f-4bf3-a710-27735ebc935e'
LAB_INST = '94b15835-0a5a-409c-9fc6-14d3ef06933f'
ANALYST_ROOT = '/home/j3w1/.local/share/ce-dev-analysts'


def _envelope(result: dict, *, rt: str | None = RT1, req_id: str = 'req-1') -> bytes:
    payload: dict = {'id': req_id, 'ok': True, 'result': result}
    if rt is not None:
        payload['_meta'] = {'runtimeId': rt}
    return json.dumps(payload).encode()


def _error_envelope(code: str, message: str = 'error', *, rt: str | None = RT1, req_id: str = 'req-1') -> bytes:
    payload: dict = {'id': req_id, 'ok': False, 'error': {'code': code, 'message': message}}
    if rt is not None:
        payload['_meta'] = {'runtimeId': rt}
    return json.dumps(payload).encode()


class CoordinatorRegistry:
    """Orca's real run_coordinator_handles table in a temporary file, read by the real reader, never from this host."""

    def __init__(self, root):
        self.path = pathlib.Path(root) / 'orchestration.db'
        with contextlib.closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE run_coordinator_handles (run_id TEXT NOT NULL, terminal_handle TEXT NOT NULL, '
                       'first_bound_at TEXT, PRIMARY KEY (run_id, terminal_handle))')

    def register(self, run_id, *handles):
        with contextlib.closing(sqlite3.connect(self.path)) as db, db:
            db.executemany('INSERT INTO run_coordinator_handles (run_id, terminal_handle) VALUES (?, ?)',
                           [(run_id, handle) for handle in handles])

    def reader(self):
        return patch.object(roles, 'run_coordinator_handles',
                            functools.partial(roles.run_coordinator_handles, db=self.path))


class OrcaRuns:
    """Orca's terminals and Runs as one changing state, in their native reply shapes.

    run-use moves a Run to the calling pane, detaches any other Run from that pane and registers the pane, as Orca
    does. `before[command]` runs ahead of a reply and may change the state, raise, or return a reply of its own."""

    def __init__(self, registry, runtime=RT1):
        self.registry, self.runtime = registry, runtime
        self.panes, self.runs, self.before, self.calls = {}, {}, {}, []
        self.revision, self.saved, self.conversations = 7, {}, {}

    def pane(self, handle, worktree, **changes):
        self.panes[handle] = dict({
            'handle': handle, 'incarnationId': 'inc-1', 'ptyId': 'pty-1', 'tabId': 'tab1', 'leafId': 'leaf1',
            'connected': True, 'orphaned': False, 'executionHostId': 'local', 'worktreePath': worktree,
            'worktreeId': 'wt-1', 'agentIdentity': 'claude', 'title': 'Seat'}, **changes)
        return self.panes[handle]

    def run(self, run_id, holder=None, generation=4, pane_key=None):
        self.runs[run_id] = {'id': run_id, 'objective': 'Seat', 'legacy': 0, 'coordinator_handle': holder,
                             'consumer_generation': generation, 'coordinator_pane_key': pane_key}
        return self.runs[run_id]

    def saved_profile(self, what):
        """Orca's saved session as its owner child answers: every pane above, and the leaves in `saved` beside them."""
        assert what == 'saved-panes', what
        return {'tabs': {pane['tabId']: [pane['worktreeId'], [pane['leafId'], *self.saved.get(pane['tabId'], ())]]
                         for pane in self.panes.values()},
                'revisions': {pane['worktreeId'].partition('::')[0]: 7 for pane in self.panes.values()},
                'conversations': dict(self.conversations)}

    def reply(self, **result):
        return {'ok': True, '_meta': {'runtimeId': self.runtime}, 'result': result}

    def refuse(self, code):
        return {'ok': False, 'outage': False, 'code': code, '_meta': {'runtimeId': self.runtime}}

    def held_by(self, handle):
        return next((run for run in self.runs.values() if run['coordinator_handle'] == handle), None)

    def use(self, run_id, handle):
        for other in self.runs.values():
            if other['coordinator_handle'] == handle and other['id'] != run_id:
                other.update(coordinator_handle=None, coordinator_pane_key=None)
        pane, run = self.panes[handle], self.runs[run_id]
        run.update(coordinator_handle=handle, consumer_generation=run['consumer_generation'] + 1,
                   coordinator_pane_key=f"{pane['tabId']}:{pane['leafId']}")
        if handle not in roles.run_coordinator_handles(run_id, db=self.registry.path):
            self.registry.register(run_id, handle)
        return run

    def orca(self, *words, write=False, **_):
        command = words[:2]
        self.calls.append(words)
        early = self.before[command](words) if command in self.before else None
        if early is not None:
            return early
        value = lambda flag: words[words.index(flag) + 1]
        if command == ('terminal', 'show'):
            pane = self.panes.get(value('--terminal'))
            return self.reply(terminal=dict(pane)) if pane else self.refuse('terminal_handle_stale')
        if command == ('terminal', 'list'):
            return self.reply(terminals=[dict(pane) for pane in self.panes.values()], totalCount=len(self.panes),
                              truncated=False, hostScope={'hostIds': ['local'], 'omittedHostIds': []},
                              topologyRevisions={pane.get('worktreeId'): self.revision for pane in self.panes.values()})
        if command == ('agent', 'list'):
            return self.reply(agents=[], truncated=False, hostScope={'hostIds': ['local'], 'omittedHostIds': []})
        if command == ('orchestration', 'run-show'):
            run = self.runs.get(value('--id'))
            return self.reply(run=dict(run)) if run else self.refuse('run_not_found')
        if command == ('orchestration', 'run-current'):
            run = self.held_by(value('--from'))
            return self.reply(run=dict(run) if run else None)
        if command == ('orchestration', 'run-use') and write:
            return self.reply(run=dict(self.use(value('--id'), value('--from'))))
        if command == ('orchestration', 'send') and write:
            return self.reply(message={'id': 'msg_1'})
        raise AssertionError(f'Unexpected Orca command: {words}')

    def uses(self):
        return [words for words in self.calls if words[:2] == ('orchestration', 'run-use')]


class MockTransport:
    """Mock `owner_unit` transport driving real `om_admin_fam_pod.Native` (`parse_orca`, `om_pod_reads`)."""

    def __init__(self, *, terminals=(), terminal_rt=RT1, terminal_ok=True, terminal_truncated=False,
                 terminal_omitted=(), worktrees=(), worktree_rt=RT1, worktree_ok=True,
                 worktree_truncated=False, runs=None, worker_pages=None, worker_pages_by_state=None,
                 objectives_payload=None, pod_runner=None, on_call=None):
        self.terminals = list(terminals)
        self.terminal_rt = terminal_rt
        self.terminal_ok = terminal_ok
        self.terminal_truncated = terminal_truncated
        self.terminal_omitted = list(terminal_omitted)
        self.worktrees = list(worktrees)
        self.worktree_rt = worktree_rt
        self.worktree_ok = worktree_ok
        self.worktree_truncated = worktree_truncated
        self.runs = dict(runs or {})
        self.worker_pages = list(worker_pages) if worker_pages is not None else [
            (0, _envelope({
                'workers': [], 'scope': {'source': 'all'},
                'page': {'limit': 100, 'total': 0, 'hasMore': False, 'nextCursor': None},
            }, rt=RT1), b''),
        ]
        self.worker_pages_by_state = {k: list(v) for k, v in (worker_pages_by_state or {}).items()}
        self.objectives_payload = objectives_payload
        self.pod_runner = pod_runner
        self.on_call = on_call
        self.calls: list[tuple[list[str], str, dict]] = []

    def __call__(self, argv, props, env, **kwargs):
        kind = kwargs.get('kind', 'observe')
        self.calls.append((list(argv), kind, dict(env)))
        if self.on_call is not None:
            override = self.on_call(argv, env, kwargs)
            if override is not None:
                return override
        if any(str(w).endswith('/pod') or w == 'pod' for w in argv):
            if self.pod_runner is not None:
                return self.pod_runner(argv, env, kwargs)
            payload = self.objectives_payload
            if payload is None:
                payload = {'schema': 'pod-objectives/v1', 'objectives': []}
            if isinstance(payload, tuple):
                return payload
            return 0, json.dumps(payload).encode(), b''
        if argv[1:3] == ['terminal', 'list']:
            if not self.terminal_ok:
                return 1, _error_envelope('orca_unavailable', 'Orca offline', rt=self.terminal_rt), b''
            return 0, _envelope({
                'terminals': list(self.terminals),
                'totalCount': len(self.terminals),
                'truncated': self.terminal_truncated,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': self.terminal_omitted},
            }, rt=self.terminal_rt), b''
        if argv[1:3] == ['worktree', 'list']:
            if not self.worktree_ok:
                return 1, _error_envelope('orca_unavailable', 'Orca offline', rt=self.worktree_rt), b''
            return 0, _envelope({
                'worktrees': list(self.worktrees),
                'totalCount': len(self.worktrees),
                'truncated': self.worktree_truncated,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            }, rt=self.worktree_rt), b''
        if argv[1:3] == ['orchestration', 'run-show']:
            run_id = argv[argv.index('--id') + 1]
            spec = self.runs.get(run_id)
            if spec is None:
                return 1, _error_envelope('run_not_found', 'not found', rt=self.terminal_rt or RT1), b''
            return spec
        if argv[1:3] == ['orchestration', 'run-current']:
            holder = argv[argv.index('--from') + 1]
            held = next((spec for spec in self.runs.values()
                         if (json.loads(spec[1]).get('result') or {}).get('run', {}).get('coordinator_handle') == holder),
                        None)
            return held or (0, _envelope({'run': None}, rt=self.terminal_rt or RT1), b'')
        if argv[1:3] == ['orchestration', 'worker-list']:
            cursor = argv[argv.index('--cursor') + 1] if '--cursor' in argv else None
            idx = 0 if cursor is None else int(cursor.removeprefix('page-'))
            state = argv[argv.index('--terminal-state') + 1] if '--terminal-state' in argv else 'active'
            pages = self.worker_pages_by_state.get(state, self.worker_pages)
            return pages[idx]
        raise AssertionError(f'Unexpected command: {argv}')


def _term(handle, inc, worktree, *, agent='claude', connected=True, orphaned=False,
          worktree_id=None, worktree_instance_id=None, tab_id=None, leaf_id=None, pane_key=None,
          pty_id=None):
    row = {
        'handle': handle,
        'incarnationId': inc,
        'connected': connected,
        'orphaned': orphaned,
        'executionHostId': 'local',
        'worktreePath': worktree,
        'worktreeId': worktree_id,
        'tabId': tab_id or ('tab-' + handle),
        'leafId': leaf_id or ('leaf-' + handle),
        'agentIdentity': agent,
        'title': 'Seat',
    }
    if pty_id is not None:
        row['ptyId'] = pty_id
    if worktree_instance_id is not None:
        row['worktreeInstanceId'] = worktree_instance_id
    if pane_key is not None:
        row['paneKey'] = pane_key
    return row


def _run_reply(run_id, holder, *, gen=1, legacy=0, rt=RT1, status=None, ended_at=None,
               pane_key=None, omit_holder=False, omit_legacy=False, omit_gen=False):
    row: dict = {'id': run_id}
    if not omit_holder:
        row['coordinator_handle'] = holder
    if not omit_legacy:
        row['legacy'] = legacy
    if not omit_gen:
        row['consumer_generation'] = gen
    if pane_key is not None:
        row['coordinator_pane_key'] = pane_key
    if status is not None:
        row['status'] = status
    if ended_at is not None:
        row['ended_at'] = ended_at
    return 0, _envelope({'run': row}, rt=rt), b''


def _lab_root_wt(*, repo_id=ANALYST_REPO_ID, path=ANALYST_ROOT, inst=LAB_INST):
    return {
        'id': f'{repo_id}::{path}',
        'instanceId': inst,
        'hostId': 'local',
        'repoId': repo_id,
        'path': path,
        'isMainWorktree': True,
        'isArchived': False,
        'parentWorktreeId': None,
        'lineage': None,
    }


def _lab_child_wt(ws_inst, *, repo_id=ANALYST_REPO_ID, path=ANALYST_ROOT, ws_id=None,
                  is_archived=False, is_main=False, host_id='local', parent_id=None,
                  parent_inst=LAB_INST, include_lineage=True):
    actual_id = ws_id if ws_id is not None else f'{repo_id}::{path}::workspace:{ws_inst}'
    actual_parent = parent_id if parent_id is not None else f'{repo_id}::{path}'
    row = {
        'id': actual_id,
        'instanceId': ws_inst,
        'hostId': host_id,
        'repoId': repo_id,
        'path': path,
        'isMainWorktree': is_main,
        'isArchived': is_archived,
        'parentWorktreeId': actual_parent,
    }
    if include_lineage:
        row['lineage'] = {
            'worktreeId': actual_id,
            'worktreeInstanceId': ws_inst,
            'parentWorktreeId': actual_parent,
            'parentWorktreeInstanceId': parent_inst,
        }
    return row


def _git_wt(repo_id: str, path: str, inst: str, *, is_archived: bool = False):
    return {
        'id': f'{repo_id}::{path}',
        'instanceId': inst,
        'hostId': 'local',
        'repoId': repo_id,
        'path': path,
        'isMainWorktree': False,
        'isArchived': is_archived,
    }


def _pod_row(objective: str, repository: str, worktree: str, run: str | None, *, branch: str | None = 'orca/task'):
    return {
        'objective': objective, 'repository': repository, 'worktree': worktree, 'branch': branch,
        'run': run, 'pr': None, 'target': 'main' if branch else 'none',
        'opened': '2026-12-01T00:00:00Z', 'unaccepted': [],
    }


def _start_real_role(store: st.Store, role: str, project: str, *, handle: str, inc: str,
                     run_id: str, agent: str = 'claude', model: str | None = None,
                     effort: str | None = None, session_obs: dict | None = None) -> dict:
    """Create a genuine standing-role record through the public `om_roles_thin.lifecycle('start')` writer."""
    place = roles.placement(role, project)
    pane = {'handle': handle, 'incarnationId': inc, 'worktreePath': place['worktree'],
            'executionHostId': 'local', 'connected': True, 'orphaned': False}
    run = {'id': run_id, 'coordinator_handle': handle, 'consumer_generation': 1, 'legacy': 0}
    bound = False

    def orca_fn(*words, write=False, timeout=30):
        nonlocal bound
        if words[:2] == ('terminal', 'list'):
            result = {'terminals': [], 'totalCount': 0, 'truncated': False,
                      'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
        elif words[:2] in (('terminal', 'create'), ('terminal', 'show')):
            result = {'terminal': pane}
        elif words[:2] == ('orchestration', 'run-create'):
            bound = True
            result = {'run': run}
        elif words[:2] in (('orchestration', 'run-current'), ('orchestration', 'run-show')):
            result = {'run': run if bound else None}
        else:
            result = {}
        return {'ok': True, '_meta': {'runtimeId': RT1}, 'result': result}

    adapter = roles.Native(project, orca_fn=orca_fn)
    with (patch.object(roles, '_sidebar_best_effort'), patch.object(roles, '_lead_parent_best_effort'),
          patch.object(roles, '_role_folder_exists', return_value=True)):
        res = roles.lifecycle('start', role, project, store=store, native=adapter,
                              agent=agent, model=model, effort=effort)
    record = res['record']
    if session_obs is not None:
        obs = dict(session_obs)
        obs.setdefault('id', record['provider_session'])
        obs.setdefault('terminal', handle)
        obs.setdefault('incarnation', inc)
        record = roles.RoleRecords(store).change(role, project, lambda r: r.__setitem__('session_observation', obs))
    return record


def _write_real_analyst(status_root: pathlib.Path, *, ws_inst: str, repo: str, task: str,
                        handle: str, inc: str, run_id: str, obj_id: str, run_gen: int = 1,
                        tab_id: str | None = None, leaf_id: str | None = None,
                        repo_id: str = ANALYST_REPO_ID, projection: dict | None = None) -> tuple[pathlib.Path, dict]:
    """Create a genuine `.analyst` receipt through the public `om_coordinator_launch.write_analyst_launch` writer."""
    ws_id = f'{repo_id}::{ANALYST_ROOT}::workspace:{ws_inst}'
    binding = {
        'handle': handle,
        'incarnationId': inc,
        'worktreeId': ws_id,
        'worktreePath': ANALYST_ROOT,
        'tabId': tab_id or ('tab-' + handle),
        'leafId': leaf_id or ('leaf-' + handle),
    }
    fp = {
        'analysts_project_id': repo_id,
        'workspace_id': ws_id,
        'workspace_instance_id': ws_inst,
        'workspace_selector': 'id:' + ws_id,
        'project': repo,
        'task': task,
        'topic': coord.analyst_folder_display(repo, task),
        'placement': [ws_inst, repo_id, ws_id],
    }
    status_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(status_root, 0o700)
    ws_dir = status_root / coord._workspace_status_key(ws_id)
    ws_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(ws_dir, 0o700)
    fname = hashlib.sha256(handle.encode()).hexdigest()[:32] + '.analyst'
    path = ws_dir / fname
    route = {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'}
    coord.write_analyst_launch(
        path, binding, {'pid': 12345, 'start_ticks': '999'}, route,
        projection if projection is not None else {'schema': 'test'}, None,
        run_binding=(run_id, run_gen), objective_id=obj_id, evidence_dir=f'analysts/{task}',
        folder_placement=fp,
    )
    return path, json.loads(path.read_text(encoding='utf-8'))


def _tree_snapshot(root: pathlib.Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else b'<DIR>')
            for p in sorted(root.rglob('*'))}


def _write_pod_folder_log(state_home: pathlib.Path, repository: str, objective: str, *,
                          worktree: str, run_id: str | None, ws_id: str, ws_inst: str) -> pathlib.Path:
    """Write a literal Pod 0.23.8 initial folder objective JSONL record for om_pod_reads validation."""
    entry = {
        'n': 0,
        'at': '2026-12-01T00:00:00Z',
        'kind': 'objective',
        'id': objective,
        'source': {'kind': 'text', 'text': 'Analyst folder objective'},
        'repository': repository,
        'target': None,
        'worktree': worktree,
        'branch': None,
        'pr': None,
        'workspace_id': ws_id if ws_id.startswith('id:') else 'id:' + ws_id,
        'workspace_instance_id': ws_inst,
        'workspace_kind': 'folder',
        'delivery': 'none',
        'base': None,
        'run': run_id,
        'continues': None,
    }
    obj_dir = state_home / 'objectives' / repository
    obj_dir.mkdir(parents=True, exist_ok=True)
    path = obj_dir / f'{objective}.jsonl'
    path.write_bytes((json.dumps(entry, sort_keys=True) + '\n').encode('utf-8'))
    return path


class SeatReportTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        admin_dir = self.tmp / 'admin'
        admin_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.store = st.Store(admin_dir)
        self.analyst_root = self.tmp / 'analysts-status'
        self._uid_patch = patch('om_core.uidgid', return_value=(os.getuid(), os.getgid()))
        self._uid_patch.start()
        registry = self.tmp / 'registry.json'
        registry.write_text(json.dumps({
            'repos': ['os', 'pod', 'theme', 'demo-app'],
            'writable_profiles': [],
        }), encoding='utf-8')
        self._reg_patch = patch('om_core.CONFIG', registry)
        self._reg_patch.start()
        self._env_patch = patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        os.environ.pop('POD_STATE_HOME', None)
        self.enterContext(patch.object(coord, 'stopped_analyst_twins', return_value=[]))
        self.claude_launches = self.enterContext(patch.object(sr.restart, 'live_claude_launches', return_value={}))
        self.real_role_process = roles.standing_role_process
        self.role_process = self.enterContext(patch.object(sr.roles, 'standing_role_process', return_value=None))
        self.enterContext(patch.object(sr.restart, '_service', return_value={}))     # Orca is not running here.
        self.registry = CoordinatorRegistry(self.tmp)
        self.enterContext(self.registry.reader())

    def tearDown(self):
        self._env_patch.stop()
        self._reg_patch.stop()
        self._uid_patch.stop()
        self._tmp.cleanup()

    def _run_cli(self, argv, *, transport: MockTransport | None = None, euid: int = 0):
        out, err = io.StringIO(), io.StringIO()
        real_native = pod_fam.Native('os', run=transport)
        real_build = sr.build_report

        def patched_build(*, store=None, native=None, analyst_status_root=None):
            return real_build(store=store or self.store, native=native or real_native,
                              analyst_status_root=analyst_status_root or self.analyst_root)

        with patch.object(os, 'geteuid', return_value=euid), \
             patch.object(sr, 'build_report', side_effect=patched_build), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.run(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_fenced_standing_role_reports_back_with_layout_warnings(self):
        run = 'run_fenced'
        handle = 'term_fenced'
        row = _start_real_role(self.store, 'director', 'os', handle=handle, inc='old-inc', run_id=run)
        self.role_process.return_value = {
            'process': {'pid': 920, 'start_ticks': '10'}, 'handle': handle, 'pane_key': 'old-tab:old-leaf',
            'argv': sr.roles.provider_argv(row), 'scope': ['none'],
        }
        transport = MockTransport(
            terminals=[_term(handle, 'new-inc', row['worktree'], tab_id='new-tab', leaf_id='new-leaf')],
            runs={run: _run_reply(run, 'term_other', pane_key='another:leaf')},
        )
        with self.assertLogs('om_roles_thin', level='WARNING'):
            rc, stdout, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        seat = json.loads(stdout)['seats'][0]
        self.assertEqual((rc, seat['status'], seat['launch_settings'], seat['reason']),
                         (0, 'HELD', 'verified', 'run_holder_mismatch'))
        self.assertIn('Orca Run holder missing or different', seat['warnings'])
        self.assertIn('Orca tabId/leafId missing or different', seat['warnings'])
        self.assertIn('Orca incarnation missing or different', seat['warnings'])
        # The same live role is BACK once its pane, its Run holder and its registration agree.
        self.registry.register(run, handle)
        transport = MockTransport(
            terminals=[_term(handle, 'old-inc', row['worktree'], tab_id='old-tab', leaf_id='old-leaf')],
            runs={run: _run_reply(run, handle)},
        )
        rc, stdout, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        seat = json.loads(stdout)['seats'][0]
        self.assertEqual((rc, seat['status'], seat['launch_settings']), (0, 'BACK', 'verified'), seat)

    def director_seat(self, *, argv=None, pane=None, run=None, members=('term_dir1165',), process=None, **transport):
        handle, run_id = 'term_dir1165', 'run_dir1165'
        with tempfile.TemporaryDirectory(dir=self.tmp) as tmp:
            store = st.Store(pathlib.Path(tmp) / 'admin')
            store.root.mkdir(mode=0o700)
            row = _start_real_role(store, 'director', 'os', handle=handle, inc='inc-1', run_id=run_id)
            registry = CoordinatorRegistry(tmp)
            registry.register(run_id, *members)
            self.role_process.return_value = {
                'process': {'pid': 920, 'start_ticks': '10'}, 'handle': handle, 'pane_key': 'tab1:leaf1',
                'argv': (argv or (lambda words: words))(roles.provider_argv(row)), 'scope': ['none'], **(process or {}),
            }
            terminal = dict(_term(handle, 'inc-1', row['worktree'], tab_id='tab1', leaf_id='leaf1'), **(pane or {}))
            mock = MockTransport(terminals=[] if pane is False else [terminal],
                                 runs={run_id: run or _run_reply(run_id, handle)}, **transport)
            with registry.reader():
                result = sr.build_report(store=store, native=pod_fam.Native('os', run=mock),
                                         analyst_status_root=self.analyst_root)
        self.assertTrue(all(kind == 'observe' for _, kind, _ in mock.calls))
        return result['seats'][0]

    def test_director_is_back_only_with_an_agreeing_pane_and_run(self):
        self.assertEqual(self.director_seat()['status'], 'BACK')
        run = lambda holder='term_dir1165', **fields: _run_reply('run_dir1165', holder, **fields)
        current = lambda reply: lambda argv, _env, _kw: reply if argv[1:3] == ['orchestration', 'run-current'] else None
        for seat, status, reason in (
            ({'run': run(None)}, 'HELD', 'run_holder_missing'),
            ({'run': run('term_other')}, 'HELD', 'run_holder_mismatch'),
            ({'run': run(gen=0)}, 'HELD', 'run_generation_older'),
            ({'run': run(pane_key='other:pane')}, 'HELD', 'run_pane_mismatch'),
            ({'run': run(rt=RT2)}, 'UNKNOWN', 'mixed_runtime'),
            ({'on_call': current((0, _envelope({'run': None}), b''))}, 'HELD', 'run_current_mismatch'),
            ({'on_call': current((1, _error_envelope('runtime_unavailable'), b''))}, 'UNKNOWN', 'run_current_unverified'),
            ({'members': ('term_old-director',)}, 'HELD', 'run_handle_unregistered'),
            ({'pane': {'connected': False}}, 'HELD', 'terminal_disconnected'),
            ({'pane': {'worktreePath': '/elsewhere'}}, 'HELD', 'terminal_worktree_mismatch'),
            ({'pane': {'incarnationId': 'inc-2'}}, 'HELD', 'terminal_incarnation_mismatch'),
            ({'pane': {'paneKey': 'other:pane'}}, 'HELD', 'terminal_pane_mismatch'),
            ({'pane': False}, 'HELD', 'terminal_absent'),
            ({'terminal_ok': False}, 'UNKNOWN', 'terminal_unreadable'),
        ):
            with self.subTest(seat=seat):
                found = self.director_seat(**seat)
                self.assertEqual((found['status'], found['reason']), (status, reason), found)
                self.assertTrue(found['next_step'])

    def test_unread_or_unreadable_mail_is_named_for_a_standing_role_too(self):
        def told(reply):
            return self.director_seat(on_call=lambda argv, _env, _kw: reply if argv[1:3] == ['orchestration', 'check'] else None)

        old = [{'id': 'msg_1', 'created_at': '2026-12-01T00:00:00Z'}]
        for reply, expected in (((0, _envelope({'messages': old}), b''), (True, 1, 'unread_mail_stalled', None)),
                                ((0, _envelope({'messages': []}), b''), (None, None, None, None)),
                                ((1, _error_envelope('runtime_unavailable'), b''), (None, None, None, 'unreadable'))):
            with self.subTest(expected=expected):
                seat = told(reply)
                self.assertEqual((seat['status'], seat['run']), ('BACK', 'run_dir1165'))
                self.assertEqual(tuple(seat[key] for key in ('stalled', 'unread_mail_count', 'reason', 'unread_mail')), expected)
                text = sr.format_report({'runtime': RT1, 'counts': {}, 'sources': {}, 'seats': [seat]})
                self.assertEqual(('STALLED(unread_mail=1' in text, 'unread_mail=unreadable' in text),
                                 (bool(expected[0]), bool(expected[3])))

    @staticmethod
    def mail_of(holder):
        """Orca's own answer outside the folder of the tab that holds the Run: only with that tab named (#1304)."""
        def on_call(argv, _env, _kw):
            if argv[1:3] != ['orchestration', 'check']:
                return None
            if '--peek' not in argv or '--terminal' not in argv or argv[argv.index('--terminal') + 1] != holder:
                return (1, _error_envelope('no_active_sender_terminal'), b'')
            return (0, _envelope({'messages': [{'id': 'msg_1', 'created_at': '2026-12-01T00:00:00Z'}]}), b'')
        return on_call

    def test_waiting_mail_is_read_with_the_tab_named_that_holds_the_run(self):
        for status, options in (('BACK', {}), ('DRIFTED', {
                'argv': lambda argv: [word for word in argv if word != '--strict-mcp-config']})):
            with self.subTest(status=status):
                seat = self.director_seat(on_call=self.mail_of('term_dir1165'), **options)
                self.assertEqual((seat['status'], seat['unread_mail_count'], seat['unread_mail']), (status, 1, None))

    def test_waiting_mail_of_a_reopened_drifted_lead_is_read_through_its_new_tab(self):
        """Its row names no tab of its own, only the Run's holder."""
        run, handle = 'run_oldlead', 'term_reopened'
        row = _start_real_role(self.store, 'lead', 'os', handle='term_old', inc='inc-old', run_id=run)
        self.registry.register(run, handle)
        self.claude_launches.return_value = {handle: {
            'argv': ['claude', '--resume', row['provider_session']], 'session': row['provider_session'], 'scope': []}}
        transport = MockTransport(terminals=[_term(handle, 'inc-new', row['worktree'])], runs={run: _run_reply(run, handle)},
                                  on_call=self.mail_of(handle))
        _, stdout, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        seat = json.loads(stdout)['seats'][0]
        self.assertEqual((seat['status'], seat['handle'], seat['run_holder']), ('DRIFTED', None, handle))
        self.assertEqual((seat['unread_mail_count'], seat['unread_mail']), (1, None))

    def test_director_without_its_full_catalog_is_not_back(self):
        """#1178 a2.7: the general launch check still says DRIFTED; a gap only the full catalog names is a known HELD."""
        def without_hooks(argv):
            at = argv.index('--settings') + 1
            settings = json.loads(argv[at])
            settings.pop('hooks')
            return argv[:at] + [json.dumps(settings)] + argv[at + 1:]

        fences, catalog = ('DRIFTED', 'claude_launch_settings_drifted'), ('HELD', 'director_catalog_unverified')
        for change, named, expected in (
            (lambda argv: [word for word in argv if word != '--strict-mcp-config'], 'role MCP fences', fences),
            (lambda argv: [word.replace(roles.EMPTY_CLAUDE_MCP_CONFIG, '{"mcpServers":{"extra":{"command":"extra"}}}')
                           for word in argv], 'role MCP fences', fences),
            (lambda argv: argv[:argv.index('--autocompact')] + argv[argv.index('--autocompact') + 2:],
             '--autocompact', catalog),
            (without_hooks, 'state-card hooks', catalog),
        ):
            with self.subTest(named=named, expected=expected):
                found = self.director_seat(argv=change)
                self.assertEqual((found['status'], found['reason']), expected, found)
                self.assertEqual(found['launch_settings'], 'drifted')
                self.assertIn(named, found['detail'])

    def test_director_whose_process_does_not_name_its_terminal_and_pane_is_held(self):
        """#1178 a2.1: the saved terminal never stands in for a link the live process does not have."""
        for process in ({'handle': None, 'pane_key': None}, {'handle': None}, {'pane_key': None}):
            with self.subTest(process=process):
                found = self.director_seat(process=process)
                self.assertEqual((found['status'], found['reason']), ('HELD', 'terminal_unlinked'), found)

    def test_director_in_another_terminal_than_its_record_is_held_until_it_is_adopted(self):
        """#1178 a2.2: the report and the readback compare the same protected terminal."""
        handle, run_id = 'term_dir-new', 'run_dir1165'
        for runtime in (RT1, RT2):
            with self.subTest(runtime=runtime), tempfile.TemporaryDirectory(dir=self.tmp) as tmp:
                store = st.Store(pathlib.Path(tmp) / 'admin')
                store.root.mkdir(mode=0o700)
                row = _start_real_role(store, 'director', 'os', handle='term_previous', inc='inc-1', run_id=run_id)
                registry = CoordinatorRegistry(tmp)
                registry.register(run_id, 'term_previous', handle)
                self.role_process.return_value = {
                    'process': {'pid': 920, 'start_ticks': '10'}, 'handle': handle, 'pane_key': 'tab1:leaf1',
                    'argv': roles.provider_argv(row), 'scope': ['none']}
                pane = _term(handle, 'inc-2', row['worktree'], tab_id='tab1', leaf_id='leaf1')
                transport = MockTransport(
                    terminal_rt=runtime, worktree_rt=runtime, terminals=[pane],
                    runs={run_id: _run_reply(run_id, handle, rt=runtime)},
                    on_call=lambda argv, _env, _kw: (0, _envelope({'terminal': pane}, rt=runtime), b'')
                    if argv[1:3] == ['terminal', 'show'] else None)
                native = pod_fam.Native('os', run=transport)
                with registry.reader():
                    found = sr.build_report(store=store, native=native, analyst_status_root=self.analyst_root)['seats'][0]
                    proof = roles.standing_role_readback(native, row)
                self.assertEqual((found['status'], found['reason']), ('HELD', 'terminal_record_mismatch'), found)
                self.assertEqual(proof['unproved']['code'], found['reason'])

    def test_startability_uses_one_inventory_for_parked_retired_and_idle_leads(self):
        for project, state in (('pod', 'parked'), ('theme', 'retired'), ('demo-app', 'running')):
            _start_real_role(self.store, 'lead', project, handle='term_' + project, inc='inc-' + project,
                             run_id='run_' + project)
            roles.RoleRecords(self.store).change('lead', project, lambda row: row.update(state=state))
        worktree = roles.placement('lead', 'demo-app')['worktree']
        transport = MockTransport(terminals=[_term('term_shell', 'inc-shell', worktree, agent=None)],
                                  runs={'run_demo-app': _run_reply('run_demo-app', None)})
        sessions = [dict(handle='term_shell', agent=None, worktree=worktree, sleeping=False,
                         incarnation='inc-shell', conversation=None)]
        with patch.object(sr.maint, 'drain_census', return_value={
                'down': False, 'runtime': RT1, 'count': 1, 'rows': sessions, 'names': ['shell'],
                'digest': 'sha256:' + 'a' * 64}) as census:
            def check():
                return sr.check_seats_startable(store=self.store, native=pod_fam.Native('os', run=transport),
                                                analyst_status_root=self.analyst_root)

            result = check()
            self.assertTrue(result['ok'], result)
            self.assertEqual({s['seat'] for s in result['inactive']}, {'lead:pod', 'lead:theme', 'lead:demo-app'})
            census.assert_called_once_with(store=self.store)
            transport.terminal_truncated = True
            self.assertFalse(check()['ok'])
            transport.terminal_truncated = False
            self.role_process.side_effect = roles.RoleProblem('held', 'rebind_launch_unverified', 'unreadable')
            self.assertFalse(check()['ok'])

    def test_364_parked_lead_seat_report_shows_run_exists_gone_or_unknown_with_one_read(self):
        _start_real_role(self.store, 'lead', 'pod', handle='term_pod', inc='inc-pod', run_id='run_pod')
        roles.RoleRecords(self.store).change('lead', 'pod', lambda row: row.update(state='parked'))

        def report_with(run_reply):
            transport = MockTransport(terminals=[], runs={'run_pod': run_reply})
            rep = sr.build_report(store=self.store, native=pod_fam.Native('os', run=transport),
                                  analyst_status_root=self.analyst_root)
            run_reads = [argv for argv, _, _ in transport.calls if 'run-show' in argv and 'run_pod' in argv]
            self.assertEqual(len(run_reads), 1, run_reads)
            seat = next(s for s in rep['seats'] if s['seat'] == 'lead:pod')
            rendered_lines = [line for line in sr.format_report(rep).splitlines() if 'pod lead' in line]
            self.assertEqual(len(rendered_lines), 1, rendered_lines)
            return seat, rendered_lines[0]

        # Run still exists
        live_seat, live_line = report_with(_run_reply('run_pod', None))
        self.assertEqual((live_seat['status'], live_seat['reason'], live_seat['run_state']),
                         ('HELD', 'role_parked', 'live'), live_seat)
        self.assertIn('Retained Run exists.', live_line)

        # Run positively gone (run_not_found with verified runtime)
        gone_seat, gone_line = report_with((1, _error_envelope('run_not_found', rt=RT1), b''))
        self.assertEqual((gone_seat['status'], gone_seat['reason'], gone_seat['run_state']),
                         ('HELD', 'role_parked', 'ended'), gone_seat)
        self.assertIn('gone', gone_seat.get('detail') or '')
        self.assertIsNone(gone_seat['command'])
        self.assertIsNone(gone_seat['next_step'])
        self.assertIn('Retained Run is gone (run_not_found).', gone_line)
        self.assertNotIn('reestablish', gone_line)

        # Run ended (retired)
        ended_reply = (0, _envelope({'run': {'id': 'run_pod', 'coordinator_handle': None, 'consumer_generation': 1,
                                             'legacy': 0, 'status': 'retired'}}, rt=RT1), b'')
        ended_seat, ended_line = report_with(ended_reply)
        self.assertEqual((ended_seat['status'], ended_seat['reason'], ended_seat['run_state']),
                         ('HELD', 'role_parked', 'ended'), ended_seat)
        self.assertIn('Retained Run ended', ended_line)

        # Failed read -> unknown, never gone, never names reestablish
        err_seat, err_line = report_with((1, _error_envelope('orca_unavailable'), b''))
        self.assertEqual((err_seat['status'], err_seat['reason'], err_seat['run_state']),
                         ('UNKNOWN', 'orca_unavailable', 'unreadable'), err_seat)
        self.assertIn('unknown', err_seat.get('detail') or '')
        self.assertNotIn('gone', err_seat.get('detail') or '')
        self.assertNotIn('reestablish', err_seat.get('next_step') or '')
        self.assertIn('unknown', err_line)
        self.assertIn('parked', err_line.lower())
        self.assertNotIn('gone', err_line)
        self.assertNotIn('reestablish', err_line)

        unproved, line = report_with((1, _error_envelope('run_not_found', rt=None), b''))
        self.assertEqual((unproved['status'], unproved['reason'], unproved['run_state']),
                         ('UNKNOWN', 'run_runtime_missing', 'unreadable'))
        self.assertNotIn('reestablish', line)
        self.assertNotIn('gone', line)

    def test_364_parked_run_report_across_boot_and_workspace_states(self):
        row = _start_real_role(self.store, 'lead', 'pod', handle='term_old', inc='inc-old', run_id='run_pod')
        wt = row['worktree']
        one = _term('term_one', 'inc-one', wt)
        layouts = {'empty': [], 'shell': [_term('term_shell', 'inc-shell', wt, agent=None)],
                   'agent': [one], 'two': [one, _term('term_two', 'inc-two', wt)],
                   'mixed': [one, _term('term_sleep', 'inc-sleep', wt, connected=False, pty_id='pty-sleep')],
                   'disconnected': [dict(one, connected=False, ptyId='pty-one')],
                   'old handle': [_term('term_old', 'inc-old', '/other', connected=False, pty_id='pty-old')]}
        cases = (
            ('free', _run_reply('run_pod', None), 'Retained Run exists.', None),
            ('foreign', _run_reply('run_pod', 'term_elsewhere'), 'term_elsewhere', None),
            ('retired', _run_reply('run_pod', None, status='retired'), 'Retained Run ended', None),
            ('gone', (1, _error_envelope('run_not_found'), b''), 'Retained Run is gone', None),
            ('outage', (1, _error_envelope('orca_unavailable'), b''), 'Run state is unknown', 'orca_unavailable'),
            ('mixed', _run_reply('run_pod', None, rt=RT2), 'Run state is unknown', 'mixed_runtime'),
        )
        for boot in (st.boot_id(), RT2):
            roles.RoleRecords(self.store).change('lead', 'pod', lambda r: r.update(state='parked', boot_id=boot))
            for name, reply, detail, problem in cases:
                for layout, tabs in layouts.items():
                    with self.subTest(boot=boot, run=name, layout=layout):
                        tr = MockTransport(terminals=tabs, runs={'run_pod': reply})
                        rc, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=tr)
                        report = json.loads(out)
                        seat = next(s for s in report['seats'] if s['seat'] == 'lead:pod')
                        reads = [a for a, _, _ in tr.calls if 'run-show' in a and 'run_pod' in a]
                        self.assertEqual(len(reads), 1)
                        line, = [s for s in sr.format_report(report).splitlines() if 'pod lead' in s]
                        self.assertIn('parked', line.lower())
                        self.assertIn(detail, line)
                        self.assertNotIn('bring-back', line)
                        self.assertNotIn('reestablish', line)
                        self.assertIsNone(seat['command'])
                        if tabs:
                            self.assertIn('inspect', seat['next_step'].lower())
                            self.assertIsNone(seat.get('command'))
                        if problem:
                            self.assertEqual((rc, report['ok'], report['complete']), (1, False, False))
                            self.assertEqual((seat['status'], seat['reason']), ('UNKNOWN', problem))
                            card = self._card_check(tr)
                            self.assertFalse(card['ok'])
                            self.assertIn(('lead:pod', problem), [(s['seat'], s['reason']) for s in card['unstartable']])
                        else:
                            self.assertEqual(seat['status'], 'DUPLICATE' if layout == 'two' else 'HELD')

    def test_364_parked_unfenced_process_keeps_conflict_and_run_observation(self):
        from test_roles_thin import DirectorSeatRecovery764Tests

        row = _start_real_role(self.store, 'lead', 'pod', handle='term_old', inc='inc-old', run_id='run_pod')
        roles.RoleRecords(self.store).change('lead', 'pod', lambda r: r.update(state='parked'))
        fixture = DirectorSeatRecovery764Tests()
        fixture.proc = self.tmp / 'proc'
        fixture.proc.mkdir()
        exe = self.tmp / 'claude'
        exe.touch()
        fixture.add_proc(201, 100, exe=exe, cwd=row['worktree'], environ=[],
                         cmdline=[str(exe), '--resume', row['provider_session']])
        self.role_process.side_effect = functools.partial(self.real_role_process, proc=fixture.proc)
        tab = _term('term_other', 'inc-other', row['worktree'])
        for reply, state in ((_run_reply('run_pod', None), 'live'),
                             ((1, _error_envelope('run_not_found'), b''), 'ended'),
                             ((1, _error_envelope('orca_unavailable'), b''), 'unreadable')):
            with self.subTest(state=state), patch.object(roles, 'agent_executable', return_value=str(exe)):
                tr = MockTransport(terminals=[tab], runs={'run_pod': reply})
                rc, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=tr)
                report = json.loads(out)
                seat = report['seats'][0]
                self.assertEqual((rc, seat['status'], seat['reason']), (1, 'UNKNOWN', 'rebind_launch_unverified'))
                self.assertIn('unfenced', seat['next_step'])
                self.assertEqual((seat['record_state'], seat['run_state']), ('parked', state))
                self.assertIsNone(seat['command'])
                line, = [s for s in sr.format_report(report).splitlines() if 'pod lead' in s]
                self.assertIn('parked', line.lower())
                self.assertIn('Retained Run', line)
                self.assertNotIn('reestablish', line)

                card = self._card_check(tr)
                self.assertFalse(card['ok'])
                for rendered in (line, out, card['unstartable'][0]['detail']):
                    self.assertNotIn('adopt-this-tab', rendered)
                    self.assertNotIn('sudo omctl', rendered)
                for rendered in (line, card['unstartable'][0]['detail']):
                    self.assertEqual(rendered.count('unfenced'), 1)
                    self.assertIn('Inspect', rendered)

    def test_364_parked_lost_create_reply_requires_run_proof_before_inactivity(self):
        from test_roles_thin import RunWriterNative

        _start_real_role(self.store, 'lead', 'pod', handle='term_old', inc='inc-old', run_id='run_pod')
        records = roles.RoleRecords(self.store)
        row = records.change('lead', 'pod', lambda r: r.update(state='parked', boot_id=RT2))
        native = RunWriterNative(row)
        native.run.update(coordinator_handle=None, consumer_generation=row['run_generation'])
        native.overrides[('terminal', 'show')] = lambda words: {
            'ok': False, 'code': 'terminal_handle_stale', 'outage': False, '_meta': {'runtimeId': native.runtime}}
        native.overrides[('terminal', 'create')] = lambda words: {}
        lost = roles.lifecycle('bring-back', 'lead', 'pod', store=self.store, native=native)
        self.assertEqual(lost['code'], 'role_create_unverified', lost)
        saved = records.get('lead', 'pod')
        self.assertEqual((saved['state'], saved['pending']['action']), ('parked', 'bring-back'))
        for reply, state in (((1, _error_envelope('orca_unavailable'), b''), 'unreadable'),
                             (_run_reply('run_pod', None, rt=RT2), 'mixed_runtime')):
            with self.subTest(state=state):
                tr = MockTransport(runs={'run_pod': reply})
                rc, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=tr)
                report = json.loads(out)
                seat = report['seats'][0]
                self.assertEqual((rc, report['complete'], seat['status']), (1, False, 'UNKNOWN'))
                self.assertEqual((seat['record_state'], seat['run_state']), ('parked', state))
                self.assertIn('Inspect pending operation', seat['next_step'])
                self.assertIsNone(seat['command'])
                card = self._card_check(tr)
                self.assertFalse(card['ok'])
                self.assertEqual([s['seat'] for s in card['unstartable']], ['lead:pod'])
                self.assertEqual(card['inactive'], [])

        self._offline_parked_check('Inspect pending operation')

    def _offline_parked_check(self, hint):
        transport = MockTransport(terminal_ok=False, worktree_ok=False)
        rc, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        report = json.loads(out)
        seat, = report['seats']
        self.assertEqual((rc, seat['status'], seat['run_state']), (1, 'UNKNOWN', 'unreadable'))
        self.assertIn(hint, sr.format_report(report))
        self.assertIsNone(seat['command'])
        card = self._card_check(transport)
        self.assertFalse(card['ok'])
        self.assertEqual(card['inactive'], [])
        self.assertIn(hint, card['unstartable'][0]['detail'])

    def test_parked_retire_hint_survives_outage_and_registry_error(self):
        _start_real_role(self.store, 'lead', 'pod', handle='term_old', inc='inc-old', run_id='run_pod')
        def retiring(row):
            row['state'] = 'parked'
            row['retire_close'] = {'binding': roles.runtime_binding(row), 'attempt': 'b' * 32}
        roles.RoleRecords(self.store).change('lead', 'pod', retiring)
        self._offline_parked_check('Inspect the uncertain retirement')
        with patch.object(sr.c, 'config', side_effect=OSError('registry unavailable')):
            self._offline_parked_check('Inspect the uncertain retirement')

    def test_parked_provider_layout_warning_never_suggests_binding_an_unproved_run(self):
        row = _start_real_role(self.store, 'lead', 'pod', handle='term_old', inc='inc-old', run_id='run_pod')
        roles.RoleRecords(self.store).change('lead', 'pod', lambda r: r.update(state='parked'))
        self.role_process.return_value = dict(handle='term_old', pane_key='tab:leaf',
                                              process={'pid': 920, 'start_ticks': '10'},
                                              argv=roles.provider_argv(row), scope=['none'])
        for code in ('run_not_found', 'orca_unavailable'):
            tr = MockTransport(terminals=[_term('term_old', 'inc-old', row['worktree'])],
                               runs={'run_pod': (1, _error_envelope(code), b'')})
            _, out, _ = self._run_cli(['tasks', 'roles', 'report'], transport=tr)
            self.assertIn('parked', out)
            self.assertNotIn('run-use', out)

    def _card_check(self, transport, *, snapshot=None):
        tabs = transport.terminals if snapshot is None else snapshot
        rows = [dict(handle=t['handle'], incarnation=t['incarnationId'], sleeping=False, conversation=None,
                     worktree=t['worktreePath'], agent=t['agentIdentity']) for t in tabs]
        census = dict(runtime=RT1, down=False, rows=rows, count=len(rows), names=[t['title'] for t in tabs],
                      digest='sha256:' + 'b' * 64, endpoints={t['handle']: sr.maint.card_endpoint(t) for t in tabs})
        return sr.check_seats_startable(store=self.store, native=pod_fam.Native('os', run=transport),
                                        analyst_status_root=self.analyst_root, census=lambda: census)

    def test_card_missing_lead_run_with_only_a_shell(self):
        row = _start_real_role(self.store, 'lead', 'demo-app', handle='term_old', inc='inc-old', run_id='run_missing')
        shell = _term('term_shell', 'inc-shell', row['worktree'], agent=None)
        tr = MockTransport(terminals=[shell])
        result = self._card_check(tr)
        self.assertTrue(result['ok'], result)
        self.assertEqual([s['seat'] for s in result['inactive']], ['lead:demo-app'])
        self.assertFalse(self._card_check(tr, snapshot=[dict(shell, agentIdentity='codex')])['ok'])
        tr.runs['run_missing'] = (1, _error_envelope('orca_unavailable'), b'')
        self.assertFalse(self._card_check(tr)['ok'])

    def test_card_excludes_only_the_same_verified_worker_for_an_idle_coordinator(self):
        wt = '/home/j3w1/worktrees/os/coord-inc'
        wid = f'repo-dev::{wt}'
        tab = _term('term_only-1', 'inc-1', wt, agent='gemini', worktree_id=wid, pty_id='pty-1')
        worker = {'runId': 'run_cinc000001', 'terminalState': 'active', 'dispatchStatus': 'running',
                  'agentTerminalHandle': tab['handle'], 'resource': {
                      'terminalHandle': tab['handle'], 'worktreeId': wid, 'endpointId': RT1,
                      'endpointIncarnation': 'pty-1:inc-1'}}

        def check(**changes):
            page = _envelope({'workers': [worker], 'scope': {'source': 'all'},
                              'page': {'limit': 100, 'total': 1, 'hasMore': False, 'nextCursor': None}})
            tr = MockTransport(terminals=[tab], worker_pages=[(0, page, b'')],
                               worktrees=[_git_wt('repo-dev', wt, '11111111-1111-4111-8111-111111111111')],
                               runs={'run_cinc000001': _run_reply('run_cinc000001', None)},
                               objectives_payload={'schema': 'pod-objectives/v1', 'objectives': [
                                   _pod_row('issue-inc', 'j3w1/os', wt, 'run_cinc000001')]})
            return self._card_check(tr, snapshot=[dict(tab, **changes)])

        result = check()
        self.assertTrue(result['ok'], result)
        self.assertEqual([s['seat'] for s in result['inactive']], ['coordinator:j3w1/os:issue-inc'])
        for change in (dict(incarnationId='new'), dict(ptyId='other'), dict(worktreeId=None), dict(handle='term_new')):
            with self.subTest(change=change):
                self.assertFalse(check(**change)['ok'])
        worker['resource']['endpointIncarnation'] = 'old:inc-1'
        self.assertFalse(check()['ok'])

    def _card_lab_pair(self):
        first, second = '12121212-1111-4111-8111-111111111111', '12121212-1111-4111-8111-222222222222'
        live = self._write_analyst_with_verified_claude_launch(
            ws_inst=first, repo='os', task='seat-plan', handle='term_live',
            inc='inc-live', run_id='run_analyst001', obj_id='analyst-seat-1')
        _, idle = _write_real_analyst(self.analyst_root, ws_inst=second, repo='os', task='other-plan',
                                      handle='term_idle', inc='inc-idle', run_id='run_analyst002', obj_id='analyst-seat-2')
        tab = _term('term_live', 'inc-live', ANALYST_ROOT, worktree_id=live['workspace_id'], worktree_instance_id=first)
        tr = MockTransport(terminals=[tab], worktrees=[_lab_root_wt(), _lab_child_wt(first), _lab_child_wt(second)],
                           runs={'run_analyst001': _run_reply('run_analyst001', 'term_live'),
                                 'run_analyst002': _run_reply('run_analyst002', None)})
        shell = _term('term_shell', 'inc-shell', ANALYST_ROOT, agent=None, worktree_id=idle['workspace_id'],
                      worktree_instance_id=second)
        return tr, tab, shell, second

    def test_card_distinguishes_idle_analyst_from_another_live_lab_workspace(self):
        tr, tab, shell, second = self._card_lab_pair()
        for tabs in ([tab], [tab, shell]):
            tr.terminals = tabs
            result = self._card_check(tr)
            self.assertTrue(result['ok'], result)
            self.assertEqual([s['seat'] for s in result['inactive']], [f'analyst:{second}'])
        for change in (dict(worktreeId=None), dict(worktreeInstanceId=second), dict(incarnationId='other')):
            with self.subTest(change=change):
                self.assertFalse(self._card_check(tr, snapshot=[dict(tab, **change), shell])['ok'])

    def test_card_keeps_idle_analyst_notice_with_a_helper_in_another_workspace(self):
        tr, tab, shell, second = self._card_lab_pair()
        scout = _term('term_scout', 'inc-scout', ANALYST_ROOT, worktree_id=tab['worktreeId'],
                      worktree_instance_id=tab['worktreeInstanceId'], pty_id='pty-scout')
        for peer in ([], [shell]):
            with self.subTest(shell=bool(peer)):
                tr.terminals = [tab, scout, *peer]
                result = self._card_check(tr)
                self.assertTrue(result['ok'], result)
                self.assertEqual([s['seat'] for s in result['inactive']], [f'analyst:{second}'])
                for change in (dict(incarnationId='new'), dict(worktreeInstanceId=second), dict(worktreeId=None)):
                    self.assertFalse(self._card_check(tr, snapshot=[tab, dict(scout, **change), *peer])['ok'])

    def test_card_refuses_an_agent_appearing_in_an_empty_analyst_workspace(self):
        tr, tab, shell, second = self._card_lab_pair()
        fresh = _term('term_new', 'inc-new', ANALYST_ROOT, worktree_id=shell['worktreeId'],
                      worktree_instance_id=second)
        self.assertTrue(self._card_check(tr)['ok'])
        for handle in ('term_new', 'term_idle'):
            with self.subTest(handle=handle):
                result = self._card_check(tr, snapshot=[tab, dict(fresh, handle=handle)])
                self.assertFalse(result['ok'], result)
                self.assertEqual([s['seat'] for s in result['unstartable']], [f'analyst:{second}'])

    def test_roles_report_skips_exited_processless_restored_rows(self):
        run = 'run_lead1146'
        old_handle = 'term_old-lead-1146'
        row = _start_real_role(
            self.store, 'lead', 'pod', handle=old_handle, inc='old-inc', run_id=run,
            session_obs={'source': 'statusline', 'terminal': old_handle, 'incarnation': 'old-inc'},
        )
        dead_empty = {
            'handle': 'term_dead-empty-1146', 'incarnationId': None, 'ptyId': None,
            'connected': False, 'writable': False, 'orphaned': False, 'executionHostId': 'local',
            'worktreePath': '', 'worktreeId': 'r::/old', 'tabId': 't-dead', 'leafId': 'l-dead',
            'verdict': 'exited',
        }
        dead_old_holder = dict(dead_empty, handle=old_handle, worktreePath=row['worktree'],
                               tabId='t-old', leafId='l-old')
        transport = MockTransport(
            terminals=[dead_empty, dead_old_holder],
            runs={run: _run_reply(run, old_handle)},
        )
        rc, stdout, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        payload = json.loads(stdout)
        self.assertEqual(rc, 0, payload)
        self.assertTrue(payload['sources']['terminals']['ok'])
        seat = payload['seats'][0]
        self.assertEqual(seat['status'], 'OWED')

    def test_dead_codex_standing_role_is_held_when_orca_still_shows_the_pane(self):
        handle, inc, run = 'term_codex', 'inc-codex', 'run_codex'
        row = _start_real_role(self.store, 'director', 'os', handle=handle, inc=inc, run_id=run,
                               agent='codex', model='gpt-6.2-sol', effort='high')
        transport = MockTransport(terminals=[_term(handle, inc, row['worktree'], agent='codex')],
                                  runs={run: _run_reply(run, handle)})
        rc, stdout, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        seat = json.loads(stdout)['seats'][0]
        self.assertEqual((rc, seat['status'], seat['reason']), (1, 'HELD', 'rebind_process_unverified'))
        self.role_process.assert_called_once()

    def test_retirement_in_doubt_cannot_report_a_connected_codex_pane_as_back(self):
        handle, inc, run = 'term_retiring', 'inc-retiring', 'run_retiring'
        row = _start_real_role(self.store, 'director', 'os', handle=handle, inc=inc, run_id=run,
                               agent='codex', model='gpt-6.2-sol', effort='high')
        pane = _term(handle, inc, row['worktree'], agent='codex')
        native = roles.Native('os', orca_fn=lambda *words, **_: (
            {'ok': False, 'code': 'terminal_stop_live', 'outage': False} if words[:2] == ('terminal', 'close')
            else {'ok': True, '_meta': {'runtimeId': RT1}, 'result': {'terminal': pane}}))
        held = roles.lifecycle('retire', 'director', store=self.store, native=native)
        self.assertFalse(held['ok'], held)
        self.assertTrue(held['record']['retire_close'])
        transport = MockTransport(terminals=[pane], runs={run: _run_reply(run, handle)})
        _, stdout, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        seat = json.loads(stdout)['seats'][0]
        self.assertEqual((seat['status'], seat['reason']), ('HELD', 'retirement_unverified'))

    def test_plain_claude_resume_reports_drift_with_no_host_action(self):
        handle, inc, run_id = 'term_lead', 'inc-lead', 'run_lead'
        row = _start_real_role(self.store, 'lead', 'os', handle=handle, inc=inc, run_id=run_id)
        transport = MockTransport(terminals=[_term(handle, inc, row['worktree'])],
                                  runs={run_id: _run_reply(run_id, handle)})
        self.claude_launches.return_value = {
            handle: {'argv': ['claude', '--resume', row['provider_session']],
                     'session': row['provider_session'], 'scope': []},
        }
        before = _tree_snapshot(self.store.root)
        rc, stdout, stderr = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        self.assertEqual((rc, stderr), (0, ''))
        report = json.loads(stdout)
        seat = report['seats'][0]
        self.assertEqual((report['counts']['DRIFTED'], seat['status'], seat['reason']),
                         (1, 'DRIFTED', 'claude_launch_settings_drifted'))
        self.assertIn('missing --settings', seat['detail'])
        self.assertNotIn('advisor', seat['detail'])
        self.assertIn('role MCP fences differ', seat['detail'])
        self.assertIsNone(seat['command'])
        self.assertEqual(_tree_snapshot(self.store.root), before)
        self.assertTrue(all(kind == 'observe' for _, kind, _ in transport.calls))

    def test_guarded_lead_resume_retains_fresh_launch_settings_and_mcp_fences(self):
        row = _start_real_role(self.store, 'lead', 'os',
                               handle='term_lead', inc='inc-lead', run_id='run_lead')
        row['requested_provider_session'] = row['provider_session']
        fresh = dict(row, session_reuse={'mode': 'started'})
        resumed = dict(row, session_reuse={'mode': 'resumed', 'session': row['provider_session']})
        with patch.object(roles, 'agent_executable', return_value='/fake/claude'):
            fresh_argv = roles.provider_argv(fresh)
            resumed_argv = roles.provider_argv(resumed)
        self.assertEqual(resumed_argv, ['--resume' if word == '--session-id' else word for word in fresh_argv])
        route = roles.admitted_route(row)
        seat = {'kind': 'lead', 'project': 'os', 'status': 'BACK', 'route': route, 'handle': 'term_lead'}
        launch = {'argv': resumed_argv, 'session': row['provider_session'], 'scope': ['none']}
        result = sr._check_claude_launch(seat, row, lambda: {'term_lead': launch})
        self.assertEqual((result['status'], 'advisor' in result), ('BACK', False))
        index = resumed_argv.index('--settings') + 1
        settings = json.loads(resumed_argv[index])
        settings['statusLine']['refreshInterval'] = 1
        resumed_argv[index] = json.dumps(settings)
        self.assertEqual(sr._check_claude_launch(seat, row, lambda: {'term_lead': launch})['status'], 'BACK')
        disabled = dict(resumed, advisor_enabled=False)
        with patch.object(roles, 'agent_executable', return_value='/fake/claude'):
            launch['argv'] = roles.provider_argv(disabled)
        result = sr._check_claude_launch(seat, disabled, lambda: {'term_lead': launch})
        self.assertEqual((result['status'], 'advisor' in result), ('BACK', False))

    def test_a_lead_still_running_with_an_advisor_is_not_drifted(self):
        """#1289: only advisorModel is ignored in a live launch; any other difference still counts."""
        row = _start_real_role(self.store, 'lead', 'os',
                               handle='term_lead', inc='inc-lead', run_id='run_lead')
        with patch.object(roles, 'agent_executable', return_value='/fake/claude'):
            argv = roles.provider_argv(row)
        seat = {'kind': 'lead', 'project': 'os', 'status': 'BACK',
                'route': roles.admitted_route(row), 'handle': 'term_lead'}
        index = argv.index('--settings') + 1
        settings = json.loads(argv[index])
        for change, same in (({'advisorModel': 'claude-fable-5-2'}, True), ({'advisorModel': None}, True),
                             ({'unexpectedSetting': 1}, False), ({'promptSuggestionEnabled': True}, False),
                             ({'advisorModel': 'claude-fable-5-2', 'unexpectedSetting': 1}, False)):
            with self.subTest(change=change):
                live = [*argv]
                live[index] = json.dumps({**settings, **change})
                launch = {'argv': live, 'session': row['provider_session'], 'scope': ['none'],
                          'terminal': {'incarnationId': row['incarnation'], 'worktreePath': row['worktree']}}
                with patch.object(roles, '_reopened_provider'):
                    self.assertEqual(roles._standing_launch_drifted(row, {}, live, proc='/proc'), not same)
                if same:
                    out = sr._check_claude_launch(seat, row, lambda: {'term_lead': launch})
                    self.assertEqual((out['status'], out['launch_settings'], 'advisor' in out),
                                     ('BACK', 'verified', False))

    def test_analyst_launch_needs_its_inline_mcp_deny_list(self):
        project, topic = 'os', 'os / example'
        session = '7af88011-773e-4156-81aa-90d86e072799'
        route = {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'}
        projection = {'status_task': 'example', 'status_nonce': session.replace('-', '')}
        record = {'provider_session': session, 'projection': projection, 'topic': topic}
        seat = {'kind': 'analyst', 'project': project, 'status': 'BACK', 'route': route, 'handle': 'term_analyst'}
        settings = roles.statusline_settings(dict(projection, project=project), topic=topic)
        settings['permissions'] = {'deny': ['mcp__om-browser']}
        launch = {'argv': ['claude', '--settings', json.dumps(settings), '--session-id', session],
                  'session': session, 'scope': ['none']}
        launches = {'term_analyst': launch}
        healthy = sr._check_claude_launch(seat, record, lambda: launches)
        self.assertEqual((healthy['status'], 'advisor' in healthy), ('BACK', False))
        settings['permissions']['deny'].pop()
        launch['argv'][2] = json.dumps(settings)
        drifted = sr._check_claude_launch(seat, record, lambda: launches)
        self.assertEqual((drifted['status'], drifted['detail']), ('DRIFTED', 'role MCP fences differ'))

    def test_launch_evidence_keeps_complete_back_and_distinguishes_unknown_settings(self):
        handle, inc, run_id = 'term_lead', 'inc-lead', 'run_lead'
        record = _start_real_role(self.store, 'lead', 'os', handle=handle, inc=inc, run_id=run_id)
        transport = MockTransport(terminals=[_term(handle, inc, record['worktree'])],
                                  runs={run_id: _run_reply(run_id, handle)})
        self.registry.register(run_id, handle)
        with patch.object(roles, 'agent_executable', return_value='/fake/claude'):
            argv = roles.provider_argv(record)
        session = record['provider_session']
        launch = {'argv': argv, 'session': session, 'scope': ['none']}
        self.claude_launches.return_value = {handle: launch}

        def report():
            rc, stdout, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
            result = json.loads(stdout)
            return rc, result['complete'], result['seats'][0], result['sources']['claude_launch_settings']

        self.role_process.return_value = {**launch, 'process': {'pid': 920, 'start_ticks': '10'}, 'handle': handle,
                                          'pane_key': f'tab-{handle}:leaf-{handle}'}
        rc, complete, seat, source = report()
        self.assertEqual((rc, complete, seat['status'], seat['handle']), (0, True, 'BACK', handle))
        self.assertTrue(source['ok'])
        self.role_process.return_value = None
        for unproved in (None, '7af88011-773e-4156-81aa-90d86e072799'):
            launch['session'] = unproved
            rc, complete, seat, source = report()
            self.assertEqual((rc, complete, seat['status'], source['ok']), (1, False, 'UNKNOWN', False))
        launch['session'] = session
        launch['argv'][argv.index('--settings') + 1] = '/fixture/settings.json'
        rc, complete, seat, source = report()
        self.assertEqual((rc, complete, seat['status'], seat['reason']), (1, False, 'UNKNOWN', 'claude_settings_unverified'))
        launch['scope'] = []
        rc, complete, seat, source = report()
        self.assertEqual((rc, complete, seat['status'], seat['detail']), (1, False, 'DRIFTED', 'role MCP fences differ'))

    def test_unproven_launch_settings_say_back_not_proven_while_missing_and_doubled_stay_not_back(self):
        import om_admin

        live_handle, live_run = 'term_lead-live', 'run_lead-live'
        live_rec = _start_real_role(self.store, 'lead', 'os', handle=live_handle, inc='inc-live', run_id=live_run)
        dir_handle, dir_run = 'term_dir-live', 'run_dir-live'
        dir_rec = _start_real_role(self.store, 'director', 'os', handle=dir_handle, inc='inc-dir', run_id=dir_run)
        unproved_handle, unproved_run = 'term_lead-unproved', 'run_lead-unproved'
        unproved_rec = _start_real_role(self.store, 'lead', 'theme', handle=unproved_handle, inc='inc-unproved',
                                        run_id=unproved_run)
        owed_rec = _start_real_role(self.store, 'lead', 'demo-app', handle='term_lead-old', inc='inc-old',
                                    run_id='run_lead-owed', session_obs={'source': 'claude_status'})
        dup_winner, dup_extra, dup_run = 'term_dup-1', 'term_dup-2', 'run_lead-dup'
        dup_rec = _start_real_role(self.store, 'lead', 'pod', handle=dup_winner, inc='inc-dup-1', run_id=dup_run)

        with patch.object(roles, 'agent_executable', return_value='/fake/claude'):
            live_argv = roles.provider_argv(live_rec)
            dir_argv = roles.provider_argv(dir_rec)
            unproved_argv = roles.provider_argv(unproved_rec)
        for args in (live_argv, dir_argv, unproved_argv):
            args[args.index('--settings') + 1] = '/fixture/settings.json'

        self.registry.register(live_run, live_handle)
        self.registry.register(dir_run, dir_handle)
        self.registry.register(unproved_run, unproved_handle)
        self.registry.register(dup_run, dup_winner)
        proved = {
            ('lead', 'os'): {'argv': live_argv, 'scope': ['none'], 'process': {'pid': 921, 'start_ticks': '11'},
                             'handle': live_handle, 'pane_key': f'tab-{live_handle}:leaf-{live_handle}'},
            ('director', 'os'): {'argv': dir_argv, 'scope': ['none'], 'process': {'pid': 922, 'start_ticks': '12'},
                                 'handle': dir_handle, 'pane_key': f'tab-{dir_handle}:leaf-{dir_handle}'},
        }
        self.role_process.side_effect = lambda rec: proved.get((rec['role'], rec['project']))
        self.claude_launches.return_value = {
            unproved_handle: {'argv': unproved_argv, 'session': unproved_rec['provider_session'], 'scope': ['none']},
        }
        transport = MockTransport(
            terminals=[
                _term(live_handle, 'inc-live', live_rec['worktree']),
                _term(dir_handle, 'inc-dir', dir_rec['worktree']),
                _term(unproved_handle, 'inc-unproved', unproved_rec['worktree']),
                _term(dup_winner, 'inc-dup-1', dup_rec['worktree']),
                _term(dup_extra, 'inc-dup-2', dup_rec['worktree']),
            ],
            runs={
                live_run: _run_reply(live_run, live_handle),
                dir_run: _run_reply(dir_run, dir_handle),
                unproved_run: _run_reply(unproved_run, unproved_handle),
                'run_lead-owed': _run_reply('run_lead-owed', None),
                dup_run: _run_reply(dup_run, dup_winner),
            },
        )
        rc, stdout, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        data = json.loads(stdout)
        by_seat = {seat['seat']: seat for seat in data['seats']}

        self.assertEqual((rc, data['complete'], data['sources']['claude_launch_settings']['ok']), (1, False, False))
        self.assertEqual((by_seat['lead:os']['status'], by_seat['lead:os']['launch_settings']), ('BACK', 'unknown'))
        self.assertEqual((by_seat['director']['status'], by_seat['director']['launch_settings']), ('BACK', 'unknown'))
        self.assertEqual((by_seat['lead:theme']['status'], by_seat['lead:theme']['launch_settings']),
                         ('UNKNOWN', 'unknown'))
        self.assertEqual(by_seat['lead:demo-app']['status'], 'OWED')
        self.assertEqual(by_seat['lead:pod']['status'], 'DUPLICATE')

        human = sr.format_report(data)
        card = om_admin.recover_card_html(data)
        human_lines = [line for line in human.splitlines() if line.startswith('- ')]
        card_lines = [line for line in card.splitlines() if line.startswith('• ')]
        for seat_id in ('lead:os', 'director'):
            label = by_seat[seat_id]['label']
            h_matches = [line for line in human_lines if line.startswith(f'- back, launch settings not proven {label}  ')]
            self.assertEqual(len(h_matches), 1, human)
            self.assertNotIn('BACK', h_matches[0])
            c_prefix = f'• <b>{label}</b>: ' if seat_id == 'director' else f'• {label}: '
            c_matches = [line for line in card_lines if line.startswith(c_prefix)]
            self.assertEqual(len(c_matches), 1, card)
            self.assertIn('back, launch settings not proven', c_matches[0])
            self.assertNotIn('BACK', c_matches[0])
        for seat_id in ('lead:theme', 'lead:demo-app', 'lead:pod'):
            seat = by_seat[seat_id]
            label = seat['label']
            h_matches = [line for line in human_lines if line.startswith(f"- {seat['status']:<9} {label}  ")]
            self.assertEqual(len(h_matches), 1, human)
            self.assertNotIn('BACK', h_matches[0])
            self.assertNotIn('back, launch settings not proven', h_matches[0])
            c_matches = [line for line in card_lines if line.startswith(f'• {label}: ')]
            self.assertEqual(len(c_matches), 1, card)
            self.assertNotIn('BACK', c_matches[0])
            self.assertNotIn('back, launch settings not proven', c_matches[0])

    def test_reopened_held_claude_seat_without_session_proof_is_incomplete(self):
        run = 'run_oldlead'
        row = _start_real_role(self.store, 'lead', 'os',
                               handle='term_old', inc='inc-old', run_id=run)
        handle = 'term_reopened'
        transport = MockTransport(terminals=[_term(handle, 'inc-new', row['worktree'])],
                                  runs={run: _run_reply(run, None)})
        launch = {'argv': ['claude', '--resume', row['provider_session']],
                  'session': '7af88011-773e-4156-81aa-90d86e072799', 'scope': ['none']}
        for launches in ({}, {handle: launch}):
            with self.subTest(launches=bool(launches)):
                self.claude_launches.return_value = launches
                rc, stdout, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
                report = json.loads(stdout)
                seat = report['seats'][0]
                self.assertEqual((rc, report['complete'], seat['status']), (1, False, 'HELD'))
                self.assertEqual(seat['reason'], 'reopened_or_unverified_tab')
                self.assertFalse(report['sources']['claude_launch_settings']['ok'])

    def test_lead_missing_retained_run_reports_native_rebind_blocker(self):
        run = 'run_missing-lead'
        row = _start_real_role(self.store, 'lead', 'demo-app', handle='term_old', inc='inc-old', run_id=run)
        handle = 'term_reopened'
        transport = MockTransport(terminal_rt=RT2, worktree_rt=RT2,
                                  terminals=[_term(handle, 'inc-new', row['worktree'])])
        rc, stdout, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        report = json.loads(stdout)
        seat = report['seats'][0]
        self.assertEqual((rc, report['complete'], seat['status']), (1, False, 'UNKNOWN'))
        self.assertEqual((seat['reason'], seat['detail']),
                         ('rebind_native_unavailable', 'Orca returned run_not_found for the retained Run.'))
        self.assertIsNone(seat['command'])
        self.assertEqual(seat['handles'], [handle])
        self.assertTrue(all(kind == 'observe' for _, kind, _ in transport.calls))
        self.claude_launches.assert_not_called()

    def test_post_restart_roles_report_counts_live_seat_once_despite_stale_agent_rows(self):
        handle, inc, run_id = 'term_live-lead', 'inc-live', 'run_lead'
        record = _start_real_role(self.store, 'lead', 'os', handle=handle, inc=inc, run_id=run_id)
        live = _term(handle, inc, record['worktree'], tab_id='live-tab', leaf_id='live-leaf')
        live_agent = {'kind': 'terminal', 'orcaSessionId': 'live-session', 'paneKey': 'live-tab:live-leaf'}
        ghost = {'kind': 'terminal', 'orcaSessionId': 'old-session', 'paneKey': 'old-tab:old-leaf', 'state': 'done'}

        def sidebar_inventory(argv, _env, _kwargs):
            if argv[1:3] == ['agent', 'list']:
                return 0, _envelope({'agents': [ghost, live_agent, live_agent]}, rt=RT2), b''
            return None

        transport = MockTransport(
            terminal_rt=RT2, worktree_rt=RT2, terminals=[live],
            runs={run_id: _run_reply(run_id, handle, rt=RT2)}, on_call=sidebar_inventory,
        )
        self.registry.register(run_id, handle)
        with patch.object(roles, 'agent_executable', return_value='/fake/claude'):
            argv = roles.provider_argv(record)
        self.role_process.return_value = {
            'process': {'pid': 920, 'start_ticks': '10'}, 'handle': handle, 'pane_key': 'live-tab:live-leaf',
            'argv': argv, 'scope': ['none'],
        }

        rc, stdout, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        report = json.loads(stdout)
        self.assertEqual((rc, report['complete'], report['counts']['DUPLICATE']), (0, True, 0), report['seats'])
        self.assertEqual([(seat['status'], seat['handle']) for seat in report['seats']], [('BACK', handle)])
        self.assertFalse(any(argv[1:3] == ['agent', 'list'] for argv, _, _ in transport.calls))

    def test_duplicate_lead_tabs_do_not_hide_missing_retained_run(self):
        row = _start_real_role(self.store, 'lead', 'demo-app', handle='term_old', inc='inc-old', run_id='run_missing-lead')
        handles = ['term_first', 'term_second']
        transport = MockTransport(terminal_rt=RT2, worktree_rt=RT2,
                                  terminals=[_term(handle, 'inc-' + handle, row['worktree']) for handle in handles])
        rc, stdout, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        report = json.loads(stdout)
        seat = report['seats'][0]
        self.assertEqual((rc, report['complete'], report['counts']['UNKNOWN']), (1, False, 0))
        self.assertEqual((seat['status'], seat['reason']), ('DUPLICATE', 'rebind_native_unavailable'))
        self.assertIn('run_not_found', seat['detail'])
        self.assertEqual(seat['siblings'], handles)
        self.assertIsNone(seat['command'])
        human = sr.format_report(report)
        self.assertIn('siblings=term_first,term_second', human)
        self.assertIn('Orca returned run_not_found for the retained Run.', human)

    def test_invalid_lead_rows_do_not_abort_report(self):
        _start_real_role(self.store, 'lead', 'pod',
                         handle='term_good-lead', inc='inc-good-lead', run_id='run_goodlead')
        bad = _start_real_role(self.store, 'lead', 'old-repo',
                               handle='term_bad-lead', inc='inc-bad-lead', run_id='run_badlead')
        transport = MockTransport(
            terminals=[_term('term_good-lead', 'inc-good-lead', '/home/j3w1/worktrees/pod/lead')],
            runs={'run_goodlead': _run_reply('run_goodlead', 'term_good-lead')},
        )
        role_dir = roles.RoleRecords(self.store).root
        (role_dir / 'lead-old-repo.json').unlink()
        cases = (
            ('old-repo', bad, 'old-repo lead', 'lead_project_unregistered'),
            ('-os', bad, 'role lead--os.json', 'role_record_invalid'),
            ('-bad-name', dict(bad, project='-bad-name'), 'role lead--bad-name.json', 'role_identity_invalid'),
        )
        for project, record, label, reason in cases:
            with self.subTest(project=project):
                path = role_dir / f'lead-{project}.json'
                path.write_text(json.dumps(dict(record, sample='private-record-payload')), encoding='utf-8')
                try:
                    before = _tree_snapshot(self.store.root)
                    rc, stdout, stderr = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
                    self.assertEqual((rc, stderr), (1, ''))
                    self.assertNotIn('private-record-payload', stdout)
                    data = json.loads(stdout)
                    self.assertTrue(data['read_only'])
                    self.assertFalse(data['complete'])
                    seats = {row['seat']: row for row in data['seats']}
                    self.assertEqual(set(seats), {f'lead:{project}', 'lead:pod'})
                    unknown = seats[f'lead:{project}']
                    self.assertEqual((unknown['label'], unknown['status'], unknown['reason']),
                                     (label, 'UNKNOWN', reason))
                    self.assertIsNone(unknown['command'])
                    self.assertEqual(seats['lead:pod']['status'], 'UNKNOWN')
                    self.assertEqual(seats['lead:pod']['handle'], 'term_good-lead')

                    rc, human, stderr = self._run_cli(['tasks', 'roles', 'report'], transport=transport)
                    self.assertEqual((rc, stderr), (1, ''))
                    self.assertIn(f'- UNKNOWN   {label}  reason={reason}', human)
                    self.assertIn('- UNKNOWN   pod lead  handles=term_good-lead', human)
                    self.assertNotIn('private-record-payload', human)
                    self.assertEqual(_tree_snapshot(self.store.root), before)
                finally:
                    path.unlink()
        self.assertTrue(all(kind == 'observe' for _, kind, _ in transport.calls))

    def test_registry_read_failure_keeps_other_seats_in_report(self):
        _start_real_role(self.store, 'lead', 'pod',
                         handle='term_lead', inc='inc-lead', run_id='run_lead')
        _start_real_role(self.store, 'director', 'os',
                         handle='term_director', inc='inc-director', run_id='run_director')
        transport = MockTransport(
            terminals=[_term('term_director', 'inc-director', '/home/j3w1/worktrees/os/director')],
            runs={'run_director': _run_reply('run_director', 'term_director')},
        )
        registry = self.tmp / 'unavailable-registry.json'
        for content in (None, '{', '{"repos":"pod","writable_profiles":[]}'):
            with self.subTest(content=content), patch('om_core.CONFIG', registry):
                if content is not None:
                    registry.write_text(content, encoding='utf-8')
                rc, stdout, stderr = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
                self.assertEqual((rc, stderr), (1, ''))
                data = json.loads(stdout)
                self.assertTrue(data['read_only'])
                self.assertFalse(data['complete'])
                seats = {row['seat']: row for row in data['seats']}
                self.assertEqual(seats['director']['status'], 'UNKNOWN')
                self.assertEqual((seats['lead:pod']['status'], seats['lead:pod']['reason']),
                                 ('UNKNOWN', 'lead_registry_unavailable'))

    def test_finding1_and_4_real_role_writer_run_proof_shells_sessions_and_no_om_recover(self):
        # Real standing-role records from public lifecycle('start') writer.
        _start_real_role(self.store, 'director', 'os',
                         handle='term_dir-1', inc='inc-dir-1', run_id='run_dir0000001')
        _start_real_role(self.store, 'lead', 'os',
                         handle='term_lead-dev', inc='inc-ld-1', run_id='run_ldev000001',
                         session_obs={'source': 'claude_status'})
        _start_real_role(self.store, 'lead', 'pod',
                         handle='term_lead-pod', inc='inc-lp-1', run_id='run_lpod000001')
        _start_real_role(self.store, 'lead', 'theme',
                         handle='term_lead-theme', inc='inc-lth-1', run_id='run_lth0000001')
        _start_real_role(self.store, 'lead', 'demo-app',
                         handle='term_lead-app', inc='inc-lap-1', run_id='run_lap0000001')

        # 1a. Missing coordinator_handle, conflicting pane key, reused handle incarnation,
        # connected shell in worktree, and unobserved writer-generated Claude UUID.
        transport = MockTransport(
            terminals=[
                # Director: worktree has a normal connected shell -> HELD (no bring-back)
                _term('term_shell-dir', 'inc-sh-1', '/home/j3w1/worktrees/os/director', agent=None),
                # lead:pod: matching handle but conflicting coordinator_pane_key -> UNKNOWN (not BACK)
                _term('term_lead-pod', 'inc-lp-1', '/home/j3w1/worktrees/pod/lead', tab_id='tab-real', leaf_id='leaf-real'),
                # lead:theme: same handle, different incarnation -> UNKNOWN (not BACK)
                _term('term_lead-theme', 'inc-lth-REUSED', '/home/j3w1/worktrees/theme/lead'),
            ],
            runs={
                'run_dir0000001': _run_reply('run_dir0000001', None),
                # Missing coordinator_handle key must NOT be treated as explicit null -> UNKNOWN (not OWED)
                'run_ldev000001': _run_reply('run_ldev000001', None, omit_holder=True),
                'run_lpod000001': _run_reply('run_lpod000001', 'term_lead-pod', pane_key='tab-other:leaf-other'),
                'run_lth0000001': _run_reply('run_lth0000001', 'term_lead-theme'),
                # Empty worktree + real writer Claude UUID without session_observation -> HELD (no bring-back)
                'run_lap0000001': _run_reply('run_lap0000001', None),
            },
        )
        before_admin = _tree_snapshot(self.store.root)
        rc, stdout, stderr = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        self.assertEqual(rc, 1)
        self.assertEqual(stderr, '')
        self.assertNotIn('/os_recover', stdout)
        data = json.loads(stdout)
        by_seat = {item['seat']: item for item in data['seats']}

        self.assertEqual(by_seat['director']['status'], 'HELD')
        self.assertEqual(by_seat['director']['reason'], 'unresolved_worktree_occupant')
        self.assertIsNone(by_seat['director']['command'])
        self.assertEqual(by_seat['director']['handles'], ['term_shell-dir'])

        self.assertEqual(by_seat['lead:os']['status'], 'UNKNOWN')
        self.assertEqual(by_seat['lead:os']['reason'], 'run_holder_missing')
        self.assertIsNone(by_seat['lead:os']['command'])

        self.assertEqual(by_seat['lead:pod']['status'], 'UNKNOWN')
        self.assertEqual(by_seat['lead:pod']['reason'], 'run_pane_key_mismatch')
        self.assertIsNone(by_seat['lead:pod']['command'])

        self.assertEqual(by_seat['lead:theme']['status'], 'UNKNOWN')
        self.assertEqual(by_seat['lead:theme']['reason'], 'incarnation_conflict')
        self.assertIsNone(by_seat['lead:theme']['command'])

        self.assertEqual(by_seat['lead:demo-app']['status'], 'HELD')
        self.assertEqual(by_seat['lead:demo-app']['reason'], 'session_unobserved')
        self.assertIsNone(by_seat['lead:demo-app']['command'])

        # Zero writes to store or native layer.
        self.assertEqual(_tree_snapshot(self.store.root), before_admin)
        self.assertTrue(all(kind == 'observe' for _, kind, _ in transport.calls))

        # 1b. With observed Director session, empty worktree, explicit null holder -> OWED with no /os_recover.
        dir_row = roles.RoleRecords(self.store).get('director', 'os')
        roles.RoleRecords(self.store).change(
            'director', 'os',
            lambda r: r.__setitem__('session_observation', {
                'id': dir_row['provider_session'], 'source': 'claude_status',
                'terminal': 'term_dir-1', 'incarnation': 'inc-dir-1',
            }),
        )
        t_clean = MockTransport(
            terminals=[
                _term('term_lead-pod', 'inc-lp-1', '/home/j3w1/worktrees/pod/lead',
                      tab_id='tab-lp', leaf_id='leaf-lp', pane_key='tab-lp:leaf-lp'),
            ],
            runs={
                'run_dir0000001': _run_reply('run_dir0000001', None),
                'run_ldev000001': _run_reply('run_ldev000001', 'term_lead-dev'),
                'run_lpod000001': _run_reply('run_lpod000001', 'term_lead-pod', pane_key='tab-lp:leaf-lp'),
                'run_lth0000001': _run_reply('run_lth0000001', None),
                'run_lap0000001': _run_reply('run_lap0000001', None),
            },
        )
        rc2, out2, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=t_clean)
        self.assertEqual(rc2, 1)
        self.assertNotIn('/os_recover', out2)
        seats2 = {item['seat']: item for item in json.loads(out2)['seats']}
        self.assertEqual(seats2['director']['status'], 'OWED')
        self.assertEqual(seats2['director']['command'], 'sudo omctl tasks roles director bring-back apply --json')
        self.assertIn('Authorized operator', seats2['director']['next_step'])
        self.assertEqual(seats2['lead:pod']['status'], 'UNKNOWN')
        self.assertEqual(seats2['lead:pod']['handle'], 'term_lead-pod')
        self.assertEqual(seats2['lead:os']['status'], 'OWED')

        rc_h, human, _ = self._run_cli(['tasks', 'roles', 'report'], transport=t_clean)
        self.assertEqual(rc_h, 1)
        self.assertNotIn('/os_recover', human)
        self.assertNotIn('terminal close', human)

    def test_finding2_and_3_coordinator_workspace_unproved_and_worker_paging_scope_runtime(self):
        wt_a = '/home/j3w1/worktrees/os/task-a'
        wt_b = '/home/j3w1/worktrees/os/task-b'
        wt_a_id = f'repo-dev::{wt_a}'
        objectives = {
            'schema': 'pod-objectives/v1',
            'objectives': [
                _pod_row('issue-10', 'j3w1/os', wt_a, 'run_coord00001'),
                _pod_row('issue-11', 'j3w1/os', wt_b, 'run_coord00002'),
            ],
        }

        # 2a. Missing workspace & truncated worktree listing -> UNKNOWN, never OWED or pod resume.
        t_missing = MockTransport(
            terminals=[],
            worktrees=[],
            runs={'run_coord00001': _run_reply('run_coord00001', None),
                  'run_coord00002': _run_reply('run_coord00002', None)},
            objectives_payload=objectives,
        )
        rc, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=t_missing)
        self.assertEqual(rc, 1)
        payload = json.loads(out)
        self.assertTrue(all('pod resume' not in (s.get('command') or '') for s in payload['seats']))
        by_seat = {s['seat']: s for s in payload['seats']}
        row_10 = by_seat['coordinator:j3w1/os:issue-10']
        self.assertEqual(row_10['status'], 'UNKNOWN')
        self.assertEqual(row_10['reason'], 'coordinator_workspace_missing')
        self.assertIsNone(row_10['command'])
        self.assertIn('issue-10', row_10['next_step'])
        self.assertIn('still open in Pod', row_10['next_step'])
        self.assertIn('kept', row_10['next_step'])
        self.assertIn('check that the issue and work are finished first', row_10['next_step'])
        self.assertIn('pod resume -o issue-10', row_10['next_step'])
        self.assertIn('pod drop -o issue-10 --why "finished"', row_10['next_step'])

        t_trunc = MockTransport(
            terminals=[],
            worktrees=[_git_wt('repo-dev', wt_a, '11111111-1111-4111-8111-111111111111')],
            worktree_truncated=True,
            runs={'run_coord00001': _run_reply('run_coord00001', None)},
            objectives_payload={'schema': 'pod-objectives/v1', 'objectives': [objectives['objectives'][0]]},
        )
        rc_t, out_t, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=t_trunc)
        self.assertEqual(rc_t, 1)
        self.assertNotIn('pod resume', out_t)
        self.assertEqual(json.loads(out_t)['seats'][0]['status'], 'UNKNOWN')

        # 3a. Valid multi-page worker-list using ONLY nested page.nextCursor + scope.source='all':
        # exact worker (handle + worktreeId + endpointIncarnation) subtracted, coordinator still UNKNOWN.
        page0 = (0, _envelope({
            'workers': [{
                'runId': 'run_coord00001', 'terminalState': 'active', 'dispatchStatus': 'running',
                'agentTerminalHandle': 'term_w-other',
                'resource': {'terminalHandle': 'term_w-other', 'worktreeId': 'repo-dev::/other',
                             'endpointId': RT1, 'endpointIncarnation': 'pty-wo:inc-wo'},
            }],
            'scope': {'source': 'all'},
            'page': {'limit': 1, 'total': 2, 'hasMore': True, 'nextCursor': 'page-1'},
        }, rt=RT1), b'')
        page1 = (0, _envelope({
            'workers': [{
                'runId': 'run_coord00001', 'terminalState': 'active', 'dispatchStatus': 'running',
                'agentTerminalHandle': 'term_worker-1',
                'resource': {'terminalHandle': 'term_worker-1', 'worktreeId': wt_a_id,
                             'endpointId': RT1, 'endpointIncarnation': 'pty-w1:inc-w1'},
            }],
            'scope': {'source': 'all'},
            'page': {'limit': 1, 'total': 2, 'hasMore': False, 'nextCursor': None},
        }, rt=RT1), b'')
        t_paged = MockTransport(
            terminals=[
                _term('term_coord-1', 'inc-c1', wt_a, agent='codex', worktree_id=wt_a_id, pty_id='pty-c1'),
                _term('term_worker-1', 'inc-w1', wt_a, agent='gemini', worktree_id=wt_a_id, pty_id='pty-w1'),
            ],
            worktrees=[_git_wt('repo-dev', wt_a, '11111111-1111-4111-8111-111111111111')],
            runs={'run_coord00001': _run_reply('run_coord00001', 'term_coord-1')},
            worker_pages=[page0, page1],
            objectives_payload={'schema': 'pod-objectives/v1', 'objectives': [objectives['objectives'][0]]},
        )
        rc_p, out_p, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=t_paged)
        self.assertEqual(rc_p, 1)
        seat_p = json.loads(out_p)['seats'][0]
        self.assertEqual(seat_p['status'], 'UNKNOWN')
        self.assertEqual(seat_p['reason'], 'coordinator_association_unproved')
        self.assertIsNone(seat_p['winner'])
        self.assertIsNone(seat_p['command'])
        # Exact worker subtracted so only non-worker handle stays in inspection handles:
        self.assertEqual(seat_p['handles'], ['term_coord-1'])

        # 3b. Worker page with mixed runtime (RT2) or wrong scope -> fails closed, does NOT subtract, complete=False.
        bad_rt_page = (0, _envelope({
            'workers': [{
                'runId': 'run_coord00001', 'terminalState': 'active', 'dispatchStatus': 'running',
                'agentTerminalHandle': 'term_worker-1',
                'resource': {'terminalHandle': 'term_worker-1', 'worktreeId': wt_a_id, 'endpointId': RT2},
            }],
            'scope': {'source': 'all'},
            'page': {'limit': 100, 'total': 1, 'hasMore': False, 'nextCursor': None},
        }, rt=RT2), b'')
        t_mix = MockTransport(
            terminals=[
                _term('term_coord-1', 'inc-c1', wt_a, agent='codex', worktree_id=wt_a_id),
                _term('term_worker-1', 'inc-w1', wt_a, agent='gemini', worktree_id=wt_a_id),
            ],
            worktrees=[_git_wt('repo-dev', wt_a, '11111111-1111-4111-8111-111111111111')],
            runs={'run_coord00001': _run_reply('run_coord00001', 'term_coord-1')},
            worker_pages=[bad_rt_page],
            objectives_payload={'schema': 'pod-objectives/v1', 'objectives': [objectives['objectives'][0]]},
        )
        rc_m, out_m, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=t_mix)
        self.assertEqual(rc_m, 1)
        data_m = json.loads(out_m)
        self.assertFalse(data_m['complete'])
        self.assertIsNone(data_m['runtime'])
        self.assertEqual(data_m['seats'][0]['status'], 'UNKNOWN')
        self.assertEqual(data_m['seats'][0]['reason'], 'mixed_runtime')
        self.assertEqual(data_m['seats'][0]['handles'], ['term_coord-1', 'term_worker-1'])

        # 3c. Incomplete worker prefix (nested page.hasMore=True, page 2 fails) -> does NOT subtract!
        t_inc = MockTransport(
            terminals=[
                _term('term_coord-1', 'inc-c1', wt_a, agent='codex', worktree_id=wt_a_id),
                _term('term_worker-1', 'inc-w1', wt_a, agent='gemini', worktree_id=wt_a_id),
            ],
            worktrees=[_git_wt('repo-dev', wt_a, '11111111-1111-4111-8111-111111111111')],
            runs={'run_coord00001': _run_reply('run_coord00001', 'term_coord-1')},
            worker_pages=[page0, (1, _error_envelope('orca_unavailable', 'lost', rt=RT1), b'')],
            objectives_payload={'schema': 'pod-objectives/v1', 'objectives': [objectives['objectives'][0]]},
        )
        rc_i, out_i, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=t_inc)
        self.assertEqual(rc_i, 1)
        seat_i = json.loads(out_i)['seats'][0]
        self.assertEqual(seat_i['status'], 'UNKNOWN')
        self.assertEqual(seat_i['reason'], 'orca_unavailable')
        self.assertEqual(seat_i['handles'], ['term_coord-1', 'term_worker-1'])

        # 3d. Worker scope.source != 'all' -> rejected as incomplete, does NOT subtract!
        bad_scope = (0, _envelope({
            'workers': [], 'scope': {'source': 'run'},
            'page': {'limit': 100, 'total': 0, 'hasMore': False, 'nextCursor': None},
        }, rt=RT1), b'')
        t_sc = MockTransport(
            terminals=[_term('term_coord-1', 'inc-c1', wt_a, agent='codex', worktree_id=wt_a_id)],
            worktrees=[_git_wt('repo-dev', wt_a, '11111111-1111-4111-8111-111111111111')],
            runs={'run_coord00001': _run_reply('run_coord00001', 'term_coord-1')},
            worker_pages=[bad_scope],
            objectives_payload={'schema': 'pod-objectives/v1', 'objectives': [objectives['objectives'][0]]},
        )
        rc_s, out_s, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=t_sc)
        self.assertEqual(rc_s, 1)
        self.assertEqual(json.loads(out_s)['seats'][0]['reason'], 'worker_list_incomplete')

    def test_one_worker_of_an_earlier_orca_start_is_reported_alone_and_the_seats_go_on(self):
        """#1304 R1.6: the reply is current, one row in it is not. On 5.0.578 every coordinator became UNKNOWN."""
        instances = ('11111111-1111-4111-8111-111111111111', '33333333-3333-4333-8333-333333333333')
        paths = [f'/home/j3w1/worktrees/os/{name}' for name in ('old-row', 'beside')]
        spaces = [dict(_git_wt('repo-dev', path, instance), branch='refs/heads/orca/task')
                  for path, instance in zip(paths, instances)]
        tabs = [_term(f'term_coord-{n}', f'inc-c{n}', path, agent='codex', worktree_id=space['id'], pty_id=f'pty-{n}',
                      tab_id=f'tab-{n}', leaf_id=f'leaf-{n}') for n, (path, space) in enumerate(zip(paths, spaces))]
        # The old worker came back in a tab that no row names. It is no coordinator: it has no launch of one.
        survivor = _term('term_worker-again', 'inc-w', paths[0], agent='gemini', worktree_id=spaces[0]['id'], pty_id='pty-w',
                         tab_id='tab-w', leaf_id='leaf-w')
        page = lambda endpoint: (0, _envelope({
            'workers': [{'runId': 'run_worker0001', 'terminalState': 'active', 'dispatchStatus': 'dispatched',
                         'agentTerminalHandle': 'term_worker-old', 'resource': {
                             'terminalHandle': 'term_worker-old', 'worktreeId': spaces[0]['id'], 'endpointId': endpoint}}],
            'scope': {'source': 'all'}, 'page': {'limit': 100, 'total': 1, 'hasMore': False, 'nextCursor': None}}, rt=RT1), b'')
        runs = [f'run_coord0000{n}' for n in (1, 2)]
        fixture = lambda endpoint: MockTransport(
            terminals=[*tabs, survivor], worktrees=spaces, worker_pages=[page(endpoint)],
            runs={run: _run_reply(run, tab['handle']) for run, tab in zip(runs, tabs)},
            objectives_payload={'schema': 'pod-objectives/v1', 'objectives': [
                _pod_row(f'issue-{n}', 'j3w1/os', path, run) for n, (path, run) in enumerate(zip(paths, runs))]})
        receipt_path = lambda _worktree, handle: self.tmp / f'{handle}.coordinator-launch'
        with patch.object(coord, 'coordinator_status_path', side_effect=receipt_path), \
             patch.object(coord, 'boot_id', return_value='boot-1304'):
            proc = {'pid': 728, 'start_ticks': '100'}
            for tab, instance in zip(tabs, instances):
                coord.write_coordinator_launch(
                    receipt_path(None, tab['handle']), coord.coordinator_terminal_binding(tab), proc, proc,
                    {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}, [instance, None, None],
                    {'tty': 1, 'dev': 1, 'ino': 2, 'session': proc}, '/usr/bin/codex')
            data = json.loads(self._run_cli(['tasks', 'roles', 'report', '--json'], transport=fixture(RT2))[1])
            # The same tab beside a coordinator without an old row still needs a look.
            current = json.loads(self._run_cli(['tasks', 'roles', 'report', '--json'], transport=fixture(RT1))[1])
        self.assertEqual([(seat['status'], seat['handle']) for seat in data['seats']],
                         [('BACK', tab['handle']) for tab in tabs], data)
        self.assertEqual(data['old_workers'], [
            {'handle': 'term_worker-old', 'worktree_id': spaces[0]['id'], 'run': 'run_worker0001'}])
        self.assertIn('Worker of an earlier Orca start: term_worker-old', sr.format_report(data))
        self.assertEqual(([seat['status'] for seat in current['seats']][0], current['old_workers']), ('UNKNOWN', []))

    def test_coordinator_twins_require_live_launch_identity_and_exact_current_holder(self):
        path = '/home/j3w1/worktrees/os/twins'
        run = 'run_coord72801'
        repo_id = 'repo-dev'
        instance = '11111111-1111-4111-8111-111111111111'
        parent_instance = '22222222-2222-4222-8222-222222222222'
        parent = _git_wt(repo_id, '/home/j3w1/worktrees/os/lead', parent_instance)
        workspace = _git_wt(repo_id, path, instance)
        workspace.update(branch='refs/heads/orca/task', parentWorktreeId=parent['id'], lineage={
            'worktreeId': workspace['id'], 'worktreeInstanceId': instance,
            'parentWorktreeId': parent['id'], 'parentWorktreeInstanceId': parent_instance,
        })
        placement = [instance, parent['id'], parent_instance]

        def agent(handle, inc):
            return _term(handle, inc, path, agent='codex', worktree_id=workspace['id'], pty_id=f'pty-{inc}')

        owner = agent('term_coord-owner', 'inc-owner')
        twin = agent('term_coord-twin', 'inc-twin')
        worker = agent('term_worker-728', 'inc-worker')
        unrelated = dict(agent('term_other-728', 'inc-other'), title='Coordinator')
        objectives = {'schema': 'pod-objectives/v1', 'objectives': [
            _pod_row('issue-728', 'j3w1/os', path, run),
        ]}

        def pane(tab):
            return tab['tabId'] + ':' + tab['leafId']

        def identity(tab):
            return {'handle': tab['handle'], 'pane_key': pane(tab), 'incarnation': tab['incarnationId']}

        def worker_page(handle):
            tab = worker if handle == worker['handle'] else owner
            return (0, _envelope({
                'workers': [{
                    'runId': 'run_other72801', 'terminalState': 'active', 'dispatchStatus': 'running',
                    'resource': {'terminalHandle': tab['handle'], 'worktreeId': workspace['id'],
                                 'endpointId': RT1, 'endpointIncarnation': tab['ptyId'] + ':' + tab['incarnationId']},
                }],
                'scope': {'source': 'all'},
                'page': {'limit': 100, 'total': 1, 'hasMore': False, 'nextCursor': None},
            }), b'')

        def transport(tabs=(owner, twin, worker), *, holder=owner['handle'], run_pane=None,
                      trees=(workspace, parent), run_rt=RT1, worker_handle=worker['handle']):
            return MockTransport(
                terminals=tabs, worktrees=trees, worker_pages=[worker_page(worker_handle)],
                objectives_payload=objectives, runs={run: _run_reply(run, holder, pane_key=run_pane, rt=run_rt)},
            )

        def report(fixture):
            rc, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=fixture)
            return rc, json.loads(out)

        def receipt_path(_worktree, handle):
            return self.tmp / f'{handle}.coordinator-launch'

        with patch.object(coord, 'coordinator_status_path', side_effect=receipt_path), \
             patch.object(coord, 'boot_id', return_value='boot-728'):
            proc = {'pid': 728, 'start_ticks': '100'}
            route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}
            pty = {'tty': 1, 'dev': 1, 'ino': 2, 'session': proc}
            for tab in (owner, twin, worker):
                coord.write_coordinator_launch(receipt_path(path, tab['handle']),
                                               coord.coordinator_terminal_binding(tab), proc, proc,
                                               route, placement, pty, '/usr/bin/codex')
            rc, data = report(transport())
            self.assertEqual(rc, 0)
            self.assertEqual(data['counts']['DUPLICATE'], 1)
            self.assertEqual(data['counts']['TWIN'], 0)
            self.assertEqual(len(data['seats']), 1)
            dup = data['seats'][0]
            self.assertEqual(dup['status'], 'DUPLICATE')
            self.assertEqual(dup['reason'], 'duplicate_with_winner')
            self.assertEqual(dup['winner'], owner['handle'])
            self.assertEqual(dup['siblings'], [twin['handle']])
            self.assertEqual(dup['handles'], [owner['handle'], twin['handle']])
            self.assertEqual({k: dup[k] for k in identity(owner)}, identity(owner))
            self.assertIsNone(dup['command'])
            human = sr.format_report(data)
            self.assertIn('DUPLICATE', human)
            self.assertIn(f"winner={owner['handle']}", human)
            self.assertIn(f"siblings={twin['handle']}", human)
            self.assertNotIn(worker['handle'], human)

            rc, data = report(transport((owner, twin, worker, unrelated), run_pane=pane(owner)))
            self.assertEqual(rc, 1)
            self.assertEqual(data['counts']['TWIN'], 1)
            self.assertEqual(data['seats'][0]['status'], 'UNKNOWN')
            self.assertEqual(data['seats'][0]['handles'], [unrelated['handle']])
            self.assertEqual(data['seats'][0]['reason'], 'coordinator_association_unproved')

            for fixture, reason in (
                (transport((owner, dict(twin, incarnationId='restored-inc'))), 'coordinator_association_unproved'),
                (transport((owner, dict(twin, executionHostId=None))), 'coordinator_association_unproved'),
                (transport((owner, dict(twin, worktreeInstanceId=parent_instance))), 'terminal_workspace_instance_mismatch'),
                (transport((owner, dict(twin, leafId=owner['leafId'], tabId=owner['tabId']))), 'terminal_pane_ambiguous'),
                (transport(holder=None), 'coordinator_association_unproved'),
                (transport(holder=unrelated['handle'], tabs=(unrelated, twin)), 'coordinator_association_unproved'),
                (transport(run_pane=pane(twin)), 'run_pane_key_mismatch'),
                (transport(trees=(workspace, parent, dict(workspace, id='other::' + path))), 'coordinator_workspace_ambiguous'),
                (transport(run_rt=RT2), 'mixed_runtime'),
                (transport(worker_handle=owner['handle']), 'run_holder_is_worker'),
            ):
                with self.subTest(reason=reason):
                    rc, data = report(fixture)
                    self.assertEqual(rc, 1)
                    self.assertEqual(data['counts']['TWIN'], 0)
                    self.assertEqual(data['seats'][0]['reason'], reason)

            late_drift = transport()
            late_drift.objectives_payload = {'schema': 'pod-objectives/v1', 'objectives': [
                *objectives['objectives'],
                _pod_row('issue-729', 'j3w1/os', path + '-other', 'run_other72802'),
            ]}
            late_drift.runs['run_other72802'] = _run_reply('run_other72802', None, rt=RT2)
            rc, data = report(late_drift)
            self.assertEqual(rc, 1)
            self.assertIsNone(data['runtime'])
            self.assertEqual(data['counts']['TWIN'], 0)
            self.assertTrue(all(row['reason'] == 'mixed_runtime' for row in data['seats']))

    def test_coordinator_wake_policy_checks_receiving_pane_before_acting(self):
        guide = (support.ROOT / 'kit/templates/roles/coordinator.md').read_text()
        heading = '**On a wake or a return to an open objective.**'
        self.assertIn(heading, guide)
        policy = ' '.join(guide.split(heading, 1)[1].split('## Size', 1)[0].split())
        for text in ('pod status --local --json', 'orca orchestration run-show --environment local',
                     'orca terminal show --environment local', 'ORCA_TERMINAL_HANDLE', 'ORCA_PANE_KEY',
                     'coordinator_handle', 'coordinator_pane_key', 'same runtime', 'Continue only',
                     'Wake hold', 'Make no Pod mutations', 'separately authorized `pod resume`'):
            self.assertIn(text, policy)

    def test_owner_mandatory_lab_analyst_closed_owed_and_finding5_6_7_through_real_writer(self):
        # All receipts created by real `coord.write_analyst_launch`.
        ws_gone = '11111111-1111-4111-8111-111111111111'
        ws_ended_tab = '22222222-2222-4222-8222-222222222222'
        ws_owed = '33333333-3333-4333-8333-333333333333'
        ws_back = '44444444-4444-4444-8444-444444444444'
        ws_reparent = '55555555-5555-4555-8555-555555555555'
        ws_bad_inst = '66666666-6666-4666-8666-666666666666'
        ws_bad_gen = '77777777-7777-4777-8777-777777777777'

        _, rec_gone = _write_real_analyst(self.analyst_root, ws_inst=ws_gone, repo='os', task='gone-ws',
                                          handle='term_an-gone', inc='inc-g1', run_id='run_angone0001', obj_id='analyst-gone-1')
        _, rec_ended = _write_real_analyst(self.analyst_root, ws_inst=ws_ended_tab, repo='os', task='ended-tab',
                                           handle='term_an-end', inc='inc-e1', run_id='run_anend00001', obj_id='analyst-end-2')
        _, rec_owed = _write_real_analyst(self.analyst_root, ws_inst=ws_owed, repo='os', task='owed-ws',
                                          handle='term_an-owed', inc='inc-o1', run_id='run_anowed0001', obj_id='analyst-owed-3')
        _, rec_back = _write_real_analyst(self.analyst_root, ws_inst=ws_back, repo='os', task='back-ws',
                                          handle='term_an-back', inc='inc-b1', run_id='run_anback0001', obj_id='analyst-back-4')
        _, rec_rep = _write_real_analyst(self.analyst_root, ws_inst=ws_reparent, repo='pod', task='reparented',
                                         handle='term_an-rep', inc='inc-r1', run_id='run_anrep00001', obj_id='analyst-rep-5')
        _, rec_bi = _write_real_analyst(self.analyst_root, ws_inst=ws_bad_inst, repo='pod', task='bad-inst',
                                        handle='term_an-bi', inc='inc-bi1', run_id='run_anbi000001', obj_id='analyst-bi-6')
        _, rec_bg = _write_real_analyst(self.analyst_root, ws_inst=ws_bad_gen, repo='pod', task='bad-gen',
                                        handle='term_an-bg', inc='inc-bg1', run_id='run_anbg000001', obj_id='analyst-bg-7',
                                        run_gen=1)

        folder_ns = f'folder-{ANALYST_REPO_ID}'
        transport = MockTransport(
            terminals=[
                # Ended Run WITH retained connected tab -> MUST be CLOSED (Finding 6), preserving handle!
                _term('term_an-end', 'inc-e1', ANALYST_ROOT, worktree_id=rec_ended['workspace_id'],
                      worktree_instance_id=ws_ended_tab),
                # Exact BACK Analyst with matching handle, inc, workspace_id, instance, tab, leaf, paneKey:
                _term('term_an-back', 'inc-b1', ANALYST_ROOT, worktree_id=rec_back['workspace_id'],
                      worktree_instance_id=ws_back, pane_key='tab-term_an-back:leaf-term_an-back'),
                # Matching handle/incarnation with CONFLICTING worktreeInstanceId -> UNKNOWN (Finding 5, not BACK):
                _term('term_an-bi', 'inc-bi1', ANALYST_ROOT, worktree_id=rec_bi['workspace_id'],
                      worktree_instance_id='99999999-9999-4999-8999-999999999999'),
            ],
            worktrees=[
                _lab_root_wt(),
                # ws_gone intentionally absent -> positively gone -> CLOSED!
                _lab_child_wt(ws_ended_tab),
                _lab_child_wt(ws_owed),
                _lab_child_wt(ws_back),
                # Reparented away from Lab root -> UNKNOWN (Finding 5, not OWED):
                _lab_child_wt(ws_reparent, parent_id='other-repo::/home/j3w1/dev/other',
                              parent_inst='aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'),
                _lab_child_wt(ws_bad_inst),
                _lab_child_wt(ws_bad_gen),
            ],
            runs={
                'run_angone0001': _run_reply('run_angone0001', None),
                'run_anend00001': _run_reply('run_anend00001', None, status='completed'),
                'run_anowed0001': _run_reply('run_anowed0001', None, gen=1),
                'run_anback0001': _run_reply('run_anback0001', 'term_an-back', gen=1,
                                             pane_key='tab-term_an-back:leaf-term_an-back'),
                'run_anrep00001': _run_reply('run_anrep00001', None, gen=1),
                'run_anbi000001': _run_reply('run_anbi000001', 'term_an-bi', gen=1),
                # Generation conflict (2 vs receipt 1) -> UNKNOWN (Finding 1, not OWED):
                'run_anbg000001': _run_reply('run_anbg000001', None, gen=2),
            },
            objectives_payload={
                'schema': 'pod-objectives/v1',
                'objectives': [
                    # Finding 7: open Lab folder objective with NO .analyst receipt and NO live tab -> UNKNOWN!
                    _pod_row('analyst-orphan-99', folder_ns, ANALYST_ROOT, 'run_anorph0001', branch=None),
                ],
            },
        )
        before_analysts = _tree_snapshot(self.analyst_root)
        rc, stdout, stderr = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        self.assertEqual(rc, 1)
        self.assertEqual(stderr, '')
        data = json.loads(stdout)
        by_seat = {item['seat']: item for item in data['seats']}

        # Mandatory Owner rule (a): positive gone exact workspace with retained .analyst -> CLOSED (never OWED)
        self.assertEqual(by_seat[f'analyst:{ws_gone}']['status'], 'CLOSED')
        self.assertEqual(by_seat[f'analyst:{ws_gone}']['reason'], 'workspace_gone')
        self.assertIsNone(by_seat[f'analyst:{ws_gone}']['command'])

        # Finding 6: same-runtime positively ended Run WITH retained tab -> CLOSED (never HELD), handle preserved!
        self.assertEqual(by_seat[f'analyst:{ws_ended_tab}']['status'], 'CLOSED')
        self.assertEqual(by_seat[f'analyst:{ws_ended_tab}']['reason'], 'run_ended_with_retained_tab')
        self.assertEqual(by_seat[f'analyst:{ws_ended_tab}']['handles'], ['term_an-end'])
        self.assertIsNone(by_seat[f'analyst:{ws_ended_tab}']['next_step'])
        self.assertIsNone(by_seat[f'analyst:{ws_ended_tab}']['command'])

        # Mandatory Owner rule (b) + Finding 6: present exact workspace + Lab lineage + live Run + no tab -> OWED
        self.assertEqual(by_seat[f'analyst:{ws_owed}']['status'], 'OWED')
        self.assertIsNone(by_seat[f'analyst:{ws_owed}']['command'])
        self.assertIn('Director attention', by_seat[f'analyst:{ws_owed}']['next_step'])
        self.assertIn('.analyst', by_seat[f'analyst:{ws_owed}']['next_step'])

        # The exact Analyst pane has no launch-settings observation in this fixture.
        self.assertEqual(by_seat[f'analyst:{ws_back}']['status'], 'UNKNOWN')
        self.assertEqual(by_seat[f'analyst:{ws_back}']['handle'], 'term_an-back')

        # Finding 5: reparented workspace -> UNKNOWN (not OWED)
        self.assertEqual(by_seat[f'analyst:{ws_reparent}']['status'], 'UNKNOWN')
        self.assertEqual(by_seat[f'analyst:{ws_reparent}']['reason'], 'lab_lineage_mismatch')

        # Finding 5: conflicting worktreeInstanceId on matching handle/incarnation -> UNKNOWN (not BACK)
        self.assertEqual(by_seat[f'analyst:{ws_bad_inst}']['status'], 'UNKNOWN')
        self.assertEqual(by_seat[f'analyst:{ws_bad_inst}']['reason'], 'terminal_workspace_instance_mismatch')

        # Finding 1: run_generation mismatch -> UNKNOWN (not OWED)
        self.assertEqual(by_seat[f'analyst:{ws_bad_gen}']['status'], 'UNKNOWN')
        self.assertEqual(by_seat[f'analyst:{ws_bad_gen}']['reason'], 'run_generation_mismatch')

        # Finding 7: open unmatched Lab folder objective without .analyst -> UNKNOWN (not dropped!)
        orphan = by_seat[f'analyst:objective:folder-{ANALYST_REPO_ID}:analyst-orphan-99']
        self.assertEqual(orphan['status'], 'UNKNOWN')
        self.assertEqual(orphan['reason'], 'unmatched_lab_objective')
        self.assertIsNone(orphan['command'])

        # Strictly read-only: no .analyst files or native writes touched.
        self.assertEqual(_tree_snapshot(self.analyst_root), before_analysts)
        self.assertTrue(all(kind == 'observe' for _, kind, _ in transport.calls))

    def _write_analyst_with_verified_claude_launch(self, *, handle, repo, task, run_id, **kwargs):
        session = f'7af88011-773e-4156-81aa-{int(run_id[-3:]):012d}'
        projection = {'status_task': task, 'status_nonce': session.replace('-', '')}
        _, rec = _write_real_analyst(self.analyst_root, handle=handle, repo=repo, task=task,
                                     run_id=run_id, projection=projection, **kwargs)
        settings = roles.statusline_settings(dict(projection, project=repo), topic=rec['topic'])
        settings['permissions'] = {'deny': ['mcp__om-browser']}
        self.claude_launches.return_value[handle] = {
            'argv': ['claude', '--settings', json.dumps(settings), '--session-id', session],
            'session': session, 'scope': ['none'],
        }
        return rec

    def test_analyst_duplicates_require_live_analyst_receipts(self):
        ws_inst = '12121212-1111-4111-8111-111111111111'
        rec = self._write_analyst_with_verified_claude_launch(
            ws_inst=ws_inst, repo='os', task='seat-plan', handle='term_analyst',
            inc='inc-analyst', run_id='run_analyst001', obj_id='analyst-seat-1')

        def tab(handle, inc, title):
            return dict(_term(handle, inc, ANALYST_ROOT, worktree_id=rec['workspace_id'],
                              worktree_instance_id=ws_inst), title=title)

        terminals = [
            tab('term_analyst', 'inc-analyst', 'Analyst │ Seat plan'),
            tab('term_design1', 'inc-design1', 'Designer │ Layout'),
            tab('term_design2', 'inc-design2', 'Designer │ Review layout'),
            tab('term_scout', 'inc-scout', 'Scout (deep) │ Inspect'),
            tab('term_builder', 'inc-builder', 'Builder (fast) │ Implement'),
            tab('term_unproved', 'inc-unproved', 'Analyst │ Seat plan'),
        ]
        runs = {'run_analyst001': _run_reply('run_analyst001', 'term_analyst')}
        worktrees = [_lab_root_wt(), _lab_child_wt(ws_inst)]
        namespace = f'folder-{ANALYST_REPO_ID}'
        state_home = self.tmp / 'pod-state'
        objectives = {'schema': 'pod-objectives/v1', 'objectives': []}

        def add_objective(record):
            _write_pod_folder_log(state_home, namespace, record['objective'], worktree=ANALYST_ROOT,
                                  run_id=record['run'], ws_id=record['workspace_id'],
                                  ws_inst=record['workspace_instance_id'])
            objectives['objectives'].append(_pod_row(record['objective'], namespace, ANALYST_ROOT,
                                                     record['run'], branch=None))

        def report():
            transport = MockTransport(terminals=terminals, worktrees=worktrees, runs=runs,
                                      objectives_payload=objectives)
            with patch.dict(os.environ, {'POD_STATE_HOME': str(state_home)}):
                _, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
            return {seat['seat']: seat for seat in json.loads(out)['seats']}

        add_objective(rec)
        seat_id = f'analyst:{ws_inst}'
        single = report()[seat_id]
        self.assertEqual(single['status'], 'BACK')
        self.assertEqual(single['handles'], ['term_analyst'])
        self.assertEqual(single['siblings'], [])
        self.assertEqual(single['launch_settings'], 'verified')

        second = self._write_analyst_with_verified_claude_launch(
            ws_inst=ws_inst, repo='os', task='seat-plan', handle='term_second',
            inc='inc-second', run_id='run_analyst002', obj_id='analyst-seat-2')
        add_objective(second)
        terminals.append(tab('term_second', 'inc-second', 'Seat plan'))
        runs['run_analyst002'] = _run_reply('run_analyst002', 'term_second')
        rows = report()
        self.assertEqual(set(rows), {seat_id})
        duplicate = rows[seat_id]
        self.assertEqual(duplicate['status'], 'DUPLICATE')
        self.assertCountEqual(duplicate['handles'], ['term_analyst', 'term_second'])
        self.assertCountEqual(duplicate['siblings'], ['term_analyst', 'term_second'])
        self.assertIsNone(duplicate['winner'])

        terminals[-1]['connected'] = False
        conflict = report()[seat_id]
        self.assertEqual(conflict['status'], 'UNKNOWN')
        self.assertEqual(conflict['reason'], 'conflicting_analyst_records')

    def test_analyst_duplicates_across_workspaces_are_scoped_to_the_same_plan(self):
        terminals, runs, worktrees = [], {}, [_lab_root_wt()]
        for number, task in enumerate(('seat-plan', 'seat-plan', 'other-plan'), 1):
            instance = f'12121212-1111-4111-8111-{number:012d}'
            handle, inc, run = f'term_analyst{number}', f'inc-analyst{number}', f'run_analyst00{number}'
            record = self._write_analyst_with_verified_claude_launch(
                ws_inst=instance, repo='os', task=task, handle=handle, inc=inc,
                run_id=run, obj_id=f'analyst-seat-{number}')
            terminals.append(_term(handle, inc, ANALYST_ROOT, worktree_id=record['workspace_id'],
                                   worktree_instance_id=instance))
            runs[run] = _run_reply(run, handle)
            worktrees.append(_lab_child_wt(instance))

        transport = MockTransport(terminals=terminals, worktrees=worktrees, runs=runs)
        rc, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        self.assertEqual(rc, 0)
        by_run = {seat['run']: seat for seat in json.loads(out)['seats']}
        for run in ('run_analyst001', 'run_analyst002'):
            self.assertEqual(by_run[run]['status'], 'DUPLICATE')
            self.assertCountEqual(by_run[run]['siblings'], ['term_analyst1', 'term_analyst2'])
        self.assertEqual(by_run['run_analyst003']['status'], 'BACK')

    def test_finding8_pod_state_home_binding_and_read_cleanup_unknown_halts_native_reads(self):
        # 8a. Configured POD_STATE_HOME is preserved through Native.pod_objectives (not dropped to empty default).
        custom_pod_state = self.tmp / 'custom-pod-state'
        custom_pod_state.mkdir()
        seen_pod_envs = []

        def pod_runner(argv, env, kwargs):
            seen_pod_envs.append(dict(env))
            # Only return the open folder objective when POD_STATE_HOME matches the configured store.
            if env.get('POD_STATE_HOME') == str(custom_pod_state):
                return 0, json.dumps({
                    'schema': 'pod-objectives/v1',
                    'objectives': [_pod_row('analyst-store-1', f'folder-{ANALYST_REPO_ID}', ANALYST_ROOT,
                                            'run_store00001', branch=None)],
                }).encode(), b''
            return 0, b'{"schema":"pod-objectives/v1","objectives":[]}', b''

        transport = MockTransport(terminals=[], worktrees=[], pod_runner=pod_runner)
        with patch.dict(os.environ, {'POD_STATE_HOME': str(custom_pod_state)}, clear=False):
            rc, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        self.assertEqual(rc, 1)
        self.assertEqual(seen_pod_envs[0].get('POD_STATE_HOME'), str(custom_pod_state))
        seats = {s['seat']: s for s in json.loads(out)['seats']}
        self.assertEqual(seats[f'analyst:objective:folder-{ANALYST_REPO_ID}:analyst-store-1']['status'], 'UNKNOWN')

        # 8b. ReadCleanupUnknown from pod_objectives MUST halt all subsequent native Run reads!
        _start_real_role(self.store, 'director', 'os',
                         handle='term_dir-h', inc='inc-dh', run_id='run_halt000001')

        def raise_cleanup(argv, env, kwargs):
            if any(str(w).endswith('/pod') or w == 'pod' for w in argv):
                raise hb.ReadCleanupUnknown('om-observe-deadbeef0001')
            return None

        t_halt = MockTransport(terminals=[], worktrees=[], on_call=raise_cleanup)
        rc_h, out_h, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=t_halt)
        self.assertEqual(rc_h, 1)
        data_h = json.loads(out_h)
        self.assertFalse(data_h['complete'])
        self.assertIsNone(data_h['runtime'])
        self.assertEqual(data_h['sources']['pod']['code'], 'read_cleanup_unknown')
        self.assertEqual(data_h['seats'][0]['status'], 'UNKNOWN')
        self.assertEqual(data_h['seats'][0]['reason'], 'read_cleanup_unknown')
        # Zero run-show or worker-list calls executed after pod_objectives raised ReadCleanupUnknown!
        self.assertFalse(any(argv[1:3] == ['orchestration', 'run-show'] for argv, _, _ in t_halt.calls))
        self.assertFalse(any(argv[1:3] == ['orchestration', 'worker-list'] for argv, _, _ in t_halt.calls))

        # 8c. ReadCleanupUnknown on terminal_inventory_snapshot halts worktree list and pod_objectives too!
        def raise_term_cleanup(argv, env, kwargs):
            if argv[1:3] == ['terminal', 'list']:
                raise hb.ReadCleanupUnknown('om-observe-deadbeef0002')
            return None

        t_halt2 = MockTransport(on_call=raise_term_cleanup)
        rc_h2, out_h2, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=t_halt2)
        self.assertEqual(rc_h2, 1)
        data_h2 = json.loads(out_h2)
        self.assertEqual(data_h2['sources']['terminals']['code'], 'read_cleanup_unknown')
        self.assertEqual(data_h2['sources']['worktrees']['code'], 'read_cleanup_unknown')
        self.assertEqual(data_h2['sources']['pod']['code'], 'read_cleanup_unknown')
        self.assertEqual(len(t_halt2.calls), 1)

    def test_xdg_state_home_invalid_pod_state_and_additional_conflict_edges(self):
        # XDG_STATE_HOME is preserved (not rewritten to default) when POD_STATE_HOME is absent.
        custom_xdg = self.tmp / 'custom-xdg'
        custom_xdg.mkdir()
        seen_envs = []

        def xdg_pod_runner(argv, env, kwargs):
            seen_envs.append(dict(env))
            if env.get('XDG_STATE_HOME') == str(custom_xdg):
                return 0, json.dumps({
                    'schema': 'pod-objectives/v1',
                    'objectives': [_pod_row('issue-xdg', 'j3w1/os',
                                            '/home/j3w1/worktrees/os/xdg-task', 'run_xdg0000001')],
                }).encode(), b''
            return 0, b'{"schema":"pod-objectives/v1","objectives":[]}', b''

        t_xdg = MockTransport(terminals=[], worktrees=[], runs={}, pod_runner=xdg_pod_runner)
        env_xdg = {k: v for k, v in os.environ.items() if k != 'POD_STATE_HOME'}
        env_xdg['XDG_STATE_HOME'] = str(custom_xdg)
        with patch.dict(os.environ, env_xdg, clear=True):
            rc, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=t_xdg)
        self.assertEqual(rc, 0)
        self.assertEqual(seen_envs[0].get('XDG_STATE_HOME'), str(custom_xdg))
        # Coordinator whose Run positively ended (run_not_found in same runtime) -> CLOSED, command=None.
        seat = json.loads(out)['seats'][0]
        self.assertEqual(seat['seat'], 'coordinator:j3w1/os:issue-xdg')
        self.assertEqual(seat['status'], 'CLOSED')
        self.assertEqual(seat['reason'], 'run_not_found')
        self.assertIsNone(seat['command'])

        # Invalid relative POD_STATE_HOME -> pod source fails closed without substituting default store.
        t_bad = MockTransport(terminals=[], worktrees=[])
        with patch.dict(os.environ, {'POD_STATE_HOME': 'relative/bad-store'}, clear=False):
            rc_b, out_b, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=t_bad)
        self.assertEqual(rc_b, 1)
        data_b = json.loads(out_b)
        self.assertFalse(data_b['sources']['pod']['ok'])
        self.assertEqual(data_b['sources']['pod']['code'], 'pod_state_home_invalid')

        # Missing legacy/generation, legacy=1, archived Analyst, Analyst pane conflict, and Pod objective mismatch.
        _start_real_role(self.store, 'lead', 'os',
                         handle='term_ld-1', inc='inc-ld-1', run_id='run_leg0000001',
                         session_obs={'source': 'claude_status'})
        _start_real_role(self.store, 'lead', 'pod',
                         handle='term_lp-1', inc='inc-lp-1', run_id='run_gen0000001',
                         session_obs={'source': 'claude_status'})
        ws_arch = 'aaaaaaaa-1111-4111-8111-111111111111'
        ws_pane = 'bbbbbbbb-2222-4222-8222-222222222222'
        ws_podm = 'cccccccc-3333-4333-8333-333333333333'
        _write_real_analyst(self.analyst_root, ws_inst=ws_arch, repo='os', task='arch-ws',
                            handle='term_an-ar', inc='inc-ar1', run_id='run_anar000001', obj_id='analyst-ar-1')
        _, rec_pane = _write_real_analyst(self.analyst_root, ws_inst=ws_pane, repo='os', task='pane-ws',
                                          handle='term_an-pn', inc='inc-pn1', run_id='run_anpn000001', obj_id='analyst-pn-2',
                                          tab_id='tab-expected', leaf_id='leaf-expected')
        _write_real_analyst(self.analyst_root, ws_inst=ws_podm, repo='os', task='podm-ws',
                            handle='term_an-pm', inc='inc-pm1', run_id='run_anpm000001', obj_id='analyst-pm-3')

        t_edges = MockTransport(
            terminals=[
                _term('term_an-pn', 'inc-pn1', ANALYST_ROOT, worktree_id=rec_pane['workspace_id'],
                      worktree_instance_id=ws_pane, tab_id='tab-other', leaf_id='leaf-other'),
            ],
            worktrees=[
                _lab_root_wt(),
                _lab_child_wt(ws_arch, is_archived=True),
                _lab_child_wt(ws_pane),
                _lab_child_wt(ws_podm),
            ],
            runs={
                'run_leg0000001': _run_reply('run_leg0000001', None, legacy=1),
                'run_gen0000001': _run_reply('run_gen0000001', None, omit_gen=True),
                'run_anar000001': _run_reply('run_anar000001', None, gen=1),
                'run_anpn000001': _run_reply('run_anpn000001', 'term_an-pn', gen=1),
                'run_anpm000001': _run_reply('run_anpm000001', None, gen=1),
            },
            objectives_payload={
                'schema': 'pod-objectives/v1',
                'objectives': [
                    _pod_row('analyst-pm-3', f'folder-{ANALYST_REPO_ID}', ANALYST_ROOT, 'run_different1', branch=None),
                ],
            },
        )
        rc_e, out_e, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=t_edges)
        self.assertEqual(rc_e, 1)
        by_seat = {s['seat']: s for s in json.loads(out_e)['seats']}
        self.assertEqual(by_seat['lead:os']['status'], 'UNKNOWN')
        self.assertEqual(by_seat['lead:os']['reason'], 'run_legacy')
        self.assertEqual(by_seat['lead:pod']['status'], 'UNKNOWN')
        self.assertEqual(by_seat['lead:pod']['reason'], 'run_generation_missing')
        self.assertEqual(by_seat[f'analyst:{ws_arch}']['status'], 'CLOSED')
        self.assertEqual(by_seat[f'analyst:{ws_arch}']['reason'], 'workspace_archived')
        self.assertEqual(by_seat[f'analyst:{ws_pane}']['status'], 'UNKNOWN')
        self.assertEqual(by_seat[f'analyst:{ws_pane}']['reason'], 'terminal_pane_mismatch')
        self.assertEqual(by_seat[f'analyst:{ws_podm}']['status'], 'UNKNOWN')
        self.assertEqual(by_seat[f'analyst:{ws_podm}']['reason'], 'analyst_pod_objective_mismatch')

    def test_non_root_cli_refused_before_reads(self):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(os, 'geteuid', return_value=1000), \
             patch.object(sr, 'build_report', side_effect=AssertionError('must not read')), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.run(['tasks', 'roles', 'report', '--json'])
        self.assertEqual(rc, 3)
        self.assertEqual(out.getvalue(), '')
        self.assertIn('sudo omctl tasks roles report --json', err.getvalue())

    def test_a5_1_conflicting_run_holder_precedes_duplicate_for_roles_and_analysts(self):
        # Real standing Director & leads from public lifecycle('start') writer, plus real Analyst receipt.
        _start_real_role(self.store, 'director', 'os',
                         handle='term_dir-rec', inc='inc-dir-rec', run_id='run_dirdup0001')
        _start_real_role(self.store, 'lead', 'pod',
                         handle='term_lp-park', inc='inc-lp-park', run_id='run_lppark0001')
        roles.RoleRecords(self.store).change('lead', 'pod', lambda r: r.__setitem__('state', 'parked'))
        _start_real_role(self.store, 'lead', 'theme',
                         handle='term_lth-end', inc='inc-lth-end', run_id='run_lthend0001')
        _start_real_role(self.store, 'lead', 'demo-app',
                         handle='term_lap-ok', inc='inc-lap-ok', run_id='run_lcmok00001')

        ws_an = '12121212-1111-4111-8111-111111111111'
        _, rec_an = _write_real_analyst(self.analyst_root, ws_inst=ws_an, repo='os', task='dup-holder',
                                        handle='term_an-rec', inc='inc-an-rec', run_id='run_andup00001',
                                        obj_id='analyst-dup-1')
        transport = MockTransport(
            terminals=[
                # Director: 2 connected agent tabs + foreign Run holder -> UNKNOWN run_holder_mismatch (NOT DUPLICATE).
                _term('term_dir-rec', 'inc-dir-rec', '/home/j3w1/worktrees/os/director'),
                _term('term_dir-sib', 'inc-dir-sib', '/home/j3w1/worktrees/os/director'),
                # Parked lead: 2 connected agent tabs -> parked DUPLICATE branch preserved.
                _term('term_lp-1', 'inc-lp-1', '/home/j3w1/worktrees/pod/lead'),
                _term('term_lp-2', 'inc-lp-2', '/home/j3w1/worktrees/pod/lead'),
                # Ended-Run lead: 2 connected agent tabs -> ended-Run DUPLICATE branch preserved.
                _term('term_lth-1', 'inc-lth-1', '/home/j3w1/worktrees/theme/lead'),
                _term('term_lth-2', 'inc-lth-2', '/home/j3w1/worktrees/theme/lead'),
                # Legitimate live-Run duplicate with matching holder -> DUPLICATE duplicate_with_winner.
                _term('term_lap-ok', 'inc-lap-ok', '/home/j3w1/worktrees/demo-app/lead'),
                _term('term_lap-sib', 'inc-lap-sib', '/home/j3w1/worktrees/demo-app/lead'),
                # Analyst: 2 connected agent tabs in exact Lab workspace + foreign Run holder -> UNKNOWN.
                _term('term_an-rec', 'inc-an-rec', ANALYST_ROOT, worktree_id=rec_an['workspace_id'],
                      worktree_instance_id=ws_an),
                _term('term_an-sib', 'inc-an-sib', ANALYST_ROOT, worktree_id=rec_an['workspace_id'],
                      worktree_instance_id=ws_an),
            ],
            worktrees=[_lab_root_wt(), _lab_child_wt(ws_an)],
            runs={
                'run_dirdup0001': _run_reply('run_dirdup0001', 'term_foreign-1'),
                'run_lthend0001': _run_reply('run_lthend0001', None, status='completed'),
                'run_lcmok00001': _run_reply('run_lcmok00001', 'term_lap-ok'),
                'run_andup00001': _run_reply('run_andup00001', 'term_foreign-2', gen=1),
            },
        )
        rc, out, err = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        self.assertEqual(rc, 1)
        self.assertEqual(err, '')
        by_seat = {s['seat']: s for s in json.loads(out)['seats']}

        self.assertEqual(by_seat['director']['status'], 'UNKNOWN')
        self.assertEqual(by_seat['director']['reason'], 'run_holder_mismatch')
        self.assertEqual(by_seat['director']['run_holder'], 'term_foreign-1')
        self.assertEqual(by_seat['director']['handles'], ['term_dir-rec', 'term_dir-sib'])

        self.assertEqual(by_seat[f'analyst:{ws_an}']['status'], 'UNKNOWN')
        self.assertEqual(by_seat[f'analyst:{ws_an}']['reason'], 'run_holder_mismatch')
        self.assertEqual(by_seat[f'analyst:{ws_an}']['run_holder'], 'term_foreign-2')
        self.assertEqual(by_seat[f'analyst:{ws_an}']['handles'], ['term_an-rec', 'term_an-sib'])

        self.assertEqual(by_seat['lead:pod']['status'], 'DUPLICATE')
        self.assertEqual(by_seat['lead:pod']['reason'], 'unexpected_tabs_in_parked_role')
        self.assertEqual(by_seat['lead:theme']['status'], 'DUPLICATE')
        self.assertEqual(by_seat['lead:theme']['reason'], 'run_ended')
        self.assertEqual(by_seat['lead:demo-app']['status'], 'DUPLICATE')
        self.assertEqual(by_seat['lead:demo-app']['reason'], 'duplicate_with_winner')
        self.assertEqual(by_seat['lead:demo-app']['winner'], 'term_lap-ok')

    def test_a5_2_worker_subtraction_requires_exact_worktree_and_endpoint_incarnation(self):
        wt_a = '/home/j3w1/worktrees/os/coord-inc'
        wt_a_id = f'repo-dev::{wt_a}'
        objectives = {'schema': 'pod-objectives/v1', 'objectives': [
            _pod_row('issue-inc', 'j3w1/os', wt_a, 'run_cinc000001'),
        ]}
        wts = [_git_wt('repo-dev', wt_a, '11111111-1111-4111-8111-111111111111')]

        def run_case(terminals, worker_res):
            worker_page = (0, _envelope({
                'workers': [{
                    'runId': 'run_cinc000001', 'terminalState': 'active', 'dispatchStatus': 'running',
                    'agentTerminalHandle': 'term_only-1', 'resource': worker_res,
                }],
                'scope': {'source': 'all'},
                'page': {'limit': 100, 'total': 1, 'hasMore': False, 'nextCursor': None},
            }, rt=RT1), b'')
            tr = MockTransport(
                terminals=terminals, worktrees=wts,
                runs={'run_cinc000001': _run_reply('run_cinc000001', None)},
                worker_pages=[worker_page], objectives_payload=objectives,
            )
            rc, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=tr)
            self.assertEqual(rc, 1)
            seat = json.loads(out)['seats'][0]
            self.assertEqual(seat['status'], 'UNKNOWN')
            self.assertEqual(seat['reason'], 'coordinator_association_unproved')
            self.assertIsNone(seat['winner'])
            self.assertIsNone(seat['command'])
            return seat

        # Previous endpointIncarnation for the coordinator's only handle -> MUST retain handle (not subtract).
        seat_prev = run_case(
            [_term('term_only-1', 'inc-new', wt_a, agent='gemini', worktree_id=wt_a_id, pty_id='pty-new')],
            {'terminalHandle': 'term_only-1', 'worktreeId': wt_a_id, 'endpointId': RT1,
             'endpointIncarnation': 'pty-old:inc-old'},
        )
        self.assertEqual(seat_prev['handles'], ['term_only-1'])

        # Same incarnationId but different ptyId -> MUST retain handle.
        seat_pty = run_case(
            [_term('term_only-1', 'inc-same', wt_a, agent='gemini', worktree_id=wt_a_id, pty_id='pty-new')],
            {'terminalHandle': 'term_only-1', 'worktreeId': wt_a_id, 'endpointId': RT1,
             'endpointIncarnation': 'pty-old:inc-same'},
        )
        self.assertEqual(seat_pty['handles'], ['term_only-1'])

        # Missing endpointIncarnation or missing worktreeId -> MUST retain handle.
        seat_no_inc = run_case(
            [_term('term_only-1', 'inc-1', wt_a, agent='gemini', worktree_id=wt_a_id)],
            {'terminalHandle': 'term_only-1', 'worktreeId': wt_a_id, 'endpointId': RT1},
        )
        self.assertEqual(seat_no_inc['handles'], ['term_only-1'])

        seat_no_wt = run_case(
            [_term('term_only-1', 'inc-1', wt_a, agent='gemini', worktree_id=wt_a_id)],
            {'terminalHandle': 'term_only-1', 'endpointId': RT1, 'endpointIncarnation': 'inc-1'},
        )
        self.assertEqual(seat_no_wt['handles'], ['term_only-1'])

        # Exact handle + worktreeId + endpointIncarnation (without ptyId and with ptyId) -> subtracted, still UNKNOWN.
        seat_bare_ok = run_case(
            [_term('term_only-1', 'inc-1', wt_a, agent='gemini', worktree_id=wt_a_id)],
            {'terminalHandle': 'term_only-1', 'worktreeId': wt_a_id, 'endpointId': RT1,
             'endpointIncarnation': 'inc-1'},
        )
        self.assertEqual(seat_bare_ok['handles'], [])

        seat_pty_ok = run_case(
            [_term('term_only-1', 'inc-1', wt_a, agent='gemini', worktree_id=wt_a_id, pty_id='pty-1')],
            {'terminalHandle': 'term_only-1', 'worktreeId': wt_a_id, 'endpointId': RT1,
             'endpointIncarnation': 'pty-1:inc-1'},
        )
        self.assertEqual(seat_pty_ok['handles'], [])

    def test_a5_3_ended_analyst_run_checks_exact_retained_pane_before_attributing_tab(self):
        ws_bad_inc = '21212121-1111-4111-8111-111111111111'
        ws_bad_tab = '22222222-1111-4111-8111-111111111111'
        ws_other_h = '23232323-1111-4111-8111-111111111111'
        ws_exact = '24242424-1111-4111-8111-111111111111'
        _, r_inc = _write_real_analyst(self.analyst_root, ws_inst=ws_bad_inc, repo='os', task='end-inc',
                                       handle='term_end-inc', inc='inc-orig', run_id='run_endinc0001', obj_id='analyst-ei-1')
        _, r_tab = _write_real_analyst(self.analyst_root, ws_inst=ws_bad_tab, repo='os', task='end-tab',
                                       handle='term_end-tab', inc='inc-tab1', run_id='run_endtab0001', obj_id='analyst-et-2',
                                       tab_id='tab-orig', leaf_id='leaf-orig')
        _, r_oth = _write_real_analyst(self.analyst_root, ws_inst=ws_other_h, repo='os', task='end-oth',
                                       handle='term_end-rec', inc='inc-oth1', run_id='run_endoth0001', obj_id='analyst-eo-3')
        _, r_ex = _write_real_analyst(self.analyst_root, ws_inst=ws_exact, repo='os', task='end-exact',
                                      handle='term_end-ex', inc='inc-ex1', run_id='run_endex00001', obj_id='analyst-ee-4',
                                      tab_id='tab-ex', leaf_id='leaf-ex')

        # All four Runs return same-runtime run_not_found (positively ended).
        transport = MockTransport(
            terminals=[
                # Recorded handle with conflicting incarnation -> UNKNOWN incarnation_conflict (not CLOSED retained tab).
                _term('term_end-inc', 'inc-DIFFERENT', ANALYST_ROOT, worktree_id=r_inc['workspace_id'],
                      worktree_instance_id=ws_bad_inc),
                # Recorded handle with conflicting tabId -> UNKNOWN terminal_pane_mismatch (not CLOSED retained tab).
                _term('term_end-tab', 'inc-tab1', ANALYST_ROOT, worktree_id=r_tab['workspace_id'],
                      worktree_instance_id=ws_bad_tab, tab_id='tab-OTHER', leaf_id='leaf-orig'),
                # Different handle in exact Lab workspace while recorded handle is gone -> CLOSED run_ended, handles=[].
                _term('term_unrecorded', 'inc-unrec', ANALYST_ROOT, worktree_id=r_oth['workspace_id'],
                      worktree_instance_id=ws_other_h),
                # Exact recorded pane -> CLOSED run_ended_with_retained_tab with handle preserved.
                _term('term_end-ex', 'inc-ex1', ANALYST_ROOT, worktree_id=r_ex['workspace_id'],
                      worktree_instance_id=ws_exact, tab_id='tab-ex', leaf_id='leaf-ex'),
            ],
            worktrees=[
                _lab_root_wt(),
                _lab_child_wt(ws_bad_inc), _lab_child_wt(ws_bad_tab),
                _lab_child_wt(ws_other_h), _lab_child_wt(ws_exact),
            ],
            runs={},
        )
        before = _tree_snapshot(self.analyst_root)
        rc, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertFalse(data['complete'])
        by_seat = {s['seat']: s for s in data['seats']}

        self.assertEqual(by_seat[f'analyst:{ws_bad_inc}']['status'], 'UNKNOWN')
        self.assertEqual(by_seat[f'analyst:{ws_bad_inc}']['reason'], 'incarnation_conflict')

        self.assertEqual(by_seat[f'analyst:{ws_bad_tab}']['status'], 'UNKNOWN')
        self.assertEqual(by_seat[f'analyst:{ws_bad_tab}']['reason'], 'terminal_pane_mismatch')

        self.assertEqual(by_seat[f'analyst:{ws_other_h}']['status'], 'CLOSED')
        self.assertEqual(by_seat[f'analyst:{ws_other_h}']['reason'], 'run_ended')
        self.assertEqual(by_seat[f'analyst:{ws_other_h}']['handles'], [])
        self.assertIsNone(by_seat[f'analyst:{ws_other_h}']['detail'])

        self.assertEqual(by_seat[f'analyst:{ws_exact}']['status'], 'CLOSED')
        self.assertEqual(by_seat[f'analyst:{ws_exact}']['reason'], 'run_ended_with_retained_tab')
        self.assertEqual(by_seat[f'analyst:{ws_exact}']['handles'], ['term_end-ex'])

        self.assertEqual(_tree_snapshot(self.analyst_root), before)

    def test_a5_4_scoped_pod_folder_binding_sibling_and_unrelated_namespace(self):
        ws_valid = '31313131-1111-4111-8111-111111111111'
        ws_sibling = '32323232-2222-4222-8222-222222222222'
        ws_gone = '33333333-3333-4333-8333-333333333333'
        folder_ns = f'folder-{ANALYST_REPO_ID}'
        _, rec_valid = _write_real_analyst(self.analyst_root, ws_inst=ws_valid, repo='os', task='scoped-owed',
                                           handle='term_sc-1', inc='inc-sc-1', run_id='run_scoped0001',
                                           obj_id='analyst-shared-obj')
        _write_real_analyst(self.analyst_root, ws_inst=ws_gone, repo='os', task='scoped-closed',
                            handle='term_sc-2', inc='inc-sc-2', run_id='run_scgone0001', obj_id='analyst-gone-obj')

        # 4a. Matching persisted Pod binding in configured POD_STATE_HOME -> exact OWED + CLOSED (exit 0, complete=True).
        store_ok = self.tmp / 'pod-store-ok'
        _write_pod_folder_log(store_ok, folder_ns, 'analyst-shared-obj', worktree=ANALYST_ROOT,
                              run_id='run_scoped0001', ws_id=rec_valid['workspace_id'], ws_inst=ws_valid)
        t_ok = MockTransport(
            terminals=[],
            worktrees=[_lab_root_wt(), _lab_child_wt(ws_valid)],
            runs={'run_scoped0001': _run_reply('run_scoped0001', None, gen=1),
                  'run_scgone0001': _run_reply('run_scgone0001', None, gen=1)},
            objectives_payload={'schema': 'pod-objectives/v1', 'objectives': [
                _pod_row('analyst-shared-obj', folder_ns, ANALYST_ROOT, 'run_scoped0001', branch=None),
            ]},
        )
        before_a = _tree_snapshot(self.analyst_root)
        before_p = _tree_snapshot(store_ok)
        with patch.dict(os.environ, {'POD_STATE_HOME': str(store_ok)}, clear=False):
            rc_ok, out_ok, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=t_ok)
        self.assertEqual(rc_ok, 0)
        data_ok = json.loads(out_ok)
        self.assertTrue(data_ok['complete'])
        seats_ok = {s['seat']: s for s in data_ok['seats']}
        self.assertEqual(seats_ok[f'analyst:{ws_valid}']['status'], 'OWED')
        self.assertEqual(seats_ok[f'analyst:{ws_gone}']['status'], 'CLOSED')
        self.assertEqual(seats_ok[f'analyst:{ws_gone}']['reason'], 'workspace_gone')
        self.assertEqual(_tree_snapshot(self.analyst_root), before_a)
        self.assertEqual(_tree_snapshot(store_ok), before_p)

        # 4b. Two unrelated folder namespaces share the objective ID with each other and the exact receipt.
        unrelated = [
            ('aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee', ws_sibling, 'run_other00001'),
            ('bbbbbbbb-cccc-4ddd-8eee-ffffffffffff', ws_gone, 'run_other00002'),
        ]
        objectives = list(t_ok.objectives_payload['objectives'])
        for repo_id, instance, run in unrelated:
            path = str(self.tmp / repo_id)
            namespace = f'folder-{repo_id}'
            _write_pod_folder_log(store_ok, namespace, 'analyst-shared-obj', worktree=path, run_id=run,
                                  ws_id=f'{repo_id}::{path}::workspace:{instance}', ws_inst=instance)
            objectives.append(_pod_row('analyst-shared-obj', namespace, path, run, branch=None))
        t_ns = MockTransport(worktrees=t_ok.worktrees, runs=t_ok.runs,
                             objectives_payload={'schema': 'pod-objectives/v1', 'objectives': objectives})
        with patch.dict(os.environ, {'POD_STATE_HOME': str(store_ok)}, clear=False):
            rc_ns, out_ns, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=t_ns)
        self.assertEqual(rc_ns, 1)
        rows_ns = json.loads(out_ns)['seats']
        seats_ns = {s['seat']: s for s in rows_ns}
        self.assertEqual(len(seats_ns), len(rows_ns))
        self.assertEqual(seats_ns[f'analyst:{ws_valid}']['status'], 'OWED')
        self.assertEqual(seats_ns[f'analyst:{ws_gone}']['status'], 'CLOSED')
        for repo_id, _, run in unrelated:
            seat = seats_ns[f'analyst:objective:folder-{repo_id}:analyst-shared-obj']
            self.assertEqual(seat['status'], 'UNKNOWN')
            self.assertEqual(seat['reason'], 'unmatched_lab_objective')
            self.assertEqual(seat['label'], 'analyst analyst-shared-obj')
            self.assertEqual(seat['run'], run)

        # 4c. Second configured store binds same namespace, objective, Run & shared path to SIBLING Lab workspace:
        # old receipt becomes UNKNOWN (not OWED) AND sibling objective emits UNKNOWN unmatched_lab_objective!
        store_sib = self.tmp / 'pod-store-sibling'
        sib_ws_id = f'{ANALYST_REPO_ID}::{ANALYST_ROOT}::workspace:{ws_sibling}'
        _write_pod_folder_log(store_sib, folder_ns, 'analyst-shared-obj', worktree=ANALYST_ROOT,
                              run_id='run_scoped0001', ws_id=sib_ws_id, ws_inst=ws_sibling)
        with patch.dict(os.environ, {'POD_STATE_HOME': str(store_sib)}, clear=False):
            rc_sib, out_sib, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=t_ok)
        self.assertEqual(rc_sib, 1)
        data_sib = json.loads(out_sib)
        self.assertFalse(data_sib['complete'])
        seats_sib = {s['seat']: s for s in data_sib['seats']}
        self.assertEqual(len(seats_sib), len(data_sib['seats']))
        self.assertEqual(seats_sib[f'analyst:{ws_valid}']['status'], 'UNKNOWN')
        self.assertEqual(seats_sib[f'analyst:{ws_valid}']['reason'], 'analyst_pod_objective_mismatch')
        sibling = seats_sib[f'analyst:objective:{folder_ns}:analyst-shared-obj']
        self.assertEqual(sibling['status'], 'UNKNOWN')
        self.assertEqual(sibling['reason'], 'unmatched_lab_objective')
        self.assertEqual(sibling['workspace_instance_id'], ws_sibling)
        self.assertEqual(sibling['workspace_id'], sib_ws_id)

        # 4d. Configured XDG_STATE_HOME (without POD_STATE_HOME) resolves the same persisted binding.
        xdg_root = self.tmp / 'xdg-pod-ok'
        _write_pod_folder_log(xdg_root / 'pod', folder_ns, 'analyst-shared-obj', worktree=ANALYST_ROOT,
                              run_id='run_scoped0001', ws_id=rec_valid['workspace_id'], ws_inst=ws_valid)
        env_xdg = {k: v for k, v in os.environ.items() if k != 'POD_STATE_HOME'}
        env_xdg['XDG_STATE_HOME'] = str(xdg_root)
        with patch.dict(os.environ, env_xdg, clear=True):
            rc_x, out_x, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=t_ok)
        self.assertEqual(rc_x, 0)
        self.assertEqual({s['seat']: s for s in json.loads(out_x)['seats']}[f'analyst:{ws_valid}']['status'], 'OWED')

    def test_a5_5_real_native_owner_unit_bounded_read_timeout_and_unproved_teardown_halt(self):
        _start_real_role(self.store, 'director', 'os',
                         handle='term_dir-b', inc='inc-dir-b', run_id='run_bound00001')

        def run_with_mocked_systemd(stop_rc: int):
            seen_cmds: list[list[str]] = []

            def fake_subprocess_run(cmd, **kwargs):
                seen_cmds.append(list(cmd))
                if cmd[0] == 'systemd-run':
                    if 'terminal' in cmd and 'list' in cmd:
                        raise subprocess.TimeoutExpired(cmd, kwargs.get('timeout', 1))
                    # After proved teardown, worktree/pod return non-envelope error so report completes cleanly.
                    return SimpleNamespace(returncode=1, stdout=b'', stderr=b'')
                if cmd[:3] == ['/usr/bin/systemctl', 'stop', '--']:
                    return SimpleNamespace(returncode=stop_rc, stdout=b'', stderr=b'')
                raise AssertionError(f'Unexpected subprocess call: {cmd}')

            out, err = io.StringIO(), io.StringIO()
            real_native = pod_fam.Native('os')  # Real Native.call -> real hb.owner_unit!
            real_build = sr.build_report

            def patched_build(*, store=None, native=None, analyst_status_root=None):
                return real_build(store=store or self.store, native=native or real_native,
                                  analyst_status_root=analyst_status_root or self.analyst_root)

            with patch.object(os, 'geteuid', return_value=0), \
                 patch.object(sr, 'build_report', side_effect=patched_build), \
                 patch.object(hb.subprocess, 'run', side_effect=fake_subprocess_run), \
                 patch('om_owner_pts.resolve_properties', side_effect=lambda props, unit: list(props)), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.run(['tasks', 'roles', 'report', '--json'])
            return rc, json.loads(out.getvalue()), err.getvalue(), seen_cmds

        # 5a. Terminal-list timeout + failed exact-unit teardown -> ReadCleanupUnknown halts all later native reads!
        rc_fail, data_fail, err_fail, cmds_fail = run_with_mocked_systemd(stop_rc=1)
        self.assertEqual(rc_fail, 1)
        self.assertEqual(err_fail, '')
        self.assertFalse(data_fail['complete'])
        self.assertIsNone(data_fail['runtime'])
        self.assertEqual(data_fail['sources']['terminals']['code'], 'read_cleanup_unknown')
        self.assertEqual(data_fail['sources']['worktrees']['code'], 'read_cleanup_unknown')
        self.assertEqual(data_fail['sources']['pod']['code'], 'read_cleanup_unknown')
        self.assertEqual(data_fail['seats'][0]['status'], 'UNKNOWN')
        self.assertEqual(data_fail['seats'][0]['reason'], 'read_cleanup_unknown')
        # Exactly 2 subprocess calls: bounded systemd-run terminal list + exact-unit systemctl stop. No worktree/Pod!
        self.assertEqual(len(cmds_fail), 2)
        self.assertEqual(cmds_fail[0][0], 'systemd-run')
        unit_arg = next(a for a in cmds_fail[0] if a.startswith('--unit='))
        unit = unit_arg.split('=', 1)[1]
        self.assertTrue(any(a.startswith('--property=ExecCondition=') for a in cmds_fail[0]))
        self.assertEqual(cmds_fail[1], ['/usr/bin/systemctl', 'stop', '--', unit + '.service'])

        # 5b. Terminal-list timeout + proved exact-unit teardown -> exact unit stopped, terminal source UNKNOWN.
        rc_ok, data_ok, err_ok, cmds_ok = run_with_mocked_systemd(stop_rc=0)
        self.assertEqual(rc_ok, 1)
        self.assertEqual(err_ok, '')
        self.assertFalse(data_ok['complete'])
        self.assertFalse(data_ok['sources']['terminals']['ok'])
        self.assertEqual(data_ok['sources']['terminals']['code'], 'orca_unavailable')
        self.assertEqual(data_ok['seats'][0]['status'], 'UNKNOWN')
        self.assertEqual(data_ok['seats'][0]['reason'], 'orca_unavailable')
        unit_ok = next(a for a in cmds_ok[0] if a.startswith('--unit=')).split('=', 1)[1]
        self.assertEqual(cmds_ok[1], ['/usr/bin/systemctl', 'stop', '--', unit_ok + '.service'])

    def test_run_show_unproved_teardown_halts_pod_journal_and_later_native_reads(self):
        director_run, lead_run, analyst_run = 'run_proved0001', 'run_timeout0001', 'run_lab0001'
        director = _start_real_role(self.store, 'director', 'os',
                                    handle='term_proved', inc='inc-proved', run_id=director_run)
        _start_real_role(self.store, 'lead', 'os',
                         handle='term_timeout', inc='inc-timeout', run_id=lead_run)
        instance = '31313131-1111-4111-8111-111111111111'
        objective, namespace = 'analyst-after-timeout', f'folder-{ANALYST_REPO_ID}'
        _, analyst = _write_real_analyst(self.analyst_root, ws_inst=instance, repo='os', task='after-timeout',
                                        handle='term_lab', inc='inc-lab', run_id=analyst_run, obj_id=objective)
        store = self.tmp / '.local/state/pod'
        journal = _write_pod_folder_log(store, namespace, objective, worktree=ANALYST_ROOT, run_id=analyst_run,
                                        ws_id=analyst['workspace_id'], ws_inst=instance)
        coordinator = _pod_row('after-timeout', 'j3w1/os', '/worktrees/after-timeout', 'run_coord0001')
        transport = MockTransport(
            terminals=[_term('term_proved', 'inc-proved', director['worktree'])],
            worktrees=[_lab_root_wt(), _lab_child_wt(instance)],
            runs={director_run: _run_reply(director_run, 'term_proved'),
                  analyst_run: _run_reply(analyst_run, None)},
            objectives_payload={'schema': 'pod-objectives/v1', 'objectives': [
                _pod_row(objective, namespace, ANALYST_ROOT, analyst_run, branch=None), coordinator,
            ]},
        )
        reads = sr.om_pod_reads
        env = {key: value for key, value in os.environ.items() if key != 'XDG_STATE_HOME'}

        for stop_rc in (1, 0):
            with self.subTest(stop_rc=stop_rc):
                commands = []
                interrupted_unit = None

                def systemd(cmd, **kwargs):
                    nonlocal interrupted_unit
                    commands.append(cmd)
                    if cmd[:3] == ['/usr/bin/systemctl', 'stop', '--']:
                        self.assertEqual(cmd[3:], [interrupted_unit + '.service'])
                        return SimpleNamespace(returncode=stop_rc, stdout=b'', stderr=b'')
                    self.assertEqual(cmd[0], 'systemd-run')
                    unit = next(arg.removeprefix('--unit=') for arg in cmd if arg.startswith('--unit='))
                    self.assertTrue(any(arg.startswith('--property=ExecCondition=') for arg in cmd))
                    argv = cmd[cmd.index('--') + 1:]
                    self.assertEqual(argv[:4], ['/usr/bin/python3', '-I', '-c', hb.READ_COMMAND])
                    self.assertEqual(argv[6], unit)
                    argv = argv[7:]
                    if argv[1:3] == ['orchestration', 'run-show'] and lead_run in argv:
                        interrupted_unit = unit
                        raise subprocess.TimeoutExpired(cmd, kwargs['timeout'])
                    code, stdout, stderr = transport(argv, (), {})
                    return SimpleNamespace(returncode=0, stdout=stdout,
                                           stderr=stderr + f'\nom-read-complete:{unit}:{code}\n'.encode())

                with patch.dict(os.environ, env, clear=True), patch.object(hb, 'HOME', self.tmp), \
                     patch.object(hb.subprocess, 'run', side_effect=systemd), \
                     patch('om_owner_pts.resolve_properties', side_effect=lambda props, unit: list(props)), \
                     patch.object(reads, '_open_no_follow_regular', wraps=reads._open_no_follow_regular) as opened:
                    rc, out, err = self._run_cli(['tasks', 'roles', 'report', '--json'])
                    if stop_rc:
                        opened.assert_not_called()
                    else:
                        opened.assert_called_once()
                        self.assertEqual(opened.call_args.args[0], journal)

                self.assertEqual((rc, err), (1, ''))
                report = json.loads(out)
                self.assertFalse(report['complete'])
                self.assertTrue(report['sources']['pod']['ok'])
                rows = {row['seat']: row for row in report['seats']}
                self.assertEqual(rows['director']['status'], 'UNKNOWN')
                lead = rows['lead:os']
                lab = rows[f'analyst:{instance}']
                self.assertEqual((lab['objective'], lab['run'], lab['workspace_id']),
                                 (objective, analyst_run, analyst['workspace_id']))
                coord_row = rows['coordinator:j3w1/os:after-timeout']
                if stop_rc:
                    self.assertIsNone(report['runtime'])
                    self.assertEqual(len(commands), 6)
                    self.assertEqual(commands[-1], ['/usr/bin/systemctl', 'stop', '--', interrupted_unit + '.service'])
                    for row in (lead, lab, coord_row):
                        self.assertEqual((row['status'], row['reason'], row['command']),
                                         ('UNKNOWN', 'read_cleanup_unknown', None))
                else:
                    self.assertEqual(lab['status'], 'OWED')
                    self.assertEqual(coord_row['status'], 'CLOSED')

    def test_c7_coordinator_unread_mail_stalled_flag_and_format(self):
        """#924 c7: unread mail >= 15m flags coordinator seat as stalled in report JSON and text."""
        import datetime as _dt

        now_ts = _dt.datetime(2027, 1, 15, 8, 0, 0, tzinfo=_dt.timezone.utc).timestamp()

        class FakeGuard:
            def orca(self, *words, **kwargs):
                if words[:2] == ('orchestration', 'check'):
                    assert '--peek' in words
                    return {'ok': True, 'result': {'messages': [
                        {'id': 'msg_1', 'created_at': '2027-01-15T07:30:00Z'},
                    ]}}
                raise AssertionError(words)

        info = sr._peek_coordinator_unread_mail(FakeGuard(), 'run_916', now=now_ts, stalled_minutes=15)
        self.assertTrue(info['stalled'])
        self.assertEqual(info['unread_mail_count'], 1)
        self.assertEqual(info['oldest_unread_minutes'], 30)

        rep = {
            'runtime': 'rt-1',
            'counts': {s: (1 if s == 'BACK' else 0) for s in sr.STATUSES},
            'sources': {},
            'seats': [sr._seat(
                'coordinator', 'coordinator:j3w1/os:issue-916',
                'coordinator j3w1/os issue-916', 'BACK',
                handle='term_916', run='run_916',
                stalled=True, unread_mail_count=1, oldest_unread_minutes=30,
                reason='unread_mail_stalled',
                next_step='Coordinator has 1 unread mail(s) (30m old); check pane; if it is gone, run sudo omctl host orca resume-owed apply.',
            )],
        }
        rendered = sr.format_report(rep)
        self.assertIn('STALLED(unread_mail=1,age=30m)', rendered)
        self.assertIn('reason=unread_mail_stalled', rendered)


    def test_c2_stale_role_pane_reports_missing_handle_and_exact_fix_command(self):
        """#923 c2: roles report names any role whose recorded pane no longer exists with the one fix command."""
        lead_wt = '/home/j3w1/worktrees/os/lead'
        dir_wt = '/home/j3w1/worktrees/os/director'
        route_lead = dict(roles.ROUTES['lead'])
        route_dir = dict(roles.ROUTES['director'])

        # 1) Lead with absent recorded pane and restored live agent tab whose Run generation moved ahead (6 -> 7).
        lead_row = {
            'role': 'lead', 'project': 'os', 'worktree': lead_wt, 'state': 'running',
            'terminal': 'term_ba62c2ce', 'incarnation': 'inc-old', 'run': 'run_16e085292d3e',
            'run_generation': 6, 'effective_route': route_lead, 'requested_route': route_lead,
        }
        terms = [{
            'handle': 'term_bb684d8e', 'incarnation_id': 'inc-new', 'worktree': lead_wt,
            'connected': True, 'orphaned': False, 'agent': 'claude', 'tab': 't1', 'leaf': 'l1',
            'pane_key': 't1:l1',
        }]
        run_reader = lambda _: {'state': 'live', 'code': None, 'coordinator_handle': 'term_bb684d8e',
                                'generation': 7, 'pane_key': 't1:l1'}
        seat = sr._classify_role(lead_row, terms, {'term_bb684d8e'}, None, run_reader, ['os'])
        self.assertEqual(seat['status'], 'HELD')
        self.assertEqual(seat['command'], 'sudo omctl tasks roles lead os reconcile apply --json')
        self.assertIn('term_ba62c2ce', seat['next_step'])

        # 2) Retired-by-accident lead whose recorded pane is gone and a live restored tab exists.
        retired_lead = dict(lead_row, state='retired')
        seat_retired = sr._classify_role(retired_lead, terms, {'term_bb684d8e'}, None, run_reader, ['os'])
        self.assertEqual(seat_retired['status'], 'HELD')
        self.assertEqual(seat_retired['reason'], 'retired_role_live_tab')
        self.assertEqual(seat_retired['command'], 'sudo omctl tasks roles lead os reconcile apply --json')
        self.assertIn('term_ba62c2ce', seat_retired['next_step'])

        # 3) Director with absent recorded pane and restored live agent tab whose Run holder is null.
        dir_row = {
            'role': 'director', 'project': 'os', 'worktree': dir_wt, 'state': 'running',
            'terminal': 'term_3fd853af', 'incarnation': 'inc-dir-old', 'run': 'run_b22a26203390',
            'run_generation': 9, 'effective_route': route_dir, 'requested_route': route_dir,
        }
        dir_terms = [{
            'handle': 'term_dir-new', 'incarnation_id': 'inc-dir-new', 'worktree': dir_wt,
            'connected': True, 'orphaned': False, 'agent': 'claude', 'tab': 't2', 'leaf': 'l2',
            'pane_key': 't2:l2',
        }]
        dir_run = lambda _: {'state': 'live', 'code': None, 'coordinator_handle': None,
                             'generation': 9, 'pane_key': None}
        seat_dir = sr._classify_role(dir_row, dir_terms, {'term_dir-new'}, None, dir_run, ['os'])
        self.assertEqual(seat_dir['status'], 'HELD')
        self.assertEqual(seat_dir['command'], 'sudo omctl tasks roles director reconcile apply --json')
        self.assertIn('term_3fd853af', seat_dir['next_step'])

        # 4) Director with absent recorded pane and only an idle shell open (even with generation ahead).
        shell_terms = [{
            'handle': 'term_dir-shell', 'incarnation_id': 'inc-dir-sh', 'worktree': dir_wt,
            'connected': True, 'orphaned': False, 'agent': None, 'tab': 't2', 'leaf': 'l2',
            'pane_key': 't2:l2',
        }]
        dir_run_ahead = lambda _: {'state': 'live', 'code': None, 'coordinator_handle': None,
                                   'generation': 10, 'pane_key': None}
        seat_shell = sr._classify_role(dir_row, shell_terms, {'term_dir-shell'}, None, dir_run_ahead, ['os'])
        self.assertEqual(seat_shell['status'], 'HELD')
        self.assertIsNone(seat_shell['command'])
        self.assertIn('relaunch-in-pane apply', seat_shell['next_step'])
        self.assertIn('term_3fd853af', seat_shell['next_step'])

        # 5) Lead with absent recorded pane and only an idle shell open: advises closing shell before bring-back.
        lead_shell = [{
            'handle': 'term_lead-shell', 'incarnation_id': 'inc-lead-sh', 'worktree': lead_wt,
            'connected': True, 'orphaned': False, 'agent': None, 'tab': 't3', 'leaf': 'l3',
            'pane_key': 't3:l3',
        }]
        seat_lead_shell = sr._classify_role(lead_row, lead_shell, {'term_lead-shell'}, None, run_reader, ['os'])
        self.assertEqual(seat_lead_shell['status'], 'HELD')
        self.assertIn('close the idle shell tab', seat_lead_shell['next_step'])
        self.assertIn('bring-back apply --json', seat_lead_shell['next_step'])

        # 6) Pane-key mismatch takes precedence over generation > rec_gen.
        bad_pk_terms = [dict(terms[0], pane_key='wrong:pk')]
        seat_bad_pk = sr._classify_role(lead_row, bad_pk_terms, {'term_bb684d8e'}, None, run_reader, ['os'])
        self.assertEqual(seat_bad_pk['status'], 'UNKNOWN')
        self.assertEqual(seat_bad_pk['reason'], 'terminal_pane_mismatch')

    def test_issue_965_lead_resume_and_run_use_back_stays_back(self):
        """#965: a lead pane that runs pod resume then run-use back to its own Run stays BACK; unsafe drifts still fail closed."""
        lead_wt = '/home/j3w1/worktrees/os/lead'
        route_lead = dict(roles.ROUTES['lead'])
        lead_row = {
            'role': 'lead', 'project': 'os', 'worktree': lead_wt, 'state': 'running',
            'terminal': 'term_lead_live', 'incarnation': 'inc-lead-live', 'run': 'run_16e085292d3e',
            'run_generation': 6, 'effective_route': route_lead, 'requested_route': route_lead,
        }
        same_pane = [{
            'handle': 'term_lead_live', 'incarnation_id': 'inc-lead-live', 'worktree': lead_wt,
            'connected': True, 'orphaned': False, 'agent': 'claude', 'tab': 't1', 'leaf': 'l1',
            'pane_key': 't1:l1',
        }]

        # 1) After pod resume + run-use back: same live pane/incarnation holds its own Run at generation 8 > 6 -> BACK.
        run_ahead = lambda _: {'state': 'live', 'code': None, 'coordinator_handle': 'term_lead_live',
                               'generation': 8, 'pane_key': 't1:l1'}
        seat_back = sr._classify_role(lead_row, same_pane, {'term_lead_live'}, None, run_ahead, ['os'])
        self.assertEqual(seat_back['status'], 'BACK')
        self.assertEqual(seat_back['handle'], 'term_lead_live')
        self.assertEqual(seat_back['incarnation'], 'inc-lead-live')
        self.assertEqual(seat_back['run_generation'], 8)
        self.assertIsNone(seat_back['reason'])

        # 2) Generation regression (5 < 6) on the same pane still fails closed as UNKNOWN run_generation_mismatch.
        run_regressed = lambda _: {'state': 'live', 'code': None, 'coordinator_handle': 'term_lead_live',
                                   'generation': 5, 'pane_key': 't1:l1'}
        seat_reg = sr._classify_role(lead_row, same_pane, {'term_lead_live'}, None, run_regressed, ['os'])
        self.assertEqual(seat_reg['status'], 'UNKNOWN')
        self.assertEqual(seat_reg['reason'], 'run_generation_mismatch')

        # 3) While still detached on another Run (holder=None, generation=7) -> UNKNOWN run_generation_mismatch.
        run_detached = lambda _: {'state': 'live', 'code': None, 'coordinator_handle': None,
                                  'generation': 7, 'pane_key': None}
        seat_det = sr._classify_role(lead_row, same_pane, {'term_lead_live'}, None, run_detached, ['os'])
        self.assertEqual(seat_det['status'], 'UNKNOWN')
        self.assertEqual(seat_det['reason'], 'run_generation_mismatch')

        # 4) Wrong holder (another terminal holds the Run at generation 8) -> UNKNOWN run_generation_mismatch.
        run_other = lambda _: {'state': 'live', 'code': None, 'coordinator_handle': 'term_other',
                               'generation': 8, 'pane_key': None}
        seat_other = sr._classify_role(lead_row, same_pane, {'term_lead_live', 'term_other'}, None, run_other, ['os'])
        self.assertEqual(seat_other['status'], 'UNKNOWN')
        self.assertEqual(seat_other['reason'], 'run_generation_mismatch')

        # 5) Incarnation conflict on the recorded handle still fails closed as UNKNOWN incarnation_conflict.
        wrong_inc = [dict(same_pane[0], incarnation_id='inc-different')]
        seat_inc = sr._classify_role(lead_row, wrong_inc, {'term_lead_live'}, None, run_ahead, ['os'])
        self.assertEqual(seat_inc['status'], 'UNKNOWN')
        self.assertEqual(seat_inc['reason'], 'incarnation_conflict')

        # 6) Duplicate agent tab alongside the proved same pane -> DUPLICATE with recorded pane as winner.
        dup_panes = same_pane + [{
            'handle': 'term_lead_dup', 'incarnation_id': 'inc-lead-dup', 'worktree': lead_wt,
            'connected': True, 'orphaned': False, 'agent': 'claude', 'tab': 't2', 'leaf': 'l2',
            'pane_key': 't2:l2',
        }]
        seat_dup = sr._classify_role(lead_row, dup_panes, {'term_lead_live', 'term_lead_dup'}, None, run_ahead, ['os'])
        self.assertEqual(seat_dup['status'], 'DUPLICATE')
        self.assertEqual(seat_dup['winner'], 'term_lead_live')
        self.assertEqual(seat_dup['siblings'], ['term_lead_dup'])

    def test_a2_2_write_owner_analyst_record_and_a2_3_origin_terminal_restart_recovery(self):
        """#923 a2.2 & a2.3: direct tests for _write_owner_analyst_record hardening and origin_terminal preservation."""
        ws_dir = self.tmp / 'owner-ws'
        ws_dir.mkdir(mode=0o700)
        other_dir = self.tmp / 'other-ws'
        other_dir.mkdir(mode=0o700)
        (ws_dir / 'old.analyst').write_bytes(b'{"old":1}')

        # 1) Direct oversized payload refuses before opening any directory or touching old.analyst.
        with self.assertRaises(coord.Refused) as cm:
            coord._write_owner_analyst_record(ws_dir, 'new.analyst', b'x' * (coord._FOLDER_STATUS_MAX_BYTES + 1),
                                              remove_name='old.analyst')
        self.assertEqual(cm.exception.code, 'analyst_record_too_large')
        self.assertTrue((ws_dir / 'old.analyst').exists())

        # 2) Direct real write/replace/unlink + samestat mismatch rejection + symlink rejection.
        def open_dir_fd(p, create=False):
            return os.open(str(p), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)

        my_uid = os.stat(ws_dir).st_uid
        my_gid = os.stat(ws_dir).st_gid
        with patch('om_core.uidgid', return_value=(my_uid, my_gid)), \
             patch('om_roles_thin.status_directory', side_effect=open_dir_fd):
            # samestat mismatch against lock_dir_fd pointing at another directory must raise OSError!
            wrong_fd = os.open(str(other_dir), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                with self.assertRaises(OSError):
                    coord._write_owner_analyst_record(ws_dir, 'new.analyst', b'{"ok":1}',
                                                      remove_name='old.analyst', lock_dir_fd=wrong_fd)
            finally:
                os.close(wrong_fd)
            self.assertTrue((ws_dir / 'old.analyst').exists())

            # Real write + atomic replace + dir_fd rename of old.analyst to .superseded under matching lock_dir_fd!
            (ws_dir / 'older.analyst.superseded').write_bytes(b'{"older":0}')
            good_fd = os.open(str(ws_dir), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                coord._write_owner_analyst_record(ws_dir, 'new.analyst', b'{"ok":1}',
                                                  remove_name='old.analyst', lock_dir_fd=good_fd)
            finally:
                os.close(good_fd)
            self.assertEqual((ws_dir / 'new.analyst').read_bytes(), b'{"ok":1}')
            self.assertFalse((ws_dir / 'old.analyst').exists())
            self.assertEqual((ws_dir / 'old.analyst.superseded').read_bytes(), b'{"old":1}')
            self.assertFalse((ws_dir / 'older.analyst.superseded').exists())
            self.assertEqual([n for n in os.listdir(ws_dir) if n.startswith('.tmp-')], [])

        # Symlinked workspace directory is rejected by component-wise status_directory.
        sym_ws = self.tmp / 'sym-ws'
        sym_ws.symlink_to(ws_dir)
        with self.assertRaises((OSError, ValueError)):
            coord._write_owner_analyst_record(sym_ws, 'new2.analyst', b'{"ok":2}')

        # 3) a2.3: _analyst_launch_record preserves origin_terminal, and open_analyst_objective uses objective_binding.
        origin = {'handle': 'term_orig-a', 'incarnationId': 'inc-orig-a'}
        proj_id = 'a1b2c3d4e5f6a7b8'
        ws_inst = '11111111-2222-4333-8444-555555555555'
        cur_binding = {
            'handle': 'term_cur-a', 'incarnationId': 'inc-cur-a', 'ptyId': 'pty-cur',
            'worktreeId': f'{proj_id}::{coord.analysts_root()}::workspace:{ws_inst}', 'worktreePath': str(coord.analysts_root()),
            'tabId': 'tab-cur', 'leafId': 'leaf-cur',
        }
        fp = {
            'analysts_project_id': proj_id, 'workspace_id': cur_binding['worktreeId'],
            'workspace_instance_id': ws_inst, 'workspace_selector': 'id:' + cur_binding['worktreeId'],
            'project': 'os', 'task': 'theme-renovation',
            'placement': [ws_inst, proj_id, cur_binding['worktreeId']],
            'topic': coord.analyst_folder_display('os', 'theme-renovation'),
        }
        expected_obj = coord.analyst_objective_id(
            str(coord.analysts_root()), origin, 'run_an923',
            task='theme-renovation', workspace_id=fp['workspace_id'],
        )
        built = coord._analyst_launch_record(
            cur_binding, {'pid': 222, 'start_ticks': '20'},
            {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'},
            {'status_task': 'theme-renovation', 'status_nonce': 'a' * 32},
            fp, dispatcher_role='director', analyst_scope='full',
            run_binding=('run_an923', 4), objective_id=expected_obj,
            topic_title=None, origin_terminal=origin,
        )
        self.assertEqual(built['origin_terminal'], origin)
        self.assertEqual(built['objective'], expected_obj)
        self.assertEqual(coord.analyst_objective_binding(built, cur_binding), origin)
        seen_obj = []

        own_row = SimpleNamespace(
            repository=f'folder-{proj_id}', objective=expected_obj, run='run_an923', problem=None,
            worktree=str(coord.analysts_root()), branch=None, pr=None, target='none',
        )

        def fake_inspect(*args, **kwargs):
            seen_obj.append(kwargs.get('own_obj_id'))
            return (own_row, {'objective': kwargs['own_obj_id'], 'state': 'open'})

        with patch.object(coord, '_list_pod_objectives', return_value=[own_row]), \
             patch.object(coord, '_inspect_root_pod_objectives', side_effect=fake_inspect), \
             patch.object(coord, '_verify_pod_folder_objective', return_value=None):
            opened = coord.open_analyst_objective(
                str(coord.analysts_root()), 'run_an923', fp['topic'],
                binding=cur_binding, run_binding=('run_an923', 4),
                task='theme-renovation', workspace_id=fp['workspace_id'],
                workspace_selector=fp['workspace_selector'], workspace_instance_id=ws_inst,
                allow_create=False, objective_binding=origin,
            )
        self.assertEqual(seen_obj, [expected_obj])
        self.assertEqual(opened['objective'], expected_obj)

    def test_one_coordinator_with_several_jobs_is_one_seat_in_its_own_folder(self):
        """#1304: the launch record of the tab that the Run names joins its jobs; without it they stay ambiguous."""
        base, run = '/home/j3w1/worktrees/os/', 'run_coord130401'
        instance = '11111111-1111-4111-8111-111111111111'
        tree = dict(_git_wt('repo-dev', base + 'home', instance), branch='refs/heads/orca/home')
        tab = _term('term_coord-1304', 'inc-1304', base + 'home', agent='codex', worktree_id=tree['id'], pty_id='pty-1304')
        jobs = [_pod_row('job-one', 'j3w1/os', base + 'elsewhere', run),
                _pod_row('job-two', 'j3w1/os', base + 'home', run),
                _pod_row('started-for', 'j3w1/os', base + 'third', run)]

        def report(rows=jobs, holder=tab['handle'], extra=()):
            runs = {run: _run_reply(run, holder)}
            runs.update({row['run']: _run_reply(row['run'], None) for row in extra})
            transport = MockTransport(terminals=[tab], worktrees=[tree], runs=runs, objectives_payload={
                'schema': 'pod-objectives/v1', 'objectives': [*rows, *extra]})
            _, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
            return {row['objective']: row for row in json.loads(out)['seats']}

        with patch.object(sr.roles, 'CLAUDE_STATUS_DIR', self.tmp / 'status'), \
                patch.object(coord, 'boot_id', return_value='boot-1304'):
            seats = report()
            self.assertEqual({row['reason'] for row in seats.values()}, {'ambiguous_run_join'})
            self.assertEqual(len(seats), 3)
            proc = {'pid': 1304, 'start_ticks': '100'}
            coord.write_coordinator_launch(
                coord.coordinator_status_path(pathlib.Path(base + 'home'), tab['handle']),
                coord.coordinator_terminal_binding(tab), proc, proc,
                {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}, [instance, None, None],
                {'tty': 1, 'dev': 1, 'ino': 2, 'session': proc}, '/usr/bin/codex', objective='started-for')
            seat, = report().values()
            self.assertEqual((seat['objective'], seat['status'], seat['handle'], seat['worktree']),
                             ('started-for', 'BACK', tab['handle'], base + 'home'), seat)
            self.assertEqual(seat['detail'], 'also holds job-one, job-two')
            self.assertEqual(seat['job_count'], 3)
            twin = _term('term_second302', 'inc-second', base + 'home', agent='codex',
                         worktree_id=tree['id'], pty_id='pty-second')
            coord.write_coordinator_launch(
                coord.coordinator_status_path(pathlib.Path(base + 'home'), twin['handle']),
                coord.coordinator_terminal_binding(twin), proc, proc,
                {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}, [instance, None, None],
                {'tty': 1, 'dev': 1, 'ino': 2, 'session': proc}, '/usr/bin/codex', objective='started-for')
            duplicate = MockTransport(terminals=[tab, twin], worktrees=[tree], runs={run: _run_reply(run, tab['handle'])},
                                      objectives_payload={'schema': 'pod-objectives/v1', 'objectives': jobs})
            _, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=duplicate)
            conflict, = json.loads(out)['seats']
            self.assertEqual((conflict['status'], conflict['siblings']), ('DUPLICATE', [twin['handle']]))
            waiting = dict(_pod_row('merge-only', 'j3w1/os', base + 'home', 'run_merge302'), pr=302)
            wait = dict(objective='merge-only', type='parked', value='waiting-for-merge', at=1798400000)
            tr = MockTransport(terminals=[tab], worktrees=[tree], runs={
                run: _run_reply(run, tab['handle']), 'run_merge302': _run_reply('run_merge302', None)},
                objectives_payload={'schema': 'pod-objectives/v1', 'objectives': [*jobs, waiting], 'waits': [wait]})
            _, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=tr)
            report_data = json.loads(out)
            by_job = {s['objective']: s for s in report_data['seats']}
            self.assertEqual(by_job['started-for']['status'], 'BACK')
            self.assertEqual(by_job['merge-only']['reason'], 'waiting_without_agent')
            self.assertIn('Waiting · PR #302 · parked:waiting-for-merge', sr.format_report(report_data))
            self.assertIn('job_count=3', sr.format_report(report_data))
            seat, = report(rows=jobs[:1]).values()      # Its only job names another folder.
            self.assertEqual((seat['status'], seat['worktree'], seat['detail']), ('BACK', base + 'home', None), seat)
            self.assertEqual({row['reason'] for row in report(holder=None).values()}, {'ambiguous_run_join'})
            other = _pod_row('other-seat', 'j3w1/os', base + 'home', 'run_other130402')
            seats = report(extra=(other,))              # Two coordinators in one folder: nothing says whose it is.
            self.assertEqual({name: row['reason'] for name, row in seats.items()},
                             {'started-for': 'ambiguous_worktree_join', 'other-seat': 'ambiguous_worktree_join'})
            seats = report(rows=[*jobs, dict(_pod_row('no-run', 'j3w1/os', base + 'home', run), run=None)])
            self.assertEqual({name: (row['status'], row['reason']) for name, row in seats.items()},
                             {'started-for': ('BACK', None), 'no-run': ('UNKNOWN', 'missing_run')})

    def test_coordinator_on_second_job_branch_is_back_and_unmatched_branch_is_unknown(self):
        """#138: with several open jobs in one folder, prove the seat by the job matching the folder's live branch."""
        base, run = '/home/j3w1/worktrees/os/', 'run_coord13801'
        instance = '11111111-1111-4111-8111-111111110138'
        wt_path = base + 'home-138'
        jobs = [
            _pod_row('job-long', 'j3w1/os', wt_path, run, branch='om/long'),
            _pod_row('job-second', 'j3w1/os', wt_path, run, branch='om/second'),
        ]

        def report(branch):
            tree = dict(_git_wt('repo-dev', wt_path, instance), branch='refs/heads/' + branch)
            tab = _term('term_coord-138', 'inc-138', wt_path, agent='codex', worktree_id=tree['id'], pty_id='pty-138')
            transport = MockTransport(
                terminals=[tab], worktrees=[tree], runs={run: _run_reply(run, tab['handle'])},
                objectives_payload={'schema': 'pod-objectives/v1', 'objectives': jobs},
            )
            _, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
            return json.loads(out)['seats']

        with patch.object(sr.roles, 'CLAUDE_STATUS_DIR', self.tmp / 'status'), \
                patch.object(coord, 'boot_id', return_value='boot-138'):
            tree_init = dict(_git_wt('repo-dev', wt_path, instance), branch='refs/heads/om/long')
            tab_init = _term('term_coord-138', 'inc-138', wt_path, agent='codex',
                             worktree_id=tree_init['id'], pty_id='pty-138')
            proc = {'pid': 1380, 'start_ticks': '100'}
            coord.write_coordinator_launch(
                coord.coordinator_status_path(pathlib.Path(wt_path), tab_init['handle']),
                coord.coordinator_terminal_binding(tab_init), proc, proc,
                {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}, [instance, None, None],
                {'tty': 1, 'dev': 1, 'ino': 2, 'session': proc}, '/usr/bin/codex', objective='job-long')

            # Folder checked out on second job's branch: seat is BACK for job-second, noting job-long.
            seat, = report('om/second')
            self.assertEqual((seat['objective'], seat['status'], seat['handle']),
                             ('job-second', 'BACK', 'term_coord-138'), seat)
            self.assertEqual(seat['detail'], 'also holds job-long')

            # Folder checked out on a branch belonging to none of its jobs: still UNKNOWN.
            seat, = report('om/unrelated')
            self.assertEqual(seat['status'], 'UNKNOWN', seat)
            self.assertEqual(seat['reason'], 'coordinator_association_unproved', seat)
            self.assertIn('coordinator_workspace_unproved', seat['detail'])

    def test_reclaimable_worker_tab_in_coordinator_folder_is_not_misclassified_as_unproved_launch(self):
        """#138: a finished worker whose tab is still open (reclaimable) is counted as a worker, not a rogue coordinator."""
        base, run = '/home/j3w1/worktrees/os/', 'run_coord13802'
        instance = '22222222-2222-4222-8222-222222220138'
        wt_path = base + 'home-138-w'
        tree = dict(_git_wt('repo-dev', wt_path, instance), branch='refs/heads/om/work')
        coord_tab = _term('term_coord-138w', 'inc-138w', wt_path, agent='codex',
                          worktree_id=tree['id'], pty_id='pty-138w', tab_id='tab-c', leaf_id='leaf-c')
        worker_tab = _term('term_worker-138w', 'inc-w-138', wt_path, agent='antigravity',
                           worktree_id=tree['id'], pty_id='pty-w-138', tab_id='tab-w', leaf_id='leaf-w')
        rogue_tab = _term('term_rogue-138w', 'inc-r-138', wt_path, agent='antigravity',
                          worktree_id=tree['id'], pty_id='pty-r-138', tab_id='tab-r', leaf_id='leaf-r')
        jobs = [_pod_row('job-138w', 'j3w1/os', wt_path, run, branch='om/work')]

        active_page = (0, _envelope({
            'workers': [], 'counts': {'reclaimable': 1, 'released': 3},
            'scope': {'source': 'all'},
            'page': {'limit': 100, 'total': 0, 'hasMore': False, 'nextCursor': None},
        }, rt=RT1), b'')
        reclaimable_page = (0, _envelope({
            'workers': [{
                'runId': run, 'terminalState': 'reclaimable', 'dispatchStatus': 'completed',
                'workerState': 'succeeded', 'agentTerminalHandle': worker_tab['handle'],
                'resource': {
                    'terminalHandle': worker_tab['handle'], 'worktreeId': tree['id'],
                    'endpointId': RT1, 'endpointIncarnation': f"{worker_tab['ptyId']}:{worker_tab['incarnationId']}",
                },
                'projection': {'workspace': {'id': tree['id']}},
            }],
            'scope': {'source': 'all'},
            'page': {'limit': 100, 'total': 1, 'hasMore': False, 'nextCursor': None},
        }, rt=RT1), b'')

        with patch.object(sr.roles, 'CLAUDE_STATUS_DIR', self.tmp / 'status'), \
                patch.object(coord, 'boot_id', return_value='boot-138'):
            proc = {'pid': 1381, 'start_ticks': '100'}
            coord.write_coordinator_launch(
                coord.coordinator_status_path(pathlib.Path(wt_path), coord_tab['handle']),
                coord.coordinator_terminal_binding(coord_tab), proc, proc,
                {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}, [instance, None, None],
                {'tty': 1, 'dev': 1, 'ino': 2, 'session': proc}, '/usr/bin/codex', objective='job-138w')

            # Reclaimable worker tab beside coordinator: coordinator is BACK.
            transport = MockTransport(
                terminals=[coord_tab, worker_tab], worktrees=[tree],
                runs={run: _run_reply(run, coord_tab['handle'])},
                worker_pages_by_state={'active': [active_page], 'reclaimable': [reclaimable_page]},
                objectives_payload={'schema': 'pod-objectives/v1', 'objectives': jobs},
            )
            _, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
            seat, = json.loads(out)['seats']
            self.assertEqual((seat['objective'], seat['status'], seat['handle']),
                             ('job-138w', 'BACK', coord_tab['handle']), seat)

            waiting = dict(_pod_row('waiting', 'j3w1/os', wt_path, 'run_wait'), pr=302)
            wait = dict(objective='waiting', type='issue', value='17', at=1798400000)
            active = json.loads(reclaimable_page[1])['result']
            active['workers'][0].update(terminalState='active', dispatchStatus='running', workerState='running')
            for state, pages in (('active', {'active': [(0, _envelope(active, rt=RT1), b'')]}),
                                 ('reclaimable', {'active': [active_page], 'reclaimable': [reclaimable_page]})):
                def with_wait(tabs):
                    return MockTransport(terminals=[coord_tab, *tabs], worktrees=[tree],
                        runs={run: _run_reply(run, coord_tab['handle']), 'run_wait': _run_reply('run_wait', None)},
                        worker_pages_by_state=pages, objectives_payload={
                            'schema': 'pod-objectives/v1', 'objectives': [*jobs, waiting], 'waits': [wait]})
                for tabs, proved in (([worker_tab], True), ([worker_tab, rogue_tab], False),
                                     ([dict(worker_tab, incarnationId='different')], False)):
                    with self.subTest(worker=state, tabs=[t['incarnationId'] for t in tabs]):
                        tr = with_wait(tabs)
                        _, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=tr)
                        seats = {s['objective']: s for s in json.loads(out)['seats']}
                        if proved:
                            self.assertEqual(seats['job-138w']['status'], 'BACK')
                            self.assertEqual(seats['waiting']['reason'], 'waiting_without_agent')
                            self.assertIn('PR #302 · issue:17', seats['waiting']['label'])
                            self.assertFalse(self._card_check(tr)['ok'])
                        else:
                            self.assertEqual(seats['waiting']['status'], 'UNKNOWN')

            # Unlisted agent tab beside coordinator still reports UNKNOWN with live_coordinator_launch_unproved.
            transport_rogue = MockTransport(
                terminals=[coord_tab, worker_tab, rogue_tab], worktrees=[tree],
                runs={run: _run_reply(run, coord_tab['handle'])},
                worker_pages_by_state={'active': [active_page], 'reclaimable': [reclaimable_page]},
                objectives_payload={'schema': 'pod-objectives/v1', 'objectives': jobs},
            )
            _, out_rogue, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport_rogue)
            seat_rogue, = json.loads(out_rogue)['seats']
            self.assertEqual(seat_rogue['status'], 'UNKNOWN', seat_rogue)
            self.assertEqual(seat_rogue['detail'], 'live_coordinator_launch_unproved', seat_rogue)
            self.assertEqual(seat_rogue['handles'], [rogue_tab['handle']], seat_rogue)

            # Prior-runtime reclaimable worker must NOT enter workers['old'] or hide a rogue tab.
            prior_reclaimable_page = (0, _envelope({
                'workers': [{
                    'runId': run, 'terminalState': 'reclaimable', 'dispatchStatus': 'completed',
                    'workerState': 'succeeded', 'agentTerminalHandle': 'term_old-reclaimable',
                    'resource': {
                        'terminalHandle': 'term_old-reclaimable', 'worktreeId': tree['id'],
                        'endpointId': '00000000-0000-4000-8000-000000000000',
                        'endpointIncarnation': 'pty-old:inc-old',
                    },
                    'projection': {'workspace': {'id': tree['id']}},
                }],
                'scope': {'source': 'all'},
                'page': {'limit': 100, 'total': 1, 'hasMore': False, 'nextCursor': None},
            }, rt=RT1), b'')
            transport_prior = MockTransport(
                terminals=[coord_tab, rogue_tab], worktrees=[tree],
                runs={run: _run_reply(run, coord_tab['handle'])},
                worker_pages_by_state={'active': [active_page], 'reclaimable': [prior_reclaimable_page]},
                objectives_payload={'schema': 'pod-objectives/v1', 'objectives': jobs},
            )
            _, out_prior, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport_prior)
            seat_prior, = json.loads(out_prior)['seats']
            self.assertEqual(seat_prior['status'], 'UNKNOWN', seat_prior)
            self.assertEqual(seat_prior['detail'], 'live_coordinator_launch_unproved', seat_prior)
            self.assertEqual(seat_prior['handles'], [rogue_tab['handle']], seat_prior)

    def test_waiting_display_does_not_relax_shared_folder_card_gate(self):
        path = str(sr.c.HOME / 'worktrees/os/shared')
        tree = dict(_git_wt('repo-os', path, RT2), branch='refs/heads/orca/task')
        jobs = [dict(_pod_row(name, 'j3w1/os', path, 'run_' + name), pr=pr)
                for name, pr in (('first', 51), ('second', 52))]
        wait = dict(objective='first', type='issue', value='17', at=1798400000)
        for waits in ([], [wait]):
            tr = MockTransport(worktrees=[tree], runs={j['run']: _run_reply(j['run'], None) for j in jobs},
                               objectives_payload={'schema': 'pod-objectives/v1', 'objectives': jobs, 'waits': waits})
            card = self._card_check(tr)
            self.assertFalse(card['ok'], card)
            self.assertEqual([s['reason'] for s in card['unstartable']], ['ambiguous_worktree_join'] * 2)

    def test_waiting_without_agent_needs_recorded_wait_pr_and_proved_vacancy(self):
        run = 'run_merge302'
        path = str(sr.c.HOME / 'worktrees/os/merge-case')
        job = dict(_pod_row('merge-case', 'j3w1/os', path, run), pr=302)
        wait = dict(objective='merge-case', type='parked', value='merge-order-pr23', at=1798400000)
        def report(row=job, waits=(wait,), reply=None, tabs=()):
            tr = MockTransport(terminals=tabs, runs={run: reply or _run_reply(run, None)},
                               objectives_payload={'schema': 'pod-objectives/v1', 'objectives': [row],
                                                   'waits': list(waits)})
            _, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=tr)
            return json.loads(out)['seats'][0]
        issue = dict(wait, type='issue', value='17')
        other = dict(wait, value='keeping-a-place')
        for waits, words in (((issue,), 'issue:17'), ((other,), 'parked:keeping-a-place'),
                             ((issue, other), 'issue:17, parked:keeping-a-place')):
            seat = report(waits=waits)
            self.assertEqual((seat['status'], seat['reason']), ('HELD', 'waiting_without_agent'))
            self.assertIn(f'Waiting · PR #302 · {words}', seat['label'])
        pending = dict(assignment='a1', task='task_fixture', dispatch='disp_fixture')
        for case in (report(row=dict(job, pr=None)), report(waits=()),
                     report(row=dict(job, unaccepted=[pending])),
                     report(reply=_run_reply(run, 'term_foreign')), report(reply=_run_reply(run, None, rt=RT2)),
                     report(tabs=[_term('term_unknown', 'inc-open', path)])):
            self.assertEqual(case['status'], 'UNKNOWN', case)

    def test_ambiguous_joins_report_exact_involved_records(self):
        """#964 c2: ambiguous worktree, run, and workspace joins name the exact records involved."""
        # 1) Ambiguous worktree join (#691 pattern): two open objectives share one worktree.
        wt_691 = '/home/j3w1/worktrees/os/sample-691'
        # 2) Ambiguous run join vs standing role (director-jobs pattern): coordinator shares Director's Run.
        dir_wt = '/home/j3w1/worktrees/os/director'
        dir_run = 'run_b22a26203390'
        _start_real_role(self.store, 'director', None,
                         handle='term_dir-1', inc='inc-dir-1', run_id=dir_run)
        # 3) Ambiguous run join vs another coordinator objective.
        wt_c1 = '/home/j3w1/worktrees/os/shared-run-a'
        wt_c2 = '/home/j3w1/worktrees/os/shared-run-b'
        shared_run = 'run_shared96401'
        # 4) Ambiguous local Orca workspace match for one coordinator worktree.
        wt_dup = '/home/j3w1/worktrees/os/dup-ws-964'
        ws_dup_a = _git_wt('repo-a', wt_dup, '11111111-1111-4111-8111-111111111964')
        ws_dup_b = _git_wt('repo-b', wt_dup, '22222222-2222-4222-8222-222222222964')

        objectives = {
            'schema': 'pod-objectives/v1',
            'objectives': [
                _pod_row('issue-691', 'j3w1/os', wt_691, 'run_ffa4f16597a0'),
                _pod_row('issue-691-binding', 'j3w1/os', wt_691, 'run_3f50b8b6aaf5'),
                _pod_row('director-jobs', 'j3w1/os', dir_wt, dir_run),
                _pod_row('in-another-folder', 'j3w1/os', dir_wt + '-other', dir_run),
                _pod_row('issue-901', 'j3w1/os', wt_c1, shared_run),
                _pod_row('issue-902', 'j3w1/os', wt_c2, shared_run),
                _pod_row('issue-903', 'j3w1/os', wt_dup, 'run_dupws96401'),
            ],
        }
        transport = MockTransport(
            terminals=[_term('term_dir-1', 'inc-dir-1', dir_wt)],
            worktrees=[ws_dup_a, ws_dup_b],
            runs={
                dir_run: _run_reply(dir_run, 'term_dir-1'),
                'run_dupws96401': _run_reply('run_dupws96401', None),
            },
            objectives_payload=objectives,
        )
        rc, out, _ = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        self.assertEqual(rc, 1)
        data = json.loads(out)
        by_seat = {s['seat']: s for s in data['seats']}

        # #691 ambiguous worktree join
        for obj_id in ('issue-691', 'issue-691-binding'):
            row = by_seat[f'coordinator:j3w1/os:{obj_id}']
            self.assertEqual(row['status'], 'UNKNOWN')
            self.assertEqual(row['reason'], 'ambiguous_worktree_join')
            self.assertEqual(
                [c['seat'] for c in row['conflicts']],
                ['coordinator:j3w1/os:issue-691', 'coordinator:j3w1/os:issue-691-binding'],
            )
            self.assertIn('issue-691', row['detail'])
            self.assertIn('issue-691-binding', row['detail'])
            self.assertIn(wt_691, row['detail'])

        # The Director's own job in its own folder is no second seat (#1304).
        self.assertNotIn('coordinator:j3w1/os:director-jobs', by_seat)
        self.assertEqual(by_seat['director']['jobs'], ['director-jobs'])
        # A job in another folder on the Director's Run: ambiguous run join against standing director role
        dj = by_seat['coordinator:j3w1/os:in-another-folder']
        self.assertEqual(dj['status'], 'UNKNOWN')
        self.assertEqual(dj['reason'], 'ambiguous_run_join')
        self.assertEqual(
            [(c['kind'], c['seat']) for c in dj['conflicts']],
            [('director', 'director'), ('coordinator', 'coordinator:j3w1/os:in-another-folder')],
        )
        self.assertIn(dir_run, dj['detail'])
        self.assertIn('director', dj['detail'])
        self.assertIn('in-another-folder', dj['detail'])

        # coordinator-vs-coordinator ambiguous run join
        for obj_id in ('issue-901', 'issue-902'):
            row = by_seat[f'coordinator:j3w1/os:{obj_id}']
            self.assertEqual(row['status'], 'UNKNOWN')
            self.assertEqual(row['reason'], 'ambiguous_run_join')
            self.assertEqual(
                [c['seat'] for c in row['conflicts']],
                ['coordinator:j3w1/os:issue-901', 'coordinator:j3w1/os:issue-902'],
            )
            self.assertIn(shared_run, row['detail'])
            self.assertIn('issue-901', row['detail'])
            self.assertIn('issue-902', row['detail'])

        # coordinator_workspace_ambiguous lists both workspace IDs and instance IDs
        dup_row = by_seat['coordinator:j3w1/os:issue-903']
        self.assertEqual(dup_row['status'], 'UNKNOWN')
        self.assertEqual(dup_row['reason'], 'coordinator_workspace_ambiguous')
        self.assertEqual(
            [c['workspace_id'] for c in dup_row['conflicts']],
            [f'repo-a::{wt_dup}', f'repo-b::{wt_dup}'],
        )
        self.assertIn(f'repo-a::{wt_dup}', dup_row['detail'])
        self.assertIn(f'repo-b::{wt_dup}', dup_row['detail'])

        # Human output also surfaces the exact conflict details.
        rc_h, human, _ = self._run_cli(['tasks', 'roles', 'report'], transport=transport)
        self.assertEqual(rc_h, 1)
        self.assertIn('issue-691-binding', human)
        self.assertIn('detail=run run_b22a26203390 shared by director', human)
        self.assertIn(f'repo-a::{wt_dup}', human)

    def test_coordinator_workspace_missing_guidance_keeps_open_objective(self):
        """#964 c1/c3: worktree gone + open objective is kept read-only and tells the lead what to drop."""
        wt_gone = '/home/j3w1/worktrees/os/cheaper-drafts-560'
        objectives = {
            'schema': 'pod-objectives/v1',
            'objectives': [
                _pod_row('issue-560-rest', 'j3w1/os', wt_gone, 'run_9de46a0e95fd'),
            ],
        }
        transport = MockTransport(
            terminals=[],
            worktrees=[],
            runs={'run_9de46a0e95fd': _run_reply('run_9de46a0e95fd', None)},
            objectives_payload=objectives,
        )
        rc, out, err = self._run_cli(['tasks', 'roles', 'report', '--json'], transport=transport)
        self.assertEqual((rc, err), (1, ''))
        data = json.loads(out)
        self.assertTrue(data['read_only'])
        self.assertTrue(all(kind == 'observe' for _, kind, _ in transport.calls))
        row = data['seats'][0]
        self.assertEqual(row['seat'], 'coordinator:j3w1/os:issue-560-rest')
        self.assertEqual(row['status'], 'UNKNOWN')
        self.assertEqual(row['reason'], 'coordinator_workspace_missing')
        self.assertIsNone(row['command'])
        self.assertIn('issue-560-rest', row['next_step'])
        self.assertIn(wt_gone, row['next_step'])
        self.assertIn('kept', row['next_step'])
        self.assertIn('still open', row['next_step'])
        self.assertIn('pod resume -o issue-560-rest', row['next_step'])
        self.assertIn('pod drop -o issue-560-rest --why "finished"', row['next_step'])

        rc_h, human, err_h = self._run_cli(['tasks', 'roles', 'report'], transport=transport)
        self.assertEqual((rc_h, err_h), (1, ''))
        self.assertIn('pod resume -o issue-560-rest', human)
        self.assertIn('pod drop -o issue-560-rest --why "finished"', human)
        self.assertIn('kept', human)

    def test_folder_receipt_reader_rejects_nonprivate_mode(self):
        receipt = self.tmp / 'fixture.analyst'
        receipt.write_text('{}', encoding='utf-8')
        receipt.chmod(0o644)
        directory = os.open(self.tmp, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with self.assertRaisesRegex(ValueError, 'Unsafe folder launch receipt'):
                coord._read_folder_status_entry(directory, receipt.name)
        finally:
            os.close(directory)

    def test_issue_946_without_root_orca_is_called_directly(self):
        """#946: a command run as j3w1 starts `orca-ide` itself, never systemd-run, and asks for whole Run replies."""
        reply = json.dumps({'ok': True, 'id': 'req-1', '_meta': {'runtimeId': RT1}, 'result': {}}).encode()
        with patch('om_coordinator_launch.subprocess.run',
                   return_value=SimpleNamespace(returncode=0, stdout=reply, stderr=b'')) as run:
            for words in (('terminal', 'list'), ('orchestration', 'run-show', '--id', 'run_1')):
                self.assertTrue(coord._LocalOrcaAdapter().orca(*words)['ok'])
        plain, whole = (call.args[0] for call in run.call_args_list)
        for argv in (plain, whole):
            self.assertEqual((argv[0], '--environment' in argv, '--json' in argv), ('orca-ide', True, True))
        self.assertEqual(('--full' in plain, '--full' in whole), (False, True))
        with patch('om_coordinator_launch.subprocess.run', side_effect=subprocess.TimeoutExpired(['orca-ide'], 5)):
            timed_out = coord._LocalOrcaAdapter().orca('terminal', 'list', timeout=5)
        self.assertEqual((timed_out['ok'], timed_out['code'], timed_out['outage']), (False, 'orca_timeout', True))


class _TemporaryTransport:
    """Mock confined owner transport for `pod models overlay list --json` and `gh api graphql`."""

    def __init__(self, *, pod_reply=None, pod_config='ok', gh_states=None, gh_closures=None, gh_reply=None):
        self.pod_reply = pod_reply
        self.pod_config = pod_config
        self.gh_states = dict(gh_states if gh_states is not None else {
            ('j3w1/os', 751): 'OPEN', ('j3w1/os', 900): 'OPEN',
            ('j3w1/pod', 395): 'OPEN',
        })
        self.gh_closures = dict(gh_closures or {})
        self.gh_reply = gh_reply
        self.calls: list[tuple[list[str], str, dict]] = []
        self.bounded_reads: list[bool] = []

    def __call__(self, argv, props, env, **kwargs):
        kind = kwargs.get('kind', 'observe')
        self.calls.append((list(argv), kind, dict(env)))
        self.bounded_reads.append(kwargs.get('bounded_read') is True)
        if any(str(w).endswith('/pod') or w == 'pod' for w in argv):
            if argv[-2:] == ['config', '--json']:
                return 0, json.dumps({'status': self.pod_config}).encode(), b''
            if argv[-4:] != ['models', 'overlay', 'list', '--json']:
                raise AssertionError(f'Unexpected pod command: {argv}')
            if self.pod_reply is None:
                return 0, json.dumps({'schema': 'pod-models/v1', 'overlays': [], 'temporary': []}).encode(), b''
            if callable(self.pod_reply):
                return self.pod_reply(argv, env, kwargs)
            if isinstance(self.pod_reply, tuple):
                return self.pod_reply
            return 0, json.dumps(self.pod_reply).encode(), b''
        if argv[:3] == ['gh', 'api', 'graphql']:
            if self.gh_reply is not None:
                return self.gh_reply(argv, env, kwargs) if callable(self.gh_reply) else self.gh_reply
            query = next(w.removeprefix('query=') for w in argv if isinstance(w, str) and w.startswith('query='))
            data = {}
            import re as _re
            for alias, owner, name, num in _re.findall(
                r'(r\d+):repository\(owner:"([^"]+)",name:"([^"]+)"\)\{nameWithOwner issue\(number:(\d+)\)',
                query,
            ):
                repo = f'{owner}/{name}'.lower()
                state = self.gh_states.get((repo, int(num)))
                if state is not None:
                    closure = self.gh_closures.get((repo, int(num)))
                    if isinstance(closure, str):
                        closure = {'id': 'closed:' + closure, 'createdAt': closure}
                    data[alias] = {
                        'nameWithOwner': f'{owner}/{name}',
                        'issue': {'number': int(num), 'state': state,
                                  'timelineItems': {'nodes': [closure] if closure else []}},
                    }
                else:
                    data[alias] = {'nameWithOwner': f'{owner}/{name}', 'issue': None}
            return 0, json.dumps({'data': data}).encode(), b''
        raise AssertionError(f'Unexpected command: {argv}')


class TemporaryRulesTests(unittest.TestCase):
    """Red-first tests for issue-scoped OS seat exceptions and combined Pod temporary view (#751)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        admin_dir = self.tmp / 'admin'
        admin_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.store = st.Store(admin_dir, anchor=self.tmp / 'etc/admin/instance')
        self.store.init()
        self._uid_patch = patch('om_core.uidgid', return_value=(os.getuid(), os.getgid()))
        self._uid_patch.start()

    def tearDown(self):
        self._uid_patch.stop()
        self._tmp.cleanup()

    def _run_cli(self, argv, *, transport: _TemporaryTransport | None = None, euid: int = 0):
        out, err = io.StringIO(), io.StringIO()
        real_native = pod_fam.Native('os', run=transport or _TemporaryTransport())
        real_main = sr.temporary_main

        def patched_main(rest, *, store=None, native=None):
            return real_main(rest, store=self.store if euid == 0 else None, native=real_native)

        with patch.object(os, 'geteuid', return_value=euid), \
             patch.object(sr, 'temporary_main', side_effect=patched_main), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.run(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_non_root_cli_refused_for_view_and_record(self):
        before = _tree_snapshot(self.store.root)
        rc, stdout, stderr = self._run_cli(['tasks', 'roles', 'temporary', '--json'], euid=1000)
        self.assertEqual((rc, stdout), (3, ''))
        self.assertIn('sudo omctl tasks roles temporary --json', stderr)

        rc2, stdout2, stderr2 = self._run_cli([
            'tasks', 'roles', 'temporary', '--record',
            '--role', 'director', '--seat', 'director',
            '--route', 'claude/claude-sonnet-5-5/medium',
            '--issue', 'j3w1/os#751', '--json',
        ], euid=1000)
        self.assertEqual((rc2, stdout2), (3, ''))
        self.assertIn('sudo', stderr2)
        self.assertEqual(_tree_snapshot(self.store.root), before)

    def test_record_persists_all_supported_seats_without_mutating_role_records(self):
        _start_real_role(self.store, 'director', 'os',
                         handle='term_dir-exc', inc='inc-dir-exc', run_id='run_direxc0001')
        role_path = roles.RoleRecords(self.store).root / 'director.json'
        role_before = role_path.read_bytes()
        before_files = sorted(p.relative_to(self.store.root).as_posix() for p in self.store.root.rglob('*'))
        transport = _TemporaryTransport()

        records = (
            ('director', 'director', 'claude/claude-sonnet-5-5/medium', 'j3w1/os#751', 'Director temp test'),
            ('coordinator', 'coordinator:j3w1/os:issue-751', 'claude/claude-sonnet-5-5/medium',
             'j3w1/os#751', 'Coordinator temp test'),
            ('analyst', 'analyst:11111111-2222-4333-8444-555555555555', 'codex/gpt-6.2-sol/high',
             'j3w1/pod#395', None),
        )
        for role, seat, route, issue, reason in records:
            argv = ['tasks', 'roles', 'temporary', '--record',
                    '--role', role, '--seat', seat, '--route', route, '--issue', issue, '--json']
            if reason is not None:
                argv += ['--reason', reason]
            rc, stdout, stderr = self._run_cli(argv, transport=transport)
            self.assertEqual((rc, stderr), (0, ''), stdout)
            payload = json.loads(stdout)
            self.assertEqual(payload['schema'], 'ce-temporary-rules/v1')
            self.assertTrue(payload['recorded'])
            self.assertEqual((payload['exception']['role'], payload['exception']['seat'],
                              payload['exception']['route_text'], payload['exception']['issue']),
                             (role, seat, route, issue))

        # Re-recording the same (role, seat) updates in place without creating duplicates.
        rc_up, out_up, err_up = self._run_cli([
            'tasks', 'roles', 'temporary', '--record',
            '--role', 'director', '--seat', 'director',
            '--route', 'codex/gpt-6.2-sol/medium',
            '--issue', 'j3w1/os#900', '--json',
        ], transport=transport)
        self.assertEqual((rc_up, err_up), (0, ''))
        saved = self.store.state()['seat_exceptions']
        self.assertEqual(len(saved), 3)
        by_key = {(r['role'], r['seat']): r for r in saved}
        self.assertEqual(by_key[('director', 'director')]['issue'], 'j3w1/os#900')
        self.assertEqual(by_key[('director', 'director')]['route'],
                         {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'})
        # The only native effects are the bounded GitHub reads that verify the issues.
        after_files = sorted(p.relative_to(self.store.root).as_posix() for p in self.store.root.rglob('*'))
        self.assertEqual(after_files, before_files)
        self.assertEqual(role_path.read_bytes(), role_before)
        self.assertEqual([(argv[:3], kind) for argv, kind, _ in transport.calls],
                         [(['gh', 'api', 'graphql'], 'observe')] * 4)
        self.assertEqual(transport.bounded_reads, [True] * 4)

    def test_record_refuses_normal_and_permanent_fallback_routes_and_bad_inputs(self):
        before = _tree_snapshot(self.store.root)
        refused_cases = (
            ('director', 'director', 'claude/claude-opus-5-6/medium', 'j3w1/os#751'),
            ('coordinator', 'coordinator:j3w1/os:t1', 'codex/gpt-6.3-astra/medium', 'j3w1/os#751'),
            ('coordinator', 'coordinator:j3w1/os:t1', 'antigravity/gemini-4-neon/medium', 'j3w1/os#751'),
            ('coordinator', 'coordinator:j3w1/os:t1', 'agy/gemini-4-neon/medium', 'j3w1/os#751'),
            ('coordinator', 'coordinator:j3w1/os:t1', 'claude/claude-opus-5-6/medium', 'j3w1/os#751'),
            ('analyst', 'analyst:ws-1', 'claude/claude-opus-5-6/high', 'j3w1/os#751'),
            ('analyst', 'analyst:ws-1', 'antigravity/gemini-4-neon/high', 'j3w1/os#751'),
            ('analyst', 'analyst:ws-1', 'agy/gemini-4-neon/high', 'j3w1/os#751'),
            ('director', 'not-director', 'claude/claude-sonnet-5-5/medium', 'j3w1/os#751'),
            ('coordinator', 'coordinator:j3w1/os:t1', 'claude/claude-sonnet-5-5/medium', '#751'),
            ('coordinator', 'coordinator:j3w1/os:t1', 'claude/claude-sonnet-5-5/medium', 'j3w1/os#0751'),
            ('coordinator', 'coordinator:j3w1/os:t1', 'claude/only-two', 'j3w1/os#751'),
            ('lead', 'lead:os', 'claude/claude-sonnet-5-5/medium', 'j3w1/os#751'),
        )
        for role, seat, route, issue in refused_cases:
            with self.subTest(role=role, seat=seat, route=route, issue=issue):
                rc, _, stderr = self._run_cli([
                    'tasks', 'roles', 'temporary', '--record',
                    '--role', role, '--seat', seat, '--route', route, '--issue', issue, '--json',
                ])
                self.assertIn(rc, (2, 3), stderr)
        # Record options without --record are rejected as usage errors.
        rc_u, _, _ = self._run_cli(['tasks', 'roles', 'temporary', '--role', 'director'])
        self.assertEqual(rc_u, 2)
        self.assertEqual(_tree_snapshot(self.store.root), before)

    def test_record_refuses_closed_or_unverified_issues_and_abbreviated_flag(self):
        args = ['--role', 'director', '--seat', 'director',
                '--route', 'claude/claude-sonnet-5-5/medium', '--issue', 'j3w1/os#751', '--json']
        before = _tree_snapshot(self.store.root)
        for flag, state in (('--record', 'CLOSED'), ('--record', None), ('--rec', 'OPEN')):
            with self.subTest(flag=flag, state=state):
                transport = _TemporaryTransport(gh_states={('j3w1/os', 751): state})
                rc, _, _ = self._run_cli(['tasks', 'roles', 'temporary', flag, *args], transport=transport)
                self.assertIn(rc, (2, 3))
                self.assertEqual(_tree_snapshot(self.store.root), before)

    def test_absent_pod_preferences_are_distinct_from_empty_temporary_rules(self):
        rc, stdout, _ = self._run_cli(
            ['tasks', 'roles', 'temporary', '--json'], transport=_TemporaryTransport(pod_config='absent'),
        )
        self.assertEqual(rc, 1)
        data = json.loads(stdout)
        self.assertEqual(data['sources']['pod']['code'], 'pod_config_absent')
        self.assertIsNone(data['pod_temporary'])

    def test_record_uses_the_observed_closure_as_its_baseline(self):
        ref = ('j3w1/os', 751)
        closed_at = '2026-12-10T00:00:00Z'
        fixture = _TemporaryTransport(gh_states={ref: 'OPEN'},
                                      gh_closures={ref: {'id': 'previous', 'createdAt': closed_at}})
        with patch.object(sr.c, 'iso_now', return_value=dt.datetime.fromisoformat(closed_at)):
            rc, _, _ = self._run_cli([
                'tasks', 'roles', 'temporary', '--record', '--role', 'director', '--seat', 'director',
                '--route', 'claude/claude-sonnet-5-5/medium', '--issue', 'j3w1/os#751', '--json',
            ], transport=fixture)
        self.assertEqual(rc, 0)
        for event, count in (('previous', 1), ('subsequent', 0)):
            with self.subTest(event=event):
                fixture.gh_closures[ref] = {'id': event, 'createdAt': closed_at}
                rc, stdout, _ = self._run_cli(['tasks', 'roles', 'temporary', '--json'], transport=fixture)
                self.assertEqual(rc, 0)
                self.assertEqual(len(json.loads(stdout)['seat_exceptions']), count)

    def test_temporary_help_publishes_read_and_exact_record_operations(self):
        rc, stdout, _ = self._run_cli(['help', 'tasks', 'roles', 'temporary', '--json'])
        self.assertEqual(rc, 0)
        variants = {item['when'].get('--record'): item for item in json.loads(stdout)['operations']}
        self.assertEqual(set(variants), {'omitted', 'present'})
        self.assertFalse(variants['omitted']['mutates'])
        self.assertTrue(variants['present']['mutates'])
        self.assertEqual([option['name'] for option in variants['omitted']['options']], ['--json'])
        self.assertIn('--record', [option['name'] for option in variants['present']['options']])

    def test_combined_view_open_closed_reopen_and_pod_entries(self):
        # Record three valid exceptional seats via CLI.
        for role, seat, route, issue in (
            ('coordinator', 'coordinator:j3w1/os:issue-751', 'claude/claude-sonnet-5-5/medium', 'j3w1/os#751'),
            ('analyst', 'analyst:11111111-2222-4333-8444-555555555555', 'codex/gpt-6.2-sol/high', 'j3w1/pod#395'),
            ('director', 'director', 'claude/claude-sonnet-5-5/medium', 'j3w1/os#900'),
        ):
            rc, _, err = self._run_cli([
                'tasks', 'roles', 'temporary', '--record',
                '--role', role, '--seat', seat, '--route', route, '--issue', issue, '--json',
            ])
            self.assertEqual((rc, err), (0, ''))

        # Inject a stored permanent fallback route to verify the view excludes normal/fallback routes too.
        self.store.update_state(lambda s: s['seat_exceptions'].append({
            'role': 'coordinator', 'seat': 'coordinator:j3w1/os:fallback-step',
            'route': {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'},
            'issue': 'j3w1/os#901', 'reason': None,
            'recorded_at': '2026-12-11T00:00:00+00:00', 'recorded_by': 'operator',
        }))
        pod_payload = {
            'schema': 'pod-models/v1',
            'overlays': [{
                'name': 'claude-temp', 'kind': 'profile',
                'change': {'build-fast': 'claude/claude-sonnet-5-5/medium'},
                'scope': 'host', 'until': 'reset:codex',
                'reason': 'Codex pool empty', 'words': 'switch build-fast until codex reset',
                'source': None, 'set_by': 'j3w1', 'set_at': '2026-12-11T10:00:00Z',
                'set_run': None, 'set_handle': None,
            }],
            'temporary': [
                {
                    'kind': 'overlay', 'name': 'claude-temp',
                    'what': 'overlay claude-temp: build-fast=claude/claude-sonnet-5-5/medium',
                    'scope': 'host', 'why': 'Codex pool empty (switch build-fast until codex reset)',
                    'who': 'j3w1', 'since': '2026-12-11T10:00:00Z', 'until': 'reset:codex',
                },
                {
                    'kind': 'worker_cap', 'what': 'worker cap 24', 'scope': 'host',
                    'why': None, 'who': None, 'since': None, 'until': 'manual',
                },
            ],
        }
        before = _tree_snapshot(self.store.root)

        # Pass 1: all three issues OPEN.
        t_open = _TemporaryTransport(
            pod_reply=pod_payload,
            gh_states={('j3w1/os', 751): 'OPEN', ('j3w1/pod', 395): 'OPEN', ('j3w1/os', 900): 'OPEN'},
        )
        rc, stdout, stderr = self._run_cli(['tasks', 'roles', 'temporary', '--json'], transport=t_open)
        self.assertEqual((rc, stderr), (0, ''))
        data = json.loads(stdout)
        self.assertEqual((data['schema'], data['read_only'], data['complete']), ('ce-temporary-rules/v1', True, True))
        self.assertEqual(len(data['seat_exceptions']), 3)
        self.assertEqual({r['seat'] for r in data['seat_exceptions']}, {
            'coordinator:j3w1/os:issue-751',
            'analyst:11111111-2222-4333-8444-555555555555',
            'director',
        })
        self.assertEqual(len(data['pod_overlays']), 1)
        self.assertEqual(len(data['pod_temporary']), 2)
        self.assertEqual(len(data['items']), 5)
        self.assertEqual(data['counts']['ended_seat_exceptions'], 0)
        self.assertEqual(_tree_snapshot(self.store.root), before)
        self.assertTrue(all(kind == 'observe' for _, kind, _ in t_open.calls))

        rc_h, human, err_h = self._run_cli(['tasks', 'roles', 'temporary'], transport=t_open)
        self.assertEqual((rc_h, err_h), (0, ''))
        self.assertIn('coordinator:j3w1/os:issue-751', human)
        self.assertIn('overlay claude-temp', human)
        self.assertIn('worker cap 24', human)

        # Pass 2: positive CLOSED ends #751 in the view without mutating state.json.
        t_closed = _TemporaryTransport(
            pod_reply=pod_payload,
            gh_states={('j3w1/os', 751): 'CLOSED', ('j3w1/pod', 395): 'OPEN', ('j3w1/os', 900): 'OPEN'},
        )
        rc2, stdout2, _ = self._run_cli(['tasks', 'roles', 'temporary', '--json'], transport=t_closed)
        self.assertEqual(rc2, 0)
        data2 = json.loads(stdout2)
        self.assertTrue(data2['complete'])
        self.assertEqual(len(data2['seat_exceptions']), 2)
        self.assertNotIn('coordinator:j3w1/os:issue-751', {r['seat'] for r in data2['seat_exceptions']})
        self.assertEqual(data2['counts']['ended_seat_exceptions'], 1)
        self.assertEqual(len(data2['items']), 4)
        self.assertEqual(_tree_snapshot(self.store.root), before)

        # Pass 3: closure after recording keeps the exception expired when the issue reopens.
        recorded = next(row['recorded_at'] for row in self.store.state()['seat_exceptions']
                        if row['issue'] == 'j3w1/os#751')
        closed_at = (dt.datetime.fromisoformat(recorded) + dt.timedelta(seconds=1)).isoformat()
        t_reopen = _TemporaryTransport(
            pod_reply=pod_payload,
            gh_states={('j3w1/os', 751): 'OPEN', ('j3w1/pod', 395): 'OPEN', ('j3w1/os', 900): 'OPEN'},
            gh_closures={('j3w1/os', 751): closed_at},
        )
        rc3, stdout3, _ = self._run_cli(['tasks', 'roles', 'temporary', '--json'], transport=t_reopen)
        self.assertEqual(rc3, 0)
        data3 = json.loads(stdout3)
        self.assertNotIn('coordinator:j3w1/os:issue-751', {r['seat'] for r in data3['seat_exceptions']})

    def test_seat_exception_expires_after_closure_even_when_issue_is_open(self):
        with patch.object(sr.c, 'iso_now', return_value=dt.datetime(2026, 12, 10, tzinfo=dt.timezone.utc)):
            rc, _, _ = self._run_cli([
                'tasks', 'roles', 'temporary', '--record', '--role', 'director', '--seat', 'director',
                '--route', 'claude/claude-sonnet-5-5/medium', '--issue', 'j3w1/os#751', '--json',
            ])
        self.assertEqual(rc, 0)

        for closed_at, remaining in (('2026-12-09T00:00:00Z', 1), ('2026-12-11T00:00:00Z', 0)):
            with self.subTest(closed_at=closed_at):
                payload = {'data': {'r0': {'nameWithOwner': 'j3w1/os', 'issue': {
                    'number': 751, 'state': 'OPEN',
                    'timelineItems': {'nodes': [{'id': 'closed:' + closed_at, 'createdAt': closed_at}]},
                }}}}
                transport = _TemporaryTransport(gh_reply=(0, json.dumps(payload).encode(), b''))
                rc, stdout, _ = self._run_cli(['tasks', 'roles', 'temporary', '--json'], transport=transport)
                self.assertEqual(rc, 0)
                self.assertEqual(len(json.loads(stdout)['seat_exceptions']), remaining)

    def test_unavailable_and_malformed_issue_evidence_distinguishable_from_closure(self):
        rc, _, _ = self._run_cli([
            'tasks', 'roles', 'temporary', '--record',
            '--role', 'coordinator', '--seat', 'coordinator:j3w1/os:issue-751',
            '--route', 'claude/claude-sonnet-5-5/medium', '--issue', 'j3w1/os#751', '--json',
        ])
        self.assertEqual(rc, 0)

        for label, gh_reply in (
            ('gh_exit_1', (1, b'', b'network error')),
            ('gh_malformed_json', (0, b'{not-json', b'')),
            ('gh_missing_issue', (0, json.dumps({'data': {'r0': {'nameWithOwner': 'j3w1/os', 'issue': None}}}).encode(), b'')),
            ('gh_graphql_error', (0, json.dumps({'data': {'r0': None}, 'errors': [{'path': ['r0'], 'message': 'err'}]}).encode(), b'')),
        ):
            with self.subTest(case=label):
                t = _TemporaryTransport(gh_reply=gh_reply)
                rc_v, stdout, _ = self._run_cli(['tasks', 'roles', 'temporary', '--json'], transport=t)
                self.assertEqual(rc_v, 1)
                data = json.loads(stdout)
                self.assertFalse(data['complete'])
                self.assertFalse(data['sources']['github']['ok'])
                self.assertEqual(data['counts']['unknown_seat_exceptions'], 1)
                self.assertEqual(data['counts']['ended_seat_exceptions'], 0)
                self.assertEqual(len(data['seat_exceptions']), 1)
                row = data['seat_exceptions'][0]
                self.assertEqual((row['status'], row['issue_state'], row['reason']),
                                 ('unknown', 'UNKNOWN', 'github_issue_state_unavailable'))

        # Malformed issue string inside stored state is also UNKNOWN, never treated as closed.
        self.store.update_state(lambda s: s['seat_exceptions'].append({
            'role': 'director', 'seat': 'director',
            'route': {'agent': 'claude', 'model': 'claude-sonnet-5-5', 'effort': 'medium'},
            'issue': 'malformed-issue-ref', 'reason': None,
            'recorded_at': '2026-12-11T00:00:00+00:00', 'recorded_by': 'operator',
        }))
        t_ok = _TemporaryTransport(gh_states={('j3w1/os', 751): 'OPEN'})
        rc_m, out_m, _ = self._run_cli(['tasks', 'roles', 'temporary', '--json'], transport=t_ok)
        self.assertEqual(rc_m, 1)
        data_m = json.loads(out_m)
        self.assertFalse(data_m['complete'])
        self.assertFalse(data_m['sources']['seat_exceptions']['ok'])
        by_seat = {r['seat']: r for r in data_m['seat_exceptions']}
        self.assertEqual((by_seat['director']['status'], by_seat['director']['issue_state'],
                          by_seat['director']['reason']),
                         ('unknown', 'UNKNOWN', 'issue_reference_invalid'))

    def test_missing_or_malformed_pod_data_distinguishable_from_empty_list(self):
        # Empty Pod list -> ok & complete, pod_temporary == [].
        t_empty = _TemporaryTransport(pod_reply={'schema': 'pod-models/v1', 'overlays': [], 'temporary': []})
        rc_e, out_e, _ = self._run_cli(['tasks', 'roles', 'temporary', '--json'], transport=t_empty)
        self.assertEqual(rc_e, 0)
        data_e = json.loads(out_e)
        self.assertTrue(data_e['complete'])
        self.assertTrue(data_e['sources']['pod']['ok'])
        self.assertEqual((data_e['pod_overlays'], data_e['pod_temporary']), ([], []))
        self.assertEqual(data_e['counts']['pod_temporary'], 0)

        # Unavailable or malformed Pod replies -> incomplete, pod_temporary is None (not []).
        bad_cases = (
            ('pod_exit_1', (1, b'', b'pod error'), 'pod_unavailable'),
            ('pod_missing_bin', (127, json.dumps({'status': 'unavailable', 'blocker': 'pod_executable_missing'}).encode(), b''), 'pod_executable_missing'),
            ('pod_bad_schema', {'schema': 'wrong/v1', 'overlays': [], 'temporary': []}, 'pod_temporary_malformed'),
            ('pod_missing_temp', {'schema': 'pod-models/v1', 'overlays': []}, 'pod_temporary_malformed'),
            ('pod_ended_overlay', {
                'schema': 'pod-models/v1',
                'overlays': [{'name': 'old', 'kind': 'profile', 'scope': 'host', 'until': 'manual', 'ended_at': '2026-12-11T00:00:00Z'}],
                'temporary': [],
            }, 'pod_temporary_malformed'),
        )
        for label, pod_reply, expected_code in bad_cases:
            with self.subTest(case=label):
                t_bad = _TemporaryTransport(pod_reply=pod_reply)
                rc_b, out_b, _ = self._run_cli(['tasks', 'roles', 'temporary', '--json'], transport=t_bad)
                self.assertEqual(rc_b, 1)
                data_b = json.loads(out_b)
                self.assertFalse(data_b['complete'])
                self.assertFalse(data_b['sources']['pod']['ok'])
                self.assertEqual(data_b['sources']['pod']['code'], expected_code)
                self.assertIsNone(data_b['pod_overlays'])
                self.assertIsNone(data_b['pod_temporary'])
                self.assertIsNone(data_b['counts']['pod_temporary'])

        rc_h, human_b, _ = self._run_cli(['tasks', 'roles', 'temporary'],
                                         transport=_TemporaryTransport(pod_reply=(1, b'', b'offline')))
        self.assertEqual(rc_h, 1)
        self.assertIn('unavailable (not empty)', human_b)

    def test_unreadable_state_and_read_cleanup_unknown_halt_fail_closed(self):
        # Corrupt state.json -> seat_exceptions is None (distinguishable from empty []).
        self.store.state_path.write_text('{broken', encoding='utf-8')
        rc_s, out_s, _ = self._run_cli(['tasks', 'roles', 'temporary', '--json'])
        self.assertEqual(rc_s, 1)
        data_s = json.loads(out_s)
        self.assertFalse(data_s['complete'])
        self.assertFalse(data_s['sources']['seat_exceptions']['ok'])
        self.assertEqual(data_s['sources']['seat_exceptions']['code'], 'seat_exceptions_unreadable')
        self.assertIsNone(data_s['seat_exceptions'])
        rc_sh, human_s, _ = self._run_cli(['tasks', 'roles', 'temporary'])
        self.assertEqual(rc_sh, 1)
        self.assertIn('OS seat exceptions: unavailable (not empty)', human_s)

        # Restore healthy store, record one exception, and prove ReadCleanupUnknown halts subsequent reads.
        admin2 = self.tmp / 'admin2'
        admin2.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.store = st.Store(admin2, anchor=self.tmp / 'etc/admin2/instance')
        self.store.init()
        rc_r, _, _ = self._run_cli([
            'tasks', 'roles', 'temporary', '--record',
            '--role', 'director', '--seat', 'director',
            '--route', 'claude/claude-sonnet-5-5/medium', '--issue', 'j3w1/os#751', '--json',
        ])
        self.assertEqual(rc_r, 0)

        def raise_cleanup(argv, env, kwargs):
            raise hb.ReadCleanupUnknown('transient cleanup uncertain')

        t_halt = _TemporaryTransport(gh_reply=raise_cleanup)
        rc_h, out_h, _ = self._run_cli(['tasks', 'roles', 'temporary', '--json'], transport=t_halt)
        self.assertEqual(rc_h, 1)
        data_h = json.loads(out_h)
        self.assertFalse(data_h['complete'])
        self.assertEqual(data_h['sources']['github']['code'], 'read_cleanup_unknown')
        self.assertEqual(data_h['sources']['pod']['code'], 'read_cleanup_unknown')
        self.assertIsNone(data_h['pod_temporary'])
        self.assertEqual(len(t_halt.calls), 1)


class AnalystFence1167Tests(unittest.TestCase):
    session = '11111111-2222-4333-8444-555555555555'

    def setUp(self):
        import om_core as c

        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = pathlib.Path(tmp)
        self.proc = self.root / 'proc'
        self.proc.mkdir()
        self.enterContext(patch.object(roles, '_retained_session_file', return_value=True))
        self.enterContext(patch.object(roles, 'orca_service_group_before',
                                       return_value=(4000, '/om.slice/om-workloads.slice/orca-serve.service')))
        self.registry = CoordinatorRegistry(self.root)
        self.enterContext(self.registry.reader())
        self.desk = OrcaRuns(self.registry)
        self.enterContext(patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())))
        self.enterContext(patch.object(coord, '_is_registered_repo', return_value=True))
        self.enterContext(patch.object(coord, 'analysts_root', return_value=pathlib.Path(ANALYST_ROOT)))
        self.enterContext(patch.object(coord, 'analyst_evidence_path'))
        self.enterContext(patch.object(coord, 'boot_id', return_value=RT1))
        self.enterContext(patch.object(coord, 'PROC', self.proc))
        self.enterContext(patch.object(coord, 'analyst_workspace_status_root', return_value=self.root / 'receipts'))
        self.enterContext(patch('om_pod_reads.pod_objectives_home', return_value=self.root / 'objectives'))
        self.enterContext(patch.object(roles, 'agent_executable', side_effect=lambda name: '/fixture/' + name))
        ws = f'{ANALYST_REPO_ID}::{ANALYST_ROOT}::workspace:{LAB_INST}'
        self.pane = self.desk.pane('term_lab', ANALYST_ROOT, worktreeId=ws)
        self.desk.run('run_lab', 'term_lab', 1)
        self.registry.register('run_lab', 'term_lab')
        self.enterContext(patch('om_orca_status_prune._as_owner', side_effect=lambda what: self.desk.saved_profile(what)))
        obj = coord.analyst_objective_id(ANALYST_ROOT, self.pane, 'run_lab', task='topic', workspace_id=ws)
        self.path, self.rec = _write_real_analyst(
            self.root / 'receipts', ws_inst=LAB_INST, repo='pod', task='topic', handle='term_lab',
            inc='inc-1', run_id='run_lab', obj_id=obj, tab_id='tab1', leaf_id='leaf1',
            projection={'status_task': 'topic', 'status_nonce': self.session.replace('-', '')})
        self.log = _write_pod_folder_log(self.root, 'folder-' + ANALYST_REPO_ID, obj,
                                         worktree=ANALYST_ROOT, run_id='run_lab', ws_id=ws, ws_inst=LAB_INST)
        with self.log.open('a') as log:
            print(json.dumps(dict(kind='criterion', id='c1', state='open', n=1, at='2026-12-01T00:00:01Z')), file=log)
        self.fp = dict(self.rec, project='pod', task='topic', workspace={'displayName': 'topic'},
                       analysts_root=ANALYST_ROOT)
        self.enterContext(patch.object(coord, '_analyst_workspace_status_dir', return_value=self.path.parent))

    def recover(self):
        return coord.relink_restored_analysts(native=self.desk, status_root=self.root / 'receipts',
                                              proc=self.proc, effect_check=lambda: None)

    def test_analyst_recovery_closes_only_the_proved_old_placeholder(self):
        for case in ('exact', 'different leaf', 'split tab', 'foreign Run', 'unfenced survivor'):
            with self.subTest(case=case):
                self.setUp()
                desk = self.desk
                workspace = self.rec['workspace_id']
                del desk.panes['term_lab']
                live = desk.pane('term_lab-live', ANALYST_ROOT, worktreeId=workspace,
                                 tabId='tab-new', leafId='leaf-new', incarnationId='inc-new')
                old = desk.pane('term_lab-sleeping', ANALYST_ROOT, worktreeId=workspace,
                                tabId='tab1', leafId='leaf1', connected=False, incarnationId=None,
                                ptyId=None, verdict='exited', writable=False)
                desk.run('run_lab', live['handle'], 1, 'tab-new:leaf-new')
                self.registry.register('run_lab', live['handle'])
                if case == 'different leaf':
                    old['leafId'] = 'leaf-unrelated'
                elif case == 'split tab':
                    desk.pane('term_split', '/elsewhere', worktreeId='other-ws', tabId='tab1', leafId='leaf-other')
                elif case == 'foreign Run':
                    desk.run('run_foreign', old['handle'], 1)

                def close(words):
                    self.assertIn(old['handle'], words)
                    del desk.panes[old['handle']]
                    return desk.reply(closed=True)

                desk.before['terminal', 'close'] = close
                process = dict(pid=4321, start_ticks='44')
                proof = (process, self.session, case != 'unfenced survivor')
                with (patch.object(coord, '_analyst_provider', return_value=proof),
                      patch.object(coord, 'stopped_analyst_twins', return_value=[])):
                    result = self.recover()
                item = result['items'][0]
                closes = [words for words in desk.calls if words[:2] == ('terminal', 'close')]
                if case == 'exact':
                    self.assertTrue(result['ok'], item)
                    self.assertEqual((item['status'], item['handle'], item['closed_restored_tabs']),
                                     ('back', live['handle'], [old['handle']]))
                    self.assertEqual(len(closes), 1)
                    self.assertIn(old['handle'], closes[0])
                    self.assertIn(live['handle'], desk.panes)
                else:
                    self.assertEqual(item['status'], 'held')
                    self.assertEqual(closes, [])
                    self.assertFalse(desk.uses())

    def test_reused_analyst_handle_holds_before_closing_a_former_pane(self):
        desk = self.desk
        workspace = self.rec['workspace_id']
        live = desk.pane('term_lab', ANALYST_ROOT, worktreeId=workspace, incarnationId='inc-changed',
                         tabId='tab-changed', leafId='leaf-changed')
        old = desk.pane('term_lab-sleeping', ANALYST_ROOT, worktreeId=workspace,
                        tabId='tab1', leafId='leaf1', connected=False, incarnationId=None, ptyId=None,
                        verdict='exited', writable=False)
        desk.run('run_lab', live['handle'], 1, 'tab-changed:leaf-changed')

        def close(_words):
            del desk.panes[old['handle']]
            return desk.reply(closed=True)

        desk.before['terminal', 'close'] = close
        with patch.object(coord, '_analyst_provider', return_value=(self.rec['process'], self.session, True)):
            item = self.recover()['items'][0]

        self.assertEqual((item['status'], item['code']), ('held', 'analyst_terminal_unknown'))
        self.assertIn(old['handle'], desk.panes)
        self.assertFalse(any(words[:2] == ('terminal', 'close') for words in desk.calls))
        self.assertFalse(desk.uses())

    def stopped(self, pid, argv):
        path = self.proc / str(pid)
        path.mkdir()
        (path / 'stat').write_text(f'{pid} (provider) T 1 2 3 4 5 ' + '0 ' * 13 + '42')
        (path / 'cgroup').write_text('0::/om.slice/om-workloads.slice/orca-serve.service\n')
        (path / 'cwd').symlink_to(ANALYST_ROOT)
        (path / 'cmdline').write_bytes(('\0'.join(argv) + '\0').encode())
        (path / 'environ').write_bytes(b'ORCA_TERMINAL_HANDLE=term_lab\0ORCA_PANE_KEY=tab1:leaf1\0')
        return path

    def test_stopped_shell_and_mcp_in_claude_group_do_not_hide_the_twin(self):
        self.stopped(41, ['/usr/bin/zsh', '-l'])
        self.stopped(42, ['om-browser-mcp'])
        self.stopped(43, ['claude', '--resume', self.session])

        def provider(pid, **kwargs):
            if pid != 43:
                raise roles.RecordError('The native provider executable is not an installed Claude version.')
            return {'pid': pid, 'start_ticks': '42'}

        with patch.object(roles, 'provider_process', side_effect=provider), \
                patch('om_orca_restart._current_claude_session', return_value=self.session):
            self.assertEqual(coord.stopped_analyst_twins(self.rec, self.pane, proc=self.proc), [provider(43)])
        with patch.object(roles, 'provider_process', side_effect=roles.RecordError('Process changed.')), \
                self.assertRaises(roles.RecordError):
            coord.stopped_analyst_twins(self.rec, self.pane, proc=self.proc)

    def test_orca_claude_effort_is_drift_only_for_the_retained_analyst_session(self):
        argv = ['claude', '--plugin-dir', '/fixture/orca-agent-view', '--dangerously-skip-permissions',
                '--effort', 'high', '--resume', self.session]
        with patch.object(roles, '_reopened_provider', return_value=(self.rec['process'], argv)), \
                patch('om_orca_restart._current_claude_session', return_value=self.session) as current:
            for effort in ('low', 'xhigh'):
                rec = dict(self.rec, route=dict(self.rec['route'], effort=effort))
                with self.subTest(effort=effort):
                    self.assertFalse(coord._analyst_provider(self.desk, RT1, rec, self.pane, proc=self.proc)[2])
            current.return_value = RT2
            with self.assertRaises(roles.RoleProblem):
                coord._analyst_provider(self.desk, RT1, rec, self.pane, proc=self.proc)

    def test_restored_codex_with_trailing_resume_identifies_only_its_stopped_twin(self):
        binary = self.root / 'codex'
        binary.touch()
        rec = dict(self.rec, route=dict(agent='codex', model='gpt-6.3-astra', effort='high'))
        for pid, session in ((41, self.session), (42, RT2)):
            path = self.stopped(pid, [str(binary), '--no-daemon', '-c', 'model="gpt-6.3-astra"', 'resume', session])
            (path / 'exe').symlink_to(binary)
        with patch.object(coord, 'codex_runtime_paths', return_value=(None, binary)):
            self.assertEqual(coord.stopped_analyst_twins(rec, self.pane, proc=self.proc), [dict(pid=41, start_ticks='42')])

    def test_restored_codex_display_needs_matching_resume_and_rollout_and_never_proves_fence(self):
        route = dict(agent='codex', model='gpt-6.3-astra', effort='high')
        rec = dict(self.rec, route=route, provider_session=self.session, projection={})
        self.pane['agentIdentity'] = 'codex'
        seat = dict(kind='analyst', status='BACK', project='pod', route=route, handle='term_lab')
        argv = ['/fixture/codex', '--no-daemon', '-c', 'model="gpt-6.3-astra"', 'resume', self.session]
        tail = ['› Ask Codex to do anything', 'GPT-6.3-Astra high · ~/.local/share/ce-dev-analysts · 94% left',
                '← for agents · ? for shortcuts']
        self.desk.before['terminal', 'read'] = lambda _: self.desk.reply(terminal={
            'handle': 'term_lab', 'tail': tail, 'source': 'screen', 'limited': False, 'truncated': False})

        def report(args):
            with patch.object(roles, '_reopened_provider', return_value=(rec['process'], args)):
                return sr._check_analyst_launch(seat, rec, lambda: {}, self.desk, RT1, self.desk.panes)

        with self.subTest('report'):
            self.assertEqual(report(argv)['status'], 'DRIFTED')
        with self.subTest('exit'):
            roles.require_exit_session(self.desk, RT1, self.pane, argv, rec['process'], rec, route)
        for args in (argv[:-2], [*argv[:-1], RT2], [*argv, 'resume', RT2]):
            self.assertEqual(report(args)['status'], 'UNKNOWN')
        with patch.object(roles, '_retained_session_file', return_value=False):
            self.assertEqual(report(argv)['status'], 'UNKNOWN')
        full = coord.codex_start_arguments(argv[0], route['model'], route['effort']) + roles.role_mcp_flags('analyst', 'codex')
        self.assertNotEqual(report([argv[0], 'resume', self.session, *full[1:]])['status'], 'BACK')
        for conflicting in ('GPT-6.3-Astra high · ' + RT2, 'GPT-6.3-Astra low · ~/workspace'):
            tail[1] = conflicting
            self.assertEqual(report(argv)['status'], 'UNKNOWN')

    def test_analyst_report_keeps_malformed_settings_unknown_and_accepts_both_cadences(self):
        seat = dict(kind='analyst', status='BACK', project='pod', route=self.rec['route'], handle='term_lab')
        args = coord._claude_seat_argv('claude', 'analyst', self.rec['route'], 'pod', self.rec['projection'],
                                       self.session, topic=self.rec['topic'], resume=True)
        launch = dict(argv=args, session=self.session, scope=['none'], terminal=self.pane, process=self.rec['process'])
        idx = args.index('--settings') + 1
        settings = json.loads(args[idx])
        for cadence in (None, 1, 10, 42):
            with self.subTest(cadence=cadence):
                settings['statusLine']['refreshInterval'] = cadence
                args[idx] = json.dumps(settings) if cadence else '{'
                item = sr._check_claude_launch(seat, self.rec, lambda: {'term_lab': launch})
                expected = ('BACK', 'unknown') if not cadence else (
                    ('DRIFTED', 'drifted') if cadence == 42 else ('BACK', 'verified'))
                self.assertEqual((item['status'], item['launch_settings']), expected)

    def test_analyst_recovery_preserves_both_status_cadences_only_with_the_full_catalog(self):
        args = coord._claude_seat_argv('claude', 'analyst', self.rec['route'], 'pod', self.rec['projection'],
                                       self.session, topic=self.rec['topic'], resume=True)
        idx = args.index('--settings') + 1
        settings = json.loads(args[idx])
        with patch.object(roles, '_reopened_provider', return_value=(self.rec['process'], args)), \
                patch('om_orca_restart._current_claude_session', return_value=self.session):
            for cadence in (1, 10, 42):
                with self.subTest(cadence=cadence):
                    settings['statusLine']['refreshInterval'] = cadence
                    args[idx] = json.dumps(settings)
                    fenced = coord._analyst_provider(self.desk, RT1, self.rec, self.pane, proc=self.proc)[2]
                    self.assertEqual(fenced, cadence in (1, 10))
            settings['statusLine']['refreshInterval'] = 1
            settings['statusLine']['command'] += ' changed'
            args[idx] = json.dumps(settings)
            self.assertFalse(coord._analyst_provider(self.desk, RT1, self.rec, self.pane, proc=self.proc)[2])

    def test_exiting_analyst_waits_for_orca_after_session_unlink_and_process_exit(self):
        process = self.rec['process']
        pid = process['pid']
        orca = self.proc / '4000'
        orca.mkdir()
        (orca / 'stat').write_text('4000 (orca) S 1 0 0 0 0 ' + '0 ' * 13 + '1')
        provider = self.stopped(pid, ['claude', '--resume', self.session])
        (orca / 'cmdline').write_bytes(b'orca\0')
        (orca / 'fd').mkdir()
        (provider / 'fd').mkdir()
        (provider / 'stat').write_text(f'{pid} (claude) S 4000 2 3 4 2 ' + '0 ' * 13 + process['start_ticks'])
        (provider / 'exe').touch()
        session = self.root / '.claude' / 'sessions' / f'{pid}.json'
        session.parent.mkdir(parents=True, mode=0o700)
        info = dict(kind='interactive', pid=pid, procStart=process['start_ticks'], cwd=ANALYST_ROOT, sessionId=self.session)
        session.write_text(json.dumps(info))
        session.chmod(0o600)
        self.desk.before['terminal', 'wait'] = lambda _: self.desk.reply(wait={'satisfied': True})
        self.desk.before['terminal', 'read'] = lambda _: self.desk.reply(terminal={
            'handle': 'term_lab', 'source': 'screen', 'limited': False, 'truncated': False,
            'tail': ['─' * 30, '❯', '─' * 30, 'status']})
        self.desk.before['terminal', 'send'] = lambda _: self.desk.reply(send={'accepted': True})
        with patch.object(roles.c, 'HOME', self.root), \
                patch.object(roles.c, 'env_values', return_value={'CLAUDE_CONFIG_DIR': str(session.parent.parent)}), \
                patch.object(roles, 'agent_executable', return_value=str(provider / 'exe')):
            self.assertEqual(self.recover()['items'][0]['code'], 'analyst_attempt_pending')
            attempt = self.path.parent / coord._ANALYST_RECOVERY_ATTEMPT
            retained = attempt.read_bytes()
            self.assertEqual(json.loads(retained)['stage'], 'exiting')
            session.write_text(json.dumps(dict(info, sessionId=RT2)))
            held = self.recover()['items'][0]
            self.assertEqual((held['code'], held['waiting']), ('rebind_session_mismatch', False))
            session.unlink()
            for stage in ('session unlinked', 'process exited'):
                with self.subTest(stage=stage):
                    if stage == 'process exited':
                        (provider / 'stat').unlink()
                    item = self.recover()['items'][0]
                    self.assertEqual((item['code'], item['waiting']), ('analyst_attempt_pending', True))
                    self.assertEqual(attempt.read_bytes(), retained)
        sends = [call[call.index('--text') + 1] for call in self.desk.calls if call[:2] == ('terminal', 'send')]
        self.assertEqual(sends, ['/exit'])
        self.assertFalse(self.desk.uses())

    def test_analyst_launch_captures_codex_session_through_launch_adapter(self):
        route = dict(agent='codex', model='gpt-6.3-astra', effort='high')
        rec = dict(self.rec, route=route, provider_session=None, projection={})
        selector = rec['workspace_selector']
        ident = dict(handle='term_lab', workspace_selector=selector)
        self.pane.update(agentIdentity='codex')
        with patch.object(coord, '_validate_analysts_root_dir', return_value=ANALYST_ROOT), \
                patch.object(coord, 'analyst_folder_placement', return_value=self.fp), \
                patch.object(coord, '_startup_shell_snapshot', return_value=(None, None)), \
                patch.object(coord, '_await_analyst_exec_wake', return_value=rec['process']['pid']), \
                patch.object(coord, '_local_call', side_effect=[dict(terminal=self.pane), {}, dict(terminal=self.pane)]), \
                patch.object(coord, 'read_folder_analyst_seat', return_value=(rec, ident)), \
                patch.object(coord, '_capture_analyst_codex_session') as capture:
            coord._launch_analyst_pane(selector, 'term_shell', route, repo='pod', task='topic', dispatcher='director',
                                       scope='default', topic_title=None, native=self.desk)
        capture.assert_called_once_with(rec, self.pane, native=self.desk)

    def test_exact_open_objective_is_required_before_recovery(self):
        self.assertEqual(coord._analyst_lineage(self.rec), self.session)
        with self.log.open('a') as log:
            print(json.dumps(dict(kind='criterion', id='c1', state='met', n=2, at='2026-12-01T00:00:02Z')), file=log)
        with self.assertRaises(coord.Refused):
            coord._analyst_lineage(self.rec)

    def test_after_exit_fresh_inventory_and_receipt_are_required_even_without_dead_tabs(self):
        for change in ('runtime', 'incomplete', 'pane', 'receipt'):
            with self.subTest(change=change):
                self.setUp()
                sent = []

                def after_exit(words):
                    sent.append(words[words.index('--text') + 1])
                    self.desk.panes.clear()
                    self.desk.run('run_lab', None, 1)
                    if change == 'runtime':
                        self.desk.before['terminal', 'list'] = lambda _: OrcaRuns(None, RT2).orca('terminal', 'list')
                    elif change == 'incomplete':
                        self.desk.before['terminal', 'list'] = lambda _: self.desk.reply(terminals=[], truncated=True)
                    elif change == 'pane':
                        self.desk.pane('term_helper', ANALYST_ROOT, worktreeId=self.rec['workspace_id'])
                    else:
                        self.path.write_text(json.dumps(dict(self.rec, topic_title='Changed')))
                    return self.desk.reply(send={'accepted': True})

                self.desk.before['terminal', 'send'] = after_exit
                self.desk.before['terminal', 'wait'] = lambda _: self.desk.reply(wait={'satisfied': True})
                self.desk.before['terminal', 'read'] = lambda _: self.desk.reply(terminal={
                    'handle': 'term_lab', 'source': 'screen', 'limited': False, 'truncated': False,
                    'tail': ['─' * 30, '❯', '─' * 30, 'status']})
                with patch.object(roles, '_reopened_provider', return_value=(
                        self.rec['process'], ['claude', '--resume', self.session])), \
                        patch('om_orca_restart._current_claude_session', return_value=self.session), \
                        patch.object(coord, '_prove_coordinator_session_absent', return_value=True):
                    result = self.recover()
                self.assertEqual(sent, ['/exit'])
                self.assertFalse(result['ok'])
                self.assertFalse(any(words[:2] == ('terminal', 'create') for words in self.desk.calls))

    def test_same_handle_and_restored_handle_require_current_provider_session(self):
        with patch.object(roles, '_reopened_provider', return_value=(self.rec['process'], ['claude', '--resume', self.session])), \
                patch('om_orca_restart._current_claude_session', return_value=RT2):
            for name in ('term_lab', 'term_restored'):
                with self.subTest(name=name):
                    self.pane.update(handle=name)
                    self.desk.panes = {name: self.pane}
                    self.desk.run('run_lab', name, 1)
                    result = self.recover()
                    self.assertEqual(result['items'][0]['status'], 'held')
                    self.assertEqual(json.loads(self.path.read_text()), self.rec)
                    self.assertFalse(self.desk.uses())

    def test_replacement_rechecks_inventory_even_when_initially_empty(self):
        self.desk.panes.clear()
        reads = []

        def inventory(_):
            reads.append(1)
            if len(reads) == 3:
                self.desk.panes['term_lab'] = self.pane

        self.desk.before['terminal', 'list'] = inventory
        with patch.object(coord, '_prove_coordinator_session_absent', return_value=True):
            out = self.recover()
        self.assertGreaterEqual(len(reads), 3)
        self.assertEqual(out['items'][0]['status'], 'held')
        self.assertFalse(any(call[:2] == ('terminal', 'create') for call in self.desk.calls))

    def test_published_analyst_waits_for_provider_then_reclaims_run_from_former_terminal(self):
        import shlex

        self.desk.panes.clear()  # The Run still names term_lab.
        process = dict(pid=9876, start_ticks='6789')
        argv = []

        def create(words):
            pane = self.desk.pane('term_new', ANALYST_ROOT, worktreeId=self.rec['workspace_id'], agentIdentity=None)
            command = shlex.split(words[words.index('--command') + 1])
            with coord._analyst_workspace_lock(self.rec['workspace_id']) as fd:
                topic, session, projection = coord._consume_analyst_fence(
                    fd, coord._read_analyst_attempt(fd), command[command.index('--launch-ticket') + 1],
                    self.fp, coord.analyst_terminal_binding(pane), process, self.rec['route'], self.rec['dispatcher_role'],
                    self.rec.get('analyst_scope', coord.DEFAULT_ANALYST_SCOPE), self.root)
            argv.extend(coord._claude_seat_argv('claude', 'analyst', self.rec['route'], 'pod', projection,
                                                session, topic=topic, resume=True))
            return self.desk.reply(terminal=pane)

        self.desk.before['terminal', 'create'] = create
        self.desk.before['terminal', 'wait'] = lambda _: self.desk.reply(wait={'satisfied': False})
        with patch.object(coord, '_prove_coordinator_session_absent', return_value=True), \
                patch.object(coord, '_check_cross_workspace_repo_task_claims'), \
                patch.object(coord, 'analyst_pane_matches', return_value=True), \
                patch.object(coord, '_LocalOrcaAdapter', return_value=self.desk), \
                patch.object(roles, '_reopened_provider', return_value=(process, argv)) as provider, \
                patch('om_orca_restart._current_claude_session', return_value=None) as session:
            first = self.recover()['items'][0]
            with self.subTest('identity pending'):
                self.assertEqual((first['code'], first.get('waiting')), ('analyst_attempt_pending', True))
            self.desk.panes['term_new']['agentIdentity'] = 'claude'
            provider.side_effect = roles.RoleProblem('held', 'rebind_process_unverified', 'Still starting.')
            with self.subTest('process pending'):
                self.assertTrue(self.recover()['items'][0]['waiting'])
            provider.side_effect = None
            with self.subTest('session pending'):
                self.assertTrue(self.recover()['items'][0]['waiting'])
            session.return_value = RT2
            with self.subTest('foreign session'):
                held = self.recover()['items'][0]
                self.assertEqual((held['code'], held['waiting']), ('rebind_session_mismatch', False))
            self.assertFalse(self.desk.uses())
            session.return_value = self.session
            result = self.recover()
            self.assertTrue(result['ok'], result)
            self.assertEqual(len(self.desk.uses()), 1)
            self.assertEqual(self.desk.held_by('term_new')['id'], 'run_lab')
            self.assertEqual(sum(call[:2] == ('terminal', 'create') for call in self.desk.calls), 1)
            self.assertFalse((self.path.parent / coord._ANALYST_RECOVERY_ATTEMPT).exists())

    def test_real_fence_cli_consumes_attempt_outside_parent_lock_and_restores_catalog(self):
        import shlex

        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent), contextlib.ExitStack() as stack:
                self.setUp()
                if agent == 'codex':
                    self.rec.update(route=dict(agent=agent, model='gpt-6.2-sol', effort='high'), projection={})
                    self.path.write_text(json.dumps(self.rec))
                self.desk.panes.clear()
                self.desk.run('run_lab', None, 1)
                args = []
                process = {'pid': 9876, 'start_ticks': '6789'}
                for cm in (
                    patch.object(coord, '_require_analyst_folder'), patch.object(coord, 'analyst_pane_matches', return_value=True),
                    patch.object(coord, 'identity', return_value=process), patch.object(coord, '_LocalOrcaAdapter', return_value=self.desk),
                    patch.object(coord, 'analyst_folder_placement', return_value=self.fp),
                    patch.object(coord, '_check_cross_workspace_repo_task_claims'),
                    patch.object(coord, '_prove_coordinator_session_absent', return_value=True),
                    patch.object(coord, '_write_analyst_failure'), patch.object(coord, 'require_pod_folder_support'),
                    patch.object(pathlib.Path, 'cwd', return_value=pathlib.Path(ANALYST_ROOT)),
                    patch.object(coord, '_local_call', side_effect=lambda _, *a, **kw: self.desk.orca(*a)['result']),
                    patch.object(roles, '_reopened_provider', side_effect=lambda *a, **kw: (process, args)),
                    patch('om_orca_restart._current_claude_session', return_value=self.session),
                    patch('os.execve', side_effect=lambda exe, argv, env: args.extend(argv)),
                    patch.dict(os.environ, ORCA_TERMINAL_HANDLE='term_new'),
                ):
                    stack.enter_context(cm)

                def create(words):
                    pane = self.desk.pane('term_new', ANALYST_ROOT, worktreeId=self.rec['workspace_id'], agentIdentity=None)
                    command = shlex.split(words[words.index('--command') + 1])
                    self.assertIn('--fence-in-place', command)
                    with coord._analyst_workspace_lock(self.rec['workspace_id']) as fd:
                        self.assertIsNotNone(coord._read_analyst_attempt(fd))
                    self.assertIsNone(coord.main(command[command.index('start'):]))
                    pane.update(agentIdentity=agent)
                    return self.desk.reply(terminal=pane)

                def wait(_):
                    with coord._analyst_workspace_lock(self.rec['workspace_id']):
                        return self.desk.reply(wait={'satisfied': True})

                self.desk.before['terminal', 'create'] = create
                self.desk.before['terminal', 'wait'] = wait
                self.desk.before['terminal', 'read'] = lambda _: self.desk.reply(terminal={
                    'handle': 'term_new', 'tail': ['›', 'gpt-6.2-sol high · ' + self.session],
                    'truncated': False, 'limited': False, 'source': 'screen'})
                out = self.recover()
                self.assertTrue(out['ok'], out)
                self.assertEqual(args[args.index('--resume' if agent == 'claude' else 'resume') + 1], self.session)
                if agent == 'claude':
                    settings = json.loads(args[args.index('--settings') + 1])
                    self.assertNotIn('advisorModel', settings)
                    self.assertIn('statusline_main', settings['statusLine']['command'])
                    self.assertEqual(set(settings['permissions']['deny']), {'mcp__om-browser'})
                else:
                    self.assertIn('mcp_servers.om-browser.enabled=false', args)
                saved = json.loads(next(self.path.parent.glob('*.analyst')).read_text())
                self.assertEqual((saved['provider_session'], saved['objective']), (self.session, self.rec['objective']))
                self.assertEqual(saved['terminal']['handle'], 'term_new')

    def test_only_stopped_same_pane_session_and_cwd_is_signalled_by_pinned_pid(self):
        import signal

        for pid, state, cwd, session in ((41, 'T', ANALYST_ROOT, self.session), (42, 'S', ANALYST_ROOT, self.session),
                                         (43, 'T', '/elsewhere', self.session), (44, 'T', ANALYST_ROOT, RT2)):
            path = self.proc / str(pid)
            path.mkdir()
            (path / 'stat').write_text(f'{pid} (claude) {state} 1 2 3 4 5 ' + '0 ' * 13 + '42')
            (path / 'cwd').symlink_to(cwd)
            (path / 'cmdline').write_bytes(b'claude\0--resume\0' + session.encode() + b'\0')
            (path / 'environ').write_bytes(b'ORCA_TERMINAL_HANDLE=term_lab\0ORCA_PANE_KEY=tab1:leaf1\0')
        with patch.object(roles, 'provider_process', side_effect=lambda pid, **kw: {'pid': pid, 'start_ticks': '42'}), \
                patch('om_orca_restart._current_claude_session', side_effect=lambda p, _: RT2 if p['pid'] == 44 else self.session), \
                patch.object(os, 'pidfd_open', side_effect=lambda pid: os.open(self.proc / str(pid), os.O_RDONLY)) as pin, \
                patch.object(signal, 'pidfd_send_signal') as send:
            twins = coord.stopped_analyst_twins(self.rec, self.pane, proc=self.proc)
            self.assertEqual([row['pid'] for row in twins], [41])
            coord._clear_analyst_twins(self.rec, self.pane, proc=self.proc, effect_check=lambda: None)
            pin.assert_called_once_with(41)
            self.assertEqual(send.call_count, 1)

    def test_codex_launch_captures_its_session_from_the_exact_receipt_and_live_footer(self):
        route = dict(agent='codex', model='gpt-6.2-sol', effort='high')
        coord.write_analyst_launch(self.path, self.rec['terminal'], self.rec['process'], route, {}, None,
                                   run_binding=('run_lab', 1), objective_id=self.rec['objective'],
                                   evidence_dir='analysts/topic', folder_placement=self.fp)
        fresh = json.loads(self.path.read_bytes())
        self.assertIsNone(coord._analyst_record_session(fresh))
        self.pane.update(agentIdentity='codex')
        self.desk.before['terminal', 'read'] = lambda _: self.desk.reply(terminal={
            'handle': 'term_lab', 'tail': ['›', 'gpt-6.2-sol high · ' + self.session],
            'source': 'screen', 'limited': False, 'truncated': False})
        with patch.object(coord, 'analyst_provider_matches', return_value=True):
            coord._capture_analyst_codex_session(fresh, self.pane, native=self.desk)
        self.assertEqual(json.loads(self.path.read_bytes())['provider_session'], self.session)

    def test_codex_readback_needs_its_catalog_and_no_stopped_twin(self):
        route = dict(agent='codex', model='gpt-6.2-sol', effort='high')
        rec = dict(self.rec, projection={}, route=route)
        self.pane['agentIdentity'] = 'codex'
        seat = dict(kind='analyst', status='BACK', project='pod', route=route, handle='term_lab')
        args = coord.codex_start_arguments('codex', route['model'], route['effort']) + roles.role_mcp_flags('analyst', 'codex')
        self.desk.before['terminal', 'read'] = lambda _: self.desk.reply(terminal={
            'handle': 'term_lab', 'tail': ['›', 'gpt-6.2-sol high · ' + self.session],
            'source': 'screen', 'limited': False, 'truncated': False})
        for argv, twins in ((args, []), (args[:-2], []), (args, [rec['process']])):
            with self.subTest(twins=twins, arguments=len(argv)), \
                    patch.object(roles, '_reopened_provider', return_value=(rec['process'], argv)), \
                    patch.object(coord, 'stopped_analyst_twins', return_value=twins):
                result = sr._check_analyst_launch(seat, rec, lambda: {}, self.desk, RT1, self.desk.panes)
                self.assertEqual(result['status'], 'DRIFTED' if twins or argv != args else 'BACK')

    def test_report_needs_full_settings_and_no_stopped_twin(self):
        seat = dict(kind='analyst', status='BACK', project='pod', route=self.rec['route'], handle='term_lab')
        args = coord._claude_seat_argv('claude', 'analyst', self.rec['route'], 'pod', self.rec['projection'],
                                       self.session, topic=self.rec['topic'], resume=True)
        launch = dict(argv=args, session=self.session, scope=['none'], terminal=self.pane, process=self.rec['process'])
        settings = json.loads(args[args.index('--settings') + 1])
        for key, twin in (('promptSuggestionEnabled', False), ('statusLine', False),
                          (None, True), (None, False)):
            with self.subTest(key=key, twin=twin), patch.object(coord, 'stopped_analyst_twins', create=True,
                                                               return_value=[{'pid': 42}] if twin else []):
                args[args.index('--settings') + 1] = json.dumps({k: v for k, v in settings.items() if k != key})
                out = sr._check_claude_launch(seat, self.rec, lambda: {'term_lab': launch})
                self.assertEqual(out['status'], 'DRIFTED' if key or twin else 'BACK')

    def test_an_analyst_still_running_with_an_advisor_is_not_drifted(self):
        """#1289: only advisorModel is ignored in a live launch; any other difference still counts."""
        seat = dict(kind='analyst', status='BACK', project='pod', route=self.rec['route'], handle='term_lab')
        args = coord._claude_seat_argv('claude', 'analyst', self.rec['route'], 'pod', self.rec['projection'],
                                       self.session, topic=self.rec['topic'], resume=True)
        index = args.index('--settings') + 1
        settings = json.loads(args[index])
        for change, same in (({'advisorModel': 'claude-fable-5-2'}, True), ({'unexpectedSetting': 1}, False),
                             ({'advisorModel': 'claude-fable-5-2', 'unexpectedSetting': 1}, False)):
            with self.subTest(change=change):
                live = [*args]
                live[index] = json.dumps({**settings, **change})
                launch = dict(argv=live, session=self.session, scope=['none'], terminal=self.pane,
                              process=self.rec['process'])
                with patch.object(coord, 'stopped_analyst_twins', return_value=[]):
                    out = sr._check_claude_launch(seat, self.rec, lambda: {'term_lab': launch})
                self.assertEqual((out['status'], 'advisor' in out), ('BACK' if same else 'DRIFTED', False))
                with patch.object(roles, '_reopened_provider', return_value=(self.rec['process'], live)), \
                        patch.object(roles, 'require_exit_session'):
                    fenced = coord._analyst_provider(self.desk, RT1, self.rec, self.pane, proc=self.proc)[2]
                self.assertEqual(fenced, same)

    def test_extra_blocked_mcp_server_counts_as_verified_for_analyst_while_settled_lead_stays_unknown(self):
        """#109 point 4: Analyst blocking extra MCP servers counts as verified and notes how many; settled lead stays UNKNOWN."""
        # 1. Analyst with 1 extra blocked MCP server -> verified + 'blocks 1 more than required'.
        seat = dict(kind='analyst', status='BACK', project='pod', route=self.rec['route'], handle='term_lab')
        args = coord._claude_seat_argv('claude', 'analyst', self.rec['route'], 'pod', self.rec['projection'],
                                       self.session, topic=self.rec['topic'], resume=True)
        index = args.index('--settings') + 1
        settings = json.loads(args[index])
        base_deny = list(settings['permissions']['deny'])

        def check_analyst(new_perms):
            live = [*args]
            live[index] = json.dumps({**settings, 'permissions': new_perms})
            launch = dict(argv=live, session=self.session, scope=['none'], terminal=self.pane,
                          process=self.rec['process'])
            with patch.object(coord, 'stopped_analyst_twins', return_value=[]):
                return sr._check_claude_launch(seat, self.rec, lambda: {'term_lab': launch})

        with self.subTest('analyst blocks 1 more than required'):
            out = check_analyst({**settings['permissions'], 'deny': [*base_deny, 'mcp__extra_server']})
            self.assertEqual((out['status'], out['launch_settings']), ('BACK', 'verified'), out)
            self.assertIn('blocks 1 more than required', out.get('detail') or '')

        with self.subTest('analyst missing a required block still drifts'):
            out = check_analyst({**settings['permissions'], 'deny': base_deny[:-1]})
            self.assertEqual((out['status'], out['reason']), ('DRIFTED', 'claude_launch_settings_drifted'), out)

        with self.subTest('analyst with extra allow rule still drifts'):
            out = check_analyst({**settings['permissions'], 'deny': [*base_deny, 'mcp__extra_server'],
                                 'allow': ['Bash(*)']})
            self.assertEqual((out['status'], out['reason']), ('DRIFTED', 'claude_launch_settings_drifted'), out)

        with self.subTest('analyst with unhashable deny entry still drifts cleanly'):
            out = check_analyst({**settings['permissions'], 'deny': [*base_deny, {'bad': 1}]})
            self.assertEqual((out['status'], out['reason']), ('DRIFTED', 'claude_launch_settings_drifted'), out)

        # 2. Settled standing lead with 1 extra block in --disallowed-tools stays UNKNOWN / rebind_launch_unverified.
        lead_route = roles.default_route('lead', 'os')
        lead_rec = {'role': 'lead', 'project': 'os', 'worktree': '/home/j3w1/worktrees/os/lead',
                    'run': 'run_lead109', 'state': 'live', 'provider_session': self.session,
                    'effective_route': lead_route, 'status_nonce': self.rec['projection']['status_nonce']}
        lead_args = coord._claude_seat_argv('claude', 'lead', lead_route, 'os', lead_rec, self.session, resume=True)
        disallowed_idx = lead_args.index('--disallowed-tools') + 1
        extra_lead_args = [*lead_args]
        extra_lead_args[disallowed_idx] = extra_lead_args[disallowed_idx] + ',mcp__extra_one'
        with self.subTest('settled lead with extra block stays UNKNOWN rebind_launch_unverified'):
            with self.assertRaises(roles.RoleProblem) as ctx:
                roles._rebind_invocation('lead', 'claude', extra_lead_args)
            self.assertEqual(ctx.exception.code, 'rebind_launch_unverified')
            with patch.object(roles, 'standing_role_process', side_effect=ctx.exception):
                lead_seat = sr._proved_standing_seat(lead_rec, {}, lambda _: {}, lambda *_: {})
            self.assertEqual((lead_seat['status'], lead_seat['reason']), ('UNKNOWN', 'rebind_launch_unverified'))

    def test_operation_show_shortens_large_lists_without_dropping_state_or_error(self):
        """#109 point 3: operation.show shortens long and many small lists to fit the peer limit, preserving state/error/next_step."""
        import copy
        import om_admin
        import om_admin_callers as callers

        small = {'id': 'op-small', 'state': 'succeeded', 'role_result': {'items': [1, 2]}}
        self.assertEqual(callers._fit_operation_reply(small, 'op-small', limit=4096), small)

        # Real operation.show path via operation_internal -> _read -> _fit_operation_reply.
        binding = {'kind': 'role', 'target': {'role': 'director', 'project': 'os'}, 'runtime': {'task': 'Director'}}
        big_op = {
            'id': 'op-big123',
            'verified_caller': {'caller': binding},
            'maintenance': {
                'coordinators': [{'label': f'coordinator os/issue-{i}', 'detail': 'x' * 80} for i in range(120)],
            },
            'role_result': {'seats': [{'seat': f'lead:p{i}', 'detail': 's' * 60} for i in range(60)]},
        }
        dup_view = {
            'id': 'op-big123',
            'state': 'failed',
            'error': 'seat_recovery_incomplete',
            'message': 'One seat did not return.',
            'next_step': 'Run reconcile apply.',
            'result': {'entries': [{'k': f'entry-{i}', 'v': 'r' * 60} for i in range(60)]},
            'op': {'role_result': {'seats': [{'seat': f'lead:p{i}', 'detail': 's' * 60} for i in range(60)]}},
        }
        fake_admin = SimpleNamespace(
            store=SimpleNamespace(read=lambda op_id: big_op),
            duplicate=lambda op: copy.deepcopy(dup_view),
        )
        with (patch.object(om_admin, 'REPLY_LIMIT', 2048),
              patch.object(callers, '_role_sender', return_value={'role': 'director', 'project': 'os'}),
              patch.object(callers, 'recipient_binding', return_value=binding),
              patch.object(callers, '_native_check')):
            resp = callers.operation_internal(
                fake_admin,
                {'v': 1, 'op': 'operation.show', 'sender': 'term_dir', 'id': 'op-big123'},
                {'kind': 'orca-question'},
                peer={'uid': 0, 'pid': 1},
                flow=object(),
            )
        self.assertTrue(resp['ok'])
        fitted = resp['result']
        self.assertLessEqual(len((json.dumps(resp) + '\n').encode()), 2048)
        self.assertEqual((fitted['state'], fitted['error'], fitted['message'], fitted['next_step']),
                         ('failed', 'seat_recovery_incomplete', 'One seat did not return.', 'Run reconcile apply.'))
        self.assertTrue(fitted['truncated'])
        self.assertGreater(fitted['omitted_items'], 0)
        self.assertIn('sudo omctl host admin show op-big123 --json', fitted['full_record_hint'])

        # 5,000 small lists: fits under budget by replacing largest payload root after step cap, bounded call count.
        many_lists = {
            'id': 'op-many5000',
            'state': 'succeeded',
            'error': None,
            'message': 'Done.',
            'next_step': 'Review output.',
            'maintenance': {f'b{i}': [{'v': 'y' * 20}] for i in range(5000)},
        }
        orig_reply_bytes = callers._reply_bytes
        calls = 0

        def counted_reply_bytes(result):
            nonlocal calls
            calls += 1
            return orig_reply_bytes(result)

        with patch.object(callers, '_reply_bytes', side_effect=counted_reply_bytes):
            fitted_many = callers._fit_operation_reply(many_lists, 'op-many5000', limit=2048)
        self.assertLessEqual(calls, 100)
        self.assertLessEqual(len((json.dumps({'ok': True, 'result': fitted_many}) + '\n').encode()), 2048)
        self.assertEqual((fitted_many['state'], fitted_many['error'], fitted_many['message'], fitted_many['next_step']),
                         ('succeeded', None, 'Done.', 'Review output.'))
        self.assertTrue(fitted_many['truncated'])
        self.assertIn('maintenance', fitted_many.get('omitted_fields') or ())
        self.assertTrue(fitted_many['maintenance'].get('omitted'))
        self.assertIn('sudo omctl host admin show op-many5000 --json', fitted_many['full_record_hint'])


if __name__ == '__main__':
    unittest.main()
