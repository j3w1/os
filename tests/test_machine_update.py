"""Mocked maintenance safety and machine-lock regressions."""
import contextlib
import io
import json
import re
import subprocess
import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path; owner guard)
import om_machine_update as update
import om_kit
import om_orca_update

# The installed release is a fact about the machine, which a mocked maintenance run must
# supply rather than read: /usr/local/lib/om is not present on a runner, and a test
# that consults it is testing the box it happens to run on.
INSTALLED_OK = {'state': 'ok', 'version': '2.16.2', 'source_commit': 'a' * 40,
                'source_tree': 'b' * 40, 'manifest_digest': None, 'schema_version': 1,
                'path': '/usr/local/lib/om/release.json', 'detail': None}


def installed(record=None):
    return patch.object(om_kit, 'installed_release', return_value=record or INSTALLED_OK)


_BOUNDARY = None


def setUpModule():
    global _BOUNDARY
    _BOUNDARY = contextlib.ExitStack()
    _BOUNDARY.enter_context(patch('om_orca_window._service', return_value={'ActiveState': 'inactive', 'MainPID': '0', 'ControlGroup': ''}))
    _BOUNDARY.enter_context(patch('om_orca_window._write_once'))


def tearDownModule():
    _BOUNDARY.close()


class MachineUpdateTests(unittest.TestCase):

    def test_latest_npm_freezes_exact_versions(self):
        with patch.object(update, '_command', return_value='"1.2.3"'):
            versions = update.latest_npm()
        self.assertEqual(set(versions), set(update.NPM))
        with patch.object(update, '_command', return_value='["1.2.3"]'):
            self.assertEqual(update.latest_npm()['pnpm'], '1.2.3')
        with patch.object(update, '_command', return_value='"1.2.3-beta.1"'):
            with self.assertRaises(ValueError):
                update.latest_npm()

    def npm_fixture(self, d):
        """npm ci as a stand-in: it lays out node_modules from the manifest in the prefix it is given."""
        calls = []

        def run(argv, **kw):
            calls.append(list(argv))
            if 'ci' in argv:
                prefix = pathlib.Path(argv[argv.index('--prefix') + 1])
                deps = json.loads((prefix / 'package.json').read_text())['dependencies']
                for pkg, version in deps.items():
                    home = prefix / 'node_modules' / pkg
                    home.mkdir(parents=True)
                    (home / 'package.json').write_text(json.dumps({'version': version, 'bin': {pkg.split('/')[-1]: 'cli.js'}}))
                    (home / 'cli.js').write_text('')
        root = pathlib.Path(d) / '.npm-global'
        return calls, [patch.object(update, 'run', side_effect=run), patch.object(update, 'as_owner', side_effect=lambda a: a),
                       patch.object(update, 'NPM_ROOT', root), patch.object(update, 'NPM_TREES', root / 'ce-tools'),
                       patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid()))]

    def owned(self, target, prepare=None, owner=(1000, 1000)):
        handed = []
        with tempfile.TemporaryDirectory() as d, patch.object(update, 'uidgid', return_value=owner), \
             patch.object(update.os, 'fchown', side_effect=lambda fd, u, g: handed.append(os.readlink('/proc/self/fd/%d' % fd))):
            root = pathlib.Path(d)
            (root / '.cache').mkdir()
            outside = root / 'etc'
            outside.mkdir()
            if prepare:
                prepare(root, outside)
            try:
                update._owned_dir(root / target)
                error = None
            except ValueError as e:
                error = e
            return handed, error, root, sorted(p.name for p in outside.iterdir())

    def test_every_folder_created_for_the_owner_belongs_to_the_owner(self):
        handed, error, root, _ = self.owned('.cache/pnpm/store')
        self.assertIsNone(error)
        self.assertEqual(handed, [str(root / '.cache/pnpm'), str(root / '.cache/pnpm/store')],
                         'the existing ~/.cache is left alone; both new folders are handed over once')
        handed, error, root, _ = self.owned('.cache')
        self.assertEqual(handed, [str(root / '.cache')], 'an existing last folder is handed over as before')

    def test_a_folder_swapped_in_while_it_is_created_is_not_handed_over(self):
        # 2.24.0 re-review: between mkdir and open a worker can rename another folder from the same
        # parent onto the name; root would then have handed that folder over.
        real = os.mkdir

        def racing(name, mode=0o777, *, dir_fd=None):
            real(name, mode, dir_fd=dir_fd)
            if name == 'store':
                folder = os.open(name, os.O_RDONLY, dir_fd=dir_fd)
                os.close(os.open('left-by-a-worker', os.O_CREAT | os.O_WRONLY, dir_fd=folder))
                os.close(folder)
        with patch.object(update.os, 'mkdir', side_effect=racing):
            handed, error, root, _ = self.owned('.cache/pnpm/store')
        self.assertIn('changed while it was being created', str(error))
        self.assertNotIn(str(root / '.cache/pnpm/store'), handed)
        # A worker's own empty folder swapped in: not what the creator (root, in production) made.
        with patch.object(update.os, 'geteuid', return_value=os.getuid() + 7):
            handed, error, root, _ = self.owned('.cache/pnpm/store', owner=(os.getuid() + 9, 0))
        self.assertIn('changed while it was being created', str(error))
        self.assertEqual(handed, [])

    def test_an_existing_last_folder_of_another_account_is_not_handed_over(self):
        other = os.getuid() + 7
        with patch.object(update.os, 'geteuid', return_value=other + 1):
            handed, error, root, _ = self.owned('.cache', owner=(other, other))
        self.assertIn('belongs to another account', str(error))
        self.assertEqual(handed, [])
        # An empty folder root left behind (an interrupted run) is handed over, whatever uid runs this.
        other = os.getuid() + 7
        with patch.object(update.os, 'geteuid', return_value=os.getuid()):
            handed, error, root, _ = self.owned('.cache', owner=(other, other))
        self.assertIsNone(error)
        self.assertEqual(handed, [str(root / '.cache')])
        # Root's own folder with contents could have been renamed onto the name: it stays root's.
        other = os.getuid() + 7
        with patch.object(update.os, 'geteuid', return_value=os.getuid()):
            handed, error, root, _ = self.owned('.cache', owner=(other, other),
                                                prepare=lambda root, outside: (root / '.cache/x').touch())
        self.assertIn('is not empty', str(error))
        self.assertEqual(handed, [])

    def test_a_planted_link_stops_the_run_and_hands_nothing_over(self):
        # 2.24.0 re-review: root chowned through a link a worker planted in ~/.cache/pnpm, which
        # would hand /etc to the owner. A link at the leaf or on the way now stops the run.
        for planted in ('.cache/pnpm/store', '.cache/pnpm'):
            def plant(root, outside, planted=planted):
                (root / planted).parent.mkdir(parents=True, exist_ok=True)
                os.symlink(outside, root / planted)
            with self.subTest(planted):
                handed, error, root, inside = self.owned('.cache/pnpm/store', plant)
                self.assertIn('is a link or not a folder', str(error))
                self.assertFalse([h for h in handed if 'etc' in h], 'nothing reached through the link changes owner')
                self.assertNotIn('store', inside, 'nothing is created through the link')

    def test_a_manifest_that_widens_the_install_script_policy_installs_nothing(self):
        wider = json.loads(update.npm_manifest({'pnpm': '12.4.2'}))
        wider['allowScripts']['left-pad'] = True
        with tempfile.TemporaryDirectory() as d:
            calls, patches = self.npm_fixture(d)
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                for manifest in (json.dumps(wider), json.dumps({'dependencies': {'pnpm': '12.4.2'}})):
                    with self.assertRaisesRegex(ValueError, 'install-script policy'):
                        update.install_npm_locked(manifest, '{}')
                self.assertEqual(calls, [])

    def test_npm_tools_install_exactly_the_lock_and_switch_their_launchers(self):
        # 2.24.0: the top level was pinned but every transitive dependency was resolved at install time.
        manifest = update.npm_manifest({'pnpm': '12.4.2', '@openai/codex': '0.155.1'})
        with tempfile.TemporaryDirectory() as d:
            calls, patches = self.npm_fixture(d)
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                tree = update.install_npm_locked(manifest, '{"lockfileVersion": 3}')
                ci = [a for a in calls if 'ci' in a]
                self.assertEqual(ci[0][:2] + ci[0][3:], ['/usr/bin/npm', '--prefix', 'ci', '--no-audit', '--no-fund',
                                                        '--loglevel=error', '--fetch-timeout=30000'])
                # npm 12 refuses --allow-scripts on a project install (EALLOWSCRIPTS, found by the
                # clean-install check); the policy is the manifest's allowScripts field.
                self.assertEqual(json.loads((tree / 'package.json').read_text())['allowScripts'],
                                 {'esbuild': True, 'pnpm': True})
                self.assertFalse([a for a in calls if 'install' in a], 'a replay never resolves')
                link = update.NPM_ROOT / 'bin/codex'
                self.assertEqual(link.resolve(), tree / 'node_modules/@openai/codex/cli.js')
                self.assertEqual((tree / 'package-lock.json').read_text(), '{"lockfileVersion": 3}')
                # The same lock again downloads nothing and changes nothing.
                calls.clear()
                self.assertEqual(update.install_npm_locked(manifest, '{"lockfileVersion": 3}'), tree)
                self.assertEqual([a for a in calls if 'ci' in a], [])
                # A new lock goes beside the old one; the launchers move only once it is complete.
                newer = update.install_npm_locked(update.npm_manifest({'pnpm': '12.4.3', '@openai/codex': '0.155.1'}), '{}')
                self.assertTrue(tree.is_dir(), 'the previous set stays for rollback')
                self.assertEqual(link.resolve(), newer / 'node_modules/@openai/codex/cli.js')
                third = update.install_npm_locked(update.npm_manifest({'pnpm': '12.4.4', '@openai/codex': '0.155.1'}), '{}')
                self.assertFalse(tree.exists(), 'older sets are pruned')
                self.assertTrue(newer.is_dir() and third.is_dir())

    def test_a_lock_that_installs_other_versions_is_refused_and_moves_no_launcher(self):
        manifest = update.npm_manifest({'pnpm': '12.4.2'})
        with tempfile.TemporaryDirectory() as d:
            calls, patches = self.npm_fixture(d)
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                good = update.install_npm_locked(manifest, '{"a": 1}')
                real_run = update.run.side_effect

                def wrong(argv, **kw):
                    real_run(argv, **kw)
                    if 'ci' in argv:
                        prefix = pathlib.Path(argv[argv.index('--prefix') + 1])
                        (prefix / 'node_modules/pnpm/package.json').write_text(json.dumps({'version': '99.0.0', 'bin': 'x'}))
                stack.enter_context(patch.object(update, 'run', side_effect=wrong))
                with self.assertRaisesRegex(ValueError, 'installed 99.0.0'):
                    update.install_npm_locked(update.npm_manifest({'pnpm': '12.4.5'}), '{"a": 2}')
                self.assertEqual((update.NPM_ROOT / 'bin/pnpm').resolve(), good / 'node_modules/pnpm/cli.js')
                # An interrupted stage is replaced on the next run, never promoted.
                self.assertFalse([p for p in update.NPM_TREES.iterdir() if p.name.startswith('.stage') and (p / '.ce-complete').exists()])

    def test_the_reviewed_npm_lock_describes_the_pinned_tools(self):
        kit = pathlib.Path(__file__).resolve().parents[1] / 'kit'
        pins = json.loads((kit / 'templates/toolchain.json').read_text())
        manifest, lock = update.reviewed_npm(kit)
        self.assertEqual(json.loads(manifest)['dependencies'], pins['npm_packages'])
        self.assertEqual(manifest, update.npm_manifest(pins['npm_packages']))
        packages = json.loads(lock)['packages']
        self.assertEqual(packages['']['dependencies'], pins['npm_packages'])
        for name, version in pins['npm_packages'].items():
            self.assertEqual(packages['node_modules/' + name]['version'], version)
        missing = [k for k, v in packages.items() if k and not v.get('link') and not v.get('integrity')]
        self.assertEqual(missing, [], 'every locked package carries its integrity hash')

    def test_machine_lock_detects_tool_drift_and_pending_review(self):
        with tempfile.TemporaryDirectory() as folder:
            lock = pathlib.Path(folder) / 'lock.json'
            lock.write_text(json.dumps({'schema_version': 1, 'versions': {'codex': '1.2.3'}}))
            with patch.object(update, 'LOCK', lock):
                self.assertEqual(update.lock_status([{'tool': 'codex', 'installed': '1.2.3'}])['status'], 'CURRENT')
                self.assertEqual(update.lock_status([{'tool': 'codex', 'installed': '1.2.4'}])['status'], 'DRIFTED')

    def test_a_value_nothing_could_read_is_partial_not_drift(self):
        """A tool that could not be probed is an unanswered question, not a contradiction.

        Reporting it as drift names a remedy for a comparison that never happened; reporting
        it as CURRENT is worse, because it reads as a clean bill of health.
        """
        with tempfile.TemporaryDirectory() as folder:
            lock = pathlib.Path(folder) / 'lock.json'
            lock.write_text(json.dumps({'schema_version': 1, 'versions': {'codex': '1.2.3'}}))
            with patch.object(update, 'LOCK', lock), \
                 patch.object(update, 'package_versions', return_value={}):
                state = update.lock_status([{'tool': 'codex', 'installed': None}])
        self.assertEqual(state['status'], 'PARTIAL')
        self.assertEqual(state['unreadable'], ['codex'])
        self.assertEqual(state['drift'], [])

    def test_a_tool_the_machine_no_longer_has_is_drift_not_an_unread_value(self):
        """A probe that could not answer and a tool provably gone are different facts.

        The comparison already tells them apart; treating both as unread would let a tool
        the lock records, and the machine no longer has, read as merely uncomparable.
        """
        import om_toolchain as tc
        with tempfile.TemporaryDirectory() as folder:
            lock = pathlib.Path(folder) / 'lock.json'
            lock.write_text(json.dumps({'schema_version': 1,
                                        'versions': {'vercel': '48.0.0', 'codex': '1.2.3'}}))
            with patch.object(update, 'LOCK', lock), \
                 patch.object(update, 'package_versions', return_value={}):
                state = update.lock_status([
                    {'tool': 'vercel', 'reviewed': '48.0.0', 'installed': None, 'verdict': tc.MISSING},
                    {'tool': 'codex', 'reviewed': None, 'installed': None, 'verdict': tc.UNKNOWN}])
        self.assertEqual(state['status'], 'DRIFTED')
        self.assertEqual(state['drift'], ['vercel'])
        self.assertEqual(state['unreadable'], ['codex'])

    def test_a_lock_entry_with_no_row_at_all_is_partial(self):
        """A release that drops a pin leaves an entry nothing can be compared against."""
        with tempfile.TemporaryDirectory() as folder:
            lock = pathlib.Path(folder) / 'lock.json'
            lock.write_text(json.dumps({'schema_version': 1,
                                        'versions': {'codex': '1.2.3', 'retired-tool': '1.0'}}))
            with patch.object(update, 'LOCK', lock), \
                 patch.object(update, 'package_versions', return_value={}):
                state = update.lock_status([{'tool': 'codex', 'installed': '1.2.3'}])
        self.assertEqual(state['status'], 'PARTIAL')
        self.assertEqual(state['unreadable'], ['retired-tool'])

    def test_a_malformed_row_does_not_crash_the_lock_comparison(self):
        with tempfile.TemporaryDirectory() as folder:
            lock = pathlib.Path(folder) / 'lock.json'
            lock.write_text(json.dumps({'schema_version': 1, 'versions': {'codex': '1.2.3'}}))
            with patch.object(update, 'LOCK', lock):
                state = update.lock_status([{'tool': 'codex'}])
        self.assertEqual(state['status'], 'NOT_TESTED')

    def test_an_unidentifiable_installed_release_stops_dev_before_pacman(self):
        """Maintenance ends by writing a lock that names the installed kit.

        Finding out only then that it cannot be named would leave a transacted machine
        with no record of what it runs, so the question is asked before anything moves.
        """
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(update, 'PENDING', pathlib.Path(folder) / 'pending'), \
                 patch.object(update, 'STATE', pathlib.Path(folder) / 'state'), \
                 patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()), \
                 installed({'state': 'missing', 'version': None, 'detail': 'no release record'}), \
                 patch.object(om_orca_update, 'owner_admin'), \
                 patch.object(update, 'confirm') as confirm, \
                 patch.object(update, 'run') as run:
                with self.assertRaisesRegex(ValueError, 'cannot be identified'):
                    update.apply(pathlib.Path(folder), 'dev',
                                 {'packages': ['git'], 'tools': {'npm': {}, 'oh_my_zsh': 'a'*40,
                                                                 'orca': 'v1.0.0'}})
                run.assert_not_called()
                confirm.assert_not_called()

    def test_the_machine_lock_records_the_installed_release_not_the_checkout(self):
        import om_toolchain as tc
        root = pathlib.Path(__file__).resolve().parents[1]
        pinned = json.loads((root / 'kit/templates/toolchain.json').read_text())
        resolved = {'tools': {'npm': {}, 'oh_my_zsh': 'a' * 40, 'orca': pinned['orca']}}
        from support import tool_observations
        readable = tool_observations({'claude': pinned['claude'], 'junie': pinned['junie_build'],
                                      'agy': pinned['agy'],
                                      'node': str(pinned['node_major']), 'oh-my-zsh': 'a' * 40, 'orca': pinned['orca'],
                                      **{k: '1.0.0' for k in ('pnpm', 'codex', 'vercel', 'neonctl')}})
        # The direct (unrestricted) context, stated rather than inherited, so the suite gives one answer under
        # no new privileges too (second delta review N3); the confined verifier has its own regressions.
        with installed(), patch.object(tc, 'observe', side_effect=readable), \
                patch.object(tc, '_restricted', return_value=False):
            rows = update._verified_versions(root / 'kit', resolved)
        self.assertEqual(rows['kit']['installed'], '2.16.2',
                         'the lock must name the release on the machine, not the checkout')
        self.assertEqual(rows['kit']['reviewed'], tc._kit_version(root / 'kit'))

    def test_the_machine_lock_refuses_to_name_a_kit_it_cannot_read(self):
        root = pathlib.Path(__file__).resolve().parents[1]
        with installed({'state': 'unsafe', 'version': None, 'detail': 'the record is a symlink'}), \
             self.assertRaises(ValueError) as caught:
            update._verified_versions(root / 'kit', {'tools': {'npm': {}}})
        self.assertIn('cannot name the kit it locks', str(caught.exception))

    @staticmethod
    def system_plan(packages):
        return {'packages': packages, 'tools': {'npm': {}, 'oh_my_zsh': 'a' * 40}}

    def test_unreadable_history_refuses_before_package_mutation(self):
        with tempfile.TemporaryDirectory() as folder:
            pending = pathlib.Path(folder) / 'pending.json'
            pending.write_text('{}')
            state = pathlib.Path(folder) / 'state.json'
            state.write_text(json.dumps({'phase': 'accepted', 'updated_at': 'previous-run'}))
            with patch.object(update, 'PENDING', pending), patch.object(update, 'STATE', state), \
                    patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()), \
                    patch.object(update, 'run') as run:
                with self.assertRaises(ValueError):
                    update.apply(pathlib.Path(folder), 'dev', self.system_plan([]), {update.SYSTEM})
                run.assert_not_called()
            # PES #102 review F4: the refusal is recorded as a preflight failure, never left as the last run's.
            recorded = json.loads(state.read_text())
            self.assertEqual((recorded['phase'], recorded['failed_phase']), ('failed', 'preflight'))

    def test_dev_requires_drained_before_stopping_orca_or_pacman(self):
        import om_orca_update
        import contextlib
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(update, 'PENDING', pathlib.Path(folder) / 'pending'), \
                 patch.object(update, 'STATE', pathlib.Path(folder) / 'state'), \
                 patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()), \
                 patch('om_network.query', return_value={'healthy': True}), \
                 patch.object(update, 'capture', return_value=(0, 'active')), \
                 installed(), patch.object(om_orca_update, 'owner_admin'), \
                 patch.object(update, 'confirm', side_effect=ValueError('not drained')) as confirm, \
                 patch.object(update, 'run') as run:
                with self.assertRaisesRegex(ValueError, 'not drained'):
                    update.apply(pathlib.Path(folder), 'dev',
                                 {'packages': ['git'], 'tools': {'npm': {}, 'oh_my_zsh': 'a'*40,
                                                                  'orca': 'v1.0.0'}})
                self.assertEqual(confirm.call_args.args[1], 'DRAINED')
                run.assert_not_called()

    def test_package_approval_precedes_orca_stop(self):
        import om_orca_update
        import contextlib
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(update, 'PENDING', pathlib.Path(folder) / 'pending'), \
                 patch.object(update, 'STATE', pathlib.Path(folder) / 'state'), \
                 patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()), \
                 patch('om_network.query', return_value={'healthy': True}), \
                 patch.object(update, 'capture', return_value=(0, 'active')), \
                 installed(), patch.object(om_orca_update, 'owner_admin'), \
                 patch('om_orca_window.remember_run_drained'), \
                 patch.object(update, 'confirm', side_effect=[None, ValueError('packages declined')]) as confirm, \
                 patch.object(update, 'run') as run:
                with self.assertRaisesRegex(ValueError, 'packages declined'):
                    update.apply(pathlib.Path(folder), 'dev',
                                 {'packages': ['git'], 'tools': {'npm': {}, 'oh_my_zsh': 'a'*40,
                                                                  'orca': 'v1.0.0'}})
                self.assertEqual([call.args[1] for call in confirm.call_args_list], ['DRAINED', 'PACKAGES'])
                run.assert_not_called()

    def test_dev_activates_staged_policy_before_orca_latest_update(self):
        import om_orca
        import om_orca_update
        import contextlib
        with tempfile.TemporaryDirectory() as folder:
            events = []
            resolved = {'packages': ['git'], 'tools': {'npm': {}, 'oh_my_zsh': 'a'*40, 'orca': 'v1.0.0'}}
            with patch.object(update, 'PENDING', pathlib.Path(folder) / 'pending'), \
                 patch.object(update, 'STATE', pathlib.Path(folder) / 'state'), \
                 patch('om_network.query', return_value={'healthy': True}), \
                 patch.object(update, 'capture', return_value=(0, 'active')), \
                 installed(), \
                 patch.object(update, 'confirm'), \
                 patch.object(update, 'authorize'), \
                 patch.object(update, 'run'), \
                 patch.object(update, '_install_user_tools'), \
                 patch.object(update, '_verified_versions', return_value={}), \
                 patch.object(update, '_record_versions'), \
                 patch.object(om_orca_update, 'stopped'), patch.object(om_orca_update, 'owner_admin'), \
                 patch.object(om_orca, 'pending', return_value=None), \
                 patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()), \
                 patch.object(om_orca, 'management', return_value=contextlib.nullcontext()), \
                 patch.object(om_orca, 'activate_now', side_effect=lambda _, **_window: events.append('activate')), \
                 patch('om_orca_window.run_drained', return_value=None), patch('om_orca_window.remember_run_drained'), \
                 patch.object(om_orca_update, 'apply', side_effect=lambda *_command: (events.append('orca-update') or {'version': 'v1.0.0'})):
                update.apply(pathlib.Path(folder), 'dev', resolved)
            self.assertEqual(events, ['activate', 'orca-update'])

    def test_arch_failure_records_phase_without_success_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            with patch.object(update, 'PENDING', root / 'pending'), \
                 patch.object(update, 'STATE', root / 'state'), \
                 patch.object(update, 'LOCK', root / 'lock'), \
                 patch('om_network.query', return_value={'healthy': True}), \
                 patch.object(update, 'confirm'), \
                 installed(), patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()), \
                 patch.object(update, 'run', side_effect=RuntimeError('pacman failed')):
                with self.assertRaises(RuntimeError):
                    update.apply(root, 'dev', self.system_plan(['git']), {update.SYSTEM})
            self.assertEqual(json.loads((root / 'state').read_text())['phase'], 'failed')
            self.assertFalse((root / 'lock').exists())




KIT = pathlib.Path(__file__).resolve().parents[1] / 'kit'
PINNED = json.loads((KIT / 'templates/toolchain.json').read_text())




class RequiredServiceBoundaryTests(unittest.TestCase):
    def test_real_apply_reports_deferred_until_release_completes_its_required_units(self):
        for deferred in ((), ('fixture-required.service',)):
            with self.subTest(deferred=deferred), tempfile.TemporaryDirectory() as d, \
                    patch.object(update, 'STATE', pathlib.Path(d) / 'state'), \
                    patch.object(update, 'PENDING', pathlib.Path(d) / 'pending'), \
                    patch.object(update, '_preflight', return_value=False), \
                    patch.object(update, '_apply_system'), patch.object(update, '_verified_versions', return_value=[]), \
                    patch.object(update, '_record_versions'), patch.object(update, 'reboot_pending', return_value=False), \
                    patch.object(om_orca_update, 'management', side_effect=contextlib.nullcontext), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                resolved = {'packages': ['runc'], 'tools': {}, 'blocked': {}}
                with patch.object(update, 'resolved_for', return_value=True):
                    update.apply(KIT, 'dev', resolved, frozenset({update.SYSTEM}), deferred_units=deferred)
                state = json.loads(update.STATE.read_text())
                self.assertEqual(state['phase'], 'deferred' if deferred else 'accepted')
                if deferred:
                    self.assertIn('fixture-required.service', state['detail'])
                    self.assertIn('Machine maintenance pending required service enablement: fixture-required.service.', out.getvalue())
                    self.assertNotIn('Machine maintenance complete', out.getvalue())
                else:
                    self.assertIn('✓ Machine maintenance complete (system). The Git checkout was not changed.', out.getvalue())
                    self.assertIn('Orca kept running.', out.getvalue())

    def test_default_selected_tool_report_is_unchanged_and_deferred_report_is_explicit(self):
        with tempfile.TemporaryDirectory() as d, patch.object(update, 'PENDING', pathlib.Path(d) / 'absent'):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                update._accepted_report(frozenset({update.SYSTEM}), {'only': ['hermes']})
            self.assertEqual(out.getvalue(), '✓ hermes installed and verified.\n')
            with contextlib.redirect_stdout(io.StringIO()) as out:
                update._accepted_report(frozenset({update.SYSTEM}), {'only': ['hermes']}, deferred_units=('fixture-required.service',))
            self.assertIn('pending required service enablement: fixture-required.service', out.getvalue())
            self.assertNotIn('complete', out.getvalue())

    def test_system_keeps_package_tools_hermes_order_without_reentering_global_configuration(self):
        import om_install
        calls = []
        for only in (None, ['hermes']):
            resolved = {'packages': ['runc'], 'only': only}
            calls.clear()
            with self.subTest(only=only), patch.object(update, 'governed_boundary'), \
                    patch.object(update, 'approved_pacman', return_value=['pacman', '-Syu', '--needed', 'runc']), \
                    patch.object(update, 'run', side_effect=lambda argv, **kw: calls.append('packages')), \
                    patch.object(update, '_install_user_tools', side_effect=lambda *a: calls.append('tools')), \
                    patch.object(update, '_apply_hermes', side_effect=lambda *a: calls.append('hermes')), \
                    patch.object(om_install, 'configure_units') as configure:
                update._apply_system(support.ROOT / 'kit', resolved, frozenset({update.SYSTEM}), False, lambda *a: None)
                self.assertEqual(calls, ['packages', 'tools', 'hermes'] if only is None else ['hermes'])
                configure.assert_not_called()


class CandidateCompletionTests(unittest.TestCase):
    """A candidate clears only when an installed release demonstrably carries it.

    2.20.0 cleared the marker when VERSION changed, the checkout was clean and the manifest
    verified, and never compared the pins: the owner stashed the candidate toolchain.json,
    installed 2.20.0, and the pending proposal vanished while the machine still ran the
    versions it proposed. Every case here is judged against the installed release's own
    toolchain.json, supplied by the fixture.
    """

    BASE = {'claude': '2.1.280', 'pnpm': '12.6.0', 'orca': 'v1.4.209',
            'npm_packages': {'vercel': '59.25.4', '@openai/codex': '0.156.1'}, 'note': 'reviewed'}
    PINS = [{'path': ['claude'], 'reviewed': '2.1.280', 'candidate': '2.1.281'},
            {'path': ['npm_packages', 'vercel'], 'reviewed': '59.25.4', 'candidate': '59.26.0'}]

    def setUp(self):
        self.t = tempfile.TemporaryDirectory(); self.addCleanup(self.t.cleanup)
        root = pathlib.Path(self.t.name)
        self.pending, self.lock, self.installed = root / 'pending.json', root / 'lock.json', root / 'installed'
        (self.installed / 'templates').mkdir(parents=True)
        self.lock.write_text(json.dumps({'schema_version': 1, 'versions': {}, 'rebuild_release_pending': True}))
        for target, value in (('PENDING', self.pending), ('LOCK', self.lock)):
            patcher = patch.object(update, target, value); patcher.start(); self.addCleanup(patcher.stop)
        patcher = patch.object(om_kit, 'INSTALLED', self.installed); patcher.start(); self.addCleanup(patcher.stop)

    def record(self, pins=None, **over):
        pins = self.PINS if pins is None else pins
        self.pending.write_text(json.dumps({'schema_version': 2, 'id': update.candidate_id(pins),
                                            'created_at': 't', 'scope': 'system', 'pins': pins, **over}))

    def install(self, **changes):
        doc = json.loads(json.dumps(self.BASE))
        for key, value in changes.items():
            if key == 'vercel':
                doc['npm_packages']['vercel'] = value
            else:
                doc[key] = value
        (self.installed / 'templates/toolchain.json').write_text(json.dumps(doc))

    def cleared(self):
        return update.release_pending(clear=True) is False and not self.pending.exists()

    def test_the_stash_case_a_release_without_the_pins_leaves_the_candidate_pending(self):
        """Candidate recorded, the checkout left untouched, then a newer release installed
        that changes other things but not these pins: it must stay pending."""
        self.record()
        self.install(note='a newer, unrelated release', pnpm='12.7.0')
        self.assertTrue(update.release_pending(clear=True))
        self.assertTrue(self.pending.exists(), 'the candidate survives')
        self.assertTrue(json.loads(self.lock.read_text())['rebuild_release_pending'])
        self.assertEqual(update.describe_candidate(update.candidate_state()),
                         'claude 2.1.280 -> 2.1.281, vercel 59.25.4 -> 59.26.0')

    def test_a_release_that_carries_the_pins_clears_the_candidate(self):
        self.record()
        self.install(claude='2.1.281', vercel='59.26.0')
        self.assertTrue(self.cleared())
        self.assertFalse(json.loads(self.lock.read_text())['rebuild_release_pending'])

    def test_a_release_carrying_only_some_pins_leaves_the_rest_pending(self):
        self.record()
        self.install(claude='2.1.281')
        self.assertTrue(update.release_pending(clear=True))
        self.assertEqual(update.describe_candidate(update.candidate_state()), 'vercel 59.25.4 -> 59.26.0')

    def test_a_pin_review_moved_elsewhere_counts_as_decided(self):
        """Otherwise a release that chose another version would block maintenance for good."""
        self.record()
        self.install(claude='2.1.290', vercel='59.26.0')
        state = update.candidate_state()
        self.assertEqual([p['state'] for p in state['pins']], ['superseded', 'released'])
        self.assertTrue(self.cleared())

    def test_reading_without_clear_changes_nothing(self):
        self.record()
        self.install(claude='2.1.281', vercel='59.26.0')
        self.assertFalse(update.release_pending())
        self.assertTrue(self.pending.exists(), 'status and plan read; only a transaction clears')

    def test_what_cannot_be_proven_stays_pending(self):
        self.install(claude='2.1.281', vercel='59.26.0')
        cases = {'other schema': json.dumps({'schema_version': 1, 'pin_sha256': 'x'}),
                 'garbage': '{not json', 'no pins': json.dumps({'schema_version': 2, 'pins': []})}
        for name, text in cases.items():
            with self.subTest(name):
                self.pending.write_text(text)
                self.assertTrue(update.release_pending(clear=True))
                self.assertTrue(self.pending.exists())
        self.pending.write_text(cases['other schema'])
        self.assertIn('cannot be read', update.candidate_state()['detail'])
        self.record()
        (self.installed / 'templates/toolchain.json').write_text('{broken')
        self.assertTrue(update.release_pending(clear=True), 'unreadable installed pins prove nothing')

    def test_no_candidate_is_nothing_pending(self):
        self.install()
        self.assertIsNone(update.candidate_state())
        self.assertFalse(update.release_pending(clear=True))


class ScopeTests(unittest.TestCase):
    """`--system`, `--orca` and `--all`, mocked end to end below the release.

    Every subprocess boundary is recorded: the argv each run() and capture() would
    have executed, and the phrase each confirmation asked. Nothing is installed.
    """

    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        # The checkout is a real Git repository and the root-owned state lives beside it, not
        # in it, so `git status` can prove maintenance left the checkout exactly as it was.
        self.root = support.git_repo(pathlib.Path(self.t.name) / 'checkout', {
            'kit/templates/toolchain.json': json.dumps(PINNED, indent=2) + '\n', 'VERSION': '2.19.0\n'})
        self.kit = self.root / 'kit'
        self.var = pathlib.Path(self.t.name) / 'var'
        self.var.mkdir()
        # The installed release's pins: what the candidate is measured against.
        self.installed = pathlib.Path(self.t.name) / 'installed'
        (self.installed / 'templates').mkdir(parents=True)
        (self.installed / 'templates/toolchain.json').write_text(json.dumps(PINNED, indent=2) + '\n')
        self.lock = self.var / 'lock.json'
        self.lock.write_text(json.dumps({'schema_version': 1, 'versions': {
            'orca': 'v1.4.100', 'claude': 'old-claude', 'kit': '2.18.0'},
            'arch_packages': {'git': '1.0'}, 'arch_transaction': 'pacman -Syu --needed',
            'rebuild_release_pending': False}))
        self.argv, self.phrases, self.events = [], [], []

    def tearDown(self):
        self.t.cleanup()

    def run_scope(self, scope, *, orca_active=True, pending=None, orca_after='v1.4.100',
                  new_orca='v9.9.9', only=None, only_tools=None, restricted=False, outside=(), hermes=None):
        import om_orca
        import om_toolchain as tc

        def run(argv, **kw):
            self.argv.append(list(argv))

        def capture(argv, **kw):
            self.argv.append(list(argv))
            return (0 if orca_active else 3, 'active' if orca_active else 'inactive')

        def orca_update(*_command):
            self.events.append('orca-update')
            return {'action': 'updated', 'previous': 'v1.4.100', 'version': new_orca}

        from support import tool_observations
        readable = tool_observations({'claude': '9.0.0', 'junie': '999.1', 'agy': PINNED['agy'], 'node': str(PINNED['node_major']),
                                      'oh-my-zsh': 'a' * 40, 'orca': new_orca if update.ORCA in scope else orca_after,
                                      'pnpm': PINNED['pnpm'], 'codex': PINNED['npm_packages']['@openai/codex'],
                                      'vercel': PINNED['npm_packages']['vercel'], 'neonctl': PINNED['npm_packages']['neonctl']})
        resolved = {'packages': ['git'], 'blocked': {},
                    'tools': {'npm': {}, 'oh_my_zsh': 'a' * 40, 'orca': new_orca}}
        if only:
            resolved.update(packages=[], arch_transaction=None, only=only,
                            tools=dict(only_tools) if only_tools is not None else {'npm': {}},
                            # apply_tools reads every other tool before it installs anything.
                            before={name: readable(name)['value'] for name in update.SNAPSHOT_TOOLS if name not in only})
        if hermes is not None:
            resolved['hermes'] = hermes
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(update, 'LOCK', self.lock))
            stack.enter_context(patch.object(update, 'PENDING', self.var / 'pending.json'))
            stack.enter_context(patch.object(update, 'STATE', self.var / 'state.json'))
            stack.enter_context(patch.object(om_kit, 'INSTALLED', self.installed))
            stack.enter_context(patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())))
            stack.enter_context(patch('om_network.query', return_value={'healthy': True}))
            self.run_command = stack.enter_context(patch.object(update, 'run', side_effect=run))
            stack.enter_context(patch.object(update, 'capture', side_effect=capture))
            stack.enter_context(patch.object(update, 'confirm', side_effect=lambda msg, phrase: self.phrases.append(phrase)))
            stack.enter_context(patch.object(update, 'authorize'))
            stack.enter_context(patch.object(update, 'package_versions', return_value={'git': '2.0'}))
            stack.enter_context(patch.object(update, '_install_user_tools', side_effect=getattr(
                self, 'install_tools', None) or (lambda *a: self.events.append('tools'))))
            stack.enter_context(installed())
            stack.enter_context(patch.object(tc, 'observe', side_effect=readable))
            stack.enter_context(patch.object(tc, '_restricted', return_value=restricted))
            # The npm launchers after the install: stated (`outside`), never read from this host.
            stack.enter_context(patch.object(update, 'npm_outside_lock', return_value=set(outside)))
            stack.enter_context(patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()))
            stack.enter_context(patch.object(om_orca_update, 'owner_admin', side_effect=lambda: self.events.append('owner-admin')))
            stack.enter_context(patch.object(om_orca_update, 'stopped'))
            stack.enter_context(patch.object(om_orca_update, 'apply', side_effect=orca_update))
            stack.enter_context(patch.object(om_orca, 'management', return_value=contextlib.nullcontext()))
            stack.enter_context(patch.object(om_orca, 'pending', return_value=pending))
            stack.enter_context(patch.object(om_orca, 'status', return_value={'inspected': False}))
            stack.enter_context(patch.object(om_orca, 'activate_now', side_effect=lambda how, **_window: self.events.append('activate-' + how)))
            # The run's DRAINED becomes Orca windows (their own tests: test_orca_window); here they record nothing.
            stack.enter_context(patch('om_orca_window.run_drained', return_value=None))
            self.remembered = stack.enter_context(patch('om_orca_window.remember_run_drained'))
            out = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            update.apply(self.kit, 'dev', resolved, frozenset(scope))
        self.out = out.getvalue()
        return json.loads(self.lock.read_text()), json.loads((self.var / 'state.json').read_text())

    def pin(self):
        return json.loads((self.kit / 'templates/toolchain.json').read_text())

    def test_only_runs_no_pacman_installs_just_the_named_owner_tool(self):
        installed = []
        def tools(resolved, kit, pinned=False):
            installed.append(resolved.get('only'))
            self.events.append('tools')
        self.install_tools = tools
        self.run_scope({update.SYSTEM}, only=['codex'])
        self.assertFalse([a for a in self.argv if a and a[0] == 'pacman'], 'no Arch transaction: ' + repr(self.argv))
        self.assertEqual(installed, [['codex']])
        self.assertEqual(self.events, ['tools'], 'owner tools updated without a separate view')
        self.assertNotIn('PACKAGES', self.phrases, '`apply --only` is the decision: no prompt (4.1.9)')
        self.assertNotIn('Orca kept running', self.out)
        self.assertIn('installed and verified', self.out)

    def test_an_npm_launcher_still_outside_the_lock_after_the_install_fails_verification(self):
        # SEAL #97 R10, installed acceptance of 4.3.13: a selected run reported success while vercel still ran from
        # outside CE's lock. After an npm install every launcher runs from the lock, named or relocked.
        for outside, shown in (({'codex'}, 'codex still runs'), ({'vercel', 'codex'}, 'codex, vercel still run')):
            with self.subTest(outside=outside), self.assertRaisesRegex(ValueError, shown + " from outside OS's lock"):
                self.run_scope({update.SYSTEM}, only=['codex'], outside=outside)
            state = json.loads((self.var / 'state.json').read_text())
            self.assertEqual((state['phase'], state['failed_phase']), ('failed', 'verify'))
        lock, state = self.run_scope({update.SYSTEM}, only=['codex'])
        self.assertEqual(state['phase'], 'accepted')
        self.run_scope({update.SYSTEM}, only=['claude'], only_tools={'claude': '9.0.0', 'claude_sha256': 'e' * 64},
                       outside={'vercel'})      # no npm tool named: the lock is not installed, so not checked

    def test_selected_failures_name_the_part_that_failed(self):
        # SEAL #97 R10 / PES #102: discovery, install and verification failures stay distinct in the record.
        def broken(*a, **k):
            raise ValueError('npm install failed')
        self.install_tools = broken
        with self.assertRaisesRegex(ValueError, 'npm install failed'):
            self.run_scope({update.SYSTEM}, only=['codex'])
        state = json.loads((self.var / 'state.json').read_text())
        self.assertEqual((state['phase'], state['failed_phase'], state['only']), ('failed', 'install', ['codex']))
        self.install_tools = None
        with patch.object(update, '_verified_versions', side_effect=ValueError('codex did not run')), \
                self.assertRaisesRegex(ValueError, 'did not run'):
            self.run_scope({update.SYSTEM}, only=['codex'])
        state = json.loads((self.var / 'state.json').read_text())
        self.assertEqual((state['phase'], state['failed_phase']), ('failed', 'verify'))

    def test_a_lock_that_cannot_be_resolved_during_the_install_is_a_discovery_failure(self):
        # PES #102 review F4: resolving the npm lock is discovery; it failed before anything was installed.
        def tools(resolved, kit, pinned=False):
            update._install_npm_tools(resolved, kit, resolved['tools'], pinned)

        def unresolvable(*a, **k):
            raise ValueError('npm error E503 while resolving the lock')
        self.install_tools = tools
        with patch.object(update, 'resolve_npm_lock', side_effect=unresolvable), \
                patch.object(update, 'installed_npm_lock', return_value=None), \
                patch.object(update, 'install_npm_locked', side_effect=AssertionError('installed without a lock')), \
                self.assertRaisesRegex(ValueError, 'E503'):
            self.run_scope({update.SYSTEM}, only=['codex'], only_tools={'npm': {'@openai/codex': '0.200.0'}})
        state = json.loads((self.var / 'state.json').read_text())
        self.assertEqual((state['phase'], state['failed_phase']), ('failed', 'discovery'))

    def test_a_no_new_privileges_apply_runs_the_tools_in_the_confined_unit(self):
        # PES #102 review F1 and delta review N1: OM Hermes's typed apply runs with no new privileges. The tools then
        # run in CE's confined owner unit; a selected tool that does not run there fails verification, and a unit
        # that cannot start fails it too. Files never stand in for the run.
        import om_maintenance_inputs as inputs, om_toolchain as tc
        values = {'claude': '9.0.0', 'junie': '999.1', 'agy': PINNED['agy'], 'pnpm': PINNED['pnpm'], 'codex': PINNED['npm_packages']['@openai/codex'],
                  'vercel': PINNED['npm_packages']['vercel'],
                  'neonctl': PINNED['npm_packages']['neonctl']}
        ran = {name: {'state': 'present', 'value': values[name], 'source': 'executable', 'reason': ''} for name in tc.EXECUTED}
        with patch.object(inputs, 'verified_launchers', return_value=ran) as unit:
            lock, state = self.run_scope({update.SYSTEM}, only=['codex'], only_tools={'npm': {}}, restricted=True)
        unit.assert_called_once_with(self.kit, tc.EXECUTED)
        self.assertEqual(state['phase'], 'accepted')
        self.assertNotIn('warnings', state)
        broken = dict(ran, codex={'state': 'unknown', 'value': None, 'source': 'metadata', 'reason': 'codex did not run: exit 77'})
        for answer, message in ((dict(return_value=broken), 'codex did not run'),
                                (dict(side_effect=ValueError('Failed to start transient service unit')), 'Failed to start')):
            with patch.object(inputs, 'verified_launchers', **answer), self.assertRaisesRegex(ValueError, message):
                self.run_scope({update.SYSTEM}, only=['codex'], only_tools={'npm': {}}, restricted=True)
            state = json.loads((self.var / 'state.json').read_text())
            self.assertEqual((state['phase'], state['failed_phase']), ('failed', 'verify'))

    def test_a_refused_preflight_replaces_the_last_accepted_record(self):
        # PES #102 review F4: a DNS refusal left the previous run's "accepted" as the record Hermes reads back.
        self.var.joinpath('state.json').write_text(json.dumps({'phase': 'accepted', 'scope': 'system'}))
        with patch('om_network.query', return_value={'healthy': False}), \
                patch.object(update, 'STATE', self.var / 'state.json'), \
                patch.object(update, 'PENDING', self.var / 'pending.json'), \
                patch.object(update, 'run', side_effect=AssertionError('changed something')), \
                self.assertRaisesRegex(ValueError, 'DNS preflight failed'):
            update._apply_locked(self.kit, 'edge', {'packages': [], 'tools': {}, 'blocked': {}}, frozenset({update.SYSTEM}))
        state = json.loads((self.var / 'state.json').read_text())
        self.assertEqual((state['phase'], state['failed_phase']), ('failed', 'preflight'))

    def test_a_selected_run_never_updates_hermes_whatever_its_inputs_say(self):
        # PES #102 review F2: a Hermes step smuggled into a selected plan must not build or activate Hermes.
        resolved = {'only': ['codex'], 'hermes': {'action': 'update', 'pin': {'tag': 'v2026.10.1'}}}
        with patch('om_hermes_update.system_update', side_effect=AssertionError('updated Hermes')), \
                patch.object(update, 'governed_boundary'):
            update._apply_hermes(resolved, lambda *a: None)
        self.assertNotIn('hermes_result', resolved)

    def test_a_named_hermes_is_built_and_activated_and_its_failure_fails_the_run(self):
        # 4.3.19: named, Hermes is what the run is for; in a full run its failure stays a warning (test_hermes_update).
        plan = {'action': 'update', 'pin': {'tag': 'v0.21.8', 'commit': 'b' * 40}}
        phases = []
        for only in (['hermes'], ['codex', 'hermes']):
            resolved = {'only': only, 'hermes': dict(plan)}
            with self.subTest(only=only), patch('om_hermes_update.system_update', return_value={'action': 'activated'}) as built, \
                    patch.object(update, 'governed_boundary'):
                update._apply_hermes(resolved, phases.append)
            built.assert_called_once_with(plan)
            self.assertEqual(resolved['hermes_result'], {'action': 'activated'})
        self.assertEqual(phases, ['hermes', 'hermes'])
        staged = {'action': 'staged', 'detail': 'Hermes is not running; v0.21.8 is staged'}
        resolved = {'only': ['hermes'], 'hermes': dict(plan)}
        with patch('om_hermes_update.system_update', return_value=staged), patch.object(update, 'governed_boundary'):
            update._apply_hermes(resolved, phases.append)
        self.assertEqual(resolved['hermes_result'], staged, 'staged for restart apply is an outcome, not a failure')
        for answer, words in ((dict(return_value={'action': 'blocked', 'detail': 'a Hermes chat is open'}), 'chat is open'),
                              (dict(side_effect=TimeoutError('build timed out')), 'build timed out')):
            with self.subTest(words), patch('om_hermes_update.system_update', **answer), \
                    patch.object(update, 'governed_boundary'), self.assertRaisesRegex(Exception, words):
                update._apply_hermes({'only': ['hermes'], 'hermes': dict(plan)}, phases.append)
        with patch('om_hermes_update.system_update', side_effect=AssertionError('built a blocked plan')), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, 'Hermes not updated: offline'):
            update._apply_hermes({'only': ['hermes'], 'hermes': {'action': 'blocked', 'detail': 'offline'}}, phases.append)
        full = {'hermes': dict(plan)}
        with patch('om_hermes_update.system_update', side_effect=TimeoutError('build timed out')), \
                patch.object(update, 'governed_boundary'), contextlib.redirect_stdout(io.StringIO()):
            update._apply_hermes(full, phases.append)
        self.assertEqual(full['hermes_result']['action'], 'failed', 'a full run still only warns')

    def test_a_hermes_only_run_prepares_no_developer_tool_and_records_its_hermes_outcome(self):
        # R4319 F1: through the real apply chain, a Hermes-only run asked npm its version and prepared the pnpm
        # folders, so an unrelated npm or pnpm problem stopped Hermes. The real installer runs here; any npm run
        # or pnpm folder it prepares fails the run.
        self.install_tools = update._install_user_tools
        step = {'action': 'update', 'pin': {'tag': 'v0.21.8', 'commit': 'b' * 40}, 'detail': 'v0.21.7 -> v0.21.8'}
        staged = {'action': 'staged', 'identity': 'v0.21.8+' + 'b' * 40,
                  'detail': 'Hermes is not running; v0.21.8 is staged'}
        lock_before = json.loads(self.lock.read_text())

        def run(answer):
            with patch.object(update, '_command', side_effect=AssertionError('ran npm')), \
                    patch.object(update, '_owned_dir', side_effect=AssertionError('prepared a pnpm folder')), \
                    patch('om_hermes_update.system_update', **answer) as built:
                found = self.run_scope({update.SYSTEM}, only=['hermes'], only_tools={'hermes': 'v0.21.8'}, hermes=step)
            built.assert_called_once_with(step)
            return found
        lock, state = run(dict(return_value=staged))
        self.assertEqual((state['phase'], state['only']), ('accepted', ['hermes']))
        self.assertEqual(self.events, [], 'no developer tool install')
        self.assertFalse([a for a in self.argv if 'pacman' in a])
        self.assertIn('hermes installed and verified.', self.out)
        self.assertIn('v0.21.8 is staged', self.out)
        self.assertEqual(lock['versions']['claude'], lock_before['versions']['claude'], 'another tool\'s entry is kept')
        with self.assertRaisesRegex(ValueError, 'Hermes not updated: a Hermes chat is open'):
            run(dict(return_value={'action': 'blocked', 'detail': 'a Hermes chat is open'}))
        state = json.loads((self.var / 'state.json').read_text())
        self.assertEqual((state['phase'], state['failed_phase'], state['only']), ('failed', 'install', ['hermes']))

    def test_a_selected_run_reads_only_the_pins_it_owns(self):
        # R4319 F2: every pin was computed before the selection filtered them, so a proven-absent node (unnamed)
        # failed a Hermes-only run; a full run still requires it.
        import om_hermes_update, om_toolchain
        rows = {'hermes': {'installed': 'v0.21.8+' + 'b' * 40, 'reviewed': 'v0.21.7+' + 'a' * 40},
                'node': {'installed': None}, 'oh-my-zsh': {'installed': None}, 'claude': {'installed': None},
                'junie': {'installed': None}, 'agy': {'installed': None}, 'pnpm': {'installed': None}}
        pin = {'tag': 'v0.21.8', 'commit': 'b' * 40}
        with patch.object(om_hermes_update, 'installed_pin', return_value=pin), \
                patch.object(om_toolchain, 'version_order', return_value=1):
            self.assertEqual(update._verified_pins(rows, {'only': ['hermes'], 'tools': {}}, {update.SYSTEM}),
                             {('hermes',): pin})
            with self.assertRaises(TypeError):
                update._verified_pins(rows, {'tools': {}}, {update.SYSTEM})       # a full run still reads node
        npm = dict(rows, codex={'installed': '0.162.1'})
        self.assertEqual(update._verified_pins(npm, {'only': ['codex'], 'tools': {'npm': {'@openai/codex': '0.162.1',
                                                                                          'vercel': '63.1.2'}}},
                                               {update.SYSTEM}), {('npm_packages', '@openai/codex'): '0.162.1'})

    def test_only_claude_records_just_claude_and_keeps_every_other_entry_and_pin(self):
        # Review of 4.1.5: --only without an npm tool raised KeyError('npm') after installing; and a --only run
        # rebuilt every pin candidate from fresh readings.
        self.run_scope({update.SYSTEM})                                   # a full run leaves a candidate behind
        before = {tuple(p['path']): p for p in self.candidate()['pins']}
        self.assertIn(('claude',), before)
        lock_before = json.loads(self.lock.read_text())
        self.run_scope({update.SYSTEM}, only=['claude'], only_tools={'claude': '9.0.0', 'claude_sha256': 'e' * 64})
        lock = json.loads(self.lock.read_text())
        self.assertEqual(lock['only'], ['claude'])
        self.assertEqual(lock['arch_packages'], lock_before['arch_packages'], 'no Arch transaction ran')
        pins = {tuple(p['path']): p for p in self.candidate()['pins']}
        self.assertEqual(pins[('claude_sha256',)]['candidate'], 'e' * 64)
        for path, pin in before.items():
            if path not in (('claude',), ('claude_sha256',)):
                self.assertEqual(pins.get(path), pin, 'kept from the earlier candidate: ' + repr(path))

    def test_system_never_drains_or_touches_the_orca_service(self):
        lock, state = self.run_scope({update.SYSTEM})
        self.assertEqual(self.phrases, ['PACKAGES'], 'PACKAGES only: no DRAINED for the system part')
        self.assertFalse([a for a in self.argv if 'systemctl' in a],
                         'the system part never looks at, stops or starts Orca: ' + repr(self.argv))
        self.assertIn(['pacman', '-Syu', '--needed', 'git'], self.argv)
        self.assertEqual(self.events, ['tools'], 'owner tools updated without restarting Orca')
        self.assertNotIn('orca-update', self.events); self.assertNotIn('owner-admin', self.events)
        self.assertIn('Orca kept running', self.out)
        self.assertIn(update.RESTART_ORCA, self.out)

    def test_system_records_its_scope_and_keeps_the_orca_lock_entry_and_pin(self):
        lock, state = self.run_scope({update.SYSTEM}, orca_after='v1.4.200')
        self.assertEqual((state['phase'], state['scope']), ('accepted', 'system'))
        self.assertEqual(lock['scope'], 'system')
        self.assertEqual(lock['versions']['orca'], 'v1.4.100', 'the system part has nothing new to say about Orca')
        self.assertEqual(lock['versions']['claude'], '9.0.0')
        self.assertEqual(lock['arch_packages'], {'git': '2.0'})
        self.assertTrue(lock['rebuild_release_pending'])
        pins = {tuple(p['path']): p for p in self.candidate()['pins']}
        self.assertEqual(pins[('claude',)], {'path': ['claude'], 'reviewed': PINNED['claude'], 'candidate': '9.0.0'})
        self.assertNotIn(('orca',), pins, 'the system part proposes nothing about Orca')
        self.assert_checkout_untouched()

    def test_successful_scoped_maintenance_refreshes_only_its_observations(self):
        self.run_scope({update.ORCA})
        original = self.candidate()
        self.assertEqual([p['path'] for p in original['pins']], [['orca']])
        self.run_scope({update.SYSTEM})
        combined = self.candidate()
        pins = {tuple(p['path']): p for p in combined['pins']}
        self.assertEqual(pins[('orca',)], original['pins'][0])
        self.assertIn(('claude',), pins)
        self.run_scope({update.ORCA}, new_orca='v10.0.0')
        refreshed = {tuple(p['path']): p for p in self.candidate()['pins']}
        self.assertEqual(refreshed[('orca',)]['candidate'], 'v10.0.0')
        self.assertEqual(refreshed[('claude',)], pins[('claude',)])

    def test_an_unanswered_reading_never_overwrites_the_lock(self):
        # 2.24.0: a probe that could not answer used to write null over a recorded version.
        self.lock.write_text(json.dumps({'schema_version': 1, 'versions': {'codex': '1.2.3', 'claude': '2.0.0'}}))
        rows = {'kit': {'installed': '2.16.2', 'verdict': 'drifted'},
                'codex': {'installed': None, 'verdict': 'unknown'},
                'claude': {'installed': None, 'verdict': 'missing'},
                'vercel': {'installed': None, 'verdict': 'unknown'},
                'pnpm': {'installed': '12.6.0', 'verdict': 'current'}}
        with patch.object(update, 'LOCK', self.lock), patch.object(update, 'PENDING', self.var / 'pending.json'), \
             patch.object(update, 'refreshable_candidate', return_value=None), \
             patch.object(update, '_verified_pins', return_value={}), \
             patch.object(update, 'package_versions', return_value={}), \
             patch('om_kit.INSTALLED', self.var / 'nothing-installed'):
            update._record_versions(pathlib.Path(__file__).resolve().parents[1] / 'kit', rows, {}, {update.SYSTEM})
        versions = json.loads(self.lock.read_text())['versions']
        self.assertEqual(versions['codex'], '1.2.3', 'the recorded fact stays')
        self.assertNotIn('vercel', versions, 'nothing unanswered is recorded as null')
        self.assertIsNone(versions['claude'], 'proven absence is recorded')
        self.assertEqual(versions['pnpm'], '12.6.0')

    def test_failed_maintenance_retains_previous_observations(self):
        self.run_scope({update.ORCA})
        before = (self.var / 'pending.json').read_text()
        with patch.object(update, '_verified_versions', side_effect=ValueError('readback failed')):
            with self.assertRaisesRegex(ValueError, 'readback failed'):
                self.run_scope({update.SYSTEM})
        self.assertEqual((self.var / 'pending.json').read_text(), before)

    def test_matching_refreshed_scope_removes_its_observations(self):
        self.run_scope({update.ORCA})
        self.run_scope({update.ORCA}, new_orca=PINNED['orca'])
        self.assertFalse((self.var / 'pending.json').exists())
        self.assertFalse(json.loads(self.lock.read_text())['rebuild_release_pending'])

    def test_maintenance_never_writes_the_git_checkout(self):
        """The live failure: --system rewrote the tracked toolchain.json in the canonical
        checkout, so the next release update was refused as a dirty checkout. Every part now
        leaves the checkout byte for byte as it was, and the candidate lives under VAR."""
        for scope in ({update.SYSTEM}, {update.ORCA}, update.ALL):
            with self.subTest(sorted(scope)):
                (self.var / 'pending.json').unlink(missing_ok=True)
                self.run_scope(scope)
                self.assert_checkout_untouched()
                record = self.candidate()
                self.assertEqual(record['schema_version'], 2)
                self.assertEqual(record['installed_release'], INSTALLED_OK['version'])
                self.assertEqual(record['scope'], update.scope_name(scope))
                self.assertEqual(record['id'], update.candidate_id(record['pins']))
                self.assertEqual(oct((self.var / 'pending.json').stat().st_mode & 0o777), '0o644',
                                 'readable by update pins, which runs as the owner')

    def test_the_candidate_holds_only_pins_that_differ_and_reproduces_the_proposal(self):
        self.run_scope(update.ALL)
        record = self.candidate()
        # The fixture reads claude 9.0.0, Oh My Zsh a*40 and Orca v9.9.9; pnpm
        # cannot be read at all, and an unreadable version is never proposed.
        self.assertEqual(sorted(tuple(p['path']) for p in record['pins']),
                         [('claude',), ('oh_my_zsh', 'commit'), ('orca',)])
        proposed = update.with_pins(PINNED, record['pins'])
        self.assertEqual((proposed['claude'], proposed['oh_my_zsh']['commit'],
                          proposed['orca']), ('9.0.0', 'a' * 40, 'v9.9.9'))
        self.assertEqual(proposed['pnpm'], PINNED['pnpm'])
        self.assertEqual(proposed['oh_my_zsh']['repo'], PINNED['oh_my_zsh']['repo'])
        changed = ('claude', 'orca', 'oh_my_zsh')
        self.assertEqual({k: v for k, v in proposed.items() if k not in changed},
                         {k: v for k, v in PINNED.items() if k not in changed},
                         'nothing outside the candidate pins changes')

    def candidate(self):
        return json.loads((self.var / 'pending.json').read_text())

    def assert_checkout_untouched(self):
        self.assertEqual(support.git(self.root, 'status', '--porcelain').stdout, '')
        self.assertEqual(json.loads((self.kit / 'templates/toolchain.json').read_text()), PINNED)

    def test_dev_runs_full_transaction(self):
        lock, state = self.run_scope({update.SYSTEM})
        self.run_command.assert_called_once_with(['pacman', '-Syu', '--needed', 'git'], timeout=None)
        self.assertEqual(self.phrases, ['PACKAGES'])
        self.assertEqual(lock['arch_packages']['git'], '2.0')
        self.assertEqual(state['phase'], 'accepted')

    def test_system_asks_packages_even_when_orca_is_not_running(self):
        """Before, PACKAGES was asked only inside `if running:`, so a dev machine with Orca
        stopped ran pacman -Syu without the question."""
        self.run_scope({update.SYSTEM}, orca_active=False)
        self.assertEqual(self.phrases, ['PACKAGES'])

    def test_orca_runs_no_pacman_and_records_its_pin(self):
        lock, state = self.run_scope({update.ORCA})
        self.assertEqual(self.phrases, ['DRAINED'])
        self.assertFalse([a for a in self.argv if a and a[0] == 'pacman'])
        self.assertEqual(self.events, ['owner-admin', 'orca-update'])
        self.assertEqual((state['phase'], state['scope']), ('accepted', 'orca'))
        self.assertEqual(lock['versions']['orca'], 'v9.9.9', 'an Orca-only update now updates the lock')
        self.assertEqual(lock['versions']['claude'], 'old-claude', 'and leaves the tools\' entries alone')
        self.assertEqual(lock['arch_packages'], {'git': '1.0'}, 'no Arch transaction was run or claimed')
        self.assertEqual([p['path'] for p in self.candidate()['pins']], [['orca']],
                         'the Orca part proposes its own pin and no other')
        self.assertEqual(self.candidate()['pins'][0]['candidate'], 'v9.9.9')
        self.assert_checkout_untouched()

    def test_orca_activates_staged_policy_under_the_same_single_drained(self):
        self.run_scope({update.ORCA}, pending={'generation': 'g2'})
        self.assertEqual(self.phrases, ['DRAINED'], 'one DRAINED covers activation and the update')
        self.assertEqual(self.events, ['owner-admin', 'activate-restart', 'orca-update'])
        self.remembered.assert_called_once_with('host update apply')   # its Orca windows carry that decision

    def test_orca_retires_proved_stale_marker_under_existing_lock_and_skips_activation_restart(self):
        """Composed host update --orca classifies/retires proved-stale under its held management lock
        and skips the separate activation restart, keeping pending/unknown behavior and one updater."""
        import om_core, om_orca, om_orca_window, syslog
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name) / 'stale-orca'
        home, drop = root / 'home', root / 'dropins'
        home.mkdir(parents=True); drop.mkdir(parents=True)
        unit, pending_file, lock_file = root / 'orca-serve.service', root / 'orca-pending.json', str(root / 'orca.lock')
        unit.write_text(om_orca._unit_template())
        gen, inv = 'c14bb8916127d723', 'inv-stale-1'
        good_st = {'inspected': True, 'errors': [], 'service': {'ActiveState': 'active', 'InvocationID': inv},
                   'context': {'no_new_privileges': 0}, 'namespace_init': None, 'namespace_problem': None}
        good_pol = {'state': 'CURRENT', 'disk': gen, 'expected': gen, 'active': True,
                    'running': {'generation': gen, 'active': True, 'invocation_id': inv}}
        real_lstat = pathlib.Path.lstat
        root_owned = lambda st: os.stat_result([st[0], st[1], st[2], st[3], 0, 0, *st[6:]])

        last = {}

        def run_composed(marker_text, pol, *, dropins=''):
            pending_file.write_text(marker_text)
            phases, events = [], []
            resolved = {'packages': ['git'], 'blocked': {}, 'tools': {'npm': {}, 'oh_my_zsh': 'a' * 40, 'orca': 'v9.9.9'}}
            with patch.object(om_orca, 'PENDING', pending_file), patch.object(om_orca, 'UNIT', unit), \
                 patch.object(om_orca, 'DROP', drop), patch.object(om_orca_update, 'HOME', home), \
                 patch.object(om_orca_update, 'LOCK', lock_file), \
                 patch.object(om_orca_update, 'lock', wraps=om_orca_update.lock) as lock_spy, \
                 patch.object(om_core, 'config', return_value={'repos': ['demo'], 'writable_profiles': ['.cache']}), \
                 patch.object(om_orca_update, 'capture', return_value=(0, dropins)), \
                 patch.object(pathlib.Path, 'lstat', autospec=True,
                              side_effect=lambda p: root_owned(real_lstat(p)) if (p == unit or p.parent == drop) else real_lstat(p)), \
                 patch.object(om_orca, 'status', return_value=good_st), \
                 patch.object(om_orca, 'policy_state', return_value=pol), \
                 patch.object(om_orca, 'activate_now', side_effect=lambda how, **_w: events.append('activate-' + how)), \
                 patch.object(om_orca_update, 'apply', side_effect=lambda cmd: (events.append(('orca-update', cmd)) or {'version': 'v9.9.9'})), \
                 patch('om_hold.assert_no_hold'), \
                 patch('om_orca_window.run_drained', return_value=None), \
                 patch.object(syslog, 'openlog'), patch.object(syslog, 'syslog') as log:
                last.clear()
                last.update(phases=phases, events=events, lock_spy=lock_spy, log=log)
                with om_orca_update.management():
                    update._apply_orca(self.kit, resolved, True, phases.append)
                return phases, events, lock_spy, log

        # Proved-stale: retired under the existing management lock, skips activation restart, runs one updater.
        phases, events, lock_spy, log = run_composed(
            json.dumps({'schema_version': 1, 'staged_at': '2026-11-28T08:59:11', 'generation': gen}), good_pol)
        self.assertFalse(pending_file.exists())
        self.assertNotIn('activating-policy', phases)
        self.assertEqual(phases, ['orca-latest'])
        self.assertEqual(events, [('orca-update', 'host update apply')])
        lock_spy.assert_called_once_with(lock_file)
        log.assert_called_once(); self.assertIn(gen, log.call_args.args[1])

        # True pending: keeps separate activation restart before the one updater, without stale retirement.
        phases, events, lock_spy, log = run_composed(
            json.dumps({'generation': gen}), dict(good_pol, state='PENDING_ACTIVATION'))
        self.assertTrue(pending_file.exists(), 'retire_stale_pending must not unlink genuine pending')
        self.assertEqual(phases, ['activating-policy', 'orca-latest'])
        self.assertEqual(events, ['activate-restart', ('orca-update', 'host update apply')])
        lock_spy.assert_called_once_with(lock_file)
        log.assert_not_called()

        # Loaded override drop-in raises before activation, restart, updater, retirement, or journal.
        override_marker = json.dumps({'generation': gen})
        with self.assertRaisesRegex(ValueError, 'Unexpected or unreadable Orca service drop-ins'):
            run_composed(override_marker, good_pol, dropins='/etc/systemd/system/orca-serve.service.d/99-override.conf')
        self.assertTrue(pending_file.exists(), 'loaded override must retain marker without stale unlink')
        self.assertEqual(pending_file.read_text(), override_marker)
        self.assertEqual(last['phases'], [])
        self.assertEqual(last['events'], [])
        last['lock_spy'].assert_called_once_with(lock_file)
        last['log'].assert_not_called()

        # Unknown/malformed marker: still refuses with Unknown before activation or updater.
        with self.assertRaises(om_orca_window.Unknown):
            run_composed('{"generation":', good_pol)
        self.assertTrue(pending_file.exists())
        self.assertEqual(last['phases'], [])
        self.assertEqual(last['events'], [])
        last['log'].assert_not_called()

    def test_all_keeps_todays_order(self):
        lock, state = self.run_scope(update.ALL, pending={'generation': 'g2'})
        self.assertEqual(self.phrases, ['DRAINED', 'PACKAGES'])
        stop = self.argv.index(['systemctl', 'stop', 'orca-serve.service'])
        self.assertLess(stop, self.argv.index(['pacman', '-Syu', '--needed', 'git']))
        self.assertEqual(self.events, ['owner-admin', 'tools', 'activate-start', 'orca-update'],
                         'starting Orca loads the staged policy; no second restart')
        self.assertEqual(state['scope'], 'all')
        self.assertEqual((lock['versions']['orca'], lock['versions']['claude']), ('v9.9.9', '9.0.0'))

    def test_a_failed_orca_part_records_the_failure_with_its_scope(self):
        with self.assertRaises(ValueError):
            with patch.object(update, '_apply_orca', side_effect=ValueError('update failed')):
                self.run_scope({update.ORCA})
        state = json.loads((self.var / 'state.json').read_text())
        self.assertEqual((state['phase'], state['scope']), ('failed', 'orca'))
        self.assertEqual(json.loads(self.lock.read_text())['versions']['orca'], 'v1.4.100',
                         'a failed run writes no lock')

    def test_a_blocked_orca_part_stops_all_before_pacman_and_names_the_way_out(self):
        resolved = {'packages': ['git'], 'blocked': {'orca': 'Orca latest update blocked: x'},
                    'tools': {'npm': {}, 'oh_my_zsh': 'a' * 40}}
        with tempfile.TemporaryDirectory() as d, patch.object(update, 'STATE', pathlib.Path(d) / 'state.json'), \
                patch.object(update, 'run') as run, patch.object(update, 'confirm') as confirm, \
                patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()):
            with self.assertRaises(ValueError) as e:
                update.apply(self.kit, 'dev', resolved, update.ALL)
            state = json.loads((pathlib.Path(d) / 'state.json').read_text())
        self.assertIn('--system', str(e.exception)); self.assertIn('nothing was changed', str(e.exception))
        run.assert_not_called(); confirm.assert_not_called()
        self.assertEqual((state['phase'], state['failed_phase']), ('failed', 'discovery'),
                         'SEAL #97 R10: a discovery failure is not an install failure')

    def test_edge_has_no_orca_part(self):
        with self.assertRaisesRegex(ValueError, 'No maintenance part'):
            update.apply(self.kit, 'edge', {'packages': []}, frozenset({update.ORCA}))


def identities(values):
    """An update.tool_identities stand-in: each named tool's files show `values[tool]`; None is proven absent and
    'unreadable' cannot be read."""
    def read(names):
        out = {}
        for name in names:
            value = values.get(name)
            out[name] = ({'state': 'unknown', 'value': None, 'reason': 'not readable here'} if value == 'unreadable' else
                         {'state': 'missing', 'value': None, 'reason': name + ' is absent'} if value is None else
                         {'state': 'present', 'value': value, 'reason': ''})
        return out
    return read


@contextlib.contextmanager
def complete_npm_tree():
    """The machine these plan tests model: CE's npm tree complete, every launcher inside it. Stated, never read
    from this host, which hosted CI does not have (the tree and launcher checks have their own fixtures)."""
    with patch.object(update, 'npm_tree_problem', return_value=None), \
            patch.object(update, 'npm_outside_lock', return_value=set()):
        yield


class ScopePlanTests(unittest.TestCase):
    """Each part is looked up on its own, so one that cannot be resolved fails only itself."""

    def plan(self, scope, orca, strict=False):
        import om_orca_update as ou
        with patch.object(update, 'latest_npm', return_value={'pnpm': '1.0.0'}), \
             patch.object(update, 'latest_omz', return_value='b' * 40), \
             patch.object(update, 'claude_latest', return_value={'version': '2.2.0', 'sha256': 'c' * 64}), \
             patch.object(update, 'junie_published', return_value={'version': '3500.1', 'sha256': 'd' * 64}), \
             patch.object(update, 'agy_published', return_value={'version': '1.6.0', 'url': update.AGY_URL_PREFIX + '1.6.0-1/linux-x64/cli_linux_x64.tar.gz', 'sha512': 'e' * 128}), \
             patch.object(update, 'hermes_plan', return_value={'action': 'skip', 'detail': 'mocked'}), \
             patch.object(ou, 'plan', side_effect=orca) as orca_plan:
            return update.plan(KIT, 'dev', strict=strict, scope=scope), orca_plan

    def test_a_system_plan_resolves_exact_identities_with_their_digests(self):
        result, _ = self.plan({update.SYSTEM}, AssertionError('asked orca'))
        self.assertEqual({k: result['tools'][k] for k in ('claude', 'claude_sha256', 'agy', 'agy_sha512')},
                         {'claude': '2.2.0', 'claude_sha256': 'c' * 64, 'agy': '1.6.0', 'agy_sha512': 'e' * 128})
        self.assertNotIn('junie', result['tools'])
        self.assertNotIn('junie_sha256', result['tools'])

    def test_a_system_plan_never_asks_orca(self):
        result, orca = self.plan({update.SYSTEM}, AssertionError('asked Orca'))
        orca.assert_not_called()
        self.assertNotIn('orca', result['tools']); self.assertEqual(result['blocked'], {})
        self.assertEqual(result['arch_transaction'], 'pacman -Syu --needed')
        self.assertTrue(update.resolved_for(result, {update.SYSTEM}))

    def test_an_orca_plan_runs_no_package_lookup(self):
        with patch.object(update, 'latest_npm', side_effect=AssertionError('asked npm')):
            import om_orca_update as ou
            with patch.object(ou, 'plan', return_value={'action': 'update', 'latest': {'version': 'v2.0.0'}}):
                result = update.plan(KIT, 'dev', strict=True, scope={update.ORCA})
        self.assertEqual(result['tools'], {'orca': 'v2.0.0'})
        self.assertEqual((result['packages'], result['arch_transaction']), ([], None))

    def test_a_blocked_orca_fails_only_the_orca_part(self):
        blocked = lambda allow_pending=False: {'action': 'blocked', 'detail': 'no healthy runtime'}
        result, _ = self.plan(update.ALL, blocked)
        self.assertEqual(result['tools']['npm'], {'pnpm': '1.0.0'})
        self.assertIn('no healthy runtime', result['blocked']['orca'])
        self.assertNotIn('system', result['blocked'])
        self.assertFalse(update.resolved_for(result, update.ALL))
        with self.assertRaisesRegex(ValueError, 'no healthy runtime'):
            self.plan(update.ALL, blocked, strict=True)

    def test_staged_policy_does_not_fail_the_plan_for_a_run_that_activates_it(self):
        """--all and --orca activate staged policy before the Orca updater runs, so the
        lookup must not refuse on it; the updater proper still does."""
        def orca(allow_pending=False):
            if not allow_pending:
                return {'action': 'blocked', 'detail': 'Activate or resolve pending OS policy before updating Orca.'}
            return {'action': 'update', 'latest': {'version': 'v2.0.0'}}
        for scope in (update.ALL, {update.ORCA}):
            with self.subTest(sorted(scope)):
                result, _ = self.plan(scope, orca, strict=True)
                self.assertEqual(result['tools']['orca'], 'v2.0.0')

    def test_only_plans_just_the_named_tools_with_no_arch_transaction(self):
        # 2026-10-06 live: "only update codex" had no CE path, so Hermes ran npm by hand and Orca kept the old codex.
        installed = {'pnpm': '12.9.1', '@openai/codex': '0.160.0', 'vercel': '62.2.0',
                     'neonctl': '8.0.6'}
        running = dict(installed, vercel='62.2.0')
        asked = []

        def latest_npm(packages):
            asked.append(list(packages))
            return {'@openai/codex': '0.160.1'}
        with patch.object(update, 'latest_npm', side_effect=latest_npm), \
                patch.object(update, 'running_npm', return_value=running), \
                patch.object(update, 'installed_npm', return_value=installed), \
                complete_npm_tree(), \
                patch.object(update, 'claude_latest', side_effect=AssertionError('asked claude')), \
                patch.object(update, 'junie_published', side_effect=AssertionError('asked junie')), \
                patch.object(update, 'latest_omz', side_effect=AssertionError('asked oh-my-zsh')), \
                patch.object(update, 'hermes_plan', side_effect=AssertionError('asked hermes')):
            result = update.plan(KIT, 'dev', strict=True, scope={update.SYSTEM}, only={'codex'})
        self.assertEqual((result['arch_transaction'], result['packages'], result['only']), (None, [], ['codex']))
        self.assertEqual(result['tools'], {'npm': dict(installed, **{'@openai/codex': '0.160.1'})},
                         'codex at its latest; vercel stays as installed although newer exists')
        self.assertEqual(asked, [['@openai/codex']], 'only the named tool is looked up')
        self.assertNotIn('hermes', result)
        self.assertTrue(update.resolved_for(result, {update.SYSTEM}))
        with self.assertRaises(ValueError):
            update.plan(KIT, 'dev', scope=update.ALL, only={'codex'})          # never with the Orca part
        with self.assertRaises(ValueError):
            update.plan(KIT, 'edge', scope={update.SYSTEM}, only={'codex'})

    def test_only_hermes_plans_just_hermes_and_blocks_on_a_hermes_it_cannot_plan(self):
        # 4.3.19 (owner, 2026-10-12: "add a --only to hermes"): only the Hermes lookup, no Arch transaction, no tool.
        pin = {'tag': 'v0.21.8', 'commit': 'b' * 40, 'version': '0.21.8'}
        asked = []
        def planned(answer):
            return patch.object(update, 'hermes_plan', side_effect=lambda toolchain: (asked.append(toolchain['hermes']['tag']), answer)[1])
        others = [patch.object(update, name, side_effect=AssertionError('asked ' + name))
                  for name in ('claude_latest', 'junie_published', 'latest_npm', 'running_npm', 'latest_omz')]
        with contextlib.ExitStack() as stack:
            for other in others:
                stack.enter_context(other)
            with planned({'action': 'update', 'pin': pin, 'detail': 'v0.21.7 -> v0.21.8'}):
                result = update.plan(KIT, 'dev', strict=True, scope={update.SYSTEM}, only={'hermes'})
            self.assertEqual((result['arch_transaction'], result['packages'], result['only']), (None, [], ['hermes']))
            self.assertEqual(result['tools'], {'hermes': 'v0.21.8'})
            self.assertEqual(result['hermes']['pin'], pin)
            self.assertTrue(update.resolved_for(result, {update.SYSTEM}))
            with planned({'action': 'current', 'pin': pin, 'detail': 'installed release is the latest stable'}):
                result = update.plan(KIT, 'dev', strict=True, scope={update.SYSTEM}, only={'hermes'})
            self.assertEqual(result['tools'], {})
            self.assertTrue(update.resolved_for(result, {update.SYSTEM}), 'nothing to install is still a complete plan')
            for answer in ({'action': 'blocked', 'detail': 'latest-release discovery failed: offline'},
                           {'action': 'skip', 'detail': 'Hermes is not installed'}):
                with self.subTest(answer['action']), planned(answer):
                    with self.assertRaisesRegex(ValueError, 'Hermes: ' + answer['detail'][:20]):
                        update.plan(KIT, 'dev', strict=True, scope={update.SYSTEM}, only={'hermes'})
                    result = update.plan(KIT, 'dev', strict=False, scope={update.SYSTEM}, only={'hermes'})
                    self.assertIn('Hermes: ' + answer['detail'], result['blocked'][update.SYSTEM])
                    self.assertFalse(update.resolved_for(result, {update.SYSTEM}))
                    self.assertFalse(update.resolved_for(dict(result, blocked={}), {update.SYSTEM}),
                                     'a named Hermes with nothing to update to never applies')
        self.assertEqual(len(asked), 6)
        self.assertEqual(update.only_pin_paths({'hermes'}), {('hermes',)})
        self.assertEqual(update.only_pin_paths({'codex'}), {('npm_packages', '@openai/codex')}, 'hermes owns no other pin')

    def test_unselected_tools_stay_at_the_version_they_run_and_the_plan_says_so(self):
        # SEAL #97 R10 / PES #102 (08:54 rejected plan): vercel 63.1.2 runs from an install outside CE's lock while
        # CE's tree says 63.1.0; updating pnpm alone must keep vercel at 63.1.2, never move it back.
        tree = {'pnpm': '12.10.1', '@openai/codex': '0.162.1', 'vercel': '63.1.0',
                'neonctl': '8.3.4'}
        running = dict(tree, vercel='63.1.2')
        asked = []

        def latest_npm(packages):
            asked.append(list(packages))
            return {'pnpm': '12.11.2'}
        with patch.object(update, 'latest_npm', side_effect=latest_npm), \
                patch.object(update, 'running_npm', return_value=running), \
                patch.object(update, 'installed_npm', return_value=tree), complete_npm_tree():
            result = update.plan(KIT, 'dev', strict=True, scope={update.SYSTEM}, only={'pnpm'})
            with patch.object(update, '_installed_tools', return_value={'pnpm': '12.10.1'}):
                text = update.render_only_plan(KIT, 'dev', {'pnpm'})
        self.assertEqual(result['tools']['npm'], dict(running, pnpm='12.11.2'))
        self.assertEqual(result['relocked'], {'vercel': '63.1.2'})
        self.assertEqual(asked, [['pnpm'], ['pnpm']], 'only the named tool is looked up')
        self.assertIn('pnpm 12.10.1 -> 12.11.2', text)
        self.assertIn('vercel 63.1.2 kept', text)

    def test_an_unreadable_running_version_refuses_rather_than_guessing(self):
        import om_toolchain as tc
        seen = {name: {'state': 'present', 'value': '1.0.0', 'source': 'metadata', 'reason': ''}
                for name in update.NPM_NAMES}
        seen['vercel'] = {'state': 'unknown', 'value': None, 'source': 'metadata', 'reason': 'package.json not readable'}
        with patch.object(tc, 'observe', side_effect=lambda name: seen[name]):
            with self.assertRaisesRegex(ValueError, 'running vercel version cannot be read'):
                update.running_npm()
            seen['vercel'] = dict(seen['pnpm'])
            self.assertEqual(update.running_npm()['vercel'], '1.0.0')

    def test_a_failing_lookup_for_an_unselected_tool_cannot_block_a_selected_one(self):
        argvs = []

        def command(argv, timeout=30):
            argvs.append(argv)
            if 'vercel' in argv:
                raise ValueError('Cannot resolve latest version with npm: E503')
            return '"12.11.2"'
        with patch.object(update, '_command', side_effect=command):
            self.assertEqual(update.latest_npm(['pnpm']), {'pnpm': '12.11.2'})
            self.assertEqual(update.latest_omz.__name__, 'latest_omz')
        self.assertEqual(argvs, [['/usr/bin/npm', 'view', 'pnpm', 'dist-tags.latest', '--json', '--fetch-timeout=30000']],
                         'one lookup, by its fixed executable')
        with patch.object(update, '_command', return_value='a' * 40 + '\tHEAD') as git:
            update.latest_omz('https://example.invalid/omz.git')
        self.assertEqual(git.call_args.args[0][0], '/usr/bin/git')

    def test_verification_names_an_unselected_tool_that_moved_and_reports_one_that_does_not_run(self):
        import om_kit, om_toolchain as tc
        npm = {'pnpm': '12.11.2', '@openai/codex': '0.162.1', 'vercel': '63.1.2',
               'neonctl': '8.3.4'}
        rows = {name: {'tool': name, 'installed': npm[package], 'source': 'executable'}
                for name, package in update.NPM_NAMES.items()}
        rows.update({n: {'tool': n, 'installed': '1', 'source': 'executable'} for n in ('claude', 'junie', 'agy', 'node', 'oh-my-zsh')})
        before = {n: r['installed'] for n, r in rows.items() if n != 'pnpm'}
        resolved = {'only': ['pnpm'], 'tools': {'npm': dict(npm)}, 'before': before}

        def verify(changed):
            with patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '4.3.11', 'detail': None}), \
                    patch.object(tc, 'compare', return_value=list(changed.values())), \
                    patch.object(tc, '_restricted', return_value=False), \
                    patch.object(update, 'tool_identities', side_effect=identities({n: r['installed'] for n, r in changed.items()})), \
                    patch.object(update, 'npm_outside_lock', return_value=set()), \
                    patch.object(tc, '_kit_version', return_value='4.3.11'):
                return update._verified_versions(KIT, resolved, frozenset({update.SYSTEM}))
        moved = {k: dict(v) for k, v in rows.items()}
        moved['vercel']['installed'] = '63.1.0'
        with self.assertRaisesRegex(ValueError, 'vercel was not selected but changed from 63.1.2 to 63.1.0'):
            verify(moved)
        broken = {k: dict(v) for k, v in rows.items()}
        broken['vercel']['source'] = 'metadata'
        verify(broken)
        self.assertEqual(len(resolved['unrelated']), 1)
        self.assertIn('vercel', resolved['unrelated'][0])
        broken['pnpm']['source'] = 'metadata'
        with self.assertRaisesRegex(ValueError, 'pnpm did not run'):
            verify(broken)

    def verify_rows(self, resolved, files, ran, restricted, unit=None, after=None, outside=()):
        """_verified_versions over compare as it behaves: executing yields `ran`, reading files yields `files`, and
        the confined unit's answer (`unit`) replaces those tools' rows; `after` is what the files identify now."""
        import om_kit, om_maintenance_inputs as inputs, om_toolchain as tc
        asked = []

        def compare(kit, installed_kit=None, reviewed_kit=None, execute=False, observed=None):
            asked.append((execute, observed is not None))
            rows = {name: dict(row) for name, row in (ran if execute else files).items()}
            for tool, o in (observed or {}).items():
                rows[tool].update(installed=o['value'], source=o['source'], reason=o['reason'])
            return list(rows.values())

        def confined_unit(kit, tools):
            asked.append(('unit', tuple(tools)))
            if isinstance(unit, Exception):
                raise unit
            return {tool: dict(unit[tool]) for tool in tools}
        with patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '4.3.12', 'detail': None}), \
                patch.object(tc, 'compare', side_effect=compare), patch.object(tc, '_restricted', return_value=restricted), \
                patch.object(inputs, 'verified_launchers', side_effect=confined_unit), \
                patch.object(update, 'tool_identities', side_effect=identities(
                    after or {name: row['installed'] for name, row in files.items()})), \
                patch.object(update, 'npm_outside_lock', return_value=set(outside)), \
                patch.object(tc, '_kit_version', return_value='4.3.12'):
            update._verified_versions(KIT, resolved, frozenset({update.SYSTEM}))
        return asked

    def tool_rows(self, npm, source, **versions):
        rows = {name: {'tool': name, 'installed': npm[package], 'source': source, 'reason': ''}
                for name, package in update.NPM_NAMES.items()}
        for name in ('claude', 'junie', 'agy', 'node', 'oh-my-zsh'):
            rows[name] = {'tool': name, 'installed': versions.get(name, '1'), 'source': source, 'reason': ''}
        return rows

    def test_without_new_privileges_the_tools_run_in_the_confined_unit_and_files_never_count_as_a_run(self):
        # PES #102 review F1 and delta review N1: under OM Hermes's typed apply (NoNewPrivileges) this process runs no
        # owner launcher. 6a05726 then accepted matching files instead, so a pnpm launcher that exits 77 passed.
        # The same executing observations now run in CE's confined owner unit, and only its answer counts.
        import om_toolchain as tc
        npm = {'pnpm': '12.11.2', '@openai/codex': '0.162.1', 'vercel': '63.1.2',
               'neonctl': '8.3.4'}
        files = self.tool_rows(npm, 'metadata')
        ran = {name: {'state': 'present', 'value': files[name]['installed'], 'source': 'executable', 'reason': ''}
               for name in tc.EXECUTED}
        before = {name: row['installed'] for name, row in files.items() if name != 'pnpm'}
        resolved = {'only': ['pnpm'], 'tools': {'npm': dict(npm)}, 'before': dict(before)}
        asked = self.verify_rows(resolved, files, files, restricted=True, unit=ran)
        self.assertEqual(asked, [('unit', tc.EXECUTED), (False, True)], 'the unit ran; nothing executed in-process')
        self.assertEqual(resolved['unrelated'], [])
        broken = dict(ran, pnpm={'state': 'unknown', 'value': None, 'source': 'metadata',
                                 'reason': 'pnpm did not run: exit 77'})
        with self.assertRaisesRegex(ValueError, 'pnpm did not report selected version 12.11.2'):
            self.verify_rows(dict(resolved), files, files, restricted=True, unit=broken)
        with self.assertRaisesRegex(ValueError, 'could not be run after the install: Failed to start'):
            self.verify_rows(dict(resolved), files, files, restricted=True,
                             unit=ValueError('Failed to start transient service unit'))
        # A tool nobody named that does not run in the unit is reported, not passed off as working.
        quiet = dict(ran, claude={'state': 'unknown', 'value': None, 'source': 'metadata', 'reason': 'claude did not run'})
        resolved = {'only': ['pnpm'], 'tools': {'npm': dict(npm)}, 'before': dict(before)}
        self.verify_rows(resolved, files, files, restricted=True, unit=quiet)
        self.assertTrue(any(p.startswith('claude: ') for p in resolved['unrelated']))
        # Where owner code may run, it runs here, as before, and the unit is not used.
        resolved = {'only': ['pnpm'], 'tools': {'npm': dict(npm)}, 'before': dict(before)}
        with self.assertRaisesRegex(ValueError, 'pnpm did not run'):
            self.verify_rows(resolved, files, files, restricted=False)
        self.assertEqual(self.verify_rows(resolved, files, self.tool_rows(npm, 'executable'), restricted=False), [(True, False)])

    def test_every_tool_nobody_named_is_held_to_its_identity_before_the_run(self):
        # PES #102 review F6 and delta review F6: claude, junie, node and Oh My Zsh had no before-snapshot; then an
        # unreadable before-identity was skipped, and a tool gone or unreadable after the run was accepted.
        npm = {'pnpm': '12.11.2', '@openai/codex': '0.162.1', 'vercel': '63.1.2',
               'neonctl': '8.3.4'}
        before = {'claude': '2.1.300', 'junie': '1.0.5', 'agy': '1.5.14', 'node': '24', 'oh-my-zsh': 'a' * 40,
                  **{name: npm[package] for name, package in update.NPM_NAMES.items() if name != 'pnpm'}}
        rows = self.tool_rows(npm, 'executable', **{k: v for k, v in before.items() if k in ('claude', 'junie', 'agy', 'node', 'oh-my-zsh')})
        for name, now in (('claude', '2.1.301'), ('junie', '1.0.6'), ('node', '25'), ('oh-my-zsh', 'b' * 40),
                          ('oh-my-zsh', None), ('claude', 'unreadable'), ('vercel', None)):
            after = dict(before, **{name: now})
            resolved = {'only': ['pnpm'], 'tools': {'npm': dict(npm)}, 'before': dict(before)}
            with self.subTest(name=name, now=now), self.assertRaisesRegex(ValueError, name + ' was not selected but changed from '):
                self.verify_rows(resolved, rows, rows, restricted=False, after=after)
        # A tool proven absent before the run must still be absent; one that appears is a change too.
        absent = dict(before, junie=None)
        resolved = {'only': ['pnpm'], 'tools': {'npm': dict(npm)}, 'before': dict(absent)}
        self.verify_rows(resolved, rows, rows, restricted=False, after=absent)
        with self.assertRaisesRegex(ValueError, 'junie was not selected but changed from absent to 1.0.5'):
            self.verify_rows(dict(resolved), rows, rows, restricted=False, after=before)
        resolved = {'only': ['pnpm'], 'tools': {'npm': dict(npm)}, 'before': dict(before)}
        self.verify_rows(resolved, rows, rows, restricted=False, after=before)       # the selected pnpm moved, as asked
        # A tool nobody named that is unchanged but does not run is reported as not working, not as a change.
        rows['claude'] = dict(rows['claude'], installed=None, source='metadata', reason='did not run: exit 127')
        resolved = {'only': ['pnpm'], 'tools': {'npm': dict(npm)}, 'before': dict(before)}
        self.verify_rows(resolved, rows, rows, restricted=False, after=before)
        self.assertTrue(any(p.startswith('claude: ') for p in resolved['unrelated']))
        # And with no before-snapshot at all, nothing can show they are unchanged.
        with self.assertRaisesRegex(ValueError, 'were not read before the run'):
            self.verify_rows({'only': ['pnpm'], 'tools': {'npm': dict(npm)}}, rows, rows, restricted=False, after=before)

    def test_a_tool_that_cannot_be_read_before_the_run_refuses_it_before_any_change(self):
        # PES #102 delta review F6: an unreadable before-identity was recorded as None and never compared.
        import om_toolchain as tc
        found = {'claude': tc.unknown('the claude launcher points at /tmp/x'), 'junie': tc.missing('junie is absent'),
                 'agy': tc.seen('1.5.14', 'metadata'),
                 'node': tc.seen('24', 'executable'), 'oh-my-zsh': tc.seen('a' * 40, 'metadata'),
                 **{name: tc.seen('1.0.0', 'metadata') for name in update.NPM_NAMES}}
        with patch.object(tc, 'observe', side_effect=lambda tool, execute=False: found[tool]):
            with self.assertRaisesRegex(ValueError, r'claude \(the claude launcher points at /tmp/x\) cannot be read before '
                                                    r'the run.*nothing was changed\. Name claude in --only too'):
                update.tool_snapshot({'pnpm'})
            snapshot = update.tool_snapshot({'pnpm', 'claude'})
        self.assertEqual(snapshot['junie'], None, 'proven absent is an identity')
        self.assertNotIn('pnpm', snapshot)
        self.assertEqual(set(snapshot), set(update.SNAPSHOT_TOOLS) - {'pnpm', 'claude'})

    def test_a_same_version_launcher_outside_the_lock_is_disclosed_before_it_moves(self):
        # PES #102 review F5: vercel 63.1.2 from a global install, and 63.1.2 in CE's tree too, moved into CE's lock
        # with no word in the plan: versions alone cannot see it, the launcher's target can.
        import om_toolchain as tc
        npm = {'pnpm': '12.10.1', '@openai/codex': '0.162.1', 'vercel': '63.1.2',
               'neonctl': '8.3.4'}
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            tree, other = root / 'ce-tools/tree-1', root / 'lib/node_modules'
            (root / 'ce-tools').mkdir()
            (root / 'ce-tools/current').symlink_to(tree)
            tree.mkdir()
            (tree / 'package.json').write_text(update.npm_manifest(npm))
            (tree / 'package-lock.json').write_text(json.dumps({'lockfileVersion': 3, 'packages': {
                '': {'dependencies': npm}, **{'node_modules/' + p: {'version': v} for p, v in npm.items()}}}))
            (tree / '.ce-complete').write_text('tree-1\n')
            (root / 'bin').mkdir()
            launchers = {}
            for name, package in update.NPM_NAMES.items():
                base = other if name == 'vercel' else tree / 'node_modules'
                target = base / package / 'bin.js'
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('')
                (root / 'bin' / name).symlink_to(target)
                launchers[name] = root / 'bin' / name
            with patch.object(update, 'NPM_TREES', root / 'ce-tools'), patch.dict(tc.LAUNCHERS, launchers), \
                    patch.object(update, 'latest_npm', return_value={'pnpm': '12.11.2'}), \
                    patch.object(update, 'running_npm', return_value=dict(npm)), \
                    patch.object(update, 'installed_npm', return_value=dict(npm)):
                result = update.plan(KIT, 'dev', strict=True, scope={update.SYSTEM}, only={'pnpm'})
                self.assertEqual(result['relocked'], {'vercel': '63.1.2'})
                self.assertIn('vercel 63.1.2 kept', '\n'.join(update.relocked_lines(result)))
                (root / 'bin/vercel').unlink()
                (root / 'bin/vercel').symlink_to(tree / 'node_modules/vercel/bin.js')
                (tree / 'node_modules/vercel').mkdir(parents=True)
                (tree / 'node_modules/vercel/bin.js').write_text('')
                result = update.plan(KIT, 'dev', strict=True, scope={update.SYSTEM}, only={'pnpm'})
                self.assertEqual(result['relocked'], {}, 'nothing moves, so nothing is announced')

    def test_naming_the_tool_that_runs_outside_the_lock_moves_it_even_at_its_newest(self):
        # SEAL #97 R10, installed acceptance of 4.3.13: `--only vercel`, the remedy `update pins` names, found vercel
        # 63.1.2 already the newest and changed nothing, so vercel kept running from a global install and the pins
        # refusal stayed. A named tool's launcher outside the lock is a move of its own, shown on its line.
        import om_toolchain as tc
        npm = {'pnpm': '12.10.1', '@openai/codex': '0.162.1', 'vercel': '63.1.2',
               'neonctl': '8.3.4'}
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            tree, other = root / 'ce-tools/tree-1', root / 'lib/node_modules'
            (root / 'ce-tools').mkdir()
            (root / 'ce-tools/current').symlink_to(tree)
            tree.mkdir()
            (tree / 'package.json').write_text(update.npm_manifest(npm))
            (tree / 'package-lock.json').write_text(json.dumps({'lockfileVersion': 3, 'packages': {
                '': {'dependencies': npm}, **{'node_modules/' + p: {'version': v} for p, v in npm.items()}}}))
            (tree / '.ce-complete').write_text('tree-1\n')
            (root / 'bin').mkdir()
            launchers = {}
            for name, package in update.NPM_NAMES.items():
                base = other if name == 'vercel' else tree / 'node_modules'
                target = base / package / 'bin.js'
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('')
                (root / 'bin' / name).symlink_to(target)
                launchers[name] = root / 'bin' / name

            def planned(newest):
                with patch.object(update, 'latest_npm', return_value={'vercel': newest}):
                    return update.plan(KIT, 'dev', strict=True, scope={update.SYSTEM}, only={'vercel'})
            with patch.object(update, 'NPM_TREES', root / 'ce-tools'), patch.dict(tc.LAUNCHERS, launchers), \
                    patch.object(update, 'running_npm', return_value=dict(npm)), \
                    patch.object(update, 'installed_npm', return_value=dict(npm)), \
                    patch.object(update, '_installed_tools', return_value={'vercel': '63.1.2'}):
                result = planned('63.1.2')
                self.assertEqual((result['relinked'], result['relocked']), (['vercel'], {}))
                self.assertEqual(update.only_lines(KIT, result), [
                    "vercel 63.1.2 (already the newest; it runs from outside OS's lock and moves into it at that same version)"])
                self.assertEqual(planned('63.2.0')['relinked'], [], 'a new version moves it anyway')
                with patch.object(update, 'latest_npm', return_value={'pnpm': '12.11.2'}):
                    result = update.plan(KIT, 'dev', strict=True, scope={update.SYSTEM}, only={'pnpm'})
                self.assertEqual((result.get('relinked'), result['relocked']), ([], {'vercel': '63.1.2'}),
                                 'a tool nobody named is a relock, as before')
                (root / 'bin/vercel').unlink()
                (root / 'bin/vercel').symlink_to(tree / 'node_modules/vercel/bin.js')
                (tree / 'node_modules/vercel').mkdir(parents=True)
                (tree / 'node_modules/vercel/bin.js').write_text('')
                result = planned('63.1.2')
                self.assertEqual(result['relinked'], [], 'inside the lock at its newest: nothing to do')
                self.assertEqual(update.only_lines(KIT, result), ['vercel 63.1.2 (already the newest)'])

    def test_a_discovery_failure_is_recorded_as_discovery(self):
        import om_orca_update
        with tempfile.TemporaryDirectory() as d, patch.object(update, 'STATE', pathlib.Path(d) / 'state.json'), \
                patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()), \
                patch.object(om_orca_update, 'lifecycle_guard'), \
                patch.object(update, 'plan', side_effect=ValueError('Cannot resolve latest version with npm: E503')):
            with self.assertRaisesRegex(ValueError, 'E503'):
                update.apply_tools(KIT, 'dev', {'pnpm'})
            state = json.loads((pathlib.Path(d) / 'state.json').read_text())
        self.assertEqual((state['phase'], state['failed_phase'], state['only']), ('failed', 'discovery', ['pnpm']))

    def test_only_names_known_tools(self):
        self.assertEqual(update.only_tools('codex, claude'), {'codex', 'claude'})
        self.assertEqual(update.only_tools('hermes'), {'hermes'})               # 4.3.19: OM Hermes alone
        for bad in ('', 'codex,orca', 'pod', 'om-hermes', '../x'):
            with self.subTest(bad), self.assertRaises(ValueError):
                update.only_tools(bad)

    def test_scope_names(self):
        self.assertEqual(update.scope_name(update.ALL), 'all')
        self.assertEqual(update.scope_name({update.SYSTEM}), 'system')
        self.assertEqual(update.scope_name({update.ORCA}), 'orca')
        self.assertIsNone(update.scope_name(frozenset()))


class LeanOnlyTests(unittest.TestCase):
    """4.1.9: `apply --only vercel` went through the release and asked PACKAGES; now it does the tool."""

    def setUp(self):
        # Every run records itself from its first step: never this machine's own record or tools.
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = pathlib.Path(folder.name) / 'state.json'
        for patcher in (patch.object(update, 'STATE', self.state),
                        patch.object(update, 'tool_snapshot', return_value={'claude': '2.1.300'})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def resolved(self):
        return {'only': ['vercel'], 'tools': {'npm': {'vercel': '62.7.0'}}, 'packages': [], 'blocked': {}}

    def test_only_takes_the_orca_lock_and_checks_guard_before_planning(self):
        import om_orca_update
        calls = []
        with patch.object(update, 'plan', side_effect=lambda *a, **k: (calls.append('plan'), self.resolved())[1]), \
                patch.object(update, '_installed_tools', return_value={'vercel': '62.5.0'}), \
                patch.object(om_orca_update, 'lifecycle_guard', side_effect=lambda: calls.append('guard')), \
                patch.object(om_orca_update, 'management', side_effect=lambda: (calls.append('lock'), contextlib.nullcontext())[1]), \
                patch.object(update, '_apply_locked', side_effect=lambda kit, role, resolved, scope, started: calls.append(
                    (resolved['only'], sorted(scope), started))), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(update.apply_tools(KIT, 'dev', {'vercel'}), 0)
        self.assertEqual(calls, ['lock', 'guard', 'plan', (['vercel'], ['system'], True)], 'planned under the lock, after the guard')
        self.assertIn('Updating vercel 62.5.0 -> 62.7.0. Nothing else changes.', out.getvalue())

    def test_a_tool_already_the_newest_changes_nothing_and_still_records_the_run(self):
        import om_orca, om_orca_update
        with tempfile.TemporaryDirectory() as d, patch.object(update, 'STATE', pathlib.Path(d) / 'state.json'), \
                patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()), \
                patch.object(om_orca_update, 'lifecycle_guard'), \
                patch.object(update, 'plan', return_value=self.resolved()), \
                patch.object(update, '_installed_tools', return_value={'vercel': '62.7.0'}), \
                patch.object(update, '_apply_locked', side_effect=AssertionError('installed anyway')), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            update.apply_tools(KIT, 'dev', {'vercel'})
            state = json.loads((pathlib.Path(d) / 'state.json').read_text())
        self.assertEqual((state['phase'], state['scope']), ('accepted', 'system'), 'Hermes reads this record back')
        self.assertTrue(state['unchanged'], 'the record says nothing changed, so the typed result cannot say "updated"')
        self.assertIn('Already the newest: vercel 62.7.0', out.getvalue())
        with self.assertRaises(ValueError):
            update.apply_tools(KIT, 'edge', {'vercel'})

    def test_only_agy_repairs_reviewed_hash_drift_without_discovering_upstream(self):
        import om_orca_update
        pin = json.loads((KIT / 'templates/toolchain.json').read_text())
        version = pin['agy']
        with tempfile.TemporaryDirectory() as d, contextlib.ExitStack() as stack:
            home = pathlib.Path(d)
            binary = home / '.local/share/agy/versions' / version / 'agy'
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b'rewritten')
            stack.enter_context(patch.object(update, 'HOME', home))
            stack.enter_context(patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())))
            stack.enter_context(patch('om_toolchain.observe', return_value={'state': 'present', 'value': version}))
            stack.enter_context(patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()))
            stack.enter_context(patch.object(om_orca_update, 'lifecycle_guard'))
            stack.enter_context(patch.object(update, '_installed_tools', return_value={'agy': version}))
            upstream = stack.enter_context(patch.object(update, 'agy_published'))
            apply = stack.enter_context(patch.object(update, '_apply_locked'))
            self.assertIn('does not match its reviewed SHA-256', update.pinned_agy_problem(pin))
            self.assertEqual(update.apply_tools(KIT, 'dev', {'agy'}), 0)
            self.assertEqual(apply.call_args.args[2]['tools'],
                             {key: pin[key] for key in ('agy', 'agy_url', 'agy_sha512', 'agy_sha256')})
            upstream.assert_not_called()

    def test_only_agy_migrates_a_legacy_launcher_at_the_published_version(self):
        import om_orca_update
        version = '1.5.24'
        published = {'version': version, 'url': update.AGY_URL_PREFIX + '1.5.24-123/linux-x64/cli_linux_x64.tar.gz',
                     'sha512': 'a' * 128}
        with tempfile.TemporaryDirectory() as d, contextlib.ExitStack() as stack:
            home = pathlib.Path(d)
            binary = home / '.local/share/agy/versions' / version / 'agy'
            binary.parent.mkdir(parents=True)
            binary.touch()
            launcher = home / '.local/bin/agy'
            launcher.parent.mkdir()
            launcher.symlink_to(binary)
            stack.enter_context(patch.object(update, 'HOME', home))
            stack.enter_context(patch('om_toolchain.HOME', home))
            stack.enter_context(patch('om_toolchain.LAUNCHERS', {'agy': launcher}))
            stack.enter_context(patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()))
            stack.enter_context(patch.object(om_orca_update, 'lifecycle_guard'))
            stack.enter_context(patch.object(update, '_installed_tools', return_value={'agy': version}))
            stack.enter_context(patch.object(update, 'agy_published', return_value=published))
            apply = stack.enter_context(patch.object(update, '_apply_locked'))
            self.assertEqual(update.apply_tools(KIT, 'dev', {'agy'}), 0)
            self.assertEqual(apply.call_args.args[2]['tools'],
                             {'agy': version, 'agy_url': published['url'], 'agy_sha512': published['sha512']})

    def test_only_hermes_compares_releases_as_the_toolchain_reads_them(self):
        # 4.3.19: the Hermes row is tag+commit; the plan's pin is compared the same way, so "current" is a no-op.
        import om_orca, om_orca_update
        current = {'tag': 'v0.21.7', 'commit': 'a' * 40}
        newer = {'tag': 'v0.21.8', 'commit': 'b' * 40}
        installed = {'hermes': 'v0.21.7+' + 'a' * 40}
        for pin, action, words in ((newer, 'update', 'Updating hermes v0.21.7+' + 'a' * 40 + ' -> v0.21.8+' + 'b' * 40),
                                   (current, 'current', 'Already the newest: hermes v0.21.7+' + 'a' * 40)):
            installs = []
            resolved = {'only': ['hermes'], 'tools': {'hermes': pin['tag']} if action == 'update' else {},
                        'hermes': {'action': action, 'pin': pin}, 'packages': [], 'blocked': {}}
            with self.subTest(action), tempfile.TemporaryDirectory() as d, \
                    patch.object(update, 'STATE', pathlib.Path(d) / 'state.json'), \
                    patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()), \
                    patch.object(om_orca_update, 'lifecycle_guard'), \
                    patch.object(update, 'plan', return_value=resolved), \
                    patch.object(update, '_installed_tools', return_value=installed), \
                    patch.object(update, '_apply_locked', side_effect=lambda kit, role, resolved, scope, started: installs.append(
                        (resolved['only'], sorted(scope)))), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(update.apply_tools(KIT, 'dev', {'hermes'}), 0)
            self.assertIn(words, out.getvalue())
            self.assertEqual(installs, [(['hermes'], ['system'])] if action == 'update' else [])

    def test_a_named_tool_at_its_newest_outside_the_lock_is_installed_not_skipped(self):
        # SEAL #97 R10, installed acceptance of 4.3.13: the plan's relink was never consulted, so the run took the
        # "already the newest" exit and vercel stayed outside CE's lock. The old early exit
        # reads it, and a regression that fails there must not read this host.
        import om_orca, om_orca_update
        installs = []
        with tempfile.TemporaryDirectory() as d, patch.object(update, 'STATE', pathlib.Path(d) / 'state.json'), \
                patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()), \
                patch.object(om_orca_update, 'lifecycle_guard'), \
                patch.object(update, 'plan', return_value=dict(self.resolved(), relinked=['vercel'])), \
                patch.object(update, '_installed_tools', return_value={'vercel': '62.7.0'}), \
                patch.object(update, 'tool_snapshot', return_value={}), \
                patch.object(update, '_apply_locked', side_effect=lambda kit, role, resolved, scope, started: installs.append(
                    resolved['relinked'])), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(update.apply_tools(KIT, 'dev', {'vercel'}), 0)
            state = json.loads((pathlib.Path(d) / 'state.json').read_text())
        self.assertEqual(installs, [['vercel']])
        self.assertEqual(state['phase'], 'started', 'the install records its own outcome')
        self.assertIn("vercel runs from outside OS's lock and moves into it at that same version", out.getvalue())

    def test_an_already_current_tool_run_does_not_touch_retired_runtime_artifacts(self):
        import om_orca_update
        with tempfile.TemporaryDirectory() as d, patch.object(update,'STATE',pathlib.Path(d)/'state.json'), \
                patch.object(om_orca_update,'management',return_value=contextlib.nullcontext()), \
                patch.object(om_orca_update,'lifecycle_guard'), \
                patch.object(update,'plan',return_value=self.resolved()), \
                patch.object(update,'_installed_tools',return_value={'vercel':'62.7.0'}), \
                contextlib.redirect_stdout(io.StringIO()):
            old=pathlib.Path(d)/'orca-bin';old.mkdir();marker=old/'codex';marker.write_text('old session tool')
            self.assertEqual(update.apply_tools(KIT,'dev',{'vercel'}),0)
            self.assertEqual(marker.read_text(),'old session tool')
            self.assertTrue(json.loads((pathlib.Path(d)/'state.json').read_text())['unchanged'])

    def test_every_other_tool_is_read_before_the_selected_install(self):
        # PES #102 review F6: verification can only hold the other tools to what was read before anything moved.
        import om_orca_update
        seen = {}
        with patch.object(update, 'plan', return_value=self.resolved()), \
                patch.object(update, '_installed_tools', return_value={'vercel': '62.5.0'}), \
                patch.object(update, 'tool_snapshot', return_value={'claude': '2.1.300', 'pnpm': '12.10.1'}) as snapshot, \
                patch.object(om_orca_update, 'lifecycle_guard'), \
                patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()), \
                patch.object(update, '_apply_locked', side_effect=lambda kit, role, resolved, scope, started: seen.update(resolved)), \
                contextlib.redirect_stdout(io.StringIO()):
            update.apply_tools(KIT, 'dev', {'vercel'})
        self.assertEqual(seen['before'], {'claude': '2.1.300', 'pnpm': '12.10.1'})
        snapshot.assert_called_once_with({'vercel'})

    def test_every_exit_after_the_lock_records_this_run_not_the_last_one(self):
        # PES #102 delta review F4: a lifecycle refusal, an unreadable installed identity and an unreadable tool before
        # the run left the previous run's record (a vercel verify failure) as the outcome Hermes read back.
        import om_orca_update
        refusals = {'lifecycle': ('lifecycle_guard', 'preflight'), 'discovery': ('plan', 'discovery'),
                    'installed identity': ('only_changes', 'preflight'), 'snapshot': ('tool_snapshot', 'preflight')}
        for name, (where, part) in refusals.items():
            self.state.write_text(json.dumps({'phase': 'failed', 'failed_phase': 'verify', 'scope': 'system',
                                              'only': ['vercel'], 'updated_at': 'previous-run'}))
            written = []
            real = update.record_phase

            def record(*a, **k):
                written.append(a[1])
                return real(*a, **k)
            with self.subTest(name), contextlib.ExitStack() as stack:
                for p in (patch.object(om_orca_update if where == 'lifecycle_guard' else update, where,
                                       side_effect=ValueError(name + ' refused')),
                          patch.object(update, 'record_phase', side_effect=record),
                          patch.dict(os.environ, {update.ATTEMPT_ENV: 'a' * 32, 'OM_ADMIN_OPERATION': 'op-0123456789ab'}),
                          patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()),
                          patch.object(update, '_apply_locked', side_effect=AssertionError('installed anyway')),
                          contextlib.redirect_stdout(io.StringIO())):
                    stack.enter_context(p)
                if where != 'lifecycle_guard':
                    stack.enter_context(patch.object(om_orca_update, 'lifecycle_guard'))
                if where != 'plan':
                    stack.enter_context(patch.object(update, 'plan', return_value=self.resolved()))
                if where != 'only_changes':
                    stack.enter_context(patch.object(update, '_installed_tools', return_value={'vercel': '62.5.0'}))
                with self.assertRaisesRegex(ValueError, name + ' refused'):
                    update.apply_tools(KIT, 'dev', {'pnpm'})
            state = json.loads(self.state.read_text())
            self.assertEqual(written, ['started', 'failed'], 'recorded before anything could refuse')
            self.assertEqual((state['phase'], state['failed_phase'], state['only']), ('failed', part, ['pnpm']))
            self.assertEqual((state['attempt'], state['operation']), ('a' * 32, 'op-0123456789ab'))

    def test_the_public_plan_names_every_tool_the_run_moves_in_json_and_text(self):
        # PES #102 delta review F5: `host update plan --only pnpm --json` returned only the named changes, so vercel
        # moving from a global install into CE's lock at the same version was not disclosed there.
        resolved = {'role': 'dev', 'scope': ['system'], 'only': ['pnpm'], 'blocked': {}, 'packages': [],
                    'arch_transaction': None, 'tools': {'npm': {'pnpm': '12.10.1', 'vercel': '63.1.2'}},
                    'relocked': {'vercel': '63.1.2'}}
        for repair in (None, "CE's npm tool tree is incomplete: its installation never completed"):
            plan = dict(resolved, **({'repair': repair} if repair else {}))
            outputs = {}
            for words in (['plan', '--only', 'pnpm', '--json'], ['plan', '--only', 'pnpm']):
                buf = io.StringIO()
                with self.subTest(repair=repair, words=words), patch('omctl.cli.detect_role', return_value='dev'), \
                        patch.object(update, 'plan', return_value=plan), \
                        patch.object(update, 'only_changes', return_value=[('pnpm', '12.9.0', '12.10.1')]), \
                        contextlib.redirect_stdout(buf):
                    self.assertEqual(om_kit.update_main(words, here=om_kit.INSTALLED), 0)
                outputs[words[-1]] = buf.getvalue()
            data = json.loads(outputs['--json'])
            self.assertEqual((data['relocked'], data['repair']), ({'vercel': '63.1.2'}, repair))
            self.assertEqual(data['relinked'], [], 'present, and empty when no named tool moves into the lock')
            self.assertEqual(data['changes'], [{'tool': 'pnpm', 'installed': '12.9.0', 'newest': '12.10.1'}])
            self.assertIn('vercel 63.1.2 kept', outputs['pnpm'])
            if repair:
                self.assertIn('rebuilt from a fresh lock', outputs['pnpm'])

    def test_an_incomplete_npm_tree_is_rebuilt_by_the_selected_run(self):
        # Repair even when all versions match and every launcher points into the tree.
        import om_orca_update, om_toolchain as tc
        npm = {'pnpm': '12.10.1', '@openai/codex': '0.162.1', 'vercel': '63.1.2',
               'neonctl': '8.3.4'}
        with tempfile.TemporaryDirectory() as d, contextlib.ExitStack() as stack:
            root = pathlib.Path(d)
            tree = root / 'ce-tools/old'
            tree.mkdir(parents=True)
            (tree.parent / 'current').symlink_to('old')
            (tree / 'package.json').write_text(update.npm_manifest(npm))
            (tree / 'package-lock.json').write_text('{}')
            launchers = {}
            for name, package in update.NPM_NAMES.items():
                target = tree / 'node_modules' / package / 'cli.js'
                target.parent.mkdir(parents=True)
                target.write_text('fixture')
                (root / 'bin').mkdir(exist_ok=True)
                (root / 'bin' / name).symlink_to(target)
                launchers[name] = root / 'bin' / name
            for p in (patch.object(update, 'NPM_TREES', tree.parent), patch.dict(tc.LAUNCHERS, launchers),
                      patch.object(update, 'latest_npm', return_value={'pnpm': npm['pnpm']}),
                      patch.object(update, 'running_npm', return_value=dict(npm)),
                      patch.object(om_orca_update, 'management', return_value=contextlib.nullcontext()),
                      patch.object(om_orca_update, 'lifecycle_guard'),
                      patch.object(update, 'only_changes', return_value=[('pnpm', npm['pnpm'], npm['pnpm'])])):
                stack.enter_context(p)
            self.assertIn('installation never completed', update.npm_tree_problem())
            plan = update.plan(KIT, 'dev', only={'pnpm'}, scope={update.SYSTEM})
            self.assertIn('installation never completed', plan['repair'])
            self.assertEqual(plan['relocked'], {name: npm[package] for name, package in update.NPM_NAMES.items()
                                                if name != 'pnpm'}, 'every tool nobody named moves into the rebuilt tree')
            self.assertIsNone(update.base_npm_lock(plan), 'rebuilt from a fresh lock, not the incomplete one')
            self.assertIn('rebuilt from a fresh lock', '\n'.join(update.relocked_lines(plan)))
            installs = []
            with patch.object(update, 'plan', return_value=plan), \
                    patch.object(update, '_apply_locked', side_effect=lambda *a, **k: installs.append(a[2])), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                update.apply_tools(KIT, 'dev', {'pnpm'})
            self.assertEqual(len(installs), 1, 'not the newest-version no-op')
            self.assertIn('rebuilt from a fresh lock', out.getvalue())
            # What the rebuild leaves: a complete tree for the same versions, which clears the refusal.
            fresh = tree.parent / 'new'
            fresh.mkdir()
            (fresh / 'package.json').write_text(update.npm_manifest(npm))
            (fresh / 'package-lock.json').write_text(json.dumps({'lockfileVersion': 3, 'packages': {
                '': {'dependencies': npm}, **{'node_modules/' + p: {'version': v} for p, v in npm.items()}}}))
            (fresh / '.ce-complete').write_text('new\n')
            (tree.parent / 'current').unlink()
            (tree.parent / 'current').symlink_to('new')
            self.assertIsNone(update.npm_tree_problem())


class RecordToolVersionTests(unittest.TestCase):
    def test_one_entry_changes_and_nothing_is_written_without_a_lock(self):
        with tempfile.TemporaryDirectory() as d:
            lock = pathlib.Path(d) / 'toolchain-lock.json'
            with patch.object(update, 'LOCK', lock):
                self.assertFalse(update.record_tool_version('orca', 'v1.4.221'))
                self.assertFalse(lock.exists(), 'the first maintenance writes the lock whole')
                lock.write_text(json.dumps({'schema_version': 1, 'updated_at': 'then', 'scope': 'system',
                                            'versions': {'orca': 'v1.4.219', 'claude': '2.1.292'}}))
                self.assertTrue(update.record_tool_version('orca', 'v1.4.221'))
                data = json.loads(lock.read_text())
                self.assertEqual(data['versions'], {'orca': 'v1.4.221', 'claude': '2.1.292'})
                self.assertEqual((data['updated_at'], data['scope']), ('then', 'system'), 'only the one entry')
                self.assertFalse(update.record_tool_version('orca', 'v1.4.221'))
                self.assertFalse(update.record_tool_version('orca', None))


class PinnedBootstrapTests(unittest.TestCase):
    """The retired install.sh tools stage, as a Python primitive foundation calls.
    Mocked: no network, no installer, no service."""

    KIT = pathlib.Path(__file__).resolve().parents[1] / 'kit'

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = pathlib.Path(scratch.name)
        claude_scratch = patch.object(update, 'CLAUDE_SCRATCH', self.scratch / 'om-claude')
        claude_scratch.start()
        self.addCleanup(claude_scratch.stop)
        self.claude_payload = b'ce selected binary'
        self.real_download = update._download_claude
        fake_download = patch.object(update, '_download_claude',
                                     side_effect=lambda version, binary, guard: binary.write_bytes(self.claude_payload))
        self.download = fake_download.start()
        self.addCleanup(fake_download.stop)

    def claude_pin(self):
        pin = json.loads((self.KIT / 'templates/toolchain.json').read_text())
        return dict(pin, claude_sha256=update.hashlib.sha256(self.claude_payload).hexdigest())

    def test_pinned_plan_comes_from_toolchain_json_not_upstream(self):
        pin = json.loads((self.KIT / 'templates/toolchain.json').read_text())
        with patch.object(update, 'latest_npm', side_effect=AssertionError('asked upstream')), \
             patch.object(update, 'latest_omz', side_effect=AssertionError('asked upstream')):
            resolved = update.pinned(self.KIT)
        self.assertEqual(resolved['tools']['npm'], pin['npm_packages'])
        self.assertEqual(resolved['tools']['orca'], pin['orca']); self.assertEqual(resolved['tools']['claude'], pin['claude'])
        self.assertIsNone(resolved['arch_transaction'], 'bootstrap tools never imply a package transaction')

    def orca_root(self, base, present):
        (base / 'opt-present' / 'current').mkdir(parents=True)
        (base / 'opt-absent').mkdir()
        return contextlib.nullcontext()

    def install(self, active_rc=3, current_exists=False):
        calls = {}
        with tempfile.TemporaryDirectory() as d, \
             patch.object(update, 'LOCK', pathlib.Path(d) / 'lock.json'), \
             self.orca_root(pathlib.Path(d), current_exists), \
             patch.object(om_orca_update, 'management', lambda: contextlib.nullcontext()), \
             patch.object(om_orca_update, 'lifecycle_guard'), \
             patch.object(update, 'capture', return_value=(active_rc, 'active' if active_rc == 0 else 'inactive')), \
             patch.object(update, '_install_user_tools') as tools, \
             patch.object(update, 'place_pod_from_os') as pod, \
             patch.object(om_orca_update, 'install_pinned_release') as first, \
             patch.object(update, '_verified_versions', return_value={'orca': {'installed': 'v1'}}), \
             patch.object(update, 'package_versions', return_value={}), \
             patch.object(om_orca_update, 'ROOT', pathlib.Path(d) / ('opt-present' if current_exists else 'opt-absent')), \
             patch.object(update, 'latest_npm', side_effect=AssertionError('asked upstream')), \
             contextlib.redirect_stdout(io.StringIO()):
            try:
                update.install_pinned(self.KIT)
            except ValueError as e:
                calls['error'] = e
            calls['tools'] = tools; calls['first'] = first; calls['pod'] = pod
            calls['lock'] = json.loads(update.LOCK.read_text()) if update.LOCK.exists() else None
        return calls

    def test_install_pinned_installs_tools_then_first_orca_and_writes_a_clean_lock(self):
        c = self.install()
        self.assertNotIn('error', c)
        self.assertEqual(c['tools'].call_args.kwargs, {'pinned': True})
        pin = json.loads((self.KIT / 'templates/toolchain.json').read_text())
        c['first'].assert_called_once_with(pin['orca'], pin['orca_sha256'], pin['orca_size'])
        c['pod'].assert_called_once_with()
        self.assertFalse(c['lock']['rebuild_release_pending']); self.assertIn('bootstrap', c['lock']['arch_transaction'])

    def test_install_pinned_refuses_with_orca_running(self):
        c = self.install(active_rc=0)
        self.assertIn('Orca is running', str(c['error'])); c['tools'].assert_not_called(); self.assertIsNone(c['lock'])

    def test_an_existing_orca_is_left_to_the_protected_updater(self):
        c = self.install(current_exists=True)
        self.assertNotIn('error', c); c['first'].assert_not_called()

    def test_only_runs_just_the_named_installer(self):
        lock = json.dumps({'lockfileVersion': 3, 'packages': {'': {'dependencies': {'pnpm': '1.0.0'}}, 'node_modules/pnpm': {
            'version': '1.0.0', 'resolved': update.NPM_REGISTRY + 'pnpm/-/pnpm-1.0.0.tgz', 'integrity': 'sha512-' + 'A' * 86 + '=='}}})
        resolved = {'only': ['codex'], 'tools': {'npm': {'pnpm': '1.0.0'}},
                    'npm_locked': {'manifest': json.dumps({'dependencies': {'pnpm': '1.0.0'}}), 'lock': lock}}
        with tempfile.TemporaryDirectory() as d, patch.object(update, 'HOME', pathlib.Path(d)), \
                patch.object(update, '_command', return_value='12.0.0'), \
                patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                patch.object(update, 'install_claude', side_effect=AssertionError('installed claude')), \
                patch.object(update, 'skip_junie', side_effect=AssertionError('unexpected Junie action')), \
                patch.object(update, 'install_omz', side_effect=AssertionError('installed oh-my-zsh')), \
                patch.object(update, 'install_npm_locked') as npm, \
                patch.object(update, 'run'), patch.object(update, 'as_owner', side_effect=lambda a: a):
            update._install_user_tools(resolved, self.KIT)
        npm.assert_called_once()
        # PES #102 delta review F2: the approved lock is checked where it is consumed, and one that fails is never
        # handed to npm.
        resolved['npm_locked']['lock'] = lock.replace(update.NPM_REGISTRY, 'https://example.invalid/')
        with tempfile.TemporaryDirectory() as d, patch.object(update, 'HOME', pathlib.Path(d)), \
                patch.object(update, '_command', return_value='12.0.0'), \
                patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                patch.object(update, 'governed_boundary'), \
                patch.object(update, 'install_npm_locked', side_effect=AssertionError('installed a refused lock')), \
                patch.object(update, 'run'), patch.object(update, 'as_owner', side_effect=lambda a: a), \
                self.assertRaisesRegex(ValueError, 'not its registry tarball'):
            update._install_user_tools(resolved, self.KIT)

    def test_an_only_lock_starts_from_the_installed_lock(self):
        # Review of 4.1.5: resolving from an empty folder moved the dependencies of npm tools nobody named.
        seen = []
        def npm(argv, **kw):
            stage = pathlib.Path(argv[argv.index('--prefix') + 1])
            seen.append((stage / 'package-lock.json').read_text() if (stage / 'package-lock.json').exists() else None)
            (stage / 'package-lock.json').write_text('{"resolved": true}')
        with patch.object(update, 'run', side_effect=npm), patch.object(update, 'as_owner', side_effect=lambda a: a), \
                patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())):
            update.resolve_npm_lock({'pnpm': '1'}, '{"installed": true}')
            update.resolve_npm_lock({'pnpm': '1'})
        self.assertEqual(seen, ['{"installed": true}', None])

    def test_resolve_npm_lock_signal_kill_reports_plain_message(self):
        cmd = ['/usr/bin/npm', '--prefix', '/tmp/om-npm-lock-deadbeef', 'install', '--package-lock-only']
        for rc, expected in ((-9, 'killed by SIGKILL while resolving the npm lock'),
                             (137, 'killed by SIGKILL while resolving the npm lock'),
                             (-15, 'killed by SIGTERM while resolving the npm lock')):
            with self.subTest(rc=rc), \
                    patch.object(update, 'run', side_effect=subprocess.CalledProcessError(rc, cmd)), \
                    patch.object(update, 'as_owner', side_effect=lambda a: a), \
                    patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())):
                with self.assertRaises(ValueError) as exc:
                    update.resolve_npm_lock({'pnpm': '1'})
                message = str(exc.exception)
                self.assertIn(expected, message)
                self.assertNotIn('--package-lock-only', message)
                self.assertNotIn('om-npm-lock-', message)

    def test_pinned_installers_receive_the_pinned_identities(self):
        argv = []
        resolved = update.pinned(self.KIT)
        tools = resolved['tools']
        tools['claude_sha256'] = self.claude_pin()['claude_sha256']
        with tempfile.TemporaryDirectory() as d, patch.object(update, 'HOME', pathlib.Path(d)), \
             patch.object(update, '_command', side_effect=lambda argv, timeout=30: '12.0.0' if argv[:2] == ['/usr/bin/npm', '--version']
                          else tools['oh_my_zsh'] if 'rev-parse' in argv else ''), \
             patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())), \
             patch.object(update, 'claude_digest', return_value=tools['claude_sha256']), \
             patch.object(update, '_owner_file_sha256', return_value=tools['claude_sha256']), \
             patch.object(update, 'install_npm_locked') as npm, \
             patch.object(update, 'install_agy', return_value={'version': tools['agy'], 'sha256': tools['agy_sha256']}) as agy_inst, \
             patch.object(update, 'resolve_npm_lock', side_effect=AssertionError('a replay never resolves')), \
             patch.object(update, 'run', side_effect=lambda a, **k: argv.append(list(a))), \
             patch.object(update, 'echo') as messages, \
             patch.object(update, 'as_owner', side_effect=lambda a: a):
            update._install_user_tools(resolved, self.KIT, pinned=True)
        agy_inst.assert_called_once_with(tools['agy'], tools['agy_url'], tools['agy_sha512'], tools['agy_sha256'])
        flat = [' '.join(a) for a in argv]
        self.assertTrue(any(re.fullmatch(r'/usr/bin/env XDG_CACHE_HOME=(/\S+/om-installer-claude)/cache '
                                         r'\1/claude install '
                                         + re.escape(tools['claude']), a)
                            for a in flat), flat)
        self.assertFalse(any('junie' in a.lower() for a in flat), flat)
        self.assertIn('the checked installer for Junie comes later', str(messages.call_args_list))
        self.assertTrue(any(f'clone --quiet --depth 1 --revision={tools["oh_my_zsh"]} ' in a for a in flat))
        self.assertEqual(npm.call_args[0], update.reviewed_npm(self.KIT))
        self.assertTrue(any('pnpm config set global-bin-dir' in a for a in flat))
        self.assertFalse([a for a in flat if a.endswith(' latest') or 'curl' in a], 'no mutable installer or latest')

    def test_fresh_oh_my_zsh_fetches_shallow_history_at_the_selected_older_commit(self):
        repo = self.scratch / 'upstream'
        home = self.scratch / 'owner'
        home.mkdir()
        git = ['/usr/bin/git', '-C', str(repo), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid']
        update.run(['/usr/bin/git', 'init', '--quiet', str(repo)])
        update.run([*git, 'commit', '--quiet', '--allow-empty', '-m', 'first'])
        update.run([*git, 'commit', '--quiet', '--allow-empty', '-m', 'reviewed'])
        rc, selected = update.capture([*git, 'rev-parse', 'HEAD'])
        self.assertEqual(rc, 0)
        update.run([*git, 'commit', '--quiet', '--allow-empty', '-m', 'newer'])

        with patch.object(update, 'HOME', home), patch.object(update, 'as_owner', side_effect=lambda a: a):
            update.install_omz(repo.as_uri(), selected)

        checkout = ['/usr/bin/git', '-C', str(home / '.oh-my-zsh')]
        self.assertEqual(update.capture([*checkout, 'rev-parse', 'HEAD']), (0, selected))
        self.assertEqual(update.capture([*checkout, 'rev-list', '--count', 'HEAD']), (0, '1'))

    def claude_case(self, previous=None, writes=b'not the pinned binary', relinks=True, fails=False,
                    planted=False, wrapper=False):
        """install_claude against a fake installer in a throwaway home; returns what is left."""
        pin = self.claude_pin()
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__('shutil').rmtree(d, ignore_errors=True))
        home = pathlib.Path(d)
        versions = home / '.local/share/claude/versions'
        versions.mkdir(parents=True)
        (home / '.local/bin').mkdir()
        link, rejected = home / '.local/bin/claude', versions / pin['claude']
        (versions / '1.0.0').write_bytes(b'old')
        if previous == 'older':
            os.symlink('../share/claude/versions/1.0.0', link)
        elif previous == 'same':
            os.symlink(rejected, link)
        if wrapper:
            link.write_text('#!/bin/sh\nexec my-claude "$@"\n')
        outside = home / 'outside'
        outside.write_bytes(b'somebody else')
        if planted:
            os.symlink(outside, rejected)
        seen = []

        def run(argv, **kw):
            seen.append(argv)
            if writes is not None:
                rejected.write_bytes(writes)
            if relinks:
                link.unlink(missing_ok=True)
                os.symlink(rejected, link)
            if fails:
                raise subprocess.CalledProcessError(3, argv)
        with patch.object(update, 'HOME', home), \
             patch.object(update, 'claude_digest', return_value=pin['claude_sha256']), \
             patch.object(update, 'run', side_effect=run), patch.object(update, 'as_owner', side_effect=lambda a: a), \
             patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())):
            try:
                update.install_claude(self.KIT, pin, pin['claude'], pin['claude_sha256'])
                error = None
            except (ValueError, subprocess.CalledProcessError) as e:
                error = e
        return error, link, rejected, versions, outside, seen

    def test_a_rejected_claude_binary_is_removed_and_the_launcher_put_back(self):
        # 2.24.0 re-reviews: the kit's final digest check left ~/.local/bin/claude on the binary it
        # had just rejected; then it skipped the rollback on a missing file, touched a launcher the
        # installer never changed, and followed a planted link.
        error, link, rejected, versions, _, seen = self.claude_case(previous='older')
        self.assertIn('it was removed and the previous launcher restored', str(error))
        self.assertFalse(os.path.lexists(rejected))
        self.assertEqual(link.resolve(), (versions / '1.0.0').resolve())
        env = {a.split('=', 1)[0]: a.split('=', 1)[1] for a in seen[0] if '=' in a}
        binary = pathlib.Path(seen[0][-3])
        self.assertEqual(env['XDG_CACHE_HOME'], str(binary.parent / 'cache'), "the binary's staging stays private")
        for previous in (None, 'same'):
            with self.subTest(previous=previous):
                error, link, rejected, *_ = self.claude_case(previous=previous)
                self.assertRegex(str(error), 'it was removed\\.$')
                self.assertFalse(os.path.lexists(link), 'no launcher rather than a rejected one')
                self.assertFalse(os.path.lexists(rejected))

    def test_a_missing_binary_still_puts_the_launcher_back(self):
        error, link, rejected, versions, *_ = self.claude_case(previous='older', writes=None)
        self.assertIn('previous launcher restored', str(error))
        self.assertEqual(link.resolve(), (versions / '1.0.0').resolve())

    def test_an_installer_that_fails_after_switching_is_rolled_back_and_its_error_kept(self):
        error, link, rejected, versions, *_ = self.claude_case(previous='older', fails=True)
        self.assertIn('The Claude installer exited 3 and left no pinned binary', str(error))
        self.assertIsInstance(error.__cause__, subprocess.CalledProcessError)
        self.assertEqual(link.resolve(), (versions / '1.0.0').resolve())
        self.assertFalse(os.path.lexists(rejected))

    def test_a_launcher_the_installer_never_touched_is_left_alone(self):
        error, link, rejected, *_ = self.claude_case(wrapper=True, relinks=False, fails=True, writes=None)
        self.assertIn('The Claude installer exited 3', str(error))
        self.assertIn('my-claude', link.read_text(), "the owner's own wrapper is not deleted")

    def test_the_pinned_binary_is_kept_when_the_installer_fails_after_it(self):
        pin = self.claude_pin()
        with patch.object(update, '_owner_file_sha256', return_value=pin['claude_sha256']):
            error, link, rejected, *_ = self.claude_case(previous='older', fails=True)
        self.assertIn('exited 3 after installing the pinned binary, which was verified and kept', str(error))
        self.assertTrue(rejected.is_file())
        self.assertEqual(link.resolve(), rejected.resolve())

    def test_an_accepted_binary_is_read_by_the_real_check(self):
        # The success path, unmocked: the pinned bytes are those the fake installer writes.
        pin = json.loads((self.KIT / 'templates/toolchain.json').read_text())
        body = self.claude_payload
        pin = dict(pin, claude_sha256=update.hashlib.sha256(body).hexdigest())
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__('shutil').rmtree(d, ignore_errors=True))
        home = pathlib.Path(d)
        versions = home / '.local/share/claude/versions'
        versions.mkdir(parents=True)
        (home / '.local/bin').mkdir()

        def run(argv, **kw):
            (versions / pin['claude']).write_bytes(body)
            os.symlink(versions / pin['claude'], home / '.local/bin/claude')
        with patch.object(update, 'HOME', home), patch.object(update, 'claude_digest', return_value=pin['claude_sha256']), \
             patch.object(update, 'run', side_effect=run), patch.object(update, 'as_owner', side_effect=lambda a: a), \
             patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())):
            update.install_claude(self.KIT, pin, pin['claude'], pin['claude_sha256'])
        self.assertEqual((versions / pin['claude']).read_bytes(), body)

    def test_claude_downloads_only_the_exact_binary_and_checks_it_once_before_install(self):
        pin = self.claude_pin()
        version, checksum = pin['claude'], pin['claude_sha256']
        self.download.side_effect = self.real_download
        output = io.StringIO()

        def run(argv, **kwargs):
            self.assertEqual(argv[0], '/usr/bin/curl')
            self.assertEqual(output.getvalue(), 'Update claude · start\n')
            self.assertEqual(argv[-1], f'{update.CLAUDE_RELEASES}/{version}/linux-x64/claude')
            self.assertEqual(argv[argv.index('--speed-time') + 1], '30')
            self.assertEqual(argv[argv.index('--output') + 1], '-')
            target = kwargs['stdout']
            binary = pathlib.Path(target.name)
            self.assertEqual(binary.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(binary.stat().st_size, 0)
            os.write(target.fileno(), self.claude_payload)

        def install(argv, guard):
            self.assertEqual(argv[-2:], ['install', version])
            binary = pathlib.Path(argv[-3])
            self.assertEqual(binary.stat().st_mode & 0o777, 0o550)
            self.assertEqual(binary.parent.stat().st_mode & 0o777, 0o710)
            self.assertEqual(binary.read_bytes(), self.claude_payload)
            self.assertEqual([c.args[0] for c in digest.call_args_list].count(binary), 1)
            return None, ''

        with patch.object(update, 'claude_digest', return_value=checksum), \
             patch.object(update, '_owner_file_sha256', return_value=checksum) as readback, \
             patch.object(update, 'file_sha256', wraps=update.file_sha256) as digest, \
             patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())), \
             patch.object(update, 'as_owner', side_effect=lambda a: a), \
             patch.object(update, 'run', side_effect=run) as curl, \
             patch.object(update, '_run_claude_installer', side_effect=install) as installer, \
             contextlib.redirect_stdout(output), update.update_progress('claude'):
            update.install_claude(self.KIT, pin, version, checksum)
        curl.assert_called_once()
        installer.assert_called_once()
        readback.assert_called_once()
        self.assertRegex(output.getvalue(), r'Update claude · start\nUpdate claude · done · 18 bytes · \d+\.\d s\n')

    def test_claude_refuses_the_wrong_download_before_executing_or_touching_the_launcher(self):
        pin = self.claude_pin()
        self.claude_payload = b'wrong binary'
        with patch.object(update, 'claude_digest', return_value=pin['claude_sha256']), \
             patch.object(update, '_run_claude_installer') as installer, \
             patch.object(update, '_owner_file_sha256') as readback, \
             self.assertRaisesRegex(ValueError, 'downloaded Claude binary does not match'):
            update.install_claude(self.KIT, pin, pin['claude'], pin['claude_sha256'])
        installer.assert_not_called()
        readback.assert_not_called()
        self.assertFalse((update.CLAUDE_SCRATCH / 'om-installer-claude').exists())

    def test_an_interrupted_claude_installer_reclaims_only_its_scratch_before_retry(self):
        import signal

        pin = json.loads((self.KIT / 'templates/toolchain.json').read_text())
        body = self.claude_payload
        digest = update.hashlib.sha256(body).hexdigest()
        home = self.scratch / 'owner'
        versions = home / '.local/share/claude/versions'
        versions.mkdir(parents=True)
        owner_state = home / '.claude'
        owner_state.mkdir()
        (owner_state / 'settings.json').write_text('owner settings')
        unrelated = self.scratch / 'om-installer-unrelated'
        unrelated.mkdir()
        (unrelated / 'artifact').write_bytes(b'other installer')

        def interrupted(argv, **kw):
            downloads = pathlib.Path(argv[-3]).parent / 'downloads'
            downloads.mkdir()
            (downloads / 'artifact').write_bytes(bytes(8))
            (downloads / 'link').symlink_to(owner_state, target_is_directory=True)
            os.kill(os.getpid(), signal.SIGKILL)

        def resumed(argv, **kw):
            # Model a temporary filesystem with enough space for only one download.
            self.assertEqual(list(self.scratch.rglob('downloads/artifact')), [])
            (versions / pin['claude']).write_bytes(body)

        with patch.object(update, 'HOME', home), \
             patch.object(update, 'claude_digest', return_value=digest), \
             patch.object(update, 'as_owner', side_effect=lambda a: a), \
             patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())), \
             patch.object(update, 'run', side_effect=interrupted) as run:
            pid = os.fork()
            if pid == 0:
                try:
                    update.install_claude(self.KIT, pin, pin['claude'], digest)
                finally:
                    os._exit(2)
            _, status = os.waitpid(pid, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), -signal.SIGKILL)
            self.assertEqual(len(list(self.scratch.rglob('downloads/artifact'))), 1)
            run.side_effect = resumed
            update.install_claude(self.KIT, pin, pin['claude'], digest)

        self.assertEqual((versions / pin['claude']).read_bytes(), body)
        self.assertEqual((owner_state / 'settings.json').read_text(), 'owner settings')
        self.assertEqual((unrelated / 'artifact').read_bytes(), b'other installer')

    def test_claude_failure_keeps_a_bounded_redacted_output_tail(self):
        self.claude_payload = (b'#!/bin/bash\necho "Native installer is preparing the launcher"\n'
                               b'for i in {1..32}; do echo "Early progress $i"; done\n'
                               b'echo "Authorization: Bearer synthetic credential" >&2\n'
                               b'echo "ENOSPC: no space left on device, write" >&2\n'
                               b'exit 1\n')
        pin = self.claude_pin()
        version, digest = pin['claude'], pin['claude_sha256']
        console = io.StringIO()
        with patch.object(update, 'HOME', self.scratch / 'owner'), \
             patch.object(update, 'claude_digest', return_value=digest), \
             patch.object(update, 'as_owner', side_effect=lambda a: a), \
             patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())), \
             contextlib.redirect_stdout(console):
            with self.assertRaises(ValueError) as failed:
                update.install_claude(self.KIT, pin, version, digest)
        message = str(failed.exception)
        self.assertIn('ENOSPC: no space left on device, write', message)
        self.assertIn('Native installer is preparing the launcher', console.getvalue())
        self.assertIn('ENOSPC: no space left on device, write', console.getvalue())
        self.assertNotIn('Early progress 1\n', message)
        self.assertNotIn('synthetic credential', message + console.getvalue())

    def test_claude_retry_reclaims_scratch_even_when_temp_root_probe_fails(self):
        import errno

        pin = self.claude_pin()
        update.CLAUDE_SCRATCH.mkdir(mode=0o711)
        stage = update.CLAUDE_SCRATCH / 'om-installer-claude'
        stage.mkdir()
        orphan = stage / 'orphan'
        orphan.write_bytes(b'partial download')

        def run(argv, **kw):
            self.assertFalse(orphan.exists())

        with patch.object(tempfile, 'gettempdir', side_effect=OSError(errno.ENOSPC, 'no space for a probe')), \
             patch.object(update, 'HOME', self.scratch / 'owner'), \
             patch.object(update, 'claude_digest', return_value=pin['claude_sha256']), \
             patch.object(update, '_owner_file_sha256', return_value=pin['claude_sha256']), \
             patch.object(update, 'as_owner', side_effect=lambda a: a), \
             patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())), \
             patch.object(update, 'run', side_effect=run):
            update.install_claude(self.KIT, pin, pin['claude'], pin['claude_sha256'])

    def test_claude_scratch_lock_outlives_the_caller_until_the_child_exits(self):
        import select
        import signal
        import sys

        pin = self.claude_pin()
        holder_pid = self.scratch / 'holder-pid'
        stage = update.CLAUDE_SCRATCH / 'om-installer-claude'
        orphan = stage / 'partial-download'
        holding = (
            'import os, pathlib, signal, sys\n'
            'pathlib.Path(sys.argv[1]).write_bytes(b"partial")\n'
            'pathlib.Path(sys.argv[2]).write_text(str(os.getpid()))\n'
            'os.kill(os.getppid(), signal.SIGKILL)\n'
            'signal.pause()\n'
        )

        def start_child(argv, **kw):
            subprocess.run([sys.executable, '-c', holding, str(orphan), str(holder_pid)], **kw)

        def resume(argv, **kw):
            self.assertFalse(orphan.exists())

        with patch.object(update, 'HOME', self.scratch / 'owner'), \
             patch.object(update, 'claude_digest', return_value=pin['claude_sha256']), \
             patch.object(update, '_owner_file_sha256', return_value=pin['claude_sha256']), \
             patch.object(update, 'as_owner', side_effect=lambda a: a), \
             patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())), \
             patch.object(update, 'run', side_effect=start_child) as run:
            caller = os.fork()
            if caller == 0:
                try:
                    update.install_claude(self.KIT, pin, pin['claude'], pin['claude_sha256'])
                finally:
                    os._exit(2)
            _, status = os.waitpid(caller, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), -signal.SIGKILL)
            holder = os.pidfd_open(int(holder_pid.read_text()))
            run.side_effect = resume
            try:
                with self.assertRaisesRegex(ValueError, 'still holds its staging directory'):
                    update.install_claude(self.KIT, pin, pin['claude'], pin['claude_sha256'])
                self.assertEqual(orphan.read_bytes(), b'partial')
            finally:
                signal.pidfd_send_signal(holder, signal.SIGKILL)
                stopped, _, _ = select.select([holder], [], [], 5)
                os.close(holder)
            self.assertTrue(stopped)
            update.install_claude(self.KIT, pin, pin['claude'], pin['claude_sha256'])

    def test_claude_output_suppresses_keys_after_oversized_and_ansi_headers(self):
        import sys

        payload = ('padding ' * 600 + '-----BEGIN PRIVATE KEY-----\n'
                   'oversized-header secret body\n-----END PRIVATE KEY-----\n'
                   '-----BE\x1b[31mGIN PRIVATE KEY-----\n'
                   'formatted-header secret body\n-----END PRIVATE KEY-----\n'
                   'diagnostic after both blocks\n')
        console = io.StringIO()
        with open(os.devnull) as guard, contextlib.redirect_stdout(console):
            error, tail = update._run_claude_installer(
                [sys.executable, '-c', 'import sys; print(sys.argv[1]); sys.exit(1)', payload], guard.fileno())
        self.assertEqual(error.returncode, 1)
        self.assertNotIn('secret body', console.getvalue() + tail)
        self.assertIn('diagnostic after both blocks', console.getvalue())
        self.assertIn('diagnostic after both blocks', tail)

    def test_a_planted_version_link_is_removed_never_followed(self):
        error, link, rejected, _, outside, _ = self.claude_case(planted=True, writes=None, relinks=True)
        self.assertIn('not the pinned Claude binary', str(error))
        self.assertFalse(os.path.lexists(rejected))
        self.assertEqual(outside.read_bytes(), b'somebody else', 'the link target is untouched')
        self.assertFalse(os.path.lexists(link))

    def test_only_a_regular_owner_file_is_read_as_the_binary(self):
        with tempfile.TemporaryDirectory() as d:
            f = pathlib.Path(d) / 'claude'
            f.write_bytes(b'x')
            (pathlib.Path(d) / 'link').symlink_to(f)
            with patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())):
                self.assertEqual(update._owner_file_sha256(f), update.file_sha256(f))
                self.assertIsNone(update._owner_file_sha256(pathlib.Path(d) / 'link'))
                self.assertIsNone(update._owner_file_sha256(pathlib.Path(d) / 'absent'))
                self.assertIsNone(update._owner_file_sha256(pathlib.Path(d)))
                os.mkfifo(pathlib.Path(d) / 'fifo')
                self.assertIsNone(update._owner_file_sha256(pathlib.Path(d) / 'fifo'), 'a FIFO neither blocks nor passes')
            with patch.object(update, 'uidgid', return_value=(os.getuid() + 1, os.getgid())):
                self.assertIsNone(update._owner_file_sha256(f), 'a file someone else owns is not accepted')

    def test_changed_installers_or_artifacts_stop_before_anything_runs(self):
        pin = json.loads((self.KIT / 'templates/toolchain.json').read_text())
        with patch.object(update, 'claude_digest', return_value='f' * 64), \
             patch.object(update, 'run', side_effect=AssertionError('ran')):
            with self.assertRaisesRegex(ValueError, 'no longer publishes'):
                update.install_claude(self.KIT, pin, pin['claude'], pin['claude_sha256'])
        self.assertNotIn('installers', pin)
        self.assertFalse((self.KIT / 'vendor').exists())

    def test_pod_is_placed_offline_from_the_installed_os_release_without_git(self):
        import hashlib, shutil, om_pod_install
        self.assertFalse(hasattr(update, 'install_pod'), 'separate-repo Pod fetcher must be removed')
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            home = base / 'home'
            home.mkdir()
            rel = base / 'os-rel'
            dst_pod = rel / 'lib/pod'
            shutil.copytree(self.KIT / 'lib/pod', dst_pod, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'))
            os.chmod(dst_pod / 'scripts/pod.py', 0o755)
            for item in dst_pod.rglob('*'):
                if item.is_file() and item != dst_pod / 'scripts/pod.py':
                    os.chmod(item, 0o644)
            (rel / 'VERSION').write_text('0.6.720\n', encoding='ascii')
            os.chmod(rel / 'VERSION', 0o644)
            (rel / 'release.json').write_text(json.dumps({
                'schema_version': 1, 'version': '0.6.720',
                'source_commit': 'a' * 40, 'source_tree': 'b' * 40, 'manifest_digest': 'c' * 64,
            }) + '\n', encoding='utf-8')
            os.chmod(rel / 'release.json', 0o644)
            manifest = {
                p.relative_to(rel).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(rel.rglob('*')) if p.is_file() and '__pycache__' not in p.parts
            }
            (rel / 'source-manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
            os.chmod(rel / 'source-manifest.json', 0o644)
            with patch.object(update, 'run', side_effect=AssertionError('must not shell out to git or curl')):
                placed = update.place_pod_from_os(rel, home=home, env={})
            self.assertEqual(placed['action'], 'installed')
            self.assertEqual(placed['version'], '0.6.720')
            receipt = om_pod_install.read_receipt(home / '.local/share/pod/install.json')
            self.assertEqual(receipt['schema'], 'os-pod-install/v1')
            self.assertEqual(receipt['managed_by'], 'os')
            with self.assertRaises(om_pod_install.PodInstallError):
                update.place_pod_from_os(base / 'missing-rel', home=home, env={})


class FirstOrcaInstallTests(unittest.TestCase):
    """A machine without Orca cannot use the protected updater (it needs a healthy
    previous release to roll back to), so the bootstrap installs the pinned tag."""

    def test_refuses_when_a_current_release_exists(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d); (root / 'current').mkdir()
            with patch.object(om_orca_update, 'ROOT', root), patch.object(om_orca_update, 'release_by_tag') as fetch:
                with self.assertRaisesRegex(ValueError, 'already installed'):
                    om_orca_update.install_pinned_release('v1.4.206', 'a' * 64, 1)
            fetch.assert_not_called()

    def test_swaps_pointers_atomically_and_repoints_launchers_before_the_marker(self):
        order = []
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d) / 'opt'; root.mkdir()
            staged = root / 'releases' / '.update-x'
            selected = {'version': 'v1.4.206', 'url': 'u', 'sha256': 'a' * 64, 'size': 1}
            launchers = {pathlib.Path(d) / 'bin' / 'orca': str(root / 'current/resources/bin/orca-ide')}
            def prepare(sel, tid):
                staged.mkdir(parents=True); return staged
            with patch.object(om_orca_update, 'ROOT', root), patch.object(om_orca_update, 'release_by_tag', return_value=selected), \
                 patch.object(om_orca_update, 'prepare', side_effect=prepare), \
                 patch.object(om_orca_update, 'replace_link', side_effect=lambda p, t: order.append(('link', str(p)))), \
                 patch.object(om_orca_update, 'launchers', return_value=launchers), \
                 patch.object(om_orca_update, 'validate_release', side_effect=lambda *a: order.append(('validate',))), \
                 patch.object(om_orca_update, 'atomic', side_effect=lambda p, t, *a: order.append(('marker', str(p), t))), \
                 patch.object(om_orca_update, 'save', side_effect=lambda j, phase: order.append(('journal', phase, j.get('kind')))), \
                 patch.object(om_orca_update, 'fsync_directory'), contextlib.redirect_stdout(io.StringIO()):
                om_orca_update.install_pinned_release('v1.4.206', 'a' * 64, 1)
            self.assertTrue((root / 'releases' / 'v1.4.206').is_dir(), 'staged tree renamed into place')
        kinds = [o[0] for o in order]
        self.assertEqual(order[0], ('journal', 'promoting', 'first-install'))
        self.assertLess(kinds.index('link'), kinds.index('validate')); self.assertLess(kinds.index('validate'), kinds.index('marker'))
        self.assertEqual(order[-1], ('journal', 'accepted', 'first-install'))
        self.assertIn(('link', str(root / 'current')), order); self.assertIn(('link', str(pathlib.Path(d) / 'bin' / 'orca')), order)
        self.assertEqual([o for o in order if o[0] == 'marker'][0][2], 'v1.4.206\n')

    def test_release_by_tag_refuses_a_mismatched_answer(self):
        with patch.object(om_orca_update, 'response') as resp, patch.object(om_orca_update, 'release_metadata', return_value={'version': 'v1.4.205'}):
            resp.return_value.__enter__.return_value.read.return_value = b'{}'
            with self.assertRaisesRegex(ValueError, 'answered with'):
                om_orca_update.release_by_tag('v1.4.206')



class MissingComponentTests(unittest.TestCase):
    """2.24.0: a release-only update found age missing and could only point at the full --system
    upgrade, which would also move every vendor tool to its latest release."""

    KIT = pathlib.Path(__file__).resolve().parents[1] / 'kit'

    def found(self, role='dev', missing=('age',), printed='age 1.3.2-1', installed='', observed=None, rc=0,
              ahead=(1, ''), installed_rc=None):
        import om_install, om_toolchain as tc
        pins = json.loads((self.KIT / 'templates/toolchain.json').read_text())
        base = {'claude': pins['claude'], 'junie': pins['junie_build'], 'oh-my-zsh': pins['oh_my_zsh']['commit'],
                'orca': pins['orca'], 'pod': pins['pod']['version'], 'pnpm': pins['pnpm'],
                'codex': pins['npm_packages']['@openai/codex'], 'vercel': pins['npm_packages']['vercel'], 'neonctl': pins['npm_packages']['neonctl'],
                'node': '24', 'hermes': None}
        observations = {k: tc.seen(v, 'metadata') if v else tc.missing('absent') for k, v in base.items()}
        observations.update(observed or {})

        def capture(argv, **kw):
            if argv[:2] == ['pacman', '-S']:
                self.assertNotIn('-y', ' '.join(argv), 'never refreshes the database')
                self.assertEqual(kw.get('stdin'), subprocess.DEVNULL, 'a pacman question never waits for an answer')
                return rc, printed
            if argv == ['pacman', '-Qu']:
                return ahead
            if argv[:2] == ['pacman', '-Q']:
                return (installed_rc if installed_rc is not None else 0 if installed else 1), installed
            raise AssertionError(argv)
        with patch.object(om_install, 'missing_packages', return_value=list(missing)), \
             patch.object(update, 'capture', side_effect=capture), \
             patch.object(tc, 'observations', return_value=observations):
            return update.missing_components(self.KIT, role)

    def test_a_missing_package_installs_alone_from_the_current_database(self):
        f = self.found()
        self.assertEqual((f['packages'], f['targets'], f['package_blocked'], f['tools']), (['age'], ['age 1.3.2-1'], None, []))

    def test_a_package_that_would_upgrade_anything_is_left_to_system(self):
        f = self.found(printed='age 1.3.2-1\nglibc 2.44-1', installed='glibc 2.43-2')
        self.assertIn('partial upgrade', f['package_blocked'])
        self.assertIn('glibc 2.43-2 -> 2.44-1', f['package_blocked'])
        f = self.found(printed='error: target not found: age', rc=1)
        self.assertIn('--system', f['package_blocked'])

    def test_pacman_answers_that_prove_nothing_block_and_ignored_packages_do_not(self):
        # 2.24.0 re-review: IgnorePkg entries stay behind by design and would have blocked forever;
        # an error from -Qu or a -Q that timed out read as "nothing to upgrade".
        f = self.found(ahead=(0, 'linux 6.18-1 -> 6.19-1 [ignored]'))
        self.assertIsNone(f['package_blocked'])
        f = self.found(ahead=(1, 'error: failed to init transaction (unable to lock database)'))
        self.assertIn('could not say whether the sync database is newer', f['package_blocked'])
        f = self.found(installed_rc=127, installed='TimeoutExpired')
        self.assertIn('pacman -Q could not say', f['package_blocked'])

    def test_a_sync_database_ahead_of_the_system_is_left_to_system(self):
        # 2.24.0 review: a new package built against a newer database can need libraries the
        # system does not have yet, even when pacman would upgrade nothing with it.
        f = self.found(ahead=(0, 'glibc 2.43-2 -> 2.44-1\nzstd 1.5.7-1 -> 1.5.8-1'))
        self.assertIn('sync database is newer than the installed system (2 upgradable', f['package_blocked'])
        self.assertIn('--system', f['package_blocked'])
        f = self.found(ahead=(127, 'TimeoutExpired'))
        self.assertIn('could not say whether the sync database is newer', f['package_blocked'])

    def test_only_proven_absent_tools_install_and_nothing_present_moves(self):
        import om_toolchain as tc
        f = self.found(missing=(), observed={'claude': tc.missing('absent'), 'pod': tc.missing('absent'),
                                             'agy': tc.unknown('not inspectable here'),
                                             'codex': tc.seen('9.9.9', 'metadata')})
        self.assertEqual(f['tools'], ['claude', 'pod'])
        self.assertEqual(f['not_inspectable'][0], 'agy: not inspectable here')
        # One npm tool missing while another sits at another version: the reviewed lock would move it.
        f = self.found(missing=(), observed={'vercel': tc.missing('absent'), 'codex': tc.seen('9.9.9', 'metadata')})
        self.assertEqual(f['tools'], [])
        self.assertIn('would also change codex 9.9.9', f['conflicts'][0])
        # A member whose version cannot be read could be moved just the same.
        f = self.found(missing=(), observed={'vercel': tc.missing('absent'), 'codex': tc.unknown('refused')})
        self.assertEqual(f['tools'], [])
        self.assertIn('codex (its version could not be read)', f['conflicts'][0])
        f = self.found(role='edge', observed={'claude': tc.missing('absent')})
        self.assertEqual((f['packages'], f['tools']), (['age'], []), 'edge has no developer tools')

    def apply(self, found, fail=None, verified=True, lock=None, pacman_fails=False):
        import om_install, om_orca, om_toolchain as tc
        calls = []
        record = lambda name: (lambda *a, **k: calls.append(name) or (_ for _ in ()).throw(ValueError('boom'))
                               if fail == name else calls.append(name))

        def run(argv, **k):
            calls.append(' '.join(argv))
            if pacman_fails and argv[0] == 'pacman':
                raise subprocess.CalledProcessError(1, argv)
        with tempfile.TemporaryDirectory() as d, patch.object(update, 'LOCK', pathlib.Path(d) / 'lock.json'), \
             patch.object(update, 'missing_components', **({'side_effect': found} if isinstance(found, Exception)
                                                            else {'return_value': found})), \
             patch.object(update, 'confirm', side_effect=lambda msg, word: calls.append('confirm ' + word)), \
             patch.object(update, 'run', side_effect=run), \
             patch.object(update, 'package_versions', return_value={'age': '1.3.2-1', 'glibc': '2.44-1'}), \
             patch.object(om_install, 'missing_packages', return_value=[]), \
             patch('om_network.query', return_value={'healthy': True}), \
             patch.object(update, 'install_claude', side_effect=record('claude')), \
             patch.object(update, 'place_pod_from_os', side_effect=record('pod')), \
             patch.object(update, 'install_npm_locked', side_effect=record('npm')), \
             patch.object(tc, 'observe', side_effect=lambda tool, execute=False: tc.seen('1', 'executable') if verified
                          else tc.unknown('did not run')), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            if lock is not None:
                update.LOCK.write_text(json.dumps(lock))
            code = update.apply_missing(self.KIT, 'dev')
            written = json.loads(update.LOCK.read_text()) if update.LOCK.is_file() else None
        return code, calls, out.getvalue(), written

    FOUND = {'packages': ['age'], 'targets': ['age 1.3.2-1'], 'package_blocked': None, 'tools': ['claude', 'pod'],
             'conflicts': [], 'not_inspectable': []}

    def test_apply_installs_packages_then_tools_and_says_what_it_did(self):
        code, calls, out, _ = self.apply(self.FOUND)
        self.assertEqual(code, 0)
        self.assertEqual(calls[:2], ['confirm PACKAGES', 'pacman -S --needed age'])
        self.assertEqual(calls[2:], ['claude', 'pod'], "owner tools updated directly")
        self.assertIn('Installed packages age', out)
        self.assertRegex(out, r'Update pacman \(missing\) · start\nUpdate pacman \(missing\) · done · \d+\.\d s')

    def test_what_missing_installs_is_recorded_in_the_lock_and_nothing_else(self):
        # 2.24.0 review: the lock's Arch package list never learned the new package, so update
        # status reported arch:age as drift until the --system run --missing exists to avoid.
        lock = {'schema_version': 1, 'versions': {'claude': None, 'codex': '0.1'},
                'arch_packages': {'glibc': '2.43-2'}}
        _, _, _, written = self.apply(self.FOUND, lock=lock)
        self.assertEqual(written['arch_packages'], {'glibc': '2.43-2', 'age': '1.3.2-1'}, 'only the new package')
        self.assertEqual(written['versions'], {'claude': '1', 'codex': '0.1', 'pod': '1'})

    def test_a_lock_that_records_no_packages_is_not_started_by_missing(self):
        # 2.24.0 re-review: an --orca-only lock carries an empty package list, which the lock
        # compares not at all; one entry from --missing made every other package read as drift.
        lock = {'schema_version': 1, 'versions': {}, 'arch_packages': {}}
        _, _, _, written = self.apply(self.FOUND, lock=lock)
        self.assertEqual(written['arch_packages'], {})

    def test_a_lock_that_cannot_be_written_is_reported_after_the_install(self):
        with patch.object(update, 'atomic', side_effect=OSError('read-only file system')):
            code, calls, out, _ = self.apply(self.FOUND, lock={'schema_version': 1, 'versions': {}})
        self.assertEqual(code, 1)
        self.assertIn('Installed packages age', out)
        self.assertIn('the machine lock was not updated (read-only file system)', out)

    def test_the_list_is_read_again_after_the_release(self):
        code, calls, out, _ = self.apply(ValueError('pacman -T could not say'))
        self.assertEqual((code, calls), (1, []))
        self.assertIn('could not be inspected (pacman -T could not say)', out)
        code, calls, out, _ = self.apply(dict(self.FOUND, packages=[], tools=[]))
        self.assertEqual((code, calls), (0, []))
        self.assertIn('Nothing declared is missing.', out)

    def test_a_blocked_part_keeps_the_rest_and_names_the_resume_command(self):
        found = dict(self.FOUND, targets=[], package_blocked='partial upgrade; use --system', conflicts=['npm tools x'])
        code, calls, out, _ = self.apply(found, fail='claude')
        self.assertEqual(code, 1)
        self.assertNotIn('pacman -S --needed age', calls, 'a blocked package step runs nothing')
        self.assertIn('pod', calls, 'unrelated work still happens')
        for text in ('Not installed: packages age', 'Not installed: claude: boom', 'npm tools x', 'Resume with sudo omctl host update apply --missing'):
            self.assertIn(text, out)
        code, calls, out, _ = self.apply(dict(found, packages=[], conflicts=[], tools=['pod']), verified=False)
        self.assertEqual(code, 1)
        self.assertIn('installed but not verified', out)
        self.assertNotIn('refresh', calls, 'nothing verified, nothing to show Orca')

    def test_a_failed_package_transaction_still_installs_the_tools(self):
        code, calls, out, _ = self.apply(self.FOUND, pacman_fails=True)
        self.assertEqual(code, 1)
        self.assertEqual(calls[2:], ['claude', 'pod'])
        self.assertIn('Not installed: packages age', out)

    def test_the_npm_set_is_tried_once_for_all_its_missing_members(self):
        code, calls, out, _ = self.apply(dict(self.FOUND, packages=[], tools=['codex', 'vercel', 'pnpm']), fail='npm')
        self.assertEqual(calls.count('npm'), 1)
        self.assertEqual(code, 1)
        self.assertEqual(out.count('Not installed: npm tools: boom'), 1)
        self.assertNotIn('installed but not verified', out, 'a refused set is reported once, not per member')

    def test_tools_need_no_separate_orca_refresh(self):
        code,calls,out,_=self.apply(dict(self.FOUND,packages=[]))
        self.assertEqual(code,0)
        self.assertEqual(calls,['claude','pod'])
        self.assertNotIn('tool view',out)

    def test_missing_pod_alone_places_offline_without_dns(self):
        import om_toolchain as tc
        called = []
        with tempfile.TemporaryDirectory() as d, patch.object(update, 'LOCK', pathlib.Path(d) / 'lock.json'), \
             patch.object(update, 'missing_components', return_value={
                 'packages': [], 'targets': [], 'package_blocked': None,
                 'tools': ['pod'], 'conflicts': [], 'not_inspectable': [],
             }), \
             patch('om_network.query', side_effect=AssertionError('offline Pod placement must not require DNS')), \
             patch.object(update, 'place_pod_from_os', side_effect=lambda: called.append('pod')), \
             patch.object(tc, 'observe', return_value=tc.seen('0.6.720', 'verified OS-managed bundle bytes')), \
             contextlib.redirect_stdout(io.StringIO()):
            code = update.apply_missing(self.KIT, 'dev')
        self.assertEqual(code, 0)
        self.assertEqual(called, ['pod'])
        with tempfile.TemporaryDirectory() as d, patch.object(update, 'LOCK', pathlib.Path(d) / 'lock.json'), \
             patch.object(update, 'missing_components', return_value={
                 'packages': [], 'targets': [], 'package_blocked': None,
                 'tools': ['claude', 'pod'], 'conflicts': [], 'not_inspectable': [],
             }), \
             patch('om_network.query', return_value={'healthy': False}):
            with self.assertRaisesRegex(ValueError, 'DNS preflight failed'):
                update.apply_missing(self.KIT, 'dev')



class BrowserEngineTests(unittest.TestCase):
    """OM Browser's engine dependencies: installed as the owner from the release's reviewed lock, only when
    the lock changed, outside every worker-writable path, and verified like the npm tools. A fixture lock
    stands in for kit/browser/engine; npm is a stand-in that lays out node_modules."""

    DEPS = {'@playwright/mcp': '0.0.83', 'playwright-core': '1.64.0-alpha-1790635538000'}

    @staticmethod
    def record(name, version, **extra):
        import base64
        return dict(version=version, integrity='sha512-' + base64.b64encode(bytes(range(64))).decode(),
                    resolved=update.NPM_REGISTRY + name + '/-/' + name.split('/')[-1] + '-' + version + '.tgz', **extra)

    def inputs(self, deps=None, records=None):
        deps = dict(self.DEPS if deps is None else deps)
        manifest = json.dumps({'name': 'om-browser-engine', 'version': '0.1.0', 'private': True, 'dependencies': deps,
                               'devDependencies': {'typescript': '5.9.3'}}, indent=2) + '\n'
        packages = {'': {'name': 'om-browser-engine', 'version': '0.1.0', 'dependencies': deps,
                         'devDependencies': {'typescript': '5.9.3'}},
                    **{'node_modules/' + k: self.record(k, v) for k, v in deps.items()},
                    'node_modules/typescript': self.record('typescript', '5.9.3', dev=True)}
        packages.update(records or {})
        return manifest, json.dumps({'name': 'om-browser-engine', 'lockfileVersion': 3, 'requires': True,
                                     'packages': packages}, indent=2) + '\n'

    @contextlib.contextmanager
    def fixture(self, manifest=None, lock=None, installed=None):
        """A kit with (or without) an engine lock, the owner's ~/.npm-global in a temporary folder, npm recorded."""
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            kit = root / 'kit'
            (kit / 'browser/engine').mkdir(parents=True)
            if lock is not None:
                (kit / 'browser/engine/package.json').write_text(manifest)
                (kit / 'browser/engine/package-lock.json').write_text(lock)
            calls = []

            def run(argv, **kw):
                calls.append(list(argv))
                prefix = pathlib.Path(argv[argv.index('--prefix') + 1])
                for package, version in json.loads((prefix / 'package-lock.json').read_text())['packages'][''][
                        'dependencies'].items():
                    home = prefix / 'node_modules' / package
                    home.mkdir(parents=True)
                    (home / 'package.json').write_text(json.dumps({'version': (installed or {}).get(package, version)}))
            npm = root / 'home/.npm-global'
            with patch.object(update, 'run', side_effect=run), patch.object(update, 'as_owner', side_effect=lambda a: a), \
                    patch.object(update, 'NPM_ROOT', npm), patch.object(update, 'ENGINE_TREES', npm / 'ce-browser-engine'), \
                    patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())):
                yield kit, calls

    def test_a_release_without_an_engine_lock_has_nothing_to_do(self):
        with self.fixture() as (kit, calls):
            self.assertEqual(update.install_browser_engine(kit)['state'], 'absent')
            self.assertEqual(calls, [])
            self.assertFalse(update.ENGINE_TREES.exists())

    def test_the_lock_is_installed_once_without_scripts_or_dev_dependencies_then_kept(self):
        manifest, lock = self.inputs()
        with self.fixture(manifest, lock) as (kit, calls), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(update.browser_engine_state(kit)['state'], 'install')
            result = update.install_browser_engine(kit)
            self.assertEqual(result['state'], 'installed')
            self.assertEqual(len(calls), 1)
            argv = calls[0]
            self.assertEqual(argv[0], '/usr/bin/npm')
            for word in ('ci', '--ignore-scripts', '--omit=dev', '--fetch-timeout=30000'):
                self.assertIn(word, argv)
            tree = update.ENGINE_TREES / result['ident']
            self.assertEqual(os.readlink(update.ENGINE_TREES / 'current'), result['ident'])
            self.assertEqual((tree / 'package-lock.json').read_text(), lock)
            self.assertTrue((tree / '.ce-complete').is_file())
            self.assertFalse([p for p in update.ENGINE_TREES.iterdir() if p.name.startswith('.stage')])
            # The same lock again: nothing runs, nothing moves.
            calls.clear()
            self.assertEqual(update.install_browser_engine(kit), {'state': 'current', 'ident': result['ident']})
            self.assertEqual(calls, [])
        self.assertRegex(output.getvalue(), r'^Update browser-engine · start\nUpdate browser-engine · done · \d+\.\d s\n$')

    def test_a_changed_lock_goes_beside_the_previous_one_which_stays_for_rollback(self):
        first = self.inputs()
        second = self.inputs({'@playwright/mcp': '0.0.84', 'playwright-core': '1.64.0-alpha-1790635538000'})
        third = self.inputs({'@playwright/mcp': '0.0.85', 'playwright-core': '1.64.0-alpha-1790635538000'})
        with self.fixture(*first) as (kit, calls):
            one = update.install_browser_engine(kit)['ident']
            for manifest, lock in (second, third):
                (kit / 'browser/engine/package.json').write_text(manifest)
                (kit / 'browser/engine/package-lock.json').write_text(lock)
                result = update.install_browser_engine(kit)
            self.assertEqual(result['state'], 'installed')
            self.assertNotEqual(result['previous'], one)
            kept = sorted(p.name for p in update.ENGINE_TREES.iterdir() if not p.is_symlink())
            self.assertEqual(kept, sorted([result['ident'], result['previous']]), 'the current and the previous only')

    def test_a_lock_that_does_not_check_installs_nothing(self):
        git = self.record('playwright-core', '1.64.0-alpha-1790635538000')
        git['resolved'] = 'git+ssh://git@github.com/x/y.git#abc'
        cases = {
            'a git source': self.inputs(records={'node_modules/playwright-core': git}),
            'no integrity': self.inputs(records={'node_modules/playwright-core': {
                k: v for k, v in self.record('playwright-core', '1.64.0-alpha-1790635538000').items() if k != 'integrity'}}),
            'a link': self.inputs(records={'node_modules/x': {'version': '1.0.0', 'link': True, 'resolved': '../x'}}),
            'a range in package.json': self.inputs({'@playwright/mcp': '^0.0.83'}),
        }
        manifest, lock = self.inputs()
        doc = json.loads(lock)
        doc['packages']['']['dependencies'] = {'@playwright/mcp': '0.0.83'}
        cases['a root that differs from package.json'] = (manifest, json.dumps(doc))
        doc = json.loads(lock)
        doc['lockfileVersion'] = 2
        cases['an old lock version'] = (manifest, json.dumps(doc))
        for name, (manifest, lock) in cases.items():
            with self.subTest(name), self.fixture(manifest, lock) as (kit, calls):
                with self.assertRaisesRegex(ValueError, 'browser engine lock is refused'):
                    update.install_browser_engine(kit)
                self.assertEqual(calls, [])
                self.assertFalse((update.ENGINE_TREES / 'current').exists())

    def test_development_only_records_are_not_installed_and_not_checked(self):
        odd = self.record('typescript', '5.9.3', dev=True)
        odd['resolved'] = 'https://example.invalid/typescript.tgz'
        manifest, lock = self.inputs(records={'node_modules/typescript': odd})
        self.assertEqual(update.checked_engine_lock(manifest, lock), self.DEPS)

    def test_an_install_of_other_versions_is_refused_and_the_previous_engine_stays_current(self):
        manifest, lock = self.inputs()
        with self.fixture(manifest, lock) as (kit, calls):
            first = update.install_browser_engine(kit)['ident']
        newer = self.inputs({'@playwright/mcp': '0.0.84', 'playwright-core': '1.64.0-alpha-1790635538000'})
        with self.fixture(*newer, installed={'@playwright/mcp': '0.0.99'}) as (kit, calls):
            (update.ENGINE_TREES / first).mkdir(parents=True)
            (update.ENGINE_TREES / first / '.ce-complete').write_text(first)
            os.symlink(first, update.ENGINE_TREES / 'current')
            with self.assertRaisesRegex(ValueError, 'installed @playwright/mcp 0.0.99, not the locked 0.0.84') as e:
                update.install_browser_engine(kit)
            self.assertEqual(os.readlink(update.ENGINE_TREES / 'current'), first)
            # HOST-5: the release already promoted the new engine code; only its dependencies stay the previous ones.
            self.assertIn('its previous dependencies stay current', str(e.exception))
            self.assertNotIn('previous engine stays current', str(e.exception))

    def test_the_engine_lives_outside_every_worker_writable_path(self):
        import om_install
        tree = str(update.ENGINE_TREES.relative_to(update.HOME))
        for profile in om_install.PROFILES:
            self.assertFalse(tree == profile or tree.startswith(profile.rstrip('/') + '/'), profile)


class AgyInstallerTests(unittest.TestCase):
    """Mocked tests for Google Antigravity CLI (agy) manifest validation and native tarball installation."""

    def _make_tarball(self, members):
        import io
        import tarfile
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w:gz') as tf:
            for item in members:
                if item[0] == 'file':
                    _, name, data = item
                    info = tarfile.TarInfo(name=name)
                    info.size = len(data)
                    info.mode = 0o755
                    tf.addfile(info, io.BytesIO(data))
                elif item[0] == 'symlink':
                    _, name, target = item
                    info = tarfile.TarInfo(name=name)
                    info.type = tarfile.SYMTYPE
                    info.linkname = target
                    tf.addfile(info)
        return buf.getvalue()

    def test_agy_published_validates_manifest_strictly(self):
        self.assertGreaterEqual(update.AGY_BINARY_LIMIT, 300 * 1024 * 1024)
        valid = {'version': '1.5.14',
                 'url': update.AGY_URL_PREFIX + '1.5.14-5302690847260672/linux-x64/cli_linux_x64.tar.gz',
                 'sha512': 'a' * 128}
        with patch.object(update, 'fetch', return_value=json.dumps(valid).encode()):
            self.assertEqual(update.agy_published(), valid)
        for bad in (dict(valid, version='latest'),
                    dict(valid, url='https://evil.example/1.5.14/linux-x64/cli_linux_x64.tar.gz'),
                    dict(valid, url=update.AGY_URL_PREFIX + '1.5.14/darwin-arm64/cli.tar.gz'),
                    dict(valid, url=update.AGY_URL_PREFIX + '../evil/linux-x64/cli_linux_x64.tar.gz'),
                    dict(valid, url=update.AGY_URL_PREFIX + '1.5.14/extra/linux-x64/cli_linux_x64.tar.gz'),
                    dict(valid, url=update.AGY_URL_PREFIX + '1.5.14/linux-x64/cli_linux_x64.tar.gz?x=1'),
                    dict(valid, sha512='a' * 64)):
            with patch.object(update, 'fetch', return_value=json.dumps(bad).encode()), self.assertRaises(ValueError):
                update.agy_published()

    def test_install_agy_extracts_verifies_and_preserves_previous_on_failure(self):
        import hashlib
        url = update.AGY_URL_PREFIX + '1.5.14-5302690847260672/linux-x64/cli_linux_x64.tar.gz'
        payload = b'#!/bin/sh\ntest "$AGY_CLI_DISABLE_AUTO_UPDATE" = true || exit 4\nprintf "%s\\n" "$@"\n'
        tarball = self._make_tarball([('file', 'agy', payload)])
        sha512 = hashlib.sha512(tarball).hexdigest()
        sha256 = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            with patch.object(update, 'HOME', home), \
                 patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                 patch.object(update, 'fetch', return_value=tarball):
                res = update.install_agy('1.5.14', url, sha512, sha256)
            self.assertEqual(res, {'version': '1.5.14', 'sha256': sha256})
            installed = home / '.local/share/agy/versions/1.5.14/agy'
            link = home / '.local/bin/agy'
            self.assertEqual(installed.read_bytes(), payload)
            self.assertEqual(installed.stat().st_mode & 0o777, 0o755)
            self.assertEqual(link.resolve(), installed.with_name('launch-agy'))
            self.assertEqual(subprocess.check_output([str(link), 'arg with space'],
                                                     env={'AGY_CLI_DISABLE_AUTO_UPDATE': 'false'}, text=True),
                             'arg with space\n')

            # Failure cases must leave previous binary and symlink untouched
            bad_tarballs = [
                ('bad sha512', tarball, '0' * 128, None),
                ('bad sha256', tarball, sha512, '0' * 64),
                ('dotfile .agy', self._make_tarball([('file', '.agy', payload)]), None, None),
                ('symlink member', self._make_tarball([('symlink', 'agy', '/etc/passwd')]), None, None),
                ('traversal', self._make_tarball([('file', '../agy', payload)]), None, None),
                ('extra member', self._make_tarball([('file', 'agy', payload), ('file', 'extra', b'x')]), None, None),
            ]
            for label, bad_raw, bad_512, bad_256 in bad_tarballs:
                with self.subTest(label=label), \
                     patch.object(update, 'HOME', home), \
                     patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                     patch.object(update, 'fetch', return_value=bad_raw):
                    with self.assertRaises(ValueError):
                        update.install_agy('1.5.15', url, bad_512 or hashlib.sha512(bad_raw).hexdigest(), bad_256)
                self.assertEqual(link.resolve(), installed.with_name('launch-agy'))
                self.assertEqual(installed.read_bytes(), payload)

            # Member exceeding AGY_BINARY_LIMIT must be rejected without replacing previous binary
            with patch.object(update, 'HOME', home), \
                 patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                 patch.object(update, 'AGY_BINARY_LIMIT', len(payload) - 1), \
                 patch.object(update, 'fetch', return_value=tarball):
                with self.assertRaisesRegex(ValueError, 'out of bounds'):
                    update.install_agy('1.5.15', url, sha512, sha256)
            self.assertEqual(link.resolve(), installed.with_name('launch-agy'))
            self.assertEqual(installed.read_bytes(), payload)


if __name__ == '__main__':
    unittest.main()
