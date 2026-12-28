"""Tests for os#284: Watch GitHub search failure kinds, Watch state/messages,
two-read split (list + needed commit checks), and single budgeted retry."""
import dataclasses
import datetime as dt
import json
import re
import sqlite3
import time
import unittest
from unittest.mock import patch

import support  # noqa: F401
import ce_admin_store as st
import ce_core as c
import ce_monitor as mon
from ce_pod_reads import Wait
from ce_roles_thin import RoleRecords
import test_monitor as tm

T0 = tm.T0


class _StandstillHarness(tm.WatchCase):
    def add_idle_pane(self, role):
        handle = role['terminal']
        self.orca.pane(handle, role['worktree'])
        terminal = self.orca.live[handle]
        role['incarnation'] = terminal['incarnationId']
        pane = terminal['tabId'] + ':' + terminal['leafId']
        agent = {'paneKey': pane, 'hasLivePty': True, 'state': 'idle',
                 'stateStartedAt': (self.clock() - 1800) * 1000}
        self.worktrees.append({'path': terminal['worktreePath'], 'hostId': 'local',
                               'worktreeId': terminal['worktreeId'], 'agents': [agent]})
        with self.lead_db:
            self.lead_db.execute('INSERT INTO runs VALUES (?, ?, ?, 0)', (role['run'], handle, pane))
        return agent

    @staticmethod
    def stamp(at):
        return dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat()

    def setUp(self):
        super().setUp()
        self.monitor._watch_pane_checks = True
        db = self.tmp / 'orca.sqlite'
        self.lead_db = sqlite3.connect(db)
        self.addCleanup(self.lead_db.close)
        self.lead_db.executescript("""
            CREATE TABLE runs(id, coordinator_handle, coordinator_pane_key, legacy);
            CREATE TABLE run_coordinator_handles(run_id, terminal_handle);
            CREATE TABLE messages(id, run_id, from_handle, to_handle, type, payload, created_at, delivered_at, reply_to);
            CREATE TABLE dispatch_contexts(id, run_id, task_id, status);
            CREATE TABLE worker_dispatches(dispatch_id, state);
        """)

        def open_db(_path):
            conn = sqlite3.connect(db)
            conn.row_factory = sqlite3.Row
            return conn

        self.worktrees = []
        self.lead = self.add_idle_pane(self.roles[1])
        self.coord = self.add_idle_pane(dict(run='run_coord', terminal='term_coord', worktree=self.FIXTURE + '/task'))
        self.job = dataclasses.replace(self.orca.objectives[0], opened=self.stamp(T0 - 5000),
                                       waits=(Wait('task', 'parked', 'waiting-for-review', T0 - 2000),))
        self.orca.objectives = [self.job]
        self.logs = [dict(objective='task', repository='j3w1/fixture', namespace='j3w1--fixture',
                          worktree=str(support.git_repo(self.tmp / 'coordinator')), branch=self.job.branch,
                          run=self.job.run, closed=False, state='open', accepted_dispatches=[], last_at=self.stamp(T0),
                          source=dict(kind='issue', repository='j3w1/fixture', number=12))]
        self.search = dict(issueCount=0, nodes=[], pageInfo={'hasNextPage': False})
        self.queries = []
        self.commit_replies = {}
        self.graphql_errors = []
        self.graphql_handler = None
        original = self.orca.call

        def call(args, **kwargs):
            if args[:3] == ['gh', 'api', 'graphql']:
                self.queries.append((list(args), dict(kwargs)))
                if self.graphql_handler is not None:
                    return self.graphql_handler(args, kwargs)
                return self.default_graphql(args)
            return original(args, **kwargs)

        self.enterContext(patch.object(self.orca, 'call', side_effect=call))
        self.enterContext(patch('ce_core._open_orca_db_ro', side_effect=open_db))
        self.enterContext(patch.object(RoleRecords, 'inspect_rows', side_effect=lambda: {
            'ok': True, 'errors': [], 'rows': list(self.roles)}))
        self.enterContext(patch('ce_hermes_broker.canonical_origin_repository', side_effect=lambda p: 'j3w1/' + p))
        self.enterContext(patch('ce_pod_reads.read_all_objective_logs', return_value=(self.logs, [])))
        self.enterContext(patch.object(mon, '_watch_standstill_logs', side_effect=lambda *a, **k: mon.standstill_logs(6)))
        self.enterContext(patch.object(self.monitor, '_watch_pane_inventory',
                                       side_effect=lambda native: (self.worktrees, list(self.orca.live.values()))))
        self.enterContext(patch.object(self.monitor, '_director_mail_runs', return_value=('run_director', 'run_director')))
        for name in ('refusal_and_blocked_seat_watch', 'waiting_issue_watch', 'limit_menu_watch'):
            self.enterContext(patch.object(self.monitor, name))
        self.outcome.return_value = {'state': 'verified', 'message': 'msg_standstill'}

    def default_graphql(self, args):
        joined = ' '.join(args)
        nodes = [n for n in self.search['nodes'] if 'repo:' + n['repository']['nameWithOwner'] in joined]
        repo_data = {'defaultBranchRef': getattr(self, 'default_ref', None)}
        for head in re.findall(r'h([a-f0-9]{40}):object', joined):
            if head in self.commit_replies:
                repo_data['h' + head] = self.commit_replies[head]
            else:
                repo_data['h' + head] = {'oid': head, 'statusCheckRollup': None}
        if '--slurp' not in args:
            reply = {'data': {'search': dict(self.search, nodes=nodes[:100], issueCount=len(nodes)), 'repository': repo_data}}
            if self.graphql_errors:
                reply['errors'] = list(self.graphql_errors)
            return 0, json.dumps(reply).encode(), b''
        chunks = [nodes[i:i + 100] for i in range(0, len(nodes), 100)] or [[]]
        pages = []
        for idx, chunk in enumerate(chunks):
            has_next = idx < len(chunks) - 1
            page_info = {'hasNextPage': has_next} if len(chunks) > 1 else dict(self.search['pageInfo'])
            page = {'issueCount': len(nodes), 'pageInfo': page_info, 'nodes': chunk}
            reply = {'data': {'search': page, 'repository': repo_data}}
            if self.graphql_errors:
                reply['errors'] = list(self.graphql_errors)
            pages.append(reply)
        return 0, json.dumps(pages).encode(), b''

    def notices(self, run='run_lead'):
        return [call.args[3] for call in self.outcome.call_args_list
                if call.args[1] == 'run:' + run and call.args[2].startswith('OS Watch: Standstill')]

    def add_pr(self, number, oid, *, branch='feature/x', head_repo='j3w1/fixture', repo='j3w1/fixture'):
        node = {
            '__typename': 'PullRequest',
            'repository': {'nameWithOwner': repo},
            'number': number,
            'headRefName': branch,
            'headRefOid': oid,
            'headRepository': {'nameWithOwner': head_repo} if head_repo is not None else None,
        }
        self.search['nodes'].append(node)
        self.search['issueCount'] += 1
        return node

    def add_issue(self, number, *, labels=(), repo='j3w1/fixture'):
        node = {
            '__typename': 'Issue',
            'repository': {'nameWithOwner': repo},
            'number': number,
            'labels': {'totalCount': len(labels), 'nodes': [{'name': n} for n in labels]},
        }
        self.search['nodes'].append(node)
        self.search['issueCount'] += 1
        return node


class WatchSearchReasonTests(_StandstillHarness):
    def test_each_failure_kind_records_kind_seconds_no_content_and_plain_message(self):
        secret = 'TOP_SECRET_RESPONSE_TOKEN_999'
        cases = [
            ('timeout', lambda a, k: (None, b'', b'TimeoutExpired'), 'no answer within 6 s', 2),
            ('refused', lambda a, k: (1, secret.encode(), secret.encode()), 'GitHub refused', 2),
            ('graphql_error', lambda a, k: (0, json.dumps([{'errors': [{'message': secret}], 'data': {}}]).encode(), b''),
             'GitHub answered with an error', 2),
            ('too_large', lambda a, k: (0, (secret + 'x' * (mon.WATCH_READY_MAX_BYTES + 10)).encode(), b''),
             'answer too large', 1),
            ('unreadable', lambda a, k: (0, f'not-json-{secret}'.encode(), b''), 'unreadable answer', 1),
            ('page_incomplete', lambda a, k: (0, json.dumps([{'data': {'search': {
                'issueCount': 2, 'pageInfo': {'hasNextPage': True}, 'nodes': []},
                'repository': {'defaultBranchRef': None}}}]).encode(), b''), 'page incomplete', 1),
        ]
        for kind, handler, phrase, expected_tries in cases:
            with self.subTest(kind=kind):
                self.setUp()
                self.coord['state'] = 'working'
                self.watch(0)
                self.assertEqual(self.record()['seen']['standstill:fixture:complete'], self.clock())
                self.queries.clear()
                self.graphql_handler = handler
                self.watch(3600)
                state = self.record().get('standstill_search', {}).get('fixture')
                self.assertIsInstance(state, dict)
                self.assertEqual(state['kind'], kind)
                self.assertIsInstance(state['seconds'], (int, float))
                self.assertGreaterEqual(state['seconds'], 0.0)
                self.assertEqual(state['tries'], expected_tries)
                self.assertNotIn(secret, json.dumps(state))
                lead_notices = [b for b in self.notices('run_lead') if 'last complete' in b.lower()]
                self.assertEqual(len(lead_notices), 1)
                self.assertIn(phrase, lead_notices[0])
                self.assertNotIn(secret, lead_notices[0])
                if expected_tries == 2:
                    self.assertIn('tried twice', lead_notices[0])
                else:
                    self.assertNotIn('tried twice', lead_notices[0])
                # Never advances complete on failure.
                self.assertLess(self.record()['seen']['standstill:fixture:complete'], self.clock())
                # Recovery clears standstill_search for this project.
                self.graphql_handler = None
                self.watch(60)
                self.assertNotIn('fixture', self.record().get('standstill_search', {}))
                self.assertEqual(self.record()['seen']['standstill:fixture:complete'], self.clock())

    def test_budget_guard_skips_first_read_when_both_reads_cannot_fit(self):
        self.coord['state'] = 'working'
        self.watch(0)
        self.queries.clear()
        self.clock.advance(3600)
        # 55 s left passes the 50 s standstill gate, but we mock remaining inside per-repo check
        # by advancing monotonic after the 50 s gate: use a deadline that gives 15 s left (< 10 + 2*6 = 22 s).
        base = time.monotonic()
        with patch.object(st, 'admission_deadline', return_value=base + 100.0):
            # Advance monotonic inside _open_work check: easier via direct _open_work + full watch.
            with self.assertRaises(mon._GitHubSearchError) as ctx:
                mon._open_work(self.orca, 'j3w1/fixture', set(), deadline=time.monotonic() + 15.0)
        self.assertEqual(ctx.exception.kind, 'no_time_left')
        self.assertEqual(self.queries, [])

        # Also prove Watch state and plain-word message for no_time_left (not timeout).
        now_m = {'t': base}

        def reset_for_pass(native):
            now_m['t'] = base
            return (self.worktrees, list(self.orca.live.values()))

        def advance_after_gate(project):
            now_m['t'] = base + 85.0  # 15 s left: past 10 s floor, under 22 s needed for both reads
            return 'j3w1/' + project

        with (patch.object(st, 'admission_deadline', return_value=base + 100.0),
              patch.object(mon.time, 'monotonic', side_effect=lambda: now_m['t']),
              patch.object(self.monitor, '_watch_pane_inventory', side_effect=reset_for_pass),
              patch('ce_hermes_broker.canonical_origin_repository', side_effect=advance_after_gate)):
            self.watch(0)
        self.assertEqual(self.queries, [])
        state = self.record().get('standstill_search', {}).get('fixture')
        self.assertIsInstance(state, dict)
        self.assertEqual(state['kind'], 'no_time_left')
        lead_notices = [b for b in self.notices('run_lead') if 'last complete' in b.lower()]
        self.assertEqual(len(lead_notices), 1)
        self.assertIn('no time left in this sweep', lead_notices[0])
        self.assertNotIn('no answer within', lead_notices[0])

    def test_retry_once_on_timeout_succeeds_and_never_loops(self):
        calls = {'n': 0}

        def flake_once(args, kwargs):
            calls['n'] += 1
            if calls['n'] == 1:
                return None, b'', b'TimeoutExpired'
            return self.default_graphql(args)

        self.graphql_handler = flake_once
        self.watch(0)
        self.assertEqual(calls['n'], 2)
        self.assertEqual(self.record()['seen']['standstill:fixture:complete'], self.clock())
        self.assertNotIn('fixture', self.record().get('standstill_search', {}))

        # When both tries time out, stops at 2 tries (never 3).
        self.queries.clear()
        self.graphql_handler = lambda a, k: (None, b'', b'TimeoutExpired')
        with self.assertRaises(mon._GitHubSearchError) as ctx:
            mon._open_work(self.orca, 'j3w1/fixture', set(), deadline=time.monotonic() + 60.0)
        self.assertEqual(ctx.exception.kind, 'timeout')
        self.assertEqual(ctx.exception.tries, 2)
        self.assertEqual(len(self.queries), 2)

        # When remaining budget cannot fit a retry + Read 2, does not retry.
        self.queries.clear()
        with self.assertRaises(mon._GitHubSearchError) as ctx:
            # 25 s remaining -> starts Read 1 (needs >= 22 s), then pretend Read 1 took 5 s leaving 20 s (< 22 s).
            t = [1000.0, 1000.0, 1005.0, 1005.0, 1005.0]
            with patch.object(mon.time, 'monotonic', side_effect=lambda: t.pop(0) if t else 1005.0):
                mon._open_work(self.orca, 'j3w1/fixture', set(), deadline=1025.0)
        self.assertEqual(ctx.exception.kind, 'timeout')
        self.assertEqual(ctx.exception.tries, 1)
        self.assertEqual(len(self.queries), 1)

    def test_one_retry_per_repository_per_sweep_not_per_read(self):
        oid = 'a' * 40
        self.add_pr(51, oid, branch='unowned/branch')
        calls = {'n': 0}

        def fail_r1_once_then_fail_r2(args, kwargs):
            calls['n'] += 1
            if calls['n'] == 1:
                return None, b'', b'TimeoutExpired'   # Read 1 try 1 fails -> uses the repo's 1 retry
            if calls['n'] == 2:
                return self.default_graphql(args)      # Read 1 try 2 succeeds
            return None, b'', b'TimeoutExpired'        # Read 2 try 1 fails -> NO retry left!

        self.graphql_handler = fail_r1_once_then_fail_r2
        retried = set()
        with self.assertRaises(mon._GitHubSearchError) as ctx:
            mon._open_work(self.orca, 'j3w1/fixture', set(), deadline=time.monotonic() + 100.0, retried=retried)
        self.assertEqual(ctx.exception.kind, 'timeout')
        self.assertEqual(calls['n'], 3)  # R1 fail, R1 ok, R2 fail (not 4!)
        self.assertIn('j3w1/fixture', retried)

        # A second call in the same sweep (e.g. affected reread) also gets no retry for this repo.
        self.queries.clear()
        self.graphql_handler = lambda a, k: (None, b'', b'TimeoutExpired')
        with self.assertRaises(mon._GitHubSearchError) as ctx:
            mon._open_work(self.orca, 'j3w1/fixture', set(), deadline=time.monotonic() + 100.0, retried=retried)
        self.assertEqual(ctx.exception.kind, 'timeout')
        self.assertEqual(len(self.queries), 1)

    def test_too_many_heads_kind_in_plain_words(self):
        self.coord['state'] = 'working'
        self.watch(0)
        self.queries.clear()
        for i in range(101):
            self.add_pr(200 + i, f'{i:040x}', branch=f'unowned-{i}')
        self.watch(3600)
        state = self.record().get('standstill_search', {}).get('fixture')
        self.assertIsInstance(state, dict)
        self.assertEqual(state['kind'], 'too_many')
        lead_notices = [b for b in self.notices('run_lead') if 'last complete' in b.lower()]
        self.assertEqual(len(lead_notices), 1)
        self.assertIn('too many heads', lead_notices[0])
        self.assertNotIn('tried twice', lead_notices[0])

    def test_missing_object_between_reads_is_unknown_for_pr_and_fork_pr_never_no_checks(self):
        for label, head_repo in (('same-repo', 'j3w1/fixture'), ('fork', 'contributor/fixture'), ('deleted-fork', None)):
            with self.subTest(pr=label):
                self.setUp()
                self.orca.objectives.clear()
                self.logs.clear()
                oid = 'c' * 40
                self.add_pr(77, oid, branch='contrib/fix', head_repo=head_repo)
                self.commit_replies[oid] = None  # missing object (null) in Read 2
                self.watch(0)
                self.watch(3600)
                self.assertNotIn('standstill:fixture:complete', self.record()['seen'])
                for body in self.notices('run_lead'):
                    self.assertNotIn('Nobody on it — PR #77', body)

    def test_two_reads_match_old_shape_on_realistic_repo_size(self):
        # Build 36 open PRs (20 owned active, 11 owned quiet, 5 unowned incl. 1 fork) + 36 open issues.
        self.orca.objectives.clear()
        self.logs.clear()
        self.default_ref = {'name': 'main', 'target': {
            'oid': 'f' * 40,
            'associatedPullRequests': {'nodes': []},
            'checkSuites': {'totalCount': 0, 'nodes': []},
        }}

        def completed_rollup(tag):
            return {
                'state': 'SUCCESS',
                'contexts': {'totalCount': 1, 'nodes': [
                    {'id': f'chk-{tag}', 'status': 'COMPLETED', 'completedAt': self.stamp(T0 - 3700)},
                ]},
            }

        def pending_rollup(tag):
            return {
                'state': 'PENDING',
                'contexts': {'totalCount': 1, 'nodes': [
                    {'id': f'chk-{tag}', 'status': 'IN_PROGRESS', 'completedAt': None},
                ]},
            }

        old_items = {}
        old_quiet_commits = {}
        quiet_heads = set()

        # 20 owned active PRs (last_at = T0, so NOT quiet -> Read 2 should NOT query them!)
        active_oids = set()
        for i in range(1, 21):
            oid = f'{i:040x}'
            active_oids.add(oid)
            branch = f'orca/active-{i}'
            row = dataclasses.replace(self.job, objective=f'active-{i}', pr=i, worktree=self.FIXTURE + f'/a-{i}',
                                      branch=branch, run=f'run_a_{i}', waits=())
            self.orca.objectives.append(row)
            self.logs.append(dict(objective=f'active-{i}', repository='j3w1/fixture', namespace='j3w1--fixture',
                                  worktree=str(support.git_repo(self.tmp / f'a-{i}')), branch=branch,
                                  run=row.run, closed=False, state='open', accepted_dispatches=[],
                                  last_at=self.stamp(T0), source=None))
            node = self.add_pr(i, oid, branch=branch)
            rollup = completed_rollup(f'a-{i}')
            self.commit_replies[oid] = {'oid': oid, 'statusCheckRollup': rollup}
            old_items[i] = dict(node, commits={'nodes': [{'commit': {'oid': oid, 'statusCheckRollup': rollup}}]})

        # 11 owned quiet PRs (last_at = T0 - 4000, local git HEAD -> Read 2 MUST query them!)
        for i in range(21, 32):
            branch = f'orca/quiet-{i}'
            wt = str(support.git_repo(self.tmp / f'q-{i}'))
            head = support.git(wt, 'rev-parse', 'HEAD').stdout.strip()
            quiet_heads.add(head)
            row = dataclasses.replace(self.job, objective=f'quiet-{i}', pr=i, worktree=self.FIXTURE + f'/q-{i}',
                                      branch=branch, run=f'run_q_{i}', waits=())
            self.orca.objectives.append(row)
            self.logs.append(dict(objective=f'quiet-{i}', repository='j3w1/fixture', namespace='j3w1--fixture',
                                  worktree=wt, branch=branch, run=row.run, closed=False, state='open',
                                  accepted_dispatches=[], last_at=self.stamp(T0 - 4000), source=None))
            node = self.add_pr(i, head, branch=branch)
            rollup = completed_rollup(f'q-{i}')
            commit_obj = {'oid': head, 'statusCheckRollup': rollup}
            self.commit_replies[head] = commit_obj
            old_quiet_commits[head] = commit_obj
            old_items[i] = dict(node, commits={'nodes': [{'commit': commit_obj}]})

        # 5 unowned PRs: 2 completed, 1 pending, 1 no-checks, 1 fork completed
        unowned_specs = [
            (32, f'{32:040x}', 'j3w1/fixture', completed_rollup('u-32')),
            (33, f'{33:040x}', 'j3w1/fixture', completed_rollup('u-33')),
            (34, f'{34:040x}', 'j3w1/fixture', pending_rollup('u-34')),
            (35, f'{35:040x}', 'j3w1/fixture', None),
            (36, f'{36:040x}', 'contributor/fixture', completed_rollup('u-36')),
        ]
        unowned_oids = set()
        for num, oid, hrepo, rollup in unowned_specs:
            unowned_oids.add(oid)
            node = self.add_pr(num, oid, branch=f'unowned-{num}', head_repo=hrepo)
            commit_obj = {'oid': oid, 'statusCheckRollup': rollup}
            self.commit_replies[oid] = commit_obj
            old_items[num] = dict(node, commits={'nodes': [{'commit': commit_obj}]})

        # 36 open issues (10 wait:blocked, 26 unowned)
        for num in range(101, 137):
            labels = ('wait:blocked',) if num <= 110 else ()
            node = self.add_issue(num, labels=labels)
            old_items[num] = dict(node)

        logs_dict = mon.standstill_logs(6)
        panes = (self.worktrees, list(self.orca.live.values()))
        aliases = {'j3w1/fixture'}
        owned_prs = {r.pr for r in self.orca.objectives if r.pr}

        self.queries.clear()
        new_github = mon._open_work(
            self.orca, 'j3w1/fixture', quiet_heads,
            owned_prs=owned_prs, owned_branches=set(), aliases=aliases,
            deadline=time.monotonic() + 100.0,
        )
        # Exactly 2 GraphQL calls: Read 1 (list, no commits/statusCheckRollup) + Read 2 (needed OIDs only).
        self.assertEqual(len(self.queries), 2)
        q1 = ' '.join(self.queries[0][0])
        q2 = ' '.join(self.queries[1][0])
        self.assertNotIn('commits(last:1)', q1)
        self.assertNotIn('statusCheckRollup', q1)
        self.assertNotIn('search(', q2)
        queried_oids = set(re.findall(r'h([a-f0-9]{40}):object', q2))
        self.assertEqual(queried_oids, quiet_heads | unowned_oids)
        self.assertTrue(queried_oids.isdisjoint(active_oids))

        # Run _standstill_items on old shape vs new shape -> exact same (items, error)!
        old_res = self.monitor._standstill_items(
            'fixture', 'j3w1/fixture', list(self.orca.objectives), logs_dict,
            (old_items, self.default_ref, dict(old_quiet_commits)), panes, self.lead_db, [], T0, {},
        )
        new_res = self.monitor._standstill_items(
            'fixture', 'j3w1/fixture', list(self.orca.objectives), logs_dict,
            new_github, panes, self.lead_db, [], T0, {},
        )
        self.assertEqual(new_res, old_res)
        self.assertEqual(new_res[1], '')


if __name__ == '__main__':
    unittest.main()
