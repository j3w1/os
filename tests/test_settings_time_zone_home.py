"""Configured display times, local calendar boundaries and owner storage paths (os#2)."""
from __future__ import annotations

import datetime as dt
import hashlib
import importlib
import json
import os
from pathlib import Path
import sqlite3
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
        fixed = instant.astimezone(fmt.LEGACY_STORAGE_TZ)
        fixed_midnight = fixed.replace(hour=0, minute=0)
        fixed_monday = fixed_midnight - dt.timedelta(days=fixed.weekday())
        fixed_week = fixed.strftime('%G-W%V')
        self.assertEqual(admission.china_week_bounds(fixed_week),
                         (fixed_monday.timestamp(), (fixed_monday + dt.timedelta(days=7)).timestamp()))
        self.assertEqual(admission.china_iso_week(fixed_monday.timestamp()), fixed_week)
        self.assertNotEqual(admission.china_iso_week(fixed_monday.timestamp() - 1), fixed_week)
        self.assertEqual(admission._recent_china_weeks(fixed_monday.timestamp(), 1), [fixed_week])
        self.assertEqual(priority._recheck_ends(local.strftime('%b %d at %H:%M'), at), at)
        self.assertEqual(token_usage._china_midnight(at).isoformat(), fixed_midnight.isoformat())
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

    def test_weekly_counters_stay_on_fixed_utc8_across_zone_switch(self):
        attempt = dt.datetime(2026, 1, 12, 1, 0, tzinfo=fmt.LEGACY_STORAGE_TZ).timestamp()
        with configured('Asia/Shanghai'):
            shanghai_week = admission.china_iso_week(attempt)
        with configured('Europe/Berlin'):
            berlin_week = admission.china_iso_week(attempt)
        self.assertEqual(shanghai_week, '2026-W03')
        self.assertEqual(berlin_week, shanghai_week)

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

    def test_parked_mailbox_recovers_legacy_and_saved_clock_without_resending(self):
        from om_admin_fam_pod import SERVICE_SENDER, request_id

        words = 'Please check the queue'
        stamp = int(dt.datetime(2026, 1, 15, 18, 2, tzinfo=dt.timezone.utc).timestamp())
        msg = dict(kind='message', update_id=10, message_id=11, forwarded=False, via_bot=False,
                   owner_words=words, text_sha256=hashlib.sha256(words.encode()).hexdigest(), date=stamp)
        req = dict(action='prefix', update_id=10, message_id=11, identity='ok', default_director=True,
                   ingress=dict(ok=True, message=msg))
        run = 'run_123456789abc'
        rid = request_id('tg:10:11', 'prefix-handover', SERVICE_SENDER)
        runtime = dict(runtimeId='fixture')
        with (tempfile.TemporaryDirectory() as tmp, configured('Europe/Berlin'),
              patch('om_admin_fam_pod.Native') as native,
              patch.object(results, '_target_role_run', return_value=(None, 'os')),
              patch.object(results, '_parked_director_mailbox', return_value=({'run': run}, 'fixture')),
              patch.object(results.st, 'admission_lock'), patch.object(roles, 'RoleRecords') as records):
            admin = SimpleNamespace(store=SimpleNamespace(root=Path(tmp)), registered=[])
            records.return_value.get_locked.return_value = {'run': run}
            orca = native.return_value.orca
            orca.side_effect = TimeoutError('reply lost')
            self.assertFalse(results.relay_work(admin, req, {'kind': 'relay'})['ok'])
            orca.assert_called_once()
            self.assertEqual(orca.call_args.args[:2], ('orchestration', 'send'))
            self.assertIn(rid, orca.call_args.args)
            body = next(arg.removeprefix('--body=') for arg in orca.call_args.args if arg.startswith('--body='))
            self.assertTrue(body.endswith('\nTelegram sent Jan 15, 19:02.'))
            base = body.rsplit('\n', 1)[0]
            legacy = base + '\nTelegram sent Jan 16, 02:02 China time.'
            orca.reset_mock(side_effect=True)
            saved = dict(id='msg_123456789abc', from_handle=SERVICE_SENDER, to_handle='run:' + run, run_id=run,
                         subject='CE owner handover (tg:10)', body=body)
            receipt = dict(requestId=rid, method='orchestration.send', state='completed', receipt=dict(message=saved))

            def retry(*, meta=runtime, request=rid, **changes):
                orca.return_value = dict(ok=True, _meta=meta, result=dict(
                    receipt, requestId=request, receipt=dict(message=dict(saved, **changes))))
                return results.relay_work(admin, dict(req, prior_attempt=True), {'kind': 'relay'})

            # Same-zone retry recovers the Berlin receipt without resending; a mid-flight zone change reports unconfirmed.
            self.assertTrue(retry()['mailbox_only'])
            with configured('America/New_York'):
                self.assertFalse(retry()['ok'])
            # Pre-upgrade Shanghai receipts recover under any configured zone via LEGACY_STORAGE_TZ.
            saved['body'] = legacy
            with patch.object(settings, 'fallback_values',
                              return_value=dict(settings.fallback_values(), time_zone='UTC')):
                self.assertTrue(retry()['mailbox_only'])
            for bad in (dict(body=legacy + ' '), dict(body=legacy.replace('02:02', '02:03')),
                        dict(request='wrong'), dict(meta={}), dict(run_id='run_aaaaaaaaaaaa'),
                        dict(subject='wrong'), dict(from_handle='wrong')):
                self.assertFalse(retry(**bad)['ok'])
            for call in orca.call_args_list:
                self.assertEqual(call.args, ('orchestration', 'request-show', '--request', rid, '--environment', 'local'))
                self.assertFalse(call.kwargs.get('write'))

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

    def test_legacy_storage_tz_ignores_fallback_changes_and_digest_keys_round_trip(self):
        old = dt.datetime(2026, 1, 15, 1, 5, tzinfo=dt.timezone(dt.timedelta(hours=8))).timestamp()
        point = dict(used_percent=10, updated_at=old, resets_at=old + 86400)
        row = dict(hour='2026-01-15T01', day='2026-01-15', sampled_at=old, pools={'codex': point}, fable_weekly=None)
        with tempfile.TemporaryDirectory() as tmp, configured('Europe/Berlin'), \
                patch.object(settings, 'fallback_values',
                             return_value=dict(settings.fallback_values(), time_zone='UTC')):
            path = Path(tmp) / quota.HISTORY_NAME
            path.write_text(json.dumps(dict(schema='ce-orca-quota-history/v1', samples=[row])))
            rows, error = quota._load_history(path)
            self.assertIsNone(error)
            self.assertEqual(len(rows), 1)

        # Build, match (relay regex + heading), and read back digest keys across every zone form.
        keys = {}
        for zone, expected_prefix in (
            ('Asia/Shanghai', 'om-digest:'),
            ('Europe/Berlin', 'om-digest:Europe/Berlin:'),
            ('America/Lima', 'om-digest:America/Lima:'),
            ('America/Argentina/Buenos_Aires', 'om-digest:America/Argentina/Buenos_Aires:'),
            ('Etc/GMT+5', 'om-digest:Etc/GMT+5:'),
        ):
            with self.subTest(zone=zone), configured(zone):
                slot = dt.datetime(2026, 11, 20, 9, 0, tzinfo=fmt.display_tz())
                sent_at = slot.timestamp() + 30
                weekday = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')[slot.weekday()]
                html = f'🗞 <b>OS digest · {weekday} 09:00</b>\nAll clear.'
                captured = {}

                class FakeAdmin:
                    store = SimpleNamespace(state=lambda: {'mode': 'normal', 'setup': {'completed': True}},
                                            foreign=lambda: False)

                    def relay(self, req):
                        captured.update(req)
                        return {'ok': True, 'message_id': 42}

                peer = SimpleNamespace(uid=1000, check=lambda: None)
                with patch.object(broker.time, 'time', return_value=sent_at), \
                        patch.object(broker, 'read_om_digest_job', return_value=('local', slot)), \
                        patch('om_admin.Admin', FakeAdmin), \
                        patch('om_work.status.scheduled_digest', return_value=html):
                    res = broker.send_om_digest({'action': 'om.digest'}, {'kind': 'gateway'}, peer)
                self.assertEqual(res['state'], 'sent')
                key = captured['dedupe_key']
                self.assertEqual(key, expected_prefix + '2026-11-20T09:00')
                self.assertIsNotNone(relay.OM_DIGEST_KEY.fullmatch(key))
                self.assertEqual(key[-5:], '09:00')
                keys[zone] = (key, sent_at, html)
                receipt = dict(
                    since=sent_at, digest_html=html, messages=[42], layout=2, uncertain=False,
                    fingerprint=relay.Relay._notice_fingerprint(html, False, None),
                )
                readback = status._last_digest_sent({key: receipt}, sent_at + 10)
                self.assertEqual(readback, dt.datetime.fromtimestamp(sent_at, fmt.display_tz()).isoformat(timespec='seconds'))
        # Same-date Shanghai and Lima slots do not collide, and legacy Shanghai receipts stay readable in Lima.
        self.assertNotEqual(keys['Asia/Shanghai'][0], keys['America/Lima'][0])
        sh_key, sh_at, sh_html = keys['Asia/Shanghai']
        sh_receipt = dict(
            since=sh_at, digest_html=sh_html, messages=[42], layout=2, uncertain=False,
            fingerprint=relay.Relay._notice_fingerprint(sh_html, False, None),
        )
        with configured('America/Lima'):
            self.assertEqual(
                status._last_digest_sent({sh_key: sh_receipt}, sh_at + 10),
                dt.datetime.fromtimestamp(sh_at, fmt.display_tz()).isoformat(timespec='seconds'),
            )


class CalendarHistoryTests(unittest.TestCase):
    def poll(self, root, at, *providers):
        limits = {name: dict(status='ok', updatedAt=int(at * 1000),
                             weekly=dict(usedPercent=20, windowMinutes=10080,
                                         resetsAt=int((at + 86400) * 1000))) for name in providers}
        with patch.object(quota, '_read_clock', return_value=lambda: at):
            result = quota.read_quota(now=at, state_dir=root, force_refresh=True,
                                      runner=lambda: dict(ok=True, result=dict(rateLimits=limits)))
        self.assertTrue(result['ok'])

    def test_legacy_quota_history_survives_append_and_zone_change(self):
        old = dt.datetime(2026, 1, 15, 1, 5, tzinfo=dt.timezone(dt.timedelta(hours=8))).timestamp()
        point = dict(used_percent=10, updated_at=old, resets_at=old + 86400)
        row = dict(hour='2026-01-15T01', day='2026-01-15', sampled_at=old,
                   pools={'codex': point}, fable_weekly=None)
        with tempfile.TemporaryDirectory() as tmp, configured('Europe/Berlin'):
            path = Path(tmp) / quota.HISTORY_NAME
            path.write_text(json.dumps(dict(schema='ce-orca-quota-history/v1', samples=[row])))
            daily = quota.read_daily_usage(now=old, state_dir=tmp)
            self.assertEqual(daily['days'][0]['first_hour'], '2026-01-14T18')
            self.poll(tmp, old + 3600, 'codex')
            self.assertEqual(quota.read_daily_usage(now=old + 3600, state_dir=tmp)['sample_count'], 2)
            with configured('America/New_York'):
                self.poll(tmp, old + 7200, 'codex')
                rows, error = quota._load_history(path)
                self.assertIsNone(error)
                self.assertEqual([r['sampled_at'] for r in rows], [old, old + 3600, old + 7200])
                self.assertEqual(rows[0]['hour'], '2026-01-14T12')

    def test_quota_partial_polls_keep_both_repeated_hours(self):
        first = dt.datetime(2026, 10, 25, 2, 5, tzinfo=ZoneInfo('Europe/Berlin'))
        second = first.replace(minute=30, fold=1)
        with tempfile.TemporaryDirectory() as tmp, configured('Europe/Berlin'):
            self.poll(tmp, first.timestamp(), 'claude', 'codex')
            self.poll(tmp, second.timestamp(), 'codex')
            rows, error = quota._load_history(Path(tmp) / quota.HISTORY_NAME)
            self.assertIsNone(error)
            self.assertEqual([r['sampled_at'] for r in rows], [first.timestamp(), second.timestamp()])
            self.assertNotIn('claude-max', rows[1]['pools'])
            daily = quota.read_daily_usage(now=second.timestamp(), state_dir=tmp)
            self.assertEqual(daily['sample_count'], 2)
            self.assertEqual(daily['days'][0]['pools']['codex']['samples'], 2)
            self.assertTrue(daily['days'][0]['pools']['claude-max']['partial_coverage'])

    def test_token_daily_buckets_stay_on_fixed_utc8_across_zone_switch(self):
        event = dt.datetime(2026, 1, 9, 1, 5, tzinfo=fmt.LEGACY_STORAGE_TZ)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            folder = home / '.config/orca/codex-runtime-home/home/sessions' / event.strftime('%Y/%m/%d')
            folder.mkdir(parents=True)
            thread = '00000000-0000-0000-0000-000000000001'
            path = folder / f'rollout-{event:%Y-%m-%dT%H-%M-%S}-{thread}.jsonl'
            payload = dict(thread_id=thread, response_id='resp_new', model='gpt-6.2-sol',
                           usage=dict(input_tokens=10000, output_tokens=2000, total_tokens=12000))
            record = dict(type='token_usage_record', timestamp=event.isoformat(), payload=payload)
            path.write_text(json.dumps(record) + '\n')
            path.chmod(0o600)
            os.utime(path, (event.timestamp(), event.timestamp()))
            db = sqlite3.connect(':memory:')
            self.addCleanup(db.close)
            day1 = dt.datetime(2026, 1, 15, 12, 0, tzinfo=fmt.LEGACY_STORAGE_TZ).timestamp()
            day2 = dt.datetime(2026, 1, 16, 12, 0, tzinfo=ZoneInfo('Europe/Berlin')).timestamp()
            with configured('Asia/Shanghai'), \
                    patch.object(token_usage, 'time', SimpleNamespace(time=lambda: day1, monotonic=lambda: 0)):
                usage1, _ = token_usage.collect(db, home=home, owner=os.getuid(), now=day1)
            with configured('Europe/Berlin'), \
                    patch.object(token_usage, 'time', SimpleNamespace(time=lambda: day2, monotonic=lambda: 0)):
                usage2, _ = token_usage.collect(db, home=home, owner=os.getuid(), now=day2)
            for usage in (usage1, usage2):
                days = [(d['date'], d['providers']['codex']['tokens']) for d in usage['daily']
                        if d['providers']['codex']['tokens']]
                self.assertEqual(days, [('2026-01-09', 12000)])

    def test_observations_install_receipts_and_digest_follow_fold_order(self):
        edge = dict(address='example.test', user='example', host_key='fixture')
        facts = dict(edge=edge, api_version=core.EDGE_API, capability='edge.health', hostname=None)
        for minute in (50, 10):
            with self.subTest(minute=minute), configured('Europe/Berlin'):
                first = dt.datetime(2026, 10, 25, 2, minute, tzinfo=fmt.display_tz())
                second = first.replace(minute=10, fold=1)
                reads, installs = [], []
                for i, at in enumerate((first, second), 1):
                    ident, version, commit = f'op-{i:012d}', f'1.0.{i}', str(i) * 40
                    state = 'succeeded' if i == 1 else 'failed'
                    reads.append(dict(id=ident, capability='edge.health', state=state, plan=dict(facts=facts),
                                      updated_at=at.isoformat(),
                                      steps=[dict(state=state, native=dict(version=version, checks={}))]))
                    release_info = dict(version=version, commit=commit)
                    tx = dict(status='complete', source_sha=commit, to_version=version)
                    installs.append(dict(id=ident, capability='dev.release.install', state='succeeded',
                                         plan=dict(facts=release_info), history=[dict(state='succeeded', at=at.isoformat())],
                                         steps=[dict(state='succeeded', native=dict(release=release_info, transaction=tx))],
                                         **{'class': 'M'}))
                dev = dict(state='ok', version='1.0.2', source_commit='2' * 40, manifest_digest='b' * 64)
                for order in (reads, reads[::-1]):
                    at, version, ident = status.gateway_reading(order, edge)
                    self.assertEqual((at.timestamp(), version, ident), (second.timestamp(), None, None))
                for order in (installs, installs[::-1]):
                    current = status._release_history(dev, order)['current']['dev']
                    self.assertEqual(current['record'], installs[1]['id'])
                    prior = status._release_history(None, order)['history']['dev']
                    self.assertEqual([row['version'] for row in prior], ['1.0.2', '1.0.1'])
                slot = first.replace(hour=9, minute=0)
                now = slot.timestamp()
                data = dict(operations=installs[::-1], dev={})
                with (patch.object(board, '_cached', return_value=({'work': []}, now)),
                      patch.object(board, '_view_owner_cards', return_value={}),
                      patch.object(board, 'Board') as steps,
                      patch.object(status, 'Sources', return_value=data.get),
                      patch.object(status, '_digest_host_items', return_value=[]),
                      patch.object(status, '_digest_plans', return_value=[]),
                      patch.object(status, '_digest_weekly_delivery', return_value=None),
                      patch.object(status, 'scheduled_html') as render):
                    steps.return_value.read.return_value = {'steps': []}
                    status.scheduled_digest(SimpleNamespace(store=None), slot, now)
                self.assertEqual([op['id'] for op in render.call_args.args[5]], [op['id'] for op in installs])
                self.assertEqual([item['version'] for item in render.call_args.args[6]], ['1.0.1', '1.0.2'])

    def test_quota_gaps_measure_elapsed_hours_across_both_clock_changes(self):
        with configured('Europe/Berlin'):
            for month, day, hours in ((3, 29, 2), (10, 25, 4)):
                first = dt.datetime(2026, month, day, 1, 30, tzinfo=fmt.display_tz())
                last = first.replace(hour=4)
                rows = [dict(updated_at=t.timestamp(), resets_at=last.timestamp() + 86400, used_percent=10)
                        for t in (first, last)]
                series = quota._accumulate_series(rows, lambda row: row)
                key = first.date().isoformat()
                daily = dict(available=True, days=[dict(day=key, pools={'codex': series[key]})])
                usage = projection.workboard_usage({}, daily, last.timestamp(), paused_agents=[], soft_drained_agents=[])
                self.assertIn(f'no codex readings Sun 01:30 - Sun 04:30 ({hours} h)', ' '.join(usage['gaps']))

    def test_closures_include_all_seven_local_dates_in_long_week(self):
        with configured('Europe/Berlin'):
            now = dt.datetime(2026, 10, 25, 23, 30, tzinfo=fmt.display_tz()).timestamp()
            closed = dt.datetime(2026, 10, 19, 0, 10, tzinfo=fmt.display_tz()).astimezone(dt.timezone.utc)
            repo = f'{core.GITHUB_USER}/os'
            issue = dict(number=559, title='fixture', url=f'https://github.com/{repo}/issues/559',
                         repository=dict(nameWithOwner=repo), closedAt=closed.isoformat())
            with patch('om_admin_fam_pod.Native'):
                source = status.Sources(SimpleNamespace(), now=now)
            with patch.object(source, 'command', return_value={'total': 1, 'rows': [issue]}) as command:
                data = dict(closed=source('closed'), dev={}, orca={})
            self.assertIn(f'q=user:{core.GITHUB_USER} type:issue state:closed closed:>=2026-10-18',
                          command.call_args.args[0])
            snapshot = status.generate(lambda name: data.get(name, []), now=now)['board']
            self.assertEqual(snapshot['closed_7d']['by_project'], {'os': 1})
            page = dict(build=[{}], work=board._page_work(snapshot['work'], {}), steps=[], agents=[])
            self.assertEqual(board.now_page(page, now)['build'][0]['now_only']['counts']['closed7'], 1)

    def test_digest_window_uses_validated_slot_instant_after_zone_switch(self):
        sh_slot = dt.datetime(2026, 11, 20, 9, 0, tzinfo=fmt.LEGACY_STORAGE_TZ)
        sent_at = sh_slot.timestamp() + 30
        sh_html = '🗞 <b>OS digest · Fri 09:00</b>\nAll clear.'
        receipt = dict(
            since=sent_at, digest_html=sh_html, messages=[42], layout=2, uncertain=False,
            fingerprint=relay.Relay._notice_fingerprint(sh_html, False, None),
        )
        with configured('America/Lima'):
            lima_slot = dt.datetime(2026, 11, 20, 9, 0, tzinfo=fmt.display_tz())
            now = lima_slot.timestamp()
            last_sent, last_slot = status._last_digest_receipt({'om-digest:2026-11-20T09:00': receipt}, now)
            self.assertEqual(last_slot, sh_slot.astimezone(fmt.display_tz()).isoformat(timespec='seconds'))
            closed_at = dt.datetime(2026, 11, 19, 20, 30, tzinfo=fmt.display_tz()).isoformat(timespec='seconds')
            work_row = dict(id='os#999', kind='issue', lane='done', stage='done', repo='os', number=999,
                            title='closed after shanghai digest', closed_at=closed_at)
            cached = dict(work=[work_row], digest=dict(last_sent_at=last_sent, last_slot_at=last_slot))
            data = dict(operations=[], dev={})
            with (patch.object(board, '_cached', return_value=(cached, now)),
                  patch.object(board, '_view_owner_cards', return_value={}),
                  patch.object(board, 'Board') as steps,
                  patch.object(status, 'Sources', return_value=data.get),
                  patch.object(status, '_digest_host_items', return_value=[]),
                  patch.object(status, '_digest_plans', return_value=[]),
                  patch.object(status, '_digest_weekly_delivery', return_value=None),
                  patch.object(status, 'scheduled_html') as render):
                steps.return_value.read.return_value = {'steps': []}
                status.scheduled_digest(SimpleNamespace(store=None), lima_slot, now)
            self.assertEqual(render.call_args.kwargs['window'].timestamp(), sh_slot.timestamp())

    def test_digest_12h_action_filter_uses_elapsed_hours_across_dst(self):
        with configured('Europe/Berlin'):
            slot = dt.datetime(2026, 10, 25, 9, 0, tzinfo=fmt.display_tz())
            now = slot.timestamp()
            old_op_at = dt.datetime(2026, 10, 24, 21, 30, tzinfo=fmt.display_tz())  # 12.5 elapsed hours ago
            new_op_at = dt.datetime(2026, 10, 24, 22, 30, tzinfo=fmt.display_tz())  # 11.5 elapsed hours ago
            ops = [
                dict(id='op-000000000001', capability='dev.release.install', state='succeeded',
                     history=[dict(state='succeeded', at=old_op_at.isoformat())], **{'class': 'M'}),
                dict(id='op-000000000002', capability='dev.release.install', state='succeeded',
                     history=[dict(state='succeeded', at=new_op_at.isoformat())], **{'class': 'M'}),
            ]
            data = dict(operations=ops, dev={})
            with (patch.object(board, '_cached', return_value=({'work': []}, now)),
                  patch.object(board, '_view_owner_cards', return_value={}),
                  patch.object(board, 'Board') as steps,
                  patch.object(status, 'Sources', return_value=data.get),
                  patch.object(status, '_digest_host_items', return_value=[]),
                  patch.object(status, '_digest_plans', return_value=[]),
                  patch.object(status, '_digest_weekly_delivery', return_value=None),
                  patch.object(status, 'scheduled_html') as render):
                steps.return_value.read.return_value = {'steps': []}
                status.scheduled_digest(SimpleNamespace(store=None), slot, now)
            self.assertEqual([op['id'] for op in render.call_args.args[5]], ['op-000000000002'])


class ConfiguredHomeTests(unittest.TestCase):
    def test_separate_home_device_is_scanned_once_and_fenced_on_remount(self):
        home = Path('/srv/users/alex')
        now = dt.datetime(2026, 1, 15, 4, tzinfo=ZoneInfo('Europe/Berlin')).timestamp()
        with tempfile.TemporaryDirectory() as tmp, patch.object(core, 'HOME', home), configured('Europe/Berlin'):
            info = Path(tmp) / 'mountinfo'
            roots = {'/': Path(tmp) / 'root', '/boot': Path(tmp) / 'boot', '/srv': Path(tmp) / 'srv'}
            for root in roots.values():
                root.mkdir()
            dev = roots['/srv'].stat().st_dev
            root_dev, boot_dev = dev + 1, dev + 2
            devices = {'/': root_dev, '/home': root_dev, '/boot': boot_dev, '/srv': dev, str(home): dev}
            work = roots['/srv'] / 'users/alex/dev'
            work.mkdir(parents=True)
            (work / 'file').write_bytes(b'x' * 8192)

            def disks(mount_id):
                info.write_text(f'1 0 {os.major(root_dev)}:{os.minor(root_dev)} / / rw - ext4 root rw\n'
                                f'2 1 {os.major(boot_dev)}:{os.minor(boot_dev)} / /boot rw - ext4 boot rw\n'
                                f'{mount_id} 1 {os.major(dev)}:{os.minor(dev)} / /srv rw - ext4 data rw\n')
                return monitor.collect_disk_usage(
                    boot_id='boot', mountinfo_path=info, stat=lambda p: SimpleNamespace(st_dev=devices[str(p)]),
                    statvfs=lambda p: SimpleNamespace(f_blocks=100, f_bavail=80, f_frsize=4096))

            def run(*, mount_specs, aliases, **kwargs):
                specs = [dict(sp, path=str(roots[sp['mount']])) for sp in mount_specs]
                return monitor.collect_space_scan(mount_specs=specs, aliases=aliases, now=now)

            runner = Mock(side_effect=run)
            service = monitor.Monitor(space_scan_runner=runner)
            state = {}
            scan = service._resolve_space_scan(state, disks(3), now)
            self.assertEqual(scan['mount'], '/srv')
            self.assertEqual([row['path'] for row in scan['files']], ['~/dev/file'])
            specs = runner.call_args.kwargs['mount_specs']
            self.assertEqual([sp['mount'] for sp in specs], ['/', '/boot', '/srv'])
            self.assertEqual([sp['owner_home_rel'] for sp in specs], [None, None, 'users/alex'])
            self.assertTrue(service._resolve_space_scan(state, disks(3), now + 1)['available'])
            self.assertEqual(service._resolve_space_scan(state, disks(4), now + 2)['reason'], 'filesystem_changed')
            devices[str(home)] = boot_dev
            self.assertEqual(service._resolve_space_scan(state, disks(4), now + 3)['reason'], 'unknown_identity')
            runner.assert_called_once()
            # Bind-mounting a /srv subtree at /home must not hide /srv when HOME is /srv/users/alex.
            devices[str(home)] = dev
            devices['/home'] = dev
            roots['/home'] = Path(tmp) / 'home_bind'
            roots['/home'].mkdir()
            info.write_text(f'1 0 {os.major(root_dev)}:{os.minor(root_dev)} / / rw - ext4 root rw\n'
                            f'2 1 {os.major(boot_dev)}:{os.minor(boot_dev)} / /boot rw - ext4 boot rw\n'
                            f'5 1 {os.major(dev)}:{os.minor(dev)} /shared /home rw - ext4 data rw\n'
                            f'6 1 {os.major(dev)}:{os.minor(dev)} / /srv rw - ext4 data rw\n')
            bind_disk = monitor.collect_disk_usage(
                boot_id='boot', mountinfo_path=info, stat=lambda p: SimpleNamespace(st_dev=devices[str(p)]),
                statvfs=lambda p: SimpleNamespace(f_blocks=100, f_bavail=80, f_frsize=4096))
            self.assertEqual(bind_disk['space_home']['mount'], '/srv')
            bind_scan = service._resolve_space_scan({}, bind_disk, now)
            self.assertEqual(bind_scan['mount'], '/srv')
            self.assertEqual([row['path'] for row in bind_scan['files']], ['~/dev/file'])

    def test_nested_root_device_bind_home_is_scanned_and_fenced(self):
        home = Path('/home/alex')
        now = dt.datetime(2026, 1, 15, 4, tzinfo=ZoneInfo('Europe/Berlin')).timestamp()
        with tempfile.TemporaryDirectory() as tmp, patch.object(core, 'HOME', home), configured('Europe/Berlin'):
            info = Path(tmp) / 'mountinfo'
            roots = {
                '/': Path(tmp) / 'root',
                '/home': Path(tmp) / 'home_disk',
                '/boot': Path(tmp) / 'boot',
                '/home/alex': Path(tmp) / 'alex_bind',
            }
            for root in roots.values():
                root.mkdir()
            root_dev = roots['/home/alex'].stat().st_dev
            home_dev, boot_dev = root_dev + 1, root_dev + 2
            devices = {'/': root_dev, '/home': home_dev, '/boot': boot_dev, '/home/alex': root_dev}
            work = roots['/home/alex'] / 'dev'
            work.mkdir(parents=True)
            (work / 'file').write_bytes(b'x' * 8192)
            info.write_text(f'1 0 {os.major(root_dev)}:{os.minor(root_dev)} / / rw - ext4 root rw\n'
                            f'2 1 {os.major(home_dev)}:{os.minor(home_dev)} / /home rw - ext4 home rw\n'
                            f'3 1 {os.major(boot_dev)}:{os.minor(boot_dev)} / /boot rw - ext4 boot rw\n'
                            f'7 2 {os.major(root_dev)}:{os.minor(root_dev)} /srv/profiles/alex /home/alex rw - ext4 root rw\n')
            disk_out = monitor.collect_disk_usage(
                boot_id='boot', mountinfo_path=info, stat=lambda p: SimpleNamespace(st_dev=devices[str(p)]),
                statvfs=lambda p: SimpleNamespace(f_blocks=100, f_bavail=80, f_frsize=4096))
            self.assertEqual(disk_out['space_home']['mount'], '/home/alex')

            def run(*, mount_specs, aliases, **kwargs):
                specs = [dict(sp, path=str(roots[sp['mount']])) for sp in mount_specs]
                return monitor.collect_space_scan(mount_specs=specs, aliases=aliases, now=now)

            service = monitor.Monitor(space_scan_runner=run)
            scan = service._resolve_space_scan({}, disk_out, now)
            self.assertEqual(scan['mount'], '/home/alex')
            self.assertEqual([row['path'] for row in scan['files']], ['~/dev/file'])

    def test_home_on_root_keeps_personal_dev_and_var_directories(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(core, 'HOME', Path(tmp) / 'srv/users/alex'):
            for folder in ('dev', 'var/lib/containers', '.local/share/containers'):
                path = core.HOME / folder
                path.mkdir(parents=True)
                (path / 'file').write_bytes(b'x' * 8192)
            scan = monitor.collect_space_scan()
            self.assertEqual(scan['mount'], '/')
            self.assertEqual({row['path'] for row in scan['files']}, {'~/dev/file', '~/var/lib/containers/file'})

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
