"""Configured display times, local calendar boundaries and owner storage paths (os#2)."""
from __future__ import annotations

import datetime as dt
import hashlib
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import support
import om_afk as afk
import om_core as core
import om_delivery_admission as admission
import om_hermes_broker as broker
import om_lead_mail as mail
import om_monitor as monitor
import om_orca_quota as quota
import om_owner_requests as requests
import om_priority as priority
import om_release as release
import om_report as report
import om_roles_thin as roles
import om_settings as settings
import om_shared_fmt as fmt
import om_start_ready as start_ready
import om_telegram_relay as relay
import om_telegram_results as results
from om_work import analyst_plans, board, projection, status, token_usage


def configured(zone):
    return patch.object(settings, 'core_snapshot', return_value=dict(settings.fallback_values(), time_zone=zone))


class DisplayTimeTests(unittest.TestCase):
    def test_display_zone_changes_after_import(self):
        # Independent fixed offsets reproduce the old Shanghai clock and Berlin's two seasonal clocks.
        for zone, month, hours in (('Asia/Shanghai', 1, 8), ('Europe/Berlin', 1, 1),
                                   ('Europe/Berlin', 7, 2), ('Asia/Shanghai', 7, 8)):
            with self.subTest(zone=zone, month=month), configured(zone):
                instant = dt.datetime(2026, month, 15, 11, 2, tzinfo=dt.timezone.utc)
                expected = instant.astimezone(dt.timezone(dt.timedelta(hours=hours)))
                suffix = ' China time' if zone == 'Asia/Shanghai' else ''
                self.assertEqual(fmt.display_timezone_name(), zone)
                self.assertIsInstance(fmt.display_tz(), ZoneInfo)
                self.assertEqual(fmt.display_tz().key, zone)
                self.assertEqual(fmt.zone_suffix(), suffix)
                self.assertEqual(fmt.zone_suffix('Asia/Shanghai'), ' China time')
                self.assertEqual(fmt.zone_suffix('Europe/Berlin'), '')
                self.assertEqual(fmt.zone_suffix('Asia/Singapore'), '')
                for check in (self.check_clocks, self.check_calendar, self.check_records,
                              self.check_status, self.check_telegram, self.check_card_failure):
                    with self.subTest(check=check.__name__):
                        check(instant, expected, suffix)

    def check_clocks(self, instant, local, suffix):
        at = instant.timestamp()
        hhmm = local.strftime('%H:%M')
        weekday = local.strftime('%a %H:%M')
        self.assertEqual(fmt.short_time(at, at), hhmm)
        self.assertEqual(fmt.short_time(instant.isoformat(), at + 86400), weekday)
        self.assertEqual(fmt.short_time(at, at + 7 * 86400), f'{local:%b} {local.day}')
        self.assertEqual(report.when(instant.isoformat(), short_china=True), weekday)
        self.assertEqual(relay.format_china_time(at, at), hhmm)
        self.assertEqual(relay.format_china_time(at), weekday)
        self.assertEqual(requests.expiry_words({'created_at': at - 60, 'expires_at': at}), f'Expires {hhmm}.')
        self.assertEqual(requests.expiry_words({'created_at': at - 86400, 'expires_at': at}), f'Expires {weekday}.')
        self.assertEqual(relay.quota_notice_text(at, at - 60),
                         f"Hermes's model quota is out right now (expected back around {hhmm}{suffix}). "
                         "Your message is kept and will be handed to Hermes then.")
        self.assertEqual(quota._format_china_dow_clock(at), weekday)
        self.assertEqual(quota._hour_and_day(at), (local.strftime('%Y-%m-%dT%H'), local.date().isoformat()))
        self.assertEqual(token_usage._iso_china(at), local.isoformat())
        self.assertEqual(projection.iso(at), local.isoformat())
        self.assertEqual(projection._quota_deadline(at), local.isoformat())

        agents = [
            dict(node='role:programme/director', role='director', status='working', handle='term_dir'),
            dict(node='role:os/lead', role='lead', project='os', status='working', handle='term_lead'),
        ]
        event = {'seq': 1, 'id': 'm1', 'ts': instant.isoformat(), 'kind': 'done', 'summary': 'done slice',
                 'from': dict(id='lead:os', role='lead', handle='term_lead', observed_handle='term_lead'),
                 'to': {'id': 'director'}}
        rows = board._agents_log_rows(agents, [event], now=at)
        self.assertEqual(rows[0][:4], [hhmm, 'role:os/lead', 'worker_done', '↑'])

    def check_calendar(self, instant, local, suffix):
        at = instant.timestamp()
        midnight = local.replace(hour=0, minute=0)
        monday = midnight - dt.timedelta(days=local.weekday())
        week = local.strftime('%G-W%V')
        self.assertEqual(admission.china_week_bounds(week),
                         (monday.timestamp(), (monday + dt.timedelta(days=7)).timestamp()))
        self.assertEqual(admission.china_iso_week(monday.timestamp()), week)
        self.assertNotEqual(admission.china_iso_week(monday.timestamp() - 1), week)
        self.assertEqual(admission._recent_china_weeks(monday.timestamp(), 1), [week])
        self.assertEqual(priority._recheck_ends(local.strftime('%b %d at %H:%M'), at), at)
        self.assertEqual(token_usage._china_midnight(at).isoformat(), midnight.isoformat())
        for delta in (-1, 0):
            stamp = midnight.timestamp() + delta
            day = (midnight + dt.timedelta(seconds=delta)).date().isoformat()
            self.assertEqual(board._closure_counts([], stamp)['through'], day)
            with patch.object(analyst_plans, 'datetime') as clock:
                clock.now.side_effect = lambda tz: dt.datetime.fromtimestamp(stamp, tz)
                self.assertEqual(analyst_plans._format_closed_date(None), day)

        for hour, due in ((3, True), (6, False)):
            boundary = midnight.replace(hour=hour).timestamp()
            self.assertEqual(monitor.should_run_space_scan({}, boundary - 1), not due)
            self.assertEqual(monitor.should_run_space_scan({}, boundary), due)
        pending = monitor.Monitor(collectors={})._resolve_space_scan({}, {}, at)
        self.assertEqual(pending['next_window'], '03:00-06:00' + suffix)

        slot = midnight.replace(hour=9)
        job = dict(id='digest', name=broker.OM_DIGEST_NAME, script=broker.OM_DIGEST_SCRIPT,
                   enabled=True, no_agent=True, state='scheduled', deliver='local',
                   schedule=dict(kind='cron', expr='0 9,21 * * *'),
                   next_run_at=slot.astimezone(dt.timezone.utc).isoformat())
        with patch.object(broker, 'OM_DIGEST_JOB', job['id']):
            mode, observed = broker.om_digest_slot([job], slot.timestamp() + 60)
            self.assertEqual(mode, 'local')
            self.assertEqual(observed.isoformat(), slot.isoformat())

    def test_berlin_weeks_span_clock_changes(self):
        with configured('Europe/Berlin'):
            for week, hours in (('2026-W13', 167), ('2026-W43', 169)):
                start, end = admission.china_week_bounds(week)
                self.assertEqual(end - start, hours * 3600)
                self.assertEqual(admission.china_iso_week(end - 1), week)
                self.assertNotEqual(admission.china_iso_week(end), week)

    def check_records(self, instant, local, suffix):
        at = instant.timestamp()
        stamp = local.isoformat()
        row = dict(boot_id='boot', started_ticks=1, started_at=at, words='away')
        with patch.object(afk.st, 'boot_id', return_value='boot'), patch.object(afk.st, 'boottime_ns', return_value=2), \
                patch.object(afk, '_read', return_value=row):
            view = afk.delegated_window_locked(None, clock=lambda: at)
        self.assertEqual(view['started_at'], stamp)

        tx = SimpleNamespace(to_version='1.2.3', source_commit='a' * 40, installed_release_changed=True,
                             install_receipt_at=instant.isoformat())
        with patch.object(release, 'read_sweep_ready', return_value=None), patch.object(release, 'atomic') as write:
            release.write_sweep_ready(tx)
        receipt = json.loads(write.call_args.args[1])
        self.assertEqual(receipt['history'][0]['completed_at'], stamp)
        self.assertEqual(receipt['review_depth_cutover_at'], stamp)

        for now in (at, instant):
            with tempfile.TemporaryDirectory() as tmp, patch.object(core, 'HOME', Path(tmp)), \
                    patch.object(roles, 'status_directory', return_value=os.open(tmp, os.O_RDONLY)), \
                    patch.object(mail.store, 'write_atomic'):
                mail._record_hook_event('PostToolBatch', reason='idle', now=now)
                self.assertEqual((Path(tmp) / 'hook.log').read_text(), f'{stamp} event=PostToolBatch reason=idle\n')

    def check_status(self, instant, local, suffix):
        at = instant.timestamp()
        day = f'{local:%b} {local.day}'
        moment = status._record_time(instant.isoformat())
        self.assertEqual(moment.isoformat(), local.isoformat())
        self.assertEqual(status._gateway_unknown(moment), f'unknown (last attempt {day} at {local:%H:%M}{suffix})')
        with patch.object(status, 'gateway_reading', return_value=(moment, '1.2.3', 'id')):
            self.assertEqual(status.release_lines({}, []),
                             [f'Dev unknown · Gateway 1.2.3 observed by edge.health on {day} at {local:%H:%M}{suffix}'])
        with patch.object(board, 'project', return_value={}):
            doc = status.generate(lambda name: {} if name in ('dev', 'orca') else [], now=at)
        for key in ('text', 'digest'):
            self.assertEqual(doc[key].splitlines()[0], f'OS status — {day} {local:%H:%M}{suffix}')
            if not suffix:
                self.assertNotIn('China time', doc[key])

        pools = {'codex': {'gap_spans': [[at - 7200, at]]}}
        history = {'available': True, 'days': [{'day': local.date().isoformat(), 'pools': pools}]}
        usage = projection.workboard_usage({}, history, at, paused_agents=[], soft_drained_agents=[])
        first = local - dt.timedelta(hours=2)
        self.assertIn(f'Daily quota chart: no codex readings {first:%a %H:%M} - {local:%a %H:%M}{suffix} '
                      '(2 h); shown as a gap, never as zero or one long interval', usage['gaps'])
        stale = projection.workboard_usage({}, {'stale': True}, at, paused_agents=[], soft_drained_agents=[])
        label = 'China' if suffix else 'local'
        self.assertIn(f'Daily quota chart: recorded history is stale (outside the current 7-day {label} window)',
                      stale['gaps'])
        if not suffix:
            self.assertNotIn('China', ' '.join(usage['gaps'] + stale['gaps']))

    def check_telegram(self, instant, local, suffix):
        # Capture the exact text used to look up a previous mailbox delivery without sending anything.
        words = 'Please check the queue'
        msg = dict(kind='message', update_id=10, message_id=11, forwarded=False, via_bot=False,
                   owner_words=words, text_sha256=hashlib.sha256(words.encode()).hexdigest(),
                   date=int(instant.timestamp()))
        req = dict(action='prefix', update_id=10, message_id=11, identity='ok', default_director=True,
                   prior_attempt=True, ingress=dict(ok=True, message=msg))
        admin = SimpleNamespace(store=SimpleNamespace(root=Path('/unused')), registered=[])
        with patch('om_admin_fam_pod.Native'), \
                patch.object(results, '_recover_prefix_receipt', return_value={'delivered': True}) as recover:
            results.relay_work(admin, req, {'kind': 'relay'})
        args = recover.call_args.kwargs
        self.assertEqual(args['mailbox_body'], args['body'] + f'\nTelegram sent {local:%b} {local.day}, {local:%H:%M}{suffix}.')

    def check_card_failure(self, instant, local, suffix):
        row = dict(id='card', epoch=1, reference='ref', revision=2, thread={'project': 'os'},
                   card={'status': 'refused', 'send_failure': 400})
        admin = Mock()
        admin.store.root = Path('/unused')
        admin.store.foreign.return_value = False
        admin.state.return_value = {'mode': 'normal', 'epoch': 1}
        service = requests.Service(admin, native=Mock(), clock=instant.timestamp)

        def update(ident, change):
            change(row)
            return row

        with patch.object(service.requests, 'update', side_effect=update), \
                patch.object(service.requests, 'get', return_value=row), \
                patch.object(requests, 'card_notice_run', return_value='run'), \
                patch.object(requests, 'missing_card_receipt', return_value=True), \
                patch('om_admin_fam_pod.send_to_run', return_value={}) as send:
            service._card_failure_notice(row)
        self.assertEqual(send.call_args.args[3],
                         'Telegram card card / ref revision 2. '
                         f'Not delivered. No confirmed Telegram delivery at {local:%H:%M}{suffix}. '
                         'Telegram refused the card (HTTP 400). '
                         'If the card has been answered, closed or replaced since then, no action is needed. '
                         'Otherwise, check whether j3w1 received it. If it did not arrive and is still needed, use a new revision.')

    def test_policy_templates_keep_default_bytes_and_name_other_zones(self):
        for path, text in (('AGENTS.md', 'short China times'), ('roles/director.md', '09:00 and 21:00 China')):
            raw = (support.ROOT / 'kit/templates' / path).read_bytes()
            template = raw.decode('utf-8')
            self.assertIn(text, template)
            with configured('Asia/Shanghai'):
                self.assertEqual(settings.render_policy_identity(template).encode('utf-8'), raw)
            with configured('Europe/Berlin'):
                rendered = settings.render_policy_identity(template)
                self.assertEqual(rendered, template.replace(text, text.replace('China', 'Europe/Berlin')))
                self.assertNotIn('China', rendered)

    def test_display_time_zone_falls_back_on_partial_core_snapshot(self):
        with patch.object(settings, 'core_snapshot', return_value={'owner_name': 'alex'}):
            self.assertEqual(settings.display_time_zone(), 'Asia/Shanghai')
            self.assertEqual(fmt.display_tz().key, 'Asia/Shanghai')


class ConfiguredHomeTests(unittest.TestCase):
    def test_mount_selection_and_owner_summary(self):
        for home, aliases, mount, rel in (
            ('/home/j3w1', {}, '/home', 'j3w1'),
            ('/home/j3w1', {'/home': '/'}, '/', 'home/j3w1'),
            ('/srv/users/alex', {}, '/', 'srv/users/alex'),
        ):
            with self.subTest(home=home, aliases=aliases), patch.object(core, 'HOME', Path(home)), \
                    patch.object(core, 'OWNER', Path(home).name), configured('Asia/Shanghai'):
                # Load the module as it would start on this machine, without changing other tests' defaults.
                with patch.dict(sys.modules):
                    del sys.modules['om_monitor']
                    mon = importlib.import_module('om_monitor')
                self.assertEqual(mon.SPACE_SCAN_ROOT, Path(home))
                runner = Mock(return_value={'available': True})
                service = mon.Monitor(space_scan_runner=runner)
                now = dt.datetime(2026, 1, 15, 4, tzinfo=dt.timezone(dt.timedelta(hours=8))).timestamp()
                service._resolve_space_scan({}, {'aliases': aliases}, now)
                specs = runner.call_args.kwargs['mount_specs']
                self.assertEqual(specs, [
                    {'mount': m, 'path': m, 'owner_home_rel': rel if m == mount else None}
                    for m in ('/', '/home', '/boot') if m not in aliases
                ])
                self.assertEqual(runner.call_args.kwargs['mount'], mount)
                self.assertEqual(runner.call_args.kwargs['part_of_root'], bool(aliases))
                pending = service._resolve_space_scan({}, {'aliases': aliases}, now + 6 * 3600)
                self.assertEqual(pending['mount'], mount)
                with tempfile.TemporaryDirectory() as tmp:
                    # Replace only the physical roots. Keep the exact mount names and relative paths.
                    roots = {'/': Path(tmp) / 'root', '/home': Path(tmp) / 'home', '/boot': Path(tmp) / 'boot'}
                    for root in roots.values():
                        root.mkdir()
                    work = roots[mount] / rel / 'work'
                    work.mkdir(parents=True)
                    (work / 'sample.bin').write_bytes(b'x' * 16384)
                    fake_specs = [dict(sp, path=str(roots[sp['mount']])) for sp in specs]
                    scan = mon.collect_space_scan(mount_specs=fake_specs, aliases=aliases, now=now)
                    self.assertEqual(scan['mount'], mount)
                    self.assertEqual(scan['root'], '~' if mount == '/home' else '/')
                    self.assertEqual(scan['day'], '2026-01-15')
                    self.assertEqual([item['path'] for item in scan['files']], ['~/work/sample.bin'])
                    self.assertGreater(scan['total_bytes'], 0)

    def test_single_root_and_start_ready(self):
        for home in (Path('/home/j3w1'), Path('/srv/users/alex')):
            claude_dir = home / '.cache/om/claude-status'
            with self.subTest(home=home), patch.object(core, 'HOME', home), \
                    patch.object(roles, 'CLAUDE_STATUS_DIR', claude_dir):
                self.assertEqual(start_ready.default_start_ready_state_dir(), claude_dir / '.start-ready')
                with patch.object(monitor, '_scan_single_mount', return_value={'available': True}) as scan:
                    result = monitor.collect_space_scan()
                self.assertEqual(scan.call_args.args[0], home)
                self.assertEqual(scan.call_args.kwargs['owner_home_rel'], '')
                self.assertEqual(scan.call_args.kwargs['mount_label'], '/home' if home.parent == Path('/home') else '/')
                self.assertEqual(result['root'], '~')
            with self.subTest(home_only=home), patch.object(core, 'HOME', home):
                self.assertEqual(start_ready.default_start_ready_state_dir(), claude_dir / '.start-ready')


if __name__ == '__main__':
    unittest.main()
