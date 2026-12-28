"""Mocked script-only Hermes digest and its existing broker capability."""
import support
import importlib.machinery
import importlib.util
import json
import pathlib
import subprocess
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

import om_admin_capabilities as caps
import om_telegram_results as family
import om_admin_store as st
import om_core as c
from om_work import status
import test_admin_mcp_concierge as mcp


def helper():
    path = support.ROOT / 'kit/bin/om-digest'
    loader = importlib.machinery.SourceFileLoader('om_digest_script', str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class DigestTests(unittest.TestCase):
    def setUp(self):
        monitor = patch('om_browser_ui.system_view.read_monitor_findings', return_value={
            'available': True, 'incomplete': False, 'items': []})
        plans = patch('om_work.analyst_plans.read_open_plans', return_value=[])
        self.monitor_reader = monitor.start()
        self.addCleanup(monitor.stop)
        self.plan_reader = plans.start()
        self.addCleanup(plans.stop)

    def test_plan_progress_uses_exact_issue_states_including_old_closures_and_unreadable_issues(self):
        from om_work.analyst_plans import OpenPlan

        self.plan_reader.return_value = [
            OpenPlan('fixture', 'next-release', ((status.c.owner_repo('fixture'), 12),
                                                 (status.c.owner_repo('fixture'), 14),
                                                 ('other/fixture', 12)), True),
            OpenPlan('fixture', 'forming', (), False),
        ]
        payload = {'data': {
            'r0': {'issue': {'number': 12, 'state': 'CLOSED', 'title': 'Finish release check'}},
            'r1': {'issue': {'number': 14, 'state': 'OPEN', 'title': 'Build next release'}},
            'r2': None,
        }, 'errors': [{'message': 'Fixture repository unavailable'}]}
        native = Mock(return_value=(1, json.dumps(payload).encode(), b''))
        gaps = []
        with patch.object(status.c, 'uidgid', return_value=(1000, 1000)):
            output = status._digest_plans(types.SimpleNamespace(_native_call=native), gaps)

        self.assertEqual(output, [('next release (fixture)', [
            ('fixture#12 (Finish release check)', 'closed'),
            ('fixture#14 (Build next release)', 'open'),
            ('other/fixture#12 (Title unavailable)', 'unknown')]), ('forming (fixture)', [])])
        self.assertEqual(len(gaps), 2)
        query = native.call_args.args[0][-1]
        self.assertIn('owner:"other",name:"fixture"', query)
        native.assert_called_once()

    def test_digest_reports_since_the_last_confirmed_slot_and_shows_plan_and_host_rows(self):
        import datetime as dt
        from zoneinfo import ZoneInfo
        import om_settings
        from fake_telegram import render

        tz = ZoneInfo(om_settings.core_snapshot()['time_zone'])
        slot = dt.datetime(2026, 12, 2, 9, 0, tzinfo=tz)
        start = status._digest_window(slot, dt.datetime(2026, 12, 1, 9, 4, tzinfo=tz).isoformat())
        rows = [{'id': 'fixture#12', 'kind': 'issue', 'item': 'Finish release check', 'stage': 'done',
                 'status': 'Done', 'closed_at': dt.datetime(2026, 12, 1, 9, 2, tzinfo=tz).isoformat()},
                {'id': 'fixture#13', 'kind': 'issue', 'item': 'Old release check', 'stage': 'done',
                 'status': 'Done', 'closed_at': dt.datetime(2026, 12, 1, 9, 0, tzinfo=tz).isoformat()}]
        plans = [('Fixture plan', [('fixture#12 (Finish release check)', 'closed'),
                                  ('fixture#14 (Build next release)', 'open'),
                                  ('fixture#15 (title unavailable)', 'unknown')])]
        self.monitor_reader.return_value['items'] = [
            {'level': 'WARN', 'words': 'Disk space low'}, {'level': 'PASS', 'words': 'Checks passed'},
        ]
        caller = {'caller': {'role': 'lead', 'target': {'project': 'dev'}}}
        restart = {'id': 'op-000000000010', 'capability': 'dev.hermes.restart', 'state': 'succeeded',
                   'verified_caller': caller,
                   'history': [{'state': 'succeeded', 'at': dt.datetime(2026, 12, 2, 7, 0, tzinfo=tz).isoformat()}]}
        cleanup = dict(restart, id='op-000000000011', capability='dev.projects.cleanup',
                       cleanup={'lead_cleanup': True})
        late = dict(restart, id='op-000000000012', capability='dev.orca.maintain', args={'action': 'restart'},
                    history=[{'state': 'succeeded', 'at': dt.datetime(2026, 12, 2, 9, 1, tzinfo=tz).isoformat()}])
        host = status._digest_host_items([restart, cleanup, late], start, slot, slot.timestamp(), [])
        output = status.scheduled_html(slot, rows, [], [], {}, [], [{'host': 'dev', 'version': '5.0.261'}], [],
                                       window=start, plans=plans, host_items=host)
        full = render(output, 'HTML')[0]
        self.assertIn('Delivered since Tue 09:00', full)
        self.assertIn('fixture#12 (Finish release check) · issue closed', full)
        self.assertNotIn('Old release check', full)
        self.assertIn('OS 5.0.261 installed on dev', full)
        self.assertIn('Fixture plan · 1 open, 1 closed, 1 unknown', full)
        self.assertIn('fixture#14 (Build next release) · open', full)
        self.assertIn('Hermes restarted · dev lead', full)
        self.assertIn('Cleanup completed · dev lead', full)
        self.assertIn('Disk space low · Warning', full)
        self.assertNotIn('Orca restarted', full)
        self.assertNotIn('Checks passed', full)

    def test_exact_install_link_opens_the_releases_document(self):
        import datetime as dt

        slot = dt.datetime.fromisoformat('2026-11-20T09:00:00+08:00')
        output = status.scheduled_html(slot, [], [], [], {}, [], [{'host': 'dev', 'version': '5.0.145'}], [])
        self.assertIn(f'href="https://{status.c.VIEWER_NAME}/releases#evidence"', output)

    def test_exact_release_gate_wordings_match_the_linked_step(self):
        import datetime as dt
        from om_work.board import page, step_dev_version

        slot = dt.datetime.fromisoformat('2026-11-20T09:00:00+08:00')
        for why in ('Run it once OS 4.6.242 is installed.', 'only after 4.6.242'):
            step = {'id': 'release-check', 'status': 'open', 'title': 'Check the result', 'why': why,
                    'created': '2026-11-20T01:00:00Z',
                    'parts': [{'kind': 'instruction', 'text': 'Check the release result.'}]}
            for installed in ('4.6.241', '4.6.242'):
                with self.subTest(why=why, installed=installed):
                    dev = {'state': 'verified', 'version': installed, 'source': 'release.json',
                           'commit': 'a' * 40, 'manifest_digest': 'b' * 64}
                    history = {'current': {'dev': dev}}
                    row, = page({'steps': [step], 'build': [
                        {'stale': False, 'release_history': history}]})['steps']
                    due = status.due_digest_steps([step], step_dev_version(history, stale=False))
                    output = status.scheduled_html(slot, [], [], due, {}, [], [], [])
                    self.assertEqual('/steps/release-check"' in output, not row['blocker'])
                    self.assertEqual(not row['blocker'], installed == '4.6.242')

    def test_digest_preview_numbers_only_visible_entries_and_shortens_long_titles(self):
        import datetime as dt
        import re
        from fake_telegram import render

        slot = dt.datetime.fromisoformat('2026-11-20T09:00:00+08:00')
        question = 'Confirm the current release result after checking the installation receipt and each matching build'
        title = 'Check the signed digest receipt after verifying the installed release and its matching build'
        cards = [{'title': question}]
        steps = [{'id': f's{i}', 'title': title, 'why': 'Check the result'} for i in range(4)]
        blocked = {'id': 'fixture#8', 'repo': 'fixture', 'status': 'Blocked', 'item': 'Check',
                   'blocker': 'Awaiting proof', 'stage': 'working'}
        digest = status.scheduled_html(slot, [blocked], cards, steps, {}, [], [], [])
        preview, _, detail = digest.partition('<blockquote expandable>')
        visible = render(preview, 'HTML')[0]
        self.assertEqual(re.findall(r'^(\d+)\.', visible, re.M), ['1', '2', '3'])
        self.assertIn('Confirm the current release result', visible)
        self.assertIn('Check the signed digest receipt', visible)
        self.assertNotIn('Open Steps', visible)
        self.assertNotIn('owner:s0', visible)
        self.assertIn('/steps"', preview)
        self.assertIn('/steps/s0"', preview)
        self.assertIn(f'href="https://{status.c.VIEWER_NAME}/">Running 0', preview)
        self.assertNotIn(f'{status.c.VIEWER_NAME}/#now', digest)
        self.assertIn(question, visible)
        self.assertNotIn(question, detail)
        self.assertIn(title, detail)
        self.assertIn('/steps/s3"', detail)

    def test_page_and_digest_share_dotted_step_gates_and_verified_dev_evidence(self):
        from om_work.board import page, step_dev_version

        step = {'id': 'release-check', 'status': 'open', 'title': 'Check the result', 'from': 'Director',
                'created': '2026-11-20T01:00:00Z',
                'parts': [{'kind': 'command', 'where': 'on dev', 'text': 'git status --short'}]}
        for why in ('Run it only after OS 4.6.242 is installed.',
                    'Run it once OS 4.6.242 is installed on dev.'):
            for installed, observed, stale, ready in ((None, 'verified', False, False), ('4.6.241', 'verified', False, False),
                ('4.6.242', 'observed', False, False), ('4.6.242', 'verified', True, False),
                ('4.6.242', 'verified', False, True), ('4.6.250', 'verified', False, True)):
                with self.subTest(why=why, installed=installed, state=observed, stale=stale):
                    stored = dict(step, why=why)
                    accepted = {'state': observed, 'version': installed, 'source': 'release.json',
                                'commit': 'a' * 40, 'manifest_digest': 'b' * 64}
                    history = {'current': {'dev': accepted}}
                    build = {'stale': stale, 'release_history': history}
                    row, = page({'steps': [stored], 'build': [build]})['steps']
                    self.assertEqual(row['blocker'], '' if ready else 'Waiting for OS 4.6.242 on dev')
                    self.assertEqual(row['why'], why)
                    verified = step_dev_version(history, stale=stale)
                    self.assertEqual(list(status.due_digest_steps([stored], verified)), [stored] if ready else [])

    def test_waiting_label_preserves_original_safe_prose_and_passes_page_validator(self):
        from om_work.board import _page_step

        step = {'id': 'release-check', 'status': 'open', 'title': 'Check the result', 'from': 'Director',
                'created': '2026-11-20T01:00:00Z',
                'parts': [{'kind': 'command', 'where': 'on dev', 'text': 'git status --short'}]}
        synthetic = 'Run it only after ' + 'to' + 'ken=abcde .'
        long_why = 'Run it only after ' + 'a recorded condition ' * 7 + 'is verified.'
        rows = [_page_step(dict(step, id=f'release-check-{index}', why=why, note='Keep the recorded note.'))
                for index, why in enumerate((synthetic, long_why), 1)]
        for row, why in zip(rows, (synthetic, long_why)):
            self.assertEqual((row['why'], row['notes']), (why, 'Keep the recorded note.'))
            self.assertEqual(row['blocker'], 'Waiting for a recorded prerequisite')
        static = (support.ROOT / 'kit/browser/ui/static').resolve()
        assertion = f"""
import assert from 'node:assert/strict';
import {{pathToFileURL}} from 'node:url';
const base = {json.dumps(str(static))};
import {json.dumps((support.ROOT / "tests/ui/page-deployment.mjs").as_uri())};
const {{validateTypedParts}} = await import(pathToFileURL(base + '/om-work-read.js'));
const {{extractBoardWorkState}} = await import(pathToFileURL(base + '/om-work-pages.js'));
const steps = JSON.parse(process.argv[2]);
const nowMs = Date.parse(steps[0].created);
const board = rows => ({{board: {{work: [], releases: [], agents: [], steps: rows, build: [{{id: 'build', at: steps[0].created, stale: false}}]}}}});
const ok = extractBoardWorkState(board(steps), null, nowMs);
assert.equal(ok.waitingSteps.length, 2);
assert.equal(ok.waitingSteps[0].blocker, 'Waiting for a recorded prerequisite');
assert.equal(validateTypedParts(null), null);
assert.equal(validateTypedParts([]), null);
assert.equal(validateTypedParts([{{kind: 'command', text: 'missing where'}}]), null);
assert.equal(extractBoardWorkState(board([{{...steps[0], parts: null}}]), null, nowMs).waitingSteps.length, 0);
assert.equal(extractBoardWorkState(board([{{...steps[0], parts: []}}]), null, nowMs).waitingSteps.length, 0);
assert.equal(extractBoardWorkState(board([{{...steps[0], parts: [{{kind: 'command', text: 'missing where'}}]}}]), null, nowMs).waitingSteps.length, 0);
assert.equal(extractBoardWorkState(board([steps[0], {{...steps[0]}}]), null, nowMs).waitingSteps.length, 1);
"""
        result = subprocess.run(
            ['node', '--input-type=module', '-', json.dumps(rows)],
            input=assertion, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_unreadable_delivery_still_reports_the_native_next_slot(self):
        import datetime as dt

        future = dt.datetime.fromisoformat('2026-11-20T21:00:00+08:00')
        with patch('pwd.getpwnam', return_value=types.SimpleNamespace(pw_uid=10)), \
                patch('om_hermes_broker.read_next_om_digest', return_value=future), \
                patch('om_hermes_state.read_user_env', side_effect=RuntimeError('PRIVATE-FIXTURE')):
            shown = status._digest_display(future.timestamp() - 3600)
        self.assertEqual(shown, {'next_at': future.isoformat()})

    @patch.multiple('om_hermes_broker', OM_DIGEST_JOB='111111111111', OM_PREVIOUS_DIGEST_JOB='222222222222')
    def test_display_needs_all_digest_parts_and_a_verified_future_hermes_slot(self):
        import datetime as dt
        from zoneinfo import ZoneInfo
        import om_hermes_broker as broker
        import om_settings
        from om_telegram_relay import Relay, telegram_parts

        tz = ZoneInfo(om_settings.core_snapshot()['time_zone'])
        slot = dt.datetime(2026, 11, 20, 9, 0, tzinfo=tz)
        now = slot.timestamp() + 300
        text = '🗞 <b>OS digest · Fri 09:00</b>\n' + '\n'.join('Line of report ' + 'words ' * 200 for _ in range(20))
        expected_parts = sum(1 + len(files) for _, files in telegram_parts(text))
        self.assertGreater(expected_parts, 1)
        receipt = {'since': slot.timestamp() + 2, 'layout': 2, 'uncertain': False, 'digest_html': text,
                   'fingerprint': Relay._notice_fingerprint(text, False, None), 'messages': list(range(1, expected_parts + 1))}
        prefix = 'om-digest:' if tz.key == 'Asia/Shanghai' else f'om-digest:{tz.key}:'
        key = prefix + slot.strftime('%Y-%m-%dT%H:%M')
        self.assertEqual(
            status._last_digest_sent({key: receipt}, now),
            support.configured_time(dt.datetime.fromtimestamp(slot.timestamp() + 2, dt.timezone.utc)).iso,
        )
        for bad in (dict(receipt, uncertain=True), dict(receipt, messages=receipt['messages'][:-1]),
                    dict(receipt, fingerprint='different')):
            self.assertIsNone(status._last_digest_sent({key: bad}, now))
        next_run = slot.replace(hour=21)
        job = {'id': broker.OM_DIGEST_JOB, 'name': broker.OM_DIGEST_NAME, 'no_agent': True, 'enabled': True,
               'script': broker.OM_DIGEST_SCRIPT, 'state': 'scheduled', 'deliver': 'local',
               'schedule': {'kind': 'cron', 'expr': '0 9,21 * * *'}, 'next_run_at': next_run.isoformat()}
        with patch.object(broker, '_read_om_digest_jobs', return_value=[job]):
            self.assertEqual(broker.read_next_om_digest(1, now).isoformat(), job['next_run_at'])
            self.assertIsNone(broker.read_next_om_digest(1, now + 86400))
            with patch.object(broker, 'OM_DIGEST_JOB', '333333333333'):
                self.assertEqual(broker.om_digest_slot([job], now), ('unknown', None))
                self.assertIsNone(broker.read_next_om_digest(1, now))
            with patch.object(broker, 'OM_DIGEST_JOB', ''):
                self.assertEqual(broker.om_digest_slot([job], now), ('disabled', None))
                self.assertIsNone(broker.read_next_om_digest(1, now))

    def test_installed_script_returns_only_local_status_after_cutover(self):
        script = helper()
        self.assertFalse(hasattr(script, 'digest'))
        local = Mock(return_value={'ok': True, 'mode': 'local', 'state': 'sent', 'message_id': 37})
        self.assertEqual(script.cron_output(call=local), 'OS digest sent via the relay.')
        local.assert_called_once_with({'action': 'om.digest'})
        local.return_value = {'ok': True, 'mode': 'legacy', 'state': 'no_due_slot'}
        self.assertEqual(script.cron_output(call=local), '')
        local.return_value = {'ok': False, 'message': 'private details'}
        self.assertEqual(script.cron_output(call=local), '')

    def test_digest_gateway_can_only_request_the_fixed_owner_delivery(self):
        import datetime as dt
        import om_admin
        import om_hermes_broker as broker
        from om_telegram_relay import OM_DIGEST_KEY

        slot = dt.datetime.fromisoformat('2026-11-20T21:00:00+08:00')
        request, gateway = {'action': 'om.digest'}, {'kind': 'gateway'}
        peer = types.SimpleNamespace(check=Mock(), uid=18)
        with patch.object(broker, 'read_om_digest_job', return_value=('local', slot)) as read, \
                patch.object(om_admin, 'Admin') as make_admin, \
                patch.object(status, 'scheduled_digest', return_value='fixed digest') as render:
            admin = make_admin.return_value
            admin.store.foreign.return_value = False
            admin.store.state.return_value = {'setup': True, 'mode': 'normal', 'epoch': 9}
            admin.relay.return_value = {'ok': True, 'message_id': 37}
            with self.assertRaises(broker.Refusal):
                broker.dispatch(dict(request, text='arbitrary'), gateway, peer)
            with self.assertRaises(broker.Refusal):
                broker.dispatch(request, {'kind': 'chat'}, peer)
            with self.assertRaises(broker.Refusal):
                broker.dispatch(request, gateway)
            render.assert_not_called()
            self.assertEqual(broker.dispatch(request, gateway, peer),
                             {'ok': True, 'mode': 'local', 'state': 'sent', 'message_id': 37})
            frame = admin.relay.call_args.args[0]
            self.assertEqual(frame, {'v': 1, 'op': 'notice.send', 'text_html': 'fixed digest',
                                     'dedupe_key': 'om-digest:2026-11-20T21:00'})
            self.assertIsNotNone(OM_DIGEST_KEY.fullmatch(frame['dedupe_key']))
            self.assertEqual(read.call_count, 2)
            render.assert_called_once()

    def test_due_steps_exclude_completed_and_unproved_prerequisites(self):
        open_step = {'id': 'check', 'status': 'open', 'title': 'Check the result', 'why': 'Inspect the output'}
        rows = [open_step, dict(open_step, id='done', status='done'),
                dict(open_step, id='after-reboot'),
                dict(open_step, id='before-install', why='Run it once OS 4.6.242 is installed.'),
                dict(open_step, id='needs-request', why='Run it only after direction from j3w1.')]
        self.assertEqual([row['id'] for row in status.due_digest_steps(rows, '4.6.241')], ['check'])
        self.assertEqual([row['id'] for row in status.due_digest_steps(rows, '4.6.242')], ['check', 'before-install'])
        self.assertEqual([row['id'] for row in status.due_digest_steps(rows, '')], ['check'])

    def test_scheduled_digest_resumes_only_a_confirmed_refusal_in_the_same_slot(self):
        import datetime as dt
        import om_admin
        import om_hermes_broker as broker

        slot = dt.datetime.fromisoformat('2026-11-20T21:00:00+08:00')
        due = ('local', slot)
        sent = {'ok': True, 'message_id': 37}
        partial = {'ok': False, 'sent': False, 'message_ids': [37], 'retry_after': 3}
        unsent = ConnectionRefusedError()
        unsent.unsent = True
        for first, readings, calls, state, delays in (
                (partial, [due] * 3, 2, 'sent', [3]),
                (unsent, [due] * 3, 2, 'sent', [2]),
                (partial, [due, due, ('local', None)], 1, 'schedule_changed', [3]),
                (dict(partial, retry_after=40), [due] * 2, 1, 'delivery_refused', []),
                (dict(partial, sent=None), [due] * 2, 1, 'delivery_unverified', []),
                (TimeoutError(), [due] * 2, 1, 'delivery_unverified', [])):
            with self.subTest(first=first, state=state), \
                    patch.object(broker, 'read_om_digest_job', side_effect=readings), \
                    patch.object(broker.time, 'sleep') as sleep, patch.object(om_admin, 'Admin') as make_admin, \
                    patch.object(status, 'scheduled_digest', return_value='original digest') as render:
                peer = types.SimpleNamespace(check=Mock(), uid=18)
                admin = make_admin.return_value
                admin.store.foreign.return_value = False
                admin.store.state.return_value = {'setup': True, 'mode': 'normal', 'epoch': 9}
                admin.relay.side_effect = [first, sent]
                result = broker.dispatch({'action': 'om.digest'}, {'kind': 'gateway'}, peer)
                self.assertEqual(result['state'], state)
                self.assertEqual(admin.relay.call_count, calls)
                self.assertEqual([call.args[0] for call in sleep.call_args_list], delays)
                render.assert_called_once()
                if calls == 2:
                    self.assertEqual(admin.relay.call_args_list[0], admin.relay.call_args_list[1])

    def test_digest_reports_confirmed_parts_when_retry_stops(self):
        import datetime as dt
        import om_admin
        import om_hermes_broker as broker
        import om_peer

        slot = dt.datetime.fromisoformat('2026-11-20T21:00:00+08:00')
        due = ('local', slot)
        control = {'setup': True, 'mode': 'normal', 'epoch': 9}
        script = helper()
        stopped = 'OS digest delivery stopped after 1 part.'
        for parts, third_read, second_control, peer_error, second_reply, expected in (
                ([37], ('local', None), control, None, None, stopped),
                ([37], due, dict(control, epoch=10), None, None, stopped),
                ([37], due, control, om_peer.Refusal('caller', 'Changed'), None, stopped),
                ([37], due, control, None, {'ok': False, 'sent': False, 'message_ids': [37, 38]},
                 'OS digest delivery stopped after 2 parts.'),
                ([37], due, control, None, TimeoutError(),
                 'OS digest delivered 1 part. Further delivery is unverified.'),
                ([True], ('local', None), control, None, None, 'OS digest schedule changed before delivery.'),
                ([], ('local', None), control, None, None, 'OS digest schedule changed before delivery.')):
            with self.subTest(expected=expected, third_read=third_read, peer_error=peer_error), \
                    patch.object(broker, 'read_om_digest_job', side_effect=[due, due, third_read]), \
                    patch.object(broker.time, 'sleep'), patch.object(om_admin, 'Admin') as make_admin, \
                    patch.object(status, 'scheduled_digest', return_value='original digest'):
                peer = types.SimpleNamespace(check=Mock(side_effect=[None, None, peer_error]), uid=18)
                admin = make_admin.return_value
                admin.store.foreign.return_value = False
                admin.store.state.side_effect = [control, control, second_control]
                admin.relay.side_effect = [{'ok': False, 'sent': False, 'message_ids': parts}, second_reply]
                result = broker.dispatch({'action': 'om.digest'}, {'kind': 'gateway'}, peer)
                self.assertEqual(script.cron_output(call=Mock(return_value=result)), expected)
                self.assertEqual(admin.relay.call_count, 1 if second_reply is None else 2)

    def test_digest_reports_partial_delivery_if_store_proof_becomes_malformed(self):
        import datetime as dt
        import om_admin
        import om_hermes_broker as broker

        slot = dt.datetime.fromisoformat('2026-11-20T21:00:00+08:00')
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(broker, 'read_om_digest_job', return_value=('local', slot)), \
                patch.object(broker.time, 'sleep'), \
                patch.object(om_admin, 'Admin') as make_admin, \
                patch.object(status, 'scheduled_digest', return_value='original digest'):
            root = pathlib.Path(tmp)
            admin = make_admin.return_value
            admin.store = st.Store(root / 'admin', root / 'anchor')
            admin.store.init()
            admin.store.update_state(lambda state: state.update(setup={'at': slot.isoformat()}))

            def first_send(_request):
                admin.store.meta_path.write_text('[]')
                return {'ok': False, 'sent': False, 'message_ids': [37]}

            admin.relay.side_effect = first_send
            peer = types.SimpleNamespace(check=Mock(), uid=18)
            result = broker.dispatch({'action': 'om.digest'}, {'kind': 'gateway'}, peer)
            self.assertEqual(helper().cron_output(call=Mock(return_value=result)),
                             'OS digest delivery stopped after 1 part.')
            with self.assertRaises(TypeError):
                broker.dispatch({'action': 'om.digest'}, {'kind': 'gateway'}, peer)
            admin.relay.assert_called_once()

    def test_scheduled_html_keeps_live_rows_and_full_detail_within_telegram_parts(self):
        import datetime as dt
        import re
        import om_telegram_relay as relay
        from fake_telegram import render

        slot = dt.datetime.fromisoformat('2026-11-20T09:00:00+08:00')
        rows = [{'id': 'fixture#8', 'repo': 'fixture', 'status': 'Blocked', 'item': 'Review <changes>',
                 'blocker': 'Waiting for the last fixture', 'next': 'Verify and resume', 'stage': 'working'}]
        steps = [{'id': f'fix-{i}', 'title': f'Inspect fixture {i}', 'why': ('Full step detail ' * 26) + f'item {i}'}
                 for i in range(16)]
        cards = [{'title': 'Confirm the exact result', 'work_id': 'fixture#8'}]
        releases = {'dev': '4.6.242', 'edge': '4.6.242'}
        rendered = status.scheduled_html(slot, rows, cards, steps, releases, [], [], [])
        visible, _, detail = rendered.partition('<blockquote expandable>')
        self.assertLessEqual(len(render(visible, 'HTML')[0].strip().splitlines()), 15)
        self.assertIn('🗞 <b>OS digest · Fri 09:00</b>', visible)
        self.assertNotIn('#row=fixture%238', visible)
        self.assertIn(f'https://{c.VIEWER_NAME}/steps/fix-15', detail)
        self.assertIn(f'https://{c.VIEWER_NAME}/steps', visible)
        self.assertIn(f'https://{c.VIEWER_NAME}/releases', visible)
        self.assertIn('Review &lt;changes&gt;', visible)
        self.assertNotIn('Review &lt;changes&gt;', detail)
        self.assertNotIn('Cronjob Response', rendered)
        self.assertNotIn('…', rendered)
        self.assertNotIn('Delivered', rendered)
        parts = relay.telegram_parts(rendered)
        self.assertEqual(len(parts), 1)
        self.assertTrue(all(relay._utf16_len(render(body, 'HTML')[0]) <= 4096 for body, _ in parts))
        self.assertFalse(any(files for _, files in parts))

        overflow_steps = [
            {'id': f'over-{i}',
             'title': f'Verify release receipt and archive proof for fixture {i} before closing out.',
             'why': 'Confirm before closing'}
            for i in range(60)
        ]
        overflow = status.scheduled_html(slot, rows, cards, overflow_steps, releases, [], [], [])
        self.assertEqual(overflow.count('<blockquote expandable>'), 1)
        over_parts = relay.telegram_parts(overflow)
        self.assertEqual(len(over_parts), 1)
        self.assertFalse(any(files for _, files in over_parts))
        over_text = render(overflow, 'HTML')[0]
        self.assertLessEqual(relay._utf16_len(over_text), 4096)
        self.assertNotIn('…', over_text)
        over_visible, _, over_detail = overflow.partition('<blockquote expandable>')
        self.assertIn('Review &lt;changes&gt;', over_visible)
        self.assertNotIn('Review &lt;changes&gt;', over_detail)
        self.assertNotIn('/steps/over-0"', over_detail)
        detail_text = render(over_detail, 'HTML')[0]
        kept_lines = [ln for ln in detail_text.splitlines() if re.match(r'^\d+\. ', ln)]
        self.assertGreater(len(kept_lines), 0)
        self.assertLess(len(kept_lines), len(overflow_steps) - 1)
        omitted = (len(overflow_steps) - 1) - len(kept_lines)
        self.assertIn(f'Needs you · {len(kept_lines)} more (+{omitted} on Workboard)', detail_text)
        owner_name = status.om_settings.core_snapshot()['owner_name']
        expected_kept = [
            f'{idx + 3}. {overflow_steps[idx]["title"]} · ready for {owner_name}'
            for idx in range(1, 1 + len(kept_lines))
        ]
        self.assertEqual(kept_lines, expected_kept)
        for idx in range(1 + len(kept_lines), len(overflow_steps)):
            self.assertNotIn(f'/steps/over-{idx}"', overflow)
            self.assertNotIn(f'for fixture {idx} ', over_text)

    @patch.multiple('om_hermes_broker', OM_DIGEST_JOB='111111111111', OM_PREVIOUS_DIGEST_JOB='222222222222')
    def test_fixed_job_and_china_slot_are_derived_from_the_installed_schedule(self):
        import datetime as dt
        from zoneinfo import ZoneInfo
        import om_settings
        from om_hermes_broker import om_digest_slot

        def make_job(expr, next_run_at, **extra):
            return {
                'id': '111111111111', 'name': 'Daily digest 09:00', 'enabled': True, 'state': 'scheduled',
                'no_agent': True, 'script': 'om-digest.py', 'deliver': 'local',
                'schedule': {'kind': 'cron', 'expr': expr},
                'next_run_at': next_run_at, **extra,
            }

        # Active configured zone (no pinning): 09:00/21:00 in configured zone on a US Eastern (-05:00) server.
        tz = ZoneInfo(om_settings.core_snapshot()['time_zone'])
        est = dt.timezone(dt.timedelta(hours=-5))
        cfg_morning = dt.datetime(2026, 11, 20, 9, 0, tzinfo=tz)
        cfg_evening = cfg_morning.replace(hour=21)
        est_hour = cfg_morning.astimezone(est).hour % 12
        cfg_job = make_job(f'0 {est_hour},{est_hour + 12} * * *', cfg_morning.astimezone(est).isoformat())
        for slot in (cfg_morning, cfg_evening):
            self.assertEqual(om_digest_slot([cfg_job], slot.timestamp()), ('local', slot))
            self.assertEqual(om_digest_slot([cfg_job], slot.timestamp() - 1), ('local', None))
            self.assertEqual(om_digest_slot([cfg_job], slot.timestamp() + 600), ('local', None))

        # Europe/Berlin on a US Eastern server: 03:00/15:00 EST == 09:00/21:00 Berlin (winter).
        berlin_tz = ZoneInfo('Europe/Berlin')
        berlin_morning = dt.datetime(2026, 11, 20, 9, 0, tzinfo=berlin_tz)
        berlin_evening = berlin_morning.replace(hour=21)
        berlin_job = make_job('0 3,15 * * *', '2026-11-20T03:00:00-05:00')
        with patch.object(om_settings, 'core_snapshot',
                          return_value=dict(om_settings.fallback_values(), time_zone='Europe/Berlin')):
            for slot in (berlin_morning, berlin_evening):
                self.assertEqual(om_digest_slot([berlin_job], slot.timestamp()), ('local', slot))
            self.assertEqual(om_digest_slot([make_job('0 3,16 * * *', '2026-11-20T03:00:00-05:00')],
                                            berlin_morning.timestamp()), ('unknown', None))
            self.assertEqual(om_digest_slot([make_job('*/5 * * * *', '2026-11-20T03:00:00-05:00')],
                                            berlin_morning.timestamp()), ('unknown', None))
            for malformed_expr in (['0', '3,15'], {'raw': '0 3,15 * * *'}):
                self.assertEqual(om_digest_slot([make_job(malformed_expr, '2026-11-20T03:00:00-05:00')],
                                                berlin_morning.timestamp()), ('unknown', None))

        # Open Asia/Shanghai cases (winter 08:00/20:00 EST and summer 09:00/21:00 EDT) plus Berlin mismatch -> unknown.
        shanghai_tz = ZoneInfo('Asia/Shanghai')
        job = make_job('0 8,20 * * *', '2026-11-20T08:00:00-05:00')
        summer_job = make_job('0 9,21 * * *', '2026-07-20T09:00:00-04:00')
        earlier = dict(job, id='222222222222', name='Daily digest 21:00', deliver='telegram')
        morning = dt.datetime(2026, 11, 20, 9, 0, tzinfo=shanghai_tz)
        evening = morning.replace(hour=21)
        summer_evening = dt.datetime(2026, 7, 20, 21, 0, tzinfo=shanghai_tz)
        with patch.object(om_settings, 'core_snapshot',
                          return_value=dict(om_settings.fallback_values(), time_zone='Asia/Shanghai')):
            for slot in (morning, evening):
                self.assertEqual(om_digest_slot([job], slot.timestamp()), ('local', slot))
                self.assertEqual(om_digest_slot([job], slot.timestamp() - 1), ('local', None))
                self.assertEqual(om_digest_slot([job], slot.timestamp() + 600), ('local', None))
            self.assertEqual(om_digest_slot([summer_job], summer_evening.timestamp()), ('local', summer_evening))
            self.assertEqual(om_digest_slot([berlin_job], morning.timestamp()), ('unknown', None))
            self.assertEqual(om_digest_slot([job, earlier], morning.timestamp()), ('unknown', None))
            self.assertEqual(om_digest_slot([job, dict(job)], morning.timestamp()), ('unknown', None))
            self.assertEqual(om_digest_slot([dict(job, enabled=False)], morning.timestamp()), ('unknown', None))
            self.assertEqual(om_digest_slot([dict(job, next_run_at='2026-11-20T09:00:00-05:00')], morning.timestamp()),
                             ('unknown', None))
            self.assertEqual(om_digest_slot([dict(job, deliver='telegram')], morning.timestamp()), ('unknown', None))
            self.assertEqual(om_digest_slot([dict(job, schedule={'kind': 'cron', 'expr': '0 20 * * *'})],
                                            morning.timestamp()), ('unknown', None))

    def test_optional_generated_read_uses_fixed_existing_capability(self):
        cap = caps.get('work.overview')
        self.assertEqual(cap.validate({'generated': True}), {'generated': True})
        server = mcp.load_server()
        request = server.governed_request('work_overview', {'generated': True})
        self.assertEqual(request, {'v': 3, 'capability': 'work.overview', 'args': {'generated': True}})
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            seen = []

            def binding(current, capability, **kwargs):
                # 5.0.0 called this AFTER the effect with an id string; it must run first, on the live record.
                self.assertIsInstance(current, dict)
                self.assertEqual(current['state'], 'running')
                self.assertIs(capability, cap)
                seen.append(current['id'])

            admin = types.SimpleNamespace(store=store, effect_binding=binding, start_waiting=Mock(),
                view=lambda op: {'id': op['id'], 'state': op['state']})
            op = store.create({'state': 'running', 'capability': 'work.overview', 'args': {'generated': True}})
            with patch.object(status, 'read_text', return_value='cached digest') as read, \
                 patch('om_work.projection.read_published', side_effect=AssertionError):
                result = family.FRONT['work.overview'](op, {'generated': True}, {}, admin=admin)
            read.assert_called_once_with(root / 'monitor', digest=True)
            self.assertEqual(result['generated_text'], 'cached digest')
            self.assertEqual(store.read(op['id'])['state'], 'succeeded')
            self.assertEqual(seen, [op['id']])

    def test_wed0900_reconstructed_fixture_fixes_all_seven_digest_defects(self):
        """Reconstructed minimal sanitized fixture from the Wed 09:00 screenshots (live send record unread)."""
        import datetime as dt
        import re
        import om_telegram_relay as relay
        from fake_telegram import render

        slot = dt.datetime.fromisoformat('2026-12-02T09:00:00+08:00')
        cards = [
            {'title': '#673 (photos reach the Director as files): failed again'},
            {'title': '#686 (Stop fails safe): 4 more rare gaps'},
            {'title': '#658 (replies go to the Director): the restart fix failed review'},
            {'title': '#696 (Inbox message read): 2 reviews failed'},
            {'title': 'Seat comeback slice 3 (the read-only seat report): 2 reviews failed'},
        ]
        delivered_titles = [
            (485, 'Orca source follow-up: vendor transfer, pin evidence and first live check'),
            (506, 'Verify Browser restart continuity on an authorized test session'),
            (539, 'PES: Browser as the default OS workspace (N4)'),
            (540, "PES: Reports: sessions and feedback in plain terms (N5)"),
            (599, 'Authorize agent routine reuse at publication'),
            (601, 'Browser form fill and send: owned-account proof'),
        ] + [(610 + i, f'Sanitized closed item {i}: follow-up verification step') for i in range(21)]
        rows = [
            {'id': f'os#{num}', 'repo': 'os', 'kind': 'issue', 'stage': 'done',
             'status': 'Done', 'item': title, 'closed_at': '2026-12-02T01:30:00+08:00'}
            for num, title in delivered_titles
        ] + [
            {'id': f'os#{700 + i}', 'repo': 'os', 'kind': 'issue', 'stage': 'working',
             'status': 'Working', 'item': f'Active work {i}'}
            for i in range(17)
        ] + [
            {'id': 'os#799', 'repo': 'os', 'kind': 'issue', 'stage': 'paused',
             'status': 'Paused', 'item': 'Paused task example'}
        ]
        operations = (
            [{'id': f'op-00000000000{i}', 'title': f'Action {i}', 'outcome': 'completed', 'delegated': i < 2}
             for i in range(6)]
            + [{'id': 'op-000000000006', 'title': 'Action 6', 'outcome': 'failed', 'delegated': False},
               {'id': 'op-000000000007', 'title': 'Action 7', 'outcome': 'interrupted', 'delegated': False}]
        )
        gaps = [f'Source {i} unavailable' for i in range(4)]
        releases = {'dev': '5.0.121', 'edge': '5.0.121'}

        rendered = status.scheduled_html(slot, rows, cards, [], releases, operations, [], gaps)
        self.assertEqual(rendered.count('<blockquote expandable>'), 1)
        preview, _, detail = rendered.partition('<blockquote expandable>')
        visible_text = render(preview, 'HTML')[0]
        full_text = render(rendered, 'HTML')[0]
        detail_text = render(detail, 'HTML')[0]

        # 1. No raw HTML tags leak into rendered text.
        for tag in ('<b>', '</b>', '<i>', '</i>', '<code>', '</code>'):
            self.assertNotIn(tag, full_text)

        # 2. No mid-sentence truncation and no card body wall of text; one line per card with 'card waiting'.
        self.assertNotIn('…', full_text)
        for body_snippet in ('The 6 fixes', 'The core rule works', 'Your fix has 3 parts', '•', 'Smaller option:'):
            self.assertNotIn(body_snippet, full_text)
        self.assertIn('#673 (photos reach the Director as files): failed again · card waiting', visible_text)
        self.assertIn('#686 (Stop fails safe): 4 more rare gaps · card waiting', visible_text)
        self.assertIn('#658 (replies go to the Director): the restart fix failed review · card waiting', detail_text)
        self.assertIn('#696 (Inbox message read): 2 reviews failed · card waiting', detail_text)
        self.assertIn('Seat comeback slice 3 (the read-only seat report): 2 reviews failed · card waiting', detail_text)

        # 3. Header counts match what is listed or say +N more.
        self.assertIn('Needs you · 2 (+3 more)', visible_text)
        self.assertIn('Delivered since 21:00 · 1 (+26 more)', visible_text)

        # 4. Issue references carry 2-5 word plain names, never bare numbers.
        self.assertIn('os#485 (Orca source follow-up)', visible_text)
        self.assertNotRegex(full_text, r'os#\d+\b(?! \()')

        # 5. Fresh versions shown.
        self.assertIn('dev 5.0.121 · edge 5.0.121', visible_text)

        # 6. Plain words instead of jargon.
        for jargon in ('other outcomes', 'reading gaps', 'decisions under delegation'):
            self.assertNotIn(jargon, full_text.lower())
        self.assertIn('8 actions in 12 h (6 done, 1 failed, 1 stopped)', visible_text)
        self.assertIn('4 status checks unavailable', visible_text)
        self.assertIn('2 handled by Director', visible_text)

        # 7. One Bot API HTML message within 4096 UTF-16 code units, no duplicated visible items or headers.
        parts = relay.telegram_parts(rendered)
        self.assertEqual(len(parts), 1)
        self.assertLessEqual(relay._utf16_len(full_text), 4096)
        self.assertNotIn('#673', detail_text)
        self.assertNotIn('#686', detail_text)
        self.assertNotIn('os#485', detail_text)
        self.assertNotIn('Needs you · 5', full_text)

    def test_scheduled_digest_reads_fresh_verified_versions_and_honest_unknown_on_failure(self):
        import datetime as dt
        from om_work import board as board_mod
        from fake_telegram import render

        slot = dt.datetime.fromisoformat('2026-12-02T09:00:00+08:00')
        now = slot.timestamp()
        stale_board = {
            'work': [],
            'releases': [{'id': 'dev', 'version': '5.0.120'}, {'id': 'edge', 'version': '5.0.120'}],
            'gaps': [],
            'release_history': {},
        }
        commit = 'a' * 40
        digest = 'b' * 64
        edge_target = {'address': '10.0.0.2', 'user': 'ce', 'host_key': 'ssh-ed25519 AAAA'}
        edge_op = {
            'id': 'op-000000000010',
            'capability': 'edge.health',
            'class': 'O',
            'state': 'succeeded',
            'updated_at': '2026-12-02T08:55:00+08:00',
            'history': [{'state': 'succeeded', 'at': '2026-12-02T08:55:00+08:00'}],
            'plan': {'facts': {'edge': edge_target, 'api_version': 'ce-edge/v1', 'capability': 'edge.health', 'hostname': None}},
            'steps': [{'state': 'succeeded', 'native': {'version': '5.0.121', 'checks': {}}}],
        }
        fresh_dev = {'state': 'ok', 'version': '5.0.121', 'source_commit': commit, 'manifest_digest': digest}

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            admin = types.SimpleNamespace(store=store, policy={'edge': edge_target})

            def fake_read(self, name):
                if name == 'dev':
                    return fresh_dev
                if name == 'edge':
                    return edge_target
                if name == 'operations':
                    return [edge_op]
                if name == 'dev-release-receipt':
                    return {}
                raise AssertionError(f'unexpected source {name}')

            with patch.object(board_mod, '_cached', return_value=(stale_board, now - 60)), \
                    patch.object(board_mod, '_view_owner_cards', return_value={'cards': [], 'coverage': 'complete'}), \
                    patch.object(status.Sources, '__call__', fake_read):
                rendered = status.scheduled_digest(admin, slot, now)
                edge_op['state'] = 'failed'
                last_attempt = status.scheduled_digest(admin, slot, now)
            attempt_t = support.configured_time(dt.datetime.fromisoformat(edge_op['updated_at']))
            self.assertIn(f'dev 5.0.121 · edge unknown (last attempt {attempt_t.month_day} at {attempt_t.hhmm}{attempt_t.suffix})',
                          render(last_attempt, 'HTML')[0])
            # Keep literal China-time assertion for the digest area with Asia/Shanghai set openly.
            import om_settings
            with patch.object(om_settings, 'core_snapshot',
                              return_value=dict(om_settings.fallback_values(), time_zone='Asia/Shanghai')), \
                    patch.object(board_mod, '_cached', return_value=(stale_board, now - 60)), \
                    patch.object(board_mod, '_view_owner_cards', return_value={'cards': [], 'coverage': 'complete'}), \
                    patch.object(status.Sources, '__call__', fake_read):
                cn_last_attempt = status.scheduled_digest(admin, slot, now)
            self.assertIn('dev 5.0.121 · edge unknown (last attempt Dec 2 at 08:55 China time)',
                          render(cn_last_attempt, 'HTML')[0])
            visible = render(rendered, 'HTML')[0]
            self.assertIn('dev 5.0.121 · edge 5.0.121', visible)
            self.assertNotIn('5.0.120', visible)

            def failing_read(self, name):
                raise OSError('read failed')

            with patch.object(board_mod, '_cached', return_value=(stale_board, now - 60)), \
                    patch.object(board_mod, '_view_owner_cards', return_value={'cards': [], 'coverage': 'complete'}), \
                    patch.object(status.Sources, '__call__', failing_read):
                failed_rendered = status.scheduled_digest(admin, slot, now)
            failed_visible = render(failed_rendered, 'HTML')[0]
            self.assertIn('dev unknown · edge unknown', failed_visible)
            self.assertNotIn('5.0.120', failed_visible)

    def test_scheduled_digest_excludes_five_answered_cards_and_keeps_pending_card(self):
        import datetime as dt
        from om_work import board as board_mod
        from om_owner_requests import Requests
        from fake_telegram import render

        slot = dt.datetime.fromisoformat('2026-12-02T09:00:00+08:00')
        now = int(slot.timestamp())
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            requests = Requests(store, clock=lambda: now - 300)

            def make_card(ref, question, message_id):
                row = requests.create(
                    thread={'route': 'standalone', 'project': 'os', 'task': ref},
                    source={'kind': 'orca'}, reference=ref, question=question,
                    options=['Ship it', 'Hold'], expires_in_s=3600, epoch=1, use_html=True,
                )
                requests.claim_card(row['id'], use_html=True)
                return requests.bind_card(row['id'], nonce=row['card']['nonce'], message_id=message_id,
                                          owner=123456789, destination_verified=True)

            answered_specs = [
                ('c673-r6', '<b>#673 (photos reach the Director as files): failed again</b> Body text.', 101),
                ('c686-r6', '<b>#686 (Stop fails safe): 4 more rare gaps</b> Body text.', 102),
                ('c658-r10', '<b>#658 (replies go to the Director): the restart fix failed review</b> Body text.', 103),
                ('c696-r2', '<b>#696 (Inbox message read): 2 reviews failed</b> Body text.', 104),
                ('seat-s3', '<b>Seat comeback slice 3 (the read-only seat report): 2 reviews failed</b> Body text.', 105),
            ]
            created = [make_card(*spec) for spec in answered_specs]
            # Answer card 1 via Telegram tap -> state='answered'
            requests.answer(nonce=created[0]['card']['nonce'], message_id=101, owner=123456789, chat=123456789,
                            source={'kind': 'telegram', 'update_id': 1, 'message_id': 101, 'date': now - 120}, option=0)
            # Answer card 2 and mark delivered -> state='delivered'
            requests.answer(nonce=created[1]['card']['nonce'], message_id=102, owner=123456789, chat=123456789,
                            source={'kind': 'telegram', 'update_id': 2, 'message_id': 102, 'date': now - 110}, option=1)
            requests.update(created[1]['id'], lambda r: r.update(state='delivered'))
            # Close card 3 via Ask for changes -> state='closed'
            requests.card_followup(nonce=created[2]['card']['nonce'], message_id=103, owner=123456789, action='c',
                                   source={'kind': 'telegram', 'update_id': 3, 'message_id': 103, 'date': now - 100})
            requests.card_followup(nonce=created[2]['card']['nonce'], message_id=103, owner=123456789,
                                   answer='Keep the simpler rule.',
                                   source={'kind': 'telegram', 'update_id': 4, 'message_id': 203, 'date': now - 90})
            # Close card 4 directly -> state='closed'
            requests.update(created[3]['id'], lambda r: r.update(state='closed'))
            # Supersede card 5 -> state='superseded'
            requests.update(created[4]['id'], lambda r: r.update(state='superseded'))
            # Leave one actual pending open --html card
            make_card('pending-709', '<b>#709 (pending check): pick rollout order</b> Extra card body here.', 106)

            admin = types.SimpleNamespace(store=store, policy={})
            board_snapshot = {'work': [], 'releases': [], 'gaps': [], 'release_history': {}}

            def fake_read(self, name):
                if name == 'dev':
                    return {'state': 'missing'}
                if name == 'edge':
                    return None
                if name == 'operations':
                    return []
                raise AssertionError(f'unexpected source {name}')

            with patch('om_admin.owner_telegram_id', return_value='123456789'), \
                    patch.object(board_mod, '_cached', return_value=(board_snapshot, now - 60)), \
                    patch.object(status.Sources, '__call__', fake_read):
                rendered = status.scheduled_digest(admin, slot, now)
            text = render(rendered, 'HTML')[0]
            self.assertIn('Needs you · 1', text)
            self.assertIn('#709 (pending check): pick rollout order · card waiting', text)
            self.assertNotIn('Extra card body here.', text)
            self.assertNotIn('<b>', text)
            for settled in ('#673', '#686', '#658', '#696', 'Seat comeback slice 3'):
                self.assertNotIn(settled, text)

    def _render_open_owner_cards(self, *questions, gaps=()):
        import datetime as dt
        from om_work import board as board_mod
        from om_owner_requests import Requests

        slot = dt.datetime.fromisoformat('2026-12-02T09:00:00+08:00')
        now = int(slot.timestamp())
        owner = 123456789
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            requests = Requests(store, clock=lambda: now - 300)
            for index, (question, use_html) in enumerate(questions, 1):
                ref = f'fixture-{index}'
                row = requests.create(
                    thread={'route': 'standalone', 'project': 'os', 'task': ref},
                    source={'kind': 'orca'}, reference=ref, question=question,
                    options=['Ship it', 'Hold'], expires_in_s=3600, epoch=1, use_html=use_html,
                )
                requests.claim_card(row['id'], use_html=use_html)
                requests.bind_card(row['id'], nonce=row['card']['nonce'], message_id=index, owner=owner,
                                   destination_verified=True)
            admin = types.SimpleNamespace(store=store, policy={})
            board = {'work': [], 'releases': [], 'gaps': list(gaps), 'release_history': {}}
            readings = {'dev': {'state': 'missing'}, 'edge': None, 'operations': []}
            with patch('om_admin.owner_telegram_id', return_value=str(owner)), \
                    patch.object(board_mod, '_cached', return_value=(board, now - 60)), \
                    patch.object(status.Sources, '__call__', side_effect=readings.__getitem__):
                return status.scheduled_digest(admin, slot, now)

    def test_scheduled_digest_budgets_whole_open_card_rows_before_folding(self):
        from om_telegram_relay import _utf16_len, telegram_parts
        from fake_telegram import render

        def headline(label):
            unit = 'verify the install receipt & matching build before closing the release 📦, '
            prefix = f'{label}: '
            tail = ' should we ship it?'
            available = 2200 - len(prefix) - len(tail)
            checks = (unit * 40)[:available].rsplit(' ', 1)[0]
            return prefix + checks.ljust(available) + tail

        first, second = headline('First release'), headline('Second release')
        self.assertEqual((len(first), len(second)), (2200, 2200))
        digest = self._render_open_owner_cards(
            (f'<b>{first}</b>', True), (f'<b>{second}</b>', True), gaps=['Step readback unavailable.'])
        preview, fold, detail = digest.partition('<blockquote expandable>')
        visible = render(preview, 'HTML')[0]
        full = render(digest, 'HTML')[0]
        self.assertLessEqual(_utf16_len(full), 4096)
        self.assertEqual(telegram_parts(digest), [(digest, ())])
        self.assertTrue(fold)
        self.assertIn('Needs you · 1 (+1 more)', visible)
        self.assertIn(f'https://{c.VIEWER_NAME}/steps', preview)
        self.assertIn('1. ' + ' '.join(first.split()) + ' · card waiting 5m', visible.splitlines())
        self.assertNotIn('Second release', full)
        self.assertNotIn('Needs you', detail)
        self.assertEqual(full.count('card waiting'), 1)
        self.assertIn('Step readback unavailable.', detail)

    def test_scheduled_digest_keeps_the_whole_html_headline_once(self):
        from fake_telegram import render

        headline = 'Release 5.0.121 is ready. Should we ship it?'
        digest = self._render_open_owner_cards((f'<b>{headline}</b> Body with receipt details.', True))
        visible = render(digest, 'HTML')[0]
        self.assertEqual(visible.count(headline + ' · card waiting'), 1)
        self.assertNotIn('Body with receipt details.', visible)
        self.assertNotIn('<b>', visible)

    def test_scheduled_digest_escapes_literal_plain_text_card_markup(self):
        from fake_telegram import render

        question = 'Can the changelog show <b>bold</b> & <i>italic</i> literally?'
        digest = self._render_open_owner_cards((question + '\nThe details belong on the card.', False))
        visible = render(digest, 'HTML')[0]
        self.assertEqual(visible.count(question + ' · card waiting'), 1)
        self.assertIn('&lt;b&gt;bold&lt;/b&gt; &amp; &lt;i&gt;italic&lt;/i&gt;', digest)
        self.assertNotIn('The details belong on the card.', visible)

    def test_scheduled_html_lists_delegated_operations_in_one_section(self):
        import datetime as dt
        from fake_telegram import render

        slot = dt.datetime.fromisoformat('2026-12-02T09:00:00+08:00')
        operations = [
            {'id': 'op-000000000001', 'title': 'Director action', 'outcome': 'completed', 'delegated': True},
            {'id': 'op-000000000002', 'title': 'Regular action', 'outcome': 'completed', 'delegated': False},
        ]
        rows = [dict(op, status='Done', stage='done', kind='operation') for op in operations]
        digest = status.scheduled_html(slot, rows, [], [], {}, operations, [], [])
        full = render(digest, 'HTML')[0]
        self.assertIn('2 actions in 12 h (2 done)', full)
        self.assertIn('Actions in the last 12 hours · 1\n1. Regular action · completed', full)
        self.assertIn('Handled by Director · 1\n2. Director action · completed', full)
        self.assertNotIn('#row=op-000000000001', digest)
        self.assertNotIn('#row=op-000000000002', digest)

    def test_scheduled_html_caps_large_folded_list_to_one_telegram_message(self):
        import datetime as dt
        import re
        import om_telegram_relay as relay
        from fake_telegram import render

        slot = dt.datetime.fromisoformat('2026-12-02T09:00:00+08:00')
        rows = [
            {'id': f'os#{800 + i}', 'repo': 'os', 'kind': 'issue', 'stage': 'done',
             'status': 'Done', 'item': f'Closed feature {i}: verify end to end delivery path',
             'closed_at': '2026-12-02T01:30:00+08:00'}
            for i in range(120)
        ]
        rendered = status.scheduled_html(slot, rows, [], [], {'dev': '5.0.121', 'edge': '5.0.121'}, [], [], [])
        preview, _, detail = rendered.partition('<blockquote expandable>')
        visible_text = render(preview, 'HTML')[0]
        detail_text = render(detail, 'HTML')[0]
        full_text = render(rendered, 'HTML')[0]
        self.assertEqual(rendered.count('<blockquote expandable>'), 1)
        self.assertEqual(len(relay.telegram_parts(rendered)), 1)
        self.assertLessEqual(relay._utf16_len(full_text), 4096)
        self.assertIn('Delivered since 21:00 · 1 (+119 more)', visible_text)
        self.assertIn('1. os#800 (Closed feature 0) · issue closed', visible_text)
        self.assertNotIn('os#800', detail_text)
        kept_lines = [ln for ln in detail_text.splitlines() if re.match(r'^\d+\. ', ln)]
        self.assertGreater(len(kept_lines), 0)
        self.assertLess(len(kept_lines), len(rows) - 1)
        omitted = (len(rows) - 1) - len(kept_lines)
        self.assertIn(f'Delivered since 21:00 · {len(kept_lines)} more (+{omitted} on Workboard)', detail_text)
        expected_kept = [
            f'{idx + 1}. os#{800 + idx} (Closed feature {idx}) · issue closed'
            for idx in range(1, 1 + len(kept_lines))
        ]
        self.assertEqual(kept_lines, expected_kept)
        for idx in range(1 + len(kept_lines), len(rows)):
            self.assertNotIn(f'os#{800 + idx}', rendered)
            self.assertNotIn(f'Closed feature {idx}', full_text)
        self.assertNotIn('…', full_text)

    def test_scheduled_digest_shows_slot_age_for_delivered_open_cards_only(self):
        import datetime as dt
        from om_owner_requests import Requests
        from om_work import board as board_mod
        from fake_telegram import render

        slot = dt.datetime.fromisoformat('2026-12-02T21:00:00+08:00')
        slot_ts = int(slot.timestamp())
        now = slot_ts + 180  # 3m past the slot; displayed age stays tied to slot, not now.
        owner = 123456789
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()

            def add_card(ref, question, created_at, message_id=None, *, delivered=True):
                requests = Requests(store, clock=lambda: created_at)
                row = requests.create(
                    thread={'route': 'standalone', 'project': 'os', 'task': ref},
                    source={'kind': 'orca'}, reference=ref, question=question,
                    options=['Ship it', 'Hold'], expires_in_s=7 * 86400, epoch=1, use_html=False,
                )
                requests.claim_card(row['id'], use_html=False)
                if delivered:
                    requests.bind_card(row['id'], nonce=row['card']['nonce'], message_id=message_id,
                                       owner=owner, destination_verified=True)

            # 1d 3h before slot (no ': ' in headline -> entry_line path)
            add_card('age-day', 'Confirm the staged release cut', slot_ts - (86400 + 3 * 3600), 201)
            # 2h 15m before slot (with ': ' in headline -> subject/ask path)
            add_card('age-hours', '#877 (card checks): approve rollout order', slot_ts - (2 * 3600 + 15 * 60), 202)
            # Opened after slot but before now -> verified open card, but age at slot is unavailable
            add_card('age-after-slot', '#877 (after slot): keep waiting label plain', slot_ts + 60, 203)
            # Undelivered open card (missing receipt past wait window) -> keeps undelivered label without age
            add_card('age-undelivered', '#877 (lost card): never arrived', slot_ts - 600, delivered=False)

            admin = types.SimpleNamespace(store=store, policy={})
            board = {'work': [], 'releases': [], 'gaps': [], 'release_history': {}}
            readings = {'dev': {'state': 'missing'}, 'edge': None, 'operations': []}
            with patch('om_admin.owner_telegram_id', return_value=str(owner)), \
                    patch.object(board_mod, '_cached', return_value=(board, now - 60)), \
                    patch.object(status.Sources, '__call__', side_effect=readings.__getitem__):
                rendered = status.scheduled_digest(admin, slot, now)

        full = render(rendered, 'HTML')[0]
        full_lines = full.splitlines()
        self.assertIn('1. Confirm the staged release cut · card waiting 1d 3h', full_lines)
        self.assertIn('2. #877 (card checks): approve rollout order · card waiting 2h 15m', full_lines)
        self.assertNotIn('2h 18m', full)
        self.assertIn('4. #877 (after slot): keep waiting label plain · card waiting', full_lines)
        self.assertIn('3. #877 (lost card): never arrived · Telegram card not delivered', full_lines)

        # Unavailable opened_at values on delivered cards preserve the plain waiting label.
        unavailable = [
            {'title': 'Missing age card'},
            {'title': 'Boolean age card', 'opened_at': True},
            {'title': 'Non-finite age card', 'opened_at': float('nan')},
            {'title': 'Zero age card', 'opened_at': 0},
        ]
        fallback_lines = render(status.scheduled_html(slot, [], unavailable, [], {}, [], [], []), 'HTML')[0].splitlines()
        for index, card in enumerate(unavailable, 1):
            self.assertIn(f'{index}. {card["title"]} · card waiting', fallback_lines)

    def test_1070_0900_digest_renders_weekly_delivery_counts_and_not_measured_for_gaps_and_partial_weeks(self):
        import datetime as dt
        import om_delivery_admission as admission
        from fake_telegram import render

        slot = dt.datetime.fromisoformat('2026-12-09T09:00:00+08:00')
        now = slot.timestamp()
        w_cur = admission.china_iso_week(now)
        w_prev = admission.china_iso_week(now - 7 * 86400)
        weekly = admission.build_weekly_view(
            watch_counters={
                'schema': admission.WEEKLY_SCHEMA,
                'measured_since': now - 7200,
                'weeks': {
                    w_cur: {
                        'first_at': now - 7200,
                        'last_at': now - 60,
                        'passes': 12,
                        'gaps': 1,
                        'never_started': {'total': 0, 'by_reason': {}},
                    },
                },
            },
            start_ready_counters={
                'schema': admission.WEEKLY_SCHEMA,
                'measured_since': now - 7200,
                'weeks': {
                    w_cur: {
                        'first_at': now - 7200,
                        'last_at': now - 60,
                        'passes': 12,
                        'gaps': 0,
                        'never_started': {'total': 3, 'by_reason': {'host_memory_low': 2, 'pod_build_slots_low': 1}},
                    },
                },
            },
            now=now,
        )
        rendered = status.scheduled_html(
            slot, [], [], [], {'dev': '5.0.433', 'edge': '5.0.433'}, [], [], [],
            window=slot - dt.timedelta(hours=12),
            weekly_delivery=weekly,
        )
        full = render(rendered, 'HTML')[0]
        self.assertIn('Weekly delivery counters', full)
        self.assertIn(w_cur, full)
        self.assertIn('never-started 3', full)
        self.assertIn('host_memory_low 2', full)
        self.assertIn(w_prev, full)
        self.assertIn('not measured', full)

    def test_a5_12_real_start_ready_writer_reaches_0900_digest_through_sources_default_path(self):
        import datetime as dt
        import os
        import pathlib
        import tempfile
        import types
        import om_admin_store as st
        import om_delivery_admission as admission
        import om_start_ready as start_ready
        from fake_telegram import render

        slot = dt.datetime.fromisoformat('2026-12-09T09:00:00+08:00')
        now = slot.timestamp()
        w_cur = admission.china_iso_week(now)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(mode='normal', setup={'completed': True}))
            admin = types.SimpleNamespace(store=store, registered={'os'})

            with patch('om_core.HOME', root), \
                    patch('om_core.uidgid', return_value=(os.getuid(), os.getgid())):
                sr_env = start_ready.StartReadyEnv(
                    owner_uid=os.getuid(), euid=os.getuid(), watch_reservation=True, now=now,
                )
                with self.assertRaises(start_ready.StartReadyRefused):
                    with start_ready._admission_attempt(sr_env, 'watch_start', 998) as (_fd, attempt):
                        attempt.eligible = {998}
                        attempt.proved_slots = True
                        raise start_ready.StartReadyRefused('pod_implement_held', 'Implement held')

                sources = status.Sources(admin)
                weekly = status._digest_weekly_delivery(lambda name: getattr(sources, name), now)

            rendered = status.scheduled_html(
                slot, [], [], [], {'dev': '5.0.433', 'edge': '5.0.433'}, [], [], [],
                window=slot - dt.timedelta(hours=12),
                weekly_delivery=weekly,
            )
            full = render(rendered, 'HTML')[0]
            self.assertIn('Weekly delivery counters', full)
            self.assertIn(w_cur, full)
            self.assertIn('never-started 1 (pod_implement_held 1)', full)

    def test_1200_digest_excludes_closed_plans_and_shows_stale_and_malformed(self):
        import datetime as dt
        import os
        from fake_telegram import render

        self.doCleanups()
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)

            def write_plan(project, slug, content):
                folder = root / 'evidence' / project / 'analysts' / slug
                folder.mkdir(parents=True, exist_ok=True)
                (folder / 'PLAN.md').write_text(content, encoding='utf-8')

            write_plan('os', 'live-plan', 'Workboard: 1 / working\nDispatcher: run:r1\nTouches: os#10\n')
            write_plan('os', 'retired-closed', 'Status: Closed (2026-12-17, analyst closed)\nWorkboard: 1 / advising\nDispatcher: run:r1\nTouches: os#11\n')
            write_plan('os', 'missed-close', 'Workboard: 1 / advising\nDispatcher: run:r1\nTouches: os#12\n')
            write_plan('os', 'bad-status', 'Status: closed\nWorkboard: 1 / advising\nDispatcher: run:r1\nTouches: os#13\n')

            payload = {'data': {
                'r0': {'issue': {'number': 10, 'state': 'OPEN', 'title': 'Live work'}},
            }}
            native = Mock(return_value=(0, json.dumps(payload).encode(), b''))
            orca = Mock()
            gaps = []
            reader = types.SimpleNamespace(_native_call=native, _native_orca=orca)
            with patch.object(status.c, 'HOME', root), \
                    patch.object(status.c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch('om_work.analyst_plans.live_analyst_plans',
                          return_value=frozenset({('os', 'live-plan')})):
                plans = status._digest_plans(reader, gaps)

            self.assertEqual(plans, [
                ('live plan (os)', [('os#10 (Live work)', 'open')]),
                ('missed close (os)', [], 'stale'),
                ('bad status (os)', [], 'malformed'),
            ])
            self.assertIn('Some plans have malformed Status markers.', gaps)

            slot = dt.datetime.fromisoformat('2026-12-17T09:00:00+08:00')
            rendered = status.scheduled_html(
                slot, [], [], [], {'dev': '5.0.501', 'edge': '5.0.501'}, [], [], gaps,
                window=slot - dt.timedelta(hours=12), plans=plans,
            )
            full = render(rendered, 'HTML')[0]
            self.assertIn('Open plans', full)
            self.assertIn('live plan (os) · 1 open, 0 closed', full)
            self.assertNotIn('retired closed', full)
            self.assertIn('Stale plans', full)
            self.assertIn('missed close (os) · stale (no Analyst)', full)
            self.assertIn('bad status (os) · malformed Status marker', full)

            # If live Analyst discovery is unavailable, fail closed: record a gap and do not falsely mark stale.
            gaps_unavail = []
            with patch.object(status.c, 'HOME', root), \
                    patch.object(status.c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch('om_work.analyst_plans.live_analyst_plans', return_value=None):
                plans_unavail = status._digest_plans(reader, gaps_unavail)
            self.assertIn('Live Analyst workspaces unavailable.', gaps_unavail)
            self.assertFalse(any(len(row) > 2 and row[2] == 'stale' for row in plans_unavail))


if __name__ == '__main__':
    unittest.main()
