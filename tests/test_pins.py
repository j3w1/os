"""Pin inspection, release preparation and cleanup.

Git runs for real, in temporary directories: a bare "origin", the canonical clone under a
fixture HOME, and the task worktree the command creates. Everything the command would
otherwise learn from this machine (host, owner, the registry, the workspace contract) is
patched, and Git's own configuration is pointed at the fixture.
"""
import contextlib
import io
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import support
from support import ROOT
import ce_core
import ce_machine_update as mu
import ce_pins
import ce_process_tree
import ce_toolchain as tc
import ce_kit
import ce_manage
from ce_delivery_policy import read_policy
import ce_worktree
import ce_project_contract as contract
from ce_dev import model

#: The pins check uses the standard test runner.
SUITE_ARGV = ['bash', 'tests/run.sh', 'tests', '--jobs', str(read_policy()['train_gate_jobs']),
              '--chromium-jobs', str(read_policy()['train_chromium_jobs'])]

_REAL_DERIVED_PINS = tc.derived_pins

TOOLCHAIN = {'schema_version': 1, 'validated_source_date': '2026-09-23', 'node_major': 24,
             'pnpm': '12.6.0', 'claude': '2.1.280', 'junie_build': '3419.7', 'agy': '1.5.14', 'orca': 'v1.4.209',
             'oh_my_zsh': {'repo': 'https://github.com/ohmyzsh/ohmyzsh.git', 'commit': 'c' * 40},
             'npm_packages': {'pnpm': '12.6.0', '@openai/codex': '0.156.1', 'vercel': '59.25.4'},
             'note': 'reviewed'}
PINS = [{'path': ['claude'], 'reviewed': '2.1.280', 'candidate': '2.1.281'},
        {'path': ['npm_packages', 'vercel'], 'reviewed': '59.25.4', 'candidate': '59.26.0'}]
CHANGELOG = '# Changelog\n\n## 2.20.0 — 2026-09-25\n\nThe previous release.\n'


class ReviewedToolchainTests(unittest.TestCase):
    def test_node_and_hermes_use_an_integer_major_and_an_atomic_release_pin(self):
        hermes = {
            'repo': 'https://github.com/NousResearch/hermes-agent.git',
            'tag': 'v0.23.6',
            'commit': 'a6d60eda2aa6d0bf59189a79647ca8e35600a141',
            'version': '0.23.6',
            'python': '3.14.8',
        }
        previous = dict(hermes, tag='v0.22.2', version='0.22.2', commit='d923a5eb487a17c0a68801bba9ef0f56c81040a8')
        reviewed = dict(TOOLCHAIN, hermes=previous)
        observed = {name: str(value) for _, name, value in tc.pin_entries(reviewed)}
        observed.update(node='26', hermes=hermes['tag'] + '+' + hermes['commit'])
        with patch.object(tc, 'observations', return_value={name: {'value': value} for name, value in observed.items()}), \
                patch('ce_hermes_update.installed_pin', return_value=hermes):
            _, newer, older, errors = tc.inspect_pins(reviewed)
        self.assertEqual((older, errors), ([], []))
        self.assertEqual(newer, [
            {'path': ['node_major'], 'reviewed': 24, 'candidate': 26},
            {'path': ['hermes'], 'reviewed': previous, 'candidate': hermes},
        ])
        self.assertEqual(mu.with_pins(reviewed, newer), dict(TOOLCHAIN, node_major=26, hermes=hermes))


class PinsTests(unittest.TestCase):

    def test_governed_publication_refuses_changed_observation_or_base(self):
        approved = ce_pins.selected_inputs(self.canonical)
        previous = self.live['claude']
        self.live['claude'] = '2.1.282'
        with self.assertRaisesRegex(ValueError, 'candidates or base changed'):
            self.prepare(approved=approved)
        self.assertEqual(list((self.home / 'worktrees/os').iterdir()), [])
        self.live['claude'] = previous
        approved['base'] = 'f' * 40
        with self.assertRaisesRegex(ValueError, 'candidates or base changed'):
            self.prepare(approved=approved)

    def test_governed_publication_refuses_changed_installed_dependency_lock(self):
        approved = ce_pins.selected_inputs(self.canonical)
        lock = self.tree / 'current/package-lock.json'
        lock.write_text(lock.read_text() + '\n')
        with self.assertRaisesRegex(ValueError, 'candidates or base changed'):
            self.prepare(approved=approved)

    def test_same_version_pod_bytes_changed_during_gates_cannot_be_published(self):
        reviewed = {'repo': 'https://github.com/j3w1/pod.git', 'commit': 'c' * 40,
                    'version': '0.6.6', 'bundle_digest': 'd' * 64}
        self.other_release('reviewed-pod', {ce_pins.PIN_FILE: json.dumps(dict(TOOLCHAIN, pod=reviewed)) + '\n'})
        self.live['pod'] = '0.8.0'
        material = {'version': '0.8.0', 'bundle_digest': 'a' * 64}
        published = dict(reviewed, version='0.8.0', bundle_digest='a' * 64, commit='b' * 40)
        gates = ce_pins.run_gates
        def change_bytes(tree, log):
            gates(tree, log)
            material['bundle_digest'] = 'e' * 64
        before = self.origin_head()
        with patch.object(tc, 'pod_material', side_effect=lambda: dict(material)), \
                patch.object(tc, 'published_pod_pin', return_value=published), \
                patch.object(ce_pins, 'run_gates', side_effect=change_bytes):
            with self.assertRaisesRegex(model.Refused, 'Pod material changed during the gates'):
                self.prepare()
        self.assertEqual(self.origin_head(), before)
        self.assertTrue(any((self.home / 'worktrees/os').iterdir()))

    def setUp(self):
        self.t = tempfile.TemporaryDirectory(); self.addCleanup(self.t.cleanup)
        self.base = pathlib.Path(self.t.name)
        self.home = self.base / 'home'
        (self.home / 'worktrees/os').mkdir(parents=True)
        (self.home / 'evidence').mkdir()
        self.pending = self.base / 'var/pending.json'
        self.pending.parent.mkdir()
        env = {'HOME': str(self.base / 'githome'), 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_AUTHOR_NAME': 't',
               'GIT_AUTHOR_EMAIL': 't@x', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@x'}
        (self.base / 'githome').mkdir()
        capture = ce_worktree.capture
        def native_capture(argv, *args, **kwargs):
            if 'role-reservations' in argv:
                return 0, json.dumps({'roles': {}})  # this disposable fixture has no CE role worktrees
            return capture(argv, *args, **kwargs)
        for patcher in (patch.dict(os.environ, env),
                        patch.object(ce_pins, 'HOME', self.home), patch.object(ce_worktree, 'HOME', self.home),
                        patch.object(ce_worktree, 'config', return_value={'repos': ['os']}),
                        patch.object(ce_worktree, 'capture', side_effect=native_capture),
                        patch.object(ce_worktree, 'assert_not_in_use'),
                        patch.object(contract, 'enforce', return_value=[]),
                        patch.object(ce_core, 'require_host'), patch.object(ce_core, 'require_owner'),
                        patch.object(mu, 'PENDING', self.pending)):
            patcher.start(); self.addCleanup(patcher.stop)
        self.origin = self.base / 'origin.git'
        seed = self.seed()
        subprocess.run(['git', 'clone', '-q', '--bare', str(seed), str(self.origin)], check=True)

        self.canonical = self.home / 'dev/os'
        subprocess.run(['git', 'clone', '-q', str(self.origin), str(self.canonical)], check=True)
        self.live = {name: value for _, name, value in tc.pin_entries(TOOLCHAIN)}
        # The published digests and the installed npm lock are proven in DerivedPinTests; here they
        # stand in, so these tests follow the Git flow alone.
        self.tree = self.base / 'npm-tools'
        for patcher in (patch.object(tc, 'observations', side_effect=lambda execute=True: {
                            name: tc.seen(value, 'test') for name, value in self.live.items()}),
                        patch.object(tc, 'installed_versions', side_effect=lambda: dict(self.live)),
                        patch.object(ce_kit, 'installed_release', return_value={'version': '2.20.0'}),
                        patch.object(tc, 'derived_pins', return_value=([], [])),
                        patch.object(mu, 'NPM_TREES', self.tree),
                        # This fixture's npm tool set: a complete tree holds exactly these.
                        patch.object(mu, 'NPM', tuple(TOOLCHAIN['npm_packages']))):
            patcher.start(); self.addCleanup(patcher.stop)
        self.record()

    def seed(self, toolchain=None):
        seed = support.git_repo(self.base / 'seed', {
            'VERSION': '2.20.0\n', 'CHANGELOG.md': CHANGELOG, '.gitignore': '__pycache__/\n',
            'kit/templates/toolchain.json': json.dumps(toolchain or TOOLCHAIN, indent=2) + '\n',
            'docs/reference/SOURCES.md': '- Orca **v1.4.209**, https://github.com/stablyai/orca/blob/v1.4.209/x .\n',
            'docs/agents/ORCA.md': 'The kit pins Orca **v1.4.209** in toolchain.json; v1.4.2090 is not it.\n',
            'tests/run.sh': '#!/bin/bash\nexit 0\n'}, home=self.base)
        (seed / 'tools').mkdir()
        for name in ('make-manifest.py', 'verify-release.py'):
            shutil.copy(ROOT / 'tools' / name, seed / 'tools' / name)
        support.git(seed, 'add', '-A', home=self.base)
        subprocess.run([sys.executable, 'tools/make-manifest.py'], cwd=seed, check=True, capture_output=True)
        support.git(seed, 'add', '-A', home=self.base)
        support.git(seed, 'commit', '-q', '-m', 'release 2.20.0', home=self.base)
        return seed

    def installed_lock(self):
        """The locked npm tree maintenance leaves for the live versions."""
        packages = {name: self.live[mu.pin_label(['npm_packages', name])] for name in TOOLCHAIN['npm_packages']}
        current = self.tree / 'current'
        current.mkdir(parents=True, exist_ok=True)
        (current / 'package.json').write_text(mu.npm_manifest(packages))
        (current / 'package-lock.json').write_text(json.dumps({'lockfileVersion': 3, 'packages': {
            '': {'dependencies': packages}, **{'node_modules/' + name: {'version': v} for name, v in packages.items()}}}))
        (current / '.ce-complete').write_text('x\n')

    def record(self, pins=None, **over):
        pins = PINS if pins is None else pins
        for pin in pins:
            self.live[mu.pin_label(pin['path'])] = pin['candidate']
        self.installed_lock()
        self.pending.write_text(json.dumps({'schema_version': 2, 'id': mu.candidate_id(pins),
                                            'created_at': '2026-09-23T20:40:16+00:00', 'scope': 'system',
                                            'installed_release': '2.20.0', 'installed_commit': 'a' * 40,
                                            'pins': pins, **over}))
        self.task = 'pins-' + mu.candidate_id(pins)

    def other_release(self, name, files, *, branch='main'):
        """Someone else's commit reaching origin/<branch>."""
        work = self.base / ('other-' + name)
        subprocess.run(['git', 'clone', '-q', '-b', branch, str(self.origin), str(work)], check=True)
        for rel, text in files.items():
            (work / rel).write_text(text)
        subprocess.run([sys.executable, 'tools/make-manifest.py'], cwd=work, check=True, capture_output=True)
        support.git(work, 'add', '-A', home=self.base)
        support.git(work, 'commit', '-q', '-m', name, home=self.base)
        support.git(work, 'push', '-q', 'origin', 'HEAD:' + branch, home=self.base)


        return support.git(work, 'rev-parse', 'HEAD', home=self.base).stdout.strip()

    def prepared_show(self, rel):
        return support.git(self.candidate, 'show', self.commit + ':' + rel, home=self.base).stdout


    def origin_head(self, ref='main'):
        return support.git(self.origin, 'rev-parse', ref, home=self.base).stdout.strip()

    def prepare(self, attempt=0, approved=None):
        before = self.origin_head()
        with patch('sys.stdout', new_callable=io.StringIO) as out:
            result = ce_pins._prepare_candidate(self.canonical, attempt, approved=approved)
        self.out = out.getvalue()
        self.assertEqual(self.origin_head(), before)
        if isinstance(result, tuple):
            self.candidate, self.commit = result
            self.assertEqual(ce_pins.must(self.candidate, 'rev-parse', 'HEAD').strip(), self.commit)
            self.assertEqual(ce_pins.must(self.candidate, 'rev-parse', 'HEAD^').strip(), before)
        return result

    def test_main_refuses_before_fetch_or_write(self):
        before = self.origin_head()
        with patch.object(ce_pins, 'git', side_effect=AssertionError('unexpected Git command')), \
                patch.object(ce_pins, '_prepare_candidate', side_effect=AssertionError('unexpected preparation')), \
                self.assertRaises(model.Refused) as caught:
            ce_pins.main([])
        self.assertEqual(str(caught.exception), ce_pins.PINS_UNAVAILABLE)
        self.assertEqual(self.origin_head(), before)
        self.assertFalse(any((self.home / 'worktrees/os').iterdir()))

    # ---------- the normal path ----------

    def test_one_pin_release_lands_on_the_newest_main_and_nothing_else_moves(self):
        canonical_head = support.git(self.canonical, 'rev-parse', 'HEAD', home=self.base).stdout.strip()
        moved = self.other_release('2.20.1', {'VERSION': '2.20.1\n', 'README': 'newer main\n'})
        tree, head = self.prepare()

        self.assertEqual(support.git(tree, 'rev-parse', head + '^', home=self.base).stdout.strip(), moved,
                         'built on the newest origin/main, not on the old checkout')
        changed = support.git(tree, 'diff', '--name-only', moved, head, home=self.base).stdout.split()
        # An npm version moves with the exact lock its installed tools came from.
        self.assertEqual(sorted(changed), ['CHANGELOG.md', 'SHA256SUMS', 'VERSION', 'kit/templates/npm-tools/package-lock.json',
                                           'kit/templates/npm-tools/package.json', 'kit/templates/toolchain.json'])
        self.assertEqual(self.prepared_show('VERSION'), '2.20.2\n', 'a PATCH bump of the newest main')
        pins = json.loads(self.prepared_show('kit/templates/toolchain.json'))
        self.assertEqual(pins, mu.with_pins(TOOLCHAIN, PINS), 'only the candidate pins changed')
        log = self.prepared_show('CHANGELOG.md')
        self.assertTrue(log.startswith('# Changelog\n\n## 2.20.2 — '))
        self.assertIn('| claude | `2.1.280` | `2.1.281` |', log)
        self.assertIn('| vercel | `59.25.4` | `59.26.0` |', log)
        self.assertIn('## 2.20.0 — 2026-09-25', log, 'history is kept below the new entry')
        subject = support.git(tree, 'log', '-1', '--format=%s', home=self.base).stdout.strip()
        self.assertEqual(subject, 'Pin update 2.20.2: Claude Code 2.1.281, Vercel CLI 59.26.0')
        body = support.git(tree, 'log', '-1', '--format=%b', home=self.base).stdout
        self.assertIn('- npm_packages.vercel: 59.25.4 -> 59.26.0', body)
        # An independent checkout of the prepared branch verifies on its own.
        fresh = self.base / 'fresh'
        subprocess.run(['git', 'clone', '-q', '-b', 'agent/' + self.task, str(self.canonical), str(fresh)], check=True)
        self.assertEqual(ce_pins.must(fresh, 'rev-parse', 'HEAD').strip(), head)


        verified = subprocess.run([sys.executable, 'tools/verify-release.py'], cwd=fresh, capture_output=True, text=True)
        self.assertEqual(verified.returncode, 0, verified.stdout)
        # Preparation leaves the canonical checkout untouched and the candidate local.
        self.assertEqual(support.git(self.canonical, 'rev-parse', 'HEAD', home=self.base).stdout.strip(), canonical_head)
        self.assertEqual(support.git(self.canonical, 'status', '--porcelain', home=self.base).stdout, '')
        self.assertEqual(tree, self.home / 'worktrees/os' / self.task)
        self.assertIn('agent/' + self.task, support.git(self.canonical, 'branch', home=self.base).stdout)
        self.assertFalse((self.home / 'evidence/os' / self.task / 'landed.json').exists())

    def test_main_moving_during_preparation_rebuilds_once_and_never_forces(self):
        real_gates = ce_pins.run_gates
        moved = []

        def gates_then_someone_pushes(tree, log):
            real_gates(tree, log)
            if not moved:
                moved.append(self.other_release('race', {'VERSION': '2.21.0\n', 'README': 'raced\n'}))

        with patch.object(ce_pins, 'run_gates', side_effect=gates_then_someone_pushes):
            with self.assertRaises(ce_pins.TargetMoved):
                self.prepare()
            self.assertEqual(self.origin_head(), moved[0])
            tree, head = self.prepare(1)

        self.assertEqual(support.git(tree, 'rev-parse', head + '^', home=self.base).stdout.strip(), moved[0],
                         'the other push is kept, and the pin release sits on top of it')
        self.assertEqual(self.prepared_show('VERSION'), '2.21.1\n')
        self.assertEqual(self.origin_head(), moved[0])
        evidence = self.home / 'evidence/os' / self.task
        self.assertTrue((evidence / 'gates-1.log').is_file() and (evidence / 'gates-2.log').is_file())

    def test_main_advancing_to_a_newer_pin_during_gates_stops_the_retry(self):
        gates = ce_pins.run_gates
        pushed = []
        def advance(tree, log):
            gates(tree, log)
            pushed.append(self.other_release('newer-tools', {ce_pins.PIN_FILE: json.dumps(
                mu.with_pins(TOOLCHAIN, [{'path': ['claude'], 'candidate': '2.1.290'}])) + '\n'}))
        with patch.object(ce_pins, 'run_gates', side_effect=advance) as check, \
             patch.object(ce_manage, 'offer', return_value=False):
            with self.assertRaises(ce_pins.TargetMoved):
                self.prepare()
            self.assertEqual(self.origin_head(), pushed[0])
            self.assertEqual(self.prepare(1), 1)
        self.assertEqual(check.call_count, 1)
        self.assertEqual(self.origin_head(), pushed[0])
        self.assertFalse(any((self.home / 'worktrees/os').iterdir()))
        self.assertIn('installed 2.1.281; reviewed 2.1.290', self.out)

    def test_both_pnpm_paths_use_the_observed_version(self):
        self.live['pnpm'] = '12.7.0'
        self.installed_lock()
        tree, head = self.prepare()
        pins = json.loads(self.prepared_show(ce_pins.PIN_FILE))
        self.assertEqual(pins['pnpm'], '12.7.0')
        self.assertEqual(pins['npm_packages']['pnpm'], '12.7.0')
        # The lock the installed tools came from travels with their versions.
        manifest = json.loads(self.prepared_show(ce_pins.NPM_DIR + '/package.json'))
        self.assertEqual(manifest['dependencies']['pnpm'], '12.7.0')
        self.assertIn('lockfileVersion', self.prepared_show(ce_pins.NPM_DIR + '/package-lock.json'))

    def test_changelog_lists_each_changed_tool_once_with_both_pnpm_paths(self):
        self.live['pnpm'] = '12.7.0'
        self.installed_lock()
        tree, head = self.prepare()
        log = self.prepared_show('CHANGELOG.md')
        rows = [line for line in log.splitlines() if line.startswith('| ')][2:]
        self.assertEqual(rows, [
            '| claude | `2.1.280` | `2.1.281` |',
            '| pnpm | `12.6.0` | `12.7.0` |',
            '| vercel | `59.25.4` | `59.26.0` |',
        ])
        pins = json.loads(self.prepared_show(ce_pins.PIN_FILE))
        self.assertEqual(pins['pnpm'], '12.7.0')
        self.assertEqual(pins['npm_packages']['pnpm'], '12.7.0')
        self.assertTrue(log.endswith(CHANGELOG.removeprefix('# Changelog\n\n')))

    def test_pin_subject_names_each_tool_once(self):
        self.live['pnpm'] = '12.7.0'
        self.installed_lock()
        tree, head = self.prepare()
        subject = support.git(tree, 'log', '-1', '--format=%s', home=self.base).stdout.strip()
        self.assertEqual(subject, 'Pin update 2.20.1: Claude Code 2.1.281, pnpm 12.7.0, Vercel CLI 59.26.0')
        body = support.git(tree, 'log', '-1', '--format=%b', home=self.base).stdout
        self.assertIn('- pnpm: 12.6.0 -> 12.7.0', body)
        self.assertIn('- npm_packages.pnpm: 12.6.0 -> 12.7.0', body)

    def test_pin_subject_counts_tools_instead_of_pin_paths(self):
        pins = PINS + [
            {'path': ['pnpm'], 'reviewed': '12.6.0', 'candidate': '12.7.0'},
            {'path': ['npm_packages', 'pnpm'], 'reviewed': '12.6.0', 'candidate': '12.7.0'},
            {'path': ['junie_build'], 'reviewed': '3419.7', 'candidate': '3419.8'},
        ]
        message = ce_pins.commit_message('2.20.1', {}, pins, 'a' * 40)
        self.assertEqual(message.splitlines()[0], 'Pin update 2.20.1: 4 live-verified tool pins')

    def test_pin_console_names_each_tool_once_when_preparing_and_landed(self):
        self.live['pnpm'] = '12.7.0'
        self.installed_lock()
        tree, head = self.prepare()
        preparing = self.out.split('Preparing pin release ', 1)[1].splitlines()[1:4]
        self.assertEqual(preparing, [
            '  claude 2.1.280 -> 2.1.281',
            '  pnpm 12.6.0 -> 12.7.0',
            '  vercel 59.25.4 -> 59.26.0',
        ])
        self.assertEqual(self.out.count('  pnpm 12.6.0 -> 12.7.0\n'), 1)

    def test_changelog_keeps_distinct_was_and_now_values_in_one_tool_row(self):
        pins = [
            {'path': ['pnpm'], 'reviewed': '12.6.0', 'candidate': '12.7.0'},
            {'path': ['npm_packages', 'pnpm'], 'reviewed': '12.5.0', 'candidate': '12.8.0'},
        ]
        log = ce_pins.changelog_entry('2.20.1', {}, pins, [], None)
        rows = [line for line in log.splitlines() if line.startswith('| ')][2:]
        self.assertEqual(rows, ['| pnpm | `12.6.0 / 12.5.0` | `12.7.0 / 12.8.0` |'])
        subject = ce_pins.commit_message('2.20.1', {}, pins, 'a' * 40).splitlines()[0]
        self.assertEqual(subject, 'Pin update 2.20.1: pnpm 12.7.0 / 12.8.0')

    def test_npm_versions_without_their_lock_are_never_published(self):
        self.live['vercel'] = '59.27.0'       # installed some other way: no lock for these versions
        before = self.origin_head()
        with self.assertRaisesRegex(Exception, 'not installed from a lock') as e:
            self.prepare()
        self.assertEqual(self.origin_head(), before)
        # SEAL #97 R10 / PES #102: the refusal names the tool and the narrow remedy, not a full --system run.
        self.assertIn('vercel 59.27.0 runs from outside OS\'s lock', str(e.exception))
        self.assertIn('--only', str(e.exception))
        self.assertNotIn('--system', str(e.exception))
        # PES #102 review F7: only a selection with an npm tool re-locks; the remedy names those alone.
        self.assertIn('--only NPM_TOOL, where NPM_TOOL is one of pnpm, codex, vercel, neonctl', str(e.exception))
        self.assertIn('A selection without an npm tool does not touch the lock', str(e.exception))

    def test_an_incomplete_npm_tree_is_refused_as_incomplete_with_the_rebuild_that_repairs_it(self):
        # PES #102 delta review F7: a tree whose install never completed, at exactly the published versions, was
        # refused with the version-mismatch remedy, which an --only run could not apply (it took the no-op path).
        (self.tree / 'current/.ce-complete').unlink()
        before = self.origin_head()
        with self.assertRaisesRegex(Exception, 'npm tool tree is incomplete') as e:
            self.prepare()
        self.assertEqual(self.origin_head(), before)
        self.assertIn('installation never completed', str(e.exception))
        self.assertIn('rebuilds it from a fresh lock', str(e.exception))
        self.assertNotIn('runs from outside CE', str(e.exception), 'not a version or provenance difference')
        self.assertNotIn('runs from outside OS', str(e.exception), 'not a version or provenance difference')

    def test_any_newer_reviewed_pin_blocks_the_entire_release(self):
        self.other_release('bump', {'kit/templates/toolchain.json': json.dumps(
            mu.with_pins(TOOLCHAIN, [{'path': ['claude'], 'candidate': '2.1.290'}]), indent=2) + '\n'})
        before = self.origin_head()
        with patch.object(ce_manage, 'offer', return_value=False), patch.object(ce_pins, 'run_gates') as gates:
            self.assertEqual(self.prepare(), 1)
        self.assertEqual(self.origin_head(), before)
        gates.assert_not_called()
        self.assertFalse(any((self.home / 'worktrees/os').iterdir()))
        self.assertIn('installed 2.1.281; reviewed 2.1.290', self.out)
        self.assertIn('sudo omctl host update apply --system', self.out)

    def test_nothing_is_pushed_when_main_already_carries_every_pin(self):
        self.other_release('carried', {'kit/templates/toolchain.json':
                                       json.dumps(mu.with_pins(TOOLCHAIN, PINS), indent=2) + '\n'})
        before = self.origin_head()
        self.assertEqual(self.prepare(), 0)
        self.assertEqual(self.origin_head(), before)
        self.assertIn('Nothing to land', self.out)
        self.assertFalse((self.home / 'worktrees/os' / self.task).exists())

    def test_an_orca_pin_moves_its_citations_and_says_so(self):
        self.record([{'path': ['orca'], 'reviewed': 'v1.4.209', 'candidate': 'v1.4.210'}])
        tree, head = self.prepare()

        self.assertIn('Orca **v1.4.210**', self.prepared_show('docs/reference/SOURCES.md'))
        self.assertIn('/blob/v1.4.210/x', self.prepared_show('docs/reference/SOURCES.md'))
        self.assertEqual(self.prepared_show('docs/agents/ORCA.md'),
                         'The kit pins Orca **v1.4.210** in toolchain.json; v1.4.2090 is not it.\n',
                         'only the exact tag is replaced')
        log = self.prepared_show('CHANGELOG.md')
        self.assertIn('`docs/reference/SOURCES.md`, `docs/agents/ORCA.md` now name `v1.4.210`', log.replace('\n', ' '))

    # ---------- refusals, each leaving everything as it was ----------

    def test_missing_or_stale_candidate_never_controls_publication(self):
        self.pending.write_text('{broken')
        self.live['claude'] = '2.1.282'
        tree, head = self.prepare()
        self.assertEqual(json.loads(self.prepared_show(ce_pins.PIN_FILE))['claude'], '2.1.282')
        self.assertEqual(self.pending.read_text(), '{broken', 'owner pins never rewrites root history')

        self.pending.unlink()
        self.live['claude'] = '2.1.283'
        tree, head = self.prepare()
        self.assertEqual(json.loads(self.prepared_show(ce_pins.PIN_FILE))['claude'], '2.1.283')

    def test_missing_live_probe_blocks_before_release_work(self):
        self.live['orca'] = None
        before = self.origin_head()
        with self.assertRaises(model.Refused) as error:
            self.prepare()
        self.assertIn('orca', str(error.exception))
        self.assertEqual(self.origin_head(), before)
        self.assertFalse(any((self.home / 'worktrees/os').iterdir()))

    def test_changed_live_versions_after_gates_never_push(self):
        gates = ce_pins.run_gates
        def changed(tree, log):
            gates(tree, log)
            self.live['claude'] = '2.1.299'
        before = self.origin_head()
        with patch.object(ce_pins, 'run_gates', side_effect=changed):
            with self.assertRaises(model.Refused) as error:
                self.prepare()
        self.assertIn('changed during the gates', str(error.exception))
        self.assertEqual(self.origin_head(), before)

    def stopped_suite(self, before_waiting=''):
        """Publish while the suite hangs; at its time limit it has a child and that child's own child running."""
        pids = self.base / 'pids'
        pids.mkdir()
        self.other_release('hanging-suite', {'tests/run.sh': (
            '#!/bin/bash\n[ "$1" = tests ] || exit 0\n' + before_waiting
            + "setsid bash -c 'setsid sleep 300 & echo $! >\"$0/grandchild\"; echo $$ >\"$0/child\"; wait' "
            + str(pids) + ' &\nwait\n')})

        def running():
            found = {}
            for file in pids.iterdir():
                state = ce_process_tree.proc_stat(int(file.read_text() or 0))
                if state is not None and state.state != b'Z':
                    found[file.name] = state.pid
            return found

        limits, gates = [], [argv for _, argv in ce_pins.GATES]

        class AtLimit(subprocess.Popen):
            """The time limit is reached as soon as the whole tree runs, however busy the host is."""

            def wait(self, timeout=None):
                if timeout is not None and self.args in gates:
                    limits.append(timeout)
                if timeout is not None and self.args[:3] == ['bash', 'tests/run.sh', 'tests']:
                    deadline = time.monotonic() + 60
                    while set(running()) != {'child', 'grandchild'}:
                        if time.monotonic() > deadline:
                            raise AssertionError('the hanging suite never started')
                        time.sleep(0.02)
                    raise subprocess.TimeoutExpired(self.args, timeout)
                return super().wait(timeout=timeout)

        def end_leftovers():
            for pid in running().values():
                os.kill(pid, signal.SIGKILL)

        self.addCleanup(end_leftovers)
        before = self.origin_head()
        with patch.object(ce_process_tree.subprocess, 'Popen', AtLimit), \
                self.assertRaisesRegex(ValueError, 'may take 50 minutes together; the test suite did not finish') as error:
            self.prepare()
        self.assertEqual(running(), {}, 'a child of a child went on after the time limit')
        self.assertEqual(len(limits), 3)
        self.assertTrue(3000 >= limits[0] > limits[1] > limits[2], 'the checks share one limit')
        self.assertEqual(self.origin_head(), before)
        logs = self.home / 'evidence/os' / self.task
        self.assertTrue(list(logs.glob('gates-*.log')), 'the log stays')
        return str(error.exception), self.home / 'worktrees/os' / self.task

    def test_a_suite_at_its_time_limit_ends_with_all_its_children_and_leaves_no_folder(self):
        message, folder = self.stopped_suite()
        self.assertIn('The prepared worktree is removed', message)
        self.assertFalse(folder.exists())
        self.assertNotIn('agent/' + self.task, support.git(self.canonical, 'branch', home=self.base).stdout)

    def test_a_stopped_suite_keeps_a_folder_that_holds_something_else(self):
        message, folder = self.stopped_suite('echo changed >>VERSION\n')
        self.assertIn('is kept: it no longer holds exactly what this command prepared', message)
        self.assertIn('changed', (folder / 'VERSION').read_text())

    def test_a_stopped_suite_keeps_a_new_file_and_the_prepared_release(self):
        message, folder = self.stopped_suite('echo mine >notes\n')
        self.assertIn('is kept: it no longer holds exactly what this command prepared', message)
        self.assertEqual((folder / 'notes').read_text(), 'mine\n')
        self.assertEqual((folder / 'VERSION').read_text(), '2.20.1\n')

    def test_a_process_whose_parent_has_exited_ends_with_its_group(self):
        """A group's leader is in the tree; its member's own parent is gone, so only the group leads to it."""
        pid = self.base / 'orphan'
        script = f"setsid bash -c 'bash -c \"sleep 300 & echo \\$! >{pid}.new; mv {pid}.new {pid}\"; sleep 300' & wait"

        class AtLimit(subprocess.Popen):
            def wait(self, timeout=None):
                if timeout is not None:
                    deadline = time.monotonic() + 60
                    while not pid.exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    raise subprocess.TimeoutExpired(self.args, timeout)
                return super().wait()

        with patch.object(ce_process_tree.subprocess, 'Popen', AtLimit), self.assertRaises(subprocess.TimeoutExpired):
            ce_core.run(['bash', '-c', script], timeout=60, whole_tree=True)
        orphan = int(pid.read_text())
        state = ce_process_tree.proc_stat(orphan)
        if state is not None and state.state != b'Z':
            os.kill(orphan, signal.SIGKILL)
            self.fail('the orphan went on after the time limit')

    def test_update_offer_selects_scope_preserves_confirmations_and_exits(self):
        for paths, flag in (([['claude']], '--system'), ([['orca']], '--orca'),
                            ([['orca'], ['claude']], '--all')):
            older = [{'path': path, 'candidate': '1.0.0', 'reviewed': '2.0.0'} for path in paths]
            with self.subTest(flag), patch.object(ce_manage, 'offer', return_value=True) as offer, \
                 patch.object(ce_pins, 'run', return_value=subprocess.CompletedProcess([], 0)) as run, \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(ce_pins.update_offer(older), 0)
                self.assertEqual(offer.call_args.args[1], 'UPDATE')
                self.assertEqual([call.args[0] for call in run.call_args_list], [
                    ['omctl', 'host', 'update', 'plan', flag], ['sudo', 'omctl', 'host', 'update', 'apply', flag]])

    def test_update_failure_and_noninteractive_defer_publish_nothing(self):
        self.live['claude'] = '2.0.0'
        before = self.origin_head()
        with patch.object(ce_manage, 'offer', return_value=True), \
             patch.object(ce_pins, 'run', wraps=ce_pins.run) as run:
            # Patch only maintenance execution, keeping real Git inspection.
            real = run._mock_wraps
            run.side_effect = lambda args, **kw: subprocess.CompletedProcess(args, 7) if args[0] == 'omctl' else real(args, **kw)
            self.assertEqual(self.prepare(), 7)
        with patch('sys.stdin', io.StringIO()):
            self.assertEqual(self.prepare(), 1)
        self.assertEqual(self.origin_head(), before)
        self.assertFalse(any((self.home / 'worktrees/os').iterdir()))

    def test_older_pod_does_not_offer_an_update_that_cannot_change_it(self):
        older = [{'path': ['pod'], 'candidate': {'version': '0.6.6'}, 'reviewed': {'version': '0.8.0'}}]
        with patch.object(ce_manage, 'offer') as offer, patch.object(ce_pins, 'run') as run, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(ce_pins.update_offer(older), 1)
        offer.assert_not_called()
        run.assert_not_called()
        self.assertIn('--system does not upgrade Pod', output.getvalue())

    def test_a_dirty_canonical_checkout_is_refused_before_anything_is_fetched(self):
        self.other_release('upstream', {'README': 'x\n'})
        (self.canonical / 'notes.txt').write_text('mine')
        before = support.git(self.canonical, 'rev-parse', 'origin/main', home=self.base).stdout
        with self.assertRaises(model.Refused) as e:
            self.prepare()
        self.assertIn('?? notes.txt', str(e.exception))
        self.assertEqual(support.git(self.canonical, 'rev-parse', 'origin/main', home=self.base).stdout, before)
        self.assertEqual((self.canonical / 'notes.txt').read_text(), 'mine')

    def test_a_failing_gate_pushes_nothing_and_keeps_the_worktree_and_log(self):
        self.other_release('broken-gate', {'tests/run.sh': '#!/bin/bash\necho suite failed\nexit 1\n'})
        before = self.origin_head()
        with self.assertRaises(ValueError) as e:
            self.prepare()
        self.assertIn('static checks failed', str(e.exception)); self.assertIn('suite failed', str(e.exception))
        self.assertEqual(self.origin_head(), before)
        self.assertTrue((self.home / 'worktrees/os' / self.task / 'VERSION').is_file())
        # A rerun does not paper over it.
        with self.assertRaises(model.Refused) as e:
            self.prepare()
        self.assertIn('A previous run for this observation', str(e.exception))

    def test_a_commit_that_is_not_exactly_the_pin_release_is_never_pushed(self):
        real_gates = ce_pins.run_gates

        def gates_then_tamper(tree, log):
            real_gates(tree, log)
            (tree / 'kit/templates/toolchain.json').write_text('{"claude": "evil"}\n')
            subprocess.run(['git', '-C', str(tree), 'add', '-A'], check=True)

        before = self.origin_head()
        with patch.object(ce_pins, 'run_gates', side_effect=gates_then_tamper):
            with self.assertRaises(ValueError) as e:
                self.prepare()
        self.assertIn('not exactly the pin release', str(e.exception))
        self.assertEqual(self.origin_head(), before)

    def test_the_version_bump_is_patch_only_and_refuses_what_it_cannot_parse(self):
        self.assertEqual(ce_pins.next_version('2.20.9\n'), '2.20.10')
        with self.assertRaises(ValueError):
            ce_pins.next_version('2.21')

    # ---------- a188.2: isolated snapshot & forbid replacement/graft/shallow ----------

    def test_tracking_ref_movement_between_fetch_and_read_uses_isolated_snapshot_and_leaves_canonical_clean(self):
        stale = self.origin_head('main')
        moved = self.other_release('2.20.1', {'VERSION': '2.20.1\n', 'README': 'fresh\n'})
        real_git = ce_pins.git

        def corrupt_tracking_refs_after_fetch(root, *args, **kwargs):
            result = real_git(root, *args, **kwargs)
            if args and args[0] == 'fetch' and result[0] == 0:
                support.git(self.canonical, 'update-ref', 'refs/remotes/origin/main', stale, home=self.base)
                support.git(self.canonical, 'update-ref', 'refs/remotes/origin/other', stale, home=self.base)
            return result

        with patch.object(ce_pins, 'git', side_effect=corrupt_tracking_refs_after_fetch):
            tree, head = self.prepare()

        self.assertEqual(support.git(tree, 'rev-parse', head + '^', home=self.base).stdout.strip(), moved)
        self.assertEqual(self.prepared_show('VERSION'), '2.20.2\n')
        snap_refs = support.git(self.canonical, 'for-each-ref', 'refs/ce-pins-snap', home=self.base).stdout.strip()
        self.assertEqual(snap_refs, '', 'temporary snapshot refs must be cleaned up')
        self.assertEqual(support.git(self.canonical, 'status', '--porcelain', home=self.base).stdout, '')

    def test_local_git_replace_altering_version_or_base_tree_is_refused(self):
        before = self.origin_head('main')
        ver_blob = support.git(self.canonical, 'rev-parse', 'HEAD:VERSION', home=self.base).stdout.strip()
        fake_blob = subprocess.run(['git', '-C', str(self.canonical), 'hash-object', '-w', '--stdin'],
                                   input='9.9.9\n', text=True, capture_output=True, check=True).stdout.strip()
        support.git(self.canonical, 'replace', ver_blob, fake_blob, home=self.base)
        with patch.object(ce_pins, 'run_gates') as gates:
            with self.assertRaisesRegex(model.Refused, 'replacement refs'):
                self.prepare()
            with self.assertRaisesRegex(model.Refused, 'replacement refs'):
                ce_pins.selected_inputs(self.canonical)
        gates.assert_not_called()
        self.assertEqual(self.origin_head('main'), before)
        self.assertEqual(list((self.home / 'worktrees/os').iterdir()), [])
        self.assertEqual(support.git(self.canonical, 'status', '--porcelain', home=self.base).stdout, '')

    def test_shallow_or_grafted_repository_is_refused(self):
        before = self.origin_head('main')
        git_dir = pathlib.Path(support.git(self.canonical, 'rev-parse', '--git-dir', home=self.base).stdout.strip())
        if not git_dir.is_absolute():
            git_dir = (self.canonical / git_dir).resolve()
        grafts = git_dir / 'info' / 'grafts'
        grafts.parent.mkdir(parents=True, exist_ok=True)
        grafts.write_text(before + '\n')
        with patch.object(ce_pins, 'run_gates') as gates:
            with self.assertRaisesRegex(model.Refused, 'grafts'):
                self.prepare()
        gates.assert_not_called()
        grafts.unlink()
        shallow = git_dir / 'shallow'
        shallow.write_text(before + '\n')
        with patch.object(ce_pins, 'run_gates') as gates:
            with self.assertRaisesRegex(model.Refused, 'shallow'):
                self.prepare()
        gates.assert_not_called()
        shallow.unlink()
        self.assertEqual(self.origin_head('main'), before)

    # ---------- a188.3: single exact authority & push defaults / followTags ----------

    def test_mismatched_pushurl_to_alternative_bare_remote_is_refused(self):
        alt = self.base / 'alt-origin.git'
        subprocess.run(['git', 'clone', '-q', '--bare', str(self.origin), str(alt)], check=True)
        before_origin = self.origin_head('main')
        before_alt = support.git(alt, 'rev-parse', 'main', home=self.base).stdout.strip()
        support.git(self.canonical, 'remote', 'set-url', '--push', 'origin', str(alt), home=self.base)
        with patch.object(ce_pins, 'run_gates') as gates:
            with self.assertRaisesRegex(model.Refused, 'fetch URL .* and push URL .* disagree'):
                self.prepare()
        gates.assert_not_called()
        self.assertEqual(self.origin_head('main'), before_origin)
        self.assertEqual(support.git(alt, 'rev-parse', 'main', home=self.base).stdout.strip(), before_alt)

    def test_push_instead_of_url_rewrite_to_alternative_remote_is_refused(self):
        alt = self.base / 'alt-rewrite.git'
        subprocess.run(['git', 'clone', '-q', '--bare', str(self.origin), str(alt)], check=True)
        before_origin = self.origin_head('main')
        before_alt = support.git(alt, 'rev-parse', 'main', home=self.base).stdout.strip()
        support.git(self.canonical, 'config', f'url.{alt}.pushInsteadOf', str(self.origin), home=self.base)
        with patch.object(ce_pins, 'run_gates') as gates:
            with self.assertRaisesRegex(model.Refused, 'disagree|pushInsteadOf'):
                self.prepare()
        gates.assert_not_called()
        self.assertEqual(self.origin_head('main'), before_origin)
        self.assertEqual(support.git(alt, 'rev-parse', 'main', home=self.base).stdout.strip(), before_alt)

    # ---------- a188.5: exact staged tree, sole parent, and explicit commit OID push ----------

    def test_gate_rewriting_staged_manifest_is_refused_before_push(self):
        real_gates = ce_pins.run_gates

        def tamper_manifest(tree, log):
            real_gates(tree, log)
            (tree / 'SHA256SUMS').write_text((tree / 'SHA256SUMS').read_text() + '# tampered\n')
            subprocess.run(['git', '-C', str(tree), 'add', 'SHA256SUMS'], check=True)

        before = self.origin_head('main')
        with patch.object(ce_pins, 'run_gates', side_effect=tamper_manifest):
            with self.assertRaisesRegex(ValueError, 'SHA256SUMS changed during gates'):
                self.prepare()
        self.assertEqual(self.origin_head('main'), before)

    def test_gate_inserting_empty_parent_commit_is_refused_before_push(self):
        real_gates = ce_pins.run_gates

        def insert_empty_parent(tree, log):
            real_gates(tree, log)
            # Stash staged index changes? No, commit --allow-empty with --only inserts an empty commit at HEAD!
            subprocess.run(['git', '-C', str(tree), 'commit', '-q', '--allow-empty', '--only', '-m', 'sneaky'], check=True)

        before = self.origin_head('main')
        with patch.object(ce_pins, 'run_gates', side_effect=insert_empty_parent):
            with self.assertRaisesRegex(ValueError, 'HEAD changed during gates'):
                self.prepare()
        self.assertEqual(self.origin_head('main'), before)


    # ---------- a188.6: post-push evidence persistence & narrow safe cleanup ----------

    def test_agy_digest_unavailable_blocks_only_agy_and_publishes_pod(self):
        reviewed_pod = {'repo': 'https://github.com/j3w1/pod.git', 'commit': 'c' * 40,
                        'version': '0.23.62', 'bundle_digest': 'd' * 64}
        reviewed_doc = dict(TOOLCHAIN, agy='1.5.30', agy_url='https://example/1.5.30.tar.gz',
                            agy_sha512='1' * 128, agy_sha256='2' * 64, pod=reviewed_pod)
        self.other_release('reviewed-agy-pod', {ce_pins.PIN_FILE: json.dumps(reviewed_doc, indent=2) + '\n'})
        self.live = {name: value for _, name, value in tc.pin_entries(reviewed_doc)}
        self.live['agy'] = '1.5.31'
        self.live['pod'] = '0.23.64'
        material = {'version': '0.23.64', 'bundle_digest': 'a' * 64}
        published_pod = dict(reviewed_pod, version='0.23.64', bundle_digest='a' * 64, commit='b' * 40)
        agy_pub = {'version': '1.5.32',
                   'url': mu.AGY_URL_PREFIX + '1.5.32-1/linux-x64/cli_linux_x64.tar.gz',
                   'sha512': 'e' * 128}
        with patch.object(tc, 'derived_pins', side_effect=_REAL_DERIVED_PINS), \
                patch.object(mu, 'agy_published', return_value=agy_pub), \
                patch.object(mu, '_owner_file_sha256', return_value='3' * 64), \
                patch.object(tc, 'pod_material', side_effect=lambda: dict(material)), \
                patch.object(tc, 'published_pod_pin', return_value=published_pod), \
                patch.object(tc, 'verify_pod_published'):
            plan = ce_pins.selected_inputs(self.canonical)
            self.assertEqual([p['path'] for p in plan['record']['pins']], [['pod']])
            by_tool = {row['tool']: row for row in plan['tools']}
            self.assertEqual(by_tool['agy']['state'], 'blocked')
            self.assertIn('Google publishes Antigravity CLI 1.5.32, not 1.5.31', by_tool['agy']['reason'])
            self.assertEqual(by_tool['pod']['state'], 'included')
            self.assertEqual(by_tool['claude']['state'], 'unchanged')
            self.assertEqual(by_tool['orca']['state'], 'unchanged')
            tree, head = self.prepare()
        self.assertIn('agy: blocked;', self.out)
        self.assertIn('Google publishes Antigravity CLI 1.5.32, not 1.5.31', self.out)
        self.assertIn('pod: included; newer installed material verified for publication', self.out)
        self.assertIn('claude: unchanged; matches reviewed pins', self.out)
        self.assertIn('orca: unchanged; matches reviewed pins', self.out)
        prepared = json.loads(self.prepared_show(ce_pins.PIN_FILE))
        self.assertEqual(prepared['pod'], published_pod)
        self.assertEqual(prepared['agy'], '1.5.30')
        self.assertEqual(prepared['agy_url'], reviewed_doc['agy_url'])
        self.assertEqual(prepared['agy_sha512'], reviewed_doc['agy_sha512'])
        self.assertEqual(prepared['agy_sha256'], reviewed_doc['agy_sha256'])

    def test_single_blocked_tool_with_no_other_newer_pin_refuses_and_publishes_nothing(self):
        reviewed_doc = dict(TOOLCHAIN, agy='1.5.30', agy_url='https://example/1.5.30.tar.gz',
                            agy_sha512='1' * 128, agy_sha256='2' * 64)
        self.other_release('reviewed-agy-only', {ce_pins.PIN_FILE: json.dumps(reviewed_doc, indent=2) + '\n'})
        self.live = {name: value for _, name, value in tc.pin_entries(reviewed_doc)}
        self.live['agy'] = '1.5.31'
        agy_pub = {'version': '1.5.32',
                   'url': mu.AGY_URL_PREFIX + '1.5.32-1/linux-x64/cli_linux_x64.tar.gz',
                   'sha512': 'e' * 128}
        before = self.origin_head()
        with patch.object(tc, 'derived_pins', side_effect=_REAL_DERIVED_PINS), \
                patch.object(mu, 'agy_published', return_value=agy_pub), \
                patch.object(mu, '_owner_file_sha256', return_value='3' * 64):
            with self.assertRaises(ValueError):
                ce_pins.selected_inputs(self.canonical)
            with self.assertRaises(model.Refused) as err:
                self.prepare()
        self.assertIn('Google publishes Antigravity CLI 1.5.32, not 1.5.31', str(err.exception))
        self.assertEqual(self.origin_head(), before)
        self.assertFalse(any((self.home / 'worktrees/os').iterdir()))

    def test_blocked_newer_pod_does_not_block_other_verified_tools(self):
        reviewed_pod = {'repo': 'https://github.com/j3w1/pod.git', 'commit': 'c' * 40,
                        'version': '0.23.62', 'bundle_digest': 'd' * 64}
        reviewed_doc = dict(TOOLCHAIN, pod=reviewed_pod)
        self.other_release('reviewed-pod-blocked', {ce_pins.PIN_FILE: json.dumps(reviewed_doc, indent=2) + '\n'})
        self.live = {name: value for _, name, value in tc.pin_entries(reviewed_doc)}
        self.live['pod'] = '0.23.65'
        self.live['claude'] = '2.1.281'
        material = {'version': '0.23.65', 'bundle_digest': 'a' * 64}
        with patch.object(tc, 'derived_pins', side_effect=_REAL_DERIVED_PINS), \
                patch.object(mu, 'claude_digest', return_value='f' * 64), \
                patch.object(mu, '_owner_file_sha256', return_value='f' * 64), \
                patch.object(tc, 'pod_material', side_effect=lambda: dict(material)), \
                patch.object(tc, 'published_pod_pin', side_effect=ValueError('Pod bundle not on main')):
            tree, head = self.prepare()
        self.assertIn('pod: blocked;', self.out)
        self.assertIn('Pod bundle not on main', self.out)
        self.assertIn('claude: included;', self.out)
        prepared = json.loads(self.prepared_show(ce_pins.PIN_FILE))
        self.assertEqual(prepared['claude'], '2.1.281')
        self.assertEqual(prepared['claude_sha256'], 'f' * 64)
        self.assertEqual(prepared['pod'], reviewed_pod)

    def test_local_binary_integrity_failure_refuses_even_when_another_tool_is_verifiable(self):
        reviewed_pod = {'repo': 'https://github.com/j3w1/pod.git', 'commit': 'c' * 40,
                        'version': '0.23.62', 'bundle_digest': 'd' * 64}
        reviewed_doc = dict(TOOLCHAIN, agy='1.5.30', agy_url='https://example/1.5.30.tar.gz',
                            agy_sha512='1' * 128, agy_sha256='2' * 64, pod=reviewed_pod)
        self.other_release('reviewed-local-integrity', {ce_pins.PIN_FILE: json.dumps(reviewed_doc, indent=2) + '\n'})
        material = {'version': '0.23.64', 'bundle_digest': 'a' * 64}
        published_pod = dict(reviewed_pod, version='0.23.64', bundle_digest='a' * 64, commit='b' * 40)
        before = self.origin_head()

        # Case 1: Claude local binary mismatch or unreadable must refuse the entire publication even when Pod is verifiable.
        for bad_hash in ('9' * 64, None):
            with self.subTest(tool='claude', bad_hash=bad_hash):
                self.live = {name: value for _, name, value in tc.pin_entries(reviewed_doc)}
                self.live['claude'] = '2.1.281'
                self.live['pod'] = '0.23.64'
                with patch.object(tc, 'derived_pins', side_effect=_REAL_DERIVED_PINS), \
                        patch.object(mu, 'claude_digest', return_value='f' * 64), \
                        patch.object(mu, '_owner_file_sha256', return_value=bad_hash), \
                        patch.object(tc, 'pod_material', side_effect=lambda: dict(material)), \
                        patch.object(tc, 'published_pod_pin', return_value=published_pod), \
                        patch.object(tc, 'verify_pod_published'):
                    with self.assertRaises(ValueError):
                        ce_pins.selected_inputs(self.canonical)
                    with self.assertRaises(model.Refused):
                        self.prepare()
                self.assertEqual(self.origin_head(), before)
                self.assertFalse(any((self.home / 'worktrees/os').iterdir()))

        # Case 2: agy local binary unreadable (both when upstream matches and when upstream serves a newer version) must refuse.
        for upstream_ver in ('1.5.31', '1.5.32'):
            with self.subTest(tool='agy', upstream_ver=upstream_ver):
                self.live = {name: value for _, name, value in tc.pin_entries(reviewed_doc)}
                self.live['agy'] = '1.5.31'
                self.live['pod'] = '0.23.64'
                agy_pub = {'version': upstream_ver,
                           'url': mu.AGY_URL_PREFIX + upstream_ver + '-1/linux-x64/cli_linux_x64.tar.gz',
                           'sha512': 'e' * 128}
                with patch.object(tc, 'derived_pins', side_effect=_REAL_DERIVED_PINS), \
                        patch.object(mu, 'agy_published', return_value=agy_pub), \
                        patch.object(mu, '_owner_file_sha256', return_value=None), \
                        patch.object(tc, 'pod_material', side_effect=lambda: dict(material)), \
                        patch.object(tc, 'published_pod_pin', return_value=published_pod), \
                        patch.object(tc, 'verify_pod_published'):
                    with self.assertRaises(ValueError):
                        ce_pins.selected_inputs(self.canonical)
                    with self.assertRaises(model.Refused):
                        self.prepare()
                self.assertEqual(self.origin_head(), before)
                self.assertFalse(any((self.home / 'worktrees/os').iterdir()))

        # Case 3: Claude upstream lookup fails AND local binary is unreadable must still refuse the entire publication.
        self.live = {name: value for _, name, value in tc.pin_entries(reviewed_doc)}
        self.live['claude'] = '2.1.281'
        self.live['pod'] = '0.23.64'
        with patch.object(tc, 'derived_pins', side_effect=_REAL_DERIVED_PINS), \
                patch.object(mu, 'claude_digest', side_effect=ValueError('upstream digest unavailable')), \
                patch.object(mu, '_owner_file_sha256', return_value=None), \
                patch.object(tc, 'pod_material', side_effect=lambda: dict(material)), \
                patch.object(tc, 'published_pod_pin', return_value=published_pod), \
                patch.object(tc, 'verify_pod_published'):
            with self.assertRaises(ValueError):
                ce_pins.selected_inputs(self.canonical)
            with self.assertRaises(model.Refused):
                self.prepare()
        self.assertEqual(self.origin_head(), before)
        self.assertFalse(any((self.home / 'worktrees/os').iterdir()))

    def test_blocked_newer_pod_material_changed_during_gates_refuses_push(self):
        reviewed_pod = {'repo': 'https://github.com/j3w1/pod.git', 'commit': 'c' * 40,
                        'version': '0.23.62', 'bundle_digest': 'd' * 64}
        reviewed_doc = dict(TOOLCHAIN, pod=reviewed_pod)
        self.other_release('reviewed-pod-gate-tamper', {ce_pins.PIN_FILE: json.dumps(reviewed_doc, indent=2) + '\n'})
        self.live = {name: value for _, name, value in tc.pin_entries(reviewed_doc)}
        self.live['pod'] = '0.23.65'
        self.live['claude'] = '2.1.281'
        material = {'version': '0.23.65', 'bundle_digest': 'a' * 64}
        real_gates = ce_pins.run_gates

        def tamper_pod_during_gates(tree, log):
            real_gates(tree, log)
            material['bundle_digest'] = 'e' * 64

        before = self.origin_head()
        with patch.object(tc, 'derived_pins', side_effect=_REAL_DERIVED_PINS), \
                patch.object(mu, 'claude_digest', return_value='f' * 64), \
                patch.object(mu, '_owner_file_sha256', return_value='f' * 64), \
                patch.object(tc, 'pod_material', side_effect=lambda: dict(material)), \
                patch.object(tc, 'published_pod_pin', side_effect=ValueError('Pod bundle not on main')), \
                patch.object(ce_pins, 'run_gates', side_effect=tamper_pod_during_gates):
            with self.assertRaisesRegex(model.Refused, 'Pod material changed during the gates'):
                self.prepare()
        self.assertEqual(self.origin_head(), before)


if __name__ == '__main__':
    unittest.main()
