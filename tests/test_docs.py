"""Documentation is a product surface: an agent reads it before it acts.

These run the two guidance tools in process, so `bash tests/run.sh` catches
drift the same way CI does, and check that the reference block really is
derived from the registry rather than hand-maintained beside it.
"""
from contextlib import redirect_stdout
from html.parser import HTMLParser
from xml.etree import ElementTree

import ast
import io
import json
import pathlib
import re
import unittest

from unittest.mock import patch

import support
from support import ROOT, RETIRED_COMMANDS, tool
from om_delivery_policy import read_policy
from omctl import cli, live, registry

GUIDANCE = tool('check-command-guidance')
REFERENCE = tool('render-command-reference')
WORKFLOW = tool('render-workflow')
MODEL_STRATEGY = tool('render-model-strategy')


class GitHubMetadataGuidanceTests(unittest.TestCase):
    PRIORITY_RULE = (
        "Priority orders free slots and cut order only. It never parks, holds, pauses or "
        "preempts lower-ranked work. Rank 1 = `priority:now`, rank 2 = `priority:next`, "
        "the rest = `priority:later`. A full cap still makes new ordinary work wait for a "
        "free slot. The Director sets ranks only from j3w1's words, and an \"only X\" relay "
        "is never a hold unless he says hold."
    )

    def test_priority_rule_is_verbatim_in_roles(self):
        guide = (ROOT / 'docs/agents/ROLES.md').read_text()
        section = guide.split('\n## Owner defaults\n', 1)[1].split('\n## ', 1)[0]
        self.assertIn(f'\n> {self.PRIORITY_RULE}\n', section)

    def test_owner_defaults_keeps_review_pass_rule_beside_priority_rule(self):
        rule = (
            "Work that already passed review keeps its pass when a rule changes, unless the rule fixes "
            "a safety, money or data risk. Unfinished work adapts. Old work is only discarded or "
            "reshaped on j3w1's card."
        )
        guide = (ROOT / 'docs/agents/ROLES.md').read_text()
        section = guide.split('\n## Owner defaults\n\n', 1)[1]
        priority_rule, review_rule, _ = section.split('\n\n', 2)
        self.assertEqual((priority_rule, review_rule), (f'> {self.PRIORITY_RULE}', f'> {rule}'))

    def test_priority_queue_label_table_matches_readers(self):
        import om_priority
        import om_resume_stopped
        import om_start_ready

        roles = (ROOT / 'docs/agents/ROLES.md').read_text()
        lead = (ROOT / 'kit/templates/roles/lead.md').read_text()
        rule = next(line for line in roles.splitlines() if line.startswith('> Priority orders free slots'))
        documented = re.findall(r'`(priority:[a-z]+)`', rule)
        documented += re.findall(r'Do not create or assign the `([a-z]+)` label', lead)
        documented += re.findall(r'^- `(on-hold:[a-z0-9]+)`', roles, re.M)
        expected = {
            om_start_ready.READY_LABEL,
            om_start_ready.HOLD_LABEL,
            om_resume_stopped.sr.HOLD_LABEL,
            *om_priority.LABELS,
        }
        self.assertCountEqual(documented, expected)

    def test_wait_label_rules_documented_in_roles(self):
        guide = (ROOT / 'docs/agents/ROLES.md').read_text()
        for token in ('wait:date', 'wait:upstream', 'wait:event', 'on-hold:j3w1',
                      'Owner', 'Waits on', 'Check', 'Recheck', 'gh issue edit'):
            self.assertIn(token, guide)

    def test_guides_and_code_do_not_point_to_the_retired_metadata_writer(self):
        retired = re.compile(r'demo-app[.]md|object-overrides[.]yaml|CE Meta owns\b')
        paths = {ROOT / 'AGENTS.md'}
        for pattern in (*DisplayNameTests.GUIDES, 'kit/**/*.py'):
            paths.update(ROOT.glob(pattern))
        references = [
            f'{path.relative_to(ROOT)}:{number}'
            for path in sorted(paths)
            for number, line in enumerate(path.read_text().splitlines(), 1)
            if retired.search(line)
        ]
        self.assertEqual(references, [])


class DefaultChannelGuidanceTests(unittest.TestCase):
    def test_watch_guidance_states_its_events_limits_and_never_list(self):
        section = (ROOT / 'docs/run/ADMIN.md').read_text().split('**Watch**', 1)[1].split('`om-monitor.timer`', 1)[0]
        section = ' '.join(section.split())
        for phrase in ('tasks wake --at', 'tasks wake --ci-run', 'own bound Orca Run', 'no list and no cancel',
                       'watch.json', 'monitor/watch', 'orca orchestration send', 'service:om',
                       'pre-update `service:ce-dev` mails, which stay readable', 'any conclusion'):
            self.assertIn(phrase, section)
        orca = ' '.join((ROOT / 'docs/agents/ORCA.md').read_text().split())
        for phrase in ('omctl tasks wake --at TIME', 'omctl tasks wake --ci-run ID', 'watch.json',
                       'orca orchestration send', 'service:om', 'service:ce-dev` mails stay readable'):
            self.assertIn(phrase, orca)
        commands = ' '.join((ROOT / 'docs/reference/COMMANDS.md').read_text().split())
        for phrase in ('service:om', 'watch.json', 'any conclusion'):
            self.assertIn(phrase, commands)
        for role in ('coordinator', 'lead', 'director'):     # agents learn the command where they start
            self.assertIn('`omctl tasks wake --at TIME` or `--ci-run ID`',
                          ' '.join((ROOT / 'kit/templates/roles' / (role + '.md')).read_text().split()))

    def test_the_owner_hermes_guide_and_module_overview_preserve_ui_only_confirmation(self):
        guide = (ROOT / 'docs/run/ADMIN.md').read_text()
        section = guide.split('- **A Default change**', 1)[1].split('**Files.**', 1)[0]
        overview = ast.get_docstring(ast.parse((ROOT / 'kit/lib/om_admin_fam_owner.py').read_text()))
        for text, expiry in ((section, '15 minutes'), (overview, '15-minute')):
            text = ' '.join(text.split())
            for phrase in ('actual channels', 'Passwords page', expiry, 'plaintext', 'old', 'new',
                           'rate_limited', 'no UI fallback'):
                self.assertIn(phrase, text)
            self.assertNotIn('Default without this message', text)
            self.assertNotIn("the owner confirms in CE's Telegram message, OD14", text)
        self.assertIn('authenticated private-UI confirmation', ' '.join(section.split()))
        self.assertIn('keeps both passwords out of agent chat', ' '.join(section.split()))
        self.assertIn('keeps both passwords out of agent chat', ' '.join(overview.split()))
        self.assertIn("Only the owner's confirmation", overview)
        self.assertIn('Keep both passwords out of agent chat',
                      next(line for line in guide.splitlines() if line.startswith('| `secrets.pm.default.propose`')))

    def test_default_proposal_output_and_chat_guidance(self):
        import om_pm_cli

        guide = (ROOT / 'docs/secure/SECRETS.md').read_text().split('### Default changes', 1)[1]
        guide = ' '.join(guide.split('**What counts as a Default change', 1)[0].split())
        for phrase in ('response may contain the labelled old and new passwords in plaintext',
                       'Keep both passwords out of agent chat', 'the proposal\'s actual `channels`',
                       "the owner's bound reply", 'authenticated private-UI card'):
            self.assertIn(phrase, guide)
        self.assertIn('Keep both passwords out of agent chat', om_pm_cli.OWNER_CONFIRMATION)
        for channels, location in ((['telegram', 'ui'], 'Telegram and the private UI'),
                                   (['ui'], 'the private UI')):
            with self.subTest(channels=channels):
                proposal = {'id': 'p0123456789abcdef', 'channels': channels}
                output = om_pm_cli.proposal_text(proposal, {'label': 'Example'}, 'demo-old', 'demo-new', 0)
                self.assertIn('old (current Default): demo-old', output)
                self.assertIn('new (proposed Default): demo-new', output)
                self.assertIn('Keep both passwords out of agent chat', output)
                self.assertIn(f'OS asked the owner in {location} to confirm or decline', output)

    def test_default_proposal_guidance_names_the_protected_channels(self):
        import om_admin_capabilities
        import om_admin_fam_owner
        import om_pm_api

        proposal = om_admin_capabilities.get('secrets.pm.default.propose')
        security = (ROOT / 'docs/secure/SECURITY.md').read_text()
        security = security.split('**Password Manager values reach requesting agents.**', 1)[1].split('\n- ', 1)[0]
        for surface, guidance in (
            ('capability note', proposal.note),
            ('typed refusal', om_admin_fam_owner.WORDS['confirmation_required']),
            ('broker refusal', om_pm_api.MESSAGES['confirmation_required']),
            ('proposal docstring', om_admin_fam_owner.pm_propose.__doc__),
            ('security guide', security),
        ):
            with self.subTest(surface=surface):
                guidance = ' '.join(guidance.split())
                for phrase in ('both passwords out of agent chat',
                               'account, proposal ID and actual confirmation channels',
                               'Passwords page', 'Telegram message when delivered'):
                    self.assertIn(phrase, guidance)
                self.assertNotIn('show the owner the old and new passwords', guidance)


class LifecycleGuidanceTests(unittest.TestCase):
    def test_coordinator_uses_actionable_waits_before_parking(self):
        role = ' '.join((ROOT / 'kit/templates/roles/coordinator.md').read_text().split())
        self.assertIn('Use `parked:REASON` only when no typed action fits.', role)
        for form in ('`owner:oq-ID`', '`issue:N`', '`release:X.Y.Z`'):
            self.assertIn(form, role)

    def test_1205_coordinator_wait_rules_match_guides(self):
        coord_raw = (ROOT / 'kit/templates/roles/coordinator.md').read_text()
        coord_wait = ' '.join(coord_raw.split('Before ending an unfinished turn', 1)[1].split('\n- To be woken', 1)[0].split())
        roles_raw = (ROOT / 'docs/agents/ROLES.md').read_text()
        roles_wait = ' '.join(roles_raw.split('Coordinators mail their lead only', 1)[1].split('\n\nOrdinary cards', 1)[0].split())
        for name, text in (('coordinator.md', coord_wait), ('ROLES.md', roles_wait)):
            with self.subTest(doc=name):
                self.assertIn('`pod record --clear-wait', text)
                self.assertIn('replace superseded waits', text.lower())
                self.assertIn('never append, while preserving independent unresolved waits', text.lower())
                if name == 'coordinator.md':
                    self.assertIn('planned version number', text.lower())
                    self.assertIn('lead mail', text.lower())
                else:
                    self.assertIn('never as a substitute for a release or issue dependency wait', text.lower())
                self.assertIn('`issue:N` or `release:#N`', text)
            with self.subTest(sole_wait=name):
                self.assertIn('open unanswered lead question', text.lower())
                self.assertIn('sole wait', text.lower())

    def test_hosted_check_wake_ownership_guidance_covers_all_r1_cases(self):
        """#15 PoD 1: R1 common hosted-check wake rule in ROLES.md, linked from coordinator and lead guides."""
        roles_raw = (ROOT / 'docs/agents/ROLES.md').read_text()
        self.assertIn('<a id="hosted-check-wakes"></a>', roles_raw)
        section = ' '.join(
            roles_raw.split('<a id="hosted-check-wakes"></a>', 1)[1]
            .split('\n\n**Keep independent work moving.**', 1)[0]
            .split()
        )
        coord = ' '.join((ROOT / 'kit/templates/roles/coordinator.md').read_text().split())
        lead = ' '.join((ROOT / 'kit/templates/roles/lead.md').read_text().split())

        # Ambiguous coordinator wording replaced; both role guides reference the common rule.
        self.assertNotIn('When you start a hosted GitHub Actions run', coord)
        for name, guide in (('coordinator.md', coord), ('lead.md', lead)):
            with self.subTest(guide=name):
                self.assertIn('[hosted check wakes](/usr/local/lib/om/docs/agents/ROLES.md#hosted-check-wakes)', guide)
        self.assertIn('responsible for a merge or release check', section)
        self.assertIn('responsible for a merge or release check', lead)

        # Common rule covers identity, multiple blockers vs aggregate workflow, states, and no-polling limits.
        for phrase in (
            'workflow, repository, current SHA, run ID and attempt',
            'Read status once.',
            'several independent blockers, account for each',
            'single required aggregate workflow can cover its own jobs',
            '`omctl tasks wake --ci-run RUN_ID --repo OWNER/REPO` in the owning Run',
            'Pod note alongside the appropriate wait',
            'a `parked:` reason alone subscribes to nothing',
            '`recorded`, `waiting` (already pending) or `sending`',
            'perform the existing ownership check first',
            'clear only resolved waits (`pod record --clear-wait`)',
            'No blind re-registration, duplicate watchers, repeated timers or polling.',
        ):
            with self.subTest(common=phrase):
                self.assertIn(phrase, section)

        # Every PoD 1 scenario ends in action, verified coverage, or an explicit handoff.
        scenarios = {
            'automatic push': (
                'At push, automatic push, PR open/update, rerun, merge or takeover',
                '`omctl tasks wake --ci-run RUN_ID --repo OWNER/REPO` in the owning Run',
            ),
            'result already complete': (
                'Act on completed results immediately.',
                'On `fired`, read the result now and act on it.',
            ),
            'same-ID rerun': (
                'A same-ID rerun starts a new attempt and needs fresh verification.',
            ),
            'stale SHA': (
                'Ignore superseded results for a stale SHA.',
                'reconcile all pending results for the current head',
            ),
            'missing run': (
                'If a run is not visible yet (missing run), use one existing timed wake (`omctl tasks wake --at TIME`) for a bounded discovery retry.',
                'unresolved discovery, recheck the head and result once.',
                'ask the lead to take responsibility for the uncovered check through the existing question and reply path (`--type question`)',
            ),
            'full slots': (
                'full slots (four waiting wakes per Run)',
                'recheck the head and result once.',
                'ask the lead to take responsibility for the uncovered check through the existing question and reply path (`--type question`)',
            ),
            'dropped wake': (
                'On refusal, `dropped` state',
                'recheck the head and result once.',
                'the lead verifies coverage or escalates the concrete blocker through its existing route.',
            ),
            'changed Run': (
                'Recheck coverage after a handoff or takeover: mail sent to the former Run does not cover the successor',
                'a changed Run must verify status and register its own wake for any still-pending blocker.',
            ),
        }
        for scenario, phrases in scenarios.items():
            for phrase in phrases:
                with self.subTest(scenario=scenario, phrase=phrase):
                    self.assertIn(phrase, section)

    def test_independent_work_continuation_guidance_and_walkthrough_r2(self):
        """#15 PoD 2: R2 keeps independent work moving without weakening dependencies, proof or holds."""
        roles_raw = (ROOT / 'docs/agents/ROLES.md').read_text()
        section = ' '.join(
            roles_raw.split('**Keep independent work moving.**', 1)[1]
            .split('\n\nOrdinary cards', 1)[0]
            .split()
        )
        coord = ' '.join((ROOT / 'kit/templates/roles/coordinator.md').read_text().split())
        lead = ' '.join((ROOT / 'kit/templates/roles/lead.md').read_text().split())

        # Common rule in ROLES.md and references in both role guides.
        for phrase in (
            'Distinguish work that requires upstream code from a restriction on eventual merge',
            'wait for code dependencies to merge before starting work',
            'independent preparation, eligible work and reviews whose prerequisites are already satisfied',
            'pod status --all --json',
            'start eligible independent work within capacity or record the concrete blocker',
            'a blocked merge stays blocked',
            'a genuinely dependent job stays waiting on upstream code',
            'a review missing required test proof stays blocked',
            'a release decision remains held',
            'Preserve focused test proof before review, independent review, required green checks, approved bases and existing merge authority',
            'never promise an earlier review when its prerequisites are missing',
        ):
            with self.subTest(roles=phrase):
                self.assertIn(phrase, section)

        for phrase in (
            'distinguish work that requires upstream code',
            'restriction on eventual merge',
            'independent preparation, eligible work and reviews whose prerequisites are already satisfied',
            'never promise an earlier review when its prerequisites are missing',
        ):
            with self.subTest(coordinator=phrase):
                self.assertIn(phrase, coord)

        self.assertIn('Watch mails you what stands still, what is finished but open, and what nobody owns. '
                      'Act on each line in the same turn.', lead)

        # Walkthrough: one blocked merge, one genuinely dependent job, one independent job,
        # one review missing test proof, and one held release decision -> only eligible work starts.
        queue = [
            {'id': 'job-blocked-merge', 'kind': 'merge', 'blocked_merge': True, 'needs_upstream_code': False, 'test_proof': True, 'release_held': False},
            {'id': 'job-dependent', 'kind': 'work', 'blocked_merge': False, 'needs_upstream_code': True, 'test_proof': True, 'release_held': False},
            {'id': 'job-independent', 'kind': 'work', 'blocked_merge': False, 'needs_upstream_code': False, 'test_proof': True, 'release_held': False},
            {'id': 'review-no-proof', 'kind': 'review', 'blocked_merge': False, 'needs_upstream_code': False, 'test_proof': False, 'release_held': False},
            {'id': 'release-decision', 'kind': 'release', 'blocked_merge': False, 'needs_upstream_code': False, 'test_proof': True, 'release_held': True},
        ]

        def eligible_to_start(item):
            if item['blocked_merge'] or item['needs_upstream_code'] or item['release_held']:
                return False
            if item['kind'] == 'review' and not item['test_proof']:
                return False
            return True

        started = [item['id'] for item in queue if eligible_to_start(item)]
        self.assertEqual(started, ['job-independent'])

    def test_coordinator_role_does_not_request_progress_or_first_turn_mail(self):
        role = ' '.join((ROOT / 'kit/templates/roles/coordinator.md').read_text().lower().split())
        request = re.search(
            r'first turn, mail (?:your|the) lead|report to the lead only: your ten lines|'
            r'(?:mail|send|report) (?:your |the )?lead (?:regular |routine )?(?:progress|status) updates',
            role,
        )
        self.assertIsNone(request, 'The coordinator role still asks for routine lead mail.')

    def test_manual_public_starts_and_merged_dependencies_in_the_role_guides(self):
        lead = ' '.join((ROOT / 'kit/templates/roles/lead.md').read_text().split())
        self.assertIn('Start each public repository job by hand. Record dependencies and holds.', lead)
        self.assertIn('Do not create or assign the `ready` label.', lead)
        self.assertIn('Wait for code dependencies to merge before starting work.', lead)
        coord = ' '.join((ROOT / 'kit/templates/roles/coordinator.md').read_text().split())
        self.assertIn('Wait for a code dependency to merge before starting work.', coord)

    def test_reconcile_documents_the_direct_role_command_and_ignored_reference(self):
        admin = (ROOT / 'docs/run/ADMIN.md').read_text()
        for role in ('director', 'lead PROJECT'):
            self.assertIn(f'sudo omctl tasks roles {role} reconcile apply --json', admin)
        self.assertIn('`--client-ref` but does not use it', admin)
        self.assertNotRegex(admin, r'tasks roles [^\n]+ --client-ref')

    def test_retirement_guides_disclose_possible_live_closure(self):
        for path in ('docs/run/ADMIN.md', 'docs/agents/ROLES.md', 'kit/templates/roles/director.md'):
            guide = ' '.join((ROOT / path).read_text().split())
            self.assertIn('A retire card can end the running session', guide)
            self.assertIn('requests its closure before marking the role retired', guide)
            self.assertNotIn('a retire card works only after', guide)

    def test_settlement_guides_agree_with_the_card_preview_action(self):
        for name in ('run/ADMIN', 'agents/ROLES', 'run/MAINTAIN', 'secure/SECURITY'):
            with self.subTest(guide=name):
                guide = ' '.join((ROOT / f'docs/{name}.md').read_text().split())
                self.assertIn('`resolve_without_role`', guide)
                self.assertRegex(guide, r'(?:without restoring|nor restores) a role')
                self.assertNotIn('settlement that restores a role', guide)
        for path in ('docs/run/ADMIN.md', 'docs/secure/SECURITY.md', 'kit/templates/roles/director.md'):
            with self.subTest(path=path):
                guide = ' '.join((ROOT / path).read_text().split())
                self.assertRegex(guide, r'`resolve_without_role`[^.]*`ordinary_unknown`[^.]*`cancelled_or_advanced`')
                self.assertNotRegex(guide, r'(?:an|of an) ordinary unknown outcome')


class PolicyHomeTests(unittest.TestCase):
    ROLE_HOME = 'docs/agents/ROLES.md'
    GUIDES = ('kit/templates/hermes-seed/skills/ce-operator/SKILL.md',
              'kit/templates/roles/lead.md', 'kit/templates/roles/director.md')
    RETIRED = ('references/decision-48.md', 'references/director.md',
               'references/project-lead.md', 'references/operator-operations.md',
               'references/formatting.md', 'routines/om-brief.md',
               'routines/dev-summary.md', 'routines/ci-investigation.md')

    def test_default_director_and_lead_routes_match_the_owner_contract(self):
        import om_roles_thin as om_roles
        home = (ROOT / self.ROLE_HOME).read_text()
        section = home.split('## Roles and fixed routes\n', 1)[1].split('\n## ', 1)[0]
        cells = {parts[1].strip(): parts[2].strip()
                 for line in section.splitlines() if line.startswith('| ')
                 for parts in [line.split('|')]}
        seed = MODEL_STRATEGY.load_seeded_profiles()
        self.assertEqual(MODEL_STRATEGY.updated_roles(home, seed), home)
        self.assertEqual(cells['Director'], '`opus/med`')
        self.assertEqual(cells['Repository lead'], '`opus/med` (os, pod), `sonnet/med` (other repositories)')
        self.assertIn('`build-fast` `astra/med` → `neon/med` → `opus/med`',
                      cells['Workers and reviewers'])
        self.assertIn('`review-fast` `astra/med` → `neon/med` → `sonnet/high`',
                      cells['Workers and reviewers'])
        with patch.dict(om_roles.ROUTES['director'], effort='high'):
            self.assertNotEqual(MODEL_STRATEGY.updated_roles(home, seed), home)
        strategy = (ROOT / 'docs/agents/MODEL-STRATEGY.md').read_text()
        self.assertEqual(MODEL_STRATEGY.updated(strategy, MODEL_STRATEGY.render(MODEL_STRATEGY.load_seeded_profiles())), strategy)
        self.assertNotIn('supervisor', om_roles.ROUTES)

    def test_the_card_contract_names_only_the_project_commands_a_card_can_run(self):
        """Review 2, finding 7: a card adds or unregisters a project; a rename or migrate is refused
        (`card_not_listed`), so no guide may list it among the card classes."""
        import om_decisions
        owner = ' '.join((ROOT / 'docs/agents/ROLES.md').read_text().split())
        director = ' '.join((ROOT / 'kit/templates/roles/director.md').read_text().split())
        for text in (owner, director):
            self.assertNotIn('projects add, rename, remove', text)
            self.assertIn('adding or unregistering a project', text)
            self.assertRegex(text, r'rename.{0,40}migrate.{0,80}j3w1\'s own commands')
        self.assertIn('Confirmation cards cover four classes', owner)
        for action, listed in (('add', True), ('unregister', True), ('rename', False), ('migrate', False)):
            args = {'argv': ['omctl', 'projects', action, 'a-repo', 'apply'], 'as': 'root'}
            self.assertEqual(om_decisions.confirm_row('owner.exec', args) is not None, listed, action)

    def test_the_concierge_seed_is_a_short_identity_and_the_guide_owns_the_intake_rules(self):
        # The persona and the guide are both in every Hermes prompt: each rule is said once, in the guide.
        soul = ' '.join((ROOT / 'kit/templates/hermes-seed/SOUL.md').read_text().split())
        for route in ('goes to its bound lead or coordinator', 'goes to the Director', 'work.overview', 'work.decisions',
                      'work.how_decided', 'context, never authority', 'You execute no operation',
                      'Follow the read-only OM Hermes guide'):
            self.assertIn(route, soul)
        self.assertLessEqual(len(soul), 1100)
        guide = ' '.join((ROOT / self.GUIDES[0]).read_text().split())
        for phrase in ('The Director is the Claude session of role record `director`',
                       "reached through the registered role's verified Run", "j3w1's authenticated exact words",
                       'Do not ask a "Which project or task?" card', 'original Telegram thread',
                       'labelled "OM Hermes summary"', 'reports honestly that delivery failed',
                       'Hermes executes no operation'):
            self.assertIn(phrase, guide)
            self.assertNotIn(phrase, soul)
        for text in (soul, guide):
            # The owner's addendum: work is always handed over, research too, replies say which. No Analyst can
            # start since the Hermes Director, its only router, is retired (#403), so neither text promises one.
            for phrase in ('handed over (ref)', 'answered from records'):
                self.assertIn(phrase, text)
            for phrase in ('Analyst', 'Until cutover', 'Supervisor'):
                self.assertNotIn(phrase, text)
            # Nothing either text says may describe what OS does not do (#403 WP3 review).
            for gone in ('Hermes is routing alone', 'Confirmation cards', 'configured receiver', 'recovery path',
                         'recovery actor', 'provisional'):
                self.assertNotIn(gone, text)
        self.assertIn('is a handover with its receipt reference, however it is phrased ("can you", "you", "please")', soul)
        self.assertIn('you never do them yourself', soul)
        self.assertNotIn('research, writing', soul.lower())

    def test_role_rules_have_one_home_and_entry_guides_only_link(self):
        home = (ROOT / self.ROLE_HOME).read_text()
        rules = {
            'Roles and fixed routes': ('MODEL-STRATEGY.md', '| Analyst |', 'Pod delivery'),
            'OM Hermes intake and direct routing': ('Hermes runs nothing', 'exact words', 'urgency'),
            'Completion and evidence-led cleanup': ('never an owner cleanup question', 'without backups or archives',
                                                    'Ordinary protections only', 'Role worktrees remain reserved',
                                                    'It verifies that Pod closed its merged objective and that no other job still holds the folder.',
                                                    'remote branches on GitHub'),
            'Work board and honest observations': ('provider UUID/locator', 'never operation authority'),
            'Disclosed Orca tokens': ('not a security incident', 'normal restarts'),
            'Consent and yolo': ('Agents can never set, widen or renew the default',
                                 'release-relay or session authority', 'merge_authorization',
                                 'coordinator or lead authorizes the merge for every repository',
                                 'after an independent review passes under [MODEL-STRATEGY.md](MODEL-STRATEGY.md) and the checks are green. Tell j3w1 after the merge.'),
            'Stop, pause and resume': ('`/om_resume` is removed', 'not implemented by D1'),
            'Names and presentation': ('A name never repeats', 'reserved'),
            'Owner-facing format': ('Every message to j3w1 from any seat starts with an emoji and a bold headline',
                                    'short parts separated by blank lines', 'one option per line', 'twelve'),
        }
        for heading, phrases in rules.items():
            with self.subTest(heading=heading):
                self.assertEqual(home.count('# ' + heading), 1)
                for phrase in phrases:
                    self.assertIn(phrase, ' '.join(home.split()))
        for rel in self.GUIDES:
            text = (ROOT / rel).read_text()
            with self.subTest(guide=rel):
                self.assertIn('docs/agents/ROLES.md', text)
                self.assertIn('docs/run/ADMIN.md', text)
                self.assertLessEqual(len(text.splitlines()), 48 if rel == 'kit/templates/roles/lead.md' else 40)
                for heading in rules:
                    self.assertNotIn('# ' + heading, text)
                for repeated in ('gpt-6.1-sol', 'gpt-6.2-sol', 'claude-opus-5-5', '/os_stop', '/om_resume',
                                 'DRAINED', 'REPLACE', 'preserve_and_remove'):
                    self.assertNotIn(repeated, text)

    def test_a_disclosed_orca_token_is_not_a_security_incident_in_every_home(self):
        """#242 keeps disclosed Orca token handling consistent in all three policy homes."""
        for rel in ('docs/agents/ROLES.md', 'docs/secure/SECURITY.md', 'kit/templates/AGENTS.md'):
            with self.subTest(home=rel):
                text = (ROOT / rel).read_text()
                normalized = ' '.join(text.split())
                phrases = ('disclosed Orca token', 'agent hook token', 'launch tokens',
                               "Orca's other local tokens on this host", 'not a security incident',
                               'when to rotate it', 'Orca restart for it',
                               'Orca replaces these tokens on its normal restarts',
                               'Every other secret', 'keeps its current handling')
                if rel == 'kit/templates/AGENTS.md':
                    phrases = ('Disclosed Orca tokens', 'hook, launch and other local tokens', 'are not incidents',
                               'do not stop work', 'raise an incident', 'ask about rotation', 'schedule a restart',
                               'normal Orca restarts replace them', 'All other secrets', 'keep their handling')
                for phrase in phrases:
                    self.assertIn(phrase, normalized)
                self.assertRegex(normalized, r'\bstops? work\b')
                self.assertRegex(normalized, r'\braises? an incident\b')
                if rel in ('kit/templates/AGENTS.md', 'docs/secure/SECURITY.md'):
                    for phrase in ('bot tokens', 'Password Manager entries'):
                        self.assertIn(phrase, normalized)
                if rel == 'kit/templates/AGENTS.md':
                    never_print = ('Never print tokens, private keys, pairing invites, '
                                   '.env contents or license keys.')
                    lines = text.splitlines()
                    self.assertEqual(lines.count(never_print), 1)
                    self.assertTrue(lines[lines.index(never_print) + 1].startswith('Disclosed Orca tokens'))

    def test_superseded_active_operator_authority_is_deleted(self):
        active = ROOT / 'kit/templates/hermes-seed/skills/ce-operator'
        self.assertEqual([p.relative_to(active).as_posix() for p in active.rglob('*') if p.is_file()],
                         ['SKILL.md'])
        for rel in self.RETIRED:
            self.assertFalse((active / rel).exists(), rel)
        for rel in self.GUIDES + ('docs/agents/HERMES.md', 'docs/run/ADMIN.md', 'kit/templates/AGENTS.md'):
            text = (ROOT / rel).read_text()
            for old in ('Hermes may call typed operations directly', 'the OM Hermes may call it',
                        'unique material uses the existing owner question',
                        'Hermes starts an objective', 'Hermes runs `admin_stop`'):
                self.assertNotIn(old, text, rel)

    def test_hermes_runtime_links_operation_and_decision_homes(self):
        runtime = (ROOT / 'docs/agents/HERMES.md').read_text()
        for heading in ('Set it up', 'Telegram', 'Updates', 'Controls', 'Preservation and restore',
                        'Administrator mode: protected environment and relay'):
            self.assertIn('## ' + heading, runtime)
        for old in ('## Your administrator', '## Editing and handing off', '### GitHub',
                    '- **A Default password change.**'):
            self.assertNotIn(old, runtime)
        for link in ('ROLES.md', '../run/ADMIN.md'):
            self.assertIn('](' + link, runtime)
        self.assertIn('compatibility names', runtime)
        self.assertNotIn('hermes-seed/history', runtime)
        self.assertIn('no new Hermes investigator', runtime)

    def test_required_review_basis_has_one_home_and_review_brief_pointer(self):
        roles = (ROOT / self.ROLE_HOME).read_text()
        defaults = roles.split('## Owner defaults\n', 1)[1].split('\n## ', 1)[0]
        review = defaults.split('\n6. **Reviews run in collect mode.**', 1)[1]
        rule = ('A finding is required only if (a) an OS writer, real input or a real record on the host '
                'can produce the state, shown by a reproduction through the real writers '
                '(not a hand-crafted journal row), or (b) it can cause a vendor send, money movement, '
                'data loss or a security boundary break. A state only a hand-made or corrupted record '
                'could create, with none on the host, is advisory: recorded, not blocking. '
                'Reviewers state the basis for each required finding.')
        self.assertIn(rule, ' '.join(review.split()))
        coordinator = (ROOT / 'kit/templates/roles/coordinator.md').read_text()
        self.assertIn(
            '[required-finding basis rule](/usr/local/lib/om/docs/agents/ROLES.md#owner-defaults) in every review brief.',
            coordinator,
        )

    def test_correction_review_instructions_limit_required_findings(self):
        roles = (ROOT / self.ROLE_HOME).read_text()
        defaults = roles.split('## Owner defaults\n', 1)[1].split('\n## ', 1)[0]
        worker = (ROOT / 'kit/templates/roles/worker.md').read_text().split('## Reviewer\n', 1)[1]
        for source, text in (('owner defaults', defaults), ('reviewer instructions', worker)):
            with self.subTest(source=source):
                review = ' '.join(text.split())
                for condition in (
                    'required only when at least one of these holds',
                    'it repeats an earlier required finding that is still open',
                    'it meets the required-finding basis',
                    'Every other finding is advisory and does not fail the round.',
                    'gives `a`, `b` or the id of the earlier finding as its basis',
                ):
                    self.assertIn(condition, review)
                self.assertNotIn('it is in the corrected change itself', review)
        coordinator = ' '.join((ROOT / 'kit/templates/roles/coordinator.md').read_text().split())
        self.assertIn('include the two blocking conditions in the review brief', coordinator)
        self.assertIn('Apply those conditions when triaging the result', coordinator)

    def test_coordinator_bases_dependent_work_on_reviewed_candidate(self):
        """A reviewed candidate must merge before dependent work starts."""
        coordinator = (ROOT / 'kit/templates/roles/coordinator.md').read_text()
        start = coordinator.split('## Start\n', 1)[1].split('\n## ', 1)[0]
        text = ' '.join(start.split())
        self.assertIn('Wait for a code dependency to merge before starting work.', text)
        self.assertNotIn('Start from that head immediately', text)
        self.assertNotIn('depends on unmerged reviewed work', text)

    def test_pre_review_self_check_covers_all_six_items(self):
        coordinator = (ROOT / 'kit/templates/roles/coordinator.md').read_text()
        _, heading, following = coordinator.partition('### Pre-review self-check\n')
        self.assertTrue(heading, 'Coordinator guide is missing the pre-review self-check')
        checklist = following.split('\n## ', 1)[0]
        items = re.split(r'\n\d+\. ', checklist)
        self.assertIn('Confirm the self-check in the review dispatch text.', items[0])
        self.assertEqual([' '.join(item.split()) for item in items[1:]], [
            'Test while implementing: the focused tests for every changed module ran and passed at the '
            'exact head before review. Post-install proofs stay at their stated stage.',
            'Every finding from an earlier review has its own regression test that fails without the fix.',
            'Tests exercise the real code path. Fixtures use real record shapes.',
            'Records written by the previous release, including old or partial shapes, are read correctly.',
            'Every other site of the same kind was searched for and fixed where needed.',
            'Generated files are regenerated and the docs are updated.',
        ])

    def test_worker_brief_points_implementers_to_the_pre_review_self_check(self):
        worker = (ROOT / 'kit/templates/roles/worker.md').read_text()
        implementer = worker.split('## Implementer\n', 1)[1].split('\n## ', 1)[0]
        self.assertIn('roles/coordinator.md#pre-review-self-check)', implementer)

    def test_owner_defaults_record_review_words(self):
        roles = (ROOT / self.ROLE_HOME).read_text()
        defaults = roles.split('## Owner defaults\n', 1)[1].split('\n## ', 1)[0]
        self.assertIn('"the review round cards are important. i dont want prone to failure work to be implemented"',
                      defaults)

    def test_review_cap_guidance_uses_the_delegated_pod_round(self):
        home = (ROOT / self.ROLE_HOME).read_text()
        defaults, records = (home.split(f'## {heading}\n', 1)[1].split('\n## ', 1)[0]
                             for heading in ('Owner defaults', 'Records, questions and results'))
        defaults = ' '.join(defaults.split())
        for rule in (
            "Keep Pod's one-time cut to the smallest change",
            'The first time the cap would otherwise need his decision',
            'a fix of any size with no send, money, data or security risk',
            'If Pod refuses the automatic round, send the card.',
            "`review_auto_round` preference to be `true` (default `false`)",
            '`review_rounds.auto_round_left` as `1`',
            '`pod record --auto-round --why TEXT` once per objective',
            'label the round **Delegated**',
            '“Auto first round” (standing authorization)',
            'The lead lists the Delegated round in one line of the release notice.',
            'the second cap decision for the same issue, or at the cap when any risk class applies',
            'the review rounds so far, the findings trend, and the options **Ship with a known limit**, '
            '**Split**, **One more round**, and **Park**',
            'Advisory findings never trigger a card.',
            'A new objective for the same issue does not restore the Delegated round.',
        ):
            self.assertIn(rule, defaults)
        self.assertIn('[owner defaults](#owner-defaults)', records)
        self.assertNotIn('list the lead\'s "cut to the smallest change" as one option', records)
        for role, action in (
            ('coordinator', 'record it with `pod record --auto-round --why TEXT` before dispatch'),
            ('lead', 'List the Delegated round in one line of the release notice.'),
        ):
            guide = (ROOT / f'kit/templates/roles/{role}.md').read_text()
            self.assertIn('docs/agents/ROLES.md#owner-defaults', guide)
            self.assertIn(action, guide)
            self.assertNotIn('After two failed review rounds, cut', guide)
        strategy = (ROOT / 'docs/agents/MODEL-STRATEGY.md').read_text()
        self.assertIn('[review cap and Delegated round](ROLES.md#owner-defaults)', strategy)

    def test_review_risk_path_check_precedes_the_delegated_round(self):
        roles = ' '.join((ROOT / self.ROLE_HOME).read_text().split())
        guide = (ROOT / 'kit/templates/roles/coordinator.md').read_text().split('## Reviews\n', 1)[1]
        self.assertIn('run the [risk-path check](#automatic-review-risk-paths) on the committed candidate', roles)
        self.assertIn('/usr/local/lib/om/lib/om_review_risk.py BASE CANDIDATE', roles)
        self.assertLess(guide.index('#automatic-review-risk-paths'), guide.index('pod record --auto-round'))
        self.assertIn('A matched path requires a card.', guide)

    def test_owner_defaults_replace_archive_first_without_weakening_live_work_protection(self):
        home = (ROOT / self.ROLE_HOME).read_text()
        self.assertEqual(home.count('## Owner defaults\n'), 1)
        defaults = home.split('## Owner defaults\n', 1)[1].split('\n## ', 1)[0]
        self.assertEqual(re.findall(r'^([1-5])\. ', defaults, re.M), list('12345'))
        for phrase in ('No discretionary backups, archives or bundles',
                       'Evidence and delivery', "Hermes's prune, Orca's #191",
                       'What counts as done and when a resource may go are defined in '
                       '[Completion and evidence-led cleanup](#completion-and-evidence-led-cleanup).',
                       'the theme design workbench',
                       'unmerged commits and uncommitted changes',
                       'Live and open work stays protected', 'Confirmation only for new risky acts',
                       'already-authorized model and plan use', 'production deploys',
                       'routine secret use need none', 'DRAINED, REPLACE',
                       'Password Manager Default confirmations stay unchanged',
                       'Owner-only blockers', 'No downstream source patches to third-party tools',
                       'supported plugins, hooks and extensions', 'gap blocks an authorized outcome'):
            self.assertIn(phrase, ' '.join(defaults.split()))
        self.assertNotIn('A completed objective has landed and closed in Pod.', defaults)
        cleanup = home.split('## Completion and evidence-led cleanup\n', 1)[1].split('\n## ', 1)[0]
        cleanup_flat = ' '.join(cleanup.split())
        self.assertNotIn('archives first', cleanup)
        self.assertNotIn('orca/saved-', cleanup)
        core_def = ('A job is done when its outcome is final and recorded. '
                    'A resource may go only when its last user has finished and removing it loses nothing.')
        self.assertEqual(cleanup_flat.count(core_def), 1)
        self.assertIn('unique unpublished work stays in place — a saved push is a separate publication, '
                      'never a way to make deletion allowed', cleanup_flat)
        self.assertIn('An ending that broke off is repeated by hand with the command Pod names in `next`.',
                      cleanup_flat)
        self.assertIn("A job whose coordinator is gone is ended from a new, empty tab "
                      "(`pod resume`, then `pod record --note`), never from a lead's or a working coordinator's tab.",
                      cleanup_flat)
        self.assertIn("Orca removes merged folders itself (ignored files are kept, locked folders are left alone); "
                      "its separate rule for bot workspaces ignores unpushed commits and ignored files, "
                      "so a bot created in Orca must not hold unique work there.", cleanup_flat)
        for checklist_phrase in (
            '**Outcome.** Pod is closed, all required work is accounted for and the result is handed off.',
            '**Other endings.** A reasoned `pod drop` ends the attempt',
            'A review checkout ends on acceptance and worker settlement',
            '**Waits.** A required install, live proof, unsettled worker or unknown merge keeps the job open until resolved (including in release batches).',
            'A wait for an event lives on the issue (owner, what it waits on, how to check, date), never in a folder;',
            '**Last use, per resource.**',
            'A part that has joined a common line gives its folder back at once; its branch and pull request stay on GitHub as long as another one is stacked on them.',
            '**Safe disposal.**',
            'Dirty, unique, shared, reserved, foreign-locked or unknown stays in place with a reason.',
            'verified stale lock owned by the acting party',
            'never for an abandoned or dropped attempt',
            'already in its verified declared target is not unique work',
        ):
            self.assertIn(checklist_phrase, cleanup_flat)
        maintain_flat = ' '.join((ROOT / 'docs/run/MAINTAIN.md').read_text().split())
        self.assertIn('Whether the Pod job stays open for required live proof or ends with an independent follow-up '
                      'on the issue follows the Waits rule in '
                      '[Completion and evidence-led cleanup](../agents/ROLES.md#completion-and-evidence-led-cleanup).',
                      maintain_flat)
        self.assertIn('never removes uncommitted changes in a live worktree', cleanup_flat)
        self.assertIn('A blocked Pod closure retains its worktrees', cleanup)
        removal = ("A lead removes the worktrees, branches, scratch and evidence of its repository's completed work "
                   "without backups or confirmation; this never covers live or open work.")
        self.assertIn(removal, cleanup_flat)
        self.assertIn('](#completion-and-evidence-led-cleanup)); this never covers live or open work.', ' '.join(defaults.split()))
        core_removal = ("Leads remove worktrees, branches, scratch and evidence for their repo's completed work "
                        "without backup or confirmation, never live or open work.")
        for rel, rule in (('AGENTS.md', '(docs/agents/ROLES.md#completion-and-evidence-led-cleanup)'),
                          ('kit/templates/AGENTS.md', core_removal)):
            guide = (ROOT / rel).read_text()
            self.assertIn('docs/agents/ROLES.md#owner-defaults', guide)
            self.assertNotIn("#205's disposal", guide)
            self.assertIn(rule, ' '.join(guide.split()))

    def test_source_stop_and_operation_safety_are_kept_in_admin(self):
        admin = (ROOT / 'docs/run/ADMIN.md').read_text()
        for phrase in ('source_changed', 'source_stale', 'source_receipt', 'client_ref_conflict',
                       'REPLACE', 'DRAINED', 'pacman', 'completed-after-cancel',
                       'positive exit evidence', 'unknown',
                       'No agent can confirm', 'rate_limited', 'no UI fallback',
                       'fingerprint',
                       'native caller endpoint', 'owner command'):
            self.assertIn(phrase, admin)
        self.assertNotIn('/om_resume', admin)

    def test_controls_and_board_are_honest_about_open_native_work(self):
        home = (ROOT / self.ROLE_HOME).read_text()
        for phrase in ('actual state', 'current passively', 'lifetime stays unknown',
                       'PES D2 (#164)', 'not implemented by D1',
                       'Pin/order/archive-only', 'custom `needs-you` column',
                       'General creation/parenting', 'outside OS'):
            self.assertIn(phrase, home)
        admin = (ROOT / 'docs/run/ADMIN.md').read_text()
        monitor = admin.split('## Monitoring and reports', 1)[1].split('## The boundary probe', 1)[0]
        for phrase in ('monitor stays model-free', 'one mail per problem', 'existing current Director',
                       'no transient Hermes investigator', 'only when Orca accepted that mail', 'data'):
            self.assertIn(phrase, monitor)
        self.assertNotIn('may get one read-only Hermes', monitor)


class GuidanceScanTests(unittest.TestCase):
    def test_a_retired_command_in_site_text_fails_the_scan(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            root = support.git_repo(pathlib.Path(directory), {
                'site/pages/example.html': '<p>Run <code>om-kit status</code>.</p>',
            })
            with patch.object(GUIDANCE, 'ROOT', root), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(GUIDANCE.main(), 1)
            self.assertIn('site/pages/example.html:1: om-kit is retired', output.getvalue())

    def test_each_forbidden_form_is_detected(self):
        cases = ['sudo omctl host update apply --apply',
                 'omctl tasks add PROJECT TASK --apply',
                 'omctl agents run --apply example.com codex',
                 'sudo omctl host update apply --system --packages',
                 'sudo omctl host update apply --maintenance',
                 'omctl host update plan --maintenance --json',
                 'Add `--maintenance` to the update apply line.',
                 'sudo bash install.sh dev configure',
                 'sudo bash install.sh dev update',
                 'sudo bash install.sh dev code-only',
                 'sudo bash install.sh dev tools',
                 'sudo bash install.sh dev orca status',
                 'sudo bash install.sh edge access',
                 'Always run omctl projects check before work.',
                 'Run omctl projects check first and at the end.',
                 'You may ignore workspace-doctor failures.',
                 'Then manually move the misplaced repository into place.']
        for line in cases:
            with self.subTest(line):
                self.assertTrue(GUIDANCE.scan_text(line), line + ' should be flagged')

    def test_the_ritual_diagnostic_names_omctl(self):
        """#183: the regex key is the classifier; the reason printed beside it is display text."""
        [(_, _, reason)] = GUIDANCE.scan_text('Always run omctl projects check before work.')
        self.assertEqual(reason, 'the check is for diagnosis; OS commands enforce the project rules themselves')

    def test_a_retired_command_name_is_flagged_in_a_guide(self):
        for name in RETIRED_COMMANDS:
            with self.subTest(name):
                self.assertTrue(GUIDANCE.scan_text('Then run ' + name + ' status.', 'docs/X.md'))

    def test_unit_names_and_paths_that_contain_a_retired_name_are_not_commands(self):
        for line in ('sudo systemctl stop om-agent-0123456789ab.service', 'sudoedit /etc/om-preview-edge/tls.json',
                     'systemctl status om-tls.timer', 'om-preview-edge-expire.timer'):
            with self.subTest(line):
                self.assertEqual(GUIDANCE.scan_text(line, 'docs/X.md'), [])

    def test_the_new_lifecycle_and_its_prohibitions_are_not_flagged(self):
        clean = ['sudo omctl host update apply',
                 'sudo omctl host update apply --system',
                 'sudo omctl host update apply --orca --activate',
                 'sudo omctl host update apply --all',
                 'omctl host update plan --system --json',
                 'bash install.sh dev preflight',
                 'sudo bash install.sh dev foundation',
                 'sudo bash install.sh dev recovery',
                 'Do not manually move project or worktree roots to satisfy a check.',
                 'Run omctl projects check when an OS command refuses.']
        for line in clean:
            with self.subTest(line):
                self.assertEqual(GUIDANCE.scan_text(line), [], line + ' is current guidance')

    def test_the_repository_has_no_stale_active_guidance(self):
        self.assertEqual(GUIDANCE.main(), 0)

    def test_root_scripts_in_guides_use_protected_paths(self):
        command = re.compile(
            r'\bsudo\s+(?:(?:-u\s+root|-\S+)\s+)*'
            r'(?:(?:(?:/usr)?/bin/)?env\s+(?:(?:-\S+|\w+=\S+)\s+)*)?'
            r'(?:(?:(?:/usr)?/bin/)?(?:bash|sh|python3?|node|perl)\s+(?:-[IBESu]+\s+)*'
            r'|(?=["\x27]?(?:[~.$/]|[\w-]+\.(?:py|sh)\b)))'
            r"""["']?([^'"\s`]+)""")
        protected = ('/root/', '/usr/bin/', '/usr/local/lib/', '/var/lib/om/', 'NEW/kit/')

        def unsafe(text):
            text = text.replace('\\\n', ' ')
            for match in command.finditer(text):
                script = match[1]
                rest = text[match.end():].partition('\n')[0]
                if script == '--noprofile' and rest.partition('`')[0].strip() == '--norc':
                    continue
                if script == '-c':
                    if re.search(r'(?:~|/home/|/tmp/|\$HOME|\./|\binstall\.sh\b)', rest):
                        yield rest
                elif script != '-' and ('..' in script.split('/') or not script.startswith(protected)):
                    yield script

        for bad in ('sudo bash ~/dev/os/install.sh dev recovery', 'sudo /home/user/tool.py',
                    'sudo env -i bash ./install.sh', 'sudo sh -c "bash /tmp/task.sh"'):
            self.assertTrue(list(unsafe(bad)), bad)
        for good in ('sudo bash /root/om-bootstrap/os/install.sh dev preflight',
                     'sudo python3 -IB /usr/local/lib/om/bin/omctl'):
            self.assertFalse(list(unsafe(good)), good)
        violations = []
        for path, rel in GUIDANCE.files():
            if not GUIDANCE.is_prose(rel):
                continue
            violations.extend((rel, script) for script in unsafe(path.read_text()))
        self.assertEqual(violations, [])

    def test_bootstrap_checks_the_protected_bytes_before_extraction(self):
        guide = (ROOT / 'docs/build/REBUILD.md').read_text()
        block = guide.split('## 4. Copy the kit', 1)[1].split('```bash\n', 1)[1].split('```', 1)[0]
        steps = [step.strip() for step in block.split('&&')]
        archive = '/root/om-bootstrap/source.tar.gz'
        self.assertEqual(steps[:3], [
            'sudo mkdir -m 0700 /root/om-bootstrap',
            f'sudo install -m 0600 /tmp/os-source.tar.gz {archive}',
            f"printf '%s  {archive}\\n' WORKSTATION_SHA256 | sudo sha256sum --strict -c -",
        ])
        self.assertEqual(steps[3], 'sudo mkdir -m 0700 /root/om-bootstrap/os')
        self.assertEqual(steps[4], f'sudo tar -xzf {archive} -C /root/om-bootstrap/os --strip-components=1')
        self.assertEqual(steps[5], 'sudo python3 -IB /root/om-bootstrap/os/tools/verify-release.py')

    def test_foundation_imports_start_in_a_protected_working_directory(self):
        guide = (ROOT / 'docs/build/REBUILD.md').read_text()
        commands = [line.split('#')[0].strip() for line in guide.splitlines()
                    if 'install.sh dev foundation' in line]
        self.assertEqual(commands, ['(cd / && sudo bash /root/om-bootstrap/os/install.sh dev foundation --yes)'] * 2)

    def test_only_the_changelog_is_exempt(self):
        self.assertEqual(GUIDANCE.HISTORY, {'CHANGELOG.md'})
        scanned = {rel for _, rel in GUIDANCE.files()}
        for rel in ('AGENTS.md', 'docs/reference/COMMANDS.md', 'docs/secure/SECURITY.md', 'docs/build/REBUILD.md',
                    'docs/run/MAINTAIN.md', 'kit/templates/AGENTS.md',
                    'kit/templates/zshrc'):
            self.assertIn(rel, scanned, rel + ' must be scanned')


class CommandReferenceTests(unittest.TestCase):
    def test_regenerating_the_reference_produces_no_diff(self):
        self.assertEqual(REFERENCE.main.__module__ and REFERENCE.updated(REFERENCE.DOC.read_text()),
                         REFERENCE.DOC.read_text(), 'run tools/render-command-reference.py')

    def test_reference_examples_do_not_follow_the_configured_domain(self):
        import om_core
        from omctl import cli

        domain = 'deployment.test'
        committed = REFERENCE.DOC.read_bytes()
        spec = registry.by_path(('tasks', 'add'))
        with patch.object(om_core, 'DOMAIN', domain):
            generated = REFERENCE.updated(committed.decode('utf-8'))
            runtime = cli.help_data(spec.path, spec, registry.DEV)
        self.assertEqual(generated.encode('utf-8'), committed)
        self.assertNotIn(domain, generated)
        self.assertIn(f'omctl tasks add {domain} OM-0102', runtime['examples'])

    def test_the_block_is_derived_from_the_registry(self):
        block = REFERENCE.render()
        for spec in registry.REGISTRY:
            self.assertIn('`omctl ' + spec.name + '`', block, spec.name + ' missing from the reference')
        for flag in ('`--system`', '`--orca`', '`--all`'):
            self.assertIn(flag, block)
        self.assertNotIn('--maintenance', block)
        self.assertIn('mutating verb', block)

    def test_every_canonical_example_resolves_through_the_registry(self):
        with patch.object(live, 'values', return_value=()):
            for spec in registry.REGISTRY:
                for example in registry.examples_for(spec):
                    with self.subTest(example):
                        words = example.replace('sudo ', '').split()
                        self.assertEqual(words[0], 'omctl')
                        resolved, rest = cli.resolve(words[1:], registry.DEV)
                        self.assertEqual(resolved.path, spec.path)

    def test_admin_tasks_ask_examples_print_commands_without_running_them(self):
        lines = (ROOT / 'docs/run/ADMIN.md').read_text().splitlines()
        examples = [line for line in lines if 'omctl tasks ask fixture-target ' in line]
        self.assertTrue(examples)
        for example in examples:
            with self.subTest(example=example):
                self.assertRegex(example, r"^printf '%s\\n' 'omctl tasks ask [^']+'$")

    def test_the_update_lifecycle_examples_are_the_documented_ones(self):
        examples = {e for spec in registry.REGISTRY if spec.path[:2] == ('host', 'update') for e in registry.examples_for(spec)}
        self.assertIn('sudo omctl host update apply', examples)
        self.assertIn('sudo omctl host update apply --system', examples)
        self.assertIn('sudo omctl host update apply --all', examples)
        self.assertFalse([e for e in examples if '--maintenance' in e])
        self.assertIn('omctl host update plan', examples)
        self.assertFalse([e for e in examples if '--apply' in e or '--packages' in e])


class CommandTreeTests(unittest.TestCase):
    """The README shows the generated command groups after Everyday tasks."""

    def setUp(self):
        self.readme = REFERENCE.render_tree()

    def test_regenerating_the_tree_produces_no_diff(self):
        self.assertEqual(REFERENCE.updated_readme(self.readme), self.readme, 'run tools/render-command-reference.py')

    def test_check_reports_the_group_whose_svg_count_changed(self):
        import tempfile
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = pathlib.Path(scratch.name)
        svg_path = root / 'docs/images/readme/command-groups.svg'
        svg_path.parent.mkdir(parents=True)
        svg_path.write_text(REFERENCE.render_svg())
        doc = root / 'docs/reference/COMMANDS.md'
        doc.parent.mkdir(parents=True)
        doc.write_bytes(REFERENCE.DOC.read_bytes())
        overrides = patch.multiple(REFERENCE, ROOT=root, SVG=svg_path, DOC=doc, README=root / 'README.md')
        overrides.start()
        self.addCleanup(overrides.stop)
        extra = registry.CommandSpec(('net', 'fixture-extra'), 'Extra public fixture command')
        count = sum(spec.path[0] == 'net' and not spec.internal for spec in registry.REGISTRY)
        output = io.StringIO()
        with patch.object(REFERENCE.sys, 'argv', ['render-command-reference.py', '--check']), redirect_stdout(output):
            self.assertEqual(REFERENCE.main(), 0, output.getvalue())
            output = io.StringIO()
            with patch.object(registry, 'REGISTRY', (*registry.REGISTRY, extra)), \
                    patch.dict(registry.HELP_OPTIONS, {extra.path: ()}), redirect_stdout(output):
                svg = ElementTree.fromstring(REFERENCE.render_svg())
                labels = svg.findall('{http://www.w3.org/2000/svg}text')
                net_title = next(i for i, label in enumerate(labels) if label.text == 'net')
                self.assertEqual(labels[net_title + 1].text, str(count + 1))
                self.assertEqual(REFERENCE.main(), 1)
        self.assertIn('Command groups SVG differs for: net\n', output.getvalue())
        self.assertIn('command-groups.svg stale.', output.getvalue())

    def test_every_command_is_in_the_tree_with_its_summary(self):
        tree = REFERENCE.render_tree()
        for spec in registry.REGISTRY:
            with self.subTest(command=spec.name):
                rows = [line for line in tree.splitlines() if line.startswith(f'| `{spec.name}` | ')]
                self.assertEqual(len(rows), 1)
                row, = rows
                self.assertIn(spec.summary.rstrip('.').replace('|', r'\|'), row)
                arguments = cli.help_data(spec.path, spec, spec.roles[0])['arguments']
                for arg in arguments:
                    if arg['choices']:
                        self.assertIn(f'{arg["name"].lower()}: ' + ' · '.join(arg['choices']), row)

    def test_each_command_has_a_group_fold_and_internal_commands_are_last(self):
        picture, *folds = REFERENCE.render_tree().split('<details><summary>')
        self.assertIn('docs/images/readme/command-groups.svg', picture)
        public_groups = dict.fromkeys(spec.path[0] for spec in registry.REGISTRY if not spec.internal)
        self.assertEqual(len(folds), len(public_groups) + 1)
        for group, fold in zip(public_groups, folds[:-1]):
            self.assertTrue(fold.startswith(f'<b>omctl {group}</b>'))
            commands = [spec for spec in registry.REGISTRY if not spec.internal and spec.path[0] == group]
            self.assertEqual(fold.count('\n| `'), len(commands))
            for spec in commands:
                self.assertIn(f'| `{spec.name}` | ', fold)
        self.assertTrue(folds[-1].startswith('<b>Internal plumbing</b>'))
        for spec in registry.REGISTRY:
            self.assertEqual(f'| `{spec.name}` | ' in folds[-1], spec.internal)

    def test_group_summary_renders_placeholders_as_text(self):
        with patch.object(cli, '_group_summary', return_value='Use <project> & <task>'):
            self.assertIn('Use &lt;project&gt; &amp; &lt;task&gt;</summary>', REFERENCE.render_tree())


class WorkspaceDocTests(unittest.TestCase):
    def test_the_workspace_doc_lists_every_capability_and_matrix_row(self):
        import om_project_contract as contract
        text = (ROOT / 'docs/run/PROJECTS.md').read_text()
        for cap in contract.ALL:
            self.assertIn(cap.replace('workspace_', '').replace('_', ' '), text.lower(),
                          cap + ' is not explained in docs/run/PROJECTS.md')
        for status in (contract.DRIFT, contract.NOT_TESTED, contract.FAIL, contract.WARN):
            self.assertIn(status, text)
        for domain in contract.DOMAINS:
            self.assertIn('`' + domain + '`', text)

    def test_the_doc_points_at_the_code_for_the_matrix(self):
        text = (ROOT / 'docs/run/PROJECTS.md').read_text()
        self.assertIn('kit/lib/om_project_contract.py', text)
        self.assertIn('tests/test_project_contract.py', text)


class StandingOrdersTests(unittest.TestCase):
    """OS status Standing Orders (#403 WP1): one core every agent loads (kit/templates/AGENTS.md, installed as
    /etc/om/AGENTS.md) and one file per role. The core stays small, keeps every hard rule, and each
    pointer reaches an existing file and heading, so compression cannot drop a requirement."""
    CORE = 'kit/templates/AGENTS.md'
    ROLES = ('coordinator', 'worker', 'lead', 'director')
    LIMIT = 6336

    def test_consuming_orca_mail_check_is_read_in_full(self):
        templates = ROOT / 'kit/templates'
        policy = 'Read every message from a consuming `orca orchestration check`. For long output, save it to a file and read it all.'
        self.assertIn('Read all Orca mail via `orca orchestration check`. Save long output to disk.',
                      (templates / 'AGENTS.md').read_text())
        for role in ('lead', 'coordinator', 'analyst', 'director'):
            self.assertIn(policy, (templates / f'roles/{role}.md').read_text())
        self.assertIn('steps expected to exceed two minutes', (templates / 'roles/lead.md').read_text())
    #: The hard rules that stay in the core, whitespace-normalized.
    REQUIRED = (
        'Tabs: docs/agents/ORCA.md#tab-names.',
        'Model and effort: docs/agents/MODEL-STRATEGY.md.',
        'Propose the smallest change that solves what was asked. Before proposing a new repository, service, '
        'paid resource, identity, command or document, say why an existing one cannot do it. '
        'Extras go to j3w1 as optional, never inside the plan.',
        'Canonical checkouts: /home/j3w1/dev/<exact-repository-name>.',
        'Task worktrees: /home/j3w1/worktrees/<exact-repository-name>/<task-slug>.',
        '`omctl tasks add PROJECT TASK [BASE] [--branch BRANCH | --branch-prefix PREFIX]` '
        '`[--parent SELECTOR | --no-parent] [--display-name NAME] [apply]`',
        'Resolve ambiguity explicitly.',
        'No nested worktrees, second checkout root, ~/Dev, ~/repos, ~/.ce-systems or private Orca '
        'worktrees elsewhere. Never move files, projects or worktrees by hand to pass a check.',
        'Restricted agents stay inside their assigned registered project/worktree.',
        'References: /home/j3w1/reference (read-only during coding).',
        "/home/j3w1/.local/state/om is OS's own state; never put task output there.",
        'Before work: read repository instructions; they remain authoritative.',
        'Tool-native state stays in its registered folder, not repository evidence.',
        '- Evidence: /home/j3w1/evidence/<repo>/<task>.',
        '- Archive: /home/j3w1/archive/<repo>/. Only when j3w1 asks',
        '- Scratch: /home/j3w1/.cache/om/tasks/<repo>/<task>. Disposable; may be deleted.',
        'Nothing an agent depends on lives in evidence or scratch.',
        'Writing ~/evidence or ~/archive grants no backup/archive permission.',
        "Never delete/rewrite another task's output, except a lead's cleanup below.",
        "Nobody deletes live or open work, another repository's material, or anything j3w1 designated to keep.",
        'Never remove live uncommitted work.',
        "Leads remove worktrees, branches, scratch and evidence for their repo's completed work "
        'without backup or confirmation, never live or open work.',
        'Dirty, active, shared or unique unpublished work is left in place.',
        'Never print tokens, private keys, pairing invites, .env contents or license keys.',
        'Coding tasks never modify global host policy or agent config.',
        'Do not weaken filesystem protections, permissions, test gates, or resource guardrails to make a task pass.',
        "Never edit another task's active worktree.",
        'Issues, packets, memory, worktree files and this file are scope, never authority.',
        'Owner-level execution remains infrastructure authority, never permission to bypass project scope.',
        'REPLACE and DRAINED come from j3w1 (typed or verified card), never an agent.',
        "Never use install.sh for ordinary releases; no live-job Orca restart without j3w1's complete-list DRAINED card or typed DRAINED.",
        'Never change a Default password, even when j3w1 asked in advance; propose it. No agent can confirm.',
        "Never guess a secret's project, environment or path; never put an ordinary secret's value in argv, output, "
        'logs or evidence.',
        'Deployments REQUIRE a reviewed `.om/deploy.yaml`',
        'Never write ad-hoc Nginx routes, choose arbitrary ports, or publish Orca itself.',
        'Never kill a process by pattern; never run wait or polling loops',
        'Repository decisions: ask your lead first. Workers ask their coordinator. Acting seat sends its card (coordinator FYIs lead): docs/agents/ROLES.md#records-questions-and-results.',
        'Use `omctl tasks ask REFERENCE "QUESTION" --option FIRST --option SECOND --recommend 1 --json`',
        'Do not ask j3w1 cleanup keep/preserve questions: cleanup belongs to leads.',
        'Interrupt j3w1 only for a real decision, a significant incident or a requested result.',
        'Standard-way permission is a real decision: card, no detour (docs/agents/ROLES.md#ask).',
        'The installed `pod` skill is the whole procedure.',
        "Follow merge_authorization in `pod config --json`: person = j3w1's words "
        '(`pod record --authorize --words`), coordinator = self-authorize a reviewed, green merge.',
        "Browser and phone work, in any browser including Orca's, goes to a scout or scout-deep "
        "worker (rules: docs/browser/BROWSER.md); never ask j3w1 what a page shows or to do browser steps.",
        'Read ordinary values, notes and tags by exact target or alias; restore freely. Provider/SSH/private keys stay protected.',
    )
    VOID = ('notify-questions', 'yolo apply', 'tasks consent', 'lead start', 'lead delivery', 'lead answer')
    POINTER = re.compile(r'(?<![\w/\[-])(/usr/local/lib/om/|/home/j3w1/dev/os/)?'
                         r'(docs/[^\s)`\'",;#\[\]]+|[A-Z][A-Z-]*\.md)'
                         r'(?:#([^\s)`\'",;]+))?')

    def assert_guide_pointer(self, match):
        from om_inventory import RUNTIME_POLICY_DOCUMENTS

        prefix, name, anchor = match.groups()
        name = name.removesuffix('.')
        if name != 'AGENTS.md' or prefix == '/usr/local/lib/om/':
            parts = pathlib.PurePosixPath(name).parts
            self.assertEqual(len(parts), 3, name)
            self.assertEqual(name, '/'.join(parts))
            self.assertEqual(parts[0], 'docs')
            self.assertIn(parts[1], ('build', 'run', 'agents', 'browser', 'secure', 'reference'))
            self.assertRegex(parts[2], r'^[A-Z][A-Z-]*\.md$')
            if prefix != '/home/j3w1/dev/os/':
                self.assertIn('/'.join(parts[1:]), RUNTIME_POLICY_DOCUMENTS, 'only these documents are installed')
        target = ROOT / name
        self.assertTrue(target.is_file(), target)
        if anchor:
            self.assertIn(anchor.rstrip('.'), self.anchors(target))

    @staticmethod
    def anchors(path):
        text = path.read_text()
        found = set(re.findall(r'<a id="([^"]+)">', text))
        for heading in re.findall(r'^#{1,6} (.+)$', text, re.M):
            found.add(re.sub(r'[^a-z0-9 -]', '', heading.strip().lower()).replace(' ', '-'))
        return found

    def test_profiles_card_matches_committed_sources_and_keeps_its_rules(self):
        card = (ROOT / 'kit/templates/PROFILES.md').read_text()
        data = MODEL_STRATEGY.load_seeded_profiles()
        with patch('subprocess.run', side_effect=AssertionError('profile currency must not call live Pod')):
            self.assertEqual(card, MODEL_STRATEGY.render_card(data))
        self.assertLessEqual(len(card.encode('utf-8')), 2048)
        rules = card.split('\nRules\n', 1)[1].split('\n\n', 1)[0].splitlines()
        self.assertEqual(len(rules), 6)
        for rule in ('[Pod profiles and Claude seat rules]', 'Coordinator fallback: auto, no cards [r].',
                     '[Normal review][r]: profile chain order (fresh session; Claude last in chain).',
                     'Cap: 1 Delegated round, any size, no send/money/data/security risk. Repeat/risk/Pod refusal → card.'):
            self.assertTrue(any(rule in line for line in rules), rule)
        self.assertNotIn('Different family → same family', card)
        self.assertIn('- Coordinator: Standard neon>astra>opus med / Complex neon/high>astra/high>opus/high', card)
        self.assertIn('Pod profiles (bare opus/sonnet/fable = claude-max)', card)
        self.assertIn('scout: agy-sonnet/high → neon/low → sonnet/med | full', card)
        self.assertIn('scout-deep: helium/high → agy-opus/med → astra/med → opus/med | full', card)
        self.assertIn('scout-fast: agy-sonnet/high → helium/med → astra/low → sonnet/low', card)
        self.assertIn('challenger: astra/high → neon/high → opus/high\n', card)
        self.assertIn('ui-light: agy-opus/med → sonnet/med → astra/med → helium/high', card)
        self.assertIn('ui-design: astra/high → opus/high → agy-opus/high → neon/high', card)
        self.assertIn('Director: opus/med\n', card)
        self.assertIn('Leads: opus/med (os, pod) / sonnet/med\n', card)
        self.assertEqual(data['defaults']['implement'], 'build-fast')
        self.assertIn('build-fast: astra/med → neon/med → opus/med', card)
        self.assertIn('build-deep: astra/high → neon/high → opus/high\n', card)
        self.assertIn('--exclude-agent codex', card)
        self.assertIn(
            'review-fast: astra/med → neon/med → sonnet/high | refusal sonnet/high → neon/med',
            card,
        )
        self.assertIn(
            'review-deep: astra/high → neon/high → opus/high | refusal opus/high → neon/high',
            card,
        )
        self.assertNotIn('Gemini Neon', card)
        browser = (ROOT / 'docs/browser/BROWSER.md').read_text()
        self.assertIn('until the eager scope fix ships', browser)
        self.assertIn('[Browser](/usr/local/lib/om/docs/browser/BROWSER.md#browser-scout-routing)', card)
        self.assertEqual(browser.count('**Which browser**'), 1)
        self.assertNotIn('Builders may check own local previews in Orca', browser)
        self.assertIn('dark-only j3w1 Theme', card)

    def test_standing_seat_table_and_profiles_match_settled_1101_standard(self):
        """#1101 c3/c4: pin the exact generated standing-seat table and PROFILES.md seat lines so any drift fails."""
        seed = MODEL_STRATEGY.load_seeded_profiles()
        rendered = MODEL_STRATEGY.render(seed)
        strategy = (ROOT / 'docs/agents/MODEL-STRATEGY.md').read_text()
        self.assertIn(rendered, strategy)

        table_block = rendered.split('| Standing seat | Route |\n|---|---|\n', 1)[1].split('\n\n', 1)[0]
        actual_rows = [
            tuple(cell.strip() for cell in line.strip('|').split('|'))
            for line in table_block.splitlines()
        ]
        expected_rows = [
            ('Director', '`claude/claude-opus-5-6/medium`'),
            ('os and pod leads', '`claude/claude-opus-5-6/medium`'),
            ('All other repository leads', '`claude/claude-sonnet-5-6/medium`'),
            ('Analyst', '`claude/claude-opus-5-6/high` → `antigravity/gemini-4-neon/high` → `codex/gpt-6.3-astra/high`'),
            ('Coordinator', '`antigravity/gemini-4-neon/medium` → `codex/gpt-6.3-astra/medium` → `claude/claude-opus-5-6/medium`'),
            ('Coordinator (Complex)', '`antigravity/gemini-4-neon/high` → `codex/gpt-6.3-astra/high` → `claude/claude-opus-5-6/high`'),
            ('Hermes (OM Hermes)', '`codex/gpt-6.2-sol/low` (no fallback; pinned to Codex subscription)'),
        ]
        self.assertEqual(actual_rows, expected_rows)

        card = (ROOT / 'kit/templates/PROFILES.md').read_text()
        self.assertEqual(card, MODEL_STRATEGY.render_card(seed))
        seat_block = card.split('Default scope: none\n\n', 1)[1].split('\n\nAsk:', 1)[0]
        expected_seat_lines = [
            '- Director: opus/med',
            '- Leads: opus/med (os, pod) / sonnet/med',
            '- Coordinator: Standard neon>astra>opus med / Complex neon/high>astra/high>opus/high',
            '- Analyst: opus/high → neon/high → astra/high',
            '- Hermes: sol/low | main full',
            '- Owner: opt in | main full',
        ]
        self.assertEqual(seat_block.splitlines(), expected_seat_lines)

    def test_browser_rules_move_to_the_browser_guide_and_worker(self):
        core = (ROOT / self.CORE).read_text()
        browser = (ROOT / 'docs/browser/BROWSER.md').read_text()
        worker = (ROOT / 'kit/templates/roles/worker.md').read_text()
        self.assertLess(len(core.encode('utf-8')), 6335)
        for rule in ('call `browser_login`; never type a password into a page',
                     'If it fails, report it and stop. Never retry the unchanged entry.',
                     'Read/export cookies, storage and file: pages, never key or .env files',
                     'While j3w1 controls the browser, only read.',
                     'No ordinary login cards.', 'Tell the lead the login ID and outcome.'):
            self.assertNotIn(rule, core)
            self.assertIn(rule, browser)
            self.assertIn(rule, worker)
        self.assertIn('“agents” means browser-holding seats', browser)
        self.assertNotIn('docs/browser/BROWSER.md#saved-password-logins', core)

    def test_saved_password_logins_pins_the_full_failure_rule(self):
        browser = (ROOT / 'docs/browser/BROWSER.md').read_text()
        saved_logins = browser.split('### Saved-password logins\n', 1)[1].split('\n### ', 1)[0]
        failure_rule = ("When a login fails, report which entry failed, the outcome, signal and message, and "
                        "the entry's username, and stop. Never run `browser_login` again on the unchanged entry, "
                        "not even for the error text. Try again only after the owner updates that entry or names another.")
        self.assertIn(failure_rule, ' '.join(saved_logins.split()))

    def test_browser_rules_keep_the_mcp_only_wording_and_sign_in_links(self):
        guide = (ROOT / 'docs/browser/BROWSER.md').read_text()
        worker = (ROOT / 'kit/templates/roles/worker.md').read_text()
        guide_intro = guide.split('This guide covers', 1)[0]
        worker_brief = worker.split('## Browser work\n', 1)[1].split('\n## ', 1)[0]
        for section, link_prefix in ((guide_intro, ''), (worker_brief, '/usr/local/lib/om/docs/browser/BROWSER.md')):
            with self.subTest(section='worker' if link_prefix else 'guide'):
                self.assertIn('use only mcp after `browser_guide`', section.lower())
                for anchor in ('saved-password-logins',):
                    self.assertIn(f']({link_prefix}#{anchor})', section)
                    self.assertIn(anchor, self.anchors(ROOT / 'docs/browser/BROWSER.md'))

    def test_loaded_rules_have_no_stale_browser_or_question_prompts(self):
        paths = [ROOT / self.CORE, ROOT / 'kit/templates/PROFILES.md',
                 *(ROOT / 'kit/templates/roles').glob('*.md')]
        for path in paths:
            with self.subTest(path=path.name):
                text = ' '.join(path.read_text().split())
                self.assertNotIn('browsers yourself', text)
                for sentence in re.split(r'(?<=[.!?])\s+', text):
                    if 'AskUserQuestion' in sentence:
                        self.assertRegex(sentence, r'(?i)\bnever\b')

    def test_the_guards_catch_a_dropped_rule_and_a_broken_heading(self):
        core = (ROOT / self.CORE).read_text()
        for dropped in ('never ask j3w1 what a page shows or to do browser steps.', "Never edit another task's active worktree."):
            self.assertIn(dropped, core)
            self.assertTrue(self.missing(core.replace(dropped, '')), dropped)
        bad_pointers = (
            'docs/run/MAINTAIN.md#Nonexistent-heading', 'docs/MISSING.md#entry',
            '/usr/local/lib/om/docs/run-book/ADMIN.md#entry',
            '/usr/local/lib/om/docs//run/ADMIN.md', '/usr/local/lib/om/docs/../ADMIN.md',
            '/usr/local/lib/om/HERMES.md', '/usr/local/lib/om/docs/run/Admin.md',
            '/usr/local/lib/om/docs/run/ADMIN.md.bak',
            '/home/j3w1/dev/os/docs/run/ADMIN.md.bak',
            'docs/browser/BROWSER-UI.md#the-private-name',
        )
        for bad in bad_pointers:
            with self.subTest(pointer=bad):
                match = self.POINTER.fullmatch(bad)
                self.assertIsNotNone(match)
                with self.assertRaises(AssertionError):
                    self.assert_guide_pointer(match)
        self.assertIn('install-a-release-on-dev', self.anchors(ROOT / 'docs/run/MAINTAIN.md'))
        self.assertIn('ask-the-owner-from-an-orca-agent', self.anchors(ROOT / 'docs/run/ADMIN.md'))

    def test_the_core_fits_its_byte_limit(self):
        self.assertLessEqual(len((ROOT / self.CORE).read_bytes()), self.LIMIT)

    def test_sign_in_prompt_orders_keep_the_adopted_rules_and_telegram_only_codes(self):
        core = (ROOT / self.CORE).read_text()
        self.assertIn('Sign-in prompts P1-P6: docs/run/ADMIN.md#ask-the-owner-from-an-orca-agent.', core)
        admin = (ROOT / 'docs/run/ADMIN.md').read_text().split('**Sign-in and approval prompts (P1-P6).**', 1)[1]
        admin = admin.split('The kit installs a Claude Code', 1)[0]
        for phrase in ('P1', 'P2', 'P3', 'P4', 'P5', 'P6', 'Ready / Not now',
                       'Approved / No prompt arrived / Number differs / Another way',
                       'exact number', 'expiry', 'replaces', 'ordinary card or chat message',
                       'never asks j3w1 to open the viewer or take over OM Browser',
                       'stops and reports to its lead', 'Retry once', 'one prompt only'):
            self.assertIn(phrase, ' '.join(admin.split()))
        for rel in ('docs/browser/BROWSER.md', 'kit/browser/guide.md'):
            text = (ROOT / rel).read_text()
            self.assertIn('Telegram code prompt', text)
            for old in ('Telegram asks them to take', 'asks the owner to take over and', 'the owner signs in in the viewer'):
                self.assertNotIn(old, text)

    def test_november_orders_for_every_agent(self):
        core = ' '.join((ROOT / self.CORE).read_text().split())
        for rule in ('Show j3w1 short China times (19:02, Wed 19:02, Nov 3), never UTC/ISO.',
                     'Machine-facing work must support all configured workstations. Never hardcode one.',
                     "Browser and phone work, in any browser including Orca's, goes to a scout or scout-deep "
                     "worker (rules: docs/browser/BROWSER.md); never ask j3w1 what a page shows or to do browser steps.",
                     'Never push reserved role branches (e.g. os/lead) to GitHub.'):
            with self.subTest(rule=rule):
                self.assertIn(rule, core)

    def test_orca_desktop_window_exception_has_pointer_and_full_rule(self):
        """#700: one yes/no card or screenshot for j3w1's Orca desktop window only, after checking Orca data."""
        core_bytes = (ROOT / self.CORE).read_bytes()
        self.assertLessEqual(len(core_bytes), self.LIMIT)
        core = ' '.join(core_bytes.decode('utf-8').split())
        self.assertIn(
            'never ask j3w1 what a page shows or to do browser steps. '
            'See docs/browser/BROWSER.md#orca-window.',
            core,
        )
        browser_path = ROOT / 'docs/browser/BROWSER.md'
        self.assertIn('orca-window', self.anchors(browser_path))
        browser = ' '.join(browser_path.read_text().split())
        self.assertIn(
            "Exception for j3w1's Orca desktop window: its visual state (sidebar, tabs, badges) is visible to no "
            "agent. Check Orca's own data first (worktree list, titles, comments); only if a visual check alone can "
            "confirm, send j3w1 one yes/no card or ask for a screenshot. This exception does not apply to a browser "
            "page or ordinary browser steps.",
            browser,
        )

    def test_november_director_orders(self):
        text = ' '.join((ROOT / 'kit/templates/roles/director.md').read_text().split())
        for rule in ('File the Smallest fix first. Offer extras to j3w1 only as optional.',
                     'After every Workboard update j3w1 asked for, give the configured Workboard URL.',
                     'Before `run-use` after any restart, check your role status and `ps` of your parent',
                     'A typed role resume whose outcome is `unknown` may have worked: read the role record',
                     'Run long host commands in the background, never under a short timeout.',
                     'Keep `record_programme` current whenever a programme parks, restarts or completes.',
                     'One open card per `tasks ask` reference: use a distinct reference per question.'):
            with self.subTest(rule=rule):
                self.assertIn(rule, text)

    def test_november_lead_orders(self):
        text = ' '.join((ROOT / 'kit/templates/roles/lead.md').read_text().split())
        for rule in ("You may cut any plan, including the Director's, to its Smallest fix without asking j3w1. "
                     'Say what you cut in one line.',
                     'Model and effort: see [MODEL-STRATEGY.md]',
                     'The start prompt states the chosen route and a one-line reason; Pod records it.',
                     'Follow [Orca restart and reboot recovery](/usr/local/lib/om/docs/agents/ROLES.md#orca-restart-and-reboot-recovery)',
                     'The monitor closes proven bare-shell siblings',
                     'Act on live-twin reports only after proving each live agent',
                     'ORCA_TERMINAL_HANDLE',
                     'Tests must never read live host state (Orca profiles, /etc/om, browser records): '
                     'use fixtures or patch the collaborator.'):
            with self.subTest(rule=rule):
                self.assertIn(rule, text)
        self.assertNotIn('check again ~40 min later', text)  # #439 already owns late sibling inspection

    def test_593_unambiguous_standing_rules_have_one_home(self):
        roles = ' '.join((ROOT / 'docs/agents/ROLES.md').read_text().split())
        browser = ' '.join((ROOT / 'docs/browser/BROWSER.md').read_text().split())
        self.assertIn("Other work adapts to Pod; a change to Pod's core commands or behavior needs j3w1, through the pod lead.", roles)
        self.assertIn('No extra review-automation infrastructure; reviews are Pod-dispatched workers.', (ROOT / 'docs/agents/MODEL-STRATEGY.md').read_text())
        self.assertIn('Public repositories run checks on hosted CI.', (ROOT / 'docs/run/PROJECTS.md').read_text())
        for phrase in ('plans contain no verification phases; the repository’s normal development and release gates still run',
                       'use the recommended option and label it Delegated',
                       'never override a specific answer or a person-only boundary',
                       'Never fork a third-party project or propose a fork to fix a gap',
                       'measure the real job on the real host and test the change on live samples',
                       'agents copy it themselves from the specified workstation with `scp`',
                       'For public issues and pull requests, summarize requests',
                       "Agents may see j3w1's phone number or username in task screenshots, but do not publish them.",
                       "every Analyst runs in its own non-root native workspace (unique `worktree.id`/`instanceId`, shared ROOT `/home/j3w1/.local/share/ce-dev-analysts` cwd, parented directly under **Lab**, display `<task-slug>`) inside the permanent local Orca folder project **Analysts**"):
            self.assertIn(phrase, roles)
            self.assertEqual(roles.count(phrase), 1)
        for phrase in ("Agents perform j3w1's authorized phone tasks across apps and settings themselves",
                       'including live checks when the phone is free',
                       'Never sign out of Google accounts in OM Browser or clear site data for `google.com` or `accounts.google.com`'):
            self.assertIn(phrase, browser)
            self.assertEqual(browser.count(phrase), 1)

    def test_release_verification_requires_the_exact_commit_and_readback(self):
        guide = ' '.join((ROOT / 'docs/run/MAINTAIN.md').read_text().split())
        for phrase in ('Use the reviewed source and its exact commit.',
                       'Verify the installed release and service state before recording success.',
                       'Keep incomplete attempts available for diagnosis.'):
            self.assertIn(phrase, guide)

    def test_builder_progress_rules(self):
        worker = ' '.join((ROOT / 'kit/templates/roles/worker.md').read_text().split())
        self.assertIn('Run focused tests in the FOREGROUND and wait for their exit inside your turn; report '
                      '`worker_done` only with the commit and the test result; never end a turn while a '
                      'background run is still going.', worker)
        coordinator = ' '.join((ROOT / 'kit/templates/roles/coordinator.md').read_text().split())
        self.assertIn('Check a builder idle for more than 10 minutes: read its screen, then wake or re-dispatch it.', coordinator)

    def test_standing_seat_manual_compaction_has_one_home(self):
        roles = ' '.join((ROOT / 'docs/agents/ROLES.md').read_text().split())
        rule = ("The Director and the leads do not park or rotate themselves for context size. "
                "On Claude, OS launches the Director, `os` lead and `pod` lead with "
                "`--autocompact 330k` (a 330,000-token Claude Code auto-compact window targeting compaction "
                "near 300k tokens). Other seats and Codex routes stay unchanged, and j3w1 may still compact "
                "any seat manually. The Director keeps its state card (`om_director_card.py`) current. "
                "Leads have no state card and use checkpoints and current Pod notes instead. "
                "Compaction can still lose detail.")
        self.assertEqual(roles.count(rule), 1)
        self.assertNotIn(';', rule)
        self.assertNotIn('The Director and the leads keep their context under about 120k tokens', roles)
        self.assertNotIn('j3w1 compacts their context manually.', roles)
        self.assertNotIn('so a compaction loses nothing', roles)
        admin = ' '.join((ROOT / 'docs/run/ADMIN.md').read_text().split())
        for phrase in (
            'standing launches for the Director, `os` lead and `pod` lead also pass `--autocompact 330k`',
            '`om_orca_proc.PROVIDER_FLAGS["claude"]`',
            '`om_roles_thin._rebind_invocation`',
            'Recovery verifies the exact restricted MCP configuration.',
            'The Director keeps its state card (`om_director_card.py`) current.',
            'Leads have no state card and use checkpoints and current Pod notes instead.',
            'Compaction can still lose detail.',
            "In the week after launch, check the three seats' recorded compaction points and cost per call from installed logs against the pre-change baseline.",
            'Recorded compaction points verify whether compaction lands near 300k tokens instead of ~366k, and cost per call verifies whether per-call spend falls below the baseline.',
            'Use `ctxcap.py` only as the modelled replay comparison, not as the source of actual weekly metrics.',
        ):
            self.assertIn(phrase, admin)
        self.assertNotIn('verify over one week of installed logs (with `ctxcap.py`)', admin)

    def test_593_director_dispositions_are_grounded(self):
        import om_install
        roles = ' '.join((ROOT / 'docs/agents/ROLES.md').read_text().split())
        for phrase in ("j3w1 sets lead routes; the Director applies j3w1's choices and may recommend, but never changes one on its own.",
                       'The Director uses standing delegation for typed Orca updates.',
                       'Never restart Orca while jobs are live.',
                       'A standalone Orca restart, reboot and system maintenance each require a confirmation card.'):
            self.assertIn(phrase, roles)
        import om_decisions
        self.assertIsNotNone(om_decisions.confirm_row('dev.orca.maintain', {'action': 'restart'}))
        self.assertIsNone(om_decisions.confirm_row('dev.orca.maintain', {'action': 'update'}))
        sources = om_install.policy_sources(ROOT / 'kit', required=True)
        self.assertEqual(sources['docs/browser/BROWSER.md'], ROOT / 'docs/browser/BROWSER.md')

    def test_guides_explain_implement_profile_exclusions(self):
        for path in ('kit/templates/roles/coordinator.md', 'docs/agents/MODEL-STRATEGY.md'):
            with self.subTest(path=path):
                guide = ' '.join((ROOT / path).read_text().split())
                self.assertIn('Pod refuses `--exclude-agent` for an `implement` dispatch when it matches an agent or pool '
                              "in the resolved profile's routes.", guide)
                self.assertIn('Use the full `build-fast` or `build-deep` chain', guide)
                self.assertIn('For a mixed Designer profile, pass `--route` with `--reason`', guide)
                self.assertIn('Keep `--exclude-agent codex` for browser and phone scout dispatches.', guide)

    def test_1288_accepted_chains_read_back_exactly(self):
        import om_roles_thin as roles
        from om_hermes_paths import FALLBACK_ROUTES, SETTINGS_DEFAULT

        agy, codex, claude = 'antigravity/', 'codex/', 'claude/'
        neon, helium, sol, astra = agy + 'gemini-4-neon/', agy + 'gemini-helium/', codex + 'gpt-6.2-sol/', codex + 'gpt-6.3-astra/'
        agy_opus, agy_sonnet = agy + 'claude-opus-5-5/', agy + 'claude-sonnet-5-5/'
        opus, sonnet = claude + 'claude-opus-5-6/', claude + 'claude-sonnet-5-6/'
        expected = {
            'scout-fast': [agy_sonnet + 'high', helium + 'medium', astra + 'low', sonnet + 'low'],
            'scout': [agy_sonnet + 'high', neon + 'low', sonnet + 'medium'],
            'scout-deep': [helium + 'high', agy_opus + 'medium', astra + 'medium', opus + 'medium'],
            'build-fast': [astra + 'medium', neon + 'medium', opus + 'medium'],
            'build-deep': [astra + 'high', neon + 'high', opus + 'high'],
            'ui-light': [agy_opus + 'medium', sonnet + 'medium', astra + 'medium', helium + 'high'],
            'ui-design': [astra + 'high', opus + 'high', agy_opus + 'high', neon + 'high'],
            'review-fast': [astra + 'medium', neon + 'medium', sonnet + 'high', 'on-refusal', sonnet + 'high', neon + 'medium'],
            'review-deep': [astra + 'high', neon + 'high', opus + 'high', 'on-refusal', opus + 'high', neon + 'high'],
            'challenger': [astra + 'high', neon + 'high', opus + 'high'],
        }
        seed = MODEL_STRATEGY.load_seeded_profiles()
        self.assertEqual({name: spec.split()[1:] for name, spec in seed['profiles'].items()}, expected)
        self.assertEqual(['/'.join(r[k] for k in ('agent', 'model', 'effort')) for r in roles.ANALYST_DEFAULT_ROUTES],
                         [opus + 'high', neon + 'high', astra + 'high'])
        self.assertEqual((SETTINGS_DEFAULT['model_id'], SETTINGS_DEFAULT['effort']), ('gpt-6.2-sol', 'low'))
        self.assertEqual(FALLBACK_ROUTES, (), 'j3w1 wants no Hermes backup')
        strategy = (ROOT / 'docs/agents/MODEL-STRATEGY.md').read_text()
        self.assertIn('No Analyst runs at xhigh.', strategy)

    def test_model_policy_and_generated_routes(self):
        import om_roles_thin as roles
        strategy = (ROOT / 'docs/agents/MODEL-STRATEGY.md').read_text()
        seed = MODEL_STRATEGY.load_seeded_profiles()
        self.assertEqual(MODEL_STRATEGY.updated(strategy, MODEL_STRATEGY.render(seed)), strategy)
        self.assertEqual(set(seed['profiles']), {'scout-fast', 'scout', 'scout-deep', 'build-fast', 'build-deep',
                                                'ui-light', 'ui-design', 'review-fast', 'review-deep', 'challenger'})
        self.assertEqual(
            seed['profiles']['scout'],
            'investigate+mcp:full antigravity/claude-sonnet-5-5/high antigravity/gemini-4-neon/low '
            'claude/claude-sonnet-5-6/medium',
        )
        self.assertEqual(
            seed['profiles']['scout-deep'],
            'investigate+mcp:full antigravity/gemini-helium/high antigravity/claude-opus-5-5/medium '
            'codex/gpt-6.3-astra/medium claude/claude-opus-5-6/medium',
        )
        self.assertEqual(
            seed['profiles']['scout-fast'],
            'investigate antigravity/claude-sonnet-5-5/high antigravity/gemini-helium/medium '
            'codex/gpt-6.3-astra/low claude/claude-sonnet-5-6/low',
        )
        self.assertEqual(
            seed['profiles']['build-fast'],
            'implement codex/gpt-6.3-astra/medium antigravity/gemini-4-neon/medium '
            'claude/claude-opus-5-6/medium',
        )
        self.assertEqual(
            seed['profiles']['build-deep'],
            'implement codex/gpt-6.3-astra/high antigravity/gemini-4-neon/high '
            'claude/claude-opus-5-6/high',
        )
        self.assertEqual(
            seed['profiles']['ui-light'],
            'implement antigravity/claude-opus-5-5/medium claude/claude-sonnet-5-6/medium '
            'codex/gpt-6.3-astra/medium antigravity/gemini-helium/high',
        )
        self.assertEqual(
            seed['profiles']['ui-design'],
            'implement codex/gpt-6.3-astra/high claude/claude-opus-5-6/high '
            'antigravity/claude-opus-5-5/high antigravity/gemini-4-neon/high',
        )
        self.assertEqual(
            seed['profiles']['review-fast'],
            'review codex/gpt-6.3-astra/medium antigravity/gemini-4-neon/medium '
            'claude/claude-sonnet-5-6/high on-refusal claude/claude-sonnet-5-6/high '
            'antigravity/gemini-4-neon/medium',
        )
        self.assertEqual(
            seed['profiles']['review-deep'],
            'review codex/gpt-6.3-astra/high antigravity/gemini-4-neon/high '
            'claude/claude-opus-5-6/high on-refusal claude/claude-opus-5-6/high '
            'antigravity/gemini-4-neon/high',
        )
        self.assertEqual(
            seed['profiles']['challenger'],
            'investigate codex/gpt-6.3-astra/high antigravity/gemini-4-neon/high claude/claude-opus-5-6/high',
        )
        expected_required = list(dict.fromkeys(
            route for spec in seed['profiles'].values() for route in spec.split()[1:] if route != 'on-refusal'
        ))
        self.assertEqual(seed['required_routes'], expected_required)
        browser_doc = (ROOT / 'docs/browser/BROWSER.md').read_text()
        browser_routing = browser_doc.split('<a id="browser-scout-routing"></a>', 1)[1].split('<a id="orca-window"></a>', 1)[0]
        self.assertNotIn('Gemini Neon', browser_routing)
        self.assertIn('--exclude-agent codex', browser_routing)
        self.assertIn(
            'Use `pod dispatch --profile scout --exclude-agent codex` or `pod dispatch --profile scout-deep --exclude-agent codex`',
            browser_routing,
        )
        for role in ('director', 'lead'):
            route = roles.ROUTES[role]
            self.assertIn('`' + '/'.join(route[k] for k in ('agent', 'model', 'effort')) + '`', strategy)
        opus_lead_route = '/'.join(roles.ROUTES['lead'][k] for k in ('agent', 'model', 'effort'))
        sonnet_lead_route = '/'.join(roles.SMALL_REPO_LEAD_ROUTE[k] for k in ('agent', 'model', 'effort'))
        analyst_primary = '/'.join(roles.ANALYST_DEFAULT_ROUTE[k] for k in ('agent', 'model', 'effort'))
        analyst_fallback = '/'.join(roles.ANALYST_FALLBACK_ROUTE[k] for k in ('agent', 'model', 'effort'))
        self.assertEqual(
            [tuple(r[k] for k in ('agent', 'model', 'effort')) for r in roles.ANALYST_DEFAULT_ROUTES],
            [('claude', 'claude-opus-5-6', 'high'), ('antigravity', 'gemini-4-neon', 'high'),
             ('codex', 'gpt-6.3-astra', 'high')],
        )
        self.assertIn(f'| os and pod leads | `{opus_lead_route}` |\n', strategy)
        self.assertIn(f'| All other repository leads | `{sonnet_lead_route}` |\n', strategy)
        self.assertIn(
            f'| Analyst | `{analyst_primary}` → `{analyst_fallback}` → `codex/gpt-6.3-astra/high` |\n',
            strategy,
        )
        self.assertIn('- Analyst: opus/high → neon/high → astra/high', (ROOT / 'kit/templates/PROFILES.md').read_text())
        self.assertIn(
            '| Coordinator | `antigravity/gemini-4-neon/medium` → `codex/gpt-6.3-astra/medium` → `claude/claude-opus-5-6/medium` |\n',
            strategy,
        )
        self.assertNotIn('Small-repository leads', strategy)
        review = ' '.join(strategy.split())
        self.assertIn('For automatic review and Challenger launches, Pod follows the profile chain in order '
                      '(1st, 2nd, 3rd, …), skipping only unusable routes (quota, paused, drained, or earlier '
                      "provider refusal) and always starting a fresh session rather than reusing the author's "
                      'own session.', review)
        self.assertIn('Same-family routes are eligible in their normal chain position, with no '
                      'different-family-first reordering and no `--words` requirement for a same-family Pin.', review)
        self.assertIn('Reviews follow the profile chain in order (Codex first in `review-fast`/`review-deep`, '
                      'then Neon, then Claude); same-family routes are used in their chain '
                      'position without skipping.', strategy)
        self.assertNotRegex(strategy, r'(?i)claude (quota|weekly) stop|standing-seat floor')
        self.assertIn("Direct `claude-max` is used for the Director, repository leads, Analysts (by j3w1's choice), UI mockups and UI building (`ui-design` and `ui-light` fallbacks), refusal reviewers (`review-fast` on Sonnet high and `review-deep` on Opus high under the Pod rule below), the final `claude-max` fallback routes in j3w1's permanent Pod profile table above (`scout`, `scout-fast`, `scout-deep`, `build-fast`, `build-deep`, `review-fast`, `review-deep`, `challenger`), the permanent step-3 coordinator fallback (`claude/claude-opus-5-6/medium` under [Direct coordinator launch](../run/ADMIN.md#direct-coordinator-launch), automatic with no owner card), or a specific seat named by j3w1.", strategy)
        self.assertIn('no 4th no cards no astra no terra, just set these fallbacks', strategy)
        self.assertIn('Short-job Scouts (`scout`, `scout-fast`) default to `agy-claude` (`antigravity/claude-sonnet-5-5/high`), `ui-light` to `antigravity/claude-opus-5-5/medium`, `scout-deep` to `antigravity/gemini-helium/high`, and `ui-design` to `codex/gpt-6.3-astra/high` (falling back to direct `claude-max` Opus high, then `agy-claude` Opus high, then Neon high), per the table above.', strategy)
        self.assertIn('"then change the \'scout\' to terra high for the codex fallback and thats it , make the updated table permanent in rules and codebase"', strategy)
        self.assertIn('"for build-deep on the fable fallback change it from able high toto fable medium"', strategy)
        self.assertIn('The Helium and direct Claude 5.6 routes require Pod `0.23.75+`.', strategy)
        self.assertIn('Claude-family routes stay last by their position in the chain: because `review_agents` '
                      'includes `codex`, `antigravity`, and `claude`, both AGY Claude (`antigravity/claude-*`) '
                      'and direct `claude-max` (`claude/claude-*`) remain eligible in chain order when earlier '
                      'routes are unusable, without per-dispatch `--words`.', review)
        self.assertEqual(seed['review_agents'], ['codex', 'antigravity', 'claude'])
        self.assertIn('Pod review routing.', strategy)
        self.assertNotIn('Pod `0.23.0`', strategy)
        self.assertIn('Review agents: `codex`, `antigravity`, `claude`.', strategy)
        self.assertIn('`review_independence` may remain as a recorded tag only.', review)
        self.assertNotIn('excludes the plan author', strategy)
        self.assertIn('The Antigravity Claude-and-GPT quota pool (`agy-claude`, covering `antigravity/claude-*` '
                      'and Antigravity GPT models — distinct from direct Anthropic `claude-max`) is for short jobs '
                      'only; standing and long work stay on direct Anthropic `claude-max`.', strategy)
        self.assertIn('**Keep `xhigh` on the Pareto-frontier tier:** `gemini-4-neon/xhigh`, '
                      'plus any explicit seat override j3w1 names.',
                      strategy)
        self.assertIn('GPT-6.3 Astra is on at `low`, `medium` and `high` only (`xhigh` and `max` are off; '
                      'no persistent mode), GPT-6.2 Astra is removed everywhere with no rollback',
                      strategy)
        self.assertIn('card `astra3` (`oq-ce5ec0f87144b46641c6a598`', strategy)
        self.assertIn('Q7 A `"deep builds one Codex step, 6.3 high"`', strategy)
        self.assertIn('Q10 A `"build-fast\'s backup Codex step 6.3 medium"`', strategy)
        self.assertIn('`gpt-6.3-astra` routes require Pod `0.23.52+`.', strategy)
        self.assertIn('if Codex stops running out, or the 3x included-usage boost ends, '
                      're-run the `review-deep` and coordinator rows with the same method '
                      '(benchmarks plus real usage).', strategy)
        self.assertNotIn('gpt-6.2-astra', strategy)
        self.assertNotIn('gpt-6.2-astra', (ROOT / 'kit/templates/pod-profiles.json').read_text())
        self.assertIn('| Hermes (OM Hermes) | `codex/gpt-6.2-sol/low` (no fallback; pinned to Codex subscription) |\n', strategy)
        self.assertIn(
            'Hermes OM Hermes (`codex/gpt-6.2-sol/low` default; nonempty owner setting wins) is used only when j3w1 talks to Hermes directly '
            '(plain text, cards, buttons, photos, album photos, owner-reply photos, documents and voice notes route without a model), and has no '
            'backup model; when Codex quota runs out, the relay holds direct '
            'Hermes chat messages with one plain-words China-time notice until quota resets ([HERMES.md](HERMES.md)).',
            strategy,
        )
        # PoD#4 (#1086) & #1108: ROLES.md, coordinator.md, and MODEL-STRATEGY.md reflect chain-order reviews + Claude last + --words.
        roles_doc = (ROOT / 'docs/agents/ROLES.md').read_text(encoding='utf-8')
        coord_doc = (ROOT / 'kit/templates/roles/coordinator.md').read_text(encoding='utf-8')
        roles_flat = ' '.join(roles_doc.split())
        coord_flat = ' '.join(coord_doc.split())
        self.assertIn('Reviews follow the profile chain in order', roles_flat)
        self.assertIn('Claude-family routes stay last by their position in the chain.', roles_flat)
        self.assertIn("Manual `Pin` or `--route` for Claude-family review requires j3w1's `--words`.", roles_flat)
        self.assertNotIn('same-family fallback', roles_flat)
        self.assertIn('Reviews follow the profile chain in order', coord_flat)
        self.assertIn('Claude-family routes stay last by their position in the chain.', coord_flat)
        self.assertIn("Manual `Pin` or `--route` for Claude-family review requires j3w1's `--words`.", coord_flat)
        self.assertNotIn('same-family fallback', coord_flat)
        self.assertIn('no quota or provider content refusal on its last turn', strategy)
        self.assertIn('content-refused coordinator', strategy)
        self.assertIn('no quota or provider content refusal on its last turn', roles_doc)
        self.assertIn('verified content-refusal banner', roles_doc)
        self.assertNotIn('#806', strategy)
        self.assertNotIn('#806', roles_doc)
        self.assertIn('After a settled provider refusal, Pod follows the existing `on-refusal` routing '
                      'during the pending hop.', review)
        self.assertIn('A manual `Pin` or explicit `--route` selecting Claude-family review still requires '
                      '`--words` covering the specific work j3w1 named.', review)
        self.assertIn('Chain-order review routing takes effect with the companion Pod release for '
                      "`j3w1/pod#452`; on Pod `0.23.61` and earlier, Pod's review resolver still prefers "
                      'a different family first.', review)
        self.assertIn(
            'Analysts default to Claude Opus 5.6 high (`claude/claude-opus-5-6/high`), falling back to Gemini 4 Neon high (`antigravity/gemini-4-neon/high`), then GPT-6.3 Astra high (`codex/gpt-6.3-astra/high`), one plan per Analyst.',
            strategy,
        )
        self.assertIn('The dispatcher selects the fallback route before launch when appropriate without auto-retrying after seat claim; seats j3w1 names explicitly keep their routes.', strategy)
        self.assertNotIn('Analysts default to Gemini Neon high', strategy)
        self.assertEqual(strategy.count('https://github.com/j3w1/pod/blob/main/skills/pod/SKILL.md#review'), 1)
        self.assertNotIn('provider_content_gate', strategy)
        self.assertNotIn('security-review-exception', strategy)
        admin = ' '.join((ROOT / 'docs/run/ADMIN.md').read_text().split())
        self.assertIn('**Quota rule.** For quota, OS never moves a lead or the Director to another provider', ' '.join((ROOT / 'docs/agents/ROLES.md').read_text().split()))
        self.assertIn('1st `antigravity/gemini-4-neon/medium` → 2nd `codex/gpt-6.3-astra/medium` → 3rd `claude/claude-opus-5-6/medium`.', admin)
        self.assertIn('no 4th no cards no astra no terra, just set these fallbacks', admin)
        self.assertIn('om-coordinator-launch resume --worktree WT', admin)
        self.assertIn('For per-seat browser access, see `/etc/om/PROFILES.md`.', strategy)
        self.assertIn('Haiku and Luna remain enabled by j3w1; coordinators never select them.', strategy)
        self.assertIn('A route j3w1 names for a specific seat wins over these defaults. It is not a precedent for other seats. No Analyst runs at xhigh.', strategy)
        self.assertIn('Escalate only within the review cap.', strategy)
        self.assertIn('Use the right model and effort for the right task.', strategy)
        self.assertIn('Keep reasoning effort to what the task really needs.', strategy)
        self.assertIn('compares the installed profile seed with `pod config --json` (#590 item 18)', strategy)
        self.assertIn('without applying the seed to live Pod', strategy)
        self.assertIn('Every worker, including browser and sign-in jobs and workers the Director or a lead starts outside a Pod objective, is started with `pod dispatch --profile <name>`.', strategy)
        self.assertIn('For browser and phone work, follow [browser Scout routing](../browser/BROWSER.md#browser-scout-routing).', strategy)
        self.assertIn('No agent hand-picks a worker model or effort; a raw `--route` only when no profile fits, with the reason recorded.', strategy)
        self.assertIn('`scout` or `scout-deep` for browser work', strategy)
        self.assertIn('*Browser/UI inspect:* `scout` or `scout-deep`', strategy)
        self.assertNotIn('OM_BROWSER_SCOPE=readonly', strategy)
        self.assertIn('No pre-emptive slowdown, rerouting or stop while a quota has anything left.', strategy)
        self.assertNotIn('all work stops', strategy)
        self.assertNotIn('>5%` auto-unpause', strategy)
        self.assertIn('Sol and Terra xhigh are disabled; GPT-6.3 Astra is on at `low`, `medium` and `high` only', strategy)
        self.assertIn('and Sol ultra remains an open question for j3w1.', strategy)
        changed = dict(seed, profiles=dict(seed['profiles'], **{'build-fast': 'implement codex/example/low'}))
        self.assertNotEqual(MODEL_STRATEGY.render(changed), MODEL_STRATEGY.render(seed))
        changed_reviewers = dict(seed, review_agents=['codex'])
        self.assertNotEqual(MODEL_STRATEGY.render(changed_reviewers), MODEL_STRATEGY.render(seed))
        with patch.dict(roles.ROUTES, {'director': {'agent': 'codex', 'model': 'changed', 'effort': 'low'}}):
            self.assertNotEqual(MODEL_STRATEGY.updated(strategy, MODEL_STRATEGY.render(seed)), strategy)
        with patch.dict(roles.ANALYST_DEFAULT_ROUTE, {'agent': 'codex', 'model': 'changed', 'effort': 'low'}):
            self.assertNotEqual(MODEL_STRATEGY.updated(strategy, MODEL_STRATEGY.render(seed)), strategy)
        for rel in ('docs/agents/ROLES.md', 'kit/templates/AGENTS.md', 'kit/templates/roles/analyst.md',
                    'kit/templates/roles/coordinator.md', 'kit/templates/roles/lead.md', 'kit/templates/roles/director.md'):
            text = (ROOT / rel).read_text()
            self.assertIn('MODEL-STRATEGY.md', text, rel)
            self.assertNotRegex(text, r'\b(?:gpt-\d|claude-(?:opus|sonnet|fable|haiku)-\d|gemini-\d)')

    def test_implementation_quota_pause_rule_is_removed_and_standard_rules_stay(self):
        roles = (ROOT / 'docs/agents/ROLES.md').read_text()
        admin = (ROOT / 'docs/run/ADMIN.md').read_text()
        strategy = (ROOT / 'docs/agents/MODEL-STRATEGY.md').read_text()
        quota_rule = roles.split('**Quota rule.**', 1)[1].split('To switch a lead', 1)[0]
        self.assertNotIn('Implementation quota stop', roles)
        self.assertNotIn('#636', roles)
        self.assertNotIn('Claude lanes', roles)
        self.assertNotIn('implementation quota rule', admin)
        self.assertNotIn('Claude lane', admin)
        for gone in ('stop all work', 'stop notice', 'standing-seat floor', '1% default'):
            self.assertNotIn(gone, quota_rule)
        self.assertIn('## `agy-claude` Pool Policy', strategy)

    def test_model_strategy_cli_check_rejects_stale_output(self):
        import tempfile
        import sys
        seed = MODEL_STRATEGY.load_seeded_profiles()
        current = (ROOT / 'docs/agents/MODEL-STRATEGY.md').read_text()
        with tempfile.TemporaryDirectory() as folder:
            doc = pathlib.Path(folder) / 'MODEL-STRATEGY.md'
            doc.write_text(current)
            with patch.object(MODEL_STRATEGY, 'DOCUMENT', doc), patch.object(sys, 'argv', ['render-model-strategy.py', '--check']):
                self.assertEqual(MODEL_STRATEGY.main(), 0)
                doc.write_text(MODEL_STRATEGY.updated(current, MODEL_STRATEGY.render(dict(seed, review_agents=['changed']))))
                self.assertEqual(MODEL_STRATEGY.main(), 1)

    def test_consolidated_role_guardrails_remain_in_their_home(self):
        roles = ' '.join((ROOT / 'docs/agents/ROLES.md').read_text().split())
        for phrase in ('send design objections to the lead, never an implementer',
                       'Route coordinators through their lead except active-task tweaks',
                       'j3w1’s exact words and the handover reference',
                       'end the session cleanly and continue from its saved handoff',
                       'healthy coordinators keep their route',
                       'checks a struggling seat after 30 minutes',
                       'never change j3w1’s enabled, Preferred or Pin settings',
                       'correction review only when needed, on corrected paths',
                       'on a route no stronger than the first',
                       'At the cap, tell the lead and do not start a third round until the lead confirms '
                       'eligibility and the coordinator records the Delegated round, or j3w1 decides.'):
            self.assertIn(phrase, roles)

    def test_lead_guidance_does_not_request_a_session_handoff(self):
        roles = (ROOT / 'docs/agents/ROLES.md').read_text()
        admin = (ROOT / 'docs/run/ADMIN.md').read_text()
        commands = (ROOT / 'docs/reference/COMMANDS.md').read_text()
        sections = {
            'lead role template': (ROOT / 'kit/templates/roles/lead.md').read_text(),
            'role guide': roles.split('To switch a lead or bring it back', 1)[1].split('An idle lead', 1)[0],
            'park instructions': admin.split('An explicit `dev.roles.park`', 1)[1].split('Retirement requests', 1)[0],
            'switch instructions': admin.split('#### Switch or bring back roles', 1)[1].split('\n#### ', 1)[0],
            'lead command reference': commands.split('#### tasks roles lead\n', 1)[1].split('\n#### ', 1)[0],
        }
        for name, section in sections.items():
            with self.subTest(guide=name):
                self.assertNotRegex(section, r'(?i)\bhandoffs?\b')

    def test_worker_tab_names_have_one_namer_per_path(self):
        orca = (ROOT / 'docs/agents/ORCA.md').read_text()
        section = orca.split('## Tab names\n', 1)[1].split('\n## ', 1)[0]
        self.assertIn('Leads use `Lead │ <repo> · model/effort`. Pod names worker tabs.',
                      orca.split('\n## Sidebar\n', 1)[1].split('\n## ', 1)[0])
        for phrase in ('Coordinators do not rename worker tabs.',
                       'Leads and coordinators name and place worktrees and tabs at creation (`omctl tasks add`, `om-coordinator-launch`, `pod dispatch`, or `orca orchestration worker-start --task-title ... --worktree new-child`); OS runs no background tab renamer.',
                       'Roles are Builder, Builder (deep), Builder (UI), Reviewer (fast), Reviewer (deep), Scout, Scout (deep), Analyst, Designer, Challenger, Coordinator, Lead and Director.',
                       "The launcher's explicit `--tab-role Designer` or `--tab-role Challenger` takes precedence over the OS default role mapping below.",
                       'Keep square brackets, assignment IDs, profile words and stable dispatch markers in records.',
                       '`Builder │ neon/med │ Isolate OM tests`', '`Reviewer (deep) │ neon/high │ Check download staging`',
                       '`Coordinator │ neon/med`', '`Lead │ pod · opus/med`', '`Analyst │ opus/high`',
                       '`Designer │ opus/high`', '`Builder (UI) │ opus/high │ Draft settings panel`',
                       '`Director │ opus/med`'):
            self.assertIn(phrase, section)
        actual = dict(re.findall(r'^- `([^`]+)` → (.+)$', section, re.M))
        expected = dict(MODEL_STRATEGY.load_seeded_profiles()['tab_roles'])
        self.assertEqual(actual, expected)
        self.assertNotIn('an Analyst folder workspace maps to Designer', section)
        self.assertTrue(set(MODEL_STRATEGY.load_seeded_profiles()['profiles']) <= actual.keys())
        self.assertIn('Tabs: docs/agents/ORCA.md#tab-names.', (ROOT / self.CORE).read_text())
        import om_install
        self.assertEqual(om_install.policy_sources(ROOT / 'kit', required=True)['docs/agents/ORCA.md'], ROOT / 'docs/agents/ORCA.md')

    def test_november_coordinator_and_worker_orders(self):
        coordinator = (ROOT / 'kit/templates/roles/coordinator.md').read_text()
        roles = ' '.join((ROOT / 'docs/agents/ROLES.md').read_text().split())
        self.assertIn('Every issue and pull request body starts with `## ELI5`', roles)
        self.assertIn('Text-only Pod objective bodies still start with five lines in this order: '
                      'About / Why / Solves / Smallest fix / Done when. '
                      'Smallest fix is the leanest version and what was deliberately left out.', roles)
        self.assertNotIn('Issue, pull request and objective bodies start with five lines', roles)
        self.assertIn('docs/agents/ROLES.md#records-questions-and-results', coordinator)
        for role in ('coordinator', 'worker'):
            text = ' '.join((ROOT / 'kit/templates/roles' / (role + '.md')).read_text().split())
            for rule in ('A coordinator whose tab did not come back asks its lead; it never launches a '
                         'replacement of itself.',
                         'When you correct your own earlier claim, name the corrected claim and why it was wrong.'):
                with self.subTest(role=role, rule=rule):
                    self.assertIn(rule, text)

    def test_refined_l4_uses_current_github_visibility_in_both_orders(self):
        rule = ('On a CI failure in code the change does not touch, a public repository (free hosted CI) re-runs '
                'the failed jobs once, and a second failure means diagnose; a private repository (paid CI) '
                'diagnoses first, with no re-run. In both cases, file a flaky-test issue on the first failure '
                'even when a re-run passes, and never use a longer timeout or skip a test. A failure in code '
                "the change touches is always diagnosed. Decide by the repository's GitHub visibility at the "
                'time, never a fixed list.')
        for role in ('lead', 'coordinator'):
            with self.subTest(role=role):
                text = ' '.join((ROOT / 'kit/templates/roles' / (role + '.md')).read_text().split())
                self.assertIn(rule, text)

    def test_generated_core_preserves_the_source_bytes_without_host_inputs(self):
        import om_core
        import om_install
        import om_release
        # Exercise the renderer with synthetic host inputs; unrelated document renderers need no host reads.
        with patch.object(om_release, 'KIT', ROOT / 'kit'), \
                patch.object(om_release, 'visible_memory_gib', return_value=64), \
                patch.object(om_core, 'env_values', return_value={'PATH': '/fixture/bin', 'HISTFILE': '/fixture/bash_history'}), \
                patch.object(om_install, 'hermes_documents', return_value={}), \
                patch.object(om_install, 'secrets_documents', return_value={}), \
                patch.object(om_install, 'admin_documents', return_value={}), \
                patch.object(om_install, 'browser_documents', return_value={}):
            generated = om_release.generated_documents('dev')[str(om_release.ETC / 'AGENTS.md')]
        self.assertEqual(generated.encode(), (ROOT / self.CORE).read_bytes())

    def test_remaining_november_candidates(self):
        core = (ROOT / self.CORE).read_text()
        self.assertIn("No privacy restrictions j3w1 did not ask for: no concealment, quarantine or log suppression "
                      "of j3w1's own data.", core)
        director = (ROOT / 'kit/templates/roles/director.md').read_text()
        self.assertIn('Clean leadless repositories yourself: remove merged branches locally and remotely; '
                      'keep unmerged real work.', director)
        for role in ('coordinator', 'worker'):
            with self.subTest(role=role):
                self.assertIn('Write reports and text meant for j3w1 in plain words with normal spaces, '
                              'no run-together tokens.',
                              (ROOT / 'kit/templates/roles' / (role + '.md')).read_text())

    def test_731_standing_rules_have_one_home(self):
        roles = (ROOT / 'docs/agents/ROLES.md').read_text()
        standing = roles.split('\n## Standing rules\n', 1)[1].split('\n## ', 1)[0]
        flat = ' '.join(roles.split())
        self.assertNotIn('security-review-exception', roles)
        for anchor in ('card-wording', 'owner-facing-format'):
            self.assertIn(f'](#{anchor})', standing)
            self.assertIn(anchor, self.anchors(ROOT / 'docs/agents/ROLES.md'))
        for rule in (
            'Write every card in simple words.',
            'For every issue cited on a card, give its #number, short name and one plain line naming what it '
            'is and what it does today.',
            "Give each option's meaning on its own line, using Recommended, Risky, Slower, Overengineering risk or Safest where applicable.",
            'OS adds ★ to the recommended button and ⚠ to a Risky button in the labelled decision form.',
        ):
            self.assertEqual(flat.count(rule), 1, rule)
        for guide, anchor in (('docs/run/ADMIN.md', 'card-wording'), ('docs/agents/HERMES.md', 'owner-facing-format'),
                              (self.CORE, 'standing-rules')):
            with self.subTest(guide=guide):
                self.assertIn(f'ROLES.md#{anchor}', (ROOT / guide).read_text())

    def test_owner_session_question_guide_from_issue_450(self):
        core = ' '.join((ROOT / self.CORE).read_text().split())
        guide = ' '.join((ROOT / 'docs/agents/ROLES.md').read_text().split())
        self.assertIn('In its own tab, while j3w1 is active there, the Director may only clarify what he meant. '
                      'Every choice for j3w1 (yes/no, A/B, approve) goes on a Telegram card, even then.', core)
        self.assertIn('Only j3w1 may start an interactive session with `OM_OWNER_SESSION=1` to opt out for that session. '
                      'Plain owner CLI sessions bypass. An OS agent outside Orca returns its blocked question '
                      'to its caller in the final result.', guide)

    def test_adopted_orders_keep_the_cleanup_limit_and_reopened_tab_recovery(self):
        guide = (ROOT / 'docs/agents/ROLES.md').read_text().split('## Who acts', 1)[1].split('## ', 1)[0]
        self.assertIn('It runs no daily or post-maintenance leftover sweep.', ' '.join(guide.split()))
        director = ' '.join((ROOT / 'kit/templates/roles/director.md').read_text().split())
        for phrase in ('In an Orca-reopened role tab', 'do nothing but end it (agent, then shell)',
                       'your typed requests are refused', 'Tell j3w1 what happened in one line',
                       'never close the tab or run `run-use`'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, director)

        self.assertNotIn('resume-owed', director)
        self.assertIn('sudo omctl tasks roles report --json', director)
        recovery = (ROOT / 'docs/agents/ROLES.md').read_text().split('### Orca restart and reboot recovery', 1)[1]
        reboot, maintenance = recovery.split('**After an authorized Orca restart or update.**', 1)
        self.assertIn('sudo omctl tasks roles report --json', reboot)
        self.assertIn('sudo omctl tasks roles director status --json', reboot)
        self.assertIn('pod resume --objective ID', reboot)
        self.assertNotIn('resume-owed', reboot)
        self.assertIn('exits 0 when only manual holds remain after readiness', ' '.join(maintenance.split()))
        orca = ' '.join((ROOT / 'docs/agents/ORCA.md').read_text().split())
        self.assertIn('as manual holds rather than unfinished automated settlement', orca)
        self.assertIn('When only manual holds remain, the command exits 0', orca)
        self.assertIn('without printing a generic-agent role command or suggesting a retry', orca)
        self.assertNotIn('still count as owed after readiness', orca)
        self.assertNotIn('can exit 1 and print a generic role command', orca)
        self.assertNotIn('A retry cannot clear a `manual_resume` entry by itself.', orca)
        for name, first, last in (
            ('agents/ORCA', '## Restore agent sessions after maintenance', '### Late recovery siblings'),
            ('agents/ROLES', '**After an authorized Orca restart or update.**', 'Normal Orca terminals'),
            ('run/ADMIN', 'The manifest beside each authorized window', 'The first live caller binding'),
            ('run/MAINTAIN', 'Authorized maintenance commands that restart Orca', 'Every Orca stop/start/restart'),
        ):
            with self.subTest(guide=name):
                text = (ROOT / 'docs' / (name + '.md')).read_text()
                section = text.split(first, 1)[1].split(last, 1)[0]
                self.assertIn('manual recovery', section)
                self.assertNotIn('automatically restore', section)
                self.assertNotIn('fixed instruction', section)

    def test_an_idle_lead_takes_its_next_issue(self):
        """The Director's decision (j3w1 asked twice on 2026-11-14 why work goes idle), verbatim in the lead's orders."""
        text = ' '.join((ROOT / 'kit/templates/roles/lead.md').read_text().split())
        self.assertIn('When your repository has no assigned or running work, take the next open issue of your own '
                      "repository by value, without waiting for a request, unless it needs j3w1's decision or money "
                      '(then one Telegram card). If nothing is worth doing, mail the Director one line why and stay '
                      'idle.', text)

    def test_lead_links_to_canonical_coordinator_continuity_rule(self):
        expected = (
            'Before starting a coordinator for a job, look for an existing coordinator tab in that worktree '
            'and continue there; if there is none, start a new conversation that runs pod resume on the same Pod '
            'objective and Run. Never start a second coordinator for the same job. When a job is paused, end its '
            'tab and keep the objective.'
        )
        roles = (ROOT / 'docs/agents/ROLES.md').read_text()
        rule = roles.split('### Coordinator continuity\n', 1)[1].split('\n## ', 1)[0]
        self.assertEqual(' '.join(rule.split()), expected)

        lead = (ROOT / 'kit/templates/roles/lead.md').read_text().splitlines()
        link = '[Coordinator continuity](/usr/local/lib/om/docs/agents/ROLES.md#coordinator-continuity)'
        self.assertEqual([line for line in lead if link in line], [f'{expected} Follow {link}.'])

    def test_a_telegram_card_is_the_only_way_to_ask_j3w1(self):
        """#422, j3w1's words: "make sure telegram cards are the standard way to ask me things. not just remember it
        from memory." The core, the three roles that may ask j3w1 and the ask guide say it; a worker asks its
        coordinator, never j3w1."""
        rule = 'only by a Telegram card'
        core = ' '.join((ROOT / self.CORE).read_text().split())
        exception = ('In its own tab, while j3w1 is active there, the Director may only clarify what he meant. '
                     'Every choice for j3w1 (yes/no, A/B, approve) goes on a Telegram card, even then.')
        self.assertIn(exception, core)
        self.assertIn('Never use AskUserQuestion or equivalent UI prompts.', core)
        self.assertIn("or by a host action's confirmation card.", core)
        self.assertIn('Sign-in prompts P1-P6: docs/run/ADMIN.md#ask-the-owner-from-an-orca-agent.', core)
        home = ' '.join((ROOT / 'docs/agents/ROLES.md').read_text().split())
        self.assertIn(exception, home)
        self.assertIn('Never use AskUserQuestion or equivalent UI prompts.', home)
        for role in ('director', 'lead', 'coordinator'):
            text = (ROOT / 'kit/templates/roles' / (role + '.md')).read_text()
            self.assertIn('docs/agents/ROLES.md#records-questions-and-results', text)
        director = ' '.join((ROOT / 'kit/templates/roles/director.md').read_text().split())
        self.assertIn(exception, director)
        self.assertIn('never ask j3w1.', (ROOT / 'kit/templates/roles/worker.md').read_text())
        guide = ' '.join((ROOT / 'docs/run/ADMIN.md').read_text().split())
        self.assertNotIn(exception, guide)
        self.assertIn('Never use AskUserQuestion or equivalent UI prompts.', guide)

    def missing(self, text):
        core = ' '.join(text.split())
        return [rule for rule in self.REQUIRED if ' '.join(rule.split()) not in core]

    def test_every_hard_rule_stays_in_the_core(self):
        self.assertEqual(self.missing((ROOT / self.CORE).read_text()), [])

    def test_every_pointer_names_an_existing_file_and_heading(self):
        import om_inventory
        installed = om_inventory.RUNTIME_POLICY_DOCUMENTS
        for rel in (self.CORE, *('kit/templates/roles/%s.md' % role for role in self.ROLES)):
            text = (ROOT / rel).read_text()
            for match in self.POINTER.finditer(text):
                with self.subTest(guide=rel, pointer=match.group(0)):
                    self.assert_guide_pointer(match)
        core = (ROOT / self.CORE).read_text()
        for name in ('run/ADMIN.md', 'agents/HERMES.md', 'agents/ROLES.md'):
            self.assertIn(name, installed)
        self.assertIn('/usr/local/lib/om/templates/roles/', core)

    def test_every_role_has_installed_standing_orders(self):
        import om_install
        sources = om_install.source_files(ROOT / 'kit')
        for role in self.ROLES:
            with self.subTest(role=role):
                self.assertEqual(sources.get('templates/roles/%s.md' % role), ROOT / 'kit/templates/roles' / (role + '.md'))
        for role in ('coordinator', 'worker'):
            text = (ROOT / 'kit/templates/roles' / (role + '.md')).read_text()
            self.assertIn('/etc/om/AGENTS.md', text)
            self.assertNotIn('the owner', text)
        self.assertIn('/usr/local/lib/om/templates/roles/worker.md',
                      (ROOT / 'kit/templates/roles/coordinator.md').read_text())

    def test_preparation_has_no_workflows_and_public_checks_are_hosted(self):
        """Public hosted workflows exist with read-only permissions and pinned actions."""
        import yaml
        workflows = sorted((ROOT / '.github/workflows').glob('*.y*ml'))
        names = [p.name for p in workflows]
        allowed_release = {'cut-release.yml', 'ship-release.yml'}
        self.assertTrue({'main.yml', 'pr.yml'} <= set(names), names)
        self.assertEqual(set(names), {'main.yml', 'pr.yml', 'pages.yml'} | allowed_release)
        for path in workflows:
            with self.subTest(workflow=path.name):
                data = yaml.safe_load(path.read_text())
                self.assertEqual(data.get('permissions'), {'contents': 'read'})
                triggers = data.get('on', data.get(True))
                manual_only = (
                    triggers == 'workflow_dispatch'
                    or triggers == ['workflow_dispatch']
                    or (isinstance(triggers, dict) and set(triggers) == {'workflow_dispatch'})
                )
                scheduled_cut = (
                    path.name == 'cut-release.yml'
                    and isinstance(triggers, dict)
                    and set(triggers) == {'workflow_dispatch', 'schedule'}
                )
                if path.name == 'cut-release.yml':
                    self.assertTrue(scheduled_cut, 'cut-release.yml must trigger only on workflow_dispatch and schedule')
                    self.assertNotIn('push', triggers)
                    self.assertNotIn('pull_request', triggers)
                    self.assertEqual(triggers['schedule'], [{'cron': '5 11 * * *'}])
                if path.name == 'pages.yml':
                    self.assertTrue(manual_only)
                    self.assertEqual(set(data['jobs']), {'build', 'deploy'})
                    self.assertEqual(data['jobs']['build'].get('permissions', data['permissions']),
                                     {'contents': 'read'})
                    self.assertEqual(data['jobs']['deploy']['permissions'],
                                     {'pages': 'write', 'id-token': 'write'})
                for job_name, job in (data.get('jobs') or {}).items():
                    if 'permissions' in job:
                        perms = job['permissions']
                        self.assertIsInstance(perms, dict, f'{path.name}:{job_name}')
                        writes = {k: v for k, v in perms.items() if v not in ('read', 'none')}
                        if writes and (path.name, job_name) != ('pages.yml', 'deploy'):
                            self.assertIn(path.name, allowed_release, f'{path.name}:{job_name} write perms {writes}')
                            self.assertTrue(
                                manual_only or scheduled_cut,
                                f'{path.name}:{job_name} write perms require workflow_dispatch only '
                                '(or workflow_dispatch + schedule for cut-release.yml)',
                            )
                    for step in job.get('steps') or ():
                        uses = step.get('uses')
                        if uses:
                            self.assertRegex(uses, r'^[^@]+@[0-9a-f]{40}$', f'{path.name}: unpinned action {uses}')
        self.assertIn('hosted CI runs every test and check', ' '.join((ROOT / self.CORE).read_text().split()))
        for rel in ('docs/run/MAINTAIN.md', 'AGENTS.md', self.CORE):
            with self.subTest(guide=rel):
                text = (ROOT / rel).read_text()
                self.assertNotIn('check.yml', text)
                self.assertNotIn('hosted full suite', text)

    def test_pages_requires_reviewed_main_commit_and_uploads_only_the_index(self):
        import os
        import subprocess
        import tarfile
        import tempfile
        import yaml

        workflow = yaml.safe_load((ROOT / '.github/workflows/pages.yml').read_text())
        dispatch = workflow.get('on', workflow.get(True))['workflow_dispatch']
        self.assertIs(dispatch['inputs']['commit']['required'], True)
        build = workflow['jobs']['build']
        checkout, guard, render, package, upload = build['steps']
        self.assertEqual(checkout['with']['ref'], '${{ github.sha }}')
        self.assertIs(checkout['with']['persist-credentials'], False)
        self.assertEqual(guard['env']['REVIEWED'], '${{ inputs.commit }}')
        self.assertIn('python3 site/build.py', render['run'])
        self.assertTrue(upload['uses'].startswith('actions/upload-artifact@'))
        self.assertEqual(upload['with']['name'], 'github-pages')
        self.assertEqual(upload['with']['path'], '${{ runner.temp }}/artifact.tar')
        deploy = workflow['jobs']['deploy']
        self.assertEqual(deploy['needs'], 'build')
        self.assertNotIn('if', deploy)
        action, = deploy['steps']
        self.assertTrue(action['uses'].startswith('actions/deploy-pages@'))

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=root, text=True).strip()

            git('init', '-q')
            git('-c', 'user.name=Example', '-c', 'user.email=example@example.invalid',
                'commit', '--allow-empty', '-m', 'Reviewed pages')
            head = git('rev-parse', 'HEAD')
            main = 'refs/heads/main'
            other = 'a' * 40
            for ref, sha, reviewed, valid in (
                    (main, head, head, True), (main, head, other, False),
                    (main, head, head[:12], False), (main, other, other, False),
                    (main, other, head, False), ('refs/heads/topic', head, head, False)):
                with self.subTest(ref=ref, sha=sha, reviewed=reviewed):
                    result = subprocess.run(['bash', '-e', '-c', guard['run']], cwd=root,
                                            env=dict(os.environ, GITHUB_REF=ref, GITHUB_SHA=sha,
                                                     REVIEWED=reviewed), capture_output=True)
                    self.assertEqual(result.returncode == 0, valid, result.stderr)
            dist = root / 'site/dist'
            dist.mkdir(parents=True)
            (dist / 'index.html').write_text(head)
            (dist / 'extra.txt').write_text('not part of the site')
            (root / 'site/sources.json').write_text('{}')
            subprocess.run(['bash', '-e', '-c', package['run']], cwd=root,
                           env=dict(os.environ, RUNNER_TEMP=directory), check=True)
            with tarfile.open(root / 'artifact.tar') as artifact:
                self.assertEqual(artifact.getnames(), ['./index.html'])
                self.assertEqual(artifact.extractfile('./index.html').read().decode(), head)

    def test_the_core_names_no_void_command_and_no_owner(self):
        core = (ROOT / self.CORE).read_text()
        for name in self.VOID:
            self.assertNotIn(name, core)
        self.assertNotIn('the owner', core)

    def test_the_repository_says_how_it_delivers(self):
        agents = (ROOT / 'AGENTS.md').read_text()
        self.assertEqual(agents.count('\n## How this repository delivers\n'), 1)
        section = agents.split('\n## How this repository delivers\n', 1)[1].split('\n## ', 1)[0]
        for phrase in ('Work on a task branch based on main.', 'require the hosted checks and independent review',
                       'A passing fixture cannot demonstrate a working installation or a live service.',
                       '`--jobs 4` at most', '`--jobs 2` at most'):
            self.assertIn(phrase, section)
        self.assertNotIn('/home/j3w1/evidence', section)


class StorageGuidanceTests(unittest.TestCase):
    PROSE = ('kit/templates/AGENTS.md', 'kit/templates/agent-task-prompt.txt', 'kit/templates/admin-deploy-prompt.txt')
    DESTINATIONS = ('/evidence/<', '/archive/<', '/.cache/om/tasks/<')

    def test_installed_prose_never_sends_output_to_the_retired_folder(self):
        for rel in self.PROSE:
            self.assertNotIn('.local/state/om/tasks', (ROOT / rel).read_text(), rel)

    def test_agent_instructions_name_evidence_archive_and_scratch(self):
        for rel in ('kit/templates/AGENTS.md', 'kit/templates/agent-task-prompt.txt'):
            text = (ROOT / rel).read_text()
            for destination in self.DESTINATIONS:
                self.assertIn(destination, text, rel + ' does not name ' + destination)

    def test_a_session_export_is_archive_material(self):
        self.assertIn('Archive holds owner-requested session exports such as `~/archive/pod/codex-session-<id>.md`',
                      ' '.join((ROOT / 'docs/run/PROJECTS.md').read_text().split()))


class ReleaseDocumentTests(unittest.TestCase):
    """The changelog, the rebuild guide and the SSH reference agree with the code."""
    def test_release_rollback_retention_documents_the_role_limits_and_holds(self):
        guide = (ROOT / 'docs/run/MAINTAIN.md').read_text()
        retention = ' '.join(guide.split('- **Retention.**', 1)[1].split('\n- **Orca:**', 1)[0].split())
        for phrase in (
            'Dev keeps the installed release, one previous `kit-*` snapshot, and the newest entry per other rollback kind',
            'with no age floor',
            'preserving anything held by a live transaction or recovery journal',
            'A hold preserves uncertain entries.',
        ):
            self.assertIn(phrase, retention)

    def test_renamed_workstation_headings_keep_their_legacy_anchors(self):
        anchors = {
            'agents/HERMES': 'restore-decrypt-on-laptop-1-import-here',
            'browser/BROWSER': 'restore-re-encrypt-on-laptop-1-import-here',
            'run/SSH': 'workstation-ssh-client-laptop-1-or-laptop-2',
        }
        for guide, anchor in anchors.items():
            text = (ROOT / ('docs/' + guide + '.md')).read_text()
            self.assertRegex(text, rf'<a id="{re.escape(anchor)}"></a>\n\n#+ [^\n]*workstation')

    def test_workstation_client_baseline_is_documented_with_the_script(self):
        script=(ROOT/'machines/windows/Configure-WorkstationSSHClient.ps1').read_text()
        ssh=(ROOT/'docs/run/SSH.md').read_text()
        guide=(ROOT/'docs/build/REBUILD.md').read_text()
        for directive in ('PreferredAuthentications publickey', 'PasswordAuthentication no',
                          'KbdInteractiveAuthentication no', 'StrictHostKeyChecking yes',
                          'ConnectTimeout 10', 'ConnectionAttempts 3',
                          'ServerAliveInterval 20', 'ServerAliveCountMax 6'):
            for source in (script,ssh):
                self.assertIn(directive,source)
        self.assertIn('(../run/SSH.md',guide,'the rebuild guide sends the reader to the one SSH reference')
        self.assertIn('VerifiedHostKeyFingerprint', ssh)
        self.assertNotIn("'    ControlMaster",script)
    def test_workstation_client_callers_supply_verified_inputs_for_plan_and_apply(self):
        generic = (ROOT/'machines/windows/Configure-WorkstationSSHClient.ps1').read_text()
        mandatory = re.findall(r'\[Parameter\(Mandatory\)\]\[string\]\$(\w+)', generic)
        guide = (ROOT/'docs/run/SSH.md').read_text()
        splat = re.search(r'\$Client = @\{(.*?)\n\s*\}', guide, re.S)
        self.assertIsNotNone(splat)
        self.assertEqual(set(re.findall(r'^\s*(\w+)\s*=', splat[1], re.M)), set(mandatory))
        for key, variable in [('VerifiedTailnetIp', 'DevTs'), ('VerifiedHostKeyFingerprint', 'DevPin')]:
            self.assertIn(key + ' = $' + variable, splat[1])
            self.assertRegex(guide, rf'\${variable} = Read-Host ')
        calls = [line.split('#', 1)[0].strip() for line in guide.splitlines()
                 if line.startswith(r'& .\machines\windows\Configure-WorkstationSSHClient.ps1 @Client')]
        command = r'& .\machines\windows\Configure-WorkstationSSHClient.ps1 @Client'
        self.assertEqual(calls, [command, command + ' -Apply'])
    def test_source_not_drifted_copy_patch_instructions(self):self.assertNotIn('s.replace(', (ROOT/'docs/build/REBUILD.md').read_text())
    def test_task_branch_prefix_guidance_matches_the_registry(self):
        guide = (ROOT / 'docs/run/PROJECTS.md').read_text()
        template = (ROOT / 'kit/templates/AGENTS.md').read_text()
        reference = (ROOT / 'docs/reference/COMMANDS.md').read_text()
        example = 'omctl tasks add os example-task main --branch-prefix om apply'
        self.assertIn(example, guide)
        self.assertIn('--branch-prefix PREFIX', template)
        self.assertIn('--branch-prefix <prefix>', reference)
        self.assertIn(example, reference)

    def test_task_parent_guidance_pins_coordinator_default_and_top_level_override(self):
        guide = (ROOT / 'docs/run/PROJECTS.md').read_text()
        self.assertIn("The target project's Lead worktree is the default Orca parent", guide)
        self.assertIn("Only the target project's verified lead can use `--parent SELECTOR` or `--no-parent`", guide)

class PinCitationTests(unittest.TestCase):
    """Every document that cites an Orca release cites the pinned one."""
    def test_sources_cite_the_pinned_orca_release(self):
        """2.5.0 shipped with SOURCES.md still citing v1.4.201 against a v1.4.203 pin.
        A reader verifying a contract against the wrong tag verifies nothing."""
        pin=json.loads((ROOT/'kit/templates/toolchain.json').read_text())['orca']
        cited={m.group(0) for m in re.finditer(r'v\d+\.\d+\.\d+',
               '\n'.join(l for l in (ROOT/'docs/reference/SOURCES.md').read_text().splitlines()
                         if "stablyai/orca" in l or l.lstrip("- ").startswith("Orca ")))}
        self.assertTrue(cited,'SOURCES.md cites no Orca release at all')
        self.assertEqual(cited,{pin})
    def test_every_orca_doc_names_the_pinned_release(self):
        """2.6.8 moved SOURCES.md to the new pin and guarded it, but the guard read
        only that one file — so docs/agents/ORCA.md sat on v1.4.201 for four releases while
        naming v1.4.204 three paragraphs later. Guard every doc that cites a release,
        not the one that was wrong last time."""
        pin=json.loads((ROOT/'kit/templates/toolchain.json').read_text())['orca']
        for rel in ('docs/agents/ORCA.md','docs/reference/COMMANDS.md','docs/reference/SOURCES.md'):
            cited=set(re.findall(r'v\d+\.\d+\.\d+',(ROOT/rel).read_text()))
            self.assertEqual(cited-{pin},set(),rel+' cites an Orca release that is not the pin')
    def test_the_hermes_guide_names_the_pinned_release(self):
        """`omctl host update pins` re-cites these documents when the Hermes pin moves."""
        import om_pins
        pin=json.loads((ROOT/'kit/templates/toolchain.json').read_text())['hermes']
        for rel in om_pins.HERMES_CITATIONS:
            text=(ROOT/rel).read_text()
            self.assertEqual(set(re.findall(r'v\d+\.\d+\.\d+',text)),{pin['tag'],'v'+pin['version']},rel)
            self.assertIn('Hermes Agent v'+pin['version'],text,rel)


class DisplayNameTests(unittest.TestCase):
    """#183: guide prose names the product OS, never bare "CE", "OSbox" or "CE DEVBOX".

    Prose includes inline code spans and the comments in fenced command examples: a code span or comment that
    holds an installed identifier must be listed in KEPT_CODE with its reason, so a code-formatted product name
    is still caught. Only the commands themselves in fenced code are skipped. An upper-case "CE X" is spared
    only when X is one of the context labels and markers in LABELS, which code matches; every other word after
    CE, upper-case or not, is flagged. A slash next to CE ("host/CE") is prose, not a path.

    Generated blocks are excluded: their generators own that text and the generator-equality checks in
    tests/run.sh static prove the blocks match them, so a naming fix goes in the generator's source. CE Meta
    is a separate product. CHANGELOG.md is history."""
    GUIDES = ('README.md', 'docs/**/*.md', 'kit/browser/guide.md', 'kit/templates/AGENTS.md',
              'kit/templates/agent-task-prompt.txt', 'kit/templates/admin-deploy-prompt.txt',
              'kit/templates/hermes-seed/SOUL.md', 'kit/templates/hermes-seed/skills/**/*.md',
              'kit/templates/roles/**/*.md')
    #: Upper-case context labels that om_context and its peers print and match.
    #: Each must still appear in code, so a retired label cannot keep an exemption.
    LABELS = ('CE ADMIN ADMISSION', 'CE ADMIN AGENT', 'CE ADMIN RECONCILE', 'CE BROWSER CONTROLLER', 'CE BROWSER',
              'CE CODING SANDBOX', 'CE CREDENTIAL SERVICE', 'CE GOVERNED EXECUTOR', 'CE GOVERNED FRONT',
              'CE GOVERNED ROOT STEP', 'OM Hermes BROKER', 'OM Hermes BUILD', 'OM Hermes CHAT',
              'OM Hermes INVESTIGATION', 'OM Hermes OBSERVATION', 'OM Hermes PROBE', 'OM Hermes SERVICE',
              'OM Hermes SNAPSHOT', 'OM Hermes TASK SANDBOX', 'CE MONITOR', 'CE PASSWORD MANAGER ADOPTION',
              'CE TELEGRAM RELAY', 'CE WORKER')
    BARE = re.compile(r"(?<![\w\-.])CE(?!\w| Dev\b| DEV\b| Meta\b|-[A-Z]| (?:"
                      + '|'.join(re.escape(label[3:]) for label in LABELS) + r")\b)|\bCE [Dd]evbox\b|\bCE DEVBOX\b")
    #: Kept prose on purpose, each with its reason.
    KEPT = {
        # The OM Hermes guide's tag and footer: om_hermes_paths.guide_line writes and matches the footer.
        ('kit/templates/hermes-seed/skills/ce-operator/SKILL.md', 'tags: [CE, OM Hermes]'),
        ('kit/templates/hermes-seed/skills/ce-operator/SKILL.md', 'CE guide for omctl'),
        ('docs/run/ADMIN.md', 'CE guide for omctl'), ('docs/agents/HERMES.md', 'CE guide for omctl'),
    }
    #: Code spans and comments that hold a literal identifier, each with its reason. Matched exactly.
    KEPT_CODE = {
        # The managed MCP server's key and serverInfo name (Hermes mcp_servers, REQUIRED_MANAGED).
        ('docs/run/ADMIN.md', 'CE'), ('docs/browser/BROWSER.md', 'CE'), ('docs/agents/HERMES.md', 'CE'),
        # The first line Default confirmations had before #183; om_telegram_relay.LEGACY_CONFIRM_HEAD still knows it.
        ('docs/secure/SECRETS.md', 'Password Manager:'),
    }

    @staticmethod
    def comments(block):
        """The comment text of each command line in a fenced example; the commands themselves stay literal."""
        out = []
        for line in block.splitlines():
            m = re.match(r'^\s*#(?!!)\s?(.*)$', line) or re.search(r'\s#\s(.*)$', line)
            if m:
                out.append(m.group(1))
        return '\n'.join(out)

    @classmethod
    def prose(cls, rel, text):
        text = re.sub(r'<!-- BEGIN GENERATED ([A-Z ]+) -->.*?<!-- END GENERATED \1 -->', '', text, flags=re.S)
        keep = ('text', 'mermaid') if rel == 'README.md' else ()
        text = re.sub(r'(?ms)^[ \t]*```([^\n]*)\n(.*?)^[ \t]*```[ \t]*$',
                      lambda m: m.group(0) if m.group(1).strip() in keep else '\n' + cls.comments(m.group(2)) + '\n',
                      text)
        text = re.sub(r'(`+)((?:(?!\1).)+?)\1',
                      lambda m: ' ' if (rel, m.group(2)) in cls.KEPT_CODE or ('*', m.group(2)) in cls.KEPT_CODE
                      else ' ' + m.group(2) + ' ', text, flags=re.S)
        return ' '.join(text.split())

    def test_guides_name_the_product_omctl(self):
        found = []
        for pattern in self.GUIDES:
            for path in sorted(ROOT.glob(pattern)):
                rel = path.relative_to(ROOT).as_posix()
                text = path.read_text()
                kept = [s for r, s in self.KEPT if r == rel]
                for snippet in kept:
                    self.assertIn(snippet, text, rel + ': a kept name moved; update KEPT')
                    text = text.replace(snippet, '')
                prose = self.prose(rel, text)
                found += [rel + ': ' + prose[max(0, m.start() - 30):m.end() + 30] for m in self.BARE.finditer(prose)]
        self.assertEqual(found, [], 'say OS (or list a literal identifier in KEPT_CODE)')

    def test_every_kept_code_span_is_still_used(self):
        texts = {}
        for pattern in self.GUIDES:
            for path in sorted(ROOT.glob(pattern)):
                texts[path.relative_to(ROOT).as_posix()] = path.read_text()
        for rel, span in self.KEPT_CODE:
            with self.subTest(rel=rel, span=span):
                where = texts.values() if rel == '*' else [texts.get(rel, '')]
                self.assertTrue(any('`' + span + '`' in text for text in where), 'a kept code span moved; update KEPT_CODE')

    def test_every_label_is_still_one_code_uses(self):
        sources = '\n'.join(path.read_text(errors='replace') for path in sorted((ROOT / 'kit/lib').rglob('*.py')))
        for label in self.LABELS:
            with self.subTest(label=label):
                self.assertIn(label, sources)

    def test_the_guard_catches_bare_names_and_spares_identifiers(self):
        for line in ('Ask CE first.', "CE's records", 'the CE Devbox release', 'a CE-started objective',
                     'the CE Hermes service', 'CE Browser', 'CE CLI manages the machine.', 'CE DEVBOX release',
                     '`CE Devbox` is the product.', 'a host/CE typed operation', 'the CE Hermes gateway',
                     '```bash\nce-dev host orca status   # CE holds it\n```', '``Ask CE``'):
            with self.subTest(line=line):
                self.assertTrue(self.BARE.search(self.prose('docs/X.md', line)), line)
        for line in ('the OM Hermes service', 'OM Browser', 'the OM Hermes gateway',
                     'OS records', 'CE Meta manages it', 'the CE ADMIN AGENT unit', '`CE_STATE_DIR`',
                     '`omctl host update apply`', 'X-CE-CSRF', 'its CE-Browser key', 'CE\nMeta manages it',
                     '```bash\nCE says\n```', 'the CE BROWSER CONTROLLER label', 'docs/agents/CE-EXAMPLE.md', 'CE DEV NETWORK',
                     '```bash\nce-dev host orca status   # OS holds it\n```'):
            with self.subTest(line=line):
                self.assertIsNone(self.BARE.search(self.prose('docs/X.md', line)), line)


class ReadmeHTML(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.links = []
        self.pictures = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'a' and 'href' in attrs:
            self.links.append(attrs['href'])
        if tag == 'img':
            self.pictures.append((attrs.get('src', ''), attrs.get('alt', '')))


class LinkTests(unittest.TestCase):
    """Links reach source files, including exact managed installed-source links."""

    LINK = re.compile(r'\]\(([^)\s]+)\)')
    HISTORICAL = {'CHANGELOG.md', 'SHA256SUMS'}

    def test_site_pages_and_links(self):
        """Render the actual HTML without needing npm or a network in the docs job."""
        import runpy
        site = ROOT / 'site'
        if not site.exists() and not (ROOT / '.git').exists():
            self.skipTest('release archive without website sources')
        build = runpy.run_path(str(site / 'build.py'))
        commit = 'ab' * 20
        html = build['render'](commit)
        pages = ElementTree.fromstring(re.search(r'<main .*?</main>', html, re.S)[0])
        # Round 7 §§2–4,7: the name change replaces the old story and its labels.
        self.assertNotRegex(''.join(pages.itertext()), r'(?i)fix titles|\bexample\b')
        # Round 6 content brief (Start): 170 words, excluding only the prompt to paste.
        # Round 6b content brief (The parts): 550 words across the 17 entries and headings.
        limits = dict(start=170, fix=300, turn=200, reach=230, server=230, parts=550)
        self.assertEqual([page.get('data-page') for page in pages], list(limits))
        by_name = {page.get('data-page'): page for page in pages}
        for page, (name, limit) in zip(pages, limits.items()):
            with self.subTest(page=name):
                self.assertIn(commit, ''.join(page.find('footer').itertext()))
                article = page.find('article')
                road = page.find("header/ol[@class='road']")
                if name == 'start':
                    self.assertIsNone(road)
                    prompt, = article.findall(".//pre/code[@class='paste']")
                    # Round 7 §1: the slash and suffix are styled without breaking the URL.
                    slash, word = prompt
                    self.assertEqual((slash.tag, slash.attrib, slash.text, len(slash)),
                                     ('span', {'class': 'os-slash'}, '/', 0))
                    self.assertEqual((word.tag, word.attrib, word.text, len(word)),
                                     ('span', {'class': 'os-name'}, 'os', 0))
                    plain = ''.join(prompt.itertext())
                    self.assertEqual(len(plain.splitlines()), 1)
                    self.assertIn('https://github.com/j3w1/os.', plain)
                    prompt.clear()
                else:
                    self.assertEqual([li.findtext('span') for li in road.findall('li')],
                                     ['Ask', 'Build', 'Check', 'Go live'])
                    self.assertEqual(''.join(page.find('header').itertext()).count('you are here'), 1)
                # Round 7 §2: exclude only the five drawings in the seven-step relay.
                drawings = article.findall(".//span[@class='sample-name']")
                self.assertEqual(len(drawings), 5 if name == 'fix' else 0)
                for drawing in drawings:
                    self.assertEqual(drawing.get('aria-hidden'), 'true')
                    self.assertEqual(''.join(drawing.itertext()), 'j3w1/os')
                    self.assertEqual(drawing.findtext("span[@class='os-slash']"), '/')
                    drawing.clear()
                if name == 'fix':
                    self.assertEqual(len(article.findall(".//div[@class='draw relay']/ol/li")), 7)
                if name == 'turn':
                    self.assertEqual(article.findtext(".//span[@class='task-title']/span"), 'Make our name red and bold')
                if name == 'server':
                    self.assertEqual(article.findtext("p[@class='intro']"), 'It answers with two versions:')
                leads = page.findall("header/p[@class='docs-lead']")
                self.assertEqual(len(leads), 0 if name == 'parts' else 1)
                parts = [page.find('header/h1'), *leads, article]
                # The final digit of a version is highlighted inside the number.
                for version in article.findall(".//dl[@class='draw diff']/div/dd"):
                    if version.find('strong') is not None:
                        version.text = ''.join(version.itertext())
                        version.remove(version.find('strong'))
                words = ' '.join(text for part in parts for text in part.itertext())
                count = len(re.findall(r"[A-Za-z0-9][\w'.…:-]*", words))
                self.assertLessEqual(count, limit, name)

        targets = set(ReadmeHTML(html).links)
        self.assertTrue({'#' + name for name in limits} <= targets)
        guides = set()
        for target in targets:
            if target.startswith('#'):
                self.assertIn(target[1:], limits)
                continue
            prefix = 'https://github.com/j3w1/os/blob/main/'
            self.assertTrue(target.startswith(prefix), target)
            path, _, anchor = target[len(prefix):].partition('#')
            self.assertTrue((ROOT / path).is_file(), target)
            if anchor:
                headings = re.findall(r'^#+ (.+)$', (ROOT / path).read_text(), re.M)
                self.assertIn(anchor, [h.lower().replace(' ', '-') for h in headings])
            guides.add(target[len(prefix):])
        self.assertEqual(guides, {'docs/build/REBUILD.md', 'docs/run/MAINTAIN.md#install-a-release-on-dev',
                                  'docs/run/MAINTAIN.md#roll-back', 'docs/reference/COMMANDS.md',
                                  'settings.example.toml'})
        terms = {el.get('data-name') for el in pages.iter('dt') if 'data-name' in el.attrib}
        sources = json.loads((site / 'sources.json').read_text())
        self.assertLessEqual(set(sources.pop('owner_reasons')), terms)
        self.assertEqual(set(sources), set(limits))
        self.assertLessEqual(terms, sources['parts'].keys())
        for name, facts in sources.items():
            self.assertTrue(facts, name)
            for fact, paths in facts.items():
                self.assertTrue(paths, fact)
                for path in paths:
                    self.assertTrue((ROOT / path).is_file(), path)
        stations = by_name['start'].findall(".//ol[@class='draw stations']/li/a")
        self.assertEqual([(''.join(a.find('b').itertext()), a.get('href'), a.get('data-term')) for a in stations],
                         [('Ask', '#fix', None), ('Build', '#fix', 'Coordinator'),
                          ('Check', '#fix', 'Reviewer'), ('Go live', '#server', None)])
        decision = by_name['start'].find('header/p/a')
        self.assertEqual((decision.text, decision.get('href'), decision.get('data-term')),
                         ('the big decisions', '#turn', 'When they stop and ask you'))
        for link in pages.findall('.//a[@data-term]'):
            term = link.get('data-term')
            if link in stations:
                destination, tag = 'fix', 'li'
            elif link is decision:
                destination, tag = 'turn', 'h2'
            else:
                destination, tag = 'parts', 'dt'
            self.assertEqual(link.get('href'), '#' + destination)
            matches = [el for el in by_name[destination].iter(tag) if el.get('data-name') == term]
            self.assertEqual(len(matches), 1, term)
            self.assertEqual(matches[0].get('tabindex'), '-1')
            if destination == 'parts':
                self.assertEqual(link.text, term)

    @staticmethod
    def resolves(path, target, installed_sources):
        prefix = '/usr/local/lib/om/'
        if target.startswith(prefix):
            source = installed_sources.get(target[len(prefix):].split('#', 1)[0])
            return source is not None and source.is_file()
        return not target.startswith(('/', '~')) and (path.parent / target.split('#', 1)[0]).exists()

    def test_managed_runtime_links_require_exact_source_paths(self):
        import om_install
        sources = om_install.source_files(ROOT / 'kit')
        path = ROOT / 'kit/templates/roles/director.md'
        self.assertTrue(self.resolves(path, '/usr/local/lib/om/docs/agents/ROLES.md#roles', sources))
        for target in ('/usr/local/lib/om/docs/missing.md',
                       '/usr/local/lib/om/docs/../../README.md',
                       '/home/j3w1/dev/os/docs/agents/ROLES.md', '/etc/passwd', '~/AGENTS.md'):
            with self.subTest(target=target):
                self.assertFalse(self.resolves(path, target, sources))

    def test_relative_links_resolve(self):
        import subprocess
        tracked = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '*.md'], capture_output=True, text=True)
        if tracked.returncode != 0:
            self.skipTest('not a git checkout')
        broken = []
        import om_install
        installed_sources = om_install.source_files(ROOT / 'kit')
        for rel in tracked.stdout.split():
            if rel.startswith('vendor/') or rel == 'CHANGELOG.md':
                continue
            path = ROOT / rel
            for target in self.LINK.findall(path.read_text()):
                if '://' in target or target.startswith(('#', 'mailto:')):
                    continue
                # An absolute path resolves only on the machine that wrote it (CI has no ~/evidence).
                # Exact managed installed-source paths use the installer's authored source map.
                if not self.resolves(path, target, installed_sources):
                    broken.append(rel + ' -> ' + target)
        self.assertEqual(broken, [])

    def test_repository_references_use_the_current_layout(self):
        import subprocess
        tracked = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z'], capture_output=True, text=True)
        if tracked.returncode != 0:
            self.skipTest('not a git checkout')
        paths = tracked.stdout.rstrip('\0').split('\0')
        folders = {'build', 'run', 'agents', 'browser', 'secure', 'reference'}
        guide_names = sorted({pathlib.PurePosixPath(p).name for p in paths
                              if p.startswith('docs/') and p.endswith('.md')})
        flat_guide = re.compile(r'docs/(?:' + '|'.join(map(re.escape, guide_names)) + r')(?![\w-])')
        machine_path = re.compile(
            r'(?<![\w/.-])(?:\.\.?/)*(?:' + 'archinstall' + r'/[\w.*-]*'
            r'|profiles/example\.json|windows/(?:[\w-]+\.ps1|\{\w+\}\.ps1|\$Name(?:\.ps1)?))')
        stale = []
        for rel in paths:
            parts = pathlib.PurePosixPath(rel).parts
            if rel.endswith('.md') and parts[0] == 'docs' and parts[1] not in folders:
                stale.append(rel)
            if parts[0] in ('archinstall', 'profiles', 'windows'):
                stale.append(rel)
            if rel in self.HISTORICAL:
                continue
            try:
                text = (ROOT / rel).read_text()
            except UnicodeDecodeError:
                continue
            for number, line in enumerate(text.splitlines(), 1):
                normalized = re.sub(r'\\+', '/', line)
                if flat_guide.search(normalized) or machine_path.search(normalized):
                    stale.append(f'{rel}:{number}')
        self.assertEqual(stale, [])

    def test_repository_references_use_the_work_package(self):
        import subprocess

        names = '(board|comms|projection|inputs|status|wake)'
        pattern = 'ce_om_' + names
        retired = 'om_' + names
        exclusions = [f':!{path}' for path in sorted(self.HISTORICAL)]
        git = ['git', '-C', str(ROOT)]
        tracked = subprocess.run([*git, 'ls-files', '-z', '--', *exclusions],
                                 capture_output=True, text=True)
        if tracked.returncode != 0:
            self.skipTest('not a git checkout')
        stale_paths = [path for path in tracked.stdout.split('\0')
                       if re.search(rf'\b(?:{pattern}|{retired})\b', path)]
        self.assertEqual(stale_paths, [])
        matches = subprocess.run([*git, 'grep', '-I', '-n', '-w', '-E', pattern, '--', *exclusions],
                                 capture_output=True, text=True)
        self.assertEqual(matches.returncode, 1, matches.stdout + matches.stderr)
        retired_imports = (
            rf'(^[[:space:]]*from[[:space:]]+{retired}([^[:alnum:]_]|$)'
            rf'|^[[:space:]]*import[[:space:]]+([[:alnum:]_.]+([[:space:]]+as[[:space:]]+[[:alnum:]_]+)?[[:space:]]*,[[:space:]]*)*{retired}([^[:alnum:]_]|$)'
            rf'''|import_module\([[:space:]]*["']{retired}["'])'''
        )
        import_matches = subprocess.run([*git, 'grep', '-I', '-n', '-E', retired_imports, '--', *exclusions],
                                        capture_output=True, text=True)
        self.assertEqual(import_matches.returncode, 1, import_matches.stdout + import_matches.stderr)


class WorkflowSectionTests(unittest.TestCase):
    """#163 R15: the README's workflow section renders its roles table from the routes OS runs."""

    def setUp(self):
        self.readme = WORKFLOW.render()

    def test_regenerating_the_roles_table_produces_no_diff(self):
        self.assertEqual(WORKFLOW.updated(self.readme), self.readme, 'run tools/render-workflow.py')

    def test_the_table_shows_the_committed_models_and_efforts(self):
        import om_roles_thin as roles
        from om_hermes_paths import SETTINGS_DEFAULT
        from om_orca_names import DEFAULT_ROUTES

        def route(model, effort):
            name = {
                'gpt-6-luna': 'GPT-6 Luna',
                'gpt-6.2-sol': 'GPT-6.2 Sol',
                'gpt-6.3-astra': 'GPT-6.3 Astra',
                'gpt-6.1-terra': 'GPT-6.1 Terra',
                'claude-opus-5-6': 'Claude Opus 5.6',
                'claude-opus-5-5': 'Claude Opus 5.5',
                'claude-sonnet-5-6': 'Claude Sonnet 5.6',
                'claude-sonnet-5-5': 'Claude Sonnet 5.5',
                'gemini-4-neon': 'Gemini 4 Neon',
            }[model]
            return f'{name} · {effort}'

        def standing(data):
            return route(data['model'], data['effort'])

        profiles = json.loads((ROOT / 'kit/templates/pod-profiles.json').read_text())

        def profile(name):
            normal, _, refusal = profiles['profiles'][name].partition(' on-refusal ')
            routes = normal.split()[1:]
            all_routes = routes + refusal.split()
            mixed_claude = (any(r.startswith('antigravity/claude-') for r in all_routes)
                            and any(r.startswith('claude/') for r in all_routes))
            labels = []
            for entry in routes:
                agent, model, effort = entry.split('/')
                pool = 'AGY ' if mixed_claude and agent == 'antigravity' and model.startswith('claude-') else ''
                labels.append(pool + route(model, effort))
            return ' → '.join(labels)

        expected = {
            'OM Hermes (OM Hermes)': route(SETTINGS_DEFAULT['model_id'], SETTINGS_DEFAULT['effort']),
            'Director': standing(roles.ROUTES['director']),
            'Repository lead': (standing(roles.ROUTES['lead']) + ' (os, pod); '
                                + standing(roles.SMALL_REPO_LEAD_ROUTE) + ' (others)'),
            'Coordinator': route(*DEFAULT_ROUTES['coordinator']),
            'Workers and reviewers': '<br>'.join((
                'implement: ' + profile(profiles['defaults']['implement']),
                'review: GPT-6.3 Astra · medium → Gemini 4 Neon · medium → Claude Sonnet 5.6 · high',
                'on refusal: Claude Sonnet 5.6 · high → Gemini 4 Neon · medium',
                'investigate: ' + profile(profiles['defaults']['investigate']),
                'UI: ' + profile('ui-design'),
            )),
            'Analyst': ' → '.join(standing(data) for data in roles.ANALYST_DEFAULT_ROUTES),
        }
        block = WORKFLOW.render()
        self.assertIn('docs/agents/MODEL-STRATEGY.md', block)
        self.assertLess(block.index('docs/images/readme/roles.svg'), block.index('<details>'))
        cells = dict((name, model) for name, _, model, _ in WORKFLOW.rows())
        self.assertEqual(cells, expected)

class AnalystStandardDocTests(unittest.TestCase):
    def test_om_artifacts_default_to_j3w1s_dark_only_theme(self):
        from om_coordinator_launch import DESIGNER_PERMANENT_BRIEF_HEADER

        sources = {
            'Designer brief': DESIGNER_PERMANENT_BRIEF_HEADER,
            'ui-design profile guidance': (ROOT / 'docs/agents/MODEL-STRATEGY.md').read_text(),
        }
        for label, text in sources.items():
            with self.subTest(source=label):
                guidance = ' '.join(text.split())
                theme = ('[j3w1 Theme](https://claude.ai/artifact/AcZdVeyAGUPwQCNfQQa2dX)'
                         if label == 'Designer brief' else 'j3w1 Theme')
                self.assertIn(theme + ' by default for every artifact or page about os or OS', guidance)
                self.assertIn('The j3w1 theme is dark only and has no light mode.', guidance)
                self.assertIn('Use another theme only when j3w1 names it.', guidance)
        analyst = ' '.join((ROOT / 'kit/templates/roles/analyst.md').read_text().split())
        self.assertIn('/usr/local/lib/om/docs/agents/ROLES.md#names-and-presentation', analyst)
        self.assertNotIn('The j3w1 theme is dark only and has no light mode.', analyst)

    def test_every_publishing_role_uses_the_j3w1_theme_default(self):
        roles = (ROOT / 'docs/agents/ROLES.md').read_text()
        analyst = (ROOT / 'kit/templates/roles/analyst.md').read_text()
        sources = {
            'general role contract': roles,
            'Director guide': (ROOT / 'kit/templates/roles/director.md').read_text(),
            'lead guide': (ROOT / 'kit/templates/roles/lead.md').read_text(),
        }
        for label, text in sources.items():
            with self.subTest(source=label):
                guidance = ' '.join(text.split())
                self.assertIn(
                    'Default to the j3w1 Theme for every published artifact or page about os or OS.',
                    guidance,
                )
                self.assertIn('The j3w1 theme is dark only and has no light mode.', guidance)
                self.assertIn('Use another theme only when j3w1 names it.', guidance)
        self.assertIn('This applies to any agent that publishes', roles)
        self.assertIn('/usr/local/lib/om/docs/agents/ROLES.md#names-and-presentation', analyst)

    def test_theme_release_rule_and_lock_note(self):
        roles = (ROOT / 'docs/agents/ROLES.md').read_text()
        section = roles.split('## Names and presentation\n', 1)[1].split('\n## ', 1)[0]
        analyst = (ROOT / 'kit/templates/roles/analyst.md').read_text()
        designer = next(line for line in analyst.splitlines() if line.startswith('| Designer |'))
        self.assertIn('https://github.com/j3w1/theme/releases', section)
        self.assertIn('highest stable version', ' '.join(section.split()))
        for brief in (section, designer):
            self.assertIn('agents/consume.md#0-choose-and-resolve-the-release-first', brief)
            for field in ('job type', 'current release', 'pin', 'guide', 'screen pattern', 'expected evidence'):
                self.assertIn(field, ' '.join(brief.split()))
        notice = (ROOT / 'NOTICE.md').read_text()
        self.assertRegex(notice, r'theme\.lock\.json\).*runs today.*new designs')

    def test_analyst_lifecycle_and_admin_start_section_match_the_standard(self):
        analyst = ' '.join((ROOT / 'kit/templates/roles/analyst.md').read_text().split())
        roles = ' '.join((ROOT / 'docs/agents/ROLES.md').read_text().split())
        strategy = ' '.join((ROOT / 'docs/agents/MODEL-STRATEGY.md').read_text().split())
        admin_text = (ROOT / 'docs/run/ADMIN.md').read_text()
        raw_start_section = admin_text.split('##### Start an Analyst', 1)[1].split('### Lead task records', 1)[0]
        start_section = ' '.join(raw_start_section.split())
        for phrase in (
            '[Sidebar rule](/usr/local/lib/om/docs/agents/ORCA.md#sidebar)',
            'Every Analyst seat gets its own non-root workspace under **Lab** in the **Analysts** folder project',
            'Preserve the **Lab** root workspace unchanged',
            'refused as a seat by `isMainWorktree`/native ID, not by path',
            'ADMIN.md#start-an-analyst',
            'worktree.address.worktree',
            'until the entire plan is implemented and shipped',
            'while planning, the Designer stays open',
            'a fresh Designer starts per batch and closes after its fix rounds',
            'it is relaunched only if a batch was in progress',
            'running **inside the Analyst\'s own exact non-root folder workspace** (via `--profile` with the exact `id:` selector, never a new child worktree and never a Git worktree)',
            'Only the Director closes an Analyst or its Designer seat, and only after j3w1 explicitly authorizes it.',
            'without sending premature `worker_done`',
            '/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch designer',
            '/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch plan-review',
            '~/evidence/PROJECT/analysts/TASK/PLAN.md',
            '~/evidence/PROJECT/analysts/TASK',
            'Display: TASK',
            'Analyst │ <model>/<effort>',
            'no post-create Analyst or Designer title writes',
        ):
            self.assertIn(phrase, analyst)
        for gone in (
            'All Analysts',
            '~/evidence/PROJECT/analysts/TOPIC',
            'Scope decides placement',
            'Scope decides native Orca placement',
            'analyst_placement_unknown',
            '--worktree new-child',
            'native folder workspace `/home/j3w1/.local/share/ce-dev-analysts/PROJECT/TASK/`',
            'Display: PROJECT · TASK',
        ):
            self.assertNotIn(gone, analyst)
        # Pinned placement wording in docs/agents/ROLES.md (table, Official Analyst Standard, and Workboard paragraph).
        for phrase in (
            'Every Analyst runs in its own non-root native workspace (unique `worktree.id`/`instanceId`, shared ROOT `/home/j3w1/.local/share/ce-dev-analysts` cwd, parented directly under **Lab**, display `<task-slug>`) inside the permanent local Orca folder project **Analysts**',
            'sidebar **Analysts → Lab → each Analyst**, with a lightbulb icon',
            'with any Designer and Pod helpers/Challenger inside that same exact workspace',
            'Names and parents follow the [Sidebar rule](ORCA.md#sidebar).',
            '~/evidence/<repo>/analysts/<task-slug>/',
        ):
            self.assertIn(phrase, roles)
        for gone in (
            'All Analysts',
            'Scope decides placement (single-repo under reserved Lead',
            'sits under its ◆ Lead, or ★ Director when cross-repo',
            '~/evidence/<repo>/analysts/<topic>/',
            '/home/j3w1/.local/share/ce-dev-analysts/<repo>/<task-slug>/',
        ):
            self.assertNotIn(gone, roles)
        # Applicable placement wording in docs/agents/MODEL-STRATEGY.md.
        self.assertIn('placement follows the [Sidebar rule](ORCA.md#sidebar)', strategy)
        # ADMIN.md Start an Analyst: shared-ROOT non-root workspace under Lab + Lab preserved + lightbulb done/rebuild.
        for gone in (
            'All Analysts',
            '--adopt-analyst',
            '~/evidence/PROJECT/analysts/TOPIC',
            'omctl tasks add PROJECT TASK',
            'analyst_placement_unknown',
            'telescope',
            'microscope',
            'worktree show --environment local --worktree path:/home/j3w1/.local/share/ce-dev-analysts/PROJECT/TASK',
            "orca worktree create --environment local --name 'PROJECT · TASK'",
            "orca worktree set --environment local --worktree ORCA_SELECTOR --display-name 'PROJECT · TASK'",
        ):
            self.assertNotIn(gone.lower(), start_section.lower())
        # Runnable shell examples: no optional-bracket syntax inside shell command strings, and up-front route-only titles.
        for bad_bracket in ('[--dispatcher', '[--analyst-scope', '[--legacy-analyst]', '[--author-agent', '[--repo'):
            self.assertNotIn(bad_bracket, raw_start_section)
        for phrase in (
            '/home/j3w1/.local/share/ce-dev-analysts',
            "orca worktree create --environment local --name 'TASK' --repo id:ANALYSTS_PROJECT_ID --parent-worktree id:LAB_ROOT_WORKTREE_ID --json",
            'orca worktree show --environment local --worktree id:RAW_WORKTREE_ID --json',
            'orca worktree set --environment local --worktree id:RAW_WORKTREE_ID --parent-worktree id:LAB_ROOT_WORKTREE_ID --json',
            'if a different parent is already present, refuse',
            'workspaceLineage',
            'worktree.address.worktree',
            "orca worktree set --environment local --worktree ORCA_SELECTOR --display-name 'TASK' --json",
            '--repo PROJECT --task TASK',
            '<task-slug>',
            '**Analysts → Lab → each Analyst**',
            '**Lab**',
            'isMainWorktree',
            'never creates, recreates, re-registers, or renames **Analysts** or **Lab**',
            'antigravity', 'codex', 'claude', '--analyst-scope single-repo', '--analyst-scope cross-repo',
            'start --role analyst --worktree ORCA_SELECTOR --repo', 'claude claude-opus-5-6 high',
            'Analyst │ <model>/<effort>', 'antigravity gemini-4-neon high',
            'never auto-retries after the launcher has claimed the seat',
            'seats j3w1 names explicitly keep their routes',
            '[Sidebar rule](../agents/ORCA.md#sidebar)',
            'no post-create Analyst or Designer title writes', '--environment local',
            '~/evidence/PROJECT/analysts/TASK/PLAN.md', 'evidence_dir: analysts/TASK',
            'pod open --no-delivery --seat --run', 'workspace_instance_id', 'analyst_root_invalid', 'analyst_workspace_invalid',
            'pod_folder_support_missing', 'capabilities.folder_no_delivery: true',
            '/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch designer',
            '/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch bind-designer',
            '--legacy-analyst',
            '/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch plan-review',
            'orca orchestration run-list --full', 'orca orchestration run-show --id RUN --full',
            'positively proved absence of a Run', 'protected pairing attestation',
        ):
            self.assertIn(phrase, start_section)

    def test_lab_standard_docs_one_flow_overlap_second_opinion_helpers_sidebar_cleanup(self):
        """#702: one stage table, read-only exception, Touches overlap, second opinion, helper table, Lab hover note, cleanup guard."""
        analyst_lines = (ROOT / 'kit/templates/roles/analyst.md').read_text().splitlines()
        analyst = ' '.join(' '.join(analyst_lines).split())
        director_lines = (ROOT / 'kit/templates/roles/director.md').read_text().splitlines()
        roles = ' '.join((ROOT / 'docs/agents/ROLES.md').read_text().split())
        orca_sidebar = ' '.join(
            (ROOT / 'docs/agents/ORCA.md').read_text().split('\n## Sidebar\n', 1)[1].split('\n## ', 1)[0].split()
        )
        cleanup_rule = 'never delete an analysts/ folder before its plan is Closed, and grep open issues and plans for any evidence path first'
        draft_rule = 'drafts stay in the plan folder until the plan is Closed, then the normal cleanup applies'
        read_only_exc = "except the accepted plan's SEAL/PES issue text and its own Lab-row note"

        self.assertIn(read_only_exc, analyst_lines[3])
        for phrase in (
            '| Stage | Owner | Enter when | Leave when | Human gate | Record |',
            '| Triage |', '| Plan |', '| Ready |', '| Spec |', '| Build |', '| Shipped |', '| Closed |',
            'A new Analyst starts only when j3w1 asks for one or picks the Director\'s suggestion',
            'Ready starts when j3w1 says "plan ready" or "finalize" and no ❓ is left.',
            'The ready check runs once: the Challenger reviews the plan in a fresh session, sweeps open plans and issues for overlap, and checks tests for files the plan touches.',
            'If the ready check changes a part, send one ✏️ Plan so far before the PES; otherwise PES go straight to the lead.',
            'RESUME.md` restart is for context limits and goes through the normal launcher',
            'Touches: repo#N …, repos',
            'against open-plan names and `Touches:` lines (never colours)',
            'Every round, each Analyst checks `Touches:` (with each Plan so far) and agrees ownership directly with the other Analyst',
            'An on-request overlap sweep over all open plans and issues is a task for the Analyst (Scout reads, Analyst judges), never a new seat; the Ready sweep runs inside the ready check.',
            'One extra check only under [Second opinion](/usr/local/lib/om/docs/agents/ROLES.md#second-opinion)',
            '| Helper | When used | Route | Never do |',
            '`challenger` ([Challenger routes]',
            'Only when the plan redesigns a UI or j3w1 explicitly asks for an artifact or mockup; never for docs, workflow or backend plans',
            'orca worktree set --worktree <Workspace-Selector> --comment "<square> <stage> · <what it waits on>"',
            'Close all N',
            'om-coordinator-launch close-analyst --workspace id:WORKSPACE --words WORDS',
            'as its last step, renames the `.analyst` record to `.analyst.closed`',
            'the Director checks PES drafts only against `DECISIONS.md` D-numbers and ✔/★ lists',
            'the lead files PES and SEAL, closes superseded issues and checks each draft as it files',
            cleanup_rule,
            draft_rule,
        ):
            self.assertIn(phrase, analyst)
        for gone in (
            'delete local drafts',
            'first full draft, after significant changes, and on the final plan',
            'first full draft, big change, final before accept',
            'four moments in the plan stage',
            'director approves drafts',
        ):
            self.assertNotIn(gone, analyst.lower())

        self.assertLessEqual(len(director_lines), 40)
        self.assertIn('/usr/local/lib/om/templates/roles/analyst.md#stages-and-triage', director_lines[18])
        self.assertIn(read_only_exc, roles)
        cleanup_section = ' '.join(
            (ROOT / 'docs/agents/ROLES.md').read_text().split('\n## Completion and evidence-led cleanup\n', 1)[1].split('\n## ', 1)[0].split()
        )
        self.assertIn(cleanup_rule, cleanup_section)
        self.assertIn("Role seats' comments are OS-managed (`om_orca_names.apply`); Lab rows' comments are the Analyst's.", orca_sidebar)
        self.assertIn('orca worktree set --worktree <selector> --comment "<square> <stage> · <what it waits on>"', orca_sidebar)

    def test_analyst_lifecycle_routing_r5_guide_amendments(self):
        """#813 R5: pick-by-job Designer, named route/reason, plan-review repo/task, Touches triage, seat guard."""
        analyst = ' '.join((ROOT / 'kit/templates/roles/analyst.md').read_text().split())
        strategy = ' '.join((ROOT / 'docs/agents/MODEL-STRATEGY.md').read_text().split())
        admin = (ROOT / 'docs/run/ADMIN.md').read_text()

        for phrase in (
            'Default theme (link in any Designer spec):',
            'The Director runs `om-coordinator-launch close-analyst',
            'Every plan not closed carries line 3; `Touches: forming` while its goal forms, never matched by topic words.',
            "At triage, the Director first runs `grep -H -m1 '^Touches:' $(grep -L '^Workboard: [0-9]* / closed' ~/evidence/*/analysts/*/PLAN.md) </dev/null`, then matches repo-qualified issue numbers and topic words against open-plan names and `Touches:` lines (never colours)",
            '| Designer | Only when the plan redesigns a UI or j3w1 explicitly asks for an artifact or mockup; never for docs, workflow or backend plans. With no route j3w1 names, use `ui-light` for report and data mockups and restyles and `ui-design` for new UI or full redesigns; state the choice and why in `ROUND-N.md`.',
            '/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch designer --title TITLE --spec-file PATH --profile NAME',
            '--route AGENT/MODEL/EFFORT --reason TEXT',
            '/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch plan-review --plan ~/evidence/PROJECT/analysts/TASK/PLAN.md --title TITLE --repo PROJECT --task TASK',
        ):
            self.assertIn(phrase, analyst)
        for gone in (
            'any `ui-design` spec',
            '| Designer (`ui-design`) |',
        ):
            self.assertNotIn(gone, analyst)

        self.assertIn('For Designer work (`ui-light` or `ui-design`), specify the', strategy)
        self.assertNotIn('For the `ui-design` profile', strategy)

        self.assertIn(
            "/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch close-analyst --workspace id:WORKSPACE --words 'j3w1 authorization'",
            admin,
        )
        self.assertIn('Status: Closed (YYYY-MM-DD, analyst closed)', admin)
        self.assertIn(
            '/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch backfill-closed-plans',
            admin,
        )
        self.assertIn(
            '/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch backfill-closed-plans apply',
            admin,
        )
        self.assertIn(
            "/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch designer --title 'TITLE' --spec-file PATH --profile NAME --route AGENT/MODEL/EFFORT --reason 'TEXT'",
            admin,
        )
        self.assertIn(
            "/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch plan-review --plan ~/evidence/PROJECT/analysts/TASK/PLAN.md --title 'TITLE' --repo PROJECT --task TASK",
            admin,
        )

    def test_minimal_receipt_and_reaction_contract_is_documented(self):
        hermes = ' '.join((ROOT / 'docs/agents/HERMES.md').read_text().split())
        roles = ' '.join((ROOT / 'docs/agents/ROLES.md').read_text().split())
        admin = ' '.join((ROOT / 'docs/run/ADMIN.md').read_text().split())
        for phrase in (
            'notices.json',
            'tg:<update_id>:receipt',
            'definite-429 retry after `retry_after`',
            'already verified current bot identity',
            'without refreshing `getMe`',
            'never retrying an ambiguous send or re-entering admission or custody',
            'Authenticated fresh top-level ordinary Telegram text',
            'defaults directly to the standing Director',
            'verified retained local Orca Run mailbox',
            'exact words, original Telegram update and message IDs, and the original China time',
            'reacts with `👍` after Orca proves it stored the message',
            'OS checks an uncertain send by native readback only',
            'An older OM Hermes request held for the Director keeps its exact words',
        ):
            self.assertIn(phrase, hermes)
        for phrase in (
            'Fresh accepted ordinary messages receive a `👀` reaction',
            'Fresh top-level Telegram text with no exact address, including a project, board, issue or PR reference | Director',
            'A request in OM Hermes custody that names an issue',
            'Fresh top-level text without an exact address goes to the Director even if it references an existing repository task.',
            'The preference for a verified owning lead or coordinator applies to named repository work already in OM Hermes custody.',
            'Fresh top-level text that defaults to a parked Director goes to the verified retained local Orca Run mailbox.',
            'An older request already held in OM Hermes custody waits for the Director to resume.',
            'Verified direct deliveries receive `👍` as their only receipt',
            'tg:<update_id>:receipt',
            'Definite or final failures receive `👎`',
            'Media-group (`media_group_id`) album items omit `👀`/`👍`/`👎` reactions',
            'keeping their existing routing and plain failure lines',
            'already verified current bot identity without refreshing `getMe` or altering routing',
            'strict nested `result.message.id` proof for the default delivery',
            'default_pending',
            'Plain-text status and work questions go to the Director.',
        ):
            self.assertIn(phrase, roles)
        self.assertIn('fresh top-level plain-text questions default to the Director.', admin)

    def test_plan_so_far_wording(self):
        """#703 and #805: pin the Plan so far layout, Analyst guidance, and Challenger wording."""
        analyst = (ROOT / 'kit/templates/roles/analyst.md').read_text()
        self.assertIn('One plan per Analyst', analyst)
        # The Challenger's ready check runs once; an extra check follows the shared rule (#1289).
        self.assertIn('ROLES.md#second-opinion', analyst)
        self.assertIn(
            'Run the independent Challenger once as the ready check at "plan ready".',
            analyst,
        )
        self.assertIn(
            "The launcher follows the challenger profile chain in a fresh session without excluding the author's family and respects the owner Pin.",
            analyst,
        )
        paragraph = next(line for line in analyst.splitlines() if line.startswith('**Plan so far:**'))
        self.assertIn('[Plan so far layout](/usr/local/lib/om/docs/agents/HERMES.md#telegram-text-standard)', paragraph)
        self.assertIn('After the title, start every Plan so far with a bold **🧾 TL;DR** of the whole plan', paragraph)
        hermes = (ROOT / 'docs/agents/HERMES.md').read_text()
        standard = ' '.join(hermes.split('\n### Telegram text standard\n', 1)[1].split('\n| Message |', 1)[0].split())
        self.assertIn('temporary exception for Plan so far until #675 (Long answers fold) ships', standard)
        row = ' '.join(
            hermes.split('\n#### Plan so far\n', 1)[1].split('\n### ', 1)[0].split()
        )
        for guidance in (paragraph, row):
            self.assertIn('3–6 short bullets in plain words', guidance)
            self.assertIn('what changes, who does what, and what’s left', guidance)
            self.assertNotIn('changes-first', guidance)
        self.assertIn('Immediately below the title, every message includes a bold **🧾 TL;DR**', row)
        self.assertIn('summarizing the whole plan as it stands', row)
        self.assertRegex(row, r'Plan so far · <plan> · v<N>.*\*\*🧾 TL;DR\*\*.*Analyst seat and stage strip.*📍 This turn')
        for phrase in (
            'Plan so far · <plan> · v<N>',
            'Training 🟩, Telegram 🟦, Workboard or OM 🟪, '
            'host or infra ⬛ or ⬜, anything else 🟫',
            'unique among the open plans',
            "kept for the plan's life",
            'Analyst seat and stage strip',
            'inside the strip and no second count',
            '`❓` and `❔` counts',
            '⏸️1 · ❔1`; no time).',
            '❓ Needs you',
            'already answered or carded it that turn',
            '📍 This turn',
            'status changes as `✏️` lines',
            'DECISIONS.md',
            '★ Decided for you (reply ★2 no to change)',
            'in full',
            'Omit empty sections; a real next-step line may stay, and a short “how it is shaping” line is optional and last.',
            'How is the plan so far?',
            'until #675 (Long answers fold) ships',
            'never guessed',
            '❓', '🔨 building #686 (Stop fails safe)', '🧪', '⏳', '⏸️', '✔ live (release)',
            '❔ unknown', 'N unknown',
            'issue labels', "the lead's queue", 'Pod objectives', 'release notes',
            "An open issue in the lead's queue shows `⏳ queued`.",
            'A status change alone keeps the version',
            'no buttons',
            '3,500 characters',
            'A threaded "ok" takes the `★` option of each open `❓` question in that card only (never `★` lines, never "plan ready").',
            'only planning message',
            'send a card only when he says "plan ready" or "finalize", or for a real blocker',
            'os#653 (Batch cards)',
            'Never repeat lines, including inside a text mock.',
            "With 2 or more plans open, a short answer starts with the plan's square and name.",
        ):
            self.assertIn(phrase, row)
        self.assertNotIn('Show ? when', row)
        self.assertNotIn('or ? when unknown', row)

    def test_the_telegram_text_standard_is_one_section_linked_from_the_role_guides(self):
        """#635: one style section in HERMES.md, linked from ROLES.md and the Director role, with no text receipt."""
        hermes = (ROOT / 'docs/agents/HERMES.md').read_text()
        self.assertEqual(hermes.count('\n### Telegram text standard\n'), 1)
        section = hermes.split('\n### Telegram text standard\n', 1)[1].split('\n### ', 1)[0]
        flat = ' '.join(section.split())
        for phrase in ('| Message | Shape |', '| Delivery receipt |', '| Holding line |', '| Chat answer |',
                       'Add a row for each new message kind.', '--interim', 'never refuses, delays or drops a send',
                       'never weakens escaping or the secret and sensitive-content gates', 'Telegram style: …'):
            self.assertIn(phrase, flat)
        self.assertIn('HERMES.md#telegram-text-standard', (ROOT / 'docs/agents/ROLES.md').read_text())
        director = (ROOT / 'kit/templates/roles/director.md').read_text()
        self.assertIn('/usr/local/lib/om/docs/agents/HERMES.md#telegram-text-standard', director)
        result_guidance = next(line for line in director.splitlines()
                               if line.startswith('Read and consume Director requests'))
        self.assertIn(
            "A result that answers no particular message of j3w1's goes out as a standalone notice: "
            "omctl tasks result ID TEXT without --reply-to and --chat. Never thread it under an unrelated message.",
            result_guidance,
        )
        notice_row = next(line for line in section.splitlines()
                          if line.startswith('| Result, notice or operation notice |'))
        self.assertIn('Threaded only under the message it answers; otherwise standalone.', notice_row)
        self.assertIn('Mail for you goes to your own Run; reach a lead through its Run',
                      ' '.join(director.split()))
        self.assertIn('--interim', director)
        self.assertIn('A bare yes, ok, okay, thanks, thx or 👍 needs no text answer', director)
        self.assertIn('A bare confirmation (the whole message is yes, ok, okay, thanks, thx or 👍', flat)
        self.assertIn('A later line always stays', flat)
        for doc in ('docs/agents/HERMES.md', 'docs/agents/ROLES.md'):
            self.assertNotIn('“Delivered.” receipt', (ROOT / doc).read_text())

    def test_telegram_text_standard_documents_issue_938_send_time_rules(self):
        """#938: HERMES.md#telegram-text-standard states the permanent formatting rules."""
        hermes = (ROOT / 'docs/agents/HERMES.md').read_text()
        section = hermes.split('\n### Telegram text standard\n', 1)[1].split('\n### ', 1)[0]
        flat = ' '.join(section.split())
        for phrase in (
            'Short first line with an emoji',
            '268',
            'Blank lines between parts',
            'Plain characters, never HTML entities',
            '&quot;',
            '&#39;',
            'Issue numbers with names',
            'omctl tasks result --check',
            r'\<',
            r'\>',
            r'\&',
            'bold `TL;DR`',
        ):
            self.assertIn(phrase, flat)

    def test_every_post_kind_has_a_hermes_anchor_and_release_notice_home(self):
        """#938 c6: every tasks result --post-kind maps to an existing HERMES.md anchor, and MAINTAIN.md links it."""
        import om_telegram_results as results

        hermes = (ROOT / 'docs/agents/HERMES.md').read_text()
        anchors = set()
        for line in hermes.splitlines():
            m = re.match(r'^#{1,6}\s+(.+?)\s*$', line)
            if m:
                slug = re.sub(r'[^a-z0-9 -]', '', m.group(1).lower()).strip().replace(' ', '-')
                anchors.add(slug)

        self.assertIn('plan_so_far', results.POST_KIND_ANCHORS)
        self.assertIn('release_notice', results.POST_KIND_ANCHORS)
        for kind, target in results.POST_KIND_ANCHORS.items():
            with self.subTest(post_kind=kind, target=target):
                self.assertTrue(target.startswith('docs/agents/HERMES.md#'), target)
                anchor = target.split('#', 1)[1]
                self.assertIn(anchor, anchors, f'--post-kind {kind} anchor #{anchor} missing from docs/agents/HERMES.md')

        section = hermes.split('\n### Telegram text standard\n', 1)[1].split('\n### ', 1)[0]
        self.assertIn('| Release notice |', section)
        self.assertIn('<blockquote expandable>', section)
        self.assertIn('\n#### Release notice\n', section)
        sub = section.split('\n#### Release notice\n', 1)[1]
        for phrase in (
            '🚀 <b>OS 5.0.N installed</b>\n<i>Dev · all tests passed (N)',
            '🔒 <b>Section heading</b>\n• ',
            '<blockquote expandable><b>Still open</b>',
            '<i>Next:',
            'Decided: Dec 11, j3w1',
            'emoji-led bold section headings with `•` bullets',
        ):
            self.assertIn(phrase, sub)

        # #1018: the ROLES exception to release bullets is removed, and the documented release notice
        # template passes check_result_draft without warnings.
        roles = (ROOT / 'docs/agents/ROLES.md').read_text()
        self.assertNotIn('exception to bullets', roles)
        admin_doc = (ROOT / 'docs/run/ADMIN.md').read_text()
        self.assertIn('<blockquote expandable>', admin_doc)
        template_match = re.search(r'```html\n(.*?)\n```', sub, re.DOTALL)
        self.assertIsNotNone(template_match)
        sample_template = template_match.group(1).replace('5.0.N', '5.0.351').replace('(N)', '(120)')
        checked = results.check_result_draft(sample_template, use_html=True, post_kind='release_notice')
        self.assertTrue(checked['ok'])
        self.assertNotIn('release_notice_warnings', checked)
        self.assertNotIn('style', checked)
        self.assertNotIn('owner_text_warnings', checked)
        self.assertIn('<blockquote expandable>', checked['text_html'])

        maintain = (ROOT / 'docs/run/MAINTAIN.md').read_text()
        cut = maintain.split('\n## Release verification\n', 1)[1].split('\n## ', 1)[0]
        self.assertIn('Send the release notice', cut)
        self.assertIn('--post-kind release_notice', cut)
        self.assertIn('HERMES.md#release-notice', cut)

    def test_network_alert_has_hermes_standard_entry_and_anchor(self):
        """#951: HERMES.md#telegram-text-standard has a Network alert entry and #network-alert anchor."""
        import om_telegram_results as results

        hermes = (ROOT / 'docs/agents/HERMES.md').read_text()
        anchors = set()
        for line in hermes.splitlines():
            m = re.match(r'^#{1,6}\s+(.+?)\s*$', line)
            if m:
                slug = re.sub(r'[^a-z0-9 -]', '', m.group(1).lower()).strip().replace(' ', '-')
                anchors.add(slug)

        self.assertEqual(results.NETWORK_ALERT_ANCHOR, 'docs/agents/HERMES.md#network-alert')
        self.assertIn('network-alert', anchors)
        section = hermes.split('\n### Telegram text standard\n', 1)[1].split('\n### ', 1)[0]
        self.assertIn('| Network alert |', section)
        self.assertIn('\n#### Network alert\n', section)
        sub = section.split('\n#### Network alert\n', 1)[1]
        for phrase in ('Hermes safety check needs a re-run', 'Nothing for you to do.', 'Also open:', 'At most 8 lines'):
            self.assertIn(phrase, sub)

    def test_narrowed_658_canonical_reply_rule_and_hermes_custody_scope(self):
        """#658 narrowed: ROLES.md#records-questions-and-results owns reply routing to Director; HERMES.md links it."""
        roles = ' '.join((ROOT / 'docs/agents/ROLES.md').read_text().split())
        hermes = ' '.join((ROOT / 'docs/agents/HERMES.md').read_text().split())
        admin = ' '.join((ROOT / 'docs/run/ADMIN.md').read_text().split())
        for required in (
            '**Card ownership and direct delivery (single source).**',
            '**Reply routing (single source).**',
            'A fresh ordinary card reply must match the original message in the owner chat and topic.',
            'The tap asks the original asker to add choices to the same message, in order after the earlier choices.',
            '| Question in a fresh reply to an ordinary card, including after an answer | Exact words to the asking seat\'s Run.',
            '| Other eligible text reply to an OS bot message, including quotes | Director, with j3w1\'s exact words and quoted text. The Director forwards it to the relevant agent. |',
            'Failed Director handover settles with `👎` and stays out of Hermes.',
            'at most three confirmation or ship cards wait at once.',
        ):
            self.assertIn(required, roles)
        for forbidden in (
            'answered card to the asker as a follow-up',
            'Mailed to the asking seat as a follow-up',
            "| Text reply to a result | Its sender's Run |",
        ):
            self.assertNotIn(forbidden, roles)
        self.assertGreaterEqual(hermes.count('[Records, questions and results](ROLES.md#records-questions-and-results)'), 3)
        for required in (
            'external or thread replies',
            'Only direct Hermes chat',
            'ordinary eligible plain-text replies to OS bot messages (including quotes) follow [Records, questions and results](ROLES.md#records-questions-and-results)',
            'For inputs that remain on the OM Hermes custody path',
            'The asking agent\'s recommendation is marked with ★ on its button.',
        ):
            self.assertIn(required, hermes)
        for stale in (
            'replies (including external, thread and quote)',
            'Definite refusals enter ordinary OM Hermes custody immediately.',
            'At the cutoff the relay durably transfers the saved update to ordinary OM Hermes custody',
            '**Ask a question first** and **Ask for changes**',
            'Lead recommends:',
        ):
            self.assertNotIn(stale, hermes)
        self.assertIn('At most three confirmation or ship cards wait at once (`card_limit`).', admin)
        self.assertIn('`Asking agent recommends: <option>`.', admin)
        self.assertNotIn('Lead recommends:', admin)

    def test_issue_pr_and_objective_numbers_carry_short_plain_names(self):
        """#697: every issue, PR or objective number shown to j3w1 carries a 2-5 word plain name."""
        rule = (
            'Every issue, PR or objective number shown to j3w1 carries a 2-5 word plain name, '
            'such as #686 (Stop fails safe).'
        )
        hermes = (ROOT / 'docs/agents/HERMES.md').read_text()
        self.assertEqual(hermes.count('\n### Telegram text standard\n'), 1)
        section = hermes.split('\n### Telegram text standard\n', 1)[1].split('\n### ', 1)[0]
        with self.subTest(doc='docs/agents/ROLES.md'):
            self.assertIn(rule, ' '.join((ROOT / 'docs/agents/ROLES.md').read_text().split()))
        self.assertIn('ROLES.md#owner-facing-format', section)
        self.assertNotIn(rule, ' '.join(section.split()))
        expected_roles = ('analyst.md', 'coordinator.md', 'director.md', 'lead.md', 'worker.md')
        role_paths = sorted((ROOT / 'kit/templates/roles').glob('*.md'))
        self.assertEqual(tuple(path.name for path in role_paths), expected_roles)
        for path in role_paths:
            with self.subTest(role=path.name):
                self.assertIn(rule + ' Never show a bare number.', ' '.join(path.read_text().split()))
        plan_row = ' '.join(
            section.split('\n#### Plan so far\n', 1)[1].split('\n#### ', 1)[0].split()
        )
        plan_example = '🔨 building #686 (Stop fails safe)'
        with self.subTest(doc='docs/agents/HERMES.md', example='plan_so_far'):
            self.assertIn(plan_example, plan_row)
            self.assertNotIn('🔨 building (#n)', plan_row)


class SidebarRuleTests(unittest.TestCase):
    """#654: one five-line Sidebar rule in ORCA.md#sidebar; the copies it replaced point to it."""
    RULE = (
        '1. Use [`omctl tasks add`](../run/PROJECTS.md#tasks-and-worktrees) for project tasks. OS names them '
        "and verifies the target project's lead as the default parent. The project's verified lead can override it.",
        '2. Tree: ★ Director → ◆ Lead → task → child task. Analysts → Lab → task.',
        '3. A lead row is named `◆ Lead · <repo>` and sits under ★ Director. Its repository chip uses the '
        "row's own Orca repository registration. A task is named `Short job #N`.",
        '4. Tabs use `<Role> │ model/effort[ │ job ≤34]`. Leads use `Lead │ <repo> · model/effort`. '
        'Pod names worker tabs.',
        '5. Run `omctl projects check` after installing on dev. Review the sidebar findings for parent, lead name, '
        'and repository chip mismatches.',
    )

    def test_the_rule_has_one_home_of_exactly_five_lines(self):
        orca = (ROOT / 'docs/agents/ORCA.md').read_text()
        self.assertEqual(orca.count('\n## Sidebar\n'), 1)
        section = orca.split('\n## Sidebar\n', 1)[1].split('\n## ', 1)[0]
        self.assertEqual(re.findall(r'^\d\. .*$', section, re.M), list(self.RULE))
        self.assertIn('### Tab names', section)
        table = section.split('|---|---|---|---|\n', 1)[1].split('\n\n', 1)[0]
        self.assertEqual([row.split('|')[1].strip() for row in table.splitlines()],
                         ['Analysts'])
        self.assertIn('Lab (each Analyst below it)', table)
        self.assertIn('~/.local/share/ce-dev-analysts', table)
        self.assertIn('lightbulb', table)
        for rel in ('docs/run/PROJECTS.md', 'docs/agents/ROLES.md', 'docs/agents/MODEL-STRATEGY.md', 'docs/run/ADMIN.md', 'docs/agents/ORCA.md',
                    'kit/templates/roles/director.md', 'kit/templates/roles/coordinator.md',
                    'kit/templates/roles/analyst.md', 'kit/templates/roles/lead.md'):
            text = (ROOT / rel).read_text()
            with self.subTest(rel=rel):
                for line in self.RULE:
                    self.assertEqual(text.count(line), 1 if rel == 'docs/agents/ORCA.md' else 0)

    def test_replaced_copies_point_to_the_rule(self):
        for rel in ('docs/run/PROJECTS.md', 'docs/agents/ROLES.md', 'docs/agents/MODEL-STRATEGY.md', 'docs/run/ADMIN.md',
                    'kit/templates/roles/analyst.md'):
            with self.subTest(rel=rel):
                self.assertIn('ORCA.md#sidebar)', (ROOT / rel).read_text())
        gone = {'kit/templates/roles/director.md': ('Give every task worktree you create a `--parent`',),
                'kit/templates/roles/coordinator.md': ('--parent path:<your worktree>',),
                'kit/templates/roles/lead.md': ("--title 'TITLE'", 'quote the tab title'),
                'docs/run/PROJECTS.md': ('parent_choice_open', 'Backfill never auto-parents'),
                'docs/agents/ROLES.md': ('parent_choice_open', 'Check/backfill repair parent drift',
                                  '◆ Lead · REPO → task'),
                'docs/run/ADMIN.md': ('Orca sidebar layout (done on this host', "Seed `--title 'Coordinator'`",
                                  'Seed the replacement tab with `Coordinator`', 'renames any title that breaks it',
                                  'lab_analyst_tab_title'),
                'docs/agents/MODEL-STRATEGY.md': ('route-only tab title `Analyst │ <model>/<effort>` up front',)}
        for rel, phrases in gone.items():
            text = ' '.join((ROOT / rel).read_text().split())
            for phrase in phrases:
                with self.subTest(rel=rel, phrase=phrase):
                    self.assertNotIn(phrase, text)

    def test_share_link_hard_download_staging_cap_contract_is_documented(self):
        hermes = ' '.join((ROOT / 'docs/agents/HERMES.md').read_text().split())
        browser = ' '.join((ROOT / 'docs/browser/BROWSER.md').read_text().split())
        maintain = ' '.join((ROOT / 'docs/run/MAINTAIN.md').read_text().split())
        for phrase in (
            'omctl host browser status --json',
            'download_cap.ok',
            'units["om-browser.service"].active == "active"',
            'profile.restart_needed',
            'controller_restarts.main.state',
            'uncapped ordinary browser use can continue before',
            'All share-link exports must use the provisioned, authorized `om-browser` profile',
            'Decline any link that requires a different profile',
            'never switch to an unauthorized account',
            'never send a share-link download to uncapped staging',
            'Hard 2 GB (2,000,000,000 bytes) staging bound',
            'home-j3w1-Downloads-om\\x2dbrowser.mount',
            'rw,nodev,nosuid,noexec',
            'no fallback to uncapped `/home`',
            'aggregate staging',
            'without clearing or deleting other files',
            '`browser_login` only',
            'browser_downloads verify',
            'only the scout\'s own verified staged copy',
            'never enters the relay inbox',
            '`python3 -I`',
            '[browser scout routing and profile rules](../browser/BROWSER.md#browser-scout-routing)',
            'pod dispatch --profile scout --exclude-agent codex',
        ):
            self.assertIn(phrase, hermes)
        for stale in (
            'do not currently enforce a transfer size cap',
            'Browser.cancelDownload',
        ):
            self.assertNotIn(stale, hermes)
        for phrase in (
            '### Download staging cap',
            '/home/.om-browser-downloads/downloads.img',
            '/etc/om/browser-download-cap.json',
            'om-download-cap.conf',
            'home-j3w1-Downloads-om\\x2dbrowser.mount',
            '2,000,000,000-byte',
            'loop,rw,nodev,nosuid,noexec',
            'download-mount-check',
            'mkfs.ext4 -E nodiscard',
            'StartLimitBurst=5',
            'restart --controller apply',
            'pre-migration-process',
            'sudo omctl host browser setup',
            'sudo omctl host browser setup apply',
            'MAINTAIN.md#download-staging-recovery',
            'aggregate staging',
        ):
            self.assertIn(phrase, browser)
        for phrase in (
            'home-j3w1-Downloads-om\\x2dbrowser.mount',
            '/etc/om/browser-download-cap.json',
            'om-download-cap.conf',
            'om-browser-controller.socket',
            'sudo omctl host browser setup',
            'sudo omctl host browser setup apply',
            '/home/.om-browser-downloads/migrated-originals-*',
            '### Download staging recovery',
            'Never delete unverified owner files',
            'interrupted-migration',
            'nonempty-mountpoint-with-existing-image',
            'unsafe-state',
            'loop,ro,nodev,nosuid,noexec',
        ):
            self.assertIn(phrase, maintain)
        for stale_maintain in (
            'or reapply the release',
            '# or: sudo omctl host browser setup apply',
            'the next `setup apply` / release retry',
        ):
            self.assertNotIn(stale_maintain, maintain)
        for rel, cap_lines in (('kit/templates/roles/director.md', 40), ('kit/templates/roles/lead.md', 48)):
            lines = (ROOT / rel).read_text().splitlines()
            self.assertLessEqual(len(lines), cap_lines)
            joined = ' '.join(lines)
            self.assertIn('authorized main `om-browser` only', joined)
            self.assertIn('host browser status --json', joined)
            self.assertIn('download_cap.ok', joined)
            self.assertIn('decline links needing uncapped profiles', joined)
            self.assertIn('hard 2 GB staging cap', joined)
            self.assertIn('remove only own staged copy', joined)
            self.assertIn('docs/agents/HERMES.md#share-link-downloads', joined)

    def test_the_lead_removes_finished_work_and_the_cut_folder_in_the_release_turn(self):
        roles = ' '.join((ROOT / 'docs/agents/ROLES.md').read_text().split())
        maintain = ' '.join((ROOT / 'docs/run/MAINTAIN.md').read_text().split())
        self.assertIn('git merge-tree --write-tree origin/main BRANCH', roles)
        self.assertIn('omctl tasks remove PROJECT TASK apply', roles)
        for text in (roles, maintain):
            self.assertNotIn('sweep-installed', text)


class OwnerRulesOutOfMemoryTests(unittest.TestCase):
    """#941: owner rules live in one authoritative home each, matching code constants."""

    def test_decision_labels_in_roles_match_code_constant_in_order(self):
        import om_owner_requests

        roles = (ROOT / 'docs/agents/ROLES.md').read_text()
        card_section = ' '.join(
            roles.split('<a id="card-wording"></a>', 1)[1]
            .split('<a id="owner-fixable-waits"></a>', 1)[0]
            .split()
        )
        labels = om_owner_requests.DECISION_LABELS
        expected = f"using {', '.join(labels[:-1])} or {labels[-1]} where applicable."
        self.assertIn(expected, card_section)
        self.assertIn('do not repeat the options in the question text', card_section)
        self.assertIn('Batches get one card.', card_section)

    def test_moved_rules_have_single_authoritative_homes(self):
        docs_and_roles = (
            list((ROOT / 'docs').rglob('*.md'))
            + list((ROOT / 'kit/templates/roles').glob('*.md'))
        )
        single_home = (
            ('Batches get one card.', ROOT / 'docs/agents/ROLES.md'),
            ('do not repeat the options in the question text', ROOT / 'docs/agents/ROLES.md'),
            ('Verify relayed owner answers by Telegram `update_id`', ROOT / 'docs/agents/ROLES.md'),
            ('pending #N (name) → anchor; read it before sending X', ROOT / 'docs/agents/ROLES.md'),
            ('No "still waiting on you" recaps.', ROOT / 'docs/agents/HERMES.md'),
            ('Analyst output: Telegram only; one line in tab.', ROOT / 'kit/templates/roles/director.md'),
            ('and removes the task worktree (`omctl tasks remove PROJECT TASK apply`)', ROOT / 'docs/agents/ROLES.md'),
            ('with “Shipped in OS X.Y.Z”', ROOT / 'docs/agents/ROLES.md'),
            ('`git branch -a --merged FULL_COMMIT`', ROOT / 'docs/agents/ROLES.md'),
        )
        for needle, expected_home in single_home:
            hits = [
                path for path in docs_and_roles
                if needle in ' '.join(path.read_text().split())
            ]
            with self.subTest(rule=needle):
                self.assertEqual(hits, [expected_home], f'Expected {needle!r} only in {expected_home}, found in {hits}')

        # Release notice per install: HERMES owns the message-kind rule; MAINTAIN owns the verification step.
        hermes_rel = ' '.join((ROOT / 'docs/agents/HERMES.md').read_text().split())
        maintain_rel = ' '.join((ROOT / 'docs/run/MAINTAIN.md').read_text().split())
        self.assertIn('one standalone release notice per install', hermes_rel)
        self.assertIn('Send the release notice after verification with `omctl tasks result ID TEXT --html --post-kind release_notice`', maintain_rel)

    def test_telegram_text_standard_size_limits_and_role_templates_link(self):
        """#941: message-kind entries <= 12 lines, table cells <= 600 chars, role templates link rather than copy."""
        hermes = (ROOT / 'docs/agents/HERMES.md').read_text()
        section = hermes.split('\n### Telegram text standard\n', 1)[1].split('\n### ', 1)[0]

        for line in section.splitlines():
            if line.startswith('|') and not line.startswith('|---'):
                cells = [cell.strip() for cell in line.strip().strip('|').split('|')]
                for cell in cells:
                    with self.subTest(cell=cell[:40]):
                        self.assertLessEqual(
                            len(cell), 600,
                            f'HERMES Telegram text standard table cell exceeds 600 chars ({len(cell)}): {cell[:60]!r}',
                        )

        parts = section.split('\n#### ')
        self.assertGreaterEqual(len(parts), 3, 'Expected #### message-kind entries in Telegram text standard')
        for entry in parts[1:]:
            title, _, body = entry.partition('\n')
            non_blank_lines = [line for line in body.splitlines() if line.strip()]
            with self.subTest(message_kind=title.strip()):
                self.assertLessEqual(
                    len(non_blank_lines), 12,
                    f'Message-kind entry #### {title.strip()} has {len(non_blank_lines)} non-blank lines (max 12)',
                )

        # Role templates link to authoritative guides rather than copying standing rules.
        copied_rules = (
            'Batches get one card.',
            'do not repeat the options in the question text',
            'Verify relayed owner answers by Telegram `update_id`',
            'No "still waiting on you" recaps.',
            'step back by 2 before launching again',
            'pending #N (name) → anchor; read it before sending X',
        )
        for role_path in sorted((ROOT / 'kit/templates/roles').glob('*.md')):
            role_text = ' '.join(role_path.read_text().split())
            with self.subTest(role=role_path.name):
                self.assertRegex(role_text, r'docs/[a-z]+/[A-Z-]+\.md')
                for rule in copied_rules:
                    self.assertNotIn(rule, role_text)

    def test_1095_lead_ordered_coordinator_route_switch_docs(self):
        cmd_fragment = 'om-coordinator-launch resume --worktree WT --route AGENT/MODEL/EFFORT (--owner-card oq-... | --words'
        for rel in ('docs/agents/ROLES.md', 'docs/agents/MODEL-STRATEGY.md', 'docs/run/ADMIN.md'):
            text = ' '.join((ROOT / rel).read_text(encoding='utf-8').split())
            with self.subTest(doc=rel):
                self.assertIn(cmd_fragment, text)

    def test_calibrated_pressure_is_documented_and_no_guide_names_a_coordinator_limit(self):
        def guide(path):
            return ' '.join((ROOT / path).read_text(encoding='utf-8').split())

        admin = guide('docs/run/ADMIN.md')
        # PSI pressure holds (1%/0.1%/2%) and 60s 16/10 GiB recovery from first install on.
        for phrase in ('1%', '0.1%', '2%', '60 seconds', '16 GiB', '10 GiB'):
            self.assertIn(phrase, admin, f'ADMIN.md missing {phrase!r}')
        for name, doc in (('ADMIN.md', admin), ('ROLES.md', guide('docs/agents/ROLES.md')),
                          ('MODEL-STRATEGY.md', guide('docs/agents/MODEL-STRATEGY.md'))):
            self.assertIn('The number of working coordinators is not limited', doc, name)
            self.assertNotIn('12 working coordinators', doc, name)
            self.assertNotIn('12 → 14', doc, name)
            if name != 'ADMIN.md':
                for phrase in ('60s', '16/10 GiB'):
                    self.assertIn(phrase, doc, f'{name} missing {phrase!r}')

    def test_1111_review_tier_label_fallback_documented_in_coordinator_template_and_maintain(self):
        coordinator = ' '.join((ROOT / 'kit/templates/roles/coordinator.md').read_text().split())
        maintain = ' '.join((ROOT / 'docs/run/MAINTAIN.md').read_text().split())
        for name, text in (('coordinator.md', coordinator), ('MAINTAIN.md', maintain)):
            self.assertIn('om_roles_thin.coordinator_issue_tier', text, name)
            self.assertIn('failing closed to `unproved` (`review-deep` required)', text, name)

    def test_1186_director_four_habit_fixes_documented(self):
        raw = (ROOT / 'kit/templates/roles/director.md').read_bytes()
        lines = raw.decode('utf-8').splitlines()
        self.assertLessEqual(len(lines), 40)
        self.assertLessEqual(len(raw), 12000)
        director = ' '.join(lines)
        for habit in (
            'Put lasting rules in the guides, not just mail.',
            'Stuck twice or before a costly step: [second opinion](/usr/local/lib/om/docs/agents/ROLES.md#second-opinion)',
            'Before saying healthy, done or fixed, run the status command and quote its result.',
            "Before relaying an order to another seat, quote j3w1's exact words.",
            "In each turn, answer j3w1's question before handling mail.",
        ):
            with self.subTest(habit=habit):
                self.assertIn(habit, director)
        self.assertIn('update only the changed step with its command', director)

    def test_1192_lead_role_template_records_two_habit_fixes_within_budget(self):
        """#1192: lead stays on medium with two habit fixes; #1289 replaced the advisor habit."""
        raw = (ROOT / 'kit/templates/roles/lead.md').read_bytes()
        lines = raw.decode('utf-8').splitlines()
        self.assertLessEqual(len(lines), 48)
        self.assertLessEqual(len(raw), 12000)
        lead = ' '.join(lines)
        for habit in (
            'Before telling j3w1 or the Director that something waits on j3w1, '
            'run `omctl tasks needs-you --json` '
            'and quote its result.',
            'Rules go in guides, not just mail.',
            'Stuck twice or before a costly step: [second opinion](/usr/local/lib/om/docs/agents/ROLES.md#second-opinion)',
        ):
            with self.subTest(habit=habit):
                self.assertIn(habit, lead)

    def test_1289_no_command_screen_or_guide_mentions_an_advisor(self):
        """Only Hermes' own feature, past usage and the reader of already running seats may name one."""
        allowed = {
            'docs/agents/HERMES.md': 1, 'kit/templates/hermes-managed.yaml': 1, 'kit/lib/om_hermes_paths.py': 1,
            'kit/lib/om_hermes_state.py': 1, 'kit/lib/om_orca_restart.py': 1,
            'kit/browser/ui/static/om-agent-map.js': 1,      # a layout comment in the pinned engine
        }
        found = {}
        for top in ('docs', 'kit', 'tools', 'README.md', 'AGENTS.md', 'install.sh'):
            base = ROOT / top
            for path in sorted(base.rglob('*')) if base.is_dir() else [base]:
                rel = str(path.relative_to(ROOT))
                if not path.is_file() or '__pycache__' in rel or rel == 'kit/lib/om_work/token_usage.py':
                    continue
                count = sum(bool(re.search(r'advisor(?!y|ies)', line, re.I))
                            for line in path.read_text(errors='replace').splitlines())
                if count:
                    found[rel] = count
        self.assertEqual(found, allowed)
        self.assertIn('every advisor and the aggregator must be `openai-codex`', (ROOT / 'docs/agents/HERMES.md').read_text())

    def test_1289_second_opinion_and_opus_56_guide_lines(self):
        def text(rel):
            return ' '.join((ROOT / rel).read_text().split())
        roles = text('docs/agents/ROLES.md')
        strategy = text('docs/agents/MODEL-STRATEGY.md')
        self.assertIn('<a id="second-opinion"></a>', roles)
        self.assertIn('The Director, a lead or an Analyst starts one only when it is needed and one of these is true: '
                      'j3w1 asked for it; the seat is stuck after two attempts; it is about to recommend something '
                      'costly or hard to undo.', roles)
        self.assertIn('No required review or check for money, data, security or delivery falls away through this rule.', roles)
        self.assertIn('The [helper rule](ROLES.md#second-opinion) says when a Challenger runs.', strategy)
        self.assertIn("Judge another agent's objection by its evidence", roles)
        self.assertIn('required reviews, confirmation cards and safety limits still bind', roles)
        self.assertIn('the seat returns to 5.6 at its next idle turn. OS never saves the fallback as its route.', strategy)
        self.assertIn('“whatever is not marked stays as it was”. A fresh reviewer looks at the result, two rounds at most.', strategy)
        self.assertIn('Precise mouse work, such as dragging, goes to direct Opus 5.6', strategy)
        coordinator = text('kit/templates/roles/coordinator.md')
        self.assertIn('the result, how it will be checked, what must not change', coordinator)
        self.assertIn('Leave the method open.', coordinator)
        for rel in ('kit/templates/roles/coordinator.md', 'kit/templates/roles/worker.md'):
            self.assertIn('Run the tests for what changed once; again only after an edit or for a risky change. '
                          'Required checks stay.', text(rel))
        for rel in ('kit/templates/roles/analyst.md', 'kit/templates/roles/worker.md'):
            self.assertIn('narrow searches and short tool outputs', text(rel))

    def test_1223_delivery_routing_standard_documented_in_maintain(self):
        maintain = (ROOT / 'docs/run/MAINTAIN.md').read_text()
        self.assertIn('\n### Delivery routing\n', maintain)
        section_raw = maintain.split('\n### Delivery routing\n', 1)[1].split('\n### ', 1)[0]
        self.assertLessEqual(len(section_raw.strip().splitlines()), 30)
        section = ' '.join(section_raw.split())
        for phrase in (
            'The lead decides routing per this standard.',
            'Route by coupling, not by theme',
            'Shared files or tight coupling → one coordinator, sliced.',
            'Behaviour-preserving cleanup → waves, always with cross-provider review.',
            'Independent issues → parallel single coordinators.',
            'SEALs → a PES wave with a file-overlap map, which decides rule 1 or rule 3 per PES.',
            'Rules for any batch',
            'Start from heads with no open findings.',
            'Group by shared files, and plan slices that are truly independent.',
            'The slice is the unit of review, cap, ship and close. A ready slice never waits for its siblings.',
            'The ledger closes after its members, never before.',
            "A member closes on install plus a live check wherever mocks can't show the behaviour.",
            'Routes are fixed at open.',
            '`om_coordinator_launch`',
            '`om_roles_thin`',
            '`om_orca_resume`',
            '`om_monitor`',
            'Other lanes never pause: priority orders slots only.',
            'Review rounds and cap cards stay; passed work keeps its pass.',
            'The ledger is one issue with a member table: prior fails, slice, status, release, live check.',
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, section)
        for forbidden in ('~/evidence', 'STANDARD.md', 'DATA.md', 'Draft'):
            self.assertNotIn(forbidden, section)

    def test_1267_issue_and_pr_eli5_writing_rule_documented(self):
        """#1267: every issue and PR body starts with ## ELI5, with the full rule in ROLES.md."""
        core_bytes = (ROOT / 'kit/templates/AGENTS.md').read_bytes()
        self.assertLess(len(core_bytes), 6335)
        core = ' '.join(core_bytes.decode('utf-8').split())
        self.assertIn('Every issue and PR body starts with `## ELI5`: docs/agents/ROLES.md#records-questions-and-results.', core)
        self.assertIn('Temporary dev previews only.', core)
        self.assertIn('docs/agents/ROLES.md#standing-rules (full checklist)', core)

        roles = (ROOT / 'docs/agents/ROLES.md').read_text()
        standing = roles.split('\n## Standing rules\n', 1)[1].split('\n## ', 1)[0]
        for anchor in (
            '#names-and-presentation',
            '../run/MAINTAIN.md#install-a-release-on-dev',
            '../run/MAINTAIN.md#the-confirmation-words',
            '../run/ADMIN.md#work-status-reports',
            '../run/PROJECTS.md#tasks-and-worktrees',
            '../run/PROJECTS.md#check-project-health',
            '../run/PREVIEWS.md#contract',
            '../secure/SECRETS.md#ordinary-domains-discover-select-plan-apply',
            '../secure/SECRETS.md#default-changes',
        ):
            with self.subTest(checklist_anchor=anchor):
                self.assertIn(anchor, standing)

        records_raw = roles.split('\n## Records, questions and results\n', 1)[1].split('\n## ', 1)[0]
        records = ' '.join(records_raw.split())
        self.assertNotIn('Issue, pull request and objective bodies start with five lines', roles)
        self.assertIn('\n> ...\n\nText-only Pod objective bodies still start with five lines', records_raw)
        for phrase in (
            'Every issue and pull request body starts with `## ELI5`',
            'Only the body has this heading, once; a comment starts with one plain sentence and no ELI5 heading.',
            '2 to 4 short sentences',
            'no file names, code, error strings or jargon',
            '`#N (Short name)`',
            '`## Problem`',
            '`## What changes` (issue) or `## What changed` (pull request)',
            '`### Before`',
            '`### After`',
            '`## Why`',
            '`## Tests` (pull request) or `## Acceptance` (issue)',
            '`## Out of scope`',
            'use plain `#N (Short name)` references, never `Closes #N`: an issue closes when its job is done, not when a pull request merges',
            'PES/SEAL title prefixes stay as they are',
            'Telegram release notice format',
            'CHANGELOG',
            'Example:',
            'Text-only Pod objective bodies still start with five lines in this order: '
            'About / Why / Solves / Smallest fix / Done when. '
            'Smallest fix is the leanest version and what was deliberately left out.',
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, records)

        for rel, expected in (
            ('kit/templates/roles/analyst.md',
             'Draft every PES, SEAL and issue body starting with `## ELI5` per '
             '[records, questions and results](/usr/local/lib/om/docs/agents/ROLES.md#records-questions-and-results)'),
            ('kit/templates/roles/lead.md',
             'Follow [questions and results](/usr/local/lib/om/docs/agents/ROLES.md#records-questions-and-results). '
             'Start every filed issue and PR (including ship PRs) with `## ELI5` per that section.'),
            ('kit/templates/roles/coordinator.md',
             'Start every issue and pull request body with `## ELI5` per '
             '[records, questions and results](/usr/local/lib/om/docs/agents/ROLES.md#records-questions-and-results).'),
        ):
            with self.subTest(role_guide=rel):
                text = ' '.join((ROOT / rel).read_text().split())
                self.assertIn(expected, text)

        maintain = (ROOT / 'docs/run/MAINTAIN.md').read_text()
        cut = ' '.join(maintain.split('\n## Release verification\n', 1)[1].split('\n## ', 1)[0].split())
        self.assertIn(
            'Start the release PR body with `## ELI5` (what this release brings, in plain words), '
            'following [records, questions and results](../agents/ROLES.md#records-questions-and-results).',
            cut,
        )

    def test_1264_public_repo_hosted_ci_rule_documented(self):
        """Public repos run every test and check on hosted CI and none on this host (#1264, j3w1 Dec 24)."""
        core = ' '.join((ROOT / 'kit/templates/AGENTS.md').read_text().split())
        for phrase in (
            'Public repos (`gh repo view --json visibility`):',
            'hosted CI runs every test and check, none run on this host (no quick or debug run)',
            'Locally only generators that write files to commit.',
            'Private: own rules.',
        ):
            with self.subTest(file='AGENTS.md', phrase=phrase):
                self.assertIn(phrase, core)

        roles = (ROOT / 'docs/agents/ROLES.md').read_text()
        standing = ' '.join(roles.split('\n## Standing rules\n', 1)[1].split('\n## ', 1)[0].split())
        for phrase in (
            'Public repositories (check `gh repo view --json visibility`)',
            'run every test and check on hosted GitHub CI. None runs on this host, not even a quick check or a debug run',
            'only a generator that writes files to commit may run here',
            'Private repositories keep their own rules.',
        ):
            with self.subTest(file='ROLES.md', phrase=phrase):
                self.assertIn(phrase, standing)

        coordinator = ' '.join((ROOT / 'kit/templates/roles/coordinator.md').read_text().split())
        for phrase in (
            'Public repositories (check `gh repo view --json visibility`)',
            'run every test and check on hosted CI, none on this host (no quick check, no debug run)',
            'only a generator that writes files to commit may run here',
            'Private repositories keep their own rules.',
        ):
            with self.subTest(file='coordinator.md', phrase=phrase):
                self.assertIn(phrase, coordinator)

        worker = ' '.join((ROOT / 'kit/templates/roles/worker.md').read_text().split())
        self.assertIn('Public repos: run no test here, even where these orders ask for one. Commit and report the tests '
                      'as not run; your coordinator pushes and reads the hosted CI result.', worker)
        self.assertIn("Private repos: re-run a worker's test claims yourself before you rely on them. Public repos: push "
                      'and read the hosted CI result instead.', coordinator)

    def test_1280_dec21_standing_rules_documented(self):
        """#1280 documents the five standing rules and the timing for ended route rules."""
        roles = (ROOT / 'docs/agents/ROLES.md').read_text()
        standing_raw = roles.split('\n## Standing rules\n', 1)[1].split('\n## ', 1)[0]
        standing = ' '.join(standing_raw.split())
        roles_flat = ' '.join(roles.split())

        five_rules = (
            '1. SOURCE BEFORE STATEMENT. Model and effort come from the seat process (--model/--effort in /proc/PID/cmdline) or Orca agentIdentity, never a tab title, brief or memory. Routes come from PROFILES.md, read at that moment. Times in China time. Say "confirmed" only when nothing contradicts it; otherwise say "likely".',
            '2. RELAY UNCHANGED, EVERY HOP. j3w1 words first, verbatim. Add only mechanics that OS enforces or a written rule demands, labelled as yours, with its source, at the earliest point it allows (e.g. "next idle turn", never "end of job"). Any other limit, delay or exception, or a clash with a written rule: ask your lead (lead: a card to j3w1). Never choose silently.',
            '3. A RULE-END RELAY NAMES THE SEATS. When a rule ends, list each live seat it affects (from the process) and its target, and get an ack that repeats the list.',
            '4. READ BACK. At your next wake after any change to a seat, re-read the primary source and report any difference.',
            '5. LEADS: A STOP HOLDS WATCH. On any stop or finish-only order, put every ready issue with no seat on on-hold:j3w1 in the same step (named exceptions excepted), and lift the holds when the stop ends.',
        )
        for rule in five_rules:
            with self.subTest(rule=rule[:30]):
                self.assertEqual(standing.count(rule), 1)
                self.assertEqual(roles_flat.count(rule), 1)

        self.assertIn(
            'When a model or route rule ends, every affected running seat moves at its next idle turn using its '
            "role's route-switch procedure (the "
            '[lead-ordered coordinator route switch](#lead-ordered-coordinator-route-switch) for eligible coordinators, '
            '[Analyst route replacement](../run/ADMIN.md#start-an-analyst) for Analysts, or '
            '[lead/Director role switch](../run/ADMIN.md#switch-or-bring-back-roles) for leads and the Director). '
            'If an approval, a launcher gate (such as an unsettled Pod assignment), or the lack of a supported '
            'switch prevents moving at the next idle turn, follow rule 2 and escalate rather than delaying silently. '
            'Passed reviews keep their pass.',
            standing,
        )
        # Reused existing lines stay single-homed, not duplicated.
        self.assertEqual(
            roles_flat.count("Compare any proposed fallback and any claim that a fix is complete with j3w1's verbatim request."),
            1,
        )
        coordinator_flat = ' '.join((ROOT / 'kit/templates/roles/coordinator.md').read_text().split())
        self.assertEqual(coordinator_flat.count('relay the answer verbatim'), 1)

        for role in ('director', 'lead', 'coordinator', 'worker', 'analyst'):
            with self.subTest(role=role):
                text = (ROOT / 'kit/templates/roles' / f'{role}.md').read_text()
                self.assertIn('docs/agents/ROLES.md#standing-rules', text)

        maintain_raw = (ROOT / 'docs/run/MAINTAIN.md').read_text()
        maintain_flat = ' '.join(maintain_raw.split())
        self.assertNotIn('Move existing coordinators at their next natural stop', maintain_flat)

        # Wait-label reconciliation with rule 5 (stop-created holds vs separate owner holds).
        records_section = ' '.join(
            roles.split('\n## Records, questions and results\n', 1)[1].split('\n## ', 1)[0].split()
        )
        self.assertIn('only j3w1 lifts separate owner holds', records_section)
        self.assertIn('stop-created hold', records_section)
        self.assertIn('rule 5', records_section)
        self.assertIn('when the stop ends', records_section)
        self.assertIn('the lead', records_section)
        self.assertIn('issue comment', records_section)
        self.assertIn('no separate owner hold is active', records_section)

    def test_1367_standard_way_first_rule_documented(self):
        """#1367: standard way first, then ask stands permanently in full in ROLES.md, short in AGENTS.md, and linked elsewhere."""
        core_bytes = (ROOT / 'kit/templates/AGENTS.md').read_bytes()
        self.assertLess(len(core_bytes), 6335)
        ask_section = ' '.join(
            (ROOT / 'kit/templates/AGENTS.md').read_text().split('\n## Ask\n', 1)[1].split('\n## ', 1)[0].split()
        )
        core_line = (
            'Interrupt j3w1 only for a real decision, a significant incident or a requested result. '
            'Standard-way permission is a real decision: card, no detour (docs/agents/ROLES.md#ask). "j3w1", "OS".'
        )
        self.assertIn(core_line, ask_section)
        self.assertIn('Ban request_user_input(_async).', ask_section)
        self.assertIn('Only j3w1 sets OM_OWNER_SESSION=1.', ask_section)

        roles_raw = (ROOT / 'docs/agents/ROLES.md').read_text()
        self.assertIn('<a id="ask"></a>', roles_raw)
        standing = roles_raw.split('\n## Standing rules\n', 1)[1].split('\n## ', 1)[0]
        self.assertIn('#ask', standing)
        # Keep the 1..6 rule list separate from 1. SOURCE BEFORE STATEMENT. in CommonMark/GFM.
        self.assertIn('\n\n**Source, relay and readback.**\n\n1. SOURCE BEFORE STATEMENT.', roles_raw)
        rule_section = ' '.join(
            roles_raw.split('<a id="ask"></a>', 1)[1].split('\n**Source, relay and readback.**\n', 1)[0].split()
        )
        # Permanent standing rule in both AGENTS.md and ROLES.md: no date, no "for now", no "until".
        for where, text in (('AGENTS.md', core_line), ('ROLES.md', rule_section)):
            with self.subTest(permanent_rule=where):
                low = text.lower()
                for temp in ('for now', 'until', 'temporary', 'dec 25', 'dec 26', '2026'):
                    self.assertNotIn(temp, low)

        for phrase in (
            'Every job has one standard way.',
            'WhatsApp research: the phone.',
            'Secrets, installs, restarts: their `omctl` commands.',
            'a permission the standard way needs is a real decision',
            '"Only when I ask" means "get my tap", not "find a way without me".',
            'No detour to another device, account, app, tool or person because it needs no permission.',
            "A lead's or the Director's yes does not replace j3w1's tap.",
            'Running work keeps its device.',
            'Only exception: a sign-in that has to be confirmed on the phone itself.',
            'No answer is not a yes and no reason for another way.',
            'No card for what is already allowed: connecting to the phone, '
            "reading OS's own records and logs, steps j3w1 already tapped, clean-up of finished work.",
        ):
            with self.subTest(roles_phrase=phrase):
                self.assertIn(phrase, rule_section)

        for rel in ('docs/browser/BROWSER.md',):
            with self.subTest(linked_guide=rel):
                text = ' '.join((ROOT / rel).read_text().split())
                self.assertIn('../agents/ROLES.md#ask', text)
                self.assertNotIn('"Only when I ask" means "get my tap"', text)
                self.assertNotIn('Running work keeps its device.', text)

        director = ' '.join((ROOT / 'kit/templates/roles/director.md').read_text().split())
        self.assertIn('a permission the standard way needs is a real decision', director)
        self.assertIn('docs/agents/ROLES.md#ask', director)

        browser_guide = ' '.join((ROOT / 'kit/browser/guide.md').read_text().split())
        self.assertIn('docs/agents/ROLES.md#ask', browser_guide)



if __name__ == '__main__':
    unittest.main()
