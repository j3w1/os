"""OM Hermes program lifecycle, mocked: build, stage, activate, roll back, recover, and the
three update paths. Releases and journals live in temporary directories; every systemd and
subprocess call is recorded, and Orca is asserted untouched."""
import contextlib
import io
import json
import os
import pathlib
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch, MagicMock

import support  # noqa: F401
from support import ROOT
import ce_hermes_paths as hp
import ce_hermes_update as upd
import ce_toolchain as tc
import ce_machine_update as mu

PIN = {'repo': hp.UPSTREAM, 'tag': 'v0.23.6', 'commit': 'a6d60eda2aa6d0bf59189a79647ca8e35600a141',
       'version': '0.23.6', 'python': '3.14.8'}
PREVIOUS = dict(PIN, tag='v0.22.2', commit='d923a5eb487a17c0a68801bba9ef0f56c81040a8', version='0.22.2')
LEGACY = dict(PIN, tag='v2026.9.24', commit='f97608f178d1ffeca59860195ab7da295f7c8e5f',
              version='0.21.5', python='3.11.16')
NEWER = dict(PIN, tag='v0.24.0', commit='1' * 40, version='0.24.0')
V0236_PACKAGE = json.dumps({'engines': {'node': '>=26', 'pnpm': '^12', 'npm': 'npm is refused here'}}).encode()
REAL_AS_HERMES = upd.as_hermes
PRISTINE_RUNNING = upd.pristine_running
PENDING_MESSAGE_FILES = upd.pending_message_files


class Machine:
    """A temporary /opt/ce-hermes and journal, and a recorded systemd."""

    def __init__(self, active=True):
        self.t = tempfile.TemporaryDirectory()
        base = pathlib.Path(self.t.name)
        self.base, self.calls, self.active, self.release_running = base, [], active, None
        self.fail_start = set()

    def release(self, pin, build=hp.BUILD):
        r = self.base / 'opt/releases' / hp.release_name(pin, build)
        (r / 'venv/bin').mkdir(parents=True)
        marker = {'schema_version': 1, 'release': r.name, 'pin': pin}
        if build > 1:                    # releases before build recipes carry no build key
            marker['build'] = build
        (r / hp.MARKER).write_text(json.dumps(marker))
        return r

    def run(self, argv, **kw):
        self.calls.append(list(argv))
        if argv[:2] == ['systemctl', 'stop']:
            self.active = False
        if argv[:2] == ['systemctl', 'start']:
            target = pathlib.Path(os.readlink(hp.CURRENT))
            if target.name in self.fail_start:
                self.active, self.release_running = False, None
            else:
                self.active, self.release_running = True, target
        return MagicMock(returncode=0, stdout='', stderr='')

    def running(self):
        if not self.active:
            return {'state': 'inactive', 'invocation': None, 'release': None, 'identity': None, 'enabled': 'enabled'}
        r = self.release_running
        pin = json.loads((r / hp.MARKER).read_text())['pin'] if r else None
        return {'state': 'active', 'invocation': 'inv-' + (r.name if r else 'x'), 'release': str(r) if r else None,
                'identity': hp.identity(pin) if pin else None, 'enabled': 'enabled', 'pid': os.getpid()}

    def __enter__(self):
        b = self.base
        (b / 'opt/releases').mkdir(parents=True)
        (b / 'state').mkdir()
        self.stack = contextlib.ExitStack()
        e = self.stack.enter_context
        for name, value in (('ROOT', b / 'opt'), ('RELEASES', b / 'opt/releases'), ('CURRENT', b / 'opt/current'),
                            ('STAGED', b / 'opt/staged'), ('JOURNAL', b / 'state/update'), ('PRESERVE', b / 'preserve'),
                            ('HERMES_HOME', b / 'home/.hermes'), ('BUILD_CACHE', b / 'cache'), ('LOCK', str(b / 'lock'))):
            e(patch.object(hp, name, value))
        e(patch.object(upd, 'TRUSTED_UID', os.getuid()))
        e(patch.object(mu, 'LOCK', b / 'state/machine-lock.json'))
        e(patch.object(upd, 'account', return_value=(965, 965)))
        e(patch.object(upd, 'run', side_effect=self.run))
        e(patch.object(upd, 'running', side_effect=self.running))
        # The recorded systemd never skips a start by condition; never ask this machine's (CI has no
        # ce-hermes unit, whose ConditionResult then reads "no").
        e(patch.object(upd, 'skipped', return_value=False))
        e(patch.object(upd, 'chats', return_value=[]))
        # The role rows are this machine's; prune tests name the releases a live role row runs.
        e(patch.object(upd, 'role_releases', return_value=set()))
        e(patch.object(upd, 'as_hermes', side_effect=lambda argv, **kw:
                      (0, '{"action":"absent"}', '') if 'retire-delivery' in argv else (0, '', '')))
        e(patch.object(upd, 'pending_message_files', side_effect=lambda:
                      PENDING_MESSAGE_FILES() if hp.HERMES_HOME.exists() else 0))
        e(patch.object(upd, 'pristine_running', return_value={'pristine': 'PASS', 'spool_files': 0}))
        e(patch.object(upd, 'boot_id', return_value='boot-1'))
        e(patch.object(upd.time, 'sleep'))
        e(patch('os.chown'))
        e(patch('ce_hermes.prepare_start'))
        e(contextlib.redirect_stdout(io.StringIO()))
        return self

    def __exit__(self, *exc):
        self.stack.close()
        self.t.cleanup()

    def orca_touched(self):
        return [c for c in self.calls if any('orca' in w for w in c)]


def healthy(release, previous_invocation=None, seconds=90):
    proof = upd.pristine_running(release) if upd.marker(release).get('build') == hp.BUILD else {}
    return {'server': 'PASS', 'release': str(release), 'invocation': 'inv', **proof}


GATEWAY = {'ActiveState': 'active', 'SubState': 'running', 'Job': '', 'UnitFileState': 'enabled',
           'LoadState': 'loaded', 'MainPID': '400'}
CHAT = 'ce-hermes-chat-0123456789ab.service'


def chat_unit(name=CHAT, **over):
    """What PID1 shows for a chat the launcher (ce_hermes.chat) started while the gateway ran."""
    props = {'ActiveState': 'active', 'SubState': 'running', 'Job': '', 'User': 'ce-hermes', 'Slice': 'ce-hermes.slice',
             'ControlGroup': '/ce.slice/ce-hermes.slice/' + name, 'Conflicts': 'shutdown.target ce-hermes.service',
             'OnSuccess': 'ce-hermes.service', 'MainPID': '500',
             'ExecStart': '{ path=/opt/ce-hermes/current/venv/bin/hermes ; argv[]=/opt/ce-hermes/current/venv/bin/hermes chat }'}
    props.update(over)
    return props


class Life:
    """PID1 as the lifecycle reading sees it: the gateway (read twice) and the chat units."""

    def __init__(self, gateway=None, chats=None, then=None, listing_rc=0, show_rc=0):
        self.gateway, self.chats, self.then = dict(GATEWAY, **(gateway or {})), chats or {}, then
        self.listing_rc, self.show_rc, self.reads = listing_rc, show_rc, 0

    def capture(self, argv, **kw):
        if argv[:2] == ['systemctl', 'list-units']:
            return self.listing_rc, '\n'.join(n + ' loaded active running x' for n in self.chats) if not self.listing_rc \
                else 'Failed to connect to bus'
        unit = argv[2]
        if self.show_rc:
            return self.show_rc, 'Failed to connect to bus: No such file or directory'
        if unit == hp.UNIT:
            self.reads += 1
            props = dict(self.gateway, **(self.then or {})) if self.reads > 1 and self.then else self.gateway
        else:
            props = self.chats[unit]
        return 0, '\n'.join(k + '=' + v for k, v in props.items())

    def read(self, hold=None, journal=None, uid=961):
        with tempfile.TemporaryDirectory() as d:
            log = pathlib.Path(d) / 'preservations.jsonl'
            if hold is not None:
                log.write_text(''.join(json.dumps(r) + '\n' for r in hold))
            reader = journal if callable(journal) else (lambda: journal)
            with patch.object(upd, 'capture', side_effect=self.capture), patch.object(hp, 'PRESERVATIONS', log), \
                 patch.object(upd, 'read_journal', side_effect=reader), patch.object(upd, 'account', return_value=(uid, uid)), \
                 patch.object(upd, '_process_is_hermes', return_value=True):
                return upd.lifecycle()


class LifecycleTests(unittest.TestCase):
    """Phase 8: inside a chat, host check FAILed hermes-service "inactive (enabled)" although the
    gateway is paused on purpose while the CLI owns the profile."""

    def test_a_running_gateway_owns_the_home(self):
        life = Life().read()
        self.assertEqual((life['mode'], life['level']), ('gateway', 'PASS'))

    def test_a_verified_chat_owns_the_home_while_the_gateway_is_paused(self):
        life = Life({'ActiveState': 'inactive', 'SubState': 'dead', 'MainPID': '0'}, {CHAT: chat_unit()}).read()
        self.assertEqual((life['mode'], life['level'], life['chat']), ('interactive', 'PASS', CHAT))
        self.assertIn('returns when the chat ends', life['detail'])

    def test_a_chat_without_the_hand_back_warns_that_the_gateway_stays_down(self):
        life = Life({'ActiveState': 'inactive'}, {CHAT: chat_unit(OnSuccess='')}).read()
        self.assertEqual((life['mode'], life['level']), ('interactive', 'WARN'))

    def test_forged_or_stale_chat_units_never_hide_an_outage(self):
        forged = {'wrong user': chat_unit(User='j3w1'), 'other slice': chat_unit(Slice='ce-workloads.slice'),
                  'other cgroup': chat_unit(ControlGroup='/ce.slice/ce-workloads.slice/' + CHAT),
                  'no conflict': chat_unit(Conflicts='shutdown.target'),
                  'other program': chat_unit(ExecStart='{ path=/usr/bin/sleep ; argv[]=/usr/bin/sleep 600 }'),
                  'no process': chat_unit(MainPID='0')}
        for why, props in forged.items():
            with self.subTest(why):
                life = Life({'ActiveState': 'failed'}, {CHAT: props}).read()
                self.assertEqual((life['mode'], life['level']), ('outage', 'FAIL'))
                self.assertIn('not an OS chat', life['detail'])
        for name, props in (('ce-hermes-chat-notahexname.service', chat_unit('ce-hermes-chat-notahexname.service')),
                            (CHAT, chat_unit(ActiveState='inactive', SubState='dead', MainPID='0'))):
            with self.subTest(name):
                life = Life({'ActiveState': 'inactive'}, {name: props}).read()
                self.assertEqual((life['mode'], life['level']), ('outage', 'FAIL'))
        with tempfile.TemporaryDirectory() as d:
            proc = pathlib.Path(d)
            (proc / '500').mkdir()
            (proc / '500/cgroup').write_text('0::/ce.slice/ce-hermes.slice/' + CHAT + '\n')
            with patch.object(upd, 'account', return_value=(961, 961)):
                (proc / '500/status').write_text('Name:\tsleep\nUid:\t1000\t1000\t1000\t1000\n')
                self.assertIs(upd._process_is_hermes('500', CHAT, proc), False, 'another account')
                (proc / '500/status').write_text('Name:\tpython\nUid:\t961\t961\t961\t961\n')
                self.assertIs(upd._process_is_hermes('500', CHAT, proc), True)
                self.assertIs(upd._process_is_hermes('500', 'ce-hermes-chat-ba9876543210.service', proc), False,
                              'a reused pid in another unit')
                self.assertIsNone(upd._process_is_hermes('501', CHAT, proc), 'unreadable: PID1 facts decide')
        with patch.object(upd, '_process_is_hermes', return_value=False):
            self.assertEqual(upd.verified_chat(CHAT, chat_unit()), 'main process is not ce-hermes in this unit')

    def test_two_owners_are_a_conflict(self):
        other = 'ce-hermes-chat-ba9876543210.service'
        life = Life({'ActiveState': 'inactive'}, {CHAT: chat_unit(), other: chat_unit(other)}).read()
        self.assertEqual((life['mode'], life['level']), ('conflict', 'FAIL'))
        life = Life({}, {CHAT: chat_unit()}).read()
        self.assertEqual((life['mode'], life['level']), ('conflict', 'FAIL'))

    def test_transitions_are_reported_not_settled(self):
        cases = {'gateway starting': Life({'ActiveState': 'activating', 'Job': '12'}),
                 'chat waiting for the gateway': Life({'ActiveState': 'deactivating', 'Job': '13'},
                                                      {CHAT: chat_unit(ActiveState='inactive', Job='14')}),
                 'chat stopping': Life({'ActiveState': 'inactive'}, {CHAT: chat_unit(ActiveState='deactivating')}),
                 'changed while read': Life({'ActiveState': 'inactive'}, then={'ActiveState': 'active'})}
        for why, machine in cases.items():
            with self.subTest(why):
                life = machine.read()
                self.assertEqual((life['mode'], life['level']), ('transition', 'WARN'))

    def test_a_crash_loop_or_a_stuck_transition_is_an_outage(self):
        # Review: auto-restart reads activating with no job, so it looked like a transition forever.
        life = Life({'ActiveState': 'activating', 'SubState': 'auto-restart', 'NRestarts': '41'}).read()
        self.assertEqual((life['mode'], life['level']), ('outage', 'FAIL'))
        self.assertIn('41 restarts', life['detail'])
        import time
        stale = str(int((time.monotonic() - 3600) * 1e6))
        life = Life({'ActiveState': 'deactivating', 'Job': '9', 'StateChangeTimestampMonotonic': stale}).read()
        self.assertEqual((life['mode'], life['level']), ('outage', 'FAIL'))
        fresh = str(int(time.monotonic() * 1e6))
        life = Life({'ActiveState': 'deactivating', 'Job': '9', 'StateChangeTimestampMonotonic': fresh}).read()
        self.assertEqual(life['mode'], 'transition')

    def test_an_old_or_unreadable_record_never_hides_an_outage(self):
        restore = [{'kind': 'restore', 'result': 'held', 'commit': 'a' * 40}]
        # start apply enabled the gateway again after the failed restore: the hold is over.
        life = Life({'ActiveState': 'failed'}).read(hold=restore)
        self.assertEqual((life['mode'], life['level']), ('outage', 'FAIL'))
        def torn():
            raise ValueError('Unsupported Hermes update journal.')
        life = Life({'ActiveState': 'failed'}).read(journal=torn)
        self.assertEqual((life['mode'], life['level']), ('outage', 'FAIL'))
        self.assertIn('journal is unreadable', life['detail'])
        # A torn last line is skipped, not read as a hold or an error.
        with tempfile.TemporaryDirectory() as d:
            log = pathlib.Path(d) / 'p.jsonl'
            log.write_text(json.dumps(restore[0]) + '\n{"kind": "rest')
            with patch.object(hp, 'PRESERVATIONS', log), patch.object(upd, 'read_journal', return_value=None):
                self.assertEqual(upd._hold('disabled')[0], 'held')

    def test_an_activation_still_running_is_a_transition(self):
        journal = {'id': 'c' * 32, 'phase': 'stopping'}
        with patch.object(upd, '_controller_alive', return_value=True):
            life = Life({'ActiveState': 'inactive'}).read(journal=journal)
        self.assertEqual((life['mode'], life['level']), ('transition', 'WARN'))

    def test_a_missing_unit_file_and_a_marker_error_never_blank_the_mode(self):
        life = Life({'ActiveState': 'inactive', 'LoadState': 'not-found'}).read()
        self.assertEqual((life['mode'], life['level']), ('stopped', 'INFO'))
        with patch.object(upd, 'lifecycle', return_value={'mode': 'gateway', 'level': 'PASS', 'detail': 'x', 'chat': None,
                                                           'chat_release': None}), \
             patch.object(upd, 'installed', side_effect=ValueError('marker not root-owned')):
            s = upd.summary(None)
        self.assertEqual((s['mode'], s['lifecycle']['level']), ('gateway', 'PASS'))

    def test_the_running_release_is_the_chats(self):
        chat_life = {'mode': 'interactive', 'level': 'PASS', 'detail': 'x', 'chat': CHAT, 'chat_release': 'v1+' + 'a' * 40}
        with patch.object(upd, 'lifecycle', return_value=chat_life), patch.object(upd, 'installed', return_value=None), \
             patch.object(upd, 'staged', return_value=None), \
             patch.object(upd, 'running', return_value={'state': 'inactive', 'identity': None}), \
             patch.object(upd, 'read_journal', return_value=None):
            self.assertEqual(upd.summary(None)['running'], 'v1+' + 'a' * 40)

    def test_an_enabled_gateway_down_with_no_owner_is_an_outage(self):
        life = Life({'ActiveState': 'failed', 'SubState': 'failed'}).read()
        self.assertEqual((life['mode'], life['level']), ('outage', 'FAIL'))

    def test_a_deliberately_stopped_gateway_is_described_not_failed(self):
        life = Life({'ActiveState': 'inactive', 'UnitFileState': 'disabled'}).read()
        self.assertEqual((life['mode'], life['level']), ('stopped', 'INFO'))

    def test_holds_are_described(self):
        restore = [{'kind': 'restore', 'result': 'held', 'commit': 'a' * 40, 'rollback': 'kept'}]
        life = Life({'ActiveState': 'inactive', 'UnitFileState': 'disabled'}).read(hold=restore)
        self.assertEqual((life['mode'], life['level']), ('held', 'WARN'))
        self.assertIn('restore of aaaaaaaaaaaa failed', life['detail'])
        # A later successful restore ends the hold.
        life = Life({'ActiveState': 'inactive', 'UnitFileState': 'disabled'}).read(
            hold=restore + [{'kind': 'restore', 'result': 'restored'}])
        self.assertEqual(life['mode'], 'stopped')
        journal = {'id': 'b' * 32, 'phase': 'rollback-failed'}
        life = Life({'ActiveState': 'inactive'}).read(journal=journal)
        self.assertEqual((life['mode'], life['level']), ('held', 'WARN'))

    def test_what_cannot_be_read_is_never_read_as_no_chat(self):
        for machine in (Life(show_rc=1), Life({'ActiveState': 'inactive'}, listing_rc=1)):
            life = machine.read()
            self.assertEqual((life['mode'], life['level']), ('unknown', 'NOT_TESTED'))
        # Without sudo the hold records are closed: an enabled gateway that is down is not called fine.
        def refused():
            raise PermissionError(13, 'denied')
        life = Life({'ActiveState': 'inactive'}).read(journal=refused)
        self.assertEqual((life['mode'], life['level']), ('outage-or-held', 'WARN'))

    def test_an_active_chat_hides_no_other_failure(self):
        import ce_hermes
        life = Life({'ActiveState': 'inactive'}, {CHAT: chat_unit()}).read()
        model = {'program': {'lifecycle': life, 'pending': False, 'installed': 'x', 'running': None},
                 'boundary': {'status': 'FAIL', 'detail': 'probe failed'}, 'managed': {'status': 'DRIFT', 'detail': ['m']},
                 'listeners': {'status': 'PASS'}, 'telegram': {'status': 'OFF', 'detail': 'off'}, 'cron': {'jobs': 0}}
        with patch.object(upd, 'account', return_value=(961, 961)), patch.object(ce_hermes, 'status_model', return_value=model), \
             patch.object(ce_hermes, 'capture', return_value=(0, 'MemoryCurrent=1')):
            rows = {r['check']: r['level'] for r in ce_hermes.doctor_rows()}
        self.assertEqual(rows['hermes-service'], 'PASS')
        self.assertEqual((rows['hermes-boundary'], rows['hermes-managed-config']), ('FAIL', 'FAIL'))
        self.assertIn('hermes-listeners', rows, 'listeners are still checked during a chat')
        self.assertEqual(ce_hermes.status_exit(model), 1)
        self.assertIn('interactive', ce_hermes.render_status(dict(model, pin_display='x', auth={'detail': 'x'})))


class ReleaseIdentityTests(unittest.TestCase):
    def test_only_immutable_root_owned_files_are_trusted(self):
        with tempfile.TemporaryDirectory() as t:
            p = pathlib.Path(t) / 'f'
            p.write_text('x')
            with self.assertRaisesRegex(ValueError, 'root-owned'):
                upd._root_owned(p)
            with patch.object(upd, 'TRUSTED_UID', os.getuid()):
                upd._root_owned(p)
                p.chmod(0o666)
                with self.assertRaisesRegex(ValueError, 'root-owned'):
                    upd._root_owned(p)

    def test_marker_must_name_its_own_release_and_pin(self):
        with Machine() as m:
            r = m.release(PIN)
            self.assertEqual(upd.marker(r)['pin'], PIN)
            (r / hp.MARKER).write_text(json.dumps({'schema_version': 1, 'release': r.name, 'pin': NEWER,
                                                   'build': hp.BUILD}))
            with self.assertRaisesRegex(ValueError, 'another release'):
                upd.marker(r)

    def test_a_release_from_before_build_recipes_still_verifies_as_recipe_1(self):
        with Machine() as m:
            old = m.release(PIN, build=1)
            self.assertEqual(old.name, PIN['tag'] + '-' + PIN['commit'][:12])
            self.assertNotIn('build', upd.marker(old))
            hp.CURRENT.symlink_to(old)
            self.assertEqual(upd.installed()['build'], 1)
            for build in (2, 0, '2', None):
                with self.subTest(build=build):
                    (old / hp.MARKER).write_text(json.dumps({'schema_version': 1, 'release': old.name, 'pin': PIN,
                                                             'build': build}))
                    with self.assertRaisesRegex(ValueError, 'another release'):
                        upd.marker(old)

    def test_pointers_never_leave_the_releases_directory(self):
        with Machine() as m:
            hp.CURRENT.symlink_to('/tmp')
            with self.assertRaisesRegex(ValueError, 'outside'):
                upd.installed()


class PristineCutoverTests(unittest.TestCase):
    """Mocked lifecycle boundaries; Root's synthetic and installed proof remain separate."""

    @staticmethod
    def status(**changes):
        row = {'ok': True, 'runtime': {'state': 'ok', 'busy': False, 'pid': 400, 'start_time': 123},
               'custody': {'held': True, 'held_until': time.time() + 3600, 'waiting': 2, 'inflight': 0},
               'legacy': [{'kind': 'plain', 'native_count': 1}], 'store': {'state': 'ok'}}
        row.update(changes)
        return row

    def setup_release(self, m):
        old, new = m.release(PIN, build=hp.BUILD - 1), m.release(PIN)
        hp.CURRENT.symlink_to(old); hp.STAGED.symlink_to(new); m.release_running = old
        return old, new

    def test_cutover_requires_old_plain_confirmation_and_fresh_idle_without_inflight(self):
        cases = [self.status(runtime={'state': 'unknown', 'busy': None}),
                 self.status(runtime={'state': 'ok', 'busy': True}),
                 self.status(custody={'held': True, 'held_until': time.time() + 3600, 'inflight': 1}),
                 self.status(custody={'held': True, 'held_until': time.time() + 10, 'inflight': 0}),
                 self.status(legacy=[{'kind': 'edit', 'native_count': 1}]),
                 self.status(legacy=[{'kind': 'plain', 'native_count': 0}]),
                 self.status(legacy=[{'kind': 'plain', 'native_count': None}]),
                 self.status(store={'state': 'unknown'}),
                 self.status(legacy=[], store={'state': 'unknown', 'reason': 'legacy ingress metadata unavailable'})]
        for status in cases:
            with self.subTest(status=status), Machine() as m, \
                 patch.object(hp, 'read_admin_state', return_value={'relay': {'enabled': True}}):
                old, new = self.setup_release(m)
                calls = []
                def custody(req):
                    calls.append(req)
                    return status if req['op'] == 'custody.status' else {'ok': True}
                with patch.object(upd, '_custody', side_effect=custody), self.assertRaises(ValueError):
                    upd.activate()
                self.assertEqual(pathlib.Path(os.readlink(hp.CURRENT)), old)
                self.assertFalse(any(c[:2] == ['systemctl', 'stop'] for c in m.calls))
                self.assertEqual(calls[-1], {'op': 'custody.cutover', 'action': 'release'})
                self.assertTrue(new.exists())

    def test_cutover_holds_through_running_proof_and_releases_after_success(self):
        with Machine() as m, patch.object(hp, 'read_admin_state', return_value={'relay': {'enabled': True}}), \
             patch.object(upd, 'wait_healthy', side_effect=healthy), patch.object(upd, 'pending_message_files', return_value=0):
            old, new = self.setup_release(m)
            events = []
            def custody(req):
                events.append(req.get('action') or 'status')
                return self.status() if req['op'] == 'custody.status' else {'ok': True}
            def proof(release):
                self.assertEqual(release, new)
                self.assertEqual(events, ['hold', 'status'])
                return {'pristine': 'PASS', 'spool_files': 0}
            with patch.object(upd, '_custody', side_effect=custody), patch.object(upd, 'pristine_running', side_effect=proof):
                result = upd.activate()
            self.assertEqual(result['pristine'], 'PASS')
            self.assertEqual(events, ['hold', 'status', 'release'])
            self.assertTrue(old.exists(), 'the patched runtime stays as rollback')
            self.assertTrue(upd.read_journal()['custody_cutover'])

    def test_nonempty_old_spool_rolls_back_and_keeps_payload_and_custody(self):
        with Machine() as m, patch.object(hp, 'read_admin_state', return_value={'relay': {'enabled': True}}), \
             patch.object(upd, 'wait_healthy', side_effect=healthy):
            old, new = self.setup_release(m)
            spool = hp.HERMES_HOME / 'pending_messages'
            spool.mkdir(parents=True); payload = spool / 'synthetic.json'; payload.write_text('{}')
            def custody(req):
                return self.status() if req['op'] == 'custody.status' else {'ok': True}
            with patch.object(upd, '_custody', side_effect=custody) as relay, \
                 self.assertRaisesRegex(ValueError, 'previous runtime .* restored'):
                upd.activate()
            self.assertEqual(pathlib.Path(os.readlink(hp.CURRENT)), old)
            self.assertEqual(payload.read_text(), '{}')
            self.assertEqual(upd.read_journal()['phase'], 'rolled-back')
            self.assertEqual(relay.call_args.args[0], {'op': 'custody.cutover', 'action': 'release'})

    def test_running_proof_joins_native_identity_and_spool_without_reading_contents(self):
        with Machine() as m:
            r = m.release(PIN); hp.CURRENT.symlink_to(r); m.release_running = r
            hp.HERMES_HOME.mkdir(parents=True)
            runtime = {'busy': False, 'pristine_code': True, 'pid': os.getpid(), 'start_time': 123,
                       'activity_age_s': 0, 'code_sha': PIN['commit']}
            with patch('ce_admin.hermes_runtime', return_value=runtime):
                self.assertEqual(PRISTINE_RUNNING(r)['spool_files'], 0)
                for bad in ({'busy': None, 'pristine_code': True}, {'busy': False, 'pristine_code': False}, {}):
                    with self.subTest(runtime=bad), patch('ce_admin.hermes_runtime', return_value=bad), \
                         self.assertRaisesRegex(ValueError, 'code identity'):
                        PRISTINE_RUNNING(r)
                spool = hp.HERMES_HOME / 'pending_messages'; spool.mkdir()
                item = spool / 'synthetic.json'; item.write_text('not opened')
                with self.assertRaisesRegex(ValueError, '1 files'):
                    PRISTINE_RUNNING(r)
                item.unlink(); item.symlink_to(m.base / 'absent')
                with self.assertRaisesRegex(ValueError, 'unsafe entry'):
                    upd.pending_message_files()

    def test_recovery_releases_a_crashed_activation_hold_including_after_acceptance(self):
        for phase in ('starting', 'accepted'):
            with self.subTest(phase=phase), Machine() as m, patch.object(upd, 'wait_healthy', side_effect=healthy):
                old, new = self.setup_release(m)
                j = {'schema_version': 1, 'id': 'c' * 32, 'phase': phase, 'previous': str(old),
                     'target': str(new), 'custody_cutover': True}
                upd.save(j, phase)
                with patch.object(upd, '_controller_alive', return_value=False), patch.object(upd, '_custody') as relay:
                    upd.recover()
                relay.assert_called_once_with({'op': 'custody.cutover', 'action': 'release'})


class GatewayRecordMachine(Machine):
    """Machine whose gateway starts write gateway_state.json the way each runtime does.

    Patched B6 stamps CE's ce_delivery key. Pristine B8 (upstream d923a5eb gateway/status.py,
    _merge_over_on_disk) lays its own fields over whatever is on disk, so unknown keys survive.
    The B8 process is this test process, so the record's PID and start time are real /proc facts."""

    def __init__(self, *, b8_code_sha=None, **kw):
        super().__init__(**kw)
        self.b8_code_sha = b8_code_sha
        self.writes = []

    @staticmethod
    def ticks(pid):
        return int(pathlib.Path('/proc/' + str(pid) + '/stat').read_text().rsplit(') ', 1)[1].split()[19])

    def write_record(self, target):
        path = hp.HERMES_HOME / 'gateway_state.json'
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        pristine = json.loads((target / hp.MARKER).read_text()).get('build') == hp.BUILD
        pid = os.getpid() if pristine else 897785
        record = {'pid': pid, 'kind': 'hermes-gateway', 'argv': ['hermes', 'gateway', 'run'],
                  'start_time': self.ticks(pid) if pristine else 28249456, 'gateway_state': 'running',
                  'exit_reason': None, 'restart_requested': False, 'active_agents': 0, 'platforms': {},
                  'session_store': {'status': 'ok'}, 'updated_at': now,
                  'code_sha': self.b8_code_sha or PIN['commit'], 'code_version': PIN['version']}
        if pristine:
            try:
                existing = json.loads(path.read_text())
            except (OSError, ValueError):
                existing = None
            record = {**existing, **record} if isinstance(existing, dict) else record
        else:
            record['ce_delivery'] = {'v': 1, 'pid': record['pid'], 'start_time': record['start_time']}
        path.write_text(json.dumps(record, separators=(',', ':'), ensure_ascii=False))
        self.writes.append(('B8' if pristine else 'B6', sorted(record)))

    def run(self, argv, **kw):
        result = super().run(argv, **kw)
        if argv[:2] == ['systemctl', 'start'] and self.active:
            self.starts = getattr(self, 'starts', 0) + 1
            self.write_record(self.release_running)
        return result

    def running(self):
        now = super().running()
        if now['invocation']:
            now['invocation'] += '-' + str(getattr(self, 'starts', 0))      # systemd: a new id per start
        return now


class InheritedDeliveryKeyCutoverTests(unittest.TestCase):
    """#227 second release: the managed B6-to-B8 activation on a B6-written gateway record.

    Real activate(), wait_healthy(), pristine_running() and ce_admin.hermes_runtime(); recorded
    systemd, custody and a monotonic clock that advances 1 s per reading. No host unit is touched."""

    def activation(self, m, as_hermes=None):
        import ce_admin
        import ce_hermes_state
        old, new = m.release(PIN, build=hp.BUILD - 1), m.release(PIN)
        hp.CURRENT.symlink_to(old); hp.STAGED.symlink_to(new); m.release_running = old
        hp.HERMES_HOME.mkdir(parents=True)
        m.write_record(old)                       # B6 is running: its record carries ce_delivery
        self.assertIn('ce_delivery', json.loads((hp.HERMES_HOME / 'gateway_state.json').read_text()))
        props = lambda: (0, 'LoadState=loaded\nActiveState=active\nMainPID=' + str(os.getpid())
                         + '\nInvocationID=' + 'a' * 32 + '\n', '')
        status = PristineCutoverTests.status()
        def routed(argv, **kw):
            if 'retire-delivery' in argv:
                return 0, json.dumps(ce_hermes_state.retire_delivery(hp.HERMES_HOME)), ''
            return 0, '', ''
        clock = iter(range(10**6))
        stack = contextlib.ExitStack()
        stack.enter_context(patch.object(hp, 'read_admin_state', return_value={'relay': {'enabled': True}}))
        stack.enter_context(patch.object(upd, '_custody',
                                         side_effect=lambda req: status if req['op'] == 'custody.status' else {'ok': True}))
        stack.enter_context(patch.object(upd, 'pristine_running', PRISTINE_RUNNING))
        stack.enter_context(patch.object(upd, 'as_hermes', side_effect=as_hermes or routed))
        stack.enter_context(patch.object(upd.time, 'monotonic', side_effect=lambda: float(next(clock))))
        stack.enter_context(patch.object(ce_admin, '_systemd', side_effect=lambda *a, **k: props()))
        saves = []
        real_save = upd.save
        stack.enter_context(patch.object(upd, 'save', side_effect=lambda j, phase, **f: (
            saves.append((phase, json.loads(json.dumps(f)))), real_save(j, phase, **f))[1]))
        return old, new, stack, saves

    def test_fresh_pristine_b8_record_proves_after_b6_delivery_key(self):
        with GatewayRecordMachine() as m:
            old, new, stack, saves = self.activation(m)
            with stack:
                result = upd.activate()
            self.assertEqual(result['pristine'], 'PASS')
            self.assertEqual(pathlib.Path(os.readlink(hp.CURRENT)), new)
            record = json.loads((hp.HERMES_HOME / 'gateway_state.json').read_text())
            self.assertNotIn('ce_delivery', record, 'only CE ever wrote this key; B8 never writes it back')
            self.assertEqual((record['pid'], record['code_sha']), (os.getpid(), PIN['commit']))
            self.assertTrue(old.exists(), 'the patched runtime stays as rollback')

    def test_failed_pristine_proof_records_sanitized_predicates_before_rollback(self):
        with GatewayRecordMachine(b8_code_sha='f' * 40) as m:
            old, new, stack, saves = self.activation(m)
            with stack, self.assertRaisesRegex(ValueError, 'restored and is healthy'):
                upd.activate()
            self.assertEqual(pathlib.Path(os.readlink(hp.CURRENT)), old)
            phases = [phase for phase, _ in saves]
            failed = phases.index('activation-failed')
            self.assertLess(failed, phases.index('rolling-back'))
            predicates = saves[failed][1].get('pristine_predicates')
            self.assertIsInstance(predicates, dict, 'the proof vector is saved before rollback')
            self.assertIs(predicates.get('code_sha_match'), False)
            text = json.dumps(predicates)
            for secret in ('f' * 40, PIN['commit'], str(os.getpid())):
                self.assertNotIn(secret, text, 'enums, booleans and ages only; no content')


class JoinedPristineProofTests(unittest.TestCase):
    """Native records and mocked systemd, with one clock/budget for health and identity."""

    @contextlib.contextmanager
    def native(self, m):
        new = m.release(PIN)
        hp.CURRENT.symlink_to(new); m.release_running = new
        hp.HERMES_HOME.mkdir(parents=True)
        m.write_record(new)
        props = 'LoadState=loaded\nActiveState=active\nMainPID=' + str(os.getpid()) + '\nInvocationID=synthetic\n'
        with patch('ce_admin._systemd', return_value=(0, props, '')), \
             patch.object(hp, 'read_admin_state', return_value=None), \
             patch.object(upd, 'pristine_running', PRISTINE_RUNNING):
            yield new, hp.HERMES_HOME / 'gateway_state.json'

    def test_current_record_joins_every_predicate_and_keeps_only_sanitized_evidence(self):
        with GatewayRecordMachine() as m, self.native(m) as (new, path):
            result = PRISTINE_RUNNING(new)
            vector = result['pristine_predicates']
            self.assertEqual(vector['reason'], 'pass')
            self.assertEqual(vector['record'], 'current')
            for key in ('unit_active', 'release_match', 'pid_match', 'start_match', 'ce_delivery_absent',
                        'code_sha_present', 'code_sha_match', 'busy_known'):
                self.assertIs(vector[key], True, key)
            self.assertFalse(vector['ce_delivery_present'])
            self.assertNotIn('ce_delivery_binds_record', vector)
            text = json.dumps(vector)
            for value in (str(new), PIN['commit'], str(os.getpid()), 'synthetic'):
                self.assertNotIn(value, text)

    def test_missing_stale_starting_wrong_sha_pid_start_and_release_are_refused(self):
        from datetime import datetime, timedelta, timezone
        cases = [
            ('missing', None, 'status_unavailable'),
            ('stale', {'updated_at': (datetime.now(timezone.utc) - timedelta(seconds=301)).isoformat()}, 'freshness_invalid'),
            ('starting', {'gateway_state': 'starting'}, 'not_running'),
            ('wrong_sha', {'code_sha': 'f' * 40}, 'code_sha_mismatch'),
            ('missing_sha', {'code_sha': None}, 'code_sha_mismatch'),
            ('wrong_pid', {'pid': os.getpid() + 1000000}, 'service_mismatch'),
            ('wrong_start', {'start_time': GatewayRecordMachine.ticks(os.getpid()) + 1}, 'start_mismatch'),
            ('wrong_release', {}, 'release_mismatch'),
            ('busy_unknown', {'active_agents': True}, 'active_agents_invalid'),
        ]
        for label, changes, reason in cases:
            with self.subTest(label=label), GatewayRecordMachine() as m, self.native(m) as (new, path):
                if changes is None:
                    path.unlink()
                else:
                    path.write_text(json.dumps(dict(json.loads(path.read_text()), **changes)))
                if label == 'wrong_release':
                    m.release_running = m.release(PIN, build=hp.BUILD - 1)
                with self.assertRaises(upd.PristineProofError) as caught:
                    PRISTINE_RUNNING(new)
                self.assertEqual(caught.exception.predicates['reason'], reason)
                self.assertNotEqual(caught.exception.predicates['reason'], 'pass')

    def test_extension_presence_and_binding_are_independent_of_version_and_nonempty_spool(self):
        for extension, binds in ((None, False), ({'v': 999, 'pid': os.getpid(),
                'start_time': GatewayRecordMachine.ticks(os.getpid())}, True),
                ({'v': 1, 'pid': os.getpid() + 1, 'start_time': 0}, False)):
            with self.subTest(extension=extension), GatewayRecordMachine() as m, self.native(m) as (new, path):
                path.write_text(json.dumps(dict(json.loads(path.read_text()), ce_delivery=extension)))
                spool = hp.HERMES_HOME / 'pending_messages'; spool.mkdir()
                (spool / 'synthetic.json').write_text('never opened')
                with self.assertRaises(upd.PristineProofError) as caught:
                    PRISTINE_RUNNING(new)
                vector = caught.exception.predicates
                self.assertEqual(vector['reason'], 'ce_extension_present')
                self.assertEqual((vector['ce_delivery_present'], vector['ce_delivery_absent'],
                                  vector['ce_delivery_binds_record'], vector['spool_files']), (True, False, binds, 1))

    def test_retiring_the_old_extension_cannot_prove_a_native_write_from_the_new_pid(self):
        with GatewayRecordMachine() as m, self.native(m) as (new, path):
            old = m.release(PIN, build=hp.BUILD - 1)
            m.write_record(old)
            doc = json.loads(path.read_text())
            del doc['ce_delivery']
            path.write_text(json.dumps(doc, separators=(',', ':')))
            with self.assertRaises(upd.PristineProofError) as caught:
                PRISTINE_RUNNING(new)
            self.assertEqual((caught.exception.predicates['reason'], caught.exception.predicates['pid_match']),
                             ('service_mismatch', False))

    def test_busy_native_record_can_prove_known_state_and_unsafe_spool_cannot_pass(self):
        with GatewayRecordMachine() as m, self.native(m) as (new, path):
            path.write_text(json.dumps(dict(json.loads(path.read_text()), active_agents=1)))
            self.assertEqual(PRISTINE_RUNNING(new)['pristine_predicates']['reason'], 'pass')
            spool = hp.HERMES_HOME / 'pending_messages'; spool.mkdir()
            (spool / 'unsafe').symlink_to(m.base / 'unread')
            with self.assertRaises(upd.PristineProofError) as caught:
                PRISTINE_RUNNING(new)
            self.assertIsNone(caught.exception.predicates['spool_files'])
            self.assertEqual(caught.exception.predicates['reason'], 'unknown')

    def test_delayed_first_native_write_uses_the_same_ninety_second_budget(self):
        for arrives, passes in ((88, True), (92, False)):
            with self.subTest(arrives=arrives), GatewayRecordMachine() as m, self.native(m) as (new, path):
                path.unlink()
                clock = SimpleNamespace(now=0, written=False)
                def sleep(seconds):
                    clock.now += seconds
                    if clock.now >= arrives and not clock.written:
                        m.write_record(new)
                        clock.written = True
                with patch.object(upd.time, 'monotonic', side_effect=lambda: clock.now), \
                     patch.object(upd.time, 'sleep', side_effect=sleep):
                    if passes:
                        result = upd.wait_healthy(new)
                        self.assertEqual(result['pristine_predicates']['reason'], 'pass')
                        self.assertEqual(clock.now, 88)
                    else:
                        with self.assertRaises(upd.PristineProofError) as caught:
                            upd.wait_healthy(new)
                        self.assertEqual(caught.exception.predicates['reason'], 'status_unavailable')
                        self.assertEqual(clock.now, 90)
                        self.assertFalse(clock.written)

    def test_failure_vector_uses_one_deciding_read_without_a_diagnostic_reread(self):
        with GatewayRecordMachine() as m, self.native(m) as (new, path):
            with patch('ce_admin.hermes_runtime', side_effect=[{'busy': None, 'reason': 'start_mismatch'},
                    {'busy': False, 'pristine_code': True, 'code_sha': PIN['commit']}]) as reader:
                with self.assertRaises(upd.PristineProofError) as caught:
                    PRISTINE_RUNNING(new)
            reader.assert_called_once_with()
            self.assertEqual(caught.exception.predicates['reason'], 'start_mismatch')


class PristineActivationWiringTests(unittest.TestCase):
    """The state helper is mocked here; its independent implementation is integrated by the coordinator."""

    def activation(self, m):
        import ce_hermes_state
        old, new, stack, saves = InheritedDeliveryKeyCutoverTests().activation(m)
        def retire(home):
            path = home / 'gateway_state.json'
            doc = json.loads(path.read_text())
            del doc['ce_delivery']
            path.write_text(json.dumps(doc, separators=(',', ':')))
            meta = {'size': path.stat().st_size, 'mode': '0o600', 'nlink': 1, 'keys': len(doc)}
            return {'action': 'retired', 'removed': ['ce_delivery'], 'before': meta, 'after': meta}
        helper = stack.enter_context(patch.object(ce_hermes_state, 'retire_delivery', side_effect=retire, create=True))
        return old, new, stack, saves, helper

    def test_retirement_is_fenced_stopped_network_private_and_journaled_before_start(self):
        with GatewayRecordMachine() as m:
            old, new, stack, saves, helper = self.activation(m)
            original = helper.side_effect
            def retire(home):
                self.assertGreater(upd._depth(), 0)
                self.assertFalse(m.active)
                self.assertEqual(upd.pending_message_files(), 0)
                self.assertTrue(upd.read_journal()['custody_cutover'])
                return original(home)
            helper.side_effect = retire
            with stack, patch.object(upd, 'as_hermes', wraps=upd.as_hermes) as runner:
                result = upd.activate()
                calls = [call for call in runner.call_args_list if 'retire-delivery' in call.args[0]]
            helper.assert_called_once_with(hp.HERMES_HOME)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0].args[0], ['/usr/bin/python3', '-I',
                str(hp.INSTALLED / 'bin/ce-assist-state'), 'retire-delivery'])
            self.assertEqual(calls[0].kwargs, {'timeout': 60, 'extra': ['PrivateNetwork=yes']})
            phases = [phase for phase, fields in saves]
            self.assertLess(phases.index('delivery-retired'), phases.index('starting'))
            self.assertEqual(upd.read_journal()['acceptance']['pristine_predicates'], result['pristine_predicates'])
            self.assertEqual(result['pristine_predicates']['reason'], 'pass')

    def test_refused_or_unavailable_glue_metadata_rolls_back_before_new_start_with_diagnostics(self):
        bad = [(1, '{"refused":"live"}', 'private native text'), (0, 'not JSON', ''),
               (0, '{"action":"unknown"}', ''), (0, '{"action":"absent","content":"never save"}', '')]
        for reply in bad:
            with self.subTest(reply=reply), GatewayRecordMachine() as m:
                old, new, stack, saves, helper = self.activation(m)
                with stack, patch.object(upd, 'as_hermes', side_effect=lambda argv, **kw:
                        reply if 'retire-delivery' in argv else (0, '', '')):
                    with self.assertRaisesRegex(ValueError, 'restored and is healthy'):
                        upd.activate()
                helper.assert_not_called()
                self.assertEqual(m.writes[-1][0], 'B6')
                self.assertFalse(any(kind == 'B8' for kind, keys in m.writes))
                failed = next(fields for phase, fields in saves if phase == 'activation-failed')
                self.assertEqual(failed['pristine_predicates']['spool_files'], 0)
                self.assertLess([phase for phase, _ in saves].index('activation-failed'),
                                [phase for phase, _ in saves].index('rolling-back'))
                self.assertNotIn('never save', json.dumps(upd.read_journal()))
                self.assertNotIn('private native text', json.dumps(upd.read_journal()))

    def test_pristine_restart_needs_no_retirement_or_pre_start_spool_check(self):
        # Only leaving a patched runtime retires CE's key; a B8 restart keeps the earlier contract.
        with GatewayRecordMachine() as m:
            old, new, stack, saves, helper = self.activation(m)
            hp.CURRENT.unlink(); hp.CURRENT.symlink_to(new); m.release_running = new
            (hp.HERMES_HOME / 'gateway_state.json').unlink()     # an earlier activation already retired the key
            m.write_record(new)
            spool = hp.HERMES_HOME / 'pending_messages'; spool.mkdir()
            (spool / 'synthetic.json').write_text('never opened')
            drained = []
            def start(argv, **kw):
                if argv[:2] == ['systemctl', 'start'] and not drained:
                    (spool / 'synthetic.json').unlink(); drained.append(True)      # B8 resends natively
                return GatewayRecordMachine.run(m, argv, **kw)
            with stack, patch.object(upd, 'run', side_effect=start), \
                    patch.object(upd, 'as_hermes', wraps=upd.as_hermes) as runner:
                result = upd.activate(new)
                calls = [call for call in runner.call_args_list if 'retire-delivery' in call.args[0]]
            self.assertEqual((result['action'], result['pristine']), ('restarted', 'PASS'))
            self.assertEqual(calls, [])
            helper.assert_not_called()
            self.assertNotIn('delivery-retired', [phase for phase, _ in saves])

    def test_non_pristine_activation_records_no_pristine_vector(self):
        with Machine() as m:
            old, new = m.release(PIN, build=hp.BUILD - 1), m.release(LEGACY, build=hp.BUILD - 1)
            hp.CURRENT.symlink_to(old); m.release_running = old
            saves = []
            real_save = upd.save
            with patch.object(upd, 'save', side_effect=lambda j, phase, **f: (saves.append((phase, f)),
                                                                              real_save(j, phase, **f))[1]), \
                 patch.object(upd, 'running', side_effect=lambda: dict(m.running(), state='active')), \
                 patch.object(upd, 'wait_healthy', side_effect=healthy), self.assertRaises(ValueError):
                upd.activate(new)
            failed = [fields for phase, fields in saves if phase == 'activation-failed']
            self.assertTrue(failed)
            self.assertNotIn('pristine_predicates', failed[0])

    def test_glue_refusal_code_is_journaled_as_an_enum_before_rollback(self):
        cases = [(code, 'retirement_refused', code) for code in ('persist', 'live', 'unsafe')]
        cases += [('surprise', 'retirement_refused', 'unavailable'), (None, 'retirement_refused', 'unavailable')]
        for code, reason, retirement in cases:
            out = 'not JSON at all' if code is None else json.dumps(
                {'error': 'DeliveryRetirementRefused: private native text', 'refused': code})
            with self.subTest(code=code), GatewayRecordMachine() as m:
                old, new, stack, saves, helper = self.activation(m)
                with stack, patch.object(upd, 'as_hermes', side_effect=lambda argv, **kw:
                        (1, out, 'stderr native text') if 'retire-delivery' in argv else (0, '', '')):
                    with self.assertRaisesRegex(ValueError, 'restored and is healthy'):
                        upd.activate()
                phases = [phase for phase, _ in saves]
                failed = saves[phases.index('activation-failed')][1]['pristine_predicates']
                self.assertLess(phases.index('activation-failed'), phases.index('rolling-back'))
                self.assertEqual((failed['reason'], failed['retirement']), (reason, retirement))
                journal = json.dumps(upd.read_journal())
                for text in ('private native text', 'stderr native text', 'surprise', 'not JSON'):
                    self.assertNotIn(text, journal)
                self.assertFalse(any(kind == 'B8' for kind, keys in m.writes))

    def test_still_running_gateway_and_nonempty_spool_refuse_before_retirement_and_start(self):
        for fault in ('not_stopped', 'spool'):
            with self.subTest(fault=fault), GatewayRecordMachine() as m:
                old, new, stack, saves, helper = self.activation(m)
                with stack:
                    if fault == 'spool':
                        spool = hp.HERMES_HOME / 'pending_messages'; spool.mkdir()
                        (spool / 'synthetic.json').write_text('never opened')
                        guard = contextlib.nullcontext()
                    else:
                        guard = patch.object(upd, '_stop')
                    with guard, self.assertRaisesRegex(ValueError, 'restored and is healthy'):
                        upd.activate()
                helper.assert_not_called()
                self.assertFalse(any(kind == 'B8' for kind, keys in m.writes))
                failed = next(fields for phase, fields in saves if phase == 'activation-failed')
                self.assertEqual(failed['pristine_predicates']['reason'],
                                 'service_mismatch' if fault == 'not_stopped' else 'spool_not_empty')
                self.assertEqual(upd.read_journal()['pristine_predicates'], failed['pristine_predicates'])

    def test_failed_deciding_vector_remains_in_journal_after_healthy_rollback(self):
        with GatewayRecordMachine(b8_code_sha='f' * 40) as m:
            old, new, stack, saves, helper = self.activation(m)
            with stack, self.assertRaisesRegex(ValueError, 'restored and is healthy'):
                upd.activate()
            failed = next(fields for phase, fields in saves if phase == 'activation-failed')
            vector = failed['pristine_predicates']
            self.assertEqual((vector['reason'], vector['record'], vector['code_sha_match']),
                             ('code_sha_mismatch', 'current', False))
            self.assertEqual(upd.read_journal()['pristine_predicates'], vector)
            self.assertEqual(m.writes[-1][0], 'B6')
            for value in (PIN['commit'], 'f' * 40, str(new), str(os.getpid())):
                self.assertNotIn(value, json.dumps(vector))


class BuildTests(unittest.TestCase):
    def test_upstream_tui_build_uses_its_lock_and_loads_offline_without_build_dependencies(self):
        source = (ROOT / 'kit/bin/ce-hermes-build').read_text()
        self.assertEqual(hp.BUILD, 9)
        self.assertIn('npm ci --ignore-scripts --no-audit --no-fund', source)
        self.assertIn('unshare -Urn npm run build --prefix ui-tui', source)
        self.assertIn('src/ui-tui/dist/entry.js', source)
        cleanup = source.index('find src -type d -name node_modules -prune -exec rm -rf -- {} +')
        probe = source.index('unshare -Urn /usr/bin/node src/ui-tui/dist/entry.js </dev/null')
        self.assertLess(source.index('uv sync --frozen'), source.index('npm ci'))
        self.assertLess(source.index('npm run build'), cleanup)
        self.assertLess(cleanup, probe)
        readable = source.index('chmod -R u=rwX,go=rX src/ui-tui/dist')
        self.assertLess(source.index("[ -s src/ui-tui/dist/entry.js ]"), readable)
        self.assertLess(readable, cleanup)
        self.assertIn('npm_config_cache="$cache/npm"', source)
        props = hp.build_props('/scratch/release', '/scratch/cache')
        self.assertIn('NoNewPrivileges=yes', props)
        self.assertIn('ProtectHome=tmpfs', props)
        self.assertIn('ReadWritePaths=/scratch/release /scratch/cache', props)
        self.assertFalse(any(prop.startswith(('PrivateNetwork=', 'IPAddressDeny=', 'RestrictAddressFamilies='))
                             for prop in props), 'the locked dependency fetch retains registry access')

    def test_semantic_runtime_requires_an_exact_external_stamp_and_unambiguous_version(self):
        with Machine() as m:
            r = m.release(PIN)
            py = r / 'python' / ('cpython-' + PIN['python'] + '-linux-x86_64-gnu') / 'bin' / 'python3.14'
            py.parent.mkdir(parents=True)
            py.write_text('')
            (r / 'venv/pyvenv.cfg').write_text('home = ' + str(py.parent) + '\n')
            (r / 'src').mkdir()
            stamp = {'commit': PIN['commit'], 'baseVersion': PIN['version'], 'displayVersion': PIN['version'],
                     'distance': 0, 'dirty': False, 'updateMechanism': 'external'}
            path = r / 'src/install-stamp.json'
            label = 'Hermes Agent v' + PIN['version'] + ' (2026.9.24)\n'
            def answer(argv, **kw):
                return (0, 'Python ' + PIN['python'] if 'python' in argv[0] else label, '')
            with patch.object(upd, 'as_hermes', side_effect=answer):
                path.write_text(json.dumps(stamp))
                upd.validate(r, PIN)
                for field, value in (('commit', '0' * 40), ('baseVersion', '0.0.0'),
                                     ('displayVersion', 'unknown'), ('distance', 1),
                                     ('dirty', True), ('updateMechanism', 'self')):
                    with self.subTest(field=field):
                        path.write_text(json.dumps(dict(stamp, **{field: value})))
                        with self.assertRaisesRegex(ValueError, 'install stamp'):
                            upd.validate(r, PIN)
                path.write_text('[]')
                with self.assertRaisesRegex(ValueError, 'install stamp'):
                    upd.validate(r, PIN)
                path.write_text(json.dumps(stamp))
                label = 'Hermes Agent v' + PIN['version'] + '0\n'
                with self.assertRaisesRegex(ValueError, 'Version probe'):
                    upd.validate(r, PIN)
                path.unlink()
                with self.assertRaises(FileNotFoundError):
                    upd.validate(r, PIN)

    def test_the_sealed_tui_bundle_must_be_readable_by_the_owner(self):
        with tempfile.TemporaryDirectory() as t:
            r = pathlib.Path(t) / 'release'
            dist = r / 'src/ui-tui/dist'
            (dist / 'chunks').mkdir(parents=True)
            (dist / 'entry.js').write_text('inert TUI fixture')
            (dist / 'chunks/app.js').write_text('inert chunk')
            for path in (r, r / 'src', r / 'src/ui-tui', dist, dist / 'chunks'):
                path.chmod(0o755)
            for path in (dist / 'entry.js', dist / 'chunks/app.js'):
                path.chmod(0o644)
            upd.tui_readable(r)
            # Upstream's own staging leaves the folder private: the build must refuse it.
            for path, private, readable in ((dist, 0o700, 0o755), (dist / 'chunks', 0o711, 0o755),
                                            (dist / 'entry.js', 0o600, 0o644), (dist / 'chunks/app.js', 0o640, 0o644),
                                            (r / 'src/ui-tui', 0o750, 0o755)):
                with self.subTest(path=path.name, mode=oct(private)):
                    path.chmod(private)
                    try:
                        with self.assertRaisesRegex(ValueError, 'not readable by the owner'):
                            upd.tui_readable(r)
                    finally:
                        path.chmod(readable)
            (dist / 'entry.js').unlink()
            with self.assertRaises(FileNotFoundError):
                upd.tui_readable(r)
            (dist / 'entry.js').symlink_to(dist / 'chunks/app.js')
            with self.assertRaisesRegex(ValueError, 'not a regular file'):
                upd.tui_readable(r)

    def test_validation_reads_the_tui_entry_as_the_unprivileged_service_user(self):
        with Machine() as m:
            r = m.release(PIN)
            py = r / 'python' / ('cpython-' + PIN['python'] + '-linux-x86_64-gnu') / 'bin' / \
                ('python' + PIN['python'].rsplit('.', 1)[0])
            py.parent.mkdir(parents=True)
            py.write_text('')
            (r / 'venv/pyvenv.cfg').write_text('home = ' + str(py.parent) + '\n')
            (r / 'src').mkdir()
            (r / 'src/install-stamp.json').write_text(json.dumps({
                'commit': PIN['commit'], 'baseVersion': PIN['version'], 'displayVersion': PIN['version'],
                'distance': 0, 'dirty': False, 'updateMechanism': 'external'}))
            entry = str(r / 'src/ui-tui/dist/entry.js')
            want = 'Hermes Agent v' + PIN['version'] + ' (' + PIN['tag'][1:] + ')'
            readable = [True]

            def answer(argv, **kw):
                if argv[-1] == entry:
                    return (0, '', '') if readable[0] else (1, '', 'PermissionError: [Errno 13] Permission denied')
                return 0, ('Python ' + PIN['python'] if argv[-1] == '--version' and 'python' in argv[0] else want), ''
            with patch.object(upd, 'as_hermes', side_effect=answer) as probe:
                upd.validate(r, PIN)
                argv, kw = probe.call_args.args[0], probe.call_args.kwargs
                self.assertEqual(argv[0], str(py))
                self.assertEqual(argv[1:3], ['-I', '-c'])
                self.assertEqual(argv[-1], entry)
                self.assertEqual(kw['env']['HERMES_HOME'], '/tmp/probe/.hermes', 'a scratch home, never the real one')
                self.assertIn('PrivateNetwork=yes', kw['props'])
                readable[0] = False
                with self.assertRaisesRegex(ValueError, 'unprivileged user cannot read the TUI bundle: .*Permission denied'):
                    upd.validate(r, PIN)

    def test_the_build_checks_the_tui_after_sealing_and_before_validation(self):
        order = []
        with Machine(), patch.object(upd, '_seal', side_effect=lambda r: order.append('seal')), \
                patch.object(upd, 'tui_readable', side_effect=lambda r: order.append('tui')), \
                patch.object(upd, 'validate', side_effect=lambda r, pin: order.append('validate')):
            upd.build(PIN)
        self.assertEqual(order, ['seal', 'tui', 'validate'])

    def test_build_publishes_a_readable_release_with_a_private_caller_umask(self):
        def build_unit(argv, **kwargs):
            dist = pathlib.Path(argv[-6]) / 'src/ui-tui/dist'
            caller_mask = os.umask(0o022)
            try:
                dist.mkdir(parents=True)
                (dist / 'entry.js').write_text('inert TUI fixture')
            finally:
                os.umask(caller_mask)
            return MagicMock(returncode=0)

        with Machine(), patch.object(upd, 'run', side_effect=build_unit), patch.object(upd, 'validate'):
            previous_mask = os.umask(0o077)
            try:
                release = upd.build(PIN)
            finally:
                os.umask(previous_mask)
            self.assertEqual(release.stat().st_mode & 0o777, 0o755)
            self.assertEqual(upd.pristine(release)['pin'], PIN)

    def test_the_build_runs_as_ce_hermes_in_its_own_sandbox_and_is_validated(self):
        with Machine() as m, patch.object(upd, '_seal') as seal, patch.object(upd, 'tui_readable'), \
                patch.object(upd, 'validate') as validate:
            release = upd.build(PIN)
            build = next(c for c in m.calls if c[0] == 'systemd-run')
            self.assertNotIn('ce_patch', upd.pristine(release))
        self.assertIn('--uid=ce-hermes', build)
        self.assertIn('--property=ProtectHome=tmpfs', build)
        self.assertIn('--property=NoNewPrivileges=yes', build)
        self.assertTrue(any(a.startswith('--property=ReadWritePaths=' + str(release)) for a in build))
        self.assertEqual(build[-6:], [str(release), PIN['repo'], PIN['commit'], PIN['python'], PIN['version'], PIN['tag']])
        self.assertTrue(build[-7].endswith('bin/ce-hermes-build'))
        seal.assert_called_once(); validate.assert_called_once()
        self.assertEqual(release.name, hp.release_name(PIN))

    def test_pristine_proof_rejects_older_recipes_and_either_patch_marker(self):
        with Machine() as m:
            r = m.release(PIN)
            self.assertEqual(upd.pristine(r)['build'], hp.BUILD)
            doc = upd.marker(r)
            (r / hp.MARKER).write_text(json.dumps(dict(doc, ce_patch=None)))
            with self.assertRaisesRegex(ValueError, 'not a pristine build'):
                upd.pristine(r)
            (r / hp.MARKER).write_text(json.dumps(doc))
            (r / 'src').mkdir()
            (r / 'src/.ce-patches.json').write_text('{}')
            with self.assertRaisesRegex(ValueError, 'not a pristine build'):
                upd.pristine(r)
            (r / 'src/.ce-patches.json').unlink()
            (r / 'src/.ce-patches.json').symlink_to(r / 'absent')
            with self.assertRaisesRegex(ValueError, 'not a pristine build'):
                upd.pristine(r)
            old = m.release(PIN, build=hp.BUILD - 1)
            with self.assertRaisesRegex(ValueError, 'not a pristine build'):
                upd.pristine(old)
            self.assertEqual(upd.marker(old)['pin'], PIN, 'rollback still reads the older release')

    def test_a_patch_marker_at_the_release_root_is_also_refused(self):
        with Machine() as m:
            r = m.release(PIN)
            (r / '.ce-patches.json').write_text('{}')
            with self.assertRaisesRegex(ValueError, 'not a pristine build'):
                upd.pristine(r)

    def test_builder_refuses_a_dirty_checkout_before_install_or_git_removal(self):
        with tempfile.TemporaryDirectory() as t:
            root = pathlib.Path(t)
            repo, template = root / 'repo', root / 'template'
            repo.mkdir(); (template / 'hooks').mkdir(parents=True)
            def git(*args):
                return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()
            git('init', '-q')
            git('config', 'user.name', 'Synthetic fixture'); git('config', 'user.email', 'fixture@example.test')
            (repo / 'fixture').write_text('synthetic upstream')
            (repo / '.gitignore').write_text('ignored.py\n')
            git('add', 'fixture', '.gitignore'); git('commit', '-qm', 'fixture')
            commit = git('rev-parse', 'HEAD')
            hook = template / 'hooks/post-checkout'
            env = dict(os.environ, GIT_TEMPLATE_DIR=str(template), CE_HERMES_BUILD_CACHE=str(root / 'cache'))
            # Exercise the actual checkout/clean-check portion. Even a broken check must not
            # download an interpreter or dependencies from a mocked development test.
            checkout = (ROOT / 'kit/bin/ce-hermes-build').read_text().split('\nuv python install', 1)[0] + '\n'
            for name, target in (('clean', None), ('tracked', 'fixture'), ('untracked', 'injected.py'),
                                 ('ignored', 'ignored.py')):
                with self.subTest(name=name):
                    release = root / name; release.mkdir()
                    hook.write_text('#!/bin/sh\n' + ('printf synthetic > ' + target + '\n' if target else 'exit 0\n'))
                    hook.chmod(0o755)
                    result = subprocess.run(['bash', '-s', '--', str(release), str(repo), commit,
                                             PIN['python'], PIN['version'], PIN['tag']], env=env, input=checkout,
                                            capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 3 if target else 0, result.stderr)
                    if target:
                        self.assertIn('not pristine at the pin', result.stderr)
                    self.assertTrue((release / 'src/.git').is_dir(), 'checkout remains diagnosable')
                    self.assertFalse((release / 'src/install-stamp.json').exists())
                    self.assertFalse((release / 'python').exists())

    def test_a_release_that_cannot_create_the_telegram_adapter_is_refused(self):
        with Machine() as m:
            r = m.release(PIN)
            py = r / 'python' / ('cpython-' + PIN['python'] + '-linux-x86_64-gnu') / 'bin' / \
                ('python' + PIN['python'].rsplit('.', 1)[0])
            py.parent.mkdir(parents=True)
            py.write_text('')
            (r / 'venv/pyvenv.cfg').write_text('home = ' + str(py.parent) + '\n')
            (r / 'src').mkdir()
            (r / 'src/install-stamp.json').write_text(json.dumps({
                'commit': PIN['commit'], 'baseVersion': PIN['version'], 'displayVersion': PIN['version'],
                'distance': 0, 'dirty': False, 'updateMechanism': 'external'}))
            want = 'Hermes Agent v' + PIN['version'] + ' (' + PIN['tag'][1:] + ')'

            def answer(argv, **kw):
                if argv[-1] == 'telegram-ready':
                    return 1, '{"ready": false, "detail": "python-telegram-bot is not importable"}', ''
                return 0, ('Python ' + PIN['python'] if argv[-1] == '--version' and 'python' in argv[0] else want), ''
            with patch.object(upd, 'as_hermes', side_effect=answer) as probe:
                with self.assertRaisesRegex(ValueError, 'cannot create the Telegram adapter: .*not importable'):
                    upd.validate(r, PIN)
            argv, kw = probe.call_args.args[0], probe.call_args.kwargs
            self.assertEqual(argv[1:], ['-I', str(hp.INSTALLED / 'bin/ce-assist-state'), 'telegram-ready'])
            self.assertEqual(kw['env']['HERMES_HOME'], '/tmp/probe/.hermes', 'a scratch home, never the real one')
            self.assertIn('PrivateNetwork=yes', kw['props'])

    def test_a_failed_build_removes_only_its_own_release(self):
        with Machine() as m:
            keep = m.release(NEWER)
            failing = lambda argv, **kw: MagicMock(returncode=3, stdout='fetched commit differs from the pin\n')
            with patch.object(upd, 'run', side_effect=failing):
                with self.assertRaisesRegex(ValueError, 'build failed'):
                    upd.build(PIN)
            self.assertFalse((hp.RELEASES / hp.release_name(PIN)).exists())
            self.assertTrue(keep.exists())

    def test_an_existing_verified_release_is_reused_and_a_broken_one_in_use_is_never_overwritten(self):
        with Machine() as m:
            r = m.release(PIN)
            self.assertEqual(upd.build(PIN), r)
            self.assertFalse([c for c in m.calls if c[0] == 'systemd-run'])
            (r / hp.MARKER).write_text('{}')
            hp.CURRENT.symlink_to(r)
            with self.assertRaisesRegex(ValueError, 'never overwritten'):
                upd.build(PIN)

    def test_no_account_means_no_build(self):
        with Machine(), patch.object(upd, 'account', return_value=None):
            with self.assertRaisesRegex(ValueError, 'account'):
                upd.build(PIN)

    def test_sealing_refuses_a_symlink_out_of_the_release(self):
        with tempfile.TemporaryDirectory() as t:
            r = pathlib.Path(t) / 'rel'
            (r / 'venv').mkdir(parents=True)
            (r / 'venv/escape').symlink_to('/etc/passwd')
            with patch('os.chown'), patch('os.lchown'):
                with self.assertRaisesRegex(ValueError, 'escapes'):
                    upd._seal(r)


class StageTests(unittest.TestCase):
    def setUp(self):
        self.get = self.enterContext(patch.object(upd, '_get', return_value=b'{}'))
        self.runtimes = self.enterContext(patch.object(
            upd, 'build_runtimes', return_value={'node': '26.13.1', 'pnpm': '12.24.0'}))

    def fixture_kit(self, base):
        kit = base / 'kit'
        (kit / 'templates').mkdir(parents=True)
        (kit / 'templates/toolchain.json').write_text(json.dumps({'hermes': PIN}))
        return kit

    def test_kit_release_leaves_0222_running_on_node_24_and_stages_0236_on_node_26(self):
        import ce_kit, ce_release
        self.get.return_value = V0236_PACKAGE
        self.runtimes.return_value = {'node': '24.22.3', 'pnpm': '12.24.0'}
        with Machine() as m, patch.object(ce_kit, 'INSTALLED', self.fixture_kit(m.base)), \
                patch.object(hp, 'MANAGED', m.base / 'absent'):
            old, new = m.release(PREVIOUS), m.release(PIN)
            hp.CURRENT.symlink_to(old)
            m.release_running = old
            with patch.object(upd, 'build', return_value=new) as build:
                refused = ce_release.stage_hermes([])
                self.assertEqual((refused['state'], refused['pending']), ('blocked', False))
                self.assertEqual(refused['detail'], 'Upstream v0.23.6 requires node >=26; the build runs node 24.22.3')
                self.get.assert_called_once_with(upd.UPSTREAM_RAW + PIN['commit'] + '/package.json')
                build.assert_not_called()
                self.assertFalse(hp.STAGED.exists())

                with_source_change = ce_release.stage_hermes(['lib/ce_hermes_update.py'])
                self.assertEqual(with_source_change, refused)

                self.runtimes.return_value = {'node': '26.13.1', 'pnpm': '12.24.0'}
                staged = ce_release.stage_hermes([])
                self.assertEqual((staged['state'], staged['pending']), ('staged', True))
                build.assert_called_once_with(PIN)
                self.assertEqual(hp.STAGED.resolve(), new)
            self.assertEqual(hp.CURRENT.resolve(), old)
            self.assertEqual(upd.running()['identity'], hp.identity(PREVIOUS))
            self.assertFalse([call for call in m.calls if call[0] == 'systemctl'])

    def test_prune_keeps_releases_live_role_rows_run_and_deletes_nothing_on_unreadable_rows(self):
        with Machine():
            names = ['v0.22.' + str(n) + '-fixture-b7' for n in range(5)]
            for age, name in enumerate(names):
                (hp.RELEASES / name).mkdir()
                os.utime(hp.RELEASES / name, (age, age))
            with patch.object(upd, 'role_releases', side_effect=ValueError('unreadable role record')):
                upd.prune()
            self.assertEqual(sorted(p.name for p in hp.RELEASES.iterdir()), names)
            with patch.object(upd, 'role_releases', return_value={hp.RELEASES / names[0]}):
                upd.prune()  # a Director still runs the oldest release; the next oldest goes
            self.assertEqual(sorted(p.name for p in hp.RELEASES.iterdir()), [names[0], *names[2:]])

    def test_release_preview_and_staging_agree_on_the_reviewed_runtime_migration(self):
        import ce_release
        with Machine() as m, patch.object(ce_release, 'KIT', self.fixture_kit(m.base)), \
                patch.object(upd, 'build') as build:
            old = m.release(LEGACY, build=5)
            hp.CURRENT.symlink_to(old)
            m.release_running = old
            source = ce_release.Change(ce_release.SOURCE, 'lib/ce_hermes_update.py', 'rewrite')
            changes = ce_release.hermes_changes([source])
            self.assertEqual([change.action for change in changes], ['stage'])
            self.assertIn('built side by side', changes[0].detail)
            plan = ce_release.ReleasePlan('dev', '5.0.133', '5.0.134', None, [source, *changes], [], False, {})
            rendered = ce_release.render_plan(plan)
            self.assertIn('if the system Node and pnpm meet the upstream build engines', rendered)
            self.assertNotIn(ce_release.HERMES_RESTART, rendered)
            self.get.assert_not_called()
            self.runtimes.assert_not_called()
            new = m.release(PIN)
            hp.STAGED.symlink_to(new)
            changes = ce_release.hermes_changes([])
            self.assertEqual([change.action for change in changes], ['keep'])
            self.assertIn('already staged', changes[0].detail)
            with patch.object(hp, 'pin_of', return_value=LEGACY):
                hp.CURRENT.unlink()
                hp.CURRENT.symlink_to(new)
                m.release_running = new
                changes = ce_release.hermes_changes([])
                self.assertEqual([change.action for change in changes], ['keep'])
                self.assertIn('is newer. No version is staged.', changes[0].detail)
            build.assert_not_called()
            self.assertFalse([c for c in m.calls if c[0] == 'systemctl'])

    def test_reviewed_calendar_to_semantic_migration_stages_beside_rollback_runtime(self):
        with Machine() as m:
            old, new = m.release(LEGACY, build=5), m.release(PIN)
            hp.CURRENT.symlink_to(old)
            m.release_running = old
            with patch.object(upd, 'build', return_value=new) as build:
                result = upd.stage(PIN)
            self.assertEqual((result['state'], result['pending']), ('staged', True))
            build.assert_called_once_with(PIN)
            self.assertEqual(pathlib.Path(os.readlink(hp.CURRENT)), old)
            self.assertEqual(pathlib.Path(os.readlink(hp.STAGED)), new)
            self.assertEqual(upd.marker(old)['pin'], LEGACY)
            self.assertFalse([c for c in m.calls if c[0] == 'systemctl'])
            with patch.object(upd, 'build') as again:
                self.assertEqual(upd.stage(PIN)['state'], 'staged')
            again.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'cannot order'):
            upd.older(dict(PIN, version=LEGACY['version']), LEGACY, reviewed=LEGACY)

    """Plain `update apply`: build and point, never start, stop or restart."""

    def test_a_running_hermes_keeps_its_release_and_the_new_one_waits(self):
        with Machine() as m:
            old = m.release(PIN)
            hp.CURRENT.symlink_to(old)
            m.release_running = old
            new = m.release(NEWER)
            with patch.object(upd, 'build', return_value=new):
                result = upd.stage(NEWER)
            self.assertEqual(result['state'], 'staged'); self.assertTrue(result['pending'])
            self.assertEqual(pathlib.Path(os.readlink(hp.STAGED)), new)
            self.assertEqual(pathlib.Path(os.readlink(hp.CURRENT)), old)
            self.assertFalse([c for c in m.calls if c[:1] == ['systemctl']], 'staging touches no service')

    def test_only_a_machine_without_a_release_gets_the_new_one_as_current(self):
        with Machine(active=False) as m:
            new = m.release(NEWER)
            with patch.object(upd, 'build', return_value=new):
                result = upd.stage(NEWER)
            self.assertEqual(result['state'], 'promoted')
            self.assertEqual(pathlib.Path(os.readlink(hp.CURRENT)), new)
            self.assertFalse([c for c in m.calls if c[:1] == ['systemctl']])

    def test_a_stopped_hermes_gets_a_staged_release_never_an_unproven_current(self):
        # Review R1b M2: promoting while stopped (or while a chat holds the gateway) skipped the
        # compatibility check, the snapshot and the rollback target at the next start.
        with Machine(active=False) as m:
            old, new = m.release(PIN), m.release(NEWER)
            hp.CURRENT.symlink_to(old)
            with patch.object(upd, 'build', return_value=new):
                result = upd.stage(NEWER)
            self.assertEqual((result['state'], result['pending']), ('staged', False))
            self.assertEqual(pathlib.Path(os.readlink(hp.CURRENT)), old)
            self.assertEqual(pathlib.Path(os.readlink(hp.STAGED)), new)

    def test_a_newer_staged_release_is_never_replaced_by_an_older_pin(self):
        # Review R2 N1: --system staged v2026.10.1 on a stopped Hermes; a later plain apply with
        # the reviewed v2026.9.24 used to repoint staged to the older release.
        with Machine(active=False) as m:
            hp.CURRENT.symlink_to(m.release(dict(PIN, tag='v0.20.0', version='0.20.0', commit='6' * 40)))
            newer = m.release(NEWER)
            hp.STAGED.symlink_to(newer)
            with patch.object(upd, 'build') as build:
                result = upd.stage(PIN)
            build.assert_not_called()
            self.assertEqual(result['state'], 'staged')
            self.assertEqual(pathlib.Path(os.readlink(hp.STAGED)), newer)

    def test_an_older_reviewed_pin_never_downgrades_an_installed_release(self):
        # Review R1b M1: after --system moved ahead, a plain apply staged the older pin.
        with Machine() as m:
            newer = m.release(NEWER)
            hp.CURRENT.symlink_to(newer); m.release_running = newer
            hp.STAGED.symlink_to(m.release(PIN))
            with patch.object(upd, 'build') as build:
                result = upd.stage(PIN)
            build.assert_not_called()
            self.assertEqual(result['state'], 'newer-installed')
            self.assertFalse(hp.STAGED.is_symlink(), 'a staged older release is dropped, never activated')

    def test_a_current_pin_clears_a_stale_staged_pointer(self):
        with Machine() as m:
            r = m.release(PIN)
            hp.CURRENT.symlink_to(r); hp.STAGED.symlink_to(r)
            m.release_running = r
            self.assertEqual(upd.stage(PIN)['state'], 'current')
            self.assertFalse(hp.STAGED.is_symlink())

    def test_a_release_built_with_an_older_recipe_is_rebuilt_beside_it(self):
        # Live 2.29.0: the release lacked python-telegram-bot; the pin did not change, so without a
        # build recipe the next update saw nothing to do.
        with Machine() as m:
            old = m.release(PIN, build=1)
            hp.CURRENT.symlink_to(old); m.release_running = old
            new = m.release(PIN)
            with patch.object(upd, 'build', return_value=new) as build:
                result = upd.stage(PIN)
            build.assert_called_once_with(PIN)
            self.assertEqual((result['state'], result['pending']), ('staged', True))
            self.assertIn('rebuilt with build recipe ' + str(hp.BUILD), result['detail'])
            self.assertEqual(pathlib.Path(os.readlink(hp.STAGED)), new)
            self.assertEqual(pathlib.Path(os.readlink(hp.CURRENT)), old, 'restart apply activates it, with its checks')
            with patch.object(upd, 'build') as again:
                self.assertEqual(upd.stage(PIN)['state'], 'staged')
            again.assert_not_called()
            hp.CURRENT.unlink(); hp.CURRENT.symlink_to(new); m.release_running = new
            self.assertEqual(upd.stage(PIN)['state'], 'current')
            self.assertTrue(upd.outdated({'identity': hp.identity(PIN)}, PIN), 'no build key: recipe 1')
            self.assertFalse(upd.outdated(upd.installed(), PIN))

    def test_without_the_account_nothing_is_built(self):
        with Machine(), patch.object(upd, 'account', return_value=None), patch.object(upd, 'build') as build:
            self.assertEqual(upd.stage(PIN)['state'], 'not-installed')
        build.assert_not_called()


class ActivationTests(unittest.TestCase):
    def test_configure_receipt_records_the_settings_rendered_by_its_own_restart(self):
        import fcntl
        import yaml
        import ce_admin_fam_dev as dev
        import ce_hermes
        import ce_manage
        from ce_admin_exec import StepError

        prepare = ce_hermes.prepare_start
        relay = {'base_url': 'http://127.0.0.1:6790/bot', 'base_file_url': 'http://127.0.0.1:6790/file/bot'}
        cases = ((None, True, False), ({'schema': 1, 'env_protection': True, 'relay': relay}, False, False),
                 (None, False, True))
        for admin, passed, replace in cases:
            with self.subTest(admin=bool(admin), passed=passed, replace=replace), Machine() as m:
                release = m.release(PIN)
                hp.CURRENT.symlink_to(release)
                m.release_running = release
                settings = m.base / 'hermes.json'
                settings.write_text('{}\n')
                managed = m.base / 'managed'
                step = {'op': 'op-0123456789ab', 'n': 1, 'args': {'setting': 'memory_notifications', 'value': 'off'}}
                before = '2026-01-01T00:00:00+00:00'
                op = {'id': step['op'], 'args': step['args'], 'steps': [{'n': 1, 'started_at': before}]}

                def launch(argv, *, timeout, env=None, **_kwargs):
                    with open(hp.LOCK, 'a') as holder:
                        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with patch.dict(os.environ, env or {}), contextlib.redirect_stdout(io.StringIO()) as out:
                        rc = ce_hermes.main(argv[5:])
                    return subprocess.CompletedProcess(argv, rc, out.getvalue().encode(), b'')

                def probe():
                    if replace:
                        with upd.management():
                            upd.atomic(settings, settings.read_text(), 0o600)
                    return {'passed': passed}

                def render(*, settings):
                    self.assertGreater(upd._depth(), 0)
                    return prepare(settings=settings)

                with contextlib.ExitStack() as stack:
                    enter = stack.enter_context
                    for name, path in (('SETTINGS', settings), ('MANAGED_DIR', managed),
                                       ('MANAGED', managed / 'config.yaml'), ('MANAGED_ENV', managed / '.env')):
                        enter(patch.object(hp, name, path))
                    enter(patch.object(hp, 'read_admin_state', return_value=admin))
                    enter(patch.object(ce_manage, 'STATE', m.base / 'managed-state.json'))
                    enter(patch('pwd.getpwnam', return_value=SimpleNamespace(pw_gid=os.getgid())))
                    enter(patch.object(ce_hermes, 'registered', return_value=[]))
                    enter(patch.object(ce_hermes, 'require_host'))
                    enter(patch.object(ce_hermes, 'prepare_start', side_effect=render))
                    enter(patch.object(ce_hermes, 'prepare_protection'))
                    enter(patch.object(ce_hermes, 'seed', return_value={}))
                    enter(patch.object(ce_hermes, 'renew_boundary', side_effect=probe))
                    enter(patch('ce_core.config', return_value={'repos': []}))
                    enter(patch.object(upd, 'summary', return_value={}))
                    enter(patch.object(upd, 'wait_healthy', side_effect=healthy))
                    enter(patch.object(dev, '_run', side_effect=launch))
                    enter(patch.object(dev, '_show', side_effect=[{'InvocationID': 'old'},
                                                                {'InvocationID': 'inv', 'ActiveState': 'active'}]))
                    if passed:
                        result = dev.hermes_configure(step)
                        self.assertEqual(result['native']['restart']['after'], 'inv')
                    else:
                        with self.assertRaises(StepError) as error:
                            dev.hermes_configure(step)
                        self.assertFalse(error.exception.definite)
                        self.assertEqual('restarted with memory_notifications off' in str(error.exception), not replace)
                    receipt = upd.read_journal()
                    self.assertEqual((receipt['phase'], receipt['reason']), ('accepted', 'configure'))
                    self.assertEqual(upd.read_journal(upd.configure_journal_id(step['op'], step['n'])), receipt)
                    self.assertEqual((receipt['configure']['operation'], receipt['configure']['step']), (step['op'], step['n']))
                    self.assertEqual(receipt['configure']['settings'] == upd.settings_version()[0], not replace)
                    self.assertEqual(dev.readback_hermes_configure(op), None if replace else 'succeeded')
                    document = yaml.safe_load(hp.MANAGED.read_text())
                    self.assertEqual(document['display']['memory_notifications'], 'off')
                    self.assertEqual(document['telegram'].get('base_url'), relay['base_url'] if admin else None)

    def test_configure_restart_refuses_a_release_staged_after_the_settings_write(self):
        import ce_admin_fam_dev as dev
        import ce_hermes
        from ce_admin_exec import StepError

        with Machine() as m:
            old, new = self.setup(m)
            hp.STAGED.unlink()
            settings = m.base / 'hermes.json'
            settings.write_text('{}\n')
            step = {'op': 'op-0123456789ab', 'n': 1, 'args': {'setting': 'memory_notifications', 'value': 'off'}}

            def run(argv, *, timeout, env=None, **_kwargs):
                with upd.management():
                    hp.STAGED.symlink_to(new)
                with patch.dict(os.environ, env or {}):
                    try:
                        return subprocess.CompletedProcess(argv, ce_hermes.main(argv[5:]), b'', b'')
                    except ValueError as error:
                        return subprocess.CompletedProcess(argv, 2, str(error).encode(), b'')

            with patch.object(hp, 'SETTINGS', settings), patch('ce_core.config', return_value={'repos': []}), \
                    patch.object(ce_hermes, 'require_host'), patch.object(ce_hermes, 'renew_boundary', return_value={'passed': True}), \
                    patch.object(upd, 'summary', return_value={}), patch.object(upd, 'wait_healthy', side_effect=healthy), \
                    patch.object(upd, 'compatible'), \
                    patch.object(upd, 'snapshot'), patch.object(dev, '_run', side_effect=run), \
                    patch.object(dev, '_show', return_value={'InvocationID': 'fixture', 'ActiveState': 'active'}), \
                    patch.object(dev, '_render_managed'), self.assertRaises(StepError) as error:
                dev.hermes_configure(step)
            self.assertIn('release is staged', str(error.exception))
            self.assertTrue(error.exception.definite)
            self.assertEqual(upd.pointer(hp.CURRENT), old)
            self.assertEqual(upd.pointer(hp.STAGED), new)
            self.assertEqual(settings.read_bytes(), b'{}\n')
            self.assertIsNone(upd.read_journal())
            self.assertEqual(m.calls, [])

    def test_configure_restart_refuses_settings_replaced_before_the_child_lock(self):
        import ce_admin_fam_dev as dev
        import ce_hermes
        from ce_admin_exec import StepError

        with Machine() as m:
            release = m.release(PIN)
            hp.CURRENT.symlink_to(release)
            m.release_running = release
            settings = m.base / 'hermes.json'
            settings.write_text('{}\n')
            step = {'op': 'op-0123456789ab', 'n': 1, 'args': {'setting': 'memory_notifications', 'value': 'off'}}

            def run(argv, *, timeout, env=None, **_kwargs):
                with upd.management():
                    upd.atomic(settings, settings.read_text(), 0o600)
                with patch.dict(os.environ, env or {}):
                    with self.assertRaisesRegex(ValueError, 'Hermes settings changed before restart'):
                        ce_hermes.main(argv[5:])
                return subprocess.CompletedProcess(argv, 2, b'Hermes settings changed before restart', b'')

            with patch.object(hp, 'SETTINGS', settings), patch('ce_core.config', return_value={'repos': []}), \
                    patch.object(ce_hermes, 'require_host'), patch.object(upd, 'summary', return_value={}), \
                    patch.object(ce_hermes, 'renew_boundary') as probe, patch.object(dev, '_run', side_effect=run), \
                    patch.object(dev, '_show', return_value={}), self.assertRaises(StepError) as error:
                dev.hermes_configure(step)
            self.assertFalse(error.exception.definite)
            self.assertEqual(json.loads(settings.read_bytes())['memory_notifications'], 'off')
            self.assertIsNone(upd.read_journal())
            self.assertEqual(m.calls, [])
            probe.assert_not_called()

    def test_only_healthy_acceptance_refreshes_the_existing_hermes_snapshot_entry(self):
        for fail in (False, True):
            with self.subTest(fail=fail), Machine() as m:
                old, new = self.setup(m)
                doc = {'schema_version': 1, 'versions': {'hermes': hp.identity(PIN), 'orca': 'untouched'},
                       'arch_packages': {'kept': '1'}, 'updated_at': 'original'}
                mu.LOCK.write_text(json.dumps(doc))
                if fail:
                    m.fail_start.add(new.name)
                def acceptance(release, previous_invocation=None, seconds=90):
                    if fail and release == new:
                        raise ValueError('failed new runtime')
                    return healthy(release)
                with patch.object(upd, 'wait_healthy', side_effect=acceptance), \
                        patch.object(upd, 'compatible'), patch.object(upd, 'snapshot'):
                    if fail:
                        with self.assertRaisesRegex(ValueError, 'restored and is healthy'):
                            upd.activate()
                    else:
                        upd.activate()
                self.assertEqual(json.loads(mu.LOCK.read_text()),
                                 dict(doc, versions=dict(doc['versions'], hermes=hp.identity(PIN if fail else NEWER))))

    def test_snapshot_write_failure_is_reported_without_rolling_back_healthy_activation(self):
        with Machine() as m:
            old, new = self.setup(m)
            with patch.object(upd, 'wait_healthy', side_effect=healthy), patch.object(upd, 'compatible'), \
                    patch.object(upd, 'snapshot'), patch.object(mu, 'record_tool_version', side_effect=OSError('write failed')), \
                    patch.object(upd, 'echo') as echo:
                self.assertEqual(upd.activate()['action'], 'activated')
            self.assertEqual(pathlib.Path(os.readlink(hp.CURRENT)), new)
            self.assertEqual(upd.read_journal()['phase'], 'accepted')
            self.assertIn('machine lock was not refreshed', echo.call_args.args[0])
        with Machine() as m:
            self.setup(m)
            with patch.object(upd, 'wait_healthy', side_effect=healthy), patch.object(upd, 'compatible'), \
                    patch.object(upd, 'snapshot'):
                upd.activate()
            self.assertFalse(mu.LOCK.exists(), 'activation never invents a whole-machine snapshot')

    def test_failed_semantic_migration_restores_the_calendar_runtime_and_keeps_staged_candidate(self):
        with Machine() as m:
            old, new = m.release(LEGACY, build=5), m.release(PIN)
            hp.CURRENT.symlink_to(old)
            hp.STAGED.symlink_to(new)
            m.release_running = old
            m.fail_start.add(new.name)
            def acceptance(release, previous_invocation=None, seconds=90):
                if release == new:
                    raise ValueError('new runtime failed')
                return healthy(release)
            with patch.object(upd, 'wait_healthy', side_effect=acceptance), \
                    patch.object(upd, 'compatible'), patch.object(upd, 'snapshot'):
                with self.assertRaisesRegex(ValueError, 'new runtime failed'):
                    upd.activate()
            self.assertEqual(pathlib.Path(os.readlink(hp.CURRENT)), old)
            self.assertEqual(pathlib.Path(os.readlink(hp.STAGED)), new)
            self.assertEqual(upd.read_journal()['phase'], 'rolled-back')
            self.assertTrue(m.active)
            self.assertEqual(m.orca_touched(), [])

    def setup(self, m):
        old, new = m.release(PIN), m.release(NEWER)
        hp.CURRENT.symlink_to(old); hp.STAGED.symlink_to(new)
        m.release_running = old
        hp.HERMES_HOME.mkdir(parents=True)
        (hp.HERMES_HOME / 'state.db').write_text('')
        return old, new

    def test_activation_checks_state_snapshots_swaps_and_accepts(self):
        with Machine() as m:
            old, new = self.setup(m)
            with patch.object(upd, 'wait_healthy', side_effect=healthy), patch.object(upd, 'compatible') as compat, \
                 patch.object(upd, 'snapshot') as snap:
                result = upd.activate()
            self.assertEqual(result['action'], 'activated')
            compat.assert_called_once_with(new); snap.assert_called_once()
            self.assertEqual(pathlib.Path(os.readlink(hp.CURRENT)), new)
            self.assertFalse(hp.STAGED.is_symlink())
            self.assertEqual(upd.read_journal()['phase'], 'accepted')
            self.assertEqual([c for c in m.calls if c[0] == 'systemctl'],
                             [['systemctl', 'stop', 'ce-hermes.service'], ['systemctl', 'start', 'ce-hermes.service']])
            self.assertEqual(m.orca_touched(), [])

    def test_chats_are_refreshed_while_the_gateway_is_stopped_and_a_failure_never_blocks(self):
        import ce_hermes
        with Machine() as m:
            old, new = self.setup(m)
            order = []
            real_run = m.run

            def run(argv, **kw):
                order.append(' '.join(argv[:2]))
                return real_run(argv, **kw)
            with patch.object(upd, 'run', side_effect=run), patch.object(upd, 'wait_healthy', side_effect=healthy), \
                    patch.object(upd, 'compatible'), patch.object(upd, 'snapshot'), \
                    patch.object(ce_hermes, 'refresh_sessions', side_effect=lambda r, a: order.append('refresh ' + str(r))):
                upd.activate()
            self.assertEqual(order, ['systemctl stop', 'refresh ' + str(new), 'systemctl start'])
        with Machine() as m:
            self.setup(m)
            with patch.object(upd, 'wait_healthy', side_effect=healthy), patch.object(upd, 'compatible'), \
                    patch.object(upd, 'snapshot'), patch.object(ce_hermes, 'refresh_sessions', side_effect=OSError('x')):
                self.assertEqual(upd.activate()['action'], 'activated')

    def test_a_new_runtime_that_cannot_read_the_state_is_never_activated(self):
        with Machine() as m:
            old, new = self.setup(m)
            with patch.object(upd, 'compatible', side_effect=ValueError('cannot read a copy')):
                with self.assertRaisesRegex(ValueError, 'cannot read'):
                    upd.activate()
            self.assertEqual(pathlib.Path(os.readlink(hp.CURRENT)), old)
            self.assertFalse([c for c in m.calls if c[0] == 'systemctl'])

    def test_a_failed_activation_rolls_the_runtime_back_and_keeps_personal_state(self):
        with Machine() as m:
            old, new = self.setup(m)
            m.fail_start.add(new.name)
            def health(release, previous_invocation=None, seconds=90):
                if pathlib.Path(release) == new:
                    raise ValueError('not healthy')
                return healthy(release)
            with patch.object(upd, 'wait_healthy', side_effect=health), patch.object(upd, 'compatible'), \
                 patch.object(upd, 'snapshot'):
                with self.assertRaisesRegex(ValueError, 'was restored and is healthy'):
                    upd.activate()
            self.assertEqual(pathlib.Path(os.readlink(hp.CURRENT)), old)
            self.assertEqual(upd.read_journal()['phase'], 'rolled-back')
            self.assertEqual((hp.HERMES_HOME / 'state.db').read_text(), '', 'personal state untouched')
            self.assertEqual(m.orca_touched(), [])

    def test_a_failed_rollback_holds_stopped_with_the_snapshot_named(self):
        with Machine() as m:
            self.setup(m)
            with patch.object(upd, 'wait_healthy', side_effect=ValueError('not healthy')), \
                 patch.object(upd, 'compatible'), patch.object(upd, 'snapshot'):
                with self.assertRaisesRegex(ValueError, 'Hermes is stopped; personal state was not changed'):
                    upd.activate()
            self.assertEqual(upd.read_journal()['phase'], 'rollback-failed')
            self.assertFalse(m.active)
            # The startup guard runs in another process: the recorded controller is gone.
            j = upd.read_journal(); j['controller'] = 999999999
            (hp.JOURNAL / 'transaction.json').write_text(json.dumps(j))
            self.assertIn('Interrupted Hermes activation', upd.journal_blocks())

    def test_an_open_chat_refuses_activation(self):
        with Machine() as m, patch.object(upd, 'chats', return_value=['ce-hermes-chat-0123456789ab.service']):
            self.setup(m)
            with self.assertRaisesRegex(ValueError, 'chat is open'):
                upd.activate()

    def test_recovery_restores_the_previous_runtime_after_an_interrupted_activation(self):
        with Machine() as m:
            old, new = self.setup(m)
            upd.save({'schema_version': 1, 'id': 'a' * 32, 'target': str(new), 'previous': str(old)}, 'promoted')
            j = json.loads((hp.JOURNAL / 'transaction.json').read_text())
            j['controller'] = 999999999
            (hp.JOURNAL / 'transaction.json').write_text(json.dumps(j))
            os.chmod(hp.JOURNAL / 'transaction.json', 0o600)
            with patch.object(upd, 'read_journal', side_effect=lambda: json.loads((hp.JOURNAL / 'transaction.json').read_text())), \
                 patch.object(upd, 'wait_healthy', side_effect=healthy):
                self.assertTrue(upd.journal_blocks())
                result = upd.recover()
            self.assertEqual(result['action'], 'recovered')
            self.assertEqual(pathlib.Path(os.readlink(hp.CURRENT)), old)


class ActivationEdgeTests(unittest.TestCase):
    def test_activating_a_newer_release_drops_an_older_staged_one(self):
        # Review R1b M1(b): --system activated Y and left staged X, a later downgrade.
        with Machine() as m:
            old, x, y = m.release(PIN), m.release(dict(PIN, tag='v2026.9.30', commit='5' * 40)), m.release(NEWER)
            hp.CURRENT.symlink_to(old); hp.STAGED.symlink_to(x); m.release_running = old
            with patch.object(upd, 'wait_healthy', side_effect=healthy):
                upd.activate(y, reason='system')
            self.assertFalse(hp.STAGED.is_symlink())

    def test_a_restarting_gateway_is_stopped_before_the_swap(self):
        with Machine() as m:
            old, new = m.release(PIN), m.release(NEWER)
            hp.CURRENT.symlink_to(old); hp.STAGED.symlink_to(new)
            states = iter([{'state': 'activating', 'invocation': 'i', 'release': None, 'identity': None}])
            real = m.running
            with patch.object(upd, 'running', side_effect=lambda: next(states, None) or real()), \
                 patch.object(upd, 'wait_healthy', side_effect=healthy):
                upd.activate()
            self.assertIn(['systemctl', 'stop', 'ce-hermes.service'], m.calls)

    def test_a_timed_out_unit_is_stopped_not_left_running(self):
        import subprocess
        with Machine() as m:
            calls = []
            def slow(argv, **kw):
                calls.append(list(argv))
                if argv[0] == 'systemd-run':
                    raise subprocess.TimeoutExpired(argv, 1)
                return MagicMock(returncode=0)
            with patch.object(upd, 'run', side_effect=slow), patch.object(upd, 'capture', side_effect=lambda a, **k: calls.append(a) or (0, '')):
                with self.assertRaisesRegex(ValueError, 'unit was stopped'):
                    REAL_AS_HERMES(['/bin/true'])
                with self.assertRaises(subprocess.TimeoutExpired):
                    upd.build(PIN)
            stops = [c for c in calls if c[:2] == ['systemctl', 'stop']]
            self.assertEqual(len(stops), 2)
            self.assertFalse((hp.RELEASES / hp.release_name(PIN)).exists())


class SystemUpdateTests(unittest.TestCase):
    def test_semantic_placeholder_uses_the_stable_tag_but_keeps_the_reviewed_interpreter(self):
        release = {'draft': False, 'prerelease': False, 'tag_name': PIN['tag']}
        project = b'[project]\nversion = "0.0.0"\nrequires-python = ">=3.11,<3.15"\n'
        lock = b'supported-markers = ["python_full_version >= \'3.14\'"]\n'
        with patch.object(upd, '_get', side_effect=[json.dumps(release).encode(), project, lock, b'{}']), \
                patch.object(upd, 'capture', return_value=(0, PIN['commit'] + '\trefs/tags/' + PIN['tag'] + '^{}\n')):
            self.assertEqual(upd.latest(PIN), PIN)
        with patch.object(upd, '_get', side_effect=[
                json.dumps(release).encode(), project.replace(b'0.0.0', b'0.20.0'), lock]), \
                patch.object(upd, 'capture', return_value=(0, PIN['commit'] + '\trefs/tags/' + PIN['tag'] + '^{}\n')):
            with self.assertRaisesRegex(ValueError, 'tag and project version disagree'):
                upd.latest(PIN)

    """--system: the newest verified stable release; the only service it may restart."""

    def plan(self, candidate, installed=PIN):
        with Machine() as m:
            r = m.release(installed)
            hp.CURRENT.symlink_to(r)
            with patch.object(upd, 'latest', return_value=candidate):
                return upd.plan_system(PIN)

    def test_decisions(self):
        self.assertEqual(self.plan(NEWER)['action'], 'update')
        self.assertEqual(self.plan(PIN)['action'], 'current')
        older = dict(PIN, tag='v0.20.0', version='0.20.0', commit='2' * 40)
        self.assertIn('downgrade refused', self.plan(older)['detail'])
        moved = dict(PIN, commit='3' * 40)
        self.assertIn('moved', self.plan(moved)['detail'])

    def test_no_install_and_unreachable_upstream_never_raise(self):
        with Machine():
            self.assertEqual(upd.plan_system(PIN)['action'], 'skip')
        with Machine() as m:
            hp.CURRENT.symlink_to(m.release(PIN))
            with patch.object(upd, 'latest', side_effect=OSError('offline')):
                self.assertEqual(upd.plan_system(PIN)['action'], 'blocked')
        self.assertEqual(upd.plan_system(None)['action'], 'skip')

    def test_a_running_hermes_is_activated_and_a_stopped_one_promoted(self):
        plan = {'action': 'update', 'pin': NEWER}
        with Machine() as m:
            new = m.release(NEWER)
            with patch.object(upd, 'build', return_value=new), patch.object(upd, 'activate', return_value={'action': 'activated'}) as act:
                self.assertEqual(upd.system_update(plan)['action'], 'activated')
            act.assert_called_once_with(new, reason='system')
        with Machine(active=False) as m:
            hp.CURRENT.symlink_to(m.release(PIN))
            new = m.release(NEWER)
            with patch.object(upd, 'build', return_value=new), patch.object(upd, 'activate') as act:
                self.assertEqual(upd.system_update(plan)['action'], 'staged')
            act.assert_not_called()
            self.assertEqual(pathlib.Path(os.readlink(hp.STAGED)), new)
        with Machine(), patch.object(upd, 'chats', return_value=['x']), patch.object(upd, 'build') as build:
            self.assertEqual(upd.system_update(plan)['action'], 'blocked')
            build.assert_not_called()

    def test_latest_refuses_a_prerelease_and_an_interpreter_outside_the_range(self):
        release = {'draft': False, 'prerelease': True, 'tag_name': 'v2026.10.1'}
        with patch.object(upd, '_get', return_value=json.dumps(release).encode()):
            with self.assertRaisesRegex(ValueError, 'stable'):
                upd.latest(LEGACY)
        release['prerelease'] = False
        pyproject = b'[project]\nversion = "0.22.0"\nrequires-python = ">=3.12,<3.15"\n'
        answers = {hp.UPSTREAM_API: json.dumps(release).encode(),
                   'https://raw.githubusercontent.com/NousResearch/hermes-agent/' + 'b' * 40 + '/uv.lock': b'version = 1\n',
                   'https://raw.githubusercontent.com/NousResearch/hermes-agent/' + 'b' * 40 + '/package.json': b'{}'}
        with patch.object(upd, '_get', side_effect=lambda url, limit=0: answers.get(url, pyproject)), \
             patch.object(upd, 'capture', return_value=(0, 'a' * 40 + '\trefs/tags/v2026.10.1\n' + 'b' * 40
                                                        + '\trefs/tags/v2026.10.1^{}\n')):
            with self.assertRaisesRegex(ValueError, 'reviewed pin change'):
                upd.latest(LEGACY)
            pyproject = b'[project]\nversion = "0.22.0"\nrequires-python = ">=3.11,<3.14"\n'
            pin = upd.latest(LEGACY)
        self.assertEqual((pin['tag'], pin['commit'], pin['version'], pin['python']),
                         ('v2026.10.1', 'b' * 40, '0.22.0', LEGACY['python']), 'the peeled commit, not the tag object')

    def test_latest_refuses_a_release_whose_engines_refuse_the_build_node_or_pnpm(self):
        release = {'draft': False, 'prerelease': False, 'tag_name': 'v0.23.6'}
        project = b'[project]\nversion = "0.0.0"\nrequires-python = ">=3.11,<3.15"\n'
        lock = b'version = 1\nsupported-markers = ["python_full_version >= \'3.14\'"]\n'
        v0222 = json.dumps({'engines': {'node': '^22.22.0 || ^24.11.0 || >=26.0.0', 'npm': '<11.10.0 || >=11.17.0'}}).encode()
        machine = {'node': '24.22.3', 'pnpm': '12.24.0'}
        refs = 'd' * 40 + '\trefs/tags/v0.23.6\n' + PIN['commit'] + '\trefs/tags/v0.23.6^{}\n'
        discover = upd.latest

        def latest(package, runtimes=machine):
            with patch.object(upd, '_get', side_effect=[json.dumps(release).encode(), project, lock, package]), \
                    patch.object(upd, 'capture', return_value=(0, refs)), \
                    patch.object(upd, 'build_runtimes', return_value=runtimes):
                return discover(PIN)
        with self.assertRaisesRegex(ValueError, r'v0\.23\.6 requires node >=26; the build runs node 24\.22\.3; Hermes stays'):
            latest(V0236_PACKAGE)
        self.assertEqual(latest(V0236_PACKAGE, {'node': '26.13.1', 'pnpm': '12.24.0'}), PIN)
        with self.assertRaisesRegex(ValueError, r'requires pnpm \^12; the build runs pnpm 11.9.0'):
            latest(V0236_PACKAGE, {'node': '26.13.1', 'pnpm': '11.9.0'})
        self.assertEqual(latest(v0222), PIN, 'a range with a Node 24 alternative is accepted')
        with self.assertRaisesRegex(ValueError, 'a range OS cannot read'):
            latest(json.dumps({'engines': {'node': '22 - 26'}}).encode())
        self.assertEqual(latest(b'{}', {}), PIN, 'no engines, or an unreadable runtime, refuses nothing')
        with self.subTest('plan'), Machine() as m:
            hp.CURRENT.symlink_to(m.release(PREVIOUS))
            with patch.object(upd, 'latest', side_effect=lambda reviewed: latest(V0236_PACKAGE)):
                refused = upd.plan_system(PIN)
            self.assertEqual(refused['action'], 'blocked')
            self.assertIn('requires node >=26', refused['detail'])
            with patch.object(upd, 'latest', side_effect=lambda reviewed:
                              latest(V0236_PACKAGE, {'node': '26.13.1', 'pnpm': '12.24.0'})):
                ready = upd.plan_system(PIN)
            self.assertEqual((ready['action'], ready['pin']), ('update', PIN))

    def test_engine_ranges_read_like_npm(self):
        for version, spec, met in (('24.22.3', '>=26', False), ('26.0.0', '>=26', True), ('12.23.0', '^12', True),
                                   ('13.0.0', '^12', False), ('24.10.0', '^22.22.0 || ^24.11.0 || >=26.0.0', False),
                                   ('24.11.0', '^22.22.0 || ^24.11.0 || >=26.0.0', True), ('0.3.0', '^0.2.3', False),
                                   ('0.2.9', '^0.2.3', True), ('1.3.0', '~1.2.3', False), ('1.2.9', '~1.2', True),
                                   ('1.9.0', '1.x', True), ('2.0.0', '1.x', False), ('5.0.0', '*', True),
                                   ('24.9.0', '>24', False), ('25.0.0', '>24', True), ('24.5.0', '<=24', True),
                                   ('26.1.0', '>=22 <25', False), ('1.2.3', '1.2.3', True), ('1.2.4', '=1.2.3', False)):
            with self.subTest(version=version, spec=spec):
                self.assertIs(upd._satisfies(version, spec), met)
        self.assertIsNone(upd._satisfies('1.0.0', 'npm is refused here'))
        with patch.object(upd, 'capture', side_effect=[(0, 'v24.22.3\n'), (1, '')]):
            self.assertEqual(upd.build_runtimes(), {'node': '24.22.3'})

    def test_semantic_release_lock_cannot_use_the_looser_updater_python_range(self):
        release = {'draft': False, 'prerelease': False, 'tag_name': 'v0.21.6'}
        project = b'[project]\nversion = "0.0.0"\nrequires-python = ">=3.11,<3.15"\n'
        lock = b'version = 1\nsupported-markers = ["python_full_version >= \'3.14\'"]\n'
        with patch.object(upd, '_get', side_effect=[json.dumps(release).encode(), project, lock]), \
                patch.object(upd, 'capture', return_value=(0, 'b' * 40 + '\trefs/tags/v0.21.6^{}\n')):
            with self.assertRaisesRegex(ValueError, r'v0.21.6 locks dependencies for Python >= 3.14.*reviewed runtime migration'):
                upd.latest(LEGACY)

    def test_unknown_lock_markers_and_nonstable_semantic_tags_are_refused(self):
        release = {'draft': False, 'prerelease': False, 'tag_name': 'v0.21.6'}
        project = b'[project]\nversion = "0.0.0"\nrequires-python = ">=3.11,<3.15"\n'
        for supported in ([], ['sys_platform == "linux"'], ['python_version >= "3.11"', 'python_version >= "3.14"']):
            with self.subTest(supported=supported), patch.object(upd, '_get', side_effect=[
                    json.dumps(release).encode(), project,
                    ('supported-markers = ' + json.dumps(supported)).encode()]), \
                    patch.object(upd, 'capture', return_value=(0, 'b' * 40 + '\trefs/tags/v0.21.6^{}\n')):
                with self.assertRaisesRegex(ValueError, 'unsupported interpreter markers'):
                    upd.latest(PIN)
        for tag in ('v0.21.6-rc.1', 'v0.21.6/other', 'refs/tags/v0.21.6', 'v00.21.6'):
            with self.subTest(tag=tag), patch.object(upd, '_get', return_value=json.dumps(dict(release, tag_name=tag)).encode()), \
                    patch.object(upd, 'capture') as resolve:
                with self.assertRaisesRegex(ValueError, 'unexpected tag'):
                    upd.latest(PIN)
                resolve.assert_not_called()

    def test_release_scheme_transition_is_not_a_numeric_downgrade_or_automatic_update(self):
        candidate = dict(PIN, tag='v0.21.6', version='0.0.0', commit='b' * 40)
        plan = self.plan(candidate, installed=LEGACY)
        self.assertEqual(plan['action'], 'blocked')
        self.assertIn('reviewed migration', plan['detail'])
        self.assertNotIn('downgrade', plan['detail'])
        with self.assertRaisesRegex(ValueError, 'reviewed migration'):
            upd.older(candidate, LEGACY)
        with self.assertRaisesRegex(ValueError, 'reviewed migration'):
            tc.version_order(hp.identity(candidate), hp.identity(LEGACY), 'hermes')
        self.assertEqual(tc.version_order(hp.identity(candidate), hp.identity(dict(candidate, tag='v0.21.5')), 'hermes'), 1)


class ToolchainTests(unittest.TestCase):
    def setUp(self):
        pin = json.loads((ROOT / 'kit/templates/toolchain.json').read_text())['pod']
        patcher = patch.object(tc, 'pod_material', return_value={'version': pin['version'],
                                                                'bundle_digest': pin['bundle_digest']})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_hermes_orders_by_tag_and_a_moved_tag_is_never_published(self):
        a, b = hp.identity(PIN), hp.identity(NEWER)
        self.assertEqual(tc.version_order(b, a, 'hermes'), 1)
        self.assertEqual(tc.version_order(a, b, 'hermes'), -1)
        self.assertEqual(tc.version_order(a, a, 'hermes'), 0)
        with self.assertRaisesRegex(ValueError, 'moved tag'):
            tc.version_order(PIN['tag'] + '+' + '9' * 40, a, 'hermes')

    def test_a_newer_installed_release_is_proposed_as_its_whole_pin(self):
        doc = json.loads((ROOT / 'kit/templates/toolchain.json').read_text())
        doc['hermes'] = PIN
        observed = {name: tc.seen(str(value), 'fixture') for _, name, value in tc.pin_entries(doc)}
        observed['hermes'] = tc.seen(hp.identity(NEWER), 'fixture')
        with patch.object(tc, 'observations', return_value=observed), \
             patch.object(upd, 'installed_pin', return_value=NEWER):
            _, newer, older, errors = tc.inspect_pins(doc)
        self.assertEqual((older, errors), ([], []))
        pin = next(p for p in newer if p['path'] == ['hermes'])
        self.assertEqual((pin['reviewed'], pin['candidate']), (PIN, NEWER))
        self.assertEqual(mu.with_pins(doc, [pin])['hermes'], NEWER)
        self.assertEqual(mu.pin_display(NEWER), NEWER['tag'] + ' (111111111111)')

    def test_a_missing_or_staged_hermes_never_blocks_other_pins(self):
        # Review R1b M3: Hermes not installed made update pins refuse; an older installed Hermes
        # (a staged pin waiting for restart apply) sent the owner to --system.
        doc = json.loads((ROOT / 'kit/templates/toolchain.json').read_text())
        doc['hermes'] = PIN
        observed = {name: tc.seen(str(value), 'fixture') for _, name, value in tc.pin_entries(doc)}
        observed['claude'] = tc.seen('9.9.9', 'fixture')
        for hermes in (None, 'v0.20.0+' + '4' * 40):
            with self.subTest(hermes):
                installed_hermes = tc.missing('fixture') if hermes is None else tc.seen(hermes, 'fixture')
                with patch.object(tc, 'observations', return_value=dict(observed, hermes=installed_hermes)), \
                     patch.object(tc, 'derived_pins', return_value=([], [])):
                    _, newer, older, errors = tc.inspect_pins(doc)
                self.assertEqual((older, errors), ([], []))
                self.assertEqual([p['path'] for p in newer], [['claude']])
        moved = tc.seen(PIN['tag'] + '+' + '9' * 40, 'fixture')
        with patch.object(tc, 'observations', return_value=dict(observed, hermes=moved)), \
             patch.object(tc, 'derived_pins', return_value=([], [])):
            self.assertTrue(tc.inspect_pins(doc)[3], 'a moved tag is still an error')

    def test_a_machine_without_hermes_records_no_hermes_lock_entry(self):
        rows = {'kit': {'installed': '2.23.0'}, 'hermes': {'installed': None}, 'claude': {'installed': '1'}}
        written = {}
        with patch.object(mu, 'reviewed_pins', return_value={}), patch.object(mu, 'refreshable_candidate', return_value=None), \
             patch.object(mu, '_read_lock', return_value=None), patch.object(mu, '_verified_pins', return_value={}), \
             patch.object(mu, 'package_versions', return_value={}), \
             patch.object(mu, 'atomic', side_effect=lambda path, text, mode: written.update({str(path): text})), \
             tempfile.TemporaryDirectory() as t, patch.object(mu, 'PENDING', pathlib.Path(t) / 'pending.json'):
            mu._record_versions(None, rows, {}, {mu.SYSTEM})
        lock = json.loads(written[str(mu.LOCK)])
        self.assertNotIn('hermes', lock['versions'])

    def test_rows_show_the_tag(self):
        rows = [{'tool': 'hermes', 'reviewed': hp.identity(PIN), 'installed': hp.identity(NEWER), 'verdict': tc.DRIFTED}]
        text = tc.render(rows)
        self.assertIn(NEWER['tag'], text); self.assertIn('reviewed ' + PIN['tag'], text)
        self.assertNotIn('+', text)

    def test_maintenance_records_the_installed_pin_and_a_hermes_failure_is_not_fatal(self):
        rows = {'oh-my-zsh': {'installed': 'a' * 40}, 'claude': {'installed': '1.0.0'}, 'junie': {'installed': '1'},
                'agy': {'installed': '1.5.14'}, 'pnpm': {'installed': '1'}, 'node': {'installed': '24'},
                'hermes': {'installed': hp.identity(NEWER), 'reviewed': hp.identity(PIN)}}
        with patch.object(upd, 'installed_pin', return_value=NEWER):
            pins = mu._verified_pins(rows, {'tools': {'npm': {}}}, {mu.SYSTEM})
        self.assertEqual(pins[('hermes',)], NEWER)
        # Review R2 N2: an older current beside a staged reviewed pin is no candidate.
        rows['hermes'] = {'installed': hp.identity(PIN), 'reviewed': hp.identity(NEWER)}
        with patch.object(upd, 'installed_pin', return_value=PIN):
            self.assertNotIn(('hermes',), mu._verified_pins(rows, {'tools': {'npm': {}}}, {mu.SYSTEM}))
        resolved = {'hermes': {'action': 'update', 'pin': NEWER}}
        with patch.object(upd, 'system_update', side_effect=ValueError('rolled back')), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            mu._apply_hermes(resolved, lambda *a: None)
        self.assertEqual(resolved['hermes_result']['action'], 'failed')
        self.assertIn('Hermes update failed', out.getvalue())


class PinReleaseTests(unittest.TestCase):
    def test_a_hermes_pin_release_recites_its_documents_and_keeps_orca_citations(self):
        import ce_pins
        base_files = {'kit/templates/toolchain.json': json.dumps({'hermes': PIN, 'orca': 'v1.4.212'}),
                      'VERSION': '2.23.0\n', 'CHANGELOG.md': '# Changelog\n\n## 2.23.0 — x\n',
                      'docs/reference/SOURCES.md': 'Hermes ' + PIN['tag'] + ' and Orca v1.4.212\n',
                      'docs/agents/HERMES.md': 'pinned ' + PIN['tag'] + ' (Hermes Agent v' + PIN['version'] + ')\n'}
        show = lambda root, *args, **kw: base_files[args[1].split(':', 1)[1]]
        git = lambda root, *args, **kw: (0, base_files.get(args[1].split(':', 1)[1], ''), '')
        land = [{'path': ['hermes'], 'reviewed': PIN, 'candidate': NEWER},
                {'path': ['orca'], 'reviewed': 'v1.4.212', 'candidate': 'v1.4.213'}]
        with patch.object(ce_pins, 'must', side_effect=show), patch.object(ce_pins, 'git', side_effect=git):
            files, cited = ce_pins.release_files('/r', 'base', {'id': 'x', 'created_at': None}, land)
        self.assertEqual(files['docs/reference/SOURCES.md'], 'Hermes ' + PIN['tag'] + ' and Orca v1.4.213\n',
                         'only the Hermes guide cites the Hermes tag')
        self.assertEqual(files['docs/agents/HERMES.md'], 'pinned ' + NEWER['tag'] + ' (Hermes Agent v' + NEWER['version'] + ')\n')
        self.assertEqual(json.loads(files['kit/templates/toolchain.json'])['hermes'], NEWER)
        self.assertIn('Hermes release citations', files['CHANGELOG.md'])


class InvariantTests(unittest.TestCase):
    def test_nothing_in_the_hermes_lifecycle_names_orca(self):
        for name in ('ce_hermes_update.py', 'ce_hermes_state.py', 'ce_hermes_preserve.py'):
            text = (ROOT / 'kit/lib' / name).read_text()
            code = '\n'.join(l for l in text.splitlines() if not l.strip().startswith(('#', '"', "'")))
            with self.subTest(name):
                self.assertNotIn('orca-serve', code)
                self.assertNotIn('ce_orca', code)


class PristineNativeSequenceTests(unittest.TestCase):
    """Mocked observation/ordering guards only; no native process, provider, store or server."""

    def acknowledgement_fixture(self, root, *, legacy=False):
        import hermes_pristine_fixture as packet
        f = object.__new__(packet.NativeFixture)
        f.state = root
        f.relay = (type('LegacyRelay', (), {'__module__': 'ce_legacy_relay_fixture'})()
                   if legacy else SimpleNamespace())
        f.gate = object.__new__(packet.LossGate)
        f.gate.lock = threading.Lock()
        f.gate.delivered, f.gate.offset = [], 0
        return f

    def test_wire_acknowledgement_needs_this_served_number_and_a_later_offset(self):
        with tempfile.TemporaryDirectory() as d:
            gate = self.acknowledgement_fixture(pathlib.Path(d)).gate
            gate.delivered = [(900_000_000_010, 100)]
            gate.offset = 900_000_000_011
            self.assertTrue(gate.acknowledged({900_000_000_010}))
            self.assertFalse(gate.acknowledged({900_000_000_011}))
            self.assertFalse(gate.acknowledged(set()))
            gate.delivered.append((900_000_000_011, 100))
            self.assertFalse(gate.acknowledged({900_000_000_011}))
            gate.offset += 1
            self.assertTrue(gate.acknowledged({900_000_000_011}))

    def test_current_edit_acknowledgement_cannot_use_its_original_message(self):
        with tempfile.TemporaryDirectory() as d:
            f = self.acknowledgement_fixture(pathlib.Path(d))
            (f.state / 'pending.json').write_text(json.dumps({'_meta': {'served': {
                '900000000010': {'update_id': 10}, '900000000011': {'update_id': 11}}}}))
            original = {'update_id': 10, 'message': {'message_id': 100}}
            edited = {'update_id': 11, 'edited_message': {'message_id': 100}}
            f.gate.delivered = [(900_000_000_010, 100)]
            f.gate.offset = 900_000_000_011
            self.assertTrue(f.acknowledged(original))
            self.assertFalse(f.acknowledged(edited))
            f.gate.delivered.append((900_000_000_011, 100))
            self.assertFalse(f.acknowledged(edited))
            f.gate.offset += 1
            self.assertTrue(f.acknowledged(edited))

    def test_legacy_edit_acknowledgement_needs_its_exact_original_update_number(self):
        with tempfile.TemporaryDirectory() as d:
            f = self.acknowledgement_fixture(pathlib.Path(d), legacy=True)
            f.served = MagicMock(side_effect=AssertionError('legacy has no current served-number map'))
            original = {'update_id': 10, 'message': {'message_id': 100}}
            edited = {'update_id': 11, 'edited_message': {'message_id': 100}}
            f.gate.delivered, f.gate.offset = [(10, 100)], 11
            self.assertTrue(f.acknowledged(original))
            self.assertFalse(f.acknowledged(edited))
            f.gate.delivered.append((11, 100))
            self.assertFalse(f.acknowledged(edited))
            f.gate.offset = 12
            self.assertTrue(f.acknowledged(edited))
            f.served.assert_not_called()

    def test_current_input_without_a_served_mapping_has_no_acknowledgement(self):
        with tempfile.TemporaryDirectory() as d:
            f = self.acknowledgement_fixture(pathlib.Path(d))
            (f.state / 'pending.json').write_text(json.dumps({'_meta': {'served': {}}}))
            f.gate.delivered, f.gate.offset = [(900_000_000_010, 100)], 900_000_000_020
            self.assertFalse(f.acknowledged({'update_id': 10, 'message': {'message_id': 100}}))

    def compression_fixture(self, *, copy_first=False):
        import hermes_pristine_fixture as packet
        model_response = packet.NativeFixture.model_response
        class Fixture(SimpleNamespace):
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
        history, completed, waits = [], [], []
        state = {'aux': 0, 'rows': 1}
        f = Fixture(gate=SimpleNamespace(dropped=1), model=SimpleNamespace(),
                    llm=SimpleNamespace(Text=lambda text: text), block_next=False,
                    native_starts=0, native_code_checks=0, registry_checks=0, reads=0)
        f.text = lambda text: {'update_id': len(completed) + 1,
                              'message': {'message_id': len(completed) + 1, 'date': 1, 'text': text}}
        def taken(update, baseline=0):
            if 'edited_message' in update:
                self.assertEqual(baseline, 1)
                return {'confirmed': 1, 'distinct_uids': 2}
            answer = model_response(f, {})
            history.extend([('user', len(update['message']['text'].encode()), 0),
                            ('assistant', len(answer.encode()), 0)])
            completed.append(update)
            return {'confirmed': 1, 'distinct_uids': 1}
        f.taken = taken
        f.model.aux_requests = lambda: [None] * state['aux']
        f.rows, f.count = lambda update: state['rows'], lambda update: 1
        f.fake = SimpleNamespace(edit=lambda update, **fields: {'update_id': 100,
                                'edited_message': dict(update['message'], **fields)})
        f.pending = lambda update: {'state': 'offered', 'baseline': 1}
        f.ingress = lambda update: {'delivery': {'state': 'offered'}}
        f.command = MagicMock(return_value={'update_id': 101})
        f.acknowledged = lambda update: True
        def wait(predicate):
            outcomes = []
            waits.append(outcomes)
            for _ in range(3):
                outcomes.append(predicate())
                if outcomes[-1]:
                    return
                if copy_first and state['rows'] == 1:
                    state['rows'] = 2
                elif not state['aux']:
                    state['aux'] = 1
                else:
                    state['rows'] = 2
            self.fail('synthetic compression predicate did not complete')
        f.wait = wait
        def stop(**kwargs):
            self.assertEqual(kwargs, {'planned': True})
            self.assertEqual((state['aux'], state['rows']), (1, 2))
        f.stop, f.start = MagicMock(side_effect=stop), MagicMock()
        f.confirmation_profile = lambda: pathlib.Path('/synthetic/read-only')
        db = MagicMock()
        db.execute.return_value.fetchall.side_effect = lambda: list(history)
        return f, db, history, waits

    def test_compression_fixture_prepares_a_head_above_the_native_structural_minimum(self):
        import hermes_pristine_fixture as packet
        f, db, history, waits = self.compression_fixture()
        class AtCompressionCommand(Exception):
            pass
        def command(value):
            self.assertEqual(value, '/compress here 2')
            metrics = packet.compression_precondition(history)
            self.assertGreater(metrics['compression_head_rows'], 3 + 3 + 1)
            self.assertGreater(metrics['compression_middle_before_min_bytes'],
                               metrics['compression_middle_after_upper_bytes'])
            self.assertEqual(history[-1][1], len('CE220FIXTURE'), 'historical reply restored before protected input')
            self.assertFalse(hasattr(f, 'compression_history_reply'))
            raise AtCompressionCommand
        f.command.side_effect = command
        with patch.object(packet.sqlite3, 'connect', return_value=db), self.assertRaises(AtCompressionCommand):
            packet.compression(f)

    def test_compression_requires_both_native_auxiliary_activity_and_a_durable_copy(self):
        import hermes_pristine_fixture as packet
        f, db, history, waits = self.compression_fixture()
        with patch.object(packet.sqlite3, 'connect', return_value=db) as opened:
            counts = packet.compression(f)
        self.assertIn('mode=ro&readonly_shm=1', opened.call_args.args[0])
        self.assertEqual(waits, [[True], [True], [False, False, True]])
        self.assertEqual(counts['compression_original_rows_before'], 1)
        self.assertEqual(counts['compression_original_rows_after'], 2)
        self.assertEqual(counts['distinct_after_compression'], 1)
        self.assertEqual(counts['compression_calls'], 1)
        for key in ('compression_control_created', 'compression_control_acknowledged',
                    'compression_copy_observed', 'compression_stop_entered', 'compression_restart_entered'):
            self.assertEqual(counts[key], 1)
        self.assertEqual(counts['compression_seeds_completed'], packet.COMPRESSION_SEED_EXCHANGES)
        f.stop.assert_called_once()
        f.start.assert_called_once()

    def test_compression_still_requires_aux_when_a_copy_is_observed_first(self):
        import hermes_pristine_fixture as packet
        f, db, history, waits = self.compression_fixture(copy_first=True)
        with patch.object(packet.sqlite3, 'connect', return_value=db):
            counts = packet.compression(f)
        self.assertEqual(waits[-1], [False, False, True])
        self.assertEqual(counts['compression_aux_after'], 1)
        self.assertEqual(counts['compression_original_rows_after'], 2)

    def test_compression_precondition_rejects_effective_short_assistant_history(self):
        import hermes_pristine_fixture as packet
        f, db, history, waits = self.compression_fixture()
        f.llm.Text = lambda text: 'CE220FIXTURE'
        with patch.object(packet.sqlite3, 'connect', return_value=db), self.assertRaises(AssertionError):
            packet.compression(f)
        self.assertFalse(hasattr(f, 'compression_history_reply'))
        f.command.assert_not_called()
        f.stop.assert_not_called()

    def test_compression_restores_the_existing_main_response_after_a_seed_failure(self):
        import hermes_pristine_fixture as packet
        f, db, history, waits = self.compression_fixture()
        f.compression_history_reply = 'synthetic original responder'
        f.taken = MagicMock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):
            packet.compression(f)
        self.assertEqual(f.compression_history_reply, 'synthetic original responder')
        self.assertEqual(f.compression_counts, {'compression_seeds_completed': 0})
        f.command.assert_not_called()

    def test_compression_failure_exports_only_the_numeric_observed_stage(self):
        import hermes_pristine_fixture as packet
        f, db, history, waits = self.compression_fixture()
        original_wait = f.wait
        def wait(predicate):
            if len(waits) == 2:
                self.assertFalse(predicate())
                raise TimeoutError()
            original_wait(predicate)
        f.wait = wait
        with patch.object(packet.sqlite3, 'connect', return_value=db), \
                patch.object(packet, 'NativeFixture', return_value=f), \
                patch.object(packet, 'scenario_plan', return_value=[(('compression-edit',), packet.compression)]):
            (row,) = packet.run(pathlib.Path('/synthetic'), None, None, pathlib.Path('/synthetic'),
                               ('compression-edit',))
        self.assertEqual(row['verdict'], 'FAIL')
        counts = row['counts']
        self.assertIn('compression_seeds_completed', counts)
        self.assertIn('compression_control_acknowledged', counts)
        self.assertIn('compression_aux_after', counts)
        self.assertEqual(counts['compression_seeds_completed'], packet.COMPRESSION_SEED_EXCHANGES)
        self.assertEqual(counts['compression_control_acknowledged'], 1)
        self.assertEqual(counts['compression_aux_after'], 0)
        self.assertNotIn('compression_copy_observed', counts)
        self.assertNotIn('compression_stop_entered', counts)
        self.assertTrue(all(type(value) is int and value >= 0 for value in counts.values()))

    def test_compression_self_check_rejects_the_old_insufficient_history(self):
        import hermes_pristine_fixture as packet
        scenarios = tuple(name for names, _ in packet.scenario_plan() for name in names)
        packet.self_check(scenarios)
        with patch.object(packet, 'COMPRESSION_SEED_EXCHANGES', 4), self.assertRaises(AssertionError):
            packet.self_check(scenarios)

    def observation_fixture(self, replies):
        import hermes_pristine_fixture as packet
        f = object.__new__(packet.NativeFixture)
        f.proc, f.pulse = None, MagicMock()
        f.confirm = MagicMock(side_effect=replies)
        return f

    @contextlib.contextmanager
    def observation_clock(self):
        import hermes_pristine_fixture as packet
        clock = [0.0]
        def sleep(seconds):
            clock[0] += seconds
        with patch.object(packet.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(packet.time, 'sleep', side_effect=sleep):
            yield clock

    def taken_observation_fixture(self, replies):
        f = self.observation_fixture(replies)
        update = {'message': {'message_id': 100, 'date': 1}}
        f.ingress = lambda update: {'delivery': {'state': 'confirmed'}}
        f.pending = lambda update: None
        f.runtime = lambda: {'busy': False}
        f.acknowledged = lambda update: True
        sent = SimpleNamespace(fields={'text': 'CE220FIXTURE', 'reply_parameters': {'message_id': 100}})
        f.fake = SimpleNamespace(called=lambda method: [sent] if method == 'sendMessage' else [])
        f.final_seen = {}
        return f, update

    def test_taken_waits_through_content_unknown_at_both_snapshot_points(self):
        unknown = {'store': {'state': 'unknown', 'reason': 'managed store contents changed during read'}}
        stable = {'store': {'state': 'ok', 'counts': {'100': 1}}}
        f, update = self.taken_observation_fixture([unknown, unknown, stable, unknown, unknown, stable])
        with self.observation_clock():
            self.assertEqual(f.taken(update), {'confirmed': 1, 'baseline': 0, 'distinct_uids': 1})
        self.assertEqual(f.confirm.call_count, 6)
        self.assertEqual(f.observation_unknowns, {'contents_changed': 4})

    def test_taken_persistent_unknown_fails_at_each_original_phase_deadline(self):
        unknown = {'store': {'state': 'unknown', 'reason': 'managed store contents changed during read'}}
        for final in (False, True):
            with self.subTest(final=final):
                f, update = self.taken_observation_fixture(None)
                def confirm(messages):
                    if final and f.confirm.call_count == 1:
                        return {'store': {'state': 'ok', 'counts': {'100': 1}}}
                    return unknown
                f.confirm.side_effect = confirm
                with self.observation_clock() as clock, self.assertRaises(TimeoutError):
                    f.taken(update)
                self.assertEqual(clock[0], 60)
                self.assertGreater(f.observation_unknowns['contents_changed'], 1)
                self.assertEqual(f.final_seen, {})
                self.assertIsNone(f._wait_deadline)

    def test_taken_stable_zero_or_an_unremoved_payload_still_fails(self):
        for count, pending in ((0, None), (1, {'state': 'offered'})):
            with self.subTest(count=count, pending=pending):
                f, update = self.taken_observation_fixture([{'store': {'state': 'ok', 'counts': {'100': count}}}])
                f.pending = lambda update: pending
                with self.observation_clock(), self.assertRaises(AssertionError):
                    f.taken(update)
                f.confirm.assert_called_once()

    def test_count_waits_for_stable_zero_without_substituting_unknown(self):
        unknown = {'store': {'state': 'unknown', 'reason': 'managed store contents changed during read'}}
        f = self.observation_fixture([unknown] * 3 + [{'store': {'state': 'ok', 'counts': {'100': 0}}}])
        with self.observation_clock():
            self.assertEqual(f.count({'message': {'message_id': 100, 'date': 1}}), 0)
        self.assertEqual(f.confirm.call_count, 4)
        self.assertEqual(f.observation_unknowns, {'contents_changed': 3})

    def test_count_unknown_expires_without_resetting_the_existing_wait_deadline(self):
        unknown = {'store': {'state': 'unknown', 'reason': 'managed store contents changed during read'}}
        update = {'message': {'message_id': 100, 'date': 1}}
        for timeout in (None, 0.12):
            with self.subTest(timeout=timeout):
                f = self.observation_fixture(None)
                f.confirm.return_value = unknown
                with self.observation_clock() as clock, self.assertRaises(TimeoutError):
                    if timeout is None:
                        f.count(update)
                    else:
                        f.wait(lambda: f.count(update) == 1, timeout=timeout)
                limit = 60 if timeout is None else timeout
                self.assertGreaterEqual(clock[0], limit)
                self.assertLess(clock[0], limit + 0.051)
                self.assertGreater(f.confirm.call_count, 1)
                self.assertEqual(f.observation_unknowns, {'contents_changed': f.confirm.call_count})

    def test_count_never_waits_through_an_unsafe_or_unrecognized_unknown(self):
        import hermes_pristine_fixture as packet
        for reason, kind in {**packet.CONFIRMATION_UNKNOWN_REASONS,
                             'synthetic unexpected reason': 'other_unknown'}.items():
            if kind in ('read_unavailable', 'directory_entries_changed', 'contents_changed'):
                continue
            with self.subTest(kind=kind):
                f = self.observation_fixture([{'store': {'state': 'unknown', 'reason': reason}}])
                with self.observation_clock() as clock, self.assertRaises(AssertionError):
                    f.count({'message': {'message_id': 100, 'date': 1}})
                f.confirm.assert_called_once()
                self.assertEqual(clock[0], 0)
                self.assertEqual(f.observation_unknowns, {kind: 1})

    def test_count_rejects_a_stable_observation_returned_after_the_deadline(self):
        f = self.observation_fixture(None)
        update = {'message': {'message_id': 100, 'date': 1}}
        with self.observation_clock() as clock:
            def late(messages):
                clock[0] = 0.12
                return {'store': {'state': 'ok', 'counts': {'100': 1}}}
            f.confirm.side_effect = late
            with self.assertRaises(TimeoutError):
                f.wait(lambda: f.count(update) == 1, timeout=0.12)
        f.confirm.assert_called_once()
        self.assertIsNone(f._wait_deadline)

    def test_observed_count_preserves_unknown_and_count_waits_for_a_known_value(self):
        import hermes_pristine_fixture as packet
        f = object.__new__(packet.NativeFixture)
        f.proc, f.pulse = None, MagicMock()
        update = {'message': {'message_id': 100, 'date': 1}}
        f.confirm = MagicMock(return_value={'store': {'state': 'unknown',
                             'reason': 'managed store schema, lock or read is unavailable'}})
        self.assertIsNone(f.observed_count(update))
        with self.observation_clock(), self.assertRaises(TimeoutError):
            f.count(update)
        f.confirm.return_value = {'store': {'state': 'ok', 'counts': {'100': 0}}}
        self.assertEqual(f.observed_count(update), 0)
        self.assertEqual(f.count(update), 0)
        for value in (-1, True, '1'):
            f.confirm.return_value = {'store': {'state': 'ok', 'counts': {'100': value}}}
            with self.subTest(value=value), self.assertRaises(AssertionError):
                f.observed_count(update)

    def test_observed_count_records_fixed_reasons_and_never_retries_unsafe_files(self):
        import hermes_pristine_fixture as packet
        f = object.__new__(packet.NativeFixture)
        update = {'message': {'message_id': 100, 'date': 1}}
        for reason, kind in packet.CONFIRMATION_UNKNOWN_REASONS.items():
            if kind in ('read_unavailable', 'directory_entries_changed', 'contents_changed'):
                continue
            with self.subTest(kind=kind):
                f.observation_unknowns = {}
                f.confirm = MagicMock(return_value={'store': {'state': 'unknown', 'reason': reason}})
                with self.assertRaises(AssertionError):
                    f.observed_count(update)
                f.confirm.assert_called_once()
                self.assertEqual(f.observation_unknowns, {kind: 1})
        f.observation_unknowns = {}
        f.confirm = MagicMock(return_value={'store': {'state': 'unknown', 'reason': 'synthetic unexpected reason'}})
        with self.assertRaises(AssertionError):
            f.observed_count(update)
        f.confirm.assert_called_once()
        self.assertEqual(f.observation_unknowns, {'other_unknown': 1})

    def test_reader_unknown_still_fails_at_the_existing_wait_deadline(self):
        import hermes_pristine_fixture as packet
        f = object.__new__(packet.NativeFixture)
        f.proc, f.pulse = None, MagicMock()
        f.confirm = MagicMock(return_value={'store': {'state': 'unknown',
                             'reason': 'managed store schema, lock or read is unavailable'}})
        update = {'message': {'message_id': 100, 'date': 1}}
        with self.assertRaises(TimeoutError):
            f.wait(lambda: f.observed_count(update) == 1, timeout=0.06)
        self.assertGreaterEqual(f.observation_unknowns['read_unavailable'], 1)
        f.confirm.reset_mock()
        f.confirm.return_value = {'store': {'state': 'unknown', 'reason': 'managed store is not read-only'}}
        with self.assertRaises(AssertionError):
            f.wait(lambda: f.observed_count(update) == 1, timeout=0.06)
        f.confirm.assert_called_once()

    def test_directory_entry_unknown_waits_for_a_later_read_without_claiming_confirmation(self):
        import hermes_pristine_fixture as packet
        f = object.__new__(packet.NativeFixture)
        f.proc, f.pulse = None, MagicMock()
        update = {'message': {'message_id': 100, 'date': 1}}
        unknown = {'store': {'state': 'unknown',
                            'reason': 'managed store directory entries changed during read'}}
        f.confirm = MagicMock(side_effect=[unknown, {'store': {'state': 'ok', 'counts': {'100': 1}}}])
        f.wait(lambda: f.observed_count(update) == 1, timeout=0.06)
        self.assertEqual(f.confirm.call_count, 2)
        self.assertEqual(f.observation_unknowns, {'directory_entries_changed': 1})
        f.confirm = MagicMock(return_value=unknown)
        with self.assertRaises(TimeoutError):
            f.wait(lambda: f.observed_count(update) == 1, timeout=0.06)

    def test_content_unknown_waits_for_a_fresh_count_and_keeps_the_existing_deadline(self):
        import hermes_pristine_fixture as packet
        f = object.__new__(packet.NativeFixture)
        f.proc, f.pulse = None, MagicMock()
        update = {'message': {'message_id': 100, 'date': 1}}
        unknown = {'store': {'state': 'unknown', 'reason': 'managed store contents changed during read'}}
        f.confirm = MagicMock(return_value=unknown)
        self.assertIsNone(f.observed_count(update))
        with self.observation_clock(), self.assertRaises(TimeoutError):
            f.count(update)
        f.confirm.reset_mock()
        f.observation_unknowns = {}
        f.confirm.side_effect = [unknown, {'store': {'state': 'ok', 'counts': {'100': 1}}}]
        f.wait(lambda: f.observed_count(update) == 1, timeout=0.06)
        self.assertEqual(f.confirm.call_count, 2)
        self.assertEqual(f.observation_unknowns, {'contents_changed': 1})
        f.confirm.side_effect = None
        with self.assertRaises(TimeoutError):
            f.wait(lambda: f.observed_count(update) == 1, timeout=0.06)

    def test_startup_snapshot_uses_the_original_readiness_deadline(self):
        import hermes_pristine_fixture as packet
        with tempfile.TemporaryDirectory() as d:
            f = object.__new__(packet.NativeFixture)
            f.release, f.home, f.profile = pathlib.Path('/synthetic/release'), pathlib.Path(d), pathlib.Path(d)
            f.native_starts = f.native_code_checks = 0
            (f.profile / 'gateway_state.json').write_text(json.dumps({'code_sha': 'fixture-pin'}))
            f.native_commit = lambda: 'fixture-pin'
            f.runtime = lambda: {'busy': False}
            f.fake = SimpleNamespace(called=lambda method: [True])
            waits = []
            def wait(predicate, timeout=60):
                waits.append(timeout)
                if not predicate():
                    self.assertTrue(predicate())
            f.wait = wait
            ready = MagicMock(side_effect=[False, True])
            with patch.object(packet.subprocess, 'Popen', return_value=SimpleNamespace(pid=123)) as launch:
                f.start(ready=ready)
            self.assertEqual(ready.call_count, 2)
            self.assertEqual(waits, [90, 60])
            self.assertEqual((f.native_starts, f.native_code_checks), (1, 1))
            launch.assert_called_once()

    def test_confirmation_profile_is_the_same_store_through_the_readonly_alias(self):
        import hermes_pristine_fixture as packet
        f = object.__new__(packet.NativeFixture)
        f.root = packet.SYNTHETIC_ROOT / 'case-7'
        f.profile = f.root / 'home/.hermes'
        expected = packet.CONFIRMATION_ROOT / 'case-7/home/.hermes'
        with patch.object(packet.os.path, 'samefile', return_value=True) as same, \
             patch.object(packet.os, 'statvfs', return_value=SimpleNamespace(f_flag=os.ST_RDONLY)) as mount:
            self.assertEqual(f.confirmation_profile(), expected)
        same.assert_called_once_with(expected, f.profile)
        mount.assert_called_once_with(expected)

    def test_confirmation_profile_refuses_a_different_store_or_writable_view(self):
        import hermes_pristine_fixture as packet
        f = object.__new__(packet.NativeFixture)
        f.root = packet.SYNTHETIC_ROOT / 'case-7'
        f.profile = f.root / 'home/.hermes'
        for same, flags in ((False, os.ST_RDONLY), (True, 0)):
            with self.subTest(same=same, flags=flags), \
                 patch.object(packet.os.path, 'samefile', return_value=same), \
                 patch.object(packet.os, 'statvfs', return_value=SimpleNamespace(f_flag=flags)), \
                 self.assertRaises(AssertionError):
                f.confirmation_profile()
        f.root = pathlib.Path('/outside-synthetic-case')
        with self.assertRaises(ValueError):
            f.confirmation_profile()

    def test_confirmation_and_direct_sql_observations_use_only_the_readonly_profile(self):
        import ce_admin
        import hermes_pristine_fixture as packet
        f = object.__new__(packet.NativeFixture)
        f.reads = 0
        f.profile = packet.SYNTHETIC_ROOT / 'case-7/home/.hermes'
        readonly = packet.CONFIRMATION_ROOT / 'case-7/home/.hermes'
        f.confirmation_profile = MagicMock(return_value=readonly)
        f.relay = SimpleNamespace(status=lambda: {'identity': 'ok'})
        messages = [{'message_id': 100, 'date': 1}]
        store = {'state': 'ok', 'counts': {'100': 2}}
        with patch.object(ce_admin, 'hermes_confirm', return_value=store) as reader:
            self.assertIs(f.confirm(messages)['store'], store)
        reader.assert_called_once_with(messages, owner=str(packet.OWNER), home=readonly, uid=os.getuid())
        connection = MagicMock()
        connection.execute.return_value.fetchone.return_value = (2,)
        with patch.object(packet.sqlite3, 'connect', return_value=connection) as sql:
            self.assertEqual(f.rows({'message': {'message_id': 100}}), 2)
        sql.assert_called_once_with((readonly / 'state.db').as_uri() + '?mode=ro&readonly_shm=1', uri=True)
        connection.close.assert_called_once_with()

    def legacy_history(self, root):
        import hermes_pristine_fixture as packet
        f = object.__new__(packet.NativeFixture)
        f.root, f.seq = root, 1
        f.state = root / 'relay'
        f.state.mkdir(mode=0o700)
        (f.state / 'pending.json').write_text(json.dumps({'_meta': {'served': {}}}))
        f.relay = SimpleNamespace(_held={}, _ingress={})
        f.gate, f.fake = SimpleNamespace(delivered=[]), SimpleNamespace(queue=[])
        return f

    def test_old_relay_loads_its_own_empty_history_before_the_new_relay_upgrade(self):
        import hermes_pristine_fixture as packet
        class BeforeOldSourceLoad(Exception):
            pass
        with tempfile.TemporaryDirectory() as d:
            f = self.legacy_history(pathlib.Path(d))
            earlier = f.state
            before = (earlier / 'pending.json').read_bytes()
            def inspect():
                self.assertNotEqual(f.state, earlier)
                self.assertEqual(f.state.parent, f.root)
                self.assertEqual(f.state.stat().st_mode & 0o777, 0o700)
                self.assertEqual(list(f.state.iterdir()), [])
                self.assertEqual((earlier / 'pending.json').read_bytes(), before)
                raise BeforeOldSourceLoad
            source = SimpleNamespace(read_bytes=MagicMock(side_effect=inspect))
            with patch.object(packet, 'LEGACY_RELAY_PATH', source), self.assertRaises(BeforeOldSourceLoad):
                f.new_relay(legacy=True)
            source.read_bytes.assert_called_once_with()

    def test_legacy_history_switch_refuses_any_prior_synthetic_input(self):
        import hermes_pristine_fixture as packet
        for fault in ('held', 'ingress', 'wire', 'upstream'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as d:
                f = self.legacy_history(pathlib.Path(d))
                earlier = f.state
                if fault == 'held':
                    f.relay._held[1] = {}
                elif fault == 'ingress':
                    f.relay._ingress[1] = {}
                elif fault == 'wire':
                    f.gate.delivered.append((900_000_000_000, 100))
                else:
                    f.fake.queue.append((0, {}))
                source = SimpleNamespace(read_bytes=MagicMock(side_effect=AssertionError('old source reached')))
                with patch.object(packet, 'LEGACY_RELAY_PATH', source), self.assertRaises(AssertionError):
                    f.new_relay(legacy=True)
                source.read_bytes.assert_not_called()
                self.assertEqual(f.state, earlier)
                self.assertEqual(list(f.root.iterdir()), [earlier])

    def crash_fixture(self, fault=None):
        import hermes_pristine_fixture as packet
        original = {'update_id': 50, 'message': {'message_id': 100, 'date': 1}}
        observed = {'stage': 'idle', 'count': 0, 'seen_row': False, 'pending': None,
                    'delivery': 'offered', 'calls': [], 'offers': {}, 'timeline': []}
        f = SimpleNamespace(provider_entered=threading.Event(), provider_waiting=threading.Event(),
            provider_release=threading.Event(), confirmation_held=threading.Event(), confirmation_withheld=0,
            gate=SimpleNamespace(lock=threading.Lock(), delivered=[], dropped=0), proc=SimpleNamespace(returncode=None),
            observation_unknowns={})
        f.model = SimpleNamespace(main_requests=lambda: observed['calls'])
        def block():
            f.provider_release.clear()
        def text():
            self.assertTrue(f.confirmation_held.is_set())
            self.assertFalse(f.provider_release.is_set())
            observed.update(stage='processing', count=0 if fault == 'missing-row' else 1,
                            pending={'state': 'offered', 'baseline': 1 if fault == 'wrong-baseline' else 0})
            observed['offers'][900_000_000_000] = {'update_id': 50, 'reoffered': False}
            if fault not in ('late-handed', 'never-handed'):
                observed['offers'][900_000_000_000]['handed_at'] = 1
            if fault in ('late-pending', 'never-pending'):
                observed['offers'][900_000_000_000]['write_pending'] = True
            observed['calls'].append(1)
            observed['timeline'].append('native-processing')
            f.gate.delivered.append((900_000_000_000, 100))
            f.provider_entered.set()
            if fault != 'finished-turn':
                f.provider_waiting.set()
            if fault == 'already-confirmed':
                observed['pending'] = None
            f.confirmation_withheld = 1
            return original
        def count(update):
            self.assertEqual(update, original)
            if observed['count'] > 0:
                observed['seen_row'] = True
            return observed['count']
        unknown_phases = set()
        def observed_count(update):
            phase = ('processing' if observed['stage'] == 'processing' else
                     'barrier' if observed.get('barrier_sent') else 'restart')
            if fault == 'unknown-forever' or (fault == 'unknown-' + phase and phase not in unknown_phases):
                unknown_phases.add(phase)
                f.observation_unknowns['read_unavailable'] = f.observation_unknowns.get('read_unavailable', 0) + 1
                return None
            return count(update)
        def stop():
            self.assertEqual(observed['stage'], 'processing')
            self.assertTrue(observed['seen_row'], 'the actual reader observation must precede the kill')
            self.assertTrue(f.confirmation_held.is_set() and f.provider_waiting.is_set())
            self.assertFalse(f.provider_release.is_set())
            self.assertTrue(all('handed_at' in row for row in observed['offers'].values()))
            self.assertTrue(all(row.get('write_pending', False) is False for row in observed['offers'].values()))
            observed.update(stage='killed')
            observed['timeline'].append('kill')
            f.proc.returncode = -packet.signal.SIGKILL
        def start(*, ready=None):
            self.assertEqual(observed['stage'], 'killed')
            self.assertTrue(f.confirmation_held.is_set(), 'confirmation must remain held through restart')
            self.assertTrue(f.provider_release.is_set())
            self.assertEqual(observed['pending']['state'], 'offered')
            observed.update(stage='restarted')
            observed['timeline'].append('restart')
            if fault == 'new-turn':
                observed['calls'].append(1)
            if fault == 'new-row':
                observed['count'] += 1
            if fault == 'reoffer':
                observed['offers'][900_000_000_001] = {'update_id': 50, 'reoffered': True}
            if fault == 'wire-replay':
                f.gate.delivered.append((900_000_000_000, 100))
            if ready is not None:
                wait(ready)
        def wait(predicate):
            for attempt in range(3):
                if observed['stage'] == 'restarted' and not f.confirmation_held.is_set() and fault != 'no-confirmation':
                    observed.update(pending=None, delivery='confirmed')
                    if observed['timeline'][-1] != 'confirmed':
                        observed['timeline'].append('confirmed')
                if predicate():
                    return
                if fault == 'late-handed' and observed['stage'] == 'processing':
                    observed['offers'][900_000_000_000]['handed_at'] = 1
                    observed['timeline'].append('write-completed')
                if fault == 'late-pending' and observed['stage'] == 'processing':
                    observed['offers'][900_000_000_000].pop('write_pending')
                    observed['timeline'].append('write-completed')
            raise TimeoutError('mocked boundary never reached')
        def command(value):
            self.assertEqual(value, '/status')
            self.assertEqual(observed['stage'], 'restarted')
            self.assertEqual(observed['delivery'], 'confirmed')
            observed['barrier_sent'] = True
            return {'update_id': 51, 'message': {'message_id': 101, 'date': 1}}
        f.block_model, f.text, f.wait, f.count = block, text, wait, count
        f.observed_count = observed_count
        f.pending = lambda _: observed['pending']
        f.served = lambda _: dict(observed['offers'])
        f.rows = lambda _: observed['count']
        f.runtime = lambda: {'busy': observed['stage'] == 'processing'}
        f.ingress = lambda _, persisted=False: {'delivery': {
            'state': 'offered' if persisted and fault == 'unpersisted-confirmation' else observed['delivery']}}
        f.stop, f.start, f.release_model = stop, start, f.provider_release.set
        f.command, f.acknowledged, f.spool_count = command, lambda _: True, lambda: 0
        return f, observed

    def test_kill_requires_a_native_row_and_unfinished_provider_then_confirms_after_restart(self):
        import hermes_pristine_fixture as packet
        f, observed = self.crash_fixture()
        with patch.object(packet, 'lose_then_reoffer', side_effect=AssertionError('transport loss is a separate case')):
            counts = packet.killed(f)
        self.assertEqual(observed['timeline'], ['native-processing', 'kill', 'restart', 'confirmed'])
        self.assertEqual(counts['native_rows_before_kill'], counts['native_rows_after_restart'])
        self.assertEqual(counts['provider_calls_before_kill'], 1)
        self.assertEqual(counts['durable_confirmed'], 1)
        for key in ('additional_native_turns', 'additional_native_uids', 'additional_offers',
                    'additional_wire_offers', 'transport_drops'):
            self.assertEqual(counts[key], 0)
        self.assertEqual(packet.result_row('killed-inflight', counts, 0)['end_state'], 'confirmed')

    def test_crash_case_refuses_missing_boundary_or_any_replay(self):
        import hermes_pristine_fixture as packet
        for fault in ('missing-row', 'wrong-baseline', 'finished-turn', 'already-confirmed',
                      'new-turn', 'new-row', 'reoffer', 'wire-replay', 'no-confirmation', 'unpersisted-confirmation',
                      'never-handed', 'never-pending'):
            with self.subTest(fault=fault):
                f, _ = self.crash_fixture(fault)
                with self.assertRaises((AssertionError, TimeoutError)):
                    packet.killed(f)

    def test_killed_case_retries_unknown_snapshots_at_existing_boundaries(self):
        import hermes_pristine_fixture as packet
        for fault in ('unknown-processing', 'unknown-restart', 'unknown-barrier'):
            with self.subTest(fault=fault):
                f, observed = self.crash_fixture(fault)
                counts = packet.killed(f)
                self.assertEqual(counts['snapshot_unknown_reads'], 1)
                self.assertEqual(counts['observation_unknown_read_unavailable'], 1)
                self.assertEqual(counts['distinct_uids'], 1)
                for key in ('additional_native_turns', 'additional_native_uids', 'additional_offers',
                            'additional_wire_offers'):
                    self.assertEqual(counts[key], 0)
                self.assertEqual(observed['delivery'], 'confirmed')

    def test_killed_case_waits_for_a_completed_handoff_before_killing(self):
        import hermes_pristine_fixture as packet
        for fault in ('late-handed', 'late-pending'):
            with self.subTest(fault=fault):
                f, observed = self.crash_fixture(fault)
                counts = packet.killed(f)
                self.assertEqual(counts['handed_before_kill'], 1)
                self.assertLess(observed['timeline'].index('write-completed'), observed['timeline'].index('kill'))

    def test_killed_case_persistent_unknown_does_not_reach_the_kill_or_claim_confirmation(self):
        import hermes_pristine_fixture as packet
        f, observed = self.crash_fixture('unknown-forever')
        with self.assertRaises(TimeoutError):
            packet.killed(f)
        self.assertNotIn('kill', observed['timeline'])
        self.assertEqual(observed['delivery'], 'offered')
        self.assertIsNotNone(observed['pending'])
        self.assertEqual(len(observed['calls']), 1)

    def test_killed_case_unknown_never_hides_replays_or_a_second_provider_call(self):
        import hermes_pristine_fixture as packet
        for fault in ('wire', 'offer', 'provider'):
            with self.subTest(fault=fault):
                f, observed = self.crash_fixture('unknown-processing')
                original_read = f.observed_count
                def read(update):
                    value = original_read(update)
                    if value is None:
                        if fault == 'wire':
                            f.gate.delivered.append((900_000_000_000, 100))
                        elif fault == 'offer':
                            observed['offers'][900_000_000_000]['reoffered'] = True
                        else:
                            observed['calls'].append(1)
                    return value
                f.observed_count = read
                with self.assertRaises(AssertionError):
                    packet.killed(f)

    def test_ce_confirmation_gate_preserves_real_reads_and_withholds_a_racing_response(self):
        import hermes_pristine_fixture as packet
        f = object.__new__(packet.NativeFixture)
        f.proc, f.pulse = None, MagicMock()
        f.gate = SimpleNamespace(lock=threading.Lock(), delivered=[])
        f.confirmation_held, f.confirmation_withheld = threading.Event(), 0
        f.confirmation_held.set()
        update = {'message': {'message_id': 100, 'date': 1}}
        messages = [{'message_id': 100, 'date': 1}]
        baseline = {'ok': True, 'store': {'state': 'ok', 'counts': {'100': 0}}}
        f.confirm = MagicMock(return_value=baseline)
        self.assertIs(f.relay_confirm(messages), baseline, 'the actual pre-exposure baseline is usable')
        positive = {'ok': True, 'store': {'state': 'ok', 'counts': {'100': 1}}}
        def racing_read(_):
            f.gate.delivered.append((900_000_000_000, 100))
            return positive
        f.confirm.side_effect = racing_read
        held = f.relay_confirm(messages)
        self.assertEqual(held['store']['state'], 'unknown')
        self.assertIn('withheld', held['store']['reason'])
        self.assertNotIn('counts', held['store'], 'a held response never fabricates a native count')
        self.assertEqual(f.confirmation_withheld, 1)
        f.confirm.side_effect, f.confirm.return_value = None, positive
        self.assertEqual(f.count(update), 1, 'direct R3 observations bypass the CE response gate')
        f.confirmation_held.clear()
        self.assertIs(f.relay_confirm(messages), positive)
        f.confirm.return_value = {'ok': True, 'store': {'state': 'unknown'}}
        self.assertEqual(f.relay_confirm(messages)['store']['state'], 'unknown')

    def test_persisted_ingress_observation_reads_the_ce_record_instead_of_memory(self):
        import hermes_pristine_fixture as packet
        f = object.__new__(packet.NativeFixture)
        update = {'update_id': 50}
        with tempfile.TemporaryDirectory() as d:
            f.state = pathlib.Path(d)
            saved = {'delivery': {'state': 'offered'}}
            (f.state / 'ingress.json').write_text(json.dumps({'50': saved}))
            f.control = MagicMock(return_value={'message': {'delivery': {'state': 'confirmed'}}})
            self.assertEqual(f.ingress(update)['delivery']['state'], 'confirmed')
            self.assertEqual(f.ingress(update, persisted=True), saved)
            f.control.assert_called_once()
            (f.state / 'ingress.json').write_text('unreadable')
            with self.assertRaises(ValueError):
                f.ingress(update, persisted=True)

    def test_mandatory_scenario_identities_still_match_the_self_checked_plan(self):
        import ast
        import hermes_pristine_fixture as packet
        tree = ast.parse((ROOT / 'tools/hermes-pristine-acceptance.py').read_text())
        scenarios = next(ast.literal_eval(node.value) for node in tree.body
                         if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'SCENARIOS'
                                                                for t in node.targets))
        packet.self_check(scenarios)
        self.assertEqual(len(scenarios), 21)
        self.assertIs(dict(packet.scenario_plan())[('killed-inflight',)], packet.killed)


class ProcessReleaseTests(unittest.TestCase):
    """2.25.0: without root, the running release read as unknown, and Hermes said so to the owner."""

    def fake(self, d, exe=None, argv=(), started=1000.0, current_mtime=None):
        import os as _os
        root = pathlib.Path(d)
        releases, current = root / 'opt/releases', root / 'opt/current'
        (releases / 'v1').mkdir(parents=True)
        _os.symlink(releases / 'v1', current)
        if current_mtime is not None:
            _os.utime(current, (current_mtime, current_mtime), follow_symlinks=False)
        proc = root / 'proc'
        (proc / '42').mkdir(parents=True)
        if exe:
            _os.symlink(exe, proc / '42/exe')
        (proc / '42/cmdline').write_bytes(b'\0'.join(a.encode() for a in argv) + b'\0')
        ticks = int((started - 500) * _os.sysconf('SC_CLK_TCK'))
        fields = ['S'] + ['0'] * 18 + [str(ticks)] + ['0'] * 10
        (proc / '42/stat').write_text('42 (python (x)) ' + ' '.join(fields) + '\n')
        (proc / 'stat').write_text('cpu 1 2 3\nbtime 500\n')
        return releases, current, proc

    def release(self, **kw):
        with tempfile.TemporaryDirectory() as d:
            releases, current, proc = self.fake(d, **{k: v(pathlib.Path(d)) if callable(v) else v for k, v in kw.items()})
            with patch.object(hp, 'RELEASES', releases), patch.object(hp, 'CURRENT', current):
                found, how = upd.process_release(42, proc)
            return (found.name if found else None), how

    def test_the_executable_then_the_command_line_name_the_release(self):
        self.assertEqual(self.release(exe=lambda r: r / 'opt/releases/v1/venv/bin/python3.11'), ('v1', 'exe'))
        self.assertEqual(self.release(argv=lambda r: [str(r / 'opt/releases/v1/venv/bin/python'), 'hermes']),
                         ('v1', 'cmdline'))

    def test_current_counts_only_when_it_is_older_than_the_process(self):
        argv = lambda r: [str(r / 'opt/current/venv/bin/python'), '-m', 'hermes_cli.main']
        self.assertEqual(self.release(argv=argv, started=1000.0, current_mtime=900.0)[0], 'v1')
        found, how = self.release(argv=argv, started=1000.0, current_mtime=1100.0)
        self.assertIsNone(found)
        self.assertIn('moved after the process started', how)

    def test_an_unreadable_or_foreign_process_names_nothing(self):
        found, how = self.release(argv=['/usr/bin/python3', 'other.py'])
        self.assertIsNone(found)
        self.assertIn('no OM Hermes release', how)
        with tempfile.TemporaryDirectory() as d:
            found, how = upd.process_release(7, pathlib.Path(d))
        self.assertIsNone(found)
        self.assertIn('not readable', how)


class GuideTargetTests(unittest.TestCase):
    def test_a_guided_unit_first_makes_the_mount_point_as_ce_hermes(self):
        # Installation check (4.1.0): a guide-mounted unit before the first seed left ~/.hermes owned by root.
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, '', '')
        with patch.object(upd, 'run', side_effect=run), patch.object(upd.os, 'lstat', side_effect=FileNotFoundError):
            upd.as_hermes(['/usr/bin/true'], props=hp.service_props())
        self.assertEqual(len(calls), 2)
        made = calls[0]
        self.assertIn('/usr/bin/mkdir', made)
        self.assertIn('--uid=ce-hermes', made)
        self.assertFalse([a for a in made if 'BindReadOnlyPaths=-' + str(hp.GUIDE_SOURCE) in a], 'without the mount')
        calls.clear()
        with patch.object(upd, 'run', side_effect=run):
            upd.as_hermes(['/usr/bin/true'])
        self.assertEqual(len(calls), 1, 'a helper unit has no mount and needs no mount point')



class ManagementExclusionTests(unittest.TestCase):
    """#180 review: management() kept its reentrancy in a process-global depth, so a second thread passed straight
    through while the first held hp.LOCK. Exclusion now holds between threads too; reentrancy stays per thread."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        guard = patch.object(hp, 'LOCK', str(pathlib.Path(tmp.name) / 'hermes.lock'))
        guard.start()
        self.addCleanup(guard.stop)

    def test_a_second_thread_waits_until_the_holder_leaves(self):
        entered, release, order = threading.Event(), threading.Event(), []
        def first():
            with upd.management():
                order.append('first in')
                entered.set()
                release.wait(5)
                order.append('first out')
        def second():
            with upd.management():
                order.append('second in')
        a = threading.Thread(target=first)
        a.start()
        self.assertTrue(entered.wait(5))
        b = threading.Thread(target=second)
        b.start()
        b.join(0.5)
        self.assertTrue(b.is_alive(), 'the second thread must wait while the first holds management()')
        self.assertEqual(order, ['first in'])
        release.set()
        a.join(5)
        b.join(5)
        self.assertEqual(order, ['first in', 'first out', 'second in'])
        self.assertEqual(upd._depth(), 0)

    def test_the_holding_thread_reenters_and_releases_once(self):
        with upd.management():
            self.assertEqual(upd._depth(), 1)
            with upd.management():
                self.assertEqual(upd._depth(), 2)
            self.assertEqual(upd._depth(), 1)
        self.assertEqual(upd._depth(), 0)
        with upd.management():  # released for the next holder
            pass

    def test_the_timeout_and_its_error_are_unchanged(self):
        import fcntl
        with patch.object(upd, 'MANAGEMENT_TIMEOUT', 0.3):
            fd = os.open(hp.LOCK, os.O_CREAT | os.O_RDWR, 0o600)  # another process's holder: the file lock alone
            self.addCleanup(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
            start = time.monotonic()
            with self.assertRaisesRegex(ValueError, 'Another operation holds'):
                with upd.management():
                    pass
            self.assertLess(time.monotonic() - start, 3)
            fcntl.flock(fd, fcntl.LOCK_UN)
            entered, release, errors = threading.Event(), threading.Event(), []
            def holder():
                with upd.management():
                    entered.set()
                    release.wait(5)
            def waiter():
                try:
                    with upd.management():
                        pass
                except ValueError as error:
                    errors.append(str(error))
            a = threading.Thread(target=holder)
            a.start()
            self.assertTrue(entered.wait(5))
            b = threading.Thread(target=waiter)
            b.start()
            b.join(5)
            release.set()
            a.join(5)
            self.assertEqual(len(errors), 1)
            self.assertIn('Another operation holds', errors[0])


class ReleaseManagedChangeTests(unittest.TestCase):
    def test_stage_records_only_the_managed_writers_actual_no_change(self):
        import ce_hermes
        import ce_kit
        import ce_release
        for changed in (False, True, None, OSError('unreadable')):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as directory:
                managed = pathlib.Path(directory) / 'managed.yaml'
                managed.write_text('unchanged\n')
                with patch.object(ce_kit, 'INSTALLED', ROOT / 'kit'), \
                        patch.object(upd, 'stage', return_value={'state': 'current', 'pending': False}), \
                        patch.object(upd, 'account', return_value=object()), patch.object(hp, 'MANAGED', managed), \
                        patch.object(hp, 'read_admin_state', return_value=None), \
                        patch.object(ce_hermes, 'ensure_settings', return_value={}), \
                        patch.object(ce_hermes, 'write_managed', **(
                            {'side_effect': changed} if isinstance(changed, Exception) else {'return_value': changed})) as write:
                    result = ce_release.stage_hermes([])
                write.assert_called_once_with({}, None)
                self.assertIs(result['managed_changed'], None if isinstance(changed, Exception) else changed)
                self.assertEqual('managed_error' in result, isinstance(changed, Exception))

    def test_skipped_managed_write_cannot_inherit_a_no_change_report(self):
        import ce_hermes
        import ce_kit
        import ce_release
        with patch.object(ce_kit, 'INSTALLED', ROOT / 'kit'), \
                patch.object(upd, 'stage', return_value={'state': 'current', 'pending': False, 'managed_changed': False}), \
                patch.object(upd, 'account', return_value=None), patch.object(ce_hermes, 'write_managed') as write:
            result = ce_release.stage_hermes([])
        self.assertIsNone(result['managed_changed'])
        write.assert_not_called()


if __name__ == '__main__':
    unittest.main()
