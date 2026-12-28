"""Family D, this machine: release plan and install over protected copies, maintenance, pins, the
Hermes and Orca restarts, the reboot, routine unit starts, previews and journals.

Mocked. Objects come from real git in temporary repositories through the unprivileged reader;
GitHub's answer, the installed release record, Orca's state, the boot id, systemctl and every
command a step runs are stand-ins. No unit starts, nothing runs as root, nothing reaches the network."""
import support  # noqa: F401  (first: it pins the environment every test module runs in)
from support import ROOT, git

import contextlib
import hashlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import om_admin as adm
import om_admin_capabilities as caps
import om_admin_credential as cred
import om_admin_exec as ex
import om_admin_families as families
import om_admin_fam_dev as dev
import om_admin_store as st
import om_core as c
import om_kit
import om_release
from test_admin import AdminCase, FAKE_GH, FAMILY_OWNER as OWNER, FakeResponse, MESSAGE, ready
from test_protected_install import manifest

FORBIDDEN = ('DRAINED', 'REPLACE', '--activate', '--orca', '--all', '--yes')
#: The real functions, before DevCase stands in for them: tested on their own against fakes.
FETCH_MAIN = dev.fetch_main


def done(argv, rc=0, out=b''):
    return subprocess.CompletedProcess(argv, rc, out, None)


class Commands:
    """Stands in for dev._run: records every command and answers from `answers` (first word
    match), or with an empty success."""

    def __init__(self, answers=None):
        self.calls, self.answers = [], answers or {}

    def __call__(self, argv, *, timeout, env=None, stdout=subprocess.PIPE):
        self.calls.append({'argv': list(argv), 'env': dict(env or {}), 'timeout': timeout})
        for key, answer in self.answers.items():
            if key in argv:
                return answer(argv, stdout) if callable(answer) else done(argv, *answer)
        return done(argv)

    def argvs(self):
        return [call['argv'] for call in self.calls]


class Maintains(Commands):
    """dev._run where the child update writes `state` as its status record, under the attempt and operation it
    was given (`bound`), or under none: what an older run, or a run that recorded nothing, leaves on file."""

    def __init__(self, var, state, bound=True, rc=0):
        super().__init__()
        self.var, self.state, self.bound, self.rc = var, state, bound, rc

    def __call__(self, argv, *, timeout, env=None, stdout=subprocess.PIPE):
        super().__call__(argv, timeout=timeout, env=env, stdout=stdout)
        if self.state is not None:
            record = dict(self.state)
            if self.bound:
                record.update(attempt=env['OM_UPDATE_ATTEMPT'], operation=env['OM_ADMIN_OPERATION'])
            (self.var / 'machine-update-status.json').write_text(json.dumps(record))
        return done(argv, self.rc)


def show(**props):
    """A `systemctl show` answer."""
    return lambda argv, stdout: done(argv, 0, ''.join(k + '=' + str(v) + '\n' for k, v in props.items()).encode())


class DevCase(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = pathlib.Path(t.name)
        self.checkout = self.tmp / 'checkout'
        self.checkout.mkdir()
        self.write({'VERSION': '3.0.0\n', 'kit/lib/om_demo.py': 'A = 1\n', 'docs/GUIDE.md': 'guide\n',
                    'kit/lib/om_admin_demo.py': 'B = 1\n', 'kit/templates/unit.service': '[Unit]\n',
                    'tools/verify-release.py': (ROOT / 'tools/verify-release.py').read_text()})
        git(self.checkout, 'init', '-q', '-b', 'main', home=self.tmp)
        self.installed_commit = self.commit('Release 2.30.0')
        self.main = None
        self.installed = {'state': 'ok', 'version': '2.30.0', 'source_commit': self.installed_commit,
                          'source_tree': self.rev('HEAD^{tree}')}
        self.var = self.tmp / 'var'
        self.var.mkdir()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(om_kit, 'source_root', return_value=self.checkout))
        stack.enter_context(patch.object(om_kit, '_reader_root', return_value=False))
        stack.enter_context(patch.object(om_kit, 'github_main', side_effect=self.github))
        self.checks = {'passed': 7, 'failing': [], 'pending': []}       # GitHub's checks on any commit, unless a test says
        stack.enter_context(patch.object(dev, 'commit_checks', side_effect=lambda sha: dict(self.checks)))
        stack.enter_context(patch.object(om_kit, 'installed_release', side_effect=lambda *a: dict(self.installed)))
        stack.enter_context(patch.object(om_kit, 'PROTECTED', self.tmp / 'release-src'))
        stack.enter_context(patch.object(om_kit, 'PROTECTED_OWNER', os.getuid()))
        stack.enter_context(patch.object(dev, '_var', side_effect=lambda name: self.var / name))
        stack.enter_context(patch.object(c, 'capture', side_effect=self.pacman))
        self.upgrades = 'linux 6.18.54-1 -> 6.18.55-1\n'
        import om_maintenance_inputs as inputs
        import om_machine_update as mu
        stack.enter_context(patch.object(inputs, 'SNAPSHOTS', self.tmp / 'snapshots'))
        stack.enter_context(patch.object(inputs, 'INPUT_OWNER', os.getuid()))
        stack.enter_context(patch.object(inputs, 'snapshot_path', return_value=self.tmp / 'snapshot'))
        self.selected = {'resolved': {'packages': ['linux'], 'tools': {}},
                         'packages': {'snapshot': 'a' * 64,
                                      'transaction': [['linux', '6.18.55-1', 'b' * 64]]}, 'recipes': {}}
        stack.enter_context(patch.object(inputs, 'select', side_effect=lambda _: __import__('copy').deepcopy(self.selected)))
        stack.enter_context(patch.object(mu, 'package_inputs',
                                        return_value={'transaction': [['linux', '6.18.55-1', 'b' * 64]]}))
        stack.enter_context(patch('sys.stdout', new_callable=io.StringIO))
        # origin is GitHub: a mocked test never fetches from it. A fetch fails unless a test says what it
        # brings (a local repository standing in for GitHub).
        self.fetches, self.fetched = [], None
        stack.enter_context(patch.object(dev, 'fetch_main', side_effect=self.fetch))

    def fetch(self, checkout):
        self.fetches.append(checkout)
        if self.fetched is None:
            raise families.PlanError('fetch', 'origin/main could not be fetched into ' + str(checkout) + ': no network')
        self.fetched()

    def upstream(self, message='Published', files=None):
        """A commit GitHub has and this checkout has not fetched yet; fetching brings it."""
        remote = self.tmp / 'upstream'
        if not remote.exists():
            git(self.tmp, 'clone', '-q', str(self.checkout), str(remote), home=self.tmp)
        for name, text in (files or {'docs/GUIDE.md': message + '\n'}).items():
            (remote / name).write_text(text)
        git(remote, 'commit', '-q', '-am', message, home=self.tmp)
        sha = git(remote, 'rev-parse', 'HEAD', home=self.tmp).stdout.strip()
        self.fetched = lambda: git(self.checkout, 'fetch', '-q', str(remote), 'main', home=self.tmp)
        return sha

    def github(self, **_):
        if self.main is False:
            raise ValueError('GitHub gave no single answer for main (exit 128)')
        return self.main or self.rev('HEAD')

    def pacman(self, argv, timeout=20, *, stdin=None):
        assert argv == ['pacman', '-Qu'], argv
        return (0, self.upgrades) if self.upgrades else (1, '')

    def rev(self, what):
        return git(self.checkout, 'rev-parse', what, home=self.tmp).stdout.strip()

    def write(self, files):
        for name, text in files.items():
            (self.checkout / name).parent.mkdir(parents=True, exist_ok=True)
            (self.checkout / name).write_text(text)

    def commit(self, message, files=None):
        self.write(files or {})
        (self.checkout / 'SHA256SUMS').write_text(manifest(self.checkout))
        git(self.checkout, 'add', '-A', home=self.tmp)
        git(self.checkout, 'commit', '-q', '-m', message, home=self.tmp)
        return self.rev('HEAD')

    def step(self, capability, args, facts=None, op='op-0123456789ab'):
        return {'op': op, 'n': 1, 'capability': capability, 'args': args, 'facts': facts, 'plan_digest': 'sha256:x',
                'owner': c.GITHUB_USER}


# ---------- what a release changes, from verified objects ----------

class ReleasePlanTests(DevCase):
    def plan_of(self, files=None, message='Candidate', **ops):
        if ops.get('chmod'):
            os.chmod(self.checkout / ops['chmod'], 0o755)
        if ops.get('remove'):
            (self.checkout / ops['remove']).unlink()
        if ops.get('link'):
            os.symlink('om_demo.py', self.checkout / ops['link'])
        sha = self.commit(message, files)
        return dev.release_facts(sha)['plan']

    def changes(self, plan):
        return {p['path']: (p['status'], p['old_mode'], p['new_mode']) for p in plan['paths']}

    def test_the_owners_update_summary_names_the_version_and_the_paths(self):
        sha = self.commit('Candidate', {'docs/GUIDE.md': 'better guide\n'})
        lines = om_kit.release_summary(sha, self.checkout)
        self.assertEqual(lines[0].split(), ['Version', '3.0.0', 'over', '2.30.0', '(' + self.installed_commit[:12] + ')'])
        self.assertIn('2 paths', lines[1])
        self.assertIn('docs/GUIDE.md', lines[1])
        self.assertFalse(any('unavailable' in line for line in lines))

    def test_the_plan_lists_every_path_the_release_changes(self):
        plan = self.plan_of({'docs/GUIDE.md': 'better guide\n'})
        self.assertEqual(self.changes(plan), {'docs/GUIDE.md': ('M', '100644', '100644'),
                                              'SHA256SUMS': ('M', '100644', '100644')})
        self.assertEqual((plan['version'], plan['installed']['commit'], plan['diff_error']),
                         ('3.0.0', self.installed_commit, None))

    def test_additions_deletions_mode_changes_and_symlinks_are_each_named(self):
        plan = self.plan_of({'kit/templates/new/thing.txt': 'x\n'}, chmod='kit/lib/om_demo.py', link='kit/lib/link.py',
                            remove='kit/templates/unit.service')
        changes = self.changes(plan)
        self.assertEqual(changes['kit/templates/new/thing.txt'], ('A', '000000', '100644'))
        self.assertEqual(changes['kit/templates/unit.service'], ('D', '100644', '000000'))
        self.assertEqual(changes['kit/lib/om_demo.py'], ('M', '100644', '100755'))
        self.assertEqual(changes['kit/lib/link.py'], ('A', '000000', '120000'))
        self.assertTrue(all(p['old_path'] is None for p in plan['paths']), 'no rename detection: a delete and an add')

    def test_a_file_replaced_by_a_folder_is_seen_on_both_sides(self):
        (self.checkout / 'docs/GUIDE.md').unlink()
        plan = self.plan_of({'docs/GUIDE.md/inner.md': 'x\n'})
        self.assertEqual({path: change[0] for path, change in self.changes(plan).items() if path.startswith('docs/')},
                         {'docs/GUIDE.md': 'D', 'docs/GUIDE.md/inner.md': 'A'})

    def test_a_diff_that_cannot_be_read_is_said_never_hidden(self):
        sha = self.commit('Candidate', {'docs/GUIDE.md': 'x\n'})
        self.installed['source_commit'] = None
        plan = dev.release_facts(sha)['plan']
        self.assertEqual(plan['paths'], [])
        self.assertIn('names no commit', plan['diff_error'])
        self.installed.update(source_commit='e' * 40, source_tree=None)
        self.assertTrue(dev.release_facts(sha)['plan']['diff_error'].startswith('no diff'),
                        'an installed commit absent from the objects')
        self.installed.update(source_commit=self.installed_commit, source_tree='f' * 40)
        self.assertIn('another tree', dev.release_facts(sha)['plan']['diff_error'])

    def test_a_candidate_that_cannot_be_read_is_refused(self):
        with self.assertRaises(families.PlanError) as e:
            dev.release_facts('d' * 40)
        self.assertEqual(e.exception.code, 'commit_unreadable')
        self.assertEqual(self.fetches, [self.checkout], 'fetched once before refusing')

    def test_a_commit_github_has_and_this_checkout_lacks_is_fetched_once_and_planned(self):
        sha = self.upstream('Published', {'docs/GUIDE.md': 'published\n'})
        self.main = sha
        out = dev.release_facts()
        self.assertEqual((out['plan']['commit'], out['plan']['version'], out['github_main']), (sha, '3.0.0', True))
        self.assertIn('docs/GUIDE.md', {p['path'] for p in out['plan']['paths']})
        self.assertEqual(self.fetches, [self.checkout])
        self.assertEqual(dev.release_facts(sha)['plan_digest'], out['plan_digest'])
        self.assertEqual(len(self.fetches), 1, 'a readable commit never fetches')

    def test_a_fetch_that_fails_or_brings_nothing_refuses_with_the_commits_own_reason(self):
        for fetched, why in ((None, 'the fetch failed'), (lambda: None, 'the fetch brought no such commit')):
            self.fetches, self.fetched = [], fetched
            with self.subTest(why), self.assertRaises(families.PlanError) as e:
                dev.release_facts('d' * 40)
            self.assertEqual(e.exception.code, 'commit_unreadable', 'never the fetch\'s own error')
            self.assertIn('d' * 12, str(e.exception))
            self.assertEqual(self.fetches, [self.checkout], 'one fetch and one retry, never a loop')

    def test_only_an_unreadable_commit_fetches(self):
        self.main = False
        with self.assertRaises(families.PlanError) as e:
            dev.release_facts()
        self.assertEqual(e.exception.code, 'github')
        with patch.object(dev, 'release_plan_of', side_effect=families.PlanError('installed_unknown', 'x')), \
                self.assertRaises(families.PlanError) as e:
            dev.release_facts('d' * 40)
        self.assertEqual(e.exception.code, 'installed_unknown')
        self.assertEqual(self.fetches, [])

    def test_the_fetch_runs_in_the_owners_own_confined_unit_from_github_with_hooks_off(self):
        # The planner runs in the broker: no network, and it cannot become the owner (no as_owner).
        calls = []

        def read(argv, *, timeout):
            calls.append((list(argv), timeout))
            return subprocess.CompletedProcess(argv, 0, b'', b'')
        with patch.object(dev, '_read', side_effect=read), \
                patch.object(c, 'as_owner', side_effect=AssertionError('a planner never becomes the owner itself')), \
                patch.object(om_kit, '_reader_root', return_value=True):
            FETCH_MAIN(self.checkout)
        (argv, timeout), = calls
        self.assertEqual(argv[:2], ['systemd-run', '--quiet'])
        for word in ('--uid=' + c.OWNER, '--property=ReadWritePaths=' + str(self.checkout / '.git'),
                     '--property=ProtectHome=read-only', '--property=NoNewPrivileges=yes', '--property=CapabilityBoundingSet='):
            self.assertIn(word, argv)
        self.assertEqual(argv[-5:-3], ['/bin/sh', '-c'])
        self.assertEqual(argv[-1], str(self.checkout))
        script = argv[-3]
        fetch = script[script.index(' fetch '):].split(';')[0]
        self.assertIn('--git-dir="$tmp/fetch.git"', script[:script.index(' fetch ')].rsplit(';', 1)[-1],
                      'the network fetch runs in a fresh repository, never with the checkout\'s config')
        self.assertIn(om_kit.UPSTREAM, fetch)
        self.assertNotIn(' origin ', fetch, 'the URL is named here, never the checkout\'s remote')
        self.assertIn('-c core.hooksPath=/dev/null update-ref refs/remotes/origin/main', script)
        failing = lambda argv, *, timeout: subprocess.CompletedProcess(argv, 128, b'', b'fatal: could not read from remote')
        with patch.object(dev, '_read', side_effect=failing), self.assertRaises(families.PlanError) as e:
            FETCH_MAIN(self.checkout)
        self.assertEqual(e.exception.code, 'fetch')
        self.assertIn('could not read from remote', str(e.exception))

    def test_the_plan_is_deterministic_and_says_whether_github_names_it(self):
        sha = self.commit('Candidate', {'docs/GUIDE.md': 'x\n'})
        first, second = dev.release_facts(sha), dev.release_facts(sha)
        self.assertEqual(first['plan_digest'], second['plan_digest'])
        self.assertTrue(first['github_main'])
        self.assertEqual(first['plan']['version'], '3.0.0')
        self.assertEqual(dev.release_facts()['plan']['commit'], sha, 'no commit named: GitHub\'s main')
        self.main = self.installed_commit
        self.assertFalse(dev.release_facts(sha)['github_main'])
        self.main = False
        self.assertIsNone(dev.release_facts(sha)['github_main'])
        with self.assertRaises(families.PlanError) as e:
            dev.release_facts()
        self.assertEqual(e.exception.code, 'github')


class ReleaseIdentityTests(DevCase):
    """A verified commit supplies its own VERSION and manifest digest."""

    def test_a_commit_s_version_and_manifest_digest_come_from_its_own_objects(self):
        import hashlib
        sha = self.commit('Release 3.0.1', {'VERSION': '3.0.1\n'})
        sums = git(self.checkout, 'show', sha + ':SHA256SUMS', home=self.tmp).stdout.encode()
        (self.checkout / 'VERSION').write_text('9.9.9\n')                 # the working tree is never read
        self.assertEqual(dev.release_identity(sha),
                         {'version': '3.0.1', 'manifest_digest': hashlib.sha256(sums).hexdigest()})
        self.assertEqual(self.fetches, [])

    def test_a_commit_not_here_yet_is_fetched_once_and_an_unreadable_one_refused(self):
        sha = self.upstream('Published', {'VERSION': '3.0.2\n'})
        self.assertEqual(dev.release_identity(sha)['version'], '3.0.2')
        self.assertEqual(len(self.fetches), 1)
        git(self.checkout, 'rm', '-q', 'SHA256SUMS', home=self.tmp)
        git(self.checkout, 'commit', '-q', '-m', 'no manifest', home=self.tmp)
        with self.assertRaises(families.PlanError) as e:
            dev.release_identity(self.rev('HEAD'))
        self.assertEqual(e.exception.code, 'commit_unreadable')


class ReleasePlanStepTests(DevCase):
    def test_the_plan_is_data_and_none_of_the_candidates_code_runs(self):
        canary = self.tmp / 'canary'
        trap = 'import pathlib\npathlib.Path(%r).write_text("ran")\n' % str(canary)
        sha = self.commit('Candidate', {'tools/verify-release.py': trap, 'kit/bin/omctl': trap,
                                        'kit/lib/om_demo.py': trap})
        with patch.object(dev, '_run', Commands()) as commands:
            out = dev.release_plan(self.step('dev.release.plan', {}))
        self.assertFalse(canary.exists())
        self.assertEqual(commands.calls, [])
        self.assertFalse(om_kit.PROTECTED.exists(), 'a plan makes no copy')
        release = out['data']['release']
        self.assertEqual((release['commit'], release['github_main']), (sha, True))
        self.assertEqual({path['path'] for path in release['paths']},
                         {'tools/verify-release.py', 'kit/bin/omctl', 'kit/lib/om_demo.py', 'SHA256SUMS'})
        self.assertEqual(release['plan_digest'], dev.release_facts(sha)['plan_digest'])
        self.assertEqual(out['data']['maintenance']['plan_digest'], dev.maintenance_facts()['plan_digest'])
        self.assertEqual(release['paths_total'], len(release['paths']))
        with self.assertRaises(ex.StepError) as e:
            dev.release_plan(self.step('dev.release.plan', {'sha': 'd' * 40}))
        self.assertEqual(e.exception.code, 'commit_unreadable')


class PlannerTests(DevCase):
    def test_install_binds_the_commit_and_the_installed_release(self):
        sha = self.commit('Candidate', {'kit/lib/om_demo.py': 'A = 3\n'})
        digest = dev.release_facts(sha)['plan_digest']
        facts = dev.plan_release_install({'sha': sha, 'plan_digest': digest}, {})
        self.assertEqual(facts, {'commit': sha, 'version': '3.0.0', 'installed': {'version': '2.30.0', 'commit':
                                 self.installed_commit, 'tree': self.installed['source_tree']},
                                 'paths': 2, 'plan_digest': digest, 'checks': 'passed'})
        self.assertEqual(dev.plan_release_install({'sha': sha}, {}), facts, 'the plan digest is optional')
        with self.assertRaises(families.PlanError) as e:
            dev.plan_release_install({'sha': sha, 'plan_digest': 'sha256:' + '0' * 64}, {})
        self.assertEqual(e.exception.code, 'plan_changed')
        self.installed['version'] = '2.30.1'
        with self.assertRaises(families.PlanError) as e:
            dev.plan_release_install({'sha': sha, 'plan_digest': digest}, {})
        self.assertEqual(e.exception.code, 'plan_changed')

    def test_without_a_commit_the_install_binds_githubs_main(self):
        sha = self.commit('Candidate', {'docs/GUIDE.md': 'x\n'})
        facts = dev.plan_release_install({}, {})
        self.assertEqual((facts['commit'], facts['installed']['commit']), (sha, self.installed_commit))
        self.assertEqual(facts, dev.plan_release_install({}, {}), 'deterministic for an unchanged main')
        newer = self.commit('Newer', {'docs/GUIDE.md': 'y\n'})
        self.assertEqual(dev.plan_release_install({}, {})['commit'], newer, 'main moved: the plan names the new head')
        self.main = False
        with self.assertRaises(families.PlanError) as e:
            dev.plan_release_install({}, {})
        self.assertEqual(e.exception.code, 'github')

    def test_only_githubs_main_installs_through_the_administrator(self):
        sha = self.commit('Candidate', {'docs/GUIDE.md': 'x\n'})
        self.commit('Newer', {'docs/GUIDE.md': 'y\n'})          # main moved past the named commit
        for main in (None, self.installed_commit, False):
            self.main = main
            with self.subTest(main=main), self.assertRaises(families.PlanError) as e:
                dev.plan_release_install({'sha': sha}, {})
            self.assertEqual(e.exception.code, 'not_github_main')
            self.assertIn('only a reviewed commit on main', str(e.exception))
        self.assertIn('GitHub could not answer', str(e.exception))

    def test_the_installed_commit_is_not_installed_again(self):
        self.main = self.installed_commit
        for args in ({}, {'sha': self.installed_commit}):
            with self.subTest(args=args), self.assertRaises(families.PlanError) as e:
                dev.plan_release_install(args, {})
            self.assertEqual(e.exception.code, 'current')
            self.assertIn('already installed', str(e.exception))

    def test_maintenance_binds_the_installed_release_and_the_fresh_isolated_transaction(self):
        digest = dev.maintenance_facts()['plan_digest']
        facts = dev.plan_system_maintain({'plan_digest': digest}, {})
        self.assertEqual((facts['scope'], facts['upgrades']), ('system', 1))
        self.selected['packages']['transaction'][0][1] = '6.18.56-1'
        still_planned = dev.plan_system_maintain({'plan_digest': digest}, {})
        self.assertEqual(still_planned['selected']['packages']['transaction'], [['linux', '6.18.55-1', 'b' * 64]])
        with self.assertRaises(families.PlanError) as e:
            dev.plan_system_maintain({'plan_digest': 'sha256:' + '0' * 64}, {})
        self.assertEqual(e.exception.code, 'plan_changed')
        self.upgrades = ''
        self.installed['source_commit'] = None
        with self.assertRaises(families.PlanError) as e:
            dev.plan_system_maintain({'plan_digest': dev.maintenance_facts()['plan_digest']}, {})
        self.assertEqual(e.exception.code, 'installed_unknown')

    def test_fresh_snapshot_failure_refuses_the_plan_without_using_cached_upgrades(self):
        import om_maintenance_inputs as inputs
        self.assertEqual(dev.maintenance_facts()['plan']['upgrades'], ['linux 6.18.55-1'])
        self.assertEqual(dev.maintenance_facts()['plan']['package_source'], 'fresh isolated mirror snapshot')
        with patch.object(c, 'capture', side_effect=AssertionError('no cached pacman query')), \
                patch.object(inputs, 'select', side_effect=ValueError('isolated metadata could not be refreshed')), \
                self.assertRaises(families.PlanError) as e:
            dev.maintenance_facts()
        self.assertEqual(e.exception.code, 'inputs')

    def test_mirror_change_between_plan_and_admission_still_applies_planned_transaction(self):
        import om_maintenance_inputs as inputs
        digest = dev.maintenance_facts()['plan_digest']
        # Simulate the Arch mirror moving between plan and j3w1's tap: admission must not re-read mirrors.
        self.selected['packages']['transaction'][0][1] = '6.18.56-1'
        with patch.object(inputs, 'select', side_effect=AssertionError('admission must not re-read live mirrors')):
            facts = dev.plan_system_maintain({'plan_digest': digest}, {})
        self.assertEqual(facts['plan_digest'], digest)
        self.assertEqual(facts['selected']['packages']['transaction'], [['linux', '6.18.55-1', 'b' * 64]])
        accepted = {'phase': 'accepted', 'scope': 'system', 'updated_at': c.iso_now().isoformat()}
        (self.var / 'toolchain-lock.json').write_text(json.dumps({'claude': '9.9.9'}))
        step = self.step('dev.system.maintain', {'plan_digest': digest}, facts)
        with patch.object(inputs, 'select', side_effect=AssertionError('effect must not re-read live mirrors')), \
                patch.object(dev, '_run', Maintains(self.var, accepted)) as commands:
            out = dev.system_maintain(step)
        self.assertIn('system maintenance accepted', out['verdict'])
        applied_input = json.loads(pathlib.Path(commands.calls[0]['env']['OM_ADMIN_MAINTENANCE_INPUT']).read_text())
        self.assertEqual(applied_input['packages']['transaction'], [['linux', '6.18.55-1', 'b' * 64]])

        # If the saved package version is gone from the mirror at tap time, effect fails with install_failed
        # and never falls back to the live mirror's newer version.
        missing_pkg = {'phase': 'failed', 'failed_phase': 'install', 'scope': 'system',
                       'updated_at': c.iso_now().isoformat()}
        with patch.object(inputs, 'select', side_effect=AssertionError('must not fall back to live mirror')), \
                patch.object(dev, '_run', Maintains(self.var, missing_pkg, rc=1)) as failed_cmds, \
                self.assertRaises(ex.StepError) as e:
            dev.system_maintain(step)
        self.assertEqual(e.exception.code, 'install_failed')
        retried_input = json.loads(pathlib.Path(failed_cmds.calls[0]['env']['OM_ADMIN_MAINTENANCE_INPUT']).read_text())
        self.assertEqual(retried_input['packages']['transaction'], [['linux', '6.18.55-1', 'b' * 64]])

    def test_persisted_plan_missing_tampered_or_expired_refuses_fail_closed(self):
        import om_machine_update as mu
        import om_maintenance_inputs as inputs
        # Missing plan fails closed with "plan again".
        with self.assertRaises(families.PlanError) as e:
            dev.plan_system_maintain({'plan_digest': 'sha256:' + '0' * 64}, {})
        self.assertEqual(e.exception.code, 'plan_changed')
        self.assertIn('plan again', str(e.exception).lower())

        # Tampered saved plan file on disk fails closed.
        digest = dev.maintenance_facts()['plan_digest']
        plan_file = inputs.SNAPSHOTS / 'plans' / (digest.split(':', 1)[1] + '.json')
        doc = json.loads(plan_file.read_text())
        tampered = json.loads(plan_file.read_text())
        tampered['plan']['upgrades'] = ['linux 9.9.9-1']
        plan_file.write_text(json.dumps(tampered))
        with self.assertRaises(families.PlanError) as e:
            dev.plan_system_maintain({'plan_digest': digest}, {})
        self.assertEqual(e.exception.code, 'plan_changed')
        plan_file.write_text(json.dumps(doc))

        # Tampered snapshot transaction fails closed at admission.
        with patch.object(mu, 'package_inputs', return_value={'transaction': [['linux', '6.18.56-1', 'b' * 64]]}), \
                self.assertRaises(families.PlanError) as e:
            dev.plan_system_maintain({'plan_digest': digest}, {})
        self.assertEqual(e.exception.code, 'plan_changed')

        # Mismatched tool selection and changed installed release fail closed.
        with self.assertRaises(families.PlanError) as e:
            dev.plan_system_maintain({'plan_digest': digest, 'only': ['codex']}, {})
        self.assertEqual(e.exception.code, 'plan_changed')
        saved_installed = dict(self.installed)
        self.installed['version'] = '2.31.0'
        with self.assertRaises(families.PlanError) as e:
            dev.plan_system_maintain({'plan_digest': digest}, {})
        self.assertEqual(e.exception.code, 'plan_changed')
        self.installed = saved_installed

        # Expired saved plan fails closed at both admission and effect with a clear bound and "plan again".
        facts = dev.plan_system_maintain({'plan_digest': digest}, {})
        expired = dict(doc, planned_at=doc['planned_at'] - inputs.PLAN_MAX_AGE - 1)
        plan_file.write_text(json.dumps(expired))
        with self.assertRaises(families.PlanError) as e:
            dev.plan_system_maintain({'plan_digest': digest}, {})
        self.assertEqual(e.exception.code, 'plan_expired')
        self.assertIn('plan again', str(e.exception).lower())
        step = self.step('dev.system.maintain', {'plan_digest': digest}, facts)
        with self.assertRaises(ex.StepError) as e:
            dev.system_maintain(step)
        self.assertEqual(e.exception.code, 'plan_expired')
        self.assertIn('plan again', str(e.exception).lower())


class InstallAdmissionTests(AdminCase, DevCase):
    """Installed-root admission: the owner's verified instruction plans and starts the install.
    No approval, no class from the content: the plan binds the exact commit and the installed release."""

    def setUp(self):
        DevCase.setUp(self)
        AdminCase.setUp(self)
        ready(self)

    def install(self, source=None, **args):
        return self.admin.request(support.named({'v': 3, 'capability': 'dev.release.install', 'args': args,
                                                 'source': source or {'kind': 'telegram'}}), self.integration())

    def test_work_package_initializer_changes_the_executor_digest(self):
        root = self.tmp / 'installed-executor'
        initializer = root / 'lib/om_work/__init__.py'
        initializer.parent.mkdir(parents=True)
        initializer.write_text('')
        before = adm.executor_digest(root)
        initializer.write_text('# Updated package initializer\n')
        self.assertNotEqual(adm.executor_digest(root), before)

    def stage_work_executor(self):
        relative = 'lib/om_telegram_results.py'
        earlier = '# Earlier work executor fixture\n'
        self.installed_commit = self.commit('Earlier executor', {'VERSION': '2.30.0\n', 'kit/' + relative: earlier})
        self.installed.update(source_commit=self.installed_commit, source_tree=self.rev('HEAD^{tree}'))
        root = self.tmp / 'installed-executor'
        path = root / relative
        path.parent.mkdir(parents=True)
        path.write_bytes((self.checkout / 'kit' / relative).read_bytes())
        self.assertIn(relative, adm.EXECUTOR_FILES)
        current = (ROOT / 'kit' / relative).read_text()
        upgraded = self.commit('Executor update', {'VERSION': '3.0.0\n', 'kit/' + relative: current})
        return root, path, dict(version='3.0.0', source_commit=upgraded, source_tree=self.rev('HEAD^{tree}'))

    def replace_work_executor(self, root, path, release):
        before = adm.executor_digest(root)
        material = git(self.checkout, 'show', release['source_commit'] + ':kit/lib/om_telegram_results.py', home=self.tmp)
        path.write_bytes(material.stdout.encode())
        self.assertNotEqual(adm.executor_digest(root), before)
        self.assertNotEqual(self.installed['source_commit'], release['source_commit'])
        self.installed.update(release)

    def test_waiting_ordinary_operation_applies_after_the_work_executor_changes(self):
        root, path, release = self.stage_work_executor()
        first = self.comment(number=1)['op']['id']
        second = self.comment(number=2)
        self.assertEqual(second['run'], 'waiting')
        ident = second['op']['id']
        plan_digest = self.store.read(ident)['plan_digest']

        self.replace_work_executor(root, path, release)
        previous_result = self.tmp / 'private' / (first[3:] + '-1')
        previous_result.mkdir(parents=True)
        (previous_result / 'result.json').write_text(json.dumps({'ok': True}))
        self.admin.settle(first, 1, service_result='success', state_root=previous_result.parent)
        resumed = self.store.read(ident)
        self.assertEqual((resumed['state'], resumed['plan_digest']), ('running', plan_digest))
        step = json.loads(cred.deliver(resumed['steps'][0]['unit'], 'step', self.store))

        reads = []
        def github(request, timeout=None):
            if request.get_method() == 'GET':
                reads.append(request.full_url)
                return FakeResponse(200, OWNER if len(reads) == 1 else {'visibility': 'private'}, {})
            self.assertEqual(reads, ['https://api.github.com/user',
                                     f'https://api.github.com/repos/{c.GITHUB_USER}/os'])
            self.assertEqual(request.get_method(), 'POST')
            self.assertEqual(request.full_url, f'https://api.github.com/repos/{c.GITHUB_USER}/os/issues/2/comments')
            self.assertIn('<!-- om-op:' + ident + ' -->', json.loads(request.data)['body'])
            return FakeResponse(201, {'id': 77}, {})

        result = ex.run_step(step, lambda name: FAKE_GH.encode(), github)
        self.assertEqual(result['native']['comment_id'], 77)

    def test_governed_release_step_refuses_a_plan_from_before_the_work_executor_changes(self):
        root, path, release = self.stage_work_executor()
        target = self.commit('Next release', {'VERSION': '3.1.0\n'})
        reply = self.install(sha=target)
        op = self.store.read(reply['op']['id'])
        step = json.loads(cred.deliver(op['steps'][0]['unit'], 'step', self.store))
        self.assertEqual(step['facts']['installed']['commit'], self.installed_commit)

        self.replace_work_executor(root, path, release)
        with patch.object(dev, '_protected') as copy_source, patch.object(dev, '_run') as run, \
                self.assertRaises(ex.StepError) as error:
            ex.run_step(step)
        self.assertEqual(error.exception.code, 'installed_changed')
        self.assertEqual(str(error.exception),
                         'The installed release changed after it was planned; nothing was installed. Plan again.')
        copy_source.assert_not_called()
        run.assert_not_called()

    def test_an_install_without_a_commit_binds_githubs_main_and_starts_at_once(self):
        sha = self.commit('Candidate', {'kit/lib/om_demo.py': 'A = 9\n'})
        reply = self.install()
        op = self.store.read(reply['op']['id'])
        self.assertEqual((op['state'], op['class'], reply['run']), ('running', 'M', 'detached'))
        self.assertEqual((op['plan']['facts']['commit'], op['plan']['facts']['installed']['commit']),
                         (sha, self.installed_commit))
        self.assertEqual((op['source']['kind'], op['source']['update_id']), ('telegram', MESSAGE['update_id']))
        self.assertNotIn('notice', op, 'a change row with no consequence starts without a notice')
        (launch,) = [a for a in self.runner.argvs if a[0] == 'systemd-run']
        self.assertIn('--unit=om-govr-' + op['id'][3:] + '-1', launch)
        self.assertIn('--no-block', launch)
        payload = json.loads(cred.deliver('om-govr-' + op['id'][3:] + '-1.service', 'step', self.store))
        self.assertEqual((payload['facts']['commit'], payload['args'], payload['owner_id']),
                         (sha, {}, OWNER['github_id']))
        again = self.install()
        self.assertEqual((again['duplicate'], again['op']['id']), (True, op['id']), 'a redelivered instruction')
        self.assertEqual(len([a for a in self.runner.argvs if a[0] == 'systemd-run']), 1)

    def test_a_main_this_checkout_has_not_fetched_yet_is_fetched_and_installed(self):
        self.main = 'e' * 40                     # GitHub names a commit the fetch cannot bring: refused by its own reason
        with self.assertRaises(adm.Refusal) as e:
            self.install()
        self.assertEqual(e.exception.code, 'commit_unreadable')
        self.assertEqual((self.store.list(), self.fetches), ([], [self.checkout]))
        # The release was merged on GitHub; the canonical checkout has not pulled it.
        sha = self.upstream('Release 3.0.0', {'kit/lib/om_demo.py': 'A = 30\n'})
        self.main = sha
        reply = self.install()
        op = self.store.read(reply['op']['id'])
        self.assertEqual((op['state'], op['plan']['facts']['commit']), ('running', sha))
        self.assertEqual(self.fetches, [self.checkout] * 2)

    def test_a_commit_that_is_not_main_or_is_installed_is_refused_and_nothing_is_recorded(self):
        sha = self.commit('Candidate', {'docs/GUIDE.md': 'x\n'})
        self.commit('Newer', {'docs/GUIDE.md': 'y\n'})
        with self.assertRaises(adm.Refusal) as e:
            self.install(sha=sha)
        self.assertEqual(e.exception.code, 'not_github_main')
        self.main = self.installed_commit
        with self.assertRaises(adm.Refusal) as e:
            self.install()
        self.assertEqual(e.exception.code, 'current')
        self.assertEqual((self.store.list(), self.runner.argvs), ([], []))

    def test_an_install_names_the_owners_instruction_or_runs_nothing(self):
        self.commit('Candidate', {'docs/GUIDE.md': 'x\n'})
        with self.assertRaises(adm.Refusal) as e:
            self.admin.request({'v': 3, 'capability': 'dev.release.install', 'args': {},
                                'source': {'kind': 'telegram'}, 'client_ref': ''}, self.integration())
        self.assertEqual(e.exception.code, 'client_ref', 'an explicit action name must be valid')
        with self.assertRaises(adm.Refusal) as e:
            self.admin.request(support.named({'v': 3, 'capability': 'dev.release.install', 'args': {}}), self.integration())
        self.assertEqual(e.exception.code, 'source')
        with self.assertRaises(adm.Refusal) as e:
            self.admin.request({'v': 3, 'capability': 'dev.release.install', 'args': {}},
                               {'kind': 'monitor', 'peer': 'monitor', 'unit': adm.MONITOR_UNIT})
        self.assertEqual(e.exception.code, 'peer', 'the monitor never installs a release')
        self.assertEqual(self.store.list(), [])


# ---------- the steps ----------

class InstallStepTests(DevCase):
    def setUp(self):
        super().setUp()
        self.sha = self.commit('Release 3.0.0', {'kit/lib/om_demo.py': 'A = 3\n'})
        self.facts = dev.plan_release_install({'sha': self.sha, 'plan_digest': dev.release_facts(self.sha)['plan_digest']}, {})

    def child(self, rc=0, status='complete', installs=True):
        """The protected copy's own update apply, as far as the step can see it."""
        def run(argv, stdout):
            stdout.write(b'CE DEV RELEASE UPDATE\n')
            if installs:
                self.installed.update(version='3.0.0', source_commit=self.sha, source_tree=self.rev('HEAD^{tree}'))
            (self.var / 'release-update-status.json').write_text(json.dumps(
                {'id': 'tx1', 'status': status, 'phase': 'record' if status == 'complete' else 'reconcile-config',
                 'source_sha': self.sha[:12], 'started_at': c.iso_now().isoformat()}))
            return done(argv, rc)
        return Commands({'-c': run})

    def test_the_planned_commit_is_installed_from_its_protected_copy_with_install_alone_answered(self):
        commands = self.child()
        with patch.object(dev, '_run', commands):
            out = dev.release_install(self.step('dev.release.install', {'sha': self.sha, 'plan_digest': 'x'}, self.facts))
        (call,) = commands.calls
        tree = pathlib.Path(call['env']['OM_KIT_SOURCE'])
        self.assertEqual(call['argv'][:5], [dev.PYTHON, '-I', '-B', '-c', dev.APPLY])
        self.assertEqual(call['argv'][5:], [str(tree), 'INSTALL', 'host', 'update', 'apply', '--no-pull'])
        self.assertFalse(set(call['argv']) & set(FORBIDDEN))
        self.assertEqual((tree / 'kit/lib/om_demo.py').read_text(), 'A = 3\n')
        self.assertEqual(om_kit.protected_identity(tree)['commit'], self.sha)
        self.assertEqual(out['native']['release']['commit'], self.sha)
        self.assertEqual(out['native']['transaction']['status'], 'complete')
        self.assertTrue((tree.parent / 'install.log').is_file())

    def test_an_install_without_a_named_commit_installs_the_one_its_plan_bound(self):
        with patch.object(dev, '_run', self.child()):
            out = dev.release_install(self.step('dev.release.install', {}, self.facts))
        self.assertEqual(out['native']['release']['commit'], self.sha)
        with patch.object(dev, '_run', Commands()) as commands, self.assertRaises(ex.StepError) as e:
            dev.release_install(self.step('dev.release.install', {}, dict(self.facts, commit=None)))
        self.assertEqual((e.exception.code, commands.calls), ('facts', []))

    def test_the_concise_install_verdict_names_pending_and_unknown_controllers(self):
        commands = self.child()

        def run(*args, **kwargs):
            result = commands(*args, **kwargs)
            path = self.var / 'release-update-status.json'
            tx = json.loads(path.read_text())
            tx['browser_controllers'] = {'main': {'state': state}}
            path.write_text(json.dumps(tx))
            return result

        installed = dict(self.installed)
        for state in ('pending', 'unknown'):
            with self.subTest(state=state), patch.object(dev, '_run', side_effect=run):
                self.installed.update(installed)
                out = dev.release_install(self.step('dev.release.install', {}, self.facts))
                self.assertIn('OM Browser controller restart ' + state, out['verdict'])

    def test_nothing_is_copied_or_run_when_the_installed_release_moved(self):
        self.installed['source_commit'] = 'a' * 40
        with patch.object(dev, '_run', Commands()) as commands, self.assertRaises(ex.StepError) as e:
            dev.release_install(self.step('dev.release.install', {'sha': self.sha, 'plan_digest': 'x'}, self.facts))
        self.assertEqual(e.exception.code, 'installed_changed')
        self.assertEqual(commands.calls, [])
        self.assertFalse(om_kit.PROTECTED.exists())
        with self.assertRaises(ex.StepError) as e:
            dev.release_install(self.step('dev.release.install', {'sha': 'b' * 40, 'plan_digest': 'x'}, self.facts))
        self.assertEqual(e.exception.code, 'facts')

    def test_a_failed_install_keeps_the_copy_its_log_and_the_reason(self):
        with patch.object(dev, '_run', self.child(rc=1, status='failed')), self.assertRaises(ex.StepError) as e:
            dev.release_install(self.step('dev.release.install', {'sha': self.sha, 'plan_digest': 'x'}, self.facts))
        self.assertEqual(e.exception.code, 'install_failed')
        self.assertIn('reconcile-config', str(e.exception))
        (folder,) = list(om_kit.PROTECTED.iterdir())
        record = json.loads((folder / 'source.json').read_text())
        self.assertEqual(record['state'], 'failed')
        self.assertIn('transaction failed at reconcile-config', record['reason'])
        self.assertTrue((folder / 'tree/kit/lib/om_demo.py').is_file())
        self.assertIn('RELEASE UPDATE', (folder / 'install.log').read_text())

    def test_a_copy_that_fails_verification_is_never_run(self):
        (self.checkout / 'kit/lib/om_demo.py').write_text('A = 5\n')
        git(self.checkout, 'commit', '-qam', 'Stale manifest', home=self.tmp)
        sha = self.rev('HEAD')
        facts = dict(self.facts, commit=sha)
        with patch.object(dev, '_run', Commands()) as commands, self.assertRaises(ex.StepError) as e:
            dev.release_install(self.step('dev.release.install', {'sha': sha, 'plan_digest': 'x'}, facts))
        self.assertEqual(e.exception.code, 'unverified')
        self.assertEqual(commands.calls, [])

    def test_maintenance_runs_the_installed_commit_with_packages_alone_answered(self):
        accepted = {'phase': 'accepted', 'scope': 'system', 'updated_at': c.iso_now().isoformat()}
        (self.var / 'toolchain-lock.json').write_text(json.dumps({'claude': '9.9.9'}))
        facts = dev.plan_system_maintain({'plan_digest': dev.maintenance_facts()['plan_digest']}, {})
        step = self.step('dev.system.maintain', {'plan_digest': 'x'}, facts)
        with patch.object(dev, '_run', Maintains(self.var, accepted)) as commands:
            out = dev.system_maintain(step)
        self.assertIn('system maintenance accepted', out['verdict'])
        self.assertNotIn('ret', out['verdict'])
        (call,) = commands.calls
        self.assertEqual(call['argv'][5:7], [call['env']['OM_KIT_SOURCE'], 'PACKAGES'])
        self.assertEqual(call['argv'][7:], ['host', 'update', 'apply', '--system', '--no-pull'])
        self.assertFalse(set(call['argv']) & set(FORBIDDEN))
        self.assertEqual(om_kit.protected_identity(call['env']['OM_KIT_SOURCE'])['commit'], self.installed_commit)
        self.assertEqual(out['native']['tools'], {'claude': '9.9.9'})
        with patch.object(dev, '_run', Maintains(self.var, accepted)) as again:
            out = dev.system_maintain(step)
        self.assertNotIn('ret', out['verdict'])
        self.assertNotEqual(again.calls[0]['env']['OM_UPDATE_ATTEMPT'], call['env']['OM_UPDATE_ATTEMPT'],
                            'each run is its own attempt')
        # PES #102 review F8: what the run reported but did not fail on survives the success readback.
        warned = {'phase': 'accepted', 'scope': 'system', 'only': ['pnpm'],
                  'warnings': ['codex: codex did not run after its install: exit 127']}
        with patch.object(dev, '_run', Maintains(self.var, warned)):
            out = dev.system_maintain(step)
        self.assertIn('warnings: codex: codex did not run after its install', out['verdict'])
        self.assertEqual(out['native']['warnings'], ['codex: codex did not run after its install: exit 127'])
        self.assertEqual(out['data']['warnings'], out['native']['warnings'])
        # SEAL #97 R10, installed acceptance of 4.3.13: a selected run that found nothing to change read "vercel
        # updated on CE 4.3.13". "Updated" is only ever a run that installed.
        unchanged = {'phase': 'accepted', 'scope': 'system', 'only': ['vercel'], 'unchanged': True}
        step = self.step('dev.system.maintain', {'plan_digest': 'x', 'only': ['vercel']}, dict(facts, only=['vercel']))
        with patch.object(dev, '_run', Maintains(self.var, unchanged)) as commands:
            out = dev.system_maintain(step)
        self.assertEqual(commands.calls[0]['argv'][-3:], ['--only', 'vercel', '--no-pull'])
        self.assertTrue(out['verdict'].startswith('vercel already the newest; nothing changed on OS '), out['verdict'])
        self.assertNotIn('updated', out['verdict'])
        installed = dict(unchanged, unchanged=False)
        with patch.object(dev, '_run', Maintains(self.var, installed)):
            self.assertTrue(dev.system_maintain(step)['verdict'].startswith('vercel updated on OS '))
        with patch.object(dev, '_run', Maintains(self.var, {'phase': 'failed', 'scope': 'system'}, rc=1)), \
                self.assertRaises(ex.StepError) as e:
            dev.system_maintain(step)
        self.assertEqual(e.exception.code, 'maintenance_failed')
        for part, code in (('discovery', 'discovery_failed'), ('preflight', 'preflight_failed'),
                           ('install', 'install_failed'), ('verify', 'verify_failed')):
            # SEAL #97 R10 / PES #102: the typed step keeps the failures apart.
            failed = {'phase': 'failed', 'scope': 'system', 'failed_phase': part}
            with self.subTest(part), patch.object(dev, '_run', Maintains(self.var, failed, rc=1)), \
                    self.assertRaises(ex.StepError) as e:
                dev.system_maintain(step)
            self.assertEqual(e.exception.code, code)
            self.assertIn(part + ' failed', str(e.exception))

    def test_a_record_this_attempt_did_not_write_is_never_read_as_its_outcome(self):
        # PES #102 delta review F4: a previous vercel verify failure stayed on file while the current pnpm run was
        # refused before it recorded anything, and the typed step reported the old verify failure as this run's.
        facts = dev.plan_system_maintain({'plan_digest': dev.maintenance_facts()['plan_digest']}, {})
        step = self.step('dev.system.maintain', {'plan_digest': 'x'}, facts)
        stale = {'phase': 'failed', 'failed_phase': 'verify', 'scope': 'system', 'only': ['vercel'],
                 'updated_at': c.iso_now().isoformat()}
        (self.var / 'machine-update-status.json').write_text(json.dumps(stale))
        for name, child in (('nothing recorded', Maintains(self.var, None, rc=1)),
                            ('an unbound record', Maintains(self.var, dict(stale, phase='accepted'), bound=False)),
                            ('another attempt', Maintains(self.var, dict(stale, attempt='0' * 32, operation=step['op']), bound=False))):
            with self.subTest(name), patch.object(dev, '_run', child), self.assertRaises(ex.StepError) as e:
                dev.system_maintain(step)
            self.assertEqual(e.exception.code, 'outcome_unrecorded')
            self.assertNotIn('verify failed', str(e.exception))
        with patch.object(dev, '_run', Maintains(self.var, dict(stale, only=['pnpm'], failed_phase='preflight'), rc=1)), \
                self.assertRaises(ex.StepError) as e:
            dev.system_maintain(step)
        self.assertEqual(e.exception.code, 'preflight_failed', 'its own record is read')


class PreanswerTests(unittest.TestCase):
    def test_replace_and_drained_are_never_pre_answered_and_orca_is_never_selected(self):
        for words, extra in ((('INSTALL', 'DRAINED'), ()), (('REPLACE',), ()), ((), ()), (('INSTALL',), ('--orca',)),
                             (('PACKAGES',), ('--all',)), (('INSTALL',), ('--activate',))):
            with self.subTest(words=words, extra=extra), self.assertRaises(ex.StepError):
                dev.apply_argv('/x', words, extra)

    def test_only_reaches_the_child_as_known_tool_names_and_nothing_else(self):
        argv = dev.apply_argv('/x', ('PACKAGES',), ('--only', 'codex,claude'))
        self.assertEqual(argv[-4:], ['apply', '--only', 'codex,claude', '--no-pull'])
        dev.apply_argv('/x', ('PACKAGES',), ('--system', '--only', 'codex'))   # the 4.1.5 spelling still means the same
        import om_machine_update as mu
        every = ','.join(mu.ONLY_TOOLS)                                        # 4.3.19: hermes too, all nine at once
        self.assertEqual(dev.apply_argv('/x', ('PACKAGES',), ('--only', every))[-2], every)
        self.assertEqual(dev.apply_argv('/x', ('PACKAGES',), ('--only', 'hermes'))[-2], 'hermes')
        for extra in (('--system', '--only', 'orca'), ('--system', '--only', 'codex;rm'), ('--system', '--only'),
                      ('--only', 'om-hermes'), ('--only', every + ',codex'),
                      ('--only',), ('--only', 'codex', '--orca'), ('--system', '--only', 'codex', '--orca')):
            with self.subTest(extra), self.assertRaises(ex.StepError):
                dev.apply_argv('/x', ('PACKAGES',), extra)

    def test_the_child_authorizes_exactly_the_words_it_is_given(self):
        """The bootstrap really runs: real om_manage, a stand-in entry point that reports."""
        with tempfile.TemporaryDirectory() as d:
            lib = pathlib.Path(d) / 'kit/lib'
            (lib / 'omctl').mkdir(parents=True)
            for name in ('om_core.py', 'om_settings.py', 'om_manage.py', 'om_browser_instances.py'):
                shutil.copy(ROOT / 'kit/lib' / name, lib / name)
            (lib / 'omctl/__init__.py').write_text('')
            (lib / 'omctl/cli.py').write_text('import json, om_manage\n'
                                                   'def run(argv):\n'
                                                   '    print(json.dumps([argv, sorted(om_manage.AUTO)]))\n'
                                                   '    return 0\n')
            argv = dev.apply_argv(d, ('INSTALL',))
            p = subprocess.run([sys.executable, *argv[1:]], capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(p.stdout), [['host', 'update', 'apply', '--no-pull'], ['INSTALL']])
            bypass = argv[:6] + ['INSTALL,REPLACE'] + argv[7:]
            p = subprocess.run([sys.executable, *bypass[1:]], capture_output=True, text=True, timeout=60)
            self.assertNotEqual(p.returncode, 0, 'om_manage itself refuses REPLACE')
            self.assertIn('Refusing to pre-authorize REPLACE', p.stderr)

    def test_every_command_runs_without_a_terminal_in_a_fixed_environment(self):
        with patch.object(dev.subprocess, 'run', return_value=done([])) as run:
            dev._run(['true'], timeout=5)
        kwargs = run.call_args.kwargs
        self.assertIs(kwargs['stdin'], subprocess.DEVNULL)
        self.assertEqual(set(kwargs['env']), {'PATH', 'LANG', 'HOME'})
        with patch.object(dev.subprocess, 'run', side_effect=subprocess.TimeoutExpired(['x'], 5)), \
                self.assertRaises(ex.StepError) as e:
            dev._run(['systemctl', 'start', 'x'], timeout=5)
        self.assertEqual(e.exception.code, 'timeout')
        with patch.object(dev.subprocess, 'run', side_effect=subprocess.TimeoutExpired(['x'], 5)):
            self.assertEqual(dev._show('x.service', 'Result'), {}, 'a readback that cannot answer knows nothing')


class ServiceStepTests(DevCase):
    def test_hermes_restart_runs_the_owner_command_and_reads_back_a_new_invocation(self):
        shows = iter([{'InvocationID': 'a' * 32}, {'InvocationID': 'b' * 32, 'ActiveState': 'active'}])
        commands = Commands({'show': lambda argv, stdout: show(**next(shows))(argv, stdout)})
        with patch.object(dev, '_run', commands), \
             patch.object(dev, '_hermes_journal', return_value={'phase': 'accepted', 'id': 'j1', 'reason': 'restart'}):
            out = dev.hermes_restart(self.step('dev.hermes.restart', {}))
        self.assertIn([dev.PYTHON, '-I', str(c.ENTRY), 'host', 'hermes', 'restart', 'apply'], commands.argvs())
        self.assertEqual((out['native']['before'], out['native']['after']), ('a' * 32, 'b' * 32))
        for after, phase in (({'InvocationID': 'a' * 32, 'ActiveState': 'active'}, 'accepted'),
                             ({'InvocationID': 'b' * 32, 'ActiveState': 'active'}, 'rolled-back')):
            shows = iter([{'InvocationID': 'a' * 32}, after])
            commands = Commands({'show': lambda argv, stdout: show(**next(shows))(argv, stdout)})
            with self.subTest(phase=phase), patch.object(dev, '_run', commands), \
                    patch.object(dev, '_hermes_journal', return_value={'phase': phase}), self.assertRaises(ex.StepError):
                dev.hermes_restart(self.step('dev.hermes.restart', {}))
        with patch.object(dev, '_run', Commands({'restart': (1, b'A Hermes chat is open (om-hermes-chat-1)')})), \
                self.assertRaises(ex.StepError) as e:
            dev.hermes_restart(self.step('dev.hermes.restart', {}))
        self.assertIn('chat is open', str(e.exception))

    def test_a_routine_unit_start_is_allowlisted_and_read_back(self):
        commands = Commands({'show': show(Result='success', ActiveState='inactive', ExecMainStatus=0)})
        with patch.object(dev, '_run', commands):
            out = dev.unit_start(self.step('dev.unit.start', {'unit': 'om-project-audit.service'}))
        self.assertIn(['systemctl', 'start', 'om-project-audit.service'], commands.argvs())
        self.assertEqual(out['native']['Result'], 'success')
        with patch.object(dev, '_run', Commands({'show': show(Result='exit-code', ExecMainStatus=1)})), \
                self.assertRaises(ex.StepError):
            dev.unit_start(self.step('dev.unit.start', {'unit': 'om-project-audit.service'}))
        with patch.object(dev, '_run', Commands()) as commands, self.assertRaises(ex.StepError):
            dev.unit_start(self.step('dev.unit.start', {'unit': 'orca-serve.service'}))
        self.assertEqual(commands.calls, [])

    def test_preview_down_removes_the_local_preview_and_reads_its_record(self):
        reg = self.tmp / 'previews'
        reg.mkdir()
        (reg / 'ce-preview-smoke.json').write_text('{}')

        def remove(argv, stdout):
            (reg / 'ce-preview-smoke.json').unlink()
            return done(argv)
        commands = Commands({'remove': remove, 'show': show(LoadState='not-found', ActiveState='inactive')})
        with patch.object(c, 'LOCAL_REG', reg), patch.object(dev, '_run', commands):
            out = dev.preview_down(self.step('dev.preview.down', {'id': 'ce-preview-smoke'}))
        self.assertIn([dev.PYTHON, '-I', str(c.ENTRY), 'preview', 'local', 'remove', 'ce-preview-smoke'], commands.argvs())
        self.assertFalse(out['native']['record'])
        (reg / 'ce-preview-smoke.json').write_text('{}')
        with patch.object(c, 'LOCAL_REG', reg), patch.object(dev, '_run', Commands({'show': show(ActiveState='active')})), \
                self.assertRaises(ex.StepError):
            dev.preview_down(self.step('dev.preview.down', {'id': 'ce-preview-smoke'}))
        with self.assertRaises(ex.StepError):
            dev.preview_down(self.step('dev.preview.down', {'id': '../x'}))

    def test_disabled_pin_publication_refuses_before_fetch_write_or_push(self):
        from omctl.registry import PINS_UNAVAILABLE

        row = 'dev.pins.publish'
        self.assertEqual((caps.get(row).status, caps.get(row).audience), ('deferred', ()))
        planner = families.planner(row)
        self.assertEqual(families.steps()[row], (dev.pins_publish, None))
        with (patch.object(dev, 'fetch_main') as fetch, patch.object(dev, '_run') as run,
              patch.object(subprocess, 'Popen') as process, patch.object(st, 'write_atomic') as write,
              patch.object(pathlib.Path, 'open') as opened, patch('builtins.open') as stream,
              patch.object(dev, '_read') as read):
            with self.assertRaises(families.PlanError) as planned:
                planner({}, {})
            with self.assertRaises(ex.StepError) as executed:
                ex.run_step(self.step(row, {}), lambda name: self.fail(name), open_=self.fail)
            for error in (planned.exception, executed.exception):
                self.assertEqual((error.code, str(error)), ('pins', PINS_UNAVAILABLE))
            self.assertTrue(executed.exception.definite)
            for effect in (fetch, run, process, write, opened, stream, read):
                effect.assert_not_called()

    def test_journal_reads_an_allowlisted_unit_and_redacts(self):
        line = '2026-10-03T14:00:00+0000 dev om-hermes[1]: token ghp_' + 'A' * 36 + '\n'
        commands = Commands({'/usr/bin/journalctl': (0, line.encode())})
        with patch.object(dev, '_run', commands):
            out = dev.journal(self.step('dev.journal', {'unit': 'om-hermes.service', 'lines': 50, 'since_hours': 2}))
        (call,) = commands.calls
        self.assertEqual(call['argv'], ['/usr/bin/journalctl', '--no-pager', '--quiet', '--output=short-iso',
                                        '--unit=om-hermes.service', '--lines=50', '--since=-2h'])
        self.assertNotIn('A' * 36, out['data']['text'])
        self.assertTrue(out['native']['redacted'])
        with patch.object(dev, '_run', Commands()) as commands, self.assertRaises(ex.StepError):
            dev.journal(self.step('dev.journal', {'unit': 'ssh-agent.service', 'lines': 5}))
        self.assertEqual(commands.calls, [])


class FetchOverrideTests(unittest.TestCase):
    """A worker can write the canonical checkout's .git/config: every setting that could divert the fetch
    or the owner's token is set on the command line, which git reads over every config file."""

    def test_the_helper_list_is_reset_before_gh_and_proxies_and_tls_are_pinned(self):
        o = om_kit.FETCH_OVERRIDES
        helper = o.index('credential.helper=!/usr/bin/gh auth git-credential')
        for reset in ('credential.helper=', 'credential.https://github.com.helper='):
            self.assertLess(o.index(reset), helper, 'a reset after the gh helper would clear it')
        for pinned in ('http.proxy=', 'https.proxy=', 'http.https://github.com.proxy=', 'http.sslVerify=true',
                       'http.https://github.com.sslVerify=true', 'http.sslCAInfo=/etc/ssl/certs/ca-certificates.crt',
                       'protocol.allow=never', 'protocol.https.allow=always', 'http.followRedirects=false',
                       'core.hooksPath=/dev/null', 'core.fsmonitor=false'):
            self.assertIn(pinned, o)
        script = om_kit.fetch_argv(f'{c.HOME}/dev/os', as_root=False)[-3]
        self.assertIn(om_kit.UPSTREAM + ' +refs/heads/main:refs/heads/main', script)
        for setting in o:                                 # every override reaches the fetch itself
            self.assertIn(setting.split('=')[0], script)


COMMIT_CHECKS = dev.commit_checks         # DevCase replaces it; these tests run the real one


class CommitChecksTests(unittest.TestCase):
    """GitHub's checks on a commit, read in the owner's own confined unit: the planner runs in the broker,
    which has no network and cannot become the owner (as_owner would fail there)."""

    def run_checks(self, runs, status, rc=0):
        calls = []

        def read(argv, *, timeout):
            calls.append(list(argv))
            out = runs if 'check-runs' in ' '.join(argv) else status
            return subprocess.CompletedProcess(argv, rc, out.encode(), b'')
        with patch.object(dev, '_read', side_effect=read), patch.object(om_kit, '_reader_root', return_value=True), \
                patch.object(c, 'as_owner', side_effect=AssertionError('a planner never becomes the owner itself')):
            return COMMIT_CHECKS('a' * 40), calls

    def test_checks_are_read_in_an_owner_unit_and_sorted_into_passed_failing_and_pending(self):
        out, calls = self.run_checks('lint\tcompleted\tsuccess\ne2e\tcompleted\tfailure\nunit\tin_progress\t\n',
                                     'success\t1\n')
        self.assertEqual(out, {'passed': 2, 'failing': ['e2e'], 'pending': ['unit']})
        for argv in calls:
            self.assertEqual(argv[:2], ['systemd-run', '--quiet'])
            self.assertIn('--uid=' + c.OWNER, argv)
            self.assertIn('/usr/bin/gh', argv)
        self.assertEqual(self.run_checks('', 'pending\t2\n')[0], {'passed': 0, 'failing': [], 'pending': ['commit status']})

    def test_an_unreadable_answer_is_a_refusal_never_green(self):
        for runs, status, rc in (('x\ty\n', 'success\t0\n', 0), ('', 'garbage', 0), ('', 'success\t0\n', 1)):
            with self.subTest(runs=runs, status=status, rc=rc), self.assertRaises(families.PlanError) as e:
                self.run_checks(runs, status, rc)
            self.assertEqual(e.exception.code, 'checks_unreadable')


class MergeChecksTests(DevCase):
    """GitHub check results for a merge in the isolated checkout."""

    def merge(self, head):
        git(self.checkout, 'checkout', '-q', 'main', home=self.tmp)
        git(self.checkout, 'merge', '-q', '--no-ff', '-m', 'Merge pull request #1', head, home=self.tmp)
        return self.rev('HEAD')

    def test_a_failing_or_running_github_check_is_never_outvoted(self):
        git(self.checkout, 'checkout', '-q', '-b', 'candidate', home=self.tmp)
        merged = self.merge(self.commit('Release 3.0.1', {'VERSION': '3.0.1\n'}))
        for checks, code in (({'passed': 0, 'failing': ['static'], 'pending': []}, 'checks_failing'),
                             ({'passed': 0, 'failing': [], 'pending': ['static']}, 'checks_pending')):
            with self.subTest(code):
                self.checks = checks
                self.assertEqual(dev.commit_checks(merged), checks)
                with self.assertRaises(families.PlanError) as e:
                    dev.plan_release_install({'sha': merged}, {})
                self.assertEqual(e.exception.code, code)
        self.checks = {'passed': 0, 'failing': [], 'pending': []}
        with self.assertRaises(families.PlanError) as e:
            dev.plan_release_install({'sha': merged}, {})
        self.assertEqual(e.exception.code, 'no_checks')


def fake_proc(root, comms):
    """A /proc stand-in: one <pid>/comm per entry (a None entry is a comm that cannot be read)."""
    for pid, comm in comms.items():
        (root / pid).mkdir(parents=True, exist_ok=True)
        if comm is None:
            (root / pid / 'comm').mkdir()
        else:
            (root / pid / 'comm').write_text(comm + '\n')
    return root


class RebootCase(DevCase):
    """pacman's lock, /proc and the boot id are this machine's: each is a stand-in here."""

    def setUp(self):
        super().setUp()
        self.boot = 'boot-a'
        self.proc = fake_proc(self.tmp / 'proc', {'1': 'systemd', '4242': 'Runner.Listener'})
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(c, 'boot_id', side_effect=lambda: self.boot))
        stack.enter_context(patch.object(dev, 'PACMAN_LOCK', self.tmp / 'db.lck'))


class RebootTests(RebootCase):
    def running(self, store, capability, state='running'):
        path = ('planned', 'starting', 'running', 'cancel-requested')
        op = store.create({'capability': capability, 'class': 'M', 'args': {}, 'state': 'requested', 'steps': []})
        for s in path[:path.index(state) + 1]:
            store.update(op['id'], lambda o, s=s: o.update(state=s))
        return op['id']

    def test_a_reboot_never_interrupts_a_package_transaction(self):
        dev.PACMAN_LOCK.write_text('')
        with self.assertRaises(families.PlanError) as e:
            dev.plan_reboot({'consequence': 'Everything restarts.'}, {})
        self.assertEqual(e.exception.code, 'busy', 'no consequence makes a package transaction interruptible')
        self.assertIn('pacman', str(e.exception))
        dev.PACMAN_LOCK.unlink()
        self.assertEqual(dev.plan_reboot({}, {}), {'boot_id': 'boot-a', 'reboot_pending': None})

    def test_work_a_reboot_cuts_short_needs_its_consequence_and_is_named_in_the_notice(self):
        import om_admin_store as st
        store = st.Store(self.tmp / 'admin', self.tmp / 'anchor/instance')
        store.init()
        with patch.object(st, 'boot_id', return_value='boot-a'):
            comment = self.running(store, 'github.issue.comment')
            stopping = self.running(store, 'git.push', 'cancel-requested')
            self.running(store, 'pod.objective.start', 'planned')          # not started: a reboot cuts nothing short
            self.running(store, 'dev.reboot', 'starting')                  # the reboot itself
        ctx = {'store': store}
        with self.assertRaises(families.PlanError) as e:
            dev.plan_reboot({}, ctx)
        self.assertEqual(e.exception.code, 'consequence')
        for named in ('github.issue.comment ' + comment, 'git.push ' + stopping):
            self.assertIn(named, str(e.exception))
        self.assertNotIn('pod.objective.start', str(e.exception))
        self.assertNotIn('dev.reboot', str(e.exception))
        facts = dev.plan_reboot({'consequence': 'The comment and push are cut short.'}, ctx)
        self.assertEqual((facts['boot_id'], facts['reboot_pending']), ('boot-a', None))
        for named in ('github.issue.comment ' + comment, 'git.push ' + stopping):
            self.assertIn(named, facts['notice'])

    def test_with_nothing_running_a_reboot_needs_no_consequence_and_adds_no_notice(self):
        import om_admin_store as st
        store = st.Store(self.tmp / 'admin', self.tmp / 'anchor/instance')
        store.init()
        self.assertEqual(dev.plan_reboot({}, {'store': store}), {'boot_id': 'boot-a', 'reboot_pending': None})

    def test_a_reboot_is_refused_while_a_release_or_maintenance_transaction_runs(self):
        self.assertEqual(dev.plan_reboot({}, {}), {'boot_id': 'boot-a', 'reboot_pending': None})
        (self.var / 'release-update-status.json').write_text(json.dumps({'status': 'running', 'phase': 'install-files'}))
        with self.assertRaises(families.PlanError) as e:
            dev.plan_reboot({}, {})
        self.assertEqual(e.exception.code, 'busy')
        self.assertIn('install-files', str(e.exception))
        (self.var / 'release-update-status.json').write_text(json.dumps({'status': 'complete', 'phase': 'record'}))
        for phase, busy in (('accepted', False), ('failed', False), ('refused', False), ('packages', True), ('tools', True)):
            (self.var / 'machine-update-status.json').write_text(json.dumps({'phase': phase, 'scope': 'system'}))
            with self.subTest(phase):
                if busy:
                    with self.assertRaises(families.PlanError) as e:
                        dev.plan_reboot({}, {})
                    self.assertEqual(e.exception.code, 'busy')
                else:
                    self.assertEqual(dev.plan_reboot({}, {})['boot_id'], 'boot-a')

    def test_the_step_asks_systemd_and_a_refusal_is_named(self):
        with patch.object(dev, '_run', Commands()) as commands:
            out = dev.reboot(self.step('dev.reboot', {}, {'boot_id': 'boot-a'}))
        self.assertEqual(commands.argvs(), [['systemctl', 'reboot']])
        self.assertEqual(out['native'], {'requested': True})
        with patch.object(dev, '_run', Commands({'reboot': (1, b'Access denied')})), self.assertRaises(ex.StepError) as e:
            dev.reboot(self.step('dev.reboot', {}, {'boot_id': 'boot-a'}))
        self.assertEqual(e.exception.code, 'reboot')

    def executor(self, step, run=None):
        """om-admin-exec's own entry point for one reboot step, with its dispatch file and result captured."""
        folder = self.tmp / ('state-' + str(len(list(self.tmp.glob('state-*')))))
        folder.mkdir()
        captured = {}
        with patch.object(ex, 'trusted_path'), patch.object(ex, 'credential', return_value=json.dumps(step).encode()), \
                patch.object(ex, 'write_result', side_effect=lambda r, directory=None: captured.update(r)), \
                patch.object(adm, 'Admin', lambda *a, **k: object()), \
                patch.dict(os.environ, {'STATE_DIRECTORY': str(folder)}), \
                patch.object(dev, '_run', side_effect=run or Commands()), \
                contextlib.redirect_stdout(io.StringIO()):
            code = ex.main([step['op'], '1'])
        return code, captured, json.loads((folder / 'dispatch.json').read_text())

    def test_a_reboot_records_its_exact_effect_immediately_before_asking_systemd(self):
        seen = []
        def run(argv, **kw):
            seen.append((argv, json.loads((folder / 'dispatch.json').read_text())['effect']))
            return done(argv)
        folder = self.tmp / 'state-0'
        for step in (self.step('dev.reboot', {}, {'boot_id': 'boot-a'}),):
            seen.clear()
            for old in self.tmp.glob('state-*'):
                shutil.rmtree(old)
            code, result, dispatched = self.executor(step, run=run)
            self.assertEqual((code, result['outcome']), (0, 'succeeded'))
            self.assertEqual(seen, [(['systemctl', 'reboot'], dev.REBOOT_EFFECT)])
            self.assertEqual(dispatched['effect'], dev.REBOOT_EFFECT)

    def test_non_recovery_reboot_preserves_prior_contract_when_orca_is_busy_or_hung(self):
        import om_orca_maintenance as om
        hung = lambda *w: {'ok': False, 'code': 'orca_unavailable', 'message': 'Orca timed out'}
        with patch.object(om, 'broker_reader', return_value=hung), \
                patch.object(om, 'owner_reader', return_value=hung), \
                patch.object(dev, '_reboot_orca_idle_check', side_effect=AssertionError('must not run for non-recovery')):
            plain = dev.plan_reboot({}, {})
            with_conseq = dev.plan_reboot({'consequence': 'CI restarts later.'}, {})
            self.assertEqual(plain, {'boot_id': 'boot-a', 'reboot_pending': None})
            self.assertNotIn('recover_idle_guard', plain)
            self.assertEqual(with_conseq, {'boot_id': 'boot-a', 'reboot_pending': None})
            with patch.object(dev, '_run', Commands()) as cmds:
                out = dev.reboot(self.step('dev.reboot', {}, {'boot_id': 'boot-a'}))
            self.assertEqual(out['native'], {'requested': True})
            self.assertEqual(cmds.argvs(), [['systemctl', 'reboot']])

    def test_recovery_reboot_fails_closed_on_busy_or_unproved_orca_at_plan_and_effect_time(self):
        import om_orca_maintenance as om
        busy_inv = {'complete': True, 'orca_complete': True, 'busy': ['the Pod coordinator tab: a turn is running'],
                    'unknown': [], 'waiting': [], 'idle': [], 'terminals': 1, 'automations': []}
        unproved_inv = {'complete': False, 'orca_complete': False, 'busy': [],
                        'unknown': ['terminals: Orca offline'], 'waiting': [], 'idle': [], 'terminals': 0,
                        'automations': []}
        idle_inv = {'complete': True, 'orca_complete': True, 'busy': [], 'unknown': [], 'waiting': [],
                    'idle': ['shell'], 'terminals': 1, 'automations': []}
        down_inv = {'complete': True, 'orca_complete': True, 'busy': [], 'unknown': [], 'waiting': [],
                    'idle': [], 'terminals': 0, 'automations': [], 'down': True}
        real_check = lambda *, store=None, reader=None: om.check_idle_for_stop(
            read=reader or (lambda *w: {'ok': True, 'result': {}}), store=store, root_view=True)
        rec_ctx = {'recover_reboot_guard': True}
        rec_facts = {'boot_id': 'boot-a', 'recover_idle_guard': True}

        with patch.object(dev, '_reboot_store', return_value=None), \
                patch.object(dev, '_reboot_orca_idle_check', side_effect=real_check):
            for label, inv in (('busy', busy_inv), ('unproved', unproved_inv)):
                with self.subTest('plan-' + label), patch.object(om, 'inventory', return_value=inv):
                    with self.assertRaises(families.PlanError) as e:
                        dev.plan_reboot({}, rec_ctx)
                    self.assertEqual(e.exception.code, 'busy')
                    with self.assertRaises(families.PlanError) as e2:
                        dev.plan_reboot({'consequence': 'Cannot override recovery guard.'}, rec_ctx)
                    self.assertEqual(e2.exception.code, 'busy')
                with self.subTest('effect-' + label), patch.object(om, 'inventory', return_value=inv), \
                        patch.object(dev, '_run', Commands()) as cmds, \
                        patch('om_admin_exec.dispatch') as disp:
                    with self.assertRaises(ex.StepError) as e:
                        dev.reboot(self.step('dev.reboot', {}, rec_facts))
                    self.assertEqual((e.exception.code, e.exception.definite), ('busy', True))
                    disp.assert_not_called()
                    self.assertEqual(cmds.argvs(), [])

            # Real hung-Orca reader reply (orca_unavailable timeout) fails closed for recovery reboot.
            hung_reader = lambda *w: {'ok': False, 'code': 'orca_unavailable', 'message': 'Orca timed out'}
            with patch.object(om, 'broker_reader', return_value=hung_reader), \
                    patch.object(om, 'owner_reader', return_value=hung_reader), \
                    patch.object(om, '_service', return_value={'ActiveState': 'active', 'SubState': 'running'}), \
                    patch.object(dev, '_reboot_orca_idle_check',
                                 side_effect=lambda *, store=None, reader=None: om.check_idle_for_stop(
                                     read=reader or hung_reader, store=store, root_view=True)):
                with self.assertRaises(families.PlanError) as e:
                    dev.plan_reboot({}, rec_ctx)
                self.assertEqual(e.exception.code, 'busy')
                with patch.object(dev, '_run', Commands()) as cmds, patch('om_admin_exec.dispatch') as disp:
                    with self.assertRaises(ex.StepError) as e:
                        dev.reboot(self.step('dev.reboot', {}, rec_facts), read=hung_reader)
                    self.assertEqual((e.exception.code, e.exception.definite), ('busy', True))
                    disp.assert_not_called()
                    self.assertEqual(cmds.argvs(), [])

            # Exception during inventory fails closed at both plan and effect time.
            with patch.object(om, 'inventory', side_effect=OSError('ipc down')):
                with self.assertRaises(families.PlanError) as e:
                    dev.plan_reboot({}, rec_ctx)
                self.assertEqual(e.exception.code, 'busy')
                with patch.object(dev, '_run', Commands()) as cmds, patch('om_admin_exec.dispatch') as disp:
                    with self.assertRaises(ex.StepError) as e:
                        dev.reboot(self.step('dev.reboot', {}, rec_facts))
                    self.assertEqual((e.exception.code, e.exception.definite), ('busy', True))
                    disp.assert_not_called()
                    self.assertEqual(cmds.argvs(), [])

            # Cleanly idle or cleanly down succeeds and seals recover_idle_guard in plan facts.
            for label, inv in (('idle', idle_inv), ('down', down_inv)):
                with self.subTest('ok-' + label), patch.object(om, 'inventory', return_value=inv), \
                        patch.object(dev, '_run', Commands()) as cmds:
                    planned = dev.plan_reboot({}, rec_ctx)
                    self.assertEqual(planned['boot_id'], 'boot-a')
                    self.assertIs(planned['recover_idle_guard'], True)
                    out = dev.reboot(self.step('dev.reboot', {}, planned))
                    self.assertEqual(out['native'], {'requested': True})
                    self.assertEqual(cmds.argvs(), [['systemctl', 'reboot']])

            # Consequence never bypasses recovery reboot at plan or effect time.
            with patch.object(om, 'inventory', return_value=down_inv):
                with self.assertRaises(families.PlanError) as e:
                    dev.plan_reboot({'consequence': 'override'}, rec_ctx)
                self.assertEqual(e.exception.code, 'busy')
                with patch.object(dev, '_run', Commands()) as cmds, patch('om_admin_exec.dispatch') as disp:
                    with self.assertRaises(ex.StepError) as e:
                        dev.reboot(self.step('dev.reboot', {'consequence': 'override'}, rec_facts))
                    self.assertEqual((e.exception.code, e.exception.definite), ('busy', True))
                    disp.assert_not_called()
                    self.assertEqual(cmds.argvs(), [])

    def test_recovery_reboot_effect_time_rechecks_pacman_release_and_live_jobs_before_dispatch(self):
        rec_facts = {'boot_id': 'boot-a', 'recover_idle_guard': True}
        with patch.object(dev, '_reboot_store', return_value=None), \
                patch.object(dev, '_reboot_orca_idle_check',
                             return_value={'complete': True, 'busy': [], 'down': True, 'unknown': [], 'terminals': 0}):
            dev.PACMAN_LOCK.write_text('')
            with patch.object(dev, '_run', Commands()) as cmds, patch('om_admin_exec.dispatch') as disp:
                with self.assertRaises(ex.StepError) as e:
                    dev.reboot(self.step('dev.reboot', {}, rec_facts))
            self.assertEqual((e.exception.code, e.exception.definite), ('busy', True))
            disp.assert_not_called()
            self.assertEqual(cmds.argvs(), [])
            dev.PACMAN_LOCK.unlink()

            import om_admin_store as st
            store = st.Store(self.tmp / 'admin-live', self.tmp / 'anchor/instance')
            store.init()
            with patch.object(c, 'boot_id', return_value='boot-a'):
                self.running(store, 'github.issue.comment')
            with patch.object(dev, '_reboot_store', return_value=store), \
                    patch('om_admin_fam_pod.Native.pod_objectives', return_value=[]), \
                    patch.object(dev, '_run', Commands()) as cmds, patch('om_admin_exec.dispatch') as disp:
                with self.assertRaises(ex.StepError) as e:
                    dev.reboot(self.step('dev.reboot', {}, rec_facts))
            self.assertEqual((e.exception.code, e.exception.definite), ('busy', True))
            disp.assert_not_called()
            self.assertEqual(cmds.argvs(), [])


class RebootAdmissionTests(AdminCase, RebootCase):
    """Through admission: what a reboot also ends is the owner's to hear before it starts."""

    def setUp(self):
        RebootCase.setUp(self)
        AdminCase.setUp(self)
        ready(self)

    def reboot(self, **args):
        return self.admin.request(support.named({'v': 3, 'capability': 'dev.reboot', 'args': args,
                                                 'source': {'kind': 'telegram'}}), self.integration())

    def test_a_reboot_that_ends_running_work_needs_the_consequence_and_tells_the_owner_first(self):
        running = self.store.create({'capability': 'github.issue.comment', 'class': 'M', 'args': {}, 'state': 'requested',
                                     'steps': []})
        for s in ('planned', 'starting', 'running'):
            self.store.update(running['id'], lambda o, s=s: o.update(state=s))
        with self.assertRaises(adm.Refusal) as e:
            self.reboot()
        self.assertEqual(e.exception.code, 'consequence')
        self.assertEqual(([o['id'] for o in self.store.list()], self.relay.notices(), self.launches()),
                         ([running['id']], [], []), 'refused before anything is recorded, told or started')
        reply = self.reboot(consequence='A comment is cut short.')
        op = self.store.read(reply['op']['id'])
        self.assertEqual(op['state'], 'running')
        self.assertNotIn('notice', op['plan']['facts'])
        for part in (caps.get('dev.reboot').notice, 'A comment is cut short.',
                     'github.issue.comment ' + running['id']):
            self.assertIn(part, op['notice']['text'])
        self.assertTrue(op['notice']['sent'])
        self.assertEqual(len(self.relay.notices()), 1)
        self.assertEqual(len(self.launches()), 1)

    def test_a_package_transaction_refuses_the_reboot_whatever_it_says(self):
        dev.PACMAN_LOCK.write_text('')
        with self.assertRaises(adm.Refusal) as e:
            self.reboot(consequence='Everything restarts.')
        self.assertEqual(e.exception.code, 'busy')
        self.assertEqual((self.store.list(), self.relay.notices()), ([], []))


# ---------- reconcile ----------

class ReadbackTests(DevCase):
    def op(self, args=None, facts=None, started=None):
        return {'id': 'op-0123456789ab', 'args': args or {}, 'plan': {'facts': facts or {}},
                'steps': [{'started_at': (started or c.iso_now()).isoformat()}]}

    def test_a_release_install_is_judged_by_its_own_transaction_after_the_step(self):
        import datetime as dt
        sha = 'a' * 40
        before = c.iso_now() - dt.timedelta(minutes=5)
        op = self.op(facts={'commit': sha}, started=before)
        record = self.var / 'release-update-status.json'
        self.assertIsNone(dev.readback_release_install(op))
        record.write_text(json.dumps({'status': 'complete', 'source_sha': sha[:12], 'started_at': c.iso_now().isoformat()}))
        self.assertIsNone(dev.readback_release_install(op), 'complete, but release.json names another commit')
        self.installed['source_commit'] = sha
        self.assertEqual(dev.readback_release_install(op), 'succeeded')
        record.write_text(json.dumps({'status': 'failed', 'source_sha': sha[:12], 'started_at': c.iso_now().isoformat()}))
        self.assertEqual(dev.readback_release_install(op), 'failed')
        record.write_text(json.dumps({'status': 'failed', 'source_sha': sha[:12],
                                      'started_at': (before - dt.timedelta(hours=1)).isoformat()}))
        self.assertIsNone(dev.readback_release_install(op), 'an older transaction proves nothing')
        self.assertEqual(dev._var('release-update-status.json').name, om_release.RECORD.name)

    def test_maintenance_hermes_unit_and_preview_read_back_natively(self):
        import datetime as dt
        before = c.iso_now() - dt.timedelta(minutes=5)
        op = self.op(started=before)
        (self.var / 'machine-update-status.json').write_text(json.dumps(
            {'phase': 'accepted', 'scope': 'system', 'updated_at': c.iso_now().isoformat(), 'operation': op['id']}))
        self.assertEqual(dev.readback_system_maintain(op), 'succeeded')
        # PES #102 delta review F4: a newer record another run wrote never answers for this operation.
        for other in ({'operation': 'op-ba9876543210'}, {}):
            (self.var / 'machine-update-status.json').write_text(json.dumps(
                {'phase': 'accepted', 'scope': 'system', 'updated_at': c.iso_now().isoformat(), **other}))
            self.assertIsNone(dev.readback_system_maintain(op))
        with patch.object(dev, '_hermes_journal', return_value={'phase': 'rolled-back', 'reason': 'restart',
                                                                'started_at': c.iso_now().isoformat()}):
            self.assertEqual(dev.readback_hermes_restart(op), 'failed')
        with patch.object(dev, '_hermes_journal', return_value={'phase': 'accepted', 'reason': 'restart',
                                                                'started_at': before.isoformat()}):
            self.assertEqual(dev.readback_hermes_restart(op), 'succeeded')
        stamp = '@' + str(int(c.iso_now().timestamp()))
        with patch.object(dev, '_run', Commands({'show': show(Result='success', ExecMainExitTimestamp=stamp)})):
            self.assertEqual(dev.readback_unit_start(self.op({'unit': 'om-project-audit.service'}, started=before)),
                             'succeeded')
        with patch.object(dev, '_run', Commands({'show': show(Result='success', ExecMainExitTimestamp='@1')})):
            self.assertIsNone(dev.readback_unit_start(self.op({'unit': 'om-project-audit.service'}, started=before)))
        with patch.object(c, 'LOCAL_REG', self.tmp), \
                patch.object(dev, '_run', Commands({'show': show(LoadState='not-found', ActiveState='inactive')})):
            self.assertEqual(dev.readback_preview_down(self.op({'id': 'gone'})), 'succeeded')

    def test_a_reboot_is_proven_by_its_own_dispatch_or_run_in_the_planned_boot_and_a_new_boot_id(self):
        def op(steps=(), history=()):
            return {'id': 'op-0123456789ab', 'plan': {'facts': {'boot_id': 'boot-a', 'reboot_pending': None}},
                    'steps': list(steps), 'history': list(history)}
        def step(effect, **extra):
            return dict({'n': 1, 'state': 'unknown', 'dispatch': {'op': 'op-0123456789ab', 'n': 1, 'effect': effect}},
                        **extra)
        ran = [{'state': 'running', 'boot_id': 'boot-a'}]
        with patch.object(c, 'boot_id', return_value='boot-a'):
            self.assertIsNone(dev.readback_reboot(op([step(dev.REBOOT_EFFECT)], ran)), 'the same boot: not (yet)')
        with patch.object(c, 'boot_id', return_value='boot-b'):
            # The actual unknown effect: its step reached systemctl, and the machine runs another boot.
            self.assertEqual(dev.readback_reboot(op([step(dev.REBOOT_EFFECT)])), 'succeeded')
            self.assertEqual(dev.readback_reboot(op([step(dev.REBOOT_EFFECT), {'n': 2, 'kind': 'readback'}])),
                             'succeeded')
            self.assertIsNone(dev.readback_reboot(op([step('dev.reboot')], ran)),
                              'it stopped before systemctl: a later boot proves nothing')
            # The unit ended with the machine before settling: it ran in the planned boot, was lost after it.
            self.assertEqual(dev.readback_reboot(op([{'n': 1, 'state': 'running'}],
                                                    ran + [{'state': 'unknown', 'boot_id': 'boot-b'}])), 'succeeded')
            self.assertIsNone(dev.readback_reboot(op([], ran + [{'state': 'unknown', 'boot_id': 'boot-a'}])),
                              'its executor was lost within the planned boot: a later reboot proves nothing')
            self.assertIsNone(dev.readback_reboot(op([], [{'state': 'running', 'boot_id': 'boot-0'}])),
                              'it ran in another boot than its plan')
            self.assertIsNone(dev.readback_reboot(op()), 'no record that it ran at all')
            self.assertIsNone(dev.readback_reboot(self.op(facts={})), 'a plan without a boot id proves nothing')


# ---------- the family against its table ----------

class TableTests(unittest.TestCase):
    def test_every_step_is_a_family_d_row_with_the_credential_the_row_names(self):
        rows = {cap.id: cap for cap in caps.CAPABILITIES if cap.family == 'D' or cap.id == 'dev.journal'}
        for cap_id, (function, credential) in dev.STEPS.items():
            with self.subTest(cap_id):
                self.assertIn(cap_id, rows)
                self.assertTrue(credential is None or credential in rows[cap_id].audience)
        for cap_id in dev.PLANNERS:
            self.assertEqual(caps.get(cap_id).cls in ('M', 'D'), True)
        self.assertEqual(families.steps()['dev.release.install'][0], dev.release_install)
        self.assertIs(families.planner('dev.release.install'), dev.plan_release_install)
        # Orca maintenance (4.1.0) and the reboot are rows with a planner, a root step and a native readback.
        for cap_id, step, planner, readback in (('dev.orca.maintain', dev.orca_maintain, dev.plan_orca_maintain,
                                                 dev.readback_orca_maintain),
                                                ('dev.reboot', dev.reboot, dev.plan_reboot, dev.readback_reboot)):
            with self.subTest(cap_id):
                cap = caps.get(cap_id)
                self.assertEqual((cap.cls, cap.profile, bool(cap.implemented), bool(cap.notice)), ('D', 'root', True, True))
                self.assertEqual(families.steps()[cap_id], (step, None))
                self.assertIs(families.planner(cap_id), planner)
                self.assertIs(families.readback(cap_id), readback)
        self.assertNotIn('dev.preview.apply', caps.BY_ID)
        self.assertEqual(caps.get('dev.release.install').validate({}, {}), {}, 'a release install may name no commit')

    def test_the_journal_executor_gets_the_journal_group_and_no_route_to_local_networks(self):
        argv = adm.launch_argv('op-0123456789ab', 1, caps.get('dev.journal'), wait=True)
        props = [a.split('=', 1)[1] for a in argv if a.startswith('--property=')]
        self.assertIn('SupplementaryGroups=systemd-journal', props)
        self.assertTrue(any(p.startswith('IPAddressDeny=') and '192.168.0.0/16' in p for p in props))
        self.assertEqual(dev.NETWORK, {}, 'no family D executor needs an address beyond the core\'s')



class HermesConfigureTests(unittest.TestCase):
    """dev.hermes.configure: one preference, validated, written root-only and put in force by a restart."""

    def setUp(self):
        import tempfile
        import om_hermes_paths as hp
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.settings = pathlib.Path(tmp.name) / 'hermes.json'
        self.settings.write_text(json.dumps(dict(hp.SETTINGS_DEFAULT, telegram_user_id='123456789')))
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(hp, 'LOCK', str(self.settings.with_name('hermes.lock'))))
        stack.enter_context(patch.object(hp, 'JOURNAL', self.settings.parent / 'receipts'))
        stack.enter_context(patch('om_hermes_update.TRUSTED_UID', os.getuid()))
        stack.enter_context(patch.object(hp, 'SETTINGS', self.settings))
        stack.enter_context(patch.object(hp, 'STAGED', pathlib.Path(tmp.name) / 'staged'))
        self.staged = pathlib.Path(tmp.name) / 'staged'
        self.journal = {'id': 'before', 'phase': 'accepted'}
        stack.enter_context(patch('om_core.config', return_value={'repos': ['os']}))
        self.events = []

    def configure(self, setting, value, chats=(), restart=None):
        import subprocess
        step = {'op': 'op-0123456789ab', 'n': 1, 'args': {'setting': setting, 'value': value}}
        restart = restart or (lambda s, **_: self.events.append('hermes') or {'native': {'after': 'b' * 32}})
        relay = lambda: self.events.append('relay') or subprocess.CompletedProcess([], 0, b'', b'')
        return dev.hermes_configure(step, restart=restart, relay_restart=relay, chats=lambda: list(chats),
                                    journal=lambda: dict(self.journal), rerender=lambda: self.events.append('render'))

    def test_configure_waits_for_management_then_restarts_with_the_lock_released(self):
        from concurrent.futures import ThreadPoolExecutor
        import fcntl
        import threading
        import om_hermes_paths as hp

        blocked = threading.Event()
        flock = fcntl.flock

        def observe(fd, flags):
            try:
                return flock(fd, flags)
            except BlockingIOError:
                blocked.set()
                raise

        def restart(_step, **_kwargs):
            # The real restart is a separate child and has to acquire this same file lock.
            with open(hp.LOCK, 'rb') as child:
                flock(child, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return {'native': {}}

        before = self.settings.read_bytes()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with open(hp.LOCK, 'a') as holder, patch.object(fcntl, 'flock', side_effect=observe):
                flock(holder, fcntl.LOCK_EX)
                work = pool.submit(self.configure, 'memory_notifications', 'off', restart=restart)
                self.assertTrue(blocked.wait(2), 'configure did not wait for the existing Hermes lock')
                self.assertEqual(self.settings.read_bytes(), before)
            self.assertTrue(work.result(timeout=3)['native']['changed'])

    def test_initial_write_and_rollback_render_run_under_the_management_lock(self):
        import om_hermes_update as update
        atomic = c.atomic
        publish = update.publish_settings
        writes = []

        def publish_settings(data):
            self.assertGreater(update._depth(), 0)
            writes.append(self.settings)
            return publish(data)

        def write(*args):
            self.assertGreater(update._depth(), 0)
            writes.append(args[0])
            return atomic(*args)

        def failed(_step, **_kwargs):
            self.assertEqual(update._depth(), 0)
            raise ex.StepError('hermes_restart', 'fixture failure')

        def render():
            self.assertGreater(update._depth(), 0)
            writes.append('render')

        step = {'op': 'op-0123456789ab', 'n': 1, 'args': {'setting': 'memory_notifications', 'value': 'off'}}
        before = self.settings.read_bytes()
        with patch.object(update, 'publish_settings', side_effect=publish_settings), \
                patch.object(c, 'atomic', side_effect=write), self.assertRaises(ex.StepError):
            dev.hermes_configure(step, chats=lambda: [], journal=lambda: self.journal, restart=failed, rerender=render)
        self.assertEqual(writes, [self.settings, self.settings, 'render'])
        self.assertEqual(self.settings.read_bytes(), before)

    def test_failed_restart_preserves_a_later_settings_write(self):
        import om_hermes_update as update
        later = dict(json.loads(self.settings.read_text()), scheduling=False)

        def failed(_step, **_kwargs):
            with update.management():
                c.atomic(self.settings, json.dumps(later), 0o600)
            raise ex.StepError('hermes_restart', 'fixture failure')

        with self.assertRaises(ex.StepError):
            self.configure('memory_notifications', 'off', restart=failed)
        self.assertEqual(json.loads(self.settings.read_text()), later)
        self.assertNotIn('render', self.events)

    def test_failed_restart_keeps_an_atomic_replacement_even_with_identical_bytes(self):
        import om_hermes_update as update

        for existed in (True, False):
            with self.subTest(existed=existed):
                if not existed:
                    self.settings.unlink()
                replacement = {}

                def failed(_step, **_kwargs):
                    with update.management():
                        content = self.settings.read_bytes()
                        original_inode = self.settings.stat().st_ino
                        c.atomic(self.settings, content.decode(), 0o600)
                        replacement.update(content=content, inode=self.settings.stat().st_ino)
                        self.assertNotEqual(replacement['inode'], original_inode)
                    raise ex.StepError('hermes_restart', 'fixture failure')

                with self.assertRaises(ex.StepError) as error:
                    self.configure('memory_notifications', 'off', restart=failed)
                self.assertFalse(error.exception.definite)
                self.assertEqual(self.settings.stat().st_ino, replacement['inode'])
                self.assertEqual(self.settings.read_bytes(), replacement['content'])
                self.assertNotIn('render', self.events)

    def test_unrelated_accepted_restart_cannot_claim_configures_settings(self):
        import om_hermes_update as update

        before = self.settings.read_bytes()
        for reason in ('restart', 'configure'):
            with self.subTest(reason=reason):
                self.events.clear()

                def failed(_step, *, configure=None):
                    with update.management():
                        self.journal = {'id': '1' * 32, 'reason': reason, 'phase': 'accepted',
                                        'acceptance': {'server': 'PASS', 'invocation': 'b' * 32}}
                        if reason == 'configure':
                            self.journal.update(id='2' * 32, configure=dict(configure, attempt='c' * 32))
                    raise ex.StepError('hermes_restart', 'fixture failure')

                with self.assertRaises(ex.StepError) as error:
                    self.configure('memory_notifications', 'off', restart=failed)
                self.assertNotIn('restarted with', str(error.exception))
                self.assertFalse(error.exception.definite)
                self.assertEqual(self.settings.read_bytes(), before)
                self.assertEqual(self.events, ['render'])

    def test_later_restart_cannot_hide_configure_acceptance_or_trigger_rollback(self):
        import uuid
        import om_hermes_update as update

        def failed(step, *, configure):
            key = f"omctl:hermes-configure:{step['op']}:{step['n']}"
            receipt = {'schema_version': 1, 'id': uuid.uuid5(uuid.NAMESPACE_URL, key).hex,
                       'reason': 'configure', 'configure': configure, 'started_at': '2026-01-02T00:00:00+00:00',
                       'acceptance': {'server': 'PASS', 'invocation': 'b' * 32}}
            with update.management():
                update.save(receipt, 'accepted')
                self.journal = {'schema_version': 1, 'id': 'f' * 32, 'reason': 'restart'}
                update.save(self.journal, 'accepted')
            raise ex.StepError('readback', 'superseded probe')

        with self.assertRaises(ex.StepError) as error:
            self.configure('memory_notifications', 'off', restart=failed)
        self.assertIn('restarted with memory_notifications off', str(error.exception))
        self.assertFalse(error.exception.definite)
        self.assertNotIn('render', self.events)
        self.assertEqual(json.loads(self.settings.read_text())['memory_notifications'], 'off')
        op = {'id': 'op-0123456789ab', 'args': {'setting': 'memory_notifications', 'value': 'off'},
              'steps': [{'n': 1, 'started_at': '2026-01-01T00:00:00+00:00'}]}
        self.assertEqual(dev.readback_hermes_configure(op), 'succeeded')
        self.assertIsNone(dev.readback_hermes_configure(dict(op, id='op-1123456789ab')))

    def test_settlement_does_not_credit_an_unrelated_accepted_restart(self):
        op = {'id': 'op-0123456789ab', 'args': {'setting': 'memory_notifications', 'value': 'verbose'},
              'steps': [{'n': 1, 'started_at': '2026-01-01T00:00:00+00:00'}]}
        unrelated = {'id': 'a' * 32, 'reason': 'restart', 'phase': 'accepted', 'started_at': '2026-01-02T00:00:00+00:00',
                     'acceptance': {'invocation': 'b' * 32}}
        with patch.object(dev, '_hermes_journal', return_value=unrelated):
            self.assertIsNone(dev.readback_hermes_configure(op))

    def test_lock_contention_before_write_is_definite_and_after_write_is_uncertain(self):
        import fcntl
        import om_hermes_paths as hp
        import om_hermes_update as update

        before = self.settings.read_bytes()
        with open(hp.LOCK, 'a') as holder, patch.object(update, 'MANAGEMENT_TIMEOUT', 0.01):
            fcntl.flock(holder, fcntl.LOCK_EX)
            with self.assertRaises(ex.StepError) as error:
                self.configure('memory_notifications', 'off')
            self.assertTrue(error.exception.definite)
            self.assertIn('wait', str(error.exception))
            self.assertEqual(self.settings.read_bytes(), before)
            self.assertEqual(self.events, [])
            fcntl.flock(holder, fcntl.LOCK_UN)

            def failed(_step, **_kwargs):
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                raise ex.StepError('hermes_restart', 'fixture failure')

            with self.assertRaises(ex.StepError) as error:
                self.configure('memory_notifications', 'off', restart=failed)
            self.assertFalse(error.exception.definite)
            self.assertIn('wait', str(error.exception))
            self.assertEqual(json.loads(self.settings.read_bytes())['memory_notifications'], 'off')
            self.assertEqual(self.events, [])

    def test_a_preference_changes_and_hermes_restarts_with_it(self):
        out = self.configure('memory_notifications', 'off')
        self.assertEqual(out['verdict'], 'memory_notifications changed from verbose to off; OM Hermes restarted with it')
        self.assertEqual(json.loads(self.settings.read_text())['memory_notifications'], 'off')
        self.assertEqual(oct(self.settings.stat().st_mode & 0o777), '0o600')
        self.assertEqual(self.events, ['hermes'])
        self.events.clear()
        self.assertIn('nothing changed', self.configure('memory_notifications', 'off')['verdict'])
        self.assertEqual(self.events, [])
        self.assertIn('from on to off', self.configure('scheduling', 'off')['verdict'])
        self.assertEqual(self.events, ['hermes'])
        self.configure('memory_notifications', 'verbose')
        self.assertNotIn('memory_notifications', json.loads(self.settings.read_text()),
                         'a preference back at its default leaves the file, so 4.0.1 still reads it')

    def test_an_open_chat_or_a_failed_restart_leaves_the_setting_as_it_was(self):
        # Review (lifecycle M2): a refused restart left the setting written and the operation unknown.
        import om_hermes_update as update

        before = self.settings.read_text()
        with self.assertRaises(ex.StepError) as e:
            self.configure('memory_notifications', 'off', chats=['om-hermes-chat-0123456789ab.service'])
        self.assertEqual((e.exception.code, e.exception.definite), ('chat_open', True))
        self.assertEqual(self.settings.read_text(), before)

        def fails(step, **_kwargs):
            raise ex.StepError('hermes_restart', 'exited 1')
        with self.assertRaises(ex.StepError) as e:
            self.configure('memory_notifications', 'off', restart=fails)
        self.assertEqual(self.settings.read_text(), before, 'the previous value is back')
        self.assertEqual(self.events, ['render'], 'the managed config follows it; the relay was not restarted')
        self.assertTrue(e.exception.definite, 'no activation ran: nothing changed')
        self.events.clear()

        def accepted_then_probe_fails(step, *, configure):
            with update.management():
                self.journal = {'id': 'a' * 32, 'reason': 'configure', 'phase': 'accepted',
                                'configure': dict(configure, settings=update.settings_version()[0]),
                                'acceptance': {'server': 'PASS', 'invocation': 'b' * 32}}
            raise ex.StepError('hermes_restart', 'boundary probe FAILED')
        # Review (delta N4): the activation took the new value; it is kept and the probe failure reported.
        with self.assertRaises(ex.StepError) as e:
            self.configure('memory_notifications', 'off', restart=accepted_then_probe_fails)
        self.assertIn('OM Hermes restarted with memory_notifications off, but', str(e.exception))
        self.assertEqual(json.loads(self.settings.read_text())['memory_notifications'], 'off')
        self.assertFalse(e.exception.definite)
        (self.settings).write_text(before)
        self.journal = {'id': 'before', 'phase': 'accepted'}
        self.staged.symlink_to('/nonexistent-release')
        with self.assertRaises(ex.StepError) as e:
            self.configure('memory_notifications', 'off')
        self.assertEqual((e.exception.code, e.exception.definite), ('staged', True))
        self.staged.unlink()
        self.events.clear()
        binding = {'operation': 'op-0123456789ab', 'step': 1, 'attempt': 'a' * 32,
                   'settings': update.settings_version()[0]}
        receipt = {'id': 'a' * 32, 'phase': 'accepted', 'reason': 'configure',
                   'started_at': '2026-01-02T00:00:00+00:00', 'configure': binding,
                   'acceptance': {'server': 'PASS', 'invocation': 'b' * 32}}
        with patch.object(dev, '_hermes_journal', return_value=receipt), \
                patch.object(dev, '_since', return_value=100.0):
            op = {'id': 'op-0123456789ab', 'args': {'setting': 'busy_messages', 'value': 'queue'}, 'steps': [{'n': 1}]}
            with patch.object(dev, '_show', return_value={'ActiveEnterTimestamp': '@50'}):
                self.assertIsNone(dev.readback_hermes_configure(op))
            with patch.object(dev, '_show', return_value={'ActiveEnterTimestamp': '@200'}):
                self.assertEqual(dev.readback_hermes_configure(op), 'succeeded')
            # Review (delta N10): the relay must have restarted after the change for busy_messages.
            with patch.object(dev, '_show', return_value={'ActiveEnterTimestamp': '@50'}):
                self.assertIsNone(dev.readback_hermes_configure(op))

    def test_a_value_outside_the_preference_changes_nothing(self):
        before = self.settings.read_text()
        for setting, value in (('loop_max_ticks', '0'), ('busy_messages', 'later'), ('busy_messages', 'ask'),
                               ('busy_messages', 'steer'), ('busy_messages', 'interrupt'), ('scheduling', 'maybe'),
                               ('telegram_user_id', '1'), ('mcp_servers', '{}')):
            with self.subTest(setting), self.assertRaises(ex.StepError) as e:
                self.configure(setting, value)
            self.assertTrue(e.exception.definite)
            self.assertIn('Nothing changed', str(e.exception))
        self.assertEqual(self.settings.read_text(), before)
        self.assertEqual(self.events, [])



class HostCheckRowTests(unittest.TestCase):
    def test_the_report_comes_back_redacted_with_only_what_needs_attention(self):
        import subprocess as sp
        report = {'schema_version': 2, 'generated_at': 'now', 'passed': False, 'scope': 'full',
                  'summary': {'health': 'attention', 'coverage': 'full',
                              'items': {'fault': 1, 'coverage': 0, 'deferred': 1, 'ok': 40}},
                  'checks': [{'id': 'identity', 'check': 'identity', 'level': 'PASS', 'detail': 'dev', 'category': 'ok'},
                             {'id': 'x', 'check': 'space:/', 'level': 'WARN', 'category': 'fault',
                              'detail': 'token ghp_' + 'a' * 36, 'remedy': 'free space on /'},
                             {'id': 'r', 'check': 'reboot-pending', 'level': 'INFO', 'category': 'deferred', 'detail': 'k'}]}
        out = dev.host_check({'args': {}}, run=lambda argv, timeout: sp.CompletedProcess(
            argv, 1, ('warning: noise\n' + json.dumps(report)).encode(), None))
        self.assertEqual(out['verdict'], 'Host check: attention, 40 passed, 1 to look at, 1 your decisions, 0 not checked')
        self.assertEqual([r['check'] for r in out['data']['attention']], ['space:/', 'reboot-pending'])
        self.assertNotIn('ghp_', json.dumps(out))
        with self.assertRaises(ex.StepError) as e:
            dev.host_check({'args': {}}, run=lambda argv, timeout: sp.CompletedProcess(argv, 2, b'Traceback', None))
        self.assertTrue(e.exception.definite)


if __name__ == '__main__':
    unittest.main()
