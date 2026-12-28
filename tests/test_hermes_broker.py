"""The OM Hermes broker, its in-unit task helper and its MCP front, mocked: authorization from
peer credentials and cgroup, the fixed action table, git lockdown, the task ledger and taint,
handoffs, and the legacy tools as v3 administrator requests once CE is set up. No unit is
started; runners are recorded."""
import contextlib
from importlib import machinery, util
import io
import json
import os
import pathlib
import subprocess
import shlex
import time
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
from support import ROOT
import om_core as c
import om_hermes_paths as hp
import om_hermes_broker as b
import om_polkit

SETTINGS = hp.validate_settings({})
REPOS = ['example.com', 'demo-intake', 'os']


def load(name):
    loader = machinery.SourceFileLoader(name.replace('-', '_'), str(ROOT / 'kit/bin' / name))
    spec = util.spec_from_loader(loader.name, loader)
    module = util.module_from_spec(spec)
    loader.exec_module(module)
    return module


mcp = load('om-hermes-mcp')
probe = load('om-hermes-probe')


class CallerTests(unittest.TestCase):
    def proc(self, cgroup):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        (pathlib.Path(t.name) / '42').mkdir()
        (pathlib.Path(t.name) / '42/cgroup').write_text('0::' + cgroup + '\n')
        return pathlib.Path(t.name)

    def test_only_the_gateway_and_owner_chats_in_the_hermes_slice_are_callers(self):
        self.assertEqual(b.unit_of(42, self.proc('/om.slice/om-hermes.slice/om-hermes.service')), 'om-hermes.service')
        self.assertEqual(b.unit_of(42, self.proc('/om.slice/om-hermes.slice/om-hermes-chat-0123456789ab.service')),
                         'om-hermes-chat-0123456789ab.service')
        for cg in ('/om.slice/om-workloads.slice/orca-serve.service',
                   '/user.slice/user-965.slice/user@965.service/app.slice/om-hermes.service',
                   '/om.slice/om-hermes.slice/om-hermes.service/child'):
            with self.subTest(cg):
                with self.assertRaises(b.Refusal):
                    b.unit_of(42, self.proc(cg))

    def show(self, user='om-hermes', state='active', env=''):
        return lambda args: subprocess.CompletedProcess(args, 0, 'User=' + user + '\nActiveState=' + state
                                                        + '\nEnvironment=HOME=/home/om-hermes ' + env + '\n', '')

    def test_the_scope_comes_from_pid1_never_from_the_caller(self):
        with patch.object(b, 'unit_of', return_value='om-hermes-chat-0123456789ab.service'):
            who = b.caller(42, 965, 965, self.show(env='OM_HERMES_SCOPE=example.com/fix'))
            self.assertEqual((who['kind'], who['scope']), ('chat', ('example.com', 'fix')))
            self.assertIsNone(b.caller(42, 965, 965, self.show())['scope'])
            with self.assertRaises(b.Refusal):
                b.caller(42, 965, 965, self.show(user=c.OWNER))
            with self.assertRaises(b.Refusal):
                b.caller(42, 965, 965, self.show(state='inactive'))
        with self.assertRaisesRegex(b.Refusal, 'Only the om-hermes account'):
            b.caller(42, 1000, 965)


class AuthorizeTests(unittest.TestCase):
    gateway = {'kind': 'gateway', 'scope': None}
    chat = {'kind': 'chat', 'scope': ('example.com', 'fix')}

    def check(self, who, action, req, **settings):
        b.authorize(who, action, req, hp.validate_settings(settings, REPOS), REPOS)

    def test_observations_and_preparation_are_open_to_both(self):
        for who in (self.gateway, self.chat):
            self.check(who, 'observe.projects', {})

    def test_handoff_start_is_retired_and_a_pod_start_is_a_governed_request(self):
        # The 2.29 start verified a terminal only (#48 D3) and trusted a listing; a Pod objective now
        # starts through pod.objective.start, which reads back every link. No table, handler or tool
        # keeps the old start, so no request can reach it.
        self.assertNotIn('handoff.start', hp.ACTIONS)
        self.assertNotIn('handoff.start', b.HANDLERS)
        self.assertFalse(hasattr(b, 'handoff_start'))
        for who in (self.gateway, self.chat):
            with self.subTest(who['kind']), self.assertRaises(b.Refusal) as e:
                self.check(who, 'handoff.start', {'id': 'h1'})
            self.assertEqual(e.exception.code, 'unknown_action')
        with self.assertRaises(b.Refusal) as e:
            b.dispatch({'action': 'handoff.start', 'id': 'h1'}, dict(self.gateway, unit='om-hermes.service'))
        self.assertEqual(e.exception.code, 'unknown_action')

    def test_unknown_actions_projects_and_tasks_are_refused(self):
        # "Any registered project" never means an unregistered one, from Telegram or a chat.
        for who in (self.gateway, self.chat, {'kind': 'chat', 'scope': None}):
            for action, req, code in (('shell.exec', {}, 'unknown_action'),
                                      ('task.run', {'project': 'example.com', 'task': 'x'}, 'unknown_action'),
                                      ('observe.tasks', {'project': 'unregistered'}, 'project')):
                with self.subTest(action, who=who):
                    with self.assertRaises(b.Refusal) as ctx:
                        self.check(who, action, req)
                    self.assertEqual(ctx.exception.code, code)

    def test_a_monitor_investigation_observes_only(self):
        who = {'kind': 'investigation', 'scope': None}
        self.check(who, 'observe.projects', {})

    def test_no_action_publishes_merges_deploys_or_deletes(self):
        for action, (description, _, _) in hp.ACTIONS.items():
            self.assertFalse(action.startswith(('publish', 'push', 'merge', 'deploy', 'delete')), action)


class ObserveTests(unittest.TestCase):
    def test_results_carry_source_time_scope_and_limitations(self):
        with patch.object(b, 'observe_props', return_value=[]):
            r = b.observe('observe.projects', {}, unit(0, json.dumps({'ok': True, 'token': 'secret'}).encode()))
        self.assertEqual(r['status'], 'ok')
        for key in ('source', 'observed_at', 'scope', 'result', 'limitations', 'freshness'):
            self.assertIn(key, r)
        self.assertEqual(r['result']['token'], '[REDACTED]')

    def test_a_heavy_observation_names_what_it_cannot_see_and_the_owner_command_that_can(self):
        # 2.25.0: Hermes turned root-only NOT_TESTED rows into "I cannot certify it as healthy".
        report = json.dumps({'schema_version': 1, 'command': 'host check', 'exit_code': 1, 'rows': []}).encode()
        with patch.object(b, 'observe_props', return_value=[]):
            r = b.observe('observe.host_check', {}, unit(1, report))
            self.assertEqual(r['owner_checks'], ['admin_request dev.host.check'], '4.1.0: no SSH for routine health')
            self.assertIn('NOT_TESTED here by design', r['limitations'][-1])
            r = b.observe('observe.projects', {}, unit(0, b'{}'))
            self.assertEqual(r['owner_checks'], [])

    def test_a_check_that_could_not_run_is_unavailable_never_empty_or_healthy(self):
        with patch.object(b, 'observe_props', return_value=[]):
            r = b.observe('observe.tasks', {'project': 'x'}, lambda *a, **k: (2, b'', b'boom'))
            self.assertEqual((r['status'], r['source']), ('unavailable', 'omctl tasks list x'))
            r = b.observe('observe.net', {}, lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired('x', 1)))
            self.assertEqual(r['status'], 'unavailable')
            self.assertIsNone(r['result'])


def unit(child, out=b'', err=b''):
    """An observation unit that ran: the command's output, and the trailer's exit as PID1 reported
    it to systemd-run: 100 plus the command's status, or 103 with the status named on stderr."""
    if child > 2:
        return lambda argv, props, env=None, **kw: (103, out, err + b'om-observe: exited ' + str(child).encode())
    return lambda argv, props, env=None, **kw: (100 + child, out, err)


class ObserveContractTests(unittest.TestCase):
    def test_batch_unit_timing_correlates_exact_unit_without_logging_environment_or_payload(self):
        import om_admin_store as st_mod
        secret = b'private-fixture-not-for-the-journal'
        calls = []
        def run(args, **kwargs):
            calls.append(args)
            unit = next(a.removeprefix('--unit=') for a in args if a.startswith('--unit='))
            return subprocess.CompletedProcess(args, 0, secret,
                ('\nom-read-complete:' + unit + ':0\n').encode())
        log = io.StringIO()
        with st_mod.admission_budget(), contextlib.redirect_stderr(log), patch('subprocess.run', side_effect=run):
            result = b.owner_unit(b.pod_command('admission', '--batch', '--timeout', '18', '--json'),
                b.observe_props(), {'FIXTURE_SECRET': secret.decode()}, stdin=secret,
                timeout=37, bounded_read=True)
        self.assertEqual(result, (0, secret, b''))
        self.assertNotIn(secret.decode(), log.getvalue())
        [event] = [json.loads(line.removeprefix('om-admission: ')) for line in log.getvalue().splitlines()]
        self.assertEqual(event['event'], 'unit_wrapper')
        self.assertEqual(event['pod_timeout_s'], 18)
        self.assertEqual(event['unit'], next(a.removeprefix('--unit=') for a in calls[0] if a.startswith('--unit=')))
        self.assertGreaterEqual(event['end_ns'], event['start_ns'])
        self.assertIn('--property=RuntimeMaxSec=18.000000', calls[0])
        self.assertIn('--property=NoNewPrivileges=yes', calls[0])

    def guarded_args(self, argv, *, deadline=None, phase='0.08', unit='om-hermes-observe-fixture'):
        deadline = deadline if deadline is not None else time.monotonic_ns() + 500_000_000
        return ['/usr/bin/python3', '-I', '-c', b.READ_COMMAND, str(deadline), phase, unit, *argv]

    def test_expired_queue_guard_skips_preparation_and_expired_payload_guard_skips_read(self):
        # Real isolated Python guards only; no manager, unit or native Orca/Pod command starts.
        expired = time.monotonic_ns() - 1
        condition = subprocess.run(['/usr/bin/python3', '-I', '-c', b.READ_CONDITION, str(expired)],
                                   capture_output=True, timeout=2)
        self.assertEqual(condition.returncode, 255)
        child = subprocess.run(self.guarded_args(['/usr/bin/printf', 'must not execute'], deadline=expired),
                               capture_output=True, timeout=2)
        self.assertEqual(child.returncode, 124)
        self.assertEqual(child.stdout, b'')
        self.assertNotIn(b'om-read-complete', child.stderr)

    def test_guard_executes_normal_read_and_preserves_literal_arguments_and_native_refusal(self):
        # What a read prints and how it ends, not its budget: the default 0.08 s phase let a loaded runner's
        # timeout kill printf before it wrote (main 7ab207c: rc 0, empty output). Budget kills have their own test.
        def guarded(argv):
            return subprocess.run(self.guarded_args(argv, phase='10', deadline=time.monotonic_ns() + 10_000_000_000),
                                  capture_output=True, timeout=30)
        child = guarded(['/usr/bin/printf', '%s', '$(id); literal'])
        self.assertEqual((child.returncode, child.stdout), (0, b'$(id); literal'))
        self.assertIn(b'om-read-complete:om-hermes-observe-fixture:0', child.stderr)
        child = guarded(['/bin/sh', '-c', 'exit 1'])
        self.assertEqual(child.returncode, 0)  # unit success is distinct from the native refusal status
        self.assertIn(b'om-read-complete:om-hermes-observe-fixture:1', child.stderr)

    def test_the_phase_bounds_a_read_whose_deadline_is_later(self):
        # The guard spends min(deadline, phase) (R132-01): a 0.05 s phase stops a 30 s read under a 10 s deadline.
        started = time.monotonic()
        child = subprocess.run(self.guarded_args(['/usr/bin/sleep', '30'], phase='0.05',
                                                 deadline=time.monotonic_ns() + 10_000_000_000),
                               capture_output=True, timeout=30)
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(child.returncode, 0)
        self.assertIn(b'om-read-complete:om-hermes-observe-fixture:expired', child.stderr)

    def test_absolute_remaining_budget_kills_a_read_that_printed_json_then_ignored_term(self):
        # The budget covers both interpreters' start-up even on a loaded runner, so the read prints its JSON
        # before the deadline and is killed long before its own 30 s sleep would end.
        program = 'import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print("{}",flush=True);time.sleep(30)'
        started = time.monotonic()
        child = subprocess.run(self.guarded_args(['/usr/bin/python3', '-I', '-c', program], phase='10',
                                deadline=time.monotonic_ns() + 2_000_000_000), capture_output=True, timeout=15)
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(child.stdout, b'{}\n')
        self.assertNotIn(b'om-read-complete:om-hermes-observe-fixture:0', child.stderr)
        self.assertNotIn(b'om-read-complete:om-hermes-observe-fixture:1', child.stderr)

    def test_unit_admission_guard_and_phase_bounds_preserve_confinement(self):
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 1, b'', b'cannot admit')) as sp:
            result = b.owner_unit(['orca-ide', 'repo', 'list', '--json'], b.observe_props(), timeout=10, bounded_read=True)
        args = sp.call_args.args[0]
        self.assertNotIn('--property=JobTimeoutSec=4.500000', args)
        self.assertIn('--property=TimeoutStartSec=4.500000', args)
        self.assertIn('--property=RuntimeMaxSec=4.500000', args)
        self.assertIn('--property=TimeoutStopSec=0.500000', args)

        self.assertIn('--property=TimeoutStopFailureMode=kill', args)
        self.assertIn('--property=KillMode=control-group', args)
        self.assertIn('--property=SendSIGKILL=yes', args)
        condition = next(a.removeprefix('--property=ExecCondition=') for a in args if a.startswith('--property=ExecCondition='))
        words = shlex.split(condition)
        self.assertEqual(words[:4], ['/usr/bin/python3', '-I', '-c', b.READ_CONDITION])
        payload = args[args.index('--') + 1:]
        self.assertEqual(payload[:4], ['/usr/bin/python3', '-I', '-c', b.READ_COMMAND])
        self.assertEqual(words[4], payload[4])
        self.assertEqual(payload[7:], ['orca-ide', 'repo', 'list', '--json'])
        self.assertIn('--property=NoNewPrivileges=yes', args)
        self.assertIn('--property=PrivatePIDs=yes', args)
        self.assertIn('--property=PrivateDevices=yes', args)
        self.assertIn('--property=CapabilityBoundingSet=', args)
        self.assertIn('--property=AmbientCapabilities=', args)
        self.assertIn(b'cannot admit', result[2])
        self.assertEqual(result[1], b'')

    def test_owner_task_deadline_is_opt_in_and_bounds_transport_and_activation(self):
        deadline = 105_000_000_000
        completed = subprocess.CompletedProcess([], 0, b'{}', b'')
        with (patch.object(b.time, 'monotonic_ns', return_value=100_000_000_000) as now,
              patch.object(b.subprocess, 'run', return_value=completed) as run):
            self.assertEqual(b.owner_unit(['true'], [], timeout=8, kind='task'), (0, b'{}', b''))
            ordinary = run.call_args
            self.assertEqual(ordinary.kwargs['timeout'], 8 + b.OWNER_UNIT_COLLECTION_SECONDS)
            self.assertIn('--property=RuntimeMaxSec=38', ordinary.args[0])
            self.assertFalse(any(arg.startswith('--property=ExecCondition=') for arg in ordinary.args[0]))

            self.assertEqual(b.owner_unit(['true'], [], timeout=8, kind='task', task_deadline_ns=deadline),
                             (0, b'{}', b''))
            bounded = run.call_args
            self.assertEqual(bounded.kwargs['timeout'], 5)
            self.assertIn('--property=RuntimeMaxSec=5.000000', bounded.args[0])
            self.assertIn('--property=TimeoutStartSec=5.000000', bounded.args[0])
            condition = next(arg for arg in bounded.args[0] if arg.startswith('--property=ExecCondition='))
            self.assertTrue(condition.endswith(str(deadline)))

            def late_reply(*_args, **_kwargs):
                now.return_value = deadline
                return completed

            run.side_effect = late_reply
            with self.assertRaises(subprocess.TimeoutExpired):
                b.owner_unit(['true'], [], timeout=8, kind='task', task_deadline_ns=deadline)
            run.reset_mock()
            with self.assertRaises(subprocess.TimeoutExpired):
                b.owner_unit(['true'], [], timeout=8, kind='task', task_deadline_ns=deadline)
            run.assert_not_called()

    def test_owner_task_deadline_sets_cgroup_sigkill_without_supervisor_or_extra_timer(self):
        deadline = 105_000_000_000
        completed = subprocess.CompletedProcess([], 0, b'{}', b'')
        with (patch.object(b.time, 'monotonic_ns', return_value=100_000_000_000),
              patch.object(b.subprocess, 'run', return_value=completed) as run):
            self.assertEqual(b.owner_unit(['/usr/bin/true'], [], timeout=8, kind='task'), (0, b'{}', b''))
            ordinary = run.call_args.args[0]
            self.assertNotIn('--property=KillSignal=SIGKILL', ordinary)
            self.assertFalse(any(arg.startswith('--property=ExecCondition=') for arg in ordinary))

            self.assertEqual(
                b.owner_unit(['/usr/bin/true', '--flag'], b.observe_props(), timeout=8, kind='task',
                             task_deadline_ns=deadline),
                (0, b'{}', b''))
            args = run.call_args.args[0]

            # Minimum 1 ms budget still produces a positive TimeoutStopSec (never 0, which systemd treats as infinity).
            self.assertEqual(
                b.owner_unit(['/usr/bin/true'], [], timeout=0.001, kind='task',
                             task_deadline_ns=100_001_000_000),
                (0, b'{}', b''))
            min_args = run.call_args.args[0]

        self.assertIn('--property=KillMode=control-group', args)
        self.assertIn('--property=KillSignal=SIGKILL', args)
        self.assertIn('--property=SendSIGKILL=yes', args)
        self.assertIn('--property=TimeoutStopFailureMode=kill', args)
        stop_prop = next(arg for arg in args if arg.startswith('--property=TimeoutStopSec='))
        self.assertGreater(float(stop_prop.split('=', 2)[2]), 0.0)
        min_stop = next(arg for arg in min_args if arg.startswith('--property=TimeoutStopSec='))
        self.assertGreater(float(min_stop.split('=', 2)[2]), 0.0)
        # ExecStart runs the target directly: no userspace supervisor and no extra transient timer unit.
        self.assertEqual(args[args.index('--') + 1:], ['/usr/bin/true', '--flag'])
        self.assertFalse(any('deadline' in arg for arg in args))
        self.assertFalse(any(arg.startswith(('--property=ExecStartPre=', '--property=ExecStopPost='))
                             for arg in min_args))

    def test_late_task_completion_after_timeout_is_never_trusted_and_callers_reconcile(self):
        import om_admin_exec as ex
        import om_admin_store as st
        import om_orca_maintenance as om

        # 1. Broker layer: delayed timer processing lets a task finish rc=0 past deadline; never trusted.
        deadline = 105_000_000_000
        clock = [100_000_000_000]

        def late_complete(*_a, **_kw):
            clock[0] = deadline + 750_000_000
            return subprocess.CompletedProcess([], 0, b'{"ok":true}', b'')

        with (patch.object(b.time, 'monotonic_ns', side_effect=lambda: clock[0]),
              patch.object(b.subprocess, 'run', side_effect=late_complete)):
            with self.assertRaises(subprocess.TimeoutExpired):
                b.owner_unit(['/usr/bin/true'], [], timeout=8, kind='task', task_deadline_ns=deadline)

        # 2. Caller reconciliation: when a timed-out Pod drain actually lands late, _acquire_maint_pod_hold
        # reconciles via _pod_holds() readback, retains the durable intent receipt, and marks uncertain.
        for landed_late in (True, False):
            with self.subTest(landed_late=landed_late):
                root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
                home = root / 'home'
                (home / '.config/pod').mkdir(parents=True, mode=0o700)
                (root / 'store').mkdir()
                store = st.Store(root / 'store')
                now_wall = 1_700_000_000.0
                mono = [100_000_000_000]
                drained_state = {}

                def fake_systemd_run(argv, **_kw):
                    unit = next(a.removeprefix('--unit=') for a in argv if a.startswith('--unit='))
                    if '--drain' in argv:
                        # Simulate delayed timer kill: write lands late after task_deadline_ns, then exits 0.
                        if landed_late:
                            for agent in om.POD_DRAIN_AGENTS:
                                drained_state[agent] = {
                                    'agent': agent,
                                    'owner': om.POD_MAINT_OWNER,
                                    'reason': 'Orca drain op-late',
                                    'until': '2099-01-01T00:00:00Z',
                                }
                        mono[0] += 20_000_000_000
                        return subprocess.CompletedProcess(argv, 0, b'ok\n', b'')
                    payload = json.dumps({
                        'schema': 'pod-models/v1',
                        'status': {
                            'preferences': {
                                'status': 'ok',
                                'paused_agents': [],
                                'paused_meta': {},
                                'soft_drained_agents': list(drained_state),
                                'soft_drained_meta': drained_state,
                            },
                        },
                    }).encode()
                    return subprocess.CompletedProcess(
                        argv, 0, payload, ('\nom-read-complete:' + unit + ':0\n').encode())

                with (patch.object(c, 'HOME', home),
                      patch.object(b, 'HOME', home),
                      patch.object(om.os, 'geteuid', return_value=0),
                      patch.object(b.time, 'monotonic_ns', side_effect=lambda: mono[0]),
                      patch.object(om.time, 'monotonic_ns', side_effect=lambda: mono[0]),
                      patch.object(b.subprocess, 'run', side_effect=fake_systemd_run)):
                    with self.assertRaises(ex.StepError) as raised:
                        om._acquire_maint_pod_hold(store, 'op-late', 600, now=now_wall)

                receipt = om._maint_pod_hold_path(store)
                self.assertIn('TimeoutExpired', str(raised.exception))
                if landed_late:
                    self.assertTrue(receipt.exists())
                    self.assertFalse(raised.exception.definite)
                    self.assertEqual(raised.exception.data, {'pod_hold_uncertain': True})
                else:
                    self.assertFalse(receipt.exists())
                    self.assertTrue(raised.exception.definite)
                    self.assertIsNone(raised.exception.data)

    def test_task_timeout_stops_unit_before_readback_and_preserves_receipt_on_cleanup_unknown(self):
        import om_admin_exec as ex
        import om_admin_store as st
        import om_orca_maintenance as om

        # 1. owner_unit stops the timed-out task unit synchronously, or raises TaskCleanupUnknown.
        deadline = 105_000_000_000
        seen_stops = []

        def timeout_then_stop(argv, **_kw):
            if argv[0] == 'systemd-run':
                raise subprocess.TimeoutExpired(argv, 5)
            seen_stops.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, b'', b'')

        with (patch.object(b.time, 'monotonic_ns', return_value=100_000_000_000),
              patch.object(b.subprocess, 'run', side_effect=timeout_then_stop)):
            with self.assertRaises(subprocess.TimeoutExpired):
                b.owner_unit(['/usr/bin/true'], [], timeout=8, kind='task', task_deadline_ns=deadline)
        self.assertEqual(len(seen_stops), 1)
        self.assertEqual(seen_stops[0][:4], ['/usr/bin/systemctl', 'stop', '--', seen_stops[0][3]])
        self.assertTrue(seen_stops[0][3].startswith('om-hermes-task-') and seen_stops[0][3].endswith('.service'))

        def timeout_and_stop_fails(argv, **_kw):
            if argv[0] == 'systemd-run':
                raise subprocess.TimeoutExpired(argv, 5)
            return subprocess.CompletedProcess(argv, 1, b'', b'stop failed')

        with (patch.object(b.time, 'monotonic_ns', return_value=100_000_000_000),
              patch.object(b.subprocess, 'run', side_effect=timeout_and_stop_fails)):
            with self.assertRaises(b.TaskCleanupUnknown):
                b.owner_unit(['/usr/bin/true'], [], timeout=8, kind='task', task_deadline_ns=deadline)

        # 2. _acquire_maint_pod_hold stops the timed-out unit BEFORE _pod_holds() readback, and if
        # termination cannot be confirmed (TaskCleanupUnknown) it preserves the intent receipt even
        # when the still-running drain has not landed yet.
        for stop_rc in (0, 1):
            with self.subTest(stop_rc=stop_rc):
                root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
                home = root / 'home'
                (home / '.config/pod').mkdir(parents=True, mode=0o700)
                (root / 'store').mkdir()
                store = st.Store(root / 'store')
                events = []

                def fake_run(argv, **_kw):
                    if argv[0] == '/usr/bin/systemctl' and argv[1] == 'stop':
                        events.append('stop_task')
                        return subprocess.CompletedProcess(argv, stop_rc, b'', b'')
                    unit = next(a.removeprefix('--unit=') for a in argv if a.startswith('--unit='))
                    if '--drain' in argv:
                        events.append('drain_timeout')
                        raise subprocess.TimeoutExpired(argv, 15)
                    events.append('readback')
                    payload = json.dumps({
                        'schema': 'pod-models/v1',
                        'status': {
                            'preferences': {
                                'status': 'ok',
                                'paused_agents': [],
                                'paused_meta': {},
                                'soft_drained_agents': [],
                                'soft_drained_meta': {},
                            },
                        },
                    }).encode()
                    return subprocess.CompletedProcess(
                        argv, 0, payload, ('\nom-read-complete:' + unit + ':0\n').encode())

                with (patch.object(c, 'HOME', home),
                      patch.object(b, 'HOME', home),
                      patch.object(om.os, 'geteuid', return_value=0),
                      patch.object(b.subprocess, 'run', side_effect=fake_run)):
                    with self.assertRaises(ex.StepError) as raised:
                        om._acquire_maint_pod_hold(store, 'op-race', 600, now=1_700_000_000.0)

                receipt = om._maint_pod_hold_path(store)
                if stop_rc == 0:
                    self.assertEqual(events, ['readback', 'drain_timeout', 'stop_task', 'readback'])
                    self.assertFalse(receipt.exists())
                    self.assertTrue(raised.exception.definite)
                else:
                    self.assertEqual(events, ['readback', 'drain_timeout', 'stop_task'])
                    self.assertTrue(receipt.exists())
                    saved = json.loads(receipt.read_text())
                    self.assertEqual(saved['state'], 'task_cleanup_unknown')
                    self.assertTrue(saved['unit'].startswith('om-hermes-task-'))
                    self.assertFalse(raised.exception.definite)
                    self.assertEqual(raised.exception.data,
                                     {'pod_hold_uncertain': True, 'task_cleanup_unknown': True})
                    self.assertIn('task_cleanup_unknown', str(raised.exception))

                    # _release_maint_pod_hold_locked refuses to unlink while stop still fails,
                    # then cleans up (unpausing any late-landed hold) only after stop succeeds.
                    release_events = []
                    late_drained = {
                        agent: {
                            'agent': agent,
                            'owner': om.POD_MAINT_OWNER,
                            'reason': 'Orca drain op-race',
                            'until': '2099-01-01T00:00:00Z',
                        }
                        for agent in om.POD_DRAIN_AGENTS
                    }
                    stop_now = [1]

                    def release_run(argv, **_kw):
                        if argv[0] == '/usr/bin/systemctl' and argv[1] == 'stop':
                            release_events.append(('stop', argv[3], stop_now[0]))
                            return subprocess.CompletedProcess(argv, stop_now[0], b'', b'')
                        unit = next(a.removeprefix('--unit=') for a in argv if a.startswith('--unit='))
                        if '--unpause' in argv:
                            release_events.append('unpause')
                            late_drained.clear()
                            return subprocess.CompletedProcess(argv, 0, b'ok\n', b'')
                        release_events.append('readback')
                        payload = json.dumps({
                            'schema': 'pod-models/v1',
                            'status': {
                                'preferences': {
                                    'status': 'ok',
                                    'paused_agents': [],
                                    'paused_meta': {},
                                    'soft_drained_agents': list(late_drained),
                                    'soft_drained_meta': late_drained,
                                },
                            },
                        }).encode()
                        return subprocess.CompletedProcess(
                            argv, 0, payload, ('\nom-read-complete:' + unit + ':0\n').encode())

                    with (patch.object(c, 'HOME', home),
                          patch.object(b, 'HOME', home),
                          patch.object(om.os, 'geteuid', return_value=0),
                          patch.object(b.subprocess, 'run', side_effect=release_run)):
                        res_fail = om._release_maint_pod_hold_locked(store, op_id='op-race', now=1_700_000_000.0)
                        self.assertTrue(res_fail['failed'])
                        self.assertTrue(receipt.exists())
                        self.assertEqual(release_events, [('stop', saved['unit'] + '.service', 1)])

                        stop_now[0] = 0
                        res_ok = om._release_maint_pod_hold_locked(store, op_id='op-race', now=1_700_000_000.0)
                        self.assertFalse(res_ok['failed'])
                        self.assertFalse(receipt.exists())
                        self.assertEqual(release_events, [
                            ('stop', saved['unit'] + '.service', 1),
                            ('stop', saved['unit'] + '.service', 0),
                            'readback', 'unpause', 'readback',
                        ])

    def test_stop_bounded_task_recovers_missing_unit_only_past_deadline_or_new_boot(self):
        unit = 'om-hermes-task-0123456789ab'
        deadline = 105_000_000_000
        load_state = ['not-found']

        def fake_run(argv, **_kw):
            if argv[1] == 'stop':
                return subprocess.CompletedProcess(argv, 5, b'', b'Unit not loaded')
            if argv[1] == 'show':
                return subprocess.CompletedProcess(argv, 0, load_state[0] + '\n', '')
            raise AssertionError(f'unexpected argv: {argv}')

        with (patch.object(c, 'boot_id', return_value='boot-1'),
              patch.object(b.subprocess, 'run', side_effect=fake_run)):
            # 1. Before deadline on same boot: not-found still fails closed (delayed launch fence).
            with patch.object(b.time, 'monotonic_ns', return_value=deadline - 1):
                with self.assertRaises(b.TaskCleanupUnknown):
                    b.stop_bounded_task(unit, deadline_ns=deadline, boot_id='boot-1')
            # 2. Past deadline on same boot + LoadState=not-found: proven dead/never-will-run.
            with patch.object(b.time, 'monotonic_ns', return_value=deadline):
                b.stop_bounded_task(unit, deadline_ns=deadline, boot_id='boot-1')
            # 3. Past deadline on same boot + LoadState=loaded: still fails closed.
            load_state[0] = 'loaded'
            with patch.object(b.time, 'monotonic_ns', return_value=deadline + 1_000_000):
                with self.assertRaises(b.TaskCleanupUnknown):
                    b.stop_bounded_task(unit, deadline_ns=deadline, boot_id='boot-1')

        # 4. Different boot_id: pre-reboot transient unit cannot exist; recovers without systemctl.
        with (patch.object(c, 'boot_id', return_value='boot-2'),
              patch.object(b.subprocess, 'run', side_effect=AssertionError('no systemctl needed across reboot'))):
            b.stop_bounded_task(unit, deadline_ns=deadline, boot_id='boot-1')

    def test_a_bounded_read_requires_natural_matching_trailer_and_unit_teardown(self):
        for status, unit_rc, wrong, expected in [('0',0,False,0), ('7',0,False,7),
                ('expired',0,False,1), (None,0,False,1), ('0',1,False,1),
                ('0',0,True,1), ('0\nspoof',0,False,1), ('0'*1000,0,False,1)]:
            def run(args, **kwargs):
                unit = next(a.removeprefix('--unit=') for a in args if a.startswith('--unit='))
                if wrong:unit = 'om-hermes-observe-' + 'f'*12
                marker = ('\nom-read-complete:'+unit+':'+status+'\n').encode() if status is not None else b''
                return subprocess.CompletedProcess(args,unit_rc,b'{"verified":true}',marker)
            with self.subTest(status=status,unit_rc=unit_rc,wrong=wrong), patch('subprocess.run',side_effect=run):
                rc, raw, _ = b.owner_unit(['true'],b.observe_props(),timeout=1.3,bounded_read=True)
                self.assertEqual(rc,expected)
                if expected and status != '7':self.assertEqual(raw,b'')

    def test_a_bounded_read_timeout_and_unknown_stop_never_supply_facts(self):
        with patch('subprocess.run',side_effect=subprocess.TimeoutExpired('synthetic',1)), \
             patch.object(b,'stop_bounded_read',side_effect=b.ReadCleanupUnknown('om-hermes-observe-'+'a'*12)), \
             self.assertRaises(b.ReadCleanupUnknown):
            b.owner_unit(['true'],b.observe_props(),timeout=1.3,bounded_read=True)

    def test_lingering_request_marker_cannot_satisfy_next_unique_unit(self):
        units = []
        def run(args, **kwargs):
            current = next(a.removeprefix('--unit=') for a in args if a.startswith('--unit='))
            units.append(current)
            if len(units) == 1:
                raise subprocess.TimeoutExpired(args, kwargs['timeout'])
            return subprocess.CompletedProcess(args, 0, b'{"verified":true}',
                                               ('\nom-read-complete:' + units[0] + ':0\n').encode())
        with patch.object(subprocess, 'run', side_effect=run), \
             patch.object(b.time, 'monotonic', return_value=100), patch.object(b, 'stop_bounded_read'):
            with self.assertRaises(subprocess.TimeoutExpired):
                b.owner_unit(['true'], b.observe_props(), timeout=1.3, bounded_read=True)
            rc, raw, _ = b.owner_unit(['true'], b.observe_props(), timeout=1.3, bounded_read=True)
        self.assertNotEqual(units[0], units[1])
        self.assertNotEqual(rc, 0)
        self.assertEqual(raw, b'')

    def test_incomplete_timeout_or_descendant_teardown_failure_never_returns_usable_json(self):
        envelope = b'{"ok":true,"result":{"repos":[]}}'
        # Last case: the parent read finished, but the manager reports failed descendant/PTY teardown.
        for marker_status, unit_status in [(None, 1), ('expired', 0), ('-9', 0), ('0', 1)]:
            def run(args, **kwargs):
                unit = next(a.removeprefix('--unit=') for a in args if a.startswith('--unit='))
                marker = ('\nom-read-complete:' + unit + ':' + marker_status + '\n').encode() if marker_status else b''
                return subprocess.CompletedProcess(args, unit_status, envelope, marker)
            with self.subTest(marker_status=marker_status, unit_status=unit_status), patch('subprocess.run', side_effect=run):
                rc, output, err = b.owner_unit(['orca-ide', 'repo', 'list', '--json'], b.observe_props(),
                                              timeout=1, bounded_read=True)
                self.assertNotEqual(rc, 0)
                self.assertEqual(output, b'')
                self.assertIn(b'bounded observation', err)

    def test_standing_role_read_reports_timed_out_or_killed_observer_as_observe_timeout_with_elapsed(self):
        import om_roles_thin as roles

        record = {'role': 'lead', 'project': 'os'}
        with (patch.object(roles, 'settled_standing_role', return_value=True),
              patch.object(b, '_standing_user_manager', return_value=None),
              patch.object(b, '_standing_ssh_sessions', return_value={})):
            # Through real owner_unit trailer handling: expired, signal-killed, and 124 exit all report observe_timeout.
            for status, unit_rc in (('expired', 0), ('-9', 0), (None, 124)):
                def run(args, **kwargs):
                    unit = next(a.removeprefix('--unit=') for a in args if a.startswith('--unit='))
                    marker = ('\nom-read-complete:' + unit + ':' + status + '\n').encode() if status is not None else b''
                    return subprocess.CompletedProcess(args, unit_rc, b'', marker)

                with self.subTest(status=status, unit_rc=unit_rc), patch('subprocess.run', side_effect=run):
                    with self.assertRaises(b.Refusal) as caught:
                        b.standing_role_read(record, timeout=5)
                    self.assertEqual(caught.exception.code, 'observe_timeout')
                    self.assertRegex(str(caught.exception), r'timed out after \d+\.\d{2}s\.')

            # Direct killed/timeout return codes from _role_provider_observation also map to observe_timeout.
            for rc in (124, 137, 143, -9):
                with self.subTest(rc=rc), patch.object(b, '_role_provider_observation', return_value=(rc, b'', b'')):
                    with self.assertRaises(b.Refusal) as caught:
                        b.standing_role_read(record, timeout=5)
                    self.assertEqual(caught.exception.code, 'observe_timeout')
                    self.assertRegex(str(caught.exception), r'timed out after \d+\.\d{2}s\.')

            # Longer retry budget (up to STANDING_ROLE_READ_MAX_SECONDS) is accepted; above max is rejected.
            proof = {'process': {'pid': 600, 'start_ticks': '62'}, 'pane_key': 'tab:leaf'}
            with patch.object(b, '_role_provider_observation', return_value=(0, json.dumps(proof).encode(), b'')) as obs:
                self.assertEqual(b.standing_role_read(record, timeout=20), proof)
                payload = json.loads(obs.call_args.args[1])
                self.assertGreater(payload['scan_seconds'], 15)
                self.assertLessEqual(payload['scan_seconds'], 20)
                self.assertIn('scan_deadline', payload)
            with self.assertRaises(ValueError):
                b.standing_role_read(record, timeout=b.STANDING_ROLE_READ_MAX_SECONDS + 1)

            # a1.1: delayed markerless rc=1 startup refusal (e.g. Access denied at 2.25s in 5s budget) is NOT a timeout.
            clock = [100.0]

            def delayed_access_denied(args, **kwargs):
                clock[0] = 102.25
                return subprocess.CompletedProcess(args, 1, b'', b'Failed to start transient service unit: Access denied\n')

            with (patch.object(b.time, 'monotonic', side_effect=lambda: clock[0]),
                  patch('subprocess.run', side_effect=delayed_access_denied)):
                with self.assertRaises(b.Refusal) as caught:
                    b.standing_role_read(record, timeout=5)
            self.assertEqual(caught.exception.code, 'standing_role_unverified')

            # a1.2 / a2.1 / a3.1 / a3.2 / a4.1 / a4.2 / a4.3 / a7.1: standing-role reads omit --quiet so systemd-run
            # emits the right-aligned vertical Result table (v262.2 format), while ordinary bounded reads retain --quiet
            # and their marker-only response contract. Both banner-before-marker and banner-after-marker orderings
            # succeed and exclude the launch banner from returned child stderr; padded cleanup timeout and markerless
            # startup timeout report observe_timeout; non-timeout teardown failure stays standing_role_unverified.
            def ordinary_quiet_read(args, **kwargs):
                self.assertIn('--quiet', args)
                unit = next(a.removeprefix('--unit=') for a in args if a.startswith('--unit='))
                return subprocess.CompletedProcess(
                    args, 0, b'{"ok":false,"error":{"code":"selector_not_found"}}',
                    f'\nom-read-complete:{unit}:3\n'.encode(),
                )

            with patch('subprocess.run', side_effect=ordinary_quiet_read):
                rc, out, err = b.owner_unit(['true'], b.observe_props(), timeout=5, bounded_read=True)
                self.assertEqual((rc, out, err), (3, b'{"ok":false,"error":{"code":"selector_not_found"}}', b''))

            padded_success = (
                '           Finished with result: success\n'
                'Main processes terminated with: code=exited, status=0/SUCCESS\n'
                '               Service runtime: 12ms\n'
                '             CPU time consumed: 10ms\n'
                '                   Memory peak: 4.2M (swap: 0B)\n'
            )
            for banner_after in (False, True):
                def normal_with_systemd_summary(args, **kwargs):
                    self.assertNotIn('--quiet', args)
                    self.assertFalse(any(a.startswith('--property=ExecStopPost=') and 'om-read-result' in a for a in args))
                    unit = next(a.removeprefix('--unit=') for a in args if a.startswith('--unit='))
                    banner = f'Running as unit: {unit}.service; invocation ID: 0123456789abcdef0123456789abcdef\n'
                    if banner_after:
                        stderr = (f'child warning\n\nom-read-complete:{unit}:0\n' + banner + padded_success).encode()
                    else:
                        stderr = (banner + f'child warning\n\nom-read-complete:{unit}:0\n' + padded_success).encode()
                    return subprocess.CompletedProcess(args, 0, json.dumps(proof).encode(), stderr)

                with self.subTest(banner_after=banner_after), patch('subprocess.run', side_effect=normal_with_systemd_summary):
                    rc, out, err = b.owner_unit(['true'], b.observe_props(), timeout=5, bounded_read=True,
                                                require_result_summary=True)
                    self.assertEqual((rc, json.loads(out), err), (0, proof, b'child warning\n'))
                    self.assertNotIn(b'Running as unit:', err)
                    self.assertEqual(b.standing_role_read(record, timeout=5), proof)

            # a5.1 / a5.2 / a6.1 / a6.2 / a6.3: malformed banner before or after marker, missing/banner-only table,
            # embedded banner inside table, unknown summary label, and duplicate/conflicting result rows are refused.
            for label, make_stderr in (
                ('malformed_banner_before', lambda u: f'Running as unit: {u}.service; bad\n\nom-read-complete:{u}:0\n' + padded_success),
                ('malformed_banner_after', lambda u: f'\nom-read-complete:{u}:0\nRunning as unit: {u}.service; bad\n' + padded_success),
                ('missing_table', lambda u: f'\nom-read-complete:{u}:0\n'),
                ('banner_only_table', lambda u: f'\nom-read-complete:{u}:0\nRunning as unit: {u}.service\n'),
                ('embedded_banner', lambda u: f'\nom-read-complete:{u}:0\n           Finished with result: success\nRunning as unit: {u}.service\n               Service runtime: 12ms\n'),
                ('unknown_label', lambda u: f'\nom-read-complete:{u}:0\n' + padded_success + '                Unexpected row: spoof\n'),
                ('conflicting_result', lambda u: f'\nom-read-complete:{u}:0\n' + padded_success + '           Finished with result: timeout\n'),
                ('duplicate_result', lambda u: f'\nom-read-complete:{u}:0\n' + padded_success + '           Finished with result: success\n'),
            ):
                def bad_trailer(args, **kwargs):
                    unit = next(a.removeprefix('--unit=') for a in args if a.startswith('--unit='))
                    return subprocess.CompletedProcess(args, 0, json.dumps(proof).encode(), make_stderr(unit).encode())

                with self.subTest(bad_trailer=label), patch('subprocess.run', side_effect=bad_trailer):
                    rc, out, err = b.owner_unit(['true'], b.observe_props(), timeout=5, bounded_read=True,
                                                require_result_summary=True)
                    self.assertEqual((rc, out), (1, b''))
                    self.assertIn(b'did not complete its command and unit', err)

            padded_timeout = (
                '           Finished with result: timeout\n'
                'Main processes terminated with: code=exited, status=0/SUCCESS\n'
                '               Service runtime: 2.25s\n'
            )
            padded_exit_code = (
                '           Finished with result: exit-code\n'
                'Main processes terminated with: code=exited, status=1/FAILURE\n'
            )
            for with_marker, pid1_err, expected_code in (
                (True, padded_timeout.encode(), 'observe_timeout'),
                (False, padded_timeout.encode(), 'observe_timeout'),
                (False, b'Job failed because a timeout was exceeded.\n', 'observe_timeout'),
                (True, padded_exit_code.encode(), 'standing_role_unverified'),
            ):
                clock[0] = 100.0

                def pid1_post_read_result(args, **kwargs):
                    clock[0] = 102.25
                    self.assertNotIn('--quiet', args)
                    unit = next(a.removeprefix('--unit=') for a in args if a.startswith('--unit='))
                    prefix = (
                        f'Running as unit: {unit}.service\n'
                        + (f'\nom-read-complete:{unit}:0\n' if with_marker else '')
                    ).encode()
                    return subprocess.CompletedProcess(args, 1, json.dumps(proof).encode(), prefix + pid1_err)

                with (self.subTest(with_marker=with_marker, pid1_err=pid1_err),
                      patch.object(b.time, 'monotonic', side_effect=lambda: clock[0]),
                      patch('subprocess.run', side_effect=pid1_post_read_result)):
                    with self.assertRaises(b.Refusal) as caught:
                        b.standing_role_read(record, timeout=5)
                self.assertEqual(caught.exception.code, expected_code)

            # a2.2: absolute deadline prevents launching owner_unit past cutoff even if clock advances before launch.
            ticks = iter([100.0, 100.0, 106.0, 106.0])
            with (patch.object(b.time, 'monotonic', side_effect=lambda: next(ticks, 106.0)),
                  patch('subprocess.run', side_effect=AssertionError('must not launch past deadline'))):
                with self.assertRaises(subprocess.TimeoutExpired):
                    b.standing_role_read(record, timeout=5, deadline=105.0)

    def test_normal_read_completion_retains_coded_selector_refusal(self):
        envelope = b'{"ok":false,"error":{"code":"selector_not_found","message":"discovery pending"}}'
        def run(args, **kwargs):
            unit = next(a.removeprefix('--unit=') for a in args if a.startswith('--unit='))
            return subprocess.CompletedProcess(args, 0, envelope, ('\nom-read-complete:' + unit + ':3\n').encode())
        import om_admin_fam_pod as pod
        with patch('subprocess.run', side_effect=run):
            reply = pod.Native('pod').orca('terminal', 'list', '--worktree', 'path:/w', bounded_read=True)
        self.assertEqual(reply['code'], 'selector_not_found')
        self.assertFalse(reply['outage'])

    def test_missing_launcher_status_127_is_preserved_through_guard_and_runner(self):
        import om_admin_fam_pod as pod
        actual_run = subprocess.run
        with tempfile.TemporaryDirectory() as folder, patch.object(b, 'HOME', pathlib.Path(folder)):
            def unit(args, **kw):
                # Execute only the owner-side guard locally; systemd and confinement remain mocked.
                return actual_run(args[args.index('--') + 1:], capture_output=True, timeout=30)
            # A budget a loaded runner meets (R132-02): one second left the read a third of it.
            with patch('subprocess.run', side_effect=unit):
                report = pod.Native('pod').pod_status('run_test', folder, timeout=10, bounded_read=True)
        self.assertEqual(report['blocker'], 'pod_executable_missing')

    def test_queued_caller_timeout_stops_only_its_observation_with_reserved_budget(self):
        calls = []
        def run(args, **kw):
            calls.append((args, kw))
            if args[0] == 'systemd-run':
                raise subprocess.TimeoutExpired(args, kw['timeout'])
            return subprocess.CompletedProcess(args, 0, b'', b'')
        with patch('subprocess.run', side_effect=run), \
                patch.object(b.time, 'monotonic', side_effect=[0, 0, 9]), self.assertRaises(subprocess.TimeoutExpired):
            b.owner_unit(['true'], b.observe_props(), timeout=10, bounded_read=True)
        unit = next(a.removeprefix('--unit=') for a in calls[0][0] if a.startswith('--unit='))
        self.assertEqual(calls[0][1]['timeout'], 9)
        self.assertEqual(calls[1][0], ['/usr/bin/systemctl', 'stop', '--', unit + '.service'])
        self.assertEqual(calls[1][1]['timeout'], 1)
        self.assertEqual(calls[1][1]['stdin'], subprocess.DEVNULL)

    def test_unconfirmed_queued_cancellation_is_a_named_unknown_not_an_absence_guarantee(self):
        for result in (subprocess.CompletedProcess([], 1, b'', b'not found'),
                       subprocess.TimeoutExpired('stop', 1), OSError('bus unavailable')):
            with self.subTest(result=type(result).__name__), \
                    patch('subprocess.run', side_effect=[subprocess.TimeoutExpired('read', 9), result]), \
                    patch.object(b.time, 'monotonic', side_effect=[0, 0, 9]), self.assertRaises(b.ReadCleanupUnknown) as error:
                b.owner_unit(['true'], b.observe_props(), timeout=10, bounded_read=True)
            self.assertTrue(error.exception.unit.startswith('om-hermes-observe-'))
        with patch('subprocess.run') as sp, self.assertRaises(b.ReadCleanupUnknown):
            b.stop_bounded_read('orca-serve', 1)
        sp.assert_not_called()

    def test_caller_time_includes_preparation_and_timeout_diagnostic_does_not_expose_environment(self):
        with patch('subprocess.run') as sp, patch.object(b.time, 'monotonic', side_effect=[0, 1]), \
                self.assertRaises(subprocess.TimeoutExpired) as error:
            b.owner_unit(['true'], b.observe_props(), {'TOKEN': 'do not expose'}, timeout=1, bounded_read=True)
        sp.assert_not_called()
        self.assertTrue(error.exception.cmd.startswith('om-hermes-observe-'))
        self.assertNotIn('TOKEN', str(error.exception))
        with patch('subprocess.run', side_effect=[subprocess.TimeoutExpired('secret argv', 1), subprocess.CompletedProcess([], 0, b'', b'')]), \
                self.assertRaises(subprocess.TimeoutExpired) as error:
            b.owner_unit(['true'], b.observe_props(), timeout=1, bounded_read=True)
        self.assertNotIn('secret argv', str(error.exception))

    """Phase 8: every observation reached Hermes as attention with an empty result."""

    def observe(self, action, runner, req=None):
        with patch.object(b, 'observe_props', return_value=[]):
            return b.observe(action, req or {}, runner)

    def test_explicit_launcher_missing_is_distinct_from_native_absence(self):
        # Real local shell, disposable HOME; no systemd service or native Pod is started.
        import om_admin_fam_pod as pod
        with tempfile.TemporaryDirectory() as folder, patch.object(b, 'HOME', pathlib.Path(folder)):
            def runner(argv, props, env=None, **kw):
                self.assertEqual(env['PATH'], b.ROOT_PATH)
                child = subprocess.run(argv, env=env, cwd=kw['cwd'], capture_output=True, timeout=5)
                return child.returncode, child.stdout, child.stderr
            report = pod.Native('pod', runner).pod_status('run_test', folder)
            self.assertEqual(report['blocker'], 'pod_executable_missing')

    def test_late_broker_reply_is_not_a_success_and_unit_phases_share_budget(self):
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, b'{}', b'')) as sp, \
                patch.object(b.time, 'monotonic', side_effect=[0, 0, 10]), self.assertRaises(subprocess.TimeoutExpired):
            b.owner_unit(['true'], b.observe_props(), timeout=10, bounded_read=True)
        args = sp.call_args.args[0]
        budgets = [float(next(a.split('=', 2)[2] for a in args if a.startswith('--property=' + key + '=')))
                   for key in ('TimeoutStartSec', 'RuntimeMaxSec', 'TimeoutStopSec')]
        self.assertLessEqual(sum(budgets), 10)

    def test_exit_0_with_valid_json_is_ok_with_the_structured_report(self):
        r = self.observe('observe.orca', unit(0, json.dumps({'service': {'ActiveState': 'active'}, 'errors': [],
                                                             'inspected': True}).encode()))
        self.assertEqual(r['status'], 'ok')
        self.assertEqual(r['result']['service']['ActiveState'], 'active')
        for key in ('source', 'observed_at', 'scope', 'freshness', 'status', 'result', 'limitations'):
            self.assertIn(key, r)
        self.assertEqual((r['source'], r['freshness']), ('omctl host orca status --json', 'live'))

    def test_exit_1_with_valid_json_is_attention(self):
        report = {'schema_version': 1, 'command': 'update status', 'status': 'warn', 'exit_code': 1,
                  'data': {'release': {'installed': '2.23.1'}}}
        r = self.observe('observe.update_status', unit(1, json.dumps(report).encode()))
        self.assertEqual(r['status'], 'attention')
        self.assertEqual(r['result']['data']['release']['installed'], '2.23.1')

    def test_exit_2_with_a_full_report_is_fail_and_keeps_the_report(self):
        # host check and net status exit 2 when a row FAILs; that is a finding, not a missing check.
        report = {'passed': False, 'checks': [{'level': 'FAIL', 'check': 'failed-units', 'detail': 'x.service'}]}
        r = self.observe('observe.host_check', unit(2, json.dumps(report).encode()))
        self.assertEqual(r['status'], 'fail')
        self.assertEqual(r['result']['checks'][0]['check'], 'failed-units')

    def test_a_unit_that_never_started_is_unavailable_not_attention(self):
        # The live failure: the broker could not reach the bus, systemd-run exited 1 with no output.
        runner = lambda argv, props, env=None, **kw: (1, b'', b'Failed to connect to system scope bus via local transport: '
                                            b'No such file or directory\n')
        for action in ('observe.orca', 'observe.update_status', 'observe.projects', 'observe.host_check', 'observe.net'):
            with self.subTest(action):
                r = self.observe(action, runner)
                self.assertEqual(r['status'], 'unavailable')
                self.assertIsNone(r['result'])
                self.assertIn('did not run the command', r['limitations'][0])
                self.assertIn('Failed to connect to system scope bus', r['limitations'][0])

    def test_json_that_is_malformed_empty_or_not_a_report_is_unavailable(self):
        for out in (b'', b'{"service": {"Active', b'"active"', b'null', b'Orca is running\n'):
            with self.subTest(out):
                r = self.observe('observe.orca', unit(0, out, b'Traceback\ntoken=abc123\n'))
                self.assertEqual((r['status'], r['result']), ('unavailable', None))
                self.assertIn('without the JSON it promises', r['limitations'][0])
                self.assertNotIn('abc123', r['limitations'][0])

    def test_an_error_exit_without_a_report_is_unavailable(self):
        for child in (2, 3, 127, 130):
            with self.subTest(child):
                r = self.observe('observe.net', unit(child, b'', b'error: --json is not supported\n'))
                self.assertEqual((r['status'], r['result']), ('unavailable', None))
                self.assertIn('exited ' + str(child), r['limitations'][0])

    def test_a_report_whose_own_exit_code_disagrees_is_unavailable(self):
        report = {'schema_version': 1, 'command': 'status', 'status': 'ok', 'exit_code': 0, 'data': {}}
        r = self.observe('observe.net', unit(2, json.dumps(report).encode()))
        self.assertEqual(r['status'], 'unavailable')

    def test_only_the_trailers_own_exit_codes_are_statuses(self):
        good = json.dumps({'service': {}, 'errors': [], 'inspected': True}).encode()
        # systemd-run's own codes: 0 for a clean-signal death (review 2 m1, review 3), 1 for a unit
        # that never started or timed out, 255 for any other signal. None of them is a status.
        for rc in (0, 1, 2, 99, 104, 255):
            with self.subTest(rc):
                r = self.observe('observe.orca', lambda *a, rc=rc, **k: (rc, good, b'x'))
                self.assertEqual((r['status'], r['result']), ('unavailable', None))
                self.assertIn('systemd-run exit ' + str(rc), r['limitations'][0])
        for rc, status in ((100, 'ok'), (102, 'fail')):
            self.assertEqual(self.observe('observe.orca', lambda *a, rc=rc, **k: (rc, good, b''))['status'], status)
        r = self.observe('observe.orca', lambda *a, **k: (103, b'', b'sh: omctl: not found\nom-observe: exited 127'))
        self.assertIn('failed: sh: omctl: not found\nom-observe: exited 127', r['limitations'][0])

    def test_the_real_trailer_exits_100_plus_the_commands_own_status(self):
        # Review m4: the shell text itself, run by /bin/sh; the status travels as the exit code.
        # Review 4: statuses above 2 wrapped modulo 256 (156 -> 0, 157 -> 1) and read as systemd-run's.
        cases = [(['sh', '-c', 'echo out; echo err >&2; exit 2'], 102, b'out\n', b''),
                 (['sh', '-c', 'cat; exit 1'], 101, b'', b''),            # the command's stdin is /dev/null
                 (['true'], 100, b'', b''), (['om-observe-no-such-command'], 103, b'', b'exited 127'),
                 (['sh', '-c', 'exit 156'], 103, b'', b'exited 156'), (['sh', '-c', 'exit 255'], 103, b'', b'exited 255'),
                 (['sh', '-c', 'kill -TERM $$'], 103, b'', b'exited 143')]
        for argv, want, out, err in cases:
            with self.subTest(argv):
                p = subprocess.run(['/bin/sh', '-c', b.TRAILER, 'om-observe', *argv], capture_output=True,
                                   input=b'from the broker\n', env={'PATH': b.ROOT_PATH}, timeout=30)
                self.assertEqual((p.returncode, p.stdout), (want, out))
                self.assertIn(err, p.stderr)
        # A word from the request is an argument, never shell text.
        p = subprocess.run(['/bin/sh', '-c', b.TRAILER, 'om-observe', 'echo', '$(id); x'], capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=30)
        self.assertEqual((p.returncode, p.stdout), (100, b'$(id); x\n'))

    def test_the_guard_runs_the_command_only_when_polkit_refuses(self):
        # Run the shell guard with a stub for the isolated CE polkit helper. Its exit 0
        # means the shared check proved pkcheck 1/2; errors and authorization never pass.
        with tempfile.TemporaryDirectory() as d:
            for answer, runs in ((0, True), (1, False), (2, False), (3, False), (126, False), (127, False), (None, False)):
                with self.subTest(answer):
                    stub, seen = pathlib.Path(d) / ('pkcheck-' + str(answer)), pathlib.Path(d) / ('seen-' + str(answer))
                    if answer is not None:
                        stub.write_text('#!/bin/sh\necho "$PPID $*" > ' + str(seen) + '\nexit ' + str(answer) + '\n')
                        stub.chmod(0o755)
                    guard = b.BUS_GUARD.replace('/usr/bin/python3 -I ' + str(b.INSTALLED / 'bin/om-hermes-probe')
                                               + ' observe-guard', str(stub))
                    self.assertNotEqual(guard, b.BUS_GUARD)
                    p = subprocess.run(['/bin/sh', '-c', guard + b.TRAILER + '; echo "shell $$" >&2', 'om-observe',
                                        'echo', 'ran'], capture_output=True, env={'PATH': b.ROOT_PATH},
                                       stdin=subprocess.DEVNULL, timeout=30)
                    self.assertEqual(p.stdout, b'ran\n' if runs else b'')
                    if not runs:
                        self.assertIn(b'nothing was run', p.stderr)
                    if answer is not None:
                        # The helper takes no caller-chosen identity or authorization arguments.
                        _, args = seen.read_text().split(' ', 1)
                        self.assertEqual(args.split(), [])

    def test_the_scripts_survive_systemds_own_expansion(self):
        # systemd rewrites $$ and ${VAR} and drops words that start with $; owner units turn that off,
        # and the scripts avoid all three anyway (the guard once asked pkcheck about "$").
        for script in (b.TRAILER, b.BUS_GUARD, b.BUS_GUARD + b.TRAILER):
            self.assertNotIn('$$', script)
            self.assertNotIn('${', script)
            self.assertFalse(script.startswith('$'))
        p = subprocess.run(['/bin/sh', '-c', 'read -r pid _ </proc/self/stat; echo "$pid"; echo $$'],
                           capture_output=True, text=True)
        mine, shells = p.stdout.split()
        self.assertEqual(mine, shells, 'the guard reads the shell\'s own pid')

    def test_orca_that_could_not_be_inspected_is_unavailable_not_attention(self):
        # Review 2, major: host orca status exits 1 exactly when it could not read the service.
        blind = {'service': {}, 'errors': [], 'inspected': False, 'detail': 'Failed to connect to bus'}
        r = self.observe('observe.orca', unit(1, json.dumps(blind).encode()))
        self.assertEqual((r['status'], r['result']), ('unavailable', None))
        self.assertIn('not inspected: Failed to connect to bus', r['limitations'][0])
        broken = {'service': {'ActiveState': 'failed'}, 'errors': ['NoNewPrivileges is off'], 'inspected': True}
        self.assertEqual(self.observe('observe.orca', unit(2, json.dumps(broken).encode()))['status'], 'fail')

    def test_the_bus_guard_runs_first_and_a_refusal_observes_nothing(self):
        seen = []
        runner = lambda argv, props, env=None, **kw: (seen.append(argv), (0, b'', b'polkit does not refuse '
                                                                  b'unit management here; nothing was run\n'))[1]
        for action, (words, _, bus) in b.OBSERVE.items():
            if words is None:       # previews and pod: their own readers, below
                continue
            with self.subTest(action):
                r = self.observe(action, runner, {'project': 'os'})
                self.assertEqual(seen[-1][2].startswith(b.BUS_GUARD), bus)
                self.assertEqual(r['status'], 'unavailable')
        self.assertIn('polkit does not refuse', self.observe('observe.orca', runner)['limitations'][0])

    def test_timeouts_and_launch_errors_are_unavailable(self):
        for exc in (subprocess.TimeoutExpired('systemd-run', 90), FileNotFoundError('systemd-run'), PermissionError()):
            with self.subTest(exc):
                r = self.observe('observe.orca', lambda *a, **k: (_ for _ in ()).throw(exc))
                self.assertEqual((r['status'], r['result']), ('unavailable', None))
                self.assertIn(type(exc).__name__, r['limitations'][0])

    def test_text_observations_need_text(self):
        self.assertEqual(self.observe('observe.tasks', unit(0, b'fix-footer\n'), {'project': 'os'})['result'],
                         'fix-footer')
        for runner in (unit(0, b'  \n'), unit(2, b'error\n')):
            self.assertEqual(self.observe('observe.tasks', runner, {'project': 'os'})['status'], 'unavailable')

    def test_previews_are_read_without_sudo_and_an_empty_registry_is_an_answer(self):
        # D2 (#62): `preview list` ran `sudo -n` under NoNewPrivileges and was always unavailable.
        never = lambda *a, **k: self.fail('previews must not start a unit')
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            with patch.object(b, 'LOCAL_PREVIEWS', root):
                r = self.observe('observe.previews', never)
                self.assertEqual((r['status'], r['result']), ('ok', {'local': [], 'count': 0}))
                (root / 'site.json').write_text(json.dumps({'id': 'site', 'project': 'example.com', 'port': 20001,
                                                            'expires_at': '2026-10-04T00:00:00+00:00', 'secret': 'x'}))
                r = self.observe('observe.previews', never)
                self.assertEqual(r['result']['count'], 1)
                self.assertNotIn('secret', r['result']['local'][0])
                (root / 'broken.json').write_text('{')
                self.assertEqual(self.observe('observe.previews', never)['status'], 'attention')
            with patch.object(b, 'LOCAL_PREVIEWS', root / 'missing'):
                r = self.observe('observe.previews', never)
                self.assertEqual((r['status'], r['result']), ('unavailable', None))

    def test_credentials_in_error_text_never_reach_hermes(self):
        secrets = [b'ghp_' + b'A' * 36, b'sk-ant-' + b'B' * 40, b'Authorization: Bearer ' + b'C' * 30,
                   b'-----BEGIN OPENSSH ' + b'PRIVATE KEY-----\nD' + b'D' * 60 + b'\n-----END OPENSSH PRIVATE KEY-----',
                   b'password=hunter2hunter2']
        err = b'\n'.join(secrets) + b'\n'
        replies = [self.observe('observe.orca', lambda *a, **k: (1, b'', err)),
                   self.observe('observe.orca', unit(2, b'', err)),
                   self.observe('observe.orca', unit(0, b'not json', err))]
        text = json.dumps(replies)
        for secret in (b'A' * 36, b'B' * 40, b'C' * 30, b'D' * 60, b'hunter2hunter2'):
            self.assertNotIn(secret.decode(), text)
        for r in replies:
            self.assertLessEqual(len(r['limitations'][0]), 400)

    def test_output_stays_within_the_reply_limit(self):
        big = json.dumps({'rows': ['x' * 1000] * (hp.REPLY_LIMIT // 1000)}).encode()
        r = self.observe('observe.evidence', unit(0, big))
        self.assertEqual((r['status'], r['result']), ('unavailable', None))
        self.assertIn('reply limit', r['limitations'][0])
        huge = b'[' + b'1,' * hp.REPLY_LIMIT + b'1]'
        self.assertEqual(self.observe('observe.evidence', unit(0, huge))['status'], 'unavailable')
        fits = json.dumps({'rows': ['x' * 1000] * 400}).encode()
        r = self.observe('observe.evidence', unit(0, fits))
        self.assertEqual(r['status'], 'ok')
        self.assertLess(len(json.dumps({'ok': True, 'action': 'observe.evidence', 'caller': 'gateway', 'result': r})),
                        hp.REPLY_LIMIT)

    def test_only_root_owned_observations_see_the_bus_and_none_gains_sudo(self):
        # Review M1: the owner's PATH starts with a directory sandboxed workers can write.
        from om_policy import invariant_props
        base = invariant_props(b.HOME)
        self.assertEqual(b.observe_props(), base)
        bus = b.observe_props(bus=True)
        self.assertEqual([(a, p) for a, p in zip(base, bus) if a != p],
                         [(f'InaccessiblePaths=-{c.HOME}/.ssh -/run/user -/run/dbus -/root',
                           f'InaccessiblePaths=-{c.HOME}/.ssh -/run/user -/root')])
        for prop in ('NoNewPrivileges=yes', 'ProtectSystem=strict', 'ProtectHome=read-only', 'PrivateTmp=yes',
                     'RestrictSUIDSGID=yes'):
            self.assertIn(prop, bus)
        seen = {}
        def runner(argv, props, env=None, **kw):
            seen[argv[4] + ' ' + argv[5] if argv[4] in ('/bin/sh', 'orca-ide') else ' '.join(argv[5:7])] = (argv, props, env, kw)
            return unit(0, b'{"status": "observed", "inspected": true}')(argv, props)
        for action in b.OBSERVE:
            b.observe(action, {'project': 'os'}, runner)
        with_bus = sorted(k for k, (_, props, _, _) in seen.items() if props == bus)
        self.assertEqual(with_bus, ['host check', 'host orca'])
        self.assertTrue(all(props in (base, bus) for _, props, _, _ in seen.values()))
        for key, (argv, props, env, kw) in seen.items():
            with self.subTest(key):
                self.assertEqual(argv[:4], ['/bin/sh', '-c', (b.BUS_GUARD if props == bus else '') + b.TRAILER, 'om-observe'])
                self.assertIn(argv[4], ('omctl', '/bin/sh', 'orca-ide'))
                self.assertFalse({'sudo', 'runuser', 'su', 'pkexec', 'systemctl'} & set(argv))
                self.assertEqual(kw.get('kind', 'observe'), 'observe')
                if argv[4] == 'omctl':
                    self.assertEqual(env['PATH'], '/usr/local/bin:/usr/bin')
                else:
                    self.assertEqual(props, base, 'owner-installed code never sees the bus')
        self.assertEqual(b.ROOT_PATH, '/usr/local/bin:/usr/bin')
        self.assertNotIn('{project}', b.TRAILER)
        # Hermes itself, its chats and its task units still never see the bus.
        for confined in (hp.service_props(), hp.hardening()):
            self.assertIn('InaccessiblePaths=-/run/user -/run/dbus -/root', confined)

    def test_hostile_reports_are_unavailable_not_errors(self):
        deep = b'[' * 100000 + b']' * 100000
        self.assertEqual(self.observe('observe.orca', unit(0, deep))['status'], 'unavailable')
        weird = {'schema_version': 1, 'command': 'status', 'exit_code': True, 'data': {}}
        r = self.observe('observe.update_status', unit(1, json.dumps(weird).encode()))
        self.assertEqual(r['status'], 'unavailable')
        weird['exit_code'] = 'x' * 5000
        r = self.observe('observe.update_status', unit(1, json.dumps(weird).encode()))
        self.assertLess(len(r['limitations'][0]), 120)

    def test_owner_units_run_as_the_owner_under_the_given_confinement(self):
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, b'', b'')) as sp:
            b.owner_unit(['/bin/sh', '-c', b.TRAILER, 'om-observe', 'omctl', 'projects', 'list', '--json'],
                         b.observe_props(), {'HOME': str(c.HOME)}, timeout=90)
        args = sp.call_args[0][0]
        # Review 4: the exit-code contract relies on exec: PID1's setup failures end as 1, not 2xx.
        self.assertIn('--service-type=exec', args)
        # Review 2: never the broker's stdin, which is the connection to Hermes.
        self.assertEqual(sp.call_args[1]['input'], b'')
        self.assertEqual(args[0], 'systemd-run')
        self.assertIn('--expand-environment=no', args[:args.index('--')])
        self.assertIn(f'--uid={c.OWNER}', args)
        self.assertIn('--property=NoNewPrivileges=yes', args)
        self.assertTrue(next(a for a in args if a.startswith('--unit=')).startswith('--unit=om-hermes-observe-'))
        self.assertFalse([a for a in args[:args.index('--')] if 'sudo' in a or a.startswith('--uid=0')])

    def test_bounded_observation_limits_unit_and_client_without_grace(self):
        for budget in (10, 1, 0.25):
            with self.subTest(budget=budget), \
                    patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, b'', b'')) as sp:
                b.owner_unit(['orca-ide', 'terminal', 'list', '--json'], b.observe_props(),
                             {'HOME': str(c.HOME)}, timeout=budget, bounded_read=True)
                args = sp.call_args[0][0]
                runtime = next(a.split('=', 2)[2] for a in args if a.startswith('--property=RuntimeMaxSec='))
                self.assertLessEqual(float(runtime), budget)
                self.assertLessEqual(sp.call_args.kwargs['timeout'], budget)
                self.assertTrue(any(a.startswith('--property=TimeoutStopSec=') for a in args))
                self.assertTrue(any(a.startswith('--property=TimeoutStartSec=') for a in args))
                self.assertFalse(any(a.startswith('--property=JobTimeoutSec=') for a in args))
                self.assertTrue(any(a.startswith('--property=ExecCondition=') for a in args))
                self.assertIn('--property=NoNewPrivileges=yes', args)
                self.assertEqual(sp.call_args.kwargs['input'], b'')
        with patch('subprocess.run') as sp, self.assertRaises(b.Refusal):
            b.owner_unit(['true'], b.observe_props(), kind='task', bounded_read=True)
        sp.assert_not_called()
        for budget in (0, -1, 0.0000001, float('inf'), float('nan')):
            with self.subTest(budget=budget), patch('subprocess.run') as sp, self.assertRaises(b.Refusal):
                b.owner_unit(['true'], b.observe_props(), timeout=budget, bounded_read=True)
            sp.assert_not_called()

    def test_pod_native_inventory_uses_the_strict_broker_path(self):
        import om_admin_fam_pod as pod
        response = json.dumps({'ok': True, 'result': {'terminals': []}}).encode()
        def complete(args, **kwargs):
            unit = next(a.removeprefix('--unit=') for a in args if a.startswith('--unit='))
            return subprocess.CompletedProcess(args, 0, response, ('\nom-read-complete:' + unit + ':0\n').encode())
        with patch('subprocess.run', side_effect=complete) as sp:
            reply = pod.Native('pod').orca('terminal', 'list', '--worktree', 'path:/worktree',
                                            timeout=0.25, bounded_read=True)
        self.assertTrue(reply['ok'])
        self.assertGreater(sp.call_args.kwargs['timeout'], 0)
        self.assertLessEqual(sp.call_args.kwargs['timeout'], 0.25)
        self.assertIn('--property=RuntimeMaxSec=0.083333', sp.call_args.args[0])
        self.assertIn('--property=TimeoutStopSec=0.041666', sp.call_args.args[0])

    def test_ordinary_unit_timeouts_keep_their_lifecycle_grace(self):
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, b'', b'')) as sp:
            b.owner_unit(['true'], b.observe_props(), timeout=10)
        self.assertIn('--property=RuntimeMaxSec=40', sp.call_args.args[0])
        self.assertEqual(sp.call_args.kwargs['timeout'], 70)

    def test_the_owner_terminal_steps_name_the_transient_unit_itself(self):
        """systemd expands %n only in unit files. Left in a transient unit's properties, the
        terminal helper received a literal %n, refused it, and every broker owner unit failed."""
        import om_owner_pts
        for kind, props in (('observe', b.observe_props()), ('observe', b.observe_props(bus=True)),
                            ('task', b.observe_props())):
            with self.subTest(kind=kind), \
                    patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, b'', b'')) as sp:
                b.owner_unit(['true'], props, {'HOME': str(c.HOME)}, kind=kind, timeout=30)
            args = sp.call_args[0][0][:sp.call_args[0][0].index('--')]
            unit = next(a for a in args if a.startswith('--unit='))[len('--unit='):]
            self.assertFalse([a for a in args if '%n' in a], 'no unit-file specifier in a transient unit')
            self.assertIn('--property=' + om_owner_pts.properties(unit)[0], args)
            om_owner_pts.unit_name(unit + '.service')          # the helper accepts the name it is given


class RoleProviderReadTests(unittest.TestCase):
    """Only the fixed Claude inventory read gets host PIDs; no real unit starts."""

    def test_only_fixed_provider_inventory_gets_host_pids_and_strict_remaining_budget(self):
        from om_toolchain import LAUNCHERS
        base = b.observe_props()
        reply = (0, b'[]', b'')
        with patch.object(b, 'owner_unit', return_value=reply) as run:
            self.assertEqual(b.role_provider_read(timeout=0.75), reply)
        argv, props, env = run.call_args.args
        self.assertEqual(argv, [str(LAUNCHERS['claude']), 'agents', '--json'])
        self.assertEqual(props, ['PrivatePIDs=no' if prop == 'PrivatePIDs=yes' else prop for prop in base])
        self.assertEqual(b.observe_props(), base)
        self.assertIn('PrivatePIDs=yes', base)
        for prop in ('NoNewPrivileges=yes', 'ProtectHome=read-only', 'ProtectSystem=strict',
                     'CapabilityBoundingSet=', 'AmbientCapabilities=', 'PrivateDevices=yes',
                     f'InaccessiblePaths=-{c.HOME}/.ssh -/run/user -/run/dbus -/root'):
            self.assertIn(prop, props)
        self.assertEqual(env, dict(b.env_values(), PATH=b.ROOT_PATH))
        self.assertEqual(run.call_args.kwargs, {'timeout': 0.75, 'kind': 'observe', 'bounded_read': True})

    def test_provider_profile_is_not_a_generic_program_or_profile_override(self):
        for kwargs in ({'argv': ['true']}, {'program': 'true'}, {'props': []}, {'runner': lambda: None},
                       {'cwd': '/'}, {'env': {}}, {'bus': True}, {'write': True}):
            with self.subTest(keys=list(kwargs)), patch.object(b, 'owner_unit') as run, self.assertRaises(TypeError):
                b.role_provider_read(**kwargs)
            run.assert_not_called()

    def test_kernel_join_is_only_fixed_installed_code_with_validated_selectors_and_same_confinement(self):
        process = {'pid': 1234, 'start_ticks': '12345'}
        worktree = f'{c.HOME}/worktrees/fixture/lead'
        with patch.object(b, 'owner_unit', return_value=(0, b'{"reason":null}', b'')) as run:
            b.role_provider_read(process=process, worktree=worktree, orca_pid=100, timeout=0.75)
        argv, props, env = run.call_args.args
        self.assertEqual(argv[:3], ['/usr/bin/python3', '-I', '-c'])
        self.assertIn("sys.path.insert(0, '/usr/local/lib/om/lib')", argv[3])
        self.assertIn('om_roles.provider_kernel_check(*json.load(sys.stdin))', argv[3])
        self.assertEqual(json.loads(run.call_args.kwargs['stdin']), [process, worktree, 100])
        self.assertEqual(props, ['PrivatePIDs=no' if p == 'PrivatePIDs=yes' else p for p in b.observe_props()])
        self.assertEqual(run.call_args.kwargs, {'stdin': json.dumps([process, worktree, 100]).encode(),
                         'timeout': 0.75, 'kind': 'observe', 'bounded_read': True})
        original = {'process': process, 'worktree': worktree, 'orca_pid': 100}
        for changes in ({'process': None}, {'process': dict(process, pid=True)}, {'process': dict(process, pid=1)},
                        {'process': dict(process, start_ticks='foreign')}, {'process': dict(process, extra='field')},
                        {'worktree': None}, {'worktree': 'relative'}, {'worktree': '/nul\0'},
                        {'worktree': '/' * 4097}, {'orca_pid': None}, {'orca_pid': True}, {'orca_pid': 1}):
            with self.subTest(changes=changes), patch.object(b, 'owner_unit') as run, self.assertRaises(ValueError):
                b.role_provider_read(**dict(original, **changes))
            run.assert_not_called()
        for budget in (True, '1', 0, -1, 0.0001, 5.001, float('inf'), float('nan')):
            with self.subTest(budget=budget), patch.object(b, 'owner_unit') as run, self.assertRaises(ValueError):
                b.role_provider_read(timeout=budget)
            run.assert_not_called()

    def test_generic_pod_reader_still_hides_host_processes(self):
        import om_admin_fam_pod as pod
        seen = []
        def run(argv, props, env, **kwargs):
            seen.append((argv, props, kwargs))
            return 0, b'[]', b''
        native = pod.Native('fixture', run=run)
        native.call([f'{c.HOME}/.local/bin/claude', 'agents', '--json'], timeout=1, bounded_read=True)
        self.assertIn('PrivatePIDs=yes', seen[0][1])
        self.assertNotIn('PrivatePIDs=no', seen[0][1])
        self.assertTrue(seen[0][2]['bounded_read'])

    def test_dedicated_read_keeps_unit_completion_and_timeout_failures_unusable(self):
        def incomplete(args, **kwargs):
            return subprocess.CompletedProcess(args, 0, b'[]', b'not a completion marker')
        with patch('subprocess.run', side_effect=incomplete) as run:
            rc, output, error = b.role_provider_read()
        self.assertNotEqual(rc, 0)
        self.assertEqual(output, b'')
        self.assertIn(b'bounded observation', error)
        args = run.call_args.args[0]
        self.assertIn('--property=PrivatePIDs=no', args)
        self.assertIn('--property=NoNewPrivileges=yes', args)
        self.assertTrue(any(arg.startswith('--property=ExecCondition=') for arg in args))
        self.assertTrue(any(arg.startswith('--property=TimeoutStopSec=') for arg in args))
        self.assertLessEqual(run.call_args.kwargs['timeout'], 5)
        with patch.object(b, 'owner_unit', side_effect=subprocess.TimeoutExpired('read', 1)), \
                self.assertRaises(subprocess.TimeoutExpired):
            b.role_provider_read(timeout=1)
        with patch.object(b, 'owner_unit', side_effect=b.ReadCleanupUnknown('om-hermes-observe-' + 'a' * 12)), \
                self.assertRaises(b.ReadCleanupUnknown):
            b.role_provider_read(timeout=1)


class HandleTests(unittest.TestCase):
    def test_every_failure_is_an_answer(self):
        chat = {'kind': 'chat', 'unit': 'om-hermes-chat-0123456789ab.service', 'scope': ('example.com', 'fix')}
        with patch.object(b, 'caller', return_value=chat), patch.object(b, 'administrator_active', return_value=False), \
             patch('om_core.config', return_value={'repos': REPOS}), \
             patch.object(hp, 'read_settings', return_value=SETTINGS):
            self.assertEqual(b.handle(b'not json', 1, 965, 965)['ok'], False)
            self.assertEqual(b.handle(b'{"action": "shell.exec"}', 1, 965, 965)['error'], 'unknown_action')
            r = b.handle(json.dumps({'action': 'observe.projects'}).encode(), 1, 965, 965)
            self.assertEqual(r['error'], 'concierge_only')


class SetupTests(unittest.TestCase):
    """Once `host admin setup` recorded setup, every legacy tool is a v3 administrator request."""

    gateway = {'kind': 'gateway', 'unit': 'om-hermes.service', 'scope': None}

    def test_the_administrator_counts_as_set_up_only_when_its_store_records_setup(self):
        with tempfile.TemporaryDirectory() as t:
            path = pathlib.Path(t) / 'state.json'
            self.assertFalse(b.administrator_active(path), 'no store: not set up')
            for state, want in (({'setup': {'release': '4.0.0', 'at': '2026-10-05T12:00:00+00:00'}, 'mode': 'normal'}, True),
                                ({'setup': {'release': '4.0.0'}, 'mode': 'stopped'}, True),
                                ({'setup': None, 'mode': 'normal'}, False),
                                # A 3.x record that was never migrated is not setup: nothing becomes governed by it.
                                ({'activation': {'release': '3.2.1'}, 'mode': 'normal'}, False)):
                with self.subTest(state):
                    path.write_text(json.dumps(state))
                    self.assertIs(b.administrator_active(path), want)
            path.write_text('{not json')
            self.assertFalse(b.administrator_active(path))

    def dispatch(self, req, active=True):
        with patch.object(b, 'administrator_active', return_value=active), \
             patch.object(b, 'governed', return_value={'ok': True, 'governed': True}) as governed, \
             patch.object(b, 'observe', side_effect=AssertionError('the legacy path ran')), \
             patch.object(b, 'HANDLERS', {}):
            return b.dispatch(req, self.gateway), governed

    def test_every_legacy_tool_refuses_before_admission_or_native_work(self):
        for action in hp.ACTIONS:
            with self.subTest(action), self.assertRaises(b.Refusal) as error:
                self.dispatch({'action': action, 'source': {'kind': 'telegram'}, 'client_ref': 'tests-1'})
            self.assertEqual(error.exception.code, 'concierge_only')
        for action, capability in b.LEGACY.items():
            self.assertEqual(b.FRONT[capability], action)

    def test_unknown_inputs_are_refused_before_anything_is_requested(self):
        for req in ({'action': 'observe.projects', 'source': {'kind': 'telegram'}, 'v2': 1},):
            with self.subTest(req), self.assertRaises(b.Refusal) as e:
                b.strict(req['action'], {k: v for k, v in req.items() if k not in ('action', 'source')})
            self.assertEqual(e.exception.code, 'unknown_key')

    def test_before_setup_legacy_probes_still_refuse(self):
        with patch.object(b, 'administrator_active', return_value=False), \
             patch.object(b, 'governed', side_effect=AssertionError('governed before setup')), \
             patch('om_core.config', return_value={'repos': REPOS}), \
             patch.object(hp, 'read_settings', return_value=SETTINGS), \
             patch.object(b, 'observe', return_value={'status': 'ok'}) as observe:
            with self.assertRaises(b.Refusal) as error:
                b.dispatch({'action': 'observe.projects', 'source': {'kind': 'telegram'}, 'client_ref': 'look-1'}, self.gateway)
        self.assertEqual(error.exception.code, 'concierge_only')
        observe.assert_not_called()

    def test_the_capability_list_reports_setup_and_each_rows_notice(self):
        import om_admin_capabilities as caps

        class Admin:
            def state(self):
                return {'setup': {'release': '4.0.0'}, 'mode': 'normal', 'epoch': 3, 'activation': {'release': '3.2.1'}}
        out = b.admin_read(Admin(), 'admin.capabilities', {}, self.gateway)
        self.assertEqual((out['ready'], out['mode'], out['epoch']), (True, 'normal', 3))
        self.assertNotIn('activated', out)
        self.assertIn('hands over', out['note'])
        self.assertEqual({r['id'] for r in out['capabilities']}, caps.HERMES_CAPABILITIES)
        for row in out['capabilities']:
            self.assertEqual(set(row), {'id', 'class', 'status', 'implemented', 'summary', 'notice', 'inputs'})
        Admin.state = lambda self: {'setup': None, 'mode': 'normal', 'epoch': 1}
        self.assertFalse(b.admin_read(Admin(), 'admin.capabilities', {}, self.gateway)['ready'])


from test_admin import AdminCase, REGISTERED  # noqa: E402


class GovernedLegacyTests(AdminCase):
    def setUp(self):
        super().setUp()
        self.set_up()
        self.who = {'kind': 'gateway', 'unit': 'om-hermes.service', 'scope': None}
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch('om_admin.Admin', return_value=self.admin))
        stack.enter_context(patch.object(b, 'administrator_active', return_value=True))
        stack.enter_context(patch('om_core.config', return_value={'repos': REGISTERED}))
        stack.enter_context(patch.object(hp, 'read_settings', return_value=hp.validate_settings({})))

    def test_a_read_needs_no_client_ref(self):
        with patch.object(b, 'local_previews', return_value={'status': 'ok', 'result': {'count': 0}}):
            admitted = self.ask({'v': 3, 'capability': 'ce.previews', 'args': {}})
            reply = {'result': b.run_admitted(self.admin, 'ce.previews', {}, self.who, admitted)}
        self.assertEqual(reply['result'], {'status': 'ok', 'result': {'count': 0}})


class ProbeTests(unittest.TestCase):
    def test_the_bus_counts_as_hidden_only_when_it_cannot_be_reached(self):
        class Sock:
            def __init__(self, error): self.error = error
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def settimeout(self, t): pass
            def connect(self, path):
                self.path = path
                if self.error:
                    raise self.error
        # Review m3: a refused or slow bus is still reachable.
        for error, hidden in ((PermissionError(13, 'denied'), True), (FileNotFoundError(2, 'none'), True), (None, False),
                              (ConnectionRefusedError(111, 'refused'), False), (TimeoutError(), False)):
            with self.subTest(error), patch.object(probe.socket, 'socket', return_value=Sock(error)):
                self.assertIs(probe.bus_hidden(), hidden)

    def test_unit_management_must_be_refused_where_the_bus_is_visible(self):
        # Review m2: polkit, not NoNewPrivileges, decides; a wheel rule without a password would be root.
        for rc, denied in ((0, False), (1, True), (2, True), (4, False)):
            with self.subTest(rc), patch.object(om_polkit, 'system_bus_name', return_value=contextlib.nullcontext(':1.42')), \
                 patch.object(om_polkit.subprocess, 'run', return_value=subprocess.CompletedProcess([], rc)) as run:
                self.assertIs(probe.observe()['manage_units_denied'], denied)
            self.assertEqual(run.call_args[0][0][:3], ['/usr/bin/pkcheck', '--action-id', 'org.freedesktop.systemd1.manage-units'])
            self.assertEqual(run.call_args[0][0][3:], ['--system-bus-name', ':1.42'])
        with patch.object(om_polkit, 'system_bus_name', return_value=contextlib.nullcontext(':1.42')), \
             patch.object(om_polkit.subprocess, 'run', side_effect=FileNotFoundError('pkcheck')):
            self.assertIs(probe.observe()['manage_units_denied'], False)

    def test_the_observation_guard_and_probe_require_the_same_denial(self):
        self.assertIn('PrivatePIDs=yes', b.observe_props(bus=True))
        self.assertIn(' observe-guard ', b.BUS_GUARD)
        for denied in (True, False):
            with self.subTest(denied), patch.object(probe, 'unit_management_denied', return_value=denied), \
                 patch.object(probe.sys, 'argv', ['om-hermes-probe', 'observe-guard']):
                self.assertEqual(probe.main(), 0 if denied else 1)


class McpTests(unittest.TestCase):
    def test_every_active_tool_links_the_concierge_role_contract(self):
        tools = {t['name']: t['description'] for t in mcp.answer({'id': 2, 'method': 'tools/list'})['tools']}
        for name in mcp.GOVERNED:
            with self.subTest(tool=name):
                self.assertIn('docs/agents/ROLES.md', tools[name])
                self.assertNotIn('admin_run', tools[name])

    def test_initialize_and_the_tool_list_are_exactly_the_fixed_concierge_tools(self):
        import om_admin_capabilities as caps
        init = mcp.answer({'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}})
        self.assertEqual(init['serverInfo']['name'], 'CE')
        tools = mcp.answer({'id': 2, 'method': 'tools/list'})['tools']
        self.assertEqual({t['name'] for t in tools}, {'work_handover', 'work_how_decided', 'work_overview',
                                                     'work_decisions', 'admin_capabilities', 'admin_operations'})
        self.assertEqual({row[0] for row in mcp.GOVERNED.values()}, caps.HERMES_CAPABILITIES)
        self.assertFalse({hp.tool_name(action) for action in hp.ACTIONS} & {t['name'] for t in tools})
        for tool in tools:
            self.assertFalse(tool['inputSchema']['additionalProperties'])
            self.assertNotIn('capability', tool['inputSchema']['properties'])

    def test_only_record_reads_are_marked_read_only(self):
        tools = {t['name']: t for t in mcp.answer({'id': 2, 'method': 'tools/list'})['tools']}
        self.assertEqual({n for n, t in tools.items() if t['annotations']['readOnlyHint']},
                         {'work_overview', 'work_decisions', 'admin_capabilities', 'admin_operations'})
        self.assertFalse(mcp.READ_ONLY)
        for name in ('work_handover', 'work_how_decided'):
            self.assertIn('source', tools[name]['inputSchema']['required'])
            self.assertIn('client_ref', tools[name]['inputSchema']['required'])

    @patch.object(hp, 'GUIDE_SOURCE', ROOT / 'kit/templates/hermes-seed/skills/om-operator')
    def test_a_call_forwards_one_fixed_request_and_a_refusal_is_an_error_result(self):
        with patch.object(mcp, 'send', return_value={'ok': False, 'error': 'scope', 'message': 'no'}) as send:
            result = mcp.answer({'id': 3, 'method': 'tools/call', 'params': {'name': 'work_overview', 'arguments': {}}})
        send.assert_called_once_with({'v': 3, 'capability': 'work.overview', 'args': {}})
        self.assertTrue(result['isError'])
        with patch.object(mcp, 'send', side_effect=OSError('no socket')):
            result = mcp.answer({'id': 4, 'method': 'tools/call', 'params': {'name': 'work_overview'}})
        self.assertIn('unavailable', result['content'][0]['text'])
        with patch.object(mcp, 'send') as send:
            result = mcp.answer({'id': 6, 'method': 'tools/call', 'params': {'name': 'admin_run', 'arguments': {'argv': ['id']}}})
        self.assertTrue(result['isError'])
        send.assert_not_called()
        with self.assertRaises(ValueError):
            mcp.broker('observe.projects', {})
        with self.assertRaises(LookupError):
            mcp.answer({'id': 5, 'method': 'resources/list'})

    def test_the_stdio_loop_answers_requests_and_ignores_notifications(self):
        lines = '\n'.join([json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}),
                           json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}),
                           json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'nope'})]) + '\n'
        out = io.StringIO()
        with patch('sys.stdin', io.StringIO(lines)), patch('sys.stdout', out):
            mcp.main()
        replies = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual([r['id'] for r in replies], [1, 2])
        self.assertEqual(replies[1]['error']['code'], -32601)


class FamilyFrontResumeTests(unittest.TestCase):
    def test_only_fresh_front_replies_and_open_changes_reach_the_family(self):
        import om_admin_families as families
        observation = families.front('work.overview')
        change = families.front('dev.roles.start')
        self.assertIsNotNone(observation)
        self.assertIsNotNone(change)
        self.assertIs(b.family_front('work.overview', {'run': 'front'}), observation)
        self.assertIsNone(b.family_front('work.handover', {'duplicate': True, 'op': {'state': 'starting'}}))
        self.assertIs(b.family_front('dev.roles.start', {'duplicate': True, 'op': {'state': 'unknown'}}), change)
        for capability, reply in (('dev.roles.start', {'duplicate': True, 'op': {'state': 'succeeded'}}),
                                  ('dev.roles.start', {'duplicate': True, 'op': {'state': 'planned'}}),
                                  ('dev.roles.start', {'run': 'waiting', 'op': {'state': 'planned'}}),
                                  ('work.overview', {'duplicate': True, 'op': {'state': 'running'}}),
                                  ('ce.projects', {'run': 'front'})):
            with self.subTest(capability, reply=reply):
                self.assertIsNone(b.family_front(capability, reply))


class CanonicalOriginTests(unittest.TestCase):
    """O34: a repository renamed upstream before its CE rename (demo-old → demo-new) belongs to its own
    project only when that project's canonical checkout names it as origin, read strictly; everything
    else keeps today's project-name rule. Disposable HOME; the owner is this test's own uid."""
    ORIGIN = f'[remote "origin"]\n\turl = https://github.com/{c.GITHUB_USER}/demo-new.git\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n'

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = pathlib.Path(t.name)
        for p in (patch.object(b, 'HOME', self.home), patch.object(b, '_owner_uid', return_value=os.getuid())):
            p.start()
            self.addCleanup(p.stop)
        (self.home / 'dev').mkdir()
        (self.home / 'dev').chmod(0o755)

    def checkout(self, project='demo-old', config=None):
        git_dir = self.home / 'dev' / project / '.git'
        git_dir.mkdir(parents=True)
        for folder in (git_dir.parent, git_dir):
            folder.chmod(0o755)  # never the test umask
        (git_dir / 'config').write_text('[core]\n\tbare = false\n' + (self.ORIGIN if config is None else config))
        (git_dir / 'config').chmod(0o644)
        return git_dir / 'config'

    def owned_by(self, uid, kind):
        """fstat as if every object of one kind (stat.S_ISDIR or S_ISREG) belonged to uid."""
        real = os.fstat
        def fstat(fd):
            st = real(fd)
            return os.stat_result((*st[:4], uid, *st[5:10])) if kind(st.st_mode) else st
        return patch.object(b.os, 'fstat', fstat)

    def problem(self, repository, project='demo-old', **kw):
        report = {'status': 'observed', 'run': 'run_x', 'objective': 'seal-22',
                  'selected_worktree': {'path': str(self.home / 'worktrees' / project / 'seal-22'), 'repository': repository}}
        report.update(kw.pop('report', {}))
        return b.pod_context_problem(report, project, **kw)

    def test_the_renamed_origin_belongs_to_its_own_project_in_both_url_forms(self):
        self.checkout()
        self.assertEqual(b.canonical_origin_repository('demo-old'), c.owner_repo('demo-new'))
        self.assertIsNone(self.problem(c.owner_repo('demo-new')))
        self.assertIsNone(self.problem(c.owner_repo('demo-new'), run='run_x', objective='seal-22'))
        self.assertIsNone(self.problem(c.owner_repo('demo-old')), 'the project name keeps working')
        for url in (f'https://github.com/{c.GITHUB_USER}/demo-new', f'git@github.com:{c.GITHUB_USER}/demo-new.git'):
            with self.subTest(url):
                (self.home / 'dev/demo-old/.git/config').write_text('[remote "origin"]\n\turl = ' + url + '\n')
                self.assertIsNone(self.problem(c.owner_repo('demo-new')))

    def test_other_projects_owners_hosts_and_names_keep_todays_rule(self):
        self.checkout()
        self.checkout('demo-intake', f'[remote "origin"]\n\turl = https://github.com/{c.GITHUB_USER}/demo-intake.git\n')
        self.assertEqual(self.problem(c.owner_repo('demo-new'), project='demo-intake'), 'pod_repository_mismatch')
        self.assertEqual(self.problem(c.owner_repo('other')), 'pod_repository_mismatch')
        foreign = 'someone' if c.GITHUB_USER.lower() != 'someone' else 'other-user'
        self.assertEqual(self.problem(f'{foreign}/demo-new'), 'pod_repository_mismatch')
        for url in (f'https://github.com/{foreign}/demo-new.git', f'https://gitlab.com/{c.GITHUB_USER}/demo-new.git',
                    f'https://github.com/{c.GITHUB_USER}/demo-new.git/', f'https://user@github.com/{c.GITHUB_USER}/demo-new.git',
                    f'git@github.com:{c.GITHUB_USER}/demo-new', f'ssh://git@github.com/{c.GITHUB_USER}/demo-new.git',
                    f'https://github.com/{c.GITHUB_USER}/demo-new/extra', f'https://github.com/{c.GITHUB_USER}/.hidden',
                    f'"https://github.com/{c.GITHUB_USER}/demo-new.git"', f'https://github.com/{c.GITHUB_USER}/demo-new.git # note',
                    f'https://github.com/{c.GITHUB_USER}/demo-new.git.git', f'https://github.com/{c.GITHUB_USER}/' + 'x' * 101):
            with self.subTest(url):
                (self.home / 'dev/demo-old/.git/config').write_text('[remote "origin"]\n\turl = ' + url + '\n')
                self.assertEqual(self.problem(c.owner_repo('demo-new')), 'pod_repository_mismatch')

    def test_configured_github_namespace_is_independent_of_linux_owner(self):
        self.checkout(config=self.ORIGIN.replace(f'github.com/{c.GITHUB_USER}/', 'github.com/octo-ops/'))
        with patch.object(b, 'OWNER', 'alex'), patch.object(b, 'GITHUB_USER', 'octo-ops', create=True):
            self.assertIsNone(self.problem('octo-ops/demo-old'))
            self.assertEqual(b.canonical_origin_repository('demo-old'), 'octo-ops/demo-new')
            self.assertIsNone(self.problem('octo-ops/demo-new'))
            self.assertEqual(self.problem('alex/demo-old'), 'pod_repository_mismatch')
            self.assertEqual(self.problem('j3w1/demo-old'), 'pod_repository_mismatch')

    URL = f'\turl = https://github.com/{c.GITHUB_USER}/demo-new.git\n'
    # Each refused: Git rejects it, reads it differently, or it is a form the strict reader does not take.
    DOUBTS = (ORIGIN + '[include]\n\tpath = ../elsewhere\n',
              '[includeIf "gitdir:~/x/"]\n\tpath = y\n' + ORIGIN,
              ORIGIN + f'[url "https://github.com/{c.GITHUB_USER}/demo-new.git"]\n\tinsteadOf = https://github.com/{c.GITHUB_USER}/x\n',
              ORIGIN + URL, ORIGIN + '[remote "origin"]\n' + URL, URL + ORIGIN, ORIGIN + '\turl\n',
              '[remote "origin"]\n\tfetch = x \\\n' + URL,
              '[remote.origin]\n' + URL, f'[remote "origin"] url = https://github.com/{c.GITHUB_USER}/demo-new.git\n',
              '[remote "origin"]\n\turl\n', '[remote "upstream"]\n' + URL, URL, '[remote "ori\\"gin"]\n\turl = x\n',
              ORIGIN + '!garbage\n', '',
              # RD-01: quoting, escapes and record separators Git does not share.
              '[core]\n note = "unterminated\n' + ORIGIN, '[core]\n note = "\\q"\n' + ORIGIN,
              f'[core]\n note = "synthetic ordinary text\n[remote "origin"]\n url = https://github.com/{c.GITHUB_USER}/demo-new.git\n#"\n',
              '[core]\n\tpath = "C:/valid/in/git"\n' + ORIGIN, '[core]\n\tpath = a\\tb\n' + ORIGIN,
              f'[remote "origin"]\vurl = https://github.com/{c.GITHUB_USER}/demo-new.git\n',
              f'[remote "origin"]\u2028url = https://github.com/{c.GITHUB_USER}/demo-new.git\n',
              '\u2028' + ORIGIN, f'[remote "origin"]\n\turl\u2028= https://github.com/{c.GITHUB_USER}/demo-new.git\n',
              '[remote\u3000"origin"]\n' + URL, ORIGIN.replace('\n', '\r\n'), '[core]\n\tbare = false\x00\n' + ORIGIN,
              '\f' + ORIGIN, '[core]\n\tbare = false\x7f\n' + ORIGIN)
    VALID = (ORIGIN, f'# comment\n; comment\n\n[Remote "origin"]\n\tURL = https://github.com/{c.GITHUB_USER}/demo-new.git\n',
             '[core]\n\tbare = false\n[user]\n\tname = José Núñez\n' + ORIGIN,
             f'[core]\n\tcomment = a # b ; c\n[remote "origin"]\n  url=https://github.com/{c.GITHUB_USER}/demo-new\n',
             f'[remote "origin"]\n\turl = git@github.com:{c.GITHUB_USER}/demo-new.git\n[branch "main"]\n\tremote = origin\n')

    def test_includes_rewrites_duplicates_and_parse_doubt_keep_todays_rule(self):
        config = self.checkout()
        for text in self.DOUBTS:
            with self.subTest(text):
                config.write_text(text)
                self.assertIsNone(b.canonical_origin_repository('demo-old'))
                self.assertEqual(self.problem(c.owner_repo('demo-new')), 'pod_repository_mismatch')
        for text in self.VALID:
            with self.subTest(text):
                config.write_text(text)
                self.assertIsNone(self.problem(c.owner_repo('demo-new')), 'section and key names are case-insensitive')
        config.write_text(f'[remote "origin"]\n\turl = https://github.com/{c.GITHUB_USER}/demo-new.git.git\n')
        self.assertEqual(self.problem(c.owner_repo('demo-new.git')), 'pod_repository_mismatch')
        config.write_bytes(b'# \xff not UTF-8\n' + self.ORIGIN.encode())
        self.assertEqual(self.problem(c.owner_repo('demo-new')), 'pod_repository_mismatch')
        config.write_text(self.ORIGIN + '#' * b.ORIGIN_CONFIG_LIMIT)
        self.assertEqual(self.problem(c.owner_repo('demo-new')), 'pod_repository_mismatch')

    def test_the_reader_never_accepts_a_file_git_rejects_or_reads_differently(self):
        """RD-01: Git itself, on the synthetic file only (no system, global or included config), as the oracle."""
        import shutil
        executable = shutil.which('git')
        if not executable:
            self.skipTest('git is not installed')
        config = self.checkout()
        env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(self.home), 'LC_ALL': 'C',
               'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull}
        for text in self.DOUBTS + self.VALID:
            with self.subTest(text):
                config.write_text(text)
                ours = b.canonical_origin_repository('demo-old')
                theirs = subprocess.run([executable, 'config', '--no-includes', '--file', str(config), '--get-all',
                                         'remote.origin.url'], cwd=self.home, env=env, capture_output=True, text=True,
                                        timeout=10)
                if theirs.returncode not in (0, 1):
                    self.assertIsNone(ours, 'Git cannot parse this file')
                if ours is not None:
                    self.assertEqual(theirs.returncode, 0)
                    expected = c.owner_repo('demo-new')
                    self.assertEqual(ours, expected)
                    self.assertIn(theirs.stdout.splitlines(), [
                        [f'https://github.com/{expected}'], [f'https://github.com/{expected}.git'],
                        [f'git@github.com:{expected}.git'],
                    ])

    def test_every_answer_is_linear_in_the_file_size(self):
        """RD2-01: near-limit adversarial configs are answered within the discovery budget's margin. The
        child has a hard timeout, so a backtracking pattern fails the test rather than passing slowly."""
        import sys
        n = b.ORIGIN_CONFIG_LIMIT - 200
        url = f'https://github.com/{c.GITHUB_USER}/demo-new.git'
        cases = [('[core]\n note =' + ' ' * n + '"\n' + self.ORIGIN, None),
                 ('[core]\n note =' + ' ' * n + '\\\n' + self.ORIGIN, None),
                 ('[core]\n note =' + '\t' * n + '"\n' + self.ORIGIN, None),
                 ('[core]\n note' + ' ' * n + '= "x"\n' + self.ORIGIN, None),
                 ('[core]\n ' + 'a' * n + ' = "\n' + self.ORIGIN, None),
                 ('[core]\n ' + 'a' * n + '!\n' + self.ORIGIN, None),
                 ('[' + 'a' * n + ' "x"\n' + self.ORIGIN, None),
                 ('[remote' + ' ' * n + '"origin"\n' + self.URL, None),
                 ('[remote "' + 'o' * n + '\n' + self.URL, None),
                 ('[remote "origin"]\n\turl =' + ' ' * n + url + '"\n', None),
                 (f'[remote "origin"]\n\turl = https://github.com/{c.GITHUB_USER}/' + 'a' * n + '\n', None),
                 (self.ORIGIN + '# ' + ' ' * n + '"', c.owner_repo('demo-new')),
                 ('[core]\n note = ' + 'a ' * (n // 2) + 'b\n' + self.ORIGIN, c.owner_repo('demo-new')),
                 ('[remote "origin"]\n\turl =' + ' ' * n + url + '\n', c.owner_repo('demo-new'))]
        code = ('import json,sys,time\nsys.path.insert(0,sys.argv[1])\nimport om_hermes_broker as b\n'
                'b.GITHUB_USER=sys.argv[2]\nout=[]\n'
                'for text in json.load(sys.stdin):\n'
                '    started=time.monotonic();found=b._origin_from_config(text);out.append([found,time.monotonic()-started])\n'
                'print(json.dumps(out))\n')
        child = subprocess.run([sys.executable, '-I', '-c', code, str(pathlib.Path(b.__file__).parent), c.GITHUB_USER],
                               input=json.dumps([text for text, _ in cases]), capture_output=True, text=True, timeout=30)
        self.assertEqual(child.returncode, 0, child.stderr[-2000:])
        for (text, expected), (found, seconds) in zip(cases, json.loads(child.stdout)):
            with self.subTest(text[:40]):
                self.assertLessEqual(len(text.encode()), b.ORIGIN_CONFIG_LIMIT)
                self.assertEqual(found, expected)
                self.assertLess(seconds, 0.5, 'a refusal must never spend the five-second discovery budget')

    def test_a_symlinked_writable_foreign_missing_or_special_config_keeps_todays_rule(self):
        config = self.checkout()
        real = self.home / 'real-config'
        real.write_text(self.ORIGIN)
        for mode in (0o664, 0o646, 0o666):
            with self.subTest(mode=oct(mode)):
                config.chmod(mode)
                self.assertEqual(self.problem(c.owner_repo('demo-new')), 'pod_repository_mismatch')
        config.chmod(0o644)
        (self.home / 'dev/demo-old/.git').chmod(0o775)
        self.assertEqual(self.problem(c.owner_repo('demo-new')), 'pod_repository_mismatch', 'a writable folder')
        (self.home / 'dev/demo-old/.git').chmod(0o755)
        with patch.object(b, '_owner_uid', return_value=os.getuid() + 1):
            self.assertEqual(self.problem(c.owner_repo('demo-new')), 'pod_repository_mismatch', 'another owner')
        import stat
        with self.owned_by(0, stat.S_ISDIR):
            self.assertIsNone(self.problem(c.owner_repo('demo-new')), f'root-owned folders, like {c.HOME}/dev, are trusted')
        with self.owned_by(os.getuid() + 1, stat.S_ISDIR):
            self.assertEqual(self.problem(c.owner_repo('demo-new')), 'pod_repository_mismatch', 'a foreign folder')
        with self.owned_by(0, stat.S_ISREG):
            self.assertEqual(self.problem(c.owner_repo('demo-new')), 'pod_repository_mismatch', 'a root-owned config')
        with self.owned_by(os.getuid() + 1, stat.S_ISREG):
            self.assertEqual(self.problem(c.owner_repo('demo-new')), 'pod_repository_mismatch', 'a foreign config')
        with patch.object(b, '_owner_uid', return_value=None):
            self.assertEqual(self.problem(c.owner_repo('demo-new')), 'pod_repository_mismatch', 'no owner account')
        config.unlink()
        config.symlink_to(real)
        self.assertEqual(self.problem(c.owner_repo('demo-new')), 'pod_repository_mismatch', 'a symlinked config')
        config.unlink()
        self.assertEqual(self.problem(c.owner_repo('demo-new')), 'pod_repository_mismatch', 'a missing config')
        os.mkfifo(config)
        self.assertEqual(self.problem(c.owner_repo('demo-new')), 'pod_repository_mismatch', 'a FIFO never blocks')
        writer = os.open(config, os.O_RDWR | os.O_NONBLOCK)
        try:
            os.write(writer, self.ORIGIN.encode())
            self.assertEqual(self.problem(c.owner_repo('demo-new')), 'pod_repository_mismatch', 'a FIFO is never read')
        finally:
            os.close(writer)
        config.unlink()
        config.mkdir()
        self.assertEqual(self.problem(c.owner_repo('demo-new')), 'pod_repository_mismatch', 'a folder')
        target = self.home / 'elsewhere'
        (target / '.git').mkdir(parents=True)
        (target / '.git/config').write_text(self.ORIGIN)
        (self.home / 'dev/linked').symlink_to(target)
        self.assertEqual(self.problem(c.owner_repo('demo-new'), project='linked'), 'pod_repository_mismatch', 'a symlinked checkout')
        (self.home / 'dev/gitlink/').mkdir()
        (self.home / 'dev/gitlink/.git').symlink_to(target / '.git')
        self.assertEqual(self.problem(c.owner_repo('demo-new'), project='gitlink'), 'pod_repository_mismatch', 'a symlinked .git')
        (self.home / 'dev/gitfile/').mkdir()
        (self.home / 'dev/gitfile/.git').write_text('gitdir: ' + str(target / '.git') + '\n')
        self.assertEqual(self.problem(c.owner_repo('demo-new'), project='gitfile'), 'pod_repository_mismatch', 'a .git file')
        for project in ('../elsewhere', '.', 'a/b', ''):
            with self.subTest(project=project):
                self.assertIsNone(b.canonical_origin_repository(project))

    def test_existing_checks_come_first_and_the_matching_name_reads_nothing(self):
        self.checkout()
        self.assertEqual(self.problem(c.owner_repo('demo-new'), run='run_other'), 'pod_run_mismatch')
        self.assertEqual(self.problem(c.owner_repo('demo-new'), objective='other'), 'pod_objective_mismatch')
        self.assertEqual(self.problem(c.owner_repo('demo-new'), worktree='/elsewhere'), 'pod_worktree_mismatch')
        self.assertEqual(self.problem(c.owner_repo('demo-new'), report={'repository_context': '/elsewhere'}),
                         'pod_repository_mismatch')
        report = {'status': 'observed', 'selected_worktree': {'path': '/home/other/x', 'repository': c.owner_repo('demo-new')}}
        self.assertEqual(b.pod_context_problem(report, 'demo-old'), 'pod_worktree_mismatch')
        with patch.object(b, 'canonical_origin_repository', side_effect=AssertionError('read')):
            self.assertIsNone(self.problem(c.owner_repo('demo-old')))
            self.assertIsNone(self.problem(None))
            self.assertIsNone(self.problem(c.owner_repo('os'), project='os'))
        self.checkout('os', f'[remote "origin"]\n\turl = https://github.com/{c.GITHUB_USER}/os.git\n')
        self.assertIsNone(self.problem(c.owner_repo('os'), project='os'))
        self.assertEqual(self.problem(c.owner_repo('demo-new'), project='os'), 'pod_repository_mismatch')


if __name__ == '__main__':
    unittest.main()
