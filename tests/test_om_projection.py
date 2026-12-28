"""Mocked tests for unified pre-warmed /om projection (FB-13, FB-19, FB-9, FF-4)."""
from __future__ import annotations

import asyncio
import datetime
import json
import os
import pathlib
import socket
import stat
import subprocess
import tempfile
import types
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import support  # noqa: F401
import om_settings
from om_core import GITHUB_USER, HOME, OWNER as LINUX_USER, PREVIEW_DOMAIN, TIME_ZONE
from om_work import projection as proj
from om_browser_ui import server as ui_server


def setUpModule():
    root = pathlib.Path(unittest.enterModuleContext(tempfile.TemporaryDirectory()))
    unittest.enterModuleContext(patch('om_roles_thin.CLAUDE_STATUS_DIR', root / 'status'))
    # Keep projection size independent of revisions to roles in the installed guide.
    catalogue = [
        {'role': role, 'route': route, 'owns': owns}
        for role, route, owns in (
            ('OM Hermes', 'Hermes', 'Routes messages and answers routine questions.'),
            ('Director', 'Claude Opus', 'Directs work across repositories and handles owner requests.'),
            ('Repository lead', 'Claude Sonnet', 'Reviews candidates and owns delivery for a repository.'),
            ('Coordinator', 'Codex Sol or Gemini Neon', 'Runs one issue, coordinates workers and reports evidence.'),
            ('Workers and reviewers', 'Role profile', 'Implement or review a bounded assignment.'),
            ('Analyst', 'Claude Opus or Gemini Neon', 'Evaluates evidence and proposes decisions.'),
            ('OS and monitor', 'OS services', 'Route events and report status.'),
            ('Owner', 'Direct', 'Decides priorities and approves owner-only actions.'),
        )
    ]
    unittest.enterModuleContext(patch('om_work.board.role_catalogue', return_value=catalogue))


class PriorityQueuePublicationTests(unittest.TestCase):
    def test_published_queue_ages_on_both_views(self):
        start = 1_800_000_000
        queue = {'rows': [{'work': '#968', 'position': 1, 'priority': 'now', 'reason': 'waiting for slot'}],
                 'observed_at': start, 'stale': False}
        with tempfile.TemporaryDirectory() as directory:
            publication = pathlib.Path(directory) / 'om.json'
            publication.write_text(json.dumps({'schema': proj.SCHEMA, 'generated_at': start + 850,
                                               'board': {'priority_queue': queue},
                                               'tabs': {'agents': {'priority_queue': queue}}}))
            fresh = proj.read_published(publication, now=start + 900)
            stale = proj.read_published(publication, now=start + 901)
        self.assertFalse(fresh['board']['priority_queue']['stale'])
        self.assertFalse(fresh['tabs']['agents']['priority_queue']['stale'])
        self.assertTrue(stale['board']['priority_queue']['stale'])
        self.assertTrue(stale['tabs']['agents']['priority_queue']['stale'])
        self.assertFalse(stale['expired'])

    def test_owed_follow_up_deadline_and_delivery_invalidate_the_published_board(self):
        from om_admin_store import Store
        from om_telegram_results import FOLLOW_UP_READ_GAP, FOLLOW_UP_SECONDS, ResultStore
        from om_work import board

        now = 1_800_000_000
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            store = Store(root / 'admin', root / 'anchor')
            store.init()
            admin = types.SimpleNamespace(store=store, registered=('os',))
            results = ResultStore(store.root / 'telegram-results')
            path = root / 'om.json'
            with patch('om_telegram_results.time.time', return_value=now):
                results.record('tg-part', 'The build passed.', reply_to=77, follow_up_owed=True)
                results.record('tg-final', 'The release is ready.', reply_to=77)
            due = now + FOLLOW_UP_SECONDS

            def build(admin, _cache, at, *, last_follow_up_threads=(), **_options):
                observed = board.view(admin, now=at, part='page', initial=True,
                                      last_follow_up_threads=last_follow_up_threads)
                page = board.page_reply(observed, headroom=proj._READBACK_HEADROOM)
                return {'text': 'OS status', 'board': page,
                        'now': proj._build_fitted_now(page, at, budget=board.REPLY_BYTES - proj._READBACK_HEADROOM)}

            def publish(at, *, force=False):
                return proj.publish(admin, publish_path=path, state_dir=root / 'monitor', now=at,
                                    force=force, pod_dir=root / 'pod', pod_config=root / 'pod.yaml',
                                    orca_db=root / 'orca.db', refresh_status=False)['status']

            with patch.object(board, '_cached', return_value=({'work': []}, due - 10)), \
                 patch.object(proj, '_default_build', side_effect=build):
                self.assertEqual(publish(due - 2), 'generated')
                self.assertEqual(publish(due - 1), 'unchanged')
                self.assertEqual(publish(due), 'generated')
                row, = proj.read_published(path, now=due)['board']['work']
                self.assertEqual(row['id'], 'owed-follow-up:77')
                damaged = results.root / 'tg-part.json'
                good = damaged.read_bytes()
                damaged.write_text('{"truncated":')
                self.assertEqual(publish(due + 1), 'generated')
                publication = proj.read_published(path, now=due + 1)
                self.assertTrue(publication['fingerprint'].startswith('incomplete:'))
                self.assertIn(row, publication['board']['work'])
                self.assertIn(FOLLOW_UP_READ_GAP, publication['board']['build'][0]['gaps'])
                damaged.write_bytes(good)
                crowded = [{'id': f'os#{i}', 'number': i, 'repo': 'os',
                            'lane': 'now', 'title': 'Busy work item ' * 15} for i in range(1, 50)]
                with patch.object(board, '_cached', return_value=({'work': crowded}, due - 10)), \
                     patch.object(board, 'REPLY_BYTES', 18_000), \
                     patch.object(ResultStore, 'overdue_follow_ups',
                                  side_effect=[{'tg-part': 77}, ValueError('late read failed')]):
                    self.assertEqual(publish(due + 2, force=True), 'generated')
                    publication = proj.read_published(path, now=due + 2)
                    self.assertTrue(publication['fingerprint'].startswith('incomplete:'))
                    self.assertTrue(any('work omitted to fit' in gap
                                        for gap in publication['board']['build'][0]['gaps']))
                    for field, compact in (('board', True), ('now', False)):
                        view = publication[field]
                        self.assertIn(FOLLOW_UP_READ_GAP, view['build'][0]['gaps'])
                        self.assertLessEqual(board._wire(view, compact=compact), board.REPLY_BYTES)
                        self.assertIn(row['id'], {item['id'] for item in view['work']})
                results.acknowledge('tg-final', 'sent', delivered_reply_to=77)
                self.assertEqual(publish(due + 3), 'generated')
                self.assertEqual(proj.read_published(path, now=due + 3)['board']['work'], [])

    def test_queue_carries_omissions_inside_final_reply_budget(self):
        from om_work import board as ob

        view = {'build': {}, 'priority_queue': {'rows': [{'work': '#968', 'reason': 'waiting for slot'}] * 10,
                                                'omitted': 3}}
        proj._fit_priority_queue(view, field='tab', headroom=40, budget=300)
        self.assertLessEqual(ob._wire(view, field='tab') + 40, 300)
        self.assertEqual(len(view['priority_queue']['rows']) + view['priority_queue']['omitted'], 13)


    def test_publish_fits_priority_after_shaping_without_reusing_now_space(self):
        from om_work import board as ob

        now = 1_800_000_000
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            queue = {'rows': [{'work': '#968', 'reason': 'waiting for slot'}] * 12,
                     'observed_at': now, 'omitted': 1}
            (root / 'watch.json').write_text(json.dumps({'priority_queue': queue}))
            publication = root / 'om.json'
            admin = types.SimpleNamespace(store=types.SimpleNamespace(root=root))
            board = {'build': [{}], 'body': 'x' * (ob.REPLY_BYTES - 380)}
            original_now = {'build': [{}], 'work': [{'id': str(i)} for i in range(10)]}

            def builder(*args, **kwargs):
                return {'board': dict(board), 'now': dict(original_now),
                        'tabs': {'agents': {'agents': [], 'build': {}}}}

            proj.publish(admin, publish_path=publication, state_dir=root, now=now,
                         builder=builder, force=True, fingerprint_parts=([], {}, []), cached_inputs={})
            doc = proj.read_published(publication, now=now + 1)
        self.assertEqual(doc['now']['work'], original_now['work'])
        self.assertNotIn('priority_queue', doc['now'])
        projected = doc['board']['priority_queue']
        self.assertEqual(len(projected['rows']) + projected['omitted'], 13)
        self.assertGreater(projected['omitted'], 1)
        self.assertLessEqual(ob._wire(doc['board'], compact=True), ob.REPLY_BYTES)


class ModelChipAndPoolTests(unittest.TestCase):
    def test_pool_of_maps_exact_four_pools(self):
        self.assertEqual(proj.pool_of('claude', 'claude-opus-5-5'), 'claude-max')
        self.assertEqual(proj.pool_of('codex', 'gpt-6.2-sol'), 'codex')
        self.assertEqual(proj.pool_of('antigravity', 'gemini-4-neon-high'), 'agy-gemini')
        self.assertEqual(proj.pool_of('antigravity', 'claude-opus-5-5-high'), 'agy-claude')
        self.assertEqual(proj.pool_of('antigravity', 'claude-sonnet-5-5-high'), 'agy-claude')
        self.assertEqual(proj.pool_of('agy', 'claude-opus-5-5-medium'), 'agy-claude')
        self.assertEqual(proj.pool_of('unknown', ''), '')

    def test_model_chip_preserves_effort_for_agy_claude_and_neon(self):
        # FB-19: AGY Claude wire ids carry effort as suffix and must NOT drop it.
        self.assertEqual(proj.model_chip('claude-opus-5-5-high', ''), 'opus 5.5 · high')
        self.assertEqual(proj.model_chip('claude-sonnet-5-5-medium', ''), 'sonnet 5.5 · medium')
        self.assertEqual(proj.model_chip('gemini-4-neon-high', ''), 'gemini 4 neon · high')
        self.assertEqual(proj.model_chip('gemini-4-neon-xhigh', ''), 'gemini 4 neon · xhigh')
        self.assertEqual(proj.model_chip('gpt-6.2-sol', 'medium'), 'sol 6.2 · medium')
        self.assertEqual(proj.model_chip('claude-opus-5-5', 'high'), 'opus 5.5 · high')

    def test_1288_new_and_retired_models_keep_name_and_pool(self):
        for agent, model, effort, chip, pool in (
            ('antigravity', 'gemini-helium-high', '', 'gemini helium · high', 'agy-gemini'),
            ('antigravity', 'gemini-helium', 'medium', 'gemini helium · medium', 'agy-gemini'),
            ('claude', 'claude-opus-5-6', 'high', 'opus 5.6 · high', 'claude-max'),
            ('claude', 'claude-sonnet-5-6', 'low', 'sonnet 5.6 · low', 'claude-max'),
            ('antigravity', 'claude-opus-5-5-medium', '', 'opus 5.5 · medium', 'agy-claude'),
            ('claude', 'claude-opus-5-5', 'medium', 'opus 5.5 · medium', 'claude-max'),
            ('claude', 'claude-haiku-5-5', 'low', 'haiku 5.5 · low', 'claude-max'),
            ('antigravity', 'gemini-4-hydrogen-high', '', 'gemini 4 hydrogen · high', 'agy-gemini'),
            ('codex', 'gpt-6.1-terra', 'high', 'terra 6.1 · high', 'codex'),
            ('codex', 'gpt-6-luna', 'low', 'luna 6 · low', 'codex'),
        ):
            with self.subTest(model=model):
                row = proj.enrich_agent_row({'agent': agent, 'model': model, 'effort': effort})
                self.assertEqual((row['model_short'], row['pool']), (chip, pool))
        # An Orca tab title carries only the short name or the full ID.
        for model in ('helium', 'gemini-helium', 'hydrogen'):
            with self.subTest(tab=model):
                row = proj.enrich_agent_row({'agent': 'antigravity', 'model': model, 'effort': 'med',
                                             'model_source': 'Orca live tab'})
                self.assertEqual(row['pool'], 'agy-gemini')

    def test_enrich_agent_row_sets_explicit_agent_model_effort_pool(self):
        row = proj.enrich_agent_row({'agent': 'agy', 'model': 'claude-opus-5-5-high', 'effort': ''})
        self.assertEqual(row['agent'], 'antigravity')
        self.assertEqual(row['model'], 'claude-opus-5-5-high')
        self.assertEqual(row['effort'], 'high')
        self.assertEqual(row['pool'], 'agy-claude')
        self.assertEqual(row['model_short'], 'opus 5.5 · high')

    def test_enrich_agent_row_leaves_unknown_antigravity_pool_unset(self):
        row = proj.enrich_agent_row({'agent': 'antigravity', 'model': ''})
        self.assertEqual((row['model'], row['effort'], row['pool']), ('', '', ''))
        prior_row = {'agent': 'antigravity', 'model': 'custom', 'effort': 'high', 'model_source': 'Orca live tab'}
        self.assertEqual(proj.enrich_agent_row(prior_row)['pool'], '')
        self.assertEqual(proj.enrich_agent_row(dict(prior_row, model='gemini-custom'))['pool'], '')
        self.assertEqual(proj.enrich_agent_row(dict(prior_row, model='claude-opus-custom'))['pool'], '')
        self.assertEqual(proj.enrich_agent_row(dict(prior_row, model='gemini-4-neon'))['pool'], 'agy-gemini')

    def test_antigravity_dispatches_by_pool_counts_gemini_and_claude_separately(self):
        now = 1_764_150_000.0
        agents = [
            {'agent': 'antigravity', 'model': 'gemini-4-neon-high', 'last_output_at': now - 60},
            {'agent': 'antigravity', 'model': 'gemini-4-neon-low', 'last_output_at': now - 120},
            {'agent': 'antigravity', 'model': 'claude-opus-5-5-high', 'last_output_at': now - 30},
            {'agent': 'claude', 'model': 'claude-opus-5-5', 'last_output_at': now - 10},
        ]
        counts = proj.antigravity_dispatches_by_pool(agents, now)
        self.assertEqual(counts, {'agy-gemini': 2, 'agy-claude': 1, 'total': 3})

    def test_read_paused_agents_accepts_agents_and_pools(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = pathlib.Path(tmp) / 'config.yaml'
            cfg.write_text('paused_agents: [agy-gemini, codex]\n', encoding='utf-8')
            self.assertEqual(proj.read_paused_agents(cfg), ['agy-gemini', 'codex'])

    def test_pod_config_lists_read_the_mapping_pod_writes_and_block_lists(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = pathlib.Path(tmp) / 'config.yaml'
            cfg.write_text("review_agents: [codex]\npaused_agents:\n  codex: Codex weekly 0%; j3w1: paused until 'resume codex'\n"
                           "soft_drained_agents:\n  agy-claude: weekly 15%\n  # a comment\n  claude: drain\nother: 1\n"
                           "  nested: [x]\n", encoding='utf-8')
            self.assertEqual(proj.read_paused_agents(cfg), ['codex'])
            self.assertEqual(proj.read_soft_drained_agents(cfg), ['agy-claude', 'claude'])
            cfg.write_text('paused_agents:\n  - antigravity\n  - not-an-agent\n', encoding='utf-8')
            self.assertEqual(proj.read_paused_agents(cfg), ['antigravity'])
            self.assertEqual(proj.read_soft_drained_agents(cfg), [])

    def test_read_pod_holds_and_workboard_usage_project_active_hold_reason_and_until(self):
        import datetime as dt

        now = dt.datetime(2026, 12, 4, 19, 17, 52, tzinfo=dt.timezone.utc).timestamp()
        active_until = '2026-12-04T19:47:52Z'
        expired_until = '2026-12-04T19:00:00Z'
        with tempfile.TemporaryDirectory() as tmp:
            cfg = pathlib.Path(tmp) / 'config.yaml'
            cfg.write_text(
                'paused_agents:\n'
                f'  agy-gemini: owner=om-quota agy 5-hour window empty ttl=1800 until={active_until}\n'
                f'  agy-claude: owner=om-quota agy 5-hour window empty ttl=600 until={expired_until}\n'
                'soft_drained_agents:\n'
                '  codex: owner=om-quota quota drain\n',
                encoding='utf-8',
            )
            holds = proj.read_pod_holds(cfg, now=now)
            self.assertEqual(holds['paused_agents'], ['agy-gemini'])
            self.assertEqual(holds['expired_paused'], {'agy-claude'})
            self.assertEqual(holds['paused_meta']['agy-gemini'], {
                'agent': 'agy-gemini',
                'owner': 'om-quota',
                'reason': 'agy 5-hour window empty',
                'until': active_until,
                'ttl': 1800,
            })
            self.assertEqual(holds['soft_drained_agents'], ['codex'])
            self.assertEqual(holds['soft_drained_meta']['codex']['reason'], 'quota drain')

            snap = {
                'ok': True, 'state': 'ok', 'stale': False, 'read_at': now,
                'providers': {'antigravity': {'state': 'ok', 'available': True, 'stale': False, 'source': 'agy-usage'}},
                'pools': {
                    'agy-gemini': {'state': 'ok', 'available': True, 'stale': False, 'source': 'agy-usage'},
                    'agy-claude': {'state': 'ok', 'available': True, 'stale': False, 'source': 'agy-usage'},
                },
            }
            usage = proj.workboard_usage(
                snap, None, now,
                paused_agents=holds['paused_agents'],
                soft_drained_agents=holds['soft_drained_agents'],
                paused_meta=holds['paused_meta'],
                soft_drained_meta=holds['soft_drained_meta'],
            )
            agy = next(p for p in usage['providers'] if p['provider'] == 'antigravity')
            self.assertTrue(agy['pools']['agy-gemini']['paused'])
            self.assertEqual(agy['pools']['agy-gemini']['holds'], [{
                'state': 'paused',
                'scope': 'pool',
                'target': 'agy-gemini',
                'owner': 'om-quota',
                'reason': 'agy 5-hour window empty',
                'until': active_until,
            }])
            self.assertFalse(agy['pools']['agy-claude']['paused'])
            self.assertEqual(agy['pools']['agy-claude']['holds'], [])

            overlapping = proj.workboard_usage(
                snap, None, now, paused_agents=holds['paused_agents'], paused_meta=holds['paused_meta'],
                soft_drained_agents=['antigravity'],
                soft_drained_meta={'antigravity': {'reason': 'maintenance'}},
            )
            agy = next(p for p in overlapping['providers'] if p['provider'] == 'antigravity')
            self.assertEqual(
                [(hold['target'], hold['state'], hold['reason']) for hold in agy['pools']['agy-gemini']['holds']],
                [('agy-gemini', 'paused', 'agy 5-hour window empty'), ('antigravity', 'soft_drained', 'maintenance')],
            )


class PublishFingerprintAndCacheTests(unittest.TestCase):
    def test_full_board_publishes_pod_queue_facts_beside_global_pause(self):
        from dataclasses import replace

        import om_admin_store as st
        import om_core as c
        from om_work import board as ob
        from om_work import status
        import om_orca_quota as quota
        from test_om_board import NOW, by_id, readings

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            admin = types.SimpleNamespace(store=store, registered=())
            config = root / '.config/pod/config.yaml'
            config.parent.mkdir(parents=True)
            config.write_text('paused_agents:\n  codex: Weekly quota exhausted\n', encoding='utf-8')
            objective, pending, *_ = readings()('pod')
            item = dict(ob._pod_item(objective), terminal='term_fixture', incarnation='inc-fixture')
            report = dict(item=item, state='blocked', reason='Waiting for the test environment.', updated_at=NOW - 60)
            read = readings(pod=[objective, pending], **{'idle-reports': {item['id']: report}})
            read.idle_sender = Mock(return_value=True)
            monitor = root / 'monitor'
            status.refresh(admin, now=NOW, read=read, root=monitor)

            path = root / 'om/om.json'
            with (patch.object(c, 'HOME', root),
                  patch.object(ob, '_pod_inventory', return_value=[objective, pending]) as inventory,
                  patch.object(ob, '_recovery_row', return_value=(None, '')),
                  patch.object(quota, 'read_quota', return_value={'read_at': NOW}),
                  patch.object(quota, 'read_daily_usage', return_value=None)):
                proj.publish(admin, publish_path=path, state_dir=monitor, refresh_status=False, now=NOW,
                             pod_dir=config.parent, pod_config=config, orca_db=root / 'absent.db')
                doc = proj.read_published(path, now=NOW + 1)
                for live, expected, missing in (
                    ([], set(), False),
                    ([objective], {'os#183'}, False),
                    ([replace(pending, objective='issue-2051')], set(), True),
                    ([replace(pending, objective='damaged', repository=f'{GITHUB_USER.lower()}--os', problem='log_damaged')],
                     {'os#183', 'os#205'}, True),
                ):
                    with self.subTest(live=live):
                        inventory.return_value = live
                        proj.publish(admin, publish_path=path, state_dir=monitor, refresh_status=False, now=NOW + 2,
                                     pod_dir=config.parent, pod_config=config, orca_db=root / 'absent.db', force=True)
                        updated = proj.read_published(path, now=NOW + 3)['board']
                        updated_rows = by_id(updated['work'])
                        self.assertEqual({row['id'] for row in updated['work'] if row.get('pod_objective')}, expected)
                        self.assertEqual(updated_rows['os#205']['url'],
                                         f'https://github.com/{GITHUB_USER}/os/issues/205')
                        self.assertEqual(updated_rows['os#205']['stage'], 'paused')
                        self.assertIs(updated['build'][0]['pod_inventory_observed'], True)
                        self.assertEqual(any(gap.startswith('Pod: ') for gap in updated['build'][0]['gaps']), missing)
                        self.assertLessEqual(ob._wire(updated, compact=True), ob.REPLY_BYTES)

                status.refresh(admin, now=NOW + 4, read=readings(pod=[]), root=monitor)
                inventory.return_value = []
                proj.publish(admin, publish_path=path, state_dir=monitor, refresh_status=False, now=NOW + 4,
                             pod_dir=config.parent, pod_config=config, orca_db=root / 'absent.db', force=True)
                empty = proj.read_published(path, now=NOW + 5)['board']
                self.assertIs(empty['build'][0]['pod_inventory_observed'], True)
                self.assertIs(empty['build'][0]['pod_hold_reports_observed'], False)
                self.assertFalse(any(row.get('pod_objective') for row in empty['work']))

                # An older published Board remains usable with its ordinary rows and original freshness.
                legacy = json.loads(path.read_bytes())
                for section in ('board', 'now'):
                    build = legacy[section]['build'][0]
                    build.pop('pod_inventory_observed', None)
                    build.pop('pod_hold_reports_observed', None)
                path.write_bytes(st.canonical(legacy))
                legacy_board = proj.read_published(path, now=NOW + 5)['board']
                self.assertFalse(legacy_board['build'][0]['stale'])
                self.assertNotIn('pod_inventory_observed', legacy_board['build'][0])
                self.assertIn('os#362', by_id(legacy_board['work']))

            full = doc['board']
            rows = by_id(full['work'])
            self.assertLessEqual(ob._wire(full, compact=True), ob.REPLY_BYTES)
            self.assertFalse(full['build'][0]['stale'])
            self.assertIs(full['build'][0]['pod_inventory_observed'], True)
            self.assertIs(full['build'][0]['pod_hold_reports_observed'], True)
            self.assertEqual(full['build'][0]['usage']['paused_agents'], ['codex'])
            self.assertNotIn('paused_agents', doc['tabs']['agents']['build'])
            self.assertNotIn('soft_drained_agents', doc['tabs']['agents']['build'])
            self.assertEqual({row['id'] for row in full['work'] if row.get('pod_objective')},
                             {'os#183', 'os#205'})
            self.assertEqual({row['id'] for row in full['work'] if row.get('pod_hold')}, {'os#183'})
            held = rows['os#183']
            rep_short = support.configured_time(
                datetime.datetime.fromtimestamp(NOW - 60, datetime.timezone.utc),
                now=datetime.datetime.fromtimestamp(NOW, datetime.timezone.utc),
            ).short
            self.assertEqual((held['holder'], held['report_reason'], held['report_short']),
                             ('Coordinator', report['reason'], rep_short))
            self.assertEqual(rows['os#205']['stage'], 'paused')
            self.assertNotIn('report_state', rows['os#205'])
            self.assertEqual(rows['os#362']['stage'], 'backlog')
            self.assertNotIn('pod_objective', rows['role:theme/lead'])
            self.assertNotIn(item['terminal'], json.dumps(full))

            aged = proj.read_published(path, now=NOW + 4 + proj.MAX_AGE_S + 1)
            self.assertTrue(aged['board']['build'][0]['stale'])
            self.assertTrue(aged['expired'])

    def test_atomic_publish_sets_exact_mode_under_restrictive_umask(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'om.json'
            old_mask = os.umask(0o077)
            try:
                with patch.object(proj.os, 'geteuid', return_value=1000):
                    proj._atomic_publish(path, {'version': 1})
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
                    path.chmod(0o600)
                    proj._atomic_publish(path, {'version': 2})
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
            finally:
                os.umask(old_mask)
            self.assertEqual(json.loads(path.read_bytes()), {'version': 2})

    def test_resident_board_rebuilds_at_local_midnight(self):
        import om_admin_store as st
        from om_work import board as ob

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            admin = types.SimpleNamespace(store=store, registered=())
            monitor = root / 'monitor'
            monitor.mkdir()
            paths = dict(publish_path=root / 'om/om.json', state_dir=monitor, pod_dir=root / 'pod',
                         pod_config=root / 'pod.yaml', orca_db=root / 'absent.db')
            midnight = proj.dt.datetime(2026, 11, 27, tzinfo=proj.CHINA).timestamp()
            now = midnight - 30
            (monitor / 'om-status.json').write_text(json.dumps({'generated_at': now, 'board': {'work': []}}))

            def build(at):
                unchanged, parts = proj.fingerprint_check(admin, now=at, **paths)
                self.assertIsNone(unchanged)
                self.assertFalse(parts.incomplete)
                return proj.publish(admin, now=at, refresh_status=False, fingerprint_parts=parts, **paths)

            with (patch.object(ob, '_pending_pod_runs'),
                  patch.object(proj, '_read_usage_projection', return_value={'providers': []})):
                first = build(now)
                self.assertIsNotNone(proj.fingerprint_check(admin, now=now + 1, **paths)[0])

                aged = proj.read_published(paths['publish_path'], now=midnight)
                self.assertFalse(aged['expired'])
                self.assertNotEqual(first['fingerprint'], build(midnight)['fingerprint'])

    def test_lab_status_fingerprint_is_bounded_and_does_not_follow_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            root = base / 'status' / 'ce-dev-analysts'
            outside = base / 'outside'
            outside.mkdir(mode=0o700)
            alias = root / ('ws-' + 'b' * 32)
            expected = root / ('ws-' + 'a' * 32)
            with patch('om_roles_thin.CLAUDE_STATUS_DIR', root.parent):
                self.assertEqual(proj._lab_status_tokens(4), (['lab-status:absent'], []))
                root.parent.mkdir(mode=0o700)
                root.symlink_to(outside, target_is_directory=True)
                self.assertEqual(proj._lab_status_tokens(4), (['lab-status'], ['lab-status:inaccessible']))
                with patch('om_roles_thin.CLAUDE_STATUS_DIR', root):
                    self.assertEqual(proj._lab_status_tokens(4), (['lab-status'], ['lab-status:inaccessible']))
                root.unlink()
                expected.mkdir(parents=True, mode=0o700)
                root.chmod(0o700)
                alias.symlink_to(outside, target_is_directory=True)
                (root / 'ws-noncanonical').mkdir()
                (root / ('ws-' + 'c' * 32)).touch()

                tokens, incomplete = proj._lab_status_tokens(4)
                self.assertEqual(incomplete, [])
                self.assertEqual(len(tokens), 2)
                self.assertTrue(tokens[1].startswith(f'lab-status/{expected.name}:'))
                (outside / 'term_elsewhere.analyst').touch()
                (root / 'ws-noncanonical' / 'temp').touch()
                self.assertEqual(proj._lab_status_tokens(4), (tokens, []))
                self.assertEqual(proj._lab_status_tokens(2)[1], ['lab-status:truncated'])

    def test_atomic_lab_receipt_rebuilds_board_and_scoped_agents(self):
        import om_admin_store as st
        import om_coordinator_launch as launch
        from om_work import board
        from om_work import status
        from om_roles_thin import write_status_file

        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            store = st.Store(home / 'admin', home / 'anchor')
            store.init()
            admin = types.SimpleNamespace(store=store, registered=())
            mon = home / 'monitor'
            publish_path = home / 'om/om.json'
            pod = home / 'pod'
            pod.mkdir()
            cfg = home / 'config.yaml'
            cfg.write_text('paused_agents: []\n', encoding='utf-8')
            project, task = 'os', 'agent-map'
            folder = 'df0aecfd-6b6f-4bf3-a710-27735ebc935e'
            instance = 'fa3617e8-c23a-420a-8669-811fd2265396'
            runtime = 'fixture-runtime'
            root = str(home / '.local/share/ce-dev-analysts')
            worktree = f'{folder}::{root}::workspace:{instance}'
            topic = f'{project} · {task}'
            run = ('run_agent-map', 3)
            boot = '11111111-2222-4333-8444-555555555555'
            now = 1_764_150_000.0

            def terminal(handle, agent):
                return {
                    'handle': handle, 'incarnationId': 'inc-' + handle, 'ptyId': 'pty-' + handle,
                    'tabId': 'tab-lab', 'leafId': 'leaf-' + handle, 'worktreeId': worktree,
                    'worktreePath': root, 'executionHostId': 'local', 'connected': True,
                    'orphaned': False, 'agentIdentity': agent, 'lastOutputAt': (now - 10) * 1000,
                }

            analyst = terminal('term_live-analyst', 'antigravity')
            designer = terminal('term_live-designer', 'claude')
            binding = launch.analyst_terminal_binding(analyst)
            objective = launch.analyst_objective_id(root, binding, run[0], task=task, workspace_id=worktree)
            namespace = 'folder-' + folder
            log = pod / 'objectives' / namespace / f'{objective}.jsonl'
            log.parent.mkdir(parents=True)
            log.write_text(json.dumps({
                'kind': 'objective', 'n': 0, 'at': '2026-11-26T10:00:00Z',
                'id': objective, 'repository': namespace, 'worktree': root, 'workspace_kind': 'folder',
                'workspace_id': 'id:' + worktree, 'workspace_instance_id': instance, 'run': run[0],
                'delivery': 'none', 'branch': None, 'target': None, 'pr': None, 'base': None,
            }) + '\n', encoding='utf-8')
            log.chmod(0o600)

            def native_run(rt, handle, *, topic):
                self.assertEqual((rt, handle, topic), (runtime, analyst['handle'], f'{project} · {task}'))
                return run

            read = types.SimpleNamespace(agent_analyst_run=native_run,
                                         agent_terminals=lambda: ([analyst, designer], runtime, True))
            data = {'roles': [], 'orca': {'runtime': runtime, 'worktrees': [], 'truncated': False,
                                          'totalCount': 0, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}}

            def generate(_source, *, now, previous, silent_proofs):
                rows = board._agents(data, set())
                facts = board._agent_facts(read, data, [], [], [], [], {}, now)
                board._apply_agent_facts(rows, facts)
                return {'text': 'OS status status', 'generated_at': now,
                        'board': {'agents': rows, 'work': [], 'releases': []}}

            def refresh(observed_at=now):
                return proj.publish(
                    admin, publish_path=publish_path, state_dir=mon, now=observed_at,
                    pod_dir=pod, pod_config=cfg, orca_db=home / 'orca.db',
                )

            async def request(view, etag=''):
                writer = types.SimpleNamespace(buf=bytearray())
                writer.write = writer.buf.extend

                async def drain():
                    pass
                writer.drain = drain
                req = types.SimpleNamespace(
                    target='/api/om?view=' + view, query={'view': [view]}, has_body=False,
                    header=lambda name, default='': etag if name == 'if-none-match' else default,
                )
                app = ui_server.App.__new__(ui_server.App)
                app.ask = Mock(side_effect=AssertionError('published view must not call the facade'))
                code = await app.api_om(req, writer, {'names': [], 'port': 443})
                headers, _, body = writer.buf.partition(b'\r\n\r\n')
                tag, = [line.removeprefix(b'ETag: ').decode()
                        for line in headers.split(b'\r\n') if line.startswith(b'ETag: ')]
                return code, tag, json.loads(body) if body else None

            with ExitStack() as stack:
                for fixture in (
                    patch('om_core.HOME', home),
                    patch('om_core.uidgid', return_value=(os.getuid(), os.getgid())),
                    patch('om_roles_thin.CLAUDE_STATUS_DIR', home / 'status'),
                    patch.dict(os.environ, {'POD_STATE_HOME': str(pod)}),
                    patch.object(launch, '_is_registered_repo', side_effect=lambda repo: repo == project),
                    patch.object(launch, 'boot_id', return_value=boot),
                    patch.object(launch, 'analyst_provider_matches', return_value=True),
                    patch.object(status, '_relay_public_bot', return_value=None),
                    patch.object(board, '_recovery_row', return_value=(None, None)),
                    patch.object(board, '_view_owner_cards', return_value=None),
                    patch.object(proj, 'cached_sleeping_work', return_value={'total': 0, 'complete': True}),
                    patch.object(proj, '_read_usage_projection', return_value={'providers': [], 'gaps': []}),
                    patch.object(ui_server, 'OM_PROJECTION_PATH', publish_path),
                    patch.object(proj.time, 'time', return_value=now),
                    patch.object(subprocess, 'Popen', side_effect=AssertionError('no native processes in this fixture')),
                ):
                    stack.enter_context(fixture)
                builder = stack.enter_context(patch.object(status, 'generate', side_effect=generate))
                path = launch.analyst_status_path(root, analyst['handle'], workspace_id=worktree)
                other = launch.designer_status_path(root, designer['handle'], workspace_id=worktree)
                fp = {
                    'analysts_project_id': folder, 'workspace_id': worktree,
                    'workspace_instance_id': instance, 'workspace_selector': 'id:' + worktree,
                    'project': project, 'task': task, 'topic': topic,
                    'placement': [instance, folder, worktree],
                }
                record = launch._analyst_launch_record(
                    binding, {'pid': 4242, 'start_ticks': '9999'},
                    {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'high'}, {}, fp,
                    dispatcher_role='director', analyst_scope='single-repo', run_binding=run,
                    objective_id=objective, topic_title='Previous topic',
                )
                write_status_file(path, st.canonical(record))
                write_status_file(other, st.canonical({
                    'schema': launch.DESIGNER_RECORD_SCHEMA, 'role': 'designer', 'source': 'launched',
                    'topology': 'same_folder', 'workspace_kind': 'folder', 'analysts_project_id': folder,
                    'workspace_instance_id': instance, 'studied_repo': project, 'task_slug': task,
                    'parent': 'analyst:' + analyst['handle'], 'parent_worktree': root, 'parent_terminal': binding,
                    'parent_run': run[0], 'parent_run_generation': run[1], 'placement': [instance, worktree, instance],
                    'terminal': launch.analyst_terminal_binding(designer), 'boot_id': boot,
                    'profile': launch.DESIGNER_PROFILE, 'assignment': 'a1', 'task': 'task_designer',
                    'dispatch': 'ctx_designer', 'route': 'claude/claude-opus-4-6/high',
                }))

                first = refresh()
                self.assertEqual(first['status'], 'generated')
                views = {view: asyncio.run(request(view)) for view in ('board', 'agents', 'usage')}
                with patch.object(launch, '_read_folder_status_entry', side_effect=AssertionError('metadata only')):
                    unchanged = refresh(now + 30)
                self.assertEqual((unchanged['status'], unchanged['etag']), ('unchanged', first['etag']))
                builder.assert_called_once()
                for view, (_, etag, _) in views.items():
                    self.assertEqual(asyncio.run(request(view, etag))[0], 304)

                write_status_file(path, st.canonical(dict(record, topic_title='Updated “Lab” topic')))
                second = refresh()
                self.assertEqual(second['status'], 'generated')
                self.assertNotEqual(second['fingerprint'], first['fingerprint'])
                self.assertNotEqual(second['etag'], first['etag'])
                self.assertEqual(builder.call_count, 2)
                self.assertEqual(refresh()['status'], 'unchanged')

                for view, key in (('board', 'board'), ('agents', 'tab')):
                    _, old_tag, old_doc = views[view]
                    code, new_tag, new_doc = asyncio.run(request(view, old_tag))
                    self.assertEqual(code, 200)
                    self.assertNotEqual(new_tag, old_tag)
                    old_rows, new_rows = old_doc[key]['agents'], new_doc[key]['agents']
                    self.assertEqual({row['role'] for row in old_rows}, {'analyst', 'designer'})
                    self.assertEqual([row['topic_title'] for row in old_rows], ['Previous topic'] * 2)
                    self.assertEqual(new_rows, [dict(row, topic_title='Updated “Lab” topic') for row in old_rows])
                self.assertEqual(asyncio.run(request('usage', views['usage'][1]))[0], 304)

    def test_unchanged_inputs_skip_rebuild_with_zero_subprocesses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store_dir = root / 'admin'
            store_dir.mkdir()
            (store_dir / 'state.json').write_text('{"mode":"normal","epoch":1}\n')
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            publish_path = root / 'om/om.json'
            state_dir = root / 'monitor'
            admin = types.SimpleNamespace(store=types.SimpleNamespace(root=store_dir), registered=('os',))
            builds = []

            def fake_builder(adm, cache, ts):
                builds.append(ts)
                return {
                    'text': 'OS status status ok',
                    'board': {'work': [], 'releases': [], 'agents': [
                        {'agent': 'antigravity', 'model': 'claude-opus-5-5-high', 'effort': ''}],
                        'steps': [], 'build': [{'stale': False}]},
                    'now': {'work': [], 'releases': [], 'agents': [], 'steps': [], 'build': [{'stale': False}]},
                    'tabs': {'agents': {'build': {'stale': False}, 'agents': [
                        {'agent': 'antigravity', 'model': 'gemini-4-neon-high', 'effort': ''}]}},
                    'first': {'seen': '10:00', 'stale': False, 'total': 0, 'rows': []},
                }

            now = 1_764_150_000.0
            orca_db = root / 'orca/orchestration.db'
            pod_cfg = root / 'pod-config.yaml'
            first = proj.publish(admin, publish_path=publish_path, state_dir=state_dir, now=now,
                                 builder=fake_builder, pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db)
            self.assertEqual(first['status'], 'generated')
            self.assertFalse(first['skipped'])
            self.assertEqual(len(builds), 1)
            # Second tick with unchanged inputs: zero rebuild, zero Popen!
            with patch.object(subprocess, 'Popen', side_effect=AssertionError('no Popen on unchanged fingerprint')):
                second = proj.publish(admin, publish_path=publish_path, state_dir=state_dir, now=now + 60,
                                      builder=fake_builder, pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db)
            self.assertEqual(second['status'], 'unchanged')
            self.assertTrue(second['skipped'])
            self.assertEqual(len(builds), 1)
            # Mutate input -> fingerprint changes -> rebuilds!
            (store_dir / 'state.json').write_text('{"mode":"normal","epoch":2}\n')
            third = proj.publish(admin, publish_path=publish_path, state_dir=state_dir, now=now + 65,
                                 builder=fake_builder, pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db)
            self.assertEqual(third['status'], 'generated')
            self.assertFalse(third['skipped'])
            self.assertEqual(len(builds), 2)
            # Published file carries explicit agent/model/effort/pool on every agent row!
            doc = proj.read_published(publish_path, now=now + 70)
            self.assertFalse(doc['stale'])
            self.assertEqual(doc['board']['agents'][0]['pool'], 'agy-claude')
            self.assertEqual(doc['board']['agents'][0]['effort'], 'high')
            self.assertEqual(doc['tabs']['agents']['agents'][0]['pool'], 'agy-gemini')
            # Staleness contract: after MAX_AGE_S (360s), stale flips to True!
            stale_doc = proj.read_published(publish_path, now=now + 65 + proj.MAX_AGE_S + 10)
            self.assertTrue(stale_doc['stale'])
            self.assertTrue(stale_doc['board']['build'][0]['stale'])
            self.assertTrue(stale_doc['tabs']['agents']['build']['stale'])

    def test_sleeping_work_ledger_is_cached_ten_minutes_inside_writer(self):
        cache = {}
        calls = []
        now = 1_764_150_000.0
        def fake_ledger(repos, **kw):
            calls.append(list(repos))
            return {'total': 2, 'to_land': 1, 'orphans': 1, 'stale_base': 0, 'merged': 0,
                    'complete': True, 'failed_repos': [], 'rows': []}
        first = proj.cached_sleeping_work(['os'], cache, now, builder=fake_ledger)
        second = proj.cached_sleeping_work(['os'], cache, now + 300, builder=fake_ledger)
        third = proj.cached_sleeping_work(['os'], cache, now + 601, builder=fake_ledger)
        self.assertEqual(len(calls), 2)
        self.assertEqual(first, second)
        self.assertEqual(first, third)

    def test_sleeping_work_summary_uses_core_dev_root_by_default(self):
        import om_core as c

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            dev_root = root / 'dev'
            wt_root = root / 'worktrees'
            repo = dev_root / 'demo'
            wt = wt_root / 'demo' / 't1'
            repo.mkdir(parents=True)
            wt.parent.mkdir(parents=True)
            git_env = {
                'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
                'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
                'HOME': str(root), 'PATH': '/usr/bin:/bin',
            }
            subprocess.check_call(['git', 'init', '-b', 'main', str(repo)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            (repo / 'README.md').write_text('base\n', encoding='utf-8')
            subprocess.check_call(['git', '-C', str(repo), 'add', 'README.md'], env=git_env)
            subprocess.check_call(['git', '-C', str(repo), 'commit', '-m', 'init'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            subprocess.check_call(['git', '-C', str(repo), 'worktree', 'add', '-b', 'feat-t1', str(wt)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            (wt / 'change.txt').write_text('ahead\n', encoding='utf-8')
            subprocess.check_call(['git', '-C', str(wt), 'add', 'change.txt'], env=git_env)
            subprocess.check_call(['git', '-C', str(wt), 'commit', '-m', 'ahead'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)

            with patch.object(c, 'DEV_ROOT', dev_root), patch.object(c, 'WORKTREES', wt_root):
                orphan = proj.sleeping_work_summary(['demo'])
                tracked = proj.sleeping_work_summary(['demo'], open_worktrees={str(wt)})

            self.assertEqual(orphan['total'], 1)
            self.assertEqual(orphan['orphans'], 1)
            self.assertEqual(orphan['to_land'], 0)
            self.assertEqual(orphan['rows'][0]['worktree'], 't1')
            self.assertEqual(orphan['rows'][0]['verdict'], 'orphan')
            self.assertEqual(tracked['total'], 1)
            self.assertEqual(tracked['to_land'], 1)
            self.assertEqual(tracked['orphans'], 0)
            self.assertEqual(tracked['rows'][0]['verdict'], 'to_land')

    def test_sleeping_work_summary_uncertain_git_states_never_report_merged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            dev_root = root / 'dev'
            wt_root = root / 'worktrees'
            repo = dev_root / 'demo'
            wt_detached = wt_root / 'demo' / 'wt-detached'
            wt_merged = wt_root / 'demo' / 'wt-merged'
            wt_ahead = wt_root / 'demo' / 'wt-ahead'
            repo.mkdir(parents=True)
            wt_detached.parent.mkdir(parents=True)
            git_env = {
                'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
                'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
                'HOME': str(root), 'PATH': '/usr/bin:/bin',
            }
            subprocess.check_call(['git', 'init', '-b', 'main', str(repo)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            (repo / 'README.md').write_text('base\n', encoding='utf-8')
            subprocess.check_call(['git', '-C', str(repo), 'add', 'README.md'], env=git_env)
            subprocess.check_call(['git', '-C', str(repo), 'commit', '-m', 'init'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            # 1. Detached worktree with an unmerged commit
            subprocess.check_call(['git', '-C', str(repo), 'worktree', 'add', '--detach', str(wt_detached)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            (wt_detached / 'detached.txt').write_text('unmerged detached commit\n', encoding='utf-8')
            subprocess.check_call(['git', '-C', str(wt_detached), 'add', 'detached.txt'], env=git_env)
            subprocess.check_call(['git', '-C', str(wt_detached), 'commit', '-m', 'detached work'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            # 2. Truly merged branch worktree (0 ahead of main)
            subprocess.check_call(['git', '-C', str(repo), 'worktree', 'add', '-b', 'feat-merged', str(wt_merged)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            # 3. Unmerged branch worktree (1 ahead of main)
            subprocess.check_call(['git', '-C', str(repo), 'worktree', 'add', '-b', 'feat-ahead', str(wt_ahead)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            (wt_ahead / 'ahead.txt').write_text('ahead\n', encoding='utf-8')
            subprocess.check_call(['git', '-C', str(wt_ahead), 'add', 'ahead.txt'], env=git_env)
            subprocess.check_call(['git', '-C', str(wt_ahead), 'commit', '-m', 'ahead work'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)

            # Real Git run: detached is never reported merged; only feat-merged is merged
            real = proj.sleeping_work_summary(['demo'], dev_root=dev_root, worktrees_root=wt_root)
            by_wt = {r['worktree']: r for r in real['rows']}
            self.assertEqual(real['total'], 3)
            self.assertEqual(real['merged'], 1)
            self.assertEqual(real['orphans'], 1)
            self.assertEqual(real['unknown'], 1)
            self.assertEqual(by_wt['wt-detached']['verdict'], 'detached')
            self.assertIsNone(by_wt['wt-detached']['ahead'])
            self.assertIsNone(by_wt['wt-detached']['behind'])
            self.assertEqual(by_wt['wt-merged']['verdict'], 'merged')
            self.assertEqual(by_wt['wt-ahead']['verdict'], 'orphan')

            real_check_output = subprocess.check_output

            # Failed for-each-ref (CalledProcessError) must never report any worktree as merged
            def fail_for_each_ref(cmd, *args, **kwargs):
                if 'for-each-ref' in cmd:
                    raise subprocess.CalledProcessError(128, cmd)
                return real_check_output(cmd, *args, **kwargs)

            with patch.object(subprocess, 'check_output', side_effect=fail_for_each_ref):
                failed = proj.sleeping_work_summary(['demo'], dev_root=dev_root, worktrees_root=wt_root)
            self.assertEqual(failed['total'], 3)
            self.assertEqual(failed['merged'], 0)
            self.assertEqual(failed['unknown'], 3)
            self.assertTrue(all(r['verdict'] in ('unknown', 'detached') for r in failed['rows']))
            self.assertTrue(all(r['ahead'] is None and r['behind'] is None for r in failed['rows']))

            # Timed-out for-each-ref (TimeoutExpired) must never report any worktree as merged
            def timeout_for_each_ref(cmd, *args, **kwargs):
                if 'for-each-ref' in cmd:
                    raise subprocess.TimeoutExpired(cmd, 3)
                return real_check_output(cmd, *args, **kwargs)

            with patch.object(subprocess, 'check_output', side_effect=timeout_for_each_ref):
                timed_out = proj.sleeping_work_summary(['demo'], dev_root=dev_root, worktrees_root=wt_root)
            self.assertEqual(timed_out['total'], 3)
            self.assertEqual(timed_out['merged'], 0)
            self.assertEqual(timed_out['unknown'], 3)
            self.assertTrue(all(r['verdict'] in ('unknown', 'detached') for r in timed_out['rows']))
            self.assertTrue(all(r['ahead'] is None and r['behind'] is None for r in timed_out['rows']))

            # Missing or unparseable ref in for-each-ref output must never report that branch as merged
            def missing_ref_output(cmd, *args, **kwargs):
                if 'for-each-ref' in cmd:
                    return 'refs/heads/feat-merged\t0 0\nrefs/heads/feat-ahead\tbad-format\n'
                return real_check_output(cmd, *args, **kwargs)

            with patch.object(subprocess, 'check_output', side_effect=missing_ref_output):
                missing = proj.sleeping_work_summary(['demo'], dev_root=dev_root, worktrees_root=wt_root)
            missing_by_wt = {r['worktree']: r for r in missing['rows']}
            self.assertEqual(missing['total'], 3)
            self.assertEqual(missing['merged'], 1)
            self.assertEqual(missing['unknown'], 2)
            self.assertEqual(missing_by_wt['wt-ahead']['verdict'], 'unknown')
            self.assertIsNone(missing_by_wt['wt-ahead']['ahead'])
            self.assertIsNone(missing_by_wt['wt-ahead']['behind'])
            self.assertEqual(missing_by_wt['wt-detached']['verdict'], 'detached')
            self.assertEqual(missing_by_wt['wt-merged']['verdict'], 'merged')

    def test_sleeping_work_summary_preserves_worktrees_when_base_ref_missing_or_rev_parse_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            dev_root = root / 'dev'
            wt_root = root / 'worktrees'
            git_env = {
                'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
                'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
                'HOME': str(root), 'PATH': '/usr/bin:/bin',
            }

            # 1. Repo with only `master` (no main or origin/main): enumerated worktrees preserved as unknown/detached
            no_base = dev_root / 'nobase'
            nb_branch = wt_root / 'nobase' / 'wt-branch'
            nb_detached = wt_root / 'nobase' / 'wt-detached'
            no_base.mkdir(parents=True)
            nb_branch.parent.mkdir(parents=True)
            subprocess.check_call(['git', 'init', '-b', 'master', str(no_base)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            (no_base / 'README.md').write_text('base\n', encoding='utf-8')
            subprocess.check_call(['git', '-C', str(no_base), 'add', 'README.md'], env=git_env)
            subprocess.check_call(['git', '-C', str(no_base), 'commit', '-m', 'init'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            subprocess.check_call(['git', '-C', str(no_base), 'worktree', 'add', '-b', 'feat-x', str(nb_branch)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            subprocess.check_call(['git', '-C', str(no_base), 'worktree', 'add', '--detach', str(nb_detached)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)

            missing_base = proj.sleeping_work_summary(['nobase'], dev_root=dev_root, worktrees_root=wt_root)
            nb_by_wt = {r['worktree']: r for r in missing_base['rows']}
            self.assertEqual(missing_base['total'], 2)
            self.assertEqual(missing_base['unknown'], 2)
            self.assertEqual(missing_base['merged'], 0)
            self.assertEqual(missing_base['orphans'], 0)
            self.assertEqual(missing_base['to_land'], 0)
            self.assertEqual(nb_by_wt['wt-branch']['verdict'], 'unknown')
            self.assertIsNone(nb_by_wt['wt-branch']['ahead'])
            self.assertIsNone(nb_by_wt['wt-branch']['behind'])
            self.assertEqual(nb_by_wt['wt-detached']['verdict'], 'detached')
            self.assertIsNone(nb_by_wt['wt-detached']['ahead'])
            self.assertIsNone(nb_by_wt['wt-detached']['behind'])

            # 2. Repo with `main`, but rev-parse fails or times out: enumerated worktrees preserved as unknown/detached
            repo = dev_root / 'demo'
            wt_ahead = wt_root / 'demo' / 'wt-ahead'
            wt_merged = wt_root / 'demo' / 'wt-merged'
            wt_detached = wt_root / 'demo' / 'wt-detached'
            repo.mkdir(parents=True)
            wt_ahead.parent.mkdir(parents=True)
            subprocess.check_call(['git', 'init', '-b', 'main', str(repo)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            (repo / 'README.md').write_text('base\n', encoding='utf-8')
            subprocess.check_call(['git', '-C', str(repo), 'add', 'README.md'], env=git_env)
            subprocess.check_call(['git', '-C', str(repo), 'commit', '-m', 'init'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            subprocess.check_call(['git', '-C', str(repo), 'worktree', 'add', '-b', 'feat-ahead', str(wt_ahead)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            subprocess.check_call(['git', '-C', str(repo), 'worktree', 'add', '-b', 'feat-merged', str(wt_merged)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            subprocess.check_call(['git', '-C', str(repo), 'worktree', 'add', '--detach', str(wt_detached)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)

            real_check_output = subprocess.check_output
            for exc_factory in (
                lambda cmd: subprocess.CalledProcessError(128, cmd),
                lambda cmd: subprocess.TimeoutExpired(cmd, 2),
            ):
                def fail_rev_parse(cmd, *args, _exc=exc_factory, **kwargs):
                    if 'rev-parse' in cmd:
                        raise _exc(cmd)
                    return real_check_output(cmd, *args, **kwargs)

                with patch.object(subprocess, 'check_output', side_effect=fail_rev_parse):
                    res = proj.sleeping_work_summary(['demo'], dev_root=dev_root, worktrees_root=wt_root)
                by_wt = {r['worktree']: r for r in res['rows']}
                self.assertEqual(res['total'], 3)
                self.assertEqual(res['unknown'], 3)
                self.assertEqual(res['merged'], 0)
                self.assertEqual(by_wt['wt-ahead']['verdict'], 'unknown')
                self.assertEqual(by_wt['wt-merged']['verdict'], 'unknown')
                self.assertEqual(by_wt['wt-detached']['verdict'], 'detached')
                self.assertTrue(all(r['ahead'] is None and r['behind'] is None for r in res['rows']))

    def test_sleeping_work_summary_uses_owner_boundary_when_running_as_root(self):
        import os
        import om_core as c

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            dev_root = root / 'dev'
            wt_root = root / 'worktrees'
            repo = dev_root / 'demo'
            (repo / '.git').mkdir(parents=True)
            wt_land = wt_root / 'demo' / 'wt-land'
            wt_det = wt_root / 'demo' / 'wt-det'
            commit = 'a' * 40
            recorded = []

            def fake_check_output(cmd, *args, **kwargs):
                recorded.append(list(cmd))
                if 'worktree' in cmd:
                    return (
                        f'worktree {repo}\nHEAD {commit}\nbranch refs/heads/main\n\n'
                        f'worktree {wt_land}\nHEAD {commit}\nbranch refs/heads/feat-land\n\n'
                        f'worktree {wt_det}\nHEAD {commit}\ndetached\n'
                    )
                if 'rev-parse' in cmd:
                    if 'refs/remotes/origin/main^{commit}' in cmd:
                        return commit + '\n'
                    raise subprocess.CalledProcessError(1, cmd)
                if 'for-each-ref' in cmd:
                    self.assertIn(f'--format=%(refname)\t%(ahead-behind:{commit})', cmd)
                    return 'refs/heads/feat-land\t2 1\n'
                raise AssertionError(f'unexpected cmd: {cmd}')

            with (patch.object(os, 'geteuid', return_value=0),
                  patch.object(subprocess, 'check_output', side_effect=fake_check_output)):
                res = proj.sleeping_work_summary(
                    ['demo'], dev_root=dev_root, worktrees_root=wt_root, open_worktrees={str(wt_land)},
                )

            # All three Git stages must cross c.as_owner when running as root (om-projection.service)
            self.assertEqual(len(recorded), 4)  # worktree list, rev-parse main (miss), rev-parse origin/main (hit), for-each-ref
            for cmd in recorded:
                self.assertEqual(cmd[0], '/usr/bin/unshare')
                self.assertIn('/usr/bin/setpriv', cmd)
                self.assertIn(f'--reuid={c.OWNER}', cmd)
                self.assertIn(f'--regid={c.OWNER}', cmd)
                self.assertIn('--no-new-privs', cmd)
            by_wt = {r['worktree']: r for r in res['rows']}
            self.assertEqual(res['total'], 2)
            self.assertEqual(res['to_land'], 1)
            self.assertEqual(res['unknown'], 1)
            self.assertEqual(by_wt['wt-land']['verdict'], 'to_land')
            self.assertEqual((by_wt['wt-land']['ahead'], by_wt['wt-land']['behind']), (2, 1))
            self.assertEqual(by_wt['wt-det']['verdict'], 'detached')

    def test_sleeping_work_summary_resolves_qualified_base_refs_ignoring_tags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            dev_root = root / 'dev'
            wt_root = root / 'worktrees'
            repo = dev_root / 'demo'
            wt_feat = wt_root / 'demo' / 'wt-feat'
            repo.mkdir(parents=True)
            wt_feat.parent.mkdir(parents=True)
            git_env = {
                'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
                'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
                'HOME': str(root), 'PATH': '/usr/bin:/bin',
            }
            subprocess.check_call(['git', 'init', '-b', 'main', str(repo)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            (repo / 'README.md').write_text('base\n', encoding='utf-8')
            subprocess.check_call(['git', '-C', str(repo), 'add', 'README.md'], env=git_env)
            subprocess.check_call(['git', '-C', str(repo), 'commit', '-m', 'init'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            main_sha = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'refs/heads/main'],
                                               text=True, env=git_env).strip()
            subprocess.check_call(['git', '-C', str(repo), 'worktree', 'add', '-b', 'feat-x', str(wt_feat)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            (wt_feat / 'feat.txt').write_text('ahead\n', encoding='utf-8')
            subprocess.check_call(['git', '-C', str(wt_feat), 'add', 'feat.txt'], env=git_env)
            subprocess.check_call(['git', '-C', str(wt_feat), 'commit', '-m', 'feature commit'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            # Plant tags named `main` and `feat-x` on the feature tip: neither may hijack base ref or branch join key!
            subprocess.check_call(['git', '-C', str(wt_feat), 'tag', 'main'], env=git_env)
            subprocess.check_call(['git', '-C', str(wt_feat), 'tag', 'feat-x'], env=git_env)

            seen_cmds = []
            real_check_output = subprocess.check_output

            def spy_check_output(cmd, *args, **kwargs):
                seen_cmds.append(list(cmd))
                return real_check_output(cmd, *args, **kwargs)

            with patch.object(subprocess, 'check_output', side_effect=spy_check_output):
                res = proj.sleeping_work_summary(['demo'], dev_root=dev_root, worktrees_root=wt_root)

            self.assertEqual(res['total'], 1)
            self.assertEqual(res['orphans'], 1)
            self.assertEqual(res['merged'], 0)
            self.assertEqual(res['unknown'], 0)
            row = res['rows'][0]
            self.assertEqual(row['branch'], 'feat-x')
            self.assertEqual((row['ahead'], row['behind']), (1, 0))
            self.assertEqual(row['verdict'], 'orphan')
            fer_cmd = next(cmd for cmd in seen_cmds if 'for-each-ref' in cmd)
            self.assertIn(f'--format=%(refname)\t%(ahead-behind:{main_sha})', fer_cmd)

            # A real local main at the feature tip takes priority over origin/main.
            subprocess.check_call(['git', '-C', str(repo), 'update-ref', 'refs/remotes/origin/main', main_sha], env=git_env)
            subprocess.check_call(['git', '-C', str(repo), 'update-ref', 'refs/heads/main', 'refs/heads/feat-x'], env=git_env)
            with_main = proj.sleeping_work_summary(['demo'], dev_root=dev_root, worktrees_root=wt_root)
            self.assertEqual(with_main['merged'], 1)
            self.assertEqual(with_main['rows'][0]['verdict'], 'merged')
            self.assertEqual((with_main['rows'][0]['ahead'], with_main['rows'][0]['behind']), (0, 0))

            # Repository with only refs/remotes/origin/main (no local main) resolves origin/main commit
            remote_only = dev_root / 'remote-only'
            ro_wt = wt_root / 'remote-only' / 'wt-ro'
            remote_only.mkdir(parents=True)
            ro_wt.parent.mkdir(parents=True)
            subprocess.check_call(['git', 'init', '-b', 'tmpbase', str(remote_only)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            (remote_only / 'f.txt').write_text('v1\n', encoding='utf-8')
            subprocess.check_call(['git', '-C', str(remote_only), 'add', 'f.txt'], env=git_env)
            subprocess.check_call(['git', '-C', str(remote_only), 'commit', '-m', 'base'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            base_sha = subprocess.check_output(['git', '-C', str(remote_only), 'rev-parse', 'HEAD'],
                                               text=True, env=git_env).strip()
            subprocess.check_call(['git', '-C', str(remote_only), 'update-ref', 'refs/remotes/origin/main', base_sha],
                                  env=git_env)
            subprocess.check_call(['git', '-C', str(remote_only), 'worktree', 'add', '-b', 'feat-ro', str(ro_wt)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            (ro_wt / 'f2.txt').write_text('v2\n', encoding='utf-8')
            subprocess.check_call(['git', '-C', str(ro_wt), 'add', 'f2.txt'], env=git_env)
            subprocess.check_call(['git', '-C', str(ro_wt), 'commit', '-m', 'ro ahead'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            ro_res = proj.sleeping_work_summary(['remote-only'], dev_root=dev_root, worktrees_root=wt_root)
            self.assertEqual(ro_res['total'], 1)
            self.assertEqual(ro_res['orphans'], 1)
            self.assertEqual((ro_res['rows'][0]['ahead'], ro_res['rows'][0]['behind']), (1, 0))

    def test_expiry_revokes_ready_release_steps_in_every_view_without_republishing(self):
        from om_work import board as ob
        from om_work import status
        from test_om_board import SENDER, OwnerAnswersSocketTests, readings

        records = OwnerAnswersSocketTests()
        self.addCleanup(records.doCleanups)
        records.setUp()
        dev = readings()('dev')
        commit = dev['source_commit']
        install = f"Only after OS {dev['version']} ships to dev."
        records.add('bound-install', release=commit, why=install)
        records.add('bound-check', release=commit, why='Check the reported release.')
        records.add('bound-version', release=commit, why='Only after OS 4.6.165.')
        records.add('bound-reboot', release=commit, title='Check after the reboot')
        records.add('different-cut', release='c' * 40, why=f"Only after OS {dev['version']} is installed.")
        records.add('unbound-install', why=install)
        records.add('unbound-check', why='Check the reported release.')
        records.add('settled', release=commit)
        records.call({'op': 'board.step', 'action': 'done', 'sender': SENDER, 'id': 'settled',
                      'note': 'Readback matched.'})
        words = 'Private answer fixture across release expiry'
        records.record(words)
        answers = records.call(records.request)['answers']
        self.assertEqual([row['answer'] for row in answers['answers']], [words])

        path = records.tmp / 'om/om.json'
        with patch.object(proj, '_read_usage_projection', return_value={'providers': [], 'gaps': []}):
            result = proj.publish(records.admin, publish_path=path, state_dir=records.tmp / 'monitor',
                                  now=records.now, refresh_status=False, cached_inputs={}, fingerprint_parts=([], {}))
        self.assertEqual(result['status'], 'generated')
        raw = path.read_bytes()
        self.assertNotIn(words.encode(), raw)
        with (patch.object(ob.Board, '_read', side_effect=AssertionError('read the step store')) as read_steps,
              patch.object(ob, 'step_blocker', side_effect=AssertionError('parsed step prose')) as parse_step,
              patch.object(status, 'stored_owner_answers', side_effect=AssertionError('read private answers')) as read_answers):
            deadline = records.now + proj.MAX_AGE_S
            fresh = proj.read_published(path, now=deadline)
            aged = proj.read_published(path, now=deadline + 0.01)
            self.assertEqual(proj.read_published(path, now=deadline), fresh)
            read_steps.assert_not_called()
            parse_step.assert_not_called()
            read_answers.assert_not_called()

        self.assertFalse(fresh['expired'])
        self.assertTrue(aged['expired'])
        self.assertNotEqual(aged['etag'], fresh['etag'])
        self.assertIn('now_only', fresh['now']['build'][0])
        self.assertEqual(fresh['board']['build'][0]['release_steps'], {
            commit: ['bound-install', 'bound-check', 'bound-version', 'bound-reboot'], 'c' * 40: ['different-cut'],
        })
        waiting = 'Waiting for the bound OS release on dev'
        blockers = {'bound-install': '', 'bound-check': '', 'bound-version': 'Waiting for OS 4.6.165 on dev',
                    'bound-reboot': 'Waiting for the reboot', 'different-cut': waiting,
                    'unbound-install': '', 'unbound-check': ''}
        self.assertNotIn('steps', fresh['tabs'])
        for name in ('board', 'now'):
            with self.subTest(view=name):
                before, after = (doc[name] for doc in (fresh, aged))
                self.assertEqual({row['id']: row['blocker'] for row in before['steps'] if row['status'] == 'open'},
                                 blockers)
                expected = [dict(row, blocker=waiting) if row['id'] in ('bound-install', 'bound-check') else row
                            for row in before['steps']]
                self.assertEqual(after['steps'], expected)
        self.assertIn(('settled', 'done', ''), [(row['id'], row['status'], row['blocker'])
                                                for row in aged['board']['steps']])
        self.assertEqual(path.read_bytes(), raw)
        self.assertNotIn(words, json.dumps(aged))
        self.assertEqual(records.call(records.request)['answers'], answers)

    def test_read_published_preserves_source_stale_flags_and_ages_snapshot_in_lockstep(self):
        import om_admin_store as st
        import om_core as c
        from om_work import board as ob

        def matches_tab(tab_name, tab_doc, base_build):
            tb = tab_doc['build']
            return (tb.get('snapshot_at') == base_build.get('snapshot_at')
                    and tb.get('stale') == base_build.get('stale'))

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.1'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=())
            now = 1_764_150_000.0
            note = {'version': '5.0.1', 'date': '2025-11-26', 'summary': 'Release note', 'publication': 'published'}
            current = {
                host: dict(note, state='verified', source=f'{host}.release.install',
                           record='op-' + digit * 12, commit=digit * 40, manifest_digest=digit * 64)
                for host, digit in (('dev', 'a'),)
            }
            receipts = {host: [dict(fact, version='5.0.0', date='2025-11-25', record='op-' + digit * 12)]
                        for (host, fact), digit in zip(current.items(), ('c',))}
            release_rows = [dict(note, product='OS', dev='now'),
                            dict(note, product='OS', version='5.0.0', dev='earlier')]
            usage = {'providers': [{'provider': 'claude', 'used_percent': 42}], 'gaps': []}

            def write_status(gen_at):
                doc = {
                    'generated_at': gen_at,
                    'board': {
                        'work': [], 'agents': [], 'releases': [], 'release_rows': release_rows,
                        'release_catalog_revision': 'b' * 64,
                        'release_history': {'current': current, 'history': receipts, 'notes': [note]},
                        'usage': usage, 'gaps': [], 'incomplete': [],
                    },
                }
                (mon_dir / 'om-status.json').write_text(json.dumps(doc), encoding='utf-8')
                (mon_dir / 'om-status.txt').write_text('status\n', encoding='utf-8')

            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(proj, '_read_usage_projection', return_value=usage)):
                # 1. Source om-status.json already stale at publish time: fresh read must preserve stale=True
                write_status(now - proj.MAX_AGE_S - 120.0)
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now, force=True,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)
                doc = proj.read_published(publish_path, now=now + 5.0)
                self.assertTrue(doc['stale'])
                self.assertFalse(doc['expired'])
                self.assertEqual(doc['tabs']['usage']['build']['usage'], usage)
                self.assertTrue(doc['board']['build'][0]['stale'])
                self.assertTrue(doc['now']['build'][0]['stale'])
                self.assertTrue(doc['first']['stale'])
                for tab_name in ('agents', 'usage'):
                    self.assertTrue(doc['tabs'][tab_name]['build']['stale'], f'{tab_name} lost source stale=True')
                    self.assertTrue(matches_tab(tab_name, doc['tabs'][tab_name], doc['now']['build'][0]))
                for retired in ('steps', 'releases', 'release-history'):
                    self.assertNotIn(retired, doc['tabs'])

                # 2. Missing om-status.json (snapshot_at=None, source stale=True): fresh read preserves stale=True
                (mon_dir / 'om-status.json').unlink()
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now, force=True,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)
                missing_doc = proj.read_published(publish_path, now=now + 5.0)
                self.assertTrue(missing_doc['stale'])
                self.assertTrue(missing_doc['board']['build'][0]['stale'])
                self.assertTrue(missing_doc['now']['build'][0]['stale'])
                self.assertIsNone(missing_doc['first'])
                for tab_name in ('agents', 'usage'):
                    self.assertTrue(missing_doc['tabs'][tab_name]['build']['stale'])
                    self.assertTrue(matches_tab(tab_name, missing_doc['tabs'][tab_name], missing_doc['now']['build'][0]))

                # 3. Fresh source stays fresh under projection age limit, then flips stale in lockstep after MAX_AGE_S
                write_status(now - 30.0)
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now, force=True,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)
                still_fresh = proj.read_published(publish_path, now=now + proj.MAX_AGE_S)
                self.assertFalse(still_fresh['stale'])
                self.assertFalse(still_fresh['expired'])
                self.assertFalse(still_fresh['board']['build'][0]['stale'])
                self.assertFalse(still_fresh['now']['build'][0]['stale'])
                self.assertFalse(still_fresh['first']['stale'])
                expired_at = now + proj.MAX_AGE_S + 0.01
                aged_proj = proj.read_published(publish_path, now=expired_at)
                self.assertTrue(aged_proj['stale'])
                self.assertTrue(aged_proj['expired'])
                self.assertTrue(aged_proj['board']['build'][0]['stale'])
                self.assertTrue(aged_proj['now']['build'][0]['stale'])
                self.assertTrue(aged_proj['first']['stale'])
                for tab_name in ('agents', 'usage'):
                    self.assertTrue(aged_proj['tabs'][tab_name]['build']['stale'])
                    self.assertTrue(matches_tab(tab_name, aged_proj['tabs'][tab_name], aged_proj['now']['build'][0]))

                native_board = ob._page_read(admin, lambda: expired_at, initial=True, tab_observation=True)
                native_now = ob.now_page(native_board, expired_at)
                for key, native in (('board', native_board), ('now', native_now)):
                    fresh, aged, stale = (section['build'][0] for section in
                                          (still_fresh[key], aged_proj[key], native))
                    self.assertEqual(fresh['usage']['providers'][0]['used_percent'], 42)
                    self.assertNotIn('usage', aged)
                    for field in ('release_rows', 'release_history'):
                        self.assertEqual(aged[field], stale[field])
                    self.assertEqual(aged['snapshot_at'], fresh['snapshot_at'])
                    for retired_field in ('steps_revision', 'release_catalog_revision', 'step_expectations'):
                        self.assertNotIn(retired_field, fresh)
                        self.assertNotIn(retired_field, aged)

                fresh_u = still_fresh['tabs']['usage']['build']
                aged_u = aged_proj['tabs']['usage']['build']
                native_u = ob.tab_page(admin, lambda: expired_at, 'usage')['build']
                self.assertEqual({k: v for k, v in aged_u.items() if k != 'age_s'}, native_u)
                self.assertEqual(fresh_u['usage'], usage)
                self.assertIsNone(aged_u['usage'])
                # Board release rows and history expire in lockstep too
                fresh_b = still_fresh['board']['build'][0]
                aged_b = aged_proj['board']['build'][0]
                self.assertNotIn('release_catalog_revision', fresh_b)
                self.assertNotIn('release_catalog_revision', aged_b)
                for host in current:
                    self.assertEqual(fresh_b['release_rows'][0][host], 'now')
                    self.assertIsNone(aged_b['release_rows'][0][host])
                    self.assertEqual(aged_b['release_rows'][1][host], 'earlier')
                    history = fresh_b['release_history']
                    retained = aged_b['release_history']['history'][host]
                    self.assertEqual(retained, [history['current'][host], *history['history'][host]])
                    self.assertEqual(len(retained), 2)
                self.assertEqual(aged_b['release_history']['notes'], fresh_b['release_history']['notes'])

            # 4. Synthetic payload with source stale=True (dict build & list build, no snapshot_at): preserved when young
            synth_path = root / 'om/synth.json'
            synth_payload = {
                'schema': proj.SCHEMA,
                'status': 'generated',
                'generated_at': now,
                'as_of': proj.iso(now),
                'max_age_s': proj.MAX_AGE_S,
                'fingerprint': 'sha256:' + 'c' * 64,
                'text': 'ok',
                'board': {'work': [], 'releases': [], 'agents': [], 'steps': [], 'build': {'stale': True}},
                'now': {'work': [], 'releases': [], 'agents': [], 'steps': [], 'build': [{'stale': True}]},
                'tabs': {'steps': {'build': {'stale': True}, 'steps': []}},
                'first': {'seen': '10:00', 'stale': True, 'total': 0, 'rows': []},
            }
            proj._atomic_publish(synth_path, synth_payload)
            synth_read = proj.read_published(synth_path, now=now + 10.0)
            self.assertTrue(synth_read['stale'])
            self.assertTrue(synth_read['board']['build']['stale'])
            self.assertTrue(synth_read['now']['build'][0]['stale'])
            self.assertTrue(synth_read['tabs']['steps']['build']['stale'])
            self.assertTrue(synth_read['first']['stale'])

    def test_default_build_publishes_now_with_strict_tab_observation_and_releases_seed(self):
        import om_admin_store as st
        import om_core as c
        from om_work import board as ob

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.1'},
                                                  monitoring={'state': 'active'}))
            now = 1_764_150_000.0
            snapshot_at = now - 30.0
            ob.Board(store, clock=lambda: snapshot_at).change(
                lambda v: (v['steps'].append({
                    'id': 'verify-501', 'title': 'Verify release', 'why': 'Check 5.0.1 rollout',
                    'parts': [{'kind': 'command', 'where': 'on dev', 'text': 'omctl status'}],
                    'expect': '', 'from': 'director', 'by': 'Director',
                    'created': ob._iso(snapshot_at), 'status': 'open', 'closed': '', 'note': '',
                }), None),
            )
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            catalog_rev = 'a' * 64
            release_rows = [
                {'product': 'OS', 'version': f'5.0.{i}', 'date': '2026-11-26',
                 'publication': 'public', 'dev': 'now' if i == 4 else 'past',
                 'summary': f'Release 5.0.{i} notes', 'issues': [f'#{580 + i}'],
                 'at': '2026-11-26T10:00:00+08:00', 'at_source': 'evidence'}
                for i in (4, 3, 2, 1)
            ]
            om_status_doc = {
                'generated_at': snapshot_at,
                'board': {
                    'work': [
                        {'id': 'os#583', 'repo': 'os', 'number': 583, 'lane': 'now',
                         'title': 'Fix projection', 'who': 'codex', 'worktree': str(root / 'worktrees/os/t1'),
                         'activity': 'working'},
                        {'id': 'os#584', 'repo': 'os', 'number': 584, 'lane': 'later',
                         'title': 'Follow-up cleanup', 'next': 'Lead queue'},
                    ],
                    'agents': [
                        {'node': 'n1', 'who': 'worker', 'role': 'implementer', 'agent': 'antigravity',
                         'model': 'gemini-4-neon-high', 'state': 'working', 'project': 'os',
                         'last_output_at': snapshot_at - 10},
                    ],
                    'releases': [],
                    'release_rows': release_rows,
                    'release_catalog_revision': catalog_rev,
                    'release_history': {
                        'current': {'dev': {'version': '5.0.4', 'state': 'verified'}},
                        'notes': [{'version': r['version'], 'date': r['date'],
                                   'publication': r['publication'], 'summary': r['summary']} for r in release_rows],
                    },
                    'usage': {'providers': [{'provider': 'claude', 'used_percent': 25}]},
                    'gaps': [],
                    'incomplete': [],
                },
            }
            (mon_dir / 'om-status.json').write_text(json.dumps(om_status_doc), encoding='utf-8')
            (mon_dir / 'om-status.txt').write_text('OS status status ok\n', encoding='utf-8')

            dev_root = root / 'dev'
            wt_root = root / 'worktrees'
            repo = dev_root / 'os'
            sleep_wt = wt_root / 'os' / 'sleep-1'
            repo.mkdir(parents=True)
            sleep_wt.parent.mkdir(parents=True)
            git_env = {
                'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
                'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
                'HOME': str(root), 'PATH': '/usr/bin:/bin',
            }
            subprocess.check_call(['git', 'init', '-b', 'main', str(repo)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            (repo / 'README.md').write_text('base\n', encoding='utf-8')
            subprocess.check_call(['git', '-C', str(repo), 'add', 'README.md'], env=git_env)
            subprocess.check_call(['git', '-C', str(repo), 'commit', '-m', 'init'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            subprocess.check_call(['git', '-C', str(repo), 'worktree', 'add', '-b', 'feat-sleep-1', str(sleep_wt)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            (sleep_wt / 'work.txt').write_text('pending\n', encoding='utf-8')
            subprocess.check_call(['git', '-C', str(sleep_wt), 'add', 'work.txt'], env=git_env)
            subprocess.check_call(['git', '-C', str(sleep_wt), 'commit', '-m', 'pending work'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=('os',))

            with (patch.object(c, 'DEV_ROOT', dev_root),
                  patch.object(c, 'WORKTREES', wt_root),
                  patch.object(c, 'HOME', root),
                  patch.object(proj, '_read_usage_projection', return_value={'providers': [{'provider': 'claude', 'used_percent': 25}], 'gaps': []})):
                result = proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now,
                                      pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)

            self.assertEqual(result['status'], 'generated')
            self.assertFalse(result['skipped'])

            doc = proj.read_published(publish_path, now=now + 5)
            self.assertIsNotNone(doc)
            self.assertFalse(doc['stale'])

            now_build = doc['now']['build'][0]
            board_build = doc['board']['build'][0]
            self.assertIn('now_only', now_build)
            self.assertNotIn('now_only', board_build)
            self.assertEqual(now_build['snapshot_at'], snapshot_at)
            self.assertEqual(board_build['snapshot_at'], snapshot_at)
            self.assertFalse(now_build['stale'])
            for retired_field in ('steps_revision', 'release_catalog_revision', 'step_expectations'):
                self.assertNotIn(retired_field, now_build)
                self.assertNotIn(retired_field, board_build)

            # Header release rows on Now (no legacy release_first seed)
            self.assertNotIn('release_first', now_build)
            self.assertEqual(len(now_build['release_rows']), 4)
            self.assertEqual(board_build['release_rows'][0]['summary'], 'Release 5.0.4 notes')
            self.assertIn('sleeping_work', doc['board'])
            self.assertNotIn('sleeping_work', doc['tabs']['agents'])
            self.assertNotIn('sleeping_work', doc['tabs']['agents']['build'])
            # Dashboard consumer contract: om-dashboard.js reads build[0].sleeping_work
            for loc_name, sw in (
                ('board.build[0]', board_build.get('sleeping_work')),
                ('now.build[0]', now_build.get('sleeping_work')),
            ):
                self.assertIsInstance(sw, dict, f'missing build.sleeping_work at {loc_name}')
                self.assertEqual(sw['total'], 1, f'unexpected sleeping_work total at {loc_name}')
                self.assertEqual(sw['orphans'], 1, f'unexpected sleeping_work orphans at {loc_name}')
                self.assertEqual(sw['merged'], 0, f'unexpected sleeping_work merged at {loc_name}')
                self.assertEqual(sw['rows'][0]['worktree'], 'sleep-1')
                self.assertEqual(sw['rows'][0]['verdict'], 'orphan')

            # Strict matchesTab(tab, data) agreement across all scoped tabs on the same observation
            def matches_tab(tab_name, tab_doc, base_build):
                tb = tab_doc['build']
                return (tb.get('snapshot_at') == base_build.get('snapshot_at')
                        and tb.get('stale') == base_build.get('stale'))

            for tab_name in ('agents', 'usage'):
                self.assertIn(tab_name, doc['tabs'])
                self.assertTrue(matches_tab(tab_name, doc['tabs'][tab_name], now_build),
                                f'{tab_name} tab observation did not match Now build')
            for retired in ('steps', 'releases', 'release-history'):
                self.assertNotIn(retired, doc['tabs'])

            # Staleness flips in lockstep across Now and remaining tabs while preserving build.sleeping_work
            stale_doc = proj.read_published(publish_path, now=now + proj.MAX_AGE_S + 10)
            stale_now = stale_doc['now']['build'][0]
            self.assertTrue(stale_now['stale'])
            self.assertEqual(stale_now['sleeping_work']['total'], 1)
            self.assertEqual(stale_doc['board']['build'][0]['sleeping_work']['total'], 1)
            self.assertNotIn('sleeping_work', stale_doc['tabs']['agents']['build'])
            for tab_name in ('agents', 'usage'):
                self.assertTrue(matches_tab(tab_name, stale_doc['tabs'][tab_name], stale_now),
                                f'stale {tab_name} tab observation did not match stale Now build')

    def test_default_build_keeps_now_and_steps_consistent_across_concurrent_board_change(self):
        import om_admin_store as st
        import om_core as c
        from om_work import board as ob

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.4'},
                                                  monitoring={'state': 'active'}))
            now = 1_764_150_000.0
            snapshot_at = now - 30.0
            ob.Board(store, clock=lambda: snapshot_at).change(
                lambda v: (v['steps'].extend([
                    {
                        'id': 'step-1', 'title': 'Verify rollout', 'why': 'Confirm live health',
                        'parts': [{'kind': 'command', 'where': 'on dev', 'text': 'omctl status'}],
                        'expect': 'All services healthy', 'from': 'director', 'by': 'Director',
                        'created': ob._iso(snapshot_at - 120), 'status': 'open', 'closed': '', 'note': '',
                    },
                    {
                        'id': 'step-done', 'title': 'Previous check', 'why': 'Already verified',
                        'parts': [{'kind': 'command', 'where': 'on dev', 'text': 'omctl version'}],
                        'expect': '', 'from': 'director', 'by': 'Director',
                        'created': ob._iso(snapshot_at - 600),
                        'status': 'done', 'closed': ob._iso(snapshot_at - 300), 'closed_by': om_settings.core_snapshot()['owner_name'],
                        'note': 'Verified ok',
                    },
                ]), None),
            )
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            om_status_doc = {
                'generated_at': snapshot_at,
                'board': {
                    'work': [], 'agents': [], 'releases': [],
                    'release_rows': [], 'release_catalog_revision': 'f' * 64,
                    'release_history': {'current': {'dev': {'version': '5.0.4', 'state': 'verified'}}, 'notes': []},
                    'usage': {'providers': []}, 'gaps': [], 'incomplete': [],
                },
            }
            (mon_dir / 'om-status.json').write_text(json.dumps(om_status_doc), encoding='utf-8')
            (mon_dir / 'om-status.txt').write_text('ok\n', encoding='utf-8')
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=())

            mutated = []
            real_first_work_view = ob.first_work_view

            def mutate_board_between_now_and_steps(adm, ts):
                if not mutated:
                    mutated.append(True)
                    # Real Board.change after Now/page read and before Steps tab emission
                    ob.Board(store, clock=lambda: now).change(
                        lambda v: (v['steps'].append({
                            'id': 'step-2', 'title': 'Concurrent follow-up', 'why': 'Added mid-publish',
                            'parts': [{'kind': 'command', 'where': 'on dev', 'text': 'omctl health'}],
                            'expect': 'Health green', 'from': 'director', 'by': 'Director',
                            'created': ob._iso(now), 'status': 'open', 'closed': '', 'note': '',
                        }), None),
                    )
                return real_first_work_view(adm, ts)

            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(proj, '_read_usage_projection', return_value={'providers': [], 'gaps': []}),
                  patch.object(ob, 'first_work_view', side_effect=mutate_board_between_now_and_steps)):
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now, force=True,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)

            self.assertEqual(len(mutated), 1)
            doc = proj.read_published(publish_path, now=now + 5)
            now_build = doc['now']['build'][0]
            board_build = doc['board']['build'][0]
            self.assertNotIn('steps', doc['tabs'])

            # Same snapshot_at across board and Now; retired steps_revision and step_expectations are omitted
            self.assertEqual(now_build['snapshot_at'], snapshot_at)
            self.assertEqual(board_build['snapshot_at'], snapshot_at)
            self.assertNotIn('steps_revision', board_build)
            self.assertNotIn('steps_revision', now_build)

            # Board retains part rows and settled step from the same read (no retired step timeline or expectations)
            board_by_id = {s['id']: s for s in doc['board']['steps']}
            self.assertEqual(set(board_by_id), {'step-1', 'step-done'})
            self.assertEqual(board_by_id['step-1']['parts'],
                             [{'kind': 'command', 'where': 'on dev', 'text': 'omctl status'}])
            self.assertNotIn('step_expectations', board_build)
            self.assertNotIn('steps', board_build.get('timeline', {}))

            # Now keeps its existing compact shape (open steps only, parts stripped, part_count kept)
            self.assertEqual([s['id'] for s in doc['now']['steps']], ['step-1'])
            self.assertEqual(doc['now']['steps'][0]['parts'], [])
            self.assertEqual(doc['now']['steps'][0]['part_count'], 1)
            self.assertNotIn('step_expectations', now_build)

            # Next publish observes the newly added step-2 consistently across Now and Board
            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(proj, '_read_usage_projection', return_value={'providers': [], 'gaps': []})):
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now + 10, force=True,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)
            next_doc = proj.read_published(publish_path, now=now + 15)
            self.assertNotIn('steps_revision', next_doc['board']['build'][0])
            self.assertNotIn('steps_revision', next_doc['now']['build'][0])
            self.assertEqual([s['id'] for s in next_doc['now']['steps']], ['step-1', 'step-2'])
            self.assertEqual({s['id'] for s in next_doc['board']['steps']}, {'step-1', 'step-2', 'step-done'})
            self.assertNotIn('step_expectations', next_doc['board']['build'][0])

    def test_default_build_fits_now_budget_retaining_scoped_shape_and_releases_seed(self):
        import om_admin_store as st
        import om_core as c
        from om_work import board as ob

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.4'},
                                                  monitoring={'state': 'active'}))
            now = 1_764_150_000.0
            snapshot_at = now - 20.0
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            release_rows = [
                {'product': 'OS', 'version': f'5.0.{i}', 'date': '2026-11-26', 'publication': 'published',
                 'dev': 'now' if i == 4 else 'earlier',
                 'summary': f'Release 5.0.{i}', 'issues': [f'#{580 + i}']}
                for i in (4, 3, 2, 1)
            ]
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=('sample-project',))
            big_sleeping = {
                'total': 64, 'to_land': 32, 'orphans': 16, 'stale_base': 8, 'merged': 4, 'unknown': 4,
                'complete': True, 'failed_repos': [],
                'rows': [
                    {'repo': 'sample-project', 'worktree': f'worktree-name-padding-{i:02d}',
                     'branch': f'orca/feature-branch-name-{i:02d}', 'ahead': i + 1, 'behind': i, 'verdict': 'to_land'}
                    for i in range(64)
                ],
            }

            def publish_case(n_rows, *, title_pad=38, no_roles=False):
                work_rows = [
                    {
                        'id': f'sample-project#{1000 + i}', 'repo': 'sample-project', 'number': 1000 + i,
                        'lane': 'now',
                        'title': f'Work item {i}: ' + ('x' * title_pad),
                        'who': 'codex', 'activity': 'working',
                    }
                    for i in range(n_rows)
                ]
                om_status_doc = {
                    'generated_at': snapshot_at,
                    'board': {
                        'work': work_rows,
                        'agents': [],
                        'releases': [],
                        'release_rows': release_rows,
                        'release_catalog_revision': 'e' * 64,
                        'release_history': {
                            'current': {'dev': {'version': '5.0.4', 'state': 'verified'}},
                            'notes': [{'version': r['version'], 'date': r['date'],
                                       'publication': r['publication'], 'summary': r['summary']} for r in release_rows],
                        },
                        'usage': {'providers': [{'provider': 'claude', 'used_percent': 30}]},
                        'gaps': [],
                        'incomplete': [],
                    },
                }
                (mon_dir / 'om-status.json').write_text(json.dumps(om_status_doc), encoding='utf-8')
                (mon_dir / 'om-status.txt').write_text('ok\n', encoding='utf-8')
                patches = [
                    patch.object(c, 'DEV_ROOT', root / 'dev'),
                    patch.object(c, 'WORKTREES', root / 'worktrees'),
                    patch.object(c, 'HOME', root),
                    patch.object(proj, 'sleeping_work_summary', return_value=big_sleeping),
                    patch.object(proj, '_read_usage_projection', return_value={'providers': [{'provider': 'claude', 'used_percent': 30}], 'gaps': []}),
                ]
                if no_roles:
                    patches.append(patch.object(ob, 'role_catalogue', return_value=[]))
                with patches[0], patches[1], patches[2], patches[3], patches[4]:
                    if no_roles:
                        with patches[5]:
                            clean_page = ob._page_read(admin, lambda: now, initial=False, tab_observation=True)
                            proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now, force=True,
                                         pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)
                    else:
                        clean_page = ob._page_read(admin, lambda: now, initial=False, tab_observation=True)
                        proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now, force=True,
                                     pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)
                raw_doc = json.loads(publish_path.read_text(encoding='utf-8'))
                fresh_doc = proj.read_published(publish_path, now=now + 5)
                stale_doc = proj.read_published(publish_path, now=now + proj.MAX_AGE_S + 1000)
                return clean_page, raw_doc, fresh_doc, stale_doc

            # 1. 748 valid Now-lane rows: 2 ledger copies would overflow REPLY_BYTES; single Now copy fits all 64 rows
            clean_748, raw_748, doc_748, stale_748 = publish_case(748)
            self.assertEqual(len(clean_748['build'][0]['release_rows']), 4)
            self.assertGreater(ob._wire(clean_748) + 2 * len(json.dumps(big_sleeping)), ob.REPLY_BYTES)
            for candidate in (raw_748['now'], doc_748['now'], stale_748['now']):
                self.assertLessEqual(ob._wire(candidate), ob.REPLY_BYTES)
            now_build = doc_748['now']['build'][0]
            self.assertIn('now_only', now_build)
            self.assertNotIn('release_first', now_build)
            self.assertNotIn('sleeping_work', doc_748['now'])
            self.assertEqual(now_build['sleeping_work']['total'], 64)
            self.assertEqual(now_build['sleeping_work']['unknown'], 4)
            self.assertEqual(len(now_build['sleeping_work']['rows']), 64)

            # 2. a8.3 repro: 770 valid Now-lane rows + capped ledger must fit BOTH stored and read-back (with age_s)
            _, raw_770, doc_770, stale_770 = publish_case(770)
            self.assertIn('age_s', doc_770['now']['build'][0])
            self.assertIn('age_s', stale_770['now']['build'][0])
            for label, candidate in (('stored', raw_770['now']), ('fresh', doc_770['now']), ('stale', stale_770['now'])):
                self.assertLessEqual(ob._wire(candidate), ob.REPLY_BYTES, f'770-row {label} Now exceeded REPLY_BYTES')
            nb_770 = doc_770['now']['build'][0]
            self.assertIn('now_only', nb_770)
            self.assertNotIn('release_first', nb_770)
            self.assertNotIn('sleeping_work', doc_770['now'])
            self.assertEqual(nb_770['sleeping_work']['total'], 64)
            self.assertEqual(nb_770['sleeping_work']['unknown'], 4)
            self.assertGreater(len(nb_770['sleeping_work']['rows']), 0)
            self.assertLess(len(nb_770['sleeping_work']['rows']), 64)

            # 3. 780 valid Now-lane rows + 4 catalog rows stays under REPLY_BYTES with honest omission count
            clean_780, raw_780, doc_780, stale_780 = publish_case(780, title_pad=37)
            for label, candidate in (('stored', raw_780['now']), ('fresh', doc_780['now']), ('stale', stale_780['now'])):
                self.assertLessEqual(ob._wire(candidate), ob.REPLY_BYTES, f'780-row {label} Now exceeded REPLY_BYTES')
            nb_780 = doc_780['now']['build'][0]
            self.assertIn('now_only', nb_780)
            self.assertNotIn('releases', doc_780['tabs'])
            self.assertEqual(
                len(nb_780.get('release_rows', [])) + nb_780.get('release_rows_omitted', 0),
                4,
            )
            self.assertNotIn('sleeping_work', doc_780['now'])
            self.assertEqual(nb_780['sleeping_work']['total'], 64)

            # 3b. Extreme 780-row pressure without roles to strip fits Now honestly
            _, raw_780_nr, doc_780_nr, stale_780_nr = publish_case(780, no_roles=True)
            for candidate in (raw_780_nr['now'], doc_780_nr['now'], stale_780_nr['now']):
                self.assertLessEqual(ob._wire(candidate), ob.REPLY_BYTES)
            nb_780_nr = doc_780_nr['now']['build'][0]
            self.assertIn('now_only', nb_780_nr)
            self.assertIn('Release catalog: rows omitted to fit the reply', nb_780_nr['gaps'])

            # 4. Very little ledger room through real publish/read: skeleton-only (rows=[]) and zero-room (omitted)
            for room_kind, pad_delta in (('skeleton_only', 220), ('no_room', 50)):
                with self.subTest(room_kind=room_kind):
                    def crowded_builder(adm, cache, ts, _delta=pad_delta):
                        base_now = {
                            'work': [{'id': 'pad', 'item': 'z' * (ob.REPLY_BYTES - _delta), 'stage': 'working'}],
                            'releases': [], 'agents': [], 'steps': [],
                            'build': [{'id': 'build', 'stale': False, 'now_only': {'counts': {}, 'projects': {}},
                                       'release_rows': release_rows[:3]}],
                        }
                        overflow = ob._wire(base_now) - (ob.REPLY_BYTES - _delta)
                        if overflow != 0:
                            base_now['work'][0]['item'] = 'z' * max(1, len(base_now['work'][0]['item']) - overflow)
                        return {
                            'text': 'ok',
                            'board': {'work': [], 'releases': [], 'agents': [], 'steps': [], 'build': [{'stale': False}]},
                            'now': base_now,
                            'first': {'seen': '10:00', 'stale': False, 'total': 0, 'rows': []},
                            'tabs': {'agents': {'build': {'stale': False}, 'agents': []}},
                            'sleeping_work': big_sleeping,
                        }

                    proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now, force=True,
                                 builder=crowded_builder, pod_dir=pod_dir, pod_config=pod_cfg)
                    stored = json.loads(publish_path.read_text(encoding='utf-8'))
                    fresh = proj.read_published(publish_path, now=now + 5)
                    stale = proj.read_published(publish_path, now=now + proj.MAX_AGE_S + 1000)
                    for candidate in (stored['now'], fresh['now'], stale['now']):
                        self.assertLessEqual(ob._wire(candidate), ob.REPLY_BYTES)
                    self.assertNotIn('sleeping_work', fresh['now'])
                    self.assertEqual(fresh['board']['build'][0]['sleeping_work']['total'], 64)
                    self.assertEqual(len(fresh['board']['build'][0]['sleeping_work']['rows']), 64)
                    self.assertNotIn('sleeping_work', fresh['tabs']['agents']['build'])
                    if room_kind == 'skeleton_only':
                        sw = fresh['now']['build'][0]['sleeping_work']
                        self.assertEqual(sw['total'], 64)
                        self.assertEqual(sw['unknown'], 4)
                        self.assertEqual(sw['rows'], [])
                    else:
                        self.assertNotIn('sleeping_work', fresh['now']['build'][0])
                        self.assertIn('now_only', fresh['now']['build'][0])

    def test_default_build_preserves_catalog_omissions_and_gives_seed_priority_over_folded_ops(self):
        import re
        import om_admin_store as st
        import om_core as c
        from om_work import board as ob

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.4'},
                                                  monitoring={'state': 'active'}))
            now = 1_764_150_000.0
            snapshot_at = now - 20.0
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=('sample-project',))
            healthy_sleeping = {
                'total': 1, 'to_land': 1, 'orphans': 0, 'stale_base': 0, 'merged': 0, 'unknown': 0,
                'complete': True, 'failed_repos': [],
                'rows': [{'repo': 'sample-project', 'worktree': 'wt-1', 'branch': 'feat-1',
                          'ahead': 1, 'behind': 0, 'verdict': 'to_land'}],
            }

            # 1. a10.1 repro: 400-row catalog where release-history itself omits older rows, yet compacted rows fit Now
            catalog_400 = [
                {'product': 'OS', 'version': f'5.0.{400 - i}', 'date': '2026-11-26', 'publication': 'published',
                 'dev': 'now' if i == 0 else 'earlier',
                 'summary': f'Release 5.0.{400 - i}: ' + ('s' * 1600), 'issues': [f'#{1000 + i}'],
                 'at': '2026-11-26T10:00:00+08:00', 'at_source': 'evidence'}
                for i in range(400)
            ]
            doc_400_src = {
                'generated_at': snapshot_at,
                'board': {
                    'work': [], 'agents': [], 'releases': [],
                    'release_rows': catalog_400,
                    'release_catalog_revision': '1' * 64,
                    'release_history': {'current': {'dev': {'version': '5.0.400', 'state': 'verified'}}, 'notes': []},
                    'usage': {'providers': []}, 'gaps': [], 'incomplete': [],
                },
            }
            (mon_dir / 'om-status.json').write_text(json.dumps(doc_400_src), encoding='utf-8')
            (mon_dir / 'om-status.txt').write_text('ok\n', encoding='utf-8')
            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(proj, '_read_usage_projection', return_value={'providers': [], 'gaps': []}),
                  patch.object(proj, 'sleeping_work_summary', return_value=healthy_sleeping)):
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now, force=True,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)
            raw_400 = json.loads(publish_path.read_text(encoding='utf-8'))
            fresh_400 = proj.read_published(publish_path, now=now + 5)
            stale_400 = proj.read_published(publish_path, now=now + proj.MAX_AGE_S + 1000)
            for label, cand in (('stored', raw_400['now']), ('fresh', fresh_400['now']), ('stale', stale_400['now'])):
                self.assertLessEqual(ob._wire(cand), ob.REPLY_BYTES, f'400-catalog {label} Now exceeded REPLY_BYTES')
            self.assertNotIn('release-history', fresh_400['tabs'])
            self.assertNotIn('releases', fresh_400['tabs'])
            bb_400 = fresh_400['board']['build'][0]
            self.assertGreater(bb_400['release_rows_omitted'], 0)
            self.assertEqual(len(bb_400['release_rows']) + bb_400['release_rows_omitted'], 400)
            nb_400 = fresh_400['now']['build'][0]
            self.assertIn('now_only', nb_400)
            self.assertNotIn('release_first', nb_400)
            self.assertGreater(nb_400['release_rows_omitted'], 0)
            self.assertEqual(len(nb_400['release_rows']) + nb_400['release_rows_omitted'], 400)
            self.assertIn('Release catalog: rows omitted to fit the reply', nb_400['gaps'])

            # 2. a10.2 repro: 6,600 valid folded operations, zero work, and 3 release rows keeps matching seed
            release_3 = [
                {'product': 'OS', 'version': f'5.0.{i}', 'date': '2026-11-26', 'publication': 'published',
                 'dev': 'now' if i == 3 else 'earlier',
                 'summary': f'Release 5.0.{i} notes', 'issues': [f'#{580 + i}'],
                 'at': '2026-11-26T10:00:00+08:00', 'at_source': 'evidence'}
                for i in (3, 2, 1)
            ]
            folded_6600 = [
                {'id': f'op-{i:012x}', 'repo': 'sample-project', 'title': 'dev.roles.status'}
                for i in range(6600)
            ]
            doc_folded_src = {
                'generated_at': snapshot_at,
                'board': {
                    'work': [], 'agents': [], 'releases': [],
                    'folded': folded_6600,
                    'release_rows': release_3,
                    'release_catalog_revision': '2' * 64,
                    'release_history': {
                        'current': {'dev': {'version': '5.0.3', 'state': 'verified'}},
                        'notes': [{'version': r['version'], 'date': r['date'],
                                   'publication': r['publication'], 'summary': r['summary']} for r in release_3],
                    },
                    'usage': {'providers': []}, 'gaps': [], 'incomplete': [],
                },
            }
            (mon_dir / 'om-status.json').write_text(json.dumps(doc_folded_src), encoding='utf-8')
            (mon_dir / 'om-status.txt').write_text('ok\n', encoding='utf-8')
            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(proj, '_read_usage_projection', return_value={'providers': [], 'gaps': []}),
                  patch.object(proj, 'sleeping_work_summary', return_value=healthy_sleeping)):
                clean_folded_page = ob._page_read(admin, lambda: now, initial=False, tab_observation=True)
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now, force=True,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)
            raw_f = json.loads(publish_path.read_text(encoding='utf-8'))
            fresh_f = proj.read_published(publish_path, now=now + 5)
            stale_f = proj.read_published(publish_path, now=now + proj.MAX_AGE_S + 1000)
            self.assertIn('age_s', fresh_f['now']['build'][0])
            self.assertIn('age_s', stale_f['now']['build'][0])
            for label, cand in (('stored', raw_f['now']), ('fresh', fresh_f['now']), ('stale', stale_f['now'])):
                self.assertLessEqual(ob._wire(cand), ob.REPLY_BYTES, f'6600-folded {label} Now exceeded REPLY_BYTES')
            nb_f = fresh_f['now']['build'][0]
            self.assertIn('now_only', nb_f)
            self.assertEqual(nb_f['folded_count'], 6600)
            self.assertGreater(len(nb_f['folded_operations']), 0)
            self.assertLess(len(nb_f['folded_operations']), 6600)
            omitted_folded_gaps = [
                int(m.group(1))
                for g in nb_f['gaps']
                if (m := re.fullmatch(r'Board(?: page)?: (\d+) folded role operations omitted to fit the reply', g))
            ]
            self.assertTrue(omitted_folded_gaps)
            self.assertEqual(sum(omitted_folded_gaps), 6600 - len(nb_f['folded_operations']))
            self.assertNotIn('sleeping_work', fresh_f['now'])
            self.assertEqual(nb_f['sleeping_work']['total'], 1)

    def test_sleeping_work_worktree_list_failure_is_explicit_and_uncached(self):
        import om_admin_store as st
        import om_core as c
        import om_monitor as mon
        from om_work import status as om_st

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            dev_root = root / 'dev'
            wt_root = root / 'worktrees'
            git_env = {
                'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
                'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
                'HOME': str(root), 'PATH': '/usr/bin:/bin',
            }

            def make_repo_with_orphan(name, wt_name):
                repo = dev_root / name
                wt = wt_root / name / wt_name
                repo.mkdir(parents=True)
                wt.parent.mkdir(parents=True)
                subprocess.check_call(['git', 'init', '-b', 'main', str(repo)],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
                (repo / 'README.md').write_text('base\n', encoding='utf-8')
                subprocess.check_call(['git', '-C', str(repo), 'add', 'README.md'], env=git_env)
                subprocess.check_call(['git', '-C', str(repo), 'commit', '-m', 'init'],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
                subprocess.check_call(['git', '-C', str(repo), 'worktree', 'add', '-b', f'feat-{wt_name}', str(wt)],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
                (wt / 'work.txt').write_text('ahead\n', encoding='utf-8')
                subprocess.check_call(['git', '-C', str(wt), 'add', 'work.txt'], env=git_env)
                subprocess.check_call(['git', '-C', str(wt), 'commit', '-m', 'ahead'],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
                return repo

            repo_alpha = make_repo_with_orphan('alpha', 'wt-alpha')
            repo_beta = make_repo_with_orphan('beta', 'wt-beta')
            real_check_output = subprocess.check_output

            # 1. Single registered checkout worktree-list timeout/failure: explicit incomplete, zero invented rows
            for exc_factory in (
                lambda cmd: subprocess.TimeoutExpired(cmd, 3),
                lambda cmd: subprocess.CalledProcessError(128, cmd),
            ):
                def fail_alpha(cmd, *args, _exc=exc_factory, **kwargs):
                    if 'worktree' in cmd and str(repo_alpha) in cmd:
                        raise _exc(cmd)
                    return real_check_output(cmd, *args, **kwargs)

                with patch.object(subprocess, 'check_output', side_effect=fail_alpha):
                    res = proj.sleeping_work_summary(['alpha'], dev_root=dev_root, worktrees_root=wt_root)
                self.assertFalse(res['complete'])
                self.assertEqual(res['failed_repos'], ['alpha'])
                self.assertEqual(res['total'], 0)
                self.assertEqual(res['unknown'], 0)
                self.assertEqual(res['rows'], [])

            # 2. Partial failure across two checkouts: keeps alpha's valid row and flags beta as failed
            def fail_beta(cmd, *args, **kwargs):
                if 'worktree' in cmd and str(repo_beta) in cmd:
                    raise subprocess.TimeoutExpired(cmd, 3)
                return real_check_output(cmd, *args, **kwargs)

            with patch.object(subprocess, 'check_output', side_effect=fail_beta):
                partial = proj.sleeping_work_summary(['alpha', 'beta'], dev_root=dev_root, worktrees_root=wt_root)
            self.assertFalse(partial['complete'])
            self.assertEqual(partial['failed_repos'], ['beta'])
            self.assertEqual(partial['total'], 1)
            self.assertEqual(partial['orphans'], 1)
            self.assertEqual(partial['rows'][0]['worktree'], 'wt-alpha')

            # 3. Real publish + shared Monitor.project_status cache: failure surfaces Workboard gap and never caches
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.4'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            admin = types.SimpleNamespace(store=store, registered=('alpha',))
            now = [1_764_150_000.0]
            should_fail = [True]
            wt_list_calls = []

            def controlled_git(cmd, *args, **kwargs):
                if 'worktree' in cmd and str(repo_alpha) in cmd:
                    wt_list_calls.append(now[0])
                    if should_fail[0]:
                        raise subprocess.TimeoutExpired(cmd, 3)
                return real_check_output(cmd, *args, **kwargs)

            def fake_generate(source, *, now=None, previous=None, silent_proofs=None):
                ts = float(now)
                return {
                    'generated_at': ts,
                    'text': 'OS status status ok',
                    'digest': 'ok',
                    'board': {'work': [], 'agents': [], 'releases': [], 'gaps': [], 'incomplete': []},
                }

            class _FakeSlowSource:
                def __init__(self, adm, **kw):
                    pass

                def __call__(self, name):
                    if name in ('github', 'closed'):
                        return []
                    raise ValueError('unavailable')

            monitor = mon.Monitor(store=store, root=mon_dir, admin=lambda: admin, clock=lambda: now[0])
            with (patch.object(c, 'DEV_ROOT', dev_root),
                  patch.object(c, 'WORKTREES', wt_root),
                  patch.object(c, 'HOME', root),
                  patch.object(c, 'uidgid', return_value=(1000, 1000)),
                  patch.object(om_st, 'Sources', _FakeSlowSource),
                  patch.object(om_st, 'generate', side_effect=fake_generate),
                  patch.object(om_st, '_relay_public_bot', return_value=None),
                  patch.object(om_st, 'workboard_usage', return_value={'providers': [], 'gaps': []}),
                  patch.object(proj, '_read_usage_projection', return_value={'providers': [], 'gaps': []}),
                  patch.object(om_st, 'concierge_agent', return_value={'id': 'role:concierge', 'who': 'OM Hermes',
                                                                       'project': '', 'agent': 'hermes', 'model': '',
                                                                       'effort': '', 'state': 'idle', 'source': ''}),
                  patch.object(subprocess, 'check_output', side_effect=controlled_git)):
                # Tick 1 (slow refresh fails cold -> hot publishes explicit incomplete + gaps with 0 hot Git calls)
                monitor.refresh_inputs(force=True)
                after_slow1 = len(wt_list_calls)
                self.assertEqual(after_slow1, 1)
                monitor.project_status()
                self.assertEqual(len(wt_list_calls), after_slow1, 'Hot project_status must run 0 Git subprocesses')
                doc1 = proj.read_published(mon_dir / 'om.json', now=now[0] + 1)
                self.assertFalse(doc1['sleeping_work']['complete'])
                self.assertEqual(doc1['sleeping_work']['failed_repos'], ['alpha'])
                self.assertEqual(doc1['sleeping_work']['total'], 0)
                self.assertEqual(doc1['sleeping_work']['rows'], [])
                expected_gap = 'Sleeping work: could not list worktrees for alpha'
                self.assertIn(expected_gap, doc1['board']['build'][0]['gaps'])
                self.assertIn(expected_gap, doc1['now']['build'][0]['gaps'])

                # Tick 2 (30s later, still failing -> slow retries failed source, hot still runs 0 Git calls)
                now[0] += 30.0
                before_tick2 = len(wt_list_calls)
                monitor.refresh_inputs()
                self.assertGreater(len(wt_list_calls), before_tick2)
                after_slow2 = len(wt_list_calls)
                monitor.project_status()
                self.assertEqual(len(wt_list_calls), after_slow2)
                doc2 = proj.read_published(mon_dir / 'om.json', now=now[0] + 1)
                self.assertFalse(doc2['sleeping_work']['complete'])
                self.assertIn(expected_gap, doc2['now']['build'][0]['gaps'])

                # Tick 3 (Git recovers -> slow scans once & swaps cache; hot picks it up with 0 Git calls)
                should_fail[0] = False
                now[0] += 30.0
                before_tick3 = len(wt_list_calls)
                monitor.refresh_inputs()
                self.assertEqual(len(wt_list_calls) - before_tick3, 1)
                after_slow3 = len(wt_list_calls)
                monitor.project_status()
                self.assertEqual(len(wt_list_calls), after_slow3)
                doc3 = proj.read_published(mon_dir / 'om.json', now=now[0] + 1)
                self.assertTrue(doc3['sleeping_work']['complete'])
                self.assertEqual(doc3['sleeping_work']['failed_repos'], [])
                self.assertEqual(doc3['sleeping_work']['total'], 1)
                self.assertEqual(doc3['sleeping_work']['orphans'], 1)
                self.assertEqual(doc3['now']['build'][0]['sleeping_work']['rows'][0]['worktree'], 'wt-alpha')
                self.assertNotIn(expected_gap, doc3['board']['build'][0]['gaps'])
                self.assertNotIn(expected_gap, doc3['now']['build'][0]['gaps'])

                # Tick 4 (warm healthy cache within 10m TTL): 0 additional Git scans on both hot and slow
                now[0] += 60.0
                store.update_state(lambda s: s.update(setup={'release': '5.0.7'}))
                before_tick4 = len(wt_list_calls)
                monitor.project_status()
                monitor.refresh_inputs()
                self.assertEqual(len(wt_list_calls), before_tick4)

                # Tick 5 (after 10-min expiry): slow performs 1 fresh scan; hot still runs 0 Git calls
                now[0] += proj.LEDGER_CACHE_S + 1.0
                before_tick5 = len(wt_list_calls)
                monitor.refresh_inputs()
                self.assertEqual(len(wt_list_calls) - before_tick5, 1)
                after_slow5 = len(wt_list_calls)
                monitor.project_status()
                self.assertEqual(len(wt_list_calls), after_slow5)

                # Standalone legacy cache helper tests: incomplete or legacy entries rebuild on direct helper calls
                cache_file = mon_dir / proj.WRITER_CACHE_NAME
                cache_file.write_text(json.dumps({
                    'sleeping_work': {'total': 0, 'to_land': 0, 'orphans': 0, 'stale_base': 0, 'merged': 0,
                                      'unknown': 0, 'complete': False, 'failed_repos': ['alpha'], 'rows': []},
                    'sleeping_work_at': now[0],
                    'sleeping_work_repos': ['alpha'],
                }), encoding='utf-8')
                before_stale_cache = len(wt_list_calls)
                recovered = proj.load_cached_sleeping_work(['alpha'], mon_dir, now[0] + 5.0)
                self.assertEqual(len(wt_list_calls) - before_stale_cache, 1)
                self.assertTrue(recovered['complete'])
                self.assertEqual(recovered['total'], 1)

                # Legacy cache written by earlier scan format (no `complete` field) rebuilds on direct helper
                legacy_failed_cache = {
                    'sleeping_work': {'total': 0, 'to_land': 0, 'orphans': 0, 'stale_base': 0, 'merged': 0,
                                      'unknown': 0, 'rows': []},
                    'sleeping_work_at': now[0],
                    'sleeping_work_repos': ['alpha'],
                }
                cache_file.write_text(json.dumps(legacy_failed_cache), encoding='utf-8')
                should_fail[0] = False
                before_legacy_recover = len(wt_list_calls)
                rebuilt = proj.load_cached_sleeping_work(['alpha'], mon_dir, now[0] + 5.0)
                self.assertEqual(len(wt_list_calls) - before_legacy_recover, 1)
                self.assertTrue(rebuilt['complete'])
                self.assertEqual(rebuilt['failed_repos'], [])
                self.assertEqual(rebuilt['total'], 1)
                self.assertEqual(rebuilt['rows'][0]['worktree'], 'wt-alpha')
                before_warm = len(wt_list_calls)
                warm = proj.load_cached_sleeping_work(['alpha'], mon_dir, now[0] + 30.0)
                self.assertEqual(len(wt_list_calls), before_warm)
                self.assertEqual(warm, rebuilt)

    def test_monitor_refresh_and_publish_share_ten_minute_sleeping_work_cache(self):
        import om_admin_store as st
        import om_core as c
        import om_monitor as mon
        from om_work import status as om_st

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.4'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            admin = types.SimpleNamespace(store=store, registered=('os',))
            now = [1_764_150_000.0]
            calls = []

            def fake_sleeping(registered, **kwargs):
                calls.append((list(registered), now[0]))
                return {
                    'total': 1, 'to_land': 0, 'orphans': 1, 'stale_base': 0, 'merged': 0, 'unknown': 0,
                    'complete': True, 'failed_repos': [],
                    'rows': [{'repo': 'os', 'worktree': 'sleep-1', 'branch': 'feat-1',
                              'ahead': 1, 'behind': 0, 'verdict': 'orphan'}],
                }

            def fake_generate(source, *, now=None, previous=None, silent_proofs=None):
                ts = float(now)
                return {
                    'generated_at': ts,
                    'text': 'OS status status ok',
                    'digest': 'ok',
                    'board': {'work': [], 'agents': [], 'releases': [], 'gaps': [], 'incomplete': []},
                }

            class _FakeSlowSource:
                def __init__(self, adm, **kw):
                    pass

                def __call__(self, name):
                    if name in ('github', 'closed'):
                        return []
                    raise ValueError('unavailable')

            monitor = mon.Monitor(store=store, root=mon_dir, admin=lambda: admin, clock=lambda: now[0])
            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(c, 'uidgid', return_value=(1000, 1000)),
                  patch.object(om_st, 'Sources', _FakeSlowSource),
                  patch.object(om_st, 'generate', side_effect=fake_generate),
                  patch.object(om_st, '_relay_public_bot', return_value=None),
                  patch.object(om_st, 'workboard_usage', return_value={'providers': [], 'gaps': []}),
                  patch.object(proj, '_read_usage_projection', return_value={'providers': [], 'gaps': []}),
                  patch.object(om_st, 'concierge_agent', return_value={'id': 'role:concierge', 'who': 'OM Hermes',
                                                                       'project': '', 'agent': 'hermes', 'model': '',
                                                                       'effort': '', 'state': 'idle', 'source': ''}),
                  patch.object(proj, 'sleeping_work_summary', side_effect=fake_sleeping)):
                # Slow timer populates sleeping_work once; hot project_status consumes it with 0 Git scans
                slow1 = monitor.refresh_inputs(force=True)
                self.assertEqual(slow1['om_inputs']['status'], 'refreshed')
                self.assertEqual(len(calls), 1)
                res1 = monitor.project_status()
                self.assertEqual(res1['om_status']['status'], 'generated')
                self.assertEqual(len(calls), 1)
                doc1 = proj.read_published(mon_dir / 'om.json', now=now[0] + 1)
                self.assertEqual(doc1['now']['build'][0]['sleeping_work']['total'], 1)

                # Mutate store input and rebuild 60 seconds later: 0 scans on hot or slow within 10-minute cache
                now[0] += 60.0
                store.update_state(lambda s: s.update(setup={'release': '5.0.5'}))
                res2 = monitor.project_status()
                self.assertEqual(res2['om_status']['status'], 'generated')
                self.assertEqual(len(calls), 1)

                # After 10-minute cache expires: hot STILL runs 0 scans; slow runs 1 fresh scan
                now[0] += proj.LEDGER_CACHE_S + 1.0
                store.update_state(lambda s: s.update(setup={'release': '5.0.6'}))
                res3 = monitor.project_status()
                self.assertEqual(res3['om_status']['status'], 'generated')
                self.assertEqual(len(calls), 1, 'Hot project_status must never run sleeping_work_summary')
                slow2 = monitor.refresh_inputs()
                self.assertEqual(slow2['om_inputs']['status'], 'refreshed')
                self.assertEqual(len(calls), 2)

                # A standalone publish uses the sampled slow cache when present.
                now[0] += proj.LEDGER_CACHE_S + 1.0
                proj.publish(admin, publish_path=mon_dir / 'om-direct.json', state_dir=mon_dir,
                             now=now[0], force=True, refresh_status=True)
                self.assertEqual(len(calls), 2)

                # A cold standalone publish shares one fallback scan across both stages.
                cold_dir = root / 'standalone'
                proj.publish(admin, publish_path=cold_dir / 'om.json', state_dir=cold_dir,
                             now=now[0], force=True, refresh_status=True)
                self.assertEqual(len(calls), 3)


class ServerDirectReadTests(unittest.TestCase):
    """FB-13 Acceptance: /api/om* reads /run/om-admin/om/om.json directly with ETag; ANY Popen or socket raises."""

    def test_bound_steps_fit_the_compact_resident_replies_across_expiry(self):
        import om_admin_store as st
        from om_work import board as ob
        from om_work import slow_inputs as inputs
        from test_om_board import OwnerAnswersSocketTests, readings

        records = OwnerAnswersSocketTests()
        self.addCleanup(records.doCleanups)
        records.setUp()
        commit = readings()('dev')['source_commit']
        check = "printf '%s\\n' '" + '样' * 1250 + "'"
        ids = [f'check-release-{i:02d}' for i in range(ob.OPEN_STEPS)]
        for ident in ids:
            records.add(ident, release=commit, title='Check the installed release', why='Check the reported release.',
                        parts=[{'kind': 'command', 'where': 'on dev', 'text': check}],
                        expect='The reported release matches.')
        private_answer = 'Private answer beside the release checks'
        records.record(private_answer)
        answers = records.call(records.request)['answers']

        monitor = records.tmp / 'monitor'
        snapshot_path = monitor / 'om-status.json'
        snapshot = st.read_json(snapshot_path)
        snapshot['board']['work'] = [
            {'id': f'os#{1000 + i}', 'repo': 'os', 'number': 1000 + i,
             'lane': 'now', 'title': f'Work item {i:03d} ' + '样' * 75, 'activity': 'working'}
            for i in range(76)
        ]
        st.write_atomic(snapshot_path, st.canonical(snapshot))

        sleeping = {'total': 64, 'to_land': 0, 'orphans': 64, 'stale_base': 0, 'merged': 0, 'unknown': 0,
                    'complete': False, 'gap': 'Sleeping work: fixture scan incomplete', 'rows': [
                        {'repo': 'os', 'worktree': f'work-{i:02d}', 'branch': 'feature-' + '样' * 80,
                         'ahead': 1, 'behind': 0, 'verdict': 'orphan'} for i in range(64)]}
        usage = {'providers': [{'provider': 'claude', 'used_percent': 8, 'fresh_until': proj.iso(records.now + 30)}]}
        path = records.tmp / 'om/om.json'
        with (patch.object(inputs, 'sleeping_work_for', return_value=sleeping),
              patch.object(proj, '_read_usage_projection', return_value=usage)):
            result = proj.publish(records.admin, publish_path=path, state_dir=monitor, now=records.now,
                                  refresh_status=False, cached_inputs={}, fingerprint_parts=([], {}))
        self.assertEqual(result['status'], 'generated')
        raw = path.read_bytes()
        self.assertNotIn(private_answer.encode(), raw)

        app = ui_server.App.__new__(ui_server.App)
        app.ask = Mock(side_effect=AssertionError('resident read called the owner socket'))
        deadline = records.now + proj.MAX_AGE_S

        async def get(view, at):
            request = types.SimpleNamespace(target=f'/api/om?view={view}', query={'view': [view]}, has_body=False,
                                            header=lambda name, default=None: default)
            writer = types.SimpleNamespace(buf=bytearray())
            writer.write = writer.buf.extend

            async def drain():
                pass

            writer.drain = drain
            with (patch.object(ui_server, 'OM_PROJECTION_PATH', path),
                  patch.object(proj, 'time', types.SimpleNamespace(time=lambda: at))):
                self.assertEqual(await app.api_om(request, writer, {'names': [], 'port': 443}), 200)
            headers, body = bytes(writer.buf).split(b'\r\n\r\n', 1)
            self.assertIn(f'Content-Length: {len(body)}'.encode(), headers)
            self.assertNotIn(private_answer.encode(), body)
            field = 'tab' if view == 'steps' else 'board'
            return len(body), json.loads(body)[field]

        for view in ('board', 'now'):
            with self.subTest(view=view):
                fresh_bytes, fresh = asyncio.run(get(view, deadline))
                expired_bytes, expired = asyncio.run(get(view, deadline + 0.01))
                build, aged_build = ((page['build'] if view == 'steps' else page['build'][0])
                                     for page in (fresh, expired))
                self.assertFalse(build['stale'])
                self.assertTrue(aged_build['stale'])
                self.assertEqual([row['id'] for row in fresh['steps'] if row['status'] == 'open'], ids)
                self.assertTrue(all(row['blocker'] == '' for row in fresh['steps']))
                self.assertEqual(expired['steps'], [dict(row, blocker=ob.BOUND_RELEASE_BLOCKER) for row in fresh['steps']])
                if view == 'now':
                    self.assertIn('now_only', build)
                    self.assertTrue(all(row['part_count'] == 1 and not row['parts'] for row in fresh['steps']))
                else:
                    self.assertTrue(all(row['parts'] == [{'kind': 'command', 'where': 'on dev', 'text': check}]
                                        for row in fresh['steps']))
                    self.assertTrue(all(row['why'] == 'Check the reported release.' for row in fresh['steps']))
                    self.assertNotIn('step_expectations', build)
                if view != 'steps':
                    for observation in (build, aged_build):
                        self.assertEqual(observation['steps_open'], len(ids))
                        self.assertEqual(observation['release_steps'], {commit: ids})
                        self.assertEqual(observation['sleeping_work']['total'], sleeping['total'])
                        self.assertIn(sleeping['gap'], observation['gaps'])
                self.assertLessEqual(fresh_bytes, ob.REPLY_BYTES)
                self.assertLessEqual(expired_bytes, ob.REPLY_BYTES)
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(records.call(records.request)['answers'], answers)

    def test_api_om_reads_published_json_with_etag_and_zero_popen_or_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            om_path = root / 'om.json'
            req_path = root / 'refresh.req'
            now = 1_764_150_000.0
            sleeping = {'total': 1, 'to_land': 1, 'orphans': 0, 'stale_base': 0, 'merged': 0, 'unknown': 0,
                        'rows': [{'repo': 'os', 'worktree': 't1', 'branch': 'feat-t1',
                                  'ahead': 1, 'behind': 0, 'verdict': 'to_land'}]}
            payload = {
                'schema': proj.SCHEMA,
                'status': 'generated',
                'generated_at': now,
                'as_of': '2026-11-26T10:00:00+08:00',
                'max_age_s': proj.MAX_AGE_S,
                'fingerprint': 'sha256:' + 'a' * 64,
                'text': 'OS status snapshot text',
                'board': {'work': [], 'releases': [], 'agents': [
                    {'agent': 'antigravity', 'model': 'claude-opus-5-5-high', 'effort': 'high', 'pool': 'agy-claude'}],
                    'steps': [], 'build': [{'stale': False, 'sleeping_work': sleeping}]},
                'now': {'work': [], 'releases': [], 'agents': [], 'steps': [],
                        'build': [{'stale': False, 'sleeping_work': sleeping}]},
                'tabs': {'agents': {'build': {'stale': False, 'sleeping_work': sleeping}, 'agents': [
                    {'agent': 'antigravity', 'model': 'gemini-4-neon-high', 'effort': 'high', 'pool': 'agy-gemini'}]}},
                'first': {'seen': '10:00', 'stale': False, 'total': 0, 'rows': []},
            }
            proj._atomic_publish(om_path, payload)

            class FakeWriter:
                def __init__(self):
                    self.buf = bytearray()
                def write(self, data):
                    self.buf.extend(data)
                async def drain(self):
                    pass

            class FakeRequest:
                def __init__(self, target, query=None, headers=None):
                    self.target = target
                    self.query = query or {}
                    self._headers = {k.lower(): v for k, v in (headers or {}).items()}
                    self.has_body = False
                def header(self, name, default=''):
                    return self._headers.get(name.lower(), default)

            app = ui_server.App.__new__(ui_server.App)
            app.ask = lambda *a, **k: (_ for _ in ()).throw(AssertionError('api_om must not call facade/socket'))
            settings = {'names': [], 'port': 443}

            async def exercise():
                with (patch.object(ui_server, 'OM_PROJECTION_PATH', om_path),
                      patch.object(ui_server, 'OM_REFRESH_REQUEST_PATH', req_path),
                      patch.object(proj, 'time', types.SimpleNamespace(time=lambda: now + 10)),
                      patch.object(subprocess, 'Popen', side_effect=AssertionError('no Popen in /api/om')),
                      patch.object(socket.socket, 'connect', side_effect=AssertionError('no socket in /api/om'))):
                    # 1. GET /api/om?view=board -> 200 + ETag
                    w1 = FakeWriter()
                    code1 = await app.api_om(FakeRequest('/api/om?view=board', {'view': ['board']}), w1, settings)
                    self.assertEqual(code1, 200)
                    raw1 = w1.buf.decode('utf-8')
                    etag, = [line.removeprefix('ETag: ') for line in raw1.split('\r\n') if line.startswith('ETag: ')]
                    body1 = json.loads(raw1.split('\r\n\r\n', 1)[1])
                    self.assertEqual(body1['board']['agents'][0]['pool'], 'agy-claude')
                    self.assertEqual(body1['board']['build'][0]['sleeping_work']['total'], 1)
                    self.assertEqual(body1['board']['build'][0]['age_s'], 10.0)
                    # 1b. GET /api/om?view=now -> 200 with build[0].sleeping_work for Workboard header & fold
                    w1b = FakeWriter()
                    code1b = await app.api_om(FakeRequest('/api/om?view=now', {'view': ['now']}), w1b, settings)
                    self.assertEqual(code1b, 200)
                    body1b = json.loads(w1b.buf.decode('utf-8').split('\r\n\r\n', 1)[1])
                    self.assertEqual(body1b['board']['build'][0]['sleeping_work']['total'], 1)
                    self.assertEqual(body1b['board']['build'][0]['sleeping_work']['rows'][0]['worktree'], 't1')
                    # 2. If-None-Match -> 304 Not Modified
                    w2 = FakeWriter()
                    code2 = await app.api_om(
                        FakeRequest('/api/om?view=board', {'view': ['board']}, {'If-None-Match': etag}), w2, settings)
                    self.assertEqual(code2, 304)
                    # 3. GET /api/om?view=agents -> 200 directly from published tabs
                    w3 = FakeWriter()
                    code3 = await app.api_om(FakeRequest('/api/om?view=agents', {'view': ['agents']}), w3, settings)
                    self.assertEqual(code3, 200)
                    body3 = json.loads(w3.buf.decode('utf-8').split('\r\n\r\n', 1)[1])
                    self.assertEqual(body3['tab']['agents'][0]['pool'], 'agy-gemini')
                    # 4. GET /api/om?view=board&fresh=1 -> returns current snapshot immediately & touches refresh.req
                    w4 = FakeWriter()
                    code4 = await app.api_om(
                        FakeRequest('/api/om?view=board&fresh=1', {'view': ['board'], 'fresh': ['1']}), w4, settings)
                    self.assertEqual(code4, 200)
                    self.assertTrue(req_path.exists())

            asyncio.run(exercise())

    def test_r8_monitor_project_status_skips_refresh_when_inputs_unchanged(self):
        import om_admin_store as st
        import om_monitor as mon
        from om_work import status as om_st

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            store = st.Store(base / 'admin', base / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': 't'}, monitoring={'state': 'active'}))
            admin = types.SimpleNamespace(store=store, registered=['os'])
            mon_dir = base / 'monitor'
            mon_dir.mkdir()
            calls = []

            def fake_build(adm, cache, ts, *, monitor_dir=None, refresh_status=True, **kwargs):
                calls.append((ts, refresh_status))
                return {
                    'text': 'ok',
                    'board': {'agents': [], 'work': [], 'needs_j3w1': [], 'build': [{'records_at': 'now'}]},
                    'now': {'agents': [], 'work': [], 'needs_j3w1': [], 'build': [{'records_at': 'now'}]},
                    'first': {'ok': True},
                    'tabs': {},
                    'sleeping_work': [],
                }

            now = [1_790_000_000.0]
            refresh_calls = []

            def fake_refresh(adm_factory, *, now=None, root=None):
                refresh_calls.append(now)
                return {'status': 'generated', 'at': int(now)}

            import om_core as c
            monitor = mon.Monitor(store=store, root=mon_dir, admin=lambda: admin, clock=lambda: now[0])
            with patch.object(c, 'HOME', base), \
                    patch.object(proj, '_default_build', side_effect=fake_build), \
                    patch.object(om_st, 'refresh', side_effect=fake_refresh):
                first = monitor.project_status()
                self.assertEqual(first['om_status']['status'], 'generated')
                self.assertEqual(len(refresh_calls), 1)
                self.assertEqual(len(calls), 1)

                now[0] += 120.0
                second = monitor.project_status()
                self.assertEqual(second['om_status']['status'], 'unchanged')
                self.assertTrue(second['om_status']['skipped'])
                self.assertEqual(len(refresh_calls), 1, 'Unchanged tick must not call om_work.status.refresh()')
                self.assertEqual(len(calls), 1, 'Unchanged tick must perform 0 rebuilds')

    def test_r9_refresh_drop_folder_tmpfiles_and_controller_sandbox(self):
        root = pathlib.Path(__file__).resolve().parent.parent
        tmpfiles = om_settings.render_unit_template((root / 'kit/templates/om-admin.tmpfiles').read_text())
        self.assertIn(f'd /run/om-admin/om 0750 root {LINUX_USER} -', tmpfiles)
        self.assertIn(f'd /run/om-admin/om-refresh 0770 root {LINUX_USER} -', tmpfiles)
        controller = (root / 'kit/templates/om-browser-controller.service').read_text()
        self.assertIn('ProtectSystem=strict', controller)
        self.assertIn('ReadWritePaths=@I_RUNTIME@ -/run/om-admin/om-refresh', controller)
        path_unit = (root / 'kit/templates/om-projection.path').read_text()
        self.assertIn('PathExists=/run/om-admin/om/wake.pending', path_unit)
        self.assertIn('PathExists=/run/om-admin/om-refresh/refresh.req', path_unit)
        self.assertNotIn('PathChanged=', path_unit)
        self.assertNotIn('PathModified=', path_unit)
        self.assertIn('WantedBy=timers.target', path_unit)
        self.assertEqual(proj.REFRESH_REQUEST_PATH, pathlib.Path('/run/om-admin/om-refresh/refresh.req'))

    def test_default_build_keeps_snapshots_in_sync_as_installed_tools_change(self):
        from unittest.mock import Mock
        import om_admin_store as st
        import om_core as c
        from om_work import board as ob
        from om_work import status as om_st

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.2'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            publish_path = root / 'om/om.json'
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            dev_root = root / 'dev'
            wt_root = root / 'worktrees'
            dev_root.mkdir()
            wt_root.mkdir()

            commit = 'a' * 40
            t0 = om_st.dt.datetime(2026, 11, 26, 17, 1, tzinfo=om_st.CHINA).timestamp()
            dev_502 = dict(state='ok', version='5.0.2', source_commit=commit,
                           source_tree='c' * 40, manifest_digest='d' * 64)
            phase = {'dev': dev_502, 'tools': {'Pod': '0.23.0', 'Orca': '1.4.278'}}
            real_sources = om_st.Sources

            def make_sources(owner, **source_kw):
                source = real_sources(owner, **source_kw)
                native = Mock()

                def call(argv, **kw):
                    if argv and argv[0] == 'gh':
                        return 0, b'[]', b''
                    raise AssertionError(argv)

                native.call.side_effect = call
                native.pod_objectives.return_value = []
                native.orca.return_value = {
                    'ok': True, '_meta': {'runtimeId': 'rt-fixture'},
                    'result': {'worktrees': [], 'truncated': False, 'totalCount': 0,
                               'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}},
                }
                source.native = native
                source.release_tool_versions = Mock(return_value=dict(phase['tools']))
                source.digest_observation = None
                return source

            admin = types.SimpleNamespace(
                store=store, registered=('os',), policy={},
                state=lambda: {'epoch': 1, 'mode': 'normal'},
            )

            def fake_native_orca(*words, **kw):
                if words == ('account', 'list') and kw.get('bounded_read') is True:
                    return {'ok': False, 'error': 'fixture unavailable'}
                raise AssertionError((words, kw))

            def run_publish(ts):
                with patch.object(c, 'DEV_ROOT', dev_root), \
                        patch.object(c, 'WORKTREES', wt_root), \
                        patch.object(c, 'HOME', root), \
                        patch('om_admin_fam_pod.Native.orca', side_effect=fake_native_orca), \
                        patch.object(om_st, 'Sources', side_effect=make_sources), \
                        patch.object(om_st, '_relay_public_bot', return_value=None), \
                        patch.object(om_st.c, 'uidgid', return_value=(1000, 1000)), \
                        patch.object(om_st, 'workboard_usage', return_value={}), \
                        patch.object(om_st, 'concierge_agent', return_value={
                            'id': 'role:concierge', 'who': 'OM Hermes', 'project': '', 'agent': 'hermes',
                            'model': '', 'effort': '', 'state': 'idle', 'source': 'fixture'}), \
                        patch.object(om_st, '_read_dev_receipt', side_effect=FileNotFoundError), \
                        patch('om_kit.installed_release', return_value=phase['dev']), \
                        patch('om_owner_requests.Requests.rows', return_value=[]), \
                        patch('om_roles_thin.RoleRecords.rows', return_value=[]), \
                        patch('om_orca_resume._manifests', return_value=[]), \
                        patch('om_admin_fam_edge.check_target', return_value=None), \
                        patch.object(store, 'list', return_value=[]):
                    res = proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=ts,
                                       force=True, pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=True)
                self.assertEqual(res['status'], 'generated')
                return proj.read_published(publish_path, now=ts + 1)

            def assert_matching_snapshots(doc):
                now_b = doc['now']['build'][0]
                board_b = doc['board']['build'][0]
                self.assertNotIn('release_catalog_revision', now_b)
                self.assertNotIn('release_catalog_revision', board_b)
                self.assertEqual(board_b.get('snapshot_at'), now_b.get('snapshot_at'), 'board snapshot_at mismatch')
                self.assertEqual(board_b.get('stale'), now_b.get('stale'), 'board stale mismatch')
                self.assertNotIn('releases', doc['tabs'])
                self.assertNotIn('release-history', doc['tabs'])

            doc1 = run_publish(t0)
            assert_matching_snapshots(doc1)
            phase.update(tools={})
            doc2 = run_publish(t0 + 600)
            assert_matching_snapshots(doc2)
            seed2 = {r['version']: r for r in doc2['now']['build'][0]['release_rows'][:3]}
            self.assertEqual(seed2['5.0.2']['dev'], 'now')
            phase.update(tools={'Pod': '0.23.0', 'Orca': '1.4.279'})
            doc2b = run_publish(t0 + 630)
            assert_matching_snapshots(doc2b)
            status_rows2b = {r['id']: r for r in json.loads((mon_dir / 'om-status.json').read_text())['board']['release_rows']}
            self.assertEqual(status_rows2b['pod:0.23.0'], {
                'id': 'pod:0.23.0', 'product': 'Pod', 'version': '0.23.0',
                'summary': 'Installed version', 'issues': [], 'dev': 'now',
            })
            self.assertEqual(status_rows2b['orca:1.4.279'], {
                'id': 'orca:1.4.279', 'product': 'Orca', 'version': '1.4.279',
                'summary': 'Installed version', 'issues': [], 'dev': 'now',
            })
            self.assertNotIn('orca:1.4.278', status_rows2b)
            now_tools2b = {(r['product'], r['version']): r for r in doc2b['now']['build'][0]['release_rows']
                           if r.get('product') in ('Pod', 'Orca')}
            self.assertEqual(now_tools2b[('Pod', '0.23.0')]['dev'], 'now')
            self.assertEqual(now_tools2b[('Orca', '1.4.279')]['dev'], 'now')
            self.assertNotIn(('Orca', '1.4.278'), now_tools2b)

            phase.update(tools={'Pod': '0.23.0', 'Orca': '1.4.278'})
            doc3 = run_publish(t0 + 660)
            assert_matching_snapshots(doc3)

    def test_halted_publish_reports_only_verified_current_pod(self):
        from hashlib import sha256

        import om_admin_store as st
        from om_work import status as om_st
        import om_toolchain

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            admin = types.SimpleNamespace(store=store, registered=('os',), policy={})
            bundle = root / '.agents/skills/pod'
            (bundle / 'scripts').mkdir(parents=True)
            files = {'VERSION': b'0.23.31\n', 'SKILL.md': b'Fixture\n', '__init__.py': b'',
                     'scripts/pod.py': b'raise AssertionError("never execute the bundle")\n'}
            digest = sha256()
            for name, data in sorted(files.items()):
                (bundle / name).write_bytes(data)
                digest.update(name.encode() + b'\0' + len(data).to_bytes(8, 'big') + data)
            receipt = root / '.local/share/pod/install.json'
            receipt.parent.mkdir(parents=True)
            receipt_data = {'schema': 'pod-install/v1', 'status': 'installed',
                            'target': {'version': '0.23.31', 'digest': digest.hexdigest()}}
            monitor = root / 'monitor'
            monitor.mkdir()
            snapshot = monitor / 'om-status.json'
            now = 1_790_000_000.0
            unit = 'om-hermes-observe-112233445566'
            historical = {'id': 'pod:0.23.30', 'product': 'Pod', 'version': '0.23.30', 'date': '2026-09-30',
                          'summary': 'OS pin', 'issues': [], 'dev': 'now'}

            for retained, proof in ((False, 'verified'), (False, 'absent'),
                                    (True, 'verified'), (True, 'invalid')):
                with self.subTest(retained=retained, proof=proof):
                    snapshot.unlink(missing_ok=True)
                    if retained:
                        st.write_atomic(snapshot, st.canonical({'board': {
                            'release_rows': [historical], 'release_catalog_revision': 'a' * 64,
                            'release_catalog_observed_at': now - 30,
                        }}))
                    receipt.write_text(json.dumps(receipt_data))
                    if proof == 'absent':
                        receipt.unlink()
                    (bundle / 'scripts/pod.py').write_bytes(
                        b'changed' if proof == 'invalid' else files['scripts/pod.py'])

                    def generate(source, **_):
                        source._mark_cleanup_unknown_unit(unit)
                        return {'generated_at': now, 'text': 'fixture', 'digest': 'fixture', 'board': {
                            'release_history': {'notes': []},
                        }}

                    with (patch.object(om_st, 'generate', side_effect=generate),
                          patch.object(om_st, 'running_orca_release', return_value=None),
                          patch.object(om_st, 'workboard_usage', return_value={}),
                          patch.object(proj, '_read_usage_projection', return_value={}),
                          patch.object(om_toolchain, 'HOME', root),
                          patch.object(om_toolchain, 'pod_material', wraps=om_toolchain.pod_material) as verify,
                          patch.object(subprocess, 'Popen', side_effect=AssertionError('native read after halt')) as run):
                        doc = proj._default_build(admin, {}, now, monitor_dir=monitor, cached_inputs={})
                        verify.assert_called_once_with()
                        run.assert_not_called()

                    build = doc['now']['build'][0]
                    rows = [(row['product'], row['version'], row.get('dev')) for row in build.get('release_rows', [])]
                    expected = []
                    if proof == 'verified':
                        expected.append(('Pod', '0.23.31', 'now'))
                    self.assertEqual(rows, expected)
                    self.assertIn(om_st._cleanup_unknown_gap(unit), build['gaps'])
                    self.assertTrue(any('Release catalog' in gap for gap in build['gaps']))
                    self.assertNotIn('release_catalog_revision', build)
                    mon_board = json.loads(snapshot.read_text())['board']
                    self.assertNotIn('release_catalog_revision', mon_board)

    def test_publish_tool_only_empty_miss_recovery(self):
        from unittest.mock import Mock
        import om_admin_store as st
        import om_core as c
        from om_work import status as om_st

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '3.9.2'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            publish_path = root / 'om/om.json'
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            dev_root = root / 'dev'
            wt_root = root / 'worktrees'
            dev_root.mkdir()
            wt_root.mkdir()

            t0 = om_st.dt.datetime(2026, 11, 26, 17, 1, tzinfo=om_st.CHINA).timestamp()
            phase = {'tools': {'Pod': '0.23.0', 'Orca': '1.4.278'}}
            real_sources = om_st.Sources

            def make_sources(owner, **source_kw):
                source = real_sources(owner, **source_kw)
                native = Mock()

                def call(argv, **kw):
                    if argv and argv[0] == 'gh':
                        return 0, b'[]', b''
                    raise AssertionError(argv)

                native.call.side_effect = call
                native.pod_objectives.return_value = []
                native.orca.return_value = {
                    'ok': True, '_meta': {'runtimeId': 'rt-fixture'},
                    'result': {'worktrees': [], 'truncated': False, 'totalCount': 0,
                               'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}},
                }
                source.native = native
                source.release_tool_versions = Mock(return_value=dict(phase['tools']))
                source.digest_observation = None
                return source

            admin = types.SimpleNamespace(
                store=store, registered=('os',), policy={},
                state=lambda: {'epoch': 1, 'mode': 'normal'},
            )

            def fake_native_orca(*words, **kw):
                if words == ('account', 'list') and kw.get('bounded_read') is True:
                    return {'ok': False, 'error': 'fixture unavailable'}
                raise AssertionError((words, kw))

            def run_publish(ts):
                with patch.object(c, 'DEV_ROOT', dev_root), \
                        patch.object(c, 'WORKTREES', wt_root), \
                        patch.object(c, 'HOME', root), \
                        patch('om_admin_fam_pod.Native.orca', side_effect=fake_native_orca), \
                        patch.object(om_st, 'Sources', side_effect=make_sources), \
                        patch.object(om_st, '_relay_public_bot', return_value=None), \
                        patch.object(om_st.c, 'uidgid', return_value=(1000, 1000)), \
                        patch.object(om_st, 'workboard_usage', return_value={}), \
                        patch.object(om_st, 'concierge_agent', return_value={
                            'id': 'role:concierge', 'who': 'OM Hermes', 'project': '', 'agent': 'hermes',
                            'model': '', 'effort': '', 'state': 'idle', 'source': 'fixture'}), \
                        patch.object(om_st, '_read_dev_receipt', side_effect=FileNotFoundError), \
                        patch('om_kit.installed_release', return_value={}), \
                        patch('om_owner_requests.Requests.rows', return_value=[]), \
                        patch('om_roles_thin.RoleRecords.rows', return_value=[]), \
                        patch('om_orca_resume._manifests', return_value=[]), \
                        patch('om_admin_fam_edge.check_target', return_value=None), \
                        patch.object(store, 'list', return_value=[]):
                    res = proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=ts,
                                       force=True, pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=True)
                self.assertEqual(res['status'], 'generated')
                return proj.read_published(publish_path, now=ts + 1)

            def assert_no_revision(doc):
                now_b = doc['now']['build'][0]
                self.assertNotIn('release_catalog_revision', now_b)
                self.assertNotIn('release_catalog_revision', doc['board']['build'][0])

            doc0 = run_publish(t0)
            assert_no_revision(doc0)
            self.assertEqual([(r['product'], r['version']) for r in doc0['now']['build'][0]['release_rows']],
                             [('Pod', '0.23.0'), ('Orca', '1.4.278')])

            phase.update(tools={})
            doc_empty = run_publish(t0 + 300)
            assert_no_revision(doc_empty)
            self.assertEqual(doc_empty['now']['build'][0]['release_rows'], [])
            self.assertEqual(doc_empty['board']['build'][0]['release_rows'], [])
            phase.update(tools={'Pod': '0.23.0', 'Orca': '1.4.279'})
            doc_reinsert = run_publish(t0 + 600)
            assert_no_revision(doc_reinsert)
            self.assertEqual(
                [(r['product'], r['version'], r['dev']) for r in doc_reinsert['now']['build'][0]['release_rows']],
                [('Pod', '0.23.0', 'now'), ('Orca', '1.4.279', 'now')],
            )


class NormalizedOrcaUsageProjectionTests(unittest.TestCase):
    """#590 item 26: normalized Orca quota cache/history wired into /om projection page & tab readback."""

    def setUp(self):
        from om_work import agy_token_usage, token_usage

        # Projection fixtures control their own publication age. Token scans should
        # cover all fixture rows regardless of how fast the runner reads them.
        clock = types.SimpleNamespace(time=token_usage.time.time, monotonic=lambda: 0.0)
        self.enterContext(patch.object(token_usage, 'time', clock))
        self.enterContext(patch.object(agy_token_usage, 'time', clock))

    def test_board_task_usage_fit_requires_exact_worktree_and_issue(self):
        page = {'build': [{'timeline': {'work': {
            'fixture#1': {'task_worktree': 'fixture/task-one'},
            'fixture#2': {'task_worktree': 'fixture/task-two'},
        }}}]}
        first = {'worktree': 'fixture/task-one', 'task_cost': {'work_id': 'fixture#1', 'tokens': 30}}
        wrong = {'worktree': 'fixture/task-two', 'task_cost': {'work_id': 'fixture#1', 'tokens': 90}}
        usage = {'by_worktree': [first, wrong]}
        proj._attach_board_task_usage(page, usage, 4096)
        self.assertEqual(page['build'][0]['task_usage'], {'by_worktree': [first]})
        proj._attach_board_task_usage(page, usage, 128)
        self.assertNotIn('task_usage', page['build'][0])

    def test_publish_compact_usage_badge_preserves_task_usage_and_priority_queue_within_budget(self):
        import copy
        from om_work import board as ob

        now = 1_800_000_000.0
        fresh = proj.iso(now + 3600)
        resets = proj.iso(now + 86400)
        full_usage = {
            'ok': True,
            'state': 'ok',
            'stale': False,
            'source': 'orca-account-list',
            'providers': [{
                'provider': 'claude',
                'state': 'ok',
                'available': True,
                'stale': False,
                'used_percent': 41,
                'resets_at': resets,
                'fresh_until': fresh,
                'weekly': {'used_percent': 41, 'resets_at': resets, 'expired': False},
            }],
        }
        badge = proj._usage_tab_badge(full_usage)
        self.assertIsInstance(badge, dict)
        self.assertNotIn('by_worktree', badge)
        task_row = {'worktree': 'fixture/task-one', 'task_cost': {'work_id': 'fixture#1', 'tokens': 30}}
        priority_queue = {'rows': [{'work': '#968', 'reason': 'waiting for slot'}], 'observed_at': now, 'omitted': 0}
        snapshot = {
            'board': {
                'work': [],
                'agents': [],
                'steps': [],
                'build': [{
                    'stale': False,
                    'usage': badge,
                    'timeline': {'work': {'fixture#1': {'task_worktree': 'fixture/task-one'}}},
                }],
            },
            'now': {'build': [{'stale': False}]},
            'tabs': {
                'usage': {'build': {'stale': False, 'usage': full_usage}},
                'agents': {'agents': [], 'build': {'stale': False}},
            },
            'task_usage_source': {'by_worktree': [task_row]},
        }
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(proj, '_default_build', side_effect=lambda *a, **kw: copy.deepcopy(snapshot))):
            root = pathlib.Path(tmp)
            (root / 'watch.json').write_text(json.dumps({
                'priority_queue': priority_queue,
            }), encoding='utf-8')
            admin = types.SimpleNamespace(store=types.SimpleNamespace(root=root))
            pub = root / 'om.json'
            proj.publish(
                admin, publish_path=pub, state_dir=root, now=now, force=True,
                pod_dir=root / 'pod', pod_config=root / 'pod.yaml', orca_db=root / 'absent.db',
                previews_root=root / 'previews', monitor_findings_path=root / 'monitor-findings.json',
                fingerprint_parts=([], {}, []), cached_inputs={},
            )
            doc = proj.read_published(pub, now=now + 1)
        self.assertIsNotNone(doc)
        board_doc = doc['board']
        self.assertEqual(board_doc['build'][0]['usage']['providers'][0]['used_percent'], 41)
        self.assertEqual(board_doc['build'][0]['task_usage'], {'by_worktree': [task_row]})
        self.assertEqual(board_doc['priority_queue']['rows'], priority_queue['rows'])
        self.assertLessEqual(ob._wire(board_doc, compact=True), ob.REPLY_BYTES)

    def test_readback_usage_badge_guards_stale_tab_and_preserves_priority_queue_under_budget(self):
        from om_work import board as ob

        now = 1_800_000_000.0
        fresh = proj.iso(now + 3600)
        resets = proj.iso(now + 86400)
        full_usage = {
            'ok': True,
            'state': 'ok',
            'stale': False,
            'source': 'orca-account-list',
            'providers': [{
                'provider': 'claude',
                'state': 'ok',
                'available': True,
                'stale': False,
                'used_percent': 41,
                'resets_at': resets,
                'fresh_until': fresh,
                'weekly': {'used_percent': 41, 'resets_at': resets, 'expired': False},
            }],
        }
        priority_queue = {'rows': [{'work': '#968', 'reason': 'waiting for slot'}],
                          'observed_at': now, 'omitted': 0, 'stale': False}
        base_board = {
            'work': [],
            'agents': [],
            'steps': [],
            'build': [{'stale': False, 'age_s': 1.0}],
            'priority_queue': priority_queue,
            'body': '',
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'om.json'
            # Stale Usage tab build must never backfill into a fresh board.
            stale_tab_doc = {
                'schema': proj.SCHEMA,
                'generated_at': now,
                'max_age_s': 300,
                'board': json.loads(json.dumps(base_board)),
                'tabs': {'usage': {'build': {'stale': True, 'usage': full_usage}}},
            }
            path.write_text(json.dumps(stale_tab_doc), encoding='utf-8')
            stale_read = proj.read_published(path, now=now + 1)
            self.assertIsNotNone(stale_read)
            self.assertFalse(stale_read['board']['build'][0]['stale'])
            self.assertNotIn('usage', stale_read['board']['build'][0])

            # Under tight REPLY_BYTES budget, #968 priority queue takes precedence over the readback badge.
            tight_board = json.loads(json.dumps(base_board))
            base_len = ob._wire(tight_board, compact=True)
            tight_board['body'] = 'x' * max(0, ob.REPLY_BYTES - base_len - 20)
            tight_doc = {
                'schema': proj.SCHEMA,
                'generated_at': now,
                'max_age_s': 300,
                'board': tight_board,
                'tabs': {'usage': {'build': {'stale': False, 'usage': full_usage}}},
            }
            path.write_text(json.dumps(tight_doc), encoding='utf-8')
            tight_read = proj.read_published(path, now=now + 1)
            self.assertIsNotNone(tight_read)
            self.assertEqual(tight_read['board']['priority_queue']['rows'], priority_queue['rows'])
            self.assertEqual(tight_read['board']['priority_queue']['omitted'], 0)
            self.assertNotIn('usage', tight_read['board']['build'][0])
            self.assertLessEqual(ob._wire(tight_read['board'], compact=True), ob.REPLY_BYTES)

    def test_expired_task_timeline_retains_only_settled_review_facts(self):
        from om_work import board as ob

        wid = 'fixture#1'
        now = 1_795_764_600.0
        entry = {'events': [], 'omitted_events': 0, 'task_worktree': 'fixture/task-one',
                 'review_limit': {'failed': 2, 'cap': 2}, 'task_stage_coverage': 'today-partial',
                 'segments': [{'open_ended': True}],
                 'assignments': [{'assignment': 'a1', 'active': False, 'verdict': 'fail', 'accepted_at': ob._iso(now)},
                                 {'assignment': 'a2', 'active': True}]}
        timeline = {'work': {wid: entry}, 'omitted_rows': 0, 'omitted_events': 0}
        page = {'work': [{'id': wid}], 'build': [{'stale': False, 'timeline': timeline}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'om.json'
            proj._atomic_publish(path, {'schema': proj.SCHEMA, 'status': 'generated',
                                       'generated_at': now, 'board': page})
            read = proj.read_published(path, now=now + proj.MAX_AGE_S + 1)
        stale = read['board']['build'][0]['timeline']['work'][wid]
        self.assertTrue(read['board']['build'][0]['stale'])
        self.assertEqual(stale['task_stage_coverage'], 'unknown')
        self.assertTrue({'task_worktree', 'review_limit', 'segments'}.isdisjoint(stale))
        self.assertEqual([a['assignment'] for a in stale['assignments']], ['a1'])

    def test_native_agy_windows_with_unknown_resets_remain_visible(self):
        now = 1_795_764_600.0
        weekly = {'used_percent': 100.0, 'remaining_percent': 0.0, 'window_minutes': 10080,
                  'resets_at': None, 'expired': False}
        session = dict(weekly, used_percent=70.0, remaining_percent=30.0, window_minutes=300)
        snapshot = {
            'ok': True,
            'providers': {'antigravity': {'available': True}, 'codex': {'weekly': weekly}},
            'pools': {
                'agy-claude': {'source': 'agy-usage', 'available': True, 'state': 'ok',
                               'stale': False, 'weekly': weekly, 'session': session},
                'agy-gemini': {'source': 'orca', 'weekly': weekly},
            },
        }

        usage = proj.workboard_usage(snapshot, None, now, paused_agents=['agy-claude'], soft_drained_agents=[])
        providers = {item['provider']: item for item in usage['providers']}
        pools = providers['antigravity']['pools']
        self.assertEqual(pools['agy-claude']['weekly'],
                         {'used_percent': 100.0, 'resets_at': None, 'expired': False})
        self.assertEqual(pools['agy-claude']['session'],
                         {'used_percent': 70.0, 'resets_at': None, 'expired': False})
        self.assertTrue(pools['agy-claude']['paused'])
        self.assertIsNone(pools['agy-gemini']['weekly'])
        self.assertIsNone(providers['codex']['weekly'])

    @staticmethod
    def _fixture() -> dict:
        path = pathlib.Path(__file__).resolve().parent / 'fixtures/orca-account-quota.json'
        return json.loads(path.read_text(encoding='utf-8'))

    def test_real_capture_fixture_flows_through_single_orca_read_to_board_now_and_usage_tab(self):
        import om_admin_store as st
        import om_core as c
        import om_orca_quota as oq

        raw_fixture = self._fixture()
        # Fixture updatedAt ~ 1795764537.674s; choose now shortly after so all readings are fresh & unexpired.
        now = 1_795_764_600.0
        raw_fixture['result']['rateLimits']['claude']['weekly']['resetsAt'] = (now + 30.25) * 1000
        raw_fixture['result']['rateLimits']['codex']['updatedAt'] = (now - 550.25) * 1000
        snapshot_at = now - 20.0

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\nsoft_drained_agents: [agy-claude]\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=())

            om_status_doc = {
                'generated_at': snapshot_at,
                'board': {
                    'work': [],
                    'agents': [
                        {'id': 'agy:n1', 'node': 'n1', 'who': 'w1', 'role': 'implementer', 'agent': 'antigravity',
                         'model': 'gemini-4-neon-high', 'model_source': 'antigravity-current-footer',
                         'state': 'working', 'project': 'os', 'last_output_at': now - 30},
                        {'id': 'agy:n2', 'node': 'n2', 'who': 'w2', 'role': 'implementer', 'agent': 'antigravity',
                         'model': 'claude-opus-5-5-high', 'model_source': 'antigravity-current-footer',
                         'state': 'working', 'project': 'os', 'last_output_at': now - 40},
                    ],
                    'releases': [],
                    'release_rows': [],
                    'release_catalog_revision': 'a' * 64,
                    'release_history': {'current': {}, 'notes': []},
                    'usage': {'providers': [{'provider': 'claude', 'used_percent': 99}]},
                    'gaps': [],
                    'incomplete': [],
                },
            }
            (mon_dir / 'om-status.json').write_text(json.dumps(om_status_doc), encoding='utf-8')
            (mon_dir / 'om-status.txt').write_text('ok\n', encoding='utf-8')

            orca_calls = []

            def fake_orca_read(timeout=oq.DEFAULT_TIMEOUT_S):
                orca_calls.append(timeout)
                return raw_fixture

            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(proj.time, 'time', return_value=now),
                  patch.object(oq, '_read_clock', return_value=lambda: now),
                  patch.object(oq, '_default_orca_read', side_effect=fake_orca_read)):
                fp_before = proj.input_fingerprint(store, pod_dir=pod_dir, monitor_dir=mon_dir, pod_config=pod_cfg)
                res1 = proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now,
                                    pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)
                self.assertEqual(res1['status'], 'generated')
                # Exactly one Orca read populated cache + history.
                self.assertEqual(len(orca_calls), 1)
                self.assertTrue((mon_dir / oq.CACHE_NAME).exists())
                self.assertTrue((mon_dir / oq.HISTORY_NAME).exists())

                # Fingerprint reflects newly written quota cache/history (stat-only) and matches published fp!
                fp_after = proj.input_fingerprint(store, pod_dir=pod_dir, monitor_dir=mon_dir, pod_config=pod_cfg)
                self.assertNotEqual(fp_before, fp_after)
                self.assertEqual(res1['fingerprint'], fp_after)

                # Non-forced second publish with unchanged inputs skips cleanly (no self-invalidation!).
                res_skip = proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now + 120.0,
                                        pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)
                self.assertTrue(res_skip['skipped'])
                self.assertEqual(res_skip['status'], 'unchanged')
                self.assertEqual(len(orca_calls), 1)

                # Forced second publish within cache TTL reuses shared cache: ZERO second Orca call!
                res2 = proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now + 15.0,
                                    force=True, pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)
                self.assertEqual(res2['status'], 'generated')
                self.assertEqual(len(orca_calls), 1)

            doc = proj.read_published(publish_path, now=now + 20.0)
            self.assertIsNotNone(doc)
            self.assertFalse(doc['stale'])

            # Both board (page readback) and tabs['usage'] (tab readback) get the exact same normalized usage.
            board_usage = doc['board']['build'][0]['usage']
            tab_usage = doc['tabs']['usage']['build']['usage']
            self.assertEqual(board_usage, tab_usage)
            self.assertTrue(board_usage['ok'])
            self.assertEqual(board_usage['source'], 'orca-account-list')
            self.assertIsNone(board_usage['api_value']['total_usd'])
            self.assertEqual(board_usage['by_project'], [])
            # No shared Claude week_start/week_end on top-level usage; each meter carries its own interval.
            self.assertNotIn('week_start', board_usage)
            self.assertNotIn('week_end', board_usage)

            # Now view carries Claude's normalized used_percent (13%) for the Usage tab badge (not legacy 99%).
            now_usage = doc['now']['build'][0]['usage']
            badge, = now_usage['providers']
            self.assertEqual(badge['used_percent'], 13.0)

            by_prov = {p['provider']: p for p in board_usage['providers']}
            self.assertEqual(set(by_prov), {'claude', 'codex', 'antigravity'})

            cl = by_prov['claude']
            self.assertEqual(cl['used_percent'], 13.0)
            self.assertEqual(badge['resets_at'], cl['resets_at'])
            self.assertEqual(badge['fresh_until'], cl['fresh_until'])
            self.assertEqual(cl['weekly']['used_percent'], 13.0)
            self.assertEqual(set(cl['weekly']), {'used_percent', 'resets_at', 'expired'})
            self.assertTrue(cl['weekly']['resets_at'].endswith(
                support.configured_time(datetime.datetime.fromisoformat(cl['weekly']['resets_at'])).offset
            ))
            self.assertEqual(cl['fable_weekly']['used_percent'], 4.0)
            self.assertIsNone(cl['session'])
            self.assertEqual(cl['stop_percent'], 99)

            cx = by_prov['codex']
            self.assertEqual(cx['used_percent'], 19.0)
            self.assertEqual(cx['weekly']['used_percent'], 19.0)
            self.assertNotEqual(cx['weekly']['resets_at'], cl['weekly']['resets_at'])
            self.assertIsNone(cx['session'])
            self.assertEqual(cx['reset_credits'], {'available_count': 1})

            ag = by_prov['antigravity']
            self.assertIsNone(ag['used_percent'])
            # Unproved dispatch counts are omitted rather than guessed from agent rows.
            self.assertIsNone(ag['dispatches_today'])
            self.assertIsNone(ag['dispatches_by_pool'])
            gem = ag['pools']['agy-gemini']
            cld = ag['pools']['agy-claude']
            self.assertEqual(gem['group'], 'Gemini Models')
            self.assertEqual(gem['weekly']['used_percent'], 24.0)
            self.assertEqual(gem['session']['used_percent'], 67.0)
            self.assertIsNone(gem['dispatches_today'])
            self.assertEqual(cld['group'], 'Claude and GPT models')
            self.assertEqual(cld['weekly']['used_percent'], 100.0)
            self.assertIsNone(cld['session'])
            self.assertIsNone(cld['dispatches_today'])

            # /api/om?view=usage serves the normalized usage directly from om.json with zero subprocess/socket.
            class FakeWriter:
                def __init__(self):
                    self.buf = bytearray()
                def write(self, data):
                    self.buf.extend(data)
                async def drain(self):
                    pass

            class FakeRequest:
                def __init__(self, target, query):
                    self.target = target
                    self.query = query
                    self.has_body = False
                def header(self, name, default=''):
                    return default

            app = ui_server.App.__new__(ui_server.App)
            app.ask = lambda *a, **k: (_ for _ in ()).throw(AssertionError('no fallback socket'))

            async def check_api():
                with (patch.object(ui_server, 'OM_PROJECTION_PATH', publish_path),
                      patch.object(proj, 'time', types.SimpleNamespace(time=lambda: now + 20.0))):
                    w = FakeWriter()
                    code = await app.api_om(FakeRequest('/api/om?view=usage', {'view': ['usage']}), w, {'names': [], 'port': 443})
                    self.assertEqual(code, 200)
                    body = json.loads(w.buf.decode('utf-8').split('\r\n\r\n', 1)[1])
                    self.assertEqual(body['tab']['build']['usage'], tab_usage)

            asyncio.run(check_api())

            reset = proj.read_published(publish_path, now=now + 30.25)
            expired = proj.read_published(publish_path, now=now + 49.75)
            self.assertNotEqual(reset['etag'], doc['etag'])
            self.assertNotEqual(expired['etag'], reset['etag'])
            self.assertEqual(expired['etag'], proj.read_published(publish_path, now=now + 60)['etag'])
            for result, codex_current in ((reset, True), (expired, False)):
                self.assertFalse(result['stale'])
                tab = result['tabs']['usage']['build']['usage']
                self.assertEqual(tab, result['board']['build'][0]['usage'])
                self.assertIsNone(result['now']['build'][0]['usage']['providers'][0]['used_percent'])
                claude, codex, _ = tab['providers']
                self.assertFalse(claude['available'])
                self.assertTrue(claude['weekly']['expired'])
                self.assertIsNone(claude['used_percent'])
                self.assertEqual(codex['available'], codex_current)
                self.assertEqual(codex['used_percent'], 19 if codex_current else None)

    def test_build_fingerprint_excludes_quota_replaced_after_observation(self):
        import om_orca_quota as oq

        now = 1_795_764_600.0
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            publish_path = root / 'om.json'
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            admin = types.SimpleNamespace()
            first = self._fixture()
            second = self._fixture()
            second['result']['rateLimits']['claude']['weekly']['usedPercent'] = 47

            def build(_admin, _cache, ts):
                observed = {}
                usage = proj._read_usage_projection(root, ts, observed_tokens=observed)
                oq.read_quota(now=ts + 1, state_dir=root, force_refresh=True, runner=lambda: second)
                return {'board': {'build': [{'usage': usage}]}, 'observed_quota': observed}

            with (patch.object(oq, '_default_orca_read', return_value=first),
                  patch.object(proj, 'read_paused_agents', return_value=[]),
                  patch.object(proj, 'read_soft_drained_agents', return_value=[])):
                proj.publish(admin, publish_path=publish_path, state_dir=root, now=now, builder=build,
                             pod_dir=pod_dir, pod_config=root / 'pod.yaml')

            published = proj.read_published(publish_path, now=now + 1)
            self.assertEqual(published['board']['build'][0]['usage']['providers'][0]['used_percent'], 13)
            latest = oq.read_cached_quota(now=now + 2, state_dir=root)
            self.assertEqual(latest['providers']['claude']['weekly']['used_percent'], 47)
            self.assertIsNone(proj.check_unchanged(admin, publish_path=publish_path, state_dir=root, now=now + 2,
                                                  pod_dir=pod_dir, pod_config=root / 'pod.yaml'))

            row = json.loads((root / oq.HISTORY_NAME).read_text())
            row['samples'][0]['pools']['claude-max']['updated_at'] = 1e100
            (root / oq.HISTORY_NAME).write_text(json.dumps(row))
            with (patch.object(proj, 'read_paused_agents', return_value=[]),
                  patch.object(proj, 'read_soft_drained_agents', return_value=[]),
                  patch.object(oq, '_default_orca_read', side_effect=AssertionError('cache must be reused'))):
                usage = proj._read_usage_projection(root, now + 2)
            self.assertEqual(usage['providers'][0]['used_percent'], 47)
            self.assertFalse(usage['history']['available'])
            self.assertEqual(usage['history']['code'], 'invalid')

    def test_daily_usage_rollup_respects_china_days_and_never_fabricates_across_reset(self):
        import om_orca_quota as oq

        base_fixture = self._fixture()
        t0 = 1_795_764_600.0  # China day 1
        t1 = t0 + 3600.0      # +1h same window -> Claude +5%, Codex +3%, AGY Gemini +4%
        t2 = t1 + 3600.0      # +2h reset boundary for Claude (new resetsAt, used drops to 2%) -> no fabricated delta

        def make_payload(ts_s, cl_used, cx_used, gem_used, *, cl_reset=False):
            doc = json.loads(json.dumps(base_fixture))
            rl = doc['result']['rateLimits']
            ms = int(ts_s * 1000)
            rl['claude']['updatedAt'] = ms
            rl['claude']['weekly']['usedPercent'] = cl_used
            if cl_reset:
                rl['claude']['weekly']['resetsAt'] = int((ts_s + 7 * 86400) * 1000)
            rl['codex']['updatedAt'] = ms
            rl['codex']['weekly']['usedPercent'] = cx_used
            rl['antigravity']['updatedAt'] = ms
            rl['antigravity']['buckets'][0]['usedPercent'] = gem_used
            return doc

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            oq.read_quota(now=t0, state_dir=state_dir, force_refresh=True,
                          runner=lambda: make_payload(t0, 13, 19, 24))
            oq.read_quota(now=t1, state_dir=state_dir, force_refresh=True,
                          runner=lambda: make_payload(t1, 18, 22, 28))
            snap = oq.read_quota(now=t2, state_dir=state_dir, force_refresh=True,
                                 runner=lambda: make_payload(t2, 2, 25, 30, cl_reset=True))
            daily = oq.read_daily_usage(now=t2, state_dir=state_dir)
            usage = proj.workboard_usage(snap, daily, t2, paused_agents=[], soft_drained_agents=[])

        self.assertEqual(len(usage['per_day']), 1)
        day = usage['per_day'][0]
        # Same-window delta for Claude (13->18 = +5) is preserved; reset step (18->2) is NOT added or negative!
        self.assertEqual(day['claude_percent'], 5.0)
        self.assertEqual(day['codex_percent'], 6.0)
        self.assertEqual(day['agy_gemini_percent'], 6.0)
        self.assertTrue(day['window_reset'])
        for dead in ('fable_percent', 'resets', 'ambiguous', 'gap_reasons'):
            self.assertNotIn(dead, day)
        self.assertTrue(day['partial'])

    def test_board_and_usage_tab_share_one_observation_even_when_status_is_stale_or_refreshes(self):
        import om_admin_store as st
        import om_core as c
        from om_work import board as ob
        import om_orca_quota as oq

        raw_fixture = self._fixture()
        now = 1_795_764_600.0
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=())

            stale_status = {
                'generated_at': now - 900.0,
                'board': {
                    'work': [], 'agents': [], 'releases': [], 'release_rows': [],
                    'release_catalog_revision': 'a' * 64,
                    'release_history': {'current': {}, 'notes': []},
                    'usage': {'providers': [{'provider': 'claude', 'used_percent': 99}]},
                    'gaps': [], 'incomplete': [],
                },
            }
            (mon_dir / 'om-status.json').write_text(json.dumps(stale_status), encoding='utf-8')
            (mon_dir / 'om-status.txt').write_text('stale\n', encoding='utf-8')

            transcripts = root / '.local/state/claude/projects/fixture'
            transcripts.mkdir(parents=True)
            transcript = transcripts / '00000000-0000-0000-0000-000000000001.jsonl'
            from om_work.token_usage import CHINA
            row = {'type': 'assistant', 'timestamp': datetime.datetime.fromtimestamp(now, CHINA).isoformat(),
                   'cwd': str(root / 'dev' / 'fixture'),
                   'message': {'model': 'claude-sonnet-5-5', 'usage': {'input_tokens': 1000, 'output_tokens': 200}}}
            transcript.write_text(json.dumps(row) + '\n', encoding='utf-8')

            orig_tab_page = ob.tab_page

            def guard_usage_tab(adm, clk, tab, **kwargs):
                if tab == 'usage':
                    raise AssertionError('usage tab must derive from board observation, not re-read status')
                return orig_tab_page(adm, clk, tab, **kwargs)

            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(ob, 'tab_page', side_effect=guard_usage_tab),
                  patch.object(oq, '_read_clock', return_value=lambda: now),
                  patch.object(oq, '_default_orca_read', return_value=raw_fixture)):
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)

            doc = proj.read_published(publish_path, now=now + 5.0)
            self.assertEqual(doc['board']['build'][0]['usage'], doc['tabs']['usage']['build']['usage'])
            self.assertEqual(doc['board']['build'][0]['usage']['source'], 'orca-account-list')
            self.assertEqual(doc['board']['build'][0]['snapshot_at'], doc['tabs']['usage']['build']['snapshot_at'])
            projected = doc['tabs']['usage']['build']['usage']
            self.assertEqual(projected['api_value']['total_usd'], .004)
            self.assertEqual(projected['by_project'][0]['claude_tokens'], 1200)
            self.assertIsNone(projected['by_project'][0]['agy_tokens'])

    def test_projection_publishes_agy_usage_only_sqlite_fixture_without_message_content(self):
        import sqlite3
        import om_admin_store as st
        import om_core as c
        from om_work import token_prices
        import om_orca_quota as oq
        from test_claude_usage import _agy_step_metadata, _agy_traj_blob

        raw_fixture = self._fixture()
        now = 1_795_764_600.0
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=('fixture', 'idle-repo'))

            agy_dir = root / '.gemini/antigravity-cli/conversations'
            agy_dir.mkdir(parents=True)
            agy_db = agy_dir / '00000000-0000-0000-0000-0000000000aa.db'
            con = sqlite3.connect(agy_db)
            try:
                con.executescript('''
                    CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER NOT NULL DEFAULT 0,
                        status INTEGER NOT NULL DEFAULT 3, metadata BLOB, step_payload BLOB);
                    CREATE TABLE trajectory_metadata_blob (id TEXT PRIMARY KEY DEFAULT "main", data BLOB);
                    CREATE TABLE executor_metadata (idx INTEGER PRIMARY KEY, data BLOB);
                ''')
                con.execute(
                    'INSERT INTO trajectory_metadata_blob VALUES (?, ?)',
                    ('main', _agy_traj_blob(str(root / 'worktrees/fixture/agy-task'), now - 60)),
                )
                # Neon: 100k in ($0.30) + 20k out ($0.30) + 200k cache read ($0.03) = $0.63
                con.execute(
                    'INSERT INTO steps VALUES (0, 132, 3, ?, ?)',
                    (_agy_step_metadata(at=now - 30, model_enum=1533, fresh=100_000, output=20_000,
                                        cache_read=200_000, thinking=15_000, visible=5_000,
                                        response_id='proj-neon-1'),
                     b'PRIVATE-PAYLOAD-MUST-NOT-LEAK'),
                )
                # Agy-routed Claude Sonnet 5.5: 50k in ($0.10) + 10k out ($0.10) + 100k cache read ($0.01) = $0.21
                con.execute(
                    'INSERT INTO steps VALUES (1, 132, 3, ?, ?)',
                    (_agy_step_metadata(at=now - 10, model_enum=1405, fresh=50_000, output=10_000,
                                        cache_read=100_000, provider_enum=26, visible=10_000,
                                        response_id='proj-sonnet-1'),
                     b'PRIVATE-PAYLOAD-MUST-NOT-LEAK'),
                )
                con.commit()
            finally:
                con.close()

            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(oq, '_read_clock', return_value=lambda: now),
                  patch.object(oq, '_default_orca_read', return_value=raw_fixture)):
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)

            raw_published = publish_path.read_text(encoding='utf-8')
            self.assertNotIn('PRIVATE-PAYLOAD-MUST-NOT-LEAK', raw_published)
            self.assertNotIn(b'PRIVATE-PAYLOAD-MUST-NOT-LEAK', (mon_dir / 'usage-tokens.sqlite3').read_bytes())

            doc = proj.read_published(publish_path, now=now + 5.0)
            projected = doc['tabs']['usage']['build']['usage']
            self.assertEqual(projected, doc['board']['build'][0]['usage'])
            self.assertEqual(projected['prices_as_of'], token_prices.AS_OF)
            claude, codex, agy = projected['api_value']['providers']
            self.assertIsNone(claude['tokens'])
            self.assertIsNone(codex['tokens'])
            self.assertEqual(agy['tokens'], 480_000)
            self.assertAlmostEqual(agy['usd'], .84, places=9)
            self.assertTrue(agy['cache_write_unsplit'])
            self.assertFalse(agy['partial'])
            self.assertAlmostEqual(projected['api_value']['total_usd'], .84, places=9)
            self.assertEqual(projected['by_project'], [{
                'project': 'fixture', 'usd': .84,
                'claude_tokens': None, 'codex_tokens': None, 'agy_tokens': 480_000,
                'claude_share_percent': None, 'codex_share_percent': None, 'agy_share_percent': 100,
            }])
            self.assertEqual(projected['top_worktrees'], [{'worktree': 'fixture/agy-task', 'usd': .84}])
            self.assertEqual(projected['idle_projects'], ['idle-repo'])

    def test_projection_publishes_codex_gpt63_astra_short_and_long_context_usage(self):
        import om_admin_store as st
        import om_core as c
        from om_work import token_prices, token_usage
        from om_work.token_usage import CHINA
        import om_orca_quota as oq

        raw_fixture = self._fixture()
        now = 1_795_764_600.0
        at = datetime.datetime.fromtimestamp(now - 30, CHINA)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=('fixture',))

            thread = '00000000-0000-0000-0000-000000000630'
            sessions_dir = root / '.config/orca/codex-runtime-home/home/sessions' / at.strftime('%Y/%m/%d')
            sessions_dir.mkdir(parents=True)
            rollout = sessions_dir / f'rollout-{at:%Y-%m-%dT%H-%M-%S}-{thread}.jsonl'
            rows = [
                {'type': 'session_meta', 'timestamp': at.isoformat(),
                 'payload': {'id': thread, 'cwd': str(root / 'worktrees/fixture/astra-63')}},
                # Short 6.3 (272,000 input): 52k*$8 + 10k*$40 + 200k*$0.40 + 20k*$10 = $1.096
                {'type': 'token_usage_record', 'timestamp': at.isoformat(), 'payload': {
                    'thread_id': thread, 'response_id': 'proj-63-short', 'model': 'gpt-6.3-astra',
                    'usage': {
                        'input_tokens': 272_000, 'output_tokens': 10_000,
                        'cached_input_tokens': 200_000, 'cache_write_input_tokens': 20_000,
                        'total_tokens': 282_000,
                    },
                }},
                # Long 6.3 (272,001 input): 52,001*$16 + 10k*$60 + 200k*$0.80 + 20k*$20 = $1.992016
                {'type': 'token_usage_record', 'timestamp': at.isoformat(), 'payload': {
                    'thread_id': thread, 'response_id': 'proj-63-long', 'model': 'gpt-6.3-astra',
                    'usage': {
                        'input_tokens': 272_001, 'output_tokens': 10_000,
                        'cached_input_tokens': 200_000, 'cache_write_input_tokens': 20_000,
                        'total_tokens': 282_001,
                    },
                }},
            ]
            rollout.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
            os.utime(rollout, (now - 30, now - 30))

            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(token_usage.time, 'time', return_value=now),
                  patch.object(oq, '_read_clock', return_value=lambda: now),
                  patch.object(oq, '_default_orca_read', return_value=raw_fixture)):
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)

            doc = proj.read_published(publish_path, now=now + 5.0)
            projected = doc['tabs']['usage']['build']['usage']
            self.assertEqual(projected['prices_as_of'], token_prices.AS_OF)
            claude, codex, agy = projected['api_value']['providers']
            self.assertIsNone(claude['tokens'])
            self.assertEqual(codex['tokens'], 564_001)
            self.assertEqual(codex['unpriced'], [])
            self.assertAlmostEqual(codex['usd'], 3.088016, places=9)
            self.assertFalse(codex['partial'])
            self.assertIsNone(agy['tokens'])
            self.assertAlmostEqual(projected['api_value']['total_usd'], 3.088016, places=9)
            self.assertEqual(projected['api_value']['left_out_tokens'], 0)
            self.assertEqual(projected['top_worktrees'], [{'worktree': 'fixture/astra-63', 'usd': 3.088016}])

    def test_usage_top_worktrees_recover_exact_issue_labels_from_closed_pod_records(self):
        import om_pod_reads as pod
        from om_work.projection import _label_historical_usage_worktrees

        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            objectives = pod.pod_objectives_home(env={}, home=home)
            namespace = objectives / pod.key(f'{GITHUB_USER}/fixture')
            namespace.mkdir(parents=True)

            def record(objective, slug, number, title=None, repo=f'{GITHUB_USER}/fixture'):
                source = {'kind': 'issue', 'repository': repo, 'number': number}
                if title is not None:
                    source['title'] = title
                entries = [
                    {'kind': 'objective', 'id': objective, 'repository': repo,
                     'worktree': str(home / 'worktrees' / 'fixture' / slug), 'source': source},
                    {'kind': 'objective', 'id': objective, 'dropped': '5.0.311'},
                ]
                (namespace / f'{objective}.jsonl').write_text(
                    ''.join(json.dumps(entry) + '\n' for entry in entries), encoding='utf-8')

            record('issue-980-slice', 'old-task', 980, 'Recorded issue title')
            record('issue-981', 'shared-task', 981, 'First task')
            record('issue-982', 'shared-task', 982, 'Second task')
            record('issue-986', 'shared-task', 986, 'Third task')
            record('issue-987', 'shared-task', 987, 'Fourth task')
            record('issue-988', 'shared-task', 988, 'Fifth task')
            record('issue-983', 'number-only', 983)
            record('issue-984', 'wrong-repo', 984, 'Wrong repository', repo=f'{GITHUB_USER}/elsewhere')
            rows = [{'worktree': f'fixture/{slug}', 'usd': 8.60} for slug in
                    ('old-task', 'number-only', 'shared-task', 'wrong-repo', 'issue-985')]
            _label_historical_usage_worktrees(rows, {}, objectives, home=home, owner_uid=os.getuid())

            self.assertEqual(rows[0], {'worktree': 'fixture/old-task', 'usd': 8.60,
                                       'issue': 980, 'title': 'Recorded issue title'})
            self.assertEqual(rows[1].get('issue'), 983)
            self.assertNotIn('title', rows[1])
            self.assertEqual(rows[2].get('issues'), [981, 982, 986, 987, 988])
            self.assertTrue(all('issue' not in row for row in rows[2:]))
            self.assertTrue(all('issues' not in row for row in rows[3:]))

    def test_usage_top_worktrees_use_verified_board_labels_when_cost_rows_have_none(self):
        import om_pod_reads as pod

        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            objectives = pod.pod_objectives_home(env={}, home=home)
            repo = 'os'
            tasks = [(886, 'chat-reselect-886', 'Reselect chat after reload'),
                     (691, 'inbox-691', 'Inbox link reader')]
            board = {'work': [
                {'id': f'{repo}#{number}', 'repo': repo, 'number': number, 'title': title, 'issue_why': 'fixture'}
                for number, _, title in tasks
            ]}
            board['agents'] = [
                {'group': str(home / 'worktrees' / repo / slug), 'issue': f'{repo}#{number}'}
                for number, slug, _ in tasks
            ]
            current = proj._worktree_usage_metadata(board, None, home, stale=False)
            rows = [{'worktree': f'{repo}/{slug}', 'usd': 8.60} for _, slug, _ in tasks]
            proj._label_historical_usage_worktrees(rows, current, objectives, home=home, owner_uid=os.getuid())
            self.assertEqual(rows, [
                {'worktree': f'{repo}/{slug}', 'usd': 8.60, 'issue': number, 'title': title}
                for number, slug, title in tasks
            ])

    def test_default_publisher_resolves_only_corroborated_usage_worktree_aliases(self):
        import om_core as c
        import om_pod_reads as pod
        from om_work import board, status, token_usage

        now = 1_795_764_600.0
        repo = 'os'
        remote = f'{c.GITHUB_USER}/{repo}'
        cases = (
            ('chat-reselect-886', 886, [('issue-886-live', 886), ('issue-886-pane', 886)]),
            ('inbox-691', 691, [('issue-691-binding', 691)]),
            ('shared-worktree', 790, [('issue-790-old', 790), ('issue-917-live', 917)]),
            ('unknown-alias', 795, [('issue-795-live', 795), ('unidentified', None)]),
        )
        titles = {number: f'Issue title for worktree {number}' for _, number, _ in cases}
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            monitor = home / 'monitor'
            monitor.mkdir()
            pod_root = home / 'pod'
            namespace = pod_root / 'objectives' / pod.key(remote)
            namespace.mkdir(parents=True)
            page = {'work': [], 'agents': [], 'steps': [], 'releases': [], 'build': [{'stale': False}]}
            details = []
            priced = []
            for slug, number, aliases in cases:
                key = f'{repo}/{slug}'
                issue_id = f'{repo}#{number}'
                title = titles[number]
                page['work'].append({'id': issue_id, 'repo': repo, 'number': number, 'title': title,
                                     'issue_why': 'fixture', 'stage': 'working'})
                page['agents'].append({'group': f'~/worktrees/{key}', 'issue': issue_id})
                priced.append({'worktree': key, 'usd': 8.60})
                for objective, recorded_issue in aliases:
                    details.append({'id': f'pod:{repo}/{objective}',
                                    'record': f'Pod 0.22 objective {objective} in ~/worktrees/{key}'})
                    source = ({'kind': 'issue', 'repository': remote, 'number': recorded_issue,
                               'title': titles.get(recorded_issue, 'Another issue')}
                              if recorded_issue is not None else {'kind': 'text', 'text': 'Unidentified task'})
                    entry = {'kind': 'objective', 'id': objective, 'repository': remote,
                             'worktree': str(home / 'worktrees' / key), 'source': source}
                    (namespace / f'{objective}.jsonl').write_text(json.dumps(entry) + '\n', encoding='utf-8')
            (monitor / 'om-status.json').write_text(json.dumps({
                'board': {'work': [], 'details': details},
            }), encoding='utf-8')
            publish_path = home / 'published.json'
            admin = types.SimpleNamespace(store=None, registered=(repo,))
            with (patch.object(c, 'HOME', home),
                  patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.dict(os.environ, {'POD_STATE_HOME': str(pod_root)}),
                  patch.object(board, '_page_read', return_value=page),
                  patch.object(board, 'first_work_view', return_value={}),
                  patch.object(board, 'tab_page', return_value={}),
                  patch.object(status, 'read_text', return_value='ok'),
                  patch.object(proj, '_read_usage_projection', return_value={}),
                  patch.object(token_usage, 'snapshot', return_value={'top_worktrees': priced}) as costs):
                proj.publish(admin, publish_path=publish_path, state_dir=monitor, now=now,
                             force=True, refresh_status=False, cached_inputs={}, fingerprint_parts=([], {}))
            metadata = costs.call_args.kwargs['worktrees']
            for slug, _, _ in cases:
                row = metadata[f'{repo}/{slug}']
                self.assertTrue(row['issue_ambiguous'])
                self.assertNotIn('task_id', row)
                self.assertNotIn('assignments', row)
            published = json.loads(publish_path.read_text())['tabs']['usage']['build']['usage']
            self.assertEqual(published['top_worktrees'], [
                {'worktree': f'{repo}/chat-reselect-886', 'usd': 8.60, 'issue': 886, 'title': titles[886]},
                {'worktree': f'{repo}/inbox-691', 'usd': 8.60, 'issue': 691, 'title': titles[691]},
                {'worktree': f'{repo}/shared-worktree', 'usd': 8.60, 'issues': [790, 917]},
                {'worktree': f'{repo}/unknown-alias', 'usd': 8.60},
            ])

    def test_projection_reuses_board_worktree_metadata_and_pod_rounds_for_usage(self):
        import om_admin_store as st
        import om_core as c
        from om_work.token_usage import CHINA
        import om_orca_quota as oq

        raw_fixture = self._fixture()
        now = 1_795_764_600.0
        raw_fixture['result']['rateLimits']['claude']['weekly']['resetsAt'] = (now + 30.25) * 1000
        raw_fixture['result']['rateLimits']['codex']['updatedAt'] = (now - 550.25) * 1000
        iso_at = lambda offset_s: datetime.datetime.fromtimestamp(now + offset_s, CHINA).isoformat(timespec='seconds')

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=('fixture',))

            status_doc = {
                'generated_at': now,
                'board': {
                    'work': [
                        {'id': 'fixture#865', 'repo': 'fixture', 'number': 865,
                         'title': 'Usage keeps daily and per-task counts', 'lane': 'now', 'who': 'Coordinator'},
                        {'id': 'fixture#866', 'repo': 'fixture', 'number': 866,
                         'title': 'Truncated timeline task', 'lane': 'now', 'who': 'Coordinator'},
                        {'id': 'fixture#868', 'repo': 'fixture', 'number': 868,
                         'title': 'issue-868', 'lane': 'now', 'who': 'Coordinator'},
                        {'id': 'pod:fixture/custom-slug', 'repo': 'fixture', 'number': None,
                         'title': 'custom-slug', 'lane': 'now', 'who': 'Coordinator'},
                        {'id': 'fixture#901', 'repo': 'fixture', 'number': 901,
                         'title': 'First ambiguous issue', 'lane': 'now', 'who': 'Coordinator'},
                        {'id': 'fixture#902', 'repo': 'fixture', 'number': 902,
                         'title': 'Second ambiguous issue', 'lane': 'now', 'who': 'Coordinator'},
                        {'id': 'role:fixture/lead', 'repo': 'fixture', 'number': None,
                         'title': 'fixture lead', 'lane': 'now', 'worktree': '~/worktrees/fixture/lead'},
                    ],
                    'details': [
                        {'id': 'fixture#865', 'record': 'Pod 0.22 objective issue-865 in ~/worktrees/fixture/usage-865'},
                        {'id': 'fixture#866', 'record': 'Pod 0.22 objective issue-866 in ~/worktrees/fixture/trunc-866'},
                        {'id': 'fixture#868', 'record': 'Pod 0.22 objective issue-868 in ~/worktrees/fixture/synth-868'},
                        {'id': 'pod:fixture/custom-slug',
                         'record': 'Pod 0.22 objective custom-slug in ~/worktrees/fixture/custom-slug'},
                        {'id': 'fixture#901', 'record': 'Pod 0.22 objective issue-901 in ~/worktrees/fixture/shared-wt'},
                        {'id': 'fixture#902', 'record': 'Pod 0.22 objective issue-902 in ~/worktrees/fixture/shared-wt'},
                    ],
                    'agents': [
                        {'id': 'role:fixture/analyst', 'role': 'analyst', 'path': '~/worktrees/fixture/standing-analyst'},
                        {'id': 'worker:synth-869', 'role': 'coordinator', 'group': '~/worktrees/fixture/synth-869',
                         'issue': 'fixture#869', 'issue_title': 'Issue #869'},
                    ],
                    'releases': [],
                    'release_rows': [],
                    'release_catalog_revision': 'a' * 64,
                    'release_history': {'current': {}, 'notes': []},
                    'timeline': {
                        'work': {
                            'fixture#865': {
                                'events': [],
                                'earlier_unavailable': True,
                                'binding_unavailable': False,
                                'omitted_events': 0,
                                'assignments': [
                                    {'assignment': 'a1', 'role': 'implement', 'state': 'working',
                                     'dispatched_at': iso_at(-3600), 'accepted_at': iso_at(-2400), 'active': False},
                                    {'assignment': 'a2', 'role': 'review', 'state': 'in-review',
                                     'dispatched_at': iso_at(-2400), 'accepted_at': iso_at(-1800), 'active': False},
                                    {'assignment': 'a3', 'role': 'review', 'state': 'in-review',
                                     'dispatched_at': iso_at(-900), 'accepted_at': iso_at(-300), 'active': False},
                                ],
                            },
                            'fixture#866': {
                                'events': [],
                                'earlier_unavailable': True,
                                'binding_unavailable': False,
                                'omitted_events': 0,
                                'omitted_assignments': 1,
                                'assignments': [
                                    {'assignment': 'a2', 'role': 'review', 'state': 'in-review',
                                     'dispatched_at': iso_at(-2400), 'accepted_at': iso_at(-1800), 'active': False},
                                ],
                            },
                        },
                        'omitted_rows': 0,
                        'omitted_events': 0,
                    },
                    'gaps': [],
                    'incomplete': [],
                },
            }
            (mon_dir / 'om-status.json').write_text(json.dumps(status_doc), encoding='utf-8')
            (mon_dir / 'om-status.txt').write_text('ok\n', encoding='utf-8')

            transcripts = root / '.local/state/claude/projects/fixture'
            transcripts.mkdir(parents=True)
            rows = [
                # Outside review (implement a1 [-3600..-2400]) -> stays in task totals, NOT in rounds.
                {'type': 'assistant', 'timestamp': iso_at(-3000),
                 'cwd': str(root / 'worktrees/fixture/usage-865'),
                 'message': {'id': 'm0', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 300, 'output_tokens': 50,
                                       'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}},
                # Inside review a2 [-2400..-1800].
                {'type': 'assistant', 'timestamp': iso_at(-2000),
                 'cwd': str(root / 'worktrees/fixture/usage-865'),
                 'message': {'id': 'm1', 'model': 'claude-sonnet-5-5',
                             'content': [{'type': 'text', 'text': 'PRIVATE-TRANSCRIPT-BODY'}],
                             'usage': {'input_tokens': 1000, 'output_tokens': 200,
                                       'cache_read_input_tokens': 500, 'cache_creation_input_tokens': 100}}},
                # Inside review a3 [-900..-300].
                {'type': 'assistant', 'timestamp': iso_at(-500),
                 'cwd': str(root / 'worktrees/fixture/usage-865'),
                 'message': {'id': 'm2', 'model': 'claude-opus-5-5',
                             'usage': {'input_tokens': 500, 'output_tokens': 150,
                                       'cache_read_input_tokens': 500, 'cache_creation_input_tokens': 0}}},
                # Outside review (after a3 accepted at -300) -> stays in task totals, no fake post_review round.
                {'type': 'assistant', 'timestamp': iso_at(-100),
                 'cwd': str(root / 'worktrees/fixture/usage-865'),
                 'message': {'id': 'm2b', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 100, 'output_tokens': 25,
                                       'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}},
                {'type': 'assistant', 'timestamp': iso_at(-400),
                 'cwd': str(root / 'worktrees/fixture/trunc-866'),
                 'message': {'id': 'm3', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 400, 'output_tokens': 100,
                                       'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}},
                {'type': 'assistant', 'timestamp': iso_at(-400),
                 'cwd': str(root / 'worktrees/fixture/shared-wt'),
                 'message': {'id': 'm4', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 200, 'output_tokens': 50,
                                       'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}},
                {'type': 'assistant', 'timestamp': iso_at(-400),
                 'cwd': str(root / 'worktrees/fixture/synth-868'),
                 'message': {'id': 'm5', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 150, 'output_tokens': 30,
                                       'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}},
                {'type': 'assistant', 'timestamp': iso_at(-400),
                 'cwd': str(root / 'worktrees/fixture/synth-869'),
                 'message': {'id': 'm6', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 150, 'output_tokens': 20,
                                       'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}},
                {'type': 'assistant', 'timestamp': iso_at(-400),
                 'cwd': str(root / 'worktrees/fixture/custom-slug'),
                 'message': {'id': 'm7', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 100, 'output_tokens': 20,
                                       'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}},
                # Standing seats: Director, Lead, and board-identified Analyst seat -> excluded from tasks,
                # retained in provider and project totals.
                {'type': 'assistant', 'timestamp': iso_at(-400),
                 'cwd': str(root / 'worktrees/os/director'),
                 'message': {'id': 'm-dir', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 500, 'output_tokens': 50,
                                       'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}},
                {'type': 'assistant', 'timestamp': iso_at(-400),
                 'cwd': str(root / 'worktrees/fixture/lead'),
                 'message': {'id': 'm-lead', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 400, 'output_tokens': 40,
                                       'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}},
                {'type': 'assistant', 'timestamp': iso_at(-400),
                 'cwd': str(root / 'worktrees/fixture/standing-analyst'),
                 'message': {'id': 'm-analyst', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 300, 'output_tokens': 30,
                                       'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}},
            ]
            (transcripts / '00000000-0000-0000-0000-000000000001.jsonl').write_text(
                ''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8',
            )
            roles = store.root / 'roles'
            roles.mkdir(exist_ok=True)
            (roles / 'analyst.json').write_text(json.dumps(
                {'role': 'analyst', 'worktree': '~/worktrees/fixture/standing-analyst'}), encoding='utf-8')

            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(oq, '_read_clock', return_value=lambda: now),
                  patch.object(oq, '_default_orca_read', return_value=raw_fixture)):
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)

            self.assertNotIn('PRIVATE-TRANSCRIPT-BODY', publish_path.read_text(encoding='utf-8'))
            self.assertNotIn(b'PRIVATE-TRANSCRIPT-BODY', (mon_dir / 'usage-tokens.sqlite3').read_bytes())

            doc = proj.read_published(publish_path, now=now + 5.0)
            usage = doc['tabs']['usage']['build']['usage']
            self.assertEqual(usage, doc['board']['build'][0]['usage'])
            self.assertEqual(len(usage['daily']), 14)
            claude, codex, agy = usage['api_value']['providers']
            # Recent 15m output includes task + standing rows within [-900..0]:
            # m2(150)+m2b(25)+m3(100)+m4(50)+m5(30)+m6(20)+m7(20)+m-dir(50)+m-lead(40)+m-analyst(30) = 515.
            self.assertEqual(claude['output_tokens_15m'], 515)
            self.assertIsNone(codex['output_tokens_15m'])
            self.assertIsNone(agy['output_tokens_15m'])
            # 6 real tasks (usage-865, trunc-866, shared-wt, synth-868, synth-869, custom-slug); 3 standing excluded.
            self.assertEqual(usage['worktree_summary']['task_count'], 6)
            self.assertEqual(usage['worktree_summary']['priced_task_count'], 6)
            self.assertIsNotNone(usage['worktree_summary']['median_usd'])

            by_place = {row.get('name') or row['project']: row for row in usage['by_project']}
            self.assertEqual(by_place['director']['claude_tokens'], 550)
            self.assertEqual(by_place['leads']['claude_tokens'], 440)
            self.assertEqual(by_place['analysts']['claude_tokens'], 330)
            self.assertEqual(by_place['fixture']['claude_tokens'], claude['tokens'] - 550 - 440 - 330)

            top_by_wt = {row['worktree']: row for row in usage['top_worktrees']}
            for standing_wt in ('os/director', 'fixture/lead', 'fixture/standing-analyst'):
                self.assertNotIn(standing_wt, top_by_wt)
            self.assertEqual((top_by_wt['fixture/usage-865']['issue'], top_by_wt['fixture/usage-865']['title']),
                             (865, 'Usage keeps daily and per-task counts'))
            self.assertEqual(top_by_wt['fixture/trunc-866']['issue'], 866)
            # Synthetic fallback titles ('issue-868', 'Issue #869') omitted while known numbers survive.
            self.assertEqual(top_by_wt['fixture/synth-868']['issue'], 868)
            self.assertNotIn('title', top_by_wt['fixture/synth-868'])
            self.assertEqual(top_by_wt['fixture/synth-869']['issue'], 869)
            self.assertNotIn('title', top_by_wt['fixture/synth-869'])
            # Non-issue Pod objective slug is not emitted as an issue title.
            self.assertNotIn('issue', top_by_wt['fixture/custom-slug'])
            self.assertNotIn('title', top_by_wt['fixture/custom-slug'])
            # Ambiguous worktree claimed by two different issues must omit issue/title.
            self.assertNotIn('issue', top_by_wt['fixture/shared-wt'])
            self.assertNotIn('title', top_by_wt['fixture/shared-wt'])

            by_wt = {row['worktree']: row for row in usage['by_worktree']}
            for standing_wt in ('os/director', 'fixture/lead', 'fixture/standing-analyst'):
                self.assertNotIn(standing_wt, by_wt)
            # Worktree total retains implement (350) + r1 (1800) + r2 (1150) + post-review (125) = 3425.
            self.assertEqual(by_wt['fixture/usage-865']['tokens'], 3425)
            # Rounds contain ONLY exact dispatch-to-accept review intervals (no fake post_review round).
            self.assertEqual(len(by_wt['fixture/usage-865']['rounds']), 2)
            self.assertEqual([r['tokens'] for r in by_wt['fixture/usage-865']['rounds']], [1800, 1150])
            self.assertTrue(all('post_review' not in r for r in by_wt['fixture/usage-865']['rounds']))
            # Truncated Pod assignment chronology fails closed to per-model only.
            self.assertIsNone(by_wt['fixture/trunc-866']['rounds'])
            self.assertIsNone(by_wt['fixture/shared-wt']['rounds'])

            # Stale om-status.json must fail closed on Pod round boundaries (per-model only).
            status_doc['generated_at'] = now - 900.0
            (mon_dir / 'om-status.json').write_text(json.dumps(status_doc), encoding='utf-8')
            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(oq, '_read_clock', return_value=lambda: now),
                  patch.object(oq, '_default_orca_read', return_value=raw_fixture)):
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now, force=True,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)
            stale_doc = proj.read_published(publish_path, now=now + 5.0)
            stale_by_wt = {row['worktree']: row for row in stale_doc['tabs']['usage']['build']['usage']['by_worktree']}
            self.assertIsNone(stale_by_wt['fixture/usage-865']['rounds'])
            self.assertEqual(len(stale_by_wt['fixture/usage-865']['models']), 2)

    def test_usage_projection_avoids_duplicate_status_board_lookup_when_absent_or_unreadable(self):
        import om_admin_store as st
        import om_core as c
        import om_orca_quota as oq

        raw_fixture = self._fixture()
        now = 1_795_764_600.0
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=())

            for mode in ('absent', 'unreadable'):
                with self.subTest(mode=mode):
                    status_path = mon_dir / 'om-status.json'
                    if mode == 'unreadable':
                        status_path.write_text('{not-valid-json', encoding='utf-8')
                    elif status_path.exists():
                        status_path.unlink()
                    with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                          patch.object(c, 'WORKTREES', root / 'worktrees'),
                          patch.object(c, 'HOME', root),
                          patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                          patch.object(oq, '_read_clock', return_value=lambda: now),
                          patch.object(oq, '_default_orca_read', return_value=raw_fixture),
                          patch.object(proj, '_read_status_board', wraps=proj._read_status_board) as read_spy):
                        proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now, force=True,
                                     pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)
                    self.assertEqual(read_spy.call_count, 1)

    def test_usage_tab_fits_serialized_byte_cap_with_readback_growth_and_no_32_cap(self):
        import om_admin_store as st
        import om_core as c
        from om_work import board as ob
        from om_work.token_usage import CHINA
        import om_orca_quota as oq

        raw_fixture = self._fixture()
        now = 1_795_764_600.0
        raw_fixture['result']['rateLimits']['claude']['weekly']['resetsAt'] = (now + 30.25) * 1000
        raw_fixture['result']['rateLimits']['codex']['updatedAt'] = (now - 550.25) * 1000
        iso_at = lambda offset_s: datetime.datetime.fromtimestamp(now + offset_s, CHINA).isoformat(timespec='seconds')
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=('fixture',))
            (mon_dir / 'om-status.json').write_text(
                json.dumps({'generated_at': now, 'board': {'work': [], 'agents': [], 'gaps': [], 'incomplete': []}}),
                encoding='utf-8',
            )
            (mon_dir / 'om-status.txt').write_text('ok\n', encoding='utf-8')

            # Generate 40 task worktrees (> old silent 32-task cap) in real transcripts.
            transcripts = root / '.local/state/claude/projects/fixture'
            transcripts.mkdir(parents=True)
            rows = [
                {'type': 'assistant', 'timestamp': iso_at(-120),
                 'cwd': str(root / f'worktrees/fixture/task-{idx:02d}'),
                 'message': {'id': f'm-{idx}', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 1000, 'output_tokens': 100 + idx * 10,
                                       'cache_read_input_tokens': 200, 'cache_creation_input_tokens': 0}}}
                for idx in range(1, 41)
            ]
            (transcripts / '00000000-0000-0000-0000-000000000002.jsonl').write_text(
                ''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8',
            )

            # Under default 512 KiB budget: all 40 task worktrees survive in tabs['usage'] without silent truncation.
            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(oq, '_read_clock', return_value=lambda: now),
                  patch.object(oq, '_default_orca_read', return_value=raw_fixture)):
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)
            doc_full = proj.read_published(publish_path, now=now + 5.0)
            full_usage = doc_full['tabs']['usage']['build']['usage']
            self.assertEqual(len(full_usage['by_worktree']), 40)
            self.assertEqual(len(full_usage['top_worktrees']), 10)
            self.assertNotIn('by_worktree_omitted', full_usage)
            self.assertLessEqual(ob._wire(doc_full['tabs']['usage'], field='tab', compact=False), ob.REPLY_BYTES)

            # Under a tight serialized byte cap that forces trimming, fit tabs['usage'] including envelope +
            # worst-case readback growth, keeping required totals and 10 top rows ahead of omitted detail.
            full_wire = ob._wire(doc_full['tabs']['usage'], field='tab', compact=False)
            tight_budget = full_wire - 4000
            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(oq, '_read_clock', return_value=lambda: now),
                  patch.object(oq, '_default_orca_read', return_value=raw_fixture),
                  patch.object(ob, 'REPLY_BYTES', tight_budget)):
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now, force=True,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)
            # Check both immediate readback and aged readback past quota freshness deadline.
            for read_at in (now + 5.0, now + proj.MAX_AGE_S - 1.0):
                doc_fit = proj.read_published(publish_path, now=read_at)
                tab_fit = doc_fit['tabs']['usage']
                self.assertLessEqual(ob._wire(tab_fit, field='tab', compact=False), tight_budget)
                u_fit = tab_fit['build']['usage']
                self.assertEqual(u_fit['api_value']['providers'][0]['tokens'],
                                 full_usage['api_value']['providers'][0]['tokens'])
                self.assertEqual(len(u_fit['daily']), 14)
                self.assertEqual(u_fit['worktree_summary']['task_count'], 40)
                self.assertEqual(u_fit['top_worktrees'], full_usage['top_worktrees'])
                self.assertEqual(len(u_fit['top_worktrees']), 10)
                self.assertGreaterEqual(len(u_fit['by_worktree']), 10)
                self.assertLess(len(u_fit['by_worktree']), 40)
                omitted = u_fit['by_worktree_omitted']
                self.assertEqual(omitted, 40 - len(u_fit['by_worktree']))
                self.assertIn(f'Usage: {omitted} task breakdowns omitted to fit the reply', u_fit['gaps'])

            # Stage 2: when nested rounds make even top 10 by_worktree overflow, rounds drop first while keeping
            # required totals and 10 top rows intact with visible omission signals.
            heavy_usage = json.loads(json.dumps(full_usage))
            for row in heavy_usage['by_worktree'][:10]:
                row['rounds'] = [
                    {'round': r, 'assignment': f'a{r}', 'assignments': [f'a{r}'],
                     'review_started_at': iso_at(-600), 'review_ended_at': iso_at(-300),
                     'active': False, 'tokens': 100, 'usd': 0.001, 'models': row['models']}
                    for r in range(1, 25)
                ]
            obs = {'snapshot_at': now, 'stale': False}
            fitted_stage2 = proj._fit_usage_tab(obs, heavy_usage, budget=full_wire - 2000)
            probe2 = {'build': {**obs, 'stale': False, 'age_s': proj._READBACK_AGE_SAMPLE, 'usage': fitted_stage2}}
            self.assertLessEqual(
                ob._wire(probe2, field='tab', compact=False)
                + proj._usage_readback_growth(fitted_stage2, compact=False),
                full_wire - 2000,
            )
            self.assertTrue(fitted_stage2.get('rounds_omitted'))
            self.assertIn('Usage: review round breakdowns omitted to fit the reply', fitted_stage2['gaps'])
            self.assertEqual(len(fitted_stage2['top_worktrees']), 10)
            self.assertEqual(fitted_stage2['worktree_summary']['task_count'], 40)

    def test_usage_tab_budget_headroom_and_worst_case_long_unpriced_models_through_aged_readback(self):
        import om_admin_store as st
        import om_core as c
        from om_work import board as ob
        from om_work.token_usage import CHINA
        import om_orca_quota as oq

        raw_fixture = self._fixture()
        now = 1_795_764_600.0
        raw_fixture['result']['rateLimits']['claude']['weekly']['resetsAt'] = (now + 30.25) * 1000
        raw_fixture['result']['rateLimits']['codex']['updatedAt'] = (now - 550.25) * 1000
        iso_at = lambda offset_s: datetime.datetime.fromtimestamp(now + offset_s, CHINA).isoformat(timespec='seconds')
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=('fixture',))
            (mon_dir / 'om-status.json').write_text(
                json.dumps({'generated_at': now, 'board': {'work': [], 'agents': [], 'gaps': [], 'incomplete': []}}),
                encoding='utf-8',
            )
            (mon_dir / 'om-status.txt').write_text('ok\n', encoding='utf-8')

            transcripts = root / '.local/state/claude/projects/fixture'
            transcripts.mkdir(parents=True)
            rows = []
            # 10 priced tasks (forms the top-10 ranked worktrees) + 10 unpriced tasks.
            priced_tokens = 0
            for idx in range(1, 11):
                out_t = 100 + idx * 10
                priced_tokens += 1000 + out_t
                rows.append({
                    'type': 'assistant', 'timestamp': iso_at(-120),
                    'cwd': str(root / f'worktrees/fixture/priced-{idx:02d}'),
                    'message': {'id': f'p-{idx}', 'model': 'claude-sonnet-5-5',
                                'usage': {'input_tokens': 1000, 'output_tokens': out_t,
                                          'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}},
                })
            # 2,500 valid 96-character unpriced model names across 20 tasks (~800 KB raw serialized payload).
            unpriced_count = 2500
            unpriced_tokens = 0
            for i in range(unpriced_count):
                model_name = f'm{i:05d}-' + ('x' * 89)  # 96 chars, valid _NAME
                wt_slug = f'priced-{(i % 10) + 1:02d}' if i < 10 else f'unpriced-{(i % 10) + 1:02d}'
                tok = 10 + (i % 7)
                unpriced_tokens += tok
                rows.append({
                    'type': 'assistant', 'timestamp': iso_at(-90),
                    'cwd': str(root / f'worktrees/fixture/{wt_slug}'),
                    'message': {'id': f'u-{i}', 'model': model_name,
                                'usage': {'input_tokens': tok, 'output_tokens': 0,
                                          'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}},
                })
            (transcripts / '00000000-0000-0000-0000-000000000003.jsonl').write_text(
                ''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8',
            )

            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(oq, '_read_clock', return_value=lambda: now),
                  patch.object(oq, '_default_orca_read', return_value=raw_fixture)):
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)

            for is_aged, read_at in ((False, now + 5.0), (True, now + proj.MAX_AGE_S - 1.0)):
                doc = proj.read_published(publish_path, now=read_at)
                tab = doc['tabs']['usage']
                wire = ob._wire(tab, field='tab', compact=False)
                self.assertLess(wire, 524_288)
                self.assertLess(proj.USAGE_TAB_BYTES, ob.REPLY_BYTES)
                self.assertLessEqual(wire, proj.USAGE_TAB_BYTES)
                u = tab['build']['usage']
                by_prov = {p['provider']: p for p in u['providers']}
                if not is_aged:
                    self.assertEqual(by_prov['claude']['state'], 'ok')
                    self.assertFalse(by_prov['claude']['weekly']['expired'])
                    self.assertEqual(by_prov['codex']['state'], 'ok')
                    self.assertFalse(by_prov['codex']['stale'])
                else:
                    self.assertEqual(by_prov['claude']['state'], 'expired')
                    self.assertTrue(by_prov['claude']['weekly']['expired'])
                    self.assertIsNone(by_prov['claude']['used_percent'])
                    self.assertEqual(by_prov['codex']['state'], 'stale')
                    self.assertTrue(by_prov['codex']['stale'])
                    self.assertIsNone(by_prov['codex']['used_percent'])
                # Scalar totals, daily counts, and top ten remain intact.
                cl = u['api_value']['providers'][0]
                self.assertEqual(cl['tokens'], priced_tokens + unpriced_tokens)
                self.assertEqual(u['api_value']['left_out_tokens'], unpriced_tokens)
                self.assertEqual(len(u['daily']), 14)
                self.assertEqual(u['daily'][-1]['providers']['claude']['tokens'], priced_tokens + unpriced_tokens)
                self.assertEqual(len(u['top_worktrees']), 10)
                self.assertEqual(u['worktree_summary']['task_count'], 20)
                self.assertEqual(u['worktree_summary']['priced_task_count'], 10)
                # Least valuable per-task detail dropped first, then per-model + duplicated unpriced tails trimmed.
                self.assertEqual(u['by_worktree'], [])
                self.assertEqual(u['by_worktree_omitted'], 20)
                self.assertGreater(u.get('models_omitted', 0), 0)
                self.assertGreater(u.get('unpriced_omitted', 0), 0)
                self.assertGreater(cl.get('models_omitted', 0), 0)
                self.assertGreater(cl.get('unpriced_omitted', 0), 0)
                self.assertEqual(cl['models'][0]['model'], 'claude-sonnet-5-5')
                self.assertTrue(any('model breakdowns omitted' in g for g in u['gaps']))
                self.assertTrue(any('unpriced model details omitted' in g for g in u['gaps']))

    def test_usage_tab_fallback_bounds_oversized_pod_hold_reasons_through_aged_readback(self):
        import om_admin_store as st
        import om_core as c
        from om_work import board as ob
        from om_work import token_prices
        from om_work.token_usage import CHINA
        import om_orca_quota as oq

        raw_fixture = self._fixture()
        now = 1_795_764_600.0
        # Force two weekly quota deadlines 30s after publication so aged readback crosses both.
        raw_fixture['result']['rateLimits']['claude']['weekly']['resetsAt'] = (now + 30.0) * 1000
        raw_fixture['result']['rateLimits']['codex']['weekly']['resetsAt'] = (now + 30.0) * 1000
        iso_at = lambda offset_s: datetime.datetime.fromtimestamp(now + offset_s, CHINA).isoformat(timespec='seconds')
        emoji_reason = '\U0001f600' * 23_000
        expected_usd = token_prices.estimate_nano_usd('claude', 'claude-sonnet-5-5', (1000, 200, 0, 0, 0)) / 1e9

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / '.config/pod/config.yaml'
            pod_cfg.parent.mkdir(parents=True)
            pod_cfg.write_text(f'paused_agents:\n  antigravity: "{emoji_reason}"\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=('fixture',))
            (mon_dir / 'om-status.json').write_text(
                json.dumps({'generated_at': now, 'board': {'work': [], 'agents': [], 'gaps': [], 'incomplete': []}}),
                encoding='utf-8',
            )
            (mon_dir / 'om-status.txt').write_text('ok\n', encoding='utf-8')

            transcripts = root / '.local/state/claude/projects/fixture'
            transcripts.mkdir(parents=True)
            (transcripts / '00000000-0000-0000-0000-000000000006.jsonl').write_text(
                json.dumps({
                    'type': 'assistant', 'timestamp': iso_at(-120),
                    'cwd': str(root / 'worktrees/fixture/priced-01'),
                    'message': {'id': 'p-hold-1', 'model': 'claude-sonnet-5-5',
                                'usage': {'input_tokens': 1000, 'output_tokens': 200,
                                          'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}},
                }) + '\n',
                encoding='utf-8',
            )

            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(oq, '_read_clock', return_value=lambda: now),
                  patch.object(oq, '_default_orca_read', return_value=raw_fixture)):
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)

            for is_aged, read_at in ((False, now + 5.0), (True, now + proj.MAX_AGE_S - 1.0)):
                doc = proj.read_published(publish_path, now=read_at)
                tab = doc['tabs']['usage']
                wire = ob._wire(tab, field='tab', compact=False)
                self.assertLess(wire, 524_288)
                self.assertLessEqual(wire, proj.USAGE_TAB_BYTES)
                u = tab['build']['usage']
                by_prov = {p['provider']: p for p in u['providers']}
                if not is_aged:
                    self.assertEqual(by_prov['claude']['state'], 'ok')
                    self.assertFalse(by_prov['claude']['weekly']['expired'])
                    self.assertIsNotNone(by_prov['claude']['used_percent'])
                    self.assertEqual(by_prov['codex']['state'], 'ok')
                    self.assertFalse(by_prov['codex']['weekly']['expired'])
                    self.assertIsNotNone(by_prov['codex']['used_percent'])
                else:
                    self.assertEqual(by_prov['claude']['state'], 'expired')
                    self.assertTrue(by_prov['claude']['weekly']['expired'])
                    self.assertEqual(by_prov['claude']['code'], 'window_expired')
                    self.assertIsNone(by_prov['claude']['used_percent'])
                    self.assertEqual(by_prov['codex']['state'], 'expired')
                    self.assertTrue(by_prov['codex']['weekly']['expired'])
                    self.assertEqual(by_prov['codex']['code'], 'window_expired')
                    self.assertIsNone(by_prov['codex']['used_percent'])
                    self.assertEqual(u['state'], 'partial')
                # Core scalar totals, daily counts, and top tasks preserved.
                self.assertAlmostEqual(u['api_value']['total_usd'], expected_usd, places=9)
                self.assertEqual(u['api_value']['providers'][0]['tokens'], 1200)
                self.assertAlmostEqual(u['api_value']['providers'][0]['usd'], expected_usd, places=9)
                self.assertEqual(len(u['daily']), 14)
                self.assertEqual(u['daily'][-1]['providers']['claude']['tokens'], 1200)
                self.assertEqual(len(u['top_worktrees']), 1)
                self.assertEqual(u['top_worktrees'][0]['worktree'], 'fixture/priced-01')
                self.assertAlmostEqual(u['top_worktrees'][0]['usd'], expected_usd, places=9)
                self.assertEqual(u['worktree_summary']['task_count'], 1)
                self.assertEqual(u['worktree_summary']['priced_task_count'], 1)
                self.assertAlmostEqual(u['worktree_summary']['median_usd'], expected_usd, places=9)
                # Both Antigravity pools remain paused with bounded hold reasons plus visible omissions.
                for pool_id in proj.AGY_POOLS:
                    pool = by_prov['antigravity']['pools'][pool_id]
                    self.assertTrue(pool['paused'])
                    self.assertEqual(len(pool['holds']), 1)
                    self.assertEqual(pool['holds'][0]['target'], 'antigravity')
                    self.assertEqual(pool['holds'][0]['state'], 'paused')
                    self.assertLess(len(json.dumps(pool['holds'][0]['reason'])), 1024)
                self.assertEqual(u['by_worktree'], [])
                self.assertEqual(u['by_worktree_omitted'], 1)
                self.assertEqual(u['models_omitted'], 1)
                self.assertEqual(u['by_project'], [])
                self.assertEqual(u['by_project_omitted'], 1)
                self.assertEqual(u['hold_details_omitted'], 2)
                self.assertTrue(any('quota hold details trimmed' in g for g in u['gaps']))

    def test_review_rounds_publish_exact_subsecond_pod_dispatch_and_accept_edges(self):
        from dataclasses import replace
        import om_admin_store as st
        import om_core as c
        from om_work import board as ob
        from om_work.token_usage import CHINA
        import om_orca_quota as oq
        from test_om_board import readings

        raw_fixture = self._fixture()
        now = 1_795_764_600.0
        base_ts = now - 300.0
        r1_start = base_ts + 0.25
        r1_end = base_ts + 0.7505
        r2_start = base_ts + 60.0
        r2_end = base_ts + 120.0

        def iso_at(ts_val):
            return datetime.datetime.fromtimestamp(ts_val, CHINA).isoformat(timespec='auto')

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / '.config/pod/config.yaml'
            pod_cfg.parent.mkdir(parents=True)
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=('os',))

            wt_path = str(root / 'worktrees/os/subsec-review')
            base_row = readings()('pod')[0]
            route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'fallback_tag': None}
            records = (
                {'assignment': 'a1', 'role': 'review', 'profile': 'review-deep', 'title': 'Subsecond review',
                 'void': False, 'requested_route': route, 'effective_route': route,
                 'events': [
                     {'kind': 'dispatched', 'at': r1_start, 'detail': 'Review 1'},
                     {'kind': 'accepted', 'at': r1_end, 'detail': 'read, succeeded'},
                     {'kind': 'review_verdict', 'at': r1_end, 'detail': 'pass'},
                 ]},
                {'assignment': 'a2', 'role': 'review', 'profile': 'review-deep', 'title': 'Whole-second review',
                 'void': False, 'requested_route': route, 'effective_route': route,
                 'events': [
                     {'kind': 'dispatched', 'at': r2_start, 'detail': 'Review 2'},
                     {'kind': 'accepted', 'at': r2_end, 'detail': 'read, succeeded'},
                     {'kind': 'review_verdict', 'at': r2_end, 'detail': 'pass'},
                 ]},
            )
            pod_row = replace(
                base_row,
                worktree=wt_path,
                opened=ob._iso(base_ts - 3600),
                unaccepted=(),
                assignment_records=records,
                events=(),
            )
            read = readings(pod=[pod_row])
            data = {k: read(k) for k in ('github', 'pod', 'orca', 'closed', 'requests', 'roles', 'operations', 'dev')}

            transcripts = root / '.local/state/claude/projects/os'
            transcripts.mkdir(parents=True)
            claude_rows = [
                {'type': 'assistant', 'timestamp': iso_at(base_ts + 0.1), 'cwd': wt_path,
                 'message': {'id': 'before-edge', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 100, 'output_tokens': 10,
                                       'cache_read_input_tokens': 300, 'cache_creation_input_tokens': 60}}},
                {'type': 'assistant', 'timestamp': iso_at(base_ts + 0.5), 'cwd': wt_path,
                 'message': {'id': 'inside-subsec', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 100, 'output_tokens': 200,
                                       'cache_read_input_tokens': 300, 'cache_creation_input_tokens': 60}}},
                {'type': 'assistant', 'timestamp': iso_at(base_ts + 0.9), 'cwd': wt_path,
                 'message': {'id': 'after-edge', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 100, 'output_tokens': 30,
                                       'cache_read_input_tokens': 300, 'cache_creation_input_tokens': 60}}},
                {'type': 'assistant', 'timestamp': iso_at(r2_start + 10.0), 'cwd': wt_path,
                 'message': {'id': 'inside-whole', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 100, 'output_tokens': 100,
                                       'cache_read_input_tokens': 300, 'cache_creation_input_tokens': 60}}},
            ]
            (transcripts / '00000000-0000-0000-0000-000000000007.jsonl').write_text(
                ''.join(json.dumps(r) + '\n' for r in claude_rows), encoding='utf-8',
            )

            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(oq, '_read_clock', return_value=lambda: now),
                  patch.object(oq, '_default_orca_read', return_value=raw_fixture)):
                projected_board = ob.project(read, data, None, now=now)
                tl = projected_board['timeline']['work']['os#183']
                self.assertIn('.250000', tl['assignments'][0]['dispatched_at'])
                self.assertIn('.750500', tl['assignments'][0]['accepted_at'])
                (mon_dir / 'om-status.json').write_text(
                    json.dumps({'generated_at': now, 'board': projected_board}), encoding='utf-8',
                )
                (mon_dir / 'om-status.txt').write_text('ok\n', encoding='utf-8')
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)

            doc = proj.read_published(publish_path, now=now + 5.0)
            for u in (doc['tabs']['usage']['build']['usage'], doc['board']['build'][0]['usage']):
                by_wt = {row['worktree']: row for row in u['by_worktree']}
                wt = by_wt['os/subsec-review']
                self.assertEqual(len(wt['rounds']), 2)
                self.assertEqual(wt['rounds'][0]['tokens'], 660)
                r1s = support.configured_time(datetime.datetime.fromtimestamp(r1_start, datetime.timezone.utc))
                r1e = support.configured_time(datetime.datetime.fromtimestamp(r1_end, datetime.timezone.utc))
                r2s = support.configured_time(datetime.datetime.fromtimestamp(r2_start, datetime.timezone.utc))
                r2e = support.configured_time(datetime.datetime.fromtimestamp(r2_end, datetime.timezone.utc))
                self.assertEqual(wt['rounds'][0]['review_started_at'], r1s.iso)
                self.assertEqual(wt['rounds'][0]['review_ended_at'], r1e.iso)
                self.assertIn(f'.250000{r1s.offset}', wt['rounds'][0]['review_started_at'])
                self.assertIn(f'.750500{r1e.offset}', wt['rounds'][0]['review_ended_at'])
                self.assertEqual(wt['rounds'][1]['tokens'], 560)
                self.assertEqual(wt['rounds'][1]['review_started_at'], r2s.iso)
                self.assertEqual(wt['rounds'][1]['review_ended_at'], r2e.iso)

    def test_task_backed_lead_slug_keeps_task_metrics_while_verified_standing_seats_stay_excluded(self):
        import om_admin_store as st
        import om_core as c
        from om_work.token_usage import CHINA
        import om_orca_quota as oq

        raw_fixture = self._fixture()
        now = 1_795_764_600.0
        raw_fixture['result']['rateLimits']['claude']['weekly']['resetsAt'] = (now + 30.25) * 1000
        raw_fixture['result']['rateLimits']['codex']['updatedAt'] = (now - 550.25) * 1000
        iso_at = lambda offset_s: datetime.datetime.fromtimestamp(now + offset_s, CHINA).isoformat(timespec='seconds')
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=('fixture', 'beta', 'gamma'))

            status_doc = {
                'generated_at': now,
                'board': {
                    'roles': [
                        {'role': 'lead', 'project': 'gamma', 'worktree': '~/worktrees/gamma/lead'},
                    ],
                    'work': [
                        {'id': 'fixture#910', 'repo': 'fixture', 'number': 910, 'title': 'Lead scoring task',
                         'lane': 'now', 'worktree': '~/worktrees/fixture/lead', 'issue_why': ''},
                        {'id': 'pod:beta/lead-work', 'repo': 'beta', 'number': None, 'title': 'lead-work',
                         'lane': 'now', 'worktree': '~/worktrees/beta/lead'},
                        {'id': 'role:gamma/lead', 'repo': 'gamma', 'number': None, 'title': 'gamma lead',
                         'lane': 'now', 'worktree': '~/worktrees/gamma/lead'},
                    ],
                    'details': [],
                    'agents': [
                        {'id': 'role:fixture/analyst', 'role': 'analyst', 'path': '~/worktrees/fixture/analyst'},
                    ],
                    'timeline': {
                        'work': {
                            'fixture#910': {
                                'events': [{'source': 'github', 'event': 'opened', 'at': iso_at(-7200)}],
                                'earlier_unavailable': False,
                                'binding_unavailable': False,
                                'omitted_events': 0,
                                'assignments': [
                                    {'assignment': 'a1', 'role': 'review', 'state': 'in-review',
                                     'dispatched_at': iso_at(-600), 'accepted_at': iso_at(-200), 'active': False},
                                ],
                            },
                        },
                        'omitted_rows': 0,
                        'omitted_events': 0,
                    },
                    'gaps': [],
                    'incomplete': [],
                },
            }
            (mon_dir / 'om-status.json').write_text(json.dumps(status_doc), encoding='utf-8')
            (mon_dir / 'om-status.txt').write_text('ok\n', encoding='utf-8')

            transcripts = root / '.local/state/claude/projects/fixture'
            transcripts.mkdir(parents=True)
            rows = [
                {'type': 'assistant', 'timestamp': iso_at(-400), 'cwd': str(root / 'worktrees/fixture/lead'),
                 'message': {'id': 'm-task-lead', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 500, 'output_tokens': 100,
                                       'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}},
                {'type': 'assistant', 'timestamp': iso_at(-400), 'cwd': str(root / 'worktrees/beta/lead'),
                 'message': {'id': 'm-beta-lead', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 400, 'output_tokens': 50,
                                       'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}},
                {'type': 'assistant', 'timestamp': iso_at(-400), 'cwd': str(root / 'worktrees/gamma/lead'),
                 'message': {'id': 'm-standing-lead', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 300, 'output_tokens': 30,
                                       'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}},
                {'type': 'assistant', 'timestamp': iso_at(-400), 'cwd': str(root / 'worktrees/fixture/analyst'),
                 'message': {'id': 'm-standing-analyst', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 200, 'output_tokens': 20,
                                       'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}},
                {'type': 'assistant', 'timestamp': iso_at(-400), 'cwd': str(root / 'worktrees/os/director'),
                 'message': {'id': 'm-standing-dir', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 100, 'output_tokens': 10,
                                       'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}},
            ]
            (transcripts / '00000000-0000-0000-0000-000000000004.jsonl').write_text(
                ''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8',
            )
            roles = store.root / 'roles'
            roles.mkdir(exist_ok=True)
            (roles / 'analyst.json').write_text(json.dumps(
                {'role': 'analyst', 'worktree': '~/worktrees/fixture/analyst'}), encoding='utf-8')

            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(oq, '_read_clock', return_value=lambda: now),
                  patch.object(oq, '_default_orca_read', return_value=raw_fixture)):
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)

            u = proj.read_published(publish_path, now=now + 5.0)['tabs']['usage']['build']['usage']
            by_wt = {row['worktree']: row for row in u['by_worktree']}
            top_wt = {row['worktree']: row for row in u['top_worktrees']}
            # Task-backed worktrees with slug 'lead' keep full task metrics (including issue, title, rounds).
            self.assertEqual(u['worktree_summary']['task_count'], 2)
            self.assertIn('fixture/lead', by_wt)
            self.assertIn('beta/lead', by_wt)
            self.assertIn('fixture/lead', top_wt)
            self.assertIn('beta/lead', top_wt)
            self.assertEqual((by_wt['fixture/lead']['issue'], by_wt['fixture/lead']['title']),
                             (910, 'Lead scoring task'))
            self.assertEqual(len(by_wt['fixture/lead']['rounds']), 1)
            self.assertEqual(by_wt['fixture/lead']['rounds'][0]['tokens'], 600)
            # Verified standing seats remain excluded from task metrics and count toward their seat and provider.
            for excluded in ('gamma/lead', 'fixture/analyst', 'os/director'):
                self.assertNotIn(excluded, by_wt)
                self.assertNotIn(excluded, top_wt)
            self.assertEqual(u['api_value']['providers'][0]['tokens'], 600 + 450 + 330 + 220 + 110)
            by_place = {row.get('name') or row['project']: row for row in u['by_project']}
            self.assertEqual(by_place['leads']['claude_tokens'], 330)
            self.assertEqual(by_place['analysts']['claude_tokens'], 220)
            self.assertEqual(by_place['fixture']['claude_tokens'], 600)
            self.assertEqual(by_place['beta']['claude_tokens'], 450)
            self.assertEqual(by_place['director']['claude_tokens'], 110)

    def test_verified_issue_titles_shaped_like_fallback_preserved_while_synthetic_labels_omitted(self):
        import om_admin_store as st
        import om_core as c
        from om_work.token_usage import CHINA
        import om_orca_quota as oq

        raw_fixture = self._fixture()
        now = 1_795_764_600.0
        raw_fixture['result']['rateLimits']['claude']['weekly']['resetsAt'] = (now + 30.25) * 1000
        raw_fixture['result']['rateLimits']['codex']['updatedAt'] = (now - 550.25) * 1000
        iso_at = lambda offset_s: datetime.datetime.fromtimestamp(now + offset_s, CHINA).isoformat(timespec='seconds')
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=('fixture',))

            status_doc = {
                'generated_at': now,
                'board': {
                    'work': [
                        # Already-read verified GitHub issues whose real titles look like synthetic fallbacks.
                        {'id': 'fixture#920', 'repo': 'fixture', 'number': 920, 'title': 'Issue #920',
                         'lane': 'now', 'issue_why': '', 'worktree': '~/worktrees/fixture/real-920'},
                        {'id': 'fixture#921', 'repo': 'fixture', 'number': 921, 'title': 'issue-921',
                         'lane': 'now', 'issue_why': 'Real title', 'worktree': '~/worktrees/fixture/real-921'},
                        {'id': 'fixture#922', 'repo': 'fixture', 'number': 922, 'title': '#922',
                         'lane': 'now', 'worktree': '~/worktrees/fixture/real-922'},
                        # Synthetic Pod-only fallback (GitHub NOT read: no issue_why, no github timeline, Pod detail).
                        {'id': 'fixture#923', 'repo': 'fixture', 'number': 923, 'title': 'issue-923',
                         'lane': 'now', 'changed_short': ''},
                    ],
                    'details': [
                        {'id': 'fixture#920', 'record': 'Pod 0.22 objective issue-920 in ~/worktrees/fixture/real-920'},
                        {'id': 'fixture#922', 'record': 'GitHub: an open issue no other record names'},
                        {'id': 'fixture#923', 'record': 'Pod 0.22 objective issue-923 in ~/worktrees/fixture/synth-923'},
                    ],
                    'agents': [
                        # Synthetic Coordinator-only fallback (no verified GitHub work row).
                        {'id': 'worker:synth-924', 'role': 'coordinator', 'group': '~/worktrees/fixture/synth-924',
                         'issue': 'fixture#924', 'issue_title': 'Issue #924'},
                    ],
                    'timeline': {
                        'work': {
                            'fixture#920': {
                                'events': [{'source': 'github', 'event': 'opened', 'at': iso_at(-7200)}],
                                'earlier_unavailable': False,
                                'binding_unavailable': False,
                                'omitted_events': 0,
                            },
                        },
                        'omitted_rows': 0,
                        'omitted_events': 0,
                    },
                    'gaps': [],
                    'incomplete': [],
                },
            }
            (mon_dir / 'om-status.json').write_text(json.dumps(status_doc), encoding='utf-8')
            (mon_dir / 'om-status.txt').write_text('ok\n', encoding='utf-8')

            transcripts = root / '.local/state/claude/projects/fixture'
            transcripts.mkdir(parents=True)
            rows = [
                {'type': 'assistant', 'timestamp': iso_at(-300), 'cwd': str(root / f'worktrees/fixture/{slug}'),
                 'message': {'id': f'm-{slug}', 'model': 'claude-sonnet-5-5',
                             'usage': {'input_tokens': 200, 'output_tokens': 50,
                                       'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}}
                for slug in ('real-920', 'real-921', 'real-922', 'synth-923', 'synth-924')
            ]
            (transcripts / '00000000-0000-0000-0000-000000000005.jsonl').write_text(
                ''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8',
            )

            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(oq, '_read_clock', return_value=lambda: now),
                  patch.object(oq, '_default_orca_read', return_value=raw_fixture)):
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)

            u = proj.read_published(publish_path, now=now + 5.0)['tabs']['usage']['build']['usage']
            by_wt = {row['worktree']: row for row in u['by_worktree']}
            self.assertEqual((by_wt['fixture/real-920']['issue'], by_wt['fixture/real-920']['title']),
                             (920, 'Issue #920'))
            self.assertEqual((by_wt['fixture/real-921']['issue'], by_wt['fixture/real-921']['title']),
                             (921, 'issue-921'))
            self.assertEqual((by_wt['fixture/real-922']['issue'], by_wt['fixture/real-922']['title']),
                             (922, '#922'))
            self.assertEqual(by_wt['fixture/synth-923']['issue'], 923)
            self.assertNotIn('title', by_wt['fixture/synth-923'])
            self.assertEqual(by_wt['fixture/synth-924']['issue'], 924)
            self.assertNotIn('title', by_wt['fixture/synth-924'])

    @staticmethod
    def _history_759() -> dict:
        """The shape of the production hourly history (#759): 138 hourly rows over seven China days, a 3 h
        sampler outage on the last day, the agy pools unread for 21 h, early resets for Codex and agy-gemini."""
        from zoneinfo import ZoneInfo
        import om_settings

        path = pathlib.Path(__file__).resolve().parent / 'fixtures/quota-history-759.json'
        doc = json.loads(path.read_text(encoding='utf-8'))
        tz_name = om_settings.core_snapshot()['time_zone']
        if tz_name == 'Asia/Shanghai':
            return doc
        # Re-anchor the fixture onto the configured zone's own day and hour borders (no expected-number shifting).
        src_tz = ZoneInfo('Asia/Shanghai')
        dst_tz = ZoneInfo(tz_name)

        def reanchor(ts):
            if not isinstance(ts, (int, float)):
                return ts
            wall = datetime.datetime.fromtimestamp(ts, src_tz)
            return wall.replace(tzinfo=dst_tz).timestamp()

        doc['clock'] = 'UTC'
        for row in doc['samples']:
            row['sampled_at'] = reanchor(row['sampled_at'])
            utc_dt = datetime.datetime.fromtimestamp(row['sampled_at'], datetime.timezone.utc)
            row['hour'] = utc_dt.strftime('%Y-%m-%dT%H')
            row['day'] = utc_dt.strftime('%Y-%m-%d')
            for point in (*row.get('pools', {}).values(), row.get('fable_weekly')):
                if isinstance(point, dict):
                    for key in ('updated_at', 'resets_at'):
                        if key in point:
                            point[key] = reanchor(point[key])
        return doc

    # China day -> sum of positive same-window hourly deltas, from the fixture rows (see the arithmetic in comments).
    HISTORY_759_DAYS = ['2026-11-20', '2026-11-21', '2026-11-22', '2026-11-23', '2026-11-24', '2026-11-25', '2026-11-26']
    HISTORY_759_CLAUDE = [1.0, 24.0, 19.0, 6.0, 8.0, 19.0, 6.0]
    # Codex resets early on Nov 21 (99 -> 1: 30 before + 18 after = 48) and Nov 25 (100 -> 0: 0 before + 49 after) and
    # Nov 26 (14 + 24 across the 3.5 h outage, which is not bridged, then 100 -> 0 again).
    HISTORY_759_CODEX = [12.0, 48.0, 78.0, 0.0, 0.0, 49.0, 38.0]
    HISTORY_759_GEMINI = [8.0, 39.0, 3.0, 0.0, 12.0, 15.0, 0.72784423828125]
    HISTORY_759_CLAUDE_GPT = [0.0] * 7

    def _history_759_usage(self, root: pathlib.Path):
        import om_orca_quota as oq

        doc = self._history_759()
        (root / oq.HISTORY_NAME).write_text(json.dumps(doc), encoding='utf-8')
        now = max(row['sampled_at'] for row in doc['samples']) + 60.0
        daily = oq.read_daily_usage(now=now, state_dir=root, days=7)
        return now, daily, proj.workboard_usage(
            {'ok': True, 'state': 'ok', 'stale': False, 'read_at': now, 'providers': {}, 'pools': {}},
            daily, now, paused_agents=[], soft_drained_agents=[])

    def test_production_history_shape_projects_all_four_series_with_zero_and_gaps_kept_apart(self):
        with tempfile.TemporaryDirectory() as tmp:
            now, daily, usage = self._history_759_usage(pathlib.Path(tmp))

        self.assertTrue(daily['available'])
        self.assertEqual(daily['sample_count'], 138)
        rows = usage['per_day']
        self.assertEqual([r['date'] for r in rows], self.HISTORY_759_DAYS)
        self.assertEqual([r['claude_percent'] for r in rows], self.HISTORY_759_CLAUDE)
        self.assertEqual([r['codex_percent'] for r in rows], self.HISTORY_759_CODEX)
        self.assertEqual([r['agy_gemini_percent'] for r in rows], self.HISTORY_759_GEMINI)
        # agy Claude/GPT sat at 100% used all week: an observed zero on every day, not a missing value.
        self.assertEqual([r['agy_claude_percent'] for r in rows], self.HISTORY_759_CLAUDE_GPT)
        self.assertEqual([r['window_reset'] for r in rows],
                         [False, True, False, False, True, True, True])
        self.assertEqual([r['partial'] for r in rows], [False] * 6 + [True])

        # Unobserved runs: the 21 h agy outage touches both days, the 3.5 h sampler outage only the last one.
        by_day = {r['date']: r for r in rows}
        zt = support.configured_time(datetime.datetime(2026, 11, 25, 12, 0, tzinfo=datetime.timezone.utc))
        agy_run = [[f'2026-11-25T18:16:29{zt.offset}', f'2026-11-26T14:57:38{zt.offset}']]
        self.assertEqual(by_day['2026-11-25']['partial_pools'], ['agy_gemini', 'agy_claude'])
        self.assertEqual(by_day['2026-11-25']['gap_spans'], {'agy_gemini': agy_run, 'agy_claude': agy_run})
        outage = [[f'2026-11-26T06:25:02{zt.offset}', f'2026-11-26T09:58:20{zt.offset}']]
        self.assertEqual(by_day['2026-11-26']['partial_pools'], ['claude', 'codex', 'agy_gemini', 'agy_claude'])
        self.assertEqual(by_day['2026-11-26']['gap_spans']['claude'], outage)
        for earlier in self.HISTORY_759_DAYS[:5]:
            self.assertEqual(by_day[earlier]['partial_pools'], [])
            self.assertNotIn('gap_spans', by_day[earlier])
        notes = [g for g in usage['gaps'] if g.startswith('Daily quota chart: no ')]
        self.assertEqual(len(notes), 2)
        self.assertIn(f'no agy-gemini and agy-claude readings Wed 18:16 - Thu 14:57{zt.suffix} (21 h)', notes[0])
        self.assertIn(f'no claude-max and codex readings Thu 06:25 - Thu 09:58{zt.suffix} (4 h)', notes[1])
        self.assertTrue(all('never as zero' in g for g in notes))

    def test_production_history_publishes_the_same_days_in_the_sliced_usage_tab(self):
        import om_admin_store as st
        import om_core as c
        from om_work import board as ob
        import om_orca_quota as oq

        doc = self._history_759()
        now = max(row['sampled_at'] for row in doc['samples']) + 60.0
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            (mon_dir / oq.HISTORY_NAME).write_text(json.dumps(doc), encoding='utf-8')
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            publish_path = root / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=())
            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', root / 'worktrees'),
                  patch.object(c, 'HOME', root),
                  patch.object(oq, '_read_clock', return_value=lambda: now),
                  patch.object(oq, '_default_orca_read', side_effect=OSError('no orca in this test'))):
                proj.publish(admin, publish_path=publish_path, state_dir=mon_dir, now=now,
                             pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False)
            published = proj.read_published(publish_path, now=now + 5.0)

        usage = published['tabs']['usage']['build']['usage']
        self.assertEqual([r['claude_percent'] for r in usage['per_day']], self.HISTORY_759_CLAUDE)
        self.assertEqual([r['codex_percent'] for r in usage['per_day']], self.HISTORY_759_CODEX)
        self.assertEqual([r['agy_gemini_percent'] for r in usage['per_day']], self.HISTORY_759_GEMINI)
        self.assertEqual([r['agy_claude_percent'] for r in usage['per_day']], self.HISTORY_759_CLAUDE_GPT)
        zt = support.configured_time(datetime.datetime(2026, 11, 25, 12, 0, tzinfo=datetime.timezone.utc))
        self.assertEqual(usage['per_day'][-2]['gap_spans']['agy_claude'][0][0], f'2026-11-25T18:16:29{zt.offset}')
        self.assertEqual(published['board']['build'][0]['usage']['per_day'], usage['per_day'])

    def test_unobserved_pool_stays_none_and_never_becomes_a_zero_or_bridged_bar(self):
        from zoneinfo import ZoneInfo
        import om_orca_quota as oq
        import om_settings

        doc = self._history_759()
        tz = ZoneInfo(om_settings.core_snapshot()['time_zone'])
        for row in doc['samples']:
            if datetime.datetime.fromtimestamp(row['sampled_at'], tz).strftime('%Y-%m-%dT%H') >= '2026-11-25T19':
                row['pools'].pop('agy-gemini', None)
                row['pools'].pop('agy-claude', None)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / oq.HISTORY_NAME).write_text(json.dumps(doc), encoding='utf-8')
            now = max(row['sampled_at'] for row in doc['samples']) + 60.0
            usage = proj.workboard_usage(
                {'ok': True, 'state': 'ok', 'stale': False, 'read_at': now, 'providers': {}, 'pools': {}},
                oq.read_daily_usage(now=now, state_dir=root, days=7), now, paused_agents=[], soft_drained_agents=[])
        last = usage['per_day'][-1]
        self.assertIsNone(last['agy_gemini_percent'])
        self.assertIsNone(last['agy_claude_percent'])
        self.assertEqual(last['claude_percent'], 6.0)
        # The day before keeps what was read before the outage, flagged as partial.
        before = usage['per_day'][-2]
        self.assertEqual(before['agy_gemini_percent'], 15.0)
        self.assertEqual(before['partial_pools'], ['agy_gemini', 'agy_claude'])

    def test_stale_history_outside_seven_day_window_is_marked_stale_in_projection(self):
        import om_orca_quota as oq

        now = 1_795_764_600.0
        snap = oq.parse_rate_limits(self._fixture(), now=now)
        old_daily = {
            'schema': oq.HISTORY_SCHEMA,
            'available': True,
            'stale': False,
            'code': None,
            'sample_count': 2,
            'days': [{
                'day': '2026-10-01',
                'sample_count': 2,
                'pools': {'claude-max': {'delta_used_percent': 5.0, 'window_reset': False}},
                'fable_weekly': None,
            }],
        }
        usage = proj.workboard_usage(snap, old_daily, now, paused_agents=[], soft_drained_agents=[])
        self.assertEqual(usage['per_day'], [])
        self.assertFalse(usage['history']['available'])
        self.assertTrue(usage['history']['stale'])
        self.assertEqual(usage['history']['code'], 'history_stale')
        self.assertTrue(any('stale' in g.lower() for g in usage['gaps']))

    def test_unavailable_orca_snapshot_degrades_explicitly(self):
        now = 1_795_764_600.0
        err_snap = {
            'schema': 'ce-orca-quota/v1',
            'source': 'orca-account-list',
            'ok': False,
            'state': 'error',
            'code': 'timeout',
            'read_at': now,
            'stale': True,
            'providers': {},
            'pools': {},
        }
        usage = proj.workboard_usage(err_snap, None, now, paused_agents=[], soft_drained_agents=[])
        self.assertFalse(usage['ok'])
        self.assertEqual(usage['state'], 'error')
        self.assertTrue(any('timeout' in g for g in usage['gaps']))
        self.assertNotIn('by_project', usage)  # The transcript reader augments the published snapshot.
        for p in usage['providers']:
            self.assertIsNone(p['used_percent'])


class HotRebuildAndConcurrencyTests(unittest.TestCase):
    """Priority #590 item 33: authoritative skip fingerprint, slow/hot separation, and concurrent safety."""

    @staticmethod
    def _init_orca_wal_db(db_path: pathlib.Path):
        import sqlite3

        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path))
        conn.execute('PRAGMA journal_mode = WAL')
        conn.executescript("""
            CREATE TABLE runs (
                id TEXT PRIMARY KEY,
                objective TEXT NOT NULL DEFAULT '',
                coordinator_handle TEXT,
                coordinator_pane_key TEXT,
                consumer_generation INTEGER DEFAULT 0,
                updated_at TEXT
            );
            CREATE TABLE run_coordinator_handles (
                run_id TEXT NOT NULL,
                terminal_handle TEXT NOT NULL
            );
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                run_id TEXT,
                parent_id TEXT,
                created_by_terminal_handle TEXT,
                task_title TEXT,
                display_name TEXT,
                spec TEXT NOT NULL DEFAULT '',
                status TEXT,
                completed_at TEXT
            );
            CREATE TABLE dispatch_contexts (
                id TEXT PRIMARY KEY,
                run_id TEXT,
                task_id TEXT,
                status TEXT,
                assignee_handle TEXT,
                assignee_pane_key TEXT,
                creator_handle TEXT,
                process_incarnation TEXT,
                consumer_generation INTEGER DEFAULT 0,
                created_at TEXT,
                dispatched_at TEXT,
                completed_at TEXT,
                last_heartbeat_at TEXT
            );
            CREATE TABLE worker_dispatches (
                dispatch_id TEXT PRIMARY KEY,
                runtime_epoch TEXT,
                state TEXT,
                stage TEXT,
                worktree_id TEXT,
                agent_terminal_handle TEXT,
                start_options TEXT,
                created_at TEXT,
                updated_at TEXT
            );
            CREATE TABLE worker_dock_facts (
                dispatch_id TEXT PRIMARY KEY,
                state TEXT,
                model TEXT,
                settlement TEXT,
                changed_at INTEGER
            );
            CREATE TABLE messages (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT UNIQUE,
                run_id TEXT,
                from_handle TEXT,
                to_handle TEXT,
                subject TEXT,
                body TEXT,
                type TEXT,
                priority TEXT DEFAULT 'normal',
                payload TEXT DEFAULT '{}',
                created_at TEXT DEFAULT '2026-11-27T00:00:00Z'
            );
            CREATE TABLE message_dispatch_provenance (
                message_id TEXT PRIMARY KEY,
                dispatch_id TEXT,
                task_id TEXT
            );
        """)
        conn.commit()
        return conn

    def test_authoritative_fingerprint_detects_worker_pod_route_role_ops_and_skips_messages(self):
        import os
        import sqlite3
        import om_admin_store as st
        import om_core as c
        import om_monitor as mon
        from om_work import live_feed as comms
        from om_work import status as om_st

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            store = st.Store(base / 'admin', base / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.5'},
                                                  monitoring={'state': 'active'}))
            # Populate >220 legacy Pod hash dirs so objectives/ sits past old [:200] slice!
            pod_dir = base / '.local/state/pod'
            for i in range(225):
                (pod_dir / f'{i:04x}_legacy').mkdir(parents=True)
            obj_dir = pod_dir / f'objectives/{GITHUB_USER.lower()}--os'
            obj_dir.mkdir(parents=True)
            obj_log = obj_dir / 'om-hot-rebuild-590-33.jsonl'
            obj_log.write_text('{"event":"opened","objective":"om-hot-rebuild-590-33"}\n', encoding='utf-8')
            pod_cfg = base / '.config/pod/config.yaml'
            pod_cfg.parent.mkdir(parents=True, exist_ok=True)
            pod_cfg.write_text('schema: pod/v2\nroutes:\n  codex/gpt-6.1-terra/high: enabled\n', encoding='utf-8')

            orca_db = base / '.config/orca/orchestration.db'
            conn = self._init_orca_wal_db(orca_db)
            conn.execute(
                "INSERT INTO runs VALUES ('run_1', 'Hot rebuild', 'term_coord', 'tab1:leaf1', 1, '2026-11-27T00:00:00Z')"
            )
            conn.commit()

            mon_dir = base / 'monitor'
            mon_dir.mkdir()
            roster_path = mon_dir / 'roster.json'
            tailer = comms.CommsTailer(orca_db, resolver=comms.NodeResolver())
            roster_writer = comms.RosterWriter(roster_path)

            def sync_producer():
                from om_work import wake
                agents = tailer.roster()
                self.assertIsNotNone(agents)
                roster_writer.publish(agents)
                st_db = orca_db.stat()
                self.assertTrue(wake.write_roster_state(
                    roster_path, status='ok', db_identity=[st_db.st_dev, st_db.st_ino],
                ))

            sync_producer()

            admin = types.SimpleNamespace(store=store, registered=('os',))
            now = [1_790_000_000.0]
            rebuilds = []

            def fake_build(adm, cache, ts, *, monitor_dir=None, refresh_status=True, **kwargs):
                rebuilds.append(ts)
                return {
                    'text': f'ok-{len(rebuilds)}',
                    'board': {'agents': [], 'work': [], 'needs_j3w1': [], 'build': [{'records_at': 'now'}]},
                    'now': {'agents': [], 'work': [], 'needs_j3w1': [], 'build': [{'records_at': 'now'}]},
                    'first': {'ok': True},
                    'tabs': {},
                    'sleeping_work': {'total': 0, 'to_land': 0, 'orphans': 0, 'stale_base': 0, 'merged': 0,
                                      'unknown': 0, 'complete': True, 'failed_repos': [], 'rows': []},
                }

            def fake_refresh(adm_factory, *, now=None, root=None):
                return {'status': 'generated', 'at': int(now)}

            monitor = mon.Monitor(store=store, root=mon_dir, admin=lambda: admin, clock=lambda: now[0])
            try:
                with (patch.object(c, 'HOME', base),
                      patch.object(comms, 'ORCA_DB_PATH', orca_db),
                      patch.object(proj, '_default_build', side_effect=fake_build),
                      patch.object(om_st, 'refresh', side_effect=fake_refresh)):
                    # Initial cold build (never opens SQLite from hot process!)
                    with patch.object(sqlite3, 'connect', side_effect=AssertionError('hot path must never open SQLite')):
                        r0 = monitor.project_status()
                    self.assertEqual(r0['om_status']['status'], 'generated')
                    self.assertEqual(len(rebuilds), 1)

                    # No-change fast skip (0 subprocesses, 0 SQLite connections)
                    now[0] += 30.0
                    with (patch.object(subprocess, 'Popen', side_effect=AssertionError('no Popen on skip')),
                          patch.object(sqlite3, 'connect', side_effect=AssertionError('hot path must never open SQLite'))):
                        r_skip = monitor.project_status()
                    self.assertEqual(r_skip['om_status']['status'], 'unchanged')
                    self.assertTrue(r_skip['om_status']['skipped'])
                    self.assertEqual(len(rebuilds), 1)

                    # Message-only insert in Orca WAL woven through producer must NOT invalidate unchanged projection!
                    conn.execute(
                        "INSERT INTO messages (id, run_id, from_handle, to_handle, subject, body, type) "
                        "VALUES ('msg_1', 'run_1', 'term_coord', 'term_w1', 'ping', 'PRIVATE-BODY-SECRET', 'chat')"
                    )
                    conn.commit()
                    sync_producer()
                    now[0] += 5.0
                    with patch.object(sqlite3, 'connect', side_effect=AssertionError('hot path must never open SQLite')):
                        r_msg = monitor.project_status()
                    self.assertEqual(r_msg['om_status']['status'], 'unchanged')
                    self.assertTrue(r_msg['om_status']['skipped'])
                    self.assertEqual(len(rebuilds), 1)

                    # 1. Worker start committed in Orca WAL -> woven through existing roster producer -> rebuilds
                    conn.execute(
                        "INSERT INTO tasks (id, run_id, task_title, spec, status) "
                        "VALUES ('task_1', 'run_1', 'build-deep · hot', 'spec', 'dispatched')"
                    )
                    conn.execute(
                        "INSERT INTO dispatch_contexts (id, run_id, task_id, status, assignee_handle, "
                        "assignee_pane_key, creator_handle, process_incarnation, consumer_generation, created_at, dispatched_at) "
                        "VALUES ('ctx_1', 'run_1', 'task_1', 'dispatched', 'term_w1', 'tab2:leaf1', "
                        "'term_coord', 'pty1:inc1', 1, '2026-11-27T00:01:00Z', '2026-11-27T00:01:00Z')"
                    )
                    conn.execute(
                        "INSERT INTO worker_dispatches (dispatch_id, runtime_epoch, state, stage, worktree_id, "
                        "agent_terminal_handle, start_options, created_at, updated_at) "
                        "VALUES ('ctx_1', 'rt1', 'ready', 'running', 'wt1', 'term_w1', "
                        "'{\"launch\":{\"effective\":{\"agent\":\"antigravity\",\"model\":\"gemini-4-neon-high\",\"effort\":\"high\"}}}', "
                        "'2026-11-27T00:01:00Z', '2026-11-27T00:01:00Z')"
                    )
                    conn.commit()
                    sync_producer()
                    now[0] += 5.0
                    with patch.object(sqlite3, 'connect', side_effect=AssertionError('hot path must never open SQLite')):
                        r_start = monitor.project_status()
                    self.assertEqual(r_start['om_status']['status'], 'generated')
                    self.assertEqual(len(rebuilds), 2)

                    # Message-only insert FROM THE LIVE WORKER (mutates `said`/`said_at` in roster.json!) MUST STILL SKIP!
                    conn.execute(
                        "INSERT INTO messages (id, run_id, from_handle, to_handle, subject, body, type, created_at) "
                        "VALUES ('msg_w1', 'run_1', 'term_w1', 'term_coord', 'chatter subject', 'SECRET', 'status', '2026-11-27T00:01:30Z')"
                    )
                    conn.commit()
                    sync_producer()
                    self.assertEqual(comms.read_roster(roster_path)['agents'][0]['said'], 'chatter subject')
                    now[0] += 5.0
                    with patch.object(sqlite3, 'connect', side_effect=AssertionError('hot path must never open SQLite')):
                        r_worker_msg = monitor.project_status()
                    self.assertTrue(r_worker_msg['om_status']['skipped'])
                    self.assertEqual(len(rebuilds), 2)

                    # 2. Effective route change in Orca WAL -> woven through producer -> invalidates & rebuilds
                    conn.execute(
                        "UPDATE worker_dispatches SET start_options = "
                        "'{\"launch\":{\"effective\":{\"agent\":\"codex\",\"model\":\"gpt-6.2-sol\",\"effort\":\"xhigh\"}}}', "
                        "updated_at = '2026-11-27T00:02:00Z' WHERE dispatch_id = 'ctx_1'"
                    )
                    conn.commit()
                    sync_producer()
                    now[0] += 5.0
                    with patch.object(sqlite3, 'connect', side_effect=AssertionError('hot path must never open SQLite')):
                        r_route = monitor.project_status()
                    self.assertEqual(r_route['om_status']['status'], 'generated')
                    self.assertEqual(len(rebuilds), 3)

                    # 3. Worker stop in Orca WAL -> woven through producer -> invalidates & rebuilds
                    conn.execute("UPDATE worker_dispatches SET state = 'succeeded' WHERE dispatch_id = 'ctx_1'")
                    conn.execute("UPDATE dispatch_contexts SET status = 'completed', completed_at = '2026-11-27T00:03:00Z' WHERE id = 'ctx_1'")
                    conn.commit()
                    sync_producer()
                    now[0] += 5.0
                    with patch.object(sqlite3, 'connect', side_effect=AssertionError('hot path must never open SQLite')):
                        r_stop = monitor.project_status()
                    self.assertEqual(r_stop['om_status']['status'], 'generated')
                    self.assertEqual(len(rebuilds), 4)

                    # 4. Pod assignment event appended to state/objectives/<repo>/*.jsonl -> invalidates & rebuilds
                    with obj_log.open('a', encoding='utf-8') as fh:
                        fh.write('{"event":"assigned","assignment":"a1","dispatch":"ctx_1"}\n')
                    now[0] += 5.0
                    r_pod = monitor.project_status()
                    self.assertEqual(r_pod['om_status']['status'], 'generated')
                    self.assertEqual(len(rebuilds), 5)

                    # 5. Roles JSON create + same-size/same-mtime atomic replace -> both invalidate & rebuild
                    roles_dir = store.root / 'roles'
                    roles_dir.mkdir(exist_ok=True)
                    role_file = roles_dir / 'lead-os.json'
                    role_file.write_text('{"role":"lead","route":"model-a"}\n', encoding='utf-8')
                    fixed_ns = 1_790_000_000_000_000_000
                    os.utime(role_file, ns=(fixed_ns, fixed_ns))
                    now[0] += 5.0
                    self.assertEqual(monitor.project_status()['om_status']['status'], 'generated')
                    self.assertEqual(len(rebuilds), 6)

                    tmp_role = roles_dir / '.role.tmp'
                    tmp_role.write_text('{"role":"lead","route":"model-b"}\n', encoding='utf-8')
                    os.utime(tmp_role, ns=(fixed_ns, fixed_ns))
                    os.replace(tmp_role, role_file)
                    now[0] += 5.0
                    self.assertEqual(monitor.project_status()['om_status']['status'], 'generated')
                    self.assertEqual(len(rebuilds), 7)

                    # 6. ops/ file create -> invalidates & rebuilds
                    op_file = store.ops / 'op-0123456789ab.json'
                    op_file.write_text('{"id":"op-0123456789ab","state":"running"}\n', encoding='utf-8')
                    now[0] += 5.0
                    self.assertEqual(monitor.project_status()['om_status']['status'], 'generated')
                    self.assertEqual(len(rebuilds), 8)

                    # 7. Final unchanged tick skips cleanly
                    now[0] += 5.0
                    self.assertTrue(monitor.project_status()['om_status']['skipped'])
                    self.assertEqual(len(rebuilds), 8)
            finally:
                conn.close()

    def test_hot_fingerprint_never_opens_sqlite_or_creates_root_shm(self):
        import sqlite3
        import om_admin_store as st
        import om_core as c
        import om_monitor as mon
        from om_work import live_feed as comms
        from om_work import status as om_st

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            store = st.Store(base / 'admin', base / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            orca_db = base / '.config/orca/orchestration.db'
            conn = self._init_orca_wal_db(orca_db)
            conn.execute("INSERT INTO runs VALUES ('run_1', 'No SHM', 'term_c', 'tab1', 1, '2026-11-27T00:00:00Z')")
            conn.commit()
            conn.close()
            # Cleanly closed WAL DB has no -shm sidecar; hot process must NEVER create one!
            shm_path = pathlib.Path(str(orca_db) + '-shm')
            shm_path.unlink(missing_ok=True)
            self.assertTrue(orca_db.exists())
            self.assertFalse(shm_path.exists())

            mon_dir = base / 'monitor'
            mon_dir.mkdir()
            roster_path = mon_dir / 'roster.json'
            comms.RosterWriter(roster_path).publish([])
            from om_work import wake
            st_db = orca_db.stat()
            self.assertTrue(wake.write_roster_state(
                roster_path, status='ok', db_identity=[st_db.st_dev, st_db.st_ino],
            ))
            admin = types.SimpleNamespace(store=store, registered=('os',))
            now = [1_790_000_000.0]

            def fake_build(adm, cache, ts, *, monitor_dir=None, refresh_status=True, **kwargs):
                return support.empty_om_build('ok')

            monitor = mon.Monitor(store=store, root=mon_dir, admin=lambda: admin, clock=lambda: now[0])
            with (patch.object(c, 'HOME', base),
                  patch.object(c, 'VAR', base / 'var'),
                  patch.object(c, 'INSTALLED', base / 'installed'),
                  patch.object(c, 'LOCAL_REG', base / 'previews'),
                  patch.object(comms, 'ORCA_DB_PATH', orca_db),
                  patch.object(proj, '_default_build', side_effect=fake_build),
                  patch.object(om_st, 'refresh', return_value={'status': 'generated', 'at': int(now[0])}),
                  patch.object(sqlite3, 'connect', side_effect=AssertionError('hot path must never open SQLite'))):
                fp = proj.input_fingerprint(store, monitor_dir=mon_dir, orca_db=orca_db, roster_path=roster_path)
                self.assertTrue(fp.startswith('sha256:'))
                r1 = monitor.project_status()
                self.assertEqual(r1['om_status']['status'], 'generated')
                now[0] += 5.0
                r2 = monitor.project_status()
                self.assertEqual('unchanged', r2['om_status'].get('status'), r2)
                self.assertIs(r2['om_status'].get('skipped'), True, r2)
            self.assertFalse(shm_path.exists(), 'hot projection must never create orchestration.db-shm')

    def test_cold_permission_malformed_truncated_and_pod_cap_skip_dispositions(self):
        import os
        import om_admin_store as st
        from om_work import live_feed as comms
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            store = st.Store(base / 'admin', base / 'anchor')
            store.init()
            pod_dir = base / 'pod'
            obj_repo = pod_dir / f'objectives/{GITHUB_USER.lower()}--os'
            obj_repo.mkdir(parents=True)
            (obj_repo / 'obj1.jsonl').write_text('{"event":"opened"}\n', encoding='utf-8')
            pod_cfg = base / 'pod.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            mon_dir = base / 'monitor'
            mon_dir.mkdir()
            pub_path = base / 'om/om.json'
            roster_path = pub_path.with_name('roster.json')
            orca_db = base / 'orca/orchestration.db'
            orca_db.parent.mkdir(parents=True)
            orca_db.write_bytes(b'placeholder-not-opened')
            admin = types.SimpleNamespace(store=store, registered=('os',))
            now = [1_790_000_000.0]
            builds = []

            def fake_builder(adm, cache, ts):
                builds.append(ts)
                return {
                    'text': f'b-{len(builds)}',
                    'board': {'work': [], 'releases': [], 'agents': [], 'steps': [], 'build': [{'stale': False}]},
                    'now': {'work': [], 'releases': [], 'agents': [], 'steps': [], 'build': [{'stale': False}]},
                    'tabs': {},
                }

            # 1. Cold missing roster.json while orca_db exists -> incomplete; NEVER skips even after build!
            r_cold = proj.publish(admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                                  builder=fake_builder, pod_dir=pod_dir, pod_config=pod_cfg,
                                  orca_db=orca_db, roster_path=roster_path)
            self.assertEqual(r_cold['status'], 'generated')
            self.assertTrue(r_cold['fingerprint'].startswith('incomplete:'))
            now[0] += 5.0
            unchanged, parts = proj.fingerprint_check(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            )
            self.assertIsNone(unchanged)
            self.assertIn('orca-roster:missing', parts[2])
            r_still_cold = proj.publish(admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                                        builder=fake_builder, pod_dir=pod_dir, pod_config=pod_cfg,
                                        orca_db=orca_db, roster_path=roster_path)
            self.assertFalse(r_still_cold['skipped'])
            self.assertEqual(len(builds), 2)

            # 2. Malformed roster.json -> incomplete; refuses skip
            roster_path.parent.mkdir(parents=True, exist_ok=True)
            roster_path.write_text('{bad json', encoding='utf-8')
            unchanged, parts = proj.fingerprint_check(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            )
            self.assertIsNone(unchanged)
            self.assertIn('orca-roster:malformed', parts[2])

            # 3. Truncated roster (>= ROSTER_MAX = 64 live dispatch rows) -> refuses authoritative unchanged!
            full_roster = [
                {'id': f'builder:ctx_{i}', 'dispatch_id': f'ctx_{i}', 'state': 'working', 'model': 'gpt-6.2-sol'}
                for i in range(wake.ROSTER_MAX)
            ]
            st_db = orca_db.stat()
            comms.RosterWriter(roster_path).publish(full_roster)
            self.assertTrue(wake.write_roster_state(
                roster_path, status='ok', db_identity=[st_db.st_dev, st_db.st_ino],
            ))
            now[0] += 5.0
            r_trunc1 = proj.publish(admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                                    builder=fake_builder, pod_dir=pod_dir, pod_config=pod_cfg,
                                    orca_db=orca_db, roster_path=roster_path)
            self.assertTrue(r_trunc1['fingerprint'].startswith('incomplete:'))
            now[0] += 5.0
            unchanged, parts = proj.fingerprint_check(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            )
            self.assertIsNone(unchanged)
            self.assertIn('orca-roster:truncated', parts[2])

            # 4. Complete bounded roster (< ROSTER_MAX) with matching companion -> authoritative; rebuilds once then fast-skips!
            comms.RosterWriter(roster_path).publish(full_roster[:2])
            self.assertTrue(wake.write_roster_state(
                roster_path, status='ok', db_identity=[st_db.st_dev, st_db.st_ino],
            ))
            now[0] += 5.0
            r_ok = proj.publish(admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                                builder=fake_builder, pod_dir=pod_dir, pod_config=pod_cfg,
                                orca_db=orca_db, roster_path=roster_path)
            self.assertTrue(r_ok['fingerprint'].startswith('sha256:'))
            now[0] += 5.0
            r_ok_skip = proj.publish(admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                                     builder=fake_builder, pod_dir=pod_dir, pod_config=pod_cfg,
                                     orca_db=orca_db, roster_path=roster_path)
            self.assertTrue(r_ok_skip['skipped'])

            # 5. Permission error reading roster.json or scanning Pod objectives -> refuses skip!
            orig_os_open = os.open

            def deny_roster(p, *args, **kwargs):
                if pathlib.Path(p) == roster_path:
                    raise PermissionError('EACCES')
                return orig_os_open(p, *args, **kwargs)

            with patch.object(os, 'open', side_effect=deny_roster):
                unchanged, parts = proj.fingerprint_check(
                    admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                    pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                )
            self.assertIsNone(unchanged)
            self.assertIn('orca-roster:inaccessible', parts[2])

            orig_scandir = os.scandir

            def deny_obj_repo(p):
                if pathlib.Path(p) == obj_repo:
                    raise PermissionError('EACCES')
                return orig_scandir(p)

            with patch.object(os, 'scandir', side_effect=deny_obj_repo):
                unchanged, parts = proj.fingerprint_check(
                    admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                    pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                )
            self.assertIsNone(unchanged)
            self.assertTrue(any('inaccessible' in reason for reason in parts[2]))

            # 6. Bounded Pod objectives scan caps exceeded -> explicitly incomplete (never skips on truncated sample!)
            (obj_repo / 'obj2.jsonl').write_text('{"event":"opened"}\n', encoding='utf-8')
            (obj_repo / 'obj3.jsonl').write_text('{"event":"opened"}\n', encoding='utf-8')
            _toks, _q, inc_files = proj._input_fingerprint_parts(
                store, pod_dir=pod_dir, monitor_dir=mon_dir, pod_config=pod_cfg,
                orca_db=orca_db, roster_path=roster_path, pod_max_files=2,
            )
            self.assertIn('pod-objectives:truncated', inc_files)

            (pod_dir / f'objectives/{GITHUB_USER.lower()}--second-repo').mkdir()
            (pod_dir / f'objectives/{GITHUB_USER.lower()}--third-repo').mkdir()
            _toks, _q, inc_repos = proj._input_fingerprint_parts(
                store, pod_dir=pod_dir, monitor_dir=mon_dir, pod_config=pod_cfg,
                orca_db=orca_db, roster_path=roster_path, pod_max_repos=2,
            )
            self.assertIn('pod-objectives:repos-truncated', inc_repos)

    def test_truncated_fingerprint_backs_off_latch_retries_across_projector_processes(self):
        import om_admin_store as st
        import om_core as c
        import om_monitor as mon
        from om_work import status as om_st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            store = st.Store(base / 'admin', base / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            admin = types.SimpleNamespace(store=store, registered=('os',))
            root = base / 'monitor'
            elapsed = 1000
            refresh_times = []

            def project():
                # systemd starts a new oneshot for each wake.
                monitor = mon.Monitor(store=store, root=root, admin=lambda: admin,
                                      clock=lambda: 1_790_000_000 + elapsed)
                return monitor.project_status()['om_status']

            pod = base / '.local/state/pod'
            pod.mkdir(parents=True)
            (pod / 'directory-a').mkdir()
            (pod / 'directory-b').mkdir()
            wake_path = root / wake.WAKE_PENDING_NAME
            refresh_path = root / wake.REFRESH_REQUEST_NAME

            def refresh(*args, **kwargs):
                refresh_times.append(elapsed)
                self.assertTrue(wake.request_wake(wake_path, reason='mid-build'))
                return {'status': 'generated'}

            with (patch.object(c, 'HOME', base),
                  patch.object(proj, 'POD_DIRECT_FILES_MAX', 1),
                  patch.object(mon.time, 'monotonic', side_effect=lambda: elapsed),
                  patch.object(proj, '_default_build', return_value={'text': 'fixture'}),
                  patch.object(om_st, 'refresh', side_effect=refresh) as native):
                self.assertEqual(project()['retry_in_s'], 180)
                snapshot = root / 'om.json'
                self.assertTrue(json.loads(snapshot.read_text())['fingerprint'].startswith('incomplete:'))
                self.assertTrue(wake_path.exists())

                for elapsed in range(1001, 1600):
                    self.assertTrue(wake.request_wake(wake_path, reason='pod'))
                    self.assertTrue(proj.request_refresh(refresh_path))
                    status = project()['status']
                    if status == 'generated':
                        self.assertTrue(wake_path.exists())  # the refresh recreated it during the build
                    else:
                        self.assertEqual(status, 'deferred')
                        self.assertFalse(wake_path.exists())
                    self.assertFalse(refresh_path.exists())
                self.assertEqual(refresh_times, [1000, 1180, 1360, 1540])
                self.assertEqual(json.loads(snapshot.read_text())['generated_at'], 1_790_001_540)

                elapsed = 1720
                (pod / 'directory-b').rmdir()
                self.assertEqual(project()['status'], 'generated')  # periodic timer, no new wake
                self.assertEqual(native.call_count, 5)
                self.assertFalse(json.loads(snapshot.read_text())['fingerprint'].startswith('incomplete:'))
                elapsed += 1
                self.assertEqual(project()['status'], 'unchanged')
                self.assertEqual(native.call_count, 5)

                # The fresh complete snapshot would skip an ordinary timer tick.
                self.assertTrue(proj.request_refresh(refresh_path))
                with patch.object(st, 'write_atomic', side_effect=OSError('retry record unavailable')):
                    with self.assertRaisesRegex(OSError, 'retry record unavailable'):
                        project()
                self.assertTrue(refresh_path.exists())

                # An interruption after the latch is consumed must carry that request to the timer.
                with patch.object(mon.Monitor, 'refresh_status', side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        project()
                self.assertFalse(refresh_path.exists())
                self.assertEqual(native.call_count, 5)
                deadline = elapsed + mon.OM_INTERRUPTED_RETRY_S
                for elapsed in (elapsed + 1, elapsed + 79, deadline - 1):
                    self.assertTrue(wake.request_wake(wake_path, reason='pod'))
                    self.assertEqual(project()['status'], 'deferred')
                    self.assertFalse(wake_path.exists())
                self.assertEqual(native.call_count, 5)
                self.assertTrue(proj.fingerprint_check(admin, publish_path=snapshot, state_dir=root,
                                                       now=1_790_000_000 + deadline)[0])
                elapsed = deadline
                self.assertFalse(refresh_path.exists())
                self.assertEqual(project()['status'], 'generated')
                self.assertEqual(native.call_count, 6)

                # A control-store read failure must drain the wake and preserve the refresh
                # without reaching native reads, even when the published fingerprint matches.
                self.assertTrue(proj.request_refresh(refresh_path))
                with patch.object(store, 'state', side_effect=st.ControlStateError('unreadable', 'test')):
                    self.assertEqual(project(), {'status': 'unknown', 'reason': 'ControlStateError',
                                                 'retry_in_s': mon.OM_RETRY_S})
                self.assertFalse(wake_path.exists())
                self.assertFalse(refresh_path.exists())
                self.assertEqual(native.call_count, 6)
                elapsed += 1
                self.assertEqual(project()['status'], 'deferred')
                elapsed += mon.OM_RETRY_S - 1
                self.assertEqual(project()['status'], 'generated')
                self.assertEqual(native.call_count, 7)

                # A malformed private deadline recovers without trapping later path wakes.
                wake_path.with_name('projection-retry.json').write_text('[]')
                self.assertTrue(project()['retry_record_recovered'])
                self.assertEqual(project()['status'], 'unchanged')

                # A native halt takes the failure delay even when the fingerprint is also incomplete.
                (pod / 'directory-b').mkdir()
                native.side_effect = lambda *args, **kwargs: dict(refresh(*args, **kwargs), native_halted=True)
                status = project()
                self.assertTrue(status['fingerprint_incomplete'])
                self.assertTrue(status['native_halted'])
                self.assertEqual(status['retry_in_s'], 120)

    def test_mid_build_wake_and_explicit_refresh_latch_ordering_through_exit(self):
        import om_admin_store as st
        import om_core as c
        import om_monitor as mon
        from om_work import status as om_st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            store = st.Store(base / 'admin', base / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.8'},
                                                  monitoring={'state': 'active'}))
            mon_dir = base / 'monitor'
            mon_dir.mkdir()
            admin = types.SimpleNamespace(store=store, registered=('os',))
            now = [1_790_000_000.0]
            builds = []
            mid_build_hook = [None]

            monitor = mon.Monitor(store=store, root=mon_dir, admin=lambda: admin, clock=lambda: now[0])
            wake_path = monitor._om_wake_path()
            refresh_path = monitor._om_refresh_path()

            def fake_build(adm, cache, ts, *, monitor_dir=None, refresh_status=True, **kwargs):
                builds.append(ts)
                # Latch MUST already be cleared before sampling/build started!
                self.assertFalse(wake_path.exists())
                self.assertFalse(refresh_path.exists())
                cb = mid_build_hook[0]
                if cb is not None:
                    mid_build_hook[0] = None
                    cb()
                return {
                    'text': f'build-{len(builds)}',
                    'board': {'agents': [], 'work': [], 'needs_j3w1': [], 'build': [{'records_at': 'now'}]},
                    'now': {'agents': [], 'work': [], 'needs_j3w1': [], 'build': [{'records_at': 'now'}]},
                    'first': {'ok': True},
                    'tabs': {},
                    'sleeping_work': {'total': 0, 'to_land': 0, 'orphans': 0, 'stale_base': 0, 'merged': 0,
                                      'unknown': 0, 'complete': True, 'failed_repos': [], 'rows': []},
                }

            with (patch.object(c, 'HOME', base),
                  patch.object(proj, '_default_build', side_effect=fake_build),
                  patch.object(om_st, 'refresh', return_value={'status': 'generated', 'at': int(now[0])})):
                # Initial wake + mid-build event arriving while build #1 is in flight
                obj_log = base / f'.local/state/pod/objectives/{GITHUB_USER.lower()}--os/race.jsonl'
                obj_log.parent.mkdir(parents=True, exist_ok=True)
                obj_log.write_text('{"event":"opened"}\n', encoding='utf-8')
                wake.request_wake(wake_path, reason='initial')

                def arrive_mid_build():
                    with obj_log.open('a', encoding='utf-8') as fh:
                        fh.write('{"event":"assigned","assignment":"a4"}\n')
                    wake.request_wake(wake_path, reason='mid-build-append')

                mid_build_hook[0] = arrive_mid_build
                r1 = monitor.project_status()
                self.assertEqual(r1['om_status']['status'], 'generated')
                # Mid-build wake MUST remain pending on disk through exit!
                self.assertTrue(wake_path.exists(), 'later event must remain pending through exit')

                # PathExists follow-up pass clears latch, sees mid-build append, rebuilds, and settles!
                now[0] += 1.0
                r2 = monitor.project_status()
                self.assertEqual(r2['om_status']['status'], 'generated')
                self.assertEqual(len(builds), 2)
                self.assertFalse(wake_path.exists())

                # Explicit refresh request (`?fresh=1`) forces rebuild even with unchanged inputs and clears latch
                self.assertTrue(proj.request_refresh(refresh_path))
                self.assertTrue(refresh_path.exists())
                now[0] += 5.0
                r3 = monitor.project_status()
                self.assertEqual(r3['om_status']['status'], 'generated')
                self.assertEqual(len(builds), 3)
                self.assertFalse(refresh_path.exists())

                # Subsequent tick with no pending refresh fast-skips
                now[0] += 5.0
                r4 = monitor.project_status()
                self.assertTrue(r4['om_status']['skipped'])
                self.assertEqual(len(builds), 3)

    def test_slow_input_fingerprint_skips_timestamps_and_tracks_aging_both_ways(self):
        from om_work import slow_inputs as inputs

        start = 1_790_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            paths = dict(state_dir=root, publish_path=root / 'om.json', orca_db=root / 'absent.db',
                         pod_dir=root / 'pod', pod_config=root / 'pod.yaml')
            build = Mock(return_value={'text': 'fixture'})
            row = {'number': 608, 'updated_at': 'issue edit', 'observed_at': 'source date'}
            cache = {'schema': inputs.SCHEMA, 'updated_at': start,
                     'github': {'rows': [row], 'observed_at': start, 'attempted_at': start}}
            inputs.save_atomic(root, cache)
            first = proj.publish(None, now=start, builder=build, **paths)
            previous_stat = proj._stat_token(inputs.cache_path(root))

            cache['updated_at'] = start + 300
            cache['github'].update(observed_at=start + 300, attempted_at=start + 300)
            inputs.save_atomic(root, cache)
            self.assertNotEqual(proj._stat_token(inputs.cache_path(root)), previous_stat)
            unchanged, _ = proj.fingerprint_check(None, now=start + 301, **paths)
            self.assertEqual(unchanged['fingerprint'], first['fingerprint'])
            self.assertTrue(proj.publish(None, now=start + 301, builder=build, **paths)['skipped'])
            self.assertEqual(build.call_count, 1)

            row['observed_at'] = 'revised source date'
            inputs.save_atomic(root, cache)
            self.assertIsNone(proj.fingerprint_check(None, now=start + 302, **paths)[0])
            self.assertFalse(proj.publish(None, now=start + 302, builder=build, **paths)['skipped'])

            deadline = start + 300 + inputs.GITHUB_STALE_S
            proj.publish(None, now=deadline, force=True, builder=build, **paths)
            self.assertIsNotNone(proj.fingerprint_check(None, now=deadline, **paths)[0])
            # The timer sees aging with no cache write while the published snapshot is still fresh.
            self.assertIsNone(proj.fingerprint_check(None, now=deadline + 1, **paths)[0])
            aged = proj.publish(None, now=deadline + 1, builder=build, **paths)
            self.assertFalse(aged['skipped'])
            self.assertIsNotNone(proj.fingerprint_check(None, now=deadline + 2, **paths)[0])

            # Same content, newer observation. The timer's stale publication must be replaced.
            cache['github'].update(observed_at=deadline + 2, attempted_at=deadline + 2)
            inputs.save_atomic(root, cache)
            self.assertIsNone(proj.fingerprint_check(None, now=deadline + 2, **paths)[0])
            recovered = proj.publish(None, now=deadline + 2, builder=build, **paths)
            self.assertFalse(recovered['skipped'])
            self.assertNotEqual(recovered['fingerprint'], aged['fingerprint'])

    def test_slow_input_fingerprint_tracks_closed_and_sleeping_deadlines(self):
        from om_work import slow_inputs as inputs

        now = 1_790_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            paths = dict(state_dir=root, publish_path=root / 'om.json', orca_db=root / 'absent.db',
                         pod_dir=root / 'pod', pod_config=root / 'pod.yaml')
            build = Mock(return_value={'text': 'fixture'})
            for source, field, stale_after in (
                ('closed', 'observed_at', inputs.GITHUB_STALE_S),
                ('sleeping_work', 'observed_at', inputs.SLEEPING_STALE_S),
            ):
                with self.subTest(source=source, field=field):
                    cache = {
                        'schema': inputs.SCHEMA,
                        'closed': {'rows': [], 'observed_at': now},
                        'sleeping_work': {'summary': {'complete': True, 'rows': []}, 'observed_at': now},
                    }
                    cache[source][field] = now - stale_after
                    inputs.save_atomic(root, cache)
                    proj.publish(None, now=now, force=True, builder=build, **paths)
                    self.assertIsNotNone(proj.fingerprint_check(None, now=now, **paths)[0])
                    self.assertIsNone(proj.fingerprint_check(None, now=now + 1, **paths)[0])

    def test_missing_closed_rows_stay_named_through_a_failed_refresh(self):
        from om_work import slow_inputs as inputs

        now = 1_790_000_000.0
        source = Mock(return_value=[{'number': 1}], closed_missing=34)
        fresh = inputs._refresh_github_source(source, 'closed', {}, now)
        self.assertEqual(inputs.read_closed({'closed': fresh}, now),
                         ([{'number': 1}], now, 'GitHub closed issues: 34 more not listed'))
        source.side_effect = ValueError('Source unavailable')
        kept = inputs._refresh_github_source(source, 'closed', fresh, now + 1200)
        self.assertEqual(inputs.read_closed({'closed': kept}, now + 1200)[2],
                         'GitHub closed issues: cached reading stale (20m old; last refresh failed); '
                         'GitHub closed issues: 34 more not listed')
        source.side_effect, source.closed_missing = None, 0
        whole = inputs._refresh_github_source(source, 'closed', kept, now + 1500)
        self.assertIsNone(inputs.read_closed({'closed': whole}, now + 1500)[2])
        # A refresh starts from the last good reading, but only from a whole one.
        for before, known in ((whole, [{'number': 1}]), (kept, ()), ({**whole, 'missing': None}, ()), (None, ())):
            with self.subTest(before=before), tempfile.TemporaryDirectory() as tmp:
                inputs.save_atomic(tmp, {'schema': inputs.SCHEMA, 'closed': before})
                inputs.refresh(types.SimpleNamespace(registered=()), tmp, now=now + 3000, source=source,
                               sleeping_builder=Mock(side_effect=ValueError('fixture')))
                self.assertEqual(source.closed_known, known)

    def test_slow_cache_replace_failure_keeps_content_and_dates_together(self):
        from om_work import slow_inputs as inputs

        now = 1_790_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            previous = {'schema': inputs.SCHEMA, 'updated_at': now,
                        'github': {'rows': [{'number': 608}], 'observed_at': now, 'attempted_at': now}}
            inputs.save_atomic(root, previous)
            next_at = now + 620
            replacement = {'schema': inputs.SCHEMA, 'updated_at': next_at,
                           'github': {'rows': [{'number': 609}], 'observed_at': next_at, 'attempted_at': next_at}}
            with patch.object(inputs.os, 'replace', side_effect=OSError('replace failed')):
                with self.assertRaises(OSError):
                    inputs.save_atomic(root, replacement)
            self.assertEqual(inputs.load(root), previous)
            self.assertEqual(list(root.iterdir()), [inputs.cache_path(root)])

    def test_slow_input_fingerprint_handles_invalid_dates_and_unreadable_cache(self):
        from om_work import slow_inputs as inputs

        now = 1_790_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            path = inputs.cache_path(root)
            paths = dict(state_dir=root, publish_path=root / 'om.json', orca_db=root / 'absent.db',
                         pod_dir=root / 'pod', pod_config=root / 'pod.yaml')
            cache = {'schema': inputs.SCHEMA, 'github': {'rows': [], 'observed_at': 10**400}}
            inputs.save_atomic(root, cache)
            loaded = inputs.load(root)
            self.assertEqual(inputs.read_github(loaded, now), (None, None, None))
            build = Mock(return_value={'text': 'fixture'})
            proj.publish(None, now=now, builder=build, **paths)

            for malformed in (False, 'bad date', float('inf'), float('nan')):
                with self.subTest(malformed=malformed):
                    cache['github']['observed_at'] = malformed
                    inputs.save_atomic(root, cache)
                    self.assertIsNotNone(proj.fingerprint_check(None, now=now, **paths)[0])

            cache['github']['observed_at'] = now + inputs.TIME_FORWARD_SKEW + 1
            inputs.save_atomic(root, cache)
            self.assertIn('in the future', inputs.read_github(inputs.load(root), now)[2])
            self.assertIsNone(proj.fingerprint_check(None, now=now, **paths)[0])
            proj.publish(None, now=now, builder=build, **paths)
            self.assertIsNone(proj.fingerprint_check(None, now=now + 1, **paths)[0])

            for malformed, reason in ((b'{', 'malformed'), (b'[' * 1200, 'malformed')):
                path.write_bytes(malformed)
                unchanged, parts = proj.fingerprint_check(None, now=now, **paths)
                self.assertIsNone(unchanged)
                self.assertIn(f'monitor:{inputs.CACHE_NAME}:{reason}', parts.incomplete)
                self.assertEqual(parts.slow_inputs.data, {})
            with path.open('wb') as fh:
                fh.truncate(inputs.CACHE_MAX_BYTES + 1)
            self.assertIn(f'monitor:{inputs.CACHE_NAME}:oversize',
                          proj.fingerprint_check(None, now=now, **paths)[1].incomplete)

    def test_hot_vs_slow_separation_cold_warm_failure_and_no_git_gh_guard(self):
        import om_admin_store as st
        import om_core as c
        import om_monitor as mon
        from om_work import slow_inputs
        from om_work import status as om_st

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            store = st.Store(base / 'admin', base / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.5'},
                                                  monitoring={'state': 'active'}))
            mon_dir = base / 'monitor'
            mon_dir.mkdir()
            admin = types.SimpleNamespace(store=store, registered=('os',), policy={})
            now = [1_790_000_000.0]

            open_issues = [{
                'number': 590, 'title': 'Hot rebuild', 'url': f'https://github.com/{GITHUB_USER}/os/issues/590',
                'repository': {'nameWithOwner': f'{GITHUB_USER}/os'}, 'labels': [],
                'createdAt': '2026-11-20T00:00:00Z', 'updatedAt': '2026-11-27T00:00:00Z', 'why': 'Speed',
            }]
            closed_issues = [{
                'number': 513, 'title': 'Retired role', 'url': f'https://github.com/{GITHUB_USER}/os/issues/513',
                'repository': {'nameWithOwner': f'{GITHUB_USER}/os'},
                'createdAt': '2026-11-20T00:00:00Z', 'updatedAt': '2026-11-26T00:00:00Z',
                'closedAt': '2026-11-26T12:00:00Z', 'why': '',
            }]
            gh_fail = [False]
            sleep_fail = [False]
            git_gh_calls = []
            hot_guard_active = [False]
            # A source can catch an exception and report a gap. Still fail on any hot read.
            hot_calls = []
            self.addCleanup(self.assertEqual, hot_calls, [])

            def fake_native_call(argv, **kwargs):
                cmd = argv[0] if argv else ''
                if cmd in ('git', 'gh'):
                    if hot_guard_active[0]:
                        hot_calls.append(cmd)
                        raise AssertionError(f'Hot path must NEVER invoke {cmd}: {argv}')
                    git_gh_calls.append(list(argv))
                if cmd == 'gh':
                    if gh_fail[0]:
                        return 1, b'', b'network error'
                    if 'open' in argv:
                        return 0, json.dumps(open_issues).encode(), b''
                    if any('state:closed' in word for word in argv):
                        return 0, json.dumps({'total': len(closed_issues), 'rows': closed_issues}).encode(), b''
                return 1, b'', b''

            def fake_sleeping(repos, **kwargs):
                if hot_guard_active[0]:
                    hot_calls.append('sleeping_work')
                    raise AssertionError('Hot path must NEVER call sleeping_work_summary')
                git_gh_calls.append(['sleeping_work', list(repos)])
                if sleep_fail[0]:
                    return {'total': 0, 'to_land': 0, 'orphans': 0, 'stale_base': 0, 'merged': 0, 'unknown': 0,
                            'complete': False, 'failed_repos': list(repos), 'rows': []}
                return {
                    'total': 1, 'to_land': 0, 'orphans': 1, 'stale_base': 0, 'merged': 0, 'unknown': 0,
                    'complete': True, 'failed_repos': [],
                    'rows': [{'repo': 'os', 'worktree': 'w1', 'branch': 'feat-w1',
                              'ahead': 2, 'behind': 0, 'verdict': 'orphan'}],
                }

            fake_native = types.SimpleNamespace(
                project='os',
                call=fake_native_call,
                orca=lambda *a, **k: {'ok': True, '_meta': {'runtimeId': 'rt-1'},
                                      'result': {'worktrees': [], 'truncated': False, 'totalCount': 0,
                                                 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}},
                pod_objectives=lambda **k: [],
                hb=types.SimpleNamespace(pod_command=lambda *a: ['pod', *a]),
            )

            real_sources = om_st.Sources

            def make_sources(adm, **kw):
                s = real_sources(adm, **kw)
                s.native = fake_native
                return s

            monitor = mon.Monitor(store=store, root=mon_dir, admin=lambda: admin, clock=lambda: now[0])
            with (patch.object(c, 'HOME', base),
                  patch.object(c, 'DEV_ROOT', base / 'dev'),
                  patch.object(c, 'WORKTREES', base / 'worktrees'),
                  patch.object(c, 'uidgid', return_value=(1000, 1000)),
                  patch.object(om_st, 'Sources', side_effect=make_sources),
                  patch.object(om_st, '_relay_public_bot', return_value=None),
                  patch.object(om_st, 'workboard_usage', return_value={'providers': [], 'gaps': []}),
                  patch.object(om_st, 'concierge_agent', return_value={'id': 'role:concierge', 'who': 'OM Hermes',
                                                                       'project': '', 'agent': 'hermes', 'model': '',
                                                                       'effort': '', 'state': 'idle', 'source': ''}),
                  patch.object(om_st, 'running_orca_release', return_value=None),
                  patch.object(proj, 'sleeping_work_summary', side_effect=fake_sleeping),
                  patch.object(subprocess, 'Popen', side_effect=AssertionError('no raw Popen'))):
                # 1. Cold cache: hot succeeds with ZERO git/gh and honest unavailable markers
                hot_guard_active[0] = True
                r_cold = monitor.project_status()
                hot_guard_active[0] = False
                self.assertEqual(r_cold['om_status']['status'], 'generated')
                self.assertEqual(git_gh_calls, [])
                doc_cold = proj.read_published(mon_dir / 'om.json', now=now[0] + 1)
                cold_gaps = doc_cold['board']['build'][0]['gaps']
                self.assertIn('GitHub: unknown', cold_gaps)
                self.assertTrue(any('Sleeping work' in g for g in cold_gaps))

                # 2. Slow timer refreshes GitHub + sleeping_work and swaps cache atomically
                now[0] += 10.0
                r_slow = monitor.refresh_inputs()
                self.assertEqual(r_slow['om_inputs']['status'], 'refreshed')
                self.assertEqual(r_slow['om_inputs']['sources']['github'], 'ok')
                self.assertEqual(r_slow['om_inputs']['sources']['sleeping_work'], 'ok')
                self.assertGreater(len(git_gh_calls), 0)

                # 3. Hot rebuild picks up cache with ZERO git/gh, preserving counts and github_at
                now[0] += 5.0
                calls_before_hot = len(git_gh_calls)
                hot_guard_active[0] = True
                r_hot = monitor.project_status()
                hot_guard_active[0] = False
                self.assertEqual(r_hot['om_status']['status'], 'generated')
                self.assertEqual(len(git_gh_calls), calls_before_hot)
                doc_hot = proj.read_published(mon_dir / 'om.json', now=now[0] + 1)
                self.assertIn('GitHub: 1 open issues read', doc_hot['text'])
                self.assertEqual(doc_hot['sleeping_work']['total'], 1)
                self.assertTrue(doc_hot['sleeping_work']['complete'])
                self.assertTrue(doc_hot['board']['build'][0].get('github_at'))

                # 4. Warm restart (brand-new Monitor instance): unchanged skips; changed hot uses cache with 0 git/gh
                now[0] += 20.0
                monitor2 = mon.Monitor(store=store, root=mon_dir, admin=lambda: admin, clock=lambda: now[0])
                hot_guard_active[0] = True
                self.assertTrue(monitor2.project_status()['om_status']['skipped'])
                store.update_state(lambda s: s.update(setup={'release': '5.0.6'}))
                now[0] += 5.0
                r_warm = monitor2.project_status()
                hot_guard_active[0] = False
                self.assertEqual(r_warm['om_status']['status'], 'generated')
                self.assertEqual(len(git_gh_calls), calls_before_hot)

                # An identical slow refresh advances the saved timestamps without waking or rebuilding.
                now[0] += 10.0
                before = slow_inputs.load(mon_dir)
                same = monitor2.refresh_inputs(force=True)
                self.assertFalse(same['om_inputs']['changed'])
                self.assertFalse(monitor2._om_wake_path().exists())
                after = slow_inputs.load(mon_dir)
                self.assertGreater(after['github']['observed_at'], before['github']['observed_at'])
                self.assertGreater(after['github']['attempted_at'], before['github']['attempted_at'])
                with patch.object(om_st, 'refresh', wraps=om_st.refresh) as refresh:
                    self.assertTrue(monitor2.project_status()['om_status']['skipped'])
                refresh.assert_not_called()

                # A timer-only aging publication must be followed by a wake on identical recovery.
                now[0] += slow_inputs.GITHUB_STALE_S + 1
                monitor2.project_status()
                aged = proj.read_published(mon_dir / 'om.json', now=now[0])
                self.assertTrue(any('GitHub: cached reading stale' in g for g in aged['board']['build'][0]['gaps']))
                recovered = monitor2.refresh_inputs(force=True)
                self.assertTrue(recovered['om_inputs']['changed'])
                self.assertTrue(monitor2._om_wake_path().exists())
                self.assertFalse(monitor2.project_status()['om_status'].get('skipped', False))
                good = slow_inputs.load(mon_dir)['github']
                healthy = proj.read_published(mon_dir / 'om.json', now=now[0])
                self.assertFalse(any(g.startswith('GitHub:') for g in healthy['board']['build'][0]['gaps']))

                # A failure at 591 s since success keeps the data and reports the failure before age-staleness.
                gh_fail[0] = True
                sleep_fail[0] = True
                now[0] += 591.0
                r_fail = monitor2.refresh_inputs(force=True)
                self.assertTrue(r_fail['om_inputs']['changed'])
                self.assertTrue(monitor2._om_wake_path().exists())
                self.assertEqual(r_fail['om_inputs']['sources']['github'], 'stale')
                self.assertEqual(r_fail['om_inputs']['sources']['sleeping_work'], 'stale')
                retained = slow_inputs.load(mon_dir)['github']
                self.assertEqual(retained['observed_at'], good['observed_at'])
                self.assertEqual(retained['attempted_at'] - retained['observed_at'], 591.0)

                hot_guard_active[0] = True
                r_degraded = monitor2.project_status()
                hot_guard_active[0] = False
                self.assertEqual(r_degraded['om_status']['status'], 'generated')
                doc_deg = proj.read_published(mon_dir / 'om.json', now=now[0] + 1)
                self.assertIn('GitHub: 1 open issues read', doc_deg['text'])
                self.assertEqual(doc_deg['sleeping_work']['total'], 1)
                deg_gaps = doc_deg['board']['build'][0]['gaps']
                self.assertIn('GitHub: last refresh failed; showing cached reading', deg_gaps)
                self.assertTrue(any('Sleeping work' in g and 'showing cached reading' in g for g in deg_gaps))

                slow_inputs.cache_path(mon_dir).write_text('{', encoding='utf-8')
                now[0] += 1.0
                hot_guard_active[0] = True
                self.assertEqual(monitor2.project_status()['om_status']['status'], 'generated')
                hot_guard_active[0] = False
                damaged = proj.read_published(mon_dir / 'om.json', now=now[0])
                self.assertIn('GitHub: unknown', damaged['board']['build'][0]['gaps'])
                self.assertTrue(damaged['fingerprint'].startswith('incomplete:'))

                gh_fail[0] = sleep_fail[0] = False
                git_gh_calls.clear()
                standalone = proj.publish(lambda: admin, state_dir=mon_dir, publish_path=mon_dir / 'om.json',
                                          now=now[0], force=True, orca_db=base / 'absent.db',
                                          pod_dir=base / 'pod', pod_config=base / 'pod.yaml')
                self.assertTrue(standalone['fingerprint'].startswith('incomplete:'))
                self.assertTrue(any(call[0] == 'gh' for call in git_gh_calls))
                self.assertTrue(any(call[0] == 'sleeping_work' for call in git_gh_calls))
                self.assertFalse(any(call[0] == 'git' for call in git_gh_calls))
                restored = proj.read_published(mon_dir / 'om.json', now=now[0])
                self.assertIn('GitHub: 1 open issues read', restored['text'])

                # 6. Monitoring stopped gate blocks BOTH refresh_inputs and project_status
                mon.disable(store, by='test')
                self.assertEqual(monitor2.refresh_inputs()['skipped'], 'monitoring is not active')
                self.assertEqual(monitor2.project_status()['skipped'], 'monitoring is not active')

    def test_concurrent_hot_publish_during_slow_refresh_and_mid_rebuild_event(self):
        import threading
        import om_admin_store as st
        import om_core as c
        import om_monitor as mon
        from om_work import slow_inputs
        from om_work import status as om_st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            store = st.Store(base / 'admin', base / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.5'},
                                                  monitoring={'state': 'active'}))
            mon_dir = base / 'monitor'
            mon_dir.mkdir()
            admin = types.SimpleNamespace(store=store, registered=('os',), policy={})
            now = [1_790_000_000.0]

            # Seed initial slow cache (generation 1)
            slow_inputs.save_atomic(mon_dir, {
                'schema': slow_inputs.SCHEMA,
                'updated_at': now[0] - 400.0,
                'github': {'status': 'ok', 'observed_at': now[0] - 400.0, 'attempted_at': now[0] - 400.0,
                           'error': None, 'rows': [{'number': 1, 'title': 'old-issue',
                                                    'url': f'https://github.com/{GITHUB_USER}/os/issues/1',
                                                    'repository': {'nameWithOwner': f'{GITHUB_USER}/os'},
                                                    'labels': [], 'createdAt': '2026-11-20T00:00:00Z',
                                                    'updatedAt': '2026-11-20T00:00:00Z', 'why': ''}]},
                'closed': {'status': 'ok', 'observed_at': now[0] - 400.0, 'attempted_at': now[0] - 400.0,
                           'error': None, 'rows': []},
                'sleeping_work': {'status': 'ok', 'observed_at': now[0] - 400.0, 'attempted_at': now[0] - 400.0,
                                  'error': None, 'last_failed_repos': [], 'repos': ['os'],
                                  'summary': {'total': 0, 'to_land': 0, 'orphans': 0, 'stale_base': 0,
                                              'merged': 0, 'unknown': 0, 'complete': True,
                                              'failed_repos': [], 'rows': []}},
            })

            slow_entered = threading.Event()
            allow_slow_finish = threading.Event()
            slow_result = {}

            def slow_sleep(repos, **kwargs):
                slow_entered.set()
                self.assertTrue(allow_slow_finish.wait(timeout=5.0))
                return {
                    'total': 2, 'to_land': 1, 'orphans': 1, 'stale_base': 0, 'merged': 0, 'unknown': 0,
                    'complete': True, 'failed_repos': [],
                    'rows': [
                        {'repo': 'os', 'worktree': 'w-new', 'branch': 'feat-new',
                         'ahead': 1, 'behind': 0, 'verdict': 'orphan'},
                        {'repo': 'os', 'worktree': 'w-other', 'branch': 'feat-other',
                         'ahead': 2, 'behind': 0, 'verdict': 'orphan'},
                    ],
                }

            hot_label = ['initial']
            mid_rebuild_inject = [None]

            def fake_generate(source, *, now=None, previous=None, silent_proofs=None):
                cb = mid_rebuild_inject[0]
                if cb is not None:
                    mid_rebuild_inject[0] = None
                    cb()
                gh_rows = source('github')
                return {
                    'generated_at': float(now),
                    'text': f'hot={hot_label[0]} gh={len(gh_rows)}',
                    'digest': f'hot={hot_label[0]}',
                    'board': {'work': [], 'agents': [], 'releases': [], 'gaps': [], 'incomplete': []},
                }

            fake_slow_source = lambda name: ([{'number': 1}, {'number': 2}] if name == 'github'
                                             else [] if name == 'closed'
                                             else (_ for _ in ()).throw(ValueError('unexpected source')))
            real_inputs_refresh = slow_inputs.refresh

            monitor = mon.Monitor(store=store, root=mon_dir, admin=lambda: admin, clock=lambda: now[0])
            with (patch.object(c, 'HOME', base),
                  patch.object(c, 'DEV_ROOT', base / 'dev'),
                  patch.object(c, 'WORKTREES', base / 'worktrees'),
                  patch.object(c, 'uidgid', return_value=(1000, 1000)),
                  patch.object(om_st, 'generate', side_effect=fake_generate),
                  patch.object(om_st.Sources, 'release_tool_versions', return_value={}),
                  patch.object(om_st, '_relay_public_bot', return_value=None),
                  patch.object(om_st, 'workboard_usage', return_value={'providers': [], 'gaps': []}),
                  patch.object(om_st, 'concierge_agent', return_value={'id': 'role:concierge', 'who': 'OM Hermes',
                                                                       'project': '', 'agent': 'hermes', 'model': '',
                                                                       'effort': '', 'state': 'idle', 'source': ''}),
                  patch.object(proj, '_read_usage_projection', return_value={'providers': [], 'gaps': []}),
                  patch.object(proj, 'sleeping_work_summary', side_effect=slow_sleep),
                  patch.object(slow_inputs, 'refresh',
                               side_effect=lambda adm, rt, **kw: real_inputs_refresh(
                                   adm, rt, source=fake_slow_source, sleeping_builder=slow_sleep, **kw))):
                # Kick off slow refresh on background thread
                def run_slow():
                    slow_result['out'] = monitor.refresh_inputs(force=True)

                t = threading.Thread(target=run_slow)
                t.start()
                self.assertTrue(slow_entered.wait(timeout=5.0), 'Slow thread must enter heavy I/O')

                # While slow thread holds om-inputs.lock, hot publish MUST NOT block and publishes new hot event!
                hot_label[0] = 'worker-started-live'
                r_hot = monitor.project_status()
                self.assertEqual(r_hot['om_status']['status'], 'generated')
                doc_during = proj.read_published(mon_dir / 'om.json', now=now[0] + 1)
                self.assertEqual(doc_during['text'], 'hot=worker-started-live gh=1')
                self.assertEqual(doc_during['sleeping_work']['total'], 0)

                # Release slow thread -> atomically swaps om-inputs-cache.json without overwriting om.json
                allow_slow_finish.set()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive())
                self.assertEqual(slow_result['out']['om_inputs']['status'], 'refreshed')
                doc_after_slow = proj.read_published(mon_dir / 'om.json', now=now[0] + 2)
                self.assertEqual(doc_after_slow['text'], 'hot=worker-started-live gh=1')

                # Next hot publish sees swapped cache -> rebuilds with BOTH live hot event AND fresh slow cache!
                now[0] += 5.0
                r_merged = monitor.project_status()
                self.assertEqual(r_merged['om_status']['status'], 'generated')
                doc_merged = proj.read_published(mon_dir / 'om.json', now=now[0] + 1)
                self.assertEqual(doc_merged['text'], 'hot=worker-started-live gh=2')
                self.assertEqual(doc_merged['sleeping_work']['total'], 2)

                # Mid-hot-rebuild event is NOT lost because om.json is stamped with the pre-build fingerprint!
                obj_log = base / f'.local/state/pod/objectives/{GITHUB_USER.lower()}--os/race.jsonl'
                obj_log.parent.mkdir(parents=True, exist_ok=True)
                obj_log.write_text('{"event":"opened"}\n', encoding='utf-8')
                now[0] += 5.0

                def inject_during_rebuild():
                    with obj_log.open('a', encoding='utf-8') as fh:
                        fh.write('{"event":"assigned","assignment":"a2"}\n')
                    hot_label[0] = 'after-mid-rebuild-event'

                mid_rebuild_inject[0] = inject_during_rebuild
                r_race1 = monitor.project_status()
                self.assertEqual(r_race1['om_status']['status'], 'generated')
                # Immediately following tick MUST NOT skip: it detects the mid-rebuild append and rebuilds!
                now[0] += 1.0
                r_race2 = monitor.project_status()
                self.assertEqual(r_race2['om_status']['status'], 'generated')
                doc_race2 = proj.read_published(mon_dir / 'om.json', now=now[0] + 1)
                self.assertEqual(doc_race2['text'], 'hot=after-mid-rebuild-event gh=2')

                # A replacement immediately after fingerprinting must wait for the follow-up build.
                real_check = proj.fingerprint_check
                replacement = slow_inputs.load(mon_dir)
                replacement['github']['rows'].append({'number': 3})
                replacement_sleeping = replacement['sleeping_work']['summary']
                replacement_sleeping['rows'].pop()
                replacement_sleeping['total'] = 1
                check_options = dict(publish_path=mon_dir / 'om.json', state_dir=mon_dir,
                                     roster_path=monitor._om_roster_path())

                def check_then_replace(*args, **kwargs):
                    result = real_check(*args, **kwargs)
                    slow_inputs.save_atomic(mon_dir, replacement)
                    return result

                now[0] += 1
                wake.request_wake(monitor._om_refresh_path(), reason='fresh')
                with patch.object(proj, 'fingerprint_check', side_effect=check_then_replace):
                    self.assertEqual(monitor.project_status()['om_status']['status'], 'generated')
                before_follow_up = proj.read_published(mon_dir / 'om.json', now=now[0])
                self.assertIn('gh=2', before_follow_up['text'])
                self.assertEqual(before_follow_up['sleeping_work']['total'], 2)
                self.assertIsNone(real_check(admin, now=now[0], **check_options)[0])
                self.assertFalse(monitor._om_wake_path().exists())
                self.assertFalse(monitor._om_refresh_path().exists())

                # The next projection timer pass sees the out-of-band commit without a latch.
                now[0] += 120
                self.assertEqual(monitor.project_status()['om_status']['status'], 'generated')
                after_follow_up = proj.read_published(mon_dir / 'om.json', now=now[0])
                self.assertIn('gh=3', after_follow_up['text'])
                self.assertEqual(after_follow_up['sleeping_work']['total'], 1)

    def test_fingerprint_tracks_release_receipts_and_usage_quota_but_ignores_monitor_state(self):
        import om_admin_store as st
        import om_core as c
        import om_orca_quota as oq

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            store = st.Store(base / 'admin', base / 'anchor')
            store.init()
            installed_dir = base / 'installed'
            installed_dir.mkdir()
            var_dir = base / 'var'
            mon_dir = var_dir / 'monitor'
            mon_dir.mkdir(parents=True)
            rel_file = installed_dir / c.RELEASE_FILE
            rel_receipt = var_dir / 'release-update-status.json'
            rel_file.write_text('{"version":"5.0.7","source_commit":"' + 'a' * 40 + '"}\n', encoding='utf-8')
            rel_receipt.write_text('{"status":"complete","to_version":"5.0.7"}\n', encoding='utf-8')
            (mon_dir / 'state.json').write_text('{"counters":{"sweeps":1}}\n', encoding='utf-8')

            pod_dir = base / 'pod'
            pod_dir.mkdir()
            pod_cfg = base / 'pod-config.yaml'
            orca_db = base / 'orca/orchestration.db'
            pub_path = base / 'om/om.json'
            admin = types.SimpleNamespace(store=store, registered=('os',))
            now = [1_790_000_000.0]
            builds = []

            def fake_builder(adm, cache, ts):
                builds.append(ts)
                observed = {
                    oq.CACHE_NAME: oq.record_token(mon_dir / oq.CACHE_NAME),
                    oq.HISTORY_NAME: oq.record_token(mon_dir / oq.HISTORY_NAME),
                }
                return {
                    'text': f'build-{len(builds)}',
                    'board': {'work': [], 'releases': [], 'agents': [], 'steps': [], 'build': [{'stale': False}]},
                    'now': {'work': [], 'releases': [], 'agents': [], 'steps': [], 'build': [{'stale': False}]},
                    'tabs': {},
                    'observed_quota': observed,
                }

            with patch.object(c, 'INSTALLED', installed_dir), patch.object(c, 'VAR', var_dir):
                r0 = proj.publish(admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                                  builder=fake_builder, pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db)
                self.assertEqual(r0['status'], 'generated')
                self.assertEqual(len(builds), 1)

                # Unrelated monitor state.json sweep update MUST NOT invalidate hot fingerprint!
                (mon_dir / 'state.json').write_text(
                    '{"counters":{"sweeps":2},"last_sweep":{"id":"sw-2","findings":42}}\n', encoding='utf-8',
                )
                now[0] += 10.0
                r_mon = proj.publish(admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                                     builder=fake_builder, pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db)
                self.assertEqual(r_mon['status'], 'unchanged')
                self.assertTrue(r_mon['skipped'])
                self.assertEqual(len(builds), 1)

                # Installed dev release.json change MUST invalidate and rebuild
                rel_file.write_text('{"version":"5.0.8","source_commit":"' + 'b' * 40 + '"}\n', encoding='utf-8')
                now[0] += 10.0
                r_rel = proj.publish(admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                                     builder=fake_builder, pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db)
                self.assertEqual(r_rel['status'], 'generated')
                self.assertEqual(len(builds), 2)

                # Immediate re-run skips
                now[0] += 5.0
                self.assertTrue(proj.publish(
                    admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                    builder=fake_builder, pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db,
                )['skipped'])

                # release-update-status.json receipt change MUST invalidate and rebuild
                rel_receipt.write_text('{"status":"complete","to_version":"5.0.8"}\n', encoding='utf-8')
                now[0] += 10.0
                r_rcpt = proj.publish(admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                                      builder=fake_builder, pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db)
                self.assertEqual(r_rcpt['status'], 'generated')
                self.assertEqual(len(builds), 3)

                # Observed Usage quota cache change MUST invalidate, and following tick skips cleanly
                (mon_dir / oq.CACHE_NAME).write_text('{"schema":"ce-orca-quota/v1","ok":true}\n', encoding='utf-8')
                now[0] += 10.0
                r_quota = proj.publish(admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                                       builder=fake_builder, pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db)
                self.assertEqual(r_quota['status'], 'generated')
                self.assertEqual(len(builds), 4)

                now[0] += 5.0
                r_quota_skip = proj.publish(admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                                            builder=fake_builder, pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db)
                self.assertTrue(r_quota_skip['skipped'])
                self.assertEqual(len(builds), 4)

    def test_sleeping_work_reconciles_beyond_64_display_rows_and_marks_hard_scan_cap_partial(self):
        from om_work import slow_inputs

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            dev_root = root / 'dev'
            wt_root = root / 'worktrees'
            (dev_root / 'demo' / '.git').mkdir(parents=True)
            base_sha = 'a' * 40
            # Build 65 worktrees in one single scan output (no extra Git subprocesses)
            wt_blocks = [f'worktree {dev_root / "demo"}\nbranch refs/heads/main']
            ref_lines = []
            for idx in range(65):
                name = f'wt-{idx:03d}'
                branch = f'feat-{idx:03d}'
                wt_blocks.append(f'worktree {wt_root / "demo" / name}\nbranch refs/heads/{branch}')
                ref_lines.append(f'refs/heads/{branch}\t1 0')
            wt_porcelain = '\n\n'.join(wt_blocks) + '\n'
            ref_out = '\n'.join(ref_lines) + '\n'

            git_calls = []

            def fake_git(repo_dir, args, *, timeout=3):
                git_calls.append(list(args))
                if args[:2] == ['worktree', 'list']:
                    return wt_porcelain
                if args[:2] == ['rev-parse', '--verify']:
                    return base_sha + '\n'
                if args[:1] == ['for-each-ref']:
                    return ref_out
                raise AssertionError(f'Unexpected git args: {args}')

            now = 1_790_000_000.0
            with patch.object(proj, '_git_output', side_effect=fake_git):
                # Slow scan retains all 65 normalized rows in one scan
                entry = slow_inputs._refresh_sleeping_source(
                    ['demo'], {}, now, dev_root=dev_root, worktrees_root=wt_root,
                )
            self.assertEqual(entry['status'], 'ok')
            self.assertEqual(len(entry['summary']['rows']), 65)
            self.assertEqual(entry['summary']['total'], 65)
            self.assertEqual(entry['summary']['orphans'], 65)
            self.assertEqual(len(git_calls), 3)

            # Hot reclassification with row #65 (index 64) reopened gives exact updated counts and truncates display at 64
            cache = {'schema': slow_inputs.SCHEMA, 'sleeping_work': entry}
            reopened_path = str(wt_root / 'demo' / 'wt-064')
            with patch.object(proj, '_git_output', side_effect=AssertionError('hot path must not invoke git')):
                hot = slow_inputs.sleeping_work_for(
                    cache, ['demo'], now + 10, open_worktrees={reopened_path}, worktrees_root=wt_root,
                )
            self.assertTrue(hot['complete'])
            self.assertEqual(hot['total'], 65)
            self.assertEqual(hot['orphans'], 64)
            self.assertEqual(hot['to_land'], 1)
            self.assertEqual(len(hot['rows']), 64)

            # Hard scan cap exceeded -> explicitly marks partial totals (never pretends complete)
            with patch.object(proj, '_git_output', side_effect=fake_git):
                capped = proj.sleeping_work_summary(
                    ['demo'], dev_root=dev_root, worktrees_root=wt_root, row_limit=None, scan_cap=10,
                )
            self.assertFalse(capped['complete'])
            self.assertTrue(capped['partial'])
            self.assertEqual(capped['total'], 10)
            self.assertIn('scan cap (10) exceeded', capped['gap'])
            capped_entry = slow_inputs._refresh_sleeping_source(
                ['demo'], {}, now, sleeping_builder=lambda repos, **kw: capped,
            )
            self.assertEqual(capped_entry['status'], 'partial')
            capped_hot = slow_inputs.sleeping_work_for(
                {'schema': slow_inputs.SCHEMA, 'sleeping_work': capped_entry},
                ['demo'], now + 10, open_worktrees={str(wt_root / 'demo' / 'wt-000')}, worktrees_root=wt_root,
            )
            self.assertFalse(capped_hot['complete'])
            self.assertTrue(capped_hot['partial'])
            self.assertEqual(capped_hot['to_land'], 1)
            self.assertEqual(capped_hot['orphans'], 9)
            self.assertIn('partial', capped_hot['gap'])

    def test_scan_budgets_bound_enumeration_before_sorting_across_projection_and_watcher(self):
        import os
        import om_admin_store as st
        from om_work import wake

        class FakeDirEntry:
            def __init__(self, name: str, path: str, *, is_dir: bool = False):
                self.name = name
                self.path = path
                self._is_dir = is_dir

            def is_dir(self, *, follow_symlinks=True):
                return self._is_dir

            def is_file(self, *, follow_symlinks=True):
                return not self._is_dir

            def stat(self, *, follow_symlinks=True):
                return types.SimpleNamespace(
                    st_dev=1, st_ino=hash(self.path) & 0xFFFFFFFF,
                    st_mtime_ns=100, st_ctime_ns=100, st_size=10,
                )

        class CountingScandir:
            def __init__(self, total: int, factory):
                self.total = total
                self.factory = factory
                self.consumed = 0

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def __iter__(self):
                for idx in range(self.total):
                    self.consumed += 1
                    yield self.factory(idx)

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            store = st.Store(base / 'admin', base / 'anchor')
            store.init()
            ops_dir = store.ops
            ops_dir.mkdir(exist_ok=True)
            pod_dir = base / 'pod'
            obj_dir = pod_dir / 'objectives'
            repo_dir = obj_dir / f'{GITHUB_USER.lower()}--os'
            repo_dir.mkdir(parents=True)
            pub_path = base / 'om/om.json'
            mon_dir = base / 'monitor'
            mon_dir.mkdir()
            admin = types.SimpleNamespace(store=store, registered=('os',))
            real_scandir = os.scandir

            # 1. Non-recursive scan (cap 3 over 10,000 irrelevant dotfiles/entries) stops at 4 entries and marks truncated
            flat_counter = CountingScandir(
                10_000, lambda i: FakeDirEntry(f'.irrelevant-{i:05d}.tmp', str(ops_dir / f'.irrelevant-{i:05d}.tmp')),
            )
            with patch.object(os, 'scandir', side_effect=lambda p: flat_counter if pathlib.Path(p) == ops_dir else real_scandir(p)):
                _toks, inc = proj._scan_dir_tokens_checked(ops_dir, 'store:ops', max_entries=3)
            self.assertLessEqual(flat_counter.consumed, 4)
            self.assertIn('store:ops:truncated', inc)

            # 2. Recursive top-level (cap 3 repos over 10,000 irrelevant entries) stops at 4 entries
            top_counter = CountingScandir(
                10_000, lambda i: FakeDirEntry(f'noise-{i:05d}.txt', str(obj_dir / f'noise-{i:05d}.txt'), is_dir=False),
            )
            with patch.object(os, 'scandir', side_effect=lambda p: top_counter if pathlib.Path(p) == obj_dir else real_scandir(p)):
                _toks, inc_top = proj._scan_dir_tokens_checked(
                    obj_dir, 'pod-objectives', suffix='.jsonl', recursive=True, max_entries=2048, max_dirs=3,
                )
            self.assertLessEqual(top_counter.consumed, 4)
            self.assertIn('pod-objectives:repos-truncated', inc_top)

            # 3. Recursive child-level (cap 3 entries over 10,000 irrelevant files) stops at 4 entries
            child_counter = CountingScandir(
                10_000, lambda i: FakeDirEntry(f'noise-{i:05d}.log', str(repo_dir / f'noise-{i:05d}.log'), is_dir=False),
            )
            with patch.object(os, 'scandir', side_effect=lambda p: child_counter if pathlib.Path(p) == repo_dir else real_scandir(p)):
                _toks, inc_child = proj._scan_dir_tokens_checked(
                    obj_dir, 'pod-objectives', suffix='.jsonl', recursive=True, max_entries=3, max_dirs=128,
                )
            self.assertLessEqual(child_counter.consumed, 4)
            self.assertIn('pod-objectives:truncated', inc_child)

            # 4. Pod direct-files scan (cap 3 over 10,000 irrelevant dirs) stops at 4 entries and refuses unchanged
            direct_counter = CountingScandir(
                10_000, lambda i: FakeDirEntry(f'{i:05x}_legacy', str(pod_dir / f'{i:05x}_legacy'), is_dir=True),
            )
            with patch.object(os, 'scandir', side_effect=lambda p: direct_counter if pathlib.Path(p) == pod_dir else real_scandir(p)):
                _toks, _q, inc_direct = proj._input_fingerprint_parts(
                    store, pod_dir=pod_dir, monitor_dir=mon_dir, pod_config=base / 'pod.yaml',
                    orca_db=base / 'no-orca.db', roster_path=base / 'no-roster.json', pod_direct_max=3,
                )
            self.assertLessEqual(direct_counter.consumed, 4)
            self.assertIn('pod-dir:truncated', inc_direct)

            # Confirm incomplete scan refuses authoritative unchanged even after publish
            now = 1_790_000_000.0
            with patch.object(proj, 'POD_DIRECT_FILES_MAX', 3):
                c1 = CountingScandir(10_000, lambda i: FakeDirEntry(f'{i:05x}_d', str(pod_dir / f'{i:05x}_d'), is_dir=True))
                with patch.object(os, 'scandir', side_effect=lambda p: c1 if pathlib.Path(p) == pod_dir else real_scandir(p)):
                    res = proj.publish(
                        admin, publish_path=pub_path, state_dir=mon_dir, now=now,
                        builder=lambda *_a: {'text': 'ok', 'board': {'build': [{'stale': False}]}, 'now': {'build': [{'stale': False}]}, 'tabs': {}},
                        pod_dir=pod_dir, pod_config=base / 'pod.yaml', orca_db=base / 'no-orca.db',
                    )
                self.assertTrue(res['fingerprint'].startswith('incomplete:'))
                self.assertLessEqual(c1.consumed, 4)
                c2 = CountingScandir(10_000, lambda i: FakeDirEntry(f'{i:05x}_d', str(pod_dir / f'{i:05x}_d'), is_dir=True))
                with patch.object(os, 'scandir', side_effect=lambda p: c2 if pathlib.Path(p) == pod_dir else real_scandir(p)):
                    unchanged, _ = proj.fingerprint_check(
                        admin, publish_path=pub_path, state_dir=mon_dir, now=now + 5.0,
                        pod_dir=pod_dir, pod_config=base / 'pod.yaml', orca_db=base / 'no-orca.db',
                    )
                self.assertIsNone(unchanged)
                self.assertLessEqual(c2.consumed, 4)

            # 5. Resident ProjectionInputWatcher._sync_pod_objectives bounds 10,000 entries to cap 3 before sorting
            watch_counter = CountingScandir(
                10_000, lambda i: FakeDirEntry(f'repo-{i:05d}', str(obj_dir / f'repo-{i:05d}'), is_dir=(i % 2 == 0)),
            )
            watched_paths = []
            fake_watcher = types.SimpleNamespace(
                available=True,
                add_watch=lambda p, mask=0: watched_paths.append(pathlib.Path(p)),
                rm_watch=lambda p: None,
            )
            piw = wake.ProjectionInputWatcher(pod_dir=pod_dir, max_pod_repos=3)
            with patch.object(os, 'scandir', side_effect=lambda p: watch_counter if pathlib.Path(p) == obj_dir else real_scandir(p)):
                piw._sync_pod_objectives(fake_watcher)
            self.assertLessEqual(watch_counter.consumed, 4)
            self.assertTrue(piw._pod_objectives_truncated)

    def test_roster_metadata_token_rejects_oversize_invalid_rows_invalid_time_and_removed_db(self):
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            roster_path = base / 'roster.json'
            orca_db = base / 'orchestration.db'
            orca_db.write_bytes(b'db')

            # 1. Empty/invalid timestamps and invalid rows ([None, "broken", {}]) MUST NOT authorize skip
            for bad_doc in (
                {'v': 1, 'at': '', 'agents': []},
                {'v': 1, 'at': 'not-a-timestamp', 'agents': []},
                {'v': 1, 'at': '2026-11-27T00:00:00', 'agents': []},  # missing timezone
                {'v': 1, 'at': '2026-11-27T00:00:00Z', 'agents': [None, 'broken', {}]},
                {'v': 1, 'at': '2026-11-27T00:00:00Z', 'agents': [{'id': 'x', 'dispatch_id': ''}]},
                {'v': 1, 'at': '2026-11-27T00:00:00Z', 'agents': [{'id': 'builder:ctx_1', 'dispatch_id': 'ctx_1', 'state': 123}]},
            ):
                roster_path.write_text(json.dumps(bad_doc), encoding='utf-8')
                _tok, inc = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                self.assertEqual(inc, 'orca-roster:malformed', f'Expected malformed for {bad_doc!r}')

            # 2. Oversize roster file is rejected before buffering unbounded JSON
            roster_path.write_text('{"v":1,"at":"2026-11-27T00:00:00Z","agents":[]}' + (' ' * 512), encoding='utf-8')
            _tok, inc_over = wake.roster_metadata_token(roster_path, orca_db=orca_db, max_bytes=128)
            self.assertEqual(inc_over, 'orca-roster:oversize')

            # 3. Valid worker + service row requires companion DB identity when orca_db exists
            valid_doc = {
                'v': 1,
                'at': '2026-11-27T00:00:00Z',
                'agents': [
                    {'id': 'fixture-service', 'role': 'fixture-service', 'kind': 'service', 'dispatch_id': '', 'state': 'idle'},
                    {'id': 'builder:ctx_1', 'dispatch_id': 'ctx_1', 'state': 'working', 'model': 'gpt-6.2-sol'},
                ],
            }
            roster_path.write_text(json.dumps(valid_doc), encoding='utf-8')
            _tok_no_comp, inc_no_comp = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertEqual(inc_no_comp, 'orca-roster:state-missing')

            st_db = orca_db.stat()
            wake.write_roster_state(roster_path, status='ok', db_identity=[st_db.st_dev, st_db.st_ino])
            tok_ok, inc_ok = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertIsNone(inc_ok)
            self.assertTrue(tok_ok.startswith('orca-roster:v1:sha256:'))

            # 4. Companion unavailable state invalidates previously authoritative roster without changing roster.json
            before_bytes = roster_path.read_bytes()
            wake.write_roster_state(roster_path, status='unavailable')
            self.assertEqual(roster_path.read_bytes(), before_bytes)
            _tok_u, inc_u = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertEqual(inc_u, 'orca-roster:unavailable')

            # 5. Companion ok state with stale db_identity detects replaced DB
            wake.write_roster_state(roster_path, status='ok', db_identity=[st_db.st_dev, st_db.st_ino + 999999])
            _tok_r, inc_r = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertEqual(inc_r, 'orca-roster:db-replaced')

            # 6. Removed DB invalidates stale roster.json immediately
            wake.write_roster_state(roster_path, status='ok', db_identity=[st_db.st_dev, st_db.st_ino])
            orca_db.unlink()
            _tok_gone, inc_gone = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertEqual(inc_gone, 'orca-roster:unavailable')

    def test_publish_classifies_sleeping_work_with_1000_full_live_bindings_before_display_fitting(self):
        import om_admin_store as st
        import om_core as c
        from om_work import slow_inputs

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'release': '5.0.10'},
                                                  monitoring={'state': 'active'}))
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod-config.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            wt_root = root / 'worktrees'
            pub_path = root / 'om/om.json'
            now = 1_790_000_000.0
            admin = types.SimpleNamespace(store=store, registered=('os',))

            # Build 1,000 live work rows so ob._page_read() MUST trim work rows to fit REPLY_BYTES.
            # Binding #999 is placed at the tail (stage='idle' / high sort key) so display fitting omits it.
            work_1000 = []
            for idx in range(1000):
                wt_name = f'wt-{idx:04d}'
                work_1000.append({
                    'id': f'os#{1000 + idx}',
                    'repo': 'os',
                    'number': 1000 + idx,
                    'lane': 'now',
                    'title': f'Live work binding {idx:04d} ' + ('x' * 90),
                    'who': 'codex',
                    'activity': 'working' if idx < 900 else 'idle',
                    'stage': 'working' if idx < 900 else 'idle',
                    'status': 'Working' if idx < 900 else 'Idle',
                    'worktree': str(wt_root / 'os' / wt_name),
                    'branch': f'feat-{idx:04d}',
                    'updated_at': '2026-11-27T08:00:00+08:00',
                })
            om_status_doc = {
                'generated_at': now - 5.0,
                'text': 'OS status ok',
                'digest': 'ok',
                'board': {
                    'work': work_1000,
                    'agents': [],
                    'releases': [],
                    'release_rows': [],
                    'release_history': {'current': {}, 'notes': []},
                    'usage': {'providers': []},
                    'gaps': [],
                    'incomplete': [],
                },
            }
            (mon_dir / 'om-status.json').write_text(json.dumps(om_status_doc), encoding='utf-8')
            (mon_dir / 'om-status.txt').write_text('ok\n', encoding='utf-8')

            # Slow cache holds wt-0999 (bound by trimmed live row #999!) plus one true orphan wt-untracked.
            slow_cache = {
                'schema': slow_inputs.SCHEMA,
                'updated_at': now - 10.0,
                'sleeping_work': {
                    'status': 'ok',
                    'observed_at': now - 10.0,
                    'attempted_at': now - 10.0,
                    'error': None,
                    'last_failed_repos': [],
                    'repos': ['os'],
                    'summary': {
                        'total': 2, 'to_land': 0, 'orphans': 2, 'stale_base': 0, 'merged': 0, 'unknown': 0,
                        'complete': True, 'failed_repos': [],
                        'rows': [
                            {'repo': 'os', 'worktree': 'wt-0999', 'branch': 'feat-0999',
                             'ahead': 3, 'behind': 0, 'verdict': 'orphan'},
                            {'repo': 'os', 'worktree': 'wt-untracked', 'branch': 'feat-untracked',
                             'ahead': 1, 'behind': 0, 'verdict': 'orphan'},
                        ],
                    },
                },
            }

            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', wt_root),
                  patch.object(c, 'HOME', root),
                  patch.object(proj, '_read_usage_projection', return_value={'providers': [], 'gaps': []})):
                proj.publish(
                    admin, publish_path=pub_path, state_dir=mon_dir, now=now, force=True,
                    pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False, cached_inputs=slow_cache,
                )

            doc = proj.read_published(pub_path, now=now + 1.0)
            # Prove ob._page_read genuinely trimmed the 1,000 live rows and dropped binding #999 from display!
            displayed_ids = {r.get('id') for r in doc['board']['work']}
            self.assertLess(len(doc['board']['work']), 1000)
            self.assertNotIn('os#1999', displayed_ids)
            # Yet sleeping_work classified against ALL 1,000 live bindings BEFORE display fitting!
            sw = doc['sleeping_work']
            self.assertTrue(sw['complete'])
            self.assertEqual(sw['total'], 2)
            self.assertEqual(sw['to_land'], 1)
            self.assertEqual(sw['orphans'], 1)
            by_wt = {r['worktree']: r['verdict'] for r in sw['rows']}
            self.assertEqual(by_wt['wt-0999'], 'to_land')
            self.assertEqual(by_wt['wt-untracked'], 'orphan')
            self.assertEqual(doc['board']['build'][0]['sleeping_work']['to_land'], 1)
            self.assertEqual(doc['now']['build'][0]['sleeping_work']['to_land'], 1)

            # At true scan cap (partial=True), full scanned counts + partial marker are preserved alongside 1,000 bindings
            partial_cache = json.loads(json.dumps(slow_cache))
            partial_cache['sleeping_work']['status'] = 'partial'
            partial_cache['sleeping_work']['summary']['complete'] = False
            partial_cache['sleeping_work']['summary']['partial'] = True
            partial_cache['sleeping_work']['summary']['scan_cap'] = 2
            partial_cache['sleeping_work']['summary']['gap'] = 'Sleeping work: scan cap (2) exceeded; totals are partial'
            with (patch.object(c, 'DEV_ROOT', root / 'dev'),
                  patch.object(c, 'WORKTREES', wt_root),
                  patch.object(c, 'HOME', root),
                  patch.object(proj, '_read_usage_projection', return_value={'providers': [], 'gaps': []})):
                proj.publish(
                    admin, publish_path=pub_path, state_dir=mon_dir, now=now + 5.0, force=True,
                    pod_dir=pod_dir, pod_config=pod_cfg, refresh_status=False, cached_inputs=partial_cache,
                )
            doc_p = proj.read_published(pub_path, now=now + 6.0)
            sw_p = doc_p['sleeping_work']
            self.assertFalse(sw_p['complete'])
            self.assertTrue(sw_p['partial'])
            self.assertEqual(sw_p['to_land'], 1)
            self.assertEqual(sw_p['orphans'], 1)
            self.assertIn('scan cap (2) exceeded', sw_p['gap'])

    def test_malformed_regular_file_for_required_dirs_or_pod_root_invalidates_unchanged(self):
        import om_admin_store as st

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            # Remove optional admin subdirs & pod_dir completely -> absent optional MUST allow authoritative skip.
            for rel in ('roles', 'ops', 'owner-requests', 'requests', 'orca-resume'):
                p = store.root / rel
                if p.is_dir():
                    for ch in p.iterdir():
                        ch.unlink()
                    p.rmdir()
            pod_dir = root / 'pod'
            pod_cfg = root / 'pod.yaml'
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pub_path = root / 'om/om.json'
            orca_db = root / 'orca/orchestration.db'
            roster_path = root / 'om/roster.json'
            now = 1_790_000_000.0
            admin = types.SimpleNamespace(store=store, registered=('os',))

            builds = [0]

            def builder(_adm, _cache, _ts):
                builds[0] += 1
                return {'text': f'b{builds[0]}', 'board': {'build': [{}]}, 'now': {'build': [{}]}, 'tabs': {}}

            _nq, _q, inc_absent = proj._input_fingerprint_parts(
                store, pod_dir=pod_dir, monitor_dir=mon_dir, pod_config=pod_cfg,
                orca_db=orca_db, roster_path=roster_path, publish_path=pub_path,
            )
            self.assertEqual(inc_absent, [], 'absent optional dirs and pod root must remain authoritative')

            res1 = proj.publish(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now, builder=builder,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            )
            self.assertFalse(res1['skipped'])
            self.assertFalse(res1['fingerprint'].startswith('incomplete:'))
            self.assertIsNotNone(proj.check_unchanged(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now + 1.0,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            ))

            # Malformed existing regular file in place of each admin dir, Pod root, or Pod objectives dir.
            malformed_cases = [
                ('store:roles', store.root / 'roles'),
                ('store:ops', store.root / 'ops'),
                ('store:owner-requests', store.root / 'owner-requests'),
                ('store:requests', store.root / 'requests'),
                ('store:orca-resume', store.root / 'orca-resume'),
                ('pod-dir', pod_dir),
            ]
            for label, target in malformed_cases:
                with self.subTest(malformed=label):
                    target.write_text('not-a-dir', encoding='utf-8')
                    try:
                        _nq, _q, inc = proj._input_fingerprint_parts(
                            store, pod_dir=pod_dir, monitor_dir=mon_dir, pod_config=pod_cfg,
                            orca_db=orca_db, roster_path=roster_path, publish_path=pub_path,
                        )
                        self.assertIn(f'{label}:not-a-directory', inc)
                        fp = proj.input_fingerprint(
                            store, pod_dir=pod_dir, monitor_dir=mon_dir, pod_config=pod_cfg,
                            orca_db=orca_db, roster_path=roster_path, publish_path=pub_path,
                        )
                        self.assertTrue(fp.startswith('incomplete:'))
                        self.assertIsNone(proj.check_unchanged(
                            admin, publish_path=pub_path, state_dir=mon_dir, now=now + 2.0,
                            pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                        ))
                        before_builds = builds[0]
                        res_m = proj.publish(
                            admin, publish_path=pub_path, state_dir=mon_dir, now=now + 2.0, builder=builder,
                            pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                        )
                        self.assertFalse(res_m['skipped'])
                        self.assertTrue(res_m['fingerprint'].startswith('incomplete:'))
                        self.assertEqual(builds[0], before_builds + 1)
                    finally:
                        target.unlink()

            # Pod root is a valid dir, but pod/objectives is a regular file -> must also refuse skip.
            pod_dir.mkdir()
            (pod_dir / 'objectives').write_text('not-a-dir', encoding='utf-8')
            _nq, _q, inc_obj = proj._input_fingerprint_parts(
                store, pod_dir=pod_dir, monitor_dir=mon_dir, pod_config=pod_cfg,
                orca_db=orca_db, roster_path=roster_path, publish_path=pub_path,
            )
            self.assertIn('pod-objectives:not-a-directory', inc_obj)
            self.assertIsNone(proj.check_unchanged(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now + 3.0,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            ))

    def test_roster_token_includes_validated_orca_db_identity_for_atomic_replacement_same_rows(self):
        import os
        import om_admin_store as st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod.yaml'
            pub_path = root / 'om/om.json'
            roster_path = root / 'om/roster.json'
            roster_path.parent.mkdir(parents=True)
            orca_db = root / 'orca/orchestration.db'
            orca_db.parent.mkdir(parents=True)
            orca_db.write_bytes(b'db-gen-1')
            st1 = orca_db.stat()
            now = 1_790_000_000.0
            admin = types.SimpleNamespace(store=store, registered=('os',))

            agents = [{'id': 'worker:ctx_1', 'dispatch_id': 'ctx_1', 'state': 'working',
                       'model': 'gpt-6.1-terra', 'said': 'hello', 'said_at': '2026-11-27T08:00:00Z'}]
            roster_path.write_text(json.dumps({'v': 1, 'at': '2026-11-27T08:00:00Z', 'agents': agents}), encoding='utf-8')
            self.assertTrue(wake.write_roster_state(roster_path, status='ok', db_identity=[st1.st_dev, st1.st_ino]))

            tok1, inc1 = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertIsNone(inc1)
            self.assertIn(f':db:{st1.st_dev}:{st1.st_ino}', tok1)

            builds = [0]

            def builder(_adm, _cache, _ts):
                builds[0] += 1
                return {'text': f'b{builds[0]}', 'board': {'build': [{}]}, 'now': {'build': [{}]}, 'tabs': {}}

            proj.publish(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now, builder=builder,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            )
            self.assertEqual(builds[0], 1)

            # Message-only update (volatile said/said_at + in-place DB write, same inode) -> still skips!
            agents_msg = [dict(agents[0], said='new message', said_at='2026-11-27T08:01:00Z')]
            roster_path.write_text(json.dumps({'v': 1, 'at': '2026-11-27T08:01:00Z', 'agents': agents_msg}), encoding='utf-8')
            with orca_db.open('ab') as fh:
                fh.write(b'-wal-checkpoint')
            tok1_after, inc1_after = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertIsNone(inc1_after)
            self.assertEqual(tok1_after, tok1)
            self.assertIsNotNone(proj.check_unchanged(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now + 2.0,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            ))

            # Atomic DB replacement with EXACT SAME visible rows + companion updated immediately (no intermediate projection).
            tmp_db = root / 'orca/orchestration.new.db'
            tmp_db.write_bytes(b'db-gen-2')
            os.replace(tmp_db, orca_db)
            st2 = orca_db.stat()
            self.assertNotEqual((st1.st_dev, st1.st_ino), (st2.st_dev, st2.st_ino))
            self.assertTrue(wake.write_roster_state(roster_path, status='ok', db_identity=[st2.st_dev, st2.st_ino]))

            tok2, inc2 = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertIsNone(inc2)
            self.assertIn(f':db:{st2.st_dev}:{st2.st_ino}', tok2)
            self.assertNotEqual(tok2, tok1)
            self.assertIsNone(proj.check_unchanged(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now + 3.0,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            ), 'atomic DB replacement with same visible rows must force a new projection generation')

            # Publishing on DB2 establishes the new generation; subsequent identical check skips cleanly.
            proj.publish(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now + 3.0, builder=builder,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            )
            self.assertEqual(builds[0], 2)
            self.assertIsNotNone(proj.check_unchanged(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now + 4.0,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            ))

            # Malformed db_identity in companion state or non-regular DB path -> non-authoritative.
            wake.roster_state_path(roster_path).write_text(
                json.dumps({'v': 1, 'status': 'ok', 'at': '2026-11-27T08:02:00Z', 'db_identity': 'bad'}),
                encoding='utf-8',
            )
            _tok_bad, inc_bad = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertEqual(inc_bad, 'orca-roster:unavailable')

    def test_sleeping_work_transient_for_each_ref_failure_marks_stale_retains_good_rows_and_recovers(self):
        from om_work import slow_inputs

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            dev_root = root / 'dev'
            wt_root = root / 'worktrees'
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            repo = dev_root / 'demo'
            wt_merged = wt_root / 'demo' / 'wt-merged'
            wt_ahead = wt_root / 'demo' / 'wt-ahead'
            wt_detached = wt_root / 'demo' / 'wt-detached'
            repo.mkdir(parents=True)
            wt_merged.parent.mkdir(parents=True)
            git_env = {
                'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
                'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
                'HOME': str(root), 'PATH': '/usr/bin:/bin',
            }
            subprocess.check_call(['git', 'init', '-b', 'main', str(repo)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            (repo / 'README.md').write_text('base\n', encoding='utf-8')
            subprocess.check_call(['git', '-C', str(repo), 'add', 'README.md'], env=git_env)
            subprocess.check_call(['git', '-C', str(repo), 'commit', '-m', 'init'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            subprocess.check_call(['git', '-C', str(repo), 'worktree', 'add', '-b', 'feat-merged', str(wt_merged)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            subprocess.check_call(['git', '-C', str(repo), 'worktree', 'add', '-b', 'feat-ahead', str(wt_ahead)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            (wt_ahead / 'work.txt').write_text('delta\n', encoding='utf-8')
            subprocess.check_call(['git', '-C', str(wt_ahead), 'add', 'work.txt'], env=git_env)
            subprocess.check_call(['git', '-C', str(wt_ahead), 'commit', '-m', 'ahead'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)
            subprocess.check_call(['git', '-C', str(repo), 'worktree', 'add', '--detach', str(wt_detached)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env)

            t0 = 1_790_000_000.0
            real_check_output = subprocess.check_output

            # 1. Initial healthy slow refresh captures good rows and t0 timestamp.
            good = slow_inputs._refresh_sleeping_source(
                ['demo'], {}, t0, dev_root=dev_root, worktrees_root=wt_root,
            )
            self.assertEqual(good['status'], 'ok')
            self.assertEqual(good['observed_at'], t0)
            self.assertIsNone(good['error'])
            self.assertTrue(good['summary']['complete'])
            self.assertEqual(good['summary']['merged'], 1)
            self.assertEqual(good['summary']['orphans'], 1)
            self.assertEqual(good['summary']['unknown'], 1)

            # 2. Transient git for-each-ref timeout at t1: summary is incomplete, slow cache turns stale,
            #    retains last good rows and original t0 age (no fresh success stamp!).
            t1 = t0 + slow_inputs.SLEEPING_REFRESH_S + 100.0

            def timeout_for_each_ref(cmd, *args, **kwargs):
                if 'for-each-ref' in cmd:
                    raise subprocess.TimeoutExpired(cmd, 3)
                return real_check_output(cmd, *args, **kwargs)

            with patch.object(subprocess, 'check_output', side_effect=timeout_for_each_ref):
                direct_fail = proj.sleeping_work_summary(['demo'], dev_root=dev_root, worktrees_root=wt_root)
                self.assertFalse(direct_fail['complete'])
                self.assertEqual(direct_fail['failed_repos'], ['demo'])
                self.assertEqual(direct_fail['merged'], 0)

                stale_entry = slow_inputs._refresh_sleeping_source(
                    ['demo'], good, t1, dev_root=dev_root, worktrees_root=wt_root,
                )
                cold_fail_entry = slow_inputs._refresh_sleeping_source(
                    ['demo'], {}, t1, dev_root=dev_root, worktrees_root=wt_root,
                )

            self.assertEqual(stale_entry['status'], 'stale')
            self.assertEqual(stale_entry['observed_at'], t0, 'must retain original observation age')
            self.assertEqual(stale_entry['attempted_at'], t1)
            self.assertEqual(stale_entry['error'], 'incomplete')
            self.assertEqual(stale_entry['last_failed_repos'], ['demo'])
            self.assertEqual(stale_entry['summary'], good['summary'])

            hot_stale = slow_inputs.sleeping_work_for(
                {'sleeping_work': stale_entry}, ['demo'], t1 + 5.0, worktrees_root=wt_root,
            )
            self.assertTrue(hot_stale['stale'])
            self.assertEqual(hot_stale['observed_at'], t0)
            self.assertEqual(hot_stale['merged'], 1)
            self.assertEqual(hot_stale['orphans'], 1)
            self.assertIn('demo', hot_stale['gap'])

            # Cold cache with transient for-each-ref failure is unavailable/incomplete, never stamped ok.
            self.assertEqual(cold_fail_entry['status'], 'unavailable')
            self.assertIsNone(cold_fail_entry['observed_at'])
            self.assertFalse(cold_fail_entry['summary']['complete'])
            self.assertEqual(cold_fail_entry['last_failed_repos'], ['demo'])

            # 3. Recovery at t2 (< SLEEPING_REFRESH_S after t1): error entry is due immediately and recovers to ok.
            t2 = t1 + 30.0
            self.assertTrue(slow_inputs._is_due(stale_entry, t2, slow_inputs.SLEEPING_REFRESH_S, has_value=True))
            recovered = slow_inputs._refresh_sleeping_source(
                ['demo'], stale_entry, t2, dev_root=dev_root, worktrees_root=wt_root,
            )
            self.assertEqual(recovered['status'], 'ok')
            self.assertEqual(recovered['observed_at'], t2)
            self.assertIsNone(recovered['error'])
            self.assertEqual(recovered['last_failed_repos'], [])
            hot_rec = slow_inputs.sleeping_work_for(
                {'sleeping_work': recovered}, ['demo'], t2 + 5.0, worktrees_root=wt_root,
            )
            self.assertFalse(hot_rec.get('stale', False))
            self.assertTrue(hot_rec['complete'])
            self.assertEqual(hot_rec['observed_at'], t2)
            self.assertNotIn('gap', hot_rec)

            # 4. Genuine per-row unknown Git facts (successful for-each-ref with missing/unparseable branch + detached)
            #    remain complete=True and representable without false failure!
            def partial_ref_output(cmd, *args, **kwargs):
                if 'for-each-ref' in cmd:
                    return 'refs/heads/feat-merged\t0 0\nrefs/heads/feat-ahead\tbad-format\n'
                return real_check_output(cmd, *args, **kwargs)

            with patch.object(subprocess, 'check_output', side_effect=partial_ref_output):
                gen_unk = slow_inputs._refresh_sleeping_source(
                    ['demo'], recovered, t2 + 60.0, dev_root=dev_root, worktrees_root=wt_root,
                )
            self.assertEqual(gen_unk['status'], 'ok')
            self.assertTrue(gen_unk['summary']['complete'])
            self.assertEqual(gen_unk['summary']['failed_repos'], [])
            by_wt = {r['worktree']: r for r in gen_unk['summary']['rows']}
            self.assertEqual(by_wt['wt-ahead']['verdict'], 'unknown')
            self.assertEqual(by_wt['wt-detached']['verdict'], 'detached')
            self.assertEqual(by_wt['wt-merged']['verdict'], 'merged')

    def test_missing_companion_identity_is_incomplete_and_cannot_reuse_complete_fingerprint(self):
        import types
        import om_admin_store as st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod.yaml'
            pub_path = root / 'om/om.json'
            roster_path = root / 'om/roster.json'
            roster_path.parent.mkdir(parents=True)
            orca_db = root / 'orca/orchestration.db'
            orca_db.parent.mkdir(parents=True)
            orca_db.write_bytes(b'db-1')
            st1 = orca_db.stat()
            now = 1_790_000_000.0
            admin = types.SimpleNamespace(store=store, registered=('os',))

            agents = [{'id': 'worker:ctx_1', 'dispatch_id': 'ctx_1', 'state': 'working', 'model': 'gpt-6.2-sol'}]
            roster_path.write_text(json.dumps({'v': 1, 'at': '2026-11-27T08:00:00Z', 'agents': agents}), encoding='utf-8')
            self.assertTrue(wake.write_roster_state(roster_path, status='ok', db_identity=[st1.st_dev, st1.st_ino]))

            tok_complete, inc_complete = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertIsNone(inc_complete)
            self.assertTrue(tok_complete.startswith('orca-roster:v1:'))

            builds = [0]

            def builder(_adm, _cache, _ts):
                builds[0] += 1
                return {'text': f'b{builds[0]}', 'board': {'build': [{}]}, 'now': {'build': [{}]}, 'tabs': {}}

            r1 = proj.publish(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now, builder=builder,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            )
            self.assertTrue(r1['fingerprint'].startswith('sha256:'))
            self.assertEqual(builds[0], 1)

            # Deleting ONLY the companion state file (e.g. during a failed companion restore) MUST NOT reuse
            # the complete token or allow skip while orca_db is present.
            state_path = wake.roster_state_path(roster_path)
            state_path.unlink()
            tok_missing, inc_missing = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertEqual(inc_missing, 'orca-roster:state-missing')
            self.assertNotEqual(tok_missing, tok_complete)

            unchanged, parts = proj.fingerprint_check(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now + 2.0,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            )
            self.assertIsNone(unchanged)
            self.assertIn('orca-roster:state-missing', parts[2])

            r2 = proj.publish(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now + 2.0, builder=builder,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            )
            self.assertFalse(r2['skipped'])
            self.assertTrue(r2['fingerprint'].startswith('incomplete:'))
            self.assertEqual(builds[0], 2)

            # Still cannot skip on subsequent check while companion publication remains failed/absent.
            r3 = proj.publish(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now + 4.0, builder=builder,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            )
            self.assertFalse(r3['skipped'])
            self.assertEqual(builds[0], 3)

            # Companion present with status='ok' but omitted db_identity is also incomplete when orca_db exists.
            self.assertTrue(wake.write_roster_state(roster_path, status='ok', db_identity=None))
            _tok_noid, inc_noid = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertEqual(inc_noid, 'orca-roster:unavailable')

            # Restoring verified companion identity restores authoritative fingerprint and skip.
            self.assertTrue(wake.write_roster_state(roster_path, status='ok', db_identity=[st1.st_dev, st1.st_ino]))
            r4 = proj.publish(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now + 6.0, builder=builder,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            )
            self.assertTrue(r4['fingerprint'].startswith('sha256:'))
            r5 = proj.publish(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now + 8.0, builder=builder,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            )
            self.assertTrue(r5['skipped'])

    def test_roster_metadata_rejects_actual_fifo_and_non_regular_without_blocking(self):
        import os
        import time
        from om_work import live_feed as comms
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            orca_db = root / 'orchestration.db'
            orca_db.write_bytes(b'db')
            st_db = orca_db.stat()
            roster_path = root / 'roster.json'
            state_path = wake.roster_state_path(roster_path)
            valid_roster = json.dumps({'v': 1, 'at': '2026-11-27T08:00:00Z', 'agents': []})

            # 1. Actual POSIX FIFO at companion state path (no writer) returns promptly without blocking.
            roster_path.write_text(valid_roster, encoding='utf-8')
            os.mkfifo(state_path)
            t0 = time.monotonic()
            tok_fifo_state, inc_fifo_state = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            elapsed_state = time.monotonic() - t0
            self.assertLess(elapsed_state, 0.2, f'FIFO at companion path blocked for {elapsed_state:.3f}s')
            self.assertEqual(tok_fifo_state, 'orca-roster:state-malformed')
            self.assertEqual(inc_fifo_state, 'orca-roster:unavailable')
            state_path.unlink()

            # 2. Actual POSIX FIFO at roster.json path (no writer) returns promptly without blocking.
            self.assertTrue(wake.write_roster_state(roster_path, status='ok', db_identity=[st_db.st_dev, st_db.st_ino]))
            roster_path.unlink()
            os.mkfifo(roster_path)
            t1 = time.monotonic()
            tok_fifo_roster, inc_fifo_roster = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            elapsed_roster = time.monotonic() - t1
            self.assertLess(elapsed_roster, 0.2, f'FIFO at roster path blocked for {elapsed_roster:.3f}s')
            self.assertEqual(tok_fifo_roster, 'orca-roster:malformed')
            self.assertEqual(inc_fifo_roster, 'orca-roster:malformed')
            t2 = time.monotonic()
            self.assertIsNone(comms.read_roster(roster_path))
            self.assertLess(time.monotonic() - t2, 0.2)
            roster_path.unlink()

            # 3. Directory at either path is rejected as non-regular.
            roster_path.mkdir()
            _tok_dir, inc_dir = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertEqual(inc_dir, 'orca-roster:malformed')

    def test_roster_metadata_token_detects_db_replacement_immediately_before_consuming_roster(self):
        import os
        import types
        import om_admin_store as st
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod.yaml'
            pub_path = root / 'om/om.json'
            roster_path = root / 'om/roster.json'
            roster_path.parent.mkdir(parents=True)
            orca_db = root / 'orca/orchestration.db'
            orca_db.parent.mkdir(parents=True)
            orca_db.write_bytes(b'db-gen-1')
            st1 = orca_db.stat()
            # The test isolates consumer replacement DETECTION from filesystem inode reuse: in production
            # run_comms_daemon keeps one read-only descriptor open on the DB while it trusts its companion,
            # preventing inode reuse across replacements (see the daemon replacement test below). Hold a
            # descriptor on each synthetic DB generation here so replacements deterministically get a new inode.
            held = []

            def hold_current_db():
                fh = open(orca_db, 'rb')
                held.append(fh)
                self.addCleanup(fh.close)

            hold_current_db()
            now = 1_790_000_000.0
            admin = types.SimpleNamespace(store=store, registered=('os',))

            agents = [{'id': 'worker:ctx_1', 'dispatch_id': 'ctx_1', 'state': 'working',
                       'model': 'gpt-6.1-terra', 'said': 'hello', 'said_at': '2026-11-27T08:00:00Z'}]
            roster_path.write_text(json.dumps({'v': 1, 'at': '2026-11-27T08:00:00Z', 'agents': agents}), encoding='utf-8')
            self.assertTrue(wake.write_roster_state(roster_path, status='ok', db_identity=[st1.st_dev, st1.st_ino]))

            builds = [0]

            def builder(_adm, _cache, _ts):
                builds[0] += 1
                return {'text': f'b{builds[0]}', 'board': {'build': [{}]}, 'now': {'build': [{}]}, 'tabs': {}}

            r1 = proj.publish(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now, builder=builder,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            )
            self.assertTrue(r1['fingerprint'].startswith('sha256:'))
            self.assertEqual(builds[0], 1)
            self.assertIsNotNone(proj.check_unchanged(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now + 1.0,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            ))

            # 1. Real atomic DB replacement immediately BEFORE consuming roster.json (after companion + initial DB
            #    stat already passed for DB1): must be incomplete and MUST NOT skip.
            tmp_db2 = root / 'orca/orchestration.gen2.db'
            tmp_db2.write_bytes(b'db-gen-2')
            real_read_bounded = wake._read_bounded_bytes
            swapped = [False]

            def replace_right_before_roster_read(path, max_bytes):
                if pathlib.Path(path) == roster_path and not swapped[0]:
                    swapped[0] = True
                    hold_current_db()
                    os.replace(tmp_db2, orca_db)
                return real_read_bounded(path, max_bytes)

            with patch.object(wake, '_read_bounded_bytes', side_effect=replace_right_before_roster_read):
                tok_raced, inc_raced = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertTrue(swapped[0])
            self.assertEqual(tok_raced, 'orca-roster:db-replaced')
            self.assertEqual(inc_raced, 'orca-roster:db-replaced')

            # Reset to DB1 and exercise the exact same interleaving through fingerprint_check() and publish().
            tmp_db1b = root / 'orca/orchestration.gen1b.db'
            tmp_db1b.write_bytes(b'db-gen-1b')
            hold_current_db()
            os.replace(tmp_db1b, orca_db)
            st1b = orca_db.stat()
            self.assertTrue(wake.write_roster_state(roster_path, status='ok', db_identity=[st1b.st_dev, st1b.st_ino]))
            r2 = proj.publish(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now + 2.0, builder=builder,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            )
            self.assertTrue(r2['fingerprint'].startswith('sha256:'))
            self.assertEqual(builds[0], 2)
            self.assertNotEqual(st1b.st_ino, st1.st_ino, 'a held descriptor must make the replacement a new inode')

            tmp_db3 = root / 'orca/orchestration.gen3.db'
            tmp_db3.write_bytes(b'db-gen-3')
            swapped_pub = [False]

            def replace_before_publish_roster_read(path, max_bytes):
                if pathlib.Path(path) == roster_path and not swapped_pub[0]:
                    swapped_pub[0] = True
                    hold_current_db()
                    os.replace(tmp_db3, orca_db)
                return real_read_bounded(path, max_bytes)

            with patch.object(wake, '_read_bounded_bytes', side_effect=replace_before_publish_roster_read):
                r3 = proj.publish(
                    admin, publish_path=pub_path, state_dir=mon_dir, now=now + 3.0, builder=builder,
                    pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                )
            self.assertTrue(swapped_pub[0])
            self.assertFalse(r3['skipped'], 'DB replacement immediately before roster read must not skip')
            self.assertTrue(r3['fingerprint'].startswith('incomplete:'))
            self.assertEqual(builds[0], 3)

            # 2. Companion transitioning to unavailable or a new DB generation during roster read (even if orca_db
            #    is rolled back to the original inode!) must also be incomplete and must not skip.
            st3 = orca_db.stat()
            self.assertTrue(wake.write_roster_state(roster_path, status='ok', db_identity=[st3.st_dev, st3.st_ino]))
            r4 = proj.publish(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now + 4.0, builder=builder,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            )
            self.assertTrue(r4['fingerprint'].startswith('sha256:'))
            self.assertEqual(builds[0], 4)

            flipped_comp = [False]

            def flip_companion_before_roster_read(path, max_bytes):
                if pathlib.Path(path) == roster_path and not flipped_comp[0]:
                    flipped_comp[0] = True
                    wake.write_roster_state(roster_path, status='unavailable')
                return real_read_bounded(path, max_bytes)

            with patch.object(wake, '_read_bounded_bytes', side_effect=flip_companion_before_roster_read):
                unchanged_flip, parts_flip = proj.fingerprint_check(
                    admin, publish_path=pub_path, state_dir=mon_dir, now=now + 5.0,
                    pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                )
            self.assertTrue(flipped_comp[0])
            self.assertIsNone(unchanged_flip)
            self.assertIn('orca-roster:unavailable', parts_flip[2])

    def test_daemon_db_pin_prevents_ext4_inode_reuse_and_rejects_stale_roster_projection(self):
        """Regression (#590 item 33d): the roster DB identity stays `(st_dev, st_ino)`. Widening the identity to
        size/mtime/ctime is not a fix because a WAL checkpoint that writes pages back to the main DB changes
        mtime/ctime (while a repeated no-write PASSIVE checkpoint changes none), causing false `db-replaced` and
        retry storms. Instead, `run_comms_daemon` pins the DB with a read-only descriptor (one in steady state,
        two briefly across a swap until the companion supersedes the old inode): unlink + staged create + rename
        therefore allocates a new inode on real filesystems (ext4) and the consumer rejects the old roster as
        `orca-roster:db-replaced` / incomplete.

        Residual crash limit: graceful shutdown writes an `unavailable` companion before releasing the pin, but
        after a crash or `SIGKILL` the companion still names the last inode and an offline replacement that
        reuses it while the daemon is down is not detectable until the daemon restarts.
        """
        import asyncio
        from om_work import live_feed as comms
        from om_work import wake

        async def _wait_for(pred, timeout: float = 3.0) -> bool:
            deadline = asyncio.get_running_loop().time() + timeout
            while asyncio.get_running_loop().time() < deadline:
                if pred():
                    return True
                await asyncio.sleep(0.015)
            return bool(pred())

        with support.real_fs_tempdir() as root:
            ws = support.init_om_workspace(root, release='5.0.27')
            store, mon_dir, pod_dir, pod_cfg = ws.store, ws.mon_dir, ws.pod_dir, ws.pod_cfg
            pub_path, comms_path, roster_path = ws.pub_path, ws.comms_path, ws.roster_path
            state_path, wake_path, orca_db, admin = ws.state_path, ws.wake_path, ws.db_path, ws.admin
            support.make_om_wal_db(orca_db, 'ctx_old', 'gpt-6.1-terra')
            st1 = orca_db.stat()

            now = 1_790_000_000.0
            builds = [0]

            def builder(_adm, _cache, _ts):
                builds[0] += 1
                return {'text': f'b{builds[0]}', 'board': {'build': [{}]}, 'now': {'build': [{}]}, 'tabs': {}}

            async def exercise():
                stop = asyncio.Event()
                task = asyncio.create_task(comms.run_comms_daemon(
                    comms_path=comms_path, roster_path=roster_path, orca_db_path=orca_db,
                    admin_dir=store.root, wake_path=wake_path, debounce_s=0.02,
                    safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [],
                ))
                try:
                    self.assertTrue(await _wait_for(
                        lambda: roster_path.exists() and state_path.exists()
                        and json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'ok',
                    ))
                    self.assertEqual(
                        json.loads(state_path.read_text(encoding='utf-8')).get('db_identity'),
                        [st1.st_dev, st1.st_ino],
                    )
                    r1 = proj.publish(
                        admin, publish_path=pub_path, state_dir=mon_dir, now=now, builder=builder,
                        pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                    )
                    self.assertTrue(r1['fingerprint'].startswith('sha256:'))
                    self.assertEqual(builds[0], 1)

                    # Real replacement interleaving while daemon holds DB A (before daemon reacts on event loop):
                    # unlink A, create staged WAL DB B in same dir, rename into place.
                    id2 = support.replace_om_db(
                        orca_db, 'ctx_new', 'gpt-6.2-sol', staged_name='orchestration.gen2.db', wal=True,
                    )
                    self.assertNotEqual(id2, (st1.st_dev, st1.st_ino),
                                        'held daemon descriptor must prevent freed inode reuse')

                    # Consumer immediately rejects old roster (never authoritative v1) and projection rebuilds.
                    token, incomplete = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                    self.assertEqual(token, 'orca-roster:db-replaced')
                    self.assertEqual(incomplete, 'orca-roster:db-replaced')
                    unchanged, parts = proj.fingerprint_check(
                        admin, publish_path=pub_path, state_dir=mon_dir, now=now + 1.0,
                        pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                    )
                    self.assertIsNone(unchanged)
                    self.assertIn('orca-roster:db-replaced', parts[2])
                    r2 = proj.publish(
                        admin, publish_path=pub_path, state_dir=mon_dir, now=now + 2.0, builder=builder,
                        pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                    )
                    self.assertFalse(r2['skipped'])
                    self.assertTrue(r2['fingerprint'].startswith('incomplete:'))
                    self.assertEqual(builds[0], 2)

                    # Once daemon observes DB B, it reopens its pin on B, publishes ctx_new, and token recovers.
                    self.assertTrue(await _wait_for(
                        lambda: (comms.read_roster(roster_path) or {}).get('agents', [{}])[0].get('dispatch_id') == 'ctx_new'
                        and json.loads(state_path.read_text(encoding='utf-8')).get('db_identity') == list(id2),
                    ))
                    tok_ok, inc_ok = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                    self.assertTrue(tok_ok.startswith('orca-roster:v1:'))
                    self.assertIsNone(inc_ok)
                    r3 = proj.publish(
                        admin, publish_path=pub_path, state_dir=mon_dir, now=now + 3.0, builder=builder,
                        pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                    )
                    self.assertTrue(r3['fingerprint'].startswith('sha256:'))
                    self.assertEqual(builds[0], 3)
                finally:
                    stop.set()
                    await task

            asyncio.run(exercise())

    def test_request_wake_and_roster_state_use_descriptor_fchown_fchmod_and_clean_temp_files(self):
        import os
        import stat
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            wake_dir = root / 'om'
            refresh_dir = root / 'om-refresh'
            wake_path = wake_dir / 'wake.pending'
            refresh_path = refresh_dir / 'refresh.req'
            roster_path = wake_dir / 'roster.json'

            real_fchown = os.fchown
            real_fchmod = os.fchmod
            fchown_calls: list[tuple[int, int, int, bool, bool]] = []
            fchmod_calls: list[tuple[int, int, bool, bool]] = []

            def spy_fchown(fd, uid, gid):
                info = os.fstat(fd)
                fchown_calls.append((fd, uid, gid, stat.S_ISREG(info.st_mode), stat.S_ISDIR(info.st_mode)))
                # Skip real root chown in unprivileged test process; verify descriptor was open & valid.
                if os.geteuid() == 0:
                    real_fchown(fd, uid, gid)

            def spy_fchmod(fd, mode):
                info = os.fstat(fd)
                fchmod_calls.append((fd, mode, stat.S_ISREG(info.st_mode), stat.S_ISDIR(info.st_mode)))
                return real_fchmod(fd, mode)

            def forbid_path_call(*args, **kwargs):
                raise AssertionError(f'path-based chown/chmod must not be used: {args!r} {kwargs!r}')

            with (patch.object(wake, 'WAKE_DIR', wake_dir),
                  patch.object(wake, 'REFRESH_REQUEST_DIR', refresh_dir),
                  patch.object(wake, '_owner_gid', return_value=os.getgid()),
                  patch.object(wake.os, 'chown', side_effect=forbid_path_call),
                  patch.object(wake.os, 'chmod', side_effect=forbid_path_call),
                  patch.object(wake.os, 'fchown', side_effect=spy_fchown),
                  patch.object(wake.os, 'fchmod', side_effect=spy_fchmod)):
                self.assertTrue(wake.request_wake(wake_path, reason='worker-start', mode=0o640))
                self.assertTrue(wake_path.is_file())
                self.assertIn('worker-start', wake_path.read_text(encoding='utf-8'))
                self.assertEqual(stat.S_IMODE(wake_path.stat().st_mode), 0o640)
                self.assertEqual([p.name for p in wake_dir.iterdir()], ['wake.pending'])

                self.assertTrue(wake.request_wake(refresh_path, reason='fresh', mode=0o660))
                self.assertTrue(refresh_path.is_file())
                self.assertIn('fresh', refresh_path.read_text(encoding='utf-8'))
                self.assertEqual(stat.S_IMODE(refresh_path.stat().st_mode), 0o660)
                self.assertEqual([p.name for p in refresh_dir.iterdir()], ['refresh.req'])

                self.assertTrue(wake.write_roster_state(
                    roster_path, status='ok', db_identity=[1, 2], metadata_status='ok',
                ))
                self.assertTrue(wake.roster_state_path(roster_path).is_file())
                self.assertEqual(sorted(p.name for p in wake_dir.iterdir()), ['roster-state.json', 'wake.pending'])

                # Verify fchown and fchmod acted on verified open regular-file descriptors for both files.
                reg_fchown = [c for c in fchown_calls if c[3]]
                reg_fchmod = [c for c in fchmod_calls if c[2]]
                self.assertGreaterEqual(len(reg_fchown), 3)
                self.assertTrue(any(c[1] == 0o640 for c in reg_fchmod))
                self.assertTrue(any(c[1] == 0o660 for c in reg_fchmod))

                # Failure during fchmod or os.replace must return False and clean up temp files.
                with patch.object(wake.os, 'fchmod', side_effect=OSError('EPERM')):
                    self.assertFalse(wake.request_wake(refresh_path, reason='fail-fchmod', mode=0o660))
                self.assertEqual([p.name for p in refresh_dir.iterdir()], ['refresh.req'])

                with patch.object(wake.os, 'replace', side_effect=OSError('EXDEV')):
                    self.assertFalse(wake.request_wake(refresh_path, reason='fail-replace', mode=0o660))
                self.assertEqual([p.name for p in refresh_dir.iterdir()], ['refresh.req'])

            # Normal atomic wake + cleanup with real temp files without mocks.
            plain_wake = root / 'plain/wake.pending'
            self.assertTrue(wake.request_wake(plain_wake, reason='atomic-check', mode=0o640))
            self.assertTrue(plain_wake.is_file())
            self.assertTrue(wake.clear_pending(plain_wake))
            self.assertFalse(plain_wake.exists())
            self.assertFalse(wake.clear_pending(plain_wake))

    def test_65_live_dispatches_authoritative_skip_rebuild_on_worker65_change_and_fail_closed(self):
        import asyncio
        import sqlite3
        import types
        from om_work import live_feed as comms
        from om_work import wake

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            ws = support.init_om_workspace(root, release='5.0.23')
            store, mon_dir, pod_dir, pod_cfg = ws.store, ws.mon_dir, ws.pod_dir, ws.pod_cfg
            pub_path, comms_path, roster_path = ws.pub_path, ws.comms_path, ws.roster_path
            state_path, wake_path, orca_db = ws.state_path, ws.wake_path, ws.db_path

            conn = sqlite3.connect(orca_db)
            conn.execute('PRAGMA journal_mode=WAL')
            support.init_om_test_db(conn, dock_facts=True, dock_revision=True)
            conn.executescript("""
                INSERT INTO runs VALUES ('run_a4', 'Scale 65', 'term_coord');
                INSERT INTO worker_dock_revision VALUES (1, 1);
                CREATE TRIGGER tr_a4_upd AFTER UPDATE ON worker_dock_facts BEGIN
                    UPDATE worker_dock_revision SET revision = revision + 1 WHERE id = 1;
                END;
            """)
            for i in range(1, 66):
                cid = f'ctx_{i:03d}'
                tid = f'task_{i:03d}'
                wh = f'term_w{i:03d}'
                ts = f'2026-11-27 00:{i // 60:02d}:{i % 60:02d}'
                conn.execute("INSERT INTO tasks VALUES (?, 'run_a4', NULL, NULL, ?, NULL, 'spec', 'dispatched')",
                             (tid, f'build · w{i}'))
                conn.execute("INSERT INTO dispatch_contexts VALUES (?, 'run_a4', ?, ?, 'term_coord', 'dispatched', ?)",
                             (cid, tid, wh, ts))
                conn.execute("INSERT INTO worker_dispatches VALUES (?, 'ready', ?, '{\"agent\":\"codex\"}', ?, ?)",
                             (cid, wh, ts, ts))
                conn.execute("INSERT INTO worker_dock_facts VALUES (?, 'working', 'gpt-6.1-terra', NULL, 1790000000)",
                             (cid,))
            conn.commit()

            admin = types.SimpleNamespace(store=store, registered=('os',))
            now = [1_790_000_000.0]
            builds = [0]

            def builder(_adm, _cache, _ts):
                builds[0] += 1
                return {'text': f'b{builds[0]}', 'board': {'build': [{}]}, 'now': {'build': [{}]}, 'tabs': {}}

            async def wait_for(pred, timeout=2.5):
                import time
                end = time.monotonic() + timeout
                while time.monotonic() < end:
                    if pred():
                        return True
                    await asyncio.sleep(0.02)
                return pred()

            async def exercise():
                stop = asyncio.Event()
                task = asyncio.create_task(comms.run_comms_daemon(
                    comms_path=comms_path, roster_path=roster_path, orca_db_path=orca_db,
                    admin_dir=store.root, wake_path=wake_path, debounce_s=0.015,
                    safety_tick_s=30.0, stop_event=stop, role_loader=lambda: [],
                ))
                try:
                    self.assertTrue(await wait_for(
                        lambda: roster_path.exists() and state_path.exists()
                        and json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'ok'
                        and isinstance(json.loads(state_path.read_text(encoding='utf-8')).get('metadata_token'), str),
                    ))
                    self.assertEqual(len(comms.read_roster(roster_path)['agents']), wake.ROSTER_MAX)
                    tok1, inc1 = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                    self.assertIsNone(inc1)
                    self.assertTrue(tok1.startswith('orca-roster:v1:'))

                    # 1. First publish produces an authoritative sha256 fingerprint; unchanged second publish SKIPS.
                    r1 = proj.publish(
                        admin, publish_path=pub_path, state_dir=mon_dir, now=now[0], builder=builder,
                        pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                    )
                    self.assertTrue(r1['fingerprint'].startswith('sha256:'))
                    self.assertEqual(builds[0], 1)

                    now[0] += 3.0
                    r_skip = proj.publish(
                        admin, publish_path=pub_path, state_dir=mon_dir, now=now[0], builder=builder,
                        pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                    )
                    self.assertTrue(r_skip['skipped'])
                    self.assertEqual(builds[0], 1)

                    # 2. Genuine metadata change on worker #65 (beyond visible 64-row cap) MUST rebuild, then skip again!
                    wake.clear_pending(wake_path)
                    conn.execute("UPDATE worker_dock_facts SET model = 'gpt-6.2-sol', changed_at = 1790000500 WHERE dispatch_id = 'ctx_065'")
                    conn.commit()
                    self.assertTrue(await wait_for(
                        lambda: wake.roster_metadata_token(roster_path, orca_db=orca_db)[0] != tok1,
                    ))
                    tok2, inc2 = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                    self.assertIsNone(inc2)
                    self.assertNotEqual(tok2, tok1)

                    now[0] += 3.0
                    r2 = proj.publish(
                        admin, publish_path=pub_path, state_dir=mon_dir, now=now[0], builder=builder,
                        pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                    )
                    self.assertFalse(r2['skipped'])
                    self.assertTrue(r2['fingerprint'].startswith('sha256:'))
                    self.assertNotEqual(r2['fingerprint'], r1['fingerprint'])
                    self.assertEqual(builds[0], 2)

                    now[0] += 3.0
                    r2_skip = proj.publish(
                        admin, publish_path=pub_path, state_dir=mon_dir, now=now[0], builder=builder,
                        pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                    )
                    self.assertTrue(r2_skip['skipped'])
                    self.assertEqual(builds[0], 2)
                finally:
                    stop.set()
                    await task

            try:
                asyncio.run(exercise())
            finally:
                conn.close()

            # 3. Fail-closed checks when companion evidence is absent, partial, unavailable, or lacks metadata_token.
            st_db = orca_db.stat()
            self.assertTrue(wake.write_roster_state(
                roster_path, status='ok', db_identity=[st_db.st_dev, st_db.st_ino],
                metadata_status='partial', metadata_token=None,
            ))
            _tok_part, inc_part = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertEqual(inc_part, 'orca-roster:truncated')
            now[0] += 3.0
            r_part = proj.publish(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now[0], builder=builder,
                pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
            )
            self.assertFalse(r_part['skipped'])
            self.assertTrue(r_part['fingerprint'].startswith('incomplete:'))

            self.assertTrue(wake.write_roster_state(roster_path, status='unavailable', metadata_status='unavailable'))
            _tok_unavail, inc_unavail = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertEqual(inc_unavail, 'orca-roster:unavailable')

            state_path.unlink()
            _tok_abs, inc_abs = wake.roster_metadata_token(roster_path, orca_db=orca_db)
            self.assertEqual(inc_abs, 'orca-roster:state-missing')

    def test_roster_metadata_token_requires_live_producer_and_fresh_heartbeat_with_identical_db_identity(self):
        """Regression (#612): companion from a dead/zombie/reused-PID/rebooted/stale/unknown daemon is
        distrusted even with identical synthetic DB identity, while living quiet proof stays valid with
        zero churn and authoritative-absent semantics remain exact when no DB exists."""
        import datetime as dt
        import hashlib
        import om_admin_store as st
        from om_work import wake

        def iso_utc(ts: float) -> str:
            return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        def make_proc_stat(pid: int, state: str, start_ticks: int, comm: str = 'python3 (om-om)') -> str:
            # Fields 1..22: pid (comm) state ppid pgrp session tty tpgid flags minflt cminflt majflt
            # cmajflt utime stime cutime cstime priority nice num_threads itrealvalue starttime
            middle = ' '.join(['1'] * 18)
            return f'{pid} ({comm}) {state} {middle} {start_ticks} 0 0\n'

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod.yaml'
            pub_path = root / 'om/om.json'
            roster_path = root / 'om/roster.json'
            roster_path.parent.mkdir(parents=True)
            state_path = wake.roster_state_path(roster_path)
            orca_db = root / 'orca/orchestration.db'
            orca_db.parent.mkdir(parents=True)
            orca_db.write_bytes(b'synthetic-db-v1')
            st_db = orca_db.stat()
            db_id = [st_db.st_dev, st_db.st_ino]

            proc_root = root / 'proc'
            boot_id_path = root / 'boot_id'
            boot_a = '11111111-2222-3333-4444-555555555555'
            boot_b = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
            boot_id_path.write_text(boot_a + '\n', encoding='utf-8')
            pid_a = 42424
            ticks_a = 987654
            proc_stat_a = proc_root / str(pid_a) / 'stat'
            proc_stat_a.parent.mkdir(parents=True)
            proc_stat_a.write_text(make_proc_stat(pid_a, 'S', ticks_a), encoding='utf-8')
            prod_a = {'boot_id': boot_a, 'pid': pid_a, 'start_ticks': ticks_a}

            now = [1_790_000_100.0]
            admin = types.SimpleNamespace(store=store, registered=('os',))
            agents = [{'id': 'builder:ctx_1', 'dispatch_id': 'ctx_1', 'state': 'working',
                       'model': 'gpt-6.2-sol', 'said': 'hello', 'said_at': iso_utc(now[0] - 5.0)}]
            roster_raw = json.dumps(
                {'v': 1, 'at': iso_utc(now[0] - 5.0), 'agents': agents},
                sort_keys=True, separators=(',', ':'),
            ).encode('utf-8')
            roster_path.write_bytes(roster_raw)
            proof_0 = wake.roster_dispatch_proof(
                run_id='run_1', task_id='task_1', dispatch_id='ctx_1', runtime_epoch='rt-1',
                assignee_handle='term_1', worker_terminal_handle='term_1',
                pane_key='tab-1:leaf-1', process_incarnation='pty-1:inc-1',
                worktree_id=f'wt-1::{HOME}/worktrees/os/wt-1',
            )

            def write_comp(*, at_ts: float, producer=prod_a, full_verified: bool = True,
                           metadata_status: str | None = None, metadata_token: str | None = None):
                kwargs = dict(
                    status='ok', db_identity=db_id, producer=producer, at=iso_utc(at_ts),
                    metadata_status=metadata_status, metadata_token=metadata_token,
                )
                if full_verified:
                    dgen = wake.db_generation(orca_db)
                    kwargs.update(
                        db_generation=dgen,
                        roster_sha256=hashlib.sha256(roster_path.read_bytes()).hexdigest(),
                        roster_stat=wake._stat_reg_tuple(roster_path, follow_symlinks=False),
                        dispatch_proofs={'0': proof_0},
                    )
                self.assertTrue(wake.write_roster_state(roster_path, **kwargs))

            builds = [0]

            def builder(_adm, _cache, _ts):
                builds[0] += 1
                return {'text': f'b{builds[0]}', 'board': {'build': [{}]}, 'now': {'build': [{}]}, 'tabs': {}}

            with (patch.object(wake, '_PROC_ROOT', proc_root),
                  patch.object(wake, '_BOOT_ID_PATH', boot_id_path),
                  patch.object(wake.time, 'time', side_effect=lambda: now[0])):
                # 1. Living quiet producer + fresh heartbeat -> authoritative, verified, and skips cleanly.
                write_comp(at_ts=now[0] - 5.0)
                tok1, inc1 = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                self.assertIsNone(inc1)
                self.assertTrue(tok1.startswith('orca-roster:v1:'))
                self.assertIn(f':db:{db_id[0]}:{db_id[1]}:p:', tok1)
                self.assertIsNotNone(wake.read_verified_roster(roster_path, orca_db=orca_db, now=now[0]))

                r1 = proj.publish(
                    admin, publish_path=pub_path, state_dir=mon_dir, now=now[0], builder=builder,
                    pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                )
                self.assertTrue(r1['fingerprint'].startswith('sha256:'))
                self.assertEqual(builds[0], 1)

                # 2. Living quiet daemon refreshes heartbeat after 60s + in-place DB write (same inode):
                #    token stays identical and projection skips cleanly (zero churn).
                now[0] += 60.0
                with orca_db.open('ab') as fh:
                    fh.write(b'-wal-append')
                self.assertEqual((orca_db.stat().st_dev, orca_db.stat().st_ino), (db_id[0], db_id[1]))
                write_comp(at_ts=now[0] - 1.0)
                tok_quiet, inc_quiet = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                self.assertIsNone(inc_quiet)
                self.assertEqual(tok_quiet, tok1)
                r_skip = proj.publish(
                    admin, publish_path=pub_path, state_dir=mon_dir, now=now[0], builder=builder,
                    pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                )
                self.assertTrue(r_skip['skipped'])
                self.assertEqual(builds[0], 1)

                # 3. Dead daemon (PID gone) with IDENTICAL DB identity and fresh timestamp -> incomplete!
                proc_stat_a.unlink()
                tok_dead, inc_dead = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                self.assertEqual(tok_dead, 'orca-roster:producer-unavailable')
                self.assertEqual(inc_dead, 'orca-roster:unavailable')
                self.assertIsNone(wake.read_verified_roster(roster_path, orca_db=orca_db, now=now[0]))
                unch_dead, parts_dead = proj.fingerprint_check(
                    admin, publish_path=pub_path, state_dir=mon_dir, now=now[0],
                    pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                )
                self.assertIsNone(unch_dead)
                self.assertIn('orca-roster:unavailable', parts_dead[2])

                # 4. Zombie / dead kernel states ('Z', 'X', 'x') with identical DB identity -> incomplete!
                for term_state in ('Z', 'X', 'x'):
                    with self.subTest(terminal_state=term_state):
                        proc_stat_a.write_text(make_proc_stat(pid_a, term_state, ticks_a), encoding='utf-8')
                        tok_z, inc_z = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                        self.assertEqual(tok_z, 'orca-roster:producer-unavailable')
                        self.assertEqual(inc_z, 'orca-roster:unavailable')
                        self.assertIsNone(wake.read_verified_roster(roster_path, orca_db=orca_db, now=now[0]))

                # 5. PID reused (same PID alive, DIFFERENT start_ticks) with identical DB identity -> incomplete!
                proc_stat_a.write_text(make_proc_stat(pid_a, 'S', ticks_a + 1), encoding='utf-8')
                tok_reused, inc_reused = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                self.assertEqual(tok_reused, 'orca-roster:producer-unavailable')
                self.assertEqual(inc_reused, 'orca-roster:unavailable')
                self.assertIsNone(wake.read_verified_roster(roster_path, orca_db=orca_db, now=now[0]))

                # 6. Reboot (matching PID & start_ticks, DIFFERENT boot_id) -> incomplete!
                proc_stat_a.write_text(make_proc_stat(pid_a, 'S', ticks_a), encoding='utf-8')
                boot_id_path.write_text(boot_b + '\n', encoding='utf-8')
                tok_boot, inc_boot = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                self.assertEqual(tok_boot, 'orca-roster:producer-unavailable')
                self.assertEqual(inc_boot, 'orca-roster:unavailable')
                boot_id_path.write_text(boot_a + '\n', encoding='utf-8')

                # 7. Unreadable or malformed procfs / boot_id -> fail closed as incomplete!
                proc_stat_a.write_text('malformed stat line\n', encoding='utf-8')
                tok_mstat, inc_mstat = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                self.assertEqual(tok_mstat, 'orca-roster:producer-unavailable')
                self.assertEqual(inc_mstat, 'orca-roster:unavailable')
                proc_stat_a.write_text(make_proc_stat(pid_a, 'S', ticks_a), encoding='utf-8')

                real_read_bounded = wake._read_bounded_bytes

                def deny_proc(p, mb):
                    if pathlib.Path(p) == proc_stat_a:
                        return None, 'inaccessible:PermissionError'
                    return real_read_bounded(p, mb)

                with patch.object(wake, '_read_bounded_bytes', side_effect=deny_proc):
                    tok_perm, inc_perm = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                self.assertEqual(tok_perm, 'orca-roster:producer-unavailable')
                self.assertEqual(inc_perm, 'orca-roster:unavailable')

                # 8. Missing or malformed producer proof in companion -> incomplete!
                write_comp(at_ts=now[0] - 1.0, producer=None)
                tok_noproof, inc_noproof = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                self.assertEqual(tok_noproof, 'orca-roster:producer-unknown')
                self.assertEqual(inc_noproof, 'orca-roster:unavailable')
                self.assertIsNone(wake.read_verified_roster(roster_path, orca_db=orca_db, now=now[0]))

                for bad_prod in ({'boot_id': boot_a, 'pid': True, 'start_ticks': ticks_a},
                                 {'boot_id': boot_a, 'pid': pid_a, 'start_ticks': -1},
                                 {'boot_id': boot_a, 'pid': pid_a, 'start_ticks': ticks_a, 'extra': 1},
                                 'not-a-dict'):
                    state_path.write_text(json.dumps({
                        'v': 1, 'status': 'ok', 'at': iso_utc(now[0] - 1.0),
                        'db_identity': db_id, 'producer': bad_prod,
                    }), encoding='utf-8')
                    tok_bp, inc_bp = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                    self.assertEqual(tok_bp, 'orca-roster:producer-unknown')
                    self.assertEqual(inc_bp, 'orca-roster:unavailable')

                # 9. Stale heartbeat (> max_age) even when synthetic PID is alive, and future timestamp -> incomplete!
                write_comp(at_ts=now[0] - 1.0, producer=prod_a)
                tok_stale, inc_stale = wake.roster_metadata_token(
                    roster_path, orca_db=orca_db, now=now[0] + wake.ROSTER_STATE_MAX_AGE_S + 1.0,
                )
                self.assertEqual(tok_stale, 'orca-roster:stale')
                self.assertEqual(inc_stale, 'orca-roster:unavailable')

                tok_future, inc_future = wake.roster_metadata_token(
                    roster_path, orca_db=orca_db, now=now[0] - 10.0,
                )
                self.assertEqual(tok_future, 'orca-roster:stale')
                self.assertEqual(inc_future, 'orca-roster:unavailable')

                # 10. Mid-read daemon death race (alive pre-read, gone before post-read) -> incomplete!
                killed_mid = [False]

                def die_before_roster_read(p, mb):
                    if pathlib.Path(p) == roster_path and not killed_mid[0]:
                        killed_mid[0] = True
                        proc_stat_a.unlink()
                    return real_read_bounded(p, mb)

                with patch.object(wake, '_read_bounded_bytes', side_effect=die_before_roster_read):
                    tok_mid, inc_mid = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                self.assertTrue(killed_mid[0])
                self.assertEqual(tok_mid, 'orca-roster:producer-unavailable')
                self.assertEqual(inc_mid, 'orca-roster:unavailable')

                # 11. Restarted daemon incarnation on IDENTICAL DB identity + identical visible rows:
                #     produces a distinct authoritative token (forcing one rebuild) and then skips cleanly.
                pid_b = 53535
                ticks_b = 999999
                proc_stat_b = proc_root / str(pid_b) / 'stat'
                proc_stat_b.parent.mkdir(parents=True)
                proc_stat_b.write_text(make_proc_stat(pid_b, 'S', ticks_b), encoding='utf-8')
                prod_b = {'boot_id': boot_a, 'pid': pid_b, 'start_ticks': ticks_b}
                write_comp(at_ts=now[0], producer=prod_b)
                tok_restarted, inc_restarted = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                self.assertIsNone(inc_restarted)
                self.assertNotEqual(tok_restarted, tok1)
                r2 = proj.publish(
                    admin, publish_path=pub_path, state_dir=mon_dir, now=now[0] + 1.0, builder=builder,
                    pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                )
                self.assertFalse(r2['skipped'])
                self.assertTrue(r2['fingerprint'].startswith('sha256:'))
                self.assertEqual(builds[0], 2)
                r2_skip = proj.publish(
                    admin, publish_path=pub_path, state_dir=mon_dir, now=now[0] + 2.0, builder=builder,
                    pod_dir=pod_dir, pod_config=pod_cfg, orca_db=orca_db, roster_path=roster_path,
                )
                self.assertTrue(r2_skip['skipped'])
                self.assertEqual(builds[0], 2)

                # 12. Authoritative-absent semantics preserved for installations with no DB and no roster/state.
                orca_db.unlink()
                roster_path.unlink()
                state_path.unlink()
                proc_stat_b.unlink()
                tok_absent, inc_absent = wake.roster_metadata_token(roster_path, orca_db=orca_db)
                self.assertEqual(tok_absent, 'orca-roster:absent')
                self.assertIsNone(inc_absent)


class SeatAbsencePublishedReadbackTests(unittest.TestCase):
    """Published /om readback carries typed seat_absence with freshness deadlines and never publishes stale absence."""

    def test_published_readback_carries_fresh_seat_absence_and_gates_stale_publish_and_expiry(self):
        import om_admin_store as st
        from om_work import board as ob
        from om_work import status
        from om_roles_thin import RoleRecords, SCHEMA as ROLE_SCHEMA, placement

        def persisted(role, project, *, state='running', runtime='rt-pub', agent='claude', model='claude-sonnet-5-5'):
            slug = project if role == 'lead' else 'director'
            route = {'agent': agent, 'model': model, 'effort': 'medium'}
            return {
                'schema': ROLE_SCHEMA,
                **placement(role, project),
                'state': state,
                'requested_route': dict(route),
                'effective_route': dict(route),
                'host': 'local',
                'boot_id': '11111111-2222-4333-8444-555555555555',
                'pending': None,
                'terminal': f'term-{slug}'.replace('-', '_', 1),
                'incarnation': f'inc-{slug}',
                'run': f'run-{slug}'.replace('-', '_', 1),
                'orca_runtime': runtime,
                'provider_session': '22222222-3333-4444-8555-666666666666',
                'route_observation': observed_at - 5,
            }

        observed_at = 1_764_150_000.0
        publish_at = observed_at + 30.0
        runtime = 'rt-pub'

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            records = RoleRecords(store)
            director = persisted('director', 'os', model='claude-opus-5-5')
            absent_lead = persisted('lead', 'theme')
            parked_lead = persisted('lead', 'demo-app', state='parked')
            wrong_rt_lead = persisted('lead', 'pod', runtime='rt-stale')
            for rec in (director, absent_lead, parked_lead, wrong_rt_lead):
                records.change(rec['role'], rec['project'], lambda r, src=rec: r.update(src), create=rec)
            stored_roles = records.rows()

            unrecorded_wt = f'{HOME}/worktrees/theme/unrecorded-tab'
            dir_pane = {
                'handle': director['terminal'], 'incarnationId': director['incarnation'], 'ptyId': 'pty-dir',
                'tabId': 't-dir', 'leafId': 'l-dir', 'worktreePath': director['worktree'],
                'branch': 'refs/heads/' + director['branch'], 'worktreeId': 'wt-dir',
                'agentIdentity': 'claude', 'executionHostId': 'local', 'connected': True, 'orphaned': False,
                'lastOutputAt': (observed_at - 10) * 1000,
            }
            unrecorded_pane = {
                'handle': 'term_unrec99', 'incarnationId': 'inc-unrec99', 'ptyId': 'pty-unrec99',
                'tabId': 't-u', 'leafId': 'l-u', 'worktreePath': unrecorded_wt,
                'branch': 'refs/heads/orca/unrecorded-tab', 'worktreeId': 'wt-u',
                'agentIdentity': 'codex', 'executionHostId': 'local', 'connected': True, 'orphaned': False,
                'lastOutputAt': (observed_at - 15) * 1000,
            }

            def native_orca(*args, **kwargs):
                group, verb = args[0], args[1]
                if (group, verb) == ('worktree', 'ps'):
                    return {
                        'ok': True, '_meta': {'runtimeId': runtime},
                        'result': {
                            'truncated': False, 'totalCount': 2,
                            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                            'worktrees': [
                                {'path': director['worktree'], 'hostId': 'local', 'repo': 'os',
                                 'liveTerminalCount': 1, 'unverifiableTerminalCount': 0, 'terminalVerdict': 'live',
                                 'agents': [{'paneKey': 't-dir:l-dir', 'agentType': 'claude', 'state': 'working'}]},
                                {'path': unrecorded_wt, 'hostId': 'local', 'repo': 'theme',
                                 'liveTerminalCount': 1, 'unverifiableTerminalCount': 0, 'terminalVerdict': 'live',
                                 'agents': [{'paneKey': 't-u:l-u', 'agentType': 'codex', 'state': 'idle'}]},
                            ],
                        },
                    }
                if (group, verb) == ('terminal', 'list'):
                    return {
                        'ok': True, '_meta': {'runtimeId': runtime},
                        'result': {
                            'truncated': False, 'totalCount': 2,
                            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                            'terminals': [dir_pane, unrecorded_pane],
                        },
                    }
                if (group, verb) == ('orchestration', 'run-show'):
                    if args[args.index('--id') + 1] == director['run']:
                        return {'ok': True, '_meta': {'runtimeId': runtime}, 'result': {
                            'run': {'id': director['run'], 'coordinator_handle': director['terminal'],
                                    'consumer_generation': 1}}}
                    return {'ok': False, '_meta': {'runtimeId': runtime}}
                if (group, verb) == ('terminal', 'show'):
                    if args[args.index('--terminal') + 1] == director['terminal']:
                        return {'ok': True, '_meta': {'runtimeId': runtime}, 'result': {'terminal': dir_pane}}
                    return {'ok': False, '_meta': {'runtimeId': runtime}}
                return {'ok': False, '_meta': {'runtimeId': runtime}}

            admin = types.SimpleNamespace(store=store, registered=('os', 'theme', 'demo-app', 'pod'))

            class MockSources(status.Sources):
                def __call__(self, name):
                    if name == 'roles':
                        return stored_roles
                    if name == 'orca':
                        return self.activity()
                    if name == 'dev':
                        return {'state': 'ok', 'version': '5.0.143'}
                    if name in ('github', 'closed', 'pod', 'requests', 'operations', 'work', 'recovery'):
                        return []
                    return {}

            src = MockSources(admin)
            src.native = types.SimpleNamespace(orca=native_orca)
            monitor = root / 'monitor'
            monitor.mkdir()
            with patch.object(status.time, 'time', return_value=observed_at):
                st.write_atomic(monitor / 'om-status.json', st.canonical(status.generate(src, now=observed_at)))

            publish_path = root / 'om/om.json'
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pod_cfg = root / 'pod.yaml'
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
            paths = dict(publish_path=publish_path, state_dir=monitor, pod_dir=pod_dir,
                         pod_config=pod_cfg, orca_db=root / 'absent.db')

            with (patch.object(ob, '_recovery_row', return_value=(None, None)),
                  patch.object(ob, '_view_owner_cards', return_value=None),
                  patch.object(ob, '_pending_pod_runs'),
                  patch.object(proj, 'cached_sleeping_work', return_value={'total': 0, 'complete': True}),
                  patch.object(proj, '_read_usage_projection', return_value={'providers': [], 'gaps': []})):
                res = proj.publish(admin, now=publish_at, refresh_status=False, force=True, **paths)
                self.assertEqual(res['status'], 'generated')

                # 1. Fresh published readback: board and agents tab carry exact typed seat_absence
                fresh = proj.read_published(publish_path, now=publish_at + 10.0)
                self.assertFalse(fresh['stale'])
                self.assertFalse(fresh['expired'])
                expected_absence = {
                    'absent': True,
                    'recorded_state': 'running',
                    'observed_at': ob._iso(observed_at),
                    'fresh_until': ob._iso(observed_at + status.MAX_AGE),
                }
                for label, rows, build_row in (
                    ('board', fresh['board']['agents'], fresh['board']['build'][0]),
                    ('agents-tab', fresh['tabs']['agents']['agents'], fresh['tabs']['agents']['build']),
                ):
                    with self.subTest(fresh_section=label):
                        self.assertFalse(build_row['stale'])
                        by_node = {r['node']: r for r in rows}
                        self.assertEqual(by_node['role:theme/lead']['seat_absence'], expected_absence)
                        self.assertEqual((by_node['role:theme/lead']['status'],
                                          by_node['role:theme/lead']['connected']), ('gone', 'no'))
                        self.assertGreaterEqual(ob._seconds(expected_absence['fresh_until']), publish_at + 10.0)
                        self.assertEqual((by_node['role:os/director']['status'],
                                          by_node['role:os/director']['connected']), ('working', 'yes'))
                        self.assertEqual((by_node[f'orca:{unrecorded_wt}:t-u:l-u']['parent'],
                                          by_node[f'orca:{unrecorded_wt}:t-u:l-u']['lead']),
                                         ('role:theme/lead', 'role:theme/lead'))
                        for other_id in (
                            'role:os/director',
                            'role:demo-app/lead',
                            'role:pod/lead',
                            f'orca:{unrecorded_wt}:t-u:l-u',
                        ):
                            self.assertNotIn('seat_absence', by_node[other_id], other_id)

                # 2. Drift window (records_at expired even before om.json generated_at + MAX_AGE_S):
                #    seat_absence.fresh_until has already passed so UI freshness gate suppresses any badge.
                drift_now = observed_at + status.MAX_AGE + 5.0
                drift_doc = proj.read_published(publish_path, now=drift_now)
                self.assertFalse(drift_doc['expired'])
                for rows in (drift_doc['board']['agents'], drift_doc['tabs']['agents']['agents']):
                    absent_row = {r['node']: r for r in rows}['role:theme/lead']
                    self.assertLess(ob._seconds(absent_row['seat_absence']['fresh_until']), drift_now)

                # 3. Expired published readback: section stale flags AND expired=True AND fresh_until passed.
                expired_now = publish_at + proj.MAX_AGE_S + 10.0
                expired = proj.read_published(publish_path, now=expired_now)
                self.assertTrue(expired['stale'])
                self.assertTrue(expired['expired'])
                self.assertTrue(expired['board']['build'][0]['stale'])
                self.assertTrue(expired['tabs']['agents']['build']['stale'])
                for rows in (expired['board']['agents'], expired['tabs']['agents']['agents']):
                    absent_row = {r['node']: r for r in rows}['role:theme/lead']
                    self.assertLess(ob._seconds(absent_row['seat_absence']['fresh_until']), expired_now)

                # 4. Publishing when cached om-status.json is already stale omits seat_absence completely.
                stale_pub_at = observed_at + status.MAX_AGE + 10.0
                proj.publish(admin, now=stale_pub_at, refresh_status=False, force=True, **paths)
                stale_published = proj.read_published(publish_path, now=stale_pub_at + 5.0)
                self.assertTrue(stale_published['stale'])
                for rows in (stale_published['board']['agents'], stale_published['tabs']['agents']['agents']):
                    self.assertTrue(all('seat_absence' not in r for r in rows))


class ResidentAgentsProjectionRegressionTests(unittest.TestCase):
    """Resident roster dispatches reach /api/om?view=agents."""

    def _publish_and_fetch_agents(self, admin, *, root, monitor, db_path, roster_path, publish_at):
        import asyncio
        from om_browser_ui import server as ui_server
        from om_work import board as ob

        pod_dir = root / 'pod'
        pod_dir.mkdir(exist_ok=True)
        pod_cfg = root / 'pod.yaml'
        if not pod_cfg.exists():
            pod_cfg.write_text('paused_agents: []\n', encoding='utf-8')
        publish_path = root / 'om' / 'om.json'
        req_path = root / 'om' / 'refresh.req'
        with (patch.object(ob, '_recovery_row', return_value=(None, None)),
              patch.object(ob, '_view_owner_cards', return_value=None),
              patch.object(ob, '_pending_pod_runs'),
              patch.object(proj, 'cached_sleeping_work', return_value={'total': 0, 'complete': True}),
              patch.object(proj, '_read_usage_projection', return_value={'providers': [], 'gaps': []})):
            res = proj.publish(
                admin,
                publish_path=publish_path,
                state_dir=monitor,
                pod_dir=pod_dir,
                pod_config=pod_cfg,
                orca_db=db_path,
                roster_path=roster_path,
                now=publish_at,
                refresh_status=False,
                force=True,
            )
        self.assertEqual(res['status'], 'generated')

        class FakeWriter:
            def __init__(self):
                self.buf = bytearray()
            def write(self, data):
                self.buf.extend(data)
            async def drain(self):
                pass

        class FakeRequest:
            def __init__(self, target, query=None):
                self.target = target
                self.query = query or {}
                self.has_body = False
            def header(self, _name, default=''):
                return default

        app = ui_server.App.__new__(ui_server.App)
        app.ask = lambda *a, **k: (_ for _ in ()).throw(AssertionError('api_om must not call facade/socket'))

        async def fetch():
            w = FakeWriter()
            with (patch.object(ui_server, 'OM_PROJECTION_PATH', publish_path),
                  patch.object(ui_server, 'OM_REFRESH_REQUEST_PATH', req_path),
                  patch.object(proj, '_default_roster_path', return_value=roster_path),
                  patch.object(proj, 'time', types.SimpleNamespace(time=lambda: publish_at + 2.0))):
                code = await app.api_om(
                    FakeRequest('/api/om?view=agents', {'view': ['agents']}),
                    w,
                    {'names': [], 'port': 443},
                )
            return code, json.loads(w.buf.decode('utf-8').split('\r\n\r\n', 1)[1])

        return asyncio.run(fetch())

    @staticmethod
    def _seed_db(target_db, ctx_id, label, handle):
        import sqlite3
        from contextlib import closing
        from test_om_comms import _make_orca_db

        terra_opts = json.dumps({
            'agent': 'antigravity',
            'launch': {'effective': {'agent': 'antigravity', 'model': 'gemini-4-terra-high', 'effort': ''}},
        })

        with closing(_make_orca_db()) as mem, closing(sqlite3.connect(target_db)) as disk:
            mem.execute(
                "INSERT INTO runs(id, objective, coordinator_handle) VALUES ('run_director', 'Director', 'term_director')"
            )
            mem.execute(
                "INSERT INTO tasks(id, run_id, task_title, spec, status, created_by_terminal_handle) "
                "VALUES (?, 'run_director', ?, 'Role: Scout', 'dispatched', 'term_director')",
                (f't_{ctx_id}', label),
            )
            mem.execute(
                "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                "VALUES (?, 'run_director', ?, 'dispatched', 'term_director', ?, '2026-12-06T03:38:00Z')",
                (ctx_id, f't_{ctx_id}', handle),
            )
            mem.execute(
                "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES (?, 'ready', ?, ?)",
                (ctx_id, handle, terra_opts),
            )
            mem.execute(
                "INSERT INTO worker_presence(dispatch_id, presence) VALUES (?, 'working')",
                (ctx_id,),
            )
            mem.commit()
            mem.backup(disk)

    def test_live_scout_reaches_agents_view_with_strict_or_heartbeat_companion(self):
        import math
        import time
        import om_admin_store as st
        from om_roles_thin import RoleRecords, SCHEMA as ROLE_SCHEMA, placement
        from om_work import live_feed
        from om_work import status
        from om_work import wake

        runtime = 'rt-roster-846'
        with tempfile.TemporaryDirectory(prefix='om-roster-846-') as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            monitor = root / 'monitor'
            monitor.mkdir()
            db_path = root / 'orchestration.db'
            roster_path = monitor / 'roster.json'
            self._seed_db(db_path, 'ctx_live', 'Check snapshot', 'term_scout')

            # Write the real roster and companion.
            tailer = live_feed.CommsTailer(db_path, resolver=live_feed.NodeResolver([
                {'role': 'director', 'terminal': 'term_director'}]))
            pub_agents = tailer.roster()
            self.assertIsNotNone(pub_agents)
            self.assertEqual([a['id'] for a in pub_agents], ['scout:ctx_live'])
            self.assertEqual(
                (pub_agents[0]['role'], pub_agents[0]['parent_id'], pub_agents[0]['agent'], pub_agents[0]['state']),
                ('scout', 'director', 'antigravity', 'working'),
            )
            self.assertEqual(
                (pub_agents[0]['model'], pub_agents[0]['effort'], pub_agents[0]['route_source']),
                ('gemini-4-terra', 'high', 'Orca launch route'),
            )

            writer = live_feed.RosterWriter(roster_path)
            self.assertTrue(writer.publish(pub_agents))
            rsha, rstat = writer.current_file_binding()
            producer = wake.current_producer_identity()

            # Running Director role record.
            records = RoleRecords(store)
            route = {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'}
            base_observed_at = float(math.ceil(time.time()) + 1)
            director = {
                'schema': ROLE_SCHEMA,
                **placement('director', 'os'),
                'state': 'running',
                'requested_route': dict(route),
                'effective_route': dict(route),
                'host': 'local',
                'boot_id': '11111111-2222-4333-8444-555555555555',
                'pending': None,
                'terminal': 'term_director',
                'incarnation': 'inc-director',
                'run': 'run_director',
                'orca_runtime': runtime,
                'provider_session': '22222222-3333-4444-8555-666666666666',
                'route_observation': base_observed_at - 5,
            }
            records.change('director', 'os', lambda r: r.update(director), create=director)
            stored_roles = records.rows()
            admin = types.SimpleNamespace(store=store, registered=('os',))

            # Cover both companion shapes:
            # - strict: full automation-grade binding (db_generation + roster_sha256/stat + dispatch_proofs)
            # - live_heartbeat_only: status=ok + db_identity + producer heartbeat, without db_generation/binding/proofs
            #   (matches observed live /run/om-admin/om/roster-state.json where wake.read_verified_roster returns None).
            for companion_mode in ('strict', 'live_heartbeat_only'):
                with self.subTest(companion_mode=companion_mode):
                    state_kwargs = dict(
                        status='ok',
                        db_identity=tailer.last_roster_meta['db_identity'],
                        producer=producer,
                    )
                    if companion_mode == 'strict':
                        state_kwargs.update(
                            db_generation=tailer.last_roster_meta['db_generation'],
                            roster_sha256=rsha,
                            roster_stat=rstat,
                            dispatch_proofs=tailer.last_roster_meta['dispatch_proofs'],
                        )
                    self.assertTrue(wake.write_roster_state(roster_path, **state_kwargs))

                    observed_at = float(math.ceil(time.time()) + 1)
                    publish_at = observed_at + 5.0
                    dir_pane = {
                        'handle': director['terminal'], 'incarnationId': director['incarnation'], 'ptyId': 'pty-dir',
                        'tabId': 't-dir', 'leafId': 'l-dir', 'worktreePath': director['worktree'],
                        'branch': 'refs/heads/' + director['branch'], 'worktreeId': 'wt-dir',
                        'agentIdentity': 'claude', 'executionHostId': 'local', 'connected': True, 'orphaned': False,
                        'lastOutputAt': (observed_at - 10) * 1000,
                    }

                    def native_orca(*args, **kwargs):
                        group, verb = args[0], args[1]
                        if (group, verb) == ('worktree', 'ps'):
                            return {
                                'ok': True, '_meta': {'runtimeId': runtime},
                                'result': {
                                    'truncated': False, 'totalCount': 1,
                                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                                    'worktrees': [
                                        {'path': director['worktree'], 'hostId': 'local', 'repo': 'os',
                                         'liveTerminalCount': 1, 'unverifiableTerminalCount': 0, 'terminalVerdict': 'live',
                                         'agents': [{'paneKey': 't-dir:l-dir', 'agentType': 'claude', 'state': 'working'}]},
                                    ],
                                },
                            }
                        if (group, verb) == ('terminal', 'list'):
                            return {
                                'ok': True, '_meta': {'runtimeId': runtime},
                                'result': {
                                    'truncated': False, 'totalCount': 1,
                                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                                    'terminals': [dir_pane],
                                },
                            }
                        if (group, verb) == ('orchestration', 'run-show'):
                            if args[args.index('--id') + 1] == director['run']:
                                return {'ok': True, '_meta': {'runtimeId': runtime}, 'result': {
                                    'run': {'id': director['run'], 'coordinator_handle': director['terminal'],
                                            'consumer_generation': 1}}}
                            return {'ok': False, '_meta': {'runtimeId': runtime}}
                        if (group, verb) == ('terminal', 'show'):
                            if args[args.index('--terminal') + 1] == director['terminal']:
                                return {'ok': True, '_meta': {'runtimeId': runtime}, 'result': {'terminal': dir_pane}}
                            return {'ok': False, '_meta': {'runtimeId': runtime}}
                        return {'ok': False, '_meta': {'runtimeId': runtime}}

                    class MockSources(status.Sources):
                        def __call__(self, name):
                            if name == 'roles':
                                return stored_roles
                            if name == 'orca':
                                return self.activity()
                            if name == 'dev':
                                return {'state': 'ok', 'version': '5.0.225'}
                            if name in ('github', 'closed', 'pod', 'requests', 'operations', 'work', 'recovery'):
                                return []
                            return {}

                    src = MockSources(admin)
                    src.native = types.SimpleNamespace(orca=native_orca)

                    # Confirm the exact contract difference on Sources.agent_roster() vs live_feed.read_roster().
                    raw_roster = live_feed.read_roster(roster_path)
                    self.assertIsNotNone(raw_roster)
                    self.assertEqual([a['id'] for a in raw_roster['agents']], ['scout:ctx_live'])
                    with (patch.object(live_feed, 'ORCA_DB_PATH', db_path),
                          patch.object(status.time, 'time', return_value=observed_at)):
                        verified = src.agent_roster()
                        if companion_mode == 'strict':
                            self.assertIsNotNone(verified)
                            self.assertEqual([a['id'] for a in verified['agents']], ['scout:ctx_live'])
                        else:
                            self.assertIsNone(verified)
                        st.write_atomic(monitor / 'om-status.json', st.canonical(status.generate(src, now=observed_at)))

                    # 4. Real projection.publish() -> GET /api/om?view=agents (sole node source for /agents).
                    code, body = self._publish_and_fetch_agents(
                        admin, root=root, monitor=monitor, db_path=db_path,
                        roster_path=roster_path, publish_at=publish_at,
                    )
                    self.assertEqual(code, 200)
                    by_node = {row['node']: row for row in body['tab']['agents']}
                    self.assertIn('role:os/director', by_node)
                    self.assertIn('scout:ctx_live', by_node)
                    self.assertEqual(by_node['scout:ctx_live']['role'], 'scout')
                    self.assertEqual(by_node['scout:ctx_live']['parent'], 'role:os/director')
                    self.assertEqual(by_node['scout:ctx_live']['kind'], 'antigravity')
                    self.assertEqual(by_node['scout:ctx_live']['model'], 'gemini-4-terra')
                    self.assertEqual(by_node['scout:ctx_live']['effort'], 'high')
                    self.assertEqual(by_node['scout:ctx_live']['model_source'], 'Orca launch route')
                    self.assertEqual(by_node['scout:ctx_live']['status'], 'working')

    def test_scout_labels_settled_dispatches_and_unavailable_companion(self):
        import math
        import sqlite3
        import time
        from contextlib import closing
        import om_admin_store as st
        from om_work import board as ob
        from om_work import live_feed
        from om_work import wake
        from test_om_comms import _make_orca_db

        with tempfile.TemporaryDirectory(prefix='om-roster-846-jobs-') as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            monitor = root / 'monitor'
            monitor.mkdir()
            db_path = root / 'orchestration.db'
            roster_path = monitor / 'roster.json'
            terra_opts = json.dumps({
                'agent': 'antigravity',
                'launch': {'effective': {'agent': 'antigravity', 'model': 'gemini-4-terra-high', 'effort': ''}},
            })
            with closing(_make_orca_db()) as mem, closing(sqlite3.connect(db_path)) as disk:
                mem.executemany(
                    "INSERT INTO runs(id, objective, coordinator_handle) VALUES (?, ?, ?)",
                    [
                        ('run_dir', 'Director', 'term_dir'),
                        ('run_old', 'Other run', 'term_old'),
                    ],
                )
                mem.executemany(
                    "INSERT INTO tasks(id, run_id, task_title, spec, status, created_by_terminal_handle) "
                    "VALUES (?, ?, ?, 'Role: Scout', ?, ?)",
                    [
                        ('t_s001', 'run_dir', 'Inspect preview', 'dispatched', 'term_dir'),
                        ('t_blank', 'run_dir', 'Check logs', 'dispatched', 'term_dir'),
                        ('t_done', 'run_dir', 'Verify report', 'completed', 'term_dir'),
                        ('t_old', 'run_old', 'Inspect snapshot', 'dispatched', 'term_old'),
                    ],
                )
                mem.executemany(
                    "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, '2026-12-06T03:38:00Z')",
                    [
                        ('ctx_s001', 'run_dir', 't_s001', 'dispatched', 'term_dir', 'term_w_s001'),
                        ('ctx_blank', 'run_dir', 't_blank', 'dispatched', 'term_dir', 'term_w_blank'),
                        ('ctx_done', 'run_dir', 't_done', 'completed', 'term_dir', 'term_w_done'),
                        ('ctx_old', 'run_old', 't_old', 'dispatched', 'term_old', 'term_w_old'),
                    ],
                )
                mem.executemany(
                    "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) VALUES (?, ?, ?, ?)",
                    [
                        ('ctx_s001', 'ready', 'term_w_s001', terra_opts),
                        ('ctx_blank', 'ready', 'term_w_blank', terra_opts),
                        ('ctx_done', 'succeeded', 'term_w_done', terra_opts),
                        ('ctx_old', 'ready', 'term_w_old', terra_opts),
                    ],
                )
                mem.executemany(
                    "INSERT INTO worker_presence(dispatch_id, presence) VALUES (?, ?)",
                    [('ctx_s001', 'working'), ('ctx_blank', 'working'), ('ctx_done', 'gone'), ('ctx_old', 'working')],
                )
                mem.commit()
                mem.backup(disk)

            tailer = live_feed.CommsTailer(db_path, resolver=live_feed.NodeResolver([{'role': 'director', 'terminal': 'term_dir'}]))
            pub_agents = tailer.roster()
            self.assertIsNotNone(pub_agents)
            self.assertTrue(live_feed.RosterWriter(roster_path).publish(pub_agents))
            self.assertTrue(wake.write_roster_state(
                roster_path,
                status='ok',
                db_identity=tailer.last_roster_meta['db_identity'],
                producer=wake.current_producer_identity(),
            ))

            observed_at = float(math.ceil(time.time()) + 1)
            publish_at = observed_at + 5.0
            admin = types.SimpleNamespace(store=store, registered=('os',))
            st.write_atomic(monitor / 'om-status.json', st.canonical({
                'generated_at': observed_at,
                'board': {
                    'agents': [
                        {'id': 'role:programme/director', 'who': 'Director', 'state': 'running', 'tab': 'working',
                         'handle': 'term_dir', 'last_output_at': observed_at - 10, 'output_observed_at': observed_at},
                        {'id': 'orca:/tmp/scout-wt:t1:l1', 'agent': 'antigravity', 'handle': 'term_w_s001',
                         'state': 'working', 'path': '/tmp/scout-wt'},
                    ],
                    'work': [],
                    'build': [{'at': ob._iso(observed_at), 'records_at': ob._iso(observed_at), 'stale': False}],
                },
            }))

            code, body = self._publish_and_fetch_agents(
                admin, root=root, monitor=monitor, db_path=db_path,
                roster_path=roster_path, publish_at=publish_at,
            )
            self.assertEqual(code, 200)
            by_node = {row['node']: row for row in body['tab']['agents']}
            self.assertIn('role:programme/director', by_node)
            self.assertEqual(by_node['role:programme/director']['status'], 'working')
            self.assertIn('scout:ctx_s001', by_node)
            self.assertEqual(by_node['scout:ctx_s001']['parent'], 'role:programme/director')
            self.assertEqual(by_node['scout:ctx_s001']['title'], 'Inspect preview')
            self.assertEqual(by_node['scout:ctx_s001']['model'], 'gemini-4-terra')
            self.assertEqual(by_node['scout:ctx_s001']['effort'], 'high')

            self.assertIn('scout:ctx_blank', by_node)
            self.assertEqual(by_node['scout:ctx_blank']['parent'], 'role:programme/director')
            self.assertEqual(by_node['scout:ctx_blank']['title'], 'Check logs')

            # Settled job, unbound scout, and duplicate generic handle row must not appear.
            self.assertNotIn('scout:ctx_done', by_node)
            self.assertNotIn('scout:ctx_old', by_node)
            self.assertNotIn('orca:/tmp/scout-wt:t1:l1', by_node)

            # Fail closed when companion status is unavailable.
            self.assertTrue(wake.write_roster_state(roster_path, status='unavailable'))
            code2, body2 = self._publish_and_fetch_agents(
                admin, root=root, monitor=monitor, db_path=db_path,
                roster_path=roster_path, publish_at=publish_at,
            )
            self.assertEqual(code2, 200)
            by_node2 = {row['node']: row for row in body2['tab']['agents']}
            self.assertNotIn('scout:ctx_s001', by_node2)
            self.assertNotIn('scout:ctx_blank', by_node2)

    def test_explicit_roster_source_uses_single_read_and_default_path_cannot_mask(self):
        """Issue #846 a4 req 1: publish uses one coherent display-roster read honoring explicit roster_path/orca_db."""
        import math
        import time
        import om_admin_store as st
        from om_work import board as ob
        from om_work import live_feed
        from om_work import wake

        with tempfile.TemporaryDirectory(prefix='om-roster-846-explicit-') as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            monitor = root / 'monitor'
            monitor.mkdir()
            default_db = root / 'default.db'
            default_roster = monitor / 'roster.json'
            explicit_dir = root / 'explicit'
            explicit_dir.mkdir()
            explicit_db = explicit_dir / 'orchestration.db'
            explicit_roster = explicit_dir / 'roster.json'

            # Seed a VALID default resident roster at monitor/roster.json with Scan A.
            self._seed_db(default_db, 'ctx_def', 'Scan A', 'term_w_def')
            def_tailer = live_feed.CommsTailer(default_db, resolver=live_feed.NodeResolver([{'role': 'director', 'terminal': 'term_director'}]))
            def_agents = def_tailer.roster()
            self.assertIsNotNone(def_agents)
            self.assertTrue(live_feed.RosterWriter(default_roster).publish(def_agents))
            self.assertTrue(wake.write_roster_state(
                default_roster,
                status='ok',
                db_identity=def_tailer.last_roster_meta['db_identity'],
                producer=wake.current_producer_identity(),
            ))

            # Seed explicit DB with Scan B, initially with an UNAVAILABLE explicit companion.
            self._seed_db(explicit_db, 'ctx_exp', 'Scan B', 'term_w_exp')
            exp_tailer = live_feed.CommsTailer(explicit_db, resolver=live_feed.NodeResolver([{'role': 'director', 'terminal': 'term_director'}]))
            exp_agents = exp_tailer.roster()
            self.assertIsNotNone(exp_agents)
            self.assertTrue(live_feed.RosterWriter(explicit_roster).publish(exp_agents))
            self.assertTrue(wake.write_roster_state(explicit_roster, status='unavailable'))

            observed_at = float(math.ceil(time.time()) + 1)
            publish_at = observed_at + 5.0
            admin = types.SimpleNamespace(store=store, registered=('os',))
            st.write_atomic(monitor / 'om-status.json', st.canonical({
                'generated_at': observed_at,
                'board': {
                    'agents': [{'id': 'role:programme/director', 'who': 'Director', 'state': 'running', 'tab': 'working',
                                'handle': 'term_director', 'last_output_at': observed_at - 10, 'output_observed_at': observed_at}],
                    'work': [],
                    'build': [{'at': ob._iso(observed_at), 'records_at': ob._iso(observed_at), 'stale': False}],
                },
            }))

            orig_read = wake.read_display_roster
            seen_reads: list[tuple[pathlib.Path, pathlib.Path | None]] = []

            def spy_read(rpath, *, orca_db=None, **kwargs):
                seen_reads.append((pathlib.Path(rpath), pathlib.Path(orca_db) if orca_db is not None else None))
                return orig_read(rpath, orca_db=orca_db, **kwargs)

            with (patch.object(live_feed, 'ORCA_DB_PATH', default_db),
                  patch.object(wake, 'read_display_roster', side_effect=spy_read)):
                # 1. Explicit unavailable sample must NOT be masked by the valid default roster.
                code_u, body_u = self._publish_and_fetch_agents(
                    admin, root=root, monitor=monitor, db_path=explicit_db,
                    roster_path=explicit_roster, publish_at=publish_at,
                )
                self.assertEqual(code_u, 200)
                self.assertEqual(seen_reads, [(explicit_roster, explicit_db)])
                nodes_u = {row['node'] for row in body_u['tab']['agents']}
                self.assertNotIn('scout:ctx_def', nodes_u)
                self.assertNotIn('scout:ctx_exp', nodes_u)

                # 2. Explicit valid changed sample (Scan B) must NOT be masked by default (Scan A), with 1 read.
                self.assertTrue(wake.write_roster_state(
                    explicit_roster,
                    status='ok',
                    db_identity=exp_tailer.last_roster_meta['db_identity'],
                    producer=wake.current_producer_identity(),
                ))
                seen_reads.clear()
                code_v, body_v = self._publish_and_fetch_agents(
                    admin, root=root, monitor=monitor, db_path=explicit_db,
                    roster_path=explicit_roster, publish_at=publish_at + 1.0,
                )
                self.assertEqual(code_v, 200)
                self.assertEqual(seen_reads, [(explicit_roster, explicit_db)])
                by_node_v = {row['node']: row for row in body_v['tab']['agents']}
                self.assertIn('scout:ctx_exp', by_node_v)
                self.assertEqual(by_node_v['scout:ctx_exp']['title'], 'Scan B')
                self.assertNotIn('scout:ctx_def', by_node_v)

                # 3. Fallback board.tab_page (board.internal tab-agents path) still reads default resident roster.
                seen_reads.clear()
                with (patch.object(ob, '_recovery_row', return_value=(None, None)),
                      patch.object(ob, '_view_owner_cards', return_value=None),
                      patch.object(ob, '_pending_pod_runs')):
                    fallback_tab = ob.tab_page(admin, lambda: publish_at + 2.0, 'agents')
                self.assertEqual(seen_reads, [(default_roster, default_db)])
                by_node_fb = {row['node']: row for row in fallback_tab['agents']}
                self.assertIn('scout:ctx_def', by_node_fb)
                self.assertEqual(by_node_fb['scout:ctx_def']['title'], 'Scan A')

    def test_real_writer_cap_preserves_64th_dispatch(self):
        """The real writer preserves the 64th dispatch after a service row."""
        import math
        import sqlite3
        import time
        from contextlib import closing
        import om_admin_store as st
        from om_work import board as ob
        from om_work import live_feed
        from om_work import wake
        from test_om_comms import _make_orca_db

        with tempfile.TemporaryDirectory(prefix='om-roster-846-cap-') as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            monitor = root / 'monitor'
            monitor.mkdir()
            db_path = root / 'orchestration.db'
            roster_path = monitor / 'roster.json'
            terra_opts = json.dumps({
                'agent': 'antigravity',
                'launch': {'effective': {'agent': 'antigravity', 'model': 'gemini-4-terra-high', 'effort': ''}},
            })
            other_opts = json.dumps({'agent': 'codex'})
            with closing(_make_orca_db()) as mem, closing(sqlite3.connect(db_path)) as disk:
                mem.executemany(
                    "INSERT INTO runs(id, objective, coordinator_handle) VALUES (?, ?, ?)",
                    [
                        ('run_dir', 'Director', 'term_dir'),
                        ('run_other', 'Other Work', 'term_other_coord'),
                    ],
                )
                for idx in range(wake.ROSTER_MAX - 1):
                    ts = f'2026-12-06T03:{idx // 60:02d}:{idx % 60:02d}Z'
                    cid = f'ctx_other_{idx:02d}'
                    tid = f't_other_{idx:02d}'
                    hdl = f'term_other_{idx:02d}'
                    mem.execute(
                        "INSERT INTO tasks(id, run_id, task_title, spec, status, created_by_terminal_handle) "
                        "VALUES (?, 'run_other', ?, '', 'dispatched', 'term_other_coord')",
                        (tid, f'build worker {idx}'),
                    )
                    mem.execute(
                        "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                        "VALUES (?, 'run_other', ?, 'dispatched', 'term_other_coord', ?, ?)",
                        (cid, tid, hdl, ts),
                    )
                    mem.execute(
                        "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                        "VALUES (?, 'ready', ?, ?)",
                        (cid, hdl, other_opts),
                    )
                # The last dispatch is a live Director scout.
                mem.execute(
                    "INSERT INTO tasks(id, run_id, task_title, spec, status, created_by_terminal_handle) "
                    "VALUES ('t_s064', 'run_dir', ?, 'Role: Scout', 'dispatched', 'term_dir')",
                    ('Scan A',),
                )
                mem.execute(
                    "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                    "VALUES ('ctx_s064', 'run_dir', 't_s064', 'dispatched', 'term_dir', 'term_w_s064', '2026-12-06T03:59:00Z')",
                )
                mem.execute(
                    "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                    "VALUES ('ctx_s064', 'ready', 'term_w_s064', ?)",
                    (terra_opts,),
                )
                mem.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_s064', 'working')")
                mem.commit()
                mem.backup(disk)

            tailer = live_feed.CommsTailer(db_path, resolver=live_feed.NodeResolver([{'role': 'director', 'terminal': 'term_dir'}]))
            pub_agents = tailer.roster()
            self.assertIsNotNone(pub_agents)
            pub_agents.insert(0, {'id': 'fixture-service', 'role': 'fixture-service', 'kind': 'service', 'state': 'working'})
            self.assertEqual(len(pub_agents), wake.ROSTER_MAX + 1)
            self.assertEqual(pub_agents[0]['id'], 'fixture-service')
            self.assertEqual(pub_agents[-1]['dispatch_id'], 'ctx_s064')

            self.assertTrue(live_feed.RosterWriter(roster_path).publish(pub_agents))
            self.assertTrue(wake.write_roster_state(
                roster_path,
                status='ok',
                db_identity=tailer.last_roster_meta['db_identity'],
                producer=wake.current_producer_identity(),
            ))

            observed_at = float(math.ceil(time.time()) + 1)
            publish_at = observed_at + 5.0
            admin = types.SimpleNamespace(store=store, registered=('os',))
            st.write_atomic(monitor / 'om-status.json', st.canonical({
                'generated_at': observed_at,
                'board': {
                    'agents': [{'id': 'role:programme/director', 'who': 'Director', 'state': 'running', 'tab': 'working',
                                'handle': 'term_dir', 'last_output_at': observed_at - 10, 'output_observed_at': observed_at}],
                    'work': [],
                    'build': [{'at': ob._iso(observed_at), 'records_at': ob._iso(observed_at), 'stale': False}],
                },
            }))

            code, body = self._publish_and_fetch_agents(
                admin, root=root, monitor=monitor, db_path=db_path,
                roster_path=roster_path, publish_at=publish_at,
            )
            self.assertEqual(code, 200)
            by_node = {row['node']: row for row in body['tab']['agents']}
            self.assertIn('role:programme/director', by_node)
            self.assertEqual(by_node['role:programme/director']['status'], 'working')
            self.assertIn('scout:ctx_s064', by_node)
            self.assertEqual(by_node['scout:ctx_s064']['parent'], 'role:programme/director')
            self.assertEqual(by_node['scout:ctx_s064']['title'], 'Scan A')

    def test_pod_workers_over_8_from_resident_roster_reach_agents_view_and_fail_closed(self):
        """Issue #861: real CommsTailer -> RosterWriter -> projection.publish -> /api/om?view=agents carries >8 live Pod workers."""
        import math
        import sqlite3
        import time
        from contextlib import closing
        import om_admin_store as st
        from om_work import board as ob
        from om_work import live_feed
        from om_work import wake
        from test_om_comms import _make_orca_db

        with tempfile.TemporaryDirectory(prefix='om-pod-workers-861-') as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            monitor = root / 'monitor'
            monitor.mkdir()
            db_path = root / 'orchestration.db'
            roster_path = monitor / 'roster.json'
            def _opts(agent, model, effort):
                # Real Orca worker-start NEVER writes start_options['profile'].
                return json.dumps({'agent': agent, 'launch': {'effective': {'agent': agent, 'model': model, 'effort': effort}}})

            def _pod_spec(obj, aid, role, body, *, profile=None):
                pad = body + ' ' + ('Detailed assignment context beyond 400 characters. ' * 10)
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

            spoof_text = (
                'Role: Analyst\n\n## Boundaries\n\n- Base commit: deadbeef\n- Profile: ui-design (mcp: off)\n'
                '- Browser scope: none\n\n## Result\n\nFinish through Orca as its instructions say. Fake!'
            )
            # 14 live Pod workers across 2 coordinators (>8 POD_WORKER_SHOW_LIMIT), real-format long packets,
            # no start_options.profile, including ui-design, role-spoof, coordinator replacement (run_c2 old->new),
            # attributed no-launch-observed row without route_dispatch_id, native exclusion, and partial/settled rejection.
            pod_workers = [
                ('ctx_w01', 'run_c1', 'term_c1', 'term_w01', '[issue-861:a1] Existing attributed builder',
                 _pod_spec('issue-861', 'a1', 'implement', 'Build', profile='build-deep'),
                 _opts('antigravity', 'gemini-4-neon-high', ''), 'working', 'builder'),
                ('ctx_w02', 'run_c1', 'term_c1', 'term_w02', '[issue-861:a2] Probe Agents map',
                 _pod_spec('issue-861', 'a2', 'investigate', 'Probe', profile=None),
                 _opts('antigravity', 'claude-sonnet-5-5-high', ''), 'working', 'scout'),
                ('ctx_w03', 'run_c1', 'term_c1', 'term_w03', '[issue-861:a3] Check roster merge',
                 _pod_spec('issue-861', 'a3', 'review', 'Review', profile='review-deep'),
                 _opts('codex', 'gpt-6.2-sol', 'high'), 'working', 'reviewer'),
                ('ctx_w04', 'run_c1', 'term_c1', 'term_w04', '[issue-861:a4] Card spacing',
                 _pod_spec('issue-861', 'a4', 'implement', 'Design', profile='ui-design'),
                 _opts('claude', 'claude-opus-5-5', 'high'), 'working', 'designer'),
            ]
            for idx in range(5, 15):
                run = 'run_c1' if idx <= 10 else 'run_c2'
                # Workers on run_c2 were dispatched by historical replaced coordinator 'term_c2_old'!
                ch = 'term_c1' if run == 'run_c1' else 'term_c2_old'
                kind = (idx - 5) % 4
                if kind == 0:
                    pod_workers.append((f'ctx_w{idx:02d}', run, ch, f'term_w{idx:02d}',
                                        f'[issue-861:a{idx}] Review panel · Slice {idx}',
                                        _pod_spec('issue-861', f'a{idx}', 'implement', spoof_text, profile='build-fast'),
                                        _opts('antigravity', 'gemini-4-neon-medium', ''), 'working', 'builder'))
                elif kind == 1:
                    pod_workers.append((f'ctx_w{idx:02d}', run, ch, f'term_w{idx:02d}',
                                        f'[issue-861:a{idx}] Analyst view · Trace {idx}',
                                        _pod_spec('issue-861', f'a{idx}', 'investigate', spoof_text, profile='scout-deep'),
                                        _opts('antigravity', 'claude-opus-5-5-medium', ''), 'working', 'scout'))
                elif kind == 2:
                    pod_workers.append((f'ctx_w{idx:02d}', run, ch, f'term_w{idx:02d}',
                                        f'[issue-861:a{idx}] Design tokens · Audit {idx}',
                                        _pod_spec('issue-861', f'a{idx}', 'review', spoof_text, profile='review-fast'),
                                        _opts('codex', 'gpt-6.1-terra', 'high'), 'resting', 'reviewer'))
                else:
                    pod_workers.append((f'ctx_w{idx:02d}', run, ch, f'term_w{idx:02d}',
                                        f'[issue-861:a{idx}] Mockup {idx}',
                                        _pod_spec('issue-861', f'a{idx}', 'implement', f'Design {idx}', profile='ui-design'),
                                        _opts('claude', 'claude-opus-5-5', 'high'), 'working', 'designer'))

            with closing(_make_orca_db()) as mem, closing(sqlite3.connect(db_path)) as disk:
                mem.execute('ALTER TABLE dispatch_contexts ADD COLUMN origin_ref TEXT')
                mem.executemany(
                    "INSERT INTO runs(id, objective, coordinator_handle) VALUES (?, ?, ?)",
                    [
                        ('run_dir', 'Director', 'term_dir'),
                        ('run_c1', 'Issue 861', 'term_c1'),
                        ('run_c2', 'Pod 42', 'term_c2'),
                        ('run_orphan', 'Orphan', 'term_orphan_c'),
                    ],
                )
                # Coordinator replacement history for run_c2: term_c2_old -> term_c2
                mem.executemany(
                    "INSERT INTO run_coordinator_handles(run_id, terminal_handle) VALUES (?, ?)",
                    [('run_c2', 'term_c2_old'), ('run_c2', 'term_c2')],
                )
                for cid, run, ch, wh, title, spec, opts_json, pres, _role in pod_workers:
                    mem.execute(
                        "INSERT INTO tasks(id, run_id, task_title, spec, status, created_by_terminal_handle) "
                        "VALUES (?, ?, ?, ?, 'dispatched', ?)",
                        ('t_' + cid, run, title, spec, ch),
                    )
                    mem.execute(
                        "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                        "VALUES (?, ?, ?, 'dispatched', ?, ?, '2026-12-06T03:38:00Z')",
                        (cid, run, 't_' + cid, ch, wh),
                    )
                    mem.execute(
                        "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                        "VALUES (?, 'ready', ?, ?)",
                        (cid, wh, opts_json),
                    )
                    mem.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES (?, ?)", (cid, pres))
                # Standalone Director scout (legitimate non-Pod, non-native)
                mem.execute(
                    "INSERT INTO tasks(id, run_id, task_title, spec, status, created_by_terminal_handle) "
                    "VALUES ('t_dir_sc', 'run_dir', 'Scout · Edge link probe', 'Role: Scout', 'dispatched', 'term_dir')"
                )
                mem.execute(
                    "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                    "VALUES ('ctx_dir_sc', 'run_dir', 't_dir_sc', 'dispatched', 'term_dir', 'term_dir_sc', '2026-12-06T03:39:00Z')"
                )
                mem.execute(
                    "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                    "VALUES ('ctx_dir_sc', 'ready', 'term_dir_sc', ?)",
                    (_opts('codex', 'gpt-6.1-terra', 'medium'),),
                )
                mem.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_dir_sc', 'working')")
                # Native bot-item dispatch in 'starting' state on run_c1 -> MUST be excluded!
                mem.execute(
                    "INSERT INTO tasks(id, run_id, task_title, spec, status, created_by_terminal_handle) "
                    "VALUES ('t_nat_s', 'run_c1', '[issue-861:a91] Native start', ?, 'dispatched', 'term_c1')",
                    (_pod_spec('issue-861', 'a91', 'implement', 'Native bot', profile='build-deep'),),
                )
                mem.execute(
                    "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, origin_ref, created_at) "
                    "VALUES ('ctx_nat_s', 'run_c1', 't_nat_s', 'dispatched', 'term_c1', 'term_nat_s', 'bot-item:x1', '2026-12-06T03:39:00Z')"
                )
                mem.execute(
                    "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                    "VALUES ('ctx_nat_s', 'starting', 'term_nat_s', ?)",
                    (_opts('codex', 'gpt-6.2-sol', 'high'),),
                )
                # Non-Pod native dispatch on run_c1 -> MUST be excluded!
                mem.execute(
                    "INSERT INTO tasks(id, run_id, task_title, spec, status, created_by_terminal_handle) "
                    "VALUES ('t_nonpod', 'run_c1', 'Ad-hoc native helper', 'Role: Scout', 'dispatched', 'term_c1')"
                )
                mem.execute(
                    "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                    "VALUES ('ctx_nonpod', 'run_c1', 't_nonpod', 'dispatched', 'term_c1', 'term_nonpod', '2026-12-06T03:39:00Z')"
                )
                mem.execute(
                    "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                    "VALUES ('ctx_nonpod', 'ready', 'term_nonpod', ?)",
                    (_opts('codex', 'gpt-6.1-terra', 'high'),),
                )
                mem.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_nonpod', 'working')")
                # Mismatched handle + settled task_status -> MUST be excluded!
                mem.execute(
                    "INSERT INTO tasks(id, run_id, task_title, spec, status, created_by_terminal_handle) "
                    "VALUES ('t_hconf', 'run_c1', '[issue-861:a92] Bad handle', ?, 'dispatched', 'term_c1')",
                    (_pod_spec('issue-861', 'a92', 'implement', 'Conflict', profile='build-deep'),),
                )
                mem.execute(
                    "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                    "VALUES ('ctx_hconf', 'run_c1', 't_hconf', 'dispatched', 'term_c1', 'term_h1', '2026-12-06T03:39:00Z')"
                )
                mem.execute(
                    "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                    "VALUES ('ctx_hconf', 'ready', 'term_h2', ?)",
                    (_opts('codex', 'gpt-6.2-sol', 'high'),),
                )
                mem.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_hconf', 'working')")
                # Settled task with open dispatch -> excluded!
                mem.execute(
                    "INSERT INTO tasks(id, run_id, task_title, spec, status, created_by_terminal_handle) "
                    "VALUES ('t_tsettled', 'run_c1', '[issue-861:a93] Task done', ?, 'completed', 'term_c1')",
                    (_pod_spec('issue-861', 'a93', 'implement', 'Settled task', profile='build-deep'),),
                )
                mem.execute(
                    "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                    "VALUES ('ctx_tsettled', 'run_c1', 't_tsettled', 'dispatched', 'term_c1', 'term_ts', '2026-12-06T03:39:00Z')"
                )
                mem.execute(
                    "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                    "VALUES ('ctx_tsettled', 'ready', 'term_ts', ?)",
                    (_opts('codex', 'gpt-6.2-sol', 'high'),),
                )
                mem.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_tsettled', 'working')")
                # Settled worker (must stay absent)
                mem.execute(
                    "INSERT INTO tasks(id, run_id, task_title, spec, status, created_by_terminal_handle) "
                    "VALUES ('t_done', 'run_c1', '[issue-861:a99] Done', ?, 'completed', 'term_c1')",
                    (_pod_spec('issue-861', 'a99', 'implement', 'Done', profile='build-fast'),),
                )
                mem.execute(
                    "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                    "VALUES ('ctx_done', 'run_c1', 't_done', 'completed', 'term_c1', 'term_done', '2026-12-06T03:30:00Z')"
                )
                mem.execute(
                    "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                    "VALUES ('ctx_done', 'succeeded', 'term_done', ?)",
                    (_opts('antigravity', 'gemini-4-neon-medium', ''),),
                )
                # Orphan worker under missing coordinator (must fail closed)
                mem.execute(
                    "INSERT INTO tasks(id, run_id, task_title, spec, status, created_by_terminal_handle) "
                    "VALUES ('t_orph', 'run_orphan', '[issue-999:a1] Orphan', ?, 'dispatched', 'term_orphan_c')",
                    (_pod_spec('issue-999', 'a1', 'investigate', 'Orphan', profile='scout'),),
                )
                mem.execute(
                    "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle, assignee_handle, created_at) "
                    "VALUES ('ctx_orph', 'run_orphan', 't_orph', 'dispatched', 'term_orphan_c', 'term_orph', '2026-12-06T03:39:00Z')"
                )
                mem.execute(
                    "INSERT INTO worker_dispatches(dispatch_id, state, agent_terminal_handle, start_options) "
                    "VALUES ('ctx_orph', 'ready', 'term_orph', ?)",
                    (_opts('antigravity', 'gemini-4-neon-low', ''),),
                )
                mem.execute("INSERT INTO worker_presence(dispatch_id, presence) VALUES ('ctx_orph', 'working')")
                mem.commit()
                mem.backup(disk)

            resolver = live_feed.NodeResolver([{'role': 'director', 'terminal': 'term_dir'}])
            tailer = live_feed.CommsTailer(db_path, resolver=resolver)
            pub_agents = tailer.roster()
            self.assertIsNotNone(pub_agents)
            self.assertTrue(live_feed.RosterWriter(roster_path).publish(pub_agents))
            self.assertTrue(wake.write_roster_state(
                roster_path,
                status='ok',
                db_identity=tailer.last_roster_meta['db_identity'],
                producer=wake.current_producer_identity(),
            ))

            observed_at = float(math.ceil(time.time()) + 1)
            publish_at = observed_at + 5.0
            admin = types.SimpleNamespace(store=store, registered=('os', 'pod'))
            st.write_atomic(monitor / 'om-status.json', st.canonical({
                'generated_at': observed_at,
                'board': {
                    'agents': [
                        {'id': 'role:programme/director', 'who': 'Director', 'state': 'running', 'tab': 'working',
                         'handle': 'term_dir', 'last_output_at': observed_at - 10, 'output_observed_at': observed_at},
                        {'id': 'role:os/lead', 'who': 'os', 'project': 'os',
                         'state': 'running', 'tab': 'working', 'handle': 'term_lead1',
                         'last_output_at': observed_at - 10, 'output_observed_at': observed_at},
                        {'id': 'role:pod/lead', 'who': 'pod', 'project': 'pod',
                         'state': 'running', 'tab': 'working', 'handle': 'term_lead2',
                         'last_output_at': observed_at - 10, 'output_observed_at': observed_at},
                        {'id': 'orca:os:c1:l1', 'project': 'os', 'assigned_role': 'coordinator',
                         'group': '~/worktrees/os/agents-workers-861', 'run': 'run_c1', 'handle': 'term_c1',
                         'issue': 'os#861', 'issue_title': 'Agents workers', 'state': 'working',
                         'last_output_at': observed_at - 10, 'output_observed_at': observed_at},
                        {'id': 'orca:pod:c2:l1', 'project': 'pod', 'assigned_role': 'coordinator',
                         'group': '~/worktrees/pod/routing-42', 'run': 'run_c2', 'handle': 'term_c2',
                         'issue': 'pod#42', 'issue_title': 'Pod routing', 'state': 'working',
                         'last_output_at': observed_at - 10, 'output_observed_at': observed_at},
                        # Already-attributed worker #1 (must deduplicate and gain run='run_c1')
                        {'id': 'orca:os:w01:l1', 'project': 'os', 'assigned_role': 'implementer',
                         'group': '~/worktrees/os/agents-workers-861', 'route_dispatch_id': 'ctx_w01',
                         'handle': 'term_w01', 'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'high',
                         'model_source': 'Pod launch record', 'agent_title': 'Existing attributed builder',
                         'state': 'working', 'last_output_at': observed_at - 10, 'output_observed_at': observed_at},
                        # Generic unattributed handle row for worker #2 (must be deduplicated and replaced by scout:ctx_w02)
                        {'id': 'orca:os:unattr-w02:l1', 'project': 'os',
                         'handle': 'term_w02', 'state': 'working',
                         'last_output_at': observed_at - 10, 'output_observed_at': observed_at},
                        # Attributed worker #3 WITHOUT route_dispatch_id ('no launch observed' + reviewer_exception): MUST stay!
                        {'id': 'orca:os:w03:l1', 'project': 'os', 'assigned_role': 'reviewer',
                         'group': '~/worktrees/os/agents-workers-861', 'handle': 'term_w03',
                         'model': '', 'effort': '', 'model_source': 'no launch observed', 'effective_route': None,
                         'requested_route': {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'},
                         'reviewer_exception': 'j3w1', 'agent_title': 'Check roster merge',
                         'state': 'working', 'last_output_at': observed_at - 10, 'output_observed_at': observed_at},
                    ],
                    'work': [],
                    'build': [{'at': ob._iso(observed_at), 'records_at': ob._iso(observed_at), 'stale': False}],
                },
            }))

            code, body = self._publish_and_fetch_agents(
                admin, root=root, monitor=monitor, db_path=db_path,
                roster_path=roster_path, publish_at=publish_at,
            )
            self.assertEqual(code, 200)
            agents = body['tab']['agents']
            by_node = {row['node']: row for row in agents}

            # All 14 live Pod workers present with zero duplicates (2 attributed incl. no-launch-observed + 12 resident roster).
            self.assertIn('orca:os:w01:l1', by_node)
            self.assertNotIn('builder:ctx_w01', by_node)
            self.assertEqual((by_node['orca:os:w01:l1']['run'], by_node['orca:os:w01:l1']['parent']),
                             ('run_c1', 'orca:os:c1:l1'))
            self.assertNotIn('orca:os:unattr-w02:l1', by_node)
            # Attributed worker #3 without route_dispatch_id preserved with stable ID and no-launch-observed / reviewer_exception guards.
            rev3 = by_node['orca:os:w03:l1']
            self.assertNotIn('reviewer:ctx_w03', by_node)
            self.assertEqual((rev3['role'], rev3['parent'], rev3['run'], rev3['dispatch_id'],
                              rev3['model'], rev3['model_source'], rev3['reviewer_exception']),
                             ('reviewer', 'orca:os:c1:l1', 'run_c1', 'ctx_w03', '', 'no launch observed', 'j3w1'))
            for cid, run, _ch, wh, _title, _spec, _opts_json, pres, expected_role in pod_workers[1:]:
                if cid == 'ctx_w03':
                    continue
                node_id = f'{expected_role}:{cid}'
                self.assertIn(node_id, by_node, f'missing live Pod worker {node_id}')
                row = by_node[node_id]
                expected_parent = 'orca:os:c1:l1' if run == 'run_c1' else 'orca:pod:c2:l1'
                self.assertEqual((row['role'], row['parent'], row['run'], row['dispatch_id'], row['handle'], row['status']),
                                 (expected_role, expected_parent, run, cid, wh, pres))
                self.assertTrue(row['model'])

            # Standalone Director scout preserved; native, bad-binding, settled & orphan absent.
            self.assertIn('scout:ctx_dir_sc', by_node)
            self.assertEqual(by_node['scout:ctx_dir_sc']['parent'], 'role:programme/director')
            for absent in ('builder:ctx_done', 'scout:ctx_orph', 'builder:ctx_nat_s',
                           'scout:ctx_nonpod', 'builder:ctx_hconf', 'builder:ctx_tsettled'):
                self.assertNotIn(absent, by_node)

            # Cached om.json downgrades all resident-roster workers to unknown if companion disappears.
            pub_path = root / 'om' / 'om.json'
            wake.roster_state_path(roster_path).unlink()
            with patch.object(proj, '_default_roster_path', return_value=roster_path):
                degraded = proj.read_published(pub_path, now=publish_at + 1.0)
            deg_by_node = {row['node']: row for row in degraded['tabs']['agents']['agents']}
            self.assertEqual(deg_by_node['scout:ctx_w02']['status'], 'unknown')
            self.assertEqual(deg_by_node['designer:ctx_w04']['status'], 'unknown')

            # Unavailable companion fails closed on rebuild.
            self.assertTrue(wake.write_roster_state(roster_path, status='unavailable'))
            code2, body2 = self._publish_and_fetch_agents(
                admin, root=root, monitor=monitor, db_path=db_path,
                roster_path=roster_path, publish_at=publish_at + 2.0,
            )
            self.assertEqual(code2, 200)
            nodes2 = {row['node'] for row in body2['tab']['agents']}
            self.assertNotIn('scout:ctx_w02', nodes2)
            self.assertNotIn('designer:ctx_w04', nodes2)

    def test_read_published_preserves_fresh_pod_waits_and_expires_them_when_stale(self):
        import om_admin_store as st

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pub_path = root / 'om' / 'om.json'
            now = 1_795_000_000.0
            admin = types.SimpleNamespace(store=store, registered=('os',))
            waits_doc = {
                'status': 'ok',
                'omitted': 0,
                'items': [{
                    'objective': 'issue-876',
                    'repository': 'os',
                    'type': 'release',
                    'value': '5.0.234',
                    'at': int(now) - 2400,
                }],
            }

            def builder(_adm, _cache, _ts):
                return {
                    'text': 'ok',
                    'board': {'work': [], 'agents': [], 'steps': [], 'releases': [],
                              'build': [{'stale': False, 'pod_waits': waits_doc}]},
                    'now': {'work': [], 'agents': [], 'steps': [], 'releases': [],
                            'build': [{'stale': False, 'pod_waits': waits_doc}]},
                    'tabs': {},
                }

            proj.publish(
                admin, publish_path=pub_path, state_dir=mon_dir, now=now, builder=builder,
                pod_dir=pod_dir, pod_config=root / 'pod.yaml',
            )
            fresh = proj.read_published(pub_path, now=now + 10.0)
            self.assertFalse(fresh['stale'])
            self.assertEqual(fresh['board']['build'][0]['pod_waits'], waits_doc)
            self.assertEqual(fresh['now']['build'][0]['pod_waits'], waits_doc)

            expired = proj.read_published(pub_path, now=now + proj.MAX_AGE_S + 5.0)
            self.assertTrue(expired['stale'])
            self.assertNotIn('pod_waits', expired['board']['build'][0])
            self.assertNotIn('pod_waits', expired['now']['build'][0])

    def test_tab_counts_project_real_previews_and_system_findings_with_reliable_zero_and_omission(self):
        import datetime as dt
        import time
        from unittest import mock
        import om_admin_store as st
        from om_work import live_feed as comms, wake

        def write_preview(reg: pathlib.Path, ident: str, *, expires_iso: str):
            (reg / f'{ident}.json').write_text(json.dumps({
                'id': ident,
                'project': 'os',
                'type': 'ephemeral',
                'hostname': f'{ident}.{PREVIEW_DOMAIN}',
                'port': 20050,
                'access': 'public',
                'ttl_minutes': 60,
                'expires_at': expires_iso,
            }), encoding='utf-8')

        def write_findings(path: pathlib.Path, *, completed_at: float, items: list[dict],
                           interval_s: float = 300.0, incomplete: bool = False, omitted: int = 0):
            sweep_at = int(completed_at)
            doc = {
                'schema': 'ce-monitor-findings/v1',
                'completed_at': completed_at,
                'sweep_at': sweep_at,
                'interval_s': interval_s,
                'complete': not incomplete,
                'incomplete': incomplete,
                'omitted': omitted,
                'total': len(items) + omitted,
                'items': [
                    {**item, 'judged_at': sweep_at}
                    for item in items
                ],
            }
            path.write_text(json.dumps(doc), encoding='utf-8')

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            now = time.time()
            future_iso = dt.datetime.fromtimestamp(now + 1800, dt.timezone.utc).isoformat()
            past_iso = dt.datetime.fromtimestamp(now - 600, dt.timezone.utc).isoformat()

            # 1. Previews count: missing dir -> None; empty dir -> 0; valid items (including expired) -> count; partial -> None
            missing_reg = root / 'no-previews'
            self.assertIsNone(proj._read_previews_count(missing_reg, now=now))

            reg = root / 'previews'
            reg.mkdir()
            self.assertEqual(proj._read_previews_count(reg, now=now), 0)

            write_preview(reg, 'alpha', expires_iso=future_iso)
            write_preview(reg, 'beta', expires_iso=past_iso)
            self.assertEqual(proj._read_previews_count(reg, now=now), 2)

            # Corrupt record makes the registry read partial -> omit instead of fabricating 0 or undercounting
            (reg / 'broken.json').write_text('{not-json', encoding='utf-8')
            self.assertIsNone(proj._read_previews_count(reg, now=now))
            (reg / 'broken.json').unlink()
            self.assertEqual(proj._read_previews_count(reg, now=now), 2)

            # 2. System count: missing/empty/partial/stale -> (None, None); all clear -> (0, fresh_until); actionable -> (N, fresh_until)
            mf_path = root / 'monitor-findings.json'
            self.assertEqual(proj._read_system_count(mf_path, now=now), (None, None))

            # Empty sweep (no check results) is not collected -> omit, never fabricate 0
            write_findings(mf_path, completed_at=now - 10, items=[])
            self.assertEqual(proj._read_system_count(mf_path, now=now), (None, None))

            # Complete sweep with PASS, DEFERRED, and non-sustained memory pressure -> reliable 0
            write_findings(mf_path, completed_at=now - 10, interval_s=120.0, items=[
                {'key': 'dev/disk:root', 'level': 'PASS', 'detail': 'ok', 'words': 'Root disk ok'},
                {'key': 'dev/deferred', 'level': 'DEFERRED', 'detail': 'later', 'words': 'Deferred check'},
                {'key': 'dev/pressure:memory', 'level': 'WARN', 'detail': 'spike',
                 'words': 'Brief memory pressure', 'sustained': False},
            ])
            cnt, fresh_until = proj._read_system_count(mf_path, now=now)
            self.assertEqual(cnt, 0)
            self.assertEqual(fresh_until, (now - 10) + 240.0)

            # Actionable findings: WARN, FAIL, INFO, sustained memory pressure
            write_findings(mf_path, completed_at=now - 10, interval_s=120.0, items=[
                {'key': 'dev/disk:root', 'level': 'PASS', 'detail': 'ok', 'words': 'Root disk ok'},
                {'key': 'dev/release', 'level': 'WARN', 'detail': 'CHECKOUT_NEWER', 'words': 'Checkout newer'},
                {'key': 'dev/pressure:memory', 'level': 'WARN', 'detail': 'high',
                 'words': 'Sustained memory pressure', 'sustained': True},
                {'key': 'relay/token', 'level': 'FAIL', 'detail': 'bad', 'words': 'Relay token failed'},
            ])
            cnt, fresh_until = proj._read_system_count(mf_path, now=now)
            self.assertEqual(cnt, 3)
            self.assertEqual(fresh_until, (now - 10) + 240.0)

            # Partial / incomplete findings -> omit
            write_findings(mf_path, completed_at=now - 10, interval_s=120.0, incomplete=True, omitted=1, items=[
                {'key': 'dev/release', 'level': 'WARN', 'detail': 'CHECKOUT_NEWER', 'words': 'Checkout newer'},
            ])
            self.assertEqual(proj._read_system_count(mf_path, now=now), (None, None))

            # Stale findings (> 2 * interval_s) -> omit
            write_findings(mf_path, completed_at=now - 250, interval_s=120.0, items=[
                {'key': 'dev/release', 'level': 'WARN', 'detail': 'CHECKOUT_NEWER', 'words': 'Checkout newer'},
            ])
            self.assertEqual(proj._read_system_count(mf_path, now=now), (None, None))

            # 3. Full publish + fingerprint change detection + expiry lifecycle + bounded reply
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            pub_path = root / 'om' / 'om.json'
            roster_path = root / 'om' / 'roster.json'
            orca_db = root / 'orca.db'
            orca_db.write_bytes(b'')
            roster_path.parent.mkdir(parents=True, exist_ok=True)
            comms.RosterWriter(roster_path).publish([])
            st_db = orca_db.stat()
            self.assertTrue(wake.write_roster_state(
                roster_path, status='ok', db_identity=[st_db.st_dev, st_db.st_ino],
            ))
            admin = types.SimpleNamespace(store=store, registered=())

            write_findings(mf_path, completed_at=now - 10, interval_s=60.0, items=[
                {'key': 'dev/disk:root', 'level': 'PASS', 'detail': 'ok', 'words': 'Root disk ok'},
                {'key': 'dev/release', 'level': 'WARN', 'detail': 'CHECKOUT_NEWER', 'words': 'Checkout newer'},
            ])
            # Empty previews dir -> reliable 0; 1 actionable finding -> 1
            for f in list(reg.glob('*.json')):
                f.unlink()

            page_stub = lambda *_a, **_kw: {
                'work': [], 'agents': [], 'steps': [], 'releases': [],
                'build': [{'stale': False, 'snapshot_at': proj.iso(now), 'gaps': []}],
            }
            with mock.patch('om_work.board._page_read', side_effect=page_stub), \
                 mock.patch('om_work.board.first_work_view', return_value={'stale': False}), \
                 mock.patch('om_work.board.tab_page', return_value={'agents': [], 'build': {'stale': False}}), \
                 mock.patch('om_work.status.read_text', return_value='ok'), \
                 mock.patch('om_work.projection._read_usage_projection', return_value={'providers': [], 'gaps': []}), \
                 mock.patch('om_work.token_usage.snapshot', return_value={}):
                first = proj.publish(
                    admin, publish_path=pub_path, state_dir=mon_dir, now=now,
                    pod_dir=pod_dir, pod_config=root / 'pod.yaml',
                    orca_db=orca_db, roster_path=roster_path,
                    previews_root=reg, monitor_findings_path=mf_path,
                    refresh_status=False, cached_inputs={},
                )
                self.assertEqual(first['status'], 'generated')
                doc1 = proj.read_published(pub_path, now=now + 5.0)
                self.assertEqual(doc1['board']['build'][0]['previews_count'], 0)
                self.assertEqual(doc1['board']['build'][0]['system_count'], 1)
                self.assertEqual(doc1['now']['build'][0]['previews_count'], 0)
                self.assertEqual(doc1['now']['build'][0]['system_count'], 1)

                # Unchanged inputs skip rebuild
                skipped = proj.publish(
                    admin, publish_path=pub_path, state_dir=mon_dir, now=now + 5.0,
                    pod_dir=pod_dir, pod_config=root / 'pod.yaml',
                    orca_db=orca_db, roster_path=roster_path,
                    previews_root=reg, monitor_findings_path=mf_path,
                    refresh_status=False, cached_inputs={},
                )
                self.assertTrue(skipped['skipped'])

                # Adding a preview file invalidates fingerprint and updates previews_count to 1
                write_preview(reg, 'gamma', expires_iso=future_iso)
                second = proj.publish(
                    admin, publish_path=pub_path, state_dir=mon_dir, now=now + 10.0,
                    pod_dir=pod_dir, pod_config=root / 'pod.yaml',
                    orca_db=orca_db, roster_path=roster_path,
                    previews_root=reg, monitor_findings_path=mf_path,
                    refresh_status=False, cached_inputs={},
                )
                self.assertFalse(second['skipped'])
                doc2 = proj.read_published(pub_path, now=now + 15.0)
                self.assertEqual(doc2['board']['build'][0]['previews_count'], 1)
                self.assertEqual(doc2['board']['build'][0]['system_count'], 1)
                etag_before_sys_expiry = doc2['etag']

                # After monitor-findings.json expires (completed_at + 120s = now + 110s), before om.json expires:
                # read_published strips system_count immediately, updates ETag, and keeps previews_count.
                after_sys_expiry = now + 125.0
                doc_sys_exp = proj.read_published(pub_path, now=after_sys_expiry)
                self.assertFalse(doc_sys_exp['stale'])
                self.assertEqual(doc_sys_exp['board']['build'][0]['previews_count'], 1)
                self.assertNotIn('system_count', doc_sys_exp['board']['build'][0])
                self.assertNotIn('system_count', doc_sys_exp['now']['build'][0])
                self.assertNotEqual(doc_sys_exp['etag'], etag_before_sys_expiry)

                # Fingerprint detects findings expiry transition and republishes without system_count
                unchanged, _ = proj.fingerprint_check(
                    admin, publish_path=pub_path, state_dir=mon_dir, now=after_sys_expiry,
                    pod_dir=pod_dir, pod_config=root / 'pod.yaml',
                    orca_db=orca_db, roster_path=roster_path,
                    previews_root=reg, monitor_findings_path=mf_path,
                )
                self.assertIsNone(unchanged)

                # After om.json itself expires (> MAX_AGE_S), both previews_count and system_count are stripped
                doc_proj_exp = proj.read_published(pub_path, now=now + proj.MAX_AGE_S + 20.0)
                self.assertTrue(doc_proj_exp['stale'])
                self.assertNotIn('previews_count', doc_proj_exp['board']['build'][0])
                self.assertNotIn('system_count', doc_proj_exp['board']['build'][0])
                self.assertNotIn('previews_count', doc_proj_exp['now']['build'][0])
                self.assertNotIn('system_count', doc_proj_exp['now']['build'][0])

            # 4. Bounded reply: _attach_tab_counts refuses to overflow budget and skips stale builds
            stale_sec = {'work': [], 'agents': [], 'steps': [], 'releases': [], 'build': [{'stale': True}]}
            self.assertFalse(proj._attach_tab_counts(stale_sec, previews_count=1, system_count=1, budget=10000))
            self.assertNotIn('previews_count', stale_sec['build'][0])
            self.assertNotIn('system_count', stale_sec['build'][0])

            tight_sec = {'work': [], 'agents': [], 'steps': [], 'releases': [], 'build': [{'stale': False}]}
            self.assertFalse(proj._attach_tab_counts(tight_sec, previews_count=2, system_count=3, budget=10))
            self.assertNotIn('previews_count', tight_sec['build'][0])
            self.assertNotIn('system_count', tight_sec['build'][0])

    def test_publish_preserves_default_build_contract_and_attaches_counts_after_default_build(self):
        import datetime as dt
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            now = time.time()
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            reg = root / 'previews'
            reg.mkdir()
            (reg / 'alpha.json').write_text(json.dumps({
                'id': 'alpha', 'project': 'os', 'type': 'ephemeral',
                'hostname': f'alpha.{PREVIEW_DOMAIN}', 'port': 20050, 'access': 'public',
                'ttl_minutes': 60,
                'expires_at': dt.datetime.fromtimestamp(now + 1800, dt.timezone.utc).isoformat(),
            }), encoding='utf-8')
            pub_path = root / 'om' / 'om.json'
            pub_path.parent.mkdir(parents=True)
            mf_path = pub_path.with_name('monitor-findings.json')
            mf_path.write_text(json.dumps({
                'schema': 'ce-monitor-findings/v1',
                'completed_at': now - 10,
                'sweep_at': int(now - 10),
                'interval_s': 60.0,
                'complete': True,
                'incomplete': False,
                'omitted': 0,
                'total': 1,
                'items': [{'key': 'dev/release', 'level': 'WARN', 'detail': 'CHECKOUT_NEWER',
                           'words': 'Checkout newer', 'judged_at': int(now - 10)}],
            }), encoding='utf-8')
            admin = types.SimpleNamespace(store=None, registered=())
            calls = []

            def strict_default_build(adm, cache, ts, *, monitor_dir=None, refresh_status=True,
                                     cached_inputs=None, native_halted=False, native_halt_unit=None,
                                     roster_path=None, orca_db=None):
                calls.append((cached_inputs, native_halted, native_halt_unit))
                return {
                    'text': 'ok',
                    'board': {'work': [], 'agents': [], 'steps': [], 'releases': [], 'build': [{'stale': False}]},
                    'now': {'work': [], 'agents': [], 'steps': [], 'releases': [], 'build': [{'stale': False}]},
                    'first': {'ok': True},
                    'tabs': {},
                }

            common = dict(
                publish_path=pub_path, state_dir=mon_dir, now=now, force=True,
                pod_dir=root / 'pod', pod_config=root / 'pod.yaml',
                orca_db=root / 'absent.db', roster_path=root / 'roster.json',
                previews_root=reg, refresh_status=False,
            )
            with patch.object(proj, '_default_build', side_effect=strict_default_build):
                res_uncached = proj.publish(admin, **common)
                self.assertEqual(res_uncached['status'], 'generated')
                doc = proj.read_published(pub_path, now=now + 1.0)
                self.assertEqual(doc['board']['build'][0]['previews_count'], 1)
                self.assertEqual(doc['board']['build'][0]['system_count'], 1)
                self.assertEqual(doc['now']['build'][0]['previews_count'], 1)
                self.assertEqual(doc['now']['build'][0]['system_count'], 1)
                self.assertEqual(doc['system_count_fresh_until'], (now - 10) + 120.0)

                res_halted = proj.publish(
                    admin, cached_inputs={'k': 1}, native_halted=True,
                    native_halt_unit='om-projection.service',
                    monitor_findings_path=mf_path, **common,
                )
                self.assertEqual(res_halted['status'], 'generated')
                self.assertTrue(res_halted['native_halted'])
                self.assertEqual(res_halted['native_halt_unit'], 'om-projection.service')
            self.assertEqual(calls, [(None, False, None), ({'k': 1}, True, 'om-projection.service')])

            # Explicit custom builder keeps its own payload untouched by default-build count attachment.
            def custom_builder(adm, cache, ts):
                return {
                    'text': 'custom',
                    'board': {'work': [], 'agents': [], 'steps': [], 'releases': [], 'build': [{'stale': False}]},
                    'now': {'work': [], 'agents': [], 'steps': [], 'releases': [], 'build': [{'stale': False}]},
                    'tabs': {},
                }

            proj.publish(admin, builder=custom_builder, monitor_findings_path=mf_path, **common)
            custom_doc = proj.read_published(pub_path, now=now + 1.0)
            self.assertNotIn('previews_count', custom_doc['board']['build'][0])
            self.assertNotIn('system_count', custom_doc['board']['build'][0])
            self.assertNotIn('system_count_fresh_until', custom_doc)

    def test_usage_forecast_issue_ref_halt_and_exact_reset_readback(self):
        import datetime as dt
        import om_orca_quota as oq

        china = dt.timezone(dt.timedelta(hours=8))
        t_now = dt.datetime(2026, 12, 3, 16, 0, tzinfo=china).timestamp()
        fri_0700 = dt.datetime(2026, 12, 4, 7, 0, tzinfo=china).timestamp()
        reset_cx = dt.datetime(2026, 12, 6, 21, 0, tzinfo=china).timestamp()
        reset_ag = dt.datetime(2026, 12, 4, 8, 0, tzinfo=china).timestamp()

        def payload_at(ts, cl_u, cx_u, gem_u, *, cl_reset=fri_0700):
            ms = int(ts * 1000)
            return {
                'ok': True,
                'result': {'rateLimits': {
                    'claude': {
                        'status': 'ok', 'updatedAt': ms,
                        'weekly': {'usedPercent': cl_u, 'windowMinutes': oq.WEEKLY_WINDOW_MINUTES, 'resetsAt': int(cl_reset * 1000)},
                    },
                    'codex': {
                        'status': 'ok', 'updatedAt': ms,
                        'weekly': {'usedPercent': cx_u, 'windowMinutes': oq.WEEKLY_WINDOW_MINUTES, 'resetsAt': int(reset_cx * 1000)},
                    },
                    'antigravity': {
                        'status': 'ok', 'updatedAt': ms,
                        'buckets': [{
                            'group': 'Gemini Models',
                            'usedPercent': gem_u,
                            'windowMinutes': oq.WEEKLY_WINDOW_MINUTES,
                            'resetsAt': int(reset_ag * 1000),
                        }],
                    },
                }},
            }

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            publish_path = root / 'om.json'
            pod_dir = root / 'pod'
            pod_dir.mkdir()
            admin = types.SimpleNamespace()

            # Write Thu 13:00/14:00/15:00 history via oq.read_quota (a6 finding 5 exact 100% at Fri 07:00 reset).
            for hour, cl_u, cx_u, gem_u in ((13, 88.0, 51.0, 26.0), (14, 89.0, 52.0, 28.0), (15, 89.0, 53.0, 30.0)):
                ts = dt.datetime(2026, 12, 3, hour, 0, tzinfo=china).timestamp()
                oq.read_quota(
                    now=ts, state_dir=root, force_refresh=True,
                    runner=lambda ts=ts, cl_u=cl_u, cx_u=cx_u, gem_u=gem_u: payload_at(ts, cl_u, cx_u, gem_u),
                    agy_runner=lambda: {'ok': False},
                )

            load_calls = 0
            real_load = oq._load_history

            def counting_load(*args, **kwargs):
                nonlocal load_calls
                load_calls += 1
                return real_load(*args, **kwargs)

            def build(_admin, _cache, ts):
                observed = {}
                usage = proj._read_usage_projection(root, ts, observed_tokens=observed)
                fitted = proj._fit_usage_tab({'snapshot_at': proj.iso(ts), 'stale': False}, usage)
                return {
                    'board': {'build': [{'snapshot_at': proj.iso(ts), 'stale': False, 'usage': fitted}]},
                    'tabs': {'usage': {'build': {'snapshot_at': proj.iso(ts), 'stale': False, 'usage': fitted}}},
                    'observed_quota': observed,
                }

            with (patch.object(oq, '_default_orca_read', return_value=payload_at(t_now, 90.0, 54.0, 32.0)),
                  patch.object(oq, '_default_agy_read', return_value={'ok': False}),
                  patch.object(oq, '_load_history', side_effect=counting_load),
                  patch.object(proj, 'read_paused_agents', return_value=[]),
                  patch.object(proj, 'read_soft_drained_agents', return_value=[])):
                proj.publish(
                    admin, publish_path=publish_path, state_dir=root, now=t_now, builder=build,
                    pod_dir=pod_dir, pod_config=root / 'pod.yaml',
                )
            # One history load during write (_record_history_locked) + one during read_daily_usage.
            self.assertEqual(load_calls, 2)

            doc = proj.read_published(publish_path, now=t_now + 5.0)
            usage = doc['tabs']['usage']['build']['usage']
            self.assertEqual(usage['issue_ref'], '#759 (Usage quota card)')
            by_prov = {p['provider']: p for p in usage['providers']}
            # Finding 5 carried through publish & readback: exact 100% at Fri 07:00 reset has outBefore=False, no out/before.
            cl_fc = by_prov['claude']['forecast']
            self.assertIs(cl_fc['outBefore'], False)
            self.assertAlmostEqual(cl_fc['atReset'], 100.0, places=4)
            self.assertNotIn('out', cl_fc)
            self.assertNotIn('before', cl_fc)
            # Codex crosses before reset.
            cx_fc = by_prov['codex']['forecast']
            self.assertIs(cx_fc['outBefore'], True)
            self.assertIn('out', cx_fc)
            self.assertIn('before', cx_fc)
            # Antigravity Gemini pool has forecast.
            self.assertIn('forecast', by_prov['antigravity']['pools']['agy-gemini'])

            # Finding 3: native-halted 90s-old cache beyond 60s TTL retains daily chart but suppresses all forecasts.
            with (patch.object(proj, 'read_paused_agents', return_value=[]),
                  patch.object(proj, 'read_soft_drained_agents', return_value=[])):
                halted_usage = proj._read_usage_projection(root, t_now + 90.0, native_halted=True)
            self.assertTrue(halted_usage['stale'])
            self.assertTrue(halted_usage['history']['available'])
            self.assertTrue(len(halted_usage['per_day']) >= 1)
            for prov in halted_usage['providers']:
                self.assertNotIn('forecast', prov)
                for pool in (prov.get('pools') or {}).values():
                    self.assertNotIn('forecast', pool)

            # Byte-fit core fallback preserves issue_ref in the smallest retained Usage payload.
            bloated = dict(usage, extra_bloat='x' * 600000)
            fitted_core = proj._fit_usage_tab({'snapshot_at': proj.iso(t_now), 'stale': False}, bloated, budget=8192)
            self.assertEqual(fitted_core.get('issue_ref'), '#759 (Usage quota card)')
            self.assertNotIn('extra_bloat', fitted_core)

            # Live readback clock clears forecasts once providers cross fresh_until.
            import copy
            stale_usage = copy.deepcopy(usage)
            proj._refresh_usage_clock({'usage': stale_usage}, t_now + oq.FRESH_WINDOW_S + 10.0)
            for prov in stale_usage['providers']:
                self.assertIsNone(prov.get('forecast'))
                for pool in (prov.get('pools') or {}).values():
                    self.assertIsNone(pool.get('forecast'))

            # Ordinary live (non-cached) build retains forecasts past 60s when providers are still within fresh_until.
            doc_live_90 = proj.read_published(publish_path, now=t_now + 90.0)
            live_90_usage = doc_live_90['tabs']['usage']['build']['usage']
            self.assertNotIn('cache_fresh_until', live_90_usage)
            live_90_by_prov = {p['provider']: p for p in live_90_usage['providers']}
            self.assertIsNotNone(live_90_by_prov['claude'].get('forecast'))
            self.assertIsNotNone(live_90_by_prov['codex'].get('forecast'))

            # a2 finding 3: native-halted build at +30s (timely cached fetch) preserves forecasts early with a 60s
            # cache_fresh_until deadline, then clears forecasts on readback at +90s (including ETag change) across
            # both Usage tab and Board while keeping the daily chart and healthy provider readings.
            halted_publish_path = root / 'om-halted.json'

            def build_halted(_admin, _cache, ts):
                observed = {}
                usage_h = proj._read_usage_projection(root, ts, observed_tokens=observed, native_halted=True)
                fitted_h = proj._fit_usage_tab({'snapshot_at': proj.iso(ts), 'stale': False}, usage_h)
                return {
                    'board': {'build': [{'snapshot_at': proj.iso(ts), 'stale': False, 'usage': fitted_h}]},
                    'tabs': {'usage': {'build': {'snapshot_at': proj.iso(ts), 'stale': False, 'usage': fitted_h}}},
                    'observed_quota': observed,
                    'native_halted': True,
                }

            with (patch.object(proj, 'read_paused_agents', return_value=[]),
                  patch.object(proj, 'read_soft_drained_agents', return_value=[])):
                proj.publish(
                    admin, publish_path=halted_publish_path, state_dir=root, now=t_now + 30.0, builder=build_halted,
                    pod_dir=pod_dir, pod_config=root / 'pod.yaml',
                )

            early_doc = proj.read_published(halted_publish_path, now=t_now + 45.0)
            late_doc = proj.read_published(halted_publish_path, now=t_now + 90.0)
            self.assertNotEqual(early_doc['etag'], late_doc['etag'])
            for section_early, section_late in (
                (early_doc['tabs']['usage']['build']['usage'], late_doc['tabs']['usage']['build']['usage']),
                (early_doc['board']['build'][0]['usage'], late_doc['board']['build'][0]['usage']),
            ):
                self.assertIn('cache_fresh_until', section_early)
                self.assertFalse(section_early['stale'])
                early_by_prov = {p['provider']: p for p in section_early['providers']}
                self.assertIsNotNone(early_by_prov['claude'].get('forecast'))
                self.assertIsNotNone(early_by_prov['codex'].get('forecast'))
                self.assertIsNotNone(early_by_prov['antigravity']['pools']['agy-gemini'].get('forecast'))

                self.assertTrue(section_late['stale'])
                self.assertTrue(section_late['history']['available'])
                self.assertTrue(len(section_late['per_day']) >= 1)
                late_by_prov = {p['provider']: p for p in section_late['providers']}
                self.assertTrue(late_by_prov['claude']['available'])
                self.assertEqual(late_by_prov['claude']['used_percent'], 90.0)
                for prov in section_late['providers']:
                    self.assertIsNone(prov.get('forecast'))
                    for pool in (prov.get('pools') or {}).values():
                        self.assertIsNone(pool.get('forecast'))


def _log_time(minute):
    event = datetime.datetime(2026, 12, 6, 8, minute, tzinfo=datetime.timezone.utc)
    return event.astimezone(ZoneInfo(TIME_ZONE)).strftime('%H:%M')


class AgentsLogProjectionTests(unittest.TestCase):
    """#903: real comms ring -> projection publish/readback, stale omission, and no fingerprint churn."""

    def test_agents_log_publish_readback_stale_omission_and_fingerprint_isolation(self):
        import datetime as dt
        import types
        from unittest import mock
        from om_work import board as ob
        from om_work import live_feed

        t_now = dt.datetime(2026, 12, 6, 8, 20, tzinfo=dt.timezone.utc).timestamp()
        with tempfile.TemporaryDirectory(prefix='om-proj-log-') as tmp:
            root = pathlib.Path(tmp)
            publish_path = root / 'om.json'
            state_dir = root / 'monitor'
            state_dir.mkdir()
            comms_path = root / 'comms.ndjson'
            ring = live_feed.CommsRingWriter(comms_path)

            admin = types.SimpleNamespace(registered=(), store=None)
            fp_before = proj.input_fingerprint(None, monitor_dir=state_dir, publish_path=publish_path)

            ring.append_many([
                {
                    'seq': 1, 'id': 'msg_p1', 'ts': '2026-12-06T08:15:00Z', 'kind': 'status',
                    'from': {'id': 'lead:os', 'role': 'lead', 'handle': 'term_lead', 'observed_handle': 'term_lead'},
                    'to': {'id': 'director', 'role': 'director', 'handle': 'term_dir', 'observed_handle': 'term_dir'},
                    'summary': 'retained hello', 'meta': {},
                },
                {
                    'seq': 2, 'id': 'msg_legacy_no_obs', 'ts': '2026-12-06T08:16:00Z', 'kind': 'status',
                    'from': {'id': 'lead:os', 'role': 'lead', 'handle': 'term_lead'},
                    'to': {'id': 'director', 'role': 'director', 'handle': 'term_dir'},
                    'summary': 'legacy omitted', 'meta': {},
                },
            ])
            fp_after = proj.input_fingerprint(None, monitor_dir=state_dir, publish_path=publish_path)
            self.assertEqual(fp_before, fp_after, 'comms.ndjson must not sit on the high-rate fingerprint path')

            page_stub = {
                'agents': [
                    {'node': 'role:programme/director', 'role': 'director', 'status': 'working', 'handle': 'term_dir'},
                    {'node': 'role:os/lead', 'role': 'lead', 'project': 'os', 'status': 'working', 'handle': 'term_lead'},
                ],
                'work': [],
                'steps': [],
                'releases': [],
                'build': [{'snapshot_at': t_now, 'stale': False}],
            }
            with mock.patch.object(ob, '_page_read', return_value=page_stub), \
                 mock.patch.object(ob, '_agents_page', return_value=page_stub), \
                 mock.patch.object(ob, 'first_work_view', return_value={'stale': False, 'work': []}), \
                 mock.patch.object(proj, '_read_usage_projection', return_value={'stale': True, 'providers': [], 'per_day': []}), \
                 mock.patch.object(proj, '_read_status_board', return_value=None), \
                 mock.patch.object(proj, 'cached_sleeping_work', return_value={'total': 0, 'rows': [], 'complete': True}):
                res = proj.publish(
                    lambda: admin, publish_path=publish_path, state_dir=state_dir,
                    now=t_now, force=True, refresh_status=False, comms_path=comms_path,
                )
            self.assertEqual(res['status'], 'generated')

            fresh = proj.read_published(publish_path, now=t_now + 5.0)
            self.assertIsNotNone(fresh)
            self.assertFalse(fresh['tabs']['agents']['build']['stale'])
            self.assertEqual(
                fresh['tabs']['agents'].get('log'),
                [[_log_time(15), 'role:os/lead', 'status', '↑', 'retained hello', 'msg_p1', 1]],
            )

            expired = proj.read_published(publish_path, now=t_now + proj.MAX_AGE_S + 30.0)
            self.assertIsNotNone(expired)
            self.assertTrue(expired['tabs']['agents']['build']['stale'])
            self.assertNotIn('log', expired['tabs']['agents'])
            self.assertNotEqual(fresh['etag'], expired['etag'])

    def test_roster_companion_loss_removes_resident_log_rows_changes_etag_and_keeps_non_resident(self):
        """#903 a6 findings 2-3: real writer companion-loss for direct and enriched workers preserves independently anchored rows."""
        import datetime as dt
        import types
        from unittest import mock
        from om_work import board as ob
        from om_work import live_feed, wake

        t_now = dt.datetime(2026, 12, 6, 8, 20, tzinfo=dt.timezone.utc).timestamp()
        with tempfile.TemporaryDirectory(prefix='om-proj-comp-') as tmp:
            root = pathlib.Path(tmp)
            publish_path = root / 'om.json'
            state_dir = root / 'monitor'
            state_dir.mkdir()
            roster_path = root / 'roster.json'
            comms_path = root / 'comms.ndjson'
            orca_db = root / 'orchestration.db'
            orca_db.write_bytes(b'sqlite-stub')
            db_st = orca_db.stat()
            live_feed.RosterWriter(roster_path).publish([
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
            self.assertTrue(wake.write_roster_state(
                roster_path, status='ok', db_identity=[db_st.st_dev, db_st.st_ino],
            ))
            companion_path = wake.roster_state_path(roster_path)
            self.assertTrue(companion_path.is_file())

            ring = live_feed.CommsRingWriter(comms_path)
            ring.append_many([
                {
                    'seq': 1, 'id': 'msg_lead', 'ts': '2026-12-06T08:13:00Z', 'source': 'orca', 'kind': 'status',
                    'from': {'id': 'lead:os', 'role': 'lead', 'handle': 'term_lead', 'observed_handle': 'term_lead'},
                    'to': {'id': 'director', 'role': 'director', 'handle': 'term_dir', 'observed_handle': 'term_dir'},
                    'summary': 'lead still proved', 'meta': {},
                },
                {
                    'seq': 2, 'id': 'msg_pod', 'ts': '2026-12-06T08:14:00Z', 'source': 'orca', 'kind': 'status',
                    'from': {'id': 'reviewer:ctx_pod', 'role': 'reviewer', 'handle': 'term_pod', 'observed_handle': 'term_pod'},
                    'to': {'id': 'coordinator:run_live', 'role': 'coordinator', 'handle': 'term_coord', 'observed_handle': 'term_coord'},
                    'summary': 'pod anchored update', 'meta': {'run_id': 'run_live', 'dispatch_id': 'ctx_pod'},
                },
                {
                    'seq': 3, 'id': 'msg_enr_roster', 'ts': '2026-12-06T08:14:30Z', 'source': 'orca', 'kind': 'status',
                    'from': {'id': 'builder:ctx_enr', 'role': 'builder', 'handle': 'term_enr', 'observed_handle': 'term_enr'},
                    'to': {'id': 'coordinator:run_live', 'role': 'coordinator', 'handle': 'term_coord', 'observed_handle': 'term_coord'},
                    'summary': 'enriched roster dispatch update', 'meta': {'run_id': 'run_live', 'dispatch_id': 'ctx_enr'},
                },
                {
                    'seq': 4, 'id': 'msg_resident', 'ts': '2026-12-06T08:15:00Z', 'source': 'orca', 'kind': 'status',
                    'from': {'id': 'builder:ctx_res', 'role': 'builder', 'handle': 'term_res', 'observed_handle': 'term_res'},
                    'to': {'id': 'coordinator:run_live', 'role': 'coordinator', 'handle': 'term_coord', 'observed_handle': 'term_coord'},
                    'summary': 'resident worker update', 'meta': {'run_id': 'run_live', 'dispatch_id': 'ctx_res'},
                },
            ])

            page_stub = {
                'agents': [
                    {'node': 'role:programme/director', 'role': 'director', 'status': 'working', 'handle': 'term_dir'},
                    {'node': 'role:os/lead', 'role': 'lead', 'project': 'os', 'status': 'working', 'handle': 'term_lead'},
                    {'node': 'orca:os:c1:p1', 'role': 'coordinator', 'parent': 'role:os/lead',
                     'project': 'os', 'run': 'run_live', 'status': 'working', 'handle': 'term_coord'},
                    {'node': 'orca:os:w_enr', 'role': 'builder', 'parent': 'orca:os:c1:p1',
                     'project': 'os', 'status': 'working', 'handle': 'term_enr',
                     'state_since': '2026-12-06T16:10:00+08:00'},
                    {'node': 'orca:os:w_pod', 'role': 'reviewer', 'parent': 'orca:os:c1:p1',
                     'project': 'os', 'status': 'working', 'handle': 'term_pod',
                     'route_dispatch_id': 'ctx_pod', 'model_source': 'Pod launch record'},
                ],
                'work': [],
                'steps': [],
                'releases': [],
                'build': [{'snapshot_at': t_now, 'stale': False}],
            }
            admin = types.SimpleNamespace(registered=(), store=None)
            with mock.patch.object(ob, '_page_read', return_value=page_stub), \
                 mock.patch.object(ob, '_agents_page', return_value=page_stub), \
                 mock.patch.object(ob, 'first_work_view', return_value={'stale': False, 'work': []}), \
                 mock.patch.object(proj, '_read_usage_projection', return_value={'stale': True, 'providers': [], 'per_day': []}), \
                 mock.patch.object(proj, '_read_status_board', return_value=None), \
                 mock.patch.object(proj, 'cached_sleeping_work', return_value={'total': 0, 'rows': [], 'complete': True}):
                res = proj.publish(
                    lambda: admin, publish_path=publish_path, state_dir=state_dir,
                    now=t_now, force=True, refresh_status=False,
                    orca_db=orca_db, roster_path=roster_path, comms_path=comms_path,
                )
            self.assertEqual(res['status'], 'generated')

            with_comp = proj.read_published(publish_path, now=t_now + 5.0)
            self.assertIsNotNone(with_comp)
            enr_before = next(a for a in with_comp['tabs']['agents']['agents'] if a.get('node') == 'orca:os:w_enr')
            self.assertEqual(enr_before.get('dispatch_id'), 'ctx_enr')
            self.assertEqual(enr_before.get('state_since'), '2026-12-06T16:10:00+08:00')
            self.assertEqual(
                [r[5] for r in with_comp['tabs']['agents'].get('log', [])],
                ['msg_resident', 'msg_pod', 'msg_lead'],
            )

            # Explicit daemon unavailable state via real companion writer while file remains on disk.
            self.assertTrue(wake.write_roster_state(roster_path, status='unavailable'))
            self.assertTrue(companion_path.is_file())
            unavailable_comp = proj.read_published(publish_path, now=t_now + 5.0)
            self.assertIsNotNone(unavailable_comp)
            self.assertNotEqual(with_comp['etag'], unavailable_comp['etag'])
            res_unavail = next(a for a in unavailable_comp['tabs']['agents']['agents'] if a.get('node') == 'builder:ctx_res')
            self.assertEqual((res_unavail['state'], res_unavail['status']), ('unknown', 'unknown'))
            enr_unavail = next(a for a in unavailable_comp['tabs']['agents']['agents'] if a.get('node') == 'orca:os:w_enr')
            self.assertEqual(enr_unavail.get('status'), 'working')
            self.assertEqual(enr_unavail.get('state_since'), '2026-12-06T16:10:00+08:00')
            self.assertEqual(
                unavailable_comp['tabs']['agents'].get('log'),
                [
                    [_log_time(14), 'orca:os:w_pod', 'status', '↑', 'pod anchored update', 'msg_pod', 2],
                    [_log_time(13), 'role:os/lead', 'status', '↑', 'lead still proved', 'msg_lead', 1],
                ],
            )

            # Real companion loss on disk.
            companion_path.unlink()
            without_comp = proj.read_published(publish_path, now=t_now + 5.0)
            self.assertIsNotNone(without_comp)
            self.assertNotEqual(with_comp['etag'], without_comp['etag'])
            self.assertNotEqual(unavailable_comp['etag'], without_comp['etag'])
            res_row = next(a for a in without_comp['tabs']['agents']['agents'] if a.get('node') == 'builder:ctx_res')
            self.assertEqual((res_row['state'], res_row['status']), ('unknown', 'unknown'))
            enr_after = next(a for a in without_comp['tabs']['agents']['agents'] if a.get('node') == 'orca:os:w_enr')
            self.assertEqual(enr_after.get('status'), 'working')
            self.assertEqual(enr_after.get('state_since'), '2026-12-06T16:10:00+08:00')
            self.assertEqual(
                without_comp['tabs']['agents'].get('log'),
                [
                    [_log_time(14), 'orca:os:w_pod', 'status', '↑', 'pod anchored update', 'msg_pod', 2],
                    [_log_time(13), 'role:os/lead', 'status', '↑', 'lead still proved', 'msg_lead', 1],
                ],
            )

    def test_readback_prunes_earlier_serialized_enriched_only_log_rows_even_without_resident_rows(self):
        """#903 a5.3: read_published suppresses cached Log rows for enriched-only Board endpoints
        both before and after companion loss, even when no source='resident roster' row exists,
        modifies ETag, keeps independently proved rows and current direct residents, and leaves
        public agent/Usage/state_since fields untouched."""
        import datetime as dt
        from om_work import board as ob
        from om_work import wake

        t_now = dt.datetime(2026, 12, 6, 16, 20, 0, tzinfo=proj.CHINA).timestamp()
        with tempfile.TemporaryDirectory(prefix='om-proj-a53-') as tmp:
            root = pathlib.Path(tmp)
            publish_path = root / 'om.json'
            roster_path = proj._default_roster_path(publish_path=publish_path)
            companion_path = wake.roster_state_path(roster_path)
            self.assertTrue(wake.write_roster_state(roster_path, status='ok'))

            # Earlier legally serialized snapshot where the ONLY roster-dependent row is an
            # enriched-only Board endpoint (dispatch_id from _try_enrich_existing, no route_dispatch_id,
            # no source='resident roster', state='working', state_since preserved).
            enriched_agent = {
                'node': 'orca:os:w_enr', 'id': 'orca:os:w_enr',
                'role': 'builder', 'parent': 'orca:os:c1:p1',
                'project': 'os', 'status': 'working', 'state': 'working',
                'handle': 'term_enr', 'dispatch_id': 'ctx_enr',
                'state_since': '2026-12-06T16:10:00+08:00',
            }
            pod_agent = {
                'node': 'orca:os:w_pod', 'id': 'orca:os:w_pod',
                'role': 'reviewer', 'parent': 'orca:os:c1:p1',
                'project': 'os', 'status': 'working', 'state': 'working',
                'handle': 'term_pod', 'dispatch_id': 'ctx_pod', 'route_dispatch_id': 'ctx_pod',
                'model_source': 'Pod launch record',
            }
            lead_agent = {
                'node': 'role:os/lead', 'id': 'role:os/lead',
                'role': 'lead', 'project': 'os', 'status': 'working', 'state': 'working',
                'handle': 'term_lead',
            }
            usage_payload = {'stale': False, 'providers': [{'provider': 'claude', 'state': 'ok'}], 'per_day': []}
            snap = {
                'schema': proj.SCHEMA,
                'generated_at': t_now,
                'stale': False,
                'tabs': {
                    'usage': {'build': {'snapshot_at': ob._iso(t_now), 'stale': False, 'usage': usage_payload}},
                    'agents': {
                        'agents': [lead_agent, enriched_agent, pod_agent],
                        'work': [],
                        'build': {'snapshot_at': ob._iso(t_now), 'stale': False},
                        'log': [
                            ['16:15', 'orca:os:w_enr', 'status', '↑', 'enriched exact node', 'm_enr_node', 4],
                            ['16:14', 'builder:ctx_enr', 'status', '↑', 'enriched dispatch alias', 'm_enr_ctx', 3],
                            ['16:13', 'orca:os:w_pod', 'status', '↑', 'pod anchored control', 'm_pod', 2],
                            ['16:12', 'role:os/lead', 'status', '↑', 'lead control', 'm_lead', 1],
                        ],
                    },
                },
            }
            proj._atomic_publish(publish_path, snap)
            raw_bytes = publish_path.read_bytes()
            raw_etag = '"' + proj.hashlib.sha256(raw_bytes).hexdigest()[:32] + '"'

            # Before companion loss: enriched-only log rows are suppressed, controls kept, ETag changed,
            # public agent/state_since/Usage fields untouched.
            before = proj.read_published(publish_path, now=t_now + 5.0)
            self.assertIsNotNone(before)
            self.assertNotEqual(before['etag'], raw_etag)
            self.assertEqual(
                before['tabs']['agents'].get('log'),
                [
                    ['16:13', 'orca:os:w_pod', 'status', '↑', 'pod anchored control', 'm_pod', 2],
                    ['16:12', 'role:os/lead', 'status', '↑', 'lead control', 'm_lead', 1],
                ],
            )
            enr_out = next(a for a in before['tabs']['agents']['agents'] if a['node'] == 'orca:os:w_enr')
            self.assertEqual(enr_out['status'], 'working')
            self.assertEqual(enr_out['state'], 'working')
            self.assertEqual(enr_out['dispatch_id'], 'ctx_enr')
            self.assertEqual(enr_out['state_since'], '2026-12-06T16:10:00+08:00')
            self.assertEqual(before['tabs']['usage']['build']['usage'], usage_payload)

            # After companion loss (still with zero source='resident roster' rows): still suppressed, controls kept.
            companion_path.unlink()
            after = proj.read_published(publish_path, now=t_now + 5.0)
            self.assertIsNotNone(after)
            self.assertEqual(after['tabs']['agents'].get('log'), before['tabs']['agents'].get('log'))
            self.assertNotEqual(after['etag'], raw_etag)

            # Now add a direct resident row alongside the enriched-only row: direct resident stays while
            # companion is present, then drops with a distinct ETag once companion is lost.
            self.assertTrue(wake.write_roster_state(roster_path, status='ok'))
            resident_agent = {
                'node': 'builder:ctx_res', 'id': 'builder:ctx_res',
                'role': 'builder', 'parent': 'orca:os:c1:p1',
                'project': 'os', 'status': 'working', 'state': 'working',
                'handle': 'term_res', 'dispatch_id': 'ctx_res', 'source': 'resident roster',
            }
            snap_with_res = proj.deepcopy(snap)
            snap_with_res['tabs']['agents']['agents'].append(resident_agent)
            snap_with_res['tabs']['agents']['log'].insert(
                0, ['16:16', 'builder:ctx_res', 'status', '↑', 'direct resident live', 'm_res', 5],
            )
            proj._atomic_publish(publish_path, snap_with_res)

            res_with_comp = proj.read_published(publish_path, now=t_now + 5.0)
            self.assertEqual(
                [r[5] for r in res_with_comp['tabs']['agents'].get('log', [])],
                ['m_res', 'm_pod', 'm_lead'],
            )
            companion_path.unlink()
            res_without_comp = proj.read_published(publish_path, now=t_now + 5.0)
            self.assertNotEqual(res_with_comp['etag'], res_without_comp['etag'])
            self.assertEqual(
                [r[5] for r in res_without_comp['tabs']['agents'].get('log', [])],
                ['m_pod', 'm_lead'],
            )
            enr_after = next(a for a in res_without_comp['tabs']['agents']['agents'] if a['node'] == 'orca:os:w_enr')
            self.assertEqual(enr_after['status'], 'working')
            self.assertEqual(enr_after['state_since'], '2026-12-06T16:10:00+08:00')

    def test_read_published_strips_kpi_sparks_on_expiry(self):
        t_now = 1_796_650_000.0
        with tempfile.TemporaryDirectory() as tmp:
            publish_path = pathlib.Path(tmp) / 'om.json'
            sparks = {'needs_you': [1, 2], 'moving': [4, 5, 3], 'needs_look': [0, 1, 2]}
            snap = {
                'schema': proj.SCHEMA,
                'generated_at': t_now,
                'max_age_s': 60,
                'board': {'work': [], 'agents': [], 'steps': [], 'build': [{'stale': False, 'kpi_sparks': sparks}]},
                'now': {'work': [], 'agents': [], 'steps': [], 'build': [{'stale': False}]},
                'tabs': {},
            }
            proj._atomic_publish(publish_path, snap)

            fresh = proj.read_published(publish_path, now=t_now + 10.0)
            self.assertIsNotNone(fresh)
            self.assertFalse(fresh['expired'])
            self.assertEqual(fresh['board']['build'][0].get('kpi_sparks'), sparks)

            expired = proj.read_published(publish_path, now=t_now + 120.0)
            self.assertIsNotNone(expired)
            self.assertTrue(expired['expired'])
            self.assertNotIn('kpi_sparks', expired['board']['build'][0])

    def test_read_published_strips_stage_medians_7d_on_expiry(self):
        t_now = 1_796_650_000.0
        with tempfile.TemporaryDirectory() as tmp:
            publish_path = pathlib.Path(tmp) / 'om.json'
            medians = {'queued': 38, 'working': 170, 'in review': 41, 'delivered': 22}
            snap = {
                'schema': proj.SCHEMA,
                'generated_at': t_now,
                'max_age_s': 60,
                'board': {'work': [], 'agents': [], 'steps': [], 'build': [{'stale': False, 'stage_medians_7d': medians}]},
                'now': {'work': [], 'agents': [], 'steps': [], 'build': [{'stale': False}]},
                'tabs': {},
            }
            proj._atomic_publish(publish_path, snap)

            fresh = proj.read_published(publish_path, now=t_now + 10.0)
            self.assertIsNotNone(fresh)
            self.assertFalse(fresh['expired'])
            self.assertEqual(fresh['board']['build'][0].get('stage_medians_7d'), medians)

            expired = proj.read_published(publish_path, now=t_now + 120.0)
            self.assertIsNotNone(expired)
            self.assertTrue(expired['expired'])
            self.assertNotIn('stage_medians_7d', expired['board']['build'][0])

    def test_read_published_strips_since_events_on_expiry(self):
        t_now = 1_796_650_000.0
        with tempfile.TemporaryDirectory() as tmp:
            publish_path = pathlib.Path(tmp) / 'om.json'
            events = {
                'shipped': [int(t_now - 600)],
                'reviews': [int(t_now - 300)],
                'questions': [{'at': int(t_now - 120), 'href': '/steps/750-orca-update'}],
            }
            snap = {
                'schema': proj.SCHEMA,
                'generated_at': t_now,
                'max_age_s': 60,
                'board': {'work': [], 'agents': [], 'steps': [], 'build': [{'stale': False, 'since_events': events}]},
                'now': {'work': [], 'agents': [], 'steps': [], 'build': [{'stale': False}]},
                'tabs': {},
            }
            proj._atomic_publish(publish_path, snap)

            fresh = proj.read_published(publish_path, now=t_now + 10.0)
            self.assertIsNotNone(fresh)
            self.assertFalse(fresh['expired'])
            self.assertEqual(fresh['board']['build'][0].get('since_events'), events)

            expired = proj.read_published(publish_path, now=t_now + 120.0)
            self.assertIsNotNone(expired)
            self.assertTrue(expired['expired'])
            self.assertNotIn('since_events', expired['board']['build'][0])

    def test_read_published_strips_needs_you_posts_on_expiry(self):
        t_now = 1_796_650_000.0
        with tempfile.TemporaryDirectory() as tmp:
            publish_path = pathlib.Path(tmp) / 'om.json'
            posts = [{
                'plan': 'Audit Analyst',
                'title': 'Unify intake rules',
                'age': '15:55',
                'href': '/files/evidence/os/analysts/audit-plan/PLAN-SO-FAR-v20.md',
            }]
            snap = {
                'schema': proj.SCHEMA,
                'generated_at': t_now,
                'max_age_s': 60,
                'board': {
                    'work': [], 'agents': [], 'steps': [],
                    'build': [{'stale': False, 'needs_you': {'coverage': 'complete', 'omitted_cards': 0, 'cards': [], 'posts': posts}}],
                },
                'now': {'work': [], 'agents': [], 'steps': [], 'build': [{'stale': False}]},
                'tabs': {},
            }
            proj._atomic_publish(publish_path, snap)

            fresh = proj.read_published(publish_path, now=t_now + 10.0)
            self.assertIsNotNone(fresh)
            self.assertFalse(fresh['expired'])
            self.assertEqual(fresh['board']['build'][0]['needs_you'].get('posts'), posts)

            expired = proj.read_published(publish_path, now=t_now + 120.0)
            self.assertIsNotNone(expired)
            self.assertTrue(expired['expired'])
            self.assertNotIn('posts', expired['board']['build'][0]['needs_you'])


class IdleAndFolderModelProjectionTests(unittest.TestCase):
    """Issue #1017 B5: Idle/adopted coordinators, resumed folder seats, and matched workers project observed routes."""

    def test_adopted_coordinator_route_fills_idle_coordinator_and_preserves_trust_bounds(self):
        from om_work import board
        import om_coordinator_launch as ccl
        import om_core as c

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            wt_root = root / 'worktrees'
            status_root = root / 'status'
            worktree = wt_root / 'os' / 'report-last-slice-976'
            worktree.mkdir(parents=True)
            handle = 'term_a3e43237-08e7-492c-8a5f-de5cb0c4c874'
            incarnation = '2febe833-b956-47de-b34f-35db2d5617b2'
            boot = '32864abf-d45a-4fe4-aa93-b09f16731edc'
            term = {
                'handle': handle,
                'incarnationId': incarnation,
                'worktreeId': 'wt-976',
                'worktreePath': str(worktree),
                'tabId': 'tab-1',
                'leafId': 'leaf-1',
                'ptyId': 'pty-976',
                'executionHostId': 'local',
                'connected': True,
                'orphaned': False,
                'agentIdentity': 'codex',
                'title': 'Coordinator │ sol/med │ #976',
            }
            data = {
                'orca': {
                    'runtime': 'rt-1',
                    'totalCount': 1,
                    'truncated': False,
                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                    'worktrees': [{
                        'hostId': 'local',
                        'isMainWorktree': False,
                        'worktreeId': 'wt-976',
                        'worktreeInstanceId': 'inst-976',
                        'path': str(worktree),
                        'unverifiableTerminalCount': 0,
                        'agents': [{'paneKey': 'tab-1:leaf-1', 'agentType': 'codex', 'state': 'done'}],
                    }],
                },
            }

            def write_adopted(payload):
                import om_roles_thin as rt
                path = ccl.coordinator_adopted_path(str(worktree), handle)
                dir_fd = rt.status_directory(path.parent, create=True)
                os.close(dir_fd)
                path.write_text(json.dumps(payload, sort_keys=True) + '\n', encoding='utf-8')
                os.chmod(path, 0o600)

            base_payload = {
                'boot_id': boot,
                'worktree': str(worktree),
                'handle': handle,
                'incarnationId': incarnation,
                'objective': 'issue-976',
                'route': {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'},
            }

            with patch.object(c, 'HOME', root), \
                    patch.object(c, 'WORKTREES', wt_root), \
                    patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch('om_roles_thin.CLAUDE_STATUS_DIR', status_root), \
                    patch.object(ccl, 'boot_id', return_value=boot), \
                    patch.object(ccl, 'read_coordinator_launch', return_value=None):
                write_adopted(base_payload)

                route, tree = board._direct_coordinator_route(data, term, objective='issue-976')
                self.assertEqual(route, {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'})
                self.assertEqual(tree['worktreeId'], 'wt-976')

                self.assertEqual(board._direct_coordinator_route(data, term), (None, None))

                enriched = proj.enrich_agent_row({
                    'id': f'orca:{worktree}:tab-1:leaf-1', 'role': 'coordinator', 'status': 'idle',
                    'agent': 'codex', 'model': route['model'], 'effort': route['effort'],
                    'model_source': 'launcher receipt',
                })
                self.assertEqual(
                    (enriched['model'], enriched['effort'], enriched['pool'], enriched['model_short']),
                    ('gpt-6.2-sol', 'medium', 'codex', 'sol 6.2 · medium'),
                )

                # Wrong objective must not match.
                self.assertEqual(board._direct_coordinator_route(data, term, objective='issue-999'), (None, None))

                # Unverifiable worktree terminals must not match.
                bad_orca = {'orca': {**data['orca'], 'worktrees': [
                    dict(data['orca']['worktrees'][0], unverifiableTerminalCount=1),
                ]}}
                self.assertEqual(board._direct_coordinator_route(bad_orca, term, objective='issue-976'), (None, None))

                # Provider mismatch must not match.
                self.assertEqual(
                    board._direct_coordinator_route(data, dict(term, agentIdentity='antigravity'), objective='issue-976'),
                    (None, None),
                )

                # Boot / incarnation / route tamper cases must stay unknown.
                for label, override in (
                    ('boot', {'boot_id': 'other-boot'}),
                    ('incarnation', {'incarnationId': 'other-inc'}),
                    ('missing_route', {'route': None}),
                    ('empty_objective', {'objective': ''}),
                ):
                    with self.subTest(case=label):
                        write_adopted({**base_payload, **override})
                        self.assertEqual(board._direct_coordinator_route(data, term, objective='issue-976'), (None, None))

    def test_live_folder_titles_fill_model_without_claiming_a_role_or_route(self):
        from om_work import board

        folder = {
            'path': '/tmp/Analysts', 'hostId': 'local', 'worktreeId': 'wt-live-folder',
            'terminalVerdict': 'live', 'unverifiableTerminalCount': 0,
        }
        analyst = {
            'paneKey': 'tab-folder:leaf-analyst', 'address': 'term_analyst_folder',
            'agentType': 'claude', 'state': 'done', 'hasLivePty': True,
            'conversationName': 'Analyst │ opus/high',
        }
        designer = {
            'paneKey': 'tab-folder:leaf-designer', 'address': 'term_designer_folder',
            'agentType': 'antigravity', 'state': 'working', 'hasLivePty': True,
            'conversationName': 'Designer │ neon/high │ Dev work',
        }

        def view(agents, *, stale=False, **inventory):
            ps = {'runtime': 'rt', 'worktrees': [dict(folder, agents=agents)], 'totalCount': 1,
                  'truncated': False, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                  **inventory}
            with patch('om_coordinator_launch.analysts_root', return_value=pathlib.Path(folder['path'])):
                rows = board._agents({'orca': ps}, set())
            return board.page({'agents': rows, 'build': [{'stale': stale}]})['agents']

        rows = view([analyst, designer])
        self.assertEqual({row['model'] for row in rows}, {'opus', 'neon'})
        for row in rows:
            self.assertEqual((row['role'], row['parent'], row['effort'], row['model_source']),
                             ('worker', '', 'high', 'Orca live tab'))
            self.assertNotIn('effective_route', row)
        scout, = view([dict(designer, conversationName='Scout (deep) │ opus/med')])
        self.assertEqual((scout['model'], scout['effort'], scout['pool'], scout['model_source']),
                         ('opus', 'medium', 'agy-claude', 'Orca live tab'))
        self.assertEqual((scout['role'], scout['parent']), ('worker', ''))
        self.assertNotIn('effective_route', scout)
        for label, rows in (
            ('ambiguous pane', view([analyst, analyst])),
            ('truncated inventory', view([analyst], truncated=True)),
            ('stale', view([analyst], stale=True)),
            ('closed pane', view([dict(analyst, hasLivePty=False)])),
            ('model in the topic', view([dict(analyst, conversationName='Analyst │ Dev work │ opus/high')])),
        ):
            with self.subTest(label=label):
                self.assertTrue(rows)
                self.assertTrue(all(not row['model'] for row in rows))

    def test_merge_pod_worker_tab_rows_fills_missing_model_for_matching_provider_only(self):
        from om_work import board

        coord = {
            'node': f'orca:{HOME}/worktrees/os/issue-1017:t0:l0',
            'role': 'coordinator', 'status': 'working', 'state': 'working',
            'connected': 'yes', 'handle': 'term_coord_1017', 'run': 'run_1017',
            'project': 'os', 'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium',
        }
        worker_codex = {
            'node': f'orca:{HOME}/worktrees/os/issue-1017:t1:l1',
            'role': 'builder', 'assigned_role': 'builder', 'status': 'idle', 'state': 'done', 'connected': 'yes',
            'handle': 'term_worker_1017', 'project': 'os',
            'agent': 'codex', 'kind': 'codex', 'model': '', 'effort': '', 'model_source': 'no launch observed',
        }
        roster_doc = {
            'agents': [{
                'id': 'builder:ctx_1017aaaa',
                'role': 'builder',
                'dispatch_id': 'ctx_1017aaaa',
                'run_id': 'run_1017',
                'parent_id': 'coordinator:run_1017',
                'parent_handle': 'term_coord_1017',
                'pod_dispatch': True,
                'handle': 'term_worker_1017',
                'state': 'resting',
                'agent': 'codex',
                'model': 'gpt-6.2-sol',
                'effort': 'medium',
                'route_source': 'Orca launch route',
            }],
            'dispatch_proofs': {'0': 'proof-1017'},
        }

        merged = board._merge_pod_worker_tab_rows([coord, worker_codex], roster_doc)
        w_row = next(r for r in merged if r.get('handle') == 'term_worker_1017')
        self.assertEqual(
            (w_row['model'], w_row['effort'], w_row['pool'], w_row['model_source']),
            ('gpt-6.2-sol', 'medium', 'codex', 'Orca launch route'),
        )

        # Provider mismatch must not fill model.
        worker_other = dict(worker_codex, agent='antigravity', kind='antigravity')
        merged_other = board._merge_pod_worker_tab_rows([coord, worker_other], roster_doc)
        w_other = next(r for r in merged_other if r.get('handle') == 'term_worker_1017')
        self.assertEqual((w_other['model'], w_other['effort']), ('', ''))


class ProjectionGithubUserTests(unittest.TestCase):
    def test_label_historical_usage_worktrees_matches_github_user_not_linux_owner(self):
        import om_core as c
        import om_pod_reads as pod

        home = pathlib.Path('/home/alex')
        wt = str(home / 'worktrees/app/issue-7')
        records = (
            {
                'repository': 'alex-dev/app', 'namespace': 'alex-dev--app', 'objective': 'issue-7',
                'worktree': wt, 'source': {'kind': 'issue', 'repository': 'alex-dev/app', 'number': 7, 'title': 'Real title'},
            },
            {
                'repository': 'alex/app', 'namespace': 'alex--app', 'objective': 'issue-99',
                'worktree': wt, 'source': {'kind': 'issue', 'repository': 'alex/app', 'number': 99, 'title': 'Wrong Linux'},
            },
        )
        rows = [{'worktree': 'app/issue-7'}]
        with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'), \
                patch.object(pod, 'read_all_objective_logs', return_value=(records, ())):
            proj._label_historical_usage_worktrees(rows, {}, home / 'pod', home=home, owner_uid=1000)
        self.assertEqual(rows[0].get('issue'), 7)
        self.assertEqual(rows[0].get('title'), 'Real title')


if __name__ == '__main__':
    unittest.main()
