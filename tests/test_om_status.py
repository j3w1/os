"""Mocked authoritative status generation; no host, network or provider reads."""
import support
import json
import pathlib
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

import om_admin_store as st
import om_core as c
import om_settings
from om_work import status
import om_pod_reads

OWNER_NAME = om_settings.core_snapshot()['owner_name']


RETAINED_WORK = {'id': 'os#123', 'repo': 'os', 'number': 123,
                 'title': 'Retained work', 'kind': 'issue', 'lane': 'now', 'state': 'open'}


class WeeklyQuotaTests(unittest.TestCase):
    def test_usage_failure_keeps_the_monitor_status_generated(self):
        from om_monitor import Monitor

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            admin = types.SimpleNamespace(store=types.SimpleNamespace(root=root / 'admin'), registered={'os'})
            monitor = Monitor(root=root / 'monitor', admin=lambda: admin)
            result = {'generated_at': 1000, 'board': {'work': [dict(RETAINED_WORK)]}, 'text': 'status'}
            state = {}
            with patch('om_work.projection._read_usage_projection', return_value={}), \
                    patch.object(status.Sources, 'release_tool_versions', return_value={}), \
                    patch.object(status, 'generate', return_value=result), patch.object(status, '_relay_public_bot', return_value=None), \
                    patch.object(status.c, 'uidgid', return_value=(1000, 1000)), \
                    patch.object(status.c, 'DEV_ROOT', root / 'dev'), \
                    patch.object(status, 'workboard_usage', side_effect=RuntimeError('PRIVATE-FIXTURE')):
                monitor.refresh_status(state, 1000)
            self.assertEqual(state['om_status'], {'status': 'generated', 'at': 1000})
            cached = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            self.assertEqual(cached['work'], [RETAINED_WORK])
            self.assertEqual(cached['usage']['providers'], [])
            self.assertEqual(cached['usage']['gaps'], ['Usage unavailable: RuntimeError'])
            self.assertNotIn('PRIVATE-FIXTURE', json.dumps(cached))

    def test_only_unexpired_weekly_observations_are_selected_per_project(self):
        at = status.dt.datetime(2026, 11, 20, 10, tzinfo=status.CHINA)
        now = at.timestamp()
        reset = int(now + 3 * 86400)
        place = str(status.c.WORKTREES / 'os' / 'fixture')

        def event(minute, length, ending=reset):
            return {'type': 'event_msg', 'timestamp': at.replace(minute=minute).isoformat(), 'payload': {
                'type': 'token_count', 'rate_limits': {'limit_id': 'codex', 'primary': {
                    'window_minutes': length, 'used_percent': minute, 'resets_at': ending}},
                'info': {'total_token_usage': {'total_tokens': 123456789}}, 'secret': 'PRIVATE-FIXTURE'}}

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            folder = root / at.strftime('%Y/%m/%d')
            folder.mkdir(parents=True)

            def rollout(n, records, cwd=place):
                sid = f'11111111-2222-3333-4444-{n:012d}'
                path = folder / f'rollout-2026-11-20T10-00-00-{sid}.jsonl'
                data = [{'type': 'session_meta', 'payload': {'id': sid, 'cwd': cwd}}, *records]
                path.write_text(''.join(json.dumps(row) + '\n' for row in data))
                return path.stat().st_uid

            owner = rollout(1, [event(1, 10080), event(2, 300)])
            rollout(2, [event(3, 300)])
            rollout(3, [event(4, 10080)], '/different-root/os/fixture')
            rollout(4, [event(5, 10080, int(now + 300))])
            quota = {'status': 'observed', 'reading': {'source': 'claude-oauth-usage', 'observed_at': now,
                'windows': {'seven_day': {'used_percentage': 24, 'resets_at': reset}}}}
            now += 600
            usage = status.workboard_usage(quota, root, {'os'}, now, owner=owner)
            self.assertEqual([(p['provider'], p['used_percent']) for p in usage['providers']],
                             [('claude', 24), ('codex', 1)])
            project, = usage['codex']['projects']
            self.assertEqual(project['project'], 'os')
            self.assertEqual(project['windows'], {'seven_day': {'used_percent': 1, 'resets_at': reset}})
            self.assertNotRegex(json.dumps(usage), 'PRIVATE-FIXTURE|123456789|/home/|11111111')
            self.assertTrue({'per_day', 'api_value', 'by_project'}.isdisjoint(usage))
            self.assertTrue({'tokens', 'history', 'pace_percent_at_reset'}.isdisjoint(project))
            expired = status.workboard_usage(quota, root, {'os'}, reset + 1, owner=owner)
            self.assertEqual(expired['providers'], [])

    def test_workboard_refresh_reads_codex_quota_from_shared_orca_sessions_root(self):
        from om_work import projection
        import om_roles_thin as roles

        self.assertEqual(
            roles.CODEX_SESSIONS.relative_to(roles.c.HOME),
            pathlib.Path('.config/orca/codex-runtime-home/home/sessions'),
        )
        at = status.dt.datetime(2026, 11, 20, 10, tzinfo=status.CHINA)
        now = at.timestamp()
        reset = int(now + 3 * 86400)
        place = str(status.c.WORKTREES / 'os' / 'fixture')

        def write_rollout(base: pathlib.Path, used_percent: int, suffix: int) -> int:
            folder = base / at.strftime('%Y/%m/%d')
            folder.mkdir(parents=True, exist_ok=True)
            sid = f'22222222-3333-4444-5555-{suffix:012d}'
            path = folder / f'rollout-2026-11-20T10-00-00-{sid}.jsonl'
            rows = [
                {'type': 'session_meta', 'payload': {'id': sid, 'cwd': place}},
                {'type': 'event_msg', 'timestamp': at.replace(minute=5).isoformat(), 'payload': {
                    'type': 'token_count',
                    'rate_limits': {'limit_id': 'codex', 'primary': {
                        'window_minutes': 10080, 'used_percent': used_percent, 'resets_at': reset}},
                }},
            ]
            path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            return path.stat().st_uid

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fake_home = root / 'home'
            legacy_sessions = fake_home / '.codex/sessions'
            shared_sessions = fake_home / '.config/orca/codex-runtime-home/home/sessions'
            write_rollout(legacy_sessions, 91, 1)
            owner = write_rollout(shared_sessions, 100, 2)

            admin = types.SimpleNamespace(store=types.SimpleNamespace(root=root / 'admin'), registered={'os'})
            generated = {'generated_at': now + 600, 'board': {'work': [], 'agents': []}, 'text': 'status', 'digest': 'd'}
            with patch.object(roles, 'CODEX_SESSIONS', shared_sessions), \
                    patch.object(projection, '_git_output', return_value=''), \
                    patch.object(status.Sources, 'release_tool_versions', return_value={}), \
                    patch.object(status, 'generate', return_value=generated), \
                    patch.object(status, '_relay_public_bot', return_value=None), \
                    patch.object(status, 'concierge_agent', return_value={'id': 'role:concierge'}), \
                    patch.object(status.c, 'uidgid', return_value=(owner, owner)):
                status.refresh(admin, now=now + 600, root=root / 'monitor')

            cached = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            codex_rows = [row for row in cached['usage']['providers'] if row['provider'] == 'codex']
            self.assertEqual(len(codex_rows), 1)
            self.assertEqual(codex_rows[0]['used_percent'], 100)
            self.assertNotIn('reserve_for_reviews', codex_rows[0])
            self.assertEqual(codex_rows[0]['project'], 'os')


class OMHermesTests(unittest.TestCase):
    def test_unexpected_concierge_failure_still_generates_the_board(self):
        from om_monitor import Monitor
        from om_work.board import page

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            admin = types.SimpleNamespace(store=types.SimpleNamespace(root=root / 'admin'), registered={'os'})
            monitor = Monitor(root=root / 'monitor', admin=lambda: admin)
            result = {'generated_at': 1000, 'board': {'agents': [], 'work': [dict(RETAINED_WORK)]}, 'text': 'status'}
            state = {}
            with patch('om_work.projection._read_usage_projection', return_value={}), \
                    patch.object(status.Sources, 'release_tool_versions', return_value={}), \
                    patch.object(status, 'generate', return_value=result), patch.object(status, '_relay_public_bot', return_value=None), \
                    patch.object(status.c, 'uidgid', return_value=(1000, 1000)), patch.object(status.c, 'DEV_ROOT', root / 'dev'), \
                    patch.object(status, 'workboard_usage', return_value={}), \
                    patch.object(status, 'concierge_agent', side_effect=RuntimeError('PRIVATE-FIXTURE')):
                monitor.refresh_status(state, 1000)
            self.assertEqual(state['om_status'], {'status': 'generated', 'at': 1000})
            cached = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            self.assertEqual(cached['work'], [RETAINED_WORK])
            row, = page({'agents': cached['agents']})['agents']
            self.assertEqual((row['id'], row['status'], row['model_short']), ('role:concierge', 'unknown', ''))
            self.assertNotIn('PRIVATE-FIXTURE', json.dumps(cached))

    def test_gateway_timeout_keeps_the_monitor_status_generated(self):
        from subprocess import TimeoutExpired
        from om_monitor import Monitor

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            admin = types.SimpleNamespace(store=types.SimpleNamespace(root=root / 'admin'), registered={'os'})
            monitor = Monitor(root=root / 'monitor', admin=lambda: admin)
            result = {'generated_at': 1000, 'board': {'agents': [], 'work': [dict(RETAINED_WORK)]}, 'text': 'status'}
            state = {}
            with patch('om_work.projection._read_usage_projection', return_value={}), \
                    patch.object(status.Sources, 'release_tool_versions', return_value={}), \
                    patch.object(status, 'generate', return_value=result), patch.object(status, '_relay_public_bot', return_value=None), \
                    patch.object(status.c, 'uidgid', return_value=(1000, 1000)), patch.object(status.c, 'DEV_ROOT', root / 'dev'), \
                    patch.object(status, 'workboard_usage', return_value={}), \
                    patch('om_hermes_paths.read_settings', return_value={'model_id': 'gpt-6.2-sol', 'effort': 'low'}), \
                    patch('om_admin.hermes_runtime', side_effect=TimeoutExpired('systemctl', 10)):
                monitor.refresh_status(state, 1000)
            self.assertEqual(state['om_status'], {'status': 'generated', 'at': 1000})
            cached = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            self.assertEqual(cached['work'], [RETAINED_WORK])
            self.assertEqual([(row['id'], row['state']) for row in cached['agents']], [('role:concierge', 'unknown')])

    def test_only_configured_route_and_proved_gateway_phase_reach_the_workboard(self):
        from om_work.board import page

        with patch('om_hermes_paths.read_settings', return_value={'model_id': 'gpt-6.2-sol', 'effort': 'low',
                                                                 'telegram_user_id': 'PRIVATE-FIXTURE'}), \
                patch('om_admin.hermes_runtime') as runtime:
            for native, expected in (({'busy': False}, 'idle'), ({'busy': True, 'phase': 'provider wait'}, 'waiting'),
                                     ({'busy': None, 'activity_age_s': 90}, 'unknown')):
                with self.subTest(status=expected):
                    runtime.return_value = dict(native, request_message_id=123456789)
                    agent, = page({'agents': [status.concierge_agent(['os'])]})['agents']
                    self.assertEqual((agent['id'], agent['node'], agent['role'], agent['role_label'], agent['kind']),
                                     ('role:concierge', 'role:concierge', 'concierge', 'OM Hermes', 'hermes'))
                    self.assertEqual((agent['model_short'], agent['status'], agent['parent'], agent['last_output_minutes']),
                                     ('sol 6.2 · low', expected, '', None))
                    self.assertNotRegex(json.dumps(agent), 'PRIVATE-FIXTURE|123456789')
            runtime.return_value = {'busy': False}
            cached, = page({'agents': [status.concierge_agent(['os'])], 'build': [{'stale': True}]})['agents']
            self.assertEqual((cached['status'], cached['model_short']), ('unknown', 'sol 6.2 · low'))


class ReleaseHistoryTests(unittest.TestCase):
    def test_expired_board_and_now_drop_current_github_release_claims(self):
        from om_work import board, projection

        start = 1_800_000_000
        commit = 'a' * 40
        current = dict(state='verified', version='0.6.630', commit=commit)
        path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'om.json'
        for label, publication, disposition in (('Latest', 'published', 'released'),
                                                ('Pre-release', 'prepared', 'merged')):
            with self.subTest(label=label):
                row = dict(version=current['version'], date='2026-11-01', commit=commit, label=label,
                           installed=commit, main=commit if disposition == 'released' else 'b' * 40,
                           disposition=disposition)
                build = {'stale': False, 'release_rows': []}
                status._add_os_catalog(build, [row], current, None)
                build['release_rows'] = board._release_catalog_rows(build['release_rows'], stale=False)
                page = dict(work=[], agents=[], steps=[], releases=[], build=[build])
                projection._atomic_publish(path, dict(schema=projection.SCHEMA, generated_at=start,
                                                       max_age_s=60, board=page, now=board.now_page(page, start)))
                fresh = projection.read_published(path, now=start + 60)
                expired = projection.read_published(path, now=start + 61)
                for view in ('board', 'now'):
                    before = fresh[view]['build'][0]['release_rows'][0]
                    self.assertEqual(before['publication'], publication)
                    self.assertIn(label, before['title'])
                    self.assertIn(disposition, before['title'])
                    self.assertEqual(before['dev'], 'now')
                    after = expired[view]['build'][0]['release_rows'][0]
                    self.assertEqual(after['version'], current['version'])
                    self.assertIsNone(after['dev'])
                    for field in ('publication', 'prerelease', 'title', 'summary'):
                        self.assertNotIn(field, after)

    def test_public_release_cache_marks_failed_reads_and_stale_snapshots(self):
        from om_work import board, slow_inputs

        commit = 'a' * 40
        rows = [dict(version='0.6.630', commit=commit, label='Latest', date='2026-11-01',
                     main=commit, installed=commit, disposition='released')]
        reader = Mock(return_value=rows)
        fresh = slow_inputs._refresh_github_source(reader, 'releases', {}, 1000)
        reader.side_effect = OSError('offline')
        failed = slow_inputs._refresh_github_source(reader, 'releases', fresh, 1600)
        with tempfile.TemporaryDirectory() as tmp:
            slow_inputs.save_atomic(pathlib.Path(tmp), {'schema': slow_inputs.SCHEMA, 'releases': failed})
            cached, gap = slow_inputs.read_releases(slow_inputs.load(tmp), 1601)
        self.assertEqual(cached, rows)
        self.assertIn('refresh failed', gap)
        current = dict(state='verified', version='0.6.630', commit=commit)
        snapshot = {'release_rows': []}
        status._add_os_catalog(snapshot, cached, current, gap)
        self.assertNotIn('publication', snapshot['release_rows'][0])
        self.assertNotIn('main ', snapshot['release_rows'][0]['title'])
        snapshot = {'release_rows': []}
        status._add_os_catalog(snapshot, rows, current, None)
        stale = board._release_catalog_rows(snapshot['release_rows'], stale=True)[0]
        self.assertIsNone(stale['dev'])
        self.assertNotIn('publication', stale)
        self.assertNotIn('title', stale)
        reader.assert_called_with('releases')

    def test_os_merged_and_released_use_the_installed_commit_without_a_release_branch(self):
        import subprocess
        import om_kit
        from om_work import board, slow_inputs

        repo = support.git_repo(pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'os')
        older = support.git(repo, 'rev-parse', 'HEAD').stdout.strip()
        support.git(repo, 'commit', '--allow-empty', '-m', 'Merged change')
        main = support.git(repo, 'rev-parse', 'HEAD').stdout.strip()
        self.assertEqual(support.git(repo, 'branch', '--format=%(refname:short)').stdout.strip(), 'main')

        def call(argv, **kwargs):
            self.assertEqual(kwargs['env_extra']['GIT_NO_LAZY_FETCH'], '1')
            result = subprocess.run(argv, cwd=repo, capture_output=True)
            return result.returncode, result.stdout, result.stderr

        native = types.SimpleNamespace(call=call)
        prior = dict(tag_name='v0.6.630', target_commitish=older, prerelease=False, published_at='2026-11-01T00:00:00Z')
        newer = dict(prior, tag_name='v0.6.631', target_commitish=main, prerelease=True)
        installed = dict(state='ok', version='0.6.630', source_commit=older)
        with patch.object(om_kit, 'release_catalog', return_value=[newer, prior]), \
                patch.object(om_kit, '_release_api', return_value=prior), \
                patch.object(om_kit, 'release_ref', return_value=main), \
                patch.object(om_kit, 'installed_release', return_value=installed):
            for expected in ('merged', 'released'):
                rows = status._os_catalog(native)
                self.assertEqual(rows[0]['disposition'], expected)
                current = dict(state='verified', version=installed['version'], commit=installed['source_commit'])
                snapshot = {'release_rows': []}
                status._add_os_catalog(snapshot, rows, current, None)
                displayed = board._release_catalog_rows(snapshot['release_rows'], stale=False)
                self.assertIn('main ' + main[:12] + ' ' + expected, displayed[0]['title'])
                self.assertEqual([row['publication'] for row in displayed], ['prepared', 'published'])
                self.assertEqual([row['version'] for row in displayed if row['dev'] == 'now'], [installed['version']])
                self.assertIn('Latest', displayed[1]['title'])
                installed.update(version='0.6.631', source_commit=main)

        cache = {'releases': {'rows': rows, 'observed_at': 1000}}
        cached, gap = slow_inputs.read_releases(cache, 1001 + slow_inputs.GITHUB_STALE_S)
        self.assertIn('stale', gap)
        stale = {'release_rows': []}
        status._add_os_catalog(stale, cached, current, gap)
        self.assertNotIn('publication', stale['release_rows'][0])
        self.assertNotIn('main ', stale['release_rows'][0]['title'])

    def test_tool_observation_failure_keeps_existing_monitor_snapshot(self):
        from om_monitor import Monitor

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            admin = types.SimpleNamespace(store=types.SimpleNamespace(root=root / 'admin'), registered={'os'})
            monitor = Monitor(root=root / 'monitor', admin=lambda: admin)
            result = {'generated_at': 1000, 'board': {'work': [dict(RETAINED_WORK)],
                      'release_history': {'notes': [{'version': '4.6.245'}]}}, 'text': 'status'}
            state = {}
            with patch('om_work.projection._read_usage_projection', return_value={}), \
                    patch.object(status, 'generate', return_value=result), patch.object(status, '_relay_public_bot', return_value=None), \
                    patch.object(status.c, 'uidgid', return_value=(1000, 1000)), patch.object(status.c, 'DEV_ROOT', root / 'dev'), \
                    patch.object(status, 'workboard_usage', return_value={}), \
                    patch.object(status.Sources, 'release_tool_versions', side_effect=RuntimeError('PRIVATE-FIXTURE')):
                monitor.refresh_status(state, 1000)
            self.assertEqual(state['om_status'], {'status': 'generated', 'at': 1000})
            cached = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            self.assertEqual(cached['work'], [RETAINED_WORK])
            self.assertEqual(cached['release_catalog_gap'],
                             'Release catalog unavailable. Only installed versions can be shown. Tool versions unavailable.')
            self.assertNotIn('RuntimeError', cached['release_catalog_gap'])
            self.assertNotIn('PRIVATE-FIXTURE', json.dumps(cached))

    def dev_op(self, version, commit, at, ident, *, digest=None):
        release = dict(version=version, commit=commit, tree='f' * 40)
        tx = dict(status='complete', source_sha=commit[:12], to_version=version, completed_at=at)
        if digest is not None:
            tx['manifest_sha256'] = digest
        return dict(id=ident, capability='dev.release.install', state='succeeded',
                    plan={'facts': {'commit': commit, 'version': version}},
                    steps=[{'state': 'succeeded', 'native': {'release': release, 'transaction': tx}}],
                    history=[{'state': 'succeeded', 'at': at}], updated_at='2026-12-15T00:00:00Z')

    def test_install_receipts_are_independent_and_version_is_not_identity(self):
        dev = dict(state='ok', version='4.6.2', source_commit='a' * 40,
                   source_tree='f' * 40, manifest_digest='b' * 64)
        other = self.dev_op('4.6.2', 'c' * 40, '2026-11-16T16:05:00Z', 'op-000000000001')
        wrong = self.dev_op('4.6.2', 'a' * 40, '2026-11-18T17:00:00Z', 'op-000000000002', digest='e' * 64)
        match = self.dev_op('4.6.2', 'a' * 40, '2026-11-17T16:05:00Z', 'op-000000000003')
        current = status._release_history(dev, [other, wrong])
        self.assertIsNone(current['current']['dev']['date'])
        import datetime as dt
        joined = status._release_history(dev, [other, match])
        self.assertEqual(
            joined['current']['dev']['date'],
            support.configured_time(dt.datetime.fromisoformat('2026-11-17T16:05:00Z')).date,
        )
        self.assertEqual(joined['current']['dev']['manifest_digest'], 'b' * 64)
        self.assertEqual([r['commit'] for r in joined['history']['dev']], ['c' * 40])
        later = self.dev_op('4.6.3', 'd' * 40, '2026-11-20T00:00:00Z', 'op-000000000006')
        reverted = status._release_history(dev, [match, later])
        self.assertIsNone(reverted['current']['dev']['date'])
        self.assertEqual([r['version'] for r in reverted['history']['dev']], ['4.6.3', '4.6.2'])

    def test_unavailable_dev_keeps_unknown_identity_and_gaps(self):
        observed = status._release_history(None, [])
        self.assertEqual(observed['current']['dev']['state'], 'unknown')
        self.assertEqual(observed['notes'], [])
        self.assertTrue(observed['gaps'])

    def test_latest_dev_transaction_needs_matching_manifest_and_commit_and_uses_completion(self):
        dev = dict(state='ok', version='4.6.2', source_commit='a' * 40, manifest_digest='b' * 64)
        tx = dict(id='c' * 32, role='dev', status='complete', source_sha='a' * 12,
                  to_version='4.6.2', manifest_sha256='b' * 64,
                  completed_at='2026-11-19T16:00:00Z', updated_at='2026-11-25T00:00:00Z')
        import datetime as dt
        read = lambda record: status._release_history(dev, None, record)['current']['dev']
        self.assertEqual(
            read(tx)['date'],
            support.configured_time(dt.datetime.fromisoformat(tx['completed_at'])).date,
        )
        for mismatch in (dict(source_sha='d' * 12), dict(manifest_sha256='e' * 64),
                         dict(role='edge'), dict(status='failed'), dict(completed_at=None)):
            with self.subTest(mismatch=mismatch):
                self.assertIsNone(read(dict(tx, **mismatch))['date'])

    def _run_refresh(self, root, store, *, now, dev_state, tools):
        admin = types.SimpleNamespace(
            store=store,
            registered={'os'},
            policy={},
            state=lambda: {'epoch': 1, 'mode': 'normal'},
        )
        real_sources = status.Sources

        def make_sources(owner, **source_kw):
            source = real_sources(owner, **source_kw)
            native = Mock()

            def call(argv, **kwargs):
                if argv and argv[0] == 'gh':
                    return 0, b'[]', b''
                raise AssertionError(argv)

            native.call.side_effect = call
            native.pod_objectives.return_value = []
            native.orca.return_value = {
                'ok': True,
                '_meta': {'runtimeId': 'rt-fixture'},
                'result': {'worktrees': [], 'truncated': False, 'totalCount': 0,
                           'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}},
            }
            source.native = native
            source.release_tool_versions = Mock(return_value=dict(tools or {}))
            source.digest_observation = None
            return source

        with patch.object(status, 'Sources', side_effect=make_sources), \
                patch.object(status, '_relay_public_bot', return_value=None), \
                patch.object(status.c, 'uidgid', return_value=(1000, 1000)), \
                patch.object(status.c, 'DEV_ROOT', root / 'dev'), \
                patch.object(status, 'workboard_usage', return_value={}), \
                patch.object(status, 'concierge_agent', return_value={
                    'id': 'role:concierge', 'who': 'OM Hermes', 'project': '', 'agent': 'hermes',
                    'model': '', 'effort': '', 'state': 'idle', 'source': 'fixture'}), \
                patch.object(status, '_read_dev_receipt', side_effect=FileNotFoundError), \
                patch('om_kit.installed_release', return_value=dev_state), \
                patch('om_owner_requests.Requests.rows', return_value=[]), \
                patch('om_roles_thin.RoleRecords.rows', return_value=[]), \
                patch('om_orca_resume._manifests', return_value=[]), \
                patch.object(store, 'list', return_value=[]):
            return status.refresh(admin, now=now, root=root / 'monitor')

    def test_fresh_dev_and_tool_observations_recover_independently(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            commit_a = 'a' * 40
            t0 = status.dt.datetime(2026, 11, 26, 17, 1, tzinfo=status.CHINA).timestamp()
            dev_502 = dict(state='ok', version='5.0.2', source_commit=commit_a,
                           source_tree='c' * 40, manifest_digest='d' * 64)
            self._run_refresh(
                root, store, now=t0, dev_state=dev_502,
                tools={'Pod': '0.23.0', 'Orca': '1.4.278'},
            )
            snap1 = json.loads((root / 'monitor' / 'om-status.json').read_text())
            board1 = snap1['board']
            rows1 = {r['id']: r for r in board1['release_rows']}
            self.assertEqual(rows1['os:5.0.2']['dev'], 'now')
            self.assertEqual(rows1['pod:0.23.0']['dev'], 'now')

            t1 = t0 + 600
            self._run_refresh(
                root, store, now=t1, dev_state=dev_502,
                tools={},
            )
            snap2 = json.loads((root / 'monitor' / 'om-status.json').read_text())
            board2 = snap2['board']
            self.assertEqual(board2['release_history']['current']['dev']['state'], 'verified')
            self.assertEqual(board2['release_history']['current']['dev']['version'], '5.0.2')
            rows2 = {r['id']: r for r in board2['release_rows']}
            self.assertEqual(rows2['os:5.0.2']['dev'], 'now')
            self.assertNotIn('pod:0.23.0', rows2)
            t2 = t0 + 900
            self._run_refresh(
                root, store, now=t2, dev_state={},
                tools={},
            )
            board2b = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            # An unverified dev install cannot keep its former current row.
            rows2b = {r['id']: r for r in board2b['release_rows']}
            self.assertNotIn('os:5.0.2', rows2b)
            t3 = t0 + 960
            self._run_refresh(
                root, store, now=t3, dev_state=dev_502,
                tools={'Pod': '0.23.0', 'Orca': '1.4.278'},
            )
            board3 = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            self.assertEqual(board3['release_rows'], board1['release_rows'])

    def test_refresh_projects_fresh_pod_and_orca_versions_without_inventing_history(self):
        from om_work import board as ob

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            t0 = status.dt.datetime(2026, 11, 26, 17, 1, tzinfo=status.CHINA).timestamp()
            self._run_refresh(
                root, store, now=t0, dev_state={},
                tools={'Pod': '0.23.0', 'Orca': '1.4.278'},
            )
            board0 = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            rows0 = {r['id']: r for r in board0['release_rows']}
            self.assertEqual(rows0['pod:0.23.0'], {
                'id': 'pod:0.23.0', 'product': 'Pod', 'version': '0.23.0',
                'summary': 'Installed version', 'issues': [], 'dev': 'now',
            })
            self.assertEqual((rows0['orca:1.4.278']['summary'], rows0['orca:1.4.278']['dev']), ('Installed version', 'now'))

            # No current tool readings.
            self._run_refresh(
                root, store, now=t0 + 300, dev_state={},
                tools={},
            )
            board1 = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            rows1 = {r['id']: r for r in board1['release_rows']}
            self.assertNotIn('pod:0.23.0', rows1)
            self.assertNotIn('orca:1.4.278', rows1)

            # Pod returns and Orca changes.
            self._run_refresh(
                root, store, now=t0 + 600, dev_state={},
                tools={'Pod': '0.23.0', 'Orca': '1.4.279'},
            )
            board2 = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            rows2 = {r['id']: r for r in board2['release_rows']}
            self.assertEqual(rows2['pod:0.23.0'], {
                'id': 'pod:0.23.0', 'product': 'Pod', 'version': '0.23.0',
                'summary': 'Installed version', 'issues': [], 'dev': 'now',
            })
            self.assertEqual(rows2['orca:1.4.279'], {
                'id': 'orca:1.4.279', 'product': 'Orca', 'version': '1.4.279',
                'summary': 'Installed version', 'issues': [], 'dev': 'now',
            })
            self.assertNotIn('orca:1.4.278', rows2)
            admin = types.SimpleNamespace(store=store, registered={'os'})
            page2 = ob._page_read(admin, lambda: t0 + 600, initial=True, tab_observation=True)
            now2 = ob.now_page(page2, t0 + 600)
            self.assertNotIn('release_catalog_revision', page2['build'][0])
            self.assertNotIn('release_catalog_revision', now2['build'][0])

            # Invalid / unknown tool values invent neither rows nor active marks.
            self._run_refresh(
                root, store, now=t0 + 900, dev_state={},
                tools={'Pod': 'not-a-version', 'Orca': '', 'Other': '9.9.9'},
            )
            board3 = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            rows3 = {r['id']: r for r in board3['release_rows']}
            self.assertNotIn('pod:0.23.0', rows3)
            self.assertNotIn('orca:1.4.279', rows3)
            self.assertNotIn('other:9.9.9', rows3)
            self.assertNotIn('orca:1.4.278', rows3)
            self.assertFalse(any(r.get('dev') == 'now' for r in board3['release_rows']))

    def test_tool_only_catalog_survives_empty_miss_and_reinserts_fresh_tools(self):
        from om_work import board as ob

        t0 = status.dt.datetime(2026, 11, 26, 17, 1, tzinfo=status.CHINA).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            self._run_refresh(
                root, store, now=t0, dev_state={},
                tools={'Pod': '0.23.0', 'Orca': '1.4.278'},
            )
            board0 = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            self.assertEqual(board0['release_rows'], [
                {'id': 'pod:0.23.0', 'product': 'Pod', 'version': '0.23.0',
                 'summary': 'Installed version', 'issues': [], 'dev': 'now'},
                {'id': 'orca:1.4.278', 'product': 'Orca', 'version': '1.4.278',
                 'summary': 'Installed version', 'issues': [], 'dev': 'now'},
            ])
            self._run_refresh(
                root, store, now=t0 + 300, dev_state={},
                tools={},
            )
            board1 = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            self.assertEqual(board1['release_rows'], [])
            admin = types.SimpleNamespace(store=store, registered={'os'})
            page1 = ob._page_read(admin, lambda: t0 + 300, initial=True, tab_observation=True)
            now1 = ob.now_page(page1, t0 + 300)
            self.assertEqual(page1['build'][0]['release_rows'], [])
            self.assertNotIn('release_catalog_revision', page1['build'][0])
            self.assertNotIn('release_catalog_revision', now1['build'][0])

            self._run_refresh(
                root, store, now=t0 + 600, dev_state={},
                tools={'Pod': '0.23.0', 'Orca': '1.4.279'},
            )
            board2 = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            self.assertEqual(board2['release_rows'], [
                {'id': 'pod:0.23.0', 'product': 'Pod', 'version': '0.23.0',
                 'summary': 'Installed version', 'issues': [], 'dev': 'now'},
                {'id': 'orca:1.4.279', 'product': 'Orca', 'version': '1.4.279',
                 'summary': 'Installed version', 'issues': [], 'dev': 'now'},
            ])
            page2 = ob._page_read(admin, lambda: t0 + 600, initial=True, tab_observation=True)
            now2 = ob.now_page(page2, t0 + 600)
            self.assertNotIn('release_catalog_revision', page2['build'][0])
            self.assertNotIn('release_catalog_revision', now2['build'][0])

            self.assertEqual([r['id'] for r in board2['release_rows']], ['pod:0.23.0', 'orca:1.4.279'])



class ReleaseToolVersionTests(unittest.TestCase):
    """The installed Pod and Orca the Workboard header shows: Orca's runtime answer first, else its running release."""

    def sources(self, orca_reply):
        native = types.SimpleNamespace(hb=types.SimpleNamespace(pod_command=lambda *a: ['pod', *a]),
                                       call=lambda *a, **kw: (0, b'0.23.0\n', b''), orca=lambda *a, **kw: orca_reply)
        source = object.__new__(status.Sources)
        source.native = native
        return source

    def test_orca_comes_from_its_runtime_else_from_the_running_release(self):
        ok = {'ok': True, '_meta': {'runtimeId': 'rt1'},
              'result': {'runtime': {'reachable': True, 'runtimeId': 'rt1', 'appVersion': '1.4.278'}}}
        with patch.object(status, 'running_orca_release', side_effect=AssertionError('not asked when the runtime answered')):
            self.assertEqual(self.sources(ok).release_tool_versions(), {'Pod': '0.23.0', 'Orca': '1.4.278'})
        late = {'ok': False, 'code': 'orca_unavailable', 'outage': True}
        with patch.object(status, 'running_orca_release', return_value='1.4.278'):
            self.assertEqual(self.sources(late).release_tool_versions(), {'Pod': '0.23.0', 'Orca': '1.4.278'})
        with patch.object(status, 'running_orca_release', return_value=None):
            self.assertEqual(self.sources(late).release_tool_versions(), {'Pod': '0.23.0'})

    def test_pod_falls_back_to_verified_bundle_on_healthy_bounded_probe_miss(self):
        from om_hermes_broker import ReadCleanupUnknown

        ok_orca = {'ok': True, '_meta': {'runtimeId': 'rt1'},
                   'result': {'runtime': {'reachable': True, 'runtimeId': 'rt1', 'appVersion': '1.4.286'}}}

        # 1. When pod --version succeeds, the non-executing bundle fallback is not called.
        with patch.object(status, '_verified_pod_versions', side_effect=AssertionError('not needed when probe succeeded')):
            self.assertEqual(self.sources(ok_orca).release_tool_versions(), {'Pod': '0.23.0', 'Orca': '1.4.286'})

        # 2. When pod --version misses (non-zero exit or timeout) without halting, fall back to verified bundle.
        for call_fn in (lambda *a, **kw: (1, b'', b'timeout'), Mock(side_effect=RuntimeError('bounded probe miss'))):
            src = self.sources(ok_orca)
            src.native.call = call_fn
            with patch.object(status, '_verified_pod_versions', return_value={'Pod': '0.23.31'}) as fallback:
                self.assertEqual(src.release_tool_versions(), {'Pod': '0.23.31', 'Orca': '1.4.286'})
                fallback.assert_called_once_with()
            self.assertFalse(src._native_halted)

        # 3. ReadCleanupUnknown is never swallowed by the healthy fallback.
        src_cu = self.sources(ok_orca)
        src_cu.native.call = Mock(side_effect=ReadCleanupUnknown('om-hermes-observe-1234'))
        with patch.object(status, '_verified_pod_versions', side_effect=AssertionError('must not swallow cleanup unknown')):
            with self.assertRaises(ReadCleanupUnknown):
                src_cu.release_tool_versions()

    def test_the_running_release_is_read_without_starting_a_process(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / 'orca'
            release = root / 'releases' / 'v1.4.278'
            release.mkdir(parents=True)
            (release / 'orca-ide').symlink_to(pathlib.Path('/proc/self/exe').resolve())   # this process "runs" it
            (root / 'current').symlink_to(release)
            (root / 'VERSION').write_text('v1.4.278\n')
            procs = pathlib.Path(tmp) / 'cgroup.procs'
            procs.write_text('1\n' + str(os.getpid()) + '\n')
            with patch('subprocess.run', side_effect=AssertionError('no process is started')), \
                    patch('subprocess.Popen', side_effect=AssertionError('no process is started')):
                self.assertEqual(status.running_orca_release(procs, root), '1.4.278')
                (root / 'VERSION').write_text('v1.4.263\n')
                self.assertIsNone(status.running_orca_release(procs, root), 'marker and link disagree')
                (root / 'VERSION').write_text('v1.4.278\n')
                procs.write_text('1\n')
                self.assertIsNone(status.running_orca_release(procs, root), 'no service process runs it')
                (root / 'current').unlink()
                self.assertIsNone(status.running_orca_release(procs, root))


class StoredOwnerAnswerTests(unittest.TestCase):
    def setUp(self):
        from om_owner_requests import Requests

        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = st.Store(root / 'admin', root / 'anchor')
        self.store.init()
        self.now = 1700000000
        self.owner = 123456789
        self.requests = Requests(self.store, clock=lambda: self.now)
        self.owner_read = self.enterContext(patch('om_admin.owner_telegram_id', return_value=str(self.owner)))
        self.sender = {'handle': 'term_asker', 'incarnationId': 'inc-fixture', 'executionHostId': 'local',
                       'worktreePath': '/home/j3w1/worktrees/fixture/sample', 'agentIdentity': 'codex',
                       'tabId': 'tab_fixture', 'leafId': 'leaf_fixture'}

    def card(self, mid, *, owner=None, epoch=1, **kwargs):
        row = self.requests.create(thread={'route': 'standalone', 'project': 'fixture', 'task': 'sample'},
                                   source={'kind': 'orca', 'observed': self.sender}, reference=str(mid),
                                   question='Which fixture should we use?', options=['Local', 'Staging'],
                                   epoch=epoch, **kwargs)
        self.requests.claim_card(row['id'], use_html=kwargs.get('use_html', False))
        return self.requests.bind_card(row['id'], nonce=row['card']['nonce'], message_id=mid,
                                       owner=self.owner if owner is None else owner)

    def answer(self, row, **kwargs):
        card = row['card']
        mid = card['message_id']
        opts = kwargs or {'option': 0}
        source = {'kind': 'telegram', 'update_id': mid + 100, 'date': self.now,
                  'message_id': mid + ('answer' in opts)}
        return self.requests.answer(nonce=card['nonce'], message_id=mid, owner=card['owner'], chat=card['owner'],
                                    source=source, **opts)

    def read(self):
        return status.stored_owner_answers(self.store, clock=lambda: self.now)

    def test_writer_keeps_first_answer_after_close_and_preserves_full_words(self):
        from om_owner_requests import Refused

        open_card = self.card(9)
        self.requests.retire(self.card(12)['id'], 'closed')
        words = 'Line one\n\n  ' + '中文🙂' * 700 + '\nLast line'
        self.now += 30
        answered = self.answer(open_card, answer=words)
        self.assertEqual(answered['answer'], words)
        with self.assertRaises(Refused):
            self.answer(open_card, answer='A second answer')
        self.card(15)
        self.now += 899
        row, = self.read()['answers']
        self.assertEqual(row, {'title': 'Which fixture should we use?', 'answer': words,
                               'answered_at': answered['answered_at'], 'state': 'answered',
                               'delivery_status': 'pending', 'overdue': False,
                               'card_proof': status._owner_card_proof(open_card)})
        self.now += 1
        self.assertTrue(self.read()['answers'][0]['overdue'])
        self.requests.retire(open_card['id'], 'closed')
        row, = self.read()['answers']
        self.assertEqual((row['answer'], row['state'], row['delivery_status'], row['overdue']),
                         (words, 'closed', 'undelivered', True))

    def test_current_mail_writer_and_legacy_terminal_readback_settle_delivery(self):
        from om_owner_requests import Service

        first = self.answer(self.card(15, use_html=True))
        legacy = self.answer(self.card(20))
        retry = legacy['delivery']['retry_id']
        native_receipt = {'send': {'handle': self.sender['handle'], 'accepted': True,
                                  'prompt': {'requestId': retry, 'stages': ['turn_started'],
                                             'processIncarnation': self.sender['incarnationId']}}}
        native = types.SimpleNamespace(orca=Mock(side_effect=[
            {'ok': True, 'result': {'terminal': {**self.sender, 'connected': True}}},
            {'ok': True, 'result': {'run': {'id': 'run_asker', 'coordinator_handle': self.sender['handle']}}},
            {'ok': True, 'result': {'requestId': retry, 'method': 'terminal.send', 'receipt': native_receipt}},
        ]))
        admin = types.SimpleNamespace(store=self.store, wall=lambda: self.now, state=self.store.state, ready=lambda: True)
        service = Service(admin, native=native)
        # The legacy terminal writer saved this intent before attempting a native send.
        self.requests.update(legacy['id'], lambda row: (row.update(state='unknown'),
                                                        row['delivery'].update(attempted_at=self.now)))
        self.now += 900
        by_state = {row['state']: row for row in self.read()['answers']}
        self.assertEqual((by_state['unknown']['delivery_status'], by_state['unknown']['overdue']), ('unknown', True))
        with patch('om_admin_fam_pod.send_to_run', return_value={'state': 'verified', 'message': None}) as send:
            mail = service.deliver(first['id'])
            terminal = service.deliver(legacy['id'])
        send.assert_called_once()
        self.assertEqual(mail['delivery']['receipt']['stage'], 'mailbox_delivered')
        self.assertEqual(terminal['delivery']['receipt']['stage'], 'turn_started')
        with patch.object(native, 'orca', side_effect=AssertionError('The read must not inspect the seat')):
            result = self.read()
        self.assertEqual(result['coverage'], 'complete')
        self.assertEqual([(row['delivery_status'], row['overdue']) for row in result['answers']],
                         [('delivered', False), ('delivered', False)])

    def test_partial_records_keep_safe_answers_and_do_not_invent_delivery(self):
        safe = self.answer(self.card(20), answer='Use this exact result\nwith the second line')
        incomplete = self.answer(self.card(22), answer='Keep this answer too')
        self.requests.settle(incomplete['id'], 'delivered', receipt={'stage': 'mailbox_delivered'})
        bad = self.answer(self.card(24), answer='Open tg://private-fixture')
        self.requests.update(bad['id'], lambda row: row.update(answer='Open %74g%3A%2F%2Fprivate-fixture'))
        self.answer(self.card(26, owner=123456788))
        self.answer(self.card(28, epoch=2))
        unreadable = self.card(30)
        st.write_atomic(self.requests._path(unreadable['id']), b'{"schema":1,"schema":1}')
        self.now += 900
        result = self.read()
        self.assertEqual(result['coverage'], 'partial')
        self.assertEqual(result['omitted_answers'], 4)
        answers = {row['answer']: row for row in result['answers']}
        self.assertEqual(set(answers), {safe['answer'], incomplete['answer']})
        self.assertEqual(answers[incomplete['answer']]['delivery_status'], 'unavailable')
        self.assertIsNone(answers[incomplete['answer']]['overdue'])
        self.assertTrue(answers[safe['answer']]['overdue'])
        self.store.update_state(lambda state: state.update(epoch=3))
        self.assertEqual(self.read()['answers'], [])

    def test_captionless_photo_does_not_count_as_an_old_recipient_answer(self):
        previous_owner = self.owner - 1
        inbox = self.store.root / 'telegram-inbox'
        photo = self.answer(self.card(10, owner=previous_owner), answer='',
                            media_paths=(str(inbox / 'tg-110-abcd1234abcd.jpg'),))
        self.assertEqual((photo['state'], photo['answer']), ('answered', ''))
        self.assertEqual(self.read(), {'answers': [], 'coverage': 'complete', 'omitted_answers': 0})

        words = 'Current recipient answer'
        self.answer(self.card(14), answer=words)
        current = self.read()
        self.assertEqual((current['coverage'], current['omitted_answers']), ('complete', 0))
        self.assertEqual([row['answer'] for row in current['answers']], [words])

        self.answer(self.card(12, owner=previous_owner), answer='Private caption for the previous recipient',
                    media_paths=(str(inbox / 'tg-112-abcd1234abcd.jpg'),))
        mixed = self.read()
        self.assertEqual((mixed['coverage'], mixed['omitted_answers']), ('partial', 1))
        self.assertEqual([row['answer'] for row in mixed['answers']], [words])

    def test_unavailable_store_owner_or_control_never_looks_complete(self):
        self.assertEqual(self.read(), {'answers': [], 'coverage': 'complete', 'omitted_answers': 0})
        self.assertFalse(self.requests.root.exists())
        with self.store.lock():
            self.assertEqual(self.read()['reason'], 'busy')
        self.owner_read.return_value = ''
        self.assertEqual(self.read()['reason'], 'owner')
        self.owner_read.return_value = str(self.owner)
        self.answer(self.card(10))
        self.owner_read.side_effect = [str(self.owner), '234567890']
        self.assertEqual(self.read(), {'answers': [], 'coverage': 'unavailable', 'omitted_answers': 0,
                                       'reason': 'owner'})
        self.store.update_state(lambda state: state.update(mode='stopped'))
        self.assertEqual(self.read()['reason'], 'stopped')
        self.store.state_path.unlink()
        self.assertEqual(self.read()['reason'], 'control')
        self.store.lock_path.unlink()
        self.assertEqual(self.read()['reason'], 'store')
        self.assertFalse(self.store.lock_path.exists())


class StatusTests(unittest.TestCase):
    def test_report_readback_uses_the_verified_pane_worktree_for_an_explicit_objective(self):
        source = status.Sources(types.SimpleNamespace())
        report = {'role': 'coordinator', 'run': 'run_second', 'terminal': 'term_shared',
                  'incarnation': 'inc-exact', 'worktree': '/home/j3w1/worktrees/os/task-two',
                  'pane_worktree': '/home/j3w1/worktrees/os/task-one'}
        run = {'run': {'id': report['run'], 'coordinator_handle': report['terminal']}}
        pane = {'terminal': {'connected': True, 'handle': report['terminal'],
                             'incarnationId': report['incarnation'], 'worktreePath': report['pane_worktree']}}
        source.native = types.SimpleNamespace(orca=Mock(side_effect=[
            {'ok': True, 'result': run}, {'ok': True, 'result': pane},
            {'ok': True, 'result': run}, {'ok': True, 'result': pane}]))
        from time import monotonic
        self.assertTrue(source.idle_sender(report, monotonic() + 5))
        legacy = {key: value for key, value in report.items() if key != 'pane_worktree'}
        self.assertFalse(source.idle_sender(legacy, monotonic() + 5))

    def test_sources_omits_rotating_footer_display_route_reader(self):
        self.assertFalse(hasattr(status.Sources, 'agent_display_routes'))

    def test_pod_assignment_records_parse_routes_fallback_timing_and_fail_closed(self):
        pod = status.Row(repository='j3w1/os', objective='issue-590',
                  worktree='/home/j3w1/worktrees/os/issue-590', branch='orca/issue-590',
                  run='run_590', target='main', opened='2026-11-27T00:00:00Z',
                  unaccepted=(('a1', 'task_1', 'ctx_1'), ('a2', 'task_2', 'ctx_2')))
        req = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'fallback_tag': None}
        eff = {'agent': 'codex', 'model': 'gpt-6.1-terra', 'effort': 'high',
               'fallback_tag': 'same_provider_fallback', 'fallback_reason': 'sol  paused   for quota'}
        base = {
            'state': 'open', 'objective': pod.objective, 'run': pod.run, 'branch': pod.branch,
            'assignments': ['a1 implement running: Apply fix', 'a2 review running: Review fix'],
            'assignment_records': [
                {'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'Apply fix',
                 'void': False, 'requested_route': req, 'effective_route': eff,
                 'events': [{'kind': 'dispatched', 'at': 1795784556, 'detail': 'Apply fix'}]},
                {'assignment': 'a2', 'role': 'review', 'profile': 'review-deep', 'title': 'Review fix',
                 'void': False, 'requested_route': req, 'effective_route': None,
                 'events': [{'kind': 'dispatched', 'at': 1795784600, 'detail': 'Review fix'}]},
            ],
        }
        parsed = status._pod_assignment_roles(pod, base)
        self.assertTrue(parsed['a1']['assignment_record'])
        self.assertEqual(parsed['a1']['requested_route'], {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'})
        self.assertEqual(parsed['a1']['effective_route'], {
            'agent': 'codex', 'model': 'gpt-6.1-terra', 'effort': 'high',
            'fallback_tag': 'same_provider_fallback', 'fallback_reason': 'sol paused for quota',
        })
        self.assertEqual(parsed['a1']['dispatched_at'], 1795784556)
        self.assertTrue(parsed['a2']['assignment_record'])
        self.assertIsNone(parsed['a2']['effective_route'])
        self.assertEqual(parsed['a2']['requested_route'], {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'})
        self.assertEqual(parsed['a2']['dispatched_at'], 1795784600)

        # Void and mismatched role/task/dispatch fail closed by dropping the assignment
        void_detail = dict(base, assignment_records=[dict(base['assignment_records'][0], void=True)])
        self.assertNotIn('a1', status._pod_assignment_roles(pod, void_detail))
        wrong_role = dict(base, assignment_records=[dict(base['assignment_records'][0], role='review')])
        self.assertNotIn('a1', status._pod_assignment_roles(pod, wrong_role))
        wrong_dispatch = dict(base, assignment_records=[dict(base['assignment_records'][0], dispatch='ctx_other')])
        self.assertNotIn('a1', status._pod_assignment_roles(pod, wrong_dispatch))

        # Duplicate assignment_records keep assignment existence intact but fail closed on route and timing
        dup_detail = dict(base, assignment_records=[base['assignment_records'][0], base['assignment_records'][0]])
        dup_parsed = status._pod_assignment_roles(pod, dup_detail)['a1']
        self.assertEqual((dup_parsed['role'], dup_parsed['task'], dup_parsed['dispatch']),
                         ('implementer', 'task_1', 'ctx_1'))
        self.assertTrue(dup_parsed['assignment_record_invalid'])
        self.assertNotIn('effective_route', dup_parsed)
        self.assertNotIn('dispatched_at', dup_parsed)

        # Pod 0.23.5 legitimate observed routes with effort:null (model-suffix and canonical) + numeric at
        null_eff_detail = dict(base, assignment_records=[
            {'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'Apply fix',
             'void': False,
             'requested_route': {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'},
             'effective_route': {'agent': 'agy', 'model': 'gemini-4-neon-high', 'effort': None,
                                 'fallback_tag': 'cross_provider_fallback', 'fallback_reason': 'codex paused'},
             'events': [{'kind': 'dispatched', 'at': 1795784556, 'detail': 'Apply fix'}]},
            {'assignment': 'a2', 'role': 'review', 'profile': 'review-deep', 'title': 'Review fix',
             'void': False,
             'requested_route': {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': None},
             'effective_route': {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': None},
             'events': [{'kind': 'dispatched', 'at': 1795784600.5, 'detail': 'Review fix'}]},
        ])
        null_parsed = status._pod_assignment_roles(pod, null_eff_detail)
        self.assertTrue(null_parsed['a1']['assignment_record'])
        self.assertEqual(null_parsed['a1']['effective_route'], {
            'agent': 'antigravity', 'model': 'gemini-4-neon-high', 'effort': None,
            'fallback_tag': 'cross_provider_fallback', 'fallback_reason': 'codex paused',
        })
        self.assertEqual(null_parsed['a1']['dispatched_at'], 1795784556)
        self.assertTrue(null_parsed['a2']['assignment_record'])
        self.assertEqual(null_parsed['a2']['effective_route'],
                         {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': None})
        self.assertEqual(null_parsed['a2']['dispatched_at'], 1795784600.5)

        # Empty-string effort and unknown provider fail closed on route while preserving assignment existence
        empty_eff = dict(base, assignment_records=[dict(
            base['assignment_records'][0], effective_route={'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': ''})])
        self.assertTrue(status._pod_assignment_roles(pod, empty_eff)['a1']['assignment_record_invalid'])
        unknown_prov = dict(base, assignment_records=[dict(
            base['assignment_records'][0], effective_route={'agent': 'cursor', 'model': 'm1', 'effort': 'high'})])
        unk_parsed = status._pod_assignment_roles(pod, unknown_prov)['a1']
        self.assertTrue(unk_parsed['assignment_record_invalid'])
        self.assertNotIn('effective_route', unk_parsed)

        # Malformed route or duplicate/invalid dispatched events fail closed on route and timing
        bad_route = dict(base, assignment_records=[dict(base['assignment_records'][0], effective_route={'agent': 'codex'})])
        bad_parsed = status._pod_assignment_roles(pod, bad_route)['a1']
        self.assertTrue(bad_parsed['assignment_record_invalid'])
        self.assertNotIn('effective_route', bad_parsed)
        self.assertNotIn('dispatched_at', bad_parsed)

        dup_event = dict(base, assignment_records=[dict(base['assignment_records'][0], events=[
            {'kind': 'dispatched', 'at': 1795784556}, {'kind': 'dispatched', 'at': 1795784599},
        ])])
        dup_ev_parsed = status._pod_assignment_roles(pod, dup_event)['a1']
        self.assertTrue(dup_ev_parsed['assignment_record_invalid'])
        self.assertNotIn('dispatched_at', dup_ev_parsed)

        # Private typed _PodAssignmentRoles carries exact success vs failure while staying dict-compatible
        sole = status.Row(repository='j3w1/os', objective='issue-590',
                          worktree='/home/j3w1/worktrees/os/issue-590', branch='orca/issue-590',
                          run='run_590', target='main', opened='2026-11-27T00:00:00Z',
                          unaccepted=(('a1', 'task_1', 'ctx_1'),))
        src = status.Sources.__new__(status.Sources)
        src._native_halted = False
        failed_read = src.agent_assignment_roles(sole, 'os')
        self.assertIsInstance(failed_read, status._PodAssignmentRoles)
        self.assertFalse(failed_read.read_ok)
        self.assertEqual(failed_read, {})

        accepted_detail = {'state': 'open', 'objective': sole.objective, 'run': sole.run, 'branch': sole.branch,
                           'assignments': ['a1 implement accepted (integrated, succeeded): Done'],
                           'assignment_records': [
                               {'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'Done',
                                'void': False, 'requested_route': req, 'effective_route': eff,
                                'events': [{'kind': 'dispatched', 'at': 1795784556, 'detail': 'Done'},
                                           {'kind': 'accepted', 'at': 1795784656, 'detail': 'integrated, succeeded'}]},
                           ]}
        neg_read = status._pod_assignment_roles(sole, accepted_detail)
        self.assertIsInstance(neg_read, status._PodAssignmentRoles)
        self.assertTrue(neg_read.read_ok)
        self.assertEqual(neg_read, {})

        mismatch_detail = dict(accepted_detail, run='run_different')
        bad_read = status._pod_assignment_roles(sole, mismatch_detail)
        self.assertIsInstance(bad_read, status._PodAssignmentRoles)
        self.assertFalse(bad_read.read_ok)
        self.assertEqual(bad_read, {})

        # a18.1: Raw JSON bytes with a 4,301-digit timestamp on a1 + consistent accepted a2 through
        # successful_status and the fresh detail adapter keeps exact a1 attribution (route unavailable)
        # and clears true a2 only.
        pair = status.Row(repository='j3w1/os', objective='issue-590',
                          worktree='/home/j3w1/worktrees/os/issue-590', branch='orca/issue-590',
                          run='run_590', target='main', opened='2026-11-27T00:00:00Z',
                          unaccepted=(('a1', 'task_1', 'ctx_1'), ('a2', 'task_2', 'ctx_2')))
        huge_4301 = '1' + ('0' * 4300)
        raw_4301 = json.dumps({
            'state': 'open', 'objective': pair.objective, 'run': pair.run, 'branch': pair.branch,
            'assignments': [
                'a1 implement not read: First',
                'a2 review accepted (read, succeeded): Second',
            ],
            'assignment_records': [
                {'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'First',
                 'void': False, 'requested_route': req, 'effective_route': eff,
                 'events': [{'kind': 'dispatched', 'at': '__HUGE_AT__', 'detail': 'First'}]},
                {'assignment': 'a2', 'role': 'review', 'profile': 'review-deep', 'title': 'Second',
                 'void': False, 'requested_route': req, 'effective_route': eff,
                 'events': [{'kind': 'dispatched', 'at': 1795784556, 'detail': 'Second'},
                            {'kind': 'accepted', 'at': 1795784656, 'detail': 'read, succeeded'}]},
            ],
            'events': [],
        }).replace('"__HUGE_AT__"', huge_4301).encode()
        import om_admin_fam_pod as pod_native
        native_adapter = pod_native.Native('os', run=lambda *_a, **_k: (0, raw_4301, b''))
        decoded_4301 = native_adapter.pod_objective(pair.objective, local=True)
        self.assertIsInstance(decoded_4301, dict)
        self.assertNotIn(huge_4301, json.dumps(decoded_4301, allow_nan=False))
        huge_read = status._pod_assignment_roles(pair, decoded_4301)
        self.assertIsInstance(huge_read, status._PodAssignmentRoles)
        self.assertTrue(huge_read.read_ok)
        self.assertEqual(huge_read.read_reason, 'ok')
        self.assertEqual(set(huge_read), {'a1'})
        self.assertEqual((huge_read['a1']['role'], huge_read['a1']['title'],
                          huge_read['a1']['task'], huge_read['a1']['dispatch']),
                         ('implementer', 'First', 'task_1', 'ctx_1'))
        self.assertTrue(huge_read['a1']['assignment_record_invalid'])
        self.assertNotIn('effective_route', huge_read['a1'])
        self.assertNotIn('dispatched_at', huge_read['a1'])

    def test_pod_assignment_roles_maps_every_pod_role_including_investigate_to_scout(self):
        """Issue #861: implement -> implementer, review -> reviewer, investigate -> scout in local and batch reads."""
        route = {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'high'}
        records = (
            {'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'Build worker nodes',
             'void': False, 'requested_route': route, 'effective_route': route,
             'events': [{'kind': 'dispatched', 'at': 1795784556, 'detail': 'Build worker nodes'}]},
            {'assignment': 'a2', 'role': 'review', 'profile': 'review-deep', 'title': 'Review worker nodes',
             'void': False, 'requested_route': route, 'effective_route': route,
             'events': [{'kind': 'dispatched', 'at': 1795784557, 'detail': 'Review worker nodes'}]},
            {'assignment': 'a3', 'role': 'investigate', 'profile': 'scout-deep', 'title': 'Probe Agents map',
             'void': False, 'requested_route': route, 'effective_route': route,
             'events': [{'kind': 'dispatched', 'at': 1795784558, 'detail': 'Probe Agents map'}]},
        )
        pod = status.Row(
            repository=f'{c.GITHUB_USER}/os', objective='issue-861',
            worktree=f'{c.HOME}/worktrees/os/issue-861', branch='orca/issue-861',
            run='run_861', target='main', opened='2026-12-06T00:00:00Z',
            unaccepted=(('a1', 'task_1', 'ctx_1'), ('a2', 'task_2', 'ctx_2'), ('a3', 'task_3', 'ctx_3')),
            assignment_records=records, events=(),
        )
        detail = {
            'state': 'open', 'objective': pod.objective, 'run': pod.run, 'branch': pod.branch,
            'assignments': [
                'a1 implement running: Build worker nodes',
                'a2 review running: Review worker nodes',
                'a3 investigate running: Probe Agents map',
            ],
            'assignment_records': list(records),
            'events': [],
        }
        local_roles = status._pod_assignment_roles(pod, detail)
        self.assertTrue(local_roles.read_ok)
        self.assertEqual(
            {aid: local_roles[aid]['role'] for aid in ('a1', 'a2', 'a3')},
            {'a1': 'implementer', 'a2': 'reviewer', 'a3': 'scout'},
        )
        batch_roles = status.Sources(types.SimpleNamespace(store=None)).agent_assignment_roles(pod, 'os')
        self.assertTrue(batch_roles.read_ok)
        self.assertEqual(
            {aid: batch_roles[aid]['role'] for aid in ('a1', 'a2', 'a3')},
            {'a1': 'implementer', 'a2': 'reviewer', 'a3': 'scout'},
        )

    def test_live_owner_cards_require_current_complete_owner_receipts_and_safe_text(self):
        from om_owner_requests import Requests

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            requests = Requests(store, clock=lambda: 1000)
            row = requests.create(thread={'route': 'standalone', 'project': 'fixture', 'task': 'fixture'},
                                  source={'kind': 'orca'}, reference='fixture', question='A safe question?',
                                  expires_in_s=600, epoch=1)
            requests.claim_card(row['id'])
            row = requests.bind_card(row['id'], nonce=row['card']['nonce'], message_id=577, owner=123456789,
                                     destination_verified=True)
            sources = status.Sources(types.SimpleNamespace(store=store))
            with patch('om_admin.owner_telegram_id', return_value='123456789'):
                cards, coverage = sources.live_owner_cards(1100)
                self.assertEqual(coverage, 'complete')
                self.assertEqual([display for display, _ in cards],
                                 [{'kind': 'question', 'title': 'A safe question?', 'opened_at': 1000,
                                   'expires_at': 1600, 'work_id': None}])
                unproved = {key: value for key, value in row.items() if key != 'expires_at'}
                for changed, verdict in (
                    (dict(row, expires_at=1100), 'complete'),
                    (dict(row, epoch=2), 'complete'),
                    (dict(row, state='closed'), 'complete'),
                    (dict(row, state='answered', answer='Yes'), 'complete'),
                    (dict(row, state='unknown'), 'complete'),
                    (dict(row, silent=True), 'complete'),
                    (dict(row, followup_of='private'), 'complete'),
                    (dict(row, answer_in_tab=True), 'complete'),
                    (dict(row, question='Use ceq:' + row['card']['nonce'] + ':0'), 'partial'),
                    (dict(row, question='Use ' + 'ghp_' + 'Q' * 36), 'partial'),
                    (dict(row, question='Send to 123456789'), 'partial'),
                    (dict(row, card=dict(row['card'], owner=123456788)), 'partial'),
                    (dict(row, card=dict(row['card'], status='unknown')), 'partial'),
                    (dict(row, card=dict(row['card'], followup={'state': 'unknown', 'answer_source': {'private': 1}})),
                     'partial'),
                    (unproved, 'partial'),
                ):
                    with self.subTest(verdict=verdict, changed=set(changed) ^ set(row)):
                        sources.page_owner_requests = [changed, row]
                        cards, coverage = sources.live_owner_cards(1100)
                        self.assertEqual(coverage, verdict)
                        self.assertEqual(len(cards), 1)
                sources.page_owner_requests = [dict(row, expires_at=None, expires_in_s=None)]
                cards, coverage = sources.live_owner_cards(1100)
                self.assertEqual(coverage, 'complete')
                self.assertIsNone(cards[0][0]['expires_at'])
                sources.page_owner_requests = [row, dict(row)]
                self.assertEqual(sources.live_owner_cards(1100), ([], 'partial'))
                failed = dict(row, card=dict(row['card'], status='unknown', owner=None, message_id=None))
                incomplete = dict(row, card=dict(row['card'], parts={'state': 'unknown', 'message_ids': [577]}))
                historical = dict(row, card={k: v for k, v in row['card'].items() if k != 'destination_verified'})
                for unconfirmed in (failed, incomplete, historical):
                    sources.page_owner_requests = [unconfirmed]
                    [(display, _)], coverage = sources.live_owner_cards(1100)
                    self.assertEqual(coverage, 'complete')
                    self.assertTrue(display['not_delivered'])
                    self.assertNotIn('message_id', display)
                sources.page_owner_requests = [historical, row]
                cards, coverage = sources.live_owner_cards(1100)
                self.assertEqual(coverage, 'partial')
                self.assertEqual([display['not_delivered'] for display, _ in cards], [True])

    def test_undelivered_cards_do_not_crowd_out_actionable_cards(self):
        from om_work import board

        failed = [({'kind': 'question', 'title': f'Failed {i}', 'not_delivered': True}, {})
                  for i in range(board.OWNER_CARD_LIMIT + 1)]
        ready = {'kind': 'decision', 'title': 'Actionable card'}
        read = types.SimpleNamespace(live_owner_cards=lambda now: ([*failed, (ready, {})], 'complete'))
        view = board._view_owner_cards(read, [], now=1100, stale=False, verify_bindings=False)
        self.assertIn(ready, view['cards'])
        self.assertEqual(view['omitted_cards'], 1)
        self.assertTrue(all('card_id' not in card for card in view['cards']))

    def test_live_owner_card_read_does_not_initialize_records_or_the_store_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            def read():
                return status.Sources(types.SimpleNamespace(store=store)).live_owner_cards(1100)

            self.assertEqual(read(), ([], 'complete'))
            requests = store.root / 'owner-requests'
            self.assertFalse(requests.exists())
            requests.mkdir(mode=0o700)
            store.lock_path.unlink()
            self.assertEqual(read(), ([], 'unavailable'))
            self.assertFalse(store.lock_path.exists())

    def test_retired_work_report_reads_keep_the_empty_compatibility_shape(self):
        sources = status.Sources(types.SimpleNamespace(store=types.SimpleNamespace(root=pathlib.Path('/fixture'))))
        self.assertEqual(sources('work'), [])
        self.assertEqual(sources('idle-reports'), {})
        self.assertEqual(sources.status_history({'id': 'pod:os/issue-31'}), [])

    def test_explanation_matches_the_current_pane_run_epoch_and_recovery_objective(self):
        item = dict(run='run_fixture', worktree='/worktrees/fixture', branch='orca/fixture',
                    objective='issue-490', start_operation='op-000000000042')
        pane = dict(handle='term_fixture', incarnationId='inc-fixture', worktreePath=item['worktree'],
                    executionHostId='local', tabId='tab-fixture', leafId='leaf-fixture',
                    agentIdentity='codex', connected=True)
        holder = (pane, 'runtime-fixture', 1)
        source = status.Sources(types.SimpleNamespace(state=lambda: {'epoch': 2}))
        question = dict(epoch=2, state='open', kind='question', source={
            'kind': 'orca', 'observed': dict(pane), 'answer_run': 'run_old'})
        source.owner_requests = [question]
        source.wakes, source.recovery_records = {}, []
        self.assertFalse(source.explained(item, holder, 100))
        question['source']['answer_run'] = item['run']
        self.assertTrue(source.explained(item, holder, 100))
        question['expires_at'] = 99
        self.assertFalse(source.explained(item, holder, 100))
        source.wakes = {'wake:fixture': dict(epoch=1, run=item['run'], due=200, state='waiting')}
        self.assertFalse(source.explained(item, holder, 100))
        source.wakes['wake:fixture']['epoch'] = 2
        self.assertTrue(source.explained(item, holder, 100))
        source.wakes = {'wake:fixture': dict(epoch=2, to='run:' + item['run'], state='sending',
                                             subject='Watch: your wake · abcdef')}
        self.assertTrue(source.explained(item, holder, 100))
        source.wakes = {}
        entry = dict(kind='coordinator', project='fixture', worktree=item['worktree'], handle=pane['handle'],
                     incarnation=pane['incarnationId'], state='held', binding={'run': 'run_old'})
        source.recovery_records = [dict(epoch=2, entries=[entry])]
        with patch('om_orca_resume.source_binding') as verify:
            self.assertFalse(source.explained(item, holder, 100))
            verify.assert_not_called()
            entry['binding'] = {'run': item['run'], 'operation': item['start_operation']}
            self.assertTrue(source.explained(item, holder, 100))
            verify.assert_called_once_with(source.admin, source.recovery_records[0], entry)

    def test_live_idle_requires_matching_native_activity_before_and_after_pod(self):
        from om_admin_fam_pod import Native

        item = dict(project='os', run='run_fixture', worktree='/worktrees/fixture',
                    objective='issue-490', branch='orca/fixture', start_operation='op-000000000042')
        pane = dict(handle='term_fixture', incarnationId='inc-fixture', worktreePath=item['worktree'],
                    executionHostId='local', tabId='tab-fixture', leafId='leaf-fixture',
                    agentIdentity='codex', connected=True, lastOutputAt=90000)
        holder = (pane, 'runtime-fixture', 1)
        pod = {key: item[key] for key in ('objective', 'run', 'branch')} | {'state': 'open'}
        agent = dict(paneKey='tab-fixture:leaf-fixture', agentType='codex', state='idle', stateStartedAt=95000)
        worker = dict(paneKey='tab-fixture:worker', agentType='codex', state='working')

        def inventory(**changes):
            return dict(runtime='runtime-fixture', truncated=False, totalCount=1,
                        hostScope={'hostIds': ['local'], 'omittedHostIds': []},
                        worktrees=[{'path': item['worktree'], 'hostId': 'local', 'agents': [dict(agent, **changes), worker]}])

        source = status.Sources(types.SimpleNamespace())
        source.holder = Mock(return_value=holder)
        source.native = Native(item['project'])
        source.native.call = Mock(return_value=(0, json.dumps(pod).encode(), b''))
        source.activity = Mock(return_value=inventory(state='working'))
        with patch.object(status.time, 'time', return_value=110), patch.object(status.time, 'monotonic', return_value=1):
            self.assertEqual(source.observe_pod(item, inventory(), 28)['state'], 'unknown')
            source.activity.return_value = inventory()
            seen = source.observe_pod(item, inventory(), 28)
            self.assertEqual((seen['quiet'], seen['at']), (['idle', 95000, 90000], 110))
            waiting = inventory(state='waiting', waitingOn='unknown')
            source.activity.return_value = waiting
            self.assertEqual(source.observe_pod(item, waiting, 28)['state'], 'unknown')
            waiting = inventory(state='waiting', waitingOn='owner')
            source.activity.return_value = waiting
            self.assertEqual(source.observe_pod(item, waiting, 28)['state'], 'explained')
            for partial in (inventory(state='working', stateStartedAt=None),
                            inventory(state='waiting', stateStartedAt=111000, waitingOn='owner')):
                source.activity.return_value = partial
                self.assertEqual(source.observe_pod(item, partial, 28)['state'], 'unknown')
            source.native.call.return_value = (0, json.dumps(dict(pod, state='closed')).encode(), b'')
            source.holder.side_effect = [holder, (pane, 'runtime-fixture', 2), holder, holder]
            self.assertEqual(source.observe_pod(item, inventory(), 28), {})
            self.assertEqual(source.observe_pod(item, inventory(), 28), {'state': 'closed'})

    def test_issue_why_is_explicit_and_scrubbed_before_the_snapshot(self):
        from unittest.mock import Mock
        literal = 'fixture' + '123!22'
        raw = [{'number': 1, 'why': 'The sample password=' + literal},
               {'number': 2, 'body': 'Some prose without a Why'}]
        source = status.Sources(types.SimpleNamespace())
        source.native = Mock()
        source.native.call.return_value = (0, json.dumps(raw).encode(), b'')
        rows = source('github')
        self.assertNotIn(literal, json.dumps(rows))
        self.assertNotIn('body', rows[1])
        args = source.native.call.call_args.args[0]
        self.assertIn('body', args[args.index('--json') + 1].split(','))

    EDGE = {'address': '198.51.100.35', 'user': 'j3w1', 'host_key': 'ssh-ed25519 ' + 'A' * 68}

    def edge_read(self, capability, version, at, state='succeeded', ident='op-000000000009', edge=None):
        return {'id': ident, 'capability': capability, 'class': 'O', 'state': state, 'updated_at': at,
                'plan': {'facts': {'edge': dict(edge or self.EDGE), 'api_version': 'ce-edge/v1',
                                   'capability': capability, 'hostname': None}},
                'steps': [{'state': state, 'native': {'version': version, 'checks': {}}}]}

    def lines(self, dev, operations):
        return status.release_lines(dev, operations, edge=self.EDGE)

    def test_gateway_version_requires_the_latest_matching_health_observation(self):
        dev = {'state': 'ok', 'version': '4.6.161', 'source_commit': 'a' * 40, 'manifest_digest': 'b' * 64}
        reads = [self.edge_read('edge.health', '4.6.159', '2026-11-13T20:00:00+00:00', ident='op-000000000001'),
                 self.edge_read('edge.health', '4.6.160', '2026-11-14T01:06:39.272620+00:00', ident='op-000000000002'),
                 self.edge_read('edge.health', '4.6.162', '2026-11-14T01:11:00+00:00', state='failed'),
                 self.edge_read('edge.health', 'not-a-version', '2026-11-14T01:12:00+00:00'),
                 self.edge_read('edge.preview.list', '4.6.163', '2026-11-14T01:13:00+00:00')]
        import datetime as dt
        t0 = support.configured_time(dt.datetime.fromisoformat('2026-11-13T20:00:00+00:00'))
        t1 = support.configured_time(dt.datetime.fromisoformat('2026-11-14T01:06:39.272620+00:00'))
        t2 = support.configured_time(dt.datetime.fromisoformat('2026-11-14T01:11:00+00:00'))
        t3 = support.configured_time(dt.datetime.fromisoformat('2026-11-14T01:12:00+00:00'))
        lines = self.lines(dev, reads[:2])
        self.assertEqual(lines[0], f'Dev 4.6.161 · Gateway 4.6.160 observed by edge.health on {t1.month_day} at {t1.hhmm}{t1.suffix}')
        observed = status.gateway_reading(reads[:2], self.EDGE)
        self.assertEqual((observed[0].isoformat(), *observed[1:]),
                         (t1.iso, '4.6.160', 'op-000000000002'))
        same = self.lines(dict(dev, version='4.6.160'), reads[:2])[0]
        self.assertEqual(same, f'Dev 4.6.160 · Gateway 4.6.160 observed by edge.health on {t1.month_day} at {t1.hhmm}{t1.suffix}')
        found = self.lines(dev, reads[:1])[0]
        self.assertEqual(found, f'Dev 4.6.161 · Gateway 4.6.159 observed by edge.health on {t0.month_day} at {t0.hhmm}{t0.suffix}')
        for attempts, t_exp in ((reads[:3], t2), (reads, t3), (reads[:2] + [reads[1]], t1)):
            with self.subTest(clock=t_exp.hhmm):
                self.assertEqual(self.lines(dev, attempts)[0],
                                 f'Dev 4.6.161 · Gateway version unknown (last attempt {t_exp.month_day} at {t_exp.hhmm}{t_exp.suffix})')
        # Only observations for the accepted target count. An unusable timestamp cannot establish order.
        foreign = self.edge_read('edge.health', '4.6.170', '2026-11-14T02:00:00+00:00',
                                 edge=dict(self.EDGE, address='198.51.100.11'))
        overflow = self.edge_read('edge.health', '4.6.171', '9999-12-31T23:59:00+00:00')
        self.assertEqual(self.lines(dev, [foreign, *reads[:2]])[0], lines[0])
        self.assertEqual(self.lines(dev, [overflow, *reads])[0], 'Dev 4.6.161 · Gateway version unknown')
        self.assertEqual(status.release_lines(dev, reads)[0], 'Dev 4.6.161 · Gateway version unknown')
        t4 = support.configured_time(dt.datetime.fromisoformat('2026-11-14T01:20:00+00:00'))
        t5 = support.configured_time(dt.datetime.fromisoformat('2026-11-14T01:40:00+00:00'))
        later = self.edge_read('edge.health', '4.6.161', '2026-11-14T01:20:00+00:00')
        self.assertEqual(self.lines(dev, [later, *reads])[0],
                         f'Dev 4.6.161 · Gateway 4.6.161 observed by edge.health on {t4.month_day} at {t4.hhmm}{t4.suffix}')
        moved = self.edge_read('edge.health', '4.6.160', '2026-11-14T01:20:00+00:00')
        self.assertEqual(self.lines(dev, [moved, *reads])[0],
                         f'Dev 4.6.161 · Gateway 4.6.160 observed by edge.health on {t4.month_day} at {t4.hhmm}{t4.suffix}')
        rotated = dict(self.EDGE, host_key='ssh-ed25519 ' + 'B' * 68)
        lines = lambda ops: status.release_lines(dev, ops, edge=rotated)
        self.assertEqual(lines([moved])[0], 'Dev 4.6.161 · Gateway version unknown')
        fresh = self.edge_read('edge.health', '4.6.161', '2026-11-14T01:40:00+00:00', edge=rotated)
        self.assertEqual(lines([moved, fresh])[0],
                         f'Dev 4.6.161 · Gateway 4.6.161 observed by edge.health on {t5.month_day} at {t5.hhmm}{t5.suffix}')

    def test_a_malformed_edge_time_never_stops_the_status_refresh(self):
        def read(name):
            if name == 'operations':
                return [self.edge_read('edge.health', '4.6.160', '9999-12-31T23:59:00+00:00'),
                        {'id': 'op-x', 'class': 'M', 'state': 'failed', 'capability': 'dev.x', 'updated_at': '9999-12-31T23:59:00'}]
            if name == 'edge':
                return dict(self.EDGE)
            return {'state': 'ok', 'version': '4.6.161'} if name == 'dev' else []
        result = status.generate(read, now=1000)
        self.assertIn('Dev 4.6.161 · Gateway version unknown', result['digest'])

    def test_the_operations_line_names_the_two_capabilities_that_failed_most(self):
        at = '2026-11-14T00:30:00+00:00'
        import datetime
        now = datetime.datetime(2026, 11, 14, 1, 0, tzinfo=datetime.timezone.utc).timestamp()
        ops = ([{'class': 'M', 'state': 'failed', 'capability': 'pod.objective.message', 'updated_at': at}] * 17
               + [{'class': 'M', 'state': 'unknown', 'capability': 'dev.quota.continue', 'updated_at': at}] * 15
               + [{'class': 'D', 'state': 'interrupted', 'capability': 'dev.roles.resume', 'updated_at': at}] * 3
               + [{'class': 'D', 'state': 'succeeded', 'capability': 'dev.roles.reconcile', 'updated_at': at}] * 10
               + [{'class': 'O', 'state': 'failed', 'capability': 'edge.health', 'updated_at': at}] * 40)
        self.assertEqual(status.finished_line(ops, now),
                         'Operations finished in the last 12 hours: 10 done, 35 failed or unknown '
                         '(pod.objective.message 17, dev.quota.continue 15; reads not counted).')
        self.assertEqual(status.finished_line(ops[-50:], now), 'Operations finished in the last 12 hours: 10 done, '
                         '0 failed or unknown (reads not counted).')

    def test_role_supersession_is_excluded_from_the_failure_tally(self):
        import datetime
        at = '2026-11-14T00:30:00+00:00'
        now = datetime.datetime.fromisoformat(at).timestamp()
        failed = {'id': 'op-000000000011', 'class': 'D', 'state': 'failed', 'capability': 'dev.roles.resume',
                  'updated_at': at}
        settled = dict(failed, id='op-2e871321402f', role_supersession={'operation': 'op-bab79d879d18'})
        self.assertEqual(status.finished_line([failed, settled], now),
                         'Operations finished in the last 12 hours: 0 done, 1 failed or unknown '
                         '(dev.roles.resume 1; reads not counted).')

    def test_a_reconcile_settled_by_a_later_reconcile_is_excluded_from_the_failure_tally(self):
        import datetime
        at = '2026-11-14T00:30:00+00:00'
        now = datetime.datetime.fromisoformat(at).timestamp()
        failed = {'id': 'op-000000000011', 'class': 'D', 'state': 'failed', 'capability': 'dev.roles.reconcile',
                  'updated_at': at}
        settled = dict(failed, id='op-2e871321402f', role_reconcile_verified={'operation': 'op-bab79d879d18'})
        self.assertEqual(status.finished_line([failed, settled], now),
                         'Operations finished in the last 12 hours: 0 done, 1 failed or unknown '
                         '(dev.roles.reconcile 1; reads not counted).')
        self.assertEqual(status.finished_line([settled] * 20, now),
                         'Operations finished in the last 12 hours: 0 done, 0 failed or unknown (reads not counted).')

    def test_notice_and_answered_requests_are_not_steps_for_j3w1(self):
        rows = [{'id': 'oq-1', 'kind': 'question', 'state': 'open', 'project': 'test',
                 'task': 'job', 'question': 'Choose <one>\nsecond line', 'message_id': 41},
                {'id': 'oq-2', 'kind': 'notice', 'state': 'open'},
                {'id': 'oq-3', 'kind': 'question', 'state': 'answered'}]
        lines = status.request_lines(rows)
        self.assertEqual(len(lines), 1)
        self.assertIn('Choose <one> second line', lines[0])
        self.assertIn('41', lines[0])

    def test_a_long_question_keeps_its_request_handle_and_card(self):
        row = {'id': 'oq-84461b3d0c3716715715568f', 'kind': 'question', 'state': 'open', 'project': 'theme',
               'task': 'lead', 'question': 'Allow the named waiver? ' + 'word ' * 140, 'message_id': 4711}
        self.assertGreater(len(row['question']), 700)
        for limit in (330, 140):
            text = status.request_lines([row], limit)[0]
            self.assertTrue(text.startswith('[request oq-84461b3d0c3716715715568f; Telegram card 4711] theme/lead: Allow'))
            self.assertTrue(text.endswith('…'))
            self.assertLessEqual(len(text), limit + 80)
        self.assertIn('Telegram card not delivered', status.request_lines([dict(row, message_id=None)])[0])

    def worst_case(self, name):
        if name == 'requests':
            return [{'id': 'oq-%d' % i, 'kind': 'question', 'state': 'open', 'project': 'test', 'task': 'job%d' % i,
                     'question': 'Question %d? ' % i + 'word ' * 200, 'message_id': 40 + i} for i in (1, 2, 3)]
        if name == 'orca':
            return {'worktrees': [{'repo': 'test', 'displayName': 'Task %d' % i, 'agents': [{'state': 'working'}]}
                                  for i in range(30)], 'truncated': True}
        if name == 'pod':
            return [om_pod_reads.Row(objective='job%d' % i, repository='j3w1/test', problem='log_damaged')
                    for i in range(30)]
        if name == 'roles':
            return [{'project': 'test', 'role': 'lead', 'state': 'parked', 'reason': 'quota ' * 80}] * 5
        if name == 'operations':
            at = '2026-11-13T00:30:00+00:00'      # 08:30 China time, half an hour before the digest below
            return [{'id': 'op-1', 'class': 'M', 'state': 'succeeded', 'updated_at': at},
                    {'id': 'op-2', 'class': 'R', 'state': 'completed-after-cancel', 'updated_at': at},
                    {'id': 'op-3', 'class': 'M', 'state': 'failed', 'capability': 'dev.other', 'updated_at': at},
                    {'id': 'op-4', 'class': 'D', 'state': 'unknown', 'capability': 'dev.fixture', 'updated_at': at},
                    {'id': 'op-5', 'class': 'O', 'state': 'succeeded', 'updated_at': at},
                    {'id': 'op-6', 'class': 'M', 'state': 'rejected', 'updated_at': at},
                    {'id': 'op-7', 'class': 'M', 'state': 'succeeded', 'updated_at': '2026-11-12T12:00:00+00:00'},
                    {'id': 'op-8', 'class': 'M', 'state': 'succeeded'}]
        if name == 'github':
            return [{'number': i, 'title': 'Issue', 'repository': {'nameWithOwner': f'{c.GITHUB_USER}/' + ('a' if i % 3 else 'b')}}
                    for i in range(9)]
        return {'state': 'ok', 'version': '4.6.156'} if name == 'dev' else []

    def test_the_digest_is_eight_lines_at_most_with_two_needs_rows_versions_and_finished_operations(self):
        import datetime
        now_dt = datetime.datetime(2026, 11, 13, 1, 0, tzinfo=datetime.timezone.utc)
        now = now_dt.timestamp()
        result = status.generate(self.worst_case, now=now)
        digest = result['digest'].splitlines()
        self.assertEqual(len(digest), 8)
        t = support.configured_time(now_dt)
        self.assertEqual(digest[0], f'OS status — {t.month_day} {t.hhmm}{t.suffix}')
        self.assertTrue(digest[1].startswith(f'Needs {OWNER_NAME} 1/3: [request oq-1; Telegram card 41] test/job1: Question 1?'))
        self.assertTrue(digest[2].startswith(f'Needs {OWNER_NAME} 2/3: [request oq-2; Telegram card 42] test/job2: Question 2?'))
        self.assertNotIn('oq-3', result['digest'])
        self.assertIn('oq-3', result['text'])
        self.assertEqual(digest[3], 'Running / open: 30; the list is on the Workboard at /.')
        self.assertTrue(digest[4].startswith('Paused / held: 6; test lead: parked (role record; reason quota'))
        self.assertEqual(digest[5], 'Dev 4.6.156 · Gateway version unknown')
        self.assertEqual(digest[6], 'Operations finished in the last 12 hours: 2 done, 2 failed or unknown '
                                    '(dev.other 1, dev.fixture 1; reads not counted).')
        self.assertTrue(digest[7].startswith('Reading gaps: Orca: incomplete; Pod: job0 log_damaged'))
        self.assertTrue(all(len(row) <= 320 for row in digest))
        self.assertIn(digest[6], result['text'].splitlines())
        # One line per repository replaces the issue list.
        self.assertIn('GitHub: 9 open issues read', result['text'])
        self.assertIn(f'- {c.GITHUB_USER}/a: 6 open', result['text'])
        self.assertIn(f'- {c.GITHUB_USER}/b: 3 open', result['text'])
        self.assertNotIn('Issue', result['text'])

    def test_an_empty_reading_is_a_short_digest_and_a_missing_source_is_one_gap(self):
        def read(name):
            if name in ('orca', 'pod', 'operations'):
                raise ValueError('PRIVATE-FIXTURE')
            return {} if name == 'dev' else []
        result = status.generate(read, now=1000)
        digest = result['digest'].splitlines()
        self.assertEqual(digest[1:], [f'Needs {OWNER_NAME}: none recorded.', 'Running / open: 0; the list is on the Workboard at /.',
                                      'Paused / held: 0.', 'Dev unknown · Gateway version unknown',
                                      'Reading gaps: Pod: unknown; Orca: unknown; Operations: unknown'])
        self.assertNotIn('unknown shape', result['text'])
        self.assertNotIn('Operations finished', result['text'])

    def test_unknown_source_is_visible_and_raw_terminal_content_never_persists(self):
        def read(name):
            if name == 'orca':
                return {'worktrees': [{'repo': 'test', 'path': '/task', 'displayName': 'Task',
                    'status': 'working', 'terminalVerdict': 'live', 'unverifiableTerminalCount': 0,
                    'preview': 'PRIVATE-FIXTURE', 'agents': [{'state': 'working', 'prompt': 'PRIVATE-FIXTURE'}]}],
                    'truncated': True}
            if name == 'pod':
                return [om_pod_reads.Row(objective='job', repository='j3w1/test', worktree='/task', run='run_123')]
            raise ValueError('PRIVATE-FIXTURE')
        result = status.generate(read, now=1000)
        self.assertIn('GitHub: unknown', result['text'])
        self.assertIn('Orca: incomplete', result['text'])
        self.assertIn('Task', result['text'])
        self.assertIn('run_123', result['text'])
        self.assertNotIn('PRIVATE-FIXTURE', json.dumps(result))
        self.assertNotIn('paused', result['text'].split('Running / open:')[1].split('Paused / held:')[0])
        self.assertLessEqual(len(result['digest'].splitlines()), 15)

    def test_stale_and_future_snapshots_never_claim_current_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            self.assertIn('unavailable', status.read_text(root, now=1000))
            st.write_atomic(root / 'om-status.json', st.canonical(
                {'generated_at': 1000, 'text': '<unsafe> running', 'digest': 'digest'}))
            self.assertEqual(status.read_text(root, now=1100), '<unsafe> running')
            self.assertIn('STALE — age 361s', status.read_text(root, now=1361))
            self.assertNotIn('STALE', status.read_text(root, now=1330))
            self.assertIn('STALE', status.read_text(root, now=2300))
            self.assertIn('STALE', status.read_text(root, now=900))
            self.assertIn('STALE', status.read_text(root, now=999.9))

    def test_timer_hook_catches_failure_without_disrupting_watch_or_sweep(self):
        import om_monitor
        mon = om_monitor.Monitor(root=pathlib.Path('/unused'), admin=lambda: object())
        with patch.object(status, 'refresh', side_effect=ValueError('private details')):
            state = {}
            mon.refresh_status(state, 1000)
        self.assertEqual(state['om_status'], {'status': 'unknown', 'reason': 'ValueError'})

    def test_telegram_action_reads_cache_before_creating_flow(self):
        from om_work import projection as om_proj
        import om_telegram_results as family
        admin = types.SimpleNamespace(store=types.SimpleNamespace(root=pathlib.Path('/private/admin')))
        with patch.object(om_proj, 'read_published', return_value={'board': {'work': [{'project': 'demo', 'title': '<unsafe>'}]}}):
            result = family.relay_work(admin, {'v': 1, 'op': 'relay.work', 'action': 'status'}, {})
        self.assertIn('&lt;unsafe&gt;', result['reply_html'])

    def test_telegram_escaping_respects_utf16_limit_and_digest_line_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            st.write_atomic(root / 'om-status.json', st.canonical(
                {'generated_at': 1000, 'text': 'full', 'digest': '<&😀' * 3000}))
            text = status.telegram_text(root, now=1000)
            self.assertNotIn('<', text)
            self.assertLessEqual(len(text.encode('utf-16-le')) // 2, 4096)

    def test_refresh_publishes_private_replaceable_text_and_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            admin = types.SimpleNamespace(store=types.SimpleNamespace(root=root / 'admin'))
            def read(name):
                if name in ('dev', 'pod', 'orca'):
                    return {}
                return []
            status.refresh(lambda: admin, now=1000, read=read)
            folder = root / 'monitor'
            self.assertEqual((folder / 'om-status.txt').read_text().rstrip(), status.read_text(folder, now=1000))
            self.assertEqual((folder / 'om-status.txt').stat().st_mode & 0o777, 0o600)

    def test_refresh_captures_and_replaces_only_current_public_bot_proof(self):
        import om_monitor
        import om_orca_quota
        import om_telegram_relay as relay

        proof = {'username': 'CeDev_TestBot', 'fresh_until': 1025}
        accepted = {'ok': True, 'token': 'accepted', 'identity': 'ok', 'public_bot': proof,
                    'bot_id_sha256': 'private-fixture-id-hash', 'deliveries': [{'message_id': 123456789}]}

        def generate(_read, *, now, previous, silent_proofs):
            return {'generated_at': now, 'board': {}, 'text': 'status', 'digest': 'digest'}

        with tempfile.TemporaryDirectory() as tmp, patch.object(status, 'generate', side_effect=generate), \
                patch.object(om_orca_quota, '_default_orca_read', return_value={'ok': True, 'result': {}}), \
                patch.object(status.time, 'time', return_value=1000), patch.object(relay, 'control') as control:
            root = pathlib.Path(tmp)
            admin = types.SimpleNamespace(store=types.SimpleNamespace(root=root / 'admin'))
            monitor = om_monitor.Monitor(root=root / 'monitor', admin=lambda: admin)
            cached = root / 'monitor' / 'om-status.json'
            control.return_value = accepted
            monitor.refresh_status({}, 1000)
            self.assertEqual(json.loads(cached.read_text())['board'], {'public_bot': proof})
            self.assertNotIn('CeDev_TestBot', (root / 'monitor' / 'om-status.txt').read_text())
            self.assertNotIn('private-fixture-id-hash', cached.read_text())
            self.assertNotIn('123456789', cached.read_text())
            control.assert_called_once_with({'v': 1, 'op': 'status'}, timeout=0.25)

            for reply in (dict(accepted, ok=False), dict(accepted, token='rejected'),
                          dict(accepted, identity='mismatch'), dict(accepted, public_bot=None),
                          dict(accepted, public_bot=dict(proof, username='CeDevBot/644')),
                          dict(accepted, public_bot=dict(proof, fresh_until=1000)),
                          dict(accepted, public_bot=dict(proof, fresh_until=1700)),
                          dict(accepted, public_bot=dict(proof, fresh_until=float('inf'))),
                          dict(accepted, public_bot=dict(proof, private_id=123456789)), [],
                          TimeoutError('fixture'), PermissionError('fixture'), ValueError('invalid JSON')):
                with self.subTest(reply=reply):
                    control.reset_mock()
                    control.side_effect = reply if isinstance(reply, Exception) else None
                    control.return_value = reply
                    state = {}
                    monitor.refresh_status(state, 1000)
                    self.assertEqual(state['om_status'], {'status': 'generated', 'at': 1000})
                    self.assertNotIn('public_bot', json.loads(cached.read_text())['board'])
                    control.assert_called_once_with({'v': 1, 'op': 'status'}, timeout=0.25)

    def test_closed_issue_read_overlaps_the_open_inventory_and_is_not_retried(self):
        import threading

        closed_started = threading.Event()
        overlapped = []

        def read(kind):
            if kind == 'github':
                overlapped.append(closed_started.wait(2))
                return []
            if kind == 'closed':
                closed_started.set()
                raise ValueError('fixture closed read unavailable')
            if kind in ('orca', 'dev'):
                return {}
            if kind == 'edge':
                return None
            return []

        source = Mock(side_effect=read, spec=read)
        result = status.generate(source, now=1000)
        self.assertEqual(overlapped, [True])
        self.assertEqual(sum(call.args == ('closed',) for call in source.call_args_list), 1)
        self.assertIn('GitHub closed issues: unknown', result['board']['gaps'])

    def test_open_and_closed_overlap_withholds_the_closure_and_records_a_gap(self):
        now = 1790000000
        issue = {'number': 559, 'title': 'fixture',
                 'url': f'https://github.com/{c.GITHUB_USER}/os/issues/559',
                 'repository': {'nameWithOwner': f'{c.GITHUB_USER}/os'}}
        closed = dict(issue, closedAt=status.dt.datetime.fromtimestamp(now - 30, status.dt.timezone.utc).isoformat())
        data = {'github': [issue], 'closed': [closed], 'orca': {}, 'dev': {}}
        result = status.generate(lambda source: data.get(source, []), now=now)
        row, = [row for row in result['board']['work'] if row['id'] == 'os#559']
        self.assertNotEqual(row['lane'], 'done')
        self.assertIn('GitHub os#559: open and closed readings disagree', result['board']['gaps'])
        self.assertIn('closed', result['board']['incomplete'])

    def test_failed_text_write_preserves_the_shared_snapshot_timestamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            snapshot = root / 'om-status.json'
            original = {'generated_at': 900, 'text': 'old text', 'digest': 'old digest', 'board': {}}
            replacement = dict(original, generated_at=1000, text='new text')
            st.write_atomic(snapshot, st.canonical(original))
            writer = st.write_atomic

            def write(path, data):
                if path.name == 'om-status.txt':
                    raise OSError('text write failed')
                writer(path, data)

            with patch.object(status, 'generate', return_value=replacement), patch.object(st, 'write_atomic', side_effect=write):
                with self.assertRaisesRegex(OSError, 'text write failed'):
                    status.refresh(None, read=lambda _: None, root=root, now=1000)
            self.assertEqual(st.read_json(snapshot), original)

    def test_refresh_only_exposes_silent_proofs_when_both_snapshot_writes_succeed(self):
        proof = {'item': {'incarnation': 'inc-private-fixture'}, 'qualified': True}

        def generate(_read, *, now, previous, silent_proofs):
            silent_proofs.append(proof)
            return {'generated_at': now, 'board': {}, 'text': 'status', 'digest': 'digest'}

        for fail_at in (1, 2, None):
            with self.subTest(fail_at=fail_at), tempfile.TemporaryDirectory() as tmp:
                root, collected = pathlib.Path(tmp), []
                writer = status.st.write_atomic
                writes = []

                def write(path, data):
                    writes.append(path.name)
                    self.assertEqual(collected, [])
                    if len(writes) == fail_at:
                        raise OSError('mocked snapshot write failure')
                    writer(path, data)

                with patch.object(status, 'generate', side_effect=generate), \
                     patch.object(status.st, 'write_atomic', side_effect=write):
                    if fail_at:
                        with self.assertRaisesRegex(OSError, 'mocked snapshot write failure'):
                            status.refresh(None, read=lambda _: None, root=root, now=1000, silent_proofs=collected)
                        self.assertEqual(collected, [])
                    else:
                        self.assertEqual(status.refresh(None, read=lambda _: None, root=root, now=1000,
                                                        silent_proofs=collected), {'status': 'generated', 'at': 1000})
                        self.assertEqual(collected, [proof])
                        self.assertNotIn('inc-private-fixture', (root / 'om-status.json').read_text())
                        self.assertNotIn('inc-private-fixture', (root / 'om-status.txt').read_text())


    def test_sources_use_real_module_apis_and_shared_pod_reader(self):
        from unittest.mock import create_autospec
        from om_admin_fam_pod import Native
        native = create_autospec(Native, instance=True)
        fixture = support.ROOT / 'tests/fixtures/pod-022/status-all.json'
        rows = om_pod_reads.objectives(0, fixture.read_bytes())
        native.pod_objectives.return_value = rows
        native.orca.return_value = {'ok': True, 'result': {'worktrees': [], 'truncated': False,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}}
        def call(argv, **kwargs):
            if argv[0] == 'gh':
                return 0, b'[]', b''
            self.fail('Unexpected source command')
        native.call.side_effect = call
        admin = types.SimpleNamespace(store=types.SimpleNamespace(list=lambda **kw: []))
        request = {'id': 'oq-1', 'state': 'open', 'kind': 'question', 'question': 'Choose',
            'thread': {'project': 'test', 'task': 'job'}, 'card': {'message_id': 41, 'status': 'sent', 'nonce': 'abc'}}
        with patch('om_admin_fam_pod.Native', return_value=native), \
             patch('om_kit.installed_release', return_value={'state': 'ok', 'version': '4.6.1'}) as installed, \
             patch('om_owner_requests.Requests') as requests, patch('om_roles_thin.RoleRecords') as roles:
            requests.return_value.rows.return_value = [request]
            roles.return_value.rows.return_value = []
            source = status.Sources(admin)
            result = status.generate(source, now=1000)
        installed.assert_called_once_with()
        native.pod_objectives.assert_called_once_with(timeout=12)
        native.orca.assert_any_call('worktree', 'ps', '--limit', '1000', timeout=12, bounded_read=True)
        self.assertIn('Dev 4.6.1 · Gateway version unknown', result['text'])
        self.assertIn('Choose', result['text'])
        self.assertIn('Reading gaps: none', result['text'])
        self.assertIs(result['board']['pod_inventory_observed'], True)
        self.assertIs(result['board']['pod_hold_reports_observed'], False)
        self.assertFalse(any(row.get('pod_hold') for row in result['board']['work']))
        with patch.object(native, 'pod_objectives', return_value=[]), \
             patch('om_kit.installed_release', return_value={}), \
             patch('om_owner_requests.Requests.rows', return_value=[]), \
             patch('om_roles_thin.RoleRecords.rows', return_value=[]), \
             patch('om_orca_resume._manifests', return_value=[]):
            empty = status.generate(source, now=1000)['board']
        self.assertIs(empty['pod_inventory_observed'], True)
        self.assertIs(empty['pod_hold_reports_observed'], False)
        self.assertFalse(any(row.get('pod_objective') for row in empty['work']))

    def test_partial_pod_and_orca_readings_are_visible_and_stopped_is_terminal(self):
        def read(name):
            if name == 'pod':
                return [om_pod_reads.Row(objective='broken-log', repository='j3w1--test', problem='log_damaged')]
            if name == 'orca':
                return {'worktrees': [{'displayName': 'Task', 'repo': 'test', 'terminalVerdict': 'unverifiable',
                    'unverifiableTerminalCount': 1, 'agents': [{'state': 'working'}]}], 'truncated': False,
                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
            if name == 'operations':
                return [{'id': 'op-settled', 'state': 'safely-stopped', 'capability': 'owner.exec'}]
            return {} if name == 'dev' else []
        text = status.generate(read, now=1000)['text']
        self.assertIn('Pod: broken-log log_damaged', text)
        self.assertIn('terminal=unverifiable; unverifiable=1', text)
        self.assertNotIn('Orca working', text)
        self.assertNotIn('op-settled', text)

    def test_inactive_orca_worktree_is_not_a_gap(self):
        def read(name):
            if name == 'orca':
                return {'worktrees': [{'displayName': 'Inactive', 'terminalVerdict': 'none',
                    'unverifiableTerminalCount': 0, 'agents': [], 'liveTerminalCount': 0}],
                    'truncated': False, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
            return {} if name == 'dev' else []
        text = status.generate(read, now=1000)['text']
        self.assertIn('Reading gaps: none', text)
        self.assertNotIn('Inactive', text)

    def test_generate_and_refresh_skip_malformed_orca_worktrees_and_preserve_canonical_output(self):
        for bad_worktrees in ('not-a-list', {'bad': 1}, None, 42):
            with self.subTest(worktrees=bad_worktrees):
                def read_bad(name, *, value=bad_worktrees):
                    if name == 'orca':
                        return {'worktrees': value, 'truncated': False,
                                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
                    return {} if name == 'dev' else []
                result = status.generate(read_bad, now=1000)
                st.canonical(result)
                self.assertIn('Orca: unknown shape', result['text'])
                self.assertIn('Orca: unknown shape', result['digest'])
                self.assertIn('Orca: unknown shape', result['board']['gaps'])

        valid_first = {
            'repo': 'demo', 'path': '/home/j3w1/worktrees/demo/task-a', 'displayName': 'Task A',
            'status': 'working', 'terminalVerdict': 'live', 'unverifiableTerminalCount': 0,
            'agents': [{'paneKey': 'tab-a:leaf-a', 'agentType': 'codex', 'state': 'working',
                        'conversationName': 'Task A chat'}],
        }
        valid_second = {
            'repo': 'demo', 'path': '/home/j3w1/worktrees/demo/task-b', 'displayName': 'Task B',
            'status': 'idle', 'terminalVerdict': 'live', 'unverifiableTerminalCount': 0,
            'agents': [{'paneKey': 'tab-b:leaf-b', 'agentType': 'claude', 'state': 'idle',
                        'conversationName': 'Task B chat'}],
        }
        director_role = {
            'role': 'director', 'project': 'programme', 'state': 'running',
            'worktree': '/home/j3w1/dev/os',
            'requested_route': {'agent': 'claude', 'model': 'claude-opus-4-6', 'effort': 'high'},
        }

        def read_mixed(name):
            if name == 'orca':
                return {
                    'runtime': 'rt-mixed',
                    'worktrees': [valid_first, None, 'bad-row', valid_second],
                    'totalCount': 4, 'truncated': False,
                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                }
            if name == 'roles':
                return [director_role]
            return {} if name == 'dev' else []

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            admin = types.SimpleNamespace(store=types.SimpleNamespace(root=root / 'admin'))
            out = status.refresh(lambda: admin, now=1000, read=read_mixed)
            self.assertEqual(out['status'], 'generated')
            snapshot = json.loads((root / 'monitor' / 'om-status.json').read_text(encoding='utf-8'))
            summary = (root / 'monitor' / 'om-status.txt').read_text(encoding='utf-8')
            self.assertIn('demo: Task A (Orca status=working; terminal=live; unverifiable=0)', summary)
            self.assertIn('demo: Task B (Orca status=idle; terminal=live; unverifiable=0)', summary)
            self.assertIn('Orca: unknown shape', summary)
            self.assertIn('Orca: unknown shape', snapshot['digest'])
            self.assertIn('Orca: unknown shape', snapshot['board']['gaps'])
            by_id = {row['id']: row for row in snapshot['board']['agents']}
            self.assertIn('orca:/home/j3w1/worktrees/demo/task-a:tab-a:leaf-a', by_id)
            self.assertIn('orca:/home/j3w1/worktrees/demo/task-b:tab-b:leaf-b', by_id)
            # Malformed rows in worktrees must prevent claiming a fixed role tab is 'absent'.
            self.assertEqual(by_id['role:programme/director']['tab'], '')

    def test_generate_sanitizes_ps_surrogates_in_summary_generic_rows_and_fixed_role_tab_state(self):
        from om_work import board

        director_wt = '/home/j3w1/dev/director-wt'
        lead_wt = '/home/j3w1/dev/lead-wt'
        generic_wt = '/home/j3w1/worktrees/demo/generic-task'
        bad_id_wt = '/home/j3w1/worktrees/demo/bad\ud800-task'
        roles = [
            {'role': 'director', 'project': 'programme', 'state': 'running', 'worktree': director_wt,
             'requested_route': {'agent': 'claude', 'model': 'claude-opus-4-6', 'effort': 'high'}},
            {'role': 'lead', 'project': 'demo', 'state': 'running', 'worktree': lead_wt,
             'requested_route': {'agent': 'codex', 'model': 'gpt-5.4', 'effort': 'high'}},
        ]
        orca = {
            'runtime': 'rt-surrogate',
            'truncated': False,
            'totalCount': 4,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'worktrees': [
                {
                    'repo': 'programme\ud800', 'path': director_wt, 'displayName': 'Director \udfff',
                    'status': 'waiting\ud800', 'terminalVerdict': 'live\udfff', 'unverifiableTerminalCount': 0,
                    'agents': [{'paneKey': 'tab-dir:leaf-dir', 'agentType': 'claude', 'state': 'waiting\ud800',
                                'conversationName': 'Director \ud800 tab'}],
                },
                {
                    # Corrupted identity token (`agentType` has lone surrogate): must NOT match lead's `codex`.
                    'repo': 'demo', 'path': lead_wt, 'displayName': 'Lead',
                    'status': 'working', 'terminalVerdict': 'live', 'unverifiableTerminalCount': 0,
                    'agents': [{'paneKey': 'tab-lead:leaf-lead', 'agentType': 'codex\ud800', 'state': 'working',
                                'conversationName': 'Lead tab'}],
                },
                {
                    'repo': 'demo\ud800', 'path': generic_wt, 'displayName': 'Task \udfff',
                    'status': 'working\ud800', 'terminalVerdict': 'live\udfff', 'unverifiableTerminalCount': 0,
                    'agents': [{'paneKey': 'tab-g:leaf-g', 'agentType': 'codex', 'state': 'idle\udfff',
                                'conversationName': 'Conv \ud800 title'}],
                },
                {
                    # Corrupted identity tokens (`path`, `paneKey`, `agentType`): must NOT coerce into real IDs.
                    'repo': 'demo\udfff', 'path': bad_id_wt, 'displayName': '\ud800',
                    'status': '\ud800', 'terminalVerdict': '\udfff', 'unverifiableTerminalCount': '\ud800',
                    'agents': [{'paneKey': 'tab-bad\ud800:leaf-bad', 'agentType': 'codex\ud800', 'state': '\udfff',
                                'conversationName': 'Bad \ud800 conv'}],
                },
            ],
        }

        def read(name):
            if name == 'orca':
                return orca
            if name == 'roles':
                return roles
            return {} if name == 'dev' else []

        result = status.generate(read, now=1000)
        raw_bytes = st.canonical(result)
        (result['text'] + '\n').encode('utf-8')
        decoded = json.loads(raw_bytes.decode('utf-8'))
        self.assertIn('demo: Task (Orca status=working; terminal=live; unverifiable=0)', decoded['text'])
        self.assertIn('programme: Director (Orca status=waiting; terminal=live; unverifiable=0)', decoded['text'])
        self.assertIn('demo: (Orca status=unknown; terminal=unknown; unverifiable=unknown)', decoded['text'])

        by_id = {row['id']: row for row in decoded['board']['agents']}
        # Fixed-role tab state sanitized to valid UTF-8 and preserved as healthy status.
        self.assertEqual(by_id['role:programme/director']['tab'], 'waiting')
        # Corrupted agentType identity token was NOT coerced to match Lead (`codex`).
        self.assertEqual(by_id['role:demo/lead']['tab'], 'absent')
        # Generic PS row display fields (including conversationName -> tab_title) sanitized.
        generic = by_id[f'orca:{generic_wt}:tab-g:leaf-g']
        self.assertEqual((generic['project'], generic['where'], generic['agent'], generic['state'], generic['tab_title']),
                         ('demo', 'Task', 'codex', 'idle', 'Conv title'))
        # Corrupted identity tokens fell back without coercing path/paneKey/agentType.
        fallback = by_id['orca:ps:3:0']
        self.assertEqual((fallback['project'], fallback['agent'], fallback['state'], fallback['tab_title']),
                         ('demo', 'unknown', 'unknown', 'Bad conv'))
        self.assertNotIn(f'orca:/home/j3w1/worktrees/demo/bad-task:tab-bad:leaf-bad', by_id)

        rendered = board.page({'agents': decoded['board']['agents'], 'build': [{'records_at': board._iso(1000)}]})
        st.canonical(rendered)
        page_by_id = {row['node']: row for row in rendered['agents']}
        self.assertEqual(page_by_id['role:programme/director']['status'], 'waiting')
        self.assertEqual(page_by_id[f'orca:{generic_wt}:tab-g:leaf-g']['status'], 'idle')

    def test_shared_pod_problem_codes_survive_without_exception_messages(self):
        def read(name):
            if name == 'pod':
                raise om_pod_reads.Problem('pod_refused:fixture', 'private details')
            return {} if name in ('dev', 'orca') else []
        text = status.generate(read, now=1000)['text']
        self.assertIn('pod_refused:fixture', text)
        self.assertNotIn('private details', text)

    def test_agent_analyst_run_accepts_legacy_analyst_objective_and_enforces_identity(self):
        import om_hermes_broker as hb

        runtime, handle = 'rt-1', 'term_cs_analyst'
        topic = 'Report layout redesign'
        replies = []

        def fake_orca(*args, **kwargs):
            self.assertEqual(args, ('orchestration', 'run-current', '--from', handle))
            self.assertIs(kwargs.get('bounded_read'), True)
            return replies.pop(0)

        src = status.Sources.__new__(status.Sources)
        src.admin, src.native, src.page = types.SimpleNamespace(), types.SimpleNamespace(orca=fake_orca), False
        src._native_halted, src._native_halt_unit = False, None

        for objective in ('Analyst · Report layout redesign', 'Report layout redesign (Analyst)'):
            replies.append({'ok': True, '_meta': {'runtimeId': runtime}, 'result': {'run': {
                'id': 'run_5001f6fe8284', 'coordinator_handle': handle, 'consumer_generation': 2, 'legacy': 0,
                'objective': objective}}})
            self.assertEqual(src.agent_analyst_run(runtime, handle, topic=topic), ('run_5001f6fe8284', 2))

        for bad in (
            {'id': 'run_5001f6fe8284', 'coordinator_handle': 'term_other', 'consumer_generation': 2, 'legacy': 0,
             'objective': 'Report layout redesign (Analyst)'},
            {'id': 'run_5001f6fe8284', 'coordinator_handle': handle, 'consumer_generation': 2, 'legacy': 0,
             'objective': 'Unrelated objective'},
            {'id': 'run_5001f6fe8284', 'coordinator_handle': handle, 'consumer_generation': 0, 'legacy': 0,
             'objective': 'Report layout redesign (Analyst)'},
            {'id': 'run_5001f6fe8284', 'coordinator_handle': handle, 'consumer_generation': 2, 'legacy': 1,
             'objective': 'Report layout redesign (Analyst)'},
            {'id': 'run_5001f6fe8284', 'coordinator_handle': handle, 'consumer_generation': 2, 'legacy': 0.0,
             'objective': 'Report layout redesign (Analyst)'},
        ):
            replies.append({'ok': True, '_meta': {'runtimeId': runtime}, 'result': {'run': bad}})
            self.assertIsNone(src.agent_analyst_run(runtime, handle, topic=topic))

        def fail_cleanup(*_a, **_kw):
            raise hb.ReadCleanupUnknown('om-observe-run.service')

        src.native = types.SimpleNamespace(orca=fail_cleanup)
        with self.assertRaises(hb.ReadCleanupUnknown):
            src.agent_analyst_run(runtime, handle, topic=topic)
        self.assertTrue(src._native_halted)
        self.assertIsNone(src.agent_analyst_run(runtime, handle, topic=topic))

    def test_sources_agent_native_reads_clamp_timeout_to_remaining_budget_and_skip_below_floor(self):
        seen = []

        def fake_orca(*words, **kwargs):
            seen.append((words, kwargs))
            if words[:2] == ('terminal', 'list'):
                return {'ok': True, '_meta': {'runtimeId': 'rt-b'}, 'result': {
                    'terminals': [], 'truncated': False, 'totalCount': 0,
                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                }}
            if words[:2] == ('orchestration', 'run-current'):
                return {'ok': True, '_meta': {'runtimeId': 'rt-b'}, 'result': {'run': {
                    'id': 'run_b1', 'coordinator_handle': 'term_b1', 'consumer_generation': 1,
                    'legacy': 0, 'objective': 'Analyst · Budget',
                }}}
            return {'ok': False}

        src = status.Sources.__new__(status.Sources)
        src.admin, src.native, src.page = types.SimpleNamespace(), types.SimpleNamespace(orca=fake_orca), False
        src._native_halted, src._native_halt_unit = False, None
        src._halt_lock = status.threading.Lock()

        # Near-expiry (1.05s remaining vs default 5s for agent_terminals and 2s for agent_analyst_run/workers).
        with patch.object(status.time, 'monotonic', return_value=128.95):
            rows, rt, ok = src.agent_terminals(deadline=130.0)
            self.assertEqual((rows, rt, ok), ([], 'rt-b', True))
            self.assertEqual(src.agent_analyst_run('rt-b', 'term_b1', topic='Budget', timeout=1.05), ('run_b1', 1))
            term_stub = {'handle': 'term_b1', 'ptyId': 'pty1', 'incarnationId': 'inc1', 'tabId': 't1', 'leafId': 'l1'}
            src.agent_analyst_workers('rt-b', [('node-1', term_stub, 'Budget', ('run_b1', 1))], deadline=130.0)

        self.assertTrue(seen)
        self.assertAlmostEqual(seen[0][1]['timeout'], 1.05, places=6)
        self.assertAlmostEqual(seen[1][1]['timeout'], 1.05, places=6)
        self.assertAlmostEqual(seen[2][1]['timeout'], 1.05, places=6)

        # Below-floor (0.5s remaining < MIN_READ_SECONDS=1): every native read skips without calling native.orca.
        seen.clear()
        with patch.object(status.time, 'monotonic', return_value=129.5):
            self.assertEqual(src.agent_terminals(deadline=130.0), ([], None, False))
            self.assertIsNone(src.agent_analyst_run('rt-b', 'term_b1', topic='Budget', timeout=0.5))
            self.assertEqual(src.agent_analyst_workers('rt-b', [('node-1', term_stub, 'Budget', ('run_b1', 1))],
                                                       deadline=130.0), [])
        self.assertEqual(seen, [])

    def test_holder_checks_the_read_floor_before_run_and_terminal_observations(self):
        source = status.Sources.__new__(status.Sources)
        source.native = types.SimpleNamespace(orca=Mock(return_value={
            'ok': True, '_meta': {'runtimeId': 'rt-holder'}, 'result': {'run': {
                'id': 'run_holder', 'coordinator_handle': 'term_holder', 'consumer_generation': 1,
            }},
        }))
        item = {'run': 'run_holder', 'worktree': '/tmp/fixture-role'}

        with patch.object(status.time, 'monotonic', return_value=129.5):
            self.assertIsNone(source.holder(item, 130.0))
        source.native.orca.assert_not_called()

        with patch.object(status.time, 'monotonic', side_effect=[128.5, 129.5]):
            self.assertIsNone(source.holder(item, 130.0))
        source.native.orca.assert_called_once_with(
            'orchestration', 'run-show', '--id', 'run_holder', timeout=1.5,
            bounded_read=True, deadline=130.0, min_timeout=status.MIN_READ_SECONDS,
        )
        self.assertFalse(source._native_halted)

    def test_run_inventory_requires_complete_same_runtime_pages_within_500_rows(self):
        runtime = 'rt-inventory'
        cases = (
            ('complete', {}, runtime, None),
            ('more than 500', {'nextCursor': 'page-500', 'hasMore': True}, runtime,
             'The public Run inventory exceeds its bounded read; attribution is unknown.'),
            ('repeated cursor', {'nextCursor': 'page-400', 'hasMore': True}, runtime,
             'The public Run inventory has an invalid or repeated page cursor.'),
            ('missing cursor', {'hasMore': True}, runtime,
             'The public Run inventory has an invalid or repeated page cursor.'),
            ('other runtime', {}, 'rt-other',
             'The public Run inventory is unavailable, partial or from another runtime.'),
            ('truncated', {'truncated': True}, runtime,
             'The public Run inventory is unavailable, partial or from another runtime.'),
        )
        for name, last_page_updates, last_runtime, gap in cases:
            with self.subTest(name=name):
                pages = []
                for start in range(0, 500, 100):
                    end = start + 100
                    result = {
                        'runs': [
                            {'id': f'run_{i}', 'coordinator_handle': f'term_{i}'}
                            for i in range(start, end)
                        ],
                        'nextCursor': f'page-{end}' if end < 500 else None,
                        'hasMore': end < 500,
                        'truncated': False,
                    }
                    if end == 500:
                        result.update(last_page_updates)
                    pages.append({'ok': True, '_meta': {'runtimeId': last_runtime if end == 500 else runtime},
                                  'result': result})

                board = {'gaps': []}
                native = types.SimpleNamespace(orca=Mock(side_effect=pages))
                reads = status.Reads(native, board)
                reads.runtime = runtime

                self.assertEqual(reads.run_coordinator('run_0'), 'term_0' if gap is None else None)
                self.assertEqual(reads.run_coordinator('run_499'), 'term_499' if gap is None else None)
                self.assertEqual(board['gaps'], [] if gap is None else [gap])
                command = ('orchestration', 'run-list', '--limit', '100')
                self.assertEqual([call.args for call in native.orca.call_args_list], [
                    command,
                    command + ('--cursor', 'page-100'),
                    command + ('--cursor', 'page-200'),
                    command + ('--cursor', 'page-300'),
                    command + ('--cursor', 'page-400'),
                ])

    def test_compatibility_fallback_respects_phase_deadline_and_floor_through_real_native(self):
        from om_admin_fam_pod import Native
        from om_hermes_broker import ReadCleanupUnknown

        runtime, handle = 'rt-compat', 'term_compat1'

        def full_refusal(subcmd):
            return (1, json.dumps({
                'ok': False,
                'error': {'code': 'invalid_argument',
                          'message': f'Unknown flag --full for command: orchestration {subcmd}'},
            }).encode(), b'')

        def ok_envelope(result):
            return (0, json.dumps({
                'ok': True, 'id': 'req-compat-1', '_meta': {'runtimeId': runtime}, 'result': result,
            }).encode(), b'')

        def make_source(runner):
            src = status.Sources.__new__(status.Sources)
            src.admin = types.SimpleNamespace()
            src.native = Native('os', run=runner)
            src.page = False
            src._native_halted = False
            src._native_halt_unit = None
            src._halt_lock = status.threading.Lock()
            return src

        run_payload = {'run': {
            'id': 'run_compat1', 'coordinator_handle': handle, 'consumer_generation': 1,
            'legacy': 0, 'objective': 'Analyst · Budget',
        }}
        run_list_payload = {'runs': [{
            'id': 'run_compat1', 'coordinator_handle': handle, 'legacy': 0,
        }], 'nextCursor': None, 'truncated': False, 'hasMore': False}

        # 1. Exact a16.1 regression for run-current: 1.05s start, --full refusal consumes 0.20s -> 0.85s left:
        #    no compatibility retry, no accepted proof (both explicit deadline and timeout-only caller).
        for mode in ('explicit_deadline', 'timeout_only'):
            clock = [128.95]
            calls = []

            def run_current_floor(argv, _props, _env, **kwargs):
                calls.append((list(argv), kwargs))
                if '--full' in argv:
                    clock[0] += 0.20
                    return full_refusal('run-current')
                clock[0] += 1.05
                return ok_envelope(run_payload)

            src = make_source(run_current_floor)
            with patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]):
                if mode == 'explicit_deadline':
                    res = src.agent_analyst_run(runtime, handle, topic='Budget', timeout=2, deadline=130.0)
                else:
                    res = src.agent_analyst_run(runtime, handle, topic='Budget', timeout=1.05)
            self.assertIsNone(res, mode)
            self.assertEqual(len(calls), 1, mode)
            self.assertIn('--full', calls[0][0], mode)
            self.assertAlmostEqual(calls[0][1]['timeout'], 1.05, places=6)

        # 2. Exact a16.1 regression for run-list (Reads.run_coordinator / agent_run_holders):
        #    1.05s start, --full refusal consumes 0.20s -> 0.85s left: no retry, no holder.
        clock = [128.95]
        rl_calls = []

        def run_list_floor(argv, _props, _env, **kwargs):
            rl_calls.append((list(argv), kwargs))
            if '--full' in argv:
                clock[0] += 0.20
                return full_refusal('run-list')
            clock[0] += 1.05
            return ok_envelope(run_list_payload)

        src_rl = make_source(run_list_floor)
        with patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]):
            holders = src_rl.agent_run_holders(runtime, ['run_compat1'], deadline=130.0)
        self.assertEqual(holders, {'run_compat1': None})
        self.assertEqual(len(rl_calls), 1)
        self.assertIn('--full', rl_calls[0][0])
        self.assertAlmostEqual(rl_calls[0][1]['timeout'], 1.05, places=6)

        # 3. Above floor (1.50s left): legacy --full refusal still makes only one budgeted invocation
        #    and returns unavailable without retry; valid --full proof clamps to 1.50s and succeeds.
        clock = [128.50]
        rc_refused = []

        def run_current_refused(argv, _props, _env, **kwargs):
            rc_refused.append((list(argv), kwargs))
            if '--full' in argv:
                clock[0] += 0.20
                return full_refusal('run-current')
            raise AssertionError('budgeted run-current must not retry without --full')

        src_rc_refused = make_source(run_current_refused)
        with patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]):
            self.assertIsNone(src_rc_refused.agent_analyst_run(runtime, handle, topic='Budget', timeout=2, deadline=130.0))
        self.assertEqual(len(rc_refused), 1)
        self.assertIn('--full', rc_refused[0][0])
        self.assertAlmostEqual(rc_refused[0][1]['timeout'], 1.50, places=6)

        clock = [128.50]
        rl_refused = []

        def run_list_refused(argv, _props, _env, **kwargs):
            rl_refused.append((list(argv), kwargs))
            if '--full' in argv:
                clock[0] += 0.20
                return full_refusal('run-list')
            raise AssertionError('budgeted run-list must not retry without --full')

        src_rl_refused = make_source(run_list_refused)
        with patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]):
            self.assertEqual(
                src_rl_refused.agent_run_holders(runtime, ['run_compat1'], deadline=130.0),
                {'run_compat1': None},
            )
        self.assertEqual(len(rl_refused), 1)
        self.assertIn('--full', rl_refused[0][0])
        self.assertAlmostEqual(rl_refused[0][1]['timeout'], 1.50, places=6)

        clock = [128.50]
        rc_ok = []

        def run_current_ok(argv, _props, _env, **kwargs):
            rc_ok.append((list(argv), kwargs))
            clock[0] += 0.25
            return ok_envelope(run_payload)

        src_rc_ok = make_source(run_current_ok)
        with patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]):
            self.assertEqual(
                src_rc_ok.agent_analyst_run(runtime, handle, topic='Budget', timeout=2, deadline=130.0),
                ('run_compat1', 1),
            )
        self.assertEqual(len(rc_ok), 1)
        self.assertIn('--full', rc_ok[0][0])
        self.assertAlmostEqual(rc_ok[0][1]['timeout'], 1.50, places=6)

        clock = [128.50]
        rl_ok = []

        def run_list_ok(argv, _props, _env, **kwargs):
            rl_ok.append((list(argv), kwargs))
            clock[0] += 0.25
            return ok_envelope(run_list_payload)

        src_rl_ok = make_source(run_list_ok)
        with patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]):
            self.assertEqual(
                src_rl_ok.agent_run_holders(runtime, ['run_compat1'], deadline=130.0),
                {'run_compat1': handle},
            )
        self.assertEqual(len(rl_ok), 1)
        self.assertIn('--full', rl_ok[0][0])
        self.assertAlmostEqual(rl_ok[0][1]['timeout'], 1.50, places=6)

        # 4. Late single-attempt reply past deadline is never admitted (both run-current and run-list).
        clock = [128.50]

        def late_full(argv, _props, _env, **kwargs):
            clock[0] = 130.20
            return ok_envelope(run_payload if 'run-current' in argv else run_list_payload)

        src_late = make_source(late_full)
        with patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]):
            self.assertIsNone(src_late.agent_analyst_run(runtime, handle, topic='Budget', timeout=2, deadline=130.0))
            clock[0] = 128.50
            self.assertEqual(src_late.agent_run_holders(runtime, ['run_compat1'], deadline=130.0), {'run_compat1': None})

        # 5. ReadCleanupUnknown after deadline is preserved and halts further reads on both run-current and run-list.
        clock = [128.50]

        def cleanup_after_deadline(argv, _props, _env, **kwargs):
            clock[0] = 130.40
            raise ReadCleanupUnknown('om-observe-compat-late.service')

        src_cu1 = make_source(cleanup_after_deadline)
        with patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]), \
                self.assertRaises(ReadCleanupUnknown):
            src_cu1.agent_analyst_run(runtime, handle, topic='Budget', timeout=2, deadline=130.0)
        self.assertTrue(src_cu1._native_halted)
        self.assertEqual(src_cu1._native_halt_unit, 'om-observe-compat-late.service')

        clock = [128.50]
        src_cu2 = make_source(cleanup_after_deadline)
        with patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]):
            self.assertEqual(src_cu2.agent_run_holders(runtime, ['run_compat1'], deadline=130.0), {'run_compat1': None})
        self.assertTrue(src_cu2._native_halted)
        self.assertEqual(src_cu2._native_halt_unit, 'om-observe-compat-late.service')

        # 6. agent_worker also bounds --full refusal to one invocation under deadline and floor.
        clock = [128.95]
        w_calls = []

        def worker_floor(argv, _props, _env, **kwargs):
            w_calls.append((list(argv), kwargs))
            if '--full' in argv:
                clock[0] += 0.20
                return full_refusal('worker-show')
            raise AssertionError('worker-show fallback must not run under phase budget')

        src_w = make_source(worker_floor)
        with patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]):
            w_reply = src_w.agent_worker('ctx_compat1', timeout=2, deadline=130.0)
        self.assertFalse(w_reply.get('ok'))
        self.assertEqual(len(w_calls), 1)
        self.assertAlmostEqual(w_calls[0][1]['timeout'], 1.05, places=6)

    def test_real_native_and_owner_unit_single_full_budgeted_e2e(self):
        import subprocess
        import om_admin_fam_pod as fam_pod
        import om_hermes_broker as hb

        runtime, handle = 'rt-e2e', 'term_e2e1'
        run_payload = {'run': {
            'id': 'run_e2e1', 'coordinator_handle': handle, 'consumer_generation': 1,
            'legacy': 0, 'objective': 'Analyst · SingleFull',
        }}
        run_list_payload = {'runs': [{
            'id': 'run_e2e1', 'coordinator_handle': handle, 'legacy': 0,
        }], 'nextCursor': None, 'truncated': False, 'hasMore': False}

        def make_source():
            src = status.Sources.__new__(status.Sources)
            src.admin = types.SimpleNamespace()
            src.native = fam_pod.Native('os')
            src.page = False
            src._native_halted = False
            src._native_halt_unit = None
            src._halt_lock = status.threading.Lock()
            return src

        def completed_unit(args, body, inner_rc=0):
            unit = next(a.removeprefix('--unit=') for a in args if a.startswith('--unit='))
            return subprocess.CompletedProcess(
                args, 0, body, (f'\nom-read-complete:{unit}:{inner_rc}\n').encode(),
            )

        def ok_body(payload):
            return json.dumps({
                'ok': True, 'id': 'req-e2e-1', '_meta': {'runtimeId': runtime}, 'result': payload,
            }).encode()

        def full_refusal_body(subcmd):
            return json.dumps({
                'ok': False,
                'error': {'code': 'invalid_argument',
                          'message': f'Unknown flag --full for command: orchestration {subcmd}'},
            }).encode()

        # 1. Both run-current and run-list through real Native + real owner_unit:
        #    exactly one budgeted invocation when legacy Orca refuses --full (even with 1.50s left -> 1.30s remaining).
        for op in ('run-current', 'run-list'):
            clock = [128.50]
            seen_sp = []

            def refused_sp(args, **kwargs):
                seen_sp.append((list(args), dict(kwargs)))
                if '--full' in args:
                    clock[0] += 0.20
                    return completed_unit(args, full_refusal_body(op), inner_rc=1)
                raise AssertionError(f'budgeted {op} must not launch a second compatibility unit')

            src = make_source()
            with self.subTest(refused_op=op), patch('subprocess.run', side_effect=refused_sp), \
                    patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]), \
                    patch.object(fam_pod.time, 'monotonic', side_effect=lambda: clock[0]), \
                    patch.object(hb.time, 'monotonic', side_effect=lambda: clock[0]):
                if op == 'run-current':
                    self.assertIsNone(
                        src.agent_analyst_run(runtime, handle, topic='SingleFull', timeout=2, deadline=130.0)
                    )
                else:
                    self.assertEqual(
                        src.agent_run_holders(runtime, ['run_e2e1'], deadline=130.0),
                        {'run_e2e1': None},
                    )
            self.assertEqual(len(seen_sp), 1)
            args, kw = seen_sp[0]
            self.assertIn('--full', args)
            self.assertGreater(kw['timeout'], 0)
            self.assertLessEqual(kw['timeout'], 1.50)
            budgets = [float(next(a.split('=', 2)[2] for a in args if a.startswith('--property=' + key + '=')))
                       for key in ('TimeoutStartSec', 'RuntimeMaxSec', 'TimeoutStopSec')]
            self.assertLessEqual(sum(budgets), 1.50)
            self.assertFalse(src._native_halted)

        # 2. Unchanged unbudgeted compatibility behavior through real Native + real owner_unit:
        #    both run-current and run-list retry once without --full on legacy refusal and keep ordinary timers.
        for op in ('run-current', 'run-list'):
            seen_unbudgeted = []

            def unbudgeted_compat_sp(args, **kwargs):
                seen_unbudgeted.append((list(args), dict(kwargs)))
                if '--full' in args:
                    return subprocess.CompletedProcess(args, 1, full_refusal_body(op), b'')
                payload = run_payload if op == 'run-current' else run_list_payload
                return subprocess.CompletedProcess(args, 0, ok_body(payload), b'')

            native_unbudgeted = fam_pod.Native('os')
            with self.subTest(unbudgeted_op=op), patch('subprocess.run', side_effect=unbudgeted_compat_sp):
                if op == 'run-current':
                    reply = native_unbudgeted.orca('orchestration', 'run-current', '--from', handle, timeout=7)
                else:
                    reply = native_unbudgeted.orca('orchestration', 'run-list', '--limit', '100', timeout=7)
                self.assertTrue(reply['ok'])
                if op == 'run-current':
                    self.assertEqual(reply['result']['run']['id'], 'run_e2e1')
                else:
                    self.assertEqual(reply['result']['runs'][0]['id'], 'run_e2e1')
                self.assertEqual(len(seen_unbudgeted), 2)
                self.assertIn('--full', seen_unbudgeted[0][0])
                self.assertNotIn('--full', seen_unbudgeted[1][0])
                for args, kw in seen_unbudgeted:
                    self.assertIn('--property=RuntimeMaxSec=37', args)
                    self.assertEqual(kw['timeout'], 7 + hb.OWNER_UNIT_COLLECTION_SECONDS)

        # 3. Valid --full proof on both run-current and run-list clamps timeout to remaining budget and succeeds.
        for op in ('run-current', 'run-list'):
            clock = [128.50]
            seen_ok = []

            def ok_sp(args, **kwargs):
                seen_ok.append((list(args), dict(kwargs)))
                clock[0] += 0.15
                payload = run_payload if op == 'run-current' else run_list_payload
                return completed_unit(args, ok_body(payload), inner_rc=0)

            src = make_source()
            with self.subTest(ok_op=op), patch('subprocess.run', side_effect=ok_sp), \
                    patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]), \
                    patch.object(fam_pod.time, 'monotonic', side_effect=lambda: clock[0]), \
                    patch.object(hb.time, 'monotonic', side_effect=lambda: clock[0]):
                if op == 'run-current':
                    self.assertEqual(
                        src.agent_analyst_run(runtime, handle, topic='SingleFull', timeout=2, deadline=130.0),
                        ('run_e2e1', 1),
                    )
                else:
                    self.assertEqual(
                        src.agent_run_holders(runtime, ['run_e2e1'], deadline=130.0),
                        {'run_e2e1': handle},
                    )
            self.assertEqual(len(seen_ok), 1)
            args, kw = seen_ok[0]
            self.assertIn('--full', args)
            self.assertGreater(kw['timeout'], 0)
            self.assertLessEqual(kw['timeout'], 1.50)
            budgets = [float(next(a.split('=', 2)[2] for a in args if a.startswith('--property=' + key + '=')))
                       for key in ('TimeoutStartSec', 'RuntimeMaxSec', 'TimeoutStopSec')]
            self.assertLessEqual(sum(budgets), 1.50)

        # 4. Below-floor skip (0.85s left < 1s floor) and expired deadline invoke zero subprocesses.
        for now_ts in (129.15, 130.05):
            for op in ('run-current', 'run-list'):
                src = make_source()
                with self.subTest(skip_now=now_ts, op=op), patch('subprocess.run') as sp, \
                        patch.object(status.time, 'monotonic', return_value=now_ts), \
                        patch.object(fam_pod.time, 'monotonic', return_value=now_ts), \
                        patch.object(hb.time, 'monotonic', return_value=now_ts):
                    if op == 'run-current':
                        self.assertIsNone(
                            src.agent_analyst_run(runtime, handle, topic='SingleFull', timeout=2, deadline=130.0)
                        )
                    else:
                        self.assertEqual(
                            src.agent_run_holders(runtime, ['run_e2e1'], deadline=130.0),
                            {'run_e2e1': None},
                        )
                sp.assert_not_called()
                self.assertFalse(src._native_halted)

        # 5. Late result rejection when single --full attempt finishes at/past deadline.
        for op in ('run-current', 'run-list'):
            clock = [128.50]

            def late_sp(args, **kwargs):
                clock[0] = 130.05
                payload = run_payload if op == 'run-current' else run_list_payload
                return completed_unit(args, ok_body(payload), inner_rc=0)

            src = make_source()
            with self.subTest(late_op=op), patch('subprocess.run', side_effect=late_sp), \
                    patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]), \
                    patch.object(fam_pod.time, 'monotonic', side_effect=lambda: clock[0]), \
                    patch.object(hb.time, 'monotonic', side_effect=lambda: clock[0]):
                if op == 'run-current':
                    self.assertIsNone(
                        src.agent_analyst_run(runtime, handle, topic='SingleFull', timeout=2, deadline=130.0)
                    )
                else:
                    self.assertEqual(
                        src.agent_run_holders(runtime, ['run_e2e1'], deadline=130.0),
                        {'run_e2e1': None},
                    )
            self.assertFalse(src._native_halted)

        # 6. ReadCleanupUnknown propagates after an actual launch times out and systemctl stop fails.
        for op in ('run-current', 'run-list'):
            clock = [128.50]

            def timeout_and_stop_fail(args, **kwargs):
                if args[0] == 'systemd-run':
                    clock[0] = 129.60
                    raise subprocess.TimeoutExpired(args, kwargs['timeout'])
                return subprocess.CompletedProcess(args, 1, b'', b'stop failed')

            src = make_source()
            with self.subTest(cleanup_op=op), patch('subprocess.run', side_effect=timeout_and_stop_fail), \
                    patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]), \
                    patch.object(fam_pod.time, 'monotonic', side_effect=lambda: clock[0]), \
                    patch.object(hb.time, 'monotonic', side_effect=lambda: clock[0]):
                if op == 'run-current':
                    with self.assertRaises(hb.ReadCleanupUnknown) as err:
                        src.agent_analyst_run(runtime, handle, topic='SingleFull', timeout=2, deadline=130.0)
                    self.assertEqual(src._native_halt_unit, err.exception.unit)
                else:
                    self.assertEqual(
                        src.agent_run_holders(runtime, ['run_e2e1'], deadline=130.0),
                        {'run_e2e1': None},
                    )
            self.assertTrue(src._native_halted)
            self.assertTrue(str(src._native_halt_unit).startswith('om-hermes-observe-'))

    def test_sources_agent_roster_verifies_private_companion_contract_and_fails_closed(self):
        from om_work import wake
        import hashlib

        now_ts = 1_795_828_000.0
        at_iso = '2026-11-28T01:06:00Z'  # 40s before now_ts -> fresh and non-future

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            db = root / 'orchestration.db'
            db.write_bytes(b'sqlite-placeholder-v1')
            rpath = root / 'roster.json'
            spath = wake.roster_state_path(rpath)
            agent_row = {
                'id': 'builder:ctx_1', 'role': 'builder', 'label': 'Build', 'handle': 'term_1',
                'run_id': 'run_1', 'task_id': 'task_1', 'dispatch_id': 'ctx_1', 'state': 'working',
            }
            proof_0 = wake.roster_dispatch_proof(
                run_id='run_1', task_id='task_1', dispatch_id='ctx_1', runtime_epoch='rt-1',
                assignee_handle='term_1', worker_terminal_handle='term_1',
                pane_key='tab-1:leaf-1', process_incarnation='pty-1:inc-1',
                worktree_id='wt-1::/home/j3w1/worktrees/os/wt-1',
            )

            def publish(agents, *, roster_at=at_iso, state_at=at_iso, proofs=None, status_val='ok'):
                raw = json.dumps({'v': 1, 'at': roster_at, 'agents': agents}, sort_keys=True, separators=(',', ':')).encode('utf-8')
                rpath.write_bytes(raw)
                rstat = wake._stat_reg_tuple(rpath, follow_symlinks=False)
                rsha = hashlib.sha256(raw).hexdigest()
                dgen = wake.db_generation(db)
                ok = wake.write_roster_state(
                    rpath, status=status_val, db_identity=dgen['db'][:2], db_generation=dgen,
                    roster_sha256=rsha, roster_stat=rstat,
                    dispatch_proofs=({'0': proof_0} if proofs is None else proofs),
                    at=state_at,
                )
                self.assertTrue(ok)
                return raw, rsha, rstat, dgen

            publish([agent_row])
            src = status.Sources.__new__(status.Sources)
            src._native_halted = False
            src._cache_now = now_ts
            got = src.agent_roster(roster_path=rpath, orca_db=db)
            self.assertEqual(got, {
                'agents': [agent_row], 'at': at_iso, 'state_at': at_iso,
                'truncated': False, 'dispatch_proofs': {0: proof_0},
            })

            # Native halt fails closed immediately
            src._native_halted = True
            self.assertIsNone(src.agent_roster(roster_path=rpath, orca_db=db))
            src._native_halted = False

            # Full 64-dispatch truncated roster stays strictly under 8 KiB companion bound and verifies
            many = [dict(agent_row, id=f'builder:ctx_{i}', dispatch_id=f'ctx_{i}', task_id=f'task_{i}', handle=f'term_{i}')
                    for i in range(wake.ROSTER_MAX)]
            many_proofs = {
                str(i): wake.roster_dispatch_proof(
                    run_id='run_1', task_id=f'task_{i}', dispatch_id=f'ctx_{i}', runtime_epoch='rt-1',
                    assignee_handle=f'term_{i}', worker_terminal_handle=f'term_{i}',
                    pane_key=f'tab-{i}:leaf-{i}', process_incarnation=f'pty-{i}:inc-{i}',
                    worktree_id=f'wt-{i}',
                )
                for i in range(wake.ROSTER_MAX)
            }
            publish(many, proofs=many_proofs)
            self.assertLessEqual(spath.stat().st_size, wake.ROSTER_STATE_MAX_BYTES)
            trunc = src.agent_roster(roster_path=rpath, orca_db=db)
            self.assertIsNotNone(trunc)
            self.assertTrue(trunc['truncated'])
            self.assertEqual(len(trunc['dispatch_proofs']), wake.ROSTER_MAX)

            # In-place modification of the SAME DB file (identical st_dev/st_ino!) MUST be detected
            publish([agent_row])
            ino_before = db.stat().st_ino
            with db.open('r+b') as fh:
                fh.write(b'sqlite-modified-in-place-longer-bytes')
            self.assertEqual(db.stat().st_ino, ino_before)
            self.assertIsNone(src.agent_roster(roster_path=rpath, orca_db=db))

            # WAL file creation/change with identical main DB file MUST be detected
            publish([agent_row])
            wal = pathlib.Path(str(db) + '-wal')
            wal.write_bytes(b'wal-frame-1')
            self.assertIsNone(src.agent_roster(roster_path=rpath, orca_db=db))
            publish([agent_row])
            self.assertIsNotNone(src.agent_roster(roster_path=rpath, orca_db=db))
            wal.write_bytes(b'wal-frame-2-longer')
            self.assertIsNone(src.agent_roster(roster_path=rpath, orca_db=db))
            wal.unlink()

            # Atomic DB replacement (new inode) fails closed
            publish([agent_row])
            replacement = root / 'orchestration.db.new'
            replacement.write_bytes(b'new-db')
            replacement.replace(db)
            self.assertIsNone(src.agent_roster(roster_path=rpath, orca_db=db))

            # Stale timestamp (> 360s) and future timestamps (> now) fail closed
            publish([agent_row], state_at='2026-11-28T00:50:00Z', roster_at='2026-11-28T00:50:00Z')
            self.assertIsNone(src.agent_roster(roster_path=rpath, orca_db=db))
            publish([agent_row], state_at='2026-11-28T01:07:30Z', roster_at=at_iso)
            self.assertIsNone(src.agent_roster(roster_path=rpath, orca_db=db))
            publish([agent_row], state_at=at_iso, roster_at='2026-11-28T01:06:10Z')
            self.assertIsNone(src.agent_roster(roster_path=rpath, orca_db=db))

            # Duplicate JSON keys in companion OR roster fail closed
            publish([agent_row])
            orig_state = spath.read_text(encoding='utf-8')
            dup_state = orig_state.replace('"v":1}', '"v":2,"v":1}', 1)
            self.assertNotEqual(dup_state, orig_state)
            spath.write_text(dup_state, encoding='utf-8')
            self.assertIsNone(src.agent_roster(roster_path=rpath, orca_db=db))

            raw_dup_roster = (
                '{"v":1,"v":1,"at":"' + at_iso + '","agents":['
                + json.dumps(agent_row, separators=(',', ':')) + ']}'
            ).encode('utf-8')
            rpath.write_bytes(raw_dup_roster)
            dgen = wake.db_generation(db)
            wake.write_roster_state(
                rpath, status='ok', db_identity=dgen['db'][:2], db_generation=dgen,
                roster_sha256=hashlib.sha256(raw_dup_roster).hexdigest(),
                roster_stat=wake._stat_reg_tuple(rpath, follow_symlinks=False),
                dispatch_proofs={'0': proof_0}, at=at_iso,
            )
            self.assertIsNone(src.agent_roster(roster_path=rpath, orca_db=db))

            # Unknown version in companion or roster fails closed
            publish([agent_row])
            bad_v_state = json.loads(spath.read_text(encoding='utf-8'))
            bad_v_state['v'] = 2
            spath.write_text(json.dumps(bad_v_state), encoding='utf-8')
            self.assertIsNone(src.agent_roster(roster_path=rpath, orca_db=db))

            raw_v2 = json.dumps({'v': 2, 'at': at_iso, 'agents': [agent_row]}, separators=(',', ':')).encode('utf-8')
            rpath.write_bytes(raw_v2)
            dgen = wake.db_generation(db)
            wake.write_roster_state(
                rpath, status='ok', db_identity=dgen['db'][:2], db_generation=dgen,
                roster_sha256=hashlib.sha256(raw_v2).hexdigest(),
                roster_stat=wake._stat_reg_tuple(rpath, follow_symlinks=False),
                dispatch_proofs={'0': proof_0}, at=at_iso,
            )
            self.assertIsNone(src.agent_roster(roster_path=rpath, orca_db=db))

            # Payload digest mismatch (same stat/size tamper or rewrite) fails closed
            publish([agent_row])
            rpath.write_text(rpath.read_text(encoding='utf-8').replace('Build', 'Other'), encoding='utf-8')
            self.assertIsNone(src.agent_roster(roster_path=rpath, orca_db=db))

            # Companion non-ok status and symlink roster fail closed
            publish([agent_row], status_val='unavailable')
            self.assertIsNone(src.agent_roster(roster_path=rpath, orca_db=db))
            publish([agent_row])
            real = root / 'real-roster.json'
            rpath.replace(real)
            rpath.symlink_to(real)
            self.assertIsNone(src.agent_roster(roster_path=rpath, orca_db=db))


class AntigravityStatusTests(unittest.TestCase):
    def test_workboard_usage_surfaces_codex_weekly_and_antigravity_dispatches(self):
        import datetime as dt
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=status.CHINA).timestamp()
            reset_7d = int(now + 4 * 86400)
            reset_5h = int(now + 2 * 3600)
            folder = root / '2026/11/20'
            folder.mkdir(parents=True)
            sid = '11111111-1111-1111-1111-111111111111'
            path = folder / f'rollout-2026-11-20T10-00-00-{sid}.jsonl'
            stamp = dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat().replace('+00:00', 'Z')
            rows = [
                {'type': 'session_meta', 'payload': {'id': sid, 'cwd': str(status.c.WORKTREES / 'os/t1')}},
                {'type': 'event_msg', 'timestamp': stamp, 'payload': {'type': 'token_count', 'rate_limits': {
                    'limit_id': 'codex',
                    'primary': {'used_percent': 37, 'window_minutes': 300, 'resets_at': reset_5h},
                    'secondary': {'used_percent': 14, 'window_minutes': 10080, 'resets_at': reset_7d},
                }}},
            ]
            path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
            owner = path.stat().st_uid
            usage = status.workboard_usage({}, root, {'os'}, now + 60, owner=owner,
                                           antigravity_dispatches=5)
            by_provider = {p['provider']: p for p in usage['providers']}
            self.assertEqual(by_provider['codex']['used_percent'], 14)
            self.assertNotIn('five_hour', by_provider['codex'])
            self.assertEqual(by_provider['antigravity']['used_percent'], None)
            self.assertEqual(by_provider['antigravity']['dispatches_today'], 5)
            self.assertTrue(any('Antigravity quota' in g for g in usage['gaps']))

    def test_read_paused_agents_normalizes_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = pathlib.Path(tmp) / 'config.yaml'
            cfg.write_text('schema: pod/v2\npaused_agents: [agy, claude, bogus, antigravity]\n')
            self.assertEqual(status.read_paused_agents(cfg), ['antigravity', 'claude'])
            self.assertEqual(status.read_paused_agents(pathlib.Path(tmp) / 'missing.yaml'), [])

    def test_unreadable_role_records_surface_exact_safe_gap_and_holder_handles_broker_refusal(self):
        import time
        from unittest.mock import MagicMock
        import om_admin_store as st_mod
        import om_hermes_broker as hb
        with tempfile.TemporaryDirectory() as tmp:
            store = st_mod.Store(root=pathlib.Path(tmp))
            roles_dir = store.root / 'roles'
            roles_dir.mkdir(parents=True, exist_ok=True)
            (roles_dir / 'director.json').write_text('{bad PRIVATE_ROLE_PAYLOAD_SENTINEL', encoding='utf-8')
            native = MagicMock()
            native.project = 'os'
            native.orca.side_effect = hb.Refusal('broker_busy', 'private detail')
            admin = types.SimpleNamespace(store=store)
            with patch('om_admin_fam_pod.Native', return_value=native):
                source = status.Sources(admin)
                # ordinary Refusal must propagate out of Sources.holder (not swallow to empty) so lead_holder records
                # its scoped refusal diagnostic without halting subsequent healthy reads
                with self.assertRaises(hb.Refusal):
                    source.holder({'run': 'run_1', 'worktree': '/tmp/x'}, time.monotonic() + 5)
                self.assertFalse(source._native_halted)
                # ReadCleanupUnknown from real stop_bounded_read (bare om-hermes-observe-<12hex>) must propagate,
                # retain the exact broker unit, and halt any subsequent native reads on this snapshot
                broker_unit = 'om-hermes-observe-0123456789ab'
                def fail_stop(*_a, **_kw):
                    with patch('subprocess.run', return_value=types.SimpleNamespace(returncode=1, stdout=b'', stderr=b'')):
                        hb.stop_bounded_read(broker_unit, 1.0)
                native.orca.reset_mock()
                native.orca.side_effect = fail_stop
                with self.assertRaises(hb.ReadCleanupUnknown):
                    source.holder({'run': 'run_1', 'worktree': '/tmp/x'}, time.monotonic() + 5)
                self.assertTrue(source._native_halted)
                self.assertEqual(source._native_halt_unit, broker_unit)
                self.assertEqual(native.orca.call_count, 1)
                # Subsequent holder/agent_* reads perform ZERO native calls after cleanup-unknown halt
                self.assertIsNone(source.holder({'run': 'run_2', 'worktree': '/tmp/y'}, time.monotonic() + 5))
                self.assertEqual(source.agent_terminals(), ([], None, False))
                self.assertEqual(source.agent_worker('ctx_1'), {})
                self.assertIsNone(source.agent_analyst_run('rt-1', 'term_a'))
                self.assertEqual(source.agent_assignment_roles(types.SimpleNamespace(objective='issue-1'), 'os'), {})
                self.assertEqual(native.orca.call_count, 1)
                # Exact stop_bounded_read -> Sources.agent_worker path retains the bare broker unit
                source_w = status.Sources(admin)
                native.orca.reset_mock()
                native.orca.side_effect = fail_stop
                with self.assertRaises(hb.ReadCleanupUnknown):
                    source_w.agent_worker('ctx_probe')
                self.assertTrue(source_w._native_halted)
                self.assertEqual(source_w._native_halt_unit, broker_unit)
                # Reads instances created by agent_* methods pass bounded_read=True and share cleanup-unknown halt
                source2 = status.Sources(admin)
                native.orca.reset_mock()
                native.orca.side_effect = fail_stop
                self.assertEqual(source2.agent_run_holders('rt-1', ['run_a', 'run_b']), {'run_a': None, 'run_b': None})
                self.assertTrue(source2._native_halted)
                self.assertEqual(source2._native_halt_unit, broker_unit)
                self.assertEqual(native.orca.call_count, 1)
                self.assertTrue(native.orca.call_args.kwargs.get('bounded_read'))
                self.assertEqual(source2.agent_worker('ctx_after'), {})
                self.assertEqual(native.orca.call_count, 1)
                # Legacy om-observe-*.service and broker .service forms remain accepted; arbitrary strings are rejected
                for valid in (broker_unit, broker_unit + '.service', 'om-observe-reads1.service'):
                    board_gaps = {'gaps': []}
                    status.Reads(native, board_gaps).halt(valid)
                    self.assertIn(f'({valid})', board_gaps['gaps'][0])
                for invalid in ('orca-serve', 'om-hermes-observe-short', 'om-hermes-observe-ABCDEF012345',
                                'om-observe-nosuffix', broker_unit + '\n'):
                    board_gaps = {'gaps': []}
                    status.Reads(native, board_gaps).halt(invalid)
                    self.assertEqual(board_gaps['gaps'], [
                        'A bounded public read could not be confirmed stopped; remaining agents are unknown.'])
                # roles read must raise on corrupt JSON instead of silently dropping Director
                with self.assertRaises(ValueError):
                    source('roles')
        def read_fail(name):
            if name == 'roles':
                raise PermissionError('secret /var/lib/om/admin/roles')
            return {} if name in ('dev', 'orca') else []
        result = status.generate(read_fail, now=1000)
        self.assertIn('role records unreadable: permission denied', result['board']['gaps'])
        self.assertNotIn('/var/lib/om/admin/roles', result['text'])

    def test_production_reads_are_bounded_and_late_or_mid_observation_halt_stops_all_native_calls(self):
        import subprocess
        import om_admin_fam_pod as fam_pod
        import om_hermes_broker as hb
        from unittest.mock import MagicMock

        # 1. Production Sources._reads passes bounded_read=True through real Native.orca without an admission budget,
        # and a timeout whose stop_bounded_read fails halts Sources with the exact bare om-hermes-observe-<12hex> unit.
        broker_unit = 'om-hermes-observe-a1b2c3d4e5f6'
        seen_bounded = []

        def fake_owner_unit(argv, props, env=None, *, stdin=None, timeout=300, kind='observe', cwd=None, bounded_read=False):
            seen_bounded.append((argv, bounded_read))
            if 'run-list' in argv:
                with patch('subprocess.run', return_value=types.SimpleNamespace(returncode=1, stdout=b'', stderr=b'')):
                    hb.stop_bounded_read(broker_unit, 1.0)
            return 0, json.dumps({'ok': True, '_meta': {'runtimeId': 'rt-1'}, 'result': {
                'terminals': [], 'truncated': False, 'totalCount': 0,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}}).encode(), b''

        real_native = fam_pod.Native('os', run=fake_owner_unit)
        src = status.Sources.__new__(status.Sources)
        src.admin, src.native, src.page = types.SimpleNamespace(), real_native, False
        src._native_halted, src._native_halt_unit, src._halt_lock = False, None, status.threading.Lock()
        with patch('om_admin_store.admission_deadline', return_value=None), \
                patch('om_admin_store.admission_check'):
            terms, rt, valid = src.agent_terminals()
            self.assertEqual((terms, rt, valid), ([], 'rt-1', True))
            self.assertTrue(seen_bounded[-1][1], 'terminal inventory must run with bounded_read=True')
            holders = src.agent_run_holders('rt-1', ['run_a', 'run_b'])
            self.assertEqual(holders, {'run_a': None, 'run_b': None})
            self.assertTrue(seen_bounded[-1][1], 'run inventory must run with bounded_read=True')
            self.assertTrue(src._native_halted)
            self.assertEqual(src._native_halt_unit, broker_unit)
            calls_at_halt = len(seen_bounded)
            # Zero native subprocesses after halt: agent_worker, release_tool_versions, pod
            self.assertEqual(src.agent_worker('ctx_late'), {})
            with patch.object(status, 'running_orca_release', return_value='1.4.278'), \
                    patch('om_toolchain.pod_material', return_value={'version': '0.23.31', 'bundle_digest': 'a' * 64}) as pod:
                self.assertEqual(src.release_tool_versions(), {'Orca': '1.4.278', 'Pod': '0.23.31'})
                pod.assert_called_once_with()
            with self.assertRaises(ValueError):
                src('pod')
            self.assertEqual(len(seen_bounded), calls_at_halt)

        # 2. A late cleanup halt in generate prevents all further native calls.
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            admin = types.SimpleNamespace(store=types.SimpleNamespace(root=root / 'admin'), registered={'os'})
            (root / 'admin').mkdir(parents=True)
            history = {'notes': []}
            cached_rows = [{'id': 'os:5.0.5', 'product': 'OS', 'version': '5.0.5'}]
            monitor_dir = root / 'monitor'
            monitor_dir.mkdir(parents=True)
            st.write_atomic(monitor_dir / 'om-status.json', st.canonical({
                'generated_at': 900, 'text': 'old', 'digest': 'old',
                'board': {'release_catalog_revision': 'a' * 64, 'release_rows': cached_rows},
            }))

            def run_halted_refresh(running_ver):
                native = MagicMock()
                native.project = 'os'
                native.hb = types.SimpleNamespace(pod_command=lambda *a: ['pod', *a])
                native.call.side_effect = AssertionError('No native.call allowed after late cleanup halt')
                native.orca.side_effect = AssertionError('No native.orca allowed after late cleanup halt')
                source = status.Sources.__new__(status.Sources)
                source.admin, source.native, source.page = admin, native, False
                source._native_halted, source._native_halt_unit, source._halt_lock = False, None, status.threading.Lock()

                def fake_generate(src_arg, **_kw):
                    src_arg._mark_cleanup_unknown(hb.ReadCleanupUnknown(broker_unit))
                    return {'generated_at': 1000, 'text': 'status', 'digest': 'digest', 'board': {
                        'work': [{'id': 'os#590'}], 'release_history': history,
                        'gaps': [f'A bounded public read could not be confirmed stopped ({broker_unit}); remaining agents are unknown.'],
                    }}

                with patch.object(status, 'Sources', return_value=source), \
                        patch.object(status, 'generate', side_effect=fake_generate), \
                        patch.object(status, '_relay_public_bot', return_value=None), \
                        patch.object(status.c, 'uidgid', return_value=(1000, 1000)), \
                        patch.object(status.c, 'DEV_ROOT', root / 'dev'), \
                        patch.object(status, 'workboard_usage', return_value={}), \
                        patch.object(status, 'running_orca_release', return_value=running_ver), \
                        patch('om_toolchain.pod_material', side_effect=FileNotFoundError):
                    status.refresh(admin, now=1000, root=monitor_dir)
                native.call.assert_not_called()
                native.orca.assert_not_called()
                return json.loads((monitor_dir / 'om-status.json').read_text())['board']

            # Read the running release without a subprocess.
            kept = run_halted_refresh('1.4.278')
            self.assertEqual(kept['release_rows'], [{'id': 'orca:1.4.278', 'product': 'Orca', 'version': '1.4.278',
                                                     'summary': 'Installed version', 'issues': [], 'dev': 'now'}])
            self.assertEqual(kept['work'], [{'id': 'os#590'}])
            self.assertIn(f'({broker_unit})', kept['gaps'][0])

            # A changed running version must not cause another native read.
            gapped = run_halted_refresh('1.4.279')
            self.assertIn('release_catalog_gap', gapped)
            self.assertEqual([r['id'] for r in gapped['release_rows']], ['orca:1.4.279'])
            self.assertEqual(gapped['work'], [{'id': 'os#590'}])

        # 3. A Pod version cleanup halt stops the Orca status read.
        def stop_fail(unit):
            with patch('subprocess.run', side_effect=subprocess.TimeoutExpired('systemctl', 1)):
                hb.stop_bounded_read(unit, 1.0)

        mid_unit_1 = 'om-hermes-observe-112233445566'
        src_mid1 = status.Sources.__new__(status.Sources)
        src_mid1.native = MagicMock()
        src_mid1.native.hb = types.SimpleNamespace(pod_command=lambda *a: ['pod', *a])
        src_mid1.native.call.side_effect = lambda *_a, **_k: stop_fail(mid_unit_1)
        src_mid1.native.orca.side_effect = AssertionError('orca status must not run after pod --version cleanup unknown')
        with self.assertRaises(hb.ReadCleanupUnknown):
            src_mid1.release_tool_versions()
        self.assertTrue(src_mid1._native_halted)
        self.assertEqual(src_mid1._native_halt_unit, mid_unit_1)
        src_mid1.native.orca.assert_not_called()

    def test_real_owner_unit_cleanup_halt_blocks_cold_sleeping_work_concierge_and_publishes_release_unit(self):
        import re
        import subprocess
        import om_admin
        import om_admin_fam_pod as fam_pod
        import om_hermes_broker as hb
        import om_hermes_paths as hp
        from om_work import projection as proj

        leads = [f'repo-{i}' for i in range(1, 8)]
        healthy_agents = [
            {'id': 'role:director', 'node': 'role:os/director', 'role': 'director',
             'project': 'os', 'status': 'working'},
            *[{'id': f'role:lead:{repo}', 'node': f'role:{repo}/lead', 'role': 'lead',
               'project': repo, 'parent': 'role:os/director', 'status': 'idle'} for repo in leads],
        ]
        healthy_work = [{'id': 'os#590', 'title': 'Live agent map'}]

        def extract_unit(argv):
            for arg in argv:
                if isinstance(arg, str) and arg.startswith('--unit='):
                    return arg.split('=', 1)[1]
            return None

        def run_case(stage, *, warm_sleeping=False, warm_slow_inputs=False, retained_catalog=False):
            from om_work import slow_inputs
            with tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                admin_dir = root / 'admin'
                monitor_dir = root / 'monitor'
                dev_root = root / 'dev'
                hermes_home = root / 'hermes'
                admin_dir.mkdir(parents=True)
                monitor_dir.mkdir(parents=True)
                (dev_root / 'os' / '.git').mkdir(parents=True)
                hermes_home.mkdir(parents=True)
                (hermes_home / om_admin.GATEWAY_STATE).write_text(json.dumps({
                    'gateway_state': 'running', 'active_agents': 0, 'pid': 4242,
                    'start_time': 100, 'updated_at': '2026-11-27T00:00:00Z',
                }), encoding='utf-8')
                if retained_catalog:
                    st.write_atomic(monitor_dir / 'om-status.json', st.canonical({'board': {
                        'release_rows': [{'id': 'os:5.0.7', 'product': 'OS',
                                          'version': '5.0.7', 'dev': 'now'}],
                        'release_catalog_revision': 'a' * 64,
                        'release_catalog_observed_at': 990,
                    }}))
                if warm_sleeping:
                    st.write_atomic(monitor_dir / proj.WRITER_CACHE_NAME, st.canonical({
                        'sleeping_work': {'total': 2, 'to_land': 1, 'orphans': 1, 'stale_base': 0,
                                          'merged': 0, 'unknown': 0, 'complete': True, 'failed_repos': [], 'rows': []},
                        'sleeping_work_at': 990,
                        'sleeping_work_repos': ['os'],
                    }))
                slow_cache = None
                if warm_slow_inputs:
                    slow_cache = {
                        'schema': slow_inputs.SCHEMA,
                        'updated_at': 990.0,
                        'sleeping_work': {
                            'status': 'ok', 'observed_at': 990.0, 'attempted_at': 990.0,
                            'error': None, 'last_failed_repos': [], 'repos': ['os'],
                            'summary': {'total': 2, 'to_land': 0, 'orphans': 2, 'stale_base': 0,
                                        'merged': 0, 'unknown': 0, 'complete': True, 'failed_repos': [],
                                        'rows': [
                                            {'repo': 'os', 'worktree': 'w1', 'branch': 'b1',
                                             'ahead': 1, 'behind': 0, 'verdict': 'orphan'},
                                            {'repo': 'os', 'worktree': 'w2', 'branch': 'b2',
                                             'ahead': 1, 'behind': 0, 'verdict': 'orphan'},
                                        ]},
                        },
                    }
                admin = types.SimpleNamespace(store=types.SimpleNamespace(root=admin_dir), registered={'os'})
                real_native = fam_pod.Native('os')
                source = status.Sources.__new__(status.Sources)
                source.admin, source.native, source.page = admin, real_native, False
                source._native_halted, source._native_halt_unit, source._halt_lock = False, None, status.threading.Lock()
                source._cached_inputs, source._cache_now = slow_cache, 1000.0
                source._cache_gaps, source._cache_gap_lock = [], status.threading.Lock()

                halted_seen = [False]
                stopped_units = []
                after_halt_cmds = []
                git_check_outputs = []
                systemd_calls = []

                def fake_subprocess_run(argv, *args, **kwargs):
                    cmd = list(argv)
                    if cmd[:3] == ['/usr/bin/systemctl', 'stop', '--']:
                        stopped_units.append(cmd[3])
                        halted_seen[0] = True
                        return types.SimpleNamespace(returncode=1, stdout=b'', stderr=b'stop failed')
                    if halted_seen[0]:
                        after_halt_cmds.append(cmd)
                        raise AssertionError(f'Unsafe subprocess started after cleanup-unknown halt: {cmd!r}')
                    unit = extract_unit(cmd)
                    text_cmd = ' '.join(str(part) for part in cmd)
                    if stage == 'late_worker' and 'worker-show' in text_cmd:
                        raise subprocess.TimeoutExpired(cmd, kwargs.get('timeout', 1))
                    if stage == 'release_pod_version' and '--version' in cmd:
                        raise subprocess.TimeoutExpired(cmd, kwargs.get('timeout', 1))
                    if stage == 'release_orca_status' and 'status' in cmd:
                        raise subprocess.TimeoutExpired(cmd, kwargs.get('timeout', 1))
                    if '--version' in cmd:
                        return types.SimpleNamespace(
                            returncode=0, stdout=b'0.22.0\n',
                            stderr=f'\nom-read-complete:{unit}:0\n'.encode())
                    if 'status' in cmd:
                        body = json.dumps({'ok': True, '_meta': {'runtimeId': 'rt-1'},
                                           'result': {'runtime': {'reachable': True, 'runtimeId': 'rt-1',
                                                                  'appVersion': 'v1.4.278'}}}).encode()
                        return types.SimpleNamespace(
                            returncode=0, stdout=body,
                            stderr=f'\nom-read-complete:{unit}:0\n'.encode())
                    raise AssertionError(f'Unexpected subprocess.run call: {cmd!r}')

                def fake_check_output(argv, *args, **kwargs):
                    git_check_outputs.append(list(argv))
                    if halted_seen[0]:
                        raise AssertionError(f'Cold sleeping-work Git started after halt: {argv!r}')
                    return ''

                def fake_systemd(argv, *args, **kwargs):
                    systemd_calls.append(list(argv))
                    if halted_seen[0]:
                        raise AssertionError(f'OM Hermes systemctl started after halt: {argv!r}')
                    return 1, b'', b''

                def fake_generate(src_arg, **_kw):
                    gaps = []
                    if stage == 'late_worker':
                        try:
                            src_arg.agent_worker('ctx_late_worker')
                        except hb.ReadCleanupUnknown as error:
                            gaps.append(status._cleanup_unknown_gap(error.unit))
                    return {
                        'generated_at': 1000, 'text': 'status', 'digest': 'digest',
                        'board': {'agents': [dict(a) for a in healthy_agents], 'work': list(healthy_work),
                                  'release_history': {'notes': []}, 'gaps': gaps},
                    }

                with patch.object(status, 'Sources', return_value=source), \
                        patch.object(status, 'generate', side_effect=fake_generate), \
                        patch.object(status, '_relay_public_bot', return_value=None), \
                        patch.object(status.c, 'uidgid', return_value=(1000, 1000)), \
                        patch.object(status.c, 'DEV_ROOT', dev_root), \
                        patch.object(status, 'workboard_usage', return_value={}), \
                        patch.object(status, 'running_orca_release', return_value='1.4.278'), \
                        patch('om_toolchain.pod_material',
                              side_effect=None if retained_catalog else FileNotFoundError,
                              return_value={'version': '0.23.31', 'bundle_digest': 'a' * 64}) as pod, \
                        patch.object(hp, 'HERMES_HOME', hermes_home), \
                        patch.object(hp, 'read_settings', return_value={'model_id': 'gpt-6.2-sol', 'effort': 'high'}), \
                        patch.object(hb, 'observe_props', return_value=()), \
                        patch.object(hb, 'env_values', return_value={}), \
                        patch.object(hb, 'pod_command', side_effect=lambda *w: ['/usr/bin/pod', *w]), \
                        patch('om_admin_store.admission_deadline', return_value=None), \
                        patch('om_admin_store.admission_check'), \
                        patch.object(om_admin, '_systemd', side_effect=fake_systemd), \
                        patch.object(subprocess, 'run', side_effect=fake_subprocess_run), \
                        patch.object(subprocess, 'check_output', side_effect=fake_check_output):
                    status.refresh(admin, now=1000, root=monitor_dir, cached_inputs=slow_cache)
                if retained_catalog:
                    pod.assert_called_once_with()

                board = json.loads((monitor_dir / 'om-status.json').read_text())['board']
                return board, stopped_units, after_halt_cmds, git_check_outputs, systemd_calls

        # 1. Late worker cleanup halt on cold cache: zero cold sleeping-work Git, zero OM Hermes systemctl,
        # zero release subprocesses, exact broker unit in gaps, Director + all 7 leads + work retained.
        board, stopped, after_cmds, git_calls, sys_calls = run_case('late_worker', warm_sleeping=False)
        self.assertEqual(len(stopped), 1)
        self.assertRegex(stopped[0], r'^om-hermes-observe-[0-9a-f]{12}\.service$')
        unit = stopped[0].removesuffix('.service')
        expected_gap = f'A bounded public read could not be confirmed stopped ({unit}); remaining agents are unknown.'
        self.assertEqual(after_cmds, [])
        self.assertEqual(git_calls, [])
        self.assertEqual(sys_calls, [])
        self.assertEqual(board['gaps'].count(expected_gap), 1)
        self.assertEqual(board['work'], healthy_work)
        self.assertNotIn('sleeping_work', board)
        self.assertEqual([a['id'] for a in board['agents'] if a.get('role') == 'director'], ['role:director'])
        self.assertEqual([a['project'] for a in board['agents'] if a.get('role') == 'lead'], leads)
        concierge = [a for a in board['agents'] if a.get('id') == 'role:concierge']
        self.assertEqual(len(concierge), 1)
        self.assertEqual((concierge[0]['state'], concierge[0]['model']), ('unknown', 'gpt-6.2-sol'))

        # 2. Warm sleeping-work cache is still preserved under a late worker halt without spawning Git.
        warm_board, warm_stopped, warm_after, warm_git, warm_sys = run_case('late_worker', warm_sleeping=True)
        self.assertEqual(len(warm_stopped), 1)
        self.assertEqual(warm_after, [])
        self.assertEqual(warm_git, [])
        self.assertEqual(warm_sys, [])
        self.assertEqual(warm_board['sleeping_work']['total'], 2)

        # 3. Release-stage cleanup halts first discovered after generate (pod --version, orca status):
        # each publishes the exact safe normalized broker unit in board.gaps and stops further release subprocesses.
        for stage in ('release_pod_version', 'release_orca_status'):
            with self.subTest(stage=stage):
                r_board, r_stopped, r_after, _, _ = run_case(stage, warm_sleeping=True)
                self.assertEqual(len(r_stopped), 1)
                self.assertRegex(r_stopped[0], r'^om-hermes-observe-[0-9a-f]{12}\.service$')
                r_unit = r_stopped[0].removesuffix('.service')
                r_gap = f'A bounded public read could not be confirmed stopped ({r_unit}); remaining agents are unknown.'
                self.assertEqual(r_after, [])
                self.assertIn(r_gap, r_board['gaps'])
                self.assertEqual(r_board['release_catalog_gap'],
                                 'Release catalog unavailable. Only installed versions can be shown. Tool versions unavailable.')
                self.assertEqual(r_board['work'], healthy_work)
                self.assertEqual([a['id'] for a in r_board['agents'] if a.get('role') == 'director'], ['role:director'])
                self.assertEqual([a['project'] for a in r_board['agents'] if a.get('role') == 'lead'], leads)

        # 4. Cache-warm slow-inputs path under a late worker halt: preserves sleeping_work with zero Git/systemctl/native calls
        #    and publishes the exact safe broker unit diagnostic.
        cw_board, cw_stopped, cw_after, cw_git, cw_sys = run_case('late_worker', warm_slow_inputs=True)
        self.assertEqual(len(cw_stopped), 1)
        self.assertRegex(cw_stopped[0], r'^om-hermes-observe-[0-9a-f]{12}\.service$')
        cw_unit = cw_stopped[0].removesuffix('.service')
        cw_gap = f'A bounded public read could not be confirmed stopped ({cw_unit}); remaining agents are unknown.'
        self.assertEqual(cw_after, [])
        self.assertEqual(cw_git, [])
        self.assertEqual(cw_sys, [])
        self.assertEqual(cw_board['gaps'].count(cw_gap), 1)
        self.assertEqual(cw_board['sleeping_work']['total'], 2)
        self.assertIn('release_catalog_gap', cw_board)

        # A stale catalog cannot supply installed versions after a halt.
        for stage in ('late_worker', 'release_pod_version'):
            with self.subTest(retained_stage=stage):
                r_board, r_stopped, r_after, _, _ = run_case(stage, retained_catalog=True)
                self.assertEqual(len(r_stopped), 1)
                self.assertRegex(r_stopped[0], r'^om-hermes-observe-[0-9a-f]{12}\.service$')
                r_unit = r_stopped[0].removesuffix('.service')
                self.assertIn(
                    f'A bounded public read could not be confirmed stopped ({r_unit}); remaining agents are unknown.',
                    r_board['gaps'],
                )
                self.assertEqual(r_after, [])
                self.assertNotIn('release_catalog_observed_at', r_board)
                expected_ids = ['pod:0.23.31'] + (['orca:1.4.278'] if stage == 'late_worker' else [])
                expected_dev = dict.fromkeys(expected_ids, 'now')
                self.assertEqual([row['id'] for row in r_board['release_rows']], expected_ids)
                self.assertEqual({row['id']: row.get('dev') for row in r_board['release_rows']}, expected_dev)

    def test_cached_inputs_serve_github_without_git_or_gh(self):
        from om_work import slow_inputs

        now = 1_790_000_000.0
        cached = {
            'schema': slow_inputs.SCHEMA,
            'updated_at': now - 30.0,
            'github': {
                'status': 'ok', 'observed_at': now - 120.0, 'attempted_at': now - 30.0, 'error': None,
                'rows': [{'number': 590, 'title': 'Item 33', 'url': 'https://github.com/j3w1/os/issues/590',
                          'repository': {'nameWithOwner': 'j3w1/os'}, 'labels': [],
                          'createdAt': '2026-11-20T00:00:00Z', 'updatedAt': '2026-11-27T00:00:00Z', 'why': ''}],
            },
            'closed': {'status': 'ok', 'observed_at': now - 120.0, 'attempted_at': now - 30.0, 'error': None, 'rows': []},
        }
        admin = types.SimpleNamespace(store=types.SimpleNamespace(root=pathlib.Path('/nonexistent')))
        source = status.Sources(admin, cached_inputs=cached, now=now)
        source.native = Mock()
        source.native.call.side_effect = AssertionError('Cached hot source must never run git or gh')

        self.assertEqual(len(source('github')), 1)
        self.assertEqual(source.github_at, now - 120.0)
        self.assertEqual(source('closed'), [])

    def test_installed_versions_via_hot_slow_inputs_path(self):
        import datetime as dt
        import om_admin_store as st
        from om_work import slow_inputs

        t0 = dt.datetime(2026, 11, 27, 17, 1, tzinfo=status.CHINA).timestamp()
        obs0 = t0 - 120.0
        commit = 'e' * 40
        def make_cache():
            return {
                'schema': slow_inputs.SCHEMA,
                'updated_at': obs0,
                'github': {'status': 'ok', 'observed_at': obs0, 'attempted_at': obs0, 'error': None, 'rows': []},
                'closed': {'status': 'ok', 'observed_at': obs0, 'attempted_at': obs0, 'error': None, 'rows': []},
                'sleeping_work': {
                    'status': 'ok', 'observed_at': obs0, 'attempted_at': obs0, 'error': None,
                    'last_failed_repos': [], 'repos': ['os'],
                    'summary': {'total': 0, 'to_land': 0, 'orphans': 0, 'stale_base': 0, 'merged': 0,
                                'unknown': 0, 'complete': True, 'failed_repos': [], 'rows': []},
                },
            }

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            mon_dir = root / 'monitor'
            mon_dir.mkdir()
            admin = types.SimpleNamespace(
                store=store, registered=('os',), policy={},
                state=lambda: {'epoch': 1, 'mode': 'normal'},
            )
            tools_phase = {'tools': {'Pod': '0.22.0', 'Orca': '1.4.278'}}
            real_sources = status.Sources

            def make_hot_source(adm, *, cached_inputs=None, now=None, **kw):
                src = real_sources(adm, cached_inputs=cached_inputs, now=now, **kw)
                native = Mock()
                native.project = 'os'
                native.call.side_effect = AssertionError('Hot cached refresh must never call git or gh')
                native.pod_objectives.return_value = []
                native.orca.return_value = {
                    'ok': True, '_meta': {'runtimeId': 'rt-hot'},
                    'result': {'worktrees': [], 'truncated': False, 'totalCount': 0,
                               'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}},
                }
                src.native = native
                src.release_tool_versions = Mock(return_value=dict(tools_phase['tools']))
                src.digest_observation = None
                return src

            def run_hot(ts, cache_doc):
                with (patch.object(status, 'Sources', side_effect=make_hot_source),
                      patch.object(status, '_relay_public_bot', return_value=None),
                      patch.object(status.c, 'uidgid', return_value=(1000, 1000)),
                      patch.object(status, 'workboard_usage', return_value={}),
                      patch.object(status, 'concierge_agent', return_value={
                          'id': 'role:concierge', 'who': 'OM Hermes', 'project': '', 'agent': 'hermes',
                          'model': '', 'effort': '', 'state': 'idle', 'source': 'fixture'}),
                      patch.object(status, '_read_dev_receipt', side_effect=FileNotFoundError),
                      patch('om_kit.installed_release', return_value={
                          'state': 'ok', 'version': '5.0.16', 'source_commit': commit, 'manifest_digest': 'c' * 64}),
                      patch('om_owner_requests.Requests.rows', return_value=[]),
                      patch('om_roles_thin.RoleRecords.rows', return_value=[]),
                      patch('om_orca_resume._manifests', return_value=[]),
                      patch('om_admin_fam_edge.check_target', return_value=None),
                      patch.object(store, 'list', return_value=[])):
                    status.refresh(admin, now=ts, root=mon_dir, cached_inputs=cache_doc)
                return json.loads((mon_dir / 'om-status.json').read_text(encoding='utf-8'))['board']

            b0 = run_hot(t0, make_cache())
            self.assertEqual({r['id']: r.get('dev') for r in b0['release_rows']},
                             {'os:5.0.16': 'now', 'pod:0.22.0': 'now', 'orca:1.4.278': 'now'})

            tools_phase['tools'] = {'Pod': '0.22.0', 'Orca': '1.4.279'}
            b1 = run_hot(t0 + 300.0, make_cache())
            self.assertEqual({r['id']: r.get('dev') for r in b1['release_rows']},
                             {'os:5.0.16': 'now', 'pod:0.22.0': 'now', 'orca:1.4.279': 'now'})

            b2 = run_hot(t0 + 600.0, {})
            self.assertEqual({r['id']: r.get('dev') for r in b2['release_rows']},
                             {'os:5.0.16': 'now', 'pod:0.22.0': 'now', 'orca:1.4.279': 'now'})

            obs3 = t0 + 900.0
            b3 = run_hot(obs3, make_cache())
            self.assertEqual({r['id']: r.get('dev') for r in b3['release_rows']},
                             {'os:5.0.16': 'now', 'pod:0.22.0': 'now', 'orca:1.4.279': 'now'})


class OrcaQuotaReaderTests(unittest.TestCase):
    FIXTURE = pathlib.Path(__file__).resolve().parent / 'fixtures' / 'orca-account-quota.json'

    def _fixture(self) -> dict:
        return json.loads(self.FIXTURE.read_text(encoding='utf-8'))

    def test_fixture_parses_all_providers_pools_fable_credits_and_precision(self):
        import om_orca_quota as oq

        raw = self._fixture()
        # Add synthetic sensitive/unrelated fields outside rateLimits to verify strict scrubbing.
        raw['result']['accounts'] = [
            {'id': 'acct-private-1', 'email': 'owner@example.invalid', 'accessToken': 'sk-ant-api03-SECRETTOKEN1234567890'},
        ]
        now = 1795764540.0
        snap = oq.parse_rate_limits(raw, now=now)
        self.assertTrue(snap['ok'])
        self.assertEqual(snap['state'], 'ok')
        self.assertFalse(snap['stale'])
        self.assertEqual(snap['missing'], [])

        claude = snap['providers']['claude']
        self.assertTrue(claude['available'])
        self.assertEqual(claude['updated_at'], 1795764533.426)
        self.assertEqual(claude['weekly']['used_percent'], 13.0)
        self.assertEqual(claude['weekly']['remaining_percent'], 87.0)
        self.assertEqual(claude['weekly']['resets_at'], 1796241600.305)
        self.assertEqual(claude['fable_weekly']['used_percent'], 4.0)
        self.assertEqual(claude['fable_weekly']['remaining_percent'], 96.0)
        self.assertEqual(snap['pools']['claude-max']['weekly']['used_percent'], 13.0)

        codex = snap['providers']['codex']
        self.assertTrue(codex['available'])
        self.assertEqual(codex['weekly']['used_percent'], 19.0)
        self.assertEqual(codex['weekly']['remaining_percent'], 81.0)
        self.assertEqual(codex['reset_credits'], {
            'available_count': 1,
            'total_earned_count': 0,
            'next_expires_at': 1798264969.06,
        })
        self.assertEqual(snap['pools']['codex']['reset_credits']['available_count'], 1)

        agy = snap['providers']['antigravity']
        self.assertTrue(agy['available'])
        self.assertEqual(agy['weekly']['used_percent'], 100.0)
        self.assertEqual(agy['session']['used_percent'], 67.0)
        self.assertEqual(len(agy['buckets']), 3)
        self.assertEqual(snap['pools']['agy-gemini']['weekly']['used_percent'], 24.0)
        self.assertEqual(snap['pools']['agy-gemini']['weekly']['remaining_percent'], 76.0)
        self.assertEqual(snap['pools']['agy-gemini']['session']['used_percent'], 67.0)
        self.assertEqual(snap['pools']['agy-claude']['weekly']['used_percent'], 100.0)
        self.assertEqual(snap['pools']['agy-claude']['weekly']['remaining_percent'], 0.0)
        self.assertIsNone(snap['pools']['agy-claude']['session'])

        dumped = json.dumps(snap)
        self.assertNotRegex(dumped, 'acct-private|owner@example|SECRETTOKEN|accounts')

        # Full fractional precision is preserved without integer or float-drift rounding.
        raw['result']['rateLimits']['claude']['weekly']['usedPercent'] = 99.125
        precise = oq.parse_rate_limits(raw, now=now)
        self.assertEqual(precise['pools']['claude-max']['weekly']['used_percent'], 99.125)
        self.assertEqual(precise['pools']['claude-max']['weekly']['remaining_percent'], 0.875)

    def test_owner_runtime_command_runs_account_list_json_without_environment_flag(self):
        import om_admin_fam_pod as pod_fam
        import om_orca_quota as oq

        seen = []
        raw_bytes = self.FIXTURE.read_bytes()

        def fake_owner_unit(argv, props, env, **kwargs):
            seen.append((list(argv), dict(kwargs)))
            return 0, raw_bytes, b''

        native = pod_fam.Native('os', run=fake_owner_unit)
        snap = oq.fetch_rate_limits(now=1795764540.0, native=native)
        self.assertTrue(snap['ok'])
        self.assertEqual(len(seen), 1)
        argv, kwargs = seen[0]
        self.assertEqual(argv, ['orca-ide', 'account', 'list', '--json'])
        self.assertNotIn('--environment', argv)
        self.assertNotIn('--full', argv)
        self.assertEqual(kwargs.get('kind'), 'observe')
        self.assertTrue(kwargs.get('bounded_read'))

    def test_stale_future_expired_and_invalid_payloads_fail_explicitly(self):
        import om_orca_quota as oq

        raw = self._fixture()
        # Stale (> 600s old)
        stale = oq.parse_rate_limits(raw, now=1795764540.0 + 900.0)
        self.assertTrue(stale['ok'])
        self.assertTrue(stale['stale'])
        self.assertEqual(stale['state'], 'stale')
        self.assertEqual(set(stale['missing']), {'claude', 'codex', 'antigravity'})
        for pool in oq.POOLS:
            self.assertFalse(stale['pools'][pool]['available'])
            self.assertEqual(stale['pools'][pool]['state'], 'stale')

        # Future updatedAt
        future = oq.parse_rate_limits(raw, now=1795764533.0 - 300.0)
        self.assertEqual(future['providers']['claude']['code'], 'future_reading')
        self.assertFalse(future['pools']['claude-max']['available'])

        # Expired reset window
        expired = oq.parse_rate_limits(raw, now=1796288500.0, fresh_window_s=10_000_000)
        self.assertTrue(expired['providers']['claude']['weekly']['expired'])
        self.assertEqual(expired['pools']['claude-max']['state'], 'expired')
        self.assertFalse(expired['pools']['claude-max']['available'])

        # Malformed, error envelope, booleans, seconds-instead-of-ms
        for bad, expected_state in (
            ('not-a-dict', 'invalid'),
            ({'ok': False, 'error': {'code': 'runtime_unavailable', 'message': 'secret raw output'}}, 'error'),
            ({'ok': True, 'result': {}}, 'invalid'),
        ):
            parsed = oq.parse_rate_limits(bad, now=1795764540.0)
            self.assertFalse(parsed['ok'])
            self.assertEqual(parsed['state'], expected_state)
            self.assertEqual(parsed['missing'], list(oq.PROVIDERS))
            self.assertNotIn('secret raw output', json.dumps(parsed))

        bad_fields = self._fixture()
        bad_fields['result']['rateLimits']['claude']['weekly']['usedPercent'] = True
        bad_fields['result']['rateLimits']['codex']['weekly']['resetsAt'] = 1796357991  # seconds, not ms
        bad_fields['result']['rateLimits']['antigravity']['status'] = 'error'
        partial = oq.parse_rate_limits(bad_fields, now=1795764540.0)
        self.assertIsNone(partial['providers']['claude']['weekly'])
        self.assertFalse(partial['pools']['claude-max']['available'])
        self.assertIsNone(partial['providers']['codex']['weekly'])
        self.assertEqual(partial['providers']['antigravity']['state'], 'error')
        self.assertEqual(partial['providers']['antigravity']['code'], 'provider_status:error')

    def test_shared_cache_concurrency_and_corrupt_recovery(self):
        import threading
        import time
        import om_orca_quota as oq

        raw = self._fixture()
        now = 1795764540.0
        calls = 0
        lock = threading.Lock()

        def slow_runner():
            nonlocal calls
            with lock:
                calls += 1
            return raw

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            # Corrupt cache and history files are recovered safely without raising.
            (state_dir / oq.CACHE_NAME).write_text('{corrupt', encoding='utf-8')
            (state_dir / oq.HISTORY_NAME).write_text('not-json', encoding='utf-8')
            self.assertIsNone(oq.read_cached_quota(now=now, state_dir=state_dir))
            bad_daily = oq.read_daily_usage(state_dir=state_dir)
            self.assertFalse(bad_daily['available'])
            self.assertEqual(bad_daily['code'], 'invalid')

            results = []
            errors = []

            def worker():
                try:
                    results.append(oq.read_quota(now=now, state_dir=state_dir, cache_ttl_s=60, runner=slow_runner))
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            self.assertEqual(len(results), 4)
            self.assertEqual(calls, 1)
            self.assertEqual(sum(1 for r in results if not r['cached']), 1)
            self.assertEqual(sum(1 for r in results if r['cached']), 3)

            # Pure cached read recomputes live staleness after fresh window passes.
            later = oq.read_cached_quota(now=now + 900.0, state_dir=state_dir)
            self.assertIsNotNone(later)
            self.assertTrue(later['stale'])
            self.assertFalse(later['pools']['claude-max']['available'])

            # Failed live read does not crash, returns explicit error snapshot, and is shared during TTL.
            fail_calls = 0

            def failing_runner():
                nonlocal fail_calls
                fail_calls += 1
                raise RuntimeError('raw-token-leak')

            failed = oq.read_quota(
                now=now + 120.0, state_dir=state_dir, cache_ttl_s=60,
                runner=failing_runner,
            )
            self.assertFalse(failed['ok'])
            self.assertFalse(failed['cached'])
            self.assertEqual(failed['code'], 'read_failed')
            self.assertNotIn('raw-token-leak', json.dumps(failed))
            self.assertEqual(fail_calls, 1)

            failed_cached = oq.read_quota(
                now=now + 135.0, state_dir=state_dir, cache_ttl_s=60,
                runner=failing_runner,
            )
            self.assertFalse(failed_cached['ok'])
            self.assertTrue(failed_cached['cached'])
            self.assertEqual(failed_cached['code'], 'read_failed')
            self.assertEqual(fail_calls, 1)

            # Concurrent caller with earlier ts waiting behind a later-ts caller reuses the newer cache
            # without invoking Orca again or regressing fetched_at on disk.
            state_dir2 = pathlib.Path(tmp) / 'skew'
            skew_calls = 0
            started_later = threading.Event()
            release_later = threading.Event()

            def gated_runner():
                nonlocal skew_calls
                skew_calls += 1
                started_later.set()
                release_later.wait(timeout=5)
                return raw

            out_later = []
            out_earlier = []

            def run_later():
                out_later.append(oq.read_quota(now=now + 5.0, state_dir=state_dir2, cache_ttl_s=60, runner=gated_runner))

            def run_earlier():
                started_later.wait(timeout=5)
                out_earlier.append(oq.read_quota(now=now, state_dir=state_dir2, cache_ttl_s=60, runner=gated_runner))

            t_later = threading.Thread(target=run_later)
            t_earlier = threading.Thread(target=run_earlier)
            t_later.start()
            t_earlier.start()
            started_later.wait(timeout=5)
            time.sleep(0.05)
            release_later.set()
            t_later.join()
            t_earlier.join()

            self.assertEqual(skew_calls, 1)
            self.assertFalse(out_later[0]['cached'])
            self.assertTrue(out_earlier[0]['cached'])
            self.assertEqual(out_earlier[0]['fetched_at'], out_later[0]['fetched_at'])
            self.assertGreaterEqual(out_later[0]['fetched_at'], now + 5.0)
            on_disk = json.loads((state_dir2 / oq.CACHE_NAME).read_text(encoding='utf-8'))
            self.assertEqual(on_disk['fetched_at'], out_later[0]['fetched_at'])

    def test_cache_dates_success_and_failure_at_completion_and_waits_for_fetch_budget(self):
        import contextlib
        import om_orca_quota as oq

        now = 1795764540.0
        raw = self._fixture()
        raw['result']['rateLimits']['claude']['weekly']['resetsAt'] = (now + 2) * 1000
        elapsed = 0
        waits = []

        def runner():
            nonlocal elapsed
            elapsed += 5
            return raw

        def failed_runner():
            nonlocal elapsed
            elapsed += 35
            raise TimeoutError

        @contextlib.contextmanager
        def lock(path, *, timeout):
            waits.append(timeout)
            yield

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(oq.time, 'monotonic', side_effect=lambda: elapsed),
              patch.object(oq.c, 'lock', side_effect=lock)):
            root = pathlib.Path(tmp)
            observed = oq.read_quota(now=now, state_dir=root, runner=runner)
            self.assertFalse(observed['pools']['claude-max']['available'])
            self.assertEqual(observed['fetched_at'], now + 5)
            disk = json.loads((root / oq.CACHE_NAME).read_text())
            self.assertEqual(disk['snapshot']['read_at'], disk['fetched_at'])
            failure = oq.read_quota(now=now + 60, state_dir=root, timeout=35, runner=failed_runner,
                                    force_refresh=True)
            self.assertEqual(failure['fetched_at'], now + 95)
            self.assertEqual(failure['code'], 'timeout')
            self.assertGreater(waits[0], oq.DEFAULT_TIMEOUT_S)
            self.assertGreater(waits[1], 35)
            cached = oq.read_quota(now=now + 120, state_dir=root, runner=runner)
            self.assertTrue(cached['cached'])
            self.assertEqual(cached['code'], 'timeout')
            self.assertEqual(elapsed, 40)

    def test_cache_reapplies_allowlists_and_reselects_agy_buckets(self):
        import om_orca_quota as oq

        now = 1795764540.0
        raw = self._fixture()
        rate_limits = raw['result']['rateLimits']
        agy = rate_limits['antigravity']
        agy['buckets'] = [
            {'group': 'Gemini Models', 'usedPercent': 80, 'windowMinutes': 10080, 'resetsAt': (now + 2) * 1000},
            {'group': 'Gemini Models', 'usedPercent': 20, 'windowMinutes': 10080, 'resetsAt': (now + 100) * 1000},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            oq.read_quota(now=now, state_dir=root, runner=lambda: raw)
            cache = root / oq.CACHE_NAME
            doc = json.loads(cache.read_text())
            providers = doc['snapshot']['providers']
            ag = providers['antigravity']
            ag['groups']['agy-gemini']['group'] = 'unknown-group'
            ag['buckets'].extend([
                dict(ag['buckets'][1], group='unknown-group', pool='agy-gemini', used_percent=99),
                dict(ag['buckets'][1], used_percent=-42),
                dict(ag['buckets'][1], window_minutes=10080.0, used_percent=99),
            ])
            providers['claude'].update(state='missing', status=None, code='unknown-code')
            cache.write_text(json.dumps(doc))
            cached = oq.read_cached_quota(now=now + 5, state_dir=root)
            live = oq.parse_rate_limits(raw, now=now + 5)
            self.assertEqual(cached['pools']['agy-gemini'], live['pools']['agy-gemini'])
            self.assertEqual(cached['pools']['agy-gemini']['weekly']['used_percent'], 20)
            self.assertEqual(cached['providers']['claude']['code'], 'missing')
            self.assertNotIn('unknown-', json.dumps(cached))
            doc['schema'] = 'ce-orca-quota-cache/v1'
            cache.write_text(json.dumps(doc))
            self.assertIsNone(oq.read_cached_quota(now=now + 5, state_dir=root))

    def test_authoritative_groups_durations_and_output_allowlist(self):
        import om_orca_quota as oq

        now = 1795764540.0
        raw = self._fixture()
        # Unrelated group labels with 'gpt'/'claude' substrings and non-weekly 60m bucket must not map to pools.
        raw['result']['rateLimits']['antigravity']['buckets'] = [
            {'usedPercent': 12, 'windowMinutes': 60, 'resetsAt': int((now + 3600) * 1000),
             'group': 'Gemini Models', 'windowName': 'Weekly Limit Remaining'},
            {'usedPercent': 88, 'windowMinutes': 10080, 'resetsAt': 1796288409000,
             'group': 'Legacy GPT-3.5 Models', 'windowName': 'Weekly Limit Remaining'},
            {'usedPercent': 77, 'windowMinutes': 10080, 'resetsAt': 1796288409000,
             'group': 'Claude Enterprise acct-9988', 'windowName': 'Secret Label'},
        ]
        # Non-10080 weekly and non-300 session durations must be rejected.
        raw['result']['rateLimits']['claude']['weekly']['windowMinutes'] = 60
        raw['result']['rateLimits']['codex']['weekly']['windowMinutes'] = 300
        raw['result']['rateLimits']['codex']['session'] = {
            'usedPercent': 10, 'windowMinutes': 60, 'resetsAt': 1795769790000,
        }
        snap = oq.parse_rate_limits(raw, now=now)
        self.assertIsNone(snap['providers']['claude']['weekly'])
        self.assertFalse(snap['pools']['claude-max']['available'])
        self.assertIsNone(snap['providers']['codex']['weekly'])
        self.assertIsNone(snap['providers']['codex']['session'])
        self.assertFalse(snap['pools']['codex']['available'])
        self.assertIsNone(snap['pools']['agy-gemini']['weekly'])
        self.assertIsNone(snap['pools']['agy-claude']['weekly'])
        self.assertEqual(snap['providers']['antigravity']['buckets'][0]['window_kind'], 'other')
        self.assertNotIn('acct-9988', json.dumps(snap))
        self.assertNotIn('Secret Label', json.dumps(snap))

        # Arbitrary account-ID-shaped status and envelope error codes are allowlisted away.
        bad_status = self._fixture()
        bad_status['result']['rateLimits']['claude']['status'] = 'acct-99887766'
        parsed_bad = oq.parse_rate_limits(bad_status, now=now)
        self.assertEqual(parsed_bad['providers']['claude']['status'], 'other')
        self.assertEqual(parsed_bad['providers']['claude']['code'], 'provider_status:other')
        self.assertNotIn('acct-99887766', json.dumps(parsed_bad))

        bad_env = oq.parse_rate_limits({'ok': False, 'error': {'code': 'acct-99887766'}}, now=now)
        self.assertEqual(bad_env['code'], 'orca_error')
        self.assertNotIn('acct-99887766', json.dumps(bad_env))

    def test_hourly_history_repeat_rotation_and_no_cross_window_delta_fiction(self):
        import datetime as dt
        import om_orca_quota as oq

        base_dt = dt.datetime(2026, 11, 10, 9, 15, tzinfo=status.CHINA)
        reset_w1 = int((base_dt + dt.timedelta(minutes=90)).timestamp() * 1000)
        reset_w2 = int((base_dt + dt.timedelta(days=7, minutes=90)).timestamp() * 1000)

        def make_payload(ts: float, claude_used: float, agy_gem_used: float, resets_ms: int) -> dict:
            ms = int(ts * 1000)
            return {
                'ok': True,
                'result': {
                    'rateLimits': {
                        'claude': {
                            'status': 'ok',
                            'updatedAt': ms - 2000,
                            'weekly': {'usedPercent': claude_used, 'windowMinutes': 10080, 'resetsAt': resets_ms},
                            'fableWeekly': {'usedPercent': 2.5, 'windowMinutes': 10080, 'resetsAt': resets_ms},
                        },
                        'codex': {
                            'status': 'ok',
                            'updatedAt': ms - 2000,
                            'weekly': {'usedPercent': 10, 'windowMinutes': 10080, 'resetsAt': resets_ms},
                        },
                        'antigravity': {
                            'status': 'ok',
                            'updatedAt': ms - 2000,
                            'weekly': {'usedPercent': 100, 'windowMinutes': 10080, 'resetsAt': resets_ms},
                            'buckets': [
                                {'usedPercent': agy_gem_used, 'windowMinutes': 10080, 'resetsAt': resets_ms,
                                 'group': 'Gemini Models', 'windowName': 'Weekly Limit Remaining'},
                                {'usedPercent': 100, 'windowMinutes': 10080, 'resetsAt': resets_ms,
                                 'group': 'Claude and GPT models', 'windowName': 'Weekly Limit Remaining'},
                            ],
                        },
                    }
                },
            }

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            # Repeat samples in the same hour -> still strictly 1 sample for 09:00.
            t0 = base_dt.timestamp()
            oq.read_quota(now=t0, state_dir=state_dir, force_refresh=True,
                          runner=lambda: make_payload(t0, 10.0, 20.0, reset_w1))
            oq.read_quota(now=t0 + 600, state_dir=state_dir, force_refresh=True,
                          runner=lambda: make_payload(t0 + 600, 12.25, 22.0, reset_w1))
            # Out-of-order older repeat in same hour does not regress the hour sample.
            oq.read_quota(now=t0 + 120, state_dir=state_dir, force_refresh=True,
                          runner=lambda: make_payload(t0 + 120, 10.5, 20.5, reset_w1))

            # Next hour same window -> +5.25% claude, +4.0% agy-gemini.
            t1 = (base_dt + dt.timedelta(hours=1)).timestamp()
            oq.read_quota(now=t1, state_dir=state_dir, force_refresh=True,
                          runner=lambda: make_payload(t1, 17.5, 26.0, reset_w1))

            # Hour after: weekly reset boundary! Claude drops 17.5 -> 3.0 with new resetsAt.
            t2 = (base_dt + dt.timedelta(hours=2)).timestamp()
            oq.read_quota(now=t2, state_dir=state_dir, force_refresh=True,
                          runner=lambda: make_payload(t2, 3.0, 4.0, reset_w2))

            # Hour after reset in new window: 3.0 -> 6.5 (+3.5% real usage after reset).
            t3 = (base_dt + dt.timedelta(hours=3)).timestamp()
            oq.read_quota(now=t3, state_dir=state_dir, force_refresh=True,
                          runner=lambda: make_payload(t3, 6.5, 9.0, reset_w2))

            daily = oq.read_daily_usage(now=t3, state_dir=state_dir)
            self.assertTrue(daily['available'])
            self.assertFalse(daily['stale'])
            self.assertEqual(daily['sample_count'], 4)
            self.assertEqual(len(daily['days']), 1)
            day0 = daily['days'][0]
            self.assertEqual(day0['day'], '2026-11-10')
            self.assertEqual(day0['sample_count'], 4)
            # Delta is 5.25 (before reset) + 3.5 (after reset) = 8.75; NO cross-window fiction!
            self.assertEqual(day0['pools']['claude-max']['delta_used_percent'], 8.75)
            self.assertTrue(day0['pools']['claude-max']['window_reset'])
            self.assertEqual(day0['pools']['agy-gemini']['delta_used_percent'], 9.0)

            # Bounded rotation across 20 China days keeps at most HISTORY_MAX_DAYS (14).
            last_ts = t3
            for day_offset in range(1, 20):
                ts = (base_dt + dt.timedelta(days=day_offset)).timestamp()
                last_ts = ts
                resets_ms = int((ts + 5 * 86400) * 1000)
                oq.read_quota(now=ts, state_dir=state_dir, force_refresh=True,
                              runner=lambda ts=ts, r=resets_ms: make_payload(ts, 15.0, 25.0, r))
            rotated = oq.read_daily_usage(now=last_ts, state_dir=state_dir)
            self.assertTrue(rotated['available'])
            self.assertFalse(rotated['stale'])
            self.assertLessEqual(len(rotated['days']), oq.HISTORY_MAX_DAYS)
            self.assertEqual(len(rotated['days']), oq.HISTORY_MAX_DAYS)
            self.assertEqual(rotated['days'][-1]['day'], '2026-11-29')
            self.assertEqual(rotated['days'][0]['day'], '2026-11-16')
            # Single-sample day with no same-day predecessor reports None delta + midnight_gap (no fiction).
            self.assertIsNone(rotated['days'][-1]['pools']['claude-max']['delta_used_percent'])
            self.assertTrue(rotated['days'][-1]['pools']['claude-max']['midnight_gap'])

            # Calendar bound applies on read even when fresh writes stop: 20 days later history is stale.
            stale_hist = oq.read_daily_usage(now=last_ts + 20 * 86400, state_dir=state_dir)
            self.assertFalse(stale_hist['available'])
            self.assertTrue(stale_hist['stale'])
            self.assertEqual(stale_hist['code'], 'history_stale')
            self.assertEqual(stale_hist['days'], [])

    def test_daily_usage_provider_timestamps_midnight_negative_and_reset_ambiguity(self):
        import datetime as dt
        import om_orca_quota as oq

        day1_late = dt.datetime(2026, 11, 20, 23, 58, tzinfo=status.CHINA).timestamp()
        day2_poll = dt.datetime(2026, 11, 21, 0, 3, tzinfo=status.CHINA).timestamp()
        day2_later = dt.datetime(2026, 11, 21, 1, 5, tzinfo=status.CHINA).timestamp()
        reset_ts = dt.datetime(2026, 11, 25, 0, 0, tzinfo=status.CHINA).timestamp()

        # 1. Provider updated_at at 23:58 first polled at 00:03 is attributed to 2026-11-20, not 2026-11-21,
        #    and the overnight step 23:58 -> 01:05 is NOT credited to 2026-11-21.
        samples = [
            {
                'hour': '2026-11-21T00', 'day': '2026-11-21', 'sampled_at': day2_poll,
                'pools': {'claude-max': {'used_percent': 10.0, 'resets_at': reset_ts, 'updated_at': day1_late}},
                'fable_weekly': None,
            },
            {
                'hour': '2026-11-21T01', 'day': '2026-11-21', 'sampled_at': day2_later,
                'pools': {'claude-max': {'used_percent': 25.0, 'resets_at': reset_ts, 'updated_at': day2_later}},
                'fable_weekly': None,
            },
        ]
        days = {d['day']: d for d in oq.summarize_daily_usage(samples, now=day2_later)}
        self.assertEqual(set(days), {'2026-11-20', '2026-11-21'})
        self.assertIsNone(days['2026-11-20']['pools']['claude-max']['delta_used_percent'])
        self.assertIsNone(days['2026-11-21']['pools']['claude-max']['delta_used_percent'])
        self.assertTrue(days['2026-11-21']['pools']['claude-max']['midnight_gap'])

        # A same-window drop across midnight contaminates the apparent recovery after midnight.
        overnight = [
            dict(samples[0], hour='2026-11-20T23', day='2026-11-20', sampled_at=day1_late,
                 pools={'claude-max': {'used_percent': 30, 'resets_at': reset_ts, 'updated_at': day1_late}}),
            dict(samples[0], pools={'claude-max': {'used_percent': 10, 'resets_at': reset_ts,
                                                   'updated_at': day2_poll}}),
            dict(samples[1], pools={'claude-max': {'used_percent': 30, 'resets_at': reset_ts,
                                                   'updated_at': day2_later}}),
        ]
        correction = oq.summarize_daily_usage(overnight, now=day2_later)[-1]['pools']['claude-max']
        self.assertTrue(correction['midnight_gap'])
        self.assertTrue(correction['negative_step'])
        self.assertIsNone(correction['delta_used_percent'])

        # 2. Same-reset 30 -> 10 -> 30 correction is marked ambiguous/negative_step, NOT +20.
        t0 = dt.datetime(2026, 11, 22, 9, 0, tzinfo=status.CHINA).timestamp()
        neg_samples = [
            {'hour': '2026-11-22T09', 'day': '2026-11-22', 'sampled_at': t0,
             'pools': {'claude-max': {'used_percent': 30.0, 'resets_at': reset_ts, 'updated_at': t0}},
             'fable_weekly': None},
            {'hour': '2026-11-22T10', 'day': '2026-11-22', 'sampled_at': t0 + 3600,
             'pools': {'claude-max': {'used_percent': 10.0, 'resets_at': reset_ts, 'updated_at': t0 + 3600}},
             'fable_weekly': None},
            {'hour': '2026-11-22T11', 'day': '2026-11-22', 'sampled_at': t0 + 7200,
             'pools': {'claude-max': {'used_percent': 30.0, 'resets_at': reset_ts, 'updated_at': t0 + 7200}},
             'fable_weekly': None},
        ]
        neg_days = oq.summarize_daily_usage(neg_samples, now=t0 + 7200)
        cl_neg = neg_days[0]['pools']['claude-max']
        self.assertIsNone(cl_neg['delta_used_percent'])
        self.assertTrue(cl_neg['negative_step'])
        self.assertTrue(cl_neg['ambiguous'])

        # 3. Reset timestamp shifted by 60s (within old 120s tolerance) or crossed reset is NOT same window.
        cross_t0 = dt.datetime(2026, 11, 22, 12, 0, tzinfo=status.CHINA).timestamp()
        cross_reset = cross_t0 + 30.0
        cross_t1 = cross_t0 + 60.0
        cross_samples = [
            {'hour': '2026-11-22T12', 'day': '2026-11-22', 'sampled_at': cross_t0,
             'pools': {'codex': {'used_percent': 10.0, 'resets_at': cross_reset, 'updated_at': cross_t0}},
             'fable_weekly': None},
            {'hour': '2026-11-22T13', 'day': '2026-11-22', 'sampled_at': cross_t1,
             'pools': {'codex': {'used_percent': 15.0, 'resets_at': cross_reset + 60.0, 'updated_at': cross_t1}},
             'fable_weekly': None},
        ]
        cross_days = oq.summarize_daily_usage(cross_samples, now=cross_t1)
        cx_cross = cross_days[0]['pools']['codex']
        self.assertIsNone(cx_cross['delta_used_percent'])
        self.assertTrue(cx_cross['window_reset'])

    def test_daily_usage_sums_valid_segments_and_separates_zero_gap_and_missing(self):
        """#759: one bad or missing interval costs only itself; the rest of the day still sums."""
        import datetime as dt
        import om_orca_quota as oq

        day = dt.datetime(2026, 11, 22, 0, 0, tzinfo=status.CHINA).timestamp()
        reset = day + 5 * 86400

        def row(hour, used, *, resets=reset, pool='claude-max'):
            at = day + hour * 3600.0
            stamp = dt.datetime.fromtimestamp(at, status.CHINA)
            return {'hour': stamp.strftime('%Y-%m-%dT%H'), 'day': stamp.date().isoformat(), 'sampled_at': at,
                    'pools': {pool: {'used_percent': used, 'resets_at': resets, 'updated_at': at}},
                    'fable_weekly': None}

        def summary(rows, pool='claude-max'):
            days = oq.summarize_daily_usage(rows, now=day + 86399)
            return days[-1]['pools'][pool]

        # A same-window drop (9 -> 5) costs only the drop and the recovery from it (5 -> 7); 2 + 3 + 1 still count.
        drop = summary([row(9, 10), row(10, 12), row(11, 15), row(12, 11), row(13, 13), row(14, 14)])
        self.assertEqual(drop['delta_used_percent'], 6.0)
        self.assertTrue(drop['negative_step'])
        self.assertTrue(drop['ambiguous'])
        self.assertFalse(drop['coverage_gap'])

        # Hours 11-13 are unread: the 12 -> 20 step across them is no hourly interval and is not counted.
        gap = summary([row(9, 10), row(10, 12), row(14, 20), row(15, 21)])
        self.assertEqual(gap['delta_used_percent'], 3.0)
        self.assertTrue(gap['coverage_gap'])
        self.assertTrue(gap['partial_coverage'])
        self.assertEqual(gap['gap_spans'], [[day + 10 * 3600.0, day + 14 * 3600.0]])
        self.assertIn('coverage_gap', gap['gap_reasons'])

        # Observed zero (two readings in one window that did not move) is 0.0; one reading proves nothing: None.
        self.assertEqual(summary([row(9, 100), row(10, 100)])['delta_used_percent'], 0.0)
        self.assertIsNone(summary([row(9, 100)])['delta_used_percent'])
        # Only a gap between the readings: nothing observed, so None and never 0.
        only_gap = summary([row(9, 10), row(14, 20)])
        self.assertIsNone(only_gap['delta_used_percent'])
        self.assertTrue(only_gap['coverage_gap'])

        # A reset day sums both sides of the reset; the 99 -> 1 jump is never counted.
        before, after = reset - 3 * 3600.0, reset + 5 * 86400
        reset_day = summary([row(2, 90, resets=before + 1000), row(3, 95, resets=before + 1000),
                             row(4, 99, resets=before + 1000), row(5, 1, resets=after), row(6, 4, resets=after),
                             row(7, 9, resets=after)])
        self.assertEqual(reset_day['delta_used_percent'], 9.0 + 8.0)
        self.assertTrue(reset_day['window_reset'])

        # Conflicting readings at one instant exclude both intervals that touch it; later proved intervals count.
        def at(hour, used, *, resets=reset, stamp=None):
            r = row(hour, used, resets=resets)
            if stamp is not None:
                r['pools']['claude-max']['updated_at'] = stamp
            return r

        same_instant = day + 10 * 3600.0
        reviewer = [row(9, 10), at(10, 30), at(10, 12, stamp=same_instant), row(11, 14), row(12, 15)]
        reviewer[1]['hour'] = reviewer[2]['hour'] = '2026-11-22T10'
        for ordered in (reviewer, [reviewer[0], reviewer[2], reviewer[1], *reviewer[3:]], reviewer[::-1]):
            dup_day = summary(ordered)
            self.assertEqual(dup_day['delta_used_percent'], 1.0)
            self.assertTrue(dup_day['reset_ambiguity'])
            self.assertTrue(dup_day['ambiguous'])
            self.assertFalse(dup_day['negative_step'])
            self.assertNotIn('negative_step', dup_day['gap_reasons'])
            self.assertEqual(dup_day['samples'], 4)
            self.assertEqual(dup_day['start_used_percent'], 10)
            self.assertEqual(dup_day['end_used_percent'], 15)

        # Matching duplicates (stored in two hours, or a reset within tolerance) count once, with no ambiguity.
        twin = [row(9, 10), row(10, 12), at(10, 12, stamp=same_instant), row(11, 14)]
        twin[2]['hour'] = '2026-11-22T11'
        twin[2]['pools']['claude-max']['resets_at'] = reset + oq.RESET_MATCH_TOLERANCE_S
        for ordered in (twin, twin[::-1]):
            twin_day = summary(ordered)
            self.assertEqual(twin_day['delta_used_percent'], 4.0)
            self.assertEqual(twin_day['samples'], 3)
            self.assertFalse(twin_day['reset_ambiguity'])
            self.assertFalse(twin_day['ambiguous'])

        # Same value with reset identities past the tolerance is a conflict, not a window change or a negative step.
        ident = [row(9, 10), row(10, 12), at(10, 12, resets=reset + 3600.0, stamp=same_instant), row(11, 14), row(12, 15)]
        for ordered in (ident, ident[::-1]):
            ident_day = summary(ordered)
            self.assertEqual(ident_day['delta_used_percent'], 1.0)
            self.assertTrue(ident_day['reset_ambiguity'])
            self.assertFalse(ident_day['window_reset'])
            self.assertFalse(ident_day['negative_step'])

        # A conflict at the day's edge is not a baseline for anything, and a lower twin is no drop to distrust.
        edge = [row(9, 10), at(9, 4, stamp=day + 9 * 3600.0), row(10, 12), row(11, 13)]
        edge[1]['hour'] = '2026-11-22T09'
        edge_day = summary(edge)
        self.assertEqual(edge_day['delta_used_percent'], 1.0)
        self.assertEqual(edge_day['start_used_percent'], 12)  # the first proved reading, never one of the twins
        self.assertEqual(edge_day['end_used_percent'], 13)
        self.assertFalse(edge_day['negative_step'])

    def test_daily_partial_coverage_uses_provider_hours_across_a_day_rollover(self):
        """#759: a cached previous-day provider stamp in the next day's first stored hour is not missing coverage."""
        import copy
        import datetime as dt
        from om_work import projection as proj
        import om_orca_quota as oq

        # The real history shape (tests/fixtures/quota-history-759.json: four pools plus fable_weekly), Nov 24 00:00
        # to Nov 25 02:59, with one change: the 00:59 poll on Nov 25 still carries Claude's 23:58 stamp from Nov 24,
        # and Claude's next reading is stamped 01:20, 82 minutes later: a missed hour, not a coverage gap.
        from zoneinfo import ZoneInfo
        import om_settings

        doc = json.loads((support.ROOT / 'tests/fixtures/quota-history-759.json').read_text(encoding='utf-8'))
        tz_name = om_settings.core_snapshot()['time_zone']
        src_tz = ZoneInfo('Asia/Shanghai')
        dst_tz = ZoneInfo(tz_name)
        rows = [copy.deepcopy(r) for r in doc['samples'] if '2026-11-24T00' <= r['hour'] <= '2026-11-25T02']
        if tz_name != 'Asia/Shanghai':
            def reanchor(ts):
                if not isinstance(ts, (int, float)):
                    return ts
                return dt.datetime.fromtimestamp(ts, src_tz).replace(tzinfo=dst_tz).timestamp()

            for r in rows:
                r['sampled_at'] = reanchor(r['sampled_at'])
                for point in (*r.get('pools', {}).values(), r.get('fable_weekly')):
                    if isinstance(point, dict):
                        for key in ('updated_at', 'resets_at'):
                            if key in point:
                                point[key] = reanchor(point[key])
        cached = dt.datetime(2026, 11, 24, 23, 58, 12, tzinfo=dst_tz).timestamp()
        first = next(r for r in rows if r['hour'] == '2026-11-25T00')
        for point in (first['pools']['claude-max'], first['fable_weekly']):
            point['updated_at'] = cached
        after = next(r for r in rows if r['hour'] == '2026-11-25T01')
        for point in (after['pools']['claude-max'], after['fable_weekly']):
            point['updated_at'] = dt.datetime(2026, 11, 25, 1, 20, tzinfo=dst_tz).timestamp()
        pools = ('claude-max', 'codex', 'agy-gemini', 'agy-claude')
        now = rows[-1]['sampled_at'] + 60.0

        by_day = {d['day']: d for d in oq.summarize_daily_usage(rows, now=now)}
        for pool in pools:
            self.assertFalse(by_day['2026-11-24']['pools'][pool]['partial_coverage'], pool)
        # Nov 25: Claude has no reading stamped in China hour 00, which is measured and stays partial.
        self.assertEqual([p for p in pools if by_day['2026-11-25']['pools'][p]['partial_coverage']], ['claude-max'])
        # The stored-hour count is the sampler's own measure and keeps its meaning: the cached stamp's row counts for Nov 24.
        self.assertEqual((by_day['2026-11-24']['sample_count'], by_day['2026-11-25']['sample_count']), (25, 3))

        # Real missing agy coverage is still partial, and an unread day has no agy bucket, never a fabricated zero.
        gone = copy.deepcopy(rows)
        for row in gone:
            if row['hour'] >= '2026-11-24T20':
                row['pools'].pop('agy-gemini')
                row['pools'].pop('agy-claude')
        gone_days = {d['day']: d for d in oq.summarize_daily_usage(gone, now=now)}
        self.assertTrue(gone_days['2026-11-24']['pools']['agy-gemini']['partial_coverage'])
        self.assertFalse(gone_days['2026-11-24']['pools']['claude-max']['partial_coverage'])
        self.assertFalse(gone_days['2026-11-24']['pools']['codex']['partial_coverage'])
        self.assertNotIn('agy-gemini', gone_days['2026-11-25']['pools'])

        # Published through the real history file and projection.
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for name, history, expect in (('whole', rows, []), ('agy gone', gone, ['agy_gemini', 'agy_claude'])):
                stored = []
                for item in history:
                    utc_dt = dt.datetime.fromtimestamp(item['sampled_at'], dt.timezone.utc)
                    stored.append(dict(item, hour=utc_dt.strftime('%Y-%m-%dT%H'), day=utc_dt.strftime('%Y-%m-%d')))
                (root / oq.HISTORY_NAME).write_text(json.dumps({'schema': oq.HISTORY_SCHEMA, 'clock': 'UTC', 'samples': stored}))
                published = oq.read_daily_usage(now=now, state_dir=root, days=7)
                self.assertTrue(published['available'], name)
                usage = proj.workboard_usage({}, published, now, paused_agents=[], soft_drained_agents=[])
                nov24 = next(d for d in usage['per_day'] if d['date'] == '2026-11-24')
                self.assertEqual(nov24['partial_pools'], expect, name)
                nov25 = next(d for d in usage['per_day'] if d['date'] == '2026-11-25')
                self.assertIn('claude', nov25['partial_pools'], name)

    def test_history_validates_persisted_clocks_and_counts_each_stored_hour_once(self):
        import datetime as dt
        from zoneinfo import ZoneInfo
        import om_orca_quota as oq
        import om_settings

        tz = ZoneInfo(om_settings.core_snapshot()['time_zone'])
        now = dt.datetime(2026, 11, 21, 0, 3, tzinfo=tz).timestamp()
        utc_dt = dt.datetime.fromtimestamp(now, dt.timezone.utc)
        reset = now + 3600
        point = {'used_percent': 20, 'resets_at': reset, 'updated_at': now}
        row = {'hour': utc_dt.strftime('%Y-%m-%dT%H'), 'day': utc_dt.strftime('%Y-%m-%d'), 'sampled_at': now,
               'pools': {'claude-max': dict(point, updated_at=now - 300), 'codex': point}}
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            history = root / oq.HISTORY_NAME

            def read(sample):
                history.write_text(json.dumps({'schema': oq.HISTORY_SCHEMA, 'clock': 'UTC', 'samples': [sample]}))
                return oq.read_daily_usage(now=now, state_dir=root, days=7)

            result = read(row)
            self.assertTrue(result['available'])
            self.assertEqual([d['day'] for d in result['days']], ['2026-11-20', '2026-11-21'])
            self.assertEqual([d['sample_count'] for d in result['days']], [1, 1])
            self.assertEqual(result['sample_count'], 1)
            for bad in (
                dict(row, sampled_at=1e100),
                dict(row, hour=(utc_dt + dt.timedelta(hours=4)).strftime('%Y-%m-%dT%H')),
                dict(row, day=(utc_dt - dt.timedelta(days=1)).strftime('%Y-%m-%d')),
                dict(row, pools={'codex': dict(point, updated_at=1e100)}),
                dict(row, pools={'codex': dict(point, resets_at=1e100)}),
                dict(row, pools={'codex': dict(point, updated_at=now + 3600)}),
            ):
                with self.subTest(sample=bad):
                    unavailable = read(bad)
                    self.assertFalse(unavailable['available'])
                    self.assertEqual(unavailable['code'], 'invalid')

    def test_daily_usage_preserves_both_repeated_hours_across_berlin_october_clock_change(self):
        import datetime as dt
        from zoneinfo import ZoneInfo
        import om_orca_quota as oq
        import om_settings

        berlin = ZoneInfo('Europe/Berlin')
        # Sunday 2026-10-25 in Europe/Berlin is a 25-hour fall-back day (02:00+02:00 and 02:00+01:00).
        start_utc = dt.datetime(2026, 10, 24, 22, 5, tzinfo=dt.timezone.utc)  # 2026-10-25 00:05+02:00
        reset_ts = (start_utc + dt.timedelta(days=5)).timestamp()
        samples = []
        for idx in range(25):
            at = start_utc + dt.timedelta(hours=idx)
            local = at.astimezone(berlin)
            ts = at.timestamp()
            point = {'used_percent': float(10 + idx), 'resets_at': reset_ts, 'updated_at': ts}
            samples.append({
                'hour': local.strftime('%Y-%m-%dT%H'),
                'day': local.strftime('%Y-%m-%d'),
                'sampled_at': ts,
                'pools': {'claude-max': dict(point), 'codex': dict(point)},
            })
        now = (start_utc + dt.timedelta(hours=24, minutes=30)).timestamp()
        with patch.object(om_settings, 'core_snapshot',
                          return_value=dict(om_settings.fallback_values(), time_zone='Europe/Berlin')):
            days = oq.summarize_daily_usage(samples, now=now)
        self.assertEqual([d['day'] for d in days], ['2026-10-25'])
        day = days[0]
        self.assertEqual(day['sample_count'], 25)
        self.assertEqual(day['pools']['claude-max']['delta_used_percent'], 24.0)
        self.assertFalse(day['pools']['claude-max']['partial_coverage'])
        self.assertEqual(day['pools']['codex']['delta_used_percent'], 24.0)
        self.assertFalse(day['pools']['codex']['partial_coverage'])

    @staticmethod
    def _agy_usage_fixture(*, gem_weekly=0.68, gem_5h=0.94, cld_weekly=0,
                           gem_weekly_reset='2026-12-08T09:00:00Z',
                           gem_5h_reset='2026-12-03T16:45:00Z',
                           cld_weekly_reset='2026-12-03T09:00:00Z') -> dict:
        # Sanitized representative recorded-shape synthetic `agy usage --json` payload (#752 slice a).
        return {
            'ok': True,
            'account': {'email': 'synthetic@example.invalid', 'token': 'ag-secret-fixture-value'},
            'command': {
                'name': 'usage',
                'data': {
                    'groups': [
                        {
                            'name': 'Gemini Models',
                            'buckets': [
                                {'window': 'weekly', 'remaining_fraction': gem_weekly, 'reset_time': gem_weekly_reset},
                                {'window': '5h', 'remaining_fraction': gem_5h, 'reset_time': gem_5h_reset},
                            ],
                        },
                        {
                            'name': 'Claude and GPT models',
                            'buckets': [
                                {'window': 'weekly', 'remaining_fraction': cld_weekly, 'reset_time': cld_weekly_reset},
                                {'window': '5h', 'disabled': True, 'remaining_fraction': 0},
                            ],
                        },
                        {
                            'name': 'Unrelated Model Group',
                            'buckets': [
                                {'window': 'weekly', 'remaining_fraction': 0.5, 'reset_time': gem_weekly_reset},
                            ],
                        },
                    ],
                },
            },
        }

    def test_agy_usage_parser_and_native_owner_runtime_contract(self):
        import datetime as dt
        import om_admin_fam_pod as pod_fam
        import om_orca_quota as oq

        now = dt.datetime(2026, 12, 3, 3, 45, tzinfo=dt.timezone.utc).timestamp()
        payload = self._agy_usage_fixture()
        parsed = oq.parse_agy_usage(payload, now=now)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed['source'], 'agy-usage')
        self.assertEqual(parsed['state'], 'ok')
        self.assertTrue(parsed['available'])
        self.assertFalse(parsed['stale'])
        self.assertEqual(len(parsed['buckets']), 3)

        gem = parsed['groups']['agy-gemini']
        self.assertEqual(gem['group'], 'Gemini Models')
        self.assertEqual(gem['weekly']['used_percent'], 32.0)
        self.assertEqual(gem['weekly']['remaining_percent'], 68.0)
        self.assertEqual(gem['weekly']['window_minutes'], 10080)
        self.assertEqual(gem['weekly']['resets_at'], dt.datetime(2026, 12, 8, 9, 0, tzinfo=dt.timezone.utc).timestamp())
        self.assertEqual(gem['session']['used_percent'], 6.0)
        self.assertEqual(gem['session']['remaining_percent'], 94.0)
        self.assertEqual(gem['session']['window_minutes'], 300)
        self.assertEqual(gem['session']['resets_at'], dt.datetime(2026, 12, 3, 16, 45, tzinfo=dt.timezone.utc).timestamp())

        cld = parsed['groups']['agy-claude']
        self.assertEqual(cld['group'], 'Claude and GPT models')
        # Real 0 remaining stays 0% remaining (100% used); disabled 5h bucket is absent (None, never 0%).
        self.assertEqual(cld['weekly']['used_percent'], 100.0)
        self.assertEqual(cld['weekly']['remaining_percent'], 0.0)
        self.assertEqual(cld['weekly']['resets_at'], dt.datetime(2026, 12, 3, 9, 0, tzinfo=dt.timezone.utc).timestamp())
        self.assertIsNone(cld['session'])

        dumped = json.dumps(parsed)
        self.assertNotRegex(dumped, 'synthetic@example|ag-secret-fixture|Unrelated Model Group')

        # Malformed, disabled-only, bool/out-of-range fraction, and naive timestamp payloads return None.
        for bad in (
            None,
            {'ok': False, 'code': 'timeout'},
            {'command': {'data': {'groups': [{'name': 'Gemini Models', 'buckets': [
                {'window': 'weekly', 'disabled': True, 'remaining_fraction': 0.5, 'reset_time': '2026-12-08T09:00:00Z'},
                {'window': 'weekly', 'remaining_fraction': True, 'reset_time': '2026-12-08T09:00:00Z'},
                {'window': 'weekly', 'remaining_fraction': 1.2, 'reset_time': '2026-12-08T09:00:00Z'},
                {'window': 'weekly', 'remaining_fraction': 0.5, 'reset_time': '2026-12-08T09:00:00'},
                {'window': 'daily', 'remaining_fraction': 0.5, 'reset_time': '2026-12-08T09:00:00Z'},
            ]}]}}},
        ):
            self.assertIsNone(oq.parse_agy_usage(bad, now=now))

        # Native.agy_usage runs fixed `agy usage --json` directly (no shell, no prompt, bounded_read observe).
        seen = []
        raw_bytes = json.dumps(payload).encode('utf-8')

        def fake_owner_unit(argv, props, env, **kwargs):
            seen.append((list(argv), dict(kwargs)))
            return 0, raw_bytes, b''

        native = pod_fam.Native(pod_fam.RELAY_PROJECT, run=fake_owner_unit)
        reply = native.agy_usage(timeout=12.0)
        self.assertEqual(reply, payload)
        self.assertEqual(len(seen), 1)
        argv, kwargs = seen[0]
        self.assertEqual(argv, [str(native.hb.HOME / '.local/bin/agy'), 'usage', '--json'])
        self.assertEqual(kwargs.get('kind'), 'observe')
        self.assertTrue(kwargs.get('bounded_read'))
        self.assertEqual(kwargs.get('timeout'), 12.0)
        self.assertNotIn('stdin', kwargs)

        # Timeout and bad JSON return safe error envelopes without raising.
        timeout_native = pod_fam.Native(pod_fam.RELAY_PROJECT, run=lambda *a, **kw: (None, b'', b'TimeoutExpired'))
        self.assertEqual(timeout_native.agy_usage(timeout=5.0), {'ok': False, 'code': 'timeout'})
        bad_json_native = pod_fam.Native(pod_fam.RELAY_PROJECT, run=lambda *a, **kw: (0, b'{bad', b''))
        self.assertEqual(bad_json_native.agy_usage(timeout=5.0), {'ok': False, 'code': 'bad_response'})

    def test_agy_fallback_precedence_cache_freshness_and_daily_history(self):
        import datetime as dt
        from om_work import projection as proj
        import om_orca_quota as oq

        now = dt.datetime(2026, 12, 3, 3, 45, tzinfo=dt.timezone.utc).timestamp()

        def orca_payload(*, include_agy=True, agy_age_s=5.0):
            raw = self._fixture()
            rl = raw['result']['rateLimits']
            rl['claude']['updatedAt'] = int((now - 5) * 1000)
            rl['claude']['weekly']['resetsAt'] = int((now + 5 * 86400) * 1000)
            rl['claude']['fableWeekly']['resetsAt'] = int((now + 5 * 86400) * 1000)
            rl['codex']['updatedAt'] = int((now - 5) * 1000)
            rl['codex']['weekly']['resetsAt'] = int((now + 5 * 86400) * 1000)
            if include_agy:
                rl['antigravity']['updatedAt'] = int((now - agy_age_s) * 1000)
                rl['antigravity']['weekly']['resetsAt'] = int((now + 5 * 86400) * 1000)
                rl['antigravity']['session']['resetsAt'] = int((now + 3 * 3600) * 1000)
                for b in rl['antigravity']['buckets']:
                    b['resetsAt'] = int((now + (5 * 86400 if b['windowMinutes'] == 10080 else 3 * 3600)) * 1000)
            else:
                rl.pop('antigravity', None)
            return raw

        # 1. Fresh Orca reading wins over agy usage; agy_runner is never called.
        agy_calls = 0

        def count_agy():
            nonlocal agy_calls
            agy_calls += 1
            return self._agy_usage_fixture()

        fresh = oq.fetch_rate_limits(now=now, runner=lambda: orca_payload(include_agy=True), agy_runner=count_agy)
        self.assertEqual(agy_calls, 0)
        self.assertEqual(fresh['providers']['antigravity']['source'], 'orca')
        self.assertEqual(fresh['pools']['agy-gemini']['source'], 'orca')
        self.assertEqual(fresh['pools']['agy-gemini']['weekly']['used_percent'], 24.0)

        # 2. Missing Orca antigravity falls back to agy usage and persists source across cache + staleness.
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            snap = oq.read_quota(
                now=now, state_dir=state_dir, force_refresh=True,
                runner=lambda: orca_payload(include_agy=False),
                agy_runner=count_agy,
            )
            self.assertEqual(agy_calls, 1)
            self.assertEqual(snap['state'], 'ok')
            self.assertEqual(snap['providers']['antigravity']['source'], 'agy-usage')
            self.assertEqual(snap['pools']['agy-gemini']['source'], 'agy-usage')
            self.assertEqual(snap['pools']['agy-gemini']['weekly']['used_percent'], 32.0)
            self.assertEqual(snap['pools']['agy-claude']['weekly']['remaining_percent'], 0.0)
            self.assertIsNone(snap['pools']['agy-claude']['session'])

            cached_fresh = oq.read_cached_quota(now=now + 30.0, state_dir=state_dir)
            self.assertIsNotNone(cached_fresh)
            self.assertEqual(cached_fresh['providers']['antigravity']['source'], 'agy-usage')
            self.assertEqual(cached_fresh['pools']['agy-gemini']['source'], 'agy-usage')
            self.assertTrue(cached_fresh['pools']['agy-gemini']['available'])

            cached_stale = oq.read_cached_quota(now=now + oq.FRESH_WINDOW_S + 10.0, state_dir=state_dir)
            self.assertIsNotNone(cached_stale)
            self.assertEqual(cached_stale['providers']['antigravity']['source'], 'agy-usage')
            self.assertTrue(cached_stale['providers']['antigravity']['stale'])
            self.assertEqual(cached_stale['pools']['agy-gemini']['state'], 'stale')
            self.assertFalse(cached_stale['pools']['agy-gemini']['available'])

            # 3. Stale Orca antigravity also falls back to agy usage.
            stale_fallback = oq.fetch_rate_limits(
                now=now, runner=lambda: orca_payload(include_agy=True, agy_age_s=900.0), agy_runner=count_agy,
            )
            self.assertEqual(agy_calls, 2)
            self.assertEqual(stale_fallback['providers']['antigravity']['source'], 'agy-usage')
            self.assertTrue(stale_fallback['pools']['agy-gemini']['available'])

            # 4. Failed / timed-out / unparseable agy fallback leaves Orca missing/stale unchanged.
            for failing in (
                lambda: (_ for _ in ()).throw(TimeoutError('boom')),
                lambda: {'ok': False, 'code': 'timeout'},
                lambda: {'command': {'data': {'groups': []}}},
            ):
                missing_kept = oq.fetch_rate_limits(
                    now=now, runner=lambda: orca_payload(include_agy=False), agy_runner=failing,
                )
                self.assertEqual(missing_kept['providers']['antigravity']['state'], 'missing')
                self.assertFalse(missing_kept['pools']['agy-gemini']['available'])
                stale_kept = oq.fetch_rate_limits(
                    now=now, runner=lambda: orca_payload(include_agy=True, agy_age_s=900.0), agy_runner=failing,
                )
                self.assertEqual(stale_kept['providers']['antigravity']['state'], 'stale')
                self.assertFalse(stale_kept['pools']['agy-gemini']['available'])

            # 5. Hourly history records native agy-usage samples and computes daily deltas for both pools.
            t0 = dt.datetime(2026, 12, 3, 2, 0, tzinfo=dt.timezone.utc).timestamp()
            t1 = t0 + 3600.0
            hist_dir = pathlib.Path(tmp) / 'hist'
            oq.read_quota(
                now=t0, state_dir=hist_dir, force_refresh=True,
                runner=lambda: orca_payload(include_agy=False),
                agy_runner=lambda: self._agy_usage_fixture(gem_weekly=0.70, cld_weekly=0.20),
            )
            snap_t1 = oq.read_quota(
                now=t1, state_dir=hist_dir, force_refresh=True,
                runner=lambda: orca_payload(include_agy=False),
                agy_runner=lambda: self._agy_usage_fixture(gem_weekly=0.64, cld_weekly=0.10),
            )
            daily = oq.read_daily_usage(now=t1, state_dir=hist_dir)
            self.assertTrue(daily['available'])
            usage = proj.workboard_usage(snap_t1, daily, t1, paused_agents=[], soft_drained_agents=[])
            self.assertEqual(len(usage['per_day']), 1)
            self.assertEqual(usage['per_day'][0]['agy_gemini_percent'], 6.0)
            self.assertEqual(usage['per_day'][0]['agy_claude_percent'], 10.0)
            agy_view = next(p for p in usage['providers'] if p['provider'] == 'antigravity')
            self.assertEqual(agy_view['source'], 'agy-usage')
            self.assertEqual(agy_view['pools']['agy-gemini']['source'], 'agy-usage')
            self.assertEqual(agy_view['pools']['agy-claude']['source'], 'agy-usage')

    def test_agy_fallback_shares_one_monotonic_timeout_budget_and_lock_wait(self):
        """#752 a2.2: Orca + agy share one bounded monotonic deadline, respecting Native 60s cap and read_quota lock wait."""
        import datetime as dt
        import om_orca_quota as oq

        now = dt.datetime(2026, 12, 3, 3, 45, tzinfo=dt.timezone.utc).timestamp()

        def orca_missing_agy(ts: float) -> dict:
            raw = self._fixture()
            rl = raw['result']['rateLimits']
            rl['claude']['updatedAt'] = int((ts - 5) * 1000)
            rl['claude']['weekly']['resetsAt'] = int((ts + 5 * 86400) * 1000)
            rl['claude']['fableWeekly']['resetsAt'] = int((ts + 5 * 86400) * 1000)
            rl['codex']['updatedAt'] = int((ts - 5) * 1000)
            rl['codex']['weekly']['resetsAt'] = int((ts + 5 * 86400) * 1000)
            rl.pop('antigravity', None)
            return raw

        mono = [1000.0]

        class FakeNative:
            def __init__(self, orca_cost_s: float, *, enforce_agy_cap: bool = True):
                self.orca_cost_s = orca_cost_s
                self.enforce_agy_cap = enforce_agy_cap
                self.orca_timeouts = []
                self.agy_timeouts = []

            def orca(self, *args, timeout=20.0, bounded_read=False):
                self.orca_timeouts.append(timeout)
                mono[0] += self.orca_cost_s
                return orca_missing_agy(now)

            def agy_usage(self, *, timeout=20.0):
                self.agy_timeouts.append(timeout)
                if self.enforce_agy_cap and not (0.001 <= timeout <= 60.0):
                    raise ValueError('agy_usage timeout out of bounds')
                return OrcaQuotaReaderTests._agy_usage_fixture()

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            lock_waits = []
            real_lock = oq.c.lock

            def spy_lock(path, timeout=None, **kwargs):
                lock_waits.append(timeout)
                return real_lock(path, timeout=timeout, **kwargs)

            with (patch.object(oq.time, 'monotonic', side_effect=lambda: mono[0]),
                  patch.object(oq.c, 'lock', side_effect=spy_lock)):
                # 1. Partial budget: 12s Orca read inside 20s timeout leaves 8s for agy, staying inside 25s lock wait.
                native_partial = FakeNative(orca_cost_s=12.0)
                snap = oq.read_quota(
                    now=now, state_dir=state_dir, force_refresh=True,
                    timeout=20.0, native=native_partial,
                )
                self.assertEqual(lock_waits[-1], 20.0 + oq.CACHE_WRITE_GRACE_S)
                self.assertEqual(native_partial.orca_timeouts, [20.0])
                self.assertEqual(len(native_partial.agy_timeouts), 1)
                self.assertAlmostEqual(native_partial.agy_timeouts[0], 8.0, places=6)
                self.assertLessEqual(12.0 + native_partial.agy_timeouts[0], 20.0)
                self.assertEqual(snap['providers']['antigravity']['source'], 'agy-usage')
                self.assertTrue(snap['pools']['agy-gemini']['available'])

                # 2. Exhausted budget: 20s Orca read inside 20s timeout skips agy fallback and preserves fail-closed missing.
                native_exhausted = FakeNative(orca_cost_s=20.0)
                snap_exhausted = oq.read_quota(
                    now=now + 120.0, state_dir=state_dir, force_refresh=True,
                    timeout=20.0, native=native_exhausted,
                )
                self.assertEqual(native_exhausted.agy_timeouts, [])
                self.assertEqual(snap_exhausted['providers']['antigravity']['state'], 'missing')
                self.assertFalse(snap_exhausted['pools']['agy-gemini']['available'])

                # 3. Large caller timeout (>60s): remaining 80s is capped at Native.agy_usage's 60s max.
                native_large = FakeNative(orca_cost_s=10.0)
                snap_large = oq.fetch_rate_limits(
                    now=now + 240.0, timeout=90.0, native=native_large,
                )
                self.assertEqual(native_large.orca_timeouts, [90.0])
                self.assertEqual(native_large.agy_timeouts, [60.0])
                self.assertEqual(snap_large['providers']['antigravity']['source'], 'agy-usage')
                self.assertTrue(snap_large['pools']['agy-gemini']['available'])

    def test_agy_per_pool_fallback_partial_orca_and_mixed_staleness(self):
        """#752 follow-up: per-pool native fallback for Gemini-only/Claude-only Orca snapshots and mixed staleness."""
        import datetime as dt
        from om_work import projection as proj
        import om_orca_quota as oq

        now = dt.datetime(2026, 12, 3, 3, 45, tzinfo=dt.timezone.utc).timestamp()

        def orca_partial(*, keep_groups, agy_age_s=400.0, agy_status='ok'):
            raw = self._fixture()
            rl = raw['result']['rateLimits']
            rl['claude']['updatedAt'] = int((now - 5) * 1000)
            rl['claude']['weekly']['resetsAt'] = int((now + 5 * 86400) * 1000)
            rl['claude']['fableWeekly']['resetsAt'] = int((now + 5 * 86400) * 1000)
            rl['codex']['updatedAt'] = int((now - 5) * 1000)
            rl['codex']['weekly']['resetsAt'] = int((now + 5 * 86400) * 1000)
            ag = rl['antigravity']
            ag['status'] = agy_status
            ag['updatedAt'] = int((now - agy_age_s) * 1000)
            ag['weekly']['resetsAt'] = int((now + 5 * 86400) * 1000)
            ag['session']['resetsAt'] = int((now + 3 * 3600) * 1000)
            ag['buckets'] = [
                dict(
                    b,
                    resetsAt=int((now + (5 * 86400 if b['windowMinutes'] == 10080 else 3 * 3600)) * 1000),
                )
                for b in ag['buckets']
                if b.get('group') in keep_groups
            ]
            return raw

        def native_claude_full(*, gem_weekly=0.50, cld_weekly=1.0, cld_5h=1.0, include_gemini=True):
            payload = self._agy_usage_fixture(
                gem_weekly=gem_weekly,
                cld_weekly=cld_weekly,
                gem_weekly_reset='2026-12-08T09:00:00Z',
                gem_5h_reset='2026-12-03T16:45:00Z',
                cld_weekly_reset='2026-12-08T09:00:00Z',
            )
            groups = payload['command']['data']['groups']
            groups[1]['buckets'][1] = {
                'window': '5h',
                'remaining_fraction': cld_5h,
                'reset_time': '2026-12-03T08:45:00Z',
            }
            if not include_gemini:
                payload['command']['data']['groups'] = [g for g in groups if g['name'] != 'Gemini Models']
            return payload

        agy_calls = 0

        def count_native(payload_fn):
            def _run():
                nonlocal agy_calls
                agy_calls += 1
                return payload_fn()
            return _run

        # 1. Gemini-only Orca snapshot (Orca 1.4.290): fresh Orca Gemini + native Claude (1.0/1.0), cache + mixed staleness.
        with tempfile.TemporaryDirectory() as tmp, patch.object(oq.time, 'monotonic', return_value=1000.0):
            state_dir = pathlib.Path(tmp)
            snap = oq.read_quota(
                now=now, state_dir=state_dir, force_refresh=True,
                runner=lambda: orca_partial(keep_groups={'Gemini Models'}, agy_age_s=400.0),
                agy_runner=count_native(native_claude_full),
            )
            self.assertEqual(agy_calls, 1)
            self.assertEqual(snap['state'], 'ok')
            self.assertEqual(snap['providers']['antigravity']['source'], 'orca')
            self.assertTrue(snap['providers']['antigravity']['available'])
            self.assertEqual(snap['pools']['agy-gemini']['source'], 'orca')
            self.assertTrue(snap['pools']['agy-gemini']['available'])
            self.assertEqual(snap['pools']['agy-gemini']['weekly']['used_percent'], 24.0)
            self.assertEqual(snap['pools']['agy-gemini']['updated_at'], now - 400.0)
            self.assertEqual(snap['pools']['agy-gemini']['fresh_until'], now - 400.0 + oq.FRESH_WINDOW_S)
            self.assertEqual(snap['pools']['agy-claude']['source'], 'agy-usage')
            self.assertTrue(snap['pools']['agy-claude']['available'])
            self.assertEqual(snap['pools']['agy-claude']['weekly']['remaining_percent'], 100.0)
            self.assertEqual(snap['pools']['agy-claude']['weekly']['used_percent'], 0.0)
            self.assertEqual(snap['pools']['agy-claude']['session']['remaining_percent'], 100.0)
            self.assertEqual(snap['pools']['agy-claude']['session']['used_percent'], 0.0)
            self.assertEqual(snap['pools']['agy-claude']['updated_at'], now)
            self.assertEqual(snap['pools']['agy-claude']['fresh_until'], now + oq.FRESH_WINDOW_S)

            daily = oq.read_daily_usage(now=now, state_dir=state_dir)
            usage = proj.workboard_usage(snap, daily, now, paused_agents=[], soft_drained_agents=[])
            agy_view = next(p for p in usage['providers'] if p['provider'] == 'antigravity')
            self.assertEqual(agy_view['source'], 'orca')
            self.assertEqual(agy_view['pools']['agy-gemini']['source'], 'orca')
            self.assertTrue(agy_view['pools']['agy-gemini']['available'])
            self.assertEqual(agy_view['pools']['agy-claude']['source'], 'agy-usage')
            self.assertTrue(agy_view['pools']['agy-claude']['available'])
            self.assertEqual(agy_view['pools']['agy-claude']['weekly']['used_percent'], 0.0)
            self.assertEqual(agy_view['pools']['agy-claude']['session']['used_percent'], 0.0)
            proj._refresh_usage_clock({'usage': usage}, now + 250.0)
            self.assertEqual(agy_view['pools']['agy-gemini']['state'], 'stale')
            self.assertTrue(agy_view['pools']['agy-claude']['available'])
            self.assertTrue(agy_view['available'])

            # Cached while both fresh: per-pool sources, timestamps, and values survive clock refresh.
            cached_both = oq.read_cached_quota(now=now + 30.0, state_dir=state_dir)
            self.assertIsNotNone(cached_both)
            self.assertEqual(cached_both['pools']['agy-gemini']['source'], 'orca')
            self.assertTrue(cached_both['pools']['agy-gemini']['available'])
            self.assertEqual(cached_both['pools']['agy-gemini']['weekly']['used_percent'], 24.0)
            self.assertEqual(cached_both['pools']['agy-gemini']['updated_at'], now - 400.0)
            self.assertEqual(cached_both['pools']['agy-gemini']['fresh_until'], now - 400.0 + oq.FRESH_WINDOW_S)
            self.assertEqual(cached_both['pools']['agy-claude']['source'], 'agy-usage')
            self.assertTrue(cached_both['pools']['agy-claude']['available'])
            self.assertEqual(cached_both['pools']['agy-claude']['weekly']['remaining_percent'], 100.0)
            self.assertEqual(cached_both['pools']['agy-claude']['updated_at'], now)
            self.assertEqual(cached_both['pools']['agy-claude']['fresh_until'], now + oq.FRESH_WINDOW_S)

            # Mixed staleness: Orca Gemini (age 650s) goes stale while native Claude (age 250s) stays fresh.
            cached_mixed = oq.read_cached_quota(now=now + 250.0, state_dir=state_dir)
            self.assertIsNotNone(cached_mixed)
            self.assertEqual(cached_mixed['pools']['agy-gemini']['source'], 'orca')
            self.assertEqual(cached_mixed['pools']['agy-gemini']['state'], 'stale')
            self.assertTrue(cached_mixed['pools']['agy-gemini']['stale'])
            self.assertFalse(cached_mixed['pools']['agy-gemini']['available'])
            self.assertEqual(cached_mixed['pools']['agy-claude']['source'], 'agy-usage')
            self.assertEqual(cached_mixed['pools']['agy-claude']['state'], 'ok')
            self.assertFalse(cached_mixed['pools']['agy-claude']['stale'])
            self.assertTrue(cached_mixed['pools']['agy-claude']['available'])
            self.assertTrue(cached_mixed['providers']['antigravity']['available'])

            # Both stale at +650s: provider and both pools are stale with preserved sources.
            cached_stale = oq.read_cached_quota(now=now + 650.0, state_dir=state_dir)
            self.assertIsNotNone(cached_stale)
            self.assertEqual(cached_stale['providers']['antigravity']['state'], 'stale')
            self.assertTrue(cached_stale['providers']['antigravity']['stale'])
            self.assertFalse(cached_stale['providers']['antigravity']['available'])
            self.assertEqual(cached_stale['pools']['agy-gemini']['source'], 'orca')
            self.assertEqual(cached_stale['pools']['agy-gemini']['state'], 'stale')
            self.assertEqual(cached_stale['pools']['agy-claude']['source'], 'agy-usage')
            self.assertEqual(cached_stale['pools']['agy-claude']['state'], 'stale')

        # 2. Reverse partial Orca (Claude-only): fills Gemini from native while preserving fresh Orca Claude.
        claude_only = oq.fetch_rate_limits(
            now=now,
            runner=lambda: orca_partial(keep_groups={'Claude and GPT models'}, agy_age_s=10.0),
            agy_runner=count_native(lambda: native_claude_full(gem_weekly=0.68)),
        )
        self.assertEqual(agy_calls, 2)
        self.assertEqual(claude_only['providers']['antigravity']['source'], 'orca')
        self.assertEqual(claude_only['pools']['agy-claude']['source'], 'orca')
        self.assertTrue(claude_only['pools']['agy-claude']['available'])
        self.assertEqual(claude_only['pools']['agy-claude']['weekly']['used_percent'], 100.0)
        self.assertEqual(claude_only['pools']['agy-gemini']['source'], 'agy-usage')
        self.assertTrue(claude_only['pools']['agy-gemini']['available'])
        self.assertEqual(claude_only['pools']['agy-gemini']['weekly']['used_percent'], 32.0)

        # 3. Stale Orca with partial native (Claude-only native): fills Claude, keeps stale Orca Gemini truthful.
        stale_partial = oq.fetch_rate_limits(
            now=now,
            runner=lambda: orca_partial(keep_groups={'Gemini Models', 'Claude and GPT models'}, agy_age_s=900.0),
            agy_runner=count_native(lambda: native_claude_full(include_gemini=False)),
        )
        self.assertEqual(agy_calls, 3)
        self.assertEqual(stale_partial['providers']['antigravity']['source'], 'agy-usage')
        self.assertTrue(stale_partial['providers']['antigravity']['available'])
        self.assertEqual(stale_partial['pools']['agy-claude']['source'], 'agy-usage')
        self.assertTrue(stale_partial['pools']['agy-claude']['available'])
        self.assertEqual(stale_partial['pools']['agy-gemini']['source'], 'orca')
        self.assertEqual(stale_partial['pools']['agy-gemini']['state'], 'stale')
        self.assertTrue(stale_partial['pools']['agy-gemini']['stale'])
        self.assertFalse(stale_partial['pools']['agy-gemini']['available'])

        # 4. Failing native leaves Gemini-only Orca intact; Orca provider error skips native fallback entirely.
        failed_fill = oq.fetch_rate_limits(
            now=now,
            runner=lambda: orca_partial(keep_groups={'Gemini Models'}, agy_age_s=10.0),
            agy_runner=count_native(lambda: {'ok': False, 'code': 'timeout'}),
        )
        self.assertEqual(agy_calls, 4)
        self.assertTrue(failed_fill['pools']['agy-gemini']['available'])
        self.assertEqual(failed_fill['pools']['agy-gemini']['source'], 'orca')
        self.assertEqual(failed_fill['pools']['agy-claude']['state'], 'missing')
        self.assertEqual(failed_fill['pools']['agy-claude']['code'], 'window_missing')
        self.assertEqual(failed_fill['pools']['agy-claude']['source'], 'orca')

        errored = oq.fetch_rate_limits(
            now=now,
            runner=lambda: orca_partial(keep_groups={'Gemini Models'}, agy_age_s=10.0, agy_status='error'),
            agy_runner=count_native(native_claude_full),
        )
        self.assertEqual(agy_calls, 4)
        self.assertEqual(errored['providers']['antigravity']['state'], 'error')
        self.assertEqual(errored['pools']['agy-claude']['state'], 'error')

        # 5. Full 32-bucket Orca payload never truncates appended native pool fallback.
        def orca_32_gemini():
            raw = orca_partial(keep_groups={'Gemini Models'}, agy_age_s=10.0)
            ag = raw['result']['rateLimits']['antigravity']
            filler = [
                {'group': f'Other Model {i}', 'usedPercent': 10, 'windowMinutes': 60,
                 'resetsAt': int((now + 3600) * 1000)}
                for i in range(30)
            ]
            ag['buckets'] = filler + ag['buckets']
            return raw

        capped = oq.fetch_rate_limits(now=now, runner=orca_32_gemini, agy_runner=count_native(native_claude_full))
        self.assertEqual(agy_calls, 5)
        self.assertEqual(capped['pools']['agy-gemini']['source'], 'orca')
        self.assertTrue(capped['pools']['agy-gemini']['available'])
        self.assertEqual(capped['pools']['agy-claude']['source'], 'agy-usage')
        self.assertTrue(capped['pools']['agy-claude']['available'])
        self.assertEqual(capped['pools']['agy-claude']['weekly']['remaining_percent'], 100.0)

    def test_agy_usage_unix_epoch_placeholder_resets_cache_roundtrip_and_safeguards(self):
        """#798 item 1: Unix-epoch reset placeholders in native agy usage yield valid fresh readings with unknown reset, survive cache round trips (full and per-pool), and keep expired/invalid/Orca safeguards intact."""
        import datetime as dt
        import om_orca_quota as oq

        now = dt.datetime(2026, 12, 4, 1, 0, tzinfo=dt.timezone.utc).timestamp()

        # 1. Parser accepts Unix-epoch placeholder reset_time variants (Z, .000Z, +00:00, +08:00) for weekly & 5h on both pools.
        payload = {
            'command': {
                'data': {
                    'groups': [
                        {
                            'name': 'Gemini Models',
                            'buckets': [
                                {'window': 'weekly', 'remaining_fraction': 0.72, 'reset_time': '1970-01-01T00:00:00.000Z'},
                                {'window': '5h', 'remaining_fraction': 0.90, 'reset_time': '1970-01-01T08:00:00+08:00'},
                            ],
                        },
                        {
                            'name': 'Claude and GPT models',
                            'buckets': [
                                {'window': 'weekly', 'remaining_fraction': 0.0, 'reset_time': '1970-01-01T00:00:00Z'},
                                {'window': '5h', 'remaining_fraction': 0.0, 'reset_time': '1970-01-01T00:00:00+00:00'},
                            ],
                        },
                    ],
                },
            },
        }
        parsed = oq.parse_agy_usage(payload, now=now)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed['source'], 'agy-usage')
        self.assertEqual(parsed['state'], 'ok')
        self.assertTrue(parsed['available'])
        self.assertFalse(parsed['stale'])
        self.assertEqual(parsed['updated_at'], now)
        self.assertEqual(parsed['fresh_until'], now + oq.FRESH_WINDOW_S)

        for pool_id, exp_w_used, exp_w_rem, exp_s_used in (
            ('agy-gemini', 28.0, 72.0, 10.0),
            ('agy-claude', 100.0, 0.0, 100.0),
        ):
            grp = parsed['groups'][pool_id]
            self.assertEqual(grp['weekly']['used_percent'], exp_w_used)
            self.assertEqual(grp['weekly']['remaining_percent'], exp_w_rem)
            self.assertIsNone(grp['weekly']['resets_at'])
            self.assertFalse(grp['weekly']['expired'])
            self.assertEqual(grp['session']['used_percent'], exp_s_used)
            self.assertIsNone(grp['session']['resets_at'])
            self.assertFalse(grp['session']['expired'])

        # 2. Safeguards: real expired timestamp stays expired; naive/non-epoch/invalid/missing reset_time stays rejected.
        expired_payload = {
            'command': {'data': {'groups': [{'name': 'Claude and GPT models', 'buckets': [
                {'window': 'weekly', 'remaining_fraction': 0.0, 'reset_time': '2026-12-03T00:00:00Z'},
            ]}]}}
        }
        parsed_exp = oq.parse_agy_usage(expired_payload, now=now)
        self.assertIsNotNone(parsed_exp)
        self.assertEqual(parsed_exp['state'], 'expired')
        self.assertEqual(parsed_exp['code'], 'window_expired')
        self.assertFalse(parsed_exp['available'])
        self.assertTrue(parsed_exp['groups']['agy-claude']['weekly']['expired'])

        for bad_reset in (
            '1970-01-01T00:00:00',       # naive epoch
            '1970-01-02T00:00:00Z',      # non-epoch out-of-range
            '1969-12-31T23:59:59Z',      # negative epoch
            '1999-01-01T00:00:00Z',      # out-of-range old
            'not-a-timestamp',
            '',
            None,
            0,
        ):
            bad_payload = {
                'command': {'data': {'groups': [{'name': 'Claude and GPT models', 'buckets': [
                    {'window': 'weekly', 'remaining_fraction': 0.0, 'reset_time': bad_reset},
                ]}]}}
            }
            self.assertIsNone(oq.parse_agy_usage(bad_payload, now=now), f'must reject reset_time={bad_reset!r}')

        # Orca-sourced antigravity still rejects resetsAt: None (only native agy-usage allows unknown reset),
        # even if live Orca payload claims source='agy-usage'.
        import om_quota_handoff as qh
        orca_null_reset = self._fixture()
        rl_null = orca_null_reset['result']['rateLimits']
        rl_null['claude']['updatedAt'] = int((now - 5) * 1000)
        rl_null['claude']['weekly']['resetsAt'] = int((now + 5 * 86400) * 1000)
        rl_null['codex']['updatedAt'] = int((now - 5) * 1000)
        rl_null['codex']['weekly']['resetsAt'] = int((now + 5 * 86400) * 1000)
        rl_null['antigravity']['updatedAt'] = int((now - 5) * 1000)
        rl_null['antigravity']['weekly']['resetsAt'] = None
        rl_null['antigravity']['session']['resetsAt'] = None
        for b in rl_null['antigravity']['buckets']:
            b['resetsAt'] = None
        parsed_orca_null = oq.parse_rate_limits(orca_null_reset, now=now)
        self.assertEqual(parsed_orca_null['providers']['antigravity']['source'], 'orca')
        self.assertEqual(parsed_orca_null['providers']['antigravity']['state'], 'missing')
        self.assertFalse(parsed_orca_null['pools']['agy-claude']['available'])
        self.assertFalse(parsed_orca_null['pools']['agy-gemini']['available'])

        rl_null['antigravity']['source'] = 'agy-usage'
        parsed_orca_spoof = oq.parse_rate_limits(orca_null_reset, now=now)
        self.assertEqual(parsed_orca_spoof['providers']['antigravity']['source'], 'orca')
        self.assertEqual(parsed_orca_spoof['providers']['antigravity']['state'], 'missing')
        self.assertFalse(parsed_orca_spoof['pools']['agy-claude']['available'])
        self.assertFalse(parsed_orca_spoof['pools']['agy-gemini']['available'])
        self.assertEqual(parsed_orca_spoof['pools']['agy-claude']['source'], 'orca')
        spoof_assessed = qh.assess_agy(parsed_orca_spoof, now=now)
        self.assertEqual(spoof_assessed['agy-claude']['stage'], 'unknown')
        self.assertEqual(spoof_assessed['agy-gemini']['stage'], 'unknown')

        # 3. Full fallback + per-pool fallback cache round trips, staleness aging, history safety, and corrupt cache rejection.
        def orca_base(*, keep_groups=None):
            raw = self._fixture()
            rl = raw['result']['rateLimits']
            rl['claude']['updatedAt'] = int((now - 5) * 1000)
            rl['claude']['weekly']['resetsAt'] = int((now + 5 * 86400) * 1000)
            rl['claude']['fableWeekly']['resetsAt'] = int((now + 5 * 86400) * 1000)
            rl['codex']['updatedAt'] = int((now - 5) * 1000)
            rl['codex']['weekly']['resetsAt'] = int((now + 5 * 86400) * 1000)
            if keep_groups is None:
                rl.pop('antigravity', None)
            else:
                ag = rl['antigravity']
                ag['updatedAt'] = int((now - 5) * 1000)
                ag['weekly']['resetsAt'] = int((now + 5 * 86400) * 1000)
                ag['session']['resetsAt'] = int((now + 3 * 3600) * 1000)
                ag['buckets'] = [
                    dict(b, resetsAt=int((now + (5 * 86400 if b['windowMinutes'] == 10080 else 3 * 3600)) * 1000))
                    for b in ag['buckets']
                    if b.get('group') in keep_groups
                ]
            return raw

        with tempfile.TemporaryDirectory() as tmp:
            full_dir = pathlib.Path(tmp) / 'full'
            snap = oq.read_quota(
                now=now, state_dir=full_dir, force_refresh=True,
                runner=lambda: orca_base(keep_groups=None),
                agy_runner=lambda: payload,
            )
            self.assertEqual(snap['state'], 'ok')
            self.assertEqual(snap['pools']['agy-claude']['state'], 'ok')
            self.assertTrue(snap['pools']['agy-claude']['available'])
            self.assertEqual(snap['pools']['agy-claude']['weekly']['used_percent'], 100.0)
            self.assertIsNone(snap['pools']['agy-claude']['weekly']['resets_at'])
            self.assertFalse(snap['pools']['agy-claude']['weekly']['expired'])
            self.assertTrue(snap['pools']['agy-gemini']['available'])
            self.assertIsNone(snap['pools']['agy-gemini']['weekly']['resets_at'])

            # Cache round trip preserves valid usage & unknown reset while fresh, then ages to stale.
            cached_fresh = oq.read_cached_quota(now=now + 30.0, state_dir=full_dir)
            self.assertIsNotNone(cached_fresh)
            self.assertEqual(cached_fresh['pools']['agy-claude']['state'], 'ok')
            self.assertTrue(cached_fresh['pools']['agy-claude']['available'])
            self.assertEqual(cached_fresh['pools']['agy-claude']['weekly']['used_percent'], 100.0)
            self.assertIsNone(cached_fresh['pools']['agy-claude']['weekly']['resets_at'])
            self.assertTrue(cached_fresh['pools']['agy-gemini']['available'])

            cached_stale = oq.read_cached_quota(now=now + oq.FRESH_WINDOW_S + 10.0, state_dir=full_dir)
            self.assertIsNotNone(cached_stale)
            self.assertEqual(cached_stale['pools']['agy-claude']['state'], 'stale')
            self.assertFalse(cached_stale['pools']['agy-claude']['available'])
            self.assertTrue(cached_stale['pools']['agy-claude']['stale'])

            # History omits unknown-reset pools without breaking real-reset pools (claude-max, codex).
            daily = oq.read_daily_usage(now=now, state_dir=full_dir)
            self.assertTrue(daily['available'])
            self.assertIn('claude-max', daily['days'][0]['pools'])
            self.assertNotIn('agy-claude', daily['days'][0]['pools'])

            # Per-pool fallback (Orca Gemini + native agy-claude with epoch placeholder) survives cache round trip.
            partial_dir = pathlib.Path(tmp) / 'partial'
            snap_partial = oq.read_quota(
                now=now, state_dir=partial_dir, force_refresh=True,
                runner=lambda: orca_base(keep_groups={'Gemini Models'}),
                agy_runner=lambda: payload,
            )
            self.assertEqual(snap_partial['pools']['agy-gemini']['source'], 'orca')
            self.assertTrue(snap_partial['pools']['agy-gemini']['available'])
            self.assertEqual(snap_partial['pools']['agy-claude']['source'], 'agy-usage')
            self.assertTrue(snap_partial['pools']['agy-claude']['available'])
            self.assertEqual(snap_partial['pools']['agy-claude']['weekly']['used_percent'], 100.0)
            self.assertIsNone(snap_partial['pools']['agy-claude']['weekly']['resets_at'])

            cached_partial = oq.read_cached_quota(now=now + 30.0, state_dir=partial_dir)
            self.assertIsNotNone(cached_partial)
            self.assertEqual(cached_partial['pools']['agy-gemini']['source'], 'orca')
            self.assertTrue(cached_partial['pools']['agy-gemini']['available'])
            self.assertEqual(cached_partial['pools']['agy-claude']['source'], 'agy-usage')
            self.assertTrue(cached_partial['pools']['agy-claude']['available'])
            self.assertEqual(cached_partial['pools']['agy-claude']['weekly']['used_percent'], 100.0)
            self.assertIsNone(cached_partial['pools']['agy-claude']['weekly']['resets_at'])

            # Mixed snapshot with stale Orca base + native fallback for agy-claude only preserves both provenances across cache.
            stale_orca_dir = pathlib.Path(tmp) / 'stale_orca_mixed'
            def orca_stale_agy():
                raw = orca_base(keep_groups={'Gemini Models', 'Claude and GPT models'})
                raw['result']['rateLimits']['antigravity']['updatedAt'] = int((now - oq.FRESH_WINDOW_S - 30) * 1000)
                return raw
            claude_only_payload = {
                'command': {'data': {'groups': [{'name': 'Claude and GPT models', 'buckets': [
                    {'window': 'weekly', 'remaining_fraction': 0.0, 'reset_time': '1970-01-01T00:00:00Z'},
                ]}]}}
            }
            snap_mixed = oq.read_quota(
                now=now, state_dir=stale_orca_dir, force_refresh=True,
                runner=orca_stale_agy, agy_runner=lambda: claude_only_payload,
            )
            self.assertEqual(snap_mixed['pools']['agy-gemini']['source'], 'orca')
            self.assertEqual(snap_mixed['pools']['agy-gemini']['state'], 'stale')
            self.assertEqual(snap_mixed['pools']['agy-claude']['source'], 'agy-usage')
            self.assertTrue(snap_mixed['pools']['agy-claude']['available'])
            cached_mixed = oq.read_cached_quota(now=now + 30.0, state_dir=stale_orca_dir)
            self.assertIsNotNone(cached_mixed)
            self.assertEqual(cached_mixed['pools']['agy-gemini']['source'], 'orca')
            self.assertEqual(cached_mixed['pools']['agy-gemini']['state'], 'stale')
            self.assertFalse(cached_mixed['pools']['agy-gemini']['available'])
            self.assertEqual(cached_mixed['pools']['agy-claude']['source'], 'agy-usage')
            self.assertTrue(cached_mixed['pools']['agy-claude']['available'])
            self.assertIsNone(cached_mixed['pools']['agy-claude']['weekly']['resets_at'])

            # Corrupt resets_at in cache (non-None invalid value) and missing resets_at key are both rejected,
            # never coerced to explicit unknown reset so malformed cache cannot drive a hold.
            cache_path = full_dir / oq.CACHE_NAME
            original_cache_text = cache_path.read_text()

            missing_key_doc = json.loads(original_cache_text)
            for b in missing_key_doc['snapshot']['providers']['antigravity']['buckets']:
                b.pop('resets_at', None)
            cache_path.write_text(json.dumps(missing_key_doc))
            cached_missing_key = oq.read_cached_quota(now=now + 30.0, state_dir=full_dir)
            self.assertIsNotNone(cached_missing_key)
            self.assertEqual(cached_missing_key['providers']['antigravity']['state'], 'missing')
            self.assertFalse(cached_missing_key['pools']['agy-claude']['available'])
            self.assertFalse(cached_missing_key['pools']['agy-gemini']['available'])
            missing_assessed = qh.assess_agy(cached_missing_key, now=now + 30.0)
            self.assertEqual(missing_assessed['agy-claude']['stage'], 'unknown')
            self.assertEqual(missing_assessed['agy-gemini']['stage'], 'unknown')

            partial_cache_path = partial_dir / oq.CACHE_NAME
            partial_missing_doc = json.loads(partial_cache_path.read_text())
            for b in partial_missing_doc['snapshot']['providers']['antigravity']['native_fallback']['provider']['buckets']:
                b.pop('resets_at', None)
            partial_cache_path.write_text(json.dumps(partial_missing_doc))
            cached_partial_missing = oq.read_cached_quota(now=now + 30.0, state_dir=partial_dir)
            self.assertIsNotNone(cached_partial_missing)
            self.assertTrue(cached_partial_missing['pools']['agy-gemini']['available'])
            self.assertFalse(cached_partial_missing['pools']['agy-claude']['available'])
            self.assertEqual(qh.assess_agy(cached_partial_missing, now=now + 30.0)['agy-claude']['stage'], 'unknown')

            corrupt_doc = json.loads(original_cache_text)
            for b in corrupt_doc['snapshot']['providers']['antigravity']['buckets']:
                b['resets_at'] = 'corrupt-reset'
            cache_path.write_text(json.dumps(corrupt_doc))
            cached_corrupt = oq.read_cached_quota(now=now + 30.0, state_dir=full_dir)
            self.assertIsNotNone(cached_corrupt)
            self.assertEqual(cached_corrupt['providers']['antigravity']['state'], 'missing')
            self.assertFalse(cached_corrupt['pools']['agy-claude']['available'])
            self.assertFalse(cached_corrupt['pools']['agy-gemini']['available'])

    def test_agy_post_reset_missing_bucket_reports_full_window_not_started(self):
        import om_orca_quota as oq
        import om_quota_handoff as qh
        from om_work import projection as proj

        t_before = 1_797_600_000.0
        t_reset = t_before + 1800.0
        t_after = t_reset + 1800.0
        gem_reset = t_after + 5 * 86400.0

        def orca_with_buckets(ts: float, buckets: list[dict], *, status: str = 'ok') -> dict:
            return {
                'ok': True,
                'result': {
                    'rateLimits': {
                        'claude': {
                            'status': 'ok',
                            'updatedAt': ts * 1000,
                            'weekly': {'usedPercent': 20, 'windowMinutes': 10080, 'resetsAt': (ts + 86400) * 1000},
                        },
                        'codex': {
                            'status': 'ok',
                            'updatedAt': ts * 1000,
                            'weekly': {'usedPercent': 10, 'windowMinutes': 10080, 'resetsAt': (ts + 86400) * 1000},
                        },
                        'antigravity': {
                            'status': status,
                            'updatedAt': ts * 1000,
                            'buckets': buckets,
                        },
                    },
                },
            }

        gem_bucket = {'group': 'Gemini Models', 'usedPercent': 25, 'windowMinutes': 10080, 'resetsAt': gem_reset * 1000}
        claude_empty_bucket = {'group': 'Claude and GPT models', 'usedPercent': 100, 'windowMinutes': 10080, 'resetsAt': t_reset * 1000}
        agy_gemini_only = {
            'ok': True,
            'command': {
                'data': {
                    'groups': [{
                        'name': 'Gemini Models',
                        'buckets': [{
                            'window': 'weekly',
                            'remaining_fraction': 0.75,
                            'reset_time': '2026-12-25T14:00:00Z',
                        }],
                    }],
                },
            },
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            # 1. Fail closed when no history exists yet.
            no_hist = oq.read_quota(
                now=t_after, state_dir=root, force_refresh=True,
                runner=lambda: orca_with_buckets(t_after, [gem_bucket]),
                agy_runner=lambda: agy_gemini_only,
            )
            self.assertEqual(no_hist['pools']['agy-claude']['state'], 'missing')
            self.assertEqual(no_hist['pools']['agy-claude']['code'], 'window_missing')
            self.assertFalse(no_hist['pools']['agy-claude']['available'])

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            # 2. Record agy-claude in history at 100% used before its reset.
            before_snap = oq.read_quota(
                now=t_before, state_dir=root, force_refresh=True,
                runner=lambda: orca_with_buckets(t_before, [gem_bucket, claude_empty_bucket]),
                agy_runner=lambda: agy_gemini_only,
            )
            self.assertEqual(before_snap['pools']['agy-claude']['weekly']['used_percent'], 100.0)

            # 3. Before resets_at passes, a missing bucket must still fail closed.
            t_still_before = t_before + 300.0
            still_before = oq.read_quota(
                now=t_still_before, state_dir=root, force_refresh=True,
                runner=lambda: orca_with_buckets(t_still_before, [gem_bucket]),
                agy_runner=lambda: agy_gemini_only,
            )
            self.assertEqual(still_before['pools']['agy-claude']['state'], 'missing')
            self.assertEqual(still_before['pools']['agy-claude']['code'], 'window_missing')
            self.assertFalse(still_before['pools']['agy-claude']['available'])

            # 4. After resets_at passes, fresh ok Antigravity with no agy-claude bucket -> ok, full, window_not_started.
            after_snap = oq.read_quota(
                now=t_after, state_dir=root, force_refresh=True,
                runner=lambda: orca_with_buckets(t_after, [gem_bucket]),
                agy_runner=lambda: agy_gemini_only,
            )
            cld = after_snap['pools']['agy-claude']
            self.assertEqual(cld['state'], 'ok')
            self.assertTrue(cld['available'])
            self.assertFalse(cld['stale'])
            self.assertEqual(cld['code'], 'window_not_started')
            self.assertEqual(cld['group'], 'Claude and GPT models')
            self.assertEqual(cld['weekly']['used_percent'], 0.0)
            self.assertEqual(cld['weekly']['remaining_percent'], 100.0)
            self.assertIsNone(cld['weekly']['resets_at'])
            self.assertFalse(cld['weekly']['expired'])
            self.assertTrue(cld['weekly']['window_not_started'])
            self.assertEqual(after_snap['pools']['agy-gemini']['weekly']['used_percent'], 25.0)
            self.assertIsNone(after_snap['pools']['agy-gemini']['code'])

            # 5. Cache round-trip preserves window_not_started while fresh, and goes stale after FRESH_WINDOW_S.
            cached_fresh = oq.read_cached_quota(now=t_after + 30.0, state_dir=root)
            self.assertIsNotNone(cached_fresh)
            self.assertEqual(cached_fresh['pools']['agy-claude']['state'], 'ok')
            self.assertTrue(cached_fresh['pools']['agy-claude']['available'])
            self.assertEqual(cached_fresh['pools']['agy-claude']['code'], 'window_not_started')
            self.assertEqual(cached_fresh['pools']['agy-claude']['weekly']['remaining_percent'], 100.0)

            cached_stale = oq.read_cached_quota(now=t_after + oq.FRESH_WINDOW_S + 10.0, state_dir=root)
            self.assertIsNotNone(cached_stale)
            self.assertEqual(cached_stale['pools']['agy-claude']['state'], 'stale')
            self.assertFalse(cached_stale['pools']['agy-claude']['available'])

            # 6. Direct fetch_rate_limits with state_dir also applies post-reset full detection.
            direct = oq.fetch_rate_limits(
                now=t_after, state_dir=root,
                runner=lambda: orca_with_buckets(t_after, [gem_bucket]),
                agy_runner=lambda: agy_gemini_only,
            )
            self.assertEqual(direct['pools']['agy-claude']['state'], 'ok')
            self.assertEqual(direct['pools']['agy-claude']['code'], 'window_not_started')
            self.assertEqual(direct['pools']['agy-claude']['weekly']['remaining_percent'], 100.0)

            # 7. Antigravity error status must still fail closed even after reset.
            errored = oq.read_quota(
                now=t_after + 10.0, state_dir=root, force_refresh=True,
                runner=lambda: orca_with_buckets(t_after + 10.0, [], status='error'),
                agy_runner=lambda: None,
            )
            self.assertEqual(errored['pools']['agy-claude']['state'], 'error')
            self.assertFalse(errored['pools']['agy-claude']['available'])

            # 8. Both pools missing buckets when agy-claude reset passed -> antigravity provider is ok/available.
            empty_buckets = oq.read_quota(
                now=t_after + 20.0, state_dir=root, force_refresh=True,
                runner=lambda: orca_with_buckets(t_after + 20.0, []),
                agy_runner=lambda: None,
            )
            self.assertEqual(empty_buckets['providers']['antigravity']['state'], 'ok')
            self.assertTrue(empty_buckets['providers']['antigravity']['available'])
            self.assertEqual(empty_buckets['pools']['agy-claude']['state'], 'ok')
            self.assertEqual(empty_buckets['pools']['agy-claude']['code'], 'window_not_started')
            self.assertEqual(empty_buckets['pools']['agy-gemini']['state'], 'missing')
            self.assertFalse(empty_buckets['pools']['agy-gemini']['available'])

            # 9. om_quota_handoff treats window_not_started as healthy/routable (not unknown or empty).
            assessed = qh.assess_agy(after_snap, now=t_after + 5.0)
            self.assertEqual(assessed['agy-claude']['stage'], 'healthy')
            self.assertEqual(assessed['agy-claude']['remaining_percent'], 100.0)
            self.assertIsNone(assessed['agy-claude']['resets_at'])
            self.assertTrue(assessed['agy-claude']['window_not_started'])

            step = qh.assess_coordinator_step(
                {'agent': 'antigravity', 'model': 'claude-opus-5-5', 'effort': 'medium'},
                holds={'paused_agents': [], 'soft_drained_agents': []},
                quota_snapshot=after_snap,
                now=t_after + 5.0,
            )
            self.assertTrue(step['eligible'])
            self.assertEqual(step['reasons'], [])
            self.assertIsNone(qh.detect_coordinator_quota_exhaustion(
                'antigravity', quota_snapshot=after_snap, model='claude-opus-5-5', now=t_after + 5.0,
            ))

            # 10. om_quota_handoff upkeep unpauses an auto-paused agy-claude pool on window_not_started.
            records = {
                'paused_providers': {
                    'agy-claude': {
                        'pool': 'agy-claude',
                        'provider': 'antigravity',
                        'trigger': 'auto',
                        'owner': qh.AGY_HOLD_OWNER,
                        'stage': 'paused',
                        'window': 'weekly',
                        'reason': qh.AGY_PAUSE_REASON,
                        'resets_at': t_reset,
                        'source': 'orca',
                        'status': 'active',
                        'hold_verified': True,
                        'empty_only': True,
                        'hold': {
                            'agent': 'agy-claude',
                            'owner': qh.AGY_HOLD_OWNER,
                            'reason': qh.AGY_PAUSE_REASON,
                            'until': None,
                            'ttl': None,
                        },
                    },
                },
            }
            paused_state = {'paused': True}

            def fake_pod_config():
                base = {'status': 'ok', 'path': str(qh.POD_CONFIG_DEFAULT)}
                if paused_state['paused']:
                    return {
                        **base,
                        'paused_agents': ['agy-claude'],
                        'soft_drained_agents': [],
                        'paused_meta': {
                            'agy-claude': {
                                'agent': 'agy-claude',
                                'owner': qh.AGY_HOLD_OWNER,
                                'reason': qh.AGY_PAUSE_REASON,
                                'until': None,
                                'ttl': None,
                            },
                        },
                        'soft_drained_meta': {},
                    }
                return {
                    **base,
                    'paused_agents': [],
                    'soft_drained_agents': [],
                    'paused_meta': {},
                    'soft_drained_meta': {},
                }

            hold_calls = []

            def fake_hold_runner(action, pool, *, owner, reason=None, ttl=None):
                hold_calls.append((action, pool, owner))
                if action == 'unpause' and pool == 'agy-claude':
                    paused_state['paused'] = False
                return {'ok': True, 'rc': 0, 'stderr': ''}

            notices = []

            class _FakeAdmin:
                def notify(self, text):
                    notices.append(text)

            upkeep_res = qh.upkeep(
                _FakeAdmin(), records, None,
                agy_usage=after_snap,
                pod_config_reader=fake_pod_config,
                agy_hold_runner=fake_hold_runner,
                now=t_after + 5.0,
            )
            self.assertEqual(hold_calls, [('unpause', 'agy-claude', qh.AGY_HOLD_OWNER)])
            self.assertNotIn('agy-claude', records['paused_providers'])
            self.assertTrue(any(
                a.get('action') == 'unpause' and a.get('pool') == 'agy-claude' and a.get('verified')
                for a in upkeep_res.get('actions', [])
            ))

            # 11. Stale Orca + fresh agy-usage fallback (Gemini only) after reset -> agy-claude promoted via fallback.
            stale_orca_snap = oq.read_quota(
                now=t_after + 60.0, state_dir=root, force_refresh=True,
                runner=lambda: orca_with_buckets(t_before, [gem_bucket, claude_empty_bucket]),
                agy_runner=lambda: agy_gemini_only,
            )
            self.assertEqual(stale_orca_snap['pools']['agy-claude']['state'], 'ok')
            self.assertTrue(stale_orca_snap['pools']['agy-claude']['available'])
            self.assertEqual(stale_orca_snap['pools']['agy-claude']['code'], 'window_not_started')
            self.assertEqual(stale_orca_snap['pools']['agy-claude']['source'], 'agy-usage')
            self.assertEqual(stale_orca_snap['pools']['agy-claude']['weekly']['remaining_percent'], 100.0)
            stale_orca_cached = oq.read_cached_quota(now=t_after + 75.0, state_dir=root)
            self.assertIsNotNone(stale_orca_cached)
            self.assertEqual(stale_orca_cached['pools']['agy-claude']['state'], 'ok')
            self.assertEqual(stale_orca_cached['pools']['agy-claude']['code'], 'window_not_started')

            # 12. om_work.projection keeps window_not_started visible as 0% used / ok / available.
            usage = proj.workboard_usage(after_snap, None, t_after + 5.0, paused_agents=[], soft_drained_agents=[])
            agy_view = next(p for p in usage['providers'] if p['provider'] == 'antigravity')
            cld_view = agy_view['pools']['agy-claude']
            self.assertEqual(cld_view['state'], 'ok')
            self.assertTrue(cld_view['available'])
            self.assertEqual(cld_view['code'], 'window_not_started')
            self.assertEqual(cld_view['weekly'], {'used_percent': 0.0, 'resets_at': None, 'expired': False})

            # 13. Once agy-claude is used and a real bucket appears, it replaces window_not_started.
            real_bucket = {
                'group': 'Claude and GPT models',
                'usedPercent': 5,
                'windowMinutes': 10080,
                'resetsAt': (t_after + 7 * 86400.0) * 1000,
            }
            started_snap = oq.read_quota(
                now=t_after + 120.0, state_dir=root, force_refresh=True,
                runner=lambda: orca_with_buckets(t_after + 120.0, [gem_bucket, real_bucket]),
                agy_runner=lambda: agy_gemini_only,
            )
            self.assertEqual(started_snap['pools']['agy-claude']['state'], 'ok')
            self.assertIsNone(started_snap['pools']['agy-claude']['code'])
            self.assertEqual(started_snap['pools']['agy-claude']['weekly']['used_percent'], 5.0)
            self.assertEqual(started_snap['pools']['agy-claude']['weekly']['remaining_percent'], 95.0)

    def test_agy_post_reset_review_findings_malformed_mixed_fallback_and_history_token_race(self):
        import om_orca_quota as oq
        import om_quota_handoff as qh

        t_before = 1_797_600_000.0
        t_reset = t_before + 1800.0
        t_after = t_reset + 1800.0
        gem_reset = t_after + 5 * 86400.0

        def orca_with_buckets(ts: float, buckets: list[dict]) -> dict:
            return {
                'ok': True,
                'result': {
                    'rateLimits': {
                        'claude': {
                            'status': 'ok',
                            'updatedAt': ts * 1000,
                            'weekly': {'usedPercent': 20, 'windowMinutes': 10080, 'resetsAt': (ts + 86400) * 1000},
                        },
                        'codex': {
                            'status': 'ok',
                            'updatedAt': ts * 1000,
                            'weekly': {'usedPercent': 10, 'windowMinutes': 10080, 'resetsAt': (ts + 86400) * 1000},
                        },
                        'antigravity': {
                            'status': 'ok',
                            'updatedAt': ts * 1000,
                            'buckets': buckets,
                        },
                    },
                },
            }

        gem_bucket = {'group': 'Gemini Models', 'usedPercent': 25, 'windowMinutes': 10080, 'resetsAt': gem_reset * 1000}
        claude_empty_bucket = {'group': 'Claude and GPT models', 'usedPercent': 100, 'windowMinutes': 10080, 'resetsAt': t_reset * 1000}
        agy_gemini_only = {
            'ok': True,
            'command': {
                'data': {
                    'groups': [{
                        'name': 'Gemini Models',
                        'buckets': [{
                            'window': 'weekly',
                            'remaining_fraction': 0.75,
                            'reset_time': '2026-12-25T14:00:00Z',
                        }],
                    }],
                },
            },
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            # Seed history with agy-claude at 100% used resetting at t_reset.
            oq.read_quota(
                now=t_before, state_dir=root, force_refresh=True,
                runner=lambda: orca_with_buckets(t_before, [gem_bucket, claude_empty_bucket]),
                agy_runner=lambda: agy_gemini_only,
            )

            # a1.1: Malformed existing Claude bucket (100% used, invalid resetsAt) must NOT fail open as 100% full.
            malformed_claude = {
                'group': 'Claude and GPT models',
                'usedPercent': 100,
                'windowMinutes': 10080,
                'resetsAt': 'not-a-timestamp',
            }
            malformed_snap = oq.read_quota(
                now=t_after, state_dir=root, force_refresh=True,
                runner=lambda: orca_with_buckets(t_after, [gem_bucket, malformed_claude]),
                agy_runner=lambda: agy_gemini_only,
            )
            self.assertEqual(malformed_snap['pools']['agy-claude']['state'], 'missing')
            self.assertEqual(malformed_snap['pools']['agy-claude']['code'], 'window_missing')
            self.assertFalse(malformed_snap['pools']['agy-claude']['available'])
            self.assertEqual(qh.assess_agy(malformed_snap, now=t_after + 5.0)['agy-claude']['stage'], 'unknown')

            # Cached read of the malformed-bucket snapshot must also fail closed.
            malformed_cached = oq.read_cached_quota(now=t_after + 10.0, state_dir=root)
            self.assertIsNotNone(malformed_cached)
            self.assertEqual(malformed_cached['pools']['agy-claude']['state'], 'missing')
            self.assertFalse(malformed_cached['pools']['agy-claude']['available'])

            # a2.1 (case 1): Malformed Orca Claude + valid fallback Gemini (no Claude) must fail closed.
            malformed_orca_valid_fb = oq.fetch_rate_limits(
                now=t_after + 12.0, state_dir=root,
                runner=lambda: orca_with_buckets(t_after + 12.0, [malformed_claude]),
                agy_runner=lambda: agy_gemini_only,
            )
            self.assertEqual(malformed_orca_valid_fb['pools']['agy-gemini']['state'], 'ok')
            self.assertEqual(malformed_orca_valid_fb['pools']['agy-claude']['state'], 'missing')
            self.assertFalse(malformed_orca_valid_fb['pools']['agy-claude']['available'])

            # a2.1 (case 2): Empty Orca + valid fallback Gemini + malformed fallback Claude must fail closed.
            agy_gemini_and_bad_claude = {
                'ok': True,
                'command': {
                    'data': {
                        'groups': [
                            agy_gemini_only['command']['data']['groups'][0],
                            {
                                'name': 'Claude and GPT models',
                                'buckets': [{
                                    'window': 'weekly',
                                    'remaining_fraction': 0.0,
                                    'reset_time': 'not-a-timestamp',
                                }],
                            },
                        ],
                    },
                },
            }
            empty_orca_bad_fb_claude = oq.fetch_rate_limits(
                now=t_after + 14.0, state_dir=root,
                runner=lambda: orca_with_buckets(t_after + 14.0, []),
                agy_runner=lambda: agy_gemini_and_bad_claude,
            )
            self.assertEqual(empty_orca_bad_fb_claude['pools']['agy-gemini']['state'], 'ok')
            self.assertEqual(empty_orca_bad_fb_claude['pools']['agy-claude']['state'], 'missing')
            self.assertFalse(empty_orca_bad_fb_claude['pools']['agy-claude']['available'])

            # a2.2: Empty Orca + fallback containing ONLY malformed Claude (parse_agy_usage -> None) must fail closed.
            agy_only_bad_claude = {
                'ok': True,
                'command': {
                    'data': {
                        'groups': [{
                            'name': 'Claude and GPT models',
                            'buckets': [{
                                'window': 'weekly',
                                'remaining_fraction': 0.0,
                                'reset_time': 'not-a-timestamp',
                            }],
                        }],
                    },
                },
            }
            self.assertIsNone(oq.parse_agy_usage(agy_only_bad_claude, now=t_after + 16.0))
            only_bad_fb_snap = oq.read_quota(
                now=t_after + 16.0, state_dir=root, force_refresh=True,
                runner=lambda: orca_with_buckets(t_after + 16.0, []),
                agy_runner=lambda: agy_only_bad_claude,
            )
            self.assertEqual(only_bad_fb_snap['pools']['agy-claude']['state'], 'missing')
            self.assertFalse(only_bad_fb_snap['pools']['agy-claude']['available'])
            only_bad_fb_cached = oq.read_cached_quota(now=t_after + 18.0, state_dir=root)
            self.assertIsNotNone(only_bad_fb_cached)
            self.assertEqual(only_bad_fb_cached['pools']['agy-claude']['state'], 'missing')
            self.assertFalse(only_bad_fb_cached['pools']['agy-claude']['available'])

            # a1.2: Fresh Orca with empty buckets + agy-usage providing Gemini -> base_state promoted so Claude is ok/full.
            mixed_snap = oq.fetch_rate_limits(
                now=t_after + 20.0, state_dir=root,
                runner=lambda: orca_with_buckets(t_after + 20.0, []),
                agy_runner=lambda: agy_gemini_only,
            )
            self.assertEqual(mixed_snap['pools']['agy-gemini']['state'], 'ok')
            self.assertEqual(mixed_snap['pools']['agy-gemini']['source'], 'agy-usage')
            self.assertEqual(mixed_snap['pools']['agy-claude']['state'], 'ok')
            self.assertTrue(mixed_snap['pools']['agy-claude']['available'])
            self.assertEqual(mixed_snap['pools']['agy-claude']['code'], 'window_not_started')
            self.assertEqual(mixed_snap['pools']['agy-claude']['weekly']['remaining_percent'], 100.0)
            self.assertEqual(qh.assess_agy(mixed_snap, now=t_after + 25.0)['agy-claude']['stage'], 'healthy')

            # a1.3: Replacing history between cached quota read and daily usage read must mark observed_tokens changed.
            oq.read_quota(
                now=t_after + 30.0, state_dir=root, force_refresh=True,
                runner=lambda: orca_with_buckets(t_after + 30.0, [gem_bucket]),
                agy_runner=lambda: agy_gemini_only,
            )
            observed = {}
            cached = oq.read_cached_quota(now=t_after + 35.0, state_dir=root, observed_tokens=observed)
            self.assertIsNotNone(cached)
            self.assertIn(oq.HISTORY_NAME, observed)
            first_hist_token = observed[oq.HISTORY_NAME]
            # Simulate a writer replacing orca-quota-history.json before read_daily_usage runs.
            hist_path = root / oq.HISTORY_NAME
            hist_doc = json.loads(hist_path.read_text())
            hist_doc['updated_at'] = float(t_after + 36.0)
            tmp_hist = root / (oq.HISTORY_NAME + '.new')
            tmp_hist.write_text(json.dumps(hist_doc, sort_keys=True) + '\n')
            tmp_hist.replace(hist_path)
            oq.read_daily_usage(now=t_after + 37.0, state_dir=root, observed_tokens=observed, quota_snapshot=cached)
            self.assertNotEqual(observed[oq.HISTORY_NAME], oq.record_token(hist_path))
            self.assertEqual(observed[oq.HISTORY_NAME], f'{first_hist_token}:changed')

            # Live refresh with record_history=False must also record observed_tokens[HISTORY_NAME].
            observed_live = {}
            oq.read_quota(
                now=t_after + 40.0, state_dir=root, force_refresh=True, record_history=False,
                runner=lambda: orca_with_buckets(t_after + 40.0, [gem_bucket]),
                agy_runner=lambda: agy_gemini_only,
                observed_tokens=observed_live,
            )
            self.assertEqual(observed_live.get(oq.HISTORY_NAME), oq.record_token(hist_path))


class ObservePodLocalTests(unittest.TestCase):
    # Trimmed real `pod status --objective om-hot-rebuild-590-33 --local --json` reply (no secrets).
    RECORDED_LOCAL_REPLY = {
        'objective': 'om-hot-rebuild-590-33',
        'state': 'open',
        'source': 'Priority #590 item 33: make Workboard record-triggered projection rebuilds current',
        'target': 'main',
        'branch': 'orca/om-hot-rebuild-590-33',
        'run': 'run_cc573b498d2b',
        'pr': None,
        'note': 'Trimmed real --local fixture',
        'criteria': ['c1 open: hot rebuild uses committed slow observations without Git or gh'],
        'assignments': ['a1 implement accepted (integrated, succeeded): Unblock Workboard live rebuilds'],
        'assignment_records': [],
        'open_required_findings': [],
        'reviewer_notes': [],
        'candidate': '3a500ade9f4c tree f1139d42c6a7',
        'gate': ['the pull request and its checks, which were not read (run without --local)'],
        'events': [],
    }

    @staticmethod
    def _fixture(objective='om-hot-rebuild-590-33', run='run_cc573b498d2b',
                 branch='orca/om-hot-rebuild-590-33', *, start_operation='op-000000000033'):
        wt = f'/worktrees/os/{objective}'
        item = {
            'id': f'pod:os/{objective}',
            'project': 'os',
            'objective': objective,
            'run': run,
            'branch': branch,
            'worktree': wt,
        }
        if start_operation is not None:
            item['start_operation'] = start_operation
        pane = {
            'handle': f'term_{objective}',
            'incarnationId': f'inc-{objective}',
            'worktreePath': wt,
            'executionHostId': 'local',
            'tabId': f'tab-{objective}',
            'leafId': f'leaf-{objective}',
            'agentIdentity': 'codex',
            'connected': True,
            'lastOutputAt': 90000,
        }
        holder = (pane, 'rt-local', 1)
        inv = {
            'runtime': 'rt-local',
            'truncated': False,
            'totalCount': 1,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'worktrees': [{
                'path': wt,
                'hostId': 'local',
                'agents': [{
                    'paneKey': f"tab-{objective}:leaf-{objective}",
                    'agentType': 'codex',
                    'state': 'working',
                    'stateStartedAt': 95000,
                }],
            }],
        }
        return item, holder, inv

    def _source(self, holder, inv, call_fn):
        from om_admin_fam_pod import Native

        src = status.Sources(types.SimpleNamespace())
        src.native = Native('os')
        src.native.call = Mock(side_effect=call_fn)
        src.holder = Mock(return_value=holder)
        src.activity = Mock(return_value=inv)
        return src

    def test_observe_pod_uses_local_flag_and_accepts_recorded_real_reply(self):
        import om_core as c

        item, holder, inv = self._fixture()
        seen_calls = []

        def fake_call(argv, **kwargs):
            seen_calls.append((list(argv), dict(kwargs)))
            return 0, json.dumps(self.RECORDED_LOCAL_REPLY).encode('utf-8'), b''

        src = self._source(holder, inv, fake_call)
        with patch.object(status.time, 'time', return_value=110), \
             patch.object(status.time, 'monotonic', return_value=10.0):
            out = src.observe_pod(item, inv, 28.0)

        self.assertEqual(out['state'], 'working')
        self.assertEqual(out['holder'], holder)
        self.assertEqual(len(seen_calls), 1)
        argv, kwargs = seen_calls[0]
        self.assertEqual(
            argv,
            src.native.hb.pod_command('status', '--objective', item['objective'], '--local', '--json'),
        )
        self.assertEqual(argv[-5:], ['status', '--objective', item['objective'], '--local', '--json'])
        self.assertEqual(kwargs['cwd'], str(c.HOME / 'dev' / 'os'))
        self.assertTrue(kwargs['bounded_read'])
        self.assertEqual(kwargs['timeout'], 12)

        # Closed and dropped states from --local also complete cleanly
        for terminal_state in ('closed', 'dropped'):
            reply = dict(self.RECORDED_LOCAL_REPLY, state=terminal_state)
            src_c = self._source(holder, inv, lambda _a, _r=reply, **_k: (0, json.dumps(_r).encode('utf-8'), b''))
            with patch.object(status.time, 'time', return_value=110), \
                 patch.object(status.time, 'monotonic', return_value=10.0):
                self.assertEqual(src_c.observe_pod(item, inv, 28.0), {'state': 'closed'})

    def test_observe_pod_reads_a_withheld_automatic_round_and_a_finding_id_as_basis(self):
        """Pod 0.23.78 reports no automatic round with no required finding open, or with more than two."""
        item, holder, inv = self._fixture()
        repeated = [f'a3.{n} (basis: a2.{n}) kit/lib/fixture.py: Still wrong' for n in (1, 2, 3)]
        for found, left in (([], 0), (repeated[:1], 1), (repeated, 0)):
            rounds = {'failed': 2, 'cap': 2, 'rescope_left': 0, 'auto_round_left': left}
            reply = dict(self.RECORDED_LOCAL_REPLY, review_rounds=rounds, open_required_findings=found)
            src = self._source(holder, inv, lambda _a, _r=reply, **_k: (0, json.dumps(_r).encode(), b''))
            with self.subTest(open=len(found)), patch.object(status.time, 'time', return_value=110), \
                    patch.object(status.time, 'monotonic', return_value=10.0):
                out = src.observe_pod(item, inv, 28.0)
                self.assertEqual((out['state'], out['review_limit']), ('working', rounds))

    def test_observe_pod_rejects_missing_fields_mismatched_identity_or_nonzero_exit(self):
        cases = [
            ('missing_objective', 0, json.dumps({k: v for k, v in self.RECORDED_LOCAL_REPLY.items() if k != 'objective'}).encode()),
            ('missing_run', 0, json.dumps({k: v for k, v in self.RECORDED_LOCAL_REPLY.items() if k != 'run'}).encode()),
            ('missing_branch', 0, json.dumps({k: v for k, v in self.RECORDED_LOCAL_REPLY.items() if k != 'branch'}).encode()),
            ('missing_state', 0, json.dumps({k: v for k, v in self.RECORDED_LOCAL_REPLY.items() if k != 'state'}).encode()),
            ('wrong_objective', 0, json.dumps(dict(self.RECORDED_LOCAL_REPLY, objective='other')).encode()),
            ('wrong_run', 0, json.dumps(dict(self.RECORDED_LOCAL_REPLY, run='run_other')).encode()),
            ('wrong_branch', 0, json.dumps(dict(self.RECORDED_LOCAL_REPLY, branch='orca/other')).encode()),
            ('invalid_state', 0, json.dumps(dict(self.RECORDED_LOCAL_REPLY, state='paused')).encode()),
            ('nonzero_exit', 1, json.dumps(self.RECORDED_LOCAL_REPLY).encode()),
            ('malformed_json', 0, b'{not-json'),
            ('oversize_output', 0, b' ' * (status.POD_READ_LIMIT + 1)),
        ]
        for start_op in ('op-000000000033', None):
            item, holder, inv = self._fixture(start_operation=start_op)
            expected = {'holder': holder, 'state': 'unknown'} if start_op else {}
            for label, rc, raw in cases:
                with self.subTest(case=label, start_op=bool(start_op)):
                    src = self._source(holder, inv, lambda _a, _rc=rc, _raw=raw, **_k: (_rc, _raw, b''))
                    with patch.object(status.time, 'time', return_value=110), \
                         patch.object(status.time, 'monotonic', return_value=10.0):
                        out = src.observe_pod(item, inv, 28.0)
                    self.assertEqual(out, expected)

    def test_observe_pod_deadline_halt_and_cleanup_unknown_guards_unchanged(self):
        from om_hermes_broker import ReadCleanupUnknown

        item, holder, inv = self._fixture()
        good_raw = json.dumps(self.RECORDED_LOCAL_REPLY).encode('utf-8')

        # 1. Already halted before observe_pod: zero calls
        src_halted = self._source(holder, inv, lambda _a, **_k: (0, good_raw, b''))
        src_halted._native_halted = True
        self.assertEqual(src_halted.observe_pod(item, inv, 1e12), {})
        src_halted.native.call.assert_not_called()

        # 2. Deadline already expired after before-holder check: zero calls
        src_dl = self._source(holder, inv, lambda _a, **_k: (0, good_raw, b''))
        with patch.object(status.time, 'monotonic', return_value=28.0):
            self.assertEqual(src_dl.observe_pod(item, inv, 28.0), {})
        src_dl.native.call.assert_not_called()

        # 3. ReadCleanupUnknown propagates and halts further calls
        src_cu = self._source(holder, inv, lambda _a, **_k: (_ for _ in ()).throw(
            ReadCleanupUnknown('om-hermes-observe-aabbccddeeff')))
        with patch.object(status.time, 'monotonic', return_value=10.0):
            with self.assertRaises(ReadCleanupUnknown):
                src_cu.observe_pod(item, inv, 28.0)
        self.assertTrue(src_cu._native_halted)
        self.assertEqual(src_cu._native_halt_unit, 'om-hermes-observe-aabbccddeeff')
        self.assertEqual(src_cu.observe_pod(item, inv, 28.0), {})
        self.assertEqual(src_cu.native.call.call_count, 1)

        # 4. Deadline expires during pod status call -> unknown with retained start holder
        clock = [10.0]

        def slow_call(_argv, **_kw):
            clock[0] = 30.0
            return 0, good_raw, b''

        src_mid_dl = self._source(holder, inv, slow_call)
        with patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]):
            out = src_mid_dl.observe_pod(item, inv, 28.0)
        self.assertEqual(out, {'holder': holder, 'state': 'unknown'})

    def test_observe_pod_sibling_cleanup_unknown_during_managed_nonzero_exit_preserves_holder(self):
        """Regression test (a10.1): preserves the holder when a sibling marks cleanup unknown mid-flight and status exits nonzero."""
        from om_hermes_broker import ReadCleanupUnknown

        for start_op in ('op-000000000033', None):
            item, holder, inv = self._fixture(start_operation=start_op)
            expected = {'holder': holder, 'state': 'unknown'} if start_op else {}
            src_holder = []

            def sibling_halt_then_nonzero(_argv, **_kw):
                src_holder[0]._mark_cleanup_unknown(ReadCleanupUnknown('om-hermes-observe-112233445566'))
                return 1, b'', b'err'

            src = self._source(holder, inv, sibling_halt_then_nonzero)
            src_holder.append(src)
            with self.subTest(start_op=bool(start_op)):
                with patch.object(status.time, 'time', return_value=110), \
                     patch.object(status.time, 'monotonic', return_value=10.0):
                    out = src.observe_pod(item, inv, 28.0)
                self.assertEqual(out, expected)
                self.assertTrue(src._native_halted)
                self.assertEqual(src._native_halt_unit, 'om-hermes-observe-112233445566')
                # Subsequent observe_pod while halted returns {} without invoking native.call again.
                self.assertEqual(src.observe_pod(item, inv, 28.0), {})
                self.assertEqual(src.native.call.call_count, 1)

    def test_pod_status_local_synthetic_latency_comparison_fixture(self):
        """Synthetic latency comparison fixture: runs four objectives through `_pod_observations` with
        simulated slow (50ms, scaled from ~2.2s full) vs fast (12.5ms, scaled from ~0.55s `--local`) sleeps.

        Verifies functional correctness and `--local` argv only; never asserts on wall-clock timing.
        """
        import time as _time
        import om_core as c
        from om_work import board
        from om_pod_reads import Row

        names = [f'obj-{i}' for i in range(4)]
        rows, holders, agents = [], {}, []
        for name in names:
            wt = str(c.WORKTREES / 'os' / name)
            rows.append(Row(
                objective=name, repository=f'{c.GITHUB_USER}/os', worktree=wt,
                branch=f'orca/{name}', run=f'run_{name}', pr=None, target='main',
                opened='2026-11-20T00:00:00Z',
            ))
            pane = {
                'handle': f'term_{name}', 'incarnationId': f'inc-{name}', 'worktreePath': wt,
                'executionHostId': 'local', 'tabId': f'tab-{name}', 'leafId': f'leaf-{name}',
                'agentIdentity': 'codex', 'connected': True, 'lastOutputAt': 90000,
            }
            holders[name] = (pane, 'rt-timing', 1)
            agents.append({
                'path': wt, 'hostId': 'local',
                'agents': [{'paneKey': f'tab-{name}:leaf-{name}', 'agentType': 'codex',
                            'state': 'working', 'stateStartedAt': 95000}],
            })
        inv = {
            'runtime': 'rt-timing', 'truncated': False, 'totalCount': len(agents),
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'worktrees': agents,
        }
        data = {'orca': inv, 'operations': []}

        def run_phase(sleep_s: float):
            seen_argvs = []

            def fake_call(argv, **_kw):
                seen_argvs.append(list(argv))
                _time.sleep(sleep_s)
                name = argv[argv.index('--objective') + 1]
                return 0, json.dumps({
                    'objective': name, 'run': f'run_{name}', 'branch': f'orca/{name}', 'state': 'open',
                }).encode('utf-8'), b''

            src = self._source(None, inv, fake_call)
            src.holder = lambda item, _dl: holders[item['objective']]
            with patch.object(status.time, 'time', return_value=110):
                res, _, _ = board._pod_observations(src, data, rows, {}, lambda *a, **k: {}, None, 110.0, [])
            return res, seen_argvs

        res_slow, slow_argvs = run_phase(0.050)
        res_fast, fast_argvs = run_phase(0.0125)
        self.assertEqual(len(res_slow), 4)
        self.assertEqual(len(res_fast), 4)
        self.assertEqual(len(slow_argvs), 4)
        self.assertEqual(len(fast_argvs), 4)
        self.assertTrue(all('--local' in argv for argv in fast_argvs))

    def test_generate_projects_pod_waits_from_single_pod_read(self):
        import om_pod_reads as pr

        calls = []
        raw_doc = {
            'schema': pr.SCHEMA,
            'objectives': [{
                'objective': 'issue-876',
                'repository': f'{c.GITHUB_USER}/os',
                'worktree': f'{c.HOME}/worktrees/os/pes-876',
                'branch': 'orca/pes-876',
                'run': 'run_876000000000',
                'pr': None,
                'target': 'main',
                'opened': '2026-11-20T00:00:00Z',
                'unaccepted': [],
            }],
            'waits': [{'objective': 'issue-876', 'type': 'release', 'value': '5.0.234', 'at': 1795130000}],
        }
        pod_rows = pr.objectives(0, json.dumps(raw_doc).encode('utf-8'))

        def fake_read(name):
            calls.append(name)
            if name == 'pod':
                return pod_rows
            if name in ('github', 'closed', 'requests', 'roles', 'operations', 'work', 'recovery'):
                return []
            if name == 'orca':
                return {'runtime': 'rt-1', 'truncated': False, 'totalCount': 0,
                        'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}, 'worktrees': []}
            if name == 'dev':
                return {'state': 'ok', 'version': '5.0.234'}
            if name == 'idle-reports':
                return {}
            raise KeyError(name)

        generated = status.generate(fake_read, now=1795132000.0)
        self.assertEqual(calls.count('pod'), 1)
        self.assertEqual(generated['board']['pod_waits'], {
            'status': 'ok',
            'omitted': 0,
            'items': [{
                'objective': 'issue-876',
                'repository': 'os',
                'type': 'release',
                'value': '5.0.234',
                'at': 1795130000,
            }],
        })

    def test_usage_forecasts_single_read_and_a6_regressions(self):
        import datetime as dt
        import om_orca_quota as oq

        china = dt.timezone(dt.timedelta(hours=8))
        t_now = dt.datetime(2026, 12, 3, 16, 0, tzinfo=china).timestamp()
        reset_cl = dt.datetime(2026, 12, 7, 9, 0, tzinfo=china).timestamp()
        reset_cx = dt.datetime(2026, 12, 6, 21, 0, tzinfo=china).timestamp()
        reset_ag = dt.datetime(2026, 12, 4, 8, 0, tzinfo=china).timestamp()

        def make_payload(ts, cl_u, cx_u, gem_u, *, cl_reset=reset_cl, cx_reset=reset_cx, ag_reset=reset_ag,
                         cl_updated=None, cx_updated=None, ag_updated=None):
            cl_ms = int((ts if cl_updated is None else cl_updated) * 1000)
            cx_ms = int((ts if cx_updated is None else cx_updated) * 1000)
            ag_ms = int((ts if ag_updated is None else ag_updated) * 1000)
            return {
                'ok': True,
                'result': {'rateLimits': {
                    'claude': {
                        'status': 'ok', 'updatedAt': cl_ms,
                        'weekly': {'usedPercent': cl_u, 'windowMinutes': oq.WEEKLY_WINDOW_MINUTES, 'resetsAt': int(cl_reset * 1000)},
                    },
                    'codex': {
                        'status': 'ok', 'updatedAt': cx_ms,
                        'weekly': {'usedPercent': cx_u, 'windowMinutes': oq.WEEKLY_WINDOW_MINUTES, 'resetsAt': int(cx_reset * 1000)},
                    },
                    'antigravity': {
                        'status': 'ok', 'updatedAt': ag_ms,
                        'buckets': [{
                            'group': 'Gemini Models',
                            'usedPercent': gem_u,
                            'windowMinutes': oq.WEEKLY_WINDOW_MINUTES,
                            'resetsAt': int(ag_reset * 1000),
                        }],
                    },
                }},
            }

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp) / 'main'
            points = [
                (-7, 5.0, 10.0, 1.0),
                (-6, 38.0, 48.0, 20.0),
                (-5, 38.5, 49.0, 22.0),
                (-4, 39.0, 50.0, 24.0),
                (-3, 39.5, 51.0, 26.0),
                (-2, 40.0, 52.0, 28.0),
                (-1, 40.5, 53.0, 30.0),
                (0, 41.0, 54.0, 32.0),
            ]
            snap = None
            for offset_h, cl_u, cx_u, gem_u in points:
                ts = t_now + offset_h * 3600.0
                snap = oq.read_quota(
                    now=ts, state_dir=state_dir, force_refresh=True,
                    runner=lambda ts=ts, cl_u=cl_u, cx_u=cx_u, gem_u=gem_u: make_payload(ts, cl_u, cx_u, gem_u),
                    agy_runner=lambda: {'ok': False},
                )

            load_calls = 0
            real_load = oq._load_history

            def counting_load(*args, **kwargs):
                nonlocal load_calls
                load_calls += 1
                return real_load(*args, **kwargs)

            with patch.object(oq, '_load_history', side_effect=counting_load):
                daily = oq.read_daily_usage(now=t_now, state_dir=state_dir, days=7, quota_snapshot=snap)
            self.assertEqual(load_calls, 1)
            self.assertTrue(daily['available'])
            fc = daily['forecasts']
            self.assertEqual(set(fc.keys()), {'claude-max', 'codex', 'agy-gemini'})
            self.assertEqual(fc['claude-max']['used'], 41.0)
            self.assertAlmostEqual(fc['claude-max']['rate'], 0.5, places=4)
            self.assertAlmostEqual(fc['claude-max']['resetIn'], 89.0, places=3)
            self.assertEqual(fc['claude-max']['reset'],
                             support.configured_time(dt.datetime.fromtimestamp(reset_cl, dt.timezone.utc)).day_hhmm)
            self.assertIs(fc['claude-max']['outBefore'], False)
            self.assertAlmostEqual(fc['claude-max']['atReset'], 85.5, places=4)
            self.assertNotIn('out', fc['claude-max'])
            self.assertNotIn('before', fc['claude-max'])

            self.assertEqual(fc['codex']['used'], 54.0)
            self.assertAlmostEqual(fc['codex']['rate'], 1.0, places=4)
            self.assertIs(fc['codex']['outBefore'], True)
            self.assertEqual(fc['codex']['atReset'], 100.0)
            self.assertEqual(fc['codex']['out'],
                             support.configured_time(dt.datetime.fromtimestamp(t_now + 46 * 3600, dt.timezone.utc)).day_hhmm)
            self.assertEqual(fc['codex']['before'], '31h')

            # a6 finding 1: strictly newer provider timestamp in trusted history suppresses forecast
            # even within allowed wall-clock skew (Thu 14:55 40%, 15:58:55 80%, current 50% dated 15:58:25 at 16:00).
            f1_dir = pathlib.Path(tmp) / 'f1'
            t_1455 = dt.datetime(2026, 12, 3, 14, 55, 0, tzinfo=china).timestamp()
            t_155855 = dt.datetime(2026, 12, 3, 15, 58, 55, tzinfo=china).timestamp()
            t_155825 = dt.datetime(2026, 12, 3, 15, 58, 25, tzinfo=china).timestamp()
            oq.read_quota(
                now=t_1455, state_dir=f1_dir, force_refresh=True,
                runner=lambda: make_payload(t_1455, 40.0, 50.0, 20.0),
                agy_runner=lambda: {'ok': False},
            )
            oq.read_quota(
                now=t_155855, state_dir=f1_dir, force_refresh=True,
                runner=lambda: make_payload(t_155855, 80.0, 52.0, 22.0),
                agy_runner=lambda: {'ok': False},
            )
            s_f1 = oq.read_quota(
                now=t_now, state_dir=f1_dir, force_refresh=True,
                runner=lambda: make_payload(t_now, 50.0, 54.0, 24.0, cl_updated=t_155825),
                agy_runner=lambda: {'ok': False},
            )
            f1_fc = oq.read_daily_usage(now=t_now, state_dir=f1_dir, quota_snapshot=s_f1)['forecasts']
            self.assertNotIn('claude-max', f1_fc)
            self.assertIn('codex', f1_fc)

            # a6 finding 2: current anchor must satisfy history-writer rules (updated_at strictly before resets_at).
            # Repro: updated 16:00:32, resets 16:00:30, sampled at 16:00.
            f2_dir = pathlib.Path(tmp) / 'f2'
            t_f2_prev = t_now - 3600.0
            t_f2_reset = t_now + 30.0
            t_f2_updated = t_now + 32.0
            oq.read_quota(
                now=t_f2_prev, state_dir=f2_dir, force_refresh=True,
                runner=lambda: make_payload(t_f2_prev, 40.0, 50.0, 20.0, cl_reset=t_f2_reset),
                agy_runner=lambda: {'ok': False},
            )
            s_f2 = oq.read_quota(
                now=t_now, state_dir=f2_dir, force_refresh=True,
                runner=lambda: make_payload(t_now, 45.0, 52.0, 22.0, cl_reset=t_f2_reset, cl_updated=t_f2_updated),
                agy_runner=lambda: {'ok': False},
            )
            f2_fc = oq.read_daily_usage(now=t_now, state_dir=f2_dir, quota_snapshot=s_f2)['forecasts']
            self.assertNotIn('claude-max', f2_fc)
            self.assertIn('codex', f2_fc)

            # a6 finding 3: 90s-old cached snapshot beyond TTL retains daily chart but never forecasts,
            # while an ordinary partial snapshot (one stale provider) keeps healthy providers forecasting.
            cached_90 = oq.read_cached_quota(now=t_now + 90.0, state_dir=state_dir)
            self.assertIsNotNone(cached_90)
            daily_90 = oq.read_daily_usage(now=t_now + 90.0, state_dir=state_dir, quota_snapshot=cached_90)
            self.assertTrue(daily_90['available'])
            self.assertTrue(len(daily_90['days']) >= 1)
            self.assertEqual(daily_90['forecasts'], {})

            partial_dir = pathlib.Path(tmp) / 'partial'
            oq.read_quota(
                now=t_now - 3600.0, state_dir=partial_dir, force_refresh=True,
                runner=lambda: make_payload(t_now - 3600.0, 40.0, 50.0, 20.0),
                agy_runner=lambda: {'ok': False},
            )
            s_partial = oq.read_quota(
                now=t_now, state_dir=partial_dir, force_refresh=True,
                runner=lambda: make_payload(t_now, 42.0, 50.0, 22.0, cx_updated=t_now - oq.FRESH_WINDOW_S - 30.0),
                agy_runner=lambda: {'ok': False},
            )
            self.assertEqual(s_partial['state'], 'partial')
            self.assertTrue(s_partial['stale'])
            partial_fc = oq.read_daily_usage(now=t_now, state_dir=partial_dir, quota_snapshot=s_partial)['forecasts']
            self.assertIn('claude-max', partial_fc)
            self.assertIn('agy-gemini', partial_fc)
            self.assertNotIn('codex', partial_fc)

            # a6 finding 4: cumulative +4s/+4s = 8s reset drift exceeds 5s tolerance against current reset.
            f4_dir = pathlib.Path(tmp) / 'f4'
            oq.read_quota(
                now=t_now - 2 * 3600.0, state_dir=f4_dir, force_refresh=True,
                runner=lambda: make_payload(t_now - 2 * 3600.0, 40.0, 50.0, 20.0, cl_reset=reset_cl - 8.0),
                agy_runner=lambda: {'ok': False},
            )
            oq.read_quota(
                now=t_now - 3600.0, state_dir=f4_dir, force_refresh=True,
                runner=lambda: make_payload(t_now - 3600.0, 41.0, 51.0, 21.0, cl_reset=reset_cl - 4.0),
                agy_runner=lambda: {'ok': False},
            )
            s_f4 = oq.read_quota(
                now=t_now, state_dir=f4_dir, force_refresh=True,
                runner=lambda: make_payload(t_now, 42.0, 52.0, 22.0, cl_reset=reset_cl),
                agy_runner=lambda: {'ok': False},
            )
            f4_fc = oq.read_daily_usage(now=t_now, state_dir=f4_dir, quota_snapshot=s_f4)['forecasts']
            self.assertNotIn('claude-max', f4_fc)
            self.assertIn('codex', f4_fc)

            # a6 finding 5: exact arrival at 100% at reset (Thu 13:00/14:00/15:00/16:00=88/89/89/90, Fri 07:00 reset)
            # must have outBefore=False, atReset=100.0, and no run-out warning.
            f5_dir = pathlib.Path(tmp) / 'f5'
            fri_0700 = dt.datetime(2026, 12, 4, 7, 0, tzinfo=china).timestamp()
            s_f5 = None
            for hour, cl_u in ((13, 88.0), (14, 89.0), (15, 89.0), (16, 90.0)):
                ts = dt.datetime(2026, 12, 3, hour, 0, tzinfo=china).timestamp()
                s_f5 = oq.read_quota(
                    now=ts, state_dir=f5_dir, force_refresh=True,
                    runner=lambda ts=ts, cl_u=cl_u: make_payload(ts, cl_u, 50.0, 20.0, cl_reset=fri_0700),
                    agy_runner=lambda: {'ok': False},
                )
            f5_fc = oq.read_daily_usage(now=t_now, state_dir=f5_dir, quota_snapshot=s_f5)['forecasts']
            self.assertIn('claude-max', f5_fc)
            self.assertIs(f5_fc['claude-max']['outBefore'], False)
            self.assertEqual(f5_fc['claude-max']['atReset'], 100.0)
            self.assertNotIn('out', f5_fc['claude-max'])
            self.assertNotIn('before', f5_fc['claude-max'])

            # Advisory: distinct comparable second sample (e.g., 10 min apart) is sufficient, and measured 100%
            # produces no projected run-out warning.
            short_dir = pathlib.Path(tmp) / 'short'
            oq.read_quota(
                now=t_now - 600.0, state_dir=short_dir, force_refresh=True,
                runner=lambda: make_payload(t_now - 600.0, 41.9, 98.0, 20.0),
                agy_runner=lambda: {'ok': False},
            )
            s_short = oq.read_quota(
                now=t_now, state_dir=short_dir, force_refresh=True,
                runner=lambda: make_payload(t_now, 41.9, 100.0, 21.0),
                agy_runner=lambda: {'ok': False},
            )
            short_fc = oq.read_daily_usage(now=t_now, state_dir=short_dir, quota_snapshot=s_short)['forecasts']
            self.assertIn('claude-max', short_fc)
            self.assertEqual(short_fc['claude-max']['atReset'], 41.9)
            self.assertEqual(short_fc['claude-max']['rate'], 0.0)
            self.assertIn('codex', short_fc)
            self.assertIs(short_fc['codex']['outBefore'], False)
            self.assertEqual(short_fc['codex']['atReset'], 100.0)
            self.assertNotIn('out', short_fc['codex'])
            self.assertNotIn('before', short_fc['codex'])
            self.assertIn('agy-gemini', short_fc)
            self.assertAlmostEqual(short_fc['agy-gemini']['rate'], 6.0, places=4)

            # a2 finding 1: same-hour writer must not replace a newer trusted per-pool updated_at with an older one.
            f1_dir = pathlib.Path(tmp) / 'a2_f1'
            t_1455 = dt.datetime(2026, 12, 3, 14, 55, 0, tzinfo=china).timestamp()
            t_155655 = dt.datetime(2026, 12, 3, 15, 56, 55, tzinfo=china).timestamp()
            t_155625 = dt.datetime(2026, 12, 3, 15, 56, 25, tzinfo=china).timestamp()
            t_155810 = dt.datetime(2026, 12, 3, 15, 58, 10, tzinfo=china).timestamp()
            oq.read_quota(
                now=t_1455, state_dir=f1_dir, force_refresh=True,
                runner=lambda: make_payload(t_1455, 40.0, 50.0, 20.0),
                agy_runner=lambda: {'ok': False},
            )
            oq.read_quota(
                now=t_155655, state_dir=f1_dir, force_refresh=True,
                runner=lambda: make_payload(t_155655, 80.0, 55.0, 22.0),
                agy_runner=lambda: {'ok': False},
            )
            s_regressed = oq.read_quota(
                now=t_155810, state_dir=f1_dir, force_refresh=True,
                runner=lambda: make_payload(
                    t_155810, 50.0, 56.0, 23.0,
                    cl_updated=t_155625, cx_updated=t_155810, ag_updated=t_155810,
                ),
                agy_runner=lambda: {'ok': False},
            )
            from zoneinfo import ZoneInfo
            import om_settings
            hist_samples, hist_err = oq._load_history(f1_dir / oq.HISTORY_NAME)
            self.assertIsNone(hist_err)
            h15_key = dt.datetime.fromtimestamp(t_155655, ZoneInfo(om_settings.core_snapshot()['time_zone'])).strftime('%Y-%m-%dT%H')
            h15 = next(row for row in hist_samples if row['hour'] == h15_key)
            self.assertEqual(h15['pools']['claude-max']['updated_at'], t_155655)
            self.assertEqual(h15['pools']['claude-max']['used_percent'], 80.0)
            self.assertEqual(h15['pools']['codex']['updated_at'], t_155810)
            f1_daily = oq.read_daily_usage(now=t_155810, state_dir=f1_dir, quota_snapshot=s_regressed)
            self.assertTrue(f1_daily['available'])
            self.assertNotIn('claude-max', f1_daily['forecasts'])
            self.assertIn('codex', f1_daily['forecasts'])
            self.assertIn('agy-gemini', f1_daily['forecasts'])

            # a2 finding 2: deduplication of one timestamp must not hide measured reset drift against the anchor.
            f2_dir = pathlib.Path(tmp) / 'a2_f2'
            t_145955 = dt.datetime(2026, 12, 3, 14, 59, 55, tzinfo=china).timestamp()
            t_1502 = dt.datetime(2026, 12, 3, 15, 2, 0, tzinfo=china).timestamp()
            oq.read_quota(
                now=t_145955, state_dir=f2_dir, force_refresh=True,
                runner=lambda: make_payload(t_145955, 40.0, 50.0, 20.0, cl_reset=reset_cl + 4.0),
                agy_runner=lambda: {'ok': False},
            )
            oq.read_quota(
                now=t_1502, state_dir=f2_dir, force_refresh=True,
                runner=lambda: make_payload(
                    t_1502, 40.0, 51.0, 21.0,
                    cl_updated=t_145955, cl_reset=reset_cl + 8.0,
                ),
                agy_runner=lambda: {'ok': False},
            )
            s_f2 = oq.read_quota(
                now=t_now, state_dir=f2_dir, force_refresh=True,
                runner=lambda: make_payload(t_now, 41.0, 52.0, 22.0, cl_reset=reset_cl),
                agy_runner=lambda: {'ok': False},
            )
            f2_fc = oq.read_daily_usage(now=t_now, state_dir=f2_dir, quota_snapshot=s_f2)['forecasts']
            self.assertNotIn('claude-max', f2_fc)
            self.assertIn('codex', f2_fc)

            # Real rollover with grouped observations at the old window still forecasts cleanly on the new window.
            roll_dir = pathlib.Path(tmp) / 'a2_f2_rollover'
            old_reset = dt.datetime(2026, 12, 3, 15, 0, 0, tzinfo=china).timestamp()
            t_1530 = dt.datetime(2026, 12, 3, 15, 30, 0, tzinfo=china).timestamp()
            oq.read_quota(
                now=t_145955, state_dir=roll_dir, force_refresh=True,
                runner=lambda: make_payload(t_145955, 90.0, 50.0, 20.0, cl_reset=old_reset),
                agy_runner=lambda: {'ok': False},
            )
            oq.read_quota(
                now=t_1530, state_dir=roll_dir, force_refresh=True,
                runner=lambda: make_payload(t_1530, 5.0, 51.0, 21.0, cl_reset=reset_cl),
                agy_runner=lambda: {'ok': False},
            )
            s_roll = oq.read_quota(
                now=t_now, state_dir=roll_dir, force_refresh=True,
                runner=lambda: make_payload(t_now, 7.0, 52.0, 22.0, cl_reset=reset_cl),
                agy_runner=lambda: {'ok': False},
            )
            roll_fc = oq.read_daily_usage(now=t_now, state_dir=roll_dir, quota_snapshot=s_roll)['forecasts']
            self.assertIn('claude-max', roll_fc)
            self.assertAlmostEqual(roll_fc['claude-max']['rate'], 4.0, places=4)

            # a2 finding 4: accepted future skew must anchor forecast origin at max(now, updated_at), never before measurement.
            f4_skew_dir = pathlib.Path(tmp) / 'a2_f4'
            t_145945 = dt.datetime(2026, 12, 3, 14, 59, 45, tzinfo=china).timestamp()
            t_155945 = dt.datetime(2026, 12, 3, 15, 59, 45, tzinfo=china).timestamp()
            t_160030 = dt.datetime(2026, 12, 3, 16, 0, 30, tzinfo=china).timestamp()
            skew_reset = dt.datetime(2026, 12, 3, 16, 30, 0, tzinfo=china).timestamp()
            oq.read_quota(
                now=t_145945, state_dir=f4_skew_dir, force_refresh=True,
                runner=lambda: make_payload(t_145945, 89.99, 50.0, 20.0, cl_reset=skew_reset),
                agy_runner=lambda: {'ok': False},
            )
            s_skew = oq.read_quota(
                now=t_155945, state_dir=f4_skew_dir, force_refresh=True,
                runner=lambda: make_payload(
                    t_155945, 99.99, 51.0, 21.0,
                    cl_updated=t_160030, cl_reset=skew_reset,
                ),
                agy_runner=lambda: {'ok': False},
            )
            skew_fc = oq.read_daily_usage(now=t_155945, state_dir=f4_skew_dir, quota_snapshot=s_skew)['forecasts']
            self.assertIn('claude-max', skew_fc)
            self.assertIs(skew_fc['claude-max']['outBefore'], True)
            self.assertEqual(skew_fc['claude-max']['out'],
                             support.configured_time(dt.datetime.fromtimestamp(t_160030, dt.timezone.utc)).day_hhmm)
            self.assertAlmostEqual(skew_fc['claude-max']['resetIn'], (skew_reset - t_160030) / 3600.0, places=6)

            # a2 finding 5: do not round resetIn to 0 before validating a positive remaining interval.
            f5_short_dir = pathlib.Path(tmp) / 'a2_f5'
            t_1559 = dt.datetime(2026, 12, 3, 15, 59, 0, tzinfo=china).timestamp()
            near_reset = t_now + 1.5
            oq.read_quota(
                now=t_1559, state_dir=f5_short_dir, force_refresh=True,
                runner=lambda: make_payload(t_1559, 98.99, 50.0, 20.0, cl_reset=near_reset),
                agy_runner=lambda: {'ok': False},
            )
            s_near = oq.read_quota(
                now=t_now, state_dir=f5_short_dir, force_refresh=True,
                runner=lambda: make_payload(t_now, 99.99, 51.0, 21.0, cl_reset=near_reset),
                agy_runner=lambda: {'ok': False},
            )
            near_fc_0 = oq.read_daily_usage(now=t_now, state_dir=f5_short_dir, quota_snapshot=s_near)['forecasts']
            self.assertIn('claude-max', near_fc_0)
            self.assertGreater(near_fc_0['claude-max']['resetIn'], 0.0)
            self.assertAlmostEqual(near_fc_0['claude-max']['resetIn'], 1.5 / 3600.0, places=9)
            self.assertIs(near_fc_0['claude-max']['outBefore'], True)
            s_near_half = oq.read_cached_quota(now=t_now + 0.5, state_dir=f5_short_dir)
            near_fc_half = oq.read_daily_usage(now=t_now + 0.5, state_dir=f5_short_dir, quota_snapshot=s_near_half)['forecasts']
            self.assertIn('claude-max', near_fc_half)
            self.assertAlmostEqual(near_fc_half['claude-max']['resetIn'], 1.0 / 3600.0, places=9)
            s_near_exp = oq.read_cached_quota(now=near_reset, state_dir=f5_short_dir)
            near_fc_exp = oq.read_daily_usage(now=near_reset, state_dir=f5_short_dir, quota_snapshot=s_near_exp)['forecasts']
            self.assertNotIn('claude-max', near_fc_exp)

            # a2 finding 6 (producer side): 41.9% -> 41.904% over 1h with 1h until reset yields positive 0.004 pp span.
            f6_dir = pathlib.Path(tmp) / 'a2_f6'
            f6_reset = t_now + 3600.0
            oq.read_quota(
                now=t_now - 3600.0, state_dir=f6_dir, force_refresh=True,
                runner=lambda: make_payload(t_now - 3600.0, 41.9, 50.0, 20.0, cl_reset=f6_reset),
                agy_runner=lambda: {'ok': False},
            )
            s_f6 = oq.read_quota(
                now=t_now, state_dir=f6_dir, force_refresh=True,
                runner=lambda: make_payload(t_now, 41.904, 51.0, 21.0, cl_reset=f6_reset),
                agy_runner=lambda: {'ok': False},
            )
            f6_fc = oq.read_daily_usage(now=t_now, state_dir=f6_dir, quota_snapshot=s_f6)['forecasts']
            self.assertIn('claude-max', f6_fc)
            self.assertIs(f6_fc['claude-max']['outBefore'], False)
            self.assertAlmostEqual(f6_fc['claude-max']['atReset'] - f6_fc['claude-max']['used'], 0.004, places=6)


class ReleaseCatalogSourceTests(unittest.TestCase):
    """Retained issue titles and the size limit on stored board snapshots."""

    def write_snapshot(self, root, state):
        from om_work import board

        path = root / 'monitor' / 'om-status.json'
        path.parent.mkdir(exist_ok=True)
        previous = st.read_json(path)['board'] if path.exists() else {}
        titles = board._release_issue_titles([], github_items=state['github'] + state['closed'])
        history = board._release_history(
            {'notes': state['notes'], 'current': {'dev': {'state': 'unknown'}}, 'history': {'dev': []}},
            issue_titles=titles, retained_issue_names=board._retained_release_issue_names(previous))
        snapshot = {'release_history': history, 'release_rows': [
            dict(note, product='OS', id='os:' + note['version']) for note in state['notes']]}
        board._populate_release_catalog_issue_names(snapshot, previous)
        st.write_atomic(path, status._fit_snapshot_wire_limit({'board': snapshot}))

    def test_durable_release_issue_names_survive_age_out_and_prefer_new_titles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state = {
                'github': [
                    {'repository': {'nameWithOwner': f'{c.GITHUB_USER}/os'}, 'number': 691,
                     'title': 'Inbox contact search popup', 'url': f'https://github.com/{c.GITHUB_USER}/os/issues/691',
                     'createdAt': '2026-12-10T00:00:00Z', 'labels': []},
                ],
                'closed': [
                    {'repository': {'nameWithOwner': f'{c.GITHUB_USER}/os'}, 'number': 993,
                     'title': 'Keep cleanup hook local', 'url': f'https://github.com/{c.GITHUB_USER}/os/issues/993',
                     'createdAt': '2026-11-01T00:00:00Z', 'closedAt': '2026-11-10T00:00:00Z', 'labels': []},
                ],
                'notes': [
                    {'version': '5.0.332', 'date': '2026-12-11', 'summary': 'Long changelog prose.',
                     'issues': ['#691', '#993', '#999'], 'publication': 'published'},
                ],
            }

            # Gen 1: #691 (open) and #993 (closed > DONE_DAYS ago) are observed; #999 is unknown.
            self.write_snapshot(root, state)
            snap1 = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            self.assertEqual(snap1['release_history']['notes'][0]['issue_names'], {
                '#691': 'Inbox contact search popup',
                '#993': 'Keep cleanup hook local',
            })
            self.assertEqual(snap1['release_rows'][0]['issue_names'], {
                '#691': 'Inbox contact search popup',
                '#993': 'Keep cleanup hook local',
            })
            self.assertNotIn('#999', snap1['release_rows'][0]['issue_names'])

            # Gen 2: #691 and #993 age out; 5.0.333 also mentions #691 (different version).
            state['github'] = []
            state['closed'] = []
            state['notes'] = [
                {'version': '5.0.333', 'date': '2026-12-11', 'summary': 'Next release prose.',
                 'issues': ['#691'], 'publication': 'published'},
                {'version': '5.0.332', 'date': '2026-12-11', 'summary': 'Long changelog prose.',
                 'issues': ['#691', '#993', '#999'], 'publication': 'published'},
            ]
            self.write_snapshot(root, state)
            snap2 = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            notes2 = {n['version']: n for n in snap2['release_history']['notes']}
            rows2 = {r['version']: r for r in snap2['release_rows']}
            self.assertEqual(notes2['5.0.332']['issue_names'], {
                '#691': 'Inbox contact search popup',
                '#993': 'Keep cleanup hook local',
            })
            self.assertEqual(rows2['5.0.332']['issue_names'], {
                '#691': 'Inbox contact search popup',
                '#993': 'Keep cleanup hook local',
            })
            # Exact-version/issue-ref only: 5.0.333 must NOT reuse 5.0.332's retained title for #691.
            self.assertNotIn('issue_names', notes2['5.0.333'])
            self.assertNotIn('issue_names', rows2['5.0.333'])

            # Gen 3: newly observed genuine title for #691 wins over retained title.
            state['github'] = [
                {'repository': {'nameWithOwner': f'{c.GITHUB_USER}/os'}, 'number': 691,
                 'title': 'Inbox contact search popup (updated)', 'url': f'https://github.com/{c.GITHUB_USER}/os/issues/691',
                 'createdAt': '2026-12-10T00:00:00Z', 'labels': []},
            ]
            self.write_snapshot(root, state)
            snap3 = json.loads((root / 'monitor' / 'om-status.json').read_text())['board']
            notes3 = {n['version']: n for n in snap3['release_history']['notes']}
            rows3 = {r['version']: r for r in snap3['release_rows']}
            self.assertEqual(notes3['5.0.332']['issue_names']['#691'], 'Inbox contact search popup (updated)')
            self.assertEqual(rows3['5.0.332']['issue_names']['#691'], 'Inbox contact search popup (updated)')
            self.assertEqual(rows3['5.0.332']['issue_names']['#993'], 'Keep cleanup hook local')
            self.assertEqual(rows3['5.0.333']['issue_names'], {'#691': 'Inbox contact search popup (updated)'})

    def test_snapshot_trims_optional_release_metadata_to_store_read_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            issue_refs = [f'#{i}' for i in range(1, 25)]
            long_titles = {
                i: f'Issue {i:02d} title ' + ('x' * 120)
                for i in range(1, 25)
            }
            notes = [
                {
                    'version': f'5.0.{1024 - idx}',
                    'date': '2026-12-11',
                    'summary': f'Release note {1024 - idx} summary text.',
                    'issues': list(issue_refs),
                    'publication': 'published',
                }
                for idx in range(status.RELEASE_NOTE_LIMIT)
            ]
            state = {
                'github': [
                    {'repository': {'nameWithOwner': f'{c.GITHUB_USER}/os'}, 'number': i,
                     'title': long_titles[i], 'url': f'https://github.com/{c.GITHUB_USER}/os/issues/{i}',
                     'createdAt': '2026-12-10T00:00:00Z', 'labels': []}
                    for i in range(1, 25)
                ],
                'closed': [],
                'notes': notes,
            }

            snapshot_path = root / 'monitor' / 'om-status.json'
            # Snapshot 1: 1024 notes + 1024 rows x 24 issue names would exceed 4 MiB without trimming.
            self.write_snapshot(root, state)
            self.assertLessEqual(snapshot_path.stat().st_size, status.SNAPSHOT_MAX_BYTES)
            snap1 = st.read_json(snapshot_path)['board']
            rows1 = {r['version']: r for r in snap1['release_rows']}
            self.assertEqual(len(snap1['release_rows']), status.RELEASE_NOTE_LIMIT)
            for recent_ver in ('5.0.1024', '5.0.1023', '5.0.1022'):
                self.assertEqual(len(rows1[recent_ver]['issue_names']), 24)
                self.assertEqual(rows1[recent_ver]['issue_names']['#1'], long_titles[1])

            # Snapshot 2 (consecutive): issues age out; om-status.json is still readable and recent rows retain names.
            state['github'] = []
            self.write_snapshot(root, state)
            self.assertLessEqual(snapshot_path.stat().st_size, status.SNAPSHOT_MAX_BYTES)
            snap2 = st.read_json(snapshot_path)['board']
            rows2 = {r['version']: r for r in snap2['release_rows']}
            for recent_ver in ('5.0.1024', '5.0.1023', '5.0.1022'):
                self.assertEqual(len(rows2[recent_ver]['issue_names']), 24)
                self.assertEqual(rows2[recent_ver]['issue_names']['#1'], long_titles[1])

    def test_refresh_preserves_last_snapshot_when_underlying_data_exceeds_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = types.SimpleNamespace(root=root / 'admin')
            store.root.mkdir()
            admin = types.SimpleNamespace(store=store, registered={'os'})
            now = 1796950000
            snapshot_path = root / 'monitor' / 'om-status.json'
            text_path = root / 'monitor' / 'om-status.txt'

            small = {'generated_at': now, 'text': 'good status', 'digest': 'good', 'board': {'work': [], 'gaps': []}}
            oversized = {
                'generated_at': now + 60,
                'text': 'oversized status',
                'digest': 'oversized',
                'board': {'work': [{'id': 'os#1', 'item': 'x' * (status.SNAPSHOT_MAX_BYTES + 1024)}], 'gaps': []},
            }
            with patch.object(status, 'generate', side_effect=[small, oversized]):
                out = status.refresh(admin, now=now, read=lambda _name: [])
                self.assertEqual(out['status'], 'generated')
                prev_json = snapshot_path.read_bytes()
                prev_txt = text_path.read_bytes()

                with self.assertRaises(st.StoreError):
                    status.refresh(admin, now=now + 60, read=lambda _name: [])

                self.assertEqual(snapshot_path.read_bytes(), prev_json)
                self.assertEqual(text_path.read_bytes(), prev_txt)
                self.assertEqual(st.read_json(snapshot_path)['text'], 'good status')


class StatusGithubUserTests(unittest.TestCase):
    def test_sources_github_queries_assignment_roles_and_plan_digest_use_github_user(self):
        import om_core as c
        import om_pod_reads as pod_reads
        from om_work import analyst_plans

        src = status.Sources.__new__(status.Sources)
        src._native_halted = False
        src._cached_inputs = None
        src.closed_known = []
        src.closed_missing = 0
        seen_cmds = []

        def fake_command(cmd):
            seen_cmds.append(list(cmd))
            return {'total': 0, 'rows': []}

        src.command = fake_command
        seen_issue_cmds = []
        src.issues = lambda cmd, fields, **kw: (seen_issue_cmds.append(list(cmd)), [])[1]

        with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'), \
                patch.object(status, 'batch_assignment_roles_result',
                             return_value=pod_reads.AssignmentRead(ok=True, roles={}, reason='')) as batch:
            src.closed_issues('2026-12-01')
            src('github')
            src.agent_assignment_roles([], 'app')

        self.assertTrue(any('q=user:alex-dev type:issue state:closed closed:>=2026-12-01' in a for a in seen_cmds[0]))
        self.assertEqual(seen_issue_cmds[0][:5], ['gh', 'search', 'issues', '--owner', 'alex-dev'])
        batch.assert_called_once_with([], 'alex-dev/app')

        plan = types.SimpleNamespace(
            project='app', slug='demo', status_complete=True, touches_complete=True,
            touches=(('alex-dev/app', 5), ('alex/app', 6)),
        )
        fake_read = types.SimpleNamespace(
            _native_call=lambda *_a, **_kw: (0, json.dumps({'data': {
                'r0': {'issue': {'number': 5, 'title': 'Owned', 'state': 'OPEN'}},
                'r1': {'issue': {'number': 6, 'title': 'Foreign', 'state': 'OPEN'}},
            }}), ''),
        )
        with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'), \
                patch.object(c, 'uidgid', return_value=(1000, 1000)), \
                patch.object(analyst_plans, 'read_open_plans', return_value=(plan,)):
            display = status._digest_plans(fake_read, [])
        labels = [label for label, _state in display[0][1]]
        self.assertIn('app#5', labels[0])
        self.assertNotIn('alex-dev/', labels[0])
        self.assertIn('alex/app#6', labels[1])


if __name__ == '__main__':
    unittest.main()
