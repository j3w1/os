"""Focused fixture tests for `omctl tasks start-ready --dry-run` (PES #878 Slice 1)."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import pathlib
import sqlite3
import shutil
import subprocess
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

import support  # noqa: F401
from support import ROOT
import om_pod_reads as pod_reads
import om_priority as priority
import om_start_ready as start_ready
from omctl import cli, completion, registry
from omctl.registry import DEV

REPO = 'j3w1/os'
REPO_KEY = pod_reads.key(REPO)


class PriorityQueueTests(unittest.TestCase):
    def test_inherits_from_native_parent_and_respects_override(self):
        parent = {'title': 'SEAL: Plan', 'labels': ['priority:now']}
        pes = {'title': 'PES: A slice', 'parent': {'url': f'https://github.com/{REPO}/issues/12'}}
        self.assertEqual(priority.resolve(pes, REPO, {12: parent}.get), 'now')
        self.assertEqual(priority.resolve({**pes, 'labels': ['priority:later']}, REPO, {12: parent}.get), 'later')
        self.assertEqual(priority.resolve(pes, REPO, {}.get), 'unknown')
        self.assertEqual(priority.resolve({'title': 'PES: Work', 'body': '**Requirements source:** #12 (Plan)<br>'},
                                          REPO, {12: parent}.get), 'now')

    def test_orders_level_then_resumables_then_age(self):
        def row(number, level, created):
            return {'number': number, 'priority': level, 'created_at': created,
                    'position': 1, 'reason': 'waiting for slot'}

        selection = {'eligible': [row(1, 'later', 10), row(2, 'now', 30), row(3, 'now', 20)], 'excluded': []}
        classified = {'restartable': [row(4, 'now', 40), row(5, 'next', 10)], 'excluded': []}
        waiting = priority.waiting_rows(selection, classified)
        self.assertEqual([(item['work'], item['position']) for item in waiting],
                         [('#4', 1), ('#3', 2), ('#2', 3), ('#5', 4), ('#1', 5)])

    def test_queue_issue_labels_and_legacy_fallback(self):
        def ready(number, title):
            return {'number': number, 'title': title, 'priority': 'next',
                    'position': number, 'reason': 'waiting for slot'}

        selection = {'eligible': [ready(7, 'Ship\n<fix>'), ready(8, '  ')], 'excluded': []}
        objective = {'number': None, 'objective': 'release', 'priority': 'later',
                     'position': 1, 'reason': 'waiting for slot'}
        queue = priority._queue_snapshot(selection, {'restartable': [objective], 'excluded': []})
        self.assertEqual(queue['rows'][0]['title'], 'Ship <fix>')
        self.assertNotIn('title', queue['rows'][1])
        queue['rows'].append({'work': '#9', 'priority': 'later'})
        driver = """
            import {renderPriorityQueue} from './kit/browser/ui/static/om-work-read.js';
            const esc = text => text.replaceAll('<', '&lt;').replaceAll('>', '&gt;');
            console.log(renderPriorityQueue(JSON.parse(process.argv[2]), {esc}));
        """
        html = subprocess.check_output(['node', '--input-type=module', '-', json.dumps(queue)],
                                       input=driver, cwd=ROOT, text=True)
        self.assertIn('<b>#7 (Ship &lt;fix&gt;)</b> · priority:next · position 1', html)
        self.assertIn('<b>#8 (Title unavailable)</b>', html)
        self.assertIn('<b>#9 (Title unavailable)</b>', html)
        self.assertIn('<b>release</b>', html)

    def test_ageing_is_strictly_after_three_days_and_only_once(self):
        since = 10
        boundary = since + priority.THREE_DAYS
        self.assertIsNone(priority.promotion('later', since, boundary, False))
        self.assertEqual(priority.promotion('later', since, boundary + 1, False), 'next')
        self.assertIsNone(priority.promotion('next', since, boundary + 1, True))

    def test_ageing_records_before_writing_and_does_not_reapply_an_override(self):
        fields = {'number': 7, 'state': 'OPEN', 'title': 'Work', 'labels': ['ready', 'priority:later'],
                  'createdAt': '2026-12-01T00:00:00+00:00'}
        issue = dict(fields)
        note = 'OS priority ageing: later → next after more than three days waiting (source label).'
        row = {'number': 7, 'priority': 'later', 'eligible_since': priority.epoch(issue['createdAt'])}
        calls = []
        comments = []
        events = []
        now = row['eligible_since'] + 4 * 86400

        def run(args, *, timeout):
            if args[:3] == ['gh', 'issue', 'view']:
                return 0, json.dumps(issue), ''
            if args[:2] == ['gh', 'api']:
                return 0, json.dumps([comments if '/comments?' in args[-1] else events]), ''
            calls.append(args[2:])
            if '--body' in args:
                comments.append({'body': note, 'user': {'login': 'j3w1'}, 'created_at': '2026-12-05T00:00:00+00:00'})
            elif '--add-label' in args:
                issue['labels'] = [*issue['labels'], 'priority:next']
                events.append({'event': 'labeled', 'label': {'name': 'priority:next'},
                               'created_at': '2026-12-05T00:01:00+00:00'})
            else:
                issue['labels'] = ['ready', 'priority:next']
            return 0, '', ''

        def age():
            return priority.age_waiting(REPO, row, now, run=run, owner='j3w1', admitted=lambda: True,
                                        eligible=lambda repair: True)

        self.assertTrue(age())
        self.assertEqual([call[0] for call in calls], ['comment', 'edit', 'edit'])
        issue.update(fields)
        events.append({'event': 'unlabeled', 'label': {'name': 'priority:next'},
                       'created_at': '2026-12-05T00:05:00+00:00'})
        self.assertFalse(age())
        self.assertEqual(len(calls), 3)

    def test_pending_ageing_leaves_newer_inherited_priority_in_charge(self):
        issue = {'number': 7, 'state': 'OPEN', 'title': 'PES: Slice', 'labels': ['ready'],
                 'body': '**Parent:** SEAL #12', 'createdAt': '2026-12-01T00:00:00+00:00'}
        parent = {'number': 12, 'state': 'OPEN', 'title': 'SEAL: Plan', 'labels': ['priority:now']}
        comments = [{'body': 'OS priority ageing: later → next after more than three days waiting (source label).',
                     'user': {'login': 'j3w1'}, 'created_at': '2026-12-05T00:00:00+00:00'}]

        def run(args, *, timeout):
            if args[:3] == ['gh', 'issue', 'view']:
                return 0, json.dumps(issue if args[3] == '7' else parent), ''
            if args[:2] == ['gh', 'api']:
                removal = {'event': 'unlabeled', 'label': {'name': 'priority:later'},
                           'created_at': '2026-12-05T00:01:00+00:00'}
                return 0, json.dumps([comments if '/comments?' in args[-1] else [removal]]), ''
            self.fail(f'Unexpected GitHub write: {args[2]}')

        self.assertFalse(priority.age_waiting(REPO, {'number': 7}, 1_800_000_000, run=run, owner='j3w1',
                                              admitted=lambda: True, eligible=lambda _: True))

    def test_ageing_rechecks_admission_after_the_last_plan_read(self):
        issue = {'number': 7, 'state': 'OPEN', 'title': 'PES: Slice', 'labels': ['ready'],
                 'body': '**Parent:** SEAL #12', 'createdAt': '2026-12-01T00:00:00+00:00'}
        parent = {'number': 12, 'state': 'OPEN', 'title': 'SEAL: Plan', 'labels': [],
                  'createdAt': '2026-12-01T00:00:00+00:00'}
        note = {'body': 'OS priority ageing: later → next after more than three days waiting (source plan #12).',
                'user': {'login': 'j3w1'}, 'created_at': '2026-12-05T00:00:00+00:00'}
        reads = 0

        def run(args, *, timeout):
            nonlocal reads
            if args[:3] == ['gh', 'issue', 'view']:
                if args[3] == '12':
                    reads += 1
                    return 0, json.dumps(parent), ''
                return 0, json.dumps(issue), ''
            if args[:2] == ['gh', 'api']:
                return 0, json.dumps([[note] if '/comments?' in args[-1] else []]), ''
            self.fail(f'Ageing tried to write after the epoch changed: {args[2]}')

        self.assertFalse(priority.age_waiting(REPO, {'number': 7}, 1_800_000_000, run=run, owner='j3w1',
                                              admitted=lambda: reads < 2, eligible=lambda _: True))
        self.assertEqual(reads, 2)

    def test_ageing_can_promote_a_restartable_issue_without_the_ready_label(self):
        issue = {'number': 7, 'state': 'OPEN', 'title': 'Stopped work', 'labels': ['priority:later'],
                 'createdAt': '2026-12-01T00:00:00+00:00'}
        writes = []

        def run(args, *, timeout):
            if args[:3] == ['gh', 'issue', 'view']:
                return 0, json.dumps(issue), ''
            if args[:2] == ['gh', 'api']:
                return 0, '[[]]', ''
            writes.append(args[2])
            if '--add-label' in args:
                issue['labels'] = ['priority:later', 'priority:next']
            return 0, '', ''

        row = {'number': 7, 'objective': 'issue-7', 'priority': 'later',
               'eligible_since': priority.epoch(issue['createdAt'])}
        self.assertTrue(priority.age_waiting(REPO, row, 1_800_000_000, run=run, owner='j3w1',
                                             admitted=lambda: True, eligible=lambda _: True))
        self.assertEqual(writes, ['comment', 'edit', 'edit'])

    def test_pending_ageing_cannot_replay_against_a_different_plan_at_the_same_level(self):
        issue = {'number': 7, 'state': 'OPEN', 'title': 'PES: Slice', 'labels': ['ready'],
                 'body': '**Parent:** SEAL #13'}
        parent = {'number': 13, 'title': 'SEAL: Other plan', 'labels': [],
                  'createdAt': '2026-12-01T00:00:00+00:00'}
        note = {'body': 'OS priority ageing: later → next after more than three days waiting (source plan #12).',
                'user': {'login': 'j3w1'}, 'created_at': '2026-12-05T00:00:00+00:00'}

        def run(args, *, timeout):
            if args[:3] == ['gh', 'issue', 'view']:
                return 0, json.dumps(issue if args[3] == '7' else parent), ''
            if args[:2] == ['gh', 'api']:
                return 0, json.dumps([[note] if '/comments?' in args[-1] else []]), ''
            self.fail('A pending note from the old plan must not authorize a new write')

        self.assertFalse(priority.age_waiting(REPO, {'number': 7}, 1_800_000_000, run=run, owner='j3w1',
                                              admitted=lambda: True, eligible=lambda _: True))

    def test_pending_ageing_completes_partial_write_without_second_note(self):
        issue = {'number': 7, 'state': 'OPEN', 'title': 'Work',
                 'labels': ['ready', 'priority:later', 'priority:next']}
        note = {'body': 'OS priority ageing: later → next after more than three days waiting (source label).',
                'user': {'login': 'j3w1'}, 'created_at': '2026-12-05T00:00:00+00:00'}
        writes = []

        def run(args, *, timeout):
            if args[:3] == ['gh', 'issue', 'view']:
                return 0, json.dumps(issue), ''
            if args[:2] == ['gh', 'api']:
                return 0, json.dumps([[note] if '/comments?' in args[-1] else []]), ''
            writes.append(args[-2:])
            return 0, '', ''

        self.assertTrue(priority.age_waiting(REPO, {'number': 7}, 1_800_000_000, run=run, owner='j3w1',
                                             admitted=lambda: True, eligible=lambda repair: repair))
        self.assertEqual(writes, [['--remove-label', 'priority:later']])

    def test_observation_fits_watch_envelope_and_reports_omissions(self):
        waiting = [{'number': None, 'objective': '等' * 32, 'status': 'waiting', 'priority': 'later',
                    'position': None, 'reason': '等' * 68} for _ in range(30)]
        result = priority._queue_snapshot({'eligible': [], 'excluded': []},
                                          {'restartable': [], 'excluded': waiting})
        self.assertLess(len(json.dumps(result, ensure_ascii=False).encode()), 4096)
        self.assertEqual(len(result['rows']) + result['omitted'], len(waiting))

    def test_long_issue_titles_fit_watch_envelope(self):
        waiting = [{'number': n, 'title': '等' * 300, 'status': 'waiting', 'priority': 'later',
                    'position': None, 'reason': '等' * 68} for n in range(1, 31)]
        result = priority._queue_snapshot({'eligible': [], 'excluded': []},
                                          {'restartable': [], 'excluded': waiting})
        self.assertEqual(result['rows'][0]['title'], '等' * 199 + '…')
        self.assertLess(len(json.dumps(result, ensure_ascii=False).encode()), 4096)
        self.assertEqual(len(result['rows']) + result['omitted'], len(waiting))


def _gh_issue(number: int, title: str, labels: list[str] | tuple[str, ...] = (), *,
              state: str = 'OPEN', repo: str = REPO, url: str | None = None) -> dict:
    return {
        'number': number,
        'title': title,
        'url': url if url is not None else f'https://github.com/{repo}/issues/{number}',
        'state': state,
        'labels': [{'name': name} for name in labels],
    }


def _pod_row(objective: str, *, repository: str = REPO,
             worktree: str = '/home/j3w1/worktrees/os/sample',
             branch: str | None = 'orca/sample', run: str | None = 'run_1234567890abcdef') -> dict:
    return {
        'objective': objective,
        'repository': repository,
        'worktree': worktree,
        'branch': branch,
        'run': run,
        'pr': None,
        'target': 'main',
        'opened': '2026-12-06T10:00:00Z',
        'unaccepted': [],
    }


def _pod_problem_row(objective: str, *, repository: str = REPO_KEY, problem: str = 'corrupt_log') -> dict:
    return {
        'objective': objective,
        'repository': repository,
        'problem': problem,
    }


def _write_pod_log(objectives_dir: pathlib.Path, objective: str, entry: dict, *,
                   repo_key: str = REPO_KEY, extra_lines: list[bytes] | None = None) -> pathlib.Path:
    repo_dir = objectives_dir / repo_key
    repo_dir.mkdir(parents=True, exist_ok=True)
    log_path = repo_dir / f'{objective}.jsonl'
    chunks = [json.dumps(entry).encode('utf-8') + b'\n']
    if extra_lines:
        chunks.extend(extra_lines)
    log_path.write_bytes(b''.join(chunks))
    return log_path


def _issue_log_entry(objective: str, issue_num: int, *, repo: str = REPO,
                     source_repo: str | None = None, digest: str | None = '0' * 64) -> dict:
    source: dict = {
        'kind': 'issue',
        'repository': source_repo if source_repo is not None else repo,
        'number': issue_num,
        'title': f'Issue #{issue_num}',
    }
    if digest is not None:
        source['digest'] = digest
    return {
        'kind': 'objective',
        'id': objective,
        'repository': repo,
        'worktree': f'/home/j3w1/worktrees/os/{objective}',
        'at': '2026-12-06T10:00:00Z',
        'source': source,
    }


def _text_log_entry(objective: str, *, repo: str = REPO) -> dict:
    return {
        'kind': 'objective',
        'id': objective,
        'repository': repo,
        'worktree': f'/home/j3w1/worktrees/os/{objective}',
        'at': '2026-12-06T10:00:00Z',
        'source': {
            'kind': 'text',
            'text': 'Standing seat or ad-hoc task',
        },
    }


def _write_orca_db(
    db_path: pathlib.Path,
    runs: list[tuple[str, str]],
    messages: list[tuple[str, str, str, str, str, str, str, int]],
) -> pathlib.Path:
    """Create a minimal Orca orchestration.db fixture for read-only merge_ready checks."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute('CREATE TABLE runs (id TEXT PRIMARY KEY, coordinator_handle TEXT)')
        conn.execute(
            'CREATE TABLE messages ('
            'id TEXT PRIMARY KEY, type TEXT, from_handle TEXT, to_handle TEXT, '
            'subject TEXT, body TEXT, created_at TEXT, sequence INTEGER)'
        )
        conn.executemany('INSERT INTO runs (id, coordinator_handle) VALUES (?, ?)', runs)
        conn.executemany(
            'INSERT INTO messages (id, type, from_handle, to_handle, subject, body, created_at, sequence) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            messages,
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


def _worktree_reply(worktrees=()):
    return 0, json.dumps({'ok': True, 'result': {
        'worktrees': [{'linkedIssue': None, 'linkedItems': [], 'isMainWorktree': False, **tree}
                      for tree in worktrees],
        'truncated': False, 'totalCount': len(worktrees),
        'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
    }}), ''


def _make_runner(
    gh_reply: tuple[int, str, str],
    pod_reply: tuple[int, str, str],
    terminals: list[dict] | None = None,
):
    calls: list[list[str]] = []
    terms = [] if terminals is None else terminals

    def run_cmd(args: list[str], *, timeout: int = 30) -> tuple[int, str, str]:
        calls.append(list(args))
        if args[:3] == ['gh', 'issue', 'list']:
            return gh_reply
        if args[:3] == ['pod', 'status', '--all']:
            return pod_reply
        if args[:3] == ['orca', 'worktree', 'ps']:
            return _worktree_reply()
        if args[:3] == ['orca', 'terminal', 'list']:
            return 0, json.dumps({
                'ok': True,
                'result': {
                    'terminals': terms,
                    'truncated': False,
                    'totalCount': len(terms),
                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                },
            }), ''
        raise AssertionError(f'Unexpected subprocess call: {args!r}')

    return run_cmd, calls


class PriorityWatchInventoryTests(unittest.TestCase):
    def test_bounded_inventory_and_ageing_refusals(self):
        import time

        import om_coordinator_launch as launch
        import om_core as core
        import om_quota_handoff as quota
        import om_resume_stopped as resume
        import om_roles_thin as roles

        now = 1_800_000_000
        for count, scenario in ((1, 'drift'), (37, 'drift'), (1, 'unbound terminal'), (1, 'quota stop'),
                                (1, 'foreign issue'), (1, 'duplicate Run'), (1, 'partial Run list'), (1, 'malformed holder')):
            with self.subTest(worktrees=count, scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                pub = root / 'admin/pub'
                pub.mkdir(parents=True)
                (pub / 'status.json').write_text(json.dumps({'mode': 'normal', 'ready': True, 'epoch': 7}))
                ledger = root / 'priority-waits.json'
                ledger.write_text(json.dumps({'epoch': 7, 'at': now - 10, 'rows': {
                    '1': {'since': now - 4 * 86400, 'level': 'later', 'objective': 'issue-1'},
                }}))
                objectives, issues, terminals = [], [], []
                for number in range(1, count + 1):
                    objective = f'issue-{number}'
                    worktree = root / 'worktrees/os' / objective
                    worktree.mkdir(parents=True)
                    entry = _issue_log_entry(objective, number)
                    entry['worktree'] = str(worktree)
                    _write_pod_log(root / 'objectives', objective, entry)
                    objectives.append(_pod_row(objective, worktree=str(worktree), run=f'run_{number}'))
                    issue = _gh_issue(number, f'GitHub title {number}')
                    issue['createdAt'] = '2026-01-02T00:00:00Z'
                    issues.append(issue)
                    if number > 1:
                        terminals.append({'handle': f'term_{number}', 'connected': True, 'worktreePath': str(worktree)})
                runs = [{'id': row['run'], 'coordinator_handle': None, 'legacy': False} for row in objectives]
                refusals = []
                if scenario == 'unbound terminal':
                    terminals.append({'handle': 'term_unbound', 'connected': True})
                if scenario == 'quota stop':
                    runs[0]['coordinator_handle'] = 'term_refused'
                    refusals.append({'objective': 'issue-1', 'run': 'run_1', 'terminal': 'term_refused',
                                     'why': 'Codex usage limit exceeded', 'agent': 'codex', 'at': now, 'fact': 1})
                calls = []

                def run(args, *, timeout):
                    self.assertGreater(timeout, 0)
                    self.assertLessEqual(timeout, 45)
                    verb = tuple(args[:3])
                    calls.append(verb)
                    if verb == ('gh', 'issue', 'list'):
                        result = [] if scenario == 'foreign issue' else issues
                    elif verb == ('gh', 'issue', 'view'):
                        self.assertEqual(args[3], '1')
                        result = (_gh_issue(1, 'Wrong title', repo='other/repo')
                                  if scenario == 'foreign issue' else issues[0])
                    elif verb == ('gh', 'api', '--paginate'):
                        result = [[]]
                    elif verb == ('pod', 'status', '--all'):
                        rows = objectives
                        if calls.count(verb) > 1:
                            rows = [{**objectives[0], 'run': 'run_replaced'}, *objectives[1:]]
                        result = {'schema': pod_reads.SCHEMA, 'objectives': rows, 'coordinator_refusals': refusals}
                    elif verb == ('pod', 'config', '--json'):
                        result = {'role_holds': [], 'status': 'ok', 'path': str(quota.POD_CONFIG_DEFAULT),
                                  'paused_agents': [], 'soft_drained_agents': []}
                    elif verb == ('orca', 'terminal', 'list'):
                        result = {'terminals': terminals, 'truncated': False, 'totalCount': len(terminals),
                                  'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
                    elif verb == ('orca', 'worktree', 'ps'):
                        return _worktree_reply()
                    elif verb == ('orca', 'orchestration', 'run-list'):
                        more = scenario in ('duplicate Run', 'partial Run list', 'malformed holder') and '--cursor' not in args
                        page_runs = runs
                        if scenario == 'malformed holder' and '--cursor' in args:
                            page_runs = [{'id': 'run_unrelated', 'coordinator_handle': 'invalid', 'legacy': False}]
                        result = {'runs': page_runs, 'nextCursor': 'more' if more else None}
                    elif verb == ('orca', 'agent', 'list'):
                        result = {'agents': [], 'truncated': False, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
                    else:
                        self.fail(f'Unexpected read or attempted write: {args!r}')
                    return 0, json.dumps(result), ''

                env_type = start_ready.StartReadyEnv
                def env(**kwargs):
                    return env_type(state_dir=root / 'state', worktrees_root=root / 'worktrees',
                                    pod_objectives_dir=root / 'objectives', owner_uid=os.getuid(),
                                    euid=os.getuid(), **kwargs)

                with patch.object(resume, '_watch_restart_run_cmd', return_value=run), \
                        patch.object(start_ready, 'StartReadyEnv', side_effect=env), \
                        patch.object(resume.ResumeStoppedEnv, 'effective_uid', return_value=os.getuid()), \
                        patch.object(pod_reads, 'pod_objectives_home', return_value=root / 'objectives'), \
                        patch.object(core, 'VAR', root), patch.object(roles, 'CLAUDE_STATUS_DIR', root), \
                        patch.object(launch, 'RUN_LIST_MAX_PAGES', 1 if scenario == 'partial Run list' else 20), \
                        patch.object(time, 'time', return_value=now):
                    result = priority.watch_priority(7, time.monotonic() + 45)

                self.assertTrue(result['ok'], result)
                self.assertEqual(result['rows'][0]['work'], '#1', result)
                if scenario == 'foreign issue':
                    self.assertNotIn('title', result['rows'][0])
                    continue
                self.assertEqual(result['rows'][0]['title'], 'GitHub title 1')
                self.assertEqual(result['ageing'], {'ok': True, 'aged': False})
                if scenario != 'drift':
                    self.assertIsNone(result['rows'][0]['position'])
                    self.assertEqual(json.loads(ledger.read_text())['rows'], {})
                    self.assertEqual([call for call in calls if call[0] == 'gh'], [('gh', 'issue', 'list')])
                    self.assertEqual(calls.count(('orca', 'orchestration', 'run-list')),
                                     2 if scenario in ('duplicate Run', 'malformed holder') else 1)
                    continue
                self.assertEqual(result['rows'][0]['position'], 1)
                self.assertEqual(calls.count(('pod', 'status', '--all')), 2)
                self.assertEqual([call for call in calls if call[0] == 'orca'], [
                    ('orca', 'terminal', 'list'), ('orca', 'orchestration', 'run-list'), ('orca', 'agent', 'list'),
                    ('orca', 'worktree', 'ps'),
                ])
                self.assertEqual([call for call in calls if call[0] == 'gh'], [
                    ('gh', 'issue', 'list'), ('gh', 'issue', 'view'), ('gh', 'api', '--paginate'),
                    ('gh', 'api', '--paginate'), ('gh', 'issue', 'view'),
                ])


class StartReadyFilterTests(unittest.TestCase):
    """Selection, exclusion, Pod binding, repository scoping, and stable output."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.objectives_dir = pathlib.Path(self._tmp.name) / 'objectives'
        self.uid = os.getuid()

    def tearDown(self):
        self._tmp.cleanup()

    def _env(self, gh_issues, pod_objectives, *, gh_rc: int = 0, pod_rc: int = 0,
             gh_out: str | None = None, pod_out: str | None = None, euid: int | None = None,
             pod_waits: list[dict] | None = None, terminals: list[dict] | None = None,
             orca_db: pathlib.Path | None = None, git_head_info=None):
        gh_payload = gh_out if gh_out is not None else json.dumps(gh_issues)
        pod_obj = {'schema': pod_reads.SCHEMA, 'objectives': pod_objectives}
        if pod_waits is not None:
            pod_obj['waits'] = pod_waits
        pod_payload = pod_out if pod_out is not None else json.dumps(pod_obj)
        runner, calls = _make_runner((gh_rc, gh_payload, ''), (pod_rc, pod_payload, ''), terminals=terminals)
        env = start_ready.StartReadyEnv(
            repo_slug=REPO,
            pod_objectives_dir=self.objectives_dir,
            state_dir=pathlib.Path(self._tmp.name) / 'state',
            worktrees_root=pathlib.Path(self._tmp.name) / 'worktrees',
            run_cmd=runner,
            owner_uid=self.uid,
            euid=self.uid if euid is None else euid,
            orca_db=orca_db if orca_db is not None else pathlib.Path(self._tmp.name) / 'no-orca.db',
            git_head_info=git_head_info,
            memory_reader=lambda: (20 * 1024**3, None),
            load_reader=lambda: None,
        )
        return env, calls

    def test_eligible_missing_ready_held_and_duplicate_objectives(self):
        # Unsorted input to prove deterministic sorting by issue number.
        issues = [
            _gh_issue(891, 'Ready and eligible second\nwith newline', ['ready']),
            _gh_issue(890, 'Other held ready issue', ['ready', 'on-hold:other']),
            _gh_issue(880, 'Ready and eligible first', ['ready']),
            _gh_issue(881, 'Missing ready label', ['bug']),
            _gh_issue(882, 'Wrong case Ready label', ['Ready']),
            _gh_issue(883, 'Wrong prefix ready-ish label', ['ready-ish']),
            _gh_issue(884, 'Closed ready issue', ['ready'], state='CLOSED'),
            _gh_issue(885, 'Held ready issue', ['ready', 'on-hold:j3w1']),
            _gh_issue(886, 'Duplicate exact issue-886 objective', ['ready']),
            _gh_issue(887, 'Duplicate suffixed issue-887-slice objective', ['ready']),
            _gh_issue(888, 'Duplicate custom-named objective bound via source', ['ready']),
            _gh_issue(889, 'Both held and duplicate', ['ready', 'on-hold:j3w1']),
        ]
        pod_objs = [
            _pod_row('issue-886'),
            _pod_row('issue-887-slice'),
            _pod_row('sample-888'),
            _pod_row('issue-889-b'),
            _pod_row('issue-889-a'),
            _pod_row('director-jobs'),
            # Another repository's open objective and unreadable problem row must be ignored.
            _pod_row('issue-880', repository='j3w1/other-repo'),
            _pod_problem_row('issue-891', repository='j3w1--other-repo', problem='corrupt_log'),
        ]
        _write_pod_log(self.objectives_dir, 'issue-886', _issue_log_entry('issue-886', 886))
        _write_pod_log(self.objectives_dir, 'issue-887-slice', _issue_log_entry('issue-887-slice', 887))
        _write_pod_log(self.objectives_dir, 'sample-888', _issue_log_entry('sample-888', 888))
        _write_pod_log(self.objectives_dir, 'issue-889-b', _issue_log_entry('issue-889-b', 889))
        _write_pod_log(self.objectives_dir, 'issue-889-a', _issue_log_entry('issue-889-a', 889))
        _write_pod_log(self.objectives_dir, 'director-jobs', _text_log_entry('director-jobs'))

        env, calls = self._env(issues, pod_objs)
        code, result = start_ready.run_dry_run(env=env)

        self.assertEqual(code, 0)
        self.assertTrue(result['ok'])
        self.assertTrue(result['dry_run'])
        self.assertEqual([r['number'] for r in result['eligible']], [880, 891])
        self.assertEqual(result['eligible'][1]['title'], 'Ready and eligible second with newline')
        self.assertEqual(
            [(r['number'], r['reason']) for r in result['excluded']],
            [
                (885, 'on-hold:j3w1'),
                (886, 'open Pod objective (issue-886)'),
                (887, 'open Pod objective (issue-887-slice)'),
                (888, 'open Pod objective (sample-888)'),
                (889, 'on-hold:j3w1; open Pod objective (issue-889-a, issue-889-b)'),
                (890, 'on-hold:other'),
            ],
        )
        # Only read-only inventory calls were made.
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[0][:3], ['gh', 'issue', 'list'])
        self.assertEqual(calls[1], ['pod', 'status', '--all', '--json'])
        self.assertEqual(calls[2][:3], ['orca', 'worktree', 'ps'])
        self.assertEqual(calls[3][:3], ['orca', 'terminal', 'list'])

        rendered = start_ready.render_text(result)
        self.assertEqual(
            rendered,
            '\n'.join([
                'start-ready j3w1/os [dry-run]',
                '  coordinators: 0 working (0 waiting, 6 resumable)',
                '  memory: 20.00 GiB available (12 GiB required)',
                '  eligible: 2',
                '    - #880: Ready and eligible first [priority:later, position 1, waiting for slot]',
                '    - #891: Ready and eligible second with newline [priority:later, position 2, waiting for slot]',
                '  excluded: 6',
                '    - #885: Held ready issue [priority:later, on-hold:j3w1]',
                '    - #886: Duplicate exact issue-886 objective [priority:later, open Pod objective (issue-886)]',
                '    - #887: Duplicate suffixed issue-887-slice objective [priority:later, open Pod objective (issue-887-slice)]',
                '    - #888: Duplicate custom-named objective bound via source [priority:later, open Pod objective (sample-888)]',
                '    - #889: Both held and duplicate [priority:later, on-hold:j3w1; open Pod objective (issue-889-a, issue-889-b)]',
                '    - #890: Other held ready issue [priority:later, on-hold:other]',
            ]),
        )

    def test_empty_open_objectives_succeeds_without_objectives_dir(self):
        # Fresh machine where objectives_dir does not exist yet, and pod lists 0 open objectives.
        issues = [_gh_issue(12, 'First ready issue', ['ready'])]
        env, _ = self._env(issues, [])
        code, result = start_ready.run_dry_run(env=env)
        self.assertEqual(code, 0)
        self.assertEqual([r['number'] for r in result['eligible']], [12])
        self.assertEqual(result['excluded'], [])

    def test_wait_and_on_hold_prefix_labels_never_selected_as_ready(self):
        issues = [
            _gh_issue(1101, 'Plain ready issue', ['ready']),
            _gh_issue(1102, 'Dated wait issue', ['ready', 'wait:date']),
            _gh_issue(1103, 'Upstream wait issue', ['ready', 'wait:upstream']),
            _gh_issue(1104, 'Event wait issue', ['ready', 'wait:event']),
            _gh_issue(1105, 'Other hold issue', ['ready', 'on-hold:other']),
            _gh_issue(1106, 'Unready dated wait', ['wait:date']),
            _gh_issue(1107, 'Unready upstream wait', ['wait:upstream']),
            _gh_issue(1108, 'Unready other hold', ['on-hold:other']),
        ]
        env, _ = self._env(issues, [])
        code, result = start_ready.run_dry_run(env=env)
        self.assertEqual(code, 0)
        self.assertEqual([r['number'] for r in result['eligible']], [1101])
        self.assertEqual(
            [(r['number'], r['reason']) for r in result['excluded']],
            [
                (1102, 'wait:date'),
                (1103, 'wait:upstream'),
                (1104, 'wait:event'),
                (1105, 'on-hold:other'),
            ],
        )
        # Workboard priority queue skips wait:* and on-hold:* rows.
        waiting = priority.waiting_rows(result, {'restartable': [], 'excluded': [
            {'number': 1109, 'objective': 'issue-1109', 'status': 'held', 'priority': 'later',
             'position': None, 'reason': 'wait:date'},
            {'number': 1110, 'objective': 'issue-1110', 'status': 'held', 'priority': 'later',
             'position': None, 'reason': 'on-hold:j3w1'},
        ]})
        self.assertEqual([row['work'] for row in waiting], ['#1101'])
        # Watch slot-filler blocker rejects every wait:* and on-hold:* issue even when labeled ready.
        for number, label in ((1102, 'wait:date'), (1103, 'wait:upstream'), (1104, 'wait:event'), (1105, 'on-hold:other')):
            row = {'number': number, 'labels': ('ready', label), 'blocker': None, 'priority': 'later'}
            self.assertIsNotNone(start_ready.watch_start_blocker(row, {}, set(), env))
            self.assertIsNone(start_ready._watch_unresolved_reason(row, {}, set(), env))
        # Priority ageing skips wait:* and on-hold:* issues before reading comments or events.
        for label in ('wait:date', 'wait:upstream', 'wait:event', 'on-hold:other'):
            issue_doc = _gh_issue(1102, 'Waiting', ['ready', label])
            age_calls = []

            def age_run(args, timeout=12):
                age_calls.append(args)
                return 0, json.dumps(issue_doc), ''

            self.assertFalse(priority.age_waiting(
                REPO, {'number': 1102, 'priority': 'later'}, 1_800_000_000,
                run=age_run,
                owner='j3w1', admitted=lambda: True, eligible=lambda repair: True,
            ))
            self.assertEqual(len(age_calls), 1)
            self.assertEqual(age_calls[0][:3], ['gh', 'issue', 'view'])
        # Unhashable malformed label names never raise TypeError.
        self.assertEqual(priority.hold_or_wait_labels([{'name': ['bad']}, {'name': 'wait:date'}]), ['wait:date'])

    def test_cross_repo_source_binding_does_not_exclude_this_repo_issue(self):
        issues = [_gh_issue(576, 'Ready issue in os', ['ready'])]
        pod_objs = [_pod_row('custom-other-576')]
        _write_pod_log(
            self.objectives_dir,
            'custom-other-576',
            _issue_log_entry('custom-other-576', 576, repo=REPO, source_repo='j3w1/other-repo'),
        )
        env, _ = self._env(issues, pod_objs)
        code, result = start_ready.run_dry_run(env=env)
        self.assertEqual(code, 0)
        self.assertEqual([r['number'] for r in result['eligible']], [576])

    def test_historic_issue_source_without_digest_is_accepted(self):
        issues = [_gh_issue(579, 'Historic issue source', ['ready'])]
        pod_objs = [_pod_row('issue-579')]
        _write_pod_log(
            self.objectives_dir,
            'issue-579',
            _issue_log_entry('issue-579', 579, digest=None),
        )
        env, _ = self._env(issues, pod_objs)
        code, result = start_ready.run_dry_run(env=env)
        self.assertEqual(code, 0)
        self.assertEqual(result['eligible'], [])
        self.assertEqual(result['excluded'][0]['objectives'], ['issue-579'])

    def test_dry_run_reports_waiting_and_handed_over_coordinators_excluded(self):
        # One building pane and two explicit release waits.
        wt_root = pathlib.Path(self._tmp.name) / 'worktrees'
        specs = (
            (941, 'run_941', 'term_941'),
            (942, 'run_942', 'term_942'),
            (943, 'run_943', 'term_943'),
        )
        pod_objs = []
        terms = []
        for n, run_id, handle in specs:
            oid = f'issue-{n}'
            wt = str(wt_root / oid)
            _write_pod_log(self.objectives_dir, oid, _issue_log_entry(oid, n))
            pod_objs.append(_pod_row(oid, worktree=wt, branch=f'orca/{oid}', run=run_id))
            terms.append({
                'handle': handle, 'executionHostId': 'local', 'connected': True, 'orphaned': False,
                'worktreePath': wt, 'agentIdentity': 'antigravity',
            })
        env, _ = self._env(
            [_gh_issue(950, 'Next ready', ['ready'])],
            pod_objs,
            pod_waits=[{'objective': 'issue-942', 'type': 'release', 'value': '5.0.306', 'at': 1796875000},
                       {'objective': 'issue-943', 'type': 'release', 'value': '5.0.307', 'at': 1796875000}],
            terminals=terms,
        )
        code, result = start_ready.run_dry_run(env=env)
        self.assertEqual(code, 0)
        self.assertEqual(result['working_coordinators'], 1)
        self.assertEqual(result['waiting_or_parked_coordinators'], 2)
        self.assertEqual(result['resumable_coordinators'], 0)
        self.assertEqual(result['working_objectives'], ['issue-941'])
        self.assertIn('  coordinators: 1 working (2 waiting, 0 resumable)', start_ready.render_text(result))

    def test_large_objective_log_over_2mib_reads_only_first_line(self):
        issues = [_gh_issue(578, 'sample issue', ['ready'])]
        pod_objs = [_pod_row('sample-578')]
        # 2.5 MiB trailing payload after the committed first line.
        _write_pod_log(
            self.objectives_dir,
            'sample-578',
            _issue_log_entry('sample-578', 578),
            extra_lines=[b'{"kind":"fact","detail":"' + (b'x' * (2_600_000)) + b'"}\n'],
        )
        env, _ = self._env(issues, pod_objs)
        code, result = start_ready.run_dry_run(env=env)
        self.assertEqual(code, 0)
        self.assertEqual(result['eligible'], [])
        self.assertEqual(result['excluded'][0]['objectives'], ['sample-578'])


class StartReadyFailClosedTests(unittest.TestCase):
    """Fail-closed behavior on unavailable, incomplete, malformed, or cross-repo data."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.objectives_dir = pathlib.Path(self._tmp.name) / 'objectives'
        self.uid = os.getuid()

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, *, gh_reply, pod_reply, euid: int | None = None, repo_slug: str = REPO):
        runner, _ = _make_runner(gh_reply, pod_reply)
        env = start_ready.StartReadyEnv(
            repo_slug=repo_slug,
            pod_objectives_dir=self.objectives_dir,
            state_dir=pathlib.Path(self._tmp.name) / 'state',
            run_cmd=runner,
            owner_uid=self.uid,
            euid=self.uid if euid is None else euid,
            orca_db=pathlib.Path(self._tmp.name) / 'no-orca.db',
        )
        return start_ready.run_dry_run(env=env)

    def _ok_pod(self, objectives: list[dict] | None = None) -> tuple[int, str, str]:
        return 0, json.dumps({'schema': pod_reads.SCHEMA, 'objectives': objectives or []}), ''

    def _ok_gh(self, issues: list[dict] | None = None) -> tuple[int, str, str]:
        return 0, json.dumps(issues or []), ''

    def test_refuses_root(self):
        code, res = self._run(gh_reply=self._ok_gh(), pod_reply=self._ok_pod(), euid=0)
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'root_forbidden')

    def test_refuses_github_unavailable(self):
        code, res = self._run(gh_reply=(1, '', 'network down'), pod_reply=self._ok_pod())
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'github_unavailable')

    def test_refuses_github_duplicate_json_keys(self):
        raw = '[{"number":1,"number":2,"title":"t","url":"https://github.com/j3w1/os/issues/1","state":"OPEN","labels":[]}]'
        code, res = self._run(gh_reply=(0, raw, ''), pod_reply=self._ok_pod())
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'github_unreadable')

    def test_refuses_github_truncated_at_limit(self):
        issues = [_gh_issue(i, f'Issue {i}') for i in range(1, start_ready.GH_ISSUE_LIMIT + 1)]
        code, res = self._run(gh_reply=self._ok_gh(issues), pod_reply=self._ok_pod())
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'github_incomplete')

    def test_refuses_github_cross_repo_url(self):
        issues = [_gh_issue(10, 'Wrong repo', ['ready'], repo='j3w1/other-repo')]
        code, res = self._run(gh_reply=self._ok_gh(issues), pod_reply=self._ok_pod())
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'github_repo_mismatch')

    def test_refuses_github_pull_request_url(self):
        issues = [_gh_issue(10, 'PR', ['ready'], url='https://github.com/j3w1/os/pull/10')]
        code, res = self._run(gh_reply=self._ok_gh(issues), pod_reply=self._ok_pod())
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'github_repo_mismatch')

    def test_refuses_github_duplicate_issue_number(self):
        issues = [_gh_issue(10, 'A', ['ready']), _gh_issue(10, 'B', ['ready'])]
        code, res = self._run(gh_reply=self._ok_gh(issues), pod_reply=self._ok_pod())
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'github_malformed')

    def test_refuses_pod_unavailable(self):
        code, res = self._run(gh_reply=self._ok_gh(), pod_reply=(1, '', 'pod failed'))
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'pod_unavailable')

    def test_refuses_relevant_unreadable_pod_objective_row(self):
        pod_objs = [_pod_problem_row('issue-878', repository=REPO_KEY, problem='corrupt_log')]
        code, res = self._run(gh_reply=self._ok_gh(), pod_reply=self._ok_pod(pod_objs))
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'pod_incomplete')
        self.assertIn('issue-878', res['message'])

    def test_refuses_missing_pod_objective_log(self):
        pod_objs = [_pod_row('issue-878')]
        code, res = self._run(gh_reply=self._ok_gh(), pod_reply=self._ok_pod(pod_objs))
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'pod_log_unreadable')

    def test_refuses_symlinked_pod_objective_log(self):
        pod_objs = [_pod_row('issue-878')]
        real_file = pathlib.Path(self._tmp.name) / 'real.jsonl'
        real_file.write_text(json.dumps(_issue_log_entry('issue-878', 878)) + '\n', encoding='utf-8')
        repo_dir = self.objectives_dir / REPO_KEY
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / 'issue-878.jsonl').symlink_to(real_file)
        code, res = self._run(gh_reply=self._ok_gh(), pod_reply=self._ok_pod(pod_objs))
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'pod_log_unreadable')

    def test_refuses_mismatched_issue_named_objective_source(self):
        pod_objs = [_pod_row('issue-878')]
        _write_pod_log(self.objectives_dir, 'issue-878', _text_log_entry('issue-878'))
        code, res = self._run(gh_reply=self._ok_gh(), pod_reply=self._ok_pod(pod_objs))
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'pod_binding_mismatch')

    def test_refuses_custom_objective_with_missing_unknown_or_invalid_source(self):
        base_entry = {
            'kind': 'objective',
            'id': 'sample-888',
            'repository': REPO,
            'worktree': '/home/j3w1/worktrees/os/sample-888',
            'at': '2026-12-06T10:00:00Z',
        }
        cases = [
            ('missing_source_key', dict(base_entry)),
            ('null_source', {**base_entry, 'source': None}),
            ('string_source', {**base_entry, 'source': f'{REPO}#888'}),
            ('empty_source_dict', {**base_entry, 'source': {}}),
            ('unknown_source_kind', {**base_entry, 'source': {'kind': 'isssue', 'repository': REPO, 'number': 888}}),
            ('non_string_source_kind', {**base_entry, 'source': {'kind': 123}}),
            ('text_source_missing_text', {**base_entry, 'source': {'kind': 'text'}}),
            ('text_source_null_text', {**base_entry, 'source': {'kind': 'text', 'text': None}}),
            ('text_source_empty_text', {**base_entry, 'source': {'kind': 'text', 'text': ''}}),
            ('text_source_whitespace_text', {**base_entry, 'source': {'kind': 'text', 'text': '   \n\t  '}}),
            ('text_source_non_string_text', {**base_entry, 'source': {'kind': 'text', 'text': 42}}),
            (
                'text_source_with_conflicting_issue_binding',
                {
                    **base_entry,
                    'source': {
                        'kind': 'text',
                        'text': 'Standing seat or ad-hoc task',
                        'repository': REPO,
                        'number': 888,
                    },
                },
            ),
        ]
        issues = [_gh_issue(888, 'Ready issue', ['ready'])]
        pod_objs = [_pod_row('sample-888')]
        for label, entry in cases:
            with self.subTest(case=label):
                _write_pod_log(self.objectives_dir, 'sample-888', entry)
                code, res = self._run(gh_reply=self._ok_gh(issues), pod_reply=self._ok_pod(pod_objs))
                self.assertEqual(code, 3)
                self.assertEqual(res['code'], 'pod_log_unreadable')
                self.assertTrue(res['refused'])
                self.assertNotIn('eligible', res)


class StartReadyCliTests(unittest.TestCase):
    """CLI parsing, strict-flags enforcement, help, completion, and docs."""

    def test_removed_waits_view_and_after_are_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.run(['tasks', 'start-ready', '--dry-run', '--waits']), 2)

        with (patch.object(start_ready, 'run_start_issue') as start,
              contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(cli.run(['tasks', 'start-ready', '--issue', '896', '--after', '895']), 2)
        start.assert_not_called()

    def test_cli_dispatch_and_strict_flags(self):
        out = io.StringIO()
        with patch.object(
            start_ready,
            'run_dry_run',
            return_value=(0, {'ok': True, 'dry_run': True, 'repository': REPO, 'eligible': [], 'excluded': []}),
        ) as run_mock, contextlib.redirect_stdout(out):
            self.assertEqual(cli.run(['tasks', 'start-ready', '--dry-run']), 0)
        run_mock.assert_called_once()
        self.assertIn('start-ready j3w1/os [dry-run]', out.getvalue())

        rejected = [
            ['tasks', 'start-ready'],
            ['tasks', 'start-ready', '--dry-run', '--dry-run'],
            ['tasks', 'start-ready', '--dry-run', '--issue', '896'],
            ['tasks', 'start-ready', '--issue'],
            ['tasks', 'start-ready', '--issue', '0'],
            ['tasks', 'start-ready', '--issue', '-5'],
            ['tasks', 'start-ready', '--issue', '0896'],
            ['tasks', 'start-ready', '--issue', 'abc'],
            ['tasks', 'start-ready', '--issue', '896', '--issue', '897'],
            ['tasks', 'start-ready', '--json'],
            ['tasks', 'start-ready', '--dry-run', '--json'],
            ['tasks', 'start-ready', '--issue', '896', '--json'],
            ['tasks', 'start-ready', '--help'],
            ['tasks', 'start-ready', '-h'],
            ['tasks', 'start-ready', '--dry-run', '--help'],
            ['tasks', 'start-ready', '--dry-run', '--unknown'],
            ['tasks', 'start-ready', '--dry-run', 'apply'],
            ['tasks', 'start-ready', 'apply'],
            ['tasks', 'start-ready', '--issue', '896', 'apply'],
            ['tasks', 'start-ready', 'os', '--dry-run'],
        ]
        for argv in rejected:
            with self.subTest(argv=argv):
                err = io.StringIO()
                with patch.object(start_ready, 'run_dry_run') as run_mock, \
                        patch.object(start_ready, 'run_start_issue') as start_mock, \
                        contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.run(argv), 2)
                run_mock.assert_not_called()
                start_mock.assert_not_called()

        # Explicit --issue dispatch.
        out_exec = io.StringIO()
        with patch.object(
            start_ready,
            'run_start_issue',
            return_value=(0, {
                'ok': True,
                'dry_run': False,
                'repository': REPO,
                'issue': 896,
                'title': 'Start ready issues',
                'goal': 'Deliver #896',
                'worktree': '/home/j3w1/worktrees/os/issue-896',
                'route': {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'},
                'terminal': {'handle': 'term_new-896'},
            }),
        ) as start_mock, contextlib.redirect_stdout(out_exec):
            self.assertEqual(cli.run(['tasks', 'start-ready', '--issue', '896']), 0)
        start_mock.assert_called_once_with(896, env=None)
        self.assertIn('start-ready j3w1/os [started]', out_exec.getvalue())
        self.assertIn('Deliver #896', out_exec.getvalue())

    def test_help_and_completion(self):
        for argv in (
            ['help', 'tasks', 'start-ready'],
            ['help', 'tasks', 'start-ready', '--short'],
            ['help', 'tasks', 'start-ready', '--json'],
        ):
            with self.subTest(argv=argv):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(cli.run(argv), 0)
                self.assertIn('start-ready', out.getvalue())

        help_data = json.loads(cli.render_help(['tasks', 'start-ready'], DEV, as_json=True))
        self.assertEqual(help_data['path'], ['tasks', 'start-ready'])
        self.assertEqual(len(help_data['operations']), 5)
        for flag in ('--freeze-window', '--cleanup-window', '--release-window'):
            window_op = next(op for op in help_data['operations'] if flag in op['when'])
            self.assertTrue(window_op['mutates'])
            self.assertFalse(window_op['requires_apply'])
        dry_op = next(op for op in help_data['operations'] if '--dry-run' in op['when'])
        issue_op = next(op for op in help_data['operations'] if '--issue' in op['when'])
        self.assertFalse(dry_op['mutates'])
        self.assertFalse(dry_op['requires_apply'])
        self.assertTrue(issue_op['mutates'])
        self.assertFalse(issue_op['requires_apply'])
        op_options = {opt['name']: opt['description'] for opt in dry_op['options']}
        self.assertIn('ready GitHub issues', op_options.get('--dry-run', ''))
        self.assertNotIn('completed work', op_options.get('--dry-run', ''))
        spec = registry.by_path(('tasks', 'start-ready'))
        self.assertTrue(spec.mutating)
        self.assertFalse(registry.operation(spec, ['--dry-run'])['mutates'])
        self.assertTrue(registry.operation(spec, ['--issue', '896'])['mutates'])
        self.assertTrue(registry.operation(spec, ['--issue=896'])['mutates'])
        text_help = cli.render_help(['tasks', 'start-ready'], DEV)
        self.assertNotIn('\n  Read only.\n', text_help)
        self.assertIn('Read-only with --dry-run; --issue changes state directly', ' '.join(text_help.split()))
        self.assertIn('start-ready', completion.complete(['tasks', ''], DEV))
        comp_flags = completion.complete(['tasks', 'start-ready', '--'], DEV)
        self.assertIn('--dry-run', comp_flags)
        self.assertIn('--issue', comp_flags)
        self.assertNotIn('--json', comp_flags)

    def test_admin_doc_mentions_dry_run_command(self):
        admin_doc = (ROOT / 'docs/run/ADMIN.md').read_text(encoding='utf-8')
        self.assertIn('omctl tasks start-ready --dry-run', admin_doc)
        self.assertIn('omctl tasks start-ready --issue N', admin_doc)


_UNSET = object()


def _pod_config(*, paused: list[str] | None = None, soft_drained: list[str] | None = None,
                role_holds: object = _UNSET,
                max_active_workers: int | None = 24,
                max_by_role: dict[str, int] | None = None) -> dict:
    import om_quota_handoff as qh

    cfg: dict = {
        'path': str(qh.POD_CONFIG_DEFAULT),
        'status': 'ok',
        'paused_agents': list(paused or []),
        'paused_meta': {},
        'soft_drained_agents': list(soft_drained or []),
    }
    if role_holds is _UNSET:
        cfg['role_holds'] = []
    elif role_holds is not None or 'explicit_none':
        cfg['role_holds'] = role_holds
    if max_active_workers is not None:
        cfg['max_active_workers'] = max_active_workers
    if max_by_role is not None:
        cfg['max_active_workers_by_role'] = dict(max_by_role)
    else:
        cfg['max_active_workers_by_role'] = {'implement': 16, 'review': 8}
    return cfg


def _worker_row(dispatch_id: str, run_id: str, *, terminal_state: str = 'active',
                verdict: str = 'live', host_kind: str = 'local',
                worktree_id: str | None = None, workspace_id: str | None = None) -> dict:
    projection: dict = {
        'host': {'kind': host_kind, 'id': 'local' if host_kind == 'local' else 'remote-1'},
        'liveness': {'verdict': verdict},
    }
    if workspace_id is not None:
        projection['workspace'] = {'id': workspace_id, 'kind': 'folder_or_worktree'}
    row: dict = {
        'dispatchId': dispatch_id,
        'runId': run_id,
        'terminalState': terminal_state,
        'projection': projection,
    }
    if worktree_id is not None:
        row['resource'] = {'worktreeId': worktree_id}
    return row


def _worker_list_envelope(rows: list[dict], *, source: str = 'all', total: int | None = None,
                          has_more: bool = False, next_cursor: str | None = None,
                          truncated: bool = False) -> str:
    return json.dumps({
        'ok': True,
        'result': {
            'workers': rows,
            'scope': {'source': source},
            'page': {
                'total': len(rows) if total is None else total,
                'hasMore': has_more,
                'nextCursor': next_cursor,
            },
            'truncated': truncated,
        },
    })


def _healthy_quota_snap(
    *,
    now: float = 1796548000.0,
    codex_used: int = 20,
    codex_extra: dict | None = None,
    codex_status: str = 'ok',
    agy_gemini_used: int = 10,
    agy_gemini_5h_used: int = 10,
    claude_used: int = 30,
) -> dict:
    import om_orca_quota as oq

    ms = int(now * 1000)
    reset_week = int((now + 86400 * 3) * 1000)
    reset_5h = int((now + 3600 * 2) * 1000)
    codex_raw = {
        'status': codex_status,
        'updatedAt': ms,
        'weekly': {'usedPercent': codex_used, 'windowMinutes': 10080, 'resetsAt': reset_week},
    }
    if codex_extra is not None:
        codex_raw['extraUsage'] = codex_extra
    payload = {
        'ok': True,
        'result': {
            'rateLimits': {
                'codex': codex_raw,
                'claude': {
                    'status': 'ok',
                    'updatedAt': ms,
                    'weekly': {'usedPercent': claude_used, 'windowMinutes': 10080, 'resetsAt': reset_week},
                },
                'antigravity': {
                    'status': 'ok',
                    'updatedAt': ms,
                    'buckets': [
                        {'group': 'Gemini Models', 'usedPercent': agy_gemini_used, 'windowMinutes': 10080, 'resetsAt': reset_week},
                        {'group': 'Gemini Models', 'usedPercent': agy_gemini_5h_used, 'windowMinutes': 300, 'resetsAt': reset_5h},
                        {'group': 'Claude and GPT models', 'usedPercent': 10, 'windowMinutes': 10080, 'resetsAt': reset_week},
                    ],
                },
            },
        },
    }
    return oq.parse_rate_limits(payload, now=now)


class StartReadyGuardedExecTests(unittest.TestCase):
    """Fixture tests for lead-only guarded execution (`omctl tasks start-ready --issue N`, PES #896)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.objectives_dir = self.root / 'objectives'
        self.state_dir = self.root / 'state'
        self.worktrees_root = self.root / 'worktrees'
        self.uid = os.getuid()
        self.lead_run = 'run_lead1234567890'

    def tearDown(self):
        self._tmp.cleanup()

    def _build_env(
        self,
        *,
        gh_issues: list[dict] | None = None,
        pod_objectives: list[dict] | None = None,
        pod_waits: list[dict] | None = None,
        pod_config: dict | None = None,
        pod_config_rc: int = 0,
        quota_snapshot: dict | None = None,
        quota_reader=None,
        active_workers: list[dict] | None = None,
        retained_workers: list[dict] | None = None,
        worker_list_override=None,
        live_terminals: list[dict] | None = None,
        terminal_list_override: tuple[int, str, str] | None = None,
        worktrees=(),
        runs=(),
        tasks_add_rc: int = 0,
        tasks_add_override=None,
        load_reading: tuple[float, int] | None = (6.0, 24),
        load_reader_override=None,
        memory_reading=(20 * 1024**3, 12 * 1024**3),
        euid: int | None = None,
        verify_lead=None,
        launcher_return: dict | None = None,
        launcher_side_effect=None,
        receipt_checker=None,
        orca_db: pathlib.Path | None = None,
        git_head_info=None,
    ):
        issues = [_gh_issue(896, 'Start ready issues', ['ready'])] if gh_issues is None else gh_issues
        objs = [] if pod_objectives is None else pod_objectives
        cfg = _pod_config() if pod_config is None else pod_config
        act_w = [] if active_workers is None else active_workers
        ret_w = [] if retained_workers is None else retained_workers
        terms = [] if live_terminals is None else live_terminals
        calls: list[list[str]] = []

        def run_cmd(args: list[str], *, timeout: int = 30) -> tuple[int, str, str]:
            calls.append(list(args))
            if args[:3] == ['gh', 'issue', 'list']:
                return 0, json.dumps(issues), ''
            if args[:3] == ['pod', 'status', '--all']:
                payload = {'schema': pod_reads.SCHEMA, 'objectives': objs}
                if pod_waits is not None:
                    payload['waits'] = pod_waits
                return 0, json.dumps(payload), ''
            if args[:2] == ['pod', 'config']:
                return pod_config_rc, json.dumps(cfg), '' if pod_config_rc == 0 else 'pod config error'
            if args[:3] == ['orca', 'worktree', 'ps']:
                return _worktree_reply(worktrees)
            if args[:3] == ['orca', 'orchestration', 'run-list']:
                return 0, json.dumps({'runs': runs, 'nextCursor': None}), ''
            if args[:3] == ['orca', 'orchestration', 'worker-list']:
                tstate = args[args.index('--terminal-state') + 1]
                if worker_list_override is not None:
                    return worker_list_override(tstate)
                rows = act_w if tstate == 'active' else ret_w
                return 0, _worker_list_envelope(rows), ''
            if args[:3] == ['orca', 'terminal', 'list']:
                if terminal_list_override is not None:
                    return terminal_list_override
                return 0, json.dumps({
                    'ok': True,
                    'result': {
                        'terminals': terms,
                        'truncated': False,
                        'totalCount': len(terms),
                        'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                    },
                }), ''
            if args[:3] == ['omctl', 'tasks', 'add']:
                if tasks_add_override is not None:
                    return tasks_add_override(args)
                if tasks_add_rc == 0:
                    (self.worktrees_root / 'os' / args[4]).mkdir(parents=True, exist_ok=True)
                return tasks_add_rc, 'done' if tasks_add_rc == 0 else '', '' if tasks_add_rc == 0 else 'add failed'
            raise AssertionError(f'Unexpected subprocess call: {args!r}')

        default_launch = {
            'ok': True,
            'confirmed': True,
            'receipt_verified': True,
            'prompt_sent': True,
            'action': 'started',
            'issue': 896,
            'goal': 'Deliver #896',
            'terminal': {'handle': 'term_coord-896', 'incarnationId': 'inc_896'},
            'route': {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'medium'},
        }
        launcher = MagicMock(
            return_value=default_launch if launcher_return is None else launcher_return,
            side_effect=launcher_side_effect,
        )

        default_quota = _healthy_quota_snap() if quota_snapshot is None else quota_snapshot
        env = start_ready.StartReadyEnv(
            repo_slug=REPO,
            pod_objectives_dir=self.objectives_dir,
            state_dir=self.state_dir,
            worktrees_root=self.worktrees_root,
            run_cmd=run_cmd,
            owner_uid=self.uid,
            euid=self.uid if euid is None else euid,
            now=1796548000.0,
            boot_id_reader=lambda: 'boot-1',
            load_reader=(lambda: load_reading) if load_reader_override is None else load_reader_override,
            memory_reader=lambda: memory_reading,
            verify_lead=(lambda _proj: self.lead_run) if verify_lead is None else verify_lead,
            launch_coordinator=launcher,
            quota_reader=(lambda: default_quota) if quota_reader is None else quota_reader,
            receipt_checker=receipt_checker,
            orca_db=orca_db if orca_db is not None else self.root / 'no-orca.db',
            git_head_info=git_head_info,
        )
        return env, calls, launcher

    def _write_record(self, issue_num: int, *, state: str = 'launched',
                      handle: str | None = None, inc: str | None = 'inc_1'):
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.state_dir / 'os').mkdir(mode=0o700, parents=True, exist_ok=True)
        rec = {
            'schema': start_ready.RECORD_SCHEMA,
            'project': 'os',
            'repository': REPO,
            'issue': issue_num,
            'task_slug': f'issue-{issue_num}',
            'worktree': str(self.worktrees_root / 'os' / f'issue-{issue_num}'),
            'state': state,
            'boot_id': 'boot-1',
            'started_at': 1796547900.0,
            'route': {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'medium'},
            'terminal_handle': handle or f'term_coord-{issue_num}',
            'incarnation_id': inc,
            'lead_run': self.lead_run,
        }
        path = self.state_dir / 'os' / f'issue-{issue_num}.json'
        path.write_text(json.dumps(rec, sort_keys=True) + '\n', encoding='utf-8')
        path.chmod(0o600)
        return path

    def test_happy_mocked_path_creates_worktree_and_launches_default_codex(self):
        self.assertFalse(hasattr(start_ready, '_inspect_existing_worktree'))
        self.assertFalse(hasattr(start_ready.StartReadyEnv, 'canonical_root'))
        self.assertFalse(hasattr(start_ready.StartReadyEnv, 'check_worktree_panes'))
        env, calls, launcher = self._build_env()
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 0)
        self.assertTrue(res['ok'])
        self.assertFalse(res['dry_run'])
        self.assertEqual(res['issue'], 896)
        self.assertEqual(res['goal'], 'Deliver #896')
        self.assertNotIn('worktree_reused', res)
        self.assertEqual(res['route'], {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'})
        self.assertTrue(res['load']['available'])
        self.assertEqual(res['slots']['free_build_slots'], 16)
        self.assertIn(
            ['omctl', 'tasks', 'add', 'os', 'issue-896', 'main',
             '--branch', 'om/start-ready-issues', '--display-name', '#896 Start ready issues', 'apply'],
            calls,
        )
        launcher.assert_called_once_with(
            self.worktrees_root / 'os' / 'issue-896',
            {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'},
            issue_number=896,
            lead_run=self.lead_run,
            target='main',
        )
        saved = json.loads((self.state_dir / 'os' / 'issue-896.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['state'], 'launched')
        self.assertEqual(saved['terminal_handle'], 'term_coord-896')

    def test_start_ready_reserves_complex_and_refuses_unreadable_labels(self):
        issue = _gh_issue(896, 'Complex start', ['ready', 'deep'])
        env, _, launcher = self._build_env(gh_issues=[dict(issue, labels=None)])
        rc, result = start_ready.run_start_issue(896, env=env)
        self.assertNotEqual(rc, 0)
        self.assertEqual(result['code'], 'github_malformed')
        launcher.assert_not_called()

        env, _, launcher = self._build_env(gh_issues=[issue])
        rc, result = start_ready.run_start_issue(896, env=env)
        self.assertEqual(rc, 0, result)
        self.assertEqual(result['route']['effort'], 'high')
        self.assertEqual(launcher.call_args.args[1], result['route'])
        receipt = json.loads((self.state_dir / 'os' / 'issue-896.json').read_text())
        self.assertEqual(receipt['tier'], 'complex')
        self.assertEqual(receipt['route'], result['route'])

    def test_deep_label_selects_harder_tier_and_complex_label_no_longer_does(self):
        import om_roles_thin as roles

        self.assertEqual(roles.COORDINATOR_COMPLEX_LABEL, 'deep')
        self.assertEqual(roles.coordinator_issue_tier({'labels': [{'name': 'deep'}]}), 'complex')
        self.assertEqual(roles.coordinator_issue_tier({'labels': [{'name': 'complex'}]}), 'standard')

        deep_issue = _gh_issue(898, 'Harder tier issue', ['ready', 'deep'])
        old_label_issue = _gh_issue(899, 'Old label issue', ['ready', 'complex'])
        env, _, _ = self._build_env(gh_issues=[deep_issue, old_label_issue])

        rc_deep, res_deep = start_ready.run_start_issue(898, env=env)
        self.assertEqual(rc_deep, 0, res_deep)
        self.assertEqual(res_deep['route']['effort'], 'high')
        self.assertEqual(json.loads((self.state_dir / 'os' / 'issue-898.json').read_text())['tier'], 'complex')

        rc_old, res_old = start_ready.run_start_issue(899, env=env)
        self.assertEqual(rc_old, 0, res_old)
        self.assertEqual(res_old['route']['effort'], 'medium')
        self.assertEqual(json.loads((self.state_dir / 'os' / 'issue-899.json').read_text())['tier'], 'standard')

    def test_fresh_start_ready_refuses_unlabeled_complex_work(self):
        issue = dict(_gh_issue(896, '[Complex] Start ready issues', ['ready']), body='Tier: Complex')
        env, calls, launcher = self._build_env(gh_issues=[issue])
        rc, result = start_ready.run_start_issue(896, env=env)
        self.assertNotEqual(rc, 0)
        self.assertEqual(result['code'], 'coordinator_complex_label_required')
        self.assertIn('Add the `deep` label', result['message'])
        self.assertFalse(any(cmd[:3] == ['omctl', 'tasks', 'add'] for cmd in calls))
        self.assertFalse((self.state_dir / 'os' / 'issue-896.json').exists() or (self.state_dir / 'issue-896.json').exists())
        launcher.assert_not_called()

    def test_fresh_start_ready_checks_the_cited_job_before_reserving(self):
        import om_core as c
        import om_coordinator_launch as launch

        brief = self.root / 'evidence/os/analysts/renewal/JOBS.md'
        brief.parent.mkdir(parents=True)
        brief.write_text('## Job B: Tokens (Standard)\n## Job C0: Foundations (Complex)\n')
        issue = dict(_gh_issue(896, 'Foundations', ['ready']), body=f'**Brief:** `{brief}` section Job C0')
        env, calls, launcher = self._build_env(gh_issues=[issue])
        with patch.object(c, 'HOME', self.root), patch.object(launch, '_is_registered_repo', return_value=True):
            rc, result = start_ready.run_start_issue(896, env=env)
            self.assertNotEqual(rc, 0)
            self.assertEqual(result['code'], 'coordinator_complex_label_required')
            self.assertNotIn('Could not verify', result['message'])
            self.assertFalse(any(cmd[:3] == ['omctl', 'tasks', 'add'] for cmd in calls))
            self.assertFalse((self.state_dir / 'os' / 'issue-896.json').exists() or (self.state_dir / 'issue-896.json').exists())
            launcher.assert_not_called()
            issue['body'] = f'Brief: {brief} section Job B'
            self.assertEqual(start_ready._fresh_issue_tier(issue, env.project), 'standard')

    def test_watch_chooses_eligible_work_after_an_unlabeled_complex_issue(self):
        issues = [
            dict(_gh_issue(896, '[Complex] Foundations', ['ready', 'priority:now']), body='Tier: Complex'),
            _gh_issue(897, 'Standard follow-up', ['ready', 'priority:next']),
        ]
        env, _, _ = self._build_env(gh_issues=issues)
        rows = start_ready._list_open_github_issues(env)
        chosen = start_ready._watch_candidate(rows, {}, [], env)
        self.assertEqual(chosen['number'], 897)
        blocked = next(row for row in rows if row['number'] == 896)
        self.assertIn('Add the `deep` label', start_ready.watch_start_blocker(blocked, {}, (), env))

    def test_dry_run_checks_complex_markers_with_the_github_labels_and_body(self):
        issues = [
            _gh_issue(896, '[Complex] Labeled foundations', ['ready', 'deep']),
            dict(_gh_issue(897, 'Unlabeled foundations', ['ready']), body='Tier: Complex'),
        ]
        env, _, launcher = self._build_env(gh_issues=issues)
        code, preview = start_ready.run_dry_run(env=env)
        self.assertEqual(code, 0, preview)
        self.assertEqual([issue['number'] for issue in preview['eligible']], [896])
        self.assertEqual([issue['number'] for issue in preview['excluded']], [897])
        self.assertIn('Add the `deep` label', preview['excluded'][0]['reason'])
        launcher.assert_not_called()

    def test_start_ready_and_watch_prepare_pass_short_issue_title_display_name(self):
        title = 'PES: Telegram routing without a model: albums, photo replies and voice'
        env, calls, _ = self._build_env(gh_issues=[_gh_issue(950, title, ['ready'])])
        code, res = start_ready.run_start_issue(950, env=env)
        self.assertEqual(code, 0)
        self.assertTrue(res['ok'])
        self.assertIn(
            ['omctl', 'tasks', 'add', 'os', 'issue-950', 'main',
             '--branch', 'om/telegram-routing-without-a-model', '--display-name', '#950 Telegram routing without a model', 'apply'],
            calls,
        )

        # Watch's _add_watch_worktree also forwards display_name to metadata.created.
        with patch.object(start_ready, 'watch_lead_worktree', return_value='/home/j3w1/worktrees/os/lead'), \
                patch('om_orca_names.validate_parent', return_value='id:lead-wt'), \
                patch('om_worktree.plan', return_value=['git', 'worktree', 'add']), \
                patch('om_worktree.execute_checked'), \
                patch('om_orca_names.created') as created_mock:
            start_ready._add_watch_worktree(
                'issue-950',
                self.worktrees_root / 'os' / 'issue-950',
                display_name='#950 Telegram routing without a model',
            )
        created_mock.assert_called_once_with(
            'os',
            self.worktrees_root / 'os' / 'issue-950',
            parent='id:lead-wt',
            name='#950 Telegram routing without a model',
        )

    def test_start_ready_refuses_overlap_before_reservation_and_creation(self):
        from om_work_overlap import TaskPaths

        issue = {**_gh_issue(950, 'Shared paths', ['ready']), 'body': 'Touches: kit/lib/shared.py'}
        env, calls, launcher = self._build_env(gh_issues=[issue])
        with patch('om_work_overlap.open_task_paths', return_value=[
            TaskPaths('other-949', 949, frozenset({'kit/lib/shared.py'})),
        ]):
            code, result = start_ready.run_start_issue(950, env=env)
        self.assertEqual(code, 3)
        self.assertIn('#949', result['message'])
        self.assertFalse((self.state_dir / 'os' / 'issue-950.json').exists() or (self.state_dir / 'issue-950.json').exists())
        self.assertFalse(any(call[:3] == ['omctl', 'tasks', 'add'] for call in calls))
        launcher.assert_not_called()

    def test_leftover_sequenced_record_and_code_dependency_are_ignored(self):
        pin = {'issue': 949, 'head': 'a' * 40, 'tree': 'b' * 40}
        p950 = self._write_record(950, state='sequenced')
        p950.write_text(json.dumps({**json.loads(p950.read_text()), 'code_dependency': pin}), encoding='utf-8')
        p951 = self._write_record(951, state='failed_no_effect')
        p951.write_text(json.dumps({**json.loads(p951.read_text()), 'code_dependency': pin}), encoding='utf-8')

        unready = _gh_issue(950, 'Old sequenced issue', [])
        ready_951 = _gh_issue(951, 'Ready with leftover pin', ['ready'])
        env_only, _, launcher = self._build_env(gh_issues=[unready])
        records = start_ready._read_state_records_readonly(env_only)
        self.assertEqual([rec['issue'] for rec in records], [951])
        self.assertEqual(start_ready.select_ready_issues(env=env_only)['eligible'], [])
        code, res = start_ready.prepare_watch_start(self.lead_run, env=env_only)
        self.assertEqual((code, res['state']), (0, 'none'))
        launcher.assert_not_called()

        env_both, _, _ = self._build_env(gh_issues=[unready, ready_951])
        self.assertEqual([item['number'] for item in start_ready.select_ready_issues(env=env_both)['eligible']], [951])
        chosen = start_ready._watch_candidate(start_ready._list_open_github_issues(env_both), {}, [], env_both)
        self.assertEqual(chosen['number'], 951)

    def test_a_job_left_out_still_counts_in_the_overlap_and_dependency_checks(self):
        """Review a2.1 of #1304: a stuck job is no candidate, but its paths stay known."""
        from om_work_overlap import TaskPaths, declared_paths

        shared = 'Touches: kit/lib/x.py'
        stuck = dict(_gh_issue(945, 'Stuck job', ['ready']), body=shared)
        first, other = _gh_issue(960, 'First', ['ready', 'priority:now']), _gh_issue(970, 'Next', ['ready', 'priority:next'])

        def tasks(_repo, _parent, issue_bodies):
            paths = declared_paths(issue_bodies.get(945))
            return [TaskPaths('issue-945', 945, paths)] if paths else []

        env, _, _ = self._build_env(gh_issues=[stuck, dict(first, body=shared), other])
        with patch('om_work_overlap.open_task_paths', side_effect=tasks):
            chosen, _ = start_ready._watch_start_offer(
                start_ready._list_open_github_issues(env), {}, [], {}, env, self.lead_run,
                skip=['issue-945'])
        self.assertEqual(chosen['number'], 970)

    def test_prepared_watch_start_ignores_its_worktree_and_skips_drift_or_pause(self):
        from om_work_overlap import TaskPaths

        issue = dict(_gh_issue(950, 'Prepared issue', ['ready', 'priority:now']), body='Touches: kit/lib/x.py')
        fresh = _gh_issue(951, 'Independent issue', ['ready'])
        path = self._write_record(950, state='unknown')
        record = json.loads(path.read_text())
        binding = {'handle': record['terminal_handle'], 'incarnationId': record['incarnation_id'],
                   'worktreeId': 'wid_950', 'worktreePath': record['worktree'], 'tabId': 'tab_950',
                   'leafId': 'leaf_950', 'ptyId': 'pty_950'}
        live = dict(binding, executionHostId='local', connected=True, orphaned=False, agentIdentity='codex')
        path.write_text(json.dumps(dict(record, source='watch', prepared=True, terminal=binding)))
        env, _, _ = self._build_env(gh_issues=[issue, fresh], live_terminals=[live])
        own = TaskPaths('issue-950', 950, frozenset({'kit/lib/x.py'}), 'a' * 40)
        with patch('om_work_overlap.open_task_paths', return_value=[own]):
            code, result = start_ready.prepare_watch_start(self.lead_run, env=env)
            self.assertEqual((code, result.get('state'), result.get('issue')), (0, 'prepared', 950))
            other, _, _ = self._build_env(gh_issues=[issue, fresh], live_terminals=[live],
                                          pod_config=_pod_config(paused=['codex']), memory_reading=(10 * 1024**3, None))
            code, result = start_ready.prepare_watch_start(self.lead_run, env=other)
            self.assertEqual((code, result.get('code')), (3, 'host_memory_low'))
            journal = json.loads((self.state_dir / 'delivery-refusals.json').read_text())
            self.assertEqual(journal[-1]['candidate'], 951)

    def test_refuses_duplicate_before_pod_objective_opens(self):
        # First start succeeds and records term_coord-896 as launched (no Pod objective yet).
        env1, _, launcher1 = self._build_env()
        code1, _ = start_ready.run_start_issue(896, env=env1)
        self.assertEqual(code1, 0)
        launcher1.assert_called_once()

        # Second request while term_coord-896 is live in Orca (still no Pod objective!) is refused.
        live_term = {
            'handle': 'term_coord-896',
            'incarnationId': 'inc_896',
            'executionHostId': 'local',
            'connected': True,
            'orphaned': False,
            'worktreePath': str(self.worktrees_root / 'os' / 'issue-896'),
        }
        env2, calls2, launcher2 = self._build_env(live_terminals=[live_term])
        code2, res2 = start_ready.run_start_issue(896, env=env2)
        self.assertEqual(code2, 3)
        self.assertEqual(res2['code'], 'duplicate_issue_start')
        launcher2.assert_not_called()
        self.assertFalse(any(cmd[:3] == ['omctl', 'tasks', 'add'] for cmd in calls2))

    def test_explicit_start_refuses_a_reserved_record(self):
        path = self._write_record(896, state='reserved', inc=None)
        record = json.loads(path.read_text(encoding='utf-8'))
        record.update(source='watch', terminal_handle=None)
        path.write_text(json.dumps(record) + '\n', encoding='utf-8')
        env, calls, launcher = self._build_env()
        self.assertEqual(start_ready.run_start_issue(896, env=env)[1]['code'], 'duplicate_issue_start')
        self.assertFalse(any(cmd[:3] == ['omctl', 'tasks', 'add'] for cmd in calls))
        launcher.assert_not_called()

    def test_watch_prepares_one_fresh_issue_without_sending_a_prompt(self):
        env, _, launcher = self._build_env(
            gh_issues=[_gh_issue(895, 'Reserved issue', ['ready']), _gh_issue(896, 'Next issue', ['ready'])],
            launcher_return={'ok': True, 'terminal': {'handle': 'term_coord-896', 'incarnationId': 'inc_896'}},
        )
        self._write_record(895, state='reserved')
        with patch.object(start_ready, '_add_watch_worktree') as add:
            add.side_effect = lambda *_, **__: (self.worktrees_root / 'os' / 'issue-896').mkdir(parents=True)
            code, res = start_ready.prepare_watch_start(self.lead_run, env=env)
        self.assertEqual((code, res['issue'], res['state']), (0, 896, 'prepared'))
        self.assertEqual(add.call_args.kwargs['display_name'], '#896 Next issue')
        self.assertTrue(launcher.call_args.kwargs['prepare_only'])
        self.assertEqual(launcher.call_args.kwargs['lead_run'], self.lead_run)
        saved = json.loads((self.state_dir / 'os' / 'issue-896.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['state'], 'unknown')
        self.assertEqual(saved['terminal_handle'], 'term_coord-896')

    def test_a_tab_at_the_path_of_a_ready_issue_stops_it_before_its_folder_and_the_next_look_starts_it(self):
        """#1304 R1.10: a sleeping tab counts too; nothing is left behind that keeps the issue from a later sweep."""
        path = self.worktrees_root / 'os' / 'issue-896'
        tab = {'handle': 'term_left', 'connected': False, 'orphaned': False, 'executionHostId': 'local', 'worktreePath': str(path),
               'worktreeId': None, 'incarnationId': None, 'agentIdentity': None}
        env, _, launcher = self._build_env(
            gh_issues=[_gh_issue(896, 'First', ['ready', 'priority:now']), _gh_issue(897, 'Second', ['ready'])], live_terminals=[tab],
            launcher_return={'ok': True, 'terminal': {'handle': 'term_coord', 'incarnationId': 'inc'}})
        unseen = {'job': 'issue-896', 'worktree': str(path)}
        with patch.object(start_ready, '_add_watch_worktree', side_effect=lambda _task, made, **_: made.mkdir(parents=True)):
            for _ in range(3):
                code, result = start_ready.prepare_watch_start(self.lead_run, env=env)
                self.assertEqual((code, result['code'], result['unseen']), (3, 'coordinator_tabs_unseen', unseen), result)
            self.assertFalse(path.exists() or (self.state_dir / 'os' / 'issue-896.json').exists() or (self.state_dir / 'issue-896.json').exists())
            launcher.assert_not_called()
            self.assertEqual(start_ready.prepare_watch_start(self.lead_run, env=env, skip=['issue-896'])[1].get('issue'), 897)
            (self.state_dir / 'os' / 'issue-897.json').unlink()
            self.assertEqual(start_ready.prepare_watch_start(self.lead_run, env=env, seen=['term_left'])[1].get('issue'), 896)

    def test_a_tab_that_opens_in_the_folder_watch_just_made_does_not_lose_the_issue(self):
        import om_coordinator_launch as launch

        path, tabs = self.worktrees_root / 'os' / 'issue-896', []
        refused = launch.Refused('coordinator_tabs_unseen', detail='Tabs: term_fresh')
        refused.nothing_started = True

        def opened(*_args, seen=(), **_kwargs):
            if not seen:
                tabs.append({'handle': 'term_fresh', 'connected': True, 'orphaned': False, 'executionHostId': 'local',
                             'worktreePath': str(path), 'worktreeId': None, 'incarnationId': None, 'agentIdentity': None})
                raise refused
            return {'ok': True, 'terminal': {'handle': 'term_coord', 'incarnationId': 'inc'}}

        for again in (False, True):
            with self.subTest(again=again):
                tabs.clear()
                env, _, launcher = self._build_env(live_terminals=tabs, launcher_side_effect=refused if again else opened)
                with patch.object(start_ready, '_add_watch_worktree', side_effect=lambda _task, made, **_: made.mkdir(parents=True)):
                    _, result = start_ready.prepare_watch_start(self.lead_run, env=env)
                self.assertEqual(launcher.call_count, 2)
                if again:
                    self.assertEqual((result['code'], result['unseen'].get('made')), ('coordinator_tabs_unseen', True))
                else:
                    self.assertEqual((result.get('state'), result.get('issue')), ('prepared', 896), result)
                    path.rmdir()
                    (self.state_dir / 'os' / 'issue-896.json').unlink()

    def test_watch_starts_ready_issue_on_first_pass_after_its_dependency_closes(self):
        import om_monitor as monitor

        issue = _gh_issue(950, 'Wait for dependency', ['ready'])
        dependency = {'number': 949, 'state': 'OPEN'}
        issue['blockedBy'] = {'nodes': [dependency], 'totalCount': 1}
        path = self.worktrees_root / 'os' / 'issue-950'
        terminal = {'handle': 'term_coord-950', 'incarnationId': 'inc_950', 'ptyId': 'pty',
                    'worktreePath': str(path), 'worktreeId': 'wt', 'tabId': 'tab', 'leafId': 'leaf'}
        env, _, launcher = self._build_env(
            gh_issues=[issue], launcher_return={'ok': True, 'terminal': terminal},
        )
        store = MagicMock()
        store.state.return_value = {'setup': True, 'mode': 'normal', 'epoch': 8}
        store.foreign.return_value = False
        watch = monitor.Monitor(store=store)
        started = {'ok': True, 'issue': 950, 'state': 'started'}
        receipt = {'route': start_ready._default_codex_route()}

        def owner_unit(_code, lead_run, *args, timeout):
            self.assertEqual(lead_run, self.lead_run)
            if not args:
                return start_ready.prepare_watch_start(lead_run, env=env)[1]
            self.assertEqual((args[0], json.loads(args[1]), args[2]),
                             ('950', terminal, start_ready.watch_receipt_digest(receipt)))
            return started

        with (patch.object(monitor.c, 'HOME', self.root),
              patch.object(start_ready, '_add_watch_worktree', side_effect=lambda *_, **__: path.mkdir(parents=True)) as add,
              patch.object(start_ready, 'watch_lead_worktree', return_value=str(path.parent / 'lead')),
              patch.object(watch, '_dev_os_lead_run', return_value=self.lead_run),
              patch.object(watch, '_watch_ready_unit', side_effect=owner_unit) as unit,
              patch('om_coordinator_launch._verify_coordinator_replacement', return_value=(receipt, None))):
            self.assertEqual(watch._watch_start_ready(8), {'ok': True, 'state': 'none'})
            unit.assert_called_once()
            add.assert_not_called()
            launcher.assert_not_called()
            dependency['state'] = 'CLOSED'
            self.assertEqual(watch._watch_start_ready(8), started)
        self.assertEqual(unit.call_count, 3)
        self.assertTrue(launcher.call_args.kwargs['prepare_only'])

    def test_closed_blocker_can_start_while_open_and_unreadable_blockers_refuse(self):
        import om_worktree

        closed_issue = _gh_issue(951, 'Closed blocker can start', ['ready'])
        closed_issue['blockedBy'] = {'totalCount': 1, 'nodes': [{'number': 950, 'state': 'CLOSED'}]}
        open_issue = _gh_issue(952, 'Open blocker stays blocked', ['ready'])
        open_issue['blockedBy'] = {'totalCount': 1, 'nodes': [{'number': 950, 'state': 'OPEN'}]}
        truncated_issue = _gh_issue(953, 'Truncated blocker refuses', ['ready'])
        truncated_issue['blockedBy'] = {'totalCount': 2, 'nodes': [{'number': 950, 'state': 'CLOSED'}]}
        bad_state_issue = _gh_issue(954, 'Unknown blocker state refuses', ['ready'])
        bad_state_issue['blockedBy'] = {'totalCount': 1, 'nodes': [{'number': 950, 'state': 'UNKNOWN'}]}

        env, _, _ = self._build_env(gh_issues=[closed_issue, open_issue, truncated_issue, bad_state_issue])
        selection = start_ready.select_ready_issues(env=env)
        self.assertEqual([item['number'] for item in selection['eligible']], [951])
        excluded = {item['number']: item['reason'] for item in selection['excluded']}
        self.assertEqual(excluded[952], 'blocked on #950')
        self.assertEqual(excluded[953], 'issue dependencies unavailable')
        self.assertEqual(excluded[954], 'issue dependencies unavailable')

        # Worktree creation (`omctl tasks add`) applies the same rule: closed allows, open/unreadable refuse.
        with patch('om_priority.read_issue', return_value=closed_issue):
            om_worktree._check_issue_overlap('os', 'issue-951')
        for bad_row, expected in (
            (open_issue, 'blocked on #950'),
            (truncated_issue, 'issue dependencies unavailable'),
            (bad_state_issue, 'issue dependencies unavailable'),
            ({**closed_issue, 'blockedBy': 'corrupt'}, 'issue dependencies unavailable'),
        ):
            with self.subTest(expected=expected), patch('om_priority.read_issue', return_value=bad_row):
                with self.assertRaisesRegex(ValueError, expected):
                    om_worktree._check_issue_overlap('os', f"issue-{bad_row['number']}")

    def test_watch_prepares_the_oldest_issue_at_the_highest_level(self):
        issues = [
            {**_gh_issue(894, 'Earlier lower priority', ['ready']), 'createdAt': '2026-12-01T00:00:00+00:00'},
            {**_gh_issue(895, 'Newer urgent', ['ready', 'priority:now']), 'createdAt': '2026-12-03T00:00:00+00:00'},
            {**_gh_issue(896, 'Older urgent', ['ready', 'priority:now']), 'createdAt': '2026-12-02T00:00:00+00:00'},
        ]
        env, _, _ = self._build_env(gh_issues=issues)
        with patch.object(start_ready, '_add_watch_worktree', side_effect=lambda task, path, **_: path.mkdir(parents=True)):
            code, result = start_ready.prepare_watch_start(self.lead_run, env=env)
        self.assertEqual((code, result.get('issue'), result.get('state')), (0, 896, 'prepared'))

    def test_watch_start_leaves_tied_slot_for_admissible_restart(self):
        _write_pod_log(self.objectives_dir, 'issue-897', _issue_log_entry('issue-897', 897))
        env, _, launcher = self._build_env(
            gh_issues=[_gh_issue(896, 'Urgent new issue', ['ready', 'priority:now'])],
            pod_objectives=[_pod_row('issue-897')],
        )
        with patch('om_resume_stopped.watch_restart_candidate', return_value=({'priority': 'now'}, None)) as compare:
            self.assertEqual(start_ready.prepare_watch_start(self.lead_run, env=env),
                             (0, {'ok': True, 'state': 'none'}))
        compare.assert_called_once()
        launcher.assert_not_called()

    def test_1090_prepare_watch_start_forwards_external_handoff_hops_to_restart_comparison(self):
        """#1090 a1.5: ready-start comparison receives the same live-sweep external_handoff_hops as Watch restart."""
        _write_pod_log(self.objectives_dir, 'issue-897', _issue_log_entry('issue-897', 897))
        env, _, _ = self._build_env(
            gh_issues=[_gh_issue(896, 'Ready work', labels=['ready', 'priority:next'])],
            pod_objectives=[_pod_row('issue-897')],
        )
        ext_hops = {'j3w1/os::issue-897': [
            {'at': 1_797_000_000.0, 'source': 'sweep', 'terminal': 'term_s1'},
            {'at': 1_797_000_300.0, 'source': 'sweep', 'terminal': 'term_s2'},
        ]}
        with patch('om_resume_stopped.watch_restart_candidate', return_value=({'priority': 'now'}, None)) as compare:
            self.assertEqual(
                start_ready.prepare_watch_start(self.lead_run, env=env, external_handoff_hops=ext_hops),
                (0, {'ok': True, 'state': 'none'}),
            )
        compare.assert_called_once()
        self.assertEqual(compare.call_args.kwargs.get('external_handoff_hops'), ext_hops)

    def test_1090_dry_run_lists_terminals_for_watch_restart_reservation_after_pod_drop(self):
        """#1090 a3.1: dry-run loads Orca terminal inventory when an unsubmitted Watch restart exists after Pod drop."""
        import om_resume_stopped as rs

        wt = str(self.worktrees_root / 'os' / 'issue-897')
        binding = {
            'handle': 'term_watch-897', 'incarnationId': 'inc_897',
            'worktreeId': 'wid_897', 'worktreePath': wt,
            'tabId': 'tab_897', 'leafId': 'leaf_897', 'ptyId': 'pty_897',
        }
        restart_record = {
            'schema': rs.WATCH_RESTART_RECORD_SCHEMA,
            'objective': 'issue-897',
            'run': 'run_dropped897',
            'worktree': wt,
            'source': 'watch',
            'state': 'unknown',
            'prepared': True,
            'prompt_attempted': False,
            'terminal': binding,
            'route': start_ready._default_codex_route(),
            'boot_id': 'boot-fixture',
        }
        self.state_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        rec_path = self.state_dir / 'restart-issue-897.json'
        rec_path.write_text(json.dumps(restart_record), encoding='utf-8')
        os.chmod(rec_path, 0o600)
        live_term = dict(binding, executionHostId='local', connected=True, orphaned=False, agentIdentity='codex')

        # Pane still live after Pod drop -> dry-run lists terminals and keeps working count at 1.
        env_live, calls_live, _ = self._build_env(gh_issues=[], pod_objectives=[], live_terminals=[live_term])
        code_live, res_live = start_ready.run_dry_run(env=env_live)
        self.assertEqual((code_live, res_live.get('ok')), (0, True))
        self.assertTrue(any(c[:3] == ['orca', 'terminal', 'list'] for c in calls_live))
        self.assertEqual(res_live['working_coordinators'], 1)
        self.assertEqual(res_live['working_objectives'], ['issue-897'])

        # Pane gone after Pod drop -> dry-run lists terminals and releases the obsolete slot.
        env_gone, calls_gone, _ = self._build_env(gh_issues=[], pod_objectives=[], live_terminals=[])
        code_gone, res_gone = start_ready.run_dry_run(env=env_gone)
        self.assertEqual((code_gone, res_gone.get('ok')), (0, True))
        self.assertTrue(any(c[:3] == ['orca', 'terminal', 'list'] for c in calls_gone))
        self.assertEqual(res_gone['working_coordinators'], 0)
        self.assertEqual(res_gone['working_objectives'], [])

        # Unreadable terminal inventory -> dry-run fails closed rather than undercounting to 0.
        env_err, _, _ = self._build_env(
            gh_issues=[], pod_objectives=[], terminal_list_override=(1, '', 'orca list failed'),
        )
        code_err, res_err = start_ready.run_dry_run(env=env_err)
        self.assertEqual((code_err, res_err.get('ok')), (3, False))

    def test_effective_queue_keeps_fresh_issue_unpositioned_during_pod_hold(self):
        env, _, _ = self._build_env()
        with patch.object(start_ready, '_check_pod_role_holds', side_effect=start_ready.StartReadyRefused(
                'pod_implement_held', 'Pod implement role held')), start_ready._start_ready_lock(env) as fd:
            selection, _ = priority._selection(env, fd)
        self.assertEqual(selection['eligible'], [])
        self.assertEqual(selection['excluded'][0]['reason'], 'Pod implement role held')
        self.assertIsNone(selection['excluded'][0]['position'])

    def test_effective_queue_holds_fresh_issue_while_every_route_is_paused(self):
        config = _pod_config()
        config['paused_agents'] = ['codex', 'antigravity', 'claude']
        env, _, _ = self._build_env(pod_config=config)
        with start_ready._start_ready_lock(env) as fd:
            selection, _ = priority._selection(env, fd)
        self.assertEqual(selection['eligible'], [])
        self.assertEqual(selection['excluded'][0]['reason'], 'all coordinator routes on hold')
        self.assertIsNone(selection['excluded'][0]['position'])

    def test_effective_queue_excludes_a_ready_issue_with_an_existing_worktree(self):
        env, _, _ = self._build_env()
        (self.worktrees_root / 'os' / 'issue-896').mkdir(parents=True)
        with start_ready._start_ready_lock(env) as fd:
            selection, _ = priority._selection(env, fd)
        self.assertEqual(selection['eligible'], [])
        self.assertEqual(selection['excluded'][0]['reason'], 'existing task worktree')
        self.assertIsNone(selection['excluded'][0]['position'])

    def test_submit_watch_start_rechecks_wait_and_hold_labels_before_prompt(self):
        import om_coordinator_launch as launch
        import om_roles_thin as roles

        worktree = str(self.worktrees_root / 'os' / 'issue-896')
        binding = dict(handle='term_coord-896', incarnationId='inc_896', worktreeId='child_id',
                       worktreePath=worktree, tabId='tab_id', leafId='leaf_id', ptyId='pty_id')
        shown = dict(binding, executionHostId='local', connected=True, orphaned=False, agentIdentity='antigravity')
        placement = ['child_gen', 'parent_id', 'parent_gen']
        route = roles.COORDINATOR_ROUTES_BY_TIER['standard'][0]
        receipt = {'placement': placement, 'tier': 'standard', 'route': route}
        digest = start_ready.watch_receipt_digest(receipt)
        path = self._write_record(896, state='unknown', handle=binding['handle'], inc=binding['incarnationId'])
        saved = dict(json.loads(path.read_text()), source='watch', terminal=binding, prepared=True,
                     tier='standard', route=route)
        path.write_text(json.dumps(saved), encoding='utf-8')
        env, _, _ = self._build_env(
            gh_issues=[_gh_issue(896, 'Now waiting', ['ready', 'wait:event'])],
            live_terminals=[shown],
        )

        with patch.object(launch, 'coordinator_status_path'), \
                patch.object(roles, 'read_status_file', return_value=receipt), \
                patch.object(launch, 'analyst_workspace', return_value=({}, placement)), \
                patch.object(launch, '_local_call', side_effect=[{'terminal': shown}, {'worktrees': []}]), \
                patch.object(launch, '_send_coordinator_prompt') as send_prompt:
            res = start_ready.submit_watch_start(896, self.lead_run, binding, digest, env=env)
        self.assertFalse(res['ok'])
        self.assertEqual(res['code'], 'watch_launch_unconfirmed')
        send_prompt.assert_not_called()
        self.assertFalse(json.loads(path.read_text()).get('prompt_attempted'))

    def test_prepared_standard_start_loses_priority_and_cannot_submit_after_tier_drift(self):
        import om_coordinator_launch as launch
        import om_roles_thin as roles

        path = self._write_record(896, state='unknown')
        record = json.loads(path.read_text())
        binding = dict(handle=record['terminal_handle'], incarnationId=record['incarnation_id'], worktreeId='child',
                       worktreePath=record['worktree'], tabId='tab', leafId='leaf', ptyId='pty')
        shown = dict(binding, executionHostId='local', connected=True, orphaned=False, agentIdentity='antigravity')
        placement = ['child_gen', 'parent_id', 'parent_gen']
        route = roles.COORDINATOR_ROUTES_BY_TIER['standard'][0]
        receipt = dict(placement=placement, tier='standard', route=route)
        record.update(source='watch', terminal=binding, prepared=True, tier='standard', route=route)
        path.write_text(json.dumps(record))
        for labels, body in ((['deep'], ''), ([], 'Tier: Complex')):
            first = dict(_gh_issue(896, 'Prepared', ['ready', 'priority:now', *labels]), body=body)
            env, _, _ = self._build_env(gh_issues=[first, _gh_issue(897, 'Fresh', ['ready'])], live_terminals=[shown])
            issues = start_ready._list_open_github_issues(env)
            chosen, _ = start_ready._watch_start_offer(
                issues, {}, [record], {binding['handle']: shown}, env, self.lead_run)
            self.assertEqual(chosen['number'], 897)
            with patch.object(launch, 'coordinator_status_path'), \
                    patch.object(roles, 'read_status_file', return_value=receipt), \
                    patch.object(launch, 'analyst_workspace', return_value=({}, placement)), \
                    patch.object(launch, '_local_call', side_effect=[{'terminal': shown}, {'worktrees': []}]), \
                    patch.object(launch, '_send_coordinator_prompt') as send:
                result = start_ready.submit_watch_start(
                    896, self.lead_run, binding, start_ready.watch_receipt_digest(receipt), env=env)
                self.assertFalse(result['ok'])
                send.assert_not_called()
                self.assertFalse(json.loads(path.read_text()).get('prompt_attempted'))

    def test_submit_watch_start_rechecks_labels_right_before_the_prompt(self):
        import om_coordinator_launch as launch
        import om_roles_thin as roles

        worktree = str(self.worktrees_root / 'os' / 'issue-896')
        binding = dict(handle='term_coord-896', incarnationId='inc_896', worktreeId='child_id',
                       worktreePath=worktree, tabId='tab_id', leafId='leaf_id', ptyId='pty_id')
        shown = dict(binding, executionHostId='local', connected=True, orphaned=False, agentIdentity='antigravity')
        placement = ['child_gen', 'parent_id', 'parent_gen']
        route = roles.COORDINATOR_ROUTES_BY_TIER['standard'][0]
        receipt = {'placement': placement, 'tier': 'standard', 'route': route}
        digest = start_ready.watch_receipt_digest(receipt)
        path = self._write_record(896, state='unknown', handle=binding['handle'], inc=binding['incarnationId'])
        saved = dict(json.loads(path.read_text()), source='watch', terminal=binding, prepared=True,
                     tier='standard', route=route)
        path.write_text(json.dumps(saved), encoding='utf-8')
        issue_reads = [
            [_gh_issue(896, 'Held before prompt', ['ready', 'wait:event'])],
        ]
        seen_reads = []
        env, _, _ = self._build_env(live_terminals=[shown])
        orig_run = env.run_cmd

        def dynamic_run(args, *, timeout=30):
            if args[:3] == ['gh', 'issue', 'list']:
                seen_reads.append(args)
                batch = issue_reads.pop(0) if issue_reads else []
                return 0, json.dumps(batch), ''
            return orig_run(args, timeout=timeout)

        env.run_cmd = dynamic_run
        with patch.object(launch, 'coordinator_status_path'), \
                patch.object(roles, 'read_status_file', return_value=receipt), \
                patch.object(launch, 'analyst_workspace', return_value=({}, placement)), \
                patch.object(launch, '_local_call', side_effect=[{'terminal': shown}, {'worktrees': []}]), \
                patch.object(launch, '_send_coordinator_prompt') as send_prompt:
            res = start_ready.submit_watch_start(896, self.lead_run, binding, digest, env=env)
        self.assertFalse(res['ok'])
        self.assertEqual(res['code'], 'watch_launch_unconfirmed')
        self.assertEqual(len(seen_reads), 1)
        send_prompt.assert_not_called()
        self.assertFalse(json.loads(path.read_text()).get('prompt_attempted'))

    def test_prepared_complex_sol_receipt_survives_the_route_change(self):
        import om_coordinator_launch as launch
        import om_core as c
        import om_roles_thin as roles

        worktree = self.worktrees_root / 'os' / 'issue-896'
        binding = dict(handle='term_legacy-tier-receipt', incarnationId='inc_legacy', worktreeId='child_id',
                       worktreePath=str(worktree), tabId='tab_id', leafId='leaf_id', ptyId='pty_id')
        terminal = dict(binding, executionHostId='local', connected=True, orphaned=False, agentIdentity='codex')
        placement = ['child_gen', 'parent_id', 'parent_gen']
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}
        cache_root = self.root / 'legacy-coordinator-cache'
        with patch.object(c, 'HOME', self.root):
            real_path = launch.coordinator_status_path(worktree, binding['handle'])
            self.assertFalse(real_path.exists())
            with patch.object(roles, 'CLAUDE_STATUS_DIR', cache_root), \
                    patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch.object(roles, 'coordinator_route_tier', return_value='complex'):
                receipt_path = launch.coordinator_status_path(worktree, binding['handle'])
                self.assertTrue(receipt_path.is_relative_to(cache_root))
                receipt = launch.write_coordinator_launch(
                    receipt_path, binding, {'pid': 21, 'start_ticks': '3'}, {'pid': 10, 'start_ticks': '1'},
                    route, placement, {'tty': 2, 'dev': 1, 'ino': 2, 'session': {'pid': 21, 'start_ticks': '3'}},
                    '/usr/bin/codex',
                )
            self.assertIsNotNone(receipt)
            self.assertFalse(real_path.exists())
            self.assertEqual(json.loads(receipt[1])['tier'], 'complex')

            path = self._write_record(896, state='unknown', handle=binding['handle'], inc=binding['incarnationId'])
            saved = dict(json.loads(path.read_text()), source='watch', terminal=binding, prepared=True,
                         tier='complex', route=route, worktree=str(worktree))
            path.write_text(json.dumps(saved), encoding='utf-8')
            config = dict(_pod_config(), enabled=['codex/gpt-6.2-sol/high'], preferred=None, pinned=None)
            env, _, _ = self._build_env(live_terminals=[terminal], pod_config=config)
            self.assertTrue(start_ready._prepared_watch_pane(saved, env, self.lead_run))
            with self.assertRaisesRegex(start_ready.StartReadyRefused, 'disabled in Pod config'):
                start_ready._check_prepared_route(env, route, dict(config, enabled=[]))
            with self.assertRaisesRegex(start_ready.StartReadyRefused, 'paused or draining'):
                start_ready._check_prepared_route(env, route, dict(config, paused_agents=['codex']))
            exhausted = _healthy_quota_snap(now=env.current_time(), codex_used=100, codex_extra={'enabled': False})
            rate_limited = _healthy_quota_snap(now=env.current_time(), codex_status='rate_limited')
            unreadable = _healthy_quota_snap(now=env.current_time(), codex_status='unavailable')
            for quota in (exhausted, rate_limited, unreadable):
                with patch.object(env, 'quota_reader', return_value=quota), \
                        patch.object(roles, 'CLAUDE_STATUS_DIR', cache_root), \
                        patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                        patch.object(launch, 'analyst_workspace', return_value=({}, placement)), \
                        patch.object(launch, '_local_call', side_effect=[{'terminal': terminal}, {'worktrees': []}]), \
                        patch.object(launch, '_send_coordinator_prompt') as blocked_send:
                    _, held = start_ready.prepare_watch_start(self.lead_run, env=env)
                    self.assertNotEqual(held.get('state'), 'prepared', held)
                    stopped = start_ready.submit_watch_start(
                        896, self.lead_run, binding, start_ready.watch_receipt_digest(json.loads(receipt[1])), env=env,
                    )
                    self.assertEqual(stopped['code'], 'prepared_route_held', stopped)
                    blocked_send.assert_not_called()
                    self.assertFalse(json.loads(path.read_text()).get('prompt_attempted'))
            code, prepared = start_ready.prepare_watch_start(self.lead_run, env=env)
            self.assertEqual((code, prepared['state'], prepared['recorded_tier']), (0, 'prepared', 'complex'))
            with patch.object(roles, 'CLAUDE_STATUS_DIR', cache_root), \
                    patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch.object(launch, 'analyst_workspace', return_value=({}, placement)), \
                    patch.object(launch, '_local_call', side_effect=[{'terminal': terminal}, {'worktrees': []}]), \
                    patch.object(start_ready, '_check_prepared_route', wraps=start_ready._check_prepared_route) as check, \
                    patch.object(launch, '_send_coordinator_prompt', return_value=(True, None)) as send:
                started = start_ready.submit_watch_start(
                    896, self.lead_run, binding, start_ready.watch_receipt_digest(json.loads(receipt[1])), env=env,
                )
                check.assert_called_once()
                self.assertIn('Coordinator launch tier: complex', send.call_args.args[1])
                self.assertEqual(started.get('state'), 'started', started)
                self.assertEqual(json.loads(path.read_text())['route'], route)
            self.assertFalse(real_path.exists())

    def test_prepared_complex_astra_medium_receipt_survives_the_route_change(self):
        import om_coordinator_launch as launch
        import om_core as c
        import om_roles_thin as roles

        worktree = self.worktrees_root / 'os' / 'issue-896'
        binding = dict(handle='term_legacy-astra-med', incarnationId='inc_astra_med', worktreeId='child_id',
                       worktreePath=str(worktree), tabId='tab_id', leafId='leaf_id', ptyId='pty_id')
        terminal = dict(binding, executionHostId='local', connected=True, orphaned=False, agentIdentity='codex')
        placement = ['child_gen', 'parent_id', 'parent_gen']
        route = {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'medium'}
        cache_root = self.root / 'legacy-astra-med-cache'
        with patch.object(c, 'HOME', self.root):
            with patch.object(roles, 'CLAUDE_STATUS_DIR', cache_root), \
                    patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch.object(roles, 'coordinator_route_tier', return_value='complex'):
                receipt_path = launch.coordinator_status_path(worktree, binding['handle'])
                receipt = launch.write_coordinator_launch(
                    receipt_path, binding, {'pid': 21, 'start_ticks': '3'}, {'pid': 10, 'start_ticks': '1'},
                    route, placement, {'tty': 2, 'dev': 1, 'ino': 2, 'session': {'pid': 21, 'start_ticks': '3'}},
                    '/usr/bin/codex',
                )
            self.assertIsNotNone(receipt)
            self.assertEqual(json.loads(receipt[1])['tier'], 'complex')
            digest = start_ready.watch_receipt_digest(json.loads(receipt[1]))

            path = self._write_record(896, state='unknown', handle=binding['handle'], inc=binding['incarnationId'])
            saved = dict(json.loads(path.read_text()), source='watch', terminal=binding, prepared=True,
                         tier='complex', route=route, worktree=str(worktree))
            path.write_text(json.dumps(saved), encoding='utf-8')

            # Disabled in Pod config -> held in both prepare_watch_start and submit_watch_start.
            disabled_cfg = dict(_pod_config(), enabled=['antigravity/gemini-4-neon/high', 'codex/gpt-6.3-astra/high'],
                                preferred=None, pinned=None)
            env_dis, _, _ = self._build_env(live_terminals=[terminal], pod_config=disabled_cfg)
            with patch.object(roles, 'CLAUDE_STATUS_DIR', cache_root), \
                    patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch.object(launch, 'analyst_workspace', return_value=({}, placement)), \
                    patch.object(launch, '_local_call', side_effect=[{'terminal': terminal}, {'worktrees': []}]), \
                    patch.object(launch, '_send_coordinator_prompt') as blocked_send:
                _, held_dis = start_ready.prepare_watch_start(self.lead_run, env=env_dis, include_queue_state=True)
                self.assertEqual(held_dis.get('reason'), 'prepared_route_held', held_dis)
                stopped_dis = start_ready.submit_watch_start(896, self.lead_run, binding, digest, env=env_dis)
                self.assertEqual(stopped_dis['code'], 'prepared_route_held', stopped_dis)
                blocked_send.assert_not_called()
                self.assertFalse(json.loads(path.read_text()).get('prompt_attempted'))

            # Enabled in Pod config, but Codex quota exhausted -> held in both prepare and submit.
            enabled_cfg = dict(_pod_config(), enabled=['codex/gpt-6.3-astra/medium'], preferred=None, pinned=None)
            env, _, _ = self._build_env(live_terminals=[terminal], pod_config=enabled_cfg)
            exhausted = _healthy_quota_snap(now=env.current_time(), codex_used=100, codex_extra={'enabled': False})
            with patch.object(env, 'quota_reader', return_value=exhausted), \
                    patch.object(roles, 'CLAUDE_STATUS_DIR', cache_root), \
                    patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch.object(launch, 'analyst_workspace', return_value=({}, placement)), \
                    patch.object(launch, '_local_call', side_effect=[{'terminal': terminal}, {'worktrees': []}]), \
                    patch.object(launch, '_send_coordinator_prompt') as blocked_send:
                _, held_q = start_ready.prepare_watch_start(self.lead_run, env=env, include_queue_state=True)
                self.assertEqual(held_q.get('reason'), 'prepared_route_held', held_q)
                stopped_q = start_ready.submit_watch_start(896, self.lead_run, binding, digest, env=env)
                self.assertEqual(stopped_q['code'], 'prepared_route_held', stopped_q)
                blocked_send.assert_not_called()
                self.assertFalse(json.loads(path.read_text()).get('prompt_attempted'))

            # Healthy enabled config -> prepares as Complex and submits prompt declaring Complex tier.
            code, prepared = start_ready.prepare_watch_start(self.lead_run, env=env)
            self.assertEqual((code, prepared['state'], prepared['recorded_tier']), (0, 'prepared', 'complex'))
            with patch.object(roles, 'CLAUDE_STATUS_DIR', cache_root), \
                    patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch.object(launch, 'analyst_workspace', return_value=({}, placement)), \
                    patch.object(launch, '_local_call', side_effect=[{'terminal': terminal}, {'worktrees': []}]), \
                    patch.object(launch, '_send_coordinator_prompt', return_value=(True, None)) as send:
                started = start_ready.submit_watch_start(896, self.lead_run, binding, digest, env=env)
                self.assertIn('Coordinator launch tier: complex.', send.call_args.args[1])
                self.assertEqual(started.get('state'), 'started', started)
                self.assertEqual(json.loads(path.read_text())['route'], route)

    def test_watch_submission_pins_receipt_and_retains_an_ambiguous_send(self):
        import om_coordinator_launch as launch
        import om_roles_thin as roles

        worktree = str(self.worktrees_root / 'os' / 'issue-896')
        binding = dict(handle='term_coord-896', incarnationId='inc_896', worktreeId='child_id',
                       worktreePath=worktree, tabId='tab_id', leafId='leaf_id', ptyId='pty_id')
        shown = dict(binding, executionHostId='local', connected=True, orphaned=False, agentIdentity='antigravity')
        placement = ['child_gen', 'parent_id', 'parent_gen']
        route = roles.COORDINATOR_ROUTES_BY_TIER['complex'][0]
        receipt = {'placement': placement, 'tier': 'complex', 'route': route}
        path = self._write_record(896, state='unknown', handle=binding['handle'], inc=binding['incarnationId'])
        saved = dict(json.loads(path.read_text()), source='watch', terminal=binding, prepared=True,
                     tier='complex', route=route)
        path.write_text(json.dumps(saved), encoding='utf-8')
        env, _, _ = self._build_env(live_terminals=[shown])

        def submit(digest):
            return start_ready.submit_watch_start(896, self.lead_run, binding, digest, env=env)

        with patch.object(launch, 'coordinator_status_path'), \
                patch.object(roles, 'read_status_file', return_value=receipt), \
                patch.object(launch, 'analyst_workspace', return_value=({}, placement)), \
                patch.object(launch, '_local_call') as native:
            native.return_value = {'terminal': shown}
            self.assertFalse(submit('wrong')['ok'])
            self.assertEqual(native.call_count, 1)
            digest = start_ready.watch_receipt_digest(receipt)
            healthy = env.memory_reader
            env.memory_reader = lambda: (10 * 1024**3, None)
            native.side_effect = [{'terminal': shown}, {'worktrees': []}]
            native.reset_mock()
            self.assertEqual(submit(digest)['code'], 'host_memory_low')
            self.assertEqual(native.call_count, 2)
            self.assertFalse(json.loads(path.read_text()).get('prompt_attempted'))
            urgent, _, _ = self._build_env(
                gh_issues=[_gh_issue(896, 'Prepared issue', ['ready']), _gh_issue(897, 'Urgent issue', ['ready', 'priority:now'])],
                live_terminals=[shown], memory_reading=(10 * 1024**3, None),
            )
            code, refused = start_ready.prepare_watch_start(self.lead_run, env=urgent)
            self.assertEqual((code, refused['code']), (3, 'host_memory_low'))
            journal = json.loads((self.state_dir / 'delivery-refusals.json').read_text())
            self.assertEqual(journal[-1]['candidate'], 897)
            env.memory_reader = healthy
            with patch.object(start_ready, '_read_pod_config', return_value=_pod_config(paused=['agy-gemini'])):
                native.side_effect = [{'terminal': shown}, {'worktrees': []}]
                native.reset_mock()
                self.assertEqual(submit(digest)['code'], 'prepared_route_held')
                self.assertEqual(native.call_count, 2)
            code, prepared = start_ready.prepare_watch_start(self.lead_run, env=env)
            self.assertEqual((code, prepared['state'], prepared['terminal']), (0, 'prepared', binding))
            ready_screen = {'terminal': {'handle': binding['handle'], 'source': 'screen', 'status': 'running', 'tail': ['> ']}}
            native.side_effect = [{'terminal': shown}, {'worktrees': []}, ready_screen, subprocess.TimeoutExpired('orca', 5)]
            native.reset_mock()
            self.assertFalse(submit(digest)['ok'])
            self.assertEqual(native.call_args.args[1:3], ('terminal', 'send'))
            record = json.loads(path.read_text())
            self.assertEqual(record['state'], 'unknown')
            self.assertTrue(record['prompt_attempted'])
            native.reset_mock()
            self.assertFalse(submit(digest)['ok'])
            native.assert_not_called()

            path.write_text(json.dumps(saved), encoding='utf-8')
            native.side_effect = [{'terminal': shown}, {'worktrees': []}, ready_screen,
                                  {'send': {'accepted': True, 'handle': binding['handle'],
                                            'prompt': {'stages': ['input_accepted', 'turn_started'],
                                                       'observation': 'turn_started'}}}]
            self.assertEqual(submit(digest), {'ok': True, 'issue': 896, 'state': 'started'})
            self.assertIn('Coordinator launch tier: complex. Route: antigravity/gemini-4-neon/high',
                          native.call_args.args[native.call_args.args.index('--text') + 1])
            self.assertEqual(json.loads(path.read_text())['state'], 'launched')

    def test_submit_watch_start_agy_dismisses_notice_and_requires_turn_started_962(self):
        import om_coordinator_launch as launch
        import om_roles_thin as roles

        worktree = str(self.worktrees_root / 'os' / 'issue-962')
        binding = dict(handle='term_coord-962', incarnationId='inc_962', worktreeId='child_id',
                       worktreePath=worktree, tabId='tab_id', leafId='leaf_id', ptyId='pty_id')
        shown = dict(binding, executionHostId='local', connected=True, orphaned=False, agentIdentity='antigravity')
        placement = ['child_gen', 'parent_id', 'parent_gen']
        receipt = {'placement': placement}
        agy_route = {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'}
        path = self._write_record(962, state='unknown', handle=binding['handle'], inc=binding['incarnationId'])
        saved = dict(json.loads(path.read_text()), source='watch', terminal=binding, route=agy_route)
        path.write_text(json.dumps(saved), encoding='utf-8')
        env, _, _ = self._build_env(gh_issues=[_gh_issue(962, 'Agy notice dismiss', ['ready'])])
        digest = start_ready.watch_receipt_digest(receipt)

        # Case A: notice shown on fixture pane -> dismissed with Esc -> prompt starts turn -> ok.
        notice_visible = [True]

        def fake_local_call(_native, *argv, timeout=None):
            if argv[:2] == ('terminal', 'show'):
                return {'terminal': shown}
            if argv[:2] == ('worktree', 'ps'):
                return {'worktrees': []}
            if argv[:2] == ('terminal', 'read'):
                tail = (
                    ['Auto is now the default agent mode', 'esc to dismiss']
                    if notice_visible[0]
                    else ['> ']
                )
                return {'terminal': {'handle': binding['handle'], 'source': 'screen', 'status': 'running',
                                     'truncated': False, 'limited': False, 'tail': tail}}
            if argv[:2] == ('terminal', 'send'):
                text = argv[argv.index('--text') + 1]
                if text == '\x1b' and '--enter' not in argv:
                    notice_visible[0] = False
                    return {'send': {'accepted': True, 'handle': binding['handle']}}
                self.assertFalse(notice_visible[0])
                self.assertIn('--wait-submit', argv)
                return {'send': {
                    'accepted': True, 'handle': binding['handle'],
                    'prompt': {'stages': ['input_accepted', 'turn_started'], 'observation': 'turn_started'},
                }}
            raise AssertionError(f'Unexpected _local_call: {argv!r}')

        with patch.object(launch, 'coordinator_status_path'), \
                patch.object(roles, 'read_status_file', return_value=receipt), \
                patch.object(launch, 'analyst_workspace', return_value=({}, placement)), \
                patch.object(launch, '_local_call', side_effect=fake_local_call), \
                patch('time.sleep'):
            res_ok = start_ready.submit_watch_start(962, self.lead_run, binding, digest, env=env)
        self.assertEqual(res_ok, {'ok': True, 'issue': 962, 'state': 'started'})
        self.assertEqual(json.loads(path.read_text())['state'], 'launched')

        # Case B: prompt accepted without turn_started -> fails closed, retains unknown.
        path.write_text(json.dumps(saved), encoding='utf-8')

        def fake_no_turn(_native, *argv, timeout=None):
            if argv[:2] == ('terminal', 'show'):
                return {'terminal': shown}
            if argv[:2] == ('worktree', 'ps'):
                return {'worktrees': []}
            if argv[:2] == ('terminal', 'read'):
                return {'terminal': {'handle': binding['handle'], 'source': 'screen', 'status': 'running',
                                     'truncated': False, 'limited': False, 'tail': ['> ']}}
            if argv[:2] == ('terminal', 'send'):
                return {'send': {
                    'accepted': True, 'handle': binding['handle'],
                    'prompt': {'stages': ['input_accepted'], 'observation': 'timeout'},
                }}
            raise AssertionError(f'Unexpected _local_call: {argv!r}')

        with patch.object(launch, 'coordinator_status_path'), \
                patch.object(roles, 'read_status_file', return_value=receipt), \
                patch.object(launch, 'analyst_workspace', return_value=({}, placement)), \
                patch.object(launch, '_local_call', side_effect=fake_no_turn):
            res_fail = start_ready.submit_watch_start(962, self.lead_run, binding, digest, env=env)
        self.assertFalse(res_fail['ok'])
        self.assertEqual(res_fail['code'], 'prompt_not_taken')
        rec_fail = json.loads(path.read_text())
        self.assertEqual(rec_fail['state'], 'unknown')
        self.assertTrue(rec_fail['prompt_attempted'])

    def test_a_route_refusal_without_a_detail_still_says_why(self):
        import om_coordinator_launch as launch

        for code, words in (('coordinator_quota_unreadable', launch.REFUSAL_HINTS['coordinator_quota_unreadable']),
                            ('a_code_without_a_hint', 'a_code_without_a_hint')):
            with self.subTest(code=code), \
                    patch.object(launch, 'select_coordinator_launch_route', side_effect=launch.Refused(code)):
                rc, result = start_ready.prepare_watch_start(self.lead_run, env=self._build_env()[0])
            self.assertEqual((rc, result['code']), (3, code), result)
            self.assertIn(words, json.dumps(result))

    def test_watch_refusals_leave_no_reservation(self):
        cases = (
            ({'euid': 0}, self.lead_run, 'root_forbidden'),
            ({'euid': self.uid + 1}, self.lead_run, 'owner_required'),
            ({}, '', 'lead_run_unknown'),
            ({'pod_config_rc': 1}, self.lead_run, 'pod_config_unreadable'),
            ({'pod_config': _pod_config(paused=['codex', 'antigravity', 'claude'])},
             self.lead_run, 'coordinator_no_eligible_route'),
            ({'pod_config': _pod_config(role_holds=[{'role': 'implement', 'owner': 'j3w1'}])},
             self.lead_run, 'pod_implement_held'),
            ({'worker_list_override': lambda _: (0, _worker_list_envelope([], truncated=True), '')},
             self.lead_run, 'pod_capacity_unreadable'),
            ({'memory_reading': (11 * 1024**3, None)}, self.lead_run, 'host_memory_low'),
        )
        for kwargs, lead_run, failure in cases:
            with self.subTest(failure=failure), patch.object(start_ready, '_add_watch_worktree') as add:
                env, calls, launcher = self._build_env(**kwargs)
                code, result = start_ready.prepare_watch_start(lead_run, env=env)
                self.assertEqual((code, result['code']), (3, failure))
                self.assertFalse((self.state_dir / 'os' / 'issue-896.json').exists() or (self.state_dir / 'issue-896.json').exists())
                self.assertFalse(any(cmd[:3] == ['omctl', 'tasks', 'add'] for cmd in calls))
                add.assert_not_called()
                launcher.assert_not_called()
        for issues, failure in (
            ([], 'issue_not_open'),
            ([_gh_issue(896, 'Unready', [])], 'issue_not_ready'),
            ([_gh_issue(896, 'Held', ['ready', 'on-hold:j3w1'])], 'issue_held'),
        ):
            with self.subTest(failure=failure), patch.object(start_ready, '_add_watch_worktree') as add:
                env, calls, launcher = self._build_env(gh_issues=issues)
                code, result = start_ready.run_start_issue(896, env=env)
                self.assertEqual((code, result['code']), (3, failure))
                self.assertEqual(start_ready.prepare_watch_start(self.lead_run, env=env),
                                 (0, {'ok': True, 'state': 'none'}))
                self.assertFalse((self.state_dir / 'os' / 'issue-896.json').exists() or (self.state_dir / 'issue-896.json').exists())
                self.assertFalse(any(cmd[:3] == ['omctl', 'tasks', 'add'] for cmd in calls))
                add.assert_not_called()
                launcher.assert_not_called()

    def test_watch_owner_unit_resolves_pod_and_orca_without_exposing_mutating_commands(self):
        import om_hermes_broker as hb

        env = start_ready.StartReadyEnv(watch_reservation=True)
        with patch.object(start_ready.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
            env.exec(['pod', 'status', '--all', '--json'])
            self.assertEqual(run.call_args.args[0], hb.pod_command('status', '--all', '--json'))
            env.exec(['orca', 'orchestration', 'worker-list'], all_runs=True)
            self.assertEqual(run.call_args.args[0], ['orca-ide', 'orchestration', 'worker-list'])
            self.assertEqual(run.call_args.kwargs['cwd'], '/')
            run.reset_mock()
            for command in (['omctl', 'tasks', 'add'], ['orca', 'terminal', 'create'], ['pod', 'open']):
                with self.subTest(command=command):
                    self.assertEqual(env.exec(command)[0], 126)
            run.assert_not_called()

    def test_watch_prepare_refuses_locked_state_and_skips_existing_worktree(self):
        self.state_dir.mkdir(mode=0o700)
        lock_path = self.state_dir / 'start-ready.lock'
        with lock_path.open('w') as lock_file:
            lock_path.chmod(0o600)
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            env, calls, launcher = self._build_env()
            self.assertEqual(start_ready.prepare_watch_start(self.lead_run, env=env)[1]['code'],
                             'start_ready_busy')
            self.assertEqual(calls, [])
            launcher.assert_not_called()
        worktree = self.worktrees_root / 'os' / 'issue-896'
        worktree.mkdir(parents=True)
        env, _, launcher = self._build_env()
        with patch.object(start_ready, '_add_watch_worktree') as add:
            self.assertEqual(start_ready.prepare_watch_start(self.lead_run, env=env),
                             (0, {'ok': True, 'state': 'none'}))
            add.assert_not_called()
        self.assertEqual(start_ready.run_start_issue(896, env=env)[1]['code'], 'worktree_exists')
        self.assertFalse((self.state_dir / 'os' / 'issue-896.json').exists() or (self.state_dir / 'issue-896.json').exists())
        launcher.assert_not_called()

    def test_refuses_overlapping_invocation_when_lock_held(self):
        self.state_dir.mkdir(mode=0o700, parents=True)
        lock_path = self.state_dir / 'start-ready.lock'
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            env, calls, launcher = self._build_env()
            code, res = start_ready.run_start_issue(896, env=env)
            self.assertEqual(code, 3)
            self.assertEqual(res['code'], 'start_ready_busy')
            launcher.assert_not_called()
            self.assertEqual(calls, [])
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    def test_refuses_non_lead_and_root_without_calling_launcher(self):
        env_root, _, launcher_root = self._build_env(euid=0)
        code, res = start_ready.run_start_issue(896, env=env_root)
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'root_forbidden')
        launcher_root.assert_not_called()

        def deny_lead(_proj):
            raise start_ready.StartReadyRefused('lead_authority_required', 'Not the os lead.')

        env_nl, _, launcher_nl = self._build_env(verify_lead=deny_lead)
        code, res = start_ready.run_start_issue(896, env=env_nl)
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'lead_authority_required')
        launcher_nl.assert_not_called()

    def test_refuses_not_open_not_ready_held_and_open_pod_objective(self):
        # Not open
        env, _, launcher = self._build_env(gh_issues=[])
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'issue_not_open')
        launcher.assert_not_called()

        # Missing ready label
        env, _, launcher = self._build_env(gh_issues=[_gh_issue(896, 'Not ready', ['bug'])])
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'issue_not_ready')
        launcher.assert_not_called()

        # Held with on-hold:j3w1
        env, _, launcher = self._build_env(gh_issues=[_gh_issue(896, 'Held', ['ready', 'on-hold:j3w1'])])
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'issue_held')
        launcher.assert_not_called()

        # Already has an open Pod objective
        _write_pod_log(self.objectives_dir, 'issue-896', _issue_log_entry('issue-896', 896))
        env, _, launcher = self._build_env(pod_objectives=[_pod_row('issue-896')])
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'issue_has_open_objective')
        launcher.assert_not_called()

    def test_custom_registered_worktrees_and_live_run_block_duplicate_starts(self):
        handle = 'term_12345678-1234-1234-1234-123456789abc'
        root = self.worktrees_root / 'os'
        for display, link, agents, runs, reason in (
            ('Retire old endpoints #896', None, [], [], 'registered task worktree'),
            ('Retire old endpoints', 896, [], [], 'registered task worktree'),
            ('Retire old endpoints', None, [{'address': handle, 'hasLivePty': True}],
             [{'id': 'run_123', 'legacy': False, 'coordinator_handle': handle, 'objective': 'Deliver #896'}],
             'live coordinator'),
            ('Retire old endpoints', None, [{'address': handle, 'hasLivePty': True}],
             [{'id': 'run_123', 'legacy': False, 'coordinator_handle': handle, 'objective': 'issue-896-restart: endpoint cleanup'}],
             'live coordinator'),
        ):
            with self.subTest(reason=reason, display=display):
                env, calls, launcher = self._build_env(worktrees=[{
                    'path': str(root / 'legacy-endpoints'), 'hostId': 'local',
                    'displayName': display, 'linkedIssue': link, 'agents': agents,
                }], runs=runs)
                expected = f'{reason} (legacy-endpoints)'
                code, result = start_ready.run_start_issue(896, env=env)
                self.assertEqual((code, result['code']), (3, 'issue_already_seated'))
                self.assertIn(expected, result['message'])
                code, preview = start_ready.run_dry_run(env=env)
                self.assertEqual(code, 0)
                self.assertEqual(preview['eligible'], [])
                self.assertEqual(preview['excluded'][0]['reason'], expected)
                self.assertEqual(start_ready.prepare_watch_start(self.lead_run, env=env),
                                 (0, {'ok': True, 'state': 'none'}))
                self.assertFalse(any(call[:3] == ['omctl', 'tasks', 'add'] for call in calls))
                launcher.assert_not_called()
                self.assertFalse((self.state_dir / 'os' / 'issue-896.json').exists() or (self.state_dir / 'issue-896.json').exists())

    def test_preview_excludes_registered_canonical_worktree(self):
        path = self.worktrees_root / 'os' / 'issue-896'
        env, _, _ = self._build_env(worktrees=[{
            'path': str(path), 'hostId': 'local', 'displayName': 'Old endpoints', 'agents': [],
        }])
        code, preview = start_ready.run_dry_run(env=env)
        self.assertEqual(code, 0)
        self.assertEqual(preview['eligible'], [])
        self.assertEqual(preview['excluded'][0]['reason'], 'registered task worktree (issue-896)')

    def test_foreign_link_does_not_block_local_issue_with_same_number(self):
        path = self.worktrees_root / 'os' / 'foreign-endpoints'
        tree = {'path': str(path), 'hostId': 'local', 'displayName': '#896 Foreign endpoints',
                'linkedIssue': 896, 'agents': []}
        for repo, expected in (('j3w1/other-repo', [896]), (REPO, [])):
            with self.subTest(repo=repo):
                tree['linkedItems'] = [
                    {'provider': 'github', 'type': 'pr', 'number': 896},
                    {'url': f'https://github.com/{repo}/issues/896'},
                ]
                env, _, _ = self._build_env(worktrees=[tree])
                code, preview = start_ready.run_dry_run(env=env)
                self.assertEqual(code, 0)
                self.assertEqual([row['number'] for row in preview['eligible']], expected)

    def test_guard_refuses_incomplete_live_agent_or_run_binding(self):
        path = self.worktrees_root / 'os' / 'legacy-endpoints'
        handle = 'term_active'
        run = {'id': 'run_123', 'legacy': False, 'coordinator_handle': handle}
        live = {'address': handle, 'hasLivePty': True}
        valid_run = {**run, 'objective': 'Deliver #896'}
        for agent, runs in (({'address': handle}, [run]), ({'hasLivePty': True}, [run]),
                            (live, [run]), (live, [{**valid_run, 'id': 'invalid'}]),
                            (live, [valid_run, valid_run])):
            with self.subTest(agent=agent, runs=runs):
                env, _, launcher = self._build_env(worktrees=[{
                    'path': str(path), 'hostId': 'local', 'displayName': 'Old endpoints', 'agents': [agent],
                }], runs=runs)
                code, result = start_ready.run_start_issue(896, env=env)
                self.assertEqual((code, result['code']), (3, 'orca_unavailable'))
                launcher.assert_not_called()

    def asleep(self, issue, **fields):
        """An agent of a sleeping tab as `orca worktree ps` of Orca 1.4.322 lists it, without its private text (#1304)."""
        return {'paneKey': f'tab-{issue}:leaf-{issue}', 'orcaSessionId': f'session-{issue}', 'parentPaneKey': None,
                'state': 'done', 'agentType': 'claude', 'prompt': '', 'taskTitle': None, 'displayName': None,
                'conversationName': f'Coordinator │ opus/high │ #{issue}', 'lastAssistantMessage': '', 'toolName': 'Bash',
                'toolInput': '', 'interrupted': False, 'mainAgent': {'state': 'done'}, 'stateStartedAt': 1, 'updatedAt': 1,
                'activity': {'listed': True, 'status': 'done', 'unread': True, 'clearable': True, 'sortAt': 1}, **fields}

    def runs_db(self, *runs):
        path = self.root / 'orca-1304.db'
        path.unlink(missing_ok=True)
        with contextlib.closing(sqlite3.connect(path)) as conn, conn:
            conn.execute('CREATE TABLE runs (id TEXT, coordinator_handle TEXT, coordinator_pane_key TEXT, objective TEXT, legacy INTEGER)')
            conn.executemany('INSERT INTO runs VALUES (?, ?, ?, ?, ?)', runs)
        return path

    def test_a_sleeping_tab_of_another_issue_does_not_block_a_start(self):
        """Dec 25: after an Orca start one sleeping coordinator refused every new one with 'lacks its terminal binding'."""
        root, awake = self.worktrees_root / 'os', 'term_awake'
        db = self.runs_db(('run_1', None, 'tab-1297:leaf-1297', 'Deliver #1297', 0),
                          ('run_2', awake, 'tab-1217:leaf-1217', 'Deliver #1217', 0),
                          ('run_3', None, 'tab-1297:leaf-1297', 'Deliver #896', 1))        # a legacy Run never counts
        trees = [{'path': str(root / 'issue-1297'), 'hostId': 'local', 'displayName': 'Orca restarts #1297',
                  'agents': [self.asleep(1297)]},
                 {'path': str(root / 'issue-1217'), 'hostId': 'local', 'displayName': 'Message queue #1217',
                  'agents': [{**self.asleep(1217), 'address': awake, 'hasLivePty': True}]}]
        for worktrees in (trees[:1], trees):
            with self.subTest(len(worktrees)):
                env, _, _ = self._build_env(worktrees=worktrees, orca_db=db, runs=[
                    {'id': 'run_2', 'legacy': 0, 'coordinator_handle': awake, 'objective': 'Deliver #1217'}])
                code, preview = start_ready.run_dry_run(env=env)
                self.assertEqual((code, [row['number'] for row in preview['eligible']]), (0, [896]), preview)
                self.assertEqual(start_ready._seated_issue_reasons(env, {896}), {})
        code, result = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 0, result)

    def test_a_sleeping_coordinator_still_holds_its_own_issue(self):
        """Nobody starts a second one beside it: found by the folder's name, its issue, or the pane its Run names."""
        root, live = self.worktrees_root / 'os', {}
        db = self.runs_db(('run_1', None, 'tab-896:leaf-896', 'Deliver #896', 0))
        for name, display in (('issue-896', 'Old endpoints'), ('legacy-endpoints', 'Endpoints #896'), ('legacy-endpoints', 'Old')):
            tree = {'path': str(root / name), 'hostId': 'local', 'displayName': display, 'agents': [self.asleep(896)]}
            with self.subTest(name=name, display=display):
                env, _, launcher = self._build_env(worktrees=[tree], orca_db=db)
                code, result = start_ready.run_start_issue(896, env=env)
                self.assertEqual((code, result['code']), (3, 'issue_already_seated'), result)
                launcher.assert_not_called()
                self.assertEqual(start_ready._seated_issue_reasons(env, {896}, live_terminals=live),
                                 {896: f'sleeping coordinator ({name})'})
                self.assertEqual(start_ready._seated_issue_reasons(env, {896}, live_terminals=live, own_worktree=root / name), {})
        unread, _, _ = self._build_env(worktrees=[dict(tree)])      # Without Orca's Run records nobody knows whose it is.
        code, result = start_ready.run_start_issue(896, env=unread)
        self.assertEqual((code, result['code']), (3, 'orca_unavailable'), result)

    def test_only_a_row_without_both_fields_and_with_its_pane_is_asleep(self):
        path, row = self.worktrees_root / 'os' / 'legacy-endpoints', self.asleep(1297)
        db = self.runs_db()
        for name, agent in (('no PTY field', {**row, 'address': 'term_a'}), ('no address', {**row, 'hasLivePty': True}),
                            ('empty PTY field', {**row, 'hasLivePty': None}), ('no pane', {**row, 'paneKey': None}), ('blank pane', {**row, 'paneKey': ' '}), ('empty', {})):
            with self.subTest(name):
                env, _, launcher = self._build_env(orca_db=db, worktrees=[{
                    'path': str(path), 'hostId': 'local', 'displayName': 'Old endpoints', 'agents': [agent]}])
                code, result = start_ready.run_start_issue(896, env=env)
                self.assertEqual((code, result['code']), (3, 'orca_unavailable'))
                launcher.assert_not_called()

    def test_a_helper_with_a_raw_tab_name_is_no_coordinator(self):
        """Orca 1.4.322 shows `[objective:aN] …` until Pod names the tab; the rows name neither worker nor task."""
        import om_coordinator_launch as launch
        import om_resume_stopped as stopped

        folder = str(self.worktrees_root / 'os' / 'issue-896')
        for title, worker in (('[issue-1362:a7] review-deep · gemini-4-neon/high · Short review', True),
                              ('[part-of-1304-seats-come-back-by-06ac6e:a2] review-deep', True), ('[issue-1032:a6]', True),
                              ('Reviewer │ neon/high │ Short review', True), ('Coordinator │ opus/med │ #1362', False),
                              ('[issue-1362] notes', False), ('[issue-1362:a7', False), ('Coordinator [issue-1:a2]', False)):
            tab = {'handle': 'term_1', 'title': title, 'worktreePath': folder, 'agentIdentity': 'antigravity'}
            agent = {'kind': 'terminal', 'hostId': 'local', 'state': 'done', 'title': title, 'worktreeId': f'id::{folder}',
                     'repo': 'os', 'orcaSessionId': 's', 'paneKey': 'tab:leaf'}
            agents = lambda args, timeout=30, agent=agent: (0, json.dumps({'ok': True, 'result': {  # noqa: E731
                'orca agent list': {'agents': [agent]}, 'orca agent show': {'places': []},
                'orca terminal list': {'terminals': []}}[' '.join(args[:3])]}), '')
            with self.subTest(title):
                self.assertEqual(start_ready._worktree_has_live_coordinator_pane(folder, {'term_1': tab}), not worker)
                self.assertEqual(len(launch._find_sleeping_terminal_agents([agent], [], worktree=folder)), int(not worker))
                rows = stopped.prune_dead_sidebar_rows(worktrees={folder}, env=stopped.ResumeStoppedEnv(run_cmd=agents))
                self.assertEqual((rows['available'], rows['count']), (True, int(not worker)), rows)

    def test_guard_refuses_malformed_worktree_bindings(self):
        path = self.worktrees_root / 'os' / 'legacy-endpoints'
        url = f'https://github.com/{REPO}/issues/896'
        for invalid in ({'hostId': None}, {'hostId': 'unknown'}, {'isMainWorktree': 'false'},
                        {'isMainWorktree': None}, {'isMainWorktree': True},
                        {'path': str(path.parent / '..' / 'os' / path.name)}, {'linkedIssue': '896'},
                        {'linkedItems': None}, {'linkedItems': {}}, {'linkedItems': [None]}, {'linkedItems': [{}]},
                        {'linkedItems': [{'url': f'{url}?bad=1'}]},
                        {'linkedItems': [{'provider': 'github', 'type': 'issue', 'url': 'https://invalid'}]},
                        {'linkedItems': [{'provider': 'github', 'type': 'issue', 'number': 897, 'url': url}]},
                        {'linkedItems': [{'provider': 'github', 'type': 'pr', 'url': url}]},
                        {'linkedItems': [{'provider': 'github', 'type': 'issue', 'number': '896', 'url': url}]}):
            with self.subTest(invalid=invalid):
                env, _, launcher = self._build_env(worktrees=[{
                    'path': str(path), 'hostId': 'local', 'displayName': 'Old endpoints', 'agents': [],
                    **invalid,
                }])
                code, result = start_ready.run_start_issue(896, env=env)
                self.assertEqual((code, result['code']), (3, 'orca_unavailable'))
                launcher.assert_not_called()

    def test_a_thirteenth_coordinator_starts_and_only_low_memory_holds_it(self):
        # 11 working + 3 parked/waiting = 14 open seats, 11 working -> start allowed.
        live_terms = []
        pod_objs = []
        pod_waits = []
        for i in range(11):
            n = 701 + i
            oid = f'issue-{n}'
            _write_pod_log(self.objectives_dir, oid, _issue_log_entry(oid, n))
            pod_objs.append(_pod_row(oid, worktree=str(self.worktrees_root / 'os' / oid)))
            self._write_record(n, state='launched', handle=f'term_{n}', inc='inc_1')
            live_terms.append({
                'handle': f'term_{n}', 'incarnationId': 'inc_1', 'executionHostId': 'local',
                'connected': True, 'orphaned': False,
            })
        parked_specs = (
            (720, 'parked', 'j3w1-hold'),
            (721, 'owner', 'oq-123'),
            (722, 'release', '5.0.295'),
        )
        for n, wait_type, wait_val in parked_specs:
            oid = f'issue-{n}'
            _write_pod_log(self.objectives_dir, oid, _issue_log_entry(oid, n))
            pod_objs.append(_pod_row(oid, worktree=str(self.worktrees_root / 'os' / oid)))
            pod_waits.append({'objective': oid, 'type': wait_type, 'value': wait_val, 'at': 1796547900})
            self._write_record(n, state='launched', handle=f'term_{n}', inc='inc_1')
            live_terms.append({
                'handle': f'term_{n}', 'incarnationId': 'inc_1', 'executionHostId': 'local',
                'connected': True, 'orphaned': False,
            })

        env_ok, _, launcher_ok = self._build_env(
            pod_objectives=pod_objs,
            pod_waits=pod_waits,
            live_terminals=live_terms,
        )
        code_ok, res_ok = start_ready.run_start_issue(896, env=env_ok)
        self.assertEqual(code_ok, 0)
        self.assertEqual(res_ok['working_coordinators'], 12)
        self.assertEqual(res_ok['waiting_or_parked_coordinators'], 3)
        launcher_ok.assert_called_once()

        # #1350: 12 working coordinators (plus the 3 parked/waiting) do not hold the 13th.
        n12 = 712
        oid12 = f'issue-{n12}'
        _write_pod_log(self.objectives_dir, oid12, _issue_log_entry(oid12, n12))
        pod_objs.append(_pod_row(oid12, worktree=str(self.worktrees_root / 'os' / oid12)))
        self._write_record(n12, state='launched', handle=f'term_{n12}', inc='inc_1')
        live_terms.append({
            'handle': f'term_{n12}', 'incarnationId': 'inc_1', 'executionHostId': 'local',
            'connected': True, 'orphaned': False,
        })
        env_full, _, launcher_full = self._build_env(
            gh_issues=[_gh_issue(897, 'Another ready issue', ['ready'])],
            pod_objectives=pod_objs,
            pod_waits=pod_waits,
            live_terminals=live_terms,
        )
        code_full, res_full = start_ready.run_start_issue(897, env=env_full)
        self.assertEqual(code_full, 0)
        self.assertEqual(res_full['working_coordinators'], 13)
        self.assertEqual(res_full['waiting_or_parked_coordinators'], 3)
        launcher_full.assert_called_once()

        # Too little memory still holds it.
        env_low, _, launcher_low = self._build_env(
            gh_issues=[_gh_issue(899, 'Ready issue without memory', ['ready'])], pod_objectives=pod_objs,
            pod_waits=pod_waits, live_terminals=live_terms,
            memory_reading=(8 * start_ready.admission.GIB, 8 * start_ready.admission.GIB),
        )
        code_low, res_low = start_ready.run_start_issue(899, env=env_low)
        self.assertEqual((code_low, res_low['code']), (3, 'host_memory_low'))
        launcher_low.assert_not_called()

        # An objective whose own wait is listed twice (waits=None) fails closed as working; the others keep theirs.
        dup_waits = list(pod_waits) + [dict(pod_waits[0])]
        env_ambig, _, launcher_ambig = self._build_env(
            gh_issues=[_gh_issue(898, 'Ambiguous waits issue', ['ready'])],
            pod_objectives=pod_objs[:-1],
            pod_waits=dup_waits,
            live_terminals=live_terms[:-1],
        )
        code_a, res_a = start_ready.run_start_issue(898, env=env_ambig)
        self.assertEqual(code_a, 0)
        self.assertEqual(res_a['working_coordinators'], 13)
        self.assertEqual(res_a['waiting_or_parked_coordinators'], 2)
        launcher_ambig.assert_called_once()

    def test_reservations_and_unknown_starts_count_as_working(self):
        working = 4
        # 2 live launched + 1 reserved + 1 live unknown (open issue + live pane).
        live_terms = []
        for i in range(working - 2):
            n = 801 + i
            self._write_record(n, state='launched', handle=f'term_{n}', inc='inc_1')
            live_terms.append({'handle': f'term_{n}', 'incarnationId': 'inc_1', 'executionHostId': 'local',
                               'connected': True, 'orphaned': False})
        self._write_record(801 + working - 2, state='reserved', handle=None, inc=None)
        unknown = 801 + working - 1
        self._write_record(unknown, state='unknown', handle=f'term_{unknown}', inc='inc_1')
        unknown_term = {
            'handle': f'term_{unknown}', 'incarnationId': 'inc_1', 'executionHostId': 'local',
            'connected': True, 'orphaned': False,
        }
        issues = [_gh_issue(896, 'Start ready issues', ['ready']), _gh_issue(897, 'Next', ['ready']), _gh_issue(unknown, 'Live unknown', ['ready'])]
        env, _, launcher = self._build_env(gh_issues=issues, live_terminals=[*live_terms, unknown_term])
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 0)
        self.assertEqual(res['active_command_coordinators'], working + 1)
        launcher.assert_called_once()

        # Once one launched terminal is no longer live (and has no open Pod objective), it no longer counts.
        env_ok, _, launcher_ok = self._build_env(gh_issues=issues, live_terminals=[*live_terms[:-1], unknown_term])
        code_ok, res_ok = start_ready.run_start_issue(897, env=env_ok)
        self.assertEqual(code_ok, 0)
        self.assertEqual(res_ok['active_command_coordinators'], working)
        launcher_ok.assert_called_once()

    def test_cap_counts_only_live_coordinator_panes_and_reports_resumable_separately(self):
        # Issue #934 + Director (Dec 10 10:12): only objectives with a live coordinator pane count
        # as working; open objectives without one are reported separately as resumable whether or
        # not their worktree still exists on disk.
        pod_objs = []
        live_terms = []
        expected_resumable = []

        # 3 real working coordinators (live local coordinator panes, no start-ready state records).
        for n in (501, 502, 503):
            oid = f'issue-{n}'
            wt = self.worktrees_root / 'os' / oid
            wt.mkdir(parents=True, exist_ok=True)
            _write_pod_log(self.objectives_dir, oid, _issue_log_entry(oid, n))
            pod_objs.append(_pod_row(oid, worktree=str(wt)))
            live_terms.append({
                'handle': f'term_{n}',
                'incarnationId': 'inc_1',
                'executionHostId': 'local',
                'connected': True,
                'orphaned': False,
                'worktreePath': str(wt),
                'agentIdentity': 'antigravity',
                'title': f'Coordinator │ neon/med │ #{n}',
            })

        # 10 open objectives whose worktree path does NOT exist on disk and have no pane -> resumable.
        for n in range(510, 520):
            oid = f'issue-{n}'
            wt = self.worktrees_root / 'os' / oid
            _write_pod_log(self.objectives_dir, oid, _issue_log_entry(oid, n))
            pod_objs.append(_pod_row(oid, worktree=str(wt)))
            expected_resumable.append(oid)

        # 5 open objectives whose worktree DOES exist on disk, but have no live pane -> resumable.
        for n in range(520, 525):
            oid = f'issue-{n}'
            wt = self.worktrees_root / 'os' / oid
            wt.mkdir(parents=True, exist_ok=True)
            _write_pod_log(self.objectives_dir, oid, _issue_log_entry(oid, n))
            pod_objs.append(_pod_row(oid, worktree=str(wt)))
            expected_resumable.append(oid)

        # 1 waiting/parked objective without a live pane -> waiting_or_parked (neither working nor resumable).
        oid_wait = 'issue-530'
        _write_pod_log(self.objectives_dir, oid_wait, _issue_log_entry(oid_wait, 530))
        pod_objs.append(_pod_row(oid_wait, worktree=str(self.worktrees_root / 'os' / oid_wait)))
        pod_waits = [{'objective': oid_wait, 'type': 'owner', 'value': 'oq-530', 'at': 1796547900}]

        env, _, launcher = self._build_env(
            pod_objectives=pod_objs,
            pod_waits=pod_waits,
            live_terminals=live_terms,
        )
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 0)
        self.assertEqual(res['working_coordinators'], 4)  # 3 existing + newly started #896
        self.assertEqual(res['waiting_or_parked_coordinators'], 1)
        self.assertEqual(res['resumable_coordinators'], len(expected_resumable))
        self.assertEqual(res['resumable_objectives'], sorted(expected_resumable))
        self.assertIn(f'resumable: {len(expected_resumable)}', start_ready.render_text(res))
        launcher.assert_called_once()

    def test_non_coordinator_panes_do_not_count_as_working(self):
        # Plain shells, worker panes, disconnected, orphaned, and remote panes must NOT count as working.
        cases = (
            (601, {'handle': 'term_601', 'executionHostId': 'local', 'connected': True, 'orphaned': False, 'agentIdentity': None}),
            (602, {'handle': 'term_602', 'executionHostId': 'local', 'connected': True, 'orphaned': False, 'agentIdentity': '   '}),
            (603, {'handle': 'term_603', 'executionHostId': 'local', 'connected': True, 'orphaned': False, 'agentIdentity': 'antigravity', 'title': 'Implementer │ neon/med'}),
            (604, {'handle': 'term_604', 'executionHostId': 'local', 'connected': True, 'orphaned': False, 'agentIdentity': 'codex', 'workerId': 'wrk_1'}),
            (605, {'handle': 'term_605', 'executionHostId': 'local', 'connected': True, 'orphaned': False, 'agentIdentity': 'codex', 'taskId': 'task_1'}),
            (606, {'handle': 'term_606', 'executionHostId': 'local', 'connected': False, 'orphaned': False, 'agentIdentity': 'claude'}),
            (607, {'handle': 'term_607', 'executionHostId': 'local', 'connected': True, 'orphaned': True, 'agentIdentity': 'claude'}),
            (608, {'handle': 'term_608', 'executionHostId': 'edge', 'connected': True, 'orphaned': False, 'agentIdentity': 'claude'}),
        )
        pod_objs = []
        live_terms = []
        expected_resumable = []
        for n, term in cases:
            oid = f'issue-{n}'
            wt = str(self.worktrees_root / 'os' / oid)
            _write_pod_log(self.objectives_dir, oid, _issue_log_entry(oid, n))
            pod_objs.append(_pod_row(oid, worktree=wt))
            live_terms.append({**term, 'worktreePath': wt})
            expected_resumable.append(oid)

        env, _, launcher = self._build_env(pod_objectives=pod_objs, live_terminals=live_terms)
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 0)
        self.assertEqual(res['working_coordinators'], 1)  # only newly started #896
        self.assertEqual(res['resumable_coordinators'], len(cases))
        self.assertEqual(res['resumable_objectives'], sorted(expected_resumable))
        launcher.assert_called_once()

    def test_live_standalone_coordinators_count_as_working_and_the_others_as_resumable(self):
        # 12 standalone open objectives with live coordinator panes (including trailing-slash path
        # normalization) count as working, while 2 paned-down objectives are reported as resumable.
        pod_objs = []
        live_terms = []
        for i in range(12):
            n = 650 + i
            oid = f'issue-{n}'
            wt = str(self.worktrees_root / 'os' / oid)
            _write_pod_log(self.objectives_dir, oid, _issue_log_entry(oid, n))
            pod_objs.append(_pod_row(oid, worktree=wt))
            live_terms.append({
                'handle': f'term_{n}',
                'executionHostId': 'local',
                'connected': True,
                'orphaned': False,
                'worktreePath': wt + ('/' if i == 0 else ''),
                'agentIdentity': 'codex',
                'title': f'Coordinator │ sol/med │ #{n}',
            })
        for n in (670, 671):
            oid = f'issue-{n}'
            wt = str(self.worktrees_root / 'os' / oid)
            _write_pod_log(self.objectives_dir, oid, _issue_log_entry(oid, n))
            pod_objs.append(_pod_row(oid, worktree=wt))

        env, _, launcher = self._build_env(pod_objectives=pod_objs, live_terminals=live_terms)
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 0)
        self.assertEqual(res['working_coordinators'], 13)
        self.assertEqual(res['resumable_coordinators'], 2)
        self.assertEqual(res['resumable_objectives'], ['issue-670', 'issue-671'])
        launcher.assert_called_once()

    def test_release_wait_excluded_and_cleared_wait_counts_again(self):
        # 11 building panes + 1 waiting on release:5.0.307 -> 11 working; clearing the wait -> 12.
        pod_objs = []
        live_terms = []
        for i in range(12):
            n = 770 + i
            oid = f'issue-{n}'
            wt = str(self.worktrees_root / 'os' / oid)
            _write_pod_log(self.objectives_dir, oid, _issue_log_entry(oid, n))
            pod_objs.append(_pod_row(oid, worktree=wt, branch=f'orca/{oid}', run=f'run_{n}'))
            live_terms.append({
                'handle': f'term_{n}', 'incarnationId': 'inc_1', 'executionHostId': 'local',
                'connected': True, 'orphaned': False, 'worktreePath': wt, 'agentIdentity': 'antigravity',
            })

        env_wait, _, launcher_wait = self._build_env(
            gh_issues=[_gh_issue(896, 'Start ready', ['ready'])],
            pod_objectives=pod_objs,
            pod_waits=[{'objective': 'issue-781', 'type': 'release', 'value': '5.0.307', 'at': 1796875241}],
            live_terminals=live_terms,
        )
        code, res = start_ready.run_start_issue(896, env=env_wait)
        self.assertEqual(code, 0)
        self.assertEqual(res['working_coordinators'], 12)
        self.assertEqual(res['waiting_or_parked_coordinators'], 1)
        launcher_wait.assert_called_once()

        (self.state_dir / 'os' / 'issue-896.json').unlink()

        # Once the release wait is cleared, all 12 panes count as working.
        env_cleared, _, launcher_cleared = self._build_env(
            gh_issues=[_gh_issue(897, 'Next ready', ['ready'])],
            pod_objectives=pod_objs,
            pod_waits=[],
            live_terminals=live_terms,
        )
        code_c, res_c = start_ready.run_start_issue(897, env=env_cleared)
        self.assertEqual(code_c, 0)
        self.assertEqual(res_c['working_coordinators'], 13)
        self.assertEqual(res_c['waiting_or_parked_coordinators'], 0)
        launcher_cleared.assert_called_once()

    def test_reserved_role_branch_not_excluded_by_merge_ready(self):
        # A standing role branch (orca/ce-lead) must not be treated as a handed-over coordinator candidate.
        pod_objs = []
        live_terms = []
        for i in range(11):
            n = 785 + i
            oid = f'issue-{n}'
            wt = str(self.worktrees_root / 'os' / oid)
            _write_pod_log(self.objectives_dir, oid, _issue_log_entry(oid, n))
            pod_objs.append(_pod_row(oid, worktree=wt, branch=f'orca/{oid}', run=f'run_{n}'))
            live_terms.append({
                'handle': f'term_{n}', 'incarnationId': 'inc_1', 'executionHostId': 'local',
                'connected': True, 'orphaned': False, 'worktreePath': wt, 'agentIdentity': 'antigravity',
            })
        wt_lead = str(self.worktrees_root / 'os' / 'lead')
        _write_pod_log(self.objectives_dir, 'lead-work', _text_log_entry('lead-work'))
        pod_objs.append(_pod_row('lead-work', worktree=wt_lead, branch='orca/ce-lead', run='run_lead_obj'))
        live_terms.append({
            'handle': 'term_lead', 'incarnationId': 'inc_1', 'executionHostId': 'local',
            'connected': True, 'orphaned': False, 'worktreePath': wt_lead, 'agentIdentity': 'claude',
        })
        head_lead = '9' * 40
        db_path = _write_orca_db(
            self.root / 'orca-lead.db',
            runs=[('run_lead_obj', 'term_lead')],
            messages=[
                (
                    'msg_lead', 'merge_ready', 'term_lead', 'run:run_dir', 'merge_ready',
                    f'- Head: {head_lead}\n', '2026-12-10 04:00:00', 1,
                ),
            ],
        )
        env, _, launcher = self._build_env(
            gh_issues=[_gh_issue(897, 'Next ready', ['ready'])],
            pod_objectives=pod_objs,
            live_terminals=live_terms,
            orca_db=db_path,
            git_head_info=lambda _wt: (head_lead, 1796875100.0),
        )
        code, res = start_ready.run_start_issue(897, env=env)
        self.assertEqual(code, 0)
        self.assertEqual(res['working_coordinators'], 13)
        self.assertEqual(res['waiting_or_parked_coordinators'], 0)
        launcher.assert_called_once()

    def test_launched_record_with_dead_pane_and_ambiguous_waits_without_pane_are_resumable(self):
        # 1. A start-ready launched record whose open objective's pane has died (or incarnation
        #    mismatched) is resumable, not working.
        oid_dead = 'issue-680'
        _write_pod_log(self.objectives_dir, oid_dead, _issue_log_entry(oid_dead, 680))
        self._write_record(680, state='launched', handle='term_680', inc='inc_old')

        oid_inc_mismatch = 'issue-681'
        _write_pod_log(self.objectives_dir, oid_inc_mismatch, _issue_log_entry(oid_inc_mismatch, 681))
        self._write_record(681, state='launched', handle='term_681', inc='inc_old')

        # 2. Ambiguous waits (duplicate wait entries -> waits=None) with NO live pane -> resumable.
        oid_ambig = 'issue-682'
        _write_pod_log(self.objectives_dir, oid_ambig, _issue_log_entry(oid_ambig, 682))
        dup_waits = [
            {'objective': oid_ambig, 'type': 'owner', 'value': 'oq-1', 'at': 1796547900},
            {'objective': oid_ambig, 'type': 'owner', 'value': 'oq-1', 'at': 1796547900},
        ]

        # 3. Reserved record with no pane still counts as working.
        self._write_record(683, state='reserved', handle=None, inc=None)

        pod_objs = [
            _pod_row(oid_dead, worktree=str(self.worktrees_root / 'os' / oid_dead)),
            _pod_row(oid_inc_mismatch, worktree=str(self.worktrees_root / 'os' / oid_inc_mismatch)),
            _pod_row(oid_ambig, worktree=str(self.worktrees_root / 'os' / oid_ambig)),
        ]
        live_terms = [
            {
                'handle': 'term_681', 'incarnationId': 'inc_new', 'executionHostId': 'local',
                'connected': True, 'orphaned': False,
            },
        ]
        env, _, launcher = self._build_env(
            pod_objectives=pod_objs,
            pod_waits=dup_waits,
            live_terminals=live_terms,
        )
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 0)
        self.assertEqual(res['working_coordinators'], 2)  # reserved #683 + newly started #896
        self.assertEqual(res['resumable_coordinators'], 3)
        self.assertEqual(res['resumable_objectives'], [oid_dead, oid_inc_mismatch, oid_ambig])
        launcher.assert_called_once()

    def test_refuses_terminal_inventory_failure_when_open_pod_objectives_exist_without_records(self):
        # Even with zero start-ready state records, open repo Pod objectives require reading Orca
        # terminal inventory and must fail closed if Orca is unavailable or truncated.
        oid = 'issue-690'
        _write_pod_log(self.objectives_dir, oid, _issue_log_entry(oid, 690))
        env, _, launcher = self._build_env(
            pod_objectives=[_pod_row(oid, worktree=str(self.worktrees_root / 'os' / oid))],
            terminal_list_override=(
                0,
                json.dumps({'ok': True, 'result': {'terminals': [], 'truncated': True, 'totalCount': 0}}),
                '',
            ),
        )
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'orca_unavailable')
        launcher.assert_not_called()

    def test_start_ready_falls_back_to_neon_and_opus_and_refuses_when_none_eligible(self):
        codex_route = {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'medium'}
        opus_route = {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'medium'}

        # 1. Neon paused -> starts on Sol med (step 2) bound to issue #896 with verified receipt.
        env_sol, _, launcher_sol = self._build_env(
            pod_config=_pod_config(paused=['agy-gemini']),
            launcher_return={
                'ok': True,
                'confirmed': True,
                'receipt_verified': True,
                'prompt_sent': True,
                'action': 'started',
                'issue': 896,
                'goal': 'Deliver #896',
                'terminal': {'handle': 'term_sol-896', 'incarnationId': 'inc_sol_896'},
                'route': dict(codex_route),
            },
        )
        code_n, res_n = start_ready.run_start_issue(896, env=env_sol)
        self.assertEqual(code_n, 0)
        self.assertEqual(res_n['route'], codex_route)
        self.assertEqual(res_n['route_selection']['step_index'], 2)
        self.assertTrue(res_n['route_selection']['fallback'])
        launcher_sol.assert_called_once_with(
            self.worktrees_root / 'os' / 'issue-896',
            codex_route,
            issue_number=896,
            lead_run=self.lead_run,
            target='main',
        )
        saved_n = json.loads((self.state_dir / 'os' / 'issue-896.json').read_text(encoding='utf-8'))
        self.assertEqual(saved_n['route'], codex_route)
        self.assertEqual(saved_n['state'], 'launched')

        # 2. Codex paused + Neon (agy-gemini) ineligible -> starts on Opus med (step 3).
        env_opus, _, launcher_opus = self._build_env(
            gh_issues=[_gh_issue(897, 'Opus fallback issue', ['ready'])],
            pod_config=_pod_config(paused=['codex', 'agy-gemini']),
            quota_snapshot=_healthy_quota_snap(claude_used=40),
            launcher_return={
                'ok': True,
                'confirmed': True,
                'receipt_verified': True,
                'prompt_sent': True,
                'action': 'started',
                'issue': 897,
                'goal': 'Deliver #897',
                'terminal': {'handle': 'term_opus-897', 'incarnationId': 'inc_opus_897'},
                'route': dict(opus_route),
            },
        )
        code_o, res_o = start_ready.run_start_issue(897, env=env_opus)
        self.assertEqual(code_o, 0)
        self.assertEqual(res_o['route'], opus_route)
        self.assertEqual(res_o['route_selection']['step_index'], 3)
        self.assertTrue(res_o['route_selection']['fallback'])
        launcher_opus.assert_called_once_with(
            self.worktrees_root / 'os' / 'issue-897',
            opus_route,
            issue_number=897,
            lead_run=self.lead_run,
            target='main',
        )

        # 3. No eligible route (all paused, or Codex+Neon paused and Claude empty) -> refused.
        for label, cfg_kw, snap_kw in (
            ('all_paused', {'paused': ['codex', 'antigravity', 'claude']}, {'claude_used': 30}),
            ('claude_empty', {'paused': ['codex', 'antigravity']}, {'claude_used': 100}),
        ):
            with self.subTest(case=label):
                env_none, calls_none, launcher_none = self._build_env(
                    gh_issues=[_gh_issue(898, 'No route issue', ['ready'])],
                    pod_config=_pod_config(**cfg_kw),
                    quota_snapshot=_healthy_quota_snap(**snap_kw),
                )
                code_x, res_x = start_ready.run_start_issue(898, env=env_none)
                self.assertEqual(code_x, 3)
                self.assertEqual(res_x['code'], 'coordinator_no_eligible_route')
                launcher_none.assert_not_called()
                self.assertFalse(any(cmd[:3] == ['omctl', 'tasks', 'add'] for cmd in calls_none))
                self.assertFalse((self.state_dir / 'os' / 'issue-898.json').exists() or (self.state_dir / 'issue-898.json').exists())

    def test_refuses_pod_build_slots_low_and_capacity_unreadable(self):
        # 15 live implement workers against implement cap 16 -> only 1 free build slot (< 2 required).
        unaccepted = [{'assignment': f'a{i}', 'task': f'task_{i}', 'dispatch': f'ctx_{i}'} for i in range(15)]
        records = [{'assignment': f'a{i}', 'role': 'implement'} for i in range(15)]
        pod_obj = {
            **_pod_row('other-work', repository='j3w1/other-repo', run='run_other'),
            'unaccepted': unaccepted,
            'assignment_records': records,
            'events': [],
        }
        workers = [_worker_row(f'ctx_{i}', 'run_other') for i in range(15)]
        env, _, launcher = self._build_env(pod_objectives=[pod_obj], active_workers=workers)
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'pod_build_slots_low')
        self.assertEqual(res['detail']['free_build_slots'], 1)
        launcher.assert_not_called()

        # Truncated Orca worker-list -> fail closed pod_capacity_unreadable.
        env_tr, _, launcher_tr = self._build_env(
            worker_list_override=lambda _ts: (0, _worker_list_envelope([], truncated=True), ''),
        )
        code_tr, res_tr = start_ready.run_start_issue(896, env=env_tr)
        self.assertEqual(code_tr, 3)
        self.assertEqual(res_tr['code'], 'pod_capacity_unreadable')
        launcher_tr.assert_not_called()

        # Missing Pod worker caps -> fail closed pod_capacity_unreadable.
        env_cap, _, launcher_cap = self._build_env(pod_config=_pod_config(max_active_workers=None))
        code_cap, res_cap = start_ready.run_start_issue(896, env=env_cap)
        self.assertEqual(code_cap, 3)
        self.assertEqual(res_cap['code'], 'pod_capacity_unreadable')
        launcher_cap.assert_not_called()

    def test_refuses_pod_implement_role_hold_and_malformed_role_holds_regardless_of_slots(self):
        # Implement role hold refuses even when all 16 implement slots are free.
        cfg_held = _pod_config(role_holds=[{'role': 'implement', 'owner': 'j3w1', 'reason': 'pause builds'}])
        env, calls, launcher = self._build_env(pod_config=cfg_held)
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'pod_implement_held')
        self.assertIn('j3w1', res['message'])
        self.assertIn('pause builds', res['message'])
        launcher.assert_not_called()
        self.assertFalse(any(cmd[:3] == ['omctl', 'tasks', 'add'] for cmd in calls))

        # Review-only role hold does NOT block implement starts.
        cfg_review_only = _pod_config(role_holds=[{'role': 'review', 'owner': 'j3w1', 'reason': 'pause reviews'}])
        env_ok, _, launcher_ok = self._build_env(pod_config=cfg_review_only)
        code_ok, res_ok = start_ready.run_start_issue(896, env=env_ok)
        self.assertEqual(code_ok, 0)
        self.assertTrue(res_ok['ok'])
        launcher_ok.assert_called_once()

        # Missing or malformed role_holds fails closed without launching.
        missing_cfg = _pod_config()
        del missing_cfg['role_holds']
        malformed_cases = [
            ('missing_key', missing_cfg),
            ('null_role_holds', _pod_config(role_holds=None)),
            ('dict_role_holds', _pod_config(role_holds={'implement': 'owner=j3w1'})),
            ('string_entry', _pod_config(role_holds=['implement'])),
            ('missing_owner', _pod_config(role_holds=[{'role': 'implement', 'reason': None}])),
            ('empty_owner', _pod_config(role_holds=[{'role': 'implement', 'owner': '  ', 'reason': None}])),
            ('empty_role', _pod_config(role_holds=[{'role': '', 'owner': 'j3w1', 'reason': None}])),
            ('non_str_reason', _pod_config(role_holds=[{'role': 'review', 'owner': 'j3w1', 'reason': 123}])),
            ('duplicate_role', _pod_config(role_holds=[
                {'role': 'review', 'owner': 'j3w1', 'reason': None},
                {'role': 'review', 'owner': 'j3w1', 'reason': 'dup'},
            ])),
        ]
        for label, bad_cfg in malformed_cases:
            with self.subTest(case=label):
                env_bad, _, launcher_bad = self._build_env(pod_config=bad_cfg)
                code_b, res_b = start_ready.run_start_issue(896, env=env_bad)
                self.assertEqual(code_b, 3)
                self.assertEqual(res_b['code'], 'pod_config_unreadable')
                launcher_bad.assert_not_called()

    def test_host_memory_admission_and_refusal_period(self):
        gib = 1024**3
        env, _, launcher = self._build_env(load_reading=(31.0, 24), memory_reading=(12 * gib - 1, 8 * gib))
        started = env.current_time()
        for elapsed in (0, 10):
            env.now = started + elapsed
            code, result = start_ready.run_start_issue(896, env=env)
            self.assertEqual((code, result['code']), (3, 'host_memory_low'))
        launcher.assert_not_called()
        journal = self.state_dir / 'delivery-refusals.json'
        before = journal.read_bytes()
        [row] = json.loads(before)
        self.assertEqual((row['observations'], row['blocked_seconds'], row['limit']), (2, 10, 12 * gib))
        code, preview = start_ready.run_dry_run(env=env)
        self.assertEqual(code, 0)
        self.assertEqual(preview['admission']['memory']['code'], 'host_memory_low')
        self.assertEqual(journal.read_bytes(), before)
        env.memory_reader = lambda: (12 * gib, 8 * gib)
        env.now = started + 11
        code, result = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 0)
        self.assertEqual(result['load']['load_1m'], 31.0)
        self.assertFalse(json.loads(journal.read_text())[0]['active'])
        launcher.assert_called_once()

    def test_unreadable_required_memory_refuses_even_when_the_journal_fails(self):
        env, _, launcher = self._build_env(memory_reading=None)
        with patch.object(start_ready, '_write_state_json', side_effect=OSError('disk full')):
            code, result = start_ready.run_start_issue(896, env=env)
        self.assertEqual((code, result['code']), (3, 'memory_unreadable'))
        launcher.assert_not_called()

    def test_refusal_journal_retains_a_bounded_number_of_periods(self):
        env, _, _ = self._build_env()
        limit = start_ready.admission.JOURNAL_LIMIT
        for number in range(1, limit + 3):
            with self.assertRaises(start_ready.StartReadyRefused), start_ready._admission_attempt(env, 'manual_start', number):
                raise start_ready.StartReadyRefused('issue_held', 'Fixture hold')
        rows = json.loads((self.state_dir / 'delivery-refusals.json').read_text())
        self.assertEqual(len(rows), limit)
        self.assertEqual(rows[0]['candidate'], 3)
        self.assertEqual(rows[-1]['candidate'], limit + 2)

    def test_conclusive_empty_watch_scan_closes_queue_and_candidate_refusal_periods(self):
        env, _, _ = self._build_env(gh_issues=[])
        for candidate, reason in ((None, 'github_unavailable'), (896, 'host_memory_low')):
            with self.assertRaises(start_ready.StartReadyRefused), start_ready._admission_attempt(env, 'watch_start', candidate):
                raise start_ready.StartReadyRefused(reason, 'Fixture refusal')
        self.assertEqual(start_ready.prepare_watch_start(self.lead_run, env=env), (0, {'ok': True, 'state': 'none'}))
        rows = json.loads((self.state_dir / 'delivery-refusals.json').read_text())
        self.assertEqual([row['active'] for row in rows], [False, False])

    def test_a_restart_counts_its_reservation_when_the_objective_is_not_working(self):
        env, _, _ = self._build_env()
        record = {'objective': 'issue-896', 'worktree': '/fixture/issue-896', 'state': 'unknown',
                  'route': start_ready._default_codex_route()}
        starts = [{'issue': n, 'worktree': f'/fixture/issue-{n}', 'state': 'reserved'} for n in (1, 2)]
        self.assertEqual(start_ready._watch_working_counts(env, starts, [], {}, {}, [record]).working, 3)
        same = {'issue': 896, 'worktree': record['worktree'], 'state': 'unknown'}
        self.assertEqual(start_ready._count_working_coordinators([same], [], {}, REPO, restart_records=[record]).working, 1)
        same['state'] = 'launched'
        counts = start_ready._count_working_coordinators([same], [], {896: ['issue-896']}, REPO, restart_records=[record])
        self.assertEqual((counts.working, counts.resumable, counts.resumable_objectives), (1, 0, []))

    def test_watch_hold_closes_memory_refusal_even_when_priority_is_unknown(self):
        env, _, _ = self._build_env(gh_issues=[_gh_issue(896, 'Held issue', ['ready', 'on-hold:j3w1', 'priority:now', 'priority:next'])])
        with self.assertRaises(start_ready.StartReadyRefused), start_ready._admission_attempt(env, 'watch_start', 896):
            raise start_ready.StartReadyRefused('host_memory_low', 'Fixture refusal')
        self.assertEqual(start_ready.prepare_watch_start(self.lead_run, env=env), (0, {'ok': True, 'state': 'none'}))
        [row] = json.loads((self.state_dir / 'delivery-refusals.json').read_text())
        self.assertFalse(row['active'])

    def test_memory_kernel_counters_reject_bad_units_and_require_finite_slice_current(self):
        meminfo = self.root / 'meminfo'
        workload = self.root / 'om-workloads.slice'
        workload.mkdir()
        (workload / 'memory.high').write_text('6442450944\n')
        meminfo.write_text('MemAvailable: 12345 MB\n')
        with self.assertRaises(ValueError):
            start_ready.admission.read_memory(meminfo, workload)
        meminfo.write_text('MemAvailable: 12345 kB\n')
        with self.assertRaises(FileNotFoundError):
            start_ready.admission.read_memory(meminfo, workload)
        (workload / 'memory.current').write_text('6442450945\n')
        (workload / 'memory.stat').write_text('inactive_file 0\n')
        self.assertEqual(start_ready.admission.read_memory(meminfo, workload), (12345 * 1024, -1))

    def test_memory_headroom_subtracts_reclaimable_file_cache_keeps_shmem_and_fails_closed(self):
        gib = start_ready.admission.GIB
        meminfo = self.root / 'meminfo'
        workload = self.root / 'om-workloads.slice'
        workload.mkdir()
        meminfo.write_text(f'MemAvailable: {30 * 1024 * 1024} kB\n')
        (workload / 'memory.high').write_text(f'{56 * gib}\n')
        (workload / 'memory.current').write_text(f'{52 * gib}\n')

        # Missing memory.stat fails closed.
        with self.assertRaises(FileNotFoundError):
            start_ready.admission.read_memory(meminfo, workload)

        # Dec 21 numbers: high 56 GiB, current 52 GiB, file 35.4 GiB, anon 11.8 GiB, shmem 12.8 GiB,
        # reclaimable inactive_file 22.6 GiB (file minus shmem); MemAvailable 30 GiB.
        inactive_file = int(22.6 * gib)
        (workload / 'memory.stat').write_text(
            f'anon {int(11.8 * gib)}\n'
            f'file {int(35.4 * gib)}\n'
            f'shmem {int(12.8 * gib)}\n'
            f'inactive_file {inactive_file}\n'
            'active_file 0\n'
        )
        available, headroom = start_ready.admission.read_memory(meminfo, workload)
        self.assertEqual(available, 30 * gib)
        self.assertEqual(headroom, 56 * gib - (52 * gib - inactive_file))
        self.assertGreater(headroom, 8 * gib)

        # Shmem stays counted (tmpfs is real RAM): when file == shmem and inactive_file == 0, headroom stays 4 GiB.
        (workload / 'memory.stat').write_text(
            f'anon {int(11.8 * gib)}\n'
            f'file {int(12.8 * gib)}\n'
            f'shmem {int(12.8 * gib)}\n'
            'inactive_file 0\n'
        )
        self.assertEqual(start_ready.admission.read_memory(meminfo, workload), (30 * gib, 4 * gib))

        # Racy counter read where inactive_file > current clamps effective current at 0 (headroom <= memory.high).
        (workload / 'memory.stat').write_text(f'inactive_file {60 * gib}\n')
        self.assertEqual(start_ready.admission.read_memory(meminfo, workload), (30 * gib, 56 * gib))

        # Missing, duplicate, or invalid inactive_file fails closed.
        for bad_stat in ('anon 1024\nfile 2048\n', 'inactive_file 1\ninactive_file 2\n', 'inactive_file -5\n'):
            with self.subTest(bad_stat=bad_stat):
                (workload / 'memory.stat').write_text(bad_stat)
                with self.assertRaises(ValueError):
                    start_ready.admission.read_memory(meminfo, workload)

    def test_refuses_every_preexisting_worktree_without_adoption_add_or_launch(self):
        wt = self.worktrees_root / 'os' / 'issue-896'
        wt.parent.mkdir(parents=True, exist_ok=True)
        other = self.root / 'elsewhere'
        other.mkdir()

        def _cleanup_wt():
            if wt.is_symlink() or wt.is_file():
                wt.unlink()
            elif wt.is_dir():
                for child in list(wt.iterdir()):
                    child.unlink()
                wt.rmdir()

        cases = ('apparently_safe_dir', 'dirty_dir', 'regular_file', 'live_symlink', 'dangling_symlink')
        for label in cases:
            with self.subTest(case=label):
                _cleanup_wt()
                if label == 'apparently_safe_dir':
                    wt.mkdir()
                    (wt / '.git').write_text('gitdir: /nonexistent/worktrees/issue-896\n', encoding='utf-8')
                elif label == 'dirty_dir':
                    wt.mkdir()
                    (wt / 'notes.tmp').write_text('keep me\n', encoding='utf-8')
                elif label == 'regular_file':
                    wt.write_text('preexisting file\n', encoding='utf-8')
                elif label == 'live_symlink':
                    wt.symlink_to(other)
                elif label == 'dangling_symlink':
                    wt.symlink_to(self.root / 'missing-target')

                env, calls, launcher = self._build_env()
                code, res = start_ready.run_start_issue(896, env=env)
                self.assertEqual(code, 3)
                self.assertEqual(res['code'], 'worktree_exists')
                launcher.assert_not_called()
                self.assertFalse(any(cmd[:3] == ['omctl', 'tasks', 'add'] for cmd in calls))
                self.assertFalse(any(cmd and cmd[0] == 'git' for cmd in calls))
                self.assertFalse(any(cmd[:3] == ['orca', 'worktree', 'show'] for cmd in calls))
                self.assertFalse((self.state_dir / 'os' / 'issue-896.json').exists() or (self.state_dir / 'issue-896.json').exists())

                if label == 'dirty_dir':
                    self.assertEqual((wt / 'notes.tmp').read_text(encoding='utf-8'), 'keep me\n')
                elif label in ('live_symlink', 'dangling_symlink'):
                    self.assertTrue(wt.is_symlink())
                elif label == 'regular_file':
                    self.assertTrue(wt.is_file())
                else:
                    self.assertTrue(wt.is_dir())

    def test_refuses_existing_worktree_with_unverifiable_orca_worker_liveness(self):
        wt = self.worktrees_root / 'os' / 'issue-896'
        wt.mkdir(parents=True, exist_ok=True)
        unverifiable_worker = _worker_row(
            'ctx_unverifiable_896',
            'run_other',
            verdict='unverifiable',
            worktree_id=f'repo1::{wt}',
            workspace_id=f'repo1::{wt}',
        )
        env, calls, launcher = self._build_env(active_workers=[unverifiable_worker])
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'worktree_exists')
        self.assertTrue(wt.is_dir())
        self.assertFalse(any(cmd[:3] == ['omctl', 'tasks', 'add'] for cmd in calls))
        launcher.assert_not_called()

    def test_worktree_add_timeout_retains_unknown_and_blocks_retry_and_launch(self):
        worktree = self.worktrees_root / 'os' / 'issue-896'

        def timed_out(args):
            timeout = 60
            with patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired(args, timeout)):
                return start_ready.StartReadyEnv().exec(args, timeout=timeout)

        env, calls, launcher = self._build_env(tasks_add_override=timed_out)
        code, result = start_ready.run_start_issue(896, env=env)

        self.assertEqual(code, 3)
        self.assertEqual(result['code'], 'worktree_add_failed')
        self.assertTrue(result['detail']['retained_unknown'])
        self.assertFalse(worktree.exists())
        record = json.loads((self.state_dir / 'os' / 'issue-896.json').read_text(encoding='utf-8'))
        self.assertEqual(record['state'], 'unknown')
        self.assertIn('TimeoutExpired', record['detail'])
        self.assertTrue(any(call[:3] == ['omctl', 'tasks', 'add'] for call in calls))
        launcher.assert_not_called()

        retry_env, retry_calls, retry_launcher = self._build_env()
        code, retry_result = start_ready.run_start_issue(896, env=retry_env)

        self.assertEqual(code, 3)
        self.assertEqual(retry_result['code'], 'duplicate_issue_start')
        self.assertFalse(any(call[:3] == ['omctl', 'tasks', 'add'] for call in retry_calls))
        retry_launcher.assert_not_called()

    def _lost_start(self, state='unknown', *, age=601, **fields):
        path = self._write_record(896, state=state)
        rec = dict(json.loads(path.read_text(encoding='utf-8')), terminal_handle=None, incarnation_id=None,
                   started_at=1796548000.0 - age, **fields)
        path.write_text(json.dumps(rec), encoding='utf-8')
        return path

    def test_1304_a_start_that_left_no_tab_is_let_go_and_then_starts_once(self):
        """R1.11: only closing the issue could end this state, so the issue never started again."""
        for state in ('unknown', 'reserved'):
            with self.subTest(state=state):
                path = self._lost_start(state, age=599)
                env, _, launcher = self._build_env()
                code, res = start_ready.run_start_issue(896, env=env)
                self.assertEqual((code, res['code']), (3, 'duplicate_issue_start'))
                launcher.assert_not_called()
                path = self._lost_start(state)
                env, _, launcher = self._build_env()
                code, res = start_ready.run_start_issue(896, env=env)
                self.assertEqual(code, 0, res)
                self.assertEqual(res['settled_records'], [{'issue': 896, 'state': 'failed_no_effect', 'reason': 'no_tab'}])
                launcher.assert_called_once()
                self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['state'], 'launched')
                handle = json.loads(path.read_text(encoding='utf-8'))['terminal_handle']
                worktree = self.worktrees_root / 'os' / 'issue-896'
                env, _, launcher = self._build_env(live_terminals=[{
                    'handle': handle, 'incarnationId': None, 'executionHostId': 'local', 'connected': True,
                    'orphaned': False, 'worktreePath': str(worktree), 'agentIdentity': 'codex'}])
                code, res = start_ready.run_start_issue(896, env=env)
                self.assertEqual((code, res['code']), (3, 'duplicate_issue_start'))
                launcher.assert_not_called()
                shutil.rmtree(worktree)

    def test_1304_a_start_without_a_saved_tab_is_kept_while_its_folder_has_any_tab(self):
        worktree = str(self.worktrees_root / 'os' / 'issue-896')
        for name, place in (('path', {'worktreePath': worktree}), ('id', {'worktreeId': f'repo::{worktree}'})):
            with self.subTest(name):
                self._lost_start()
                env, _, launcher = self._build_env(live_terminals=[{       # asleep, so not in the connected list
                    'handle': 'term_late', 'incarnationId': 'inc_l', 'executionHostId': 'local', 'connected': False,
                    'orphaned': False, **place}])
                code, res = start_ready.run_start_issue(896, env=env)
                self.assertEqual((code, res['code']), (3, 'duplicate_issue_start'))
                launcher.assert_not_called()

    def test_1304_an_unreadable_or_incomplete_list_never_counts_as_no_tab(self):
        incomplete = {'ok': True, 'result': {'terminals': [], 'truncated': True, 'totalCount': 1,
                                             'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}}
        for name, reply in (('failed', (1, '', 'timeout')), ('incomplete', (0, json.dumps(incomplete), ''))):
            with self.subTest(name):
                path = self._lost_start()
                env, _, launcher = self._build_env(terminal_list_override=reply)
                code, res = start_ready.run_start_issue(896, env=env)
                self.assertEqual((code, res['code']), (3, 'orca_unavailable'), res)
                launcher.assert_not_called()
                self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['state'], 'unknown')

    def test_1304_a_tab_of_unknown_place_or_a_saved_tab_keeps_the_start(self):
        rec = {'state': 'unknown', 'started_at': 0, 'worktree': '/w/a', 'terminal_handle': None}
        for change, tabs, lost in (({}, {}, True), ({}, {'t': {'handle': 't'}}, False),
                                   ({}, {'t': {'worktreePath': '/w/b'}}, True), ({'terminal_handle': 'term_gone'}, {}, False)):
            with self.subTest(change=change, tabs=tabs):
                self.assertIs(start_ready._start_left_no_tab(dict(rec, **change), tabs, 601), lost)

    def test_1304_a_start_that_left_its_folder_never_starts_in_it_again(self):
        self._lost_start()
        (self.worktrees_root / 'os' / 'issue-896').mkdir(parents=True)
        env, _, launcher = self._build_env()
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual((code, res['code']), (3, 'worktree_exists'))
        launcher.assert_not_called()

    def test_worktree_add_race_refusal_and_uncertain_results_never_call_launcher(self):
        wt = self.worktrees_root / 'os' / 'issue-896'

        # 1. Refusal with worktree still absent cannot prove no effect.
        env1, _, launcher1 = self._build_env(tasks_add_rc=1)
        code1, res1 = start_ready.run_start_issue(896, env=env1)
        self.assertEqual(code1, 3)
        self.assertEqual(res1['code'], 'worktree_add_failed')
        self.assertTrue(res1['detail']['retained_unknown'])
        launcher1.assert_not_called()
        saved1 = json.loads((self.state_dir / 'os' / 'issue-896.json').read_text(encoding='utf-8'))
        self.assertEqual(saved1['state'], 'unknown')

        # 2. Creation race leaves a directory behind on non-zero exit -> unknown, blocks retry, no launcher.
        (self.state_dir / 'os' / 'issue-896.json').unlink()

        def race_dir(_args):
            wt.mkdir(parents=True, exist_ok=True)
            return 1, '', 'already exists'

        env2, _, launcher2 = self._build_env(tasks_add_override=race_dir)
        code2, res2 = start_ready.run_start_issue(896, env=env2)
        self.assertEqual(code2, 3)
        self.assertEqual(res2['code'], 'worktree_add_failed')
        self.assertTrue(res2['detail']['retained_unknown'])
        launcher2.assert_not_called()
        saved2 = json.loads((self.state_dir / 'os' / 'issue-896.json').read_text(encoding='utf-8'))
        self.assertEqual(saved2['state'], 'unknown')
        wt.rmdir()

        # 3. Creation race leaves a dangling symlink on non-zero exit -> detected via lstat as unknown, no launcher.
        (self.state_dir / 'os' / 'issue-896.json').unlink()

        def race_dangling(_args):
            wt.parent.mkdir(parents=True, exist_ok=True)
            wt.symlink_to(self.root / 'does-not-exist')
            return 1, '', 'race'

        env3, _, launcher3 = self._build_env(tasks_add_override=race_dangling)
        code3, res3 = start_ready.run_start_issue(896, env=env3)
        self.assertEqual(code3, 3)
        self.assertEqual(res3['code'], 'worktree_add_failed')
        self.assertTrue(res3['detail']['retained_unknown'])
        launcher3.assert_not_called()
        saved3 = json.loads((self.state_dir / 'os' / 'issue-896.json').read_text(encoding='utf-8'))
        self.assertEqual(saved3['state'], 'unknown')
        wt.unlink()

        # 4. Exit 4 (Orca metadata pending) -> unknown, no launcher.
        (self.state_dir / 'os' / 'issue-896.json').unlink()
        env4, _, launcher4 = self._build_env(tasks_add_rc=4)
        code4, res4 = start_ready.run_start_issue(896, env=env4)
        self.assertEqual(code4, 3)
        self.assertEqual(res4['code'], 'worktree_metadata_pending')
        launcher4.assert_not_called()
        saved4 = json.loads((self.state_dir / 'os' / 'issue-896.json').read_text(encoding='utf-8'))
        self.assertEqual(saved4['state'], 'unknown')

        # 5. Exit 0 but worktree is missing or a symlink -> unverified unknown, no launcher.
        for label, side_effect in (
            ('missing_after_exit_0', lambda _args: (0, 'done', '')),
            ('symlink_after_exit_0', lambda _args: (wt.parent.mkdir(parents=True, exist_ok=True), wt.symlink_to(self.root / 'missing'), (0, 'done', ''))[-1]),
        ):
            with self.subTest(case=label):
                (self.state_dir / 'os' / 'issue-896.json').unlink()
                if wt.is_symlink():
                    wt.unlink()
                env5, _, launcher5 = self._build_env(tasks_add_override=side_effect)
                code5, res5 = start_ready.run_start_issue(896, env=env5)
                self.assertEqual(code5, 3)
                self.assertEqual(res5['code'], 'worktree_add_unverified')
                launcher5.assert_not_called()
                saved5 = json.loads((self.state_dir / 'os' / 'issue-896.json').read_text(encoding='utf-8'))
                self.assertEqual(saved5['state'], 'unknown')
                if wt.is_symlink():
                    wt.unlink()

    def test_unconfirmed_launch_retains_unknown_state_and_blocks_retry(self):
        unconf = {
            'ok': False,
            'confirmed': False,
            'receipt_verified': False,
            'prompt_sent': False,
            'code': 'coordinator_start_unconfirmed',
            'detail': 'Pane did not publish live receipt.',
            'terminal': {'handle': 'term_unconf-896', 'incarnationId': 'inc_u'},
        }
        env1, _, launcher1 = self._build_env(launcher_return=unconf)
        code1, res1 = start_ready.run_start_issue(896, env=env1)
        self.assertEqual(code1, 3)
        self.assertEqual(res1['code'], 'coordinator_start_unconfirmed')
        launcher1.assert_called_once()

        saved = json.loads((self.state_dir / 'os' / 'issue-896.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['state'], 'unknown')
        self.assertEqual(saved['terminal_handle'], 'term_unconf-896')

        # Retrying issue #896 while its recorded pane is still live must be refused without calling launcher again.
        live_unconf = [{
            'handle': 'term_unconf-896',
            'incarnationId': 'inc_u',
            'executionHostId': 'local',
            'connected': True,
            'orphaned': False,
        }]
        env2, _, launcher2 = self._build_env(live_terminals=live_unconf)
        code2, res2 = start_ready.run_start_issue(896, env=env2)
        self.assertEqual(code2, 3)
        self.assertEqual(res2['code'], 'duplicate_issue_start')
        self.assertEqual(res2['detail']['state'], 'unknown')
        launcher2.assert_not_called()

        # Once the recorded pane is gone from Orca, the unknown record settles to failed_no_effect (terminal_gone),
        # while the pre-existing worktree still prevents blind reuse.
        env3, _, launcher3 = self._build_env(live_terminals=[])
        code3, res3 = start_ready.run_start_issue(896, env=env3)
        self.assertEqual(code3, 3)
        self.assertEqual(res3['code'], 'worktree_exists')
        launcher3.assert_not_called()
        settled = json.loads((self.state_dir / 'os' / 'issue-896.json').read_text(encoding='utf-8'))
        self.assertEqual(settled['state'], 'failed_no_effect')
        self.assertEqual(settled['settled_from'], 'unknown')
        self.assertEqual(settled['settled_reason'], 'terminal_gone')
        self.assertIn('term_unconf-896', settled['detail'])

    def test_unknown_records_settle_on_real_evidence_and_unblock_cap(self):
        # Reproduces the Dec 10 #940 incident: 9 live coordinators + 4 stale `unknown` records
        # (#932 closed+gone, #935 verified receipt+gone, #936 closed, #937 open+terminal gone).
        live_terms = []
        open_issues = [_gh_issue(732, 'Unblocked issue', ['ready']), _gh_issue(937, 'Open with dead pane', ['ready'])]
        for n in range(701, 710):
            self._write_record(n, state='launched', handle=f'term_{n}', inc='inc_1')
            live_terms.append({
                'handle': f'term_{n}', 'incarnationId': 'inc_1', 'executionHostId': 'local',
                'connected': True, 'orphaned': False,
            })
        self._write_record(932, state='unknown', handle='term_932', inc='inc_1')
        self._write_record(935, state='unknown', handle='term_935', inc='inc_1')
        self._write_record(936, state='unknown', handle='term_936', inc='inc_1')
        self._write_record(937, state='unknown', handle='term_937', inc='inc_1')

        env, _, launcher = self._build_env(
            gh_issues=open_issues,
            live_terminals=live_terms,
            receipt_checker=lambda rec, _terms: rec['issue'] == 935,
        )
        code, res = start_ready.run_start_issue(732, env=env)
        self.assertEqual(code, 0)
        self.assertEqual(res['working_coordinators'], 10)  # 9 live + newly started #732
        self.assertEqual(
            res['settled_records'],
            [
                {'issue': 932, 'state': 'failed_no_effect', 'reason': 'issue_closed'},
                {'issue': 935, 'state': 'launched', 'reason': 'verified_receipt'},
                {'issue': 936, 'state': 'failed_no_effect', 'reason': 'issue_closed'},
                {'issue': 937, 'state': 'failed_no_effect', 'reason': 'terminal_gone'},
            ],
        )
        rendered = start_ready.render_text(res)
        self.assertIn('settled: #932 (failed_no_effect: issue_closed)', rendered)
        self.assertIn('#935 (launched: verified_receipt)', rendered)
        self.assertIn('#937 (failed_no_effect: terminal_gone)', rendered)
        launcher.assert_called_once()

        for issue_num, expected_state, expected_reason in (
            (932, 'failed_no_effect', 'issue_closed'),
            (935, 'launched', 'verified_receipt'),
            (936, 'failed_no_effect', 'issue_closed'),
            (937, 'failed_no_effect', 'terminal_gone'),
        ):
            rec = json.loads((self.state_dir / 'os' / f'issue-{issue_num}.json').read_text(encoding='utf-8'))
            self.assertEqual(rec['state'], expected_state)
            self.assertEqual(rec['settled_from'], 'unknown')
            self.assertEqual(rec['settled_reason'], expected_reason)
            self.assertEqual(rec['settled_at'], 1796548000.0)
            self.assertTrue(rec['detail'])

    def test_unknown_record_settles_to_launched_on_pod_objective_and_respects_resumable_or_wait(self):
        # Unknown record whose issue now has an open Pod objective settles to `launched` (`pod_objective_open`).
        # With no live pane, the settled objective counts as resumable rather than working.
        oid = 'issue-935'
        wt = str(self.worktrees_root / 'os' / oid)
        _write_pod_log(self.objectives_dir, oid, _issue_log_entry(oid, 935))
        self._write_record(935, state='unknown', handle='term_935', inc='inc_1')
        issues = [_gh_issue(896, 'Next ready', ['ready']), _gh_issue(935, 'Already opened in Pod', ['ready'])]
        env, _, launcher = self._build_env(
            gh_issues=issues,
            pod_objectives=[_pod_row(oid, worktree=wt)],
            live_terminals=[],
        )
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 0)
        self.assertEqual(res['working_coordinators'], 1)  # only newly started #896
        self.assertEqual(res['resumable_coordinators'], 1)
        self.assertEqual(res['resumable_objectives'], [oid])
        self.assertEqual(res['settled_records'], [{'issue': 935, 'state': 'launched', 'reason': 'pod_objective_open'}])
        saved = json.loads((self.state_dir / 'os' / 'issue-935.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['state'], 'launched')
        self.assertTrue(saved['confirmed'])
        self.assertEqual(saved['settled_reason'], 'pod_objective_open')
        launcher.assert_called_once()

    def test_unknown_record_real_receipt_verification_and_mismatches(self):
        import om_coordinator_launch as launch
        import om_roles_thin as roles

        wt = str(self.worktrees_root / 'os' / 'issue-935')
        self._write_record(935, state='unknown', handle='term_935', inc='inc_935')
        valid_receipt = {
            'schema': launch.COORDINATOR_RECORD_SCHEMA,
            'role': 'coordinator',
            'route': {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'},
            'placement': ['child_gen', 'parent_id', 'parent_gen'],
            'terminal': {
                'handle': 'term_935',
                'incarnationId': 'inc_935',
                'worktreeId': 'wt_935',
                'worktreePath': wt,
                'tabId': 'tab_935',
                'leafId': 'leaf_935',
                'ptyId': 'pty_935',
            },
            'pty': {'tty': 1, 'dev': 2, 'ino': 3, 'session': {'pid': 100, 'start_ticks': '12345'}},
            'parent': {'pid': 99, 'start_ticks': '12340'},
            'process': {'pid': 101, 'start_ticks': '12346'},
            'executable': '/usr/bin/codex',
            'boot_id': 'boot-1',
            'nonce': 'a' * 32,
            'exception_card': None,
        }
        live_term = {
            'handle': 'term_935',
            'incarnationId': 'inc_935',
            'executionHostId': 'local',
            'connected': True,
            'orphaned': False,
            'worktreePath': wt,
            'agentIdentity': 'codex',
        }
        issues = [_gh_issue(896, 'Start ready', ['ready']), _gh_issue(935, 'Late receipt', ['ready'])]

        # Mismatched incarnation or boot_id must NOT settle as verified_receipt.
        bad_receipt = json.loads(json.dumps(valid_receipt))
        bad_receipt['boot_id'] = 'boot-other'
        env_bad, _, _ = self._build_env(gh_issues=issues, live_terminals=[live_term])
        with patch.object(launch, 'coordinator_status_path', return_value=self.root / 'r.coordinator'), \
                patch.object(roles, 'read_status_file', return_value=bad_receipt):
            code_bad, res_bad = start_ready.run_start_issue(896, env=env_bad)
        self.assertEqual(code_bad, 0)
        self.assertEqual(res_bad['settled_records'], [])
        self.assertEqual(json.loads((self.state_dir / 'os' / 'issue-935.json').read_text(encoding='utf-8'))['state'], 'unknown')

        # Valid receipt with live pane settles to `launched` (`verified_receipt`) and keeps counting as working.
        (self.state_dir / 'os' / 'issue-896.json').unlink()
        (self.worktrees_root / 'os' / 'issue-896').rmdir()
        env_ok, _, _ = self._build_env(gh_issues=issues, live_terminals=[live_term])
        with patch.object(launch, 'coordinator_status_path', return_value=self.root / 'r.coordinator'), \
                patch.object(roles, 'read_status_file', return_value=valid_receipt):
            code_ok, res_ok = start_ready.run_start_issue(896, env=env_ok)
        self.assertEqual(code_ok, 0)
        self.assertEqual(res_ok['working_coordinators'], 2)  # live #935 + newly started #896
        self.assertEqual(res_ok['settled_records'], [{'issue': 935, 'state': 'launched', 'reason': 'verified_receipt'}])
        saved = json.loads((self.state_dir / 'os' / 'issue-935.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['state'], 'launched')
        self.assertEqual(saved['settled_reason'], 'verified_receipt')

    def test_watch_unknown_record_stays_unknown_on_receipt_alone_but_settles_if_terminal_gone(self):
        path = self._write_record(935, state='unknown', handle='term_935', inc='inc_1')
        rec = json.loads(path.read_text(encoding='utf-8'))
        rec['source'] = 'watch'
        path.write_text(json.dumps(rec), encoding='utf-8')
        issues = [_gh_issue(896, 'Next ready', ['ready']), _gh_issue(935, 'Watch prepared', ['ready'])]
        live_term = {
            'handle': 'term_935', 'incarnationId': 'inc_1', 'executionHostId': 'local',
            'connected': True, 'orphaned': False,
        }

        # While pane is live and issue is open, Watch's prepared record must NOT settle on receipt alone.
        env1, _, _ = self._build_env(
            gh_issues=issues,
            live_terminals=[live_term],
            receipt_checker=lambda _r, _t: True,
        )
        code1, res1 = start_ready.run_start_issue(896, env=env1)
        self.assertEqual(code1, 0)
        self.assertEqual(res1['settled_records'], [])
        self.assertEqual(res1['working_coordinators'], 2)  # watch #935 + newly started #896
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['state'], 'unknown')

        # Once Watch's prepared pane is gone from Orca, it settles to failed_no_effect (terminal_gone).
        (self.state_dir / 'os' / 'issue-896.json').unlink()
        (self.worktrees_root / 'os' / 'issue-896').rmdir()
        env2, _, _ = self._build_env(
            gh_issues=issues,
            live_terminals=[],
            receipt_checker=lambda _r, _t: True,
        )
        code2, res2 = start_ready.run_start_issue(896, env=env2)
        self.assertEqual(code2, 0)
        self.assertEqual(res2['working_coordinators'], 1)
        self.assertEqual(res2['settled_records'], [{'issue': 935, 'state': 'failed_no_effect', 'reason': 'terminal_gone'}])
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['state'], 'failed_no_effect')

    def test_unknown_record_fails_closed_when_orca_terminal_list_unavailable(self):
        self._write_record(937, state='unknown', handle='term_937', inc='inc_1')
        issues = [_gh_issue(896, 'Next ready', ['ready']), _gh_issue(937, 'Open unknown', ['ready'])]
        env, _, launcher = self._build_env(
            gh_issues=issues,
            terminal_list_override=(1, '', 'orca down'),
        )
        code, res = start_ready.run_start_issue(896, env=env)
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'orca_unavailable')
        launcher.assert_not_called()
        self.assertEqual(json.loads((self.state_dir / 'os' / 'issue-937.json').read_text(encoding='utf-8'))['state'], 'unknown')

    def test_active_orca_workers_uses_detached_all_runs_subprocess_only(self):
        fake_env = {
            'PATH': '/usr/local/bin:/usr/bin',
            'HOME': '/home/j3w1',
            **{key: f'bound-{key.lower()}' for key in start_ready.ORCA_CALLER_ENV_KEYS},
        }
        seen_calls: list[tuple[list[str], dict]] = []

        def fake_run(args, **kwargs):
            seen_calls.append((list(args), dict(kwargs)))
            if args[:3] == ['orca', 'orchestration', 'worker-list']:
                tstate = args[args.index('--terminal-state') + 1]
                rows = [_worker_row('ctx_live1', 'run_1', terminal_state='active')] if tstate == 'active' else []
                return subprocess.CompletedProcess(args, 0, _worker_list_envelope(rows, source='all'), '')
            if args[:3] == ['orca', 'terminal', 'list']:
                return subprocess.CompletedProcess(
                    args,
                    0,
                    json.dumps({'ok': True, 'result': {
                        'terminals': [], 'truncated': False, 'totalCount': 0,
                        'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                    }}),
                    '',
                )
            raise AssertionError(f'Unexpected subprocess.run call: {args!r}')

        env = start_ready.StartReadyEnv()
        with patch.dict(os.environ, fake_env, clear=True), patch.object(subprocess, 'run', side_effect=fake_run):
            workers = start_ready._active_orca_workers(env)
            terminals = start_ready._list_live_local_terminals(env)

        self.assertEqual(workers, {('run_1', 'ctx_live1')})
        self.assertEqual(terminals, {})
        self.assertEqual(len(seen_calls), 3)
        for idx, expected_state in ((0, 'active'), (1, 'retained')):
            cmd, kwargs = seen_calls[idx]
            self.assertEqual(cmd[:3], ['orca', 'orchestration', 'worker-list'])
            self.assertEqual(cmd[cmd.index('--terminal-state') + 1], expected_state)
            self.assertEqual(kwargs.get('cwd'), '/')
            self.assertIs(kwargs.get('start_new_session'), True)
            self.assertEqual(kwargs.get('stdin'), subprocess.DEVNULL)
            child_env = kwargs.get('env')
            self.assertIsInstance(child_env, dict)
            self.assertEqual(child_env.get('PATH'), fake_env['PATH'])
            self.assertEqual(child_env.get('HOME'), fake_env['HOME'])
            for key in start_ready.ORCA_CALLER_ENV_KEYS:
                self.assertNotIn(key, child_env)

        # Non-worker-list Orca reads stay attached to the caller seat/session.
        term_cmd, term_kwargs = seen_calls[2]
        self.assertEqual(term_cmd[:3], ['orca', 'terminal', 'list'])
        self.assertNotIn('cwd', term_kwargs)
        self.assertNotIn('start_new_session', term_kwargs)
        self.assertNotIn('env', term_kwargs)

        # Strict all-Runs validation still refuses scope.source=bound even on the detached path.
        def fake_bound_run(args, **kwargs):
            return subprocess.CompletedProcess(args, 0, _worker_list_envelope([], source='bound'), '')

        with patch.dict(os.environ, fake_env, clear=True), patch.object(subprocess, 'run', side_effect=fake_bound_run):
            with self.assertRaises(start_ready.StartReadyRefused) as ctx:
                start_ready._active_orca_workers(env)
        self.assertEqual(ctx.exception.code, 'pod_capacity_unreadable')

    def test_refuses_incomplete_truncated_or_malformed_terminal_inventory_for_cap(self):
        # Four previously launched coordinators exist in state; an incomplete/truncated/malformed
        # `orca terminal list` must fail closed instead of undercounting them as inactive.
        for issue in (801, 802, 803, 804):
            self._write_record(issue, state='launched', handle=f'term_{issue}', inc='inc_1')

        local_scope = {'hostIds': ['local'], 'omittedHostIds': []}
        bad_envelopes = [
            ('truncated_true', {'terminals': [], 'truncated': True, 'totalCount': 0, 'hostScope': local_scope}),
            ('missing_truncated', {'terminals': [], 'totalCount': 0, 'hostScope': local_scope}),
            ('missing_total_count', {'terminals': [], 'truncated': False, 'hostScope': local_scope}),
            ('total_count_mismatch', {'terminals': [], 'truncated': False, 'totalCount': 4, 'hostScope': local_scope}),
            ('missing_host_scope', {'terminals': [], 'truncated': False, 'totalCount': 0}),
            ('contradictory_local_scope', {
                'terminals': [], 'truncated': False, 'totalCount': 0,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': ['local']},
            }),
            ('non_local_scope', {
                'terminals': [], 'truncated': False, 'totalCount': 0,
                'hostScope': {'hostIds': ['laptop-1'], 'omittedHostIds': []},
            }),
            ('next_cursor_present', {
                'terminals': [], 'truncated': False, 'totalCount': 0, 'hostScope': local_scope, 'nextCursor': 'page2',
            }),
            ('has_more_true', {
                'terminals': [], 'truncated': False, 'totalCount': 0, 'hostScope': local_scope, 'hasMore': True,
            }),
            ('partial_host_errors', {
                'terminals': [], 'truncated': False, 'totalCount': 0, 'hostScope': local_scope,
                'partialHostErrors': ['local'],
            }),
            ('non_dict_row', {'terminals': ['bad-row'], 'truncated': False, 'totalCount': 1, 'hostScope': local_scope}),
            ('malformed_local_row', {
                'terminals': [{'handle': '', 'executionHostId': 'local', 'connected': True, 'orphaned': False}],
                'truncated': False,
                'totalCount': 1,
                'hostScope': local_scope,
            }),
            ('non_bool_connected', {
                'terminals': [{'handle': 'term_801', 'executionHostId': 'local', 'connected': 'yes', 'orphaned': False}],
                'truncated': False,
                'totalCount': 1,
                'hostScope': local_scope,
            }),
        ]
        for name, result_payload in bad_envelopes:
            with self.subTest(case=name):
                env, _, launcher = self._build_env(
                    terminal_list_override=(0, json.dumps({'ok': True, 'result': result_payload}), ''),
                )
                code, res = start_ready.run_start_issue(896, env=env)
                self.assertEqual(code, 3)
                self.assertEqual(res['code'], 'orca_unavailable')
                launcher.assert_not_called()

    def test_select_ready_issues_shared_helper_reuses_dry_run_selection_and_keeps_root_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            objectives_dir = pathlib.Path(tmp)
            _write_pod_log(objectives_dir, 'issue-880', _issue_log_entry('issue-880', 880))
            gh_payload = json.dumps([
                _gh_issue(879, 'Eligible issue', ['ready']),
                _gh_issue(880, 'Tracked issue', ['ready']),
                _gh_issue(881, 'Held issue', ['ready', 'on-hold:j3w1']),
                _gh_issue(882, 'Unlabeled issue', []),
            ])
            pod_payload = json.dumps({'schema': pod_reads.SCHEMA, 'objectives': [_pod_row('issue-880')]})

            def runner(args, timeout=30):
                if args[:3] == ['gh', 'issue', 'list']:
                    return 0, gh_payload, ''
                if args == ['pod', 'status', '--all', '--json']:
                    return 0, pod_payload, ''
                if args[:3] == ['orca', 'worktree', 'ps']:
                    return _worktree_reply()
                self.fail(f'Unexpected command: {args}')

            env_root = start_ready.StartReadyEnv(
                pod_objectives_dir=objectives_dir,
                run_cmd=runner,
                owner_uid=os.getuid(),
                euid=0,
            )
            selection = start_ready.select_ready_issues(env=env_root)
            self.assertEqual([item['number'] for item in selection['eligible']], [879])
            self.assertEqual([item['number'] for item in selection['excluded']], [880, 881])

            code, refused = start_ready.run_dry_run(env=env_root)
            self.assertEqual(code, 3)
            self.assertEqual(refused['code'], 'root_forbidden')

    def test_1070_watch_non_start_states_proved_empty_held_restart_unavailable_and_weekly_counters(self):
        gib = start_ready.admission.GIB
        # 1. Empty queue with proved slots, proved admission, and verified lead Run -> 'empty'.
        env_empty, _, _ = self._build_env(gh_issues=[])
        code, res = start_ready.prepare_watch_start(self.lead_run, env=env_empty, include_queue_state=True)
        self.assertEqual(code, 0)
        self.assertEqual(res['queue_state'], 'empty')
        self.assertEqual(res['eligible'], 0)

        # 2. Empty queue when memory is below floor -> 'held' (NOT 'empty').
        env_low_mem, _, _ = self._build_env(gh_issues=[], memory_reading=(8 * gib, 8 * gib))
        code, res = start_ready.prepare_watch_start(self.lead_run, env=env_low_mem, include_queue_state=True)
        self.assertEqual(code, 0)
        self.assertEqual(res['queue_state'], 'held')
        self.assertEqual(res['reason'], 'host_memory_low')

        # 3. Empty queue when memory reading is unavailable -> 'unavailable' (NOT 'empty').
        env_unavail, _, _ = self._build_env(gh_issues=[], memory_reading=None)
        code, res = start_ready.prepare_watch_start(self.lead_run, env=env_unavail, include_queue_state=True)
        self.assertEqual(code, 0)
        self.assertEqual(res['queue_state'], 'unavailable')
        self.assertEqual(res['reason'], 'memory_unreadable')

        # 4. Restart wins over ready issue -> 'restart' (NOT 'empty').
        _write_pod_log(self.objectives_dir, 'issue-897', _issue_log_entry('issue-897', 897))
        env_restart, _, _ = self._build_env(
            gh_issues=[_gh_issue(896, 'Urgent new issue', ['ready', 'priority:now'])],
            pod_objectives=[_pod_row('issue-897')],
        )
        with patch('om_resume_stopped.watch_restart_candidate', return_value=({'priority': 'now'}, None)):
            code, res = start_ready.prepare_watch_start(self.lead_run, env=env_restart, include_queue_state=True)
        self.assertEqual(code, 0)
        self.assertEqual(res['queue_state'], 'restart')

        # 5. Never-started counter increments by reason when eligible > 0, proved slots, and no start;
        #    survives restart and week boundary!
        # Week 1: 2026-12-09 12:00 CST (ISO 2026-W50)
        week1_ts = 1796788800.0
        # Week 2: 2026-12-16 12:00 CST (ISO 2026-W51)
        week2_ts = week1_ts + 7 * 86400
        env_w1, _, _ = self._build_env(
            gh_issues=[_gh_issue(910, 'Ready issue', ['ready'])],
            memory_reading=(8 * gib, 8 * gib),
            quota_snapshot=_healthy_quota_snap(now=week1_ts),
        )
        env_w1.now = week1_ts
        code, res = start_ready.prepare_watch_start(self.lead_run, env=env_w1, include_queue_state=True)
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'host_memory_low')
        self.assertEqual(res['queue_state'], 'held')

        # Cross week boundary and restart (fresh env reading persisted state_dir).
        env_w2, _, _ = self._build_env(
            gh_issues=[_gh_issue(911, 'Next week ready issue', ['ready'])],
            memory_reading=(8 * gib, 8 * gib),
            quota_snapshot=_healthy_quota_snap(now=week2_ts),
        )
        env_w2.now = week2_ts
        code2, res2 = start_ready.prepare_watch_start(self.lead_run, env=env_w2, include_queue_state=True)
        self.assertEqual(code2, 3)
        self.assertEqual(res2['code'], 'host_memory_low')

        counters = start_ready.admission.read_weekly_counters_file(
            self.state_dir / start_ready.admission.WEEKLY_COUNTERS, owner_uid=os.getuid(),
        )
        self.assertIsNotNone(counters)
        w1_key = start_ready.admission.china_iso_week(week1_ts)
        w2_key = start_ready.admission.china_iso_week(week2_ts)
        self.assertNotEqual(w1_key, w2_key)
        self.assertGreaterEqual(counters['weeks'][w1_key]['never_started']['by_reason'].get('host_memory_low', 0), 1)
        self.assertGreaterEqual(counters['weeks'][w2_key]['never_started']['by_reason'].get('host_memory_low', 0), 1)

    def test_calibrated_pressure_enforcement_recovery_and_dry_run_read_only(self):
        gib = start_ready.admission.GIB
        healthy_psi = {
            scope: {resource: {'some': 0.0, 'full': 0.0} for resource in ('memory', 'io')}
            for scope in ('host', 'workload')
        }
        high_psi = {
            'host': {'memory': {'some': 1.5, 'full': 0.0}, 'io': {'some': 0.0, 'full': 0.0}},
            'workload': {'memory': {'some': 0.0, 'full': 0.0}, 'io': {'some': 0.0, 'full': 0.0}},
        }
        mono = [100.0]
        psi_now = [high_psi]

        def make_env(mem, *, load=(30.0, 24)):
            env, _, launcher = self._build_env(load_reading=load, memory_reading=mem)
            env.pressure_reader = lambda: psi_now[0]
            env.monotonic = lambda: mono[0]
            return env, launcher

        def reset_issue_896():
            import shutil

            rec = self.state_dir / 'os' / 'issue-896.json'
            if rec.exists():
                rec.unlink()
            wt = self.worktrees_root / 'os' / 'issue-896'
            if wt.exists():
                shutil.rmtree(wt)

        # First breach observation on a new install at t=100s records pending pressure and admits (CPU load stays advisory).
        env1, launcher1 = make_env((20 * gib, 12 * gib), load=(32.0, 24))
        code1, res1 = start_ready.run_start_issue(896, env=env1)
        self.assertEqual(code1, 0, res1)
        self.assertEqual(res1['load']['load_1m'], 32.0)
        launcher1.assert_called_once()
        reset_issue_896()
        pstate_path = self.state_dir / start_ready.admission.PRESSURE_STATE
        self.assertTrue(pstate_path.exists())
        before_dry = pstate_path.read_bytes()

        # Dry-run at t=115s projects sustained pressure refusal WITHOUT writing delivery-pressure.json.
        mono[0] = 115.0
        env_dry, _ = make_env((20 * gib, 12 * gib))
        code_dry, dry_res = start_ready.run_dry_run(env=env_dry)
        self.assertEqual(code_dry, 0)
        self.assertEqual(dry_res['admission']['pressure']['code'], 'pressure_host_memory_some')
        self.assertEqual(pstate_path.read_bytes(), before_dry)

        # Live start & Watch prepare at t=115s enforce sustained pressure refusal and journal under 'pressure'.
        env2, launcher2 = make_env((20 * gib, 12 * gib))
        code2, res2 = start_ready.run_start_issue(896, env=env2)
        self.assertEqual((code2, res2['code']), (3, 'pressure_host_memory_some'))
        launcher2.assert_not_called()
        code_w, res_w = start_ready.prepare_watch_start(self.lead_run, env=env2)
        self.assertEqual((code_w, res_w['code']), (3, 'pressure_host_memory_some'))
        rows = json.loads((self.state_dir / start_ready.admission.JOURNAL).read_text())
        self.assertEqual((rows[-1]['reason'], rows[-1]['category'], rows[-1]['active']),
                         ('pressure_host_memory_some', 'pressure', True))

        # Recovery requires healthy PSI + 16 GiB host / 10 GiB slice headroom for 60s.
        psi_now[0] = healthy_psi
        mono[0] = 125.0
        env_low_rec, _ = make_env((15 * gib, 10 * gib))
        self.assertEqual(start_ready.run_start_issue(896, env=env_low_rec)[1]['code'], 'pressure_host_memory_some')

        mono[0] = 130.0
        env_rec1, _ = make_env((16 * gib, 10 * gib))
        self.assertEqual(start_ready.run_start_issue(896, env=env_rec1)[1]['code'], 'pressure_host_memory_some')

        mono[0] = 190.0
        env_rec2, launcher_rec = make_env((16 * gib, 10 * gib))
        code_rec, res_rec = start_ready.run_start_issue(896, env=env_rec2)
        self.assertEqual(code_rec, 0, res_rec)
        launcher_rec.assert_called_once()
        reset_issue_896()

        # Unsafe/corrupt pressure state fails closed and never grants a start.
        pstate_path.chmod(0o644)
        env_bad, launcher_bad = make_env((20 * gib, 12 * gib))
        code_bad, res_bad = start_ready.run_start_issue(896, env=env_bad)
        self.assertEqual((code_bad, res_bad['code']), (3, 'pressure_state_unreadable'))
        launcher_bad.assert_not_called()

    def test_a5_10_unresolved_priority_or_dependency_proof_returns_unavailable_never_empty_or_never_started(self):
        ts = 1_796_788_800.0
        # 1. Ready issue bearing both priority:now and priority:next -> unknown priority -> unavailable (NEVER empty!), 0 never-started.
        conflicting = _gh_issue(930, 'Conflicting priority labels', ['ready', 'priority:now', 'priority:next'])
        env_prio, _, _ = self._build_env(gh_issues=[conflicting], quota_snapshot=_healthy_quota_snap(now=ts))
        env_prio.now = ts
        code, res = start_ready.prepare_watch_start(self.lead_run, env=env_prio, include_queue_state=True)
        self.assertEqual(code, 0)
        self.assertEqual(res['state'], 'none')
        self.assertEqual(res['queue_state'], 'unavailable')
        self.assertEqual(res['reason'], 'priority_unavailable')

        counters = start_ready.admission.read_weekly_counters_file(
            self.state_dir / start_ready.admission.WEEKLY_COUNTERS, owner_uid=os.getuid(),
        )
        self.assertIsNotNone(counters)
        wk = start_ready.admission.china_iso_week(ts)
        self.assertEqual(counters['weeks'][wk]['never_started']['total'], 0)
        self.assertGreaterEqual(counters['weeks'][wk]['gaps'], 1)

        # 2. Missing dependency proof (truncated blockedBy) -> unavailable (NEVER empty!).
        bad_deps = _gh_issue(931, 'Truncated deps', ['ready'])
        bad_deps['blockedBy'] = {'totalCount': 2, 'nodes': []}
        env_deps, _, _ = self._build_env(gh_issues=[bad_deps], quota_snapshot=_healthy_quota_snap(now=ts + 60))
        env_deps.now = ts + 60
        code_d, res_d = start_ready.prepare_watch_start(self.lead_run, env=env_deps, include_queue_state=True)
        self.assertEqual(code_d, 0)
        self.assertEqual(res_d['queue_state'], 'unavailable')
        after = start_ready.admission.read_weekly_counters_file(
            self.state_dir / start_ready.admission.WEEKLY_COUNTERS, owner_uid=os.getuid(),
        )
        self.assertEqual(after['weeks'][wk]['gaps'], counters['weeks'][wk]['gaps'] + 1)
        self.assertEqual(after['weeks'][wk]['never_started']['total'], 0)

        # 3. Unreadable blocker state -> unavailable (NEVER empty!), while a closed blocker is eligible.
        bad_state = _gh_issue(932, 'Unreadable blocker state', ['ready'])
        bad_state['blockedBy'] = {'totalCount': 1, 'nodes': [{'number': 500, 'state': 'UNKNOWN'}]}
        env_inst, _, _ = self._build_env(gh_issues=[bad_state], quota_snapshot=_healthy_quota_snap(now=ts + 120))
        env_inst.now = ts + 120
        code_i, res_i = start_ready.prepare_watch_start(self.lead_run, env=env_inst, include_queue_state=True)
        self.assertEqual(code_i, 0)
        self.assertEqual(res_i['queue_state'], 'unavailable')

        closed_dep = _gh_issue(934, 'Closed dep is eligible', ['ready'])
        closed_dep['blockedBy'] = {'totalCount': 1, 'nodes': [{'number': 500, 'state': 'CLOSED'}]}
        env_ok, _, _ = self._build_env(gh_issues=[closed_dep], quota_snapshot=_healthy_quota_snap(now=ts + 120))
        self.assertEqual([item['number'] for item in start_ready.select_ready_issues(env=env_ok)['eligible']], [934])

    def test_a5_11_pod_implement_held_classifies_as_held_without_weekly_gap(self):
        ts = 1_796_788_800.0
        self.assertEqual(start_ready._classify_refusal_non_start('pod_implement_held'), 'held')
        self.assertEqual(start_ready._classify_refusal_non_start('pod_role_held'), 'held')

        held_cfg = _pod_config(role_holds=[{'role': 'implement', 'owner': 'j3w1', 'reason': 'freeze'}])
        env_held, _, _ = self._build_env(
            gh_issues=[_gh_issue(933, 'Ready under implement hold', ['ready'])],
            pod_config=held_cfg,
            quota_snapshot=_healthy_quota_snap(now=ts),
        )
        env_held.now = ts
        code, res = start_ready.prepare_watch_start(self.lead_run, env=env_held, include_queue_state=True)
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'pod_implement_held')
        self.assertEqual(res['queue_state'], 'held')

        counters = start_ready.admission.read_weekly_counters_file(
            self.state_dir / start_ready.admission.WEEKLY_COUNTERS, owner_uid=os.getuid(),
        )
        wk = start_ready.admission.china_iso_week(ts)
        self.assertEqual(counters['weeks'][wk]['gaps'], 0)
        self.assertEqual(counters['weeks'][wk]['never_started']['by_reason'].get('pod_implement_held'), 1)

    def test_a5_13_never_started_counts_from_filtered_offer_and_prep_or_submit_failures_once_per_sweep(self):
        import om_coordinator_launch as launch
        import om_roles_thin as roles

        ts = 1_796_788_800.0
        wk = start_ready.admission.china_iso_week(ts)
        counters_path = self.state_dir / start_ready.admission.WEEKLY_COUNTERS

        # 1. Ready issue excluded by an existing task worktree must count ZERO never-started.
        existing_wt = self.worktrees_root / 'os' / 'issue-940'
        existing_wt.mkdir(parents=True, exist_ok=True)
        env_ex, _, _ = self._build_env(
            gh_issues=[_gh_issue(940, 'Already has worktree', ['ready'])],
            quota_snapshot=_healthy_quota_snap(now=ts),
        )
        env_ex.now = ts
        code_ex, res_ex = start_ready.prepare_watch_start(self.lead_run, env=env_ex, include_queue_state=True)
        self.assertEqual((code_ex, res_ex['state'], res_ex['queue_state']), (0, 'none', 'empty'))
        c1 = start_ready.admission.read_weekly_counters_file(counters_path, owner_uid=os.getuid())
        self.assertEqual(c1['weeks'][wk]['never_started']['total'], 0)
        self.assertEqual(c1['weeks'][wk]['passes'], 1)

        # 2. Eligible issue that fails worktree creation AFTER reservation must count ONCE as worktree_add_failed!
        env_wt_fail, _, _ = self._build_env(
            gh_issues=[_gh_issue(941, 'Worktree add fails', ['ready'])],
            quota_snapshot=_healthy_quota_snap(now=ts + 60),
        )
        env_wt_fail.now = ts + 60
        with patch.object(start_ready, '_add_watch_worktree', side_effect=OSError('git worktree add failed')):
            code_wf, res_wf = start_ready.prepare_watch_start(self.lead_run, env=env_wt_fail, include_queue_state=True)
        self.assertEqual((code_wf, res_wf['code']), (3, 'worktree_add_failed'))
        c2 = start_ready.admission.read_weekly_counters_file(counters_path, owner_uid=os.getuid())
        self.assertEqual(c2['weeks'][wk]['never_started']['total'], 1)
        self.assertEqual(c2['weeks'][wk]['never_started']['by_reason'].get('worktree_add_failed'), 1)
        self.assertEqual(c2['weeks'][wk]['passes'], 2)

        # 3. Successful prepare + failed submit_watch_start counts 1 pass and 1 never-started for that sweep!
        wt_942 = self.worktrees_root / 'os' / 'issue-942'
        binding = {
            'handle': 'term_prep942', 'incarnationId': 'inc-942', 'ptyId': 'pty-942',
            'worktreeId': 'wt-942', 'worktreePath': str(wt_942), 'tabId': 'tab-942', 'leafId': 'leaf-942',
        }
        shown = {**binding, 'executionHostId': 'local', 'connected': True, 'orphaned': False, 'agentIdentity': 'antigravity'}
        route = {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'}
        placement = ['inst-942', None, None]
        receipt = {'placement': placement, 'tier': 'standard', 'route': route}
        digest = start_ready.watch_receipt_digest(receipt)

        def fake_add_wt(_slug, path, **_kw):
            path.mkdir(parents=True, exist_ok=True)

        env_sub, _, _ = self._build_env(
            gh_issues=[_gh_issue(942, 'Submit fails', ['ready'])],
            quota_snapshot=_healthy_quota_snap(now=ts + 120),
            launcher_return={'ok': True, 'terminal': binding, 'route': route},
        )
        env_sub.now = ts + 120
        with patch.object(start_ready, '_add_watch_worktree', side_effect=fake_add_wt):
            code_p, res_p = start_ready.prepare_watch_start(self.lead_run, env=env_sub, include_queue_state=True)
        self.assertEqual((code_p, res_p['state']), (0, 'prepared'))
        c3_prep = start_ready.admission.read_weekly_counters_file(counters_path, owner_uid=os.getuid())
        self.assertEqual(c3_prep['weeks'][wk]['passes'], 2)
        self.assertEqual(c3_prep['weeks'][wk]['never_started']['total'], 1)

        def fake_submit_orca(_native, *argv, timeout=None):
            if argv[:2] == ('terminal', 'show'):
                return {'terminal': shown}
            if argv[:2] == ('worktree', 'ps'):
                return {'worktrees': [{'worktreeId': 'wt-942', 'worktreeInstanceId': 'inst-942', 'path': str(wt_942)}]}
            raise AssertionError(argv)

        with patch.object(launch, 'coordinator_status_path'), \
                patch.object(roles, 'read_status_file', return_value=receipt), \
                patch.object(launch, 'analyst_workspace', return_value=({}, placement)), \
                patch.object(launch, '_local_call', side_effect=fake_submit_orca), \
                patch.object(launch, '_send_coordinator_prompt', return_value=(False, 'prompt_not_taken')):
            res_sub = start_ready.submit_watch_start(942, self.lead_run, binding, digest, env=env_sub)
        self.assertEqual(res_sub, {'ok': False, 'code': 'prompt_not_taken'})
        c3_after = start_ready.admission.read_weekly_counters_file(counters_path, owner_uid=os.getuid())
        self.assertEqual(c3_after['weeks'][wk]['passes'], 3)
        self.assertEqual(c3_after['weeks'][wk]['never_started']['total'], 2)
        self.assertEqual(c3_after['weeks'][wk]['never_started']['by_reason'].get('prompt_not_taken'), 1)

    def test_a7_9_watch_start_finalizes_once_on_host_receipt_and_context_failures_before_submit(self):
        import om_coordinator_launch as launch
        import om_monitor as monitor
        import om_roles_thin as roles

        ts = 1_796_788_800.0
        wk = start_ready.admission.china_iso_week(ts)
        counters_path = self.state_dir / start_ready.admission.WEEKLY_COUNTERS
        route = {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'}

        store = MagicMock()
        store.state.return_value = {'setup': True, 'mode': 'normal', 'epoch': 8}
        store.foreign.return_value = False
        watch = monitor.Monitor(store=store)

        def make_binding(num):
            wt = self.worktrees_root / 'os' / f'issue-{num}'
            return wt, {
                'handle': f'term_prep{num}', 'incarnationId': f'inc-{num}', 'ptyId': f'pty-{num}',
                'worktreeId': f'wt-{num}', 'worktreePath': str(wt),
                'tabId': f'tab-{num}', 'leafId': f'leaf-{num}',
            }

        def make_owner_unit(env, submit_fn=None):
            def owner_unit(code, lead_run, *args, timeout):
                self.assertEqual(code, monitor.WATCH_READY_START_CODE)
                self.assertEqual(lead_run, self.lead_run)
                if not args:
                    return start_ready.prepare_watch_start(lead_run, env=env)[1]
                if len(args) == 3 and args[0] == '--fail':
                    return start_ready.record_watch_start_failure(int(args[1]), lead_run, args[2], env=env)
                if submit_fn is not None:
                    return submit_fn(int(args[0]), lead_run, json.loads(args[1]), args[2])
                return start_ready.submit_watch_start(int(args[0]), lead_run, json.loads(args[1]), args[2], env=env)

            return owner_unit

        # 1. Host receipt_missing between real prepare_watch_start and submit MUST record 1 pass + 1 never-started!
        wt_945, bind_945 = make_binding(945)
        env1, _, _ = self._build_env(
            gh_issues=[_gh_issue(945, 'Receipt missing', ['ready'])],
            quota_snapshot=_healthy_quota_snap(now=ts),
            launcher_return={'ok': True, 'terminal': bind_945, 'route': route},
        )
        env1.now = ts
        with patch.object(monitor.c, 'HOME', self.root), \
                patch.object(start_ready, '_add_watch_worktree', side_effect=lambda _s, p, **_: p.mkdir(parents=True, exist_ok=True)), \
                patch.object(start_ready, 'watch_lead_worktree', return_value=str(self.worktrees_root / 'os' / 'lead')), \
                patch.object(watch, '_dev_os_lead_run', return_value=self.lead_run), \
                patch.object(watch, '_watch_ready_unit', side_effect=make_owner_unit(env1)), \
                patch.object(launch, '_verify_coordinator_replacement', return_value=(None, 'receipt_missing')):
            res1 = watch._watch_start_ready(8)
        self.assertEqual(res1, {'ok': False, 'code': 'receipt_missing', 'issue': 945})
        c1 = start_ready.admission.read_weekly_counters_file(counters_path, owner_uid=os.getuid())
        self.assertIsNotNone(c1)
        self.assertEqual(c1['weeks'][wk]['passes'], 1)
        self.assertEqual(c1['weeks'][wk]['never_started']['total'], 1)
        self.assertEqual(c1['weeks'][wk]['never_started']['by_reason'].get('receipt_missing'), 1)
        self.assertEqual(c1['weeks'][wk]['gaps'], 1)

        # 2. Context change (watch_start_context_changed) between prepare and submit MUST record +1 pass + 1 never-started!
        wt_946, bind_946 = make_binding(946)
        env2, _, _ = self._build_env(
            gh_issues=[_gh_issue(946, 'Context changed', ['ready'])],
            quota_snapshot=_healthy_quota_snap(now=ts + 60),
            launcher_return={'ok': True, 'terminal': bind_946, 'route': route},
        )
        env2.now = ts + 60
        receipt_946 = {'placement': ['inst-946', None, None], 'tier': 'standard', 'route': route}
        with patch.object(monitor.c, 'HOME', self.root), \
                patch.object(start_ready, '_add_watch_worktree', side_effect=lambda _s, p, **_: p.mkdir(parents=True, exist_ok=True)), \
                patch.object(start_ready, 'watch_lead_worktree', return_value=str(self.worktrees_root / 'os' / 'lead')), \
                patch.object(watch, '_dev_os_lead_run', side_effect=[self.lead_run, 'run_changed999']), \
                patch.object(watch, '_watch_ready_unit', side_effect=make_owner_unit(env2)), \
                patch.object(launch, '_verify_coordinator_replacement', return_value=(receipt_946, None)):
            res2 = watch._watch_start_ready(8)
        self.assertEqual(res2, {'ok': False, 'code': 'watch_start_context_changed', 'issue': 946})
        c2 = start_ready.admission.read_weekly_counters_file(counters_path, owner_uid=os.getuid())
        self.assertEqual(c2['weeks'][wk]['passes'], 2)
        self.assertEqual(c2['weeks'][wk]['never_started']['total'], 2)
        self.assertEqual(c2['weeks'][wk]['never_started']['by_reason'].get('watch_start_context_changed'), 1)

        # 3. Full prepare -> host receipt -> submit success MUST record exactly +1 pass and 0 additional never-started!
        wt_947, bind_947 = make_binding(947)
        shown_947 = {**bind_947, 'executionHostId': 'local', 'connected': True, 'orphaned': False, 'agentIdentity': 'antigravity'}
        placement_947 = ['inst-947', None, None]
        receipt_947 = {'placement': placement_947, 'tier': 'standard', 'route': route}
        env3, _, _ = self._build_env(
            gh_issues=[_gh_issue(947, 'Starts cleanly', ['ready'])],
            quota_snapshot=_healthy_quota_snap(now=ts + 120),
            launcher_return={'ok': True, 'terminal': bind_947, 'route': route},
        )
        env3.now = ts + 120

        def fake_submit_orca(_native, *argv, timeout=None):
            if argv[:2] == ('terminal', 'show'):
                return {'terminal': shown_947}
            if argv[:2] == ('worktree', 'ps'):
                return {'worktrees': [{'worktreeId': 'wt-947', 'worktreeInstanceId': 'inst-947', 'path': str(wt_947)}]}
            raise AssertionError(argv)

        with patch.object(monitor.c, 'HOME', self.root), \
                patch.object(start_ready, '_add_watch_worktree', side_effect=lambda _s, p, **_: p.mkdir(parents=True, exist_ok=True)), \
                patch.object(start_ready, 'watch_lead_worktree', return_value=str(self.worktrees_root / 'os' / 'lead')), \
                patch.object(watch, '_dev_os_lead_run', return_value=self.lead_run), \
                patch.object(watch, '_watch_ready_unit', side_effect=make_owner_unit(env3)), \
                patch.object(launch, '_verify_coordinator_replacement', return_value=(receipt_947, None)), \
                patch.object(launch, 'coordinator_status_path'), \
                patch.object(roles, 'read_status_file', return_value=receipt_947), \
                patch.object(launch, 'analyst_workspace', return_value=({}, placement_947)), \
                patch.object(launch, '_local_call', side_effect=fake_submit_orca), \
                patch.object(launch, '_send_coordinator_prompt', return_value=(True, None)):
            res3 = watch._watch_start_ready(8)
        self.assertEqual(res3, {'ok': True, 'issue': 947, 'state': 'started'})
        c3 = start_ready.admission.read_weekly_counters_file(counters_path, owner_uid=os.getuid())
        self.assertEqual(c3['weeks'][wk]['passes'], 3)
        self.assertEqual(c3['weeks'][wk]['never_started']['total'], 2)

        # 4. Real WATCH_READY_START_CODE dispatches `--fail` to record_watch_start_failure cleanly.
        import contextlib
        import io
        import sys

        buf = io.StringIO()
        code_obj = compile(monitor.WATCH_READY_START_CODE, '<WATCH_READY_START_CODE>', 'exec')
        with patch.object(sys, 'argv', ['-c', str(pathlib.Path(start_ready.__file__).parent),
                                        self.lead_run, '--fail', '948', 'receipt_missing']), \
                patch.object(start_ready, 'record_watch_start_failure',
                             return_value={'ok': True, 'issue': 948, 'recorded': 'receipt_missing'}) as rec_fail, \
                contextlib.redirect_stdout(buf):
            exec(code_obj, {})
        rec_fail.assert_called_once_with(948, self.lead_run, 'receipt_missing')
        self.assertEqual(json.loads(buf.getvalue()), {'ok': True, 'issue': 948, 'recorded': 'receipt_missing'})

    def test_a1_3_overlap_git_unavailable_propagates_to_unresolved_never_proved_empty(self):
        ts = 1_796_788_800.0
        issue_fresh = _gh_issue(960, 'Fresh with touches', ['ready'])
        issue_fresh['body'] = 'Touches: kit/lib/om_monitor.py\n'

        # 1. Fresh ready issue when open_task_paths raises git failure -> unavailable / overlap_check_unavailable.
        env_fresh, _, _ = self._build_env(
            gh_issues=[issue_fresh], quota_snapshot=_healthy_quota_snap(now=ts),
        )
        env_fresh.now = ts
        with patch('om_work_overlap.open_task_paths', side_effect=OSError('git worktree list failed')):
            code_p, res_p = start_ready.prepare_watch_start(self.lead_run, env=env_fresh, include_queue_state=True)
        self.assertEqual((code_p, res_p['state'], res_p['queue_state']), (0, 'none', 'unavailable'))
        self.assertEqual(res_p['reason'], 'overlap_check_unavailable')

        # 2. Prepared offer with valid Touches when open_task_paths fails -> also unavailable (never empty)!
        path = self._write_record(960, state='unknown')
        record = json.loads(path.read_text())
        binding = {
            'handle': record['terminal_handle'], 'incarnationId': record['incarnation_id'],
            'worktreeId': 'wid_960', 'worktreePath': record['worktree'], 'tabId': 'tab_960',
            'leafId': 'leaf_960', 'ptyId': 'pty_960',
        }
        live = dict(binding, executionHostId='local', connected=True, orphaned=False, agentIdentity='codex')
        path.write_text(json.dumps(dict(record, source='watch', prepared=True, terminal=binding)))
        env_prep, _, _ = self._build_env(
            gh_issues=[issue_fresh], live_terminals=[live], quota_snapshot=_healthy_quota_snap(now=ts + 60),
        )
        env_prep.now = ts + 60
        with patch('om_work_overlap.open_task_paths', side_effect=ValueError('git status failed')):
            code_pp, res_pp = start_ready.prepare_watch_start(self.lead_run, env=env_prep, include_queue_state=True)
        self.assertEqual((code_pp, res_pp['state'], res_pp['queue_state']), (0, 'none', 'unavailable'))
        self.assertEqual(res_pp['reason'], 'overlap_check_unavailable')

    def test_a1_4_prepared_pane_paused_route_or_conflicting_priority_never_reports_proved_empty(self):
        ts = 1_796_788_800.0
        sol_route = {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'medium'}
        path = self._write_record(961, state='unknown')
        record = json.loads(path.read_text())
        pathlib.Path(record['worktree']).mkdir(parents=True, exist_ok=True)
        binding = {
            'handle': record['terminal_handle'], 'incarnationId': record['incarnation_id'],
            'worktreeId': 'wid_961', 'worktreePath': record['worktree'], 'tabId': 'tab_961',
            'leafId': 'leaf_961', 'ptyId': 'pty_961',
        }
        live = dict(binding, executionHostId='local', connected=True, orphaned=False, agentIdentity='codex')
        path.write_text(json.dumps(dict(record, source='watch', prepared=True, terminal=binding, route=sol_route)))

        # 1. Live prepared Codex pane when Codex is paused -> queue_state='held', NEVER 'empty'!
        paused_cfg = _pod_config(paused=['codex'])
        env_held, _, _ = self._build_env(
            gh_issues=[_gh_issue(961, 'Prepared Sol pane under pause', ['ready'])],
            live_terminals=[live],
            pod_config=paused_cfg,
            quota_snapshot=_healthy_quota_snap(now=ts),
        )
        env_held.now = ts
        code_h, res_h = start_ready.prepare_watch_start(self.lead_run, env=env_held, include_queue_state=True)
        self.assertEqual((code_h, res_h['state'], res_h['queue_state']), (0, 'none', 'held'))
        self.assertEqual(res_h['reason'], 'prepared_route_held')

        # 1b. Regression for a1.3: a Watch start prepared when Astra Medium was Complex (tier='complex')
        #     enforces retired-Complex Pod enablement & quota checks and declares Complex in its prompt.
        astra_med = {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'medium'}
        disabled_cfg = dict(_pod_config(), enabled=['antigravity/gemini-4-neon/high', 'codex/gpt-6.3-astra/high'])
        env_dis, _, _ = self._build_env(pod_config=disabled_cfg, quota_snapshot=_healthy_quota_snap(now=ts))
        env_dis.now = ts
        with self.assertRaises(start_ready.StartReadyRefused) as ctx_dis:
            start_ready._check_prepared_route(env_dis, astra_med, disabled_cfg, reserved_tier='complex')
        self.assertEqual(ctx_dis.exception.code, 'prepared_route_held')

        enabled_cfg = dict(_pod_config(), enabled=['codex/gpt-6.3-astra/medium'])
        empty_codex = _healthy_quota_snap(now=ts, codex_used=100.0)
        empty_codex['pools']['codex']['extra_usage'] = {'enabled': False, 'unlimited': False, 'balance': 0.0}
        env_empty, _, _ = self._build_env(pod_config=enabled_cfg, quota_snapshot=empty_codex)
        env_empty.now = ts
        with self.assertRaises(start_ready.StartReadyRefused) as ctx_empty:
            start_ready._check_prepared_route(env_empty, astra_med, enabled_cfg, reserved_tier='complex')
        self.assertEqual(ctx_empty.exception.code, 'prepared_route_held')

        import om_coordinator_launch as launch
        self.assertIn('Coordinator launch tier: complex.', launch._coordinator_start_prompt(961, astra_med, tier='complex'))
        self.assertIn('Coordinator launch tier: standard.', launch._coordinator_start_prompt(961, astra_med))

        # 2. Live prepared pane whose issue has conflicting priority labels -> queue_state='unavailable', NEVER 'empty'!
        env_pri, _, _ = self._build_env(
            gh_issues=[_gh_issue(961, 'Prepared pane conflicting priority', ['ready', 'priority:now', 'priority:later'])],
            live_terminals=[live],
            quota_snapshot=_healthy_quota_snap(now=ts + 60),
        )
        env_pri.now = ts + 60
        code_u, res_u = start_ready.prepare_watch_start(self.lead_run, env=env_pri, include_queue_state=True)
        self.assertEqual((code_u, res_u['state'], res_u['queue_state']), (0, 'none', 'unavailable'))
        self.assertEqual(res_u['reason'], 'priority_unavailable')

    def test_held_start_lock_dates_prepare_submit_and_finalization_without_launch(self):
        import om_monitor as monitor

        env, _, launcher = self._build_env()
        env.now = 1_797_177_610.0
        binding = dict(handle='term_left', incarnationId='inc', worktreeId='wid',
                       worktreePath=str(self.worktrees_root / 'os' / 'issue-896'),
                       tabId='tab', leafId='leaf', ptyId='pty')
        with (start_ready._start_ready_lock(env),
              patch.object(start_ready, 'StartReadyEnv', return_value=env),
              patch.object(start_ready.c, 'uidgid', return_value=(self.uid, self.uid))):
            for args, code in (([], 'start_ready_busy'),
                               (['896', json.dumps(binding), 'unused'], 'watch_launch_unconfirmed'),
                               (['--fail', '896', 'receipt_missing'], 'watch_launch_unconfirmed')):
                argv = ['-c', str(ROOT / 'kit/lib'), self.lead_run, *args]
                with (self.subTest(args=args), patch.object(monitor.sys, 'argv', argv),
                      patch.object(monitor.sys, 'path', list(monitor.sys.path)), patch('builtins.print') as printed):
                    exec(monitor.WATCH_READY_START_CODE, {})
                    reply = json.loads(printed.call_args.args[0])
                    self.assertEqual((reply['ok'], reply['code']), (False, code))
                    self.assertEqual(reply.get('weekly_error_at'), env.now)
                    self.assertFalse(reply['weekly_recorded'])
                    self.assertEqual(reply['weekly_error'], 'start_ready_busy')
        launcher.assert_not_called()
        self.assertFalse((self.state_dir / start_ready.admission.WEEKLY_COUNTERS).exists())

    def test_window_replies_keep_weekly_error_time_before_prepare_or_submit_can_enter(self):
        import om_monitor as monitor

        env, _, launcher = self._build_env()
        env.now = 1_797_177_610.0
        with patch.object(start_ready, '_freeze_snapshot', return_value={'coordinators': []}):
            self.assertEqual(start_ready._window_command(env, '--freeze-window', 'night'), 0)
        binding = dict(handle='term_left', incarnationId='inc', worktreeId='wid',
                       worktreePath=str(self.worktrees_root / 'os' / 'issue-896'),
                       tabId='tab', leafId='leaf', ptyId='pty')
        read = start_ready.admission._read_private_json
        write = start_ready._write_state_json

        def fail_flag(name, **kwargs):
            if name == start_ready._WINDOW_FLAG and refusal == 'window_unreadable':
                raise OSError('window read')
            return read(name, **kwargs)

        def fail_weekly(fd, name, data):
            if name == start_ready.admission.WEEKLY_COUNTERS:
                raise OSError('full')
            return write(fd, name, data)

        for refusal in ('window_frozen', 'window_unreadable'):
            for args in ([], ['896', json.dumps(binding), 'unused']):
                for stage in ('read_weekly_counters', 'record_weekly_pass', 'write'):
                    with self.subTest(refusal=refusal, submit=bool(args), stage=stage), contextlib.ExitStack() as stack:
                        stack.enter_context(patch.object(start_ready.admission, '_read_private_json', side_effect=fail_flag))
                        if stage == 'write':
                            stack.enter_context(patch.object(start_ready, '_write_state_json', side_effect=fail_weekly))
                        else:
                            stack.enter_context(patch.object(start_ready.admission, stage, side_effect=OSError(stage)))
                        stack.enter_context(patch.object(start_ready, 'StartReadyEnv', return_value=env))
                        stack.enter_context(patch.object(start_ready.c, 'uidgid', return_value=(self.uid, self.uid)))
                        argv = ['-c', str(ROOT / 'kit/lib'), self.lead_run, *args]
                        stack.enter_context(patch.object(monitor.sys, 'argv', argv))
                        stack.enter_context(patch.object(monitor.sys, 'path', list(monitor.sys.path)))
                        printed = stack.enter_context(patch('builtins.print'))
                        exec(monitor.WATCH_READY_START_CODE, {})
                        wire = json.loads(printed.call_args.args[0])
                        self.assertEqual((wire['ok'], wire['code']), (False, refusal))
                        self.assertEqual(wire.get('weekly_error_at'), env.now)
                        self.assertEqual(wire['weekly_error'], 'OSError')
                        self.assertFalse(wire['weekly_recorded'])
        launcher.assert_not_called()

    def test_owner_weekly_failure_time_survives_prepare_refusal_finalize_and_submit(self):
        import om_monitor as monitor

        monday = 1_797_177_610.0
        path = self.worktrees_root / 'os' / 'issue-896'
        tab = dict(handle='term_left', connected=False, orphaned=False, executionHostId='local',
                   worktreePath=str(path), worktreeId=None, incarnationId=None, agentIdentity=None)
        env, _, launcher = self._build_env(live_terminals=[tab], quota_snapshot=_healthy_quota_snap(now=monday))
        env.now = monday
        write = start_ready._write_state_json

        def full(fd, name, data):
            if name == start_ready.admission.WEEKLY_COUNTERS:
                raise OSError('full')
            return write(fd, name, data)

        binding = dict(handle='term_left', incarnationId='inc', worktreeId='wid', worktreePath=str(path),
                       tabId='tab', leafId='leaf', ptyId='pty')
        with patch.object(start_ready, '_write_state_json', side_effect=full):
            refused = start_ready.prepare_watch_start(self.lead_run, env=env)[1]
            self.assertEqual(refused['code'], 'coordinator_tabs_unseen')
            empty = start_ready.prepare_watch_start(self.lead_run, env=env, skip=['issue-896'])[1]
            self.assertEqual(empty['state'], 'none')
            finalized = start_ready.record_watch_start_failure(896, self.lead_run, 'receipt_missing', env=env)
            submit = start_ready.submit_watch_start(896, self.lead_run, binding, 'unused', env=env)
            with patch.object(start_ready, '_read_state_records', side_effect=OSError('no records')):
                interrupted = start_ready.submit_watch_start(896, self.lead_run, binding, 'unused', env=env)
        launcher.assert_not_called()
        for reply in (refused, empty, finalized, submit, interrupted):
            with self.subTest(reply=reply):
                self.assertEqual(reply['weekly_error'], 'OSError')
                self.assertEqual(reply.get('weekly_error_at'), monday)
        with (patch.object(start_ready, 'prepare_watch_start', return_value=(3, refused)),
              patch.object(monitor.sys, 'argv', ['-c', str(ROOT / 'kit/lib'), self.lead_run]),
              patch.object(monitor.sys, 'path', list(monitor.sys.path)), patch('builtins.print') as printed):
            exec(monitor.WATCH_READY_START_CODE, {})
        wire = printed.call_args.args[0].encode()
        native = MagicMock()
        native.call.return_value = (0, wire, b'')
        with (patch.object(monitor.c, 'HOME', self.root), patch('om_admin_fam_pod.pod_state_env', return_value={}),
              patch('om_pod_reads.pod_objectives_home', return_value=pathlib.Path('/home/test/pod'))):
            parsed = monitor.Monitor(store=MagicMock())._watch_ready_unit(
                monitor.WATCH_READY_START_CODE, self.lead_run, timeout=30, native=native)
        self.assertEqual(parsed['weekly_error_at'], monday)
        self.assertEqual(parsed['unseen'], refused['unseen'])

    def test_a1_9_weekly_counter_write_oserror_surfaced_without_faking_ok_or_replaying_submit(self):
        import om_coordinator_launch as launch
        import om_roles_thin as roles

        ts = 1_796_788_800.0
        real_write = start_ready._write_state_json

        def fail_weekly_only(dir_fd, name, payload):
            if name == start_ready.admission.WEEKLY_COUNTERS:
                raise OSError('disk full on weekly counters')
            return real_write(dir_fd, name, payload)

        # 1. record_watch_start_failure MUST return ok=False (not fake ok=True!) when weekly write fails.
        env_fail, _, _ = self._build_env(
            gh_issues=[_gh_issue(964, 'Fail write', ['ready'])],
            quota_snapshot=_healthy_quota_snap(now=ts),
        )
        env_fail.now = ts
        with patch.object(start_ready, '_write_state_json', side_effect=fail_weekly_only):
            res_f = start_ready.record_watch_start_failure(964, self.lead_run, 'receipt_missing', env=env_fail)
        self.assertFalse(res_f['ok'])
        self.assertEqual(res_f['code'], 'weekly_counters_write_failed')
        self.assertEqual(res_f['weekly_error'], 'OSError')

        # 2. submit_watch_start after real launch succeeds MUST still return ok=True/state='started'
        #    while surfacing weekly_recorded=False and weekly_error='OSError'!
        wt_965 = self.worktrees_root / 'os' / 'issue-965'
        binding = {
            'handle': 'term_prep965', 'incarnationId': 'inc-965', 'ptyId': 'pty-965',
            'worktreeId': 'wt-965', 'worktreePath': str(wt_965), 'tabId': 'tab-965', 'leafId': 'leaf-965',
        }
        shown = {**binding, 'executionHostId': 'local', 'connected': True, 'orphaned': False, 'agentIdentity': 'antigravity'}
        route = {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'}
        placement = ['inst-965', None, None]
        receipt = {'placement': placement, 'tier': 'standard', 'route': route}
        digest = start_ready.watch_receipt_digest(receipt)
        env_sub, _, _ = self._build_env(
            gh_issues=[_gh_issue(965, 'Submit weekly write fails', ['ready'])],
            quota_snapshot=_healthy_quota_snap(now=ts + 60),
            launcher_return={'ok': True, 'terminal': binding, 'route': route},
        )
        env_sub.now = ts + 60
        with patch.object(start_ready, '_add_watch_worktree', side_effect=lambda _s, p, **_: p.mkdir(parents=True, exist_ok=True)):
            code_p, res_p = start_ready.prepare_watch_start(self.lead_run, env=env_sub, include_queue_state=True)
        self.assertEqual((code_p, res_p['state']), (0, 'prepared'))

        def fake_orca(_native, *argv, timeout=None):
            if argv[:2] == ('terminal', 'show'):
                return {'terminal': shown}
            if argv[:2] == ('worktree', 'ps'):
                return {'worktrees': [{'worktreeId': 'wt-965', 'worktreeInstanceId': 'inst-965', 'path': str(wt_965)}]}
            raise AssertionError(argv)

        with patch.object(launch, 'coordinator_status_path'), \
                patch.object(roles, 'read_status_file', return_value=receipt), \
                patch.object(launch, 'analyst_workspace', return_value=({}, placement)), \
                patch.object(launch, '_local_call', side_effect=fake_orca), \
                patch.object(launch, '_send_coordinator_prompt', return_value=(True, None)), \
                patch.object(start_ready, '_write_state_json', side_effect=fail_weekly_only):
            res_s = start_ready.submit_watch_start(965, self.lead_run, binding, digest, env=env_sub)
        self.assertTrue(res_s['ok'])
        self.assertEqual(res_s['state'], 'started')
        self.assertFalse(res_s.get('weekly_recorded'))
        self.assertEqual(res_s.get('weekly_error'), 'OSError')

    def test_a1_10_refusal_journal_retains_active_row_across_conflicting_priority_blip(self):
        ts = 1_796_788_800.0
        wk = start_ready.admission.china_iso_week(ts)
        low_mem = (10 * 1024**3, None)

        # Pass 1 (t=0): #966 ready, refused by host_memory_low -> opens active refusal row.
        env1, _, _ = self._build_env(
            gh_issues=[_gh_issue(966, 'Ready 966', ['ready'])],
            quota_snapshot=_healthy_quota_snap(now=ts),
            memory_reading=low_mem,
        )
        env1.now = ts
        code1, res1 = start_ready.prepare_watch_start(self.lead_run, env=env1, include_queue_state=True)
        self.assertEqual((code1, res1['code']), (3, 'host_memory_low'))

        # Pass 2 (t+60): #966 temporarily has conflicting priority labels -> unresolved, NOT proved absent!
        # Must NOT close the active #966 refusal journal row, and must NOT increment never_started.
        env2, _, _ = self._build_env(
            gh_issues=[_gh_issue(966, 'Ready 966', ['ready', 'priority:now', 'priority:later'])],
            quota_snapshot=_healthy_quota_snap(now=ts + 60),
            memory_reading=low_mem,
        )
        env2.now = ts + 60
        code2, res2 = start_ready.prepare_watch_start(self.lead_run, env=env2, include_queue_state=True)
        self.assertEqual((code2, res2['state'], res2['queue_state']), (0, 'none', 'held'))
        j2 = json.loads((self.state_dir / start_ready.admission.JOURNAL).read_text())
        self.assertEqual(len(j2), 1)
        self.assertTrue(j2[0]['active'], 'Active refusal row must remain open across unresolved priority blip')

        # Pass 3 (t+120): #966 priority fixed, still memory-held -> same continuous row with blocked_seconds == 120.0!
        env3, _, _ = self._build_env(
            gh_issues=[_gh_issue(966, 'Ready 966', ['ready'])],
            quota_snapshot=_healthy_quota_snap(now=ts + 120),
            memory_reading=low_mem,
        )
        env3.now = ts + 120
        code3, res3 = start_ready.prepare_watch_start(self.lead_run, env=env3, include_queue_state=True)
        self.assertEqual((code3, res3['code']), (3, 'host_memory_low'))
        j3 = json.loads((self.state_dir / start_ready.admission.JOURNAL).read_text())
        self.assertEqual(len(j3), 1, f'Expected one continuous refusal row, got {j3}')
        self.assertEqual(j3[0]['blocked_seconds'], 120.0)
        counters = start_ready.admission.read_weekly_counters_file(
            self.state_dir / start_ready.admission.WEEKLY_COUNTERS, owner_uid=os.getuid(),
        )
        self.assertEqual(counters['weeks'][wk]['never_started']['total'], 2)
        self.assertEqual(counters['weeks'][wk]['never_started']['by_reason'], {'host_memory_low': 2})

    def test_a2_4_prepared_worktree_on_disk_with_conflicting_priority_is_unavailable_and_retains_journal(self):
        ts = 1_796_788_800.0
        wt_970 = self.worktrees_root / 'os' / 'issue-970'
        binding = {
            'handle': 'term_prep970', 'incarnationId': 'inc-970', 'ptyId': 'pty-970',
            'worktreeId': 'wt-970', 'worktreePath': str(wt_970), 'tabId': 'tab-970', 'leafId': 'leaf-970',
        }
        live = {**binding, 'executionHostId': 'local', 'connected': True, 'orphaned': False, 'agentIdentity': 'antigravity'}
        route = {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'}

        # 1. Real prepare_watch_start creates the prepared record AND real worktree directory on disk!
        env_prep, _, _ = self._build_env(
            gh_issues=[_gh_issue(970, 'Prepared on disk', ['ready'])],
            quota_snapshot=_healthy_quota_snap(now=ts),
            launcher_return={'ok': True, 'terminal': binding, 'route': route},
        )
        env_prep.now = ts
        with patch.object(start_ready, '_add_watch_worktree', side_effect=lambda _s, p, **_: p.mkdir(parents=True, exist_ok=True)):
            code_p, res_p = start_ready.prepare_watch_start(self.lead_run, env=env_prep, include_queue_state=True)
        self.assertEqual((code_p, res_p['state']), (0, 'prepared'))
        self.assertTrue(wt_970.is_dir())

        # Seed an active refusal journal row for #970 to verify journal_eligible preserves it too.
        with self.assertRaises(start_ready.StartReadyRefused):
            with start_ready._admission_attempt(env_prep, 'watch_start', 970):
                raise start_ready.StartReadyRefused('host_memory_low', 'Fixture hold')

        # 2. Conflicting priority labels while worktree directory exists on disk -> unavailable (NEVER proved_empty)
        #    AND active refusal journal row remains active!
        env_conf, _, _ = self._build_env(
            gh_issues=[_gh_issue(970, 'Prepared on disk', ['ready', 'priority:now', 'priority:later'])],
            live_terminals=[live],
            quota_snapshot=_healthy_quota_snap(now=ts + 60),
        )
        env_conf.now = ts + 60
        code_c, res_c = start_ready.prepare_watch_start(self.lead_run, env=env_conf, include_queue_state=True)
        self.assertEqual((code_c, res_c['state'], res_c['queue_state']), (0, 'none', 'unavailable'))
        self.assertEqual(res_c['reason'], 'priority_unavailable')
        j = json.loads((self.state_dir / start_ready.admission.JOURNAL).read_text())
        self.assertTrue(any(r['candidate'] == 970 and r['active'] is True for r in j), j)

    def test_a2_5_empty_claude_quota_holds_a_prepared_claude_pane_and_one_percent_does_not(self):
        import om_coordinator_launch as launch
        import om_orca_quota as oq
        import om_roles_thin as roles

        ts = 1_796_788_800.0
        wt_971 = self.worktrees_root / 'os' / 'issue-971'
        binding = {
            'handle': 'term_prep971', 'incarnationId': 'inc-971', 'ptyId': 'pty-971',
            'worktreeId': 'wt-971', 'worktreePath': str(wt_971), 'tabId': 'tab-971', 'leafId': 'leaf-971',
        }
        live = {**binding, 'executionHostId': 'local', 'connected': True, 'orphaned': False, 'agentIdentity': 'claude'}
        route = {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'medium'}
        placement = ['inst-971', None, None]
        receipt = {'placement': placement, 'tier': 'standard', 'route': route}
        digest = start_ready.watch_receipt_digest(receipt)

        # 1. Prepare on healthy quota with Codex and Neon paused, so the seat is Claude's.
        env_ok, _, _ = self._build_env(
            gh_issues=[_gh_issue(971, 'Prepared before Claude ran out', ['ready'])],
            pod_config=_pod_config(paused=['codex', 'antigravity']),
            quota_snapshot=_healthy_quota_snap(now=ts),
            launcher_return={'ok': True, 'terminal': binding, 'route': route},
        )
        env_ok.now = ts
        with patch.object(start_ready, '_add_watch_worktree', side_effect=lambda _s, p, **_: p.mkdir(parents=True, exist_ok=True)):
            code_p, res_p = start_ready.prepare_watch_start(self.lead_run, env=env_ok, include_queue_state=True)
        self.assertEqual((code_p, res_p['state']), (0, 'prepared'))

        # 2. At 1% the prepared pane is offered again; at 0% reoffer AND submit are held.
        ms = int((ts + 60) * 1000)
        quota_at = lambda used: oq.parse_rate_limits({
            'ok': True,
            'result': {'rateLimits': {
                'codex': {'status': 'ok', 'updatedAt': ms, 'weekly': {'usedPercent': 20, 'windowMinutes': 10080, 'resetsAt': int((ts + 86400 * 3) * 1000)}},
                'claude': {'status': 'ok', 'updatedAt': ms, 'weekly': {'usedPercent': used, 'windowMinutes': 10080, 'resetsAt': int((ts + 86400 * 3) * 1000)}},
                'antigravity': {'status': 'ok', 'updatedAt': ms, 'buckets': [
                    {'group': 'Gemini Models', 'usedPercent': 10, 'windowMinutes': 10080, 'resetsAt': int((ts + 86400 * 3) * 1000)},
                    {'group': 'Gemini Models', 'usedPercent': 10, 'windowMinutes': 300, 'resetsAt': int((ts + 7200) * 1000)},
                    {'group': 'Claude Models', 'usedPercent': 10, 'windowMinutes': 10080, 'resetsAt': int((ts + 86400 * 3) * 1000)},
                ]},
            }},
        }, now=ts + 60)
        env_low, _, _ = self._build_env(
            gh_issues=[_gh_issue(971, 'Prepared before Claude ran out', ['ready'])],
            live_terminals=[live],
            pod_config=_pod_config(paused=['codex', 'antigravity']),
            quota_snapshot=quota_at(99),
        )
        env_low.now = ts + 60
        code_l, res_l = start_ready.prepare_watch_start(self.lead_run, env=env_low, include_queue_state=True)
        self.assertEqual((code_l, res_l['state']), (0, 'prepared'))

        env_stop, _, _ = self._build_env(
            gh_issues=[_gh_issue(971, 'Prepared before Claude ran out', ['ready'])],
            live_terminals=[live],
            pod_config=_pod_config(paused=['codex', 'antigravity']),
            quota_snapshot=quota_at(100),
        )
        env_stop.now = ts + 60

        code_r, res_r = start_ready.prepare_watch_start(self.lead_run, env=env_stop, include_queue_state=True)
        self.assertEqual((code_r, res_r['state'], res_r['queue_state'], res_r['reason']),
                         (0, 'none', 'held', 'coordinator_no_eligible_route'))

        def fake_orca(_native, *argv, timeout=None):
            if argv[:2] == ('terminal', 'show'):
                return {'terminal': live}
            if argv[:2] == ('worktree', 'ps'):
                return {'worktrees': [{'worktreeId': 'wt-971', 'worktreeInstanceId': 'inst-971', 'path': str(wt_971)}]}
            raise AssertionError(argv)

        with patch.object(launch, 'coordinator_status_path'), \
                patch.object(roles, 'read_status_file', return_value=receipt), \
                patch.object(launch, 'analyst_workspace', return_value=({}, placement)), \
                patch.object(launch, '_local_call', side_effect=fake_orca), \
                patch.object(launch, '_send_coordinator_prompt') as send_mock:
            res_sub = start_ready.submit_watch_start(971, self.lead_run, binding, digest, env=env_stop)
        self.assertFalse(res_sub['ok'])
        self.assertEqual(res_sub['code'], 'prepared_route_held')
        send_mock.assert_not_called()
        saved = json.loads((self.state_dir / 'os' / 'issue-971.json').read_text())
        self.assertFalse(saved.get('prompt_attempted'), 'Prepared pane must remain preserved while Claude is empty')

    def test_a2_6_restart_wins_tie_surfaces_weekly_error_on_both_branches(self):
        ts = 1_796_788_800.0
        _write_pod_log(self.objectives_dir, 'issue-972', _issue_log_entry('issue-972', 972))
        real_write = start_ready._write_state_json

        def fail_weekly(dir_fd, name, payload):
            if name == start_ready.admission.WEEKLY_COUNTERS:
                raise OSError('disk full')
            return real_write(dir_fd, name, payload)

        for include_qs in (False, True):
            with self.subTest(include_queue_state=include_qs):
                env, _, _ = self._build_env(
                    gh_issues=[_gh_issue(973, 'Tied ready issue', ['ready', 'priority:now'])],
                    pod_objectives=[_pod_row('issue-972')],
                    quota_snapshot=_healthy_quota_snap(now=ts),
                )
                env.now = ts
                with patch('om_resume_stopped.watch_restart_candidate', return_value=({'priority': 'now'}, None)), \
                        patch.object(start_ready, '_write_state_json', side_effect=fail_weekly):
                    code, res = start_ready.prepare_watch_start(
                        self.lead_run, env=env, include_queue_state=include_qs,
                    )
                self.assertEqual((code, res['ok'], res['state']), (0, True, 'none'))
                self.assertFalse(res.get('weekly_recorded'))
                self.assertEqual(res.get('weekly_error'), 'OSError')

    def test_1147_start_ready_refuses_reserved_role_worktree_or_branch(self):
        import om_coordinator_launch as launch

        env, _, _ = self._build_env(
            gh_issues=[_gh_issue(1148, 'Reserved branch refusal', ['ready'])],
            pod_objectives=[],
        )
        env.launch_coordinator = unittest.mock.Mock(
            side_effect=launch.Refused('reserved_role_worktree', detail='Branch orca/ce-lead is a reserved standing-role branch.')
        )
        code, res = start_ready.run_start_issue(1148, env=env)
        self.assertEqual(code, 3, res)
        self.assertEqual(res['code'], 'reserved_role_worktree', res)
        saved = json.loads((self.state_dir / 'os' / 'issue-1148.json').read_text())
        self.assertEqual(saved['state'], 'failed_no_effect')

    def test_1304_an_old_tab_that_stopped_the_start_is_named_and_owes_nothing(self):
        import om_coordinator_launch as launch

        for number, code in ((1149, 'coordinator_old_tab_open'), (1150, 'terminal_inventory_unavailable')):
            with self.subTest(code=code):
                env, _, _ = self._build_env(gh_issues=[_gh_issue(number, 'Old tab', ['ready'])], pod_objectives=[])
                refused = launch.Refused(code, detail='No coordinator was started: term_old-1149 is still open.')
                refused.nothing_started = True
                env.launch_coordinator = unittest.mock.Mock(side_effect=refused)
                rc, res = start_ready.run_start_issue(number, env=env)
                self.assertEqual((rc, res['code']), (3, code), res)
                self.assertIn('term_old-1149', res['message'])
                saved = json.loads((self.state_dir / 'os' / f'issue-{number}.json').read_text())
                self.assertEqual(saved['state'], 'failed_no_effect')


class StartReadyProjectRecords255Tests(unittest.TestCase):
    """Regression tests for #255: per-project start-ready records, legacy flat reads, damaged isolation, and Watch mail."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.objectives_dir = self.root / 'objectives'
        self.state_dir = self.root / 'state'
        self.worktrees_root = self.root / 'worktrees'
        self.uid = os.getuid()
        self.lead_run = 'run_lead1234567890'
        self.now = 1_796_548_000.0

    def tearDown(self):
        for root_dir, dirs, _files in os.walk(self.root):
            for name in dirs:
                with contextlib.suppress(OSError):
                    os.chmod(pathlib.Path(root_dir) / name, 0o700)
        self._tmp.cleanup()

    def _project_env(
        self,
        *,
        project: str = 'os',
        gh_issues: list[dict] | None = None,
        pod_objectives: list[dict] | None = None,
        live_terminals: list[dict] | None = None,
        launcher_return: dict | None = None,
        lead_run: str | None = None,
    ):
        repo_slug = f'j3w1/{project}'
        issues = [_gh_issue(2, f'{project} issue 2', ['ready'], repo=repo_slug)] if gh_issues is None else gh_issues
        objs = [] if pod_objectives is None else pod_objectives
        terms = [] if live_terminals is None else live_terminals
        cfg = _pod_config()
        calls: list[list[str]] = []
        active_lead = lead_run or self.lead_run

        def run_cmd(args: list[str], *, timeout: int = 30) -> tuple[int, str, str]:
            calls.append(list(args))
            if args[:3] == ['gh', 'issue', 'list']:
                return 0, json.dumps(issues), ''
            if args[:3] == ['pod', 'status', '--all']:
                return 0, json.dumps({'schema': pod_reads.SCHEMA, 'objectives': objs}), ''
            if args[:2] == ['pod', 'config']:
                return 0, json.dumps(cfg), ''
            if args[:3] == ['orca', 'worktree', 'ps']:
                return _worktree_reply(())
            if args[:3] == ['orca', 'orchestration', 'run-list']:
                return 0, json.dumps({'runs': [], 'nextCursor': None}), ''
            if args[:3] == ['orca', 'orchestration', 'worker-list']:
                return 0, _worker_list_envelope([]), ''
            if args[:3] == ['orca', 'terminal', 'list']:
                return 0, json.dumps({
                    'ok': True,
                    'result': {
                        'terminals': terms,
                        'truncated': False,
                        'totalCount': len(terms),
                        'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                    },
                }), ''
            if args[:3] == ['omctl', 'tasks', 'add']:
                (self.worktrees_root / args[3] / args[4]).mkdir(parents=True, exist_ok=True)
                return 0, 'done', ''
            raise AssertionError(f'Unexpected subprocess call: {args!r}')

        def launch_coord(worktree_path, route, *, issue_number, **_kwargs):
            if launcher_return is not None:
                return dict(launcher_return)
            return {
                'ok': True,
                'confirmed': True,
                'receipt_verified': True,
                'prompt_sent': True,
                'action': 'started',
                'issue': issue_number,
                'goal': f'Deliver #{issue_number}',
                'terminal': {
                    'handle': f'term_{project}-{issue_number}',
                    'incarnationId': f'inc_{project}_{issue_number}',
                    'worktreePath': str(worktree_path),
                    'worktreeId': f'wid_{project}_{issue_number}',
                    'tabId': f'tab_{project}_{issue_number}',
                    'leafId': f'leaf_{project}_{issue_number}',
                    'ptyId': f'pty_{project}_{issue_number}',
                },
                'route': dict(route),
            }

        launcher = MagicMock(side_effect=launch_coord)
        env = start_ready.StartReadyEnv(
            project=project,
            repo_slug=repo_slug,
            pod_objectives_dir=self.objectives_dir,
            state_dir=self.state_dir,
            worktrees_root=self.worktrees_root,
            run_cmd=run_cmd,
            owner_uid=self.uid,
            euid=self.uid,
            now=lambda: self.now,
            boot_id_reader=lambda: 'boot-1',
            load_reader=lambda: (4.0, 24),
            memory_reader=lambda: (20 * 1024**3, 12 * 1024**3),
            verify_lead=lambda _proj: active_lead,
            launch_coordinator=launcher,
            quota_reader=lambda: _healthy_quota_snap(),
            orca_db=self.root / 'no-orca.db',
        )
        return env, calls, launcher

    def _write_raw_record(self, path: pathlib.Path, data: dict | str) -> pathlib.Path:
        if path.is_relative_to(self.state_dir):
            self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(self.state_dir, 0o700)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        text = data if isinstance(data, str) else json.dumps(data, sort_keys=True) + '\n'
        path.write_text(text, encoding='utf-8')
        os.chmod(path, 0o600)
        return path

    def _valid_record(
        self,
        issue_num: int,
        *,
        project: str = 'os',
        state: str = 'launched',
        handle: str | None = None,
        inc: str | None = 'inc_1',
    ) -> dict:
        return {
            'schema': start_ready.RECORD_SCHEMA,
            'project': project,
            'repository': f'j3w1/{project}',
            'issue': issue_num,
            'task_slug': f'issue-{issue_num}',
            'worktree': str(self.worktrees_root / project / f'issue-{issue_num}'),
            'state': state,
            'boot_id': 'boot-1',
            'started_at': self.now - 100.0,
            'route': {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'},
            'terminal_handle': handle or f'term_{project}-{issue_num}',
            'incarnation_id': inc,
            'lead_run': self.lead_run,
        }

    def _watch_fixture(self, *, project: str = 'os', lead_run: str | None = None):
        import om_monitor as mon

        store = mon.st.Store(self.root / f'admin-{project}')
        store.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        monitor = mon.Monitor(root=self.root, store=store)
        monitor.clock = lambda: self.now
        active_lead = lead_run or self.lead_run
        contexts = [patch.object(monitor, '_watch_control_active', return_value=(True, {}))]
        if project == 'os':
            contexts.append(patch.object(monitor, '_dev_os_lead_run', return_value=active_lead))
        else:
            contexts.append(patch.object(monitor, '_project_lead_run', return_value=active_lead))
        for ctx in contexts:
            ctx.start()
            self.addCleanup(ctx.stop)

        def mails():
            return mon.watch_change(store, lambda watch: [dict(row) for row in watch['rows'].values()])

        def mark_all_delivered():
            def deliver(watch):
                for key in list(watch['rows']):
                    watch['rows'].pop(key)
                    watch['seen'][key] = self.now
            mon.watch_change(store, deliver, self.now)

        return mon, monitor, store, mails, mark_all_delivered

    def test_255_c1_projects_have_separate_folders_and_same_issue_number_never_collides(self):
        env_a, _, launcher_a = self._project_env(
            project='alpha',
            gh_issues=[_gh_issue(7, 'Alpha issue seven', ['ready'], repo='j3w1/alpha')],
        )
        env_b, _, launcher_b = self._project_env(
            project='beta',
            gh_issues=[_gh_issue(7, 'Beta issue seven', ['ready'], repo='j3w1/beta')],
        )

        code_a, res_a = start_ready.run_start_issue(7, env=env_a)
        code_b, res_b = start_ready.run_start_issue(7, env=env_b)
        self.assertEqual(code_a, 0, res_a)
        self.assertEqual(code_b, 0, res_b)
        launcher_a.assert_called_once()
        launcher_b.assert_called_once()

        rec_a = self.state_dir / 'alpha' / 'issue-7.json'
        rec_b = self.state_dir / 'beta' / 'issue-7.json'
        self.assertTrue(rec_a.is_file())
        self.assertTrue(rec_b.is_file())
        self.assertFalse((self.state_dir / 'issue-7.json').exists())
        self.assertEqual(rec_a.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(rec_b.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(json.loads(rec_a.read_text(encoding='utf-8'))['project'], 'alpha')
        self.assertEqual(json.loads(rec_b.read_text(encoding='utf-8'))['project'], 'beta')

        # Even if a rollback to an older release cannot read the new subfolder record,
        # the existing issue worktree still stops a second start.
        rec_a.unlink()
        code_dup, res_dup = start_ready.run_start_issue(7, env=env_a)
        self.assertEqual(code_dup, 3)
        self.assertEqual(res_dup['code'], 'worktree_exists')

    def test_255_c2_today_case_242_other_project_flat_records_start_works_and_no_mail(self):
        before_bytes: dict[pathlib.Path, bytes] = {}
        for number in range(1, 243):
            path = self._write_raw_record(
                self.state_dir / f'issue-{number}.json',
                self._valid_record(number, project='other-repo', state='launched'),
            )
            before_bytes[path] = path.read_bytes()

        issue = _gh_issue(2, 'OS ready issue two', ['ready'], repo='j3w1/os')
        path_wt = self.worktrees_root / 'os' / 'issue-2'
        terminal = {
            'handle': 'term_os-2', 'incarnationId': 'inc_os_2', 'ptyId': 'pty_os_2',
            'worktreePath': str(path_wt), 'worktreeId': 'wid_os_2', 'tabId': 'tab_os_2', 'leafId': 'leaf_os_2',
        }
        env, _, launcher = self._project_env(
            project='os',
            gh_issues=[issue],
            launcher_return={'ok': True, 'terminal': terminal},
        )

        dry_code, dry_res = start_ready.run_dry_run(env=env)
        self.assertEqual(dry_code, 0, dry_res)
        self.assertEqual([item['number'] for item in dry_res['eligible']], [2])

        mon, monitor, _store, mails, _deliver = self._watch_fixture(project='os')
        receipt = {'route': start_ready._default_codex_route()}
        started = {'ok': True, 'issue': 2, 'state': 'started'}

        def owner_unit(_code, lead_run, *args, timeout):
            if not args:
                return start_ready.prepare_watch_start(lead_run, env=env)[1]
            return started

        with (patch.object(mon.c, 'HOME', self.root),
              patch.object(start_ready, '_add_watch_worktree', side_effect=lambda *_, **__: path_wt.mkdir(parents=True)),
              patch.object(start_ready, 'watch_lead_worktree', return_value=str(path_wt.parent / 'lead')),
              patch.object(monitor, '_watch_ready_unit', side_effect=owner_unit),
              patch('om_coordinator_launch._verify_coordinator_replacement', return_value=(receipt, None))):
            res = monitor._watch_start_ready(8)

        self.assertEqual(res, started)
        launcher.assert_called_once()
        self.assertEqual(mails(), [])
        self.assertTrue((self.state_dir / 'os' / 'issue-2.json').is_file())
        for flat_path, raw in before_bytes.items():
            self.assertTrue(flat_path.is_file())
            self.assertEqual(flat_path.read_bytes(), raw)

    def test_255_c2_own_flat_records_stop_duplicate_start_and_settle_only_into_own_folder(self):
        flat_11 = self._write_raw_record(
            self.state_dir / 'issue-11.json',
            self._valid_record(11, project='os', state='launched', handle='term_os-11', inc='inc_11'),
        )
        flat_12 = self._write_raw_record(
            self.state_dir / 'issue-12.json',
            self._valid_record(12, project='os', state='unknown', handle='term_os-12', inc='inc_12'),
        )
        flat_14 = self._write_raw_record(
            self.state_dir / 'issue-14.json',
            self._valid_record(14, project='os', state='reserved', handle=None, inc=None),
        )
        own_14 = self._write_raw_record(
            self.state_dir / 'os' / 'issue-14.json',
            self._valid_record(14, project='os', state='failed_no_effect', handle=None, inc=None),
        )
        raw_11, raw_12, raw_14 = flat_11.read_bytes(), flat_12.read_bytes(), flat_14.read_bytes()

        live_11 = {
            'handle': 'term_os-11', 'incarnationId': 'inc_11', 'executionHostId': 'local',
            'connected': True, 'orphaned': False,
            'worktreePath': str(self.worktrees_root / 'os' / 'issue-11'),
            'agentIdentity': 'codex',
        }
        live_12 = {
            'handle': 'term_os-12', 'incarnationId': 'inc_12', 'executionHostId': 'local',
            'connected': True, 'orphaned': False,
            'worktreePath': str(self.worktrees_root / 'os' / 'issue-12'),
            'agentIdentity': 'codex',
        }
        issues = [
            _gh_issue(11, 'Flat launched', ['ready']),
            _gh_issue(12, 'Flat unknown', ['ready']),
            _gh_issue(13, 'Fresh issue', ['ready']),
            _gh_issue(14, 'Own folder wins', ['ready']),
        ]

        env_live, _, launcher_live = self._project_env(
            project='os', gh_issues=issues, live_terminals=[live_11, live_12],
        )
        code_11, res_11 = start_ready.run_start_issue(11, env=env_live)
        code_12, res_12 = start_ready.run_start_issue(12, env=env_live)
        self.assertEqual((code_11, res_11['code']), (3, 'duplicate_issue_start'))
        self.assertEqual((code_12, res_12['code']), (3, 'duplicate_issue_start'))
        launcher_live.assert_not_called()

        # When flat #12 settles (its terminal is gone), the settled record is written ONLY into os/issue-12.json.
        env_settle, _, _ = self._project_env(project='os', gh_issues=issues, live_terminals=[live_11])
        code_13, res_13 = start_ready.run_start_issue(13, env=env_settle)
        self.assertEqual(code_13, 0, res_13)
        self.assertEqual(
            res_13['settled_records'],
            [{'issue': 12, 'state': 'failed_no_effect', 'reason': 'terminal_gone'}],
        )
        own_12 = self.state_dir / 'os' / 'issue-12.json'
        self.assertTrue(own_12.is_file())
        self.assertEqual(json.loads(own_12.read_text(encoding='utf-8'))['state'], 'failed_no_effect')

        # Own folder wins over flat reserved record for #14.
        code_14, res_14 = start_ready.run_start_issue(14, env=env_settle)
        self.assertEqual(code_14, 0, res_14)
        self.assertEqual(json.loads(own_14.read_text(encoding='utf-8'))['state'], 'launched')

        # Legacy flat files are never modified, moved, or deleted.
        self.assertEqual(flat_11.read_bytes(), raw_11)
        self.assertEqual(flat_12.read_bytes(), raw_12)
        self.assertEqual(flat_14.read_bytes(), raw_14)

    def test_255_c3_damaged_own_or_unidentifiable_flat_record_blocks_only_its_issue_and_reports(self):
        self._write_raw_record(self.state_dir / 'os' / 'issue-21.json', '{not-json')
        bad_schema = self._valid_record(22, project='os', state='launched')
        bad_schema['state'] = ['bogus']
        self._write_raw_record(self.state_dir / 'os' / 'issue-22.json', bad_schema)
        self._write_raw_record(self.state_dir / 'issue-23.json', '{truncated-flat')
        self._write_raw_record(self.state_dir / 'issue-24.json', '{corrupt-shadowed-flat')
        self._write_raw_record(
            self.state_dir / 'os' / 'issue-24.json',
            self._valid_record(24, project='os', state='failed_no_effect', handle=None, inc=None),
        )

        issues = [
            _gh_issue(21, 'Damaged json own', ['ready']),
            _gh_issue(22, 'Damaged schema own', ['ready']),
            _gh_issue(23, 'Damaged unidentifiable flat', ['ready']),
            _gh_issue(24, 'Own folder shadows corrupt flat', ['ready']),
            _gh_issue(25, 'Healthy issue', ['ready']),
        ]
        env, _, launcher = self._project_env(project='os', gh_issues=issues)

        dry_code, dry_res = start_ready.run_dry_run(env=env)
        self.assertEqual(dry_code, 0, dry_res)
        self.assertEqual([item['number'] for item in dry_res['eligible']], [24, 25])
        excluded = {item['number']: item['reason'] for item in dry_res['excluded']}
        for blocked in (21, 22, 23):
            self.assertIn(blocked, excluded)

        for blocked in (21, 22, 23):
            rc, res = start_ready.run_start_issue(blocked, env=env)
            self.assertEqual(rc, 3, res)
            self.assertEqual(res['code'], 'start_ready_record_damaged', res)
        launcher.assert_not_called()

        # Other issues start normally.
        rc_25, res_25 = start_ready.run_start_issue(25, env=env)
        self.assertEqual(rc_25, 0, res_25)
        launcher.assert_called_once()

        # Unidentifiable damaged flat record blocks #23 in another project too, while #25 starts there.
        beta_issues = [
            _gh_issue(23, 'Beta issue 23', ['ready'], repo='j3w1/beta'),
            _gh_issue(25, 'Beta issue 25', ['ready'], repo='j3w1/beta'),
        ]
        env_beta, _, launcher_beta = self._project_env(project='beta', gh_issues=beta_issues)
        rc_b23, res_b23 = start_ready.run_start_issue(23, env=env_beta)
        self.assertEqual((rc_b23, res_b23['code']), (3, 'start_ready_record_damaged'))
        rc_b25, res_b25 = start_ready.run_start_issue(25, env=env_beta)
        self.assertEqual(rc_b25, 0, res_b25)
        launcher_beta.assert_called_once()

        # Watch reports damaged records once by name while still starting healthy issues (#24).
        mon, monitor, _store, mails, deliver = self._watch_fixture(project='os')
        wt_24 = self.worktrees_root / 'os' / 'issue-24'
        term_24 = {
            'handle': 'term_os-24', 'incarnationId': 'inc_os_24', 'ptyId': 'pty_os_24',
            'worktreePath': str(wt_24), 'worktreeId': 'wid_os_24', 'tabId': 'tab_os_24', 'leafId': 'leaf_os_24',
        }
        env_watch, _, _ = self._project_env(
            project='os', gh_issues=issues, launcher_return={'ok': True, 'terminal': term_24},
        )
        receipt = {'route': start_ready._default_codex_route()}

        def owner_unit(_code, lead_run, *args, timeout):
            if not args:
                return start_ready.prepare_watch_start(lead_run, env=env_watch)[1]
            return {'ok': True, 'issue': 24, 'state': 'started'}

        with (patch.object(mon.c, 'HOME', self.root),
              patch.object(start_ready, '_add_watch_worktree', side_effect=lambda *_, **__: wt_24.mkdir(parents=True)),
              patch.object(start_ready, 'watch_lead_worktree', return_value=str(wt_24.parent / 'lead')),
              patch.object(monitor, '_watch_ready_unit', side_effect=owner_unit),
              patch('om_coordinator_launch._verify_coordinator_replacement', return_value=(receipt, None))):
            res_w = monitor._watch_start_ready(8)
            self.assertEqual(res_w, {'ok': True, 'issue': 24, 'state': 'started'})
            sent = mails()
            self.assertEqual(len(sent), 3)
            combined = '\n'.join(row['subject'] + ' ' + row['body'] for row in sent)
            for name in ('os/issue-21.json', 'os/issue-22.json', 'issue-23.json'):
                self.assertIn(name, combined)
            # Second sweep after delivery sends no duplicate mail for the same damaged records.
            deliver()
            monitor._watch_start_ready(8)
            self.assertEqual(mails(), [])

    def test_255_c3_damaged_record_working_seat_count(self):
        self._write_raw_record(self.state_dir / 'os' / 'issue-31.json', '{damaged')
        issues = [
            _gh_issue(31, 'Damaged issue 31', ['ready']),
            _gh_issue(32, 'Healthy issue 32', ['ready']),
        ]
        wt_31 = str(self.worktrees_root / 'os' / 'issue-31')
        live_31 = {
            'handle': 'term_os-31', 'incarnationId': 'inc_31', 'executionHostId': 'local',
            'connected': True, 'orphaned': False, 'worktreePath': wt_31, 'agentIdentity': 'codex',
        }

        # 1. Damaged record with neither live pane nor open objective: 0 working seats, issue still blocked.
        env_none, _, _ = self._project_env(project='os', gh_issues=issues, live_terminals=[])
        dry_code, dry_none = start_ready.run_dry_run(env=env_none)
        self.assertEqual(dry_code, 0, dry_none)
        self.assertEqual(dry_none['working_coordinators'], 0)
        self.assertEqual([item['number'] for item in dry_none['eligible']], [32])

        # 2. Damaged record with a live coordinator pane: counts as 1 working seat.
        env_live, _, _ = self._project_env(project='os', gh_issues=issues, live_terminals=[live_31])
        dry_code_live, dry_live = start_ready.run_dry_run(env=env_live)
        self.assertEqual(dry_code_live, 0, dry_live)
        self.assertEqual(dry_live['working_coordinators'], 1)

        # 3. Damaged record with an open Pod objective (no live pane): counts as 1 working seat, not double-counted.
        _write_pod_log(self.objectives_dir, 'issue-31', _issue_log_entry('issue-31', 31))
        env_obj, _, _ = self._project_env(
            project='os', gh_issues=issues, pod_objectives=[_pod_row('issue-31', worktree=wt_31)], live_terminals=[],
        )
        dry_code_obj, dry_obj = start_ready.run_dry_run(env=env_obj)
        self.assertEqual(dry_code_obj, 0, dry_obj)
        self.assertEqual(dry_obj['working_coordinators'], 1)

        # 4. Damaged record when panes cannot be read (live_terminals=None): conservatively counts as 1 working seat.
        damaged_rec = start_ready._read_state_records_readonly(env_none)[0]
        counts_unreadable = start_ready._count_working_coordinators(
            [damaged_rec], [], {}, REPO, live_terminals=None,
        )
        self.assertEqual(counts_unreadable.working, 1)
        self.assertEqual(counts_unreadable.working_issues, [31])

    def test_255_c4_unsafe_or_unreadable_folder_refuses_everything(self):
        cases = [
            'root_mode_0755',
            'root_symlink',
            'project_symlink',
            'project_mode_0755',
            'project_mode_0600',
            'project_regular_file',
            'project_max_files',
            'reserved_project_name',
        ]
        if os.geteuid() != 0:
            cases.append('project_unreadable_0000')

        for case in cases:
            with self.subTest(case=case):
                case_state = self.root / f'state-{case}'
                target = self.root / f'target-{case}'
                target.mkdir(mode=0o700, exist_ok=True)
                project = 'issue-7.json' if case == 'reserved_project_name' else 'os'
                if case == 'root_mode_0755':
                    case_state.mkdir(mode=0o755)
                    os.chmod(case_state, 0o755)
                elif case == 'root_symlink':
                    case_state.symlink_to(target)
                elif case == 'project_symlink':
                    case_state.mkdir(mode=0o700)
                    (case_state / 'os').symlink_to(target)
                elif case == 'project_mode_0755':
                    case_state.mkdir(mode=0o700)
                    (case_state / 'os').mkdir(mode=0o755)
                    os.chmod(case_state / 'os', 0o755)
                elif case == 'project_mode_0600':
                    case_state.mkdir(mode=0o700)
                    (case_state / 'os').mkdir(mode=0o700)
                    os.chmod(case_state / 'os', 0o600)
                elif case == 'project_regular_file':
                    case_state.mkdir(mode=0o700)
                    (case_state / 'os').write_text('not a dir', encoding='utf-8')
                    os.chmod(case_state / 'os', 0o600)
                elif case == 'project_unreadable_0000':
                    case_state.mkdir(mode=0o700)
                    (case_state / 'os').mkdir(mode=0o700)
                    os.chmod(case_state / 'os', 0o000)
                elif case == 'project_max_files':
                    case_state.mkdir(mode=0o700)
                    (case_state / 'os').mkdir(mode=0o700)
                    for idx in range(1, 6):
                        self._write_raw_record(
                            case_state / 'os' / f'issue-{idx}.json',
                            self._valid_record(idx, project='os', state='failed_no_effect'),
                        )
                elif case == 'reserved_project_name':
                    case_state.mkdir(mode=0o700)

                env, _, launcher = self._project_env(
                    project=project,
                    gh_issues=[_gh_issue(50, 'Blocked by unsafe folder', ['ready'], repo=f'j3w1/{project}')],
                )
                env.state_dir = case_state
                patch_ctx = (
                    patch.object(start_ready, 'MAX_STATE_FILES', 4)
                    if case == 'project_max_files' else contextlib.nullcontext()
                )
                try:
                    with patch_ctx:
                        dry_code, dry_res = start_ready.run_dry_run(env=env)
                        run_code, run_res = start_ready.run_start_issue(50, env=env)
                    self.assertEqual((dry_code, dry_res['code']), (3, 'start_ready_state_unreadable'), dry_res)
                    self.assertEqual((run_code, run_res['code']), (3, 'start_ready_state_unreadable'), run_res)
                    launcher.assert_not_called()
                finally:
                    if case in ('project_unreadable_0000', 'project_mode_0600'):
                        os.chmod(case_state / 'os', 0o700)

    def test_255_c5_watch_mails_lead_once_per_refusal_reason_and_per_repository(self):
        self.state_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o755)

        env_os, _, _ = self._project_env(
            project='os',
            gh_issues=[_gh_issue(60, 'Ready issue', ['ready'])],
        )
        mon, monitor, store, mails, deliver = self._watch_fixture(project='os')

        def owner_unit(_code, lead_run, *args, timeout):
            res = start_ready.prepare_watch_start(lead_run, env=env_os)[1]
            out = dict(res) if res['ok'] else {'ok': False, 'code': res['code'], 'message': res.get('message', '')[:240]}
            return out

        with patch.object(monitor, '_watch_ready_unit', side_effect=owner_unit):
            first = monitor._watch_start_ready(8)
            self.assertEqual(first['ok'], False)
            self.assertEqual(first['code'], 'start_ready_state_unreadable')
            queued = mails()
            self.assertEqual(len(queued), 1)
            self.assertEqual(queued[0]['to'], 'run:' + self.lead_run)
            self.assertIn('start_ready_state_unreadable', queued[0]['subject'] + ' ' + queued[0]['body'])
            self.assertIn('0700', queued[0]['body'])

            # Second look while still queued sends no second mail.
            monitor._watch_start_ready(8)
            self.assertEqual(len(mails()), 1)

            # After delivery, another look with the same reason sends no second mail.
            deliver()
            monitor._watch_start_ready(8)
            self.assertEqual(mails(), [])

        # Same allowlisted refusal with two different exception texts sends no second mail.
        with patch.object(monitor, '_watch_ready_unit',
                          return_value={'ok': False, 'code': 'start_ready_state_unreadable',
                                        'message': 'Could not safely open start-ready state directory: [Errno 13] Permission denied'}):
            monitor._watch_start_ready(8)
            self.assertEqual(mails(), [])

        # Even after >8 days when Watch prunes expired seat-blocked marks from seen, an unchanged refusal sends no second mail.
        self.now += 9 * 86400
        mon.watch_change(store, lambda w: w['seen'].clear(), self.now)
        with patch.object(monitor, '_watch_ready_unit',
                          return_value={'ok': False, 'code': 'start_ready_state_unreadable',
                                        'message': 'Could not safely open start-ready state directory: [Errno 40] Too many levels'}):
            monitor._watch_start_ready(8)
            self.assertEqual(mails(), [])

        # Replacing the standing lead (new lead_run) does not re-send an unchanged refusal.
        with patch.object(monitor, '_dev_os_lead_run', return_value='run_newlead1234567'), \
                patch.object(monitor, '_watch_ready_unit',
                             return_value={'ok': False, 'code': 'start_ready_state_unreadable',
                                           'message': 'start-ready state directory must be an owner-owned 0700 directory.'}):
            monitor._watch_start_ready(8)
            self.assertEqual(mails(), [])

        # Non-allowlisted transient or per-issue refusals send nothing to the lead.
        for ignored_code in ('github_unavailable', 'issue_already_seated', 'window_frozen'):
            with patch.object(monitor, '_watch_ready_unit',
                              return_value={'ok': False, 'code': ignored_code, 'message': f'{ignored_code} detail'}):
                monitor._watch_start_ready(8)
                self.assertEqual(mails(), [], f'{ignored_code} must not mail the lead')

        # A healthy none pass clears the active refusal; a submit-time start_ready_state_unreadable then mails once
        # and does NOT repeat across subsequent prepare='prepared' + submit failures even after >8 days.
        with patch.object(monitor, '_watch_ready_unit', return_value={'ok': True, 'state': 'none'}):
            self.assertEqual(monitor._watch_start_ready(8), {'ok': True, 'state': 'none'})
        wt_60 = self.worktrees_root / 'os' / 'issue-60'
        term_60 = {
            'handle': 'term_os-60', 'incarnationId': 'inc_os_60', 'ptyId': 'pty_os_60',
            'worktreePath': str(wt_60), 'worktreeId': 'wid_os_60', 'tabId': 'tab_os_60', 'leafId': 'leaf_os_60',
        }
        prepared_60 = {
            'ok': True, 'issue': 60, 'state': 'prepared', 'terminal': term_60,
            'route': start_ready._default_codex_route(),
        }
        receipt_60 = {'route': start_ready._default_codex_route()}

        def submit_fail_unit(_code, _lead, *args, timeout):
            if not args:
                return dict(prepared_60)
            return {'ok': False, 'code': 'start_ready_state_unreadable',
                    'message': 'Could not persist start-ready record for issue #60: Permission denied'}

        with (patch.object(mon.c, 'HOME', self.root),
              patch.object(start_ready, 'watch_lead_worktree', return_value=str(wt_60.parent / 'lead')),
              patch.object(monitor, '_watch_ready_unit', side_effect=submit_fail_unit),
              patch('om_coordinator_launch._verify_coordinator_replacement', return_value=(receipt_60, None))):
            sub1 = monitor._watch_start_ready(8)
            self.assertEqual((sub1['ok'], sub1['code']), (False, 'start_ready_state_unreadable'))
            self.assertEqual(len(mails()), 1)
            deliver()
            self.now += 9 * 86400
            mon.watch_change(store, lambda w: w['seen'].clear(), self.now)
            sub2 = monitor._watch_start_ready(8)
            self.assertEqual((sub2['ok'], sub2['code']), (False, 'start_ready_state_unreadable'))
            self.assertEqual(mails(), [])

        # Once submit succeeds, the active submit-time refusal clears cleanly.
        with (patch.object(mon.c, 'HOME', self.root),
              patch.object(start_ready, 'watch_lead_worktree', return_value=str(wt_60.parent / 'lead')),
              patch.object(monitor, '_watch_ready_unit',
                           side_effect=[dict(prepared_60), {'ok': True, 'issue': 60, 'state': 'started'}]),
              patch('om_coordinator_launch._verify_coordinator_replacement', return_value=(receipt_60, None))):
            self.assertEqual(monitor._watch_start_ready(8), {'ok': True, 'issue': 60, 'state': 'started'})
            self.assertNotIn('start_ready_active', mon.watch_change(store, lambda w: dict(w), self.now))

        # Another repository's lead receives its own start_ready_state_unreadable notice.
        beta_lead = 'run_betalead123456'
        env_beta, _, _ = self._project_env(
            project='beta',
            gh_issues=[_gh_issue(61, 'Beta ready', ['ready'], repo='j3w1/beta')],
            lead_run=beta_lead,
        )
        _mon_b, monitor_b, _store_b, mails_b, _deliver_b = self._watch_fixture(project='beta', lead_run=beta_lead)

        def beta_unit(_code, lead_run, *args, timeout):
            res = start_ready.prepare_watch_start(lead_run, env=env_beta)[1]
            return dict(res) if res['ok'] else {'ok': False, 'code': res['code'], 'message': res.get('message', '')[:240]}

        with patch.object(monitor_b, '_watch_ready_unit', side_effect=beta_unit):
            res_b = monitor_b._watch_start_ready(8, project='beta')
            self.assertEqual((res_b['ok'], res_b['code']), (False, 'start_ready_state_unreadable'))
            beta_mails = mails_b()
            self.assertEqual(len(beta_mails), 1)
            self.assertEqual(beta_mails[0]['to'], 'run:' + beta_lead)
            self.assertIn('start_ready_state_unreadable', beta_mails[0]['subject'] + ' ' + beta_mails[0]['body'])

        # Owner-unit boundary validation accepts bounded message + damaged list and rejects malformed ones.
        os.chmod(self.state_dir, 0o700)
        good_reply = {
            'ok': False,
            'code': 'start_ready_state_unreadable',
            'message': 'start-ready state directory must be an owner-owned 0700 directory.',
            'damaged': [{'issue': 21, 'record': 'os/issue-21.json', 'detail': 'malformed JSON'}],
        }
        native = MagicMock()
        with patch.dict(os.environ, {'POD_STATE_HOME': str(mon.c.HOME / '.local/state/pod-test')}, clear=False):
            native.call.return_value = (0, json.dumps(good_reply).encode('utf-8'), b'')
            self.assertEqual(monitor._watch_ready_unit('code', timeout=1, native=native), good_reply)

            bad_reply = {'ok': False, 'code': 'start_ready_state_unreadable', 'message': 'x' * 300}
            native.call.return_value = (0, json.dumps(bad_reply).encode('utf-8'), b'')
            self.assertEqual(monitor._watch_ready_unit('code', timeout=1, native=native),
                             {'ok': False, 'code': 'reservation_unknown'})


if __name__ == '__main__':
    unittest.main()
