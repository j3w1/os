"""Setup's bring-up of the CE administrator (om_admin_activate), with every effect faked: the order of
the phases, the token's move to the relay's custody, setup recorded in the store, monitoring turned on,
rollback in reverse on any failure, resuming an interrupted bring-up, taking it down, and rotating
the bot token afterwards. Nothing is typed by the owner beyond `host admin setup apply`."""
import support  # noqa: F401
import hashlib
import os
import pathlib
import tempfile
import unittest
from unittest.mock import Mock, patch

import om_admin as adm
import om_admin_activate as act
import om_admin_capabilities as caps
import om_admin_store as st
import om_hermes_paths as hp
import test_admin as admin_tests

BOT = '123456789:' + 'B' * 35
NEW_BOT = '123456789:' + 'N' * 35
OTHER_BOT = '987654321:' + 'O' * 35
RELEASE = {'version': '4.0.0', 'source_commit': 'c' * 40}


class HermesModeLockTests(unittest.TestCase):
    def test_activation_and_deactivation_render_inside_hermes_management(self):
        import om_hermes
        import om_hermes_update as update
        import om_install
        import om_manage

        with tempfile.TemporaryDirectory() as tmp:
            state = pathlib.Path(tmp) / 'admin.json'
            unit = '/etc/systemd/system/' + hp.UNIT
            for mode in ({'mode': 'fixture'}, None):
                def locked(*_args, **_kwargs):
                    self.assertGreater(update._depth(), 0)
                with (self.subTest(mode=mode), patch.object(hp, 'LOCK', str(state.with_suffix('.lock'))),
                      patch.object(hp, 'ADMIN_STATE', state), patch.object(hp, 'validate_admin_state'),
                      patch.object(hp, 'service_props', return_value=[]),
                      patch.object(update, 'as_hermes', return_value=(0, '', '')),
                      patch.object(om_install, 'hermes_documents', return_value={unit: 'unit'}),
                      patch.object(om_manage, 'managed_write', side_effect=locked),
                      patch.object(om_hermes, 'ensure_settings', return_value={}),
                      patch.object(om_hermes, 'write_managed', side_effect=locked),
                      patch.object(om_hermes, 'prepare_protection'), patch.object(act.c, 'run')):
                    act.HermesSide().set_mode(mode)
                    self.assertEqual(state.exists(), mode is not None)


class FakeHermes:
    def __init__(self):
        self.calls, self.mode, self.token = [], None, BOT

    def settings(self):
        return {'telegram_enabled': True, 'telegram_user_id': '5550001'}

    def installed(self):
        return True

    def chats(self):
        return []

    def gateway_state(self):
        return 'active'

    def stop_gateway(self):
        self.calls.append('stop')

    def start_gateway(self, reason):
        self.calls.append('start:' + reason + ':' + ('relay' if self.mode else 'direct'))

    def store_token(self, token):
        self.calls.append('token:' + ('client' if token.split(':')[1] not in (BOT.split(':')[1],) else 'bot'))
        self.token = token
        hp.TELEGRAM_ENV.write_text('TELEGRAM_BOT_TOKEN=' + token + '\n')
        os.chmod(hp.TELEGRAM_ENV, 0o600)

    def set_mode(self, admin):
        self.calls.append('mode:' + ('relay' if admin else 'none'))
        self.mode = admin


class Case(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        root = pathlib.Path(t.name)
        os.chmod(root, 0o700)
        self.store = st.Store(root / 'admin', root / 'anchor/instance')
        self.store.init()
        keys = root / 'keys'
        keys.mkdir(mode=0o700)
        units = root / 'units'
        units.mkdir()
        for unit in (act.RELAY_UNIT, *act.SOCKETS, act.RECONCILE, hp.ENV_PATH_UNIT):
            (units / unit).write_text('[Unit]\n')
        for p in (patch.object(act, 'TELEGRAM_DIR', root / 'telegram'), patch.object(act, 'BOT_TOKEN', root / 'telegram/bot-token'),
                  patch.object(act, 'CLIENT_TOKEN', root / 'telegram/client-token'),
                  patch.object(act, 'EXPOSED', root / 'telegram/exposed-sha256'),
                  patch.object(act, '_installed_release', return_value=dict(RELEASE)),
                  patch.object(adm.c, 'config', return_value={'repos': ['os']}),
                  patch.object(hp, 'TELEGRAM_ENV', keys / 'telegram.env'), patch.object(adm, 'POLICY', root / 'admin.json')):
            p.start()
            self.addCleanup(p.stop)
        hp.TELEGRAM_ENV.write_text('TELEGRAM_BOT_TOKEN=' + BOT + '\n')
        os.chmod(hp.TELEGRAM_ENV, 0o600)
        self.hermes = FakeHermes()
        self.units = []
        self.status = {'ok': True, 'upstream': 'ok', 'token': 'ok', 'identity': 'ok', 'custody': 'relay-only-previously-exposed'}
        self.verdict = 'PASS'
        self.notices = []
        self.act = act.Activation(self.store, systemctl=lambda *a: self.units.append(list(a)), hermes=self.hermes,
                                  relay_status=lambda: dict(self.status), probe=lambda: {'verdict': self.verdict, 'checks': []},
                                  gateway_env=self.gateway_env, notice=self.notices.append, sleep=lambda s: None,
                                  unit_dir=units, is_root=lambda: True)

    def gateway_env(self):
        return hashlib.sha256(self.hermes.token.encode()).hexdigest()

    def op(self, state, capability='github.issue.comment'):
        """An operation admitted under the current epoch, left in `state`."""
        op = self.store.create({'capability': capability, 'class': caps.get(capability).cls, 'args': {}, 'plan': {},
                                'state': 'requested', 'steps': [], 'epoch': self.store.state()['epoch']})
        for s in {'planned': ['planned'], 'running': ['planned', 'starting', 'running']}[state]:
            self.store.update(op['id'], lambda o, s=s: o.update(state=s))
        return op['id']


class ActivateTests(Case):
    def test_the_bring_up_runs_every_phase_in_order_and_moves_the_token(self):
        epoch = self.store.state()['epoch']
        out = self.act.activate(by='owner-ssh')
        self.assertTrue(out['set_up'])
        self.assertEqual(self.hermes.calls, ['stop', 'token:client', 'mode:relay', 'start:admin-activate:relay'])
        self.assertEqual(self.units, [['enable', '--now', act.RELAY_UNIT], ['enable', '--now', *act.SOCKETS],
                                      ['enable', act.RECONCILE], ['enable', '--now', act.MONITOR_TIMER]])
        self.assertEqual(act.read_private(act.BOT_TOKEN).strip(), BOT)
        client = act.read_private(act.CLIENT_TOKEN).strip()
        self.assertRegex(client, r'^123456789:[A-Za-z0-9_-]{43}$')
        self.assertNotEqual(client, BOT)
        self.assertEqual(self.hermes.token, client)              # Hermes holds the client token only
        self.assertIn(act.sha256(BOT), act.exposed_digests())    # the moved token counts as exposed
        state = self.store.state()
        self.assertEqual((state['mode'], state['epoch']), ('normal', epoch + 1))
        self.assertEqual(state['setup']['by'], 'owner-ssh')
        self.assertEqual(state['setup']['release'], RELEASE)
        self.assertEqual(out['setup'], state['setup'])
        self.assertNotIn('activation', state)
        self.assertNotIn('gate_review', state['setup'])
        self.assertEqual(state['history'][-2]['field'], 'setup')
        j = self.act.journal()
        self.assertEqual(j['state'], 'done')
        self.assertEqual(set(j['phases']), set(act.PHASES))
        self.assertNotIn('gate_review', j)
        self.assertNotIn(BOT, (self.store.root / act.JOURNAL).read_text())
        self.assertNotIn(client, (self.store.root / act.JOURNAL).read_text())
        for path in (act.BOT_TOKEN, act.CLIENT_TOKEN, act.EXPOSED):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_setup_turns_monitoring_on_and_tells_the_owner_how_to_stop_it_all(self):
        self.act.activate(by='owner-ssh')
        self.assertEqual((self.store.state().get('monitoring') or {}).get('state'), 'active')
        self.assertIn('setup ', self.store.state()['monitoring']['by'])
        (notice,) = self.notices
        for words in ('/os_stop', 'From your SSH session, run sudo omctl host admin resume apply'):
            self.assertIn(words, notice)
        for retired in ('approval', 'rotate', 'ACTIVATE', '/om_resume'):
            self.assertNotIn(retired, notice)

    def test_the_store_records_setup_and_the_administrator_is_then_ready(self):
        import json
        self.assertFalse(json.loads((self.store.root / 'pub/status.json').read_text())['ready'])
        adm.POLICY.write_text(json.dumps({'owner': {'login': adm.c.GITHUB_USER, 'github_id': 4242}}))
        admin = adm.Admin(self.store, registered=['os'], relay=lambda r: {'ok': True})
        self.assertFalse(admin.ready())
        self.act.activate(by='owner-ssh')
        self.assertTrue(admin.ready())
        self.assertTrue(json.loads((self.store.root / 'pub/status.json').read_text())['ready'])

    def test_a_token_rotated_at_setup_reaches_the_relay_alone_and_unexposed(self):
        # #62 review A-1: the token Hermes could read is dead before the relay polls.
        out = self.act.activate(by='owner-ssh', new_token=NEW_BOT)
        self.assertTrue(out['set_up'])
        self.assertEqual(act.read_private(act.BOT_TOKEN).strip(), NEW_BOT)
        self.assertIn(act.sha256(BOT), act.exposed_digests())
        self.assertNotIn(act.sha256(NEW_BOT), act.exposed_digests())
        self.assertNotEqual(self.hermes.token, NEW_BOT)
        self.assertTrue(self.act.journal()['rotated_at_activation'])
        self.assertNotIn(NEW_BOT, ''.join(self.notices))

    def test_a_rotation_at_setup_refuses_another_bot_or_the_old_token(self):
        for token, words in ((OTHER_BOT, 'another bot'), (BOT, 'revoke it')):
            with self.subTest(words), self.assertRaises(act.ActivationError) as e:
                self.act.activate(by='owner-ssh', new_token=token)
            self.assertIn(words, str(e.exception))
            self.assertIsNone(self.store.state()['setup'])
            self.assertFalse(act.BOT_TOKEN.exists())

    def test_a_second_bring_up_changes_nothing(self):
        self.act.activate(by='owner-ssh')
        calls, units, state = list(self.hermes.calls), list(self.units), self.store.state()
        again = self.act.activate(by='owner-ssh')
        self.assertTrue(again['already'])
        self.assertEqual(again['setup'], state['setup'])
        self.assertEqual((self.hermes.calls, self.units), (calls, units))
        self.assertEqual(self.store.state()['epoch'], state['epoch'])

    def test_missing_prerequisites_are_named_and_nothing_runs(self):
        self.act.hermes.chats = lambda: ['om-hermes-chat-1.service']
        self.act.hermes.settings = lambda: {'telegram_enabled': False}
        with self.assertRaises(act.ActivationError) as e:
            self.act.activate(by='owner-ssh')
        self.assertIn('Setup needs', str(e.exception))
        self.assertIn('no open Hermes chat', str(e.exception))
        self.assertIn('telegram_enabled', str(e.exception))
        self.assertEqual((self.hermes.calls, self.units), ([], []))
        self.assertIsNone(self.act.journal())
        self.assertIsNone(self.store.state()['setup'])

    def test_no_gate_review_or_policy_item_is_a_prerequisite_any_more(self):
        # The owner binding and the policy are setup's own items (om_admin_setup), written before the
        # bring-up runs; there is nothing for the owner to type or file here.
        self.assertFalse(adm.POLICY.exists())
        self.assertEqual(self.act.missing(), [])
        text = ' '.join(self.act.missing.__doc__.split())
        self.assertNotIn('gate', text)
        self.act.is_root = lambda: False
        self.assertEqual([m.split(':')[0] for m in self.act.missing()], ['root'])
        import inspect
        self.assertNotIn('gate_review', inspect.signature(act.Activation.activate).parameters)

    def test_a_foreign_store_or_a_missing_unit_is_named(self):
        (self.act.unit_dir / act.RECONCILE).unlink()
        self.store.anchor.write_text('somebody-else\n')
        missing = ' '.join(self.act.missing())
        self.assertIn('restored or copied', missing)
        self.assertIn(act.RECONCILE, missing)

    def test_a_failure_rolls_back_in_reverse_and_names_the_phase(self):
        self.verdict = 'FAIL'
        with self.assertRaises(act.ActivationError) as e:
            self.act.activate(by='owner-ssh')
        self.assertIn('boundary-probe', str(e.exception))
        self.assertEqual(self.hermes.calls, ['stop', 'token:client', 'mode:relay', 'start:admin-activate:relay',
                                             'stop', 'mode:none', 'token:bot', 'start:admin-rollback:direct'])
        self.assertEqual(self.units[-3:], [['disable', '--now', *act.SOCKETS], ['disable', act.RECONCILE],
                                           ['disable', '--now', act.RELAY_UNIT]])
        self.assertEqual(self.hermes.token, BOT)
        self.assertFalse(act.BOT_TOKEN.exists() or act.CLIENT_TOKEN.exists())
        self.assertIn(act.sha256(BOT), act.exposed_digests())    # history is kept
        self.assertIsNone(self.store.state()['setup'])
        j = self.act.journal()
        self.assertEqual(j['state'], 'rolled-back')
        self.assertEqual(j['phases']['boundary-probe']['state'], 'failed')

    def test_a_failure_after_the_record_takes_setup_back_and_stops_what_was_admitted_since(self):
        import om_monitor
        admitted = {}

        def monitoring_fails(store, by):
            # Work admitted in the moment setup was recorded: it must not outlive the rollback.
            admitted['planned'], admitted['running'] = self.op('planned'), self.op('running')
            raise RuntimeError('synthetic monitor failure')
        with patch.object(om_monitor, 'enable', side_effect=monitoring_fails):
            with self.assertRaises(act.ActivationError) as e:
                self.act.activate(by='owner-ssh')
        self.assertIn('monitoring', str(e.exception))
        state = self.store.state()
        self.assertEqual((state['setup'], state['mode']), (None, 'stopped'))
        self.assertEqual(self.act.journal()['phases']['record']['state'], 'undone')
        self.assertEqual(self.store.read(admitted['planned'])['state'], 'interrupted')
        self.assertEqual(self.store.read(admitted['running'])['state'], 'cancel-requested')

    def test_a_partial_boundary_probe_cannot_set_up(self):
        self.verdict = 'PARTIAL'
        with self.assertRaises(act.ActivationError):
            self.act.activate(by='owner-ssh')
        self.assertIsNone(self.store.state()['setup'])
        self.assertEqual(self.act.journal()['phases']['boundary-probe']['state'], 'failed')
        self.assertEqual(self.act.journal()['state'], 'rolled-back')

    def test_a_rejected_token_or_another_bot_stops_at_the_relay(self):
        for status, words in (({'token': 'rejected'}, 'rejected'), ({'identity': 'mismatch'}, 'trust change'),
                              ({'identity': 'unknown'}, 'did not confirm')):
            with self.subTest(status):
                self.status.update(status)
                with self.assertRaises(act.ActivationError) as e:
                    self.act.activate(by='owner-ssh')
                self.assertIn(words, str(e.exception))
                self.assertIsNone(self.store.state()['setup'])
                self.assertEqual(self.hermes.token, BOT)
                self.status = {'ok': True, 'upstream': 'ok', 'token': 'ok', 'identity': 'ok'}

    def test_a_gateway_that_still_holds_the_bot_token_fails_the_bring_up(self):
        self.act.gateway_env = lambda: act.sha256(BOT)
        with self.assertRaises(act.ActivationError) as e:
            self.act.activate(by='owner-ssh')
        self.assertIn('client token alone', str(e.exception))
        self.assertIsNone(self.store.state()['setup'])

    def test_an_interrupted_bring_up_resumes_idempotently(self):
        original = self.act._do_executor_sockets
        self.act._do_executor_sockets = lambda j: (_ for _ in ()).throw(KeyboardInterrupt())
        with self.assertRaises(act.ActivationError):
            self.act.activate(by='owner-ssh')
        self.act._do_executor_sockets = original
        self.assertTrue(self.act.activate(by='owner-ssh')['set_up'])
        self.assertEqual(act.read_private(act.BOT_TOKEN).strip(), BOT)
        self.assertEqual(self.store.state()['mode'], 'normal')


class DeactivateTests(Case):
    def test_taking_it_down_reverses_everything_and_stops_admitted_work(self):
        self.act.activate(by='owner-ssh')
        epoch = self.store.state()['epoch']
        planned, running = self.op('planned'), self.op('running')
        self.hermes.calls.clear()
        self.units.clear()
        out = self.act.deactivate(by='owner-ssh')
        self.assertTrue(out['deactivated'])
        self.assertEqual(self.hermes.calls, ['stop', 'mode:none', 'token:bot', 'start:admin-rollback:direct'])
        self.assertEqual(self.units[0], ['disable', '--now', act.MONITOR_TIMER])
        self.assertEqual(self.hermes.token, BOT)
        state = self.store.state()
        self.assertNotEqual((state.get('monitoring') or {}).get('state'), 'active')
        self.assertEqual((state['setup'], state['mode']), (None, 'stopped'))
        self.assertGreater(state['epoch'], epoch)
        # Nothing admitted before takes another step: waiting work ends, running work stops at its safe point.
        self.assertEqual(self.store.read(planned)['state'], 'interrupted')
        self.assertEqual(self.store.read(running)['state'], 'cancel-requested')
        self.assertTrue(self.act.deactivate(by='owner-ssh')['already'])

    def test_after_taking_it_down_no_request_is_admitted(self):
        import json
        self.act.activate(by='owner-ssh')
        adm.POLICY.write_text(json.dumps({'owner': {'login': adm.c.GITHUB_USER, 'github_id': 4242}}))
        self.act.deactivate(by='owner-ssh')
        admin = adm.Admin(self.store, registered=['os'], relay=lambda r: {'ok': True},
                          runner=lambda *a, **k: self.fail('nothing starts'))
        with self.assertRaises(adm.Refusal) as e:
            admin.request({'v': 3, 'capability': 'github.identity', 'args': {}},
                          admin_tests.AdminCase.integration(self))
        self.assertEqual(e.exception.code, 'not_set_up')
        self.assertEqual(self.store.list(), [])

    def test_hermes_operations_are_refused_both_before_and_after_deactivation(self):
        import json
        self.act.activate(by='owner-ssh')
        adm.POLICY.write_text(json.dumps({'owner': {'login': adm.c.GITHUB_USER, 'github_id': 4242}}))
        admin = adm.Admin(self.store, registered=['os'], relay=lambda r: self.fail('no source lookup'),
                          runner=lambda *a, **k: self.fail('nothing starts'))
        for state in ('ready', 'deactivated'):
            with self.subTest(state=state):
                if state == 'deactivated':
                    self.act.deactivate(by='owner-ssh')
                before = self.store.state()
                with self.assertRaises(adm.Refusal) as caught:
                    admin.request({'v': 3, 'capability': 'github.identity', 'args': {}},
                                  admin_tests.AdminCase.hermes(self))
                self.assertEqual(caught.exception.code, 'concierge_only')
                self.assertEqual(self.store.state(), before)
                self.assertEqual(self.store.list(), [])


class RotationTests(Case):
    def setUp(self):
        super().setUp()
        self.act.activate(by='owner-ssh')
        self.restarts = []

    def rotate(self, token, custody='relay-only-unexposed'):
        return act.rotate(token, systemctl=lambda *a: self.restarts.append(a), sleep=lambda s: None,
                          relay_status=lambda: {'ok': True, 'identity': 'ok', 'token': 'ok', 'custody': custody})

    def test_the_new_token_goes_to_the_relay_alone(self):
        client = self.hermes.token
        self.assertEqual(self.rotate(NEW_BOT)['custody'], 'relay-only-unexposed')
        self.assertEqual(act.read_private(act.BOT_TOKEN).strip(), NEW_BOT)
        self.assertEqual(self.hermes.token, client)
        self.assertNotIn(act.sha256(NEW_BOT), act.exposed_digests())
        self.assertEqual(self.restarts, [('restart', act.RELAY_UNIT)])

    def test_another_bot_the_same_or_an_exposed_token_is_refused(self):
        for token, words in ((OTHER_BOT, 'another bot'), (BOT, 'already holds')):
            with self.subTest(words), self.assertRaises(act.ActivationError) as e:
                self.rotate(token)
            self.assertIn(words, str(e.exception))
        act.mark_exposed(NEW_BOT)
        with self.assertRaises(act.ActivationError):
            self.rotate(NEW_BOT)
        self.assertEqual(self.restarts, [])

    def test_a_relay_that_never_reports_unexposed_custody_is_a_failure(self):
        with self.assertRaises(act.ActivationError):
            self.rotate(NEW_BOT, custody='relay-only-previously-exposed')


class PhaseTests(unittest.TestCase):
    def test_every_phase_is_described_in_order_and_has_its_step(self):
        doc = act.__doc__
        positions = [doc.index(str(n) + '. ' + phase) for n, phase in enumerate(act.PHASES, 1)]
        self.assertEqual(positions, sorted(positions))
        for phase in act.PHASES:
            self.assertTrue(callable(getattr(act.Activation, '_do_' + phase.replace('-', '_'))), phase)
        self.assertEqual(act.PHASES[-2:], ('record', 'monitoring'))       # setup is recorded only after the probe

    def test_setup_is_the_bring_ups_one_entry_point(self):
        import om_admin_cli
        import om_admin_setup
        self.assertNotIn('activate', om_admin_cli.ACTIONS)
        self.assertNotIn('deactivate', om_admin_cli.ACTIONS)
        self.assertIn('setup', om_admin_cli.ACTIONS)
        activation = Mock()
        activation.activate.return_value = {'set_up': True}
        with patch.object(act, 'Activation', return_value=activation), patch.object(om_admin_setup, 'store'):
            self.assertEqual(om_admin_setup.bring_up('owner-ssh session 7'), {'set_up': True})
        activation.activate.assert_called_once_with(by='owner-ssh session 7')
        activation.activate.side_effect = act.ActivationError('Setup stopped at relay-start: synthetic.')
        with patch.object(act, 'Activation', return_value=activation), patch.object(om_admin_setup, 'store'):
            with self.assertRaisesRegex(ValueError, 'relay-start'):
                om_admin_setup.bring_up('owner-ssh')


class TelegramCommandTests(unittest.TestCase):
    def test_in_relay_mode_storing_a_token_is_the_rotation_and_never_touches_hermes(self):
        import om_hermes
        with patch.object(hp, 'read_admin_state', return_value=act.relay_mode_state()), \
                patch('getpass.getpass', return_value=NEW_BOT), \
                patch.object(act, 'rotate', return_value={'custody': 'relay-only-unexposed'}) as rotate, \
                patch.object(om_hermes, 'store_token', side_effect=AssertionError('Hermes got the bot token')), \
                patch.object(om_hermes, 'echo'):
            self.assertEqual(om_hermes.telegram(True), 0)
            rotate.assert_called_once_with(NEW_BOT)
            rotate.reset_mock()
            self.assertEqual(om_hermes.telegram(False), 0)
            rotate.assert_not_called()


if __name__ == '__main__':
    unittest.main()
