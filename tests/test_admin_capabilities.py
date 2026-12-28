"""Mocked work.yolo capability and the GitHub body-editor observation extension."""
import copy
from dataclasses import replace
import re
import unittest
from unittest.mock import patch

import support
import om_admin_callers as callers
import om_admin_capabilities as caps
import om_admin_fam_github as github
from om_admin_exec import StepError

CTX = {'projects': {'fixture', 'os'}, 'policy': {}}




class RoleSwitchBudgetTests(unittest.TestCase):
    def test_switch_target_action_is_explicit_and_excludes_route_overrides(self):
        cap = caps.get('dev.roles.switch')
        target = {'role': 'lead', 'project': 'fixture'}
        for options in ({}, {'model': 'claude-opus-5-5', 'effort': 'high'},
                        {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'},
                        {'action': 'bring-back'}):
            args = {'targets': [dict(target, **options)]}
            self.assertEqual(cap.validate(args, CTX), args)
        for options in ({'action': 'switch'}, {'action': None}, {'action': ['bring-back']},
                        {'action': 'bring-back', 'agent': 'claude'},
                        {'action': 'bring-back', 'model': 'claude-opus-5-5'},
                        {'action': 'bring-back', 'effort': 'high'}):
            with self.subTest(options=options), self.assertRaises(caps.Invalid):
                cap.validate({'targets': [dict(target, **options)]}, CTX)

    def test_director_switch_retains_its_provider_choices(self):
        cap = caps.get('dev.roles.switch')
        args = {'targets': [{'role': 'director', 'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}]}
        self.assertEqual(cap.validate(args, CTX), args)

    def test_maximum_valid_batch_fits_the_front_and_larger_batches_are_split(self):
        import om_admin
        import om_roles_thin as om_roles
        from om_hermes_broker import OWNER_UNIT_COLLECTION_SECONDS

        cap = caps.get('dev.roles.switch')
        limit = cap.inputs['targets'].max
        runtime = next(int(arg.split('=')[-1]) for arg in om_admin.front_argv('op-' + 'a' * 12, cap)
                       if arg.startswith('--property=RuntimeMaxSec='))
        target = (om_roles.SWITCH_TARGET_SECONDS + om_roles.ROLE_NATIVE_TIMEOUT_SECONDS
                  + OWNER_UNIT_COLLECTION_SECONDS)
        available = runtime - caps.SWITCH_FRONT_MARGIN_SECONDS
        self.assertEqual(limit, 8)
        self.assertLessEqual(limit * target, available)
        self.assertGreater((limit + 1) * target, available)
        self.assertIn('--property=RuntimeMaxSec=1800', om_admin.front_argv('op-' + 'a' * 12, caps.get('work.handover')))
        projects = ['fixture-' + str(n) for n in range(2 * limit + 1)]
        targets = [{'role': 'lead', 'project': project} for project in projects]
        ctx = {'projects': projects}
        self.assertEqual(cap.validate({'targets': targets[:limit]}, ctx), {'targets': targets[:limit]})
        with self.assertRaisesRegex(caps.Invalid, 'split into 3 batches'):
            cap.validate({'targets': targets}, ctx)


class RelayWorkCapabilityTests(unittest.TestCase):
    def test_relay_peer_is_registered_only_for_owner_work_handover(self):
        self.assertIn('relay', caps.PEERS)
        self.assertEqual({cap.id for cap in caps.CAPABILITIES if 'relay' in cap.peers},
                         {'work.handover', 'work.how_decided'})
        self.assertEqual(caps.problems(), [])
        self.assertNotIn('relay', caps.get('owner.exec').peers)

    def test_registering_the_relay_cannot_authorize_owner_execution(self):
        rows = tuple(replace(cap, peers=(*cap.peers, 'relay')) if cap.id == 'owner.exec' else cap
                     for cap in caps.CAPABILITIES)
        with patch.object(caps, 'CAPABILITIES', rows):
            self.assertIn('owner.exec: the relay only hands over verified owner work', caps.problems())

    def test_unknown_peer_names_still_fail_the_catalog_check(self):
        rows = tuple(replace(cap, peers=(*cap.peers, 'unregistered-peer'))
                     if cap.id == 'work.handover' else cap for cap in caps.CAPABILITIES)
        with patch.object(caps, 'CAPABILITIES', rows):
            self.assertIn('work.handover: unknown peer', caps.problems())


class YoloCapabilityTests(unittest.TestCase):
    def test_optional_handover_yolo_is_boolean_and_does_not_allow_an_objective_claim(self):
        cap = caps.get('work.handover')
        args = {'summary': 'Implement the recorded issue', 'project': 'fixture', 'yolo': True}
        self.assertEqual(cap.validate(args, CTX), args)
        self.assertEqual(cap.validate({'summary': 'A normal handover'}, CTX), {'summary': 'A normal handover'})
        for bad in (dict(args, yolo='true'), dict(args, objective='some-other-objective')):
            with self.assertRaises(caps.Invalid):
                cap.validate(bad, CTX)

    def test_fixed_owner_source_capability_and_no_default_widening_or_renewal(self):
        self.assertIn('work.yolo', caps.RETIRED)
        self.assertNotIn('work.yolo', caps.HERMES_CAPABILITIES)
        observation = caps.get('github.attribution')
        self.assertEqual(observation.validate({'repo': f'{support.c.GITHUB_USER}/fixture', 'object': 'issue', 'number': 164,
                                               'body_editors': True}, CTX)['body_editors'], True)
        with self.assertRaises(caps.Invalid):
            observation.validate({'repo': f'{support.c.GITHUB_USER}/fixture', 'object': 'issue_comment', 'id': 1,
                                  'body_editors': True}, CTX)

    def test_body_editors_paginate_and_compare_both_owner_login_and_numeric_id(self):
        step = {'owner': support.c.GITHUB_USER, 'owner_id': 77}
        issue = {'node_id': 'fixture-node', 'body': 'scope'}
        def reply(editors, next_page=False, cursor=None, total=3):
            return (200, {}, {'data': {'node': {'body': 'scope', 'userContentEdits': {
                'nodes': [{'editor': editor, 'editedAt': '2026-10-19T00:00:00Z', 'deletedAt': None} for editor in editors],
                'totalCount': total, 'pageInfo': {'hasNextPage': next_page, 'endCursor': cursor}}}}})
        other_login = 'agent' if support.c.GITHUB_USER.casefold() != 'agent' else 'agent2'
        pages = [reply([{'login': support.c.GITHUB_USER, 'databaseId': 77}], True, 'page2'),
                 reply([{'login': support.c.GITHUB_USER, 'databaseId': 78}, {'login': other_login, 'databaseId': 77}])]
        with patch.object(github, 'gh', side_effect=pages) as read:
            rows = github.body_editors(step, 'fixture', issue)
        self.assertEqual([r['owner'] for r in rows], [True, False, False])
        self.assertEqual(read.call_args_list[1].args[3]['variables']['after'], 'page2')

    def test_unavailable_incomplete_changed_and_hidden_edit_history_fail_closed(self):
        step = {'owner': support.c.GITHUB_USER, 'owner_id': 77}
        issue = {'node_id': 'fixture-node', 'body': 'scope'}
        base = {'data': {'node': {'body': 'scope', 'userContentEdits': {'nodes': [], 'totalCount': 0,
                'pageInfo': {'hasNextPage': False, 'endCursor': None}}}}}
        partial = copy.deepcopy(base)
        partial['data']['node']['userContentEdits']['totalCount'] = 1
        changed = copy.deepcopy(base)
        changed['data']['node']['body'] = 'other'
        for result in ({'errors': [{'message': 'fixture denied'}]}, {}, partial, changed):
            with patch.object(github, 'gh', return_value=(200, {}, result)), self.assertRaises(StepError):
                github.body_editors(step, 'fixture', issue)
        hidden = copy.deepcopy(base)
        edits = hidden['data']['node']['userContentEdits']
        edits.update(nodes=[{'editor': {'login': support.c.GITHUB_USER, 'databaseId': 77},
                             'editedAt': '2026-10-19T00:00:00Z', 'deletedAt': '2026-10-19T01:00:00Z'}], totalCount=1)
        with patch.object(github, 'gh', return_value=(200, {}, hidden)):
            self.assertFalse(github.body_editors(step, 'fixture', issue)[0]['owner'])


class AdminGitHubUserSettingsTests(unittest.TestCase):
    """os#2: admin capability repo validation and git family follow GITHUB_USER; OS release REPO stays fixed."""

    def test_repo_validation_and_git_family_follow_configured_github_user(self):
        import om_admin_fam_dev as fam_dev
        import om_admin_fam_git as fam_git
        import om_core
        import om_kit
        from om_admin_families import PlanError

        # Configured repositories follow the deployment. The release upstream stays fixed.
        self.assertEqual(fam_git.OWNER_REPO, f'{support.c.GITHUB_USER}/')
        self.assertEqual(fam_git.repo_of('os'), f'{support.c.GITHUB_USER}/os')
        self.assertEqual(fam_git.remote_url('os'), f'https://github.com/{support.c.GITHUB_USER}/os.git')
        self.assertEqual(fam_dev.REPO, om_kit.RELEASE_REPO)
        self.assertEqual(fam_dev.REPO, 'j3w1/os')
        self.assertEqual(
            caps.get('github.main').validate({'repo': f'{support.c.GITHUB_USER}/os'}, CTX)['repo'],
            f'{support.c.GITHUB_USER}/os',
        )

        # Non-default GITHUB_USER switches owner repo validation, work reference URLs, and git repo/remote URLs.
        with patch.object(om_core, 'GITHUB_USER', 'alex'), \
                patch.object(caps, 'GITHUB_USER', 'alex'), \
                patch.object(fam_git, 'GITHUB_USER', 'alex'):
            self.assertEqual(
                caps.get('github.main').validate({'repo': 'alex/os'}, CTX)['repo'],
                'alex/os',
            )
            with self.assertRaisesRegex(caps.Invalid, r'must be alex/<name>'):
                caps.get('github.main').validate({'repo': 'j3w1/os'}, CTX)

            work_caps = caps._work_capabilities()
            handover = work_caps['work.handover']
            validated = handover.validate(
                {'summary': 'check', 'references': ['https://github.com/alex/os/issues/2']}, CTX,
            )
            self.assertEqual(validated['references'], ['https://github.com/alex/os/issues/2'])
            with self.assertRaises(caps.Invalid):
                handover.validate(
                    {'summary': 'check', 'references': ['https://github.com/j3w1/os/issues/2']}, CTX,
                )

            self.assertEqual(fam_git.repo_of('os'), 'alex/os')
            self.assertEqual(fam_git.remote_url('os'), 'https://github.com/alex/os.git')

            # OS upstream release REPO stays fixed to om_kit.RELEASE_REPO ('j3w1/os'); alex/os bindings are refused.
            self.assertEqual(fam_dev.REPO, 'j3w1/os')
            sha_a, sha_b, sha_c = 'a' * 40, 'b' * 40, 'c' * 40
            bad_merge_binding = {
                'repo': 'alex/os', 'base': sha_a, 'candidate': sha_b,
                'answered_at': 1700000000.0, 'answer_date': 1700000000,
            }
            with self.assertRaises(PlanError) as merge_err:
                fam_dev.verify_ship_merge(None, sha_c, bad_merge_binding)
            self.assertEqual(merge_err.exception.code, 'ship_binding')

            bad_release_binding = {
                'repo': 'alex/os', 'tag': 'v0.6.1', 'commit': sha_a,
                'archive_sha256': '0' * 64, 'manifest_digest': '1' * 64,
                'answered_at': 1700000000.0, 'answer_date': 1700000000,
            }
            with self.assertRaises(PlanError) as rel_err:
                fam_dev.verify_ship_release({'release': {'tag': 'v0.6.1'}}, bad_release_binding)
            self.assertEqual(rel_err.exception.code, 'ship_binding')

    def test_github_labels_delete_protects_os_workflow_labels_using_github_user(self):
        import om_core

        ctx = {'repos': {'alex-dev/os', 'alex-dev/app'}, 'projects': {'os', 'app'}}
        cap = caps.get('github.labels.delete')
        with patch.object(om_core, 'OWNER', 'alex'), \
                patch.object(om_core, 'GITHUB_USER', 'alex-dev'), \
                patch.object(caps, 'GITHUB_USER', 'alex-dev'):
            for label in ('wait:release', 'on-hold:owner', 'priority:now', 'release:0.6.700'):
                with self.subTest(label=label), self.assertRaises(caps.Invalid) as err:
                    cap.validate({'repo': 'alex-dev/os', 'names': [label], 'reason': 'cleanup'}, ctx)
                self.assertEqual(err.exception.code, 'protected_label')
            with self.assertRaises(caps.Invalid) as err:
                cap.validate({'repo': 'alex/os', 'names': ['stale'], 'reason': 'cleanup'}, ctx)
            self.assertEqual(err.exception.code, 'repo')
            validated = cap.validate({'repo': 'alex-dev/app', 'names': ['wait:custom'], 'reason': 'cleanup'}, ctx)
            self.assertEqual(validated['repo'], 'alex-dev/app')

        with patch.object(om_core, 'OWNER', 'j3w1'), \
                patch.object(om_core, 'GITHUB_USER', 'j3w1'), \
                patch.object(caps, 'GITHUB_USER', 'j3w1'):
            with self.assertRaises(caps.Invalid) as err:
                cap.validate({'repo': 'j3w1/os', 'names': ['wait:release'], 'reason': 'cleanup'}, CTX)
            self.assertEqual(err.exception.code, 'protected_label')

    def test_work_references_pattern_built_on_read_from_active_github_user(self):
        import om_settings

        alt = dict(om_settings.fallback_values(), linux_user='alex', github_user='alex-dev', owner_name='Alex')
        with patch.object(om_settings, 'core_snapshot', return_value=alt):
            for cap_id in ('work.handover', 'work.how_decided'):
                with self.subTest(cap_id=cap_id):
                    cap = caps.get(cap_id)
                    desc = cap.describe()
                    pat = desc['inputs']['references']['pattern']
                    self.assertIn(re.escape('alex-dev'), pat)
                    self.assertNotIn('j3w1', pat)
                    pub_pat = cap.describe(public_defaults=True)['inputs']['references']['pattern']
                    self.assertIn('j3w1', pub_pat)
                    args = {'summary': 'check', 'project': 'os', 'references': ['https://github.com/alex-dev/os/issues/2']}
                    self.assertEqual(cap.validate(args, CTX)['references'], args['references'])
                    with self.assertRaises(caps.Invalid):
                        cap.validate(
                            {'summary': 'check', 'project': 'os', 'references': ['https://github.com/j3w1/os/issues/2']},
                            CTX,
                        )


if __name__ == '__main__':
    unittest.main()
