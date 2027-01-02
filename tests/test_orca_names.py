"""Unit tests for the Orca sidebar naming standard (FB-17, Appendix B)."""
from __future__ import annotations

import unittest
import json

import support  # noqa: F401
import om_orca_names as names


class OrcaNamesTests(unittest.TestCase):
    def test_appendix_b_seat_table(self):
        # Director (Option A default: opus/med, no description)
        d = names.spec('director', comment='3 leads · 4 open objectives')
        self.assertEqual(d['display_name'], '★ Director')
        self.assertEqual(d['tab_title'], 'Director │ opus/med')
        self.assertEqual(d['board_status'], 'in-progress')

        # Lead (os and pod opus/med, all other repos sonnet/med)
        lead = names.spec('lead', comment='2 open · next: #583', repo='os')
        self.assertEqual(lead['display_name'], '◆ Lead · os')
        self.assertEqual(lead['tab_title'], 'Lead │ os · opus/med')
        self.assertEqual(lead['board_status'], 'in-progress')
        pod_lead = names.spec('lead', comment='idle', idle=True, repo='pod')
        self.assertEqual(pod_lead['display_name'], '◆ Lead · pod')
        self.assertEqual(pod_lead['tab_title'], 'Lead │ pod · opus/med')
        self.assertEqual(pod_lead['board_status'], 'todo')
        other_lead = names.spec('lead', comment='idle', idle=True, repo='demo-app')
        self.assertEqual(other_lead['display_name'], '◆ Lead · demo-app')
        self.assertEqual(other_lead['tab_title'], 'Lead │ demo-app · sonnet/med')
        self.assertEqual(other_lead['board_status'], 'todo')

        # Analyst (<=4 words in display_name, <=34 char description in tab_title)
        analyst = names.spec('analyst', topic='OM renovation architecture audit extra words', comment='round 2 · review', state='in-review')
        self.assertEqual(analyst['display_name'], 'OM renovation architecture audit')
        self.assertEqual(analyst['tab_title'], 'Analyst │ opus/high')
        self.assertEqual(analyst['board_status'], 'in-review')

        # Coordinator task (<=5 words + --issue N in display_name, <=34 char description in tab_title)
        coord = names.spec('coordinator', topic='Fast Telegram result store seam extra', issue=583, comment='review · waits reviewer', state='in-review')
        self.assertEqual(coord['display_name'], 'Fast Telegram result store seam')
        self.assertEqual(coord['tab_title'], 'Coordinator │ neon/med')
        self.assertEqual(coord['issue'], 583)
        self.assertEqual(coord['board_status'], 'in-review')

        # Pod worker (shared vs own worktree)
        w_shared = names.spec('worker_shared')
        self.assertIsNone(w_shared['display_name'])
        self.assertIsNone(w_shared['tab_title'])
        self.assertIsNone(w_shared['board_status'])

        w_child = names.spec('worker_child', profile='build-fast', topic='Quota handoff seam')
        self.assertEqual(w_child['display_name'], 'build-fast · Quota handoff seam')
        self.assertEqual(w_child['tab_title'], w_child['display_name'])
        self.assertEqual(w_child['board_status'], 'in-progress')

    def test_never_repeats_repo_pill_or_leaks_branch_slugs(self):
        self.assertEqual(
            names.display_name('coordinator', topic='[os] Fix quota handoff', repo='os'),
            'Fix quota handoff',
        )
        self.assertEqual(
            names.display_name('analyst', topic='os · Disk hygiene', repo='os'),
            'Disk hygiene',
        )
        with self.assertRaises(ValueError):
            names.display_name('coordinator', topic='os', repo='os')
        for slug in ('j3w1/agy-wave2-b3-seams-names', 'orca/release-313', 'agy-wave2-b3-seams-names', 'feat/fast-telegram'):
            self.assertTrue(names.is_branch_slug(slug), slug)
            with self.assertRaises(ValueError):
                names.display_name('coordinator', topic=slug)

    def test_comment_is_one_line_and_bounded_to_60_chars(self):
        self.assertEqual(names.format_comment('  line one\n\tline two  '), 'line one line two')
        self.assertEqual(names.format_comment(''), '')
        long_text = 'implementing pre-deletion seam modules and updating all callers across the repository'
        formatted = names.format_comment(long_text)
        self.assertLessEqual(len(formatted), 60)
        self.assertTrue(formatted.endswith('…'))

    def test_1288_helium_and_claude_5_6_titles_and_retired_models(self):
        for route, effort, label in (
            ('antigravity/gemini-helium', 'high', 'helium/high'),
            ('gemini-helium-medium', 'medium', 'helium/med'),
            ('claude/claude-opus-5-6', 'high', 'opus/high'),
            ('claude/claude-sonnet-5-6', 'low', 'sonnet/low'),
            ('antigravity/gemini-4-hydrogen', 'high', 'hydrogen/high'),
            ('codex/gpt-6.1-terra', 'high', 'terra/high'),
            ('codex/gpt-6-luna', 'low', 'luna/low'),
            ('claude/claude-haiku-5-5', 'low', 'haiku/low'),
        ):
            with self.subTest(route=route):
                self.assertEqual(names.route_label(route, effort), label)

    def test_route_and_pod_task_title_formatting(self):
        self.assertEqual(names.route_label('claude-opus-5-5', 'high'), 'opus/high')
        self.assertEqual(names.route_label('antigravity/gemini-4-neon', 'medium'), 'neon/med')
        self.assertEqual(names.route_label('antigravity/gemini-4-hydrogen', 'medium'), 'hydrogen/med')
        self.assertEqual(names.route_label('claude/claude-fable-5-2', 'medium'), 'fable/med')
        self.assertEqual(names.route_label('codex/gpt-6.2-sol', 'medium'), 'sol/med')
        self.assertEqual(names.short_model('gpt-6.3-astra'), 'astra')
        self.assertEqual(names.short_model('gpt-6.2-astra'), 'astra')
        self.assertEqual(names.route_label('codex/gpt-6.3-astra', 'high'), 'astra/high')
        self.assertEqual(names.route_label('codex/gpt-6.3-astra', 'medium'), 'astra/med')
        self.assertEqual(names.route_label('codex/gpt-6.2-astra', 'high'), 'astra/high')
        self.assertEqual(
            names.pod_task_title('scout-fast', 'antigravity/gemini-4-hydrogen', 'medium', 836, 'a1', 'Profile fallback'),
            'scout-fast · hydrogen/med · 836:a1 Profile fallback',
        )
        self.assertEqual(
            names.pod_task_title('review-fast', 'codex/gpt-6.1-terra', 'high', 583, 'a4', 'OM tabs r2'),
            'review-fast · terra/high · 583:a4 OM tabs r2',
        )

    def test_apply_drives_worktree_set_and_terminal_rename_including_worker_tabs(self):
        seen = []
        fake_orca = lambda *argv: seen.append(argv)
        s = names.spec('coordinator', topic='Seam PRs', issue=583, comment='build · active', state='in-progress')
        calls = names.apply('path:/tmp/wt', s, terminal='term_abc', orca=fake_orca)
        self.assertEqual(calls, [
            ('worktree', 'set', '--worktree', 'path:/tmp/wt', '--display-name', 'Seam PRs',
             '--comment', 'build · active', '--workspace-status', 'in-progress', '--issue', '583'),
            ('terminal', 'rename', '--terminal', 'term_abc', '--title', 'Coordinator │ neon/med'),
        ])
        self.assertEqual(seen, calls)

        # A worker tab gets its readable title instead of Orca's worker-task_<id>.
        seen.clear()
        w = names.spec('worker_child', profile='build-fast', topic='Seam helper')
        w_calls = names.apply('path:/tmp/wt-child', w, terminal='term_worker', orca=fake_orca)
        self.assertEqual(w_calls[0][:2], ('worktree', 'set'))
        self.assertEqual(w_calls[1], ('terminal', 'rename', '--terminal', 'term_worker', '--title', w['display_name']))
        self.assertNotIn('worker-task', w['display_name'])

    def test_lead_tab_title_names_repository_with_default_and_explicit_route(self):
        # Only os and pod default to opus/med; all other repos default to sonnet/med.
        self.assertEqual(names.tab_title('lead', repo='os'), 'Lead │ os · opus/med')
        self.assertEqual(names.tab_title('lead', repo='pod'), 'Lead │ pod · opus/med')
        for repo in ('demo-app', 'demo-client', 'theme', 'demo-intake', 'unknown-repo'):
            self.assertEqual(names.tab_title('lead', repo=repo), f'Lead │ {repo} · sonnet/med')
        self.assertEqual(names.tab_title('lead'), 'Lead \u2502 sonnet/med')

        # Explicitly provided routes are preserved regardless of repo default.
        self.assertEqual(
            names.tab_title('lead', model='claude-opus-5-5', effort='high', repo='theme'),
            'Lead │ theme · opus/high',
        )
        self.assertEqual(
            names.tab_title('lead', model='claude-sonnet-5-5', effort='medium', repo='pod'),
            'Lead │ pod · sonnet/med',
        )
        self.assertEqual(
            names.seat_metadata('lead', model='claude-opus-5-5', effort='medium', repo='demo-app')['tab_title'],
            'Lead │ demo-app · opus/med',
        )

    def test_shared_bar_tab_titles_for_director_analyst_and_coordinator(self):
        # Director has no description even when repo is supplied by seat_metadata.
        self.assertEqual(names.tab_title('director'), 'Director \u2502 opus/med')
        self.assertEqual(names.tab_title('director', repo='os'), 'Director \u2502 opus/med')
        self.assertEqual(
            names.tab_title('director', model='gpt-6.2-sol', effort='high', repo='os'),
            'Director \u2502 sol/high',
        )
        self.assertEqual(
            names.seat_metadata('director', model='claude-opus-5-5', effort='medium', repo='os')['tab_title'],
            'Director \u2502 opus/med',
        )

        # Analyst & Coordinator preserve repository tokens and cap topic descriptions to 34 chars incl ellipsis.
        self.assertEqual(
            names.tab_title('analyst', model='claude-opus-5-5', effort='medium', topic='os audit'),
            'Analyst \u2502 opus/med \u2502 os audit',
        )
        self.assertEqual(
            names.tab_title('coordinator', model='gpt-6.2-sol', effort='high', topic='demo-app release cut'),
            'Coordinator \u2502 sol/high \u2502 demo-app release cut',
        )
        self.assertEqual(names.tab_title('analyst'), 'Analyst \u2502 opus/high')
        self.assertEqual(names.tab_title('coordinator'), 'Coordinator \u2502 neon/med')

        self.assertEqual(names.tab_title('analyst', topic='os · release audit',
                                         repo='os', workspace='release audit'),
                         'Analyst │ opus/high')
        card = 'oq-' + 'a' * 24
        title = names.tab_title('coordinator', model='claude-sonnet-5-5', effort='medium',
                                repo='os', workspace='Fix audit',
                                topic='os · Fix audit · [590:a1] ⚑ oq-bbbbbbbb ' + 't' * 40,
                                exception_card=card)
        self.assertEqual(title, 'Coordinator │ sonnet/med │ ' + 't' * 33 + '… │ ⚑ oq-aaaaaaaa')

        for seat, prefix, route in (
            ('analyst', 'Analyst', 'opus/high'),
            ('coordinator', 'Coordinator', 'neon/med'),
        ):
            exact_34 = 't' * 34
            self.assertEqual(names.tab_title(seat, topic=exact_34), f'{prefix} \u2502 {route} \u2502 {exact_34}')
            over_34 = 't' * 35
            capped = names.tab_title(seat, topic=over_34)
            self.assertEqual(capped, f'{prefix} \u2502 {route} \u2502 {"t" * 33}…')
            self.assertEqual(len(capped.split(' \u2502 ')[2]), 34)


    def test_created_retries_delayed_registration_only_after_proving_local_child_id(self):
        wt = '/home/j3w1/worktrees/demo/analyst-a'
        calls = []
        now = [0.0]
        show_attempts = [0]

        def fake_orca(*argv):
            calls.append(argv)
            if argv[:2] == ('worktree', 'set') and argv[3] == 'path:' + wt:
                raise names.MetadataError('Orca metadata was not accepted: not found', 'selector_not_found')
            if argv[:2] == ('worktree', 'show'):
                show_attempts[0] += 1
                if show_attempts[0] < 3:
                    raise names.MetadataError('Orca metadata was not accepted: not found', 'selector_not_found')
                return {'worktree': {'id': 'repo::wt-a', 'hostId': 'local', 'isMainWorktree': False, 'path': wt}}
            if argv[:2] == ('worktree', 'set') and argv[3] == 'id:repo::wt-a':
                return {'worktree': {'id': 'repo::wt-a', 'hostId': 'local', 'isMainWorktree': False,
                                     'path': wt, 'parentWorktreeId': 'repo::lead'}}
            raise AssertionError(f'unexpected call: {argv}')

        def fake_sleep(sec):
            now[0] += sec

        res = names.created(
            'demo', wt, parent='id:repo::lead', name='Analyst · Topic',
            native=fake_orca, deadline_seconds=120.0, poll_interval=10.0,
            monotonic=lambda: now[0], sleep=fake_sleep,
        )
        self.assertEqual(res, {'ok': True, 'worktree_id': 'repo::wt-a', 'retried': True})
        self.assertEqual(calls[0], ('worktree', 'set', '--worktree', 'path:' + wt,
                                    '--display-name', 'Analyst · Topic', '--parent-worktree', 'id:repo::lead'))
        self.assertEqual(calls[-1], ('worktree', 'set', '--worktree', 'id:repo::wt-a',
                                     '--display-name', 'Analyst · Topic', '--parent-worktree', 'id:repo::lead'))

    def test_created_times_out_at_deadline_and_never_retries_other_or_ambiguous_errors(self):
        wt = '/home/j3w1/worktrees/demo/analyst-b'
        now = [0.0]

        def always_missing(*argv):
            raise names.MetadataError('not registered yet', 'selector_not_found')

        with self.assertRaises(names.MetadataError) as err:
            names.created(
                'demo', wt, name='Analyst · Slow', native=always_missing,
                deadline_seconds=120.0, poll_interval=30.0,
                monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s),
            )
        self.assertEqual(err.exception.code, 'selector_not_found')
        self.assertIn('orca worktree show', str(err.exception))
        self.assertEqual(now[0], 120.0)

        # Unrelated typed MetadataError -> zero retries.
        seen = []
        def unrelated(*argv):
            seen.append(argv)
            raise names.MetadataError('denied', 'permission_denied')

        with self.assertRaises(names.MetadataError) as err2:
            names.created('demo', wt, name='Analyst · Bad', native=unrelated)
        self.assertEqual(err2.exception.code, 'permission_denied')
        self.assertEqual(len(seen), 1)

        # Ambiguous non-JSON write (plain ValueError) -> zero retries.
        seen.clear()
        def ambiguous(*argv):
            seen.append(argv)
            raise ValueError('Orca metadata outcome is unknown')

        with self.assertRaises(ValueError):
            names.created('demo', wt, name='Analyst · Ambig', native=ambiguous)
        self.assertEqual(len(seen), 1)

    def test_created_requires_parent_readback_after_a_successful_set(self):
        wt = '/home/j3w1/worktrees/demo/new-task'
        calls = []

        def native(*argv):
            calls.append(argv)
            return {'worktree': {'id': 'repo::new-task', 'hostId': 'local', 'path': wt,
                                 'isMainWorktree': False, 'parentWorktreeId': None}}

        with self.assertRaises(names.MetadataError) as error:
            names.created('demo', wt, parent='id:repo::lead', native=native)
        self.assertEqual(error.exception.code, 'parent_unconfirmed')
        self.assertEqual(len(calls), 1)

    def test_created_single_deadline_bounds_initial_set_rejects_late_slow_show_and_pins_local(self):
        from unittest.mock import patch

        wt = '/home/j3w1/worktrees/demo/analyst-slow'
        # 1. Slow show that finishes after the 120s deadline MUST NOT execute a late retry set.
        now = [0.0]
        calls = []

        def slow_native(*argv, timeout=None):
            calls.append((argv[:2], timeout))
            if argv[:2] == ('worktree', 'set') and argv[3] == 'path:' + wt:
                now[0] += 70.0  # initial set itself consumes 70s of the ONE deadline
                raise names.MetadataError('not found', 'selector_not_found')
            if argv[:2] == ('worktree', 'show'):
                now[0] += 55.0  # total elapsed = 125s > 120s despite successful show
                return {'worktree': {'id': 'repo::wt-slow', 'hostId': 'local', 'isMainWorktree': False, 'path': wt}}
            raise AssertionError(f'late set must not run: {argv}')

        with self.assertRaises(names.MetadataError) as err:
            names.created(
                'demo', wt, name='Analyst · Slow', native=slow_native,
                deadline_seconds=120.0, poll_interval=5.0,
                monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s),
            )
        self.assertEqual(err.exception.code, 'selector_not_found')
        self.assertIn('--environment local', str(err.exception))
        # Second RPC (worktree show) was bounded to remaining 50s, not full 60s.
        self.assertEqual(calls, [(('worktree', 'set'), 60.0), (('worktree', 'show'), 50.0)])

        # 2. Real names.orca pins --environment local and bounds subprocess timeout to remaining deadline.
        seen_cmds = []

        class FakeProc:
            def __init__(self, stdout):
                self.stdout = stdout

        def fake_run(cmd, **kwargs):
            seen_cmds.append((cmd, kwargs.get('timeout')))
            return FakeProc(json.dumps({'ok': True, 'result': {'worktree': {
                'id': 'repo::wt-a', 'hostId': 'local', 'isMainWorktree': False, 'path': wt,
                'parentWorktreeId': 'repo::lead',
            }}}))

        with patch('subprocess.run', side_effect=fake_run):
            res = names.created(
                'demo', wt, parent='id:repo::lead', name='Analyst · Local',
                deadline_seconds=45.0, monotonic=lambda: 10.0,
            )
        self.assertEqual(res, {'ok': True})
        self.assertEqual(len(seen_cmds), 1)
        cmd, used_timeout = seen_cmds[0]
        self.assertIn('--environment', cmd)
        self.assertEqual(cmd[cmd.index('--environment') + 1], 'local')
        self.assertAlmostEqual(used_timeout, 45.0)

        # 3. Malformed envelopes from orca() raise clean ValueError/MetadataError without KeyError/AttributeError.
        for bad_stdout, exc_type in (
            ('{"ok": true}', ValueError),
            ('{"ok": true, "result": []}', ValueError),
            ('{"ok": false, "error": "string-error"}', names.MetadataError),
        ):
            with patch('subprocess.run', return_value=FakeProc(bad_stdout)):
                with self.assertRaises(exc_type):
                    names.orca('worktree', 'show', '--worktree', 'path:' + wt, local=True)

    def test_tab_title_scrubs_raw_assignment_markers_and_profile_tokens_for_analyst_and_coordinator(self):
        # Raw assignment markers, IDs, and profile tokens are scrubbed; repo names stay intact.
        self.assertEqual(
            names.tab_title('analyst', model='gemini-4-neon', effort='high',
                            topic='[issue-590:a154] build-fast os audit task_deadbeef'),
            'Analyst │ neon/high │ os audit',
        )
        self.assertEqual(
            names.tab_title('coordinator', model='gpt-6.2-sol', effort='medium',
                            topic='ui-design 590:a4 ctx_abc123 demo-app release'),
            'Coordinator │ sol/med │ demo-app release',
        )
        # Pure ID/marker/profile topic omits description cleanly instead of leaking IDs.
        self.assertEqual(
            names.tab_title('analyst', model='gemini-4-neon', effort='high',
                            topic='[590:a1] scout-deep term_abc123 run_xyz'),
            'Analyst │ neon/high',
        )
        self.assertEqual(
            names.tab_title('coordinator', model='gpt-6.2-sol', effort='medium',
                            topic='review-fast op-0123456789ab'),
            'Coordinator │ sol/med',
        )
        # Mixed visible descriptions scrub absolute/relative path tokens and stock profile keywords while preserving plain topics.
        self.assertEqual(
            names.tab_title('analyst', model='gemini-4-neon', effort='high',
                            topic='Audit /home/j3w1/dev/foo ~/evidence/demo/PLAN.md ./rel ../up kit/lib/om_orca_names.py scout'),
            'Analyst │ neon/high │ Audit',
        )
        self.assertEqual(
            names.tab_title('coordinator', model='gpt-6.2-sol', effort='medium',
                            topic='docs/run/ADMIN.md [issue-590:a156] Release cut'),
            'Coordinator │ sol/med │ Release cut',
        )

    def test_orca_local_strips_remote_pairing_env_and_pins_environment_local(self):
        import os
        from unittest.mock import patch

        seen = []

        class FakeProc:
            stdout = '{"ok": true, "result": {"host": "local"}}'

        def fake_run(cmd, **kwargs):
            seen.append((cmd, kwargs.get('env')))
            return FakeProc()

        dirty_env = {
            'PATH': '/usr/bin',
            'ORCA_ENVIRONMENT': 'remote-mac',
            'ORCA_PAIRING_CODE': 'pair-secret',
            'ORCA_REMOTE_PAIRING': 'pair-legacy',
        }
        with patch.dict(os.environ, dirty_env, clear=True), patch('subprocess.run', side_effect=fake_run):
            res = names.orca('worktree', 'ps', local=True)
        self.assertEqual(res, {'host': 'local'})
        self.assertEqual(len(seen), 1)
        cmd, passed_env = seen[0]
        self.assertIn('--environment', cmd)
        self.assertEqual(cmd[cmd.index('--environment') + 1], 'local')
        for key in names.REMOTE_ORCA_ENV:
            self.assertNotIn(key, passed_env)
        self.assertEqual(passed_env['PATH'], '/usr/bin')


class SidebarRuleNamesTests(unittest.TestCase):
    """#654: the names and tab format of ORCA.md#sidebar."""

    def test_item1_task_worktrees_default_to_short_job_and_issue(self):
        for task, name in (('sidebar-rule-654', 'Sidebar rule #654'),
                           ('agent-map-helper-routes-629', 'Agent map helper routes #629'),
                           ('demo-receipts-598-611', 'Demo receipts #598 #611'),
                           ('demo-messages-r6-539', 'Demo messages r6 #539'),
                           ('runner-pin-1201', 'Runner pin #1201'),
                           ('docs-fix', 'Docs fix'),
                           ('654', '654'),
                           ('one-two-three-four-five-six-7', 'One two three four five #7')):
            with self.subTest(task=task):
                self.assertEqual(names.task_display_name(task), name)
                self.assertFalse(names.is_branch_slug(name) or names.raw_name(name))
        with self.assertRaises(ValueError):
            names.task_display_name('')

    def test_item3_and_7_title_problems_names_what_breaks_the_format(self):
        ok = (('coordinator', 'Coordinator │ sol/med', {}),
              ('coordinator', 'Coordinator │ sol/med │ Isolate OM tests', {'workspace': 'Sidebar rule #654'}),
              ('coordinator', 'Coordinator │ sonnet/med │ ⚑ oq-aaaaaaaa', {'exception_card': 'oq-aaaaaaaa'}),
              ('lead', 'Lead │ pod · opus/med', {'repo': 'pod'}),
              ('analyst', 'Analyst │ neon/high', {}),
              ('director', 'Director │ opus/med', {'route': 'opus/med'}))
        for seat, title, kw in ok:
            with self.subTest(title=title):
                self.assertEqual(names.title_problems(title, seat, **kw), [])
        bad = (('coordinator', 'Custom coord tab', {}, 'role'),
               ('coordinator', 'Coordinator', {}, 'route'),
               ('coordinator', 'Coordinator · sol/med', {}, 'role'),
               ('coordinator', 'Coordinator │ sol/med', {'route': 'sol/high'}, 'route'),
               ('coordinator', 'Coordinator │ sol/med │ Coordinator · demo-messages-539-v5', {}, 'raw name'),
               ('coordinator', 'Coordinator │ sol/med │ Sidebar rule #654', {'workspace': 'Sidebar rule #654'},
                'repeats Sidebar rule #654'),
               ('coordinator', 'Coordinator │ sol/med', {'exception_card': 'oq-aaaaaaaa'}, 'card'),
               ('coordinator', 'Coordinator│sol/med', {}, 'spacing'),
               ('lead', 'Lead │ pod · sonnet/med', {'repo': 'demo-app'}, 'repository'),
               ('analyst', 'Analyst', {}, 'route'),
               ('analyst', 'Analyst │ neon/high │ ⚑ oq-aaaaaaaa', {}, 'card'))
        for seat, title, kw, problem in bad:
            with self.subTest(title=title):
                self.assertIn(problem, names.title_problems(title, seat, **kw))
        with self.assertRaises(ValueError):
            names.title_problems('Builder │ neon/med', 'worker_shared')

    def test_review_a4_a_trailing_version_is_dropped_and_keeps_issue_tags(self):
        max_len_slug = 'a-654-v' + '1' * 33   # 40 chars, within om_core.SLUG
        for task, name in (('phone-stream-562-v5', 'Phone stream #562'),
                           ('rename-internal-548-v5', 'Rename internal #548'),
                           ('demo-messages-539-v5', 'Demo messages #539'),
                           ('report-654-v10000', 'Report #654'),
                           (max_len_slug, 'A #654'),
                           ('demo-receipts-598-611-v2', 'Demo receipts #598 #611'),
                           ('one-two-three-four-five-9-v2', 'One two three four five #9'),
                           ('one-two-three-four-five-six-7-v99', 'One two three four five #7'),
                           ('docs-v2', 'Docs v2'),
                           ('docs-v2-fix', 'Docs v2 fix'),
                           ('654-v5', '654 v5'),
                           ('foo-123-v2-v3', 'Foo 123 v2 v3')):
            with self.subTest(task=task):
                self.assertEqual(names.task_display_name(task), name)
                self.assertFalse(names.is_branch_slug(name) or names.raw_name(name))

    def test_review_a3_card_segment_known_absent_approved_or_syntax_only(self):
        card = 'oq-0123abcd' + '0' * 16
        flagged = 'Coordinator │ sol/med │ ⚑ oq-0123abcd'
        self.assertEqual(names.title_problems(flagged, 'coordinator'), [])                  # advisory: syntax only
        self.assertEqual(names.title_problems(flagged, 'coordinator', card_known=True), ['card'])   # no --exception
        self.assertEqual(names.title_problems(flagged, 'coordinator', exception_card=card, card_known=True), [])
        self.assertEqual(names.title_problems('Coordinator │ sol/med', 'coordinator', card_known=True), [])
        for title in ('Coordinator │ sol/med │ ⚑ example', 'Coordinator │ sol/med │ ⚑ oq-0123',
                      'Coordinator │ sol/med │ ⚑ oq-0123abcd0'):
            with self.subTest(title=title):
                self.assertEqual(names.title_problems(title, 'coordinator'), ['card'])
        self.assertEqual(names.title_problems('Analyst │ neon/high │ ⚑ example', 'analyst'), ['card'])

    def test_item4_one_lead_name(self):
        self.assertEqual(names.display_name('lead'), names.LEAD_NAME)
        self.assertEqual(names.lead_label(), '◆ Lead')
        self.assertEqual(names.lead_label('pod'), '◆ Lead · pod')
        self.assertEqual(names.seat_metadata('lead', repo='pod')['display_name'], '◆ Lead · pod')

    def test_item5_analyst_display_is_the_task_name_only(self):
        self.assertEqual(names.display_name('analyst', topic='demo-project-audit'), 'demo-project-audit')
        self.assertEqual(names.display_name('analyst', topic='os · topic-a', repo='os'), 'topic-a')
        self.assertEqual(names.display_name('analyst', topic='Disk hygiene'), 'Disk hygiene')
        for bad in ('', 'os', 'orca/raw-branch'):
            with self.subTest(topic=bad), self.assertRaises(ValueError):
                names.display_name('analyst', topic=bad, repo='os')

    def test_generic_analyst_tab_title_is_unchanged(self):
        self.assertEqual(
            names.tab_title('analyst', model='gemini-4-neon', effort='high', topic='os audit'),
            'Analyst │ neon/high │ os audit',
        )

    def test_is_standard_tab_title_checks_standard_and_seat_formats(self):
        accepted = (
            'Director │ opus/med',
            'Lead │ pod · opus/med',
            'Analyst │ opus/high',
            'Analyst │ opus/high │ Disk hygiene',
            'Coordinator │ sol/med',
            'Coordinator │ sol/med │ Isolate OM tests',
            'Coordinator │ sol/med │ ⚑ oq-0123abcd',
            'Builder │ neon/med',
            'Builder │ neon/med │ Isolate OM tests',
            'Builder (deep) │ neon/high │ Refactor auth',
            'Builder (UI) │ opus/high │ Draft settings panel',
            'Reviewer (fast) │ terra/high │ Check #699',
            'Reviewer (deep) │ sol/high │ Passive upload staging',
            'Scout │ neon/low',
            'Scout (deep) │ neon/med │ #696 read diagnosis',
            'Designer │ opus/high',
            'Challenger │ opus/high │ Stress test',
            'Ops │ sol/med │ Custom override check',
            'QA (manual) │ neon/low',
            'Builder │ neon/med │ #699 raw Pod scout title…',
        )
        for title in accepted:
            with self.subTest(accepted=title):
                self.assertTrue(names.is_standard_tab_title(title))
        rejected = (
            '',
            None,
            '   ',
            'Issue 696 a4 scout deep gemini 4 neon',
            'worker-task_100ac16a979f',
            '[issue-696:a4] scout-deep · gemini-4-neon/medium · #696 S001 read evidence',
            'scout-deep · neon/med · 696:a1 Read',
            'My debug shell',
            'Lead │ opus/med │ pod',
            'Builder│neon/med',
            'Builder │ gemini-4-neon',
            'build-fast │ neon/med │ Fix',
            'Builder │ neon/med │ a │ b',
            'Builder │ neon/med │ orca/raw-branch',
            'Builder │ neon/med │ ' + 'x' * 35,
        )
        for title in rejected:
            with self.subTest(rejected=title):
                self.assertFalse(names.is_standard_tab_title(title))
        self.assertFalse(hasattr(names, 'raw_worker_tab_title'))


class IssueDisplayNameTests(unittest.TestCase):
    """#952: issue-tied worktree display names come from the issue title, not the slug."""

    def test_issue_display_name_drops_prefixes_caps_words_and_stays_unicode_safe(self):
        cases = (
            (950, 'Telegram routing without a model: albums, photo replies and voice go to the Director',
             '#950 Telegram routing without a model'),
            (944, "P1: Demo panel can't find pod in service",
             "#944 Demo panel can't find pod"),
            (961, 'PES: Fix the held Director relaunch, so it restarts with its OS settings',
             '#961 Fix the held Director relaunch'),
            (955, '[P1] PES: 界面与 1234 聊天列表同步修复，含 emoji 🚀 extra',
             '#955 界面与 1234 聊天列表同步修复，含 emoji 🚀'),
            (952, '#952: Worktree names come from the issue title',
             '#952 Worktree names come from the'),
            (717, 'EEL: SEAL: [WIP] Keep short\n\tcontrol\x00chars clean',
             '#717 Keep short control chars clean'),
            (949, '   PES:   ', '#949'),
            (949, None, '#949'),
        )
        for num, title, expected in cases:
            with self.subTest(num=num, title=title):
                got = names.issue_display_name(num, title)
                self.assertEqual(got, expected)
                self.assertFalse(names.is_branch_slug(got))
        long_word = '测' * 200
        bounded = names.issue_display_name(952, long_word)
        self.assertTrue(bounded.startswith('#952 '))
        self.assertLessEqual(len(bounded), names.ISSUE_DISPLAY_LIMIT)
        with self.assertRaises(ValueError):
            names.issue_display_name(0, 'Zero')
        with self.assertRaises(ValueError):
            names.issue_display_name(True, 'Bool')

    def test_task_display_name_prefers_issue_title_and_falls_back_to_slug(self):
        self.assertEqual(
            names.task_display_name('issue-950', issue_title='PES: Telegram routing without a model: details'),
            '#950 Telegram routing without a model',
        )
        self.assertEqual(names.task_display_name('issue-950', issue_title=None), 'Issue #950')
        self.assertEqual(names.task_display_name('issue-950', issue_title='   PES:  '), 'Issue #950')
        self.assertEqual(names.task_display_name('docs-fix', issue_title='Ignored without issue'), 'Docs fix')

    def test_fetch_issue_title_parses_json_and_handles_failures(self):
        def ok_runner(cmd, timeout=5.0):
            self.assertEqual(cmd, ['gh', 'issue', 'view', '950', '--repo', 'j3w1/os', '--json', 'title'])
            return 0, '{"title": "Telegram routing without a model"}', ''

        self.assertEqual(
            names.fetch_issue_title('os', 950, runner=ok_runner),
            'Telegram routing without a model',
        )
        self.assertIsNone(names.fetch_issue_title('os', 950, runner=lambda *_a, **_k: (1, '', 'err')))
        self.assertIsNone(names.fetch_issue_title('os', 950, runner=lambda *_a, **_k: (0, 'not-json', '')))
        self.assertIsNone(names.fetch_issue_title('os', 0, runner=ok_runner))

    def test_operator_and_coordinator_tab_titles_are_accepted_equally_and_js_stays_in_sync(self):
        import pathlib, re, sqlite3
        import om_release_waits as rw
        from om_pod_reads import Row

        self.assertEqual(names.COORDINATOR_TAB_PREFIXES, ('Coordinator', 'Operator', 'Orchestrator'))
        self.assertEqual(names.tab_title('coordinator', model='gemini-4-neon', effort='medium'), 'Coordinator │ neon/med')
        for prefix in names.COORDINATOR_TAB_PREFIXES:
            for title in (f'{prefix} │ neon/med', f'{prefix} │ neon/med │ #42',
                          f'{prefix} │ neon/med │ #42 +1', f'{prefix} │ neon/med │ #42 │ ⚑ oq-12345678'):
                with self.subTest(title=title):
                    self.assertEqual(names.title_problems(title, 'coordinator', route='neon/med'), [])
                    self.assertTrue(names.is_standard_tab_title(title))
            self.assertIn(f'repeats {prefix}', names.title_problems(
                f'{prefix} │ neon/med │ {prefix.lower()} fix', 'coordinator', route='neon/med'))
        self.assertEqual(names.title_problems('Coordinator │ neon/med │ Operator rename', 'coordinator', route='neon/med'), [])
        self.assertTrue(names.is_standard_tab_title('Coordinator │ neon/med │ Operator rename'))

        repo_root = pathlib.Path(__file__).resolve().parents[1]
        agents_js = (repo_root / 'kit/browser/ui/static/om-page-agents.js').read_text(encoding='utf-8')
        work_js = (repo_root / 'kit/browser/ui/static/om-work-pages.js').read_text(encoding='utf-8')
        mcp_py = (repo_root / 'kit/bin/om-browser-mcp').read_text(encoding='utf-8')
        leading = re.search(r'const LEADING_ROLE_RE = /\^\(\?:([^)]+)\)', agents_js)
        self.assertIsNotNone(leading)
        leading_words = set(leading.group(1).split('|'))
        for prefix in names.COORDINATOR_TAB_PREFIXES:
            self.assertIn(prefix, leading_words)
            self.assertRegex(agents_js, rf'\b{re.escape(prefix.lower())}\s*:\s*[\'"]coordinator[\'"]')
            self.assertRegex(work_js, rf'/\^\(\?:[^)]*\b{re.escape(prefix.lower())}\b[^)]*\)\\b/i')
            self.assertIn(repr(prefix), mcp_py)

        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.execute('CREATE TABLE runs (id TEXT, legacy INT, coordinator_handle TEXT, coordinator_pane_key TEXT)')
        conn.execute("INSERT INTO runs VALUES ('run_bound', 0, 'term_bound', 'tab1:leaf1')")
        row = Row(objective='issue-42', repository='j3w1/demo', worktree='/home/j3w1/worktrees/demo/issue-42',
                  branch='agent/x', run='run_bound', target='main', opened='2026-12-01T00:00:00Z')
        worktrees = [
            {'path': '/home/j3w1/worktrees/demo/issue-42', 'worktreeId': 'wt1', 'hostId': 'local',
             'isMainWorktree': False, 'linkedIssue': 42, 'linkedItems': [], 'agents': [
                {'paneKey': 'tab1:leaf1', 'address': 'term_bound', 'hasLivePty': True},
                {'paneKey': 'tab2:leaf2', 'address': 'term_dup', 'hasLivePty': True},
            ]},
        ]
        terminals = [
            {'handle': 'term_bound', 'worktreePath': '/home/j3w1/worktrees/demo/issue-42', 'worktreeId': 'wt1',
             'title': 'Coordinator │ neon/med │ #42', 'executionHostId': 'local', 'connected': True,
             'orphaned': False, 'incarnationId': 'inc1', 'tabId': 'tab1', 'leafId': 'leaf1'},
            {'handle': 'term_dup', 'worktreePath': '/home/j3w1/worktrees/demo/issue-42', 'worktreeId': 'wt1',
             'title': 'Operator │ neon/med │ #42', 'executionHostId': 'local', 'connected': True,
             'orphaned': False, 'incarnationId': 'inc2', 'tabId': 'tab2', 'leafId': 'leaf2'},
        ]
        bound = rw.bound_coordinators([row], worktrees, terminals, conn, blocked_runs=set())
        dups = list(rw.unbound_duplicates([row], bound, worktrees, terminals, conn))
        self.assertEqual(len(dups), 1)
        self.assertIn('term_dup', dups[0]['detail'])

    def test_orchestrator_tab_titles_and_duplicate_recovery_match_coordinator_and_operator(self):
        import pathlib, re, sqlite3
        import om_release_waits as rw
        from om_pod_reads import Row

        self.assertEqual(names.tab_title('coordinator', model='gemini-4-neon', effort='medium'), 'Coordinator │ neon/med')
        for title in (
            'Orchestrator │ neon/med',
            'Orchestrator │ neon/med │ #42',
            'Orchestrator │ neon/med │ #42 +1',
            'Orchestrator │ neon/med │ #42 │ ⚑ oq-12345678',
            'Orchestrator │ neon/med │ orchestration mail',
            'Coordinator │ neon/med │ Orchestrator rename',
        ):
            with self.subTest(title=title):
                self.assertEqual(names.title_problems(title, 'coordinator', route='neon/med'), [])
                self.assertTrue(names.is_standard_tab_title(title))
        self.assertIn('repeats Orchestrator', names.title_problems(
            'Orchestrator │ neon/med │ orchestrator fix', 'coordinator', route='neon/med'))
        self.assertNotEqual(names.title_problems('Orchestration │ neon/med │ #42', 'coordinator', route='neon/med'), [])

        repo_root = pathlib.Path(__file__).resolve().parents[1]
        work_js = (repo_root / 'kit/browser/ui/static/om-work-pages.js').read_text(encoding='utf-8')
        self.assertIn("[/^(?:coordinator|operator|orchestrator)\\b/i, '◎', 'the Coordinator']", work_js)

        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.execute('CREATE TABLE runs (id TEXT, legacy INT, coordinator_handle TEXT, coordinator_pane_key TEXT)')
        conn.execute("INSERT INTO runs VALUES ('run_bound', 0, 'term_bound', 'tab1:leaf1')")
        row = Row(objective='issue-42', repository='j3w1/demo', worktree='/home/j3w1/worktrees/demo/issue-42',
                  branch='agent/x', run='run_bound', target='main', opened='2026-12-01T00:00:00Z')
        worktrees = [
            {'path': '/home/j3w1/worktrees/demo/issue-42', 'worktreeId': 'wt1', 'hostId': 'local',
             'isMainWorktree': False, 'linkedIssue': 42, 'linkedItems': [], 'agents': [
                {'paneKey': 'tab1:leaf1', 'address': 'term_bound', 'hasLivePty': True},
                {'paneKey': 'tab2:leaf2', 'address': 'term_dup', 'hasLivePty': True},
            ]},
        ]
        terminals = [
            {'handle': 'term_bound', 'worktreePath': '/home/j3w1/worktrees/demo/issue-42', 'worktreeId': 'wt1',
             'title': 'Coordinator │ neon/med │ #42', 'executionHostId': 'local', 'connected': True,
             'orphaned': False, 'incarnationId': 'inc1', 'tabId': 'tab1', 'leafId': 'leaf1'},
            {'handle': 'term_dup', 'worktreePath': '/home/j3w1/worktrees/demo/issue-42', 'worktreeId': 'wt1',
             'title': 'Orchestrator │ neon/med │ #42', 'executionHostId': 'local', 'connected': True,
             'orphaned': False, 'incarnationId': 'inc2', 'tabId': 'tab2', 'leafId': 'leaf2'},
        ]
        bound = rw.bound_coordinators([row], worktrees, terminals, conn, blocked_runs=set())
        dups = list(rw.unbound_duplicates([row], bound, worktrees, terminals, conn))
        self.assertEqual(len(dups), 1)
        self.assertIn('term_dup', dups[0]['detail'])


if __name__ == '__main__':
    unittest.main()
