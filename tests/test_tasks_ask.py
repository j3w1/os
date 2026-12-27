"""Mocked admission/CLI tests, with real local Unix transport and kernel credentials."""
import contextlib
import io
import json
import os
import pathlib
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

import support
import ce_admin
import ce_core as c
import ce_owner_request_cli as cli
import ce_owner_requests as q
import ce_peer
import test_owner_requests as fixtures
from test_owner_requests import Peer, WHO, ATTRIBUTION


class TaskTests(unittest.TestCase):
    setUp = fixtures.RequestCase.setUp

    def ask(self, **kw):
        req = {'v': 1, 'op': 'owner.ask', 'reference': 'fixture-selection', 'question': 'Which fixture?',
               'options': ['Local', 'Staging'], 'sender': dict(ATTRIBUTION), **kw}
        return self.service.internal(req, WHO, Peer())

    def test_plain_pod_card_shape_is_refused_before_any_card_send(self):
        # Reproduce the Pod overlay card's shape with synthetic words.
        draft = (
            'The overlay follow-up needs a decision about when temporary routing settings expire. '
            'The time setting has passed its local checks and can be picked up on the next ordinary release. '
            'The reset setting needs a separate check because a quota event could arrive before the route is read. '
            'The reviewer confirmed the existing route stays active through the retry. '
            'The remaining change affects the event that ends a temporary overlay, and making that change now '
            'would need another review. The team has enough information to ship the time setting first and '
            'review the reset setting once the follow-up is ready. Both options use the same base. Choices: Ship the time setting now, '
            'or keep the two changes together for the next release.'
        )
        self.assertGreater(len(draft), 690)
        self.assertLess(len(draft), 760)
        args = ['ask', 'pod-overlay-draft', draft, '--option', 'Ship time first', '--option', 'Keep together',
                '--recommend', '1', '--json']

        def admission(_path, request, timeout):
            try:
                return self.service.internal(request, WHO, Peer())
            except q.Refused as error:
                return {'ok': False, 'message': str(error)}

        env = {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'], 'ORCA_PANE_KEY': ATTRIBUTION['pane']}
        with patch.dict(os.environ, env), patch.object(cli, 'exchange', side_effect=admission) as exchange, \
                patch.object(self.admin, 'relay') as relay, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main([*args, '--check']), 1)
            fixes = '\n'.join(json.loads(out.getvalue())['fixes'])
            for fix in ('short bold subject', 'bold <b>TL;DR</b>', 'Split it with blank lines', 'separate --option'):
                self.assertIn(fix, fixes)
            exchange.assert_not_called()
            out.seek(0)
            out.truncate()
            self.assertEqual(cli.main(args), 3)
            self.assertIn('short bold subject', json.loads(out.getvalue())['message'])
            self.assertTrue(exchange.call_args.args[1]['retry_only'])
            relay.assert_not_called()
            self.assertEqual(self.requests.rows(), [])

    def test_card_check_reports_unseparated_paragraphs_and_multiline_choices(self):
        draft = '<b>Choose a target</b>\n\n<b>TL;DR</b> Where should we run?\n\nOne\nTwo\nThree\nFour\nFive'
        with patch.object(cli, 'exchange') as exchange, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main([
                'ask', 'draft', draft, '--check', '--html', '--json',
                '--option', 'Run\nLocally', '--option', 'Staging', '--recommend', '1',
            ]), 1)
        fixes = '\n'.join(json.loads(out.getvalue())['fixes'])
        self.assertIn('What paragraph 3 exceeds 300 characters or 4 lines', fixes)
        self.assertIn('Option 1 must be a single short line', fixes)
        exchange.assert_not_called()


    def test_plain_ask_refuses_telegram_tags_and_explicit_html_passes(self):
        draft = '<b>Choose a target</b>\n\n<b>TL;DR</b> Where should we run?\n\nSee <code><i>x</i></code>.'
        args = ['ask', 'html-draft', draft, '--option', 'Local', '--option', 'Staging', '--recommend', '1', '--json']

        def admission(_path, request, timeout):
            try:
                return self.service.internal(request, WHO, Peer())
            except q.Refused as error:
                return {'ok': False, 'message': str(error)}

        env = {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'], 'ORCA_PANE_KEY': ATTRIBUTION['pane']}
        with patch.dict(os.environ, env), patch.object(cli, 'exchange', side_effect=admission) as exchange, \
                patch.object(self.admin, 'relay') as relay:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main([*args, '--check']), 1)
                self.assertIn('Add --html', json.loads(out.getvalue())['fixes'][0])
            exchange.assert_not_called()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main(args), 3)
                self.assertIn('Add --html', json.loads(out.getvalue())['message'])
            relay.assert_not_called()
            self.assertEqual(self.requests.rows(), [])

            for flags in (['--check', '--html'], ['--html']):
                with self.subTest(flags=flags), contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(cli.main([*args, *flags]), 0)
                    self.assertTrue(json.loads(out.getvalue())['ok'])
            [row] = self.requests.rows()
            self.assertTrue(row['html'])

            # Before the refusal, this Markdown draft was converted to the identical stored HTML.
            markdown = '**Choose a target**\n\n**TL;DR** Where should we run?\n\nSee `<i>x</i>`.'
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main(['ask', 'new-draft', markdown, *args[3:]]), 3)
                self.assertIn('Add --html', json.loads(out.getvalue())['message'])
            self.assertEqual(self.requests.rows(), [row])
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main([*args[:2], markdown, *args[3:]]), 0)
                self.assertEqual(json.loads(out.getvalue())['request']['id'], row['id'])
                self.assertTrue(exchange.call_args.args[1]['retry_only'])

    def test_foldable_card_uses_the_same_checks_locally_and_at_admission(self):
        heading = '<b>Choose a target</b>\n\n<b>TL;DR</b> Where should we run?\n\n'
        fold = '<blockquote expandable><b>Details</b>\nSee #1018 (Notice look) and <code>**literal**</code>.</blockquote>'
        flags = ['--html', '--json', '--option', 'Local', '--option', 'Staging', '--recommend', '1']

        def admission(_path, request, timeout):
            return self.service.internal(request, WHO, Peer())

        env = {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'], 'ORCA_PANE_KEY': ATTRIBUTION['pane']}
        with patch.dict(os.environ, env), patch.object(cli, 'exchange', side_effect=admission) as exchange, \
                patch.object(self.admin, 'relay'), contextlib.redirect_stdout(io.StringIO()) as out:
            draft = heading + fold
            self.assertEqual(cli.main(['ask', 'folded-draft', draft, '--check', *flags]), 0)
            self.assertEqual(json.loads(out.getvalue())['fixes'], [])
            exchange.assert_not_called()

            out.seek(0)
            out.truncate()
            self.assertEqual(cli.main(['ask', 'folded-draft', draft, *flags]), 0)
            [row] = self.requests.rows()
            self.assertTrue(row['html_blockquote'])
            self.assertNotIn('retry_only', exchange.call_args.args[1])

            out.seek(0)
            out.truncate()
            exchange.reset_mock()
            invalid = heading + fold + '\n\n<blockquote expandable>See #1018.</blockquote>'
            self.assertEqual(cli.main(['ask', 'folded-invalid', invalid, '--check', *flags]), 1)
            fixes = '\n'.join(json.loads(out.getvalue())['fixes'])
            self.assertIn('at most one <blockquote expandable>', fixes)
            self.assertIn('short name in parentheses', fixes)
            exchange.assert_not_called()

    def review_cap(self, status, *flags, reason=None,
                   plain_summary='One retry failure remains.\nNeeds a targeted fix before shipping.'):
        from ce_dev import cli as public
        from subprocess import CompletedProcess

        with patch.object(public, 'detect_role', return_value='dev'), \
                patch.object(cli.subprocess, 'run', return_value=CompletedProcess(
                    [], 0, stdout=json.dumps(status))) as pod, \
                patch.object(cli, 'send', return_value={'ok': True}) as send, \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            question = [reason] if reason is not None else []
            summary_flags = ['--plain-summary', plain_summary] if plain_summary is not None else []
            self.assertEqual(public.run(['tasks', 'ask', 'fixture-review', *question, '--kind', 'review-cap',
                                         *summary_flags, '--json', *flags]), 0)
        self.assertEqual(pod.call_args.args[0][-4:], ['pod', 'status', '--local', '--json'])
        self._last_review_cap_stderr = err.getvalue()
        return send.call_args.args[1]

    def test_review_cap_card_uses_open_findings_and_recommends_the_narrow_fix(self):
        status = {
            'objective': 'issue-82', 'state': 'open',
            'source': 'j3w1/os#82 Retry guard on owner requests',
            'review_rounds': {'failed': 2, 'cap': 2, 'rescope_left': 0, 'auto_round_left': 0},
            'open_required_findings': ['a4.1 (basis: reproduced) kit/lib/fixture.py:31: An ordinary retry fails'],
            'assignment_records': [
                {'assignment': assignment, 'role': 'review', 'events': [
                    {'kind': 'review_verdict', 'detail': 'fail'}]}
                for assignment in ('a2', 'a4')
            ],
        }
        card = self.review_cap(status)
        self.assertEqual(card['op'], 'owner.ask')
        title, blank, reason = card['question'].splitlines()[:3]
        self.assertEqual((title, blank), ('<b>Review decision</b>', ''))
        self.assertTrue(q.heading_fits('Review decision'))
        self.assertEqual(reason, '<b>TL;DR</b> #82 (Retry guard on owner requests): review failed twice; how to continue?')
        self.assertIn('One retry failure remains.\nNeeds a targeted fix before shipping.', card['question'])
        for choice in card['options']:
            self.assertNotIn(choice, card['question'])
        self.assertIn('Workboard', card['question'])
        self.assertNotIn('kit/lib/fixture.py', card['question'])
        self.assertNotIn('Review a2', card['question'])
        self.assertLessEqual(len(card['question']), 900)
        self.assertEqual(self._last_review_cap_stderr, '')
        self.assertEqual(card['options'], ['Fix this one point and ship', 'Split and retry', 'Park'])
        self.assertEqual(card['recommend'], 0)

    def test_review_cap_card_accepts_issue_titles_with_brackets_and_issue_numbers(self):
        titles = {
            'fix(ui): keep the menu open': 'keep the menu open',
            'feat(scope)!: one gate for all': 'one gate for all',
            'fix(ui): menu: keep it open': 'menu',
            'Theme (v5) colours': 'Theme v5 colours',
            'Theme (v5) colours: more of them': 'Theme v5 colours',
            'Call open(path) twice': 'Call open path twice',
            'A wide title about the gate (and its cut words)': 'A wide title about the gate and its',
            'Close (now': 'Close now',
            'Follow #1227 again': 'Follow 1227 again',
            '(ui)': 'ui',
            'fix(ui)': 'fix ui',
            'fix(ui):': 'issue-583',
            '()': 'issue-583',
            '': 'issue-583',
            # Titles the check already accepted keep their name.
            'Plain title: more words': 'Plain title',
            'Plain title: more (words)': 'Plain title',
            'fix: keep the menu open': 'fix',
            'theme#12 follow-up': 'theme#12 follow-up',
        }
        for title, short in titles.items():
            with self.subTest(title=title):
                card = self.review_cap({
                    'objective': 'issue-583', 'state': 'open', 'source': f'j3w1/theme#583 {title}'.strip(),
                    'review_rounds': {'failed': 2, 'cap': 2, 'rescope_left': 0, 'auto_round_left': 0},
                    'open_required_findings': ['a4.1 (basis: reproduced) src/menu.js:31: The menu closes'],
                }, '--recommend', '1')
                self.assertIn(f'<b>TL;DR</b> #583 ({short}): review failed twice', card['question'])
                self.assertEqual(self._last_review_cap_stderr, '')
                _, visible = q.render_owner_html(card['question'], allow_blockquote=True)
                self.assertEqual(list(q.owner_wording_fixes(visible, card=True)), [])

    def test_review_cap_card_reads_a_finding_id_as_basis_and_a_withheld_automatic_round(self):
        """Pod 0.23.78: a basis can name the earlier finding, and more than two open findings leave no automatic round."""
        status = {
            'objective': 'issue-82', 'state': 'open', 'source': 'j3w1/os#82 Retry guard on owner requests',
            'review_rounds': {'failed': 2, 'cap': 2, 'rescope_left': 0, 'auto_round_left': 0},
            'open_required_findings': ['a3.1 (basis: a2.1) kit/lib/fixture.py:31: Still fails on retry'],
        }
        card = self.review_cap(status)
        self.assertEqual(card['options'], ['Fix this one point and ship', 'Split and retry', 'Park'])
        self.assertNotIn('a2.1', card['question'])
        status['open_required_findings'] += ['a3.2 (basis: a) kit/b.py: Second', 'a3.3 (basis: none) kit/c.py: Third']
        self.assertIn('One more round', self.review_cap(status, '--second-cap')['options'])
        # The card's notice then offers no automatic round.
        self.assertIn('Pod reported no pending review_cap decision', cli._review_cap_unbound_warning(status))

    def test_review_cap_732_fixture_renders_plain_words_under_900_chars(self):
        """#953: the #732 review-cap fixture drops raw findings/paths and renders plain words within ~900 chars."""
        status = {
            'objective': 'issue-732',
            'state': 'open',
            'source': 'j3w1/os#732 demo live image send: browser hand and restore',
            'review_rounds': {'failed': 2, 'cap': 2, 'rescope_left': 0, 'auto_round_left': 0},
            'open_required_findings': [
                'a3.1 kit/lib/ce_sample_demo.py:1459-1461,6345,7514 (broken live image send): '
                'BrowserdemoSendHand.submit_image calls self._project(action=...)',
                'a3.2 kit/lib/ce_sample_demo.py:2100: Agent logs lost on retry',
                'a3.3 kit/lib/ce_sample_demo.py:3200: Restore drops pending order state',
                'a3.4 kit/lib/ce_sample_demo.py:4100: Missing timeout guard',
                'a3.5 kit/lib/ce_sample_demo.py:5100: Duplicate upload button state',
                'a3.6 kit/lib/ce_sample_demo.py:6100: Minor label mismatch',
            ],
        }
        plain = (
            '6 fixes needed: two could break the demo image send, one loses agent logs,\n'
            'one loses data on restore, and two smaller fixes.'
        )
        card = self.review_cap(status, '--second-cap', plain_summary=plain)
        body = card['question']
        title, blank, reason = body.splitlines()[:3]
        self.assertEqual((title, blank), ('<b>Review decision</b>', ''))
        self.assertTrue(q.heading_fits('Review decision'))
        self.assertEqual(reason, '<b>TL;DR</b> #732 (demo live image send): review failed twice; how to continue?')
        self.assertIn(plain, body)
        for choice in card['options']:
            self.assertNotIn(choice, body)
        self.assertIn('Full findings with paths are on the Workboard.', body)
        self.assertNotIn('kit/', body)
        self.assertNotIn('1459-1461', body)
        self.assertNotIn('BrowserdemoSendHand', body)
        self.assertNotIn('…', body)
        self.assertLessEqual(len(body), 900)
        self.assertEqual(self._last_review_cap_stderr, '')
        self.assertEqual(card['options'], ['Split and retry', 'One more round', 'Park'])
        self.assertEqual(card['recommend'], 0)

    def test_review_cap_options_and_recommendations_follow_the_case(self):
        status = {
            'objective': 'issue-82', 'state': 'open', 'review_rounds': {'failed': 2, 'cap': 2},
            'open_required_findings': ['a2.1 kit/first.py:10: First limit', 'a4.1 kit/next.py:7: Next limit'],
        }
        card = self.review_cap(status, '--second-cap')
        self.assertEqual(card['options'], ['Split and retry', 'One more round', 'Park'])
        self.assertEqual(card['recommend'], 0)
        self.assertNotIn('Split and retry', card['question'])
        card = self.review_cap(status, '--second-cap', '--no-split')
        self.assertEqual(card['options'][card['recommend']], 'Park')
        self.assertNotIn('Park', card['question'])
        self.assertNotIn('pod_card', card)
        excluded = self.review_cap(status, '--second-cap', '--afk-exclusions', 'data-integrity')
        self.assertEqual(excluded['pod_card'], {
            'objective': 'issue-82', 'kind': 'review-cap', 'excluded': ['data-integrity'],
        })
        card = self.review_cap(status, '--recommend', '3',
                               '--known-limit', 'Both retry limits would stay until the next cut.',
                               reason='The lead can review both paths together.')
        self.assertEqual(card['options'], ['Ship with a known limit', 'Split and retry', 'One more round', 'Park'])
        self.assertEqual(card['recommend'], 2)
        self.assertNotIn('One more round', card['question'])
        self.assertIn('The lead can review both paths together.', card['question'])
        self.assertIn('Both retry limits would stay until the next cut.', card['question'])

    def test_repeated_cap_only_accepts_a_reasoned_offered_progress_choice(self):
        status = {
            'objective': 'issue-82', 'state': 'open', 'review_rounds': {'failed': 3, 'cap': 2},
            'open_required_findings': ['a2.1 First limit', 'a4.1 Next limit'],
            'pending_decisions': [{'kind': 'review_cap', 'failed_reviews': ['a2', 'a4']}],
        }
        reason = 'Both fixes need the same change.'
        for number, choice in (('1', 'Split and retry'), ('2', 'One more round')):
            card = self.review_cap(status, '--recommend', number, '--afk-exclusions', 'none', reason=reason)
            self.assertEqual(card['options'][card['recommend']], choice)
            self.assertIn(reason, card['question'])
            self.assertEqual(card['pod_card']['failed_reviews'], ['a2', 'a4'])
        explicit = {**status, 'review_rounds': {'failed': 2, 'cap': 2}}
        card = self.review_cap(explicit, '--second-cap', '--no-split', '--recommend', '1', reason=reason)
        self.assertEqual(card['options'][card['recommend']], 'One more round')
        for number, why, limit, no_split in (
                ('1', None, None, False), ('2', '  ', None, False), ('3', reason, None, False),
                ('1', reason, 'Retries stay limited.', False), ('2', reason, None, True),
                ('4', reason, None, False), ('0', reason, None, False)):
            with self.subTest(number=number, why=why, limit=limit, no_split=no_split), self.assertRaises(cli.Refused):
                cli.review_cap_card(status, why, number, plain_summary='Two findings remain.',
                                    known_limit=limit, second_cap=False, no_split=no_split)

    def test_scope_card_carries_typed_binding_for_its_recommended_option(self):
        from ce_dev import cli as public
        from subprocess import CompletedProcess

        status = {'objective': 'issue-82', 'state': 'open'}
        draft = '<b>Choose a scope</b>\n\n<b>TL;DR</b> Should we keep the existing interface?'
        with patch.object(public, 'detect_role', return_value='dev'), \
                patch.object(cli.subprocess, 'run', return_value=CompletedProcess([], 0, stdout=json.dumps(status))), \
                patch.object(cli, 'send', return_value={'ok': True}) as send, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(public.run([
                'tasks', 'ask', 'scope-82', draft, '--html', '--kind', 'pod-scope', '--afk-exclusions', 'none',
                '--option', 'Keep the existing interface.', '--option', 'Wait for j3w1.',
                '--recommend', '1', '--json',
            ]), 0)
        request = send.call_args.args[1]
        self.assertEqual(request['pod_card'], {'objective': 'issue-82', 'kind': 'scope', 'excluded': []})
        self.assertEqual(request['options'][request['recommend']], 'Keep the existing interface.')

    def test_review_cap_card_carries_failed_reviews_binding_when_pod_supplies_it(self):
        status = {
            'objective': 'issue-82',
            'state': 'open',
            'source': 'j3w1/os#82 Fixture review-cap objective',
            'review_rounds': {'failed': 2, 'cap': 2},
            'open_required_findings': ['a1.1 kit/a.py: Fix it', 'a2.1 kit/b.py: Fix it too'],
            'pending_decisions': [{
                'kind': 'review_cap',
                'failed_reviews': ['j3w1--os/issue-82#1', 'j3w1--os/issue-82#2'],
            }],
        }
        card = self.review_cap(status, '--second-cap', '--afk-exclusions', 'none')
        self.assertEqual(card['pod_card'], {
            'objective': 'issue-82', 'kind': 'review-cap', 'excluded': [],
            'failed_reviews': ['j3w1--os/issue-82#1', 'j3w1--os/issue-82#2'],
        })
        for bad_failures in ([], ['dup', 'dup'], [' ']):
            bad_status = {**status, 'pending_decisions': [{'kind': 'review_cap', 'failed_reviews': bad_failures}]}
            with self.subTest(bad_failures=bad_failures), self.assertRaises(cli.Refused):
                cli.review_cap_card(
                    bad_status, None, None, plain_summary='Two fixes needed.',
                    known_limit=None, second_cap=True, no_split=False,
                )

    def test_review_cap_warns_when_pod_card_does_not_bind_and_binds_across_worktrees(self):
        from subprocess import CompletedProcess
        from ce_admin_store import Store
        from ce_dev import cli as public

        # Cause (b) shape (theme#270 oq-592956860f8d970ba3f05ca1): rescope_left / auto_round_left > 0
        # leaves pending_decisions empty, so pod_card stays unbound; warn on stderr and in JSON without refusing.
        unbound_status = {
            'objective': 'issue-270-c1c',
            'state': 'open',
            'source': 'j3w1/theme#270 C1c fixture',
            'review_rounds': {'failed': 2, 'cap': 2, 'rescope_left': 1, 'auto_round_left': 1},
            'open_required_findings': ['a1.1 kit/a.py: Fix it', 'a2.1 kit/b.py: Fix it too'],
            'pending_decisions': [],
        }
        out, err = io.StringIO(), io.StringIO()
        with patch.object(public, 'detect_role', return_value='dev'), \
                patch.object(cli.subprocess, 'run', return_value=CompletedProcess([], 0, stdout=json.dumps(unbound_status))), \
                patch.object(cli, 'send', return_value={'ok': True, 'request': {'id': 'oq-' + '1' * 24}}) as send, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = public.run([
                'tasks', 'ask', 'review-270', '--kind', 'review-cap', '--second-cap',
                '--plain-summary', 'Two fixes needed before shipping.', '--afk-exclusions', 'none', '--json',
            ])
        self.assertEqual(code, 0)
        send.assert_called_once()
        expected_warn = (
            'pod_card not bound: Pod reports a rescope and an automatic review round available; this card stays manual. '
            'Next: for a risk-free fix run `pod record --auto-round --why "WHY"` (no card needed); '
            'if something can honestly be cut, run `pod record --scope "WHAT WAS CUT"` (no card needed); '
            'when a risk or the risk-path check forbids the automatic round and nothing can be cut, '
            "the job's own coordinator runs `pod record --auto-round-not-allowed \"WHY\"`, "
            'then `pod record --nothing-to-cut "WHY"`, then sends the same card with the next --revision.'
        )
        # When only the automatic round is left, giving it up opens the decision without --nothing-to-cut.
        self.assertEqual(
            cli._review_cap_unbound_warning({'review_rounds': {'rescope_left': 0, 'auto_round_left': 1}}),
            'pod_card not bound: Pod reports an automatic review round available; this card stays manual. '
            'Next: for a risk-free fix run `pod record --auto-round --why "WHY"` (no card needed); '
            'when a risk or the risk-path check forbids the automatic round, '
            "the job's own coordinator runs `pod record --auto-round-not-allowed \"WHY\"`, "
            'then sends the same card with the next --revision.')
        self.assertIn(expected_warn, err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload['pod_card_warning'], expected_warn)

        # --check also surfaces the warning on stderr and in JSON without sending.
        check_out, check_err = io.StringIO(), io.StringIO()
        with patch.object(public, 'detect_role', return_value='dev'), \
                patch.object(cli.subprocess, 'run', return_value=CompletedProcess([], 0, stdout=json.dumps(unbound_status))), \
                patch.object(cli, 'send') as check_send, \
                contextlib.redirect_stdout(check_out), contextlib.redirect_stderr(check_err):
            check_code = public.run([
                'tasks', 'ask', 'review-270', '--kind', 'review-cap', '--second-cap',
                '--plain-summary', 'Two fixes needed before shipping.', '--afk-exclusions', 'none', '--check', '--json',
            ])
        self.assertEqual(check_code, 0)
        check_send.assert_not_called()
        self.assertIn(expected_warn, check_err.getvalue())
        self.assertEqual(json.loads(check_out.getvalue())['pod_card_warning'], expected_warn)

        # When rescope_left and auto_round_left are 0 but pending_decisions still lacks review_cap, warn clearly.
        no_pending = {**unbound_status, 'review_rounds': {'failed': 2, 'cap': 2, 'rescope_left': 0, 'auto_round_left': 0}}
        out2, err2 = io.StringIO(), io.StringIO()
        with patch.object(public, 'detect_role', return_value='dev'), \
                patch.object(cli.subprocess, 'run', return_value=CompletedProcess([], 0, stdout=json.dumps(no_pending))), \
                patch.object(cli, 'send', return_value={'ok': True, 'request': {'id': 'oq-' + '2' * 24}}), \
                contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
            self.assertEqual(public.run([
                'tasks', 'ask', 'review-270-b', '--kind', 'review-cap', '--second-cap',
                '--plain-summary', 'Two fixes needed before shipping.', '--afk-exclusions', 'none', '--json',
            ]), 0)
        expected_no_pending = (
            'pod_card not bound: Pod reported no pending review_cap decision with failed_reviews; this card stays manual'
        )
        self.assertIn(expected_no_pending, err2.getvalue())
        self.assertEqual(json.loads(out2.getvalue())['pod_card_warning'], expected_no_pending)

        # Real broker create path with seat worktree != objective worktree: once Pod emits pending_decisions
        # with failed_reviews, pod_card binds cleanly with no warning, while a non-delegable recommendation (Park)
        # warns that the recommendation cannot be AFK-delegated.
        bound_status = {
            **no_pending,
            'pending_decisions': [{
                'kind': 'review_cap',
                'failed_reviews': ['j3w1--theme/issue-270-c1c#1', 'j3w1--theme/issue-270-c1c#2'],
            }],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = Store(root / 'admin', root / 'instance')
            store.root.mkdir()
            requests = q.Requests(store)
            seat_worktree = '/home/j3w1/worktrees/theme/coordinator'
            source = {
                'kind': 'orca',
                'observed': {'handle': 'term_coord', 'incarnationId': 'inc_coord', 'worktreePath': seat_worktree,
                             'executionHostId': 'local'},
                'answer_run': 'run_coord',
            }
            thread = {'project': 'theme', 'task': 'coordinator', 'route': 'standalone', 'host': 'local',
                      'terminal': 'term_coord', 'incarnation': 'inc_coord'}

            def real_create(_parsed, req):
                row = requests.create(
                    thread=thread, source=source, reference=req['reference'], question=req['question'],
                    options=req['options'], recommend=req['recommend'], use_html=req.get('html', False),
                    epoch=1, _pod_card=req.get('pod_card'), _afk=req.get('afk'),
                )
                return {'ok': True, 'request': row}

            ok_out, ok_err = io.StringIO(), io.StringIO()
            with patch.object(public, 'detect_role', return_value='dev'), \
                    patch.object(cli.subprocess, 'run', return_value=CompletedProcess([], 0, stdout=json.dumps(bound_status))), \
                    patch.object(cli, 'send', side_effect=real_create), \
                    contextlib.redirect_stdout(ok_out), contextlib.redirect_stderr(ok_err):
                self.assertEqual(public.run([
                    'tasks', 'ask', 'review-270-bound', '--kind', 'review-cap', '--second-cap',
                    '--plain-summary', 'Two fixes needed before shipping.', '--afk-exclusions', 'none', '--json',
                ]), 0)
            ok_payload = json.loads(ok_out.getvalue())
            self.assertEqual(ok_err.getvalue(), '')
            self.assertNotIn('pod_card_warning', ok_payload)
            self.assertEqual(ok_payload['request']['source']['observed']['worktreePath'], seat_worktree)
            self.assertEqual(ok_payload['request']['pod_card'], {
                'objective': 'issue-270-c1c', 'kind': 'review-cap', 'excluded': [],
                'index': 0, 'option': 'Split and retry', 'action': 'split',
                'failed_reviews': ['j3w1--theme/issue-270-c1c#1', 'j3w1--theme/issue-270-c1c#2'],
            })

            park_out, park_err = io.StringIO(), io.StringIO()
            with patch.object(public, 'detect_role', return_value='dev'), \
                    patch.object(cli.subprocess, 'run', return_value=CompletedProcess([], 0, stdout=json.dumps(bound_status))), \
                    patch.object(cli, 'send', side_effect=real_create), \
                    contextlib.redirect_stdout(park_out), contextlib.redirect_stderr(park_err):
                self.assertEqual(public.run([
                    'tasks', 'ask', 'review-270-park', '--kind', 'review-cap', '--second-cap', '--no-split',
                    '--plain-summary', 'Two fixes needed before shipping.', '--afk-exclusions', 'none', '--json',
                ]), 0)
            park_payload = json.loads(park_out.getvalue())
            # Park stays the recommendation j3w1 sees. AFK binds the offered progress step instead (#1292 R3).
            self.assertEqual(park_payload['request']['options'][park_payload['request']['recommend']], 'Park')
            self.assertEqual(park_payload['request']['pod_card']['option'], 'One more round')
            self.assertEqual(park_payload['request']['pod_card']['action'], 'one-more-round')
            self.assertEqual(park_err.getvalue(), '')
            self.assertNotIn('pod_card_warning', park_payload)

    def test_review_cap_draft_warns_only_when_afk_has_no_progress_step(self):
        from subprocess import CompletedProcess
        from ce_dev import cli as public

        status = {
            'objective': 'issue-270-c1c',
            'state': 'open',
            'review_rounds': {'failed': 2, 'cap': 2, 'rescope_left': 0, 'auto_round_left': 0},
            'open_required_findings': ['a1.1 kit/a.py: Fix it', 'a2.1 kit/b.py: Fix it too'],
            'pending_decisions': [{
                'kind': 'review_cap',
                'failed_reviews': ['j3w1--theme/issue-270-c1c#1', 'j3w1--theme/issue-270-c1c#2'],
            }],
        }
        def draft(*case, flags=('--afk-exclusions', 'none')):
            out, err = io.StringIO(), io.StringIO()
            with patch.object(public, 'detect_role', return_value='dev'), \
                    patch.object(cli.subprocess, 'run', return_value=CompletedProcess([], 0, stdout=json.dumps(status))), \
                    patch.object(cli, 'send') as send, \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(public.run([
                    'tasks', 'ask', 'review-270-park', *case, '--kind', 'review-cap',
                    '--plain-summary', 'Two fixes needed before shipping.', *flags, '--check', '--json',
                ]), 0)
            send.assert_not_called()
            return json.loads(out.getvalue()), err.getvalue()

        # Park is recommended, and One more round is offered: AFK takes that step, so nothing stays manual.
        payload, err = draft('--second-cap', '--no-split')
        self.assertNotIn('pod_card_warning', payload)
        self.assertNotIn('afk_warning', payload)
        self.assertEqual(err, '')
        payload, _ = draft('--second-cap', '--no-split', flags=())
        self.assertIn('--afk-exclusions', payload['afk_warning'])
        self.assertNotIn('--option-types', payload['afk_warning'])            # review-cap mode refuses that flag
        # Shipping with a known limit waives a finding, so only j3w1 can choose it.
        warning = 'pod_card not bound: this review-cap recommendation cannot be AFK-delegated; this card stays manual'
        payload, err = draft('The limit is small.', '--recommend', '1', '--known-limit', 'One retry limit stays.')
        self.assertEqual(payload['pod_card_warning'], warning)
        self.assertIn(warning, err)

    def test_ordinary_ask_types_its_options_for_afk(self):
        from ce_dev import cli as public

        draft = '<b>Choose a target</b>\n\n<b>TL;DR</b> Which target should we use?'

        def ask(*flags, code=0, stored=None):
            out, err = io.StringIO(), io.StringIO()
            with patch.object(public, 'detect_role', return_value='dev'), \
                    patch.object(cli.subprocess, 'run') as pod, \
                    patch.object(cli, 'send', return_value={'ok': True, **({'request': stored} if stored else {})}) as send, \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    result = public.run([
                        'tasks', 'ask', 'target', draft, '--html', '--option', 'Local', '--option', 'Wait',
                        '--recommend', '1', '--json', *flags])
                except SystemExit as stopped:
                    result = stopped.code
            self.assertEqual(result, code)
            pod.assert_not_called()
            return (send.call_args.args[1], json.loads(out.getvalue())) if code == 0 else err.getvalue()

        request, reply = ask('--option-types', 'progress,hold', '--afk-exclusions', 'money,waiver')
        self.assertEqual(request['afk'], {'types': ['progress', 'hold'], 'excluded': ['money', 'waiver']})
        self.assertNotIn('pod_card', request)
        self.assertNotIn('afk_warning', reply)
        request, reply = ask()
        self.assertNotIn('afk', request)
        self.assertIn('--option-types', reply['afk_warning'])
        # The stored card decides, not the flags of this command.
        untyped, typed_flags = {'state': 'open', 'revision': '1'}, ('--option-types', 'progress,hold', '--afk-exclusions', 'none')
        for flags in ((), typed_flags):
            _, reply = ask(*flags, stored=untyped)
            self.assertIn('has no AFK types', reply['afk_warning'])
            self.assertIn('--revision 2', reply['afk_warning'])
        for stored in (dict(untyped, afk={}), dict(untyped, state='delivered')):
            for flags in ((), typed_flags):
                self.assertNotIn('afk_warning', ask(*flags, stored=stored)[1])
        for bad in (('--option-types', 'progress,hold'), ('--afk-exclusions', 'none'),
                    ('--option-types', 'progress', '--afk-exclusions', 'none'),
                    ('--option-types', 'progress,later', '--afk-exclusions', 'none')):
            with self.subTest(bad=bad):
                self.assertIn('option-types', ask(*bad, code=2))

    def test_review_cap_rescope_only_warns_without_offering_an_automatic_round(self):
        from subprocess import CompletedProcess
        from ce_dev import cli as public

        status = {
            'objective': 'issue-270-c1c',
            'state': 'open',
            'review_rounds': {'failed': 2, 'cap': 2, 'rescope_left': 1, 'auto_round_left': 0},
            'open_required_findings': ['a1.1 kit/a.py: Fix it', 'a2.1 kit/b.py: Fix it too'],
            'pending_decisions': [],
        }
        warning = ('pod_card not bound: Pod reports a rescope available; this card stays manual. '
                   'Next: if something can honestly be cut, run `pod record --scope "WHAT WAS CUT"` (no card needed); '
                   'if not, run `pod record --nothing-to-cut "WHY"`, then send the same card with the next --revision.')
        for flags in ([], ['--check']):
            with self.subTest(flags=flags):
                out, err = io.StringIO(), io.StringIO()
                with patch.object(public, 'detect_role', return_value='dev'), \
                        patch.object(cli.subprocess, 'run', return_value=CompletedProcess([], 0, stdout=json.dumps(status))), \
                        patch.object(cli, 'send', return_value={'ok': True, 'request': {'id': 'oq-' + '1' * 24}}) as send, \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(public.run([
                        'tasks', 'ask', 'review-270', '--kind', 'review-cap', '--second-cap',
                        '--plain-summary', 'Two fixes needed before shipping.', '--afk-exclusions', 'none',
                        '--json', *flags,
                    ]), 0)
                self.assertEqual(send.call_count, 0 if flags else 1)
                self.assertIn(warning, err.getvalue())
                self.assertEqual(json.loads(out.getvalue())['pod_card_warning'], warning)

    def test_review_cap_refuses_missing_pod_status_or_recommendation_before_send(self):
        from subprocess import CompletedProcess

        reached_cap = {'state': 'open', 'review_rounds': {'failed': 2, 'cap': 2}}
        two_findings = {**reached_cap, 'open_required_findings': ['a1.1 kit/a.py: Fix it',
                                                                  'a2.1 kit/b.py: Fix it too']}
        one_finding = {**reached_cap, 'open_required_findings': ['a1.1 kit/a.py: Fix it']}
        cases = [
            ('invalid JSON', ['--plain-summary', 'Two fixes needed.'], 'Could not read Pod review status'),
            (json.dumps(reached_cap), ['--plain-summary', 'Two fixes needed.'], 'no open required findings'),
            (json.dumps({**reached_cap, 'review_rounds': {'failed': 1, 'cap': 2}}),
             ['--plain-summary', 'Two fixes needed.'], 'open Pod objective at its review cap'),
            (json.dumps(one_finding), [], 'Provide --plain-summary'),
            (json.dumps(one_finding), ['--plain-summary', 'L1\nL2\nL3\nL4\nL5'], 'at most 4 lines'),
            (json.dumps(one_finding), ['--plain-summary', 'Long summary ' * 55], 'Expected bounded nonsecret text'),
            (json.dumps(two_findings), ['--plain-summary', 'Detailed summary ' * 34, '--known-limit', 'Limit ' * 38,
                                        '--recommend', '2', 'Reason ' * 33], 'limit 900'),
            (json.dumps(two_findings), ['--plain-summary', 'Two fixes needed.'], 'Give the reason as QUESTION'),
        ]
        for stdout, extra, expected in cases:
            with self.subTest(expected=expected), \
                    patch.object(cli.subprocess, 'run', return_value=CompletedProcess([], 0, stdout=stdout)), \
                    patch.object(cli, 'send') as send, contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as failure:
                    cli.main(['ask', 'fixture-review', '--kind', 'review-cap', *extra])
                self.assertEqual(failure.exception.code, 2)
                self.assertIn(expected, err.getvalue())
                send.assert_not_called()

    def test_owner_text_style_warns_on_file_paths_line_ranges_and_mid_word_cuts(self):
        """#953: send-time style check warns on kit/ paths, line ranges, and mid-word truncation."""
        from ce_dev import cli as public

        def ask(question, ref='style-953'):
            with patch.object(public, 'detect_role', return_value='dev'), \
                    patch.object(cli, 'send', return_value={'ok': True, 'request': {'id': 'oq-' + '2' * 24}}), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                code = public.run(['tasks', 'ask', '--json', '--option', 'Split', '--option', 'Park',
                                   '--recommend', '1', '--', ref, question])
            return code, err.getvalue()

        code, err = ask('Review failed in kit/lib/ce_sample_demo.py; how should we proceed?')
        self.assertEqual(code, 0)
        self.assertIn('Telegram style:', err)
        self.assertIn('file path or line range', err)

        code, err = ask('Failure at ce_sample_demo.py:1459-1461; should we split?')
        self.assertEqual(code, 0)
        self.assertIn('file path or line range', err)

        code, err = ask('Browser send calls self._project(action=… how to continue?')
        self.assertEqual(code, 0)
        self.assertIn('cut mid-word', err)

        code, err = ask('Six fixes remain for #732 (demo send hand); split and retry?')
        self.assertEqual(code, 0)
        self.assertEqual(err, '')

        # Review-cap cards also run through the send-time style check when a summary leaks paths or line ranges.
        status = {
            'objective': 'issue-732', 'state': 'open', 'source': 'j3w1/os#732 demo live image send',
            'review_rounds': {'failed': 2, 'cap': 2},
            'open_required_findings': ['a3.1 kit/lib/ce_sample_demo.py:1459: Broken'],
        }
        self.review_cap(status, plain_summary='Broken in kit/lib/ce_sample_demo.py:1459-1461.\nNeeds another round.')
        self.assertIn('Telegram style:', self._last_review_cap_stderr)
        self.assertIn('file path or line range', self._last_review_cap_stderr)

    def test_native_verified_admission_retries_one_record_and_rejects_a_copied_wrong_pane(self):
        first, again = self.ask(), self.ask()
        self.assertEqual(first['request']['id'], again['request']['id'])
        self.assertEqual(len(self.requests.rows()), 1)
        with self.assertRaises(q.Refused):
            self.ask(sender=dict(ATTRIBUTION, pane='another:agent'))
        self.assertTrue(first['accepted'])
        self.assertEqual(first['request']['source']['supplied'], ATTRIBUTION)
        self.assertEqual(first['request']['source']['observed']['incarnationId'], 'native-incarnation-1')

    def test_ask_html_is_explicit_and_bound_to_the_same_reference_and_revision(self):
        from ce_dev import cli as public

        def admission(path, request, timeout):
            try:
                return self.service.internal(request, WHO, Peer())
            except q.Refused as error:
                return {'ok': False, 'message': str(error)}

        def ask(flags):
            question = '--Target Local & Staging?'
            if '--html' in flags:
                question = '<b>Choose a target</b>\n\n<b>TL;DR</b> ' + question
            with contextlib.redirect_stdout(io.StringIO()) as out:
                exit_code = public.run(['tasks', 'ask', '--json', '--option=--html', '--option', 'Staging',
                                        '--recommend', '1', *flags, '--', 'fixture', question])
            return exit_code, json.loads(out.getvalue())

        self.ask(reference='fixture', question='--Target Local & Staging?', options=['--html', 'Staging'], recommend=0)
        with patch.object(cli, 'exchange', side_effect=admission), patch.object(public, 'detect_role', return_value='dev'), \
                patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'],
                                        'ORCA_PANE_KEY': ATTRIBUTION['pane']}):
            code, first = ask([])
            self.assertEqual(code, 0)
            self.assertEqual(first['request']['question'], '--Target Local & Staging?')
            self.assertEqual(first['request']['options'][0], '--html')
            self.assertNotIn('html', first['request'])
            code, conflict = ask(['--html'])
            self.assertEqual(code, 3)
            self.assertIn('revision already names different content', conflict['message'])
            code, formatted = ask(['--html', '--revision', '2'])
            self.assertEqual(code, 0)
            row = formatted['request']
            self.assertIs(row['html'], True)
            self.assertEqual(row['logical'], first['request']['logical'])
            self.assertNotEqual(row['content'], first['request']['content'])
            self.assertEqual(ask(['--html', '--revision', '2']), (0, formatted))
            self.assertEqual(ask(['--revision', '2'])[0], 3)
        self.assertEqual(self.requests.get(first['request']['id'])['state'], 'superseded')
        self.assertEqual(self.requests.get(row['id'])['card']['status'], 'unsent')
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.card.claim', 'id': row['id']}, {'kind': 'relay'}, Peer())

    def test_markdown_pairs_convert_to_html_and_nothing_else_does(self):
        convert = q.markdown_to_owner_html
        self.assertEqual(convert('**Ship** the `fix` now'), '<b>Ship</b> the <code>fix</code> now')
        self.assertEqual(convert('`a **b** c`'), '<code>a **b** c</code>')
        self.assertEqual(convert('a & b > c **x**'), 'a & b > c <b>x</b>')
        for plain in ('Plain *italic* _text_ # head', 'Fish & chips <3'):
            self.assertIsNone(convert(plain))
        wire, visible = q.render_owner_html(convert('A & B **now** `x>y`'))
        self.assertEqual(wire, 'A &amp; B <b>now</b> <code>x&gt;y</code>')
        self.assertEqual(visible, 'A & B now x>y')

    def test_intraword_bold_never_changes_the_words_j3w1_reads(self):
        convert = q.markdown_to_owner_html
        for words in ('Compute 2**8 and 3**2', 'f(**opts) or g(**kw)', 'a/**/b/**', '2***x**', 'a**b**c'):
            with self.subTest(words=words):
                converted = convert(words)
                shown = words if converted is None else q.render_owner_html(converted)[1]
                self.assertEqual(shown, words)
                self.assertIsNone(converted)
        for words, expected in (('**x**.', '<b>x</b>.'), (' **x** ', ' <b>x</b> '), ('**bold**', '<b>bold</b>'),
                                ('Is **omctl** ready, **now**?', 'Is <b>omctl</b> ready, <b>now</b>?'),
                                ('see **/etc/hosts**', 'see <b>/etc/hosts</b>'), ('"**x**"', '"<b>x</b>"')):
            with self.subTest(words=words):
                self.assertEqual(convert(words), expected)

    def test_markdown_that_cannot_convert_exactly_is_sent_literally_never_refused(self):
        convert = q.markdown_to_owner_html
        for literal in ('**open only', 'one ` tick', '** spaced ** bold', 'tests/**/*.py', '```sh\nls\n```',
                        '``double``', '**a** <i>b</i>', 'tag <b>x</b> and `y`',
                        '**a**\n<blockquote expandable>details</blockquote>',
                        '<a title="**x**">', '<!-- **x** -->', '`x` and ' + 'y' * 2390):
            with self.subTest(literal=literal):
                self.assertIsNone(convert(literal))
        # Unbalanced markers beside a balanced pair stay literal; angle brackets in code are escaped.
        self.assertEqual(convert('**a** and ** b'), '<b>a</b> and ** b')
        self.assertEqual(convert('**`x`**'), '**<code>x</code>**')
        for code in ('Keep `List<String>`?', 'Is `x<y` and `a&b`?', '`<b>x</b>` and y', '`a</code>b`'):
            with self.subTest(code=code):
                converted = convert(code)
                if code == '`a</code>b`':
                    self.assertIsNone(converted)
                    continue
                wire, visible = q.render_owner_html(converted)
                self.assertEqual(visible, code.replace('`', ''))
                self.assertNotIn('<String>', wire)
        self.assertEqual(q.render_owner_html(convert('Keep `List<String>`?'))[0],
                         'Keep <code>List&lt;String&gt;</code>?')

    def test_cli_sends_converted_markdown_as_html_and_retries_idempotently(self):
        from ce_dev import cli as public

        def admission(path, request, timeout):
            try:
                return self.service.internal(request, WHO, Peer())
            except q.Refused as error:
                return {'ok': False, 'message': str(error)}

        def ask(question, *flags):
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    exit_code = public.run(['tasks', 'ask', '--json', '--option', 'Local', '--option', 'Staging',
                                            '--recommend', '1', *flags, '--', 'fixture', question])
                except SystemExit as stop:
                    exit_code = stop.code
            return exit_code, out.getvalue(), err.getvalue()

        with patch.object(cli, 'exchange', side_effect=admission), patch.object(public, 'detect_role', return_value='dev'), \
                patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'],
                                        'ORCA_PANE_KEY': ATTRIBUTION['pane']}):
            markdown_heading = '**Deployment**\n\n**TL;DR** '
            html_heading = '<b>Deployment</b>\n\n<b>TL;DR</b> '
            code, out, _ = ask(markdown_heading + 'Deploy **now** with `omctl`?')
            self.assertEqual(code, 0)
            row = json.loads(out)['request']
            self.assertIs(row['html'], True)
            self.assertEqual(row['question'], html_heading + 'Deploy <b>now</b> with <code>omctl</code>?')
            # The same words are the same record; the explicit tags are the identical content.
            again = ask(markdown_heading + 'Deploy **now** with `omctl`?')
            self.assertEqual(again[0], 0)
            self.assertEqual(json.loads(again[1])['request'], row)
            code, explicit, _ = ask(html_heading + 'Deploy <b>now</b> with <code>omctl</code>?', '--html')
            self.assertEqual(json.loads(explicit)['request']['id'], row['id'])
            self.assertEqual(len(self.requests.rows()), 1)
            code, out, _ = ask(markdown_heading + 'Deploy **now with `omctl`?', '--revision', '2')
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)['request']['question'], html_heading + 'Deploy **now with <code>omctl</code>?')
            literal = 'Deploy **now** with <b>raw</b>?'
            self.ask(reference='fixture', question=literal, revision='3', recommend=0)
            code, out, _ = ask(literal, '--revision', '3')
            self.assertEqual(code, 0)
            self.assertNotIn('html', json.loads(out)['request'])
            self.assertEqual(len(self.requests.rows()), 3)

    def test_tasks_ask_html_keeps_entity_spelling_literal(self):
        from ce_dev import cli as public

        calls = []

        def admission(path, request, timeout):
            calls.append(request)
            try:
                return self.service.internal(request, WHO, Peer())
            except q.Refused as error:
                return {'ok': False, 'message': str(error)}

        def ask(question, *flags, ref='fixture-938'):
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    exit_code = public.run(['tasks', 'ask', '--json', '--option', 'Yes', '--option', 'No',
                                            '--recommend', '1', *flags, '--', ref, question])
                except SystemExit as stop:
                    exit_code = stop.code
            return exit_code, out.getvalue(), err.getvalue()

        with patch.object(cli, 'exchange', side_effect=admission), patch.object(public, 'detect_role', return_value='dev'), \
                patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'],
                                        'ORCA_PANE_KEY': ATTRIBUTION['pane']}):
            heading = '<b>Check the text</b>\n\n<b>TL;DR</b> '
            visible_heading = 'Check the text\n\nTL;DR '
            for index, words in enumerate(('It couldn&#39;t finish #938 (Owner text standard)?',
                        'Use &quot;x&quot; for #938 (Owner text standard)?',
                        'Keep a &amp; b for #938 (Owner text standard)?',
                        'Check &#x27;ok&#x27; for #938 (Owner text standard)?')):
                with self.subTest(words=words):
                    code, out, _ = ask(heading + words, '--html', ref=f'entity-{index}')
                    self.assertEqual(code, 0)
                    saved = json.loads(out)['request']['question']
                    self.assertEqual(q.render_owner_html(saved), (heading + words.replace('&', '&amp;'),
                                                                 visible_heading + words))

            # Plain characters with --html are accepted and escaped for Telegram without decoding entities.
            plain_characters = heading + 'It couldn\'t use "x" & y?'
            code, out, _ = ask(plain_characters, '--html', ref='ok-938')
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)['request']['question'], plain_characters)

            # Without --html, Markdown containing an entity spelling stays literal.
            literal = 'Use **bold** with &quot;x&quot; literally?'
            self.ask(reference='lit-938', question=literal, options=['Yes', 'No'], recommend=0)
            code, out, _ = ask(literal, ref='lit-938')
            self.assertEqual(code, 0)
            row = json.loads(out)['request']
            self.assertIsNot(row.get('html'), True)
            self.assertEqual(row['question'], 'Use **bold** with &quot;x&quot; literally?')

    def test_tasks_ask_refuses_when_line_one_exceeds_heading_width(self):
        from ce_dev import cli as public

        def admission(path, request, timeout):
            try:
                return self.service.internal(request, WHO, Peer())
            except q.Refused as error:
                return {'ok': False, 'message': str(error)}

        def ask(question, *flags, ref='width-938'):
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    exit_code = public.run(['tasks', 'ask', '--json', '--option', 'Yes', '--option', 'No',
                                            '--recommend', '1', *flags, '--', ref, question])
                except SystemExit as stop:
                    exit_code = stop.code
            return exit_code, out.getvalue(), err.getvalue()

        with patch.object(cli, 'exchange', side_effect=admission), patch.object(public, 'detect_role', return_value='dev'), \
                patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'],
                                        'ORCA_PANE_KEY': ATTRIBUTION['pane']}):
            wide = 'This first line is definitely far too wide to fit inside a narrow Telegram card heading\n\nDetails.'
            code, out, err = ask(wide, ref='wide-938')
            self.assertEqual(code, 3)
            self.assertIn('268', json.loads(out)['message'])
            code, out, _ = ask('<b>Verification checks need attention</b> · dev', '--html', ref='wide-qualified')
            self.assertEqual(code, 3)
            self.assertIn('268', json.loads(out)['message'])
            self.assertEqual(self.requests.rows(), [])

            short = '🟡 <b>Deploy release?</b>\n\n<b>TL;DR</b> Ready on dev and edge.'
            code, out, err = ask(short, '--html', ref='short-938')
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)['ok'])
            self.assertNotIn('268', err)
            code, out, _ = ask('<b>Choose a target</b>\n\n<b>TL;DR</b> Would you prefer staging for this check?'
                               '\n\n<b>Local</b> is ready.', '--html', ref='inline-bold')
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)['ok'])

    def test_exact_existing_card_is_returned_without_formatting_or_waking(self):
        request = {'v': 1, 'op': 'owner.ask', 'reference': 'stored-html', 'sender': ATTRIBUTION,
                   'question': 'Use <b>local</b> as the target?', 'options': ['Local', 'Staging'], 'html': True}
        original = self.service.internal(request, WHO, Peer())['request']
        with patch.object(q, 'render_owner_html', side_effect=AssertionError('rendered stored question')), \
                patch.object(self.admin, 'relay') as wake:
            retry = self.service.internal(request, WHO, Peer())
            self.assertEqual(retry['request'], original)
            wake.assert_not_called()
        self.assertEqual(self.requests.rows(), [original])

    def test_all_bold_question_still_passes_the_length_check_and_returns_a_receipt(self):
        from ce_dev import cli as public
        sent = []

        def admission(path, request, timeout):
            sent.append(dict(request))
            return {'ok': True, 'request': {'id': 'oq-' + '1' * 24, 'question': request['question']}}

        with patch.object(cli, 'exchange', side_effect=admission), patch.object(public, 'detect_role', return_value='dev'), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = public.run(['tasks', 'ask', '--json', '--option', 'A', '--option', 'B', '--recommend', '1',
                               '--', 'fixture', '**question**'])
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), '')
        self.assertTrue(json.loads(out.getvalue())['ok'])
        self.assertEqual(sent[0]['question'], '<b>question</b>')
        self.assertIs(sent[0]['html'], True)
        # Fewer than ten typed characters is still refused, as before the conversion.
        with patch.object(cli, 'exchange', side_effect=admission), patch.object(public, 'detect_role', return_value='dev'), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as stop:
                public.run(['tasks', 'ask', '--json', '--option', 'A', '--option', 'B', '--recommend', '1',
                            '--', 'fixture', '**ok**'])
        self.assertEqual(stop.exception.code, 2)
        self.assertEqual(len(sent), 1)

    def test_converted_sign_in_prompt_keeps_the_protected_refusal_through_real_admission(self):
        from ce_dev import cli as public

        def admission(path, request, timeout):
            try:
                return self.service.internal(request, WHO, Peer())
            except q.Refused as error:
                return {'ok': False, 'message': str(error)}

        calls = []

        def ask(question, *flags):
            calls.append(question)
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    code = public.run(['tasks', 'ask', '--json', *flags, '--', f'fixture-{len(calls)}', question])
                except SystemExit as stop:
                    code = stop.code
            return code, out.getvalue(), err.getvalue()

        decisions = ['--decision-option', 'Recommended', 'Local fixture', '--decision-option', 'Slower', 'Shared staging',
                     '--recommend', '1']
        with patch.object(cli, 'exchange', side_effect=admission), patch.object(public, 'detect_role', return_value='dev'), \
                patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'],
                                        'ORCA_PANE_KEY': ATTRIBUTION['pane']}):
            for question in ('**Log in** to GitHub with the saved password', 'Please `login` to GitHub again.'):
                for flags in ((), tuple(decisions), ('--option', 'A', '--option', 'B')):
                    with self.subTest(question=question, flags=flags):
                        code, out, err = ask(question, *flags)
                        self.assertEqual(code, 3, (out, err))
                        self.assertIn('Use browser_login', json.loads(out)['message'])
                        self.assertEqual(err, '')
            # The typed-words checks still run on the typed text, and ordinary converted questions are unchanged.
            code, out, err = ask('<b>Sign</b> in to GitHub with the saved password', '--html')
            self.assertEqual((code, 'Use browser_login' in json.loads(out)['message']), (3, True))
            self.assertEqual(ask('**Todo**')[0], 2)
            self.assertEqual(ask('**Choose a fixture**\n\n**TL;DR** Which **fixture** now?',
                                 '--option', 'A', '--option', 'B', '--recommend', '1')[0], 0)
        self.assertEqual(len(self.requests.rows()), 1)

    def test_non_ascii_bold_converts_and_parenthesised_exponents_stay_literal(self):
        convert = q.markdown_to_owner_html
        for words, expected in (('请确认**这个**吗', '请确认<b>这个</b>吗'), ('Café **déjà** vu', 'Café <b>déjà</b> vu'),
                                ('(**required**) field', '(<b>required</b>) field')):
            with self.subTest(words=words):
                self.assertEqual(convert(words), expected)
        for words in ('call(**x) and dict(**a, **b)', '(1+r)**(-n) or (1+r)**(n)',
                      '--exclude **/node_modules,**/dist', 'a/**/b/** and 2**8'):
            with self.subTest(words=words):
                self.assertIsNone(convert(words))

    def test_markdown_retry_matches_a_literal_row_stored_before_conversion(self):
        from ce_dev import cli as public
        sent = []

        def admission(path, request, timeout):
            sent.append(dict(request))
            try:
                return self.service.internal(request, WHO, Peer())
            except q.Refused as error:
                return {'ok': False, 'message': str(error)}

        def ask(question, *flags):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                exit_code = public.run(['tasks', 'ask', '--json', *flags, '--', 'fixture', question])
            return exit_code, json.loads(out.getvalue())

        old = self.ask(reference='fixture', question='Deploy **now** with `omctl`?', recommend=0)['request']
        self.assertNotIn('html', old)
        with patch.object(cli, 'exchange', side_effect=admission), patch.object(public, 'detect_role', return_value='dev'), \
                patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'],
                                        'ORCA_PANE_KEY': ATTRIBUTION['pane']}):
            code, again = ask('Deploy **now** with `omctl`?', '--option', 'Local', '--option', 'Staging', '--recommend', '1')
            self.assertEqual((code, again['request']), (0, old))
            self.assertIs(sent[0]['html'], True)
            self.assertNotIn('html', sent[1])
            # Different words are still a different request, refused with its receipt.
            code, changed = ask('Deploy **later** with `omctl`?', '--option', 'Local', '--option', 'Staging', '--recommend', '1')
            self.assertEqual(code, 3)
            self.assertEqual(changed['message'], q.REVISION_CONFLICT)
        self.assertEqual(self.requests.rows(), [self.requests.get(old['id'])])

    def test_decision_option_cards_convert_markdown_too(self):
        from ce_dev import cli as public

        def admission(path, request, timeout):
            try:
                return self.service.internal(request, WHO, Peer())
            except q.Refused as error:
                return {'ok': False, 'message': str(error)}

        with patch.object(cli, 'exchange', side_effect=admission), patch.object(public, 'detect_role', return_value='dev'), \
                patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'],
                                        'ORCA_PANE_KEY': ATTRIBUTION['pane']}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = public.run(['tasks', 'ask', '--json', '--decision-option', 'Recommended', 'Local fixture',
                               '--decision-option', 'Slower', 'Shared staging', '--recommend', '1',
                               '--', 'fixture', '**Fixture**\n\n**TL;DR** Which **fixture** for `omctl`?'])
        self.assertEqual(code, 0)
        row = json.loads(out.getvalue())['request']
        self.assertIs(row['html'], True)
        self.assertEqual(row['question'], '<b>Fixture</b>\n\n<b>TL;DR</b> Which <b>fixture</b> for <code>omctl</code>?')
        self.assertEqual(row['option_labels'], ['Recommended', 'Slower'])

    def test_ask_treats_help_flags_after_separator_as_literal_references(self):
        from ce_dev import cli as public

        with patch.object(cli, 'exchange', return_value={'ok': True}) as exchange, \
                patch.object(public, 'detect_role', return_value='dev'), contextlib.redirect_stdout(io.StringIO()):
            for flag in ('--help', '-h'):
                with self.subTest(flag=flag):
                    self.assertEqual(public.run(['tasks', 'ask', '--json', '--option', 'Local', '--option', 'Staging',
                                                '--recommend', '1', '--', flag, 'Which fixture?']), 0)
                    self.assertEqual(exchange.call_args.args[1]['reference'], flag)

    def test_incomplete_ask_with_literal_help_flag_reports_missing_arguments(self):
        from ce_dev import cli as public

        with patch.object(cli, 'exchange') as exchange, patch.object(public, 'detect_role', return_value='dev'):
            for flag in ('--help', '-h'):
                with self.subTest(flag=flag), contextlib.redirect_stdout(io.StringIO()) as out, \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(public.run(['tasks', 'ask', '--', flag]), 2)
                    self.assertIn('Missing information: omctl tasks ask needs REFERENCE QUESTION', err.getvalue())
                    self.assertEqual(out.getvalue(), '')
            exchange.assert_not_called()

    def test_html_does_not_hide_a_protected_or_placeholder_question(self):
        for question, message in (('<b>Sign</b> in to the fixture.', 'Use browser_login'),
                                  ('<b>Todo</b>', 'specific question'), ('<b> </b>', 'bounded nonsecret text')):
            with self.subTest(question=question), self.assertRaisesRegex(q.Refused, message):
                self.ask(html=True, question=question)
        with self.assertRaisesRegex(q.Refused, 'HTML requires an ordinary owner question'):
            self.ask(html=True, reference=q.FOLD_START_REFERENCE)
        with self.assertRaisesRegex(q.Refused, 'Invalid HTML opt-in'):
            self.ask(html='true')
        self.assertEqual(self.requests.rows(), [])

    def test_reply_keeps_literal_argument_flags_while_allowing_explicit_html(self):
        from ce_dev import cli as public

        with patch.object(cli, 'exchange', return_value={'ok': True, 'state': 'queued'}) as exchange, \
                patch.object(public, 'detect_role', return_value='dev'), contextlib.redirect_stdout(io.StringIO()):
            for words, expected, mode in (
                (['fixture', '--html', '--json'], '--html', False),
                (['fixture', '--json', '--', '--html'], '--html', False),
                (['fixture', '--html', '--json', '--', '--html'], '--html', True),
                (['fixture', '--json', '--', '--help'], '--help', False),
                (['fixture', '--json', '--html', '<b>Fixture</b>'], '<b>Fixture</b>', True),
            ):
                with self.subTest(words=words):
                    self.assertEqual(public.run(['tasks', 'reply', *words]), 0)
                    req = exchange.call_args.args[1]
                    self.assertEqual(req['text'], expected)
                    self.assertEqual('html' in req, mode)

    def test_markdown_reply_retry_falls_back_to_a_literal_claim_stored_before_conversion(self):
        from ce_dev import cli as public
        conflict = {'ok': False, 'error': 'owner_request', 'message': q.REPLY_CONFLICT}
        replies = [conflict, {'ok': True, 'state': 'sent', 'message_id': 7}]
        with patch.object(cli, 'exchange', side_effect=replies) as exchange, \
                patch.object(public, 'detect_role', return_value='dev'), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(public.run(['tasks', 'reply', '--json', 'fixture', 'Use **local**']), 0)
        first, second = (call.args[1] for call in exchange.call_args_list)
        self.assertEqual((first['text'], first.get('html')), ('Use <b>local</b>', True))
        self.assertEqual(second['text'], 'Use **local**')
        self.assertNotIn('html', second)
        self.assertEqual(json.loads(out.getvalue())['state'], 'sent')
        # Other refusals, and conflicts with no conversion, are reported as they are.
        for words in (['fixture', 'Use local'], ['--html', 'fixture', 'Use <b>local</b>']):
            with self.subTest(words=words), patch.object(cli, 'exchange', return_value=conflict) as exchange, \
                    patch.object(public, 'detect_role', return_value='dev'), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(public.run(['tasks', 'reply', '--json', *words]), 3)
                self.assertEqual(exchange.call_count, 1)

    def test_ask_without_its_own_run_refuses_before_any_record_or_card_wake(self):
        original = self.native.orca
        for current in ({'runId': None}, {'run': {'id': 'run_other', 'coordinator_handle': 'term_other'}},
                        {'run': {'id': 'invalid', 'coordinator_handle': ATTRIBUTION['handle']}}):
            def orca(*args, **kw):
                if args == ('orchestration', 'run-current', '--from', ATTRIBUTION['handle']):
                    return {'ok': True, 'result': current}
                return original(*args, **kw)
            with self.subTest(current=current), patch.object(self.native, 'orca', side_effect=orca), \
                    patch.object(self.admin, 'relay') as relay:
                with self.assertRaisesRegex(q.Refused, 'orca orchestration run-use --id RUN'):
                    self.ask()
                self.assertEqual(self.requests.rows(), [])
                relay.assert_not_called()

    def test_lab_refusal_points_only_analyst_asks_to_dispatcher(self):
        lab = c.HOME / '.local' / 'share' / 'ce-dev-analysts'
        outside = 'The agent is outside the registered workspace roots.'
        dispatcher = ('Lab Analysts send questions and options to their dispatcher Run through Orca mail. '
                      'The dispatcher opens the owner card.')
        cases = (
            ('owner.ask', lab, dispatcher),
            ('owner.ask', lab / 'child', outside),
            ('owner.ask', self.base, outside),
            ('owner.close', lab, outside),
            ('owner.ack', lab, outside),
        )
        with patch.object(q, 'Service', return_value=self.service), patch.object(self.admin, 'relay') as relay:
            for op, path, message in cases:
                with self.subTest(op=op, path=path):
                    self.native.sender['worktreePath'] = str(path)
                    request = {'v': 1, 'op': op, 'sender': dict(ATTRIBUTION)}
                    with self.assertRaises(ce_admin.Refusal) as caught:
                        ce_admin.Admin.internal(self.admin, request, WHO, Peer())
                    self.assertEqual(ce_admin.internal_refusal(caught.exception, request),
                                     {'ok': False, 'error': 'owner_request', 'message': message})
            self.assertEqual(self.requests.rows(), [])
            relay.assert_not_called()

    def test_overlong_option_names_its_number_and_character_limit(self):
        at_limit = 'é' * 100
        with self.assertRaisesRegex(q.Refused, r'^Option 2 is too long\. The limit is 100 characters\.$'):
            self.ask(options=['Local', ' ' + at_limit + 'é '])
        self.assertEqual(self.requests.rows(), [])
        row = self.ask(options=['Local', ' ' + at_limit + ' '])['request']
        self.assertEqual(row['options'], ['Local', at_limit])

    def test_native_ask_requires_options_before_recording_or_waking_a_card(self):
        with patch.object(self.admin, 'relay') as relay:
            for options in ([], ['Approve']):
                with self.subTest(options=options), self.assertRaisesRegex(q.Refused, 'two to four'):
                    self.ask(question='Approve this change?', options=options)
            self.assertEqual(self.requests.rows(), [])
            relay.assert_not_called()

    def test_native_ask_refuses_empty_short_and_placeholder_questions(self):
        with patch.object(self.admin, 'relay') as relay:
            for question in ('', '  ', ' QUESTION ', 'REFERENCE', 'TODO', 'TBD', '123456789', '<REFERENCE>'):
                with self.subTest(question=question), self.assertRaises(q.Refused):
                    self.ask(question=question)
            self.assertEqual(self.requests.rows(), [])
            relay.assert_not_called()
        row = self.ask(question=' Use Local? ')['request']
        self.assertEqual(row['question'], 'Use Local?')

    def test_optionless_legacy_ask_replays_through_cli_without_waking_the_relay(self):
        answer = self.ask()
        row = answer['request']
        thread, source = row['thread'], row['source']
        legacy = self.requests.create(thread=thread, source=source, reference='legacy', question='Which fixture?',
                                      epoch=row['epoch'])

        def exchange(path, request, timeout):
            self.assertIs(request['readback'], True)
            return self.service.internal(request, WHO, Peer())

        with patch.object(self.admin, 'relay') as relay, patch.object(cli, 'exchange', side_effect=exchange), \
                patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'], 'ORCA_PANE_KEY': ATTRIBUTION['pane']}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(['ask', 'legacy', 'Which fixture?', '--readback', '--json']), 0)
            relay.assert_not_called()
        replayed = json.loads(out.getvalue())['request']
        self.assertEqual(replayed, legacy)

    def test_readback_cannot_admit_a_new_request(self):
        with patch.object(self.admin, 'relay') as relay:
            with self.assertRaisesRegex(q.Refused, 'two to four'):
                self.ask(options=[], readback=True)
            with self.assertRaisesRegex(q.Refused, 'existing request with no options'):
                self.ask(readback=True)
            self.assertEqual(self.requests.rows(), [])
            relay.assert_not_called()

    def test_secret_shaped_option_keeps_the_protected_input_refusal(self):
        secret_shaped = 'https://example.invalid/?' + 'token=' + 'fixture123'
        for option in (secret_shaped, 'Fixture ' * 13 + secret_shaped):
            with self.subTest(overlong=len(option) > 100):
                with self.assertRaises(q.Refused) as error:
                    self.ask(options=['Local', option])
                self.assertEqual(str(error.exception),
                                 'Expected bounded nonsecret text; use the existing protected input handler for secrets.')
                self.assertEqual(self.requests.rows(), [])

    def test_same_ask_reads_a_legacy_answer_without_a_run_and_without_waking_the_relay(self):
        row = fixtures.RequestCase.card(self, fixtures.RequestCase.create(self, 'fixture-selection', recommend=0))
        answered = fixtures.RequestCase.answer(self, row)
        original = self.native.orca
        def orca(*args, **kw):
            if args[:2] == ('orchestration', 'run-current'):
                return {'ok': True, 'result': {'runId': None}}
            return original(*args, **kw)
        def exchange(path, request, timeout):
            return self.service.internal(request, WHO, Peer())
        with patch.object(self.native, 'orca', side_effect=orca) as native, patch.object(self.admin, 'relay') as relay, \
                patch.object(cli, 'exchange', side_effect=exchange), patch.dict(os.environ, {
                    'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'], 'ORCA_PANE_KEY': ATTRIBUTION['pane']}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(['ask', 'fixture-selection', 'Which fixture?', '--option', 'Local',
                                       '--option', 'Staging', '--recommend', '1', '--json']), 0)
        request = json.loads(out.getvalue())['request']
        self.assertEqual(request, answered)
        self.assertFalse(any(call.args[:2] == ('orchestration', 'run-current') for call in native.call_args_list))
        self.assertEqual((request['id'], request['answer']), (row['id'], 'Local'))
        self.assertEqual(self.requests.rows(), [request])
        relay.assert_not_called()
        delivered = self.service.deliver(row['id'])
        self.assertEqual(delivered['delivery']['receipt']['to'], 'run:run_asker')

    def test_answer_waits_for_the_run_proved_at_admission(self):
        row = fixtures.RequestCase.card(self, self.ask()['request'])
        fixtures.RequestCase.answer(self, row)
        original = self.native.orca
        def rebound(*args, **kw):
            if args[:2] == ('orchestration', 'run-current'):
                return {'ok': True, 'result': {'run': {'id': 'run_rebound', 'coordinator_handle': ATTRIBUTION['handle']}}}
            return original(*args, **kw)
        with patch.object(self.native, 'orca', side_effect=rebound):
            pending = self.service.deliver(row['id'])
            self.assertEqual(pending['state'], 'answered')
            self.assertNotIn('attempted_at', pending['delivery'])
            self.assertEqual(self.ask()['request']['answer'], 'Local')
        self.assertFalse(any(kw.get('write') for _, kw in self.native.calls))
        delivered = self.service.deliver(row['id'])
        self.assertEqual(delivered['state'], 'delivered')
        self.assertEqual(delivered['delivery']['receipt']['to'], 'run:run_asker')

    def test_F4_initial_ask_with_a_moved_pane_reports_no_record_and_keeps_the_attribution_check(self):
        self.native.sender.update(tabId='moved-tab', leafId='moved-leaf')
        with self.assertRaisesRegex(q.Refused, 'pane changed since the agent started.*question was not recorded'):
            self.ask()
        self.assertEqual(self.requests.rows(), [])

    def test_peer_rechecked_after_native_read_and_before_record(self):
        peer = Peer()
        def ended():
            peer.checked += 1
            if peer.checked >= 2:
                raise ce_peer.Refusal('caller', 'synthetic connector exited')
        peer.check = ended
        with self.assertRaises(ce_peer.Refusal):
            self.service.internal({'v': 1, 'op': 'owner.ask', 'reference': 'one', 'question': 'Which?',
                                   'sender': ATTRIBUTION}, WHO, peer)
        self.assertEqual(self.requests.rows(), [])

    def test_caller_classification_uses_exact_kernel_uid_and_deployed_nested_orca_cgroup(self):
        facts = {'uids': [1234] * 4, 'no_new_privileges': 1,
                 'cgroup': '/ce.slice/ce-workloads.slice/orca-serve.service'}
        with patch.object(ce_peer, 'proc_facts', return_value=facts):
            self.assertEqual(q.caller_facts(1, 1234, owner_uid=1234)['who']['kind'], 'orca-question')
            with self.assertRaises(ce_peer.Refusal):
                q.caller_facts(1, 4321, owner_uid=1234)
            facts['cgroup'] += '-fake'
            self.assertEqual(q.caller_facts(1, 1234, owner_uid=1234)['who']['kind'], 'owner-question-view')

    def test_non_orca_owner_reads_only_the_inbox(self):
        who = {'kind': 'owner-question-view'}
        self.assertTrue(self.service.internal({'v': 1, 'op': 'owner.needs_you'}, who, Peer())['ok'])
        for op in ('owner.ask', 'owner.close', 'owner.ack', 'relay.command'):
            with self.assertRaises(q.Refused):
                self.service.internal({'v': 1, 'op': op}, who, Peer())

    def test_ask_before_setup_or_while_stopped_does_not_admit_or_contact_orca(self):
        for ready, state in ((False, {'setup': False, 'mode': 'normal'}),
                             (True, {'setup': True, 'mode': 'stopped'})):
            self.admin.ready = lambda: ready
            self.admin.state = lambda: state
            with self.assertRaises(q.Refused):
                self.ask()
            self.assertEqual(self.requests.rows(), [])
            self.assertEqual(self.native.calls, [])
            self.assertTrue(self.service.internal({'v': 1, 'op': 'owner.needs_you'}, WHO, Peer())['ok'])

    def test_relative_expiry_retries_keep_the_original_deadline(self):
        row = self.ask(expires_in_s=60)['request']
        self.now += 10
        again = self.ask(expires_in_s=60)['request']
        self.assertEqual(row['expires_at'], again['expires_at'])
        with self.assertRaises(q.Refused):
            self.ask(expires_in_s=120)

    def test_N1b_identical_reask_after_epoch_retirement_is_clearly_refused(self):
        self.admin.state = lambda: {'mode': 'normal', 'setup': True, 'epoch': 2}
        first = self.ask()['request']
        self.admin.state = lambda: {'mode': 'normal', 'setup': True, 'epoch': 4}
        self.service.internal({'v': 1, 'op': 'owner.cards'}, {'kind': 'relay'})
        with self.assertRaisesRegex(q.Refused, 'administration epoch.*new revision'):
            self.ask()
        self.assertEqual(self.requests.get(first['id'])['state'], 'superseded')
        fresh = self.ask(revision='2')
        self.assertTrue(fresh['accepted'])
        self.assertNotEqual(fresh['request']['id'], first['id'])
        self.assertEqual((fresh['request']['state'], fresh['request']['epoch']), ('open', 4))
        self.assertEqual([r['id'] for r in q.needs_you(self.requests.rows())], [fresh['request']['id']])

    def test_no_secrets_or_protected_kind_can_be_admitted(self):
        with self.assertRaises(q.Refused):
            self.ask(question='Use token ' + 'ghp_' + 'x' * 40)
        with self.assertRaises(ValueError):
            self.ask(kind='browser_code')
        self.assertEqual(self.requests.rows(), [])

    def test_cli_sends_attribution_and_keeps_one_reference_on_an_uncertain_reply(self):
        captures = []
        def exchange(path, request, timeout):
            captures.append(request)
            raise TimeoutError('synthetic lost acknowledgment')
        with patch.object(cli, 'exchange', side_effect=exchange), patch.dict(os.environ, {
                'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'], 'ORCA_PANE_KEY': ATTRIBUTION['pane']}), \
                contextlib.redirect_stdout(io.StringIO()) as printed:
            for _ in range(2):
                self.assertEqual(cli.main(['ask', 'target', '**Fixture**\n\n**TL;DR** Which fixture?', '--option', 'Local',
                                           '--option', 'Staging', '--recommend', '1', '--json']), 3)
        self.assertEqual(captures[0], captures[1])
        self.assertEqual(captures[0]['sender'], ATTRIBUTION)
        self.assertIn('no acceptance receipt', printed.getvalue())

    def test_C1_cli_needs_you_shows_latest_pending_and_unknown_delivery_reasons(self):
        row = self.ask()['request']
        self.requests.claim_card(row['id'])
        self.requests.bind_card(row['id'], nonce=row['card']['nonce'], message_id=10, owner=fixtures.OWNER)
        self.requests.answer(nonce=row['card']['nonce'], message_id=10, owner=fixtures.OWNER, chat=fixtures.OWNER,
                             source={'kind': 'telegram'}, option=0)
        for state, reason in (('answered', 'Orca did not prove a readable recipient identity; nothing new sent.'),
                              ('unknown', 'answer recorded; native turn start is unproved')):
            with self.subTest(state=state):
                self.requests.settle(row['id'], state, detail=reason)
                reply = self.service.internal({'v': 1, 'op': 'owner.needs_you'}, WHO, Peer())
                with patch.object(cli, 'exchange', return_value=reply), contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(cli.main(['needs-you']), 0)
                self.assertIn(state, out.getvalue())
                self.assertIn(reason, out.getvalue())
                self.assertIn(row['id'], out.getvalue())

    def test_real_unix_ingress_pins_connector_and_uses_existing_receive_contract(self):
        path = self.base / 'questions.sock'
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        listener.bind(str(path))
        os.chmod(path, 0o660)
        listener.listen(1)
        observed = []
        def server():
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(5)
                pinned = ce_peer.Peer(conn, lambda pid, uid: {'uid': uid, 'pid': pid})
                try:
                    raw, fds = ce_admin.receive_internal(conn, pinned, 4096)
                    observed.append((pinned.uid, json.loads(raw), fds))
                    conn.sendall(b'{"ok":true,"requests":[]}\n')
                finally:
                    pinned.close()
        thread = threading.Thread(target=server)
        thread.start()
        try:
            from ce_telegram_relay import exchange
            self.assertTrue(exchange(path, {'v': 1, 'op': 'owner.needs_you'}, timeout=5)['ok'])
            thread.join(5)
        finally:
            listener.close()
        self.assertFalse(thread.is_alive())
        self.assertEqual(observed, [(os.getuid(), {'v': 1, 'op': 'owner.needs_you'}, [])])

    def test_units_reuse_admission_without_changing_old_access_and_install_the_new_socket(self):
        import ce_install as install
        import ce_admin_activate as activate
        templates = support.ROOT / 'kit/templates'
        old = (templates / 'ce-gov-admission.socket').read_text()
        new = (templates / 'ce-owner-requests.socket').read_text()
        service = (templates / 'ce-gov-admission@.service').read_text()
        self.assertIn('SocketGroup=ce-admin\n', old)
        self.assertIn('SocketGroup=j3w1\n', new)
        self.assertIn('PassCredentials=yes', new)
        self.assertIn('CapabilityBoundingSet=CAP_DAC_READ_SEARCH\n', service)
        self.assertIn('PrivateNetwork=yes', service)
        # An accepting socket starts <socket>@N.service; Service= is not allowed there (4.6.9 clean install).
        self.assertNotIn('Service=', new)
        own = (templates / 'ce-owner-requests@.service').read_text()

        def section(text, name):
            return text.split('[' + name + ']\n', 1)[1].split('\n[', 1)[0]
        self.assertEqual(section(own, 'Service'), section(service, 'Service').replace(
            '# One admission request; authority comes from the pinned peer (ce_peer).\n',
            '# One request on owner-requests.sock: the same admission program, which dispatches by socket path;\n'
            '# authority comes from the pinned peer (ce_owner_requests.caller_facts).\n'),
            'the owner-request instance runs the admission program in exactly the admission sandbox')
        self.assertIn('ce-owner-requests.socket', activate.SOCKETS)
        documents = install.admin_documents(templates)
        self.assertIn('/etc/systemd/system/ce-owner-requests.socket', documents)
        self.assertEqual(documents['/etc/systemd/system/ce-owner-requests@.service'], own)
        self.assertIn('admin/owner-requests 0700 root root -', (templates / 'ce-admin.tmpfiles').read_text())

    def test_every_accepting_admin_socket_has_its_own_installed_instance_template(self):
        # The 4.6.9 candidate pointed Service= at another template: systemd ignores that for Accept=yes and
        # looks for <socket>@.service, so the socket never started. Every admin socket keeps that pairing.
        import ce_install as install
        templates = support.ROOT / 'kit/templates'
        sockets = [name for name in install.ADMIN_UNITS if name.endswith('.socket')]
        self.assertIn('ce-owner-requests.socket', sockets)
        for name in sockets:
            with self.subTest(socket=name):
                text = (templates / name).read_text()
                self.assertIn('Accept=yes\n', text)
                self.assertNotIn('Service=', text)
                instance = name[:-len('.socket')] + '@.service'
                self.assertTrue((templates / instance).is_file(), instance + ' is missing')
                self.assertIn(instance, install.ADMIN_UNITS)

    def _run_ask_cli(self, *argv):
        with patch.object(cli, 'exchange', return_value={'ok': True, 'request': {'id': 'oq-' + '1' * 24}}) as exchange, \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                code = cli.main(['ask', *argv])
            except SystemExit as stop:
                code = stop.code
        return code, out.getvalue(), err.getvalue(), exchange

    def test_ordinary_ask_refuses_option_count_outside_two_to_four(self):
        cases = (
            ([], 'two to four'),
            (['--option', 'Only one', '--recommend', '1'], 'Add the other choice'),
            (['--option', 'One', '--option', 'Two', '--option', 'Three', '--option', 'Four', '--option', 'Five',
              '--recommend', '1'], 'two to four'),
            (['--decision-option', 'Recommended', 'One', '--recommend', '1'], 'Add the other choice'),
            (['--decision-option', 'Recommended', 'One', '--decision-option', 'Slower', 'Two',
              '--decision-option', 'Safest', 'Three', '--decision-option', 'Risky', 'Four',
              '--decision-option', 'Slower', 'Five', '--recommend', '1'], 'two to four'),
        )
        for flags, pattern in cases:
            with self.subTest(flags=flags):
                code, _, err, exchange = self._run_ask_cli('fixture', 'Which target should we use?', *flags, '--json')
                self.assertEqual(code, 2)
                self.assertIn(pattern, err)
                exchange.assert_not_called()

    def test_ordinary_ask_refuses_option_over_100_chars_and_keeps_secret_refusal(self):
        at_limit = 'é' * 100
        code, _, err, exchange = self._run_ask_cli(
            'fixture', 'Which target should we use?', '--option', 'Local', '--option', ' ' + at_limit + 'é ',
            '--recommend', '1', '--json')
        self.assertEqual(code, 2)
        self.assertIn('Option 2 is too long. The limit is 100 characters.', err)
        exchange.assert_not_called()

        code, _, err, exchange = self._run_ask_cli(
            'fixture', 'Which target should we use?', '--option', 'Local', '--option', ' ' + at_limit + ' ',
            '--recommend', '1', '--json')
        self.assertEqual((code, err), (0, ''))
        exchange.assert_called_once()

        secret_overlong = 'Fixture ' * 13 + 'https://example.invalid/?token=fixture123'
        code, _, err, exchange = self._run_ask_cli(
            'fixture', 'Which target should we use?', '--option', 'Local', '--option', secret_overlong,
            '--recommend', '1', '--json')
        self.assertEqual(code, 2)
        self.assertIn('protected input handler for secrets', err)
        exchange.assert_not_called()

    def test_ordinary_ask_refuses_missing_recommend_and_preserves_fold_start_exact_shape(self):
        from ce_phone_cards import FOLD_START_OPTIONS, FOLD_START_PROMPTS, FOLD_START_REFERENCE

        for flags in (
            ['--option', 'Local', '--option', 'Staging'],
            ['--decision-option', 'Recommended', 'Local', '--decision-option', 'Slower', 'Staging'],
        ):
            with self.subTest(flags=flags):
                code, _, err, exchange = self._run_ask_cli('fixture', 'Which target should we use?', *flags, '--json')
                self.assertEqual(code, 2)
                self.assertIn('--recommend', err)
                exchange.assert_not_called()

        # Exact phone protected-input start shape passes without --recommend.
        rev = 'a1' * 16
        for prompt in FOLD_START_PROMPTS:
            with self.subTest(prompt=prompt):
                code, _, err, exchange = self._run_ask_cli(
                    FOLD_START_REFERENCE, prompt, '--option', FOLD_START_OPTIONS[0],
                    '--option', FOLD_START_OPTIONS[1], '--revision', rev, '--expires-in', '900', '--json')
                self.assertEqual((code, err), (0, ''))
                exchange.assert_called_once()
                self.assertNotIn('recommend', exchange.call_args.args[1])

        # Any prefix/variant outside the exact phone shape still requires --recommend.
        spoofs = (
            (FOLD_START_REFERENCE + '-extra', FOLD_START_PROMPTS[0], FOLD_START_OPTIONS, rev, '900'),
            (FOLD_START_REFERENCE, 'Start something else on phone?', FOLD_START_OPTIONS, rev, '900'),
            (FOLD_START_REFERENCE, FOLD_START_PROMPTS[0], ('Started', 'Later'), rev, '900'),
            (FOLD_START_REFERENCE, FOLD_START_PROMPTS[0], FOLD_START_OPTIONS, '1', '900'),
            (FOLD_START_REFERENCE, FOLD_START_PROMPTS[0], FOLD_START_OPTIONS, rev, '600'),
        )
        for ref, prompt, opts, revision, expires in spoofs:
            with self.subTest(ref=ref, prompt=prompt, opts=opts, revision=revision, expires=expires):
                code, _, err, exchange = self._run_ask_cli(
                    ref, prompt, '--option', opts[0], '--option', opts[1],
                    '--revision', revision, '--expires-in', expires, '--json')
                self.assertEqual(code, 2)
                self.assertIn('--recommend', err)
                exchange.assert_not_called()

    def test_ordinary_ask_refuses_markdown_bold_in_explicit_html(self):
        bad_html = (
            'Deploy **now** to staging?',
            '<b>Headline</b>\n\nUse **bold** here?',
            '<b>Headline</b>\n**Note:** pick a target.',
            'Pick (**required**) target now?',
            'Unclosed **bold heading here?',
            '<b>Keep</b>**bold** now?',
            '<b>Keep</b> __bold__ now?',
        )

        def admission(_socket, request, **kwargs):
            try:
                return self.service.internal(request, WHO, Peer())
            except q.Refused as error:
                return {'ok': False, 'error': 'owner_request', 'message': str(error)}

        env = {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'], 'ORCA_PANE_KEY': ATTRIBUTION['pane']}
        for question in bad_html:
            with self.subTest(bad=question), patch.dict(os.environ, env), \
                    patch.object(cli, 'exchange', side_effect=admission) as exchange, \
                    patch.object(self.admin, 'relay') as wake, contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as refused:
                    cli.main(['ask', 'fixture', question, '--html', '--option', 'Local', '--option', 'Staging',
                              '--recommend', '1', '--json'])
                self.assertEqual(refused.exception.code, 2)
                self.assertIn('Markdown ** or __ in --html', err.getvalue())
                exchange.assert_called_once()
                self.assertTrue(exchange.call_args.args[1]['retry_only'])
                self.assertEqual(self.requests.rows(), [])
                wake.assert_not_called()

        good_html = (
            '<b>Pick the quote fill</b>\n\nA: #e99499 → fill #2f1b1c, bar clearly rose\n'
            'B: #63b5a4 → fill #182b27, cooler contrast\n\n<b>Question:</b> which reads clearer?',
            '<b>Check</b> <code>**literal**</code> and <code>2**8</code>?',
            '<b>Run</b> tests/**/*.py with 2**8 iterations?',
        )
        for question in good_html:
            with self.subTest(good=question):
                code, _, err, exchange = self._run_ask_cli(
                    'fixture', question, '--html', '--option', 'Option A', '--option', 'Option B',
                    '--recommend', '1', '--json')
                self.assertEqual((code, err), (0, ''))
                exchange.assert_called_once()
                self.assertIs(exchange.call_args.args[1]['html'], True)

    def test_explicit_bold_historical_ask_returns_its_original_record(self):
        words = '<b>Check</b> Keep __value__ for staging?'
        request = {'v': 1, 'op': 'owner.ask', 'reference': 'old-bold', 'sender': ATTRIBUTION,
                   'question': words, 'options': ['Local', 'Staging'], 'html': True, 'recommend': 0}
        with patch.object(q, 'check_post_format'):
            original = self.service.internal(request, WHO, Peer())['request']
        env = {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'], 'ORCA_PANE_KEY': ATTRIBUTION['pane']}
        with patch.dict(os.environ, env), patch.object(self.admin, 'relay') as wake, \
                patch.object(cli, 'exchange', side_effect=lambda path, payload, **kw:
                             self.service.internal(payload, WHO, Peer())) as exchange, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(['ask', 'old-bold', words, '--html', '--option', 'Local',
                                       '--option', 'Staging', '--recommend', '1', '--json']), 0)
            self.assertEqual(json.loads(out.getvalue())['request'], original)
            exchange.assert_called_once()
            self.assertTrue(exchange.call_args.args[1]['retry_only'])
            wake.assert_not_called()
        self.assertEqual(self.requests.rows(), [original])

    def test_ordinary_ask_refuses_options_duplicating_builtin_or_reply_intent(self):
        bad_options = (
            'Request changes', 'Request a change', 'Request revisions', 'Request changes first',
            'Ask for changes', '✏️ Ask for changes', 'Ask for edits', 'Ask for changes instead',
            'Ask a question', 'Ask a question first', '❓ Ask a question first', 'Ask another question',
            'Ask for clarification', 'Have a question',
            'Reply', 'Reply…', 'Reply...', 'Reply for corrections', 'Reply with changes',
            'Reply with your own answer', 'Reply to this card', 'Type your own answer', 'Custom option',
            'Other', 'Other…', 'Other options', '🔄 Other options', 'Other choice',
            'Other (please specify)', 'Other — reply with details', 'More options', 'Another option',
            'Something else', 'Something different', 'Anything else', 'None of the above',
            'C: Other', '3) Request changes', 'D · Ask a question', 'Ｃ： Ｏｔｈｅｒ',
        )
        for option in bad_options:
            with self.subTest(option=option):
                code, _, err, exchange = self._run_ask_cli(
                    'fixture', 'Which target should we use?', '--option', 'Local', '--option', option,
                    '--recommend', '1', '--json')
                self.assertEqual(code, 2)
                self.assertIn('Option 2', err)
                self.assertIn('duplicates a built-in card action or reply intent', err)
                exchange.assert_not_called()

        # Applies to --decision-option too.
        code, _, err, exchange = self._run_ask_cli(
            'fixture', 'Which target should we use?',
            '--decision-option', 'Recommended', 'Local',
            '--decision-option', 'Slower', 'Request changes',
            '--recommend', '1', '--json')
        self.assertEqual(code, 2)
        self.assertIn('duplicates a built-in card action or reply intent', err)
        exchange.assert_not_called()

        # Legitimate domain options stay allowed.
        good_options = (
            'Approve', 'Decline', 'Apply changes', 'Revert changes', 'Keep the draft',
            'Use another branch', 'Other regions', 'Answer the question', 'A · #e99499 rose fill',
        )
        for option in good_options:
            with self.subTest(allowed=option):
                code, _, err, exchange = self._run_ask_cli(
                    'fixture', 'Which target should we use?', '--option', 'Local', '--option', option,
                    '--recommend', '1', '--json')
                self.assertEqual((code, err), (0, ''))
                exchange.assert_called_once()

    def test_ordinary_ask_refuses_star_or_recommended_marks_in_options_and_decision_metadata(self):
        marked_options = (
            '★ Local', 'Local ★', '☆ Local', '⭐ Local', '★ Recommended · Local',
            'Local (Recommended)', 'Local (recommended)', 'Local [Recommended]', 'Local（Recommended）',
            'Local（Ｒｅｃｏｍｍｅｎｄｅｄ）',
            'Local (Rec)', 'Local (rec.)', 'Local (Recommended choice)', 'Local (★ Recommended)',
            'Local *recommended*', 'Local **recommended**',
            'Local — Recommended', 'Local - recommended', 'Local · Recommended', 'Local, recommended',
            'Recommended: Local', 'Recommended - Local', 'Recommended · Local', 'Recommended',
            'Recommended option: Local',
        )
        for option in marked_options:
            with self.subTest(option=option):
                code, _, err, exchange = self._run_ask_cli(
                    'fixture', 'Which target should we use?', '--option', option, '--option', 'Staging',
                    '--recommend', '1', '--json')
                self.assertEqual(code, 2)
                self.assertIn('Option 1', err)
                self.assertIn('--recommend N', err)
                exchange.assert_not_called()

        # Applies to --decision-option text (including --exact-first) and malformed decision labels.
        decision_cases = (
            ['--decision-option', 'Recommended', '★ Local', '--decision-option', 'Slower', 'Staging', '--recommend', '1'],
            ['--decision-option', 'Recommended', 'Local (Recommended)', '--decision-option', 'Slower', 'Staging',
             '--recommend', '1'],
            ['--decision-option', 'Risky', '★ Switch now', '--decision-option', 'Recommended', 'Keep', '--recommend', '2'],
            ['--decision-option', 'Recommended', '★ Keep exact route', '--decision-option', 'Safest', 'Wait',
             '--exact-first', '--recommend', '1'],
            ['--decision-option', '★ Recommended', 'Local', '--decision-option', 'Slower', 'Staging', '--recommend', '1'],
            ['--decision-option', '(Recommended)', 'Local', '--decision-option', 'Slower', 'Staging', '--recommend', '1'],
            ['--decision-option', 'Recommended', 'Local', '--decision-option', 'Recommended', 'Staging', '--recommend', '1'],
        )
        for flags in decision_cases:
            with self.subTest(decision=flags):
                code, _, err, exchange = self._run_ask_cli('fixture', 'Which route should we use?', *flags, '--json')
                self.assertEqual(code, 2)
                self.assertTrue('--recommend' in err or 'Recommended' in err, err)
                exchange.assert_not_called()

        # Legitimate prose option and standard --decision-option Recommended matching --recommend stay allowed.
        code, _, err, exchange = self._run_ask_cli(
            'fixture', 'Which defaults should we use?', '--option', 'Apply recommended defaults', '--option', 'Customise',
            '--recommend', '1', '--json')
        self.assertEqual((code, err), (0, ''))
        exchange.assert_called_once()

        code, _, err, exchange = self._run_ask_cli(
            'fixture', 'Which route should we use?', '--decision-option', 'Recommended', 'Keep the route',
            '--decision-option', 'Risky', 'Switch now', '--recommend', '1', '--json')
        self.assertEqual((code, err), (0, ''))
        exchange.assert_called_once()

    def test_readback_and_protected_sign_in_keep_their_existing_flows(self):
        # --readback without options or --recommend still reaches admission (even with --html).
        code, _, err, exchange = self._run_ask_cli('legacy', 'Which **fixture**?', '--readback', '--html', '--json')
        self.assertEqual((code, err), (0, ''))
        self.assertIs(exchange.call_args.args[1]['readback'], True)

        # Sign-in prompt with --html/** or marked options still reaches admission for LOGIN_GUIDANCE.
        def admission(path, request, timeout):
            try:
                return self.service.internal(request, WHO, Peer())
            except q.Refused as error:
                return {'ok': False, 'message': str(error)}

        with patch.object(cli, 'exchange', side_effect=admission), \
                patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'],
                                        'ORCA_PANE_KEY': ATTRIBUTION['pane']}):
            for argv in (
                ['ask', 'login-html', '<b>Sign</b> in to **GitHub** with the saved password', '--html', '--json'],
                ['ask', 'login-star', 'Please sign in to GitHub', '--option', '★ Done', '--option', 'Cancel',
                 '--recommend', '1', '--json'],
            ):
                with self.subTest(argv=argv), contextlib.redirect_stdout(io.StringIO()) as out, \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    code = cli.main(argv)
                    self.assertEqual((code, err.getvalue()), (3, ''))
                    self.assertIn('Use browser_login', json.loads(out.getvalue())['message'])

    def test_cli_and_service_append_options_end_to_end_including_html_markdown_retry_and_decision_card(self):
        from ce_dev import cli as public

        def admission(path, request, timeout):
            try:
                return self.service.internal(request, WHO, Peer())
            except q.Refused as error:
                return {'ok': False, 'message': str(error)}

        def run_public(argv):
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    code = public.run(['tasks', 'ask', *argv])
                except SystemExit as stop:
                    code = stop.code
            return code, out.getvalue(), err.getvalue()

        def bind_formatted(row, message_id):
            self.requests.claim_card(row['id'], use_html=True)
            return self.requests.bind_card(row['id'], nonce=row['card']['nonce'], message_id=message_id,
                                           owner=fixtures.OWNER, destination_verified=True)

        with patch.object(cli, 'exchange', side_effect=admission), patch.object(public, 'detect_role', return_value='dev'), \
                patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'],
                                        'ORCA_PANE_KEY': ATTRIBUTION['pane']}):
            # 1. Plain Markdown card created, tapped, appended, and retried idempotently through the CLI.
            target_card = '**Choose a target**\n\n**TL;DR** Which target should we use?'
            code, out, err = run_public([
                'append-cli', target_card, '--option', 'Local', '--option', 'Staging',
                '--recommend', '1', '--json',
            ])
            self.assertEqual((code, err), (0, ''))
            created = bind_formatted(json.loads(out)['request'], 70)
            self.requests.record_other_options_tap(
                nonce=created['card']['nonce'], message_id=70, owner=fixtures.OWNER,
                source={'kind': 'telegram', 'update_id': 701, 'message_id': 70, 'date': fixtures.NOW},
            )
            with patch.object(self.admin, 'relay', return_value={'ok': True}) as relay:
                code, out, err = run_public([
                    'append-cli', target_card, '--revision', '1', '--append-options', '701',
                    '--option', 'Canary', '--option', 'Production', '--recommend', '2', '--json',
                ])
                self.assertEqual((code, err), (0, ''))
                appended = json.loads(out)['request']
                relay.assert_called_once_with({'v': 1, 'op': 'owner.requests.refresh'})
            self.assertEqual(appended['id'], created['id'])
            self.assertEqual(appended['options'], ['Local', 'Staging', 'Canary', 'Production'])
            self.assertEqual(appended['recommend'], 3)
            self.assertEqual(appended['content'], created['content'])

            # Human-readable output on exact idempotent retry does not duplicate options.
            code, text_out, err = run_public([
                'append-cli', target_card, '--revision', '1', '--append-options', '701',
                '--option', 'Canary', '--option', 'Production', '--recommend', '2',
            ])
            self.assertEqual((code, err), (0, ''))
            self.assertIn('appended options to the existing question card', text_out)

            # After owner answers, an exact lost retry reads back without waking the relay.
            fixtures.RequestCase.answer(self, appended, option=1, mid=70)
            with patch.object(self.admin, 'relay', return_value={'ok': True}) as relay:
                code, out, err = run_public([
                    'append-cli', target_card, '--revision', '1', '--append-options', '701',
                    '--option', 'Canary', '--option', 'Production', '--recommend', '2', '--json',
                ])
                self.assertEqual((code, err), (0, ''))
                replayed = json.loads(out)['request']
                self.assertEqual((replayed['state'], replayed['answer']), ('answered', 'Staging'))
                relay.assert_not_called()

            # 2. Pre-conversion literal Markdown card falls back cleanly on APPEND_CARD_MISMATCH.
            literal_question = 'Deploy **now** with `<b>omctl</b>`?'
            literal_card = fixtures.RequestCase.card(self, self.ask(
                reference='lit-md', question=literal_question, recommend=0)['request'], mid=71)
            self.assertNotIn('html', literal_card)
            self.requests.record_other_options_tap(
                nonce=literal_card['card']['nonce'], message_id=71, owner=fixtures.OWNER,
                source={'kind': 'telegram', 'update_id': 702, 'message_id': 71, 'date': fixtures.NOW},
            )
            append_args = [
                'lit-md', literal_question, '--revision', '1', '--append-options', '702',
                '--option', 'Canary', '--option', 'Prod', '--recommend', '1', '--json',
            ]
            code, out, err = run_public(append_args)
            self.assertEqual((code, err), (0, ''))
            lit_appended = json.loads(out)['request']
            self.assertNotIn('html', lit_appended)
            self.assertEqual(lit_appended['options'], ['Local', 'Staging', 'Canary', 'Prod'])
            self.assertEqual(lit_appended['recommend'], 2)
            code, out, err = run_public(append_args)
            self.assertEqual((code, err), (0, ''))
            self.assertEqual(json.loads(out)['request'], lit_appended)

            # 3. HTML card requires matching --html on append, and works when matched.
            html_draft = '<b>Choose a target</b>\n\n<b>TL;DR</b> Choose target for <code>omctl</code>?'
            code, out, err = run_public([
                'html-card', html_draft, '--html',
                '--option', 'Local', '--option', 'Staging', '--recommend', '1', '--json',
            ])
            self.assertEqual((code, err), (0, ''))
            html_raw = json.loads(out)['request']
            html_card = bind_formatted(html_raw, 72)
            self.requests.record_other_options_tap(
                nonce=html_card['card']['nonce'], message_id=72, owner=fixtures.OWNER,
                source={'kind': 'telegram', 'update_id': 703, 'message_id': 72, 'date': fixtures.NOW},
            )
            code, out, _ = run_public([
                'html-card', html_draft, '--append-options', '703',
                '--option', 'Canary', '--option', 'Prod', '--recommend', '1', '--json',
            ])
            self.assertEqual(code, 3)
            self.assertIn('does not match the existing card', json.loads(out)['message'])
            waiting = self.requests.get(html_card['id'])
            code, out, _ = run_public([
                'html-card', html_draft, '--html', '--append-options', '703',
                '--option', '[Canary](https://example.com)', '--option', 'Prod', '--recommend', '1', '--json',
            ])
            self.assertEqual(code, 3)
            self.assertIn('Markdown links', json.loads(out)['message'])
            self.assertEqual(self.requests.get(html_card['id']), waiting)
            code, out, err = run_public([
                'html-card', html_draft, '--html', '--append-options', '703',
                '--option', 'Canary', '--option', 'Prod', '--recommend', '1', '--json',
            ])
            self.assertEqual((code, err), (0, ''))
            self.assertEqual(json.loads(out)['request']['options'], ['Local', 'Staging', 'Canary', 'Prod'])

            # 4. --decision-option + --exact-first card accepts plain --option append without labels.
            exact = 'I authorize Codex to review the exact candidate while Gemini is unavailable.'
            route_draft = '**Choose a route**\n\n**TL;DR** Which route should we use?'
            code, out, err = run_public([
                'dec-card', route_draft, '--decision-option', 'Recommended', exact,
                '--decision-option', 'Risky', 'Switch now', '--exact-first', '--recommend', '1', '--json',
            ])
            self.assertEqual((code, err), (0, ''))
            dec_card = bind_formatted(json.loads(out)['request'], 73)
            self.requests.record_other_options_tap(
                nonce=dec_card['card']['nonce'], message_id=73, owner=fixtures.OWNER,
                source={'kind': 'telegram', 'update_id': 704, 'message_id': 73, 'date': fixtures.NOW},
            )
            code, out, err = run_public([
                'dec-card', route_draft, '--revision', '1', '--append-options', '704',
                '--option', 'Wait for Gemini', '--option', 'Split the work', '--recommend', '2', '--json',
            ])
            self.assertEqual((code, err), (0, ''))
            dec_appended = json.loads(out)['request']
            self.assertEqual(dec_appended['options'], [exact, 'Switch now', 'Wait for Gemini', 'Split the work'])
            self.assertEqual(dec_appended['option_labels'], ['Recommended', 'Risky', '', ''])
            self.assertEqual(dec_appended['recommend'], 3)

        # Lost socket receipt gives exact append retry guidance.
        with patch.object(cli, 'exchange', side_effect=TimeoutError('lost')), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = cli.main([
                'ask', 'append-cli', target_card, '--append-options', '701',
                '--option', 'Canary', '--option', 'Prod', '--recommend', '1', '--json',
            ])
        self.assertEqual(code, 3)
        self.assertIn('--append-options and options', json.loads(out.getvalue())['message'])

    def test_service_append_options_rejects_wrong_asker_stopped_epoch_stale_conflict_closed_and_bad_payloads(self):
        self.admin.state = lambda: {'mode': 'normal', 'setup': True, 'epoch': 2}
        row = fixtures.RequestCase.card(self, self.ask(recommend=0)['request'], mid=80)
        self.requests.record_other_options_tap(
            nonce=row['card']['nonce'], message_id=80, owner=fixtures.OWNER,
            source={'kind': 'telegram', 'update_id': 800, 'message_id': 80, 'date': fixtures.NOW}, epoch=2,
        )

        def call_append(**kw):
            req = {'v': 1, 'op': 'owner.ask', 'reference': 'fixture-selection', 'question': 'Which fixture?',
                   'options': ['Canary', 'Production'], 'recommend': 0, 'revision': '1',
                   'append_options': 800, 'sender': dict(ATTRIBUTION), **kw}
            return self.service.internal(req, WHO, Peer())

        # Service-boundary payload validation (bypassing CLI).
        bad_payloads = (
            {'append_options': 0},
            {'append_options': -5},
            {'append_options': '800'},
            {'append_options': True},
            {'readback': True},
            {'expires_in_s': 600},
            {'option_labels': ['Recommended', 'Slower']},
            {'options': []},
            {'options': ['Only one']},
            {'options': ['One', 'Two', 'Three', 'Four', 'Five']},
            {'options': ['Canary', 'x' * 101]},
            {'options': ['Canary', 'Other options']},
            {'options': ['Canary', '★ Production']},
            {'options': ['Canary', 'canary']},
            {'options': ['Local', 'Canary']},
            {'recommend': None},
            {'recommend': 2},
            {'recommend': -1},
            {'append_options': 799},
            {'question': 'Different question text?'},
            {'html': True},
        )
        with patch.object(self.admin, 'relay') as relay:
            for overrides in bad_payloads:
                with self.subTest(overrides=overrides), self.assertRaises(q.Refused):
                    call_append(**overrides)
            relay.assert_not_called()

        # Wrong asker (incarnation / pane), stopped admin, changed epoch, and peer check failure under lock.
        with patch.dict(self.native.sender, incarnationId='other-incarnation'), self.assertRaises(q.Refused):
            call_append()
        with patch.dict(self.native.sender, tabId='moved-tab'), self.assertRaises(q.Refused):
            call_append()
        self.admin.state = lambda: {'mode': 'stopped', 'setup': True, 'epoch': 2}
        with self.assertRaises(q.Unavailable):
            call_append()
        self.admin.state = lambda: {'mode': 'normal', 'setup': True, 'epoch': 3}
        with self.assertRaisesRegex(q.Refused, 'administration epoch'):
            call_append()
        self.admin.state = lambda: {'mode': 'normal', 'setup': True, 'epoch': 2}
        peer = Peer()
        def fail_second():
            peer.checked += 1
            if peer.checked >= 3:
                raise ce_peer.Refusal('caller', 'connector exited before write')
        peer.check = fail_second
        with self.assertRaises(ce_peer.Refusal):
            self.service.internal({
                'v': 1, 'op': 'owner.ask', 'reference': 'fixture-selection', 'question': 'Which fixture?',
                'options': ['Canary', 'Production'], 'recommend': 0, 'revision': '1',
                'append_options': 800, 'sender': dict(ATTRIBUTION),
            }, WHO, peer)
        self.assertEqual(self.requests.get(row['id'])['options'], ['Local', 'Staging'])

        # Closed card cannot be appended to.
        self.requests.retire(row['id'], 'closed')
        with self.assertRaisesRegex(q.Refused, 'already closed'):
            call_append()
        self.assertEqual(self.requests.get(row['id'])['options'], ['Local', 'Staging'])

    def test_cli_append_options_validation_and_never_echoes_protected_input(self):
        from ce_phone_cards import FOLD_START_OPTIONS, FOLD_START_PROMPTS, FOLD_START_REFERENCE

        secret_token = 'ghp_' + 'S' * 40
        secret_url = 'https://example.invalid/?token=fixture123'
        invalid_cli_cases = (
            (['fixture', 'Which target should we use?', '--append-options', '0',
              '--option', 'Canary', '--option', 'Prod', '--recommend', '1', '--json'], 'positive Telegram update ID'),
            (['fixture', 'Which target should we use?', '--append-options', '-5',
              '--option', 'Canary', '--option', 'Prod', '--recommend', '1', '--json'], 'positive Telegram update ID'),
            (['fixture', 'Which target should we use?', '--append-options', 'abc',
              '--option', 'Canary', '--option', 'Prod', '--recommend', '1', '--json'], 'positive Telegram update ID'),
            (['fixture', 'Which target should we use?', '--append-options', '110',
              '--decision-option', 'Recommended', 'Canary', '--decision-option', 'Slower', 'Prod',
              '--recommend', '1', '--json'], 'without --decision-option'),
            (['fixture', 'Which target should we use?', '--append-options', '110', '--readback', '--json'],
             'cannot be combined with --readback'),
            (['fixture', 'Which target should we use?', '--append-options', '110', '--expires-in', '600',
              '--option', 'Canary', '--option', 'Prod', '--recommend', '1', '--json'], 'cannot change --expires-in'),
            (['fixture', 'Which target should we use?', '--append-options', '110',
              '--option', 'Only one', '--recommend', '1', '--json'], 'Add the other choice'),
            (['fixture', 'Which target should we use?', '--append-options', '110',
              '--option', 'A', '--option', 'B', '--option', 'C', '--option', 'D', '--option', 'E',
              '--recommend', '1', '--json'], 'two to four'),
            (['fixture', 'Which target should we use?', '--append-options', '110',
              '--option', 'Canary', '--option', 'canary', '--recommend', '1', '--json'], 'distinct'),
            (['fixture', 'Which target should we use?', '--append-options', '110',
              '--option', 'Canary', '--option', 'x' * 101, '--recommend', '1', '--json'], '100 characters'),
            (['fixture', 'Which target should we use?', '--append-options', '110',
              '--option', 'Canary', '--option', 'Other options', '--recommend', '1', '--json'],
             'duplicates a built-in card action or reply intent'),
            (['fixture', 'Which target should we use?', '--append-options', '110',
              '--option', '★ Canary', '--option', 'Prod', '--recommend', '1', '--json'], '--recommend N'),
            (['fixture', 'Which target should we use?', '--append-options', '110',
              '--option', 'Canary', '--option', 'Prod', '--json'], '--recommend N'),
            (['fixture', 'Which target should we use?', '--append-options', '110',
              '--option', 'Canary', '--option', 'Prod', '--recommend', '3', '--json'], '--recommend'),
            ([FOLD_START_REFERENCE, FOLD_START_PROMPTS[0], '--revision', 'a1' * 16, '--append-options', '110',
              '--option', FOLD_START_OPTIONS[0], '--option', FOLD_START_OPTIONS[1], '--json'], '--recommend N'),
        )
        for argv, pattern in invalid_cli_cases:
            with self.subTest(argv=argv):
                code, _, err, exchange = self._run_ask_cli(*argv)
                self.assertEqual(code, 2)
                self.assertIn(pattern, err)
                exchange.assert_not_called()

        # Protected inputs in any field fail cleanly without echoing the secret.
        secret_cases = (
            (['fixture', 'Which target should we use?', '--append-options', secret_token,
              '--option', 'Canary', '--option', 'Prod', '--recommend', '1', '--json'], secret_token),
            (['fixture', 'Which target should we use?', '--append-options', '110',
              '--option', secret_token, '--option', 'Prod', '--recommend', '1', '--json'], secret_token),
            (['fixture', 'Which target should we use?', '--append-options', '110',
              '--option', 'Canary', '--option', secret_url, '--recommend', '1', '--json'], secret_url),
            (['fixture', 'Which target should we use?', '--append-options', '110',
              '--option', 'Canary', '--option', 'Prod', '--recommend', secret_token, '--json'], secret_token),
            ([secret_token, 'Which target should we use?', '--append-options', '110',
              '--option', 'Canary', '--option', 'Prod', '--recommend', '1', '--json'], secret_token),
            (['fixture', 'Use ' + secret_token + ' now?', '--append-options', '110',
              '--option', 'Canary', '--option', 'Prod', '--recommend', '1', '--json'], secret_token),
            (['fixture', 'Which target should we use?', '--revision', secret_token, '--append-options', '110',
              '--option', 'Canary', '--option', 'Prod', '--recommend', '1', '--json'], secret_token),
        )
        for argv, secret in secret_cases:
            with self.subTest(argv=argv):
                code, out, err, exchange = self._run_ask_cli(*argv)
                self.assertEqual(code, 2)
                self.assertNotIn(secret, out)
                self.assertNotIn(secret, err)
                exchange.assert_not_called()

        # Sign-in prompt with --append-options still hits admission and returns LOGIN_GUIDANCE.
        def admission(path, request, timeout):
            try:
                return self.service.internal(request, WHO, Peer())
            except q.Refused as error:
                return {'ok': False, 'message': str(error)}

        with patch.object(cli, 'exchange', side_effect=admission), \
                patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'],
                                        'ORCA_PANE_KEY': ATTRIBUTION['pane']}), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.main([
                'ask', 'login-append', 'Please sign in to GitHub', '--append-options', '110',
                '--option', 'Canary', '--option', 'Prod', '--recommend', '1', '--json',
            ])
        self.assertEqual((code, err.getvalue()), (3, ''))
        self.assertIn('Use browser_login', json.loads(out.getvalue())['message'])

    def test_tasks_ask_accepts_ordered_typed_parts_and_refuses_invalid_parts(self):
        captured = []

        def fake_send(path, request, timeout):
            captured.append(request)
            return {'ok': True, 'request': {'id': 'oq-parts', 'state': 'open',
                                            'thread': {'project': 'fixture', 'task': 'task'}}}

        with patch.object(cli, 'exchange', side_effect=fake_send), \
                patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'],
                                        'ORCA_PANE_KEY': ATTRIBUTION['pane']}), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.main([
                'ask', 'ordered-parts', 'Approve the rollout?',
                '--option', 'Approve now', '--option', 'Hold', '--recommend', '1',
                '--instruction', 'Confirm the card on Telegram.',
                '--command', 'on dev, in your own SSH shell|echo hi\\ ',
                '--command', 'on dev, in your own SSH shell|rg run_tests tests',
                '--command', 'on dev, in your own SSH shell|API_TOKEN="$TOKEN" ./check',
                '--command', 'in Telegram|DRAINED',
                '--prompt', 'Director tab|Check the post-install status. ',
                '--instruction', 'Let the lead know when done.',
                '--json',
            ])
        self.assertEqual((code, err.getvalue()), (0, ''))
        self.assertEqual(captured[-1]['parts'], [
            {'kind': 'instruction', 'text': 'Confirm the card on Telegram.'},
            {'kind': 'command', 'where': 'on dev, in your own SSH shell', 'text': 'echo hi\\ '},
            {'kind': 'command', 'where': 'on dev, in your own SSH shell', 'text': 'rg run_tests tests'},
            {'kind': 'command', 'where': 'on dev, in your own SSH shell', 'text': 'API_TOKEN="$TOKEN" ./check'},
            {'kind': 'command', 'where': 'in Telegram', 'text': 'DRAINED'},
            {'kind': 'prompt', 'to': 'Director tab', 'text': 'Check the post-install status. '},
            {'kind': 'instruction', 'text': 'Let the lead know when done.'},
        ])

        bad_cases = (
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--command', '|sudo systemctl reboot'], '--instruction'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--command', 'on dev|Approve it on Telegram.'], 'prose'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--command', 'on dev|A reboot is needed'], 'prose'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--command', 'on dev|I will approve it'], 'prose'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--command', 'on dev|Approve\nit on Telegram'], 'prose'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--instruction', 'Authorization: Bearer abcdef1234567890'], 'protected input handler for secrets'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--instruction', 'Run with password=Hunter2!x'], 'protected input handler for secrets'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--instruction', 'Pair orca%3a%2f%2fpair/abc12345'], 'protected input handler for secrets'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--command', 'Authorization: Bearer abcdef1234567890|git status --short'],
             'protected input handler for secrets'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--prompt', 'Authorization: Bearer abcdef1234567890|Check status.'],
             'protected input handler for secrets'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--prompt', 'Director tab|Token ghp_' + 'a' * 36], 'protected input handler for secrets'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--command', "on dev|rg -n 'Authorization: Bearer [[:alnum:]_-]+' tests"],
             'protected input handler for secrets'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--command', 'on dev|rg -n "Authorization: Bearer [A-Za-z0-9_-]+" tests'],
             'protected input handler for secrets'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--command', "on dev|rg -n 'Authorization: Bearer [[:alnum:]_-]+' tests && curl -H 'Authorization: Bearer abcdef1234567890' https://example.com"],
             'protected input handler for secrets'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--command', "on dev|rg -n 'Authorization: Bearer [realSecret12345]+' tests"],
             'protected input handler for secrets'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--command', 'on dev\u2028line 2|ls'], 'one line of 1 to 200'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--command', '   ' + 'a' * 198 + '   |ls'], 'one line of 1 to 200'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--prompt', '|Check the release'], 'TO'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--instruction', 'x' * 1500, '--instruction', 'y' * 1000], '2400-character card limit'),
            (['ordered-parts', '\U0001f680' * 1100, '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--instruction', '\U0001f680' * 1000], '2400-character card limit'),
            (['ordered-parts', 'Approve the rollout?', '--append-options', '110', '--option', 'A', '--option', 'B',
              '--recommend', '1', '--instruction', 'Extra'], 'cannot change parts'),
            (['ordered-parts', 'Approve the rollout?', '--readback', '--instruction', 'Extra'], 'no options or parts'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--command', '\ufeff|git status --short'], '--instruction'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--command', ' \ufeff\u3000 |git status --short'], '--instruction'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--command', 'on dev|\ufeff'], 'copyable text'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--command', 'on dev|\u00a0\u202f'], 'copyable text'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--prompt', '\ufeff|Check status.'], 'TO'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--prompt', 'Director tab|\ufeff'], 'copyable text'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--instruction', '\ufeff'], 'non-control text'),
            (['ordered-parts', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
              '--instruction', '\x85'], 'non-control text'),
        )
        for argv, expected in bad_cases:
            with self.subTest(argv=argv):
                code, _out, err_txt, exchange = self._run_ask_cli(*argv)
                self.assertEqual(code, 2)
                self.assertIn(expected, err_txt)
                exchange.assert_not_called()

        # Multiline shell command, ordinary paths, escaped search regexes, shell variable refs and
        # encoded non-pairing strings accepted by existing credential_literals remain accepted via CLI.
        from ce_redact import credential_literals

        for sample in (
            'Run with password%3DHunter2%21x',
            'Authorization&#58; Bearer abcdef1234567890',
            r"rg -n 'Authorization\: Bearer [[:alnum:]_-]+' tests",
        ):
            self.assertEqual(credential_literals(sample), [], sample)
        code, _out, err_txt, exchange = self._run_ask_cli(
            'multiline-ok', 'Approve the rollout?', '--option', 'Yes', '--option', 'No', '--recommend', '1',
            '--command', 'on dev|cd /home/j3w1/dev/os\ngit status --short',
            '--command', 'on dev|rg -n "token|password" /home/j3w1/dev/os/tests',
            '--command', r"on dev|rg -n 'Authorization\: Bearer [[:alnum:]_-]+' tests",
            '--command', 'on dev|API_TOKEN="$TOKEN" ./check',
            '--instruction', 'Run with password%3DHunter2%21x',
            '--prompt', 'Director tab|Authorization&#58; Bearer abcdef1234567890', '--json',
        )
        self.assertEqual((code, err_txt), (0, ''))
        exchange.assert_called_once()


class PriorAnswerLookupTests(unittest.TestCase):
    setUp = fixtures.RequestCase.setUp

    def _run_cli(self, argv):
        from ce_dev import cli as public

        reference, question, *flags = argv
        draft = '<b>Follow-up question</b>\n\n<b>TL;DR</b> ' + question
        out, err = io.StringIO(), io.StringIO()
        env = {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'], 'ORCA_PANE_KEY': ATTRIBUTION['pane']}
        with patch.object(public, 'detect_role', return_value='dev'), \
                patch.dict(os.environ, env, clear=False), \
                patch.object(cli, 'exchange', side_effect=lambda _sock, req, timeout=30: self.service.internal(req, WHO, Peer())), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = public.run(['tasks', 'ask', reference, draft, '--html', *flags])
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 2
        return code, out.getvalue(), err.getvalue()

    def _s002_ingress(self):
        return [{
            'update_id': 250260500,
            'kind': 'message',
            'message_id': 8801,
            'date': fixtures.NOW - 3600,
            'recorded': fixtures.NOW - 3600,
            'forwarded': False,
            'via_bot': False,
            'owner_words': 'Add project S042, project name and expected sample direct chat both Example Test Team',
        }]

    def test_s002_replay_shows_earlier_telegram_words_and_still_sends_card(self):
        self.service.ingress_reader = self._s002_ingress
        with patch.object(self.admin, 'relay', return_value={'ok': True}) as relay:
            code, out, err = self._run_cli([
                'demo-contact', 'What is the sample direct chat for project S042?',
                '--option', 'Provide sample contact', '--option', 'Skip project S042', '--recommend', '1',
            ])
        self.assertEqual((code, err), (0, ''))
        self.assertIn('Add project S042, project name and expected sample direct chat both Example Test Team', out)
        self.assertIn('Telegram message (update 250260500)', out)
        self.assertIn('card still created', out)
        self.assertEqual(len(self.requests.rows()), 1)
        relay.assert_called_once()

        # JSON output on a new S042 advisory match also carries earlier_answers verbatim and sends the card.
        code_j, out_j, err_j = self._run_cli([
            'demo-contact-2', 'Confirm sample direct chat for project S042?',
            '--option', 'Provide sample contact', '--option', 'Skip project S042', '--recommend', '1', '--json',
        ])
        self.assertEqual((code_j, err_j), (0, ''))
        payload = json.loads(out_j)
        self.assertTrue(payload['ok'])
        self.assertEqual(len(payload['earlier_answers']), 1)
        hit = payload['earlier_answers'][0]
        self.assertEqual(hit['answer'], 'Add project S042, project name and expected sample direct chat both Example Test Team')
        self.assertEqual(hit['source'], 'Telegram message (update 250260500)')
        self.assertEqual(hit['match_strength'], 'advisory')
        self.assertTrue(hit['time'])
        self.assertIn('store:S042', hit['matched_keys'])
        shown = payload['request']['prior_answers_shown']
        self.assertFalse(shown['override'])
        self.assertEqual(shown['count'], 1)
        self.assertEqual(shown['sources'][0]['match_strength'], 'advisory')

    def test_unrelated_question_does_not_match_and_creates_card(self):
        self.service.ingress_reader = self._s002_ingress
        code, out, err = self._run_cli([
            'nginx-reload', 'Should we reload the preview proxy now?',
            '--option', 'Local', '--option', 'Staging', '--recommend', '1', '--json',
        ])
        self.assertEqual((code, err), (0, ''))
        payload = json.loads(out)
        self.assertTrue(payload['ok'])
        self.assertEqual(len(self.requests.rows()), 1)
        self.assertNotIn('earlier_answers', payload)
        self.assertNotIn('prior_answers_shown', payload['request'])

    def _replace_an_open_card(self, send_first):
        flags = ['--option', 'Local', '--option', 'Staging', '--recommend', '1']
        with patch.object(self.admin, 'relay', return_value={'ok': True}):
            code, out, err = self._run_cli(['lead-question', 'Which preview target do we use?', *flags, '--json'])
            first = json.loads(out)
            self.assertEqual((code, err), (0, ''))
            self.assertNotIn('replaced_warning', first)
            old = first['request']
            if send_first:
                self.requests.claim_card(old['id'], use_html=True)
                self.requests.bind_card(old['id'], nonce=old['card']['nonce'], message_id=71, owner=7)
            second = ['lead-question', 'Should we reload the preview proxy now?', *flags, '--revision', '2']
            code, text, err = self._run_cli(second)
            self.assertEqual((code, err), (0, ''))
            code, out, err = self._run_cli([*second, '--json'])     # a retry after a lost reply says it again
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(self.requests.get(old['id'])['state'], 'superseded')
        warning = json.loads(out)['replaced_warning']
        self.assertIn(old['id'], warning)
        self.assertIn(warning, text)
        return warning

    def test_a_card_reset_for_a_resend_keeps_what_its_first_attempt_proved(self):
        parts = {'state': 'refused', 'message_ids': [71]}
        self.admin.state = lambda: {'mode': 'normal', 'setup': True, 'epoch': 1}
        for number, (first, again, words) in enumerate((
                ({'status': 'unknown', 'send_failure': 'destination'}, None, 'is not known'),
                ({'message_id': 71, 'owner': 7, 'parts': parts, 'destination_verified': True}, None, 'had been sent'),
                ({'message_id': 71, 'owner': 7, 'parts': parts, 'destination_verified': True},
                 {'status': 'refused', 'send_failure': 429}, 'had been sent'),
                ({'status': 'refused', 'send_failure': 429}, None, 'had not been sent'))):
            with self.subTest(first=first, again=again), patch.object(self.admin, 'relay', return_value={'ok': True}):
                ask = [f'lead-question-{number}', 'Which preview target do we use?',
                       '--option', 'Local', '--option', 'Staging', '--recommend', '1', '--json']
                old = json.loads(self._run_cli(ask)[1])['request']
                self.requests.claim_card(old['id'], use_html=True)
                self.requests.bind_card(old['id'], nonce=old['card']['nonce'], **first)
                retried = self.requests.retry_undelivered_card(old['id'], epoch=old['epoch'], now=self.requests.clock())
                self.assertEqual(retried['status'], 'retried')
                if again:
                    self.requests.claim_card(old['id'], use_html=True)
                    self.requests.bind_card(old['id'], nonce=retried['row']['card']['nonce'], **again)
                self.assertIn(words, json.loads(self._run_cli([*ask, '--revision', '2'])[1])['replaced_warning'])

    def test_text_names_the_replaced_card_also_when_the_new_card_was_refused(self):
        ask = ['lead-question', 'Which preview target do we use?', '--option', 'Local', '--option', 'Staging',
               '--recommend', '1']
        with patch.object(self.admin, 'relay', return_value={'ok': True}):
            old = json.loads(self._run_cli([*ask, '--json'])[1])['request']
            new = json.loads(self._run_cli([*ask, '--revision', '2', '--json'])[1])['request']
            self.requests.claim_card(new['id'], use_html=True)
            self.requests.bind_card(new['id'], nonce=new['card']['nonce'], status='refused', send_failure=400)
            self.now += 120
            text = self._run_cli([*ask, '--revision', '2'])[1]
        self.assertIn('Not delivered.', text)
        self.assertIn(old['id'], text)

    def test_ask_names_the_unsent_open_card_it_replaces(self):
        self.assertIn('had not been sent', self._replace_an_open_card(send_first=False))

    def test_ask_names_the_sent_open_card_it_replaces(self):
        self.assertIn('That card had been sent', self._replace_an_open_card(send_first=True))

    def test_issue_alone_sends_while_issue_plus_option_blocks(self):
        self.service.ingress_reader = lambda: []
        # Old #717 answer -> a genuinely new #717 question (different options) still sends while showing earlier words.
        old_717 = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'reference': 'issue-717-phase1',
            'question': 'How should we stage #717 (Proxy rollout) phase 1?',
            'options': ['Stage canary first', 'Roll out directly'], 'recommend': 0, 'sender': dict(ATTRIBUTION),
        }, WHO, Peer())['request']
        card_717 = fixtures.RequestCase.card(self, old_717, mid=90)
        fixtures.RequestCase.answer(self, card_717, option=0, mid=90)

        code_717, out_717, err_717 = self._run_cli([
            'issue-717-phase2', 'Ready to promote #717 (Proxy rollout) phase 2?',
            '--option', 'Promote to edge', '--option', 'Hold on dev', '--recommend', '1', '--json',
        ])
        self.assertEqual((code_717, err_717), (0, ''))
        payload_717 = json.loads(out_717)
        self.assertTrue(payload_717['ok'])
        self.assertEqual(payload_717['earlier_answers'][0]['answer'], 'Stage canary first')
        self.assertEqual(payload_717['earlier_answers'][0]['match_strength'], 'advisory')
        self.assertIn('issue:#717', payload_717['earlier_answers'][0]['matched_keys'])

        # Strong match: same issue (#958) AND matching non-generic option label ('Keys only') -> blocks with exit 4.
        first = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'reference': 'issue-958-design',
            'question': 'How should we handle #958 (Earlier answers) lookup?',
            'options': ['Keys only', 'Fuzzy text'], 'recommend': 0, 'sender': dict(ATTRIBUTION),
        }, WHO, Peer())['request']
        card = fixtures.RequestCase.card(self, first, mid=91)
        fixtures.RequestCase.answer(self, card, option=0, mid=91)

        pod_first = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'reference': 'pod-42-check',
            'question': 'Should we ship pod#42 (Pod check) today?',
            'options': ['Ship pod#42 (Pod check)', 'Hold pod#42 (Pod check)'], 'recommend': 0, 'sender': dict(ATTRIBUTION),
        }, WHO, Peer())['request']
        pod_card = fixtures.RequestCase.card(self, pod_first, mid=92)
        fixtures.RequestCase.answer(self, pod_card, option=0, mid=92)

        before_count = len(self.requests.rows())
        with patch.object(self.admin, 'relay', return_value={'ok': True}) as relay:
            code, out, err = self._run_cli([
                'followup-958', 'Confirm #958 (Earlier answers) lookup strategy?',
                '--option', 'Keys only', '--option', 'Change strategy', '--recommend', '1', '--json',
            ])
        self.assertEqual((code, err), (q.PRIOR_ANSWER_EXIT_CODE, ''))
        self.assertEqual(len(self.requests.rows()), before_count)
        relay.assert_not_called()
        payload = json.loads(out)
        self.assertEqual(payload['error'], 'earlier_answers_found')
        self.assertEqual(payload['earlier_answers'][0]['answer'], 'Keys only')
        self.assertEqual(payload['earlier_answers'][0]['match_strength'], 'strong')
        self.assertIn('issue:#958', payload['earlier_answers'][0]['matched_keys'])
        self.assertIn('option:keys only', payload['earlier_answers'][0]['matched_keys'])
        self.assertIn(card['id'], payload['earlier_answers'][0]['source'])

        # pod#42 + matching option label blocks, while plain #42 does NOT match pod#42.
        code_pod, out_pod, _ = self._run_cli([
            'pod-42-reask', 'What did we decide on pod#42 (Pod check)?',
            '--option', 'Ship pod#42 (Pod check)', '--option', 'Wait longer', '--recommend', '1', '--json',
        ])
        self.assertEqual(code_pod, q.PRIOR_ANSWER_EXIT_CODE)
        self.assertIn('issue:pod#42', json.loads(out_pod)['earlier_answers'][0]['matched_keys'])

        code_plain, out_plain, err_plain = self._run_cli([
            'repo-42-ask', 'Should we close #42 (Repo check) now?',
            '--option', 'Local', '--option', 'Staging', '--recommend', '1', '--json',
        ])
        self.assertEqual((code_plain, err_plain), (0, ''))
        plain_payload = json.loads(out_plain)
        self.assertTrue(plain_payload['ok'])
        self.assertNotIn('earlier_answers', plain_payload)

        # HTML entity &#39; does not produce an issue key.
        self.assertEqual(q.extract_prior_answer_keys(text_values=('It&#39;s fine',)), set())

    def test_reference_strong_block_window_filtering_and_dedup(self):
        # Seed a verified card answer with distinctive option label and exact update_id.
        first = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'reference': 'token-patterns-director-card',
            'question': 'How should we fix Director compaction?',
            'options': ['A: relaunch + fill card + Watch', 'B: relaunch only'], 'recommend': 0,
            'sender': dict(ATTRIBUTION),
        }, WHO, Peer())['request']
        card = fixtures.RequestCase.card(self, first, mid=93)
        answered = fixtures.RequestCase.answer(self, card, option=0, mid=93)
        uid = answered['answer_source']['update_id']
        # Same update_id also in ingress, plus old (>14d), forwarded, via_bot, and slash-command messages.
        self.service.ingress_reader = lambda: [
            {'update_id': uid, 'kind': 'message', 'message_id': 93, 'date': fixtures.NOW - 120,
             'forwarded': False, 'via_bot': False, 'owner_words': 'A: relaunch + fill card + Watch #872'},
            {'update_id': 778, 'kind': 'message', 'message_id': 94, 'date': fixtures.NOW - q.PRIOR_ANSWER_WINDOW_S - 60,
             'forwarded': False, 'via_bot': False, 'owner_words': 'Old store S009 answer'},
            {'update_id': 779, 'kind': 'message', 'message_id': 95, 'date': fixtures.NOW - 60,
             'forwarded': True, 'via_bot': False, 'owner_words': 'Forwarded S009 answer'},
            {'update_id': 780, 'kind': 'message', 'message_id': 96, 'date': fixtures.NOW - 60,
             'forwarded': False, 'via_bot': True, 'owner_words': 'Bot S009 answer'},
            {'update_id': 781, 'kind': 'message', 'message_id': 97, 'date': fixtures.NOW - 60,
             'forwarded': False, 'via_bot': False, 'owner_words': '/ce_work S009'},
        ]

        # Same REFERENCE (new revision) is a strong match -> blocks with exit 4 (and deduplicates update_id).
        code_ref, out_ref, _ = self._run_cli([
            'token-patterns-director-card', 'Ask again with new wording?', '--revision', '2',
            '--option', 'Local', '--option', 'Staging', '--recommend', '1', '--json',
        ])
        self.assertEqual(code_ref, q.PRIOR_ANSWER_EXIT_CODE)
        hits = json.loads(out_ref)['earlier_answers']
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]['source_kind'], 'card')
        self.assertEqual(hits[0]['match_strength'], 'strong')
        self.assertIn('reference:token-patterns-director-card', hits[0]['matched_keys'])

        # Text output on strong block prints verbatim earlier words and --new-question guidance.
        code_txt, out_txt, err_txt = self._run_cli([
            'token-patterns-director-card', 'Ask again with new wording?', '--revision', '2',
            '--option', 'Local', '--option', 'Staging', '--recommend', '1',
        ])
        self.assertEqual((code_txt, err_txt), (q.PRIOR_ANSWER_EXIT_CODE, ''))
        self.assertIn('A: relaunch + fill card + Watch', out_txt)
        self.assertIn('--new-question', out_txt)

        # S009 was only in >14d, forwarded, via_bot, or slash command -> no match at all.
        code_s9, out_s9, err_s9 = self._run_cli([
            's009-check', 'What is the status of store S009?',
            '--option', 'Local', '--option', 'Staging', '--recommend', '1', '--json',
        ])
        self.assertEqual((code_s9, err_s9), (0, ''))
        s9_payload = json.loads(out_s9)
        self.assertTrue(s9_payload['ok'])
        self.assertNotIn('earlier_answers', s9_payload)

    def test_new_question_override_creates_card_and_records_prior_answers_shown(self):
        self.service.ingress_reader = lambda: []
        first = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'reference': 'demo-contact',
            'question': 'What is the sample direct chat for project ABC2?',
            'options': ['Keep D3-7908', 'Use new contact'], 'recommend': 0, 'sender': dict(ATTRIBUTION),
        }, WHO, Peer())['request']
        card = fixtures.RequestCase.card(self, first, mid=94)
        fixtures.RequestCase.answer(self, card, option=0, mid=94)

        # Without --new-question, same REFERENCE blocks with exit 4.
        blocked_code, _blocked_out, _blocked_err = self._run_cli([
            'demo-contact', 'Has the sample direct chat for project ABC2 changed?', '--revision', '2',
            '--option', 'Use new contact', '--option', 'Keep D3-7908', '--recommend', '2', '--json',
        ])
        self.assertEqual(blocked_code, q.PRIOR_ANSWER_EXIT_CODE)

        # With --new-question, the strong match is overridden and recorded on the created card.
        code, out, err = self._run_cli([
            'demo-contact', 'Has the sample direct chat for project ABC2 changed?', '--revision', '2',
            '--option', 'Use new contact', '--option', 'Keep D3-7908', '--recommend', '2',
            '--new-question', '--json',
        ])
        self.assertEqual((code, err), (0, ''))
        payload = json.loads(out)
        self.assertTrue(payload['ok'])
        row = payload['request']
        shown = row.get('prior_answers_shown')
        self.assertIsInstance(shown, dict)
        self.assertTrue(shown['override'])
        self.assertEqual(shown['count'], 1)
        self.assertEqual(shown['sources'][0]['match_strength'], 'strong')
        self.assertIn('reference:demo-contact', shown['sources'][0]['matched_keys'])

        # Exact retry of the already-created card returns it idempotently even without --new-question.
        retry_code, retry_out, retry_err = self._run_cli([
            'demo-contact', 'Has the sample direct chat for project ABC2 changed?', '--revision', '2',
            '--option', 'Use new contact', '--option', 'Keep D3-7908', '--recommend', '2', '--json',
        ])
        self.assertEqual((retry_code, retry_err), (0, ''))
        self.assertEqual(json.loads(retry_out)['request']['id'], row['id'])

        # --new-question cannot combine with --readback or --append-options.
        for bad in (
            ['demo-contact', 'Readback?', '--readback', '--new-question'],
            ['demo-contact', 'Append?', '--append-options', '123', '--option', 'X', '--option', 'Y',
             '--recommend', '1', '--new-question'],
        ):
            bad_code, _bad_out, bad_err = self._run_cli(bad)
            self.assertEqual(bad_code, 2, bad_err)

    def test_read_relay_ingress_snapshot_reads_valid_file_and_fails_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            self.assertEqual(q.read_relay_ingress_snapshot(root), [])
            ingress = root / 'ingress.json'
            ingress.write_text(json.dumps({'101': {'update_id': 101, 'owner_words': 'ABC2 ok'}}), encoding='utf-8')
            rows = q.read_relay_ingress_snapshot(root)
            self.assertEqual(rows, [{'update_id': 101, 'owner_words': 'ABC2 ok'}])

            ingress.write_text('{bad json', encoding='utf-8')
            self.assertEqual(q.read_relay_ingress_snapshot(root), [])

            target = root / 'target.json'
            target.write_text('{}', encoding='utf-8')
            ingress.unlink()
            ingress.symlink_to(target)
            self.assertEqual(q.read_relay_ingress_snapshot(root), [])


class ReviewCapAskerGuardTests(unittest.TestCase):
    setUp = fixtures.RequestCase.setUp

    def _pod_ask_req(self, reference='review-193', objective='issue-193'):
        return {
            'v': 1, 'op': 'owner.ask', 'reference': reference,
            'question': '<b>Review decision</b>\n\nTwo fixes needed before shipping.',
            'html': True,
            'options': ['Split and retry', 'One more round', 'Park'],
            'recommend': 0,
            'sender': dict(ATTRIBUTION),
            'pod_card': {
                'objective': objective, 'kind': 'review-cap', 'excluded': [],
                'failed_reviews': ['j3w1--fixture/issue-193#1', 'j3w1--fixture/issue-193#2'],
            },
            'afk': {'types': ['progress', 'progress', 'stop'], 'excluded': []},
        }

    def test_review_cap_asked_by_non_holder_lead_is_refused_before_save_or_send(self):
        self.native.current_run = 'run_lead'
        self.native.pod_objective = lambda objective, **kw: {
            'objective': objective, 'state': 'open', 'run': 'run_coord',
        }
        with patch.object(self.admin, 'relay') as relay, self.assertRaises(q.Refused) as raised:
            self.service.internal(self._pod_ask_req(), WHO, Peer())
        msg = str(raised.exception)
        self.assertIn('issue-193', msg)
        self.assertIn('run_coord', msg)
        self.assertIn('coordinator', msg.lower())
        relay.assert_not_called()
        self.assertEqual(self.requests.rows(), [])

    def test_review_cap_with_unreadable_job_run_is_refused_without_guessing(self):
        self.native.current_run = 'run_coord'
        for status in (None, {'objective': 'issue-193', 'state': 'open', 'run': None}):
            with self.subTest(status=status):
                self.native.pod_objective = lambda objective, _s=status, **kw: _s
                with patch.object(self.admin, 'relay') as relay, self.assertRaises(q.Refused) as raised:
                    self.service.internal(self._pod_ask_req(), WHO, Peer())
                msg = str(raised.exception)
                self.assertIn('Run', msg)
                relay.assert_not_called()
                self.assertEqual(self.requests.rows(), [])

    def test_review_cap_asked_by_job_coordinator_succeeds_and_ordinary_lead_card_stays_untouched(self):
        self.native.current_run = 'run_coord'
        self.native.pod_objective = lambda objective, **kw: {
            'objective': objective, 'state': 'open', 'run': 'run_coord',
        }
        reply = self.service.internal(self._pod_ask_req(), WHO, Peer())
        self.assertTrue(reply['ok'])
        self.assertEqual(reply['request']['source']['answer_run'], 'run_coord')
        self.assertEqual(reply['request']['pod_card']['objective'], 'issue-193')

        # Ordinary card of a lead without a job does not touch Pod and succeeds as before.
        self.native.current_run = 'run_lead'
        self.native.pod_objective = lambda *a, **kw: (_ for _ in ()).throw(AssertionError('pod_objective called'))
        ordinary = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'reference': 'lead-ordinary',
            'question': '<b>Ordinary choice</b>\n\n<b>TL;DR</b> Pick one.\n\nKeep or change?',
            'html': True,
            'options': ['Keep', 'Change'], 'recommend': 0, 'sender': dict(ATTRIBUTION),
        }, WHO, Peer())
        self.assertTrue(ordinary['ok'])
        self.assertEqual(ordinary['request']['source']['answer_run'], 'run_lead')

        # Ordinary typed-owner card of the Director for a job (no pod_card) also passes untouched.
        self.native.current_run = 'run_director'
        director_ordinary = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'reference': 'director-ordinary-job',
            'question': '<b>Job decision</b>\n\n<b>TL;DR</b> Pick one for the job.\n\nApprove or defer?',
            'html': True,
            'options': ['Approve', 'Defer'], 'recommend': 0, 'sender': dict(ATTRIBUTION),
            'afk': {'types': ['owner', 'owner'], 'excluded': []},
        }, WHO, Peer())
        self.assertTrue(director_ordinary['ok'])
        self.assertEqual(director_ordinary['request']['source']['answer_run'], 'run_director')
        self.assertNotIn('pod_card', director_ordinary['request'])

    def test_cli_review_cap_check_refuses_mismatched_run_or_unreadable_run_before_send(self):
        from subprocess import CompletedProcess

        base_status = {
            'objective': 'issue-193', 'state': 'open',
            'source': 'j3w1/os#193 Fixture review-cap objective',
            'review_rounds': {'failed': 2, 'cap': 2},
            'open_required_findings': ['a1.1 kit/a.py: Fix it', 'a2.1 kit/b.py: Fix it too'],
            'pending_decisions': [{
                'kind': 'review_cap',
                'failed_reviews': ['j3w1--os/issue-193#1', 'j3w1--os/issue-193#2'],
            }],
        }
        args = [
            'ask', 'review-193', '--kind', 'review-cap', '--second-cap',
            '--plain-summary', 'Two fixes needed before shipping.', '--afk-exclusions', 'none', '--check', '--json',
        ]
        env = {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'], 'ORCA_PANE_KEY': ATTRIBUTION['pane']}

        def fake_run(pod_status, current_run):
            def _run(argv, **kw):
                if argv[:1] == ['pod']:
                    return CompletedProcess(argv, 0, stdout=json.dumps(pod_status))
                if 'run-current' in argv:
                    run_obj = {'id': current_run, 'coordinator_handle': ATTRIBUTION['handle']} if current_run else None
                    return CompletedProcess(argv, 0, stdout=json.dumps({'ok': True, 'result': {'run': run_obj}}))
                raise AssertionError(argv)
            return _run

        # Mismatched Run: lead seat cannot ask a review-cap card for coordinator's job.
        with patch.dict(os.environ, env), \
                patch.object(cli.subprocess, 'run', side_effect=fake_run({**base_status, 'run': 'run_coord'}, 'run_lead')), \
                patch.object(cli, 'exchange') as exchange, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as exited:
                cli.main(args)
        self.assertEqual(exited.exception.code, 2)
        self.assertIn('run_coord', err.getvalue())
        self.assertIn('coordinator', err.getvalue().lower())
        exchange.assert_not_called()

        # Unreadable/missing job Run in Pod status: refuse without guessing.
        with patch.dict(os.environ, env), \
                patch.object(cli.subprocess, 'run', side_effect=fake_run(base_status, 'run_coord')), \
                patch.object(cli, 'exchange') as exchange, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as exited:
                cli.main(args)
        self.assertEqual(exited.exception.code, 2)
        self.assertIn('Run', err.getvalue())
        exchange.assert_not_called()

        # Unreadable orca run-current in CLI: refuse without guessing.
        def bad_orca(argv, **kw):
            if argv[:1] == ['pod']:
                return CompletedProcess(argv, 0, stdout=json.dumps({**base_status, 'run': 'run_coord'}))
            return CompletedProcess(argv, 0, stdout='not-json')

        with patch.dict(os.environ, env), \
                patch.object(cli.subprocess, 'run', side_effect=bad_orca), \
                patch.object(cli, 'exchange') as exchange, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as exited:
                cli.main(args)
        self.assertEqual(exited.exception.code, 2)
        self.assertIn('Orca Run', err.getvalue())
        exchange.assert_not_called()

        # Matching Run: check passes without sending.
        with patch.dict(os.environ, env), \
                patch.object(cli.subprocess, 'run', side_effect=fake_run({**base_status, 'run': 'run_coord'}, 'run_coord')), \
                patch.object(cli, 'exchange') as exchange, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(args), 0)
        exchange.assert_not_called()

    def test_closed_or_dropped_objective_refused_and_exact_retry_short_circuits(self):
        # Closed or dropped objective is refused even if caller still holds the historical Run.
        self.native.current_run = 'run_coord'
        for bad_state in ('closed', 'dropped'):
            with self.subTest(state=bad_state):
                self.native.pod_objective = lambda objective, _s=bad_state, **kw: {
                    'objective': objective, 'state': _s, 'run': 'run_coord',
                }
                with patch.object(self.admin, 'relay') as relay, self.assertRaises(q.Refused) as raised:
                    self.service.internal(self._pod_ask_req(), WHO, Peer())
                self.assertIn('open job Run', str(raised.exception))
                relay.assert_not_called()
                self.assertEqual(self.requests.rows(), [])

        # Once created while open, an exact idempotent retry returns the recorded row without re-reading Pod.
        self.native.pod_objective = lambda objective, **kw: {
            'objective': objective, 'state': 'open', 'run': 'run_coord',
        }
        created = self.service.internal(self._pod_ask_req(), WHO, Peer())
        self.assertTrue(created['ok'])
        self.native.pod_objective = lambda *a, **kw: (_ for _ in ()).throw(AssertionError('pod_objective called on retry'))
        retried = self.service.internal(self._pod_ask_req(), WHO, Peer())
        self.assertTrue(retried['ok'])
        self.assertEqual(retried['request']['id'], created['request']['id'])

    def test_pod_scope_refuses_non_holder_in_broker_and_cli(self):
        from subprocess import CompletedProcess

        self.native.current_run = 'run_lead'
        self.native.pod_objective = lambda objective, **kw: {
            'objective': objective, 'state': 'open', 'run': 'run_coord',
        }
        scope_req = {
            'v': 1, 'op': 'owner.ask', 'reference': 'scope-193',
            'question': '<b>Scope choice</b>\n\n<b>TL;DR</b> Pick scope.\n\nKeep or cut?',
            'html': True, 'options': ['Cut extra', 'Keep all'], 'recommend': 0,
            'sender': dict(ATTRIBUTION),
            'pod_card': {'objective': 'issue-193', 'kind': 'scope', 'excluded': []},
            'afk': {'types': ['progress', 'stop'], 'excluded': []},
        }
        with patch.object(self.admin, 'relay') as relay, self.assertRaises(q.Refused) as raised:
            self.service.internal(scope_req, WHO, Peer())
        self.assertIn('pod-scope', str(raised.exception))
        self.assertIn('run_coord', str(raised.exception))
        relay.assert_not_called()
        self.assertEqual(self.requests.rows(), [])

        env = {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'], 'ORCA_PANE_KEY': ATTRIBUTION['pane']}
        pod_status = {'objective': 'issue-193', 'state': 'open', 'run': 'run_coord'}

        def fake_run(argv, **kw):
            if argv[:1] == ['pod']:
                return CompletedProcess(argv, 0, stdout=json.dumps(pod_status))
            return CompletedProcess(argv, 0, stdout=json.dumps({
                'ok': True, 'result': {'run': {'id': 'run_lead', 'coordinator_handle': ATTRIBUTION['handle']}},
            }))

        with patch.dict(os.environ, env), \
                patch.object(cli.subprocess, 'run', side_effect=fake_run), \
                patch.object(cli, 'exchange') as exchange, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as exited:
                cli.main(['ask', 'scope-193', 'Keep or cut?', '--kind', 'pod-scope',
                          '--option', 'Cut', '--option', 'Keep', '--recommend', '1', '--check', '--json'])
        self.assertEqual(exited.exception.code, 2)
        self.assertIn('run_coord', err.getvalue())
        exchange.assert_not_called()

        # --kind pod-scope still enforces missing-question and review-cap-only flag guards.
        for bad_args, expected in (
            (['ask', 'scope-193', '--kind', 'pod-scope', '--option', 'Cut', '--option', 'Keep', '--recommend', '1'],
             'question'),
            (['ask', 'scope-193', 'Keep or cut?', '--kind', 'pod-scope', '--plain-summary', 'Summary.',
              '--option', 'Cut', '--option', 'Keep', '--recommend', '1'],
             '--kind review-cap'),
        ):
            with self.subTest(bad_args=bad_args), \
                    patch.object(cli, 'exchange') as exchange, \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as exited:
                    cli.main(bad_args)
            self.assertEqual(exited.exception.code, 2)
            self.assertIn(expected, err.getvalue())
            exchange.assert_not_called()


if __name__ == '__main__':
    unittest.main()
