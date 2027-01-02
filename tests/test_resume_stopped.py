"""Fixture tests for PES #894 (`omctl tasks resume-stopped` and Watch restart list)."""
from __future__ import annotations

import support  # noqa: F401  # must precede kit module imports

import contextlib
import io
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import om_coordinator_launch as launch
import om_pod_reads as pod_reads
import om_resume_stopped as rs
import om_start_ready as sr


def _make_row(
    objective: str,
    *,
    repository: str = 'j3w1/os',
    worktree: str | None = None,
    branch: str | None = None,
    run: str | None = 'run_coord_1',
    target: str = 'train',
    opened: str = '2026-12-06T10:00:00Z',
) -> dict:
    return {
        'objective': objective,
        'repository': repository,
        'worktree': worktree or f'/home/j3w1/worktrees/os/{objective}',
        'branch': branch or f'orca/{objective}',
        'run': run,
        'pr': None,
        'target': target,
        'opened': opened,
        'unaccepted': [],
    }


def _make_wait(objective: str, wait_type: str, value: str, at: int = 1765000000) -> dict:
    return {'objective': objective, 'type': wait_type, 'value': value, 'at': at}


def _orca_ok(result: dict) -> tuple[int, str, str]:
    return 0, json.dumps({'ok': True, 'result': result}), ''


class ResumeStoppedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix='om-resume-stopped-'))
        self.addCleanup(lambda: self._cleanup())
        self.pod_objectives_dir = self.tmp / 'pod-state' / 'objectives'
        self.pod_objectives_dir.mkdir(parents=True, exist_ok=True)
        self.release_json = self.tmp / 'release.json'
        self.release_json.write_text(
            json.dumps({'version': '5.0.280', 'source_commit': 'a' * 40}),
            encoding='utf-8',
        )

    def _cleanup(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_objective_log(self, objective: str, *, issue_num: int | None = None, text: str | None = None):
        repo_key = pod_reads.key('j3w1/os')
        repo_dir = self.pod_objectives_dir / repo_key
        repo_dir.mkdir(parents=True, exist_ok=True)
        if issue_num is not None:
            source = {
                'kind': 'issue',
                'repository': 'j3w1/os',
                'number': issue_num,
                'title': f'Issue #{issue_num}',
                'digest': '0' * 64,
            }
        else:
            source = {'kind': 'text', 'text': text or f'Deliver {objective}'}
        entry = {
            'kind': 'objective',
            'id': objective,
            'repository': 'j3w1/os',
            'source': source,
        }
        (repo_dir / f'{objective}.jsonl').write_bytes(json.dumps(entry).encode('utf-8') + b'\n')

    def _build_env(
        self,
        *,
        objectives: list[dict],
        waits: list[dict] | None = None,
        coordinator_refusals: list[dict] | None = None,
        role_holds: list[dict] | None = None,
        paused_agents: list[str] | None = None,
        orca_runs: dict[str, dict] | None = None,
        orca_terminals: dict[str, list[dict]] | None = None,
        orca_terminal_show: dict[str, dict] | None = None,
        orca_terminal_idle: dict[str, bool | tuple[int, str, str]] | None = None,
        orca_ps_reply: tuple[int, str, str] | None = None,
        pod_status_reply: tuple[int, str, str] | None = None,
        pod_config_reply: tuple[int, str, str] | None = None,
        issues: dict[int, dict | None] | None = None,
        installed_version: str | None = '5.0.280',
        installed_issues: set[int] | None = None,
        live_commits: set[str] | None = None,
        euid: int | None = None,
        verify_lead=None,
        resume_coordinator=None,
    ) -> rs.ResumeStoppedEnv:
        pod_payload: dict = {'schema': pod_reads.SCHEMA, 'objectives': objectives}
        if waits is not None:
            pod_payload['waits'] = waits
        if coordinator_refusals is not None:
            pod_payload['coordinator_refusals'] = coordinator_refusals
        pod_cfg = {
            'role_holds': role_holds if role_holds is not None else [],
            'paused_agents': paused_agents if paused_agents is not None else [],
        }
        runs_map = orca_runs or {}
        terms_map = orca_terminals or {}
        show_map = orca_terminal_show or {}
        idle_map = orca_terminal_idle or {}
        issues_map = issues if issues is not None else {}
        shipped_set = set(installed_issues or ())
        live_commit_set = set(live_commits or ()) | {f'{num:040x}' for num in shipped_set}
        live_commit_full = {c.ljust(40, '0') for c in live_commit_set}
        if installed_version is not None:
            self.release_json.write_text(json.dumps({
                'version': installed_version, 'source_commit': 'a' * 40, 'source_tree': 'b' * 40,
            }))
        else:
            self.release_json.unlink(missing_ok=True)

        def fake_cmd(args: list[str], *, timeout: int = 30) -> tuple[int, str, str]:
            if args == ['pod', 'status', '--all', '--json']:
                if pod_status_reply is not None:
                    return pod_status_reply
                return 0, json.dumps(pod_payload), ''
            if args == ['pod', 'config', '--json']:
                if pod_config_reply is not None:
                    return pod_config_reply
                return 0, json.dumps(pod_cfg), ''
            if args[:3] == ['orca', 'worktree', 'ps']:
                if orca_ps_reply is not None:
                    return orca_ps_reply
                worktrees = [
                    {'path': wt, 'terminals': terms}
                    for wt, terms in terms_map.items()
                ]
                return _orca_ok({'worktrees': worktrees})
            if args[:3] == ['orca', 'orchestration', 'run-show']:
                rid = args[args.index('--id') + 1]
                if rid in runs_map:
                    val = runs_map[rid]
                    if isinstance(val, tuple):
                        return val
                    return _orca_ok({'run': val})
                return _orca_ok({'run': {'id': rid, 'coordinator_handle': None}})
            if args[:3] == ['orca', 'terminal', 'list'] and '--worktree' not in args:
                return _orca_ok({'terminals': [{'worktreePath': wt, **term} for wt, terms in terms_map.items() for term in terms]})
            if args[:3] == ['orca', 'terminal', 'list']:
                wt_arg = args[args.index('--worktree') + 1]
                wt = wt_arg.removeprefix('path:')
                return _orca_ok({'terminals': terms_map.get(wt, [])})
            if args[:3] == ['orca', 'terminal', 'show']:
                handle = args[args.index('--terminal') + 1]
                if handle in show_map:
                    val = show_map[handle]
                    if isinstance(val, tuple):
                        return val
                    return _orca_ok({'terminal': val})
                return 1, '', 'terminal not found'
            if args[:3] == ['orca', 'terminal', 'wait']:
                handle = args[args.index('--terminal') + 1]
                val = idle_map.get(handle, False)
                if isinstance(val, tuple):
                    return val
                return _orca_ok({'wait': {'satisfied': bool(val), 'blockedReason': None if val else 'busy'}})
            if args[:3] == ['orca', 'orchestration', 'check']:
                return _orca_ok({'messages': []})
            if args[:3] == ['orca', 'agent', 'list']:
                return _orca_ok({'agents': []})
            if args[:3] == ['gh', 'issue', 'view']:
                num = int(args[3])
                if num in issues_map:
                    info = issues_map[num]
                    if info is None:
                        return 1, '', 'gh failed'
                    return 0, json.dumps(info), ''
                return 0, json.dumps({'state': 'OPEN', 'labels': []}), ''
            if args[:3] == ['gh', 'api', 'graphql']:
                match = re.search(r'issue\(number:\s*(\d+)\)', args[4])
                if match is None:
                    raise AssertionError(f'Unexpected graphql args: {args}')
                num = int(match.group(1))
                oid = f'{num:040x}'
                if num in shipped_set:
                    issue_obj = {
                        'number': num, 'state': 'CLOSED',
                        'closedByPullRequestsReferences': {'totalCount': 0, 'nodes': []},
                        'timelineItems': {'nodes': [{'closer': {
                            '__typename': 'PullRequest', 'merged': True,
                            'mergeCommit': {'oid': oid}, 'repository': {'nameWithOwner': 'j3w1/os'},
                        }}]},
                    }
                else:
                    issue_obj = {
                        'number': num, 'state': 'OPEN',
                        'closedByPullRequestsReferences': {'totalCount': 0, 'nodes': []},
                        'timelineItems': {'nodes': []},
                    }
                return 0, json.dumps({'data': {'repository': {'issue': issue_obj}}}), ''
            if args and args[0] == 'git':
                if '--is-shallow-repository' in args:
                    return 0, 'false\n', ''
                if 'rev-parse' in args:
                    prefix = next(a.removeprefix('--disambiguate=') for a in args if a.startswith('--disambiguate='))
                    matches = [sha for sha in live_commit_full if sha.startswith(prefix)]
                    return 0, ('\n'.join(matches) + '\n' if matches else ''), ''
                if 'cat-file' in args:
                    return 0, 'commit\n', ''
                if 'merge-base' in args and '--is-ancestor' in args:
                    commit = args[args.index('--is-ancestor') + 1]
                    return (0 if commit in live_commit_full else 1), '', ''
            raise AssertionError(f'Unexpected command: {args}')

        owner_uid = os.getuid()
        return rs.ResumeStoppedEnv(
            pod_objectives_dir=self.pod_objectives_dir,
            release_json_path=self.release_json,
            run_cmd=fake_cmd,
            owner_uid=owner_uid,
            euid=owner_uid if euid is None else euid,
            installed_version_reader=(lambda: installed_version),
            verify_lead=verify_lead,
            resume_coordinator=resume_coordinator,
            admission_env=sr.StartReadyEnv(state_dir=self.tmp / 'admission', owner_uid=owner_uid,
                                           memory_reader=lambda: (20 * 1024**3, None)),
        )

    def test_dead_seat_no_wait_hermes_case_is_restartable(self):
        self._write_objective_log('issue-740', issue_num=740)
        row = _make_row('issue-740', run='run_740')
        env = self._build_env(
            objectives=[row],
            waits=[],
            paused_agents=['codex'],  # Codex paused must NOT block listing (#863 fallback chain)
            orca_runs={'run_740': {'id': 'run_740', 'coordinator_handle': 'term_dead740'}},
            orca_terminals={row['worktree']: []},
            issues={740: {'state': 'OPEN', 'labels': []}},
        )
        code, res = rs.run_dry_run(env=env)
        self.assertEqual(code, 0)
        self.assertTrue(res['ok'])
        self.assertEqual([item['objective'] for item in res['restartable']], ['issue-740'])
        self.assertEqual(res['restartable'][0]['seat'], 'dead')
        self.assertEqual(res['restartable'][0]['wait_state'], 'no_waits')
        self.assertEqual(res['actionable'], [])
        self.assertEqual(res['stale'], [])
        self.assertEqual(res['excluded'], [])

    def test_quota_exhausted_live_pane_is_restartable_and_passes_refusal_to_resume(self):
        self._write_objective_log('issue-915', issue_num=915)
        row = _make_row('issue-915', run='run_915')
        term = {
            'handle': 'term_quota915',
            'executionHostId': 'local',
            'connected': True,
            'orphaned': False,
            'worktreePath': row['worktree'],
            'agentIdentity': 'codex',
            'preview': ('x' * 1500) + "\nYou've hit your usage limit. Upgrade or wait until reset.\n",
        }
        calls = []

        def fake_resume(wt, **kwargs):
            calls.append((str(wt), kwargs))
            return {
                'ok': True,
                'action': 'replaced_quota_refusal',
                'objective': 'issue-915',
                'run': 'run_915',
                'worktree': str(wt),
                'route': {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'},
                'terminal': {'handle': 'term_new915'},
                'handoff_reason': 'quota_refusal',
            }

        env = self._build_env(
            objectives=[row],
            waits=[],
            orca_runs={'run_915': {'id': 'run_915', 'coordinator_handle': 'term_quota915'}},
            orca_terminals={row['worktree']: [term]},
            orca_terminal_show={'term_quota915': term},
            orca_terminal_idle={'term_quota915': True},
            issues={915: {'state': 'OPEN', 'labels': []}},
            verify_lead=lambda project: 'run_dclead',
            resume_coordinator=fake_resume,
        )
        code, dry = rs.run_dry_run(env=env)
        self.assertEqual(code, 0)
        self.assertEqual([item['objective'] for item in dry['restartable']], ['issue-915'])
        self.assertEqual(dry['restartable'][0]['seat'], 'stopped_quota')
        self.assertEqual(dry['restartable'][0]['refused_agent'], 'codex')
        self.assertIn('usage limit', dry['restartable'][0]['refused_reason'].lower())

        code2, resumed = rs.run_resume_objective('issue-915', env=env)
        self.assertEqual(code2, 0)
        self.assertTrue(resumed['ok'])
        self.assertEqual(resumed['objective'], 'issue-915')
        self.assertEqual(resumed['run'], 'run_915')
        self.assertEqual(resumed['terminal']['handle'], 'term_new915')
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]['objective'], 'issue-915')
        self.assertEqual(calls[0][1]['refused_agent'], 'codex')
        self.assertIn('usage limit', calls[0][1]['refused_reason'].lower())

    def test_dead_seat_with_all_waits_met_is_restartable(self):
        self._write_objective_log('issue-894', issue_num=894)
        row = _make_row('issue-894', run='run_894')
        env = self._build_env(
            objectives=[row],
            waits=[
                _make_wait('issue-894', 'issue', '#876'),
                _make_wait('issue-894', 'release', 'v5.0.276'),
                _make_wait('issue-894', 'release', '#880'),
            ],
            orca_runs={'run_894': {'id': 'run_894', 'coordinator_handle': 'term_gone'}},
            orca_terminals={row['worktree']: []},
            issues={
                894: {'state': 'OPEN', 'labels': []},
                876: {'state': 'CLOSED', 'labels': []},
            },
            installed_version='5.0.280',
            installed_issues={880, 881},
        )
        code, dry = rs.run_dry_run(env=env)
        self.assertEqual(code, 0)
        self.assertEqual([item['objective'] for item in dry['restartable']], ['issue-894'])
        self.assertEqual(dry['restartable'][0]['wait_state'], 'all_met')

    def test_mixed_train_and_legacy_waits_match_watch(self):
        from om_release_waits import RETIRED_RELEASE_WAIT_REASON, ready

        objective, repo, at = 'issue-894', 'j3w1/os', 1797150000
        self._write_objective_log(objective, issue_num=894)
        live_commit = 'c' * 12
        live_commit_full = 'c' * 40
        merge_oid = 'd' * 40
        installed = {'source_commit': 'a' * 40, 'version': '5.0.406'}
        row = pod_reads.Row(objective, repo, worktree='/fixture/issue-894', run='run_894', waits=tuple(
            pod_reads.Wait(objective, kind, value, at) for kind, value in (
                ('issue', f'{repo}#876'), ('release', 'v5.0.406'), ('release', '880'), ('release', live_commit),
            )
        ))

        def run_cmd(args, *, timeout=30):
            if args[:3] == ['gh', 'api', 'graphql']:
                return 0, json.dumps({'data': {'repository': {'issue': {
                    'number': 880, 'state': 'CLOSED',
                    'closedByPullRequestsReferences': {'totalCount': 0, 'nodes': []},
                    'timelineItems': {'nodes': [{'closer': {
                        '__typename': 'PullRequest', 'merged': True,
                        'mergeCommit': {'oid': merge_oid}, 'repository': {'nameWithOwner': repo},
                    }}]},
                }}}}), ''
            if args and args[0] == 'git':
                if '--is-shallow-repository' in args:
                    return 0, 'false\n', ''
                if 'rev-parse' in args:
                    prefix = next(a.removeprefix('--disambiguate=') for a in args if a.startswith('--disambiguate='))
                    found = {live_commit: live_commit_full, merge_oid: merge_oid}.get(prefix)
                    return 0, (f'{found}\n' if found else ''), ''
                if 'cat-file' in args:
                    return 0, 'commit\n', ''
                if 'merge-base' in args:
                    commit = args[args.index('--is-ancestor') + 1]
                    return (0 if commit in (live_commit_full, merge_oid) else 1), '', ''
            raise AssertionError(args)

        env = rs.ResumeStoppedEnv(
            pod_objectives_dir=self.pod_objectives_dir, run_cmd=run_cmd,
            installed_version_reader=lambda: '5.0.406', issue_reader=lambda _: {'state': 'CLOSED'},
        )
        self.assertTrue(ready(row, '5.0.406', at + 1, own_issue=894, shipped={876, 880},
                              owner_answer=lambda _: False, commit_live=lambda c: c == live_commit))
        with patch.object(rs, '_read_installed_release_info', return_value=installed):
            self.assertEqual(rs._evaluate_waits(row, env, {}, {}), ('all_met', None))
            for retired in ('train', 'edge'):
                with self.subTest(retired=retired):
                    old_row = pod_reads.Row(objective, repo, worktree='/fixture/issue-894', run='run_894',
                                            waits=(pod_reads.Wait(objective, 'release', retired, at),))
                    self.assertFalse(ready(old_row, '5.0.406', at + 1, own_issue=894, shipped={894},
                                           owner_answer=lambda _: False))
                    state, detail = rs._evaluate_waits(old_row, env, {}, {})
                    self.assertEqual(state, 'unknown')
                    self.assertIn(RETIRED_RELEASE_WAIT_REASON, detail)

    def test_release_issue_and_commit_waits_prove_merge_containment_and_fail_closed(self):
        import subprocess
        from om_release_waits import (
            CLOSED_WITHOUT_MERGE_REASON,
            RETIRED_RELEASE_WAIT_REASON,
            is_release_wait_git_cmd,
        )

        repo_dir = self.tmp / 'git-os'
        repo_dir.mkdir()
        git_env = {
            **os.environ,
            'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
            'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
        }

        def git(*args):
            res = subprocess.run(['git', '-C', str(repo_dir), *args], env=git_env,
                                 capture_output=True, text=True, check=True)
            return res.stdout.strip()

        git('init', '-b', 'main')
        (repo_dir / 'a.txt').write_text('base\n')
        git('add', 'a.txt')
        git('commit', '-m', 'base')
        c_base = git('rev-parse', 'HEAD')
        (repo_dir / 'a.txt').write_text('pr1\n')
        git('commit', '-am', 'merge pr1')
        c_pr1 = git('rev-parse', 'HEAD')
        (repo_dir / 'a.txt').write_text('pr2\n')
        git('commit', '-am', 'merge pr2')
        c_pr2 = git('rev-parse', 'HEAD')
        (repo_dir / 'a.txt').write_text('release\n')
        git('commit', '-am', 'release head')
        c_rel = git('rev-parse', 'HEAD')

        graphql_replies: dict[int, dict] = {}
        graphql_calls: list[int] = []

        def run_cmd(args, *, timeout=30):
            if args[:3] == ['gh', 'api', 'graphql']:
                self.assertEqual(len(args), 5)
                self.assertEqual(args[3], '-f')
                self.assertIn('closedByPullRequestsReferences(first: 20, includeClosedPrs: true)', args[4])
                match = re.search(r'issue\(number:\s*(\d+)\)', args[4])
                self.assertIsNotNone(match)
                num = int(match.group(1))
                graphql_calls.append(num)
                reply = graphql_replies.get(num)
                if reply is None:
                    return 1, '', 'gh unavailable'
                return 0, json.dumps({'data': {'repository': {'issue': reply}}}), ''
            if is_release_wait_git_cmd(args) and args[4] == str(repo_dir):
                proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
                return proc.returncode, proc.stdout, proc.stderr
            raise AssertionError(f'Unexpected command: {args}')

        def set_installed(commit):
            self.release_json.write_text(json.dumps({
                'version': '5.0.500', 'source_commit': commit, 'source_tree': 'b' * 40,
            }))

        env = rs.ResumeStoppedEnv(
            pod_objectives_dir=self.pod_objectives_dir,
            release_json_path=self.release_json,
            repo_checkout=repo_dir,
            run_cmd=run_cmd,
        )

        def eval_wait(value, rel_cache=None):
            row = pod_reads.Row('issue-12', 'j3w1/os', worktree='/fixture/issue-12', run='run_12',
                                waits=(pod_reads.Wait('issue-12', 'release', value, 100),))
            return rs._evaluate_waits(row, env, {}, {} if rel_cache is None else rel_cache)

        # 1. Commit wait: unmet before installed release contains it, met once contained, unknown when missing locally.
        set_installed(c_base)
        self.assertEqual(eval_wait(c_pr1[:12])[0], 'unmet')
        set_installed(c_rel)
        self.assertEqual(eval_wait(c_pr1[:12]), ('all_met', None))
        self.assertEqual(eval_wait('f' * 40), ('unknown', 'release_commit_unproved:' + 'f' * 40))

        # 2. Issue wait via CLOSED_EVENT.closer (PR): unmet before installed release contains merge, met after.
        graphql_replies[101] = {
            'number': 101, 'state': 'CLOSED',
            'closedByPullRequestsReferences': {'totalCount': 0, 'nodes': []},
            'timelineItems': {'nodes': [{'closer': {
                '__typename': 'PullRequest', 'merged': True,
                'mergeCommit': {'oid': c_pr1}, 'repository': {'nameWithOwner': 'j3w1/os'},
            }}]},
        }
        set_installed(c_base)
        self.assertEqual(eval_wait('#101')[0], 'unmet')
        set_installed(c_rel)
        cache = {}
        self.assertEqual(eval_wait('#101', cache), ('all_met', None))
        # Cached within one pass (at most one GraphQL read per issue).
        before_count = graphql_calls.count(101)
        self.assertEqual(eval_wait('#101', cache), ('all_met', None))
        self.assertEqual(graphql_calls.count(101), before_count)

        # 3. Pod closed issue (closer is null) with multiple merged PRs + an unmerged PR + another repo PR:
        #    ALL same-repo merged PRs must be contained in installed commit; unmerged/other-repo do not count.
        graphql_replies[102] = {
            'number': 102, 'state': 'CLOSED',
            'closedByPullRequestsReferences': {'totalCount': 4, 'nodes': [
                {'merged': True, 'mergeCommit': {'oid': c_pr1}, 'repository': {'nameWithOwner': 'j3w1/os'}},
                {'merged': True, 'mergeCommit': {'oid': c_pr2}, 'repository': {'nameWithOwner': 'j3w1/os'}},
                {'merged': False, 'mergeCommit': None, 'repository': {'nameWithOwner': 'j3w1/os'}},
                {'merged': True, 'mergeCommit': {'oid': 'e' * 40}, 'repository': {'nameWithOwner': 'j3w1/other'}},
            ]},
            'timelineItems': {'nodes': [{'closer': None}]},
        }
        set_installed(c_pr1)
        self.assertEqual(eval_wait('#102')[0], 'unmet')
        set_installed(c_rel)
        self.assertEqual(eval_wait('#102'), ('all_met', None))

        # 4. Closed without any merged PR -> unproved with plain reason.
        graphql_replies[103] = {
            'number': 103, 'state': 'CLOSED',
            'closedByPullRequestsReferences': {'totalCount': 1, 'nodes': [
                {'merged': False, 'mergeCommit': None, 'repository': {'nameWithOwner': 'j3w1/os'}},
            ]},
            'timelineItems': {'nodes': [{'closer': None}]},
        }
        state_103, detail_103 = eval_wait('#103')
        self.assertEqual(state_103, 'unknown')
        self.assertIn(CLOSED_WITHOUT_MERGE_REASON, detail_103)

        # 5. Merge commit missing locally -> unproved (never unmet).
        graphql_replies[104] = {
            'number': 104, 'state': 'CLOSED',
            'closedByPullRequestsReferences': {'totalCount': 0, 'nodes': []},
            'timelineItems': {'nodes': [{'closer': {
                '__typename': 'Commit', 'oid': '9' * 40, 'repository': {'nameWithOwner': 'j3w1/os'},
            }}]},
        }
        self.assertEqual(eval_wait('#104'), ('unknown', 'release_commit_unproved:104'))

        # 6. Retired train/edge wait words -> unknown with plain reason, even beside an open issue wait.
        for retired in ('train', 'edge'):
            st_r, det_r = eval_wait(retired)
            self.assertEqual(st_r, 'unknown')
            self.assertIn(RETIRED_RELEASE_WAIT_REASON, det_r)
        mixed_retired_row = pod_reads.Row(
            'issue-12', 'j3w1/os', worktree='/fixture/issue-12', run='run_12',
            waits=(
                pod_reads.Wait('issue-12', 'issue', '#999', 100),
                pod_reads.Wait('issue-12', 'release', 'train', 100),
            ),
        )
        env_with_open = rs.ResumeStoppedEnv(
            pod_objectives_dir=self.pod_objectives_dir,
            release_json_path=self.release_json,
            repo_checkout=repo_dir,
            run_cmd=run_cmd,
            issue_reader=lambda _: {'state': 'OPEN'},
        )
        st_m, det_m = rs._evaluate_waits(mixed_retired_row, env_with_open, {}, {})
        self.assertEqual(st_m, 'unknown')
        self.assertIn(RETIRED_RELEASE_WAIT_REASON, det_m)

        # 7. Short commit waits resolve objects only (never a branch or tag named like a hex prefix, nor a tree).
        existing_prefixes = {sha[:7] for sha in (c_base, c_pr1, c_pr2, c_rel)}
        branch_hex = next(f'deadb{i:02x}' for i in range(256) if f'deadb{i:02x}' not in existing_prefixes)
        tag_hex = next(f'cafeb{i:02x}' for i in range(256) if f'cafeb{i:02x}' not in existing_prefixes)
        git('branch', branch_hex, c_base)
        git('tag', tag_hex, c_base)
        c_tree = git('rev-parse', f'{c_base}^{{tree}}')
        set_installed(c_rel)
        self.assertEqual(eval_wait(branch_hex), ('unknown', 'release_commit_unproved:' + branch_hex))
        self.assertEqual(eval_wait(tag_hex), ('unknown', 'release_commit_unproved:' + tag_hex))
        self.assertEqual(eval_wait(c_tree), ('unknown', 'release_commit_unproved:' + c_tree))

        # 8. Multi-PR issue with one unmet merge and one missing object returns unproved in EITHER order.
        set_installed(c_base)
        for idx, nodes in enumerate((
            [
                {'merged': True, 'mergeCommit': {'oid': c_pr2}, 'repository': {'nameWithOwner': 'j3w1/os'}},
                {'merged': True, 'mergeCommit': {'oid': '8' * 40}, 'repository': {'nameWithOwner': 'j3w1/os'}},
            ],
            [
                {'merged': True, 'mergeCommit': {'oid': '8' * 40}, 'repository': {'nameWithOwner': 'j3w1/os'}},
                {'merged': True, 'mergeCommit': {'oid': c_pr2}, 'repository': {'nameWithOwner': 'j3w1/os'}},
            ],
        ), start=105):
            graphql_replies[idx] = {
                'number': idx, 'state': 'CLOSED',
                'closedByPullRequestsReferences': {'totalCount': 2, 'nodes': nodes},
                'timelineItems': {'nodes': [{'closer': None}]},
            }
            self.assertEqual(eval_wait(f'#{idx}'), ('unknown', f'release_commit_unproved:{idx}'))

        # 9. Malformed GraphQL shapes fail closed as release_issue_evidence_unavailable.
        malformed_cases = (
            {'number': 110, 'state': 'CLOSED', 'closedByPullRequestsReferences': {'totalCount': 0, 'nodes': []},
             'timelineItems': {'nodes': [{}]}},  # missing closer key
            {'number': 111, 'state': 'CLOSED', 'closedByPullRequestsReferences': {'totalCount': 1, 'nodes': [
                {'merged': True, 'mergeCommit': 'not-a-dict', 'repository': {'nameWithOwner': 'j3w1/os'}},
            ]}, 'timelineItems': {'nodes': [{'closer': None}]}},
            {'number': 112, 'state': 'CLOSED', 'closedByPullRequestsReferences': {'totalCount': 2, 'nodes': [
                {'merged': True, 'mergeCommit': {'oid': c_pr1}, 'repository': {'nameWithOwner': 'j3w1/os'}},
            ]}, 'timelineItems': {'nodes': [{'closer': None}]}},
            {'number': 113, 'state': 'CLOSED', 'closedByPullRequestsReferences': {'totalCount': 1, 'nodes': [
                {'merged': 1, 'mergeCommit': {'oid': c_pr1}, 'repository': {'nameWithOwner': 'j3w1/os'}},
            ]}, 'timelineItems': {'nodes': [{'closer': None}]}},
        )
        for bad in malformed_cases:
            num = bad['number']
            graphql_replies[num] = bad
            self.assertEqual(eval_wait(f'#{num}'), ('unknown', f'release_issue_evidence_unavailable:{num}'))

    def test_release_wait_privacy_guard_watch_allowlist_and_shallow_repo(self):
        import om_privacy_gh as privacy_gh
        from om_release_waits import (
            commit_in_release,
            issue_merge_graphql_args,
            release_wait_git_args,
        )

        # 1. Managed gh privacy guard accepts our single-field read-only GraphQL query.
        api_help = (
            'FLAGS\n'
            '  -f, --raw-field key=value   Add a string parameter in key=value format\n'
            '  -F, --field key=value       Add a typed parameter in key=value format\n'
            '  --hostname string           The GitHub hostname for the request\n'
            '\n'
            'INHERITED FLAGS\n'
            '  --help[=true|false]         Show help for command\n'
        )
        gql_args = issue_merge_graphql_args('j3w1/os', 12)
        with (patch.object(privacy_gh, 'read_gh', return_value=api_help),
              patch.dict(os.environ, {'GH_HOST': 'github.com'})):
            self.assertEqual(privacy_gh.gh_args('/fake/gh', gql_args[1:]), gql_args[1:])

        # 2. StartReadyEnv(watch_reservation=True) allows exact release-wait GraphQL & Git probes,
        #    rejects unrelated gh/git commands with 126, and enforces GIT_NO_LAZY_FETCH=1 on git runs.
        repo_dir = self.tmp / 'repo'
        sha_a, sha_b = 'a' * 40, 'b' * 40
        allowed_git = [
            release_wait_git_args(repo_dir, 'rev-parse', '--is-shallow-repository'),
            release_wait_git_args(repo_dir, 'rev-parse', '--disambiguate=' + sha_a[:12]),
            release_wait_git_args(repo_dir, 'cat-file', '-t', sha_a),
            release_wait_git_args(repo_dir, 'merge-base', '--is-ancestor', sha_a, sha_b),
        ]
        rejected = [
            ['gh', 'api', 'graphql', '-f', 'query=mutation { x }'],
            ['gh', 'api', 'graphql', '-f', 'query={ viewer { login } }'],
            ['git', '-C', str(repo_dir), 'show', 'HEAD:CHANGELOG.md'],
            release_wait_git_args(repo_dir, 'fetch', 'origin'),
            release_wait_git_args(repo_dir, 'merge-base', '--is-ancestor', 'refs/heads/main', sha_b),
        ]
        watch_env = sr.StartReadyEnv(watch_reservation=True)
        seen_runs: list[tuple[list[str], dict | None]] = []

        def fake_subproc(cmd, **kw):
            seen_runs.append((list(cmd), kw.get('env')))
            return Mock(returncode=0, stdout='', stderr='')

        with patch('subprocess.run', side_effect=fake_subproc):
            self.assertEqual(watch_env.exec(gql_args)[0], 0)
            for git_cmd in allowed_git:
                self.assertEqual(watch_env.exec(git_cmd)[0], 0)
                self.assertEqual(seen_runs[-1][1].get('GIT_NO_LAZY_FETCH'), '1')
            before = len(seen_runs)
            for bad_cmd in rejected:
                self.assertEqual(watch_env.exec(bad_cmd), (126, '', 'unexpected_watch_reservation_command'))
            self.assertEqual(len(seen_runs), before)

            # ResumeStoppedEnv.exec and _watch_restart_run_cmd also set GIT_NO_LAZY_FETCH=1.
            self.assertEqual(rs.ResumeStoppedEnv().exec(allowed_git[0])[0], 0)
            self.assertEqual(seen_runs[-1][1].get('GIT_NO_LAZY_FETCH'), '1')
            self.assertEqual(rs._watch_restart_run_cmd(lambda *a: ['pod', *a])(allowed_git[0])[0], 0)
            self.assertEqual(seen_runs[-1][1].get('GIT_NO_LAZY_FETCH'), '1')

        # 3. Ambiguous --disambiguate and shallow repository both fail closed as release_commit_unproved.
        def ambiguous_git(*args):
            if args[:1] == ('rev-parse',) and args[1].startswith('--disambiguate='):
                return 0, f'{sha_a}\n{"a" * 39}1\n', ''
            raise AssertionError(args)

        self.assertEqual(commit_in_release(sha_a[:12], sha_b, ambiguous_git), (None, 'release_commit_unproved'))

        def shallow_git(*args):
            if args == ('rev-parse', f'--disambiguate={sha_a}'):
                return 0, f'{sha_a}\n', ''
            if args == ('cat-file', '-t', sha_a):
                return 0, 'commit\n', ''
            if args == ('merge-base', '--is-ancestor', sha_a, sha_b):
                return 1, '', ''
            if args == ('rev-parse', '--is-shallow-repository'):
                return 0, 'true\n', ''
            raise AssertionError(args)

        self.assertEqual(commit_in_release(sha_a, sha_b, shallow_git), (None, 'release_commit_unproved'))

    def test_idle_live_seat_no_wait_is_stale_and_refused_on_resume(self):
        self._write_objective_log('issue-801', issue_num=801)
        row = _make_row('issue-801', run='run_801')
        term = {
            'handle': 'term_idle801',
            'executionHostId': 'local',
            'connected': True,
            'orphaned': False,
            'worktreePath': row['worktree'],
            'agentIdentity': 'codex',
            'preview': 'Ready for next instruction.',
        }
        called = []
        env = self._build_env(
            objectives=[row],
            waits=[],
            orca_runs={'run_801': {'id': 'run_801', 'coordinator_handle': 'term_idle801'}},
            orca_terminals={row['worktree']: [term]},
            orca_terminal_show={'term_idle801': term},
            orca_terminal_idle={'term_idle801': True},
            issues={801: {'state': 'OPEN', 'labels': []}},
            verify_lead=lambda project: 'run_dclead',
            resume_coordinator=lambda *a, **kw: called.append(1),
        )
        code, dry = rs.run_dry_run(env=env)
        self.assertEqual(code, 0)
        self.assertEqual(dry['restartable'], [])
        self.assertEqual([item['objective'] for item in dry['stale']], ['issue-801'])

        code2, res = rs.run_resume_objective('issue-801', env=env)
        self.assertEqual(code2, 3)
        self.assertEqual(res['code'], 'seat_already_live')
        self.assertEqual(called, [])

    def test_idle_live_seat_all_waits_met_is_actionable_and_never_duplicated(self):
        self._write_objective_log('issue-802', issue_num=802)
        row = _make_row('issue-802', run='run_802')
        term = {
            'handle': 'term_idle802',
            'executionHostId': 'local',
            'connected': True,
            'orphaned': False,
            'worktreePath': row['worktree'],
            'agentIdentity': 'codex',
            'preview': 'Waiting for wake.',
        }
        called = []
        env = self._build_env(
            objectives=[row],
            waits=[_make_wait('issue-802', 'issue', '800')],
            orca_runs={'run_802': {'id': 'run_802', 'coordinator_handle': 'term_idle802'}},
            orca_terminals={row['worktree']: [term]},
            orca_terminal_show={'term_idle802': term},
            orca_terminal_idle={'term_idle802': True},
            issues={
                802: {'state': 'OPEN', 'labels': []},
                800: {'state': 'CLOSED', 'labels': []},
            },
            verify_lead=lambda project: 'run_dclead',
            resume_coordinator=lambda *a, **kw: called.append(1),
        )
        code, dry = rs.run_dry_run(env=env)
        self.assertEqual(code, 0)
        self.assertEqual(dry['restartable'], [])
        self.assertEqual([item['objective'] for item in dry['actionable']], ['issue-802'])

        code2, res = rs.run_resume_objective('issue-802', env=env)
        self.assertEqual(code2, 3)
        self.assertEqual(res['code'], 'seat_already_live')
        self.assertEqual(called, [])

    def test_live_busy_seat_is_active_excluded_and_refused(self):
        self._write_objective_log('issue-803', issue_num=803)
        row = _make_row('issue-803', run='run_803')
        term = {
            'handle': 'term_busy803',
            'executionHostId': 'local',
            'connected': True,
            'orphaned': False,
            'worktreePath': row['worktree'],
            'agentIdentity': 'codex',
            'agentWait': {'state': 'running'},
            'preview': 'Running tests...',
        }
        env = self._build_env(
            objectives=[row],
            waits=[],
            orca_runs={'run_803': {'id': 'run_803', 'coordinator_handle': 'term_busy803'}},
            orca_terminals={row['worktree']: [term]},
            orca_terminal_show={'term_busy803': term},
            orca_terminal_idle={'term_busy803': False},
            issues={803: {'state': 'OPEN', 'labels': []}},
            verify_lead=lambda project: 'run_dclead',
        )
        code, dry = rs.run_dry_run(env=env)
        self.assertEqual(code, 0)
        self.assertEqual(dry['restartable'], [])
        self.assertEqual(dry['excluded'][0]['status'], 'active')

        code2, res = rs.run_resume_objective('issue-803', env=env)
        self.assertEqual(code2, 3)
        self.assertEqual(res['code'], 'seat_already_live')

    def test_unmet_waits_excluded_and_refused(self):
        cases = [
            ('issue-open', 'issue', '900'),
            ('release-ver', 'release', '5.0.290'),
            ('release-issue', 'release', '#901'),
            ('owner-wait', 'owner', 'j3w1'),
            ('designer-wait', 'designer', 'review'),
            ('parked-wait', 'parked', 'later'),
        ]
        for obj, wtype, wval in cases:
            with self.subTest(wait=f'{wtype}:{wval}'):
                self._write_objective_log(obj, text=f'Task {obj}')
                row = _make_row(obj, run=f'run_{obj.replace("-", "_")}')
                env = self._build_env(
                    objectives=[row],
                    waits=[_make_wait(obj, wtype, wval)],
                    orca_runs={row['run']: {'id': row['run'], 'coordinator_handle': None}},
                    orca_terminals={row['worktree']: []},
                    issues={900: {'state': 'OPEN', 'labels': []}},
                    installed_version='5.0.280',
                    installed_issues={880},
                    verify_lead=lambda project: 'run_dclead',
                )
                code, dry = rs.run_dry_run(env=env)
                self.assertEqual(code, 0)
                self.assertEqual(dry['restartable'], [])
                self.assertEqual(dry['excluded'][0]['status'], 'waiting')

                code2, res = rs.run_resume_objective(obj, env=env)
                self.assertEqual(code2, 3)
                self.assertEqual(res['code'], 'waits_unmet')

    def test_holds_block_restart_and_refuse_execution(self):
        # 1) GitHub on-hold:j3w1 label
        self._write_objective_log('issue-810', issue_num=810)
        row = _make_row('issue-810', run='run_810')
        env = self._build_env(
            objectives=[row],
            waits=[],
            orca_runs={'run_810': {'id': 'run_810', 'coordinator_handle': None}},
            orca_terminals={row['worktree']: []},
            issues={810: {'state': 'OPEN', 'labels': [{'name': 'on-hold:j3w1'}]}},
            verify_lead=lambda project: 'run_dclead',
        )
        code, dry = rs.run_dry_run(env=env)
        self.assertEqual(code, 0)
        self.assertEqual(dry['restartable'], [])
        self.assertEqual(dry['excluded'][0]['status'], 'held')

        code2, res = rs.run_resume_objective('issue-810', env=env)
        self.assertEqual(code2, 3)
        self.assertEqual(res['code'], 'objective_held')

        # 2) Pod implement role hold
        self._write_objective_log('issue-811', issue_num=811)
        row2 = _make_row('issue-811', run='run_811')
        env2 = self._build_env(
            objectives=[row2],
            waits=[],
            role_holds=[{'role': 'implement', 'owner': 'j3w1', 'reason': 'freeze'}],
            orca_runs={'run_811': {'id': 'run_811', 'coordinator_handle': None}},
            orca_terminals={row2['worktree']: []},
            issues={811: {'state': 'OPEN', 'labels': []}},
            verify_lead=lambda project: 'run_dclead',
        )
        code3, dry2 = rs.run_dry_run(env=env2)
        self.assertEqual(code3, 0)
        self.assertEqual(dry2['restartable'], [])
        self.assertEqual(dry2['excluded'][0]['status'], 'held')

        code4, res2 = rs.run_resume_objective('issue-811', env=env2)
        self.assertEqual(code4, 3)
        self.assertEqual(res2['code'], 'objective_held')

    def test_wait_and_on_hold_prefix_labels_block_restart_and_refuse_execution(self):
        for offset, label in enumerate(('wait:date', 'wait:upstream', 'wait:event', 'on-hold:other'), start=812):
            with self.subTest(label=label):
                obj = f'issue-{offset}'
                self._write_objective_log(obj, issue_num=offset)
                row = _make_row(obj, run=f'run_{offset}')
                env = self._build_env(
                    objectives=[row],
                    waits=[],
                    orca_runs={f'run_{offset}': {'id': f'run_{offset}', 'coordinator_handle': None}},
                    orca_terminals={row['worktree']: []},
                    issues={offset: {'state': 'OPEN', 'labels': [{'name': label}]}},
                    verify_lead=lambda project: 'run_dclead',
                )
                code, dry = rs.run_dry_run(env=env)
                self.assertEqual(code, 0)
                self.assertEqual(dry['restartable'], [])
                self.assertEqual(dry['excluded'][0]['status'], 'held')
                self.assertEqual(dry['excluded'][0]['reason'], label)

                code2, res = rs.run_resume_objective(obj, env=env)
                self.assertEqual(code2, 3)
                self.assertEqual(res['code'], 'objective_held')

    def test_a_wait_on_a_name_shared_by_two_other_repositories_holds_no_seat_here(self):
        """Dec 24, 07:16: one such wait made `coordinators resume-all` hold 33 of 38 coordinators."""
        self._write_objective_log('issue-818', issue_num=818)
        row = _make_row('issue-818', run='run_818')
        shared = [dict(_make_row('issue-7', run=run), repository=repository, worktree='/w/' + run)
                  for run, repository in (('run_7001', 'j3w1/pod'), ('run_7002', 'j3w1/theme'))]
        env = self._build_env(
            objectives=[row, *shared],
            waits=[_make_wait('issue-7', 'parked', 'later')],
            orca_runs={'run_818': {'id': 'run_818', 'coordinator_handle': None}},
            orca_terminals={row['worktree']: []},
            issues={818: {'state': 'OPEN', 'labels': []}},
            verify_lead=lambda project: 'run_dclead',
        )
        code, dry = rs.run_dry_run(env=env)
        self.assertEqual((code, [item['objective'] for item in dry['restartable']], dry['excluded']), (0, ['issue-818'], []))

    def test_the_lead_is_not_told_to_restart_a_job_that_nothing_proves_had_a_coordinator(self):
        rows = [_make_row('issue-820', run='run_820'), _make_row('no-run', run=None)]
        for row in rows:
            self._write_objective_log(row['objective'], issue_num=820)
        env = self._build_env(
            objectives=rows, waits=[], orca_runs={'run_820': {'id': 'run_820', 'coordinator_handle': None}},
            orca_terminals={row['worktree']: [] for row in rows}, issues={820: {'state': 'OPEN', 'labels': []}},
            verify_lead=lambda project: 'run_dclead')
        self.assertEqual(sorted(item['objective'] for item in rs.classify_objectives(env=env)['restartable']), ['issue-820', 'no-run'])

    def test_unavailable_seat_and_unknown_wait_evidence_fail_closed(self):
        # 1) Orca seat evidence unavailable
        self._write_objective_log('issue-820', issue_num=820)
        row = _make_row('issue-820', run='run_820')
        env = self._build_env(
            objectives=[row],
            waits=[],
            orca_ps_reply=(1, '', 'orca daemon unreachable'),
            issues={820: {'state': 'OPEN', 'labels': []}},
            verify_lead=lambda project: 'run_dclead',
        )
        code, dry = rs.run_dry_run(env=env)
        self.assertEqual(code, 0)
        self.assertEqual(dry['restartable'], [])
        self.assertEqual(dry['excluded'][0]['status'], 'unknown')

        code2, res = rs.run_resume_objective('issue-820', env=env)
        self.assertEqual(code2, 3)
        self.assertEqual(res['code'], 'evidence_unavailable')

        # 2) Unknown waits (Row.waits is None due to an unreadable log of the same name in another repo)
        other_problem = {'objective': 'issue-820', 'repository': 'j3w1--other', 'problem': 'corrupt'}
        env2 = self._build_env(
            objectives=[row, other_problem],
            waits=[],
            orca_runs={'run_820': {'id': 'run_820', 'coordinator_handle': None}},
            orca_terminals={row['worktree']: []},
            issues={820: {'state': 'OPEN', 'labels': []}},
            verify_lead=lambda project: 'run_dclead',
        )
        code3, dry2 = rs.run_dry_run(env=env2)
        self.assertEqual(code3, 0)
        self.assertEqual(dry2['restartable'], [])
        self.assertEqual(dry2['excluded'][0]['status'], 'unknown')
        code4, res2 = rs.run_resume_objective('issue-820', env=env2)
        self.assertEqual(code4, 3)
        self.assertEqual(res2['code'], 'evidence_unavailable')

        # 3) Unreadable installed version for release wait
        env3 = self._build_env(
            objectives=[row],
            waits=[_make_wait('issue-820', 'release', '5.0.276')],
            orca_runs={'run_820': {'id': 'run_820', 'coordinator_handle': None}},
            orca_terminals={row['worktree']: []},
            issues={820: {'state': 'OPEN', 'labels': []}},
            installed_version=None,
            verify_lead=lambda project: 'run_dclead',
        )
        code5, dry3 = rs.run_dry_run(env=env3)
        self.assertEqual(code5, 0)
        self.assertEqual(dry3['restartable'], [])
        self.assertEqual(dry3['excluded'][0]['status'], 'unknown')

        # 4) Unavailable GitHub issue evidence for issue wait
        env4 = self._build_env(
            objectives=[row],
            waits=[_make_wait('issue-820', 'issue', '821')],
            orca_runs={'run_820': {'id': 'run_820', 'coordinator_handle': None}},
            orca_terminals={row['worktree']: []},
            issues={820: {'state': 'OPEN', 'labels': []}, 821: None},
            verify_lead=lambda project: 'run_dclead',
        )
        code6, dry4 = rs.run_dry_run(env=env4)
        self.assertEqual(code6, 0)
        self.assertEqual(dry4['restartable'], [])
        self.assertEqual(dry4['excluded'][0]['status'], 'unknown')

    def test_lead_authority_and_root_refusal(self):
        self._write_objective_log('issue-830', issue_num=830)
        row = _make_row('issue-830', run='run_830')

        # Root refused for --dry-run and --objective
        env_root = self._build_env(objectives=[row], euid=0)
        code_r1, res_r1 = rs.run_dry_run(env=env_root)
        self.assertEqual(code_r1, 3)
        self.assertEqual(res_r1['code'], 'root_forbidden')
        code_r2, res_r2 = rs.run_resume_objective('issue-830', env=env_root)
        self.assertEqual(code_r2, 3)
        self.assertEqual(res_r2['code'], 'root_forbidden')

        # Non-lead refused for --objective
        def deny_lead(project):
            raise rs.sr.StartReadyRefused('lead_authority_required', 'Not the live lead.')

        env_non_lead = self._build_env(
            objectives=[row],
            orca_runs={'run_830': {'id': 'run_830', 'coordinator_handle': None}},
            orca_terminals={row['worktree']: []},
            issues={830: {'state': 'OPEN', 'labels': []}},
            verify_lead=deny_lead,
        )
        code_nl, res_nl = rs.run_resume_objective('issue-830', env=env_non_lead)
        self.assertEqual(code_nl, 3)
        self.assertEqual(res_nl['code'], 'lead_authority_required')

    def test_recheck_before_execution_refuses_when_seat_becomes_live(self):
        self._write_objective_log('issue-840', issue_num=840)
        row = _make_row('issue-840', run='run_840')
        live_term = {
            'handle': 'term_live840',
            'executionHostId': 'local',
            'connected': True,
            'orphaned': False,
            'worktreePath': row['worktree'],
            'agentIdentity': 'codex',
            'preview': 'Working...',
        }
        state = {'live': False}
        called = []

        env = self._build_env(
            objectives=[row],
            waits=[],
            orca_runs={'run_840': {'id': 'run_840', 'coordinator_handle': 'term_live840'}},
            orca_terminals={row['worktree']: []},
            orca_terminal_show={'term_live840': live_term},
            orca_terminal_idle={'term_live840': False},
            issues={840: {'state': 'OPEN', 'labels': []}},
            verify_lead=lambda project: 'run_dclead',
            resume_coordinator=lambda *a, **kw: called.append(1),
        )
        orig_cmd = env.run_cmd

        def dynamic_cmd(args, *, timeout=30):
            if args[:3] == ['orca', 'terminal', 'list'] and state['live']:
                return _orca_ok({'terminals': [live_term]})
            return orig_cmd(args, timeout=timeout)

        env.run_cmd = dynamic_cmd
        code1, dry = rs.run_dry_run(env=env)
        self.assertEqual(code1, 0)
        self.assertEqual([item['objective'] for item in dry['restartable']], ['issue-840'])

        state['live'] = True
        code2, res = rs.run_resume_objective('issue-840', env=env)
        self.assertEqual(code2, 3)
        self.assertEqual(res['code'], 'seat_already_live')
        self.assertEqual(called, [])

    def test_resume_coordinator_passes_objective_to_pod_status(self):
        seen = []

        def fake_run_pod(args, *, cwd=None, timeout=10.0):
            seen.append((list(args), cwd, timeout))
            return {'state': 'open', 'objective': 'issue-894', 'run': 'run_894'}

        with patch.object(launch, '_run_pod', side_effect=fake_run_pod):
            status = launch._read_worktree_pod_status('/home/j3w1/worktrees/os/issue-894', objective='issue-894')
        self.assertEqual(status['objective'], 'issue-894')
        self.assertEqual(seen[0][0], ['status', '--local', '--objective', 'issue-894', '--json'])

        # Without objective, keeps existing args
        seen.clear()
        with patch.object(launch, '_run_pod', side_effect=fake_run_pod):
            launch._read_worktree_pod_status('/home/j3w1/worktrees/os/issue-894')
        self.assertEqual(seen[0][0], ['status', '--local', '--json'])

    def test_resume_coordinator_four_open_objectives_resumes_named_one(self):
        """#915 c2: four open objectives naming the same worktree resume the named objective."""
        wt = '/home/j3w1/worktrees/os/issue-886'
        open_objs = {
            'issue-886-1': {'state': 'open', 'objective': 'issue-886-1', 'run': 'run_8861'},
            'issue-886-2': {'state': 'open', 'objective': 'issue-886-2', 'run': 'run_8862'},
            'issue-886-3': {'state': 'open', 'objective': 'issue-886-3', 'run': 'run_8863'},
            'issue-886-4': {'state': 'open', 'objective': 'issue-886-4', 'run': 'run_8864'},
        }
        pod_calls = []

        def fake_run_pod(args, *, cwd=None, timeout=10.0):
            pod_calls.append(list(args))
            if '--objective' not in args:
                raise launch.Refused('objective_unclear', detail='4 open objectives name this worktree.')
            obj_id = args[args.index('--objective') + 1]
            return dict(open_objs[obj_id])

        route = {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'}
        selection = {'selected': route, 'skips': []}
        launch_calls = []

        def fake_launch(worktree, selected_route, **kwargs):
            launch_calls.append((str(worktree), dict(selected_route)))
            return {
                'terminal': {'handle': 'term_new_8863', 'worktreePath': str(worktree)},
                'placement': {'worktree': str(worktree)},
                'route': dict(selected_route),
            }

        @contextlib.contextmanager
        def noop_lock(_wt):
            yield

        with patch.object(launch, '_normalize_coordinator_worktree', return_value=pathlib.Path(wt)), \
                patch.object(launch, '_is_registered_repo', return_value=True), \
                patch.object(launch, '_coordinator_worktree_lock', side_effect=noop_lock), \
                patch.object(launch, '_run_pod', side_effect=fake_run_pod), \
                patch.object(launch, '_run_coordinator_holder', return_value=None), \
                patch.object(launch, '_worktree_coordinator_panes', return_value=[]), \
                patch.object(launch, 'select_coordinator_launch_route', return_value=selection), \
                patch.object(launch, '_preflight_coordinator_agy', return_value=None), \
                patch.object(launch, '_launch_coordinator_pane', side_effect=fake_launch), \
                patch.object(launch, '_verify_coordinator_replacement', return_value=({'route': dict(route)}, None)), \
                patch.object(launch, '_local_call', return_value={
                    'terminal': {'handle': 'term_new_8863', 'worktreePath': wt, 'connected': True, 'executionHostId': 'local'},
                    'wait': {'satisfied': True}, 'agents': [], 'terminals': [], 'totalCount': 0, 'truncated': False,
                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                }):
            # Without --objective, 4 open objectives refuse with coordinator_objective_missing
            with self.assertRaises(launch.Refused) as ctx:
                launch.resume_coordinator(wt, send_prompt=False, wait_ms=1)
            self.assertEqual(ctx.exception.code, 'coordinator_objective_missing')

            # With --objective issue-886-3, resumes the exact named objective and Run
            res = launch.resume_coordinator(wt, objective='issue-886-3', send_prompt=False, wait_ms=1)

        self.assertTrue(res['ok'], res)
        self.assertEqual(res['objective'], 'issue-886-3')
        self.assertEqual(res['run'], 'run_8863')
        self.assertEqual(res['resume_command'], 'pod resume --objective issue-886-3')
        self.assertIn(['status', '--local', '--objective', 'issue-886-3', '--json'], pod_calls)
        self.assertEqual(len(launch_calls), 1)

    def test_parse_args_strict_flags(self):
        self.assertEqual(rs.parse_args(['--dry-run']), ('dry_run', None, None))
        self.assertEqual(rs.parse_args(['--objective', 'issue-894']), ('resume', 'issue-894', None))
        self.assertEqual(rs.parse_args(['--objective=issue-894']), ('resume', 'issue-894', None))
        for bad in ([], ['--dry-run', '--objective', 'issue-894'], ['--json'], ['--objective', 'BAD!'], ['apply']):
            mode, obj, err = rs.parse_args(bad)
            self.assertIsNone(mode, bad)
            self.assertIsNotNone(err, bad)

    def test_coordinators_resume_all_reports_reused_launched_held_and_is_idempotent(self):
        """#924 c4/c5: resume-all reports one line per objective (reused, launched, held) and running twice changes nothing."""
        self._write_objective_log('issue-916', issue_num=916)
        self._write_objective_log('issue-919', issue_num=919)
        self._write_objective_log('issue-663', issue_num=663)
        row_restored = _make_row('issue-916', run='run_916')
        row_fresh = _make_row('issue-919', run='run_919')
        row_held = _make_row('issue-663', run='run_663')

        neon_route = {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'}
        # Simulated mutable seat state across two resume-all invocations:
        # Run 1: issue-916 adopts restored pane (prompt_sent=True), issue-919 launches Neon pane.
        # Run 2: both are now live/active -> resume-all changes nothing (0 launches, 0 prompts).
        seat_state = {'issue-916': 'restored', 'issue-919': 'dead'}
        mutations = []

        def fake_resumer(worktree, *, objective=None):
            st = seat_state[objective]
            if st == 'restored':
                seat_state[objective] = 'live_idle_holder'
                mutations.append(('adopt', objective))
                return {
                    'ok': True,
                    'action': 'reuse_restored',
                    'objective': objective,
                    'run': 'run_916',
                    'worktree': worktree,
                    'route': dict(neon_route),
                    'terminal': {'handle': 'term_7614691e'},
                    'prompt_sent': True,
                    'closed_bare_shells': [],
                }
            if st == 'live_idle_holder':
                return {
                    'ok': True,
                    'action': 'reuse_idle',
                    'objective': objective,
                    'run': 'run_916',
                    'worktree': worktree,
                    'route': dict(neon_route),
                    'terminal': {'handle': 'term_7614691e'},
                    'prompt_sent': False,
                    'closed_bare_shells': [],
                }
            if st == 'dead':
                seat_state[objective] = 'live_working'
                mutations.append(('launch', objective))
                return {
                    'ok': True,
                    'action': 'resumed',
                    'handoff_reason': 'fresh_resume',
                    'objective': objective,
                    'run': 'run_919',
                    'worktree': worktree,
                    'route': dict(neon_route),
                    'terminal': {'handle': 'term_new919'},
                    'prompt_sent': True,
                    'closed_bare_shells': [],
                }
            raise launch.Refused('coordinator_active', detail='Active coordinator term_new919 is still working in this worktree.')

        env = self._build_env(
            objectives=[row_restored, row_fresh, row_held],
            waits=[],
            issues={
                916: {'state': 'OPEN', 'labels': []},
                919: {'state': 'OPEN', 'labels': []},
                663: {'state': 'OPEN', 'labels': [{'name': 'on-hold:j3w1'}]},
            },
            verify_lead=lambda project: 'run_dclead',
            resume_coordinator=fake_resumer,
        )

        # First run: issue-663 held, issue-916 reused (adopted), issue-919 launched.
        code1, res1 = rs.run_resume_all(env=env)
        self.assertEqual(code1, 0)
        self.assertTrue(res1['ok'])
        by_obj1 = {r['objective']: r for r in res1['results']}
        self.assertEqual(by_obj1['issue-663']['outcome'], 'held')
        self.assertEqual(by_obj1['issue-663']['reason'], 'on-hold:j3w1')
        self.assertEqual(by_obj1['issue-916']['outcome'], 'reused')
        self.assertEqual(by_obj1['issue-916']['reason'], 'restored_pane_adopted')
        self.assertEqual(by_obj1['issue-919']['outcome'], 'launched')
        self.assertEqual(by_obj1['issue-919']['reason'], 'fresh_resume')
        self.assertEqual(mutations, [('adopt', 'issue-916'), ('launch', 'issue-919')])

        text1 = rs.render_resume_all_text(res1)
        lines1 = text1.splitlines()
        self.assertEqual(len(lines1), 4)  # header + 1 line per objective
        self.assertIn('issue-663: held (on-hold:j3w1)', text1)
        self.assertIn('issue-916: reused (restored_pane_adopted; antigravity/gemini-4-neon/medium; term_7614691e)', text1)
        self.assertIn('issue-919: launched (fresh_resume; antigravity/gemini-4-neon/medium; term_new919)', text1)

        # Second run (idempotence): ZERO new mutations, issue-916 & issue-919 both report reused, issue-663 held.
        mutations.clear()
        code2, res2 = rs.run_resume_all(env=env)
        self.assertEqual(code2, 0)
        self.assertEqual(mutations, [])
        by_obj2 = {r['objective']: r for r in res2['results']}
        self.assertEqual(by_obj2['issue-663']['outcome'], 'held')
        self.assertEqual(by_obj2['issue-916']['outcome'], 'reused')
        self.assertEqual(by_obj2['issue-916']['reason'], 'already_live_idle')
        self.assertFalse(by_obj2['issue-916']['prompt_sent'])
        self.assertEqual(by_obj2['issue-919']['outcome'], 'reused')
        self.assertEqual(by_obj2['issue-919']['reason'], 'already_active')

    def test_coordinators_resume_all_parse_args_and_guards(self):
        self.assertEqual(rs.parse_resume_all_args([]), (False, False, None))
        self.assertEqual(rs.parse_resume_all_args(['--dry-run']), (True, False, None))
        self.assertEqual(rs.parse_resume_all_args(['--dry-run', '--json']), (True, True, None))
        for bad in (['--dry-run', '--dry-run'], ['--json', '--json'], ['apply'], ['--objective', 'issue-1']):
            _, _, err = rs.parse_resume_all_args(bad)
            self.assertIsNotNone(err, bad)

        # Root refused even for --dry-run
        env_root = self._build_env(objectives=[], euid=0)
        code_r, res_r = rs.run_resume_all(dry_run=True, env=env_root)
        self.assertEqual(code_r, 3)
        self.assertEqual(res_r['code'], 'root_forbidden')

        # --dry-run CLI & --json output
        self._write_objective_log('issue-925', issue_num=925)
        row = _make_row('issue-925', run='run_925')
        restored = {
            'handle': 'term_rest925',
            'executionHostId': 'local',
            'connected': True,
            'orphaned': False,
            'worktreePath': row['worktree'],
            'agentIdentity': 'antigravity',
            'title': 'Coordinator │ neon/med',
        }
        env_dry = self._build_env(
            objectives=[row],
            waits=[],
            orca_runs={'run_925': {'id': 'run_925', 'coordinator_handle': None}},
            orca_terminals={row['worktree']: [restored]},
            orca_terminal_show={'term_rest925': restored},
            orca_terminal_idle={'term_rest925': True},
            issues={925: {'state': 'OPEN', 'labels': []}},
        )
        orig_cmd = env_dry.run_cmd

        def cmd_with_workers(args, *, timeout=30):
            if args[:3] == ['orca', 'orchestration', 'worker-list']:
                return _orca_ok({'workers': []})
            return orig_cmd(args, timeout=timeout)

        env_dry.run_cmd = cmd_with_workers
        buf = io.StringIO()
        with patch('sys.stdout', buf):
            rc = rs.resume_all_main(['--dry-run', '--json'], env=env_dry)
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed['dry_run'])
        self.assertEqual(parsed['results'][0]['outcome'], 'reused')
        self.assertEqual(parsed['results'][0]['reason'], 'restored_pane_to_adopt')

    def test_c6_dead_sidebar_rows_detected_pruned_or_reported(self):
        """#924 c6: dead sidebar rows (kind=terminal, state=done, places=[]) are pruned when supported or reported without touching live rows."""
        dead_id = 'dead-session-1'
        live_id = 'live-session-1'
        wt = '/home/j3w1/worktrees/os/sample-691'

        def fake_cmd(args, *, timeout=30):
            if args[:3] == ['orca', 'agent', 'list']:
                return _orca_ok({'agents': [
                    {'orcaSessionId': dead_id, 'kind': 'terminal', 'state': 'done', 'hostId': 'local',
                     'repo': 'os', 'workspace': 'sample-691', 'worktreeId': f'repo::{wt}',
                     'title': 'Coordinator │ neon/med │ #691'},
                    {'orcaSessionId': live_id, 'kind': 'terminal', 'state': 'done', 'hostId': 'local',
                     'repo': 'os', 'workspace': 'sample-691', 'worktreeId': f'repo::{wt}',
                     'title': 'Coordinator │ neon/med │ #691'},
                ]})
            if args[:3] == ['orca', 'agent', 'show']:
                sid = args[3]
                if sid == dead_id:
                    return _orca_ok({'orcaSessionId': dead_id, 'kind': 'terminal', 'places': []})
                return _orca_ok({'orcaSessionId': live_id, 'kind': 'terminal', 'places': [{'handle': 'term_live1'}]})
            return (1, '', 'unexpected')

        # 1. Without a supported Orca CLI prune command, reports dead row and unsupported_reason, never touching live row.
        env_ro = rs.ResumeStoppedEnv(run_cmd=fake_cmd)
        rep = rs.prune_dead_sidebar_rows(worktrees={wt}, dry_run=False, env=env_ro)
        self.assertTrue(rep['available'])
        self.assertEqual(rep['count'], 1)
        self.assertEqual(rep['pruned'], [])
        self.assertEqual([r['orcaSessionId'] for r in rep['remaining']], [dead_id])
        self.assertEqual(rep['unsupported_reason'], 'orca_cli_no_dead_agent_prune')

        # 2. When a supported prune hook is provided, prunes only the dead row.
        pruned_ids = []
        env_prune = rs.ResumeStoppedEnv(run_cmd=fake_cmd, prune_dead_sidebar_row=lambda item: pruned_ids.append(item['orcaSessionId']) or True)
        rep2 = rs.prune_dead_sidebar_rows(worktrees={wt}, dry_run=False, env=env_prune)
        self.assertEqual(rep2['count'], 1)
        self.assertEqual([r['orcaSessionId'] for r in rep2['pruned']], [dead_id])
        self.assertEqual(rep2['remaining'], [])
        self.assertIsNone(rep2['unsupported_reason'])
        self.assertEqual(pruned_ids, [dead_id])

    def test_c7_unread_mail_wakes_idle_resumed_coordinator_and_flags_stalled(self):
        """#924 c7: unread Run mail wakes idle bound coordinator on resume-all and flags stalled when >= 15m old."""
        self._write_objective_log('issue-916', issue_num=916)
        row = _make_row('issue-916', run='run_916')
        now_ts = 1_800_000_000.0
        sent_wakes = []

        def fake_resumer(worktree, *, objective=None):
            return {
                'ok': True,
                'action': 'reuse_idle',
                'objective': objective,
                'run': 'run_916',
                'worktree': worktree,
                'route': {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'},
                'terminal': {'handle': 'term_live916'},
                'prompt_sent': False,
                'closed_bare_shells': [],
            }

        env = self._build_env(
            objectives=[row],
            waits=[],
            orca_runs={'run_916': {'id': 'run_916', 'coordinator_handle': 'term_live916'}},
            issues={916: {'state': 'OPEN', 'labels': []}},
            verify_lead=lambda project: 'run_dclead',
            resume_coordinator=fake_resumer,
        )
        env.now = now_ts
        orig_cmd = env.run_cmd

        def cmd_with_mail(args, *, timeout=30):
            if args[:3] == ['orca', 'orchestration', 'check']:
                self.assertIn('--peek', args)
                if '--terminal' not in args:    # Orca's answer outside the folder of the tab (#1304).
                    return (1, json.dumps({'ok': False, 'error': {'code': 'no_active_sender_terminal'}}), '')
                self.assertEqual(args[args.index('--terminal') + 1], 'term_live916')
                # Message created 25 minutes ago -> stalled (>= 15m)
                return _orca_ok({'messages': [{
                    'id': 'msg_unread1',
                    'from_handle': 'term_lead',
                    'created_at': '2027-01-15T07:35:00Z',
                }]})
            if args[:3] == ['orca', 'terminal', 'send']:
                sent_wakes.append(args[args.index('--text') + 1])
                return _orca_ok({'send': {'handle': 'term_live916', 'accepted': True}})
            if args[:3] == ['orca', 'agent', 'list']:
                return _orca_ok({'agents': []})
            return orig_cmd(args, timeout=timeout)

        # Align now_ts to 25 minutes after 2027-01-15T07:35:00Z
        import datetime as _dt
        env.now = _dt.datetime(2027, 1, 15, 8, 0, 0, tzinfo=_dt.timezone.utc).timestamp()
        env.run_cmd = cmd_with_mail

        code, res = rs.run_resume_all(env=env)
        self.assertEqual(code, 0)
        item = res['results'][0]
        self.assertEqual(item['outcome'], 'reused')
        self.assertEqual(item['unread_mail_count'], 1)
        self.assertEqual(item['oldest_unread_minutes'], 25)
        self.assertTrue(item['stalled'])
        self.assertTrue(item['mail_wake_sent'])
        self.assertEqual(len(sent_wakes), 1)
        self.assertIn('orca orchestration check --run run_916 --terminal term_live916', sent_wakes[0])
        text = rs.render_resume_all_text(res)
        self.assertIn('STALLED unread mail 25m', text)
        self.assertIn('mail_wake_sent', text)

    def _busy_coordinator_row(self, failing=None):
        """resume-all over one busy coordinator with one old mail; `failing` is the Orca read that then fails."""
        tried = []

        def busy(worktree, *, objective=None):
            tried.append(objective)
            raise launch.Refused('coordinator_active', detail='The coordinator is still working.')

        self._write_objective_log('issue-916', issue_num=916)
        env = self._build_env(
            objectives=[_make_row('issue-916', run='run_916')], waits=[],
            orca_runs={'run_916': {'id': 'run_916', 'coordinator_handle': 'term_live916'}},
            issues={916: {'state': 'OPEN', 'labels': []}}, verify_lead=lambda project: 'run_dclead',
            resume_coordinator=busy)
        plain, typed = env.run_cmd, []

        def orca(args, *, timeout=30):
            if tried and args[:3] == ['orca', 'orchestration', failing]:
                return 1, json.dumps({'ok': False, 'error': {'code': 'runtime_unavailable'}}), ''
            if args[:3] == ['orca', 'orchestration', 'check']:
                if '--peek' not in args or args[args.index('--terminal') + 1 if '--terminal' in args else 0] != 'term_live916':
                    return 1, json.dumps({'ok': False, 'error': {'code': 'no_active_sender_terminal'}}), ''
                return _orca_ok({'messages': [{'id': 'msg_1', 'created_at': '2026-12-01T00:00:00Z'}]})
            if args[:3] == ['orca', 'terminal', 'send']:
                typed.append(args)
            if args[:3] == ['orca', 'agent', 'list']:
                return _orca_ok({'agents': []})
            return plain(args, timeout=timeout)

        env.run_cmd = orca
        result = rs.run_resume_all(env=env)[1]
        self.assertEqual(typed, [])
        return result['results'][0], rs.render_resume_all_text(result)

    def test_waiting_mail_of_a_busy_coordinator_is_shown_and_nothing_is_typed(self):
        """#1304: a busy coordinator's row names no tab, so the Run says which one to name."""
        item, text = self._busy_coordinator_row()
        self.assertEqual((item['outcome'], item['reason'], item.get('unread_mail_count')), ('reused', 'already_active', 1))
        self.assertNotIn('unreadable', text)

    def test_waiting_mail_that_cannot_be_read_is_never_reported_as_no_mail(self):
        for failing in ('run-show', 'check'):
            with self.subTest(failing=failing):
                item, text = self._busy_coordinator_row(failing)
                self.assertEqual((item['outcome'], item.get('unread_mail')), ('reused', 'unreadable'))
                self.assertNotIn('unread_mail_count', item)
                self.assertIn('unread_mail=unreadable', text)

    def test_c8a_resume_all_dry_run_names_a_sleeping_coordinator_and_its_way_back(self):
        """#924 c8a: resume-all dry-run holds a sleeping coordinator, which only the recovery brings back with its settings."""
        self._write_objective_log('issue-924', issue_num=924)
        row = _make_row('issue-924', run='run_924')
        wt = row['worktree']

        env_dry = self._build_env(
            objectives=[row],
            waits=[],
            orca_runs={'run_924': {'id': 'run_924', 'coordinator_handle': 'term_old924', 'coordinator_pane_key': 'tab1:leaf1'}},
            issues={924: {'state': 'OPEN', 'labels': []}},
        )
        env_dry.seat_observer = lambda _r, _ref: {'state': 'dead'}
        orig_dry = env_dry.run_cmd

        def dry_cmd(args, *, timeout=30):
            if args[:3] == ['orca', 'agent', 'list']:
                return _orca_ok({'agents': [{
                    'orcaSessionId': 'sess-sleep-1',
                    'kind': 'terminal',
                    'agent': 'antigravity',
                    'state': 'done',
                    'hostId': 'local',
                    'repo': 'os',
                    'worktreeId': f'repo::{wt}',
                    'paneKey': 'tab1:leaf1',
                    'title': 'Coordinator │ neon/med │ #924',
                }]})
            if args[:3] == ['orca', 'agent', 'show']:
                return _orca_ok({'orcaSessionId': 'sess-sleep-1', 'places': [{'paneKey': 'tab1:leaf1'}]})
            if args[:3] == ['orca', 'terminal', 'list']:
                return _orca_ok({'terminals': []})
            return orig_dry(args, timeout=timeout)

        env_dry.run_cmd = dry_cmd
        code_dry, res_dry = rs.run_resume_all(dry_run=True, env=env_dry)
        self.assertEqual(code_dry, 0)
        row, = res_dry['results']
        self.assertEqual((row['outcome'], row['reason']), ('held', 'coordinator_asleep'))
        self.assertIn('sudo omctl host orca resume-owed apply', row['detail'])

    def test_ghost_with_stale_pane_key_cannot_be_woken_or_closed(self):
        wt = '/home/j3w1/worktrees/os/issue-1000'
        ghost = {
            'orcaSessionId': 'ghost-session', 'kind': 'terminal', 'state': 'done',
            'hostId': 'local', 'repo': 'os', 'worktreeId': f'repo::{wt}',
            'paneKey': 'stale-tab:stale-leaf',
        }
        calls = []

        def fake_cmd(args, *, timeout=30):
            calls.append(args[1:3])
            if args[:3] == ['orca', 'agent', 'list']:
                return _orca_ok({'agents': [ghost]})
            if args[:3] == ['orca', 'agent', 'show']:
                return _orca_ok({'orcaSessionId': ghost['orcaSessionId'], 'places': []})
            if args[:3] == ['orca', 'terminal', 'list']:
                return _orca_ok({'terminals': [{
                    'handle': 'term_live1000', 'tabId': 'live-tab', 'leafId': 'live-leaf',
                    'connected': True, 'orphaned': False, 'worktreePath': wt,
                }]})
            if args[:3] == ['orca', 'orchestration', 'worker-list']:
                return _orca_ok({
                    'scope': {'source': 'all'}, 'workers': [],
                    'page': {'limit': 100, 'total': 0, 'hasMore': False, 'nextCursor': None},
                })
            return _orca_ok({})

        report = rs.prune_dead_sidebar_rows(
            worktrees={wt}, env=rs.ResumeStoppedEnv(run_cmd=fake_cmd),
        )
        self.assertEqual(report['count'], 1)
        self.assertTrue(report['remaining'][0]['places_empty'])
        self.assertEqual(report['unsupported_reason'], 'orca_cli_no_dead_agent_prune')
        self.assertNotIn(['worktree', 'activate'], calls)
        self.assertNotIn(['terminal', 'close'], calls)
        sleeping = launch._find_sleeping_terminal_agents(
            [ghost], [], worktree=wt, agent_show_reader=lambda sid: {'places': []},
            exclude_empty_places=True,
        )
        self.assertEqual(sleeping, [])
        for shown in (None, {'places': [{'paneKey': 'other-tab:other-leaf'}]}):
            with self.subTest(shown=shown):
                with self.assertRaises(launch.Refused) as error:
                    launch._find_sleeping_terminal_agents(
                        [ghost], [], worktree=wt, agent_show_reader=lambda sid: shown,
                        exclude_empty_places=True,
                    )
                self.assertEqual(error.exception.code, 'coordinator_active')
                self.assertIn('Could not verify Orca agent place', error.exception.detail)

    def test_c8_detection_uses_orca_terminal_list_not_has_live_pty(self):
        """#924 c8: live panes listed in `orca terminal list` are never misread as dead/sleeping even without hasLivePty."""
        wt = '/home/j3w1/worktrees/os/issue-691'
        called_close = []

        def fake_cmd(args, *, timeout=30):
            if args[:3] == ['orca', 'agent', 'list']:
                return _orca_ok({'agents': [{
                    'orcaSessionId': 'sess-live-691',
                    'kind': 'terminal',
                    'agent': 'antigravity',
                    'state': 'done',
                    'hostId': 'local',
                    'repo': 'os',
                    'worktreeId': f'repo::{wt}',
                    'paneKey': 'tab691:leaf691',
                    'title': 'Coordinator │ neon/med │ #691',
                }]})
            if args[:3] == ['orca', 'terminal', 'list']:
                return _orca_ok({'terminals': [{
                    'handle': 'term_live691',
                    'executionHostId': 'local',
                    'connected': True,
                    'orphaned': False,
                    'worktreePath': wt,
                    'tabId': 'tab691',
                    'leafId': 'leaf691',
                    'agentIdentity': 'antigravity',
                    'title': 'Coordinator │ neon/med │ #691',
                }]})
            if args[:3] == ['orca', 'terminal', 'close']:
                called_close.append(args)
                return _orca_ok({'closed': True})
            return (1, '', 'unexpected')

        env = rs.ResumeStoppedEnv(run_cmd=fake_cmd)
        rep = rs.prune_dead_sidebar_rows(
            worktrees={wt},
            dry_run=False,
            env=env,
        )
        self.assertTrue(rep['available'])
        self.assertEqual(rep['count'], 0)
        self.assertEqual(rep['pruned'], [])
        self.assertEqual(rep['remaining'], [])
        self.assertEqual(called_close, [])

    def test_c8a_recorded_pod_quota_refusal_skips_the_sleeping_tab_and_triggers_fallback(self):
        """#924 c8a (a1.4): recorded Pod quota refusal for run_holder is checked before a sleeping tab holds the start."""
        wt = '/home/j3w1/worktrees/os/issue-924-quota'
        neon_route = {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'}
        codex_route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}
        sel = {'ok': True, 'code': 'ok', 'selected': neon_route, 'step_index': 2, 'fallback': True, 'steps': [], 'skips': []}

        @contextlib.contextmanager
        def noop_lock(_wt):
            yield

        with patch.object(launch, '_normalize_coordinator_worktree', return_value=pathlib.Path(wt)), \
                patch.object(launch, '_is_registered_repo', return_value=True), \
                patch.object(launch, '_coordinator_worktree_lock', side_effect=noop_lock), \
                patch.object(launch, '_run_coordinator_holder', return_value='term_prevcodex'), \
                patch.object(launch, '_worktree_coordinator_panes', return_value=([], [])), \
                patch.object(launch, '_refuse_beside_sleeping_coordinator') as sleeping, \
                patch.object(launch, '_stored_coordinator_receipt_route', return_value=codex_route), \
                patch.object(launch, 'select_coordinator_launch_route', return_value=sel) as select_fn, \
                patch.object(launch, '_preflight_coordinator_agy'), \
                patch('om_roles_thin.agent_executable', return_value='/usr/bin/agy'), \
                patch.object(launch, '_launch_coordinator_pane', side_effect=launch.Refused('stop_here')):
            with self.assertRaises(launch.Refused) as exc:
                launch.resume_coordinator(
                    wt,
                    objective='issue-924',
                    pod_status_reader=lambda _wt: {
                        'state': 'open', 'objective': 'issue-924', 'run': 'run_q924',
                        'coordinator_refusals': [{
                            'objective': 'issue-924', 'run': 'run_q924', 'terminal': 'term_prevcodex',
                            'why': 'Codex usage limit exceeded', 'at': 100, 'fact': 1,
                        }],
                    },
                )
        self.assertEqual(exc.exception.code, 'stop_here')
        sleeping.assert_not_called()
        self.assertEqual(select_fn.call_args.kwargs['refused_agents'], ('codex',))

    def test_c8_a2_a_sleeping_coordinator_is_held(self):
        """#924 c8 (a2.2): a coordinator that sleeps in Orca is held, never reported as reused."""
        self._write_objective_log('issue-924', issue_num=924)
        row = _make_row('issue-924', run='run_924')
        env_held = self._build_env(
            objectives=[row],
            waits=[],
            orca_runs={'run_924': {'id': 'run_924', 'coordinator_handle': 'term_old924'}},
            issues={924: {'state': 'OPEN', 'labels': []}},
            verify_lead=lambda project: 'run_dclead',
            resume_coordinator=lambda worktree, *, objective=None: (_ for _ in ()).throw(
                launch.Refused('coordinator_asleep', detail='Its conversation sleeps in Orca.')
            ),
        )
        orig_held = env_held.run_cmd
        env_held.run_cmd = lambda args, *, timeout=30: (
            _orca_ok({'agents': []}) if args[:3] == ['orca', 'agent', 'list'] else orig_held(args, timeout=timeout)
        )
        code_h, res_h = rs.run_resume_all(dry_run=False, env=env_held)
        self.assertEqual(code_h, 0)
        self.assertEqual(res_h['results'][0]['outcome'], 'held')
        self.assertEqual(res_h['results'][0]['reason'], 'coordinator_asleep')

    def test_1090_absent_pane_pod_record_classification(self):
        """#1090: absent-pane Pod content-refusal classification (no prose matching, full 311-char rollout msg, mismatch guard)."""
        wt_abs = self.tmp / 'worktrees/os/issue-1090a'
        wt_prose = self.tmp / 'worktrees/os/issue-1090b'
        wt_mismatch = self.tmp / 'worktrees/os/issue-1090c'
        for p in (wt_abs, wt_prose, wt_mismatch):
            p.mkdir(parents=True, exist_ok=True)
        for suffix, num in (('a', 10901), ('b', 10902), ('c', 10903)):
            self._write_objective_log(f'issue-1090{suffix}', issue_num=num)

        row_abs = _make_row('issue-1090a', run='run_1090a', worktree=str(wt_abs))
        row_prose = _make_row('issue-1090b', run='run_1090b', worktree=str(wt_prose))
        row_mismatch = _make_row('issue-1090c', run='run_1090c', worktree=str(wt_mismatch))

        def fake_receipt_agent(worktree, handle):
            if str(worktree) == str(wt_abs) and handle == 'term_abs-sol':
                return 'codex'
            if str(worktree) == str(wt_mismatch) and handle == 'term_mm-agy':
                return 'antigravity'
            return None

        # Absent pane: exact structured token, exact banner, and full 311-char rollout error message all classify as
        # absent content refusal without premature 240-char truncation (a1.1);
        # free-form prose stays dead; provider contradiction fails closed as unknown (coordinator_refused_provider_mismatch).
        full_311_rollout_msg = (
            'This content was flagged for possible cybersecurity risk. '
            'If this seems wrong, try rephrasing your request. '
            'If you’re doing authorized security work that requires more cyber permissive safeguards, '
            'apply for Daybreak access via https://platform.openai.com/settings/organization/status-and-access before retrying.'
        )
        self.assertGreater(len(full_311_rollout_msg), 240)
        for exact_why in (
            'content_refusal:codex:cyber_policy',
            "ⓘ This content can't be shown: We take extra care with some cybersecurity requests.",
            full_311_rollout_msg,
        ):
            with patch.object(launch, '_stored_coordinator_receipt_agent', side_effect=fake_receipt_agent):
                env = self._build_env(
                    objectives=[row_abs, row_prose, row_mismatch],
                    waits=[],
                    coordinator_refusals=[
                        {'objective': 'issue-1090a', 'run': 'run_1090a', 'terminal': 'term_abs-sol', 'why': exact_why, 'at': 100},
                        {'objective': 'issue-1090b', 'run': 'run_1090b', 'terminal': 'term_prose-sol',
                         'why': 'Codex cybersecurity content filter refused the turn', 'at': 100},
                        {'objective': 'issue-1090c', 'run': 'run_1090c', 'terminal': 'term_mm-agy',
                         'why': 'content_refusal:codex:cyber_policy', 'at': 100},
                    ],
                    orca_runs={
                        'run_1090a': {'id': 'run_1090a', 'coordinator_handle': 'term_abs-sol'},
                        'run_1090b': {'id': 'run_1090b', 'coordinator_handle': 'term_prose-sol'},
                        'run_1090c': {'id': 'run_1090c', 'coordinator_handle': 'term_mm-agy'},
                    },
                    orca_terminals={str(wt_abs): [], str(wt_prose): [], str(wt_mismatch): []},
                    issues={10901: {'state': 'OPEN', 'labels': []}, 10902: {'state': 'OPEN', 'labels': []},
                            10903: {'state': 'OPEN', 'labels': []}},
                )
                code, dry = rs.run_dry_run(env=env)
            self.assertEqual(code, 0, exact_why)
            by_rest = {r['objective']: r for r in dry['restartable']}
            self.assertEqual(by_rest['issue-1090a']['seat'], 'stopped_quota', exact_why)
            self.assertTrue(by_rest['issue-1090a']['seat_absent'], exact_why)
            self.assertEqual(by_rest['issue-1090a']['refusal_kind'], 'content_refusal', exact_why)
            self.assertEqual(by_rest['issue-1090a']['refused_agent'], 'codex', exact_why)
            self.assertEqual(by_rest['issue-1090a']['prior_terminal'], 'term_abs-sol', exact_why)
            # Free-form prose never triggers content_refusal.
            self.assertEqual(by_rest['issue-1090b']['seat'], 'dead', exact_why)
            self.assertNotIn('refusal_kind', by_rest['issue-1090b'])
            # Provider contradiction fails closed as unknown.
            excl = {r['objective']: r for r in dry['excluded']}
            self.assertEqual(excl['issue-1090c']['status'], 'unknown')
            self.assertEqual(excl['issue-1090c']['reason'], 'coordinator_refused_provider_mismatch')


class WatchRestartStoppedTests(unittest.TestCase):
    """Watch dead-coordinator restart preparation, submission, state retention, and pane lock tests (#883)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.state_dir = self.root / 'start-ready-state'
        self.state_dir.mkdir(mode=0o700)
        self.worktrees_root = self.root / 'worktrees'
        self.pod_dir = self.root / 'pod-objectives'
        self.pod_dir.mkdir()
        self.uid = os.getuid()
        self.lead_run = 'run_1234567890abcdef'

    def _make_worktree(self, slug: str) -> pathlib.Path:
        wt = self.worktrees_root / 'os' / slug
        wt.mkdir(parents=True, exist_ok=True)
        return wt

    def _write_objective_log(self, obj_id: str, issue_num: int):
        repo_dir = self.pod_dir / pod_reads.key('j3w1/os')
        repo_dir.mkdir(parents=True, exist_ok=True)
        entry = {
            'kind': 'objective',
            'id': obj_id,
            'repository': 'j3w1/os',
            'source': {
                'kind': 'issue',
                'repository': 'j3w1/os',
                'number': issue_num,
                'title': f'Issue #{issue_num}',
                'digest': '0' * 64,
            },
        }
        (repo_dir / f'{obj_id}.jsonl').write_bytes(json.dumps(entry).encode('utf-8') + b'\n')

    def _build_envs(
        self,
        *,
        objectives,
        seat_map,
        waits=(),
        issues=None,
        ready_issues=(),
        pod_config=None,
        live_terminals=(),
        worktrees=(),
        runs=(),
        workers=(),
        agent_list=(),
        agent_show=None,
        prepare_pane=None,
        euid=None,
        now=1_800_000_000.0,
    ):
        import om_quota_handoff as qh
        from test_start_ready import _healthy_quota_snap, _worker_list_envelope, _worktree_reply

        cfg = pod_config if pod_config is not None else {
            'path': str(qh.POD_CONFIG_DEFAULT),
            'status': 'ok',
            'paused_agents': [],
            'paused_meta': {},
            'soft_drained_agents': [],
            'role_holds': [],
            'max_active_workers': 8,
            'max_active_workers_by_role': {'implement': 4},
        }
        status_payload = {
            'schema': 'pod-objectives/v1',
            'objectives': objectives,
            'waits': list(waits),
            'coordinator_refusals': [],
        }

        issue_map = issues if issues is not None else {}

        def run_cmd(args, *, timeout=30):
            if args[:3] == ['gh', 'issue', 'list']:
                return 0, json.dumps(list(ready_issues)), ''
            if args[:3] == ['gh', 'issue', 'view']:
                num = int(args[3])
                doc = dict(issue_map.get(num, {'state': 'OPEN', 'labels': []}))
                doc.setdefault('number', num)
                return 0, json.dumps(doc), ''
            if args == ['pod', 'status', '--all', '--json']:
                return 0, json.dumps(status_payload), ''
            if args == ['pod', 'config', '--json']:
                return 0, json.dumps(cfg), ''
            if args[:3] == ['orca', 'worktree', 'ps']:
                return _worktree_reply(worktrees)
            if args[:3] == ['orca', 'orchestration', 'run-list']:
                return _orca_ok({'runs': runs, 'nextCursor': None})
            if args[:3] == ['orca', 'terminal', 'list']:
                terms = list(live_terminals)
                return _orca_ok({
                    'terminals': terms,
                    'truncated': False,
                    'totalCount': len(terms),
                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                })
            if args[:3] == ['orca', 'orchestration', 'worker-list']:
                return 0, _worker_list_envelope(list(workers)), ''
            if args[:3] == ['orca', 'agent', 'list']:
                return _orca_ok({'agents': list(agent_list), 'truncated': False,
                                 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}})
            if args[:3] == ['orca', 'agent', 'show']:
                sid = args[3]
                shown = (agent_show or {}).get(sid)
                if shown is None:
                    return 1, '', 'not found'
                return _orca_ok(shown)
            return 1, '', f'unexpected command: {args}'

        def seat_observer(row, _refusals):
            return dict(seat_map.get(row.objective, {'state': 'dead'}))

        env = rs.ResumeStoppedEnv(
            pod_objectives_dir=self.pod_dir,
            run_cmd=run_cmd,
            owner_uid=self.uid,
            euid=self.uid if euid is None else euid,
            issue_reader=lambda num: issue_map.get(num, {'state': 'OPEN', 'labels': []}),
            seat_observer=seat_observer,
            prepare_restart_pane=prepare_pane,
            now=now,
        )
        sr_env = sr.StartReadyEnv(
            state_dir=self.state_dir,
            worktrees_root=self.worktrees_root,
            pod_objectives_dir=self.pod_dir,
            run_cmd=run_cmd,
            owner_uid=self.uid,
            euid=self.uid if euid is None else euid,
            load_reader=lambda: (1.0, 24),
            memory_reader=lambda: (20 * 1024**3, 12 * 1024**3),
            boot_id_reader=lambda: 'boot-test-883',
            quota_reader=lambda: _healthy_quota_snap(now=now),
            now=now,
            watch_reservation=True,
        )
        return env, sr_env

    def test_prepare_watch_restart_picks_dead_skips_non_dead_and_writes_record(self):
        wt_quota = self._make_worktree('issue-901')
        wt_live = self._make_worktree('issue-902')
        wt_dead = self._make_worktree('issue-903')
        for num in (901, 902, 903):
            self._write_objective_log(f'issue-{num}', num)
        rows = [
            _make_row('issue-901', run='run_901', worktree=str(wt_quota)),
            _make_row('issue-902', run='run_902', worktree=str(wt_live)),
            _make_row('issue-903', run='run_903', worktree=str(wt_dead)),
        ]
        binding = {
            'handle': 'term_903new', 'incarnationId': 'inc_903', 'worktreeId': 'wid_903',
            'worktreePath': str(wt_dead), 'tabId': 'tab_903', 'leafId': 'leaf_903', 'ptyId': 'pty_903',
        }
        calls = []

        def fake_prepare(wt, route, *, objective, run_id=None):
            calls.append((str(wt), dict(route), objective, run_id))
            return {'ok': True, 'terminal': binding}

        env, sr_env = self._build_envs(
            objectives=rows,
            seat_map={
                'issue-901': {'state': 'stopped_quota', 'refused_reason': 'quota exceeded', 'refused_agent': 'codex'},
                'issue-902': {'state': 'live_idle', 'handle': 'term_902'},
                'issue-903': {'state': 'dead'},
            },
            prepare_pane=fake_prepare,
        )
        code, res = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
        self.assertEqual(code, 0, res)
        self.assertEqual(res['state'], 'prepared')
        self.assertEqual(res['objective'], 'issue-903')
        self.assertEqual(res['worktree'], str(wt_dead))
        self.assertEqual(res['terminal'], binding)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][2], 'issue-903')
        self.assertEqual(calls[0][3], 'run_903')
        saved = json.loads((self.state_dir / 'restart-issue-903.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['state'], 'unknown')
        self.assertEqual(saved['source'], 'watch')
        self.assertEqual(saved['terminal_handle'], 'term_903new')
        self.assertEqual(saved['lead_run'], self.lead_run)

    def test_a_job_without_a_run_never_opens_a_second_seat(self):
        """#1304, Dec 24: Watch twice opened a coordinator for a job whose coordinator worked in another folder. The job
        had no Run yet, so nothing said who holds it."""
        worktree = self._make_worktree('joined-next')
        self._write_objective_log('joined-next', 904)
        opened = []
        tab = lambda name, wt: {'handle': 'term_' + name, 'incarnationId': 'inc_' + name, 'worktreeId': 'wid_' + name,
                                'worktreePath': str(wt), 'tabId': 'tab_' + name, 'leafId': 'leaf_' + name, 'ptyId': 'pty_' + name}

        def prepare(wt, route, *, objective, run_id=None):
            opened.append(objective)
            return {'ok': True, 'terminal': tab('904new', wt)}

        def sweep(run=None, now=1_800_000_000.0):
            env, sr_env = self._build_envs(objectives=[_make_row('joined-next', run=run, worktree=str(worktree))],
                                           seat_map={'joined-next': {'state': 'dead'}}, prepare_pane=prepare, now=now)
            return rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)

        for pass_number in range(10):
            code, result = sweep(now=1_800_000_000.0 + 3600 * pass_number)
            self.assertEqual((code, result), (0, {'ok': True, 'state': 'none', 'never_started': ['joined-next']}))
        self.assertEqual((opened, list(self.state_dir.glob('restart-*.json'))), ([], []))
        with patch.object(rs.launch, '_coordinator_receipts', lambda *_a: [(None, {'objective': 'joined-next'})]), \
                patch.object(rs.launch, '_valid_coordinator_record', lambda _record: True):
            self.assertEqual(sweep()[1]['state'], 'prepared')       # A launch record here proves that it was there.
            for path in self.state_dir.glob('restart-*.json'):      # Its tab ended again: one start was the limit.
                path.write_text(json.dumps(dict(json.loads(path.read_text()), state='launched')))
            self.assertEqual(sweep(now=1_800_900_000.0)[1]['never_started'], ['joined-next'])
        self.assertEqual(opened, ['joined-next'])

    def test_441_new_job_without_a_run_waits_30_minutes_before_mailing_lead(self):
        """#441 c1: a job opened 5 minutes ago without a Run causes no mail; after 30 minutes it causes one."""
        import copy
        import datetime as dt
        import om_monitor as mon

        worktree = self._make_worktree('fresh-no-run')
        self._write_objective_log('fresh-no-run', 941)
        opened_str = '2027-01-15T07:55:00Z'
        opened_ts = dt.datetime(2027, 1, 15, 7, 55, 0, tzinfo=dt.timezone.utc).timestamp()
        opened_panes = []

        def prepare(wt, route, *, objective, run_id=None):
            opened_panes.append(objective)
            return {'ok': True, 'terminal': {'handle': 'term_941new'}}

        def run_sweep(now: float):
            env, sr_env = self._build_envs(
                objectives=[_make_row('fresh-no-run', run=None, worktree=str(worktree), opened=opened_str)],
                seat_map={'fresh-no-run': {'state': 'dead'}},
                prepare_pane=prepare,
                now=now,
            )
            return rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)

        store = mon.st.Store(self.root / 'admin-441-c1')
        store.root.mkdir(mode=0o700)
        monitor = mon.Monitor(root=self.root, store=store)

        for elapsed in (5 * 60, 30 * 60 - 1):
            code, result = run_sweep(opened_ts + elapsed)
            self.assertEqual((code, result), (0, {'ok': True, 'state': 'none'}))
            with patch.object(monitor, '_watch_control_active', return_value=(True, None)), \
                    patch.object(monitor, '_dev_os_lead_run', return_value=self.lead_run), \
                    patch.object(monitor, '_watch_ready_unit', return_value=dict(result)):
                self.assertEqual(monitor._watch_restart_stopped(8), {'ok': True, 'state': 'none'})
            rows = mon.watch_change(store, lambda watch: copy.deepcopy(list(watch['rows'].values())))
            self.assertEqual(rows, [])

        code, result = run_sweep(opened_ts + 30 * 60)
        self.assertEqual((code, result), (0, {'ok': True, 'state': 'none', 'never_started': ['fresh-no-run']}))
        with patch.object(monitor, '_watch_control_active', return_value=(True, None)), \
                patch.object(monitor, '_dev_os_lead_run', return_value=self.lead_run), \
                patch.object(monitor, '_watch_ready_unit', return_value=dict(result)):
            self.assertEqual(monitor._watch_restart_stopped(8), {'ok': True, 'state': 'none'})
        mail, = mon.watch_change(store, lambda watch: copy.deepcopy(list(watch['rows'].values())))
        self.assertEqual((mail['to'], mail['state']), ('run:' + self.lead_run, 'sending'))
        for words in ('fresh-no-run', 'has no Run', 'restart_never_started'):
            self.assertIn(words, mail['subject'] + mail['body'])
        self.assertEqual(opened_panes, [])

    def test_441_job_without_a_run_and_unreadable_opening_time_is_still_reported(self):
        """#441 c2: a job without a readable opening time is still reported immediately."""
        import copy
        import datetime as dt
        import om_monitor as mon

        now = dt.datetime(2027, 1, 15, 8, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        for idx, raw_opened in enumerate(('not-a-timestamp', '2027-01-15T07:55:00')):
            obj = f'bad-opened-{idx}'
            with self.subTest(opened=raw_opened):
                worktree = self._make_worktree(obj)
                self._write_objective_log(obj, 942 + idx)
                env, sr_env = self._build_envs(
                    objectives=[_make_row(obj, run=None, worktree=str(worktree), opened=raw_opened)],
                    seat_map={obj: {'state': 'dead'}},
                    now=now,
                )
                code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
                self.assertEqual((code, result), (0, {'ok': True, 'state': 'none', 'never_started': [obj]}))
                store = mon.st.Store(self.root / f'admin-441-c2-{idx}')
                store.root.mkdir(mode=0o700)
                monitor = mon.Monitor(root=self.root, store=store)
                with patch.object(monitor, '_watch_control_active', return_value=(True, None)), \
                        patch.object(monitor, '_dev_os_lead_run', return_value=self.lead_run), \
                        patch.object(monitor, '_watch_ready_unit', return_value=dict(result)):
                    self.assertEqual(monitor._watch_restart_stopped(8), {'ok': True, 'state': 'none'})
                mail, = mon.watch_change(store, lambda watch: copy.deepcopy(list(watch['rows'].values())))
                self.assertIn(obj, mail['subject'])
                self.assertIn('has no Run', mail['subject'] + mail['body'])

    def test_1304_many_sweeps_in_a_row_open_one_coordinator_for_a_job(self):
        """R1.11 a1.2: letting go of an unfinished restart forgot Watch's own start: five sweeps opened five."""
        worktree = self._make_worktree('joined-next')
        self._write_objective_log('joined-next', 904)
        for run in (None, 'run_904'):
            for lost in ('tab saved and ended', 'no tab saved'):
                with self.subTest(run=run, lost=lost):
                    for path in self.state_dir.glob('restart-*.json'):
                        path.unlink()
                    opened, listed = [], []

                    def prepare(wt, route, *, objective, run_id=None):
                        tab = {'handle': f'term_{len(opened)}', 'incarnationId': 'inc', 'worktreeId': 'wid',
                               'worktreePath': str(wt), 'tabId': 'tab', 'leafId': 'leaf', 'ptyId': 'pty'}
                        opened.append(tab)
                        return {'ok': True, 'terminal': tab}

                    with patch.object(rs.launch, '_coordinator_receipts', lambda *_a: [(None, {'objective': 'joined-next'})]), \
                            patch.object(rs.launch, '_valid_coordinator_record', lambda _record: True):
                        for sweep in range(8):
                            env, sr_env = self._build_envs(
                                objectives=[_make_row('joined-next', run=run, worktree=str(worktree))],
                                seat_map={'joined-next': {'state': 'dead'}}, live_terminals=listed, prepare_pane=prepare,
                                now=1_800_000_000.0 + 900 * sweep)
                            rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
                            if sweep == 0 and lost == 'no tab saved':       # Stopped before it could save its tab.
                                path, = self.state_dir.glob('restart-*.json')
                                path.write_text(json.dumps(dict(json.loads(path.read_text()), state='unknown',
                                                                terminal_handle=None, prepared=False)))
                                self.assertEqual(len(opened), 1)
                                opened.clear()                              # Orca made no tab for this one.
                    # A job without a Run may be held elsewhere, so its one start is spent either way.
                    self.assertEqual(len(opened), 0 if run is None and lost == 'no tab saved' else 1)

    def test_jobs_without_a_run_never_keep_a_stopped_coordinator_from_its_restart(self):
        rows = [_make_row(f'job-{number}', run=None, worktree=str(self._make_worktree(f'job-{number}'))) for number in range(5)]
        rows.append(_make_row('issue-906', run='run_906', worktree=str(self._make_worktree('issue-906'))))
        for number, row in enumerate(rows):
            self._write_objective_log(row['objective'], 901 + number)
        opened = []

        def prepare(wt, route, *, objective, run_id=None):
            opened.append(objective)
            return {'ok': True, 'terminal': {
                'handle': 'term_906new', 'incarnationId': 'inc_906', 'worktreeId': 'wid_906', 'worktreePath': str(wt),
                'tabId': 'tab_906', 'leafId': 'leaf_906', 'ptyId': 'pty_906'}}

        env, sr_env = self._build_envs(objectives=rows, seat_map={}, prepare_pane=prepare)
        code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
        self.assertEqual((code, result['state'], opened), (0, 'prepared', ['issue-906']), result)
        self.assertEqual(sorted(result['never_started']), [f'job-{number}' for number in range(5)])

    def test_watch_restart_skips_issue_with_a_live_coordinator_in_another_worktree(self):
        dead = self._make_worktree('issue-901')
        active = self._make_worktree('custom-endpoints')
        self._write_objective_log('issue-901', 901)
        handle = 'term_901other'
        env, sr_env = self._build_envs(
            objectives=[_make_row('issue-901', run='run_901', worktree=str(dead))],
            seat_map={'issue-901': {'state': 'dead'}},
            live_terminals=[{'handle': handle, 'connected': True, 'worktreePath': str(active)}],
            worktrees=[{'path': str(active), 'hostId': 'local', 'displayName': 'Old endpoints',
                        'agents': [{'address': handle, 'hasLivePty': True}]}],
            runs=[{'id': 'run_901other', 'coordinator_handle': handle, 'legacy': False, 'objective': 'Deliver #901'}],
            prepare_pane=lambda *args, **kwargs: self.fail('A competing coordinator is live.'),
        )
        code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
        self.assertEqual((code, result['code']), (3, 'restart_held_competing_coordinator'))
        self.assertIn('custom-endpoints', result['message'])

    def test_watch_restart_skips_issue_with_a_sleeping_coordinator_in_another_worktree(self):
        """After an Orca start every tab may sleep. Without a single live tab this check was skipped (review of Dec 25)."""
        opened = []

        def prepare(wt, route, *, objective, run_id=None):
            opened.append(objective)
            return {'ok': True, 'terminal': {
                'handle': 'term_902new', 'incarnationId': 'inc_902', 'worktreeId': 'wid_902', 'worktreePath': str(wt),
                'tabId': 'tab_902', 'leafId': 'leaf_902', 'ptyId': 'pty_902'}}

        # Known by its folder, only by its pane's Run, and last the sleeping coordinator of another issue.
        for name, other in (('issue-902', 902), ('custom-endpoints', 902), ('issue-903', 903)):
            with self.subTest(name=name):
                dead, sleeping = self._make_worktree('job-902'), self._make_worktree(name)
                self._write_objective_log('job-902', 902)
                agent = {'paneKey': 'tab:leaf', 'state': 'done', 'conversationName': f'Coordinator · #{other}'}
                env, sr_env = self._build_envs(
                    objectives=[_make_row('job-902', run='run_902', worktree=str(dead))],
                    seat_map={'job-902': {'state': 'dead'}}, live_terminals=[],
                    worktrees=[{'path': str(sleeping), 'hostId': 'local', 'displayName': 'Asleep', 'agents': [agent]}],
                    prepare_pane=prepare,
                )
                sr_env.orca_db = self.state_dir / f'{name}.db'
                with contextlib.closing(sqlite3.connect(sr_env.orca_db)) as conn, conn:
                    conn.execute('CREATE TABLE runs (id TEXT, coordinator_handle TEXT, coordinator_pane_key TEXT, '
                                 'objective TEXT, legacy INTEGER)')
                    conn.execute("INSERT INTO runs VALUES ('run_asleep', 'term_gone', 'tab:leaf', ?, 0)", (f'Deliver #{other}',))
                code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
                if other != 902:
                    self.assertEqual((code, result['state'], opened), (0, 'prepared', ['job-902']), result)
                    continue
                self.assertEqual(opened, [])
                self.assertEqual((code, result['code']), (3, 'restart_held_competing_coordinator'), result)
                self.assertIn(name, result['message'])

    def test_watch_relaunch_keeps_profile_route_and_replaces_off_profile_effort(self):
        from om_roles_thin import COORDINATOR_DEFAULT_ROUTES

        neon, astra, _ = COORDINATOR_DEFAULT_ROUTES
        neon_high = dict(neon, effort='high')
        for issue, recorded, expected in (
            (1027, neon, neon),
            (1028, dict(neon, effort='xhigh'), neon),
            (1083, dict(neon, effort='high'), neon_high),
            (1084, astra, neon_high),
            (1085, launch._CoordinatorRecoveryRoute(astra, reserved_tier='standard'), astra),
        ):
            with self.subTest(recorded=recorded):
                objective = f'issue-{issue}'
                wt = self._make_worktree(objective)
                self._write_objective_log(objective, issue)
                row = _make_row(objective, run=f'run_{issue}', worktree=str(wt))
                prepare = Mock(return_value={'ok': True, 'terminal': {
                    'handle': f'term_new{issue}', 'incarnationId': f'inc_{issue}', 'worktreePath': str(wt),
                }})
                env, sr_env = self._build_envs(objectives=[row], seat_map={}, prepare_pane=prepare)
                with patch.object(launch, '_latest_stored_coordinator_receipt_route', return_value=recorded):
                    code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
                self.assertEqual(code, 0, result)
                self.assertEqual(result['route'], expected)
                prepare.assert_called_once_with(wt, expected, objective=objective, run_id=f'run_{issue}')

    def test_watch_skips_relabelled_holder_before_ranking_dead_and_refused_seats(self):
        import om_core as c
        import om_roles_thin as roles

        first, second = 'issue-901', 'issue-902'
        wt = self._make_worktree(first)
        other = self._make_worktree(second)
        self._write_objective_log(first, 901)
        self._write_objective_log(second, 902)
        rows = [_make_row(first, run='run_first', worktree=str(wt)),
                _make_row(second, run='run_second', worktree=str(other))]
        issues = {901: {'state': 'OPEN', 'labels': ['deep', 'priority:now']},
                  902: {'state': 'OPEN', 'labels': ['priority:next']}}
        binding = dict(handle='term_first', incarnationId='inc_first', worktreePath=str(wt),
                       worktreeId='wid_first', tabId='tab', leafId='leaf', ptyId='pty')
        env, sr_env = self._build_envs(objectives=rows, issues=issues, seat_map={})
        env.seat_observer = None
        env.admission_env = sr_env
        original = env.run_cmd

        def command(args, **kwargs):
            if args[:3] == ['orca', 'orchestration', 'run-show']:
                run = args[args.index('--id') + 1]
                return _orca_ok({'run': {'id': run, 'coordinator_handle': 'term_first' if run == 'run_first' else None}})
            return original(args, **kwargs)

        env.run_cmd = command
        with patch.object(c, 'HOME', self.root), patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                patch.object(roles, 'CLAUDE_STATUS_DIR', self.root / 'status'), sr._start_ready_lock(sr_env) as fd:
            launch.write_coordinator_launch(
                launch.coordinator_status_path(wt, binding['handle']), binding,
                {'pid': 21, 'start_ticks': '3'}, {'pid': 10, 'start_ticks': '1'},
                roles.COORDINATOR_ROUTES_BY_TIER['standard'][1], ['child', None, None],
                {'tty': 2, 'dev': 1, 'ino': 2, 'session': {'pid': 21, 'start_ticks': '3'}},
                '/usr/bin/codex', objective=first,
            )
            classified = rs.classify_objectives(env=env, require_open_issue=True)
            top, lower = classified['restartable']
            self.assertEqual((top['objective'], top['seat'], lower['objective']), (first, 'dead', second))
            for refused in (False, True):
                if refused:
                    top.update(seat='stopped_quota', seat_absent=True, refused_agent='codex',
                               prior_terminal='term_first', refused_reason='Codex quota exceeded')
                chosen, _ = rs.watch_restart_candidate(env, sr_env, fd, {}, classified=classified)
                self.assertEqual(chosen['objective'], second)
            self.assertEqual(top['run_holder'], 'term_first')

    def _many_seats(self, labels=None, startable=()):
        """Ten objectives (#1334): four whose issue or wait decides, six whose seat has to be looked at."""
        from test_start_ready import _gh_issue

        rows, ready, waits, live = [], [], [], []
        for number in range(941, 951):                  # the coordinator of 945 holds the Run of 950 too
            objective = f'issue-{number}'
            wt = self._make_worktree(objective)
            self._write_objective_log(objective, number)
            rows.append(_make_row(objective, run=f'run_{number}', worktree=str(wt)))
            if number != 943:                           # 943 is closed, so no list of open issues holds it
                ready.append(_gh_issue(number, f'Work {number}', [sr.HOLD_LABEL] if number in (941, 942)
                                       else ['ready', *(labels or {}).get(number, ())]))
            if number == 944:
                waits.append({'objective': objective, 'type': 'issue', 'value': '949', 'at': 1_764_900_000})
            if number in (945, 946):                    # two live seats, three dead ones
                live.append({'handle': f'term_{number}', 'incarnationId': f'inc_{number}', 'worktreePath': str(wt),
                             'worktreeId': f'wid_{number}', 'tabId': 'tab', 'leafId': 'leaf', 'ptyId': 'pty',
                             'executionHostId': 'local', 'connected': True, 'orphaned': False,
                             'agentIdentity': 'codex', 'preview': ''})
        ready += [_gh_issue(number, f'Work {number}', ['ready', *(labels or {}).get(number, ())]) for number in startable]
        issues = {943: {'state': 'CLOSED', 'labels': []}, **{doc['number']: doc for doc in ready}}
        env, sr_env = self._build_envs(objectives=rows, issues=issues,
                                       ready_issues=ready, waits=waits, live_terminals=live, seat_map={})
        env.seat_observer = env.issue_reader = None
        env.admission_env = sr_env
        calls, original = [], env.run_cmd

        def command(args, **kwargs):
            calls.append(tuple(args))
            if args[:3] == ['orca', 'orchestration', 'run-show']:
                run = args[args.index('--id') + 1]
                holder = 'term_945' if run == 'run_950' else run.replace('run_', 'term_')
                return _orca_ok({'run': {'id': run, 'coordinator_handle': holder}})
            if args[:3] == ['orca', 'terminal', 'show']:
                shown = [row for row in live if row['handle'] == args[args.index('--terminal') + 1]]
                return _orca_ok({'terminal': shown[0]}) if shown else (1, '', 'terminal_handle_stale')
            if args[:3] == ['orca', 'terminal', 'list'] and '--worktree' in args:
                path = args[args.index('--worktree') + 1].removeprefix('path:')
                mine = [row for row in live if row['worktreePath'] == path]
                return _orca_ok({'terminals': mine, 'truncated': False, 'totalCount': len(mine),
                                 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}})
            if args[:3] == ['orca', 'terminal', 'wait']:
                return _orca_ok({'wait': {'satisfied': True, 'blockedReason': None}})
            return original(args, **kwargs)

        env.run_cmd = command
        return env, sr_env, calls, live

    def test_watch_looks_at_many_seats_with_shared_answers_and_the_same_result(self):
        env, _, calls, _ = self._many_seats()

        def count(*words):
            return sum(call[:len(words)] == words for call in calls)

        shared = rs.classify_objectives(env=env, require_open_issue=True)
        self.assertEqual({row['objective']: row['reason'] for row in shared['excluded']
                          if row['objective'] in ('issue-941', 'issue-942', 'issue-943')},
                         {'issue-941': sr.HOLD_LABEL, 'issue-942': sr.HOLD_LABEL, 'issue-943': 'source_issue_closed'})
        self.assertEqual(sorted(row['objective'] for row in shared['restartable'] if row['seat'] == 'dead'),
                         ['issue-947', 'issue-948', 'issue-949'])
        self.assertEqual({row['reason'] for row in shared['excluded'] if row['objective'] == 'issue-950'},
                         {'seat_live_elsewhere'})
        self.assertEqual([count('gh', 'issue', 'list'), count('gh', 'issue', 'view'), count('orca', 'worktree', 'ps')],
                         [1, 1, 1])
        # One list and one Run answer for the look; only the three dead seats are then read by themselves.
        self.assertEqual([count('orca', 'terminal', 'list'), count('orca', 'terminal', 'show'),
                          count('orca', 'orchestration', 'run-show')], [1 + 3 * 2, 0, 6 + 3])
        self.assertEqual({call for call in calls if calls.count(call) > 1 and call[1] != 'terminal'},
                         {('orca', 'orchestration', 'run-show', '--id', f'run_{number}', '--full', '--json')
                          for number in (947, 948, 949)})

        calls.clear()
        look = rs._observe_seat
        with patch.object(rs, '_observe_seat', side_effect=lambda *args: look(*args[:4])), \
                patch.object(sr, '_list_open_github_issues', side_effect=sr.StartReadyRefused('github_unavailable', 'down')):
            single = rs.classify_objectives(env=env, require_open_issue=True)
        self.assertEqual(shared, single)
        self.assertEqual((count('gh', 'issue', 'view'), count('gh', 'issue', 'list')), (10, 0))

        # An owner's own look (omctl tasks resume-stopped) still reads and shows every seat.
        calls.clear()
        full = rs.classify_objectives(env=env)
        self.assertNotIn('not_checked', {row['seat'] for row in full['excluded']})
        self.assertEqual(count('orca', 'orchestration', 'run-show'), 10)

    def test_watch_reads_each_seat_by_itself_when_the_shared_tab_list_is_unusable(self):
        env, _, calls, _ = self._many_seats()
        usual = rs.classify_objectives(env=env, require_open_issue=True)
        original = env.run_cmd
        for reply in ((1, '', 'orca down'), _orca_ok({'terminals': [], 'truncated': True, 'totalCount': 7}),
                      _orca_ok({'terminals': [{'handle': 'term_x'}], 'truncated': False, 'totalCount': 1})):
            with self.subTest(reply=reply):
                calls.clear()
                env.run_cmd = lambda args, reply=reply, **kwargs: (
                    reply if args[:3] == ['orca', 'terminal', 'list'] and '--limit' in args else original(args, **kwargs))
                found = rs.classify_objectives(env=env, require_open_issue=True)
                self.assertEqual(sum('--worktree' in call for call in calls), 6)
                self.assertEqual((found['stale'], found['actionable']), (usual['stale'], usual['actionable']))
                # Without a complete list nobody can tell whether a Run's holder is gone: unknown, and nothing starts.
                self.assertEqual(found['restartable'], [])
                self.assertEqual([row['objective'] for row in found['excluded'] if row['reason'] == 'run_holder_unreadable'],
                                 ['issue-947', 'issue-948', 'issue-949', 'issue-950'])

    def test_a_seat_only_the_shared_list_calls_dead_never_stops_the_next_restart(self):
        env, _, _, live = self._many_seats()
        live[1]['connected'] = False                    # 946: a disconnected tab is no live seat
        original = env.run_cmd

        def refuses(args, **kwargs):                    # Orca lists no tab for 947 but will not answer for it
            return ((1, '', 'selector_not_found') if any(str(word).endswith('/issue-947') for word in args)
                    else original(args, **kwargs))

        env.run_cmd = refuses
        found = rs.classify_objectives(env=env, require_open_issue=True)
        self.assertEqual(sorted(row['objective'] for row in found['restartable']), ['issue-946', 'issue-948', 'issue-949'])
        self.assertEqual([row['reason'] for row in found['excluded'] if row['objective'] == 'issue-947'],
                         ['orca_terminal_list_failed'])

    def test_a_run_holder_in_another_worktree_is_active_gone_or_unknown(self):
        cases = (({}, 'seat_live_elsewhere'), ({'connected': False}, None), ({'orphaned': True}, None),
                 ({'agentIdentity': None}, None),       # the agent has exited and left a plain shell
                 ({'executionHostId': 'remote'}, 'run_holder_unreadable'), ({'connected': None}, 'run_holder_unreadable'),
                 ({'agentIdentity': 'something-new'}, 'run_holder_unreadable'))
        for change, reason in cases:
            for shared in (True, False):                # Watch's look and the manual command agree
                with self.subTest(change=change, shared=shared):
                    env, _, _, live = self._many_seats()
                    live[0].update(change)
                    found = rs.classify_objectives(env=env, require_open_issue=shared)
                    restartable = [row['objective'] for row in found['restartable']]
                    self.assertEqual('issue-950' in restartable, reason is None)
                    self.assertEqual([row['reason'] for row in found['excluded'] if row['objective'] == 'issue-950'],
                                     [] if reason is None else [reason])

    def test_resume_all_dry_run_names_the_holder_that_works_elsewhere(self):
        env, _, _, _ = self._many_seats()
        _, dry = rs.run_resume_all(dry_run=True, env=env)
        row = next(item for item in dry['results'] if item['objective'] == 'issue-950')
        self.assertEqual((row['outcome'], row['reason'], row['terminal']),
                         ('held', 'coordinator_active_elsewhere', 'term_945'))

    def test_watch_passes_a_job_whose_coordinator_works_elsewhere_and_restarts_the_next(self):
        env, sr_env, _, live = self._many_seats()
        live[:] = [row for row in live if row['handle'] == 'term_945']
        holder = {'issue-946': 'term_945', 'issue-947': 'term_945'}
        original = env.run_cmd

        def command(args, **kwargs):
            if args[:3] == ['orca', 'orchestration', 'run-show']:
                run = args[args.index('--id') + 1]
                name = run.replace('run_', 'issue-')
                return _orca_ok({'run': {'id': run, 'coordinator_handle': holder.get(name, run.replace('run_', 'term_'))}})
            return original(args, **kwargs)

        env.run_cmd = command
        env.prepare_restart_pane = prepare = Mock(side_effect=lambda wt, route, **_: {'ok': True, 'terminal': {
            'handle': 'term_new', 'incarnationId': 'inc_new', 'worktreePath': str(wt)}})
        with patch.object(rs, '_check_worktree_agent_sessions_dead'):
            code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
        self.assertEqual((code, result.get('objective')), (0, 'issue-948'), result)
        prepare.assert_called_once()

    def _stopped_with_an_old_tab_elsewhere(self, refuse, **seats):
        """945 and 946 have stopped too; the agent of 945 left its tab open in another worktree."""
        env, sr_env, calls, live = self._many_seats(**seats)
        elsewhere = str(self.worktrees_root / 'os' / 'elsewhere')
        live[:] = [dict(live[0], worktreePath=elsewhere, agentIdentity=None)]

        def prepared(wt, route, *, objective, run_id):
            if objective in refuse:
                raise launch.Refused(refuse[objective], detail='refused in the test')
            return {'ok': True, 'terminal': {'handle': 'term_new', 'incarnationId': 'inc_new', 'worktreePath': str(wt)}}

        env.prepare_restart_pane = prepare = Mock(side_effect=prepared)
        with patch.object(rs, '_check_worktree_agent_sessions_dead'):
            code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
        return code, result, [call.kwargs['objective'] for call in prepare.call_args_list]

    def test_a_refused_restart_does_not_stop_the_next_one(self):
        code, result, tried = self._stopped_with_an_old_tab_elsewhere({'issue-945': 'coordinator_active'})
        self.assertEqual((code, result['state'], result['objective']), (0, 'prepared', 'issue-946'), result)
        self.assertEqual(tried, ['issue-945', 'issue-946'])         # exactly one restart
        self.assertEqual([(row['objective'], row['code'], row['tab']['handle']) for row in result['passed']],
                         [('issue-945', 'coordinator_active', 'term_945')])

    def test_a_job_with_an_unseen_tab_is_named_and_the_look_or_the_next_job_goes_on(self):
        """#1304 R1.10: the refusal leaves no mark that keeps a later try away."""
        env, sr_env, _, live = self._many_seats()
        live.clear()

        def prepared(wt, route, *, objective, run_id, seen=()):
            if objective == 'issue-945' and not seen:
                refused = launch.Refused('coordinator_tabs_unseen', detail='Tabs: term_old')
                refused.nothing_started = True
                raise refused
            return {'ok': True, 'terminal': {'handle': 'term_new', 'incarnationId': 'inc_new', 'worktreePath': str(wt)}}

        env.prepare_restart_pane = prepared
        unseen = {'job': 'issue-945', 'worktree': str(self.worktrees_root / 'os' / 'issue-945')}
        with patch.object(rs, '_check_worktree_agent_sessions_dead'):
            for _ in range(3):
                code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
                self.assertEqual((code, result['code'], result.get('unseen')), (3, 'coordinator_tabs_unseen', unseen), result)
            code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env, seen=['term_old'])
            self.assertEqual((code, result.get('objective')), (0, 'issue-945'), result)
            env, sr_env, _, live = self._many_seats()
            live.clear()
            env.prepare_restart_pane = prepared
            code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env, skip=['issue-945'])
            self.assertNotEqual(result.get('objective', result.get('code')), 'issue-945', result)
            self.assertNotEqual(result.get('code'), 'coordinator_tabs_unseen', result)

    def test_a_job_that_gives_way_to_a_ready_issue_is_not_called_refused(self):
        labels = {945: ['priority:now'], 960: ['priority:next'], **{n: ['priority:later'] for n in range(946, 951)}}
        code, result, tried = self._stopped_with_an_old_tab_elsewhere(
            {'issue-945': 'coordinator_active'}, labels=labels, startable=(960,))
        self.assertEqual((code, result['code'], tried), (3, 'coordinator_active', ['issue-945']))
        self.assertEqual([row['objective'] for row in result['passed']], ['issue-945'])

    def test_a_start_gives_way_only_to_a_restart_that_was_not_just_refused(self):
        labels = {945: ['priority:now'], 960: ['priority:next'], **{n: ['priority:later'] for n in range(946, 951)}}
        env, sr_env, _, live = self._many_seats(labels=labels, startable=(960,))
        live.clear()
        sr_env.run_cmd = env.run_cmd
        env.prepare_restart_pane = Mock(side_effect=launch.Refused('coordinator_active', detail='refused in the test'))
        started = Mock(side_effect=sr.StartReadyRefused('start_reached', 'The ready issue got its turn.'))

        def start():
            with patch.object(sr, '_check_memory', started):
                return sr.prepare_watch_start(self.lead_run, env=sr_env)

        with patch.object(rs, '_check_worktree_agent_sessions_dead'):
            self.assertEqual(start(), (0, {'ok': True, 'state': 'none'}))       # 945 may still be restarted: give way
            started.assert_not_called()
            code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
            self.assertEqual((code, [row['objective'] for row in result['passed']]), (3, ['issue-945']))
            self.assertEqual(start()[1]['code'], 'start_reached')               # refused: the ready issue goes first
            now = sr_env.current_time()
            sr_env.now = now + 901                                              # an old refusal no longer counts
            started.reset_mock()
            self.assertEqual(start(), (0, {'ok': True, 'state': 'none'}))
            started.assert_not_called()

    def test_a_job_with_a_stuck_tab_blocks_neither_the_starts_nor_the_restarts(self):
        """Review a1.1 and a1.2 of #1304: both steps leave out the jobs that Watch found stuck."""
        for stopped, ready, skip in (('priority:now', 'priority:next', 'issue-945'), ('priority:next', 'priority:now', 'issue-960')):
            with self.subTest(stuck=skip):
                labels = {945: [stopped], 960: [ready], **{n: ['priority:later'] for n in range(946, 951)}}
                env, sr_env, _, live = self._many_seats(labels=labels, startable=(960,))
                live.clear()
                sr_env.run_cmd = env.run_cmd
                env.prepare_restart_pane = lambda wt, route, *, objective, run_id: {'ok': True, 'terminal': {
                    'handle': 'term_new', 'incarnationId': 'inc_new', 'worktreePath': str(wt)}}
                turn = sr.StartReadyRefused('start_reached', 'The ready issue got its turn.')

                def step(**options):
                    if skip == 'issue-945':
                        with patch.object(sr, '_check_memory', side_effect=turn):
                            return sr.prepare_watch_start(self.lead_run, env=sr_env, **options)[1].get('code')
                    return rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env, **options)[1].get('objective')

                with patch.object(rs, '_check_worktree_agent_sessions_dead'):
                    self.assertIsNone(step())       # It gives way to the job that ranks higher.
                    with patch.object(sr, '_watch_start_offer_detail', wraps=sr._watch_start_offer_detail) as offer:
                        self.assertEqual(step(skip=[skip]), 'start_reached' if skip == 'issue-945' else 'issue-945')
                    self.assertLessEqual({945, 960}, {row['number'] for row in offer.call_args.args[0]})

    def test_a_refusal_after_a_new_tab_may_exist_never_starts_another(self):
        env, sr_env, _, live = self._many_seats()
        live.clear()
        env.prepare_restart_pane = prepare = Mock(return_value={'ok': False, 'code': 'coordinator_active'})
        with patch.object(rs, '_check_worktree_agent_sessions_dead'):
            code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
        self.assertEqual((code, result['code']), (3, 'coordinator_active'))
        prepare.assert_called_once()
        self.assertNotIn('passed', result)

    def test_when_every_restart_is_refused_the_first_refusal_stands(self):
        refuse = {f'issue-{number}': 'coordinator_active' for number in range(945, 951)}
        code, result, tried = self._stopped_with_an_old_tab_elsewhere(refuse)
        self.assertEqual((code, result['code'], result['detail']['objective']), (3, 'coordinator_active', 'issue-945'))
        self.assertEqual(tried, ['issue-945', 'issue-946', 'issue-947'])
        self.assertEqual([row['objective'] for row in result['passed']], tried)
        self.assertEqual(['tab' in row for row in result['passed']], [True, False, False])

    def test_a_restart_with_an_unknown_end_never_starts_another(self):
        code, result, tried = self._stopped_with_an_old_tab_elsewhere({'issue-945': 'coordinator_launch_unproved'})
        self.assertEqual((code, result['code'], tried), (3, 'restart_unknown', ['issue-945']))
        self.assertNotIn('passed', result)

    def test_no_further_restart_is_tried_when_the_time_is_used(self):
        with patch.object(rs, 'WATCH_RESTART_RETRY_SECONDS', 0):
            code, result, tried = self._stopped_with_an_old_tab_elsewhere({'issue-945': 'coordinator_active'})
        self.assertEqual((code, result['code'], tried), (3, 'coordinator_active', ['issue-945']))

    def test_watch_reads_the_chosen_seat_again_before_it_reserves_a_restart(self):
        def prepared(wt, route, *, objective, run_id):
            return {'ok': True, 'terminal': {'handle': 'term_new', 'incarnationId': 'inc_new', 'worktreePath': str(wt)}}

        for came_back in (True, False):
            with self.subTest(came_back=came_back):
                env, sr_env, calls, live = self._many_seats()
                env.prepare_restart_pane = prepare = Mock(side_effect=prepared)
                look, seen = rs.classify_objectives, []

                def classify(**kwargs):
                    result = look(**kwargs)
                    seen.append(result['restartable'][0])
                    if came_back:                       # its coordinator returns right after the look
                        live.append({**live[0], 'handle': seen[0]['run'].replace('run_', 'term_'),
                                     'worktreePath': seen[0]['worktree']})
                    calls.clear()
                    return result

                with patch.object(rs, 'WATCH_RESTART_TRIES', 1), \
                        patch.object(rs, 'classify_objectives', side_effect=classify), \
                        patch.object(rs, '_check_worktree_agent_sessions_dead'):
                    code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
                if came_back:
                    self.assertEqual((code, result['code']), (3, 'restart_seat_changed'), result)
                else:
                    self.assertEqual((code, result['state']), (0, 'prepared'), result)
                self.assertEqual(prepare.called, not came_back)
                reserved = [path.name for path in self.state_dir.rglob('restart-*.json')]
                self.assertEqual(reserved, [] if came_back else [f"restart-{seen[0]['objective']}.json"])
                own = [call for call in calls if 'path:' + seen[0]['worktree'] in call]
                self.assertTrue(any(call[:3] == ('orca', 'terminal', 'list') for call in own))
                self.assertTrue(any(call[:3] == ('orca', 'orchestration', 'run-show') and seen[0]['run'] in call
                                    for call in calls))

    def test_prepared_restart_does_not_win_after_a_complex_relabel(self):
        objective = 'issue-905'
        wt = self._make_worktree(objective)
        self._write_objective_log(objective, 905)
        row = _make_row(objective, worktree=str(wt))
        binding = dict(handle='term_905', incarnationId='inc_905', worktreePath=str(wt),
                       worktreeId='wid_905', tabId='tab', leafId='leaf', ptyId='pty')
        terminal = dict(binding, executionHostId='local', connected=True, orphaned=False, agentIdentity='codex')
        issue = {'state': 'OPEN', 'labels': []}
        env, sr_env = self._build_envs(
            objectives=[row], live_terminals=[terminal], issues={905: issue},
            seat_map={objective: {'state': 'live_idle', 'handle': binding['handle'], 'run_holder': 'term_previous'}},
        )
        record = dict(schema=rs.WATCH_RESTART_RECORD_SCHEMA, objective=objective, source='watch', state='unknown',
                      prepared=True, worktree=str(wt), boot_id=sr_env.current_boot_id(), run=row['run'],
                      lead_run=self.lead_run, terminal=binding, tier='standard', route=sr._default_codex_route(),
                      selection={'reserved_tier': 'standard', 'step_index': 2})
        with sr._start_ready_lock(sr_env) as fd, patch.object(launch, '_is_coordinator_adopted', return_value=False):
            rs._write_watch_restart_record(fd, objective, record)

            def offer():
                return rs.watch_restart_candidate(env, sr_env, fd, {binding['handle']: terminal},
                                                  lead_run=self.lead_run)[0]

            self.assertEqual(offer()['objective'], objective)
            issue['labels'] = ['deep']
            self.assertIsNone(offer())
            issue.update(labels=[], body='Tier: Complex')
            self.assertIsNone(offer())

    def test_watch_restart_leaves_slot_for_higher_priority_fresh_issue(self):
        from test_start_ready import _gh_issue

        wt = self._make_worktree('issue-904')
        self._write_objective_log('issue-904', 904)
        prepare = Mock(side_effect=AssertionError('lower-priority restart used the slot'))
        env, sr_env = self._build_envs(
            objectives=[_make_row('issue-904', run='run_904', worktree=str(wt))],
            seat_map={'issue-904': {'state': 'dead'}},
            ready_issues=[_gh_issue(905, 'Priority work', ['ready', 'priority:now'])],
            prepare_pane=prepare,
        )
        self.assertEqual(rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env),
                         (0, {'ok': True, 'state': 'none'}))
        prepare.assert_not_called()

    def test_watch_restart_leaves_priority_slot_for_prepared_start(self):
        from test_start_ready import _gh_issue

        restart_path = self._make_worktree('issue-904')
        start_path = self._make_worktree('issue-905')
        self._write_objective_log('issue-904', 904)
        binding = {'handle': 'term_905', 'incarnationId': 'inc_905', 'worktreeId': 'wid_905',
                   'worktreePath': str(start_path), 'tabId': 'tab_905', 'leafId': 'leaf_905', 'ptyId': 'pty_905'}
        live = dict(binding, executionHostId='local', connected=True, orphaned=False, agentIdentity='codex')
        prepare = Mock(side_effect=AssertionError('lower-priority restart used the slot'))
        env, sr_env = self._build_envs(
            objectives=[_make_row('issue-904', run='run_904', worktree=str(restart_path))], seat_map={},
            ready_issues=[_gh_issue(905, 'Priority work', ['ready', 'priority:now'])], live_terminals=[live],
            prepare_pane=prepare,
        )
        with sr._start_ready_lock(sr_env) as fd:
            sr._write_state_record(fd, 905, {
                'schema': sr.RECORD_SCHEMA, 'project': sr_env.project, 'repository': sr_env.repo_slug, 'issue': 905,
                'worktree': str(start_path), 'state': 'unknown', 'source': 'watch', 'prepared': True,
                'terminal': binding, 'terminal_handle': binding['handle'], 'incarnation_id': binding['incarnationId'],
                'boot_id': sr_env.current_boot_id(), 'lead_run': self.lead_run, 'route': sr._default_codex_route(),
            })
        self.assertEqual(rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env),
                         (0, {'ok': True, 'state': 'none'}))
        prepare.assert_not_called()

    def test_watch_restart_reserves_then_reoffers_the_same_terminal(self):
        restart_path = self._make_worktree('issue-904')
        self._write_objective_log('issue-904', 904)
        rows = [_make_row('issue-904', run='run_904', worktree=str(restart_path))]
        binding = {'handle': 'term_904', 'incarnationId': 'inc_904', 'worktreeId': 'wid_904',
                   'worktreePath': str(restart_path), 'tabId': 'tab_904', 'leafId': 'leaf_904', 'ptyId': 'pty_904'}
        terminals = []
        seats = {'issue-904': {'state': 'dead'}}
        prepare = Mock(return_value={'ok': True, 'terminal': binding})
        env, sr_env = self._build_envs(objectives=rows, seat_map=seats, live_terminals=terminals, prepare_pane=prepare)
        with sr._start_ready_lock(sr_env) as fd:
            for number in range(1, 3):
                path = sr_env.resolved_worktrees_root() / sr_env.project / f'issue-{number}'
                sr._write_state_record(fd, number, {'schema': sr.RECORD_SCHEMA, 'project': sr_env.project,
                                                       'repository': sr_env.repo_slug, 'issue': number,
                                                       'state': 'reserved', 'worktree': str(path)})
        code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
        self.assertEqual((code, result.get('state')), (0, 'prepared'))
        terminals.append(dict(binding, executionHostId='local', connected=True, orphaned=False, agentIdentity='codex'))
        seats['issue-904'] = {'state': 'live_idle', 'handle': binding['handle'], 'run_holder': None}
        code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
        self.assertEqual((code, result.get('state'), result.get('terminal')), (0, 'prepared', binding))
        prepare.assert_called_once()

    def test_prepare_watch_restart_respects_unknown_reservation_and_cooldown(self):
        wt = self._make_worktree('issue-904')
        self._write_objective_log('issue-904', 904)
        rows = [_make_row('issue-904', run='run_904', worktree=str(wt))]
        now = 1_800_000_000.0
        rec_path = self.state_dir / 'restart-issue-904.json'
        base_rec = {
            'schema': rs.WATCH_RESTART_RECORD_SCHEMA,
            'source': 'watch',
            'objective': 'issue-904',
            'worktree': str(wt),
            'state': 'unknown',
            'boot_id': 'boot-test-883',
            'started_at': now - 500,
            'terminal_handle': 'term_old',
        }
        rec_path.write_text(json.dumps(base_rec), encoding='utf-8')
        os.chmod(rec_path, 0o600)

        # 1) Retained unknown record blocks retry -> returns state=none.
        env, sr_env = self._build_envs(objectives=rows, seat_map={'issue-904': {'state': 'dead'}}, now=now)
        code, res = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
        self.assertEqual((code, res), (0, {'ok': True, 'state': 'none'}))
        with sr._start_ready_lock(sr_env) as fd:
            rs._check_watch_restart_claim(fd, 'issue-904', sr_env)

        # 2) Launched record within cooldown blocks retry.
        rec_path.write_text(json.dumps({**base_rec, 'state': 'launched', 'started_at': now - 30}), encoding='utf-8')
        code, res = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
        self.assertEqual((code, res), (0, {'ok': True, 'state': 'none'}))

        # 3) Launched record past cooldown whose old pane is gone allows a fresh restart.
        rec_path.write_text(json.dumps({**base_rec, 'state': 'launched', 'started_at': now - 300}), encoding='utf-8')
        binding = {
            'handle': 'term_904new', 'incarnationId': 'inc_904', 'worktreeId': 'wid_904',
            'worktreePath': str(wt), 'tabId': 'tab_904', 'leafId': 'leaf_904', 'ptyId': 'pty_904',
        }
        env2, sr_env2 = self._build_envs(
            objectives=rows,
            seat_map={'issue-904': {'state': 'dead'}},
            prepare_pane=lambda *a, **kw: {'ok': True, 'terminal': binding},
            now=now,
        )
        code, res = rs.prepare_watch_restart(self.lead_run, env=env2, sr_env=sr_env2)
        self.assertEqual(code, 0, res)
        self.assertEqual(res['state'], 'prepared')
        self.assertEqual(res['terminal']['handle'], 'term_904new')

    def test_1304_a_restart_that_left_no_tab_is_let_go_and_then_restarts_once(self):
        """R1.11: with the same Run this record blocked every later restart of the job."""
        wt = self._make_worktree('issue-904')
        self._write_objective_log('issue-904', 904)
        rows = [_make_row('issue-904', run='run_904', worktree=str(wt))]
        now = 1_800_000_000.0
        rec_path = self.state_dir / 'restart-issue-904.json'
        binding = {
            'handle': 'term_904new', 'incarnationId': 'inc_904', 'worktreeId': 'wid_904',
            'worktreePath': str(wt), 'tabId': 'tab_904', 'leafId': 'leaf_904', 'ptyId': 'pty_904',
        }
        asleep = {'handle': 'term_late', 'incarnationId': 'inc_l', 'executionHostId': 'local', 'connected': False,
                  'orphaned': False, 'worktreePath': str(wt)}
        for state in ('unknown', 'reserved'):
            for age, tabs, starts in ((599, (), 0), (601, (asleep,), 0), (601, (), 1)):
                with self.subTest(state=state, age=age, tabs=len(tabs)):
                    rec_path.write_text(json.dumps({
                        'schema': rs.WATCH_RESTART_RECORD_SCHEMA, 'source': 'watch', 'objective': 'issue-904',
                        'worktree': str(wt), 'run': 'run_904', 'state': state, 'boot_id': 'boot-test-883',
                        'started_at': now - age, 'terminal_handle': None}), encoding='utf-8')
                    os.chmod(rec_path, 0o600)
                    prepare = Mock(return_value={'ok': True, 'terminal': binding})
                    env, sr_env = self._build_envs(objectives=rows, seat_map={'issue-904': {'state': 'dead'}},
                                                   live_terminals=tabs, prepare_pane=prepare, now=now)
                    for _ in range(2):
                        code, res = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
                        self.assertEqual(code, 0, res)
                    self.assertEqual(prepare.call_count, starts)

    def test_prepare_watch_restart_holds_on_sleeping_or_non_dead_agent_session(self):
        wt = self._make_worktree('issue-908')
        self._write_objective_log('issue-908', 908)
        rows = [_make_row('issue-908', run='run_908', worktree=str(wt))]
        prepare_calls = []

        def fake_prepare(*args, **kwargs):
            prepare_calls.append((args, kwargs))
            return {'ok': True, 'terminal': {
                'handle': 'term_908new', 'incarnationId': 'inc_908', 'worktreeId': 'wid_908',
                'worktreePath': str(wt), 'tabId': 'tab_908', 'leafId': 'leaf_908', 'ptyId': 'pty_908',
            }}

        # 1) Sleeping/restored terminal session (done + non-empty places) holds restart with zero mutations.
        sleeping_row = {
            'orcaSessionId': 'sess-sleep-908', 'kind': 'terminal', 'state': 'done', 'hostId': 'local',
            'worktreeId': f'repo::{wt}', 'title': 'Coordinator │ neon/med │ #908',
        }
        env_sleep, sr_sleep = self._build_envs(
            objectives=rows,
            seat_map={'issue-908': {'state': 'dead'}},
            agent_list=[sleeping_row],
            agent_show={'sess-sleep-908': {'orcaSessionId': 'sess-sleep-908', 'kind': 'terminal', 'places': [{'paneKey': 'p1'}]}},
            prepare_pane=fake_prepare,
        )
        code, res = rs.prepare_watch_restart(self.lead_run, env=env_sleep, sr_env=sr_sleep)
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'restart_held_sleeping_session')
        self.assertEqual(prepare_calls, [])
        self.assertFalse((self.state_dir / 'restart-issue-908.json').exists())

        # 3) Proven-dead sidebar row (done + places=[]) does not block restart.
        env_dead, sr_dead = self._build_envs(
            objectives=rows,
            seat_map={'issue-908': {'state': 'dead'}},
            agent_list=[sleeping_row],
            agent_show={'sess-sleep-908': {'orcaSessionId': 'sess-sleep-908', 'kind': 'terminal', 'places': []}},
            prepare_pane=fake_prepare,
        )
        code_d, res_d = rs.prepare_watch_restart(self.lead_run, env=env_dead, sr_env=sr_dead)
        self.assertEqual(code_d, 0, res_d)
        self.assertEqual(res_d['state'], 'prepared')
        self.assertEqual(len(prepare_calls), 1)

    def test_prepare_watch_restart_holds_on_contradictory_agent_show(self):
        cases = (
            (908, {'orcaSessionId': 'sess-908', 'kind': 'chat', 'places': []}),
            (909, {'orcaSessionId': 'other-session', 'kind': 'terminal', 'places': []}),
            (910, {'orcaSessionId': 'sess-910', 'kind': 'terminal', 'hostId': 'remote', 'places': []}),
            (911, {'orcaSessionId': 'sess-911', 'kind': 'terminal', 'hostId': None, 'places': []}),
            (912, {'orcaSessionId': 'sess-912', 'kind': 'terminal', 'places': [],
                   'hostScope': {'hostIds': ['local'], 'omittedHostIds': ['local']}}),
            (913, {'orcaSessionId': 'sess-913', 'kind': 'terminal', 'state': 'working', 'places': []}),
            (914, {'orcaSessionId': 'sess-914', 'kind': 'terminal', 'truncated': True, 'places': []}),
            (915, {'orcaSessionId': 'sess-915', 'kind': 'terminal', 'partialHostErrors': ['local'], 'places': []}),
            (916, {'orcaSessionId': 'sess-916', 'kind': 'terminal', 'worktreeId': 'repo::/other/worktree', 'places': []}),
        )
        for number, shown in cases:
            with self.subTest(shown=shown):
                objective = f'issue-{number}'
                worktree = self._make_worktree(objective)
                self._write_objective_log(objective, number)
                session = {'orcaSessionId': f'sess-{number}', 'kind': 'terminal', 'state': 'done',
                           'hostId': 'local', 'worktreeId': f'repo::{worktree}'}
                prepare = Mock(return_value={'ok': True, 'terminal': {}})
                env, sr_env = self._build_envs(
                    objectives=[_make_row(objective, run=f'run_{number}', worktree=str(worktree))],
                    seat_map={objective: {'state': 'dead'}},
                    agent_list=[session],
                    agent_show={session['orcaSessionId']: shown},
                    prepare_pane=prepare,
                )
                code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
                self.assertEqual((code, result.get('code')), (3, 'restart_held_sleeping_session'))
                prepare.assert_not_called()
                self.assertFalse((self.state_dir / f'restart-{objective}.json').exists())

        # A list row whose worktreeId disagrees with the requested worktree also holds restart.
        wt_mismatch = self._make_worktree('issue-917')
        self._write_objective_log('issue-917', 917)
        foreign_row = {'orcaSessionId': 'sess-917', 'kind': 'terminal', 'state': 'done',
                       'hostId': 'local', 'worktreeId': 'repo::/other/worktree'}
        prepare = Mock(return_value={'ok': True, 'terminal': {}})
        env_m, sr_m = self._build_envs(
            objectives=[_make_row('issue-917', run='run_917', worktree=str(wt_mismatch))],
            seat_map={'issue-917': {'state': 'dead'}},
            agent_list=[foreign_row],
            agent_show={'sess-917': {'orcaSessionId': 'sess-917', 'kind': 'terminal', 'places': []}},
            prepare_pane=prepare,
        )
        code_m, res_m = rs.prepare_watch_restart(self.lead_run, env=env_m, sr_env=sr_m)
        self.assertEqual((code_m, res_m.get('code')), (3, 'restart_held_sleeping_session'))
        prepare.assert_not_called()

    def test_incomplete_local_agent_inventory_holds_direct_and_cached_reads(self):
        worktree = self._make_worktree('issue-908')
        base = {'agents': [], 'truncated': False,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
        for changes in (
            {'hostScope': {'hostIds': ['local'], 'omittedHostIds': ['local']}},
            {'hostScope': {'hostIds': ['local', 'laptop-1'], 'omittedHostIds': []}},
            {'hostScope': {'hostIds': ['local'], 'omittedHostIds': [123]}},
            {'hostScope': {'hostIds': [], 'omittedHostIds': ['local']}},
            {'truncated': True},
            {'truncated': None},
            {'nextCursor': 'another-page'},
            {'totalCount': 1},
            {'partialHostErrors': ['local']},
            {'page': {'hasMore': True}},
        ):
            env = rs.ResumeStoppedEnv(run_cmd=Mock(return_value=_orca_ok({**base, **changes})))
            for name, read in (
                ('worktree', lambda: rs._check_worktree_agent_sessions_dead(worktree, env)),
                ('cached', lambda: rs.priority._agent_sessions(env)),
            ):
                with self.subTest(read=name, changes=changes):
                    with self.assertRaises(rs.ResumeStoppedRefused) as refused:
                        read()
                    self.assertEqual(refused.exception.code, 'orca_agent_list_unavailable')

    def test_prepared_restart_claim_survives_omitted_restorable_pane(self):
        worktree = self._make_worktree('issue-908')
        self._write_objective_log('issue-908', 908)
        binding = {'handle': 'term_908', 'incarnationId': 'inc_908', 'worktreeId': 'wid_908',
                   'worktreePath': str(worktree), 'tabId': 'tab_908', 'leafId': 'leaf_908', 'ptyId': 'pty_908'}
        prepare = Mock(return_value={'ok': True, 'terminal': binding})
        env, sr_env = self._build_envs(
            objectives=[_make_row('issue-908', run='run_908', worktree=str(worktree))],
            seat_map={'issue-908': {'state': 'dead'}},
            prepare_pane=prepare,
        )
        self.assertEqual(rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)[1]['state'], 'prepared')
        claim = self.state_dir / 'restart-issue-908.json'
        saved = claim.read_bytes()

        # 1) Zero-row terminal list (no visualLayouts, empty topologyRevisions) + empty agent list + stale handle:
        # Orca 1.4.304 omits an unmounted restorable tab and a slept session; claim stays held and untouched.
        self.assertEqual(rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env),
                         (0, {'ok': True, 'state': 'none'}))
        with sr._start_ready_lock(sr_env) as fd:
            with self.assertRaises(rs.ResumeStoppedRefused) as refused:
                rs._check_watch_restart_claim(fd, 'issue-908', sr_env)
        self.assertEqual(refused.exception.code, 'watch_restart_reserved')
        self.assertEqual(claim.read_bytes(), saved)

        # 2) Other live tabs present in the same worktree (visualLayouts projected only for visible leaves)
        # still cannot prove the claimed restorable tab is gone; manual resume paths also hold under the lock.
        other_tab = {
            'handle': 'term_other908', 'incarnationId': 'inc_other', 'worktreeId': 'wid_908',
            'worktreePath': str(worktree), 'tabId': 'tab_other', 'leafId': 'leaf_other',
            'executionHostId': 'local', 'connected': True, 'orphaned': False, 'agentIdentity': None,
        }
        env_other, sr_other = self._build_envs(
            objectives=[_make_row('issue-908', run='run_908', worktree=str(worktree))],
            seat_map={'issue-908': {'state': 'dead'}},
            live_terminals=[other_tab],
            prepare_pane=prepare,
        )
        env_other.verify_lead = lambda _project: self.lead_run
        env_other.admission_env = sr_other
        env_other.resume_coordinator = Mock()
        self.assertEqual(rs.prepare_watch_restart(self.lead_run, env=env_other, sr_env=sr_other),
                         (0, {'ok': True, 'state': 'none'}))
        code_obj, res_obj = rs.run_resume_objective('issue-908', env=env_other)
        self.assertEqual((code_obj, res_obj.get('code')), (3, 'watch_restart_reserved'))
        code_all, res_all = rs.run_resume_all(env=env_other)
        self.assertEqual(code_all, 0)
        self.assertEqual(res_all['results'][0]['reason'], 'watch_restart_reserved')
        env_other.resume_coordinator.assert_not_called()
        self.assertEqual(claim.read_bytes(), saved)
        prepare.assert_called_once()

    def test_watch_reserved_claim_and_contradictory_seat_observations_hold(self):
        worktree = self._make_worktree('issue-918')
        self._write_objective_log('issue-918', 918)
        row = _make_row('issue-918', run='run_918', worktree=str(worktree))
        rec_path = self.state_dir / 'restart-issue-918.json'
        reserved_rec = {
            'schema': rs.WATCH_RESTART_RECORD_SCHEMA,
            'source': 'watch',
            'objective': 'issue-918',
            'worktree': str(worktree),
            'state': 'reserved',
            'boot_id': 'boot-test-883',
            'started_at': 1_800_000_000.0,
            'terminal_handle': None,
        }
        rec_path.write_text(json.dumps(reserved_rec), encoding='utf-8')
        os.chmod(rec_path, 0o600)
        env, sr_env = self._build_envs(objectives=[row], seat_map={'issue-918': {'state': 'dead'}})
        env.verify_lead = lambda _project: self.lead_run
        env.admission_env = sr_env
        env.resume_coordinator = Mock()
        code, res = rs.run_resume_objective('issue-918', env=env)
        self.assertEqual((code, res.get('code')), (3, 'watch_restart_reserved'))
        env.resume_coordinator.assert_not_called()

        # Contradictory terminal list scope, terminal show handle, or run-show ID never classify a seat as dead.
        pod_row = pod_reads.Row(objective='issue-918', repository='j3w1/os',
                                worktree=str(worktree), branch='orca/issue-918', run='run_918',
                                target='train', opened='2026-12-13T00:00:00Z')
        for label, replies, expected_reason in (
            ('contradictory_scope', {
                'run': {'id': 'run_918', 'coordinator_handle': None},
                'list': {'terminals': [], 'truncated': False, 'totalCount': 0,
                         'hostScope': {'hostIds': ['local'], 'omittedHostIds': ['local']}},
            }, 'orca_terminal_list_failed'),
            ('truncated_list', {
                'run': {'id': 'run_918', 'coordinator_handle': None},
                'list': {'terminals': [], 'truncated': True, 'totalCount': 0},
            }, 'orca_terminal_list_failed'),
            ('mismatched_run_show', {
                'run': {'id': 'run_other', 'coordinator_handle': None},
                'list': {'terminals': []},
            }, 'orca_run_show_failed'),
            ('mismatched_terminal_show', {
                'run': {'id': 'run_918', 'coordinator_handle': None},
                'list': {'terminals': [{'handle': 'term_918'}]},
                'show': {'handle': 'term_other', 'executionHostId': 'local', 'connected': True,
                         'orphaned': False, 'worktreePath': str(worktree)},
            }, 'orca_terminal_show_failed'),
        ):
            with self.subTest(case=label):
                def _seat_cmd(args, *, timeout=30, _r=replies):
                    if args[:3] == ['orca', 'orchestration', 'run-show']:
                        return _orca_ok({'run': _r['run']})
                    if args[:3] == ['orca', 'terminal', 'list']:
                        return _orca_ok(_r['list'])
                    if args[:3] == ['orca', 'terminal', 'show']:
                        return _orca_ok({'terminal': _r['show']})
                    raise AssertionError(f'Unexpected command: {args}')

                obs = rs._observe_seat(pod_row, [], rs.ResumeStoppedEnv(run_cmd=_seat_cmd), {'worktrees': []})
                self.assertEqual(obs, {'state': 'unknown', 'reason': expected_reason})

    def test_prepare_watch_restart_handles_active_refusal_and_gates(self):
        wt = self._make_worktree('issue-905')
        self._write_objective_log('issue-905', 905)
        rows = [_make_row('issue-905', run='run_905', worktree=str(wt))]

        # Root and bad lead_run refused before lock/classification.
        env_root, sr_root = self._build_envs(objectives=rows, seat_map={'issue-905': {'state': 'dead'}}, euid=0)
        self.assertEqual(rs.prepare_watch_restart(self.lead_run, env=env_root, sr_env=sr_root)[1]['code'], 'root_forbidden')
        env_ok, sr_ok = self._build_envs(objectives=rows, seat_map={'issue-905': {'state': 'dead'}})
        self.assertEqual(rs.prepare_watch_restart('', env=env_ok, sr_env=sr_ok)[1]['code'], 'lead_run_unknown')

        # Route refusal with detail=None maps cleanly via launch.REFUSAL_HINTS (no AttributeError).
        with patch.object(launch, 'select_coordinator_launch_route', side_effect=launch.Refused('coordinator_no_eligible_route')):
            code_nr, res_nr = rs.prepare_watch_restart(self.lead_run, env=env_ok, sr_env=sr_ok)
        self.assertEqual(code_nr, 3)
        self.assertEqual(res_nr['code'], 'coordinator_no_eligible_route')
        self.assertTrue(res_nr['message'])

        # coordinator_active marks failed_no_effect so it doesn't wedge future sweeps.
        def raise_active(*_a, **_kw):
            raise launch.Refused('coordinator_active', detail='pane open')

        env_act, sr_act = self._build_envs(
            objectives=rows, seat_map={'issue-905': {'state': 'dead'}}, prepare_pane=raise_active,
        )
        code, res = rs.prepare_watch_restart(self.lead_run, env=env_act, sr_env=sr_act)
        self.assertEqual(code, 3)
        self.assertEqual(res['code'], 'coordinator_active')
        saved = json.loads((self.state_dir / 'restart-issue-905.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['state'], 'failed_no_effect')

        # Unconfirmed prepare retains state=unknown.
        env_unc, sr_unc = self._build_envs(
            objectives=rows,
            seat_map={'issue-905': {'state': 'dead'}},
            prepare_pane=lambda *a, **kw: {'ok': False, 'code': 'tui_idle_not_reached', 'terminal': {'handle': 'term_905'}},
        )
        code2, res2 = rs.prepare_watch_restart(self.lead_run, env=env_unc, sr_env=sr_unc)
        self.assertEqual(code2, 3)
        self.assertEqual(res2['code'], 'tui_idle_not_reached')
        saved2 = json.loads((self.state_dir / 'restart-issue-905.json').read_text(encoding='utf-8'))
        self.assertEqual(saved2['state'], 'unknown')

    def test_submit_watch_restart_pins_receipt_and_retains_ambiguous_send(self):
        import om_roles_thin as roles

        wt = self._make_worktree('issue-906')
        binding = {
            'handle': 'term_906', 'incarnationId': 'inc_906', 'worktreeId': 'wid_906',
            'worktreePath': str(wt), 'tabId': 'tab_906', 'leafId': 'leaf_906', 'ptyId': 'pty_906',
        }
        shown = dict(binding, executionHostId='local', connected=True, orphaned=False, agentIdentity='codex')
        placement = ['child_gen', 'parent_id', 'parent_gen']
        receipt = {'placement': placement}
        saved = {
            'schema': rs.WATCH_RESTART_RECORD_SCHEMA,
            'source': 'watch',
            'objective': 'issue-906',
            'worktree': str(wt),
            'run': 'run_906',
            'state': 'unknown',
            'prepared': True,
            'boot_id': 'boot-test-883',
            'started_at': 1_800_000_000.0,
            'route': sr._default_codex_route(),
            'selection': {'step_index': 1, 'skips': []},
            'terminal': binding,
            'terminal_handle': binding['handle'],
            'incarnation_id': binding['incarnationId'],
            'lead_run': self.lead_run,
        }
        rec_path = self.state_dir / 'restart-issue-906.json'
        rec_path.write_text(json.dumps(saved), encoding='utf-8')
        os.chmod(rec_path, 0o600)
        self._write_objective_log('issue-906', 906)
        env, sr_env = self._build_envs(objectives=[_make_row('issue-906', run='run_906', worktree=str(wt))],
                                     seat_map={'issue-906': {'state': 'live_idle', 'handle': binding['handle'],
                                                             'run_holder': None}},
                                     live_terminals=[shown])
        env.verify_lead = lambda _project: self.lead_run
        env.admission_env = sr_env
        env.resume_coordinator = Mock()

        def submit(digest):
            return rs.submit_watch_restart('issue-906', self.lead_run, binding, digest, sr_env=sr_env)

        with patch.object(launch, 'coordinator_status_path'), \
                patch.object(roles, 'read_status_file', return_value=receipt), \
                patch.object(launch, 'coordinator_workspace', return_value=({}, placement)), \
                patch.object(launch, '_run_coordinator_holder', return_value='term_previous'), \
                patch.object(launch, '_local_call') as native:
            # 1) Wrong digest fails before send.
            native.return_value = {'terminal': shown}
            self.assertFalse(submit('wrong')['ok'])
            self.assertEqual(native.call_count, 1)

            # 1b) Source issue labeled wait:* / on-hold:* or with malformed labels fails closed before prompt_attempted.
            digest = sr.watch_receipt_digest(receipt)
            for case_name, labels_payload in (
                ('on-hold:j3w1', [{'name': 'on-hold:j3w1'}]),
                ('wait:event', [{'name': 'wait:event'}]),
                ('malformed-entry', [{}]),
                ('tier-conflict', [{'name': 'deep'}]),
            ):
                with self.subTest(case=case_name):
                    _, held_sr_env = self._build_envs(
                        objectives=[_make_row('issue-906', run='run_906', worktree=str(wt))],
                        seat_map={'issue-906': {'state': 'live_idle', 'handle': binding['handle'],
                                                'run_holder': None}},
                        live_terminals=[shown],
                        issues={906: {'state': 'OPEN', 'labels': labels_payload}},
                    )
                    native.side_effect = [{'terminal': shown}, {'worktrees': []}]
                    with patch.object(launch, '_send_coordinator_prompt') as send_prompt:
                        res_held = rs.submit_watch_restart(
                            'issue-906', self.lead_run, binding, digest, sr_env=held_sr_env,
                        )
                    self.assertFalse(res_held['ok'])
                    send_prompt.assert_not_called()
                    self.assertFalse(json.loads(rec_path.read_text()).get('prompt_attempted'))

            # 2) Timeout on send retains state=unknown + prompt_attempted=True and blocks repeat.
            digest = sr.watch_receipt_digest(receipt)
            healthy = sr_env.memory_reader
            sr_env.memory_reader = lambda: (20 * 1024**3, 7 * 1024**3)
            native.side_effect = [{'terminal': shown}, {'worktrees': []}]
            native.reset_mock()
            self.assertEqual(submit(digest)['code'], 'workload_memory_low')
            self.assertEqual(native.call_count, 2)
            self.assertFalse(json.loads(rec_path.read_text()).get('prompt_attempted'))
            with sr._start_ready_lock(sr_env) as fd:
                with self.assertRaisesRegex(rs.ResumeStoppedRefused, 'submission claim'):
                    rs._check_watch_restart_claim(fd, 'issue-906', sr_env)
            sr_env.memory_reader = healthy
            code, bulk = rs.run_resume_all(env=env)
            self.assertEqual(code, 0)
            self.assertEqual(bulk['results'][0]['reason'], 'watch_restart_reserved')
            env.resume_coordinator.assert_not_called()
            with self.assertRaises(sr.StartReadyRefused), sr._admission_attempt(sr_env, 'manual_restart', 'issue-906'):
                raise sr.StartReadyRefused('host_memory_low', 'Fixture refusal')
            env.issue_reader = lambda _number: {'state': 'OPEN', 'labels': [{'name': sr.HOLD_LABEL}]}
            code, bulk = rs.run_resume_all(env=env)
            self.assertEqual((code, bulk['results'][0]['reason']), (0, sr.HOLD_LABEL))
            journal = json.loads((self.state_dir / 'delivery-refusals.json').read_text())
            self.assertFalse(next(row for row in journal if row['source'] == 'manual_restart' and
                                  row['reason'] == 'host_memory_low')['active'])
            waiting_env, wait_admission = self._build_envs(
                objectives=[_make_row('issue-906', run='run_906', worktree=str(wt))], seat_map={},
                waits=[{'objective': 'issue-906', 'type': 'owner', 'value': 'owner-answer', 'at': 1_799_999_000}],
            )
            waiting_env.verify_lead = env.verify_lead
            waiting_env.admission_env = wait_admission
            with self.assertRaises(sr.StartReadyRefused), sr._admission_attempt(wait_admission, 'manual_restart', 'issue-906'):
                raise sr.StartReadyRefused('host_memory_low', 'Fixture refusal')
            code, bulk = rs.run_resume_all(env=waiting_env)
            self.assertEqual((code, bulk['results'][0]['reason']), (0, 'wait:owner:owner-answer'))
            journal = json.loads((self.state_dir / 'delivery-refusals.json').read_text())
            self.assertFalse(journal[-1]['active'])
            for state, expected in (('OPEN', 'prepared'), ('CLOSED', 'none'), (None, 'none')):
                with self.subTest(state=state):
                    env.issue_reader = lambda _number: {'state': state, 'labels': []}
                    code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
                    self.assertEqual((code, result['state']), (0, expected))
            env.issue_reader = lambda _number: {'state': 'OPEN', 'labels': []}
            with patch.object(launch, '_is_coordinator_adopted', return_value=True):
                self.assertEqual(rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env),
                                 (0, {'ok': True, 'state': 'none'}))
                self.assertEqual(json.loads(rec_path.read_text())['state'], 'unknown')

            original_run = env.run_cmd
            run_reads = []

            def observed_commands(args, *, timeout=30):
                if args[:3] == ['orca', 'orchestration', 'run-show']:
                    run_reads.append(args)
                    if len(run_reads) != 1:
                        return 124, '', 'Orca run-show timed out'
                    return _orca_ok({'run': {'id': 'run_906', 'coordinator_handle': binding['handle']}})
                if args[:3] == ['orca', 'terminal', 'show']:
                    return _orca_ok({'terminal': shown})
                if args[:3] == ['orca', 'terminal', 'wait']:
                    return _orca_ok({'wait': {'satisfied': True}})
                return original_run(args, timeout=timeout)

            with (patch.object(env, 'seat_observer', None), patch.object(env, 'run_cmd', side_effect=observed_commands),
                  patch.object(launch, 'read_coordinator_launch', return_value={'route': saved['route']}),
                  patch.object(launch, '_is_coordinator_adopted', return_value=False)):
                self.assertEqual(rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env),
                                 (0, {'ok': True, 'state': 'none'}))
                self.assertEqual(len(run_reads), 1)
                self.assertEqual(json.loads(rec_path.read_text())['state'], 'unknown')

            native.reset_mock()
            native.side_effect = [{'terminal': shown}, {'worktrees': []}, subprocess.TimeoutExpired('orca', 5)]
            self.assertFalse(submit(digest)['ok'])
            self.assertEqual(native.call_args.args[1:3], ('terminal', 'send'))
            rec_after = json.loads(rec_path.read_text(encoding='utf-8'))
            self.assertEqual(rec_after['state'], 'unknown')
            self.assertTrue(rec_after['prompt_attempted'])
            native.reset_mock()
            self.assertFalse(submit(digest)['ok'])
            native.assert_not_called()

            # 3) Accepted send transitions to launched with pod resume prompt.
            rec_path.write_text(json.dumps(saved), encoding='utf-8')
            native.side_effect = [
                {'terminal': shown},
                {'worktrees': []},
                {'send': {'accepted': True, 'handle': binding['handle'],
                          'prompt': {'stages': ['input_accepted', 'turn_started'],
                                     'observation': 'turn_started'}}},
            ]
            self.assertEqual(submit(digest), {'ok': True, 'objective': 'issue-906', 'state': 'restarted'})
            sent_args = native.call_args.args
            self.assertEqual(sent_args[1:3], ('terminal', 'send'))
            sent_text = sent_args[sent_args.index('--text') + 1]
            self.assertIn('pod resume --objective issue-906', sent_text)
            self.assertEqual(json.loads(rec_path.read_text(encoding='utf-8'))['state'], 'launched')

        saved_text = json.dumps(saved)
        rec_path.write_text(saved_text, encoding='utf-8')
        no_pane_env, after_boot = self._build_envs(
            objectives=[_make_row('issue-906', run='run_906', worktree=str(wt))], seat_map={},
        )
        after_boot.boot_id_reader = lambda: 'new-boot'
        self.assertEqual(rs.prepare_watch_restart(self.lead_run, env=no_pane_env, sr_env=after_boot),
                         (0, {'ok': True, 'state': 'none'}))
        with sr._start_ready_lock(after_boot) as fd:
            with self.assertRaisesRegex(rs.ResumeStoppedRefused, 'submission claim'):
                rs._check_watch_restart_claim(fd, 'issue-906', after_boot)
        self.assertEqual(rec_path.read_text(), saved_text)

    def test_prepare_watch_restart_pane_refuses_live_pane_and_non_permanent_route(self):
        wt = '/home/j3w1/worktrees/os/issue-907'
        route = sr._default_codex_route()

        @contextlib.contextmanager
        def noop_lock(_wt):
            yield

        # Non-permanent route refused.
        with patch.object(launch, '_normalize_coordinator_worktree', return_value=pathlib.Path(wt)):
            with self.assertRaises(launch.Refused) as bad_route:
                launch.prepare_watch_restart_pane(
                    wt, {'agent': 'codex', 'model': 'custom-model', 'effort': 'high'}, objective='issue-907',
                )
            self.assertEqual(bad_route.exception.code, 'coordinator_launch_unproved')

        # Existing live pane refused under lock.
        with patch.object(launch, '_normalize_coordinator_worktree', return_value=pathlib.Path(wt)), \
                patch.object(launch, '_is_registered_repo', return_value=True), \
                patch.object(launch, '_coordinator_worktree_lock', side_effect=noop_lock), \
                patch.object(launch, '_run_coordinator_holder', return_value='term_live'), \
                patch.object(launch, '_worktree_coordinator_panes', return_value=[{'terminal': {'handle': 'term_live'}}]):
            with self.assertRaises(launch.Refused) as active_exc:
                launch.prepare_watch_restart_pane(wt, route, objective='issue-907', run_id='run_907')
            self.assertEqual(active_exc.exception.code, 'coordinator_active')

        # Dead seat launches pane and waits for tui-idle without host /proc check or terminal send.
        binding = {'handle': 'term_new907', 'worktreePath': wt}
        with patch.object(launch, '_normalize_coordinator_worktree', return_value=pathlib.Path(wt)), \
                patch.object(launch, '_is_registered_repo', return_value=True), \
                patch.object(launch, '_coordinator_worktree_lock', side_effect=noop_lock), \
                patch.object(launch, '_run_coordinator_holder', return_value=None), \
                patch.object(launch, '_worktree_coordinator_panes', return_value=[]), \
                patch.object(launch, '_launch_coordinator_pane', return_value={'terminal': binding}) as launch_pane, \
                patch.object(launch, '_local_call', return_value={'wait': {'satisfied': True}}) as local_call:
            res = launch.prepare_watch_restart_pane(wt, route, objective='issue-907', run_id='run_907', wait_ms=5)
        self.assertTrue(res['ok'])
        self.assertEqual(res['terminal'], binding)
        launch_pane.assert_called_once()
        self.assertEqual(local_call.call_args.args[1:3], ('terminal', 'wait'))

    def test_1090_watch_absent_refusal_routing_shared_cap_prepared_branch_and_strict_records(self):
        """#1090: Watch absent-refusal next-step routing, unroutable skipping, shared 6h cap, #1058 prepared branch, duplicate keys."""
        from om_roles_thin import COORDINATOR_ROUTES_BY_TIER

        wt_ref = self._make_worktree('issue-1091a')
        wt_dead = self._make_worktree('issue-1091b')
        self._write_objective_log('issue-1091a', 10911)
        self._write_objective_log('issue-1091b', 10912)
        row_ref = _make_row('issue-1091a', run='run_1091a', worktree=str(wt_ref))
        row_dead = _make_row('issue-1091b', run='run_1091b', worktree=str(wt_dead))

        complex_sol = dict(COORDINATOR_ROUTES_BY_TIER['complex'][1])
        complex_opus = dict(COORDINATOR_ROUTES_BY_TIER['complex'][2])
        now_ts = 1_797_200_000.0
        binding = {
            'handle': 'term_opus-new', 'incarnationId': 'inc_n1', 'worktreeId': 'wid_1091a',
            'worktreePath': str(wt_ref), 'tabId': 'tab_n1', 'leafId': 'leaf_n1', 'ptyId': 'pty_n1',
        }
        prepared_calls = []

        def fake_prepare(wt, route, *, objective, run_id=None):
            prepared_calls.append((str(wt), dict(route), objective, run_id))
            return {'ok': True, 'terminal': binding}

        full_311_rollout_msg = (
            'This content was flagged for possible cybersecurity risk. '
            'If this seems wrong, try rephrasing your request. '
            'If you’re doing authorized security work that requires more cyber permissive safeguards, '
            'apply for Daybreak access via https://platform.openai.com/settings/organization/status-and-access before retrying.'
        )
        absent_seat = {
            'state': 'stopped_quota',
            'seat_absent': True,
            'refusal_kind': 'content_refusal',
            'refused_reason': full_311_rollout_msg,
            'refused_agent': 'codex',
            'prior_terminal': 'term_sol-gone',
        }
        env, sr_env = self._build_envs(
            objectives=[row_ref, row_dead],
            seat_map={'issue-1091a': absent_seat, 'issue-1091b': {'state': 'dead'}},
            prepare_pane=fake_prepare,
            now=now_ts,
        )
        # 1. Absent content-refused Complex Sol (step 2) with full 311-char rollout message (a1.1) advances to
        #    Complex Opus (step 3, never returning to earlier step 1 Neon), recording handoff_reason, prior_route,
        #    prior_terminal, and 240-char display refusal_reason.
        with patch.object(launch, '_stored_coordinator_receipt_route', return_value=complex_sol):
            code, res = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
        self.assertEqual(code, 0, res)
        self.assertEqual(res['state'], 'prepared')
        self.assertEqual(res['objective'], 'issue-1091a')
        self.assertEqual(res['route'], complex_opus)
        self.assertEqual(prepared_calls[0][1], complex_opus)
        saved = json.loads((self.state_dir / 'restart-issue-1091a.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['handoff_reason'], 'content_refusal')
        self.assertEqual(saved['refusal_reason'], full_311_rollout_msg[:240])
        self.assertEqual(saved['prior_route'], complex_sol)
        self.assertEqual(saved['prior_terminal'], 'term_sol-gone')
        self.assertEqual(saved['tier'], 'complex')

        # 2. #1058 prepared-restart branch: external live-sweep hops hitting cap (2) block BOTH _eligible_prepared_restarts
        #    AND submit_watch_restart (before setting prompt_attempted=True!), while another repo's hops (a1.6) do not.
        two_ext_hops = {'j3w1/os::issue-1091a': [
            {'at': now_ts - 600, 'source': 'sweep', 'terminal': 'term_s1'},
            {'at': now_ts - 300, 'source': 'sweep', 'terminal': 'term_s2'},
        ]}
        other_repo_hops = {'j3w1/other-repo::issue-1091a': [
            {'at': now_ts - 600, 'source': 'sweep', 'terminal': 'term_o1'},
            {'at': now_ts - 300, 'source': 'sweep', 'terminal': 'term_o2'},
        ]}
        live_term = {
            **binding, 'executionHostId': 'local', 'connected': True, 'orphaned': False, 'agentIdentity': 'claude',
        }
        receipt = {'route': complex_opus, 'tier': 'complex', 'placement': {'tree': 'ok'}}
        digest = sr.watch_receipt_digest(receipt)
        env_prep, sr_prep = self._build_envs(
            objectives=[row_ref],
            seat_map={'issue-1091a': {'state': 'live_idle', 'handle': binding['handle'], 'run_holder': 'term_sol-gone'}},
            live_terminals=[live_term],
            now=now_ts + 10,
        )
        orig_sr_cmd = sr_prep.run_cmd
        live_pod_state = {'dropped': False, 'drop_on_config': False, 'waits': [], 'refusals': [{
            'objective': 'issue-1091a', 'run': 'run_1091a', 'terminal': 'term_sol-gone',
            'why': full_311_rollout_msg, 'at': int(now_ts), 'fact': 1,
        }]}

        def sr_pod_cmd(args, *, timeout=30):
            if args == ['pod', 'config', '--json'] and live_pod_state['drop_on_config']:
                live_pod_state['dropped'] = True
            if args == ['pod', 'status', '--all', '--json']:
                rc, out, err = orig_sr_cmd(args, timeout=timeout)
                payload = json.loads(out)
                if live_pod_state['dropped']:
                    payload['objectives'] = []
                payload['waits'] = list(live_pod_state['waits'])
                payload['coordinator_refusals'] = list(live_pod_state['refusals'])
                return rc, json.dumps(payload), err
            return orig_sr_cmd(args, timeout=timeout)

        sr_prep.run_cmd = sr_pod_cmd
        code_cap_prep, res_cap_prep = rs.prepare_watch_restart(
            self.lead_run, env=env_prep, sr_env=sr_prep, external_handoff_hops=two_ext_hops,
        )
        self.assertEqual((code_cap_prep, res_cap_prep), (0, {'ok': True, 'state': 'none'}))

        sent_prompts = []
        with patch.object(launch, 'coordinator_status_path'), \
                patch.object(launch, '_local_call', side_effect=lambda _n, *a, **kw: (
                {'terminal': live_term} if a[:2] == ('terminal', 'show') else {'worktrees': []})), \
                patch('om_roles_thin.read_status_file', return_value=receipt), \
                patch.object(launch, 'coordinator_workspace', return_value=({'unverifiableTerminalCount': 0}, {'tree': 'ok'})), \
                patch.object(launch, '_is_coordinator_adopted', return_value=False), \
                patch.object(launch, '_run_coordinator_holder', return_value='term_sol-gone') as holder_mock, \
                patch.object(launch, '_send_coordinator_prompt', side_effect=lambda h, p, **kw: (sent_prompts.append(p), (True, None))[1]):
            sub_cap = rs.submit_watch_restart(
                'issue-1091a', self.lead_run, binding, digest,
                sr_env=sr_prep, external_handoff_hops=two_ext_hops,
            )
            self.assertEqual(sub_cap, {'ok': False, 'code': 'max_auto_handoffs_reached'})
            self.assertEqual(sent_prompts, [])
            self.assertFalse(json.loads((self.state_dir / 'restart-issue-1091a.json').read_text()).get('prompt_attempted'))

            # a1.4 / a2.3: Objective dropped before submit OR during pod config read -> fails closed BEFORE prompt_attempted!
            live_pod_state['dropped'] = True
            sub_dropped = rs.submit_watch_restart(
                'issue-1091a', self.lead_run, binding, digest,
                sr_env=sr_prep, external_handoff_hops=other_repo_hops,
            )
            self.assertEqual(sub_dropped, {'ok': False, 'code': 'watch_restart_unconfirmed'})
            self.assertEqual(sent_prompts, [])
            self.assertFalse(json.loads((self.state_dir / 'restart-issue-1091a.json').read_text()).get('prompt_attempted'))
            live_pod_state['dropped'] = False

            # a2.3: Objective dropped DURING pod config read still fails at the final admission boundary!
            live_pod_state['drop_on_config'] = True
            sub_cfg_drop = rs.submit_watch_restart(
                'issue-1091a', self.lead_run, binding, digest,
                sr_env=sr_prep, external_handoff_hops=other_repo_hops,
            )
            self.assertEqual(sub_cfg_drop, {'ok': False, 'code': 'watch_restart_unconfirmed'})
            self.assertEqual(sent_prompts, [])
            self.assertFalse(json.loads((self.state_dir / 'restart-issue-1091a.json').read_text()).get('prompt_attempted'))
            live_pod_state['drop_on_config'] = False
            live_pod_state['dropped'] = False

            # a2.3: New owner wait on live Pod row blocks submission before prompt_attempted!
            live_pod_state['waits'] = [_make_wait('issue-1091a', 'owner', 'oq-1091')]
            sub_wait = rs.submit_watch_restart(
                'issue-1091a', self.lead_run, binding, digest,
                sr_env=sr_prep, external_handoff_hops=other_repo_hops,
            )
            self.assertEqual(sub_wait, {'ok': False, 'code': 'watch_restart_unconfirmed'})
            self.assertEqual(sent_prompts, [])
            self.assertFalse(json.loads((self.state_dir / 'restart-issue-1091a.json').read_text()).get('prompt_attempted'))
            live_pod_state['waits'] = []

            # a2.4: Once the unsubmitted prepared pane is gone and objective is dropped, working slot count is 0
            #       and prepare_watch_restart settles the obsolete diagnostic record to failed_no_effect!
            raw_before_settle = (self.state_dir / 'restart-issue-1091a.json').read_text(encoding='utf-8')
            saved_rec = json.loads(raw_before_settle)
            counts_gone = sr._watch_working_counts(sr_prep, [], [], {}, {}, [saved_rec])
            self.assertEqual(counts_gone.working, 0)
            env_gone, sr_gone = self._build_envs(objectives=[], seat_map={}, live_terminals=[], now=now_ts + 15)
            self.assertEqual(rs.prepare_watch_restart(self.lead_run, env=env_gone, sr_env=sr_gone), (0, {'ok': True, 'state': 'none'}))
            settled_rec = json.loads((self.state_dir / 'restart-issue-1091a.json').read_text(encoding='utf-8'))
            self.assertEqual(settled_rec['state'], 'failed_no_effect')
            self.assertEqual(settled_rec['settled_reason'], 'objective_closed_or_dropped')
            # Restore prepared record to continue verifying positive submission path below.
            (self.state_dir / 'restart-issue-1091a.json').write_text(raw_before_settle, encoding='utf-8')
            os.chmod(self.state_dir / 'restart-issue-1091a.json', 0o600)

            # a1.4: Run holder changed before submit_watch_restart -> fails closed BEFORE prompt_attempted / send!
            holder_mock.return_value = 'term_other-holder'
            sub_holder = rs.submit_watch_restart(
                'issue-1091a', self.lead_run, binding, digest,
                sr_env=sr_prep, external_handoff_hops=other_repo_hops,
            )
            self.assertEqual(sub_holder, {'ok': False, 'code': 'watch_restart_unconfirmed'})
            self.assertEqual(sent_prompts, [])
            self.assertFalse(json.loads((self.state_dir / 'restart-issue-1091a.json').read_text()).get('prompt_attempted'))
            holder_mock.return_value = 'term_sol-gone'

            # a7.1: Timed-out/ambiguous prompt send still durably records the Watch handoff hop before send,
            #       so shared 6h history counts 1 sweep hop + 1 ambiguous Watch hop = 2 (blocking a 3rd hop).
            one_ext_hop = {
                'j3w1/os::issue-1091a': [{'at': now_ts - 600, 'source': 'sweep', 'terminal': 'term_s1'}],
                **other_repo_hops,
            }
            raw_before_send = (self.state_dir / 'restart-issue-1091a.json').read_text(encoding='utf-8')
            seen_on_entry = {}

            def timeout_sender(*_args, **_kwargs):
                on_disk = json.loads((self.state_dir / 'restart-issue-1091a.json').read_text(encoding='utf-8'))
                seen_on_entry['prompt_attempted'] = on_disk.get('prompt_attempted')
                seen_on_entry['handoff_events'] = list(on_disk.get('handoff_events') or ())
                return False, 'timeout'

            with patch.object(launch, '_send_coordinator_prompt', side_effect=timeout_sender):
                sub_timeout = rs.submit_watch_restart(
                    'issue-1091a', self.lead_run, binding, digest,
                    sr_env=sr_prep, external_handoff_hops=one_ext_hop,
                )
            self.assertFalse(sub_timeout['ok'])
            self.assertTrue(seen_on_entry.get('prompt_attempted'))
            self.assertEqual(len(seen_on_entry.get('handoff_events') or ()), 1)
            self.assertEqual(seen_on_entry['handoff_events'][0]['terminal'], binding['handle'])
            timeout_rec = json.loads((self.state_dir / 'restart-issue-1091a.json').read_text(encoding='utf-8'))
            self.assertTrue(timeout_rec['prompt_attempted'])
            self.assertEqual(timeout_rec['state'], 'unknown')
            timeout_watch_hops = rs.read_watch_restart_handoffs_readonly(sr_prep, now=now_ts + 20)
            self.assertEqual(len(timeout_watch_hops['j3w1--os::issue-1091a']), 1)
            combined_after_timeout = rs.qh.prune_handoff_events(
                [
                    {'at': now_ts - 600, 'source': 'sweep', 'terminal': 'term_s1'},
                    *timeout_watch_hops['j3w1--os::issue-1091a'],
                ],
                now=now_ts + 20,
            )
            self.assertEqual(len(combined_after_timeout), 2)
            self.assertFalse(rs.qh.can_auto_handoff(len(combined_after_timeout)))
            self.assertEqual(
                rs._merged_handoff_count(
                    'issue-1091a', timeout_rec,
                    rs._validate_external_handoff_hops(one_ext_hop, now=now_ts + 20),
                    now=now_ts + 20, repo_slug='j3w1/os',
                ),
                2,
            )
            # Restore prepared record to verify positive submission path below (and no duplicate hop on confirm).
            (self.state_dir / 'restart-issue-1091a.json').write_text(raw_before_send, encoding='utf-8')
            os.chmod(self.state_dir / 'restart-issue-1091a.json', 0o600)

            # 3. With 1 external hop for this repo + 2 for another repo (a1.6), submit_watch_restart succeeds,
            #    sends content_refusal prompt, and persists handoff_events under repository-qualified key.
            sub_ok = rs.submit_watch_restart(
                'issue-1091a', self.lead_run, binding, digest,
                sr_env=sr_prep, external_handoff_hops=one_ext_hop,
            )
            self.assertEqual(sub_ok, {'ok': True, 'objective': 'issue-1091a', 'state': 'restarted'})
            self.assertIn('prior provider content refusal handoff', sent_prompts[-1])

        # Verify persisted Watch handoff_events are keyed by canonical repository-key objective identity (a1.6 / a2.5).
        watch_hops = rs.read_watch_restart_handoffs_readonly(sr_prep, now=now_ts + 20)
        self.assertEqual(len(watch_hops['j3w1--os::issue-1091a']), 1)
        self.assertEqual(watch_hops['j3w1--os::issue-1091a'][0]['source'], 'watch')
        self.assertEqual(watch_hops['j3w1--os::issue-1091a'][0]['terminal'], binding['handle'])

        # 4. a1.2: Absent content-refused seat with NO stored launch receipt (term_route is None) and no Pod agent
        #    skips cleanly without AttributeError and does not block an eligible dead seat behind it.
        no_receipt_seat = {
            'state': 'stopped_quota', 'seat_absent': True, 'refusal_kind': 'content_refusal',
            'refused_reason': 'content_refusal:codex:cyber_policy', 'refused_agent': None,
            'prior_terminal': 'term_sol-noreceipt',
        }
        dead_binding = {
            'handle': 'term_dead-new', 'incarnationId': 'inc_d1', 'worktreeId': 'wid_1091b',
            'worktreePath': str(wt_dead), 'tabId': 'tab_d1', 'leafId': 'leaf_d1', 'ptyId': 'pty_d1',
        }
        env_nr, sr_nr = self._build_envs(
            objectives=[row_ref, row_dead],
            seat_map={'issue-1091a': no_receipt_seat, 'issue-1091b': {'state': 'dead'}},
            prepare_pane=lambda wt, route, **kw: {'ok': True, 'terminal': dead_binding},
            now=now_ts + 300,
        )
        with patch.object(launch, '_stored_coordinator_receipt_route', return_value=None), \
                patch.object(launch, '_latest_stored_coordinator_receipt_route', return_value=None):
            with self.assertRaises(rs.ResumeStoppedRefused) as ctx_nr:
                rs._resolve_absent_refusal_route(
                    {'objective': 'issue-1091a', **no_receipt_seat}, wt_ref,
                    sr_env=sr_nr, now=now_ts + 300, pod_config_cache={}, raise_on_error=True,
                )
            self.assertEqual(ctx_nr.exception.code, 'coordinator_refused_provider_unknown')
            code_nr, res_nr = rs.prepare_watch_restart(self.lead_run, env=env_nr, sr_env=sr_nr)
        self.assertEqual(code_nr, 0, res_nr)
        self.assertEqual(res_nr['objective'], 'issue-1091b')
        (self.state_dir / 'restart-issue-1091b.json').unlink()

        # 5. Now 1 Watch hop + 1 external sweep hop = 2 (cap reached) after cooldown: issue-1091a is skipped and
        #    issue-1091b (dead) is picked instead (absent refused seat at cap never blocks other eligible dead seats!).
        env_next, sr_next = self._build_envs(
            objectives=[row_ref, row_dead],
            seat_map={'issue-1091a': absent_seat, 'issue-1091b': {'state': 'dead'}},
            prepare_pane=lambda wt, route, **kw: {'ok': True, 'terminal': dead_binding},
            now=now_ts + 300,
        )
        with patch.object(launch, '_stored_coordinator_receipt_route', return_value=complex_sol):
            code_next, res_next = rs.prepare_watch_restart(
                self.lead_run, env=env_next, sr_env=sr_next, external_handoff_hops=one_ext_hop,
            )
        self.assertEqual(code_next, 0, res_next)
        self.assertEqual(res_next['objective'], 'issue-1091b')

        # 5. Duplicate JSON keys / corrupt handoff_events fail closed as watch_restart_state_unreadable.
        (self.state_dir / 'restart-issue-1091a.json').write_text(
            '{"schema":1,"schema":1,"objective":"issue-1091a","state":"launched","worktree":"/tmp/x"}\n',
            encoding='utf-8',
        )
        with self.assertRaises(rs.ResumeStoppedRefused) as dup_exc:
            rs.read_watch_restart_handoffs_readonly(sr_next, now=now_ts + 300)
        self.assertEqual(dup_exc.exception.code, 'watch_restart_state_unreadable')

        # 6. Legacy 5.0.429 record without handoff_events/handoff_reason reads cleanly.
        (self.state_dir / 'restart-issue-1091a.json').write_text(
            json.dumps({
                'schema': 1, 'objective': 'issue-1091a', 'state': 'launched', 'worktree': str(wt_ref),
                'started_at': now_ts - 500, 'terminal_handle': 'term_old',
            }) + '\n',
            encoding='utf-8',
        )
        os.chmod(self.state_dir / 'restart-issue-1091a.json', 0o600)
        self.assertEqual(rs.read_watch_restart_handoffs_readonly(sr_next, now=now_ts + 300), {})

    def test_resume_enforces_calibrated_pressure_hold_and_admits_a_thirteenth_coordinator(self):
        gib = sr.admission.GIB
        policy = sr._POLICY
        wt = self._make_worktree('issue-1098')
        self._write_objective_log('issue-1098', 1098)
        row = _make_row('issue-1098', run='run_1098', worktree=str(wt))
        high_psi = {
            'host': {'memory': {'some': 0.0, 'full': 0.2}, 'io': {'some': 0.0, 'full': 0.0}},
            'workload': {'memory': {'some': 0.0, 'full': 0.0}, 'io': {'some': 0.0, 'full': 0.0}},
        }
        healthy_psi = {
            scope: {resource: {'some': 0.0, 'full': 0.0} for resource in ('memory', 'io')}
            for scope in ('host', 'workload')
        }
        mono = [200.0]
        psi_now = [high_psi]
        resumed_calls = []
        dead_binding = {
            'handle': 'term_1098_new', 'incarnationId': 'inc_1098', 'worktreeId': 'wid_1098',
            'worktreePath': str(wt), 'tabId': 'tab_1098', 'leafId': 'leaf_1098', 'ptyId': 'pty_1098',
        }
        env, sr_env = self._build_envs(
            objectives=[row],
            seat_map={'issue-1098': {'state': 'dead'}},
            prepare_pane=lambda w, r, **kw: {'ok': True, 'terminal': dead_binding},
        )
        env.verify_lead = lambda _proj: self.lead_run
        env.resume_coordinator = lambda w, **kw: (resumed_calls.append(w) or {'ok': True, 'objective': 'issue-1098', 'worktree': w})
        sr_env.pressure_reader = lambda: psi_now[0]
        sr_env.monotonic = lambda: mono[0]
        env.admission_env = sr_env

        # Seed first breach observation at t=185s so t=200s triggers sustained pressure hold.
        pfile = self.state_dir / sr.admission.PRESSURE_STATE
        pfile.write_text(json.dumps({
            'policy_version': policy['policy_version'], 'boot_id': sr_env.current_boot_id(), 'observed_at': 185.0,
            'pending': {'pressure_host_memory_full': 185.0}, 'healthy_since': None, 'blocked': None,
        }))
        pfile.chmod(0o600)

        code_m, res_m = rs.run_resume_objective('issue-1098', env=env)
        self.assertEqual((code_m, res_m['code']), (3, 'pressure_host_memory_full'))
        self.assertEqual(resumed_calls, [])

        with patch.object(launch, '_latest_stored_coordinator_receipt_route', return_value=sr._default_codex_route()):
            code_w, res_w = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
        self.assertEqual((code_w, res_w['code']), (3, 'pressure_host_memory_full'))

        # Recover after 60 healthy seconds with 16 GiB host / 10 GiB slice headroom.
        psi_now[0] = healthy_psi
        sr_env.memory_reader = lambda: (16 * gib, 10 * gib)
        mono[0] = 210.0
        self.assertEqual(rs.run_resume_objective('issue-1098', env=env)[1]['code'], 'pressure_host_memory_full')
        mono[0] = 270.0
        code_ok, res_ok = rs.run_resume_objective('issue-1098', env=env)
        self.assertEqual(code_ok, 0, res_ok)
        self.assertEqual(len(resumed_calls), 1)

        # #1350: 12 working coordinators do not hold a Watch restart.
        working_terms = []
        for idx in range(1, 13):
            w_path = self.worktrees_root / 'os' / f'issue-{idx}'
            rec_path = self.state_dir / f'issue-{idx}.json'
            rec_path.write_text(json.dumps({
                'schema': sr.RECORD_SCHEMA, 'project': 'os', 'repository': 'j3w1/os',
                'issue': idx, 'task_slug': f'issue-{idx}', 'worktree': str(w_path), 'state': 'launched',
                'confirmed': True, 'boot_id': sr_env.current_boot_id(), 'started_at': 1000.0,
                'route': sr._default_codex_route(), 'terminal_handle': f'term_w_{idx}',
                'incarnation_id': f'inc_w_{idx}', 'lead_run': self.lead_run,
            }))
            rec_path.chmod(0o600)
            working_terms.append({
                'handle': f'term_w_{idx}', 'incarnationId': f'inc_w_{idx}', 'executionHostId': 'local',
                'connected': True, 'orphaned': False, 'worktreePath': str(w_path), 'agentIdentity': 'codex',
            })
        env_full, sr_full = self._build_envs(
            objectives=[row],
            seat_map={'issue-1098': {'state': 'dead'}},
            live_terminals=working_terms,
            prepare_pane=lambda w, r, **kw: {'ok': True, 'terminal': dead_binding},
        )
        sr_full.pressure_reader = lambda: healthy_psi
        sr_full.monotonic = lambda: 300.0
        with patch.object(launch, '_latest_stored_coordinator_receipt_route', return_value=sr._default_codex_route()):
            code_p, res_p = rs.prepare_watch_restart(self.lead_run, env=env_full, sr_env=sr_full)
        self.assertEqual((code_p, res_p.get('state')), (0, 'prepared'))

    def test_a7_4_watch_absent_refusal_and_kept_cross_tier_restart_preserve_reserved_tier(self):
        import om_core as c
        import om_roles_thin as roles_thin

        now_ts = 1_797_300_000.0
        sol_med = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}
        opus_high = {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'high'}
        wt = self._make_worktree('issue-1104')
        self._write_objective_log('issue-1104', 1104)
        row = _make_row('issue-1104', run='run_1104', worktree=str(wt))
        status_root = self.root / 'status-root'
        status_root.mkdir(parents=True, exist_ok=True)
        bin_dir = self.root / 'bin'
        bin_dir.mkdir(exist_ok=True)
        codex_bin = bin_dir / 'codex'
        codex_bin.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        codex_bin.chmod(0o755)

        prior_binding = {
            'handle': 'term_sol-complex', 'incarnationId': 'inc-sc', 'ptyId': 'pty-sc',
            'worktreeId': 'wid-1104', 'worktreePath': str(wt), 'tabId': 'tab-sc', 'leafId': 'leaf-sc',
        }
        route_switch = {
            'reason': 'lead_route_switch',
            'in_chain': False,
            'reserved_tier': 'complex',
            'lead_run': self.lead_run,
            'owner_words': 'j3w1 approved sol medium on complex #1104',
        }
        with patch.object(c, 'HOME', self.root), \
                patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                patch.object(roles_thin, 'CLAUDE_STATUS_DIR', status_root), \
                patch.object(launch, 'boot_id', return_value='boot-1104'):
            pub = launch.write_coordinator_launch(
                launch.coordinator_status_path(wt, prior_binding['handle']),
                prior_binding, {'pid': 20, 'start_ticks': '2'}, {'pid': 10, 'start_ticks': '1'},
                sol_med, ['inst-1104', None, None],
                {'tty': 1, 'dev': 1, 'ino': 1, 'session': {'pid': 20, 'start_ticks': '2'}},
                str(codex_bin), exception_card=None, route_switch=route_switch,
            )
            self.assertIsNotNone(pub)

        absent_seat = {
            'state': 'stopped_quota', 'seat_absent': True, 'refusal_kind': 'content_refusal',
            'refused_reason': 'content_refusal:codex:cyber_policy', 'refused_agent': 'codex',
            'prior_terminal': prior_binding['handle'],
        }
        new_binding = {
            'handle': 'term_opus-new', 'incarnationId': 'inc-on', 'ptyId': 'pty-on',
            'worktreeId': 'wid-1104', 'worktreePath': str(wt), 'tabId': 'tab-on', 'leafId': 'leaf-on',
        }
        env, sr_env = self._build_envs(
            objectives=[row],
            seat_map={'issue-1104': absent_seat},
            prepare_pane=lambda w, r, **kw: {'ok': True, 'terminal': new_binding},
            now=now_ts,
        )
        with patch.object(c, 'HOME', self.root), \
                patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                patch.object(roles_thin, 'CLAUDE_STATUS_DIR', status_root), \
                patch.object(launch, 'boot_id', return_value='boot-1104'):
            # 1. Direct _resolve_absent_refusal_route MUST carry reserved_tier='complex' and select Opus high!
            resolved = rs._resolve_absent_refusal_route(
                {'objective': 'issue-1104', **absent_seat}, wt,
                sr_env=sr_env, now=now_ts, pod_config_cache={}, raise_on_error=True,
            )
            self.assertEqual(resolved['selection']['selected'], opus_high)
            # 2. End-to-end Watch prepare_watch_restart selects Opus high (Complex step 3)!
            code_w, res_w = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
            self.assertEqual(code_w, 0, res_w)
            self.assertEqual(res_w['state'], 'prepared')
            self.assertEqual(res_w['route'], opus_high)
            (self.state_dir / 'restart-issue-1104.json').unlink()

            # 3. Dead-pane Watch restart keeping cross-tier Sol medium passes reserved_tier='complex'
            #    into prepare_watch_restart_pane and the restart record!
            seen_kwargs = {}

            def capture_preparer(w, r, **kw):
                seen_kwargs['route'] = dict(r)
                seen_kwargs['kwargs'] = dict(kw)
                return {'ok': True, 'terminal': new_binding}

            pod_cfg_with_routes = {
                'path': '/home/j3w1/.config/pod/config.yaml',
                'status': 'ok',
                'enabled': [
                    'codex/gpt-6.2-sol/medium',
                    'codex/gpt-6.2-sol/high',
                    'antigravity/gemini-4-neon/medium',
                    'antigravity/gemini-4-neon/high',
                    'claude/claude-opus-5-6/medium',
                    'claude/claude-opus-5-6/high',
                ],
                'preferred': None,
                'pinned': None,
                'paused_agents': [],
                'paused_meta': {},
                'soft_drained_agents': [],
                'role_holds': [],
                'max_active_workers': 24,
                'max_active_workers_by_role': {'implement': 16, 'review': 8},
            }
            env_dead, sr_dead = self._build_envs(
                objectives=[row],
                seat_map={'issue-1104': {'state': 'dead'}},
                pod_config=pod_cfg_with_routes,
                prepare_pane=capture_preparer,
                now=now_ts + 60,
            )
            code_d, res_d = rs.prepare_watch_restart(self.lead_run, env=env_dead, sr_env=sr_dead)
            self.assertEqual(code_d, 0, res_d)
            self.assertEqual(res_d['route'], sol_med)
            self.assertEqual(seen_kwargs['kwargs'].get('reserved_tier'), 'complex')
            saved_rec = json.loads((self.state_dir / 'restart-issue-1104.json').read_text(encoding='utf-8'))
            self.assertEqual(saved_rec.get('reserved_tier'), 'complex')

    def test_1287_watch_restarts_a_recorded_opus_5_5_coordinator_on_opus_5_6(self):
        import om_core as c
        import om_roles_thin as roles_thin

        now_ts = 1_797_300_000.0
        status_root = self.root / 'status-root'
        status_root.mkdir(parents=True, exist_ok=True)
        claude_bin = self.root / 'claude'
        claude_bin.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        claude_bin.chmod(0o755)
        wt = self._make_worktree('issue-1287')
        self._write_objective_log('issue-1287', 1287)
        binding = {
            'handle': 'term_opus-old', 'incarnationId': 'inc-oo', 'ptyId': 'pty-oo',
            'worktreeId': 'wid-1287', 'worktreePath': str(wt), 'tabId': 'tab-oo', 'leafId': 'leaf-oo',
        }
        new_binding = dict(binding, handle='term_opus-new', incarnationId='inc-on', ptyId='pty-on',
                           tabId='tab-on', leafId='leaf-on')
        pod_config = {
            'path': '/home/j3w1/.config/pod/config.yaml', 'status': 'ok',
            'enabled': ['codex/gpt-6.2-sol/medium', 'antigravity/gemini-4-neon/medium',
                        'claude/claude-opus-5-6/medium'],
            'preferred': None, 'pinned': None, 'paused_agents': ['codex', 'agy-gemini'], 'paused_meta': {},
            'soft_drained_agents': [], 'role_holds': [], 'max_active_workers': 24,
            'max_active_workers_by_role': {'implement': 16, 'review': 8},
        }
        with patch.object(c, 'HOME', self.root), \
                patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                patch.object(roles_thin, 'CLAUDE_STATUS_DIR', status_root), \
                patch.object(launch, 'boot_id', return_value='boot-1287'):
            # The release that wrote this receipt still had Opus 5.5 as a current step.
            with patch.object(roles_thin, 'coordinator_route_tier', return_value='standard'):
                self.assertIsNotNone(launch.write_coordinator_launch(
                    launch.coordinator_status_path(wt, binding['handle']),
                    binding, {'pid': 20, 'start_ticks': '2'}, {'pid': 10, 'start_ticks': '1'},
                    {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'}, ['inst-1287', None, None],
                    {'tty': 1, 'dev': 1, 'ino': 1, 'session': {'pid': 20, 'start_ticks': '2'}},
                    str(claude_bin), exception_card=None,
                ))
            env, sr_env = self._build_envs(
                objectives=[_make_row('issue-1287', run='run_1287', worktree=str(wt))],
                seat_map={'issue-1287': {'state': 'dead'}}, pod_config=pod_config,
                prepare_pane=lambda w, r, **kw: {'ok': True, 'terminal': new_binding}, now=now_ts,
            )
            code, result = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
        self.assertEqual(code, 0, result)
        self.assertEqual(result['route'], {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'medium'})

    def test_a9_3_kept_out_of_chain_watch_restart_prompt_records_reserved_tier_and_identifies_kept_route(self):
        import om_core as c
        import om_roles_thin as roles_thin

        now_ts = 1_797_300_000.0
        sol_med = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}
        wt = self._make_worktree('issue-1104')
        self._write_objective_log('issue-1104', 1104)
        row = _make_row('issue-1104', run='run_coord1104', worktree=str(wt))

        status_root = self.root / 'status-root'
        status_root.mkdir(parents=True, exist_ok=True)
        bin_dir = self.root / 'bin'
        bin_dir.mkdir(exist_ok=True)
        codex_bin = bin_dir / 'codex'
        codex_bin.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        codex_bin.chmod(0o755)

        prior_binding = {
            'handle': 'term_sol-complex', 'incarnationId': 'inc-sc', 'ptyId': 'pty-sc',
            'worktreeId': 'wid-1104', 'worktreePath': str(wt), 'tabId': 'tab-sc', 'leafId': 'leaf-sc',
        }
        route_switch = {
            'reason': 'lead_route_switch', 'in_chain': False, 'reserved_tier': 'complex',
            'lead_run': self.lead_run, 'owner_words': 'j3w1 approved switching coordinator to sol medium on complex #1104',
        }
        new_binding = {
            'handle': 'term_sol-relaunch', 'incarnationId': 'inc-sr', 'ptyId': 'pty-sr',
            'worktreeId': 'wid-1104', 'worktreePath': str(wt), 'tabId': 'tab-sr', 'leafId': 'leaf-sr',
        }
        with patch.object(c, 'HOME', self.root), \
                patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                patch.object(roles_thin, 'CLAUDE_STATUS_DIR', status_root), \
                patch.object(launch, 'boot_id', return_value='boot-1104'):
            launch.write_coordinator_launch(
                launch.coordinator_status_path(wt, prior_binding['handle']),
                prior_binding, {'pid': 20, 'start_ticks': '2'}, {'pid': 10, 'start_ticks': '1'},
                sol_med, ['inst-1104', None, None],
                {'tty': 1, 'dev': 1, 'ino': 1, 'session': {'pid': 20, 'start_ticks': '2'}},
                str(codex_bin), exception_card=None, route_switch=route_switch,
            )
            pod_cfg_with_routes = {
                'path': '/home/j3w1/.config/pod/config.yaml',
                'status': 'ok',
                'enabled': [
                    'codex/gpt-6.2-sol/medium',
                    'codex/gpt-6.2-sol/high',
                    'antigravity/gemini-4-neon/medium',
                    'antigravity/gemini-4-neon/high',
                    'claude/claude-opus-5-6/medium',
                    'claude/claude-opus-5-6/high',
                ],
                'preferred': None,
                'pinned': None,
                'paused_agents': [],
                'paused_meta': {},
                'soft_drained_agents': [],
                'role_holds': [],
                'max_active_workers': 24,
                'max_active_workers_by_role': {'implement': 16, 'review': 8},
            }
            env_dead, sr_dead = self._build_envs(
                objectives=[row],
                seat_map={'issue-1104': {'state': 'dead'}},
                pod_config=pod_cfg_with_routes,
                prepare_pane=lambda w, r, **kw: {'ok': True, 'terminal': new_binding},
                now=now_ts,
            )
            code_d, res_d = rs.prepare_watch_restart(self.lead_run, env=env_dead, sr_env=sr_dead)
            self.assertEqual(code_d, 0, res_d)
            self.assertEqual(res_d['route'], sol_med)
            self.assertEqual(res_d.get('reserved_tier'), 'complex')

            # Publish real replacement receipt with reserved_tier='complex' matching prepare_watch_restart.
            placement = ['inst-1104', None, None]
            pub = launch.write_coordinator_launch(
                launch.coordinator_status_path(wt, new_binding['handle']),
                new_binding, {'pid': 21, 'start_ticks': '3'}, {'pid': 10, 'start_ticks': '1'},
                sol_med, placement,
                {'tty': 2, 'dev': 1, 'ino': 2, 'session': {'pid': 21, 'start_ticks': '3'}},
                str(codex_bin), exception_card=None, reserved_tier='complex',
            )
            self.assertIsNotNone(pub)
            receipt = json.loads(pub[1])
            digest = sr.watch_receipt_digest(receipt)

            sent_prompts = []

            def fake_native(*argv, timeout=None):
                if argv[:2] == ('terminal', 'show'):
                    return {'terminal': {**new_binding, 'executionHostId': 'local', 'connected': True,
                                         'orphaned': False, 'agentIdentity': 'codex'}}
                if argv[:2] == ('worktree', 'ps'):
                    return {'truncated': False, 'totalCount': 1,
                            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                            'worktrees': [{'worktreeId': 'wid-1104', 'worktreeInstanceId': 'inst-1104',
                                           'path': str(wt), 'hostId': 'local', 'isMainWorktree': False,
                                           'parentWorktreeId': None, 'parentWorktreeInstanceId': None,
                                           'unverifiableTerminalCount': 0}]}
                if argv[:2] == ('orchestration', 'run-show'):
                    return {'run': {'id': 'run_coord1104', 'coordinator_handle': prior_binding['handle']}}
                if argv[:2] == ('terminal', 'send'):
                    sent_prompts.append(argv[argv.index('--text') + 1])
                    return {'send': {'handle': new_binding['handle'], 'accepted': True,
                                     'prompt': {'stages': ['input_accepted', 'turn_started'], 'observation': 'turn_started'}}}
                raise AssertionError(argv)

            with patch.object(launch, 'coordinator_workspace', return_value=({'unverifiableTerminalCount': 0}, placement)):
                sub = rs.submit_watch_restart(
                    'issue-1104', self.lead_run, new_binding, digest, sr_env=sr_dead, native=fake_native,
                )
            self.assertTrue(sub['ok'], sub)
            self.assertEqual(len(sent_prompts), 1)
            prompt = sent_prompts[0]
            self.assertIn('Coordinator resume tier: complex', prompt)
            self.assertNotIn('Coordinator resume tier: standard', prompt)
            self.assertIn('kept out-of-chain route', prompt)
            self.assertIn('Neon high -> Astra high -> Opus high', prompt)
            self.assertNotIn('step 1 of permanent coordinator fallback chain', prompt)

    def test_legacy_complex_restart_reaches_pane_receipt_verification(self):
        import om_core as c
        import om_roles_thin as roles
        from test_start_ready import _healthy_quota_snap, _pod_config

        objective = 'issue-1105'
        worktree = self.worktrees_root / 'os' / objective
        worktree.mkdir(parents=True)
        self._write_objective_log(objective, 1105)
        binding = {
            'handle': 'term_legacy-restart', 'incarnationId': 'inc-legacy', 'ptyId': 'pty-legacy',
            'worktreeId': 'wid-legacy', 'worktreePath': str(worktree), 'tabId': 'tab-1', 'leafId': 'leaf-1',
        }
        row = _make_row(objective, worktree=str(worktree))
        terminal = dict(binding, executionHostId='local', connected=True, orphaned=False, agentIdentity='codex')
        env, sr_env = self._build_envs(
            objectives=[row], live_terminals=[terminal],
            seat_map={objective: {'state': 'live_idle', 'handle': binding['handle'], 'run_holder': 'term_previous'}},
            pod_config=dict(_pod_config(), enabled=['codex/gpt-6.2-sol/high'], preferred=None, pinned=None),
        )
        self.state_dir.mkdir(mode=0o700, exist_ok=True)
        record = {
            'schema': rs.WATCH_RESTART_RECORD_SCHEMA, 'objective': objective, 'source': 'watch',
            'state': 'unknown', 'prepared': True, 'worktree': str(worktree), 'boot_id': sr_env.current_boot_id(),
            'run': row['run'],
            'lead_run': self.lead_run, 'terminal': binding, 'tier': 'complex',
            'route': {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'},
            'selection': {'reserved_tier': 'complex', 'step_index': 2},
        }
        fd = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            rs._write_watch_restart_record(fd, objective, record)
        finally:
            os.close(fd)
        with patch.object(launch, '_is_coordinator_adopted', return_value=False):
            code, prepared = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
        self.assertEqual(code, 0, prepared)
        self.assertEqual((code, prepared['state'], prepared['recorded_tier']), (0, 'prepared', 'complex'))
        with patch.object(launch, '_local_call', side_effect=launch.Refused('terminal_unproved')) as native:
            rs.submit_watch_restart(objective, self.lead_run, binding, '0' * 64, sr_env=sr_env)
        native.assert_called_once_with(None, 'terminal', 'show', '--terminal', binding['handle'], timeout=5)
        placement = ['legacy-worktree', None, None]
        with patch.object(c, 'HOME', self.root), \
                patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                patch.object(roles, 'CLAUDE_STATUS_DIR', self.root / 'legacy-restart-cache'), \
                patch.object(launch, 'coordinator_workspace', return_value=({}, placement)), \
                patch.object(launch, '_is_coordinator_adopted', return_value=False), \
                patch.object(launch, '_run_coordinator_holder', return_value='term_previous'), \
                patch.object(launch, '_send_coordinator_prompt', return_value=(True, None)) as send:
            with patch.object(roles, 'coordinator_route_tier', return_value='complex'):
                receipt_path = launch.coordinator_status_path(worktree, binding['handle'])
                stored = launch.write_coordinator_launch(
                    receipt_path, binding, {'pid': 21, 'start_ticks': '3'}, {'pid': 10, 'start_ticks': '1'},
                    record['route'], placement,
                    {'tty': 2, 'dev': 1, 'ino': 2, 'session': {'pid': 21, 'start_ticks': '3'}}, '/usr/bin/codex',
                )
            digest = sr.watch_receipt_digest(json.loads(stored[1]))
            exhausted = _healthy_quota_snap(now=sr_env.current_time(), codex_used=100, codex_extra={'enabled': False})
            rate_limited = _healthy_quota_snap(now=sr_env.current_time(), codex_status='rate_limited')
            unreadable = _healthy_quota_snap(now=sr_env.current_time(), codex_status='unavailable')
            for quota in (exhausted, rate_limited, unreadable):
                with patch.object(sr_env, 'quota_reader', return_value=quota):
                    _, held = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
                    self.assertNotEqual(held.get('state'), 'prepared', held)
                    native = Mock(side_effect=[{'terminal': terminal}, {'worktrees': []}])
                    stopped = rs.submit_watch_restart(objective, self.lead_run, binding, digest, sr_env=sr_env, native=native)
                    self.assertEqual(stopped['code'], 'prepared_route_held', stopped)
                    send.assert_not_called()
            native = Mock(side_effect=[{'terminal': terminal}, {'worktrees': []}])
            restarted = rs.submit_watch_restart(objective, self.lead_run, binding, digest, sr_env=sr_env, native=native)
        self.assertEqual(restarted, {'ok': True, 'objective': objective, 'state': 'restarted'})
        self.assertIn('Coordinator resume tier: complex', send.call_args.args[1])
        saved = json.loads((self.state_dir / f'restart-{objective}.json').read_text())
        self.assertEqual(saved['route'], record['route'])

    def test_a2_3_reoffers_receipt_verified_approved_astra_low_restart_after_missed_host_confirmation(self):
        import om_core as c
        import om_coordinator_launch as launch
        import om_roles_thin as roles_thin

        now = 1_797_400_000.0
        astra_low = {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'low'}
        wt = self.worktrees_root / 'os' / 'issue-1105'
        wt.mkdir(parents=True)
        status_root = self.root / 'status-a23'
        codex_bin = self.root / 'bin-a23' / 'codex'
        codex_bin.parent.mkdir(parents=True)
        codex_bin.write_bytes(b'\x7fELF' + b'\x00' * 32)
        codex_bin.chmod(0o755)
        prior_binding = {
            'handle': 'term_old1105', 'incarnationId': 'inc-old1105', 'ptyId': 'pty-old1105',
            'worktreeId': 'wid-1105', 'worktreePath': str(wt), 'tabId': 'tab-1', 'leafId': 'leaf-1',
        }
        new_binding = {
            'handle': 'term_new1105', 'incarnationId': 'inc-new1105', 'ptyId': 'pty-new1105',
            'worktreeId': 'wid-1105', 'worktreePath': str(wt), 'tabId': 'tab-2', 'leafId': 'leaf-2',
        }
        shown_new = {**new_binding, 'executionHostId': 'local', 'connected': True,
                     'orphaned': False, 'agentIdentity': 'codex'}
        placement = ['inst-1105', None, None]
        self._write_objective_log('issue-1105', 1105)

        pod_cfg_enabled = {
            'path': '/home/j3w1/.config/pod/config.yaml',
            'status': 'ok',
            'enabled': [
                'codex/gpt-6.2-sol/medium',
                'codex/gpt-6.2-sol/high',
                'codex/gpt-6.3-astra/low',
                'antigravity/gemini-4-neon/medium',
                'antigravity/gemini-4-neon/high',
            ],
            'preferred': None,
            'pinned': None,
            'paused_agents': [],
            'paused_meta': {},
            'soft_drained_agents': [],
            'role_holds': [],
            'max_active_workers': 24,
            'max_active_workers_by_role': {'implement': 16, 'review': 8},
        }
        pod_cfg_disabled = dict(
            pod_cfg_enabled,
            enabled=[r for r in pod_cfg_enabled['enabled'] if r != 'codex/gpt-6.3-astra/low'],
        )

        with patch.object(c, 'HOME', self.root), \
                patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                patch.object(roles_thin, 'CLAUDE_STATUS_DIR', status_root), \
                patch.object(launch, 'boot_id', return_value='boot-test-883'):
            # 1. Seed approved out-of-chain Astra low receipt (reserved_tier='standard').
            launch.write_coordinator_launch(
                launch.coordinator_status_path(wt, prior_binding['handle']),
                prior_binding, {'pid': 20, 'start_ticks': '2'}, {'pid': 10, 'start_ticks': '1'},
                astra_low, placement,
                {'tty': 1, 'dev': 1, 'ino': 1, 'session': {'pid': 20, 'start_ticks': '2'}},
                str(codex_bin), exception_card=None,
                route_switch={
                    'reason': 'lead_route_switch', 'in_chain': False, 'reserved_tier': 'standard',
                    'lead_run': self.lead_run, 'owner_words': 'Switch #1105 coordinator to Astra low.',
                },
                reserved_tier='standard',
            )

            env_dead, sr_dead = self._build_envs(
                objectives=[_make_row('issue-1105', run='run_coord1105', worktree=str(wt))],
                seat_map={'issue-1105': {'state': 'dead', 'handle': None, 'run_holder': prior_binding['handle']}},
                pod_config=pod_cfg_enabled,
                now=now,
            )
            env_dead.prepare_restart_pane = lambda *_a, **_kw: {'ok': True, 'terminal': new_binding, 'route': astra_low}

            # 2. First prepare_watch_restart writes the approved Astra low restart record.
            code1, prep1 = rs.prepare_watch_restart(self.lead_run, env=env_dead, sr_env=sr_dead)
            self.assertEqual((code1, prep1['state']), (0, 'prepared'), prep1)
            self.assertEqual(prep1['route'], astra_low)
            self.assertEqual(prep1['reserved_tier'], 'standard')

            # Simulate the launched replacement pane writing its matching receipt before host confirmation timed out.
            launch.write_coordinator_launch(
                launch.coordinator_status_path(wt, new_binding['handle']),
                new_binding, {'pid': 21, 'start_ticks': '3'}, {'pid': 10, 'start_ticks': '1'},
                astra_low, placement,
                {'tty': 2, 'dev': 1, 'ino': 2, 'session': {'pid': 21, 'start_ticks': '3'}},
                str(codex_bin), exception_card=None, reserved_tier='standard',
            )

            # 3. Next prepare_watch_restart with the same live idle pane MUST reoffer the approved Astra low pane!
            env_reoffer, sr_reoffer = self._build_envs(
                objectives=[_make_row('issue-1105', run='run_coord1105', worktree=str(wt))],
                seat_map={'issue-1105': {'state': 'live_idle', 'handle': new_binding['handle'], 'run_holder': prior_binding['handle']}},
                live_terminals=[shown_new],
                pod_config=pod_cfg_enabled,
                now=now + 60,
            )
            code2, prep2 = rs.prepare_watch_restart(self.lead_run, env=env_reoffer, sr_env=sr_reoffer)
            self.assertEqual((code2, prep2['state']), (0, 'prepared'), prep2)
            self.assertEqual(prep2['route'], astra_low)
            self.assertEqual(prep2['reserved_tier'], 'standard')
            self.assertEqual(prep2['terminal'], new_binding)

            # 4. Fresh-start restriction preserved: _prepared_watch_pane without allow_approved_restart rejects Astra low!
            saved_rec = json.loads((self.state_dir / 'restart-issue-1105.json').read_text())
            self.assertFalse(sr._prepared_watch_pane(saved_rec, sr_reoffer, self.lead_run))
            self.assertTrue(sr._prepared_watch_pane(saved_rec, sr_reoffer, self.lead_run, allow_approved_restart=True))

            # 5. If Astra low is disabled in Pod config, reoffer does NOT reuse the disabled route!
            env_dis, sr_dis = self._build_envs(
                objectives=[_make_row('issue-1105', run='run_coord1105', worktree=str(wt))],
                seat_map={'issue-1105': {'state': 'live_idle', 'handle': new_binding['handle'], 'run_holder': prior_binding['handle']}},
                live_terminals=[shown_new],
                pod_config=pod_cfg_disabled,
                now=now + 120,
            )
            code3, prep3 = rs.prepare_watch_restart(self.lead_run, env=env_dis, sr_env=sr_dis)
            self.assertEqual((code3, prep3['state']), (0, 'none'))

            # 6. a3.2: watch_restart_candidate propagates `prepared_route_held` into held_out
            #    when the approved restart's route is disabled (so callers never drop the hold).
            held_reasons: list[str] = []
            with sr._admission_attempt(sr_dis, 'watch_restart') as (state_fd, _attempt):
                cand_dis, cand_wt = rs.watch_restart_candidate(
                    env_dis, sr_dis, state_fd, {shown_new['handle']: shown_new},
                    lead_run=self.lead_run, held_out=held_reasons,
                )
            self.assertEqual((cand_dis, cand_wt), (None, None))
            self.assertEqual(held_reasons, ['prepared_route_held'])


            # 7. Start preparation must respect the same restart hold.
            base_cmd = sr_dis.run_cmd

            def full_dis_cmd(args, *, timeout=30):
                if args[:3] == ['gh', 'issue', 'view']:
                    return 0, json.dumps({
                        'number': 1105, 'title': 'Issue 1105', 'state': 'OPEN', 'labels': [],
                        'createdAt': '2026-12-01T00:00:00Z', 'blockedBy': {'nodes': [], 'totalCount': 0},
                        'url': 'https://github.com/j3w1/os/issues/1105', 'body': '',
                    }), ''
                if args[:3] == ['orca', 'orchestration', 'run-show']:
                    return _orca_ok({'run': {'id': 'run_coord1105', 'coordinator_handle': prior_binding['handle']}})
                if args[:3] == ['orca', 'terminal', 'show']:
                    return _orca_ok({'terminal': shown_new})
                if args[:3] == ['orca', 'terminal', 'wait']:
                    return _orca_ok({'wait': {'satisfied': True, 'blockedReason': None}})
                return base_cmd(args, timeout=timeout)

            sr_dis.run_cmd = full_dis_cmd
            _, q_dis = sr.prepare_watch_start(self.lead_run, env=sr_dis, include_queue_state=True)
            self.assertEqual(q_dis['queue_state'], 'held', q_dis)
            self.assertEqual(q_dis['reason'], 'prepared_route_held', q_dis)

    def test_1288_watch_restarts_an_approved_astra_route_outside_the_chain_and_keeps_the_approval(self):
        import om_core as c
        import om_coordinator_launch as launch
        import om_roles_thin as roles_thin

        now = 1_797_400_000.0
        codex_bin = self.root / 'bin-1288' / 'codex'
        codex_bin.parent.mkdir(parents=True)
        codex_bin.write_bytes(b'\x7fELF' + b'\x00' * 32)
        codex_bin.chmod(0o755)
        # Astra high is a Complex step today, Astra medium is now Standard (and retired Complex), and Astra low never was.
        cases = (('low', 'standard'), ('high', 'standard'), ('low', 'complex'), ('medium', 'complex'))
        for number, (effort, reserved) in enumerate(cases, 1130):
            route = {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': effort}
            objective, run = f'issue-{number}', f'run_coord{number}'
            wt = self._make_worktree(objective)
            self._write_objective_log(objective, number)
            row = _make_row(objective, run=run, worktree=str(wt))
            placement = [f'inst-{number}', None, None]

            def bind(name):
                return {'handle': f'term_{name}{number}', 'incarnationId': f'inc-{name}', 'ptyId': f'pty-{name}',
                        'worktreeId': f'wid-{number}', 'worktreePath': str(wt), 'tabId': f'tab-{name}', 'leafId': f'leaf-{name}'}

            def receipt(binding, pid, **extra):
                published = launch.write_coordinator_launch(
                    launch.coordinator_status_path(wt, binding['handle']), binding,
                    {'pid': pid, 'start_ticks': '2'}, {'pid': 10, 'start_ticks': '1'}, route, placement,
                    {'tty': 1, 'dev': 1, 'ino': pid, 'session': {'pid': pid, 'start_ticks': '2'}}, str(codex_bin), **extra)
                return json.loads(published[1])

            prior, new = bind('old'), bind('new')
            shown = {**new, 'executionHostId': 'local', 'connected': True, 'orphaned': False, 'agentIdentity': 'codex'}
            pod_config = {
                'path': '/home/j3w1/.config/pod/config.yaml', 'status': 'ok',
                'enabled': [f'codex/gpt-6.3-astra/{effort}', 'codex/gpt-6.2-sol/medium', 'antigravity/gemini-4-neon/medium',
                            'antigravity/gemini-4-neon/high', 'claude/claude-opus-5-6/medium', 'claude/claude-opus-5-6/high'],
                'preferred': None, 'pinned': None, 'paused_agents': [], 'paused_meta': {}, 'soft_drained_agents': [],
                'role_holds': [], 'max_active_workers': 24, 'max_active_workers_by_role': {'implement': 16, 'review': 8},
            }
            launched, prompts = {}, []

            def prepare_pane(_worktree, _route, **kwargs):
                launched.update(kwargs)
                return {'ok': True, 'terminal': new}

            def native(*args, timeout=None):
                replies = {
                    ('terminal', 'show'): {'terminal': shown}, ('worktree', 'ps'): {'worktrees': []},
                    ('orchestration', 'run-show'): {'run': {'id': run, 'coordinator_handle': prior['handle']}},
                    ('terminal', 'send'): {'send': {'handle': new['handle'], 'accepted': True, 'prompt': {
                        'stages': ['input_accepted', 'turn_started'], 'observation': 'turn_started'}}},
                }
                if args[:2] == ('terminal', 'send'):
                    prompts.append(args)
                return replies[args[:2]]

            with self.subTest(effort=effort, reserved=reserved), patch.object(c, 'HOME', self.root), \
                    patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch.object(roles_thin, 'CLAUDE_STATUS_DIR', self.root / 'status-1288'), \
                    patch.object(launch, 'boot_id', return_value='boot-1104'):
                receipt(prior, 20, route_switch={
                    'reason': 'lead_route_switch', 'in_chain': False, 'reserved_tier': reserved,
                    'lead_run': self.lead_run, 'owner_words': f'Switch #{number} to Astra {effort}.'})
                env, sr_env = self._build_envs(
                    objectives=[row], seat_map={objective: {'state': 'dead'}}, pod_config=pod_config,
                    prepare_pane=prepare_pane, now=now)
                code, prepared = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
                self.assertEqual((code, prepared.get('state')), (0, 'prepared'), prepared)
                self.assertEqual((prepared['route'], prepared['reserved_tier']), (route, reserved))
                started = receipt(new, 21, reserved_tier=launched['reserved_tier'], objective=objective, run=run)

                # The monitor accepts the new pane only on this proof, and the next restart starts from it.
                stored = launch._latest_stored_coordinator_receipt_route(wt, objective=objective, run=run)
                self.assertEqual(dict(stored), route)
                self.assertTrue(launch._route_approved_out_of_chain(stored))
                self.assertEqual(launch._route_reserved_tier(stored), reserved)
                again = launch.select_coordinator_recovery_route(
                    stored, pod_config_reader=lambda: pod_config, quota_reader=sr_env.quota_reader,
                    claude_reader=sr_env.claude_reader, now=now)
                self.assertEqual((again['selected'], again['reserved_tier']), (route, reserved))

                digest = sr.watch_receipt_digest(started)
                record_path = self.state_dir / f'restart-{objective}.json'
                record = json.loads(record_path.read_text())
                with patch.object(launch, 'coordinator_workspace',
                                  return_value=({'unverifiableTerminalCount': 0}, placement)):
                    # A record that names the wrong tier is still refused, without a prompt.
                    wrong = 'standard' if record['tier'] != 'standard' else 'complex'
                    record_path.write_text(json.dumps(dict(record, tier=wrong)))
                    refused = rs.submit_watch_restart(objective, self.lead_run, new, digest, sr_env=sr_env, native=native)
                    self.assertEqual((refused, prompts), ({'ok': False, 'code': 'watch_restart_unconfirmed'}, []))
                    record_path.write_text(json.dumps(record))
                    restarted = rs.submit_watch_restart(objective, self.lead_run, new, digest, sr_env=sr_env, native=native)
                self.assertEqual(restarted, {'ok': True, 'objective': objective, 'state': 'restarted'})
                self.assertEqual(len(prompts), 1)
            record_path.unlink(missing_ok=True)

    def test_393_watch_restarts_resting_standard_sol_medium_through_submit(self):
        """Regression for a1.1: resting Standard Sol Medium carries tier='standard' and recorded_tier='standard' through submit."""
        import om_core as c
        import om_coordinator_launch as launch
        import om_roles_thin as roles_thin

        now = 1_797_400_000.0
        codex_bin = self.root / 'bin-393-sol' / 'codex'
        codex_bin.parent.mkdir(parents=True)
        codex_bin.write_bytes(b'\x7fELF' + b'\x00' * 32)
        codex_bin.chmod(0o755)
        sol = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}
        objective, run = 'issue-1393', 'run_coord1393'
        wt = self._make_worktree(objective)
        self._write_objective_log(objective, 1393)
        row = _make_row(objective, run=run, worktree=str(wt))
        placement = ['inst-1393', None, None]

        def bind(name):
            return {'handle': f'term_{name}1393', 'incarnationId': f'inc-{name}', 'ptyId': f'pty-{name}',
                    'worktreeId': 'wid-1393', 'worktreePath': str(wt), 'tabId': f'tab-{name}', 'leafId': f'leaf-{name}'}

        prior, new = bind('old'), bind('new')
        shown = {**new, 'executionHostId': 'local', 'connected': True, 'orphaned': False, 'agentIdentity': 'codex'}
        pod_config = {
            'path': '/home/j3w1/.config/pod/config.yaml', 'status': 'ok',
            'enabled': ['codex/gpt-6.2-sol/medium', 'codex/gpt-6.3-astra/medium',
                        'antigravity/gemini-4-neon/medium', 'claude/claude-opus-5-6/medium'],
            'preferred': None, 'pinned': None, 'paused_agents': [], 'paused_meta': {}, 'soft_drained_agents': [],
            'role_holds': [], 'max_active_workers': 24, 'max_active_workers_by_role': {'implement': 16, 'review': 8},
        }
        prompts = []

        def native(*args, timeout=None):
            replies = {
                ('terminal', 'show'): {'terminal': shown}, ('worktree', 'ps'): {'worktrees': []},
                ('orchestration', 'run-show'): {'run': {'id': run, 'coordinator_handle': prior['handle']}},
                ('terminal', 'send'): {'send': {'handle': new['handle'], 'accepted': True, 'prompt': {
                    'stages': ['input_accepted', 'turn_started'], 'observation': 'turn_started'}}},
            }
            if args[:2] == ('terminal', 'send'):
                prompts.append(args)
            return replies[args[:2]]

        with patch.object(c, 'HOME', self.root), \
                patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                patch.object(roles_thin, 'CLAUDE_STATUS_DIR', self.root / 'status-393-sol'), \
                patch.object(launch, 'boot_id', return_value='boot-1104'):
            launch.write_coordinator_launch(
                launch.coordinator_status_path(wt, prior['handle']), prior,
                {'pid': 20, 'start_ticks': '2'}, {'pid': 10, 'start_ticks': '1'}, sol, placement,
                {'tty': 1, 'dev': 1, 'ino': 20, 'session': {'pid': 20, 'start_ticks': '2'}}, str(codex_bin),
                step_tier='standard', objective=objective, run=run,
            )
            env, sr_env = self._build_envs(
                objectives=[row], seat_map={objective: {'state': 'dead'}}, pod_config=pod_config,
                prepare_pane=lambda *_a, **_kw: {'ok': True, 'terminal': new}, now=now,
            )
            code, prepared = rs.prepare_watch_restart(self.lead_run, env=env, sr_env=sr_env)
            self.assertEqual((code, prepared.get('state')), (0, 'prepared'), prepared)
            self.assertEqual(prepared['route'], sol)
            self.assertEqual(prepared.get('recorded_tier'), 'standard')
            self.assertTrue(sr._is_permanent_coordinator_route(prepared['route'], recorded_tier=prepared.get('recorded_tier')))

            # Repeated prepare sweep while prepared pane is live also carries recorded_tier='standard'.
            env_repeat, sr_env_repeat = self._build_envs(
                objectives=[row], seat_map={objective: {'state': 'live_idle', 'run_holder': prior['handle']}},
                live_terminals=[shown],
                pod_config=pod_config, prepare_pane=lambda *_a, **_kw: {'ok': True, 'terminal': new}, now=now,
            )
            code2, prepared2 = rs.prepare_watch_restart(self.lead_run, env=env_repeat, sr_env=sr_env_repeat)
            self.assertEqual((code2, prepared2.get('state'), prepared2.get('recorded_tier')), (0, 'prepared', 'standard'))

            # Receipt matches step_tier='standard' and submit_watch_restart succeeds.
            started = json.loads(launch.write_coordinator_launch(
                launch.coordinator_status_path(wt, new['handle']), new,
                {'pid': 21, 'start_ticks': '2'}, {'pid': 10, 'start_ticks': '1'}, sol, placement,
                {'tty': 1, 'dev': 1, 'ino': 21, 'session': {'pid': 21, 'start_ticks': '2'}}, str(codex_bin),
                step_tier='standard', objective=objective, run=run,
            )[1])
            digest = sr.watch_receipt_digest(started)
            with patch.object(launch, 'coordinator_workspace',
                              return_value=({'unverifiableTerminalCount': 0}, placement)):
                restarted = rs.submit_watch_restart(objective, self.lead_run, new, digest, sr_env=sr_env, native=native)
            self.assertEqual(restarted, {'ok': True, 'objective': objective, 'state': 'restarted'})
            self.assertEqual(len(prompts), 1)

    def test_393_upgrade_pending_approved_astra_medium_restart_submits(self):
        """Regression for a1.4: pre-upgrade prepared Astra Medium restart (tier=None, reserved_tier set, receipt without tier) submits."""
        import om_core as c
        import om_coordinator_launch as launch
        import om_roles_thin as roles_thin

        now = 1_797_400_000.0
        codex_bin = self.root / 'bin-393-upg' / 'codex'
        codex_bin.parent.mkdir(parents=True)
        codex_bin.write_bytes(b'\x7fELF' + b'\x00' * 32)
        codex_bin.chmod(0o755)
        astra = {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'medium'}
        objective, run = 'issue-1394', 'run_coord1394'
        wt = self._make_worktree(objective)
        self._write_objective_log(objective, 1394)
        placement = ['inst-1394', None, None]
        new = {'handle': 'term_new1394', 'incarnationId': 'inc-new', 'ptyId': 'pty-new',
               'worktreeId': 'wid-1394', 'worktreePath': str(wt), 'tabId': 'tab-new', 'leafId': 'leaf-new'}
        shown = {**new, 'executionHostId': 'local', 'connected': True, 'orphaned': False, 'agentIdentity': 'codex'}
        pod_config = {
            'path': '/home/j3w1/.config/pod/config.yaml', 'status': 'ok',
            'enabled': ['codex/gpt-6.3-astra/medium', 'antigravity/gemini-4-neon/medium', 'claude/claude-opus-5-6/medium'],
            'preferred': None, 'pinned': None, 'paused_agents': [], 'paused_meta': {}, 'soft_drained_agents': [],
            'role_holds': [], 'max_active_workers': 24, 'max_active_workers_by_role': {'implement': 16, 'review': 8},
        }
        prompts = []

        def native(*args, timeout=None):
            replies = {
                ('terminal', 'show'): {'terminal': shown}, ('worktree', 'ps'): {'worktrees': []},
                ('orchestration', 'run-show'): {'run': {'id': run, 'coordinator_handle': 'term_old1394'}},
                ('terminal', 'send'): {'send': {'handle': new['handle'], 'accepted': True, 'prompt': {
                    'stages': ['input_accepted', 'turn_started'], 'observation': 'turn_started'}}},
            }
            if args[:2] == ('terminal', 'send'):
                prompts.append(args)
            return replies[args[:2]]

        with patch.object(c, 'HOME', self.root), \
                patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                patch.object(roles_thin, 'CLAUDE_STATUS_DIR', self.root / 'status-393-upg'), \
                patch.object(launch, 'boot_id', return_value='boot-1104'):
            # Simulate pre-upgrade receipt writer (no 'tier', reserved_tier='standard') and pre-upgrade restart record (tier=None).
            with patch.object(roles_thin, 'COORDINATOR_ROUTES_BY_TIER', {'standard': (), 'complex': ()}):
                started = json.loads(launch.write_coordinator_launch(
                    launch.coordinator_status_path(wt, new['handle']), new,
                    {'pid': 21, 'start_ticks': '2'}, {'pid': 10, 'start_ticks': '1'}, astra, placement,
                    {'tty': 1, 'dev': 1, 'ino': 21, 'session': {'pid': 21, 'start_ticks': '2'}}, str(codex_bin),
                    reserved_tier='standard', objective=objective, run=run,
                )[1])
            self.assertNotIn('tier', started)
            digest = sr.watch_receipt_digest(started)
            self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.state_dir.chmod(0o700)
            row = _make_row(objective, run=run, worktree=str(wt))
            _, sr_env = self._build_envs(objectives=[row], seat_map={}, pod_config=pod_config, now=now)
            record = {
                'schema': rs.WATCH_RESTART_RECORD_SCHEMA, 'source': 'watch', 'project': 'os',
                'repository': 'j3w1/os', 'objective': objective, 'worktree': str(wt), 'run': run,
                'state': 'unknown', 'prepared': True, 'boot_id': sr_env.current_boot_id(), 'started_at': now,
                'route': astra, 'tier': None, 'reserved_tier': 'standard',
                'selection': {'step_index': 1, 'skips': [], 'kept_route': True, 'reserved_tier': 'standard'},
                'handoff_reason': 'fresh_resume', 'refusal_reason': None,
                'prior_route': astra, 'prior_terminal': None,
                'terminal': new, 'terminal_handle': new['handle'], 'incarnation_id': new['incarnationId'],
                'lead_run': self.lead_run,
            }
            record_path = self.state_dir / f'restart-{objective}.json'
            record_path.write_text(json.dumps(record))
            record_path.chmod(0o600)
            with patch.object(launch, 'coordinator_workspace',
                              return_value=({'unverifiableTerminalCount': 0}, placement)):
                # Missing reserved_tier with tier=None is still refused.
                record_path.write_text(json.dumps({k: v for k, v in record.items() if k != 'reserved_tier'}))
                record_path.chmod(0o600)
                self.assertEqual(
                    rs.submit_watch_restart(objective, self.lead_run, new, digest, sr_env=sr_env, native=native),
                    {'ok': False, 'code': 'watch_restart_unconfirmed'},
                )
                # Matching pre-upgrade record submits cleanly.
                record_path.write_text(json.dumps(record))
                record_path.chmod(0o600)
                restarted = rs.submit_watch_restart(objective, self.lead_run, new, digest, sr_env=sr_env, native=native)
            self.assertEqual(restarted, {'ok': True, 'objective': objective, 'state': 'restarted'})
            self.assertEqual(len(prompts), 1)

    def test_a3_2_disabled_approved_sol_high_restart_propagates_prepared_route_held_to_start(self):
        import om_core as c
        import om_coordinator_launch as launch
        import om_roles_thin as roles_thin

        now = 1_797_400_000.0
        sol_high = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}
        wt = self.worktrees_root / 'os' / 'issue-1106'
        wt.mkdir(parents=True)
        status_root = self.root / 'status-a32'
        codex_bin = self.root / 'bin-a32' / 'codex'
        codex_bin.parent.mkdir(parents=True)
        codex_bin.write_bytes(b'\x7fELF' + b'\x00' * 32)
        codex_bin.chmod(0o755)
        prior_binding = {
            'handle': 'term_old1106', 'incarnationId': 'inc-old1106', 'ptyId': 'pty-old1106',
            'worktreeId': 'wid-1106', 'worktreePath': str(wt), 'tabId': 'tab-1', 'leafId': 'leaf-1',
        }
        new_binding = {
            'handle': 'term_new1106', 'incarnationId': 'inc-new1106', 'ptyId': 'pty-new1106',
            'worktreeId': 'wid-1106', 'worktreePath': str(wt), 'tabId': 'tab-2', 'leafId': 'leaf-2',
        }
        shown_new = {**new_binding, 'executionHostId': 'local', 'connected': True,
                     'orphaned': False, 'agentIdentity': 'codex'}
        placement = ['inst-1106', None, None]
        self._write_objective_log('issue-1106', 1106)

        pod_cfg_enabled = {
            'path': '/home/j3w1/.config/pod/config.yaml',
            'status': 'ok',
            'enabled': [
                'codex/gpt-6.2-sol/medium',
                'codex/gpt-6.2-sol/high',
                'antigravity/gemini-4-neon/medium',
                'antigravity/gemini-4-neon/high',
            ],
            'preferred': None, 'pinned': None,
            'paused_agents': [], 'paused_meta': {}, 'soft_drained_agents': [], 'role_holds': [],
            'max_active_workers': 24, 'max_active_workers_by_role': {'implement': 16, 'review': 8},
        }
        pod_cfg_sol_high_disabled = dict(
            pod_cfg_enabled,
            enabled=[r for r in pod_cfg_enabled['enabled'] if r != 'codex/gpt-6.2-sol/high'],
        )

        with patch.object(c, 'HOME', self.root), \
                patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                patch.object(roles_thin, 'CLAUDE_STATUS_DIR', status_root), \
                patch.object(launch, 'boot_id', return_value='boot-test-883'):
            launch.write_coordinator_launch(
                launch.coordinator_status_path(wt, prior_binding['handle']),
                prior_binding, {'pid': 20, 'start_ticks': '2'}, {'pid': 10, 'start_ticks': '1'},
                sol_high, placement,
                {'tty': 1, 'dev': 1, 'ino': 1, 'session': {'pid': 20, 'start_ticks': '2'}},
                str(codex_bin), exception_card=None,
                route_switch={
                    'reason': 'lead_route_switch', 'in_chain': False, 'reserved_tier': 'standard',
                    'lead_run': self.lead_run, 'owner_words': 'Switch #1106 coordinator to Sol high.',
                },
                reserved_tier='standard',
            )
            env_dead, sr_dead = self._build_envs(
                objectives=[_make_row('issue-1106', run='run_coord1106', worktree=str(wt))],
                seat_map={'issue-1106': {'state': 'dead', 'handle': None, 'run_holder': prior_binding['handle']}},
                pod_config=pod_cfg_enabled,
                now=now,
            )
            env_dead.prepare_restart_pane = lambda *_a, **_kw: {'ok': True, 'terminal': new_binding, 'route': sol_high}
            code1, prep1 = rs.prepare_watch_restart(self.lead_run, env=env_dead, sr_env=sr_dead)
            self.assertEqual((code1, prep1['state'], prep1['route']), (0, 'prepared', sol_high))

            launch.write_coordinator_launch(
                launch.coordinator_status_path(wt, new_binding['handle']),
                new_binding, {'pid': 21, 'start_ticks': '3'}, {'pid': 10, 'start_ticks': '1'},
                sol_high, placement,
                {'tty': 2, 'dev': 1, 'ino': 2, 'session': {'pid': 21, 'start_ticks': '3'}},
                str(codex_bin), exception_card=None, reserved_tier='standard',
            )

            # Now disable Sol high while Neon medium remains enabled.
            env_dis, sr_dis = self._build_envs(
                objectives=[_make_row('issue-1106', run='run_coord1106', worktree=str(wt))],
                seat_map={'issue-1106': {'state': 'live_idle', 'handle': new_binding['handle'], 'run_holder': prior_binding['handle']}},
                live_terminals=[shown_new],
                pod_config=pod_cfg_sol_high_disabled,
                now=now + 60,
            )
            code_r, prep_r = rs.prepare_watch_restart(self.lead_run, env=env_dis, sr_env=sr_dis)
            self.assertEqual((code_r, prep_r['state']), (0, 'none'))

            base_cmd = sr_dis.run_cmd

            def full_dis_cmd(args, *, timeout=30):
                if args[:3] == ['gh', 'issue', 'view']:
                    return 0, json.dumps({
                        'number': 1106, 'title': 'Issue 1106', 'state': 'OPEN', 'labels': [],
                        'createdAt': '2026-12-01T00:00:00Z', 'blockedBy': {'nodes': [], 'totalCount': 0},
                        'url': 'https://github.com/j3w1/os/issues/1106', 'body': '',
                    }), ''
                if args[:3] == ['orca', 'orchestration', 'run-show']:
                    return _orca_ok({'run': {'id': 'run_coord1106', 'coordinator_handle': prior_binding['handle']}})
                if args[:3] == ['orca', 'terminal', 'show']:
                    return _orca_ok({'terminal': shown_new})
                if args[:3] == ['orca', 'terminal', 'wait']:
                    return _orca_ok({'wait': {'satisfied': True, 'blockedReason': None}})
                return base_cmd(args, timeout=timeout)

            sr_dis.run_cmd = full_dis_cmd
            _, q_state = sr.prepare_watch_start(self.lead_run, env=sr_dis, include_queue_state=True)
            self.assertEqual(q_state['queue_state'], 'held', q_state)
            self.assertEqual(q_state['reason'], 'prepared_route_held', q_state)

    def test_1286_standing_seat_run_is_held_everywhere(self):
        wt = self._make_worktree('issue-1287')
        self._write_objective_log('issue-1287', 1287)
        rows = [_make_row('issue-1287', run='run_lead', worktree=str(wt))]
        env, sr_env = self._build_envs(objectives=rows, seat_map={}, issues={1287: {'state': 'OPEN', 'labels': []}})
        env.seat_observer = None
        base_exec = env.run_cmd

        def run_cmd(args, *, timeout=30):
            if args[:3] == ['orca', 'worktree', 'ps']:
                return _orca_ok({'worktrees': []})
            if args[:3] == ['orca', 'orchestration', 'run-show']:
                return _orca_ok({'run': {'id': 'run_lead', 'objective': 'os lead', 'coordinator_handle': None}})
            if args[:3] == ['orca', 'terminal', 'list']:
                return _orca_ok({'terminals': [], 'totalCount': 0, 'truncated': False,
                                 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}})
            return base_exec(args, timeout=timeout)

        env.run_cmd = run_cmd
        env.verify_lead = lambda _p: self.lead_run
        env.admission_env = sr_env
        classified = rs.classify_objectives(env=env)
        self.assertEqual(classified['restartable'], [])
        (held,) = classified['excluded']
        self.assertEqual((held['status'], held['reason']), ('held', 'coordinator_run_standing'))
        self.assertIn('os lead', held['detail'])
        with patch.object(rs, 'prune_dead_sidebar_rows', return_value={'count': 0, 'pruned': [], 'remaining': []}):
            _, dry = rs.run_resume_all(dry_run=True, env=env)
        (row,) = dry['results']
        self.assertEqual((row['outcome'], row['reason']), ('held', 'coordinator_run_standing'))
        self.assertIn('os lead', row['detail'])

    def test_1147_resume_all_and_watch_hold_reserved_role_worktrees(self):
        import om_core as c

        lead_wt = self.worktrees_root / 'os' / 'lead'
        dir_wt = self.worktrees_root / 'os' / 'director'
        analysts_wt = self.root / '.local' / 'share' / 'ce-dev-analysts'
        normal_wt = self.worktrees_root / 'os' / 'issue-1199'
        weird_wt = self.worktrees_root / 'os' / 'weird-task'
        for p in (lead_wt, dir_wt, analysts_wt, normal_wt, weird_wt):
            p.mkdir(parents=True, exist_ok=True)

        self._write_objective_log('issue-1199', 1199)
        rows = [
            _make_row('agents-map-lead', worktree=str(lead_wt), branch='orca/ce-lead', run='run_lead_obj'),
            _make_row('director-jobs', worktree=str(dir_wt), branch='orca/ce-director', run='run_dir_obj'),
            _make_row('analyst-in-repo', worktree=str(analysts_wt), branch=None, run='run_an_obj'),
            _make_row('branch-only-lead', worktree=str(weird_wt), branch='orca/ce-lead', run='run_br_obj'),
            _make_row('issue-1199', worktree=str(normal_wt), branch='orca/issue-1199', run='run_1199'),
        ]
        # Lead and Director panes are LIVE in Orca; resume-all must NEVER reuse them as coordinators.
        live_terms = [
            {
                'handle': 'term_a666d342-0000-4000-8000-000000000001',
                'incarnationId': 'inc-lead',
                'executionHostId': 'local',
                'connected': True,
                'orphaned': False,
                'worktreePath': str(lead_wt),
                'branch': 'refs/heads/orca/ce-lead',
                'agentIdentity': 'claude',
                'agentWait': {'state': 'working'},
            },
            {
                'handle': 'term_5b5aa692-0000-4000-8000-000000000002',
                'incarnationId': 'inc-dir',
                'executionHostId': 'local',
                'connected': True,
                'orphaned': False,
                'worktreePath': str(dir_wt),
                'branch': 'refs/heads/orca/ce-director',
                'agentIdentity': 'claude',
                'agentWait': {'state': 'working'},
            },
        ]
        env, sr_env = self._build_envs(
            objectives=rows,
            seat_map={'issue-1199': {'state': 'dead', 'handle': None}},
            live_terminals=live_terms,
            issues={1199: {'state': 'OPEN', 'labels': []}},
        )
        # Exercise real _observe_seat (not stubbed seat_observer) for dry-run so a live lead pane would be seen if not guarded.
        env.seat_observer = None
        base_exec = env.run_cmd

        def fake_exec(args, *, timeout=30):
            if args[:3] == ['orca', 'worktree', 'ps']:
                return _orca_ok({'worktrees': []})
            if args[:3] == ['orca', 'orchestration', 'run-show']:
                rid = args[args.index('--id') + 1]
                holder = live_terms[0]['handle'] if rid == 'run_lead_obj' else (
                    live_terms[1]['handle'] if rid == 'run_dir_obj' else None
                )
                return _orca_ok({'run': {'id': rid, 'coordinator_handle': holder}})
            if args[:3] == ['orca', 'terminal', 'list']:
                wt = args[args.index('--worktree') + 1].removeprefix('path:')
                matched = [t for t in live_terms if t['worktreePath'] == wt]
                return _orca_ok({
                    'terminals': matched, 'totalCount': len(matched), 'truncated': False,
                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                })
            if args[:3] == ['orca', 'terminal', 'show']:
                h = args[args.index('--terminal') + 1]
                t = next((x for x in live_terms if x['handle'] == h), None)
                return _orca_ok({'terminal': t}) if t else (1, '', 'not found')
            if args[:3] == ['orca', 'agent', 'list']:
                return _orca_ok({
                    'agents': [], 'totalCount': 0, 'truncated': False,
                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                })
            if args[:3] == ['orca', 'orchestration', 'check']:
                return _orca_ok({'messages': []})
            return base_exec(args, timeout=timeout)

        env.run_cmd = fake_exec
        env.verify_lead = lambda _p: self.lead_run
        env.admission_env = sr_env
        resumed_calls = []

        def fake_resumer(wt, **kwargs):
            resumed_calls.append((wt, kwargs.get('objective')))
            return {
                'ok': True, 'action': 'resumed', 'handoff_reason': 'fresh_resume',
                'terminal': {'handle': 'term_11990000-0000-4000-8000-000000001199'},
                'route': sr._default_codex_route(), 'prompt_sent': True,
            }

        env.resume_coordinator = fake_resumer
        pruned_worktrees = []

        with patch.object(c, 'HOME', self.root), \
                patch.object(rs, 'prune_dead_sidebar_rows', side_effect=lambda **kw: (pruned_worktrees.append(kw['worktrees']), {'count': 0, 'pruned': [], 'remaining': []})[1]):
            # 1) resume-all --dry-run holds all four reserved objectives and never reuses lead/director handles.
            code_dry, dry = rs.run_resume_all(dry_run=True, env=env)
            self.assertEqual(code_dry, 0, dry)
            by_obj_dry = {r['objective']: r for r in dry['results']}
            for oid in ('agents-map-lead', 'director-jobs', 'analyst-in-repo', 'branch-only-lead'):
                self.assertEqual(by_obj_dry[oid]['outcome'], 'held', by_obj_dry[oid])
                self.assertEqual(by_obj_dry[oid]['reason'], 'reserved_role_worktree', by_obj_dry[oid])
                self.assertNotIn('terminal', by_obj_dry[oid])
            self.assertEqual(by_obj_dry['issue-1199']['outcome'], 'launched')
            self.assertEqual(pruned_worktrees[-1], {str(normal_wt)})

            # 2) Live resume-all holds all four reserved objectives and only calls resumer for issue-1199.
            code_live, live = rs.run_resume_all(dry_run=False, env=env)
            self.assertEqual(code_live, 0, live)
            by_obj_live = {r['objective']: r for r in live['results']}
            for oid in ('agents-map-lead', 'director-jobs', 'analyst-in-repo', 'branch-only-lead'):
                self.assertEqual(by_obj_live[oid]['outcome'], 'held', by_obj_live[oid])
                self.assertEqual(by_obj_live[oid]['reason'], 'reserved_role_worktree', by_obj_live[oid])
            self.assertEqual(resumed_calls, [(str(normal_wt), 'issue-1199')])

            # 3) classify_objectives / Watch / resume-stopped hold all four reserved objectives.
            classified = rs.classify_objectives(env=env)
            self.assertEqual([r['objective'] for r in classified['restartable']], ['issue-1199'])
            excl = {r['objective']: r for r in classified['excluded']}
            for oid in ('agents-map-lead', 'director-jobs', 'analyst-in-repo', 'branch-only-lead'):
                self.assertEqual((excl[oid]['status'], excl[oid]['reason']), ('held', 'reserved_role_worktree'))
            self.assertIsNone(rs._valid_watch_restart_worktree(str(lead_wt), worktrees_root=self.worktrees_root, project='os'))
            self.assertIsNone(rs._valid_watch_restart_worktree(str(dir_wt), worktrees_root=self.worktrees_root, project='os'))
            self.assertIsNone(rs._valid_watch_restart_worktree(str(analysts_wt), worktrees_root=self.worktrees_root, project='os'))
            code_one, res_one = rs.run_resume_objective('agents-map-lead', env=env)
            self.assertEqual(code_one, 3)
            self.assertEqual(res_one['code'], 'reserved_role_worktree')


if __name__ == '__main__':
    unittest.main()
