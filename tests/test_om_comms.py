"""Mocked unit tests for Live Real-Time Comms SSE Backend (Wave 3 B6)."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import tempfile
import time
import types
import unittest
from contextlib import asynccontextmanager, closing
from unittest.mock import patch

import support  # noqa: F401
from om_work import live_feed as comms
from om_browser_ui import server as ui_server


def _make_orca_db() -> sqlite3.Connection:
    """In-memory SQLite fixture matching Orca's exact orchestration.db schema."""
    conn = sqlite3.connect(':memory:')
    conn.executescript("""
        CREATE TABLE runs (
          id TEXT PRIMARY KEY,
          objective TEXT NOT NULL,
          home_database TEXT NOT NULL DEFAULT 'this_database',
          coordinator_handle TEXT,
          coordinator_pane_key TEXT,
          consumer_generation INTEGER NOT NULL DEFAULT 0,
          legacy INTEGER NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL DEFAULT (datetime('now')),
          updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE TABLE run_coordinator_handles (
          run_id TEXT NOT NULL,
          terminal_handle TEXT NOT NULL,
          first_bound_at TEXT NOT NULL DEFAULT (datetime('now')),
          PRIMARY KEY (run_id, terminal_handle)
        );
        CREATE TABLE tasks (
          id TEXT PRIMARY KEY,
          run_id TEXT NOT NULL DEFAULT 'run_legacy_local',
          parent_id TEXT,
          created_by_terminal_handle TEXT,
          task_title TEXT,
          display_name TEXT,
          spec TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending',
          deps TEXT NOT NULL DEFAULT '[]',
          result TEXT,
          created_at TEXT NOT NULL DEFAULT (datetime('now')),
          completed_at TEXT
        );
        CREATE TABLE dispatch_contexts (
          id TEXT PRIMARY KEY,
          run_id TEXT NOT NULL DEFAULT 'run_legacy_local',
          task_id TEXT NOT NULL,
          assignee_handle TEXT,
          creator_handle TEXT,
          creator_dispatch_id TEXT,
          status TEXT NOT NULL DEFAULT 'dispatched',
          created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE TABLE worker_dispatches (
          dispatch_id TEXT PRIMARY KEY,
          runtime_epoch TEXT,
          state TEXT NOT NULL DEFAULT 'starting',
          stage TEXT NOT NULL DEFAULT 'accepted',
          worktree_id TEXT,
          agent_terminal_handle TEXT,
          start_options TEXT NOT NULL DEFAULT '{}',
          last_error TEXT,
          created_at TEXT NOT NULL DEFAULT (datetime('now')),
          updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE TABLE messages (
          id TEXT NOT NULL,
          run_id TEXT NOT NULL DEFAULT 'run_legacy_local',
          delivery_contract TEXT NOT NULL DEFAULT 'current_delivery',
          from_handle TEXT NOT NULL,
          to_handle TEXT NOT NULL,
          subject TEXT NOT NULL,
          body TEXT NOT NULL DEFAULT '',
          type TEXT NOT NULL DEFAULT 'status',
          priority TEXT NOT NULL DEFAULT 'normal',
          thread_id TEXT,
          payload TEXT,
          read INTEGER NOT NULL DEFAULT 0,
          sequence INTEGER PRIMARY KEY AUTOINCREMENT,
          created_at TEXT NOT NULL DEFAULT (datetime('now')),
          delivered_at TEXT
        );
        CREATE TABLE message_dispatch_provenance (
          message_id TEXT PRIMARY KEY,
          dispatch_id TEXT NOT NULL,
          task_id TEXT NOT NULL
        );
        CREATE TABLE worker_presence (
          dispatch_id TEXT PRIMARY KEY,
          presence TEXT NOT NULL,
          generation INTEGER NOT NULL DEFAULT 1,
          updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
    """)
    return conn


class ScrubAndClassificationTests(unittest.TestCase):
    def test_scrub_subject_redacts_secrets_and_caps_140_chars(self):
        dirty = 'Deploy with token ghp_1234567890abcdef1234567890 and\nnewline ' + ('x' * 200)
        clean = comms.scrub_subject(dirty)
        self.assertNotIn('ghp_1234567890abcdef1234567890', clean)
        self.assertNotIn('\n', clean)
        self.assertLessEqual(len(clean), 140)
        self.assertTrue(clean.endswith('…'))

    def test_all_nine_canonical_kinds_and_heartbeat_filtered(self):
        director = comms.make_node('director', role='director', label='★ Director')
        coord = comms.make_node('coordinator:run_1', role='coordinator', label='om-renovation')
        reviewer = comms.make_node('reviewer:ctx_r', role='reviewer', label='review-deep')
        builder = comms.make_node('builder:ctx_b', role='builder', label='build-deep')
        owner = comms.OWNER_NODE

        self.assertIsNone(comms.classify_kind('heartbeat', builder, coord, 'ping'))
        self.assertEqual(comms.classify_kind('dispatch', director, coord, 'start wave 3'), 'command')
        self.assertEqual(comms.classify_kind('dispatch', coord, builder, 'build b6'), 'dispatch')
        self.assertEqual(comms.classify_kind('status', builder, coord, 'tests 9/12'), 'status')
        self.assertEqual(comms.classify_kind('worker_done', builder, coord, 'built clean', {'outcome': 'succeeded'}), 'done')
        self.assertEqual(comms.classify_kind('merge_ready', coord, director, 'ready to merge'), 'done')
        self.assertEqual(comms.classify_kind('worker_done', reviewer, coord, 'PASS: clean', {'outcome': 'succeeded'}), 'review_pass')
        self.assertEqual(comms.classify_kind('worker_done', reviewer, coord, 'FAIL: 2 findings', {'outcome': 'succeeded'}), 'review_fail')
        self.assertEqual(comms.classify_kind('question', builder, coord, 'which seam?'), 'question')
        self.assertEqual(comms.classify_kind('escalation', coord, director, 'blocked on db'), 'escalation')
        self.assertEqual(comms.classify_kind('worker_done', builder, coord, 'crashed', {'outcome': 'failed'}), 'escalation')
        self.assertEqual(comms.classify_kind('status', owner, director, 'go ahead'), 'owner_reply')


class SqliteTailerAndResolutionTests(unittest.TestCase):
    def test_dynamic_worker_resolution_never_emits_body_and_synthesizes_dispatch(self):
        conn = _make_orca_db()
        conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_1', 'OM Renovation', 'term_coord')")
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('task_b1', 'run_1', 'build-deep · B6', 'spec')")
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle) "
                     "VALUES ('ctx_b1', 'run_1', 'task_b1', 'term_builder', 'term_coord')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                     "VALUES ('ctx_b1', 'ready', 'term_builder', ?)",
                     (json.dumps({'profile': 'build-deep', 'agent': 'antigravity', 'launch': {
                         'requested': {'agent': 'antigravity', 'model': 'gemini-4-neon-high', 'effort': None},
                         'effective': {'agent': 'antigravity', 'model': 'gemini-4-neon-high', 'effort': None}}}),))
        conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, payload) "
                     "VALUES ('msg_1', 'run_1', 'term_dir', 'term_coord', '[review-cap:a3] Wave 3 B6 go', "
                     "'TOP_SECRET_RAW_BODY_VALUE', 'dispatch', '{}')")
        conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, payload) "
                     "VALUES ('msg_2', 'run_1', 'term_builder', 'run:run_1', 'Built SSE backend', 'NEVER_LEAK_THIS_BODY', 'worker_done', ?)",
                     (json.dumps({'outcome': 'succeeded'}),))
        conn.execute("INSERT INTO message_dispatch_provenance(message_id, dispatch_id, task_id) VALUES ('msg_2', 'ctx_b1', 'task_b1')")
        conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type) "
                     "VALUES ('msg_hb', 'run_1', 'term_builder', 'run:run_1', 'alive', 'hb', 'heartbeat')")
        conn.commit()

        resolver = comms.NodeResolver([{
            'role': 'director', 'terminal_handle': 'term_dir',
            'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium',
        }])
        tailer = comms.CommsTailer(None, conn=conn, resolver=resolver)
        events = tailer.poll()
        # First poll emits initial messages (heartbeat filtered) and baselines existing dispatches without re-emitting
        self.assertEqual(len(events), 2)

        # Never leak raw body anywhere in serialized events
        serialized = json.dumps(events)
        self.assertNotIn('TOP_SECRET_RAW_BODY_VALUE', serialized)
        self.assertNotIn('NEVER_LEAK_THIS_BODY', serialized)

        by_id = {e['id']: e for e in events}
        self.assertEqual(by_id['msg_1']['kind'], 'command')
        self.assertEqual(by_id['msg_1']['summary'], '[review-cap:a3] Wave 3 B6 go')
        self.assertEqual(by_id['msg_1']['from']['role'], 'director')
        self.assertEqual(by_id['msg_1']['from']['pool'], 'claude-max')
        self.assertEqual(by_id['msg_1']['from']['handle'], 'term_dir')
        self.assertEqual(by_id['msg_1']['to']['role'], 'coordinator')
        self.assertEqual(by_id['msg_1']['to']['handle'], 'term_coord')
        self.assertEqual(by_id['msg_1']['meta']['msg_seq'], 1)

        self.assertEqual(by_id['msg_2']['kind'], 'done')
        self.assertEqual(by_id['msg_2']['from']['id'], 'builder:ctx_b1')
        self.assertEqual(by_id['msg_2']['from']['handle'], 'term_builder')
        self.assertEqual(by_id['msg_2']['from']['agent'], 'antigravity')
        self.assertEqual(by_id['msg_2']['from']['model'], 'gemini-4-neon')
        self.assertEqual(by_id['msg_2']['from']['effort'], 'high')
        self.assertEqual(by_id['msg_2']['from']['pool'], 'agy-gemini')
        self.assertEqual(by_id['msg_2']['from']['parent_id'], 'coordinator:run_1')
        self.assertEqual(by_id['msg_2']['to']['handle'], 'term_coord')
        self.assertEqual(by_id['msg_2']['meta']['msg_seq'], 2)

        # Incremental poll sees zero duplicates, then picks up a new review_pass message + brand-new dispatch
        self.assertEqual(tailer.poll(), [])
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) "
                     "VALUES ('task_r1', 'run_1', '[review-cap:a3] review-deep · B6', 'spec')")
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle) "
                     "VALUES ('ctx_r1', 'run_1', 'task_r1', 'term_rev', 'term_coord')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                     "VALUES ('ctx_r1', 'ready', 'term_rev', ?)",
                     (json.dumps({'profile': 'review-deep', 'agent': 'antigravity', 'launch': {
                         'effective': {'agent': 'antigravity', 'model': 'claude-opus-5-5', 'effort': 'high'}}}),))
        conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, payload) "
                     "VALUES ('msg_3', 'run_1', 'term_rev', 'term_coord', 'PASS — zero findings', 'body', 'worker_done', ?)",
                     (json.dumps({'outcome': 'succeeded'}),))
        conn.commit()
        nxt = tailer.poll()
        kinds = {e['kind'] for e in nxt}
        self.assertEqual(kinds, {'review_pass', 'dispatch'})
        dispatch_ev = next(e for e in nxt if e['kind'] == 'dispatch')
        self.assertEqual(dispatch_ev['to']['id'], 'reviewer:ctx_r1')
        self.assertEqual(dispatch_ev['to']['handle'], 'term_rev')
        self.assertEqual(dispatch_ev['summary'], 'review-deep · B6')
        self.assertEqual(dispatch_ev['to']['label'], '[review-cap:a3] review-deep · B6')
        self.assertEqual((dispatch_ev['to']['model'], dispatch_ev['to']['effort'], dispatch_ev['to']['pool']),
                         ('claude-opus-5-5', 'high', 'agy-claude'))

    def test_director_without_a_role_record_has_no_invented_route(self):
        node = comms.NodeResolver().resolve('director')
        self.assertEqual((node['agent'], node['model'], node['effort'], node['pool']), ('', '', '', ''))

    def test_launch_route_reads_the_effective_then_requested_route_and_leaves_gaps(self):
        self.assertEqual(comms.launch_route({'launch': {'effective': {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'},
                                                        'requested': {'agent': 'codex', 'model': 'x', 'effort': 'y'}}}),
                         ('claude', 'claude-opus-5-5', 'high'))
        self.assertEqual(comms.launch_route(json.dumps({'launch': {'requested': {'agent': 'claude', 'model': None, 'effort': None}}})),
                         ('claude', '', ''))
        self.assertEqual(comms.launch_route({'agent': 'antigravity', 'model': 'not-read-from-here'}), ('antigravity', '', ''))
        self.assertEqual(comms.launch_route('not json'), ('', '', ''))
        # an Antigravity worker launched without a model has no known pool
        self.assertEqual(comms.make_node('worker:ctx', agent='antigravity')['pool'], '')
        self.assertEqual(comms.make_node('worker:ctx', agent='antigravity', model='gemini-4-neon-high')['pool'], 'agy-gemini')
        self.assertEqual(comms.make_node('worker:ctx', agent='claude')['pool'], 'claude-max')

    def test_reused_worker_handle_is_run_scoped_and_ambiguous_recipient_stays_unresolved(self):
        conn = _make_orca_db()
        self.addCleanup(conn.close)
        for rid, obj, ch in (
            ('run_old', 'Old run', 'term_coord_old'),
            ('run_new', 'New run', 'term_coord_new'),
            ('run_dup', 'Dup handle run', 'term_coord_dup'),
            ('run_other', 'Unrelated run', 'term_coord_other'),
        ):
            conn.execute('INSERT INTO runs(id, objective, coordinator_handle) VALUES (?, ?, ?)', (rid, obj, ch))

        # Two dispatches in different Runs share one worker assignee handle (`term_shared`).
        # Two dispatches in the SAME Run (`run_dup`) also share one handle (`term_dup`).
        dispatches = (
            ('ctx_old', 'run_old', 't_old', 'term_coord_old', 'term_shared', 'Old worker'),
            ('ctx_new', 'run_new', 't_new', 'term_coord_new', 'term_shared', 'New worker'),
            ('ctx_dup_a', 'run_dup', 't_dup_a', 'term_coord_dup', 'term_dup', 'Dup worker A'),
            ('ctx_dup_b', 'run_dup', 't_dup_b', 'term_coord_dup', 'term_dup', 'Dup worker B'),
        )
        def add_dispatch(ctx, rid, tid, creator, assignee, title):
            conn.execute('INSERT INTO tasks(id, run_id, task_title, spec) VALUES (?, ?, ?, ?)',
                         (tid, rid, title, 'Role: Builder'))
            conn.execute(
                "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle) "
                "VALUES (?, ?, ?, 'dispatched', ?, ?)",
                (ctx, rid, tid, creator, assignee),
            )
            conn.execute(
                "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle) VALUES (?, 'ready', ?)",
                (ctx, assignee),
            )

        for dispatch in dispatches[:-1]:
            add_dispatch(*dispatch)
        conn.execute(
            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type) "
            "VALUES ('m_unique', 'run_dup', 'term_coord_dup', 'term_dup', 'FORMERLY_UNIQUE', 'dispatch')",
        )
        conn.commit()
        tailer = comms.CommsTailer(None, conn=conn, resolver=comms.NodeResolver())
        self.assertEqual(tailer.poll()[0]['to']['id'], 'builder:ctx_dup_a')
        add_dispatch(*dispatches[-1])

        messages = (
            ('m_old', 'run_old', 'term_coord_old', 'term_shared', 'OLD_RUN_TO_SHARED', 'dispatch'),
            ('m_new', 'run_new', 'term_coord_new', 'term_shared', 'NEW_RUN_TO_SHARED', 'dispatch'),
            ('m_dup', 'run_dup', 'term_coord_dup', 'term_dup', 'SAME_RUN_AMBIGUOUS', 'dispatch'),
            ('m_other', 'run_other', 'term_coord_other', 'term_shared', 'OTHER_RUN_UNBOUND', 'dispatch'),
            ('m_norun', '', 'term_coord_old', 'term_shared', 'NO_RUN_AMBIGUOUS', 'dispatch'),
        )
        for mid, rid, fh, th, subj, kind in messages:
            conn.execute(
                "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type) VALUES (?, ?, ?, ?, ?, ?)",
                (mid, rid, fh, th, subj, kind),
            )
        conn.commit()

        events = tailer.poll()
        by_subj = {ev['summary']: ev for ev in events}
        self.assertEqual(by_subj['OLD_RUN_TO_SHARED']['to']['id'], 'builder:ctx_old')
        self.assertEqual(by_subj['NEW_RUN_TO_SHARED']['to']['id'], 'builder:ctx_new')
        self.assertEqual(by_subj['SAME_RUN_AMBIGUOUS']['to']['id'], 'system')
        self.assertEqual(by_subj['OTHER_RUN_UNBOUND']['to']['id'], 'system')
        self.assertEqual(by_subj['NO_RUN_AMBIGUOUS']['to']['id'], 'system')


class RosterTests(unittest.TestCase):
    def _db(self):
        conn = _make_orca_db()
        conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_dir', 'Director', 'term_dir')")
        rows = [
            # (ctx, context status, worker state, presence, creator, assignee, title)
            ('ctx_live', 'dispatched', 'ready', 'working', 'term_dir', 'term_live', 'build-deep · map'),
            ('ctx_rest', 'dispatched', 'ready', 'resting', 'term_live', 'term_rest', 'scout · search API'),
            ('ctx_gone', 'dispatched', 'ready', 'gone', 'term_dir', 'term_gone', 'review-deep · lost tab'),
            ('ctx_start', 'dispatched', 'starting', None, 'term_dir', 'term_start', 'review-deep · next'),
            ('ctx_done', 'completed', 'succeeded', 'gone', 'term_dir', 'term_done', 'closed run worker'),
            ('ctx_aband', 'dispatched', 'abandoned', 'gone', 'term_dir', 'term_ab', 'abandoned worker'),
            ('ctx_fail', 'failed', 'failed', None, 'term_dir', 'term_fail', 'failed worker'),
        ]
        for i, (ctx, status, state, presence, creator, assignee, title) in enumerate(rows):
            conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES (?, 'run_dir', ?, 'spec')", (f't_{ctx}', title))
            conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle, status, created_at) "
                         "VALUES (?, 'run_dir', ?, ?, ?, ?, ?)", (ctx, f't_{ctx}', assignee, creator, status, f'2026-11-27 01:0{i}:00'))
            conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES (?, ?, ?, ?)",
                         (ctx, state, assignee, json.dumps({'launch': {'effective': {'agent': 'antigravity', 'model': 'gemini-4-neon-high', 'effort': None}}})))
            if presence:
                conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES (?, ?)", (ctx, presence))
        # a dispatch Orca has accepted but not started yet: queued
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('t_q', 'run_dir', 'queued scout', 'spec')")
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle, status, created_at) "
                     "VALUES ('ctx_q', 'run_dir', 't_q', NULL, 'term_dir', 'pending', '2026-11-27 01:09:00')")
        conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, created_at) "
                     "VALUES ('m1', 'run_dir', 'term_live', 'term_dir', 'tests 9 of 12', 'SECRET_BODY', 'status', '2026-11-27 01:05:00')")
        conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, created_at) "
                     "VALUES ('m2', 'run_dir', 'term_live', 'term_dir', 'alive', 'hb', 'heartbeat', '2026-11-27 01:06:00')")
        conn.commit()
        return conn

    def test_only_unsettled_dispatches_with_their_real_creator_route_and_state(self):
        resolver = comms.NodeResolver([{'role': 'director', 'terminal': 'term_dir',
                                        'effective_route': {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'}}])
        conn = self._db()
        self.addCleanup(conn.close)
        agents = comms.live_roster(conn, resolver)
        by = {a['dispatch_id']: a for a in agents}
        # settled, closed, failed and abandoned work never appears
        self.assertEqual(list(by), ['ctx_live', 'ctx_rest', 'ctx_gone', 'ctx_start', 'ctx_q'])
        live = by['ctx_live']
        self.assertEqual((live['id'], live['role'], live['handle'], live['parent_handle'], live['parent_id']),
                         ('builder:ctx_live', 'builder', 'term_live', 'term_dir', 'director'))
        self.assertEqual((live['agent'], live['model'], live['effort'], live['pool']), ('antigravity', 'gemini-4-neon', 'high', 'agy-gemini'))
        self.assertEqual((live['state'], live['since'], live['said'], live['said_at']),
                         ('working', '2026-11-27T01:00:00Z', 'tests 9 of 12', '2026-11-27T01:05:00Z'))
        self.assertEqual(by['ctx_rest']['parent_id'], 'builder:ctx_live', 'a worker dispatched by a worker hangs from it')
        self.assertEqual([by[k]['state'] for k in ('ctx_rest', 'ctx_gone', 'ctx_start', 'ctx_q')], ['resting', 'gone', 'starting', 'queued'])
        self.assertNotIn('SECRET_BODY', json.dumps(agents))

    def test_dispatch_endpoint_preserves_the_same_task_title_as_the_card(self):
        conn = self._db()
        self.addCleanup(conn.close)
        title = '[issue-539-v5:a47] build-fast · gpt-6.2-sol/medium · #539 R7 Gateway retirement'
        conn.execute("UPDATE tasks SET task_title = ? WHERE id = 't_ctx_live'", (title,))
        resolver = comms.NodeResolver()
        card = next(row for row in comms.live_roster(conn, resolver) if row['dispatch_id'] == 'ctx_live')
        endpoint = resolver.resolve('dispatch:ctx_live', conn)
        self.assertEqual(endpoint['label'], card['label'])
        self.assertEqual(endpoint['label'], title)

    def test_roster_splits_only_antigravity_effort_suffixes(self):
        conn = self._db()
        self.addCleanup(conn.close)
        codex = {'agent': 'codex', 'model': 'gpt-5.1-codex-max', 'effort': None}
        conn.execute('UPDATE worker_dispatches SET start_options = ? WHERE dispatch_id = ?',
                     (json.dumps({'launch': {'effective': codex}}), 'ctx_rest'))
        agents = {row['dispatch_id']: row for row in comms.live_roster(conn, comms.NodeResolver())}
        for dispatch, model, effort in (('ctx_rest', 'gpt-5.1-codex-max', ''),
                                         ('ctx_live', 'gemini-4-neon', 'high')):
            with self.subTest(dispatch=dispatch):
                row = agents[dispatch]
                self.assertEqual((row['model'], row['effort']), (model, effort))
                (options,) = conn.execute('SELECT start_options FROM worker_dispatches WHERE dispatch_id = ?',
                                          (dispatch,)).fetchone()
                self.assertEqual(comms.observed_worker_launch(json.loads(options)),
                                 {'agent': row['agent'], 'model': model, 'effort': effort})

    def test_role_comes_from_the_tasks_own_role_line_and_never_names_a_standing_role(self):
        conn = _make_orca_db()
        self.addCleanup(conn.close)
        conn.execute('CREATE TABLE worker_dock_facts (dispatch_id TEXT PRIMARY KEY, model TEXT)')
        specs = [
            ('ctx_d', 'Agent Map: finish (live comms, acceptance, Director, UI)',
             'Role: UI designer and implementer (Claude Opus) for OS 5.0.1, continuing ' + 'x' * 200, None, None),
            ('ctx_b', 'Round 2: remove the remaining compat items', 'Do it.', {'agent': 'antigravity', 'model': None},
             'gemini-4-neon-high'),
            ('ctx_c', 'Director inbox follow-up', 'spec', {'agent': 'claude', 'model': 'claude-sonnet-5-5', 'effort': 'medium'},
             'claude-opus-5-5'),
        ]
        for ctx, title, spec, route, dock in specs:
            conn.execute("INSERT INTO tasks(id, task_title, spec) VALUES (?, ?, ?)", ('t_' + ctx, title, spec))
            conn.execute("INSERT INTO dispatch_contexts(id, task_id, assignee_handle, creator_handle) VALUES (?, ?, ?, 'term_dir')",
                         (ctx, 't_' + ctx, 'term_' + ctx))
            options = {'resolvedWorktreeId': 'wt::/home/j3w1/worktrees/os/om-501',
                       'launch': {'effective': route or {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'}}}
            conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                         "VALUES (?, 'ready', ?, ?)", (ctx, 'term_' + ctx, json.dumps(options)))
            if dock:
                conn.execute('INSERT INTO worker_dock_facts VALUES (?, ?)', (ctx, dock))
        by = {a['dispatch_id']: a for a in comms.live_roster(conn, comms.NodeResolver())}
        # the dispatcher's own Role: line wins; a title alone cannot prove a standing role
        self.assertEqual([by[k]['role'] for k in ('ctx_d', 'ctx_b', 'ctx_c')], ['designer', 'builder', 'worker'])
        self.assertEqual(by['ctx_d']['worktree'], '/home/j3w1/worktrees/os/om-501')
        # no launch model: the worker dock's model, with its effort suffix split, and its source named
        self.assertEqual((by['ctx_b']['model'], by['ctx_b']['effort'], by['ctx_b']['pool'], by['ctx_b']['route_source']),
                         ('gemini-4-neon', 'high', 'agy-gemini', 'Orca worker dock'))
        # a launch model is never replaced by the dock's
        self.assertEqual((by['ctx_c']['model'], by['ctx_c']['route_source']), ('claude-sonnet-5-5', 'Orca launch route'))
        for name in ('director', 'lead'):
            self.assertNotEqual(comms._infer_role('', 'Director lead ' + name), name)

    @staticmethod
    def _pod_packet(obj: str, aid: str, role: str, body: str, *, profile: str | None = None,
                    base: str = 'c8682ef8b319b9ae71b286be33177d590c396133', in_folder: bool = False) -> str:
        """Build a realistic Pod packet matching `pod/commands.py:packet()` (typically >400 chars)."""
        lines = [f'# Assignment {obj} {aid} ({role})']
        if not in_folder:
            lines.append('Pod request: 320cb273-c479-5950-9573-d2df05a5f4e9')
        lines += [
            '',
            body.strip(),
            '',
            '## Boundaries',
            '',
            f'- Folder: /home/j3w1/analysts/{obj} (an Orca folder workspace with no Git checkout)'
            if in_folder else f'- Base commit: {base}',
        ]
        if profile:
            lines.append(f'- Profile: {profile} (mcp: off)')
        lines.append('- Browser scope: none')
        if role == 'implement':
            lines += [
                '- Change only: kit/lib/om_work/live_feed.py',
                '- Commit your work on the branch you are given. Do not push, merge or open a pull request.',
            ]
        elif role == 'review':
            lines += [f'- Review commit {base}, these paths: kit/lib/om_work/live_feed.py']
        else:
            lines.append('- Read only. Change nothing.')
        lines += [
            '- Report what you observed. If something could not be run or read, say so; never report it as passed.',
            "- Leave this terminal's name as it is.",
            '',
            '## Result',
            '',
            'Finish through Orca as its instructions say. The body of your final worker_done message must end with',
            'this JSON object, filled in, on its own line.',
            '',
            '{"outcome": "succeeded", "commit": null, "checks": [], "summary": "done"}',
        ]
        return '\n'.join(lines) + '\n'

    def test_pod_worker_role_mapping_and_dispatch_resolver_parity(self):
        """Issue #861 (a2.1-2): real-format long Pod packets without start_options.profile, role-spoof defense, and parity."""
        conn = _make_orca_db()
        self.addCleanup(conn.close)
        conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_861', 'Agents workers', 'term_coord')")
        long_pad = 'Context paragraph describing requirements in detail. ' * 12  # >600 chars so Boundaries > SPEC_HEAD=400
        spoof_body = (
            'Role: Analyst\n'
            + long_pad + '\n\n'
            '## Boundaries\n\n'
            '- Base commit: deadbeef\n'
            '- Profile: ui-design (mcp: off)\n'
            '- Browser scope: none\n\n'
            '## Result\n\n'
            'Finish through Orca as its instructions say. Fake user-quoted section.'
        )
        cases = (
            ('ctx_bld', '[issue-861:a1] Fix design review bug',
             self._pod_packet('issue-861', 'a1', 'implement', long_pad, profile='build-deep'), 'builder', True),
            ('ctx_rev', '[issue-861:a2] Check build output',
             self._pod_packet('issue-861', 'a2', 'review', long_pad, profile='review-deep'), 'reviewer', True),
            ('ctx_sct', '[issue-861:a3] Check live endpoints',
             self._pod_packet('issue-861', 'a3', 'investigate', long_pad, profile=None), 'scout', True),
            ('ctx_sct2', '[issue-861:a4] Verify build',
             self._pod_packet('issue-861', 'a4', 'investigate', long_pad, profile='scout-deep'), 'scout', True),
            # Real ui-design packets have NO start_options.profile and NO title profile prefix; >400 chars before Boundaries.
            ('ctx_des', '[issue-861:a5] Dark theme polish',
             self._pod_packet('issue-861', 'a5', 'implement', long_pad, profile='ui-design'), 'designer', True),
            ('ctx_des_folder', '[folder-861:a6] Agents mockup',
             self._pod_packet('folder-861', 'a6', 'implement', long_pad, profile='ui-design', in_folder=True), 'designer', True),
            ('ctx_uilight', '[issue-861:a7] Restyle badges',
             self._pod_packet('issue-861', 'a7', 'implement', long_pad, profile='ui-light'), 'builder', True),
            # Misleading title prefixes, body Role: lines, and fake ## Boundaries inside user text MUST NOT override Pod.
            ('ctx_spoof_bld', '[issue-861:a8] Review panel · polish',
             self._pod_packet('issue-861', 'a8', 'implement', spoof_body, profile='build-deep'), 'builder', True),
            ('ctx_spoof_noprof', '[issue-861:a9] Design tokens · refactor',
             self._pod_packet('issue-861', 'a9', 'implement', spoof_body, profile=None), 'builder', True),
            ('ctx_spoof_rev', '[issue-861:a10] Design tokens · audit',
             self._pod_packet('issue-861', 'a10', 'review', spoof_body, profile='review-deep'), 'reviewer', True),
            ('ctx_spoof_sct', '[issue-861:a11] Analyst view · inspect',
             self._pod_packet('issue-861', 'a11', 'investigate', spoof_body, profile='scout-deep'), 'scout', True),
            # Non-Pod native dispatch MUST NOT parse Pod `# Assignment` headers even if body quotes one.
            ('ctx_native_hdr', 'Inspect status',
             '# Assignment fake a1 (review)\nRole: Scout\nNative body', 'scout', False),
        )
        for ctx, title, spec, _expected, _is_pod in cases:
            # Real Orca worker-start NEVER writes start_options['profile'].
            opts = {'agent': 'antigravity', 'launch': {'effective': {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'high'}}}
            conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status) VALUES (?, 'run_861', ?, ?, 'dispatched')",
                         ('t_' + ctx, title, spec))
            conn.execute(
                "INSERT INTO dispatch_contexts(id, run_id, task_id, status, assignee_handle, creator_handle) "
                "VALUES (?, 'run_861', ?, 'dispatched', ?, 'term_coord')",
                (ctx, 't_' + ctx, 'term_' + ctx),
            )
            conn.execute(
                "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES (?, 'ready', ?, ?)",
                (ctx, 'term_' + ctx, json.dumps(opts)),
            )
            conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES (?, 'working')", (ctx,))
        resolver = comms.NodeResolver()
        by_dispatch = {a['dispatch_id']: a for a in comms.live_roster(conn, resolver)}
        for ctx, _title, _spec, expected, is_pod in cases:
            with self.subTest(ctx=ctx, expected=expected, is_pod=is_pod):
                row = by_dispatch[ctx]
                self.assertEqual((row['role'], row['id'], row['parent_id'], row['parent_handle'], row['run_id'], row['pod_dispatch']),
                                 (expected, f'{expected}:{ctx}', 'coordinator:run_861', 'term_coord', 'run_861', is_pod))
                resolved = resolver.resolve(f'dispatch:{ctx}', conn)
                self.assertEqual((resolved['role'], resolved['id']), (expected, f'{expected}:{ctx}'))

    def test_coordinator_replacement_native_origin_and_partial_settled_bindings(self):
        """Issue #861 (a2.3, a2.4, a2.6): replacement rebind, native origin in non-ready states, and partial/settled rejection."""
        conn = _make_orca_db()
        self.addCleanup(conn.close)
        conn.execute('ALTER TABLE dispatch_contexts ADD COLUMN origin_ref TEXT')
        conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_rep', 'Replaced coord', 'term_new')")
        conn.execute("INSERT INTO run_coordinator_handles(run_id, terminal_handle) VALUES ('run_rep', 'term_old')")
        conn.execute("INSERT INTO run_coordinator_handles(run_id, terminal_handle) VALUES ('run_rep', 'term_new')")
        conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_cleared', 'Cleared coord', NULL)")
        conn.execute("INSERT INTO run_coordinator_handles(run_id, terminal_handle) VALUES ('run_cleared', 'term_dead')")

        spec = self._pod_packet('issue-861', 'a1', 'implement', 'Real long body. ' * 30, profile='ui-design')
        opts = json.dumps({'agent': 'claude', 'launch': {'effective': {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'}}})

        # 1. Pre-replacement worker dispatched by verified historical coordinator -> rebinds to runs.coordinator_handle ('term_new').
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status) VALUES ('t_pre', 'run_rep', '[issue-861:a1] Design', ?, 'dispatched')", (spec,))
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, assignee_handle, creator_handle) VALUES ('ctx_pre', 'run_rep', 't_pre', 'dispatched', 'term_pre', 'term_old')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES ('ctx_pre', 'ready', 'term_pre', ?)", (opts,))
        conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_pre', 'working')")

        # 2. Unverified creator handle -> parent_id stays empty (fail closed).
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status) VALUES ('t_unv', 'run_rep', '[issue-861:a1] Rogue', ?, 'dispatched')", (spec,))
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, assignee_handle, creator_handle) VALUES ('ctx_unv', 'run_rep', 't_unv', 'dispatched', 'term_unv', 'term_rogue')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES ('ctx_unv', 'ready', 'term_unv', ?)", (opts,))
        conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_unv', 'working')")

        # 3. Cleared coordinator_handle (NULL) -> parent_handle stays '' (never falls back to old handle).
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status) VALUES ('t_clr', 'run_cleared', '[issue-861:a1] Cleared', ?, 'dispatched')", (spec,))
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, assignee_handle, creator_handle) VALUES ('ctx_clr', 'run_cleared', 't_clr', 'dispatched', 'term_clr', 'term_dead')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES ('ctx_clr', 'ready', 'term_clr', ?)", (opts,))
        conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_clr', 'working')")

        # 4. Native bot-item origin in 'starting' state with spoofed Pod packet -> native_origin=True, pod_dispatch=False, no dispatch_owner.
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status) VALUES ('t_nat_s', 'run_rep', '[issue-861:a1] Native start', ?, 'dispatched')", (spec,))
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, assignee_handle, creator_handle, origin_ref) VALUES ('ctx_nat_s', 'run_rep', 't_nat_s', 'dispatched', 'term_nat_s', 'term_new', 'bot-item:abc123')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES ('ctx_nat_s', 'starting', 'term_nat_s', ?)", (opts,))

        # 5. Disagreeing assignee_handle vs agent_terminal_handle -> handle cleared, binding_invalid=True, pod_dispatch=False.
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status) VALUES ('t_hc', 'run_rep', '[issue-861:a1] Conflict', ?, 'dispatched')", (spec,))
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, assignee_handle, creator_handle) VALUES ('ctx_hc', 'run_rep', 't_hc', 'dispatched', 'term_a', 'term_new')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES ('ctx_hc', 'ready', 'term_b', ?)", (opts,))
        conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_hc', 'working')")

        # 6. Partial ready handle (missing agent_terminal_handle) -> binding_invalid=True, pod_dispatch=False.
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status) VALUES ('t_part', 'run_rep', '[issue-861:a1] Partial', ?, 'dispatched')", (spec,))
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, assignee_handle, creator_handle) VALUES ('ctx_part', 'run_rep', 't_part', 'dispatched', 'term_part', 'term_new')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES ('ctx_part', 'ready', NULL, ?)", (opts,))
        conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_part', 'working')")

        # 7. task_run mismatch -> binding_invalid=True, pod_dispatch=False.
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status) VALUES ('t_trm', 'run_other', '[issue-861:a1] Wrong run', ?, 'dispatched')", (spec,))
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, assignee_handle, creator_handle) VALUES ('ctx_trm', 'run_rep', 't_trm', 'dispatched', 'term_trm', 'term_new')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES ('ctx_trm', 'ready', 'term_trm', ?)", (opts,))
        conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_trm', 'working')")

        # 8. Settled tasks.status ('completed' / 'failed') -> excluded from live_roster entirely.
        for cid, tst in (('ctx_tcomp', 'completed'), ('ctx_tfail', 'failed')):
            conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status) VALUES (?, 'run_rep', '[issue-861:a1] Settled', ?, ?)", ('t_' + cid, spec, tst))
            conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, assignee_handle, creator_handle) VALUES (?, 'run_rep', ?, 'dispatched', ?, 'term_new')", (cid, 't_' + cid, 'term_' + cid))
            conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES (?, 'ready', ?, ?)", (cid, 'term_' + cid, opts))
            conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES (?, 'working')", (cid,))

        # 9. Legal queued and legal starting (empty handles) -> valid, pod_dispatch=True, no binding_invalid.
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status) VALUES ('t_q', 'run_rep', '[issue-861:a1] Queued', ?, 'pending')", (spec,))
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, assignee_handle, creator_handle) VALUES ('ctx_q', 'run_rep', 't_q', 'pending', NULL, 'term_old')")
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status) VALUES ('t_st', 'run_rep', '[issue-861:a1] Starting', ?, 'dispatched')", (spec,))
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, assignee_handle, creator_handle) VALUES ('ctx_st', 'run_rep', 't_st', 'dispatched', NULL, 'term_old')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES ('ctx_st', 'starting', NULL, ?)", (opts,))
        conn.commit()

        resolver = comms.NodeResolver()
        by = {a['dispatch_id']: a for a in comms.live_roster(conn, resolver)}

        self.assertEqual((by['ctx_pre']['parent_id'], by['ctx_pre']['parent_handle'], by['ctx_pre']['role'], by['ctx_pre']['pod_dispatch']),
                         ('coordinator:run_rep', 'term_new', 'designer', True))
        # Comms compatibility: historical handle resolves to current coordinator handle for run_rep.
        hist_coord = resolver.resolve('term_old', conn, run_id='run_rep')
        self.assertEqual((hist_coord['id'], hist_coord['handle']), ('coordinator:run_rep', 'term_new'))

        self.assertEqual(by['ctx_unv']['parent_id'], '')
        self.assertEqual((by['ctx_clr']['parent_id'], by['ctx_clr']['parent_handle']), ('coordinator:run_cleared', ''))

        self.assertTrue(by['ctx_nat_s'].get('native_origin'))
        self.assertFalse(by['ctx_nat_s']['pod_dispatch'])
        self.assertNotIn('dispatch_owner', by['ctx_nat_s'])

        self.assertEqual(by['ctx_hc']['handle'], '')
        self.assertTrue(by['ctx_hc'].get('binding_invalid'))
        self.assertFalse(by['ctx_hc']['pod_dispatch'])

        self.assertTrue(by['ctx_part'].get('binding_invalid'))
        self.assertFalse(by['ctx_part']['pod_dispatch'])

        self.assertTrue(by['ctx_trm'].get('binding_invalid'))
        self.assertFalse(by['ctx_trm']['pod_dispatch'])

        self.assertNotIn('ctx_tcomp', by)
        self.assertNotIn('ctx_tfail', by)

        self.assertEqual((by['ctx_q']['state'], by['ctx_q']['handle'], by['ctx_q']['parent_handle'], by['ctx_q']['pod_dispatch']),
                         ('queued', '', 'term_new', True))
        self.assertNotIn('binding_invalid', by['ctx_q'])
        self.assertEqual((by['ctx_st']['state'], by['ctx_st']['handle'], by['ctx_st']['parent_handle'], by['ctx_st']['pod_dispatch']),
                         ('starting', '', 'term_new', True))
        self.assertNotIn('binding_invalid', by['ctx_st'])

    def test_the_roster_never_carries_a_body_or_spec_and_is_published_root_j3w1_0640(self):
        conn = self._db()
        self.addCleanup(conn.close)
        conn.execute("UPDATE tasks SET spec = 'Role: builder\nSPEC_SECRET_MARKER the rest of the brief'")
        conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, created_at) "
                     "VALUES ('m9', 'run_dir', 'term_live', 'term_dir', 'subject only', 'BODY_SECRET_MARKER', 'status', "
                     "'2026-11-27 01:07:00')")
        agents = comms.live_roster(conn, comms.NodeResolver())
        text = json.dumps(agents)
        self.assertNotIn('BODY_SECRET_MARKER', text)
        self.assertNotIn('SPEC_SECRET_MARKER', text)
        self.assertIn('subject only', text, 'the latest subject is the only message text it carries')
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'om' / 'roster.json'
            chowned = []
            descriptor_owners = []

            def record_fchown(fd, uid, gid):
                self.assertFalse(path.exists())
                info = os.fstat(fd)
                descriptor_owners.append((info.st_dev, info.st_ino, uid, gid))

            # as root (the service): the file is root:j3w1 0640 in a 0750 folder
            with patch('os.geteuid', return_value=0), patch.object(comms.proj, '_owner_gid', return_value=4242), \
                    patch('os.chown', side_effect=lambda target, uid, gid: chowned.append((pathlib.Path(target).name, uid, gid))), \
                    patch('os.fchown', side_effect=record_fchown):
                comms.RosterWriter(path).publish(agents)
            published = path.stat()
            self.assertEqual(published.st_mode & 0o777, 0o640)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o750)
            self.assertIn(('om', 0, 4242), chowned)
            self.assertEqual(descriptor_owners, [(published.st_dev, published.st_ino, 0, 4242)])
            self.assertNotIn('BODY_SECRET_MARKER', path.read_text())

    def test_roster_is_published_only_when_it_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'roster.json'
            writer = comms.RosterWriter(path)
            self.assertIsNone(comms.read_roster(path))
            self.assertTrue(writer.publish([{'id': 'builder:ctx_1'}]))
            first = path.stat().st_mtime_ns
            self.assertFalse(comms.RosterWriter(path).publish([{'id': 'builder:ctx_1'}]), 'a restart republishes nothing')
            self.assertFalse(writer.publish([{'id': 'builder:ctx_1'}]))
            self.assertEqual(path.stat().st_mtime_ns, first)
            self.assertTrue(writer.publish([]))
            doc = comms.read_roster(path)
            self.assertEqual((doc['v'], doc['agents']), (1, []))
            path.write_text('{"agents": "not a list"}')
            self.assertIsNone(comms.read_roster(path))

    def test_restart_seeds_from_ring_with_zero_duplicates_and_strictly_increasing_seqs(self):
        with tempfile.TemporaryDirectory() as tmp:
            ring_path = pathlib.Path(tmp) / 'comms.ndjson'
            ring = comms.CommsRingWriter(ring_path)
            conn = _make_orca_db()
            conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_1', 'OM', 'term_c')")
            for i in range(5):
                conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type) "
                             "VALUES (?, 'run_1', 'owner', 'term_c', ?, 'secret', 'status')", (f'm{i}', f'msg {i}'))
            conn.commit()

            # First daemon life: initial 5 messages, then a live dispatch that pushes last_seq past msg sequence!
            t1 = comms.CommsTailer(None, conn=conn, ring_path=ring_path)
            ring.append_many(t1.poll())
            conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('t_b1', 'run_1', 'B1', 'spec')")
            conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle) "
                         "VALUES ('ctx_b1', 'run_1', 't_b1', 'term_b1', 'term_c')")
            conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                         "VALUES ('ctx_b1', 'ready', 'term_b1', '{\"profile\":\"build\"}')")
            conn.commit()
            ring.append_many(t1.poll())

            before = comms.read_events(ring_path, limit=-1)
            self.assertEqual([e['id'] for e in before], ['m0', 'm1', 'm2', 'm3', 'm4', 'dispatch:ctx_b1'])
            self.assertEqual([e['seq'] for e in before], [1, 2, 3, 4, 5, 6])

            # Simulated daemon restart: seed from ring -> immediate poll appends NOTHING!
            t2 = comms.CommsTailer(None, conn=conn, ring_path=ring_path)
            self.assertEqual(t2.poll(), [])
            self.assertEqual(comms.read_events(ring_path, limit=-1), before)

            # New message arrives whose SQLite sequence (6) equals the ring's existing max seq (6):
            # seq MUST advance strictly to 7 (never collide with 6), and a new dispatch gets 8!
            conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type) "
                         "VALUES ('m5', 'run_1', 'owner', 'term_c', 'after restart', 'secret', 'status')")
            conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('t_b2', 'run_1', 'B2', 'spec')")
            conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle) "
                         "VALUES ('ctx_b2', 'run_1', 't_b2', 'term_b2', 'term_c')")
            conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                         "VALUES ('ctx_b2', 'starting', 'term_b2', '{\"profile\":\"build\"}')")
            conn.commit()
            emitted = t2.poll()
            ring.append_many(emitted)
            after = comms.read_events(ring_path, limit=-1)
            self.assertEqual([e['id'] for e in after], ['m0', 'm1', 'm2', 'm3', 'm4', 'dispatch:ctx_b1', 'm5', 'dispatch:ctx_b2'])
            seqs = [e['seq'] for e in after]
            self.assertEqual(seqs, sorted(set(seqs)))
            self.assertEqual(seqs, [1, 2, 3, 4, 5, 6, 7, 8])

            # Third restart: still appends nothing!
            t3 = comms.CommsTailer(None, conn=conn, ring_path=ring_path)
            self.assertEqual(t3.poll(), [])

    def test_seen_dispatches_bounded_to_top_50_window(self):
        conn = _make_orca_db()
        conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_1', 'OM', 'term_c')")
        tailer = comms.CommsTailer(None, conn=conn)
        tailer.poll()  # baseline empty
        for i in range(65):
            did = f'ctx_{i:03d}'
            conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES (?, 'run_1', ?, 'spec')", (f't_{i}', did))
            conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle) "
                         "VALUES (?, 'run_1', ?, ?, 'term_c')", (did, f't_{i}', f'term_{i}'))
            conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options, updated_at) "
                         "VALUES (?, 'ready', ?, '{}', ?)", (did, f'term_{i}', f'2026-11-26 10:{i // 60:02d}:{i % 60:02d}'))
            conn.commit()
            tailer.poll()
        self.assertLessEqual(len(tailer._seen_dispatches), 50)

    def test_live_roster_preserves_public_shape_derives_new_child_worktree_and_stores_private_proofs(self):
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            db_path = root / 'orchestration.db'
            roster_path = root / 'roster.json'
            conn = sqlite3.connect(db_path)
            self.addCleanup(conn.close)
            conn.executescript("""
                CREATE TABLE runs (id TEXT PRIMARY KEY, objective TEXT NOT NULL, coordinator_handle TEXT);
                CREATE TABLE run_coordinator_handles (run_id TEXT NOT NULL, terminal_handle TEXT NOT NULL);
                CREATE TABLE tasks (id TEXT PRIMARY KEY, run_id TEXT, parent_id TEXT, created_by_terminal_handle TEXT,
                                    task_title TEXT, display_name TEXT, spec TEXT NOT NULL, status TEXT);
                CREATE TABLE dispatch_contexts (id TEXT PRIMARY KEY, run_id TEXT, task_id TEXT,
                                                assignee_handle TEXT, creator_handle TEXT, status TEXT, created_at TEXT,
                                                assignee_pane_key TEXT, process_incarnation TEXT);
                CREATE TABLE worker_dispatches (dispatch_id TEXT PRIMARY KEY, runtime_epoch TEXT, state TEXT,
                                                worktree_id TEXT, agent_terminal_handle TEXT, start_options TEXT,
                                                created_at TEXT, updated_at TEXT);
                CREATE TABLE worker_presence (dispatch_id TEXT PRIMARY KEY, presence TEXT);
                CREATE TABLE worker_dock_facts (dispatch_id TEXT PRIMARY KEY, state TEXT, model TEXT,
                                                settlement TEXT, changed_at INTEGER);
                CREATE TABLE messages (id TEXT, run_id TEXT, from_handle TEXT, to_handle TEXT, subject TEXT,
                                       body TEXT, type TEXT, priority TEXT, payload TEXT,
                                       sequence INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT);
            """)
            conn.execute("INSERT INTO runs VALUES ('run_p', 'Obj', 'term_coord')")
            # 1. Real installed Orca new-child producer row: startOptions.resolvedWorktreeId is null!
            conn.execute("INSERT INTO tasks VALUES ('task_p', 'run_p', NULL, NULL, '[obj:a1] build', NULL, 'SECRET_SPEC', 'dispatched')")
            conn.execute(
                "INSERT INTO dispatch_contexts VALUES ('ctx_p', 'run_p', 'task_p', 'term_w', 'term_coord', "
                "'dispatched', '2026-11-27 00:01:00', 'tab-1:leaf-1', 'pty-1:inc-1')"
            )
            conn.execute(
                "INSERT INTO worker_dispatches VALUES ('ctx_p', 'rt-exact', 'ready', "
                "'wt-1::/home/j3w1/worktrees/os/wt-child', 'term_w', ?, '2026-11-27 00:01:00', '2026-11-27 00:01:00')",
                (json.dumps({'worktree': 'new-child', 'resolvedWorktreeId': None,
                             'launch': {'effective': {'agent': 'antigravity', 'model': 'gemini-4-neon-high', 'effort': None}}}),),
            )
            conn.execute("INSERT INTO worker_presence VALUES ('ctx_p', 'working')")
            # 2. Non-ready phase ('starting') must stay in public roster WITHOUT a private proof hash
            conn.execute("INSERT INTO tasks VALUES ('task_s', 'run_p', NULL, NULL, '[obj:a2] start', NULL, 'spec', 'dispatched')")
            conn.execute(
                "INSERT INTO dispatch_contexts VALUES ('ctx_s', 'run_p', 'task_s', 'term_s', 'term_coord', "
                "'dispatched', '2026-11-27 00:02:00', 'tab-2:leaf-2', 'pty-2:inc-2')"
            )
            conn.execute(
                "INSERT INTO worker_dispatches VALUES ('ctx_s', 'rt-exact', 'starting', "
                "'wt-2::/home/j3w1/worktrees/os/wt-start', 'term_s', ?, '2026-11-27 00:02:00', '2026-11-27 00:02:00')",
                (json.dumps({'worktree': 'new-child', 'resolvedWorktreeId': None}),),
            )
            # 3. Opaque worktree_id without '::/' (still proved in private companion!)
            conn.execute("INSERT INTO tasks VALUES ('task_o', 'run_p', NULL, NULL, '[obj:a3] opaque', NULL, 'spec', 'dispatched')")
            conn.execute(
                "INSERT INTO dispatch_contexts VALUES ('ctx_o', 'run_p', 'task_o', 'term_o', 'term_coord', "
                "'dispatched', '2026-11-27 00:03:00', 'tab-3:leaf-3', 'pty-3:inc-3')"
            )
            conn.execute(
                "INSERT INTO worker_dispatches VALUES ('ctx_o', 'rt-exact', 'ready', "
                "'synthetic-opaque-wt', 'term_o', ?, '2026-11-27 00:03:00', '2026-11-27 00:03:00')",
                (json.dumps({'worktree': 'new-child', 'resolvedWorktreeId': None}),),
            )
            conn.execute("INSERT INTO worker_presence VALUES ('ctx_o', 'working')")
            conn.commit()

            tailer = comms.CommsTailer(db_path, resolver=comms.NodeResolver())
            rows = tailer.roster()
            self.assertEqual(len(rows), 3)
            # Public shape unchanged: no private provenance keys leaked to roster.json / SSE!
            private_keys = {'assignee_handle', 'worker_terminal_handle', 'pane_key',
                            'process_incarnation', 'runtime_epoch', 'worktree_id', 'dispatch_proofs'}
            for row in rows:
                self.assertTrue(wake._valid_roster_row(row))
                self.assertTrue(private_keys.isdisjoint(row.keys()), row.keys())
                self.assertNotIn('SECRET_SPEC', json.dumps(row))
            self.assertEqual(rows[0]['worktree'], '/home/j3w1/worktrees/os/wt-child')
            self.assertEqual(rows[2]['worktree'], '')
            self.assertNotIn('dispatch_owner', rows[0])
            self.assertNotIn('dispatch_owner', rows[2])
            self.assertNotIn('observed_launch', rows[1])
            self.assertEqual(rows[0]['observed_launch'],
                             {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'high'})

            conn.execute('ALTER TABLE dispatch_contexts ADD COLUMN origin_ref TEXT')
            conn.execute("UPDATE dispatch_contexts SET origin_ref = 'bot-item:fixture-uid'")
            conn.execute("UPDATE tasks SET run_id = 'run_other' WHERE id = 'task_o'")
            conn.commit()
            attributed = tailer.roster()
            # Even a Pod-looking title cannot replace the native origin. A cross-Run Task cannot prove it.
            self.assertEqual(attributed[0]['dispatch_owner'], 'native')
            self.assertTrue(attributed[0]['pod_owned'])
            self.assertNotIn('dispatch_owner', attributed[1])
            self.assertNotIn('dispatch_owner', attributed[2])
            self.assertNotIn('fixture-uid', json.dumps(attributed))

            # Private companion proofs emitted ONLY for ready-phase rows (0 and 2), never 'starting' (1)
            proofs = tailer.last_roster_meta['dispatch_proofs']
            self.assertEqual(set(proofs.keys()), {'0', '2'})
            self.assertEqual(
                proofs['0'],
                wake.roster_dispatch_proof(
                    run_id='run_p', task_id='task_p', dispatch_id='ctx_p', runtime_epoch='rt-exact',
                    assignee_handle='term_w', worker_terminal_handle='term_w',
                    pane_key='tab-1:leaf-1', process_incarnation='pty-1:inc-1',
                    worktree_id='wt-1::/home/j3w1/worktrees/os/wt-child',
                ),
            )
            self.assertEqual(
                proofs['2'],
                wake.roster_dispatch_proof(
                    run_id='run_p', task_id='task_o', dispatch_id='ctx_o', runtime_epoch='rt-exact',
                    assignee_handle='term_o', worker_terminal_handle='term_o',
                    pane_key='tab-3:leaf-3', process_incarnation='pty-3:inc-3',
                    worktree_id='synthetic-opaque-wt',
                ),
            )
            # Verify SSE payload omits all raw internal provenance IDs
            import om_browser_ui.server as srv
            writer = comms.RosterWriter(roster_path)
            writer.publish(rows)
            published = comms.read_roster(roster_path)
            sse_bytes = srv._roster_event(published)
            for forbidden in (b'pty-1:inc-1', b'rt-exact', b'tab-1:leaf-1', b'synthetic-opaque-wt', b'dispatch_proofs'):
                self.assertNotIn(forbidden, sse_bytes)
            # Private companion verifies cleanly and exposes zero raw IDs itself
            rsha, rstat = writer.current_file_binding()
            self.assertTrue(wake.write_roster_state(
                roster_path, status='ok', db_identity=tailer.last_roster_meta['db_identity'],
                db_generation=tailer.last_roster_meta['db_generation'],
                roster_sha256=rsha, roster_stat=rstat, dispatch_proofs=proofs,
            ))
            state_raw = wake.roster_state_path(roster_path).read_bytes()
            self.assertLessEqual(len(state_raw), wake.ROSTER_STATE_MAX_BYTES)
            for forbidden in (b'pty-1:inc-1', b'rt-exact', b'tab-1:leaf-1', b'synthetic-opaque-wt', b'term_w'):
                self.assertNotIn(forbidden, state_raw)
            verified = wake.read_verified_roster(roster_path, orca_db=db_path)
            self.assertIsNotNone(verified)
            self.assertEqual(verified['dispatch_proofs'], {0: proofs['0'], 2: proofs['2']})


class RingWriterAndSSEStreamTests(unittest.TestCase):
    def test_ring_writer_bounds_to_100_events_after_trim_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / 'comms.ndjson'
            ring = comms.CommsRingWriter(p, max_events=100, trim_at=150)
            batch = [{'seq': i, 'id': f'e{i}', 'kind': 'status', 'summary': f's{i}'} for i in range(1, 161)]
            ring.append_many(batch)
            kept = comms.read_events(p, limit=200)
            self.assertEqual(len(kept), 100)
            self.assertEqual(kept[0]['seq'], 61)
            self.assertEqual(kept[-1]['seq'], 160)

    def test_sse_stream_replay_last_event_id_live_and_zero_subprocesses_and_idle_unwatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            comms_path = pathlib.Path(tmp) / 'comms.ndjson'
            ring = comms.CommsRingWriter(comms_path)
            now_iso = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            old_iso = '2026-11-26T00:00:00Z'
            ring.append_many([
                {'seq': 10, 'id': 'm10', 'ts': old_iso, 'kind': 'command', 'summary': 'old cmd',
                 'from': comms.make_node('director', role='director'), 'to': comms.make_node('lead:pod', role='lead')},
                {'seq': 11, 'id': 'm11', 'ts': now_iso, 'kind': 'status', 'summary': 'fresh status',
                 'from': comms.make_node('lead:pod', role='lead'), 'to': comms.make_node('director', role='director')},
            ])

            class FakeWriter:
                def __init__(self):
                    self.chunks = []
                def write(self, data):
                    self.chunks.append(data)
                async def drain(self):
                    pass
                def text(self):
                    return b''.join(self.chunks).decode('utf-8')

            class FakeRequest:
                def __init__(self, target, query=None, headers=None, session=None):
                    self.target = target
                    self.query = query or {}
                    self._headers = {k.lower(): v for k, v in (headers or {}).items()}
                    self.ui_session = session
                def header(self, name, default=''):
                    return self._headers.get(name.lower(), default)

            app = ui_server.App.__new__(ui_server.App)
            settings = {'names': [], 'port': 443}

            async def exercise():
                with (patch.object(ui_server, 'OM_COMMS_PATH', comms_path),
                      patch.object(ui_server, 'OM_ROSTER_PATH', comms_path.with_name('roster.json')),
                      patch.object(ui_server, 'OM_COMMS_KEEPALIVE_S', 0.05),
                      patch.object(subprocess, 'Popen', side_effect=AssertionError('zero Popen in SSE'))):
                    # 1. Initial connect (?limit=30, no Last-Event-ID) -> replay:true + live append + idle unwatch
                    sess1 = type('S', (), {'removed': asyncio.Event()})()
                    w1 = FakeWriter()
                    req1 = FakeRequest('/api/om/comms/stream?limit=30', {'limit': ['30']}, session=sess1)
                    task1 = asyncio.create_task(app.api_om_comms_stream(req1, w1, settings))
                    await asyncio.sleep(0.03)
                    self.assertEqual(len(app._comms_hub.clients), 1)
                    ring.append_many([{'seq': 12, 'id': 'm12', 'ts': now_iso, 'kind': 'done', 'summary': 'live done'}])
                    app._comms_hub.notify_now()
                    await asyncio.sleep(0.08)  # allows live event + keepalive
                    sess1.removed.set()
                    # Wake queue so handler exits cleanly
                    for q in list(app._comms_hub.clients):
                        q.put_nowait(None)
                    await task1
                    self.assertEqual(len(app._comms_hub.clients), 0)
                    self.assertFalse(app._comms_hub.watching)

                    out1 = w1.text()
                    self.assertIn('Content-Type: text/event-stream; charset=utf-8', out1)
                    self.assertIn(': keepalive\n\n', out1)
                    data_lines = [json.loads(ln[6:]) for ln in out1.splitlines() if ln.startswith('data: ')]
                    self.assertEqual([d['seq'] for d in data_lines], [10, 11, 12])
                    self.assertTrue(data_lines[0]['replay'])
                    self.assertTrue(data_lines[1]['replay'])
                    self.assertFalse(data_lines[2]['replay'])

                    # 2. Reconnect with Last-Event-ID: 10 -> skips 10, sends 11 & 12 (fresh -> replay:false)
                    sess2 = type('S', (), {'removed': asyncio.Event()})()
                    w2 = FakeWriter()
                    req2 = FakeRequest('/api/om/comms/stream', {}, {'Last-Event-ID': '10'}, session=sess2)
                    task2 = asyncio.create_task(app.api_om_comms_stream(req2, w2, settings))
                    await asyncio.sleep(0.02)
                    sess2.removed.set()
                    for q in list(app._comms_hub.clients):
                        q.put_nowait(None)
                    await task2
                    data2 = [json.loads(ln[6:]) for ln in w2.text().splitlines() if ln.startswith('data: ')]
                    self.assertEqual([d['seq'] for d in data2], [11, 12])
                    self.assertFalse(data2[0]['replay'])
                    self.assertFalse(data2[1]['replay'])

                    # 3. CancelledError must propagate after clean unsubscribe (never swallowed)
                    sess3 = type('S', (), {'removed': asyncio.Event()})()
                    w3 = FakeWriter()
                    req3 = FakeRequest('/api/om/comms/stream', {}, {}, session=sess3)
                    task3 = asyncio.create_task(app.api_om_comms_stream(req3, w3, settings))
                    await asyncio.sleep(0.02)
                    self.assertEqual(len(app._comms_hub.clients), 1)
                    task3.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task3
                    self.assertEqual(len(app._comms_hub.clients), 0)
                    self.assertFalse(app._comms_hub.watching)

            asyncio.run(exercise())

    def test_sse_stream_opens_with_the_roster_and_sends_each_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            comms_path = pathlib.Path(tmp) / 'comms.ndjson'
            roster_path = pathlib.Path(tmp) / 'roster.json'
            writer = comms.RosterWriter(roster_path)
            writer.publish([{'id': 'builder:ctx_1', 'state': 'working'}])

            class FakeWriter:
                def __init__(self):
                    self.chunks = []
                def write(self, data):
                    self.chunks.append(data)
                async def drain(self):
                    pass

            request = type('R', (), {'query': {}, 'ui_session': type('S', (), {'removed': asyncio.Event()})(),
                                     'header': lambda self, name, default='': default})()
            app = ui_server.App.__new__(ui_server.App)

            async def exercise():
                with (patch.object(ui_server, 'OM_COMMS_PATH', comms_path),
                      patch.object(ui_server, 'OM_ROSTER_PATH', roster_path),
                      patch.object(ui_server, 'OM_COMMS_KEEPALIVE_S', 5)):
                    w = FakeWriter()
                    task = asyncio.create_task(app.api_om_comms_stream(request, w, {'names': [], 'port': 443}))
                    await asyncio.sleep(0.03)
                    writer.publish([])
                    app._comms_hub.notify_roster()
                    await asyncio.sleep(0.03)
                    request.ui_session.removed.set()
                    for q in list(app._comms_hub.clients):
                        q.put_nowait(None)
                    await task
                    return b''.join(w.chunks).decode()

            text = asyncio.run(exercise())
            # one roster event on connect, then one for the change (the hub's own watcher may send it once more)
            rosters = [json.loads(d) for d in re.findall(r'event: roster\ndata: (.*)\n\n', text)]
            self.assertGreaterEqual(len(rosters), 2)
            self.assertEqual([a['id'] for a in rosters[0]['agents']], ['builder:ctx_1'])
            self.assertTrue(all(r['agents'] == [] for r in rosters[1:]))

    def test_comms_daemon_tails_db_to_ring_and_survives_restart_without_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            db_path = root / 'orchestration.db'
            comms_path = root / 'comms.ndjson'
            conn = sqlite3.connect(db_path)
            support.init_om_test_db(conn, dock_facts=False)
            conn.executescript("""
                INSERT INTO runs VALUES ('run_d', 'Daemon Test', 'term_c');
                INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('t_live', 'run_d', 'build-deep · live', 'spec');
                INSERT INTO dispatch_contexts VALUES ('ctx_live', 'run_d', 't_live', 'term_live', 'term_c', 'dispatched', '2026-11-26 10:01:00');
                INSERT INTO worker_dispatches VALUES ('ctx_live', 'ready', 'term_live', '{}', '2026-11-26 10:01:00', '2026-11-26 10:01:00');
                INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at)
                VALUES ('msg_d1', 'run_d', 'owner', 'director', 'approve release', 'secret_body', 'status', 'normal', '{}', '2026-11-26 10:00:00');
            """)
            conn.commit()
            conn.close()

            async def run_once():
                stop = asyncio.Event()
                t = asyncio.create_task(comms.run_comms_daemon(
                    comms_path=comms_path, orca_db_path=db_path, debounce_s=0.01,
                    stop_event=stop, role_loader=lambda: [],
                ))
                await asyncio.sleep(0.05)
                stop.set()
                await t

            # Run 1 writes msg_d1; Run 2 (restart) seeds from ring and appends zero duplicates
            asyncio.run(run_once())
            asyncio.run(run_once())
            evs = comms.read_events(comms_path, limit=10)
            self.assertEqual(len(evs), 1)
            self.assertEqual(evs[0]['kind'], 'owner_reply')
            self.assertEqual(evs[0]['summary'], 'approve release')
            # the live roster is published beside the ring: the one unsettled dispatch, its state not reported
            roster = comms.read_roster(root / 'roster.json')
            self.assertEqual([(a['id'], a['parent_handle'], a['state']) for a in roster['agents']],
                             [('builder:ctx_live', 'term_c', '')])

    def test_comms_daemon_reloads_roles_from_admin_roles_dir_without_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            db_path = root / 'orchestration.db'
            comms_path = root / 'comms.ndjson'
            admin_dir = root / 'admin'
            admin_dir.mkdir(parents=True, exist_ok=True)
            roles_dir = admin_dir / 'roles'

            conn = sqlite3.connect(db_path)
            conn.execute('PRAGMA journal_mode=WAL')
            conn.executescript("""
                CREATE TABLE runs (id TEXT PRIMARY KEY, objective TEXT NOT NULL, coordinator_handle TEXT);
                CREATE TABLE run_coordinator_handles (run_id TEXT NOT NULL, terminal_handle TEXT NOT NULL);
                CREATE TABLE tasks (id TEXT PRIMARY KEY, run_id TEXT, parent_id TEXT, created_by_terminal_handle TEXT,
                                    task_title TEXT, display_name TEXT, spec TEXT NOT NULL, status TEXT);
                CREATE TABLE dispatch_contexts (id TEXT PRIMARY KEY, run_id TEXT, task_id TEXT,
                                                assignee_handle TEXT, creator_handle TEXT, status TEXT);
                CREATE TABLE worker_dispatches (dispatch_id TEXT PRIMARY KEY, state TEXT, agent_terminal_handle TEXT,
                                                start_options TEXT, created_at TEXT, updated_at TEXT);
                CREATE TABLE messages (id TEXT, run_id TEXT, from_handle TEXT, to_handle TEXT, subject TEXT,
                                       body TEXT, type TEXT, priority TEXT, payload TEXT,
                                       sequence INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT);
                CREATE TABLE message_dispatch_provenance (message_id TEXT PRIMARY KEY, dispatch_id TEXT, task_id TEXT);
                INSERT INTO runs VALUES ('run_lead_new', 'Lead Run', 'term_lead_new');
                INSERT INTO runs VALUES ('run_dir_new', 'Director Run', 'term_dir_new');
            """)
            conn.commit()

            def write_role_atomic(name: str, payload: dict) -> None:
                roles_dir.mkdir(parents=True, exist_ok=True)
                tmp_file = roles_dir / f'.{name}.tmp'
                tmp_file.write_text(json.dumps(payload), encoding='utf-8')
                tmp_file.replace(roles_dir / f'{name}.json')

            async def exercise_inotify():
                stop = asyncio.Event()
                t = asyncio.create_task(comms.run_comms_daemon(
                    comms_path=comms_path, orca_db_path=db_path, admin_dir=admin_dir,
                    debounce_s=0.01, safety_tick_s=30.0, stop_event=stop,
                ))
                try:
                    # Wait for daemon startup while admin/roles does not exist yet
                    await asyncio.sleep(0.05)
                    # Create roles/ and write initial Director record, then rotate to new handle + add Lead
                    write_role_atomic('director', {
                        'role': 'director', 'project': 'programme', 'state': 'running',
                        'terminal': 'term_dir_old', 'run': 'run_dir_old',
                        'effective_route': {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'},
                    })
                    await asyncio.sleep(0.08)
                    write_role_atomic('director', {
                        'role': 'director', 'project': 'programme', 'state': 'running',
                        'terminal': 'term_dir_new', 'run': 'run_dir_new',
                        'effective_route': {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'},
                    })
                    write_role_atomic('lead-os', {
                        'role': 'lead', 'project': 'os', 'state': 'running',
                        'terminal': 'term_lead_new', 'run': 'run_lead_new',
                        'effective_route': {'agent': 'claude', 'model': 'claude-sonnet-5-5', 'effort': 'medium'},
                    })
                    # Allow inotify + role debounce (30ms) to reload roles WITHOUT restarting daemon
                    await asyncio.sleep(0.12)
                    conn.execute(
                        "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                        "VALUES ('msg_rot', 'run_lead_new', 'term_dir_new', 'run:run_lead_new', 'cut release', 'secret', 'dispatch', 'normal', '{}', '2026-11-26 11:00:00')"
                    )
                    conn.commit()
                    for _ in range(30):
                        evs = comms.read_events(comms_path, limit=10)
                        if any(e['id'] == 'msg_rot' for e in evs):
                            break
                        await asyncio.sleep(0.02)
                finally:
                    stop.set()
                    await t

            try:
                asyncio.run(exercise_inotify())
                evs = comms.read_events(comms_path, limit=10)
                rot = next((e for e in evs if e['id'] == 'msg_rot'), None)
                self.assertIsNotNone(rot, 'rotated role message must be tailed into ring')
                self.assertEqual(rot['from']['id'], 'director')
                self.assertEqual(rot['from']['handle'], 'term_dir_new')
                self.assertEqual(rot['from']['model'], 'claude-opus-5-5')
                self.assertEqual(rot['from']['effort'], 'high')
                self.assertEqual(rot['to']['id'], 'lead:os')
                self.assertEqual(rot['to']['handle'], 'term_lead_new')
                self.assertEqual(rot['kind'], 'command')

                # Also verify periodic safety tick reloads roles even when inotify misses or is unavailable
                async def exercise_tick():
                    stop = asyncio.Event()
                    t = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, orca_db_path=db_path, admin_dir=admin_dir,
                        debounce_s=0.01, safety_tick_s=0.05, stop_event=stop,
                    ))
                    try:
                        await asyncio.sleep(0.04)
                        write_role_atomic('director', {
                            'role': 'director', 'project': 'programme', 'state': 'running',
                            'terminal': 'term_dir_tick', 'run': 'run_dir_tick',
                            'effective_route': {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'},
                        })
                        await asyncio.sleep(0.12)
                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('msg_tick', 'run_lead_new', 'term_dir_tick', 'term_lead_new', 'tick reload', 'secret', 'dispatch', 'normal', '{}', '2026-11-26 11:01:00')"
                        )
                        conn.commit()
                        for _ in range(30):
                            evs2 = comms.read_events(comms_path, limit=10)
                            if any(e['id'] == 'msg_tick' for e in evs2):
                                break
                            await asyncio.sleep(0.02)
                    finally:
                        stop.set()
                        await t

                with patch.object(comms.InotifyWatcher, 'available', property(lambda self: False)), \
                        patch.object(comms, 'FALLBACK_POLL_S', 0.04):
                    asyncio.run(exercise_tick())
                evs2 = comms.read_events(comms_path, limit=10)
                tick_ev = next((e for e in evs2 if e['id'] == 'msg_tick'), None)
                self.assertIsNotNone(tick_ev)
                self.assertEqual(tick_ev['from']['id'], 'director')
                self.assertEqual(tick_ev['from']['handle'], 'term_dir_tick')
            finally:
                conn.close()

    def test_comms_daemon_logs_and_surfaces_role_read_error_and_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            db_path = root / 'orchestration.db'
            comms_path = root / 'comms.ndjson'
            roster_path = root / 'roster.json'
            admin_dir = root / 'admin'
            roles_dir = admin_dir / 'roles'
            roles_dir.mkdir(parents=True, exist_ok=True)
            # Corrupt role JSON containing a private payload string that must NEVER be exposed.
            (roles_dir / 'director.json').write_text('{bad json PRIVATE_ROLE_PAYLOAD_SENTINEL', encoding='utf-8')

            conn = sqlite3.connect(db_path)
            conn.execute('PRAGMA journal_mode=WAL')
            conn.executescript("""
                CREATE TABLE runs (id TEXT PRIMARY KEY, objective TEXT NOT NULL, coordinator_handle TEXT);
                CREATE TABLE run_coordinator_handles (run_id TEXT NOT NULL, terminal_handle TEXT NOT NULL);
                CREATE TABLE tasks (id TEXT PRIMARY KEY, run_id TEXT, task_title TEXT, display_name TEXT, spec TEXT);
                CREATE TABLE dispatch_contexts (id TEXT PRIMARY KEY, run_id TEXT, task_id TEXT, assignee_handle TEXT,
                                                creator_handle TEXT, status TEXT, created_at TEXT);
                CREATE TABLE worker_dispatches (dispatch_id TEXT PRIMARY KEY, state TEXT, agent_terminal_handle TEXT,
                                                start_options TEXT, created_at TEXT, updated_at TEXT);
                CREATE TABLE messages (id TEXT, run_id TEXT, from_handle TEXT, to_handle TEXT, subject TEXT, body TEXT,
                                       type TEXT, priority TEXT, payload TEXT, sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                                       created_at TEXT);
                CREATE TABLE message_dispatch_provenance (message_id TEXT PRIMARY KEY, dispatch_id TEXT, task_id TEXT);
                INSERT INTO runs VALUES ('run_dir', 'Director', 'term_dir');
                INSERT INTO tasks VALUES ('t_1', 'run_dir', 'scout · check', NULL, 'Role: scout');
                INSERT INTO dispatch_contexts VALUES ('ctx_1', 'run_dir', 't_1', 'term_w1', 'term_dir', 'dispatched',
                                                      '2026-11-27 10:00:00');
                INSERT INTO worker_dispatches VALUES ('ctx_1', 'ready', 'term_w1', '{}',
                                                      '2026-11-27 10:00:00', '2026-11-27 10:00:00');
            """)
            conn.commit()
            logs = []

            async def exercise():
                stop = asyncio.Event()
                t = asyncio.create_task(comms.run_comms_daemon(
                    comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                    admin_dir=admin_dir, debounce_s=0.01, safety_tick_s=0.05, stop_event=stop,
                    log=logs.append,
                ))
                try:
                    for _ in range(40):
                        doc = comms.read_roster(roster_path)
                        if doc and doc.get('roles_error'):
                            break
                        await asyncio.sleep(0.02)
                    failed_doc = comms.read_roster(roster_path)
                    # Fix the corrupt role record atomically and wait for automatic recovery
                    tmp_role = roles_dir / '.director.tmp'
                    tmp_role.write_text(json.dumps({
                        'role': 'director', 'project': 'os', 'state': 'running',
                        'terminal': 'term_dir', 'run': 'run_dir',
                        'effective_route': {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'},
                    }), encoding='utf-8')
                    tmp_role.replace(roles_dir / 'director.json')
                    for _ in range(60):
                        doc = comms.read_roster(roster_path)
                        if doc and not doc.get('roles_error') and doc['agents'][0]['parent_id'] == 'director':
                            break
                        await asyncio.sleep(0.02)
                    recovered_doc = comms.read_roster(roster_path)
                    return failed_doc, recovered_doc
                finally:
                    stop.set()
                    await t

            try:
                failed_doc, recovered_doc = asyncio.run(exercise())
            finally:
                conn.close()

            self.assertEqual(failed_doc['roles_error'], 'role records unreadable: malformed JSON')
            self.assertNotIn('PRIVATE_ROLE_PAYLOAD_SENTINEL', json.dumps(failed_doc) + '\n'.join(logs))
            self.assertIn('role records unreadable: malformed JSON', logs)
            self.assertIn('role records recovered', logs)
            self.assertNotIn('roles_error', recovered_doc)
            self.assertEqual(recovered_doc['agents'][0]['parent_id'], 'director')

            # Safe error helper never leaks raw exception payloads or host paths
            err = comms.safe_role_error(RuntimeError('PRIVATE_DETAIL_VALUE /var/lib/om/admin/roles/director.json'))
            self.assertEqual(err, 'role records unreadable: RuntimeError')
            self.assertNotIn('PRIVATE_DETAIL_VALUE', err)
            self.assertNotIn('/var/lib', err)

    def test_live_roster_uses_native_run_coordinator_when_creator_missing_and_never_guesses(self):
        conn = _make_orca_db()
        self.addCleanup(conn.close)
        resolver = comms.NodeResolver([
            {'role': 'director', 'project': 'os', 'state': 'running', 'terminal': 'term_dir', 'run': 'run_dir'},
            {'role': 'lead', 'project': 'pod', 'state': 'running', 'terminal': 'term_lead', 'run': 'run_lead'},
        ])
        conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_dir', 'Director', 'term_dir')")
        conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_lead', 'Lead without witness', NULL)")
        conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_coord', 'Obj', 'term_coord')")
        # 1. Missing creator_handle with proven Run coordinator_handle witness -> attaches to Run coordinator
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('t_run', 'run_coord', 'build-deep · fix', 'Role: builder')")
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle, status) "
                     "VALUES ('ctx_run', 'run_coord', 't_run', 'term_b', NULL, 'dispatched')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                     "VALUES ('ctx_run', 'ready', 'term_b', '{}')")
        # 2. Missing creator_handle in known role Run with actual coordinator witness -> attaches to Director
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('t_dir_w', 'run_dir', 'scout · dir check', 'Role: scout')")
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle, status) "
                     "VALUES ('ctx_dir_w', 'run_dir', 't_dir_w', 'term_dw', NULL, 'dispatched')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                     "VALUES ('ctx_dir_w', 'ready', 'term_dw', '{}')")
        # 3. Unknown nonempty creator_handle in a known role Run MUST NOT steal Director via Run ID alone
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('t_stranger', 'run_dir', 'build-deep · stranger', 'Role: builder')")
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle, status) "
                     "VALUES ('ctx_stranger', 'run_dir', 't_stranger', 'term_stranger_w', 'term_unknown_creator', 'dispatched')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                     "VALUES ('ctx_stranger', 'ready', 'term_stranger_w', '{}')")
        # 4. Missing creator_handle in a known role Run with NO coordinator_handle witness MUST NOT steal Lead
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('t_nowit', 'run_lead', 'build-deep · no witness', 'Role: builder')")
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle, status) "
                     "VALUES ('ctx_nowit', 'run_lead', 't_nowit', 'term_nowit', NULL, 'dispatched')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                     "VALUES ('ctx_nowit', 'ready', 'term_nowit', '{}')")
        # 5. Child worker dispatched by another worker inside a known role Run keeps exact worker parent, not Director
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('t_nested', 'run_dir', 'scout · nested', 'Role: scout')")
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle, status) "
                     "VALUES ('ctx_nested', 'run_dir', 't_nested', 'term_nested', 'term_dw', 'dispatched')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                     "VALUES ('ctx_nested', 'ready', 'term_nested', '{}')")
        # 6. Genuinely unbound dispatch (no creator_handle, no Run coordinator_handle) stays parentless
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('t_orphan', '', 'build-deep · orphan', 'Role: builder')")
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle, status) "
                     "VALUES ('ctx_orphan', '', 't_orphan', 'term_o', NULL, 'dispatched')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                     "VALUES ('ctx_orphan', 'ready', 'term_o', '{}')")
        conn.commit()
        by = {a['dispatch_id']: a for a in comms.live_roster(conn, resolver)}
        self.assertEqual((by['ctx_run']['parent_handle'], by['ctx_run']['parent_id']), ('term_coord', 'coordinator:run_coord'))
        self.assertEqual((by['ctx_dir_w']['parent_handle'], by['ctx_dir_w']['parent_id']), ('term_dir', 'director'))
        self.assertEqual((by['ctx_stranger']['parent_handle'], by['ctx_stranger']['parent_id']), ('term_unknown_creator', ''))
        self.assertEqual((by['ctx_nowit']['parent_handle'], by['ctx_nowit']['parent_id']), ('', ''))
        self.assertEqual((by['ctx_nested']['parent_handle'], by['ctx_nested']['parent_id']), ('term_dw', 'scout:ctx_dir_w'))
        self.assertEqual((by['ctx_orphan']['parent_handle'], by['ctx_orphan']['parent_id']), ('', ''))
        # Same strict proof holds in NodeResolver.resolve / dispatch message node resolution
        self.assertEqual(resolver.resolve('term_unknown_creator', conn, run_id='run_dir')['id'], 'system')
        self.assertEqual(resolver.resolve('term_stranger_w', conn, run_id='run_dir', dispatch_id='ctx_stranger')['parent_id'], '')
        self.assertEqual(resolver.resolve('term_nowit', conn, run_id='run_lead', dispatch_id='ctx_nowit')['parent_id'], '')
        self.assertEqual(resolver.resolve('term_dw', conn, run_id='run_dir', dispatch_id='ctx_dir_w')['parent_id'], 'director')
        self.assertEqual(resolver.resolve('term_nested', conn, run_id='run_dir', dispatch_id='ctx_nested')['parent_id'], 'scout:ctx_dir_w')

    def test_synthetic_run_and_role_aliases_never_prove_dispatch_creator(self):
        conn = _make_orca_db()
        self.addCleanup(conn.close)
        resolver = comms.NodeResolver([
            {'role': 'director', 'project': 'os', 'state': 'running', 'terminal': 'term_dir', 'run': 'run_dir'},
        ])
        # Known Director Run with NULL coordinator_handle (no native coordinator witness)
        conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_dir', 'Director', NULL)")
        conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_poison', 'Poisoned', 'run:run_dir')")
        tailer = comms.CommsTailer(None, conn=conn, resolver=resolver, initial_limit=0)
        tailer.poll()  # baseline empty dispatches

        cases = (
            ('ctx_run_alias', 't_run_alias', 'run_dir', 'term_w_run_alias', 'run:run_dir'),
            ('ctx_dir_alias', 't_dir_alias', 'run_dir', 'term_w_dir_alias', 'director'),
            ('ctx_owner_alias', 't_owner_alias', 'run_dir', 'term_w_owner_alias', 'owner'),
            ('ctx_poison_run', 't_poison_run', 'run_poison', 'term_w_poison', None),
        )
        for cid, tid, rid, wh, creator_h in cases:
            conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES (?, ?, 'scout · check', 'Role: scout')",
                         (tid, rid))
            conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle, status) "
                         "VALUES (?, ?, ?, ?, ?, 'dispatched')", (cid, rid, tid, wh, creator_h))
            conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options, created_at, updated_at) "
                         "VALUES (?, 'ready', ?, '{}', '2026-11-27 10:00:00', '2026-11-27 10:00:00')", (cid, wh))
        conn.execute(
            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
            "VALUES ('msg_alias', 'run_dir', 'term_w_run_alias', 'run:run_dir', 'ping', 'secret', 'status', 'normal', '{}', '2026-11-27 10:01:00')"
        )
        conn.execute(
            "INSERT INTO message_dispatch_provenance(message_id, dispatch_id, task_id) "
            "VALUES ('msg_alias', 'ctx_run_alias', 't_run_alias')"
        )
        conn.commit()

        # 1. Roster: synthetic run:/role aliases never resolve to Director/owner
        by_roster = {a['dispatch_id']: a for a in comms.live_roster(conn, resolver)}
        for cid, *_ in cases:
            self.assertEqual(by_roster[cid]['parent_id'], '', f'{cid} must not prove parent via synthetic alias')

        # 2. Message node & synthetic dispatch event: sender is system (not Director) and recipient parent is ''
        events = tailer.poll()
        msg_ev = next(e for e in events if e['id'] == 'msg_alias')
        self.assertEqual(msg_ev['from']['parent_id'], '')
        # General display alias resolution for message targets still works for display
        self.assertEqual(msg_ev['to']['id'], 'director')
        for cid, *_ in cases:
            disp_ev = next(e for e in events if e['id'] == f'dispatch:{cid}')
            self.assertEqual(disp_ev['from']['id'], 'system', f'{cid} dispatch sender must not forge role')
            self.assertEqual(disp_ev['to']['parent_id'], '', f'{cid} dispatch recipient parent must stay empty')


class _WakeClock:
    """Advance a quiet period between events while retaining real inotify and debounce."""

    def __init__(self):
        self.offset = 0.0

    def __call__(self):
        return time.monotonic() + self.offset

    def elapse_quiet_period(self):
        self.offset += 35.0


class WakeWatcherAndDurableLatchTests(unittest.TestCase):
    """Priority #590 item 33: real kernel inotify input watching, semantic roster wake, and PathExists delivery."""

    def setUp(self):
        # The watcher rebuilds Store(root=admin_dir) with the default anchor, which expects a root-owned store;
        # these fixtures are owned by the test user, so the state reader's owner check must expect that user.
        import om_admin_store as st_mod
        original = st_mod.Store.__init__

        def init(store, root=st_mod.ROOT, anchor=st_mod.ANCHOR):
            original(store, root, anchor)
            if pathlib.Path(root) != st_mod.ROOT:
                store.owner = os.getuid()

        patcher = patch.object(st_mod.Store, '__init__', init)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    async def _wait_for(predicate, *, timeout: float = 2.0, step: float = 0.015) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            await asyncio.sleep(step)
        return bool(predicate())

    def test_wal_commit_tails_once_without_retriggering_on_sqlite_close(self):
        async def exercise(root, writer, db_path):
            comms_path = root / 'om/comms.ndjson'
            stop = asyncio.Event()
            polls = 0
            poll = comms.CommsTailer.poll

            def count_poll(tailer):
                nonlocal polls
                polls += 1
                return poll(tailer)

            with patch.object(comms.CommsTailer, 'poll', count_poll):
                task = asyncio.create_task(comms.run_comms_daemon(
                    comms_path=comms_path, orca_db_path=db_path, debounce_s=0.02,
                    stop_event=stop, role_loader=lambda: [], wake_allowed=lambda: False,
                ))
                try:
                    await asyncio.sleep(0)
                    self.assertEqual(polls, 1)
                    writer.execute(
                        "INSERT INTO messages(id, from_handle, to_handle, subject, type) "
                        "VALUES ('msg_wal', 'term_worker', 'run:run_1', 'Finished', 'worker_done')"
                    )
                    writer.commit()
                    self.assertTrue(await self._wait_for(lambda: any(
                        event['id'] == 'msg_wal' for event in comms.read_events(comms_path)
                    )))
                    # The real SQLite poll opens and closes the WAL. Allow several debounce
                    # intervals for a spurious follow-up to run, with the writer now idle.
                    await asyncio.sleep(0.15)
                    self.assertEqual(polls, 2, 'WAL close without a write retriggered polling')
                finally:
                    stop.set()
                    await task

        with tempfile.TemporaryDirectory() as tmp, closing(_make_orca_db()) as schema:
            root = pathlib.Path(tmp)
            db_path = root / 'orchestration.db'
            with closing(sqlite3.connect(db_path)) as writer:
                schema.backup(writer)
                self.assertEqual(writer.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))
                asyncio.run(exercise(root, writer, db_path))

    def test_real_inotify_ignores_slow_cache_commits_and_keeps_quota_wakes(self):
        from om_work import slow_inputs as inputs
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            monitor_dir = root / 'monitor'
            start = 1_790_000_000.0
            cache = {'schema': inputs.SCHEMA,
                     'github': {'rows': [{'number': 608}], 'observed_at': start}}
            path = inputs.save_atomic(monitor_dir, cache)
            inotify = comms.InotifyWatcher()
            self.addCleanup(inotify.close)
            self.assertTrue(inotify.available)
            watcher = wake.ProjectionInputWatcher(monitor_dir=monitor_dir)
            watcher.sync_watches(inotify)

            def assert_ignored_commit():
                events = inotify.drain()
                self.assertTrue(any(base == monitor_dir and name == path.name and mask & wake.IN_MOVED_TO
                                    for base, mask, name in events))
                self.assertEqual(watcher.handle_events(events),
                                 {'wake': False, 'roles': False, 'rearm': False, 'reasons': set()})

            cache['github']['observed_at'] = start + 100
            inputs.save_atomic(monitor_dir, cache)
            assert_ignored_commit()

            # A writer outside the producer changes content without creating a latch.
            staged = root / 'slow-cache-replacement'
            cache['github']['rows'] = [{'number': 609}]
            staged.write_text(json.dumps(cache), encoding='utf-8')
            staged.replace(path)
            assert_ignored_commit()

            monitor_dir.rename(root / 'old-monitor')
            routed = watcher.handle_events(inotify.drain())
            self.assertTrue(routed['wake'] and routed['rearm'])
            watcher.sync_watches(inotify)
            inputs.save_atomic(monitor_dir, cache)
            watcher.sync_watches(inotify)
            routed = watcher.handle_events(inotify.drain())
            self.assertTrue(routed['wake'] and routed['rearm'])
            watcher.sync_watches(inotify)
            inputs.save_atomic(monitor_dir, cache)
            assert_ignored_commit()

            for name in ('orca-quota-cache.json', 'orca-quota-history.json'):
                with self.subTest(name=name):
                    staged.write_text('{}', encoding='utf-8')
                    staged.replace(monitor_dir / name)
                    self.assertEqual(watcher.handle_events(inotify.drain()),
                                     {'wake': True, 'roles': False, 'rearm': False, 'reasons': {'monitor-cache'}})

            self.assertEqual(watcher.handle_events([(None, wake.IN_Q_OVERFLOW, '')]),
                             {'wake': True, 'roles': True, 'rearm': True, 'reasons': {'overflow'}})

    def test_real_inotify_nested_pod_append_atomic_replace_rearm_and_monitor_state_ignored(self):
        import os
        import om_admin_store as st
        import om_monitor as mon
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)
            comms_path = root / 'om/comms.ndjson'
            wake_path = root / 'om/wake.pending'
            pod_dir = root / 'pod'
            obj_repo = pod_dir / 'objectives/j3w1--os'
            obj_repo.mkdir(parents=True)
            obj_log = obj_repo / 'item33.jsonl'
            obj_log.write_text('{"event":"opened"}\n', encoding='utf-8')
            pod_cfg = root / 'pod-config/config.yaml'
            pod_cfg.parent.mkdir(parents=True)
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            mon_dir = root / 'monitor'
            mon_dir.mkdir(parents=True)
            rel_file = root / 'installed/release.json'
            rel_file.parent.mkdir(parents=True)
            rel_file.write_text('{"version":"5.0.8"}\n', encoding='utf-8')
            rel_receipt = root / 'var/release-update-status.json'
            rel_receipt.parent.mkdir(parents=True)
            rel_receipt.write_text('{"status":"complete"}\n', encoding='utf-8')

            async def exercise():
                stop = asyncio.Event()
                wake_clock = _WakeClock()
                task = asyncio.create_task(comms.run_comms_daemon(
                    comms_path=comms_path, orca_db_path=db_path, admin_dir=store.root,
                    wake_path=wake_path, pod_dir=pod_dir, pod_config=pod_cfg,
                    monitor_dir=mon_dir, release_file=rel_file, release_receipt=rel_receipt,
                    debounce_s=0.01, safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [], clock=wake_clock,
                ))
                try:
                    await asyncio.sleep(0.05)
                    wake.clear_pending(wake_path)

                    # 1. Nested Pod objective `.jsonl` append wakes after a quiet period.
                    wake_clock.elapse_quiet_period()
                    with obj_log.open('a', encoding='utf-8') as fh:
                        fh.write('{"event":"assigned","assignment":"a4"}\n')
                    self.assertTrue(await self._wait_for(wake_path.exists), 'nested Pod append must signal wake')
                    self.assertIn('pod-objectives', wake_path.read_text(encoding='utf-8'))
                    wake.clear_pending(wake_path)

                    # 2. Brand-new repo dir under objectives/ is dynamically armed for nested appends
                    new_repo = pod_dir / 'objectives/j3w1--other-repo'
                    wake_clock.elapse_quiet_period()
                    new_repo.mkdir()
                    self.assertTrue(await self._wait_for(wake_path.exists), 'new repo dir creation must wake')
                    wake.clear_pending(wake_path)
                    new_log = new_repo / 'obj.jsonl'
                    wake_clock.elapse_quiet_period()
                    new_log.write_text('{"event":"opened"}\n', encoding='utf-8')
                    self.assertTrue(await self._wait_for(wake_path.exists), 'file in newly armed repo dir must wake')
                    wake.clear_pending(wake_path)

                    # 3. Moving and recreating objectives/ re-arms inotify for subsequent nested appends
                    moved_obj = pod_dir / 'objectives.old'
                    wake_clock.elapse_quiet_period()
                    os.replace(pod_dir / 'objectives', moved_obj)
                    (pod_dir / 'objectives/j3w1--os').mkdir(parents=True)
                    recreated_log = pod_dir / 'objectives/j3w1--os/rearmed.jsonl'
                    recreated_log.write_text('{"event":"recreated"}\n', encoding='utf-8')
                    self.assertTrue(await self._wait_for(wake_path.exists), 'recreated objectives dir must wake')
                    wake.clear_pending(wake_path)
                    await asyncio.sleep(0.03)
                    wake_clock.elapse_quiet_period()
                    with recreated_log.open('a', encoding='utf-8') as fh:
                        fh.write('{"event":"post-rearm-append"}\n')
                    self.assertTrue(await self._wait_for(wake_path.exists), 'append after objectives re-arm must wake')
                    wake.clear_pending(wake_path)

                    # 4. Atomic replaces for admin/ops, pod/config.yaml, release stamp, release receipt, quota cache
                    wake_clock.elapse_quiet_period()
                    for target, body in (
                        (store.ops / 'op-abcdef012345.json', '{"id":"op-abcdef012345","state":"running"}\n'),
                        (pod_cfg, 'paused_agents: [codex]\n'),
                        (rel_file, '{"version":"5.0.9"}\n'),
                        (rel_receipt, '{"status":"complete","to_version":"5.0.9"}\n'),
                        (mon_dir / 'orca-quota-cache.json', '{}\n'),
                    ):
                        tmp_f = target.with_name('.' + target.name + '.tmp')
                        tmp_f.write_text(body, encoding='utf-8')
                        os.replace(tmp_f, target)
                        self.assertTrue(
                            await self._wait_for(wake_path.exists),
                            f'atomic replace of {target.name} must signal wake',
                        )
                        wake.clear_pending(wake_path)

                    # 5. Unrelated monitor state.json and om-status.json writes MUST be ignored
                    (mon_dir / 'state.json').write_text('{"counters":{"sweeps":99}}\n', encoding='utf-8')
                    (mon_dir / 'om-status.json').write_text('{"generated_at":1}\n', encoding='utf-8')
                    await asyncio.sleep(0.08)
                    self.assertFalse(wake_path.exists(), 'unrelated monitor sweep/output writes must not wake')

                    # 6. Monitoring inactive suppresses wake creation
                    mon.disable(store, by='test')
                    await asyncio.sleep(0.05)
                    wake.clear_pending(wake_path)
                    wake_clock.elapse_quiet_period()
                    with recreated_log.open('a', encoding='utf-8') as fh:
                        fh.write('{"event":"while-inactive"}\n')
                    await asyncio.sleep(0.08)
                    self.assertFalse(wake_path.exists(), 'inactive monitoring must not create wake.pending')
                finally:
                    stop.set()
                    await task

            asyncio.run(exercise())

    def test_real_inotify_worker_start_route_stop_wake_and_message_only_ignored_end_to_end(self):
        import threading
        import time
        import types
        import om_admin_store as st
        import om_core as c
        import om_monitor as mon
        from om_work import projection as proj
        from om_work import status as om_st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir(parents=True)
            pod_dir = root / '.local/state/pod'
            obj_log = pod_dir / 'objectives/j3w1--os/e2e.jsonl'
            obj_log.parent.mkdir(parents=True)
            obj_log.write_text('{"event":"opened"}\n', encoding='utf-8')
            pod_cfg = root / '.config/pod/config.yaml'
            pod_cfg.parent.mkdir(parents=True)
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')

            db_path = root / '.config/orca/orchestration.db'
            db_path.parent.mkdir(parents=True)
            conn = sqlite3.connect(db_path)
            conn.execute('PRAGMA journal_mode=WAL')
            support.init_om_test_db(conn)
            conn.executescript("""
                INSERT INTO runs VALUES ('run_e2e', 'E2E Wake', 'term_coord');
            """)
            conn.commit()

            comms_path = mon_dir / 'comms.ndjson'
            roster_path = mon_dir / 'roster.json'
            wake_path = mon_dir / wake.WAKE_PENDING_NAME
            refresh_path = mon_dir / 'refresh.req'
            admin = types.SimpleNamespace(store=store, registered=('os',))
            now = [1_790_000_000.0]
            builds: list[int] = []
            runs: list[dict] = []
            mid_build_gate = [None]

            def fake_build(adm, cache, ts, *, monitor_dir=None, refresh_status=True, **kwargs):
                idx = len(builds) + 1
                builds.append(idx)
                hook = mid_build_gate[0]
                if hook is not None:
                    mid_build_gate[0] = None
                    hook()
                return support.empty_om_build(f'e2e-{idx}')

            monitor = mon.Monitor(store=store, root=mon_dir, admin=lambda: admin, clock=lambda: now[0])

            async def exercise_e2e():
                stop = asyncio.Event()
                loop = asyncio.get_running_loop()
                wake_clock = _WakeClock()

                # Real PathExists wake driver (emulates om-projection.path -> oneshot project-status):
                # ONLY invokes Monitor.project_status() when wake.pending or refresh.req exists on disk.
                async def path_exists_driver():
                    while not stop.is_set():
                        if wake_path.exists() or refresh_path.exists():
                            now[0] += 1.0
                            res = await loop.run_in_executor(None, monitor.project_status)
                            runs.append(res)
                        else:
                            await asyncio.sleep(0.01)

                daemon = asyncio.create_task(comms.run_comms_daemon(
                    comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                    admin_dir=store.root, wake_path=wake_path, pod_dir=pod_dir, pod_config=pod_cfg,
                    monitor_dir=mon_dir, debounce_s=0.01, safety_tick_s=30.0,
                    stop_event=stop, role_loader=lambda: [], clock=wake_clock,
                ))
                driver = asyncio.create_task(path_exists_driver())
                try:
                    # Startup roster publication wakes initial build through PathExists driver (no manual call!)
                    startup_deadline = time.monotonic() + 2.0
                    self.assertTrue(await self._wait_for(lambda: len(builds) >= 1), 'initial PathExists wake must build')
                    self.assertTrue(
                        await self._wait_for(lambda: bool(runs), timeout=startup_deadline - time.monotonic()),
                        'initial PathExists run must finish before counting worker-start runs',
                    )
                    base_builds = len(builds)
                    base_runs = len(runs)

                    # 1. Worker start committed to WAL -> inotify -> roster.json -> wake.pending -> PathExists rebuilds
                    wake_clock.elapse_quiet_period()
                    conn.execute(
                        "INSERT INTO tasks(id, run_id, task_title, spec, status) "
                        "VALUES ('t_e2e', 'run_e2e', 'build-deep · live', 'spec', 'dispatched')"
                    )
                    conn.execute(
                        "INSERT INTO dispatch_contexts VALUES "
                        "('ctx_e2e', 'run_e2e', 't_e2e', 'term_w1', 'term_coord', 'dispatched', '2026-11-27 00:01:00')"
                    )
                    conn.execute(
                        "INSERT INTO worker_dispatches VALUES ('ctx_e2e', 'ready', 'term_w1', "
                        "'{\"launch\":{\"effective\":{\"agent\":\"codex\",\"model\":\"gpt-6.2-sol\",\"effort\":\"high\"}}}', "
                        "'2026-11-27 00:01:00', '2026-11-27 00:01:00')"
                    )
                    conn.commit()
                    self.assertTrue(
                        await self._wait_for(lambda: len(builds) == base_builds + 1),
                        'worker start must trigger wake-driven rebuild',
                    )
                    # The driver records the run only after project_status returns, so on a slow runner the
                    # worker-start run can land after its build. Count it before measuring the message window.
                    self.assertTrue(
                        await self._wait_for(lambda: len(runs) == base_runs + 1),
                        'worker start must record exactly one PathExists run',
                    )
                    await asyncio.sleep(0.05)

                    # 2. Message-only commit FROM THE LIVE WORKER updates comms.ndjson and roster.said,
                    #    yet MUST NOT trigger wake.pending or any PathExists projection run!
                    runs_before_msg = len(runs)
                    builds_before_msg = len(builds)
                    conn.execute(
                        "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                        "VALUES ('msg_e2e_1', 'run_e2e', 'term_w1', 'term_coord', 'noisy update', 'BODY', 'status', 'normal', '{}', '2026-11-27 00:01:30')"
                    )
                    conn.commit()
                    self.assertTrue(
                        await self._wait_for(lambda: any(e['id'] == 'msg_e2e_1' for e in comms.read_events(comms_path, limit=10))),
                        'comms ring must still tail the message',
                    )
                    await asyncio.sleep(0.08)
                    self.assertEqual(comms.read_roster(roster_path)['agents'][0]['said'], 'noisy update')
                    self.assertEqual(len(runs), runs_before_msg, 'message-only WAL commit must not wake PathExists')
                    self.assertEqual(len(builds), builds_before_msg)

                    # 3. Route change committed to WAL (effective launch route) -> wake-driven rebuild
                    wake_clock.elapse_quiet_period()
                    conn.execute(
                        "UPDATE worker_dispatches SET start_options = "
                        "'{\"launch\":{\"effective\":{\"agent\":\"antigravity\",\"model\":\"gemini-4-neon-high\",\"effort\":\"high\"}}}', "
                        "updated_at = '2026-11-27 00:02:00' WHERE dispatch_id = 'ctx_e2e'"
                    )
                    conn.commit()
                    self.assertTrue(
                        await self._wait_for(lambda: len(builds) == builds_before_msg + 1),
                        'route change must trigger wake-driven rebuild',
                    )
                    await asyncio.sleep(0.05)

                    # 4. Dock model change (when launch has no model) -> wake-driven rebuild
                    builds_before_dock = len(builds)
                    wake_clock.elapse_quiet_period()
                    conn.execute(
                        "UPDATE worker_dispatches SET start_options = '{\"agent\":\"codex\"}', "
                        "updated_at = '2026-11-27 00:02:30' WHERE dispatch_id = 'ctx_e2e'"
                    )
                    conn.execute(
                        "INSERT INTO worker_dock_facts VALUES ('ctx_e2e', 'working', 'gpt-6.2-sol', NULL, 1790000100)"
                    )
                    conn.commit()
                    self.assertTrue(
                        await self._wait_for(lambda: len(builds) == builds_before_dock + 1),
                        'worker_dock_facts route update must trigger wake-driven rebuild',
                    )
                    await asyncio.sleep(0.05)

                    # 5. Mid-build real inotify event (nested Pod append while build is in flight) ->
                    #    wake.pending recreated during build survives exit and triggers automatic follow-up build!
                    builds_before_mid = len(builds)
                    mid_started = threading.Event()

                    def hold_build_for_mid_event():
                        mid_started.set()
                        # Give the real inotify daemon time to observe the mid-build append and write wake.pending
                        # while build #N is still in flight.
                        time.sleep(0.12)

                    mid_build_gate[0] = hold_build_for_mid_event
                    # Trigger build #N via worker stop
                    wake_clock.elapse_quiet_period()
                    conn.execute("UPDATE worker_dispatches SET state = 'succeeded', updated_at = '2026-11-27 00:03:00' WHERE dispatch_id = 'ctx_e2e'")
                    conn.execute("UPDATE dispatch_contexts SET status = 'completed' WHERE id = 'ctx_e2e'")
                    conn.commit()
                    self.assertTrue(await self._wait_for(mid_started.is_set), 'worker stop must start build')
                    # While build is actively running, append to nested Pod objective file!
                    wake_clock.elapse_quiet_period()
                    with obj_log.open('a', encoding='utf-8') as fh:
                        fh.write('{"event":"mid-build-real-inotify"}\n')
                    # PathExists driver must run BOTH the worker-stop build AND the follow-up build automatically!
                    self.assertTrue(
                        await self._wait_for(lambda: len(builds) >= builds_before_mid + 2, timeout=3.0),
                        f'mid-build real inotify append must trigger automatic follow-up build (got {len(builds) - builds_before_mid})',
                    )
                    await asyncio.sleep(0.06)
                    self.assertFalse(wake_path.exists(), 'wake latch must settle absent after follow-up build')
                finally:
                    stop.set()
                    await asyncio.gather(daemon, driver)

            try:
                with (patch.object(c, 'HOME', root),
                      patch.object(proj, '_default_build', side_effect=fake_build),
                      patch.object(om_st, 'refresh', side_effect=lambda *_a, **_k: {'status': 'generated', 'at': int(now[0])})):
                    asyncio.run(exercise_e2e())
            finally:
                conn.close()

    def test_db_removal_invalidates_evidence_wakes_once_and_recovers_without_modifying_public_comms(self):
        import os
        import om_admin_store as st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.10'},
                                                  monitoring={'state': 'active'}))
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)
            comms_path = root / 'om/comms.ndjson'
            roster_path = root / 'om/roster.json'
            wake_path = root / 'om/wake.pending'

            def make_db(path: pathlib.Path, model_name: str):
                cn = sqlite3.connect(path)
                cn.execute('PRAGMA journal_mode=WAL')
                support.init_om_test_db(cn)
                cn.executescript("""
                    INSERT INTO runs VALUES ('run_1', 'Obj', 'term_coord');
                    INSERT INTO tasks VALUES ('t_1', 'run_1', NULL, NULL, 'build · one', NULL, 'spec', 'dispatched');
                    INSERT INTO dispatch_contexts VALUES ('ctx_1', 'run_1', 't_1', 'term_w1', 'term_coord', 'dispatched', '2026-11-27 00:01:00');
                """)
                cn.execute(
                    "INSERT INTO worker_dispatches VALUES ('ctx_1', 'ready', 'term_w1', ?, '2026-11-27 00:01:00', '2026-11-27 00:01:00')",
                    (json.dumps({'launch': {'effective': {'agent': 'codex', 'model': model_name, 'effort': 'high'}}}),),
                )
                cn.commit()
                return cn

            conn1 = make_db(db_path, 'gpt-6.1-terra')

            async def exercise():
                stop = asyncio.Event()
                wake_clock = _WakeClock()
                task = asyncio.create_task(comms.run_comms_daemon(
                    comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                    admin_dir=store.root, wake_path=wake_path, debounce_s=0.015,
                    safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [], clock=wake_clock,
                ))
                try:
                    self.assertTrue(await self._wait_for(lambda: roster_path.exists() and wake_path.exists()))
                    tok1, inc1 = wake.roster_metadata_token(roster_path, orca_db=db_path)
                    self.assertIsNone(inc1)
                    self.assertTrue(tok1.startswith('orca-roster:v1:'))
                    wake.clear_pending(wake_path)

                    roster_before = roster_path.read_bytes()
                    comms_before = comms_path.read_bytes() if comms_path.exists() else None

                    # Remove Orca DB -> invalidates worker evidence, wakes ONCE, leaves public comms untouched!
                    conn1.close()
                    for suffix in ('', '-wal', '-shm'):
                        pathlib.Path(str(db_path) + suffix).unlink(missing_ok=True)
                    self.assertTrue(await self._wait_for(wake_path.exists), 'DB removal must wake once')
                    self.assertIn('orca-roster-unavailable', wake_path.read_text(encoding='utf-8'))
                    self.assertEqual(roster_path.read_bytes(), roster_before, 'roster.json public output must not be modified on outage')
                    self.assertEqual(comms_path.read_bytes() if comms_path.exists() else None, comms_before)
                    _tok_unavail, inc_unavail = wake.roster_metadata_token(roster_path, orca_db=db_path)
                    self.assertEqual(inc_unavail, 'orca-roster:unavailable')

                    # Clearing the wake latch does NOT re-wake repeatedly while still unavailable
                    wake.clear_pending(wake_path)
                    await asyncio.sleep(0.08)
                    self.assertFalse(wake_path.exists(), 'repeated outage ticks must not storm wakes')

                    # Replacement DB recovers evidence, updates roster, wakes once, and restores authoritative token
                    tmp_db = root / 'orca/new.db'
                    conn2 = make_db(tmp_db, 'gpt-6.2-sol')
                    conn2.close()
                    wake_clock.elapse_quiet_period()
                    os.replace(tmp_db, db_path)
                    self.assertTrue(await self._wait_for(wake_path.exists), 'DB recovery must wake')
                    self.assertTrue(await self._wait_for(
                        lambda: (comms.read_roster(roster_path) or {}).get('agents', [{}])[0].get('model') == 'gpt-6.2-sol'
                    ))
                    tok2, inc2 = wake.roster_metadata_token(roster_path, orca_db=db_path)
                    self.assertIsNone(inc2)
                    self.assertNotEqual(tok2, tok1)
                finally:
                    stop.set()
                    await task

            asyncio.run(exercise())

    def test_truncated_65_worker_dock_model_wakes_and_explicit_unknown_without_authoritative_generation(self):
        import om_admin_store as st
        from om_work import wake

        for with_dock_rev in (True, False):
            with self.subTest(with_dock_rev=with_dock_rev), tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                store = st.Store(root / 'admin', root / 'anchor')
                store.init()
                store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.10'},
                                                      monitoring={'state': 'active'}))
                db_path = root / 'orca/orchestration.db'
                db_path.parent.mkdir(parents=True)
                comms_path = root / 'om/comms.ndjson'
                roster_path = root / 'om/roster.json'
                wake_path = root / 'om/wake.pending'

                conn = sqlite3.connect(db_path)
                conn.execute('PRAGMA journal_mode=WAL')
                support.init_om_test_db(conn)
                conn.executescript("""
                    INSERT INTO runs VALUES ('run_65', 'Scale 65', 'term_coord');
                """)
                if with_dock_rev:
                    conn.executescript("""
                        CREATE TABLE worker_dock_revision (id INTEGER PRIMARY KEY CHECK(id = 1), revision INTEGER NOT NULL);
                        INSERT INTO worker_dock_revision VALUES (1, 1);
                        CREATE TRIGGER tr_dock_ins AFTER INSERT ON worker_dock_facts BEGIN
                            UPDATE worker_dock_revision SET revision = revision + 1 WHERE id = 1;
                        END;
                        CREATE TRIGGER tr_dock_upd AFTER UPDATE ON worker_dock_facts BEGIN
                            UPDATE worker_dock_revision SET revision = revision + 1 WHERE id = 1;
                        END;
                    """)
                for i in range(1, 66):
                    cid = f'ctx_{i:03d}'
                    tid = f'task_{i:03d}'
                    wh = f'term_w{i:03d}'
                    ts = f'2026-11-27 00:{i // 60:02d}:{i % 60:02d}'
                    conn.execute("INSERT INTO tasks VALUES (?, 'run_65', NULL, NULL, ?, NULL, 'spec', 'dispatched')",
                                 (tid, f'build · w{i}'))
                    conn.execute("INSERT INTO dispatch_contexts VALUES (?, 'run_65', ?, ?, 'term_coord', 'dispatched', ?)",
                                 (cid, tid, wh, ts))
                    conn.execute("INSERT INTO worker_dispatches VALUES (?, 'ready', ?, '{\"agent\":\"codex\"}', ?, ?)",
                                 (cid, wh, ts, ts))
                    conn.execute("INSERT INTO worker_dock_facts VALUES (?, 'working', 'gpt-6.1-terra', NULL, 1790000000)",
                                 (cid,))
                conn.commit()

                async def exercise():
                    stop = asyncio.Event()
                    wake_clock = _WakeClock()
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                        admin_dir=store.root, wake_path=wake_path, debounce_s=0.015,
                        safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [], clock=wake_clock,
                    ))
                    try:
                        self.assertTrue(await self._wait_for(lambda: roster_path.exists() and wake_path.exists()))
                        self.assertEqual(len(comms.read_roster(roster_path)['agents']), comms.ROSTER_MAX)
                        tok1, inc1 = wake.roster_metadata_token(roster_path, orca_db=db_path)
                        self.assertIsNone(inc1, '65 workers within LIVE_METADATA_CAP must produce an authoritative token')
                        self.assertTrue(tok1.startswith('orca-roster:v1:'))
                        wake.clear_pending(wake_path)
                        await asyncio.sleep(0.05)
                        wake.clear_pending(wake_path)

                        # 1. Message-only commit (including from worker 65) MUST stay ignored and keep token unchanged
                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('msg_w65', 'run_65', 'term_w065', 'term_coord', 'chat', 'BODY', 'status', 'normal', '{}', '2026-11-27 00:05:00')"
                        )
                        conn.commit()
                        self.assertTrue(await self._wait_for(lambda: any(e['id'] == 'msg_w65' for e in comms.read_events(comms_path, limit=10))))
                        await asyncio.sleep(0.08)
                        self.assertFalse(wake_path.exists(), 'message-only traffic must not wake truncated roster')
                        tok_msg, inc_msg = wake.roster_metadata_token(roster_path, orca_db=db_path)
                        self.assertIsNone(inc_msg)
                        self.assertEqual(tok_msg, tok1)

                        # 2. Worker 65 dock-model update (beyond visible 64-row roster!) MUST wake AND update token!
                        wake_clock.elapse_quiet_period()
                        conn.execute("UPDATE worker_dock_facts SET model = 'gpt-6.2-sol', changed_at = 1790000500 WHERE dispatch_id = 'ctx_065'")
                        conn.commit()
                        self.assertTrue(await self._wait_for(wake_path.exists), 'worker 65 dock-model update must wake')
                        tok2, inc2 = wake.roster_metadata_token(roster_path, orca_db=db_path)
                        self.assertIsNone(inc2)
                        self.assertNotEqual(tok2, tok1)
                        wake.clear_pending(wake_path)
                    finally:
                        stop.set()
                        await task

                try:
                    asyncio.run(exercise())
                    # 3. Direct tailer verification of explicit unknown when > live_metadata_cap and no dock_revision
                    tailer = comms.CommsTailer(db_path, resolver=comms.NodeResolver(), live_metadata_cap=64)
                    agents = tailer.roster()
                    self.assertEqual(len(agents), 64)
                    if with_dock_rev:
                        self.assertEqual(tailer.last_roster_meta['source'], 'dock-revision')
                        self.assertIsNotNone(tailer.last_roster_meta['dock_revision'])
                    else:
                        self.assertEqual(tailer.last_roster_meta['status'], 'unknown')
                        self.assertFalse(tailer.last_roster_meta['authoritative'])
                        self.assertEqual(tailer.last_roster_meta['source'], 'unknown')
                        self.assertIsNone(tailer.last_roster_meta['token'])
                finally:
                    conn.close()

    def test_first_event_bounded_debounce_under_sustained_20ms_pod_and_wal_traffic(self):
        import math
        import om_admin_store as st
        from om_work import wake

        debounce_s = 0.075
        tick_s = 0.020
        # Measure progress in writes, so scheduler pauses don't count against either side of the test.
        # Allow four write ticks for inotify delivery, latch publication and observation.
        pod_tick_limit = math.ceil(debounce_s / tick_s) + 4
        wal_tick_limit = math.ceil(2 * debounce_s / tick_s) + 4  # WAL poll and wake each debounce.

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.10'},
                                                  monitoring={'state': 'active'}))
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)
            comms_path = root / 'om/comms.ndjson'
            roster_path = root / 'om/roster.json'
            wake_path = root / 'om/wake.pending'
            pod_dir = root / 'pod'
            obj_log = pod_dir / 'objectives/j3w1--os/burst.jsonl'
            obj_log.parent.mkdir(parents=True)
            obj_log.write_text('{"event":"opened"}\n', encoding='utf-8')

            conn = sqlite3.connect(db_path)
            conn.execute('PRAGMA journal_mode=WAL')
            support.init_om_test_db(conn)
            conn.executescript("""
                INSERT INTO runs VALUES ('run_b', 'Burst', 'term_coord');
            """)
            conn.commit()

            async def exercise():
                stop = asyncio.Event()
                wake_clock = _WakeClock()
                # Standard 75ms debounce — old trailing-edge cancel() would starve forever under 20ms bursts!
                task = asyncio.create_task(comms.run_comms_daemon(
                    comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                    admin_dir=store.root, wake_path=wake_path, pod_dir=pod_dir,
                    debounce_s=debounce_s, safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [], clock=wake_clock,
                ))
                try:
                    self.assertTrue(await self._wait_for(lambda: roster_path.exists() and wake_path.exists()))
                    wake.clear_pending(wake_path)
                    await asyncio.sleep(0.10)
                    wake.clear_pending(wake_path)

                    # 1. Sustained 20ms Pod appends for 320ms: wake.pending MUST appear DURING the burst!
                    wake_clock.elapse_quiet_period()
                    appeared_during_pod_burst = None
                    for i in range(16):
                        with obj_log.open('a', encoding='utf-8') as fh:
                            fh.write(f'{{"event":"tick","n":{i}}}\n')
                        await asyncio.sleep(tick_s)
                        if appeared_during_pod_burst is None and wake_path.exists():
                            appeared_during_pod_burst = i + 1
                    self.assertIsNotNone(appeared_during_pod_burst, 'wake.pending must appear during sustained 20ms Pod burst')
                    self.assertLessEqual(appeared_during_pod_burst, pod_tick_limit,
                                         'first-event debounce must bound drain latency in the Pod burst')
                    await asyncio.sleep(0.10)
                    wake.clear_pending(wake_path)

                    # Flush the Pod burst's queued follow-up before checking a fresh WAL burst.
                    (store.root / 'board.json').write_text('{}\n', encoding='utf-8')
                    self.assertTrue(await self._wait_for(wake_path.exists))
                    wake.clear_pending(wake_path)

                    # 2. Sustained 20ms WAL message traffic + worker start on tick 1:
                    #    WAL reader must keep progressing and the first wake must fire during the burst.
                    wake_clock.elapse_quiet_period()
                    conn.execute("INSERT INTO tasks VALUES ('t_b', 'run_b', NULL, NULL, 'build · burst', NULL, 'spec', 'dispatched')")
                    conn.execute("INSERT INTO dispatch_contexts VALUES ('ctx_b', 'run_b', 't_b', 'term_wb', 'term_coord', 'dispatched', '2026-11-27 00:01:00')")
                    conn.execute("INSERT INTO worker_dispatches VALUES ('ctx_b', 'ready', 'term_wb', '{\"agent\":\"codex\"}', '2026-11-27 00:01:00', '2026-11-27 00:01:00')")
                    conn.commit()
                    appeared_during_wal_burst = None
                    for i in range(16):
                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES (?, 'run_b', 'term_wb', 'term_coord', 'burst', 'BODY', 'status', 'normal', '{}', '2026-11-27 00:02:00')",
                            (f'msg_b_{i}',),
                        )
                        conn.commit()
                        await asyncio.sleep(tick_s)
                        if appeared_during_wal_burst is None and wake_path.exists():
                            appeared_during_wal_burst = i + 1
                    self.assertIsNotNone(appeared_during_wal_burst, 'WAL poll + wake must fire during sustained 20ms traffic')
                    self.assertLessEqual(appeared_during_wal_burst, wal_tick_limit,
                                         'first-event debounce must bound drain latency in the WAL burst')
                finally:
                    stop.set()
                    await task

            try:
                asyncio.run(exercise())
            finally:
                conn.close()

    def test_deleted_roster_and_transient_atomic_fail_retry_updates_memo_and_wakes_only_after_persistence(self):
        import om_admin_store as st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.11'},
                                                  monitoring={'state': 'active'}))
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)
            comms_path = root / 'om/comms.ndjson'
            roster_path = root / 'om/roster.json'
            state_path = wake.roster_state_path(roster_path)
            wake_path = root / 'om/wake.pending'

            conn = sqlite3.connect(db_path)
            conn.execute('PRAGMA journal_mode=WAL')
            support.init_om_test_db(conn)
            conn.executescript("""
                INSERT INTO runs VALUES ('run_r', 'Restore', 'term_coord');
                INSERT INTO tasks VALUES ('t_r', 'run_r', NULL, NULL, 'build · restore', NULL, 'spec', 'dispatched');
                INSERT INTO dispatch_contexts VALUES ('ctx_r', 'run_r', 't_r', 'term_wr', 'term_coord', 'dispatched', '2026-11-27 00:01:00');
                INSERT INTO worker_dispatches VALUES ('ctx_r', 'ready', 'term_wr', '{"agent":"codex"}', '2026-11-27 00:01:00', '2026-11-27 00:01:00');
            """)
            conn.commit()

            # Direct unit check: RosterWriter restores deleted roster.json with same content and only updates memo on success.
            real_atomic = comms.proj._atomic_publish

            async def exercise():
                stop = asyncio.Event()
                wake_clock = _WakeClock()
                fail_roster_once = [False]
                fail_roster_seen = [0]
                fail_state_once = [False]
                fail_state_seen = [0]
                state_writes_while_failed = [0]
                wake_seen_while_failed = [False]

                def guarded_atomic(path, payload):
                    if pathlib.Path(path) == roster_path and fail_roster_once[0]:
                        fail_roster_once[0] = False
                        fail_roster_seen[0] += 1
                        raise OSError('ENOSPC')
                    return real_atomic(path, payload)

                real_write_state = wake.write_roster_state

                def guarded_write_state(rpath, **kwargs):
                    if pathlib.Path(rpath) == roster_path:
                        if fail_roster_seen[0] == 1 and not roster_path.exists():
                            state_writes_while_failed[0] += 1
                        if fail_state_once[0]:
                            fail_state_once[0] = False
                            fail_state_seen[0] += 1
                            return False
                    return real_write_state(rpath, **kwargs)

                with (patch.object(comms.proj, '_atomic_publish', side_effect=guarded_atomic),
                      patch.object(wake, 'write_roster_state', side_effect=guarded_write_state)):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                        admin_dir=store.root, wake_path=wake_path, debounce_s=0.02,
                        safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [], clock=wake_clock,
                    ))
                    try:
                        self.assertTrue(await self._wait_for(lambda: roster_path.exists() and state_path.exists() and wake_path.exists()))
                        initial_agents = comms.read_roster(roster_path)['agents']
                        wake.clear_pending(wake_path)
                        await asyncio.sleep(0.06)
                        wake.clear_pending(wake_path)

                        # 1. Delete BOTH roster.json and roster-state.json with one transient atomic write failure
                        #    on roster.json -> same content MUST be restored via retry, companion memo MUST NOT be
                        #    updated before roster.json persists, and wake.pending appears ONLY after persistence!
                        wake_clock.elapse_quiet_period()
                        fail_roster_once[0] = True
                        roster_path.unlink()
                        state_path.unlink()
                        self.assertTrue(await self._wait_for(lambda: fail_roster_seen[0] == 1))
                        if not roster_path.exists() and wake_path.exists():
                            wake_seen_while_failed[0] = True
                        self.assertEqual(state_writes_while_failed[0], 0,
                                         'companion memo must not be written before roster atomic publish succeeds')
                        self.assertFalse(wake_seen_while_failed[0],
                                         'watcher latch must not be set before roster persists')

                        self.assertTrue(await self._wait_for(
                            lambda: roster_path.exists() and state_path.exists() and wake_path.exists()
                        ), 'failed restore must retry automatically and set final watcher latch after persistence')
                        self.assertEqual(comms.read_roster(roster_path)['agents'], initial_agents)
                        self.assertEqual(json.loads(state_path.read_text(encoding='utf-8'))['status'], 'ok')
                        wake.clear_pending(wake_path)
                        await asyncio.sleep(0.06)
                        wake.clear_pending(wake_path)

                        # 2. Message-only commit + retry path: messages appear once (no duplicates) and do NOT wake.
                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('msg_r1', 'run_r', 'term_wr', 'term_coord', 'ping', 'BODY', 'status', 'normal', '{}', '2026-11-27 00:02:00')"
                        )
                        conn.commit()
                        self.assertTrue(await self._wait_for(lambda: any(e['id'] == 'msg_r1' for e in comms.read_events(comms_path, limit=10))))
                        await asyncio.sleep(0.08)
                        self.assertFalse(wake_path.exists(), 'message-only commit must stay ignored')
                        self.assertEqual([e['id'] for e in comms.read_events(comms_path, limit=20)].count('msg_r1'), 1)

                        # 3. Transient failure on companion state write alone -> retries and wakes only after persistence.
                        wake_clock.elapse_quiet_period()
                        fail_state_once[0] = True
                        state_path.unlink()
                        self.assertTrue(await self._wait_for(lambda: fail_state_seen[0] == 1))
                        self.assertTrue(await self._wait_for(lambda: state_path.exists() and wake_path.exists()))
                        self.assertEqual([e['id'] for e in comms.read_events(comms_path, limit=20)].count('msg_r1'), 1)
                    finally:
                        stop.set()
                        await task

            try:
                asyncio.run(exercise())
            finally:
                conn.close()

    def test_truncated_metadata_query_enforces_sqlite_work_bound_on_100k_closed_pk_only(self):
        from om_work import projection as proj
        from om_work import wake

        # Confirm zero raw sqlite3 usage in hot projection modules.
        proj_src = pathlib.Path(proj.__file__).read_text(encoding='utf-8')
        wake_src = pathlib.Path(wake.__file__).read_text(encoding='utf-8')
        self.assertNotIn('sqlite3.connect', proj_src)
        self.assertNotIn('sqlite3.connect', wake_src)

        for with_dock_rev in (True, False):
            with self.subTest(with_dock_rev=with_dock_rev), tempfile.TemporaryDirectory() as tmp:
                db_path = pathlib.Path(tmp) / 'orchestration.db'
                conn = sqlite3.connect(db_path)
                try:
                    # Primary-key-only schema (no secondary indexes on status/created_at!).
                    support.init_om_test_db(conn)
                    conn.executescript("""
                        INSERT INTO runs VALUES ('run_big', 'Scale 100k', 'term_coord');
                    """)
                    if with_dock_rev:
                        conn.executescript("""
                            CREATE TABLE worker_dock_revision (id INTEGER PRIMARY KEY CHECK(id = 1), revision INTEGER NOT NULL);
                            INSERT INTO worker_dock_revision VALUES (1, 1);
                            CREATE TRIGGER tr_dock_upd AFTER UPDATE ON worker_dock_facts BEGIN
                                UPDATE worker_dock_revision SET revision = revision + 1 WHERE id = 1;
                            END;
                        """)
                    # Insert 100,000 closed dispatches + 65 live dispatches.
                    conn.executemany(
                        "INSERT INTO dispatch_contexts VALUES (?, 'run_big', ?, ?, 'term_coord', 'settled', ?)",
                        [(f'closed_{i:06d}', f'tc_{i:06d}', f'th_{i:06d}', '2026-11-26 00:00:00') for i in range(100_000)],
                    )
                    conn.executemany(
                        "INSERT INTO worker_dispatches VALUES (?, 'stopped', ?, '{}', '2026-11-26 00:00:00', '2026-11-26 00:00:00')",
                        [(f'closed_{i:06d}', f'th_{i:06d}') for i in range(100_000)],
                    )
                    for i in range(1, 66):
                        cid, tid, wh = f'live_{i:03d}', f'tl_{i:03d}', f'term_l{i:03d}'
                        ts = f'2026-11-27 00:{i // 60:02d}:{i % 60:02d}'
                        conn.execute("INSERT INTO tasks VALUES (?, 'run_big', NULL, NULL, ?, NULL, 'spec', 'dispatched')",
                                     (tid, f'build · l{i}'))
                        conn.execute("INSERT INTO dispatch_contexts VALUES (?, 'run_big', ?, ?, 'term_coord', 'dispatched', ?)",
                                     (cid, tid, wh, ts))
                        conn.execute("INSERT INTO worker_dispatches VALUES (?, 'ready', ?, '{\"agent\":\"codex\"}', ?, ?)",
                                     (cid, wh, ts, ts))
                        conn.execute("INSERT INTO worker_dock_facts VALUES (?, 'working', 'gpt-6.1-terra', NULL, 1790000000)",
                                     (cid,))
                    conn.commit()

                    # Use the SAME existing connection via CommsTailer(conn=conn) with default LIVE_METADATA_OP_BUDGET.
                    tailer = comms.CommsTailer(None, conn=conn, resolver=comms.NodeResolver())
                    agents = tailer.roster()
                    self.assertEqual(len(agents), comms.ROSTER_MAX)
                    meta = tailer.last_roster_meta
                    self.assertTrue(meta['truncated'])
                    self.assertTrue(meta['budget_exceeded'], '100k closed PK-only scan must hit SQLite VM work bound')
                    self.assertFalse(meta['authoritative'])
                    if with_dock_rev:
                        self.assertEqual(meta['status'], 'partial')
                        self.assertEqual(meta['source'], 'dock-revision')
                        self.assertEqual(meta['dock_revision'], 1)
                        self.assertEqual(meta['token'], 'dock-rev:1')
                    else:
                        self.assertEqual(meta['status'], 'unknown')
                        self.assertEqual(meta['source'], 'unknown')
                        self.assertIsNone(meta['token'])

                    # Scoped progress handler MUST be cleaned up on exit: subsequent full-table COUNT on the same
                    # connection completes without interruption!
                    total_rows = conn.execute('SELECT COUNT(*) FROM dispatch_contexts').fetchone()[0]
                    self.assertEqual(total_rows, 100_065)

                    # Message-only commit leaves token unchanged; worker 65 dock update advances dock_revision.
                    conn.execute(
                        "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                        "VALUES ('m_100k', 'run_big', 'term_l065', 'term_coord', 'chat', 'BODY', 'status', 'normal', '{}', '2026-11-27 00:05:00')"
                    )
                    conn.commit()
                    tailer.roster()
                    self.assertEqual(tailer.last_roster_meta['token'], meta['token'])

                    if with_dock_rev:
                        conn.execute("UPDATE worker_dock_facts SET model = 'gpt-6.2-sol' WHERE dispatch_id = 'live_065'")
                        conn.commit()
                        tailer.roster()
                        self.assertEqual(tailer.last_roster_meta['dock_revision'], 2)
                        self.assertEqual(tailer.last_roster_meta['token'], 'dock-rev:2')
                finally:
                    conn.close()

    def test_roster_binds_rows_to_db_incarnation_on_mid_read_atomic_replace(self):
        import os
        import om_admin_store as st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)

            def make_db(path: pathlib.Path, model_name: str):
                cn = sqlite3.connect(path)
                cn.execute('PRAGMA journal_mode=WAL')
                support.init_om_test_db(cn)
                cn.executescript("""
                    INSERT INTO runs VALUES ('run_1', 'Obj', 'term_coord');
                    INSERT INTO tasks VALUES ('t_1', 'run_1', NULL, NULL, 'build · one', NULL, 'spec', 'dispatched');
                    INSERT INTO dispatch_contexts VALUES ('ctx_1', 'run_1', 't_1', 'term_w1', 'term_coord', 'dispatched', '2026-11-27 00:01:00');
                """)
                cn.execute(
                    "INSERT INTO worker_dispatches VALUES ('ctx_1', 'ready', 'term_w1', ?, '2026-11-27 00:01:00', '2026-11-27 00:01:00')",
                    (json.dumps({'launch': {'effective': {'agent': 'codex', 'model': model_name, 'effort': 'high'}}}),),
                )
                cn.commit()
                cn.close()

            # 1. Single atomic replacement mid-read retries and binds DB2 rows to DB2 inode (never DB1 rows + DB2 inode).
            make_db(db_path, 'gpt-6.1-terra')
            st1 = db_path.stat()
            tmp_db2 = root / 'orca/db2.sqlite'
            make_db(tmp_db2, 'gpt-6.2-sol')
            st2_orig = tmp_db2.stat()
            self.assertNotEqual((st1.st_dev, st1.st_ino), (st2_orig.st_dev, st2_orig.st_ino))

            real_live_roster = comms.live_roster
            calls = [0]

            def replace_once_inside_read(conn, resolver):
                calls[0] += 1
                rows = real_live_roster(conn, resolver)
                if calls[0] == 1:
                    os.replace(tmp_db2, db_path)
                return rows

            tailer = comms.CommsTailer(db_path, resolver=comms.NodeResolver())
            with patch.object(comms, 'live_roster', side_effect=replace_once_inside_read):
                agents = tailer.roster()

            self.assertEqual(calls[0], 2, 'atomic replacement mid-read must trigger retry')
            self.assertIsNotNone(agents)
            self.assertEqual(agents[0]['model'], 'gpt-6.2-sol')
            st2 = db_path.stat()
            self.assertEqual(tailer.last_roster_meta['db_identity'], [st2.st_dev, st2.st_ino])

            # 2. Persistent atomic replacement racing every attempt -> returns None / unavailable, never mismatched inode;
            #    in daemon mode publishes unavailable and recovers on retry once replacements stop.
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.13'},
                                                  monitoring={'state': 'active'}))
            comms_path = root / 'om/comms.ndjson'
            roster_path = root / 'om/roster.json'
            state_path = wake.roster_state_path(roster_path)
            wake_path = root / 'om/wake.pending'

            race_remaining = [3]

            def replace_on_each_read(conn, resolver):
                rows = real_live_roster(conn, resolver)
                if race_remaining[0] > 0:
                    race_remaining[0] -= 1
                    nxt = root / f'orca/db_race_{race_remaining[0]}.sqlite'
                    make_db(nxt, 'gpt-6.2-sol' if race_remaining[0] == 0 else f'gpt-old-{race_remaining[0]}')
                    os.replace(nxt, db_path)
                return rows

            with patch.object(comms, 'live_roster', side_effect=replace_on_each_read):
                raced_agents = tailer.roster()
            self.assertIsNone(raced_agents)
            self.assertEqual(tailer.last_roster_meta['source'], 'db-replaced')
            self.assertIsNone(tailer.last_roster_meta['db_identity'])

            # Daemon exercise: persistent race on first publish publishes unavailable (never mismatched rows+inode),
            # then automatic retry publishes matching final DB incarnation.
            race_remaining[0] = 3
            seen_states = []
            real_write_state = wake.write_roster_state

            def record_state(rpath, **kwargs):
                seen_states.append(dict(kwargs))
                return real_write_state(rpath, **kwargs)

            async def exercise():
                stop = asyncio.Event()
                with (patch.object(comms, 'live_roster', side_effect=replace_on_each_read),
                      patch.object(wake, 'write_roster_state', side_effect=record_state)):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                        admin_dir=store.root, wake_path=wake_path, debounce_s=0.02,
                        safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [],
                    ))
                    try:
                        self.assertTrue(await self._wait_for(
                            lambda: roster_path.exists() and state_path.exists()
                            and json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'ok',
                        ))
                        self.assertTrue(any(s.get('status') == 'unavailable' for s in seen_states),
                                        f'expected unavailable state during replacement storm, got {seen_states!r}')
                        cur_st = db_path.stat()
                        state_doc = json.loads(state_path.read_text(encoding='utf-8'))
                        self.assertEqual(state_doc['db_identity'], [cur_st.st_dev, cur_st.st_ino])
                        self.assertEqual(comms.read_roster(roster_path)['agents'][0]['model'], 'gpt-6.2-sol')
                        _tok, inc = wake.roster_metadata_token(roster_path, orca_db=db_path)
                        self.assertIsNone(inc)
                    finally:
                        stop.set()
                        await task

            asyncio.run(exercise())

    @asynccontextmanager
    async def _wake_scheduler(self):
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            loop = asyncio.get_running_loop()
            stop = asyncio.Event()
            state = types.SimpleNamespace(now=0.0, monitoring=True, failures=0, tags=set())
            attempts = []
            timers = []
            real_call_later = loop.call_later
            real_request_wake = wake.request_wake

            def call_later(delay, callback, *args, context=None):
                if getattr(callback, '__name__', '') != '_flush_wake':
                    return real_call_later(delay, callback, *args, context=context)
                timer = asyncio.TimerHandle(state.now + delay, callback, args, loop, context=context)
                self.assertFalse(any(not handle.cancelled() for handle, _ in timers),
                                 'only one wake timer may be active')
                timers.append((timer, callback))
                return timer

            def advance(at):
                self.assertGreaterEqual(at, state.now)
                while timers:
                    timer, callback = timers[0]
                    if timer.cancelled():
                        timers.pop(0)
                        continue
                    if timer.when() > at:
                        break
                    timers.pop(0)
                    state.now = timer.when()
                    callback()
                state.now = at

            def request_wake(path, *, reason):
                attempts.append((state.now, reason))
                if state.failures:
                    state.failures -= 1
                    return False
                return real_request_wake(path, reason=reason)

            with (patch.object(loop, 'call_later', side_effect=call_later),
                  patch.object(loop, 'add_reader') as add_reader,
                  patch.object(loop, 'remove_reader'),
                  patch.object(comms, 'InotifyWatcher') as watcher,
                  patch.object(comms, 'CommsTailer') as tailer,
                  patch.object(wake.ProjectionInputWatcher, 'handle_events',
                               side_effect=lambda _events: dict(wake=True, roles=False, rearm=False, reasons=state.tags)),
                  patch.object(wake, 'request_wake', side_effect=request_wake)):
                watcher.return_value.drain.return_value = []
                tailer.return_value.roster.return_value = None
                tailer.return_value.poll.return_value = []
                tailer.return_value.has_more = False
                tailer.return_value.last_roster_meta = {'status': 'ok'}

                def signal(*tags, roster_status='ok'):
                    state.tags = set(tags)
                    tailer.return_value.last_roster_meta['status'] = roster_status
                    add_reader.call_args.args[1]()

                latch = root / 'om/wake.pending'
                task = asyncio.create_task(comms.run_comms_daemon(
                    comms_path=root / 'om/comms.ndjson', orca_db_path=root / 'orca/orchestration.db',
                    admin_dir=root / 'admin', wake_path=latch, debounce_s=0.125, stop_event=stop,
                    role_loader=lambda: [], wake_allowed=lambda: state.monitoring, clock=lambda: state.now,
                ))
                try:
                    await asyncio.sleep(0)
                    yield types.SimpleNamespace(advance=advance, signal=signal, latch=latch,
                                                attempts=attempts, state=state, stop=stop)
                finally:
                    stop.set()
                    await task
                    self.assertTrue(all(handle.cancelled() for handle, _ in timers))

    def test_bulk_wake_uses_fixed_deadline_and_short_debounce_after_quiet(self):
        async def exercise():
            async with self._wake_scheduler() as wake:
                wake.signal('pod', 'pod-objectives')
                wake.advance(0.0625)
                wake.signal('admin:ops')
                self.assertEqual(wake.attempts, [])
                wake.advance(0.125)
                self.assertEqual(wake.attempts, [(0.125, 'admin:ops,pod,pod-objectives')])

                wake.advance(1.0)
                wake.signal('pod', 'pod-objectives')
                wake.advance(20.0)
                wake.signal('admin:ops', 'pod')
                wake.advance(35.0)
                wake.signal('orca-roster')
                self.assertEqual(len(wake.attempts), 1)
                wake.advance(35.125)
                self.assertEqual(wake.attempts[1:], [(35.125, 'admin:ops,orca-roster,pod,pod-objectives')])

                wake.advance(70.0625)
                wake.signal('admin:ops')
                self.assertEqual(len(wake.attempts), 2)
                wake.advance(70.125)
                self.assertEqual(wake.attempts[2:], [(70.125, 'admin:ops')])

                wake.advance(106.0)
                self.assertEqual(len(wake.attempts), 3)
                wake.signal('orca-roster')
                wake.advance(106.0625)
                self.assertEqual(len(wake.attempts), 3)
                wake.advance(106.125)
                self.assertEqual(wake.attempts[3:], [(106.125, 'orca-roster')])

                wake.advance(107.0)
                wake.signal('admin:ops')
                wake.stop.set()
                wake.advance(141.125)
                self.assertEqual(len(wake.attempts), 4)

        asyncio.run(exercise())

    def test_mixed_and_nonbulk_wakes_bypass_the_bulk_deadline_once(self):
        async def exercise():
            async with self._wake_scheduler() as wake:
                wake.signal('pod')
                wake.advance(0.125)
                cases = (
                    (('admin:owner-requests', 'pod-objectives'), 'ok'),
                    (('admin:requests',), 'ok'),
                    (('monitor-cache',), 'ok'),
                    (('admin',), 'ok'),
                    (('release',), 'ok'),
                    (('release-receipt',), 'ok'),
                    (('overflow',), 'ok'),
                    (('rearm',), 'ok'),
                    (('orca-roster-unavailable',), 'ok'),
                    (('orca-roster',), 'partial'),
                    (('orca-roster',), 'unknown'),
                    (('pod-config',), 'ok'),
                    ((), 'ok'),  # Unclassified wake falls back to 'input'.
                )
                for index, (tags, status) in enumerate(cases):
                    with self.subTest(tags=tags, status=status):
                        start = wake.state.now
                        wake.advance(start + 1.0)
                        wake.signal('admin:ops')
                        wake.advance(start + 2.0)
                        wake.signal(*tags, roster_status=status)
                        wake.advance(start + 2.0625)
                        wake.signal('pod')
                        self.assertEqual(len(wake.attempts), index + 1)
                        wake.advance(start + 2.125)
                        reasons = ','.join(sorted({'admin:ops', 'pod', *(tags or ('input',))}))
                        self.assertEqual(wake.attempts[index + 1:], [(start + 2.125, reasons)])

                start = wake.state.now
                wake.advance(start + 1.0)
                wake.signal('pod')
                wake.advance(start + 34.9375)
                wake.signal('monitor-cache')
                wake.advance(start + 35.0)
                self.assertEqual(wake.attempts[-1], (start + 35.0, 'monitor-cache,pod'))
                wake.advance(start + 72.0)
                self.assertEqual(len(wake.attempts), len(cases) + 2)

        asyncio.run(exercise())

    def test_failed_wake_latch_retains_reasons_and_retries_only_while_monitoring_active(self):
        async def exercise():
            async with self._wake_scheduler() as wake:
                wake.signal('pod')
                wake.advance(0.125)
                wake.latch.unlink()

                wake.advance(1.0)
                wake.signal('pod')
                wake.advance(20.0)
                wake.signal('admin:ops')
                wake.state.failures = 2
                wake.advance(35.0)
                self.assertEqual(len(wake.attempts), 1)
                wake.advance(35.25)
                self.assertEqual(wake.attempts[1:], [(35.125, 'admin:ops,pod'), (35.25, 'admin:ops,pod')])
                self.assertFalse(wake.latch.exists())
                wake.advance(35.3125)
                wake.signal('pod-objectives')
                wake.signal('monitor-cache')
                wake.advance(35.5)
                self.assertEqual(wake.attempts[3:], [(35.5, 'admin:ops,monitor-cache,pod,pod-objectives')])
                self.assertIn('admin:ops,monitor-cache,pod,pod-objectives', wake.latch.read_text(encoding='utf-8'))
                wake.latch.unlink()

                wake.advance(36.0)
                wake.signal('admin:ops')
                wake.advance(70.375)
                self.assertEqual(len(wake.attempts), 4)
                wake.state.monitoring = False
                wake.advance(70.5)
                self.assertEqual(len(wake.attempts), 4)
                self.assertFalse(wake.latch.exists())

                wake.advance(71.0)
                wake.state.monitoring = True
                wake.state.failures = 1
                wake.signal('admin:requests')
                wake.advance(71.125)
                self.assertEqual(wake.attempts[4:], [(71.125, 'admin:requests')])
                wake.state.monitoring = False
                wake.advance(71.25)
                self.assertEqual(len(wake.attempts), 5)
                self.assertFalse(wake.latch.exists())

                wake.state.monitoring = True
                wake.signal('monitor-cache')
                wake.advance(71.375)
                self.assertEqual(wake.attempts[5:], [(71.375, 'monitor-cache')])

        asyncio.run(exercise())

    def test_roster_dir_move_self_rearms_replacement_inode_for_subsequent_deletion(self):
        import os
        import om_admin_store as st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.13'},
                                                  monitoring={'state': 'active'}))
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)
            conn = sqlite3.connect(db_path)
            conn.execute('PRAGMA journal_mode=WAL')
            conn.executescript("""
                CREATE TABLE runs (id TEXT PRIMARY KEY, objective TEXT NOT NULL, coordinator_handle TEXT);
                CREATE TABLE tasks (id TEXT PRIMARY KEY, run_id TEXT, parent_id TEXT, created_by_terminal_handle TEXT,
                                    task_title TEXT, display_name TEXT, spec TEXT NOT NULL, status TEXT);
                CREATE TABLE dispatch_contexts (id TEXT PRIMARY KEY, run_id TEXT, task_id TEXT,
                                                assignee_handle TEXT, creator_handle TEXT, status TEXT, created_at TEXT);
                CREATE TABLE worker_dispatches (dispatch_id TEXT PRIMARY KEY, state TEXT, agent_terminal_handle TEXT,
                                                start_options TEXT, created_at TEXT, updated_at TEXT);
                CREATE TABLE messages (id TEXT, run_id TEXT, from_handle TEXT, to_handle TEXT, subject TEXT,
                                       body TEXT, type TEXT, priority TEXT, payload TEXT,
                                       sequence INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT);
                CREATE TABLE message_dispatch_provenance (message_id TEXT PRIMARY KEY, dispatch_id TEXT, task_id TEXT);
            """)
            conn.commit()

            roster_dir = root / 'om'
            comms_path = roster_dir / 'comms.ndjson'
            roster_path = roster_dir / 'roster.json'
            state_path = wake.roster_state_path(roster_path)
            wake_path = roster_dir / 'wake.pending'
            aside_dir = root / 'om-aside'

            async def exercise():
                stop = asyncio.Event()
                wake_clock = _WakeClock()
                # Safety tick 30s is well outside our 2s assertion window: recovery MUST be driven by kernel inotify.
                task = asyncio.create_task(comms.run_comms_daemon(
                    comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                    admin_dir=store.root, wake_path=wake_path, debounce_s=0.02,
                    safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [], clock=wake_clock,
                ))
                try:
                    self.assertTrue(await self._wait_for(
                        lambda: roster_path.exists() and state_path.exists() and wake_path.exists(),
                    ))
                    orig_dir_ino = roster_dir.stat().st_ino
                    wake.clear_pending(wake_path)
                    await asyncio.sleep(0.06)
                    wake.clear_pending(wake_path)

                    # Move roster_dir aside (IN_MOVE_SELF): daemon must recreate roster_dir + both files AND rearm new inode.
                    wake_clock.elapse_quiet_period()
                    os.rename(roster_dir, aside_dir)
                    self.assertTrue(await self._wait_for(
                        lambda: roster_path.exists() and state_path.exists() and wake_path.exists(),
                        timeout=2.0,
                    ), 'IN_MOVE_SELF must recreate roster directory and restore both files')
                    new_dir_ino = roster_dir.stat().st_ino
                    self.assertNotEqual(new_dir_ino, orig_dir_ino)
                    wake.clear_pending(wake_path)
                    await asyncio.sleep(0.06)
                    wake.clear_pending(wake_path)

                    # Second deletion on the REPLACEMENT directory MUST trigger inotify recovery + wake (outside safety sweep).
                    wake_clock.elapse_quiet_period()
                    state_path.unlink()
                    self.assertTrue(await self._wait_for(
                        lambda: state_path.exists() and wake_path.exists(),
                        timeout=2.0,
                    ), 'second deletion in replaced roster_dir must recover via inotify without waiting for safety sweep')
                finally:
                    stop.set()
                    await task

            try:
                asyncio.run(exercise())
            finally:
                conn.close()

    def test_roster_before_message_preserved_across_recoverable_publish_failure(self):
        import om_admin_store as st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.13'},
                                                  monitoring={'state': 'active'}))
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)
            comms_path = root / 'om/comms.ndjson'
            roster_path = root / 'om/roster.json'
            state_path = wake.roster_state_path(roster_path)
            wake_path = root / 'om/wake.pending'

            conn = sqlite3.connect(db_path)
            conn.execute('PRAGMA journal_mode=WAL')
            support.init_om_test_db(conn, dock_facts=False)
            conn.executescript("""
                INSERT INTO runs VALUES ('run_o', 'Order', 'term_coord');
            """)
            conn.commit()

            real_atomic = comms.proj._atomic_publish
            real_append_many = comms.CommsRingWriter.append_many
            fail_roster_writes = [0]
            roster_write_failures = [0]
            roster_ids_at_append: list[tuple[list[str], list[str]]] = []

            def guarded_atomic(path, payload):
                if pathlib.Path(path) == roster_path and fail_roster_writes[0] > 0:
                    fail_roster_writes[0] -= 1
                    roster_write_failures[0] += 1
                    raise OSError('ENOSPC')
                return real_atomic(path, payload)

            def observe_append(self_ring, events):
                cur_roster = comms.read_roster(roster_path) or {}
                dids = [a.get('dispatch_id', '') for a in cur_roster.get('agents') or ()]
                roster_ids_at_append.append((dids, [e['id'] for e in events]))
                return real_append_many(self_ring, events)

            async def exercise_ordering():
                stop = asyncio.Event()
                with (patch.object(comms.proj, '_atomic_publish', side_effect=guarded_atomic),
                      patch.object(comms.CommsRingWriter, 'append_many', observe_append)):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                        admin_dir=store.root, wake_path=wake_path, debounce_s=0.02,
                        safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [],
                    ))
                    try:
                        self.assertTrue(await self._wait_for(lambda: roster_path.exists() and state_path.exists()))
                        # Inject two transient roster publish failures, then commit a new worker + its messages to WAL.
                        fail_roster_writes[0] = 2
                        conn.execute(
                            "INSERT INTO tasks VALUES ('t_new', 'run_o', NULL, NULL, 'build · order', NULL, 'spec', 'dispatched')"
                        )
                        conn.execute(
                            "INSERT INTO dispatch_contexts VALUES ('ctx_new', 'run_o', 't_new', 'term_wnew', 'term_coord', 'dispatched', '2026-11-27 00:01:00')"
                        )
                        conn.execute(
                            "INSERT INTO worker_dispatches VALUES ('ctx_new', 'ready', 'term_wnew', "
                            "'{\"launch\":{\"effective\":{\"agent\":\"codex\",\"model\":\"gpt-6.2-sol\",\"effort\":\"high\"}}}', "
                            "'2026-11-27 00:01:00', '2026-11-27 00:01:00')"
                        )
                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('msg_o1', 'run_o', 'term_wnew', 'term_coord', 'first msg', 'BODY', 'status', 'normal', '{}', '2026-11-27 00:01:05')"
                        )
                        conn.commit()

                        self.assertTrue(await self._wait_for(lambda: roster_write_failures[0] >= 1))
                        # While roster.json still lacks ctx_new, msg_o1 must NOT be in comms.ndjson!
                        if 'ctx_new' not in [a.get('dispatch_id') for a in (comms.read_roster(roster_path) or {}).get('agents', [])]:
                            self.assertFalse(any(e['id'] == 'msg_o1' for e in comms.read_events(comms_path, limit=20)),
                                             'message must not enter ring before new worker card persists in roster.json')

                        # Commit second message before/during recovery -> preserved in order, once only.
                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('msg_o2', 'run_o', 'term_wnew', 'term_coord', 'second msg', 'BODY', 'status', 'normal', '{}', '2026-11-27 00:01:06')"
                        )
                        conn.commit()

                        self.assertTrue(await self._wait_for(
                            lambda: all(mid in [e['id'] for e in comms.read_events(comms_path, limit=20)]
                                        for mid in ('msg_o1', 'msg_o2')),
                            timeout=3.0,
                        ))
                        await asyncio.sleep(0.08)
                        ev_ids = [e['id'] for e in comms.read_events(comms_path, limit=50)]
                        self.assertEqual(ev_ids.count('msg_o1'), 1)
                        self.assertEqual(ev_ids.count('msg_o2'), 1)
                        self.assertLess(ev_ids.index('msg_o1'), ev_ids.index('msg_o2'))
                        # Every ring append carrying msg_o1 or msg_o2 observed ctx_new ALREADY persisted in roster.json!
                        for dids, appended in roster_ids_at_append:
                            if 'msg_o1' in appended or 'msg_o2' in appended:
                                self.assertIn('ctx_new', dids,
                                              f'roster.json lacked ctx_new when appending {appended!r}: {dids!r}')
                    finally:
                        stop.set()
                        await task

            try:
                asyncio.run(exercise_ordering())
            finally:
                conn.close()

            # Unrelated unavailable roster (e.g. DB without dispatch tables) still delivers messages normally.
            msg_only_db = root / 'orca/messages_only.db'
            mconn = sqlite3.connect(msg_only_db)
            mconn.execute('PRAGMA journal_mode=WAL')
            mconn.executescript("""
                CREATE TABLE messages (id TEXT, run_id TEXT, from_handle TEXT, to_handle TEXT, subject TEXT,
                                       body TEXT, type TEXT, priority TEXT, payload TEXT,
                                       sequence INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT);
                CREATE TABLE message_dispatch_provenance (message_id TEXT PRIMARY KEY, dispatch_id TEXT, task_id TEXT);
                INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at)
                VALUES ('msg_unrel', 'run_u', 'term_a', 'term_b', 'hello', 'BODY', 'status', 'normal', '{}', '2026-11-27 00:02:00');
            """)
            mconn.commit()
            comms_u = root / 'om_unrel/comms.ndjson'
            roster_u = root / 'om_unrel/roster.json'
            wake_u = root / 'om_unrel/wake.pending'

            async def exercise_unrelated():
                stop = asyncio.Event()
                task = asyncio.create_task(comms.run_comms_daemon(
                    comms_path=comms_u, roster_path=roster_u, orca_db_path=msg_only_db,
                    admin_dir=store.root, wake_path=wake_u, debounce_s=0.02,
                    safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [],
                ))
                try:
                    self.assertTrue(await self._wait_for(
                        lambda: any(e['id'] == 'msg_unrel' for e in comms.read_events(comms_u, limit=10)),
                    ), 'messages must still deliver when no roster is available for unrelated reasons')
                finally:
                    stop.set()
                    await task

            try:
                asyncio.run(exercise_unrelated())
            finally:
                mconn.close()

    def test_roster_binds_connection_across_db_replace_and_rollback_around_connect(self):
        import os

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)

            def make_db(path: pathlib.Path, ctx_id: str, model_name: str):
                return support.open_om_wal_db(path, ctx_id, model_name)

            # Create two distinct real SQLite DBs; keep DB1 WAL writer open with a WAL-only row to prove WAL visibility.
            w1 = make_db(db_path, 'ctx_db1', 'gpt-6.1-terra')
            w1.execute("INSERT INTO tasks VALUES ('t_wal', 'run_1', NULL, NULL, 'build · wal', NULL, 'spec', 'dispatched')")
            w1.execute("INSERT INTO dispatch_contexts VALUES ('ctx_wal1', 'run_1', 't_wal', 'term_w2', 'term_coord', 'dispatched', '2026-11-27 00:02:00')")
            w1.execute(
                "INSERT INTO worker_dispatches VALUES ('ctx_wal1', 'ready', 'term_w2', ?, '2026-11-27 00:02:00', '2026-11-27 00:02:00')",
                (json.dumps({'launch': {'effective': {'agent': 'codex', 'model': 'gpt-6.1-terra', 'effort': 'med'}}}),),
            )
            w1.commit()
            st1 = db_path.stat()

            db2_path = root / 'orca/db2.sqlite'
            w2 = make_db(db2_path, 'ctx_db2', 'gpt-6.2-sol')
            w2.close()
            st2 = db2_path.stat()
            self.assertNotEqual((st1.st_dev, st1.st_ino), (st2.st_dev, st2.st_ino))

            db1_bak = root / 'orca/db1.hardlink'
            db2_bak = root / 'orca/db2.hardlink'
            os.link(db_path, db1_bak)
            os.link(db2_path, db2_bak)

            real_connect = sqlite3.connect
            tailer = comms.CommsTailer(db_path, resolver=comms.NodeResolver())

            try:
                # 1. Replace DB1->DB2 right before sqlite3.connect (so connect opens DB2!), then roll back
                #    pathname to DB1's exact original inode DURING/AFTER connect: a pre-open fd + pathname stats
                #    would be fooled and tag DB2's rows with DB1's inode; connection-bound verification MUST
                #    detect it, retry, and return DB1's rows (including WAL-only ctx_wal1) bound to DB1.
                swap_calls = [0]

                def replace_and_rollback_once(*args, **kwargs):
                    swap_calls[0] += 1
                    if swap_calls[0] == 1:
                        db2_tmp = root / 'orca/db2_swap_once.sqlite'
                        os.link(db2_bak, db2_tmp)
                        os.replace(db2_tmp, db_path)
                        cn = real_connect(*args, **kwargs)
                        db1_restore = root / 'orca/db1_restore_once.sqlite'
                        os.link(db1_bak, db1_restore)
                        os.replace(db1_restore, db_path)
                        return cn
                    return real_connect(*args, **kwargs)

                with patch.object(comms.sqlite3, 'connect', side_effect=replace_and_rollback_once):
                    agents = tailer.roster()

                self.assertEqual(swap_calls[0], 2, 'replace+rollback around connect must be caught and retried')
                self.assertIsNotNone(agents)
                by_did = {a['dispatch_id']: a for a in agents}
                self.assertIn('ctx_db1', by_did)
                self.assertIn('ctx_wal1', by_did, 'WAL-only row must stay visible through bound read-only VFS')
                self.assertNotIn('ctx_db2', by_did, 'must never attribute DB2 rows to rolled-back DB1 inode')
                self.assertEqual(by_did['ctx_db1']['model'], 'gpt-6.1-terra')
                self.assertEqual(tailer.last_roster_meta['db_identity'], [st1.st_dev, st1.st_ino])
                self.assertTrue(tailer.last_roster_meta['authoritative'])

                # 2. Persistent replace+rollback on every attempt -> returns None with db-replaced unavailable meta.
                persist_calls = [0]

                def replace_and_rollback_every(*args, **kwargs):
                    persist_calls[0] += 1
                    db2_tmp = root / f'orca/db2_swap_{persist_calls[0]}.sqlite'
                    os.link(db2_bak, db2_tmp)
                    os.replace(db2_tmp, db_path)
                    cn = real_connect(*args, **kwargs)
                    db1_restore = root / f'orca/db1_restore_{persist_calls[0]}.sqlite'
                    os.link(db1_bak, db1_restore)
                    os.replace(db1_restore, db_path)
                    return cn

                with patch.object(comms.sqlite3, 'connect', side_effect=replace_and_rollback_every):
                    raced_agents = tailer.roster()

                self.assertEqual(persist_calls[0], 3)
                self.assertIsNone(raced_agents)
                self.assertEqual(tailer.last_roster_meta['status'], 'unavailable')
                self.assertFalse(tailer.last_roster_meta['authoritative'])
                self.assertEqual(tailer.last_roster_meta['source'], 'db-replaced')
                self.assertIsNone(tailer.last_roster_meta['db_identity'])

                # 3. When connection-bound VFS authority cannot be shown, expose unavailable/unproven evidence.
                with patch.object(comms, '_ensure_bound_sqlite_vfs', return_value=None):
                    unproven_agents = tailer.roster()
                self.assertIsNone(unproven_agents)
                self.assertEqual(tailer.last_roster_meta['status'], 'unavailable')
                self.assertFalse(tailer.last_roster_meta['authoritative'])
                self.assertEqual(tailer.last_roster_meta['source'], 'unproven')
                self.assertIsNone(tailer.last_roster_meta['db_identity'])
            finally:
                w1.close()

    def test_pending_events_held_across_transient_roster_read_and_unavailable_companion_failures(self):
        import om_admin_store as st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.14'},
                                                  monitoring={'state': 'active'}))
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)
            comms_path = root / 'om/comms.ndjson'
            roster_path = root / 'om/roster.json'
            state_path = wake.roster_state_path(roster_path)
            wake_path = root / 'om/wake.pending'

            conn = sqlite3.connect(db_path)
            conn.execute('PRAGMA journal_mode=WAL')
            support.init_om_test_db(conn, dock_facts=False)
            conn.executescript("""
                INSERT INTO runs VALUES ('run_t', 'Transient', 'term_coord');
            """)
            conn.commit()

            real_live_roster = comms.live_roster
            real_write_state = wake.write_roster_state
            real_append_many = comms.CommsRingWriter.append_many

            fail_roster_reads = [0]
            roster_read_failures = [0]
            fail_unavail_state = [0]
            unavail_state_failures = [0]
            roster_ids_at_append: list[tuple[list[str], list[str]]] = []

            def guarded_live_roster(cn, resolver):
                if fail_roster_reads[0] > 0:
                    fail_roster_reads[0] -= 1
                    roster_read_failures[0] += 1
                    raise sqlite3.OperationalError('database is locked')
                return real_live_roster(cn, resolver)

            def guarded_write_state(rpath, **kwargs):
                if (pathlib.Path(rpath) == roster_path and kwargs.get('status') == 'unavailable'
                        and fail_unavail_state[0] > 0):
                    fail_unavail_state[0] -= 1
                    unavail_state_failures[0] += 1
                    return False
                return real_write_state(rpath, **kwargs)

            def observe_append(self_ring, events):
                cur_roster = comms.read_roster(roster_path) or {}
                dids = [a.get('dispatch_id', '') for a in cur_roster.get('agents') or ()]
                roster_ids_at_append.append((dids, [e['id'] for e in events]))
                return real_append_many(self_ring, events)

            async def exercise():
                stop = asyncio.Event()
                with (patch.object(comms, 'live_roster', side_effect=guarded_live_roster),
                      patch.object(wake, 'write_roster_state', side_effect=guarded_write_state),
                      patch.object(comms.CommsRingWriter, 'append_many', observe_append)):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                        admin_dir=store.root, wake_path=wake_path, debounce_s=0.02,
                        safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [],
                    ))
                    try:
                        self.assertTrue(await self._wait_for(
                            lambda: roster_path.exists() and state_path.exists()
                            and json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'ok',
                        ))

                        # Inject BOTH a transient recoverable roster read error (2 attempts) AND a failed
                        # unavailable-companion publish on the first failure, while committing a new worker
                        # dispatch and its first message to the real temp WAL DB.
                        fail_roster_reads[0] = 2
                        fail_unavail_state[0] = 1
                        conn.execute(
                            "INSERT INTO tasks VALUES ('t_rec', 'run_t', NULL, NULL, 'build · recover', NULL, 'spec', 'dispatched')"
                        )
                        conn.execute(
                            "INSERT INTO dispatch_contexts VALUES ('ctx_rec', 'run_t', 't_rec', 'term_wrec', 'term_coord', 'dispatched', '2026-11-27 00:01:00')"
                        )
                        conn.execute(
                            "INSERT INTO worker_dispatches VALUES ('ctx_rec', 'ready', 'term_wrec', "
                            "'{\"launch\":{\"effective\":{\"agent\":\"codex\",\"model\":\"gpt-6.2-sol\",\"effort\":\"high\"}}}', "
                            "'2026-11-27 00:01:00', '2026-11-27 00:01:00')"
                        )
                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('msg_rec1', 'run_t', 'term_wrec', 'term_coord', 'first rec', 'BODY', 'status', 'normal', '{}', '2026-11-27 00:01:05')"
                        )
                        conn.commit()

                        self.assertTrue(await self._wait_for(
                            lambda: roster_read_failures[0] >= 1 and unavail_state_failures[0] == 1,
                        ))
                        if 'ctx_rec' not in [a.get('dispatch_id') for a in (comms.read_roster(roster_path) or {}).get('agents', [])]:
                            ring_now = [e['id'] for e in comms.read_events(comms_path, limit=20)]
                            self.assertNotIn('dispatch:ctx_rec', ring_now)
                            self.assertNotIn('msg_rec1', ring_now)

                        # Wait for automatic recovery and publish of valid roster + once-only delivery.
                        self.assertTrue(await self._wait_for(
                            lambda: (
                                'ctx_rec' in [a.get('dispatch_id') for a in (comms.read_roster(roster_path) or {}).get('agents', [])]
                                and json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'ok'
                                and all(eid in [e['id'] for e in comms.read_events(comms_path, limit=20)]
                                        for eid in ('dispatch:ctx_rec', 'msg_rec1'))
                            ),
                            timeout=3.0,
                        ))
                        await asyncio.sleep(0.08)
                        ev_ids = [e['id'] for e in comms.read_events(comms_path, limit=50)]
                        self.assertEqual(ev_ids.count('dispatch:ctx_rec'), 1)
                        self.assertEqual(ev_ids.count('msg_rec1'), 1)
                        self.assertEqual(roster_read_failures[0], 2)
                        self.assertEqual(unavail_state_failures[0], 1)
                        for dids, appended in roster_ids_at_append:
                            if 'dispatch:ctx_rec' in appended or 'msg_rec1' in appended:
                                self.assertIn('ctx_rec', dids,
                                              f'pending event delivered before valid roster published: {appended!r}, {dids!r}')
                    finally:
                        stop.set()
                        await task

            try:
                asyncio.run(exercise())
            finally:
                conn.close()

    def test_pending_ring_retry_distinguishes_post_append_error_from_failed_append(self):
        import os
        import om_admin_store as st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            # 1. Direct CommsRingWriter contract: failed append rolls back & raises plain OSError;
            #    post-append chmod/trim failure raises CommsRingPostAppendError with events committed.
            unit_ring_path = root / 'unit/comms.ndjson'
            unit_ring = comms.CommsRingWriter(unit_ring_path, max_events=2, trim_at=2)
            real_chmod = os.chmod
            chmod_fail = [True]

            def fail_chmod_once(path, mode, *args, **kwargs):
                if pathlib.Path(path) == unit_ring_path and chmod_fail[0]:
                    chmod_fail[0] = False
                    raise OSError('EPERM chmod')
                return real_chmod(path, mode, *args, **kwargs)

            with (patch.object(comms.CommsRingWriter, '_owner_gid', return_value=os.getgid()),
                  patch.object(comms.os, 'chown'),
                  patch.object(comms.os, 'chmod', side_effect=fail_chmod_once)):
                with self.assertRaises(comms.CommsRingPostAppendError) as ctx:
                    unit_ring.append_many([
                        {'seq': 1, 'id': 'u1', 'ts': '2026-11-27T00:00:01Z', 'kind': 'status', 'summary': 'one'},
                        {'seq': 2, 'id': 'u2', 'ts': '2026-11-27T00:00:02Z', 'kind': 'status', 'summary': 'two'},
                    ])
                self.assertEqual(ctx.exception.appended, 2)
            self.assertEqual([e['id'] for e in comms.read_events(unit_ring_path, limit=10)], ['u1', 'u2'])

            # Post-append trim error also raises CommsRingPostAppendError and ensure_maintenance finishes trim cleanly.
            real_trim = comms.CommsRingWriter.trim
            trim_fail = [True]

            def fail_trim_once(self_r):
                if trim_fail[0]:
                    trim_fail[0] = False
                    raise OSError('ENOSPC trim')
                return real_trim(self_r)

            with patch.object(comms.CommsRingWriter, 'trim', fail_trim_once):
                with self.assertRaises(comms.CommsRingPostAppendError) as ctx_trim:
                    unit_ring.append_many([
                        {'seq': 3, 'id': 'u3', 'ts': '2026-11-27T00:00:03Z', 'kind': 'status', 'summary': 'three'},
                    ])
                self.assertEqual(ctx_trim.exception.appended, 1)
            self.assertEqual([e['id'] for e in comms.read_events(unit_ring_path, limit=10)], ['u1', 'u2', 'u3'])
            unit_ring.ensure_maintenance()
            self.assertEqual([e['id'] for e in comms.read_events(unit_ring_path, limit=10)], ['u2', 'u3'])

            # 2. Full daemon regression with real temp WAL DB + inotify:
            #    Inject post-append error (chmod failing once after first+second commit), then commit a new
            #    WAL event (next) -> first, second, next MUST appear exactly once each, in exact order!
            #    Also inject a pre-append open error for a later event -> retried and delivered once.
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.14'},
                                                  monitoring={'state': 'active'}))
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)
            comms_path = root / 'om/comms.ndjson'
            roster_path = root / 'om/roster.json'
            state_path = wake.roster_state_path(roster_path)
            wake_path = root / 'om/wake.pending'

            conn = sqlite3.connect(db_path)
            conn.execute('PRAGMA journal_mode=WAL')
            support.init_om_test_db(conn, dock_facts=False)
            conn.executescript("""
                INSERT INTO runs VALUES ('run_p', 'RingRetry', 'term_coord');
                INSERT INTO tasks VALUES ('t_p', 'run_p', NULL, NULL, 'build · ring', NULL, 'spec', 'dispatched');
                INSERT INTO dispatch_contexts VALUES ('ctx_p', 'run_p', 't_p', 'term_wp', 'term_coord', 'dispatched', '2026-11-27 00:01:00');
                INSERT INTO worker_dispatches VALUES ('ctx_p', 'ready', 'term_wp', '{"agent":"codex"}', '2026-11-27 00:01:00', '2026-11-27 00:01:00');
            """)
            conn.commit()

            real_open = os.open
            fail_post_chmod = [False]
            post_chmod_hits = [0]
            fail_pre_open = [False]
            pre_open_hits = [0]

            def guarded_chmod(path, mode, *args, **kwargs):
                if pathlib.Path(path) == comms_path and fail_post_chmod[0]:
                    fail_post_chmod[0] = False
                    post_chmod_hits[0] += 1
                    raise OSError('EPERM post-append chmod')
                return real_chmod(path, mode, *args, **kwargs)

            def guarded_open(path, flags, *args, **kwargs):
                if pathlib.Path(path) == comms_path and (flags & os.O_APPEND) and fail_pre_open[0]:
                    fail_pre_open[0] = False
                    pre_open_hits[0] += 1
                    raise OSError('ENOSPC pre-append open')
                return real_open(path, flags, *args, **kwargs)

            async def exercise():
                stop = asyncio.Event()
                with (patch.object(comms.CommsRingWriter, '_owner_gid', return_value=os.getgid()),
                      patch.object(comms.os, 'chown'),
                      patch.object(comms.os, 'chmod', side_effect=guarded_chmod),
                      patch.object(comms.os, 'open', side_effect=guarded_open)):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                        admin_dir=store.root, wake_path=wake_path, debounce_s=0.02,
                        safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [],
                    ))
                    try:
                        self.assertTrue(await self._wait_for(lambda: roster_path.exists() and state_path.exists()))

                        # Commit first + second together with a post-append chmod failure injected.
                        fail_post_chmod[0] = True
                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('msg_first', 'run_p', 'term_wp', 'term_coord', 'first', 'BODY', 'status', 'normal', '{}', '2026-11-27 00:01:01')"
                        )
                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('msg_second', 'run_p', 'term_wp', 'term_coord', 'second', 'BODY', 'status', 'normal', '{}', '2026-11-27 00:01:02')"
                        )
                        conn.commit()
                        self.assertTrue(await self._wait_for(lambda: post_chmod_hits[0] == 1))

                        # Commit a subsequent new WAL event right after the post-append failure.
                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('msg_next', 'run_p', 'term_wp', 'term_coord', 'next', 'BODY', 'status', 'normal', '{}', '2026-11-27 00:01:03')"
                        )
                        conn.commit()
                        self.assertTrue(await self._wait_for(
                            lambda: 'msg_next' in [e['id'] for e in comms.read_events(comms_path, limit=50)],
                            timeout=3.0,
                        ))
                        await asyncio.sleep(0.08)
                        ev_ids = [e['id'] for e in comms.read_events(comms_path, limit=50)]
                        self.assertEqual(ev_ids, ['msg_first', 'msg_second', 'msg_next'])

                        # Pre-append open failure retains the event and delivers it once on automatic retry.
                        fail_pre_open[0] = True
                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('msg_after_pre_fail', 'run_p', 'term_wp', 'term_coord', 'retry', 'BODY', 'status', 'normal', '{}', '2026-11-27 00:01:04')"
                        )
                        conn.commit()
                        self.assertTrue(await self._wait_for(
                            lambda: pre_open_hits[0] == 1
                            and 'msg_after_pre_fail' in [e['id'] for e in comms.read_events(comms_path, limit=50)],
                            timeout=3.0,
                        ))
                        await asyncio.sleep(0.08)
                        ev_ids_final = [e['id'] for e in comms.read_events(comms_path, limit=50)]
                        self.assertEqual(ev_ids_final, ['msg_first', 'msg_second', 'msg_next', 'msg_after_pre_fail'])
                    finally:
                        stop.set()
                        await task

            try:
                asyncio.run(exercise())
            finally:
                conn.close()

    def test_transient_roster_hold_expires_delivers_ordered_accounts_overflow_and_recovers_without_wake(self):
        import time
        import om_admin_store as st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.23'},
                                                  monitoring={'state': 'active'}))

            def make_wal_db(path: pathlib.Path) -> sqlite3.Connection:
                path.parent.mkdir(parents=True, exist_ok=True)
                cn = sqlite3.connect(path)
                cn.execute('PRAGMA journal_mode=WAL')
                support.init_om_test_db(cn, dock_facts=False)
                cn.executescript("""
                    INSERT INTO runs VALUES ('run_t', 'HoldExpiry', 'term_coord');
                """)
                cn.commit()
                return cn

            # 1. Durable R1 repro: after a verified roster, hold a persistent same-DB roster query error
            #    while 130 synthetic messages arrive on a temporary WAL DB. Prove monotonic hold expiry
            #    without another WAL event, roster-state unavailable, all 130 events delivered in exact
            #    original order (msg_0 first, msg_129 last; no silent deque(maxlen=100) drop), and
            #    automatic roster recovery when the fault clears with NO incidental WAL event.
            db1 = root / 'orca1/orchestration.db'
            comms1 = root / 'om1/comms.ndjson'
            roster1 = root / 'om1/roster.json'
            state1 = wake.roster_state_path(roster1)
            wake1 = root / 'om1/wake.pending'
            conn1 = make_wal_db(db1)
            real_live_roster = comms.live_roster
            broken1 = [False]
            logs1: list[str] = []

            def lr1(cn, r):
                if broken1[0]:
                    raise sqlite3.OperationalError('no such column: w.start_options')
                return real_live_roster(cn, r)

            async def exercise_repro():
                stop = asyncio.Event()
                with patch.object(comms, 'live_roster', side_effect=lr1):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms1, roster_path=roster1, orca_db_path=db1, admin_dir=store.root,
                        wake_path=wake1, debounce_s=0.015, safety_tick_s=30.0, roster_hold_s=0.4,
                        stop_event=stop, role_loader=lambda: [], log=logs1.append,
                    ))
                    try:
                        self.assertTrue(await self._wait_for(
                            lambda: roster1.exists() and state1.exists()
                            and json.loads(state1.read_text(encoding='utf-8')).get('status') == 'ok',
                        ))
                        broken1[0] = True
                        for i in range(130):
                            conn1.execute(
                                "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                                "VALUES (?, 'run_t', 'term_coord', 'term_x', ?, 'B', 'status', 'normal', '{}', '2026-11-27 00:01:05')",
                                (f'msg_{i}', f's{i}'),
                            )
                        conn1.commit()
                        # No further WAL event arrives: monotonic hold expiry must flush all 130 in order.
                        self.assertTrue(await self._wait_for(
                            lambda: len([e for e in comms.read_events(comms1, limit=-1) if e['id'].startswith('msg_')]) == 130,
                            timeout=4.0,
                        ), 'all 130 messages must flush on monotonic hold expiry without another WAL event')
                        delivered = [e['id'] for e in comms.read_events(comms1, limit=-1) if e['id'].startswith('msg_')]
                        self.assertEqual(delivered[0], 'msg_0')
                        self.assertEqual(delivered[-1], 'msg_129')
                        self.assertEqual(delivered, [f'msg_{i}' for i in range(130)])
                        self.assertEqual(json.loads(state1.read_text(encoding='utf-8')).get('status'), 'unavailable')
                        self.assertTrue(any('hold expired' in line for line in logs1), f'expected hold expiry log: {logs1!r}')

                        # Clear fault with NO new WAL event: retry path must recover roster-state to ok automatically.
                        broken1[0] = False
                        self.assertTrue(await self._wait_for(
                            lambda: json.loads(state1.read_text(encoding='utf-8')).get('status') == 'ok',
                            timeout=3.0,
                        ), 'roster must recover automatically without another incidental WAL event')
                        st_db1 = db1.stat()
                        self.assertEqual(
                            json.loads(state1.read_text(encoding='utf-8')).get('db_identity'),
                            [st_db1.st_dev, st_db1.st_ino],
                        )
                        conn1.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('msg_after_rec', 'run_t', 'term_coord', 'term_x', 'post', 'B', 'status', 'normal', '{}', '2026-11-27 00:02:00')"
                        )
                        conn1.commit()
                        self.assertTrue(await self._wait_for(
                            lambda: any(e['id'] == 'msg_after_rec' for e in comms.read_events(comms1, limit=-1)),
                            timeout=2.0,
                        ))
                    finally:
                        stop.set()
                        await task

            try:
                asyncio.run(exercise_repro())
            finally:
                conn1.close()

            # 2. Explicit bounded overflow accounting (never silent deque eviction) + ordered delivery on expiry.
            db2 = root / 'orca2/orchestration.db'
            comms2 = root / 'om2/comms.ndjson'
            roster2 = root / 'om2/roster.json'
            state2 = wake.roster_state_path(roster2)
            wake2 = root / 'om2/wake.pending'
            conn2 = make_wal_db(db2)
            broken2 = [False]
            logs2: list[str] = []

            def lr2(cn, r):
                if broken2[0]:
                    raise sqlite3.OperationalError('no such column: w.start_options')
                return real_live_roster(cn, r)

            async def exercise_overflow():
                stop = asyncio.Event()
                now = [100.0]
                with patch.object(comms, 'live_roster', side_effect=lr2):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms2, roster_path=roster2, orca_db_path=db2, admin_dir=store.root,
                        wake_path=wake2, debounce_s=0.015, safety_tick_s=30.0, roster_hold_s=0.45,
                        pending_event_cap=40, stop_event=stop, role_loader=lambda: [], log=logs2.append,
                        clock=lambda: now[0],
                    ))
                    try:
                        self.assertTrue(await self._wait_for(
                            lambda: roster2.exists() and state2.exists()
                            and json.loads(state2.read_text(encoding='utf-8')).get('status') == 'ok',
                        ))
                        broken2[0] = True
                        for i in range(130):
                            conn2.execute(
                                "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                                "VALUES (?, 'run_t', 'term_coord', 'term_x', ?, 'B', 'status', 'normal', '{}', '2026-11-27 00:01:05')",
                                (f'ov_{i}', f'o{i}'),
                            )
                        conn2.commit()
                        # Wait until all LIMIT-50 poll batches (130 rows) are buffered under the hold before expiring it.
                        self.assertTrue(await self._wait_for(
                            lambda: any('overflow' in line and 'total dropped=90' in line and 'cap=40' in line for line in logs2),
                            timeout=4.0,
                        ))
                        self.assertEqual(
                            [e['id'] for e in comms.read_events(comms2, limit=-1) if e['id'].startswith('ov_')],
                            [],
                        )
                        now[0] += 0.5
                        self.assertTrue(await self._wait_for(
                            lambda: any(e['id'] == 'ov_129' for e in comms.read_events(comms2, limit=-1)),
                            timeout=4.0,
                        ))
                        delivered = [e['id'] for e in comms.read_events(comms2, limit=-1) if e['id'].startswith('ov_')]
                        self.assertEqual(delivered, [f'ov_{i}' for i in range(90, 130)])
                        self.assertEqual(json.loads(state2.read_text(encoding='utf-8')).get('status'), 'unavailable')
                        self.assertTrue(
                            any('overflow' in line and 'total dropped=90' in line and 'cap=40' in line for line in logs2),
                            f'expected explicit overflow accounting log for 90 dropped events: {logs2!r}',
                        )
                    finally:
                        stop.set()
                        await task

            try:
                asyncio.run(exercise_overflow())
            finally:
                conn2.close()

            # 3. Stop-before-expiry cancels hold timer cleanly and never flushes held events after stop.
            db3 = root / 'orca3/orchestration.db'
            comms3 = root / 'om3/comms.ndjson'
            roster3 = root / 'om3/roster.json'
            state3 = wake.roster_state_path(roster3)
            wake3 = root / 'om3/wake.pending'
            conn3 = make_wal_db(db3)
            broken3 = [False]
            saw_fail3 = [0]

            def lr3(cn, r):
                if broken3[0]:
                    saw_fail3[0] += 1
                    raise sqlite3.OperationalError('database is locked')
                return real_live_roster(cn, r)

            async def exercise_stop():
                stop = asyncio.Event()
                with patch.object(comms, 'live_roster', side_effect=lr3):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms3, roster_path=roster3, orca_db_path=db3, admin_dir=store.root,
                        wake_path=wake3, debounce_s=0.015, safety_tick_s=30.0, roster_hold_s=5.0,
                        stop_event=stop, role_loader=lambda: [],
                    ))
                    try:
                        self.assertTrue(await self._wait_for(
                            lambda: roster3.exists() and state3.exists()
                            and json.loads(state3.read_text(encoding='utf-8')).get('status') == 'ok',
                        ))
                        broken3[0] = True
                        conn3.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('msg_held_stop', 'run_t', 'term_coord', 'term_x', 'held', 'B', 'status', 'normal', '{}', '2026-11-27 00:01:05')"
                        )
                        conn3.commit()
                        self.assertTrue(await self._wait_for(lambda: saw_fail3[0] >= 1))
                        self.assertEqual(comms.read_events(comms3, limit=-1), [])
                    finally:
                        t0 = time.monotonic()
                        stop.set()
                        await task
                        self.assertLess(time.monotonic() - t0, 1.0, 'stop before hold expiry must exit promptly')
                self.assertEqual(comms.read_events(comms3, limit=-1), [])

            try:
                asyncio.run(exercise_stop())
            finally:
                conn3.close()

    def test_post_append_trim_unicode_decode_error_acknowledges_once_without_duplicates(self):
        import om_admin_store as st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)

            # 1. Unit contract: UnicodeDecodeError from trim() after append MUST surface as CommsRingPostAppendError.
            ring_path = root / 'unit/comms.ndjson'
            ring = comms.CommsRingWriter(ring_path, max_events=2, trim_at=2)
            ring.append_many([
                {'seq': 1, 'id': 'a1', 'ts': '2026-11-27T00:00:01Z', 'kind': 'status', 'summary': '1'},
                {'seq': 2, 'id': 'a2', 'ts': '2026-11-27T00:00:02Z', 'kind': 'status', 'summary': '2'},
            ])
            with patch.object(
                comms.CommsRingWriter, 'trim',
                side_effect=UnicodeDecodeError('utf-8', b'\xff\xfe', 0, 1, 'invalid start byte'),
            ):
                with self.assertRaises(comms.CommsRingPostAppendError) as ctx:
                    ring.append_many([
                        {'seq': 3, 'id': 'a3', 'ts': '2026-11-27T00:00:03Z', 'kind': 'status', 'summary': '3'},
                    ])
            self.assertIsInstance(ctx.exception.cause, UnicodeDecodeError)
            self.assertEqual(ctx.exception.appended, 1)
            self.assertEqual([e['id'] for e in comms.read_events(ring_path, limit=10)], ['a1', 'a2', 'a3'])

            # 2. Real malformed/undecodable bytes already in comms.ndjson: trim and read_events heal cleanly without duplicates.
            bad_path = root / 'bad/comms.ndjson'
            bad_path.parent.mkdir(parents=True)
            bad_path.write_bytes(
                b'\xff\xfe\x80 corrupt prefix line\n'
                + (json.dumps({'seq': 1, 'id': 'ok1', 'ts': '2026-11-27T00:00:01Z', 'kind': 'status', 'summary': '1'}) + '\n').encode('utf-8')
                + (json.dumps({'seq': 2, 'id': 'ok2', 'ts': '2026-11-27T00:00:02Z', 'kind': 'status', 'summary': '2'}) + '\n').encode('utf-8')
            )
            bad_ring = comms.CommsRingWriter(bad_path, max_events=2, trim_at=2)
            bad_ring.append_many([
                {'seq': 3, 'id': 'ok3', 'ts': '2026-11-27T00:00:03Z', 'kind': 'status', 'summary': '3'},
            ])
            self.assertEqual([e['id'] for e in comms.read_events(bad_path, limit=10)], ['ok2', 'ok3'])
            # File is now valid UTF-8 after trim.
            bad_path.read_text(encoding='utf-8')

            # 3. Full daemon regression: trim raises UnicodeDecodeError after a real WAL append; committed events
            #    are acknowledged exactly once and subsequent delivery has zero duplicates.
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.23'},
                                                  monitoring={'state': 'active'}))
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)
            comms_path = root / 'om/comms.ndjson'
            roster_path = root / 'om/roster.json'
            state_path = wake.roster_state_path(roster_path)
            wake_path = root / 'om/wake.pending'
            conn = sqlite3.connect(db_path)
            conn.execute('PRAGMA journal_mode=WAL')
            support.init_om_test_db(conn, dock_facts=False)
            conn.executescript("""
                INSERT INTO runs VALUES ('run_a1', 'TrimErr', 'term_coord');
            """)
            conn.commit()

            real_trim = comms.CommsRingWriter.trim
            trim_err_remaining = [2]
            trim_err_hits = [0]
            logs: list[str] = []

            def fail_trim_unicode(self_r):
                if trim_err_remaining[0] > 0:
                    trim_err_remaining[0] -= 1
                    trim_err_hits[0] += 1
                    raise UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid start byte')
                return real_trim(self_r)

            real_init = comms.CommsRingWriter.__init__

            def small_ring_init(self_r, path=comms.COMMS_PATH, *, max_events=10, trim_at=1):
                return real_init(self_r, path, max_events=10, trim_at=1)

            async def exercise():
                stop = asyncio.Event()
                with (patch.object(comms.CommsRingWriter, '__init__', small_ring_init),
                      patch.object(comms.CommsRingWriter, 'trim', fail_trim_unicode)):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                        admin_dir=store.root, wake_path=wake_path, debounce_s=0.015,
                        safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [], log=logs.append,
                    ))
                    try:
                        self.assertTrue(await self._wait_for(lambda: roster_path.exists() and state_path.exists()))
                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('u_msg1', 'run_a1', 'term_coord', 'term_x', 'one', 'B', 'status', 'normal', '{}', '2026-11-27 00:01:01')"
                        )
                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('u_msg2', 'run_a1', 'term_coord', 'term_x', 'two', 'B', 'status', 'normal', '{}', '2026-11-27 00:01:02')"
                        )
                        conn.commit()
                        self.assertTrue(await self._wait_for(lambda: trim_err_hits[0] >= 2, timeout=3.0))
                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('u_msg3', 'run_a1', 'term_coord', 'term_x', 'three', 'B', 'status', 'normal', '{}', '2026-11-27 00:01:03')"
                        )
                        conn.commit()
                        self.assertTrue(await self._wait_for(
                            lambda: 'u_msg3' in [e['id'] for e in comms.read_events(comms_path, limit=50)],
                            timeout=3.0,
                        ))
                        await asyncio.sleep(0.08)
                        ev_ids = [e['id'] for e in comms.read_events(comms_path, limit=50)]
                        self.assertEqual(ev_ids, ['u_msg1', 'u_msg2', 'u_msg3'])
                        self.assertTrue(any('UnicodeDecodeError' in ln for ln in logs), f'expected UnicodeDecodeError log: {logs!r}')
                    finally:
                        stop.set()
                        await task

            try:
                asyncio.run(exercise())
            finally:
                conn.close()

    def test_partial_write_with_failed_rollback_restores_boundary_and_delivers_parseable_events(self):
        import os
        import om_admin_store as st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)

            # 1. Direct CommsRingWriter regression: write 1 complete event + half of a 2nd event then fail,
            #    AND fail rollback ftruncate twice; prove no corruption on next append and exact ordered delivery.
            unit_path = root / 'unit/comms.ndjson'
            ring = comms.CommsRingWriter(unit_path, max_events=20, trim_at=50)
            ev0 = {'seq': 1, 'id': 'e0', 'ts': '2026-11-27T00:00:01Z', 'kind': 'status', 'summary': 'zero'}
            ev1 = {'seq': 2, 'id': 'e1', 'ts': '2026-11-27T00:00:02Z', 'kind': 'status', 'summary': 'one'}
            ev2 = {'seq': 3, 'id': 'e2', 'ts': '2026-11-27T00:00:03Z', 'kind': 'status', 'summary': 'two'}
            ring.append_many([ev0])
            good_size = unit_path.stat().st_size

            real_write = os.write
            real_ftruncate = os.ftruncate
            inject_partial = [True]
            fail_trunc = [2]  # fails once during rollback AND once during first retry boundary restore

            def partial_write(fd, data):
                if inject_partial[0]:
                    inject_partial[0] = False
                    raw = bytes(data)
                    first_nl = raw.index(b'\n')
                    # Write all of ev1 plus an incomplete prefix of ev2 (no trailing newline), then fail ENOSPC.
                    real_write(fd, raw[:first_nl + 12])
                    raise OSError('ENOSPC partial write')
                return real_write(fd, data)

            def flaky_ftruncate(fd, length):
                if fail_trunc[0] > 0:
                    fail_trunc[0] -= 1
                    raise OSError('EIO rollback failed')
                return real_ftruncate(fd, length)

            with (patch.object(comms.os, 'write', side_effect=partial_write),
                  patch.object(comms.os, 'ftruncate', side_effect=flaky_ftruncate)):
                with self.assertRaises(OSError):
                    ring.append_many([ev1, ev2])
                # Partial prefix is on disk, rollback boundary is durably recorded, and last_committed_seq ignores past boundary.
                self.assertGreater(unit_path.stat().st_size, good_size)
                self.assertEqual(ring._pending_rollback_size, good_size)
                self.assertEqual(ring.last_committed_seq(), 1)

                # First retry hits second ftruncate failure -> refuses to append onto corrupt prefix!
                size_before_failed_retry = unit_path.stat().st_size
                with self.assertRaises(OSError):
                    ring.append_many([ev1, ev2])
                self.assertEqual(unit_path.stat().st_size, size_before_failed_retry)
                self.assertEqual(ring._pending_rollback_size, good_size)

                # Second retry succeeds: restores good_size first, then writes ev1 and ev2 cleanly!
                self.assertEqual(ring.append_many([ev1, ev2]), 2)

            self.assertIsNone(ring._pending_rollback_size)
            raw_lines = unit_path.read_text(encoding='utf-8').splitlines()
            parsed = [json.loads(ln) for ln in raw_lines]
            self.assertEqual([e['id'] for e in parsed], ['e0', 'e1', 'e2'])

            # 2. Full daemon regression with real temporary WAL DB + inotify: partial write + failed ftruncate
            #    leaves partial bytes on disk, automatic retry restores boundary, and subsequent delivery is
            #    ordered, once-only, and 100% parseable JSON lines.
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.23'},
                                                  monitoring={'state': 'active'}))
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)
            comms_path = root / 'om/comms.ndjson'
            roster_path = root / 'om/roster.json'
            state_path = wake.roster_state_path(roster_path)
            wake_path = root / 'om/wake.pending'
            conn = sqlite3.connect(db_path)
            conn.execute('PRAGMA journal_mode=WAL')
            support.init_om_test_db(conn, dock_facts=False)
            conn.executescript("""
                INSERT INTO runs VALUES ('run_a2', 'PartialWrite', 'term_coord');
            """)
            conn.commit()

            daemon_partial = [False]
            daemon_fail_trunc = [0]
            partial_hits = [0]

            def daemon_write(fd, data):
                raw = bytes(data)
                if daemon_partial[0] and b'"m_p1"' in raw:
                    daemon_partial[0] = False
                    partial_hits[0] += 1
                    real_write(fd, raw[:18])  # truncated JSON prefix without newline
                    raise OSError('ENOSPC partial')
                return real_write(fd, data)

            def daemon_ftruncate(fd, length):
                if daemon_fail_trunc[0] > 0:
                    daemon_fail_trunc[0] -= 1
                    raise OSError('EIO ftruncate')
                return real_ftruncate(fd, length)

            async def exercise():
                stop = asyncio.Event()
                with (patch.object(comms.os, 'write', side_effect=daemon_write),
                      patch.object(comms.os, 'ftruncate', side_effect=daemon_ftruncate)):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                        admin_dir=store.root, wake_path=wake_path, debounce_s=0.015,
                        safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [],
                    ))
                    try:
                        self.assertTrue(await self._wait_for(lambda: roster_path.exists() and state_path.exists()))
                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('m_p0', 'run_a2', 'term_coord', 'term_x', 'zero', 'B', 'status', 'normal', '{}', '2026-11-27 00:01:00')"
                        )
                        conn.commit()
                        self.assertTrue(await self._wait_for(
                            lambda: [e['id'] for e in comms.read_events(comms_path, limit=20)] == ['m_p0'],
                        ))

                        daemon_partial[0] = True
                        daemon_fail_trunc[0] = 1
                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('m_p1', 'run_a2', 'term_coord', 'term_x', 'one', 'B', 'status', 'normal', '{}', '2026-11-27 00:01:01')"
                        )
                        conn.commit()
                        self.assertTrue(await self._wait_for(lambda: partial_hits[0] == 1))

                        conn.execute(
                            "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                            "VALUES ('m_p2', 'run_a2', 'term_coord', 'term_x', 'two', 'B', 'status', 'normal', '{}', '2026-11-27 00:01:02')"
                        )
                        conn.commit()
                        self.assertTrue(await self._wait_for(
                            lambda: 'm_p2' in [e['id'] for e in comms.read_events(comms_path, limit=20)],
                            timeout=3.0,
                        ))
                        await asyncio.sleep(0.08)
                        raw_lines = comms_path.read_text(encoding='utf-8').splitlines()
                        parsed_daemon = [json.loads(ln) for ln in raw_lines]
                        self.assertEqual([e['id'] for e in parsed_daemon], ['m_p0', 'm_p1', 'm_p2'])
                    finally:
                        stop.set()
                        await task

            try:
                asyncio.run(exercise())
            finally:
                conn.close()

    def test_daemon_holds_single_db_pin_preventing_ext4_inode_reuse_and_closes_cleanly(self):
        import os
        from om_work import projection as proj
        from om_work import wake

        with support.real_fs_tempdir() as root:
            ws = support.init_om_workspace(root, release='5.0.27')
            store, mon_dir, pod_dir, pod_cfg = ws.store, ws.mon_dir, ws.pod_dir, ws.pod_cfg
            pub_path, comms_path, roster_path = ws.pub_path, ws.comms_path, ws.roster_path
            state_path, wake_path, db_path, admin = ws.state_path, ws.wake_path, ws.db_path, ws.admin
            now = 1_790_000_000.0

            support.make_om_wal_db(db_path, 'ctx_old', 'gpt-6.1-terra')
            st_a = db_path.stat()

            real_open_reg = comms._open_reg_identity
            real_os_close = os.close
            active_pin_fds: set[int] = set()
            pin_opened = [0]
            pin_closed = [0]
            max_held = [0]

            def spy_open_reg(path):
                fd, ident = real_open_reg(path)
                if fd is not None:
                    active_pin_fds.add(fd)
                    pin_opened[0] += 1
                    max_held[0] = max(max_held[0], len(active_pin_fds))
                return fd, ident

            def spy_os_close(fd):
                if fd in active_pin_fds:
                    active_pin_fds.discard(fd)
                    pin_closed[0] += 1
                return real_os_close(fd)

            real_publish = comms.RosterWriter.publish
            real_write_state = wake.write_roster_state
            swapped_in_publish = [False]
            id_b_holder: list[tuple[int, int] | None] = [None]
            fds_during_publish: list[list[int]] = []
            immediate_consumer: list[tuple] = []

            def publish_with_a3_swap(writer_self, agents, **kwargs):
                if not swapped_in_publish[0]:
                    fds_during_publish.append(support.open_fds_for_inode(st_a.st_dev, st_a.st_ino))
                res = real_publish(writer_self, agents, **kwargs)
                if not swapped_in_publish[0]:
                    swapped_in_publish[0] = True
                    # Exact a3.1 reproduction: unlink DB A, create staged DB B, rename into place during publish.
                    id_b_holder[0] = support.replace_om_db(
                        db_path, 'ctx_new', 'gpt-6.2-sol', staged_name='staged_b.db', wal=True,
                    )
                return res

            def write_state_and_check_consumer(rpath, **kwargs):
                ok = real_write_state(rpath, **kwargs)
                if ok and swapped_in_publish[0] and not immediate_consumer and kwargs.get('db_identity') == [st_a.st_dev, st_a.st_ino]:
                    tok_imm, inc_imm = wake.roster_metadata_token(roster_path, orca_db=db_path)
                    unch_imm, parts_imm = proj.fingerprint_check(
                        admin, publish_path=pub_path, state_dir=mon_dir, now=now,
                        pod_dir=pod_dir, pod_config=pod_cfg, orca_db=db_path, roster_path=roster_path,
                    )
                    immediate_consumer.append((tok_imm, inc_imm, unch_imm, parts_imm))
                return ok

            all_inodes = [(st_a.st_dev, st_a.st_ino)]

            async def exercise():
                stop = asyncio.Event()
                with (patch.object(comms, '_open_reg_identity', side_effect=spy_open_reg),
                      patch.object(comms.os, 'close', side_effect=spy_os_close),
                      patch.object(comms.RosterWriter, 'publish', autospec=True, side_effect=publish_with_a3_swap),
                      patch.object(wake, 'write_roster_state', side_effect=write_state_and_check_consumer)):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                        admin_dir=store.root, wake_path=wake_path, debounce_s=0.02,
                        safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [],
                    ))
                    try:
                        # 1. Swap inside publish: daemon held DB A, so DB B got a new inode, immediate consumer
                        #    rejected the old roster as db-replaced, and post-check retry converged to DB B.
                        self.assertTrue(await self._wait_for(
                            lambda: roster_path.exists() and state_path.exists()
                            and (comms.read_roster(roster_path) or {}).get('agents', [{}])[0].get('dispatch_id') == 'ctx_new'
                            and json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'ok',
                        ))
                        self.assertEqual(len(fds_during_publish), 1)
                        self.assertEqual(len(fds_during_publish[0]), 1,
                                         'daemon must hold exactly one descriptor on DB A during roster publication')
                        id_b = id_b_holder[0]
                        self.assertIsNotNone(id_b)
                        assert id_b is not None
                        all_inodes.append(id_b)
                        self.assertNotEqual(id_b, (st_a.st_dev, st_a.st_ino),
                                            'held descriptor must prevent ext4 inode reuse on unlink+create+rename')
                        self.assertEqual(len(immediate_consumer), 1)
                        tok_imm, inc_imm, unch_imm, parts_imm = immediate_consumer[0]
                        self.assertEqual(tok_imm, 'orca-roster:db-replaced')
                        self.assertEqual(inc_imm, 'orca-roster:db-replaced')
                        self.assertIsNone(unch_imm)
                        self.assertIn('orca-roster:db-replaced', parts_imm[2])

                        # After retry recovers DB B: DB A fd is closed, exactly one fd is held on DB B.
                        self.assertEqual(support.open_fds_for_inode(st_a.st_dev, st_a.st_ino), [])
                        fds_b_before = support.open_fds_for_inode(id_b[0], id_b[1])
                        self.assertEqual(len(fds_b_before), 1)
                        self.assertEqual(len(active_pin_fds), 1)
                        state_b = json.loads(state_path.read_text(encoding='utf-8'))
                        self.assertEqual(state_b['db_identity'], list(id_b))
                        tok_b, inc_b = wake.roster_metadata_token(roster_path, orca_db=db_path)
                        self.assertTrue(tok_b.startswith('orca-roster:v1:'))
                        self.assertIsNone(inc_b)

                        # Same-DB WAL write + checkpoint reuses the exact same pin fd (no churn).
                        opens_before_ckpt = pin_opened[0]
                        w_b = sqlite3.connect(db_path)
                        try:
                            w_b.execute(
                                "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                                "VALUES ('m_ckpt', 'run_1', 'term_coord', 'term_w1', 's', 'b', 'status', 'normal', '{}', '2026-11-27 00:02:00')"
                            )
                            w_b.commit()
                            w_b.execute('PRAGMA wal_checkpoint(PASSIVE)')
                        finally:
                            w_b.close()
                        self.assertTrue(await self._wait_for(
                            lambda: any(e.get('id') == 'm_ckpt' for e in comms.read_events(comms_path, limit=20))
                        ))
                        self.assertEqual(pin_opened[0], opens_before_ckpt, 'same-DB reads must reuse the held descriptor')
                        self.assertEqual(support.open_fds_for_inode(id_b[0], id_b[1]), fds_b_before)

                        # 2. Between-reads swap while daemon is idle with inotify active (same event loop ensures
                        #    consumer check runs BEFORE daemon reacts to inotify).
                        proj.publish(
                            admin, publish_path=pub_path, state_dir=mon_dir, now=now + 1.0,
                            builder=lambda _a, _c, _t: {'text': 'b', 'board': {'build': [{}]}, 'now': {'build': [{}]}, 'tabs': {}},
                            pod_dir=pod_dir, pod_config=pod_cfg, orca_db=db_path, roster_path=roster_path,
                        )
                        id_c = support.replace_om_db(
                            db_path, 'ctx_third', 'gpt-6.3-nova', staged_name='staged_c.db', wal=True,
                        )
                        all_inodes.append(id_c)
                        self.assertNotEqual(id_c, id_b)
                        tok_c_race, inc_c_race = wake.roster_metadata_token(roster_path, orca_db=db_path)
                        self.assertEqual(tok_c_race, 'orca-roster:db-replaced')
                        self.assertEqual(inc_c_race, 'orca-roster:db-replaced')
                        unch_c, parts_c = proj.fingerprint_check(
                            admin, publish_path=pub_path, state_dir=mon_dir, now=now + 2.0,
                            pod_dir=pod_dir, pod_config=pod_cfg, orca_db=db_path, roster_path=roster_path,
                        )
                        self.assertIsNone(unch_c)
                        self.assertIn('orca-roster:db-replaced', parts_c[2])

                        # Daemon detects DB C, opens DB C fd, writes companion ok/C, then closes DB B fd.
                        self.assertTrue(await self._wait_for(
                            lambda: (comms.read_roster(roster_path) or {}).get('agents', [{}])[0].get('dispatch_id') == 'ctx_third'
                            and json.loads(state_path.read_text(encoding='utf-8')).get('db_identity') == list(id_c),
                        ))
                        self.assertEqual(support.open_fds_for_inode(id_b[0], id_b[1]), [])
                        self.assertEqual(len(support.open_fds_for_inode(id_c[0], id_c[1])), 1)
                        self.assertEqual(len(active_pin_fds), 1)

                        # 3. DB-missing closes the held descriptor after marking companion unavailable.
                        for suffix in ('', '-wal', '-shm'):
                            pathlib.Path(str(db_path) + suffix).unlink(missing_ok=True)
                        self.assertTrue(await self._wait_for(
                            lambda: json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'unavailable',
                        ))
                        self.assertEqual(support.open_fds_for_inode(id_c[0], id_c[1]), [])
                        self.assertEqual(len(active_pin_fds), 0)

                        # 4. Recreate DB D, confirm daemon holds 1 fd, then shutdown marks unavailable and closes it cleanly.
                        support.make_om_wal_db(db_path, 'ctx_fourth', 'gpt-6.4-final')
                        st_d = db_path.stat()
                        all_inodes.append((st_d.st_dev, st_d.st_ino))
                        self.assertTrue(await self._wait_for(
                            lambda: (comms.read_roster(roster_path) or {}).get('agents', [{}])[0].get('dispatch_id') == 'ctx_fourth'
                            and json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'ok',
                        ))
                        self.assertEqual(len(support.open_fds_for_inode(st_d.st_dev, st_d.st_ino)), 1)
                    finally:
                        stop.set()
                        await task

                    # Shutdown closed every held DB descriptor; at most two briefly during swaps, back to zero on exit.
                    self.assertLessEqual(max_held[0], 2, f'daemon must never hold >2 DB pin fds, saw max={max_held[0]}')
                    self.assertEqual(len(active_pin_fds), 0)
                    self.assertEqual(pin_opened[0], pin_closed[0])
                    self.assertEqual(json.loads(state_path.read_text(encoding='utf-8')).get('status'), 'unavailable')
                    for dev, ino in all_inodes:
                        self.assertEqual(support.open_fds_for_inode(dev, ino), [])

                    # 5. Error path during daemon startup (after initial roster read acquired pin) closes fd cleanly.
                    max_held[0] = 0
                    with patch.object(comms, 'InotifyWatcher', side_effect=RuntimeError('inotify init failed')):
                        with self.assertRaises(RuntimeError):
                            await comms.run_comms_daemon(
                                comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                                admin_dir=store.root, wake_path=wake_path, debounce_s=0.02,
                                safety_tick_s=30.0, stop_event=asyncio.Event(), role_loader=lambda: [],
                            )
                    self.assertEqual(max_held[0], 1)
                    self.assertEqual(len(active_pin_fds), 0)
                    self.assertEqual(pin_opened[0], pin_closed[0])
                    self.assertEqual(support.open_fds_for_inode(st_d.st_dev, st_d.st_ino), [])

            asyncio.run(exercise())

    def test_daemon_db_pin_second_replacement_during_swap_window_prevents_inode_reuse(self):
        """Regression (#590 item 33d a3.1 / R1): companion ok/A, A->B, acquire opens B while keeping A pinned,
        then B->C where ext4 would otherwise reuse A's freed inode. C must get a distinct inode and consumer
        must reject the stale A roster as `orca-roster:db-replaced` (never authoritative)."""
        import os
        from om_work import projection as proj
        from om_work import wake

        with support.real_fs_tempdir() as root:
            ws = support.init_om_workspace(root, release='5.0.28')
            store, mon_dir, pod_dir, pod_cfg = ws.store, ws.mon_dir, ws.pod_dir, ws.pod_cfg
            pub_path, comms_path, roster_path = ws.pub_path, ws.comms_path, ws.roster_path
            state_path, wake_path, db_path, admin = ws.state_path, ws.wake_path, ws.db_path, ws.admin
            now = 1_790_000_000.0

            id_a = support.replace_om_db(db_path, 'ctx_A', 'model-A')
            real_open_reg = comms._open_reg_identity
            real_os_close = os.close
            active_pin_fds: set[int] = set()
            max_held = [0]
            armed = [False]
            observed: dict = {}

            def hook_open_reg(path):
                fd, fid = real_open_reg(path)
                if fd is not None:
                    active_pin_fds.add(fd)
                    max_held[0] = max(max_held[0], len(active_pin_fds))
                if armed[0] and fid is not None and fid != id_a:
                    armed[0] = False
                    # Companion on disk still claims ok/A; A MUST still be pinned while B is newly opened.
                    observed['comp_during_window'] = json.loads(state_path.read_text(encoding='utf-8'))
                    observed['fds_a_during_window'] = support.open_fds_for_inode(id_a[0], id_a[1])
                    observed['fds_b_during_window'] = support.open_fds_for_inode(fid[0], fid[1])
                    observed['active_count_during_window'] = len(active_pin_fds)
                    id_c = support.replace_om_db(db_path, 'ctx_C', 'model-C', staged_name='staged_c.db')
                    observed['id_c'] = id_c
                    observed['consumer'] = wake.roster_metadata_token(roster_path, orca_db=db_path)
                    observed['fp_check'] = proj.fingerprint_check(
                        admin, publish_path=pub_path, state_dir=mon_dir, now=now,
                        pod_dir=pod_dir, pod_config=pod_cfg, orca_db=db_path, roster_path=roster_path,
                    )
                    observed['roster_rows'] = (comms.read_roster(roster_path) or {}).get('agents', [{}])[0].get('dispatch_id')
                return fd, fid

            def spy_close(fd):
                active_pin_fds.discard(fd)
                return real_os_close(fd)

            async def exercise():
                stop = asyncio.Event()
                with (patch.object(comms, '_open_reg_identity', side_effect=hook_open_reg),
                      patch.object(comms.os, 'close', side_effect=spy_close)):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                        admin_dir=store.root, wake_path=wake_path, debounce_s=0.015,
                        safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [],
                    ))
                    try:
                        self.assertTrue(await self._wait_for(
                            lambda: (comms.read_roster(roster_path) or {}).get('agents', [{}])[0].get('dispatch_id') == 'ctx_A'
                            and state_path.exists()
                            and json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'ok',
                        ))
                        self.assertEqual(json.loads(state_path.read_text(encoding='utf-8'))['db_identity'], list(id_a))
                        self.assertEqual(len(active_pin_fds), 1)

                        armed[0] = True
                        id_b = support.replace_om_db(db_path, 'ctx_B', 'model-B', staged_name='staged_b.db')
                        self.assertNotEqual(id_b, id_a)
                        self.assertTrue(await self._wait_for(lambda: 'consumer' in observed))
                        self.assertTrue(await self._wait_for(
                            lambda: (comms.read_roster(roster_path) or {}).get('agents', [{}])[0].get('dispatch_id') == 'ctx_C'
                            and json.loads(state_path.read_text(encoding='utf-8')).get('db_identity') == list(observed['id_c']),
                        ))

                        # During the swap window: companion still named A, both A and B were open, C got a fresh inode,
                        # and consumer refused to trust the stale A roster as authoritative.
                        self.assertEqual(observed['comp_during_window']['status'], 'ok')
                        self.assertEqual(observed['comp_during_window']['db_identity'], list(id_a))
                        self.assertEqual(len(observed['fds_a_during_window']), 1)
                        self.assertEqual(len(observed['fds_b_during_window']), 1)
                        self.assertEqual(observed['active_count_during_window'], 2)
                        self.assertNotEqual(observed['id_c'], id_a, 'pinned A must prevent C from reusing A inode')
                        self.assertNotEqual(observed['id_c'], id_b, 'opened B must prevent C from reusing B inode')
                        self.assertEqual(observed['roster_rows'], 'ctx_A')
                        self.assertEqual(observed['consumer'], ('orca-roster:db-replaced', 'orca-roster:db-replaced'))
                        self.assertIsNone(observed['fp_check'][0])
                        self.assertIn('orca-roster:db-replaced', observed['fp_check'][1][2])

                        # Once ok/C companion write succeeded, A and B are released and only C stays pinned (1 fd).
                        self.assertEqual(support.open_fds_for_inode(id_a[0], id_a[1]), [])
                        self.assertEqual(support.open_fds_for_inode(id_b[0], id_b[1]), [])
                        self.assertEqual(len(support.open_fds_for_inode(observed['id_c'][0], observed['id_c'][1])), 1)
                        self.assertEqual(len(active_pin_fds), 1)
                        self.assertLessEqual(max_held[0], 2)
                    finally:
                        stop.set()
                        await task

                self.assertEqual(len(active_pin_fds), 0)
                self.assertEqual(support.open_fds_for_inode(observed['id_c'][0], observed['id_c'][1]), [])

            asyncio.run(exercise())

    def test_daemon_db_pin_releases_old_claim_after_retirement_and_recovers_on_retry(self):
        """Keep the old inode pinned through companion retirement and reject the roster until a write succeeds."""
        import os
        import om_admin_store as st
        from om_work import wake

        with support.real_fs_tempdir() as root:
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.28'},
                                                  monitoring={'state': 'active'}))
            comms_path = root / 'om/comms.ndjson'
            roster_path = root / 'om/roster.json'
            state_path = wake.roster_state_path(roster_path)
            wake_path = root / 'om/wake.pending'
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)

            id_a = support.replace_om_db(db_path, 'ctx_A', 'model-A')
            real_open_reg = comms._open_reg_identity
            real_os_close = os.close
            real_write_state = wake.write_roster_state
            active_pin_fds: set[int] = set()
            pin_opened = [0]
            pin_closed = [0]
            max_held = [0]
            fail_ok_remaining = [0]
            fail_observations: list[dict] = []

            def spy_open_reg(path):
                fd, fid = real_open_reg(path)
                if fd is not None:
                    active_pin_fds.add(fd)
                    pin_opened[0] += 1
                    max_held[0] = max(max_held[0], len(active_pin_fds))
                return fd, fid

            def spy_close(fd):
                if fd in active_pin_fds:
                    active_pin_fds.discard(fd)
                    pin_closed[0] += 1
                return real_os_close(fd)

            def flaky_write_state(rpath, **kwargs):
                if kwargs.get('status') == 'ok' and fail_ok_remaining[0] > 0:
                    idx = len(fail_observations)
                    fail_ok_remaining[0] -= 1
                    companion_exists = state_path.exists()
                    fds_a = support.open_fds_for_inode(id_a[0], id_a[1])
                    next_ctx = 'ctx_C' if idx == 0 else 'ctx_D'
                    next_id = support.replace_om_db(
                        db_path, next_ctx, f'model-{next_ctx}', staged_name=f'staged_{next_ctx}.db',
                    )
                    tok = wake.roster_metadata_token(roster_path, orca_db=db_path)
                    fail_observations.append({
                        'attempted_id': kwargs.get('db_identity'),
                        'companion_exists': companion_exists,
                        'fds_a': fds_a,
                        'active_fds': len(active_pin_fds),
                        'next_id': next_id,
                        'consumer': tok,
                    })
                    return False
                return real_write_state(rpath, **kwargs)

            async def exercise():
                stop = asyncio.Event()
                with (patch.object(comms, '_open_reg_identity', side_effect=spy_open_reg),
                      patch.object(comms.os, 'close', side_effect=spy_close),
                      patch.object(wake, 'write_roster_state', side_effect=flaky_write_state)):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                        admin_dir=store.root, wake_path=wake_path, debounce_s=0.015,
                        safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [],
                    ))
                    try:
                        self.assertTrue(await self._wait_for(
                            lambda: (comms.read_roster(roster_path) or {}).get('agents', [{}])[0].get('dispatch_id') == 'ctx_A'
                            and state_path.exists()
                            and json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'ok'
                            and json.loads(state_path.read_text(encoding='utf-8')).get('db_identity') == list(id_a),
                        ))
                        self.assertEqual(len(active_pin_fds), 1)

                        # Fail the next two `ok` companion writes; during each failure a further DB swap happens.
                        fail_ok_remaining[0] = 2
                        id_b = support.replace_om_db(db_path, 'ctx_B', 'model-B', staged_name='staged_B.db')
                        self.assertNotEqual(id_b, id_a)

                        self.assertTrue(await self._wait_for(lambda: len(fail_observations) == 2))
                        id_d = fail_observations[1]['next_id']
                        self.assertTrue(await self._wait_for(
                            lambda: (comms.read_roster(roster_path) or {}).get('agents', [{}])[0].get('dispatch_id') == 'ctx_D'
                            and json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'ok'
                            and json.loads(state_path.read_text(encoding='utf-8')).get('db_identity') == list(id_d),
                        ))

                        # The first replacement retains A through retirement. The retry holds only
                        # the newly opened DB because there is no longer an on-disk claim on A.
                        first, second = fail_observations
                        self.assertEqual(first['attempted_id'], list(id_b))
                        self.assertEqual(second['attempted_id'], list(first['next_id']))
                        self.assertEqual(len(first['fds_a']), 1)
                        self.assertEqual(first['active_fds'], 2)
                        self.assertNotEqual(first['next_id'], id_a)
                        self.assertEqual(second['fds_a'], [])
                        self.assertEqual(second['active_fds'], 1)
                        for obs in fail_observations:
                            self.assertFalse(obs['companion_exists'])
                            self.assertEqual(obs['consumer'], ('orca-roster:state-missing', 'orca-roster:state-missing'))

                        # Only D remains pinned. It may have reused A or B after their pins were released.
                        id_c = first['next_id']
                        self.assertNotEqual(id_c, id_d)
                        for dev, ino in {id_a, id_b, id_c} - {id_d}:
                            self.assertEqual(support.open_fds_for_inode(dev, ino), [])
                        self.assertEqual(len(support.open_fds_for_inode(id_d[0], id_d[1])), 1)
                        self.assertEqual(len(active_pin_fds), 1)
                        self.assertEqual(max_held[0], 2)
                        tok_ok, inc_ok = wake.roster_metadata_token(roster_path, orca_db=db_path)
                        self.assertTrue(tok_ok.startswith('orca-roster:v1:'))
                        self.assertIsNone(inc_ok)
                    finally:
                        stop.set()
                        await task

                self.assertEqual(len(active_pin_fds), 0)
                self.assertEqual(pin_opened[0], pin_closed[0])

            asyncio.run(exercise())

    def test_daemon_graceful_shutdown_writes_unavailable_companion_before_releasing_pin(self):
        """Regression (#590 item 33d a3.2 / R2): graceful shutdown writes an `unavailable` companion BEFORE
        closing the DB pin, so an offline replacement that reuses the freed inode cannot fool consumers."""
        import os
        import om_admin_store as st
        from om_work import wake

        with support.real_fs_tempdir() as root:
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.28'},
                                                  monitoring={'state': 'active'}))
            comms_path = root / 'om/comms.ndjson'
            roster_path = root / 'om/roster.json'
            state_path = wake.roster_state_path(roster_path)
            wake_path = root / 'om/wake.pending'
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)

            id_a = support.replace_om_db(db_path, 'ctx_A', 'model-A')
            real_write_state = wake.write_roster_state
            shutdown_unavail_fds: list[list[int]] = []

            def spy_write_state(rpath, **kwargs):
                if kwargs.get('status') == 'unavailable':
                    shutdown_unavail_fds.append(support.open_fds_for_inode(id_a[0], id_a[1]))
                return real_write_state(rpath, **kwargs)

            async def exercise():
                stop = asyncio.Event()
                with patch.object(wake, 'write_roster_state', side_effect=spy_write_state):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                        admin_dir=store.root, wake_path=wake_path, debounce_s=0.015,
                        safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [],
                    ))
                    self.assertTrue(await self._wait_for(
                        lambda: (comms.read_roster(roster_path) or {}).get('agents', [{}])[0].get('dispatch_id') == 'ctx_A'
                        and state_path.exists()
                        and json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'ok',
                    ))
                    self.assertEqual(len(support.open_fds_for_inode(id_a[0], id_a[1])), 1)
                    stop.set()
                    await task

                # Shutdown wrote unavailable WHILE inode A was still pinned, then closed the pin cleanly.
                self.assertEqual(len(shutdown_unavail_fds), 1)
                self.assertEqual(len(shutdown_unavail_fds[0]), 1,
                                 'graceful shutdown must write unavailable companion before releasing pin')
                self.assertEqual(support.open_fds_for_inode(id_a[0], id_a[1]), [])
                comp_after = json.loads(state_path.read_text(encoding='utf-8'))
                self.assertEqual(comp_after.get('status'), 'unavailable')
                self.assertEqual(comp_after.get('metadata_status'), 'unavailable')

                # Even when an offline replacement reuses A's freed inode after shutdown, consumer sees unavailable.
                id_b = support.replace_om_db(db_path, 'ctx_B', 'model-B', staged_name='staged_b.db')
                if id_b != id_a:
                    self.skipTest(f'temp filesystem did not reuse freed inode after pin release ({id_a} -> {id_b})')
                self.assertEqual(id_b, id_a)
                tok, inc = wake.roster_metadata_token(roster_path, orca_db=db_path)
                self.assertEqual(tok, 'orca-roster:unavailable')
                self.assertEqual(inc, 'orca-roster:unavailable')

                # Best-effort shutdown: a failing companion write during shutdown must still close the pin.
                id_cur = (db_path.stat().st_dev, db_path.stat().st_ino)
                fail_unavail = [False]

                def fail_shutdown_state(rpath, **kwargs):
                    if fail_unavail[0] and kwargs.get('status') == 'unavailable':
                        raise OSError('ENOSPC shutdown')
                    return real_write_state(rpath, **kwargs)

                stop2 = asyncio.Event()
                with patch.object(wake, 'write_roster_state', side_effect=fail_shutdown_state):
                    task2 = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                        admin_dir=store.root, wake_path=wake_path, debounce_s=0.015,
                        safety_tick_s=30.0, stop_event=stop2, role_loader=lambda: [],
                    ))
                    self.assertTrue(await self._wait_for(
                        lambda: json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'ok',
                    ))
                    self.assertEqual(len(support.open_fds_for_inode(id_cur[0], id_cur[1])), 1)
                    fail_unavail[0] = True
                    stop2.set()
                    await task2
                self.assertEqual(support.open_fds_for_inode(id_cur[0], id_cur[1]), [])

            asyncio.run(exercise())

    def test_daemon_db_pin_descriptor_accounting_bounded_across_40_swaps(self):
        """Regression (#590 item 33d): never more than two DB pin descriptors, back to one after every
        companion write, zero after shutdown, and zero descriptor leaks across 40 consecutive swaps."""
        import inspect
        import os
        import om_admin_store as st
        from om_work import wake

        pin_check = comms._DbInodePin()
        self.assertNotIn('_id', vars(pin_check))
        self.assertEqual(list(inspect.signature(comms._DbInodePin.__init__).parameters), ['self'])

        with support.real_fs_tempdir() as root:
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.28'},
                                                  monitoring={'state': 'active'}))
            comms_path = root / 'om/comms.ndjson'
            roster_path = root / 'om/roster.json'
            state_path = wake.roster_state_path(roster_path)
            wake_path = root / 'om/wake.pending'
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)

            cur_id = support.replace_om_db(db_path, 'ctx_0', 'model-0')
            seen_inodes: set[tuple[int, int]] = {cur_id}
            real_open_reg = comms._open_reg_identity
            real_os_close = os.close
            active_pin_fds: set[int] = set()
            pin_opened = [0]
            pin_closed = [0]
            max_held = [0]

            def spy_open_reg(path):
                fd, fid = real_open_reg(path)
                if fd is not None:
                    active_pin_fds.add(fd)
                    pin_opened[0] += 1
                    max_held[0] = max(max_held[0], len(active_pin_fds))
                return fd, fid

            def spy_close(fd):
                if fd in active_pin_fds:
                    active_pin_fds.discard(fd)
                    pin_closed[0] += 1
                return real_os_close(fd)

            async def exercise():
                nonlocal cur_id
                stop = asyncio.Event()
                with (patch.object(comms, '_open_reg_identity', side_effect=spy_open_reg),
                      patch.object(comms.os, 'close', side_effect=spy_close)):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                        admin_dir=store.root, wake_path=wake_path, debounce_s=0.005,
                        safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [],
                    ))
                    try:
                        self.assertTrue(await self._wait_for(
                            lambda: (comms.read_roster(roster_path) or {}).get('agents', [{}])[0].get('dispatch_id') == 'ctx_0'
                            and state_path.exists()
                            and json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'ok',
                        ))
                        self.assertEqual(len(active_pin_fds), 1)
                        self.assertEqual(len(support.open_fds_for_inode(cur_id[0], cur_id[1])), 1)

                        for idx in range(1, 41):
                            prev_id = cur_id
                            target_ctx = f'ctx_{idx}'
                            cur_id = support.replace_om_db(
                                db_path, target_ctx, f'model-{idx}', staged_name=f'staged_{idx}.db',
                            )
                            seen_inodes.add(cur_id)
                            self.assertNotEqual(cur_id, prev_id, f'swap {idx} reused pinned inode {prev_id}')
                            self.assertTrue(await self._wait_for(
                                lambda c=target_ctx, cid=list(cur_id): (
                                    (comms.read_roster(roster_path) or {}).get('agents', [{}])[0].get('dispatch_id') == c
                                    and json.loads(state_path.read_text(encoding='utf-8')).get('db_identity') == cid
                                ),
                            ), f'daemon did not converge on swap {idx}')
                            self.assertLessEqual(max_held[0], 2, f'exceeded 2 pin fds by swap {idx}: max={max_held[0]}')
                            self.assertEqual(len(active_pin_fds), 1, f'expected 1 steady-state fd after swap {idx}')
                            self.assertEqual(len(support.open_fds_for_inode(cur_id[0], cur_id[1])), 1)
                            self.assertEqual(support.open_fds_for_inode(prev_id[0], prev_id[1]), [])
                    finally:
                        stop.set()
                        await task

                self.assertEqual(max_held[0], 2)
                self.assertEqual(len(active_pin_fds), 0)
                self.assertEqual(pin_opened[0], pin_closed[0])
                self.assertGreaterEqual(pin_opened[0], 41)
                self.assertEqual(json.loads(state_path.read_text(encoding='utf-8')).get('status'), 'unavailable')
                for dev, ino in seen_inodes:
                    self.assertEqual(support.open_fds_for_inode(dev, ino), [])

            asyncio.run(exercise())

    def test_a11_4_ordinary_wal_growth_keeps_public_roster_sse_wake_and_invalidates_private_proof_only(self):
        import om_admin_store as st
        import om_browser_ui.server as srv
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.28'},
                                                  monitoring={'state': 'active'}))
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)
            comms_path = root / 'om/comms.ndjson'
            roster_path = root / 'om/roster.json'
            state_path = wake.roster_state_path(roster_path)
            wake_path = root / 'om/wake.pending'

            writer = sqlite3.connect(db_path)
            writer.execute('PRAGMA journal_mode=WAL')
            writer.executescript("""
                CREATE TABLE runs (id TEXT PRIMARY KEY, objective TEXT NOT NULL, coordinator_handle TEXT);
                CREATE TABLE run_coordinator_handles (run_id TEXT NOT NULL, terminal_handle TEXT NOT NULL);
                CREATE TABLE tasks (id TEXT PRIMARY KEY, run_id TEXT, parent_id TEXT, created_by_terminal_handle TEXT,
                                    task_title TEXT, display_name TEXT, spec TEXT NOT NULL, status TEXT);
                CREATE TABLE dispatch_contexts (id TEXT PRIMARY KEY, run_id TEXT, task_id TEXT,
                                                assignee_handle TEXT, creator_handle TEXT, status TEXT, created_at TEXT,
                                                assignee_pane_key TEXT, process_incarnation TEXT);
                CREATE TABLE worker_dispatches (dispatch_id TEXT PRIMARY KEY, state TEXT, agent_terminal_handle TEXT,
                                                start_options TEXT, created_at TEXT, updated_at TEXT,
                                                runtime_epoch TEXT, worktree_id TEXT);
                CREATE TABLE worker_presence (dispatch_id TEXT PRIMARY KEY, presence TEXT);
                CREATE TABLE messages (id TEXT, run_id TEXT, from_handle TEXT, to_handle TEXT, subject TEXT,
                                       body TEXT, type TEXT, priority TEXT, payload TEXT,
                                       sequence INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT);
                CREATE TABLE message_dispatch_provenance (message_id TEXT PRIMARY KEY, dispatch_id TEXT, task_id TEXT);
                INSERT INTO runs VALUES ('run_wal', 'WAL Growth', 'term_coord');
                INSERT INTO tasks VALUES ('task_wal', 'run_wal', NULL, 'term_coord',
                                          '[issue-590:a1] Build', 'Build', '', 'in_progress');
                INSERT INTO dispatch_contexts VALUES ('ctx_wal', 'run_wal', 'task_wal', 'term_w1', 'term_coord',
                                                      'dispatched', '2026-11-27 00:00:00', 'tab-1:leaf-1', 'pty-1:inc-1');
                INSERT INTO worker_dispatches VALUES ('ctx_wal', 'ready', 'term_w1',
                                                      '{"agent":"codex","launch":{"effective":{"agent":"codex","model":"gpt-6.2-sol","effort":"high"}}}',
                                                      '2026-11-27 00:00:00', '2026-11-27 00:00:01',
                                                      'rt-wal', 'wt-1::/home/j3w1/worktrees/os/wt-wal');
                INSERT INTO worker_presence VALUES ('ctx_wal', 'working');
            """)
            writer.commit()
            db_st = db_path.stat()
            expected_db_id = [db_st.st_dev, db_st.st_ino]

            real_live_roster = comms.live_roster
            wal_grow_enabled = [True]
            wal_seq = [0]

            def grow_wal_during_read(conn, resolver):
                rows = real_live_roster(conn, resolver)
                if wal_grow_enabled[0]:
                    wal_seq[0] += 1
                    writer.execute(
                        "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                        "VALUES (?, 'run_wal', 'term_coord', 'term_w1', 'hb', '', 'heartbeat', 'normal', '{}', '2026-11-27 00:00:05')",
                        (f'hb_{wal_seq[0]}',),
                    )
                    writer.commit()
                return rows

            try:
                # 1. Continuous ordinary WAL growth across all 3 attempts on the same DB inode:
                #    keep valid public roster & two-field db_identity, invalidate private proof only.
                tailer = comms.CommsTailer(db_path, resolver=comms.NodeResolver())
                with patch.object(comms, 'live_roster', side_effect=grow_wal_during_read):
                    rows = tailer.roster()
                self.assertEqual(wal_seq[0], 3)
                self.assertIsNotNone(rows)
                self.assertEqual([r['dispatch_id'] for r in rows], ['ctx_wal'])
                self.assertEqual(tailer.last_roster_meta['status'], 'ok')
                self.assertTrue(tailer.last_roster_meta['authoritative'])
                self.assertEqual(tailer.last_roster_meta['db_identity'], expected_db_id)
                self.assertIsNone(tailer.last_roster_meta['db_generation'])
                self.assertEqual(tailer.last_roster_meta['dispatch_proofs'], {})
                self.assertEqual((db_path.stat().st_dev, db_path.stat().st_ino), (db_st.st_dev, db_st.st_ino))

                # 2. Daemon mode: public roster.json, SSE payload, two-field roster-state.json, wake, and
                #    comms ring delivery all stay healthy under same-DB WAL growth while read_verified_roster
                #    returns None; once WAL settles, private proof re-binds cleanly.
                seen_wake_reasons = []
                real_request_wake = wake.request_wake

                def capture_wake(path, *, reason='', **kwargs):
                    seen_wake_reasons.append(reason)
                    return real_request_wake(path, reason=reason, **kwargs)

                async def exercise():
                    stop = asyncio.Event()
                    with (patch.object(comms, 'live_roster', side_effect=grow_wal_during_read),
                          patch.object(wake, 'request_wake', side_effect=capture_wake)):
                        task = asyncio.create_task(comms.run_comms_daemon(
                            comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                            admin_dir=store.root, wake_path=wake_path, debounce_s=0.02,
                            safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [],
                        ))
                        try:
                            self.assertTrue(await self._wait_for(
                                lambda: roster_path.exists() and state_path.exists() and wake_path.exists(),
                            ))
                            published = comms.read_roster(roster_path)
                            self.assertIsNotNone(published)
                            self.assertEqual([a['dispatch_id'] for a in published['agents']], ['ctx_wal'])
                            sse_bytes = srv._roster_event(published)
                            self.assertIn(b'event: roster', sse_bytes)
                            self.assertIn(b'ctx_wal', sse_bytes)

                            state_doc = json.loads(state_path.read_text(encoding='utf-8'))
                            self.assertEqual(state_doc['status'], 'ok')
                            self.assertEqual(state_doc['db_identity'], expected_db_id)
                            self.assertNotIn('db_generation', state_doc)
                            self.assertNotIn('dispatch_proofs', state_doc)
                            self.assertNotIn('orca-roster-unavailable', seen_wake_reasons)
                            self.assertTrue(any('orca-roster' in r for r in seen_wake_reasons), seen_wake_reasons)

                            # Public two-field availability token stays authoritative; private verified proof is invalidated.
                            _tok, inc = wake.roster_metadata_token(roster_path, orca_db=db_path)
                            self.assertIsNone(inc)
                            self.assertIsNone(wake.read_verified_roster(roster_path, orca_db=db_path))

                            # Ordinary message event flushes to comms.ndjson without being held as db-replaced.
                            writer.execute(
                                "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                                "VALUES ('m_wal_ok', 'run_wal', 'term_coord', 'term_w1', 'status ok', '', 'status', 'normal', '{}', '2026-11-27 00:00:06')"
                            )
                            writer.commit()
                            self.assertTrue(await self._wait_for(
                                lambda: 'm_wal_ok' in [e['id'] for e in comms.read_events(comms_path, limit=20)],
                            ))

                            # Once WAL growth settles, the next quiet read re-binds fresh private proof cleanly.
                            wal_grow_enabled[0] = False
                            writer.execute(
                                "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at) "
                                "VALUES ('m_wal_quiet', 'run_wal', 'term_coord', 'term_w1', 'quiet now', '', 'status', 'normal', '{}', '2026-11-27 00:00:07')"
                            )
                            writer.commit()
                            self.assertTrue(await self._wait_for(
                                lambda: wake.read_verified_roster(roster_path, orca_db=db_path) is not None,
                            ))
                            verified = wake.read_verified_roster(roster_path, orca_db=db_path)
                            self.assertIsNotNone(verified)
                            self.assertEqual(set(verified['dispatch_proofs']), {0})
                        finally:
                            stop.set()
                            await task

                asyncio.run(exercise())
            finally:
                writer.close()

    def test_open_ro_refuses_non_regular_and_malformed_paths_before_sqlite(self):
        """Regression (#610): `_open_ro` refuses FIFO/dir/socket/device/unknown/malformed DB paths
        promptly via non-blocking regular-file admission before SQLite is ever invoked, while preserving
        fixed-connection and read-only WAL behavior."""
        import errno
        import os
        import stat
        from unittest.mock import MagicMock

        def fake_stat_result(mode: int, *, dev: int = 10, ino: int = 20) -> os.stat_result:
            return os.stat_result((mode, ino, dev, 1, 0, 0, 0, 0, 0, 0))

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            target_dir = root / 'db_dir'
            target_dir.mkdir()
            fake_path = root / 'synthetic.db'

            # 1. Real directory, missing path, None, and malformed NUL path (standalone + pinned)
            for label, bad_path in (
                ('real-dir', target_dir),
                ('missing', root / 'missing.db'),
                ('none', None),
                ('nul-byte', pathlib.Path(str(root / 'bad\x00.db'))),
            ):
                for pinned in (False, True):
                    with self.subTest(case=label, pinned=pinned):
                        pin = comms._DbInodePin() if pinned else None
                        tailer = comms.CommsTailer(bad_path, db_pin=pin)
                        with patch.object(comms.sqlite3, 'connect', side_effect=AssertionError('sqlite3.connect must not be called')) as spy_conn:
                            self.assertIsNone(tailer._open_ro())
                            self.assertEqual(tailer.poll(), [])
                            self.assertFalse(tailer._initialized)
                            spy_conn.assert_not_called()
                        if pin is not None:
                            self.assertFalse(pin.has_open_fd())
                            pin.close()

            # 2. Defensive synthetic/mock file-type fixtures for FIFO, directory, socket, devices, and unknown mode
            synthetic_modes = (
                ('fifo', stat.S_IFIFO | 0o600),
                ('dir', stat.S_IFDIR | 0o755),
                ('socket', stat.S_IFSOCK | 0o600),
                ('chardev', stat.S_IFCHR | 0o600),
                ('blkdev', stat.S_IFBLK | 0o600),
                ('unknown-zero', 0),
            )
            for label, mode in synthetic_modes:
                with self.subTest(synthetic_standalone=label):
                    opened_flags = []
                    closed_fds = []

                    def fake_open(p, flags, *args):
                        opened_flags.append(flags)
                        return 777

                    def fake_fstat(fd):
                        self.assertEqual(fd, 777)
                        return fake_stat_result(mode)

                    def fake_close(fd):
                        closed_fds.append(fd)

                    tailer = comms.CommsTailer(fake_path)
                    with (patch.object(comms.os, 'open', side_effect=fake_open),
                          patch.object(comms.os, 'fstat', side_effect=fake_fstat),
                          patch.object(comms.os, 'close', side_effect=fake_close),
                          patch.object(comms.sqlite3, 'connect', side_effect=AssertionError('sqlite3.connect must not be called')) as spy_conn):
                        self.assertIsNone(tailer._open_ro())
                        self.assertEqual(tailer.poll(), [])
                        self.assertFalse(tailer._initialized)
                        spy_conn.assert_not_called()
                    self.assertTrue(all(f & getattr(os, 'O_NONBLOCK', 0) for f in opened_flags))
                    self.assertEqual(closed_fds, [777, 777])

                with self.subTest(synthetic_pinned=label):
                    pin = comms._DbInodePin()
                    tailer = comms.CommsTailer(fake_path, db_pin=pin)
                    with (patch.object(pathlib.Path, 'stat', return_value=fake_stat_result(mode)),
                          patch.object(comms.sqlite3, 'connect', side_effect=AssertionError('sqlite3.connect must not be called')) as spy_conn):
                        self.assertIsNone(tailer._open_ro())
                        self.assertEqual(tailer.poll(), [])
                        spy_conn.assert_not_called()
                    self.assertFalse(pin.has_open_fd())
                    pin.close()

            # 3. Synthetic socket/FIFO ENXIO or EACCES from os.open fails closed before SQLite
            for err_no in (errno.ENXIO, errno.EACCES, errno.ELOOP):
                with self.subTest(open_errno=err_no):
                    tailer = comms.CommsTailer(fake_path)
                    with (patch.object(comms.os, 'open', side_effect=OSError(err_no, 'refused')),
                          patch.object(comms.sqlite3, 'connect', side_effect=AssertionError('sqlite3.connect must not be called')) as spy_conn):
                        self.assertIsNone(tailer._open_ro())
                        self.assertEqual(tailer.poll(), [])
                        spy_conn.assert_not_called()

            # 4. Fixed connection behavior is preserved without touching filesystem or sqlite3.connect
            fixed_conn = _make_orca_db()
            self.addCleanup(fixed_conn.close)
            fixed_tailer = comms.CommsTailer(target_dir, conn=fixed_conn)
            with patch.object(comms.sqlite3, 'connect', side_effect=AssertionError('fixed conn must not call sqlite3.connect')):
                self.assertIs(fixed_tailer._open_ro(), fixed_conn)

            # 5. Real regular WAL DB (with URI-special chars in filename) preserves read-only WAL reads and closes pre_fd
            wal_db = root / 'orca?mode=rw#frag.db'
            wconn = sqlite3.connect(wal_db)
            wconn.execute('PRAGMA journal_mode=WAL')
            wconn.executescript("""
                CREATE TABLE runs (id TEXT PRIMARY KEY, objective TEXT NOT NULL, coordinator_handle TEXT);
                CREATE TABLE run_coordinator_handles (run_id TEXT NOT NULL, terminal_handle TEXT NOT NULL);
                CREATE TABLE tasks (id TEXT PRIMARY KEY, run_id TEXT, task_title TEXT, display_name TEXT, spec TEXT NOT NULL);
                CREATE TABLE dispatch_contexts (id TEXT PRIMARY KEY, run_id TEXT, task_id TEXT, assignee_handle TEXT, creator_handle TEXT);
                CREATE TABLE worker_dispatches (dispatch_id TEXT PRIMARY KEY, state TEXT, agent_terminal_handle TEXT,
                                                start_options TEXT, created_at TEXT, updated_at TEXT);
                CREATE TABLE messages (id TEXT, run_id TEXT, from_handle TEXT, to_handle TEXT, subject TEXT,
                                       body TEXT, type TEXT, priority TEXT, payload TEXT,
                                       sequence INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT);
                CREATE TABLE message_dispatch_provenance (message_id TEXT PRIMARY KEY, dispatch_id TEXT, task_id TEXT);
                INSERT INTO runs VALUES ('run_w', 'WAL RO', 'term_c');
                INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type, priority, payload, created_at)
                VALUES ('m_ro_1', 'run_w', 'owner', 'term_c', 'wal ok', 'secret', 'status', 'normal', '{}', '2026-11-28 00:00:00');
            """)
            wconn.commit()
            self.addCleanup(wconn.close)

            real_open_reg = comms._open_reg_identity
            real_close = os.close
            tracked_fds: set[int] = set()

            def track_open(p):
                fd, ident = real_open_reg(p)
                if fd is not None:
                    tracked_fds.add(fd)
                return fd, ident

            def track_close(fd):
                tracked_fds.discard(fd)
                return real_close(fd)

            ro_tailer = comms.CommsTailer(wal_db)
            with (patch.object(comms, '_open_reg_identity', side_effect=track_open),
                  patch.object(comms.os, 'close', side_effect=track_close)):
                ro_conn = ro_tailer._open_ro()
                self.assertIsNotNone(ro_conn)
                self.assertEqual(tracked_fds, set(), 'standalone _open_ro must close its admission fd')
                try:
                    self.assertEqual(ro_conn.execute('PRAGMA query_only').fetchone()[0], 1)
                    with self.assertRaises(sqlite3.OperationalError):
                        ro_conn.execute("DELETE FROM messages")
                finally:
                    ro_conn.close()
                events = ro_tailer.poll()
                self.assertEqual([e['id'] for e in events], ['m_ro_1'])
                self.assertEqual(tracked_fds, set())

            # 6. PRAGMA query_only failure closes both the SQLite connection and the admission fd
            bad_conn = MagicMock()
            bad_conn.execute.side_effect = sqlite3.OperationalError('pragma failed')
            with (patch.object(comms, '_open_reg_identity', side_effect=track_open),
                  patch.object(comms.os, 'close', side_effect=track_close),
                  patch.object(comms.sqlite3, 'connect', return_value=bad_conn)):
                self.assertIsNone(ro_tailer._open_ro())
            bad_conn.close.assert_called_once()
            self.assertEqual(tracked_fds, set())

    def test_daemon_quiet_heartbeat_refreshes_companion_without_wake_or_roster_churn_and_distrusts_dead_startup_companion(self):
        """Regression (#612): living quiet daemon refreshes companion liveness without rewriting roster.json
        or firing artificial semantic wakes, and startup distrusts a leftover companion from a dead daemon."""
        import om_admin_store as st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.51'},
                                                  monitoring={'state': 'active'}))
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)
            comms_path = root / 'om/comms.ndjson'
            roster_path = root / 'om/roster.json'
            state_path = wake.roster_state_path(roster_path)
            wake_path = root / 'om/wake.pending'
            support.make_om_wal_db(db_path, 'ctx_quiet', 'gpt-6.2-sol')
            st_db = db_path.stat()

            # Pre-seed roster.json + ok companion from a dead daemon incarnation with identical DB identity.
            dead_producer = {'boot_id': '00000000-0000-0000-0000-00000000dead', 'pid': 999999, 'start_ticks': 42}
            roster_path.parent.mkdir(parents=True, exist_ok=True)
            comms.RosterWriter(roster_path).publish([
                {'id': 'builder:ctx_quiet', 'dispatch_id': 'ctx_quiet', 'state': 'working', 'model': 'gpt-6.2-sol'},
            ])
            self.assertTrue(wake.write_roster_state(
                roster_path, status='ok', db_identity=[st_db.st_dev, st_db.st_ino], producer=dead_producer,
            ))
            tok_dead, inc_dead = wake.roster_metadata_token(roster_path, orca_db=db_path)
            self.assertEqual(tok_dead, 'orca-roster:producer-unavailable')
            self.assertEqual(inc_dead, 'orca-roster:unavailable')

            mono = [100.0]
            state_writes = [0]
            real_write_state = wake.write_roster_state

            def spy_write_state(rpath, **kwargs):
                ok = real_write_state(rpath, **kwargs)
                if ok and kwargs.get('status') == 'ok':
                    state_writes[0] += 1
                return ok

            async def exercise():
                stop = asyncio.Event()
                with patch.object(wake, 'write_roster_state', side_effect=spy_write_state):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                        admin_dir=store.root, wake_path=wake_path, debounce_s=0.01,
                        safety_tick_s=0.03, stop_event=stop, role_loader=lambda: [],
                        clock=lambda: mono[0],
                    ))
                    try:
                        # Startup distrusted dead companion, overwrote with live producer, and woke projection once.
                        self.assertTrue(await self._wait_for(
                            lambda: state_writes[0] >= 1 and wake_path.exists()
                            and json.loads(state_path.read_text(encoding='utf-8')).get('producer') != dead_producer,
                        ))
                        doc1 = json.loads(state_path.read_text(encoding='utf-8'))
                        self.assertEqual(doc1['producer'], wake.current_producer_identity())
                        tok1, inc1 = wake.roster_metadata_token(roster_path, orca_db=db_path)
                        self.assertIsNone(inc1)
                        self.assertTrue(tok1.startswith('orca-roster:v1:'))

                        # Clear startup wake, record roster file stat, and advance mocked clock past 60s refresh window.
                        wake.clear_pending(wake_path)
                        await asyncio.sleep(0.05)
                        wake.clear_pending(wake_path)
                        roster_stat_before = roster_path.stat()
                        writes_before = state_writes[0]

                        mono[0] += 65.0
                        self.assertTrue(await self._wait_for(lambda: state_writes[0] > writes_before))
                        await asyncio.sleep(0.05)

                        # Quiet heartbeat refreshed companion without touching roster.json or waking projection!
                        self.assertFalse(wake_path.exists(), 'quiet heartbeat refresh must not trigger semantic wake')
                        roster_stat_after = roster_path.stat()
                        self.assertEqual(
                            (roster_stat_after.st_ino, roster_stat_after.st_mtime_ns),
                            (roster_stat_before.st_ino, roster_stat_before.st_mtime_ns),
                            'quiet heartbeat refresh must not rewrite roster.json',
                        )
                        tok2, inc2 = wake.roster_metadata_token(roster_path, orca_db=db_path)
                        self.assertIsNone(inc2)
                        self.assertEqual(tok2, tok1, 'quiet heartbeat refresh must preserve identical authoritative token')
                    finally:
                        stop.set()
                        await task

            asyncio.run(exercise())

    def test_roster_publish_oserror_marks_companion_unavailable_and_recovers(self):
        self._exercise_roster_publish_failure(fail_companion=False)

    def test_shared_storage_failure_retires_companion_and_marks_cached_workers_unknown(self):
        self._exercise_roster_publish_failure(fail_companion=True)

    def _exercise_roster_publish_failure(self, *, fail_companion):
        import errno
        import om_admin_store as st
        from om_work import board, wake

        with tempfile.TemporaryDirectory(prefix='om-roster-fault-') as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.227'},
                                                  monitoring={'state': 'active'}))
            db_path = root / 'orca/orchestration.db'
            db_path.parent.mkdir(parents=True)
            comms_path = root / 'om/comms.ndjson'
            roster_path = root / 'om/roster.json'
            state_path = wake.roster_state_path(roster_path)
            projection_path = root / 'om/om.json'
            wake_path = root / 'om/wake.pending'
            conn = sqlite3.connect(db_path)
            conn.execute('PRAGMA journal_mode=WAL')
            support.init_om_test_db(conn, dock_facts=False, presence=True)
            conn.executescript("""
                INSERT INTO runs VALUES ('run_dir', 'Director', 'term_dir');
                INSERT INTO tasks VALUES ('t_scan_1', 'run_dir', NULL, 'term_dir',
                                          'Scout · Inspect snapshot', NULL, '', 'dispatched');
                INSERT INTO dispatch_contexts VALUES ('ctx_scan_1', 'run_dir', 't_scan_1',
                                                      'term_w_scan_1', 'term_dir', 'dispatched',
                                                      '2026-12-06T03:38:00Z');
                INSERT INTO worker_dispatches VALUES ('ctx_scan_1', 'ready', 'term_w_scan_1',
                                                      '{"agent":"antigravity"}',
                                                      '2026-12-06T03:38:00Z', '2026-12-06T03:38:00Z');
                INSERT INTO worker_presence VALUES ('ctx_scan_1', 'working');
            """)
            conn.commit()

            real_open = os.open
            fail_publish = [False]
            failed = set()
            failed_outputs = {roster_path, state_path, wake_path} if fail_companion else {roster_path}

            def open_with_full_storage(path, *args, **kwargs):
                if fail_publish[0] and isinstance(path, (str, pathlib.Path)):
                    target = pathlib.Path(path)
                    for output in failed_outputs:
                        if target.parent == output.parent and target.name.startswith(f'.{output.name}.tmp.'):
                            failed.add(output)
                            raise OSError(errno.ENOSPC, 'No space left on device')
                return real_open(path, *args, **kwargs)

            async def exercise():
                stop = asyncio.Event()
                wake_clock = _WakeClock()
                with patch.object(os, 'open', side_effect=open_with_full_storage):
                    task = asyncio.create_task(comms.run_comms_daemon(
                        comms_path=comms_path, roster_path=roster_path, orca_db_path=db_path,
                        admin_dir=store.root, wake_path=wake_path, debounce_s=0.02,
                        safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [{'role': 'director', 'terminal': 'term_dir'}], clock=wake_clock,
                    ))
                    try:
                        self.assertTrue(await self._wait_for(
                            lambda: roster_path.exists() and state_path.exists()
                            and json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'ok'
                        ))
                        initial_doc = wake.read_display_roster(roster_path, orca_db=db_path)
                        self.assertIsNotNone(initial_doc)
                        self.assertEqual([a['id'] for a in initial_doc['agents']], ['scout:ctx_scan_1'])
                        at = dt.datetime.now(dt.timezone.utc).timestamp()
                        unrelated = {'node': 'role:programme/director', 'role': 'director', 'handle': 'term_dir', 'state': 'working', 'status': 'working'}
                        comms.proj._atomic_publish(projection_path, {
                            'schema': comms.proj.SCHEMA, 'generated_at': at,
                            'tabs': {'agents': {'build': {}, 'agents':
                                                 board._merge_pod_worker_tab_rows([unrelated], initial_doc)}},
                        })
                        before = comms.proj.read_published(projection_path, now=at)
                        self.assertEqual([a['status'] for a in before['tabs']['agents']['agents']],
                                         ['working', 'working'])
                        wake.clear_pending(wake_path)
                        await asyncio.sleep(0.05)
                        wake.clear_pending(wake_path)

                        # Fail RosterWriter.publish while settling the job in SQLite.
                        wake_clock.elapse_quiet_period()
                        fail_publish[0] = True
                        conn.execute("UPDATE dispatch_contexts SET status = 'completed' WHERE id = 'ctx_scan_1'")
                        conn.execute("UPDATE worker_dispatches SET state = 'succeeded' WHERE dispatch_id = 'ctx_scan_1'")
                        conn.execute("UPDATE worker_presence SET presence = 'gone' WHERE dispatch_id = 'ctx_scan_1'")
                        conn.commit()

                        if fail_companion:
                            self.assertTrue(await self._wait_for(lambda: failed == failed_outputs))
                            self.assertFalse(state_path.exists(), 'failed writes must leave no old OK companion')
                            self.assertFalse(wake_path.exists(), 'shared exhaustion also prevents a projection wake')
                            cached = comms.proj.read_published(projection_path, now=at)
                            self.assertEqual([a['status'] for a in cached['tabs']['agents']['agents']],
                                             ['working', 'unknown'])
                            self.assertNotEqual(cached['etag'], before['etag'])
                        else:
                            self.assertTrue(await self._wait_for(
                                lambda: roster_path in failed and state_path.exists()
                                and json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'unavailable'
                            ), 'failed RosterWriter.publish must promptly mark companion unavailable')
                            self.assertTrue(await self._wait_for(wake_path.exists),
                                            'failed RosterWriter.publish must wake projection')
                        # Old roster.json still holds the settled job on disk, yet display observation must fail closed.
                        stale_raw = comms.read_roster(roster_path)
                        self.assertIn('scout:ctx_scan_1', [a['id'] for a in stale_raw['agents']])
                        self.assertIsNone(wake.read_display_roster(roster_path, orca_db=db_path),
                                          'old rows must be unavailable after failed publication')

                        # Clear the write fault and verify automatic recovery publishes the updated roster.
                        wake_clock.elapse_quiet_period()
                        wake.clear_pending(wake_path)
                        fail_publish[0] = False
                        self.assertTrue(await self._wait_for(
                            lambda: state_path.exists() and json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'ok'
                            and [a['id'] for a in (comms.read_roster(roster_path) or {}).get('agents', [])] == [],
                            timeout=3.0,
                        ), 'daemon must recover and publish updated roster once write fault clears')
                        recovered = wake.read_display_roster(roster_path, orca_db=db_path)
                        self.assertIsNotNone(recovered)
                        self.assertEqual([a['id'] for a in recovered['agents']], [])
                    finally:
                        stop.set()
                        await task

            try:
                asyncio.run(exercise())
            finally:
                conn.close()


class LeadNameTests(unittest.TestCase):
    def test_item4_lead_nodes_use_the_one_lead_name(self):
        resolver = comms.NodeResolver([{'role': 'lead', 'project': 'pod', 'terminal': 'term_pod_lead',
                                        'state': 'running'}])
        node = resolver.resolve('term_pod_lead')
        self.assertEqual(node['id'], 'lead:pod')
        self.assertEqual(node['label'], '◆ Lead · pod')
        self.assertEqual(node['parent_id'], 'director')


class LinkLatencyD63Tests(unittest.TestCase):
    """Regression suite for #856 D63 viewer-gated Tailscale link latency sampler."""

    @staticmethod
    def _sample_status():
        import om_core as c
        return {
            'BackendState': 'Running',
            'Self': {'HostName': c.DEV_HOST, 'Online': True, 'TailscaleIPs': ['100.64.0.11']},
            'Peer': {
                'p1': {'HostName': c.WORKSTATIONS[0], 'Online': True, 'TailscaleIPs': ['100.64.0.12']},
                'p2': {'HostName': c.WORKSTATIONS[1], 'Online': True, 'TailscaleIPs': ['100.64.0.13']},
                'p3': {'HostName': 'phone', 'Online': True, 'TailscaleIPs': ['100.64.0.14']},
                'p4': {'HostName': c.EDGE_HOST or 'ce-edge', 'Online': True, 'TailscaleIPs': ['100.64.0.15']},
                'p5': {'HostName': 'unrelated-box', 'Online': True, 'TailscaleIPs': ['100.64.0.36']},
            },
        }

    def test_localapi_allowlist_and_response_validation(self):
        from om_work import link_latency

        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                sock = pathlib.Path(tmp) / 'tailscaled.sock'
                with self.assertRaises(ValueError):
                    await link_latency._localapi_json(sock, 'POST', '/localapi/v0/prefs', timeout=1.0, max_bytes=1024)
                with self.assertRaises(ValueError):
                    await link_latency._localapi_json(sock, 'PATCH', '/localapi/v0/prefs', timeout=1.0, max_bytes=1024)
                with self.assertRaises(ValueError):
                    await link_latency._localapi_json(sock, 'POST', '/localapi/v0/ping?ip=198.51.100.12&size=9999', timeout=1.0, max_bytes=1024)
                with self.assertRaises(ValueError):
                    await link_latency.probe_localapi_ping('127.0.0.1', sock)
                with self.assertRaises(link_latency.LocalApiError) as missing_ctx:
                    await link_latency.fetch_localapi_status(sock)
                self.assertEqual(missing_ctx.exception.reason, 'daemon_unavailable')

        asyncio.run(run())

        # PingResult validation: ok, lost (Err), and malformed bounds/types.
        self.assertEqual(link_latency.parse_ping_result({'LatencySeconds': 0.0094, 'Err': ''}), ('ok', 9.4, ''))
        self.assertEqual(link_latency.parse_ping_result({'Err': 'timeout'}), ('lost', None, 'ping_error'))
        for bad in (
            'not-a-dict',
            {'LatencySeconds': -0.1},
            {'LatencySeconds': float('nan')},
            {'LatencySeconds': float('inf')},
            {'LatencySeconds': 999.0},
            {'LatencySeconds': True},
            {'Err': 123},
            {},
        ):
            outcome, ms, reason = link_latency.parse_ping_result(bad)
            self.assertEqual(outcome, 'malformed', f'expected malformed for {bad!r}')
            self.assertIsNone(ms)
            self.assertEqual(reason, 'malformed_response')

    def test_localapi_http_over_unix_socket_ok_and_refusal(self):
        from om_work import link_latency

        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                sock = pathlib.Path(tmp) / 'tailscaled.sock'
                requests_seen = []
                mode = {'code': 200}

                async def handle(reader, writer):
                    try:
                        head = await reader.readuntil(b'\r\n\r\n')
                        line = head.split(b'\r\n', 1)[0].decode('ascii')
                        requests_seen.append(line)
                        if mode['code'] == 403:
                            writer.write(b'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n')
                        elif mode['code'] == 200 and 'GET /localapi/v0/status' in line:
                            body = json.dumps(self._sample_status()).encode('utf-8')
                            writer.write(f'HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n'.encode('ascii') + body)
                        elif mode['code'] == 200 and 'POST /localapi/v0/ping?ip=100.64.0.12&type=disco' in line:
                            body = json.dumps({'LatencySeconds': 0.0182, 'Err': ''}).encode('utf-8')
                            writer.write(f'HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n'.encode('ascii') + body)
                        else:
                            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nnotjs')
                        await writer.drain()
                    finally:
                        writer.close()
                        await writer.wait_closed()

                srv = await asyncio.start_unix_server(handle, path=str(sock))
                try:
                    st = await link_latency.fetch_localapi_status(sock)
                    self.assertEqual(st['BackendState'], 'Running')
                    ping = await link_latency.probe_localapi_ping('100.64.0.12', sock)
                    self.assertEqual(link_latency.parse_ping_result(ping), ('ok', 18.2, ''))

                    mode['code'] = 403
                    with self.assertRaises(link_latency.LocalApiError) as denied:
                        await link_latency.fetch_localapi_status(sock)
                    self.assertEqual(denied.exception.reason, 'permission_denied')

                    mode['code'] = 999
                    with self.assertRaises(link_latency.LocalApiError) as bad_json:
                        await link_latency.fetch_localapi_status(sock)
                    self.assertEqual(bad_json.exception.reason, 'malformed_response')
                finally:
                    srv.close()
                    await srv.wait_closed()

        asyncio.run(run())

    def test_sampler_bounds_backoff_warning_unavailable_and_cpu_budget(self):
        from om_work import link_latency

        async def run():
            now_m = [100.0]
            now_w = [1_764_980_000.0]
            probed_ips = []
            laptop_two_online = [False]

            async def fetch_status():
                return self._sample_status()

            async def probe_ping(ip):
                probed_ips.append(ip)
                if ip == '100.64.0.12':
                    return {'LatencySeconds': 0.018, 'Err': ''}
                if ip == '100.64.0.13':
                    if not laptop_two_online[0]:
                        raise link_latency.LocalApiError('timeout')
                    return {'LatencySeconds': 0.022, 'Err': ''}
                if ip == '100.64.0.14':
                    return {'LatencySeconds': 0.175, 'Err': ''}  # > 150 ms warning
                if ip == '100.64.0.15':
                    return {'LatencySeconds': 0.004, 'Err': ''}
                raise AssertionError(f'Unexpected peer IP probed: {ip}')

            sampler = link_latency.LinkLatencySampler(
                fetch_status=fetch_status,
                probe_ping=probe_ping,
                fold_address='100.64.0.14',
                clock=lambda: now_m[0],
                wall_clock=lambda: now_w[0],
            )

            # Run 5 ticks: laptop-2 fails 3 times -> enters 30 s backoff, so ticks 4 and 5 skip probing laptop-2.
            for _ in range(5):
                tick = await sampler.sample_once()
                now_m[0] += 2.0
                now_w[0] += 2.0

            import om_core as c
            ws0, ws1 = c.WORKSTATIONS[0], c.WORKSTATIONS[1]
            gateway_enabled = bool(c._DEPLOY['gateway']['enabled'])
            expected_keys = [ws0, ws1, 'fold', *(['edge'] if gateway_enabled else [])]
            self.assertEqual(probed_ips.count('100.64.0.13'), 3)
            self.assertNotIn('100.64.0.36', probed_ips)
            self.assertEqual(tick['status'], 'ok')
            self.assertEqual(list(tick['links']), expected_keys)
            self.assertEqual(tick['links'][ws0]['s'], 'live')
            self.assertEqual(tick['links']['fold']['s'], 'warning')
            self.assertEqual(tick['links'][ws1]['s'], 'offline')
            if gateway_enabled:
                self.assertEqual(tick['links']['edge']['s'], 'live')
            else:
                self.assertNotIn('edge', tick['links'])
            # Compact wire payload budget (~200-350 bytes per 2 s tick, well under 1 kB/s).
            encoded = link_latency._encode_ndjson(tick)
            self.assertLess(len(encoded), 400)

            # After 30 s backoff expires and laptop-2 answers, it recovers immediately.
            laptop_two_online[0] = True
            now_m[0] += 32.0
            now_w[0] += 32.0
            rec = await sampler.sample_once()
            self.assertEqual(rec['links'][ws1]['s'], 'live')
            self.assertEqual(rec['links'][ws1]['m'], 22.0)

            # Bounded 150-sample history + fixture CPU budget check (< 0.2% of one core across 20 s window).
            cpu_start = time.process_time()
            for _ in range(160):
                await sampler.sample_once()
                now_m[0] += 2.0
                now_w[0] += 2.0
            cpu_elapsed = time.process_time() - cpu_start
            # 160 ticks represent 320 s of wall time at 2 s cadence.
            cpu_pct_of_core = (cpu_elapsed / 320.0) * 100.0
            self.assertLess(cpu_pct_of_core, 0.2, f'fixture sampler CPU {cpu_pct_of_core:.4f}% exceeded 0.2% budget')

            snap = sampler.snapshot_payload()
            self.assertEqual(list(snap['links']), expected_keys)
            for key in expected_keys:
                self.assertEqual(len(snap['links'][key]['samples']), link_latency.MAX_SAMPLES)

            # Explicit unavailable on daemon refusal.
            async def refused_status():
                raise link_latency.LocalApiError('permission_denied')

            refused_sampler = link_latency.LinkLatencySampler(fetch_status=refused_status, probe_ping=probe_ping)
            ref_tick = await refused_sampler.sample_once()
            self.assertEqual(ref_tick['status'], 'unavailable')
            self.assertEqual(ref_tick['reason'], 'permission_denied')
            self.assertEqual(list(ref_tick['links']), expected_keys)
            for key in expected_keys:
                self.assertEqual(ref_tick['links'][key]['s'], 'unavailable')
                self.assertIsNone(ref_tick['links'][key]['m'])

        asyncio.run(run())

    def test_no_viewer_regression_multiple_viewers_disconnect_and_sse_isolation(self):
        import om_peer
        from om_browser_ui import server as ui_server
        from om_browser_ui import web as ui_web
        from om_work import link_latency

        uid = os.geteuid()
        controller_facts = {
            'uids': [uid, uid, uid, uid],
            'no_new_privileges': 1,
            'cgroup': link_latency.MAIN_CONTROLLER_CGROUP,
        }

        async def run():
            with tempfile.TemporaryDirectory() as tmp, \
                 patch.object(link_latency, '_owner_uid', return_value=uid), \
                 patch.object(om_peer, 'proc_facts', return_value=controller_facts):
                root = pathlib.Path(tmp)
                link_sock = root / 'link-latency.sock'
                comms_path = root / 'comms.ndjson'
                roster_path = root / 'roster.json'
                probe_calls = []

                async def fetch_status():
                    return self._sample_status()

                async def probe_ping(ip):
                    probe_calls.append(ip)
                    return {'LatencySeconds': 0.011, 'Err': ''}

                sampler = link_latency.LinkLatencySampler(
                    fetch_status=fetch_status,
                    probe_ping=probe_ping,
                    fold_address='100.64.0.14',
                    tick_interval_s=0.05,
                )
                srv = link_latency.LinkLatencyServer(link_sock, sampler=sampler)
                await srv.start()
                try:
                    # No-viewer regression: zero probes while idle.
                    await asyncio.sleep(0.12)
                    self.assertFalse(srv.sampling)
                    self.assertEqual(len(probe_calls), 0)

                    # Ordinary Workboard SSE must NOT activate link latency sampling.
                    orig_comms = ui_server.OM_COMMS_PATH
                    orig_roster = ui_server.OM_ROSTER_PATH
                    orig_sock = ui_server.OM_LINK_LATENCY_SOCKET
                    ui_server.OM_COMMS_PATH = comms_path
                    ui_server.OM_ROSTER_PATH = roster_path
                    ui_server.OM_LINK_LATENCY_SOCKET = link_sock
                    try:
                        app = ui_server.App(
                            facade=None,
                            settings={
                                'schema_version': 1,
                                'origin': 'https://forge.tail1234.ts.net',
                                'owner_login': 'j3w1@example.com',
                                'port': 443,
                                'frame_ancestors': [],
                                'self_addresses': ['100.64.0.11'],
                                'refused_peers': {'ce-edge': ['100.64.0.15']},
                            },
                            local_addresses=lambda: {},
                        )

                        class FakeWriter:
                            def __init__(self):
                                self.buf = bytearray()
                                self.chunks = asyncio.Queue()

                            def write(self, data):
                                self.buf.extend(data)
                                self.chunks.put_nowait(bytes(data))

                            async def drain(self):
                                pass

                        class FakeReq:
                            def __init__(self, query):
                                self.query = query
                                self._headers = {}
                                self.ui_session = types.SimpleNamespace(removed=asyncio.Event())

                            def header(self, name, default=''):
                                return self._headers.get(name.lower(), default)

                        # 1) Ordinary Workboard SSE (no scope=links): zero latency probes.
                        req_wb = FakeReq({})
                        w_wb = FakeWriter()
                        t_wb = asyncio.create_task(app.api_om_comms_stream(req_wb, w_wb, app.settings.current()))
                        await asyncio.sleep(0.1)
                        self.assertFalse(srv.sampling)
                        self.assertEqual(len(probe_calls), 0)
                        req_wb.ui_session.removed.set()
                        app._comms_hub_for().clients and next(iter(app._comms_hub_for().clients)).put_nowait(None)
                        await asyncio.wait_for(t_wb, timeout=2.0)

                        # 2) Client-supplied probe parameters rejected with 400.
                        with self.assertRaises(ui_web.HTTPError) as bad_scope:
                            await app.api_om_comms_stream(FakeReq({'scope': ['links'], 'ip': ['100.64.0.12']}), FakeWriter(), app.settings.current())
                        self.assertEqual(bad_scope.exception.status, 400)
                        with self.assertRaises(ui_web.HTTPError) as bad_scope2:
                            await app.api_om_comms_stream(FakeReq({'scope': ['other']}), FakeWriter(), app.settings.current())
                        self.assertEqual(bad_scope2.exception.status, 400)

                        # 3) Two concurrent ?scope=links viewers share one upstream connection & one sampler.
                        req1, req2 = FakeReq({'scope': ['links']}), FakeReq({'scope': ['links']})
                        w1, w2 = FakeWriter(), FakeWriter()
                        t1 = asyncio.create_task(app.api_om_comms_stream(req1, w1, app.settings.current()))
                        t2 = asyncio.create_task(app.api_om_comms_stream(req2, w2, app.settings.current()))

                        # Wait until both viewers receive a latency event.
                        deadline = time.monotonic() + 2.0
                        while time.monotonic() < deadline:
                            if b'event: latency' in w1.buf and b'event: latency' in w2.buf:
                                break
                            await asyncio.sleep(0.02)
                        self.assertIn(b'event: latency', w1.buf)
                        self.assertIn(b'event: latency', w2.buf)
                        self.assertEqual(srv.subscriber_count, 1)  # shared hub connection
                        self.assertGreater(len(probe_calls), 0)

                        # First viewer disconnects -> sampling continues for second viewer.
                        req1.ui_session.removed.set()
                        await asyncio.wait_for(t1, timeout=2.0)
                        self.assertTrue(srv.sampling)

                        # Second viewer disconnects -> sampling stops immediately (well within 10 s).
                        req2.ui_session.removed.set()
                        await asyncio.wait_for(t2, timeout=2.0)
                        deadline = time.monotonic() + 1.0
                        while srv.sampling and time.monotonic() < deadline:
                            await asyncio.sleep(0.02)
                        self.assertFalse(srv.sampling)
                        count_after_stop = len(probe_calls)
                        await asyncio.sleep(0.15)
                        self.assertEqual(len(probe_calls), count_after_stop)
                        app._close_hubs()
                    finally:
                        ui_server.OM_COMMS_PATH = orig_comms
                        ui_server.OM_ROSTER_PATH = orig_roster
                        ui_server.OM_LINK_LATENCY_SOCKET = orig_sock
                finally:
                    await srv.close()
                self.assertFalse(link_sock.exists())

        asyncio.run(run())

    def test_peer_gating_admits_main_controller_and_refuses_non_controller_zero_probes(self):
        import om_peer
        from om_work import link_latency

        uid = os.geteuid()

        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                link_sock = pathlib.Path(tmp) / 'link-latency.sock'
                status_calls = []
                probe_calls = []

                async def fetch_status():
                    status_calls.append(1)
                    return self._sample_status()

                async def probe_ping(ip):
                    probe_calls.append(ip)
                    return {'LatencySeconds': 0.012, 'Err': ''}

                sampler = link_latency.LinkLatencySampler(
                    fetch_status=fetch_status,
                    probe_ping=probe_ping,
                    fold_address='100.64.0.14',
                    tick_interval_s=0.05,
                )
                srv = link_latency.LinkLatencyServer(link_sock, sampler=sampler)
                await srv.start()
                try:
                    # Same-UID non-controller callers and UID/NNP mismatches must be refused with zero probes.
                    refused_cases = [
                        ('login_session', uid, {'uids': [uid] * 4, 'no_new_privileges': 0, 'cgroup': f'/user.slice/user-{uid}.slice/session-1.scope'}),
                        ('browser_unit', uid, {'uids': [uid] * 4, 'no_new_privileges': 1, 'cgroup': '/om.slice/om-browser.slice/om-browser.service'}),
                        ('other_controller', uid, {'uids': [uid] * 4, 'no_new_privileges': 1, 'cgroup': '/om.slice/om-other.slice/om-other-controller.service'}),
                        ('nested_cgroup', uid, {'uids': [uid] * 4, 'no_new_privileges': 1, 'cgroup': link_latency.MAIN_CONTROLLER_CGROUP + '/child'}),
                        ('wrong_nnp', uid, {'uids': [uid] * 4, 'no_new_privileges': 0, 'cgroup': link_latency.MAIN_CONTROLLER_CGROUP}),
                        ('mixed_uids', uid, {'uids': [uid, uid, uid + 1, uid], 'no_new_privileges': 1, 'cgroup': link_latency.MAIN_CONTROLLER_CGROUP}),
                        ('wrong_owner_uid', uid + 1, {'uids': [uid] * 4, 'no_new_privileges': 1, 'cgroup': link_latency.MAIN_CONTROLLER_CGROUP}),
                    ]
                    for label, owner_uid, fake_facts in refused_cases:
                        with patch.object(link_latency, '_owner_uid', return_value=owner_uid), \
                             patch.object(om_peer, 'proc_facts', return_value=fake_facts):
                            r, w = await asyncio.open_unix_connection(str(link_sock))
                            try:
                                data = await asyncio.wait_for(r.read(), timeout=1.0)
                                self.assertEqual(data, b'', f'{label} should receive EOF without data')
                            finally:
                                w.close()
                                await w.wait_closed()
                        await asyncio.sleep(0.05)
                        self.assertEqual(srv.subscriber_count, 0, label)
                        self.assertFalse(srv.sampling, label)
                        self.assertEqual(len(status_calls), 0, f'{label} triggered status fetch')
                        self.assertEqual(len(probe_calls), 0, f'{label} triggered ping probes')

                    # Authorized main OM Browser controller is admitted and receives samples.
                    good_facts = {
                        'uids': [uid] * 4,
                        'no_new_privileges': 1,
                        'cgroup': link_latency.MAIN_CONTROLLER_CGROUP,
                    }
                    with patch.object(link_latency, '_owner_uid', return_value=uid), \
                         patch.object(om_peer, 'proc_facts', return_value=good_facts):
                        r, w = await asyncio.open_unix_connection(str(link_sock))
                        try:
                            raw_line = await asyncio.wait_for(r.readline(), timeout=2.0)
                            doc = json.loads(raw_line.decode('utf-8'))
                            self.assertEqual(doc['type'], 'snapshot')
                            self.assertEqual(doc['status'], 'ok')
                            self.assertEqual(srv.subscriber_count, 1)
                            self.assertGreater(len(probe_calls), 0)
                        finally:
                            w.close()
                            await w.wait_closed()
                        deadline = time.monotonic() + 1.0
                        while srv.sampling and time.monotonic() < deadline:
                            await asyncio.sleep(0.02)
                        self.assertFalse(srv.sampling)
                        self.assertEqual(srv.subscriber_count, 0)
                finally:
                    await srv.close()

        asyncio.run(run())

    def test_socket_cleanup_safety_files_symlinks_live_and_stale(self):
        import socket as sock_mod
        from om_work import link_latency

        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)

                # 1. Existing regular file: refuse and never unlink.
                reg = root / 'regular.sock'
                reg.write_text('keep-me', encoding='utf-8')
                srv_reg = link_latency.LinkLatencyServer(reg)
                with self.assertRaises(OSError):
                    await srv_reg.start()
                await srv_reg.close()
                self.assertTrue(reg.is_file())
                self.assertEqual(reg.read_text(encoding='utf-8'), 'keep-me')

                # 2. Existing symlink: refuse and never unlink symlink or target.
                target = root / 'target.txt'
                target.write_text('target-data', encoding='utf-8')
                sym = root / 'symlink.sock'
                sym.symlink_to(target)
                srv_sym = link_latency.LinkLatencyServer(sym)
                with self.assertRaises(OSError):
                    await srv_sym.start()
                await srv_sym.close()
                self.assertTrue(sym.is_symlink())
                self.assertEqual(target.read_text(encoding='utf-8'), 'target-data')

                # 3. Existing live Unix socket: refuse and never clobber live listener.
                live_path = root / 'live.sock'

                async def live_handler(reader, writer):
                    try:
                        writer.write(b'alive\n')
                        await writer.drain()
                    except (ConnectionError, OSError):
                        pass
                    finally:
                        writer.close()
                        try:
                            await writer.wait_closed()
                        except (ConnectionError, OSError):
                            pass

                live_srv = await asyncio.start_unix_server(live_handler, path=str(live_path))
                try:
                    srv_live = link_latency.LinkLatencyServer(live_path)
                    with self.assertRaises(OSError):
                        await srv_live.start()
                    await srv_live.close()
                    r, w = await asyncio.open_unix_connection(str(live_path))
                    try:
                        self.assertEqual(await asyncio.wait_for(r.readline(), timeout=1.0), b'alive\n')
                    finally:
                        w.close()
                        await w.wait_closed()
                finally:
                    live_srv.close()
                    await live_srv.wait_closed()

                # 4. Existing stale owned Unix socket: safely unlinked and replaced.
                stale_path = root / 'stale.sock'
                raw = sock_mod.socket(sock_mod.AF_UNIX, sock_mod.SOCK_STREAM)
                raw.bind(str(stale_path))
                raw.close()
                self.assertTrue(stale_path.exists())

                srv_stale = link_latency.LinkLatencyServer(stale_path)
                await srv_stale.start()
                try:
                    self.assertTrue(stale_path.exists())
                finally:
                    await srv_stale.close()
                self.assertFalse(stale_path.exists())

        asyncio.run(run())


class RosterStateSinceTests(unittest.TestCase):
    """#853 slice 2: resident roster has no primary state-transition clock and must not advertise speculative state_since."""

    def test_roster_never_advertises_speculative_state_since_across_presence_transitions(self):
        conn = _make_orca_db()
        self.addCleanup(conn.close)
        conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_1', 'Obj', 'term_coord')")
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('task_1', 'run_1', 'build-fast · T1', 'spec')")
        conn.execute(
            "INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle, status, created_at) "
            "VALUES ('ctx_1', 'run_1', 'task_1', '', 'term_coord', 'dispatched', '2026-12-03 05:00:00')"
        )
        conn.execute(
            "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
            "VALUES ('ctx_1', 'starting', '', '{}')"
        )
        conn.commit()

        tailer = comms.CommsTailer(None, conn=conn)

        first = tailer.roster()
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]['state'], 'starting')
        self.assertEqual(first[0]['since'], '2026-12-03T05:00:00Z')
        self.assertNotIn('state_since', first[0])

        conn.execute("UPDATE dispatch_contexts SET assignee_handle = 'term_w1' WHERE id = 'ctx_1'")
        conn.execute("UPDATE worker_dispatches SET state = 'ready', agent_terminal_handle = 'term_w1' WHERE dispatch_id = 'ctx_1'")
        conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_1', 'working')")
        conn.commit()
        second = tailer.roster()
        self.assertEqual(second[0]['state'], 'working')
        self.assertNotIn('state_since', second[0])

        conn.execute("UPDATE worker_presence SET presence = 'resting' WHERE dispatch_id = 'ctx_1'")
        conn.commit()
        third = tailer.roster()
        self.assertEqual(third[0]['state'], 'resting')
        self.assertNotIn('state_since', third[0])


class ReadEventsSafetyTests(unittest.TestCase):
    """#903: bounded regular-file tail reader for snapshots while keeping shared read_events behavior unchanged."""

    def test_read_events_tail_rejects_symlink_fifo_bool_seq_and_handles_seeking_and_trailing(self):
        with tempfile.TemporaryDirectory(prefix='om-comms-safe-') as tmp:
            root = pathlib.Path(tmp)
            real = root / 'real.ndjson'
            writer = comms.CommsRingWriter(real)
            writer.append_many([
                {'seq': 1, 'id': 'm1', 'ts': '2026-12-06T08:00:00Z', 'kind': 'status', 'summary': 'ok1'},
                {'seq': 2, 'id': 'm2', 'ts': '2026-12-06T08:01:00Z', 'kind': 'status', 'summary': 'ok2'},
            ])
            self.assertEqual([e['id'] for e in comms.read_events(real, limit=10)], ['m1', 'm2'])
            self.assertEqual([e['id'] for e in comms.read_events(real, after_seq=1)], ['m2'])
            self.assertEqual([e['id'] for e in comms.read_events_tail(real, limit=10)], ['m1', 'm2'])

            # Symlink is refused (O_NOFOLLOW) by read_events_tail.
            link = root / 'link.ndjson'
            link.symlink_to(real)
            self.assertEqual(comms.read_events_tail(link, limit=10), [])

            # FIFO is refused (O_NONBLOCK + S_ISREG) without blocking by read_events_tail.
            fifo = root / 'fifo.ndjson'
            os.mkfifo(fifo)
            self.assertEqual(comms.read_events_tail(fifo, limit=10), [])

            # Seeking mid-line (including mid-UTF-8 emoji) ignores the incomplete first line and preserves newest rows.
            line1 = json.dumps({'seq': 1, 'id': 'e1', 'summary': '🚀' * 20}, separators=(',', ':')) + '\n'
            line2 = json.dumps({'seq': 2, 'id': 'e2', 'summary': '🔥' * 20}, separators=(',', ':')) + '\n'
            line3 = json.dumps({'seq': 3, 'id': 'e3', 'summary': 'ok3'}, separators=(',', ':')) + '\n'
            tail_file = root / 'tail.ndjson'
            tail_file.write_bytes((line1 + line2 + line3).encode('utf-8'))
            # Window lands inside line1's multi-byte emoji sequence, keeping newline-terminated line2 and line3.
            cap = len((line2 + line3).encode('utf-8')) + 11
            self.assertEqual([e['id'] for e in comms.read_events_tail(tail_file, limit=10, max_bytes=cap)], ['e2', 'e3'])
            # Window too small to contain even one complete newline-terminated line returns [].
            self.assertEqual(comms.read_events_tail(tail_file, limit=10, max_bytes=16), [])

            # Unterminated complete JSON (no trailing \n) is omitted by read_events_tail,
            # while the shared read_events contract remains unchanged.
            unterm_file = root / 'unterm.ndjson'
            unterm_file.write_bytes((line1 + line2 + line3.rstrip('\n')).encode('utf-8'))
            self.assertEqual([e['id'] for e in comms.read_events_tail(unterm_file, limit=10)], ['e1', 'e2'])
            self.assertEqual([e['id'] for e in comms.read_events(unterm_file, limit=10)], ['e1', 'e2', 'e3'])

            # Real CommsRingWriter append stopping before trailing \n then failing with ENOSPC/rollback:
            # read_events_tail observes only the complete committed control record, never the unterminated write.
            import errno
            append_file = root / 'append_enospc.ndjson'
            ring = comms.CommsRingWriter(append_file)
            ring.append_many([{'seq': 1, 'id': 'ctrl1', 'ts': '2026-12-06T08:00:00Z', 'kind': 'status', 'summary': 'committed'}])
            observed_mid_write: list[list[str]] = []
            real_write = os.write
            write_calls = 0

            def short_write_then_enospc(fd: int, buf) -> int:
                nonlocal write_calls
                write_calls += 1
                data = bytes(buf)
                if write_calls == 1:
                    # Write complete JSON bytes stopping strictly before the trailing newline.
                    self.assertTrue(data.endswith(b'\n'))
                    n = real_write(fd, data[:-1])
                    observed_mid_write.append([e['id'] for e in comms.read_events_tail(append_file, limit=10)])
                    return n
                raise OSError(errno.ENOSPC, 'no space left on device')

            with patch.object(comms.os, 'write', side_effect=short_write_then_enospc):
                with self.assertRaises(OSError):
                    ring.append_many([{'seq': 2, 'id': 'cut_before_nl', 'ts': '2026-12-06T08:01:00Z', 'kind': 'status', 'summary': 'unterminated'}])
            self.assertEqual(observed_mid_write, [['ctrl1']])
            self.assertEqual([e['id'] for e in comms.read_events_tail(append_file, limit=10)], ['ctrl1'])

            # Truncated trailing JSON line is skipped while preceding complete lines survive.
            trunc_file = root / 'trunc.ndjson'
            trunc_file.write_bytes((line1 + line2 + '{"seq":4,"id":"cut').encode('utf-8'))
            self.assertEqual([e['id'] for e in comms.read_events_tail(trunc_file, limit=10)], ['e1', 'e2'])

            # Boolean and negative seq lines are skipped by read_events_tail while valid lines survive.
            mixed = root / 'mixed.ndjson'
            mixed.write_text(
                json.dumps({'seq': True, 'id': 'bad_bool'}) + '\n'
                + json.dumps({'seq': -5, 'id': 'bad_neg'}) + '\n'
                + json.dumps({'seq': 3, 'id': 'ok3'}) + '\n',
                encoding='utf-8',
            )
            self.assertEqual([e['id'] for e in comms.read_events_tail(mixed, limit=10)], ['ok3'])

    def test_post_rotation_over_2mib_emoji_profile_ring_preserves_sse_seed_and_bounded_tail(self):
        """#903 a6 finding 1: native SQLite->ring writer >2 MiB post-rotation with emoji payload.profile."""
        conn = _make_orca_db()
        self.addCleanup(conn.close)
        conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_emoji', 'Emoji Ring', 'term_coord')")
        emoji_label_a = '🚀' * comms.WORKER_LABEL_CHARS
        emoji_label_b = '🧩' * comms.WORKER_LABEL_CHARS
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('t_a', 'run_emoji', ?, 'Role: Builder')", (emoji_label_a,))
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('t_b', 'run_emoji', ?, 'Role: Reviewer')", (emoji_label_b,))
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle) "
                     "VALUES ('ctx_a', 'run_emoji', 't_a', 'term_a', 'term_coord')")
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle) "
                     "VALUES ('ctx_b', 'run_emoji', 't_b', 'term_b', 'term_coord')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                     "VALUES ('ctx_a', 'ready', 'term_a', '{\"profile\":\"build-fast\"}')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                     "VALUES ('ctx_b', 'ready', 'term_b', '{\"profile\":\"review-fast\"}')")
        emoji_subject = '🔥' * comms.SUMMARY_MAX
        # Post-rotation ring keeps 100 events; ~24 KiB emoji payload.profile per event => >2.4 MiB after trim.
        big_profile_payload = json.dumps({'profile': '🧪' * 2200})
        total_msgs = comms.RING_TRIM_AT + 5
        for idx in range(1, total_msgs + 1):
            conn.execute(
                "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, payload, sequence, created_at) "
                "VALUES (?, 'run_emoji', 'term_a', 'term_b', ?, 'dispatch', ?, ?, '2026-12-06T08:00:00Z')",
                (f'msg_e_{idx}', emoji_subject, big_profile_payload, idx),
            )
            conn.execute("INSERT INTO message_dispatch_provenance(message_id, dispatch_id, task_id) VALUES (?, 'ctx_a', 't_a')", (f'msg_e_{idx}',))
        conn.commit()

        with tempfile.TemporaryDirectory(prefix='om-comms-large-') as tmp:
            ring_path = pathlib.Path(tmp) / 'comms.ndjson'
            writer = comms.CommsRingWriter(ring_path)
            tailer = comms.CommsTailer(None, conn=conn, initial_limit=0)
            tailer.poll()  # baseline
            tailer.last_msg_seq = 0
            tailer.last_seq = 0
            total_written = 0
            while total_written < total_msgs:
                batch = tailer.poll()
                self.assertTrue(batch)
                writer.append_many(batch)
                total_written += len(batch)

            self.assertEqual(total_written, total_msgs)
            # Post-rotation file exceeds 2 MiB while holding the rotated RING_MAX rows.
            self.assertGreater(ring_path.stat().st_size, comms.COMMS_MAX_BYTES)

            # Shared legacy SSE reader reads all post-rotation rows without a 2 MiB failure.
            all_events = comms.read_events(ring_path, limit=-1)
            self.assertEqual(len(all_events), comms.RING_MAX)
            self.assertEqual(all_events[0]['seq'], total_msgs - comms.RING_MAX + 1)
            self.assertEqual(all_events[-1]['seq'], total_msgs)

            # Shared SSE incremental tail after_seq preserves recent rows.
            inc = comms.read_events(ring_path, after_seq=total_msgs - 5, limit=comms.RING_MAX)
            self.assertEqual([e['seq'] for e in inc], list(range(total_msgs - 4, total_msgs + 1)))

            # Startup cursor seed does not reset cursor on the >2 MiB post-rotation ring.
            restarted = comms.CommsTailer(None, conn=conn, ring_path=ring_path)
            self.assertEqual(restarted.last_seq, total_msgs)
            self.assertEqual(restarted.last_msg_seq, total_msgs)
            self.assertEqual(restarted.poll(), [])

            # Bounded snapshot tail reader reads <= COMMS_MAX_BYTES, ignores incomplete leading line,
            # and preserves the newest valid rows including the very latest seq.
            bounded = comms.read_events_tail(ring_path, limit=comms.RING_MAX, max_bytes=comms.COMMS_MAX_BYTES)
            self.assertTrue(bounded)
            self.assertLess(len(bounded), comms.RING_MAX)
            self.assertEqual(bounded[-1]['seq'], total_msgs)
            self.assertEqual([e['seq'] for e in bounded[-5:]], list(range(total_msgs - 4, total_msgs + 1)))

    def test_historical_from_handle_preserves_observed_proof_without_mutating_descriptor_handle(self):
        """#903 a6 finding 1: observed_handle stays additive; original descriptor's routing handle is untouched."""
        conn = _make_orca_db()
        self.addCleanup(conn.close)
        conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_h', 'Historical', 'term_coord_curr')")
        conn.execute("INSERT INTO run_coordinator_handles(run_id, terminal_handle) VALUES ('run_h', 'term_coord_old')")
        conn.execute("INSERT INTO run_coordinator_handles(run_id, terminal_handle) VALUES ('run_h', 'term_coord_curr')")
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec) VALUES ('t_w', 'run_h', 'Worker', 'Role: Builder')")
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, assignee_handle, creator_handle) "
                     "VALUES ('ctx_w', 'run_h', 't_w', 'term_w_curr', 'term_coord_curr')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                     "VALUES ('ctx_w', 'ready', 'term_w_curr', '{\"profile\":\"build-fast\"}')")
        conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, sequence, created_at) "
                     "VALUES ('m_old_coord', 'run_h', 'term_coord_old', 'term_dir', 'old coord', 'status', 1, '2026-12-06T08:01:00Z')")
        conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, sequence, created_at) "
                     "VALUES ('m_curr_coord', 'run_h', 'term_coord_curr', 'term_dir', 'curr coord', 'status', 2, '2026-12-06T08:02:00Z')")
        conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, payload, sequence, created_at) "
                     "VALUES ('m_old_worker', 'run_h', 'term_w_old', 'term_coord_curr', 'old done', 'worker_done', '{\"outcome\":\"succeeded\"}', 3, '2026-12-06T08:03:00Z')")
        conn.execute("INSERT INTO message_dispatch_provenance(message_id, dispatch_id, task_id) VALUES ('m_old_worker', 'ctx_w', 't_w')")
        conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, sequence, created_at) "
                     "VALUES ('m_curr_worker', 'run_h', 'term_w_curr', 'term_coord_curr', 'curr status', 'status', 4, '2026-12-06T08:04:00Z')")
        conn.execute("INSERT INTO message_dispatch_provenance(message_id, dispatch_id, task_id) VALUES ('m_curr_worker', 'ctx_w', 't_w')")
        conn.execute("INSERT INTO messages(id, run_id, from_handle, to_handle, subject, type, sequence, created_at) "
                     "VALUES ('m_legacy_run', 'run_h', 'run:run_h', 'term_dir', 'legacy run', 'status', 5, '2026-12-06T08:05:00Z')")
        conn.commit()

        resolver = comms.NodeResolver([{'role': 'director', 'terminal_handle': 'term_dir'}])
        tailer = comms.CommsTailer(None, conn=conn, resolver=resolver)
        by_id = {e['id']: e for e in tailer.poll()}

        # Original descriptor handle remains the resolved current routing handle; observed_handle is additive.
        self.assertEqual(by_id['m_old_coord']['from']['handle'], 'term_coord_curr')
        self.assertEqual(by_id['m_old_coord']['from']['observed_handle'], 'term_coord_old')
        self.assertEqual(by_id['m_curr_coord']['from']['handle'], 'term_coord_curr')
        self.assertEqual(by_id['m_curr_coord']['from']['observed_handle'], 'term_coord_curr')
        self.assertEqual(by_id['m_old_worker']['from']['handle'], 'term_w_curr')
        self.assertEqual(by_id['m_old_worker']['from']['observed_handle'], 'term_w_old')
        self.assertEqual(by_id['m_curr_worker']['from']['handle'], 'term_w_curr')
        self.assertEqual(by_id['m_curr_worker']['from']['observed_handle'], 'term_w_curr')
        self.assertEqual(by_id['m_legacy_run']['from']['observed_handle'], '')

    def test_live_roster_prefers_newer_live_dispatch_over_gone_on_same_handle_and_prioritizes_live_before_limit(self):
        """Issue #943: a gone dispatch never blocks or truncates a newer live dispatch on the same handle."""
        conn = _make_orca_db()
        self.addCleanup(conn.close)
        conn.execute('ALTER TABLE dispatch_contexts ADD COLUMN assignee_pane_key TEXT')
        conn.execute('ALTER TABLE dispatch_contexts ADD COLUMN process_incarnation TEXT')
        conn.execute("INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_943', 'Issue 943', 'term_coord')")
        # Older gone dispatch on term_w_shared + newer working dispatch on term_w_shared + sole gone on term_sole_gone
        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status) VALUES ('t_old', 'run_943', '[issue-943:a1] Old build', 'Role: Builder', 'dispatched')")
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at, assignee_pane_key, process_incarnation) "
                     "VALUES ('ctx_old', 'run_943', 't_old', 'dispatched', 'term_coord', 'term_w_shared', '2026-12-09T01:00:00Z', 'tab1:l1', 'pty1:inc1')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options, runtime_epoch, worktree_id) "
                     "VALUES ('ctx_old', 'ready', 'term_w_shared', '{}', 'rt_943', 'wt_943')")
        conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_old', 'gone')")

        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status) VALUES ('t_new', 'run_943', '[issue-943:a2] New build', 'Role: Builder', 'dispatched')")
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at, assignee_pane_key, process_incarnation) "
                     "VALUES ('ctx_new', 'run_943', 't_new', 'dispatched', 'term_coord', 'term_w_shared', '2026-12-09T01:05:00Z', 'tab1:l1', 'pty1:inc1')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options, runtime_epoch, worktree_id) "
                     "VALUES ('ctx_new', 'ready', 'term_w_shared', '{}', 'rt_943', 'wt_943')")
        conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_new', 'working')")

        conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status) VALUES ('t_sole', 'run_943', '[issue-943:a3] Departed worker', 'Role: Reviewer', 'dispatched')")
        conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                     "VALUES ('ctx_sole', 'run_943', 't_sole', 'dispatched', 'term_coord', 'term_sole_gone', '2026-12-09T01:02:00Z')")
        conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                     "VALUES ('ctx_sole', 'ready', 'term_sole_gone', '{}')")
        conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_sole', 'gone')")
        conn.commit()

        resolver = comms.NodeResolver()
        agents, proofs = comms._live_roster_with_proofs(conn, resolver)
        by_did = {a['dispatch_id']: a for a in agents}
        self.assertNotIn('ctx_old', by_did, 'gone dispatch superseded by live dispatch on same handle must be excluded')
        self.assertIn('ctx_new', by_did)
        self.assertEqual(by_did['ctx_new']['state'], 'working')
        self.assertIn('ctx_sole', by_did, 'sole gone dispatch remains visible for departure fencing')
        self.assertEqual(by_did['ctx_sole']['state'], 'gone')
        new_idx = next(str(i) for i, a in enumerate(agents) if a['dispatch_id'] == 'ctx_new')
        self.assertIn(new_idx, proofs)

        # Even when > ROSTER_MAX stale gone dispatches exist, live dispatches are never crowded out.
        with patch.object(comms, 'ROSTER_MAX', 3):
            for idx in range(5):
                cid = f'ctx_stale_{idx}'
                conn.execute("INSERT INTO tasks(id, run_id, task_title, spec, status) VALUES (?, 'run_943', ?, 'Role: Builder', 'dispatched')",
                             (f't_stale_{idx}', f'Stale {idx}'))
                conn.execute("INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                             "VALUES (?, 'run_943', ?, 'dispatched', 'term_coord', ?, ?)",
                             (cid, f't_stale_{idx}', f'term_stale_{idx}', f'2026-12-08T00:0{idx}:00Z'))
                conn.execute("INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES (?, 'ready', ?, '{}')",
                             (cid, f'term_stale_{idx}'))
                conn.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES (?, 'gone')", (cid,))
            conn.commit()
            capped_agents, _ = comms._live_roster_with_proofs(conn, resolver)
            self.assertIn('ctx_new', {a['dispatch_id'] for a in capped_agents})


if __name__ == '__main__':
    unittest.main()
