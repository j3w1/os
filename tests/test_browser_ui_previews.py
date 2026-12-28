"""Mocked local-registry, route, safety and Chromium tests for Previews (#792)."""

import support  # noqa: F401

import ast
import asyncio
import datetime as dt
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import om_core
from om_browser_ui import previews, server
import test_browser_ui as tbu
from test_browser_ui_layout import CHROMIUM, chromium_reason


EDGE = om_core.EDGE_HOST or 'test-gateway'


def setUpModule():
    # The public preview records include gateway routing and health observations.
    gateway = dict(om_core._DEPLOY['gateway'], enabled=True, host=EDGE, lan=om_core.EDGE_LAN or '192.0.2.21')
    unittest.enterModuleContext(patch.object(om_core, '_DEPLOY', dict(om_core._DEPLOY, gateway=gateway)))
    unittest.enterModuleContext(patch.object(om_core, 'EDGE_HOST', EDGE))
    unittest.enterModuleContext(patch.object(om_core, 'EDGE_LAN', gateway['lan']))
    unittest.enterModuleContext(patch.object(om_core, 'HOSTS', dict(om_core.HOSTS, edge=EDGE)))
    unittest.enterModuleContext(patch.object(server, 'KIT_PEERS', (EDGE,)))
    unittest.enterModuleContext(patch.object(server, 'KIT_MACHINES', (om_core.DEV_HOST, EDGE)))


class PreviewHarness(tbu.Harness):
    settings = dict(tbu.SETTINGS, refused_peers={EDGE: ['100.64.0.16']})


def _write_record(folder: pathlib.Path, filename: str, record: dict) -> pathlib.Path:
    path = folder / filename
    path.write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
    return path


def _sample_record(
    ident='ce-preview-smoke',
    *,
    hostname=None,
    project='os',
    kind='ephemeral',
    port=20001,
    access='public',
    ttl_minutes=1440,
    expires_at='2026-12-04T05:18:00+08:00',
    extra=None,
):
    doc = {
        'schema_version': 1,
        'id': ident,
        'project': project,
        'type': kind,
        'target': om_core.DEV_HOST,
        'hostname': hostname or f'{ident}.{om_core.PREVIEW_DOMAIN}',
        'port': port,
        'ttl_minutes': ttl_minutes,
        'health_path': '/healthz',
        'access': access,
        'expires_at': expires_at,
        'command': ['/usr/bin/python3', '-m', 'http.server', '--secret-sentinel-cmd'],
        'working_directory': '.',
        'cwd': f'{om_core.HOME}/dev/secret-sentinel-cwd',
        'root': f'{om_core.HOME}/dev/secret-sentinel-root',
        'writable_paths': ['tmp'],
    }
    if extra:
        doc.update(extra)
    return doc


class PreviewsReaderTests(unittest.TestCase):
    """R1/R2 unit proofs for on-request local registry reading, allowlist validation and 5 s cache."""

    def setUp(self):
        self.now = dt.datetime.fromisoformat('2026-12-03T16:18:00+08:00')

    def test_valid_records_allowlist_and_secret_key_exclusion(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = pathlib.Path(tmp)
            (reg / 'homes').mkdir()  # mirrors /var/lib/om-preview-local/homes
            _write_record(reg, 'example-pr41.json', _sample_record(
                'example-pr41',
                hostname=f'pr-41.{om_core.PREVIEW_DOMAIN}',
                project=om_core.DOMAIN,
                kind='ephemeral',
                port=20014,
                ttl_minutes=240,
                expires_at=(self.now + dt.timedelta(minutes=40)).isoformat(),
            ))
            _write_record(reg, 'signage-canary.json', _sample_record(
                'signage-canary',
                project='om-signage',
                kind='canary',
                port=20022,
                ttl_minutes=10080,
                expires_at=(self.now + dt.timedelta(days=3)).isoformat(),
            ))
            doc = previews.read_registry(reg, now=self.now)

        self.assertEqual(doc['status'], 'ok')
        self.assertTrue(doc['available'])
        self.assertIsNone(doc['reason'])
        self.assertEqual(doc['count'], 2)
        self.assertEqual(doc['running_count'], 2)
        self.assertEqual(doc['expired_count'], 0)
        self.assertEqual(doc['failed'], [])
        self.assertEqual(doc['failed_count'], 0)
        self.assertFalse(doc['truncated'])
        self.assertEqual(doc['omitted'], 0)
        self.assertEqual([item['id'] for item in doc['items']], ['example-pr41', 'signage-canary'])
        allowed = set(previews.ALLOWLIST_KEYS) | {'expired'}
        for item in doc['items']:
            self.assertEqual(set(item), allowed)
            self.assertFalse(item['expired'])
        encoded = json.dumps(doc)
        for forbidden in ('command', 'cwd', 'root', 'writable_paths', 'working_directory',
                          'secret-sentinel-cmd', 'secret-sentinel-cwd', 'secret-sentinel-root'):
            self.assertNotIn(forbidden, encoded)

    def test_expired_old_records_are_retained_and_not_counted_as_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = pathlib.Path(tmp)
            _write_record(reg, 'active-one.json', _sample_record(
                'active-one',
                expires_at=(self.now + dt.timedelta(hours=2)).isoformat(),
            ))
            _write_record(reg, 'just-expired.json', _sample_record(
                'just-expired',
                port=20002,
                expires_at=(self.now - dt.timedelta(seconds=10)).isoformat(),
            ))
            _write_record(reg, 'very-old-expired.json', _sample_record(
                'very-old-expired',
                port=20003,
                expires_at=(self.now - dt.timedelta(days=30)).isoformat(),
            ))
            doc = previews.read_registry(reg, now=self.now)

        self.assertEqual(doc['status'], 'ok')
        self.assertEqual(doc['count'], 3)
        self.assertEqual(doc['running_count'], 1)
        self.assertEqual(doc['expired_count'], 2)
        by_id = {item['id']: item for item in doc['items']}
        self.assertFalse(by_id['active-one']['expired'])
        self.assertTrue(by_id['just-expired']['expired'])
        self.assertTrue(by_id['very-old-expired']['expired'])

    def test_missing_empty_and_symlinked_root_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            missing = previews.read_registry(base / 'does-not-exist', now=self.now)
            self.assertEqual(missing['status'], 'unavailable')
            self.assertFalse(missing['available'])
            self.assertEqual(missing['reason'], 'not collected')
            self.assertEqual(missing['count'], 0)

            empty_dir = base / 'empty'
            empty_dir.mkdir()
            (empty_dir / 'homes').mkdir()
            empty = previews.read_registry(empty_dir, now=self.now)
            self.assertEqual(empty['status'], 'none')
            self.assertTrue(empty['available'])
            self.assertEqual(empty['items'], [])
            self.assertEqual(empty['count'], 0)

            link_dir = base / 'link-reg'
            link_dir.symlink_to(empty_dir)
            linked = previews.read_registry(link_dir, now=self.now)
            self.assertEqual(linked['status'], 'unavailable')
            self.assertFalse(linked['available'])

    def test_safety_symlinks_oversized_malformed_nonregular_fifo_and_invalid_values(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as other:
            reg = pathlib.Path(tmp)
            outside = _write_record(pathlib.Path(other), 'target.json', _sample_record('linked-one'))
            _write_record(reg, 'valid-one.json', _sample_record(
                'valid-one',
                expires_at=(self.now + dt.timedelta(hours=4)).isoformat(),
            ))
            (reg / 'symlink.json').symlink_to(outside)
            (reg / 'oversized.json').write_bytes(b' ' * (previews.MAX_RECORD_BYTES + 1))
            (reg / 'malformed<&".json').write_text('{not valid json', encoding='utf-8')
            (reg / 'non-dict.json').write_text('[1, 2, 3]', encoding='utf-8')
            (reg / 'dir.json').mkdir()
            os.mkfifo(reg / 'pipe.json')  # non-regular FIFO with no writer: must never block
            _write_record(reg, 'reserved-host.json', _sample_record(
                'reserved-host', hostname=f'browser.{om_core.PREVIEW_DOMAIN}',
            ))
            _write_record(reg, 'bad-port.json', _sample_record('bad-port', port=80))
            _write_record(reg, 'bool-port.json', _sample_record('bool-port', extra={'port': True}))
            _write_record(reg, 'bad-access.json', _sample_record('bad-access', access='private'))
            _write_record(reg, 'bad-type.json', _sample_record('bad-type', kind='production'))
            _write_record(reg, 'bad-ttl.json', _sample_record('bad-ttl', ttl_minutes=1))
            _write_record(reg, 'naive-time.json', _sample_record('naive-time', expires_at='2026-12-04T12:00:00'))
            _write_record(reg, 'dup-valid-one.json', _sample_record(
                'valid-one', port=20055, expires_at=(self.now + dt.timedelta(hours=4)).isoformat(),
            ))

            doc = previews.read_registry(reg, now=self.now)

        self.assertEqual(doc['status'], 'attention')
        self.assertTrue(doc['available'])
        self.assertEqual([item['id'] for item in doc['items']], ['valid-one'])
        failed = {entry['name']: entry['reason'] for entry in doc['failed']}
        self.assertEqual(failed['symlink.json'], 'symlink')
        self.assertEqual(failed['oversized.json'], 'oversized')
        self.assertEqual(failed['malformed<&".json'], 'malformed')
        self.assertEqual(failed['non-dict.json'], 'malformed')
        self.assertEqual(failed['dir.json'], 'not a regular file')
        self.assertEqual(failed['pipe.json'], 'not a regular file')
        for name in ('reserved-host.json', 'bad-port.json', 'bool-port.json',
                     'bad-access.json', 'bad-type.json', 'bad-ttl.json', 'naive-time.json'):
            self.assertEqual(failed[name], 'invalid record', name)
        # Either dup-valid-one.json or valid-one.json was read second (sorted: dup-valid-one.json comes first!)
        self.assertEqual(failed['valid-one.json'], 'duplicate id')
        self.assertEqual(doc['failed_count'], len(failed))

    def test_file_limit_truncates_at_200(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = pathlib.Path(tmp)
            for idx in range(previews.MAX_FILES + 5):
                (reg / f'p-{idx:03d}.json').write_text('{', encoding='utf-8')
            doc = previews.read_registry(reg, now=self.now)

        self.assertEqual(doc['status'], 'attention')
        self.assertTrue(doc['truncated'])
        self.assertEqual(doc['omitted'], 5)
        self.assertEqual(doc['failed_count'], previews.MAX_FILES)

    def test_reader_reuses_result_under_five_seconds_and_refreshes_after(self):
        clock = [100.0]
        with tempfile.TemporaryDirectory() as tmp:
            reg = pathlib.Path(tmp)
            _write_record(reg, 'first.json', _sample_record(
                'first', expires_at=(self.now + dt.timedelta(hours=3)).isoformat(),
            ))
            reader = previews.LocalPreviewsReader(reg, monotonic=lambda: clock[0], now=lambda: self.now)

            first = reader.read()
            self.assertEqual([item['id'] for item in first['items']], ['first'])
            first['items'].clear()  # mutating caller copy must not corrupt cache

            _write_record(reg, 'second.json', _sample_record(
                'second', port=20002, expires_at=(self.now + dt.timedelta(hours=3)).isoformat(),
            ))
            clock[0] = 104.9
            cached = reader.read()
            self.assertEqual([item['id'] for item in cached['items']], ['first'])

            clock[0] = 105.0
            fresh = reader.read()
            self.assertEqual([item['id'] for item in fresh['items']], ['first', 'second'])

    def test_cached_snapshot_recomputes_expiry_and_counts_while_keeping_observed_at(self):
        clock = [100.0]
        wall = [self.now]
        with tempfile.TemporaryDirectory() as tmp:
            reg = pathlib.Path(tmp)
            _write_record(reg, 'expiring-soon.json', _sample_record(
                'expiring-soon',
                expires_at=(self.now + dt.timedelta(seconds=1)).isoformat(),
            ))
            reader = previews.LocalPreviewsReader(
                reg, monotonic=lambda: clock[0], now=lambda: wall[0],
            )
            with patch.object(previews, 'read_registry', wraps=previews.read_registry) as spy:
                first = reader.read()
                self.assertEqual(spy.call_count, 1)
                self.assertEqual(first['observed_at'], self.now.isoformat())
                self.assertEqual(first['count'], 1)
                self.assertEqual(first['running_count'], 1)
                self.assertEqual(first['expired_count'], 0)
                self.assertFalse(first['items'][0]['expired'])

                # A new record written on disk stays unread within the 5 s cache window,
                # but the already-cached record flips to expired at the new request time.
                _write_record(reg, 'later-sibling.json', _sample_record(
                    'later-sibling',
                    port=20002,
                    expires_at=(self.now + dt.timedelta(hours=1)).isoformat(),
                ))
                clock[0] = 102.0
                wall[0] = self.now + dt.timedelta(seconds=2)
                second = reader.read()
                self.assertEqual(spy.call_count, 1)
                self.assertEqual(second['observed_at'], self.now.isoformat())
                self.assertEqual([item['id'] for item in second['items']], ['expiring-soon'])
                self.assertEqual(second['count'], 1)
                self.assertEqual(second['running_count'], 0)
                self.assertEqual(second['expired_count'], 1)
                self.assertTrue(second['items'][0]['expired'])

                clock[0] = 105.0
                wall[0] = self.now + dt.timedelta(seconds=5)
                third = reader.read()
                self.assertEqual(spy.call_count, 2)
                self.assertEqual(third['observed_at'], wall[0].isoformat())
                self.assertEqual([item['id'] for item in third['items']], ['expiring-soon', 'later-sibling'])
                self.assertEqual(third['running_count'], 1)
                self.assertEqual(third['expired_count'], 1)

    def test_overflow_timestamp_and_recursion_error_skip_only_corrupt_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = pathlib.Path(tmp)
            _write_record(reg, 'valid-sibling.json', _sample_record(
                'valid-sibling',
                expires_at=(self.now + dt.timedelta(hours=2)).isoformat(),
            ))
            _write_record(reg, 'overflow-max.json', _sample_record(
                'overflow-max',
                port=20002,
                expires_at='9999-12-31T23:59:59-12:00',
            ))
            _write_record(reg, 'overflow-min.json', _sample_record(
                'overflow-min',
                port=20003,
                expires_at='0001-01-01T00:00:00+12:00',
            ))
            doc = previews.read_registry(reg, now=self.now)

        self.assertEqual(doc['status'], 'attention')
        self.assertEqual([item['id'] for item in doc['items']], ['valid-sibling'])
        failed = {entry['name']: entry['reason'] for entry in doc['failed']}
        self.assertEqual(failed['overflow-max.json'], 'invalid record')
        self.assertEqual(failed['overflow-min.json'], 'invalid record')

        with tempfile.TemporaryDirectory() as tmp:
            reg = pathlib.Path(tmp)
            _write_record(reg, 'valid-sibling.json', _sample_record(
                'valid-sibling',
                expires_at=(self.now + dt.timedelta(hours=2)).isoformat(),
            ))
            (reg / 'deep-nested.json').write_text('{"recursion_trigger": true}', encoding='utf-8')
            real_loads = previews.json.loads

            def guarded_loads(text):
                if 'recursion_trigger' in text:
                    raise RecursionError('maximum recursion depth exceeded')
                return real_loads(text)

            with patch.object(previews.json, 'loads', side_effect=guarded_loads):
                doc2 = previews.read_registry(reg, now=self.now)

        self.assertEqual(doc2['status'], 'attention')
        self.assertEqual([item['id'] for item in doc2['items']], ['valid-sibling'])
        failed2 = {entry['name']: entry['reason'] for entry in doc2['failed']}
        self.assertEqual(failed2['deep-nested.json'], 'malformed')

    def test_unicode_long_and_surrogate_failed_filenames_preserve_valid_siblings(self):
        astral_name = ('😀' * 25) + ('a' * 135) + '.json'
        self.assertEqual(len(astral_name.encode('utf-8')), 240)
        with tempfile.TemporaryDirectory() as tmp:
            reg = pathlib.Path(tmp)
            _write_record(reg, 'valid-sibling.json', _sample_record(
                'valid-sibling',
                expires_at=(self.now + dt.timedelta(hours=2)).isoformat(),
            ))
            (reg / astral_name).write_text('{bad', encoding='utf-8')
            raw_path = os.path.join(os.fsencode(reg), b'bad\xff\xfename.json')
            with open(raw_path, 'wb') as handle:
                handle.write(b'{bad')

            doc = previews.read_registry(reg, now=self.now)

        self.assertEqual(doc['status'], 'attention')
        self.assertEqual([item['id'] for item in doc['items']], ['valid-sibling'])
        encoded = json.dumps(doc).encode('utf-8')
        self.assertIn(b'valid-sibling', encoded)
        failed = {entry['name']: entry['reason'] for entry in doc['failed']}
        expected_astral = astral_name[:160]
        self.assertEqual(len(expected_astral), 160)
        self.assertEqual(len(expected_astral.encode('utf-16-le')) // 2, 185)
        self.assertEqual(failed[expected_astral], 'malformed')
        self.assertEqual(failed['bad\ufffd\ufffdname.json'], 'malformed')

    def test_preview_health_identity_matching_stale_expiry_and_missing_storage(self):
        import om_monitor

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            reg = base / 'reg'
            reg.mkdir()
            exp_iso = (self.now + dt.timedelta(hours=4)).isoformat()
            _write_record(reg, 'ok-one.json', _sample_record('ok-one', port=20001, expires_at=exp_iso))
            _write_record(reg, 'reused-id.json', _sample_record('reused-id', port=20002, expires_at=exp_iso))
            _write_record(reg, 'unobserved.json', _sample_record('unobserved', port=20003, expires_at=exp_iso))

            obs_local = (self.now - dt.timedelta(minutes=1)).isoformat()
            obs_edge = (self.now - dt.timedelta(minutes=3)).isoformat()
            storage_path = base / 'monitor-storage.json'
            preview_health = {
                'available': True,
                'status': 'ok',
                'reason': None,
                'observed_at': obs_local,
                'cadence_s': 300,
                'edge_cadence_s': 600,
                'edge_observed_at': obs_edge,
                'items': {
                    'ok-one': {
                        'identity': {
                            'id': 'ok-one', 'project': 'os', 'type': 'ephemeral',
                            'hostname': f'ok-one.{om_core.PREVIEW_DOMAIN}', 'port': 20001,
                            'access': 'public', 'ttl_minutes': 1440,
                            'expires_at': om_core.utc_parse(exp_iso).isoformat(),
                        },
                        'health': {'state': 'healthy', 'reason': None, 'failing_since': None, 'observed_at': obs_edge},
                        'local': {'state': 'active', 'reason': None, 'observed_at': obs_local},
                        'probe': {'status': 'ok', 'code': 200, 'reason': None, 'observed_at': obs_local},
                        'edge': {'state': 'active', 'reason': None, 'observed_at': obs_edge},
                    },
                    'reused-id': {
                        'identity': {
                            'id': 'reused-id', 'project': 'os', 'type': 'ephemeral',
                            'hostname': f'reused-id.{om_core.PREVIEW_DOMAIN}', 'port': 20099,  # stale port!
                            'access': 'public', 'ttl_minutes': 1440,
                            'expires_at': om_core.utc_parse(exp_iso).isoformat(),
                        },
                        'health': {'state': 'healthy', 'reason': None, 'failing_since': None, 'observed_at': obs_edge},
                        'local': {'state': 'active', 'reason': None, 'observed_at': obs_local},
                        'probe': {'status': 'ok', 'code': 200, 'reason': None, 'observed_at': obs_local},
                        'edge': {'state': 'active', 'reason': None, 'observed_at': obs_edge},
                    },
                },
            }
            om_monitor.publish_monitor_storage(
                storage_path, {'/': {'status': 'steady'}}, {'available': False, 'status': 'pending'},
                preview_health=preview_health, sweep_id='sw-test', completed_at=self.now.timestamp() - 60,
            )

            clock = [10.0]
            wall = [self.now]
            reader = previews.LocalPreviewsReader(
                reg, storage_path=storage_path, monotonic=lambda: clock[0], now=lambda: wall[0],
            )
            doc = reader.read()
            by_id = {item['id']: item for item in doc['items']}
            self.assertEqual(by_id['ok-one']['health']['state'], 'healthy')
            self.assertEqual(by_id['ok-one']['local']['state'], 'active')
            self.assertEqual(by_id['ok-one']['edge']['state'], 'active')
            # Reused id with mismatched port MUST NOT inherit healthy.
            self.assertEqual(by_id['reused-id']['health']['state'], 'unknown')
            self.assertEqual(by_id['reused-id']['local']['state'], 'unknown')
            self.assertEqual(by_id['reused-id']['edge']['state'], 'unknown')
            # Unobserved preview is unknown (never registry-only healthy).
            self.assertEqual(by_id['unobserved']['health']['state'], 'unknown')

            # Advance wall clock past 2 * cadence_s (11 min): local & probe become stale, edge (13 min > 20 min? no) still fresh -> overall stale.
            clock[0] = 11.0  # still inside 5 s cache: staleness MUST still recompute at request time!
            wall[0] = self.now + dt.timedelta(minutes=11)
            stale_doc = reader.read()
            ok_stale = {item['id']: item for item in stale_doc['items']}['ok-one']
            self.assertEqual(ok_stale['local']['state'], 'stale')
            self.assertEqual(ok_stale['probe']['status'], 'stale')
            self.assertEqual(ok_stale['edge']['state'], 'active')
            self.assertEqual(ok_stale['health']['state'], 'stale')

            # Missing or symlinked monitor-storage.json -> all unknown, never healthy.
            missing_reader = previews.LocalPreviewsReader(
                reg, storage_path=base / 'no-storage.json', monotonic=lambda: 10.0, now=lambda: self.now,
            )
            miss_doc = missing_reader.read()
            self.assertEqual(miss_doc['health_status'], 'unavailable')
            for item in miss_doc['items']:
                self.assertEqual(item['health']['state'], 'unknown')

            sym_path = base / 'sym-storage.json'
            sym_path.symlink_to(storage_path)
            sym_doc = previews.read_preview_health(sym_path, now=self.now)
            self.assertFalse(sym_doc['available'])
            self.assertEqual(sym_doc['reason'], 'symlink')


class NoCollectorTests(PreviewHarness):
    """PoD#3 negative proofs: no reads without a request, no timers/threads/subprocesses in feature."""

    async def test_no_previews_page_open_never_reads_registry(self):
        cookie, csrf = await self.session()
        self.facade.om_now = AsyncMock(return_value={
            'work': [], 'releases': [], 'agents': [], 'steps': [], 'build': [],
        })
        forbidden_reg = pathlib.Path(self.tmp) / 'forbidden-registry'
        with (patch.object(previews, 'LOCAL_REG', forbidden_reg),
              patch.object(previews, 'read_registry',
                           side_effect=AssertionError('registry must not be read')) as spy):
            self.assertEqual((await self.call('GET', '/', cookie=cookie))[0], 200)
            self.assertEqual((await self.api('GET', '/api/status', cookie=cookie, csrf=csrf))[0], 200)
            self.assertEqual((await self.api('GET', '/api/om?view=now', cookie=cookie, csrf=csrf))[0], 200)
            spy.assert_not_called()

    def test_feature_source_has_no_collector_timer_thread_or_subprocess(self):
        reader_src = (support.ROOT / 'kit/lib/om_browser_ui/previews.py').read_text(encoding='utf-8')
        tree = ast.parse(reader_src)
        imported = set()
        names = set()
        code_strings = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split('.')[0])
            elif isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
        # Collect non-docstring string constants to make sure no command/sudo/ssh/snapshot path lives in code.
        docstrings = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant):
                    docstrings.add(id(node.body[0].value))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
                code_strings.append(node.value)
        self.assertTrue(imported.isdisjoint({'subprocess', 'threading', 'asyncio', 'socket', 'multiprocessing'}))
        self.assertTrue(names.isdisjoint({'Popen', 'Thread', 'Timer', 'create_task', 'preview_inputs'}))
        joined_strings = '\n'.join(code_strings)
        for forbidden in ('sudo', 'ssh', 'preview_inputs', 'previews.json'):
            self.assertNotIn(forbidden, joined_strings)

        js_src = (support.ROOT / 'kit/browser/ui/static/om-previews.js').read_text(encoding='utf-8')
        for forbidden in ('setTimeout', 'EventSource', 'WebSocket',
                          'TLS 64d', 'crash log', 'Answered OK',
                          'route published', 'wbTabs'):
            self.assertNotIn(forbidden, js_src)
        self.assertNotRegex(js_src, r'fixture|OM_UI_V3')


class PreviewsRoutes(PreviewHarness):
    """Normal browser route, auth, method, cache and status boundary tests."""

    async def test_list_and_detail_serve_the_same_mounted_page(self):
        for path in ('/previews', '/previews/example-pr41'):
            with self.subTest(path=path):
                status, _, page = await self.call('GET', path)
                self.assertEqual(status, 200)
                self.assertEqual(page.count(b'<div class="vp" data-page-root>'), 1)
                self.assertIn(b'data-om-mount="previews-page"', page)
                self.assertRegex(page, rb'<link rel="stylesheet" href="/static/[0-9a-f]+/app/om-previews.css">')
                self.assertRegex(page, rb'<script type="module" src="/static/[0-9a-f]+/app/om-previews.js">')
                self.assertEqual((await self.call('POST', path))[0], 405)
        for path in ('/previews/Not-An-Id', '/previews/first/second'):
            with self.subTest(path=path):
                self.assertEqual((await self.call('GET', path))[0], 404)

    async def test_api_requires_session_csrf_and_reuses_under_five_seconds(self):
        cookie, csrf = await self.session()
        now = dt.datetime.fromisoformat('2026-12-03T16:18:00+08:00')
        with tempfile.TemporaryDirectory() as tmp:
            reg = pathlib.Path(tmp)
            _write_record(reg, 'local-preview.json', _sample_record(
                'local-preview',
                expires_at=(now + dt.timedelta(hours=5)).isoformat(),
            ))
            clock = [50.0]
            wall = [now]
            _write_record(reg, 'expiring-in-cache.json', _sample_record(
                'expiring-in-cache',
                port=20002,
                expires_at=(now + dt.timedelta(seconds=1)).isoformat(),
            ))
            with (patch.object(previews, 'LOCAL_REG', reg),
                  patch.object(previews, 'CLOCK', side_effect=lambda: clock[0]),
                  patch.object(previews.om_core, 'iso_now', side_effect=lambda: wall[0]),
                  patch.object(previews, 'read_registry', wraps=previews.read_registry) as spy):
                self.assertEqual((await self.call('GET', '/api/previews'))[0], 403)
                self.assertEqual((await self.call('GET', '/api/previews', cookie=cookie, csrf='wrong'))[0], 403)
                self.assertEqual((await self.api('POST', '/api/previews', {}, cookie=cookie, csrf=csrf))[0], 405)
                spy.assert_not_called()

                status, headers, data = await self.api('GET', '/api/previews', cookie=cookie, csrf=csrf)
                self.assertEqual(status, 200)
                self.assertEqual(headers['cache-control'], ['no-store'])
                self.assertTrue(data['ok'])
                self.assertEqual(data['status'], 'ok')
                self.assertEqual(data['observed_at'], now.isoformat())
                self.assertEqual(data['count'], 2)
                self.assertEqual(data['running_count'], 2)
                self.assertEqual(data['expired_count'], 0)
                self.assertEqual([item['id'] for item in data['items']], ['expiring-in-cache', 'local-preview'])
                self.assertEqual(spy.call_count, 1)

                clock[0] = 52.0
                wall[0] = now + dt.timedelta(seconds=2)
                status2, _, data2 = await self.api('GET', '/api/previews', cookie=cookie, csrf=csrf)
                self.assertEqual(status2, 200)
                self.assertEqual(data2['observed_at'], now.isoformat())
                self.assertEqual(data2['count'], 2)
                self.assertEqual(data2['running_count'], 1)
                self.assertEqual(data2['expired_count'], 1)
                by_id = {item['id']: item for item in data2['items']}
                self.assertTrue(by_id['expiring-in-cache']['expired'])
                self.assertFalse(by_id['local-preview']['expired'])
                self.assertEqual(spy.call_count, 1)

                clock[0] = 55.1
                wall[0] = now + dt.timedelta(seconds=6)
                status3, _, data3 = await self.api('GET', '/api/previews', cookie=cookie, csrf=csrf)
                self.assertEqual(status3, 200)
                self.assertEqual(data3['observed_at'], wall[0].isoformat())
                self.assertEqual(spy.call_count, 2)

    async def test_missing_registry_returns_unavailable_not_collected(self):
        cookie, csrf = await self.session()
        missing = pathlib.Path(self.tmp) / 'no-such-registry'
        with patch.object(previews, 'LOCAL_REG', missing):
            status, headers, data = await self.api('GET', '/api/previews', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(headers['cache-control'], ['no-store'])
        self.assertTrue(data['ok'])
        self.assertEqual(data['status'], 'unavailable')
        self.assertFalse(data['available'])
        self.assertEqual(data['reason'], 'not collected')

@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class PreviewsChromium(PreviewHarness):
    """Guarded live Chromium proof over real local-registry directories and the private site server."""

    async def run_scenario(self, scenario):
        cookie, _ = await self.session()
        working_count = 9 if scenario == 'gap-top-bar' else 1
        self.facade.om_now = AsyncMock(return_value={
            'work': [], 'releases': [],
            'agents': [{'node': f'agent-{idx}', 'status': 'working'} for idx in range(working_count)],
            'steps': [], 'build': [],
        })
        fixture = json.loads((support.ROOT / 'tests/fixtures/ui-v3/fixtures.json').read_text())['previews']
        # Keep the registry routes used by previews.mjs with the matching lifetimes and ports.
        items = {row['id']: row for row in fixture['items']}
        rows = [
            dict(items['preview-1'], id='ce-preview-smoke', hostname=f'ce-preview-smoke.{om_core.PREVIEW_DOMAIN}', project='os'),
            dict(items['preview-2'], id='app-pr41', hostname=f'pr-41.{om_core.PREVIEW_DOMAIN}', project=om_core.DOMAIN),
            dict(items['preview-3'], hostname=f'app3.{om_core.PREVIEW_DOMAIN}'),
            dict(items['preview-4'], hostname=f'app4.{om_core.PREVIEW_DOMAIN}'),
        ]
        fixture_now = dt.datetime.fromisoformat(fixture['clock'])
        now = dt.datetime.fromisoformat('2026-12-03T16:18:00+08:00')
        # The selection fixture fills the shared bar and tabs.
        selection = scenario == 'selection'
        board_calls = 0
        track_board_ticks = scenario in ('behavior', 'slow-refresh')

        async def om_board_reply(*_args, **_kwargs):
            nonlocal board_calls
            board_calls += 1
            return {
                'work': [{'id': f'work-{idx}', 'status': 'working'} for idx in range(29)] if selection else [],
                'agents': [{'node': f'agent-{idx}', 'status': 'working'} for idx in range(8 if selection else working_count)],
                'steps': [
                    {'id': f'step-{idx}', 'title': 'Fixture step', 'status': 'open',
                     'parts': [{'kind': 'instruction', 'text': 'Check the preview.'}]}
                    for idx in range(2 if selection else 0)
                ],
                'build': [{
                    'needs_you': {'coverage': 'complete', 'cards': []},
                    'shipped_14d': [{'date': now.date().isoformat(), 'dev': 7, 'train': 0}] if selection else [],
                    'usage': {'providers': [{'provider': 'claude', 'used_percent': 41}]} if selection else None,
                    'system_count': board_calls if track_board_ticks else (1 if selection else None),
                    'previews_count': len(rows) if selection else 2,
                }],
            }

        self.facade.om_board = AsyncMock(side_effect=om_board_reply)

        def fixture_record(row):
            remaining = dt.datetime.fromisoformat(row['expires_at']) - fixture_now
            return _sample_record(extra={**row, 'expires_at': (now + remaining).isoformat()})

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            reg_available = base / 'available'
            reg_available.mkdir()
            for row in rows[:2]:
                _write_record(reg_available, f"{row['id']}.json", fixture_record(row))

            reg_selection = base / 'selection'
            reg_selection.mkdir()
            for row in rows:
                _write_record(reg_selection, f"{row['id']}.json", fixture_record(row))

            reg_attention = base / 'attention'
            reg_attention.mkdir()
            outside = _write_record(base, 'outside.json', _sample_record('outside-link'))
            _write_record(reg_attention, f"{rows[0]['id']}.json", fixture_record(rows[0]))
            _write_record(reg_attention, 'old-expired.json', _sample_record(
                'old-expired',
                hostname=f'old-expired.{om_core.PREVIEW_DOMAIN}',
                project='om-signage',
                kind='canary',
                port=20022,
                ttl_minutes=1440,
                expires_at=(now - dt.timedelta(days=2)).isoformat(),
            ))
            (reg_attention / 'linked.json').symlink_to(outside)
            (reg_attention / 'huge.json').write_bytes(b'x' * (previews.MAX_RECORD_BYTES + 1))
            (reg_attention / 'bad<&".json').write_text('{bad', encoding='utf-8')
            astral_name = ('😀' * 25) + ('a' * 135) + '.json'
            (reg_attention / astral_name).write_text('{bad', encoding='utf-8')
            with open(os.path.join(os.fsencode(reg_attention), b'bad\xffname.json'), 'wb') as handle:
                handle.write(b'{bad')

            reg_boundary = base / 'boundary'
            reg_boundary.mkdir()
            max_id = om_core.name('p' + '0123456789' * 3 + 'abcdefghi', om_core.SLUG)
            max_host = 'h' + '0123456789' * 6 + f'ab.{om_core.PREVIEW_DOMAIN}'
            self.assertEqual(om_core.preview_hostname(max_host), max_host)
            max_project = om_core.name('Repo' + '0123456789' * 7 + 'abcdef', om_core.REPO)
            self.assertEqual((len(max_id), len(max_host.partition('.')[0]), len(max_project)), (40, 63, 80))
            _write_record(reg_boundary, f'{max_id}.json', _sample_record(
                max_id,
                hostname=max_host,
                project=max_project,
                kind='ephemeral',
                port=20014,
                ttl_minutes=240,
                expires_at=(now + dt.timedelta(minutes=40)).isoformat(),
            ))
            _write_record(reg_boundary, f"{rows[1]['id']}.json", fixture_record(rows[1]))

            reg_empty = base / 'empty'
            reg_empty.mkdir()
            reg_missing = base / 'missing-folder'

            import om_monitor
            obs_local = (now - dt.timedelta(minutes=1)).isoformat()
            obs_edge = (now - dt.timedelta(minutes=3)).isoformat()
            fail_since = (now - dt.timedelta(minutes=2)).isoformat()
            rec_by_id = {r['id']: fixture_record(r) for r in rows[:2]}
            rec_pr41 = rec_by_id['app-pr41']
            rec_smoke = rec_by_id['ce-preview-smoke']
            storage_available = base / 'monitor-storage-available.json'
            om_monitor.publish_monitor_storage(
                storage_available,
                {'/': {'status': 'steady'}},
                {'available': False, 'status': 'pending'},
                preview_health={
                    'available': True, 'status': 'ok', 'reason': None,
                    'observed_at': obs_local, 'cadence_s': 300, 'edge_cadence_s': 600,
                    'edge_observed_at': obs_edge,
                    'items': {
                        rec_pr41['id']: {
                            'identity': {
                                'id': rec_pr41['id'], 'project': rec_pr41['project'], 'type': rec_pr41['type'],
                                'hostname': rec_pr41['hostname'], 'port': rec_pr41['port'],
                                'access': rec_pr41['access'], 'ttl_minutes': rec_pr41['ttl_minutes'],
                                'expires_at': om_core.utc_parse(rec_pr41['expires_at']).isoformat(),
                            },
                            'health': {'state': 'healthy', 'reason': None, 'failing_since': None, 'observed_at': obs_edge},
                            'local': {'state': 'active', 'reason': None, 'observed_at': obs_local},
                            'probe': {'status': 'ok', 'code': 200, 'reason': None, 'observed_at': obs_local},
                            'edge': {'state': 'active', 'reason': None, 'observed_at': obs_edge},
                        },
                        rec_smoke['id']: {
                            'identity': {
                                'id': rec_smoke['id'], 'project': rec_smoke['project'], 'type': rec_smoke['type'],
                                'hostname': rec_smoke['hostname'], 'port': rec_smoke['port'],
                                'access': rec_smoke['access'], 'ttl_minutes': rec_smoke['ttl_minutes'],
                                'expires_at': om_core.utc_parse(rec_smoke['expires_at']).isoformat(),
                            },
                            'health': {'state': 'failing', 'reason': 'http_502', 'failing_since': fail_since, 'observed_at': obs_edge},
                            'local': {'state': 'active', 'reason': None, 'observed_at': obs_local},
                            'probe': {'status': 'failed', 'code': 502, 'reason': 'http_502', 'observed_at': obs_local},
                            'edge': {'state': 'active', 'reason': None, 'observed_at': obs_edge},
                        },
                    },
                },
                sweep_id='sw-ui-avail',
                completed_at=now.timestamp() - 60,
            )

            stale_obs = (now - dt.timedelta(minutes=25)).isoformat()
            storage_attention = base / 'monitor-storage-attention.json'
            om_monitor.publish_monitor_storage(
                storage_attention,
                {'/': {'status': 'steady'}},
                {'available': False, 'status': 'pending'},
                preview_health={
                    'available': True, 'status': 'ok', 'reason': None,
                    'observed_at': stale_obs, 'cadence_s': 300, 'edge_cadence_s': 600,
                    'edge_observed_at': stale_obs,
                    'items': {
                        rec_smoke['id']: {
                            'identity': {
                                'id': rec_smoke['id'], 'project': rec_smoke['project'], 'type': rec_smoke['type'],
                                'hostname': rec_smoke['hostname'], 'port': rec_smoke['port'],
                                'access': rec_smoke['access'], 'ttl_minutes': rec_smoke['ttl_minutes'],
                                'expires_at': om_core.utc_parse(rec_smoke['expires_at']).isoformat(),
                            },
                            'health': {'state': 'healthy', 'reason': None, 'failing_since': None, 'observed_at': stale_obs},
                            'local': {'state': 'active', 'reason': None, 'observed_at': stale_obs},
                            'probe': {'status': 'ok', 'code': 200, 'reason': None, 'observed_at': stale_obs},
                            'edge': {'state': 'active', 'reason': None, 'observed_at': stale_obs},
                        },
                    },
                },
                sweep_id='sw-ui-stale',
                completed_at=now.timestamp() - 1500,
            )

            storage_missing = base / 'missing-storage.json'
            initial_reg = (
                reg_boundary if scenario == 'boundary'
                else reg_selection if scenario == 'selection'
                else reg_available
            )
            initial_storage = storage_missing if scenario in ('boundary', 'selection') else storage_available
            states = (
                iter(((reg_available, storage_available), (reg_attention, storage_attention),
                      (reg_empty, storage_missing), (reg_missing, storage_missing)))
                if scenario in ('behavior', 'slow-refresh') else None
            )
            current_pair = [(initial_reg, initial_storage)]
            read_registry = previews.read_registry
            frame_order = {row['id']: idx for idx, row in enumerate(rows)}

            def read_frame_registry(*args, **kwargs):
                snapshot = read_registry(*args, **kwargs)
                if scenario == 'selection':
                    # Use the pinned sample order. Other scenarios exercise the real registry order.
                    snapshot['items'].sort(key=lambda item: frame_order[item['id']])
                return snapshot

            def next_pair_for_api():
                if states is not None:
                    current_pair[0] = next(states, (reg_missing, storage_missing))
                return current_pair[0]

            async def forward(reader, writer):
                try:
                    first, *lines = (await reader.readuntil(b'\r\n\r\n')).decode('iso-8859-1').split('\r\n')
                    method, target, _ = first.split()
                    headers = {key.lower(): value.strip() for line in lines if line
                               for key, _, value in [line.partition(':')]}
                    if target == '/api/previews':
                        reg_next, storage_next = next_pair_for_api()
                        previews.LOCAL_REG = reg_next
                        previews.MONITOR_STORAGE_PATH = storage_next
                    status, response, body = await self.call(
                        method, target, cookie=cookie, csrf=headers.get('x-om-csrf'),
                    )
                    writer.write(f'HTTP/1.1 {status} Test\r\nConnection: close\r\n'.encode())
                    for name, values in response.items():
                        if name not in ('connection', 'set-cookie'):
                            for value in values:
                                writer.write(f'{name}: {value}\r\n'.encode('iso-8859-1'))
                    writer.write(b'\r\n' + body)
                    await writer.drain()
                except asyncio.IncompleteReadError as error:
                    if error.partial:
                        raise
                finally:
                    writer.close()
                    await writer.wait_closed()

            async with await asyncio.start_server(forward, '127.0.0.1', 0) as transport:
                origin = 'http://127.0.0.1:' + str(transport.sockets[0].getsockname()[1])
                with (patch.object(previews, 'LOCAL_REG', initial_reg),
                      patch.object(previews, 'MONITOR_STORAGE_PATH', initial_storage),
                      patch.object(previews, 'read_registry', side_effect=read_frame_registry),
                      patch.object(previews.om_core, 'iso_now', return_value=now),
                      patch.object(server.om_core, 'TIME_ZONE', 'Asia/Shanghai')):
                    proc = await asyncio.create_subprocess_exec(
                        'node', 'tests/ui/previews.mjs', origin, scenario, om_core.PREVIEW_DOMAIN, om_core.DOMAIN,
                        cwd=support.ROOT,
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                        env={**os.environ, 'HOME': str(self.tmp), 'MODULES': str(chromium_reason()[0]),
                             'CHROMIUM': str(CHROMIUM)},
                    )
                    try:
                        stdout, stderr = await asyncio.wait_for(proc.communicate(), 60)
                    finally:
                        if proc.returncode is None:
                            proc.kill()
                            await proc.wait()
                self.assertEqual(proc.returncode, 0, (stderr or stdout).decode())

    async def test_wide_layout_alignment_and_controls(self):
        await self.run_scenario('wide')

    async def test_middle_layout_alignment_and_controls(self):
        await self.run_scenario('middle')

    async def test_narrow_layout_alignment_and_controls(self):
        await self.run_scenario('narrow')

    async def test_details_automatic_refresh_safety_expired_empty_and_unavailable(self):
        await self.run_scenario('behavior')

    async def test_slow_refresh_waits_for_status_to_settle(self):
        await self.run_scenario('slow-refresh')

    async def test_first_paint_waits_for_the_page_stylesheet(self):
        await self.run_scenario('first-paint')

    async def test_boundary_lengths_wrap_without_clipping(self):
        await self.run_scenario('boundary')


    async def test_frame_gap_g7_only_shared_preview_status(self):
        await self.run_scenario('gap-top-bar')

    async def test_frame_gap_g8_no_preview_toolbar(self):
        await self.run_scenario('gap-toolbar')

    async def test_frame_gap_g9_cards_and_collapsed_technical_details(self):
        await self.run_scenario('gap-details')


    async def test_selected_preview_and_drawer_on_compact_and_desktop(self):
        await self.run_scenario('selection')


if __name__ == '__main__':
    unittest.main()
