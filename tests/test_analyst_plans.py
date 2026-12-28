"""Analyst plan and Close-all fixtures. All GitHub states are supplied by the test."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import support
import om_core as c
from om_work import analyst_plans


class AnalystPlanTests(unittest.TestCase):
    def test_close_all_only_lists_plans_with_all_issues_confirmed_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def plan(slug, touches, first='Workboard: 2 / advising'):
                folder = root / 'os' / 'analysts' / slug
                folder.mkdir(parents=True)
                (folder / 'PLAN.md').write_text(f'{first}\n\n{touches}\n')

            plan('done', f'Touches: os#1, #2; {c.GITHUB_USER}/pod#3, docs/README.md')
            plan('still-open', 'Touches: os#1 pod#4')
            plan('unknown', 'Touches: pod#5')
            plan('ambiguous', 'Touches: #1, pod#3')
            plan('forming', 'Touches: forming')
            plan('archived', 'Touches: pod#3', 'Workboard: 2 / closed · finished yesterday')
            (root / 'os' / 'analysts' / 'symlink').symlink_to(
                root / 'os' / 'analysts' / 'done', target_is_directory=True)
            with patch("om_core.uidgid", return_value=(os.getuid(), os.getgid())):
                plans = analyst_plans.read_open_plans(root, owner_uid=os.getuid())
            self.assertEqual([row.slug for row in plans],
                             ['ambiguous', 'done', 'forming', 'still-open', 'unknown'])
            expected = ((c.owner_repo('os'), 1), (c.owner_repo('os'), 2), (c.owner_repo('pod').lower(), 3))
            self.assertEqual(plans[1].touches, expected)
            self.assertFalse(plans[0].touches_complete)
            states = dict.fromkeys(expected, 'CLOSED')
            states[c.owner_repo('pod'), 4] = 'OPEN'
            self.assertEqual(analyst_plans.close_all_plans(plans, states.get), [plans[1]])

    def test_github_partial_errors_keep_only_independent_exact_replies(self):
        import json

        good, failed, wrong = (c.owner_repo('pod'), 1), (c.owner_repo('pod'), 2), (c.owner_repo('pod'), 3)
        response = {'data': {
            'r0': {'nameWithOwner': c.owner_repo('Pod'), 'issue': {'number': 1, 'state': 'CLOSED'}},
            'r1': {'nameWithOwner': c.owner_repo('pod'), 'issue': {'number': 2, 'state': 'CLOSED'}},
            'r2': {'nameWithOwner': 'other/pod', 'issue': {'number': 3, 'state': 'CLOSED'}},
        }, 'errors': [{'path': ['r1', 'issue']}]}
        self.assertEqual(analyst_plans.github_issue_states(
            [good, failed, wrong], lambda *args, **kwargs: (1, json.dumps(response), '')),
            {good: 'CLOSED'})

    def test_1070_unfiled_line4_legacy_forming_malformed_close_all_and_partial_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def write_plan(slug, content):
                folder = root / 'os' / 'analysts' / slug
                folder.mkdir(parents=True, exist_ok=True)
                (folder / 'PLAN.md').write_text(content, encoding='utf-8')

            # Legacy plan (no line 4) -> valid, eligible for close_all when Touches are CLOSED.
            write_plan('legacy', 'Workboard: 2 / advising\nDispatcher: run:run_1\nTouches: os#10\n')
            # Legacy plan with prose / SEAL outline on line 4 -> never inferred as Unfiled.
            write_plan('prose-line4', 'Workboard: 2 / advising\nDispatcher: run:run_1\nTouches: os#10\n## SEAL outline: part 2 later\n')
            # Forming plan -> valid, not closeable.
            write_plan('forming', 'Workboard: 1 / working\nDispatcher: run:run_1\nTouches: forming\n')
            # Explicit Unfiled: none -> valid, closeable when Touches are CLOSED.
            write_plan('unfiled-none', 'Workboard: 2 / advising\nDispatcher: run:run_1\nTouches: os#10\nUnfiled: none\n')
            # All Touches CLOSED, but positive Unfiled: remains -> close_all MUST wait!
            write_plan('has-unfiled', 'Workboard: 2 / advising\nDispatcher: run:run_1\nTouches: os#10\nUnfiled: PES-3 weekly counters, PES-4 digest view\n')
            # Malformed Unfiled: line (empty / dangling comma) -> fail-closed (not closeable, triggers unknown).
            write_plan('malformed-empty', 'Workboard: 2 / advising\nDispatcher: run:run_1\nTouches: os#10\nUnfiled:   \n')
            write_plan('malformed-comma', 'Workboard: 2 / advising\nDispatcher: run:run_1\nTouches: os#10\nUnfiled: part A, , part B\n')

            with patch('om_core.uidgid', return_value=(os.getuid(), os.getgid())):
                plans = analyst_plans.read_open_plans(root, owner_uid=os.getuid())
                by_slug = {p.slug: p for p in plans}
                self.assertEqual(by_slug['legacy'].unfiled, ())
                self.assertTrue(by_slug['legacy'].unfiled_complete)
                self.assertEqual(by_slug['prose-line4'].unfiled, ())
                self.assertTrue(by_slug['prose-line4'].unfiled_complete)
                self.assertEqual(by_slug['forming'].unfiled, ())
                self.assertTrue(by_slug['forming'].unfiled_complete)
                self.assertEqual(by_slug['unfiled-none'].unfiled, ())
                self.assertTrue(by_slug['unfiled-none'].unfiled_complete)
                self.assertEqual(by_slug['has-unfiled'].unfiled, ('PES-3 weekly counters', 'PES-4 digest view'))
                self.assertTrue(by_slug['has-unfiled'].unfiled_complete)
                self.assertFalse(by_slug['malformed-empty'].unfiled_complete)
                self.assertFalse(by_slug['malformed-comma'].unfiled_complete)

                states = {(c.owner_repo('os'), 10): 'CLOSED'}
                closeable = [p.slug for p in analyst_plans.close_all_plans(plans, states.get)]
                self.assertEqual(closeable, ['legacy', 'prose-line4', 'unfiled-none'])
                self.assertNotIn('has-unfiled', closeable)
                self.assertNotIn('malformed-empty', closeable)
                self.assertNotIn('malformed-comma', closeable)

                # Partial/malformed plan inventory reports status='unknown' (never falsely claims nothing left).
                summary = analyst_plans.unfiled_summary(root, owner_uid=os.getuid())
                self.assertFalse(summary['complete'])
                self.assertEqual(summary['status'], 'unknown')
                self.assertIn(('os/has-unfiled', ('PES-3 weekly counters', 'PES-4 digest view')), summary['items'])

            # Oversized line 4 fails closed (_read_header returns None -> unreadable -> status='unknown').
            with tempfile.TemporaryDirectory() as tmp2:
                root2 = Path(tmp2)
                folder = root2 / 'os' / 'analysts' / 'oversized'
                folder.mkdir(parents=True)
                (folder / 'PLAN.md').write_text(
                    'Workboard: 2 / advising\nDispatcher: run:run_1\nTouches: os#10\nUnfiled: '
                    + ('x' * (analyst_plans.MAX_LINE + 10)) + '\n',
                    encoding='utf-8',
                )
                with patch('om_core.uidgid', return_value=(os.getuid(), os.getgid())):
                    summary2 = analyst_plans.unfiled_summary(root2, owner_uid=os.getuid())
                self.assertFalse(summary2['complete'])
                self.assertEqual(summary2['status'], 'unknown')
                self.assertIn('os/oversized', summary2['unreadable'])

            # Missing evidence root also reports unknown (never falsely nothing left).
            summary3 = analyst_plans.unfiled_summary(Path(tmp) / 'does-not-exist', owner_uid=os.getuid())
            self.assertFalse(summary3['complete'])
            self.assertEqual(summary3['status'], 'unknown')

    def test_1200_closed_status_marker_malformed_visibility_and_live_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def write_plan(slug, content, project='os'):
                folder = root / project / 'analysts' / slug
                folder.mkdir(parents=True, exist_ok=True)
                (folder / 'PLAN.md').write_text(content, encoding='utf-8')
                return folder / 'PLAN.md'

            write_plan('closed-top', 'Status: Closed (2026-12-17, analyst closed)\nWorkboard: 1 / advising\nDispatcher: run:run_1\nTouches: os#10\n')
            write_plan('closed-line5', 'Workboard: 1 / advising\nDispatcher: run:run_1\nTouches: os#10\nUnfiled: none\nStatus: Closed (2026-12-17, retired plan backfill)\n')
            write_plan('live-open', 'Workboard: 1 / working\nDispatcher: run:run_1\nTouches: os#10\n')
            write_plan('stale-unmarked', 'Workboard: 1 / advising\nDispatcher: run:run_1\nTouches: os#10\n')
            write_plan('malformed-case', 'Status: closed (2026-12-17, wrong case)\nWorkboard: 1 / advising\nDispatcher: run:run_1\nTouches: os#10\n')
            write_plan('malformed-date', 'Status: Closed (2026-02-30, bad date)\nWorkboard: 1 / advising\nDispatcher: run:run_1\nTouches: os#10\n')
            write_plan('malformed-bare', 'Status: Closed\nWorkboard: 1 / advising\nDispatcher: run:run_1\nTouches: os#10\n')
            write_plan('malformed-dup', 'Status: Closed (2026-12-17, one)\nStatus: Closed (2026-12-17, two)\nTouches: os#10\n')

            with patch('om_core.uidgid', return_value=(os.getuid(), os.getgid())):
                plans = analyst_plans.read_open_plans(root, owner_uid=os.getuid())
                by_slug = {p.slug: p for p in plans}
                self.assertNotIn('closed-top', by_slug)
                self.assertNotIn('closed-line5', by_slug)
                self.assertTrue(by_slug['live-open'].status_complete)
                self.assertTrue(by_slug['stale-unmarked'].status_complete)
                for bad in ('malformed-case', 'malformed-date', 'malformed-bare', 'malformed-dup'):
                    self.assertIn(bad, by_slug)
                    self.assertFalse(by_slug[bad].status_complete)

                states = {(c.owner_repo('os'), 10): 'CLOSED'}
                live = frozenset({('os', 'live-open')})
                closeable = [p.slug for p in analyst_plans.close_all_plans(plans, states.get, live_plans=live)]
                self.assertEqual(closeable, ['live-open'])

                summary = analyst_plans.unfiled_summary(root, owner_uid=os.getuid())
                self.assertFalse(summary['complete'])
                self.assertEqual(summary['status'], 'unknown')
                self.assertIn('os/malformed-case', summary['unreadable'])

    def test_1200_mark_plan_closed_and_backfill_plan_then_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def write_plan(project, slug, content):
                folder = root / project / 'analysts' / slug
                folder.mkdir(parents=True, exist_ok=True)
                plan = folder / 'PLAN.md'
                plan.write_text(content, encoding='utf-8')
                (folder / 'DECISIONS.md').write_text('keep me\n', encoding='utf-8')
                return plan

            live_p = write_plan('os', 'live-seat', 'Workboard: 1 / working\nDispatcher: run:r1\nTouches: os#1\n')
            retired_p = write_plan('agy-om', 'om-om-renovation', '# Legacy title\nBody line\n')
            legacy_closed_p = write_plan('os', 'lab-setup', 'Workboard: 7 / closed\nDispatcher: run:r1\n')
            already_p = write_plan('os', 'already-done', 'Status: Closed (2026-12-16, analyst closed)\n# Done\n')
            malformed_p = write_plan('os', 'bad-marker', 'Status: broken\n# Bad\n')

            live = frozenset({('os', 'live-seat')})
            with patch('om_core.uidgid', return_value=(os.getuid(), os.getgid())):
                # Missing plan is a no-op returning 'missing'.
                self.assertEqual(
                    analyst_plans.mark_plan_closed(root, 'os', 'no-such-plan', owner_uid=os.getuid()),
                    'missing',
                )
                # Malformed marker refuses to overwrite.
                with self.assertRaisesRegex(ValueError, 'malformed_plan_status'):
                    analyst_plans.mark_plan_closed(root, 'os', 'bad-marker', owner_uid=os.getuid())

                # Backfill plan makes zero mutations.
                plan_out = analyst_plans.plan_backfill_closed(
                    root, owner_uid=os.getuid(), live_plans=live,
                    closed_date='2026-12-17', reason='retired plan backfill', apply=False,
                )
                self.assertEqual(plan_out['mode'], 'plan')
                self.assertEqual(plan_out['would_mark'], ['agy-om/om-om-renovation', 'os/lab-setup'])
                self.assertEqual(plan_out['marked'], [])
                self.assertEqual(plan_out['live'], ['os/live-seat'])
                self.assertEqual(plan_out['already_closed'], ['os/already-done'])
                self.assertEqual(plan_out['malformed'], ['os/bad-marker'])
                self.assertTrue(retired_p.read_text().startswith('# Legacy title\n'))

                # Backfill apply writes only the marker on retired plans and preserves all evidence files.
                apply_out = analyst_plans.plan_backfill_closed(
                    root, owner_uid=os.getuid(), live_plans=live,
                    closed_date='2026-12-17', reason='retired plan backfill', apply=True,
                )
                self.assertEqual(apply_out['mode'], 'apply')
                self.assertEqual(apply_out['marked'], ['agy-om/om-om-renovation', 'os/lab-setup'])
                self.assertEqual(
                    retired_p.read_text(),
                    'Status: Closed (2026-12-17, retired plan backfill)\n# Legacy title\nBody line\n',
                )
                self.assertTrue(legacy_closed_p.read_text().startswith('Status: Closed (2026-12-17, retired plan backfill)\n'))
                self.assertTrue(live_p.read_text().startswith('Workboard: 1 / working\n'))
                self.assertTrue(malformed_p.read_text().startswith('Status: broken\n'))
                self.assertEqual((retired_p.parent / 'DECISIONS.md').read_text(), 'keep me\n')

                # Repeat apply is idempotent.
                repeat_out = analyst_plans.plan_backfill_closed(
                    root, owner_uid=os.getuid(), live_plans=live,
                    closed_date='2026-12-17', reason='retired plan backfill', apply=True,
                )
                self.assertEqual(repeat_out['marked'], [])
                self.assertEqual(
                    repeat_out['already_closed'],
                    ['agy-om/om-om-renovation', 'os/already-done', 'os/lab-setup'],
                )
                # After backfill, only live-seat and bad-marker remain visible in read_open_plans.
                remaining = [f'{p.project}/{p.slug}' for p in analyst_plans.read_open_plans(root, owner_uid=os.getuid())]
                self.assertEqual(remaining, ['os/bad-marker', 'os/live-seat'])

    def test_1200_live_analyst_plans_handles_parse_orca_envelope_and_truncation(self):
        root = f'{c.HOME}/.local/share/ce-dev-analysts'
        ws_live = f'proj::{root}::workspace:live-1'
        ws_old = f'proj::{root}::workspace:old-1'
        scan = {'ok': True, 'records': [
            {'studied_repo': 'os', 'task_slug': 'live-plan', 'workspace_id': ws_live},
            {'studied_repo': 'os', 'task_slug': 'retired-plan', 'workspace_id': ws_old},
        ]}
        rows = [
            {'id': 'proj::' + root, 'path': root, 'isMainWorktree': True},
            {'id': ws_live, 'path': root, 'isMainWorktree': False},
        ]
        with patch('om_coordinator_launch.scan_folder_analyst_records', return_value=scan):
            # Real Native.orca parse_orca envelope (result.worktrees).
            self.assertEqual(
                analyst_plans.live_analyst_plans(
                    lambda *a, **k: {'ok': True, 'result': {'worktrees': rows, 'truncated': False}},
                    analysts_root=root,
                ),
                frozenset({('os', 'live-plan')}),
            )
            # Unwrapped _local_call payload.
            self.assertEqual(
                analyst_plans.live_analyst_plans(
                    lambda *a, **k: {'worktrees': rows, 'truncated': False},
                    analysts_root=root,
                ),
                frozenset({('os', 'live-plan')}),
            )
            # Fail closed on ok=False or truncated=True.
            self.assertIsNone(
                analyst_plans.live_analyst_plans(
                    lambda *a, **k: {'ok': False, 'result': {'worktrees': rows}},
                    analysts_root=root,
                ),
            )
            self.assertIsNone(
                analyst_plans.live_analyst_plans(
                    lambda *a, **k: {'ok': True, 'result': {'worktrees': rows, 'truncated': True}},
                    analysts_root=root,
                ),
            )

    def test_1200_mark_plan_closed_updates_workboard_and_rejects_concurrent_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / 'os' / 'analysts' / 'shipped-plan'
            folder.mkdir(parents=True)
            plan = folder / 'PLAN.md'
            plan.write_text(
                'Workboard: 2 / advising · note\nDispatcher: run:r1\nTouches: os#10\n',
                encoding='utf-8',
            )
            with patch('om_core.uidgid', return_value=(os.getuid(), os.getgid())):
                outcome = analyst_plans.mark_plan_closed(
                    root, 'os', 'shipped-plan',
                    owner_uid=os.getuid(), closed_date='2026-12-17', reason='analyst closed',
                )
            self.assertEqual(outcome, 'marked')
            self.assertEqual(
                plan.read_text(encoding='utf-8'),
                'Status: Closed (2026-12-17, analyst closed)\n'
                'Workboard: 2 / closed · note\nDispatcher: run:r1\nTouches: os#10\n',
            )

            # Concurrent edit between read and os.replace must fail closed and preserve the edit.
            folder2 = root / 'os' / 'analysts' / 'raced-plan'
            folder2.mkdir(parents=True)
            plan2 = folder2 / 'PLAN.md'
            plan2.write_text('Workboard: 1 / working\nOriginal\n', encoding='utf-8')
            real_fsync = os.fsync

            def race_during_fsync(fd):
                real_fsync(fd)
                plan2.write_text('Workboard: 2 / working\nConcurrent Analyst update\n', encoding='utf-8')

            with patch('om_core.uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch('os.fsync', side_effect=race_during_fsync):
                with self.assertRaisesRegex(ValueError, 'plan_modified_concurrently'):
                    analyst_plans.mark_plan_closed(
                        root, 'os', 'raced-plan',
                        owner_uid=os.getuid(), closed_date='2026-12-17', reason='retired plan backfill',
                    )
            self.assertEqual(plan2.read_text(encoding='utf-8'), 'Workboard: 2 / working\nConcurrent Analyst update\n')
            self.assertEqual([p.name for p in folder2.iterdir()], ['PLAN.md'])

            # Live recheck during backfill apply skips a plan whose Analyst started concurrently.
            with patch('om_core.uidgid', return_value=(os.getuid(), os.getgid())):
                res = analyst_plans.plan_backfill_closed(
                    root, owner_uid=os.getuid(), live_plans=frozenset(),
                    closed_date='2026-12-17', reason='retired plan backfill', apply=True,
                    live_recheck=lambda: frozenset({('os', 'raced-plan')}),
                )
            self.assertEqual(res['marked'], [])
            self.assertIn('os/raced-plan', res['live'])
            self.assertTrue(plan2.read_text(encoding='utf-8').startswith('Workboard: 2 / working\n'))


class AnalystPlansGithubUserTests(unittest.TestCase):
    def test_touches_qualifies_unqualified_repos_with_github_user_not_linux_owner(self):
        with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'):
            refs, complete = analyst_plans._touches(b'Touches: os#12, app#5, other/lib#9\n')
        self.assertTrue(complete)
        self.assertEqual(refs, (('alex-dev/os', 12), ('alex-dev/app', 5), ('other/lib', 9)))

        with patch.object(c, 'OWNER', 'j3w1'), patch.object(c, 'GITHUB_USER', 'j3w1'):
            refs, complete = analyst_plans._touches(b'Touches: os#12\n')
        self.assertTrue(complete)
        self.assertEqual(refs, (('j3w1/os', 12),))

    def test_mixed_case_github_user_touches_roundtrips_through_issue_states_and_close_all(self):
        import json

        with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'Alex-Dev'):
            refs, complete = analyst_plans._touches(b'Touches: os#12\n')
        self.assertTrue(complete)
        self.assertEqual(refs, (('Alex-Dev/os', 12),))

        for returned_slug in ('Alex-Dev/os', 'alex-dev/os'):
            with self.subTest(returned_slug=returned_slug):
                payload = json.dumps({
                    'data': {
                        'r0': {
                            'nameWithOwner': returned_slug,
                            'issue': {'number': 12, 'state': 'CLOSED'},
                        },
                    },
                })
                states = analyst_plans.github_issue_states(refs, lambda *a, **kw: (0, payload, ''))
                self.assertEqual(states, {('Alex-Dev/os', 12): 'CLOSED'})
                plan = analyst_plans.OpenPlan(
                    project='os', slug='done-plan',
                    touches=refs, touches_complete=True,
                    unfiled=(), unfiled_complete=True, status_complete=True,
                )
                ready = analyst_plans.close_all_plans([plan], states.get)
                self.assertEqual([p.slug for p in ready], ['done-plan'])

        wrong_owner = json.dumps({
            'data': {
                'r0': {
                    'nameWithOwner': 'alex/os',
                    'issue': {'number': 12, 'state': 'CLOSED'},
                },
            },
        })
        self.assertEqual(analyst_plans.github_issue_states(refs, lambda *a, **kw: (0, wrong_owner, '')), {})


if __name__ == "__main__":
    unittest.main()
