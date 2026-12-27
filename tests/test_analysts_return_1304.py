"""#1304: an Analyst comes back by itself, on its own Run, and mail that waited reaches it. Mocked: no live Orca."""
import json
import pathlib
import shlex
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'kit/lib'), str(ROOT / 'tests')]

import support  # noqa: E402,F401  (the suite's guard comes before any kit module)
import ce_admin_fam_pod as pod  # noqa: E402
import ce_coordinator_launch as coord  # noqa: E402
import ce_roles_thin as roles  # noqa: E402
import ce_seat_report as report  # noqa: E402
import test_seat_report as before  # noqa: E402
from test_seat_report import ANALYST_ROOT, RT1, RT2  # noqa: E402
from test_seats_return_1304 import asleep  # noqa: E402

OTHER_BOOT = '0' * 8 + RT1[8:]


class AnalystDesk(unittest.TestCase):
    """The real recovery with a fake Orca. A `terminal create` runs the real launcher step that consumes the attempt."""

    def setUp(self):
        base = before.AnalystFence1167Tests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        self.base, self.desk, self.rec, self.session = base, base.desk, base.rec, base.session
        self.attempt = base.path.parent / coord._ANALYST_RECOVERY_ATTEMPT
        self.process, self.mail, self.argv = dict(pid=9876, start_ticks='6789'), [], []
        self.desk.before.update({
            ('terminal', 'create'): self.create,
            ('terminal', 'wait'): lambda _: self.desk.reply(wait={'satisfied': False}),
            ('terminal', 'close'): self.close,
            # Orca's own rule outside the folder of the tab that holds the Run (read live on Dec 25).
            ('orchestration', 'check'): lambda words: (self.desk.reply(messages=list(self.mail)) if '--terminal' in words
                                                       else self.desk.refuse('no_active_sender_terminal')),
            ('orchestration', 'send'): lambda _: self.desk.reply(message={'id': 'msg_1'}),
        })
        self.census = self.enterContext(patch.object(coord, '_prove_coordinator_session_absent', return_value=True))
        for context in (patch.object(coord, '_check_cross_workspace_repo_task_claims'),
                        patch.object(coord, 'analyst_pane_matches', return_value=True),
                        patch.object(coord, '_LocalOrcaAdapter', return_value=self.desk),
                        patch.object(roles, '_reopened_provider', return_value=(self.process, self.argv)),
                        patch('ce_orca_restart._current_claude_session', return_value=self.session)):
            self.enterContext(context)

    def close(self, words):
        del self.desk.panes[words[words.index('--terminal') + 1]]
        return self.desk.reply(close={})

    def create(self, words):
        pane = self.desk.pane('term_new', ANALYST_ROOT, worktreeId=self.rec['workspace_id'], tabId='tab-new',
                              leafId='leaf-new', incarnationId='inc-new', ptyId='pty-new', agentIdentity=None)
        command = shlex.split(words[words.index('--command') + 1])
        with coord._analyst_workspace_lock(self.rec['workspace_id']) as fd:
            topic, session, projection = coord._consume_analyst_fence(
                fd, coord._read_analyst_attempt(fd), command[command.index('--launch-ticket') + 1], self.base.fp,
                coord.analyst_terminal_binding(pane), self.process, self.rec['route'], self.rec['dispatcher_role'],
                self.rec.get('analyst_scope', coord.DEFAULT_ANALYST_SCOPE), self.base.root)
        self.argv[:] = coord._claude_seat_argv('claude', 'analyst', self.rec['route'], 'pod', projection, session,
                                               topic=topic, resume=True)
        pane['agentIdentity'] = 'claude'
        return self.desk.reply(terminal=pane)

    def recover(self):
        return self.base.recover()['items'][0]

    def words(self, *command):
        return [words for words in self.desk.calls if words[:len(command)] == command]

    def assertBack(self, item):
        self.assertEqual((item['status'], item.get('handle'), item.get('associated')), ('back', 'term_new', True), item)
        self.assertEqual(self.desk.held_by('term_new')['id'], 'run_lab')
        self.assertFalse(self.words('orchestration', 'run-create'))
        self.assertFalse(self.attempt.exists())

    def save(self, stage, **changes):
        attempt = dict(dict(kind='fence_in_place', stage=stage, ticket='7' * 32, prior='x', terminal=None, runtime=RT2,
                            boot_id=RT1, former=[]), **changes)
        self.attempt.write_text(json.dumps(attempt))
        self.attempt.chmod(0o600)

    def alive(self, pid, *argv, ticks='42'):
        path = self.base.stopped(pid, list(argv))
        (path / 'stat').write_text(f'{pid} (python3) S 1 2 3 4 5 ' + '0 ' * 13 + ticks)
        return path


class SameRunAndMailTests(AnalystDesk):
    def test_mail_that_waited_brings_one_short_mail_and_nothing_typed(self):
        for waiting in ([], [{'id': 'msg_0', 'created_at': '2026-12-24T04:00:00Z'}]):
            with self.subTest(waiting=len(waiting)):
                self.setUp()
                asleep(self.desk.panes['term_lab'])
                self.mail = waiting
                item = self.recover()
                self.assertBack(item)
                self.assertNotIn('message', item)
                sent = self.words('orchestration', 'send')
                self.assertEqual([words[words.index('--to') + 1] for words in sent], ['run:run_lab'] * len(waiting))
                self.assertFalse(self.words('terminal', 'send'))

    def test_the_waiting_mail_is_read_with_the_new_tab_named_and_marks_nothing_read(self):
        asleep(self.desk.panes['term_lab'])
        self.mail = [{'id': 'msg_0'}]
        item = self.recover()
        self.assertBack(item)
        self.assertNotIn('message', item)
        read, = self.words('orchestration', 'check')
        self.assertEqual((read[read.index('--run') + 1], read[read.index('--terminal') + 1], '--peek' in read),
                         ('run_lab', 'term_new', True))

    def test_the_mail_is_the_same_request_when_a_later_try_repeats_it(self):
        self.mail = [{'id': 'msg_0'}]
        for _ in range(2):
            self.assertEqual(roles.wake_waiting_mail(self.desk, 'run_lab', 'term_new', RT1), '')
        first, second = self.words('orchestration', 'send')
        self.assertEqual(first, second)
        roles.wake_waiting_mail(self.desk, 'run_lab', 'term_new', RT2)
        self.assertNotEqual(self.words('orchestration', 'send')[-1], first)

    def test_unreadable_mail_or_a_refused_send_is_named_and_the_seat_is_back(self):
        for command, answer, text in (('check', self.desk.refuse('orca_timeout'), 'unreadable'),
                                      ('send', self.desk.refuse('run_not_found'), 'could not be told')):
            with self.subTest(command):
                self.setUp()
                self.desk.panes.clear()
                self.mail = [{'id': 'msg_0'}]
                self.desk.before['orchestration', command] = lambda _, answer=answer: answer
                item = self.recover()
                self.assertBack(item)
                self.assertIn(text, item['message'])

    def test_a_send_that_breaks_off_never_costs_a_seat_that_is_back(self):
        asleep(self.desk.panes['term_lab'])
        self.mail = [{'id': 'msg_0'}]

        def broken(_words):
            raise TimeoutError('no answer')

        self.desk.before['orchestration', 'send'] = broken
        item = self.recover()
        self.assertBack(item)
        self.assertIn('could not be told (TimeoutError)', item['message'])


class OldAttemptTests(AnalystDesk):
    """R1.7: an attempt of an earlier Orca start or boot expires once its process is proved gone."""

    def test_an_attempt_of_an_earlier_orca_or_boot_expires_only_when_its_process_is_gone(self):
        exiting = dict(terminal=self.rec['terminal'], process=dict(pid=77, start_ticks='42'))
        for name, stage, changes, process, back in (
                ('launcher gone', 'launching', {}, None, True),
                ('launcher alive', 'launching', {}, (77, 'ce-coordinator-launch', '--launch-ticket', '7' * 32), False),
                ('launcher of the last boot', 'launching', {'boot_id': OTHER_BOOT}, None, True),
                ('exit done', 'exiting', exiting, None, True),
                ('still leaving', 'exiting', exiting, (77, 'claude'), False),
                ('its number was reused', 'exiting', dict(exiting, process=dict(pid=77, start_ticks='41')), (77, 'zsh'), True),
                ('no process named', 'exiting', dict(exiting, process=None), None, False),
                ('published', 'published', {}, None, True),
                ('of this Orca start', 'exiting', dict(exiting, runtime=RT1, prior='another receipt'), None, False)):
            with self.subTest(name):
                self.setUp()
                self.desk.panes.clear()
                self.save(stage, **changes)
                if process:
                    (self.alive(*process) / 'fd').mkdir()
                before = self.attempt.read_bytes()
                item = self.recover()
                if back:
                    self.assertBack(item)
                else:
                    self.assertEqual((item['status'], item['code'], item['waiting']), ('held', 'analyst_attempt_pending', True))
                    self.assertFalse(self.words('terminal', 'create'))
                    self.assertEqual(self.attempt.read_bytes(), before)

    def test_the_run_is_taken_from_a_terminal_that_only_the_old_attempt_names(self):
        self.desk.panes.clear()
        self.desk.run('run_lab', 'term_between', 1)
        self.save('launching', former=[dict(terminal='term_between', incarnation='inc-between')])
        self.assertBack(self.recover())

    def test_a_start_that_fails_after_the_close_stays_owed_and_the_next_pass_starts_it(self):
        asleep(self.desk.panes['term_lab'])
        self.desk.before['terminal', 'create'] = lambda _: self.desk.refuse('terminal_create_failed')
        item = self.recover()
        self.assertEqual((item['status'], list(self.desk.panes)), ('held', []), item)
        self.assertTrue(item['code'] and item['message'])
        self.desk.before['terminal', 'create'] = self.create
        self.assertBack(self.recover())

    def test_a_start_of_this_orca_whose_tab_exists_is_never_repeated(self):
        self.desk.panes.clear()
        self.desk.pane('term_new', ANALYST_ROOT, worktreeId=self.rec['workspace_id'], agentIdentity=None, title='Analyst')
        self.save('launching', runtime=RT1)
        item = self.recover()
        self.assertEqual((item['code'], item['waiting']), ('analyst_attempt_pending', True))
        self.assertFalse(self.words('terminal', 'create'))


class MissedReadTests(AnalystDesk):
    """R4.5: one Orca read that does not answer never ends the tries of an Analyst."""

    def test_it_waits_after_any_missed_read(self):
        missed, reads, at, total = pod.parse_orca(None, b'', b'TimeoutExpired'), [], 0, 0
        while at <= total:
            self.setUp()
            plain, reads = self.desk.orca, []

            def orca(*words, write=False, plain=plain, reads=reads, at=at, **options):
                if not write:
                    reads.append(words[:2])
                    if len(reads) == at:
                        return dict(missed)
                return plain(*words, write=write, **options)

            with self.subTest(at=at), patch.object(self.desk, 'orca', orca):
                out = self.base.recover()
                item = (out['items'] or [{}])[0]
                self.assertTrue(item.get('status') == 'back' or item.get('waiting')
                                or [error['code'] for error in out['errors']] == ['terminal_list_incomplete'], out)
            at, total = at + 1, total or len(reads)
        self.assertGreater(at, 5)


    def test_it_waits_after_a_process_scan_that_ran_out_of_time(self):
        from test_unanswered_read_1304 import late_scan
        at, total = 0, 0
        while at <= total:
            self.setUp()
            seen = []
            with self.subTest(at=at), late_scan(at, seen):
                item = self.recover()
                self.assertTrue(item.get('status') == 'back' or item.get('waiting'), item)
            at, total = at + 1, total or len(seen)
        self.assertGreater(total, 0)


class OwnTabTests(AnalystDesk):
    def shell_evidence(self, pane):
        self.desk.before['orchestration', 'run-list'] = lambda _: self.desk.reply(
            runs=list(self.desk.runs.values()), nextCursor=None, truncated=False)
        self.desk.before['diagnostics', 'memory'] = lambda _: self.desk.reply(worktrees=[dict(
            worktreeId=pane['worktreeId'], sessions=[dict(sessionId=pane['ptyId'], pid=55,
                                                         paneKey=pane['tabId'] + ':' + pane['leafId'])])])
        self.desk.before['terminal', 'read'] = lambda _: self.desk.reply(terminal=dict(
            handle=pane['handle'], source='screen', limited=False, truncated=False,
            tail=[roles._home_path(ANALYST_ROOT) + ' \ue0b0']))
        return self.enterContext(patch.object(coord, '_startup_shell_process', return_value=(55,)))

    def test_spare_shell_requires_positive_proof_and_survives_the_child_check(self):
        for kind in ('idle', 'agent', 'Run', 'child', 'draft', 'unknown'):
            with self.subTest(kind=kind):
                self.setUp()
                asleep(self.desk.panes['term_lab'])
                spare = self.beside('spare', title='Analyst', agentIdentity=None)
                shell = self.shell_evidence(spare)
                if kind == 'agent':
                    self.desk.before['agent', 'list'] = lambda _: self.desk.reply(
                        agents=[dict(paneKey='tab-spare:leaf-spare', state='working')], truncated=False,
                        hostScope=dict(hostIds=['local'], omittedHostIds=[]))
                elif kind == 'Run':
                    self.desk.run('run_spare', spare['handle'])
                elif kind == 'child':
                    shell.return_value = None
                elif kind == 'draft':
                    spare['draft'] = 'keep me'
                elif kind == 'unknown':
                    self.desk.before['orchestration', 'run-list'] = lambda _: self.desk.reply(runs=[], truncated=True)
                item = self.recover()
                if kind == 'idle':
                    self.assertBack(item)
                    self.assertGreaterEqual(shell.call_count, 2)
                else:
                    self.assertEqual(item['status'], 'held', item)
                    self.assertIn(spare['handle'], item['message'])
                    self.assertFalse(self.words('terminal', 'close') + self.words('terminal', 'create'))
                self.assertIs(self.desk.panes[spare['handle']], spare)

    def beside(self, name, **changes):
        pane = self.desk.pane('term_' + name, ANALYST_ROOT, **dict(dict(
            worktreeId=self.rec['workspace_id'], tabId='tab-' + name, leafId='leaf-' + name, incarnationId='inc-' + name,
            ptyId='pty-' + name), **changes))
        if pane['agentIdentity']:
            self.desk.conversations[f"tab-{name}:leaf-{name}"] = 'another-conversation'
        return pane

    def test_no_tab_outside_the_seat_is_ever_closed_or_used(self):
        for kind in ('live tab', 'plain shell', 'sleeping shell', 'Background task', 'worker', 'another Analyst'):
            with self.subTest(kind):
                self.setUp()
                asleep(self.desk.panes['term_lab'])
                name = kind.replace(' ', '-')
                if kind == 'another Analyst':
                    self.beside(name, worktreeId='another-workspace', title='Analyst │ opus/high')
                elif kind == 'worker':
                    self.beside(name, workerId='wrk_1', taskId='task_1')
                else:
                    pane = self.beside(name, title='zsh' if 'shell' in kind else kind,
                                       agentIdentity=None if 'shell' in kind else 'claude')
                    if kind == 'plain shell':
                        self.shell_evidence(pane)
                    if kind in ('sleeping shell', 'Background task'):
                        asleep(pane)
                self.assertBack(self.recover())
                self.assertEqual([words[words.index('--terminal') + 1] for words in self.words('terminal', 'close')],
                                 ['term_lab'])
                self.assertEqual(set(self.desk.panes), {'term_new', 'term_' + name})

    def test_a_sleeping_tab_that_may_be_the_analyst_is_named_and_stays_open(self):
        self.desk.panes.clear()
        asleep(self.beside('unknown', title='Analyst │ opus/high'))
        self.desk.conversations.clear()
        item = self.recover()
        self.assertEqual((item['status'], item['code']), ('held', 'role_tab_unproved'))
        self.assertIn('term_unknown', item['message'])
        self.assertFalse(self.words('terminal', 'close') + self.words('terminal', 'create'))


class ClosedSeatTests(AnalystDesk):
    """R1.8: a closed objective or plan is skipped. An open objective without its Run is still shown as held."""

    def test_a_closed_objective_or_plan_is_skipped_untouched(self):
        for kind in ('objective', 'plan', 'neither'):
            with self.subTest(kind):
                self.setUp()
                self.desk.panes.clear()
                with patch.object(coord, 'analyst_plan_closed', return_value=kind == 'plan'):
                    if kind == 'objective':
                        with self.base.log.open('a') as log:
                            print(json.dumps(dict(kind='objective', dropped=True, n=2, at='2026-12-01T00:00:02Z')), file=log)
                    if kind == 'neither':
                        self.desk.runs.clear()
                    out = self.base.recover()
                item = out['items'][0]
                if kind == 'neither':
                    self.assertEqual((item['status'], item['code'], out['ok']), ('held', 'run_not_found', False))
                else:
                    self.assertEqual((item['status'], item['code'], out['ok']), ('skipped', 'analyst_seat_closed', True))
                self.assertEqual(json.loads(self.base.path.read_text()), self.rec)
                self.assertFalse(self.words('terminal', 'create') + self.words('terminal', 'close'))

    def test_an_objective_whose_state_cannot_be_read_is_held_and_never_counts_as_closed(self):
        dropped = json.dumps(dict(kind='objective', dropped=True, n=2, at='2026-12-01T00:00:02Z'))

        def missing(log):
            log.unlink()

        def broken(log):
            log.write_text(log.read_text() + '{"kind": "obj\n' + dropped + '\n')

        def unreadable(log):
            log.write_text(log.read_text() + dropped + '\n')
            log.chmod(0)

        for damage in (missing, broken, unreadable):
            for plan in (False, True):
                with self.subTest(damage.__name__, plan_closed=plan):
                    self.setUp()
                    self.desk.panes.clear()
                    damage(self.base.log)
                    with patch.object(coord, 'analyst_plan_closed', return_value=plan):
                        out = self.base.recover()
                    item = out['items'][0]
                    self.assertEqual((item['status'], out['ok']), ('held', False), item)
                    self.assertTrue(item['code'] and item['code'] != 'analyst_seat_closed', item)
                    self.assertFalse(self.words('terminal', 'create') + self.words('terminal', 'close'))

    def test_only_a_plan_that_says_closed_is_closed(self):
        import os
        from ce_work.analyst_plans import plan_closed

        folder = self.base.root / 'evidence/pod/analysts/topic'
        folder.mkdir(parents=True)
        closed = lambda: plan_closed(self.base.root / 'evidence', 'pod', 'topic', owner_uid=os.getuid())
        self.assertFalse(closed())
        for text, expected in (('# Plan\n', False), ('Status: Closed (2026-12-24, analyst closed)\n# Plan\n', True),
                               ('Status: Closed\n', False)):
            (folder / 'PLAN.md').write_text(text)
            (folder / 'PLAN.md').chmod(0o600)
            self.assertEqual(closed(), expected, text)


class HandPathTests(AnalystDesk):
    """R1.1 with both amendments: `start --role analyst --resume` keeps the Run and may change the Claude model."""

    HOLDER = 'term_settling'

    def take(self, holder, *, key='tab-s:leaf-s', settled=True):
        self.desk.panes.pop('term_lab', None)
        self.desk.pane('term_hand', ANALYST_ROOT, tabId='tab-hand', leafId='leaf-hand')
        self.desk.runs['run_lab'].update(coordinator_handle=holder, coordinator_pane_key=key,
                                         objective=coord.ANALYST_LABEL + self.rec['topic'])
        answer = self.desk.orca

        def orca(*words, **options):     # The launcher runs inside the new pane, so Orca knows the caller.
            return answer(*words, *(('--from', 'term_hand') if words[1] in ('run-current', 'run-use') else ()), **options)

        return coord._take_analyst_replacement_run(self.rec, 'term_hand', adapter=Mock(orca=orca), settled=settled)

    def test_the_hand_start_takes_its_own_run_from_nobody_itself_or_a_closed_shell(self):
        for holder in (None, 'term_lab', 'term_hand', self.HOLDER):
            with self.subTest(holder=holder):
                self.setUp()
                key = {None: None, 'term_hand': 'tab-hand:leaf-hand'}.get(holder, 'tab-s:leaf-s')
                self.assertEqual(self.take(holder, key=key)[0], 'run_lab')
                self.assertEqual(self.desk.held_by('term_hand')['id'], 'run_lab')
                self.assertEqual(len(self.desk.uses()), 0 if holder == 'term_hand' else 1)

    def test_a_holder_that_lives_or_is_not_proved_gone_is_refused_and_named(self):
        def process(environ):
            path = self.alive(501, 'zsh')
            (path / 'environ').write_bytes(environ)
            return path

        for name, prepare, options in (
                ('live tab', lambda: self.desk.pane(self.HOLDER, ANALYST_ROOT), {}),
                ('process with its handle', lambda: process(f'ORCA_TERMINAL_HANDLE={self.HOLDER}\0'.encode()), {}),
                ('process with its pane key', lambda: process(b'ORCA_PANE_KEY=tab-s:leaf-s\0'), {}),
                ('unreadable process', lambda: (process(b'A=1\0') / 'environ').unlink(), {}),
                ('Orca cannot say', lambda: self.desk.before.update({('terminal', 'show'): lambda words: (
                    self.desk.refuse('orca_timeout') if self.HOLDER in words else None)}), {}),
                ('no pane key', lambda: None, {'key': None}),
                ('--replace-terminal', lambda: None, {'settled': False})):
            with self.subTest(name):
                self.setUp()
                prepare()
                with self.assertRaises(coord.Refused) as refused:
                    self.take(self.HOLDER, **options)
                self.assertEqual(refused.exception.code, 'analyst_run_foreign')
                self.assertIn(self.HOLDER, refused.exception.detail)
                self.assertFalse(self.desk.uses())


class UnreadLineTests(unittest.TestCase):
    def test_a_failed_read_says_unreadable_and_never_no_mail(self):
        for reply in ({'ok': False, 'code': 'orca_timeout'}, {'ok': True, 'result': {}}, None):
            self.assertTrue(report._peek_coordinator_unread_mail(Mock(orca=lambda *_a, **_k: reply), 'run_1')['unreadable'])
        empty = {'ok': True, 'result': {'messages': []}}
        self.assertNotIn('unreadable', report._peek_coordinator_unread_mail(Mock(orca=lambda *_a, **_k: empty), 'run_1'))


if __name__ == '__main__':
    unittest.main()
