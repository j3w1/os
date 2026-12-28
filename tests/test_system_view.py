"""Mocked on-request System/Machine readers, R3 mountinfo gate, R4 findings reader, coalescing and API guard tests (#791).

These tests use fakes and mocked fixtures only. Live R3 sandbox proof inside the installed
om-browser-controller.service runs separately at the first dev install after merge.
"""
import support  # noqa: F401

import asyncio
import datetime as dt
import errno
import functools
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import om_browser_instances as instances
import om_core
import om_monitor
import test_browser_ui as browser
from om_browser_ui import previews, server, settings as ui_settings, system_view
from test_browser_ui_layout import chromium_reason

_, CHROMIUM_SKIP = chromium_reason()
DEV_BIND = str(om_core.HOME / 'dev')
HOME_FS_BIND = DEV_BIND.removeprefix('/home')
# Online and offline peers are separate cases even with a shorter configured inventory.
ROSTER = om_core.WORKSTATIONS if len(om_core.WORKSTATIONS) >= 2 else ('client-a', 'client-b')
FIRST, SECOND = ROSTER[:2]


def _fresh(module):
    """Build import-time inventory without reloading modules shared with the UI harness."""
    fresh = importlib.util.module_from_spec(module.__spec__)
    module.__spec__.loader.exec_module(fresh)
    return fresh


def _gateway_view(case):
    host = om_core.EDGE_HOST or 'gateway-fixture'
    case.enterContext(patch.dict(om_core._DEPLOY['gateway'], enabled=True, host=host))
    case.enterContext(patch.dict(om_core.HOSTS, edge=host))
    case.enterContext(patch.multiple(om_core, EDGE_HOST=host, WORKSTATIONS=ROSTER))
    return _fresh(system_view)


def _vfs(total_gib, free_gib, frsize=4096):
    blocks = int((total_gib * (1024 ** 3)) // frsize)
    bavail = int((free_gib * (1024 ** 3)) // frsize)
    return SimpleNamespace(f_blocks=blocks, f_bavail=bavail, f_frsize=frsize)


def _om_doc(now, *, include_releases=True, working=3):
    return {
        'schema': 'ce-om-projection/v1',
        'generated_at': now,
        'max_age_s': 600,
        'board': {
            'agents': [
                {'node': 'a', 'status': 'working'},
                {'node': 'b', 'status': 'idle'},
                *[{'node': f'w{i}', 'status': 'working'} for i in range(max(0, working - 1))],
            ] if working else [{'node': 'b', 'status': 'idle'}],
            'releases': [
                {'id': 'dev', 'product': 'OS', 'version': '5.0.208'},
                {'id': 'edge', 'product': 'OS', 'version': '5.0.206'},
            ] if include_releases else [],
            'build': [{
                'stale': False,
                'release_rows': [
                    {'id': 'omctl:5.0.208', 'product': 'OS', 'version': '5.0.208', 'date': '2026-12-05', 'dev': 'now', 'edge': None},
                    {'id': 'omctl:5.0.206', 'product': 'OS', 'version': '5.0.206', 'date': '2026-12-03', 'dev': None, 'edge': 'now'},
                    {'id': 'orca:1.12.1', 'product': 'Orca', 'version': '1.12.1', 'date': '2026-12-01', 'dev': 'now', 'edge': 'n/a'},
                ] if include_releases else [],
            }],
        },
        'now': {
            'agents': [{'node': f'w{i}', 'status': 'working'} for i in range(working)] + [{'node': 'idle1', 'status': 'idle'}],
        },
    }


def _findings_doc(completed_at, items, *, complete=True, incomplete=False, reason='', omitted=0, interval_s=300):
    doc = {
        'schema': system_view.FINDINGS_SCHEMA,
        'sweep_id': 'sw-test',
        'completed_at': completed_at,
        'sweep_at': om_monitor.iso(completed_at),
        'interval_s': interval_s,
        'complete': complete,
        'incomplete': incomplete,
        'omitted': omitted,
        'total': len(items) + omitted,
        'items': items,
    }
    if reason:
        doc['reason'] = reason
    return doc


class LocalProcReadTests(unittest.TestCase):
    def test_boot_usage_below_marks_matches_monitor_verdict_and_shown_percentage(self):
        for free_blocks, want in ((2001, ('PASS', 79.9)), (501, ('WARN', 94.9))):
            with self.subTest(free_blocks=free_blocks):
                vfs = SimpleNamespace(f_blocks=10000, f_bavail=free_blocks, f_frsize=4096)
                statvfs = Mock(return_value=vfs)
                point = system_view._statvfs_disk('/boot', '/boot', statvfs=statvfs)
                stored, = om_monitor.collect_disk_usage(('/boot',), statvfs=statvfs,
                    stat=lambda _: SimpleNamespace(st_dev=5))['findings']
                self.assertEqual((point['level'], point['used_percent']), want)
                self.assertEqual(stored['level'], point['level'])
                self.assertTrue(stored['detail'].startswith(f"{point['used_percent']:.1f}% used"))

    def test_memory_reads_meminfo_without_exposing_swap(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = pathlib.Path(tmp)
            (proc / 'meminfo').write_text(
                'MemTotal: 65011712 kB\nMemFree: 20971520 kB\nMemAvailable: 39845888 kB\n'
                'Buffers: 1048576 kB\nCached: 16777216 kB\nSwapTotal: 8388608 kB\nSwapFree: 8388608 kB\n'
            )
            mem = system_view.read_memory(proc)
        self.assertTrue(mem['checked'])
        self.assertEqual(mem['memory_bytes']['MemTotal'], 65011712 * 1024)
        self.assertEqual(mem['memory_bytes']['MemAvailable'], 39845888 * 1024)
        self.assertNotIn('swap', repr(mem).lower())

    def test_memory_refused_or_missing_reports_not_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = pathlib.Path(tmp)
            self.assertEqual(system_view.read_memory(proc), {'checked': False, 'memory_bytes': None})
            (proc / 'meminfo').write_text('MemTotal: 1000 kB\n')
            with patch('builtins.open', side_effect=PermissionError('sandbox refused')):
                self.assertEqual(system_view.read_memory(proc), {'checked': False, 'memory_bytes': None})

    def test_pressure_and_load_handle_missing_individual_pressure_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = pathlib.Path(tmp)
            (proc / 'pressure').mkdir()
            (proc / 'pressure' / 'cpu').write_text('some avg10=1.00 avg60=4.50 avg300=1.00 total=3\n')
            (proc / 'pressure' / 'memory').write_text(
                'some avg10=1.00 avg60=1.25 avg300=1.00 total=4\n'
                'full avg10=0.00 avg60=0.40 avg300=0.00 total=2\n'
            )
            # io intentionally missing to cover R3 missing pressure file case
            (proc / 'loadavg').write_text('0.17 0.38 1.34 1/37 34\n')
            psi = system_view.read_pressure(proc)
            load = system_view.read_load(proc)
        self.assertEqual(psi['cpu'], {'checked': True, 'some_avg60': 4.5, 'full_avg60': None})
        self.assertEqual(psi['memory'], {'checked': True, 'some_avg60': 1.25, 'full_avg60': 0.4})
        self.assertEqual(psi['io'], {'checked': False, 'some_avg60': None, 'full_avg60': None})
        self.assertEqual(load, {'checked': True, 'values': [0.17, 0.38, 1.34]})

    def test_load_refused_reports_not_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = pathlib.Path(tmp)
            with patch('builtins.open', side_effect=PermissionError('denied')):
                self.assertEqual(system_view.read_load(proc), {'checked': False, 'values': None})


class DiskMountinfoGateTests(unittest.TestCase):
    def _write_mountinfo(self, proc: pathlib.Path, content: str):
        (proc / 'self').mkdir(parents=True, exist_ok=True)
        (proc / 'self' / 'mountinfo').write_text(content)

    def test_r3_case_a_separate_home_filesystem_reads_bind_never_tmpfs_home(self):
        own_fs_home = str(om_core.HOME) if system_view._home_own_fs_root() else f'/home/{om_core.OWNER}'
        dev_bind = f'{own_fs_home}/dev'
        home_fs_bind = dev_bind.removeprefix('/home')
        mountinfo = (
            '28 1 259:2 / / rw,relatime shared:1 - ext4 /dev/nvme0n1p2 rw\n'
            '44 28 259:1 / /boot rw,relatime shared:2 - vfat /dev/nvme0n1p1 rw\n'
            '88 28 0:51 / /home ro,nosuid,nodev - tmpfs tmpfs ro,mode=755\n'
            f'89 88 259:9 {home_fs_bind} {dev_bind} ro,relatime - ext4 /dev/sdb1 rw\n'
        )
        seen_paths = []

        def fake_statvfs(path):
            seen_paths.append(path)
            if path == '/':
                return _vfs(80, 14)   # 82.5% -> WARN
            if path == '/boot':
                return _vfs(1, 0.95)  # 5.0% -> PASS
            if path == dev_bind:
                return _vfs(600, 24)  # 96.0% -> FAIL
            raise AssertionError(f'unexpected statvfs path: {path}')

        snap = dict(system_view.om_settings.core_snapshot(), home=own_fs_home)
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(system_view.om_settings, 'core_snapshot', return_value=snap):
            proc = pathlib.Path(tmp)
            self._write_mountinfo(proc, mountinfo)
            disks = system_view.read_disks(proc, statvfs=fake_statvfs)

        self.assertNotIn('/home', seen_paths)
        self.assertIn(dev_bind, seen_paths)
        self.assertEqual(disks['/']['status'], 'ok')
        self.assertEqual(disks['/']['level'], 'WARN')
        self.assertEqual(disks['/boot']['status'], 'ok')
        self.assertEqual(disks['/boot']['level'], 'PASS')
        self.assertEqual(disks['/home']['status'], 'ok')
        self.assertEqual(disks['/home']['level'], 'FAIL')
        self.assertGreaterEqual(disks['/home']['used_percent'], 95.0)

    def test_r3_case_b_home_part_of_root_uses_dynamic_device_match(self):
        # Arbitrary major:minor 253:42 proves no hardcoded host device numbers.
        mountinfo = (
            '28 1 253:42 / / rw,relatime - ext4 /dev/mapper/root rw\n'
            '44 28 253:1 / /boot rw,relatime - ext4 /dev/vda1 rw\n'
            '88 28 0:51 / /home ro - tmpfs tmpfs ro\n'
            f'89 88 253:42 {DEV_BIND} {DEV_BIND} ro,relatime - ext4 /dev/mapper/root rw\n'
        )
        seen_paths = []

        def fake_statvfs(path):
            seen_paths.append(path)
            return _vfs(100, 60)

        with tempfile.TemporaryDirectory() as tmp:
            proc = pathlib.Path(tmp)
            self._write_mountinfo(proc, mountinfo)
            disks = system_view.read_disks(proc, statvfs=fake_statvfs)

        self.assertEqual(seen_paths, ['/', '/boot'])
        self.assertEqual(disks['/home'], {'status': 'part_of_root', 'mount': '/home'})

    def test_r3_case_c_missing_tmpfs_or_mismatched_bind_reports_not_collected(self):
        own_fs_home = str(om_core.HOME) if system_view._home_own_fs_root() else f'/home/{om_core.OWNER}'
        dev_bind = f'{own_fs_home}/dev'
        home_fs_bind = dev_bind.removeprefix('/home')
        cases = {
            'missing_bind': '28 1 259:2 / / rw - ext4 /dev/sda2 rw\n88 28 0:51 / /home ro - tmpfs tmpfs ro\n',
            'tmpfs_bind': (
                '28 1 259:2 / / rw - ext4 /dev/sda2 rw\n'
                f'89 88 0:51 {home_fs_bind} {dev_bind} ro - tmpfs tmpfs ro\n'
            ),
            'wrong_root': (
                '28 1 259:2 / / rw - ext4 /dev/sda2 rw\n'
                f'89 88 259:9 /other/path {dev_bind} ro - ext4 /dev/sdb1 rw\n'
            ),
            'mismatched_dev_for_home_on_root': (
                '28 1 259:2 / / rw - ext4 /dev/sda2 rw\n'
                f'89 88 259:9 {dev_bind} {dev_bind} ro - ext4 /dev/sdb1 rw\n'
            ),
        }
        snap = dict(system_view.om_settings.core_snapshot(), home=own_fs_home)
        for label, mountinfo in cases.items():
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(system_view.om_settings, 'core_snapshot', return_value=snap):
                proc = pathlib.Path(tmp)
                self._write_mountinfo(proc, mountinfo)
                seen = []
                disks = system_view.read_disks(proc, statvfs=lambda p: (seen.append(p), _vfs(50, 30))[1])
                self.assertEqual(seen, ['/', '/boot'])
                self.assertEqual(disks['/home'], {'status': 'not_collected', 'mount': '/home'})

    def test_r3_refused_statvfs_only_marks_that_mount_not_checked(self):
        own_fs_home = str(om_core.HOME) if system_view._home_own_fs_root() else f'/home/{om_core.OWNER}'
        dev_bind = f'{own_fs_home}/dev'
        home_fs_bind = dev_bind.removeprefix('/home')
        mountinfo = (
            '28 1 259:2 / / rw - ext4 /dev/sda2 rw\n'
            f'89 88 259:9 {home_fs_bind} {dev_bind} ro - ext4 /dev/sdb1 rw\n'
        )

        def fake_statvfs(path):
            if path in ('/boot', dev_bind):
                raise PermissionError('sandbox refused')
            return _vfs(80, 40)

        snap = dict(system_view.om_settings.core_snapshot(), home=own_fs_home)
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(system_view.om_settings, 'core_snapshot', return_value=snap):
            proc = pathlib.Path(tmp)
            self._write_mountinfo(proc, mountinfo)
            disks = system_view.read_disks(proc, statvfs=fake_statvfs)

        self.assertEqual(disks['/']['status'], 'ok')
        self.assertEqual(disks['/boot'], {'status': 'not_checked', 'mount': '/boot'})
        self.assertEqual(disks['/home'], {'status': 'not_checked', 'mount': '/home'})


class TailscaleOmAndMonitorFindingsTests(unittest.TestCase):
    def test_findings_fifo_is_rejected_without_blocking_or_leaking_the_descriptor(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'findings.fifo'
            os.mkfifo(path)
            original_open = os.open
            opened = []

            def checked_open(name, flags):
                self.assertTrue(flags & os.O_NONBLOCK, 'a FIFO open can block before fstat')
                fd = original_open(name, flags)
                opened.append(fd)
                return fd

            with patch.object(system_view.os, 'open', side_effect=checked_open):
                self.assertEqual(system_view.read_monitor_findings(path)['status'], 'malformed')
            try:
                with self.assertRaises(OSError) as closed:
                    os.fstat(opened[0])
                self.assertEqual(closed.exception.errno, errno.EBADF)
            finally:
                try:
                    os.close(opened[0])
                except OSError as error:
                    if error.errno != errno.EBADF:
                        raise

    def test_findings_validate_counts_sweep_and_each_item_stamp(self):
        now = 1_764_900_300.0
        completed = now - 10.75
        entry = {'key': 'dev/disk:/boot', 'level': 'PASS', 'words': 'disk space on /boot',
                 'judged_at': om_monitor.iso(completed)}
        good = _findings_doc(completed, [entry])
        self.assertEqual(system_view.parse_monitor_findings(good, now=now)['status'], 'complete')
        for bad in ({'total': 0}, {'omitted': 1, 'total': 2}, {'incomplete': True}, {'complete': False},
                    {'sweep_at': om_monitor.iso(now)}, {'completed_at': None},
                    {'completed_at': now + 2, 'sweep_at': om_monitor.iso(now + 2)}):
            with self.subTest(bad=bad):
                self.assertEqual(system_view.parse_monitor_findings({**good, **bad}, now=now)['status'], 'malformed')

        longest = 'a' * 32 + '/' + 'b' * 151
        self.assertEqual(len(longest), 184)
        self.assertIsNotNone(om_monitor.KEY.fullmatch(longest))
        for invalid in ({'key': longest + 'c'}, {'key': longest + '\n'}, {'key': 'dev/failed unit'},
                        {'key': 'Dev/failed-units'}, {'key': 'dev/-unit'}, {'judged_at': None}, {'judged_at': 'unreadable'},
                        {'judged_at': om_monitor.iso(completed - 1)}, {'judged_at': om_monitor.iso(now)}):
            with self.subTest(invalid=invalid):
                rows = [entry, {**entry, 'key': longest, **invalid}]
                parsed = system_view.parse_monitor_findings(_findings_doc(completed, rows), now=now)
                self.assertEqual((parsed['status'], parsed['omitted']), ('partial', 1))
                self.assertEqual([item['key'] for item in parsed['items']], [entry['key']])

    def test_findings_drop_rows_without_usable_stored_words(self):
        completed = 1_764_900_300.0
        payload, _ = om_monitor.build_monitor_findings(om_monitor.judge([
            om_monitor.finding('dev', 'disk:/', 'PASS', '45.0% used', source='disk-statvfs'),
            om_monitor.finding('edge', 'certificate', 'FAIL', 'exit 127', source='edge.health'),
        ], {}), completed_at=completed)
        by_key = {row['key']: row for row in payload['items']}
        good = by_key['dev/disk:/']
        certificate = by_key['edge/certificate']
        self.assertEqual(system_view.parse_monitor_findings(payload, now=completed)['status'], 'complete')
        missing = {key: value for key, value in certificate.items() if key != 'words'}
        for row in (missing, *({**certificate, 'words': words} for words in (None, 127, '', ' \t\n\x00'))):
            with self.subTest(row=row):
                parsed = system_view.parse_monitor_findings({**payload, 'items': [good, row]}, now=completed)
                self.assertEqual((parsed['status'], parsed['incomplete'], parsed['omitted']), ('partial', True, 1))
                self.assertEqual([(item['key'], item['words']) for item in parsed['items']],
                                 [(good['key'], good['words'])])

    def test_tailscale_matches_managed_nodes_and_ignores_go_zero_lastseen(self):
        view = _gateway_view(self)
        doc = {
            'BackendState': 'Running',
            'Self': {'HostName': om_core.DEV_HOST, 'Online': True, 'LastSeen': '0001-01-01T00:00:00Z'},
            'Peer': {
                'k1': {'HostName': om_core.EDGE_HOST, 'DNSName': f'{om_core.EDGE_HOST}.tail.ts.net.', 'Online': True,
                       'LastSeen': '2026-12-04T08:15:00Z', 'TailscaleIPs': ['100.64.0.16']},
                'k2': {'HostName': FIRST, 'DNSName': f'{FIRST}.tail.ts.net.', 'Online': True,
                       'LastSeen': '2026-12-04T08:16:00Z', 'TailscaleIPs': ['100.64.0.22']},
                'k3': {'HostName': SECOND, 'DNSName': f'{SECOND}.tail.ts.net.', 'Online': False,
                       'LastSeen': '2026-12-04T06:04:00Z', 'TailscaleIPs': ['100.64.0.32']},
                'k4': {'HostName': 'phone', 'DNSName': 'phone.tail.ts.net.', 'Online': True,
                       'LastSeen': '2026-12-04T08:17:00Z', 'TailscaleIPs': ['100.64.0.35']},
            },
        }
        parsed = view.parse_tailscale_nodes(doc, fold_address='100.64.0.35')
        self.assertTrue(parsed['checked'])
        self.assertEqual(parsed['nodes']['dev'], {'checked': True, 'online': True, 'last_seen': None})
        self.assertTrue(parsed['nodes']['edge']['online'])
        self.assertTrue(parsed['nodes'][FIRST]['online'])
        self.assertFalse(parsed['nodes'][SECOND]['online'])
        self.assertIsNotNone(parsed['nodes'][SECOND]['last_seen'])
        self.assertTrue(parsed['nodes']['fold']['online'])

        # Without fold_address configured, fold is not guessed.
        unconfigured = view.parse_tailscale_nodes(doc, fold_address=None)
        self.assertEqual(unconfigured['nodes']['fold'], {'checked': False, 'online': None, 'last_seen': None})

    def test_om_reads_both_release_versions_without_behind_count_and_without_monitor_findings(self):
        view = _gateway_view(self)
        now = 1796390280.0
        with tempfile.TemporaryDirectory() as tmp:
            om_path = pathlib.Path(tmp) / 'om.json'
            om_path.write_text(json.dumps(_om_doc(now, working=4)))
            res = view.read_om_system(om_path, now=now + 5)
            self.assertEqual(res['releases'], {
                'available': True, 'dev': '5.0.208', 'orca': '1.12.1', 'edge': '5.0.206',
            })
            self.assertNotIn('edge_behind', res['releases'])
            self.assertEqual(res['agents'], {'available': True, 'working': 4})
            self.assertNotIn('monitor_findings', res)

            # Expired om.json suppresses releases and agents.
            expired = view.read_om_system(om_path, now=now + 605)
            self.assertFalse(expired['releases']['available'])
            self.assertFalse(expired['agents']['available'])

    def test_workstation_names_reuse_om_core(self):
        self.assertEqual(system_view.WORKSTATION_NAMES, om_core.WORKSTATIONS)

    def test_stale_board_suppresses_working_count_without_hiding_independent_sources(self):
        from om_work import board as work_board

        now = 1796390280.0
        doc = _om_doc(now, working=2)
        doc['board'].update(work=[], steps=[])
        doc['board']['build'][0]['stale'] = True
        doc['now'] = work_board.now_page(doc['board'], now)
        doc['tabs'] = {'releases': {'build': {'release_rows': [
            {'product': 'Orca', 'version': '1.12.1', 'dev': 'now'},
        ], 'stale': False}}}

        with tempfile.TemporaryDirectory() as tmp:
            om_path = pathlib.Path(tmp) / 'om.json'
            om_path.write_text(json.dumps(doc))
            observed = system_view.read_om_system(om_path, now=now + 5)
            self.assertEqual(observed['agents'], {'available': False, 'working': None})
            self.assertEqual(observed['releases']['orca'], '1.12.1')

            doc['board']['build'][0]['stale'] = False
            doc['board']['agents'] = [None] + [{'status': 'working'}] * 501
            om_path.write_text(json.dumps(doc))
            observed = system_view.read_om_system(om_path, now=now + 5)
            self.assertEqual(observed['agents'], {'available': True, 'working': 500})

    def test_inbox_is_not_sourced_or_emitted_from_om_or_system_view(self):
        now = 1796390280.0
        doc = _om_doc(now)
        doc['now']['inbox'] = {
            'cards': [{'href': '/steps#row=owner:1', 'title': 'Approve ship', 'icon': 'steps'}],
            'posts': [{'href': '/releases', 'title': 'Plan so far'}],
        }
        doc['board']['inbox'] = doc['now']['inbox']
        with tempfile.TemporaryDirectory() as tmp:
            om_path = pathlib.Path(tmp) / 'om.json'
            om_path.write_text(json.dumps(doc))
            res = system_view.read_om_system(om_path, now=now + 5)
        self.assertNotIn('inbox', res)
        self.assertNotIn('Approve ship', json.dumps(res))

        view = system_view.SystemView(
            read_tailscale=Mock(return_value={'Self': {'Online': True}, 'Peer': {}}),
            read_om=Mock(return_value={
                'releases': {'available': False, 'dev': None, 'orca': None, 'edge': None},
                'agents': {'available': False, 'working': None},
                'inbox': {'cards': [{'href': '/steps', 'title': 'Leaked', 'icon': 'steps'}], 'posts': []},
            }),
            read_findings=Mock(return_value=system_view._findings_unavailable('missing')),
            read_storage=Mock(return_value=system_view._storage_unavailable('missing')),
            read_memory_fn=Mock(return_value={'checked': False, 'memory_bytes': None}),
            read_pressure_fn=Mock(return_value={}),
            read_load_fn=Mock(return_value={'checked': False, 'values': None}),
            read_disks_fn=Mock(return_value={}),
            read_previews_fn=Mock(return_value={'available': False, 'running_count': None}),
        )
        snap = asyncio.run(view.snapshot())
        self.assertNotIn('inbox', snap)
        self.assertNotIn('Leaked', json.dumps(snap))

    def test_r4_monitor_findings_distinct_states_missing_stale_oversized_malformed_partial_complete(self):
        now = 1_764_900_500.0
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            p = root / 'monitor-findings.json'

            # 1. Missing
            res_missing = system_view.read_monitor_findings(p, now=now)
            self.assertFalse(res_missing['available'])
            self.assertEqual(res_missing['status'], 'missing')

            # 2. Malformed JSON
            p.write_text('{not-json', encoding='utf-8')
            res_malformed = system_view.read_monitor_findings(p, now=now)
            self.assertFalse(res_malformed['available'])
            self.assertEqual(res_malformed['status'], 'malformed')

            # 3. Symlink refused via O_NOFOLLOW
            real_target = root / 'real.json'
            real_target.write_text(json.dumps(_findings_doc(now - 10, [])), encoding='utf-8')
            link = root / 'link.json'
            os.symlink(real_target, link)
            res_symlink = system_view.read_monitor_findings(link, now=now)
            self.assertFalse(res_symlink['available'])
            self.assertEqual(res_symlink['status'], 'malformed')
            self.assertEqual(res_symlink['reason'], 'symlink')

            # 4. Stale (> 2 sweep periods = 600 s)
            p.write_text(json.dumps(_findings_doc(now - 601.0, [
                {'key': 'edge/certificate', 'level': 'PASS', 'detail': 'valid', 'judged_at': om_monitor.iso(now - 601.0)},
            ])), encoding='utf-8')
            res_stale = system_view.read_monitor_findings(p, now=now)
            self.assertFalse(res_stale['available'])
            self.assertEqual(res_stale['status'], 'stale')

            # 5. Oversized on-disk file (> 16 KiB)
            p.write_bytes(b' ' * (system_view.FINDINGS_MAX_BYTES + 10))
            res_oversized_raw = system_view.read_monitor_findings(p, now=now)
            self.assertFalse(res_oversized_raw['available'])
            self.assertEqual(res_oversized_raw['status'], 'oversized')
            self.assertTrue(res_oversized_raw['incomplete'])

            # 6. Oversized explicit incomplete marker written by om_monitor.publish_monitor_findings
            many = [om_monitor.finding('dev', f'failed-unit:u{i}.service', 'FAIL', 'x' * 220, source='host check')
                    for i in range(120)]
            om_monitor.publish_monitor_findings(p, many, sweep_id='sw-over', completed_at=now - 5.0)
            res_oversized_marker = system_view.read_monitor_findings(p, now=now)
            self.assertTrue(res_oversized_marker['available'])
            self.assertEqual(res_oversized_marker['status'], 'oversized')
            self.assertTrue(res_oversized_marker['incomplete'])
            self.assertEqual(res_oversized_marker['items'], [])
            self.assertEqual(res_oversized_marker['omitted'], 120)

            # 7. Partial via per-finding fail-soft (one malformed row dropped, valid rows kept, marked partial)
            p.write_text(json.dumps(_findings_doc(now - 10.0, [
                {'key': 'edge/certificate', 'level': 'PASS', 'detail': 'valid', 'words': 'wildcard certificate · valid',
                 'judged_at': om_monitor.iso(now - 10.0)},
                {'key': '', 'level': 'WARN', 'detail': 'broken key'},
                'not-a-dict',
            ])), encoding='utf-8')
            res_partial = system_view.read_monitor_findings(p, now=now)
            self.assertTrue(res_partial['available'])
            self.assertEqual(res_partial['status'], 'partial')
            self.assertTrue(res_partial['incomplete'])
            self.assertEqual(res_partial['omitted'], 2)
            self.assertEqual(len(res_partial['items']), 1)

            # 8. Complete, fresh round-trip from the publisher with an older checkout.
            judged = om_monitor.judge([
                om_monitor.finding('dev', 'disk:/', 'WARN', '84.0% used (12.00 GiB free)', source='disk-statvfs'),
                om_monitor.finding('dev', 'release', 'INFO', 'CHECKOUT_OLDER (installed 5.0.208, checkout 5.0.207)', source='update status'),
                om_monitor.finding('edge', 'certificate', 'PASS', 'valid', source='edge.health'),
                om_monitor.finding('secrets', 'status', 'UNKNOWN', 'not observed', source='secrets'),
            ], {})
            om_monitor.publish_monitor_findings(p, judged, sweep_id='sw-ok', completed_at=now - 20.0)
            res_complete = system_view.read_monitor_findings(p, now=now)
            self.assertTrue(res_complete['available'])
            self.assertEqual(res_complete['status'], 'complete')
            self.assertFalse(res_complete['incomplete'])
            by_key = {item['key']: item for item in res_complete['items']}
            self.assertIn('dev/disk:/', by_key)
            self.assertNotIn('dev/disk:/home', by_key)
            self.assertEqual(by_key['dev/release']['level'], 'INFO')
            self.assertNotIn('hint', by_key['dev/release'])
            self.assertNotIn('command', by_key['dev/release'])
            self.assertEqual(by_key['secrets/status']['level'], 'UNKNOWN')


class OnRequestAndCoalescingTests(unittest.IsolatedAsyncioTestCase):
    async def test_pod2_idle_ten_minutes_runs_zero_reads_or_subprocesses(self):
        clock_now = [1000.0]
        counters = {name: Mock(return_value={}) for name in (
            'tailscale', 'om', 'findings', 'memory', 'pressure', 'load', 'disks', 'previews',
        )}
        view = system_view.SystemView(
            read_tailscale=counters['tailscale'],
            read_om=counters['om'],
            read_findings=counters['findings'],
            read_storage=Mock(return_value=system_view._storage_unavailable('missing')),
            read_memory_fn=counters['memory'],
            read_pressure_fn=counters['pressure'],
            read_load_fn=counters['load'],
            read_disks_fn=counters['disks'],
            read_previews_fn=counters['previews'],
            clock=lambda: clock_now[0],
            wall_clock=lambda: 1796390280.0 + (clock_now[0] - 1000.0),
        )
        # Simulate 10 minutes idle with no page open or request arriving.
        for _ in range(10):
            clock_now[0] += 60.0
            await asyncio.sleep(0)
        for mock in counters.values():
            mock.assert_not_called()
        self.assertFalse(hasattr(view, 'task'))

    async def test_pod3_ten_refreshes_within_5s_coalesce_to_one_tailscale_run(self):
        clock_now = [100.0]
        gate = asyncio.Event()
        ts_calls = 0

        async def slow_tailscale():
            nonlocal ts_calls
            ts_calls += 1
            await gate.wait()
            return {'Self': {'Online': True}, 'Peer': {}}

        om_mock = Mock(return_value={
            'releases': {'available': False, 'dev': None, 'orca': None, 'edge': None},
            'agents': {'available': False, 'working': None},
        })
        findings_mock = Mock(return_value=system_view._findings_unavailable('missing'))
        view = system_view.SystemView(
            read_tailscale=slow_tailscale,
            read_om=om_mock,
            read_findings=findings_mock,
            read_storage=Mock(return_value=system_view._storage_unavailable('missing')),
            read_memory_fn=Mock(return_value={'checked': False, 'memory_bytes': None}),
            read_pressure_fn=Mock(return_value={}),
            read_load_fn=Mock(return_value={'checked': False, 'values': None}),
            read_disks_fn=Mock(return_value={}),
            read_previews_fn=Mock(return_value={'available': False, 'count': 0, 'running_count': None}),
            clock=lambda: clock_now[0],
            wall_clock=lambda: 1796390280.0,
        )

        # Five concurrent in-flight requests wait on the single tailscale run.
        tasks = [asyncio.create_task(view.snapshot()) for _ in range(5)]
        await asyncio.sleep(0)
        self.assertEqual(ts_calls, 1)
        gate.set()
        first_batch = await asyncio.gather(*tasks)
        self.assertEqual(ts_calls, 1)
        self.assertTrue(all(doc['tailnet']['checked'] for doc in first_batch))

        # Five more sequential Refresh presses within 5 s reuse the cached reading.
        for offset in (0.5, 1.5, 2.5, 3.5, 4.9):
            clock_now[0] = 100.0 + offset
            await view.snapshot()
        self.assertEqual(ts_calls, 1)
        self.assertEqual(om_mock.call_count, 1)
        self.assertEqual(findings_mock.call_count, 1)

        # After 5 s elapses, the next Refresh triggers a fresh read.
        clock_now[0] = 105.1
        await view.snapshot()
        self.assertEqual(ts_calls, 2)
        self.assertEqual(om_mock.call_count, 2)
        self.assertEqual(findings_mock.call_count, 2)

    async def test_snapshot_at_stays_stable_when_all_sources_are_reused(self):
        mono = [100.0]
        wall = [1796390100.0]
        view = system_view.SystemView(
            read_tailscale=Mock(return_value={'Self': {'Online': True}, 'Peer': {}}),
            read_om=Mock(return_value={
                'releases': {'available': False, 'dev': None, 'orca': None, 'edge': None},
                'agents': {'available': False, 'working': None},
            }),
            read_findings=Mock(return_value=system_view._findings_unavailable('missing')),
            read_storage=Mock(return_value=system_view._storage_unavailable('missing')),
            read_memory_fn=Mock(return_value={'checked': False, 'memory_bytes': None}),
            read_pressure_fn=Mock(return_value={}),
            read_load_fn=Mock(return_value={'checked': False, 'values': None}),
            read_disks_fn=Mock(return_value={}),
            read_previews_fn=Mock(return_value={'available': False, 'count': 0, 'running_count': None}),
            clock=lambda: mono[0],
            wall_clock=lambda: wall[0],
        )
        first = await view.snapshot()
        self.assertEqual(first['snapshot_at'], 1796390100.0)
        mono[0] = 104.0
        wall[0] = 1796390104.0
        second = await view.snapshot()
        self.assertEqual(second['snapshot_at'], 1796390100.0)
        mono[0] = 106.0
        wall[0] = 1796390106.0
        third = await view.snapshot()
        self.assertEqual(third['snapshot_at'], 1796390106.0)

    async def test_previews_recomputes_expiry_on_cache_hit_and_does_not_double_cache_external_reader(self):
        mono = [100.0]
        wall = [1796390100.0]
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            expires_iso = dt.datetime.fromtimestamp(wall[0] + 2.0, dt.timezone.utc).isoformat()
            (root / 'soon.json').write_text(json.dumps({
                'id': 'soon-app', 'project': 'demo', 'type': 'ephemeral',
                'hostname': f'soon-app.{om_core.PREVIEW_DOMAIN}', 'port': 20001,
                'access': 'public', 'ttl_minutes': 60, 'expires_at': expires_iso,
            }))
            view = system_view.SystemView(
                read_previews_fn=previews.LocalPreviewsReader(
                    root, monotonic=lambda: mono[0],
                    now=lambda: dt.datetime.fromtimestamp(wall[0], dt.timezone.utc),
                ).read,
                read_tailscale=Mock(return_value={'Self': {'Online': True}, 'Peer': {}}),
                read_om=Mock(return_value={
                    'releases': {'available': False, 'dev': None, 'orca': None, 'edge': None},
                    'agents': {'available': False, 'working': None},
                }),
                read_findings=Mock(return_value=system_view._findings_unavailable('missing')),
                read_storage=Mock(return_value=system_view._storage_unavailable('missing')),
                read_memory_fn=Mock(return_value={'checked': False, 'memory_bytes': None}),
                read_pressure_fn=Mock(return_value={}),
                read_load_fn=Mock(return_value={'checked': False, 'values': None}),
                read_disks_fn=Mock(return_value={}),
                clock=lambda: mono[0],
                wall_clock=lambda: wall[0],
            )
            first = await view.snapshot()
            self.assertEqual(first['previews']['running_count'], 1)
            self.assertEqual(first['snapshot_at'], 1796390100.0)
            (root / 'soon.json').unlink()
            mono[0] = 103.0
            wall[0] = 1796390103.0
            second = await view.snapshot()
            self.assertEqual(second['previews']['count'], 1)
            self.assertEqual(second['previews']['running_count'], 0)
            self.assertEqual(second['previews']['expired_count'], 1)
            self.assertEqual(second['snapshot_at'], 1796390100.0)

    async def test_tailscale_actively_caps_stdout_and_stderr_and_bounds_timeout_cleanup(self):
        class _FakePipe:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        class _FakeTransport:
            def __init__(self):
                self.pipes = {0: _FakePipe(), 1: _FakePipe(), 2: _FakePipe()}
                self.closed = False

            def get_pipe_transport(self, fd):
                return self.pipes.get(fd)

            def close(self):
                self.closed = True

        class _FakeStream:
            def __init__(self, chunks, *, block_forever=False):
                self._chunks = list(chunks)
                self._block_forever = block_forever
                self.reads = 0

            async def read(self, n=-1):
                self.reads += 1
                if self._chunks:
                    chunk = self._chunks.pop(0)
                    return chunk[:n] if n and n > 0 else chunk
                if self._block_forever:
                    await asyncio.Event().wait()
                return b''

        class _FakeProc:
            def __init__(self, stdout, stderr, *, hang_wait=False, rc=0):
                self.stdout = stdout
                self.stderr = stderr
                self.returncode = None
                self._hang_wait = hang_wait
                self._final_rc = rc
                self._transport = _FakeTransport()
                self.killed = False
                self.wait_started = False

            def kill(self):
                self.killed = True
                if not self._hang_wait:
                    self.returncode = -9

            async def wait(self):
                self.wait_started = True
                if self._hang_wait:
                    await asyncio.Event().wait()
                if self.returncode is None:
                    self.returncode = self._final_rc
                return self.returncode

        out_stream = _FakeStream([b'x' * 100 for _ in range(50)])
        err_stream = _FakeStream([], block_forever=True)
        proc_out = _FakeProc(out_stream, err_stream)
        with patch('asyncio.create_subprocess_exec', AsyncMock(return_value=proc_out)):
            got = await system_view.read_tailscale_status(timeout=1.0, max_bytes=128, max_stderr_bytes=64, cleanup_timeout=0.05)
        self.assertIsNone(got)
        self.assertTrue(proc_out.killed)
        self.assertLessEqual(out_stream.reads, 3)
        self.assertTrue(all(p.closed for p in proc_out._transport.pipes.values()))
        self.assertTrue(proc_out._transport.closed)

        out_stream2 = _FakeStream([], block_forever=True)
        err_stream2 = _FakeStream([b'e' * 100 for _ in range(50)])
        proc_err = _FakeProc(out_stream2, err_stream2)
        with patch('asyncio.create_subprocess_exec', AsyncMock(return_value=proc_err)):
            got = await system_view.read_tailscale_status(timeout=1.0, max_bytes=128, max_stderr_bytes=64, cleanup_timeout=0.05)
        self.assertIsNone(got)
        self.assertTrue(proc_err.killed)
        self.assertLessEqual(err_stream2.reads, 3)
        self.assertTrue(proc_err._transport.closed)

        proc_timeout = _FakeProc(_FakeStream([], block_forever=True), _FakeStream([], block_forever=True), hang_wait=True)
        t0 = time.monotonic()
        with patch('asyncio.create_subprocess_exec', AsyncMock(return_value=proc_timeout)):
            got = await system_view.read_tailscale_status(timeout=0.03, cleanup_timeout=0.04)
        elapsed = time.monotonic() - t0
        self.assertIsNone(got)
        self.assertTrue(proc_timeout.killed)
        self.assertTrue(proc_timeout.wait_started)
        self.assertTrue(all(p.closed for p in proc_timeout._transport.pipes.values()))
        self.assertTrue(proc_timeout._transport.closed)
        self.assertLess(elapsed, 0.5)

        started = asyncio.Event()
        calls = 0

        class _HangingFirstProc(_FakeProc):
            def __init__(self):
                super().__init__(_FakeStream([], block_forever=True), _FakeStream([], block_forever=True), hang_wait=True)

        class _GoodSecondProc(_FakeProc):
            def __init__(self):
                payload = json.dumps({'BackendState': 'Running', 'Self': {'Online': True}, 'Peer': {}}).encode()
                super().__init__(_FakeStream([payload]), _FakeStream([]), hang_wait=False, rc=0)

        first_proc = _HangingFirstProc()

        async def fake_exec(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                return first_proc
            return _GoodSecondProc()

        cache = system_view._SourceCache(
            lambda: system_view.read_tailscale_status(timeout=5.0, cleanup_timeout=0.04),
            ttl=5.0,
            clock=time.monotonic,
        )
        with patch('asyncio.create_subprocess_exec', side_effect=fake_exec):
            owner = asyncio.create_task(cache.get())
            await started.wait()
            waiter = asyncio.create_task(cache.get())
            await asyncio.sleep(0)
            owner.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await owner
            result = await asyncio.wait_for(waiter, timeout=1.0)
        self.assertTrue(first_proc.killed)
        self.assertTrue(all(p.closed for p in first_proc._transport.pipes.values()))
        self.assertTrue(first_proc._transport.closed)
        self.assertEqual(calls, 2)
        self.assertEqual(result['BackendState'], 'Running')

    async def test_cancelled_waiter_leaves_the_shared_read_available(self):
        reading = asyncio.Event()
        finish = asyncio.Event()

        async def read():
            reading.set()
            await finish.wait()
            return 'snapshot'

        reader = AsyncMock(side_effect=read)
        cache = system_view._SourceCache(reader, ttl=5, clock=time.monotonic)
        active = asyncio.create_task(cache.get())
        await reading.wait()
        waiter = asyncio.create_task(cache.get())
        await asyncio.sleep(0)
        waiter.cancel()
        try:
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            self.assertFalse(cache._inflight.done())
            surviving = asyncio.create_task(cache.get())
        finally:
            finish.set()
            self.assertEqual(await active, 'snapshot')
        self.assertEqual(await surviving, 'snapshot')
        reader.assert_awaited_once()

    async def test_failed_source_never_blanks_other_sources(self):
        view = system_view.SystemView(
            read_tailscale=Mock(side_effect=OSError('tailscale down')),
            read_om=Mock(side_effect=RuntimeError('om broken')),
            read_findings=Mock(side_effect=RuntimeError('findings broken')),
            read_storage=Mock(side_effect=RuntimeError('storage broken')),
            read_memory_fn=Mock(return_value={'checked': True, 'memory_bytes': {'MemTotal': 64 * 1024 ** 3, 'MemAvailable': 32 * 1024 ** 3}}),
            read_pressure_fn=Mock(return_value={'cpu': {'checked': True, 'some_avg60': 2.0, 'full_avg60': None}}),
            read_load_fn=Mock(return_value={'checked': True, 'values': [1.0, 0.8, 0.5]}),
            read_disks_fn=Mock(return_value={'/': {'status': 'ok', 'mount': '/', 'used_percent': 40.0, 'level': 'PASS'}}),
            read_previews_fn=Mock(return_value={'available': True, 'count': 1, 'running_count': 1}),
        )
        snap = await view.snapshot()
        self.assertFalse(snap['tailnet']['checked'])
        self.assertFalse(snap['releases']['available'])
        self.assertFalse(snap['monitor_findings']['available'])
        self.assertTrue(snap['memory']['checked'])
        self.assertEqual(snap['previews']['running_count'], 1)


class SystemAPITests(browser.Harness):
    async def start_ui(self):
        view = _gateway_view(self)
        # The route table is built at import time. Keep the harness's isolated paths and peer UID.
        inventory = _fresh(ui_settings)
        self.enterContext(patch.multiple(ui_settings, KIT_MACHINES=inventory.KIT_MACHINES,
                                         KIT_PEERS=inventory.KIT_PEERS, GATEWAY_ENABLED=True))
        configured = _fresh(server)
        self.enterContext(patch.multiple(server, KIT_MACHINES=configured.KIT_MACHINES, KIT_PEERS=configured.KIT_PEERS,
                                         SYSTEM_ROUTES=configured.SYSTEM_ROUTES, RENOVATION_ROUTES=configured.RENOVATION_ROUTES))
        self.settings = dict(self.settings, refused_peers={om_core.EDGE_HOST: ['100.64.0.16']})
        self.ts_calls = 0
        self.mem_calls = 0
        self.tailnet_waiting = asyncio.Event()
        self.tailnet_release = None
        self.preview_registry = self.tmp / 'previews'
        self.preview_registry.mkdir()
        self.preview_file = self.preview_registry / 'demo.json'
        self.findings_path = self.tmp / 'monitor-findings.json'
        proc = self.tmp / 'proc'
        pressure = proc / 'pressure'
        pressure.mkdir(parents=True)
        for name, some, full in (('cpu', 4.0, 0.7), ('memory', 1.4, 0.0), ('io', 2.8, 0.0)):
            (pressure / name).write_text(f'some avg60={some:.2f}\nfull avg60={full:.2f}\n', encoding='utf-8')
        expires_at = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).isoformat()
        for ident, port in (('demo', 20001), ('test-app', 20002)):
            (self.preview_registry / f'{ident}.json').write_text(json.dumps({
                'id': ident, 'project': 'demo', 'type': 'ephemeral',
                'hostname': f'{ident}.{om_core.PREVIEW_DOMAIN}', 'port': port,
                'access': 'public', 'ttl_minutes': 60, 'expires_at': expires_at,
            }))
        self.enterContext(patch.object(previews, 'LOCAL_REG', self.preview_registry))
        self.enterContext(patch.object(server, 'OM_LINK_LATENCY_SOCKET', self.tmp / 'link-latency.sock'))

        async def fake_ts():
            self.ts_calls += 1
            self.tailnet_waiting.set()
            if self.tailnet_release is not None:
                await self.tailnet_release.wait()
            return {
                'Self': {'Online': True, 'LastSeen': '0001-01-01T00:00:00Z'},
                'Peer': {
                    'e': {'HostName': om_core.EDGE_HOST, 'Online': True, 'LastSeen': '2026-12-04T08:15:00Z', 'TailscaleIPs': ['100.64.0.16']},
                    'a': {'HostName': FIRST, 'Online': True, 'LastSeen': '2026-12-04T08:16:00Z', 'TailscaleIPs': ['100.64.0.22']},
                    'z': {'HostName': SECOND, 'Online': False, 'LastSeen': '2026-12-04T06:04:00Z', 'TailscaleIPs': ['100.64.0.32']},
                    'f': {'HostName': 'fold', 'Online': True, 'LastSeen': '2026-12-04T08:17:00Z', 'TailscaleIPs': ['100.64.0.35']},
                },
            }

        def fake_mem():
            self.mem_calls += 1
            return {'checked': True, 'memory_bytes': {'MemTotal': 62 * 1024 ** 3, 'MemAvailable': 37 * 1024 ** 3}}

        self.system_view = view.SystemView(
            om_path=lambda: server.OM_PROJECTION_PATH,
            findings_path=lambda: self.findings_path,
            proc=proc,
            fold_address='100.64.0.35',
            read_tailscale=fake_ts,
            read_memory_fn=fake_mem,
            read_load_fn=lambda: {'checked': True, 'values': [1.2, 1.1, 0.9]},
            read_disks_fn=lambda: {
                '/': {'status': 'ok', 'mount': '/', 'total_bytes': 80 * 1024 ** 3, 'used_bytes': 36 * 1024 ** 3,
                      'free_bytes': 44 * 1024 ** 3, 'used_percent': 45.0, 'level': 'PASS'},
                '/home': {'status': 'part_of_root', 'mount': '/home'},
                '/boot': {'status': 'ok', 'mount': '/boot', 'total_bytes': 1024 ** 3, 'used_bytes': 50 * 1024 ** 2,
                          'free_bytes': 974 * 1024 ** 2, 'used_percent': 5.0, 'level': 'PASS'},
            },
        )
        with patch('om_browser_ui.serve', functools.partial(server.serve, system_view=self.system_view)):
            await super().start_ui()

    async def test_request_guards_apply_to_both_views_and_reject_other_queries(self):
        self.assertEqual((self.ts_calls, self.mem_calls), (0, 0))
        cookie, csrf = await self.session()
        for target in ('/api/system', '/api/system?view=machine'):
            with self.subTest(target=target):
                self.assertEqual((await self.call('GET', target))[0], 403)
                self.assertEqual((await self.call('GET', target, cookie=cookie, csrf='invalid'))[0], 403)
                self.assertEqual((await self.call('GET', target, cookie=cookie, csrf=csrf,
                                                  origin='https://outside.test'))[0], 403)
                self.assertEqual((await self.call('GET', target, cookie=cookie, csrf=csrf, body=b'{}'))[0], 400)
        for query in ('?view=live', '?view=history', '?host=outside.test', '?view=%6dachine',
                      '?view=machine&view=machine', '?view=machine&extra=1'):
            with self.subTest(query=query):
                self.assertEqual((await self.call('GET', '/api/system' + query, cookie=cookie, csrf=csrf))[0], 400)
        self.assertEqual((self.ts_calls, self.mem_calls), (0, 0))


    async def test_machine_snapshot_completes_with_a_concurrent_system_tailnet_read_held(self):
        self.tailnet_release = asyncio.Event()
        cookie, csrf = await self.session()
        auth = {'cookie': cookie, 'csrf': csrf, 'headers': (('Accept-Encoding', 'gzip'),)}
        full = asyncio.create_task(self.call('GET', '/api/system', **auth))
        try:
            await asyncio.wait_for(self.tailnet_waiting.wait(), 2)
            status, headers, raw = await self.call('GET', '/api/system?view=machine', **auth)
            self.assertEqual(status, 200)
            self.assertNotIn('content-encoding', headers)
            doc = json.loads(raw)
            self.assertNotIn('tailnet', doc)
            self.assertNotIn('releases', doc)
            self.assertTrue(doc['memory']['checked'])
            self.assertEqual(doc['pressure']['cpu']['full_avg60'], 0.7)
            self.assertEqual(doc['disks']['/boot']['used_percent'], 5.0)
            self.assertFalse(full.done())
        finally:
            self.tailnet_release.set()
            status, _, raw = await full
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)['tailnet']['checked'])
        self.assertEqual((self.ts_calls, self.mem_calls), (1, 1))

    async def _run_served_isolation(self, options, *, early_signal=False, timeout_s=120, argv=None, timeout_event=None):
        root = support.ROOT
        if argv is None:
            # The shared Node driver opens /system/forge. Give just that driver an alias
            # to the real dev page. The route test below uses only the configured URLs.
            dev_page = server.RENOVATION_ROUTES[f'/system/{om_core.DEV_HOST}']
            self.enterContext(patch.dict(server.RENOVATION_ROUTES, {'/system/forge': dev_page}))
        cmd = argv or (
            'node', str(root / 'tests/ui/system.mjs'), 'served-isolation', json.dumps(options),
        )
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=root, env={**os.environ, 'OM_UI_V3_FIXTURE_MODE': 'test'}, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        timed_out = False

        async def _drive():
            if early_signal:
                proc.stdin.write(b'tailnet-held\n')
                await proc.stdin.drain()
            waiting = asyncio.create_task(self.tailnet_waiting.wait())
            exited = asyncio.create_task(proc.wait())
            try:
                await asyncio.wait((waiting, exited), return_when=asyncio.FIRST_COMPLETED)
                if exited.done():
                    out, err = await proc.communicate()
                    self.fail(f'Chromium exited before entering the held tailnet read: {out!r}\n{err!r}')
            finally:
                for task in (waiting, exited):
                    task.cancel()
                await asyncio.gather(waiting, exited, return_exceptions=True)
            if not early_signal:
                proc.stdin.write(b'tailnet-held\n')
                await proc.stdin.drain()
            marker = await proc.stdout.readline()
            self.tailnet_release.set()
            out, err = await proc.communicate()
            self.assertEqual(marker, b'machine-rendered\n', f'{marker + out!r}\n{err!r}')
            self.assertEqual(proc.returncode, 0, f'{out.decode()}\n{err.decode()}')

        try:
            async with asyncio.timeout(timeout_s):
                if timeout_event is None:
                    await _drive()
                else:
                    drive_task = asyncio.create_task(_drive())
                    trigger_task = asyncio.create_task(timeout_event.wait())
                    try:
                        done, _ = await asyncio.wait((drive_task, trigger_task), return_when=asyncio.FIRST_COMPLETED)
                        if trigger_task in done:
                            raise TimeoutError
                        await drive_task
                    finally:
                        for task in (drive_task, trigger_task):
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(drive_task, trigger_task, return_exceptions=True)
        except TimeoutError:
            timed_out = True
            self.tailnet_release.set()
            if proc.returncode is None:
                proc.kill()
            try:
                out, err = await asyncio.wait_for(proc.communicate(), timeout=5)
            except TimeoutError:
                out, err = b'', b''
            self.fail(
                f'served-isolation timed out after {timeout_s}s (rc={proc.returncode}): '
                f'stdout={out.decode(errors="replace")!r}\nstderr={err.decode(errors="replace")!r}'
            )
        finally:
            self.tailnet_release.set()
            if not timed_out and proc.returncode is None:
                proc.kill()
                await proc.communicate()

    async def test_served_isolation_timeout_reports_browser_output(self):
        self.tailnet_release = asyncio.Event()
        ready = asyncio.Event()

        async def _on_ready(reader, writer):
            ready.set()
            writer.close()
            await writer.wait_closed()

        with tempfile.TemporaryDirectory() as tmp:
            ready_sock = str(pathlib.Path(tmp) / 'ready.sock')
            ready_srv = await asyncio.start_unix_server(_on_ready, path=ready_sock)
            try:
                script = (
                    'import socket, sys, time; '
                    'sys.stdout.write("browser-out-line\\n"); sys.stdout.flush(); '
                    'sys.stderr.write("browser-err-line\\n"); sys.stderr.flush(); '
                    's = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); '
                    's.connect(sys.argv[1]); s.close(); '
                    'time.sleep(30)'
                )
                with self.assertRaises(AssertionError) as raised:
                    await self._run_served_isolation(
                        {}, timeout_s=30, argv=(sys.executable, '-c', script, ready_sock), timeout_event=ready,
                    )
            finally:
                ready_srv.close()
                await ready_srv.wait_closed()
        msg = str(raised.exception)
        self.assertIn('timed out', msg)
        self.assertIn('browser-out-line', msg)
        self.assertIn('browser-err-line', msg)

    @unittest.skipIf(CHROMIUM_SKIP is not None, CHROMIUM_SKIP or '')
    async def test_served_isolation_accepts_early_tailnet_held_signal(self):
        self.tailnet_release = asyncio.Event()
        board = {
            'work': [], 'releases': [], 'agents': [], 'steps': [],
            'build': [{'needs_you': {'coverage': 'complete', 'cards': []}}],
        }
        self.facade.om_now = AsyncMock(return_value=board)
        self.facade.om_board = AsyncMock(return_value=board)
        readings = [om_monitor.finding('dev', 'pressure:memory', 'WARN', 'some avg60=14.20%, full avg60=1.50%', source='pressure')]
        sustained_state = {'keys': {'dev/pressure:memory': {'phase': 'open', 'bad': 2, 'level': 'WARN'}}}
        published = om_monitor.publish_monitor_findings(
            self.findings_path, om_monitor.judge(readings, {}), state=sustained_state,
        )
        published_words = {item['key']: item['words'] for item in published['items']}
        options = {
            'socketPath': str(self.sock_path), 'host': browser.HOST, 'login': browser.LOGIN,
            'peer': browser.PEER, 'keys': ['dev/pressure:memory'], 'publishedWords': published_words,
        }
        await self._run_served_isolation(options, early_signal=True, timeout_s=60)
        self.assertEqual(self.ts_calls, 1)

    @unittest.skipIf(CHROMIUM_SKIP is not None, CHROMIUM_SKIP or '')
    async def test_served_machine_readings_and_refresh_during_held_system_and_full_keys_in_ui(self):
        self.tailnet_release = asyncio.Event()
        board = {
            'work': [], 'releases': [], 'agents': [], 'steps': [],
            'build': [{'needs_you': {'coverage': 'complete', 'cards': []}}],
        }
        self.facade.om_now = AsyncMock(return_value=board)
        self.facade.om_board = AsyncMock(return_value=board)
        prefix = 'unit-' + 'x' * 125
        names = [prefix + suffix + '.service' for suffix in ('a', 'b')]
        keys = ['dev/failed-unit:' + name for name in names]
        self.assertEqual(len(keys[0].split('/', 1)[1]), 151)
        self.assertEqual(keys[0][:80], keys[1][:80])
        escaped_unit = r'mnt-backup\x2ddrive.mount'
        names.append(escaped_unit)
        keys.append('dev/failed-unit:' + escaped_unit)
        max_key = 'a' * 32 + '/' + 'b' * 151
        readings = om_monitor.host_check_findings({'checks': [
            {'check': 'failed-units', 'level': 'FAIL', 'detail': ' '.join(names)},
        ]})['findings']
        self.assertEqual([f['key'] for f in readings if f['level'] == 'FAIL'], sorted(keys))
        readings.append(om_monitor.finding(*max_key.split('/'), 'WARN', 'longest possible key', source='test'))
        readings.append(om_monitor.finding('dev', 'pressure:memory', 'WARN', 'some avg60=14.20%, full avg60=1.50%', source='pressure'))
        sustained_state = {'keys': {'dev/pressure:memory': {'phase': 'open', 'bad': 2, 'level': 'WARN'}}}
        published = om_monitor.publish_monitor_findings(
            self.findings_path, om_monitor.judge(readings, {}), state=sustained_state,
        )
        published_words = {item['key']: item['words'] for item in published['items']}
        self.assertIn('dev/pressure:memory', published_words)
        self.assertEqual(published_words[keys[-1]], f'failed unit {escaped_unit} · systemctl --failed lists it')

        options = {'socketPath': str(self.sock_path), 'host': browser.HOST, 'login': browser.LOGIN,
                   'peer': browser.PEER, 'keys': [*keys, max_key, 'dev/pressure:memory'], 'publishedWords': published_words}
        await self._run_served_isolation(options, early_signal=False, timeout_s=120)
        self.assertEqual(self.ts_calls, 1)

    async def test_authenticated_snapshot_serves_r1_and_r4_without_left_out_fields_and_coalesces(self):
        now = time.time()
        server.OM_PROJECTION_PATH.parent.mkdir(parents=True, exist_ok=True)
        server.OM_PROJECTION_PATH.write_text(json.dumps(_om_doc(now, working=5)))
        om_monitor.publish_monitor_findings(
            self.findings_path,
            [om_monitor.finding('edge', 'certificate', 'PASS', 'valid', source='edge.health')],
            sweep_id='sw-api',
            completed_at=now - 10.0,
        )
        cookie, csrf = await self.session()

        status, headers, raw = await self.call(
            'GET', '/api/system', cookie=cookie, csrf=csrf, headers=(('Accept-Encoding', 'gzip'),),
        )
        self.assertEqual(status, 200)
        # Identity encoding only: never gzip.
        self.assertNotIn('content-encoding', headers)
        doc = json.loads(raw)

        self.assertTrue(doc['tailnet']['checked'])
        self.assertTrue(doc['tailnet']['nodes']['fold']['online'])
        self.assertFalse(doc['tailnet']['nodes'][SECOND]['online'])
        self.assertEqual(doc['releases'], {'available': True, 'dev': '5.0.208', 'orca': '1.12.1', 'edge': '5.0.206'})
        self.assertEqual(doc['agents'], {'available': True, 'working': 5})
        self.assertEqual(doc['previews']['running_count'], 2)
        self.assertTrue(doc['monitor_findings']['available'])
        self.assertEqual(doc['monitor_findings']['status'], 'complete')
        self.assertEqual(doc['disks']['/home'], {'status': 'part_of_root', 'mount': '/home'})

        for forbidden in ('inbox', 'links', 'fleet', 'history', 'services', 'tools', 'live', 'edge_previews'):
            self.assertNotIn(forbidden, doc)
        self.assertIn('storage', doc)
        self.assertEqual(doc['storage']['status'], 'missing')
        self.assertNotIn('swap', json.dumps(doc).lower())

        for _ in range(9):
            st, _, _ = await self.api('GET', '/api/system', cookie=cookie, csrf=csrf)
            self.assertEqual(st, 200)
        self.assertEqual(self.ts_calls, 1)
        self.assertEqual(self.mem_calls, 1)

    async def test_previews_and_system_share_one_registry_cache(self):
        cookie, csrf = await self.session()
        with patch.object(previews, 'read_registry', wraps=previews.read_registry) as reads:
            status, _, first = await self.api('GET', '/api/previews', cookie=cookie, csrf=csrf)
            self.assertEqual(status, 200)
            self.assertEqual(first['running_count'], 2)
            self.preview_file.unlink()
            status, _, system = await self.api('GET', '/api/system', cookie=cookie, csrf=csrf)
            self.assertEqual(status, 200)
            self.assertEqual(system['previews']['running_count'], 2)
            self.assertNotIn('items', system['previews'])
            reads.assert_called_once()

    async def test_system_page_routes_served_with_strict_csp(self):
        hosts = (om_core.DEV_HOST, om_core.EDGE_HOST, *om_core.WORKSTATIONS)
        for route in ('/system', *(f'/system/{host}' for host in hosts), '/system/phone', '/system/machine'):
            with self.subTest(route=route):
                status, headers, body = await self.call('GET', route)
                self.assertEqual(status, 200)
                self.assertIn(b'app/om-system.js', body)
                self.assertIn("script-src 'self'; style-src 'self';", headers['content-security-policy'][0])
        self.assertEqual((self.ts_calls, self.mem_calls), (0, 0))

    async def test_storage_reader_states_and_sustained_pressure_fields(self):
        now = time.time()
        storage_path = self.findings_path.with_name('monitor-storage.json')
        self.assertEqual(system_view.read_monitor_storage(storage_path, now=now)['status'], 'missing')

        link = self.findings_path.with_name('storage-link.json')
        link.symlink_to('/etc/hostname')
        res_link = system_view.read_monitor_storage(link, now=now)
        self.assertEqual(res_link['status'], 'malformed')
        self.assertEqual(res_link['reason'], 'symlink')

        storage_path.write_text('{not json')
        self.assertEqual(system_view.read_monitor_storage(storage_path, now=now)['status'], 'malformed')

        storage_path.write_bytes(b' ' * (system_view.STORAGE_MAX_BYTES + 10))
        self.assertEqual(system_view.read_monitor_storage(storage_path, now=now)['status'], 'oversized')

        # Valid published storage with forecast + multi-mount partial space scan + children/remainder + owner filenames.
        om_monitor.publish_monitor_storage(
            storage_path,
            {
                '/': {'status': 'steady', 'samples': 24, 'span_s': 7200.0, 'growth_bytes_per_day': 0, 'days_to_full': None, 'warn_days': 7.0},
                '/home': {'status': 'warn', 'samples': 24, 'span_s': 7200.0, 'growth_bytes_per_day': 50 * 1024 ** 3, 'days_to_full': 3.2, 'warn_days': 7.0},
                '/boot': {'status': 'steady', 'samples': 24, 'span_s': 7200.0, 'growth_bytes_per_day': 0, 'days_to_full': None, 'warn_days': 7.0},
            },
            {
                'available': True, 'status': 'partial', 'reason': 'time_cap', 'reasons': ['time_cap', 'unreadable_entries'],
                'partial': True, 'mount': '/home', 'scope': '/home (owner-readable)', 'part_of_root': False,
                'root': '~', 'day': '2026-12-03', 'scanned_at': now - 1200, 'scanned_iso': om_monitor.iso(now - 1200),
                'skipped_podman': True, 'unreadable_entries': 2,
                'total_bytes': 15 * 1024 ** 3, 'other_folders_bytes': 3 * 1024 ** 3, 'other_folders_count': 4,
                'folders': [{
                    'label': '~/evidence', 'path': '~/evidence', 'bytes': 12 * 1024 ** 3, 'collapsed': False,
                    'other_bytes': 2 * 1024 ** 3,
                    'children': [{
                        'label': 'demo', 'path': '~/evidence/demo', 'bytes': 10 * 1024 ** 3,
                        'children': [{'label': 'runs', 'path': '~/evidence/demo/runs', 'bytes': 8 * 1024 ** 3}],
                    }],
                }],
                'files': [{'path': '~/evidence/demo/<tag>.webm', 'bytes': 4 * 1024 ** 3}],
                'mounts': {
                    '/home': {
                        'available': True, 'status': 'partial', 'reason': 'time_cap', 'reasons': ['time_cap'],
                        'partial': True, 'mount': '/home', 'scope': '/home (owner-readable)',
                        'total_bytes': 15 * 1024 ** 3, 'other_folders_bytes': 3 * 1024 ** 3, 'other_folders_count': 4,
                        'folders': [{'label': '~/evidence', 'path': '~/evidence', 'bytes': 12 * 1024 ** 3, 'collapsed': False, 'other_bytes': 0, 'children': []}],
                        'files': [{'path': '~/evidence/demo/<tag>.webm', 'bytes': 4 * 1024 ** 3}],
                    },
                    '/': {
                        'available': True, 'status': 'complete', 'partial': False, 'mount': '/', 'scope': '/ (owner-readable)',
                        'skipped_virtual': True, 'folders': [{'label': '/usr', 'path': '/usr', 'bytes': 5 * 1024 ** 3, 'collapsed': False}],
                        'files': [{'path': '/var/log/journal.bin', 'bytes': 1024 ** 3}],
                    },
                    '/boot': {'available': False, 'status': 'part_of_root', 'alias_of': '/', 'mount': '/boot'},
                },
            },
            sweep_id='sw-st', completed_at=now - 10.0,
        )
        parsed = system_view.read_monitor_storage(storage_path, now=now)
        self.assertTrue(parsed['available'])
        self.assertEqual(parsed['disk_forecast']['/home']['status'], 'warn')
        self.assertEqual(parsed['disk_forecast']['/home']['days_to_full'], 3.2)
        self.assertTrue(parsed['space_scan']['available'])
        self.assertTrue(parsed['space_scan']['partial'])
        self.assertEqual(parsed['space_scan']['reasons'], ['time_cap', 'unreadable_entries'])
        self.assertEqual(parsed['space_scan']['other_folders_bytes'], 3 * 1024 ** 3)
        self.assertEqual(parsed['space_scan']['other_folders_count'], 4)
        self.assertEqual(parsed['space_scan']['folders'][0]['children'][0]['label'], 'demo')
        self.assertEqual(parsed['space_scan']['folders'][0]['children'][0]['children'][0]['label'], 'runs')
        self.assertEqual(parsed['space_scan']['files'][0]['path'], '~/evidence/demo/<tag>.webm')
        self.assertEqual(parsed['space_scan']['mounts']['/']['folders'][0]['label'], '/usr')
        self.assertEqual(parsed['space_scan']['mounts']['/boot']['status'], 'part_of_root')

        # Stale envelope (> 2 * interval_s) marks storage stale.
        self.assertEqual(system_view.read_monitor_storage(storage_path, now=now + 700)['status'], 'stale')

        # Stale space_scan (> 36 h) while envelope is fresh marks only space_scan stale.
        om_monitor.publish_monitor_storage(
            storage_path,
            {'/': {'status': 'steady'}, '/home': {'status': 'steady'}, '/boot': {'status': 'steady'}},
            {
                'available': True, 'status': 'complete', 'partial': False,
                'mount': '/home', 'part_of_root': False, 'root': '~', 'day': '2026-12-01',
                'scanned_at': now - (40 * 3600), 'folders': [], 'files': [],
            },
            sweep_id='sw-oldscan', completed_at=now - 5.0,
        )
        old_scan = system_view.read_monitor_storage(storage_path, now=now)
        self.assertTrue(old_scan['available'])
        self.assertFalse(old_scan['space_scan']['available'])
        self.assertEqual(old_scan['space_scan']['status'], 'stale')

        # Sustained & recovering memory-pressure fields preserved through monitor -> system_view reader.
        om_monitor.publish_monitor_findings(
            self.findings_path,
            [om_monitor.finding('dev', 'pressure:memory', 'PASS', 'some avg60=1.20%, full avg60=0.00%', source='pressure')],
            sweep_id='sw-mem', completed_at=now - 5.0,
            state={'keys': {'dev/pressure:memory': {
                'phase': 'open', 'bad': 0, 'good': 1, 'level': 'WARN',
                'cause_detail': 'some avg60=15.00%, full avg60=1.20%', 'cause_sweeps': 3,
                'since': om_monitor.iso(now - 600),
            }}},
        )
        mf = system_view.read_monitor_findings(self.findings_path, now=now)
        self.assertEqual(mf['status'], 'complete')
        p_item = {it['key']: it for it in mf['items']}['dev/pressure:memory']
        self.assertTrue(p_item['sustained'])
        self.assertEqual(p_item['phase'], 'open')
        self.assertEqual(p_item['sample_state'], 'recovering')
        self.assertEqual(p_item['bad_sweeps'], 3)
        self.assertEqual(p_item['good_sweeps'], 1)
        self.assertEqual(p_item['recover_sweeps'], om_monitor.RECOVER_SWEEPS)
        self.assertIn('some avg60=15.00%', p_item['cause_detail'])
        self.assertIn('some avg60=1.20%', p_item['current_detail'])
        self.assertNotIn('command', p_item)
        self.assertNotIn('hint', p_item)




class MemoryBreakdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_storage_memory_services_and_tools_parsing_and_snapshot_wiring(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = 1775000000.0
            storage_path = pathlib.Path(tmp) / 'monitor-storage.json'

            om_monitor.publish_monitor_storage(
                storage_path,
                {'/': {'status': 'steady'}, '/home': {'status': 'steady'}, '/boot': {'status': 'steady'}},
                {'available': False, 'status': 'pending', 'reason': 'awaiting_nightly_window'},
                memory_services={
                    'available': True, 'status': 'partial', 'reason': 'dir_cap', 'reasons': ['dir_cap'],
                    'partial': True, 'metric': 'cgroup_memory_current', 'cadence_s': 300,
                    'sampled_at': now - 10.0, 'total_groups': 3, 'other_bytes': 128 * 1024 ** 2, 'other_count': 1,
                    'items': [
                        {'name': 'orca-serve.service', 'bytes': 4 * 1024 ** 3},
                        {'name': 'om-browser.service', 'bytes': 2 * 1024 ** 3},
                    ],
                },
                memory_tools={
                    'available': True, 'status': 'complete', 'partial': False,
                    'metric': 'summed_rss', 'cadence_s': 300, 'sampled_at': now - 10.0,
                    'total_groups': 2, 'other_bytes': 0, 'other_count': 0, 'other_procs': 0,
                    'items': [
                        {'name': 'chromium', 'bytes': 2 * 1024 ** 3, 'procs': 12},
                        {'name': 'node', 'bytes': 1 * 1024 ** 3, 'procs': 4},
                    ],
                },
                sweep_id='sw-mem', completed_at=now - 5.0,
            )

            parsed = system_view.read_monitor_storage(storage_path, now=now)
            self.assertTrue(parsed['available'])
            ms = parsed['memory_services']
            self.assertTrue(ms['available'])
            self.assertEqual(ms['status'], 'partial')
            self.assertTrue(ms['partial'])
            self.assertEqual(ms['reasons'], ['dir_cap'])
            self.assertEqual(ms['metric'], 'cgroup_memory_current')
            self.assertEqual(ms['items'][0]['name'], 'orca-serve.service')
            self.assertEqual(ms['other_count'], 1)

            mt = parsed['memory_tools']
            self.assertTrue(mt['available'])
            self.assertEqual(mt['status'], 'complete')
            self.assertEqual(mt['metric'], 'summed_rss')
            self.assertEqual(mt['items'][0]['name'], 'chromium')
            self.assertEqual(mt['items'][0]['procs'], 12)

            # Stale storage marks both memory_services and memory_tools stale.
            stale = system_view.read_monitor_storage(storage_path, now=now + 700.0)
            self.assertFalse(stale['available'])
            self.assertEqual(stale['memory_services']['status'], 'stale')
            self.assertEqual(stale['memory_tools']['status'], 'stale')

            view = system_view.SystemView(
                storage_path=storage_path,
                read_om=lambda: {'releases': {'available': False}, 'agents': {'available': False, 'working': None}},
                read_findings=lambda: {'available': False, 'status': 'missing', 'reason': 'missing', 'sweep_at': None, 'items': [], 'omitted': 0, 'incomplete': False},
                read_memory_fn=lambda: {'checked': True, 'memory_bytes': {'MemTotal': 62 * 1024 ** 3, 'MemAvailable': 32 * 1024 ** 3}},
                read_pressure_fn=lambda: {k: {'checked': True, 'some_avg60': 0.0, 'full_avg60': 0.0} for k in ('cpu', 'memory', 'io')},
                read_load_fn=lambda: {'checked': True, 'values': [1.0, 0.9, 0.8]},
                read_disks_fn=lambda: {'/': {'status': 'not_checked', 'mount': '/'}, '/home': {'status': 'not_collected', 'mount': '/home'}, '/boot': {'status': 'not_checked', 'mount': '/boot'}},
                wall_clock=lambda: now,
            )
            snap = await view.snapshot(machine_only=True)
            self.assertNotIn('memory_services', snap)
            self.assertTrue(snap['storage']['memory_services']['available'])
            self.assertEqual(snap['storage']['memory_services']['items'][0]['name'], 'orca-serve.service')
            self.assertTrue(snap['storage']['memory_tools']['available'])
            self.assertEqual(snap['storage']['memory_tools']['items'][0]['name'], 'chromium')

    async def test_memory_tools_overflow_only_other_preserved_by_reader(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = 1775000000.0
            storage_path = pathlib.Path(tmp) / 'monitor-storage.json'
            om_monitor.publish_monitor_storage(
                storage_path,
                {'/': {'status': 'steady'}, '/home': {'status': 'steady'}, '/boot': {'status': 'steady'}},
                {'available': False, 'status': 'pending', 'reason': 'awaiting_nightly_window'},
                memory_tools={
                    'available': True, 'status': 'partial', 'reason': 'group_cap', 'reasons': ['group_cap'],
                    'partial': True, 'metric': 'summed_rss', 'cadence_s': 300, 'sampled_at': now - 5.0,
                    'total_groups': 2, 'other_bytes': 512 * 1024 ** 2, 'other_count': 0,
                    'other_procs': 3, 'other_overflow': True,
                    'items': [
                        {'name': 'chromium', 'bytes': 2 * 1024 ** 3, 'procs': 10},
                        {'name': 'node', 'bytes': 1 * 1024 ** 3, 'procs': 4},
                    ],
                },
                sweep_id='sw-ov', completed_at=now - 5.0,
            )
            parsed = system_view.read_monitor_storage(storage_path, now=now)
            mt = parsed['memory_tools']
            self.assertTrue(mt['available'])
            self.assertTrue(mt['partial'])
            self.assertEqual(mt['other_count'], 0)
            self.assertEqual(mt['other_procs'], 3)
            self.assertEqual(mt['other_bytes'], 512 * 1024 ** 2)
            self.assertTrue(mt['other_overflow'])

            # Also infers other_overflow when group_cap + other_bytes > 0 is present without the explicit flag.
            raw = json.loads(storage_path.read_text(encoding='utf-8'))
            raw['memory_tools'].pop('other_overflow', None)
            inferred = system_view.parse_monitor_storage(raw, now=now)['memory_tools']
            self.assertTrue(inferred['other_overflow'])
            self.assertEqual(inferred['other_count'], 0)
            self.assertEqual(inferred['other_bytes'], 512 * 1024 ** 2)

    async def test_delayed_monitor_sweep_route_timestamp_and_freshness(self):
        import om_admin_store as st
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor/instance')
            store.init()
            store.update_state(lambda s: s.update(setup={'release': '4.0.0', 'at': '2026-10-05T12:00:00+00:00'},
                                                  mode='normal'))
            om_monitor.enable(store, by='test')
            mon_root = root / 'monitor'
            t0 = 1775000000.0
            now_t = [t0]

            def slow_collector():
                # Simulate a 500 s delay during sweep before memory collectors start.
                now_t[0] = t0 + 500.0
                return {'findings': [], 'covers': []}

            def ms_collector(ts):
                now_t[0] += 5.0
                return {
                    'available': True, 'status': 'complete', 'partial': False,
                    'metric': 'cgroup_memory_current', 'cadence_s': 300, 'sampled_at': round(float(ts), 3),
                    'total_groups': 1, 'other_bytes': 0, 'other_count': 0,
                    'items': [{'name': 'orca-serve.service', 'bytes': 2 * 1024 ** 3}],
                }

            def mt_collector(ts):
                now_t[0] += 5.0
                return {
                    'available': True, 'status': 'complete', 'partial': False,
                    'metric': 'summed_rss', 'cadence_s': 300, 'sampled_at': round(float(ts), 3),
                    'total_groups': 1, 'other_bytes': 0, 'other_count': 0, 'other_procs': 0, 'other_overflow': False,
                    'items': [{'name': 'python3', 'bytes': 512 * 1024 ** 2, 'procs': 2}],
                }

            m = om_monitor.Monitor(
                root=mon_root, store=store, collectors={'slow': slow_collector},
                relay=lambda *a, **kw: {'ok': True},
                clock=lambda: now_t[0], watch_upkeep=lambda now: {},
                quota_upkeep=lambda *a, **kw: {'status': 'ok'},
                memory_services_collector=ms_collector,
                memory_tools_collector=mt_collector,
            )
            m.sweep()

            # Read at t0 + 700 s: sweep-start t0 would be stale (700 > 2*300),
            # but actual collector start times (t0+500, t0+505) and completed_at (t0+510) are fresh.
            read_now = t0 + 700.0
            storage_path = mon_root / 'monitor-storage.json'
            view = system_view.SystemView(
                storage_path=storage_path,
                read_om=lambda: {'releases': {'available': False}, 'agents': {'available': False, 'working': None}},
                read_findings=lambda: {'available': False, 'status': 'missing', 'reason': 'missing', 'sweep_at': None, 'items': [], 'omitted': 0, 'incomplete': False},
                read_memory_fn=lambda: {'checked': True, 'memory_bytes': {'MemTotal': 62 * 1024 ** 3, 'MemAvailable': 32 * 1024 ** 3}},
                read_pressure_fn=lambda: {k: {'checked': True, 'some_avg60': 0.0, 'full_avg60': 0.0} for k in ('cpu', 'memory', 'io')},
                read_load_fn=lambda: {'checked': True, 'values': [1.0, 0.9, 0.8]},
                read_disks_fn=lambda: {'/': {'status': 'not_checked', 'mount': '/'}, '/home': {'status': 'not_collected', 'mount': '/home'}, '/boot': {'status': 'not_checked', 'mount': '/boot'}},
                wall_clock=lambda: read_now,
            )
            snap = await view.snapshot(machine_only=True)
            self.assertTrue(snap['storage']['available'])
            self.assertTrue(snap['storage']['memory_services']['available'])
            self.assertEqual(snap['storage']['memory_services']['status'], 'complete')
            self.assertEqual(snap['storage']['memory_services']['sampled_at'], t0 + 500.0)
            self.assertTrue(snap['storage']['memory_tools']['available'])
            self.assertEqual(snap['storage']['memory_tools']['status'], 'complete')
            self.assertEqual(snap['storage']['memory_tools']['sampled_at'], t0 + 505.0)


class ResolveTailscalePeerTargetsTests(unittest.TestCase):
    def setUp(self):
        self.view = _gateway_view(self)

    def test_exact_four_peer_identities_and_tailscale_ip_validation(self):
        doc = {
            'Self': {'HostName': om_core.DEV_HOST, 'Online': True, 'TailscaleIPs': ['100.64.0.11']},
            'Peer': {
                'k1': {
                    'HostName': FIRST, 'DNSName': f'{FIRST}.tailnet.ts.net.', 'Online': True,
                    'TailscaleIPs': ['192.168.99.29', 'fd7a:115c:a1e0::1', '100.64.0.12'],
                },
                'k2': {
                    'HostName': SECOND, 'Online': False, 'LastSeen': '2026-12-06T06:00:00Z',
                    'TailscaleIPs': ['fd7a:115c:a1e0::2'],
                },
                'k3': {
                    'HostName': 'phone', 'Online': True,
                    'TailscaleIPs': ['100.64.0.11', '100.64.0.17'],
                },
                'k4': {
                    'HostName': om_core.EDGE_HOST, 'Online': True,
                    'TailscaleIPs': ['100.64.0.26'],
                },
                'k5': {
                    'HostName': 'rogue-extra-node', 'Online': True,
                    'TailscaleIPs': ['100.64.0.36'],
                },
            },
        }
        targets = self.view.resolve_tailscale_peer_targets(doc, fold_address='100.64.0.17')
        self.assertEqual(tuple(targets.keys()), (*om_core.WORKSTATIONS, 'fold', 'edge'))
        self.assertEqual(targets[FIRST]['label'], FIRST)
        self.assertEqual(targets[FIRST]['ip'], '100.64.0.12')  # prefers IPv4 tailnet over IPv6/LAN
        self.assertEqual(targets[SECOND]['label'], SECOND)
        self.assertEqual(targets[SECOND]['ip'], 'fd7a:115c:a1e0::2')  # IPv6 ULA fallback
        self.assertFalse(targets[SECOND]['online'])
        self.assertEqual(targets['fold']['label'], 'phone')
        self.assertEqual(targets['fold']['ip'], '100.64.0.17')  # skips Self IP 100.64.0.11
        self.assertEqual(targets['edge']['label'], om_core.EDGE_HOST)
        self.assertEqual(targets['edge']['ip'], '100.64.0.26')

    def test_rejects_non_tailnet_ips_and_malformed_status(self):
        doc = {
            'Self': {'HostName': om_core.DEV_HOST, 'Online': True, 'TailscaleIPs': ['100.64.0.11']},
            'Peer': {
                'k1': {'HostName': FIRST, 'Online': True, 'TailscaleIPs': ['127.0.0.1', '10.0.0.5', '100.64.0.11']},
            },
        }
        targets = self.view.resolve_tailscale_peer_targets(doc)
        self.assertTrue(targets[FIRST]['found'])
        self.assertIsNone(targets[FIRST]['ip'])
        self.assertFalse(targets['fold']['found'])

        empty = self.view.resolve_tailscale_peer_targets('not-a-dict')
        self.assertEqual(tuple(empty.keys()), (*om_core.WORKSTATIONS, 'fold', 'edge'))
        self.assertTrue(all(not t['found'] and t['ip'] is None for t in empty.values()))


if __name__ == '__main__':
    unittest.main()
