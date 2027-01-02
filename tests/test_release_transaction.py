"""The release transaction, mocked end to end: what `update apply` does and,
above all, what it never does. No live service, package manager or checkout
is touched; every subprocess boundary is recorded and asserted."""
import contextlib, io, json, os, pathlib, runpy, subprocess, sys, tempfile, time, types, unittest
import errno
import hashlib
import shutil
import stat
from datetime import datetime
from unittest.mock import patch, MagicMock

import support  # noqa: F401  (kit/lib on the path; owner guard)
from support import ROOT
import om_release as rel
import om_install as inst
import om_orca
import om_orca_update
import om_machine_update
import om_kit
import om_hermes_update
import om_admin_setup
import om_project_contract as contract
import om_retention
from omctl import model
import om_core
import om_browser_instances as instances
import om_browser
import om_browser_download_cap


RESOLVED = {'packages': [], 'tools': {'npm': {}, 'oh_my_zsh': 'a' * 40, 'orca': 'v1.0.0'}, 'blocked': {}}


def a_plan(changes=(), findings=(), orca_active=True, policy=None, maintenance=None, installed='2.15.1',
           scope=frozenset()):
    return rel.ReleasePlan('dev', installed, '2.16.0', 'abc123', list(changes), list(findings), orca_active,
                           policy or {'state': 'CURRENT'}, [], maintenance, scope=frozenset(scope))


SOURCE_CHANGE = rel.Change(rel.SOURCE, 'lib/om_kit.py', 'rewrite')
RELAY_CHANGE = rel.Change(rel.SOURCE, 'lib/om_telegram_relay.py', 'rewrite')
#: How systemctl answers about the Telegram relay, by verb: the unit is not running by default.
RELAY_STOPPED = {'is-active': (3, 'inactive')}
RELAY_RUNNING = {'is-active': (0, 'active'), 'try-restart': (0, '')}
POLICY_CHANGE = rel.Change(rel.RUNTIME_POLICY, 'lib/om_policy.py', 'rewrite', '', ('workspace_policy_generation',))



#: A candidate from the last maintenance that no installed release carries yet.
PENDING_CANDIDATE = {'record': {'id': 'abc', 'created_at': 't', 'scope': 'system'}, 'pending': True, 'detail': None,
                     'pins': [{'path': ['claude'], 'reviewed': '2.1.280', 'candidate': '2.1.281', 'state': 'pending'},
                              {'path': ['npm_packages', 'vercel'], 'reviewed': '59.25.4', 'candidate': '59.26.0',
                               'state': 'pending'}]}


class Harness:
    """Run rel.apply with every boundary recorded. Attributes: calls (dict of
    argv lists by recorder), record path, and the mocks for assertions."""

    def __init__(self, plan, *, integrity=([], False), pending=None, resume_text=None, real_hermes=False,
                 relay=None, engine=None, real_machine=False):
        self.plan, self.integrity, self.pending, self.real_hermes = plan, integrity, pending, real_hermes
        # What OM Browser's engine install returns; it reads the installed tree and the owner's home, so never real here.
        self.engine = {'state': 'absent', 'detail': 'mocked'} if engine is None else engine
        self.relay = RELAY_STOPPED if relay is None else relay
        self.real_machine = real_machine
        self.t = tempfile.TemporaryDirectory()
        self.record = pathlib.Path(self.t.name) / 'release-update-status.json'
        self.relay_kit = self.record.parent / 'kit'
        self.relay_unit = self.record.parent / rel.RELAY_UNIT
        self.relay_runtime = self.record.parent / 'run'
        self.relay_generation = 1
        self.relay_pid = 100
        self.relay_started_us = time.monotonic_ns() // 1000
        self.relay_loaded_unit = None
        self.on_relay_restart = self.replace_relay
        self.om_comms_code = tuple(pathlib.Path(self.t.name) / n for n in ('om-monitor', 'om_work/live_feed.py'))
        self.argv = []
        self.mocks = {}

    def recorder(self, name):
        def rec(args, **kw):
            self.argv.append((name, list(args)))
            if name == 'release.capture' and rel.RELAY_UNIT in args:
                verb = next(a for a in args[1:] if not a.startswith('-'))
                answer = self.relay.get(verb, (0, self.relay_status()) if verb == 'show' else (1, 'unexpected'))
                if verb == 'try-restart' and answer == (0, ''):
                    self.on_relay_restart()
                if isinstance(answer, BaseException):
                    raise answer
                return answer
            return (0, '') if name.endswith('capture') else MagicMock(returncode=0)
        return rec

    def relay_calls(self):
        return [argv for who, argv in self.argv if rel.RELAY_UNIT in argv]

    @property
    def relay_invocation(self):
        return f'{self.relay_generation:032x}'

    def relay_status(self):
        running = self.relay.get('is-active') != (3, 'inactive')
        reload = 'yes' if self.relay_unit.is_file() and self.relay_unit.read_bytes() != self.relay_loaded_unit else 'no'
        return (f'ActiveState={"active" if running else "inactive"}\nSubState={"running" if running else "dead"}\n'
                f'InvocationID={self.relay_invocation}\nMainPID={self.relay_pid if running else 0}\n'
                f'ExecMainStartTimestampMonotonic={self.relay_started_us}\n'
                f'FragmentPath={self.relay_unit}\nDropInPaths=\nNeedDaemonReload={reload}')

    def replace_relay(self, *, publish=True, launcher_code=None):
        self.relay_generation += 1
        self.relay_pid += 1
        self.relay_started_us = max(self.relay_started_us + 1, time.monotonic_ns() // 1000)
        if publish:
            self.start_relay(launcher_code=launcher_code)

    def start_relay(self, *, launcher_code=None):
        launcher = self.relay_kit / 'bin/om-telegram-relay'
        argv = [str(launcher)]
        if b'om-telegram-relay %y\n' in self.relay_loaded_unit:
            argv.append(str(self.relay_unit))
        # Run the actual installed launcher through its startup evidence path.
        # The daemon entrypoint is stubbed before it can open credentials or sockets.
        with patch.object(sys, 'argv', argv), \
                patch.object(sys, 'path', list(sys.path)), \
                patch.dict(sys.modules, {'om_telegram_relay': types.SimpleNamespace(main=lambda: 0)}), \
                patch.dict(os.environ, {'INVOCATION_ID': self.relay_invocation}), \
                patch.object(os, 'getpid', return_value=self.relay_pid):
            try:
                if launcher_code is None:
                    runpy.run_path(str(launcher), run_name='__main__')
                else:
                    exec(launcher_code, {'__file__': str(launcher), '__name__': '__main__'})
            except SystemExit as error:
                if error.code != 0:
                    raise

    def __enter__(self):
        self.stack = contextlib.ExitStack()
        e = self.stack.enter_context
        e(patch.object(rel, 'require_host')); e(patch.object(inst, 'owner_and_mount'))
        e(patch.object(rel, 'transaction_lock', lambda role: contextlib.nullcontext()))
        self.lifecycle_guard = e(patch.object(om_orca_update, 'lifecycle_guard'))
        self.orca_incomplete = e(patch.object(om_orca_update, 'incomplete', return_value=False))
        e(patch.object(rel, 'retired_preflight'))      # reads root-owned files: RetiredKeyPreflightTests
        e(patch.object(rel, 'RECORD', self.record))
        import om_release_lane as _lane
        if _lane.RECORD == pathlib.Path('/var/lib/om/release-lane.json') and not isinstance(_lane.prepare, MagicMock):
            e(patch.object(_lane, 'INSTALL_LANE_ENABLED', False))
        if rel.HOME == om_core.HOME:
            e(patch.object(_lane, 'POD_PLACE_ENABLED', False))
        self.mocks['prune_rollbacks'] = e(patch.object(om_retention, 'prune_rollbacks', return_value={
            'removed': [], 'bytes_removed': 0, 'blocked': []}))
        e(patch.object(rel, 'CONFIG', pathlib.Path(self.t.name)/'config.json'))
        e(patch.object(om_core, 'CONFIG', rel.CONFIG))
        if self.relay is not RELAY_STOPPED:
            for name in rel.relay_inputs.KIT_INPUTS:
                path = self.relay_kit / name
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / 'kit' / name, path)
            shutil.copyfile(ROOT / 'kit/templates' / rel.RELAY_UNIT, self.relay_unit)
            self.relay_loaded_unit = self.relay_unit.read_bytes()
            self.relay_runtime.mkdir(mode=0o710)
            e(patch.object(inst, 'DEST', self.relay_kit))
            e(patch.object(rel.relay_inputs, 'UNIT_FILE', self.relay_unit))
            e(patch.object(rel.relay_inputs, 'RUNTIME', self.relay_runtime))
            e(patch.object(rel, 'pwd', types.SimpleNamespace(
                getpwnam=lambda name: types.SimpleNamespace(pw_uid=os.getuid()))))
        else:
            e(patch.object(rel.relay_inputs, 'digest', side_effect=FileNotFoundError('no fixture relay inputs')))
        e(patch.object(rel, 'OM_COMMS_CODE', self.om_comms_code))
        e(patch.object(om_machine_update, 'LOCK', self.record.parent / 'machine-lock.json'))
        self.release_plan = rel.plan
        self.sync_release_identity = inst.sync_release_identity
        e(patch.object(rel, 'plan', return_value=self.plan))
        for mod, name in ((inst, 'sync_source'), (inst, 'sync_release_identity'), (rel, 'reconcile_config'),
                          (om_orca, 'stage'), (om_orca, 'reconcile'), (om_orca, 'activate_now'),
                          (om_machine_update, 'apply'), (om_machine_update, 'plan'), (om_orca_update, 'apply')):
            if self.real_machine and mod is om_machine_update and name == 'apply':
                continue
            self.mocks[name if mod not in (om_machine_update, om_orca_update) else mod.__name__ + '.' + name] = e(patch.object(mod, name))
        self.mocks['stage'].return_value = 'gen1'
        self.mocks['sync_release_identity'].return_value = False
        self.mocks['reconcile_config'].return_value = []
        if self.real_hermes:
            # The real hermes-stage phase, down to the Hermes module's own subprocess calls.
            e(patch.object(om_kit, 'INSTALLED', ROOT / 'kit'))
            self.mocks['hermes.stage'] = e(patch.object(om_hermes_update, 'stage', return_value={
                'state': 'staged', 'pending': True, 'detail': 'built beside the running release'}))
            self.mocks['hermes.activate'] = e(patch.object(om_hermes_update, 'activate'))
            e(patch.object(om_hermes_update, 'account', return_value=None))
            e(patch.object(om_hermes_update, 'running', return_value={'state': 'active'}))
            e(patch.object(om_hermes_update, 'run', self.recorder('hermes.run')))
            e(patch.object(om_hermes_update, 'capture', self.recorder('hermes.capture')))
        else:
            self.mocks['stage_hermes'] = e(patch.object(rel, 'stage_hermes', return_value={
                'state': 'current', 'pending': False, 'detail': 'mocked'}))
        # The administrator's 4.0.0 migration reads and rewrites root's records: never this machine's here.
        self.mocks['admin_migrate'] = e(patch.object(om_admin_setup, 'migrate', return_value=[]))
        # The Password Manager's step reads the catalog and the broker's store as root: never this machine's here.
        self.mocks['pm_migrate'] = e(patch.object(rel, 'migrate_password_manager', return_value=None))
        self.mocks['guard_migrate'] = e(patch.object(rel, 'migrate_cert_window_guard', return_value=None))
        self.mocks['download_cap_blocks_restart'] = e(patch.object(
            rel, 'browser_download_cap_blocks_restart', return_value=False,
        ))
        # Reads Orca's release identity (and runs orca-ide) as root: never this machine's here.
        self.mocks['reconcile_orca_lock'] = e(patch.object(rel, 'reconcile_orca_lock', return_value=None))
        self.mocks['reconcile_pod_lock'] = e(patch.object(rel, 'reconcile_pod_lock', return_value=None))
        e(patch('om_telegram_relay.exchange', return_value={
            'ok': True, 'inventory_complete': True, 'seats': []}))
        self.mocks['engine'] = e(patch.object(om_machine_update, 'install_browser_engine',
                                              **({'side_effect': self.engine} if isinstance(self.engine, BaseException)
                                                 else {'return_value': self.engine})))
        self.mocks['browser_controllers'] = e(patch.object(rel, 'browser_controller_restarts', return_value={}))
        e(patch.object(rel, '_service_facts', return_value={}))
        e(patch.object(om_browser_download_cap, 'check_startup_mount', return_value={'ok': True}))
        e(patch.object(om_orca, 'disk_generation', return_value='gen1'))
        e(patch.object(om_orca, 'pending', return_value=self.pending))
        e(patch.object(om_kit, 'integrity', return_value=self.integrity))
        self.mocks['pod_capacity_drift'] = e(patch.object(rel, 'installed_pod_capacity_drift', return_value=''))
        e(patch.object(om_machine_update, 'release_pending', return_value=False))
        e(patch.object(inst, 'run', self.recorder('install.run'))); e(patch.object(rel, 'capture', self.recorder('release.capture')))
        e(patch.object(om_orca, 'run', self.recorder('orca.run')))
        self.out = e(contextlib.redirect_stdout(io.StringIO()))
        return self

    def __exit__(self, *exc):
        self.final = json.loads(self.record.read_text()) if self.record.exists() else None
        self.stack.close(); self.t.cleanup()

    def text(self):
        return self.out.getvalue()

    def tx(self):
        return json.loads(self.record.read_text()) if self.record.exists() else self.final


class OrcaLockReconcileTests(unittest.TestCase):
    def test_the_release_holds_the_lock_to_the_orca_that_runs_and_never_touches_orca(self):
        import om_machine_update
        with tempfile.TemporaryDirectory() as d:
            lock = pathlib.Path(d) / 'lock.json'
            lock.write_text(json.dumps({'schema_version': 1, 'versions': {'orca': 'v1.4.219'}}))
            out = io.StringIO()
            with patch.object(om_machine_update, 'LOCK', lock), \
                    patch.object(om_orca_update, 'incomplete', return_value=False), \
                    patch.object(om_orca_update, 'installed', return_value={'version': 'v1.4.221'}), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(rel.reconcile_orca_lock(), 'v1.4.221')
                self.assertIsNone(rel.reconcile_orca_lock(), 'already right: nothing written')
            self.assertEqual(json.loads(lock.read_text())['versions']['orca'], 'v1.4.221')
            self.assertIn('it said v1.4.219', out.getvalue())
            with patch.object(om_machine_update, 'LOCK', lock), \
                    patch.object(om_orca_update, 'incomplete', return_value=True), \
                    patch.object(om_orca_update, 'installed', side_effect=AssertionError('read Orca mid-update')):
                self.assertIsNone(rel.reconcile_orca_lock())
            with patch.object(om_machine_update, 'LOCK', lock), \
                    patch.object(om_orca_update, 'incomplete', return_value=False), \
                    patch.object(om_orca_update, 'installed', side_effect=ValueError('layout')):
                self.assertIsNone(rel.reconcile_orca_lock(), 'a problem is skipped, never a failed release')


class PodLockReconcileTests(unittest.TestCase):
    _OS_REL = {'version': '0.6.720', 'commit': 'a' * 40, 'tree': 'b' * 40, 'manifest_digest': 'c' * 64}

    def test_only_the_verified_os_supplied_pod_entry_is_refreshed_and_retry_is_unchanged(self):
        import om_pod_install, om_toolchain
        expected = {'version': '0.6.720', 'bundle_digest': 'a' * 64, 'os_release': dict(self._OS_REL)}
        material = {'version': '0.6.720', 'bundle_digest': 'a' * 64, 'managed_by': 'os', 'os_release': dict(self._OS_REL)}
        original = {'schema_version': 1, 'updated_at': 'then', 'scope': 'all',
                    'versions': {'pod': '0.23.115', 'orca': 'v1.4.223', 'claude': '2.1.295'},
                    'arch_packages': {'git': '1'}}
        with tempfile.TemporaryDirectory() as d:
            lock = pathlib.Path(d) / 'lock.json'
            lock.write_text(json.dumps(original))
            with patch.object(om_machine_update, 'LOCK', lock), \
                    patch.object(om_pod_install, 'verify_release_source', return_value=expected) as verify_rel, \
                    patch.object(om_toolchain, 'pod_material', return_value=material), \
                    patch.object(om_toolchain, 'pins', side_effect=AssertionError('must not read pod pin')), \
                    patch.object(om_toolchain, 'verify_pod_pin', side_effect=AssertionError('must not verify pod pin')), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(rel.reconcile_pod_lock(), '0.6.720')
                after = lock.read_bytes()
                self.assertIsNone(rel.reconcile_pod_lock())
                self.assertEqual(lock.read_bytes(), after)
            verify_rel.assert_called_with(om_kit.INSTALLED)
            self.assertEqual(json.loads(after), dict(original, versions=dict(original['versions'], pod='0.6.720')))
            self.assertIn('bundle bytes verified', out.getvalue())

    def test_changed_standalone_or_unreadable_bundle_never_refreshes_the_snapshot(self):
        import om_pod_install, om_toolchain
        expected = {'version': '0.6.720', 'bundle_digest': 'a' * 64, 'os_release': dict(self._OS_REL)}
        good = {'version': '0.6.720', 'bundle_digest': 'a' * 64, 'managed_by': 'os', 'os_release': dict(self._OS_REL)}
        for material in (dict(good, version='0.6.719'), dict(good, bundle_digest='b' * 64),
                         {'version': '0.6.720', 'bundle_digest': 'a' * 64},
                         dict(good, os_release=dict(self._OS_REL, version='0.6.719')),
                         FileNotFoundError('missing bundle')):
            with self.subTest(material=material), tempfile.TemporaryDirectory() as d:
                lock = pathlib.Path(d) / 'lock.json'
                lock.write_text(json.dumps({'schema_version': 1, 'versions': {'pod': '0.23.115'}}))
                before = lock.read_bytes()
                answer = {'side_effect': material} if isinstance(material, BaseException) else {'return_value': material}
                with patch.object(om_machine_update, 'LOCK', lock), \
                        patch.object(om_pod_install, 'verify_release_source', return_value=expected), \
                        patch.object(om_toolchain, 'pod_material', **answer), \
                        patch.object(rel.lane, 'POD_PLACE_ENABLED', True), \
                        patch.object(rel.lane, 'read_record', return_value=('missing', None)), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertIsNone(rel.reconcile_pod_lock())
                self.assertEqual(lock.read_bytes(), before)
                self.assertIn('Pod machine lock not reconciled', out.getvalue())
                self.assertNotIn('bundle bytes verified', out.getvalue())

    def test_standalone_pod_plain_message_only_when_placement_off_or_waiting_or_unfinished(self):
        import om_pod_install, om_toolchain
        expected = {'version': '0.6.720', 'bundle_digest': 'a' * 64, 'os_release': dict(self._OS_REL)}
        standalone = {'version': '0.23.115', 'bundle_digest': '9' * 64}
        os_mismatch = {'version': '0.6.719', 'bundle_digest': 'b' * 64, 'managed_by': 'os', 'os_release': dict(self._OS_REL)}
        cases = (
            ('placement_off', False, None, ('missing', None), standalone, False, 'placement is off'),
            ('waiting_place_arg', True, 'waiting_place', ('missing', None), standalone, False, 'waiting for placement'),
            ('waiting_place_record', True, None, ('good', {'pod': {'state': 'waiting_place'}}), standalone, False, 'waiting for placement'),
            ('unfinished_arg', True, 'unfinished', ('missing', None), standalone, False, 'placement unfinished'),
            ('unfinished_record', True, None, ('good', {'pod': {'state': 'unfinished'}}), standalone, False, 'placement unfinished'),
            ('placed_but_standalone_still_present', True, 'placed', ('good', {'pod': {'state': 'placed'}}), standalone, True, 'Pod machine lock not reconciled'),
            ('already_current_but_standalone_still_present', True, 'already_current', ('good', {'pod': {'state': 'already_current'}}), standalone, True, 'Pod machine lock not reconciled'),
            ('os_managed_real_mismatch', True, 'placed', ('good', {'pod': {'state': 'placed'}}), os_mismatch, True, 'Pod machine lock not reconciled'),
        )
        for label, enabled, pod_state, rec_res, material, want_warn, phrase in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as d:
                lock = pathlib.Path(d) / 'lock.json'
                lock.write_text(json.dumps({'schema_version': 1, 'versions': {'pod': '0.23.115'}}))
                before = lock.read_bytes()
                with (patch.object(om_machine_update, 'LOCK', lock),
                      patch.object(om_pod_install, 'verify_release_source', return_value=expected),
                      patch.object(om_toolchain, 'pod_material', return_value=material),
                      patch.object(rel.lane, 'POD_PLACE_ENABLED', enabled),
                      patch.object(rel.lane, 'read_record', return_value=rec_res),
                      contextlib.redirect_stdout(io.StringIO()) as out):
                    self.assertIsNone(rel.reconcile_pod_lock(pod_state=pod_state))
                self.assertEqual(lock.read_bytes(), before)
                text = out.getvalue()
                self.assertIn(phrase, text)
                if want_warn:
                    self.assertIn('⚠', text)
                else:
                    self.assertNotIn('⚠', text)
                    self.assertIn('standalone Pod 0.23.115 is still in use', text)

    def test_absent_snapshot_or_missing_pod_entry_never_creates_acceptance(self):
        import om_pod_install, om_toolchain
        with tempfile.TemporaryDirectory() as d:
            lock = pathlib.Path(d) / 'lock.json'
            with patch.object(om_machine_update, 'LOCK', lock), \
                    patch.object(om_pod_install, 'verify_release_source') as verify_rel, \
                    patch.object(om_toolchain, 'pod_material') as inspect:
                self.assertIsNone(rel.reconcile_pod_lock())
                self.assertFalse(lock.exists())
                lock.write_text(json.dumps({'schema_version': 1, 'versions': {'orca': 'v1.4.223'}}))
                self.assertIsNone(rel.reconcile_pod_lock())
                verify_rel.assert_not_called()
                inspect.assert_not_called()


class CoreInvariantTests(unittest.TestCase):
    """Default `update apply` must never call machine maintenance. This is the
    architectural invariant the release lifecycle exists for."""

    def test_dev_release_reports_each_claude_seat_and_warns_on_refusal(self):
        from om_owner_requests import SOCKET

        seats = [{'seat': 'Director', 'passed': True},
                 {'seat': 'os lead', 'passed': False, 'reason': 'process_argv_unreadable'}]
        with Harness(a_plan([SOURCE_CHANGE])) as h, patch.object(rel, '_installer_output_pipe', return_value=None), \
                patch('om_telegram_relay.exchange', return_value={
                'ok': True, 'inventory_complete': True, 'seats': seats}) as exchange:
            self.assertEqual(rel.apply('dev'), 0)
            tx = h.tx()
        self.assertEqual(exchange.call_args.args, (SOCKET, {'v': 1, 'op': 'roles.admission-check'}))
        self.assertEqual(tx['status'], 'complete')
        self.assertEqual(tx['seat_admission']['seats'], seats)
        self.assertIn('Director: PASS', h.text())
        self.assertIn('os lead: REFUSED (process command line could not be read)', h.text())
        self.assertIn('SEAT ADMISSION INCOMPLETE', h.text())
        self.assertIn('omctl tasks operation capabilities', h.text())

    def test_unavailable_seat_check_warns(self):
        with Harness(a_plan([SOURCE_CHANGE])) as h, patch('om_telegram_relay.exchange', side_effect=TimeoutError):
            self.assertEqual(rel.apply('dev'), 0)
            self.assertFalse(h.tx()['seat_admission']['inventory_complete'])
        self.assertIn('SEAT ADMISSION INCOMPLETE', h.text())

    def test_release_seat_peer_pin_is_only_published_during_the_check(self):
        pin = {'pid': os.getpid(), 'start_ticks': '550', 'boot_id': 'aaaaaaaa-1111-4111-8111-111111111111'}
        result = {'inventory_complete': True, 'seats': []}
        for failure in (None, RuntimeError('seat observation interrupted')):
            with self.subTest(failure=bool(failure)), Harness(a_plan([SOURCE_CHANGE])) as h:
                def check_live_pin():
                    record = h.tx()
                    self.assertEqual(record['phase'], 'record')
                    self.assertEqual(record['status'], 'running')
                    self.assertEqual(record['seat_admission_peer'], pin)
                    if failure is not None:
                        raise failure
                    return result

                with (patch('om_roles_thin.process_stat', return_value={'start_ticks': pin['start_ticks']}),
                      patch.object(om_core, 'boot_id', return_value=pin['boot_id']),
                      patch.object(rel, 'check_seat_admission', side_effect=check_live_pin)):
                    if failure is None:
                        self.assertEqual(rel.apply('dev'), 0)
                        self.assertEqual(h.tx()['seat_admission'], result)
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'seat observation interrupted'):
                            rel.apply('dev')
                self.assertIsNone(h.tx()['seat_admission_peer'])

    def test_seat_check_refuses_unrecognized_reason(self):
        with patch('om_telegram_relay.exchange', return_value={
                'ok': True, 'inventory_complete': True, 'seats': [
                    {'seat': 'demo-app lead', 'passed': False, 'reason': 'unexpected response text'},
                ]}):
            self.assertEqual(rel.check_seat_admission(), {'inventory_complete': False, 'seats': []})

    def test_seat_check_sends_only_the_pinned_output_pipe(self):
        from om_owner_requests import SOCKET

        response = {'ok': True, 'inventory_complete': True, 'seats': []}
        with (patch.object(rel, '_installer_output_pipe', return_value=[1, 140]),
              patch('om_telegram_relay.exchange', return_value=response) as exchange):
            self.assertEqual(rel.check_seat_admission(), {'inventory_complete': True, 'seats': []})
        exchange.assert_called_once_with(SOCKET, {'v': 1, 'op': 'roles.admission-check', 'output_pipe': [1, 140]},
                                         timeout=60)

    def test_admission_pipe_proof_requires_the_requested_endpoint_direction(self):
        from om_owner_requests import output_pipe_identity

        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        descriptors = pathlib.Path('/proc/self/fd')
        read_end, write_end = descriptors / str(reader), descriptors / str(writer)
        pipe = output_pipe_identity(read_end, writable=False)
        self.assertIsNotNone(pipe)
        self.assertEqual(output_pipe_identity(write_end, writable=True), pipe)
        self.assertIsNone(output_pipe_identity(read_end, writable=True))
        self.assertIsNone(output_pipe_identity(write_end, writable=False))

    def test_default_apply_never_runs_maintenance_pacman_tools_or_orca_update(self):
        # Amended deliberately in 2.23.0 (os#48): a release now *stages* a changed
        # Hermes pin. Staging builds side by side and starts, stops or restarts nothing; only
        # sudo omctl host hermes restart apply (or --system) activates. The scan now reads
        # the whole argv, because a wrapper such as runuser puts the real program later.
        # An unrelated source promotion leaves a running, current Telegram relay alone.
        with Harness(a_plan([SOURCE_CHANGE, POLICY_CHANGE]), real_hermes=True, relay=RELAY_RUNNING) as h:
            h.start_relay()
            code = rel.apply('dev')
        self.assertEqual(code, 0)
        h.mocks['reconcile_pod_lock'].assert_called_once_with()
        for name in ('om_machine_update.apply', 'om_machine_update.plan', 'om_orca_update.apply'):
            self.assertFalse(h.mocks[name].called, name + ' must not be reached')
        self.assertFalse(h.mocks['activate_now'].called)
        forbidden = ('pacman', 'npm', 'bash', 'curl', 'uv')
        restarts = []
        for who, argv in h.argv:
            self.assertFalse(set(argv) & set(forbidden), argv)
            for verb, word in zip(argv, argv[1:]):
                if verb == 'systemctl' and word in ('start', 'stop', 'restart', 'try-restart', 'reload-or-restart',
                                                    'try-reload-or-restart', 'kill', 'reboot'):
                    restarts.append(argv)
        self.assertEqual(restarts, [])
        self.assertEqual(h.mocks['hermes.stage'].call_count, 1, 'a release stages Hermes once')
        self.assertFalse(h.mocks['hermes.activate'].called, 'a release never activates Hermes')
        self.assertEqual(h.tx()['hermes']['state'], 'staged')
        self.assertIn('HERMES ACTIVATION PENDING', h.text())
        self.assertIn('sudo omctl host hermes restart apply', h.text())
        self.assertEqual(h.tx()['status'], 'complete'); self.assertIsNone(h.tx()['maintenance'])

    def test_missing_runs_after_a_complete_release_and_only_when_asked(self):
        order = []
        with Harness(a_plan([SOURCE_CHANGE])) as h, \
             patch.object(om_machine_update, 'apply_missing',
                          side_effect=lambda kit, role: order.append((h.tx()['status'], role)) or 1) as apply_missing:
            self.assertEqual(rel.apply('dev'), 0)
            self.assertFalse(apply_missing.called, 'a plain release installs nothing missing')
            code = rel.apply('dev', missing=True)
        self.assertEqual(order, [('complete', 'dev')], 'after the release, so its pins and installers are the installed ones')
        self.assertEqual(code, 1, 'a blocked component fails the run')
        self.assertFalse(h.mocks['om_machine_update.apply'].called, '--missing is never the full maintenance')

    def test_a_failed_hermes_stage_leaves_the_release_complete_and_says_so(self):
        with Harness(a_plan([SOURCE_CHANGE]), real_hermes=True) as h:
            h.mocks['hermes.stage'].side_effect = ValueError('The Hermes build failed (exit 3)')
            code = rel.apply('dev')
        self.assertEqual(code, 0)
        self.assertEqual(h.tx()['status'], 'complete')
        self.assertEqual(h.tx()['hermes']['state'], 'failed')
        self.assertIn('stage FAILED', h.text())
        self.assertRegex(h.text(), r'Update Hermes \(release staging\) · start\nUpdate Hermes \(release staging\) · failed · \d+\.\d s')
        self.assertEqual([p['status'] for p in h.tx()['phases'] if p['name'] == 'hermes-stage'], ['warning'])

    def test_blocked_hermes_stage_reports_the_node_refusal_even_when_its_source_changed(self):
        source = rel.Change(rel.SOURCE, 'lib/om_hermes_update.py', 'rewrite')
        refusal = 'Upstream v0.23.6 requires node >=26; the build runs node 24.22.3'
        with Harness(a_plan([source]), real_hermes=True) as h:
            h.mocks['hermes.stage'].return_value = {'state': 'blocked', 'pending': False, 'detail': refusal}
            code = rel.apply('dev')
        self.assertEqual(code, 0)
        self.assertEqual(h.tx()['status'], 'complete')
        hermes = h.tx()['hermes']
        self.assertEqual((hermes['state'], hermes['pending'], hermes['detail']), ('blocked', False, refusal))
        self.assertIn('OM Hermes        BLOCKED (' + refusal + ')', h.text())
        self.assertNotIn('HERMES ACTIVATION PENDING', h.text())
        self.assertNotIn(rel.HERMES_RESTART, h.text())

    def test_current_hermes_still_reports_a_restart_for_changed_source(self):
        source = rel.Change(rel.SOURCE, 'lib/om_hermes_update.py', 'rewrite')
        with Harness(a_plan([source]), real_hermes=True) as h:
            h.mocks['hermes.stage'].return_value = {'state': 'current', 'pending': False}
            code = rel.apply('dev')
        self.assertEqual(code, 0)
        self.assertEqual(h.tx()['hermes']['state'], 'current')
        self.assertTrue(h.tx()['hermes']['pending'])
        self.assertIn(source.subject, h.tx()['hermes']['detail'])
        self.assertIn('HERMES ACTIVATION PENDING', h.text())
        self.assertIn(rel.HERMES_RESTART, h.text())

    def test_non_hermes_and_policy_doc_changes_do_not_trigger_hermes_activation_pending(self):
        changes = [
            rel.Change(rel.SOURCE, 'lib/om_monitor.py', 'rewrite'),
            rel.Change(rel.SOURCE, 'docs/run/ADMIN.md', 'rewrite'),
            rel.Change(rel.SOURCE, 'docs/agents/ROLES.md', 'rewrite'),
            rel.Change(rel.SOURCE, 'docs/agents/HERMES.md', 'rewrite'),
        ]
        with Harness(a_plan(changes), real_hermes=True) as h:
            h.mocks['hermes.stage'].return_value = {'state': 'current', 'pending': False,
                                                    'identity': 'v1.0.6+bfc3c81caa28',
                                                    'detail': 'installed release matches the reviewed pin'}
            code = rel.apply('dev')
        self.assertEqual(code, 0)
        self.assertEqual(h.tx()['hermes']['state'], 'current')
        self.assertFalse(h.tx()['hermes']['pending'])
        self.assertNotIn('HERMES ACTIVATION PENDING', h.text())
        self.assertNotIn(rel.HERMES_RESTART, h.text())
        self.assertNotIn('om-hermes.service', rel._service_inputs('dev', [c.subject for c in changes]))

    def test_only_the_hermes_build_spells_the_python_and_node_installs(self):
        sources = [p for base in ('kit/lib', 'kit/bin') for p in (ROOT / base).rglob('*')
                   if p.is_file() and '__pycache__' not in p.parts]
        spelled = sorted(str(p.relative_to(ROOT)) for p in sources
                         if 'uv sync' in p.read_text() or 'npm ci' in p.read_text())
        self.assertEqual(spelled, ['kit/bin/om-hermes-build'])
        self.assertIn('bin/om-hermes-build', inst.source_files(ROOT / 'kit'))
        callers = sorted(p.name for p in (ROOT / 'kit/lib').glob('*.py')
                         if 'bin/om-hermes-build' in p.read_text())
        self.assertEqual(callers, ['om_hermes_update.py', 'om_install.py'])
        installer = (ROOT / 'kit/lib/om_install.py').read_text()
        self.assertEqual(installer.count('bin/om-hermes-build'), 1)
        self.assertIn('bin/om-hermes-build', __import__('om_install').HERMES_AFFECTING)

    def test_no_module_but_the_maintenance_composer_spells_the_package_transaction(self):
        hits = [p for p in (ROOT / 'kit/lib').rglob('*.py') if "['pacman'" in p.read_text()]
        # om_install holds the foundation
        # bootstrap transaction and the read-only pacman -T probe the plan may use.
        # Isolated metadata refresh is print-only; the actual transaction stays in the composer.
        self.assertEqual(sorted(p.name for p in hits), ['om_install.py', 'om_machine_update.py', 'om_maintenance_inputs.py'])
        import re
        spelled = re.findall(r"\['pacman'[^\]]*\]", (ROOT / 'kit/lib/om_maintenance_inputs.py').read_text())
        self.assertEqual(set(spelled), {"['pacman', '-Syup', '--needed', '--noconfirm', '--noprogressbar', '--dbpath', str(db),\n"
                                       "                   '--logfile', '/dev/null', '--print-format', '%n\\t%v\\t%h', *packages]"})
        for rel in ('om_release.py', 'om_kit.py'):
            self.assertNotIn("['pacman'", (ROOT / 'kit/lib' / rel).read_text(), rel + ' never invokes pacman')

    def test_maintenance_runs_after_an_accepted_release_record(self):
        for scope in ({om_machine_update.SYSTEM}, {om_machine_update.ORCA}, om_machine_update.ALL):
            order = []
            with self.subTest(sorted(scope)), \
                    Harness(a_plan([SOURCE_CHANGE], maintenance=RESOLVED, scope=scope)) as h:
                h.mocks['sync_source'].side_effect = lambda role, **kw: order.append('promote')
                h.mocks['om_machine_update.apply'].side_effect = \
                    lambda kit, role, resolved, selected: order.append(('maintain', h.tx()['status'], selected))
                rel.apply('dev', scope=frozenset(scope))
                self.assertEqual(order, ['promote', ('maintain', 'complete', frozenset(scope))],
                                 'the scope reaches the machine update unchanged')
                self.assertEqual(h.tx()['maintenance'], 'accepted')
                self.assertEqual(h.tx()['maintenance_scope'], om_machine_update.scope_name(scope))
                self.assertFalse(h.mocks['om_machine_update.plan'].called,
                                 'the plan already resolved the maintenance targets')
                self.assertNotIn('No changes made.', h.text(), 'apply prints the plan without its read-only footer')

    def test_an_unresolved_part_is_looked_up_again_strictly_for_that_scope(self):
        blocked = dict(RESOLVED, blocked={'orca': 'Orca latest update blocked: x'})
        with Harness(a_plan([SOURCE_CHANGE], maintenance=blocked, scope={om_machine_update.ORCA})) as h:
            h.mocks['om_machine_update.plan'].return_value = RESOLVED
            rel.apply('dev', scope=frozenset({om_machine_update.ORCA}))
        self.assertEqual(h.mocks['om_machine_update.plan'].call_args.kwargs,
                         {'strict': True, 'scope': frozenset({om_machine_update.ORCA})})

    def test_maintenance_failure_is_recorded_after_a_kept_release(self):
        with Harness(a_plan([SOURCE_CHANGE], maintenance=RESOLVED, scope=om_machine_update.ALL)) as h:
            h.mocks['om_machine_update.apply'].side_effect = ValueError('pacman refused')
            with self.assertRaises(ValueError):
                rel.apply('dev', scope=om_machine_update.ALL)
            tx = h.tx()
        self.assertEqual(tx['maintenance'], 'failed'); self.assertEqual(tx['phase'], 'maintenance')
        self.assertTrue(h.mocks['sync_source'].called, 'the release itself stayed installed')

    def test_failed_release_verification_prevents_maintenance(self):
        for flag in ('--system', '--orca', '--all'):
            with self.subTest(flag), patch.object(inst, 'verified_source', return_value=False), \
                 patch.object(inst, 'pull_checkout', return_value=False), \
                 patch.object(rel, 'apply') as apply_, patch.object(om_machine_update, 'apply') as maint, \
                 contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(ValueError):
                    om_kit.update_main(['apply', flag, '--no-pull'], here=ROOT / 'kit')
            apply_.assert_not_called(); maint.assert_not_called()

    def test_source_unchanged_skips_promotion(self):
        with Harness(a_plan([], installed='2.16.0')) as h:
            rel.apply('dev')
        self.assertFalse(h.mocks['sync_source'].called)
        h.mocks['sync_release_identity'].assert_called_once_with('dev', orca_recovery=False)
        self.assertEqual([p['status'] for p in h.tx()['phases'] if p['name'] == 'promote-source'], ['skipped'])
        self.assertIn('Update complete', h.text())

    def test_identity_only_apply_keeps_orca_and_maintenance_unchanged(self):
        with Harness(a_plan([])) as h:
            h.mocks['sync_release_identity'].return_value = True
            self.assertEqual(rel.apply('dev'), 0)
        h.mocks['sync_source'].assert_not_called()
        for name in ('stage', 'activate_now', 'om_machine_update.apply', 'om_orca_update.apply'):
            h.mocks[name].assert_not_called()
        self.assertEqual(h.tx()['phases'][1]['status'], 'done')
        self.assertIn('unchanged installed source retained', h.tx()['phases'][1]['detail'])




class OrcaRecoveryInstallTests(unittest.TestCase):
    """2026-10-06 live: a stuck Orca update (rollback-failed) refused every release, including the one that
    fixes the updater. A release that leaves Orca's runtime policy as it is now installs first."""

    def test_a_policy_neutral_release_installs_during_a_stuck_update_and_says_recovery_is_owed(self):
        with Harness(a_plan([SOURCE_CHANGE])) as h:
            h.orca_incomplete.return_value = True
            self.assertEqual(rel.apply('dev'), 0)
        self.assertFalse(h.lifecycle_guard.called, 'the stuck transaction does not lock the fix out')
        self.assertIn('An Orca update is incomplete', h.text())
        self.assertIn('update-recover apply', h.text())
        self.assertEqual(h.mocks['sync_source'].call_args.kwargs, {'orca_recovery': True})

    def test_a_release_that_changes_orca_policy_or_runs_maintenance_still_waits(self):
        for plan, scope in ((a_plan([SOURCE_CHANGE, POLICY_CHANGE]), frozenset()),
                            (a_plan([SOURCE_CHANGE]), frozenset({'system'}))):
            with self.subTest(scope=scope), Harness(plan) as h:
                h.orca_incomplete.return_value = True
                with self.assertRaisesRegex(ValueError, 'recover Orca first'):
                    rel.apply('dev', scope=scope)
                self.assertFalse(h.mocks['sync_source'].called, 'nothing was installed')


class PolicyStagingTests(unittest.TestCase):
    """Mocked. The release stages Orca policy; it never restarts the service."""

    def test_running_orca_gets_staged_policy_not_a_restart(self):
        with Harness(a_plan([POLICY_CHANGE], orca_active=True), pending={'generation': 'gen1'}) as h:
            rel.apply('dev')
        self.assertTrue(h.mocks['stage'].called); self.assertFalse(h.mocks['reconcile'].called)
        self.assertTrue(h.tx()['runtime_policy_staged']); self.assertTrue(h.tx()['pending_activation'])
        self.assertIn('ORCA ACTIVATION PENDING', h.text()); self.assertIn('activate apply', h.text())
        self.assertNotIn('restart', h.text().lower().replace('restart during apply', ''))

    def test_stopped_orca_is_reconciled_without_a_start(self):
        with Harness(a_plan([POLICY_CHANGE], orca_active=False)) as h:
            rel.apply('dev')
        h.mocks['reconcile'].assert_called_once_with(apply=True); self.assertFalse(h.mocks['stage'].called)
        self.assertFalse(h.mocks['activate_now'].called)

    def test_registry_before_reconciliation_is_adopted_before_staging(self):
        previous={'repos':['demo'],'writable_profiles':['.cache']}
        changed={'repos':['demo','added'],'writable_profiles':['.cache','evidence']}
        for active in (False,True):
            events=[]
            with self.subTest(active=active),Harness(a_plan([POLICY_CHANGE],orca_active=active)) as h:
                rel.CONFIG.write_text(json.dumps(previous))
                def reconcile(role):
                    events.append('reconcile');rel.CONFIG.write_text(json.dumps(changed))
                h.mocks['reconcile_config'].side_effect=reconcile
                with patch.object(om_orca,'remember_legacy_project_policy',side_effect=lambda cfg:events.append(('adopt',cfg))):
                    rel.apply('dev')
                self.assertEqual(events,[('adopt',previous),'reconcile'])
                if active:h.mocks['stage'].assert_called_once_with()
                else:h.mocks['reconcile'].assert_called_once_with(apply=True)

    def test_drifted_generated_policy_is_reconciled_by_the_release(self):
        with Harness(a_plan([], policy={'state': 'DRIFT'}, orca_active=True)) as h:
            rel.apply('dev')
        self.assertTrue(h.mocks['stage'].called)

    def test_unchanged_policy_is_left_alone(self):
        with Harness(a_plan([SOURCE_CHANGE])) as h:
            rel.CONFIG.write_text('{"repos":["demo"],"writable_profiles":[]}')
            with patch.object(om_orca,'remember_legacy_project_policy') as adopt:
                rel.apply('dev')
            adopt.assert_not_called()
        self.assertFalse(h.mocks['stage'].called); self.assertFalse(h.mocks['reconcile'].called)
        self.assertFalse(h.tx()['runtime_policy_staged'])



class UnknownActivationStateTests(unittest.TestCase):
    """#322/#323 S1: an unreadable or malformed pending-activation marker after a fully applied update is
    reported as unknown, with rc 1 (warning/partial) and its readback; never a failed transaction and never
    'nothing pending'. A known pending marker and an absent one keep today's behaviour."""
    REAL_PENDING = staticmethod(om_orca.pending)

    def run_with_marker(self, content=None, error=None):
        import test_orca_maintenance as maintenance
        with tempfile.TemporaryDirectory() as folder:
            marker = pathlib.Path(folder) / 'orca-pending.json'
            if content is not None:
                marker.write_text(content)
            with Harness(a_plan([POLICY_CHANGE], orca_active=True)) as h, \
                    patch.object(om_orca, 'PENDING', marker), patch.object(om_orca, 'pending', self.REAL_PENDING), \
                    (maintenance.fail_path(marker, error) if error else contextlib.nullcontext()):
                code = rel.apply('dev')
            return code, h

    def test_an_unknown_marker_is_applied_warned_and_exits_one(self):
        import test_orca_maintenance as maintenance
        for name, content, error in (('unreadable', '{"generation": "g"}', maintenance.EACCES),
                                     ('malformed', '{"generation":', None), ('empty object', '{}', None)):
            with self.subTest(name):
                code, h = self.run_with_marker(content, error)
                self.assertEqual(code, 1)
                self.assertEqual(h.tx()['status'], 'complete', 'the applied update is never recorded failed')
                self.assertFalse(h.tx()['pending_activation'])
                self.assertTrue(h.tx()['pending_activation_unknown'])
                self.assertIn('ORCA ACTIVATION STATE UNKNOWN', h.text())
                self.assertIn('sudo omctl host orca status --json', h.text())
                self.assertNotIn('Update complete', h.text())

    def test_the_post_maintenance_line_names_an_unknown_state_too(self):
        # R7 (B14-5/D13-A09): the second S1 observation (after maintenance) carries the same named header.
        line = rel.maintenance_done_line(types.SimpleNamespace(pending_activation=False, pending_activation_unknown=True))
        self.assertIn('ORCA ACTIVATION STATE UNKNOWN', line)
        self.assertIn('sudo omctl host orca status --json', line)
        self.assertNotIn('ORCA ACTIVATION STATE UNKNOWN', rel.maintenance_done_line(
            types.SimpleNamespace(pending_activation=True, pending_activation_unknown=False)))

    def test_a_known_or_absent_marker_keeps_todays_report(self):
        code, h = self.run_with_marker('{"generation": "gen1", "staged_at": "2026-11-05T00:00:00"}')
        self.assertTrue(h.tx()['pending_activation'])
        self.assertFalse(h.tx().get('pending_activation_unknown'))
        self.assertIn('ORCA ACTIVATION PENDING', h.text())
        self.assertNotIn('STATE UNKNOWN', h.text())
        code, h = self.run_with_marker(None)
        self.assertFalse(h.tx()['pending_activation'])
        self.assertFalse(h.tx().get('pending_activation_unknown'))
        self.assertNotIn('ORCA ACTIVATION', h.text())    # neither warning header (the plan's policy line is unrelated)


class WorkspaceIntegrationTests(unittest.TestCase):
    def misplaced(self):
        return contract.finding('misplaced-worktree', 'FAIL', '/home/j3w1/x', '/home/j3w1/x')

    def test_source_only_release_ignores_unrelated_workspace_failures(self):
        with Harness(a_plan([SOURCE_CHANGE], findings=[self.misplaced()])) as h:
            self.assertEqual(rel.apply('dev'), 0)
        self.assertTrue(h.mocks['sync_source'].called)
        self.assertEqual(h.tx()['workspace_preflight']['blocking'], [])

    def test_policy_change_is_refused_before_promotion_when_authority_is_mutable(self):
        bad = contract.finding('mutable-authority', 'FAIL', '/etc/om/AGENTS.md', '/etc/om/AGENTS.md')
        with Harness(a_plan([SOURCE_CHANGE, POLICY_CHANGE], findings=[bad])) as h:
            with self.assertRaises(model.Refused):
                rel.apply('dev')
        self.assertFalse(h.mocks['sync_source'].called, 'nothing promoted')
        self.assertEqual(h.tx()['status'], 'refused'); self.assertEqual(h.tx()['workspace_preflight']['blocking'], ['mutable-authority'])
        self.assertIn('RELEASE UPDATE BLOCKED', h.text()); self.assertIn('workspace_policy_generation', h.text())

    def test_a_misplaced_worktree_does_not_block_a_policy_reconcile(self):
        drift = rel.Change(rel.RUNTIME_POLICY, 'orca-serve.service.d', 'reconcile', '', ('workspace_policy_reconcile',))
        with Harness(a_plan([drift], findings=[self.misplaced()])) as h:
            self.assertEqual(rel.apply('dev'), 0)
        self.assertTrue(h.mocks['stage'].called)

    def test_pending_activation_is_not_a_blocker(self):
        pend = contract.finding('orca-policy-activation', 'WARN', 'pending')
        with Harness(a_plan([POLICY_CHANGE], findings=[pend])) as h:
            self.assertEqual(rel.apply('dev'), 0)


class PasswordManagerMigrateTests(unittest.TestCase):
    """rel.migrate_password_manager on dev (PES #149): the relay's confirmation socket where the broker's is enabled,
    then adoption when the Password Manager is bound and no store exists. Everything it reads is mocked here."""

    BOUND = {'schema_version': 4, 'password_manager': {'project_id': '00000000-0000-0000-0000-0000000000a7',
                                                       'environments': ['prod', 'dev']}}

    class Store:
        def __init__(self, initialized=False, states=None):
            self.started, self.states = initialized, states or {}

        def initialized(self):
            return self.started

        def body(self):
            if not self.started:
                raise AssertionError('no store')
            return {'partitions': {p: {'adoption': {'state': s, 'adopted': 2 if s == 'complete' else 1,
                                                     'failed': [] if s == 'complete' else [{'path': '/x/', 'reason': 'rate_limited'}]}}
                                   for p, s in self.states.items()}}

    def migrate(self, catalog, store, *, enabled=(0, 0), started=0, adopt=None):
        calls = []

        def run(argv, timeout=20):
            calls.append(argv)
            if argv[1] == 'is-enabled':
                return (enabled[0] if 'broker' in argv[-1] else enabled[1]), ''
            if argv[1] == 'start':
                if started == 0 and adopt:
                    store.started, store.states = True, adopt
                return started, ''
            return 0, ''
        return rel.migrate_password_manager(catalog=catalog, store=store, run=run), calls

    def test_nothing_to_do_is_none(self):
        for catalog in ({}, {'schema_version': 3}, {'schema_version': 4}, {'schema_version': 5}):
            result, calls = self.migrate(catalog, self.Store())
            self.assertIsNone(result)
            self.assertNotIn(['systemctl', 'start', 'om-pm-adopt.service'], calls)
        result, calls = self.migrate(self.BOUND, self.Store(initialized=True, states={'prod': 'complete'}))
        self.assertIsNone(result, 'an existing store is never adopted into by the release')
        self.assertNotIn(['systemctl', 'start', 'om-pm-adopt.service'], calls)

    def test_bound_without_a_store_adopts_and_reports_counts(self):
        result, calls = self.migrate(self.BOUND, self.Store(), adopt={'prod': 'complete', 'dev': 'complete'})
        self.assertEqual(result, ('done', 'password manager adopted: prod complete (2 adopted, 0 not adopted), '
                                          'dev complete (2 adopted, 0 not adopted)'))
        self.assertIn(['systemctl', 'start', 'om-pm-adopt.service'], calls)
        result, _ = self.migrate(self.BOUND, self.Store(), adopt={'prod': 'incomplete', 'dev': 'complete'})
        self.assertEqual(result[0], 'warning')
        self.assertIn('prod incomplete (1 adopted, 1 not adopted)', result[1])
        self.assertIn('sudo omctl secrets adopt apply', result[1])
        result, _ = self.migrate(self.BOUND, self.Store(), started=3)
        self.assertEqual(result, ('warning', 'password manager adoption did not run (exit 3): '
                                             'sudo omctl secrets adopt apply'))

    def test_schema_four_and_five_preserve_adoption_and_existing_store(self):
        for schema in (4, 5):
            bound = dict(self.BOUND, schema_version=schema)
            with self.subTest(schema=schema):
                result, calls = self.migrate(bound, self.Store(), adopt={'prod': 'complete', 'dev': 'complete'})
                self.assertEqual(result[0], 'done')
                self.assertIn('password manager adopted:', result[1])
                self.assertEqual(calls.count(['systemctl', 'start', 'om-pm-adopt.service']), 1)
                store = self.Store(initialized=True)
                result, calls = self.migrate(bound, store)
                self.assertIsNone(result)
                self.assertNotIn(['systemctl', 'start', 'om-pm-adopt.service'], calls)
                store = self.Store()
                result, calls = self.migrate({'schema_version': schema, 'password_manager': None}, store)
                self.assertIsNone(result)
                self.assertFalse(store.started)
                self.assertNotIn(['systemctl', 'start', 'om-pm-adopt.service'], calls)

    def test_an_existing_store_gets_its_waiting_notes_synced_never_adopted(self):
        for left in (0, 1):
            with self.subTest(left=left):
                store, passes = self.Store(initialized=True), []

                def body():
                    waiting = left if passes else 2
                    return {'partitions': {'prod': {'accounts': {str(i): {
                        'id': str(i), 'note': 'n', 'sync': {'marked': True, 'remote': None if i < waiting else {
                            'path': '/a/b/c/', 'note': {'id': 'x', 'version': 1}}}} for i in range(3)}}}}
                store.body = body

                def run(argv, timeout=20):
                    if argv[-1] == 'sync-notes':
                        passes.append(argv)
                    self.assertNotIn('om-pm-adopt.service', argv)
                    return 0, ''
                state, text = rel.migrate_password_manager(catalog=self.BOUND, store=store, run=run)
                self.assertEqual((len(passes), state), (1, 'warning' if left else 'done'))
                self.assertIn(str(2 - left) + ' note(s) synced to Infisical', text)

    def test_the_relay_socket_follows_the_broker_socket(self):
        result, calls = self.migrate({}, self.Store(), enabled=(0, 1))
        self.assertIn(['systemctl', 'enable', '--now', 'om-secrets-relay.socket'], calls)
        self.assertEqual(result, ('done', 'password manager: relay confirmation socket enabled'))
        for enabled in ((1, 1), (0, 0)):
            result, calls = self.migrate({}, self.Store(), enabled=enabled)
            self.assertNotIn(['systemctl', 'enable', '--now', 'om-secrets-relay.socket'], calls)

    def test_a_failure_is_a_warning_without_values(self):
        class Broken(self.Store):
            def initialized(self):
                raise PermissionError('store.json: permission denied (synthetic-sentinel-value-7Q)')
        result, _ = self.migrate(self.BOUND, Broken())
        self.assertEqual(result[0], 'warning')
        self.assertTrue(result[1].startswith('password manager adoption: PermissionError'))


class CertWindowGuardMigrateTests(unittest.TestCase):
    """rel.migrate_cert_window_guard on dev (PES #149 PR B review B6): where OM Browser is set up, the certificate
    window's guard is enabled and restarted by every release; elsewhere nothing happens."""

    def migrate(self, *, browser=0, fail=None):
        calls = []

        def run(argv, timeout=20):
            calls.append(argv)
            if argv[1] == 'is-enabled':
                return browser, ''
            return (1 if argv[1] == fail else 0), ''
        return rel.migrate_cert_window_guard(run=run), calls

    def test_a_set_up_browser_gets_its_guard_running(self):
        result, calls = self.migrate()
        self.assertEqual(result, ('done', 'certificate window guard running'))
        self.assertEqual(calls[1:], [['systemctl', 'enable', rel.CERT_WINDOW_GUARD],
                                     ['systemctl', 'restart', rel.CERT_WINDOW_GUARD]])

    def test_no_browser_no_guard_and_a_failure_is_a_warning(self):
        result, calls = self.migrate(browser=1)
        self.assertIsNone(result)
        self.assertEqual(len(calls), 1)
        for step in ('enable', 'restart'):
            with self.subTest(step):
                result, _ = self.migrate(fail=step)
                self.assertEqual(result[0], 'warning')
                self.assertIn('sudo systemctl enable --now ' + rel.CERT_WINDOW_GUARD, result[1])


class BrowserDownloadCapReleaseTests(unittest.TestCase):
    """Ordinary release updates (#681 rollout correction): stage definitions without migrating or
    touching Downloads, keep unmigrated restarts working, and warn only when committed/unsafe cap
    state blocks restart."""

    def test_ordinary_dev_apply_never_migrates_or_touches_downloads(self):
        import om_browser_download_cap as cap
        self.assertFalse(hasattr(rel, 'migrate_browser_download_cap'),
                         'ordinary release must not carry automatic download-cap migration')
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            downloads = root / 'Downloads/om-browser'
            downloads.mkdir(parents=True)
            (downloads / 'keep.txt').write_bytes(b'owner-file')
            state_path = root / 'etc/om/browser-download-cap.json'
            dropins = (
                root / 'etc/systemd/system/om-browser.service.d/om-download-cap.conf',
                root / 'etc/systemd/system/om-browser-controller.service.d/om-download-cap.conf',
            )
            for role in ('dev',):
                plan_obj = rel.ReleasePlan(
                    role, '2.15.1', '2.16.0', 'abc123', [SOURCE_CHANGE], [], role == 'dev',
                    {'state': 'CURRENT'}, [], None,
                )
                with self.subTest(role=role), \
                        patch.object(cap, 'ensure_migrated', side_effect=AssertionError('apply must never migrate')), \
                        patch.object(cap, 'STATE_PATH', state_path), \
                        patch.object(cap, 'DROPIN_PATHS', dropins), \
                        Harness(plan_obj) as h:
                    self.assertEqual(rel.apply(role), 0)
                    tx = h.tx()
                    phase = next(ph for ph in tx['phases'] if ph['name'] == 'admin-migrate')
                    self.assertNotIn('download staging', str(phase.get('detail') or ''))
                    self.assertNotIn(cap.MOUNT_UNIT, (phase.get('effect') or {}).get('restarted_units') or [])
                    self.assertFalse(state_path.exists())
                    for dp in dropins:
                        self.assertFalse(dp.exists())
                    self.assertEqual((downloads / 'keep.txt').read_bytes(), b'owner-file')

    def test_download_cap_module_restarts_main_browser_and_controller_only(self):
        with patch.object(rel, 'browser_running', return_value=list(rel.BROWSER_UNITS)), \
                patch.object(rel, 'browser_download_cap_blocks_restart', return_value=False):
            main_r = rel.browser_restart(['lib/om_browser_download_cap.py'], instances.MAIN)
        self.assertEqual(main_r['units'], ['om-browser.service', 'om-browser-controller.service'])
        self.assertFalse(main_r.get('download_cap_blocked'))

    def test_unmigrated_host_upgrade_does_not_block_routine_main_restart(self):
        import om_browser_download_cap as cap
        uid = os.getuid()
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            mp = root / 'home/j3w1/Downloads/om-browser'
            mp.mkdir(parents=True)
            (mp / 'existing.pdf').write_bytes(b'uncapped-download')
            img = root / 'home/.om-browser-downloads/downloads.img'
            sp = root / 'etc/om/browser-download-cap.json'
            dps = (
                root / 'etc/systemd/system/om-browser.service.d/om-download-cap.conf',
                root / 'etc/systemd/system/om-browser-controller.service.d/om-download-cap.conf',
            )
            real_summary = cap.status_summary
            with patch.object(
                cap, 'status_summary',
                side_effect=lambda **kw: real_summary(
                    mountpoint=mp, image_path=img, state_path=sp, dropin_paths=dps,
                    trusted_uid=uid, boundary=root, privileged=True,
                ),
            ):
                self.assertFalse(rel.browser_download_cap_blocks_restart())
                cap_change = rel.Change(rel.SOURCE, 'lib/om_browser_download_cap.py', 'rewrite')
                with Harness(a_plan([cap_change])) as h, \
                        patch.object(rel, 'browser_running',
                                     return_value=['om-browser.service', 'om-browser-controller.service']):
                    h.mocks['download_cap_blocks_restart'].side_effect = (
                        lambda: bool(cap.status_summary().get('activated')) and not bool(cap.status_summary().get('ok'))
                    )
                    self.assertEqual(rel.apply('dev'), 0)
                    out = h.text()
            self.assertIn('  sudo systemctl try-restart om-browser.service om-browser-controller.service', out)
            self.assertNotIn('do not run a routine', out)
            self.assertEqual((mp / 'existing.pdf').read_bytes(), b'uncapped-download')

    def test_pending_restart_guidance_warns_only_when_committed_or_unsafe_cap_blocks_restart(self):
        import om_browser_download_cap as cap
        with patch.object(rel, 'browser_running', return_value=list(rel.BROWSER_UNITS)), \
                patch.object(rel, 'browser_download_cap_blocks_restart', return_value=True):
            main_r = rel.browser_restart(['lib/om_browser_download_cap.py'], instances.MAIN)
            tls_r = rel.browser_restart(['lib/om_browser_tls.py'], instances.MAIN)
        self.assertTrue(main_r['download_cap_blocked'])
        self.assertIn('committed 2 GB download staging mount is not verified', main_r['detail'])
        self.assertIn(cap.QUIET_PLAN_COMMAND, main_r['detail'])
        self.assertIn(cap.QUIET_MIGRATE_COMMAND, main_r['detail'])
        self.assertFalse(tls_r.get('download_cap_blocked'), 'TLS unit does not depend on the download mount')

        # Apply report directs to quiet-point plan/apply recovery rather than bare try-restart when blocked.
        cap_change = rel.Change(rel.SOURCE, 'lib/om_browser_download_cap.py', 'rewrite')
        with Harness(a_plan([cap_change])) as h, \
                patch.object(rel, 'browser_running', return_value=['om-browser.service', 'om-browser-controller.service']):
            h.mocks['download_cap_blocks_restart'].return_value = True
            self.assertEqual(rel.apply('dev'), 0)
            out = h.text()
        self.assertIn('do not run a routine', out)
        self.assertIn(cap.QUIET_STOP_COMMAND, out)
        self.assertIn(cap.QUIET_PLAN_COMMAND, out)
        self.assertIn(cap.QUIET_MIGRATE_COMMAND, out)
        self.assertIn(cap.QUIET_START_COMMAND, out)
        self.assertNotIn('  sudo systemctl try-restart om-browser.service om-browser-controller.service', out)

        # Controller restart status also warns only on MAIN when committed/unsafe cap blocks restart.
        with tempfile.TemporaryDirectory() as d, patch.object(inst, 'DEST', pathlib.Path(d)), \
                patch.object(rel, 'browser_download_cap_blocks_restart', return_value=True):
            root = pathlib.Path(d)
            base = time.time() + 1000
            for name in ('bin/om-browser-controller', 'lib/om_browser_ctl/server.py', 'browser/engine/engine.js'):
                p = root / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text('synthetic')
                os.utime(p, (base + 200, base + 200))
            facts = {'active': 'active', 'started_at_unix': base + 100}
            main_ctl = rel.browser_controller_restart(instances.MAIN, facts)
        self.assertTrue(main_ctl['download_cap_blocked'])
        self.assertIn('recover at a quiet point before restarting', main_ctl['detail'])
        lines = '\n'.join(rel.browser_controller_lines({'main': main_ctl}))
        self.assertIn('recover committed 2 GB download staging mount first at a quiet point', lines)
        self.assertIn(cap.QUIET_PLAN_COMMAND, lines)
        self.assertIn(cap.QUIET_MIGRATE_COMMAND, lines)

    def test_replace_live_effects_discloses_udev_reload_for_download_cap_udev_rule(self):
        import om_browser_download_cap as cap
        effects, required = rel._live_effects_for_entries(
            [{'path': str(cap.UDEV_RULE_PATH), 'kind': 'replace'}],
            'dev',
        )
        self.assertIn('udevadm control --reload-rules', effects)
        self.assertIn('udev-reload', required)
        self.assertNotIn('daemon-reload', required)


class AdminMigrateTests(unittest.TestCase):
    """The release brings the administrator's state into this release's shape (om_admin_setup.migrate):
    on dev only, after the source and config are in place, and a failure there is a warning the next
    setup or release finishes, never a failed release."""

    @staticmethod
    def phase(tx):
        return next(p for p in tx['phases'] if p['name'] == 'admin-migrate')

    def test_dev_runs_the_migration_once_and_records_what_it_changed(self):
        with Harness(a_plan([SOURCE_CHANGE])) as h:
            h.mocks['admin_migrate'].return_value = ['policy', 'store setup']
            self.assertEqual(rel.apply('dev'), 0)
            tx = h.tx()
        h.mocks['admin_migrate'].assert_called_once_with()
        self.assertEqual((self.phase(tx)['status'], self.phase(tx)['detail']), ('done', 'migrated policy, store setup'))
        names = [p['name'] for p in tx['phases']]
        self.assertEqual(names.index('admin-migrate'), names.index('reconcile-config') + 1)
        self.assertEqual(tx['status'], 'complete')

    def test_an_already_current_administrator_changes_nothing(self):
        with Harness(a_plan([SOURCE_CHANGE])) as h:
            rel.apply('dev')
            tx = h.tx()
        self.assertEqual((self.phase(tx)['status'], self.phase(tx)['detail']), ('done', 'already current'))

    def test_a_failed_migration_is_a_warning_and_never_fails_the_release(self):
        with Harness(a_plan([SOURCE_CHANGE])) as h:
            h.mocks['admin_migrate'].side_effect = PermissionError('admin.json: permission denied')
            self.assertEqual(rel.apply('dev'), 0)
            tx = h.tx()
        phase = self.phase(tx)
        self.assertEqual(phase['status'], 'warning')
        self.assertIn('administrator migration: PermissionError: admin.json: permission denied', phase['detail'])
        self.assertEqual(tx['status'], 'complete')
        self.assertEqual([p['name'] for p in tx['phases']][-1], 'record')
        self.assertNotIn('RELEASE UPDATE FAILED', h.text())

    def test_a_sub_step_warning_is_a_warning_phase_that_keeps_the_owners_fix(self):
        # migrate() reports a sub-step it could not finish as a 'warning: ' entry instead of raising.
        fix = 'warning: policy: owner GitHub id not bound (gh api user failed): sudo omctl host admin setup apply'
        with Harness(a_plan([SOURCE_CHANGE])) as h:
            h.mocks['admin_migrate'].return_value = ['store setup', fix, 'warning: catalog: unreadable (x)']
            self.assertEqual(rel.apply('dev'), 0)
            tx = h.tx()
        phase = self.phase(tx)
        self.assertEqual(phase['status'], 'warning')
        self.assertIn('policy: owner GitHub id not bound (gh api user failed): sudo omctl host admin setup apply',
                      phase['detail'])
        self.assertIn('catalog: unreadable (x)', phase['detail'])
        self.assertIn('migrated store setup', phase['detail'])
        self.assertNotIn('warning: ', phase['detail'], 'the marker is not repeated')
        self.assertEqual(tx['status'], 'complete')
        self.assertIn('ADMINISTRATOR MIGRATION INCOMPLETE', h.text())
        self.assertIn('sudo omctl host admin setup apply', h.text())

    def test_entries_without_the_marker_stay_done(self):
        with Harness(a_plan([SOURCE_CHANGE])) as h:
            h.mocks['admin_migrate'].return_value = ['policy', 'a note mentioning warning: later']
            rel.apply('dev')
            tx = h.tx()
        self.assertEqual(self.phase(tx)['status'], 'done')
        self.assertNotIn('ADMINISTRATOR MIGRATION INCOMPLETE', h.text())

    def test_a_warning_is_redacted_and_cut(self):
        secret = 'ghp_' + 'A' * 36
        with Harness(a_plan([SOURCE_CHANGE])) as h:
            h.mocks['admin_migrate'].return_value = ['warning: token ' + secret + ' refused', 'warning: ' + 'y' * 1000]
            rel.apply('dev')
            tx = h.tx()
        self.assertNotIn(secret, json.dumps(tx))
        self.assertNotIn(secret, h.text())
        self.assertLessEqual(len(self.phase(tx)['detail']), 600)

    def test_the_password_manager_step_runs_on_dev_and_its_warning_keeps_the_release(self):
        with Harness(a_plan([SOURCE_CHANGE])) as h:
            h.mocks['admin_migrate'].return_value = ['policy']
            h.mocks['pm_migrate'].return_value = ('done', 'password manager adopted: prod complete (2 adopted, 0 not adopted)')
            self.assertEqual(rel.apply('dev'), 0)
            tx = h.tx()
        h.mocks['pm_migrate'].assert_called_once_with()
        self.assertEqual((self.phase(tx)['status'], self.phase(tx)['detail']),
                         ('done', 'migrated policy; password manager adopted: prod complete (2 adopted, 0 not adopted)'))
        with Harness(a_plan([SOURCE_CHANGE])) as h:
            h.mocks['pm_migrate'].return_value = ('warning', 'password manager adoption incomplete: prod incomplete '
                                                             '(1 adopted, 1 not adopted): sudo omctl secrets adopt apply')
            self.assertEqual(rel.apply('dev'), 0)
            tx = h.tx()
        self.assertEqual(self.phase(tx)['status'], 'warning')
        self.assertIn('sudo omctl secrets adopt apply', self.phase(tx)['detail'])
        self.assertEqual(tx['status'], 'complete')

    def test_a_long_failure_is_cut(self):
        with Harness(a_plan([SOURCE_CHANGE])) as h:
            h.mocks['admin_migrate'].side_effect = ValueError('x' * 1000)
            rel.apply('dev')
            tx = h.tx()
        self.assertLess(len(self.phase(tx)['detail']), 300)


class RelayRestartTests(unittest.TestCase):
    """Review of 4.0.0 (blocker): a 3.2.1 machine upgraded to 4.0.0 kept running the old relay, which
    has no ingress.get, so admission could confirm no owner message from Telegram. A release restarts
    a running relay that runs older code, after the files are installed and verified, and a restart
    that does not happen is a warning naming the owner's command, never a failed release."""

    @staticmethod
    def phase(tx):
        return next(p for p in tx['phases'] if p['name'] == 'relay-restart')

    def retry_installed_release(self, h, command):
        from omctl import cli

        identity = {'version': h.plan.to_version, 'source_commit': 'a' * 40}
        words = command.split()
        self.assertEqual(words[:4], ['sudo', 'omctl', 'host', 'update'])

        def hand_over(entry, argv):
            self.assertEqual(entry, ROOT / 'kit/bin/omctl')
            self.assertEqual(argv[:2], ['host', 'update'])
            raise SystemExit(om_kit.update_main(argv[2:], here=entry.parents[1]))

        with contextlib.ExitStack() as stack:
            for mod, name, value in (
                (rel, 'config_changes', []), (rel, 'hermes_changes', []),
                (rel, 'checkout_version', identity['version']), (rel, 'source_sha', identity['source_commit'][:12]),
                (inst, 'changed_paths', {'new': [], 'changed': [], 'removed': []}),
                (inst, 'dev_config_document', {}), (inst, 'dropins_drifted', False),
                (inst, 'release_document', identity), (inst, 'unreviewed_changes', []),
                (inst, 'verified_source', True), (om_orca, 'policy_state', {'state': 'CURRENT'}),
                (contract, 'inspect', []), (om_machine_update, 'browser_engine_state', {}),
                (om_machine_update, 'missing_components', {'packages': []}),
                (om_kit, 'source_root', ROOT), (om_kit, 'handover_root', ROOT),
                (om_kit, 'installed_release', dict(identity, state='ok')),
                (cli, 'detect_role', 'dev'),
            ):
                stack.enter_context(patch.object(mod, name, return_value=value))
            stack.enter_context(patch.object(rel, 'plan', h.release_plan))
            stack.enter_context(patch.object(inst, 'sync_release_identity', h.sync_release_identity))
            stack.enter_context(patch.object(inst, 'pull_checkout', side_effect=AssertionError('retry pulled')))
            stack.enter_context(patch.object(cli, 'replace_process', side_effect=hand_over))
            with self.assertRaises(SystemExit) as result:
                om_kit.update_main(words[4:], here=om_kit.INSTALLED)
        self.assertEqual(result.exception.code, 0)
        promotion = next(p for p in h.tx()['phases'] if p['name'] == 'promote-source')
        self.assertEqual(promotion['status'], 'skipped')

    def assert_current_receipt(self, h):
        invocation = rel._relay_invocation()
        self.assertEqual(invocation, (h.relay_invocation, str(h.relay_pid), h.relay_started_us))
        self.assertEqual(rel._relay_startup(os.getuid(), invocation),
                         rel.relay_inputs.digest(h.relay_kit, h.relay_unit))

    def test_changed_relay_inputs_restart_once_after_install_and_verification(self):
        for subject in ('lib/om_telegram_relay.py', 'lib/om_decisions.py', 'templates/' + rel.RELAY_UNIT):
            with self.subTest(subject=subject):
                order = []
                change = rel.Change(rel.SOURCE, subject, 'rewrite')
                with Harness(a_plan([change]), relay=RELAY_RUNNING) as h:
                    h.start_relay()
                    active_unit = subject.startswith('templates/')
                    path = h.relay_unit if active_unit else h.relay_kit / subject

                    def promote(role, **kwargs):
                        order.append('promote')
                        if not active_unit:
                            path.write_bytes(path.read_bytes() + b'\n# fixture change\n')

                    def reconcile(role, **kwargs):
                        order.append('daemon-reload')
                        if active_unit:
                            path.write_bytes(path.read_bytes() + b'\n# fixture unit change\n')
                            h.relay_loaded_unit = path.read_bytes()

                    h.mocks['sync_source'].side_effect = promote
                    h.mocks['reconcile_config'].side_effect = reconcile
                    capture = h.recorder('release.capture')

                    def observe(argv, **kwargs):
                        if argv[1] == 'try-restart':
                            order.append('try-restart')
                            self.assertEqual(kwargs['timeout'], rel.RELAY_RESTART_TIMEOUT)
                        return capture(argv, **kwargs)

                    with patch.object(om_kit, 'integrity', side_effect=lambda: order.append('integrity') or ([], False)), \
                            patch.object(rel, 'capture', observe):
                        self.assertEqual(rel.apply('dev'), 0)
                    tx = h.tx()
                    self.assertEqual(order, ['promote', 'daemon-reload', 'integrity', 'try-restart'])
                    self.assertEqual((self.phase(tx)['status'], tx['relay']['state']), ('done', 'restarted'))
                    self.assertIn('installed relay inputs differ from startup', self.phase(tx)['detail'])
                    self.assertIn('Telegram relay       restarted', h.text())
                    self.assertEqual(h.relay_calls().count(['systemctl', 'try-restart', rel.RELAY_UNIT]), 1)

    def test_invocation_between_managed_unit_write_and_daemon_reload_cannot_prove_current(self):
        change = rel.Change(rel.SOURCE, 'templates/' + rel.RELAY_UNIT, 'rewrite')
        with Harness(a_plan([change]), relay=RELAY_RUNNING) as h, contextlib.ExitStack() as stack:
            templates = h.relay_kit / 'templates'
            shutil.copytree(ROOT / 'kit/templates', templates)
            unit_source = templates / rel.RELAY_UNIT
            original = h.relay_unit.read_bytes().replace(b'om-telegram-relay\n', b'om-telegram-relay %y\n')
            h.relay_unit.write_bytes(original)
            h.relay_loaded_unit = original
            unit_source.write_text(unit_source.read_text().replace('MemoryMax=512M', 'MemoryMax=768M'))

            def write(dest, text, *args, **kwargs):
                if dest != '/etc/systemd/system/' + rel.RELAY_UNIT:
                    return False
                om_core.atomic(h.relay_unit, text, 0o644)
                self.assertEqual(h.relay_loaded_unit, original)
                self.assertIn('NeedDaemonReload=yes', h.relay_status())
                h.replace_relay()
                self.assertEqual(rel.relay_inputs.read_startup(h.relay_runtime, os.getuid(),
                                                              h.relay_invocation, str(h.relay_pid)),
                                 rel.relay_inputs.digest(h.relay_kit, h.relay_unit))
                return True

            def run(argv, **kwargs):
                if argv == ['systemctl', 'daemon-reload']:
                    self.assertEqual(h.relay_generation, 2)
                    h.relay_loaded_unit = h.relay_unit.read_bytes()

            for name in ('cleanup_stale_units', 'quiet'):
                stack.enter_context(patch.object(inst, name))
            for name, value in (('hermes_admin_state', None), ('visible_memory_gib', 64),
):
                stack.enter_context(patch.object(inst, name, return_value=value))
            stack.enter_context(patch.object(inst, 'managed_write', side_effect=write))
            stack.enter_context(patch.object(inst, 'run', side_effect=run))
            h.mocks['reconcile_config'].side_effect = lambda role, **kwargs: inst.configure_units(**kwargs)
            self.assertEqual(rel.apply('dev'), 0)
            self.assertEqual(h.relay_generation, 3)
            self.assertEqual(h.tx()['relay']['state'], 'restarted')
            self.assertIn('crossed an installed-input transition', h.tx()['relay']['detail'])

    def test_old_launcher_can_hash_the_new_kit_during_promotion_even_on_resume(self):
        launcher_name = 'bin/om-telegram-relay'
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted), Harness(a_plan([RELAY_CHANGE]), relay=RELAY_RUNNING) as h, \
                    contextlib.ExitStack() as stack:
                candidate = h.record.parent / 'candidate' / 'kit'
                shutil.copytree(h.relay_kit, candidate)
                (candidate / 'lib/om_install.py').write_text('DOCKER_FREE_DEV_KIT = True\n')
                launcher = h.relay_kit / launcher_name
                old_code = compile(launcher.read_bytes(), str(launcher), 'exec')
                (candidate / launcher_name).write_bytes(launcher.read_bytes() + b'\n# promoted launcher\n')
                helper = candidate / RELAY_CHANGE.subject
                helper.write_bytes(helper.read_bytes() + b'\n# new helper loaded after promotion\n')
                old_digest = rel.relay_inputs.digest(h.relay_kit, h.relay_unit)
                original_exchange = inst.exchange_dirs

                def exchange(path, target):
                    result = original_exchange(path, target)
                    if target == h.relay_kit and path.name.startswith('.om-stage-'):
                        h.start_relay(launcher_code=old_code)
                        startup = rel.relay_inputs.read_startup(h.relay_runtime, os.getuid(), h.relay_invocation,
                                                               str(h.relay_pid))
                        self.assertEqual(startup, rel.relay_inputs.digest(h.relay_kit, h.relay_unit))
                        self.assertNotEqual(startup, old_digest)
                    return result

                def promote(role, **kwargs):
                    inst._sync_source(role)
                    if interrupted:
                        raise RuntimeError('interrupted after promotion')

                for name, value in (('KIT', candidate), ('ROLLBACK', h.record.parent / 'rollback'), ('ALIASES', ())):
                    stack.enter_context(patch.object(inst, name, value))
                stack.enter_context(patch.object(inst, 'confirm'))
                stack.enter_context(patch.object(inst, 'policy_sources', return_value={}))
                stack.enter_context(patch.object(inst, 'release_document', return_value={'version': '2.16.0'}))
                stack.enter_context(patch.object(inst, 'exchange_dirs', side_effect=exchange))
                h.mocks['sync_source'].side_effect = promote
                if interrupted:
                    with self.assertRaisesRegex(RuntimeError, 'interrupted after promotion'):
                        rel.apply('dev')
                    self.assertEqual(h.tx()['relay_transition']['before'], old_digest)
                    h.plan.resume_of = h.tx()['id']
                    h.plan.changes.clear()
                self.assertEqual(rel.apply('dev'), 0)
                self.assertEqual(h.tx()['relay']['state'], 'restarted')
                self.assertIn('crossed an installed-input transition', h.tx()['relay']['detail'])
                self.assertEqual(h.mocks['sync_source'].call_count, 1)

    def test_an_unrelated_release_rewrites_the_install_without_restarting_the_relay(self):
        with Harness(a_plan([SOURCE_CHANGE]), relay=RELAY_RUNNING) as h:
            def recopy(role, **kwargs):
                for path in (h.relay_unit, *(h.relay_kit / n for n in rel.relay_inputs.KIT_INPUTS)):
                    previous = path.stat().st_mtime_ns
                    path.write_bytes(path.read_bytes())
                    os.utime(path, ns=(previous + 1_000_000_000, previous + 1_000_000_000))
                (h.relay_kit / SOURCE_CHANGE.subject).write_text('# unrelated change')

            h.start_relay()
            h.mocks['sync_source'].side_effect = recopy
            self.assertEqual(rel.apply('dev'), 0)
            tx = h.tx()
            self.assertEqual((tx['relay']['state'], self.phase(tx)['status']), ('current', 'skipped'))
            self.assertEqual(h.relay_generation, 1)

    def test_unknown_preflight_cannot_prove_current_or_trigger_an_unrelated_restart(self):
        with Harness(a_plan([SOURCE_CHANGE]), relay=dict(RELAY_RUNNING)) as h:
            h.start_relay()
            h.relay['show'] = (1, 'systemd unavailable during preflight')

            def reconcile(*args, **kwargs):
                h.relay.pop('show', None)
                return []

            h.mocks['reconcile_config'].side_effect = reconcile
            self.assertEqual(rel.apply('dev'), 0)
            self.assertEqual((h.tx()['relay']['state'], self.phase(h.tx())['status']), ('failed', 'warning'))
            self.assertIn('unverified install transition', h.tx()['relay']['detail'])
            self.assertNotIn(['systemctl', 'try-restart', rel.RELAY_UNIT], h.relay_calls())
            h.replace_relay()
            self.assertEqual(rel.apply('dev'), 0)
            self.assertEqual(h.tx()['relay']['state'], 'current')

    def test_resumed_install_uses_startup_evidence_even_when_promotion_already_happened(self):
        plan = a_plan([], installed='2.16.0')
        plan.resume_of = 'deadbeef'
        with Harness(plan, relay=RELAY_RUNNING) as h:
            h.start_relay()
            path = h.relay_kit / RELAY_CHANGE.subject
            path.write_bytes(path.read_bytes() + b'\n# promoted by previous run\n')
            self.assertEqual(rel.apply('dev'), 0)
            self.assertEqual(h.tx()['relay']['state'], 'restarted')
            self.assertEqual(rel.apply('dev'), 0)
            self.assertEqual(h.tx()['relay']['state'], 'current')
            h.mocks['sync_source'].assert_not_called()
            self.assertEqual(h.relay_calls().count(['systemctl', 'try-restart', rel.RELAY_UNIT]), 1)

    def test_a_running_legacy_relay_adopts_evidence_once(self):
        with Harness(a_plan([]), relay=RELAY_RUNNING) as h:
            self.assertEqual(rel.apply('dev'), 0)
            self.assertEqual(h.tx()['relay'], {'state': 'restarted', 'detail': 'adopting relay startup evidence'})
            self.assertEqual(rel.apply('dev'), 0)
            self.assertEqual(h.tx()['relay']['state'], 'current')
            self.assertEqual(h.relay_generation, 2)

    def test_try_restart_success_when_the_relay_stopped_is_not_a_restart(self):
        with Harness(a_plan([]), relay=dict(RELAY_RUNNING)) as h:
            def stop_before_try_restart():
                h.relay.update(RELAY_STOPPED)

            h.on_relay_restart = stop_before_try_restart
            self.assertEqual(rel.apply('dev'), 0)
            self.assertEqual(h.tx()['relay']['state'], 'not-running')
            self.assertEqual(h.relay_generation, 1)
            self.assertEqual(h.relay_calls().count(['systemctl', 'try-restart', rel.RELAY_UNIT]), 1)
            self.assertNotIn('Telegram relay       restarted', h.text())

    def test_adoption_remains_pending_until_a_new_invocation_has_matching_evidence(self):
        for fault in ('same-invocation', 'receipt-pending', 'stale-receipt', 'stopped-before-retry'):
            with self.subTest(fault=fault), Harness(a_plan([]), relay=dict(RELAY_RUNNING)) as h:
                if fault == 'stale-receipt':
                    path = h.relay_kit / RELAY_CHANGE.subject
                    h.start_relay()
                    path.write_bytes(path.read_bytes() + b'\n# changed relay input\n')
                old = h.relay_invocation
                h.on_relay_restart = (lambda: None) if fault == 'same-invocation' else \
                    (lambda: h.replace_relay(publish=False))
                self.assertEqual(rel.apply('dev'), 0)
                tx = h.tx()
                self.assertEqual((tx['relay']['state'], self.phase(tx)['status']), ('pending', 'warning'))
                self.assertEqual(tx['status'], 'complete')
                command = 'sudo omctl host update apply --no-pull'
                self.assertIn(command, tx['relay']['detail'])
                self.assertEqual(self.phase(tx)['restarted_units'], [rel.RELAY_UNIT])
                self.assertNotIn('Telegram relay       restarted', h.text())
                retry = next(line.strip() for line in h.text().splitlines() if line.strip() == command)
                pending = h.relay_invocation
                if fault == 'same-invocation':
                    self.assertEqual(pending, old)
                    h.on_relay_restart = h.replace_relay
                    expected = ('restarted', 2)
                elif fault == 'stopped-before-retry':
                    h.relay.update(RELAY_STOPPED)
                    expected = ('not-running', 1)
                else:
                    self.assertNotEqual(pending, old)
                    h.start_relay()  # The Type=simple child finally publishes after the release readback.
                    expected = ('current', 1)
                self.retry_installed_release(h, retry)
                self.assertIsNone(h.tx()['resume_of'])
                self.assertEqual((h.tx()['relay']['state'],
                                  h.relay_calls().count(['systemctl', 'try-restart', rel.RELAY_UNIT])), expected)
                if fault == 'same-invocation':
                    self.assertNotEqual(h.relay_invocation, pending)
                else:
                    self.assertEqual(h.relay_invocation, pending)
                if fault == 'stopped-before-retry':
                    self.assertIsNone(rel._relay_invocation())
                else:
                    self.assert_current_receipt(h)

    def test_interrupted_restart_reuses_the_cutoff_only_on_the_same_boot(self):
        change = rel.Change(rel.SOURCE, 'bin/om-telegram-relay', 'rewrite')
        for rebooted in (False, True):
            with self.subTest(rebooted=rebooted), Harness(a_plan([change]), relay=RELAY_RUNNING) as h:
                h.start_relay()
                path = h.relay_kit / change.subject
                cutoff = now_us = 20_000

                def promote(*args, **kwargs):
                    old_launcher = compile(path.read_bytes(), str(path), 'exec')
                    path.write_bytes(path.read_bytes() + b'\n# promoted input\n')
                    # The pre-promotion launcher can hash the new bytes after promotion.
                    h.replace_relay(launcher_code=old_launcher)
                    h.relay_started_us = cutoff - 1
                    self.assert_current_receipt(h)

                def complete_restart():
                    h.replace_relay()
                    h.relay_started_us = now_us + 1

                def interrupt():
                    tx = h.tx()
                    self.assertEqual(tx['relay_transition']['fence']['monotonic_us'], cutoff)
                    self.assertEqual(self.phase(tx)['restarted_units'], [rel.RELAY_UNIT])
                    raise KeyboardInterrupt('lost the restart before readback')

                h.mocks['sync_source'].side_effect = promote
                h.on_relay_restart = interrupt
                with patch.object(rel.lane, '_boot_id', return_value='a' * 32) as boot, \
                        patch.object(rel, 'time', types.SimpleNamespace(monotonic_ns=lambda: now_us * 1000,
                                                                       sleep=lambda seconds: None)):
                    with self.assertRaisesRegex(KeyboardInterrupt, 'lost the restart'):
                        rel.apply('dev')
                    interrupted = h.tx()
                    self.assertEqual(interrupted['status'], 'failed')
                    self.assertEqual(h.relay_generation, 2)
                    interrupted_invocation = h.relay_invocation
                    h.on_relay_restart = complete_restart
                    now_us = cutoff + 100
                    if rebooted:
                        boot.return_value = 'b' * 32
                        now_us = 50
                        h.replace_relay()
                        h.relay_started_us = now_us - 25
                    before_retry = h.relay_invocation
                    self.retry_installed_release(h, 'sudo omctl host update apply --no-pull')

                tx = h.tx()
                self.assertEqual(tx['resume_of'], interrupted['id'])
                self.assertEqual(tx['relay_transition'], interrupted['relay_transition'])
                h.mocks['sync_source'].assert_called_once()
                tries = h.relay_calls().count(['systemctl', 'try-restart', rel.RELAY_UNIT])
                self.assert_current_receipt(h)
                if rebooted:
                    self.assertNotEqual(before_retry, interrupted_invocation)
                    self.assertEqual(h.relay_invocation, before_retry)
                    self.assertEqual((tx['relay']['state'], tries), ('current', 1))
                else:
                    self.assertNotEqual(h.relay_invocation, interrupted_invocation)
                    self.assertEqual((tx['relay']['state'], tries), ('restarted', 2))
                    self.assertIn('crossed an installed-input transition', tx['relay']['detail'])

    def test_interrupt_after_relay_cutoff_before_invocation_inspection(self):
        change = rel.Change(rel.SOURCE, 'bin/om-telegram-relay', 'rewrite')
        for rebooted in (False, True):
            with self.subTest(rebooted=rebooted), Harness(a_plan([change]), relay=RELAY_RUNNING) as h:
                h.start_relay()
                launcher = h.relay_kit / change.subject
                cutoff = now_us = 20_000
                old_boot = 'a' * 32
                transition = {'fence': {'boot_id': old_boot, 'monotonic_us': cutoff, 'changed': True}}
                restart = ['systemctl', 'try-restart', rel.RELAY_UNIT]
                close_transition = rel._close_relay_transition

                def promote(*args, **kwargs):
                    old_launcher = compile(launcher.read_bytes(), str(launcher), 'exec')
                    launcher.write_bytes(launcher.read_bytes() + b'\n# promoted input\n')
                    # An old launcher can publish a digest of the new bytes.
                    h.replace_relay(launcher_code=old_launcher)
                    h.relay_started_us = cutoff - 1

                def interrupt(tx, installed):
                    close_transition(tx, installed)
                    saved = h.tx()
                    self.assertEqual(saved['relay_transition'], transition)
                    self.assertEqual((saved['phase'], self.phase(saved)['status']), ('relay-restart', 'running'))
                    self.assertNotIn('restarted_units', self.phase(saved))
                    raise KeyboardInterrupt('lost the release after saving the relay cutoff')

                def complete_restart():
                    h.replace_relay()
                    h.relay_started_us = now_us + 1

                h.mocks['sync_source'].side_effect = promote
                h.on_relay_restart = complete_restart
                with patch.object(rel.lane, '_boot_id', return_value=old_boot) as boot, \
                        patch.object(rel, 'time', types.SimpleNamespace(monotonic_ns=lambda: now_us * 1000,
                                                                       sleep=lambda seconds: None)):
                    with patch.object(rel, '_close_relay_transition', side_effect=interrupt), \
                            patch.object(rel, '_relay_invocation', wraps=rel._relay_invocation) as inspect:
                        with self.assertRaisesRegex(KeyboardInterrupt, 'after saving the relay cutoff'):
                            rel.apply('dev')
                        inspect.assert_not_called()

                    interrupted = h.tx()
                    self.assertEqual(interrupted['relay_transition'], transition)
                    self.assertEqual((interrupted['status'], interrupted['phase'], self.phase(interrupted)['status']),
                                     ('failed', 'relay-restart', 'failed'))
                    self.assertIsNone(interrupted['relay'])
                    self.assertNotIn('restarted_units', self.phase(interrupted))
                    self.assertNotIn(restart, h.relay_calls())
                    self.assertEqual(h.relay_generation, 2)
                    self.assert_current_receipt(h)

                    now_us = cutoff + 100
                    if rebooted:
                        boot.return_value = 'b' * 32
                        now_us = 50
                        h.replace_relay()
                        h.relay_started_us = now_us - 25
                    before_retry = h.relay_invocation, h.relay_pid, h.relay_started_us
                    self.retry_installed_release(h, 'sudo omctl host update apply --no-pull')

                tx = h.tx()
                self.assertEqual(tx['resume_of'], interrupted['id'])
                self.assertEqual(tx['relay_transition'], transition)
                h.mocks['sync_source'].assert_called_once()
                self.assertEqual(h.relay_generation, 3)
                self.assert_current_receipt(h)
                process = h.relay_invocation, h.relay_pid, h.relay_started_us
                tries = h.relay_calls().count(restart)
                if rebooted:
                    self.assertEqual(process, before_retry)
                    self.assertEqual((tx['relay']['state'], self.phase(tx)['status'], tries),
                                     ('current', 'skipped', 0))
                    self.assertNotIn('restarted_units', self.phase(tx))
                else:
                    self.assertNotEqual(process[0], before_retry[0])
                    self.assertEqual(process[1:], (before_retry[1] + 1, now_us + 1))
                    self.assertEqual((tx['relay']['state'], self.phase(tx)['status'], tries),
                                     ('restarted', 'done', 1))
                    self.assertEqual(self.phase(tx)['restarted_units'], [rel.RELAY_UNIT])
                    self.assertIn('crossed an installed-input transition', tx['relay']['detail'])

    def test_incomplete_or_unsafe_evidence_leaves_restart_pending(self):
        for fault in ('input', 'unit', 'invocation', 'pid', 'start-time', 'override', 'unloaded', 'truncated',
                      'oversized', 'symlink', 'hardlink', 'fifo', 'directory'):
            with self.subTest(fault=fault), Harness(a_plan([SOURCE_CHANGE]), relay=dict(RELAY_RUNNING)) as h:
                h.start_relay()
                record = h.relay_runtime / rel.relay_inputs.SNAPSHOT
                if fault == 'input':
                    (h.relay_kit / RELAY_CHANGE.subject).unlink()
                elif fault == 'unit':
                    h.relay_unit.unlink()
                elif fault == 'invocation':
                    h.relay_generation += 1
                elif fault == 'pid':
                    h.relay_pid += 1
                elif fault == 'start-time':
                    h.relay_started_us = 0
                elif fault == 'override':
                    h.relay['show'] = (0, h.relay_status().replace('DropInPaths=', 'DropInPaths=/example.conf'))
                elif fault == 'unloaded':
                    h.relay['show'] = (0, h.relay_status().replace('NeedDaemonReload=no', 'NeedDaemonReload=yes'))
                elif fault == 'truncated':
                    record.write_bytes(record.read_bytes()[:20])
                elif fault == 'oversized':
                    with record.open('ab') as stream:
                        stream.write(b' ' * 1024)
                elif fault == 'directory':
                    moved = h.relay_runtime.rename(h.relay_runtime.with_name('replaced'))
                    h.relay_runtime.symlink_to(moved)
                else:
                    moved = record.rename(record.with_name('replaced'))
                    if fault == 'symlink':
                        record.symlink_to(moved)
                    elif fault == 'hardlink':
                        os.link(moved, record)
                    else:
                        os.mkfifo(record, 0o600)
                self.assertEqual(rel.apply('dev'), 0)
                tx = h.tx()
                self.assertEqual((tx['status'], tx['relay']['state'], self.phase(tx)['status']),
                                 ('complete', 'failed', 'warning'))
                self.assertIn('TELEGRAM RELAY RESTART PENDING', h.text())
                self.assertIn(rel.RELAY_RESTART, tx['relay']['detail'])
                self.assertNotIn(['systemctl', 'try-restart', rel.RELAY_UNIT], h.relay_calls())

    def test_a_stopped_relay_is_not_started(self):
        with Harness(a_plan([RELAY_CHANGE], installed='3.2.1')) as h:
            rel.apply('dev')
            tx = h.tx()
        self.assertEqual(h.relay_calls(), [['systemctl', 'is-active', 'om-telegram-relay.service']])
        self.assertEqual((tx['relay']['state'], self.phase(tx)['status']), ('not-running', 'skipped'))
        self.assertIn('Telegram relay       not running', h.text())

    def test_release_try_restarts_running_om_comms_tailer_on_code_change_and_leaves_stopped_unit_stopped(self):
        calls = []

        def fake_capture(args, **kw):
            calls.append(list(args))
            if args[:2] == ['systemctl', 'is-active'] and args[2] == rel.OM_COMMS_UNIT:
                return (0, 'active')
            if args[:2] == ['systemctl', 'show']:
                return (0, '')
            if args[:2] == ['systemctl', 'try-restart'] and args[2] == rel.OM_COMMS_UNIT:
                return (0, '')
            return (1, 'unexpected')

        for path in (
            'lib/om_work/live_feed.py', 'lib/om_work/__init__.py',
            'lib/om_work/link_latency.py', 'lib/om_browser_ui/system_view.py',
            'lib/om_peer.py',
        ):
            with self.subTest(path=path), patch.object(rel, 'capture', side_effect=fake_capture):
                calls.clear()
                self.assertIn(rel.inst.DEST / path, rel.OM_COMMS_CODE)
                res = rel.restart_om_comms([path])
                self.assertEqual(res['state'], 'restarted')
                self.assertIn(path, res['detail'])
                self.assertIn(['systemctl', 'try-restart', 'om-comms.service'], calls)

        calls.clear()
        with patch.object(rel, 'capture', side_effect=lambda args, **kw: calls.append(list(args)) or (3, 'inactive')):
            res_stopped = rel.restart_om_comms(['lib/om_work/live_feed.py'])
        self.assertEqual(res_stopped['state'], 'not-running')
        self.assertEqual(calls, [['systemctl', 'is-active', 'om-comms.service']])

    def test_a_failed_restart_is_a_warning_naming_the_owners_command(self):
        with Harness(a_plan([RELAY_CHANGE], installed='3.2.1'),
                     relay=dict(RELAY_RUNNING, **{'try-restart': (1, 'Job for om-telegram-relay.service failed.')})) as h:
            self.assertEqual(rel.apply('dev'), 0)
            tx = h.tx()
        self.assertEqual(tx['status'], 'complete')
        self.assertEqual((self.phase(tx)['status'], tx['relay']['state']), ('warning', 'failed'))
        self.assertIn('sudo systemctl restart om-telegram-relay.service', self.phase(tx)['detail'])
        self.assertIn('Job for om-telegram-relay.service failed.', self.phase(tx)['detail'])
        self.assertIn('TELEGRAM RELAY RESTART PENDING', h.text())
        self.assertIn('  sudo systemctl restart om-telegram-relay.service', h.text())
        self.assertNotIn('RELEASE UPDATE FAILED', h.text())
        self.assertEqual([p['name'] for p in tx['phases']][-1], 'record')

    def test_an_error_while_restarting_never_fails_the_release(self):
        for answers in (dict(RELAY_RUNNING, **{'try-restart': RuntimeError('bus gone')}),
                        {'is-active': OSError('no systemctl')}):
            with self.subTest(answers=answers), Harness(a_plan([RELAY_CHANGE], installed='3.2.1'), relay=answers) as h:
                self.assertEqual(rel.apply('dev'), 0)
                tx = h.tx()
                self.assertEqual((tx['status'], self.phase(tx)['status']), ('complete', 'warning'))
                self.assertIn('sudo systemctl restart om-telegram-relay.service', tx['relay']['detail'])

    def test_the_relay_tracks_its_launcher_and_kit_imports(self):
        import ast

        def kit_imports(path, *, top_level=False):
            tree = ast.parse(path.read_text())
            nodes = tree.body if top_level else list(ast.walk(tree))
            names = {alias.name for node in nodes if isinstance(node, ast.Import) for alias in node.names}
            names |= {node.module for node in nodes if isinstance(node, ast.ImportFrom) and node.module}
            return {name for name in names if (ROOT / 'kit/lib' / (name + '.py')).is_file()}

        launcher = ROOT / 'kit/bin/om-telegram-relay'
        relay = ROOT / 'kit/lib/om_telegram_relay.py'
        # These are the additional lazy shared imports reached by relay-side calls
        # to card_view and valid_alias_selection. Admission-only operations in
        # the same modules do not run inside the relay.
        modules = kit_imports(launcher) | kit_imports(relay) | {'om_decisions', 'om_roles_thin'}
        closure = set()
        while modules:
            closure.update(modules)
            modules = set().union(*(kit_imports(ROOT / 'kit/lib' / (name + '.py'), top_level=True)
                                    for name in modules)) - closure
        self.assertEqual(set(rel.relay_inputs.KIT_INPUTS),
                         {'bin/om-telegram-relay'} | {'lib/' + name + '.py' for name in closure})

    def test_changing_only_om_afk_restarts_the_relay(self):
        change = rel.Change(rel.SOURCE, 'lib/om_afk.py', 'rewrite')
        with Harness(a_plan([change]), relay=RELAY_RUNNING) as h:
            h.start_relay()
            afk = h.relay_kit / 'lib/om_afk.py'
            h.mocks['sync_source'].side_effect = lambda role, **kw: afk.write_bytes(
                (afk.read_bytes() if afk.exists() else b'') + b'\n# afk text change\n')
            self.assertEqual(rel.apply('dev'), 0)
            tx = h.tx()
            self.assertEqual(self.phase(tx)['status'], 'done')
            self.assertEqual(tx['relay']['state'], 'restarted')
            self.assertIn(['systemctl', 'try-restart', rel.RELAY_UNIT], h.relay_calls())


class BrowserEnginePhaseTests(unittest.TestCase):
    """OM Browser's engine: installed by the release when its lock changed, never a reason to fail it."""

    def phase(self, tx):
        return next(p for p in tx['phases'] if p['name'] == 'browser-engine')

    def test_an_installed_engine_is_a_done_phase_and_a_report_line(self):
        with Harness(a_plan([SOURCE_CHANGE]), engine={'state': 'installed', 'ident': 'abc123', 'previous': None}) as h:
            self.assertEqual(rel.apply('dev'), 0)
            tx = h.tx()
        self.assertEqual(self.phase(tx)['status'], 'done')
        self.assertEqual(tx['browser_engine']['ident'], 'abc123')
        self.assertIn('Browser engine       installed abc123', h.text())
        h.mocks['engine'].assert_called_once()

    def test_an_unchanged_or_absent_lock_skips_the_phase(self):
        for state in ('current', 'absent'):
            with self.subTest(state):
                with Harness(a_plan([SOURCE_CHANGE]), engine={'state': state, 'ident': 'abc123'}) as h:
                    rel.apply('dev')
                    tx = h.tx()
                self.assertEqual(self.phase(tx)['status'], 'skipped')
                self.assertEqual(tx['status'], 'complete')

    def test_a_failed_install_is_a_warning_and_the_release_stays_complete(self):
        with Harness(a_plan([SOURCE_CHANGE]), engine=ValueError('The browser engine lock is refused: x.')) as h:
            self.assertEqual(rel.apply('dev'), 0)
            tx = h.tx()
        self.assertEqual(tx['status'], 'complete')
        self.assertEqual(self.phase(tx)['status'], 'warning')
        self.assertIn('The browser engine lock is refused: x.', tx['browser_engine']['detail'])
        self.assertIn('Browser engine       install FAILED', h.text())

    def test_a_failed_install_says_the_engine_code_is_new_and_its_dependencies_old(self):
        """HOST-5: promote-source already copied the new engine.js; only the dependencies stay the previous ones. The
        report must not say "the previous engine stays current", and it names the rerun."""
        with Harness(a_plan([SOURCE_CHANGE]), engine=ValueError('npm ci failed')) as h:
            rel.apply('dev')
        text = h.text()
        self.assertNotIn('previous engine stays current', text)
        line = next(ln for ln in text.splitlines() if 'Browser engine       install FAILED' in ln)
        self.assertIn('the engine code is new, its dependencies are the previous ones', line)
        self.assertIn('rerun sudo omctl host update apply', line)
        self.assertIn('OM Browser ENGINE DEPENDENCIES NOT INSTALLED', text)
        self.assertIn('refuses to start while they are not the versions its package.json names', text)

    def test_the_plan_names_an_engine_install_when_the_lock_changed(self):
        p = a_plan([SOURCE_CHANGE])
        p.browser_engine = {'state': 'install', 'ident': 'abc123'}
        self.assertIn('Browser engine        install abc123', rel.render_plan(p))
        p.browser_engine = {'state': 'absent'}
        self.assertNotIn('Browser engine', rel.render_plan(p))


BROWSER_CHANGE = rel.Change(rel.SOURCE, 'lib/om_browser_launch.py', 'rewrite')
CONTROLLER_CHANGE = rel.Change(rel.SOURCE, 'lib/om_browser_ctl/server.py', 'rewrite')
LAUNCHER_UNITS = ['om-browser-display.service', 'om-browser-session.service', 'om-browser.service',
                  'om-browser-controller.service']


class BrowserRestartTests(unittest.TestCase):
    """HOST-3: a release that changes what a running OM Browser unit loaded says so, with the command that restarts
    exactly those units, in the plan and the report. It never restarts OM Browser itself: that closes the owner's
    browser."""

    def setUp(self):
        self.enterContext(patch.object(rel, 'browser_download_cap_blocks_restart', return_value=False))
        directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.policy = directory / 'installed-policy.json'
        self.policy.write_text('{}')
        os.utime(self.policy, (10, 10))
        self.policy_source = str(inst.BROWSER_POLICY)
        self.enterContext(patch.object(inst, 'BROWSER_POLICY', self.policy))

    def test_controller_starting_between_stage_writes_and_promotion_stays_pending(self):
        with tempfile.TemporaryDirectory() as d:
            staged = pathlib.Path(d) / 'stage'
            for name in ('bin/om-browser-controller', 'lib/om_browser_ctl/server.py', 'browser/engine/engine.js'):
                path = staged / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('new code still staged')
            # The new controller starts just after the last write to the stage.
            last_write = path.stat().st_mtime
            started = last_write + 0.001
            time.sleep(0.02)
            installed = pathlib.Path(d) / 'installed'
            staged.rename(installed)
            self.assertGreater(installed.stat().st_ctime, started)
            with patch.object(inst, 'DEST', installed):
                report = rel.browser_controller_restart(instances.MAIN,
                    {'active': 'active', 'started_at_unix': started})
            self.assertEqual(report['state'], 'pending', 'the controller loaded the old tree before promotion')

    def test_real_source_promotion_and_noop_install_keep_the_old_controllers_pending(self):
        import om_browser
        real_reports = rel.browser_controller_restarts
        with tempfile.TemporaryDirectory() as d, contextlib.ExitStack() as stack:
            root = pathlib.Path(d)
            candidate, installed = root / 'candidate/kit', root / 'installed'
            names = ('bin/om-browser-controller', 'lib/om_browser_ctl/server.py', 'browser/engine/engine.js')
            for name in names:
                path = candidate / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('# synthetic controller input\n' if name.endswith('.py') else 'synthetic controller input')
                os.utime(path, (10, 10))
            (candidate / 'lib/om_install.py').write_text('DOCKER_FREE_DEV_KIT = True\n')
            units = {i.unit('-controller'): {'active': 'active', 'started_at_unix': time.time() - 100}
                     for i in instances.INSTANCES.values()}
            for name, value in (('KIT', candidate), ('DEST', installed), ('ROLLBACK', root / 'rollback'), ('ALIASES', ())):
                stack.enter_context(patch.object(inst, name, value))
            stack.enter_context(patch.object(inst, 'confirm'))
            stack.enter_context(patch.object(inst, 'policy_sources', return_value={}))
            stack.enter_context(patch.object(inst, 'release_document', return_value={'version': '2.16.0'}))
            stack.enter_context(patch.object(om_browser, 'unit_facts', return_value=units))
            for changes in ([CONTROLLER_CHANGE], []):
                with Harness(a_plan(changes)) as h:
                    h.mocks['sync_source'].side_effect = lambda *a, **kw: inst._sync_source('dev')
                    h.mocks['browser_controllers'].side_effect = real_reports
                    self.assertEqual(rel.apply('dev'), 0)
                    reports = h.tx()['browser_controllers']
                self.assertEqual({r['state'] for r in reports.values()}, {'pending'})
                for name in names:
                    self.assertGreater((installed / name).stat().st_mtime, 10, 'source promotion writes fresh inputs')
            before = {name: ((installed / name).stat().st_ino, (installed / name).stat().st_mtime_ns) for name in names}
            with patch.object(om_kit, 'integrity', return_value=([], False)), \
                    patch.object(inst, 'changed_paths', return_value={}):
                inst._sync_source('dev', identity_only=True)
            self.assertEqual({name: ((installed / name).stat().st_ino, (installed / name).stat().st_mtime_ns)
                              for name in names}, before, 'identity-only promotion retains checked source inodes and mtimes')
            self.assertEqual({r['state'] for r in real_reports().values()}, {'pending'})

    def test_unreadable_systemd_facts_report_controller_state_unknown(self):
        import om_browser
        with patch.object(om_browser, 'unit_facts', side_effect=OSError('synthetic systemd failure')):
            reports = rel.browser_controller_restarts()
        self.assertEqual(set(reports), set(instances.INSTANCES))
        self.assertEqual({r['state'] for r in reports.values()}, {'unknown'})
        for i in instances.INSTANCES.values():
            self.assertEqual(reports[i.name]['command'], i.command('restart --controller'))

    def test_failed_install_still_records_and_prints_controller_restart_status(self):
        reports = {i.name: dict(instance=i.name, title=i.title, state='pending', detail='older controller',
                               command=i.command('restart --controller')) for i in instances.INSTANCES.values()}
        with Harness(a_plan([SOURCE_CHANGE]), integrity=(['source mismatch'], False)) as h:
            h.mocks['browser_controllers'].return_value = reports
            with self.assertRaisesRegex(ValueError, 'source mismatch'):
                rel.apply('dev')
            tx = h.tx()
        self.assertEqual(tx['browser_controllers'], reports)
        for i in instances.INSTANCES.values():
            self.assertIn(i.title + ' controller restart PENDING', h.text())
            self.assertIn(i.command('restart --controller'), h.text())

    def test_release_failure_is_on_disk_before_interruptible_controller_readback(self):
        with Harness(a_plan([SOURCE_CHANGE]), integrity=(['source mismatch'], False)) as h:
            def interrupted_read():
                self.assertEqual(h.tx()['status'], 'failed')
                self.assertEqual(h.tx()['error']['type'], 'ValueError')
                raise KeyboardInterrupt()

            h.mocks['browser_controllers'].side_effect = interrupted_read
            with self.assertRaisesRegex(ValueError, 'source mismatch'):
                rel.apply('dev')
            self.assertEqual(h.tx()['status'], 'failed')
            h.mocks['browser_controllers'].assert_called_once_with()

    def test_emergency_recovery_reports_controller_on_dev(self):
        for state in ('pending', 'unknown'):
            i = instances.MAIN
            reports = {i.name: dict(title=i.title, state=state, detail='synthetic',
                                    command=i.command('restart --controller'))}
            with self.subTest(state=state), Harness(a_plan()) as h, \
                    patch.object(inst, 'verified_source', return_value=True), patch.object(inst, 'write_completions'):
                h.mocks['browser_controllers'].return_value = reports
                self.assertEqual(rel.recovery('dev'), 0)
                h.mocks['browser_controllers'].assert_called_once_with()
                for line in rel.browser_controller_lines(reports):
                    self.assertIn(line, h.text())

    def test_source_only_recovery_refuses_the_old_docker_kit_before_promotion(self):
        with tempfile.TemporaryDirectory() as directory, \
                Harness(a_plan()) as h, patch.object(rel, 'KIT', pathlib.Path(directory) / 'prior/kit'), \
                patch.object(inst, 'verified_source', return_value=True):
            with self.assertRaisesRegex(ValueError, 'requires a Docker-free development kit'):
                rel.recovery('dev')
            h.mocks['sync_source'].assert_not_called()

    def test_controller_restart_pending_survives_an_unrelated_install_and_clears_after_restart(self):
        """#434: the controller can still predate installed engine/controller inputs on a no-op install."""
        import om_browser
        with tempfile.TemporaryDirectory() as d:
            base = time.time() + 1000
            installed = pathlib.Path(d)
            for name in ('bin/om-browser-controller', 'lib/om_browser_ctl/server.py',
                         'browser/engine/engine.js'):
                path = installed / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('# synthetic controller input\n' if name.endswith('.py') else 'synthetic controller input')
                os.utime(path, (base + 200, base + 200))
            units = {i.unit('-controller'): {'active': 'active', 'started_at_unix': base + 100}
                     for i in instances.INSTANCES.values()}
            with patch.object(inst, 'DEST', installed), patch.object(om_browser, 'unit_facts', return_value=units):
                reports = rel.browser_controller_restarts()
                for i in instances.INSTANCES.values():
                    self.assertEqual(reports[i.name]['state'], 'pending')
                    self.assertEqual(reports[i.name]['command'], i.command('restart --controller'))
                with Harness(a_plan()) as h, patch.object(rel, 'browser_controller_restarts', return_value=reports):
                    self.assertEqual(rel.apply('dev'), 0)
                    tx = h.tx()
                self.assertEqual(tx['browser_controllers'], reports)
                for i in instances.INSTANCES.values():
                    self.assertIn(i.title + ' controller restart PENDING', h.text())
                    self.assertIn(i.command('restart --controller'), h.text())
                self.assertFalse([argv for _, argv in h.argv if any(i.unit('-controller') in argv
                                 for i in instances.INSTANCES.values())])
                for facts in units.values():
                    facts['started_at_unix'] = base + 300
                self.assertEqual({r['state'] for r in rel.browser_controller_restarts().values()}, {'current'})

    def test_settings_only_policy_update_keeps_a_busy_controller_pending_until_restart(self):
        main = instances.MAIN
        unit = main.unit('-controller')
        reports = rel.browser_controller_restarts
        base = time.time() + 100
        old = {'active': 'active', 'main_pid': 101, 'started_at_unix': base + 10}
        change = rel.Change(rel.GENERATED_CONFIG, str(self.policy), 'rewrite')
        mapping = tuple((str(self.policy) if name == self.policy_source else name, units)
                        for name, units in rel.BROWSER_LOADED)

        def reconcile_policy(*args, **kwargs):
            self.policy.write_text('{"URLBlocklist":[".viewer.test"]}')
            os.utime(self.policy, (base + 20, base + 20))
            return {}

        with tempfile.TemporaryDirectory() as d:
            installed = pathlib.Path(d)
            for name in ('bin/om-browser-controller', 'lib/om_browser_ctl/server.py', 'browser/engine/engine.js'):
                path = installed / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('synthetic installed input')
            with (Harness(a_plan([change])) as h, patch.object(inst, 'DEST', installed),
                  patch.object(rel, 'BROWSER_LOADED', mapping),
                  patch.object(rel, 'iso_now', return_value=datetime.fromtimestamp(base + 20)),
                  patch.object(rel, '_service_facts', return_value={unit: old}),
                  patch.object(om_browser, 'controller_status', return_value={
                      'source': 'socket', 'controller': {'pid': 101}, 'control': {'mode': 'manual'},
                  }),
                  patch.object(om_browser, 'unit_facts', return_value={unit: old}) as facts):
                h.mocks['reconcile_config'].side_effect = reconcile_policy
                h.mocks['browser_controllers'].side_effect = reports
                self.assertEqual(reports()[main.name]['state'], 'current')
                self.assertEqual(rel.apply('dev'), 0)
                tx = h.tx()
                self.assertEqual(tx['services'][unit]['state'], 'deferred')
                self.assertEqual(tx['browser_controllers'][main.name]['state'], 'pending')
                self.assertEqual(tx['browser_controllers'][main.name]['latest_input'], str(self.policy))
                facts.return_value = {unit: dict(old, main_pid=102, started_at_unix=base + 30)}
                self.assertEqual(reports()[main.name]['state'], 'current')
                self.policy.unlink()
                self.assertEqual(reports()[main.name]['state'], 'unknown')

    def test_controller_inputs_use_the_existing_release_map_and_ignore_bytecode(self):
        with tempfile.TemporaryDirectory() as d, patch.object(inst, 'DEST', pathlib.Path(d)):
            root = pathlib.Path(d)
            base = time.time() + 1000
            names = ('bin/om-browser-controller', 'lib/om_browser_ctl/server.py', 'browser/engine/engine.js',
                     'lib/om_browser_ctl/policy.py', 'browser/ui/client.js', 'lib/om_password_manager.py')
            for name in names:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('synthetic')
                os.utime(path, (base + 10, base + 10))
            for name in names:
                with self.subTest(name=name):
                    os.utime(root / name, (base + 30, base + 30))
                    report = rel.browser_controller_restart(instances.MAIN,
                        {'active': 'active', 'started_at_unix': base + 20})
                    self.assertEqual(report['state'], 'pending')
                    self.assertEqual(report['latest_input'], name)
                    os.utime(root / name, (base + 10, base + 10))
            for name in ('lib/om_browser_ctl/__pycache__/server.cpython-314.pyc',
                         'browser/extension/fill.js', 'lib/om_kit.py'):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('unrelated')
                os.utime(path, (base + 30, base + 30))
            report = rel.browser_controller_restart(instances.MAIN, {'active': 'active', 'started_at_unix': base + 20})
            self.assertEqual(report['state'], 'current')

    def test_controller_restart_age_unknown_and_stopped_are_explicit(self):
        for facts, state in (({'active': 'inactive'}, 'not-running'), ({'active': 'failed'}, 'not-running'),
                             ({'active': 'activating'}, 'unknown'), ({}, 'unknown'),
                             ({'active': 'active'}, 'unknown'),
                             ({'active': 'active', 'started_at_unix': float('nan')}, 'unknown')):
            with self.subTest(facts=facts):
                report = rel.browser_controller_restart(instances.MAIN, facts)
                self.assertEqual(report['state'], state)
                self.assertEqual(report['command'], instances.MAIN.command('restart --controller'))
        with tempfile.TemporaryDirectory() as d, patch.object(inst, 'DEST', pathlib.Path(d)):
            report = rel.browser_controller_restart(instances.MAIN, {'active': 'active', 'started_at_unix': 20})
            self.assertEqual(report['state'], 'unknown', 'missing installed inputs never mean current')

    def test_a_release_changing_the_browsers_code_says_it_runs_the_previous_code(self):
        running = ['om-browser.service', 'om-browser-controller.socket', 'om-browser-controller.service']
        with Harness(a_plan([BROWSER_CHANGE])) as h, patch.object(rel, 'browser_running', return_value=running):
            self.assertEqual(rel.apply('dev'), 0)
            tx = h.tx()
        command = 'sudo systemctl try-restart ' + ' '.join(LAUNCHER_UNITS)
        self.assertEqual((tx['browser']['state'], tx['browser']['loaded'], tx['browser']['units'],
                          tx['browser']['running'], tx['browser']['command']),
                         ('pending', ['lib/om_browser_launch.py'], LAUNCHER_UNITS,
                          ['om-browser.service', 'om-browser-controller.service'], command))
        text = h.text()
        self.assertIn('⚠ OM Browser           runs the previous code until it restarts', text)
        self.assertIn('OM Browser RUNS THE PREVIOUS CODE', text)
        self.assertIn('  ' + command, text)
        self.assertFalse([argv for _, argv in h.argv if any(u in argv for u in rel.BROWSER_UNITS)],
                         'the release itself never restarts OM Browser')

    def test_the_command_restarts_exactly_the_units_that_loaded_the_change(self):
        """A controller change never closes the owner's pages; a socket change restarts its socket, which the
        services' restart alone would not re-create."""
        cases = {('lib/om_browser_ctl/server.py',): ['om-browser-controller.service'],
                 ('lib/om_core.py',): ['om-browser-controller.service', 'om-browser-tls.service'],
                 ('lib/om_settings.py',): [*LAUNCHER_UNITS, 'om-browser-tls.service'],
                 ('browser/engine/lib/pages.js', 'lib/om_browser_ui/rfb.py'): ['om-browser-controller.service'],
                 ('templates/om-browser-ui.socket',): ['om-browser-ui.socket', 'om-browser-controller.service'],
                 ('templates/om-browser-ui-tls.socket',): ['om-browser-ui-tls.socket', 'om-browser-controller.service'],
                 ('templates/om-browser-tls.socket',): ['om-browser-tls.socket', 'om-browser-tls.service'],
                 ('templates/om-browser-tls.service',): ['om-browser-tls.service'],
                 ('lib/om_browser_tls.py', 'bin/om-browser-tls'): ['om-browser-tls.service'],
                 ('lib/om_browser_certs.py',): ['om-browser-tls.service'],
                 ('lib/om_browser_ui/settings.py',): ['om-browser-controller.service', 'om-browser-tls.service'],
                 ('lib/om_browser_ui/__init__.py',): ['om-browser-controller.service', 'om-browser-tls.service'],
                 ('templates/om-browser-tls-renew.service',): ['om-browser-tls-renew.service'],
                 ('templates/om-browser-tls-renew.timer',): ['om-browser-tls-renew.timer'],
                 ('templates/om-browser-controller.socket',): ['om-browser-controller.socket',
                                                              'om-browser-controller.service'],
                 ('browser/extension/fill.js', 'bin/om-browser-native'): ['om-browser.service'],
                 ('templates/om-browser-openbox.xml',): ['om-browser-display.service'],
                 ('templates/om-browser-bus.conf',): ['om-browser-session.service'],
                 ('templates/om-browser-display.service', 'templates/om-browser-session.service',
                  'templates/om-browser.service'): ['om-browser-display.service', 'om-browser-session.service',
                                                    'om-browser.service'],
                 ('lib/om_ws.py',): LAUNCHER_UNITS, ('bin/om-browser-launch',): LAUNCHER_UNITS[:3]}
        for paths, units in cases.items():
            with self.subTest(paths), patch.object(rel, 'browser_running', return_value=list(rel.BROWSER_UNITS)):
                b = rel.browser_restart(list(paths))
            expected_cmd_units = (
                [u for u in rel.BROWSER_UNITS if u in units or u == 'om-browser.service']
                if ('om-browser-display.service' in units or 'om-browser-session.service' in units)
                else units
            )
            self.assertEqual((b['units'], b['command']),
                             (units, 'sudo systemctl try-restart ' + ' '.join(expected_cmd_units)))

    def test_display_and_session_restart_command_awaits_running_browser_and_leaves_stopped_browser_stopped(self):
        paths = ['templates/om-browser-display.service', 'templates/om-browser-session.service']
        expected_cmd = ('sudo systemctl try-restart om-browser-display.service '
                        'om-browser-session.service om-browser.service')
        # Running browser: try-restart includes om-browser.service so the command waits until Chromium is ready.
        with patch.object(rel, 'browser_running', return_value=[
            'om-browser-display.service', 'om-browser-session.service', 'om-browser.service',
        ]):
            running = rel.browser_restart(paths)
        self.assertEqual(running['state'], 'pending')
        self.assertEqual(running['units'], ['om-browser-display.service', 'om-browser-session.service'])
        self.assertEqual(running['command'], expected_cmd)
        self.assertEqual(running['command'].count('om-browser.service'), 1)

        # Stopped browser with display/session running: try-restart still leaves the stopped browser stopped.
        with patch.object(rel, 'browser_running', return_value=[
            'om-browser-display.service', 'om-browser-session.service',
        ]):
            browser_stopped = rel.browser_restart(paths)
        self.assertEqual(browser_stopped['state'], 'pending')
        self.assertEqual(browser_stopped['command'], expected_cmd)

        # All stopped: not-running, and command stays try-restart (never starts a stopped browser).
        with patch.object(rel, 'browser_running', return_value=[]):
            all_stopped = rel.browser_restart(paths)
        self.assertEqual(all_stopped['state'], 'not-running')
        self.assertEqual(all_stopped['command'], expected_cmd)

    def test_controller_auto_restart_preserves_browser_in_remaining_display_session_command(self):
        paths = ['templates/om-browser-display.service', 'templates/om-browser-session.service',
                 'lib/om_browser_ctl/server.py']
        with patch.object(rel, 'browser_running', return_value=[
            'om-browser-display.service', 'om-browser-session.service',
            'om-browser.service', 'om-browser-controller.service',
        ]):
            report = rel.browser_restart(paths)
        tx = rel.Transaction('tx-116', 'dev', '2026-12-27T00:00:00+00:00',
                             from_version='0.6.631', to_version='0.6.632')
        tx.browsers = {'main': report}
        tx.services = {'om-browser-controller.service': {'state': 'restarted'}}
        rel._record_controller_activation(tx)
        self.assertEqual(tx.browsers['main']['restart_units'],
                         ['om-browser-display.service', 'om-browser-session.service'])
        self.assertEqual(tx.browsers['main']['command'],
                         'sudo systemctl try-restart om-browser-display.service '
                         'om-browser-session.service om-browser.service')

    def test_a_stopped_unit_or_an_unrelated_change_needs_nothing(self):
        with Harness(a_plan([CONTROLLER_CHANGE])) as h, \
                patch.object(rel, 'browser_running', return_value=['om-browser-controller.socket', 'om-browser-ui.socket']):
            rel.apply('dev')
            tx = h.tx()
        self.assertEqual(tx['browser']['state'], 'not-running', 'listening sockets start the new controller')
        self.assertIn('— OM Browser           not running; it loads the installed code when it starts', h.text())
        self.assertNotIn('CE BROWSER RUNS THE PREVIOUS CODE', h.text())
        self.assertNotIn('OM Browser RUNS THE PREVIOUS CODE', h.text())
        for change in (SOURCE_CHANGE, rel.Change(rel.SOURCE, 'bin/om-browser-mcp', 'rewrite'),
                       rel.Change(rel.SOURCE, 'templates/chromium-policy-om-browser.json', 'rewrite'),
                       rel.Change(rel.SOURCE, 'templates/om-browser.slice', 'rewrite')):
            with self.subTest(change.subject), Harness(a_plan([change])) as h, \
                    patch.object(rel, 'browser_running', side_effect=AssertionError('asked systemd')):
                rel.apply('dev')
                tx = h.tx()
            self.assertIsNone(tx['browser'])
            self.assertNotIn('OM Browser', h.text())
            self.assertNotIn('OM Browser', h.text())

    def test_a_resumed_release_still_names_what_the_failed_run_promoted(self):
        """A failed run may have promoted the source already; the resumed run then sees no change to it."""
        p = a_plan([SOURCE_CHANGE])
        p.resume_of = 'earlier'
        with Harness(p) as h, patch.object(rel, 'browser_running', return_value=['om-browser-controller.service']):
            h.record.write_text(json.dumps({'id': 'earlier', 'role': 'dev', 'started_at': 't', 'status': 'failed',
                                            'to_version': '2.16.0', 'changes': {rel.SOURCE: [CONTROLLER_CHANGE.subject]}}))
            rel.apply('dev')
            tx = h.tx()
        self.assertEqual((tx['browser']['state'], tx['browser']['loaded']), ('pending', [CONTROLLER_CHANGE.subject]))

    def test_what_systemd_says_about_the_units(self):
        running = ['om-browser-display.service', 'om-browser.service', 'om-browser-controller.socket',
                   'om-browser-ui.socket', 'om-browser-ui-tls.socket', 'om-browser-controller.service',
                   'om-browser-tls.socket', 'om-browser-tls.service', 'om-browser-tls-renew.timer']
        answers = {''.join('active\n' if unit in running else 'inactive\n' for unit in rel.BROWSER_UNITS): running,
                   'inactive\n' * len(rel.BROWSER_UNITS): [], '': None, 'active\n': None}
        for out, expected in answers.items():
            with self.subTest(out), patch.object(rel, 'capture', return_value=(0, out)) as cap:
                self.assertEqual(rel.browser_running(), expected)
            self.assertEqual(cap.call_args.args[0], ['systemctl', 'is-active', *rel.BROWSER_UNITS])
        with patch.object(rel, 'browser_running', return_value=None):
            self.assertEqual(rel.browser_restart(['browser/extension/fill.js'])['state'], 'unknown')

    def test_the_terminator_is_reported_without_restarting_or_starting_viewers(self):
        change = rel.Change(rel.SOURCE, 'lib/om_browser_tls.py', 'rewrite')
        with Harness(a_plan([change])) as h, patch.object(rel, 'browser_running', return_value=['om-browser-tls.service']):
            self.assertEqual(rel.apply('dev'), 0)
            tx = h.tx()
        self.assertEqual(tx['browser']['units'], ['om-browser-tls.service'])
        self.assertEqual(tx['browser']['state'], 'pending')
        self.assertEqual(tx['browser']['command'], 'sudo systemctl try-restart om-browser-tls.service')
        self.assertFalse([argv for _, argv in h.argv if any(unit in argv for unit in rel.BROWSER_UNITS)])
        with patch.object(rel, 'browser_running', return_value=[]):
            self.assertEqual(rel.browser_restart([change.subject])['state'], 'not-running')

    def test_every_path_a_running_unit_loaded_counts(self):
        for path in ('lib/om_browser_launch.py', 'lib/om_browser.py', 'lib/om_browser_ctl/server.py',
                     'lib/om_browser_ui/rfb.py', 'lib/om_ws.py', 'bin/om-browser-launch', 'bin/om-browser-controller',
                     'bin/om-browser-native', 'browser/engine/lib/pages.js', 'browser/extension/manifest.json',
                     'browser/guide.md', 'templates/om-browser.service', 'templates/om-browser-controller.socket'):
            self.assertEqual(rel.browser_affected([path]), [path], path)
        self.assertEqual(rel.browser_affected(['lib/om_kit.py', 'templates/om-hermes.service', 'docs/browser/BROWSER.md',
                                               'bin/om-browser-mcp', 'templates/chromium-native-messaging-host.json']), [])
        for instance in instances.INSTANCES.values():
            for path in ('lib/om_work/__init__.py', 'lib/om_work/live_feed.py', 'lib/om_work/projection.py'):
                with self.subTest(instance=instance.name, path=path):
                    self.assertEqual(rel.browser_loaded([path], instance), {path: (instance.unit('-controller'),)})

    def test_every_kit_module_the_running_units_import_directly_counts(self):
        import ast
        lib = ROOT / 'kit/lib'
        kit_modules = {p.stem for p in lib.glob('*.py')} | {p.name for p in lib.iterdir() if p.is_dir()}
        files = [*lib.glob('om_browser_ctl/*.py'), *lib.glob('om_browser_ui/*.py'), lib / 'om_browser_launch.py',
                 lib / 'om_browser_native.py', lib / 'om_ws.py', *(ROOT / 'kit/bin').glob('om-browser-*')]
        imported = set()
        for path in files:
            if path.name == 'om-browser-mcp':
                continue                      # the agents' adapter, not an OM Browser unit
            for n in ast.walk(ast.parse(path.read_text())):
                if isinstance(n, ast.Import):
                    imported |= {a.name.split('.')[0] for a in n.names}
                elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
                    imported.add(n.module.split('.')[0])
        for module in sorted(imported & kit_modules):
            rel_path = 'lib/' + module + ('.py' if (lib / (module + '.py')).is_file() else '/x.py')
            self.assertEqual(rel.browser_affected([rel_path]), [rel_path], module + ' belongs in BROWSER_LOADED')

    def test_terminator_imports_only_settings_from_the_ui_and_every_loaded_module_names_it(self):
        import subprocess
        import sys
        # A clean interpreter sees the actual import graph, unaffected by this suite's controller imports.
        code = '''import json, pathlib, sys
sys.path.insert(0, sys.argv[1])
import om_browser_tls
root = pathlib.Path(sys.argv[1]).resolve()
print(json.dumps({name: str(pathlib.Path(module.__file__).resolve().relative_to(root))
                  for name, module in sys.modules.items() if getattr(module, '__file__', None)
                  and pathlib.Path(module.__file__).resolve().is_relative_to(root)}))
'''
        result = subprocess.run([sys.executable, '-I', '-c', code, str(ROOT / 'kit/lib')],
                                check=True, capture_output=True, text=True, env={})
        loaded = json.loads(result.stdout)
        for name in ('om_browser_ui.server', 'om_browser_ui.web', 'om_browser_ui.rfb', 'om_ws'):
            self.assertNotIn(name, loaded, 'the root TLS process must not load the UI server')
        self.assertIn('om_browser_ui.settings', loaded)
        paths = {'lib/' + path for path in loaded.values()}
        expected = {'lib/om_browser_tls.py', 'lib/om_browser_certs.py', 'lib/om_core.py',
                    'lib/om_settings.py', 'lib/om_browser_instances.py',
                    'lib/om_browser_ui/__init__.py', 'lib/om_browser_ui/settings.py'}
        self.assertEqual(paths, expected, 'review a changed import graph against the restart map')
        with patch.object(rel, 'browser_running', return_value=list(rel.BROWSER_UNITS)):
            for path in paths:
                self.assertIn('om-browser-tls.service', rel.browser_restart([path])['units'], path)
            for path in ('lib/om_browser_ui/server.py', 'lib/om_browser_ui/web.py', 'lib/om_browser_ui/rfb.py', 'lib/om_ws.py'):
                self.assertNotIn('om-browser-tls.service', rel.browser_restart([path])['units'], path)

    def test_every_module_the_controller_imports_restarts_the_controller(self):
        """DELTAB-5: the controller imports om_browser_native (the reserved CE id) beside its own modules, so a change
        to any kit module it imports names the controller, whatever else loaded that module; the same for the native
        host Chromium starts in the browser unit."""
        import ast
        lib = ROOT / 'kit/lib'
        kit_modules = {p.stem for p in lib.glob('*.py')} | {p.name for p in lib.iterdir() if p.is_dir()}

        def imported(files):
            found = set()
            for path in files:
                for n in ast.walk(ast.parse(path.read_text())):
                    if isinstance(n, ast.Import):
                        found |= {a.name.split('.')[0] for a in n.names}
                    elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
                        found.add(n.module.split('.')[0])
            return sorted(found & kit_modules)
        processes = {'om-browser-controller.service': [*lib.glob('om_browser_ctl/*.py'), *lib.glob('om_browser_ui/*.py'),
                                                       ROOT / 'kit/bin/om-browser-controller'],
                     'om-browser.service': [lib / 'om_browser_native.py', ROOT / 'kit/bin/om-browser-native',
                                            lib / 'om_browser_launch.py', ROOT / 'kit/bin/om-browser-launch']}
        for unit, files in processes.items():
            modules = imported(files)
            if unit == 'om-browser-controller.service':
                self.assertIn('om_browser_native', modules)
            else:
                self.assertIn('om_settings', modules)
                self.assertNotIn('om_core', modules)
            for module in modules:
                path = 'lib/' + module + ('.py' if (lib / (module + '.py')).is_file() else '/x.py')
                with self.subTest(unit=unit, module=module):
                    with patch.object(rel, 'browser_running', return_value=list(rel.BROWSER_UNITS)):
                        self.assertIn(unit, rel.browser_restart([path])['units'])
        with patch.object(rel, 'browser_running', return_value=list(rel.BROWSER_UNITS)):
            b = rel.browser_restart(['lib/om_browser_native.py'])
        self.assertEqual(b['command'], 'sudo systemctl try-restart om-browser.service om-browser-controller.service')

    def test_the_plan_names_the_restart_and_changes_nothing(self):
        with patch.object(rel, 'browser_running', return_value=['om-browser.service']):
            p = a_plan([BROWSER_CHANGE])
            p.browser = rel.browser_restart([BROWSER_CHANGE.subject])
        text = rel.render_plan(p)
        self.assertIn('OM Browser            runs the previous code after apply until it restarts (it loaded '
                      'lib/om_browser_launch.py); nothing restarts it', text)
        self.assertIn('when ready: sudo systemctl try-restart ' + ' '.join(LAUNCHER_UNITS), text)
        self.assertEqual(p.as_dict()['browser']['state'], 'pending')
        p.browser = None
        self.assertNotIn('OM Browser', rel.render_plan(p))
        self.assertNotIn('OM Browser', rel.render_plan(p))


class SourceRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.base = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.candidate = self.base / 'reviewed/kit'
        self.installed = self.base / 'installed'
        self.bindir = self.base / 'bin'
        self.bindir.mkdir()
        self.enterContext(patch.multiple(inst, KIT=self.candidate, DEST=self.installed, BINDIR=self.bindir,
                                         ROLLBACK=self.base / 'rollback'))
        self.enterContext(patch.multiple(om_kit, INSTALLED=self.installed, INSTALLED_OWNER=os.getuid(),
                                         INSTALL_FILES=self.base / 'ledger.json'))
        self.enterContext(patch.object(rel, 'KIT', self.candidate))
        self.enterContext(patch.object(rel, 'require_host'))
        self.enterContext(patch.object(inst, 'confirm'))
        self.enterContext(patch.object(om_orca_update, 'management', contextlib.nullcontext))
        self.enterContext(patch.object(om_orca_update, 'lifecycle_guard'))
        self.enterContext(patch.object(rel, 'transaction_lock', lambda role: contextlib.nullcontext()))
        self.enterContext(patch.object(om_kit, 'protected_identity', return_value={
            'commit': 'a' * 40, 'source_tree': 'b' * 40}))
        self.verify = self.enterContext(patch.object(inst, 'verified_source', return_value=True))
        self.completions = self.enterContext(patch.object(inst, 'write_completions'))
        self.enterContext(patch.object(rel, 'browser_controller_restarts', return_value={}))
        for path in ('kit/lib/om_install.py', 'kit/bin/omctl', 'VERSION',
                     *('docs/' + name for name in inst._inventory.RUNTIME_POLICY_DOCUMENTS)):
            source = self.candidate.parent / path
            source.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / path, source)

    def test_fresh_install_recovers_missing_and_damaged_source(self):
        for damaged in (False, True):
            with self.subTest(damaged=damaged), contextlib.redirect_stdout(io.StringIO()):
                if damaged:
                    (self.installed / 'lib/om_install.py').unlink()
                    (self.bindir / 'omctl').unlink()
                self.assertEqual(rel.recovery('dev'), 0)
                self.assertEqual(om_kit.integrity(), ([], False))
                self.assertEqual((self.bindir / 'omctl').resolve(), self.installed / 'bin/omctl')

    def test_current_recovery_refuses_old_kit_even_with_no_installed_source_or_receipt(self):
        (self.candidate / 'lib/om_install.py').write_text('# pre-retirement fixture\n')
        with self.assertRaisesRegex(ValueError, 'requires a Docker-free development kit'):
            rel.recovery('dev')
        self.verify.assert_not_called()
        self.completions.assert_not_called()
        self.assertFalse(self.installed.exists())
        self.assertFalse((self.bindir / 'omctl').exists())

    def test_owner_json_plan_reads_the_candidate_without_installing(self):
        from omctl import cli

        with contextlib.ExitStack() as stack:
            for module, name, result in (
                (cli, 'detect_role', 'dev'), (os, 'geteuid', 1000),
                (rel, 'source_changes', []), (rel, 'config_changes', []), (rel, 'capture', (3, 'inactive')),
                (inst, 'dev_config_document', {}), (inst, 'dropins_drifted', False), (om_orca, 'policy_state', {}),
                (contract, 'inspect', []), (om_machine_update, 'missing_components', {'packages': []}),
                (om_machine_update, 'browser_engine_state', {}), (om_machine_update, 'release_pending', False),
                (rel.Transaction, 'load', None), (rel, 'hermes_changes', []), (rel, 'browser_restarts', {}),
                (rel, 'checkout_version', '5.0.0'), (rel, 'source_sha', 'a' * 40),
            ):
                stack.enter_context(patch.object(module, name, return_value=result))
            output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            self.assertEqual(om_kit.update_main(['plan', '--json'], here=self.candidate), 0)
            self.assertEqual(json.loads(output.getvalue())['data']['role'], 'dev')
        self.verify.assert_not_called()
        self.assertFalse(self.installed.exists())


class ChangedServiceReleaseTests(unittest.TestCase):
    def test_manual_browser_activation_survives_reapply_until_process_is_current(self):
        unit = 'om-browser-tls.service'
        change = rel.Change(rel.SOURCE, 'lib/om_browser_tls.py', 'rewrite')
        old = {'active': 'active', 'started_at_unix': 10, 'main_pid': 101}
        new = {'active': 'active', 'started_at_unix': time.time() + 100, 'main_pid': 102}
        receipt = None

        for plan, process, pending in ((a_plan([change]), old, True), (a_plan(), old, True),
                                       (a_plan(), new, False)):
            with self.subTest(pending=pending, changes=plan.changes), Harness(plan) as h, \
                    patch.object(rel, '_service_facts', return_value={unit: process}), \
                    patch.object(rel, 'browser_running', return_value=[unit]):
                if receipt:
                    h.record.write_text(json.dumps(receipt))
                self.assertEqual(rel.apply('dev'), 0)
                receipt = h.tx()
            self.assertEqual('Service activation pending ' + unit in h.text(), pending)
            self.assertEqual('sudo systemctl try-restart ' + unit in h.text(), pending)

    def test_browser_services_with_separate_activation_are_named(self):
        unit = 'om-browser-tls.service'
        change = rel.Change(rel.SOURCE, 'lib/om_browser_tls.py', 'rewrite')
        with Harness(a_plan([change])) as h, patch.object(rel, '_service_facts', return_value={
            unit: {'active': 'active', 'started_at_unix': 10, 'main_pid': 101},
        }):
            self.assertEqual(rel.apply('dev'), 0)
        self.assertIn('Service activation pending ' + unit, h.text())
        self.assertIn('Stale service ' + unit, h.text())
        self.assertFalse(any(unit in argv and 'try-restart' in argv for _, argv in h.argv))

    def test_apply_restarts_changed_quiet_controller_and_lists_older_services(self):
        main = instances.MAIN.unit('-controller')
        older = 'om-browser-tls.service'
        guard = {'source': 'socket', 'controller': {'pid': 101},
                 'control': {'mode': 'agents', 'lease': None, 'credential_flow': None, 'requests': []},
                 'auth_waits': [], 'downloads': {'in_progress': 0}}
        before = {unit: {'active': 'active', 'started_at_unix': 10, 'main_pid': 101}
                  for unit in (main, older)}
        after = {**before, main: {'active': 'active', 'started_at_unix': time.time() + 100, 'main_pid': 102}}
        change = rel.Change(rel.SOURCE, 'lib/om_browser_download_cap.py', 'rewrite')
        restarted = False

        def facts(names):
            return {unit: state for unit, state in (after if restarted else before).items() if unit in names}

        def systemctl(args, **kwargs):
            nonlocal restarted
            if args == ['systemctl', 'try-restart', main]:
                restarted = True
            return (0, '')

        read_services = rel._service_facts
        with Harness(a_plan([change])) as h, patch.object(rel, 'capture', side_effect=systemctl), \
                patch.object(rel, '_service_facts', side_effect=read_services), \
                patch.object(inst, 'managed_units', return_value={main, older}), \
                patch.object(rel.lane, '_loaded_unit_names', return_value=set()), \
                patch.object(om_browser, 'unit_facts', side_effect=facts), \
                patch.object(om_browser, 'controller_status', return_value=guard):
            self.assertEqual(rel.apply('dev'), 0)
        self.assertTrue(restarted)
        self.assertEqual(h.tx()['services'][main]['state'], 'restarted')
        self.assertIn('Stale service ' + older, h.text())
        self.assertNotIn('Stale service ' + main, h.text())

    def test_apply_defers_busy_or_unreadable_controller_and_retries_unchanged_release(self):
        unit = instances.MAIN.unit('-controller')
        change = CONTROLLER_CHANGE
        status = {'source': 'socket', 'controller': {'pid': 101},
                  'control': {'mode': 'agents', 'lease': None, 'credential_flow': None, 'requests': [],
                              'activity': None, 'waiting': []},
                  'auth_waits': [], 'downloads': {'in_progress': 0}}
        old = {'active': 'active', 'started_at_unix': 10, 'main_pid': 101}
        new = {'active': 'active', 'started_at_unix': time.time() + 100, 'main_pid': 102}
        receipt = None

        for fields, hold in (
            ({'control': {'mode': 'manual'}}, 'the controller is busy'),
            ({'source': 'unavailable'}, 'live controller status unavailable'),
            ({'controller': {}}, 'live controller status unavailable'),
            ({'downloads': {'in_progress': 1}}, 'the controller is busy'),
            ({}, None),
        ):
            with self.subTest(fields=fields):
                plan = a_plan([change] if receipt is None else [])
                live_status = {**status, **fields}
                with Harness(plan) as h, \
                        patch.object(om_browser, 'controller_status', return_value=live_status), \
                        patch.object(rel, '_service_facts', return_value={unit: old}), \
                        patch.object(om_browser, 'unit_facts', return_value={unit: new}), \
                        patch.object(rel, 'capture', return_value=(0, '')) as capture:
                    if receipt:
                        h.record.write_text(json.dumps(receipt))
                    self.assertEqual(rel.apply('dev'), 0)
                    receipt = h.tx()
                restarts = [call.args[0] for call in capture.call_args_list if 'try-restart' in call.args[0]]
                if hold is None:
                    self.assertEqual(restarts, [['systemctl', 'try-restart', unit]])
                    self.assertEqual(receipt['services'][unit]['state'], 'restarted')
                else:
                    self.assertEqual(restarts, [])
                    self.assertEqual(receipt['services'][unit]['state'], 'deferred')
                    self.assertIn(hold, h.text())

    def test_resume_preserves_verified_restart_after_later_transaction_failure(self):
        unit = instances.MAIN.unit('-controller')
        change = rel.Change(rel.SOURCE, 'lib/om_browser_download_cap.py', 'rewrite')
        old = {'active': 'active', 'started_at_unix': 10, 'main_pid': 101}
        new = {'active': 'active', 'started_at_unix': time.time(), 'main_pid': 102}
        with Harness(a_plan([change])) as h, patch.object(rel, '_service_facts', return_value={unit: old}), \
                patch.object(rel, '_controller_deferral', return_value=None), \
                patch.object(om_browser, 'unit_facts', return_value={unit: new}), \
                patch.object(rel, 'activation_pending', side_effect=ValueError('late release failure')):
            with self.assertRaisesRegex(ValueError, 'late release failure'):
                rel.apply('dev')
            receipt = h.tx()
        self.assertEqual(receipt['services'][unit]['state'], 'restarted')

        plan = a_plan()
        plan.resume_of = receipt['id']
        with Harness(plan) as h, patch.object(rel, '_service_facts', return_value={unit: new}):
            h.record.write_text(json.dumps(receipt))
            self.assertEqual(rel.apply('dev'), 0)
        self.assertEqual(h.tx()['services'][unit]['state'], 'current')
        self.assertFalse(any(unit in argv and 'try-restart' in argv for _, argv in h.argv))


class BrowserUnitMappingTests(unittest.TestCase):

    def test_generated_units_do_not_restore_retired_docker_config(self):
        kit = ROOT / 'kit'
        with (patch.object(rel, 'KIT', kit), patch.object(inst, 'DEST', kit),
              patch.object(rel, 'visible_memory_gib', return_value=62.8),
              patch.object(inst, 'visible_memory_gib', return_value=62.8),
              patch.object(inst, 'hermes_admin_state', return_value=None),
              patch.object(inst, 'cleanup_stale_units'),
              patch.object(inst, 'managed_write', return_value=False) as write,
              patch.object(inst, 'run'), patch.object(inst, 'quiet')):
            generated = rel.generated_documents('dev')
            inst.configure_units()
        writes = {call.args[0]: call.args[1] for call in write.call_args_list}
        self.assertNotIn(inst.RETIRED_DOCKER_DAEMON, generated)
        self.assertNotIn(inst.RETIRED_DOCKER_DAEMON, writes)

    @patch.object(rel, 'browser_download_cap_blocks_restart', new=lambda: False)
    def test_b_cli_paths_do_not_add_a_controller_restart(self):
        paths = ['lib/om_browser_agents.py', 'lib/om_release.py']
        controller = 'lib/om_browser_ctl/server.py'
        controllers = {'main': instances.MAIN.unit('-controller')}
        with patch.object(rel, 'browser_running', return_value=list(controllers.values())) as running:
            self.assertEqual(rel.browser_restarts(paths), {})
            running.assert_not_called()
            report = rel.browser_restarts([*paths, controller])
        self.assertEqual(set(report), set(controllers))
        for name, unit in controllers.items():
            with self.subTest(instance=name):
                self.assertEqual(report[name]['loaded'], [controller])
                self.assertEqual(report[name]['units'], [unit])
                command = f'sudo systemctl try-restart {unit}'
                self.assertEqual(report[name]['command'], command)

    def test_cli_dependencies_do_not_restart_the_controller(self):
        paths = ['lib/om_coordinator_launch.py', 'lib/om_orca_restart.py']
        self.assertEqual(rel.browser_loaded(paths, instances.MAIN), {})
        self.assertEqual(rel.browser_loaded(['lib/om_roles_thin.py'], instances.MAIN),
                         {'lib/om_roles_thin.py': ('om-browser-controller.service',)})

    def test_main_unit_order_is_unchanged(self):
        self.assertEqual(rel.browser_units(instances.MAIN), (
            'om-browser-display.service', 'om-browser-session.service', 'om-browser.service',
            'om-browser-controller.socket', 'om-browser-ui.socket', 'om-browser-ui-tls.socket',
            'om-browser-controller.service', 'om-browser-tls.socket', 'om-browser-tls.service',
            'om-browser-tls-renew.service', 'om-browser-tls-renew.timer'))

    def test_shared_templates_map_to_the_selected_instances_units(self):
        i = instances.MAIN
        cases = {'om-browser-display.service': (i.unit('-display'),),
                 'om-browser-openbox.xml': (i.unit('-display'),),
                 'om-browser-session.service': (i.unit('-session'),),
                 'om-browser-bus.conf': (i.unit('-session'),),
                 'om-browser.service': (i.unit(),),
                 'om-browser-controller.service': (i.unit('-controller'),),
                 'om-browser-controller.socket': ('om-browser-controller.socket', i.unit('-controller')),
                 'om-browser-ui.socket': ('om-browser-ui.socket', i.unit('-controller')),
                 'om-browser-ui-tls.socket': ('om-browser-ui-tls.socket', i.unit('-controller'))}
        for name, expected in cases.items():
            path = 'templates/' + name
            with self.subTest(template=name):
                loaded = rel.browser_loaded([path], i)
                self.assertEqual(loaded, {path: expected})

    def test_stage_d_guard_excluded_from_main(self):
        path = 'lib/om_hold.py'
        self.assertEqual(rel.browser_loaded([path], instances.MAIN), {})
        with patch.object(rel, 'browser_running', return_value=list(rel.BROWSER_UNITS)):
            self.assertIsNone(rel.browser_restart([path], instances.MAIN))

    @patch.object(rel, 'browser_download_cap_blocks_restart', new=lambda: False)
    def test_phone_cards_restart_the_main_controller(self):
        path = 'lib/om_phone_cards.py'
        self.assertEqual(rel.browser_loaded([path], instances.MAIN), {path: ('om-browser-controller.service',)})
        controllers = {'main': 'om-browser-controller.service'}
        with patch.object(rel, 'browser_running', return_value=list(controllers.values())):
            report = rel.browser_restarts([path])
        self.assertEqual(set(report), set(controllers))
        for name, unit in controllers.items():
            with self.subTest(instance=name):
                self.assertEqual(report[name]['loaded'], [path])
                self.assertEqual(report[name]['units'], [unit])
                command = f'sudo systemctl try-restart {unit}'
                self.assertEqual(report[name]['command'], command)

    def test_launch_code_maps_to_the_main_display(self):
        paths = ['lib/om_browser_launch.py', 'lib/om_browser_instances.py', 'lib/om_ws.py', 'bin/om-browser-launch']
        for path in paths:
            with self.subTest(path=path):
                main = rel.browser_loaded([path])[path]
                self.assertIn('om-browser-display.service', main)

    def test_registry_changes_cover_the_browser_and_tls(self):
        with patch.object(rel, 'browser_running', return_value=list(rel.BROWSER_UNITS)):
            reports = rel.browser_restarts(['lib/om_browser_instances.py'])
        self.assertEqual(reports['main']['units'], [*LAUNCHER_UNITS, 'om-browser-tls.service'])

    def test_apply_records_the_main_controller_in_both_browser_fields(self):
        with Harness(a_plan([CONTROLLER_CHANGE])) as h, patch.object(
                rel, 'browser_running', return_value=list(rel.BROWSER_UNITS)):
            self.assertEqual(rel.apply('dev'), 0)
            tx = h.tx()
        self.assertEqual(tx['browser']['units'], ['om-browser-controller.service'])
        self.assertEqual(tx['browsers']['main'], tx['browser'])
        self.assertNotIn('phone confirmation', h.text())

    def test_plan_reports_browser_consumers(self):
        with patch.object(rel, 'browser_running', return_value=list(rel.BROWSER_UNITS)):
            reports = rel.browser_restarts(['lib/om_browser_ctl/server.py'])
        p = a_plan()
        p.browsers = reports
        p.browser = reports['main']
        text = rel.render_plan(p)
        self.assertIn(instances.MAIN.title, text)
        self.assertNotIn('phone confirmation', text)
        self.assertEqual(p.as_dict()['browsers'], reports)

    def test_second_resume_retries_controller_activation_after_source_was_promoted(self):
        p = a_plan([SOURCE_CHANGE])
        p.resume_of = 'earlier'
        path = CONTROLLER_CHANGE.subject
        unit = instances.MAIN.unit('-controller')
        old = {'active': 'active', 'started_at_unix': 10, 'main_pid': 101}
        new = {'active': 'active', 'started_at_unix': time.time() + 100, 'main_pid': 102}
        with (Harness(p) as h, patch.object(rel, '_service_facts', return_value={unit: old}),
              patch.object(rel, '_controller_deferral', return_value=None),
              patch.object(om_browser, 'unit_facts', return_value={unit: new}),
              patch.object(rel, 'browser_running', return_value=[unit])):
            h.record.write_text(json.dumps({'id': 'earlier', 'role': 'dev', 'started_at': 't', 'status': 'failed',
                'changes': {rel.SOURCE: [path]}}))
            begin = rel.Transaction.begin
            def fail_early(tx, phase):
                begin(tx, phase)
                if phase == 'promote-source':
                    raise ValueError('early activation retry failure')
            with patch.object(rel.Transaction, 'begin', fail_early), self.assertRaisesRegex(ValueError, 'early activation'):
                rel.apply('dev')
            p.resume_of = h.tx()['id']
            self.assertEqual(rel.apply('dev'), 0)
            self.assertEqual([argv for _, argv in h.argv if 'try-restart' in argv and unit in argv],
                             [['systemctl', 'try-restart', unit]])
            self.assertEqual(h.tx()['services'][unit]['state'], 'restarted')
            self.assertEqual(h.tx()['browsers']['main']['loaded'], [path])

    def test_resume_keeps_controller_activation_for_already_promoted_changes(self):
        i = instances.MAIN
        p = a_plan([SOURCE_CHANGE])
        p.resume_of = 'earlier'
        path = 'templates/om-browser-controller.service'
        unit = i.unit('-controller')
        old = {'active': 'active', 'started_at_unix': 10, 'main_pid': 101}
        new = {'active': 'active', 'started_at_unix': time.time() + 100, 'main_pid': 102}
        with (Harness(p) as h, patch.object(rel, 'browser_running', return_value=list(rel.browser_units(i))),
              patch.object(rel, '_service_facts', return_value={unit: old}),
              patch.object(rel, '_controller_deferral', return_value=None),
              patch.object(om_browser, 'unit_facts', return_value={unit: new})):
            h.record.write_text(json.dumps({'id': 'earlier', 'role': 'dev', 'started_at': 't', 'status': 'failed',
                'to_version': '2.16.0', 'changes': {rel.SOURCE: [path]}}))
            self.assertEqual(rel.apply('dev'), 0)
            report = h.tx()['browsers']['main']
        self.assertEqual(report['loaded'], [path])
        self.assertEqual(report['units'], [unit])
        self.assertEqual(report['state'], 'restarted')
        self.assertEqual(report['restart_units'], [])
        self.assertIsNone(report['command'])


class TransactionRecordTests(unittest.TestCase):
    def test_completed_dev_transaction_binds_the_protected_full_source_commit(self):
        commit = 'b' * 40
        with (
            Harness(a_plan([SOURCE_CHANGE])) as h,
            patch('om_kit.protected_identity', return_value={'commit': commit}),
            patch.object(rel, 'atomic', wraps=rel.atomic) as writes,
        ):
            self.assertEqual(rel.apply('dev'), 0)
            tx = h.tx()
            marker = h.record.with_name(rel.SWEEP_READY_NAME)
            completed_at = datetime.fromisoformat(tx['completed_at']).astimezone(rel.CHINA).isoformat(timespec='seconds')
            self.assertEqual(json.loads(marker.read_text()), {
                'schema_version': 1, 'version': tx['to_version'], 'source_commit': commit,
                'history': [{'version': tx['to_version'], 'source_commit': commit,
                             'completed_at': completed_at}],
                'review_depth_cutover_at': completed_at,
            })
            targets = [call.args[0] for call in writes.call_args_list]
            self.assertEqual(targets.count(marker), 1)
            before_marker = [json.loads(call.args[1]) for call in writes.call_args_list[:targets.index(marker)]
                             if call.args[0] == h.record]
            self.assertTrue(any(record['status'] == 'running' for record in before_marker))
            self.assertEqual(before_marker[-1]['status'], 'complete')
            self.assertEqual(before_marker[-1]['source_commit'], commit)
        self.assertEqual(tx['status'], 'complete')
        self.assertEqual(tx['source_commit'], commit)

    def test_shared_marker_keeps_bounded_dev_history_and_retriggers_cleanup_without_duplicate_history(self):
        plan = a_plan([SOURCE_CHANGE])
        with (Harness(plan) as h, patch.object(om_kit, 'INSTALLED_OWNER', os.getuid()),
              patch.object(om_kit, 'protected_identity') as protected,
              patch.object(rel, 'SWEEP_HISTORY_LIMIT', 2), patch.object(rel, 'atomic', wraps=rel.atomic) as writes):
            marker = h.record.with_name(rel.SWEEP_READY_NAME)
            for index in range(3):
                plan.to_version = f'2.16.{index}'
                protected.return_value = {'commit': f'{index:040x}'}
                self.assertEqual(rel.apply('dev'), 0)
            content = json.loads(marker.read_text())
            self.assertEqual([(r['version'], r['source_commit']) for r in content['history']],
                             [('2.16.1', f'{1:040x}'), ('2.16.2', f'{2:040x}')])
            self.assertTrue(all(r['completed_at'].endswith('+08:00') for r in content['history']))
            plan.changes = []
            self.assertEqual(rel.apply('dev'), 0)
            self.assertEqual(json.loads(marker.read_text()), content)
            self.assertEqual(sum(call.args[0] == marker for call in writes.call_args_list), 4)

    def test_shared_marker_write_retries_keep_first_completion_and_exact_identity(self):
        commit = 'b' * 40
        plan = a_plan([SOURCE_CHANGE])
        with (Harness(plan) as h, patch.object(om_kit, 'INSTALLED_OWNER', os.getuid()),
              patch.object(om_kit, 'protected_identity', return_value={'commit': commit})):
            marker = h.record.with_name(rel.SWEEP_READY_NAME)
            atomic = rel.atomic

            def fail_marker(path, *args):
                if path == marker:
                    raise OSError('receipt write unavailable')
                return atomic(path, *args)

            with patch.object(rel, 'atomic', side_effect=fail_marker):
                with self.assertRaisesRegex(OSError, 'receipt write unavailable'):
                    rel.apply('dev')
                first = h.tx()['install_receipt_at']
                plan.changes = []
                with self.assertRaisesRegex(OSError, 'receipt write unavailable'):
                    rel.apply('dev')
                self.assertEqual(h.tx()['install_receipt_at'], first)
                self.assertFalse(marker.exists())
            self.assertEqual(rel.apply('dev'), 0)
            self.assertEqual(json.loads(marker.read_text())['history'], [{
                'version': plan.to_version, 'source_commit': commit,
                'completed_at': datetime.fromisoformat(first).astimezone(rel.CHINA).isoformat(timespec='seconds'),
            }])

    def test_sweep_marker_is_absent_for_failed_and_unidentified_installs(self):
        commit = 'b' * 40
        for role, source, failed in (('dev', {'commit': commit}, True), ('dev', None, False)):
            with (
                self.subTest(role=role, source=source, failed=failed),
                Harness(a_plan([SOURCE_CHANGE]), integrity=(['Copy changed'], False) if failed else ([], False)) as h,
                patch('om_kit.protected_identity', return_value=source),
            ):
                if failed:
                    with self.assertRaisesRegex(ValueError, 'failed integrity'):
                        rel.apply(role)
                else:
                    self.assertEqual(rel.apply(role), 0)
                self.assertFalse(h.record.with_name(rel.SWEEP_READY_NAME).exists())

    def test_rollback_retention_runs_after_success_under_the_release_lock(self):
        for role in ('dev',):
            held = []

            @contextlib.contextmanager
            def lock(locked_role):
                held.append(locked_role)
                try:
                    yield
                finally:
                    held.pop()

            with self.subTest(role=role), Harness(a_plan([SOURCE_CHANGE])) as h, \
                 patch.object(rel, 'transaction_lock', side_effect=lock):
                def prune(tx, installed, rollback):
                    self.assertEqual(held, [role])
                    self.assertEqual(h.tx()['status'], 'complete')
                    self.assertEqual(tx.role, role)
                    return {'removed': [{'path': 'kit-removed'}], 'bytes_removed': 8192,
                            'blocked': [{'path': 'kit-uncertain', 'reason': 'held'}]}

                h.mocks['prune_rollbacks'].side_effect = prune
                self.assertEqual(rel.apply(role), 0)
                h.mocks['prune_rollbacks'].assert_called_once()
                self.assertEqual(h.tx()['rollback_retention'], {
                    'removed': ['kit-removed'], 'bytes_removed': 8192,
                    'blocked': [{'path': 'kit-uncertain', 'reason': 'held'}]})

    def test_rollback_retention_failure_leaves_accepted_release_complete(self):
        with Harness(a_plan([SOURCE_CHANGE])) as h:
            h.mocks['prune_rollbacks'].side_effect = OSError('fixture')
            self.assertEqual(rel.apply('dev'), 0)
            self.assertEqual(h.tx()['status'], 'complete')
            self.assertEqual(h.tx()['rollback_retention']['removed'], [])
            self.assertEqual(h.tx()['rollback_retention']['blocked'], [{'reason': 'OSError'}])

    def test_record_is_schema_1_with_phases(self):
        with Harness(a_plan([SOURCE_CHANGE])) as h:
            h.mocks['pod_capacity_drift'].return_value = 'total cap is 30 (reviewed 24)'
            rel.apply('dev')
            tx = h.tx()
        self.assertEqual(tx['schema_version'], 1)
        self.assertEqual([p['name'] for p in tx['phases']],
                         ['contract-preflight', 'promote-source', 'reconcile-config', 'admin-migrate', 'stage-policy',
                          'integrity', 'relay-restart', 'hermes-stage', 'browser-engine', 'record'])
        self.assertEqual([p['name'] for p in tx['phases']], [n for n in rel.PHASES if n != 'maintenance'],
                         'the failure report names what was not completed from PHASES')
        self.assertEqual((tx['from_version'], tx['to_version'], tx['source_sha']), ('2.15.1', '2.16.0', 'abc123'))
        self.assertTrue(tx['config_reconciled']); self.assertTrue(tx['completed_at'])
        integrity = next(phase for phase in tx['phases'] if phase['name'] == 'integrity')
        self.assertEqual(integrity['delivery_policy'], {'status': 'drift', 'detail': 'total cap is 30 (reviewed 24)'})

    def test_failure_records_the_phase_and_a_sanitized_detail(self):
        with Harness(a_plan([SOURCE_CHANGE])) as h:
            h.mocks['sync_source'].side_effect = ValueError('copy failed; Authorization: Bearer hunter2secret')
            with self.assertRaises(ValueError):
                rel.apply('dev')
            tx = h.tx()
        self.assertEqual((tx['status'], tx['phase']), ('failed', 'promote-source'))
        self.assertNotIn('hunter2secret', json.dumps(tx))
        self.assertIn('RELEASE UPDATE FAILED', h.text()); self.assertIn('No machine maintenance was started.', h.text())
        self.assertIn('sudo omctl host update apply', h.text())

    def test_interactive_confirmation_stop_before_promote_source_records_stopped_before_changes(self):
        import om_manage
        with Harness(a_plan([SOURCE_CHANGE])) as h:
            h.mocks['sync_source'].side_effect = om_manage.ConfirmationRequired(
                'Replace installed kit SOURCE with this reviewed release?; interactive confirmation required.',
                phrase='INSTALL',
            )
            with self.assertRaises(ValueError):
                rel.apply('dev')
            tx = h.tx()
        self.assertEqual((tx['status'], tx['phase']), ('stopped', 'promote-source'))
        self.assertFalse(tx['installed_release_changed'])
        self.assertEqual(tx['phases'][-1]['status'], 'stopped')
        self.assertTrue(rel.stopped_before_changes(tx))
        self.assertIn('STOPPED BEFORE CHANGES', h.text())
        self.assertNotIn('RELEASE UPDATE FAILED', h.text())
        self.assertNotIn('sudo omctl host update apply', h.text())

        # Older release records that recorded the unambiguous non-interactive INSTALL confirmation stop as failed
        # are recognised; ambiguous legacy cancellation text (shared with REPLACE) stays failed.
        legacy = {
            'status': 'failed', 'phase': 'promote-source', 'installed_release_changed': False,
            'error': {'type': 'ValueError',
                      'detail': 'Replace installed kit SOURCE with this reviewed release?; interactive confirmation required.'},
        }
        self.assertTrue(rel.stopped_before_changes(legacy))
        ambiguous_legacy = {
            'status': 'failed', 'phase': 'promote-source', 'installed_release_changed': False,
            'error': {'type': 'ValueError', 'detail': 'Cancelled; confirmation did not match.'},
        }
        self.assertFalse(rel.stopped_before_changes(ambiguous_legacy))
        # A REPLACE confirmation stop on /usr/local/bin/omctl happens after DEST was replaced, so it stays a failure.
        after_replace = {
            'status': 'failed', 'phase': 'promote-source', 'installed_release_changed': False,
            'error': {'type': 'ValueError',
                      'detail': 'Replace non-symlink command /usr/local/bin/omctl with a managed alias?; interactive confirmation required.'},
        }
        self.assertFalse(rel.stopped_before_changes(after_replace))

    def test_eof_at_install_prompt_stops_before_changes_while_replace_eof_stays_failed(self):
        import om_manage
        # Exercise real om_manage.confirm() with EOFError on INSTALL prompt.
        with (Harness(a_plan([SOURCE_CHANGE])) as h,
              patch.object(om_manage.sys.stdin, 'isatty', return_value=True),
              patch('builtins.input', side_effect=EOFError)):
            h.mocks['sync_source'].side_effect = lambda *_a, **_kw: om_manage.confirm(
                'Replace installed kit SOURCE with this reviewed release?', 'INSTALL')
            with self.assertRaises(ValueError):
                rel.apply('dev')
            tx = h.tx()
        self.assertEqual((tx['status'], tx['phase']), ('stopped', 'promote-source'))
        self.assertTrue(rel.stopped_before_changes(tx))
        self.assertIn('STOPPED BEFORE CHANGES', h.text())
        self.assertNotIn('sudo omctl host update apply', h.text())

        # Exercise real om_manage.confirm() with EOFError on REPLACE prompt (after source promotion).
        with (Harness(a_plan([SOURCE_CHANGE])) as h,
              patch.object(om_manage.sys.stdin, 'isatty', return_value=True),
              patch('builtins.input', side_effect=EOFError)):
            h.mocks['sync_source'].side_effect = lambda *_a, **_kw: om_manage.confirm(
                'Replace non-symlink command /usr/local/bin/omctl with a managed alias?', 'REPLACE')
            with self.assertRaises(ValueError):
                rel.apply('dev')
            tx_replace = h.tx()
        self.assertEqual((tx_replace['status'], tx_replace['phase']), ('failed', 'promote-source'))
        self.assertFalse(rel.stopped_before_changes(tx_replace))
        self.assertIn('RELEASE UPDATE FAILED', h.text())

    def test_an_unwritable_record_never_masks_the_real_failure(self):
        """The operator needs the error that stopped the release, not the error from
        trying to write it down. The record works until the failure, and the disk
        fills exactly when the failure is being recorded."""
        real = rel.Transaction.save

        def save(self, path=None):
            if self.status == 'failed':
                raise OSError('read-only file system')
            return real(self, path)

        with Harness(a_plan([SOURCE_CHANGE])) as h:
            h.mocks['sync_source'].side_effect = ValueError('the real failure')
            with patch.object(rel.Transaction, 'save', save), \
                 patch('sys.stderr', new_callable=io.StringIO) as err:
                with self.assertRaisesRegex(ValueError, 'the real failure'):
                    rel.apply('dev')
            self.assertIn('original one', err.getvalue())

    def test_a_rerun_after_failure_announces_the_resumption(self):
        p = a_plan([SOURCE_CHANGE]); p.resume_of = 'deadbeef'
        with Harness(p) as h:
            rel.apply('dev')
        self.assertIn('Previous release transaction did not complete.', h.text())
        self.assertEqual(h.tx()['resume_of'], 'deadbeef')

    def test_declined_replace_is_reported_not_failed(self):
        with Harness(a_plan([SOURCE_CHANGE]), integrity=(['Managed configuration changed: /etc/x'], False)) as h:
            self.assertEqual(rel.apply('dev'), 1)
            h.mocks['prune_rollbacks'].assert_not_called()
        self.assertEqual(h.tx()['status'], 'complete'); self.assertFalse(h.tx()['config_reconciled'])
        self.assertIn('drift retained', h.text())

    def test_installed_source_drift_after_promotion_fails_the_transaction(self):
        with Harness(a_plan([SOURCE_CHANGE]), integrity=(['Installed source drift: lib/x.py'], False)) as h:
            with self.assertRaises(ValueError):
                rel.apply('dev')
            h.mocks['prune_rollbacks'].assert_not_called()
        self.assertEqual(h.tx()['phase'], 'integrity')

    def test_plan_marks_a_failed_previous_transaction_for_resume(self):
        with tempfile.TemporaryDirectory() as d:
            record = pathlib.Path(d) / 'r.json'
            rel.Transaction('old1', 'dev', 't', status='failed', to_version='2.16.0').save(record)
            with patch.object(rel, 'RECORD', record), patch.object(rel, 'checkout_version', return_value='2.16.0'):
                self.assertEqual(rel.Transaction.load().id, 'old1')


class PlanTests(unittest.TestCase):
    ENGINE = {'state': 'absent', 'detail': 'mocked'}
    FOUND = {'packages': ['fio'], 'targets': ['fio 3.41-1'], 'package_blocked': None, 'tools': [], 'conflicts': [],
             'not_inspectable': []}

    def planning(self, scope=frozenset(), drifted=False, orca_active=True, found=None, changes=None, previous=None):
        # missing_components is patched whole: the real one runs pacman and reads this home, and a
        # mocked test must learn nothing from the machine it runs on (2.24.0 review).
        with patch.object(rel, 'source_changes', return_value=list([SOURCE_CHANGE] if changes is None else changes)), \
             patch.object(rel, 'config_changes', return_value=[]), \
             patch.object(rel, 'capture', return_value=(0 if orca_active else 3, 'active')), \
             patch.object(inst, 'dev_config_document', return_value={'repos': []}), \
             patch.object(om_orca, 'policy_state', return_value={'state': 'CURRENT'}), \
             patch.object(inst, 'dropins_drifted', return_value=drifted), \
             patch.object(contract, 'inspect', return_value=[]), \
             patch.object(om_machine_update, 'missing_components',
                          **({'side_effect': found} if isinstance(found, Exception)
                             else {'return_value': found or self.FOUND})) as missing, \
             patch.object(inst, 'missing_packages', side_effect=AssertionError('read the machine')), \
             patch.object(om_machine_update, 'plan', return_value={'packages': ['a'], 'tools': {'orca': 'v1'},
                                                                   'blocked': {}}) as mplan, \
             patch.object(om_machine_update, 'release_pending', return_value=False), \
             patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.15.1'}), \
             patch('om_toolchain.compare', return_value=[]), \
             patch.object(rel, 'source_sha', return_value='abc'), \
             patch.object(rel, 'checkout_version', return_value='2.16.0'), \
             patch.object(rel, 'hermes_changes', return_value=[]), \
             patch.object(om_machine_update, 'browser_engine_state', return_value=self.ENGINE), \
             patch.object(rel.Transaction, 'load', return_value=previous):
            p = rel.plan('dev', scope=frozenset(scope))
        return p, missing, mplan

    @patch.object(rel, 'browser_download_cap_blocks_restart', new=lambda: False)
    def test_the_plan_names_what_a_running_om_browser_keeps_running(self):
        """DELTAB-11: plan('dev') computes the OM Browser row from the release's own changes and from those of the
        failed run it resumes, so `host update plan` cannot lose "runs the previous code" (R14)."""
        running = ['om-browser.service', 'om-browser-controller.service']
        with patch.object(rel, 'browser_running', return_value=running):
            p = self.planning(changes=[SOURCE_CHANGE, BROWSER_CHANGE])[0]
        self.assertEqual((p.browser['state'], p.browser['loaded'], p.browser['units'], p.browser['running']),
                         ('pending', ['lib/om_browser_launch.py'], LAUNCHER_UNITS, running))
        self.assertEqual(p.as_dict()['browser']['command'], 'sudo systemctl try-restart ' + ' '.join(LAUNCHER_UNITS))
        self.assertIn('OM Browser            runs the previous code after apply until it restarts (it loaded '
                      'lib/om_browser_launch.py); nothing restarts it', rel.render_plan(p))
        failed = rel.Transaction('earlier', 'dev', 't', status='failed', to_version='2.16.0')
        failed.changes = {rel.SOURCE: [CONTROLLER_CHANGE.subject]}
        with patch.object(rel, 'browser_running', return_value=running):
            p = self.planning(previous=failed)[0]
        self.assertEqual((p.resume_of, p.browser['loaded'], p.browser['units']),
                         ('earlier', [CONTROLLER_CHANGE.subject], ['om-browser-controller.service']))
        with patch.object(rel, 'browser_running', side_effect=AssertionError('asked systemd')):
            p = self.planning()[0]
        self.assertIsNone(p.browser)
        self.assertNotIn('OM Browser', rel.render_plan(p))
        self.assertNotIn('OM Browser', rel.render_plan(p))

    def test_default_plan_lists_missing_packages_but_never_discovers_network(self):
        p, missing, mplan = self.planning()
        self.assertTrue(missing.called); self.assertFalse(mplan.called)
        self.assertEqual(p.missing_packages, ['fio']); self.assertIsNone(p.maintenance)
        text = rel.render_plan(p)
        self.assertIn('Maintenance           not requested', text); self.assertIn('fio', text)
        self.assertIn('Restart during apply  NO', text); self.assertIn('No changes made.', text)

    def test_the_plan_shows_what_missing_would_install_and_what_it_would_not(self):
        text = rel.render_plan(self.planning()[0])
        self.assertIn('missing packages: fio (installs fio 3.41-1; nothing installed changes)', text)
        self.assertIn('install them: sudo omctl host update apply --missing', text)
        found = dict(self.FOUND, package_blocked='the sync database is newer than the installed system',
                     tools=['claude'], conflicts=['npm tools vercel ...'], not_inspectable=['junie: refused'])
        text = rel.render_plan(self.planning(found=found)[0])
        for line in ('missing packages: fio (the sync database is newer than the installed system)',
                     'missing tools: claude (at the reviewed pins)', 'not installed: npm tools vercel',
                     'not inspectable: junie: refused', 'install them: sudo omctl host update apply --missing'):
            self.assertIn(line, text)

    def test_a_plan_that_cannot_inspect_the_components_says_so_and_offers_nothing(self):
        # 2.24.0 review: the fallback dropped the tool inspection, and --missing then printed
        # "Nothing declared is missing." with exit 0.
        p = self.planning(found=ValueError('pacman -T could not say'))[0]
        text = rel.render_plan(p)
        self.assertIn('not inspectable: the declared components (pacman -T could not say)', text)
        self.assertNotIn('install them', text)
        self.assertEqual(p.missing_packages, [])

    def test_maintenance_plan_discovers_without_failing_on_the_network(self):
        p, missing, mplan = self.planning(scope=om_machine_update.ALL)
        self.assertEqual(mplan.call_args.kwargs, {'strict': False, 'scope': om_machine_update.ALL})
        self.assertTrue(p.by_class(rel.MAINTENANCE)); self.assertIn('MACHINE MAINTENANCE', rel.render_plan(p))
        self.assertEqual(p.as_dict()['mode'], 'maintenance')
        self.assertEqual(p.as_dict()['maintenance']['scope'], 'all')

    def test_a_system_plan_keeps_orca_running_and_says_so(self):
        p, _, mplan = self.planning(scope={om_machine_update.SYSTEM})
        self.assertEqual(mplan.call_args.kwargs['scope'], {om_machine_update.SYSTEM})
        d = p.as_dict()
        self.assertEqual(d['maintenance']['scope'], 'system')
        self.assertFalse(d['orca']['restart_during_apply'])
        text = rel.render_plan(p)
        self.assertIn('Orca keeps running', text)
        self.assertNotIn('Orca drain required', text)
        self.assertIn('Restart during apply  NO', text)

    def test_the_orca_part_restarts_only_a_running_orca(self):
        for scope in ({om_machine_update.ORCA}, om_machine_update.ALL):
            with self.subTest(sorted(scope)):
                p, *_ = self.planning(scope=scope)
                d = p.as_dict()
                self.assertTrue(d['orca']['restart_during_apply'])
                self.assertEqual(d['maintenance']['scope'], om_machine_update.scope_name(scope))
                text = rel.render_plan(p)
                self.assertIn('Orca drain required: YES (DRAINED)', text)
                self.assertNotIn('Orca keeps running', text)
                p, *_ = self.planning(scope=scope, orca_active=False)
                self.assertFalse(p.as_dict()['orca']['restart_during_apply'])

    def test_a_blocked_part_is_shown_as_blocked_beside_the_rest(self):
        with patch.object(om_machine_update, 'plan', return_value={
                'packages': ['a'], 'tools': {'npm': {'pnpm': '1.0.0'}}, 'blocked': {'orca': 'Orca latest update blocked: x'}}):
            p = a_plan(maintenance=om_machine_update.plan(), scope=om_machine_update.ALL)
        text = rel.render_plan(p)
        self.assertIn('BLOCKED: Orca latest update blocked', text)
        self.assertIn('pnpm', text)

    def test_drifted_dropins_become_a_planned_reconcile(self):
        p, *_ = self.planning(drifted=True)
        reconcile = [c for c in p.by_class(rel.RUNTIME_POLICY) if c.action == 'reconcile']
        self.assertEqual(len(reconcile), 1); self.assertEqual(reconcile[0].requires, ('workspace_policy_reconcile',))

    def test_json_model_is_schema_1(self):
        p, *_ = self.planning()
        d = p.as_dict()
        self.assertEqual(d['schema'], 1); self.assertEqual(d['mode'], 'release')
        self.assertEqual(d['release'], {'installed': '2.15.1', 'candidate': '2.16.0', 'source_sha': 'abc'})
        self.assertEqual(d['orca'], {'running': True, 'restart_during_apply': False,
                                     'pending_activation_after_apply': False, 'policy_state': 'CURRENT'})
        self.assertEqual(d['maintenance']['requested'], False)
        self.assertIsNone(d['maintenance']['scope'])
        self.assertEqual(d['changes'], [{'class': 'SOURCE', 'count': 1}])

    def test_orca_affecting_source_is_runtime_policy_needing_generation(self):
        with patch.object(inst, 'changed_paths', return_value={'new': [], 'changed': ['lib/om_policy.py', 'lib/om_kit.py'], 'removed': []}):
            changes = rel.source_changes()
        self.assertEqual([(c.cls, c.subject) for c in changes], [(rel.RUNTIME_POLICY, 'lib/om_policy.py'), (rel.SOURCE, 'lib/om_kit.py')])




class InstalledVersionTests(unittest.TestCase):
    def test_promotion_carries_the_release_number_and_planning_ignores_it(self):
        src = (ROOT / 'kit/lib/om_install.py').read_text()
        self.assertIn("atomic(stage/'VERSION'", src)
        with tempfile.TemporaryDirectory() as d:
            kit = pathlib.Path(d) / 'kit'; (kit / 'lib').mkdir(parents=True); (kit / 'lib/x.py').write_text('x')
            import hashlib
            man = {'lib/x.py': hashlib.sha256(b'x').hexdigest(), 'VERSION': 'ignored', 'source-manifest.json': 'ignored'}
            self.assertEqual(inst.changed_paths(kit, man), {'new': [], 'changed': [], 'removed': []})




class StatusModelTests(unittest.TestCase):
    """The dashboard is local: it answers from files and cheap probes, never by
    asking upstream what is newest."""

    def setUp(self):
        # Whether this machine has Hermes is a fact about it, never an input to a mocked test.
        self.enterContext(patch('om_orca_update.public_state', return_value=None))
        self.read_hermes_summary = rel.hermes_summary
        patcher = patch.object(rel, 'hermes_summary', return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        # So is its staged Orca activation (#349): nothing staged, in a marker of the test's own.
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.enterContext(patch.object(om_orca, 'PENDING', pathlib.Path(folder.name) / 'orca-pending.json'))

    def model(self, role='dev', **over):
        import om_inventory
        import om_toolchain
        import om_project_contract as contract
        argv, compared = [], []
        base = dict(integrity=([], False), changed={'new': [], 'changed': [], 'removed': []},
                    policy={'state': 'CURRENT', 'disk': 'g', 'running': {'generation': 'g', 'basis': 'record'}, 'pending_marker': None},
                    lock={'status': 'CURRENT', 'drift': []}, pending=False, last=None, tx=None,
                    # The installed tree and the checkout are facts about a machine, supplied
                    # here rather than read: /usr/local/lib/om is absent on a runner.
                    installed={'state': 'ok', 'version': '2.16.0', 'source_commit': 'a' * 40,
                               'source_tree': 'b' * 40, 'manifest_digest': None,
                               'schema_version': 1, 'path': '/usr/local/lib/om/release.json',
                               'detail': None},
                    source={'state': 'ok', 'path': str(ROOT), 'version': '2.16.0', 'clean': True,
                            'head': 'a' * 40, 'tree': 'b' * 40, 'manifest_digest': None},
                    relation='matches')
        base.update(over)
        def compare(root, **kw):
            compared.append(kw)
            if 'compare' in over:
                return over['compare'](root, **kw)
            versions = {tool: '24' if tool == 'node' else 'v1' for tool in om_inventory.TOOLS}
            return [dict(tool=tool, reviewed=version, installed=version, verdict='current')
                    for tool, version in versions.items()]

        with patch.object(om_kit, 'integrity', return_value=base['integrity']), \
             patch.object(om_kit, 'installed_release', return_value=base['installed']), \
             patch.object(om_kit, 'source_state', return_value=base['source'], side_effect=over.get('source_reader')), \
             patch.object(om_kit, 'relation', return_value=base['relation'], side_effect=over.get('relation_reader')), \
             patch.object(om_kit, 'INSTALLED', over.get('installed_root', pathlib.Path('/nonexistent'))), \
             patch.object(inst, 'changed_paths', return_value=base['changed']), \
             patch.object(om_orca, 'policy_state', return_value=base['policy']), \
             patch.object(contract, 'inspect', return_value=[], side_effect=over.get('inspect')), \
             patch.object(om_toolchain, '_metadata',
                          side_effect=over.get('metadata') or om_toolchain.missing), \
             patch.object(om_toolchain, 'compare', side_effect=compare), \
             patch.object(om_machine_update, 'lock_status', return_value=base['lock']), \
             patch.object(om_machine_update, 'candidate_state', return_value=PENDING_CANDIDATE if base['pending'] else None), \
             patch.object(om_machine_update, 'STATE', pathlib.Path('/nonexistent')), \
             patch.object(rel.Transaction, 'load', return_value=base['tx']), \
             patch.object(rel, 'source_sha', return_value='abc'), \
             patch.object(rel, 'capture', side_effect=lambda a, **k: argv.append(list(a)) or (0, '')):
            m = rel.status_model(ROOT / 'kit', role=role)
        if role == 'dev':
            self.assertEqual(compared[0].get('installed_kit'), base['installed']['version'],
                             'the pin table must judge tools against the installed release')
        return m, argv

    def test_status_is_local_only(self):
        m, argv = self.model()
        for a in argv:
            self.assertNotIn(a[0], ('npm', 'curl', 'pacman'))
            self.assertNotIn('ls-remote', a)
        self.assertEqual(m['schema'], 1)
        self.assertEqual(rel.status_exit(m), 0)


    def test_status_renders_rollback_retention_holds_only_when_blocked(self):
        held_tx = rel.Transaction(
            id='4' * 32, role='dev', started_at='2027-01-14T00:00:00+00:00',
            status='complete', from_version='2.15.1', to_version='2.16.0', phase='record',
            rollback_retention={
                'removed': ['/var/lib/om/rollback/kit-1799999998000000000'],
                'bytes_removed': 4096,
                'blocked': [{'path': '/var/lib/om/rollback/kit-1799999999000000000',
                             'reason': 'Mounted; retained.'}],
            },
        )
        m, _ = self.model(role='dev', tx=held_tx)
        rendered = rel.render_status(m)
        self.assertIn('Rollback', rendered)
        self.assertIn('partial (1 removed; held:', rendered)
        self.assertIn('Mounted; retained.', rendered)
        clean_tx = rel.Transaction(
            id='5' * 32, role='dev', started_at='2027-01-14T00:00:00+00:00',
            status='complete', from_version='2.15.1', to_version='2.16.0', phase='record',
            rollback_retention={'removed': [], 'bytes_removed': 0, 'blocked': []},
        )
        m_clean, _ = self.model(role='dev', tx=clean_tx)
        self.assertNotIn('Rollback', rel.render_status(m_clean))

    def test_every_aspect_has_its_own_verdict(self):
        m, _ = self.model()
        self.assertEqual(m['release']['source_state'], 'CURRENT'); self.assertEqual(m['release']['integrity'], 'PASS')
        self.assertTrue(m['config']['reconciled']); self.assertEqual(m['policy']['state'], 'CURRENT')
        self.assertEqual(m['maintenance']['machine_lock']['status'], 'CURRENT'); self.assertIsNone(m['transaction'])
        partial, _ = self.model(lock={'status': 'PARTIAL', 'drift': [], 'unreadable': ['vercel']})
        self.assertIn('not comparable: vercel', rel.render_status(partial))
        text = rel.render_status(m)
        for heading in ('Release', 'Configuration', 'Workspace contract', 'Runtime policy', 'Machine maintenance', 'Previous transaction'):
            self.assertIn(heading, text)
        self.assertNotIn('Why', text)
        failed = dict(m, transaction={'status': 'failed', 'from_version': '4.1.3', 'to_version': '4.1.3', 'phase': 'maintenance',
                                      'error': {'type': 'ValueError', 'detail': 'DNS preflight failed; no package transaction started.'}})
        self.assertIn('Why                   DNS preflight failed; no package transaction started.', rel.render_status(failed))

    def test_status_renders_maintenance_time_locally_without_changing_json_model(self):
        m, _ = self.model()
        m['maintenance']['last'] = {'phase': 'accepted', 'updated_at': '2026-09-27T09:27:29+00:00'}
        from om_core import local_time
        self.assertEqual(m['maintenance']['last']['updated_at'], '2026-09-27T09:27:29+00:00')
        self.assertIn('accepted ' + local_time(m['maintenance']['last']['updated_at']), rel.render_status(m))
        self.assertNotIn('2026-09-27T09:27:29', rel.render_status(m))

    def test_a_source_difference_is_graded_by_which_way_it_points(self):
        """Only a checkout genuinely ahead of the installed release is an update.

        An older, dirty or diverged checkout must not look like a release waiting to be
        installed.
        """
        changed = {'new': ['lib/x.py'], 'changed': [], 'removed': []}
        for stands, expected in (('ahead', 'CHECKOUT_NEWER'), ('behind', 'CHECKOUT_OLDER'),
                                 ('divergent', 'CHECKOUT_DIVERGED'),
                                 ('matches-head-dirty-worktree', 'CHECKOUT_DIRTY'),
                                 ('matches-worktree-unverified', 'CHECKOUT_UNVERIFIED'),
                                 ('matches', 'CHECKOUT_DIFFERS'),
                                 # Kept apart from a known difference: a machine with no
                                 # release record, and every archive install, land here.
                                 ('unknown', 'CHECKOUT_UNVERIFIED')):
            with self.subTest(stands):
                m, _ = self.model(changed=changed, relation=stands)
                self.assertEqual(m['release']['source_state'], expected)
                self.assertEqual(m['release']['relation'], stands)
                self.assertEqual(rel.status_exit(m), 1)
        # Nothing to promote is CURRENT whatever the relation says, and an unreadable
        # manifest is UNKNOWN rather than either answer.
        self.assertEqual(self.model(relation='behind')[0]['release']['source_state'], 'CURRENT')
        with patch.object(inst, 'changed_paths', side_effect=OSError('unreadable')), \
             patch.object(contract, 'inspect', return_value=[]), \
             patch.object(om_machine_update, 'package_versions', return_value={}), \
             patch('om_toolchain.capture', return_value=(127, 'fixture unavailable')), \
             patch.object(om_orca, '_service_facts', return_value=None):
            self.assertEqual(rel.status_model(ROOT / 'kit', role='dev')['release']['source_state'], 'UNKNOWN')

    def test_pins_are_read_from_the_installed_release_when_it_has_them(self):
        """Issue #23: status compared live tools against the checkout's unreviewed proposal.

        The kit directory still supplies the file comparison and the pending-review check;
        only the pin table moves, because that is the one asked about the machine.
        """
        import om_toolchain
        with tempfile.TemporaryDirectory() as folder:
            installed = pathlib.Path(folder) / 'installed'
            (installed / 'templates').mkdir(parents=True)
            (installed / 'templates/toolchain.json').write_text(
                (ROOT / 'kit/templates/toolchain.json').read_text())
            seen = []
            with patch.object(om_kit, 'INSTALLED', installed), \
                 patch.object(om_toolchain, 'compare',
                              side_effect=lambda root, **kw: seen.append(root) or []), \
                 patch.object(om_kit, 'integrity', return_value=([], False)), \
                 patch.object(om_kit, 'installed_release', return_value={
                     'state': 'ok', 'version': '2.16.2', 'source_commit': None,
                     'source_tree': None, 'manifest_digest': None, 'schema_version': 1,
                     'path': str(installed / 'release.json'), 'detail': None}), \
                 patch.object(om_kit, 'source_state', return_value={'state': 'missing'}), \
                 patch.object(inst, 'changed_paths', return_value={'new': [], 'changed': [], 'removed': []}), \
                 patch.object(om_orca, 'policy_state', return_value={'state': 'CURRENT', 'running': {}}), \
                 patch.object(contract, 'inspect', return_value=[]), \
                 patch.object(om_machine_update, 'lock_status', return_value={'status': 'CURRENT', 'drift': []}), \
                 patch.object(om_machine_update, 'candidate_state', return_value=None), \
                 patch.object(om_machine_update, 'STATE', pathlib.Path('/nonexistent')), \
                 patch.object(rel.Transaction, 'load', return_value=None):
                m = rel.status_model(ROOT / 'kit', role='dev')
        self.assertEqual(seen, [installed], 'the pin table must read the installed release')
        self.assertEqual(m['maintenance']['pins_read_from'], str(installed))

    def test_update_status_uses_one_workspace_census_and_keeps_exact_paths_after_a_failed_checkout(self):
        ws = support.WorkspaceHome(repos=('broken', 'valid', 'healthy'))
        self.addCleanup(ws.cleanup)
        (ws.home / 'dev' / 'broken' / '.git').mkdir()
        valid = ws.git_repo('valid')
        ws.git_repo('healthy')
        misplaced = pathlib.Path(ws.t.name) / os.fsdecode(b'outside\rline\nnon-UTF8-\xff')
        subprocess.run(['git', '-C', str(valid), 'worktree', 'add', '-q', str(misplaced), '-b', 'side'],
                       check=True, env=dict(os.environ, HOME=str(ws.home)))
        roots = [str(ws.home / 'dev' / repo) for repo in ws.cfg['repos']]
        answers = {}
        for root in roots:
            git = subprocess.run(['git', '-C', root, 'worktree', 'list', '--porcelain', '-z'],
                                 capture_output=True)
            if git.returncode:
                git.stdout = b'partial Git output'
            answers[root] = git
        findings = []
        workspace_calls = []
        inspect = contract.inspect
        run = subprocess.run

        def confined_list(argv, **kw):
            if argv[:3] != ['/usr/bin/python3', '-I', '-c']:
                return run(argv, **kw)
            self.assertIn("'worktree', 'list', '--porcelain', '-z'", argv[3])
            self.assertEqual(argv[4:], roots)
            def git_list(args, **options):
                self.assertEqual(args, ['/usr/bin/git', '-C', args[2], 'worktree', 'list', '--porcelain', '-z'])
                self.assertEqual(options['timeout'], 2)
                return answers[args[2]]

            output = io.BytesIO()
            with patch.object(subprocess, 'run', side_effect=git_list), \
                 patch.object(sys, 'argv', ['-c', *argv[4:]]), \
                 patch.object(sys, 'stdout', types.SimpleNamespace(buffer=output)):
                exec(compile(argv[3], '<confined census fixture>', 'exec'), {})
            return subprocess.CompletedProcess(argv, 0, output.getvalue())

        def inspect_fixture(**kw):
            with patch.object(om_core, 'as_owner', side_effect=lambda args: workspace_calls.append(args) or args), \
                 patch.object(subprocess, 'run', side_effect=confined_list):
                findings.extend(inspect(**(ws.kwargs() | kw)))
            return findings

        model, _ = self.model(inspect=inspect_fixture)
        self.assertEqual([(row.subject, row.status) for row in findings if row.id == 'git-worktrees'],
                         [('broken', 'NOT_TESTED')])
        self.assertEqual([os.fsencode(row.subject) for row in findings if row.id == 'misplaced-worktree'],
                         [os.fsencode(misplaced)])
        self.assertEqual(model['workspace']['layout'], 'FAIL')
        self.assertEqual(len(workspace_calls), 1)

    def test_workspace_census_reads_bare_records_and_refuses_an_incomplete_transport(self):
        root = pathlib.Path('/fixture/repo')
        payload = b'worktree /fixture/repo\0bare\0\0'
        frame = len(payload).to_bytes(4, 'big') + payload
        answer = subprocess.CompletedProcess([], 0, frame)
        with patch.object(om_core, 'as_owner', side_effect=lambda args: args), \
             patch.object(subprocess, 'run', return_value=answer):
            self.assertEqual(contract._git_worktree_batch([root]), {root: [root]})
            for malformed in (frame[:3], frame[:-1], frame + b'\0'):
                with self.subTest(malformed=malformed):
                    answer.stdout = malformed
                    self.assertEqual(contract._git_worktree_batch([root]), {})

    def test_nonthrowing_git_status_failure_is_unverified_even_when_installed_files_match(self):
        import om_monitor
        read_source, read_relation = om_kit.source_state, om_kit.relation

        def git(argv):
            if argv[-2:] == ['status', '--porcelain']:
                return 128, 'status unavailable'
            return 0, ('b' if argv[-1] == 'HEAD^{tree}' else 'a') * 40

        with patch.object(om_core, 'as_owner', side_effect=lambda cmd: cmd), \
             patch.object(om_core, 'capture', side_effect=git):
            model, _ = self.model(source_reader=read_source, relation_reader=read_relation)
        self.assertEqual(model['release']['relation'], 'matches-worktree-unverified')
        self.assertEqual(model['release']['source_state'], 'CHECKOUT_UNVERIFIED')
        self.assertEqual(rel.status_exit(model), 1)
        findings = {row['key']: row for row in om_monitor.update_status_findings({'data': model})['findings']}
        self.assertEqual(findings['dev/release']['level'], 'UNKNOWN')

    def test_git_status_decode_failure_leaves_integrity_and_transaction_usable(self):
        import om_monitor
        read_source, read_relation = om_kit.source_state, om_kit.relation

        def git(argv):
            if argv[-2:] == ['status', '--porcelain']:
                return 0, b'?? odd-\xff\n'.decode()
            return 0, ('b' if argv[-1] == 'HEAD^{tree}' else 'a') * 40

        failed = rel.Transaction('fixture', 'dev', '2026-11-21T00:00:00Z', status='failed')
        with patch.object(om_core, 'as_owner', side_effect=lambda cmd: cmd), \
             patch.object(om_core, 'capture', side_effect=git):
            model, _ = self.model(source_reader=read_source, relation_reader=read_relation,
                                  integrity=(['Installed tree changed'], False), tx=failed)
        self.assertEqual(model['release']['relation'], 'matches-worktree-unverified')
        findings = {row['key']: row['level'] for row in om_monitor.update_status_findings({'data': model})['findings']}
        self.assertEqual({key: findings[key] for key in ('dev/release', 'dev/release-integrity', 'dev/release-transaction')},
                         {'dev/release': 'UNKNOWN', 'dev/release-integrity': 'FAIL', 'dev/release-transaction': 'FAIL'})

    def test_missing_or_unreadable_installed_pins_never_read_checkout_pins(self):
        import om_monitor
        import om_toolchain
        compare, read_pins = om_toolchain.compare, om_toolchain.pins
        with tempfile.TemporaryDirectory() as folder:
            installed = pathlib.Path(folder)
            for fault in ('missing', 'unreadable'):
                with self.subTest(fault=fault):
                    if fault == 'unreadable':
                        (installed / 'templates').mkdir()
                        (installed / 'templates/toolchain.json').write_text('{}')

                    def read(root):
                        if root == installed and fault == 'unreadable':
                            raise PermissionError('unreadable fixture pin authority')
                        return read_pins(root)

                    with patch.object(om_toolchain, 'pins', side_effect=read) as pin_read:
                        model, _ = self.model(installed_root=installed, compare=compare)
                    pin_read.assert_called_once_with(installed)
                    self.assertEqual(model['maintenance']['pins_read_from'], str(installed))
                    self.assertEqual(model['maintenance']['pins'], [])
                    self.assertEqual(model['release']['source_state'], 'CURRENT')
                    self.assertEqual(rel.status_exit(model), 1)
                    findings = {row['key']: row for row in om_monitor.update_status_findings({'data': model})['findings']}
                    self.assertEqual(findings['dev/toolchain']['level'], 'UNKNOWN')

    def test_partial_pin_authority_cannot_pass_even_when_a_readable_pin_matches(self):
        import om_monitor
        import om_toolchain
        with tempfile.TemporaryDirectory() as folder:
            installed = pathlib.Path(folder)
            (installed / 'templates').mkdir()
            (installed / 'templates/toolchain.json').write_text('{"node_major": 24}')
            model, _ = self.model(installed_root=installed, compare=om_toolchain.compare,
                                  metadata=support.tool_metadata({'node': '24'}))
        node, = [row for row in model['maintenance']['pins'] if row['tool'] == 'node']
        self.assertEqual(node['verdict'], 'current')
        self.assertEqual(model['release']['source_state'], 'CURRENT')
        self.assertEqual(rel.status_exit(model), 1)
        findings = {row['key']: row for row in om_monitor.update_status_findings({'data': model})['findings']}
        self.assertEqual(findings['dev/toolchain']['level'], 'UNKNOWN')
        self.assertIn('pod', findings['dev/toolchain']['detail'])

    def test_missing_pin_keeps_hermes_facts_and_unverified_activation_is_unknown(self):
        import om_monitor
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(rel, 'hermes_summary', side_effect=self.read_hermes_summary), \
             patch.object(om_hermes_update, 'lifecycle', return_value={'mode': 'gateway'}), \
             patch.object(om_hermes_update, 'installed', return_value={'identity': 'v2'}), \
             patch.object(om_hermes_update, 'staged', return_value={'identity': 'v3'}), \
             patch.object(om_hermes_update, 'read_journal', return_value=None):
            for service, running, expected in (('active', 'v1', 'INFO'), ('unknown', None, 'UNKNOWN')):
                with self.subTest(service=service), patch.object(
                        om_hermes_update, 'running', return_value={'state': service, 'identity': running}):
                    model, _ = self.model(installed_root=pathlib.Path(folder))
                    hermes = model['hermes']
                    self.assertEqual((hermes['pin'], hermes['installed'], hermes['staged'], hermes['running']),
                                     (None, 'v2', 'v3', running))
                    findings = {row['key']: row for row in om_monitor.update_status_findings({'data': model})['findings']}
                    self.assertEqual(findings['hermes/activation']['level'], expected)

    def test_an_unidentifiable_installed_release_is_not_a_zero_exit(self):
        """The headline fact being unavailable is not a clean bill of health."""
        m, _ = self.model(installed={'state': 'missing', 'version': None, 'source_commit': None,
                                     'source_tree': None, 'manifest_digest': None,
                                     'schema_version': None, 'path': '/x', 'detail': 'no record'},
                          relation='unknown')
        self.assertEqual(m['release']['installed_state'], 'missing')
        self.assertEqual(rel.status_exit(m), 1)
        self.assertIn('missing', rel.render_status(m))
        self.assertIn('source unknown', rel.render_status(m))

    def test_a_kernel_waiting_for_a_reboot_needs_attention_and_says_so(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(om_core, 'MODULES', pathlib.Path(tmp)):
            (pathlib.Path(tmp) / 'some-newer-kernel').mkdir()
            m, _ = self.model()
            self.assertIs(m['maintenance']['reboot_pending'], True)
            self.assertEqual(rel.status_exit(m), 1)
            self.assertIn('your decision: a new kernel is installed', rel.render_status(m))
            (pathlib.Path(tmp) / os.uname().release).mkdir()
            m, _ = self.model()
            self.assertIs(m['maintenance']['reboot_pending'], False)
            self.assertEqual(rel.status_exit(m), 0)
            self.assertNotIn('Reboot', rel.render_status(m))

    def test_pending_activation_is_reported_with_its_command(self):
        m, _ = self.model(policy={'state': 'PENDING_ACTIVATION', 'disk': 'g2', 'running': {'generation': 'g1', 'basis': 'record'}, 'pending_marker': {}})
        self.assertEqual(rel.status_exit(m), 1)
        text = rel.render_status(m)
        self.assertIn('PENDING ACTIVATION', text); self.assertIn(rel.ACTIVATE, text)

    def test_dev_still_shows_the_whole_picture(self):
        m, _ = self.model(role='dev')
        text = rel.render_status(m)
        self.assertIn('forge', text)
        for section in ('Workspace contract', 'Runtime policy', 'orca'):
            self.assertIn(section, text)
        self.assertNotIn('not applicable', text)

    def test_a_waiting_candidate_names_each_pin_and_the_publication_status(self):
        m, _ = self.model(pending=True)
        self.assertTrue(m['maintenance']['release_review_pending'])
        self.assertEqual([p['tool'] for p in m['maintenance']['candidate']['pins']], ['claude', 'vercel'])
        text = rel.render_status(m)
        self.assertIn('claude 2.1.280 -> 2.1.281, vercel 59.25.4 -> 59.26.0', text)
        self.assertEqual(rel.status_exit(m), 1)
        self.assertIn('Publishing tool versions is not set up yet; it comes with a pull request in part 6.', text)
        quiet, _ = self.model()
        self.assertIsNone(quiet['maintenance']['candidate'])
        self.assertIn('no machine-verified candidate waiting', rel.render_status(quiet))

    def test_attention_states_exit_1(self):
        for over in (dict(changed={'new': ['lib/x.py'], 'changed': [], 'removed': []}),
                     dict(integrity=(['Managed configuration changed: /etc/x'], False)),
                     dict(lock={'status': 'DRIFTED', 'drift': ['arch:vim']}),
                     # A lock holding entries nothing could be compared against is not a pass:
                     # exiting 0 there is how an unanswered question reads as a clean bill.
                     dict(lock={'status': 'PARTIAL', 'drift': [], 'unreadable': ['vercel']}),
                     dict(pending=True),
                     dict(tx=rel.Transaction('x', 'dev', 't', status='failed'))):
            with self.subTest(str(over)[:40]):
                m, _ = self.model(**over)
                self.assertEqual(rel.status_exit(m), 1)

    def test_status_main_prints_the_model_and_envelopes_json(self):
        m = {'release': {'installed': '2.16.0', 'checkout': '2.16.0', 'checkout_sha': 'a', 'source_state': 'CURRENT', 'integrity': 'PASS', 'failures': [],
                         'installed_state': 'ok', 'installed_commit': 'a' * 40, 'installed_detail': None, 'relation': 'matches', 'pending_source': False},
             'config': {'reconciled': True, 'drifted': []}, 'workspace': {'layout': 'PASS', 'authority': 'PASS'},
             'policy': {'state': 'CURRENT', 'disk': 'g', 'running': 'g', 'basis': 'record', 'pending_marker': False},
             'maintenance': {'machine_lock': {'status': 'CURRENT'}, 'pins': [], 'toolchain_drift': [], 'release_review_pending': False, 'last': None},
             'transaction': None, 'schema': 1}
        with patch.object(rel, 'status_model', return_value=m), patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(om_kit.status_main([], here=ROOT / 'kit'), 0)
        self.assertIn('OS UPDATE STATUS', out.getvalue())
        with patch.object(rel, 'status_model', return_value=m), patch('sys.stdout', new_callable=io.StringIO) as out:
            om_kit.status_main(['--json'], here=ROOT / 'kit')
        d = json.loads(out.getvalue())
        self.assertEqual(d['command'], 'update status'); self.assertEqual(d['data']['schema'], 1)


class PlanLayoutTests(unittest.TestCase):
    """The plan the INSTALL question is asked under: every value in one column, and a
    long run of same-action files listed once, every name still shown."""

    def plan(self, n):
        ch = [rel.Change(rel.SOURCE, 'lib/new.py', 'install')]
        ch += [rel.Change(rel.SOURCE, 'lib/m%02d.py' % i, 'rewrite') for i in range(n)]
        return rel.ReleasePlan('dev', '2.18.0', '2.19.0', 'abc', ch, [], False, {'state': 'CURRENT'})

    def test_many_rewrites_are_one_wrapped_run_that_names_every_file(self):
        text = rel.render_plan(self.plan(30))
        self.assertIn('    rewrite (30)', text)
        for i in range(30):
            self.assertIn('lib/m%02d.py' % i, text)
        self.assertLessEqual(max(len(l) for l in text.split('\n')), 96)
        self.assertIn('    install       lib/new.py', text, 'a lone action keeps its own line')

    def test_a_narrow_terminal_gets_the_run_wrapped_once_to_its_width(self):
        from omctl import style
        st = style.Style(color=True, truecolor=True, emoji=True, width=80)
        lines = style.strip(rel.render_plan(self.plan(30), style=st)).split('\n')
        run = [l for l in lines if l.startswith('    rewrite (30)')]
        self.assertEqual(len(run), 1)
        start = lines.index(run[0])
        body = lines[start:start + 8]
        self.assertTrue(all(len(l) <= 80 for l in lines), [l for l in lines if len(l) > 80])
        self.assertTrue(all(l.startswith(' ' * 18) for l in body[1:] if l.startswith('  ') and 'lib/m' in l),
                        'continuations stay under the names, not folded again')

    def test_a_few_changes_keep_one_line_each(self):
        text = rel.render_plan(self.plan(3))
        self.assertEqual(sum(1 for l in text.split('\n') if l.startswith('    rewrite ')), 3)
        self.assertNotIn('rewrite (', text)

    def test_every_section_puts_its_value_in_the_same_column(self):
        text = rel.render_plan(self.plan(1))
        cols = {l.index('2.1') for l in text.split('\n') if l.startswith(('  Installed', '  Candidate'))}
        cols |= {l.index('unchanged') for l in text.split('\n') if 'unchanged' in l}
        cols |= {l.index('not requested') for l in text.split('\n') if 'not requested' in l}
        self.assertEqual(len(cols), 1, cols)


class HermesManagedConfigTests(unittest.TestCase):
    """A release re-renders Hermes's managed configuration. Once the administrator is set up that
    rendering must keep relay mode: without the administrator state it wrote the direct Telegram
    endpoints back (found live after the first system update following the 3.x activation)."""

    def test_the_release_renders_with_the_activation_state(self):
        import om_hermes, om_hermes_paths as hp
        state = {'active': True, 'mode': 'relay'}
        with patch.object(om_hermes_update, 'stage', return_value={'state': 'staged', 'pending': False}), \
             patch.object(om_hermes_update, 'account', return_value=object()), \
             patch.object(om_hermes_update, 'running', return_value={'state': 'inactive'}), \
             patch.object(hp, 'pin_of', return_value={'tag': 'v1'}), \
             patch.object(hp, 'read_admin_state', return_value=state), \
             patch.object(pathlib.Path, 'read_text', return_value='{}'), \
             patch.object(type(hp.MANAGED), 'exists', return_value=True), \
             patch.object(om_hermes, 'ensure_settings', return_value={'s': 1}), \
             patch.object(om_hermes, 'write_managed') as write:
            rel.stage_hermes([])
        write.assert_called_once_with({'s': 1}, state)

    def test_detached_replace_in_hermes_managed_configuration_stops_the_install(self):
        import om_hermes
        import om_hermes_paths as hp
        import om_manage

        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        target = root / 'hermes.yaml'
        target.write_text('owner edit\n')
        with (patch.dict(os.environ, {'OM_DETACHED_RELEASE': '1'}),
              patch.object(om_kit, 'INSTALLED', ROOT / 'kit'),
              patch.object(hp, 'MANAGED', target),
              patch.object(om_manage, 'STATE', root / 'install-files.json'),
              patch.object(om_hermes_update, 'stage', return_value={'state': 'staged', 'pending': False}),
              patch.object(om_hermes_update, 'account', return_value=object()),
              patch.object(hp, 'read_admin_state', return_value={}),
              patch.object(om_hermes, 'ensure_settings', return_value={}),
              patch.object(om_hermes, 'write_managed',
                           side_effect=lambda *_: om_manage.managed_write(target, 'new generated text\n')),
              self.assertRaisesRegex(om_manage.DetachedConfirmationRequired, 'requires REPLACE')):
            rel.stage_hermes([])
        self.assertEqual(target.read_text(), 'owner edit\n')

    def test_controller_retry_leaves_observation_only_service_receipt_alone(self):
        from om_browser_instances import MAIN

        when = '2025-01-01T00:00:00+00:00'
        controller = MAIN.unit('-controller')
        observed = 'om-browser-tls.service'
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        tx = rel.Transaction('a' * 32, 'dev', when)
        facts = {name: {'active': 'active', 'main_pid': 101, 'started_at_unix': 1.0}
                 for name in (controller, observed)}
        with (patch.object(rel, 'RECORD', root / 'receipt.json'),
              patch.object(rel, '_service_inputs', side_effect=[{}, {controller: ['lib/om_browser_ctl/server.py']}]),
              patch.object(rel, '_service_facts', return_value=facts),
              patch.object(rel, '_controller_deferral', return_value='the controller is busy'),
              patch.object(rel, 'capture') as effect):
            tx.begin('record')
            rel.activate_changed_services(tx, [], None)
            tx.save()
            tx = rel.Transaction.load()
            self.assertEqual(tx.services[observed], {'stale': True})
            self.assertEqual(tx.services[controller]['state'], 'deferred')
            rel.activate_changed_services(tx, [], None, only={controller, observed})
        self.assertEqual(tx.services[observed], {'stale': True})
        effect.assert_not_called()


class RetiredKeyPreflightTests(unittest.TestCase):
    """4.1.0 deleted the compat:4.0 readers: a release installs only once no 3.x key remains."""

    def test_the_migration_runs_first_and_a_key_it_cannot_remove_refuses_the_install(self):
        calls = []
        rel.retired_preflight(check=lambda: [], migrate=lambda: calls.append('migrate'))
        self.assertEqual(calls, [], 'nothing to do, nothing run')
        found = iter([['/etc/om/admin.json: repos'], []])
        rel.retired_preflight(check=lambda: next(found), migrate=lambda: calls.append('migrate'))
        self.assertEqual(calls, ['migrate'])
        with self.assertRaisesRegex(ValueError, 'host admin setup apply'):
            rel.retired_preflight(check=lambda: ['/etc/om/hermes.json: edit_projects'], migrate=lambda: None)

    def test_retired_keys_are_found_in_each_file(self):
        import om_admin
        import om_admin_setup
        import om_hermes_paths as hp
        import om_secrets
        with tempfile.TemporaryDirectory() as t:
            t = pathlib.Path(t)
            (t / 'admin.json').write_text(json.dumps({'owner': 'x', 'repos': []}))
            (t / 'hermes.json').write_text(json.dumps({'schema_version': 1}))
            (t / 'catalog.json').write_text(json.dumps({'aliases': {'a': {'capabilities': []}}}))
            with patch.object(om_admin, 'POLICY', t / 'admin.json'), patch.object(hp, 'SETTINGS', t / 'hermes.json'), \
                    patch.object(om_secrets, 'CONFIG', t / 'catalog.json'), \
                    patch.object(om_secrets, 'protected_json', side_effect=lambda path: json.loads(path.read_text())):
                found = om_admin_setup.retired_keys()
        self.assertEqual(found, [str(t / 'admin.json') + ': repos', str(t / 'catalog.json') + ': aliases.capabilities'])


class RetiredManagedConfigTests(unittest.TestCase):
    """Mocked (#657). Retired recorded managed paths are cleaned up on dev:
    unedited/missing without prompting, hand-edited under owner-terminal REPLACE, while
    still-generated and external-writer paths keep their exact existing behavior."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        # The installer's own document must not start from this computer's /etc/om/config.json.
        self.enterContext(patch.object(inst, 'CONFIG', pathlib.Path(folder.name) / 'no-config.json'))

    @staticmethod
    def _sha(raw: bytes) -> str:
        import hashlib
        return hashlib.sha256(raw).hexdigest()

    def _clean_installed(self, root: pathlib.Path) -> pathlib.Path:
        """Minimal installed kit root with a matching manifest so om_kit.integrity() checks
        only the managed-config ledger without failing on installed-source drift."""
        import hashlib
        kit_dir = root / 'installed'
        kit_dir.mkdir()
        sample = kit_dir / 'sample.txt'
        sample.write_text('ok\n')
        manifest = {'sample.txt': hashlib.sha256(sample.read_bytes()).hexdigest()}
        (kit_dir / om_kit.MANIFEST_FILE).write_text(json.dumps(manifest) + '\n')
        return kit_dir

    def test_update_records_only_absent_reserved_entries_after_docker_retirement(self):
        import om_manage

        real_reconcile = rel.reconcile_config
        real_integrity = om_kit.integrity
        stock = b'previous generated configuration\n'
        cases = (
            (None, (0, 'base\npodman'), True),
            (stock, (0, 'base\npodman'), False),
            (b'edited\n', (0, 'base\npodman'), False),
            (None, (0, 'base\ndocker\npodman'), False),
            (None, (1, 'error: could not open database'), False),
            (None, (0, ''), False),
            (None, (0, 'base\nerror: incomplete package result'), False),
        )
        for daemon_content, packages, retired in cases:
            with self.subTest(daemon=daemon_content, packages=packages), tempfile.TemporaryDirectory() as d:
                root = pathlib.Path(d)
                kit_dir = self._clean_installed(root)
                state = root / 'install-files.json'
                daemon = root / 'docker/daemon.json'
                if daemon_content is not None:
                    daemon.parent.mkdir()
                    daemon.write_bytes(daemon_content)
                forgotten = [str(daemon)] if retired else []
                original = {str(daemon): self._sha(stock)}
                state.write_text(json.dumps(original))
                with (Harness(a_plan([SOURCE_CHANGE])) as h, patch.object(om_manage, 'STATE', state),
                      patch.object(om_kit, 'INSTALL_FILES', state),
                      patch.object(om_kit, 'INSTALLED_OWNER', os.getuid()),
                      patch.object(om_kit, 'integrity', side_effect=lambda: real_integrity(kit_dir)),
                      patch.object(inst, 'RETIRED_DOCKER_DAEMON', str(daemon)),
                      patch.object(rel, 'generated_documents', return_value={}),
                      patch.object(rel, 'active_managed_paths', return_value=set()),
                      patch.object(inst, 'dev_config_document', return_value={}),
                      patch.object(inst, 'configure_editor'), patch.object(inst, 'configure_theme'),
                      patch.object(inst, 'write_sudoers'), patch.object(inst, 'dev_configure'),
                      patch.object(inst, 'capture', return_value=packages) as local_packages,
                      patch('omctl.cli.detect_role', return_value='dev')):
                    h.mocks['reconcile_config'].side_effect = real_reconcile
                    before = rel.config_changes('dev')
                    self.assertEqual(sorted(c.subject for c in before if c.subject in original), forgotten)
                    self.assertIn('Managed configuration changed: ' + str(daemon), real_integrity(kit_dir)[0])
                    self.assertEqual(rel.apply('dev'), 0 if retired else 1)
                    phase = next(p for p in h.tx()['phases'] if p['name'] == 'reconcile-config')
                    self.assertEqual(phase.get('retirements', []), forgotten)
                    if retired:
                        self.assertEqual(real_integrity(kit_dir), ([], False))
                        self.assertEqual(rel.reconcile_retired_config('dev')['forgotten'], [])
                    else:
                        self.assertIn('Managed configuration changed: ' + str(daemon), real_integrity(kit_dir)[0])
                    if daemon_content is None:
                        local_packages.assert_called_with(['pacman', '-Qq'])
                    else:
                        local_packages.assert_not_called()
                self.assertEqual(json.loads(state.read_text()), {k: v for k, v in original.items() if k not in forgotten})
                if daemon_content is not None:
                    self.assertEqual(daemon.read_bytes(), daemon_content)

    def test_returning_daemon_keeps_its_file_and_all_reserved_ledger_entries(self):
        import om_manage

        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            daemon = root / 'docker/daemon.json'
            state = root / 'install-files.json'
            original = {str(daemon): self._sha(b'old stock')}
            state.write_text(json.dumps(original))
            managed_retire = om_manage.managed_retire

            def return_daemon(path, **kwargs):
                self.assertEqual(path, str(daemon))
                daemon.parent.mkdir()
                daemon.write_bytes(b'returned daemon')
                return managed_retire(path, **kwargs)

            with (patch.object(om_manage, 'STATE', state),
                  patch.object(inst, 'RETIRED_DOCKER_DAEMON', str(daemon)),
                  patch.object(inst, 'capture', return_value=(0, 'podman')),
                  patch.object(rel, 'active_managed_paths', return_value=set()),
                  patch.object(om_manage, 'managed_retire', side_effect=return_daemon),
                  patch.object(om_manage, 'offer') as offer):
                self.assertEqual(rel.reconcile_retired_config('dev'),
                                 {'removed': [], 'forgotten': [], 'retained': [str(daemon)]})
                offer.assert_not_called()
            self.assertEqual(daemon.read_bytes(), b'returned daemon')
            self.assertEqual(json.loads(state.read_text()), original)

    def test_active_managed_paths_covers_non_plan_and_external_writers(self):
        import om_hermes_paths as hp
        with tempfile.TemporaryDirectory() as d:
            drop_dir = pathlib.Path(d) / 'orca-drop'
            drop_dir.mkdir()
            present_dropin = drop_dir / '50-om-projects.conf'
            present_dropin.write_text('[Service]\n')
            with patch.object(rel, 'visible_memory_gib', side_effect=OSError('no proc')), \
                 patch.object(om_orca, 'DROP', drop_dir):
                dev_active = rel.active_managed_paths('dev')
            for path in (
                '/etc/php/conf.d/60-om.ini',
                '/etc/shells',
                '/etc/systemd/system/om-workloads.slice',
                '/etc/systemd/system/om-browser.slice',
                str(inst.CERT_WINDOW),
                str(hp.MANAGED),
                str(hp.MANAGED_ENV),
                str(om_orca.UNIT),
                '/etc/systemd/system/om-postgresql-dev.service',
                '/etc/systemd/system/om-mariadb-dev.service',
                str(present_dropin),
            ):
                self.assertIn(path, dev_active, path + ' must never be treated as retired on dev')
            self.assertNotIn(str(drop_dir / '10-om-security.conf'), dev_active,
                             'an already-absent retired Orca drop-in may be forgotten')
            for retired in (
                '/etc/bash_completion.d/omctlbox',
                '/etc/php/conf.d/60-ce-devbox.ini',
                '/etc/profile.d/ce-devbox.sh',
                '/etc/sysctl.d/60-ce-devbox.conf',
                '/etc/systemd/journald.conf.d/ce-devbox.conf',
                '/etc/systemd/system/om-monitor-om.service',
            ):
                self.assertNotIn(retired, dev_active)

    def test_native_messaging_retirement_respects_existing_browser_settings(self):
        import om_browser_launch as launch
        import om_manage

        legacy_host = 'com.example.previous_helper'
        new_host = inst.NATIVE_MESSAGING_MANIFEST.stem
        for configured, kept in ((legacy_host, True), (new_host, False), ('invalid', True), (None, False)):
            with self.subTest(configured=configured), tempfile.TemporaryDirectory() as d:
                root = pathlib.Path(d)
                native_dir = root / 'native-messaging-hosts'
                native_dir.mkdir()
                legacy = native_dir / (legacy_host + '.json')
                new = native_dir / (new_host + '.json')
                state = root / 'install-files.json'
                settings_file = root / 'browser.json'
                legacy.write_text('previous manifest')
                state.write_text(json.dumps({str(legacy): self._sha(legacy.read_bytes())}))
                if configured == 'invalid':
                    settings_file.write_text('{')
                elif configured is not None:
                    settings_file.write_text(json.dumps({'schema': 1, 'native_host': configured}))
                read_settings = launch.read_settings

                def install_new_manifest():
                    documents = inst.browser_documents(rel.KIT / 'templates', visible_gib=16)
                    om_manage.managed_write(new, documents[str(new)])

                with (patch.object(om_manage, 'STATE', state),
                      patch.object(inst, 'NATIVE_MESSAGING_HOSTS', native_dir),
                      patch.object(inst, 'NATIVE_MESSAGING_MANIFEST', new),
                      patch.object(inst, 'configure_editor'), patch.object(inst, 'configure_theme'),
                      patch.object(inst, 'write_sudoers'),
                      patch.object(inst, 'dev_configure', side_effect=install_new_manifest),
                      patch.object(rel, 'generated_documents', return_value={}),
                      patch.object(launch, 'read_settings',
                                   side_effect=lambda _: read_settings(settings_file, trusted_uid=os.getuid()))):
                    rel.reconcile_config('dev')

                self.assertTrue(new.is_file())
                installed = json.loads(state.read_text())
                self.assertIn(str(new), installed)
                self.assertEqual(legacy.exists(), kept)
                self.assertEqual(str(legacy) in installed, kept)

    def test_plan_and_apply_reconcile_retired_config_on_dev(self):
        import om_manage
        real_reconcile = rel.reconcile_config
        real_integrity = om_kit.integrity
        for role in ('dev',):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as d:
                root = pathlib.Path(d)
                state = root / 'install-files.json'
                rollback = root / 'rollback'
                kit_dir = self._clean_installed(root)
                active_file = root / 'active.conf'
                active_file.write_text('current stock\n')
                unedited = root / 'ce-devbox.conf'
                unedited.write_text('old stock\n')
                missing = root / 'om-monitor-om.service'
                edited = root / 'ce-devbox.sh'
                edited.write_text('owner edited\n')
                state.write_text(json.dumps({
                    str(active_file): self._sha(b'current stock\n'),
                    str(unedited): self._sha(b'old stock\n'),
                    str(missing): self._sha(b'old unit\n'),
                    str(edited): self._sha(b'old script\n'),
                }, indent=2) + '\n')
                fake_docs = {str(active_file): 'current stock\n'}
                # Plan: reports retired unedited/missing as remove and retired hand-edited as conflict.
                with patch.object(om_manage, 'STATE', state), \
                     patch.object(rel, 'generated_documents', return_value=fake_docs), \
                     patch.object(rel, 'CONFIG', root / 'no-config.json'):
                    changes = rel.config_changes(role)
                by_subject = {c.subject: c for c in changes}
                self.assertNotIn(str(active_file), by_subject)
                self.assertEqual(by_subject[str(unedited)].action, 'remove')
                self.assertEqual(by_subject[str(missing)].action, 'remove')
                self.assertEqual(by_subject[str(edited)].action, 'conflict')
                self.assertIn('REPLACE', by_subject[str(edited)].detail)

                # Apply pass 1: REPLACE declined -> unedited removed, missing forgotten, hand-edited retained (exit 1).
                p = a_plan([SOURCE_CHANGE])
                p.role = role
                with Harness(p) as h, \
                     patch.object(om_manage, 'STATE', state), \
                     patch.object(om_manage, 'ROLLBACK', rollback), \
                     patch.object(om_kit, 'INSTALL_FILES', state), \
                     patch.object(om_kit, 'INSTALLED', kit_dir), \
                     patch.object(om_kit, 'INSTALLED_OWNER', os.getuid()), \
                     patch.object(rel, 'generated_documents', return_value=fake_docs), \
                     patch.object(inst, 'configure_editor'), patch.object(inst, 'configure_theme'), \
                     patch.object(inst, 'write_sudoers'), \
                     patch.object(inst, 'dev_configure', return_value=[]), \
                     patch.object(om_manage.sys.stdin, 'isatty', return_value=True), \
                     patch('builtins.input', return_value=''), \
                     contextlib.redirect_stderr(io.StringIO()):
                    h.mocks['reconcile_config'].side_effect = real_reconcile
                    with patch.object(om_kit, 'integrity', side_effect=lambda: real_integrity(kit_dir)):
                        self.assertEqual(rel.apply(role), 1)
                self.assertFalse(unedited.exists())
                self.assertTrue(edited.exists())
                self.assertEqual(json.loads(state.read_text()), {
                    str(active_file): self._sha(b'current stock\n'),
                    str(edited): self._sha(b'old script\n'),
                })
                self.assertFalse(h.tx()['config_reconciled'])
                self.assertIn('drift retained', h.text())

                # Apply pass 2: REPLACE accepted -> hand-edited backed up, removed and forgotten (exit 0).
                p2 = a_plan([SOURCE_CHANGE])
                p2.role = role
                with Harness(p2) as h2, \
                     patch.object(om_manage, 'STATE', state), \
                     patch.object(om_manage, 'ROLLBACK', rollback), \
                     patch.object(om_kit, 'INSTALL_FILES', state), \
                     patch.object(om_kit, 'INSTALLED', kit_dir), \
                     patch.object(om_kit, 'INSTALLED_OWNER', os.getuid()), \
                     patch.object(rel, 'generated_documents', return_value=fake_docs), \
                     patch.object(inst, 'configure_editor'), patch.object(inst, 'configure_theme'), \
                     patch.object(inst, 'write_sudoers'), \
                     patch.object(inst, 'dev_configure', return_value=[]), \
                     patch.object(om_manage.sys.stdin, 'isatty', return_value=True), \
                     patch('builtins.input', return_value='REPLACE'), \
                     contextlib.redirect_stderr(io.StringIO()):
                    h2.mocks['reconcile_config'].side_effect = real_reconcile
                    with patch.object(om_kit, 'integrity', side_effect=lambda: real_integrity(kit_dir)):
                        self.assertEqual(rel.apply(role), 0)
                self.assertFalse(edited.exists())
                self.assertEqual(json.loads(state.read_text()), {
                    str(active_file): self._sha(b'current stock\n'),
                })
                self.assertTrue(h2.tx()['config_reconciled'])
                self.assertEqual(len(list(rollback.glob('*-ce-devbox.sh'))), 1)

    def test_still_generated_hand_edited_drift_is_reported_as_before_on_dev(self):
        import om_manage
        for role in ('dev',):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as d:
                root = pathlib.Path(d)
                state = root / 'install-files.json'
                active = root / 'om-theme.sh'
                active.write_text('owner edited theme\n')
                state.write_text(json.dumps({str(active): self._sha(b'stock theme\n')}, indent=2) + '\n')
                fake_docs = {str(active): 'stock theme\n'}
                with patch.object(om_manage, 'STATE', state), \
                     patch.object(rel, 'generated_documents', return_value=fake_docs), \
                     patch.object(rel, 'CONFIG', root / 'no-config.json'):
                    changes = rel.config_changes(role)
                    res = rel.reconcile_retired_config(role)
                by_subject = {c.subject: c for c in changes}
                self.assertEqual(by_subject[str(active)].action, 'conflict')
                self.assertNotIn('retired', by_subject[str(active)].detail)
                self.assertEqual(res, {'removed': [], 'forgotten': [], 'retained': []})
                self.assertTrue(active.exists())
                self.assertIn(str(active), json.loads(state.read_text()))
                with patch.object(om_manage, 'STATE', state), \
                     patch.object(om_manage, 'confirm', side_effect=ValueError('REPLACE required')) as confirm, \
                     contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaisesRegex(ValueError, 'REPLACE required'):
                        om_manage.managed_write(active, 'stock theme\n')
                    confirm.assert_called_once_with(
                        'Existing configuration is not the last kit-generated value: ' + str(active),
                        'REPLACE',
                    )

    def test_dev_reconcile_config_real_stale_unit_cleanup_honors_replace_and_daemon_reload_order(self):
        import om_manage
        real_reconcile = rel.reconcile_config
        real_integrity = om_kit.integrity
        for role, stale_name in (('dev', 'om-monitor-om.service'),):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as d:
                root = pathlib.Path(d)
                unit_dir = root / 'systemd'
                unit_dir.mkdir()
                state = root / 'install-files.json'
                rollback = root / 'rollback'
                kit_dir = self._clean_installed(root)

                # Record stale units and stale drop-ins through the real managed writer.
                stock_timer = unit_dir / 'om-retired-stock.timer'
                edited_unit = unit_dir / stale_name
                drop_dir = unit_dir / 'om-retired-drop.service.d'
                drop_dir.mkdir()
                edited_drop = drop_dir / '10-custom.conf'
                mixed_drop_dir = unit_dir / 'om-mixed-drop.service.d'
                mixed_drop_dir.mkdir()
                mixed_managed_drop = mixed_drop_dir / '10-managed.conf'
                mixed_owner_drop = mixed_drop_dir / '99-owner.conf'
                mixed_owner_drop.write_text('[Service]\n# owner unrecorded drop-in\n')
                unrecorded = unit_dir / 'om-unrecorded.service'
                unrecorded.write_text('[Unit]\nDescription=unrecorded\n')
                with patch.object(om_manage, 'STATE', state), patch.object(om_manage, 'ROLLBACK', rollback):
                    om_manage.managed_write(stock_timer, '[Timer]\nOnCalendar=daily\n')
                    om_manage.managed_write(edited_unit, '[Unit]\nDescription=stock\n')
                    om_manage.managed_write(edited_drop, '[Service]\nEnvironment=STOCK=1\n')
                    om_manage.managed_write(mixed_managed_drop, '[Service]\nEnvironment=STOCK_MIXED=1\n')
                # Hand-edit the recorded stale unit and recorded drop-in.
                edited_unit.write_text('[Unit]\nDescription=owner-edited\n')
                edited_drop.write_text('[Service]\nEnvironment=OWNER=1\n')

                def run_pass(answer):
                    events = []
                    prompts = []
                    def fake_capture(argv, **k):
                        if argv[:2] == ['systemctl', 'list-unit-files']:
                            return (0, '')
                        if argv[:2] == ['systemctl', 'is-active']:
                            return (3, 'inactive\n')
                        target = unit_dir / argv[-1]
                        events.append((list(argv), target.exists()))
                        return (0, '')
                    def fake_run(argv, **k):
                        events.append((list(argv), None))
                    def fake_input(prompt=''):
                        prompts.append(prompt)
                        return answer
                    p = a_plan([SOURCE_CHANGE])
                    p.role = role
                    with contextlib.ExitStack() as stack:
                        h = stack.enter_context(Harness(p))
                        for cm in (
                            patch.object(om_manage, 'STATE', state),
                            patch.object(om_manage, 'ROLLBACK', rollback),
                            patch.object(om_kit, 'INSTALL_FILES', state),
                            patch.object(om_kit, 'INSTALLED', kit_dir),
                            patch.object(om_kit, 'INSTALLED_OWNER', os.getuid()),
                            patch.object(inst, 'SYSTEMD_DIR', unit_dir),
                            patch.object(inst, 'DEST', ROOT / 'kit'),
                            patch.object(inst, '_preview_dev_units', return_value=frozenset()),
                            patch.object(inst, 'visible_memory_gib', return_value=62.8),
                            patch.object(inst, 'managed_write', return_value=False),
                            patch.object(inst, 'configure_editor'),
                            patch.object(inst, 'configure_theme'),
                            patch.object(inst, 'write_sudoers'),
                            patch.object(inst, 'write_completions'),
                            patch.object(inst, 'apply_sysctl'),
                            patch.object(inst, 'quiet'),
                            patch.object(inst, 'run', side_effect=fake_run),
                            patch.object(inst, 'capture', side_effect=fake_capture),
                            patch.object(om_manage.sys.stdin, 'isatty', return_value=True),
                            patch('builtins.input', side_effect=fake_input),
                            contextlib.redirect_stderr(io.StringIO()),
                        ):
                            stack.enter_context(cm)
                        stack.enter_context(
                            patch.object(
                                inst, 'dev_configure',
                                side_effect=inst.configure_units,
                            )
                        )
                        h.mocks['reconcile_config'].side_effect = real_reconcile
                        stack.enter_context(patch.object(om_kit, 'integrity', side_effect=lambda: real_integrity(kit_dir)))
                        rc = rel.apply(role)
                    return rc, h, events, prompts

                # Pass 1: decline REPLACE -> unedited & unrecorded cleaned before daemon-reload;
                # hand-edited unit & drop-in retained (prompted once each, never stopped/unlinked);
                # unrecorded owner drop-in preserved while its stock recorded sibling is removed.
                rc1, h1, events1, prompts1 = run_pass('')
                self.assertEqual(rc1, 1)
                self.assertEqual(len(prompts1), 2, 'must prompt once per hand-edited retired path (no double prompt)')
                self.assertFalse(stock_timer.exists())
                self.assertFalse(unrecorded.exists())
                self.assertFalse(mixed_managed_drop.exists())
                self.assertEqual(mixed_owner_drop.read_text(), '[Service]\n# owner unrecorded drop-in\n')
                self.assertTrue(edited_unit.exists())
                self.assertTrue(edited_drop.exists())
                self.assertTrue(drop_dir.is_dir())
                self.assertEqual(sorted(json.loads(state.read_text())), sorted([str(edited_unit), str(edited_drop)]))
                self.assertFalse(h1.tx()['config_reconciled'])
                self.assertIn('drift retained', h1.text())
                cmd1 = [e[0] for e in events1]
                self.assertFalse(any(stale_name in argv for argv in cmd1))
                self.assertIn((['systemctl', 'disable', '--now', 'om-retired-stock.timer'], True), events1)
                self.assertLess(cmd1.index(['systemctl', 'disable', '--now', 'om-retired-stock.timer']),
                                cmd1.index(['systemctl', 'daemon-reload']))
                self.assertLess(cmd1.index(['systemctl', 'disable', '--now', 'om-unrecorded.service']),
                                cmd1.index(['systemctl', 'daemon-reload']))

                # Pass 2: accept REPLACE -> rollback saved, stop/disable before unlink and daemon-reload, ledger cleared;
                # empty drop-in dir removed, non-empty mixed drop-in dir preserves unrecorded owner file.
                rc2, h2, events2, prompts2 = run_pass('REPLACE')
                self.assertEqual(rc2, 0)
                self.assertEqual(len(prompts2), 2)
                self.assertFalse(edited_unit.exists())
                self.assertFalse(edited_drop.exists())
                self.assertFalse(drop_dir.exists())
                self.assertTrue(mixed_drop_dir.is_dir())
                self.assertEqual(mixed_owner_drop.read_text(), '[Service]\n# owner unrecorded drop-in\n')
                self.assertEqual(json.loads(state.read_text()), {})
                self.assertTrue(h2.tx()['config_reconciled'])
                self.assertEqual(len(list(rollback.glob('*-' + stale_name))), 1)
                self.assertEqual(len(list(rollback.glob('*-10-custom.conf'))), 1)
                cmd2 = [e[0] for e in events2]
                self.assertIn((['systemctl', 'disable', '--now', stale_name], True), events2)
                self.assertIn((['systemctl', 'stop', stale_name], True), events2)
                self.assertLess(cmd2.index(['systemctl', 'disable', '--now', stale_name]),
                                cmd2.index(['systemctl', 'daemon-reload']))

                # Pass 3 (repeat run): no prompts, ledger stays empty, unrecorded owner drop-in stays intact.
                rc3, h3, _, prompts3 = run_pass('')
                self.assertEqual(rc3, 0)
                self.assertEqual(prompts3, [])
                self.assertEqual(mixed_owner_drop.read_text(), '[Service]\n# owner unrecorded drop-in\n')
                self.assertEqual(json.loads(state.read_text()), {})
                self.assertTrue(h3.tx()['config_reconciled'])


class CarriedServiceRestartFilterTests(unittest.TestCase):
    def test_carried_restarts_drop_unknown_units_and_keep_stopped_or_uninstalled_os_units(self):
        prior_services = {
            'ce-browser.service': {
                'state': 'manual', 'required_since': 100.0, 'inputs': ['lib/ce_browser.py'],
            },
            'om-browser-display.service': {
                'state': 'manual', 'required_since': 100.0, 'inputs': ['lib/om_browser.py'],
            },
            'om-browser-tls.service': {
                'state': 'manual', 'required_since': 100.0, 'inputs': ['lib/om_browser.py'],
            },
            'om-browser.service': {
                'state': 'manual', 'required_since': 100.0, 'inputs': ['lib/om_browser.py'],
            },
        }
        previous = rel.Transaction(
            'prev-tx', 'dev', '2027-01-01T00:00:00+00:00',
            status='complete', services=prior_services,
        )
        carried = rel._carried_service_restarts(previous, 'dev', False)
        self.assertNotIn('ce-browser.service', carried)
        self.assertEqual(
            set(carried),
            {'om-browser-display.service', 'om-browser-tls.service', 'om-browser.service'},
        )

        facts = {
            'om-browser-display.service': {'active': 'inactive', 'load': 'loaded'},
            'om-browser-tls.service': {'active': 'inactive', 'load': 'not-found'},
            'om-browser.service': {'active': 'active', 'main_pid': 202, 'started_at_unix': 50.0},
        }
        with Harness(a_plan()) as h, patch.object(rel, '_service_facts', return_value=facts):
            previous.save()
            self.assertEqual(rel.apply('dev'), 0)
            services = h.tx()['services']
        self.assertNotIn('ce-browser.service', services)
        self.assertEqual(services['om-browser-display.service']['state'], 'not-running')
        self.assertEqual(services['om-browser-tls.service']['state'], 'not-running')
        self.assertEqual(services['om-browser.service']['state'], 'manual')


class PreflightAndStagingCleanupTests(unittest.TestCase):
    """A2 Before anything changes (#168): read-only preflight, peak space by disk, staging cleanup."""

    def _make_tree(self, root: pathlib.Path, size: int = 4096) -> pathlib.Path:
        (root / 'lib').mkdir(parents=True, exist_ok=True)
        (root / 'bin').mkdir(parents=True, exist_ok=True)
        (root / 'lib/om_install.py').write_text('DOCKER_FREE_DEV_KIT = True\n# ' + ('a' * size) + '\n')
        (root / 'bin/omctl').write_text('#!/bin/sh\necho ok\n')
        (root / 'VERSION').write_text('1.0.0\n')
        (root / inst.RELEASE_FILE).write_text(json.dumps({'version': '1.0.0', 'manifest_digest': '1' * 64}) + '\n')
        manifest = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in root.rglob('*') if p.is_file()}
        (root / inst.MANIFEST_FILE).write_text(json.dumps(manifest, indent=2) + '\n')
        return root

    def _preflight_ctx(self, stack, kit, dest, rollback, record, *, free_by_dev=None, dev_by_path=None):
        import om_manage
        stack.enter_context(patch.object(rel, 'KIT', kit))
        stack.enter_context(patch.object(inst, 'KIT', kit))
        stack.enter_context(patch.object(inst, 'DEST', dest))
        stack.enter_context(patch.object(inst, 'ROLLBACK', rollback))
        stack.enter_context(patch.object(rel, 'RECORD', record))
        stack.enter_context(patch.object(om_manage, 'STATE', record.parent / 'managed.json'))
        stack.enter_context(patch.object(rel, 'config_changes', return_value=[]))
        stack.enter_context(patch.object(rel, '_replace_targets', return_value=({}, {})))
        stack.enter_context(patch.object(inst, 'non_symlink_aliases', return_value=[]))
        stack.enter_context(patch('om_admin_setup.retired_keys', return_value=[]))
        stack.enter_context(patch('om_hold.assert_no_hold'))
        stack.enter_context(patch('om_orca_update.incomplete', return_value=False))
        stack.enter_context(patch('om_orca_update.lifecycle_guard'))
        stack.enter_context(patch('om_orca_restart.recovery_status', return_value=None))
        if dev_by_path is not None:
            real_stat = os.stat

            def fake_stat(p, *a, **kw):
                st = real_stat(p, *a, **kw)
                key = pathlib.Path(p)
                if key in dev_by_path:
                    vals = list(st)
                    vals[stat.ST_DEV] = dev_by_path[key]
                    return os.stat_result(vals)
                return st

            stack.enter_context(patch.object(os, 'stat', side_effect=fake_stat))
        if free_by_dev is not None:
            def fake_statvfs(p):
                dev = os.stat(p).st_dev
                free = free_by_dev[dev]
                return types.SimpleNamespace(f_frsize=1, f_bavail=free)

            stack.enter_context(patch.object(os, 'statvfs', side_effect=fake_statvfs))

    def test_preflight_is_read_only_and_refuses_incompatible_layout(self):
        with tempfile.TemporaryDirectory() as d, contextlib.ExitStack() as stack:
            base = pathlib.Path(d)
            kit = self._make_tree(base / 'kit')
            dest = self._make_tree(base / 'installed')
            rollback = base / 'rollback'
            rollback.mkdir()
            state_dir = base / 'state'
            state_dir.mkdir()
            record = state_dir / 'tx.json'
            staged = dest.parent / '.om-stage-abandoned'
            staged.mkdir()
            self._preflight_ctx(stack, kit, dest, rollback, record)
            report = rel.preflight_apply('dev', candidate_layout='legacy-v0')
            self.assertFalse(report['ok'])
            self.assertTrue(any('layout' in r.lower() for r in report['refusals']))
            self.assertTrue(staged.exists())

    def test_preflight_checks_peak_space_per_distinct_filesystem_and_names_leftovers(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            kit = self._make_tree(base / 'kit', size=256 * 1024)
            dest = self._make_tree(base / 'installed', size=256 * 1024)
            rollback = base / 'rollback'
            rollback.mkdir()
            state_dir = base / 'state'
            state_dir.mkdir()
            record = state_dir / 'tx.json'
            reserve = rel.STAGING_RESERVE_BYTES
            # Same disk: peak is 1.5x kit + reserve (not 2.5x); free sits strictly between 1.5x and 2.5x
            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record,
                                    dev_by_path={dest.parent: 10, rollback: 10, record.parent: 10},
                                    free_by_dev={10: reserve + 420 * 1024})
                ok_same = rel.preflight_apply('dev')
                self.assertTrue(ok_same['ok'], ok_same)
            # Different disks + separate journal disk + leftover .om-stage-* named on low-space refusal
            leftover = dest.parent / '.om-stage-leftover'
            leftover.mkdir()
            (leftover / 'blob').write_bytes(b'x' * (1024 * 1024))
            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record,
                                    dev_by_path={dest.parent: 10, rollback: 20, record.parent: 30},
                                    free_by_dev={10: 1024, 20: 1024, 30: 1024})
                bad_cross = rel.preflight_apply('dev')
                self.assertFalse(bad_cross['ok'])
                self.assertEqual(len(bad_cross['space']), 3)
                self.assertTrue(any('.om-stage-leftover' in r for r in bad_cross['refusals']))
                self.assertTrue(leftover.exists())

    def test_preflight_catches_real_replace_target_hand_edit_and_inspection_errors(self):
        import om_manage
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            kit = self._make_tree(base / 'kit')
            dest = self._make_tree(base / 'installed')
            rollback = base / 'rollback'
            rollback.mkdir()
            state_dir = base / 'state'
            state_dir.mkdir()
            record = state_dir / 'tx.json'
            php_ini = base / '60-om.ini'
            php_ini.write_text('memory_limit = 512M\n')
            state = base / 'managed.json'
            state.write_text(json.dumps({str(php_ini): hashlib.sha256(b'memory_limit = 256M\n').hexdigest()}) + '\n')

            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                stack.enter_context(patch.object(om_manage, 'STATE', state))
                stack.enter_context(patch.object(rel, '_replace_targets',
                                                 return_value=({str(php_ini): 'memory_limit = 256M\n'}, {})))
                rep = rel.preflight_apply('dev')
                self.assertFalse(rep['ok'])
                self.assertIn(str(php_ini), rep['hand_edits'])

            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                stack.enter_context(patch.object(inst, 'non_symlink_aliases', side_effect=PermissionError(13, 'denied', '/usr/local/bin/omctl')))
                stack.enter_context(patch.object(rel, 'config_changes', side_effect=UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'bad')))
                rep = rel.preflight_apply('dev')
                self.assertFalse(rep['ok'])
                self.assertTrue(any('/usr/local/bin/omctl' in r or 'alias' in r.lower() for r in rep['refusals']))
                self.assertTrue(any('managed' in r.lower() or 'utf-8' in r.lower() for r in rep['refusals']))

    def test_preflight_conflicts_single_hold_orca_policy_nonroot_and_unreadable_seat_store(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            kit = self._make_tree(base / 'kit')
            dest = self._make_tree(base / 'installed')
            rollback = base / 'rollback'
            rollback.mkdir()
            state_dir = base / 'state'
            state_dir.mkdir()
            record = state_dir / 'tx.json'

            # Maintenance hold reported ONCE (not duplicated by lifecycle_guard)
            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                stack.enter_context(patch('om_hold.assert_no_hold', side_effect=ValueError('Maintenance hold active')))
                lg = stack.enter_context(patch('om_orca_update.lifecycle_guard', side_effect=ValueError('Maintenance hold active')))
                rep = rel.preflight_apply('dev')
                self.assertFalse(rep['ok'])
                self.assertEqual(len([c for c in rep['conflicts'] if 'hold' in c.lower()]), 1)
                lg.assert_not_called()

            # Incomplete Orca update with empty scope still refuses RUNTIME_POLICY change
            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                stack.enter_context(patch('om_orca_update.incomplete', return_value=True))
                stack.enter_context(patch.object(rel, 'source_changes', return_value=[
                    rel.Change(rel.RUNTIME_POLICY, 'lib/om_policy.py', 'rewrite'),
                ]))
                rep = rel.preflight_apply('dev')
                self.assertFalse(rep['ok'])
                self.assertTrue(any('orca' in c.lower() for c in rep['conflicts']))

            # Non-root PermissionError from private Orca journal falls back to public_state (phase vs TERMINAL)
            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                stack.enter_context(patch.object(os, 'geteuid', return_value=os.getuid() or 65534))
                stack.enter_context(patch('om_orca_update.incomplete', side_effect=PermissionError(13, 'denied')))
                stack.enter_context(patch('om_orca_update.public_state', return_value={'phase': 'accepted'}))
                rep = rel.preflight_apply('dev')
                self.assertTrue(rep['ok'], rep)
            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                stack.enter_context(patch.object(os, 'geteuid', return_value=os.getuid() or 65534))
                stack.enter_context(patch('om_orca_update.incomplete', side_effect=PermissionError(13, 'denied')))
                stack.enter_context(patch('om_orca_update.public_state', return_value={'phase': 'promoted'}))
                stack.enter_context(patch.object(rel, 'source_changes', return_value=[
                    rel.Change(rel.RUNTIME_POLICY, 'lib/om_policy.py', 'rewrite'),
                ]))
                rep = rel.preflight_apply('dev')
                self.assertFalse(rep['ok'])
                self.assertTrue(any('incomplete' in c.lower() for c in rep['conflicts']))
            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                stack.enter_context(patch.object(os, 'geteuid', return_value=os.getuid() or 65534))
                stack.enter_context(patch('om_orca_update.incomplete', side_effect=PermissionError(13, 'denied')))
                stack.enter_context(patch('om_orca_update.public_state', side_effect=ValueError('damaged receipt')))
                rep = rel.preflight_apply('dev')
                self.assertFalse(rep['ok'])
                self.assertTrue(any('damaged receipt' in c.lower() for c in rep['conflicts']))

            # Seat recovery gap uses one clear sentence even for missing-result text
            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                stack.enter_context(patch('om_orca_restart.recovery_status',
                                          return_value='om-orca-restart-report.service has no result for this Orca start'))
                rep = rel.preflight_apply('dev')
                self.assertFalse(rep['ok'])
                self.assertTrue(any('not settled' in c.lower() and 'no result' in c.lower() for c in rep['conflicts']))

            # Unreadable seat-recovery store refuses with a plain conflict sentence
            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                stack.enter_context(patch('om_orca_restart.recovery_status', side_effect=OSError(errno.EIO, 'store unreadable')))
                rep = rel.preflight_apply('dev')
                self.assertFalse(rep['ok'])
                self.assertTrue(any('seat' in c.lower() for c in rep['conflicts']))

            # Unreadable source/dropin during incomplete Orca update refuses cleanly (no traceback)
            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                stack.enter_context(patch('om_orca_update.incomplete', return_value=True))
                stack.enter_context(patch.object(rel, 'source_changes', side_effect=OSError(errno.EIO, 'unreadable kit')))
                rep = rel.preflight_apply('dev')
                self.assertFalse(rep['ok'])
                self.assertTrue(any('policy' in c.lower() and 'unreadable kit' in c.lower() for c in rep['conflicts']))

            # Non-root PermissionError from lifecycle_guard is named in unverified; root still refuses
            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                stack.enter_context(patch.object(os, 'geteuid', return_value=os.getuid() or 65534))
                stack.enter_context(patch('om_orca_update.lifecycle_guard', side_effect=PermissionError(13, 'denied')))
                rep = rel.preflight_apply('dev')
                self.assertTrue(rep['ok'], rep)
                self.assertIn('Orca maintenance', rep['unverified'])
            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                stack.enter_context(patch.object(os, 'geteuid', return_value=0))
                stack.enter_context(patch('om_orca_update.lifecycle_guard', side_effect=PermissionError(13, 'denied')))
                rep = rel.preflight_apply('dev')
                self.assertFalse(rep['ok'])
                self.assertTrue(any('permission denied' in c.lower() for c in rep['conflicts']))

    def test_preflight_retired_dropins_unreadable_managed_files_and_ledger_root_vs_nonroot(self):
        import om_manage
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            kit = self._make_tree(base / 'kit')
            dest = self._make_tree(base / 'installed')
            rollback = base / 'rollback'
            rollback.mkdir()
            state_dir = base / 'state'
            state_dir.mkdir()
            record = state_dir / 'tx.json'
            ledger_file = state_dir / 'managed.json'
            ledger_file.write_text('{}\n')

            # Hand-edited retired Orca drop-in is caught
            retired_drop = base / '20-om-runtime.conf'
            retired_drop.write_text('[Service]\n# owner edit\n')
            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                stack.enter_context(patch.object(rel, '_replace_targets',
                                                 return_value=({}, {str(retired_drop): {'0' * 64}})))
                rep = rel.preflight_apply('dev')
                self.assertFalse(rep['ok'])
                self.assertIn(str(retired_drop), rep['hand_edits'])

            # Retired drop-in unreadable: PermissionError refuses as root, unverified as non-root; EIO refuses for both
            for uid, expect_ok in ((0, False), (os.getuid() or 65534, True)):
                with contextlib.ExitStack() as stack:
                    self._preflight_ctx(stack, kit, dest, rollback, record)
                    stack.enter_context(patch.object(os, 'geteuid', return_value=uid))
                    stack.enter_context(patch.object(rel, '_replace_targets',
                                                     return_value=({}, {str(retired_drop): {'0' * 64}})))
                    stack.enter_context(patch.object(om_manage, 'read_regular_stable',
                                                     side_effect=PermissionError(13, 'denied')))
                    rep = rel.preflight_apply('dev')
                    self.assertEqual(rep['ok'], expect_ok, rep)
                    if expect_ok:
                        self.assertTrue(any(str(retired_drop) in u for u in rep['unverified']))
            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                stack.enter_context(patch.object(rel, '_replace_targets',
                                                 return_value=({}, {str(retired_drop): {'0' * 64}})))
                stack.enter_context(patch.object(om_manage, 'read_regular_stable',
                                                 side_effect=OSError(errno.EIO, 'retired eio')))
                rep = rel.preflight_apply('dev')
                self.assertFalse(rep['ok'])

            # EIO reading existing managed file via _replace_targets and config_changes refuses; absent parent dir does not
            php_ini = base / '60-om.ini'
            php_ini.write_text('memory_limit = 256M\n')
            real_read_bytes = pathlib.Path.read_bytes

            def fail_php_eio(self_path, *a, **kw):
                if self_path == php_ini:
                    raise OSError(errno.EIO, 'disk read error')
                return real_read_bytes(self_path, *a, **kw)

            for uid in (0, os.getuid() or 65534):
                with contextlib.ExitStack() as stack:
                    self._preflight_ctx(stack, kit, dest, rollback, record)
                    stack.enter_context(patch.object(os, 'geteuid', return_value=uid))
                    stack.enter_context(patch.object(rel, '_replace_targets',
                                                     return_value=({str(php_ini): 'memory_limit = 256M\n'}, {})))
                    stack.enter_context(patch.object(rel, 'managed_diff', return_value='not_tested'))
                    stack.enter_context(patch.object(pathlib.Path, 'read_bytes', fail_php_eio))
                    rep = rel.preflight_apply('dev')
                    self.assertFalse(rep['ok'], rep)
                    self.assertTrue(any('disk read error' in r for r in rep['refusals']))
                with contextlib.ExitStack() as stack:
                    self._preflight_ctx(stack, kit, dest, rollback, record)
                    stack.enter_context(patch.object(os, 'geteuid', return_value=uid))
                    stack.enter_context(patch.object(rel, 'config_changes', return_value=[
                        rel.Change(rel.GENERATED_CONFIG, str(php_ini), 'not_tested', ''),
                    ]))
                    stack.enter_context(patch.object(pathlib.Path, 'read_bytes', fail_php_eio))
                    rep = rel.preflight_apply('dev')
                    self.assertFalse(rep['ok'], rep)

            # PermissionError on existing managed file: refuses as root, unverified as non-root
            def fail_php_perm(self_path, *a, **kw):
                if self_path == php_ini:
                    raise PermissionError(13, 'denied')
                return real_read_bytes(self_path, *a, **kw)

            for uid, expect_ok in ((0, False), (os.getuid() or 65534, True)):
                with contextlib.ExitStack() as stack:
                    self._preflight_ctx(stack, kit, dest, rollback, record)
                    stack.enter_context(patch.object(os, 'geteuid', return_value=uid))
                    stack.enter_context(patch.object(rel, '_replace_targets',
                                                     return_value=({str(php_ini): 'memory_limit = 256M\n'}, {})))
                    stack.enter_context(patch.object(rel, 'managed_diff', return_value='not_tested'))
                    stack.enter_context(patch.object(pathlib.Path, 'read_bytes', fail_php_perm))
                    rep = rel.preflight_apply('dev')
                    self.assertEqual(rep['ok'], expect_ok, rep)
                    if expect_ok:
                        self.assertTrue(any(str(php_ini) in u for u in rep['unverified']))

            # Absent parent directory (not_tested) is not a read failure
            missing_target = base / 'no-such-dir' / '60-om.ini'
            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                stack.enter_context(patch.object(rel, '_replace_targets',
                                                 return_value=({str(missing_target): 'x\n'}, {})))
                stack.enter_context(patch.object(rel, 'managed_diff', return_value='not_tested'))
                rep = rel.preflight_apply('dev')
                self.assertTrue(rep['ok'], rep)

            # Malformed (non-dict) ledger refuses cleanly without AttributeError
            ledger_file.write_text('[]\n')
            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                rep = rel.preflight_apply('dev')
                self.assertFalse(rep['ok'])
                self.assertTrue(any('ledger' in r.lower() for r in rep['refusals']))

            # Ledger PermissionError: refuses as root, recorded in unverified as non-root
            real_read_text = pathlib.Path.read_text

            def fail_ledger_perm(self_path, *a, **kw):
                if self_path == ledger_file:
                    raise PermissionError(13, 'denied')
                return real_read_text(self_path, *a, **kw)

            for uid, expect_ok in ((0, False), (os.getuid() or 65534, True)):
                with contextlib.ExitStack() as stack:
                    self._preflight_ctx(stack, kit, dest, rollback, record)
                    stack.enter_context(patch.object(os, 'geteuid', return_value=uid))
                    stack.enter_context(patch.object(pathlib.Path, 'read_text', fail_ledger_perm))
                    rep = rel.preflight_apply('dev')
                    self.assertEqual(rep['ok'], expect_ok, rep)
                    if expect_ok:
                        self.assertIn('Managed file ledger', rep['unverified'])

            def fail_ledger_eio(self_path, *a, **kw):
                if self_path == ledger_file:
                    raise OSError(errno.EIO, 'ledger io error')
                return real_read_text(self_path, *a, **kw)

            for uid in (0, os.getuid() or 65534):
                with contextlib.ExitStack() as stack:
                    self._preflight_ctx(stack, kit, dest, rollback, record)
                    stack.enter_context(patch.object(os, 'geteuid', return_value=uid))
                    stack.enter_context(patch.object(pathlib.Path, 'read_text', fail_ledger_eio))
                    rep = rel.preflight_apply('dev')
                    self.assertFalse(rep['ok'], rep)
                    self.assertTrue(any('ledger io error' in r for r in rep['refusals']))

            # Real config_changes + real managed_diff reuse the first validated ledger read (EIO on reread cannot skip a retired hand edit)
            retired_script = base / 'ce-devbox.sh'
            retired_script.write_text('#!/bin/sh\n# owner edit\n')
            active_doc = base / 'active.conf'
            active_doc.write_text('owner = yes\n')
            ledger_file.write_text(json.dumps({
                str(retired_script): hashlib.sha256(b'#!/bin/sh\n# generated\n').hexdigest(),
                str(active_doc): hashlib.sha256(b'owner = no\n').hexdigest(),
            }) + '\n')
            ledger_reads = 0

            def read_ledger_once(self_path, *a, **kw):
                nonlocal ledger_reads
                if self_path == ledger_file:
                    ledger_reads += 1
                    if ledger_reads > 1:
                        raise OSError(errno.EIO, 'unexpected second ledger read')
                return real_read_text(self_path, *a, **kw)

            with contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(rel, 'KIT', kit))
                stack.enter_context(patch.object(inst, 'KIT', kit))
                stack.enter_context(patch.object(inst, 'DEST', dest))
                stack.enter_context(patch.object(inst, 'ROLLBACK', rollback))
                stack.enter_context(patch.object(rel, 'RECORD', record))
                stack.enter_context(patch.object(om_manage, 'STATE', ledger_file))
                stack.enter_context(patch.object(rel, 'CONFIG', base / 'missing-config.json'))
                stack.enter_context(patch.object(inst, 'dev_config_document', return_value={}))
                stack.enter_context(patch.object(rel, 'generated_documents', return_value={str(active_doc): 'owner = no\n'}))
                stack.enter_context(patch.object(rel, 'active_managed_paths', return_value={str(active_doc)}))
                stack.enter_context(patch.object(rel, '_replace_targets', return_value=({str(active_doc): 'owner = no\n'}, {})))
                stack.enter_context(patch.object(inst, 'non_symlink_aliases', return_value=[]))
                stack.enter_context(patch('om_admin_setup.retired_keys', return_value=[]))
                stack.enter_context(patch('om_hold.assert_no_hold'))
                stack.enter_context(patch('om_orca_update.incomplete', return_value=False))
                stack.enter_context(patch('om_orca_update.lifecycle_guard'))
                stack.enter_context(patch('om_orca_restart.recovery_status', return_value=None))
                stack.enter_context(patch.object(pathlib.Path, 'read_text', read_ledger_once))
                rep = rel.preflight_apply('dev')
                self.assertFalse(rep['ok'], rep)
                self.assertEqual(ledger_reads, 1)
                self.assertIn(str(retired_script), rep['hand_edits'])
                self.assertIn(str(active_doc), rep['hand_edits'])

    def test_hold_set_between_standalone_preflight_and_promotion_still_stops_apply(self):
        with tempfile.TemporaryDirectory() as d, Harness(a_plan([SOURCE_CHANGE])) as h:
            base = pathlib.Path(d)
            kit = self._make_tree(base / 'kit')
            dest = self._make_tree(base / 'installed')
            rollback = base / 'rollback'
            rollback.mkdir()
            state_dir = base / 'state'
            state_dir.mkdir()
            record = state_dir / 'tx.json'
            hold_active = False

            def check_hold(boundary=''):
                if hold_active:
                    raise ValueError('Maintenance hold active')

            with contextlib.ExitStack() as stack:
                self._preflight_ctx(stack, kit, dest, rollback, record)
                stack.enter_context(patch('om_hold.assert_no_hold', side_effect=check_hold))
                pre = rel.preflight_apply('dev')
                self.assertTrue(pre['ok'], pre)

            def arm_hold_at_promote(boundary=''):
                nonlocal hold_active
                if boundary == 'release.promote':
                    hold_active = True
                check_hold(boundary)

            with patch('om_hold.assert_no_hold', side_effect=arm_hold_at_promote):
                with self.assertRaisesRegex(ValueError, 'Maintenance hold active'):
                    rel.apply('dev')
            h.mocks['sync_source'].assert_not_called()


class PodReleaseLaneApplyTests(unittest.TestCase):
    """#530 PR 2: om_release.apply() wires snapshot_pod_prior + place_pod under POD_PLACE_ENABLED (switches off on disk)."""

    @staticmethod
    def _build_os_release(root: pathlib.Path, *, version: str, commit: str, tree: str, manifest_digest: str) -> pathlib.Path:
        root.mkdir(parents=True, exist_ok=True)
        (root / 'bin').mkdir(exist_ok=True)
        (root / 'bin/omctl').write_text('#!/bin/sh\nexit 0\n', encoding='ascii')
        os.chmod(root / 'bin/omctl', 0o755)
        dst_pod = root / 'lib/pod'
        shutil.copytree(ROOT / 'kit/lib/pod', dst_pod, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'))
        os.chmod(dst_pod / 'scripts/pod.py', 0o755)
        for item in dst_pod.rglob('*'):
            if item.is_file() and item != dst_pod / 'scripts/pod.py':
                os.chmod(item, 0o644)
        (root / 'VERSION').write_text(version + '\n', encoding='ascii')
        os.chmod(root / 'VERSION', 0o644)
        release_doc = {
            'schema_version': 1, 'version': version,
            'source_commit': commit, 'source_tree': tree, 'manifest_digest': manifest_digest,
        }
        (root / 'release.json').write_text(json.dumps(release_doc, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        os.chmod(root / 'release.json', 0o644)
        manifest = {
            p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob('*')) if p.is_file() and '__pycache__' not in p.parts
        }
        (root / 'source-manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        os.chmod(root / 'source-manifest.json', 0o644)
        os.chmod(root, 0o755)
        for item in root.rglob('*'):
            if item.is_dir():
                os.chmod(item, 0o755)
        return root

    def _lane_stack(self, stack, base: pathlib.Path, dest: pathlib.Path, home: pathlib.Path, rollback: pathlib.Path):
        import om_release_lane as lane, om_toolchain
        e = stack.enter_context
        for name, value in (('INSTALLED', dest), ('ROLLBACK', rollback), ('RECORD', base / 'release-lane.json'),
                            ('ROOT_UID', os.getuid()), ('INSTALL_LANE_ENABLED', True), ('POD_PLACE_ENABLED', True)):
            e(patch.object(lane, name, value))
        e(patch.object(inst, 'DEST', dest))
        e(patch.object(om_kit, 'INSTALLED', dest))
        e(patch.object(om_kit, 'protected_identity', return_value={'origin': 'checkout', 'commit': '4' * 40, 'tree': '5' * 40}))
        e(patch.object(rel, 'HOME', home))
        e(patch.object(om_toolchain, 'HOME', home))
        e(patch.object(rel, '_read_control_stop', return_value=('normal', 0)))
        e(patch.object(lane, '_prepare_units', return_value={'boot_id': 'a' * 32, 'monotonic_us': 1, 'states': {}}))
        e(patch.object(lane, '_check_services', return_value=({'status': 'pass', 'detail': 'services_ok'}, [])))
        e(patch.object(lane, '_default_command_check', return_value=('pass', 'command_ok')))
        e(patch('om_hold.assert_no_hold'))
        return lane

    def test_switches_stay_off_on_disk(self):
        import om_release_lane as lane
        self.assertTrue(lane.INSTALL_LANE_ENABLED)
        self.assertTrue(lane.POD_PLACE_ENABLED)
        self.assertFalse(lane.AUTO_RETURN_ENABLED)
        self.assertFalse(lane.BOOT_RESUME_ENABLED)

    def test_apply_snapshots_prior_places_os_pod_and_reconciles_machine_lock(self):
        import om_pod_install
        real_reconcile = rel.reconcile_pod_lock
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            home, dest, rollback = base / 'home', base / 'installed', base / 'rollback'
            home.mkdir(); rollback.mkdir()
            self._build_os_release(dest, version='0.6.719', commit='1' * 40, tree='2' * 40, manifest_digest='3' * 64)
            cand = self._build_os_release(base / 'cand', version='0.6.720', commit='4' * 40, tree='5' * 40, manifest_digest='6' * 64)
            om_pod_install.place(dest, home=home, env={})

            plan = a_plan([SOURCE_CHANGE], installed='0.6.719')
            plan.to_version = '0.6.720'
            order = []

            def promote(*_a, **kw):
                order.append('sync_source')
                before_ex = kw.get('before_exchange')
                if before_ex is not None:
                    before_ex(cand)
                dest.rename(rollback / 'kit-1')
                cand.rename(dest)

            with Harness(plan) as h, contextlib.ExitStack() as stack:
                lane = self._lane_stack(stack, base, dest, home, rollback)
                lock = base / 'lock.json'
                lock.write_text(json.dumps({'schema_version': 1, 'versions': {'pod': '0.6.719'}}), encoding='utf-8')
                stack.enter_context(patch.object(om_machine_update, 'LOCK', lock))
                stack.enter_context(patch.object(rel, 'reconcile_pod_lock', side_effect=real_reconcile))
                orig_snap = lane.snapshot_pod_prior

                def track_snap(*a, **kw):
                    order.append('snapshot_pod_prior')
                    return orig_snap(*a, **kw)

                stack.enter_context(patch.object(lane, 'snapshot_pod_prior', side_effect=track_snap))
                h.mocks['sync_source'].side_effect = promote
                rc = rel.apply('dev')

            self.assertEqual(rc, 0)
            self.assertEqual(order, ['snapshot_pod_prior', 'sync_source'])
            rec = json.loads((base / 'release-lane.json').read_text(encoding='utf-8'))
            self.assertEqual(rec['status'], 'COMPLETE')
            self.assertEqual(rec['pod']['state'], 'placed')
            self.assertEqual(rec['pod']['prior_version'], '0.6.719')
            self.assertTrue(pathlib.Path(rec['pod']['snapshot_path']).is_dir())
            self.assertEqual(json.loads(lock.read_text(encoding='utf-8'))['versions']['pod'], '0.6.720')
            ver = subprocess.run([str(home / '.local/bin/pod'), '--version'], cwd=home,
                                 env={'PATH': '/usr/bin:/bin', 'HOME': str(home), 'PYTHONDONTWRITEBYTECODE': '1'},
                                 capture_output=True, text=True, timeout=15)
            self.assertEqual(ver.returncode, 0, ver.stderr)
            self.assertEqual(ver.stdout.strip(), '0.6.720')

    def test_apply_defers_pod_on_active_caller_without_failing_os_install_and_resumes(self):
        import fcntl, om_pod_install
        real_reconcile = rel.reconcile_pod_lock
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            home, dest, rollback = base / 'home', base / 'installed', base / 'rollback'
            home.mkdir(); rollback.mkdir()
            self._build_os_release(dest, version='0.6.719', commit='1' * 40, tree='2' * 40, manifest_digest='3' * 64)
            cand = self._build_os_release(base / 'cand', version='0.6.720', commit='4' * 40, tree='5' * 40, manifest_digest='6' * 64)
            om_pod_install.place(dest, home=home, env={})

            plan = a_plan([SOURCE_CHANGE], installed='0.6.719')
            plan.to_version = '0.6.720'

            def promote(*_a, **kw):
                before_ex = kw.get('before_exchange')
                if before_ex is not None:
                    before_ex(cand)
                dest.rename(rollback / 'kit-1')
                cand.rename(dest)

            rt_lock = home / '.local/share/pod/.runtime.lock'
            fd = os.open(rt_lock, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                with Harness(plan) as h, contextlib.ExitStack() as stack:
                    lane = self._lane_stack(stack, base, dest, home, rollback)
                    lock = base / 'lock.json'
                    lock.write_text(json.dumps({'schema_version': 1, 'versions': {'pod': '0.6.719'}}), encoding='utf-8')
                    stack.enter_context(patch.object(om_machine_update, 'LOCK', lock))
                    stack.enter_context(patch.object(rel, 'reconcile_pod_lock', side_effect=real_reconcile))
                    h.mocks['sync_source'].side_effect = promote
                    rc = rel.apply('dev')
                    output = h.text()
                self.assertEqual(rc, 0)
                self.assertIn('Pod not placed yet', output)
                rec = json.loads((base / 'release-lane.json').read_text(encoding='utf-8'))
                self.assertEqual(rec['status'], 'COMPLETE')
                self.assertEqual(rec['pod']['state'], 'waiting_place')
                self.assertEqual(json.loads(lock.read_text(encoding='utf-8'))['versions']['pod'], '0.6.719')
                ver_before = subprocess.run([str(home / '.local/bin/pod'), '--version'], cwd=home,
                                            env={'PATH': '/usr/bin:/bin', 'HOME': str(home), 'PYTHONDONTWRITEBYTECODE': '1'},
                                            capture_output=True, text=True, timeout=15)
                self.assertEqual(ver_before.stdout.strip(), '0.6.719')
            finally:
                os.close(fd)

            with contextlib.ExitStack() as stack:
                lane = self._lane_stack(stack, base, dest, home, rollback)
                stack.enter_context(patch.object(rel, 'transaction_lock', lambda _role: contextlib.nullcontext()))
                resumed = lane.resume_pod()
            self.assertEqual(resumed['pod']['state'], 'placed')
            ver_after = subprocess.run([str(home / '.local/bin/pod'), '--version'], cwd=home,
                                       env={'PATH': '/usr/bin:/bin', 'HOME': str(home), 'PYTHONDONTWRITEBYTECODE': '1'},
                                       capture_output=True, text=True, timeout=15)
            self.assertEqual(ver_after.stdout.strip(), '0.6.720')

    def test_apply_holds_before_exchange_when_prior_pod_snapshot_refuses(self):
        import om_pod_install
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            home, dest, rollback = base / 'home', base / 'installed', base / 'rollback'
            home.mkdir(); rollback.mkdir()
            self._build_os_release(dest, version='0.6.719', commit='1' * 40, tree='2' * 40, manifest_digest='3' * 64)
            foreign = home / '.local/bin/pod'
            foreign.parent.mkdir(parents=True, exist_ok=True)
            foreign.write_text('#!/bin/sh\necho foreign\n', encoding='ascii')

            with Harness(a_plan([SOURCE_CHANGE], installed='0.6.719')) as h, contextlib.ExitStack() as stack:
                lane = self._lane_stack(stack, base, dest, home, rollback)
                with self.assertRaises(om_pod_install.PodInstallError):
                    rel.apply('dev')
                h.mocks['sync_source'].assert_not_called()
                self.assertEqual(lane.rollback_dependencies(rollback), set())
            rec = json.loads((base / 'release-lane.json').read_text(encoding='utf-8'))
            self.assertEqual(rec['status'], 'HOLD')
            self.assertEqual(rec['reason'], 'pod_snapshot_failed')
            self.assertIs(rec['restorable'], False)

    def test_apply_fails_and_holds_when_post_exchange_pod_placement_fails(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            home, dest, rollback = base / 'home', base / 'installed', base / 'rollback'
            home.mkdir(); rollback.mkdir()
            self._build_os_release(dest, version='0.6.719', commit='1' * 40, tree='2' * 40, manifest_digest='3' * 64)
            cand = self._build_os_release(base / 'cand', version='0.6.720', commit='4' * 40, tree='5' * 40, manifest_digest='6' * 64)

            def promote(*_a, **kw):
                before_ex = kw.get('before_exchange')
                if before_ex is not None:
                    before_ex(cand)
                dest.rename(rollback / 'kit-1')
                cand.rename(dest)

            with Harness(a_plan([SOURCE_CHANGE], installed='0.6.719')) as h, contextlib.ExitStack() as stack:
                lane = self._lane_stack(stack, base, dest, home, rollback)
                stack.enter_context(patch.object(lane, 'place_pod', return_value={
                    'status': 'FORWARD', 'code': 'pod_failed', 'pod': {'state': 'failed'},
                }))
                h.mocks['sync_source'].side_effect = promote
                with self.assertRaisesRegex(ValueError, 'OS-supplied Pod placement failed'):
                    rel.apply('dev')
            rec = json.loads((base / 'release-lane.json').read_text(encoding='utf-8'))
            self.assertEqual(rec['status'], 'HOLD')

            # Counter-check: pod_superseded when disk already holds a newer transaction never clobbers the newer record.
            newer_tx = 'f' * 32
            with Harness(a_plan([SOURCE_CHANGE], installed='0.6.720')) as h, contextlib.ExitStack() as stack:
                lane = self._lane_stack(stack, base, dest, home, rollback)

                def supersede_on_disk(_rec, _root):
                    newer = dict(lane.load(), transaction_id=newer_tx, status='COMPLETE', phase='COMPLETE',
                                 snapshot=None, restorable=False, pod=None)
                    lane.save(newer)
                    return {'status': 'COMPLETE', 'code': 'pod_superseded', 'pod': {'state': None}}

                stack.enter_context(patch.object(lane, 'place_pod', side_effect=supersede_on_disk))
                with self.assertRaisesRegex(ValueError, 'superseded'):
                    rel.apply('dev')
            after = json.loads((base / 'release-lane.json').read_text(encoding='utf-8'))
            self.assertEqual((after['transaction_id'], after['status']), (newer_tx, 'COMPLETE'))


if __name__ == '__main__':
    unittest.main()
