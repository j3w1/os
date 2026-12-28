"""End-to-end regressions for Director ship confirmation cards and post-merge dev.release.install (#590 item 15)."""
import support  # noqa: F401
import contextlib
import copy
import datetime
import hashlib
import io
import json
import os
import pathlib
import subprocess
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import om_admin as adm
import om_admin_callers as callers
import om_admin_credential as cred
import om_admin_exec as executor
import om_admin_fam_dev as dev
import om_admin_store as st
import om_decisions as decisions
import om_kit
from om_work import status as om_status
import om_owner_requests as q
import om_telegram_relay as relay
import test_confirm_cards as card_fixtures

ROOT = pathlib.Path(__file__).resolve().parents[1]
REASON = 'Ship OS 5.0.3 after release checks and PR merge.'
REAL_MERGED_RELEASE_PR = dev.merged_release_pr
# Ship cards bind to the public OS upstream, independently of the administrator login.
OS_REPO = 'j3w1/os'


def _iso_utc(ts, *, offset='Z'):
    stamp = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
    base = stamp.strftime('%Y-%m-%dT%H:%M:%S')
    return base + offset


def _git(repo, *args, env=None):
    base_env = {'PATH': '/usr/bin:/bin', 'GIT_AUTHOR_NAME': 'Fixture', 'GIT_AUTHOR_EMAIL': 'fixture@example.com',
                'GIT_COMMITTER_NAME': 'Fixture', 'GIT_COMMITTER_EMAIL': 'fixture@example.com',
                'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null'}
    if env:
        base_env.update(env)
    proc = subprocess.run(['/usr/bin/git', '-C', str(repo), *args], capture_output=True, text=True, env=base_env)
    if proc.returncode != 0:
        raise AssertionError('git ' + ' '.join(args) + ' failed: ' + proc.stderr)
    return proc.stdout.strip()


def _write_files(repo, files):
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode('utf-8'))


def _manifest_for(repo):
    tracked = sorted(_git(repo, 'ls-files').splitlines())
    lines = []
    for rel in tracked:
        if rel == 'SHA256SUMS':
            continue
        digest = hashlib.sha256((repo / rel).read_bytes()).hexdigest()
        lines.append(f'{digest}  {rel}')
    return '\n'.join(lines) + '\n'


def _commit_with_manifest(repo, message, files=None, *, manifest=True):
    if files:
        _write_files(repo, files)
        _git(repo, 'add', *files.keys())
    if manifest:
        (repo / 'SHA256SUMS').write_text(_manifest_for(repo), encoding='utf-8')
        _git(repo, 'add', 'SHA256SUMS')
    _git(repo, 'commit', '-q', '-m', message)
    return _git(repo, 'rev-parse', 'HEAD')


class ShipInstallCase(card_fixtures.CardCase):
    def setUp(self):
        with patch.dict(card_fixtures.test_admin.POLICY['owner'], login=adm.c.GITHUB_USER):
            super().setUp()
        self.repo = self.tmp / 'repo'
        self.repo.mkdir()
        _git(self.repo, 'init', '-q', '-b', 'main')
        self.base_sha = _commit_with_manifest(self.repo, 'Base 5.0.2', {
            'VERSION': '5.0.2\n',
            'README.md': 'OS\n',
            'install.sh': '#!/bin/sh\necho base\n',
            'kit/lib/om_demo.py': 'VALUE = 1\n',
        })
        self.base_tree = _git(self.repo, 'rev-parse', 'HEAD^{tree}')
        self.installed = {'version': '5.0.2', 'commit': self.base_sha, 'tree': self.base_tree}
        self.main_sha = self.base_sha
        self.checks = {'passed': 2, 'failing': [], 'pending': []}
        self.pr = None
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(adm.time, 'time', lambda: self.now))
        stack.enter_context(patch.object(om_kit, 'installed_release', lambda: dict(state='ok', version=self.installed['version'])))
        stack.enter_context(patch.object(om_kit, 'source_root', lambda: self.repo))
        stack.enter_context(patch.object(om_kit, '_reader_root', lambda: False))
        stack.enter_context(patch.object(om_kit, 'github_main', lambda: self.main_sha))
        stack.enter_context(patch.object(dev, 'installed_identity', lambda: dict(self.installed)))
        stack.enter_context(patch.object(dev, 'commit_checks', lambda sha: copy.deepcopy(self.checks)))
        stack.enter_context(patch.object(dev, 'merged_release_pr', self._fake_pr))
        stack.enter_context(patch.object(dev, 'fetch_main', lambda checkout: None))

    def _fake_pr(self, sha):
        if self.pr is None:
            raise dev.PlanError('pr_missing', sha[:12] + ' has no merged release pull request.')
        if callable(self.pr):
            return self.pr(sha)
        return copy.deepcopy(self.pr)

    def make_candidate(self, files=None, *, branch='orca/ship-503', base=None):
        _git(self.repo, 'checkout', '-q', '-B', branch, base or self.base_sha)
        return _commit_with_manifest(self.repo, 'Release 5.0.3 candidate', files or {
            'VERSION': '5.0.3\n',
            'kit/lib/om_demo.py': 'VALUE = 2\n',
        })

    def merge_pr(self, head_sha, *, base_sha=None, pr_number=599, merged_at=None):
        base_sha = base_sha or self.base_sha
        _git(self.repo, 'checkout', '-q', '-B', 'main', base_sha)
        _git(self.repo, 'merge', '-q', '--no-ff', '-m', f'Merge pull request #{pr_number}', head_sha)
        merge_sha = _git(self.repo, 'rev-parse', 'HEAD')
        self.main_sha = merge_sha
        self.pr = {'number': pr_number, 'head_sha': head_sha, 'merge_commit_sha': merge_sha,
                   'base_ref': 'main',
                   'merged_at': merged_at if merged_at is not None else _iso_utc(self.now + 60)}
        return merge_sha

    def ship_propose(self, candidate_sha, *, client_ref='ship-503', reason=REASON, role='director', project=None):
        return self.propose('dev.release.install', {'sha': candidate_sha}, reason=reason,
                            client_ref=client_ref, role=role, project=project)

    def ship_approve(self, candidate_sha, *, option=0, client_ref='ship-503'):
        card_id = self.ship_propose(candidate_sha, client_ref=client_ref)['card']
        row = self.tap(self.shown(card_id), option=option)
        return self.deliver(row['id'])

    def ship_install(self, card_id, sha=None, *, args=None, client_ref='install-503', role='director', project=None):
        payload = {'sha': sha} if args is None else args
        return self.send({'v': 1, 'op': 'operation.request', 'sender': self.sender(role, project),
                          'capability': 'dev.release.install', 'args': payload, 'client_ref': client_ref,
                          'authority': {'request': card_id}})['result']


class ShipCardProposalAndVerifierTests(ShipInstallCase):
    def test_ship_proposal_seals_question_card_and_grants_no_effect_on_tap(self):
        cand = self.make_candidate()
        reply = self.ship_propose(cand)
        self.assertEqual(reply, {'card': reply['card'], 'state': 'waiting_card', 'expires_at': self.now + 86400})
        row = self.requests.get(reply['card'])
        self.assertEqual((row['kind'], row['state'], row['options'], row['decision_origin']),
                         ('question', 'open', ['Ship it', 'Decline'], 'owner-card'))
        self.assertEqual(row['thread'], {'project': 'os', 'task': 'Director', 'route': 'standalone'})
        self.assertEqual(row['decision']['binding'], {'repo': OS_REPO, 'candidate': cand, 'base': self.base_sha})
        self.assertEqual(row['decision_seal'], st.digest(row['decision']))
        for piece in (OS_REPO, cand, self.base_sha, 'normal release gate', adm.c.DEV_HOST):
            self.assertIn(piece, row['question'])
        # Telegram rendering: two buttons only (Ship it / Decline), no follow-up buttons, card text includes bindings.
        shown = self.shown(row['id'])
        buttons = relay.Relay._owner_buttons(shown)
        self.assertEqual([[b['text'] for b in line] for line in buttons], [['✅ Ship it'], ['🚫 Decline']])
        rendered = relay.Relay._owner_text(shown)
        self.assertIn(cand, rendered)
        self.assertIn(self.base_sha, rendered)
        # Live owner card projection validates and displays open ship card; tampered seal refuses.
        live = om_status._live_owner_card(shown, self.store.state()['epoch'], self.now + 1)
        self.assertEqual((live['kind'], live['options']), ('question', ['Ship it', 'Decline']))
        tampered = copy.deepcopy(shown)
        tampered['decision']['binding']['base'] = '0' * 40
        with self.assertRaises(ValueError):
            om_status._live_owner_card(tampered, self.store.state()['epoch'], self.now + 1)
        # Free-text reply and follow-up mode are refused on the ship card.
        with self.assertRaises(q.Refused):
            self.requests.answer(nonce=shown['card']['nonce'], message_id=shown['card']['message_id'],
                                 owner=card_fixtures.OWNER, chat=card_fixtures.OWNER,
                                 source={'kind': 'telegram', 'update_id': 999, 'message_id': shown['card']['message_id'],
                                         'date': int(self.now)}, answer='Ship it')
        with self.assertRaises(q.Refused):
            self.requests.card_followup(nonce=shown['card']['nonce'], message_id=shown['card']['message_id'],
                                        owner=card_fixtures.OWNER,
                                        source={'kind': 'telegram', 'update_id': 999, 'message_id': shown['card']['message_id'],
                                                'date': int(self.now)}, action='q')
        # Tap Ship it + deliver: grants NO effect on tap, sends notice, stays unspent!
        answered = self.tap(shown, option=0)
        delivered = self.deliver(answered['id'])
        self.assertEqual((delivered['state'], delivered['answer'], delivered['answer_option']),
                         ('delivered', 'Ship it', 0))
        self.assertNotIn('confirm_operation', delivered)
        self.assertNotIn('confirm_refused', delivered)
        self.assertEqual(self.card_ops(), [])
        self.assertEqual(self.launches(), [])
        self.assertIn('Nothing ran yet', self.native.sent[-1][1])
        self.assertIn('Run the release checks, merge the release PR, then request '
                      'dev.release.install with the exact merged SHA and authority {"request": "'
                      + row['id'] + '"}', self.native.sent[-1][1])
        # Direct admit_card on a ship card refuses and runs nothing.
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.admin.admit_card(row['id'])
        self.assertEqual(self.card_ops(), [])

    def test_plain_agent_question_with_ship_it_and_generic_decision_card_grant_no_install_eligibility(self):
        cand = self.make_candidate()
        merge_sha = self.merge_pr(cand)
        # 1. Agent-authored plain question with identical Ship it / Decline options.
        plain = self.requests.create(
            thread={'project': 'os', 'task': 'Director', 'route': 'standalone'},
            source={'kind': 'orca', 'observed': self.native.terminals['term_director']},
            reference='plain-ship-attempt', revision='1',
            question='Ship release candidate ' + cand + ' on main base ' + self.base_sha,
            options=['Ship it', 'Decline'], epoch=self.store.state()['epoch'])
        plain_shown = self.shown(plain['id'])
        self.tap(plain_shown, option=0)
        self.deliver(plain['id'])
        self.assertEqual(self.requests.get(plain['id'])['answer'], 'Ship it')
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.ship_install(plain['id'], merge_sha)
        # 2. Ordinary approved kind=decision card (dev.reboot) cannot authorize dev.release.install.
        reboot = self.deliver(self.approved('dev.reboot')['id'])
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.ship_install(reboot['id'], merge_sha)
        # 3. Standing duty refuses dev.release.install (all arg forms).
        for args in ({}, {'sha': merge_sha}, {'sha': merge_sha, 'override_failed_checks': True, 'consequence': 'force'}):
            with self.subTest(duty_args=args), self.assertRaises(adm.Refusal):
                self.send({'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
                           'capability': 'dev.release.install', 'args': args, 'client_ref': 'duty-ship',
                           'authority': {'duty': callers.DIRECTOR_DUTY}})
        # 4. Non-Director roles cannot propose or execute ship install.
        for role, project in (('lead', 'pod'), ('lead', 'os')):
            with self.assertRaises(adm.Refusal):
                self.ship_propose(cand, role=role, project=project, client_ref='lead-propose')
        self.main_sha = self.base_sha
        approved = self.ship_approve(cand)
        self.main_sha = merge_sha
        for role, project in (('lead', 'pod'), ('lead', 'os')):
            with self.assertRaisesRegex(adm.Refusal, 'director_scope_refused'):
                self.ship_install(approved['id'], merge_sha, role=role, project=project)
        self.assertEqual([op for op in self.card_ops() if op['capability'] == 'dev.release.install'], [])


class ShipMergeVerificationTests(ShipInstallCase):
    def test_reissue_for_corrected_candidate_before_merge(self):
        original = self.make_candidate()
        self.ship_approve(original)
        corrected = _commit_with_manifest(self.repo, 'Fix hosted test', {'tests/test_demo.py': 'assert True\n'})
        approved = self.ship_approve(corrected, client_ref='ship-corrected')
        merge = self.merge_pr(corrected)
        reply = self.ship_install(approved['id'], merge)
        self.assertEqual(reply['op']['state'], 'running')

    def test_reissue_for_corrected_candidate_after_merge_seals_and_installs_exact_main(self):
        original = self.make_candidate()
        old_card = self.ship_approve(original)
        corrected = _commit_with_manifest(self.repo, 'Fix hosted test', {'tests/test_demo.py': 'assert True\n'})
        merged_at = _iso_utc(self.now + 60)
        merge = self.merge_pr(corrected, merged_at=merged_at)
        pr = self.pr
        self.now += 120
        approved = self.ship_approve(corrected, client_ref='ship-corrected')

        self.assertEqual(approved['decision']['binding'], {
            'repo': OS_REPO, 'candidate': corrected, 'base': self.base_sha, 'merge': merge,
        })
        self.assertIn('Merged main commit: ' + merge, approved['question'])
        self.assertIn(merge, self.native.sent[-1][1])
        with patch.object(dev, 'fetch_main') as fetch, self.assertRaises(adm.Refusal) as old:
            self.ship_install(old_card['id'], merge)
        self.assertEqual(old.exception.code, 'head_mismatch')
        fetch.assert_not_called()
        self.assertEqual(self.launches(), [])
        self.assertEqual(self.card_ops(), [])
        other_merge = self.merge_pr(corrected, pr_number=600, merged_at=merged_at)
        with self.assertRaises(adm.Refusal) as wrong_merge:
            self.ship_install(approved['id'], other_merge)
        self.assertEqual(wrong_merge.exception.code, 'merge_mismatch')
        self.main_sha = merge
        self.pr = {**pr, 'head_sha': original}
        with self.assertRaises(adm.Refusal) as wrong_pr:
            self.ship_install(approved['id'], merge)
        self.assertEqual(wrong_pr.exception.code, 'pr_mismatch')
        self.pr = {**pr, 'merged_at': _iso_utc(self.now + 60)}
        with self.assertRaises(adm.Refusal) as late_merge:
            self.ship_install(approved['id'], merge)
        self.assertEqual(late_merge.exception.code, 'pr_order')
        self.pr = pr
        self.checks['failing'] = ['release']
        with self.assertRaises(adm.Refusal) as failed_checks:
            self.ship_install(approved['id'], merge)
        self.assertEqual(failed_checks.exception.code, 'checks_failing')
        self.assertFalse(self.launches())
        self.checks['failing'] = []

        reply = self.ship_install(approved['id'], merge)
        op = self.store.read(reply['op']['id'])
        self.assertEqual((op['args'], op['state']), ({'sha': merge}, 'running'))
        step = json.loads(cred.deliver(op['steps'][0]['unit'], 'step', self.store))
        self.assertEqual(step['facts']['commit'], merge)
        self.assertEqual(step['facts']['ship']['base'], self.base_sha)

    def test_direct_candidate_merge_and_delayed_two_hour_tap_admit_with_launcher_proof_and_install_only(self):
        cand = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'Docs-only release\n'})
        approved = self.ship_approve(cand, client_ref='ship-direct')
        # Advance clock two hours across PR review/merge (well within 24h ship window).
        self.now += 7200
        merged_at = _iso_utc(self.now - 10)
        merge_sha = self.merge_pr(cand, pr_number=601, merged_at=merged_at)
        reply = self.ship_install(approved['id'], merge_sha, client_ref='install-direct')
        op = self.store.read(reply['op']['id'])
        self.assertEqual((op['capability'], op['args'], op['state']), ('dev.release.install', {'sha': merge_sha}, 'running'))
        self.assertEqual(op['plan']['facts']['ship'], {
            'repo': OS_REPO, 'base': self.base_sha, 'candidate': cand,
            'head': cand, 'pr': 601, 'merged_at': merged_at})
        row = self.requests.get(approved['id'])
        self.assertEqual(row['confirm_operation'], op['id'])
        self.assertEqual(row['confirm_commit'], {'capability': 'dev.release.install', 'sha': merge_sha, 'operation': op['id']})
        # Step carries authenticated root launch proof through credential delivery!
        self.assertTrue(op['steps'][0].get('caller_native'))
        step_bytes = cred.deliver(op['steps'][0]['unit'], 'step', self.store)
        step = json.loads(step_bytes)
        self.assertEqual(step['caller_native'], op['steps'][0]['caller_native'])
        self.assertEqual(step['args'], {'sha': merge_sha})
        self.assertEqual(step['facts']['commit'], merge_sha)
        argv = dev.apply_argv(self.tmp / 'tree', ('INSTALL',), ())
        self.assertIn('INSTALL', argv)
        self.assertNotIn('REPLACE', argv)
        self.assertNotIn('DRAINED', argv)
        with self.assertRaises(dev.StepError):
            dev.apply_argv(self.tmp / 'tree', ('REPLACE',), ())
        with self.assertRaises(dev.StepError):
            dev.apply_argv(self.tmp / 'tree', ('DRAINED',), ())
        # Director can inspect the card-admitted operation via operation.show.
        shown = self.send({'v': 1, 'op': 'operation.show', 'sender': self.sender('director'), 'id': op['id']})
        self.assertEqual(shown['result']['op']['id'], op['id'])

    def test_answer_must_strictly_precede_merged_at_and_refuse_malformed_or_ambiguous_order(self):
        cand = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'Order check\n'})
        self.now = 1790003600.4
        approved = self.ship_approve(cand, client_ref='ship-order')
        merge_sha = self.merge_pr(cand, pr_number=615, merged_at=_iso_utc(1790003601))
        bad_timestamps = (
            ('merged before tap', _iso_utc(1790003599)),
            ('same second as tap (ambiguous)', _iso_utc(1790003600)),
            ('sub-second inside same whole Telegram second', _iso_utc(1790003600, offset='.750000Z')),
            ('naive without timezone', _iso_utc(1790003660, offset='')),
            ('date only', _iso_utc(1790003660)[:10]),
            ('nonsense string', 'not-a-timestamp'),
            ('invalid calendar date', '2026-02-30T16:35:00Z'),
            ('overflow positive offset minute', '2026-09-21T16:35:00+00:60'),
            ('overflow negative offset minute', '2026-09-21T16:35:00-00:60'),
            ('overflow offset hour 24', '2026-09-21T16:35:00+24:00'),
            ('empty string', ''),
        )
        for label, stamp in bad_timestamps:
            self.pr = {'number': 615, 'head_sha': cand, 'merge_commit_sha': merge_sha,
                       'base_ref': 'main', 'merged_at': stamp}
            with self.subTest(case=label), self.assertRaisesRegex(adm.Refusal, 'merged_at'):
                self.ship_install(approved['id'], merge_sha, client_ref='bad-order')
        self.assertEqual(self.card_ops(), [])
        # Strictly after both answered_at (1790003600.4) and answer_date (1790003600): next whole second succeeds!
        self.pr = {'number': 615, 'head_sha': cand, 'merge_commit_sha': merge_sha,
                   'base_ref': 'main', 'merged_at': _iso_utc(1790003601)}
        reply = self.ship_install(approved['id'], merge_sha, client_ref='good-order')
        self.assertEqual(reply['op']['state'], 'running')

    def test_wrong_words_wrong_sha_bad_merge_forms_all_refuse(self):
        cand = self.make_candidate({'VERSION': '5.0.3\n', 'kit/lib/om_demo.py': 'VALUE = 4\n'})
        # 1. Declined card refuses.
        declined = self.ship_approve(cand, option=1, client_ref='ship-declined')
        other = self.make_candidate({'VERSION': '5.0.4\n'}, branch='orca/unapproved')
        merge_sha = self.merge_pr(cand, pr_number=603)
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.ship_install(declined['id'], merge_sha)
        # 2. Tampered wrong words ('Approve' instead of 'Ship it') refuses.
        self.main_sha = self.base_sha
        approved = self.ship_approve(cand, client_ref='ship-main')
        self.main_sha = merge_sha
        self.requests.update(approved['id'], lambda r: r.update(answer='Approve'))
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.ship_install(approved['id'], merge_sha)
        self.requests.update(approved['id'], lambda r: r.update(answer='Ship it'))
        # 3. Implicit latest ({}), check override, and wrong SHA (cand / other / base) refuse.
        for bad_args in ({}, {'sha': merge_sha, 'override_failed_checks': True, 'consequence': 'ignore'},
                         {'sha': merge_sha, 'plan_digest': 'sha256:' + 'a' * 64},
                         {'sha': cand}, {'sha': other}, {'sha': self.base_sha}):
            with self.subTest(bad_args=bad_args), self.assertRaises(adm.Refusal):
                self.ship_install(approved['id'], args=bad_args)
        # 4. Failing / pending / missing checks refuse (no override).
        for checks in ({'passed': 1, 'failing': ['static'], 'pending': []},
                       {'passed': 1, 'failing': [], 'pending': ['static']},
                       {'passed': 0, 'failing': [], 'pending': []}):
            self.checks = checks
            with self.subTest(checks=checks), self.assertRaises(adm.Refusal):
                self.ship_install(approved['id'], merge_sha)
        self.checks = {'passed': 2, 'failing': [], 'pending': []}
        # 5. Missing PR or mismatched PR head refuses.
        saved_pr = self.pr
        self.pr = None
        with self.assertRaisesRegex(adm.Refusal, 'no merged release pull request'):
            self.ship_install(approved['id'], merge_sha)
        self.pr = dict(saved_pr, head_sha=other)  # PR head != second parent cand
        with self.assertRaisesRegex(adm.Refusal, 'does not match'):
            self.ship_install(approved['id'], merge_sha)
        self.pr = saved_pr
        # 6. Squash/single-parent commit on main refuses.
        _git(self.repo, 'checkout', '-q', '-B', 'main', self.base_sha)
        squash = _commit_with_manifest(self.repo, 'Squash', {'VERSION': '5.0.3\n', 'kit/lib/om_demo.py': 'VALUE = 4\n'})
        self.main_sha = squash
        self.pr = {'number': 604, 'head_sha': cand, 'merge_commit_sha': squash, 'base_ref': 'main',
                   'merged_at': _iso_utc(self.now + 60)}
        with self.assertRaisesRegex(adm.Refusal, 'two-parent merge commit'):
            self.ship_install(approved['id'], squash)
        # 7. Swapped parent order [cand, base] refuses (real 2-parent commit created with commit-tree).
        cand_tree = _git(self.repo, 'rev-parse', cand + '^{tree}')
        swapped = _git(self.repo, 'commit-tree', cand_tree, '-p', cand, '-p', self.base_sha, '-m', 'Swapped')
        self.main_sha = swapped
        self.pr = {'number': 605, 'head_sha': self.base_sha, 'merge_commit_sha': swapped, 'base_ref': 'main',
                   'merged_at': _iso_utc(self.now + 60)}
        with self.assertRaisesRegex(adm.Refusal, 'does not match approved main base'):
            self.ship_install(approved['id'], swapped)
        # 8. Moved main base [base2, cand] refuses.
        _git(self.repo, 'checkout', '-q', '-B', 'main', self.base_sha)
        base2 = _commit_with_manifest(self.repo, 'Unrelated main move', {'README.md': 'Moved base\n'})
        moved_merge = _git(self.repo, 'commit-tree', cand_tree, '-p', base2, '-p', cand, '-m', 'Moved base merge')
        self.main_sha = moved_merge
        self.pr = {'number': 606, 'head_sha': cand, 'merge_commit_sha': moved_merge, 'base_ref': 'main',
                   'merged_at': _iso_utc(self.now + 60)}
        with self.assertRaisesRegex(adm.Refusal, 'moved base requires a new card'):
            self.ship_install(approved['id'], moved_merge)
        # 9. Evil merge (parents [base, cand] but altered tree) refuses.
        _git(self.repo, 'checkout', '-q', '-B', 'main', self.base_sha)
        _git(self.repo, 'merge', '-q', '--no-ff', '--no-commit', cand)
        (self.repo / 'kit/lib/om_demo.py').write_text('VALUE = 999\n', encoding='utf-8')
        _git(self.repo, 'add', 'kit/lib/om_demo.py')
        _git(self.repo, 'commit', '-q', '-m', 'Evil merge')
        evil = _git(self.repo, 'rev-parse', 'HEAD')
        self.main_sha = evil
        self.pr = {'number': 607, 'head_sha': cand, 'merge_commit_sha': evil, 'base_ref': 'main',
                   'merged_at': _iso_utc(self.now + 60)}
        with self.assertRaisesRegex(adm.Refusal, 'tree differs from release head'):
            self.ship_install(approved['id'], evil)
        self.assertEqual(self.card_ops(), [])


class ShipSpendConcurrencyRetryAndStopTests(ShipInstallCase):
    def test_second_caller_after_spend_before_reservation_returns_state_without_failing_live_creator(self):
        cand = self.make_candidate()
        approved = self.ship_approve(cand, client_ref='ship-live-retry')
        merge_sha = self.merge_pr(cand, pr_number=800)
        entered_start = threading.Event()
        release_creator = threading.Event()
        orig_start = self.admin._start

        def paused_start(op, cap, *args, **kwargs):
            entered_start.set()
            self.assertTrue(release_creator.wait(5), 'test harness did not release live creator')
            return orig_start(op, cap, *args, **kwargs)

        first_result, first_errors = [], []

        def creator():
            try:
                first_result.append(self.ship_install(approved['id'], merge_sha, client_ref='creator-1'))
            except Exception as exc:
                first_errors.append(exc)

        with patch.object(self.admin, '_start', side_effect=paused_start), \
                patch.object(self.native, 'unlocked', lambda: None):
            t = threading.Thread(target=creator)
            t.start()
            self.assertTrue(entered_start.wait(5), 'live creator did not reach _start after spend')
            # Second caller enters RIGHT AFTER spend, BEFORE reservation!
            before_retry = self.store.read(self.requests.get(approved['id'])['confirm_operation'])
            second = self.ship_install(approved['id'], merge_sha, client_ref='retry-while-live')
            op_id = second['op']['id']
            self.assertEqual((second['duplicate'], second['op']['state']), (True, 'planned'))
            self.assertIn('new owner approval', second['note'])
            self.assertNotIn('new client_ref', second['note'])
            # Live creator's operation MUST already hold watch=True from the locked spend and MUST NOT be mutated!
            stored = self.store.read(op_id)
            self.assertEqual(stored, before_retry)
            self.assertEqual(stored['state'], 'planned')
            self.assertIs(stored.get('watch'), True)
            release_creator.set()
            t.join(10)
        self.assertEqual(first_errors, [])
        self.assertEqual(len(first_result), 1)
        self.assertEqual((first_result[0]['op']['id'], first_result[0]['op']['state']), (op_id, 'running'))
        final = self.store.read(op_id)
        self.assertEqual(final['state'], 'running')
        self.assertIs(final.get('watch'), True)
        self.assertEqual((len(self.card_ops()), len(self.launches())), (1, 1))

    def test_concurrent_post_merge_requests_spend_once_and_return_same_original_operation(self):
        cand = self.make_candidate()
        approved = self.ship_approve(cand, client_ref='ship-race')
        merge_sha = self.merge_pr(cand, pr_number=801)
        barrier = threading.Barrier(2, timeout=5)
        orig_native_check = callers._native_check
        entered = []

        def synced_native_check(*args, **kwargs):
            result = orig_native_check(*args, **kwargs)
            if len(entered) < 4:
                entered.append(1)
                if len(entered) in (3, 4):
                    barrier.wait()
            return result

        results, errors = [], []

        def worker(ref):
            try:
                results.append(self.ship_install(approved['id'], merge_sha, client_ref=ref))
            except Exception as exc:
                errors.append(exc)

        with patch.object(callers, '_native_check', side_effect=synced_native_check), \
                patch.object(self.native, 'unlocked', lambda: None):
            t1 = threading.Thread(target=worker, args=('race-1',))
            t2 = threading.Thread(target=worker, args=('race-2',))
            t1.start()
            t2.start()
            t1.join(10)
            t2.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        op_ids = {r['op']['id'] for r in results}
        self.assertEqual(len(op_ids), 1)
        self.assertEqual(len(self.card_ops()), 1)
        self.assertEqual(len(self.launches()), 1)
        # Retrying the spent card with a different SHA refuses.
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.ship_install(approved['id'], 'f' * 40, client_ref='wrong-after-spend')

    def test_second_caller_passing_initial_lookup_returns_first_op_when_planner_hits_current_or_drift(self):
        # Challenger a17.3: Caller 2 passes initial lookup before Caller 1 spends; Caller 1 spends and finishes
        # installing (so Caller 2's planner later sees 'current' or 'not_github_main'). Caller 2 re-reads the
        # protected spend under Store.lock and returns Caller 1's operation for the same authenticated card/SHA.
        for label, drift in (('planner sees current installed release', 'current'),
                             ('planner sees main moved after first spend', 'moved_main')):
            with self.subTest(case=label):
                self.main_sha = self.base_sha
                self.installed = {'version': '5.0.2', 'commit': self.base_sha, 'tree': self.base_tree}
                cand = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': label + '\n'}, branch='orca/' + drift)
                approved = self.ship_approve(cand, client_ref='ship-a17-' + drift)
                merge_sha = self.merge_pr(cand, pr_number=820 if drift == 'current' else 821)
                c2_past_initial = threading.Event()
                c1_done = threading.Event()
                orig_plan = self.admin.plan
                plan_calls = {'n': 0}
                plan_lock = threading.Lock()

                def gated_plan(cap, args, **kwargs):
                    with plan_lock:
                        plan_calls['n'] += 1
                        mine = plan_calls['n']
                    if mine == 1:
                        # Caller 2 enters plan first (having already passed initial lookup), waits for Caller 1!
                        c2_past_initial.set()
                        self.assertTrue(c1_done.wait(5), 'Caller 1 did not finish spend')
                    return orig_plan(cap, args, **kwargs)

                c2_result, c2_errors = [], []

                def caller2():
                    try:
                        c2_result.append(self.ship_install(approved['id'], merge_sha, client_ref='c2-' + drift))
                    except Exception as exc:
                        c2_errors.append(exc)

                with patch.object(self.admin, 'plan', side_effect=gated_plan), \
                        patch.object(self.native, 'unlocked', lambda: None):
                    t2 = threading.Thread(target=caller2)
                    t2.start()
                    self.assertTrue(c2_past_initial.wait(5))
                    first = self.ship_install(approved['id'], merge_sha, client_ref='c1-' + drift)
                    if drift == 'current':
                        self.installed = {'version': '5.0.3', 'commit': merge_sha,
                                          'tree': _git(self.repo, 'rev-parse', merge_sha + '^{tree}')}
                    else:
                        self.main_sha = self.base_sha
                    c1_done.set()
                    t2.join(10)
                self.assertEqual(c2_errors, [])
                self.assertEqual(len(c2_result), 1)
                self.assertEqual((c2_result[0]['duplicate'], c2_result[0]['op']['id']),
                                 (True, first['op']['id']))
        # Preserve real refusals when the card is UNSPENT (installed == merge_sha -> 'current') or spent on another SHA.
        self.main_sha = self.base_sha
        self.installed = {'version': '5.0.2', 'commit': self.base_sha, 'tree': self.base_tree}
        cand_unspent = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'already installed\n'}, branch='orca/unspent')
        unspent = self.ship_approve(cand_unspent, client_ref='ship-unspent-cur')
        merge_unspent = self.merge_pr(cand_unspent, pr_number=822)
        self.installed = {'version': '5.0.3', 'commit': merge_unspent,
                          'tree': _git(self.repo, 'rev-parse', merge_unspent + '^{tree}')}
        with self.assertRaises(adm.Refusal) as raised:
            self.ship_install(unspent['id'], merge_unspent, client_ref='unspent-current')
        self.assertEqual(raised.exception.code, 'current')
        self.assertNotIn('confirm_operation', self.requests.get(unspent['id']))
        # Preserve caller_binding refusal if Director identity drifts before returning spent op on a17.3 fallback.
        self.main_sha = self.base_sha
        self.installed = {'version': '5.0.2', 'commit': self.base_sha, 'tree': self.base_tree}
        cand_cb = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'caller drift\n'}, branch='orca/cb-drift')
        approved_cb = self.ship_approve(cand_cb, client_ref='ship-cb-drift')
        merge_cb = self.merge_pr(cand_cb, pr_number=823)
        c2_in_plan = threading.Event()
        c1_spent_cb = threading.Event()
        orig_plan_cb = self.admin.plan
        cb_calls = {'n': 0}

        def gated_plan_cb(cap, args, **kwargs):
            cb_calls['n'] += 1
            if cb_calls['n'] == 1:
                c2_in_plan.set()
                self.assertTrue(c1_spent_cb.wait(5))
            return orig_plan_cb(cap, args, **kwargs)

        cb_errors = []

        def caller2_cb():
            try:
                self.ship_install(approved_cb['id'], merge_cb, client_ref='c2-cb')
            except Exception as exc:
                cb_errors.append(exc)

        with patch.object(self.admin, 'plan', side_effect=gated_plan_cb), \
                patch.object(self.native, 'unlocked', lambda: None):
            t = threading.Thread(target=caller2_cb)
            t.start()
            self.assertTrue(c2_in_plan.wait(5))
            self.ship_install(approved_cb['id'], merge_cb, client_ref='c1-cb')
            self.installed = {'version': '5.0.3', 'commit': merge_cb,
                              'tree': _git(self.repo, 'rev-parse', merge_cb + '^{tree}')}
            # Rotate Director seat so Caller 2 fails caller_binding on before_lock().
            self.roles.change('director', None, lambda r: r.update(incarnation='inc-director-rotated'))
            c1_spent_cb.set()
            t.join(10)
        self.assertEqual(len(cb_errors), 1)
        self.assertIsInstance(cb_errors[0], adm.Refusal)
        self.assertEqual(cb_errors[0].code, 'caller_binding')

    def test_spent_readback_survives_retirement_stop_and_expiry_without_resurrecting_authority(self):
        # a20.1: exact read-only spent-card lookup survives supersession, Stop while Ship it mail is pending,
        # and expiry, while nonmatches, non-Directors, unspent retired cards, and effect boundaries stay refused.
        cand = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'Readback survival\n'}, branch='orca/rb-1')

        # 1. Replacement card supersedes an already-spent card -> exact retry still returns original operation;
        #    wrong SHA and non-Director refuse; card is not resurrected for new effects.
        approved1 = self.ship_approve(cand, client_ref='ship-rb-sup')
        merge1 = self.merge_pr(cand, pr_number=830)
        first1 = self.ship_install(approved1['id'], merge1, client_ref='install-rb-1')
        op1_id = first1['op']['id']
        self.main_sha = self.base_sha
        replacement = self.ship_propose(cand, client_ref='ship-rb-sup-replacement')
        self.assertNotEqual(replacement['card'], approved1['id'])
        # Explicitly also retire the spent card with delivery.invalidated='superseded' (as happens when mail was pending).
        self.requests.update(approved1['id'], lambda r: (
            r.update(state='superseded'), r['delivery'].update(invalidated='superseded', final=True)))
        self.assertFalse(decisions.authentic(self.requests.get(approved1['id'])))
        self.assertTrue(decisions.authentic_receipt(self.requests.get(approved1['id'])))
        retry1 = self.ship_install(approved1['id'], merge1, client_ref='install-rb-1-retry')
        self.assertEqual((retry1['duplicate'], retry1['op']['id']), (True, op1_id))
        self.assertEqual(self.requests.get(approved1['id'])['state'], 'superseded')
        # Effect boundary STILL refuses the retired/invalidated card (never resurrects authority!).
        with self.assertRaises(cred.Refused):
            cred.deliver(self.store.read(op1_id)['steps'][0]['unit'], 'step', self.store)
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.ship_install(approved1['id'], 'f' * 40, client_ref='install-rb-1-wrong-sha')
        with self.assertRaisesRegex(adm.Refusal, 'director_scope_refused'):
            self.ship_install(approved1['id'], merge1, role='lead', project='os', client_ref='lead-readback')

        # 2. Stop retires epoch while Ship it mail is still pending (state='unknown', delivery.invalidated set)
        #    -> exact readback still works during Stop and after Resume, while unspent retired card stays refused!
        self.main_sha = self.base_sha
        card2_id = self.ship_propose(cand, client_ref='ship-rb-stop')['card']
        self.tap(self.shown(card2_id), option=0)
        # Simulate pending Ship it mail attempt before delivery finished.
        self.requests.update(card2_id, lambda r: r['delivery'].update(attempted_at=self.now))
        merge2 = self.merge_pr(cand, pr_number=831)
        first2 = self.ship_install(card2_id, merge2, client_ref='install-rb-2')
        op2_id = first2['op']['id']
        # Also prepare an UNSPENT card in the same epoch to verify it stays refused after Stop/retirement.
        self.main_sha = self.base_sha
        unspent_id = self.ship_propose(self.make_candidate({'VERSION': '5.0.4\n'}, branch='orca/rb-unspent'),
                                       client_ref='ship-rb-unspent')['card']
        self.tap(self.shown(unspent_id), option=0)
        self.admin.stop('fixture', f'{card_fixtures.OWNER_NAME} stopped while Ship it mail pending')
        self.requests.retire(card2_id, 'closed')
        retired2 = self.requests.get(card2_id)
        self.assertEqual((retired2['state'], retired2['delivery'].get('invalidated')), ('unknown', 'closed'))
        self.assertFalse(decisions.authentic(retired2))
        self.assertTrue(decisions.authentic_receipt(retired2))
        # Readback succeeds during Stop!
        retry2_stopped = self.ship_install(card2_id, merge2, client_ref='install-rb-2-stopped')
        self.assertEqual((retry2_stopped['duplicate'], retry2_stopped['op']['id']), (True, op2_id))
        # Unspent card refuses during Stop.
        with self.assertRaises(adm.Refusal) as stopped_err:
            self.ship_install(unspent_id, merge2, client_ref='unspent-during-stop')
        self.assertEqual(stopped_err.exception.code, 'stopped')
        self.admin.resume('fixture', f'{card_fixtures.OWNER_NAME} resumed')
        # Readback also succeeds after Resume and after 24h expiry!
        self.now += decisions.SHIP_TAP_SECONDS + 120
        self.requests.update(card2_id, lambda r: r.update(state='expired'))
        retry2_expired = self.ship_install(card2_id, merge2, client_ref='install-rb-2-expired')
        self.assertEqual((retry2_expired['duplicate'], retry2_expired['op']['id']), (True, op2_id))
        # Tampered receipt on spent card refuses (no leak on forged card).
        self.requests.update(card2_id, lambda r: r['decision_receipt'].update(update_id=999999))
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.ship_install(card2_id, merge2, client_ref='install-rb-2-tampered')
        # Unspent card still refuses after Resume (old epoch).
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.ship_install(unspent_id, merge2, client_ref='unspent-after-resume')

    def test_second_caller_race_between_initial_read_and_preplan_refusal_returns_committed_spend(self):
        # a19.2: Caller 2 passes initial unspent lookup; Caller 1 spends the exact SHA before Caller 2's
        # pre-plan validation runs, and then expiry / Stop / supersession occurs. Caller 2 must return
        # Caller 1's operation via the centralized locked lookup instead of returning card_stale/stopped/card_changed.
        for idx, (label, trigger) in enumerate((
                ('tap expires before pre-plan check', 'expire'),
                ('Stop occurs before pre-plan check', 'stop'),
                ('card superseded before pre-plan check', 'supersede'))):
            with self.subTest(case=label):
                self.main_sha = self.base_sha
                self.installed = {'version': '5.0.2', 'commit': self.base_sha, 'tree': self.base_tree}
                cand = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': label + '\n'},
                                           branch=f'orca/preplan-{idx}')
                approved = self.ship_approve(cand, client_ref=f'ship-preplan-{idx}')
                merge_sha = self.merge_pr(cand, pr_number=840 + idx)
                c2_at_preplan = threading.Event()
                c1_spent = threading.Event()
                orig_refresh = self.admin.refresh_policy
                seen = {'n': 0}
                gate_lock = threading.Lock()

                def gated_refresh():
                    orig_refresh()
                    with gate_lock:
                        seen['n'] += 1
                        mine = seen['n']
                    # Call 1 is operation_internal; call 2 is admit_card right after initial unspent lookup!
                    if mine == 2:
                        c2_at_preplan.set()
                        self.assertTrue(c1_spent.wait(5), 'Caller 1 did not finish spend')

                c2_result, c2_errors = [], []

                def caller2():
                    try:
                        c2_result.append(self.ship_install(approved['id'], merge_sha, client_ref=f'c2-pp-{idx}'))
                    except Exception as exc:
                        c2_errors.append(exc)

                with patch.object(self.admin, 'refresh_policy', side_effect=gated_refresh), \
                        patch.object(self.native, 'unlocked', lambda: None):
                    t2 = threading.Thread(target=caller2)
                    t2.start()
                    self.assertTrue(c2_at_preplan.wait(5), 'Caller 2 did not reach pre-plan boundary')
                    first = self.ship_install(approved['id'], merge_sha, client_ref=f'c1-pp-{idx}')
                    if trigger == 'expire':
                        self.now += decisions.SHIP_TAP_SECONDS + 10
                    elif trigger == 'stop':
                        self.admin.stop('fixture', f'{card_fixtures.OWNER_NAME} stopped after Caller 1 spend')
                    else:
                        self.requests.update(approved['id'], lambda r: (
                            r.update(state='superseded'), r['delivery'].update(invalidated='superseded', final=True)))
                    c1_spent.set()
                    t2.join(10)
                if trigger == 'stop':
                    self.admin.resume('fixture', f'{card_fixtures.OWNER_NAME} resumed')
                self.assertEqual(c2_errors, [])
                self.assertEqual(len(c2_result), 1)
                self.assertEqual((c2_result[0]['duplicate'], c2_result[0]['op']['id']), (True, first['op']['id']))
        # Unspent card hitting expiry at pre-plan STILL refuses card_stale; caller drift on pre-plan fallback refuses caller_binding.
        self.main_sha = self.base_sha
        cand_u = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'unspent preplan\n'}, branch='orca/pp-unspent')
        approved_u = self.ship_approve(cand_u, client_ref='ship-pp-unspent')
        merge_u = self.merge_pr(cand_u, pr_number=845)
        self.now += decisions.SHIP_TAP_SECONDS + 10
        with self.assertRaises(adm.Refusal) as stale_err:
            self.ship_install(approved_u['id'], merge_u, client_ref='pp-stale-unspent')
        self.assertEqual(stale_err.exception.code, 'card_stale')
        self.assertNotIn('confirm_operation', self.requests.get(approved_u['id']))
        # Caller drift during pre-plan fallback refuses caller_binding instead of leaking spent op.
        self.main_sha = self.base_sha
        cand_d = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'drift preplan\n'}, branch='orca/pp-drift')
        approved_d = self.ship_approve(cand_d, client_ref='ship-pp-drift')
        merge_d = self.merge_pr(cand_d, pr_number=846)
        c2_ready = threading.Event()
        c1_done = threading.Event()
        orig_refresh_d = self.admin.refresh_policy
        calls_d = {'n': 0}

        def gated_refresh_d():
            orig_refresh_d()
            calls_d['n'] += 1
            if calls_d['n'] == 2:
                c2_ready.set()
                self.assertTrue(c1_done.wait(5))

        drift_errs = []

        def caller2_drift():
            try:
                self.ship_install(approved_d['id'], merge_d, client_ref='c2-pp-drift')
            except Exception as exc:
                drift_errs.append(exc)

        with patch.object(self.admin, 'refresh_policy', side_effect=gated_refresh_d), \
                patch.object(self.native, 'unlocked', lambda: None):
            td = threading.Thread(target=caller2_drift)
            td.start()
            self.assertTrue(c2_ready.wait(5))
            self.ship_install(approved_d['id'], merge_d, client_ref='c1-pp-drift')
            self.now += decisions.SHIP_TAP_SECONDS + 10
            self.roles.change('director', None, lambda r: r.update(incarnation='inc-director-rotated-preplan'))
            c1_done.set()
            td.join(10)
        self.assertEqual(len(drift_errs), 1)
        self.assertIsInstance(drift_errs[0], adm.Refusal)
        self.assertEqual(drift_errs[0].code, 'caller_binding')

    def test_retry_after_unknown_interrupted_expiry_and_retirement_race_is_strictly_readonly(self):
        # 1. Fresh creation sets watch=True atomically in the Store.lock creation/spend transaction; retries are
        #    strictly read-only (never rearming watch when absent or False, including when a real delivered row
        #    ages out by wall clock or retires between lookups), and the duplicate note asks for new owner approval.
        cand = self.make_candidate()
        approved = self.ship_approve(cand, client_ref='ship-unknown')
        merge_sha = self.merge_pr(cand, pr_number=802)
        first = self.ship_install(approved['id'], merge_sha, client_ref='run-1')
        op_id = first['op']['id']
        self.assertIs(self.store.read(op_id).get('watch'), True)
        # Once Watch queued mail (watch=False), retry never flips it back to True.
        self.store.update(op_id, lambda o: o.update(watch=False))
        again_false = self.ship_install(approved['id'], merge_sha, client_ref='run-watch-keep-false')
        self.assertIs(self.store.read(op_id).get('watch'), False)
        self.assertIn('new owner approval', again_false['note'])
        self.assertNotIn('new client_ref', again_false['note'])
        # Real delivered row aging out by advancing wall clock (state stays 'delivered', never manually 'expired'):
        # exact spent readback succeeds read-only and NEVER writes watch=True!
        self.store.update(op_id, lambda o: o.pop('watch', None))
        op_before_expired = self.store.read(op_id)
        row_before_expired = self.requests.get(approved['id'])
        self.assertEqual(row_before_expired['state'], 'delivered')
        self.now += decisions.SHIP_TAP_SECONDS + 10
        retry_clock_expired = self.ship_install(approved['id'], merge_sha, client_ref='run-clock-expired-readonly')
        self.assertEqual((retry_clock_expired['duplicate'], retry_clock_expired['op']['id']), (True, op_id))
        self.assertIn('new owner approval', retry_clock_expired['note'])
        self.assertEqual(self.store.read(op_id), op_before_expired)
        self.assertNotIn('watch', self.store.read(op_id))
        self.assertEqual(self.requests.get(approved['id']), row_before_expired)
        # Unknown outcome after om-govr dies without a result: retry returns original unknown op, never reruns.
        self.admin.settle(op_id, 1, service_result='signal', state_root=self.tmp / 'missing')
        self.assertEqual(self.store.read(op_id)['state'], 'unknown')
        again = self.ship_install(approved['id'], merge_sha, client_ref='run-2')
        self.assertEqual((again['duplicate'], again['op']['id'], again['op']['state']), (True, op_id, 'unknown'))
        self.assertEqual((len(self.card_ops()), len(self.launches())), (1, 1))
        self.store.update(op_id, lambda o: o.update(state='failed', verdict='settled before next subcase'))

        # 2. Race where Caller 2 passes initial lookup, Caller 1 spends the card (and watch is later cleared/completed),
        #    and a replacement card retires the spent row BEFORE Caller 2 reaches _spend_card_locked: Caller 2 must
        #    return Caller 1's operation strictly read-only without rearming watch=True! (a23.1)
        self.main_sha = self.base_sha
        cand_race = self.make_candidate({'VERSION': '5.0.4\n', 'kit/lib/om_demo.py': 'VALUE = 80\n'},
                                        branch='orca/ship-retire-race')
        approved_race = self.ship_approve(cand_race, client_ref='ship-retire-race')
        merge_race = self.merge_pr(cand_race, pr_number=8031)
        c2_before_spend = threading.Event()
        c1_and_retire_done = threading.Event()
        orig_plan_r = self.admin.plan
        plan_n = {'n': 0}
        plan_mu = threading.Lock()

        def gated_plan_race(cap, args, **kwargs):
            res = orig_plan_r(cap, args, **kwargs)
            with plan_mu:
                plan_n['n'] += 1
                mine = plan_n['n']
            if mine == 1:
                c2_before_spend.set()
                self.assertTrue(c1_and_retire_done.wait(5), 'Caller 1 + retirement did not finish')
            return res

        c2_res, c2_err = [], []

        def race_caller2():
            try:
                c2_res.append(self.ship_install(approved_race['id'], merge_race, client_ref='race-retire-c2'))
            except Exception as exc:
                c2_err.append(exc)

        with patch.object(self.admin, 'plan', side_effect=gated_plan_race), \
                patch.object(self.native, 'unlocked', lambda: None):
            t2 = threading.Thread(target=race_caller2)
            t2.start()
            self.assertTrue(c2_before_spend.wait(5), 'Caller 2 did not finish plan before spend')
            first_race = self.ship_install(approved_race['id'], merge_race, client_ref='race-retire-c1')
            race_op_id = first_race['op']['id']
            self.assertIs(self.store.read(race_op_id).get('watch'), True)
            # Clear watch to verify Caller 2's locked duplicate path never writes watch=True on a retired row.
            self.store.update(race_op_id, lambda o: o.pop('watch', None))
            # Retire the spent card via a replacement proposal before Caller 2 enters _spend_card_locked!
            self.main_sha = self.base_sha
            self.ship_propose(cand_race, client_ref='ship-retire-race-replacement')
            self.requests.update(approved_race['id'], lambda r: (
                r.update(state='superseded'), r['delivery'].update(invalidated='superseded', final=True)))
            self.main_sha = merge_race
            op_snapshot = self.store.read(race_op_id)
            row_snapshot = self.requests.get(approved_race['id'])
            c1_and_retire_done.set()
            t2.join(10)
        self.assertEqual(c2_err, [])
        self.assertEqual(len(c2_res), 1)
        self.assertEqual((c2_res[0]['duplicate'], c2_res[0]['op']['id']), (True, race_op_id))
        self.assertIn('new owner approval', c2_res[0]['note'])
        self.assertEqual(self.store.read(race_op_id), op_snapshot)
        self.assertNotIn('watch', self.store.read(race_op_id))
        self.assertEqual(self.requests.get(approved_race['id']), row_snapshot)
        self.store.update(race_op_id, lambda o: o.update(state='succeeded', verdict='settled before next subcase'))

        # 3. Interruption right after locked spend (before _start): card stays spent, watch=True was recorded at
        #    creation, retry returns stored 'planned' state read-only without marking failed or starting a second effect.
        cand2 = self.make_candidate({'VERSION': '5.0.4\n', 'kit/lib/om_demo.py': 'VALUE = 8\n'}, branch='orca/ship-504')
        self.main_sha = self.base_sha
        approved2 = self.ship_approve(cand2, client_ref='ship-interrupt')
        merge_sha2 = self.merge_pr(cand2, pr_number=803)
        with patch.object(self.admin, '_start', side_effect=OSError('daemon crashed before start')):
            with self.assertRaises(adm.Refusal):
                self.ship_install(approved2['id'], merge_sha2, client_ref='int-1')
        row2 = self.requests.get(approved2['id'])
        self.assertIn('confirm_operation', row2)
        self.assertEqual(row2['confirm_commit']['sha'], merge_sha2)
        int_op_id = row2['confirm_operation']
        int_before = self.store.read(int_op_id)
        self.assertEqual(int_before['state'], 'planned')
        self.assertIs(int_before.get('watch'), True)
        self.assertEqual(len(self.launches()), 2)
        retry = self.ship_install(approved2['id'], merge_sha2, client_ref='int-2')
        self.assertEqual((retry['duplicate'], retry['op']['id'], retry['op']['state']), (True, int_op_id, 'planned'))
        self.assertEqual(self.store.read(int_op_id), int_before)
        self.assertEqual(len(self.launches()), 2)
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.ship_install(approved2['id'], 'e' * 40, client_ref='int-wrong-sha')

    def test_stop_ordering_through_om_govr_entry_pre_verify_and_finish_policy_after_locked_start(self):
        cand = self.make_candidate()

        def prepare_delivered(client_ref, pr_num):
            self.main_sha = self.base_sha
            approved = self.ship_approve(cand, client_ref=client_ref)
            merge_sha = self.merge_pr(cand, pr_number=pr_num)
            reply = self.ship_install(approved['id'], merge_sha, client_ref=client_ref + '-run')
            op = self.store.read(reply['op']['id'])
            instruction = cred.deliver(op['steps'][0]['unit'], 'step', self.store)
            return approved, merge_sha, op, instruction

        # 1. Stop during planning before Store.lock: refuses stopped, card NOT spent, nothing created.
        approved1 = self.ship_approve(cand, client_ref='ship-stop-plan')
        merge_sha = self.merge_pr(cand, pr_number=804)
        orig_verify = dev.verify_ship_merge

        def stop_during_plan(*args, **kwargs):
            res = orig_verify(*args, **kwargs)
            self.admin.stop('fixture', f'{card_fixtures.OWNER_NAME} stopped during plan')
            return res

        with patch.object(dev, 'verify_ship_merge', side_effect=stop_during_plan), \
                self.assertRaises(adm.Refusal) as raised:
            self.ship_install(approved1['id'], merge_sha, client_ref='stop-plan')
        self.assertEqual(raised.exception.code, 'stopped')
        self.assertEqual(self.card_ops(), [])
        self.assertNotIn('confirm_operation', self.requests.get(approved1['id']))
        self.admin.resume('fixture', f'{card_fixtures.OWNER_NAME} resumed')
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.ship_install(approved1['id'], merge_sha, client_ref='after-resume')

        # 2. Stop after locked spend before _start: op fails/interrupted, card stays spent, om-govr never launches.
        self.main_sha = self.base_sha
        approved2 = self.ship_approve(cand, client_ref='ship-stop-start')
        self.main_sha = merge_sha
        orig_start = self.admin._start

        def stop_before_start(op, cap, *args, **kwargs):
            self.admin.stop('fixture', f'{card_fixtures.OWNER_NAME} stopped before start')
            return orig_start(op, cap, *args, **kwargs)

        with patch.object(self.admin, '_start', side_effect=stop_before_start), \
                self.assertRaises(adm.Refusal) as raised2:
            self.ship_install(approved2['id'], merge_sha, client_ref='stop-start')
        self.assertIn(raised2.exception.code, ('stopped', 'epoch'))
        self.assertEqual(self.launches(), [])
        op2 = self.store.read(self.requests.get(approved2['id'])['confirm_operation'])
        self.assertEqual(op2['state'], 'interrupted')
        self.admin.resume('fixture', f'{card_fixtures.OWNER_NAME} resumed')
        retry2 = self.ship_install(approved2['id'], merge_sha, client_ref='stop-start-retry')
        self.assertEqual((retry2['duplicate'], retry2['op']['id'], retry2['op']['state']), (True, op2['id'], 'interrupted'))

        # 3. Stop after launch_step before credential delivery: cred.deliver refuses.
        self.main_sha = self.base_sha
        approved3 = self.ship_approve(cand, client_ref='ship-stop-cred')
        self.main_sha = merge_sha
        op3 = self.store.read(self.ship_install(approved3['id'], merge_sha, client_ref='stop-cred')['op']['id'])
        self.admin.stop('fixture', f'{card_fixtures.OWNER_NAME} stopped before unit ran')
        with self.assertRaises(cred.Refused):
            cred.deliver(op3['steps'][0]['unit'], 'step', self.store)
        state_root = self.tmp / 'govr-state'
        folder3 = state_root / (op3['id'][3:] + '-1')
        folder3.mkdir(parents=True)
        (folder3 / 'result.json').write_text(json.dumps({'ok': False, 'code': 'credential', 'outcome': 'not-dispatched',
                                                         'verdict': 'credential refused'}))
        settled3 = self.admin.settle(op3['id'], 1, service_result='exit-code', exit_status='1', state_root=state_root)
        self.assertEqual(settled3['state'], 'safely-stopped')
        self.admin.resume('fixture', f'{card_fixtures.OWNER_NAME} resumed')

        # 4. Late Stop AFTER real credential delivery, BEFORE om_admin_exec.main entry:
        #    root entry refuses binding (not-dispatched), no candidate code runs, settles safely-stopped!
        _, _, op4, instr4 = prepare_delivered('ship-stop-entry', 805)
        self.admin.stop('fixture', f'{card_fixtures.OWNER_NAME} stopped after credential delivery')
        folder4 = state_root / (op4['id'][3:] + '-1')
        folder4.mkdir(parents=True)
        with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential', return_value=instr4), \
                patch.object(st, 'Store', return_value=self.store), \
                patch.object(om_kit, 'materialize_release') as mat, \
                patch.object(om_kit, 'verify_tree') as vtree, \
                patch.object(dev, '_run') as child, \
                patch.dict(os.environ, {'STATE_DIRECTORY': str(folder4)}), \
                contextlib.redirect_stdout(io.StringIO()):
            rc4 = executor.main([op4['id'], '1'])
        self.assertEqual(rc4, 1)
        mat.assert_not_called()
        vtree.assert_not_called()
        child.assert_not_called()
        self.assertFalse((folder4 / 'dispatch.json').exists())
        res4 = json.loads((folder4 / 'result.json').read_text())
        self.assertEqual((res4['code'], res4['outcome']), ('binding', 'not-dispatched'))
        settled4 = self.admin.settle(op4['id'], 1, service_result='exit-code', exit_status='1', state_root=state_root)
        self.assertEqual(settled4['state'], 'safely-stopped')
        self.admin.resume('fixture', f'{card_fixtures.OWNER_NAME} resumed')

        # 5. Late Stop DURING materialize_release, BEFORE om_kit.verify_tree (first candidate execution!):
        #    locked pre-verify check refuses binding, verify_tree & updater never run, settles safely-stopped!
        _, _, op5, instr5 = prepare_delivered('ship-stop-preverify', 806)
        folder5 = state_root / (op5['id'][3:] + '-1')
        folder5.mkdir(parents=True)
        tree5 = self.tmp / 'prot5' / 'tree'
        tree5.mkdir(parents=True)

        def mat_then_stop(*_args, **_kwargs):
            self.admin.stop('fixture', f'{card_fixtures.OWNER_NAME} stopped before verify_tree')
            return {'path': str(tree5), 'commit': merge_sha, 'source_tree': '0' * 40}

        with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential', return_value=instr5), \
                patch.object(st, 'Store', return_value=self.store), \
                patch.object(om_kit, 'materialize_release', side_effect=mat_then_stop), \
                patch.object(om_kit, 'verify_tree') as vtree5, \
                patch.object(dev, '_run') as child5, \
                patch.dict(os.environ, {'STATE_DIRECTORY': str(folder5)}), \
                contextlib.redirect_stdout(io.StringIO()):
            rc5 = executor.main([op5['id'], '1'])
        self.assertEqual(rc5, 1)
        vtree5.assert_not_called()
        child5.assert_not_called()
        self.assertFalse((folder5 / 'dispatch.json').exists())
        self.assertNotIn('verifying', self.store.read(op5['id'])['steps'][0])
        self.assertNotIn('dispatching', self.store.read(op5['id'])['steps'][0])
        res5 = json.loads((folder5 / 'result.json').read_text())
        self.assertEqual((res5['code'], res5['outcome']), ('binding', 'not-dispatched'))
        settled5 = self.admin.settle(op5['id'], 1, service_result='exit-code', exit_status='1', state_root=state_root)
        self.assertEqual(settled5['state'], 'safely-stopped')
        self.admin.resume('fixture', f'{card_fixtures.OWNER_NAME} resumed')

        # 6. Stop DURING real _protected candidate verification (om_kit.verify_tree):
        #    Before verify_tree launches, verification-start claim `step['verifying']` is recorded atomically under
        #    Store.lock (ordering verification start ahead of Stop without holding the lock during verify_tree or
        #    claiming updater dispatch). Stop during verification does NOT set too_late; _apply_from rechecks
        #    under Store.lock, refuses binding, never starts updater, and settles safely-stopped!
        _, merge6, op6, instr6 = prepare_delivered('ship-stop-during-verify', 807)
        folder6 = state_root / (op6['id'][3:] + '-1')
        folder6.mkdir(parents=True)
        tree6 = self.tmp / 'prot6' / 'tree'
        tree6.mkdir(parents=True)
        verify6_ran = {'ok': False}

        def verify_then_stop(_path):
            verify6_ran['ok'] = True
            # Verification-start claim IS recorded before candidate code runs, WITHOUT holding Store.lock,
            # WITHOUT claiming updater dispatch, and WITHOUT writing dispatch.json.
            with self.store.lock(_blocking=False):
                step6 = self.store.read(op6['id'])['steps'][0]
            self.assertTrue(step6.get('verifying'))
            self.assertFalse((folder6 / 'dispatch.json').exists())
            self.assertNotIn('dispatching', step6)
            self.admin.stop('fixture', f'{card_fixtures.OWNER_NAME} stopped during candidate verification')
            # Verification start alone MUST NOT convey finish policy (no too_late on cancel).
            self.assertNotIn('too_late', self.store.read(op6['id']).get('cancel') or {})
            return True, 'PASS'

        with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential', return_value=instr6), \
                patch.object(st, 'Store', return_value=self.store), \
                patch.object(om_kit, 'materialize_release',
                             return_value={'path': str(tree6), 'commit': merge6, 'source_tree': '0' * 40}), \
                patch.object(om_kit, 'verify_tree', side_effect=verify_then_stop), \
                patch.object(om_kit, 'protected_identity', return_value=None), \
                patch.object(dev, '_run') as child6, \
                patch.dict(os.environ, {'STATE_DIRECTORY': str(folder6)}), \
                contextlib.redirect_stdout(io.StringIO()):
            rc6 = executor.main([op6['id'], '1'])
        self.assertTrue(verify6_ran['ok'])
        self.assertEqual(rc6, 1)
        child6.assert_not_called()
        self.assertFalse((folder6 / 'dispatch.json').exists())
        self.assertTrue(self.store.read(op6['id'])['steps'][0].get('verifying'))
        self.assertNotIn('dispatching', self.store.read(op6['id'])['steps'][0])
        res6 = json.loads((folder6 / 'result.json').read_text())
        self.assertEqual((res6['code'], res6['outcome']), ('binding', 'not-dispatched'))
        settled6 = self.admin.settle(op6['id'], 1, service_result='exit-code', exit_status='1', state_root=state_root)
        self.assertEqual(settled6['state'], 'safely-stopped')
        self.admin.resume('fixture', f'{card_fixtures.OWNER_NAME} resumed')

        # 6b. Stop AFTER verify_tree succeeds and BEFORE _apply_from claims updater dispatch:
        #     `step['verifying']` is recorded, Stop occurs before updater claim -> updater refused, safely-stopped!
        _, merge6b, op6b, instr6b = prepare_delivered('ship-stop-before-updater-claim', 8071)
        folder6b = state_root / (op6b['id'][3:] + '-1')
        folder6b.mkdir(parents=True)
        tree6b = self.tmp / 'prot6b' / 'tree'
        tree6b.mkdir(parents=True)

        def identity_then_stop(_path):
            self.assertTrue(self.store.read(op6b['id'])['steps'][0].get('verifying'))
            self.assertNotIn('dispatching', self.store.read(op6b['id'])['steps'][0])
            self.admin.stop('fixture', f'{card_fixtures.OWNER_NAME} stopped after verify_tree before updater claim')
            self.assertNotIn('too_late', self.store.read(op6b['id']).get('cancel') or {})
            return None

        with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential', return_value=instr6b), \
                patch.object(st, 'Store', return_value=self.store), \
                patch.object(om_kit, 'materialize_release',
                             return_value={'path': str(tree6b), 'commit': merge6b, 'source_tree': '0' * 40}), \
                patch.object(om_kit, 'verify_tree', return_value=(True, 'PASS')), \
                patch.object(om_kit, 'protected_identity', side_effect=identity_then_stop), \
                patch.object(dev, '_run') as child6b, \
                patch.dict(os.environ, {'STATE_DIRECTORY': str(folder6b)}), \
                contextlib.redirect_stdout(io.StringIO()):
            rc6b = executor.main([op6b['id'], '1'])
        self.assertEqual(rc6b, 1)
        child6b.assert_not_called()
        self.assertFalse((folder6b / 'dispatch.json').exists())
        self.assertTrue(self.store.read(op6b['id'])['steps'][0].get('verifying'))
        self.assertNotIn('dispatching', self.store.read(op6b['id'])['steps'][0])
        res6b = json.loads((folder6b / 'result.json').read_text())
        self.assertEqual((res6b['code'], res6b['outcome']), ('binding', 'not-dispatched'))
        settled6b = self.admin.settle(op6b['id'], 1, service_result='exit-code', exit_status='1', state_root=state_root)
        self.assertEqual(settled6b['state'], 'safely-stopped')
        self.admin.resume('fixture', f'{card_fixtures.OWNER_NAME} resumed')

        # 7. Stop AFTER the actual post-verification/pre-updater locked dispatch claim (during updater _run):
        #    Both real _protected and real _apply_from execute; step['verifying'] and step['dispatching'] are
        #    recorded separately under Store.lock -> existing finish policy preserved, settles completed-after-cancel!
        _, merge7, op7, instr7 = prepare_delivered('ship-stop-after-updater-claim', 808)
        folder7 = state_root / (op7['id'][3:] + '-1')
        folder7.mkdir(parents=True)
        tree7 = self.tmp / 'prot7' / 'tree'
        tree7.mkdir(parents=True)
        installed_after7 = {'version': '5.0.3', 'commit': merge7, 'tree': _git(self.repo, 'rev-parse', merge7 + '^{tree}')}
        id_calls = {'n': 0}

        def installed_sequence():
            id_calls['n'] += 1
            return dict(self.installed) if id_calls['n'] == 1 else dict(installed_after7)

        def verify_clean(_path):
            self.assertFalse((folder7 / 'dispatch.json').exists())
            step7 = self.store.read(op7['id'])['steps'][0]
            self.assertTrue(step7.get('verifying'))
            self.assertNotIn('dispatching', step7)
            return True, 'PASS'

        def run_then_stop(*_args, **_kwargs):
            self.assertTrue((folder7 / 'dispatch.json').exists())
            step7 = self.store.read(op7['id'])['steps'][0]
            self.assertTrue(step7.get('verifying'))
            self.assertTrue(step7.get('dispatching'))
            self.admin.stop('fixture', f'{card_fixtures.OWNER_NAME} stopped after updater dispatch claim')
            return SimpleNamespace(returncode=0)

        with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential', return_value=instr7), \
                patch.object(st, 'Store', return_value=self.store), \
                patch.object(om_kit, 'materialize_release',
                             return_value={'path': str(tree7), 'commit': merge7, 'source_tree': '0' * 40}), \
                patch.object(om_kit, 'verify_tree', side_effect=verify_clean), \
                patch.object(om_kit, 'protected_identity', return_value=None), \
                patch.object(dev, 'installed_identity', side_effect=installed_sequence), \
                patch.object(dev, '_transaction', return_value={'status': 'complete'}), \
                patch.object(dev, '_run', side_effect=run_then_stop) as child7, \
                patch.dict(os.environ, {'STATE_DIRECTORY': str(folder7)}), \
                contextlib.redirect_stdout(io.StringIO()):
            rc7 = executor.main([op7['id'], '1'])
        self.assertEqual(rc7, 0)
        child7.assert_called_once()
        self.assertIn('too_late', self.store.read(op7['id']).get('cancel') or {})
        settled7 = self.admin.settle(op7['id'], 1, service_result='success', exit_status='0', state_root=state_root)
        self.assertEqual(settled7['state'], 'completed-after-cancel')
        self.admin.resume('fixture', f'{card_fixtures.OWNER_NAME} resumed')

        # 7b. Direct updater dispatch claim without prior verification-start claim refuses!
        _, _, op7b, instr7b = prepare_delivered('ship-no-verify-before-dispatch', 8081)
        with self.assertRaises(cred.Refused):
            cred.verify_root_launch(json.loads(instr7b), self.store, records_only=True, claim='dispatching')
        self.assertNotIn('dispatching', self.store.read(op7b['id'])['steps'][0])
        self.store.update(op7b['id'], lambda o: o.update(state='failed', verdict='settled after 7b'))

        # 8. Missing/tampered caller_native refuses at cred.deliver; tampered card spend marker after delivery
        #    refuses at om_admin_exec.main entry before any preparation or candidate code!
        self.main_sha = self.base_sha
        approved8 = self.ship_approve(cand, client_ref='ship-tamper-proof')
        merge8 = self.merge_pr(cand, pr_number=809)
        op8 = self.store.read(self.ship_install(approved8['id'], merge8, client_ref='tamper-proof')['op']['id'])
        saved_proof = op8['steps'][0]['caller_native']
        self.store.update(op8['id'], lambda o: o['steps'][0].pop('caller_native'))
        with self.assertRaises(cred.Refused):
            cred.deliver(op8['steps'][0]['unit'], 'step', self.store)
        self.store.update(op8['id'], lambda o: o['steps'][0].update(caller_native=saved_proof))
        instr8 = cred.deliver(op8['steps'][0]['unit'], 'step', self.store)
        self.requests.update(approved8['id'], lambda r: r['confirm_commit'].update(sha='0' * 40))
        folder8 = state_root / (op8['id'][3:] + '-1')
        folder8.mkdir(parents=True)
        with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential', return_value=instr8), \
                patch.object(st, 'Store', return_value=self.store), \
                patch.object(om_kit, 'materialize_release') as mat8, \
                patch.object(dev, '_run') as child8, \
                patch.dict(os.environ, {'STATE_DIRECTORY': str(folder8)}), \
                contextlib.redirect_stdout(io.StringIO()):
            rc8 = executor.main([op8['id'], '1'])
        self.assertEqual(rc8, 1)
        mat8.assert_not_called()
        child8.assert_not_called()
        res8 = json.loads((folder8 / 'result.json').read_text())
        self.assertEqual((res8['code'], res8['outcome']), ('binding', 'not-dispatched'))

    def test_clock_expiry_fences_all_unclaimed_ship_effect_boundaries_while_preserving_readback_and_claimed_updater(self):
        # a22.1: Actual advancing wall clock on a real state='delivered' ship card (never mutating row['state']
        # to 'expired') must refuse every unclaimed effect boundary (waiting start, credential delivery, root
        # entry, pre-verification claim, and pre-updater claim) while preserving exact historical readback and
        # letting an already-claimed updater finish.
        cand = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'Clock expiry test\n'}, branch='orca/clock-exp')
        state_root = self.tmp / 'clock-govr-state'

        # 1. Admitted just before 24h deadline while another operation holds the release lock -> waits;
        #    blocker finishes AFTER 24h deadline while row remains 'delivered' -> start_waiting refuses card_stale!
        blocker = self.store.create({
            'capability': 'dev.release.install', 'class': 'M', 'args': {}, 'state': 'running',
            'epoch': self.store.state()['epoch'], 'plan': {'locks': ['release:dev']}, 'steps': [],
            'initiator': {'kind': 'owner-cli', 'peer': 'owner'}, 'source': {'kind': 'owner-cli'},
        })
        approved_w = self.ship_approve(cand, client_ref='ship-exp-wait')
        self.now += decisions.SHIP_TAP_SECONDS - 120
        merge_w = self.merge_pr(cand, pr_number=850, merged_at=_iso_utc(self.now - 10))
        reply_w = self.ship_install(approved_w['id'], merge_w, client_ref='exp-wait-run')
        op_w_id = reply_w['op']['id']
        self.assertEqual(reply_w['run'], 'waiting')
        self.assertEqual(self.store.read(op_w_id)['state'], 'planned')
        self.assertEqual(len(self.launches()), 0)
        # Advance wall clock past 24h; Requests.expire leaves delivered row as 'delivered'!
        self.now += 240
        self.requests.expire()
        self.assertEqual(self.requests.get(approved_w['id'])['state'], 'delivered')
        self.store.update(blocker['id'], lambda o: o.update(state='succeeded', verdict='done'))
        self.admin.start_waiting()
        op_w_after = self.store.read(op_w_id)
        self.assertEqual(op_w_after['state'], 'interrupted')
        self.assertIn('older than 24 hours', op_w_after['verdict'])
        self.assertEqual(len(self.launches()), 0)
        # Historical spent readback STILL succeeds read-only!
        rb_w = self.ship_install(approved_w['id'], merge_w, client_ref='exp-wait-readback')
        self.assertEqual((rb_w['duplicate'], rb_w['op']['id'], rb_w['op']['state']), (True, op_w_id, 'interrupted'))

        # 2. Credential delivery after wall clock passes 24h on real delivered row -> cred.deliver refuses!
        self.main_sha = self.base_sha
        approved_c = self.ship_approve(cand, client_ref='ship-exp-cred')
        self.now += decisions.SHIP_TAP_SECONDS - 120
        merge_c = self.merge_pr(cand, pr_number=851, merged_at=_iso_utc(self.now - 10))
        op_c = self.store.read(self.ship_install(approved_c['id'], merge_c, client_ref='exp-cred-run')['op']['id'])
        self.now += 240
        self.assertEqual(self.requests.get(approved_c['id'])['state'], 'delivered')
        with self.assertRaises(cred.Refused) as cred_err:
            cred.deliver(op_c['steps'][0]['unit'], 'step', self.store)
        self.assertEqual(cred_err.exception.code, 'binding')
        self.assertIn('older than 24 hours', str(cred_err.exception))
        self.store.update(op_c['id'], lambda o: o.update(state='failed', verdict='expired before delivery'))

        # 3. Root entry (executor.main) after credential delivered, when clock passes 24h -> refuses before materialize!
        self.main_sha = self.base_sha
        approved_e = self.ship_approve(cand, client_ref='ship-exp-entry')
        self.now += decisions.SHIP_TAP_SECONDS - 120
        merge_e = self.merge_pr(cand, pr_number=852, merged_at=_iso_utc(self.now - 10))
        op_e = self.store.read(self.ship_install(approved_e['id'], merge_e, client_ref='exp-entry-run')['op']['id'])
        instr_e = cred.deliver(op_e['steps'][0]['unit'], 'step', self.store)
        self.now += 240
        self.assertEqual(self.requests.get(approved_e['id'])['state'], 'delivered')
        folder_e = state_root / (op_e['id'][3:] + '-1')
        folder_e.mkdir(parents=True)
        with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential', return_value=instr_e), \
                patch.object(st, 'Store', return_value=self.store), \
                patch.object(om_kit, 'materialize_release') as mat_e, \
                patch.object(om_kit, 'verify_tree') as vtree_e, \
                patch.object(dev, '_run') as child_e, \
                patch.dict(os.environ, {'STATE_DIRECTORY': str(folder_e)}), \
                contextlib.redirect_stdout(io.StringIO()):
            rc_e = executor.main([op_e['id'], '1'])
        self.assertEqual(rc_e, 1)
        mat_e.assert_not_called()
        vtree_e.assert_not_called()
        child_e.assert_not_called()
        self.assertNotIn('verifying', self.store.read(op_e['id'])['steps'][0])
        self.assertEqual(self.admin.settle(op_e['id'], 1, service_result='exit-code', exit_status='1',
                                           state_root=state_root)['state'], 'failed')

        # 4. Clock passes 24h during materialize_release (before verification-start claim) -> verify_tree never runs!
        self.main_sha = self.base_sha
        approved_v = self.ship_approve(cand, client_ref='ship-exp-preverify')
        self.now += decisions.SHIP_TAP_SECONDS - 120
        merge_v = self.merge_pr(cand, pr_number=853, merged_at=_iso_utc(self.now - 10))
        op_v = self.store.read(self.ship_install(approved_v['id'], merge_v, client_ref='exp-preverify-run')['op']['id'])
        instr_v = cred.deliver(op_v['steps'][0]['unit'], 'step', self.store)
        folder_v = state_root / (op_v['id'][3:] + '-1')
        folder_v.mkdir(parents=True)
        tree_v = self.tmp / 'prot-exp-v' / 'tree'
        tree_v.mkdir(parents=True)

        def mat_then_expire(*_a, **_kw):
            self.now += 240
            return {'path': str(tree_v), 'commit': merge_v, 'source_tree': '0' * 40}

        with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential', return_value=instr_v), \
                patch.object(st, 'Store', return_value=self.store), \
                patch.object(om_kit, 'materialize_release', side_effect=mat_then_expire), \
                patch.object(om_kit, 'verify_tree') as vtree_v, \
                patch.object(dev, '_run') as child_v, \
                patch.dict(os.environ, {'STATE_DIRECTORY': str(folder_v)}), \
                contextlib.redirect_stdout(io.StringIO()):
            rc_v = executor.main([op_v['id'], '1'])
        self.assertEqual(rc_v, 1)
        vtree_v.assert_not_called()
        child_v.assert_not_called()
        self.assertNotIn('verifying', self.store.read(op_v['id'])['steps'][0])
        self.assertEqual(self.requests.get(approved_v['id'])['state'], 'delivered')
        self.assertEqual(self.admin.settle(op_v['id'], 1, service_result='exit-code', exit_status='1',
                                           state_root=state_root)['state'], 'failed')

        # 5. Clock passes 24h DURING om_kit.verify_tree (after verifying claim, before updater claim) -> updater blocked!
        self.main_sha = self.base_sha
        approved_u = self.ship_approve(cand, client_ref='ship-exp-during-verify')
        self.now += decisions.SHIP_TAP_SECONDS - 120
        merge_u = self.merge_pr(cand, pr_number=854, merged_at=_iso_utc(self.now - 10))
        op_u = self.store.read(self.ship_install(approved_u['id'], merge_u, client_ref='exp-during-verify-run')['op']['id'])
        instr_u = cred.deliver(op_u['steps'][0]['unit'], 'step', self.store)
        folder_u = state_root / (op_u['id'][3:] + '-1')
        folder_u.mkdir(parents=True)
        tree_u = self.tmp / 'prot-exp-u' / 'tree'
        tree_u.mkdir(parents=True)

        def verify_then_expire(_path):
            self.assertTrue(self.store.read(op_u['id'])['steps'][0].get('verifying'))
            self.assertNotIn('dispatching', self.store.read(op_u['id'])['steps'][0])
            self.now += 240
            return True, 'PASS'

        with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential', return_value=instr_u), \
                patch.object(st, 'Store', return_value=self.store), \
                patch.object(om_kit, 'materialize_release',
                             return_value={'path': str(tree_u), 'commit': merge_u, 'source_tree': '0' * 40}), \
                patch.object(om_kit, 'verify_tree', side_effect=verify_then_expire), \
                patch.object(om_kit, 'protected_identity', return_value=None), \
                patch.object(dev, '_run') as child_u, \
                patch.dict(os.environ, {'STATE_DIRECTORY': str(folder_u)}), \
                contextlib.redirect_stdout(io.StringIO()):
            rc_u = executor.main([op_u['id'], '1'])
        self.assertEqual(rc_u, 1)
        child_u.assert_not_called()
        self.assertTrue(self.store.read(op_u['id'])['steps'][0].get('verifying'))
        self.assertNotIn('dispatching', self.store.read(op_u['id'])['steps'][0])
        self.assertFalse((folder_u / 'dispatch.json').exists())
        self.assertEqual(self.admin.settle(op_u['id'], 1, service_result='exit-code', exit_status='1',
                                           state_root=state_root)['state'], 'failed')

        # 6. Clock passes 24h AFTER updater dispatch claim (during _run) -> already-started updater finishes and
        #    exact spent readback still returns succeeded read-only!
        self.main_sha = self.base_sha
        approved_f = self.ship_approve(cand, client_ref='ship-exp-after-claim')
        self.now += decisions.SHIP_TAP_SECONDS - 120
        merge_f = self.merge_pr(cand, pr_number=855, merged_at=_iso_utc(self.now - 10))
        op_f = self.store.read(self.ship_install(approved_f['id'], merge_f, client_ref='exp-after-claim-run')['op']['id'])
        instr_f = cred.deliver(op_f['steps'][0]['unit'], 'step', self.store)
        folder_f = state_root / (op_f['id'][3:] + '-1')
        folder_f.mkdir(parents=True)
        tree_f = self.tmp / 'prot-exp-f' / 'tree'
        tree_f.mkdir(parents=True)
        installed_after_f = {'version': '5.0.3', 'commit': merge_f,
                             'tree': _git(self.repo, 'rev-parse', merge_f + '^{tree}')}
        id_f = {'n': 0}

        def id_seq_f():
            id_f['n'] += 1
            return dict(self.installed) if id_f['n'] == 1 else dict(installed_after_f)

        def run_then_expire(*_a, **_kw):
            self.assertTrue(self.store.read(op_f['id'])['steps'][0].get('dispatching'))
            self.now += 240
            return SimpleNamespace(returncode=0)

        with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential', return_value=instr_f), \
                patch.object(st, 'Store', return_value=self.store), \
                patch.object(om_kit, 'materialize_release',
                             return_value={'path': str(tree_f), 'commit': merge_f, 'source_tree': '0' * 40}), \
                patch.object(om_kit, 'verify_tree', return_value=(True, 'PASS')), \
                patch.object(om_kit, 'protected_identity', return_value=None), \
                patch.object(dev, 'installed_identity', side_effect=id_seq_f), \
                patch.object(dev, '_transaction', return_value={'status': 'complete'}), \
                patch.object(dev, '_run', side_effect=run_then_expire) as child_f, \
                patch.dict(os.environ, {'STATE_DIRECTORY': str(folder_f)}), \
                contextlib.redirect_stdout(io.StringIO()):
            rc_f = executor.main([op_f['id'], '1'])
        self.assertEqual(rc_f, 0)
        child_f.assert_called_once()
        settled_f = self.admin.settle(op_f['id'], 1, service_result='success', exit_status='0', state_root=state_root)
        self.assertEqual(settled_f['state'], 'succeeded')
        self.assertEqual(self.requests.get(approved_f['id'])['state'], 'delivered')
        rb_f = self.ship_install(approved_f['id'], merge_f, client_ref='exp-after-claim-readback')
        self.assertEqual((rb_f['duplicate'], rb_f['op']['id'], rb_f['op']['state']), (True, op_f['id'], 'succeeded'))

    def test_stale_tap_withdrawn_superseded_and_proposal_client_ref_rules(self):
        cand = self.make_candidate()
        first = self.ship_propose(cand, client_ref='ship-ref-1')
        # Same client_ref with same candidate returns same card idempotently (even if main moves).
        self.main_sha = cand
        self.assertEqual(self.ship_propose(cand, client_ref='ship-ref-1'), first)
        # Same client_ref with different candidate refuses.
        self.main_sha = self.base_sha
        cand2 = self.make_candidate({'VERSION': '5.0.5\n'}, branch='orca/ship-505')
        with self.assertRaisesRegex(adm.Refusal, 'already binds another candidate'):
            self.ship_propose(cand2, client_ref='ship-ref-1')
        # New client_ref supersedes prior ship card for same candidate.
        second = self.ship_propose(cand, client_ref='ship-ref-2')
        self.assertNotEqual(second['card'], first['card'])
        self.assertEqual(self.requests.get(first['card'])['state'], 'superseded')
        # Approved card becomes stale after 24h and refuses.
        answered = self.deliver(self.tap(self.shown(second['card']), option=0)['id'])
        merge_sha = self.merge_pr(cand, pr_number=810)
        self.now += decisions.SHIP_TAP_SECONDS + 1
        with self.assertRaisesRegex(adm.Refusal, 'card_stale'):
            self.ship_install(answered['id'], merge_sha, client_ref='stale-try')
        # Withdrawn card refuses.
        self.main_sha = self.base_sha
        third = self.ship_approve(cand, client_ref='ship-ref-3')
        self.requests.retire(third['id'], 'closed')
        self.main_sha = merge_sha
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.ship_install(third['id'], merge_sha, client_ref='closed-try')

    def test_post_reservation_no_step_refusal_releases_lock_and_keeps_card_spent_for_immediate_and_queued_starts(self):
        # a27 (1): When a ship operation already owns release:dev (reserved=True, state='planned', steps=[])
        # and freshness or withdrawal refuses before step 1 is booked (both at second replan and at locked
        # step creation, for both immediate and queued starts), the untouched no-step operation becomes
        # terminal and releases its reservation, the card stays durably spent, and a fresh proposal acquires
        # release:dev cleanly. A booked/started/uncertain operation is never released.
        cand = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'Reservation release test\n'}, branch='orca/res-rel')

        def close_card(card_id):
            return self.send({'v': 1, 'op': 'owner.close', 'id': card_id,
                              'sender': {'handle': self.sender('director')['handle'], 'pane': 'tab:leaf'}})['request']

        def assert_fresh_proposal_acquires_lock(tag, pr_num):
            self.main_sha = self.base_sha
            fresh = self.ship_approve(cand, client_ref='fresh-' + tag)
            fresh_merge = self.merge_pr(cand, pr_number=pr_num)
            res = self.ship_install(fresh['id'], fresh_merge, client_ref='fresh-run-' + tag)
            self.assertEqual(res['run'], 'detached')
            fresh_op = self.store.read(res['op']['id'])
            self.assertEqual(fresh_op['state'], 'running')
            self.store.update(fresh_op['id'], lambda o: o.update(state='succeeded', verdict='done ' + tag))

        # 1. Immediate start: refusal at SECOND replan (freshness expiry & withdrawal) and LOCKED step creation.
        for idx, (stage, trigger) in enumerate((
                ('second_replan', 'stale'),
                ('second_replan', 'withdraw'),
                ('locked_step', 'stale'),
                ('locked_step', 'withdraw'),
        ), start=1):
            with self.subTest(mode='immediate', stage=stage, trigger=trigger):
                self.main_sha = self.base_sha
                approved = self.ship_approve(cand, client_ref=f'imm-{stage}-{trigger}')
                merge_sha = self.merge_pr(cand, pr_number=900 + idx)
                orig_binding = self.admin.effect_binding
                orig_update = self.store.update
                fired = {'done': False}

                def fire_trigger(_card=approved['id'], _trigger=trigger):
                    if _trigger == 'stale':
                        self.now += decisions.SHIP_TAP_SECONDS + 1
                    else:
                        close_card(_card)

                def intercept_binding(op, cap, *, replan=False, locked=False,
                                      _orig=orig_binding, _stage=stage, _fired=fired, _fire=fire_trigger):
                    if (not _fired['done'] and _stage == 'second_replan' and replan and not locked
                            and op.get('ship_card') is not None and op.get('reserved') is True and not op.get('steps')):
                        _fired['done'] = True
                        _fire()
                    return _orig(op, cap, replan=replan, locked=locked)

                def intercept_update(op_id, mutate, _orig=orig_update, _stage=stage, _fired=fired, _fire=fire_trigger):
                    if not _fired['done'] and _stage == 'locked_step' and getattr(mutate, '__name__', '') == 'record':
                        _fired['done'] = True
                        _fire()
                    return _orig(op_id, mutate)

                launches_before = len(self.launches())
                with patch.object(self.admin, 'effect_binding', side_effect=intercept_binding), \
                        patch.object(self.store, 'update', side_effect=intercept_update), \
                        self.assertRaises(adm.Refusal) as caught:
                    self.ship_install(approved['id'], merge_sha, client_ref=f'imm-run-{stage}-{trigger}')
                self.assertTrue(fired['done'])
                self.assertEqual(len(self.launches()), launches_before)
                expected_code = 'card_stale' if trigger == 'stale' else 'card_changed'
                self.assertEqual(caught.exception.code, expected_code)
                row = self.requests.get(approved['id'])
                self.assertIn('confirm_operation', row)
                self.assertEqual(row['confirm_commit']['sha'], merge_sha)
                op = self.store.read(row['confirm_operation'])
                self.assertEqual(op['state'], 'failed')
                self.assertFalse(op.get('reserved'))
                self.assertEqual(op['steps'], [])
                self.assertEqual(self.admin.blockers({'id': 'op-probe0000000', 'plan': {'locks': ['release:dev']}}), [])
                # Exact retry returns the terminal spent operation read-only.
                retry = self.ship_install(approved['id'], merge_sha, client_ref=f'imm-retry-{stage}-{trigger}')
                self.assertEqual((retry['duplicate'], retry['op']['id'], retry['op']['state']),
                                 (True, op['id'], 'failed'))
                assert_fresh_proposal_acquires_lock(f'imm-{stage}-{trigger}', 920 + idx)

        # 2. Queued start (start_waiting): refusal at SECOND replan and LOCKED step creation (stale & withdraw).
        for idx, (stage, trigger) in enumerate((
                ('second_replan', 'stale'),
                ('second_replan', 'withdraw'),
                ('locked_step', 'stale'),
                ('locked_step', 'withdraw'),
        ), start=1):
            with self.subTest(mode='queued', stage=stage, trigger=trigger):
                blocker = self.store.create({
                    'capability': 'dev.release.install', 'class': 'M', 'args': {}, 'state': 'running',
                    'epoch': self.store.state()['epoch'], 'plan': {'locks': ['release:dev']}, 'steps': [],
                    'initiator': {'kind': 'owner-cli', 'peer': 'owner'}, 'source': {'kind': 'owner-cli'},
                })
                self.main_sha = self.base_sha
                approved = self.ship_approve(cand, client_ref=f'q-{stage}-{trigger}')
                merge_sha = self.merge_pr(cand, pr_number=940 + idx)
                queued = self.ship_install(approved['id'], merge_sha, client_ref=f'q-run-{stage}-{trigger}')
                self.assertEqual(queued['run'], 'waiting')
                op_id = queued['op']['id']
                self.store.update(blocker['id'], lambda o: o.update(state='succeeded', verdict='done'))

                orig_binding = self.admin.effect_binding
                orig_update = self.store.update
                fired = {'done': False}

                def fire_q(_card=approved['id'], _trigger=trigger):
                    if _trigger == 'stale':
                        self.now += decisions.SHIP_TAP_SECONDS + 1
                    else:
                        close_card(_card)

                def intercept_q(op, cap, *, replan=False, locked=False,
                                _orig=orig_binding, _stage=stage, _fired=fired, _fire=fire_q):
                    if (not _fired['done'] and _stage == 'second_replan' and replan and not locked
                            and op.get('ship_card') is not None and op.get('reserved') is True and not op.get('steps')):
                        _fired['done'] = True
                        _fire()
                    return _orig(op, cap, replan=replan, locked=locked)

                def intercept_q_update(oid, mutate, _orig=orig_update, _stage=stage, _fired=fired, _fire=fire_q):
                    if not _fired['done'] and _stage == 'locked_step' and getattr(mutate, '__name__', '') == 'record':
                        _fired['done'] = True
                        _fire()
                    return _orig(oid, mutate)

                launches_before = len(self.launches())
                with patch.object(self.admin, 'effect_binding', side_effect=intercept_q), \
                        patch.object(self.store, 'update', side_effect=intercept_q_update):
                    self.assertEqual(self.admin.start_waiting(), [])
                self.assertTrue(fired['done'])
                self.assertEqual(len(self.launches()), launches_before)
                op = self.store.read(op_id)
                self.assertEqual(op['state'], 'interrupted')
                self.assertFalse(op.get('reserved'))
                self.assertEqual(op['steps'], [])
                self.assertEqual(self.admin.blockers({'id': 'op-probe0000000', 'plan': {'locks': ['release:dev']}}), [])
                row = self.requests.get(approved['id'])
                self.assertEqual(row['confirm_operation'], op_id)
                retry = self.ship_install(approved['id'], merge_sha, client_ref=f'q-retry-{stage}-{trigger}')
                self.assertEqual((retry['duplicate'], retry['op']['id'], retry['op']['state']),
                                 (True, op_id, 'interrupted'))
                assert_fresh_proposal_acquires_lock(f'q-{stage}-{trigger}', 960 + idx)

        # 3. Safety guard: an uncertain error or an already-booked/started step is NEVER released.
        self.main_sha = self.base_sha
        approved_booked = self.ship_approve(cand, client_ref='booked-crash')
        merge_booked = self.merge_pr(cand, pr_number=980)
        orig_runner = self.admin.runner
        with patch.object(self.admin, 'runner', side_effect=OSError('systemd-run failed after step booked')), \
                self.assertRaises(adm.Refusal):
            self.ship_install(approved_booked['id'], merge_booked, client_ref='booked-crash-run')
        booked_op = self.store.read(self.requests.get(approved_booked['id'])['confirm_operation'])
        self.assertEqual(booked_op['state'], 'starting')
        self.assertTrue(booked_op.get('reserved'))
        self.assertEqual(len(booked_op['steps']), 1)
        self.assertEqual(self.admin.blockers({'id': 'op-probe0000000', 'plan': {'locks': ['release:dev']}}),
                         [booked_op['id']])
        # Even if a Refusal is raised AFTER step 1 was booked, _not_started leaves the booked op intact.
        self.admin.runner = orig_runner
        with patch.object(adm, 'launch_argv', side_effect=adm.Refusal('profile', 'post-book refusal')), \
                self.assertRaises(adm.Refusal):
            self.store.update(booked_op['id'], lambda o: o.update(state='failed', verdict='cleanup booked_op'))
            self.main_sha = self.base_sha
            approved_post = self.ship_approve(cand, client_ref='post-book-refusal')
            merge_post = self.merge_pr(cand, pr_number=981)
            self.ship_install(approved_post['id'], merge_post, client_ref='post-book-refusal-run')
        post_op = self.store.read(self.requests.get(approved_post['id'])['confirm_operation'])
        self.assertEqual(post_op['state'], 'starting')
        self.assertTrue(post_op.get('reserved'))
        self.assertEqual(len(post_op['steps']), 1)
        self.assertEqual(self.admin.blockers({'id': 'op-probe0000000', 'plan': {'locks': ['release:dev']}}),
                         [post_op['id']])

    def test_native_resolve_request_withdraws_delivered_spent_ship_authority_and_preserves_receipt_readback_and_finish_policy(self):
        # a27 (2) + advisory (1): Native owner.close (`omctl tasks resolve-request`) accurately withdraws
        # pre-dispatch ship authority even when tap was delivered and confirm_operation exists, preserving
        # immutable receipt, operation ID and historical readback, preventing unclaimed effects including
        # during verification with bounded status reason, retaining finish policy after updater claim,
        # handling duplicate withdraw idempotently, and preventing accidental widening.
        cand = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'Native close test\n'}, branch='orca/native-close')
        state_root = self.tmp / 'close-govr-state'

        def native_close(card_id, *, role='director', project=None, sender=None):
            base = sender or self.sender(role, project)
            return self.send({'v': 1, 'op': 'owner.close', 'id': card_id,
                              'sender': {'handle': base['handle'], 'pane': 'tab:leaf'}})['request']

        def prepare_delivered(tag, pr_num):
            self.main_sha = self.base_sha
            approved = self.ship_approve(cand, client_ref='close-' + tag)
            self.assertEqual(approved['state'], 'delivered')
            merge_sha = self.merge_pr(cand, pr_number=pr_num)
            reply = self.ship_install(approved['id'], merge_sha, client_ref='close-run-' + tag)
            op = self.store.read(reply['op']['id'])
            instr = cred.deliver(op['steps'][0]['unit'], 'step', self.store)
            return approved, merge_sha, op, instr

        # 1. Native owner.close on a delivered, spent ship card DURING verification (after verifying claim,
        #    before updater dispatching claim): blocks updater with bounded withdrawal reason, preserves
        #    immutable receipt, confirm_operation, confirm_commit, delivery receipt and readback!
        approved_v, merge_v, op_v, instr_v = prepare_delivered('during-verify', 985)
        before_row = self.requests.get(approved_v['id'])
        self.assertEqual(before_row['state'], 'delivered')
        self.assertEqual(before_row['confirm_operation'], op_v['id'])
        folder_v = state_root / (op_v['id'][3:] + '-1')
        folder_v.mkdir(parents=True)
        tree_v = self.tmp / 'prot-close-v' / 'tree'
        tree_v.mkdir(parents=True)

        def verify_then_native_close(_path):
            step = self.store.read(op_v['id'])['steps'][0]
            self.assertTrue(step.get('verifying'))
            self.assertNotIn('dispatching', step)
            closed = native_close(approved_v['id'])
            self.assertEqual(closed['state'], 'closed')
            self.assertEqual(closed['delivery'].get('invalidated'), 'closed')
            self.assertIs(closed['delivery'].get('final'), True)
            # Duplicate native withdraw is idempotent and preserves every immutable field.
            dup_closed = native_close(approved_v['id'])
            self.assertEqual(dup_closed, closed)
            return True, 'PASS'

        with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential', return_value=instr_v), \
                patch.object(st, 'Store', return_value=self.store), \
                patch.object(om_kit, 'materialize_release',
                             return_value={'path': str(tree_v), 'commit': merge_v, 'source_tree': '0' * 40}), \
                patch.object(om_kit, 'verify_tree', side_effect=verify_then_native_close), \
                patch.object(om_kit, 'protected_identity', return_value=None), \
                patch.object(dev, '_run') as child_v, \
                patch.dict(os.environ, {'STATE_DIRECTORY': str(folder_v)}), \
                contextlib.redirect_stdout(io.StringIO()):
            rc_v = executor.main([op_v['id'], '1'])
        self.assertEqual(rc_v, 1)
        child_v.assert_not_called()
        self.assertFalse((folder_v / 'dispatch.json').exists())
        self.assertTrue(self.store.read(op_v['id'])['steps'][0].get('verifying'))
        self.assertNotIn('dispatching', self.store.read(op_v['id'])['steps'][0])
        res_v = json.loads((folder_v / 'result.json').read_text())
        self.assertEqual((res_v['code'], res_v['outcome']), ('binding', 'not-dispatched'))
        # Bounded status reason names withdrawal rather than opaque launch failure.
        self.assertIn('withdrawn', res_v['verdict'].lower())
        self.assertNotIn('could not recheck its protected caller records', res_v['verdict'])
        settled_v = self.admin.settle(op_v['id'], 1, service_result='exit-code', exit_status='1', state_root=state_root)
        self.assertEqual(settled_v['state'], 'failed')
        self.assertIn('withdrawn', settled_v['verdict'].lower())
        after_row = self.requests.get(approved_v['id'])
        for field in ('decision', 'decision_seal', 'decision_receipt', 'answer', 'answer_option',
                      'answer_source', 'answered_at', 'confirm_operation', 'confirm_commit'):
            self.assertEqual(after_row[field], before_row[field])
        self.assertEqual(after_row['delivery']['receipt'], before_row['delivery']['receipt'])
        self.assertEqual(q.confirm_label(after_row), 'Approved; admitted as ' + op_v['id'])
        # Historical readback via both ship_install duplicate and operation.show stays intact.
        rb_v = self.ship_install(approved_v['id'], merge_v, client_ref='close-readback-v')
        self.assertEqual((rb_v['duplicate'], rb_v['op']['id'], rb_v['op']['state']), (True, op_v['id'], 'failed'))
        shown_v = self.send({'v': 1, 'op': 'operation.show', 'id': op_v['id'], 'sender': self.sender('director')})
        self.assertEqual(shown_v['result']['op']['id'], op_v['id'])

        # 2. Time order AFTER updater claim: dispatching claimed first, native owner.close runs during
        #    updater _run -> already-claimed updater retains finish policy and settles succeeded!
        approved_f, merge_f, op_f, instr_f = prepare_delivered('after-dispatch-claim', 986)
        before_f = self.requests.get(approved_f['id'])
        folder_f = state_root / (op_f['id'][3:] + '-1')
        folder_f.mkdir(parents=True)
        tree_f = self.tmp / 'prot-close-f' / 'tree'
        tree_f.mkdir(parents=True)
        installed_after = {'version': '5.0.3', 'commit': merge_f,
                           'tree': _git(self.repo, 'rev-parse', merge_f + '^{tree}')}
        id_calls = {'n': 0}

        def id_seq():
            id_calls['n'] += 1
            return dict(self.installed) if id_calls['n'] == 1 else dict(installed_after)

        def run_then_native_close(*_a, **_kw):
            self.assertTrue(self.store.read(op_f['id'])['steps'][0].get('dispatching'))
            self.assertTrue((folder_f / 'dispatch.json').exists())
            closed = native_close(approved_f['id'])
            self.assertEqual((closed['state'], closed['delivery'].get('invalidated')), ('closed', 'closed'))
            return SimpleNamespace(returncode=0)

        with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential', return_value=instr_f), \
                patch.object(st, 'Store', return_value=self.store), \
                patch.object(om_kit, 'materialize_release',
                             return_value={'path': str(tree_f), 'commit': merge_f, 'source_tree': '0' * 40}), \
                patch.object(om_kit, 'verify_tree', return_value=(True, 'PASS')), \
                patch.object(om_kit, 'protected_identity', return_value=None), \
                patch.object(dev, 'installed_identity', side_effect=id_seq), \
                patch.object(dev, '_transaction', return_value={'status': 'complete'}), \
                patch.object(dev, '_run', side_effect=run_then_native_close) as child_f, \
                patch.dict(os.environ, {'STATE_DIRECTORY': str(folder_f)}), \
                contextlib.redirect_stdout(io.StringIO()):
            rc_f = executor.main([op_f['id'], '1'])
        self.assertEqual(rc_f, 0)
        child_f.assert_called_once()
        settled_f = self.admin.settle(op_f['id'], 1, service_result='success', exit_status='0', state_root=state_root)
        self.assertEqual(settled_f['state'], 'succeeded')
        after_f = self.requests.get(approved_f['id'])
        self.assertEqual(after_f['decision_receipt'], before_f['decision_receipt'])
        self.assertEqual(after_f['confirm_operation'], op_f['id'])
        rb_f = self.ship_install(approved_f['id'], merge_f, client_ref='close-readback-f')
        self.assertEqual((rb_f['duplicate'], rb_f['op']['id'], rb_f['op']['state']), (True, op_f['id'], 'succeeded'))

        # 3. No accidental widening: lead or different Director incarnation cannot close ship card;
        #    ordinary delivered confirm card retains existing behavior (owner.close does not mutate it).
        self.main_sha = self.base_sha
        approved_w = self.ship_approve(cand, client_ref='close-no-widen')
        with self.assertRaises(adm.Refusal):
            native_close(approved_w['id'], role='lead', project='pod')
        self.assertEqual(self.requests.get(approved_w['id'])['state'], 'delivered')
        # Simulate a rotated Director incarnation trying to close the predecessor's ship card.
        saved_inc = self.native.terminals['term_director']['incarnationId']
        try:
            self.native.terminals['term_director']['incarnationId'] = 'inc_director_rotated'
            with self.assertRaises(adm.Refusal):
                native_close(approved_w['id'])
            self.assertEqual(self.requests.get(approved_w['id'])['state'], 'delivered')
        finally:
            self.native.terminals['term_director']['incarnationId'] = saved_inc
        # Ordinary delivered confirm card keeps its existing behavior.
        ordinary = self.deliver(self.approved('dev.reboot', client_ref='ord-delivered')['id'])
        self.assertEqual(ordinary['state'], 'delivered')
        self.assertIn('confirm_operation', ordinary)
        ord_after = native_close(ordinary['id'])
        self.assertEqual(ord_after['state'], 'delivered')
        self.assertNotIn('invalidated', ord_after['delivery'])

    def test_advisories_bounded_root_reasons_expired_delivered_card_and_malformed_repo_readback_fallback(self):
        cand = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'Advisories test\n'}, branch='orca/advisories')
        state_root = self.tmp / 'adv-govr-state'

        # Advisory 1: Bounded fixed status reasons at root entry / pre-verify / pre-updater for stale and Stop
        # (withdrawal is also asserted above).
        for reason_kind, pr_num, expected_fragment in (
                ('stale', 990, 'older than 24 hours'),
                ('stop', 991, 'stopped or the operation was cancelled'),
        ):
            with self.subTest(reason_kind=reason_kind):
                self.main_sha = self.base_sha
                approved = self.ship_approve(cand, client_ref='adv-reason-' + reason_kind)
                merge_sha = self.merge_pr(cand, pr_number=pr_num)
                op = self.store.read(self.ship_install(approved['id'], merge_sha, client_ref='adv-run-' + reason_kind)['op']['id'])
                instr = cred.deliver(op['steps'][0]['unit'], 'step', self.store)
                if reason_kind == 'stale':
                    self.now += decisions.SHIP_TAP_SECONDS + 1
                else:
                    self.admin.stop('fixture', f'{card_fixtures.OWNER_NAME} stopped before entry')
                folder = state_root / (op['id'][3:] + '-1')
                folder.mkdir(parents=True)
                with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential', return_value=instr), \
                        patch.object(st, 'Store', return_value=self.store), \
                        patch.object(om_kit, 'materialize_release') as mat, \
                        patch.dict(os.environ, {'STATE_DIRECTORY': str(folder)}), \
                        contextlib.redirect_stdout(io.StringIO()):
                    rc = executor.main([op['id'], '1'])
                self.assertEqual(rc, 1)
                mat.assert_not_called()
                res = json.loads((folder / 'result.json').read_text())
                self.assertEqual((res['code'], res['outcome']), ('binding', 'not-dispatched'))
                self.assertIn(expected_fragment, res['verdict'].lower())
                self.assertNotIn('could not re-prove its exact native caller', res['verdict'])
                settled = self.admin.settle(op['id'], 1, service_result='exit-code', exit_status='1', state_root=state_root)
                self.assertIn(expected_fragment, settled['verdict'].lower())
                if reason_kind == 'stop':
                    self.admin.resume('fixture', f'{card_fixtures.OWNER_NAME} resumed')

        # Advisory 2: Expired delivered/unspent ship card displays truthfully both before and after expire(),
        # emits on owner.cards so Telegram re-edits the card, and still refuses post-merge install with card_stale.
        self.main_sha = self.base_sha
        unspent = self.ship_approve(cand, client_ref='adv-exp-unspent')
        self.assertEqual(unspent['state'], 'delivered')
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': unspent['id'], 'state': 'delivered',
                       'view': q.card_view(self.requests.get(unspent['id']), now=self.now)})
        self.assertEqual(q.confirm_label(self.requests.get(unspent['id'])), 'Approved; ready for release gate and merge')
        # Advance clock past 24h: BEFORE expire() even runs, confirm_label and Relay._owner_text show Expired.
        self.now += decisions.SHIP_TAP_SECONDS + 1
        stale_row = self.requests.get(unspent['id'])
        self.assertEqual(stale_row['state'], 'delivered')
        self.assertEqual(q.confirm_label(stale_row), 'Expired; nothing ran')
        rendered_before = relay.Relay._owner_text(stale_row)
        self.assertIn('Expired; nothing ran', rendered_before)
        self.assertNotIn('ready for release gate and merge', rendered_before)
        # owner.cards triggers expire(), transitions unspent delivered ship card to 'expired', clears edited_state,
        # and returns it so the relay edits the Telegram message to Expired.
        cards_reply = self.as_relay({'v': 1, 'op': 'owner.cards'})
        expired_row = self.requests.get(unspent['id'])
        self.assertEqual(expired_row['state'], 'expired')
        self.assertIs(expired_row['delivery'].get('final'), True)
        self.assertNotIn('edited_state', expired_row['card'])
        self.assertIn(unspent['id'], [r['id'] for r in cards_reply['requests']])
        self.assertIn('Expired; nothing ran', relay.Relay._owner_text(expired_row))
        # Post-merge install on the expired card still refuses with card_stale.
        merge_exp = self.merge_pr(cand, pr_number=992)
        with self.assertRaisesRegex(adm.Refusal, 'card_stale'):
            self.ship_install(unspent['id'], merge_exp, client_ref='adv-exp-try')

        # Advisory 3: Malformed nested base.repo / head.repo API data yields bounded PlanError -> Refusal so
        # a concurrent request spending the card during planning falls back cleanly to spent readback instead
        # of crashing with AttributeError.
        self.main_sha = self.base_sha
        spent_card = self.ship_approve(cand, client_ref='adv-malformed-repo')
        merge_ok = self.merge_pr(cand, pr_number=993)
        malformed_detail = {'number': 993, 'state': 'closed', 'merged': True, 'merged_at': _iso_utc(self.now + 60),
                            'merge_commit_sha': merge_ok,
                            'base': {'ref': 'main', 'repo': 'not-a-dict'},
                            'head': {'sha': cand, 'repo': ['not-a-dict']}}
        calls = []
        raced_op = {'id': None}

        def malformed_read(argv, *, timeout):
            calls.append(argv)
            if len(calls) == 1:
                return SimpleNamespace(returncode=0,
                                       stdout=json.dumps([[{'number': 993, 'merge_commit_sha': merge_ok}]]).encode(),
                                       stderr=b'')
            # While this call reads malformed nested repo JSON, a concurrent valid request spends the card.
            with patch.object(dev, 'merged_release_pr', self._fake_pr):
                raced_op['id'] = self.ship_install(spent_card['id'], merge_ok, client_ref='adv-malformed-winner')['op']['id']
            return SimpleNamespace(returncode=0, stdout=json.dumps(malformed_detail).encode(), stderr=b'')

        with patch.object(dev, 'merged_release_pr', REAL_MERGED_RELEASE_PR), \
                patch.object(dev, '_read', side_effect=malformed_read):
            fallback = self.ship_install(spent_card['id'], merge_ok, client_ref='adv-malformed-loser')
        self.assertEqual(len(calls), 2)
        self.assertEqual((fallback['duplicate'], fallback['op']['id']), (True, raced_op['id']))

    def test_released_no_step_ship_reservation_wakes_queued_successor_once_for_immediate_and_queued_holders(self):
        # a28.1: When a reserved no-step ship op is definitely refused before step 1 exists, releasing
        # release:dev wakes waiting operations via start_waiting() after unlocking (both immediate and
        # queued holder paths) without recursive queue thrash or duplicate starts, while never unreserving
        # booked, started or uncertain operations and preserving spent receipts and idempotent readback.
        def close_card(card_id):
            return self.send({'v': 1, 'op': 'owner.close', 'id': card_id,
                              'sender': {'handle': self.sender('director')['handle'], 'pane': 'tab:leaf'}})['request']

        def make_pr(head_sha, merge_sha, pr_number, merged_at=None):
            return {'number': pr_number, 'head_sha': head_sha, 'merge_commit_sha': merge_sha,
                    'base_ref': 'main',
                    'merged_at': merged_at if merged_at is not None else _iso_utc(self.now + 60)}

        def prepare_pair(tag, pr_a, pr_b):
            self.main_sha = self.base_sha
            cand_a = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'orig ' + tag + '\n'},
                                         branch='orca/a281-a-' + tag)
            card_a = self.ship_approve(cand_a, client_ref='a281-card-a-' + tag)
            merge_a = self.merge_pr(cand_a, base_sha=self.base_sha, pr_number=pr_a)
            prs = {merge_a: make_pr(cand_a, merge_a, pr_a)}
            self.now += 1000
            cand_b = self.make_candidate({'VERSION': '5.0.4\n', 'README.md': 'succ ' + tag + '\n'},
                                         branch='orca/a281-b-' + tag, base=merge_a)
            card_b = self.ship_approve(cand_b, client_ref='a281-card-b-' + tag)
            self.main_sha = merge_a
            self.pr = lambda sha, _prs=prs: copy.deepcopy(_prs[sha])

            def queue_successor(orig_op_id):
                merge_b = self.merge_pr(cand_b, base_sha=merge_a, pr_number=pr_b)
                prs[merge_b] = make_pr(cand_b, merge_b, pr_b)
                self.pr = lambda sha, _prs=prs: copy.deepcopy(_prs[sha])
                succ = self.ship_install(card_b['id'], merge_b, client_ref='a281-run-b-' + tag)
                self.assertEqual(succ['run'], 'waiting')
                self.assertEqual(succ['waiting_on'], [orig_op_id])
                return merge_b, succ['op']['id']

            return card_a, merge_a, card_b, queue_successor

        # 1. Immediate holder path: refusal at final replan or locked step booking wakes queued successor once.
        for idx, (stage, trigger) in enumerate((
                ('second_replan', 'withdraw'),
                ('second_replan', 'stale'),
                ('locked_step', 'withdraw'),
                ('locked_step', 'stale'),
        ), start=1):
            with self.subTest(mode='immediate', stage=stage, trigger=trigger):
                tag = f'imm-{stage}-{trigger}'
                card_a, merge_a, card_b, queue_succ = prepare_pair(tag, 1000 + idx * 2, 1001 + idx * 2)
                orig_binding = self.admin.effect_binding
                orig_update = self.store.update
                orig_start_waiting = self.admin.start_waiting
                state = {'fired': False, 'succ_id': None, 'merge_b': None, 'sw_calls': 0}

                def trigger_event(orig_op_id, _card_a=card_a['id'], _trigger=trigger,
                                  _queue=queue_succ, _state=state):
                    _state['merge_b'], _state['succ_id'] = _queue(orig_op_id)
                    if _trigger == 'withdraw':
                        close_card(_card_a)
                    else:
                        # Advance past card_a's 24h window while keeping card_b (tapped +1000s later) fresh.
                        self.now += decisions.SHIP_TAP_SECONDS - 500

                def intercept_binding(op, cap, *, replan=False, locked=False,
                                      _orig=orig_binding, _stage=stage, _state=state, _card_a=card_a['id'],
                                      _fire=trigger_event):
                    if (not _state['fired'] and _stage == 'second_replan' and replan and not locked
                            and (op.get('ship_card') or {}).get('id') == _card_a
                            and op.get('reserved') is True and not op.get('steps')):
                        _state['fired'] = True
                        _fire(op['id'])
                    return _orig(op, cap, replan=replan, locked=locked)

                def intercept_update(op_id, mutate, _orig=orig_update, _stage=stage, _state=state,
                                     _card_a=card_a['id'], _fire=trigger_event):
                    if not _state['fired'] and _stage == 'locked_step' and getattr(mutate, '__name__', '') == 'record':
                        cur = self.store.read(op_id)
                        if (cur.get('ship_card') or {}).get('id') == _card_a:
                            _state['fired'] = True
                            _fire(op_id)
                    return _orig(op_id, mutate)

                def spy_start_waiting(_orig=orig_start_waiting, _state=state):
                    _state['sw_calls'] += 1
                    return _orig()

                launches_before = len(self.launches())
                with patch.object(self.admin, 'effect_binding', side_effect=intercept_binding), \
                        patch.object(self.store, 'update', side_effect=intercept_update), \
                        patch.object(self.admin, 'start_waiting', side_effect=spy_start_waiting), \
                        self.assertRaises(adm.Refusal) as caught:
                    self.ship_install(card_a['id'], merge_a, client_ref='a281-run-a-' + tag)
                self.assertTrue(state['fired'])
                self.assertEqual(caught.exception.code, 'card_changed' if trigger == 'withdraw' else 'card_stale')
                self.assertEqual(state['sw_calls'], 1)
                row_a = self.requests.get(card_a['id'])
                orig_op = self.store.read(row_a['confirm_operation'])
                self.assertEqual(row_a['confirm_commit']['sha'], merge_a)
                self.assertEqual(orig_op['state'], 'failed')
                self.assertFalse(orig_op.get('reserved'))
                self.assertEqual(orig_op['steps'], [])
                # Exact spent readback on original card remains intact.
                retry_a = self.ship_install(card_a['id'], merge_a, client_ref='a281-retry-a-' + tag)
                self.assertEqual((retry_a['duplicate'], retry_a['op']['id'], retry_a['op']['state']),
                                 (True, orig_op['id'], 'failed'))
                # Successor started automatically, exactly once, with no manual start_waiting() call.
                succ_op = self.store.read(state['succ_id'])
                self.assertEqual(succ_op['state'], 'running')
                self.assertTrue(succ_op.get('reserved'))
                self.assertNotIn('waiting_on', succ_op)
                self.assertEqual(len(succ_op['steps']), 1)
                new_launches = self.launches()[launches_before:]
                self.assertEqual(len(new_launches), 1)
                self.assertIn('--unit=' + succ_op['steps'][0]['unit'].removesuffix('.service'), new_launches[0])
                self.store.update(succ_op['id'], lambda o: o.update(state='succeeded', verdict='cleanup ' + tag))

        # 2. Queued holder path: single start_waiting() wakes original, original refuses after reserving,
        #    and successor starts once in that same scheduler pass without recursion or a second call.
        for idx, (stage, trigger) in enumerate((
                ('second_replan', 'withdraw'),
                ('second_replan', 'stale'),
                ('locked_step', 'withdraw'),
                ('locked_step', 'stale'),
        ), start=1):
            with self.subTest(mode='queued', stage=stage, trigger=trigger):
                tag = f'q-{stage}-{trigger}'
                blocker = self.store.create({
                    'capability': 'dev.release.install', 'class': 'M', 'args': {}, 'state': 'running',
                    'epoch': self.store.state()['epoch'], 'plan': {'locks': ['release:dev']}, 'steps': [],
                    'initiator': {'kind': 'owner-cli', 'peer': 'owner'}, 'source': {'kind': 'owner-cli'},
                })
                card_a, merge_a, card_b, queue_succ = prepare_pair(tag, 1020 + idx * 2, 1021 + idx * 2)
                queued_a = self.ship_install(card_a['id'], merge_a, client_ref='a281-q-a-' + tag)
                self.assertEqual(queued_a['run'], 'waiting')
                orig_op_id = queued_a['op']['id']
                self.store.update(blocker['id'], lambda o: o.update(state='succeeded', verdict='blocker done'))

                orig_binding = self.admin.effect_binding
                orig_update = self.store.update
                orig_start_waiting = self.admin.start_waiting
                state = {'fired': False, 'succ_id': None, 'sw_calls': 0}

                def trigger_q(_card_a=card_a['id'], _trigger=trigger, _queue=queue_succ,
                              _state=state, _orig_id=orig_op_id):
                    _, _state['succ_id'] = _queue(_orig_id)
                    if _trigger == 'withdraw':
                        close_card(_card_a)
                    else:
                        self.now += decisions.SHIP_TAP_SECONDS - 500

                def intercept_q_binding(op, cap, *, replan=False, locked=False,
                                        _orig=orig_binding, _stage=stage, _state=state,
                                        _card_a=card_a['id'], _fire=trigger_q):
                    if (not _state['fired'] and _stage == 'second_replan' and replan and not locked
                            and (op.get('ship_card') or {}).get('id') == _card_a
                            and op.get('reserved') is True and not op.get('steps')):
                        _state['fired'] = True
                        _fire()
                    return _orig(op, cap, replan=replan, locked=locked)

                def intercept_q_update(op_id, mutate, _orig=orig_update, _stage=stage, _state=state,
                                       _orig_id=orig_op_id, _fire=trigger_q):
                    if (not _state['fired'] and _stage == 'locked_step' and op_id == _orig_id
                            and getattr(mutate, '__name__', '') == 'record'):
                        _state['fired'] = True
                        _fire()
                    return _orig(op_id, mutate)

                def spy_q_start_waiting(_orig=orig_start_waiting, _state=state):
                    _state['sw_calls'] += 1
                    return _orig()

                launches_before = len(self.launches())
                with patch.object(self.admin, 'effect_binding', side_effect=intercept_q_binding), \
                        patch.object(self.store, 'update', side_effect=intercept_q_update), \
                        patch.object(self.admin, 'start_waiting', side_effect=spy_q_start_waiting):
                    started = self.admin.start_waiting()
                self.assertTrue(state['fired'])
                self.assertEqual(state['sw_calls'], 1)
                self.assertEqual(len(started), 1)
                self.assertEqual((started[0]['op']['id'], started[0]['run']), (state['succ_id'], 'detached'))
                orig_op = self.store.read(orig_op_id)
                self.assertEqual(orig_op['state'], 'interrupted')
                self.assertFalse(orig_op.get('reserved'))
                self.assertEqual(orig_op['steps'], [])
                row_a = self.requests.get(card_a['id'])
                self.assertEqual(row_a['confirm_operation'], orig_op_id)
                self.assertEqual(row_a['confirm_commit']['sha'], merge_a)
                retry_a = self.ship_install(card_a['id'], merge_a, client_ref='a281-q-retry-a-' + tag)
                self.assertEqual((retry_a['duplicate'], retry_a['op']['id'], retry_a['op']['state']),
                                 (True, orig_op_id, 'interrupted'))
                succ_op = self.store.read(state['succ_id'])
                self.assertEqual(succ_op['state'], 'running')
                self.assertTrue(succ_op.get('reserved'))
                self.assertNotIn('waiting_on', succ_op)
                self.assertEqual(len(succ_op['steps']), 1)
                new_launches = self.launches()[launches_before:]
                self.assertEqual(len(new_launches), 1)
                self.assertIn('--unit=' + succ_op['steps'][0]['unit'].removesuffix('.service'), new_launches[0])
                self.store.update(succ_op['id'], lambda o: o.update(state='succeeded', verdict='cleanup ' + tag))

        # 3. Chained no-step refusals (A -> B -> C) with a trailing waiter D: single iterative start_waiting()
        #    call (zero recursion), C starts once, D stays waiting without duplicate starts or thrash.
        blocker = self.store.create({
            'capability': 'dev.release.install', 'class': 'M', 'args': {}, 'state': 'running',
            'epoch': self.store.state()['epoch'], 'plan': {'locks': ['release:dev']}, 'steps': [],
            'initiator': {'kind': 'owner-cli', 'peer': 'owner'}, 'source': {'kind': 'owner-cli'},
        })
        self.main_sha = self.base_sha
        cand1 = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'chain1\n'}, branch='orca/a281-c1')
        card1 = self.ship_approve(cand1, client_ref='a281-c1')
        m1 = self.merge_pr(cand1, base_sha=self.base_sha, pr_number=1050)
        chain_prs = {m1: make_pr(cand1, m1, 1050)}
        self.pr = lambda sha: copy.deepcopy(chain_prs[sha])
        q1 = self.ship_install(card1['id'], m1, client_ref='a281-c1-run')
        self.assertEqual(q1['run'], 'waiting')
        op1_id = q1['op']['id']
        self.now += 100
        cand2 = self.make_candidate({'VERSION': '5.0.4\n', 'README.md': 'chain2\n'}, branch='orca/a281-c2', base=m1)
        card2 = self.ship_approve(cand2, client_ref='a281-c2')
        self.main_sha = m1
        self.store.update(blocker['id'], lambda o: o.update(state='succeeded', verdict='chain blocker done'))

        orig_binding = self.admin.effect_binding
        orig_sw = self.admin.start_waiting
        chain = {'op2_id': None, 'op3_id': None, 'op4_id': None, 'sw_calls': 0, 'step1': False, 'step2': False}

        def chain_binding(op, cap, *, replan=False, locked=False):
            ship_id = (op.get('ship_card') or {}).get('id')
            if not chain['step1'] and replan and not locked and ship_id == card1['id'] and op.get('reserved') and not op.get('steps'):
                chain['step1'] = True
                m2 = self.merge_pr(cand2, base_sha=m1, pr_number=1051)
                chain_prs[m2] = make_pr(cand2, m2, 1051)
                q2 = self.ship_install(card2['id'], m2, client_ref='a281-c2-run')
                self.assertEqual(q2['run'], 'waiting')
                chain['op2_id'] = q2['op']['id']
                close_card(card1['id'])
            elif not chain['step2'] and replan and not locked and ship_id == card2['id'] and op.get('reserved') and not op.get('steps'):
                chain['step2'] = True
                m2_cur = self.main_sha
                cand3 = self.make_candidate({'VERSION': '5.0.5\n', 'README.md': 'chain3\n'}, branch='orca/a281-c3', base=m2_cur)
                card3 = self.ship_approve(cand3, client_ref='a281-c3')
                m3 = self.merge_pr(cand3, base_sha=m2_cur, pr_number=1052)
                chain_prs[m3] = make_pr(cand3, m3, 1052)
                q3 = self.ship_install(card3['id'], m3, client_ref='a281-c3-run')
                self.assertEqual(q3['run'], 'waiting')
                chain['op3_id'] = q3['op']['id']
                # Queue a newer trailing waiter D on the same lock release:dev.
                q4 = self.admin.request({'v': 3, 'capability': 'dev.release.install', 'args': {'sha': m3},
                                         'client_ref': 'a281-c4-run'}, {'kind': 'owner', 'peer': 'owner', 'session': '1'})
                self.assertEqual(q4['run'], 'waiting')
                chain['op4_id'] = q4['op']['id']
                close_card(card2['id'])
            return orig_binding(op, cap, replan=replan, locked=locked)

        def spy_chain_sw():
            chain['sw_calls'] += 1
            return orig_sw()

        launches_before = len(self.launches())
        with patch.object(self.admin, 'effect_binding', side_effect=chain_binding), \
                patch.object(self.admin, 'start_waiting', side_effect=spy_chain_sw):
            started = self.admin.start_waiting()
        self.assertEqual(chain['sw_calls'], 1)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0]['op']['id'], chain['op3_id'])
        for failed_id in (op1_id, chain['op2_id']):
            op_f = self.store.read(failed_id)
            self.assertEqual((op_f['state'], bool(op_f.get('reserved')), op_f['steps']), ('interrupted', False, []))
        op3 = self.store.read(chain['op3_id'])
        op4 = self.store.read(chain['op4_id'])
        self.assertEqual((op3['state'], bool(op3.get('reserved')), len(op3['steps'])), ('running', True, 1))
        self.assertEqual((op4['state'], bool(op4.get('reserved')), bool(op4.get('waiting_on')), op4['steps']),
                         ('planned', False, True, []))
        self.assertEqual(len(self.launches()) - launches_before, 1)
        self.store.update(op3['id'], lambda o: o.update(state='succeeded', verdict='cleanup c3'))
        self.store.update(op4['id'], lambda o: o.update(state='interrupted', verdict='cleanup c4'))

        # 4. Safety: uncertain error (Unavailable) or post-book Refusal NEVER unreserves or wakes a queued successor.
        for kind in ('uncertain_unavailable', 'post_book_refusal'):
            with self.subTest(safety=kind):
                card_a, merge_a, _, queue_succ = prepare_pair('safe-' + kind, 1060 if kind == 'uncertain_unavailable' else 1062,
                                                              1061 if kind == 'uncertain_unavailable' else 1063)
                orig_binding = self.admin.effect_binding
                orig_argv = adm.launch_argv
                state = {'fired': False, 'succ_id': None}

                def safe_binding(op, cap, *, replan=False, locked=False, _orig=orig_binding,
                                 _state=state, _kind=kind, _card_a=card_a['id'], _queue=queue_succ):
                    if (not _state['fired'] and _kind == 'uncertain_unavailable' and replan and not locked
                            and (op.get('ship_card') or {}).get('id') == _card_a
                            and op.get('reserved') is True and not op.get('steps')):
                        _state['fired'] = True
                        _, _state['succ_id'] = _queue(op['id'])
                        raise q.Unavailable('transient native uncertainty')
                    return _orig(op, cap, replan=replan, locked=locked)

                def safe_argv(op_id, n, cap, *args, _orig=orig_argv, _state=state, _kind=kind,
                              _queue=queue_succ, **kwargs):
                    if _kind == 'post_book_refusal' and not _state['fired']:
                        _state['fired'] = True
                        _, _state['succ_id'] = _queue(op_id)
                        raise adm.Refusal('profile', 'post-book refusal')
                    return _orig(op_id, n, cap, *args, **kwargs)

                launches_before = len(self.launches())
                try:
                    with patch.object(self.admin, 'effect_binding', side_effect=safe_binding), \
                            patch.object(adm, 'launch_argv', side_effect=safe_argv), \
                            self.assertRaises(adm.Refusal) as caught:
                        self.ship_install(card_a['id'], merge_a, client_ref='a281-safe-' + kind)
                    self.assertTrue(state['fired'])
                    if kind == 'uncertain_unavailable':
                        self.assertIn('transient native uncertainty', str(caught.exception))
                    else:
                        self.assertIn('post-book refusal', str(caught.exception))
                    self.assertEqual(len(self.launches()), launches_before)
                    orig_op = self.store.read(self.requests.get(card_a['id'])['confirm_operation'])
                    succ_op = self.store.read(state['succ_id'])
                    self.assertTrue(orig_op.get('reserved'))
                    self.assertEqual(orig_op['state'], 'planned' if kind == 'uncertain_unavailable' else 'starting')
                    if kind == 'post_book_refusal':
                        self.assertEqual(len(orig_op['steps']), 1)
                    self.assertEqual(succ_op['state'], 'planned')
                    self.assertEqual(succ_op['waiting_on'], [orig_op['id']])
                    self.assertEqual(succ_op['steps'], [])
                    # Even a subsequent scheduler tick sees orig_op still holding release:dev and starts nothing.
                    self.assertEqual(self.admin.start_waiting(), [])
                    self.assertEqual(len(self.launches()), launches_before)
                finally:
                    row_a = self.requests.get(card_a['id'])
                    if row_a.get('confirm_operation'):
                        self.store.update(row_a['confirm_operation'],
                                          lambda o: o.update(state='failed', verdict='cleanup safe ' + kind))
                    if state['succ_id']:
                        self.store.update(state['succ_id'],
                                          lambda o: o.update(state='interrupted', verdict='cleanup succ ' + kind))

    def test_old_epoch_unspent_delivered_ship_approval_retires_and_enqueues_telegram_refresh_via_owner_cards(self):
        # a28.4: After Stop/resume advances the epoch, owner.cards retires an unspent delivered (or unknown-final)
        # ship approval from the old epoch even when notice delivery was final and the previous Telegram edit
        # succeeded, enqueues a Telegram refresh, preserves untouched tap proof, and preserves already-spent
        # ship approvals and ordinary cards.
        cand1 = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'a28.4 unspent\n'}, branch='orca/a284-1')
        unspent_del = self.ship_approve(cand1, client_ref='a284-unspent-del')
        self.assertEqual(unspent_del['state'], 'delivered')
        # Mark notice delivery final AND previous Telegram edit succeeded.
        self.requests.update(unspent_del['id'], lambda r: r['delivery'].update(final=True))
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': unspent_del['id'], 'state': 'delivered',
                       'view': q.card_view(self.requests.get(unspent_del['id']), now=self.now)})
        before_del = self.requests.get(unspent_del['id'])
        self.assertEqual((before_del['card'].get('edited_state'), before_del['card'].get('edit_status')),
                         ('delivered', 'edited'))
        self.assertIs(before_del['delivery'].get('final'), True)

        # Also cover an unspent ship approval whose notice delivery ended unknown+final with prior edit succeeded.
        cand2 = self.make_candidate({'VERSION': '5.0.4\n', 'README.md': 'a28.4 unknown\n'}, branch='orca/a284-2')
        unk_card_id = self.ship_propose(cand2, client_ref='a284-unspent-unk')['card']
        self.tap(self.shown(unk_card_id), option=0)
        self.requests.update(unk_card_id, lambda r: (
            r.update(state='unknown'),
            r['delivery'].update(attempted_at=self.now, final=True, detail='notice gave up'),
        ))
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': unk_card_id, 'state': 'unknown',
                       'view': q.card_view(self.requests.get(unk_card_id), now=self.now)})
        before_unk = self.requests.get(unk_card_id)

        # Spent delivered ship approval from the same old epoch must remain untouched with spent readback preserved.
        cand3 = self.make_candidate({'VERSION': '5.0.5\n', 'README.md': 'a28.4 spent\n'}, branch='orca/a284-3')
        spent_del = self.ship_approve(cand3, client_ref='a284-spent-del')
        merge_spent = self.merge_pr(cand3, pr_number=1070)
        spent_reply = self.ship_install(spent_del['id'], merge_spent, client_ref='a284-spent-run')
        spent_op_id = spent_reply['op']['id']
        self.store.update(spent_op_id, lambda o: o.update(state='succeeded', verdict='installed'))
        self.requests.update(spent_del['id'], lambda r: r['delivery'].update(final=True))
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': spent_del['id'], 'state': 'delivered',
                       'view': q.card_view(self.requests.get(spent_del['id']), now=self.now)})

        # Declined ship card and ordinary delivered confirm card from old epoch keep existing behavior.
        self.main_sha = self.base_sha
        cand4 = self.make_candidate({'VERSION': '5.0.6\n', 'README.md': 'a28.4 declined\n'}, branch='orca/a284-4')
        declined_ship = self.ship_approve(cand4, option=1, client_ref='a284-declined')
        self.requests.update(declined_ship['id'], lambda r: r['delivery'].update(final=True))
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': declined_ship['id'], 'state': 'delivered',
                       'view': q.card_view(self.requests.get(declined_ship['id']), now=self.now)})
        ordinary = self.deliver(self.approved('dev.reboot', client_ref='a284-ordinary')['id'])
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': ordinary['id'], 'state': 'delivered'})

        # Stop + resume advances the administration epoch.
        old_epoch = self.store.state()['epoch']
        self.admin.stop('fixture', 'stop before epoch refresh')
        self.admin.resume('fixture', 'resume into new epoch')
        self.assertGreater(self.store.state()['epoch'], old_epoch)

        cards_reply = self.as_relay({'v': 1, 'op': 'owner.cards'})
        by_id = {r['id']: r for r in cards_reply['requests']}

        # 1. Unspent delivered ship approval retired, edited_state cleared, enqueued for Telegram refresh.
        after_del = self.requests.get(unspent_del['id'])
        self.assertEqual((after_del['state'], after_del['delivery'].get('invalidated'), after_del['delivery'].get('final')),
                         ('superseded', 'superseded', True))
        self.assertNotIn('edited_state', after_del['card'])
        self.assertIn(unspent_del['id'], by_id)
        self.assertIs(by_id[unspent_del['id']]['delivery_due'], False)
        self.assertEqual(q.confirm_label(after_del), 'Superseded; nothing ran')
        rendered_del = relay.Relay._owner_text(after_del)
        self.assertIn('Superseded; nothing ran', rendered_del)
        self.assertNotIn('ready for release gate and merge', rendered_del)
        for field in ('decision', 'decision_seal', 'decision_receipt', 'answer', 'answer_option',
                      'answer_source', 'answered_at'):
            self.assertEqual(after_del[field], before_del[field])
        self.assertEqual(after_del['delivery']['receipt'], before_del['delivery']['receipt'])
        # Once relay edits the card, subsequent owner.cards does not re-emit it.
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': unspent_del['id'], 'state': 'superseded',
                       'view': q.card_view(self.requests.get(unspent_del['id']), now=self.now)})
        cards_after_edit = self.as_relay({'v': 1, 'op': 'owner.cards'})
        self.assertNotIn(unspent_del['id'], [r['id'] for r in cards_after_edit['requests']])
        # Post-merge install on the retired card still refuses.
        merge1 = self.merge_pr(cand1, pr_number=1071)
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.ship_install(unspent_del['id'], merge1, client_ref='a284-try-retired')

        # 2. Unspent unknown+final ship approval retired to unknown+invalidated=superseded and enqueued for edit.
        after_unk = self.requests.get(unk_card_id)
        self.assertEqual((after_unk['state'], after_unk['delivery'].get('invalidated'), after_unk['delivery'].get('final')),
                         ('unknown', 'superseded', True))
        self.assertNotIn('edited_state', after_unk['card'])
        self.assertIn(unk_card_id, by_id)
        self.assertIs(by_id[unk_card_id]['delivery_due'], False)
        self.assertEqual(q.confirm_label(after_unk), 'Superseded; nothing ran')
        for field in ('decision', 'decision_seal', 'decision_receipt', 'answer', 'answer_option',
                      'answer_source', 'answered_at'):
            self.assertEqual(after_unk[field], before_unk[field])
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': unk_card_id, 'state': 'unknown',
                       'view': q.card_view(self.requests.get(unk_card_id), now=self.now)})
        self.as_relay({'v': 1, 'op': 'owner.cards'})
        self.assertEqual(self.requests.get(unk_card_id)['card'].get('edited_state'), 'unknown')

        # 3. Spent delivered ship approval untouched, not re-enqueued, and spent readback preserved across epochs.
        after_spent = self.requests.get(spent_del['id'])
        self.assertEqual(after_spent['state'], 'delivered')
        self.assertNotIn('invalidated', after_spent['delivery'])
        self.assertEqual(after_spent['confirm_operation'], spent_op_id)
        self.assertEqual(after_spent['card'].get('edited_state'), 'delivered')
        self.assertNotIn(spent_del['id'], by_id)
        self.assertEqual(q.confirm_label(after_spent), 'Approved; admitted as ' + spent_op_id)
        rb = self.ship_install(spent_del['id'], merge_spent, client_ref='a284-spent-readback')
        self.assertEqual((rb['duplicate'], rb['op']['id'], rb['op']['state']), (True, spent_op_id, 'succeeded'))

        # 4. Declined ship card and ordinary delivered confirm card untouched.
        for preserved_id in (declined_ship['id'], ordinary['id']):
            preserved = self.requests.get(preserved_id)
            self.assertEqual(preserved['state'], 'delivered')
            self.assertNotIn('invalidated', preserved['delivery'])
            self.assertNotIn(preserved_id, by_id)

    def test_unknown_delivery_confirm_label_distinguishes_closed_vs_superseded_and_preserves_ordinary_cards(self):
        # a28.5: When delivery is unknown (`state='unknown'`, `attempted_at` set), confirm_label and Telegram
        # rendering distinguish delivery.invalidated=='closed' (Withdrawn) from 'superseded' (Superseded),
        # verified through native owner.close and epoch supersession while preserving ordinary-card semantics.
        def native_close(card_id):
            base = self.sender('director')
            return self.send({'v': 1, 'op': 'owner.close', 'id': card_id,
                              'sender': {'handle': base['handle'], 'pane': 'tab:leaf'}})['request']

        # 1. Ship card with unknown delivery (attempted_at set) withdrawn via native owner.close.
        cand_c = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'a28.5 close\n'}, branch='orca/a285-close')
        close_id = self.ship_propose(cand_c, client_ref='a285-close')['card']
        self.tap(self.shown(close_id), option=0)
        self.requests.update(close_id, lambda r: (
            r.update(state='unknown'),
            r['delivery'].update(attempted_at=self.now, detail='mail delivery unproved'),
        ))
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': close_id, 'state': 'unknown',
                       'view': q.card_view(self.requests.get(close_id), now=self.now)})
        self.assertEqual(q.confirm_label(self.requests.get(close_id)), 'Approved; ready for release gate and merge')

        closed_row = native_close(close_id)
        self.assertEqual((closed_row['state'], closed_row['delivery'].get('invalidated'), closed_row['delivery'].get('final')),
                         ('unknown', 'closed', True))
        self.assertNotIn('edited_state', closed_row['card'])
        self.assertEqual(q.confirm_label(closed_row), 'Withdrawn by the asking agent; nothing ran')
        rendered_closed = relay.Relay._owner_text(closed_row)
        self.assertIn('Withdrawn by the asking agent; nothing ran', rendered_closed)
        self.assertNotIn('Superseded; nothing ran', rendered_closed)
        self.assertNotIn('ready for release gate and merge', rendered_closed)
        cards_after_close = self.as_relay({'v': 1, 'op': 'owner.cards'})
        self.assertIn(close_id, [r['id'] for r in cards_after_close['requests']])

        # 2. Ship card with unknown delivery superseded via Stop/resume -> owner.cards renders Superseded.
        cand_s = self.make_candidate({'VERSION': '5.0.4\n', 'README.md': 'a28.5 sup\n'}, branch='orca/a285-sup')
        sup_id = self.ship_propose(cand_s, client_ref='a285-sup')['card']
        self.tap(self.shown(sup_id), option=0)
        self.requests.update(sup_id, lambda r: (
            r.update(state='unknown'),
            r['delivery'].update(attempted_at=self.now, detail='mail delivery unproved'),
        ))
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': sup_id, 'state': 'unknown',
                       'view': q.card_view(self.requests.get(sup_id), now=self.now)})
        self.admin.stop('fixture', 'stop for a28.5')
        self.admin.resume('fixture', 'resume for a28.5')
        cards_after_sup = self.as_relay({'v': 1, 'op': 'owner.cards'})
        sup_row = self.requests.get(sup_id)
        self.assertEqual((sup_row['state'], sup_row['delivery'].get('invalidated')), ('unknown', 'superseded'))
        self.assertIn(sup_id, [r['id'] for r in cards_after_sup['requests']])
        self.assertEqual(q.confirm_label(sup_row), 'Superseded; nothing ran')
        rendered_sup = relay.Relay._owner_text(sup_row)
        self.assertIn('Superseded; nothing ran', rendered_sup)
        self.assertNotIn('Withdrawn by the asking agent; nothing ran', rendered_sup)

        # 3. Ordinary-card semantics preserved across unknown/closed/superseded/admitted/plain questions.
        ord_row = self.approved('dev.reboot', client_ref='a285-ord')
        self.requests.update(ord_row['id'], lambda r: (
            r.update(state='unknown'),
            r['delivery'].update(attempted_at=self.now),
        ))
        ord_unknown = self.requests.get(ord_row['id'])
        self.assertEqual(q.confirm_label(ord_unknown), 'Approved; starting')
        ord_closed = native_close(ord_row['id'])
        self.assertEqual((ord_closed['state'], ord_closed['delivery'].get('invalidated')), ('unknown', 'closed'))
        self.assertEqual(q.confirm_label(ord_closed), 'Withdrawn by the asking agent; nothing ran')
        ord_sup = copy.deepcopy(ord_unknown)
        ord_sup['delivery']['invalidated'] = 'superseded'
        self.assertEqual(q.confirm_label(ord_sup), 'Superseded; nothing ran')
        ord_admitted = copy.deepcopy(ord_closed)
        ord_admitted['confirm_operation'] = 'op-1234567890ab'
        self.assertEqual(q.confirm_label(ord_admitted), 'Approved; admitted as op-1234567890ab')
        self.assertEqual(q.confirm_label({'state': 'closed', 'answer': None}),
                         'Withdrawn by the asking agent; nothing ran')
        plain_q = self.requests.create(
            thread={'project': 'os', 'task': 'Director', 'route': 'standalone'},
            source={'kind': 'orca', 'observed': self.native.terminals['term_director']},
            reference='a285-plain-q', question='Should we keep ordinary question rendering unchanged?',
            options=['Yes', 'No'], revision='1', epoch=self.store.state()['epoch'])
        plain_q = self.shown(plain_q['id'])
        self.tap(plain_q, option=0)
        self.requests.update(plain_q['id'], lambda r: (
            r.update(state='unknown'),
            r['delivery'].update(attempted_at=self.now),
        ))
        self.assertTrue(relay.Relay._owner_text(self.requests.get(plain_q['id'])).startswith(
            '✅ <b>Resolved:</b> Yes · delivery unknown'))

    def test_native_cancel_of_reserved_pre_booking_ship_releases_reservation_and_wakes_successor_once(self):
        # a32.1: Native cancel interrupting a reserved pre-booking ship releases the no-step reservation
        # atomically under Store.lock and wakes queued successors outside Store.lock exactly once, even when
        # the original creator regains control after cancellation during final replan, while preserving
        # booked/running/unknown policy and no double booking.
        owner_who = {'kind': 'owner', 'peer': 'owner', 'session': '1'}

        def make_pr(head_sha, merge_sha, pr_number):
            return {'number': pr_number, 'head_sha': head_sha, 'merge_commit_sha': merge_sha,
                    'base_ref': 'main', 'merged_at': _iso_utc(self.now + 60)}

        def prepare_pair(tag, pr_a, pr_b):
            self.main_sha = self.base_sha
            cand_a = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'a321-a ' + tag + '\n'},
                                         branch='orca/a321-a-' + tag)
            card_a = self.ship_approve(cand_a, client_ref='a321-card-a-' + tag)
            merge_a = self.merge_pr(cand_a, base_sha=self.base_sha, pr_number=pr_a)
            prs = {merge_a: make_pr(cand_a, merge_a, pr_a)}
            self.now += 100
            cand_b = self.make_candidate({'VERSION': '5.0.4\n', 'README.md': 'a321-b ' + tag + '\n'},
                                         branch='orca/a321-b-' + tag, base=merge_a)
            card_b = self.ship_approve(cand_b, client_ref='a321-card-b-' + tag)
            self.main_sha = merge_a
            self.pr = lambda sha, _prs=prs: copy.deepcopy(_prs[sha])

            def queue_successor(orig_op_id):
                merge_b = self.merge_pr(cand_b, base_sha=merge_a, pr_number=pr_b)
                prs[merge_b] = make_pr(cand_b, merge_b, pr_b)
                self.pr = lambda sha, _prs=prs: copy.deepcopy(_prs[sha])
                succ = self.ship_install(card_b['id'], merge_b, client_ref='a321-run-b-' + tag)
                self.assertEqual(succ['run'], 'waiting')
                self.assertEqual(succ['waiting_on'], [orig_op_id])
                return merge_b, succ['op']['id']

            return card_a, merge_a, card_b, queue_successor

        # 1. Immediate holder cancelled during final replan: both normal continuation into locked record()
        #    and replan raising Refusal after operation is already terminal wake successor exactly once.
        for idx, (mode, also_withdraw) in enumerate((
                ('replan_hits_record', False),
                ('replan_also_refuses', True),
        ), start=1):
            with self.subTest(immediate=mode):
                tag = 'imm-' + mode
                card_a, merge_a, _, queue_succ = prepare_pair(tag, 1100 + idx * 2, 1101 + idx * 2)
                orig_binding = self.admin.effect_binding
                orig_sw = self.admin.start_waiting
                state = {'fired': False, 'succ_id': None, 'sw_calls': 0, 'lock_free': [], 'cancelled': None}

                def spy_sw(_orig=orig_sw, _state=state):
                    _state['sw_calls'] += 1
                    with self.store.lock(_blocking=False):
                        _state['lock_free'].append(True)
                    return _orig()

                def intercept_binding(op, cap, *, replan=False, locked=False, _orig=orig_binding,
                                      _state=state, _card_a=card_a['id'], _queue=queue_succ,
                                      _withdraw=also_withdraw):
                    hit = (not _state['fired'] and replan and not locked
                           and (op.get('ship_card') or {}).get('id') == _card_a
                           and op.get('reserved') is True and not op.get('steps'))
                    if hit and _withdraw:
                        _state['fired'] = True
                        _, _state['succ_id'] = _queue(op['id'])
                        self.send({'v': 1, 'op': 'owner.close', 'id': _card_a,
                                   'sender': {'handle': self.sender('director')['handle'], 'pane': 'tab:leaf'}})
                        # Cancel via native admin.op.cancel route while A holds no-step reservation.
                        _state['cancelled'] = self.admin.request(
                            {'v': 3, 'capability': 'admin.op.cancel', 'args': {'op': op['id']}}, owner_who)['op']
                    result = _orig(op, cap, replan=replan, locked=locked)
                    if hit and not _withdraw:
                        _state['fired'] = True
                        _, _state['succ_id'] = _queue(op['id'])
                        # Cancel right after final replan succeeds, before launch_step's locked record().
                        _state['cancelled'] = self.admin.request(
                            {'v': 3, 'capability': 'admin.op.cancel', 'args': {'op': op['id']}}, owner_who)['op']
                    return result

                launches_before = len(self.launches())
                try:
                    with patch.object(self.admin, 'effect_binding', side_effect=intercept_binding), \
                            patch.object(self.admin, 'start_waiting', side_effect=spy_sw), \
                            self.assertRaises(adm.Refusal) as caught:
                        self.ship_install(card_a['id'], merge_a, client_ref='a321-run-a-' + tag)
                    self.assertTrue(state['fired'])
                    self.assertEqual(caught.exception.code, 'card_changed' if also_withdraw else 'state')
                    self.assertEqual(state['sw_calls'], 1)
                    self.assertEqual(state['lock_free'], [True])
                    self.assertEqual(state['cancelled']['state'], 'interrupted')

                    orig_id = self.requests.get(card_a['id'])['confirm_operation']
                    orig_op = self.store.read(orig_id)
                    self.assertEqual((orig_op['state'], orig_op['verdict'], bool(orig_op.get('reserved')), orig_op['steps']),
                                     ('interrupted', 'cancelled before it started', False, []))
                    # Second cancel on already-terminal operation does not re-trigger start_waiting().
                    with patch.object(self.admin, 'start_waiting', side_effect=spy_sw):
                        again = self.admin.cancel(orig_id, owner_who)
                    self.assertEqual(again['state'], 'interrupted')
                    self.assertEqual(state['sw_calls'], 1)
                    # Exact spent readback on card_a stays intact.
                    retry_a = self.ship_install(card_a['id'], merge_a, client_ref='a321-retry-a-' + tag)
                    self.assertEqual((retry_a['duplicate'], retry_a['op']['id'], retry_a['op']['state']),
                                     (True, orig_id, 'interrupted'))
                    # Successor launched exactly once, with no double booking.
                    succ_op = self.store.read(state['succ_id'])
                    self.assertEqual((succ_op['state'], bool(succ_op.get('reserved')), len(succ_op['steps'])),
                                     ('running', True, 1))
                    self.assertNotIn('waiting_on', succ_op)
                    new_launches = self.launches()[launches_before:]
                    self.assertEqual(len(new_launches), 1)
                    self.assertIn('--unit=' + succ_op['steps'][0]['unit'].removesuffix('.service'), new_launches[0])
                finally:
                    if state['succ_id']:
                        self.store.update(state['succ_id'], lambda o: o.update(state='succeeded', verdict='cleanup ' + tag))

        # 2. Queued holder woken by start_waiting() and cancelled during final replan: wakes next queued
        #    successor exactly once while leaving trailing waiter blocked on the launched successor.
        blocker = self.store.create({
            'capability': 'dev.release.install', 'class': 'M', 'args': {}, 'state': 'running',
            'epoch': self.store.state()['epoch'], 'plan': {'locks': ['release:dev']}, 'steps': [],
            'initiator': {'kind': 'owner-cli', 'peer': 'owner'}, 'source': {'kind': 'owner-cli'},
        })
        card_a, merge_a, _, queue_succ = prepare_pair('queued-cancel', 1110, 1111)
        queued_a = self.ship_install(card_a['id'], merge_a, client_ref='a321-q-a')
        self.assertEqual(queued_a['run'], 'waiting')
        orig_op_id = queued_a['op']['id']
        self.store.update(blocker['id'], lambda o: o.update(state='succeeded', verdict='blocker done'))

        orig_binding = self.admin.effect_binding
        qstate = {'fired': False, 'succ_id': None, 'trail_id': None}

        def intercept_q_binding(op, cap, *, replan=False, locked=False):
            if (not qstate['fired'] and replan and not locked
                    and op['id'] == orig_op_id and op.get('reserved') is True and not op.get('steps')):
                qstate['fired'] = True
                merge_b, qstate['succ_id'] = queue_succ(orig_op_id)
                trail = self.admin.request({'v': 3, 'capability': 'dev.release.install', 'args': {'sha': merge_b},
                                            'client_ref': 'a321-q-trail'}, owner_who)
                self.assertEqual(trail['run'], 'waiting')
                qstate['trail_id'] = trail['op']['id']
                self.admin.cancel(orig_op_id, owner_who)
            return orig_binding(op, cap, replan=replan, locked=locked)

        launches_before = len(self.launches())
        with patch.object(self.admin, 'effect_binding', side_effect=intercept_q_binding):
            self.admin.start_waiting()
        self.assertTrue(qstate['fired'])
        orig_op = self.store.read(orig_op_id)
        succ_op = self.store.read(qstate['succ_id'])
        trail_op = self.store.read(qstate['trail_id'])
        self.assertEqual((orig_op['state'], bool(orig_op.get('reserved')), orig_op['steps']), ('interrupted', False, []))
        self.assertEqual((succ_op['state'], bool(succ_op.get('reserved')), len(succ_op['steps'])), ('running', True, 1))
        self.assertEqual((trail_op['state'], bool(trail_op.get('reserved')), trail_op['steps']), ('planned', False, []))
        self.assertEqual(len(self.launches()) - launches_before, 1)
        self.store.update(succ_op['id'], lambda o: o.update(state='succeeded', verdict='cleanup q-succ'))
        self.store.update(trail_op['id'], lambda o: o.update(state='interrupted', verdict='cleanup q-trail'))

        # 3. Booked (starting/running) and unknown operations keep existing cancel policy: never release
        #    reservation or wake queued successors.
        for booked_state in ('starting', 'running', 'unknown'):
            with self.subTest(booked_state=booked_state):
                holder = self.store.create({
                    'capability': 'dev.release.install', 'class': 'M', 'args': {}, 'state': booked_state,
                    'epoch': self.store.state()['epoch'], 'plan': {'locks': ['release:dev']},
                    'reserved': True,
                    'steps': [{'n': 1, 'unit': 'om-govr-111111111111-1.service', 'state': 'running'}],
                    'initiator': {'kind': 'owner-card', 'peer': 'owner'}, 'source': {'kind': 'owner-card'},
                })
                card_w, merge_w, _, _ = prepare_pair('booked-' + booked_state, 1120, 1121)
                waiter = self.ship_install(card_w['id'], merge_w, client_ref='a321-wait-' + booked_state)
                self.assertEqual((waiter['run'], waiter['waiting_on']), ('waiting', [holder['id']]))
                launches_before = len(self.launches())
                with patch.object(self.admin, 'start_waiting', wraps=self.admin.start_waiting) as sw_spy:
                    after = self.admin.cancel(holder['id'], owner_who)
                sw_spy.assert_not_called()
                self.assertEqual(after['state'], 'unknown' if booked_state == 'unknown' else 'cancel-requested')
                self.assertTrue(after.get('reserved'))
                self.assertEqual(len(self.launches()), launches_before)
                waiter_now = self.store.read(waiter['op']['id'])
                self.assertEqual((waiter_now['state'], waiter_now['waiting_on'], waiter_now['steps']),
                                 ('planned', [holder['id']], []))
                self.store.update(holder['id'], lambda o: o.update(state='failed', verdict='cleanup booked'))
                self.store.update(waiter['op']['id'], lambda o: o.update(state='interrupted', verdict='cleanup wait'))

    def test_stale_retire_epoch_sweep_never_retires_newer_epoch_cards_while_current_epoch_retires_old_approvals(self):
        # a32.2: An older retire_epoch sweep must never retire cards from a newer administration epoch;
        # current authoritative epoch sweeps properly retire old unspent approvals while preserving
        # ordinary and spent receipts.
        old_epoch = self.store.state()['epoch']
        cand_old = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'a322 old\n'}, branch='orca/a322-old')
        old_ship = self.ship_approve(cand_old, client_ref='a322-old-ship')
        self.requests.update(old_ship['id'], lambda r: r['delivery'].update(final=True))

        cand_spent = self.make_candidate({'VERSION': '5.0.4\n', 'README.md': 'a322 spent\n'}, branch='orca/a322-spent')
        old_spent = self.ship_approve(cand_spent, client_ref='a322-old-spent')
        merge_spent = self.merge_pr(cand_spent, pr_number=1130)
        spent_op_id = self.ship_install(old_spent['id'], merge_spent, client_ref='a322-old-spent-run')['op']['id']
        self.store.update(spent_op_id, lambda o: o.update(state='succeeded', verdict='done'))

        old_ord = self.shown(self.propose('dev.reboot', {}, reason='Reboot test.', client_ref='a322-old-ord')['card'])

        # Stop + Resume advances epoch (old_epoch -> old_epoch+1 -> old_epoch+2).
        self.admin.stop('fixture', 'a32.2 stop')
        stopped_epoch = self.store.state()['epoch']
        self.admin.resume('fixture', 'a32.2 resume')
        new_epoch = self.store.state()['epoch']
        self.assertGreater(new_epoch, stopped_epoch)
        self.assertGreater(stopped_epoch, old_epoch)

        self.main_sha = self.base_sha
        cand_new = self.make_candidate({'VERSION': '5.0.5\n', 'README.md': 'a322 new\n'}, branch='orca/a322-new')
        new_ship = self.ship_approve(cand_new, client_ref='a322-new-ship')
        new_ord = self.shown(self.propose('dev.reboot', {}, reason='Reboot new.', client_ref='a322-new-ord')['card'])
        self.assertEqual((new_ship['epoch'], new_ord['epoch']), (new_epoch, new_epoch))

        # Stale sweeps captured before stop or during stop must never retire newer-epoch cards.
        self.requests.retire_epoch(old_epoch)
        self.requests.retire_epoch(stopped_epoch)
        for fresh_id, expected_state in ((new_ship['id'], 'delivered'), (new_ord['id'], 'open')):
            fresh = self.requests.get(fresh_id)
            self.assertEqual(fresh['state'], expected_state)
            self.assertNotIn('invalidated', fresh['delivery'])
        self.assertEqual(self.requests.get(old_spent['id'])['confirm_operation'], spent_op_id)

        # Current-epoch owner.cards sweep properly retires old unspent ship approval and old ordinary card,
        # while preserving new-epoch cards and old spent receipt.
        cards = self.as_relay({'v': 1, 'op': 'owner.cards'})['requests']
        card_ids = {r['id'] for r in cards}
        old_ship_after = self.requests.get(old_ship['id'])
        self.assertEqual((old_ship_after['state'], old_ship_after['delivery'].get('invalidated')),
                         ('superseded', 'superseded'))
        self.assertIn(old_ship['id'], card_ids)
        self.assertEqual(self.requests.get(old_ord['id'])['state'], 'superseded')
        self.assertEqual((self.requests.get(new_ship['id'])['state'], self.requests.get(new_ord['id'])['state']),
                         ('delivered', 'open'))
        self.assertNotIn('invalidated', self.requests.get(new_ship['id'])['delivery'])
        # Spent receipt from old epoch and active approval from new epoch both still work.
        rb = self.ship_install(old_spent['id'], merge_spent, client_ref='a322-old-spent-rb')
        self.assertEqual((rb['duplicate'], rb['op']['id']), (True, spent_op_id))
        merge_new = self.merge_pr(cand_new, pr_number=1131)
        new_run = self.ship_install(new_ship['id'], merge_new, client_ref='a322-new-ship-run')
        self.assertEqual(new_run['run'], 'detached')
        self.store.update(new_run['op']['id'], lambda o: o.update(state='succeeded', verdict='cleanup new'))

    def test_ship_card_view_tracks_disposition_and_spent_op_and_rejects_stale_or_viewless_acks(self):
        # a32.3: card_view/edited_view capture ship disposition and spent op identity even when state stays
        # unknown/delivered; in-flight old or view-less acks cannot suppress withdrawal/supersession/spend;
        # ordinary cards keep view-less API compatibility.
        def native_close(card_id):
            return self.send({'v': 1, 'op': 'owner.close', 'id': card_id,
                              'sender': {'handle': self.sender('director')['handle'], 'pane': 'tab:leaf'}})['request']

        # 1. Unknown-delivery ship card withdrawn: state stays 'unknown', view moves ['approved', None] -> ['closed', None].
        cand1 = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'a323-1\n'}, branch='orca/a323-1')
        c1_id = self.ship_propose(cand1, client_ref='a323-c1')['card']
        self.assertIsNone(q.card_view(self.requests.get(c1_id), now=self.now))
        self.tap(self.shown(c1_id), option=0)
        self.requests.update(c1_id, lambda r: (r.update(state='unknown'), r['delivery'].update(attempted_at=self.now)))
        self.assertEqual(q.card_view(self.requests.get(c1_id), now=self.now), ['approved', None])
        # View-less ack is ignored on ship card.
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': c1_id, 'state': 'unknown'})
        self.assertNotIn('edited_state', self.requests.get(c1_id)['card'])
        # Exact ack advances receipt.
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': c1_id, 'state': 'unknown', 'view': ['approved', None]})
        self.assertEqual((self.requests.get(c1_id)['card'].get('edited_state'),
                          self.requests.get(c1_id)['card'].get('edited_view')), ('unknown', ['approved', None]))
        # Withdraw while state remains 'unknown'.
        native_close(c1_id)
        self.assertEqual(q.card_view(self.requests.get(c1_id), now=self.now), ['closed', None])
        # Stale in-flight ['approved', None] ack and view-less ack MUST NOT suppress the withdrawal refresh.
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': c1_id, 'state': 'unknown', 'view': ['approved', None]})
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': c1_id, 'state': 'unknown'})
        self.assertNotIn('edited_state', self.requests.get(c1_id)['card'])
        self.assertNotIn('edited_view', self.requests.get(c1_id)['card'])
        self.assertIn(c1_id, [r['id'] for r in self.as_relay({'v': 1, 'op': 'owner.cards'})['requests']])
        # Exact ['closed', None] ack advances receipt.
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': c1_id, 'state': 'unknown', 'view': ['closed', None]})
        self.assertEqual((self.requests.get(c1_id)['card'].get('edited_state'),
                          self.requests.get(c1_id)['card'].get('edited_view')), ('unknown', ['closed', None]))

        # 2. Unknown-delivery ship card superseded via Stop/Resume: stale ['approved', None] ack cannot suppress it.
        cand2 = self.make_candidate({'VERSION': '5.0.4\n', 'README.md': 'a323-2\n'}, branch='orca/a323-2')
        c2_id = self.ship_propose(cand2, client_ref='a323-c2')['card']
        self.tap(self.shown(c2_id), option=0)
        self.requests.update(c2_id, lambda r: (r.update(state='unknown'), r['delivery'].update(attempted_at=self.now)))
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': c2_id, 'state': 'unknown', 'view': ['approved', None]})
        self.admin.stop('fixture', 'a32.3 stop')
        self.admin.resume('fixture', 'a32.3 resume')
        self.assertIn(c2_id, [r['id'] for r in self.as_relay({'v': 1, 'op': 'owner.cards'})['requests']])
        self.assertEqual(q.card_view(self.requests.get(c2_id), now=self.now), ['superseded', None])
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': c2_id, 'state': 'unknown', 'view': ['approved', None]})
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': c2_id, 'state': 'unknown'})
        self.assertNotIn('edited_view', self.requests.get(c2_id)['card'])
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': c2_id, 'state': 'unknown', 'view': ['superseded', None]})
        self.assertEqual(self.requests.get(c2_id)['card'].get('edited_view'), ['superseded', None])

        # 3. Delivered ship card spent: state stays 'delivered', view moves ['approved', None] -> ['admitted', op_id].
        self.main_sha = self.base_sha
        cand3 = self.make_candidate({'VERSION': '5.0.5\n', 'README.md': 'a323-3\n'}, branch='orca/a323-3')
        c3 = self.ship_approve(cand3, client_ref='a323-c3')
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': c3['id'], 'state': 'delivered', 'view': ['approved', None]})
        self.assertNotIn(c3['id'], [r['id'] for r in self.as_relay({'v': 1, 'op': 'owner.cards'})['requests']])
        merge3 = self.merge_pr(cand3, pr_number=1140)
        op3_id = self.ship_install(c3['id'], merge3, client_ref='a323-run3')['op']['id']
        self.assertEqual(q.card_view(self.requests.get(c3['id']), now=self.now), ['admitted', op3_id])
        # Old ['approved', None], wrong op id, and view-less acks must NOT suppress the spend edit.
        for bad_req in (
                {'v': 1, 'op': 'owner.card.edited', 'id': c3['id'], 'state': 'delivered', 'view': ['approved', None]},
                {'v': 1, 'op': 'owner.card.edited', 'id': c3['id'], 'state': 'delivered', 'view': ['admitted', 'op-000000000000']},
                {'v': 1, 'op': 'owner.card.edited', 'id': c3['id'], 'state': 'delivered'},
        ):
            self.as_relay(bad_req)
            self.assertNotIn('edited_view', self.requests.get(c3['id'])['card'])
            self.assertIn(c3['id'], [r['id'] for r in self.as_relay({'v': 1, 'op': 'owner.cards'})['requests']])
        # Exact spend view ack advances receipt and settles owner.cards emission.
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': c3['id'], 'state': 'delivered',
                       'view': ['admitted', op3_id]})
        self.assertEqual((self.requests.get(c3['id'])['card'].get('edited_state'),
                          self.requests.get(c3['id'])['card'].get('edited_view')), ('delivered', ['admitted', op3_id]))
        self.assertNotIn(c3['id'], [r['id'] for r in self.as_relay({'v': 1, 'op': 'owner.cards'})['requests']])
        self.store.update(op3_id, lambda o: o.update(state='succeeded', verdict='cleanup c3'))

        # 4. Existing API compatibility: ordinary confirm card keeps card_view=None and accepts view-less ack.
        ord_row = self.deliver(self.approved('dev.reboot', client_ref='a323-ord')['id'])
        self.assertIsNone(q.card_view(ord_row, now=self.now))
        self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': ord_row['id'], 'state': 'delivered'})
        self.assertEqual(self.requests.get(ord_row['id'])['card'].get('edited_state'), 'delivered')
        self.assertNotIn('edited_view', self.requests.get(ord_row['id'])['card'])
        self.assertNotIn(ord_row['id'], [r['id'] for r in self.as_relay({'v': 1, 'op': 'owner.cards'})['requests']])

    def test_unknown_ship_install_stays_unknown_and_spent_on_reconcile_without_op_specific_proof(self):
        # a33.1: An uncertain ship-card install must stay unknown and spent on reconcile even when a global
        # release transaction and installed_identity match the same commit (e.g. a later manual owner install);
        # ordinary non-ship-card dev.release.install operations retain readback_release_install unchanged.
        cand = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'a331\n'}, branch='orca/a331')
        card = self.ship_approve(cand, client_ref='a331-card')
        merge_sha = self.merge_pr(cand, pr_number=1150)
        ship_reply = self.ship_install(card['id'], merge_sha, client_ref='a331-ship')
        ship_op_id = ship_reply['op']['id']

        # Unit disappears without a result -> reconcile marks ship op unknown.
        inactive = lambda argv, timeout=20: (0, 'ActiveState=inactive\nInvocationID=\n', '')
        self.admin.reconcile(runner=inactive)
        self.assertEqual(self.store.read(ship_op_id)['state'], 'unknown')

        # Simulate a later manual owner install of the exact same commit writing global transaction + installed commit.
        fake_tx = {'status': 'complete', 'source_sha': merge_sha, 'started_at': '2099-01-01T00:00:00+00:00'}
        self.installed = {'version': '5.0.3', 'commit': merge_sha, 'tree': _git(self.repo, 'rev-parse', merge_sha + '^{tree}')}
        with patch.object(dev, '_transaction', return_value=fake_tx):
            self.admin.reconcile(runner=inactive)
        # Ship-card operation MUST remain unknown and spent (never inferred succeeded from global transaction).
        self.assertEqual(self.store.read(ship_op_id)['state'], 'unknown')
        rb = self.ship_install(card['id'], merge_sha, client_ref='a331-readback')
        self.assertEqual((rb['duplicate'], rb['op']['id'], rb['op']['state']), (True, ship_op_id, 'unknown'))

        # Ordinary non-ship-card dev.release.install retains existing readback_release_install behavior.
        ordinary_op = self.store.create({
            'capability': 'dev.release.install', 'class': 'M', 'args': {'sha': merge_sha}, 'state': 'unknown',
            'epoch': self.store.state()['epoch'], 'plan': {'locks': ['release:dev'], 'facts': {'commit': merge_sha}},
            'steps': [{'n': 1, 'unit': 'om-govr-222222222222-1.service', 'state': 'unknown',
                       'started_at': '2026-01-01T00:00:00+00:00'}],
            'initiator': {'kind': 'owner-cli', 'peer': 'owner'}, 'source': {'kind': 'owner-cli'},
        })
        with patch.object(dev, '_transaction', return_value=fake_tx):
            self.admin.reconcile(runner=inactive)
        self.assertEqual(self.store.read(ordinary_op['id'])['state'], 'succeeded')
        self.store.update(ship_op_id, lambda o: o.update(state='failed', verdict='cleanup a331'))

    def test_settle_classifies_from_current_cancel_and_dispatch_state_under_store_lock(self):
        # a33.2: Stop/cancel arriving between settle's initial read and its final terminal mutation must not
        # strand cancel-requested with an invalid transition; settle classifies from current state + dispatching.
        state_root = self.tmp / 'a332-state'
        state_root.mkdir()

        for case, result_doc, set_dispatching, expected_state in (
                ('stop_mid_settle_ok', {'ok': True, 'verdict': 'installed'}, False, 'completed-after-cancel'),
                ('stop_mid_settle_fail_not_dispatched', {'ok': False, 'outcome': 'not-dispatched', 'verdict': 'stopped'},
                 False, 'safely-stopped'),
                ('stop_mid_settle_fail_after_dispatch_claim', {'ok': False, 'outcome': 'failed', 'verdict': 'updater failed'},
                 True, 'failed'),
        ):
            with self.subTest(case=case):
                self.main_sha = self.base_sha
                cand = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': case + '\n'}, branch='orca/a332-' + case)
                card = self.ship_approve(cand, client_ref='a332-card-' + case)
                merge_sha = self.merge_pr(cand, pr_number=1160)
                op_id = self.ship_install(card['id'], merge_sha, client_ref='a332-run-' + case)['op']['id']
                folder = state_root / (op_id[3:] + '-1')
                folder.mkdir(parents=True)
                (folder / 'result.json').write_text(json.dumps(result_doc), encoding='utf-8')

                orig_update = self.store.update
                intercepted = {'done': False}

                def race_stop_before_finish(target_id, mutate, _orig=orig_update, _op_id=op_id,
                                            _flag=intercepted, _disp=set_dispatching):
                    if not _flag['done'] and target_id == _op_id and getattr(mutate, '__name__', '') == 'finish':
                        _flag['done'] = True
                        if _disp:
                            _orig(_op_id, lambda o: o['steps'][0].update(dispatching='2026-11-27T00:00:00+00:00'))
                        self.admin.stop('fixture', 'stop during settle ' + case)
                    return _orig(target_id, mutate)

                with patch.object(self.store, 'update', side_effect=race_stop_before_finish):
                    settled = self.admin.settle(
                        op_id, 1,
                        service_result='success' if result_doc['ok'] else 'exit-code',
                        exit_status='0' if result_doc['ok'] else '1',
                        state_root=state_root)
                self.assertTrue(intercepted['done'])
                self.assertEqual(settled['state'], expected_state)
                self.assertEqual(self.store.read(op_id)['state'], expected_state)
                self.admin.resume('fixture', 'resume after ' + case)

    def test_stale_stop_scan_and_mutations_never_touch_post_resume_admissions(self):
        # a33.3: A stale Stop scan/mutation after Resume must never interrupt, cancel-request, end_input,
        # or stop_unit on post-Resume admissions; existing 2-arg stop_admitted callers remain epoch-fenced.
        pre_epoch = self.store.state()['epoch']
        pre_planned = self.store.create({
            'capability': 'dev.release.install', 'class': 'M', 'args': {}, 'state': 'planned',
            'epoch': pre_epoch, 'plan': {'locks': ['release:dev']}, 'steps': [],
            'initiator': {'kind': 'owner-cli', 'peer': 'owner'}, 'source': {'kind': 'owner-cli'},
        })
        pre_running = self.store.create({
            'capability': 'dev.release.install', 'class': 'M', 'args': {}, 'state': 'running',
            'epoch': pre_epoch, 'plan': {'locks': ['release:dev']}, 'steps': [],
            'initiator': {'kind': 'owner-cli', 'peer': 'owner'}, 'source': {'kind': 'owner-cli'},
        })

        orig_stop_admitted = adm.stop_admitted
        post = {'planned': None, 'running': None, 'input': None, 'owner_exec': None, 'resumed': False}

        def resume_before_stop_scan(store, reason, *, epoch=None):
            if not post['resumed']:
                post['resumed'] = True
                self.admin.resume('fixture', 'concurrent resume before stale stop scan')
                post_epoch = self.store.state()['epoch']
                self.assertGreater(post_epoch, epoch)
                post['planned'] = self.store.create({
                    'capability': 'dev.release.install', 'class': 'M', 'args': {}, 'state': 'planned',
                    'epoch': post_epoch, 'plan': {'locks': ['release:dev']}, 'steps': [],
                    'initiator': {'kind': 'owner-cli', 'peer': 'owner'}, 'source': {'kind': 'owner-cli'},
                })
                post['running'] = self.store.create({
                    'capability': 'dev.release.install', 'class': 'M', 'args': {}, 'state': 'running',
                    'epoch': post_epoch, 'plan': {'locks': ['release:dev']}, 'steps': [],
                    'initiator': {'kind': 'owner-cli', 'peer': 'owner'}, 'source': {'kind': 'owner-cli'},
                })
                post['input'] = self.store.create({
                    'capability': 'secrets.input', 'class': 'M', 'args': {}, 'state': 'running',
                    'epoch': post_epoch, 'plan': {'locks': []}, 'steps': [],
                    'input': {'state': 'waiting', 'expires_at': self.now + 300},
                    'initiator': {'kind': 'owner-cli', 'peer': 'owner'}, 'source': {'kind': 'owner-cli'},
                })
                post['owner_exec'] = self.store.create({
                    'capability': 'owner.exec', 'class': 'M', 'args': {}, 'state': 'cancel-requested',
                    'epoch': post_epoch, 'plan': {'locks': []},
                    'steps': [{'n': 1, 'unit': 'om-admin-333333333333-1.service', 'state': 'running'}],
                    'initiator': {'kind': 'owner-cli', 'peer': 'owner'}, 'source': {'kind': 'owner-cli'},
                })
            return orig_stop_admitted(store, reason, epoch=epoch)

        stopped_units = []
        orig_stop_unit = self.admin._stop_unit

        def spy_stop_unit(op):
            stopped_units.append(op['id'])
            return orig_stop_unit(op)

        with patch.object(adm, 'stop_admitted', side_effect=resume_before_stop_scan), \
                patch.object(self.admin, '_stop_unit', side_effect=spy_stop_unit):
            self.admin.stop('fixture', 'stale stop race')

        self.assertTrue(post['resumed'])
        # Pre-Stop ops were stopped as intended.
        self.assertEqual(self.store.read(pre_planned['id'])['state'], 'interrupted')
        self.assertEqual(self.store.read(pre_running['id'])['state'], 'cancel-requested')
        # Post-Resume ops are completely untouched.
        self.assertEqual(self.store.read(post['planned']['id'])['state'], 'planned')
        self.assertEqual(self.store.read(post['running']['id'])['state'], 'running')
        self.assertEqual(self.store.read(post['input']['id'])['state'], 'running')
        self.assertEqual(self.store.read(post['input']['id'])['input']['state'], 'waiting')
        self.assertNotIn(post['owner_exec']['id'], stopped_units)

        # Existing 2-arg setup caller stop_admitted(store, reason) respects current epoch and never touches future epochs.
        cur_epoch = self.store.state()['epoch']
        future_op = self.store.create({
            'capability': 'dev.release.install', 'class': 'M', 'args': {}, 'state': 'planned',
            'epoch': cur_epoch + 1, 'plan': {'locks': []}, 'steps': [],
            'initiator': {'kind': 'owner-cli', 'peer': 'owner'}, 'source': {'kind': 'owner-cli'},
        })
        adm.stop_admitted(self.store, 'setup was taken down')
        self.assertEqual(self.store.read(post['planned']['id'])['state'], 'interrupted')
        self.assertEqual(self.store.read(post['running']['id'])['state'], 'cancel-requested')
        self.assertEqual(self.store.read(future_op['id'])['state'], 'planned')
        for cleanup_id in (pre_running['id'], post['running']['id'], post['input']['id'],
                           post['owner_exec']['id'], future_op['id']):
            if self.store.read(cleanup_id)['state'] not in st.TERMINAL:
                self.store.update(cleanup_id, lambda o: o.update(state='failed' if o['state'] != 'planned' else 'interrupted',
                                                                 verdict='cleanup a333'))

    def test_inflight_mail_settling_unknown_to_delivered_preserves_withdrawn_vs_superseded_disposition_and_edit_ack(self):
        # a33.5: If in-flight courtesy mail completes and settles state unknown -> delivered AFTER the ship card
        # was withdrawn or superseded, confirm_label, Relay._owner_text, card_view, ship_confirm_refusal and
        # owner.card.edited all preserve the exact durable withdrawn vs superseded disposition.
        def native_close(card_id):
            return self.send({'v': 1, 'op': 'owner.close', 'id': card_id,
                              'sender': {'handle': self.sender('director')['handle'], 'pane': 'tab:leaf'}})['request']

        for kind, expected_label, expected_view, expected_refusal in (
                ('closed', 'Withdrawn by the asking agent; nothing ran', ['closed', None], 'withdrawn'),
                ('superseded', 'Superseded; nothing ran', ['superseded', None], 'superseded'),
        ):
            with self.subTest(disposition=kind):
                self.main_sha = self.base_sha
                cand = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'a335-' + kind + '\n'},
                                           branch='orca/a335-' + kind)
                card_id = self.ship_propose(cand, client_ref='a335-' + kind)['card']
                self.tap(self.shown(card_id), option=0)

                def inflight_send(native, to, subject, body, *, retry_request=None, sender_handle=None,
                                  _kind=kind, _card_id=card_id):
                    # Mail intent already moved row to state='unknown' + attempted_at; retire while send is in flight.
                    if _kind == 'closed':
                        native_close(_card_id)
                    else:
                        self.admin.stop('fixture', 'a335 stop')
                        self.admin.resume('fixture', 'a335 resume')
                        self.requests.retire_epoch(self.store.state()['epoch'])
                    return {'state': 'verified', 'to': to, 'message': 'msg_a335_' + _kind, 'read': False}

                with patch('om_admin_fam_pod.send_to_run', side_effect=inflight_send):
                    settled = self.deliver(card_id)
                self.assertEqual((settled['state'], settled['delivery'].get('invalidated')), ('delivered', kind))
                self.assertEqual(q.confirm_label(settled, now=self.now), expected_label)
                self.assertEqual(q.card_view(settled, now=self.now), expected_view)
                rendered = relay.Relay._owner_text(settled, now=self.now)
                self.assertIn(expected_label, rendered)
                self.assertNotIn('ready for release gate and merge', rendered)
                if kind == 'closed':
                    self.assertNotIn('Superseded; nothing ran', rendered)
                self.assertTrue(decisions.ship_confirm_refusal(settled, self.store.state(), self.now).startswith('card_changed:'))
                self.assertIn(expected_refusal,
                              decisions.ship_confirm_refusal(settled, {**self.store.state(), 'epoch': settled['epoch']}, self.now))

                # Stale in-flight ['approved', None] and view-less acks cannot suppress refresh.
                self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': card_id, 'state': 'delivered',
                               'view': ['approved', None]})
                self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': card_id, 'state': 'delivered'})
                self.assertNotIn('edited_view', self.requests.get(card_id)['card'])
                self.assertIn(card_id, [r['id'] for r in self.as_relay({'v': 1, 'op': 'owner.cards'})['requests']])
                # Exact disposition view ack advances receipt and settles owner.cards.
                self.as_relay({'v': 1, 'op': 'owner.card.edited', 'id': card_id, 'state': 'delivered',
                               'view': expected_view})
                self.assertEqual((self.requests.get(card_id)['card'].get('edited_state'),
                                  self.requests.get(card_id)['card'].get('edited_view')),
                                 ('delivered', expected_view))
                self.assertNotIn(card_id, [r['id'] for r in self.as_relay({'v': 1, 'op': 'owner.cards'})['requests']])

    def test_owner_cancel_at_first_published_requested_state_prevents_promotion_and_booking(self):
        # a36/a37 (1): Owner cancellation takes effect as soon as the spent ship operation is publicly
        # visible in `requested` (or `planned` before reservation), creator rechecks the same operation
        # under Store.lock before promoting/booking, yielding zero launches, keeping the card spent, and
        # keeping exact retries strictly read-only.
        owner_who = {'kind': 'owner', 'peer': 'owner', 'session': '1'}

        for phase in ('requested', 'planned_unreserved'):
            with self.subTest(cancel_phase=phase):
                self.main_sha = self.base_sha
                cand = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'a38-cancel-' + phase + '\n'},
                                           branch='orca/a38-cancel-' + phase)
                card = self.ship_approve(cand, client_ref='a38-cancel-card-' + phase)
                merge_sha = self.merge_pr(cand, pr_number=1170 if phase == 'requested' else 1171)

                orig_update = self.store.update
                intercepted = {'fired': False, 'op_id': None, 'retry_before_cancel': None, 'cancelled': None}

                def race_cancel(target_id, mutate, _orig=orig_update, _phase=phase,
                                _state=intercepted, _card_id=card['id'], _merge=merge_sha):
                    name = getattr(mutate, '__name__', '')
                    hit = ((_phase == 'requested' and name == 'promote')
                           or (_phase == 'planned_unreserved' and name == 'reserve'))
                    if not _state['fired'] and hit:
                        _state['fired'] = True
                        _state['op_id'] = target_id
                        # Concurrent exact retry observes the first published spent operation.
                        _state['retry_before_cancel'] = self.ship_install(
                            _card_id, _merge, client_ref='a38-retry-pre-' + _phase)
                        # Owner cancels that exact operation ID before promotion/reservation.
                        _state['cancelled'] = self.admin.request(
                            {'v': 3, 'capability': 'admin.op.cancel', 'args': {'op': target_id}}, owner_who)['op']
                    return _orig(target_id, mutate)

                launches_before = len(self.launches())
                with patch.object(self.store, 'update', side_effect=race_cancel), \
                        self.assertRaises(adm.Refusal) as caught:
                    self.ship_install(card['id'], merge_sha, client_ref='a38-run-' + phase)

                self.assertTrue(intercepted['fired'])
                self.assertEqual(caught.exception.code, 'state')
                op_id = intercepted['op_id']
                expected_pre_state = 'requested' if phase == 'requested' else 'planned'
                expected_cancel_state = 'failed' if phase == 'requested' else 'interrupted'
                self.assertEqual((intercepted['retry_before_cancel']['duplicate'],
                                  intercepted['retry_before_cancel']['op']['id'],
                                  intercepted['retry_before_cancel']['op']['state']),
                                 (True, op_id, expected_pre_state))
                self.assertEqual((intercepted['cancelled']['id'], intercepted['cancelled']['state'],
                                  intercepted['cancelled']['verdict']),
                                 (op_id, expected_cancel_state, 'cancelled before it started'))
                # Zero launches occurred.
                self.assertEqual(len(self.launches()), launches_before)
                op_after = self.store.read(op_id)
                self.assertEqual((op_after['state'], op_after['verdict'], op_after['steps'], bool(op_after.get('reserved'))),
                                 (expected_cancel_state, 'cancelled before it started', [], False))
                # Card remains durably spent on op_id; exact retry is strictly read-only.
                card_path = self.requests._path(card['id'])
                op_path = self.store.path_of(op_id)
                card_bytes = card_path.read_bytes()
                op_bytes = op_path.read_bytes()
                card_now = self.requests.get(card['id'])
                self.assertEqual(card_now.get('confirm_operation'), op_id)
                self.assertEqual(card_now.get('confirm_commit'),
                                 {'capability': 'dev.release.install', 'sha': merge_sha, 'operation': op_id})
                retry_after = self.ship_install(card['id'], merge_sha, client_ref='a38-retry-post-' + phase)
                self.assertEqual((retry_after['duplicate'], retry_after['op']['id'], retry_after['op']['state']),
                                 (True, op_id, expected_cancel_state))
                self.assertEqual(card_path.read_bytes(), card_bytes)
                self.assertEqual(op_path.read_bytes(), op_bytes)
                self.assertEqual(len(self.launches()), launches_before)

    def test_ship_settle_classifies_against_persisted_stop_boundary_including_bump_before_sweep(self):
        # a36/a37 (2): For ship operations only, settle classifies definite original-unit results against the
        # persisted Stop boundary (including bump-before-sweep, even if Resume already ran) and the updater
        # `dispatching` claim under Store.lock; missing original evidence stays UNKNOWN/spent; non-ship ops
        # keep existing behavior.
        state_root = self.tmp / 'a38-settle-state'
        state_root.mkdir()

        cases = (
            ('bump_only_ok_claimed', {'ok': True, 'verdict': 'installed'}, True, False, 'completed-after-cancel'),
            ('bump_and_resume_ok_claimed', {'ok': True, 'verdict': 'installed'}, True, True, 'completed-after-cancel'),
            ('bump_only_not_dispatched_unclaimed',
             {'ok': False, 'outcome': 'not-dispatched', 'verdict': 'stopped before updater'},
             False, False, 'safely-stopped'),
            ('bump_and_resume_not_dispatched_after_verify_only',
             {'ok': False, 'outcome': 'not-dispatched', 'verdict': 'stopped during verify'},
             False, True, 'safely-stopped'),
            ('bump_only_failed_after_dispatch_claim',
             {'ok': False, 'outcome': 'failed', 'verdict': 'updater failed'},
             True, False, 'failed'),
            ('bump_only_missing_result_unclaimed', None, False, False, 'unknown'),
            ('bump_only_missing_result_claimed', None, True, False, 'unknown'),
        )
        for idx, (case, result_doc, set_dispatching, also_resume, expected_state) in enumerate(cases, start=1):
            with self.subTest(case=case):
                self.main_sha = self.base_sha
                cand = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'a38-s-' + case + '\n'},
                                           branch='orca/a38-s-' + case)
                card = self.ship_approve(cand, client_ref='a38-s-card-' + case)
                merge_sha = self.merge_pr(cand, pr_number=1180 + idx)
                op_id = self.ship_install(card['id'], merge_sha, client_ref='a38-s-run-' + case)['op']['id']
                folder = state_root / (op_id[3:] + '-1')
                folder.mkdir(parents=True)
                if result_doc is not None:
                    (folder / 'result.json').write_text(json.dumps(result_doc), encoding='utf-8')
                self.store.update(op_id, lambda o, _disp=set_dispatching: o['steps'][0].update(
                    verifying='2026-11-27T00:00:00+00:00',
                    **({'dispatching': '2026-11-27T00:00:01+00:00'} if _disp else {})))

                # Persist Stop boundary WITHOUT running stop_admitted sweep (op stays in `running`).
                self.store.set_mode('stopped', by='fixture', reason='bump before sweep ' + case)
                if also_resume:
                    self.store.set_mode('normal', by='fixture', reason='resume before sweep ' + case)
                self.assertEqual(self.store.read(op_id)['state'], 'running')

                settled = self.admin.settle(
                    op_id, 1,
                    service_result='success' if (result_doc and result_doc.get('ok')) else 'exit-code',
                    exit_status='0' if (result_doc and result_doc.get('ok')) else '1',
                    state_root=state_root)
                self.assertEqual(settled['state'], expected_state)
                saved = self.store.read(op_id)
                self.assertEqual(saved['state'], expected_state)
                if expected_state == 'unknown':
                    # Missing original evidence stays unknown and spent even if global release records match.
                    fake_tx = {'status': 'complete', 'source_sha': merge_sha, 'started_at': '2099-01-01T00:00:00+00:00'}
                    self.installed = {'version': '5.0.3', 'commit': merge_sha,
                                      'tree': _git(self.repo, 'rev-parse', merge_sha + '^{tree}')}
                    with patch.object(dev, '_transaction', return_value=fake_tx):
                        self.admin.reconcile(runner=lambda argv, timeout=20: (0, 'ActiveState=inactive\nInvocationID=\n', ''))
                    self.assertEqual(self.store.read(op_id)['state'], 'unknown')
                    rb = self.ship_install(card['id'], merge_sha, client_ref='a38-s-rb-' + case)
                    self.assertEqual((rb['duplicate'], rb['op']['id'], rb['op']['state']), (True, op_id, 'unknown'))
                    self.store.update(op_id, lambda o: o.update(state='failed', verdict='cleanup ' + case))
                    self.installed = {'version': '5.0.2', 'commit': self.base_sha,
                                      'tree': _git(self.repo, 'rev-parse', self.base_sha + '^{tree}')}
                if self.store.state().get('mode') == 'stopped':
                    self.store.set_mode('normal', by='fixture', reason='cleanup resume ' + case)

        # Ordinary (non-ship) dev.release.install does NOT adopt ship bump-before-sweep reclassification.
        ordinary = self.store.create({
            'capability': 'dev.release.install', 'class': 'M', 'args': {'sha': self.base_sha}, 'state': 'running',
            'epoch': self.store.state()['epoch'], 'plan': {'locks': ['release:dev'], 'facts': {'commit': self.base_sha}},
            'steps': [{'n': 1, 'unit': 'om-govr-444444444444-1.service', 'state': 'running'}],
            'initiator': {'kind': 'owner-cli', 'peer': 'owner'}, 'source': {'kind': 'owner-cli'},
        })
        ord_folder = state_root / (ordinary['id'][3:] + '-1')
        ord_folder.mkdir(parents=True)
        (ord_folder / 'result.json').write_text(json.dumps({'ok': True, 'verdict': 'installed'}), encoding='utf-8')
        self.store.set_mode('stopped', by='fixture', reason='bump before sweep ordinary')
        settled_ord = self.admin.settle(ordinary['id'], 1, service_result='success', exit_status='0', state_root=state_root)
        self.assertEqual(settled_ord['state'], 'succeeded')
        self.store.set_mode('normal', by='fixture', reason='cleanup ordinary')

    def test_ship_settle_stop_evicted_by_history_bound_and_epoch_coverage(self):
        # a39/a41: When Stop is evicted by Store's 200-event history bound and retained history begins
        # with Resume from stopped (followed by 199 non-mode entries), a valid ship success crossing Stop
        # must still settle completed-after-cancel with exact original result and read-only same-card retry.
        # Fully accounted contiguous non-Stop epoch bumps stay succeeded; incomplete epoch coverage and
        # unrelated non-epoch entries are handled conservatively.
        state_root = self.tmp / 'a41-settle-state'
        state_root.mkdir()

        # 1. Real Store history trimming: Stop, Resume, then 199 non-mode entries evict Stop itself.
        self.main_sha = self.base_sha
        cand = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'a41-evicted-stop\n'},
                                   branch='orca/a41-evicted-stop')
        card = self.ship_approve(cand, client_ref='a41-evicted-card')
        merge_sha = self.merge_pr(cand, pr_number=1241)
        op_id = self.ship_install(card['id'], merge_sha, client_ref='a41-evicted-run')['op']['id']
        folder = state_root / (op_id[3:] + '-1')
        folder.mkdir(parents=True)
        (folder / 'result.json').write_text(json.dumps({'ok': True, 'verdict': 'installed'}), encoding='utf-8')
        self.store.update(op_id, lambda o: o['steps'][0].update(
            verifying='2026-11-27T00:00:00+00:00', dispatching='2026-11-27T00:00:01+00:00'))

        self.store.set_mode('stopped', by='fixture', reason='stop before eviction')
        resume_state = self.store.set_mode('normal', by='fixture', reason='resume before eviction')
        resume_epoch = resume_state['epoch']
        for i in range(199):
            self.store.update_state(lambda s, _i=i: s.setdefault('history', []).append({
                'at': '2026-11-27T00:01:00+00:00',
                'field': 'monitoring',
                'to': 'active' if _i % 2 == 0 else 'inactive',
                'by': 'fixture',
            }))
        trimmed = self.store.state()
        self.assertEqual(len(trimmed['history']), 200)
        self.assertEqual(trimmed['history'][0]['field'], 'mode')
        self.assertEqual(trimmed['history'][0]['from'], 'stopped')
        self.assertEqual(trimmed['history'][0]['to'], 'normal')
        self.assertEqual(trimmed['history'][0]['epoch'], resume_epoch)
        self.assertFalse(any(h.get('field') == 'mode' and h.get('to') == 'stopped' for h in trimmed['history']))
        self.assertEqual(self.store.read(op_id)['state'], 'running')

        launches_before_settle = len(self.launches())
        settled = self.admin.settle(op_id, 1, service_result='success', exit_status='0', state_root=state_root)
        self.assertEqual(settled['state'], 'completed-after-cancel')
        self.assertEqual(settled['verdict'], 'installed')
        saved = self.store.read(op_id)
        self.assertEqual(saved['state'], 'completed-after-cancel')
        self.assertEqual(saved['verdict'], 'installed')

        retry = self.ship_install(card['id'], merge_sha, client_ref='a41-evicted-retry')
        self.assertEqual((retry['duplicate'], retry['op']['id'], retry['op']['state']),
                         (True, op_id, 'completed-after-cancel'))
        self.assertEqual(len(self.launches()), launches_before_settle)

        # 2. Fully accounted contiguous non-Stop epoch bumps (with unrelated monitoring entries) stay succeeded.
        self.main_sha = self.base_sha
        cand2 = self.make_candidate({'VERSION': '5.0.4\n', 'README.md': 'a41-nonstop-epochs\n'},
                                    branch='orca/a41-nonstop-epochs')
        card2 = self.ship_approve(cand2, client_ref='a41-nonstop-card')
        merge_sha2 = self.merge_pr(cand2, pr_number=1242)
        op_id2 = self.ship_install(card2['id'], merge_sha2, client_ref='a41-nonstop-run')['op']['id']
        folder2 = state_root / (op_id2[3:] + '-1')
        folder2.mkdir(parents=True)
        (folder2 / 'result.json').write_text(json.dumps({'ok': True, 'verdict': 'installed'}), encoding='utf-8')
        self.store.update(op_id2, lambda o: o['steps'][0].update(
            verifying='2026-11-27T00:02:00+00:00', dispatching='2026-11-27T00:02:01+00:00'))

        self.store.bump_epoch(by='fixture', reason='non-stop bump 1')
        self.store.update_state(lambda s: s.setdefault('history', []).append(
            {'at': '2026-11-27T00:02:02+00:00', 'field': 'monitoring', 'to': 'active', 'by': 'fixture'}))
        self.store.bump_epoch(by='fixture', reason='non-stop bump 2')

        settled2 = self.admin.settle(op_id2, 1, service_result='success', exit_status='0', state_root=state_root)
        self.assertEqual(settled2['state'], 'succeeded')
        self.assertEqual(self.store.read(op_id2)['state'], 'succeeded')

        # 3. Real trimming evicting an earlier epoch bump leaves an epoch gap -> conservative completed-after-cancel.
        self.main_sha = self.base_sha
        cand3 = self.make_candidate({'VERSION': '5.0.5\n', 'README.md': 'a41-epoch-gap\n'},
                                    branch='orca/a41-epoch-gap')
        card3 = self.ship_approve(cand3, client_ref='a41-gap-card')
        merge_sha3 = self.merge_pr(cand3, pr_number=1243)
        op_id3 = self.ship_install(card3['id'], merge_sha3, client_ref='a41-gap-run')['op']['id']
        folder3 = state_root / (op_id3[3:] + '-1')
        folder3.mkdir(parents=True)
        (folder3 / 'result.json').write_text(json.dumps({'ok': True, 'verdict': 'installed'}), encoding='utf-8')
        self.store.update(op_id3, lambda o: o['steps'][0].update(
            verifying='2026-11-27T00:03:00+00:00', dispatching='2026-11-27T00:03:01+00:00'))

        self.store.bump_epoch(by='fixture', reason='gap bump 1 (evicted)')
        self.store.bump_epoch(by='fixture', reason='gap bump 2 (retained)')
        for i in range(199):
            self.store.update_state(lambda s, _i=i: s.setdefault('history', []).append({
                'at': '2026-11-27T00:03:05+00:00',
                'field': 'monitoring',
                'to': _i + 1,
                'by': 'fixture',
            }))
        settled3 = self.admin.settle(op_id3, 1, service_result='success', exit_status='0', state_root=state_root)
        self.assertEqual(settled3['state'], 'completed-after-cancel')
        self.assertEqual(self.store.read(op_id3)['state'], 'completed-after-cancel')

        # 4. Direct classifier checks: unrelated non-epoch integer `to`, gaps, and contiguous non-Stop bumps.
        ship_op = {'capability': 'dev.release.install', 'ship_card': {'id': 'oq-1'}, 'epoch': 10}
        self.assertTrue(adm._ship_stop_crossed(
            ship_op, {'mode': 'normal', 'epoch': 11, 'history': [{'field': 'monitoring', 'to': 11}]}))
        self.assertTrue(adm._ship_stop_crossed(
            ship_op, {'mode': 'normal', 'epoch': 12, 'history': [{'field': 'epoch', 'to': 11}]}))
        self.assertTrue(adm._ship_stop_crossed(
            ship_op, {'mode': 'normal', 'epoch': 12, 'history': [{'field': 'epoch', 'to': 12}]}))
        self.assertFalse(adm._ship_stop_crossed(
            ship_op, {'mode': 'normal', 'epoch': 12,
                      'history': [{'field': 'epoch', 'to': 11}, {'field': 'monitoring', 'to': 'active'},
                                  {'field': 'epoch', 'to': 12}]}))
        self.assertFalse(adm._ship_stop_crossed(
            {'capability': 'dev.release.install', 'epoch': 10},
            {'mode': 'normal', 'epoch': 12, 'history': [{'field': 'mode', 'from': 'stopped', 'to': 'normal', 'epoch': 12}]}))

    def test_delayed_old_stop_scan_releasing_prior_epoch_reserved_unbooked_holder_wakes_current_waiter_once(self):
        # a36.2 (5): When a delayed old Stop scan actually releases a prior-epoch reserved, unbooked holder
        # after Resume has advanced to a newer normal epoch, Admin.stop wakes eligible CURRENT-epoch waiters
        # outside Store.lock using the existing scheduler (exactly one launch, trailing waiter stays blocked,
        # prior-epoch waiter is not launched), and never wakes on a non-release.
        owner_who = {'kind': 'owner', 'peer': 'owner', 'session': '1'}
        self.main_sha = self.base_sha
        cand_a = self.make_candidate({'VERSION': '5.0.3\n', 'README.md': 'a362-a\n'}, branch='orca/a362-a')
        card_a = self.ship_approve(cand_a, client_ref='a362-card-a')
        merge_a = self.merge_pr(cand_a, pr_number=1190)

        pre_epoch = self.store.state()['epoch']
        # Create prior-epoch reserved, unbooked holder A.
        holder = self.store.create({
            'capability': 'dev.release.install', 'class': 'M', 'args': {'sha': merge_a}, 'state': 'planned',
            'epoch': pre_epoch, 'plan': {'locks': ['release:dev']}, 'steps': [], 'reserved': True,
            'initiator': {'kind': 'owner-card', 'peer': 'owner'}, 'source': {'kind': 'owner-card', 'id': card_a['id']},
        })
        old_waiter = self.store.create({
            'capability': 'dev.release.install', 'class': 'M', 'args': {'sha': merge_a}, 'state': 'planned',
            'epoch': pre_epoch, 'plan': {'locks': ['release:dev']}, 'steps': [], 'waiting_on': [holder['id']],
            'initiator': {'kind': 'owner-cli', 'peer': 'owner'}, 'source': {'kind': 'owner-cli'},
        })

        orig_stop_admitted = adm.stop_admitted
        orig_sw = self.admin.start_waiting
        state = {'resumed': False, 'b_id': None, 'c_id': None, 'sw_calls': 0, 'lock_free': []}

        def spy_sw():
            state['sw_calls'] += 1
            with self.store.lock(_blocking=False):
                state['lock_free'].append(True)
            return orig_sw()

        def interleave_resume_and_current_waiters(store, reason, *, epoch=None):
            if not state['resumed']:
                state['resumed'] = True
                # Resume advances to current epoch while holder A is still reserved and unbooked.
                self.admin.resume('fixture', 'a362 concurrent resume')
                cur_epoch = self.store.state()['epoch']
                self.assertGreater(cur_epoch, epoch)
                self.now += 100
                cand_b = self.make_candidate({'VERSION': '5.0.4\n', 'README.md': 'a362-b\n'},
                                             branch='orca/a362-b', base=merge_a)
                card_b = self.ship_approve(cand_b, client_ref='a362-card-b')
                merge_b = self.merge_pr(cand_b, base_sha=merge_a, pr_number=1191)
                self.pr = lambda sha, _m=merge_b, _c=cand_b: {
                    'number': 1191, 'head_sha': _c, 'merge_commit_sha': _m, 'base_ref': 'main',
                    'merged_at': _iso_utc(self.now + 60),
                }
                reply_b = self.ship_install(card_b['id'], merge_b, client_ref='a362-run-b')
                self.assertEqual((reply_b['run'], reply_b['waiting_on']), ('waiting', [holder['id']]))
                state['b_id'] = reply_b['op']['id']
                reply_c = self.admin.request({'v': 3, 'capability': 'dev.release.install', 'args': {'sha': merge_b},
                                              'client_ref': 'a362-run-c'}, owner_who)
                self.assertEqual((reply_c['run'], reply_c['waiting_on']), ('waiting', [holder['id']]))
                state['c_id'] = reply_c['op']['id']
            return orig_stop_admitted(store, reason, epoch=epoch)

        launches_before = len(self.launches())
        with patch.object(adm, 'stop_admitted', side_effect=interleave_resume_and_current_waiters), \
                patch.object(self.admin, 'start_waiting', side_effect=spy_sw):
            self.admin.stop('fixture', 'a362 delayed stop')

        self.assertTrue(state['resumed'])
        self.assertEqual(state['sw_calls'], 1)
        self.assertEqual(state['lock_free'], [True])
        holder_after = self.store.read(holder['id'])
        self.assertEqual((holder_after['state'], bool(holder_after.get('reserved')), holder_after['steps']),
                         ('interrupted', False, []))
        self.assertEqual(self.store.read(old_waiter['id'])['state'], 'interrupted')
        b_after = self.store.read(state['b_id'])
        c_after = self.store.read(state['c_id'])
        self.assertEqual((b_after['state'], bool(b_after.get('reserved')), len(b_after['steps'])), ('running', True, 1))
        self.assertEqual((c_after['state'], bool(c_after.get('reserved')), c_after['steps']), ('planned', False, []))
        self.assertEqual(len(self.launches()) - launches_before, 1)
        self.store.update(b_after['id'], lambda o: o.update(state='succeeded', verdict='cleanup a362 b'))
        self.store.update(c_after['id'], lambda o: o.update(state='interrupted', verdict='cleanup a362 c'))

        # Non-release cases must NOT call start_waiting():
        # (a) delayed old Stop scan interrupting only unreserved planned ops;
        # (b) delayed old Stop scan when prior holder was already interrupted;
        # (c) normal Stop while mode remains 'stopped' even when releasing a reserved holder.
        for case in ('unreserved_only', 'already_released', 'still_stopped'):
            with self.subTest(non_release=case):
                ep = self.store.state()['epoch']
                op = self.store.create({
                    'capability': 'dev.release.install', 'class': 'M', 'args': {}, 'state': 'planned',
                    'epoch': ep, 'plan': {'locks': ['release:dev']}, 'steps': [],
                    **({'reserved': True} if case != 'unreserved_only' else {}),
                })
                if case == 'already_released':
                    self.store.update(op['id'], lambda o: (o.pop('reserved', None), o.update(state='interrupted', verdict='done')))

                def maybe_resume(store, reason, *, epoch=None, _case=case):
                    if _case != 'still_stopped':
                        self.admin.resume('fixture', 'resume ' + _case)
                    return orig_stop_admitted(store, reason, epoch=epoch)

                with patch.object(adm, 'stop_admitted', side_effect=maybe_resume), \
                        patch.object(self.admin, 'start_waiting', wraps=self.admin.start_waiting) as sw_spy:
                    self.admin.stop('fixture', 'stop ' + case)
                sw_spy.assert_not_called()
                if self.store.state().get('mode') == 'stopped':
                    self.admin.resume('fixture', 'cleanup ' + case)


class MergedReleasePrParserTests(unittest.TestCase):
    def test_merged_release_pr_parser_enforces_complete_paginated_single_nonfork_main_pr_and_valid_timestamp(self):
        merge_sha = 'a' * 40
        head_sha = 'b' * 40
        ok_pr = {'number': 612, 'state': 'closed', 'merged': True, 'merged_at': _iso_utc(1790003700),
                 'merge_commit_sha': merge_sha,
                 'base': {'ref': 'main', 'repo': {'full_name': OS_REPO}},
                 'head': {'sha': head_sha, 'repo': {'full_name': OS_REPO}}}

        def fake_read(list_body, detail_body=None, *, list_rc=0, seen_argv=None):
            calls = []
            def reader(argv, *, timeout):
                calls.append(argv)
                if seen_argv is not None:
                    seen_argv.append(argv)
                if len(calls) == 1:
                    raw = list_body if isinstance(list_body, (bytes, bytearray)) else json.dumps(list_body).encode('utf-8')
                    return SimpleNamespace(returncode=list_rc, stdout=raw, stderr=b'')
                return SimpleNamespace(returncode=0, stdout=json.dumps(detail_body).encode('utf-8'), stderr=b'')
            return reader

        # Single-page slurped response succeeds and passes --paginate --slurp to gh api.
        argv_seen = []
        with patch.object(dev, '_read', side_effect=fake_read([[{'number': 612, 'merge_commit_sha': merge_sha}]], ok_pr,
                                                              seen_argv=argv_seen)):
            got = dev.merged_release_pr(merge_sha)
        self.assertEqual((got['number'], got['head_sha'], got['merge_commit_sha'], got['merged_at']),
                         (612, head_sha, merge_sha, ok_pr['merged_at']))
        self.assertIn('--paginate', argv_seen[0])
        self.assertIn('--slurp', argv_seen[0])

        # Multi-page slurped response where the single matching PR is on page 2 succeeds!
        page1_other = [{'number': 100 + i, 'merge_commit_sha': 'f' * 40} for i in range(100)]
        page2_match = [{'number': 612, 'merge_commit_sha': merge_sha}]
        with patch.object(dev, '_read', side_effect=fake_read([page1_other, page2_match], ok_pr)):
            got2 = dev.merged_release_pr(merge_sha)
        self.assertEqual(got2['number'], 612)

        # Same PR number duplicated across page boundary still resolves uniquely.
        with patch.object(dev, '_read', side_effect=fake_read([page2_match, page2_match], ok_pr)):
            self.assertEqual(dev.merged_release_pr(merge_sha)['number'], 612)

        for label, listed, detail, rc in (
                ('no matching PR', [[]], None, 0),
                ('empty slurp list (incomplete)', [], None, 0),
                ('flat unslurped list (incomplete)', [{'number': 612, 'merge_commit_sha': merge_sha}], None, 0),
                ('non-list page element', [[{'number': 612, 'merge_commit_sha': merge_sha}], 'bad-page'], None, 0),
                ('non-dict PR item', [['not-a-pr']], None, 0),
                ('truncated/failing gh paginate exit', [[{'number': 612, 'merge_commit_sha': merge_sha}]], None, 1),
                ('multiple PRs same page', [[{'number': 1, 'merge_commit_sha': merge_sha},
                                             {'number': 2, 'merge_commit_sha': merge_sha}]], None, 0),
                ('second matching PR on page 2 (ambiguous)', [
                    [{'number': 612, 'merge_commit_sha': merge_sha}] + page1_other[:99],
                    [{'number': 613, 'merge_commit_sha': merge_sha}]], None, 0),
                ('unmerged PR', [[{'number': 612, 'merge_commit_sha': merge_sha}]], dict(ok_pr, merged=False), 0),
                ('open PR', [[{'number': 612, 'merge_commit_sha': merge_sha}]], dict(ok_pr, state='open'), 0),
                ('malformed merged_at', [[{'number': 612, 'merge_commit_sha': merge_sha}]], dict(ok_pr, merged_at='not-a-ts'), 0),
                ('naive merged_at', [[{'number': 612, 'merge_commit_sha': merge_sha}]], dict(ok_pr, merged_at='2026-09-21T16:35:00'), 0),
                ('date-only merged_at', [[{'number': 612, 'merge_commit_sha': merge_sha}]], dict(ok_pr, merged_at='2026-09-21'), 0),
                ('overflow +00:60 offset', [[{'number': 612, 'merge_commit_sha': merge_sha}]], dict(ok_pr, merged_at='2026-09-21T16:35:00+00:60'), 0),
                ('overflow -00:60 offset', [[{'number': 612, 'merge_commit_sha': merge_sha}]], dict(ok_pr, merged_at='2026-09-21T16:35:00-00:60'), 0),
                ('overflow +24:00 offset', [[{'number': 612, 'merge_commit_sha': merge_sha}]], dict(ok_pr, merged_at='2026-09-21T16:35:00+24:00'), 0),
                ('overflow -24:00 offset', [[{'number': 612, 'merge_commit_sha': merge_sha}]], dict(ok_pr, merged_at='2026-09-21T16:35:00-24:00'), 0),
                ('overflow +23:60 offset', [[{'number': 612, 'merge_commit_sha': merge_sha}]], dict(ok_pr, merged_at='2026-09-21T16:35:00+23:60'), 0),
                ('fork PR', [[{'number': 612, 'merge_commit_sha': merge_sha}]],
                 dict(ok_pr, head={'sha': head_sha, 'repo': {'full_name': 'other/os'}}), 0),
                ('non-main base', [[{'number': 612, 'merge_commit_sha': merge_sha}]],
                 dict(ok_pr, base={'ref': 'release', 'repo': {'full_name': OS_REPO}}), 0),
                ('malformed string base.repo', [[{'number': 612, 'merge_commit_sha': merge_sha}]],
                 dict(ok_pr, base={'ref': 'main', 'repo': OS_REPO}), 0),
                ('malformed list head.repo', [[{'number': 612, 'merge_commit_sha': merge_sha}]],
                 dict(ok_pr, head={'sha': head_sha, 'repo': [OS_REPO]}), 0),
                ('malformed int base.repo', [[{'number': 612, 'merge_commit_sha': merge_sha}]],
                 dict(ok_pr, base={'ref': 'main', 'repo': 42}), 0),
                ('malformed bool number', [[{'number': 1, 'merge_commit_sha': merge_sha}]],
                 dict(ok_pr, number=True), 0),
        ):
            with self.subTest(label=label), patch.object(dev, '_read', side_effect=fake_read(listed, detail, list_rc=rc)), \
                    self.assertRaises(dev.PlanError):
                dev.merged_release_pr(merge_sha)


class ShipInstallDocsRegressionTests(unittest.TestCase):
    """Narrow authority-guide regressions for ship install, owner SSH CLI, and R3 handover retirement (#590 a30)."""

    def _flat(self, rel):
        return ' '.join((support.ROOT / rel).read_text().split())

    def test_guides_state_executable_owner_ssh_workflow_and_director_ship_card_route(self):
        admin = self._flat('docs/run/ADMIN.md')
        security = self._flat('docs/secure/SECURITY.md')
        roles = self._flat('docs/agents/ROLES.md')
        maintain = self._flat('docs/run/MAINTAIN.md')

        for name, text in (('docs/run/ADMIN.md', admin), ('docs/secure/SECURITY.md', security),
                           ('docs/agents/ROLES.md', roles), ('docs/run/MAINTAIN.md', maintain)):
            with self.subTest(guide=name):
                self.assertIn('omctl host update plan', text)
                self.assertIn('sudo omctl host update apply --commit FULL_COMMIT', text)
                self.assertIn('working sudo in a director orca tab', text.lower())
                self.assertIn('has no `dev.release.install` subcommand', text)
                self.assertNotIn('From owner SSH (`sudo omctl host admin`)', text)
                self.assertNotIn('Owner SSH (`sudo omctl host admin …`) retains the `dev.release.install`', text)
                self.assertNotIn('`sudo omctl host admin` `dev.release.install`', text)

        for name, text in (('docs/run/ADMIN.md', admin), ('docs/secure/SECURITY.md', security), ('docs/run/MAINTAIN.md', maintain)):
            with self.subTest(planner_contract=name):
                self.assertIn('a typed planner contract', text.lower())

    def test_guides_remove_retired_generic_wm_handover_examples_and_obsolete_rules(self):
        admin = self._flat('docs/run/ADMIN.md')
        security = self._flat('docs/secure/SECURITY.md')

        self.assertNotIn('wm-0123456789abcdef01234567', admin)
        self.assertNotIn('director_request_undelivered', admin)
        self.assertNotIn('consume_request', admin)
        self.assertNotIn('A delivered protected Telegram request still accepts empty `args`', admin)
        self.assertNotIn('A detached switch front checks the live Director and the delivered owner request', security)

        self.assertIn('director-standing-delegation', admin)

    def test_discovery_director_guide_and_enforcement_vs_operating_rule_precision(self):
        import om_admin_capabilities as caps

        desc = caps.BY_ID['dev.release.install'].describe()
        summary = desc['summary'].lower()
        readback = desc['readback'].lower()
        note = desc['note'].lower()
        for phrase in ('candidate sha', 'ship it', 'exact checked merged sha', 'no check overrides or implicit latest',
                       'global release/transaction records alone do not settle a lost ship result'):
            self.assertIn(phrase, summary)
        self.assertIn('global release/transaction records alone do not settle a lost ship result', readback)
        for phrase in ('authority.card', 'authority.request', 'om-govr', 'override_failed_checks', 'omitted sha',
                       'global release/transaction records alone do not settle a lost ship result'):
            self.assertIn(phrase, note)
        self.assertEqual(set(desc['inputs']), {'sha', 'plan_digest', 'override_failed_checks', 'consequence'})

        director = self._flat('kit/templates/roles/director.md')
        roles = self._flat('docs/agents/ROLES.md')
        maintain = self._flat('docs/run/MAINTAIN.md')
        admin = self._flat('docs/run/ADMIN.md')
        security = self._flat('docs/secure/SECURITY.md')

        for name, text in (('kit/templates/roles/director.md', director), ('docs/agents/ROLES.md', roles)):
            with self.subTest(confirm_list=name):
                self.assertIn('om_decisions.CONFIRM', text)
                self.assertIn('switching a role', text)
                self.assertIn('`model`, `effort` or `agent`', text)
                self.assertIn('dev.release.install', text)

        self.assertIn('`dev.release.install` requires a `Ship it` / `Decline` confirmation card (`oq-…`) sealing the full '
                      'candidate SHA and approved `main` base.', maintain)
        self.assertIn('An install-only reissue also seals the exact merged `main` SHA.', maintain)
        self.assertNotIn('Use the active os handover reference', maintain)
        self.assertIn('global release/transaction records alone do not settle a lost ship result', admin.lower())

        for name, text in (('docs/run/ADMIN.md', admin), ('docs/secure/SECURITY.md', security),
                           ('docs/run/MAINTAIN.md', maintain), ('docs/agents/ROLES.md', roles)):
            with self.subTest(enforcement_rule=name):
                if name == 'docs/run/MAINTAIN.md':
                    self.assertIn('Agents must use `dev.release.install` for post-merge `main` dev installs', text)
                else:
                    self.assertIn('operating rule', text.lower())
                self.assertIn('exact protected checkout copy', text.lower())
                self.assertIn('`host admin` SSH principal guard', text)


class PublishedReleaseShipInstallTests(ShipInstallCase):
    """End-to-end regressions for published-release ship cards on squash-merged main (#166)."""

    def setUp(self):
        super().setUp()
        import tarfile
        import om_install as inst
        from omctl import cli as dev_cli

        self.src_repo = self.tmp / 'release-src'
        files = {
            'kit/lib/om_install.py': 'DOCKER_FREE_DEV_KIT = True\n',
            'kit/bin/omctl': '# fixture\n',
            'kit/lib/om_release.py': "INSTALL_LAYOUT = 'om'\nLOCKED_RELEASE_BASE = True\n",
            'AGENTS.md': 'policy\n',
            'tools/verify-release.py': 'raise RuntimeError("never run this")\n',
        }
        files.update({'docs/' + name: 'policy\n' for name in inst._inventory.RUNTIME_POLICY_DOCUMENTS})
        support.git_repo(self.src_repo, files)
        (self.src_repo / 'kit/bin/omctl').write_text('# squash release 0.6.634\n')
        _git(self.src_repo, 'add', 'kit/bin/omctl')
        _git(self.src_repo, 'commit', '-q', '-m', 'Squash merge release 0.6.634 (#166)')
        self.squash_sha = _git(self.src_repo, 'rev-parse', 'HEAD')
        # Prove the release commit has a single parent (squash merge, never a two-parent merge).
        self.assertEqual(len(_git(self.src_repo, 'rev-list', '--parents', '-n', '1', self.squash_sha).split()), 2)
        (self.src_repo / 'README.md').write_text('newer commit on main after release\n')
        _git(self.src_repo, 'add', 'README.md')
        _git(self.src_repo, 'commit', '-q', '-m', 'Newer commit on main after v0.6.634')
        self.newer_main_sha = _git(self.src_repo, 'rev-parse', 'HEAD')
        self.assertNotEqual(self.squash_sha, self.newer_main_sha)

        self.tag = 'v0.6.634'
        self.archive = self.tmp / 'os-0.6.634.tar.gz'
        built = support.tool('build-release').build_archive(self.src_repo, self.squash_sha, '0.6.634', self.archive)
        self.data = self.archive.read_bytes()
        self.archive_sha256 = built['sha256']
        self.release_tree = built['tree']
        with tarfile.open(fileobj=io.BytesIO(self.data), mode='r:gz') as tar:
            self.manifest_digest = hashlib.sha256(tar.extractfile('os-0.6.634/SHA256SUMS').read()).hexdigest()
        self.asset = {'name': self.archive.name, 'state': 'uploaded', 'digest': 'sha256:' + self.archive_sha256}
        self.release_row = {'tag_name': self.tag, 'draft': False, 'prerelease': True, 'assets': [self.asset]}
        self.tag_ref = {'ref': 'refs/tags/' + self.tag, 'object': {'type': 'commit', 'sha': self.squash_sha}}
        self.main_ref_sha = self.newer_main_sha
        self.compare_reply = {
            'status': 'behind', 'ahead_by': 0, 'behind_by': 1,
            'base_commit': {'sha': self.newer_main_sha},
            'merge_base_commit': {'sha': self.squash_sha},
        }
        self.proof = {'verificationResult': {'statement': {'subject': [
            {'name': self.archive.name, 'digest': {'sha256': self.archive_sha256}}]}}}
        self.attested = True
        self.checked_commits = []
        self.installed = {'version': '0.6.633', 'commit': self.base_sha, 'tree': self.base_tree,
                          'manifest_digest': 'a' * 64}
        var_dir = self.tmp / 'var'
        (var_dir / 'admin').mkdir(parents=True)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.multiple(om_kit, VAR=var_dir, PROTECTED=self.tmp / 'protected',
                                           PROTECTED_OWNER=os.getuid(), INSTALLED=self.tmp / 'installed'))
        stack.enter_context(patch.object(om_kit, 'installed_release', lambda: {
            'state': 'ok', 'version': self.installed['version'], 'source_commit': self.installed['commit'],
            'source_tree': self.installed['tree'], 'manifest_digest': self.installed['manifest_digest'],
        }))
        stack.enter_context(patch.object(dev, 'installed_identity', lambda: {
            'version': self.installed['version'], 'commit': self.installed['commit'], 'tree': self.installed['tree'],
        }))
        stack.enter_context(patch.object(om_kit, 'source_root', side_effect=AssertionError('release host must not touch checkout')))
        stack.enter_context(patch.object(om_kit, '_reader_root', return_value=True))
        stack.enter_context(patch.object(om_kit, '_run_bytes', side_effect=self._fake_net))
        stack.enter_context(patch.object(inst, 'installed_manifest', return_value={}))
        stack.enter_context(patch.object(dev_cli, 'detect_role', return_value='dev'))
        stack.enter_context(patch.object(dev, 'commit_checks', side_effect=self._fake_checks))

    def _fake_checks(self, sha):
        self.checked_commits.append(sha)
        return copy.deepcopy(self.checks)

    def _fake_net(self, argv, data, timeout):
        if '/usr/bin/curl' in argv:
            url = argv[-1]
            prefix = f'https://api.github.com/repos/{OS_REPO}/'
            if url == f'https://github.com/{OS_REPO}/releases/download/{self.tag}/{self.archive.name}':
                return subprocess.CompletedProcess(argv, 0, self.data)
            if url.startswith(prefix + 'compare/'):
                return subprocess.CompletedProcess(argv, 0, json.dumps(self.compare_reply).encode())
            main_ref = {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': self.main_ref_sha}}
            result = {
                prefix + 'releases?per_page=100&page=1': [self.release_row],
                prefix + 'releases/tags/' + self.tag: self.release_row,
                prefix + 'git/ref/heads/main': main_ref,
                prefix + 'git/ref/tags/' + self.tag: self.tag_ref,
            }[url]
            return subprocess.CompletedProcess(argv, 0, json.dumps(result).encode())
        return subprocess.CompletedProcess(argv, 0 if self.attested else 1, json.dumps([self.proof]).encode())

    def test_published_release_card_end_to_end_from_proposal_to_install_and_second_use_refusal(self):
        # 1. Propose card for a squash-merged release whose commit is behind main's tip.
        reply = self.ship_propose(self.squash_sha, client_ref='ship-06634', reason='Install published OS 0.6.634.')
        self.assertEqual(reply['state'], 'waiting_card')
        row = self.requests.get(reply['card'])
        expected_binding = {
            'repo': OS_REPO, 'tag': self.tag, 'commit': self.squash_sha,
            'archive_sha256': self.archive_sha256, 'manifest_digest': self.manifest_digest,
        }
        self.assertEqual(row['decision']['binding'], expected_binding)
        # Owner sees plain wording: published release, version, short commit, archive & manifest.
        for piece in ('published', '0.6.634', self.tag, self.squash_sha[:12], self.archive_sha256, self.manifest_digest):
            self.assertIn(piece, row['question'])
        shown = self.shown(row['id'])
        rendered = relay.Relay._owner_text(shown)
        for piece in ('0.6.634', self.squash_sha[:12], 'published'):
            self.assertIn(piece.lower(), rendered.lower())
        live = om_status._live_owner_card(shown, self.store.state()['epoch'], self.now + 1)
        self.assertEqual((live['kind'], live['options']), ('question', ['Ship it', 'Decline']))

        # 2. Tap Ship it -> notice mentions published release and grants no effect on tap.
        answered = self.tap(shown, option=0)
        delivered = self.deliver(answered['id'])
        self.assertEqual((delivered['state'], delivered['answer']), ('delivered', 'Ship it'))
        self.assertIn('Nothing ran yet', self.native.sent[-1][1])
        self.assertIn(self.tag, self.native.sent[-1][1])
        self.assertEqual(self.card_ops(), [])

        # 3. Director requests install -> every plan/replan checks exact squash_sha (never newer main), card spends once.
        self.checked_commits.clear()
        admitted = self.ship_install(row['id'], self.squash_sha, client_ref='install-06634')
        self.assertTrue(self.checked_commits)
        self.assertEqual(set(self.checked_commits), {self.squash_sha})
        op_id = admitted['op']['id']
        op = self.store.read(op_id)
        self.assertEqual(op['state'], 'running')
        self.assertEqual(op['plan']['facts']['ship'], expected_binding)

        # 4. Credential delivery validates published-release ship_card and launcher proof.
        raw_instr = cred.deliver(op['steps'][0]['unit'], 'step', self.store)
        instr = json.loads(raw_instr.decode())
        self.assertEqual(instr['facts']['ship'], expected_binding)

        # 5. Root executor verifies release archive + attestation + manifest, claims verifying & dispatching, reaches _run.
        folder = self.tmp / 'govr-state' / (op_id[3:] + '-1')
        folder.mkdir(parents=True)
        ran = []
        tx = {'status': 'complete', 'source_sha': self.squash_sha[:12], 'source_commit': self.squash_sha,
              'to_version': '0.6.634', 'manifest_sha256': self.manifest_digest,
              'started_at': _iso_utc(self.now + 5)}

        def fake_apply(argv, *, env, **kwargs):
            step_now = self.store.read(op_id)['steps'][0]
            self.assertTrue(step_now.get('verifying'))
            self.assertTrue(step_now.get('dispatching'))
            ran.append((list(argv), env['OM_KIT_SOURCE']))
            self.installed.update(version='0.6.634', commit=self.squash_sha, tree=self.release_tree,
                                  manifest_digest=self.manifest_digest)
            return subprocess.CompletedProcess(argv, 0)

        with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential', return_value=raw_instr), \
                patch.object(st, 'Store', return_value=self.store), \
                patch.object(dev, '_run', side_effect=fake_apply), \
                patch.object(dev, '_transaction', return_value=tx), \
                patch.object(dev, '_timeout', return_value=30), \
                patch.dict(os.environ, {'STATE_DIRECTORY': str(folder)}), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = executor.main([op_id, '1'])
        self.assertEqual(rc, 0, (folder / 'result.json').read_text() if (folder / 'result.json').exists() else '')
        self.assertEqual(len(ran), 1)

        # 6. Second use of the same card: another SHA refuses card_changed; exact retry is read-only duplicate.
        with self.assertRaises(adm.Refusal) as second_err:
            self.ship_install(row['id'], self.newer_main_sha, client_ref='second-sha')
        self.assertEqual(second_err.exception.code, 'card_changed')
        retry = self.ship_install(row['id'], self.squash_sha, client_ref='retry-same-sha')
        self.assertEqual((retry['duplicate'], retry['op']['id']), (True, op_id))

    def test_published_release_card_refuses_off_main_tampered_moved_tag_old_format_stop_and_failing_checks(self):
        # Commit outside main refused at proposal.
        self.compare_reply = {
            'status': 'diverged', 'ahead_by': 1, 'behind_by': 1,
            'base_commit': {'sha': self.newer_main_sha}, 'merge_base_commit': {'sha': 'd' * 40},
        }
        with self.assertRaisesRegex(adm.Refusal, "not on GitHub's main"):
            self.ship_propose(self.squash_sha, client_ref='off-main')

        # Restore on-main compare and create an approved published-release card.
        self.compare_reply = {
            'status': 'behind', 'ahead_by': 0, 'behind_by': 1,
            'base_commit': {'sha': self.newer_main_sha}, 'merge_base_commit': {'sha': self.squash_sha},
        }
        approved = self.ship_approve(self.squash_sha, client_ref='ship-refusals')

        # Commit outside main also refused at admission (e.g. force-pushed main).
        self.compare_reply = {
            'status': 'diverged', 'ahead_by': 1, 'behind_by': 1,
            'base_commit': {'sha': self.newer_main_sha}, 'merge_base_commit': {'sha': 'd' * 40},
        }
        with self.assertRaises(adm.Refusal) as off_err:
            self.ship_install(approved['id'], self.squash_sha, client_ref='refuse-off-main')
        self.assertEqual(off_err.exception.code, 'not_github_main')
        self.compare_reply = {
            'status': 'behind', 'ahead_by': 0, 'behind_by': 1,
            'base_commit': {'sha': self.newer_main_sha}, 'merge_base_commit': {'sha': self.squash_sha},
        }

        # Failing checks on exact squash commit refused.
        self.checks = {'passed': 1, 'failing': ['PR Checks'], 'pending': []}
        with self.assertRaises(adm.Refusal) as chk_err:
            self.ship_install(approved['id'], self.squash_sha, client_ref='refuse-checks')
        self.assertEqual(chk_err.exception.code, 'checks_failing')
        self.checks = {'passed': 2, 'failing': [], 'pending': []}

        # Archive changed after card -> refused, card remains unspent.
        with patch.dict(self.asset, digest='sha256:' + 'f' * 64), self.assertRaises(adm.Refusal):
            self.ship_install(approved['id'], self.squash_sha, client_ref='refuse-archive')
        self.assertNotIn('confirm_operation', self.requests.get(approved['id']))

        # Tag moved after card -> refused, card remains unspent.
        with patch.dict(self.tag_ref['object'], sha='e' * 40), self.assertRaises(adm.Refusal):
            self.ship_install(approved['id'], self.squash_sha, client_ref='refuse-tag')
        self.assertNotIn('confirm_operation', self.requests.get(approved['id']))

        # Stop refuses admission and spends nothing.
        proposer = copy.deepcopy(self.requests.get(approved['id'])['decision']['proposer'])
        self.admin.stop('fixture', f'{card_fixtures.OWNER_NAME} stopped before install')
        with self.assertRaises(adm.Refusal) as stop_err:
            self.ship_install(approved['id'], self.squash_sha, client_ref='refuse-stop')
        self.assertEqual(stop_err.exception.code, 'stopped')
        self.assertNotIn('confirm_operation', self.requests.get(approved['id']))
        self.admin.resume('fixture', f'{card_fixtures.OWNER_NAME} resumed')

        # Old checkout-format card created before update is refused clearly on a release host.
        old_decision = {
            'type': 'confirm', 'capability': decisions.SHIP_CAPABILITY,
            'args': {'sha': self.squash_sha},
            'effect': decisions.confirm_row(decisions.SHIP_CAPABILITY, {'sha': self.squash_sha})[1],
            'reason': 'Old checkout format card before update.',
            'proposer': proposer,
            'binding': {'repo': OS_REPO, 'base': self.base_sha, 'candidate': self.squash_sha},
        }
        old_row = self.requests.create(
            thread={'project': 'os', 'task': 'Director', 'route': 'standalone'},
            source={'kind': 'orca', 'observed': self.native.terminals['term_director']},
            kind='question', decision=old_decision,
            reference='confirm:dev.release.install:old0000000000000', revision='old-checkout-card',
            question='confirm', options=decisions.SHIP_OPTIONS,
            expires_in_s=decisions.SHIP_TAP_SECONDS, epoch=self.store.state()['epoch'],
        )
        old_answered = self.tap(self.shown(old_row['id']), option=0)
        self.deliver(old_answered['id'])
        with self.assertRaises(adm.Refusal) as old_err:
            self.ship_install(old_row['id'], self.squash_sha, client_ref='refuse-old-card')
        self.assertEqual(old_err.exception.code, 'ship_binding')
        self.assertIn('old checkout format', str(old_err.exception))
        self.assertNotIn('confirm_operation', self.requests.get(old_row['id']))

    def test_stored_published_release_card_does_not_block_older_reader_from_other_cards(self):
        # Create one stored published-release ship card alongside an ordinary confirmation card (dev.reboot).
        ship_id = self.ship_propose(self.squash_sha, client_ref='ship-rollback-coexist')['card']
        ship_shown = self.shown(ship_id)
        reboot_id = self.propose('dev.reboot', {}, client_ref='reboot-coexist')['card']
        reboot_shown = self.shown(reboot_id)

        real_validate = decisions.validate

        def older_validate(value):
            if (isinstance(value, dict) and value.get('capability') == decisions.SHIP_CAPABILITY
                    and isinstance(value.get('binding'), dict) and 'tag' in value['binding']):
                raise q.Refused('Malformed release ship binding.')
            return real_validate(value)

        # Simulate an older release after rollback whose decisions.validate rejects the new binding.
        with patch.object(decisions, 'validate', side_effect=older_validate):
            all_ids = {r['id'] for r in self.requests.rows()}
            self.assertTrue({ship_id, reboot_id} <= all_ids)
            # The older version still reads and projects the other open card cleanly.
            self.assertEqual(self.requests.get(reboot_id)['id'], reboot_id)
            live_reboot = om_status._live_owner_card(reboot_shown, self.store.state()['epoch'], self.now + 1)
            self.assertEqual(live_reboot['kind'], 'decision')
            with self.assertRaises(q.Refused):
                om_status._live_owner_card(ship_shown, self.store.state()['epoch'], self.now + 1)
            # Tapping and delivering the other card still succeeds; admitting the new ship card fails closed.
            self.deliver(self.tap(reboot_shown, option=0)['id'])
            self.assertIn('confirm_operation', self.requests.get(reboot_id))
            self.deliver(self.tap(ship_shown, option=0)['id'])
            with self.assertRaises(adm.Refusal) as err:
                self.ship_install(ship_id, self.squash_sha, client_ref='older-admit-new-card')
            self.assertEqual(err.exception.code, 'card_changed')

    def test_published_release_card_refuses_unmarked_legacy_layout_at_proposal_without_storing(self):
        # A pre-move published release (e.g. 0.6.634 and older) lacks INSTALL_LAYOUT = 'om' and must be
        # refused at ship-card proposal time without storing any card or operation.
        legacy_repo = self.tmp / 'legacy-release-src'
        import om_install as inst
        files = {
            'kit/lib/om_install.py': 'DOCKER_FREE_DEV_KIT = True\n',
            'kit/bin/omctl': '# fixture\n',
            'kit/lib/om_release.py': 'LOCKED_RELEASE_BASE = True\n',
            'AGENTS.md': 'policy\n',
            'tools/verify-release.py': 'raise RuntimeError("never run this")\n',
        }
        files.update({'docs/' + name: 'policy\n' for name in inst._inventory.RUNTIME_POLICY_DOCUMENTS})
        support.git_repo(legacy_repo, files)
        legacy_sha = _git(legacy_repo, 'rev-parse', 'HEAD')
        legacy_archive = self.tmp / 'os-0.6.634.tar.gz'
        built = support.tool('build-release').build_archive(legacy_repo, legacy_sha, '0.6.634', legacy_archive)
        self.archive = legacy_archive
        self.data = legacy_archive.read_bytes()
        self.archive_sha256 = built['sha256']
        self.asset = {'name': legacy_archive.name, 'state': 'uploaded', 'digest': 'sha256:' + self.archive_sha256}
        self.release_row = {'tag_name': self.tag, 'draft': False, 'prerelease': True, 'assets': [self.asset]}
        self.tag_ref = {'ref': 'refs/tags/' + self.tag, 'object': {'type': 'commit', 'sha': legacy_sha}}
        self.main_ref_sha = legacy_sha
        self.compare_reply = {
            'status': 'identical', 'ahead_by': 0, 'behind_by': 0,
            'base_commit': {'sha': legacy_sha}, 'merge_base_commit': {'sha': legacy_sha},
        }
        self.proof = {'verificationResult': {'statement': {'subject': [
            {'name': legacy_archive.name, 'digest': {'sha256': self.archive_sha256}}]}}}
        with self.assertRaisesRegex(adm.Refusal, 'Incompatible OS layout'):
            self.ship_propose(legacy_sha, client_ref='ship-legacy-unmarked')
        self.assertEqual(self.requests.rows(), [])
        self.assertEqual(self.card_ops(), [])


if __name__ == '__main__':
    unittest.main()
