"""Renovation Slice A (#788): Agents (/agents) and Agent open (/agents/<id>), mocked.

Verifies the carried Agent Map engine moved to kit/browser/ui/static/om-agent-map.js,
the cut-down adapter om-page-agents.js (no browser-side roster merging; wired to #790's
om-work-read.js and om-work-pages.js), server routes (full encoded IDs including / and :,
194-char IDs, D83 deletions), R3 real CommsTailer receiver binding, R4 no-change relayout
skip / drawer focus restore / log-at-arrival, and guarded Chromium proofs.

Named open items carried to v3.2.5 item 10 (lead ruling msg_8b03afbdec01):
- R4 changed-data layout signal/pill survival (pinned engine layout() clears .am3-sig/.am3-pill)
"""
import asyncio
import json
import os
import pathlib
import re
import subprocess
import unittest
from zoneinfo import ZoneInfo
from contextlib import closing, nullcontext
from urllib.parse import quote
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import support  # noqa: F401
from support import ROOT
import test_browser_ui as tbu
import om_core
from om_browser_ui import server, web
from test_browser_ui_layout import chromium_reason

STATIC = ROOT / 'kit/browser/ui/static'
RENOVATION = ROOT / 'kit/browser/ui/pages/renovation'
AGENTS_JS = STATIC / 'om-page-agents.js'
AGENTS_CSS = STATIC / 'om-agents.css'
AGENT_MAP_JS = STATIC / 'om-agent-map.js'
AGENTS_HTML = RENOVATION / 'agents.html'
AGENTS_PROOF = ROOT / 'tests/ui/agents-proof.mjs'
OM_UI_JS = STATIC / 'om-ui.js'
OS_WORKTREES = str(om_core.WORKTREES / 'os')
# Keep the long-id boundary fixed regardless of the length of the configured home.
LONG_AGENT_BASE = f'orca:{OS_WORKTREES}/'.ljust(194 - len(':tab_01:leaf_alpha00001'), 'a') + ':tab_01:'

BANNED_SINKS = ('innerHTML', 'outerHTML', 'insertAdjacentHTML', 'createContextualFragment', 'DOMParser', 'document.write')


def agents_comms_samples():
    from om_work import live_feed
    from test_om_comms import _make_orca_db

    with closing(_make_orca_db()) as conn:
        for suffix in ('old', 'new'):
            conn.execute('INSERT INTO runs(id, objective, coordinator_handle) VALUES (?, ?, ?)',
                         (f'run_{suffix}', suffix, 'term_coord'))
        # Reused worker handle across runs (`term_w_shared`) plus distinct worker handles (`term_w_old`, `term_w_new`, `term_w_gone`).
        for suffix, run, worker, presence in (
            ('old', 'run_old', 'term_w_old', 'working'),
            ('new', 'run_new', 'term_w_new', 'working'),
            ('gone', 'run_new', 'term_w_gone', 'gone'),
            ('shared_old', 'run_old', 'term_w_shared', 'working'),
            ('shared_new', 'run_new', 'term_w_shared', 'working'),
        ):
            task, dispatch = f't_{suffix}', f'ctx_{suffix}'
            conn.execute('INSERT INTO tasks(id, run_id, task_title, spec) VALUES (?, ?, ?, ?)',
                         (task, run, suffix, 'Role: Builder'))
            conn.execute(
                "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                "VALUES (?, ?, ?, 'dispatched', 'term_coord', ?, '2026-12-03T08:10:00Z')",
                (dispatch, run, task, worker),
            )
            conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle) VALUES (?, 'ready', ?)",
                         (dispatch, worker))
            conn.execute('INSERT INTO worker_presence(dispatch_id, presence) VALUES (?, ?)', (dispatch, presence))
        messages = (
            ('run_old', 'STALE_OLD_RUN_DONE', 'worker_done', {'outcome': 'succeeded'}),
            ('run_new', 'LIVE_NEW_RUN_DONE', 'worker_done', {'outcome': 'succeeded'}),
            ('run_new', 'DECISION_QUESTION', 'question', {}),
            ('run_new', 'QUOTA_ESCALATION', 'escalation', {}),
        )
        for index, (run, subject, kind, payload) in enumerate(messages):
            suffix = run.removeprefix('run_')
            msg = f'msg_agents_{index}'
            conn.execute(
                "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, payload, created_at) "
                "VALUES (?, ?, ?, 'term_coord', ?, ?, ?, ?)",
                (msg, run, f'term_w_{suffix}', subject, kind, json.dumps(payload), f'2026-12-03T08:{16 + index}:00Z'),
            )
            conn.execute('INSERT INTO message_dispatch_provenance(message_id, dispatch_id, task_id) VALUES (?, ?, ?)',
                         (msg, f'ctx_{suffix}', f't_{suffix}'))
        conn.execute(
            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, created_at) "
            "VALUES ('msg_agents_gone', 'run_new', 'term_coord', 'term_w_gone', 'GONE_RECEIVER', 'dispatch', '2026-12-03T08:20:00Z')",
        )
        conn.execute(
            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, created_at) "
            "VALUES ('msg_shared_old', 'run_old', 'term_coord', 'term_w_shared', 'OLD_RUN_SHARED_WORKER', 'dispatch', '2026-12-03T08:21:00Z')",
        )
        conn.execute(
            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, created_at) "
            "VALUES ('msg_shared_new', 'run_new', 'term_coord', 'term_w_shared', 'NEW_RUN_SHARED_WORKER', 'dispatch', '2026-12-03T08:22:00Z')",
        )
        resolver = live_feed.NodeResolver([
            {'role': 'director', 'terminal': 'term_dir'},
            {'role': 'lead', 'project': 'os', 'terminal': 'term_lead'},
        ])
        events = live_feed.CommsTailer(None, conn=conn, resolver=resolver).poll()
        return {event['summary']: event for event in events if event.get('summary')}


def run_agents_node(test: unittest.TestCase, body: str, *, timeout: int = 20) -> dict | None:
    """Load om-ui.js, om-agent-map.js, and ES module om-page-agents.js in Node and execute body."""
    harness = f"""
import assert from 'node:assert/strict';
import {{ readFileSync }} from 'node:fs';
import vm from 'node:vm';

globalThis.window = globalThis;
globalThis.document = {{
  querySelector: s => s === 'meta[name="om-deployment"]' ? {{ content: '{{"timeZone":"Asia/Shanghai"}}' }} : null,
  getElementById: () => null,
  documentElement: {{ dataset: {{}} }},
  addEventListener: () => {{}},
}};
globalThis.matchMedia = () => ({{ matches: false, addEventListener() {{}}, removeEventListener() {{}} }});
vm.runInThisContext(readFileSync({json.dumps(str(OM_UI_JS))}, 'utf8'), {{ filename: 'om-ui.js' }});
vm.runInThisContext(readFileSync({json.dumps(str(AGENT_MAP_JS))}, 'utf8'), {{ filename: 'om-agent-map.js' }});
const CEUI = globalThis.window.CEUI;
const CEAM = globalThis.window.CEAM;
const CEAgentsMod = await import({json.dumps(AGENTS_JS.as_uri())});
const CEAgents = globalThis.CEAgents || CEAgentsMod;
{body}
"""
    proc = subprocess.run(
        ['node', '--input-type=module', '-'],
        input=harness, cwd=ROOT, text=True, capture_output=True, timeout=timeout,
    )
    test.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
    out = proc.stdout.strip()
    if out:
        last = out.splitlines()[-1]
        if last.startswith('{') or last.startswith('['):
            return json.loads(last)
    return None


ANALYST_HELPER_TITLE = 'Helper: Security review of the protocol'


def analyst_helper_page(now):
    from om_work import board
    from test_om_board import worker_inventory, worker_tree

    runtime, run, task, dispatch = 'runtime', 'run_analyst', 'task_fixture', 'ctx_fixture'
    director = 'role:programme/director'
    analyst = {'handle': 'term_analyst', 'incarnationId': 'parent-inc', 'tabId': 'tab', 'leafId': 'analyst',
               'worktreePath': f'{OS_WORKTREES}/research', 'branch': 'orca/research',
               'worktreeId': 'child-wt', 'ptyId': 'parent-pty', 'agentIdentity': 'claude', 'executionHostId': 'local',
               'connected': True, 'orphaned': False}
    worker = dict(analyst, handle='term_worker', incarnationId='worker-inc', ptyId='worker-pty', leafId='helper',
                  agentIdentity='codex')
    parent, child = map(board._terminal_node, (analyst, worker))
    resource = {'id': 'resource', 'ownerDispatchId': dispatch, 'ownershipState': 'owned',
                'releaseState': 'not_requested', 'terminalHandle': worker['handle'], 'worktreeId': 'child-wt',
                'endpointId': runtime, 'endpointIncarnation': 'worker-pty:worker-inc'}
    route = {'agent': 'codex', 'model': 'gpt-6.2-astra', 'effort': 'high'}
    detail = {'terminal': worker, 'observation': {'exactWorker': True, 'status': 'live'}, 'terminalResource': resource,
              'dispatch': {'id': dispatch, 'runId': run, 'taskId': task, 'assigneeHandle': worker['handle'],
                           'processIncarnation': 'worker-pty:worker-inc', 'assigneePaneKey': 'tab:helper',
                           'dispatchedAt': board._iso(now - 75), 'status': 'dispatched'},
              'worker': {'dispatchId': dispatch, 'agentTerminalHandle': worker['handle'], 'worktreeId': 'child-wt',
                         'runtimeEpoch': runtime, 'startOptions': {'agent': 'codex', 'launch': {'effective': route}}},
              'projection': {'stage': {'activity': 'working'}, 'liveness': {'verdict': 'live'}}}
    reply = {'ok': True, '_meta': {'runtimeId': runtime}, 'result': detail}
    # Supply the exact worker-show result at the source boundary for the Analyst child.
    read = SimpleNamespace(agent_analyst_workers=Mock(
        return_value=[(parent, analyst, run, task, dispatch, ANALYST_HELPER_TITLE, reply)],
    ))
    tree = dict(worker_tree(worker), worktreeInstanceId='current-generation')
    data = {'orca': worker_inventory(runtime, [tree])}
    inventory = board._helper_inventory(data, board._local_worktree_paths(data, runtime))

    def verify(_node, _key, result, terminal):
        return board._verified_helper_route(
            inventory, worker, result, anchor=(terminal['worktreePath'], terminal['branch']), anchor_terminal=terminal,
        )

    facts = {parent: {'assigned_role': 'analyst', 'analyst_parent': director, 'topic': 'Research', 'run': run},
             child: {'last_output_at': now - 2, 'output_observed_at': now}}
    board._analyst_worker_facts(read, {parent: analyst, child: worker}, {worker['handle']: (child, worker)},
                                facts, runtime, now, {}, route_for=verify)
    visible = board._agents(data, set())
    board._apply_agent_facts(visible, facts)
    build = {'records_at': board._iso(now), 'at': board._iso(now), 'stale': False}
    return board.page({'agents': [{'id': director}, {'id': parent, 'agent': 'claude', **facts[parent]}, *visible],
                       'build': [build]}), child


def analyst_helper_comms(conn):
    from om_work import live_feed

    conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_analyst', 'Research', 'term_analyst')")
    conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('task_fixture', 'run_analyst', ?, '')",
                 (ANALYST_HELPER_TITLE,))
    conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                 "VALUES ('ctx_fixture', 'run_analyst', 'task_fixture', 'dispatched', 'term_analyst', 'term_worker', "
                 "'2026-12-03T08:10:00Z')")
    conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle) "
                 "VALUES ('ctx_fixture', 'ready', 'term_worker')")
    conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_fixture', 'working')")
    conn.executemany("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, created_at) "
                     "VALUES (?, 'run_analyst', ?, ?, ?, 'dispatch', '2026-12-03T08:17:00Z')", [
        ('msg_probe_late', 'term_analyst', 'term_worker', 'LATE_PROBE_DISPATCH'),
        ('msg_probe_flight', 'term_dir', 'term_worker', 'PROBE_IN_FLIGHT'),
        ('msg_probe_no_handle', 'term_analyst', '', 'PROBE_WITHOUT_HANDLE'),
    ])
    resolver = live_feed.NodeResolver([{'role': 'director', 'terminal': 'term_dir'}])
    working = live_feed.live_roster(conn, resolver)
    events = {ev['summary']: ev for ev in live_feed.CommsTailer(None, conn=conn, resolver=resolver).poll()}
    conn.execute("UPDATE worker_presence SET presence = 'gone' WHERE dispatch_id = 'ctx_fixture'")
    gone = live_feed.live_roster(conn, resolver)
    return working, gone, events


class AgentsSourceTests(unittest.TestCase):
    def test_comms_tailer_preserves_exact_run_on_a_reused_coordinator_handle(self):
        by_msg = agents_comms_samples()
        self.assertEqual(by_msg['STALE_OLD_RUN_DONE']['to']['id'], 'coordinator:run_old')
        self.assertEqual(by_msg['LIVE_NEW_RUN_DONE']['to']['id'], 'coordinator:run_new')
        self.assertEqual(by_msg['GONE_RECEIVER']['to']['id'], 'builder:ctx_gone')
        self.assertEqual(by_msg['OLD_RUN_SHARED_WORKER']['to']['id'], 'builder:ctx_shared_old')
        self.assertEqual(by_msg['NEW_RUN_SHARED_WORKER']['to']['id'], 'builder:ctx_shared_new')

    def test_om_agents_and_om_agents_css_respect_security_and_sink_boundaries(self):
        js = AGENTS_JS.read_text(encoding='utf-8')
        css = AGENTS_CSS.read_text(encoding='utf-8')
        html_frag = AGENTS_HTML.read_text(encoding='utf-8')
        engine = AGENT_MAP_JS.read_text(encoding='utf-8')

        for path, text in ((AGENTS_JS, js), (AGENT_MAP_JS, engine), (AGENTS_HTML, html_frag)):
            for api in BANNED_SINKS:
                self.assertEqual(text.count(api), 0, f'{path.name} must not use {api}')

        self.assertNotRegex(html_frag, r'<style\b|\sstyle=|<script\b')
        self.assertIn('data-om-mount="agents-page"', html_frag)
        self.assertIn('data-om-bar-owner', html_frag)

        # R6: wired to #790 shared modules, no Previews read, no write-only byDispatch, no roster merging.
        self.assertIn("from './om-work-read.js'", js)
        self.assertIn("from './om-work-pages.js'", js)
        self.assertIn('createWorkReader', js)
        self.assertIn('extractBoardWorkState', js)
        self.assertIn('patchWorkTabsInPlace', js)
        self.assertNotIn('bindWorkTabNav', js)
        self.assertIn('syncWorkTopBar', js)
        self.assertNotIn('/api/previews', js)
        self.assertNotIn('isCompleteLiveRoster', js)
        self.assertNotIn('rosterOnly', js)
        self.assertNotIn('om-site.js', js)
        self.assertIn("window.CESite.mount('agents-page', mountAgents)", js)
        css_no_comments = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
        self.assertNotRegex(css_no_comments, r'#[0-9a-fA-F]{3,8}\b|rgb\(|rgba\(')

    def test_shared_working_count_predicate_is_imported_by_dashboard_and_work_pages(self):
        pages_src = (STATIC / 'om-work-pages.js').read_text(encoding='utf-8')
        dash_src = (STATIC / 'om-dashboard.js').read_text(encoding='utf-8')
        self.assertIn('export function isCountedWorkingAgent(row)', pages_src)
        self.assertIn('export function countWorkingAgents(rows)', pages_src)
        self.assertIn('countWorkingAgents(rawAgents)', pages_src)
        self.assertRegex(dash_src, r"import \{ countWorkingAgents\b[^}]*\} from '\./om-work-pages\.js';")
        self.assertIn('countWorkingAgents(rawAgents)', dash_src)
        self.assertNotIn("a => a.status === 'working'", pages_src)
        self.assertNotIn("a => a.status === 'working'", dash_src)
        script = f"""
import assert from 'node:assert/strict';
import {{ pathToFileURL }} from 'node:url';
import {json.dumps((ROOT / "tests/ui/page-deployment.mjs").as_uri())};
const {{ isCountedWorkingAgent, countWorkingAgents, extractBoardWorkState }} = await import(pathToFileURL({json.dumps(str((STATIC / 'om-work-pages.js').resolve()))}).href);
const cases = [
  [{{ node: 'role:programme/director', role: 'director', status: 'working' }}, true, 'Director counted'],
  [{{ node: 'director', status: 'working' }}, true, 'director id counted'],
  [{{ node: 'role:os/lead', role: 'lead', status: 'working' }}, true, 'lead counted'],
  [{{ node: 'orca:w1', role: 'builder', status: 'working', job: false }}, true, 'builder counted'],
  [{{ node: 'orca:w2', status: 'working' }}, true, 'working row with no role counted'],
  [{{ node: 'orca:w3', status: 'working', job: true }}, true, 'typed working job counted'],
  [{{ node: 'orca:silent1', role: 'builder', status: 'silent' }}, true, 'silent-working row counted'],
  [{{ node: 'orca:w4', role: 'builder', status: 'unknown' }}, false, 'unknown status excluded'],
  [{{ node: 'orca:w5', role: 'builder', status: 'done' }}, false, 'done excluded'],
  [{{ node: 'orca:w5b', role: 'builder', status: 'finished' }}, false, 'finished excluded'],
  [{{ node: 'orca:w6', role: 'builder', status: 'finishing' }}, false, 'non-exact working status excluded'],
  [{{ node: 'orca:w7', role: 'builder', status: 'idle' }}, false, 'idle excluded'],
  [{{ node: 'role:concierge', role: 'concierge', status: 'working' }}, false, 'concierge excluded'],
];
for (const [row, want, msg] of cases) assert.equal(isCountedWorkingAgent(row), want, msg);
assert.equal(countWorkingAgents(cases.map(c => c[0])), 7);
const ws = extractBoardWorkState({{ board: {{ agents: cases.map(c => c[0]), work: [], steps: [], build: [{{ stale: false }}] }} }}, null, Date.now());
assert.equal(ws.workingAgents, 7);
assert.equal(ws.tabs.agents, '7');
"""
        proc = subprocess.run(['node', '--input-type=module', '-'], input=script, text=True, capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_live_workers_keep_their_roles_when_the_parent_is_unknown(self):
        """Exact Pod placement for >8 workers and #971 display-only fallback for independently live orphans."""
        from om_work import board, live_feed
        from test_om_comms import _make_orca_db

        def _opts(agent, model, effort):
            # Real Orca worker-start NEVER writes start_options['profile'].
            return json.dumps({'agent': agent, 'launch': {'effective': {'agent': agent, 'model': model, 'effort': effort}}})

        def _pod_spec(obj, aid, role, body, *, profile=None):
            pad = body + ' ' + ('Representative long Pod specification text beyond 400 chars. ' * 10)
            lines = [
                f'# Assignment {obj} {aid} ({role})',
                'Pod request: 320cb273-c479-5950-9573-d2df05a5f4e9',
                '', pad, '', '## Boundaries', '',
                '- Base commit: c8682ef8b319b9ae71b286be33177d590c396133',
            ]
            if profile:
                lines.append(f'- Profile: {profile} (mcp: off)')
            lines += [
                '- Browser scope: none',
                '- Change only: kit/lib/om_work/board.py' if role == 'implement'
                else ('- Review commit c8682ef8b319b9ae71b286be33177d590c396133, these paths: kit/lib/om_work/board.py'
                      if role == 'review' else '- Read only. Change nothing.'),
                "- Leave this terminal's name as it is.",
                '', '## Result', '',
                'Finish through Orca as its instructions say. End with JSON.',
                '', '{"outcome": "succeeded", "commit": null, "checks": [], "summary": "done"}',
            ]
            return '\n'.join(lines) + '\n'

        with closing(_make_orca_db()) as conn:
            conn.execute('ALTER TABLE dispatch_contexts ADD COLUMN origin_ref TEXT')
            conn.executemany(
                "INSERT INTO runs(id, objective, coordinator_handle) VALUES (?, ?, ?)",
                [
                    ('run_dir', 'Director', 'term_dir'),
                    ('run_c1', 'Issue 861', 'term_c1'),
                    ('run_c2', 'Pod 42', 'term_c2'),
                ],
            )
            conn.executemany(
                "INSERT INTO run_coordinator_handles(run_id, terminal_handle) VALUES (?, ?)",
                [('run_c2', 'term_c2_old'), ('run_c2', 'term_c2')],
            )
            workers = [
                ('ctx_b1', 'run_c1', 'term_c1', 'term_b1', '[issue-861:a1] Roster merge',
                 _pod_spec('issue-861', 'a1', 'implement', 'Role: Analyst\nBuild roster merge', profile='build-deep'),
                 _opts('antigravity', 'gemini-4-neon-high', ''), 'working'),
                ('ctx_r1', 'run_c1', 'term_c1', 'term_r1', '[issue-861:a2] Parity audit',
                 _pod_spec('issue-861', 'a2', 'review', 'Design tokens review', profile='review-deep'),
                 _opts('codex', 'gpt-6.2-sol', 'high'), 'working'),
                ('ctx_s1', 'run_c1', 'term_c1', 'term_s1', '[issue-861:a3] Check live endpoints',
                 _pod_spec('issue-861', 'a3', 'investigate', 'Probe endpoints', profile=None),
                 _opts('antigravity', 'claude-sonnet-5-5-high', ''), 'working'),
                ('ctx_d1', 'run_c1', 'term_c1', 'term_d1', '[issue-861:a4] Card spacing',
                 _pod_spec('issue-861', 'a4', 'implement', 'Design card spacing', profile='ui-design'),
                 _opts('claude', 'claude-opus-5-5', 'high'), 'working'),
                ('ctx_b2', 'run_c1', 'term_c1', 'term_b2', '[issue-861:a5] Dedupe rows',
                 _pod_spec('issue-861', 'a5', 'implement', 'Dedupe rows', profile='build-fast'),
                 _opts('antigravity', 'gemini-4-neon-medium', ''), 'working'),
                ('ctx_s2', 'run_c1', 'term_c1', 'term_s2', '[issue-861:a6] Trace comms',
                 _pod_spec('issue-861', 'a6', 'investigate', 'Trace comms', profile='scout-deep'),
                 _opts('antigravity', 'claude-opus-5-5-medium', ''), 'working'),
                # Workers under run_c2 dispatched by replaced coordinator 'term_c2_old' rebind to 'term_c2'.
                ('ctx_b3', 'run_c2', 'term_c2_old', 'term_b3', '[pod-42:a1] Route guard',
                 _pod_spec('pod-42', 'a1', 'implement', 'Route guard', profile='build-deep'),
                 _opts('codex', 'gpt-6.2-sol', 'high'), 'working'),
                ('ctx_r2', 'run_c2', 'term_c2_old', 'term_r2', '[pod-42:a2] Guard check',
                 _pod_spec('pod-42', 'a2', 'review', 'Guard check', profile='review-fast'),
                 _opts('codex', 'gpt-6.1-terra', 'high'), 'resting'),
                ('ctx_s3', 'run_c2', 'term_c2_old', 'term_s3', '[pod-42:a3] Profile inspect',
                 _pod_spec('pod-42', 'a3', 'investigate', 'Profile inspect', profile=None),
                 _opts('antigravity', 'gemini-4-neon-low', ''), 'working'),
                ('ctx_d2', 'run_c2', 'term_c2_old', 'term_d2', '[pod-42:a4] Drawer polish',
                 _pod_spec('pod-42', 'a4', 'implement', 'Drawer polish', profile='ui-design'),
                 _opts('claude', 'claude-opus-5-5', 'high'), 'working'),
            ]
            for cid, run, ch, wh, title, spec, opts_json, pres in workers:
                conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status, created_by_terminal_handle) VALUES (?, ?, ?, ?, 'dispatched', ?)",
                             ('t_' + cid, run, title, spec, ch))
                conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) VALUES (?, ?, ?, 'dispatched', ?, ?, '2026-12-06T03:38:00Z')",
                             (cid, run, 't_' + cid, ch, wh))
                conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES (?, 'ready', ?, ?)",
                             (cid, wh, opts_json))
                conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES (?, ?)", (cid, pres))
            # Standalone Director scout + excluded native bot-item dispatch on run_c1
            conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status, created_by_terminal_handle) VALUES ('t_sc_dir', 'run_dir', 'Scout · Edge probe', 'Role: Scout', 'dispatched', 'term_dir')")
            conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) VALUES ('ctx_sc_dir', 'run_dir', 't_sc_dir', 'dispatched', 'term_dir', 'term_sc_dir', '2026-12-06T03:39:00Z')")
            conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES ('ctx_sc_dir', 'ready', 'term_sc_dir', ?)",
                         (_opts('codex', 'gpt-6.1-terra', 'low'),))
            conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_sc_dir', 'working')")
            conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status, created_by_terminal_handle) VALUES ('t_nat', 'run_c1', '[issue-861:a90] Native item', ?, 'dispatched', 'term_c1')",
                         (_pod_spec('issue-861', 'a90', 'implement', 'Native', profile='build-deep'),))
            conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, origin_ref, created_at) VALUES ('ctx_nat', 'run_c1', 't_nat', 'dispatched', 'term_c1', 'term_nat', 'bot-item:n1', '2026-12-06T03:39:00Z')")
            conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES ('ctx_nat', 'starting', 'term_nat', ?)",
                         (_opts('codex', 'gpt-6.2-sol', 'high'),))

            resolver = live_feed.NodeResolver([{'role': 'director', 'terminal': 'term_dir'}])
            tailer = live_feed.CommsTailer(None, conn=conn, resolver=resolver)
            roster_agents = tailer.roster()

        base_agents = [
            {'node': 'role:programme/director', 'id': 'role:programme/director', 'role': 'director',
             'title': 'Director', 'status': 'working', 'handle': 'term_dir', 'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'},
            {'node': 'role:os/lead', 'id': 'role:os/lead', 'role': 'lead',
             'project': 'os', 'title': 'os', 'status': 'working', 'handle': 'term_ld1',
             'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'},
            {'node': 'role:pod/lead', 'id': 'role:pod/lead', 'role': 'lead',
             'project': 'pod', 'title': 'pod', 'status': 'working', 'handle': 'term_ld2',
             'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'},
            {'node': 'orca:os:c1:l1', 'id': 'orca:os:c1:l1', 'role': 'coordinator',
             'project': 'os', 'lead': 'role:os/lead', 'parent': 'role:os/lead',
             'issue': 'os#861', 'issue_title': 'Agents workers', 'run': 'run_c1', 'handle': 'term_c1',
             'status': 'working', 'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium', 'depth': 2},
            {'node': 'orca:pod:c2:l1', 'id': 'orca:pod:c2:l1', 'role': 'coordinator',
             'project': 'pod', 'lead': 'role:pod/lead', 'parent': 'role:pod/lead',
             'issue': 'pod#42', 'issue_title': 'Pod routing', 'run': 'run_c2', 'handle': 'term_c2',
             'status': 'working', 'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium', 'depth': 2},
            {'node': 'orca-folder:an:main', 'id': 'orca-folder:an:main', 'role': 'analyst',
             'parent': 'role:programme/director', 'topic_title': 'dev-renovation', 'status': 'working', 'handle': 'term_an'},
            {'node': 'orca-folder:an:des', 'id': 'orca-folder:an:des', 'role': 'designer',
             'parent': 'orca-folder:an:main', 'topic_title': 'dev-renovation', 'status': 'working', 'handle': 'term_an_des',
             'source': 'Orca terminal inventory', 'tab_title': 'Designer │ neon/high │ v3.2.6 mockups'},
            # Live rows without a resolved parent and rows that lack independent presence.
            {'node': 'builder:ctx_missing_builder', 'id': 'builder:ctx_missing_builder', 'role': 'builder',
             'parent': 'orca:os:missing-coord:l1', 'project': 'os', 'title': 'Lost builder',
             'status': 'working', 'connected': 'yes', 'handle': 'term_missing_builder'},
            {'node': 'scout:ctx_missing_parent', 'id': 'scout:ctx_missing_parent', 'role': 'scout',
             'parent': 'orca:os:missing-coord:l1', 'project': 'os', 'title': 'Lost scout',
             'status': 'working', 'connected': 'yes', 'handle': 'term_missing_scout'},
            {'node': 'orca-folder-ps:unp:1', 'id': 'orca-folder-ps:unp:1', 'role': 'worker',
             'unparented': True, 'title': 'Unparented worker', 'status': 'working', 'connected': 'yes'},
            *[{'node': f'orca-folder-ps:unp:{index}', 'role': 'worker', 'parent': '', 'parent_id': '',
               'unparented': True, 'title': f'Folder worker {index}', 'status': state, 'connected': 'yes'}
              for index, state in enumerate(('unknown', 'idle', 'working'), start=2)],
            {'node': 'orca:stray:helper:1', 'id': 'orca:stray:helper:1', 'role': 'helper',
             'title': 'Stray generic helper', 'status': 'working'},
            {'node': 'designer:ctx_no_parent', 'id': 'designer:ctx_no_parent', 'role': 'designer',
             'title': 'Orphan designer', 'status': 'working'},
            {'node': 'scout:ctx_gone_parent', 'role': 'scout', 'parent': 'missing',
             'status': 'gone', 'connected': 'yes'},
            {'node': 'scout:ctx_bad_binding', 'role': 'scout', 'parent': 'missing',
             'status': 'working', 'connected': 'yes', 'binding_invalid': True},
            {'node': 'scout:ctx_collision_a', 'role': 'scout', 'parent': 'missing',
             'status': 'working', 'connected': 'yes', 'handle': 'term_collision'},
            {'node': 'scout:ctx_collision_b', 'role': 'scout', 'parent': 'missing',
             'status': 'working', 'connected': 'yes', 'handle': 'term_collision'},
            {'node': 'role:concierge', 'role': 'concierge', 'title': 'OM Hermes', 'status': 'idle'},
        ]
        all_rows = board._merge_pod_worker_tab_rows(base_agents, {'agents': roster_agents})

        run_agents_node(self, f"""
const rows = {json.dumps(all_rows)};
const adapted = CEAgents.adaptBoardToMap({{ tab: {{ agents: rows, build: {{ snapshot_at: '2026-12-06T03:40:00Z', stale: false }} }} }}, {{ CEUI }});
const M = CEAM.amModel(adapted.data);

// 1. Exact coordinator placement for all 10 live Pod workers (>8) across 2 coordinators.
const c1Kids = M.kidsOf.get('orca:os:c1:l1') || [];
const c2Kids = M.kidsOf.get('orca:pod:c2:l1') || [];
assert.deepEqual(new Set(c1Kids), new Set([
  'builder:ctx_b1', 'reviewer:ctx_r1', 'scout:ctx_s1', 'designer:ctx_d1', 'builder:ctx_b2', 'scout:ctx_s2',
]));
assert.deepEqual(new Set(c2Kids), new Set([
  'builder:ctx_b3', 'reviewer:ctx_r2', 'scout:ctx_s3', 'designer:ctx_d2',
]));

// 2. Role mapping, clean individual worker titles (not repeating coordinator issue headline), route, and lane inheritance.
assert.equal(M.byId.get('builder:ctx_b1').role, 'builder');
assert.equal(M.byId.get('builder:ctx_b1').title, 'Roster merge');
assert.equal(M.byId.get('reviewer:ctx_r1').role, 'reviewer');
assert.equal(M.byId.get('reviewer:ctx_r1').title, 'Parity audit');
assert.equal(M.byId.get('scout:ctx_s1').role, 'scout');
assert.equal(M.byId.get('scout:ctx_s1').title, 'Check live endpoints');
assert.equal(M.byId.get('designer:ctx_d1').role, 'designer');
assert.equal(M.byId.get('designer:ctx_d1').title, 'Card spacing');
assert.equal(M.byId.get('builder:ctx_b1').ln, 0);
assert.equal(M.byId.get('scout:ctx_s3').ln, 1);

// 3. Standalone Director scout stays in Scouts; Analyst Designer stays under Analyst.
assert(adapted.data.scouts.some(n => n.id === 'scout:ctx_sc_dir' && !n.parentUnknown));
assert.equal(M.parent.get('orca-folder:an:des'), 'orca-folder:an:main');
assert.equal(M.byId.get('orca-folder:an:des').title, 'v3.2.6 mockups');

// 4. Independently live rows stay visible without granting Comms authority.
for (const id of ['builder:ctx_missing_builder', 'scout:ctx_missing_parent',
  ...[1, 2, 3, 4].map(i => `orca-folder-ps:unp:${{i}}`)]) {{
  assert.equal(M.parent.get(id), 'director');
  assert.equal(M.byId.get(id).parentUnknown, true);
  assert.equal(CEAgents.resolveCommsEndpoint(id, adapted.lookup), null);
  const drawer = CEAgents.buildDrawerMarkup(CEUI, CEAM, M, id, {{ metaMap: adapted.meta }});
  assert(drawer.includes('Reports to</span><div class="am-crumbs">not recorded</div>'));
}}
assert.equal(M.byId.get('role:concierge').title, 'OM Hermes');
assert.equal(M.byId.get('role:concierge').role, 'concierge');
assert.deepEqual(adapted.data.concierge.map(n => n.id), ['role:concierge']);
assert(!adapted.data.scouts.some(n => n.id === 'role:concierge'));
assert.deepEqual(M.zones.find(z => z.key === 'concierge').units.map(u => u.node.id), ['role:concierge']);
assert.match(CEAgents.buildLegendMarkup(CEUI, CEAM, M), /r-concierge[^]*?>OM Hermes/);
assert.equal(CEAgents.resolveCommsEndpoint('role:concierge', adapted.lookup), null);
const stale = CEAgents.adaptBoardToMap({{ tab: {{ agents: rows, build: {{ stale: true }} }} }}, {{ CEUI }});
assert.equal(CEAM.amModel(stale.data).byId.has('scout:ctx_missing_parent'), false);
for (const unplaced of [
  'builder:ctx_nat', 'orca:stray:helper:1', 'designer:ctx_no_parent', 'scout:ctx_gone_parent',
  'scout:ctx_bad_binding', 'scout:ctx_collision_a', 'scout:ctx_collision_b',
]) {{
  assert.equal(M.byId.has(unplaced), false, `${{unplaced}} must not appear on map`);
  assert.equal(CEAgents.resolveCommsEndpoint(unplaced, adapted.lookup), null);
}}

// 5. Drawer labels, crumbs, D92 (no title= attribute), and comms/departure binding for every Pod worker role.
for (const [id, roleWord, disp, run] of [
  ['builder:ctx_b1', 'Builder', 'ctx_b1', 'run_c1'],
  ['reviewer:ctx_r1', 'Reviewer', 'ctx_r1', 'run_c1'],
  ['scout:ctx_s1', 'Scout', 'ctx_s1', 'run_c1'],
  ['designer:ctx_d1', 'Designer', 'ctx_d1', 'run_c1'],
]) {{
  const drawer = CEAgents.buildDrawerMarkup(CEUI, CEAM, M, id, {{
    metaMap: adapted.meta, issueNames: adapted.issueNames, logRows: [], snapshotAt: '11:40',
  }});
  assert.match(drawer, new RegExp(`<span>${{roleWord}}<\\/span>`));
  assert.doesNotMatch(drawer, /\\btitle="/, 'D92: drawer adds no redundant title tooltip');
  const roleKey = id.split(':')[0];
  assert.equal(CEAgents.resolveCommsEndpoint({{ id, role: roleKey, dispatch_id: disp, run_id: run }}, adapted.lookup), id);
  assert.equal(CEAgents.resolveCommsEndpoint({{ id, role: roleKey, dispatch_id: disp, run_id: 'run_wrong' }}, adapted.lookup), null);
}}
const departed = new Set();
assert.deepEqual(
  CEAgents.fenceDepartedReceivers(adapted, {{ agents: [{{ id: 'scout:ctx_s1', role: 'scout', dispatch_id: 'ctx_s1', run_id: 'run_c1', state: 'gone' }}] }}, departed),
  ['scout:ctx_s1'],
);
assert.equal(CEAgents.resolveCommsEndpoint({{ id: 'scout:ctx_s1', role: 'scout', dispatch_id: 'ctx_s1', run_id: 'run_c1' }}, adapted.lookup), null);
""")


class AgentsRouteTests(tbu.Harness):
    async def test_agents_and_agent_open_serve_renovation_template_and_enforce_boundary(self):
        for route in ('/agents', '/agents/wk-750b'):
            with self.subTest(route=route):
                status, headers, body = await self.call('GET', route)
                self.assertEqual(status, 200)
                self.assertEqual(headers['content-type'], ['text/html; charset=utf-8'])
                text = body.decode('utf-8')
                self.assertIn('data-om-mount="agents-page"', text)
                self.assertIn('data-om-bar-owner', text)
                self.assertIn('app/om-agents.css', text)
                self.assertIn('app/om-agent-map.js', text)
                self.assertIn('app/om-page-agents.js', text)
                self.assertNotIn('id="om-board"', text)
                self.assertIn("style-src 'self'", headers['content-security-policy'][0])
                cookie = headers['set-cookie'][0].split(';')[0]
                self.assertEqual((await self.call('POST', route, cookie=cookie))[0], 405)
                for kw in ({'login': None}, {'host': 'other.example.com'},
                           {'headers': (('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Dest', 'image'))}):
                    self.assertEqual((await self.call('GET', route, **kw))[0], 403)
                reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
                try:
                    writer.write(tbu.request_bytes('HEAD', route, cookie=cookie))
                    head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 5)
                    self.assertTrue(head.startswith(b'HTTP/1.1 200'))
                finally:
                    writer.close()

    async def test_encoded_slash_colon_and_long_agent_ids_load_cold_on_real_server(self):
        # R2 (a11.3, a9.6): full board ids containing / and : and 194-char ids load cold with no truncation.
        base = LONG_AGENT_BASE
        id_a = base + 'leaf_alpha00001'
        id_b = base + 'leaf_beta_00002'
        self.assertEqual(len(id_a), 194)
        self.assertEqual(len(id_b), 194)
        self.assertNotEqual(id_a, id_b)
        from om_work.board import _orca_agent_id

        han = _orca_agent_id(f'{OS_WORKTREES}/' + '汉' * 180, 'tab:leaf')
        boundary = '😀' * 340 + 'abcdefgh'
        self.assertEqual(len('/agents/' + quote(boundary, safe='')), 4096)
        for raw_id in ('role:os/lead', f'orca:{OS_WORKTREES}/x:t1:l1',
                       id_a, id_b, han, boundary):
            encoded = '/agents/' + quote(raw_id, safe='')
            with self.subTest(raw_id=raw_id):
                self.assertTrue(server.is_agents_path(encoded))
                status, _headers, body = await self.call('GET', encoded)
                self.assertEqual(status, 200)
                self.assertIn(b'data-om-mount="agents-page"', body)

    async def test_invalid_agent_paths_return_404_and_d83_route_aliases_are_gone(self):
        over = '/agents/' + quote('😀' * 341, safe='')
        self.assertFalse(server.is_agents_path(over))
        self.assertEqual((await self.call('GET', over))[0], 400)
        for bad in (
            '/agents/',
            '/agents/a/b',
            '/agents/.',
            '/agents/..',
            '/agents/%2e',
            '/agents/%2e%2e',
            '/agents/bad%00id',
            '/agents/bad%0aid',
            '/agents/bad%ZZ',
            '/agents/%ED%A0%80',
            '/agents/%F0%9F%98',
            '/agents/' + 'x' * 513,
            '/work/agents',
            '/om/agents',
        ):
            with self.subTest(path=bad):
                status, _headers, _body = await self.call('GET', bad)
                self.assertEqual(status, 404, bad)

    async def test_om_agents_api_remains_reachable_in_om_tab_targets(self):
        self.assertIn('/api/om?view=agents', server.OM_TAB_TARGETS)
        self.assertEqual(server.OM_TAB_TARGETS['/api/om?view=agents'], 'agents')

class AgentsAdapterTests(unittest.TestCase):
    def test_drawer_never_shows_an_advisor(self):
        run_agents_node(self, r"""
const seat = { node: 'role:programme/director', role: 'director', status: 'working',
  agent: 'claude', model: 'claude-opus-5-5', advisor: 'claude-fable-5-2' };
function drawer(agent, stale = false) {
  const output = CEAgents.adaptBoardToMap({ agents: [agent], build: { stale } }, { CEUI });
  return CEAgents.buildDrawerMarkup(CEUI, CEAM, CEAM.amModel(output.data), 'director', {
    metaMap: output.meta, issueNames: output.issueNames, logRows: [],
  });
}
assert.match(drawer(seat), /<dt>Route<\/dt>/);
assert.doesNotMatch(drawer(seat), /advisor/i);
assert.doesNotMatch(drawer({ ...seat, advisor: null }), /advisor/i);
assert.doesNotMatch(drawer(seat, true), /<dt>Advisor<\/dt>/);
assert.doesNotMatch(drawer({ ...seat, advisor: '<b>forged</b>' }), /<dt>Advisor<\/dt>/);
assert.doesNotMatch(drawer({ ...seat, agent: 'codex' }), /<dt>Advisor<\/dt>/);
""")

    def test_drawer_uses_fresh_routability_for_the_displayed_pool(self):
        run_agents_node(self, r"""
const now = 1796285880;
const agent = {
  node: 'role:programme/director', role: 'director', status: 'working',
  agent: 'antigravity', model: 'gemini-4-neon', pool: 'agy-gemini',
  fb: { reason: 'fallback' }, req: { agent: 'antigravity', model: 'claude-opus-5-5', pool: 'agy-claude' },
};
const gemini = { state: 'routable', fresh_until: now + 15 };
const claude = { state: 'held', fresh_until: now + 30 };
function drawer(pools, { stale = false, observedAt = now, renderAt = now, row = agent } = {}) {
  const output = CEAgents.adaptBoardToMap({
    agents: [row], build: { stale, snapshot_at: now },
    ...(pools ? { pool_routability: { observed_at: observedAt, pools } } : {}),
  }, { CEUI });
  return CEAgents.buildDrawerMarkup(CEUI, CEAM, CEAM.amModel(output.data), 'director', {
    metaMap: output.meta, issueNames: output.issueNames, logRows: [], nowMs: renderAt * 1000,
  });
}
const routable = drawer({ 'agy-gemini': gemini, 'agy-claude': claude });
assert.match(routable, /<code>agy-gemini<\/code>.*p-ok.*>routable<.*asked for <code>agy-claude<\/code>/);
assert.match(drawer({ 'agy-gemini': { ...gemini, state: 'held' } }), /<code>agy-gemini<\/code>.*p-warn.*>held</);
for (const html of [
  drawer(null),
  drawer({ 'agy-claude': claude }),
  drawer({ 'agy-gemini': gemini }, { renderAt: now + 15 }),
  drawer({ 'agy-gemini': gemini }, { observedAt: now + 1 }),
  drawer({ 'agy-gemini': gemini }, { stale: true }),
  drawer({ 'agy-gemini': { ...gemini, state: 'probably' } }),
  drawer({ 'agy-gemini': gemini }, { row: { ...agent, agent: 'codex' } }),
]) {
  assert.match(html, /<code>agy-gemini<\/code>.*routability unavailable/);
}
""")

    def test_r2_boundary_validation_lab_topic_title_state_since_and_unknown_states(self):
        run_agents_node(self, r"""
const snapIso = '2026-12-03T16:18:00+08:00';
const payload = {
  agents: [
    { node: 'role:programme/director', role: 'director', status: 'working', agent: 'claude',
      model: 'claude-opus-5-5', effort: 'medium', state_since: '2026-12-03T14:00:00+08:00' },
    { node: 'role:os/lead', role: 'lead', project: 'os', status: 'working',
      agent: 'claude', model: 'claude-opus-5-5', effort: 'medium', last_active: '2026-12-03T16:17:00+08:00' },
    { node: 'orca-folder:wt1:t1:l1', role: 'analyst', parent: 'role:programme/director',
      topic: 'old-slug', topic_title: 'Verified Lab Analyst Title',
      status: 'quiet', agent: 'claude', model: 'claude-opus-5-5', effort: 'high' },
    { node: 'orca-folder:wt1:t2:l2', role: 'designer', parent: 'orca-folder:wt1:t1:l1',
      topic: 'old-slug', topic_title: 'Verified Lab Designer Title',
      status: 'bogus_status_word', agent: 'claude', model: 'claude-opus-5-5', effort: 'high' },
  ],
  work: [],
  build: { snapshot_at: snapIso, stale: false },
};
const out = CEAgents.adaptBoardToMap(payload, { CEUI });
assert.equal(out.data.director.id, 'director');
assert.equal(out.data.director.since, '14:00', 'real transition timestamp preserved');
const lead = out.data.leads.find(n => n.id === 'role:os/lead');
assert.ok(lead, 'lead keeps exact full board id');
assert.equal(lead.since, '', 'R2 a7.5/a9.4: known state without transition timestamp never borrows snapshot or last_active');

const analyst = out.data.analysts.find(n => n.id === 'orca-folder:wt1:t1:l1');
assert.ok(analyst);
assert.equal(analyst.title, 'Verified Lab Analyst Title', 'R2 a11.6: analyst uses verified topic_title');
assert.equal(analyst.st, 'unknown', 'Lab quiet state is unknown, never idle');
assert.equal(analyst.words || '', '', 'unknown lab seat draws state not reported');
assert.equal(analyst.since, '16:18', 'unknown seat uses snapshot read time for last read');

const designer = analyst.kids.find(n => n.id === 'orca-folder:wt1:t2:l2');
assert.ok(designer);
assert.equal(designer.title, 'Verified Lab Designer Title', 'R2 a11.6: designer uses verified topic_title');
assert.equal(designer.st, 'unknown', 'unrecognized state never collapses to idle');
assert.equal(designer.words, 'state not recognised');

const drawerHtml = CEAgents.buildDrawerMarkup(CEUI, CEAM, CEAM.amModel(out.data), designer.id, {
  metaMap: out.meta, issueNames: out.issueNames, logRows: [], snapshotAt: out.snapshotAt,
});
assert.match(drawerHtml, /Verified Lab Designer Title/);
""")

    def test_state_since_validation_tooltip_and_drawer_never_conflate_created_at_or_output(self):
        run_agents_node(self, r"""
const snapIso = '2026-12-03T16:18:00+08:00';
const payload = {
  agents: [
    { node: 'role:programme/director', role: 'director', status: 'working', agent: 'claude',
      model: 'claude-opus-5-5', effort: 'medium', state_since: '2026-12-03T14:00:00+08:00',
      since: '2026-12-03T09:00:00+08:00' },
    { node: 'role:os/lead', role: 'lead', project: 'os', status: 'working',
      agent: 'claude', model: 'claude-opus-5-5', effort: 'medium',
      since: '2026-12-03T10:00:00+08:00',
      status_since: '2026-12-03T11:00:00+08:00',
      status_source: 'reported',
      reported_status: { state: 'working', at: '2026-12-03T12:00:00+08:00' },
      last_active: '2026-12-03T16:17:00+08:00' },
    { node: 'role:pod/lead', role: 'lead', project: 'pod', status: 'gone',
      agent: 'claude', model: 'claude-opus-5-5', effort: 'medium',
      state_since: '2026-12-03T15:00:00+08:00',
      seat_absence: { absent: true, recorded_state: 'running',
        observed_at: '2026-12-03T16:15:00+08:00', fresh_until: '2026-12-03T16:25:00+08:00' } },
    { node: 'builder:ctx_future', role: 'builder', parent: 'role:os/lead', project: 'os',
      status: 'working', agent: 'codex', model: 'gpt-6.2-sol', effort: 'medium',
      state_since: '2026-12-03T16:30:00+08:00' },
    { node: 'builder:ctx_silent', role: 'builder', parent: 'role:os/lead', project: 'os',
      status: 'silent', status_source: 'output-age', last_output_minutes: 12,
      agent: 'codex', model: 'gpt-6.2-sol', effort: 'medium',
      state_since: '2026-12-03T15:40:00+08:00' },
    { node: 'analyst:plan-override', role: 'analyst', parent: 'director', project: 'os',
      status: 'working', analyst_state: 'waiting-on-j3w1',
      agent: 'claude', model: 'claude-opus-5-5', effort: 'high',
      state_since: '2026-12-03T14:00:00+08:00' },
    { node: 'builder:ctx_done_agree', role: 'builder', parent: 'role:os/lead', project: 'os',
      status: 'finished', agent: 'codex', model: 'gpt-6.2-sol', effort: 'medium',
      state_since: '2026-12-03T15:10:00+08:00' },
    { node: 'builder:ctx_done_idle', role: 'builder', parent: 'role:os/lead', project: 'os',
      status: 'idle', agent: 'codex', model: 'gpt-6.2-sol', effort: 'medium' },
  ],
  work: [],
  build: { snapshot_at: snapIso, stale: false },
};
const out = CEAgents.adaptBoardToMap(payload, { CEUI });
const M = CEAM.amModel(out.data);

assert.equal(M.byId.get('director').since, '14:00', 'validated state_since wins over since');
assert.equal(M.byId.get('role:os/lead').since, '', 'never borrows since, status_since, reported_status.at, or last_active');
assert.equal(M.byId.get('role:pod/lead').since, '', 'seat_absence override omits state_since');
assert.equal(M.byId.get('builder:ctx_future').since, '', 'future state_since rejected');
assert.equal(M.byId.get('builder:ctx_silent').since, '15:40', 'silent working preserves state_since');
assert.equal(M.byId.get('builder:ctx_silent').lastOut, '', 'lastOut never falls back to state_since');
assert.equal(M.byId.get('analyst:plan-override').st, 'you', 'PLAN.md override drives effective browser state');
assert.equal(M.byId.get('analyst:plan-override').since, '', 'PLAN.md override omits underlying state_since');
assert.equal(M.byId.get('builder:ctx_done_agree').st, 'finished', 'agreeing finished state maps to finished');
assert.equal(M.byId.get('builder:ctx_done_agree').since, '15:10', 'agreeing finished state keeps state_since');
assert.equal(M.byId.get('builder:ctx_done_idle').st, 'idle', 'TAB_STATUS idle state stays idle');
assert.equal(M.byId.get('builder:ctx_done_idle').since, '', 'omitted done state_since leaves idle since empty');
assert.equal(CEAgents.validateStateSince('2026-02-30T10:00:00Z'), '', 'impossible calendar date rejected');

// Drawer includes `since 14:00` when validated and omits `since` when absent.
const dirDrawer = CEAgents.buildDrawerMarkup(CEUI, CEAM, M, 'director', {
  metaMap: out.meta, issueNames: out.issueNames, logRows: [], snapshotAt: out.snapshotAt,
});
assert.match(dirDrawer, /<span>since 14:00<\/span>/);
const leadDrawer = CEAgents.buildDrawerMarkup(CEUI, CEAM, M, 'role:os/lead', {
  metaMap: out.meta, issueNames: out.issueNames, logRows: [], snapshotAt: out.snapshotAt,
});
assert.doesNotMatch(leadDrawer, /<span>since /);

// Tooltip cleaner strips dangling `since ` when absent and preserves real `since 14:00`.
assert.equal(
  CEAgents.cleanEmptySinceTip('os · Lead · working since  · claude-opus-5-5 · med', 'since'),
  'os · Lead · working · claude-opus-5-5 · med',
);
assert.equal(
  CEAgents.cleanEmptySinceTip('os · Lead · working since ', 'since'),
  'os · Lead · working',
);
assert.equal(
  CEAgents.cleanEmptySinceTip('os · Lead · working since . 2 agents folded', 'since'),
  'os · Lead · working. 2 agents folded',
);
assert.equal(
  CEAgents.cleanEmptySinceTip('Director · Director · working since 14:00 · claude-opus-5-5 · med', 'since'),
  'Director · Director · working since 14:00 · claude-opus-5-5 · med',
);

// Stale snapshot ignores state_since and falls back to unknown/last read.
const staleOut = CEAgents.adaptBoardToMap({
  ...payload,
  build: { snapshot_at: snapIso, stale: true },
}, { CEUI });
assert.equal(staleOut.data.director.st, 'unknown');
assert.equal(staleOut.data.director.since, '16:18');
""")

    def test_r2_full_194_char_ids_and_encoded_slash_colon_roundtrip(self):
        run_agents_node(self, f'const base = {json.dumps(LONG_AGENT_BASE)};\n' + r"""
const idA = base + 'leaf_alpha00001';
const idB = base + 'leaf_beta_00002';
assert.equal(idA.length, 194);
assert.equal(idB.length, 194);
const payload = {
  agents: [
    { node: 'role:programme/director', role: 'director', status: 'working' },
    { node: 'role:os/lead', role: 'lead', project: 'os', status: 'working' },
    { node: idA, role: 'builder', parent: 'role:os/lead', project: 'os', status: 'working', title: 'Alpha leaf' },
    { node: idB, role: 'reviewer', parent: 'role:os/lead', project: 'os', status: 'working', title: 'Beta leaf' },
  ],
  build: { snapshot_at: '2026-12-03T16:18:00+08:00', stale: false },
};
const out = CEAgents.adaptBoardToMap(payload, { CEUI });
const M = CEAM.amModel(out.data);
assert.ok(M.byId.has(idA) && M.byId.has(idB), 'both 194-char ids present distinctly');
const urlA = CEAgents.agentPathForId(idA, out.meta);
const urlB = CEAgents.agentPathForId(idB, out.meta);
assert.notEqual(urlA, urlB, 'two 194-char ids get two distinct URLs');
assert.equal(CEAgents.parseAgentIdFromPath(urlA), idA);
assert.equal(CEAgents.parseAgentIdFromPath(urlB), idB);
assert.equal(CEAgents.resolveSelectionId(CEAgents.parseAgentIdFromPath(urlA), M, out.lookup), idA);
assert.equal(CEAgents.resolveSelectionId(CEAgents.parseAgentIdFromPath(urlB), M, out.lookup), idB);
const leadUrl = CEAgents.agentPathForId('role:os/lead', out.meta);
assert.equal(leadUrl, '/agents/' + encodeURIComponent('role:os/lead'));
assert.equal(CEAgents.parseAgentIdFromPath(leadUrl), 'role:os/lead');
const limit = '😀'.repeat(340) + 'abcdefgh';
assert.equal(CEAgents.agentPathForId(limit).length, 4096);
assert.equal(CEAgents.parseAgentIdFromPath(CEAgents.agentPathForId(limit)), limit);
for (const bad of [limit + 'x', 'x'.repeat(513), '\ud800', '\udfff']) {
  assert.equal(CEAgents.agentPathForId(bad), null);
}
assert.equal(CEAgents.parseAgentIdFromPath('/agents/%ED%A0%80'), null);
""")

    def test_roster_only_fences_exact_departures_and_rejects_conflicting_identities(self):
        run_agents_node(self, r"""
const lead = { node: 'role:os/lead', role: 'lead', project: 'os', status: 'working' };
const a = 'orca:os:w:t';
const b = 'orca:os:t2:l1';
const rowA = { node: a, role: 'builder', project: 'os', parent: lead.node, status: 'working', silent: 12,
  title: 'Board worker', route_dispatch_id: 'ctx_a' };
const rowB = { node: b, role: 'builder', project: 'os', parent: lead.node, status: 'working', route_dispatch_id: 'ctx_b' };
const payload = { agents: [lead, rowA, rowB] };
const out = CEAgents.adaptBoardToMap(payload, { CEUI });
const before = structuredClone(out.data);
const departed = new Set();
const observe = agents => CEAgents.fenceDepartedReceivers(out, { agents }, departed);

assert.deepEqual(observe([
  { id: a, state: 'resting', title: 'Ignored', model: 'Ignored' },
  { id: 'builder:ctx_missing', state: 'gone' },
  { id: a, dispatch_id: 'ctx_b', state: 'gone' },
  { id: a, node: b, state: 'gone' },
]), []);
assert.deepEqual(observe([{ id: a, state: 'gone' }, { id: 'builder:ctx_a', state: 'working' }]), []);
assert.deepEqual(out.data, before);
assert.equal(CEAgents.resolveCommsEndpoint({ id: a, dispatch_id: 'ctx_b' }, out.lookup), null);
assert.equal(CEAgents.resolveCommsEndpoint({ id: 'orca:missing', dispatch_id: 'ctx_b' }, out.lookup), null);
assert.equal(CEAgents.resolveCommsEndpoint({ id: a, node: b }, out.lookup), null);

const noWorkers = CEAgents.adaptBoardToMap({ agents: [] }, { CEUI });
const invalid = [
  { id: 'term_worker', dispatch_id: 'ctx_a', role: 'builder' },
  { id: 'builder:ctx_a', node: 'builder:ctx_b', dispatch_id: 'ctx_a', role: 'builder' },
  { id: 'builder:ctx_a', dispatch_id: 'ctx_b', role: 'builder' },
  { id: 'reviewer:ctx_a', dispatch_id: 'ctx_a', role: 'builder' },
  { id: ':ctx_a', dispatch_id: 'ctx_a', role: '' },
];
const goneA = CEAgents.adaptBoardToMap({ agents: [lead, { ...rowA, status: 'gone' }, rowB] }, { CEUI });
for (const earlier of [noWorkers, goneA]) {
  const visit = new Set();
  for (const row of invalid) {
    assert.deepEqual(CEAgents.fenceDepartedReceivers(earlier, { agents: [{ ...row, state: 'gone' }] }, visit), []);
    assert.equal(visit.size, 0, `rejected evidence must never be retained: ${JSON.stringify(row)}`);
  }
  assert.deepEqual(CEAgents.fenceDepartedReceivers(out, { agents: [] }, visit), []);
  assert.equal(CEAgents.resolveCommsEndpoint(a, out.lookup), a);
}
assert.equal(CEAgents.resolveCommsEndpoint(invalid[3], out.lookup), null);

assert.deepEqual(observe([{ id: 'builder:ctx_a', state: 'gone' }]), [a]);
assert.equal(departed.size, 1);
assert.deepEqual(observe([{ id: a, state: 'working' }]), []);
assert.equal(CEAgents.resolveCommsEndpoint(a, out.lookup), null);
assert.equal(CEAgents.resolveCommsEndpoint(b, out.lookup), b);
assert.deepEqual(out.data, before);

const duplicate = CEAgents.adaptBoardToMap({ agents: [lead, rowA, { ...rowA, route_dispatch_id: 'ctx_b' }, rowB] }, { CEUI });
assert.equal(duplicate.meta.get(a).dispatch, 'ctx_a', 'deduplication preserves the first row metadata');
assert.equal(CEAgents.resolveCommsEndpoint(a, duplicate.lookup), null);
assert.equal(CEAgents.resolveCommsEndpoint('builder:ctx_a', duplicate.lookup), null);
assert.equal(CEAgents.resolveCommsEndpoint('builder:ctx_b', duplicate.lookup), b);
""")

    def test_delayed_roster_departure_preserves_role_and_run(self):
        run_agents_node(self, r"""
const lead = { node: 'role:os/lead', role: 'lead', project: 'os', status: 'working' };
const a = 'orca:os:w:t';
const row = { node: a, role: 'builder', project: 'os', parent: lead.node, status: 'working', route_dispatch_id: 'ctx_a', run: 'run_a' };
const gone = { id: 'builder:ctx_a', role: 'builder', dispatch_id: 'ctx_a', run_id: 'run_a', state: 'gone' };
const adapt = (...agents) => CEAgents.adaptBoardToMap({ agents: [lead, ...agents] }, { CEUI });
const visit = new Set();
assert.deepEqual(CEAgents.fenceDepartedReceivers(adapt(), { agents: [gone] }, visit), []);
assert.equal(visit.size, 1);
for (const replacement of [
  { ...row, role: 'analyst', run: 'run_b' },
  { ...row, role: 'analyst' },
  { ...row, run: 'run_b' },
]) {
  const later = adapt(replacement);
  const present = new Set();
  for (const board of [later, adapt({ ...replacement, status: 'gone' })]) {
    assert.deepEqual(CEAgents.fenceDepartedReceivers(board, { agents: [gone] }, present), []);
    assert.equal(present.size, 0, 'incompatible evidence must never be retained with a board row');
  }
  assert.deepEqual(CEAgents.fenceDepartedReceivers(later, { agents: [] }, visit), []);
  assert.equal(CEAgents.resolveCommsEndpoint(a, later.lookup), a);
}
assert.deepEqual(CEAgents.fenceDepartedReceivers(adapt(row), { agents: [] }, visit), [a]);
assert.deepEqual(CEAgents.fenceDepartedReceivers(adapt(row), { agents: [gone] }, new Set()), [a]);
""")

    def test_r3_real_comms_tailer_coordinator_run_binding_and_gone_receiver(self):
        by_msg = agents_comms_samples()

        run_agents_node(self, f'const events = {json.dumps(by_msg)};\n' + r"""
const payload = {
  agents: [
    { node: 'role:programme/director', role: 'director', status: 'working', handle: 'term_dir' },
    { node: 'role:os/lead', role: 'lead', project: 'os', status: 'working', handle: 'term_lead' },
    { node: 'orca:os:coord:l1', role: 'coordinator', parent: 'role:os/lead',
      project: 'os', status: 'working', handle: 'term_coord', run: 'run_new', title: 'Replacement coordinator' },
    { node: 'orca:os:w_new:l1', role: 'builder', parent: 'orca:os:coord:l1',
      project: 'os', status: 'working', handle: 'term_w_new', route_dispatch_id: 'ctx_new', title: 'New worker' },
    { node: 'orca:os:w_gone:l1', role: 'builder', parent: 'orca:os:coord:l1',
      project: 'os', status: 'gone', handle: 'term_w_gone', route_dispatch_id: 'ctx_gone', title: 'Gone worker' },
  ],
  build: { snapshot_at: '2026-12-03T16:18:00+08:00', stale: false },
};
const out = CEAgents.adaptBoardToMap(payload, { CEUI });
const oldEv = CEAgents.adaptCommsEvent(events['STALE_OLD_RUN_DONE'], out.lookup);
const newEv = CEAgents.adaptCommsEvent(events['LIVE_NEW_RUN_DONE'], out.lookup);
const qEv = CEAgents.adaptCommsEvent(events['DECISION_QUESTION'], out.lookup);
const escEv = CEAgents.adaptCommsEvent(events['QUOTA_ESCALATION'], out.lookup);
const goneEv = CEAgents.adaptCommsEvent(events['GONE_RECEIVER'], out.lookup);

// R3 (a11.2): coordinator:run_old NEVER lands on replacement coordinator run_new despite identical term_coord handle!
assert.equal(oldEv.toId, null, 'stale coordinator:run_old must not bind to replacement coordinator');
// R3 (a9.3): coordinator:run_new binds cleanly to replacement coordinator.
assert.equal(newEv.toId, 'orca:os:coord:l1');
assert.equal(newEv.fromId, 'orca:os:w_new:l1');
// R2 (a7.4): escalation, question, and worker_done stay distinct.
assert.equal(newEv.kind, 'worker_done');
assert.equal(qEv.kind, 'question');
assert.equal(escEv.kind, 'escalation');
// R3 (a9.2): gone receiver and handle-only endpoint never resolve.
assert.equal(goneEv.toId, null);
assert.equal(CEAgents.resolveCommsEndpoint({ handle: 'term_coord' }, out.lookup), null);
""")

    def test_c30_seat_absence_window_x2_marks_and_single_escape(self):
        run_agents_node(self, r"""
const nowIso = '2026-12-03T16:18:00+08:00';
const payload = {
  agents: [
    { node: 'role:programme/director', role: 'director', status: 'working', agent: 'claude', model: 'opus', effort: 'med' },
    { node: 'role:os/lead', role: 'lead', project: 'os', status: 'gone',
      seat_absence: { absent: true, recorded_state: 'running',
        observed_at: '2026-12-03T16:15:00+08:00', fresh_until: '2026-12-03T16:25:00+08:00' } },
    { node: 'orca:xss:t1:l1', role: 'builder', parent: 'role:os/lead', project: 'os',
      status: 'working', title: '<img src=x> & "quoted"', agent: 'codex', model: 'gpt-6.2-sol', effort: 'high',
      silent: 14, last_out: '16:04',
      req: { prov: 'claude', model: 'opus', effort: 'high', pool: 'claude' },
      fb: { reason: 'Quota fallback' } },
  ],
  build: { snapshot_at: nowIso, stale: false },
};
const out = CEAgents.adaptBoardToMap(payload, { CEUI });
const lead = out.data.leads[0];
assert.equal(lead.health, 'absent', 'C30 seat absence emits absent mark on Lead');
assert.equal(lead.st, 'working');
const alias = 'lead:os';
const workingLead = { ...payload.agents[1], status: 'working' };
const adaptLead = (row, build = payload.build, nowMs = Date.parse(nowIso)) =>
  CEAgents.adaptBoardToMap({ agents: [row], build }, { CEUI, nowMs });
const verified = adaptLead(workingLead);
assert.equal(verified.data.leads[0].st, 'working');
assert.equal(verified.data.leads[0].health, 'absent');
assert.equal(CEAgents.resolveCommsEndpoint(alias, verified.lookup), null);
for (const candidate of [
  adaptLead({ ...workingLead, seat_absence: undefined }),
  adaptLead({ ...workingLead, seat_absence: { ...workingLead.seat_absence, absent: 'true' } }),
  adaptLead(workingLead, { ...payload.build, stale: true }),
  adaptLead(workingLead, payload.build, Date.parse('2026-12-03T16:26:00+08:00')),
]) {
  assert.equal(candidate.data.leads[0].health, undefined);
  assert.equal(CEAgents.resolveCommsEndpoint(alias, candidate.lookup), lead.id);
}
const worker = lead.kids[0];
assert.equal(worker.silent, 14);
assert.equal(worker.fb?.reason, 'Quota fallback');
const drawer = CEAgents.buildDrawerMarkup(CEUI, CEAM, CEAM.amModel(out.data), worker.id, {
  metaMap: out.meta, issueNames: out.issueNames, logRows: [], snapshotAt: out.snapshotAt,
});
assert.ok(drawer.includes('&lt;img src=x&gt; &amp; &quot;quoted&quot;'), 'escaped once');
assert.ok(!drawer.includes('<img src=x>'), 'no raw HTML injection');
assert.ok(!drawer.includes('&amp;lt;'), 'not double-escaped');
""")

    def test_same_second_roster_writer_fences_real_gone_dispatch(self):
        import tempfile
        from unittest.mock import patch
        from om_work import board, live_feed
        from test_om_comms import _make_orca_db

        now = 1796285880  # 2026-12-03T16:18:00+08:00 (08:18:00Z)
        build = {'records_at': board._iso(now), 'at': board._iso(now), 'stale': False}
        worker_id = f'orca:{OS_WORKTREES}/p:t:l'
        source_rows = [
            {'id': 'role:programme/director', 'who': 'Director', 'state': 'running', 'tab': 'working',
             'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium',
             'last_output_at': now - 30, 'output_observed_at': now},
            {'id': 'role:os/lead', 'who': 'os', 'project': 'os',
             'state': 'running', 'tab': 'working', 'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium',
             'last_output_at': now - 30, 'output_observed_at': now},
            {'id': worker_id, 'project': 'os', 'assigned_role': 'implementer', 'state': 'working',
             'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'model_source': 'Pod launch record',
             'route_dispatch_id': 'ctx_probe', 'handle': 'term_probe', 'agent_title': 'Probe builder',
             'last_output_at': now - 30, 'output_observed_at': now},
        ]
        board_rows = board._page_agents(source_rows, build)
        gone_board_rows = board._page_agents(source_rows[:2] + [dict(source_rows[2], state='absent')], build)
        self.assertEqual(gone_board_rows[2]['status'], 'gone')
        absent_lead_build = dict(build, role_evidence=[{
            'id': source_rows[1]['id'], 'assigned_role': 'lead', 'project': 'os',
            'configured_state': 'running', 'holder': {'presence': 'absent'},
        }])
        absent_lead_rows = board._page_agents([
            source_rows[0], dict(source_rows[1], tab='absent', source='role record'), source_rows[2],
        ], absent_lead_build)
        self.assertEqual(absent_lead_rows[1]['status'], 'gone')
        self.assertIs(absent_lead_rows[1]['seat_absence']['absent'], True)

        with closing(_make_orca_db()) as conn:
            conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_probe', 'Probe', 'term_coord')")
            conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('t_probe', 'run_probe', 'Probe', 'Role: Builder')")
            conn.execute(
                "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                "VALUES ('ctx_probe', 'run_probe', 't_probe', 'dispatched', 'term_coord', 'term_probe', '2026-12-03T08:10:00Z')",
            )
            conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle) VALUES ('ctx_probe', 'ready', 'term_probe')")
            conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_probe', 'gone')")
            resolver = live_feed.NodeResolver([
                {'role': 'lead', 'project': 'os', 'terminal': 'term_lead'},
            ])
            roster_agents = live_feed.live_roster(conn, resolver)
            conn.execute(
                "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, created_at) "
                "VALUES ('msg_probe', 'run_probe', 'term_coord', 'term_probe', 'LATE_PROBE_DISPATCH', 'dispatch', '2026-12-03T08:20:00Z')",
            )
            conn.execute(
                "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, created_at) "
                "VALUES ('msg_lead', 'run_probe', 'term_coord', 'term_lead', 'STANDING_LEAD_DISPATCH', 'dispatch', '2026-12-03T08:21:00Z')",
            )
            comms_events = {ev['summary']: ev for ev in live_feed.CommsTailer(None, conn=conn, resolver=resolver).poll()}

        self.assertEqual([a['id'] for a in roster_agents], ['builder:ctx_probe'])
        self.assertEqual(roster_agents[0]['state'], 'gone')
        self.assertEqual(roster_agents[0]['run_id'], 'run_probe')
        self.assertEqual(board_rows[2]['run'], '')  # The writer verifies Run only for analyst/coordinator rows.
        self.assertEqual(comms_events['LATE_PROBE_DISPATCH']['to']['id'], 'builder:ctx_probe')
        self.assertEqual(comms_events['STANDING_LEAD_DISPATCH']['to']['id'], 'lead:os')

        with tempfile.TemporaryDirectory() as tmp:
            roster_path = pathlib.Path(tmp) / 'roster.json'
            with patch.object(live_feed, '_iso_utc', return_value=live_feed._iso_utc(now)):
                writer = live_feed.RosterWriter(roster_path)
                self.assertTrue(writer.publish(roster_agents))
                self.assertFalse(writer.publish(roster_agents))
            roster = live_feed.read_roster(roster_path)
        self.assertEqual(live_feed.parse_ts_epoch(roster['at']), now)
        self.assertEqual(live_feed.parse_ts_epoch(build['records_at']), now)

        run_agents_node(
            self,
            f'const boardAgents = {json.dumps(board_rows)};\n'
            f'const goneBoardAgents = {json.dumps(gone_board_rows)};\n'
            f'const absentLeadAgents = {json.dumps(absent_lead_rows)};\n'
            f'const build = {json.dumps(build)};\n'
            f'const roster = {json.dumps(roster)};\n'
            f'const workerId = {json.dumps(worker_id)};\n'
            f'const lateEvent = {json.dumps(comms_events["LATE_PROBE_DISPATCH"])};\n'
            f'const leadEvent = {json.dumps(comms_events["STANDING_LEAD_DISPATCH"])};\n'
            + r"""
const out = CEAgents.adaptBoardToMap({ agents: boardAgents, build }, { CEUI });
const before = structuredClone(out.data);
const departed = new Set();

assert.equal(CEAgents.resolveCommsEndpoint(lateEvent.to, out.lookup), workerId);
assert.equal(Date.parse(roster.at), Date.parse(build.records_at));
assert.deepEqual(CEAgents.fenceDepartedReceivers(out, roster, departed), [workerId]);
assert.deepEqual(out.data, before, 'same-second departure changes eligibility only');
assert.equal(CEAgents.adaptCommsEvent(lateEvent, out.lookup).toId, null);

for (const earlierAgents of [boardAgents.slice(0, 2), goneBoardAgents]) {
  const visit = new Set();
  const earlier = CEAgents.adaptBoardToMap({ agents: earlierAgents, build }, { CEUI });
  assert.equal(CEAgents.adaptCommsEvent(lateEvent, earlier.lookup).toId, null);
  assert.deepEqual(CEAgents.fenceDepartedReceivers(earlier, roster, visit), []);
  assert.equal(visit.size, 1);
  for (let i = 0; i < 2; i++) {
    const working = CEAgents.adaptBoardToMap({ agents: boardAgents, build }, { CEUI });
    assert.deepEqual(CEAgents.fenceDepartedReceivers(working, { agents: [] }, visit), [workerId]);
    assert.deepEqual(working.data, before);
    assert.equal(CEAgents.adaptCommsEvent(lateEvent, working.lookup).toId, null);
  }
}

const absentLead = CEAgents.adaptBoardToMap({ agents: absentLeadAgents, build }, { CEUI });
const lead = absentLead.data.leads[0];
assert.equal(lead.st, 'working');
assert.equal(lead.health, 'absent');
assert.equal(CEAgents.adaptCommsEvent(leadEvent, absentLead.lookup).toId, null);
assert.equal(CEAgents.adaptCommsEvent(leadEvent, out.lookup).toId, lead.id);

const duplicate = CEAgents.adaptBoardToMap({
  agents: [...boardAgents, { ...boardAgents[2], id: workerId + ':dup', node: workerId + ':dup' }], build,
}, { CEUI });
assert.equal(CEAgents.resolveCommsEndpoint(lateEvent.to, duplicate.lookup), null);
const ambiguousVisit = new Set();
assert.deepEqual(CEAgents.fenceDepartedReceivers(duplicate, roster, ambiguousVisit), []);
assert.equal(ambiguousVisit.size, 1);
""",
        )

    def test_analyst_helper_reviewer_comms_and_departure(self):
        import tempfile
        from unittest.mock import patch
        from om_work import live_feed
        from test_om_comms import _make_orca_db

        now = 1796285880
        page, child = analyst_helper_page(now)
        helper = next(row for row in page['agents'] if row['node'] == child)
        self.assertEqual((helper['role'], helper['assigned_role'], helper['status'], helper['title']),
                         ('helper', 'helper', 'working', 'Helper · Security review of the protocol'))
        self.assertEqual((helper['route_dispatch_id'], helper['model_source'], helper['run']),
                         ('ctx_fixture', 'Orca launch route', ''))
        parent = next(row for row in page['agents'] if row['node'] == helper['parent'])
        self.assertEqual((parent['role'], parent['run']), ('analyst', 'run_analyst'))
        with closing(_make_orca_db()) as conn:
            working, gone, events = analyst_helper_comms(conn)
        self.assertEqual([(row['id'], row['run_id'], row['state']) for row in working],
                         [('reviewer:ctx_fixture', 'run_analyst', 'working')])
        self.assertEqual([(row['id'], row['run_id'], row['state']) for row in gone],
                         [('reviewer:ctx_fixture', 'run_analyst', 'gone')])
        self.assertEqual(events['LATE_PROBE_DISPATCH']['to']['id'], 'reviewer:ctx_fixture')

        with tempfile.TemporaryDirectory() as tmp:
            roster_path = pathlib.Path(tmp) / 'roster.json'
            with patch.object(live_feed, '_iso_utc', return_value=live_feed._iso_utc(now)):
                writer = live_feed.RosterWriter(roster_path)
                self.assertTrue(writer.publish(gone))
            roster = live_feed.read_roster(roster_path)

        run_agents_node(
            self,
            f'const page = {json.dumps(page)};\n'
            f'const child = {json.dumps(child)};\n'
            f'const roster = {json.dumps(roster)};\n'
            f'const events = {json.dumps(events)};\n'
            + r"""
const rows = page.agents.filter(row => row.node !== child);
const helper = page.agents.find(row => row.node === child);
const adapt = (...children) => CEAgents.adaptBoardToMap({ ...page, agents: [...rows, ...children] }, { CEUI });
const event = events.LATE_PROBE_DISPATCH;
const endpoint = event.to;
const target = out => CEAgents.adaptCommsEvent(event, out.lookup).toId;
const live = adapt(helper);
const boardPresentation = structuredClone(live.data);
const card = live.data.analysts.find(node => node.id === helper.parent).kids.find(node => node.id === child);
assert.equal(card.role, 'scout');
assert.equal(card.st, 'working');
const liveRecipient = target(live);
assert.equal(CEAgents.adaptCommsEvent(events.PROBE_WITHOUT_HANDLE, live.lookup).toId, null);
assert.equal(Date.parse(roster.at), Date.parse(page.build[0].records_at));

const [gone] = roster.agents;
for (const conflict of [
  { ...gone, role: 'builder' }, // Role conflicts with the producer's ID.
  { ...gone, dispatch_id: 'ctx_different' },
]) {
  const visit = new Set();
  assert.equal(CEAgents.resolveCommsEndpoint(conflict, live.lookup), null);
  assert.deepEqual(CEAgents.fenceDepartedReceivers(live, { agents: [conflict] }, visit), []);
  assert.equal(visit.size, 0);
}
for (const row of [
  { ...helper, assigned_role: 'implementer', role: 'implementer' },
  { ...helper, run: 'run_different' },
]) {
  const visit = new Set();
  const out = adapt(row);
  assert.equal(CEAgents.resolveCommsEndpoint(gone, out.lookup), null);
  assert.deepEqual(CEAgents.fenceDepartedReceivers(out, roster, visit), []);
  assert.equal(visit.size, 0);
}
const ambiguous = adapt(helper, { ...helper, id: child + ':dup', node: child + ':dup' });
assert.equal(target(ambiguous), null);
assert.deepEqual(CEAgents.fenceDepartedReceivers(ambiguous, roster, new Set()), []);

for (const firstBoard of [live, adapt()]) {
  const visit = new Set();
  const fenced = CEAgents.fenceDepartedReceivers(firstBoard, roster, visit);
  if (firstBoard === live) {
    assert.deepEqual({ recipient: liveRecipient, fenced }, { recipient: child, fenced: [child] },
      'Reviewer message and pending flight cancellation use the exact Analyst Helper ID');
  } else {
    assert.deepEqual(fenced, []);
  }
  assert.equal(visit.size, 1);
  const refreshed = adapt(helper);
  assert.deepEqual(CEAgents.fenceDepartedReceivers(refreshed, { agents: [] }, visit), [child]);
  for (const out of [firstBoard, refreshed]) {
    for (const alias of [endpoint, endpoint.id, 'worker:ctx_fixture', child]) {
      assert.equal(CEAgents.resolveCommsEndpoint(alias, out.lookup), null);
    }
  }
  assert.deepEqual(refreshed.data, boardPresentation);
}
assert.deepEqual(live.data, boardPresentation);
""",
        )

    def test_a3_2_worker_recipient_reused_handle_never_lands_on_new_run(self):
        by_msg = agents_comms_samples()
        run_agents_node(
            self,
            f'const events = {json.dumps(by_msg)};\n'
            + r"""
const payload = {
  agents: [
    { node: 'role:programme/director', role: 'director', status: 'working', handle: 'term_dir' },
    { node: 'role:os/lead', role: 'lead', project: 'os', status: 'working', handle: 'term_lead' },
    { node: 'orca:os:coord:l1', role: 'coordinator', parent: 'role:os/lead',
      project: 'os', status: 'working', handle: 'term_coord', run: 'run_new', title: 'Replacement coordinator' },
    { node: 'orca:os:w_shared:l1', role: 'builder', parent: 'orca:os:coord:l1',
      project: 'os', status: 'working', handle: 'term_w_shared', route_dispatch_id: 'ctx_shared_new', title: 'New shared worker' },
  ],
  build: { snapshot_at: '2026-12-03T16:18:00+08:00', stale: false },
};
const out = CEAgents.adaptBoardToMap(payload, { CEUI });
const oldEv = CEAgents.adaptCommsEvent(events['OLD_RUN_SHARED_WORKER'], out.lookup);
const newEv = CEAgents.adaptCommsEvent(events['NEW_RUN_SHARED_WORKER'], out.lookup);
assert.equal(oldEv.toId, null, 'old-Run message on reused worker handle must never bind to new-Run worker');
assert.equal(newEv.toId, 'orca:os:w_shared:l1', 'new-Run message on reused worker handle binds cleanly');
""",
        )

    def test_a3_3_expired_published_projection_preserves_gone_exclusion(self):
        import tempfile
        from om_work import board, projection

        now = 1796285880
        build = {'records_at': board._iso(now), 'at': board._iso(now), 'stale': False}
        worker_id = f'orca:{OS_WORKTREES}/p:t:gone'
        agents_rows = board._page_agents([
            {'id': 'role:programme/director', 'who': 'Director', 'state': 'running', 'tab': 'working',
             'last_output_at': now - 30, 'output_observed_at': now},
            {'id': 'role:os/lead', 'who': 'os', 'project': 'os',
             'state': 'running', 'tab': 'working', 'last_output_at': now - 30, 'output_observed_at': now},
            {'id': worker_id, 'project': 'os', 'assigned_role': 'implementer', 'state': 'absent',
             'route_dispatch_id': 'ctx_gone_stale', 'handle': 'term_gone_stale', 'agent_title': 'Gone worker'},
        ], build)
        # Verify board writer emitted status='gone' and route_dispatch_id='ctx_gone_stale'.
        gone_row = next(r for r in agents_rows if r['node'] == worker_id)
        self.assertEqual(gone_row['status'], 'gone')
        self.assertEqual(gone_row['route_dispatch_id'], 'ctx_gone_stale')

        with tempfile.TemporaryDirectory(prefix='om-agents-stale-') as tmp:
            pub_path = pathlib.Path(tmp) / 'om.json'
            projection._atomic_publish(pub_path, {
                'schema': projection.SCHEMA,
                'generated_at': now - 600,  # older than freshness limit -> read_published marks build.stale=True
                'board': {'agents': agents_rows, 'work': [], 'steps': [], 'releases': [], 'build': [build]},
                'now': {'agents': agents_rows, 'work': [], 'steps': [], 'releases': [], 'build': [build]},
                'tabs': {'agents': {'agents': agents_rows, 'work': [], 'build': build}},
                'text': 'fixture',
            })
            expired = projection.read_published(pub_path, now=now)
        self.assertTrue(expired['tabs']['agents']['build']['stale'])

        run_agents_node(
            self,
            f'const expiredTab = {json.dumps(expired["tabs"]["agents"])};\n'
            f'const workerId = {json.dumps(worker_id)};\n'
            + r"""
const out = CEAgents.adaptBoardToMap(expiredTab, { CEUI });
assert.equal(out.stale, true);
const M = CEAM.amModel(out.data);
const node = M.byId.get(workerId);
assert.ok(node);
assert.equal(node.st, 'unknown', 'stale display state remains unknown');
assert.equal(out.lookup.goneNodes.has(workerId), true, 'explicit gone witness survives stale expiry');
assert.equal(CEAgents.resolveCommsEndpoint({ id: 'builder:ctx_gone_stale', dispatch_id: 'ctx_gone_stale' }, out.lookup), null);
""",
        )

    def test_a3_6_real_page_agents_silent_working_and_typed_fallback_on_card_and_drawer(self):
        from om_work import board

        now = 1796285880  # 2026-12-03T16:18:00+08:00
        build = {'records_at': board._iso(now), 'at': board._iso(now), 'stale': False}
        req = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}
        eff_fb = {
            'agent': 'codex', 'model': 'gpt-6.1-terra', 'effort': 'high',
            'fallback_tag': 'same_provider_fallback', 'fallback_reason': 'sol pool paused',
        }
        same_eff = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}
        raw_rows = [
            {'id': 'role:programme/director', 'who': 'Director', 'state': 'running', 'tab': 'working',
             'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium',
             'last_output_at': now - 30, 'output_observed_at': now},
            {'id': 'role:os/lead', 'who': 'os', 'project': 'os',
             'state': 'running', 'tab': 'working', 'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium',
             'last_output_at': now - 30, 'output_observed_at': now},
            {'id': 'orca:os:silent-fb:l1', 'project': 'os', 'assigned_role': 'implementer',
             'state': 'working', 'agent': 'codex', 'model': 'gpt-6.1-terra', 'effort': 'high',
             'model_source': 'Pod launch record', 'route_dispatch_id': 'ctx_sfb',
             'requested_route': req, 'effective_route': eff_fb, 'agent_title': 'Silent fallback worker',
             'last_output_at': now - 11 * 60 - 15, 'output_observed_at': now},
            {'id': 'orca:os:normal:l1', 'project': 'os', 'assigned_role': 'reviewer',
             'state': 'working', 'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high',
             'model_source': 'Pod launch record', 'route_dispatch_id': 'ctx_norm',
             'requested_route': req, 'effective_route': same_eff, 'agent_title': 'Normal worker',
             'last_output_at': now - 2 * 60, 'output_observed_at': now},
        ]
        fresh_agents = board._page_agents(raw_rows, build)
        stale_build = dict(build, stale=True)
        stale_agents = board._page_agents(raw_rows, stale_build)

        sfb_row = next(r for r in fresh_agents if r['node'] == 'orca:os:silent-fb:l1')
        self.assertEqual(sfb_row['status'], 'silent')
        self.assertEqual(sfb_row['status_source'], 'output-age')
        self.assertEqual(sfb_row['last_output_minutes'], 11)

        run_agents_node(
            self,
            f'const freshPayload = {json.dumps({"agents": fresh_agents, "build": build})};\n'
            f'const stalePayload = {json.dumps({"agents": stale_agents, "build": stale_build})};\n'
            + r"""
const out = CEAgents.adaptBoardToMap(freshPayload, { CEUI });
const M = CEAM.amModel(out.data);
const sfb = M.byId.get('orca:os:silent-fb:l1');
const norm = M.byId.get('orca:os:normal:l1');

assert.equal(sfb.st, 'working', 'silent output-age working row stays working, never idle');
assert.equal(sfb.silent, 11);
assert.equal(sfb.lastOut, '16:06');
assert.deepEqual(sfb.req, { prov: 'codex', model: 'gpt-6.2-sol', effort: 'high', pool: '' });
assert.deepEqual(sfb.fb, { reason: 'sol pool paused' });

// Card marks emitted by pinned CEAM helpers.
assert.match(CEAM.amSilent(sfb, true), /data-route-mark="silent".*silent 11m/);
assert.match(CEAM.amFallback(sfb, true), /data-route-mark="fallback".*fallback/);

// Drawer marks emitted by buildDrawerMarkup.
const drawer = CEAgents.buildDrawerMarkup(CEUI, CEAM, M, sfb.id, {
  metaMap: out.meta, issueNames: out.issueNames, logRows: [], snapshotAt: out.snapshotAt,
});
assert.match(drawer, /data-route-mark="silent".*silent 11m/);
assert.match(drawer, /since 16:06/);
assert.match(drawer, /data-route-mark="fallback"/);
assert.match(drawer, /data-route-asked.*gpt-6\.2-sol · high/);
assert.match(drawer, /data-route-reason[^>]*>sol pool paused</);

// Non-fallback matching route has neither mark.
assert.equal(norm.st, 'working');
assert.equal(norm.silent, undefined);
assert.equal(norm.fb, undefined);

// Stale snapshot suppresses silent and fallback marks.
const staleOut = CEAgents.adaptBoardToMap(stalePayload, { CEUI });
const staleNode = CEAM.amModel(staleOut.data).byId.get('orca:os:silent-fb:l1');
assert.equal(staleNode.st, 'unknown');
assert.equal(staleNode.silent, undefined);
assert.equal(staleNode.fb, undefined);
""",
        )

    def test_a3_7_empty_agents_and_missing_director_never_invent_actionable_director(self):
        run_agents_node(self, r"""
const emptyOut = CEAgents.adaptBoardToMap({ agents: [], build: { snapshot_at: '2026-12-03T16:18:00+08:00', stale: false } }, { CEUI });
assert.equal(emptyOut.hasAgents, false);
assert.equal(emptyOut.hasDirector, false);
assert.equal(emptyOut.meta.size, 0);
assert.equal(emptyOut.lookup.byId.size, 0);
assert.equal(emptyOut.lookup.inertNodes.has('director'), true);
assert.equal(CEAgents.resolveCommsEndpoint('director', emptyOut.lookup), null);
assert.equal(CEAgents.resolveCommsEndpoint({ id: 'director' }, emptyOut.lookup), null);
assert.equal(CEAgents.resolveSelectionId('director', CEAM.amModel(emptyOut.data), emptyOut.lookup), null);
assert.deepEqual(CEAgents.fenceDepartedReceivers(emptyOut, { agents: [{ id: 'director', state: 'gone' }] }, new Set()), []);

// Non-empty fleet without Director keeps an inert layout placeholder outside selection and signal lookups.
const noDirOut = CEAgents.adaptBoardToMap({
  agents: [
    { node: 'role:os/lead', role: 'lead', project: 'os', status: 'working' },
  ],
  build: { snapshot_at: '2026-12-03T16:18:00+08:00', stale: false },
}, { CEUI });
assert.equal(noDirOut.hasAgents, true);
assert.equal(noDirOut.hasDirector, false);
assert.equal(noDirOut.lookup.inertNodes.has('director'), true);
assert.equal(CEAgents.resolveCommsEndpoint('director', noDirOut.lookup), null);
assert.equal(CEAgents.resolveSelectionId('director', CEAM.amModel(noDirOut.data), noDirOut.lookup), null);
assert.equal(CEAgents.resolveSelectionId('role:os/lead', CEAM.amModel(noDirOut.data), noDirOut.lookup), 'role:os/lead');
""")

    def test_836_hydrogen_and_fable_titles_and_d44_system_tab_route(self):
        work_pages_uri = json.dumps((STATIC / 'om-work-pages.js').as_uri())
        run_agents_node(
            self,
            f'const workPages = await import({work_pages_uri});\n'
            + r"""
for (const board of [
  { build: { gaps: ['real board gap'] }, agents: [{ node: 'worker', status: 'working' }] },
  { build: { stale: true, gaps: ['stale board gap'] } },
  null,
]) {
  const { tabs } = workPages.extractBoardWorkState(board && { board }, null, Date.now());
  assert.equal(tabs.system, undefined, 'Missing System count is omitted');
  assert.equal(tabs.agents, board?.agents ? '1' : undefined, 'Only live Agents count is supplied');
}

const out = CEAgents.adaptBoardToMap({
  agents: [
    { node: 'role:programme/director', role: 'director', status: 'working', agent: 'claude', model: 'claude-opus-5-5', effort: 'medium' },
    { node: 'role:os/lead', role: 'lead', project: 'os', status: 'working', agent: 'claude', model: 'claude-opus-5-5', effort: 'medium' },
    { node: 'worker:ctx_836_h', role: 'scout', project: 'os', status: 'working',
      agent: 'antigravity', model: 'gemini-4-hydrogen', effort: 'medium',
      agent_title: '[issue-836:a1] scout-fast · gemini-4-hydrogen/medium · Read profile seed',
      tab_title: 'Scout │ hydrogen/med │ Read profile seed' },
    { node: 'worker:ctx_836_h_suffix', role: 'scout', project: 'os', status: 'working',
      agent: 'antigravity', model: 'gemini-4-hydrogen-medium', effort: '',
      agent_title: '[issue-836:a2] scout-fast · hydrogen/med · Read suffix route' },
    { node: 'worker:ctx_836_f', role: 'builder', project: 'os', status: 'working',
      agent: 'claude', model: 'claude-fable-5-2', effort: 'medium',
      agent_title: '[issue-836:a1] build-deep · claude-fable-5-2/medium · Final fallback',
      tab_title: 'Builder │ fable/med │ Final fallback' },
    { node: 'worker:ctx_836_missing', role: 'scout', project: 'os', status: 'working',
      agent: '', model: '', effort: '',
      agent_title: '[issue-836:a3] scout-fast · gemini-4-hydrogen/medium · Never infer route',
      tab_title: 'Scout │ hydrogen/med │ Never infer route' },
  ],
  build: { snapshot_at: '2026-12-03T16:18:00+08:00', stale: false },
}, { CEUI });
const M = CEAM.amModel(out.data);

const h = M.byId.get('worker:ctx_836_h');
assert.equal(h.title, 'Read profile seed');
assert.equal(h.model, 'gemini-4-hydrogen');
assert.equal(h.effort, 'med');
assert.equal(h.prov, 'antigravity');

const hs = M.byId.get('worker:ctx_836_h_suffix');
assert.equal(hs.title, 'Read suffix route');
assert.equal(hs.model, 'gemini-4-hydrogen');
assert.equal(hs.effort, 'med');

const f = M.byId.get('worker:ctx_836_f');
assert.equal(f.title, 'Final fallback');
assert.equal(f.model, 'claude-fable-5-2');
assert.equal(f.effort, 'med');
assert.equal(f.prov, 'claude');

const missing = M.byId.get('worker:ctx_836_missing');
assert.equal(missing.title, 'Never infer route');
assert.equal(missing.model, '');
assert.equal(missing.effort, '');
""",
        )

    def test_1288_legend_names_helium_and_claude_5_6(self):
        run_agents_node(
            self,
            r"""
const row = (node, agent, model) => ({ node: 'worker:' + node, role: 'builder', project: 'os',
  status: 'working', agent, model, effort: 'high' });
const out = CEAgents.adaptBoardToMap({
  agents: [
    { node: 'role:programme/director', role: 'director', status: 'working', agent: 'claude', model: 'claude-opus-5-6', effort: 'medium' },
    { node: 'role:os/lead', role: 'lead', project: 'os', status: 'working', agent: 'claude', model: 'claude-sonnet-5-6', effort: 'medium' },
    row('ctx_op55', 'claude', 'claude-opus-5-5'),
    row('ctx_he1', 'antigravity', 'gemini-helium'),
    row('ctx_he2', '', 'helium'),
    row('ctx_hy', 'antigravity', 'gemini-4-hydrogen'),
  ],
  build: { snapshot_at: '2026-12-22T10:00:00+08:00', stale: false },
}, { CEUI });
const seen = Object.fromEntries(CEAgentsMod.legendModelCounts(CEAM.amModel(out.data)).map(e => [e.label, [e.prov, e.count]]));
assert.deepEqual(seen.Opus, ['claude', 2]);
assert.deepEqual(seen.Sonnet, ['claude', 1]);
assert.deepEqual(seen.Helium, ['antigravity', 2]);
assert.deepEqual(seen.Hydrogen, ['antigravity', 1]);
""",
        )

    def test_1024_astra_63_canonical_and_62_alias_legend_label_and_provider(self):
        run_agents_node(
            self,
            r"""
const baseSeats = [
  { node: 'role:programme/director', role: 'director', status: 'working', agent: 'claude', model: 'claude-opus-5-5', effort: 'medium' },
  { node: 'role:os/lead', role: 'lead', project: 'os', status: 'working', agent: 'claude', model: 'claude-opus-5-5', effort: 'medium' },
];
const out63 = CEAgents.adaptBoardToMap({
  agents: [
    ...baseSeats,
    { node: 'worker:ctx_astra_63', role: 'builder', project: 'os', status: 'working',
      agent: 'codex', model: 'gpt-6.3-astra', effort: 'high' },
  ],
  build: { snapshot_at: '2026-12-12T10:00:00+08:00', stale: false },
}, { CEUI });
const m63 = CEAM.amModel(out63.data);
const c63 = CEAgentsMod.legendModelCounts(m63).find(e => e.label === 'Astra');
assert.deepEqual(c63, { model: 'gpt-6.3-astra', prov: 'codex', label: 'Astra', count: 1 });

const out62 = CEAgents.adaptBoardToMap({
  agents: [
    ...baseSeats,
    { node: 'worker:ctx_astra_62', role: 'builder', project: 'os', status: 'working',
      agent: '', model: 'gpt-6.2-astra', effort: 'high' },
  ],
  build: { snapshot_at: '2026-12-12T10:00:00+08:00', stale: false },
}, { CEUI });
const m62 = CEAM.amModel(out62.data);
const c62 = CEAgentsMod.legendModelCounts(m62).find(e => e.label === 'Astra');
assert.deepEqual(c62, { model: 'gpt-6.3-astra', prov: 'codex', label: 'Astra', count: 1 });

const outBoth = CEAgents.adaptBoardToMap({
  agents: [
    ...baseSeats,
    { node: 'worker:ctx_astra_63', role: 'builder', project: 'os', status: 'working',
      agent: 'codex', model: 'gpt-6.3-astra', effort: 'high' },
    { node: 'worker:ctx_astra_62', role: 'builder', project: 'os', status: 'working',
      agent: 'codex', model: 'gpt-6.2-astra', effort: 'high' },
    { node: 'worker:ctx_astra_short', role: 'builder', project: 'os', status: 'working',
      agent: '', model: 'astra', effort: 'medium' },
  ],
  build: { snapshot_at: '2026-12-12T10:00:00+08:00', stale: false },
}, { CEUI });
const mBoth = CEAM.amModel(outBoth.data);
const counts = CEAgentsMod.legendModelCounts(mBoth);
const astra = counts.find(e => e.label === 'Astra');
assert.deepEqual(astra, { model: 'gpt-6.3-astra', prov: 'codex', label: 'Astra', count: 3 });
const markup = CEAgentsMod.buildLegendModelsMarkup(CEUI, counts);
assert.match(markup, /data-am-model="gpt-6\.3-astra"\s+data-identity="codex"[^>]*>.*<span>Astra<\/span> <b>3<\/b>/);
""",
        )

    def test_a3_10_board_writer_compatibility_shapes(self):
        from om_work import board

        now = 1796285880
        build = {'records_at': board._iso(now), 'at': board._iso(now), 'stale': False}
        writer_rows = board._page_agents([
            {'id': 'role:programme/director', 'who': 'Director', 'state': 'running', 'tab': 'working',
             'last_output_at': now - 20, 'output_observed_at': now},
            {'id': 'role:os/lead', 'who': 'os', 'project': 'os',
             'state': 'running', 'tab': 'working', 'last_output_at': now - 20, 'output_observed_at': now},
            {'id': 'orca:os:b1:l1', 'project': 'os', 'assigned_role': 'implementer',
             'state': 'working', 'last_output_at': now - 20, 'output_observed_at': now},
            {'id': 'orca:os:unassigned:l1', 'project': 'os',
             'state': 'working', 'last_output_at': now - 20, 'output_observed_at': now},
            {'id': 'orca:os:silent:l1', 'project': 'os', 'assigned_role': 'implementer',
             'state': 'working', 'last_output_at': now - 12 * 60, 'output_observed_at': now},
            {'id': 'orca:os:idle:l1', 'project': 'os', 'assigned_role': 'reviewer',
             'state': 'resting', 'last_output_at': now - 20, 'output_observed_at': now},
        ], build)

        script = f"""
import assert from 'node:assert/strict';
import {{ pathToFileURL }} from 'node:url';
import {json.dumps((ROOT / "tests/ui/page-deployment.mjs").as_uri())};
const {{ isCountedWorkingAgent, extractBoardWorkState }} = await import(pathToFileURL({json.dumps(str((STATIC / 'om-work-pages.js').resolve()))}).href);
const writerRows = {json.dumps(writer_rows)};
// 1. Real board._page_agents() writer output: Director, Lead, implementer, unassigned helper, and silent-working counted (5); idle excluded.
assert.equal(writerRows.filter(isCountedWorkingAgent).length, 5);
const wsWriter = extractBoardWorkState({{ board: {{ agents: writerRows, work: [], steps: [], build: [{{ stale: false }}] }} }}, null, Date.now());
assert.equal(wsWriter.workingAgents, 5);
assert.equal(wsWriter.tabs.agents, '5');
"""
        proc = subprocess.run(['node', '--input-type=module', '-'], input=script, text=True, capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_working_count_includes_director_silent_and_deduplicates_pod_and_tab_issue_943(self):
        """#943: header working count matches Orca live working rows (Director, silent included; done/finished excluded; no double count)."""
        run_agents_node(self, f"""
const {{ isCountedWorkingAgent, countWorkingAgents, extractBoardWorkState }} = await import({json.dumps((STATIC / 'om-work-pages.js').resolve().as_uri())});
const rows = [
  {{ node: 'role:programme/director', role: 'director', status: 'working', handle: 'term_dir' }},
  {{ node: 'role:os/lead', role: 'lead', status: 'working', handle: 'term_lead' }},
  {{ node: 'orca:os:silent:l1', role: 'builder', status: 'silent', handle: 'term_silent' }},
  // Same live agent appearing as both a Pod worker and an Orca tab (same handle): must count ONCE!
  {{ node: 'builder:ctx_dup', role: 'builder', status: 'working', handle: 'term_dup', dispatch_id: 'ctx_dup' }},
  {{ node: 'orca:os:dup:l1', role: 'helper', status: 'working', handle: 'term_dup' }},
  // Finished / done / idle / unknown / queued / waiting / parked / gone must NEVER count!
  {{ node: 'orca:done1', role: 'builder', status: 'done', handle: 'term_done1' }},
  {{ node: 'orca:fin1', role: 'builder', status: 'finished', handle: 'term_fin1' }},
  {{ node: 'orca:idle1', role: 'builder', status: 'idle', handle: 'term_idle1' }},
  {{ node: 'orca:unk1', role: 'builder', status: 'unknown', handle: 'term_unk1' }},
  {{ node: 'orca:q1', role: 'builder', status: 'queued', handle: 'term_q1' }},
  {{ node: 'orca:w1', role: 'builder', status: 'waiting', handle: 'term_w1' }},
  {{ node: 'orca:p1', role: 'builder', status: 'parked', handle: 'term_p1' }},
  {{ node: 'orca:g1', role: 'builder', status: 'gone', handle: 'term_g1' }},
];
assert.equal(isCountedWorkingAgent(rows[0]), true, 'Director working counts');
assert.equal(isCountedWorkingAgent(rows[2]), true, 'silent-working row counts');
assert.equal(isCountedWorkingAgent(rows[5]), false, 'done row never counts');
assert.equal(isCountedWorkingAgent(rows[6]), false, 'finished row never counts');
assert.equal(countWorkingAgents(rows), 4, '4 unique live working rows (Pod worker + tab sharing term_dup counted once)');
const ws = extractBoardWorkState({{ board: {{ agents: rows, work: [], steps: [], build: [{{ stale: false }}] }} }}, null, Date.now());
assert.equal(ws.workingAgents, 4);
assert.equal(ws.tabs.agents, '4');

const adapted = CEAgents.adaptBoardToMap({{ tab: {{ agents: rows, build: {{ snapshot_at: '2026-12-06T03:40:00Z', stale: false }} }} }}, {{ CEUI }});
assert.equal(adapted.workingAgents, 4, 'Agents tab adapted.workingAgents matches merged live rows');
""")

    def test_coordinator_issue_prefix_dedup_preserves_drawer_issue_and_word_boundaries(self):
        run_agents_node(self, r"""
const adapted = CEAgents.adaptBoardToMap({
  agents: [
    { node: 'director', role: 'director', title: 'Director', st: 'working' },
    { node: 'lead:os', role: 'lead', title: 'os', project: 'os', parent: 'director', st: 'working' },
    { node: 'c-bare', role: 'coordinator', title: '#660', issue: '#660', project: 'os', parent: 'lead:os', st: 'working' },
    { node: 'c-issue-word', role: 'coordinator', title: 'Issue #662', issue: '#662', project: 'os', parent: 'lead:os', st: 'working' },
    { node: 'c-952', role: 'coordinator', title: '#950 Telegram routing without a model', issue: '#950', project: 'os', parent: 'lead:os', st: 'working' },
    { node: 'c-plain', role: 'coordinator', title: 'Orca update', issue: '#750', project: 'os', parent: 'lead:os', st: 'working' },
    { node: 'c-boundary', role: 'coordinator', title: '#950 follow-up', issue: '#95', project: 'os', parent: 'lead:os', st: 'working' },
  ],
  build: { snapshot_at: '2026-12-03T16:15:00+08:00', stale: false },
});
const byId = new Map(adapted.data.leads[0].kids.map(k => [k.id, k]));
assert.equal(byId.get('c-bare').issue, undefined);
assert.equal(byId.get('c-issue-word').issue, undefined);
assert.equal(byId.get('c-952').issue, undefined);
assert.equal(byId.get('c-plain').issue, '#750');
assert.equal(byId.get('c-boundary').issue, '#95');
assert.equal(adapted.lookup.meta.get('c-bare').issue, '#660');
assert.equal(adapted.lookup.meta.get('c-issue-word').issue, '#662');
assert.equal(adapted.lookup.meta.get('c-952').issue, '#950');

const M = CEAM.amModel(adapted.data);
const drwBare = CEAgents.buildDrawerMarkup(CEUI, CEAM, M, 'c-bare', { metaMap: adapted.lookup.meta, issueNames: adapted.issueNames, logRows: [] });
const drw952 = CEAgents.buildDrawerMarkup(CEUI, CEAM, M, 'c-952', { metaMap: adapted.lookup.meta, issueNames: adapted.issueNames, logRows: [] });
assert.ok(drwBare.includes('Open #660 in Work'), drwBare);
assert.ok(!drwBare.includes('#660 (#660)'), drwBare);
assert.ok(drw952.includes('Open #950 (Telegram routing without a model) in Work'), drw952);
assert.ok(!drw952.includes('#950 (#950'), drw952);
""")


class ChromiumAgentsTests(unittest.TestCase):
    def setUp(self):
        modules_dir, reason = chromium_reason()
        if modules_dir is None:
            self.skipTest(reason or 'Chromium/Playwright unavailable')
        self._modules_dir = modules_dir

    def _run_proof(self, subcommand: str, timeout: int = 180, **fixture_env) -> dict:
        env = dict(os.environ, OM_UI_V3_FIXTURE_MODE='test', MODULES=str(self._modules_dir))
        env.update(fixture_env)
        command = ['node', str(AGENTS_PROOF), subcommand]
        cwd, proof = ROOT, None
        if subcommand == 'stable-tree':
            # Keep the density proof's exact owner-card assertion aligned with the deployment.
            proof = AGENTS_PROOF.read_text()
            self.assertEqual(proof.count("'waiting: j3w1 card'"), 1)
            expected = f"waiting: {om_core._DEPLOY['owner_name']} card"
            proof = proof.replace("'waiting: j3w1 card'", json.dumps(expected))
            command, cwd = ['node', '--input-type=module', '-', subcommand], AGENTS_PROOF.parent
        proc = subprocess.run(
            command, input=proof, cwd=cwd, env=env, text=True, capture_output=True, timeout=timeout,
        )
        self.assertEqual(proc.returncode, 0, f'{subcommand} failed:\n{proc.stdout}\n{proc.stderr}')
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        return json.loads(lines[-1])

    def test_served_agents_nine_screen_sweep_alignment_font_i8_i11(self):
        report = self._run_proof('sweep', timeout=210)
        self.assertEqual(report.get('faults'), [], report)

    def test_served_agents_map_fits_at_every_screen_and_fleet(self):
        report = self._run_proof('maps', timeout=180)
        self.assertEqual(report.get('faults'), [], report)

    def test_served_agents_legend_model_counts_highlight_and_clear(self):
        report = self._run_proof('models', timeout=180)
        self.assertEqual(report.get('faults'), [], report)


    def test_served_agents_touch_and_bar_height_in_all_states(self):
        report = self._run_proof('states', timeout=180)
        self.assertEqual(report.get('faults'), [], report)

    def test_served_agents_coordinator_issue_labels_dedup_on_30_plus_fixture(self):
        report = self._run_proof('issue-labels', timeout=180)
        self.assertEqual(report.get('faults'), [], report)

    def test_1061_same_cards_in_every_density_at_411_and_1440(self):
        from test_om_board import agents_map_1061_tab

        report = self._run_proof('stable-tree', OM_AGENTS_TAB=json.dumps(agents_map_1061_tab()))
        self.assertEqual(report.get('faults'), [], report)


class AgentsRealServerChromiumTests(tbu.Harness):
    """Real App.route + production CSP/session + real App.api_om_comms_stream SSE Chromium proofs."""

    async def _run_real_driver(self, subcommand: str, cfg: dict, on_sync, *, timeout: int = 180) -> dict:
        modules_dir, reason = chromium_reason()
        if modules_dir is None:
            self.skipTest(reason or 'Chromium/Playwright unavailable')
        env = dict(os.environ, OM_UI_V3_FIXTURE_MODE='test', MODULES=str(modules_dir))
        proc = await asyncio.create_subprocess_exec(
            'node', str(AGENTS_PROOF), subcommand, json.dumps(cfg),
            cwd=str(ROOT), env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_lines: list[str] = []
        try:
            async with asyncio.timeout(timeout):
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        break
                    line = raw.decode('utf-8', 'replace').rstrip('\n')
                    if line.startswith('SYNC:'):
                        req = json.loads(line[5:])
                        reply = await on_sync(req)
                        proc.stdin.write((json.dumps(reply or {'ok': True}) + '\n').encode('utf-8'))
                        await proc.stdin.drain()
                    else:
                        stdout_lines.append(line)
                stderr_bytes = await proc.stderr.read()
                await proc.wait()
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        stderr_text = stderr_bytes.decode('utf-8', 'replace')
        self.assertEqual(
            proc.returncode, 0,
            f'{subcommand} failed (rc={proc.returncode}):\n' + '\n'.join(stdout_lines) + '\n' + stderr_text,
        )
        non_empty = [ln for ln in stdout_lines if ln.strip()]
        self.assertTrue(non_empty, f'{subcommand} produced no JSON report:\n{stderr_text}')
        return json.loads(non_empty[-1])

    async def test_real_server_agents_encoded_history_sse_folded_marks_empty_and_reload(self):
        from unittest.mock import patch
        from om_work import board, live_feed, projection, wake
        from test_om_comms import _make_orca_db

        om_dir = self.tmp / 'om'
        om_dir.mkdir(parents=True, exist_ok=True)
        comms_path = om_dir / 'comms.ndjson'
        roster_path = om_dir / 'roster.json'
        comms_writer = live_feed.CommsRingWriter(comms_path)
        roster_writer = live_feed.RosterWriter(roster_path)

        now = 1796285880  # 2026-12-03T16:18:00+08:00
        build = {'records_at': board._iso(now), 'at': board._iso(now), 'snapshot_at': '2026-12-03T16:18:00+08:00', 'stale': False}
        base194 = LONG_AGENT_BASE
        long_a = base194 + 'leaf_alpha00001'
        long_b = base194 + 'leaf_beta_00002'
        long_han = board._orca_agent_id(f'{OS_WORKTREES}/' + '汉' * 180, 'tab:leaf')
        routed_worker = 'orca:os:w_new:l1'
        silent_fb_worker = 'orca:os:silent-fb:l1'
        helper_page, probe_worker = analyst_helper_page(now)
        hidden_worker = 'orca:os:folded_w:l1'

        req_route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}
        eff_fb_route = {
            'agent': 'codex', 'model': 'gpt-6.1-terra', 'effort': 'high',
            'fallback_tag': 'same_provider_fallback', 'fallback_reason': 'sol pool paused',
        }
        # Produce real board._page_agents() rows for silent+fallback and director/lead.
        writer_inputs = [
            {'id': 'role:programme/director', 'who': 'Director', 'state': 'running', 'tab': 'working',
             'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium', 'handle': 'term_dir',
             'last_output_at': now - 30, 'output_observed_at': now},
            {'id': 'role:os/lead', 'who': 'os', 'project': 'os',
             'source': 'role record', 'state': 'running', 'tab': 'absent', 'handle': 'term_lead',
             'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'},
            {'id': silent_fb_worker, 'project': 'os', 'assigned_role': 'implementer',
             'state': 'working', 'agent': 'codex', 'model': 'gpt-6.1-terra', 'effort': 'high',
             'model_source': 'Pod launch record', 'route_dispatch_id': 'ctx_sfb',
             'requested_route': req_route, 'effective_route': eff_fb_route, 'agent_title': 'Silent fallback worker',
             'last_output_at': now - 11 * 60 - 15, 'output_observed_at': now},
            {'id': long_han, 'project': 'os', 'assigned_role': 'implementer',
             'state': 'working', 'agent_title': 'Han folder worker',
             'last_output_at': now - 30, 'output_observed_at': now},
        ]
        writer_build = dict(build, role_evidence=[{
            'id': 'role:os/lead', 'assigned_role': 'lead', 'project': 'os',
            'configured_state': 'running', 'holder': {'presence': 'absent'},
        }])
        writer_core = board._page_agents(writer_inputs, writer_build)
        settled_workers = board._page_agents([
            dict(row, state='resting', idle_reason='resting') for row in writer_inputs if row['id'] == silent_fb_worker
        ], writer_build)
        self.assertEqual(settled_workers[0]['status'], 'idle')

        # Supplement with coordinator, #804 route_skips/XSS worker, gone worker, Lab analyst, and 194-char leaves.
        normal_agents = list(writer_core) + [row for row in helper_page['agents'] if row['role'] != 'director'] + [
            {
                'node': 'orca:os:coord:l1', 'role': 'coordinator', 'parent': 'role:os/lead',
                'project': 'os', 'status': 'working', 'agent': 'codex', 'model': 'gpt-6.2-sol',
                'effort': 'high', 'handle': 'term_coord', 'run': 'run_new', 'title': 'Replacement coordinator',
                'issue': 'os#788', 'issue_title': 'Agents on template',
            },
            {
                'node': routed_worker, 'role': 'builder', 'parent': 'orca:os:coord:l1',
                'project': 'os', 'status': 'working', 'agent': 'codex', 'model': 'gpt-6.2-sol',
                'effort': 'high', 'handle': 'term_w_new', 'model_source': 'Pod launch record',
                'route_dispatch_id': 'ctx_new',
                'route_skips': [
                    {'route': 'codex/gpt-6.2-sol/high', 'code': 'paused_agent', 'detail': 'unrendered'},
                    {'route': 'codex/gpt-6.2-sol/high', 'code': 'soft_drained_agent', 'detail': 'unrendered'},
                    {'route': 'codex/gpt-6.2-sol/high', 'code': 'author_family', 'detail': 'unrendered'},
                    {'route': 'codex/gpt-6.2-sol/high', 'code': 'provider_refusal', 'detail': 'unrendered'},
                    {'route': 'codex/gpt-6.2-sol/high', 'code': 'excluded_agent', 'detail': 'excluded <for this dispatch> & verified'},
                ],
                'title': '<script>&"safe"</script>',
            },
            {
                'node': 'orca:os:w_shared:l1', 'role': 'builder', 'parent': 'orca:os:coord:l1',
                'project': 'os', 'status': 'working', 'agent': 'codex', 'model': 'gpt-6.2-sol',
                'effort': 'high', 'handle': 'term_w_shared', 'route_dispatch_id': 'ctx_shared_new',
                'title': 'New shared worker',
            },
            {
                'node': 'orca:os:w_gone:l1', 'role': 'builder', 'parent': 'orca:os:coord:l1',
                'project': 'os', 'status': 'gone', 'handle': 'term_w_gone',
                'route_dispatch_id': 'ctx_gone', 'title': 'Gone worker',
            },
            {
                'node': 'orca-folder:lab:t1:l1', 'role': 'analyst', 'parent': 'role:programme/director',
                'status': 'quiet', 'topic': 'old-slug', 'topic_title': 'Verified Lab Topic Title',
                'agent': 'claude', 'model': 'opus', 'effort': 'high',
            },
            {
                'node': long_a, 'role': 'builder', 'parent': 'orca:os:coord:l1',
                'project': 'os', 'status': 'working', 'title': 'Long leaf A',
                'model_source': 'Pod launch record', 'route_dispatch_id': 'ctx_route_a', 'route_skips': [],
            },
            {
                'node': long_b, 'role': 'reviewer', 'parent': 'orca:os:coord:l1',
                'project': 'os', 'status': 'working', 'title': 'Long leaf B',
                'model_source': 'Pod launch record', 'route_dispatch_id': 'ctx_route_b',
            },
        ]

        # Folded fleet: enough un-foldable waiting rows in demo-app on 411x793 that amAuto folds the quiet os lane,
        # hiding hidden_worker while keeping it in the model.
        folded_agents = [
            {'node': 'role:programme/director', 'role': 'director', 'status': 'working', 'agent': 'claude', 'model': 'opus', 'effort': 'med'},
            {'node': 'role:os/lead', 'role': 'lead', 'project': 'os', 'status': 'idle', 'agent': 'claude', 'model': 'opus', 'effort': 'med'},
            {'node': 'role:demo-app/lead', 'role': 'lead', 'project': 'demo-app', 'status': 'working', 'agent': 'claude', 'model': 'opus', 'effort': 'med'},
            {'node': hidden_worker, 'role': 'builder', 'parent': 'role:os/lead', 'project': 'os',
             'status': 'idle', 'handle': 'term_hid', 'route_dispatch_id': 'ctx_hidden', 'title': 'Folded builder'},
        ] + [
            {'node': f'orca:os:pad_{i}:l1', 'role': 'builder', 'parent': 'role:os/lead',
             'project': 'os', 'status': 'idle', 'title': f'Quiet builder {i}'}
            for i in range(10)
        ] + [
            {'node': f'orca:demo-app:active_{i}:l1', 'role': 'builder', 'parent': 'role:demo-app/lead',
             'project': 'demo-app', 'status': 'you', 'title': f'Waiting meta {i}'}
            for i in range(12)
        ]

        # Real board._page_agents() writer output for 4-page working-count check (exact count = 3).
        writer_count_agents = board._page_agents([
            {'id': 'role:programme/director', 'who': 'Director', 'state': 'running', 'tab': 'working',
             'last_output_at': now - 20, 'output_observed_at': now},
            {'id': 'role:os/lead', 'who': 'os', 'project': 'os',
             'state': 'running', 'tab': 'working', 'last_output_at': now - 20, 'output_observed_at': now},
            {'id': 'orca:os:b1:l1', 'project': 'os', 'assigned_role': 'implementer',
             'state': 'working', 'last_output_at': now - 20, 'output_observed_at': now},
            {'id': 'orca:os:unassigned:l1', 'project': 'os',
             'state': 'working', 'last_output_at': now - 20, 'output_observed_at': now},
            {'id': 'orca:os:silent:l1', 'project': 'os', 'assigned_role': 'implementer',
             'state': 'working', 'last_output_at': now - 12 * 60, 'output_observed_at': now},
            {'id': 'orca:os:idle:l1', 'project': 'os', 'assigned_role': 'reviewer',
             'state': 'resting', 'last_output_at': now - 20, 'output_observed_at': now},
        ], build)

        comms_samples = agents_comms_samples()

        # Pair the Analyst Helper's board rows with its working/gone roster and real messages.
        with closing(_make_orca_db()) as conn:
            probe_working_roster, probe_gone_roster, probe_events = analyst_helper_comms(conn)
        with closing(_make_orca_db()) as conn:
            conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_new', 'Probe', 'term_coord')")
            conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('t_hid', 'run_new', 'Hidden', 'Role: Builder')")
            conn.execute(
                "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                "VALUES ('ctx_hidden', 'run_new', 't_hid', 'dispatched', 'term_coord', 'term_hid', '2026-12-03T08:10:00Z')",
            )
            conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle) VALUES ('ctx_hidden', 'ready', 'term_hid')")
            conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_hidden', 'resting')")
            resolver = live_feed.NodeResolver()
            conn.execute(
                "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, created_at) "
                "VALUES ('msg_hidden', 'run_new', 'term_coord', 'term_hid', 'HIDDEN_FOLDED_DISPATCH', 'dispatch', '2026-12-03T08:21:00Z')",
            )
            extra_events = {ev['summary']: ev for ev in live_feed.CommsTailer(None, conn=conn, resolver=resolver).poll()}

        mode_state = {'mode': 'normal', 'seq': 100, 'inbox_step': ''}
        pub_path = om_dir / 'om.json'

        def current_agents():
            m = mode_state['mode']
            if m == 'empty':
                return []
            if m == 'folded':
                return folded_agents
            if m == 'writer_count':
                return writer_count_agents
            if m == 'settled':
                return [dict(settled_workers[0], parent=row['parent'], lead=row['lead'])
                        if row['node'] == silent_fb_worker else row for row in normal_agents]
            return normal_agents

        def agents_tab():
            return {'agents': current_agents(), 'work': [{'id': 'os#788', 'item': 'Agents on template'}],
                    'build': dict(build)}

        def shared_board():
            step = mode_state['inbox_step']
            return {
                'agents': writer_count_agents if step == 'current-board-probe' else current_agents(),
                'work': [{'id': 'os#788', 'item': 'Agents on template', 'stage': 'working'}],
                'steps': [{'id': step, 'title': step, 'status': 'open',
                           'parts': [{'kind': 'instruction', 'text': 'Review the current board.'}]}] if step else [],
                'releases': [],
                'build': [dict(build)],
            }

        self.facade.om_tab = AsyncMock(side_effect=lambda _tab: agents_tab())
        self.facade.om_board = AsyncMock(side_effect=lambda *_args: shared_board())
        self.facade.om_answers = AsyncMock(return_value={'answers': [], 'coverage': 'complete', 'omitted_answers': 0})

        def publish_roster(agents_list, ts_iso):
            with patch.object(live_feed, '_iso_utc', return_value=ts_iso):
                roster_writer.publish(agents_list)

        def append_events(*evs):
            batch = []
            for ev in evs:
                mode_state['seq'] += 1
                batch.append({**ev, 'seq': mode_state['seq'], 'id': f'ev-{mode_state["seq"]}', 'replay': False})
            comms_writer.append_many(batch)

        async def on_sync(req):
            cmd = req.get('cmd')
            if cmd == 'set_mode':
                mode_state['mode'] = req['mode']
            elif cmd == 'set_inbox_step':
                mode_state['inbox_step'] = req['step']
            elif cmd == 'publish_roster_review':
                publish_roster([{'id': 'builder:ctx_new', 'dispatch_id': 'ctx_new', 'state': 'review'}], '2026-12-03T08:19:00Z')
            elif cmd == 'publish_roster_probe_gone':
                publish_roster(probe_gone_roster, live_feed._iso_utc(now))
            elif cmd == 'publish_roster_probe_working':
                publish_roster(probe_working_roster, live_feed._iso_utc(now + 1))
            elif cmd == 'expire_board':
                projection._atomic_publish(pub_path, {
                    'schema': projection.SCHEMA, 'generated_at': now - 600, 'tabs': {'agents': agents_tab()},
                })
            elif cmd == 'restore_board':
                pub_path.unlink()
            elif cmd == 'publish_comms_probe_late':
                label = req.get('label') or 'LATE_PROBE_DISPATCH'
                event = probe_events.get(label, probe_events['LATE_PROBE_DISPATCH'])
                append_events({**event, 'summary': label})
            elif cmd == 'reset_roster_live':
                publish_roster([], '2026-12-03T08:22:00Z')
            elif cmd == 'reset_comms_empty':
                comms_path.write_bytes(b'')
                publish_roster([], '2026-12-03T08:17:00Z')
            elif cmd == 'publish_comms_batch_stale_and_gone':
                append_events(
                    comms_samples['STALE_OLD_RUN_DONE'],
                    comms_samples['OLD_RUN_SHARED_WORKER'],
                    comms_samples['GONE_RECEIVER'],
                )
            elif cmd == 'publish_comms_batch_live':
                append_events(
                    comms_samples['LIVE_NEW_RUN_DONE'],
                    comms_samples['QUOTA_ESCALATION'],
                    comms_samples['DECISION_QUESTION'],
                )
            elif cmd == 'publish_comms_hidden_worker':
                append_events(extra_events['HIDDEN_FOLDED_DISPATCH'])
            return {'ok': True}

        with patch.object(server, 'OM_COMMS_PATH', comms_path), \
             patch.object(server, 'OM_ROSTER_PATH', roster_path), \
             patch.object(server, 'OM_PROJECTION_PATH', pub_path), \
             patch.object(server.om_core, 'TIME_ZONE', 'Asia/Shanghai'):
            report = await self._run_real_driver('real-live', {
                'socketPath': str(self.sock_path),
                'host': tbu.HOST,
                'login': tbu.LOGIN,
                'peer': tbu.PEER,
                'encodedLead': '/agents/' + quote('role:os/lead', safe=''),
                'routedWorker': routed_worker,
                'silentFallbackWorker': silent_fb_worker,
                'probeWorker': probe_worker,
                'longA': long_a,
                'longB': long_b,
                'longHan': long_han,
                'hiddenWorker': hidden_worker,
            }, on_sync, timeout=210)
        self.assertEqual(report.get('faults'), [], report)

    async def test_open_agents_survives_install_restart_and_shows_reload_when_expired(self):
        """Port of WarmPaintTests persisted-session install restart and 13h expiry Reload regression to /agents."""
        import time
        import types
        from unittest.mock import patch

        self.persist_sessions = True
        await self.restart_ui()
        om_dir = self.tmp / 'om'
        om_dir.mkdir(parents=True, exist_ok=True)
        build = {'snapshot_at': '2026-12-03T16:18:00+08:00', 'records_at': '2026-12-03T16:18:00+08:00', 'stale': False}
        agents_rows = [
            {'node': 'role:programme/director', 'role': 'director', 'status': 'working', 'agent': 'claude', 'model': 'opus', 'effort': 'med'},
            {'node': 'role:os/lead', 'role': 'lead', 'project': 'os', 'status': 'working', 'agent': 'claude', 'model': 'opus', 'effort': 'med'},
        ]
        self.facade.om_tab = AsyncMock(return_value={'agents': agents_rows, 'work': [], 'build': build})
        self.facade.om_board = AsyncMock(return_value={'agents': agents_rows, 'work': [], 'steps': [], 'releases': [], 'build': [build]})
        self.facade.om_answers = AsyncMock(return_value={'answers': [], 'coverage': 'complete', 'omitted_answers': 0})

        base_now = time.time()
        expiry_patch = None

        async def on_sync(req):
            nonlocal expiry_patch
            cmd = req.get('cmd')
            if cmd == 'restart_ui':
                await self.restart_ui()
            elif cmd == 'expire_session':
                expiry_patch = patch.object(web, 'time', types.SimpleNamespace(time=lambda: base_now + 13 * 3600))
                expiry_patch.start()
            return {'ok': True}

        try:
            with patch.object(server, 'OM_COMMS_PATH', om_dir / 'comms.ndjson'), \
                 patch.object(server, 'OM_ROSTER_PATH', om_dir / 'roster.json'):
                report = await self._run_real_driver('restart-expiry', {
                    'socketPath': str(self.sock_path),
                    'host': tbu.HOST,
                    'login': tbu.LOGIN,
                    'peer': tbu.PEER,
                    'encodedLead': '/agents/' + quote('role:os/lead', safe=''),
                }, on_sync, timeout=120)
        finally:
            if expiry_patch is not None:
                expiry_patch.stop()
        self.assertEqual(report.get('faults'), [], report)

    def test_903_real_writer_projection_readback_adapter_and_renderer_cold_load(self):
        """#903: real CommsTailer + CommsRingWriter -> board.tab_page -> projection publish/readback -> CEAgents adapter & renderer."""
        import datetime as dt
        import tempfile
        from contextlib import closing
        from unittest.mock import patch
        from om_work import board, live_feed, projection, wake
        from test_om_comms import _make_orca_db

        local = ZoneInfo(om_core.TIME_ZONE)
        now = dt.datetime(2026, 12, 6, 16, 20, tzinfo=local).timestamp()
        with tempfile.TemporaryDirectory(prefix='om-agents-903-') as tmp, closing(_make_orca_db()) as conn:
            root = pathlib.Path(tmp)
            comms_path = root / 'comms.ndjson'
            publish_path = root / 'om.json'
            state_dir = root / 'monitor'
            state_dir.mkdir()

            conn.execute(
                "INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_live', 'Agents log #903', 'term_coord')"
            )
            for idx in range(1, 9):
                sent = dt.datetime(2026, 12, 6, 16, idx, tzinfo=local)
                ts_utc = sent.astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
                conn.execute(
                    "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, priority, payload, sequence, created_at) "
                    "VALUES (?, 'run_live', 'term_lead', 'term_dir', ?, 'status', 'normal', '{}', ?, ?)",
                    (f'msg_{idx}', f'retained-{idx}', idx, ts_utc),
                )
            conn.commit()

            roles = [
                {'role': 'director', 'state': 'running', 'terminal': 'term_dir'},
                {'role': 'lead', 'project': 'os', 'state': 'running', 'terminal': 'term_lead'},
            ]
            tailer = live_feed.CommsTailer(None, conn=conn, resolver=live_feed.NodeResolver(roles))
            polled = tailer.poll()
            self.assertEqual(len(polled), 8)
            live_feed.CommsRingWriter(comms_path).append_many(polled)

            page_stub = {
                'agents': [
                    {'node': 'role:programme/director', 'role': 'director', 'status': 'working', 'handle': 'term_dir'},
                    {'node': 'role:os/lead', 'role': 'lead', 'project': 'os', 'status': 'working', 'handle': 'term_lead'},
                ],
                'work': [],
                'steps': [],
                'releases': [],
                'build': [{'snapshot_at': now, 'stale': False}],
            }
            admin = type('Admin', (), {'registered': (), 'store': None})()
            with patch.object(board, '_page_read', return_value=page_stub), \
                 patch.object(board, '_agents_page', return_value=page_stub), \
                 patch.object(board, 'first_work_view', return_value={'stale': False, 'work': []}), \
                 patch.object(projection, '_read_usage_projection', return_value={'stale': True, 'providers': [], 'per_day': []}), \
                 patch.object(projection, '_read_status_board', return_value=None), \
                 patch.object(projection, 'cached_sleeping_work', return_value={'total': 0, 'rows': [], 'complete': True}):
                projection.publish(
                    lambda: admin, publish_path=publish_path, state_dir=state_dir,
                    now=now, force=True, refresh_status=False, comms_path=comms_path,
                )

            fresh = projection.read_published(publish_path, now=now + 5.0)
            expired = projection.read_published(publish_path, now=now + projection.MAX_AGE_S + 30.0)
            self.assertNotIn('log', expired['tabs']['agents'])

            run_agents_node(
                self,
                f'const freshTab = {json.dumps(fresh["tabs"]["agents"])};\n'
                f'const expiredTab = {json.dumps(expired["tabs"]["agents"])};\n'
                + r"""
const adapted = CEAgents.adaptBoardToMap({ tab: freshTab }, { CEUI });
assert.equal(adapted.initialLog.length, 6);
assert.deepEqual(adapted.initialLog.map(r => r[4]), [
  'retained-8', 'retained-7', 'retained-6', 'retained-5', 'retained-4', 'retained-3',
]);
assert.deepEqual(adapted.initialLogMeta.map(m => [m.key, m.seq]), [
  ['msg_8', 8], ['msg_7', 7], ['msg_6', 6], ['msg_5', 5], ['msg_4', 4], ['msg_3', 3],
]);
const M = CEAM.amModel(adapted.data);
const logHtml = CEAgents.buildLogMarkup(CEUI, CEAM, M, adapted.initialLog);
assert.match(logHtml, /retained-8[\s\S]*retained-3/);
assert.doesNotMatch(logHtml, /retained-2/);
const leadDrawer = CEAgents.buildDrawerMarkup(CEUI, CEAM, M, 'role:os/lead', {
  metaMap: adapted.meta, issueNames: adapted.issueNames, logRows: adapted.initialLog, snapshotAt: adapted.snapshotAt,
});
assert.match(leadDrawer, /16:08 · retained-8/);
const dirDrawer = CEAgents.buildDrawerMarkup(CEUI, CEAM, M, 'director', {
  metaMap: adapted.meta, issueNames: adapted.issueNames, logRows: adapted.initialLog, snapshotAt: adapted.snapshotAt,
});
assert.match(dirDrawer, /No mail from this agent in this session\./);

const staleAdapted = CEAgents.adaptBoardToMap({ tab: expiredTab }, { CEUI });
assert.deepEqual(staleAdapted.initialLog, []);

// Malformed, gone, or stale log rows are strictly omitted by the adapter.
const malformedTab = {
  ...freshTab,
  log: [
    ['not-a-time', 'role:os/lead', 'status', '↑', 'bad time', 'bad1', 99],
    ['16:09', 'role:os/lead', 'bogus_kind', '↑', 'bad kind', 'bad2', 98],
    ['16:09', 'role:os/lead', 'status', '?', 'bad dir', 'bad3', 97],
    ['16:09', 'role:os/lead', 'status', '↑', 12345, 'bad4', 96],
    ['16:09', 'role:os/lead', 'status', '↑', 'bad key', 'ctrl\nkey', 95],
    ['16:09', 'role:os/lead', 'status', '↑', 'neg seq', 'bad6', -1],
    ['16:09', 'missing-node', 'status', '↑', 'unbound', 'bad7', 94],
    ['16:09', 'role:os/lead', 'status', '↑', 'valid row', 'ok1', 12],
  ],
};
const malAdapted = CEAgents.adaptBoardToMap({ tab: malformedTab }, { CEUI });
assert.deepEqual(malAdapted.initialLog, [['16:09', 'role:os/lead', 'status', '↑', 'valid row']]);
""",
            )

    async def test_903_real_server_retained_log_last_message_and_sse_replay_dedup(self):
        """#903: real App + published projection + real SSE replay dedup and monotone newest-first cap in Chromium."""
        import datetime as dt
        from unittest.mock import patch
        from om_work import board, live_feed, projection, wake
        from test_om_comms import _make_orca_db

        om_dir = self.tmp / 'om_903'
        om_dir.mkdir(parents=True, exist_ok=True)
        db_path = om_dir / 'orchestration.db'
        comms_path = om_dir / 'comms.ndjson'
        roster_path = om_dir / 'roster.json'
        publish_path = om_dir / 'om.json'
        state_dir = om_dir / 'monitor'
        state_dir.mkdir(parents=True, exist_ok=True)

        now = dt.datetime(2026, 12, 3, 16, 18, 0, tzinfo=board.CHINA).timestamp()
        from contextlib import closing
        with closing(_make_orca_db()) as conn:
            conn.execute(
                "INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_live', 'Agents log #903', 'term_coord')"
            )
            for idx in range(1, 11):
                ts_utc = f'2026-12-03T08:{idx:02d}:00Z'
                conn.execute(
                    "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, priority, payload, sequence, created_at) "
                    "VALUES (?, 'run_live', 'term_lead', 'term_dir', ?, 'status', 'normal', '{}', ?, ?)",
                    (f'msg_{idx}', f'retained-{idx}', idx, ts_utc),
                )
            conn.commit()

            roles = [
                {'role': 'director', 'state': 'running', 'terminal': 'term_dir'},
                {'role': 'lead', 'project': 'os', 'state': 'running', 'terminal': 'term_lead'},
            ]
            tailer = live_feed.CommsTailer(None, conn=conn, resolver=live_feed.NodeResolver(roles))
            ring = live_feed.CommsRingWriter(comms_path)
            ring.append_many(tailer.poll())

        orca_db_stub = self.tmp / 'orchestration.db'
        orca_db_stub.write_bytes(b'sqlite-stub')
        db_st = orca_db_stub.stat()
        roster_writer = live_feed.RosterWriter(roster_path)
        companion_path = wake.roster_state_path(roster_path)

        def publish_state(agents_rows, *, native_halted=False, use_roster=False):
            page_stub = {
                'agents': agents_rows,
                'work': [],
                'steps': [],
                'releases': [],
                'build': [{'snapshot_at': now, 'records_at': board._iso(now), 'stale': False}],
            }
            admin = type('Admin', (), {'registered': (), 'store': None})()
            pub_kwargs = {
                'publish_path': publish_path, 'state_dir': state_dir,
                'now': now, 'force': True, 'refresh_status': False, 'comms_path': comms_path,
                'native_halted': native_halted,
            }
            if use_roster:
                pub_kwargs['roster_path'] = roster_path
                pub_kwargs['orca_db'] = orca_db_stub
            roster_fixture = (nullcontext() if use_roster else
                              patch.object(wake, 'read_display_roster', return_value={'agents': [], 'at': board._iso(now)}))
            with patch.object(board, '_page_read', return_value=page_stub), \
                 patch.object(board, '_agents_page', return_value=page_stub), \
                 patch.object(board, 'first_work_view', return_value={'stale': False, 'work': []}), \
                 patch.object(projection, '_read_usage_projection', return_value={'stale': True, 'providers': [], 'per_day': []}), \
                 patch.object(projection, '_read_status_board', return_value=None), \
                 patch.object(projection, 'cached_sleeping_work', return_value={'total': 0, 'rows': [], 'complete': True}), \
                 roster_fixture:
                projection.publish(lambda: admin, **pub_kwargs)

        initial_agents = [
            {'node': 'role:programme/director', 'role': 'director', 'status': 'working', 'agent': 'claude', 'model': 'opus', 'effort': 'med', 'handle': 'term_dir'},
            {'node': 'role:os/lead', 'role': 'lead', 'project': 'os', 'status': 'working', 'agent': 'claude', 'model': 'opus', 'effort': 'med', 'handle': 'term_lead'},
        ]
        replaced_agents = [
            {'node': 'role:programme/director', 'role': 'director', 'status': 'working', 'agent': 'claude', 'model': 'opus', 'effort': 'med', 'handle': 'term_dir'},
            {'node': 'role:os/lead', 'role': 'lead', 'project': 'os', 'status': 'working', 'agent': 'claude', 'model': 'opus', 'effort': 'med', 'handle': 'term_lead_new'},
        ]
        fence_agents = [
            {'node': 'role:programme/director', 'role': 'director', 'status': 'working', 'agent': 'claude', 'model': 'opus', 'effort': 'med', 'handle': 'term_dir'},
            {'node': 'role:os/lead', 'role': 'lead', 'project': 'os', 'status': 'working', 'agent': 'claude', 'model': 'opus', 'effort': 'med', 'handle': 'term_lead_new'},
            {'node': 'orca:os:c1:p1', 'role': 'coordinator', 'parent': 'role:os/lead',
             'project': 'os', 'run': 'run_live', 'status': 'working', 'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'med', 'handle': 'term_coord'},
            {'node': 'builder:ctx_w', 'role': 'builder', 'parent': 'orca:os:c1:p1',
             'project': 'os', 'run': 'run_live', 'route_dispatch_id': 'ctx_w', 'model_source': 'Pod launch record',
             'status': 'working', 'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'med', 'handle': 'term_w'},
        ]
        companion_base_agents = [
            {'node': 'role:programme/director', 'role': 'director', 'status': 'working', 'agent': 'claude', 'model': 'opus', 'effort': 'med', 'handle': 'term_dir'},
            {'node': 'role:os/lead', 'role': 'lead', 'project': 'os', 'status': 'working', 'agent': 'claude', 'model': 'opus', 'effort': 'med', 'handle': 'term_lead_new'},
            {'node': 'orca:os:c1:p1', 'role': 'coordinator', 'parent': 'role:os/lead',
             'project': 'os', 'run': 'run_live', 'status': 'working', 'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'med', 'handle': 'term_coord'},
            {'node': 'orca:os:w_enr', 'role': 'builder', 'parent': 'orca:os:c1:p1',
             'project': 'os', 'status': 'working', 'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'med',
             'handle': 'term_enr', 'state_since': '2026-12-03T16:10:00+08:00'},
        ]
        publish_state(initial_agents, native_halted=False)

        self.facade.om_answers = AsyncMock(return_value={'answers': [], 'coverage': 'complete', 'omitted_answers': 0})

        dispatch_state: dict[str, object] = {}
        published_now: dict[str, float] = {'t': now + 5.0}
        stale_recovery_agents = [
            {'node': 'role:programme/director', 'role': 'director', 'status': 'working', 'agent': 'claude', 'model': 'opus', 'effort': 'med', 'handle': 'term_dir'},
            {'node': 'role:os/lead', 'role': 'lead', 'project': 'os', 'status': 'working', 'agent': 'claude', 'model': 'opus', 'effort': 'med', 'handle': 'term_lead_new'},
            {'node': 'orca:os:c1:p1', 'role': 'coordinator', 'parent': 'role:os/lead',
             'project': 'os', 'run': 'run_live', 'status': 'working', 'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'med', 'handle': 'term_coord'},
            {'node': 'builder:ctx_sr', 'role': 'builder', 'parent': 'orca:os:c1:p1',
             'project': 'os', 'run': 'run_live', 'route_dispatch_id': 'ctx_sr', 'model_source': 'Pod launch record',
             'status': 'working', 'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'med', 'handle': 'term_sr'},
        ]
        sr_state: dict[str, object] = {'round': 0, 'pad_seq': 0}

        def _append_sr_pads(count: int) -> int:
            lead_from = live_feed.make_node('lead:os', role='lead', label='os', handle='term_lead_new')
            lead_from['observed_handle'] = 'term_lead_new'
            dir_to = live_feed.make_node('director', role='director', label='★ Director', handle='term_dir')
            dir_to['observed_handle'] = 'term_dir'
            dtailer = sr_state['tailer']
            start_seq = max(int(dtailer.last_seq), int(sr_state['pad_seq']))
            batch = []
            for idx in range(1, count + 1):
                seq = start_seq + idx
                batch.append({
                    'seq': seq,
                    'id': f'msg_sr_pad_{seq}',
                    'ts': '2026-12-03T08:19:45Z',
                    'source': 'orca',
                    'kind': 'status',
                    'raw_type': 'status',
                    'priority': 'normal',
                    'replay': False,
                    'from': lead_from,
                    'to': dir_to,
                    'summary': f'sr-pad-{seq}',
                    'meta': {'run_id': 'run_live'},
                })
            ring.append_many(batch)
            last_seq = batch[-1]['seq']
            dtailer.last_seq = max(int(dtailer.last_seq), last_seq)
            sr_state['pad_seq'] = last_seq
            return last_seq

        async def on_sync(req):
            cmd = req.get('cmd')
            if cmd == 'append_live_event':
                from_node = live_feed.make_node('lead:os', role='lead', label='os', handle='term_lead')
                from_node['observed_handle'] = 'term_lead'
                to_node = live_feed.make_node('director', role='director', label='★ Director', handle='term_dir')
                to_node['observed_handle'] = 'term_dir'
                ring.append_many([{
                    'seq': 11,
                    'id': 'msg_11',
                    'ts': '2026-12-03T08:17:00Z',
                    'source': 'orca',
                    'kind': 'status',
                    'raw_type': 'status',
                    'priority': 'normal',
                    'replay': False,
                    'from': from_node,
                    'to': to_node,
                    'summary': 'live-11',
                    'meta': {'run_id': 'run_live'},
                }])
            elif cmd == 'publish_native_halted':
                publish_state(initial_agents, native_halted=True)
            elif cmd == 'publish_replaced_lead':
                # Append an old-writer-shaped pre-upgrade event lacking observed_handle but with substituted current handle.
                ring.append_many([{
                    'seq': 12,
                    'id': 'msg_legacy_replaced',
                    'ts': '2026-12-03T08:17:30Z',
                    'source': 'orca',
                    'kind': 'status',
                    'raw_type': 'status',
                    'priority': 'normal',
                    'replay': False,
                    'from': live_feed.make_node('lead:os', role='lead', label='os', handle='term_lead_new'),
                    'to': live_feed.make_node('director', role='director', label='★ Director', handle='term_dir'),
                    'summary': 'legacy-prior-occupant',
                    'meta': {'run_id': 'run_live'},
                }])
                publish_state(replaced_agents, native_halted=False)
            elif cmd == 'append_new_occupant_event':
                from_node = live_feed.make_node('lead:os', role='lead', label='os', handle='term_lead_new')
                from_node['observed_handle'] = 'term_lead_new'
                to_node = live_feed.make_node('director', role='director', label='★ Director', handle='term_dir')
                to_node['observed_handle'] = 'term_dir'
                ring.append_many([{
                    'seq': 13,
                    'id': 'msg_13',
                    'ts': '2026-12-03T08:18:00Z',
                    'source': 'orca',
                    'kind': 'status',
                    'raw_type': 'status',
                    'priority': 'normal',
                    'replay': False,
                    'from': from_node,
                    'to': to_node,
                    'summary': 'live-12-new',
                    'meta': {'run_id': 'run_live'},
                }])
            elif cmd == 'publish_fence_worker':
                dconn = _make_orca_db()
                self.addCleanup(dconn.close)
                dconn.execute(
                    "INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_live', 'Agents log #903', 'term_coord')"
                )
                dconn.execute(
                    "INSERT INTO tasks(id, run_id, task_title, display_name, spec) "
                    "VALUES ('task_w', 'run_live', 'Ready worker dispatch', 'Ready worker dispatch', 'Role: Builder')"
                )
                dconn.execute(
                    "INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle) "
                    "VALUES ('ctx_w', 'run_live', 'task_w', 'term_w', 'term_coord')"
                )
                dconn.commit()
                dtailer = live_feed.CommsTailer(
                    None, conn=dconn, resolver=live_feed.NodeResolver(roles), ring_path=comms_path,
                )
                self.assertEqual(dtailer.poll(), [])  # baseline empty worker_dispatches
                dconn.execute(
                    "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options, created_at, updated_at) "
                    "VALUES ('ctx_w', 'ready', 'term_w', '{\"profile\":\"build-fast\"}', '2026-12-03T08:18:50Z', '2026-12-03T08:18:50Z')"
                )
                dconn.commit()
                first_disp = dtailer.poll()
                self.assertEqual([e['id'] for e in first_disp], ['dispatch:ctx_w'])
                first_disp_seq = first_disp[0]['seq']
                ring.append_many(first_disp)
                dispatch_state['conn'] = dconn
                dispatch_state['tailer'] = dtailer
                dispatch_state['first_seq'] = first_disp_seq

                w_from = live_feed.make_node('builder:ctx_w', role='builder', label='Worker W', handle='term_w')
                w_from['observed_handle'] = 'term_w'
                c_to = live_feed.make_node('coordinator:run_live', role='coordinator', label='Coord', handle='term_coord')
                c_to['observed_handle'] = 'term_coord'
                same_sec_seq = first_disp_seq + 1
                ring.append_many([{
                    'seq': same_sec_seq,
                    'id': 'msg_worker_same_sec',
                    'ts': '2026-12-03T08:19:00Z',
                    'source': 'orca',
                    'kind': 'status',
                    'raw_type': 'status',
                    'priority': 'normal',
                    'replay': False,
                    'from': w_from,
                    'to': c_to,
                    'summary': 'worker-same-sec',
                    'meta': {'run_id': 'run_live', 'dispatch_id': 'ctx_w'},
                }])
                dtailer.last_seq = max(dtailer.last_seq, same_sec_seq)
                publish_state(fence_agents, native_halted=False)
                return {'ok': True, 'firstDispSeq': first_disp_seq}
            elif cmd == 'reenter_ready_worker_top50':
                dconn = dispatch_state['conn']
                dtailer = dispatch_state['tailer']
                # Push ctx_w out of top-50 window so CommsTailer prunes it from _seen_dispatches.
                for idx in range(1, 51):
                    dconn.execute(
                        "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options, created_at, updated_at) "
                        "VALUES (?, 'stopped', ?, '{}', '2026-12-03T08:19:10Z', '2026-12-03T08:19:10Z')",
                        (f'ctx_pad_{idx:02d}', f'term_pad_{idx:02d}'),
                    )
                dconn.commit()
                self.assertEqual(dtailer.poll(), [])
                # Ready worker re-enters top-50 with a bumped updated_at -> native duplicated synthesized dispatch ID with fresh seq.
                dconn.execute(
                    "UPDATE worker_dispatches SET updated_at = '2026-12-03T08:19:20Z' WHERE dispatch_id = 'ctx_w'"
                )
                dconn.commit()
                dup_disp = dtailer.poll()
                self.assertEqual([e['id'] for e in dup_disp], ['dispatch:ctx_w'])
                self.assertGreater(dup_disp[0]['seq'], dispatch_state['first_seq'])
                ring.append_many(dup_disp)
                return {'ok': True, 'dupSeq': dup_disp[0]['seq']}
            elif cmd == 'publish_roster_worker_gone':
                with patch.object(live_feed, '_iso_utc', return_value='2026-12-03T08:19:00Z'):
                    roster_writer.publish([{
                        'id': 'builder:ctx_w', 'role': 'builder', 'dispatch_id': 'ctx_w',
                        'run_id': 'run_live', 'handle': 'term_w', 'state': 'gone',
                    }])
            elif cmd == 'publish_companion_active':
                with patch.object(live_feed, '_iso_utc', return_value='2026-12-03T08:19:30Z'):
                    roster_writer.publish([
                        {
                            'id': 'builder:ctx_enr', 'role': 'builder', 'dispatch_id': 'ctx_enr',
                            'run_id': 'run_live', 'parent_id': 'coordinator:run_live', 'parent_handle': 'term_coord',
                            'handle': 'term_enr', 'state': 'working', 'pod_dispatch': True, 'label': 'Enriched worker',
                        },
                        {
                            'id': 'builder:ctx_res', 'role': 'builder', 'dispatch_id': 'ctx_res',
                            'run_id': 'run_live', 'parent_id': 'coordinator:run_live', 'parent_handle': 'term_coord',
                            'handle': 'term_res', 'state': 'working', 'pod_dispatch': True, 'label': 'Direct resident',
                        },
                    ])
                wake.write_roster_state(roster_path, status='ok', db_identity=[db_st.st_dev, db_st.st_ino])
                enr_from = live_feed.make_node('builder:ctx_enr', role='builder', label='Enriched worker', handle='term_enr')
                enr_from['observed_handle'] = 'term_enr'
                res_from = live_feed.make_node('builder:ctx_res', role='builder', label='Direct resident', handle='term_res')
                res_from['observed_handle'] = 'term_res'
                c_to = live_feed.make_node('coordinator:run_live', role='coordinator', label='Coord', handle='term_coord')
                c_to['observed_handle'] = 'term_coord'
                ring.append_many([
                    {
                        'seq': 17, 'id': 'msg_enr_roster', 'ts': '2026-12-03T08:19:20Z', 'source': 'orca', 'kind': 'status',
                        'raw_type': 'status', 'priority': 'normal', 'replay': False,
                        'from': enr_from, 'to': c_to, 'summary': 'enriched-roster-msg',
                        'meta': {'run_id': 'run_live', 'dispatch_id': 'ctx_enr'},
                    },
                    {
                        'seq': 18, 'id': 'msg_res_direct', 'ts': '2026-12-03T08:19:30Z', 'source': 'orca', 'kind': 'status',
                        'raw_type': 'status', 'priority': 'normal', 'replay': False,
                        'from': res_from, 'to': c_to, 'summary': 'resident-msg',
                        'meta': {'run_id': 'run_live', 'dispatch_id': 'ctx_res'},
                    },
                ])
                publish_state(companion_base_agents, native_halted=False, use_roster=True)
            elif cmd == 'drop_companion':
                companion_path.unlink(missing_ok=True)
            elif cmd == 'prepare_stale_recovery':
                sr_conn = _make_orca_db()
                self.addCleanup(sr_conn.close)
                sr_conn.execute(
                    "INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_live', 'Agents log #903 stale recovery', 'term_coord')"
                )
                sr_conn.execute(
                    "INSERT INTO tasks(id, run_id, task_title, display_name, spec) "
                    "VALUES ('task_sr', 'run_live', 'Stale recovery dispatch', 'Stale recovery dispatch', 'Role: Builder')"
                )
                sr_conn.execute(
                    "INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle) "
                    "VALUES ('ctx_sr', 'run_live', 'task_sr', 'term_sr', 'term_coord')"
                )
                sr_conn.commit()
                sr_tailer = live_feed.CommsTailer(
                    None, conn=sr_conn, resolver=live_feed.NodeResolver(roles), ring_path=comms_path,
                )
                self.assertEqual(sr_tailer.poll(), [])
                sr_conn.execute(
                    "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options, created_at, updated_at) "
                    "VALUES ('ctx_sr', 'ready', 'term_sr', '{\"profile\":\"build-fast\"}', '2026-12-03T08:19:40Z', '2026-12-03T08:19:40Z')"
                )
                sr_conn.commit()
                first_sr = sr_tailer.poll()
                self.assertEqual([e['id'] for e in first_sr], ['dispatch:ctx_sr'])
                first_sr_seq = first_sr[0]['seq']
                ring.append_many(first_sr)
                sr_from = live_feed.make_node('builder:ctx_sr', role='builder', label='Worker SR', handle='term_sr')
                sr_from['observed_handle'] = 'term_sr'
                c_to = live_feed.make_node('coordinator:run_live', role='coordinator', label='Coord', handle='term_coord')
                c_to['observed_handle'] = 'term_coord'
                init_msg_seq = first_sr_seq + 1
                ring.append_many([{
                    'seq': init_msg_seq,
                    'id': 'msg_sr_initial',
                    'ts': '2026-12-03T08:19:42Z',
                    'source': 'orca',
                    'kind': 'status',
                    'raw_type': 'status',
                    'priority': 'normal',
                    'replay': False,
                    'from': sr_from,
                    'to': c_to,
                    'summary': 'sr-before-stale',
                    'meta': {'run_id': 'run_live', 'dispatch_id': 'ctx_sr'},
                }])
                sr_tailer.last_seq = max(sr_tailer.last_seq, init_msg_seq)
                sr_state['conn'] = sr_conn
                sr_state['tailer'] = sr_tailer
                sr_state['first_seq'] = first_sr_seq
                sr_state['pad_seq'] = init_msg_seq
                published_now['t'] = now + 5.0
                publish_state(stale_recovery_agents, native_halted=False)
                return {'ok': True, 'firstSeq': first_sr_seq, 'initMsgSeq': init_msg_seq}
            elif cmd == 'set_stale_snapshot':
                published_now['t'] = now + projection.MAX_AGE_S + 30.0
            elif cmd == 'push_sr_past_tail_and_recover':
                last_pad_seq = _append_sr_pads(31)
                published_now['t'] = now + 5.0
                publish_state(stale_recovery_agents, native_halted=False)
                return {'ok': True, 'lastPadSeq': last_pad_seq}
            elif cmd == 'reenter_sr_worker_top50':
                sr_conn = sr_state['conn']
                sr_tailer = sr_state['tailer']
                sr_round = int(sr_state['round']) + 1
                sr_state['round'] = sr_round
                pad_ts = f'2026-12-03T08:{20 + sr_round:02d}:10Z'
                bump_ts = f'2026-12-03T08:{20 + sr_round:02d}:20Z'
                for idx in range(1, 51):
                    sr_conn.execute(
                        "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options, created_at, updated_at) "
                        "VALUES (?, 'stopped', ?, '{}', ?, ?)",
                        (f'ctx_sr_pad_{sr_round}_{idx:02d}', f'term_sr_pad_{sr_round}_{idx:02d}', pad_ts, pad_ts),
                    )
                sr_conn.commit()
                self.assertEqual(sr_tailer.poll(), [])
                sr_conn.execute(
                    "UPDATE worker_dispatches SET updated_at = ? WHERE dispatch_id = 'ctx_sr'",
                    (bump_ts,),
                )
                sr_conn.commit()
                dup_sr = sr_tailer.poll()
                self.assertEqual([e['id'] for e in dup_sr], ['dispatch:ctx_sr'])
                self.assertGreater(dup_sr[0]['seq'], sr_state['first_seq'])
                ring.append_many(dup_sr)
                sr_state['pad_seq'] = max(int(sr_state['pad_seq']), dup_sr[0]['seq'])
                return {'ok': True, 'dupSeq': dup_sr[0]['seq']}
            elif cmd == 'append_sr_new_signal':
                sr_tailer = sr_state['tailer']
                next_seq = max(int(sr_tailer.last_seq), int(sr_state['pad_seq'])) + 1
                sr_from = live_feed.make_node('builder:ctx_sr', role='builder', label='Worker SR', handle='term_sr')
                sr_from['observed_handle'] = 'term_sr'
                c_to = live_feed.make_node('coordinator:run_live', role='coordinator', label='Coord', handle='term_coord')
                c_to['observed_handle'] = 'term_coord'
                ring.append_many([{
                    'seq': next_seq,
                    'id': f'msg_sr_new_{next_seq}',
                    'ts': '2026-12-03T08:25:00Z',
                    'source': 'orca',
                    'kind': 'status',
                    'raw_type': 'status',
                    'priority': 'normal',
                    'replay': False,
                    'from': sr_from,
                    'to': c_to,
                    'summary': 'sr-independent-new',
                    'meta': {'run_id': 'run_live', 'dispatch_id': 'ctx_sr'},
                }])
                sr_tailer.last_seq = max(int(sr_tailer.last_seq), next_seq)
                sr_state['pad_seq'] = next_seq
                return {'ok': True, 'newSeq': next_seq}
            return {'ok': True}

        with patch.object(server, 'OM_COMMS_PATH', comms_path), \
             patch.object(server, 'OM_ROSTER_PATH', roster_path), \
             patch.object(server.App, '_om_published', lambda _self: projection.read_published(publish_path, now=published_now['t'])):
            report = await self._run_real_driver('retained-log', {
                'socketPath': str(self.sock_path),
                'host': tbu.HOST,
                'login': tbu.LOGIN,
                'peer': tbu.PEER,
                'encodedLead': '/agents/' + quote('role:os/lead', safe=''),
                'encodedWorker': '/agents/' + quote('builder:ctx_w', safe=''),
                'encodedResident': '/agents/' + quote('builder:ctx_res', safe=''),
                'encodedSrWorker': '/agents/' + quote('builder:ctx_sr', safe=''),
            }, on_sync, timeout=150)
        self.assertEqual(report.get('faults'), [], report)

    def test_903_adapter_historical_handles_dispatch_provenance_and_unbound_aliases(self):
        """#903 a3 findings 1, 2 & 3: JS adapter rejects historical handles and unbound aliases while accepting valid native dispatches and launches."""
        from om_work import live_feed
        from test_om_comms import _make_orca_db

        with closing(_make_orca_db()) as conn:
            conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_live', 'Slice 903', 'term_coord_curr')")
            conn.execute("INSERT INTO run_coordinator_handles(run_id, terminal_handle) VALUES ('run_live', 'term_coord_old')")
            conn.execute("INSERT INTO run_coordinator_handles(run_id, terminal_handle) VALUES ('run_live', 'term_coord_curr')")
            for tid, cid, title, role_line, handle, prof in (
                ('task_a', 'ctx_a', 'Builder A', 'Role: Builder', 'term_b_curr', 'build-fast'),
                ('task_b', 'ctx_b', 'Reviewer B', 'Role: Reviewer', 'term_rev_b', 'review-fast'),
            ):
                conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES (?, 'run_live', ?, ?)", (tid, title, role_line))
                conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle) VALUES (?, 'run_live', ?, ?, 'term_coord_curr')", (cid, tid, handle))
                conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options, created_at, updated_at) VALUES (?, 'ready', ?, ?, '2026-12-06T08:00:00Z', '2026-12-06T08:00:00Z')",
                             (cid, handle, json.dumps({'profile': prof})))
            conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, sequence, created_at) "
                         "VALUES ('m_old_coord', 'run_live', 'term_coord_old', 'term_dir', 'old coord', 'status', 1, '2026-12-06T08:01:00Z')")
            conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, sequence, created_at) "
                         "VALUES ('m_curr_coord', 'run_live', 'term_coord_curr', 'term_dir', 'curr coord', 'status', 2, '2026-12-06T08:02:00Z')")
            conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, payload, sequence, created_at) "
                         "VALUES ('m_old_done', 'run_live', 'term_b_old', 'term_coord_curr', 'old done', 'worker_done', '{\"outcome\":\"succeeded\"}', 3, '2026-12-06T08:03:00Z')")
            conn.execute("INSERT INTO message_dispatch_provenance(message_id, dispatch_id, task_id) VALUES ('m_old_done', 'ctx_a', 'task_a')")
            conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, sequence, created_at) "
                         "VALUES ('m_a_to_b', 'run_live', 'term_b_curr', 'term_rev_b', 'review patch', 'dispatch', 4, '2026-12-06T08:04:00Z')")
            conn.execute("INSERT INTO message_dispatch_provenance(message_id, dispatch_id, task_id) VALUES ('m_a_to_b', 'ctx_a', 'task_a')")
            conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, sequence, created_at) "
                         "VALUES ('m_alias', 'run_live', 'run:run_live', 'term_dir', 'legacy alias', 'status', 5, '2026-12-06T08:05:00Z')")
            conn.commit()
            resolver = live_feed.NodeResolver([{'role': 'director', 'terminal_handle': 'term_dir'}])
            tailer = live_feed.CommsTailer(None, conn=conn, resolver=resolver)
            events = {e['id']: e for e in tailer.poll()}
            conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('task_c', 'run_live', 'Reviewer C', 'Role: Reviewer')")
            conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle) VALUES ('ctx_c', 'run_live', 'task_c', 'term_rev_c', 'term_coord_curr')")
            conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options, created_at, updated_at) "
                         "VALUES ('ctx_c', 'ready', 'term_rev_c', '{\"profile\":\"review-fast\"}', '2026-12-06T08:06:00Z', '2026-12-06T08:06:00Z')")
            conn.commit()
            for e in tailer.poll():
                events[e['id']] = e

        run_agents_node(self, f'const events = {json.dumps(events)};\n' + r"""
const payload = {
  agents: [
    { node: 'role:programme/director', role: 'director', status: 'working', handle: 'term_dir' },
    { node: 'role:os/lead', role: 'lead', project: 'os', status: 'working', handle: 'term_lead' },
    { node: 'orca:os:c1:p1', role: 'coordinator', parent: 'role:os/lead', project: 'os', run: 'run_live', status: 'working', handle: 'term_coord_curr' },
    { node: 'builder:ctx_a', role: 'builder', parent: 'orca:os:c1:p1', project: 'os', dispatch_id: 'ctx_a', run: 'run_live', status: 'working', handle: 'term_b_curr' },
    { node: 'reviewer:ctx_b', role: 'reviewer', parent: 'orca:os:c1:p1', project: 'os', dispatch_id: 'ctx_b', run: 'run_live', status: 'working', handle: 'term_rev_b' },
    { node: 'reviewer:ctx_c', role: 'reviewer', parent: 'orca:os:c1:p1', project: 'os', dispatch_id: 'ctx_c', run: 'run_live', status: 'working', handle: 'term_rev_c' },
  ],
  build: { snapshot_at: '2026-12-06T16:20:00+08:00', stale: false },
};
const out = CEAgents.adaptBoardToMap(payload, { CEUI });
assert.equal(CEAgents.adaptCommsEvent(events['m_old_coord'], out.lookup).primaryId, null);
assert.equal(CEAgents.adaptCommsEvent(events['m_curr_coord'], out.lookup).primaryId, 'orca:os:c1:p1');
assert.equal(CEAgents.adaptCommsEvent(events['m_old_done'], out.lookup).primaryId, null);
assert.equal(CEAgents.adaptCommsEvent(events['m_a_to_b'], out.lookup).primaryId, 'reviewer:ctx_b');
assert.equal(CEAgents.adaptCommsEvent(events['m_alias'], out.lookup).primaryId, null);
assert.equal(CEAgents.adaptCommsEvent(events['dispatch:ctx_c'], out.lookup).primaryId, 'reviewer:ctx_c');

// #903 a4: replay/historical attribution requires actual observed_handle matching current handle;
// legacy resolved-only rows (missing observed_handle, matching fallback handle) are omitted.
const stripObs = ep => {
  const copy = { ...ep };
  delete copy.observed_handle;
  return copy;
};
const legacyCoordReplay = {
  ...events['m_curr_coord'],
  id: 'legacy_coord_replay',
  replay: true,
  from: stripObs(events['m_curr_coord'].from),
  to: stripObs(events['m_curr_coord'].to),
};
const legacyWorkerReplay = {
  ...events['m_a_to_b'],
  id: 'legacy_worker_replay',
  replay: true,
  from: stripObs(events['m_a_to_b'].from),
  to: stripObs(events['m_a_to_b'].to),
};
const legacyLeadReplay = {
  seq: 50, id: 'legacy_lead_replay', ts: '2026-12-06T08:07:00Z', source: 'orca', kind: 'status', replay: true,
  from: { id: 'lead:os', role: 'lead', handle: 'term_lead' },
  to: { id: 'director', role: 'director', handle: 'term_dir' },
  summary: 'legacy lead', meta: {},
};
const forgedStandingSynthReplay = {
  seq: 51, id: 'forged_standing_synth', ts: '2026-12-06T08:07:10Z', source: 'orca_dispatch', kind: 'dispatch', replay: true,
  from: { id: 'director', role: 'director', handle: 'term_dir' },
  to: { id: 'lead:os', role: 'lead', handle: 'term_lead' },
  summary: 'forged standing', meta: {},
};
assert.equal(CEAgents.adaptCommsEvent(legacyCoordReplay, out.lookup).primaryId, null);
assert.equal(CEAgents.adaptCommsEvent(legacyWorkerReplay, out.lookup).primaryId, null);
assert.equal(CEAgents.adaptCommsEvent(legacyLeadReplay, out.lookup).primaryId, null);
assert.equal(CEAgents.adaptCommsEvent(forgedStandingSynthReplay, out.lookup).primaryId, null);

// New-writer replay events with actual observed_handle and valid synthesized launches remain attributed.
assert.equal(CEAgents.adaptCommsEvent({ ...events['m_curr_coord'], replay: true }, out.lookup).primaryId, 'orca:os:c1:p1');
assert.equal(CEAgents.adaptCommsEvent({ ...events['m_a_to_b'], replay: true }, out.lookup).primaryId, 'reviewer:ctx_b');
assert.equal(CEAgents.adaptCommsEvent({ ...events['dispatch:ctx_c'], replay: true }, out.lookup).primaryId, 'reviewer:ctx_c');

// Missing current handle on standing/reused seat: observed_handle alone is not a match on replay,
// while live non-replay packets and valid synthesized launches keep working.
const missingHandlePayload = {
  ...payload,
  agents: payload.agents.map(a => (
    a.node === 'role:os/lead' || a.node === 'orca:os:c1:p1' || a.node === 'reviewer:ctx_c'
      ? { ...a, handle: '' }
      : a
  )),
};
const missingOut = CEAgents.adaptBoardToMap(missingHandlePayload, { CEUI });
const leadNewWriterEv = {
  seq: 52, id: 'lead_new_writer', ts: '2026-12-06T08:07:20Z', source: 'orca', kind: 'dispatch',
  from: { id: 'director', role: 'director', handle: 'term_dir', observed_handle: 'term_dir' },
  to: { id: 'lead:os', role: 'lead', handle: 'term_lead', observed_handle: 'term_lead' },
  summary: 'lead ping', meta: {},
};
assert.equal(CEAgents.adaptCommsEvent({ ...leadNewWriterEv, replay: true }, missingOut.lookup).primaryId, null);
assert.equal(CEAgents.adaptCommsEvent({ ...events['m_curr_coord'], replay: true }, missingOut.lookup).primaryId, null);
assert.equal(CEAgents.adaptCommsEvent({ ...leadNewWriterEv, replay: false }, missingOut.lookup).toId, 'role:os/lead');
assert.equal(CEAgents.adaptCommsEvent({ ...leadNewWriterEv, replay: false }, missingOut.lookup).primaryId, null);
// #903 a6 finding 2-3: missing current handle omits synthesized launch too.
assert.equal(CEAgents.adaptCommsEvent({ ...events['dispatch:ctx_c'], replay: true }, missingOut.lookup).primaryId, null);
assert.equal(CEAgents.adaptCommsEvent({ ...events['dispatch:ctx_c'], replay: false }, missingOut.lookup).primaryId, null);

// #903 a6 finding 5: short-reconnect replay:false legacy resolved-only rows are omitted from Log attribution,
// while existing train live packet routing (fromId/toId) remains unaffected.
const legacyLeadShortReconnect = { ...legacyLeadReplay, replay: false };
const legacyLeadAdapted = CEAgents.adaptCommsEvent(legacyLeadShortReconnect, out.lookup);
assert.equal(legacyLeadAdapted.primaryId, null);
assert.equal(legacyLeadAdapted.fromId, 'role:os/lead');
assert.equal(legacyLeadAdapted.toId, 'director');
const legacyCoordShortReconnect = { ...legacyCoordReplay, replay: false };
const legacyCoordAdapted = CEAgents.adaptCommsEvent(legacyCoordShortReconnect, out.lookup);
assert.equal(legacyCoordAdapted.primaryId, null);
assert.equal(legacyCoordAdapted.fromId, 'orca:os:c1:p1');

// #903 a6/a7: roster-enriched Board row (dispatch_id without route_dispatch_id) and companion-lost
// resident row (source: 'resident roster', status: 'unknown') are never admitted to Log attribution,
// including cached initial rows, metadata-free replay, and live events.
const rosterPayload = {
  agents: [
    ...payload.agents,
    { node: 'orca:os:w_enr', role: 'builder', parent: 'orca:os:c1:p1', project: 'os', dispatch_id: 'ctx_enr', run: 'run_live', status: 'working', handle: 'term_enr' },
    { node: 'orca:os:w_pod', role: 'reviewer', parent: 'orca:os:c1:p1', project: 'os', route_dispatch_id: 'ctx_pod', dispatch_id: 'ctx_pod', run: 'run_live', status: 'working', handle: 'term_pod' },
    { node: 'builder:ctx_res_ok', role: 'builder', parent: 'orca:os:c1:p1', project: 'os', dispatch_id: 'ctx_res_ok', run: 'run_live', status: 'working', state: 'working', source: 'resident roster', handle: 'term_res_ok' },
    { node: 'builder:ctx_res_lost', role: 'builder', parent: 'orca:os:c1:p1', project: 'os', dispatch_id: 'ctx_res_lost', run: 'run_live', status: 'unknown', state: 'unknown', source: 'resident roster', handle: 'term_res_lost' },
  ],
  log: [
    ['16:15', 'orca:os:w_enr', 'status', '↑', 'cached enriched exact node', 'm_c_enr_node', 65],
    ['16:14', 'builder:ctx_enr', 'status', '↑', 'cached enriched dispatch', 'm_c_enr_ctx', 64],
    ['16:13', 'builder:ctx_res_lost', 'status', '↑', 'cached lost resident', 'm_c_res_lost', 63],
    ['16:12', 'builder:ctx_res_ok', 'status', '↑', 'cached live resident', 'm_c_res_ok', 62],
    ['16:11', 'orca:os:w_pod', 'status', '↑', 'cached pod anchored', 'm_c_pod', 61],
    ['16:10', 'role:os/lead', 'status', '↑', 'cached lead control', 'm_c_lead', 60],
  ],
  build: payload.build,
};
const rosterOut = CEAgents.adaptBoardToMap(rosterPayload, { CEUI });
assert.deepEqual(
  rosterOut.initialLog.map(r => r[1]),
  ['builder:ctx_res_ok', 'orca:os:w_pod', 'role:os/lead'],
);
const enrEv = {
  seq: 60, id: 'm_enr', ts: '2026-12-06T08:08:00Z', source: 'orca', kind: 'status', replay: true,
  from: { id: 'builder:ctx_enr', role: 'builder', handle: 'term_enr', observed_handle: 'term_enr' },
  to: { id: 'coordinator:run_live', role: 'coordinator', handle: 'term_coord_curr', observed_handle: 'term_coord_curr' },
  summary: 'enriched via roster', meta: { run_id: 'run_live', dispatch_id: 'ctx_enr' },
};
const enrDirectNoMetaEv = {
  seq: 66, id: 'm_enr_direct', ts: '2026-12-06T08:08:05Z', source: 'orca', kind: 'status', replay: true,
  from: { id: 'orca:os:w_enr', role: 'builder', handle: 'term_enr', observed_handle: 'term_enr' },
  to: { id: 'coordinator:run_live', role: 'coordinator', handle: 'term_coord_curr', observed_handle: 'term_coord_curr' },
  summary: 'enriched exact node metadata-free', meta: {},
};
const podEv = {
  seq: 61, id: 'm_pod', ts: '2026-12-06T08:08:10Z', source: 'orca', kind: 'status', replay: true,
  from: { id: 'reviewer:ctx_pod', role: 'reviewer', handle: 'term_pod', observed_handle: 'term_pod' },
  to: { id: 'coordinator:run_live', role: 'coordinator', handle: 'term_coord_curr', observed_handle: 'term_coord_curr' },
  summary: 'pod anchored', meta: { run_id: 'run_live', dispatch_id: 'ctx_pod' },
};
const resLostEv = {
  seq: 62, id: 'm_res_lost', ts: '2026-12-06T08:08:20Z', source: 'orca', kind: 'status', replay: true,
  from: { id: 'builder:ctx_res_lost', role: 'builder', handle: 'term_res_lost', observed_handle: 'term_res_lost' },
  to: { id: 'coordinator:run_live', role: 'coordinator', handle: 'term_coord_curr', observed_handle: 'term_coord_curr' },
  summary: 'resident lost', meta: { run_id: 'run_live', dispatch_id: 'ctx_res_lost' },
};
const resLostNoMetaEv = {
  seq: 67, id: 'm_res_lost_nometa', ts: '2026-12-06T08:08:25Z', source: 'orca', kind: 'status', replay: true,
  from: { id: 'builder:ctx_res_lost', role: 'builder', handle: 'term_res_lost', observed_handle: 'term_res_lost' },
  to: { id: 'coordinator:run_live', role: 'coordinator', handle: 'term_coord_curr', observed_handle: 'term_coord_curr' },
  summary: 'resident lost metadata-free', meta: {},
};
assert.equal(CEAgents.adaptCommsEvent(enrEv, rosterOut.lookup).primaryId, null);
assert.equal(CEAgents.adaptCommsEvent({ ...enrEv, replay: false }, rosterOut.lookup).primaryId, null);
assert.equal(CEAgents.adaptCommsEvent(enrDirectNoMetaEv, rosterOut.lookup).primaryId, null);
assert.equal(CEAgents.adaptCommsEvent({ ...enrDirectNoMetaEv, replay: false }, rosterOut.lookup).primaryId, null);
assert.equal(CEAgents.adaptCommsEvent(podEv, rosterOut.lookup).primaryId, 'orca:os:w_pod');
assert.equal(CEAgents.adaptCommsEvent(resLostEv, rosterOut.lookup).primaryId, null);
assert.equal(CEAgents.adaptCommsEvent({ ...resLostEv, replay: false }, rosterOut.lookup).primaryId, null);
assert.equal(CEAgents.adaptCommsEvent(resLostNoMetaEv, rosterOut.lookup).primaryId, null);
assert.equal(CEAgents.adaptCommsEvent({ ...resLostNoMetaEv, replay: false }, rosterOut.lookup).primaryId, null);
// Unattributed live event still carries loose logWho/logLabel and receiver toId for packet delivery, while primaryId stays null.
const unattrLiveEv = {
  seq: 68, id: 'm_unattr_live', ts: '2026-12-06T08:08:30Z', source: 'orca', kind: 'status', replay: false,
  from: { id: 'builder:ctx_unknown_ext', role: 'builder', label: 'External builder', handle: 'term_ext', observed_handle: 'term_ext' },
  to: { id: 'coordinator:run_live', role: 'coordinator', handle: 'term_coord_curr', observed_handle: 'term_coord_curr' },
  summary: 'external live update', meta: {},
};
const unattrAdapted = CEAgents.adaptCommsEvent(unattrLiveEv, rosterOut.lookup);
assert.equal(unattrAdapted.primaryId, null);
assert.equal(unattrAdapted.toId, 'orca:os:c1:p1');
assert.equal(unattrAdapted.logWho, 'builder:ctx_unknown_ext');
assert.equal(unattrAdapted.logLabel, 'External builder');

// #903 a6 finding 4: native departure fence prunes matching initialLog rows on later fresh snapshots
// while preserving unrelated retained rows.
const departed = new Set();
const withSnapLog = {
  ...payload,
  log: [
    ['16:15', 'builder:ctx_a', 'status', '↑', 'worker a msg', 'm_wa', 70],
    ['16:14', 'role:os/lead', 'status', '↑', 'lead msg', 'm_ld', 69],
  ],
};
const snapBeforeFence = CEAgents.adaptBoardToMap(withSnapLog, { CEUI });
const fencedNow = CEAgents.fenceDepartedReceivers(snapBeforeFence, {
  agents: [{ id: 'builder:ctx_a', role: 'builder', dispatch_id: 'ctx_a', run_id: 'run_live', state: 'gone' }],
}, departed);
assert.deepEqual(fencedNow, ['builder:ctx_a']);
assert.deepEqual(snapBeforeFence.initialLog.map(r => r[1]), ['role:os/lead']);
assert.equal(CEAgents.adaptCommsEvent({ ...events['m_curr_coord'], replay: true }, snapBeforeFence.lookup).primaryId, 'orca:os:c1:p1');
""")

    def test_waiting_on_state_scopes_to_configured_owner_and_falls_back_when_unset(self):
        run_agents_node(self, r"""
// Without an explicit owner name (default 'owner' fallback), waiting-on-<name> still maps to 'you'.
assert.equal(CEAgents.validateState('waiting-on-j3w1').st, 'you');
assert.equal(CEAgents.validateState('waiting-on-owner').st, 'you');
assert.equal(CEAgents.validateState('you').st, 'you');

// With an explicit owner name, only that owner (plus generic 'waiting-on-owner'/'you') maps to 'you';
// unrelated waiting-on-* states such as waiting-on-ci must stay unknown.
const prevCeui = globalThis.window.CEUI;
try {
  globalThis.window.CEUI = { ...prevCeui, deployment: { ...prevCeui.deployment, owner: 'alex' } };
  assert.equal(CEAgents.validateState('waiting-on-alex').st, 'you');
  assert.equal(CEAgents.validateState('waiting-on-owner').st, 'you');
  assert.equal(CEAgents.validateState('you').st, 'you');
  assert.equal(CEAgents.validateState('waiting-on-ci').st, 'unknown');
  assert.equal(CEAgents.validateState('waiting-on-j3w1').st, 'unknown');
} finally {
  globalThis.window.CEUI = prevCeui;
}
""")


if __name__ == '__main__':
    unittest.main()
