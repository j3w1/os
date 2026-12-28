"""`omctl host admin`, mocked: argument handling, plan versus apply, the owner principal asked
first where it is needed, JSON shapes, the public status view, setup, stop and resume, resolving an
unknown outcome and the boundary probe.

A temporary store stands in for /var/lib/om/admin. The real admission core decides,
with the boot id, policy file, relay and runner replaced; nothing touches this machine, starts
a unit or reaches the network (the runner only records the systemd-run it would have called)."""
import datetime
import errno
import io
import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
from support import ROOT
import om_admin
import om_admin_capabilities as caps
import om_admin_cli as acli
import om_admin_setup
import om_admin_store as st
import om_manage
import om_hermes_paths as hp
from omctl import cli, model, registry
from omctl.model import Refused, Usage
import test_admin as admin_tests

POLICY = {'schema_version': 1, 'owner': {'login': support.c.GITHUB_USER, 'github_id': 4242}}
SETUP = {'release': '4.0.0', 'at': '2026-10-03T12:00:00+00:00', 'by': 'owner-ssh session 7'}
HERMES = {'kind': 'hermes-gateway', 'peer': 'hermes', 'unit': 'om-hermes.service', 'scope': None}
OWNER = {'kind': 'owner', 'peer': 'owner', 'session': '7', 'tty': '/dev/pts/1'}
TELEGRAM = {'kind': 'telegram'}
COMMENT = {'repo': admin_tests.OS_REPO, 'number': 62, 'body': 'x' * 300}
RETIRED = ('approve', 'deny', 'grant', 'revoke', 'mode', 'activate', 'deactivate')


class Fixture(unittest.TestCase):
    """A real store and admission core in a temporary folder, set up and in normal mode."""

    set_up = True

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = pathlib.Path(t.name)
        self.store = st.Store(self.dir / 'admin', self.dir / 'etc/instance')
        (self.dir / 'admin.json').write_text(json.dumps(POLICY))
        self.relayed = []
        self.started = []
        self.made = 0
        self.update_id = 900
        for p in (patch.object(st, 'boot_id', return_value='b' * 32),
                  patch.object(om_admin, 'POLICY', self.dir / 'admin.json'),
                  patch.object(om_admin, 'PACMAN_LOCK', self.dir / 'db.lck'),     # this machine's, never read
                  patch.object(acli, '_store', side_effect=lambda: self.store),
                  patch.object(acli, '_admin', side_effect=self.admin),
                  patch.object(hp, 'GUIDE_SOURCE', ROOT / 'kit/templates/hermes-seed/skills/om-operator'),
                  patch('os.geteuid', return_value=0)):
            p.start()
            self.addCleanup(p.stop)
        self.store.init()
        if self.set_up:
            self.store.update_state(lambda s: s.update(setup=dict(SETUP), mode='normal'))

    def relay(self, req):
        self.relayed.append(req)
        if req['op'] == 'ingress.get':
            self.update_id += 1
            return {'ok': True, 'message': {'update_id': self.update_id, 'message_id': 41, 'date': 1_790_000_000,
                                            'text_sha256': 'a' * 64, 'reply_to': None}}
        return {'ok': True}

    def runner(self, argv, timeout=60, stdin=b''):
        """systemd, recorded: a launch answers as started, a unit query with an invocation id."""
        self.started.append(argv)
        if argv[:2] == ['systemctl', 'show']:
            return 0, 'f' * 32, ''
        return 0, '', ''

    def admin(self):
        self.made += 1
        return om_admin.Admin(store=self.store, registered=['os', 'example.com'], relay=self.relay,
                              runner=self.runner, now_ns=lambda: 10 ** 12)

    def request(self, capability, args, who=None, source=TELEGRAM):
        """Root's CLI record fixture, keeping real source checks and named actions.

        Use the established installed-root actor, not a forged native caller.
        Explicit OM Hermes refusals still pass HERMES.
        """
        who = admin_tests.AdminCase.integration(self) if who is None else who
        req = {'v': 3, 'capability': capability, 'args': args, **({'source': source} if source else {})}
        if caps.get(capability).cls != 'O':
            # Each call acts on the owner's next message (the relay answers a new update each time):
            # a new action, so it takes its own name.
            req['client_ref'] = 'cli-test-' + str(self.update_id + 1)
        return om_admin.Admin(store=self.store, registered=['os', 'example.com'], relay=self.relay,
                              runner=self.runner, now_ns=lambda: 10 ** 12).request(req, who)['op']['id']

    def unknown(self, ident):
        self.store.update(ident, lambda o: o.update(state='unknown', verdict='the executor unit is gone'))

    def run_cli(self, *argv):
        out = io.StringIO()
        with patch('sys.stdout', out):
            rc = acli.main(list(argv))
        return rc, out.getvalue()

    def snapshot(self):
        return {str(p.relative_to(self.dir)): p.read_bytes() for p in sorted(self.dir.rglob('*'))
                if p.is_file() and not p.name.endswith('.lock')}


class RequestSourceTests(Fixture):
    def test_root_record_fixture_keeps_the_verified_telegram_owner_source(self):
        ident = self.request('github.issue.comment', COMMENT)
        operation = self.store.read(ident)
        self.assertEqual(operation['initiator']['kind'], 'admission')
        self.assertEqual(operation['source'], {'kind': 'telegram', 'update_id': self.update_id,
            'message_id': 41, 'date': 1_790_000_000, 'text_sha256': 'a' * 64, 'reply_to': None})
        self.assertEqual(operation['client_ref'], 'cli-test-' + str(self.update_id))
        self.assertEqual(operation['state'], 'running')

    def test_invalid_owner_source_never_creates_a_cli_record_or_starts_a_unit(self):
        before = self.snapshot()
        for message, code in (({'forwarded': True}, 'source_forwarded'),
                              ({'via_bot': True}, 'source_forwarded'),
                              ({'explanation_only': True}, 'source'), (None, 'source')):
            with self.subTest(message=message), patch.object(self, 'relay', return_value={'ok': True, 'message': message}):
                with self.assertRaises(om_admin.Refusal) as caught:
                    self.request('github.issue.comment', COMMENT)
                self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.started, [])

    def test_hermes_operation_requests_stay_refused_before_any_record_or_effect(self):
        before = self.snapshot()
        for capability, args in (('github.issue.comment', COMMENT), ('github.identity', {})):
            with self.subTest(capability=capability):
                with self.assertRaises(om_admin.Refusal) as caught:
                    self.request(capability, args, who=HERMES)
                self.assertEqual(caught.exception.code, 'concierge_only')
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.started, [])


class ArgumentTests(Fixture):
    def test_each_action_takes_exactly_its_arguments(self):
        op = 'op-0123456789ab'
        for argv, text in ((['show'], 'needs OP'), (['resolve'], 'needs OP'),
                           (['status', op], 'takes no'), (['stop', op], 'takes no target'),
                           (['resume', op, 'apply'], 'takes no target'), (['setup', '--json'], '--json'),
                           (['stop', '--json'], '--json'), (['status', '--all'], '--all belongs to ops'),
                           (['status', '--evidence', '/tmp'], '--evidence'), (['resolve', '42', 'failed'], 'operation id'),
                           (['show', 'op-XYZ'], 'operation id'), (['resolve', op], 'the outcome you found'),
                           (['resolve', op, 'maybe'], 'succeeded or failed'), (['show', op, 'extra'], 'no second argument'),
                           (['status', 'apply'], 'apply is not valid'), (['probe', 'apply'], 'apply is not valid'),
                           (['capabilities', 'apply'], 'apply is not valid')):
            with self.subTest(argv), self.assertRaises(ValueError) as e:
                self.run_cli(*argv)
            self.assertIn(text, str(e.exception))
            self.assertNotIsInstance(e.exception, Refused)

    def test_root_records_and_every_change_need_sudo_and_arguments_are_checked_first(self):
        with patch('os.geteuid', return_value=1000), \
                patch.object(om_admin, 'owner_principal', side_effect=AssertionError('principal asked without root')), \
                patch.object(om_admin_setup, 'run', side_effect=AssertionError('setup ran without root')), \
                patch.object(acli, '_store', side_effect=AssertionError('root records read without sudo')), \
                patch.object(acli, '_admin', side_effect=AssertionError('administrator built without sudo')), \
                patch('om_admin_probe.probe', side_effect=AssertionError('boundary probe ran without root')):
            for argv in (['ops'], ['show', 'op-0123456789ab'], ['setup'], ['setup', 'apply'], ['stop'], ['stop', 'apply'],
                         ['resume'], ['resume', 'apply'], ['resolve', 'op-0123456789ab', 'failed', 'apply'],
                         ['reconcile'], ['probe'], ['monitor']):
                with self.subTest(argv):
                    with self.assertRaises(Refused) as e:
                        self.run_cli(*argv)
                    self.assertIn('sudo omctl host admin', str(e.exception))
            with self.assertRaises(ValueError) as e:
                self.run_cli('resolve', 'op-0123456789ab', 'maybe')
            self.assertNotIsInstance(e.exception, Refused)
        self.assertEqual(self.made, 0)


class StatusTests(Fixture):
    def test_public_status_shows_unreadable_operation_count_and_fails_closed(self):
        self.store.path_of('op-000000000001').write_text('{')
        self.store.publish()
        with patch('os.geteuid', return_value=1000):
            rc, out = self.run_cli('status', '--json')
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(out)['operations']['unreadable'], 1)
            rc, text = self.run_cli('status')
        self.assertEqual(rc, 1)
        self.assertIn('unreadable 1', text)

    def test_without_sudo_only_the_public_file_is_read(self):
        never = lambda *a, **k: self.fail('a status without sudo read root\'s records')
        with patch('os.geteuid', return_value=1000), patch.object(st.Store, 'state', never), \
                patch.object(st.Store, 'list', never), patch.object(st.Store, 'read', never):
            rc, out = self.run_cli('status', '--json')
            m = json.loads(out)
            self.assertEqual((rc, m['source'], m['ready'], m['setup_at'], m['mode'], m['epoch']),
                             (0, 'public', True, SETUP['at'], 'normal', 1))
            self.assertNotIn('unknown', m)
            self.assertNotIn('pending', m)
            rc, text = self.run_cli('status')
            self.assertIn('public view', text)
            self.assertIn('Set up               yes', text)
            self.assertIn('sudo omctl host admin status', text)

    def test_an_unpublished_or_unreadable_public_status_is_said_so(self):
        with patch('os.geteuid', return_value=1000):
            (self.store.pub / 'status.json').unlink()
            rc, out = self.run_cli('status', '--json')
            self.assertEqual((rc, json.loads(out)['published']), (0, False))
            rc, text = self.run_cli('status')
            self.assertIn('nothing published yet', text)
            with patch.object(acli, 'open', side_effect=PermissionError('denied'), create=True):
                rc, text = self.run_cli('status')
        self.assertEqual(rc, 1)
        self.assertIn('NOT_TESTED', text)

    def test_with_sudo_setup_mode_and_the_unknown_outcomes_are_shown_and_nothing_waits_for_approval(self):
        running = self.request('github.issue.comment', COMMENT)
        unsure = self.request('github.issue.comment', dict(COMMENT, repo=f'{support.c.GITHUB_USER}/example.com'))
        self.unknown(unsure)
        rc, out = self.run_cli('status', '--json')
        m = json.loads(out)
        self.assertEqual((rc, m['source'], m['initialised'], m['foreign'], m['ready'], m['mode'], m['epoch']),
                         (1, 'store', True, False, True, 'normal', 1))
        self.assertEqual(m['setup'], SETUP)
        self.assertEqual(m['operations'], {'running': 1, 'unknown': 1})
        self.assertEqual([r['id'] for r in m['unknown']], [unsure])
        self.assertEqual(m['unknown'][0]['source'], 'telegram')
        self.assertFalse({'pending', 'activated', 'approvals'} & set(m))
        rc, text = self.run_cli('status')
        self.assertEqual(rc, 1)
        self.assertIn('Outcome unknown (1)', text)
        self.assertIn('sudo omctl host admin resolve OP succeeded|failed apply', text)
        self.assertIn(unsure, text)
        self.assertNotIn(running, text)
        self.assertNotIn('approve', text.lower())

    def test_a_sound_store_without_unknown_outcomes_exits_zero(self):
        self.request('github.issue.comment', COMMENT)
        rc, text = self.run_cli('status')
        self.assertEqual(rc, 0)
        self.assertIn('Store                ok', text)
        self.assertNotIn('Outcome unknown', text)

    def test_a_restored_store_warns(self):
        (self.dir / 'etc/instance').write_text('0' * 32 + '\n')
        rc, text = self.run_cli('status')
        self.assertEqual(rc, 1)
        self.assertIn('RESTORED OR COPIED', text)

    def test_before_setup_status_says_so_and_names_the_owners_step(self):
        self.store.update_state(lambda s: s.update(setup=None))
        rc, out = self.run_cli('status', '--json')
        m = json.loads(out)
        self.assertEqual((rc, m['ready'], m['setup']), (0, False, None))
        rc, text = self.run_cli('status')
        self.assertEqual(rc, 0)
        self.assertIn('Set up               no', text)
        self.assertIn('sudo omctl host admin setup apply', text)
        self.assertIn('not_set_up', text)
        with patch('os.geteuid', return_value=1000):
            rc, out = self.run_cli('status', '--json')
        self.assertEqual(json.loads(out)['ready'], False)

    def test_a_stopped_administrator_names_the_way_back(self):
        self.store.set_mode('stopped', by='telegram-owner', reason='/os_stop')
        rc, text = self.run_cli('status')
        self.assertIn('Mode                 stopped (epoch 2)', text)
        self.assertIn("sudo omctl host admin resume apply from the owner's SSH session", text)
        self.assertNotIn('/om_resume', text)
        m = json.loads(self.run_cli('status', '--json')[1])
        self.assertEqual([(h['from'], h['to'], h['by']) for h in m['history']], [('normal', 'stopped', 'telegram-owner')])


class CapabilityTests(Fixture):
    def test_json_is_the_table_and_a_note_that_it_is_no_limit(self):
        with patch('os.geteuid', return_value=1000):
            rc, out = self.run_cli('capabilities', '--json')
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(set(data), {'capabilities', 'note', 'contract'})
        self.assertEqual(data['capabilities'], caps.table())
        self.assertIn('owner.exec', data['note'])
        self.assertFalse({'approval'} & {k for row in data['capabilities'] for k in row})

    def test_text_has_one_line_per_row_under_its_family(self):
        self.assertFalse({cap.family for cap in caps.CAPABILITIES} - set(acli.FAMILIES), 'a family has no name')
        rc, text = self.run_cli('capabilities')
        for name in {acli.FAMILIES[cap.family] for cap in caps.CAPABILITIES}:
            self.assertIn('\n' + name + '\n', text)
        for cap in caps.CAPABILITIES:
            line = next(l for l in text.splitlines() if l.split()[:1] == [cap.id])
            self.assertIn(cap.cls + ' ' + caps.CLASS_NAMES[cap.cls], line)
            self.assertIn(cap.status, line)
            self.assertTrue(line.endswith('built' if cap.implemented else
                                          'planned ' + cap.planned if cap.planned else 'not yet'), line)
        self.assertEqual('planned ' in text, any(cap.planned for cap in caps.CAPABILITIES))
        self.assertIn('Nothing waits for approval', text)
        self.assertIn('owner.exec runs what it does not describe', ' '.join(text.split()))


class OperationTests(Fixture):
    def test_open_by_default_all_with_the_flag_newest_first_and_results_ignored(self):
        first = self.request('github.issue.comment', COMMENT)
        self.store.update(first, lambda o: o.update(state='failed', verdict='GitHub refused it'))
        second = self.request('github.issue.comment', dict(COMMENT, number=63))
        (self.store.ops / (second + '.result.1.json')).write_text('{"ok": true}')
        rows = json.loads(self.run_cli('ops', '--json')[1])['operations']
        self.assertEqual([r['id'] for r in rows], [second])
        rows = json.loads(self.run_cli('ops', '--all', '--json')[1])['operations']
        self.assertEqual({r['id'] for r in rows}, {first, second})
        self.assertEqual([r['created_at'] for r in rows], sorted((r['created_at'] for r in rows), reverse=True))
        self.assertEqual(set(rows[0]), {'id', 'capability', 'class', 'state', 'verdict', 'created_at', 'updated_at',
                                        'initiator', 'source', 'notice'})
        self.assertEqual({(r['initiator'], r['source']) for r in rows}, {('admission', 'telegram')})
        text = self.run_cli('ops')[1]
        self.assertIn(second, text)
        self.assertNotIn(first, text)
        self.assertIn('GitHub refused it', self.run_cli('ops', '--all')[1])

    def test_show_cuts_long_values_and_names_the_source(self):
        ident = self.request('github.issue.comment', COMMENT)
        rc, out = self.run_cli('show', ident, '--json')
        rec = json.loads(out)['operation']
        self.assertEqual(rec['args']['body'], 'x' * 200 + '… (300 characters)')
        self.assertEqual(rec['plan']['args']['body'], 'x' * 200 + '… (300 characters)')
        self.assertEqual((rec['source']['kind'], rec['source']['update_id']), ('telegram', 901))
        self.assertNotIn('x' * 201, out)
        rc, text = self.run_cli('show', ident)
        self.assertNotIn('x' * 201, text)
        self.assertIn('Comment on an issue or pull request.', text)
        self.assertIn('"kind": "telegram"', text)
        self.assertIn('Notice       -', text)
        self.assertEqual(acli.redact({'nonce_sha256': 'f' * 64})['nonce_sha256'], 'f' * 8 + '…')
        with self.assertRaises(ValueError):
            self.run_cli('show', 'op-' + 'f' * 12)

    def test_show_strips_terminal_control_characters_from_a_record(self):
        ident = self.request('github.issue.comment', dict(COMMENT, body='fine'))
        self.store.update(ident, lambda o: o.update(verdict='ok\x1b[2J‮hidden'))
        rc, text = self.run_cli('show', ident)
        self.assertNotIn('\x1b', text)
        self.assertNotIn('‮', text)
        self.assertIn('ok[2Jhidden', text)


class SetupTests(Fixture):
    set_up = False

    def test_a_plan_asks_no_principal_and_hands_the_plan_to_setup(self):
        with patch.object(om_admin, 'owner_principal', side_effect=AssertionError('no principal for a plan')), \
                patch.object(om_admin_setup, 'run', return_value=0) as run:
            self.assertEqual(self.run_cli('setup')[0], 0)
        run.assert_called_once()
        self.assertIs(run.call_args.args[0], False)

    def test_apply_asks_the_principal_first_and_names_the_session(self):
        calls = []
        with patch.object(om_admin, 'owner_principal', side_effect=lambda: calls.append('principal') or OWNER), \
                patch.object(om_admin_setup, 'run', side_effect=lambda *a, **k: calls.append(('run', a, k)) or 0), \
                patch.object(om_manage, 'confirm', side_effect=AssertionError('setup asked a phrase')):
            self.assertEqual(self.run_cli('setup', 'apply')[0], 0)
        self.assertEqual(calls, ['principal', ('run', (True,), {'by': 'owner-ssh session 7'})])

    def test_a_refused_principal_sets_nothing_up(self):
        before = self.snapshot()
        for error in (om_admin.Refusal('principal', 'This comes from the owner\'s active SSH session.'), OSError('no /proc')):
            with self.subTest(error=error), patch.object(om_admin, 'owner_principal', side_effect=error), \
                    patch.object(om_admin_setup, 'run', side_effect=AssertionError('setup ran after a refusal')), \
                    self.assertRaises(Refused):
                self.run_cli('setup', 'apply')
        self.assertEqual(self.snapshot(), before)

    def test_setup_is_needed_before_any_request(self):
        with self.assertRaises(om_admin.Refusal) as e:
            self.request('github.issue.comment', COMMENT)
        self.assertEqual(e.exception.code, 'not_set_up')
        self.store.update_state(lambda s: s.update(setup=dict(SETUP)))
        (self.dir / 'admin.json').write_text(json.dumps({'schema_version': 1}))
        with self.assertRaises(om_admin.Refusal) as e:          # setup recorded, but no owner bound
            self.request('github.issue.comment', COMMENT)
        self.assertEqual(e.exception.code, 'not_set_up')
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.started, [])


class StopTests(Fixture):
    def test_any_root_stops_with_no_phrase_and_no_ssh(self):
        # The escape hatch: root at the VM console stops administration with SSH, Hermes and the relay down.
        running = self.request('github.issue.comment', COMMENT)
        waiting = self.request('github.issue.comment', dict(COMMENT, number=63))      # same repo lock: it waits
        self.assertEqual(self.store.read(waiting)['state'], 'planned')
        self.assertEqual(self.store.read(waiting)['waiting_on'], [running])
        launched = len(self.started)
        with patch.object(om_admin, 'owner_principal', side_effect=om_admin.Refusal('principal', 'console')) as who, \
                patch.object(om_manage, 'confirm', side_effect=AssertionError('stopping asked a phrase')):
            rc, text = self.run_cli('stop', 'apply')
        self.assertEqual(rc, 0)
        who.assert_not_called()
        state = self.store.state()
        self.assertEqual((state['mode'], state['epoch']), ('stopped', 2))
        self.assertEqual(state['history'][-1]['by'], 'root')
        self.assertEqual(self.store.read(waiting)['state'], 'interrupted')
        self.assertEqual(self.store.read(running)['state'], 'cancel-requested')
        self.assertEqual(len(self.started), launched, 'stopping started something')
        self.assertIn("From the owner's SSH session, run sudo omctl host admin resume apply", text)
        self.assertNotIn('/om_resume', text)
        with self.assertRaises(om_admin.Refusal) as e:
            self.request('github.issue.comment', dict(COMMENT, number=64))
        self.assertEqual(e.exception.code, 'stopped')

    def test_the_stop_names_a_command_a_package_transaction_keeps_running(self):
        op = self.store.create({'capability': 'owner.exec', 'class': 'D', 'args': {}, 'state': 'requested',
                                'steps': [{'n': 1, 'unit': 'om-admin-0123456789ab.service', 'state': 'running'}]})
        for s in ('planned', 'starting', 'running'):
            self.store.update(op['id'], lambda o, s=s: o.update(state=s))
        (self.dir / 'db.lck').write_text('')
        rc, text = self.run_cli('stop', 'apply')
        self.assertEqual(rc, 0)
        self.assertIn('Left running: ' + op['id'], text)

    def test_stop_apply_stops_the_unit_before_reading_unavailable_control_state(self):
        unit = 'om-admin-0123456789ab.service'
        self.store.create({'capability': 'owner.exec', 'state': 'running',
                           'steps': [{'n': 1, 'unit': unit, 'state': 'running'}]})
        state = self.store.state_path.read_bytes()
        def fail_state_read():
            self.assertIn(['systemctl', 'stop', '--no-block', unit], self.started)
            raise st._control_io(self.store.state_path, OSError(errno.EIO, 'test read fault'))

        with patch.object(self.store, '_read_state_bytes', side_effect=fail_state_read):
            with self.assertRaisesRegex(Refused, 'unreadable'):
                self.run_cli('stop', 'apply')
        self.assertEqual(self.store.state_path.read_bytes(), state)

    def test_a_plan_changes_nothing_and_a_second_stop_is_a_no_op(self):
        self.request('github.issue.comment', COMMENT)
        before = self.snapshot()
        rc, text = self.run_cli('stop')
        self.assertEqual(rc, 0)
        self.assertIn('ask 1 running one(s) to stop', text)
        self.assertIn('To stop: sudo omctl host admin stop apply', text)
        self.assertEqual(self.snapshot(), before)
        self.run_cli('stop', 'apply')
        before = self.snapshot()
        rc, text = self.run_cli('stop', 'apply')
        self.assertIn('Already stopped (epoch 2)', text)
        self.assertEqual(self.snapshot(), before)


class ResumeTests(Fixture):
    def setUp(self):
        super().setUp()
        self.store.set_mode('stopped', by='telegram-owner', reason='/os_stop')

    def test_resume_needs_the_principal_and_no_phrase(self):
        with patch.object(om_admin, 'owner_principal', return_value=OWNER), \
                patch.object(om_manage, 'confirm', side_effect=AssertionError('resuming asked a phrase')):
            rc, text = self.run_cli('resume', 'apply')
        self.assertEqual(rc, 0)
        state = self.store.state()
        self.assertEqual((state['mode'], state['epoch']), ('normal', 3))
        self.assertEqual(state['history'][-1]['by'], 'owner-ssh session 7')
        self.assertIn('Resumed (epoch 3)', text)

    def test_a_refused_principal_keeps_it_stopped(self):
        before = self.snapshot()
        for error in (om_admin.Refusal('principal', 'This comes from the owner\'s active SSH session.'), OSError('no /proc')):
            with self.subTest(error=error), patch.object(om_admin, 'owner_principal', side_effect=error), \
                    self.assertRaises(Refused):
                self.run_cli('resume', 'apply')
        self.assertEqual(self.store.state()['mode'], 'stopped')
        self.assertEqual(self.snapshot(), before)

    def test_a_plan_and_a_running_administrator_change_nothing(self):
        before = self.snapshot()
        with patch.object(om_admin, 'owner_principal', side_effect=AssertionError('no principal for a plan')):
            rc, text = self.run_cli('resume')
        self.assertIn('To resume: sudo omctl host admin resume apply', text)
        self.assertEqual(self.snapshot(), before)
        with patch.object(om_admin, 'owner_principal', return_value=OWNER):
            self.run_cli('resume', 'apply')
        before = self.snapshot()
        with patch.object(om_admin, 'owner_principal', side_effect=AssertionError('asked while running')):
            rc, text = self.run_cli('resume', 'apply')
        self.assertIn('Already running', text)
        self.assertEqual(self.snapshot(), before)


class ResolveTests(Fixture):
    def test_resolve_settles_only_an_unknown_outcome_with_the_principal_and_no_phrase(self):
        ident = self.request('github.issue.comment', COMMENT)
        launched = len(self.started)
        with patch.object(om_admin, 'owner_principal', return_value=OWNER):
            rc, text = self.run_cli('resolve', ident, 'failed', 'apply')       # running: nothing to resolve
        self.assertEqual(rc, 3)
        self.assertIn('settlement_state_not_unknown', text)
        self.unknown(ident)
        made = self.made
        with patch.object(om_admin, 'owner_principal', side_effect=om_admin.Refusal('principal', 'no')), \
                self.assertRaises(Refused):
            self.run_cli('resolve', ident, 'failed', 'apply')
        self.assertEqual(self.made, made, 'the administrator was built before the principal was known')
        self.assertEqual(self.store.read(ident)['state'], 'unknown')
        with patch.object(om_admin, 'owner_principal', return_value=OWNER), \
                patch.object(om_manage, 'confirm', side_effect=AssertionError('resolving asked a phrase')):
            rc, text = self.run_cli('resolve', ident, 'failed', 'apply')
        self.assertEqual(rc, 0)
        op = self.store.read(ident)
        self.assertEqual(op['state'], 'failed')
        self.assertEqual((op['resolved']['by'], op['resolved']['session']), ('owner', '7'))
        self.assertEqual(len(self.started), launched, 'resolving ran something')
        self.assertIn(ident + ' failed', text)

    def test_a_plan_asks_no_principal_and_changes_nothing(self):
        ident = self.request('github.issue.comment', COMMENT)
        self.unknown(ident)
        before = self.snapshot()
        with patch.object(om_admin, 'owner_principal', side_effect=AssertionError('no principal for a plan')):
            rc, text = self.run_cli('resolve', ident, 'succeeded')
        self.assertEqual(rc, 0)
        self.assertIn('Check the native state first', text)
        self.assertIn('next command: sudo omctl host admin resolve ' + ident + ' succeeded apply', text)
        self.assertEqual(self.snapshot(), before)

    def test_resolving_frees_the_lock_for_the_operation_waiting_on_it(self):
        ident = self.request('github.issue.comment', COMMENT)
        self.unknown(ident)
        waiting = self.request('github.issue.comment', dict(COMMENT, number=63))
        self.assertEqual(self.store.read(waiting)['waiting_on'], [ident])
        with patch.object(om_admin, 'owner_principal', return_value=OWNER):
            self.run_cli('resolve', ident, 'succeeded', 'apply')
        self.assertEqual(self.store.read(ident)['state'], 'succeeded')
        self.assertEqual(self.store.read(waiting)['state'], 'running')


class ReconcileTests(Fixture):
    def test_the_plan_lists_open_operations_and_only_apply_reconciles(self):
        ident = self.request('github.issue.comment', COMMENT)
        with patch.object(om_admin.Admin, 'reconcile', return_value=[]) as rec:
            rc, text = self.run_cli('reconcile')
            self.assertIn(ident, text)
            self.assertIn('start admitted waiting operations whose blockers are clear', text)
            self.assertIn('No running, unknown or settled operation is repeated.', text)
            self.assertNotIn('Nothing is started or retried.', text)
            rec.assert_not_called()
            self.assertEqual(self.run_cli('reconcile', 'apply')[0], 0)
            rec.assert_called_once_with()

    def test_apply_reports_how_many_unreadable_records_were_skipped(self):
        with self.store.path_of('op-111111111111').open('wb') as oversized:
            oversized.truncate(4 * 1024 * 1024 + 1)
        self.store.path_of('op-222222222222').write_text('[]')
        rc, text = self.run_cli('reconcile', 'apply')
        self.assertEqual(rc, 0)
        self.assertIn('Unreadable operation records skipped: 2', text)


class ProbeTests(Fixture):
    RESULT = {'schema': 'ce-admin-probe/v1', 'boot_id': 'b' * 32, 'unit': 'om-govx-probe-1.service',
              'executor': 'sha256:' + 'e' * 64,
              'checks': [{'check': 'target-dynamic-uid', 'level': 'PASS', 'detail': 'uid 61234'},
                         {'check': 'hermes-cannot-read-environ', 'level': 'PASS', 'detail': 'EACCES'}],
              'verdict': 'PASS'}

    def probe(self, **change):
        import om_admin_probe
        return patch.object(om_admin_probe, 'probe', return_value=dict(self.RESULT, **change))

    def test_one_line_per_check_and_only_pass_exits_zero(self):
        with self.probe():
            rc, text = self.run_cli('probe')
        self.assertEqual(rc, 0)
        self.assertRegex(text, r'\n  PASS +target-dynamic-uid  uid 61234\n')
        self.assertIn('Verdict: PASS', text)
        for verdict in ('PARTIAL', 'FAIL'):
            with self.subTest(verdict), self.probe(verdict=verdict):
                self.assertEqual(self.run_cli('probe')[0], 1)
        with self.probe():
            rc, out = self.run_cli('probe', '--json')
        self.assertEqual(json.loads(out), dict(self.RESULT, contract=caps.contract()))

    def test_evidence_is_a_new_file_in_an_existing_folder(self):
        folder = self.dir / 'evidence'
        with self.probe() as probe, self.assertRaises(ValueError):
            self.run_cli('probe', '--evidence', str(folder))
        probe.assert_not_called()
        folder.mkdir()
        fixed = datetime.datetime(2026, 10, 3, 12, 0, 0, tzinfo=datetime.timezone.utc)
        with self.probe(), patch.object(acli, 'datetime') as clock:
            clock.timezone = datetime.timezone
            clock.datetime.now.return_value = fixed
            rc, text = self.run_cli('probe', '--evidence', str(folder))
            written = folder / 'admin-probe-20261003T120000Z.json'
            self.assertEqual(json.loads(written.read_text()), self.RESULT)
            self.assertIn(str(written), text)
            with self.assertRaises(ValueError) as e:
                self.run_cli('probe', '--evidence', str(folder))
        self.assertIn('nothing was overwritten', str(e.exception))
        self.assertEqual(json.loads(written.read_text()), self.RESULT)


class ContractTests(Fixture):
    def setUp(self):
        super().setUp()
        import om_admin_probe
        import om_monitor
        for p in (patch.object(om_admin_probe, 'probe', return_value=dict(ProbeTests.RESULT)),
                  patch.object(om_monitor, 'ROOT', self.dir / 'monitor'),
                  patch.object(om_monitor.st, 'Store', return_value=self.store)):
            p.start()
            self.addCleanup(p.stop)
        self.ident = self.request('github.issue.comment', COMMENT)

    def arguments(self, action):
        return [action] + ([self.ident] if action == 'show' else [])

    def test_every_json_action_carries_the_release_and_guide_from_this_tree(self):
        guide = hp.GUIDE_SOURCE / 'SKILL.md'
        for action in acli.JSON:
            with self.subTest(action=action):
                rc, out = self.run_cli(*self.arguments(action), '--json')
                self.assertEqual(rc, 0)
                current = json.loads(out)['contract']
                self.assertEqual(set(current), {'release', 'guide', 'catalog'})
                self.assertEqual(current['release'], (ROOT / 'VERSION').read_text().strip())
                self.assertEqual(current['guide'], guide.read_text().rstrip('\n').splitlines()[-1])
                self.assertRegex(current['catalog'], r'^[0-9a-f]{12}$')

    def test_every_text_action_ends_with_the_release_and_guide_line(self):
        current = caps.contract()
        last = 'OS ' + current['release'] + ' · ' + current['guide']
        for action in acli.JSON:
            with self.subTest(action=action):
                rc, text = self.run_cli(*self.arguments(action))
                self.assertEqual(rc, 0)
                self.assertEqual(text.splitlines()[-1], last)
                self.assertEqual(text.splitlines().count(last), 1)

    def test_monitor_keeps_its_output_order_exit_code_and_json_keys(self):
        import om_monitor

        def monitor(argv):
            print(json.dumps({'view': None, 'incidents': []}) if '--json' in argv else 'First line\nLast line')
            return 7

        with patch.object(om_monitor, 'main', side_effect=monitor) as run:
            rc, out = self.run_cli('monitor', '--json')
            run.assert_called_once_with(['status', '--json'])
            self.assertEqual(rc, 7)
            self.assertEqual(json.loads(out), {'view': None, 'incidents': [], 'contract': caps.contract()})
        with patch.object(om_monitor, 'main', side_effect=monitor) as run:
            rc, text = self.run_cli('monitor')
            run.assert_called_once_with(['status'])
            self.assertEqual(rc, 7)
            self.assertEqual(text.splitlines()[:-1], ['First line', 'Last line'])

    def test_monitor_json_preserves_a_failure_code_without_a_readable_stdout_result(self):
        import om_monitor
        for output in ('', 'not JSON', '{unfinished'):
            with self.subTest(output=output):
                def monitor(argv):
                    print(output, end='')
                    return 3
                with patch.object(om_monitor, 'main', side_effect=monitor):
                    rc, out = self.run_cli('monitor', '--json')
                self.assertEqual((rc, out), (3, ''))

    def test_a_successful_monitor_with_unreadable_stdout_still_exposes_its_invalid_result(self):
        import om_monitor
        with patch.object(om_monitor, 'main', return_value=0), self.assertRaises(json.JSONDecodeError):
            self.run_cli('monitor', '--json')

    def test_nonzero_status_and_probe_results_still_carry_contract(self):
        import om_admin_probe
        self.unknown(self.ident)
        for action in ('status', 'probe'):
            for as_json in (False, True):
                with self.subTest(action=action, as_json=as_json), \
                        patch.object(om_admin_probe, 'probe', return_value=dict(ProbeTests.RESULT, verdict='FAIL')):
                    rc, out = self.run_cli(action, *(['--json'] if as_json else []))
                self.assertEqual(rc, 1)
                if as_json:
                    self.assertEqual(json.loads(out)['contract'], caps.contract())
                else:
                    self.assertEqual(out.splitlines()[-1], acli.contract_line(caps.contract()))

    def test_every_action_reads_changed_release_and_guide_in_one_process(self):
        root = self.dir / 'release'
        root.mkdir()
        version, guide = root / 'VERSION', root / 'SKILL.md'
        with patch.object(model, '__file__', str(root / 'kit/lib/omctl/model.py')), \
                patch.object(hp, 'GUIDE_SOURCE', root):
            for action in acli.JSON:
                for as_json in (False, True):
                    with self.subTest(action=action, as_json=as_json):
                        results = []
                        for release, guide_version in (('4.3.41', '4.3.39'), ('4.3.42', '4.3.42')):
                            version.write_text(release + '\n')
                            guide.write_text('---\nversion: ' + guide_version + '\n---\n')
                            _, out = self.run_cli(*self.arguments(action), *(['--json'] if as_json else []))
                            if as_json:
                                current = json.loads(out)['contract']
                                results.append((current['release'], current['guide']))
                            else:
                                results.append(out.splitlines()[-1])
                        if as_json:
                            self.assertEqual(results, [('4.3.41', 'CE guide for omctl 4.3.39'),
                                                       ('4.3.42', 'CE guide for omctl 4.3.42')])
                        else:
                            self.assertEqual(results, ['OS 4.3.41 · CE guide for omctl 4.3.39',
                                                       'OS 4.3.42 · CE guide for omctl 4.3.42'])


class RegistryTests(unittest.TestCase):
    spec = registry.by_path(('host', 'admin'))

    def test_the_public_parser_accepts_resolve_outcome_before_the_apply_word(self):
        for outcome in ('succeeded', 'failed'):
            for apply in ([], ['apply']):
                words = ['resolve', 'op-0123456789ab', outcome, *apply]
                with self.subTest(words), patch.object(cli, 'detect_role', return_value=registry.DEV), \
                        patch.object(cli, 'dispatch', return_value=0) as dispatch, \
                        patch('sys.stdout', new_callable=io.StringIO), \
                        patch('sys.stderr', new_callable=io.StringIO) as err:
                    self.assertEqual(cli.run(['host', 'admin', *words]), 0, err.getvalue())
                    self.assertEqual(dispatch.call_args.args[1], words)

    def test_the_command_delegates_here_with_every_action(self):
        self.assertEqual(self.spec.delegate.target, 'om_admin_cli')
        self.assertEqual((self.spec.root, self.spec.json, self.spec.apply), (None, True, True))
        action = next(a for a in self.spec.args if a.label == 'ACTION')
        self.assertEqual(action.choices, acli.ACTIONS)
        self.assertEqual(set(registry.ACTION_HELP[self.spec.path]), set(acli.ACTIONS))
        for name, (mutates, supports_json, _, _) in registry.ACTION_HELP[self.spec.path].items():
            with self.subTest(name):
                self.assertEqual(mutates, name not in acli.READ)
                self.assertEqual(supports_json, name in acli.JSON)
        warning = ' '.join(self.spec.warning.split())
        self.assertIn('not a sandbox', warning)
        self.assertIn('sudo omctl host admin stop apply', warning)

    def test_a_plan_reaches_the_module_and_apply_is_one_trailing_word(self):
        inv = model.Invocation(role=registry.DEV)
        for rest, forwarded in ((['resolve', 'op-0123456789ab', 'failed'], ['resolve', 'op-0123456789ab', 'failed']),
                                (['resolve', 'op-0123456789ab', 'failed', 'apply'],
                                 ['resolve', 'op-0123456789ab', 'failed', 'apply']),
                                (['stop', 'apply'], ['stop', 'apply']), (['setup'], ['setup']),
                                (['probe', '--evidence', '/x'], ['probe', '--evidence', '/x'])):
            with self.subTest(rest), patch.object(cli, 'dispatch', return_value=0) as dispatch, \
                    patch('sys.stdout', new_callable=io.StringIO):
                self.assertEqual(cli.public_dispatch(self.spec, rest, inv), 0)
            self.assertEqual(dispatch.call_args.args[1], forwarded)
        for rest in (['status', 'apply'], ['ops', '--evidence', '/x'], ['probe', 'apply'], ['status', '--all']):
            with self.subTest(rest), self.assertRaises(Usage):
                cli.public_dispatch(self.spec, rest, inv)
        self.assertEqual(registry.positional_words(['probe', '--evidence', 'apply']), ['probe'])

    def test_the_help_and_the_module_ask_no_typed_phrase(self):
        source = (ROOT / 'kit/lib/om_admin_cli.py').read_text()
        notes = ' '.join(registry.ACTION_NOTES[self.spec.path].values())
        self.assertNotIn('om_manage', source)
        for phrase in ('APPROVE-', 'GRANT-', 'DENY', 'REVOKE-GRANT', 'ADMIN-NORMAL', 'RESOLVE-', 'ACTIVATE-ADMIN',
                       'DEACTIVATE-ADMIN'):
            with self.subTest(phrase):
                self.assertNotIn(phrase, notes)
                self.assertNotIn("'" + phrase, source)


class GuideTests(unittest.TestCase):
    def test_the_generated_table_is_current_and_names_every_row(self):
        text = (ROOT / 'docs/run/ADMIN.md').read_text()
        for cap in caps.CAPABILITIES:
            self.assertIn('`' + cap.id + '`', text)

    def test_the_guide_names_every_action_and_the_owners_controls(self):
        text = ' '.join((ROOT / 'docs/run/ADMIN.md').read_text().replace('\n> ', ' ').split())
        for action in acli.ACTIONS:
            self.assertIn('host admin ' + action, text)
        for words in ('owner.exec', 'not_set_up', 'synthetic values only'):
            self.assertIn(words, text)
        self.assertIn('(../agents/ROLES.md#stop-pause-and-resume)', text)
        self.assertNotIn('/om_resume', text, 'the removed Telegram command is not an active operation control')
        contract = ' '.join((ROOT / 'docs/agents/ROLES.md').read_text().split())
        self.assertEqual(contract.count('## Stop, pause and resume'), 1, 'control meaning has one contract home')
        for words in ('## Stop, pause and resume', '/os_stop', '`/om_resume` is removed',
                      'sudo omctl host admin stop apply', 'sudo omctl host admin resume apply', 'owner-SSH'):
            self.assertIn(words, contract)

    def test_the_gate_checks_the_table(self):
        checks = (ROOT / 'tests/run.sh').read_text().split('\nSTATIC_CHECKS=(\n', 1)[1].split('\n)\n', 1)[0]
        self.assertIn("  'render-capabilities.py --check'", checks.splitlines())

    def test_the_hermes_controls_table_is_current_and_names_every_preference(self):
        import om_hermes_paths as hp
        text = (ROOT / 'docs/agents/HERMES.md').read_text()
        for key in hp.PREFERENCES:
            self.assertIn('`' + key + '`', text)
        self.assertEqual({kind for _, kind, _ in hp.CONTROLS}, {'boundary', 'safeguard', 'not in this build'})


class PhraseTests(unittest.TestCase):
    """The administrator has no typed phrases left; REPLACE alone may never be pre-answered."""

    def test_authorize_refuses_replace_only(self):
        self.assertEqual(om_manage.NEVER_AUTO, {'REPLACE'})
        with self.assertRaises(ValueError):
            om_manage.authorize('REPLACE')
        for phrase in ('APPROVE-1a2b3c4d', 'GRANT-1a2b3c4d', 'RESOLVE-1a2b3c4d', 'DENY', 'REVOKE-GRANT', 'ADMIN-NORMAL',
                       'ACTIVATE-ADMIN', 'DEACTIVATE-ADMIN'):
            with self.subTest(phrase):
                self.assertFalse(om_manage.never_auto(phrase))
        self.assertFalse({p for p in om_manage.AUTO if om_manage.never_auto(p)})

    def test_a_planted_replace_is_still_asked_for(self):
        with patch.object(om_manage, 'AUTO', {'REPLACE'}), patch('sys.stdin.isatty', return_value=False), \
                patch('builtins.print'):
            with self.assertRaises(ValueError):
                om_manage.confirm('Replace?', 'REPLACE')

    def test_the_removed_actions_are_rejected_by_the_parser(self):
        for action in RETIRED:
            self.assertNotIn(action, acli.ACTIONS)
            with self.subTest(action), patch('sys.stderr', new_callable=io.StringIO) as err, \
                    patch('os.geteuid', return_value=0), self.assertRaises(SystemExit) as e:
                acli.main([action, 'op-0123456789ab', 'apply'])
            self.assertEqual(e.exception.code, 2)
            self.assertIn('invalid choice', err.getvalue())
        with patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit):
            acli.main(['setup', '--gate-review', '/nonexistent'])
        action = next(a for a in registry.by_path(('host', 'admin')).args if a.label == 'ACTION')
        self.assertFalse(set(RETIRED) & set(action.choices))


class AdminOwnerScratchAndProbeHomeTests(unittest.TestCase):
    """os#2: om_admin_fam_owner._scratch_prefixes and om_admin_probe embed validated configured HOME/OWNER."""

    def test_scratch_allows_only_configured_home_cache_and_rejects_invalid_home(self):
        import om_admin_fam_owner as fam_owner
        import om_core

        # The active deployment allows its own cache.
        self.assertIn(f'{support.c.HOME}/.cache/', fam_owner._scratch_prefixes())
        self.assertFalse(fam_owner._recursive_delete_outside_scratch(f'rm -rf {support.c.HOME}/.cache/build'))

        # Non-default configured home: configured .cache is scratch; another account's .cache and home root are not.
        with patch.object(om_core, 'HOME', pathlib.Path('/home/alex')):
            self.assertFalse(fam_owner._recursive_delete_outside_scratch('rm -rf /home/alex/.cache/build'))
            self.assertTrue(fam_owner._recursive_delete_outside_scratch('rm -rf /home/j3w1/.cache/build'))
            self.assertTrue(fam_owner._recursive_delete_outside_scratch('rm -rf /home/alex/dev'))
            self.assertTrue(fam_owner._recursive_delete_outside_scratch('rm -rf /home/alex'))

        # Empty, relative, or invalid home refuses fail-closed instead of widening scratch prefixes.
        for bad_home in ('', None, 'home/alex', 'relative', '/root', '/home/alex/../other'):
            with self.subTest(bad_home=bad_home):
                with self.assertRaisesRegex(ValueError, r'^home: '):
                    fam_owner._scratch_prefixes(bad_home)
                with patch.object(om_core, 'HOME', bad_home):
                    with self.assertRaisesRegex(ValueError, r'^home: '):
                        fam_owner._scratch_prefixes()
                    with self.assertRaisesRegex(ValueError, r'^home: '):
                        fam_owner._recursive_delete_outside_scratch('rm -rf /tmp/x')

    def test_probe_target_script_embeds_configured_home_from_outside_and_keeps_om_hermes(self):
        import os
        import om_admin_probe as probe_mod
        import om_core

        with tempfile.TemporaryDirectory() as tmp:
            existing_home = pathlib.Path(tmp) / 'alex'
            existing_home.mkdir()
            missing_home = pathlib.Path(tmp) / 'missing-alex'

            script_existing = probe_mod.target_script(existing_home)
            self.assertIn(f"not os.path.exists({str(existing_home)!r}) and not os.path.exists('/home/om-hermes')",
                          script_existing)
            self.assertNotIn('expanduser', script_existing)
            self.assertNotIn("os.environ.get('HOME'", script_existing)
            self.assertNotIn("os.environ['HOME']", script_existing)
            self.assertNotIn("'/home/j3w1'", script_existing)

            # Evaluate the embedded home_hidden expression directly: existing home -> False, missing home -> True.
            line_existing = next(l for l in script_existing.splitlines() if "out['home_hidden'] =" in l)
            ns = {'os': os, 'out': {}}
            exec(line_existing, ns)
            self.assertFalse(ns['out']['home_hidden'])

            script_missing = probe_mod.target_script(missing_home)
            line_missing = next(l for l in script_missing.splitlines() if "out['home_hidden'] =" in l)
            with patch.object(os.path, 'exists', side_effect=lambda p: False):
                ns2 = {'os': os, 'out': {}}
                exec(line_missing, ns2)
            self.assertTrue(ns2['out']['home_hidden'])

        for bad_home in ('', None, 'relative/home', '/root'):
            with self.subTest(bad_home=bad_home), self.assertRaisesRegex(ValueError, r'^home: '):
                probe_mod.target_script(bad_home)

        # Default target_script() matches /home/j3w1.
        with patch.object(om_core, 'HOME', pathlib.Path('/home/j3w1')):
            self.assertIn("not os.path.exists('/home/j3w1') and not os.path.exists('/home/om-hermes')",
                          probe_mod.target_script())

    def test_om_admin_fam_owner_isolated_mode_entrypoint_imports_cleanly(self):
        import subprocess
        import sys

        script = str(ROOT / 'kit/lib/om_admin_fam_owner.py')
        with tempfile.TemporaryDirectory() as tmp:
            log = pathlib.Path(tmp) / 'raw.log'
            log.write_text('hello isolated world\n', encoding='utf-8')
            res = subprocess.run(
                [sys.executable, '-I', script, 'redact-output', str(log), '1024'],
                capture_output=True, text=True, check=False, timeout=15,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            header, _, body = res.stdout.partition('\n')
            self.assertEqual(json.loads(header), {'omitted_bytes': 0})
            self.assertEqual(body, 'hello isolated world\n')

        usage = subprocess.run(
            [sys.executable, '-I', script, 'settle'],
            capture_output=True, text=True, check=False, timeout=15,
        )
        self.assertEqual(usage.returncode, 2, usage.stderr)
        self.assertIn('usage: om_admin_fam_owner.py settle OP N', usage.stderr)


if __name__ == '__main__':
    unittest.main()
