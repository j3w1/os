"""omctl host update: the handover from the installed kit to the checkout."""
import contextlib
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import Mock, patch
from types import SimpleNamespace

import support
from support import ROOT
import om_install
import om_kit
import om_release
from omctl import cli, handlers, model, registry

DEV = registry.DEV


class Replaced(Exception):
    """Stands in for execv: the process is gone, so the caller must not continue."""


class UpdateHandoverTests(unittest.TestCase):
    """The update hands itself from the installed kit to the reviewed checkout by
    exec'ing `kit/bin/omctl`, so the argv it builds has to be a command line
    *this registry* can parse. Passing the updater's own words would exec
    `omctl host update`, which the child refuses, having installed nothing.

    Mocked; no process is replaced and nothing is installed. The assertion is not
    that the argv equals a string but that it resolves, through the same
    `cli.resolve` the entry point uses, back to the command that was typed.
    """

    def setUp(self):
        self.enterContext(patch.object(om_kit, 'installed_release', return_value=dict(state='ok', version='5.0.630')))

    def parse(self, *argv):
        return om_kit.update_parser().parse_args(list(argv))

    def test_installed_floor_blocks_older_protected_update_before_exec(self):
        with tempfile.TemporaryDirectory() as directory:
            prior = pathlib.Path(directory) / 'protected-old-tree'
            entry = prior / 'kit/bin/omctl'
            entry.parent.mkdir(parents=True)
            entry.write_text('prior release entry')
            with patch.multiple(om_install, KIT=ROOT / 'kit', DEST=ROOT / 'kit'), \
                 patch.object(om_kit.os, 'geteuid', return_value=0), \
                 patch.object(om_kit, 'protect_checkout', return_value={'path': str(prior)}) as protect, \
                 patch.object(om_kit, 'source_root', return_value=ROOT), \
                 patch.object(om_kit, 'prepare_checkout'), patch.object(cli, 'detect_role', return_value=DEV), \
                 patch.object(om_install, 'verified_source', return_value=True), \
                 patch.object(cli, 'replace_process') as execute:
                with self.assertRaisesRegex(ValueError, 'requires a Docker-free development kit'):
                    om_kit.update_main(['apply', '--no-pull', '--commit', 'a' * 40], here=om_kit.INSTALLED)
                protect.assert_called_once_with(ROOT, named='a' * 40)
                execute.assert_not_called()
            om_install.require_docker_free_kit(ROOT / 'kit', DEV, required=True)

    def test_installed_source_floor_blocks_old_candidate_verifier_and_updater(self):
        from om_admin_fam_dev import StepError, _protected

        with tempfile.TemporaryDirectory() as directory:
            prior = pathlib.Path(directory) / 'tree'
            candidate = prior / 'kit'
            for name in ('bin/omctl', 'lib/om_install.py'):
                path = candidate / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('pre-retirement fixture')
            record = {'path': str(prior)}
            with patch.multiple(om_install, KIT=ROOT / 'kit', DEST=ROOT / 'kit'), \
                 patch.object(cli, 'detect_role', return_value=DEV), \
                 patch.object(om_kit.os, 'geteuid', return_value=0), \
                 patch.object(om_kit, 'source_root', return_value=ROOT), \
                 patch.object(om_kit, 'prepare_checkout'), \
                 patch.object(om_kit, 'protect_checkout', return_value=record), \
                 patch.object(om_kit, 'materialize_release', return_value=record), \
                 patch.object(om_kit.subprocess, 'run') as verify, patch.object(cli, 'replace_process') as execute:
                with self.assertRaisesRegex(ValueError, 'requires a Docker-free development kit'):
                    om_kit.update_main(['apply', '--no-pull', '--commit', 'a' * 40], here=om_kit.INSTALLED)
                with self.assertRaisesRegex(StepError, 'requires a Docker-free development kit'):
                    _protected('a' * 40, 'governed fixture')
            verify.assert_not_called()
            execute.assert_not_called()

    def handover(self, path, *rest):
        """What the installed tree execs for a typed omctl command.

        The real execv never returns, so the double stands in for that: without it
        the test would fall through into the installer it is standing in front of.
        """
        seen = []

        def replaced(interpreter, argv):
            seen.append(argv)
            raise Replaced

        with patch.object(om_kit.os, 'execv', replaced), \
             patch.object(om_install, 'verified_source', return_value=True), \
             patch.object(om_install, 'unreviewed_changes', return_value=[]), \
             patch.object(om_install, 'pull_checkout', return_value=False), \
             patch.dict(om_kit.os.environ, {'OM_KIT_SOURCE': str(ROOT)}), \
             patch.object(cli, 'KIT', om_kit.INSTALLED):
            with self.assertRaises(Replaced):
                handlers.host_update(registry.by_path(path), list(rest),
                                model.Invocation(role=DEV))
        return seen[0]

    def test_the_handover_argv_resolves_to_the_command_that_was_typed(self):
        for path in (('host', 'update', 'plan'), ('host', 'update', 'apply')):
            with self.subTest(' '.join(path)):
                spec, rest = cli.resolve(self.handover(path)[2:], DEV)
                self.assertEqual(spec.path, path)
                # apply has already decided the pull on the installed side, so the child
                # is told not to fetch or ask again; a plan never pulls at all.
                self.assertEqual(rest, ['--no-pull'] if path[-1] == 'apply' else [])

    def test_the_handover_carries_the_flags_that_were_typed(self):
        for scope in ('--system', '--orca', '--all'):
            with self.subTest(scope):
                argv = self.handover(('host', 'update', 'apply'), scope, '--yes')[2:]
                spec, rest = cli.resolve(argv, DEV)
                self.assertEqual(spec.path, ('host', 'update', 'apply'))
                self.assertEqual(sorted(rest), sorted([scope, '--yes', '--no-pull']))
                # And the child's own gate accepts what the handover spelled.
                allowed = {o.split()[0] for o in registry.operation(spec, rest)['options']}
                self.assertLessEqual(set(rest), allowed)

    def test_both_parts_are_handed_over_as_the_one_selection_they_are(self):
        argv = om_kit.relaunch_argv(self.parse('apply', '--system', '--orca'))
        self.assertEqual(argv, ['host', 'update', 'apply', '--all'])
        self.assertEqual(om_kit.scope_of(self.parse('apply', '--system', '--orca')),
                         om_kit.scope_of(self.parse('apply', '--all')))

    def test_the_handover_targets_the_checkout_entry_point(self):
        self.assertEqual(self.handover(('host', 'update', 'apply'))[1], str(ROOT / 'kit/bin/omctl'))

    def test_an_unparsable_handover_is_refused_before_anything_is_exec_d(self):
        """The installed kit spells a command line for a newer checkout, so this is
        the only place that can notice the surface moved. It must not exec anyway."""
        with patch.object(om_kit.os, 'execv') as execv, \
             patch.object(om_install, 'verified_source', return_value=True) as verified:
            with self.assertRaises(ValueError) as e:
                om_kit.reexec_to_checkout(['update'], ROOT / 'kit/bin/omctl')
        self.assertIn('omctl surface', str(e.exception))
        execv.assert_not_called()
        verified.assert_not_called()

    def test_the_restart_after_a_fast_forward_also_resolves(self):
        """It re-execs the same entry point, so it is the same contract, and it is
        the path a `--pull` run always takes."""
        argv = om_kit.relaunch_argv(self.parse('apply', '--pull', '--orca'), no_pull=True)
        spec, rest = cli.resolve(argv, DEV)
        self.assertEqual(spec.path, ('host', 'update', 'apply'))
        self.assertEqual(rest, ['--orca', '--no-pull'])

    def test_the_restart_drops_pull_rather_than_contradicting_it(self):
        """`--pull --no-pull` is a mutually exclusive pair: forwarding both makes the
        restarted process exit 2 in argparse, after the fast-forward already happened."""
        argv = om_kit.relaunch_argv(self.parse('apply', '--pull'), no_pull=True)
        self.assertIn('--no-pull', argv)
        self.assertNotIn('--pull', argv)
        om_kit.update_parser().parse_args(argv[2:])          # would SystemExit on a clash

    def test_missing_survives_a_relaunch_and_never_joins_the_full_upgrade(self):
        self.assertIn('--missing', om_kit.relaunch_argv(self.parse('apply', '--missing'), no_pull=True))
        from omctl.model import Refused
        with patch('omctl.cli.detect_role', return_value='dev'):
            for combo in (('--missing', '--system'), ('--missing', '--all')):
                with self.subTest(combo), self.assertRaisesRegex(Refused, 'use --missing alone'):
                    om_kit.update_main(['apply', *combo])

    def test_only_goes_straight_to_the_tools_with_no_release_and_no_handover(self):
        # 4.1.9: `apply --only vercel` asked for the commit and ran the release checks; now it goes straight to the tools.
        from omctl.model import Refused
        import om_machine_update
        cli.resolve(['host', 'update', 'apply', '--only', 'codex,claude'], DEV)      # the entry point accepts it
        with patch('omctl.cli.detect_role', return_value='dev'), \
                patch.object(om_kit, 'reexec_to_checkout', side_effect=AssertionError('handed over')), \
                patch.object(om_kit, 'prepare_checkout', side_effect=AssertionError('asked about the checkout')), \
                patch('om_core.require_host'), \
                patch.object(om_machine_update, 'apply_tools', return_value=0) as tools:
            for combo in (('--only', 'codex,claude'), ('--system', '--only', 'codex,claude')):
                with self.subTest(combo):
                    self.assertEqual(om_kit.update_main(['apply', *combo]), 0)
            self.assertEqual(tools.call_args.args[1:], ('dev', {'codex', 'claude'}))
            for combo in (('--all', '--only', 'codex'), ('--orca', '--only', 'codex'), ('--missing', '--only', 'codex')):
                with self.subTest(combo), self.assertRaisesRegex(Refused, 'named developer tools alone'):
                    om_kit.update_main(['apply', *combo])
        with self.assertRaises(SystemExit):
            om_kit.update_parser().parse_args(['apply', '--only', 'orca'])

    def test_only_runs_from_the_installed_release_alone(self):
        # Review of 4.1.9: from a checkout (or a newer release's handover child) root would run checkout code.
        from omctl.model import Refused
        import om_machine_update
        # CI has no installed release: an unknown commit on both sides must never read as a match.
        for installed in ({'source_commit': None}, {'source_commit': 'b' * 40}):
            with self.subTest(installed=installed), patch('omctl.cli.detect_role', return_value='dev'), \
                    patch('om_core.require_host'), patch.object(om_kit, 'installed_release', return_value=installed), \
                    patch.object(om_machine_update, 'apply_tools', side_effect=AssertionError('ran the tools')), \
                    tempfile.TemporaryDirectory() as d, self.assertRaisesRegex(Refused, 'only from the installed release'):
                om_kit.update_main(['apply', '--only', 'vercel'], here=pathlib.Path(d) / 'kit')
        with patch('omctl.cli.detect_role', return_value='dev'), patch('om_core.require_host'), \
                patch.object(om_machine_update, 'apply_tools', side_effect=AssertionError('ran the tools')):
            with self.assertRaisesRegex(Refused, 'takes no --commit'):
                om_kit.update_main(['apply', '--only', 'vercel', '--commit', 'a' * 40])
        with patch('omctl.cli.detect_role', return_value='dev'), patch('om_core.require_host'), \
                patch.object(om_kit, 'protected_identity', return_value={'commit': 'b' * 40}), \
                patch.object(om_kit, 'installed_release', return_value={'source_commit': 'b' * 40}), \
                patch.object(om_machine_update, 'apply_tools', return_value=0) as tools:
            self.assertEqual(om_kit.update_main(['apply', '--only', 'vercel'], here=pathlib.Path('/x/tree/kit')), 0)
        tools.assert_called_once()                    # Hermes's protected copy of the installed commit

    def test_every_option_the_parser_accepts_survives_a_relaunch(self):
        """Derived from the parser itself: a flag added without teaching the relaunch
        about it would otherwise be dropped silently, installing something else."""
        values = {'--commit': 'c' * 40, '--only': 'codex'}       # options that take a value: a valid one
        values['--tag'] = 'v0.6.630'
        for action in om_kit.update_parser()._actions:
            flag = action.option_strings[0] if action.option_strings else ''
            # Detached launch options are consumed by the installed entry before any relaunch.
            if not flag or flag in ('-h', '--help', '--detach', '--resume-job'):
                continue
            typed = ['apply', flag] + ([values[flag]] if flag in values else [])
            with self.subTest(flag):
                argv = om_kit.relaunch_argv(self.parse(*typed))
                self.assertIn(flag, argv)
                if flag in values:
                    self.assertIn(values[flag], argv)

    def test_what_was_printed_before_the_handover_survives_it(self):
        """execv discards Python's stdio buffers, and stdout is block-buffered
        whenever it is not a terminal. The verification verdict, a manifest
        regeneration and the commits a fast-forward pulled in are all printed before
        the exec, so a piped or logged update recorded none of them while a terminal
        showed them all. Run through a pipe, which is the case that lost them."""
        code = ('import sys; sys.path.insert(0, %r);'
                'from omctl.cli import replace_process;'
                'print("verified");'
                'replace_process("-c", ["print(\'installed\')"])' % str(ROOT / 'kit/lib'))
        out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True,
                             timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.split(), ['verified', 'installed'])

    def test_both_re_execs_go_through_the_flushing_one(self):
        """Not a style preference: a second raw execv is a second place for the
        evidence to disappear, and the pull restart is the one nobody watches."""
        self.assertNotIn('os.execv', (ROOT / 'kit/lib/om_kit.py').read_text())

    def test_the_installing_side_verifies_the_source_it_is_about_to_install(self):
        """The handover's check covers the code it exec'd, which is not the same
        bytes: a fast-forward replaces them, and a checkout run never handed over."""
        with patch.object(om_install, 'verified_source', return_value=False) as verified, \
             patch.object(om_install, 'unreviewed_changes', return_value=[]), \
             patch.object(om_install, 'pull_checkout', return_value=False), \
             patch.object(om_release, 'apply') as install, \
             patch('sys.stdout', new_callable=io.StringIO):
            with self.assertRaises(ValueError) as e:
                om_kit.update_main(['apply'], here=ROOT / 'kit')
        self.assertIn('nothing installed', str(e.exception))
        verified.assert_called_once()
        self.assertEqual(verified.call_args.args[0], ROOT, 'the source about to be installed is the one verified')
        install.assert_not_called()

    def test_a_plan_installs_nothing_and_so_verifies_nothing_twice(self):
        with patch.object(om_install, 'verified_source') as verified, \
             patch.object(om_release, 'apply') as install, \
             patch.object(om_release, 'plan') as planned, \
             patch.object(om_release, 'render_plan', return_value='plan'), \
             patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(om_kit.update_main(['plan'], here=ROOT / 'kit'), 0)
        verified.assert_not_called()
        install.assert_not_called()
        planned.assert_called_once()


class CheckoutBeforeHandoverTests(unittest.TestCase):
    """The installed tree decides the pull before anything from the checkout runs as root.

    Up to 2.20.0 the installed tree verified the checkout first and handed over, and only
    the checkout's own code then pulled, re-exec'd the new code unverified, and let it
    verify itself. A checkout that OS had itself dirtied died at the first
    verification with a manifest message, before the fetch. Now: refuse unreviewed changes,
    fetch and fast-forward on PULL, verify the tree that results, exec it with --no-pull.

    Mocked: every collaborator records the order it was reached in, and execv raises.
    """

    def setUp(self):
        self.enterContext(patch.object(om_kit, 'installed_release', return_value=dict(state='ok', version='5.0.630')))

    def run_update(self, argv, here=None, changes=(), pulled=False, verified=True):
        self.events = []

        def step(name, result):
            def called(*args, **kwargs):
                self.events.append((name, args, kwargs))
                return result
            return called

        def replaced(interpreter, exec_argv):
            self.events.append(('exec', (exec_argv,), {}))
            raise Replaced

        with patch.object(om_install, 'unreviewed_changes', side_effect=step('inspect', list(changes))), \
             patch.object(om_install, 'pull_checkout', side_effect=step('pull', pulled)), \
             patch.object(om_install, 'verified_source', side_effect=step('verify', verified)), \
             patch.object(om_kit.os, 'execv', replaced), \
             patch.object(om_release, 'apply', side_effect=step('install', 0)), \
             patch.dict(om_kit.os.environ, {'OM_KIT_SOURCE': str(ROOT)}), \
             patch('sys.stdout', new_callable=io.StringIO):
            try:
                return om_kit.update_main(list(argv), here=here or om_kit.INSTALLED)
            except Replaced:
                return None

    def names(self):
        return [name for name, _, _ in self.events]

    def exec_argv(self):
        return next(args[0] for name, args, _ in self.events if name == 'exec')

    def test_a_clean_checkout_is_pulled_then_verified_then_exec_d(self):
        self.run_update(['apply'])
        self.assertEqual(self.names(), ['inspect', 'pull', 'verify', 'exec'])
        pull = next(e for e in self.events if e[0] == 'pull')
        self.assertEqual(pull[1][0], ROOT, 'the canonical checkout is the one pulled')
        self.assertFalse(pull[2]['assume_yes'], 'PULL is asked unless --pull pre-answered it')
        self.assertIn('--no-pull', self.exec_argv(), 'the child must not fetch or ask a second time')

    def test_pull_pre_answers_only_the_fast_forward(self):
        self.run_update(['apply', '--pull'])
        pull = next(e for e in self.events if e[0] == 'pull')
        self.assertTrue(pull[2]['assume_yes'])
        self.assertIn('--no-pull', self.exec_argv()); self.assertNotIn('--pull', self.exec_argv())
        # And it never pre-answers a dirty checkout: the refusal comes before the pull.
        with self.assertRaises(model.Refused):
            self.run_update(['apply', '--pull'], changes=[' M kit/templates/toolchain.json'])
        self.assertEqual(self.names(), ['inspect'])

    def test_a_dirty_checkout_is_refused_before_any_fetch_and_left_as_it_is(self):
        """The live failure: a tracked toolchain.json OS had rewritten itself."""
        for changes in ([' M kit/templates/toolchain.json'], ['?? kit/lib/stray.py'],
                        ['!! kit/lib/local.env'], ['?? f%d' % n for n in range(8)]):
            with self.subTest(changes[0]):
                with self.assertRaises(model.Refused) as e:
                    self.run_update(['apply'], changes=changes)
                self.assertEqual(self.names(), ['inspect'], 'no pull, no verification, no exec')
                text = str(e.exception)
                self.assertIn(changes[0], text); self.assertIn('Nothing was pulled', text)
                if len(changes) > 5:
                    self.assertIn('3 more', text)

    def test_no_pull_skips_the_fetch_but_not_the_refusal(self):
        self.run_update(['apply', '--no-pull'])
        self.assertEqual(self.names(), ['inspect', 'verify', 'exec'])
        with self.assertRaises(model.Refused):
            self.run_update(['apply', '--no-pull'], changes=['?? x'])

    def test_a_tree_that_fails_verification_after_the_pull_is_never_exec_d(self):
        with self.assertRaises(ValueError):
            self.run_update(['apply'], pulled=True, verified=False)
        self.assertEqual(self.names(), ['inspect', 'pull', 'verify'])

    def test_a_plan_neither_inspects_nor_pulls(self):
        self.run_update(['plan'])
        self.assertEqual(self.names(), ['verify', 'exec'])

    def test_the_child_handed_no_pull_never_fetches_or_asks_again(self):
        self.assertEqual(self.run_update(['apply', '--no-pull'], here=ROOT / 'kit'), 0)
        self.assertEqual(self.names(), ['verify', 'install'])

    def test_a_direct_checkout_run_verifies_the_fast_forward_before_re_exec(self):
        """The recovery path and older installed kits still pull on the checkout side; the
        code a fast-forward brings in must be verified before it runs as root."""
        self.run_update(['apply'], here=ROOT / 'kit', pulled=True)
        self.assertEqual(self.names(), ['inspect', 'pull', 'verify', 'exec'])
        verify = next(e for e in self.events if e[0] == 'verify')
        self.assertIn('after the fast-forward', verify[1][1])
        self.assertIn('--no-pull', self.exec_argv())


class ReleaseArchiveSourceTests(unittest.TestCase):
    """A release archive has no history, only the manifest to compare."""

    def test_an_archive_copy_is_named_as_one_and_matches_by_manifest(self):
        import pathlib, tempfile
        with tempfile.TemporaryDirectory() as d, \
             patch('om_core.capture', return_value=(127, "env: 'git': No such file or directory")):
            root = pathlib.Path(d)
            (root / 'VERSION').write_text('2.21.2\n'); (root / 'SHA256SUMS').write_text('x\n')
            source = om_kit.source_state(root)
        self.assertEqual((source['kind'], source['clean'], source['tree']), ('archive', None, None))
        installed = {'state': 'ok', 'source_tree': 'b' * 40, 'manifest_digest': source['manifest_digest']}
        self.assertEqual(om_kit.relation(installed, source), 'matches-release-archive')
        self.assertEqual(om_kit.relation(dict(installed, manifest_digest='other'), source), 'unknown')
        self.assertEqual(om_release._source_grade(False, 'matches-release-archive'), 'CURRENT')

    def test_a_git_checkout_with_an_unanswered_status_keeps_its_old_name(self):
        source = {'state': 'ok', 'kind': 'git', 'clean': None, 'tree': None, 'manifest_digest': 'd'}
        self.assertEqual(om_kit.relation({'state': 'ok', 'manifest_digest': 'd'}, source),
                         'matches-worktree-unverified')


class UpdateCommandTests(unittest.TestCase):
    """The current update interface has one spelling for each supported action."""

    def dispatch(self, rest):
        with patch.object(cli, 'dispatch', return_value=0) as dispatch, \
             patch('sys.stderr', new_callable=io.StringIO) as err, \
             patch('sys.stdout', new_callable=io.StringIO):
            code = cli.public_dispatch(registry.by_path(('host', 'update', 'apply')), rest, model.Invocation(role=DEV))
        return code, dispatch, err.getvalue()

    def test_update_apply_runs_directly_without_a_plan_only_interception(self):
        code, dispatch, err = self.dispatch([])
        self.assertEqual(code, 0); dispatch.assert_called_once()
        self.assertEqual(dispatch.call_args.args[1], []); self.assertEqual(err, '')

    def test_removed_spellings_are_rejected_and_absent_from_help(self):
        page = cli.render_help(['host', 'update', 'apply'], DEV)
        self.assertNotIn('--packages', page); self.assertNotIn('update apply --apply', page)
        self.assertNotIn('--maintenance', page)
        for flag in ('--system', '--orca', '--all'):
            self.assertIn(flag, page)
        self.assertIn('never restarts Orca', page)
        self.assertNotIn('--apply', registry.HELP_OPTIONS[('host', 'update', 'apply')])
        self.assertNotIn('--packages', registry.OPTION_HELP)
        self.assertNotIn('--maintenance', registry.OPTION_HELP)
        for argv in (['apply', '--apply'], ['apply', '--packages'], ['plan', '--packages'],
                     ['apply', '--maintenance'], ['plan', '--maintenance']):
            with self.subTest(argv=argv):
                with self.assertRaises(SystemExit), patch('sys.stderr', new_callable=io.StringIO):
                    om_kit.update_parser().parse_args(argv)

    def test_release_tag_is_advertised_for_check_and_apply(self):
        path = ('host', 'update', 'apply')
        operations = cli.help_data(path, registry.by_path(path), DEV)['operations']
        flags = {op['when']['--check-only']: {o['name'].split()[0] for o in op['options']} for op in operations}
        self.assertEqual(flags['present'], {'--check-only', '--tag'})
        self.assertNotIn('--check-only', flags['omitted'])
        self.assertIn('--tag', flags['omitted'])
        self.assertIn('--commit', flags['omitted'])

    def test_update_apply_is_declared_mutating_without_a_gate(self):
        spec = registry.by_path(('host', 'update', 'apply'))
        self.assertTrue(spec.mutating); self.assertFalse(spec.apply); self.assertFalse(spec.drains_orca)
        self.assertNotIn(('host', 'update', 'apply'), registry.MUTATING_SIMPLE)
        op = registry.operation(spec, [])
        self.assertTrue(op['mutates']); self.assertFalse(op['gated'])
        # Self-gated mutations also include explicit secrets run child execution, and an Orca agent's own owner
        # request commands (PES #159): asking, notifying CE of Pod questions, retiring and acknowledging are each the
        # action itself, verified against the caller's Orca identity and idempotent by reference, with no plan step.
        # Historical retire-request has read-only plan/show; its explicit apply mutation requires the genuine
        # owner SSH principal and exact recorded expectations, rather than the registry's generic apply gate.
        self.assertEqual([s.path for s in registry.REGISTRY if s.mutating],
                         [('host', 'update', 'apply'), ('host', 'update', 'pins'),
                          ('tasks', 'roles', 'temporary'),
                          ('tasks', 'board', 'step', 'add'), ('tasks', 'board', 'step', 'done'),
                          ('tasks', 'board', 'step', 'drop'),
                          ('tasks', 'wake'),
                          ('tasks', 'operation', 'request'),
                          ('tasks', 'ask'), ('tasks', 'result'), ('tasks', 'afk'), ('tasks', 'resolve-request'),
                          ('tasks', 'retire-request'), ('tasks', 'acknowledge-request'), ('tasks', 'reply'),
                          ('tasks', 'start-ready'), ('tasks', 'resume-stopped'),
                          ('tasks', 'coordinators', 'resume-all'),
                          ('preview', 'apply'), ('secrets', 'run')])
        for path in (('host', 'update', 'apply'), ('preview', 'apply')):
            self.assertIn('preview with the matching plan command', ' '.join(registry.by_path(path).safety()))
        for path in (('tasks', 'ask'), ('secrets', 'run')):
            self.assertNotIn('plan command', ' '.join(registry.by_path(path).safety()), 'no such plan command exists')

    def test_activate_without_the_orca_part_is_refused_by_name(self):
        """--activate answers DRAINED, which only the Orca part asks. Accepting it with
        the release alone or --system would pre-answer a question nobody will put."""
        for argv in (['apply', '--activate'], ['apply', '--activate', '--system']):
            with self.subTest(argv=argv), patch.object(om_install, 'pull_checkout') as pulled:
                with self.assertRaises(model.Refused) as e:
                    om_kit.update_main(argv, here=ROOT / 'kit')
                self.assertIn('never restart Orca', str(e.exception))
                self.assertIn('--orca', str(e.exception))
                pulled.assert_not_called()

    def test_activate_with_the_orca_part_reaches_the_release(self):
        for scope in ('--orca', '--all'):
            with self.subTest(scope), patch.object(om_install, 'pull_checkout', return_value=False), \
                    patch.object(om_install, 'unreviewed_changes', return_value=[]), \
                    patch.object(om_install, 'verified_source', return_value=True), \
                    patch.object(om_release, 'apply', return_value=0) as install, \
                    patch('om_manage.authorize') as authorize, \
                    patch('sys.stdout', new_callable=io.StringIO):
                om_kit.update_main(['apply', scope, '--activate'], here=ROOT / 'kit')
            self.assertEqual(install.call_args.kwargs['scope'], om_kit.scope_of(self.parse(scope)))
            self.assertTrue(install.call_args.kwargs['activate'])
            authorize.assert_any_call('DRAINED')

    def test_dev_keeps_all_update_parts(self):
        import om_machine_update as mu
        self.assertEqual(mu.for_role(mu.ALL, DEV), mu.ALL)

    def parse(self, *argv):
        return om_kit.update_parser().parse_args(['apply', *argv])

    def test_the_scope_is_one_frozen_selection(self):
        import om_machine_update as mu
        cases = {(): frozenset(), ('--system',): {mu.SYSTEM}, ('--orca',): {mu.ORCA},
                 ('--all',): mu.ALL, ('--system', '--orca'): mu.ALL, ('--all', '--system'): mu.ALL}
        for flags, expected in cases.items():
            with self.subTest(flags):
                scope = om_kit.scope_of(self.parse(*flags))
                self.assertIsInstance(scope, frozenset)
                self.assertEqual(scope, expected)

    def test_json_apply_is_refused(self):
        with self.assertRaises(model.Refused):
            om_kit.update_main(['apply', '--json'], here=ROOT / 'kit')

    def test_the_relaunch_uses_only_current_spellings(self):
        a = om_kit.update_parser().parse_args(['apply', '--system', '--yes', '--pull'])
        argv = om_kit.relaunch_argv(a, no_pull=True)
        self.assertNotIn('--apply', argv); self.assertNotIn('--packages', argv)
        self.assertNotIn('--maintenance', argv)
        self.assertEqual(argv, ['host', 'update', 'apply', '--system', '--yes', '--no-pull'])

    def test_plan_json_is_an_enveloped_schema_1_model(self):
        with patch.object(om_release, 'plan') as planned, patch('sys.stdout', new_callable=io.StringIO) as out:
            planned.return_value.as_dict.return_value = {'schema': 1, 'mode': 'release'}
            om_kit.update_main(['plan', '--json'], here=ROOT / 'kit')
        d = json.loads(out.getvalue())
        self.assertEqual((d['command'], d['data']['schema']), ('update plan', 1))


class ResumeOwedHandoverTests(unittest.TestCase):
    """The hand command `host orca resume-owed`: a plan changes nothing, and apply settles what is still owed."""

    def test_resume_owed_plans_without_apply_and_settles_owed_recovery_with_it(self):
        import contextlib
        import om_orca
        import om_orca_resume
        import om_orca_window
        with patch.object(om_orca, 'require_host'), patch.object(om_orca, 'management', contextlib.nullcontext), \
                patch.object(om_orca_window, 'ready_owed') as owed, \
                patch.object(om_orca_window, '_service', return_value={'InvocationID': '1' * 32}), \
                patch('om_orca_restart.record_pass'), \
                patch.object(om_orca_resume, 'settlement', return_value=([], [])) as settle_call, \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(om_orca.main(['resume-owed']), 0)
            owed.assert_not_called()
            settle_call.assert_not_called()
            self.assertIn('PLAN ONLY', out.getvalue())
            self.assertIn('sealed maintenance windows', out.getvalue())
            self.assertIn('Captured seats stay held for manual recovery', out.getvalue())
            self.assertNotIn('role lifecycle', out.getvalue())
            self.assertEqual(om_orca.main(['resume-owed', 'apply']), 0)
            owed.assert_called_once_with()
            self.assertEqual(settle_call.call_count, 1)
            self.assertTrue(settle_call.call_args.kwargs.get('settle'))

    def test_detached_resume_owed_waits_for_the_management_lock(self):
        from contextlib import nullcontext

        import om_orca
        import om_orca_resume
        import om_orca_update
        import om_release_jobs

        with (patch.dict('os.environ', {'OM_DETACHED_RELEASE': '1'}),
              patch.object(om_orca.os, 'geteuid', return_value=0),
              patch.object(om_orca, 'require_host'),
              patch.object(om_orca, 'management', side_effect=AssertionError('detached recovery used the short wait')),
              patch.object(om_release_jobs, '_management_holder', return_value=None),
              patch.object(om_orca_update, 'management',
                           side_effect=[om_release_jobs.core.LockBusy('busy'), nullcontext()]) as acquire,
              patch('om_hold.assert_no_hold'),
              patch('om_orca_window.ready_owed') as owed,
              patch('om_orca_window._service', return_value={'InvocationID': '1' * 32}),
              patch('om_orca_restart.record_pass'),
              patch.object(om_orca_resume, 'resume_boot_owed', return_value={}),
              patch.object(om_orca_resume, 'settlement', return_value=([], []))):
            self.assertEqual(om_orca.main(['resume-owed', 'apply']), 0)
        self.assertEqual([call.kwargs['timeout'] for call in acquire.call_args_list], [60, 60])
        owed.assert_called_once_with()

    def test_resume_owed_fails_while_any_role_stays_owed_or_its_record_is_unreadable(self):
        # Review a1.2: settle_start swallows a refused recovery (Hold/OSError) and returns False; the command must not
        # report success over debt it did not settle.
        import contextlib
        import om_orca
        import om_orca_resume
        import om_orca_window
        with patch.object(om_orca, 'require_host'), patch.object(om_orca, 'management', contextlib.nullcontext), \
                patch.object(om_orca_window, 'ready_owed', return_value=False), \
                patch.object(om_orca_window, '_service', return_value={'InvocationID': '1' * 32}), \
                patch('om_orca_restart.record_pass'), \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            with patch.object(om_orca_resume, 'settlement',
                              return_value=([('Lead', 'cmd-lead'), ('Director', 'cmd-director')], [])):
                self.assertEqual(om_orca.main(['resume-owed', 'apply']), 1)
            self.assertIn('NOT RESUMED: 2 role sessions are not settled:\n  Lead: cmd-lead\n  Director: cmd-director',
                          out.getvalue())
            with patch.object(om_orca_resume, 'settlement', side_effect=om_orca_resume.Hold('record_invalid')), \
                    self.assertRaises(om_orca_resume.Hold):
                om_orca.main(['resume-owed', 'apply'])

            def partial_write(*, settle=False, settled=None, **_kwargs):
                self.assertTrue(settle)
                settled.append({'id': 'win-111111111111', 'superseded_by': 'win-222222222222',
                                'path': '/tmp/win-111111111111.settled.json'})
                raise OSError('disk full on second write')

            with patch.object(om_orca_resume, 'settlement', side_effect=partial_write), \
                    patch('sys.stdout', new_callable=io.StringIO) as partial_out:
                with self.assertRaisesRegex(OSError, 'disk full'):
                    om_orca.main(['resume-owed', 'apply'])
            self.assertIn(
                'Settled closed Orca window win-111111111111 (superseded by win-222222222222; '
                'record: /tmp/win-111111111111.settled.json).',
                partial_out.getvalue(),
            )

class StageDUpdateFenceTests(unittest.TestCase):
    """om_kit.update_main, om_release, and om_machine_update Maintenance hold fence regressions."""

    def _hold_path(self):
        import om_hold as stage_d
        return stage_d.HOLD_ROOT / 'var/lib/om-hold/hold'

    def test_update_main_refuses_apply_on_dev_but_keeps_plan_working(self):
        import os
        from unittest.mock import Mock
        import om_hold as stage_d
        import om_machine_update as mu
        import om_release as rel

        hold = self._hold_path()
        for label, create in (
            ('present', lambda: hold.write_text('{"phase":"hold"}\n')),
            ('corrupt', lambda: hold.write_bytes(b'\x00bad')),
            ('symlink', lambda: hold.symlink_to(hold.parent / 'missing')),
        ):
            with self.subTest(case=label):
                if os.path.lexists(hold):
                    hold.unlink()
                create()
                with patch('omctl.cli.detect_role', return_value='dev'), \
                        patch.object(om_kit, 'prepare_checkout') as prep, \
                        patch.object(om_kit, 'handover_root') as handover, \
                        patch.object(om_kit, 'reexec_to_checkout') as reexec, \
                        patch.object(mu, 'apply_tools') as apply_tools, \
                        patch.object(rel, 'apply') as rel_apply:
                    with self.assertRaises(stage_d.StageDHoldError):
                        om_kit.update_main(['apply'], here=om_kit.INSTALLED)
                    with self.assertRaises(stage_d.StageDHoldError):
                        om_kit.update_main(['apply', '--only', 'claude'], here=om_kit.INSTALLED)
                prep.assert_not_called()
                handover.assert_not_called()
                reexec.assert_not_called()
                apply_tools.assert_not_called()
                rel_apply.assert_not_called()

        # Plan stays readable on dev while held.
        with patch('omctl.cli.detect_role', return_value='dev'), \
                patch.object(rel, 'plan', return_value=Mock(as_dict=lambda: {'ok': True})) as plan_fn, \
                patch.object(rel, 'render_plan', return_value='PLAN'), \
                patch('builtins.print'):
            self.assertEqual(om_kit.update_main(['plan'], here=pathlib.Path('/tmp/checkout/kit')), 0)
        plan_fn.assert_called_once()

    def test_update_main_and_release_apply_refuse_when_hold_appears_before_verify_or_promote(self):
        import contextlib
        from unittest.mock import Mock
        import om_hold as stage_d
        import om_release as rel

        hold = self._hold_path()
        # Hold appears during prepare_checkout before verified_source.
        def publish_on_pull(*_a, **_kw):
            hold.write_text('late')
            return False

        with patch('omctl.cli.detect_role', return_value='dev'), \
                patch.object(om_kit, 'prepare_checkout', side_effect=publish_on_pull), \
                patch('om_install.verified_source') as verify, \
                patch.object(rel, 'apply') as rel_apply:
            with self.assertRaises(stage_d.StageDHoldError):
                om_kit.update_main(['apply'], here=pathlib.Path('/tmp/checkout/kit'))
        verify.assert_not_called()
        rel_apply.assert_not_called()

        # om_release.apply refuses early when held and refuses before promote if hold appears after lock.
        with patch.object(rel, 'require_host'), patch.object(rel.inst, 'owner_and_mount') as mount, \
                patch.object(rel, 'transaction_lock') as lock_fn:
            with self.assertRaises(stage_d.StageDHoldError):
                rel.apply('dev')
        mount.assert_not_called()
        lock_fn.assert_not_called()

        hold.unlink()
        from dataclasses import asdict
        with tempfile.TemporaryDirectory() as td:
            record_path = pathlib.Path(td) / 'release-update-status.json'
            prior = rel.Transaction(
                id='prev-failed-tx', role='dev', started_at='2026-11-28T00:00:00+00:00',
                status='failed', phase='promote-source', from_version='5.0.34', to_version='5.0.35',
                changes={'SOURCE': ['lib/om_kit.py'], 'RUNTIME_POLICY': ['bin/orca-serve-start']},
                error={'type': 'ValueError', 'detail': 'prior failure'},
            )
            prior.save(record_path)

            def make_plan(*, blocking_fn=None, resume_of=None):
                return Mock(
                    from_version='5.0.34', to_version='5.0.35', source_sha='a' * 40, resume_of=resume_of,
                    changes=[], findings=[], maintenance=None, policy={'state': 'CURRENT'}, orca_active=False,
                    by_class=lambda _c: [], blocking=blocking_fn or (lambda: []), required_capabilities=lambda: [],
                )

            # 1. Hold published during plan() refuses BEFORE tx.begin, preserving the prior persisted record untouched.
            def publish_on_plan(*_a, **_kw):
                hold.write_text('mid-plan')
                return make_plan(resume_of='prev-failed-tx')

            with patch.object(rel, 'RECORD', record_path), \
                    patch.object(rel, 'require_host'), patch.object(rel.inst, 'owner_and_mount'), \
                    patch.object(rel, 'transaction_lock', return_value=contextlib.nullcontext()), \
                    patch('om_orca_update.incomplete', return_value=False), \
                    patch('om_orca_update.lifecycle_guard'), \
                    patch.object(rel.lane, 'INSTALL_LANE_ENABLED', False), \
                    patch.object(rel, 'retired_preflight'), \
                    patch.object(rel, 'plan', side_effect=publish_on_plan), \
                    patch.object(rel, 'render_plan', return_value='PLAN'), \
                    patch.object(rel, 'echo'), \
                    patch.object(rel.lane, 'prepare') as lane_prep, \
                    patch.object(rel.inst, 'sync_source') as sync_src, \
                    patch.object(rel.inst, 'sync_release_identity') as sync_id, \
                    patch.object(rel, 'browser_controller_restarts') as ctl_restart:
                with self.assertRaises(stage_d.StageDHoldError):
                    rel.apply('dev')
            lane_prep.assert_not_called()
            sync_src.assert_not_called()
            sync_id.assert_not_called()
            ctl_restart.assert_not_called()
            kept = rel.Transaction.load(record_path)
            self.assertEqual(kept.id, 'prev-failed-tx')
            self.assertEqual(kept.status, 'failed')
            self.assertEqual(kept.changes, {'SOURCE': ['lib/om_kit.py'], 'RUNTIME_POLICY': ['bin/orca-serve-start']})

            # 2. Hold published AFTER tx.begin (during contract-preflight) persists failed + reason + resume chain
            #    and runs no post-effect browser_controller_restarts().
            hold.unlink()

            def publish_during_preflight():
                hold.write_text('mid-preflight')
                return []

            late_plan = make_plan(blocking_fn=publish_during_preflight, resume_of='prev-failed-tx')
            with patch.object(rel, 'RECORD', record_path), \
                    patch.object(rel, 'require_host'), patch.object(rel.inst, 'owner_and_mount'), \
                    patch.object(rel, 'transaction_lock', return_value=contextlib.nullcontext()), \
                    patch('om_orca_update.incomplete', return_value=False), \
                    patch('om_orca_update.lifecycle_guard'), \
                    patch.object(rel.lane, 'INSTALL_LANE_ENABLED', False), \
                    patch.object(rel, 'retired_preflight'), \
                    patch.object(rel, '_relay_preflight', return_value={
                        'before': None, 'changed': False, 'uncertain': True, 'fence': None,
                    }), \
                    patch.object(rel, 'plan', return_value=late_plan), \
                    patch.object(rel, 'render_plan', return_value='PLAN'), \
                    patch.object(rel, 'echo'), \
                    patch.object(rel.lane, 'prepare') as lane_prep, \
                    patch.object(rel.inst, 'sync_source') as sync_src, \
                    patch.object(rel.inst, 'sync_release_identity') as sync_id, \
                    patch.object(rel, 'browser_controller_restarts') as ctl_restart:
                with self.assertRaises(stage_d.StageDHoldError):
                    rel.apply('dev')
            lane_prep.assert_not_called()
            sync_src.assert_not_called()
            sync_id.assert_not_called()
            ctl_restart.assert_not_called()
            saved = rel.Transaction.load(record_path)
            self.assertIsNotNone(saved)
            self.assertEqual(saved.status, 'failed')
            self.assertEqual(saved.resume_of, 'prev-failed-tx')
            self.assertEqual(saved.to_version, '5.0.35')
            self.assertEqual(saved.error['type'], 'StageDHoldError')
            self.assertIn('release.promote', saved.error['detail'])
            self.assertIn('Maintenance hold', rel.transaction_reason(asdict(saved)))
            self.assertEqual(saved.changes['SOURCE'], ['lib/om_kit.py'])
            self.assertEqual(saved.changes['RUNTIME_POLICY'], ['bin/orca-serve-start'])

        # om_release.recovery also refuses on dev when held.
        with patch.object(rel, 'require_host'), patch.object(rel.inst, 'sync_source') as rec_sync:
            with self.assertRaises(stage_d.StageDHoldError):
                rel.recovery('dev')
        rec_sync.assert_not_called()

    def test_machine_update_direct_paths_refuse_when_held(self):
        import om_hold as stage_d
        import om_machine_update as mu

        hold = self._hold_path()
        hold.write_text('hold')
        kit = pathlib.Path('/tmp/fake-kit')
        with patch.object(mu, 'run') as run_fn, patch.object(mu, 'record_phase') as phase_fn:
            with self.assertRaises(stage_d.StageDHoldError):
                mu.apply(kit, 'dev', {}, frozenset({mu.SYSTEM}))
            with self.assertRaises(stage_d.StageDHoldError):
                mu.apply_tools(kit, 'dev', frozenset({'claude'}))
            with self.assertRaises(stage_d.StageDHoldError):
                mu.apply_missing(kit, 'dev')
            with self.assertRaises(stage_d.StageDHoldError):
                mu.governed_boundary()
        run_fn.assert_not_called()
        phase_fn.assert_not_called()

        # Hold appearing between early check and pacman in apply_missing blocks pacman.
        hold.unlink()
        found = {'packages': ['ripgrep'], 'targets': ['ripgrep 1.0'], 'package_blocked': None,
                 'tools': [], 'conflicts': [], 'not_inspectable': []}

        def publish_on_confirm(*_a, **_kw):
            hold.write_text('late')

        with patch.object(mu, 'missing_components', return_value=found), \
                patch('om_network.query', return_value={'healthy': True}), \
                patch.object(mu, 'confirm', side_effect=publish_on_confirm), \
                patch.object(mu, 'run') as run_fn:
            with self.assertRaises(stage_d.StageDHoldError):
                mu.apply_missing(kit, 'dev')
        run_fn.assert_not_called()


class DetachedInstallTests(unittest.TestCase):
    commit = 'd' * 40

    def setUp(self):
        import os
        import om_release_jobs as jobs

        self.jobs = jobs
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(jobs.core, 'VAR', self.root))
        self.enterContext(patch.object(jobs.core, 'uidgid', return_value=(os.getuid(), os.getgid())))
        self.enterContext(patch.object(os, 'chown'))
        self.enterContext(patch.object(os, 'geteuid', return_value=0))
        self.enterContext(patch.object(cli, 'detect_role', return_value=DEV))

    def launch(self):
        with (patch.object(self.jobs, '_active', return_value=False),
              patch.object(self.jobs.subprocess, 'run', return_value=SimpleNamespace(returncode=0))):
            result = self.jobs.start('install', self.commit, 'run_lead')
        return result['job']

    def test_archived_install_worker_gets_the_bounded_wait_through_the_legacy_transaction_lock(self):
        from contextlib import nullcontext

        import om_orca_update

        job = self.launch()
        archive = self.jobs._record('install', job['id']).with_suffix('.pyz')
        self.assertTrue(archive.is_file())
        argv = [str(archive), 'run', 'install', job['id'], job['run']]
        with (patch('sys.argv', argv),
              patch.object(self.jobs, '_management_holder', return_value=None),
              patch.object(om_orca_update, 'lock',
                           side_effect=[self.jobs.core.LockBusy('busy'), nullcontext()]) as acquire):
            # The first release runs the previous worker archive, whose transaction_lock
            # calls the newly installed management() without a timeout.
            with om_release.transaction_lock('dev'):
                self.assertEqual(om_orca_update._MANAGEMENT_DEPTH, 1)
        self.assertEqual([call.kwargs['timeout'] for call in acquire.call_args_list], [60, 60])

    def test_install_waits_at_the_management_lock_before_starting(self):
        import contextlib
        import om_orca_update

        events = []

        @contextlib.contextmanager
        def management(*, timeout):
            events.append(timeout)
            if len(events) == 1:
                raise self.jobs.core.LockBusy('busy')
            events.append('acquired')
            yield
            events.append('released')

        with (patch.object(om_orca_update, 'management', management),
              patch.object(self.jobs, '_management_holder', return_value=None)):
            with self.jobs.install_lock():
                events.append('install')
        self.assertEqual(events, [60, 60, 'acquired', 'install', 'released'])

    def test_management_lock_timeout_has_a_fixed_budget_and_reports_the_holder(self):
        import om_orca_update

        holder = (699188, '42', 'om-monitor.service', 'om-monitor sweep')
        with (patch.object(om_orca_update, 'management', side_effect=self.jobs.core.LockBusy('busy')) as take,
              patch.object(self.jobs, '_management_holder', return_value=holder),
              patch.object(self.jobs.time, 'monotonic', side_effect=[0, 600])):
            install = Mock()
            with self.assertRaisesRegex(self.jobs.InstallLockBusy,
                                        r'om-monitor.service.*PID 699188.*om-monitor sweep.*600s'):
                with self.jobs.install_lock():
                    install()
        self.assertEqual([call.kwargs['timeout'] for call in take.call_args_list], [60] * 10)
        install.assert_not_called()

    def test_detached_protected_update_reports_lock_failure_before_release_apply(self):
        with (patch.dict('os.environ', {'OM_DETACHED_RELEASE': '1'}),
              patch('om_install.verified_source', return_value=True),
              patch('om_hold.assert_no_hold'),
              patch('om_release.apply') as apply,
              patch('om_orca_update.management', side_effect=self.jobs.core.LockBusy('busy')),
              patch.object(self.jobs, '_management_holder', return_value=None),
              patch('sys.stderr', new_callable=io.StringIO) as stderr):
            code = om_kit.update_main(['apply', '--no-pull', '--commit', self.commit, '--yes'], here=self.root)
        self.assertEqual(code, self.jobs.InstallLockBusy.exit_code)
        self.assertIn('holds /run/om-orca-management.lock after ten minutes', stderr.getvalue())
        apply.assert_not_called()

    def test_stale_retry_base_is_rejected_under_the_lock_before_install_or_resume(self):
        from contextlib import nullcontext

        install = Mock()
        with (patch('om_orca_update.management', return_value=nullcontext()),
              patch.object(self.jobs, '_management_holder', return_value=None),
              patch.object(self.jobs, 'clean_install_base', return_value='b' * 64)):
            with self.assertRaisesRegex(self.jobs.TransactionChanged, 'changed before'):
                with self.jobs.install_lock('a' * 64):
                    install()
        install.assert_not_called()

    def test_holder_diagnostics_match_the_flock_inode_and_recognize_monitor_sweep(self):
        from os import major, minor

        lock = self.root / 'lock'
        lock.touch()
        info = lock.stat()
        inode = f'{major(info.st_dev):02x}:{minor(info.st_dev):02x}:{info.st_ino}'
        proc = self.root / 'proc'
        pid = proc / '699188'
        pid.mkdir(parents=True)
        (proc / 'locks').write_text(f'4: -> FLOCK ADVISORY WRITE 8 {inode} 0 EOF\n'
                                    f'5: FLOCK ADVISORY WRITE 699188 {inode} 0 EOF\n')
        (pid / 'stat').write_text('699188 (python) S ' + ' '.join(['1'] * 18 + ['42']))
        (pid / 'cgroup').write_text('0::/system.slice/om-monitor.service\n')
        (pid / 'comm').write_text('python3\n')
        (pid / 'cmdline').write_bytes(b'/usr/bin/python3\0-I\0/usr/local/lib/om/bin/om-monitor\0sweep\0')
        self.assertEqual(self.jobs._management_holder(lock, proc=proc),
                         (699188, '42', 'om-monitor.service', 'om-monitor sweep'))

    def test_pre_install_lock_failure_relaunches_with_an_unchanged_base(self):
        import os

        base = 'a' * 64
        job = self.launch()
        args = ['apply', '--no-pull', '--commit', self.commit, '--yes']

        def child(argv, *, env, **kwargs):
            with patch.dict(os.environ, env, clear=True):
                code = om_kit.update_main(args, here=self.root)
            return subprocess.CompletedProcess(argv, code)

        with (patch.object(self.jobs, '_installed_transaction', return_value=None),
              patch.object(self.jobs, 'clean_install_base', return_value=base),
              patch.object(self.jobs.subprocess, 'run', side_effect=child),
              patch('om_install.verified_source', return_value=True),
              patch('om_hold.assert_no_hold'),
              patch('om_orca_update.management', side_effect=self.jobs.core.LockBusy('busy')),
              patch.object(self.jobs, '_management_holder', return_value=None),
              patch.object(self.jobs, '_active', return_value=job['id']) as active,
              patch.object(self.jobs, '_submit', side_effect=lambda row, *args, **kwargs: {'ok': True, 'job': row}) as submit):
            self.assertEqual(self.jobs._run(job), self.jobs.InstallLockBusy.exit_code)
            record = self.jobs._record('install', job['id'])
            failed = record.read_bytes()
            self.assertEqual(json.loads(failed)['state'], 'failed')
            submit.assert_not_called()
            self.assertFalse(self.jobs.start('install', self.commit, 'run_lead')['ok'])
            active.return_value = None
            retry = self.jobs.start('install', self.commit, 'run_lead')['job']
            self.assertNotEqual(retry['id'], job['id'])
            self.assertFalse(retry.get('resumes'))
            self.assertEqual(retry['expected_base'], base)
            self.assertEqual(record.read_bytes(), failed)
            self.assertEqual(self.jobs.start('install', self.commit, 'run_lead')['job']['id'], retry['id'])

    def test_busy_install_does_not_queue_a_retry_against_a_changed_base(self):
        job = self.launch()
        self.jobs._save(job, state='running', step='install')
        with (patch.object(self.jobs, '_active', return_value=job['id']),
              patch.object(self.jobs, 'clean_install_base', return_value='b' * 64)):
            self.assertFalse(self.jobs.queue_install_relaunch(self.commit, job['id'], 'a' * 64))
        self.assertEqual(self.jobs._jobs('install'), [job])

    def test_other_install_failures_do_not_relaunch_from_an_unchanged_release(self):
        job = self.launch()
        with (patch.object(self.jobs, '_installed_transaction', return_value=None),
              patch.object(self.jobs, 'clean_install_base', return_value='a' * 64),
              patch.object(self.jobs, '_execute', return_value=2),
              patch.object(self.jobs, '_active', return_value=None),
              patch.object(self.jobs, '_submit', side_effect=lambda row, *args, **kwargs: {'ok': True, 'job': row})):
            self.assertEqual(self.jobs._run(job), 2)
            self.assertEqual(self.jobs.start('install', self.commit, 'run_lead')['job']['id'], job['id'])

    def test_sudo_install_requires_the_recorded_leads_run_and_process(self):
        route = {'agent': 'claude'}
        lead = {'state': 'running', 'host': 'local', 'terminal': 'term_lead', 'run': 'run_lead',
                'worktree': '/lead', 'incarnation': 'current', 'effective_route': route}
        sender = {'worktreePath': '/lead', 'incarnationId': 'current', 'agentIdentity': 'claude'}
        owner = self.jobs.core.uidgid()[0]
        with (patch.object(self.jobs.os, 'getppid', return_value=43),
              patch('om_roles_thin.process_stat', return_value={'uid': owner}),
              patch('om_roles_thin._read_bounded_nul_words',
                    return_value=['ORCA_TERMINAL_HANDLE=term_lead', 'ORCA_PANE_KEY=tab:leaf']),
              patch('om_owner_requests.caller_facts', return_value={'who': {'kind': 'orca-question'}, 'nnp': False}),
              patch('om_owner_requests.verify_sender', return_value=sender),
              patch('om_owner_requests.answer_run', side_effect=['run_other', 'run_lead']),
              patch('om_admin_store.Store'), patch('om_roles_thin.RoleRecords') as records,
              patch('om_roles_thin.admitted_route', return_value=route),
              patch('om_admin_callers._verified_standing_caller') as ancestry):
            records.return_value.get.return_value = lead
            with self.assertRaisesRegex(ValueError, 'live lead with a bound Orca Run'):
                self.jobs.sudo_lead_run()
            ancestry.assert_not_called()
            self.assertEqual(self.jobs.sudo_lead_run(), 'run_lead')
            ancestry.assert_called_once_with(lead, peer_pid=43, pane='tab:leaf')

    def test_root_install_cli_launches_system_unit_through_installed_entry(self):
        with (patch.object(self.jobs, 'sudo_lead_run', return_value='run_lead'),
              patch.object(self.jobs, '_active', return_value=False),
              patch.object(self.jobs.subprocess, 'run', return_value=SimpleNamespace(returncode=0)) as launch,
              patch.object(om_kit, 'prepare_checkout') as prepare):
            args = ['--no-pull', '--commit', self.commit, '--yes', '--detach']
            self.assertEqual(cli.run(['host', 'update', 'apply', *args]), 3)
            with patch.object(cli, 'KIT', om_kit.INSTALLED):
                self.assertEqual(cli.run(['host', 'update', 'apply', *args]), 0)
                self.assertEqual(cli.run(['host', 'update', 'apply', *args, '--activate', '--orca']), 3)
        self.assertNotIn('--user', launch.call_args.args[0])
        job = self.jobs._jobs('install')[0]
        snapshot = self.jobs._record('install', job['id']).with_suffix('.pyz')
        with zipfile.ZipFile(snapshot) as bundle:
            self.assertEqual(bundle.read('__main__.py'), pathlib.Path(self.jobs.__file__).read_bytes())
        script = ('import sys; sys.path.insert(0, sys.argv[1]); '
                  'import om_core, om_redact, om_admin_fam_pod; '
                  'assert all(m.__file__.startswith(sys.argv[1]) for m in (om_core, om_redact, om_admin_fam_pod))')
        subprocess.run([sys.executable, '-IB', '-c', script, str(snapshot)], check=True)
        self.assertTrue(any(str(snapshot) in word and 'ExecStopPost' in word for word in launch.call_args.args[0]))
        prepare.assert_not_called()

    def test_first_install_receipts_are_owner_readable_under_the_orca_umask(self):
        import os
        import stat

        umask = os.umask(0o077)
        try:
            job = self.launch()
        finally:
            os.umask(umask)
        log = pathlib.Path(job['log'])
        self.assertEqual(stat.S_IMODE(log.parent.parent.stat().st_mode), 0o750)
        self.assertEqual(stat.S_IMODE(log.parent.stat().st_mode), 0o2750)
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o640)

    def test_controller_hold_sends_retry_without_reinstalling_on_explicit_retry(self):
        from om_browser_instances import MAIN

        job = self.launch()
        before = {'id': 'a' * 32, 'to_version': '5.0.406', 'services': {MAIN.unit('-controller'):
                  {'state': 'deferred', 'detail': 'the controller is busy'}}}
        after = {**before, 'services': {MAIN.unit('-controller'): {'state': 'restarted'}}}
        commands = []
        def execute(_job, step, argv, **kwargs):
            commands.append(step)
            return 0

        def projects(job):
            return execute(job, 'projects check', [])

        def restart(job):
            self.assertEqual(job['transaction'], before['id'])
            self.assertEqual(job['controller_units'], [MAIN.unit('-controller')])

        # Replaying the completed retry also reads back its pinned transaction.
        with (patch.object(self.jobs, '_installed_transaction', side_effect=[None, before, before, after, after, after]),
              patch.object(self.jobs, '_execute', side_effect=execute),
              patch.object(self.jobs, '_check_projects', side_effect=projects),
              patch.object(self.jobs, '_retry_controllers', side_effect=restart) as controllers,
              patch.object(self.jobs, '_check_capabilities', return_value=0) as capabilities,
              patch('om_admin_fam_pod.send_to_run', return_value={'message': 'msg_held'}) as mail,
              patch.object(self.jobs, '_active', return_value=False),
              patch.object(self.jobs.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0))):
            self.assertEqual(self.jobs._run(job), 1)
            self.jobs._finish(job)
            self.assertIn('--resume-job ' + job['id'], mail.call_args.args[3])
            self.assertIn('held at om-browser-controller.service restart', mail.call_args.args[3])
            again = self.jobs.start('install', self.commit, 'run_lead', retry=job['id'])
            self.assertEqual(self.jobs._run(again['job']), 0)
            replay = self.jobs.start('install', self.commit, 'run_lead', retry=job['id'])
            self.assertEqual(replay['job']['id'], again['job']['id'])
        self.assertEqual(commands, ['install', 'projects check'])
        controllers.assert_called_once()
        capabilities.assert_called_once()

    def test_confirmation_holds_stop_before_followup_checks(self):
        job = self.launch()
        for phrase in ('REPLACE', 'DRAINED'):
            with self.subTest(phrase=phrase):
                import om_manage

                with patch.dict('os.environ', {'OM_DETACHED_RELEASE': '1'}):
                    with self.assertRaisesRegex(ValueError, 'Detached release requires ' + phrase):
                        om_manage.offer('Requires review', phrase)
                    with self.assertRaisesRegex(ValueError, 'Detached release requires ' + phrase):
                        om_manage.confirm('Requires review', phrase)
                pathlib.Path(job['log']).write_text('other diagnostics\n' * 200)
                self.jobs._install_failure(job, om_manage.DetachedConfirmationRequired.exit_codes[phrase])
                self.assertEqual((job['state'], job['step']), ('held', phrase))

    def test_hermes_pending_stops_projects_and_capabilities(self):
        from om_browser_instances import MAIN

        job = self.launch()
        controller = MAIN.unit('-controller')
        receipt = {'id': 'a' * 32, 'to_version': '5.0.406', 'hermes': {'pending': True},
                   'services': {controller: {'state': 'deferred'}}}
        with (patch.object(self.jobs, '_installed_transaction', return_value=receipt),
              patch.object(self.jobs, '_execute') as step,
              patch.object(self.jobs, '_check_capabilities') as capabilities):
            self.assertEqual(self.jobs._run(job), 1)
        step.assert_not_called()
        capabilities.assert_not_called()
        self.assertEqual((job['state'], job['step']), ('held', 'Hermes activation'))
        self.assertEqual(job['controller_units'], [controller])
        self.assertIn(job['id'], job['retry'])
        resumed = {**job, 'resumes': job['id']}
        clear = {**receipt, 'services': {controller: {'state': 'restarted'}}}
        with (patch.object(self.jobs, '_installed_transaction', side_effect=[receipt, clear, clear]),
              patch.object(self.jobs, '_hermes_activation_verified', return_value=True),
              patch.object(self.jobs, '_retry_controllers') as restart,
              patch.object(self.jobs, '_check_capabilities', return_value=0),
              patch.object(self.jobs, '_check_projects', return_value=0) as projects):
            self.assertEqual(self.jobs._install(resumed), 0)
        restart.assert_called_once()
        projects.assert_called_once_with(resumed)

    def test_install_without_hermes_input_change_passes_and_reports_hermes_unchanged(self):
        import contextlib
        import io
        import om_hermes_paths as hp
        import om_hermes_update as upd
        import om_kit
        import om_release

        job = self.launch()
        non_hermes_diff = [
            'lib/om_monitor.py', 'lib/om_work/board.py', 'lib/omctl/registry.py',
            'docs/run/ADMIN.md', 'docs/agents/ROLES.md', 'docs/agents/HERMES.md',
        ]
        with (patch.object(om_kit, 'INSTALLED', ROOT / 'kit'),
              patch.object(upd, 'stage', return_value={'state': 'current', 'pending': False,
                                                       'identity': 'v1.0.6+bfc3c81caa28',
                                                       'detail': 'installed release matches the reviewed pin'}),
              patch.object(upd, 'account', return_value=None),
              patch.object(upd, 'running', return_value={'state': 'active', 'identity': 'v1.0.6+bfc3c81caa28'}),
              patch.object(hp, 'MANAGED', self.root / 'missing-managed.yaml')):
            hermes = om_release.stage_hermes(non_hermes_diff)
        self.assertFalse(hermes['pending'])
        receipt = {'id': 'a' * 32, 'to_version': '5.0.567', 'hermes': hermes, 'services': {}}
        buf = io.StringIO()
        with (contextlib.redirect_stdout(buf),
              patch.object(self.jobs, '_installed_transaction', return_value=receipt),
              patch.object(self.jobs, '_check_projects', return_value=0) as projects,
              patch.object(self.jobs, '_check_capabilities', return_value=0) as capabilities):
            self.assertEqual(self.jobs._install(job), 0)
        self.assertIn('Hermes unchanged.', buf.getvalue())
        self.assertNotIn('HERMES ACTIVATION PENDING', buf.getvalue())
        projects.assert_called_once_with(job)
        capabilities.assert_called_once_with(job)

    def test_install_with_hermes_input_change_still_holds_for_hermes_activation(self):
        import contextlib
        import io
        import om_hermes_paths as hp
        import om_hermes_update as upd
        import om_kit
        import om_release

        job = self.launch()
        hermes_diff = ['templates/hermes-seed/skills/ce-operator/SKILL.md']
        with (patch.object(om_kit, 'INSTALLED', ROOT / 'kit'),
              patch.object(upd, 'stage', return_value={'state': 'current', 'pending': False,
                                                       'identity': 'v1.0.6+bfc3c81caa28',
                                                       'detail': 'installed release matches the reviewed pin'}),
              patch.object(upd, 'account', return_value=None),
              patch.object(upd, 'running', return_value={'state': 'active', 'identity': 'v1.0.6+bfc3c81caa28'}),
              patch.object(hp, 'MANAGED', self.root / 'missing-managed.yaml')):
            hermes = om_release.stage_hermes(hermes_diff)
        self.assertTrue(hermes['pending'])
        receipt = {'id': 'a' * 32, 'to_version': '5.0.567', 'hermes': hermes, 'services': {}}
        buf = io.StringIO()
        with (contextlib.redirect_stdout(buf),
              patch.object(self.jobs, '_installed_transaction', return_value=receipt),
              patch.object(self.jobs, '_check_projects', return_value=0) as projects,
              patch.object(self.jobs, '_check_capabilities', return_value=0) as capabilities):
            self.assertEqual(self.jobs._install(job), 1)
        self.assertEqual((job['state'], job['step']), ('held', 'Hermes activation'))
        self.assertIn('HERMES ACTIVATION PENDING', buf.getvalue())
        projects.assert_not_called()
        capabilities.assert_not_called()

    def test_readback_holds_for_service_debt_but_reports_age_without_stopping_checks(self):
        from om_browser_instances import MAIN

        job = self.launch()
        receipt = {'id': 'a' * 32, 'to_version': '5.0.406', 'browser_controllers': {'main': {'state': 'pending'}},
                   'services': {MAIN.unit('-controller'): {'state': 'deferred', 'detail': 'Main busy'}}}
        with (patch.object(self.jobs, '_installed_transaction', return_value=receipt),
              patch.object(self.jobs, '_check_projects', return_value=0) as run,
              patch.object(self.jobs, '_check_capabilities', return_value=0) as capabilities):
            self.assertEqual(self.jobs._install(job), 1)
            self.assertEqual((job['state'], job['step']), ('held', MAIN.unit('-controller') + ' restart'))
            run.assert_not_called()
            capabilities.assert_not_called()
            receipt['services'].clear()
            self.assertEqual(self.jobs._install(job), 0)
        run.assert_called_once()
        capabilities.assert_called_once()

    def test_project_check_advisory_does_not_skip_capabilities_but_blocked_operations_stop(self):
        import om_project_contract as contract

        job = self.launch()
        receipt = {'id': 'a' * 32, 'to_version': '5.0.415'}
        advisory = contract.finding('orca-policy-activation', contract.NOT_TESTED, 'running generation unknown')
        drift = contract.finding('orca-workspace-policy', contract.DRIFT, 'policy blocks registry mutation')
        failure = contract.finding('orca-invariant-policy', contract.FAIL, 'runtime invariant missing')
        for findings, passes in (([advisory], True), ([advisory, drift], False), ([failure], False)):
            with self.subTest(findings=findings):
                attempt = dict(job)
                # The CLI uses exit 1 for all three reports, even a runtime FAIL.
                result = subprocess.CompletedProcess([], 1, stdout=json.dumps(contract.payload(findings)))
                with (patch.object(self.jobs, '_installed_transaction', return_value=receipt),
                      patch.object(self.jobs.core, 'as_owner', side_effect=lambda argv: argv),
                      patch.object(self.jobs.subprocess, 'run', return_value=result) as probe,
                      patch.object(self.jobs, '_check_capabilities', return_value=0) as capabilities):
                    self.assertEqual(self.jobs._run(attempt), int(not passes))
                self.assertEqual(probe.call_args.args[0][1:], ['projects', 'check', '--json'])
                self.assertEqual(capabilities.call_count, int(passes))
                self.assertEqual(attempt.get('projects_checked', False), passes)
                if passes:
                    self.assertIn('NOT_TESTED orca-policy-activation', self.jobs._mail_summary(attempt, 'passed'))
                else:
                    self.assertIn(findings[-1].id, attempt['first_failure'])

    def test_hermes_resume_requires_terminal_activation(self):
        from contextlib import nullcontext

        receipt = {'hermes': {'identity': 'hermes-pin'}, 'completed_at': '2025-01-01T00:00:00+00:00'}
        with (patch('om_hermes_update.management', side_effect=nullcontext),
              patch('om_hermes_update.read_journal', side_effect=[{'phase': 'starting'}, {'phase': 'accepted'}]),
              patch('om_hermes_update.installed', return_value={'identity': 'hermes-pin'}),
              patch('om_hermes_update.running', return_value={'state': 'active', 'pid': 42, 'identity': 'hermes-pin'}),
              patch('om_hermes_update.staged', return_value=None),
              patch('om_hermes_update._started_at', return_value=1_800_000_000)):
            self.assertFalse(self.jobs._hermes_activation_verified(receipt))
            self.assertTrue(self.jobs._hermes_activation_verified(receipt))

    def test_retry_keeps_its_transaction_pin_after_controller_restart(self):
        from om_browser_instances import MAIN

        unit = MAIN.unit('-controller')
        job = {**self.launch(), 'resumes': 'prior-job', 'transaction': 'a' * 32, 'controller_units': [unit]}
        pinned = {'id': job['transaction'], 'to_version': '5.0.406', 'services': {unit: {'state': 'deferred'}}}
        with (patch.object(self.jobs, '_installed_transaction', side_effect=[pinned, {**pinned, 'id': 'b' * 32}]),
              patch.object(self.jobs, '_retry_controllers') as controllers,
              patch.object(self.jobs, '_execute') as execute,
              self.assertRaisesRegex(ValueError, 'transaction changed')):
            self.jobs._install(job)
        controllers.assert_called_once()
        execute.assert_not_called()

    def test_capability_readback_waits_for_the_management_lock(self):
        from contextlib import contextmanager

        job = {**self.launch(), 'transaction': 'a' * 32}
        holder = (699188, '42', 'om-monitor.service', 'om-monitor sweep')
        for busy_attempts in (1, 10):
            with self.subTest(busy_attempts=busy_attempts):
                record = self.root / f'capabilities-{busy_attempts}.json'
                attempts = []
                held = False

                @contextmanager
                def management(*, timeout=10):
                    nonlocal held
                    attempts.append(timeout)
                    if len(attempts) <= busy_attempts:
                        raise self.jobs.core.LockBusy('busy')
                    held = True
                    try:
                        yield
                    finally:
                        held = False

                def readback(*args, **kwargs):
                    self.assertTrue(held)
                    return {'ok': True, 'capabilities': []}

                with (patch('om_orca_update.management', management),
                      patch.object(self.jobs, '_management_holder', return_value=holder),
                      patch.object(self.jobs, '_installed_transaction', return_value={'id': job['transaction']}) as installed,
                      patch.object(om_release, 'RECORD', record),
                      patch.object(om_release, 'read_release_receipt', return_value={'id': job['transaction']}),
                      patch.object(om_release, '_seat_admission_peer', return_value={}),
                      patch('om_telegram_relay.exchange', side_effect=readback) as exchange):
                    if busy_attempts == 10:
                        with self.assertRaisesRegex(ValueError, r'ten minutes.*om-monitor.service.*PID 699188.*om-monitor sweep'):
                            self.jobs._check_capabilities(job)
                        self.assertEqual(attempts, [60] * 10)
                        installed.assert_not_called()
                        self.assertFalse(record.exists())
                        self.assertEqual(job['step'], 'tasks operation capabilities')
                        exchange.assert_not_called()
                    else:
                        self.assertEqual(self.jobs._check_capabilities(job), 0)
                        self.assertEqual(attempts, [60, 60])
                        installed.assert_called_once_with(job['commit'])
                        exchange.assert_called_once()

    def test_capabilities_use_the_installed_socket_and_clear_the_peer_pin_on_failure(self):
        from contextlib import nullcontext
        from om_owner_requests import SOCKET

        transaction = 'a' * 32
        job = {**self.launch(), 'transaction': transaction}
        path = self.root / 'transaction.json'
        tx = om_release.Transaction(transaction, 'dev', '2025-01-01T00:00:00+00:00', status='complete',
                                    phase='record', source_commit=self.commit)
        pin = {'pid': 301, 'start_ticks': '500', 'boot_id': 'current'}
        read_receipt = om_release.read_release_receipt
        future_field = {'keep': ['new', 'data']}

        def read_owned_fixture(path, *, expected_uid, limit):
            self.assertEqual(expected_uid, 0)
            return read_receipt(path, expected_uid=self.jobs.os.getuid(), limit=limit)

        def unreachable(socket, request, **_):
            self.assertEqual(socket, SOCKET)
            self.assertEqual(request, {'v': 1, 'op': 'operation.capabilities'})
            self.assertEqual(om_release.Transaction.load().seat_admission_peer, {**pin, 'lead_run': job['run']})
            self.assertEqual(json.loads(path.read_text())['future_field'], future_field)
            raise OSError('socket unavailable')

        with (patch.object(om_release, 'RECORD', path),
              patch.object(om_release.lane, 'INSTALL_LANE_ENABLED', False),
              patch.object(self.jobs, 'management_lock', return_value=nullcontext()),
              patch.object(om_release, '_seat_admission_peer', return_value=pin),
              patch.object(om_release, 'read_release_receipt', side_effect=read_owned_fixture),
              patch.object(self.jobs, '_installed_transaction', return_value={'id': transaction}),
              patch('om_telegram_relay.exchange', side_effect=unreachable) as exchange):
            tx.save()
            stored = json.loads(path.read_text())
            path.write_text(json.dumps({**stored, 'future_field': future_field}))
            self.assertEqual(self.jobs._check_capabilities(job), 1)
            self.assertIsNone(om_release.Transaction.load().seat_admission_peer)
            self.assertEqual(json.loads(path.read_text())['future_field'], future_field)
        exchange.assert_called_once()

    def test_controller_retry_refuses_a_new_transaction_for_the_same_commit(self):
        import os
        from contextlib import nullcontext
        from om_installed_release import SweepEnv, completed_dev_release

        path = self.root / 'release-update-status.json'
        ready = path.with_name(om_release.SWEEP_READY_NAME)
        installed = {'source_commit': self.commit, 'version': '5.0.406'}
        env = SweepEnv(release_status_file=path, release_completion_file=ready)

        def complete(ident):
            when = '2025-01-01T00:00:00+00:00'
            tx = om_release.Transaction(ident, 'dev', when, to_version=installed['version'],
                                         source_commit=self.commit, config_reconciled=True,
                                         pending_activation_unknown=False, completed_at=when, status='complete')
            tx.save()
            om_release.write_sweep_ready(tx)
            self.assertIsNotNone(om_release.read_sweep_ready(ready, expected_uid=os.getuid()))

        with (patch.object(om_release, 'RECORD', path),
              patch.object(self.jobs, '_management_holder', return_value=None),
              patch('om_orca_update.management',
                    side_effect=[self.jobs.core.LockBusy('busy'), nullcontext()]) as acquire,
              patch.object(self.jobs, '_installed_transaction', side_effect=lambda _commit: completed_dev_release(env, installed)),
              patch('om_hold.assert_no_hold'),
              patch.object(om_release, 'activate_changed_services') as activate):
            complete('a' * 32)
            held = {'commit': self.commit, 'transaction': 'a' * 32, 'controller_units': ['om-browser-controller.service']}
            complete('b' * 32)
            with self.assertRaisesRegex(ValueError, 'transaction changed'):
                self.jobs._retry_controllers(held)
        self.assertEqual([call.kwargs['timeout'] for call in acquire.call_args_list], [60, 60])
        activate.assert_not_called()

    def test_detached_install_accepts_the_late_d24_marker(self):
        self._check_detached_install_marker(late_marker=True)

    def test_detached_install_fails_if_the_d24_marker_stays_stale(self):
        self._check_detached_install_marker(late_marker=False)

    def _check_detached_install_marker(self, *, late_marker):
        from om_installed_release import SweepEnv

        job = self.launch()
        installed = {'state': 'ok', 'source_commit': self.commit, 'version': '5.0.430'}
        when = '2026-12-14T09:03:00+08:00'
        path = self.root / 'release-update-status.json'
        marker = path.with_name(om_release.SWEEP_READY_NAME)
        env = SweepEnv(release_status_file=path, release_completion_file=marker)
        previous = om_release.Transaction(
            'b' * 32, 'dev', when, status='complete', to_version='5.0.429', source_commit='e' * 40,
            completed_at=when, installed_release_changed=True,
        )
        current = om_release.Transaction(
            'a' * 32, 'dev', when, status='complete', to_version=installed['version'],
            source_commit=self.commit, completed_at=when, installed_release_changed=True,
            config_reconciled=True, pending_activation_unknown=False,
        )
        delays = []

        def apply_update(*_args, **_kwargs):
            current.save()
            return 0

        def advance_marker(seconds):
            delays.append(seconds)
            if late_marker and len(delays) == 1:
                om_release.write_sweep_ready(current)

        with (patch.object(om_release, 'RECORD', path),
              patch.object(om_release.lane, 'INSTALL_LANE_ENABLED', False),
              patch.object(om_kit, 'INSTALLED_OWNER', self.jobs.os.getuid()),
              patch.object(om_kit, 'installed_release', return_value=installed),
              patch('om_installed_release.SweepEnv', return_value=env),
              patch.object(self.jobs, '_execute', side_effect=apply_update) as execute,
              patch.object(self.jobs.time, 'sleep', side_effect=advance_marker),
              patch.object(self.jobs, '_check_projects', return_value=0) as projects,
              patch.object(self.jobs, '_check_capabilities', return_value=0) as capabilities):
            om_release.write_sweep_ready(previous)
            self.assertEqual(self.jobs._run(job), 0 if late_marker else 1)

        saved = self.jobs._read(self.jobs._record('install', job['id']))
        self.assertEqual(saved['state'], 'passed' if late_marker else 'failed')
        self.assertEqual(saved.get('transaction'), current.id if late_marker else None)
        self.assertEqual(delays, [1] if late_marker else [1] * 5)
        execute.assert_called_once()
        self.assertEqual(projects.call_count, int(late_marker))
        self.assertEqual(capabilities.call_count, int(late_marker))

    def test_install_revalidates_the_written_d24_receipt_after_the_checks(self):
        from om_installed_release import SweepEnv, completed_dev_release

        job = self.launch()
        path = self.root / 'release-update-status.json'
        marker = path.with_name(om_release.SWEEP_READY_NAME)
        env = SweepEnv(release_status_file=path, release_completion_file=marker)
        release = {'source_commit': self.commit, 'version': '5.0.406'}
        when = '2025-01-01T00:00:00+00:00'

        def write_release(ident):
            tx = om_release.Transaction(ident, 'dev', when, source_commit=self.commit,
                                         to_version=release['version'], config_reconciled=True,
                                         pending_activation_unknown=False, status='complete', completed_at=when)
            tx.save()
            om_release.write_sweep_ready(tx)

        def projects(*_args):
            write_release('b' * 32)
            return 0

        with (patch.object(om_release, 'RECORD', path),
              patch.object(self.jobs, '_installed_transaction', side_effect=lambda _commit: completed_dev_release(env, release)),
              patch.object(self.jobs, '_check_projects', side_effect=projects),
              patch.object(self.jobs, '_check_capabilities', return_value=0) as capabilities):
            write_release('a' * 32)
            self.assertEqual(self.jobs._run(job), 1)
        capabilities.assert_called_once()
        self.assertEqual((job['state'], job['step']), ('failed', 'release.json and transaction recheck'))
        self.assertIsNone(job['retry'])

    def test_cutover_starts_at_first_changed_install_with_this_writer(self):
        import os

        path = self.root / 'release-update-status.json'
        ready = path.with_name(om_release.SWEEP_READY_NAME)
        earlier = '2026-12-14T09:01:00+08:00'
        later = '2026-12-14T09:03:00+08:00'
        current = {'version': '5.0.430', 'source_commit': 'a' * 40, 'completed_at': earlier}
        previous = {'version': '5.0.429', 'source_commit': 'b' * 40, 'completed_at': '2026-12-14T09:00:00+08:00'}
        for history in ([previous, current], [current], []):
            with (self.subTest(history=history), patch.object(om_release, 'RECORD', path),
                  patch('om_kit.INSTALLED_OWNER', os.getuid())):
                ready.write_text(json.dumps({'schema_version': 1, 'version': current['version'],
                                             'source_commit': current['source_commit'], 'history': history}))
                tx = om_release.Transaction(
                    'a' * 32, 'dev', later, status='complete', to_version=current['version'],
                    source_commit=current['source_commit'], completed_at=later, installed_release_changed=False,
                )
                om_release.write_sweep_ready(tx)
                self.assertNotIn('review_depth_cutover_at', om_release.read_sweep_ready())
                tx.to_version, tx.source_commit, tx.installed_release_changed = '5.0.431', 'c' * 40, True
                om_release.write_sweep_ready(tx)
                self.assertEqual(om_release.read_sweep_ready()['review_depth_cutover_at'], later)

    def test_sweep_receipt_preserves_review_cutover_after_install_history_rolls_over(self):
        import os

        path = self.root / 'release-update-status.json'
        ready = path.with_name(om_release.SWEEP_READY_NAME)
        prior = {'version': '5.0.424', 'source_commit': 'a' * 40, 'completed_at': '2026-12-14T09:00:00+08:00'}
        ready.write_text(json.dumps({'schema_version': 1, 'version': prior['version'],
                                     'source_commit': prior['source_commit'], 'history': [prior]}))

        with (patch.object(om_release, 'RECORD', path),
              patch.object(om_release, 'SWEEP_HISTORY_LIMIT', 2),
              patch('om_kit.INSTALLED_OWNER', os.getuid())):
            for offset in range(3):
                at = f'2026-12-14T09:{10 + offset:02d}:00+08:00'
                tx = om_release.Transaction(
                    f'{offset:032x}', 'dev', at, to_version=f'5.0.{425 + offset}',
                    source_commit=f'{offset + 1:040x}', completed_at=at, status='complete',
                    installed_release_changed=True,
                )
                om_release.write_sweep_ready(tx)
            receipt = om_release.read_sweep_ready()
            tx.completed_at = '2026-12-14T10:00:00+08:00'
            om_release.write_sweep_ready(tx)
            self.assertEqual(om_release.read_sweep_ready(), receipt)

        self.assertEqual([entry['version'] for entry in receipt['history']], ['5.0.426', '5.0.427'])
        self.assertEqual(receipt['review_depth_cutover_at'], '2026-12-14T09:10:00+08:00')

    def test_fresh_main_age_survives_retry_with_old_main_restart(self):
        from contextlib import nullcontext
        from om_browser_instances import MAIN

        when = '2025-01-01T00:00:00+00:00'
        tx = om_release.Transaction('a' * 32, 'dev', when, source_commit=self.commit)
        tx.services = {MAIN.unit('-controller'): {'state': 'restarted'}}
        path = self.root / 'transaction.json'
        with (patch.object(om_release, 'RECORD', path),
              patch.object(om_release.lane, 'INSTALL_LANE_ENABLED', False),
              patch.object(self.jobs, 'management_lock', return_value=nullcontext()),
              patch('om_hold.assert_no_hold'),
              patch.object(self.jobs, '_installed_transaction', return_value={'id': tx.id}),
              patch.object(om_release, 'activate_changed_services'),
              patch.object(om_release, 'browser_controller_restarts', return_value={'main': {'state': 'unknown'}})):
            tx.save()
            self.jobs._retry_controllers({'commit': self.commit, 'transaction': tx.id,
                                          'controller_units': [MAIN.unit('-controller')]})
            self.assertEqual(om_release.Transaction.load().browser_controllers['main']['state'], 'unknown')


class DetachedVerdictAndSweepReadyA4Tests(unittest.TestCase):
    """Red-first tests for #168 A4: verdict-gated sweep-ready marker, marker gap, and frozen observer crash HOLD."""

    def test_sweep_ready_marker_gap_reads_as_not_yet_never_missing_or_previous(self):
        import os
        import tempfile
        from om_installed_release import SweepEnv, completed_dev_release, release_verdict_state

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            tx_path = root / 'release-update-status.json'
            ready_path = root / om_release.SWEEP_READY_NAME
            # Previous version marker still on disk; new version transaction is complete on disk
            ready_path.write_text(json.dumps({
                'schema_version': 1, 'version': '5.0.1', 'source_commit': 'a' * 40, 'history': [],
            }) + '\n')
            tx_path.write_text(json.dumps({
                'schema_version': 1, 'id': '1' * 32, 'role': 'dev', 'status': 'complete',
                'to_version': '5.0.2', 'source_commit': 'b' * 40,
                'config_reconciled': True, 'pending_activation_unknown': False,
                'completed_at': '2026-12-28T10:00:00+00:00',
            }) + '\n')
            installed = {'version': '5.0.2', 'source_commit': 'b' * 40}
            env = SweepEnv(release_status_file=tx_path, release_completion_file=ready_path)
            with patch('om_kit.INSTALLED_OWNER', os.getuid()):
                self.assertIsNone(completed_dev_release(env, installed))
                self.assertEqual(release_verdict_state(env, installed), 'pending')
                # Missing marker during gap also reads as pending, never missing
                ready_path.unlink()
                self.assertEqual(release_verdict_state(env, installed), 'pending')

    def test_detached_apply_defers_sweep_ready_to_frozen_observer(self):
        import io
        import os
        import tempfile
        import om_release_lane as lane

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            ready = root / om_release.SWEEP_READY_NAME
            tx_path = root / 'release-update-status.json'
            tx = om_release.Transaction(
                '2' * 32, 'dev', '2026-12-28T10:00:00+00:00',
                to_version='5.0.2', source_commit='b' * 40,
                status='complete', completed_at='2026-12-28T10:00:01+00:00',
                config_reconciled=True, pending_activation_unknown=False,
            )
            with (patch.object(om_release, 'RECORD', tx_path),
                  patch.object(lane, 'INSTALL_LANE_ENABLED', True),
                  patch.dict(os.environ, {'OM_DETACHED_RELEASE': '1'})):
                # When detached, apply's post-record helper must NOT write sweep-ready before the frozen observer verdict
                self.assertFalse(om_release._should_write_sweep_ready_in_apply(tx, code=0, role='dev'))
                self.assertFalse(ready.exists())
            with (patch.object(om_release, 'RECORD', tx_path),
                  patch.object(lane, 'INSTALL_LANE_ENABLED', True),
                  patch.dict(os.environ, {}, clear=False)):
                os.environ.pop('OM_DETACHED_RELEASE', None)
                with patch.object(lane, 'verify_installed', return_value={'outcome': 'fail', 'reason': 'command_startup_failed'}):
                    self.assertFalse(om_release._should_write_sweep_ready_in_apply(tx, code=0, role='dev'))
                with patch.object(lane, 'verify_installed', return_value={'outcome': 'pass', 'reason': ''}):
                    self.assertTrue(om_release._should_write_sweep_ready_in_apply(tx, code=0, role='dev'))

    def test_frozen_observer_crash_before_marker_holds_and_mails(self):
        import os
        import tempfile
        import om_release_jobs as jobs
        import om_release_lane as lane

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            job_dir = root / 'release-jobs' / 'install'
            job_dir.mkdir(parents=True)
            rec = root / 'release-lane.json'
            ident = 'b' * 40 + '-' + '3' * 32
            log = job_dir / (ident + '.log')
            log.write_text('observer killed before verdict\n')
            job = {
                'id': ident, 'kind': 'install', 'commit': 'b' * 40, 'run': 'run_lead_1',
                'log': str(log), 'created': 1.0, 'state': 'running', 'step': 'verdict',
            }
            (job_dir / (ident + '.json')).write_text(json.dumps(job) + '\n')
            lane_rec = {
                'schema': 1, 'transaction_id': '3' * 32, 'owner_job_id': ident,
                'status': 'FORWARD', 'phase': 'FORWARD',
                'highest_attempted_version': '5.0.2', 'interrupted': False, 'reason': '',
            }
            lock_file = root / 'orca.lock'
            with (patch.object(jobs.core, 'VAR', root),
                  patch.object(jobs.core, 'LOCKS', {**jobs.core.LOCKS, 'orca': str(lock_file)}),
                  patch.object(jobs.core, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch('os.chown'),
                  patch.object(lane, 'RECORD', rec),
                  patch.object(lane, 'ROOT_UID', os.getuid()),
                  patch('om_admin_fam_pod.send_to_run', return_value={'message': 'msg_1'}) as send):
                lane.save(lane_rec)
                rc = jobs._finish(job)
                self.assertEqual(rc, 0)
                self.assertEqual(lane.load()['status'], 'HOLD')
                self.assertTrue(lane.load()['interrupted'])
                self.assertEqual(send.call_count, 1)

    def test_rerun_same_version_apply_after_hold_runs_verdict_without_exchange_and_writes_marker(self):
        import io
        import os
        import tempfile
        import om_release_lane as lane

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            tx_path = root / 'release-update-status.json'
            ready = root / om_release.SWEEP_READY_NAME
            rec = root / 'release-lane.json'
            rollback = root / 'rollback'
            rollback.mkdir()
            installed = root / 'installed'
            (installed / 'lib').mkdir(parents=True)
            (installed / 'bin').mkdir(parents=True)
            (installed / 'VERSION').write_text('5.0.2\n')
            (installed / 'release.json').write_text(json.dumps({
                'schema_version': 1, 'version': '5.0.2', 'source_commit': 'b' * 40,
            }))
            (installed / 'lib/om_release_lane.py').write_text('PRIOR_RECOVER_PROTOCOL = 2\n')
            (installed / 'bin/omctl').write_text('#!/usr/bin/env python3\n')
            (installed / 'bin/omctl').chmod(0o755)
            manifest = {rel: lane.digest((installed / rel).read_bytes())
                        for rel in ('VERSION', 'release.json', 'lib/om_release_lane.py', 'bin/omctl')}
            (installed / lane.MANIFEST_FILE).write_text(json.dumps(manifest))

            # Prior settled HOLD record on disk for 5.0.2
            with patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROOT_UID', os.getuid()):
                lane.save({
                    'schema': 1, 'transaction_id': '4' * 32, 'status': 'HOLD', 'phase': 'ACCEPT',
                    'highest_attempted_version': '5.0.2', 'interrupted': False, 'reason': 'affected_service_failed',
                    'snapshot': None, 'restorable': False, 'restore': None,
                })
                installed_id = lane.claimed_identity(installed)

            tx = om_release.Transaction(
                '5' * 32, 'dev', '2026-12-28T10:05:00+00:00', from_version='5.0.2', to_version='5.0.2',
                source_sha='b' * 40, source_commit='b' * 40, status='complete',
                completed_at='2026-12-28T10:05:01+00:00', config_reconciled=True,
                pending_activation_unknown=False, installed_release_changed=False,
            )
            with (patch.object(om_release, 'RECORD', tx_path),
                  patch.object(lane, 'INSTALLED', installed),
                  patch.object(lane, 'ROLLBACK', rollback),
                  patch.object(lane, 'RECORD', rec),
                  patch.object(lane, 'ROOT_UID', os.getuid()),
                  patch.object(lane, 'INSTALL_LANE_ENABLED', True),
                  patch.object(lane, '_prepare_units', return_value={'boot_id': '0' * 32, 'monotonic_us': 1, 'states': {}}),
                  patch.object(lane, 'identity', return_value=installed_id),
                  patch.object(lane, 'verdict', return_value={
                      'outcome': 'pass', 'reason': '', 'checks': {}, 'unrelated_failed_units': [],
                  }),
                  patch('om_kit.INSTALLED_OWNER', os.getuid()),
                  patch.dict(os.environ, {}, clear=False)):
                os.environ.pop('OM_DETACHED_RELEASE', None)
                prepared = lane.prepare(tx)
                # No second exchange occurs; re-running verdict on installed candidate settles COMPLETE and allows marker
                self.assertTrue(om_release._should_write_sweep_ready_in_apply(tx, code=0, role='dev', lane_prepared=prepared))
                om_release.write_sweep_ready(tx)
                self.assertEqual(lane.load()['status'], 'COMPLETE')
                self.assertEqual(om_release.read_sweep_ready()['version'], '5.0.2')

    def test_stage_d_hold_refuses_apply_and_never_writes_sweep_ready(self):
        import tempfile
        import om_hold

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            tx_path = root / 'release-update-status.json'
            ready = root / om_release.SWEEP_READY_NAME
            with (patch.object(om_release, 'RECORD', tx_path),
                  patch('om_hold.assert_no_hold', side_effect=om_hold.StageDHoldError('Release hold active'))):
                with self.assertRaises(om_hold.StageDHoldError):
                    om_release.apply('dev')
            self.assertFalse(ready.exists())

    def test_point1_detached_with_switch_off_writes_marker_for_new_and_old_workers(self):
        import io
        import os
        import tempfile
        import om_release_jobs as jobs
        import om_release_lane as lane
        from om_installed_release import SweepEnv, completed_dev_release
        from test_release_transaction import Harness, SOURCE_CHANGE, a_plan

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            job_dir = root / 'release-jobs' / 'install'
            job_dir.mkdir(parents=True)
            commit = 'b' * 40
            plan = a_plan([SOURCE_CHANGE])
            plan.from_version, plan.to_version, plan.source_sha = '5.0.1', '5.0.2', commit
            rel = {'state': 'ok', 'version': '5.0.2', 'source_commit': commit}
            with (patch.object(lane, 'INSTALL_LANE_ENABLED', False),
                  patch('om_kit.INSTALLED_OWNER', os.getuid()),
                  patch('om_kit.protected_identity', return_value={'commit': commit, 'origin': 'checkout'}),
                  patch('om_kit.require_release_base'),
                  patch('om_kit.installed_release', return_value=rel),
                  patch.dict(os.environ, {'OM_DETACHED_RELEASE': '1'}),
                  Harness(plan) as h, contextlib.redirect_stdout(io.StringIO())):
                # Real om_release.apply('dev') with OM_DETACHED_RELEASE=1 and switch OFF must write the marker
                self.assertEqual(om_release.apply('dev'), 0)
                ready = h.record.with_name(om_release.SWEEP_READY_NAME)
                self.assertTrue(ready.is_file())
                env = SweepEnv(release_status_file=h.record, release_completion_file=ready)
                # Older frozen worker reader (marker-only) succeeds
                self.assertEqual(completed_dev_release(env, rel)['to_version'], '5.0.2')
                # New worker _install with real readers (not patched) succeeds
                ident = commit + '-' + '6' * 32
                log = job_dir / (ident + '.log')
                log.write_text('')
                job = {'id': ident, 'kind': 'install', 'commit': commit, 'run': 'run_lead_1',
                       'log': str(log), 'created': 1.0, 'state': 'running', 'step': 'install', 'projects_checked': True}
                (job_dir / (ident + '.json')).write_text(json.dumps(job) + '\n')
                with (patch.object(jobs.core, 'VAR', root),
                      patch.object(jobs.core, 'uidgid', return_value=(os.getuid(), os.getgid())),
                      patch('os.chown'),
                      patch('om_installed_release.SweepEnv', return_value=env),
                      patch.object(jobs, 'management_lock', return_value=contextlib.nullcontext()),
                      patch.object(om_release, 'read_release_receipt', side_effect=lambda p, **kw: json.loads(pathlib.Path(p).read_text()) if pathlib.Path(p).is_file() else None),
                      patch.object(om_release, '_seat_admission_peer', return_value={}),
                      patch('om_telegram_relay.exchange', return_value={'ok': True, 'capabilities': ['a']}),
                      contextlib.redirect_stdout(io.StringIO())):
                    self.assertEqual(jobs._install(job), 0)

    def test_point2_owed_controller_resume_reads_pre_verdict_tx_then_writes_marker(self):
        import io
        import os
        import tempfile
        import om_release_jobs as jobs
        import om_release_lane as lane
        from om_browser_instances import MAIN
        from om_installed_release import SweepEnv, completed_dev_release

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            job_dir = root / 'release-jobs' / 'install'
            job_dir.mkdir(parents=True)
            tx_path = root / 'release-update-status.json'
            ready = root / om_release.SWEEP_READY_NAME
            rec = root / 'release-lane.json'
            commit = 'b' * 40
            ctrl = MAIN.unit('-controller')
            tx = om_release.Transaction(
                'a' * 32, 'dev', '2026-12-28T10:00:00+00:00',
                to_version='5.0.2', source_commit=commit,
                status='complete', completed_at='2026-12-28T10:00:01+00:00',
                config_reconciled=True, pending_activation_unknown=False,
                services={ctrl: {'state': 'deferred'}},
            )
            rel = {'state': 'ok', 'version': '5.0.2', 'source_commit': commit}
            ident = commit + '-' + '7' * 32
            log = job_dir / (ident + '.log')
            log.write_text('')
            job = {'id': ident, 'kind': 'install', 'commit': commit, 'run': 'run_lead_1',
                   'resumes': commit + '-' + '6' * 32, 'transaction': tx.id,
                   'controller_units': [ctrl], 'projects_checked': True,
                   'log': str(log), 'created': 1.0, 'state': 'running', 'step': 'install'}
            (job_dir / (ident + '.json')).write_text(json.dumps(job) + '\n')

            def mark_restarted(t, *_a, **_kw):
                t.services[ctrl] = {'state': 'restarted'}

            with (patch.object(om_release, 'RECORD', tx_path),
                  patch.object(lane, 'RECORD', rec),
                  patch.object(lane, 'ROOT_UID', os.getuid()),
                  patch.object(lane, 'INSTALL_LANE_ENABLED', True),
                  patch.object(jobs.core, 'VAR', root),
                  patch.object(jobs.core, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch('os.chown'),
                  patch('om_kit.INSTALLED_OWNER', os.getuid()),
                  patch('om_kit.installed_release', return_value=rel),
                  patch.object(jobs, 'management_lock', return_value=contextlib.nullcontext()),
                  patch('om_hold.assert_no_hold'),
                  patch.object(om_release, 'activate_changed_services', side_effect=mark_restarted),
                  patch.object(om_release, 'browser_controller_restarts', return_value={}),
                  patch.object(om_release, '_record_controller_activation'),
                  patch.object(om_release, 'read_release_receipt', side_effect=lambda p, **kw: json.loads(pathlib.Path(p).read_text()) if pathlib.Path(p).is_file() else None),
                  patch.object(om_release, '_seat_admission_peer', return_value={}),
                  patch('om_telegram_relay.exchange', return_value={'ok': True, 'capabilities': ['a']}),
                  patch.object(lane, 'verify_installed', return_value={'outcome': 'pass', 'reason': '', 'unrelated_failed_units': []}),
                  contextlib.redirect_stdout(io.StringIO())):
                tx.save()
                env = SweepEnv(release_status_file=tx_path, release_completion_file=ready)
                self.assertIsNone(completed_dev_release(env, rel))
                with patch('om_installed_release.SweepEnv', return_value=env):
                    # Full _install resume path (exercises _retry_controllers + line 527 + verdict + marker write + final recheck)
                    self.assertEqual(jobs._install(job), 0)
                self.assertIsNotNone(completed_dev_release(env, rel))

    def test_point2_and_3_real_lock_released_before_kept_copy_in_apply_and_capabilities(self):
        import io
        import os
        import subprocess as sp
        import sys
        import tempfile
        import om_orca_update
        import om_release_jobs as jobs
        import om_release_lane as lane
        from test_release_transaction import Harness, SOURCE_CHANGE, a_plan

        def probe_second_process_gets_flock(lock_path: pathlib.Path) -> bool:
            done = sp.run(
                [sys.executable, '-c',
                 f'import fcntl, sys; f = open({str(lock_path)!r}, "a+"); fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB); fcntl.flock(f, fcntl.LOCK_UN)'],
                capture_output=True, text=True, timeout=10,
            )
            return done.returncode == 0

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            lock_file = root / 'management.lock'
            rec = root / 'release-lane.json'
            rollback = root / 'rollback'
            rollback.mkdir()
            snapshot = rollback / 'kit-1'
            (snapshot / 'lib').mkdir(parents=True)
            (snapshot / 'bin').mkdir(parents=True)
            (snapshot / 'VERSION').write_text('5.0.1\n')
            (snapshot / 'release.json').write_text(json.dumps({'schema_version': 1, 'version': '5.0.1', 'source_commit': 'a' * 40}))
            (snapshot / 'lib/om_release_lane.py').write_text('PRIOR_RECOVER_PROTOCOL = 2\n')
            (snapshot / 'bin/omctl').write_text('#!/usr/bin/env python3\n')
            (snapshot / 'bin/omctl').chmod(0o755)
            snap_manifest = {rel: lane.digest((snapshot / rel).read_bytes())
                             for rel in ('VERSION', 'release.json', 'lib/om_release_lane.py', 'bin/omctl')}
            (snapshot / lane.MANIFEST_FILE).write_text(json.dumps(snap_manifest))

            # Subtest A: real om_release.apply('dev') releases real management() flock before kept copy starts,
            # prints recovery outcome (not "re-run sudo omctl host update apply"), and handles TimeoutExpired cleanly.
            plan = a_plan([SOURCE_CHANGE])
            plan.from_version, plan.to_version, plan.source_sha = '5.0.1', '5.0.2', 'b' * 40
            observed_unlocked = []
            cmd = f'sudo python3 -I {snapshot}/lib/om_release_lane.py recover --transaction ' + '8' * 32

            def fake_eval(record, **_kw):
                record.update(status='RESTORE', phase='RESTORE',
                              prior={'version': '5.0.1'},
                              snapshot=str(snapshot),
                              restore={'recovery_command': cmd, 'runner_path': str(snapshot)})
                lane.save(record)
                return lane._result(record, recovery='restore_intent_recorded')

            def check_unlocked_and_timeout(snap, tx_id):
                observed_unlocked.append(probe_second_process_gets_flock(lock_file))
                raise sp.TimeoutExpired('recover', 300)

            buf = io.StringIO()
            with (patch.object(om_orca_update, 'LOCK', lock_file),
                  patch.object(om_orca_update, '_MANAGEMENT_DEPTH', 0),
                  patch.object(lane, 'RECORD', rec),
                  patch.object(lane, 'ROLLBACK', rollback),
                  patch.object(lane, 'ROOT_UID', os.getuid()),
                  patch.object(lane, 'INSTALL_LANE_ENABLED', True),
                  patch.object(lane, 'AUTO_RETURN_ENABLED', True),
                  patch.object(lane, 'check_previous'),
                  patch.object(lane, 'highest_attempted', return_value=None),
                  patch.object(lane, 'prepare', return_value=({'schema': 1, 'transaction_id': '8' * 32, 'status': 'FORWARD', 'highest_attempted_version': '5.0.2', 'interrupted': False, 'reason': ''}, set())),
                  patch.object(lane, 'bind'),
                  patch.object(lane, 'evaluate_and_settle', side_effect=fake_eval),
                  patch.object(lane, '_invoke_prior_recover', side_effect=check_unlocked_and_timeout),
                  patch.object(om_release, '_read_control_stop', return_value=('normal', 1)),
                  patch('om_kit.protected_identity', return_value={'commit': 'b' * 40, 'origin': 'checkout'}),
                  patch('om_kit.require_release_base'),
                  patch.dict(os.environ, {}, clear=False),
                  Harness(plan) as h, contextlib.redirect_stdout(buf)):
                os.environ.pop('OM_DETACHED_RELEASE', None)
                # Use real transaction_lock('dev') -> real om_orca_update.management() on lock_file
                with patch.object(om_release, 'transaction_lock', side_effect=lambda role: om_orca_update.management()):
                    rc = om_release.apply('dev')
                self.assertEqual(rc, 1)
                self.assertFalse(h.record.with_name(om_release.SWEEP_READY_NAME).exists())
            self.assertEqual(observed_unlocked, [True])
            out = buf.getvalue()
            self.assertNotIn('re-run sudo omctl host update apply', out)
            self.assertIn('recovery_incomplete', out)
            self.assertIn(cmd, out)

            # Subtest B: real jobs._check_capabilities releases real management_lock() flock before kept copy starts
            job_dir = root / 'release-jobs' / 'install'
            job_dir.mkdir(parents=True)
            tx_path = root / 'tx.json'
            tx = om_release.Transaction('8' * 32, 'dev', '2026-12-28T10:00:00+00:00',
                                        to_version='5.0.2', source_commit='b' * 40, status='complete',
                                        completed_at='2026-12-28T10:00:01+00:00',
                                        config_reconciled=True, pending_activation_unknown=False)
            ident = 'b' * 40 + '-' + '8' * 32
            log = job_dir / (ident + '.log')
            log.write_text('')
            job = {'id': ident, 'kind': 'install', 'commit': 'b' * 40, 'run': 'run_lead_1',
                   'transaction': '8' * 32, 'log': str(log), 'created': 1.0, 'state': 'running', 'step': 'verdict'}
            (job_dir / (ident + '.json')).write_text(json.dumps(job) + '\n')
            observed_jobs_unlocked = []

            def check_jobs_unlocked(snap, tx_id):
                observed_jobs_unlocked.append(probe_second_process_gets_flock(lock_file))
                raise OSError('exec failed')

            with (patch.object(om_orca_update, 'LOCK', lock_file),
                  patch.object(om_orca_update, '_MANAGEMENT_DEPTH', 0),
                  patch.object(om_release, 'RECORD', tx_path),
                  patch.object(lane, 'RECORD', rec),
                  patch.object(lane, 'ROLLBACK', rollback),
                  patch.object(lane, 'ROOT_UID', os.getuid()),
                  patch.object(lane, 'INSTALL_LANE_ENABLED', True),
                  patch.object(jobs.core, 'VAR', root),
                  patch.object(jobs.core, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch('os.chown'),
                  patch.object(jobs, '_completed_transaction', return_value={'id': '8' * 32}),
                  patch.object(om_release, 'read_release_receipt', side_effect=lambda p, **kw: json.loads(pathlib.Path(p).read_text()) if pathlib.Path(p).is_file() else None),
                  patch.object(om_release, '_seat_admission_peer', return_value={}),
                  patch.object(lane, 'evaluate_and_settle', side_effect=fake_eval),
                  patch.object(lane, '_invoke_prior_recover', side_effect=check_jobs_unlocked),
                  contextlib.redirect_stdout(io.StringIO())):
                tx.save()
                lane.save({'schema': 1, 'transaction_id': '8' * 32, 'status': 'FORWARD', 'highest_attempted_version': '5.0.2', 'interrupted': False, 'reason': ''})
                self.assertEqual(jobs._check_capabilities(job), 1)
            self.assertEqual(observed_jobs_unlocked, [True])
            self.assertEqual(job['state'], 'held')
            self.assertIn('recovery_incomplete', job['first_failure'])
            self.assertIn(cmd, job['first_failure'])

    def test_point4_finish_reconcile_respects_lock_busy_other_tx_and_reports_errors(self):
        import os
        import subprocess as sp
        import sys
        import tempfile
        import om_release_jobs as jobs
        import om_release_lane as lane

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            job_dir = root / 'release-jobs' / 'install'
            job_dir.mkdir(parents=True)
            rec = root / 'release-lane.json'
            lock_file = root / 'orca.lock'
            ident = 'b' * 40 + '-' + '5' * 32
            log = job_dir / (ident + '.log')
            log.write_text('worker killed\n')
            lane_rec = {
                'schema': 1, 'transaction_id': '9' * 32, 'owner_job_id': ident,
                'status': 'FORWARD', 'phase': 'FORWARD',
                'highest_attempted_version': '5.0.2', 'interrupted': False, 'reason': '',
            }
            with (patch.object(jobs.core, 'VAR', root),
                  patch.object(jobs.core, 'LOCKS', {**jobs.core.LOCKS, 'orca': str(lock_file)}),
                  patch.object(jobs.core, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch('os.chown'),
                  patch.object(lane, 'RECORD', rec),
                  patch.object(lane, 'ROOT_UID', os.getuid())):
                lane.save(lane_rec)
                # Real two-process flock contention (a1.7): nonblocking, leaves record untouched and notes in mail
                holder = sp.Popen(
                    [sys.executable, '-c',
                     f'import fcntl, sys; f = open({str(lock_file)!r}, "w"); fcntl.flock(f, fcntl.LOCK_EX); print("LOCKED", flush=True); sys.stdin.read()'],
                    stdin=sp.PIPE, stdout=sp.PIPE, text=True,
                )
                try:
                    self.assertEqual(holder.stdout.readline().strip(), 'LOCKED')
                    job1 = {'id': ident, 'kind': 'install', 'commit': 'b' * 40, 'run': 'run_lead_1',
                            'transaction': '9' * 32, 'log': str(log), 'created': 1.0, 'state': 'running', 'step': 'verdict'}
                    (job_dir / (ident + '.json')).write_text(json.dumps(job1) + '\n')
                    with patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm1'}) as send:
                        jobs._finish(job1)
                    self.assertEqual(lane.load()['status'], 'FORWARD')
                    self.assertIn('Lane record left untouched', send.call_args.args[3])
                finally:
                    holder.stdin.close()
                    holder.wait(timeout=10)
                # Manual install (owner_job_id=None) and another job's record are never touched by a killed job (a1.6)
                for owner in (None, 'b' * 40 + '-' + 'f' * 32):
                    lane.save({**lane_rec, 'owner_job_id': owner})
                    job2 = {'id': ident, 'kind': 'install', 'commit': 'b' * 40, 'run': 'run_lead_1',
                            'log': str(log), 'created': 1.0, 'state': 'running', 'step': 'install'}
                    with patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm2'}):
                        jobs._finish(job2)
                    self.assertEqual(lane.load()['status'], 'FORWARD')
                # Broken installed kit where om_release cannot be imported (a1.1): running job still holds & mails
                lane.save(lane_rec)
                job_broken = {'id': ident, 'kind': 'install', 'commit': 'b' * 40, 'run': 'run_lead_1',
                              'log': str(log), 'created': 1.0, 'state': 'running', 'step': 'install'}
                with (patch.dict(sys.modules, {'om_release': None}),
                      patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm_broken'}) as send):
                    self.assertEqual(jobs._finish(job_broken), 0)
                self.assertEqual(lane.load()['status'], 'HOLD')
                send.assert_called_once()
                # Exception in reconcile -> surfaced in mail, not swallowed
                lane.save(lane_rec)
                job3 = {'id': ident, 'kind': 'install', 'commit': 'b' * 40, 'run': 'run_lead_1',
                        'transaction': '9' * 32, 'log': str(log), 'created': 1.0, 'state': 'running', 'step': 'verdict'}
                with (patch.object(lane, 'reconcile_interrupted', side_effect=RuntimeError('disk io')),
                      patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm3'}) as send):
                    jobs._finish(job3)
                self.assertIn('Lane reconciliation error: RuntimeError: disk io', send.call_args.args[3])

    def test_rule_a_b_exit_settlement_runtime_max_sec_and_advisories(self):
        import io
        import os
        import tempfile
        import om_release_jobs as jobs
        import om_release_lane as lane
        from test_release_transaction import Harness, SOURCE_CHANGE, a_plan

        # a2.1: RuntimeMaxSec=7200 is always set on detached release job units (even with both switches off)
        with patch.object(lane, 'INSTALL_LANE_ENABLED', False):
            self.assertIn('--property=RuntimeMaxSec=7200', jobs._unit_args('install', 'b' * 40 + '-' + '1' * 32, 'run_1', 'run'))
        with patch.object(lane, 'INSTALL_LANE_ENABLED', True):
            self.assertIn('--property=RuntimeMaxSec=7200', jobs._unit_args('install', 'b' * 40 + '-' + '1' * 32, 'run_1', 'run'))

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            rec = root / 'release-lane.json'
            rollback = root / 'rollback'
            rollback.mkdir()
            # a1.5: apply() with code=1 (managed config drift) settles lane to HOLD so next apply is not blocked
            plan = a_plan([SOURCE_CHANGE])
            plan.from_version, plan.to_version, plan.source_sha = '5.0.1', '5.0.2', 'b' * 40
            with (patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROLLBACK', rollback),
                  patch.object(lane, 'ROOT_UID', os.getuid()), patch.object(lane, 'INSTALL_LANE_ENABLED', True),
                  patch.object(lane, 'check_previous'), patch.object(lane, 'highest_attempted', return_value=None),
                  patch.object(lane, 'prepare', return_value=({'schema': 1, 'transaction_id': '7' * 32, 'status': 'FORWARD', 'highest_attempted_version': '5.0.2', 'interrupted': False, 'reason': ''}, set())),
                  patch.object(lane, 'bind'),
                  patch.object(om_release, '_read_control_stop', return_value=('normal', 1)),
                  patch('om_kit.protected_identity', return_value={'commit': 'b' * 40, 'origin': 'checkout'}),
                  patch('om_kit.require_release_base'),
                  patch.dict(os.environ, {}, clear=False),
                  Harness(plan), contextlib.redirect_stdout(io.StringIO())):
                os.environ.pop('OM_DETACHED_RELEASE', None)
                with patch('om_kit.integrity', return_value=(['Managed configuration changed: /etc/foo'], False)):
                    self.assertEqual(om_release.apply('dev'), 1)
                self.assertEqual(lane.load()['status'], 'HOLD')
                self.assertEqual(lane.load()['reason'], 'config_drift')
            # a1.4: _settle_job_lane_on_failure settles child nonzero and projects_check_failed to HOLD
            job_dir = root / 'release-jobs' / 'install'
            job_dir.mkdir(parents=True)
            ident = 'b' * 40 + '-' + '7' * 32
            job = {'id': ident, 'kind': 'install', 'commit': 'b' * 40, 'run': 'run_1', 'log': str(root / 'j.log'),
                   'created': 1.0, 'state': 'running', 'step': 'install'}
            (job_dir / (ident + '.json')).write_text(json.dumps(job) + '\n')
            with (patch.object(jobs.core, 'VAR', root),
                  patch.object(jobs.core, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch('os.chown'),
                  patch.object(jobs, 'management_lock', return_value=contextlib.nullcontext()),
                  patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROOT_UID', os.getuid())):
                lane.save({'schema': 1, 'transaction_id': '7' * 32, 'owner_job_id': ident,
                           'status': 'FORWARD', 'phase': 'FORWARD', 'highest_attempted_version': '5.0.2',
                           'interrupted': False, 'reason': ''})
                jobs._settle_job_lane_on_failure(job, reason='projects_check_failed')
                self.assertEqual((lane.load()['status'], lane.load()['reason']), ('HOLD', 'projects_check_failed'))
                # a1.10: _completed_transaction refuses HOLD lane record
                with patch.object(jobs, '_installed_transaction', return_value=None):
                    self.assertIsNone(jobs._completed_transaction('b' * 40))

    def test_a2_precheck_resumed_owner_run_settlement_and_child_code1_drift(self):
        import io
        import os
        import tempfile
        import om_hold
        import om_release_jobs as jobs
        import om_release_lane as lane
        from om_browser_instances import MAIN

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            job_dir = root / 'release-jobs' / 'install'
            job_dir.mkdir(parents=True)
            rec = root / 'release-lane.json'
            tx_path = root / 'tx.json'
            lock_file = root / 'orca.lock'
            commit = 'b' * 40
            job1_id = commit + '-' + '1' * 32
            job2_id = commit + '-' + '2' * 32
            foreign_id = commit + '-' + 'f' * 32
            tx_id = 'a' * 32
            ctrl = MAIN.unit('-controller')
            base_lane = {
                'schema': 1, 'transaction_id': tx_id, 'owner_job_id': job1_id,
                'status': 'FORWARD', 'phase': 'FORWARD',
                'highest_attempted_version': '5.0.2', 'interrupted': False, 'reason': '',
            }
            receipt = {'id': tx_id, 'to_version': '5.0.2', 'services': {ctrl: {'state': 'restarted'}}}

            with (patch.object(jobs.core, 'VAR', root),
                  patch.object(jobs.core, 'LOCKS', {**jobs.core.LOCKS, 'orca': str(lock_file)}),
                  patch.object(jobs.core, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch('os.chown'),
                  patch.object(jobs, 'management_lock', return_value=contextlib.nullcontext()),
                  patch.object(om_release, 'RECORD', tx_path),
                  patch.object(lane, 'RECORD', rec),
                  patch.object(lane, 'ROOT_UID', os.getuid())):
                # Rule 2 (a2.4): ownership matches proven transaction_id (no owner_job_id rewrite); foreign job untouched
                lane.save(dict(base_lane))
                log2 = job_dir / (job2_id + '.log')
                log2.write_text('resumed killed\n')
                foreign_job = {'id': foreign_id, 'kind': 'install', 'commit': commit, 'run': 'run_1',
                               'log': str(log2), 'created': 1.0, 'state': 'running', 'step': 'install'}
                with patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm0'}):
                    jobs._finish(foreign_job)
                self.assertEqual(lane.load()['status'], 'FORWARD')
                # Resumed job killed BEFORE _install runs still reconciles job1's FORWARD record via transaction_id
                job2 = {'id': job2_id, 'kind': 'install', 'commit': commit, 'run': 'run_1',
                        'resumes': job1_id, 'transaction': tx_id, 'log': str(log2),
                        'created': 1.0, 'state': 'running', 'step': 'unit start'}
                (job_dir / (job2_id + '.json')).write_text(json.dumps(job2) + '\n')
                with patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm1'}):
                    jobs._finish(job2)
                self.assertEqual(lane.load()['status'], 'HOLD')
                self.assertTrue(lane.load()['interrupted'])

                # a2.5 + a2.9: real _run(job) failing _check_projects settles HOLD, clears retry, and adds repair guidance
                lane.save(dict(base_lane))
                job2_proj = {'id': job2_id, 'kind': 'install', 'commit': commit, 'run': 'run_1',
                             'resumes': job1_id, 'transaction': tx_id, 'controller_units': [],
                             'retry': 'sudo omctl host update release --resume ' + job2_id,
                             'log': str(log2), 'created': 1.0, 'state': 'queued', 'step': 'unit start'}
                (job_dir / (job2_id + '.json')).write_text(json.dumps(job2_proj) + '\n')
                with (patch.object(jobs, '_completed_transaction', return_value=receipt),
                      patch.object(jobs, '_check_projects', side_effect=lambda j: (jobs._save(j, step='projects check'), 1)[1]),
                      contextlib.redirect_stdout(io.StringIO())):
                    self.assertEqual(jobs._run(job2_proj), 1)
                self.assertEqual((lane.load()['status'], lane.load()['reason']), ('HOLD', 'projects check'))
                with patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm_proj'}) as send:
                    jobs._finish(job2_proj)
                self.assertIsNone(job2_proj['retry'])
                self.assertNotIn('--resume', send.call_args.args[3])
                self.assertIn('sudo omctl host update apply', send.call_args.args[3])

                # Point 2: _install raising after exchange settles HOLD in _run
                lane.save({**base_lane, 'owner_job_id': job2_id})
                job2_exc = {'id': job2_id, 'kind': 'install', 'commit': commit, 'run': 'run_1',
                            'resumes': job1_id, 'transaction': tx_id, 'controller_units': [],
                            'log': str(log2), 'created': 1.0, 'state': 'queued', 'step': 'unit start'}
                (job_dir / (job2_id + '.json')).write_text(json.dumps(job2_exc) + '\n')
                with (patch.object(jobs, '_completed_transaction', return_value=None),
                      contextlib.redirect_stderr(io.StringIO())):
                    self.assertEqual(jobs._run(job2_exc), 1)
                self.assertEqual(lane.load()['status'], 'HOLD')

                # Point 2: StageDHoldError on _retry_controllers leaves lane FORWARD (resume possible)
                lane.save(dict(base_lane))
                receipt_owed = {'id': tx_id, 'to_version': '5.0.2', 'services': {ctrl: {'state': 'deferred'}}}
                job2_hold = {'id': job2_id, 'kind': 'install', 'commit': commit, 'run': 'run_1',
                             'resumes': job1_id, 'transaction': tx_id, 'controller_units': [ctrl],
                             'log': str(log2), 'created': 1.0, 'state': 'queued', 'step': 'unit start'}
                (job_dir / (job2_id + '.json')).write_text(json.dumps(job2_hold) + '\n')
                with (patch.object(jobs, '_completed_transaction', return_value=receipt_owed),
                      patch.object(jobs, '_retry_controllers', side_effect=om_hold.StageDHoldError('held')),
                      contextlib.redirect_stdout(io.StringIO())):
                    self.assertEqual(jobs._run(job2_hold), 1)
                self.assertEqual(lane.load()['status'], 'FORWARD')

                # Point 3: child code 1 with complete matching tx (config_drift) settles HOLD config_drift, not fail child_exit_1
                lane.save({**base_lane, 'owner_job_id': job1_id})
                tx_drift = om_release.Transaction(tx_id, 'dev', '2026-12-28T10:00:00+00:00',
                                                  to_version='5.0.2', source_commit=commit,
                                                  status='complete', completed_at='2026-12-28T10:00:01+00:00',
                                                  config_reconciled=False, pending_activation_unknown=False)
                tx_drift.save()
                with (patch.object(lane, 'AUTO_RETURN_ENABLED', True),
                      patch.object(lane, 'evaluate_and_settle') as ev):
                    jobs._settle_job_lane_on_failure({'id': job1_id, 'kind': 'install'}, child_exit=1)
                ev.assert_not_called()
                self.assertEqual((lane.load()['status'], lane.load()['reason']), ('HOLD', 'config_drift'))

                # Point 3: mismatched Transaction id is never passed to evaluate_and_settle
                lane.save({**base_lane, 'owner_job_id': job1_id})
                tx_other = om_release.Transaction('c' * 32, 'dev', '2026-12-28T10:00:00+00:00', status='complete')
                tx_other.save()
                with patch.object(lane, 'evaluate_and_settle', return_value={'status': 'HOLD'}) as ev:
                    jobs._settle_job_lane_on_failure({'id': job1_id, 'kind': 'install'}, child_exit=1)
                self.assertIsNone(ev.call_args.kwargs['tx'])

    def test_a3_rule3_apply_missing_exception_inactive_om_comms_and_lock_busy_skip(self):
        import io
        import os
        import tempfile
        import om_install as inst
        import om_release_jobs as jobs
        import om_release_lane as lane
        from test_release_transaction import Harness, SOURCE_CHANGE, a_plan

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            rec = root / 'release-lane.json'
            rollback = root / 'rollback'
            rollback.mkdir()
            # Rule 3 (a2.2) + a2.6: apply(missing=True) exception in apply_missing settles HOLD apply_exception,
            # and inactive om-comms.service in unit_baseline is not appended to restarted_units.
            comms_change = om_release.Change(om_release.GENERATED_CONFIG, str(inst.OM_COMMS_SERVICE), 'rewrite', 'unit')
            plan = a_plan([SOURCE_CHANGE, comms_change])
            plan.from_version, plan.to_version, plan.source_sha = '5.0.1', '5.0.2', 'b' * 40
            prep_rec = {
                'schema': 1, 'transaction_id': '7' * 32, 'status': 'FORWARD', 'phase': 'FORWARD',
                'highest_attempted_version': '5.0.2', 'interrupted': False, 'reason': '',
                'unit_baseline': {'states': {om_release.OM_COMMS_UNIT: 'inactive'}},
            }
            with (patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROLLBACK', rollback),
                  patch.object(lane, 'ROOT_UID', os.getuid()), patch.object(lane, 'INSTALL_LANE_ENABLED', True),
                  patch.object(lane, 'check_previous'), patch.object(lane, 'highest_attempted', return_value=None),
                  patch.object(lane, 'prepare', return_value=(prep_rec, set())),
                  patch.object(lane, 'bind'),
                  patch.object(om_release, '_read_control_stop', return_value=('normal', 1)),
                  patch('om_kit.protected_identity', return_value={'commit': 'b' * 40, 'origin': 'checkout'}),
                  patch('om_kit.require_release_base'),
                  patch('om_machine_update.apply_missing', side_effect=RuntimeError('missing boom')),
                  patch.dict(os.environ, {}, clear=False),
                  Harness(plan) as h, contextlib.redirect_stdout(io.StringIO())):
                os.environ.pop('OM_DETACHED_RELEASE', None)
                with self.assertRaisesRegex(RuntimeError, 'missing boom'):
                    om_release.apply('dev', missing=True)
                self.assertEqual((lane.load()['status'], lane.load()['reason']), ('HOLD', 'apply_exception'))
                reconcile_phase = next(ph for ph in h.tx()['phases'] if ph['name'] == 'reconcile-config')
                self.assertNotIn(om_release.OM_COMMS_UNIT, reconcile_phase.get('restarted_units') or [])

            # a2.7: child_exit == InstallLockBusy.exit_code skips settlement and management_lock;
            # missing/unowned lane record also skips management_lock.
            job_dir = root / 'release-jobs' / 'install'
            job_dir.mkdir(parents=True)
            ident = 'b' * 40 + '-' + '9' * 32
            log = job_dir / (ident + '.log')
            log.write_text('busy\n')
            busy_job = {'id': ident, 'kind': 'install', 'commit': 'b' * 40, 'run': 'run_1',
                        'log': str(log), 'created': 1.0, 'state': 'queued', 'step': 'unit start'}
            (job_dir / (ident + '.json')).write_text(json.dumps(busy_job) + '\n')
            with (patch.object(jobs.core, 'VAR', root),
                  patch.object(jobs.core, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch('os.chown'),
                  patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROOT_UID', os.getuid()),
                  patch.object(jobs, 'management_lock') as lock_mock):
                lane.save({'schema': 1, 'transaction_id': '7' * 32, 'owner_job_id': ident,
                           'status': 'FORWARD', 'phase': 'FORWARD', 'highest_attempted_version': '5.0.2',
                           'interrupted': False, 'reason': ''})
                def busy_install(j):
                    j['child_exit'] = jobs.InstallLockBusy.exit_code
                    return 1
                with patch.object(jobs, '_install', side_effect=busy_install):
                    self.assertEqual(jobs._run(busy_job), 1)
                lock_mock.assert_not_called()
                self.assertEqual(lane.load()['status'], 'FORWARD')
                # Unowned record skips management_lock in _settle_job_lane_on_failure
                jobs._settle_job_lane_on_failure({'id': 'b' * 40 + '-' + '0' * 32}, reason='other')
                lock_mock.assert_not_called()

            # Lane OFF: record_rollback_retention runs before write_sweep_ready
            plan_off = a_plan([SOURCE_CHANGE])
            plan_off.from_version, plan_off.to_version, plan_off.source_sha = '5.0.1', '5.0.2', 'b' * 40
            order = []
            with (patch.object(lane, 'INSTALL_LANE_ENABLED', False),
                  patch.object(om_release, '_read_control_stop', return_value=('normal', 1)),
                  patch.object(om_release, 'record_rollback_retention', side_effect=lambda *a, **k: order.append('retention')),
                  patch.object(om_release, 'write_sweep_ready', side_effect=lambda *a, **k: order.append('sweep')),
                  patch('om_kit.protected_identity', return_value={'commit': 'b' * 40, 'origin': 'checkout'}),
                  patch('om_kit.require_release_base'),
                  Harness(plan_off), contextlib.redirect_stdout(io.StringIO())):
                self.assertEqual(om_release.apply('dev'), 0)
            self.assertEqual(order, ['retention', 'sweep'])

    def test_a4_finish_notice_clears_hold_restore_retries_and_direct_lock_busy(self):
        import io
        import os
        import tempfile
        import om_release_jobs as jobs
        import om_release_lane as lane

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            job_dir = root / 'release-jobs' / 'install'
            job_dir.mkdir(parents=True)
            rec = root / 'release-lane.json'
            lock_file = root / 'orca.lock'
            commit = 'b' * 40
            ident = commit + '-' + '4' * 32
            tx_id = 'd' * 32
            log = job_dir / (ident + '.log')
            log.write_text('log output\n')
            retry_cmd = f'sudo omctl host update apply --no-pull --commit {commit} --yes --detach --resume-job {ident}'
            recover_cmd = f'sudo python3 -I /var/lib/om/rollback/kit-1/lib/om_release_lane.py recover --transaction {tx_id}'

            def make_job(state='failed', step='capabilities', *, with_retry=True):
                j = {'id': ident, 'kind': 'install', 'commit': commit, 'run': 'run_1',
                     'transaction': tx_id, 'log': str(log), 'created': 1.0,
                     'state': state, 'step': step}
                if with_retry:
                    j['retry'] = retry_cmd
                (job_dir / (ident + '.json')).write_text(json.dumps(j) + '\n')
                return j

            with (patch.object(jobs.core, 'VAR', root),
                  patch.object(jobs.core, 'LOCKS', {**jobs.core.LOCKS, 'orca': str(lock_file)}),
                  patch.object(jobs.core, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch('os.chown'),
                  patch.object(lane, 'RECORD', rec),
                  patch.object(lane, 'ROOT_UID', os.getuid())):
                # Row 1: malformed capabilities answer -> HOLD already settled -> _finish clears retry & gives apply guidance
                lane.save({'schema': 1, 'transaction_id': tx_id, 'owner_job_id': ident,
                           'status': 'HOLD', 'phase': 'ACCEPT', 'reason': 'capabilities_admission_unreadable',
                           'highest_attempted_version': '5.0.2', 'interrupted': False, 'restore': None})
                j1 = make_job(state='held', step='lead capabilities')
                with patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm1'}) as send:
                    jobs._finish(j1)
                self.assertIsNone(j1['retry'])
                self.assertNotIn('--resume-job', send.call_args.args[3])
                self.assertIn('sudo omctl host update apply', send.call_args.args[3])

                # Row 2: worker killed during projects check -> _finish reconciles FORWARD to HOLD & clears retry
                lane.save({'schema': 1, 'transaction_id': tx_id, 'owner_job_id': ident,
                           'status': 'FORWARD', 'phase': 'FORWARD', 'reason': '',
                           'highest_attempted_version': '5.0.2', 'interrupted': False, 'restore': None})
                j2 = make_job(state='running', step='projects check')
                with patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm2'}) as send:
                    jobs._finish(j2)
                self.assertEqual(lane.load()['status'], 'HOLD')
                self.assertIsNone(j2['retry'])
                self.assertNotIn('--resume-job', send.call_args.args[3])
                self.assertIn('sudo omctl host update apply', send.call_args.args[3])

                # Row 3: failing projects check -> HOLD -> _finish clears retry & gives apply guidance
                lane.save({'schema': 1, 'transaction_id': tx_id, 'owner_job_id': ident,
                           'status': 'HOLD', 'phase': 'FORWARD', 'reason': 'projects check',
                           'highest_attempted_version': '5.0.2', 'interrupted': False, 'restore': None})
                j3 = make_job(state='failed', step='projects check')
                with patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm3'}) as send:
                    jobs._finish(j3)
                self.assertIsNone(j3['retry'])
                self.assertNotIn('--resume-job', send.call_args.args[3])
                self.assertIn('sudo omctl host update apply', send.call_args.args[3])

                # Row 4: RESTORE -> _finish clears retry & names recorded recover command
                lane.save({'schema': 1, 'transaction_id': tx_id, 'owner_job_id': ident,
                           'status': 'RESTORE', 'phase': 'RESTORE', 'reason': 'restore_incomplete',
                           'highest_attempted_version': '5.0.2', 'interrupted': False,
                           'restore': {'recovery_command': recover_cmd}})
                j4 = make_job(state='held', step='lead capabilities')
                with patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm4'}) as send:
                    jobs._finish(j4)
                self.assertIsNone(j4['retry'])
                self.assertNotIn('--resume-job', send.call_args.args[3])
                self.assertIn(recover_cmd, send.call_args.args[3])

                # Row 4b: FAILED_RESTORED -> _finish clears retry & says the earlier version is back
                lane.save({'schema': 1, 'transaction_id': tx_id, 'owner_job_id': ident,
                           'status': 'FAILED_RESTORED', 'phase': 'RESTORE', 'reason': 'affected_service_failed',
                           'highest_attempted_version': '5.0.2', 'interrupted': False, 'restore': None})
                j4b = make_job(state='failed', step='lead capabilities')
                with patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm4b'}) as send:
                    jobs._finish(j4b)
                self.assertIsNone(j4b['retry'])
                self.assertNotIn('--resume-job', send.call_args.args[3])
                self.assertIn('The earlier version is back.', send.call_args.args[3])

                # Row 4c: FAILED -> _finish clears retry & names recorded reason and guide
                lane.save({'schema': 1, 'transaction_id': tx_id, 'owner_job_id': ident,
                           'status': 'FAILED', 'phase': 'RESTORE', 'reason': 'restore_failed',
                           'highest_attempted_version': '5.0.2', 'interrupted': False, 'restore': None})
                j4c = make_job(state='failed', step='lead capabilities')
                with patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm4c'}) as send:
                    jobs._finish(j4c)
                self.assertIsNone(j4c['retry'])
                self.assertNotIn('--resume-job', send.call_args.args[3])
                self.assertIn('restore_failed', send.call_args.args[3])
                self.assertIn('docs/run/MAINTAIN.md', send.call_args.args[3])

                # Row 5: owed controller (FORWARD) -> keeps its --resume-job retry
                lane.save({'schema': 1, 'transaction_id': tx_id, 'owner_job_id': ident,
                           'status': 'FORWARD', 'phase': 'FORWARD', 'reason': '',
                           'highest_attempted_version': '5.0.2', 'interrupted': False, 'restore': None})
                j5 = make_job(state='held', step='controller retry')
                with patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm5'}) as send:
                    jobs._finish(j5)
                self.assertEqual(j5['retry'], retry_cmd)
                self.assertIn('Retry when clear: ' + retry_cmd, send.call_args.args[3])

                # Row 6: lane switched off & no record -> exact today's mail
                rec.unlink()
                j6 = make_job(state='held', step='controller retry')
                with (patch.object(lane, 'INSTALL_LANE_ENABLED', False),
                      patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm6'}) as send):
                    jobs._finish(j6)
                self.assertEqual(j6['retry'], retry_cmd)
                self.assertNotIn('Lane settled', send.call_args.args[3])
                self.assertIn('Retry when clear: ' + retry_cmd, send.call_args.args[3])

                # a3.3: direct InstallLockBusy raised inside _install skips settlement & management_lock
                lane.save({'schema': 1, 'transaction_id': tx_id, 'owner_job_id': ident,
                           'status': 'FORWARD', 'phase': 'FORWARD', 'reason': '',
                           'highest_attempted_version': '5.0.2', 'interrupted': False, 'restore': None})
                j7 = make_job(state='queued', step='unit start')
                with (patch.object(jobs, '_install', side_effect=jobs.InstallLockBusy('lock busy')),
                      patch.object(jobs, 'management_lock') as lock_mock,
                      contextlib.redirect_stderr(io.StringIO())):
                    self.assertEqual(jobs._run(j7), 1)
                lock_mock.assert_not_called()
                self.assertEqual(lane.load()['status'], 'FORWARD')

                # Review a3.1/a2.2: _finish() uses lane._effective_recovery_command(ldata) in
                # pre-handoff RESTORE crash window instead of raw stale snapshot recovery_command
                installed_cmd = f'sudo python3 -I /usr/local/lib/om/lib/om_release_lane.py recover --transaction {tx_id}'
                lane.save({'schema': 1, 'transaction_id': tx_id, 'owner_job_id': ident,
                           'status': 'RESTORE', 'phase': 'RESTORE', 'reason': '',
                           'highest_attempted_version': '5.0.2', 'interrupted': False,
                           'restore': {'installed_path': '/usr/local/lib/om',
                                       'runner_path': '/var/lib/om/rollback/kit-1',
                                       'recovery_command': f'sudo python3 -I /var/lib/om/rollback/kit-1/lib/om_release_lane.py recover --transaction {tx_id}'}})
                j8 = make_job(state='held', step='restore lock busy')
                with (patch.object(lane, 'recovery_step', return_value='restored_unaccepted'),
                      patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm8'}) as send):
                    jobs._finish(j8)
                self.assertIn(installed_cmd, send.call_args.args[3])
                self.assertNotIn('/var/lib/om/rollback/kit-1/lib/om_release_lane.py', send.call_args.args[3])

    def test_a1_2_check_capabilities_preserves_candidate_fields_and_runs_retention_and_a4_1_persists_hold(self):
        import io
        import os
        import tempfile
        import om_release_jobs as jobs
        import om_release_lane as lane

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            tx_path = base / 'tx.json'
            sweep_path = tx_path.with_name(om_release.SWEEP_READY_NAME)
            rec_path = base / 'release-lane.json'
            jobs_dir = base / 'jobs'
            jobs_dir.mkdir()
            tx_id = '9' * 32
            commit = 'c' * 40
            ident = commit + '-' + '9' * 32
            log_path = jobs_dir / (ident + '.log')
            log_path.write_text('ok\n')

            # a1.2: unknown candidate field in release-update-status.json survives _check_capabilities()
            # and record_rollback_retention() runs after detached lane-enabled COMPLETE
            tx_doc = {
                'id': tx_id, 'role': 'dev', 'started_at': '2027-01-02T00:00:00+00:00',
                'completed_at': '2027-01-02T00:00:05+00:00', 'status': 'complete',
                'to_version': '5.0.2', 'source_commit': commit, 'installed_release_changed': True,
                'config_reconciled': True, 'pending_activation_unknown': False,
                'candidate_extra_field': 'keep-me',
            }
            tx_path.write_text(json.dumps(tx_doc, indent=2) + '\n')
            lane_rec = {
                'schema': 1, 'transaction_id': tx_id, 'owner_job_id': ident,
                'status': 'FORWARD', 'phase': 'FORWARD', 'highest_attempted_version': '5.0.2',
                'interrupted': False, 'reason': '', 'restore': None,
            }
            job = {
                'id': ident, 'kind': 'install', 'commit': commit, 'run': 'run_lead',
                'transaction': tx_id, 'log': str(log_path), 'state': 'running', 'created': 1.0,
                'retry': 'sudo omctl host update apply --resume-job ' + ident,
            }
            retention_calls = []

            def fake_retention(tx_obj, installed_p, rollback_p, *, save_tx=True):
                retention_calls.append((tx_obj.id, save_tx))
                tx_obj.rollback_retention = {'removed': [], 'bytes_removed': 0, 'blocked': []}

            with (patch.object(om_release, 'RECORD', tx_path),
                  patch.object(om_release, 'record_rollback_retention', side_effect=fake_retention),
                  patch.object(jobs, '_directory', return_value=jobs_dir),
                  patch.object(jobs.os, 'chown'),
                  patch.object(jobs.core, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(jobs, 'management_lock'),
                  patch.object(jobs, '_completed_transaction', return_value={'id': tx_id, 'status': 'complete', 'source_commit': commit}),
                  patch.object(om_release, '_seat_admission_peer', return_value={'pid': 1}),
                  patch.object(lane, 'RECORD', rec_path),
                  patch.object(lane, 'ROOT_UID', os.getuid()),
                  patch.object(lane, 'INSTALL_LANE_ENABLED', True),
                  patch.object(lane, 'evaluate_and_settle', return_value={'status': 'COMPLETE', 'reason': '', 'record': {}}),
                  patch('om_release.read_release_receipt',
                        side_effect=lambda p, **k: json.loads(pathlib.Path(p).read_text()) if pathlib.Path(p).is_file() else None),
                  contextlib.redirect_stdout(io.StringIO())):
                lane.save(lane_rec)
                self.assertEqual(jobs._check_capabilities(job), 0)
            self.assertEqual(retention_calls, [(tx_id, False)])
            saved_tx = json.loads(tx_path.read_text())
            self.assertEqual(saved_tx.get('candidate_extra_field'), 'keep-me')
            self.assertEqual(saved_tx.get('install_receipt_at'), '2027-01-02T00:00:05+00:00')
            self.assertIn('rollback_retention', saved_tx)
            self.assertTrue(sweep_path.is_file())

            # a4.1: blocking projects check failure with lane enabled immediately persists retry=None
            # and lane_note so replacing release-lane.json before _finish() never sends stale --resume-job
            job2 = {
                'id': ident, 'kind': 'install', 'commit': commit, 'run': 'run_lead',
                'transaction': tx_id, 'log': str(log_path), 'state': 'running', 'created': 2.0,
                'step': 'projects check',
                'retry': 'sudo omctl host update apply --resume-job ' + ident,
            }
            with (patch.object(jobs, '_directory', return_value=jobs_dir),
                  patch.object(jobs.os, 'chown'),
                  patch.object(jobs.core, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(jobs, 'management_lock'),
                  patch.object(lane, 'RECORD', rec_path),
                  patch.object(lane, 'ROOT_UID', os.getuid()),
                  patch.object(lane, 'INSTALL_LANE_ENABLED', True)):
                lane.save(dict(lane_rec))
                jobs._settle_job_lane_on_failure(job2, child_exit=None, reason='projects check')
                self.assertIsNone(job2['retry'])
                self.assertIn('Lane settled HOLD (projects check)', job2['lane_note'])
                # Simulate another apply archiving/replacing release-lane.json before delayed _finish()
                lane.save({
                    'schema': 1, 'transaction_id': '0' * 32, 'owner_job_id': 'other',
                    'status': 'FORWARD', 'phase': 'FORWARD', 'highest_attempted_version': '5.0.3',
                    'interrupted': False, 'reason': '', 'restore': None,
                })
                job2['state'] = 'failed'
                with patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm_a41'}) as send:
                    jobs._finish(job2)
                body = send.call_args.args[3]
                self.assertIn('Lane settled HOLD (projects check)', body)
                self.assertNotIn('--resume-job', body)

                # a1.4: HOLD returned by evaluate_and_settle() in _check_capabilities() also
                # immediately persists retry=None and lane_note so reloading the job for delayed
                # _finish() after journal replacement never advertises stale --resume-job
                job3_id = commit + '-' + '8' * 32
                job3_log = jobs_dir / (job3_id + '.log')
                job3_log.write_text('cap hold\n')
                job3 = {
                    'id': job3_id, 'kind': 'install', 'commit': commit, 'run': 'run_lead',
                    'transaction': tx_id, 'log': str(job3_log), 'state': 'running', 'created': 3.0,
                    'retry': 'sudo omctl host update apply --resume-job ' + job3_id,
                }
                lane.save({**lane_rec, 'owner_job_id': job3_id})
                with (patch.object(om_release, 'RECORD', tx_path),
                      patch.object(om_release, '_seat_admission_peer', return_value={'pid': 1}),
                      patch.object(jobs, '_completed_transaction', return_value={'id': tx_id, 'status': 'complete', 'source_commit': commit}),
                      patch.object(lane, 'evaluate_and_settle',
                                   return_value={'status': 'HOLD', 'reason': 'auto_return_disabled', 'record': {}}),
                      patch('om_release.read_release_receipt',
                            side_effect=lambda p, **k: json.loads(pathlib.Path(p).read_text()) if pathlib.Path(p).is_file() else None),
                      contextlib.redirect_stderr(io.StringIO())):
                    self.assertEqual(jobs._check_capabilities(job3), 1)
                reloaded = json.loads((jobs_dir / (job3_id + '.json')).read_text())
                self.assertIsNone(reloaded['retry'])
                self.assertIn('Lane settled HOLD (auto_return_disabled)', reloaded['lane_note'])
                # Replace release-lane.json before delayed _finish() on the reloaded job
                lane.save({
                    'schema': 1, 'transaction_id': '1' * 32, 'owner_job_id': 'other',
                    'status': 'FORWARD', 'phase': 'FORWARD', 'highest_attempted_version': '5.0.4',
                    'interrupted': False, 'reason': '', 'restore': None,
                })
                with patch('om_admin_fam_pod.send_to_run', return_value={'message': 'm_a14'}) as send:
                    jobs._finish(reloaded)
                body3 = send.call_args.args[3]
                self.assertIn('Lane settled HOLD (auto_return_disabled)', body3)
                self.assertNotIn('--resume-job', body3)

    def test_ordinary_install_lane_off_check_capabilities_preserves_record_under_management_lock(self):
        import contextlib
        import io
        import os
        import om_release_jobs as jobs
        import om_release_lane as lane

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            tx_path = base / 'release-update-status.json'
            sweep_path = base / om_release.SWEEP_READY_NAME
            jobs_dir = base / 'jobs'
            jobs_dir.mkdir()
            commit = 'c' * 40
            tx_id = '6' * 32
            ident = commit + '-' + '5' * 32
            log_path = jobs_dir / (ident + '.log')
            log_path.write_text('ok\n')
            original_tx = {
                'id': tx_id, 'role': 'dev', 'started_at': '2027-01-02T00:00:00+00:00',
                'completed_at': '2027-01-02T00:00:05+00:00', 'status': 'complete',
                'from_version': '5.0.1', 'to_version': '5.0.2', 'source_commit': commit,
                'installed_release_changed': True, 'config_reconciled': True,
                'pending_activation_unknown': False, 'phases': [],
                'seat_admission_peer': None, 'candidate_extra_field': 'ordinary-keep',
            }
            tx_path.write_text(json.dumps(original_tx, indent=2) + '\n')
            job = {
                'id': ident, 'kind': 'install', 'commit': commit, 'run': 'run_lead',
                'transaction': tx_id, 'log': str(log_path), 'state': 'running', 'created': 1.0,
            }
            lock_events = []
            held = {'active': False}

            @contextlib.contextmanager
            def tracked_lock():
                held['active'] = True
                lock_events.append('enter')
                try:
                    yield
                finally:
                    lock_events.append('exit')
                    held['active'] = False

            real_atomic = jobs.core.atomic

            def obs_atomic(path, text, mode=0o644, **kw):
                if pathlib.Path(path) in (tx_path, sweep_path):
                    self.assertTrue(held['active'], f'{path} written outside management_lock')
                    lock_events.append('atomic:' + pathlib.Path(path).name)
                return real_atomic(path, text, mode, **kw)

            def obs_read(p, **kw):
                if pathlib.Path(p) == tx_path:
                    self.assertTrue(held['active'], 'RECORD read outside management_lock')
                    lock_events.append('read:' + pathlib.Path(p).name)
                return json.loads(pathlib.Path(p).read_text()) if pathlib.Path(p).is_file() else None

            with (patch.object(jobs, '_directory', return_value=jobs_dir),
                  patch.object(jobs.os, 'chown'),
                  patch.object(jobs.core, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(jobs, 'management_lock', side_effect=tracked_lock),
                  patch.object(jobs.core, 'atomic', side_effect=obs_atomic),
                  patch.object(om_release, 'atomic', side_effect=obs_atomic),
                  patch.object(jobs, '_completed_transaction', return_value={'id': tx_id, 'status': 'complete', 'source_commit': commit}),
                  patch.object(om_release, 'RECORD', tx_path),
                  patch.object(om_release, '_seat_admission_peer', return_value={'pid': 1}),
                  patch.object(lane, 'RECORD', base / 'missing-lane.json'),
                  patch.object(lane, 'INSTALL_LANE_ENABLED', False),
                  patch('om_release.read_release_receipt', side_effect=obs_read),
                  patch('om_telegram_relay.exchange', return_value={'ok': True, 'capabilities': ['a']}),
                  contextlib.redirect_stdout(io.StringIO())):
                self.assertEqual(jobs._check_capabilities(job), 0)

            saved = json.loads(tx_path.read_text())
            expected = {**original_tx, 'install_receipt_at': '2027-01-02T00:00:05+00:00'}
            self.assertEqual(saved, expected)
            self.assertTrue(sweep_path.is_file())
            self.assertEqual(lock_events[0], 'enter')
            self.assertEqual(lock_events[-1], 'exit')
            self.assertEqual(lock_events.count('enter'), 1)
            self.assertIn('read:release-update-status.json', lock_events)
            self.assertIn('atomic:release-update-status.json', lock_events)
            self.assertIn('atomic:' + om_release.SWEEP_READY_NAME, lock_events)


if __name__ == '__main__':
    unittest.main()
