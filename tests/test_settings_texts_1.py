"""Tests that user-facing messages in PR 1 (om_monitor, om_project_create, om_pod_reads) name the configured owner (os#2)."""
from __future__ import annotations

import copy
import pathlib
import tempfile
import types
import unittest
from unittest.mock import patch

import support  # noqa: F401
import om_admin_store as st
import om_afk
import om_lead_asks
import om_lead_mail
import om_monitor as mon
import om_owner_requests
import om_pod_reads
import om_project_create
import om_roles_thin
import om_settings

NOW = 1_798_400_000.0


def _second_owner(*, gateway_host: str = 'gate-1') -> dict:
    snap = copy.deepcopy(om_settings.fallback_values())
    snap.update(
        machine_name='anvil',
        owner_name='Alex',
        linux_user='alex',
        github_user='alex-dev',
        home='/srv/alex',
    )
    snap['gateway']['enabled'] = bool(gateway_host)
    snap['gateway']['host'] = gateway_host
    return snap


def _letter(to_run: str, subject: str, body: str, ref: str = 'ref') -> dict:
    return {
        'state': 'sending',
        'to': 'run:' + to_run,
        'subject': subject,
        'body': body,
        'ref': ref,
    }


class ProjectCreateAndPodReadsTextTests(unittest.TestCase):
    def test_project_create_owner_uses_configured_linux_user(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                patch.object(om_project_create.c, 'require_owner'), \
                patch.object(om_project_create.c, 'require_host'), \
                patch.object(om_project_create.om_context, 'inspect', return_value={'no_new_privileges': 0}):
            text = om_project_create._owner()
        self.assertTrue(text.startswith('alex on '), text)
        self.assertNotIn('j3w1', text)

    def test_project_create_orca_sync_uses_configured_linux_user(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                patch.object(om_project_create.os, 'geteuid', return_value=0):
            text = om_project_create.orca_sync('demo-app')
        self.assertIn('run it as alex, with Orca running', text)
        self.assertNotIn('j3w1', text)

    def test_pod_reads_executable_missing_uses_configured_linux_user(self):
        payload = '{"status":"unavailable","blocker":"pod_executable_missing"}'
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()):
            with self.assertRaises(om_pod_reads.Problem) as ctx:
                om_pod_reads.objectives(127, payload)
        self.assertEqual(ctx.exception.code, 'pod_executable_missing')
        self.assertIn('not installed for alex.', str(ctx.exception))
        self.assertNotIn('j3w1', str(ctx.exception))


class MonitorOwnerAndEdgeTextTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.store = st.Store(self.tmp / 'admin', self.tmp / 'anchor/instance')
        self.store.init()
        self.monitor = mon.Monitor(root=self.tmp / 'monitor', store=self.store)

    def tearDown(self):
        self._tmp.cleanup()

    def _make_save(self, watch: dict, queued: list[tuple[str, dict]]):
        def save(section, key, value=None, mark=None, stale_marks=(), *, before_replace=None):
            watch[section].pop(key, None)
            if value is not None:
                watch[section][key] = copy.deepcopy(value)
                if section == 'rows':
                    queued.append((key, watch[section][key]))

        return save

    def test_monitor_edge_resource_and_collect_edge_use_configured_gateway_host(self):
        ev = {
            'resource': 'edge',
            'condition': 'nginx',
            'event': 'detected',
            'detail': 'down',
            'level': 'FAIL',
            'key': 'edge/nginx',
        }
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()):
            item = mon.event_item(ev)
            plain = mon._plain_check_name('edge', 'nginx')
            headline = mon._alert_headline(ev)

            no_edge_admin = types.SimpleNamespace(policy={})
            no_edge = mon.collect_edge(lambda: no_edge_admin, lambda: {}, now=lambda: NOW)

            ok_admin = types.SimpleNamespace(
                policy={'edge': {'host': 'gate-1'}},
                request=lambda req, who: {
                    'result': {'ok': True, 'data': {'checks': {'reboot-pending': 1}}},
                },
            )
            reboot = mon.collect_edge(lambda: ok_admin, lambda: {}, now=lambda: NOW)

        self.assertIn('gate-1', str(item))
        self.assertNotIn('ce-edge', str(item))
        self.assertIn('gate-1', plain)
        self.assertNotIn('ce-edge', plain)
        self.assertIn('gate-1', headline)
        self.assertNotIn('ce-edge', headline)

        no_edge_detail = no_edge['findings'][0]['detail']
        self.assertIn('names no gate-1', no_edge_detail)
        self.assertNotIn('ce-edge', no_edge_detail)

        reboot_detail = reboot['findings'][0]['detail']
        self.assertIn('reboot gate-1 when convenient', reboot_detail)
        self.assertNotIn('ce-edge', reboot_detail)

    def test_monitor_empty_gateway_host_uses_the_gateway(self):
        ev = {
            'resource': 'edge',
            'condition': 'nginx',
            'event': 'detected',
            'detail': 'down',
            'level': 'FAIL',
            'key': 'edge/nginx',
        }
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner(gateway_host='')):
            item = mon.event_item(ev)
            plain = mon._plain_check_name('edge', 'nginx')
            headline = mon._alert_headline(ev)

            no_edge_admin = types.SimpleNamespace(policy={})
            no_edge = mon.collect_edge(lambda: no_edge_admin, lambda: {}, now=lambda: NOW)

            ok_admin = types.SimpleNamespace(
                policy={'edge': {'host': ''}},
                request=lambda req, who: {
                    'result': {'ok': True, 'data': {'checks': {'reboot-pending': 1}}},
                },
            )
            reboot = mon.collect_edge(lambda: ok_admin, lambda: {}, now=lambda: NOW)

        self.assertIn('the gateway', str(item))
        self.assertNotIn('ce-edge', str(item))
        self.assertIn('the gateway', plain)
        self.assertIn('the gateway', headline)

        no_edge_detail = no_edge['findings'][0]['detail']
        self.assertIn('the gateway', no_edge_detail)
        self.assertNotIn('names no  ', no_edge_detail)
        self.assertNotIn('names no (', no_edge_detail)
        self.assertNotIn('ce-edge', no_edge_detail)

        reboot_detail = reboot['findings'][0]['detail']
        self.assertIn('reboot the gateway when convenient', reboot_detail)
        self.assertNotIn('reboot  when convenient', reboot_detail)
        self.assertNotIn('ce-edge', reboot_detail)

    def test_monitor_director_launch_watch_uses_configured_owner_name(self):
        watch = {'rows': {}, 'seen': {}}
        queued: list[tuple[str, dict]] = []
        launch = {'process': ['claude', '1234'], 'missing': ['--settings'], 'run': 'run_dir-1'}
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                patch.object(om_roles_thin, 'director_launch_observation', return_value=launch), \
                patch.object(self.monitor, '_dev_os_lead_run', return_value=None):
            self.monitor.director_launch_watch(object(), watch, self._make_save(watch, queued), _letter, set())
        self.assertEqual(len(queued), 1)
        body = queued[0][1]['body']
        self.assertIn('In that pane, Alex runs this command.', body)
        self.assertNotIn('j3w1', body)

    def test_monitor_lead_asks_watch_uses_configured_owner_name(self):
        watch = {
            'rows': {},
            'seen': {},
            'lead_ask_lead': 'run_lead-1',
            'lead_ask_director': 'run_dir-1',
        }
        queued: list[tuple[str, dict]] = []
        row = {'id': 'msg_overdue1'}
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                patch.object(self.monitor, '_lead_ask_routes', return_value=('run_lead-1', 'run_dir-1', 'run_dir-1')), \
                patch.object(om_lead_asks, 'read', return_value=[row]), \
                patch.object(om_lead_asks, 'overdue', return_value=[row]), \
                patch.object(om_lead_asks, 'listing', return_value='- msg_overdue1'), \
                patch.object(om_lead_mail, 'shown_at', return_value={}):
            self.monitor.lead_asks_watch(watch, self._make_save(watch, queued), _letter, NOW, set())
        self.assertEqual(len(queued), 1)
        body = queued[0][1]['body']
        self.assertIn('ask Alex by card for a new decision.', body)
        self.assertNotIn('j3w1', body)

    def test_monitor_unknown_wakes_uses_configured_owner_name(self):
        watch = {'rows': {}, 'seen': {}}
        queued: list[tuple[str, dict]] = []
        ops = [
            {'id': 'op-card', 'capability': 'dev.roles.start', 'args': {}, 'verdict': 'timeout'},
            {'id': 'op-ssh', 'capability': 'dev.reboot', 'args': {}, 'verdict': 'lost'},
        ]

        def fake_classify(op, ctx, outcome, mode):
            action = 'resolve_without_role' if op['id'] == 'op-card' else 'ssh'
            return types.SimpleNamespace(action=action)

        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                patch.object(self.store, 'list', return_value=ops), \
                patch.object(om_roles_thin.RoleRecords, 'rows',
                             return_value=[{'role': 'director', 'state': 'running', 'run': 'run_dir-1'}]), \
                patch.object(om_roles_thin, 'classify_settlement', side_effect=fake_classify):
            self.monitor.unknown_wakes(watch, self._make_save(watch, queued), _letter, NOW)
        self.assertEqual(len(queued), 1)
        body = queued[0][1]['body']
        self.assertIn('For an admin.resolve card, ask Alex for one confirmation card', body)
        self.assertIn('ask Alex to run it over SSH', body)
        self.assertNotIn('j3w1', body)

    def test_monitor_pod_afk_reask_uses_configured_owner_name(self):
        watch = {'rows': {}, 'seen': {}}
        queued: list[tuple[str, dict]] = []
        row = {
            'id': 'oq-1',
            'logical': 'log-1',
            'reference': 'ref-1',
            'source': {'answer_run': 'run_lead-1'},
        }
        fake_requests = types.SimpleNamespace(
            _directory=lambda create=False: True,
            _rows=lambda: [row],
            note_afk_wait=lambda rid, reason: None,
        )
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                patch.object(om_afk, 'delegated_window_locked', return_value={'id': 'win-1'}), \
                patch.object(om_owner_requests, 'pod_afk_card', return_value=None), \
                patch.object(om_owner_requests, 'ordinary_afk_choice', return_value=None), \
                patch.object(om_owner_requests, 'afk_needs_reask', return_value=True), \
                patch.object(om_owner_requests, 'afk_question_holds', return_value=False):
            self.monitor._wake_pod_afk_cards(
                object(), watch, self._make_save(watch, queued), _letter, NOW, 1, fake_requests, set(), lambda: 10.0,
            )
        self.assertEqual(len(queued), 1)
        body = queued[0][1]['body']
        self.assertIn('Never do this once Alex has answered.', body)
        self.assertNotIn('j3w1', body)


if __name__ == '__main__':
    unittest.main()
