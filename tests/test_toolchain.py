"""The tool pins and how installed versions are compared against them."""
import ast
import contextlib
import hashlib
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import support
import importlib.util
from celive import requires_live
from support import ROOT


class ToolchainPinTests(unittest.TestCase):
    """Mocked. The repository pins are the authority; the machine is brought to them."""
    def test_oh_my_zsh_pin_is_a_full_commit(self):
        pin=json.loads((ROOT/'kit/templates/toolchain.json').read_text())['oh_my_zsh']
        self.assertRegex(pin['commit'],r'^[0-9a-f]{40}$')
        self.assertTrue(pin['repo'].startswith('https://'))
    def test_compare_flags_drift_and_absence(self):
        import om_toolchain as tc
        from support import tool_metadata
        with patch.object(tc,'_metadata',side_effect=tool_metadata({'oh-my-zsh':'0'*40,'orca':'v0.0.1'})):
            rows=tc.compare(ROOT/'kit')
            supplied=tc.compare(ROOT/'kit',installed_kit='2.16.1',reviewed_kit='2.16.2')
            same=tc.compare(ROOT/'kit',installed_kit='2.16.2',reviewed_kit='2.16.2')
        by={r['tool']:r for r in rows}
        self.assertEqual(by['oh-my-zsh']['verdict'],tc.DRIFTED)
        self.assertEqual(by['orca']['verdict'],tc.DRIFTED)
        self.assertEqual(by['claude']['verdict'],tc.MISSING)
        # The kit answers from the installed tree's record, so a caller that cannot name the
        # installed release gets UNKNOWN, never the reviewed value, which would make the one
        # row whose drift matters most the one row that can never report any.
        self.assertEqual(by['kit']['verdict'],tc.UNKNOWN)
        self.assertIsNone(by['kit']['installed'])
        by_supplied={r['tool']:r for r in supplied}
        self.assertEqual(by_supplied['kit']['verdict'],tc.DRIFTED)
        self.assertEqual(by_supplied['kit']['installed'],'2.16.1')
        self.assertEqual({r['tool']:r for r in same}['kit']['verdict'],tc.CURRENT)
        # A kit difference is never tool drift: no maintenance stage installs one.
        self.assertNotIn('kit',[r['tool'] for r in tc.drifted(supplied)])
        self.assertTrue(tc.drifted(rows))
    def test_compare_is_clean_when_everything_matches(self):
        import om_toolchain as tc
        pins=tc.pins(ROOT/'kit')
        from support import tool_metadata
        with patch.object(tc,'_metadata',side_effect=tool_metadata({
                 'oh-my-zsh':pins['oh_my_zsh']['commit'],'orca':pins['orca'],'hermes':tc.hermes_identity(pins),
                 'claude':pins['claude'],'junie':pins['junie_build'],'agy':pins['agy'],'pnpm':pins['pnpm'],
                 'codex':pins['npm_packages']['@openai/codex'],
                 'vercel':pins['npm_packages']['vercel'],'neonctl':pins['npm_packages']['neonctl'],
                 'node':str(pins['node_major'])})):
            rows=tc.compare(ROOT/'kit')
        self.assertEqual(tc.drifted(rows),[],tc.render(rows))

    def test_report_compares_ordered_pod_profiles_with_installed_seed(self):
        import om_toolchain as tc

        normal = 'review codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high'
        opus, neon = 'antigravity/claude-opus-5-5/high', 'antigravity/gemini-4-neon/high'
        seed = {'review-deep': f'{normal} on-refusal {opus} {neon}'}
        reordered = {'review-deep': f'{normal} on-refusal {neon} {opus}'}
        missing_refusal = {'review-deep': normal}
        with tempfile.TemporaryDirectory() as directory:
            installed = pathlib.Path(directory)
            templates = installed / 'templates'
            templates.mkdir()
            (templates / 'toolchain.json').write_bytes((ROOT / 'kit/templates/toolchain.json').read_bytes())
            (templates / 'pod-profiles.json').write_text(json.dumps({'profiles': seed}))

            with patch.object(tc, 'observations', return_value={}), \
                    patch.object(tc, '_restricted', return_value=False) as restricted, \
                    patch.object(tc, 'as_owner', side_effect=lambda argv: argv), \
                    patch.object(tc, 'capture') as capture:
                for state, profiles, verdict in (
                    ('ok', seed, tc.CURRENT), ('ok', reordered, tc.DRIFTED),
                    ('ok', missing_refusal, tc.DRIFTED), ('invalid', seed, tc.UNKNOWN),
                ):
                    with self.subTest(verdict=verdict):
                        capture.return_value = (0, json.dumps({'status': state, 'profiles': profiles}))
                        rows = tc.compare(installed, profile_drift=True)
                        names = [row['tool'] for row in rows]
                        self.assertEqual(names.count('pod-profiles'), 1)
                        row = rows[names.index('pod') + 1]
                        self.assertEqual((row['tool'], row['verdict']), ('pod-profiles', verdict))
                        self.assertEqual(capture.call_args.args[0][-3:],
                                         [str(tc.HOME / '.local/bin/pod'), 'config', '--json'])
                        self.assertNotIn(row, tc.drifted(rows))
                capture.reset_mock()
                self.assertNotIn('pod-profiles', [row['tool'] for row in tc.compare(installed)])
                restricted.return_value = True
                rows = tc.compare(installed, profile_drift=True)
                row = next(row for row in rows if row['tool'] == 'pod-profiles')
                self.assertEqual(row['verdict'], tc.UNKNOWN)
                capture.assert_not_called()

    def test_agy_metadata_and_derived_pins(self):
        import om_toolchain as tc
        import om_machine_update as mu
        with tempfile.TemporaryDirectory() as d:
            layout = Layout(d)
            with contextlib.ExitStack() as stack:
                for p in layout.patches():
                    stack.enter_context(p)
                self.assertEqual(tc._metadata('agy')['state'], 'missing')
                layout.agy('1.5.14')
                self.assertEqual(tc._metadata('agy'), tc.seen('1.5.14', 'metadata'))
                layout.launchers['agy'].unlink()
                weird = layout.home / 'weird-agy'
                weird.write_text('bin')
                layout.launchers['agy'].symlink_to(weird)
                self.assertEqual(tc._metadata('agy')['state'], 'unknown')
                layout.launchers['agy'].unlink()
                other_versions = layout.home / 'other/versions/1.5.14/agy'
                other_versions.parent.mkdir(parents=True)
                other_versions.write_text('bin')
                layout.launchers['agy'].symlink_to(other_versions)
                self.assertEqual(tc._metadata('agy')['state'], 'unknown')
                # derived_pins when agy moves
                doc = {'agy': '1.5.14', 'agy_url': 'old', 'agy_sha512': '0' * 128, 'agy_sha256': '0' * 64}
                pub = {'version': '1.5.15', 'url': mu.AGY_URL_PREFIX + '1.5.15-1/linux-x64/cli_linux_x64.tar.gz', 'sha512': 'a' * 128}
                with patch.object(mu, 'agy_published', return_value=pub), \
                     patch.object(mu, '_owner_file_sha256', return_value='b' * 64):
                    extra, errors = tc.derived_pins(doc, [{'path': ['agy'], 'reviewed': '1.5.14', 'candidate': '1.5.15'}])
                self.assertEqual(errors, [])
                self.assertEqual({tuple(p['path']): p['candidate'] for p in extra},
                                 {('agy_url',): pub['url'], ('agy_sha512',): pub['sha512'], ('agy_sha256',): 'b' * 64})
                with patch.object(mu, 'agy_published', return_value=dict(pub, version='1.5.99')):
                    extra, errors = tc.derived_pins(doc, [{'path': ['agy'], 'reviewed': '1.5.14', 'candidate': '1.5.15'}])
                self.assertEqual(extra, [])
                self.assertTrue(errors)


class Layout:
    """A home with the declared launchers laid out as the installers leave them."""

    def __init__(self, d):
        import om_toolchain as tc
        self.home = pathlib.Path(d)
        self.npm = self.home / '.npm-global'
        self.launchers = dict(tc.LAUNCHERS, claude=self.home / '.local/bin/claude', junie=self.home / '.local/bin/junie',
                              agy=self.home / '.local/bin/agy',
                              **{k: self.npm / 'bin' / ('neonctl' if k == 'neonctl' else k) for k in tc.NPM_PACKAGES})
        (self.home / '.local/bin').mkdir(parents=True)
        (self.npm / 'bin').mkdir(parents=True)

    def claude(self, version='2.1.283'):
        target = self.home / '.local/share/claude/versions' / version
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('bin')
        self.launchers['claude'].symlink_to(target)

    def agy(self, version='1.5.14'):
        target = self.home / '.local/share/agy/versions' / version / 'agy'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('bin')
        self.launchers['agy'].symlink_to(target)

    def npm_tool(self, tool, version, tree=None):
        import om_toolchain as tc
        base = self.npm / 'ce-tools' / tree / 'node_modules' if tree else self.npm / 'lib/node_modules'
        pkg = base / tc.NPM_PACKAGES[tool]
        (pkg / 'bin').mkdir(parents=True, exist_ok=True)
        (pkg / 'package.json').write_text(json.dumps({'name': tc.NPM_PACKAGES[tool], 'version': version}))
        (pkg / 'bin/cli.js').write_text('js')
        self.launchers[tool].symlink_to(pkg / 'bin/cli.js')

    def patches(self):
        import om_toolchain as tc
        return [patch.object(tc, 'LAUNCHERS', self.launchers), patch.object(tc, 'NPM_PREFIX', self.npm),
                patch.object(tc, 'HOME', self.home)]


class InspectionTests(unittest.TestCase):
    """Phase 8: inside a Hermes observation, update status called seven owner tools missing and the
    machine lock drifted; the owner's own check found every one of them working."""

    def observe(self, layout, tool, execute=False, restricted=False, capture=None):
        import om_toolchain as tc
        with contextlib.ExitStack() as stack:
            for p in layout.patches():
                stack.enter_context(p)
            stack.enter_context(patch.object(tc, '_restricted', return_value=restricted))
            calls = stack.enter_context(patch.object(tc, 'capture', side_effect=capture or (lambda argv, **kw: (0, ''))))
            return tc.observe(tool, execute), calls

    def test_identity_comes_from_files_and_runs_nothing(self):
        import om_toolchain as tc
        with tempfile.TemporaryDirectory() as d:
            layout = Layout(d)
            layout.claude('2.1.283')
            layout.npm_tool('codex', '0.157.1')
            layout.npm_tool('pnpm', '12.6.0', tree='0123456789abcdef')      # the locked tree
            for tool, want in (('claude', '2.1.283'), ('codex', '0.157.1'), ('pnpm', '12.6.0')):
                found, calls = self.observe(layout, tool)
                self.assertEqual(found, tc.seen(want, 'metadata'))
                calls.assert_not_called()

    def test_absent_and_broken_are_proven_missing(self):
        with tempfile.TemporaryDirectory() as d:
            layout = Layout(d)
            found, _ = self.observe(layout, 'claude')
            self.assertEqual((found['state'], found['reason'][-9:]), ('missing', 'is absent'))
            layout.launchers['codex'].symlink_to(layout.npm / 'lib/node_modules/@openai/codex/gone.js')
            found, _ = self.observe(layout, 'codex')
            self.assertEqual((found['state'], found['reason'][-11:]), ('missing', 'broken link'))
            (layout.home / '.local/share/junie').mkdir(parents=True)
            layout.launchers['junie'].write_text('#!/bin/sh')
            found, _ = self.observe(layout, 'junie')
            self.assertEqual(found['state'], 'missing')
            self.assertIn('incomplete Junie installation', found['reason'])

    def test_a_working_junie_and_a_link_loop(self):
        import om_toolchain as tc
        with tempfile.TemporaryDirectory() as d:
            layout = Layout(d)
            build = layout.home / '.local/share/junie/versions/3419.7'
            build.mkdir(parents=True)
            (layout.home / '.local/share/junie/current').symlink_to(build)
            layout.launchers['junie'].write_text('#!/bin/bash')
            self.assertEqual(self.observe(layout, 'junie')[0], tc.seen('3419.7', 'metadata'))
            loop = layout.launchers['claude']
            loop.symlink_to(loop.with_name('claude-2'))
            loop.with_name('claude-2').symlink_to(loop)
            found, _ = self.observe(layout, 'claude')
            self.assertEqual((found['state'], found['reason'][-9:]), ('missing', 'link loop'))

    def test_a_missing_directory_in_a_sandbox_proves_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            layout = Layout(d)
            layout.launchers['codex'] = layout.home / 'gone/bin/codex'
            self.assertEqual(self.observe(layout, 'codex')[0]['state'], 'missing')
            self.assertEqual(self.observe(layout, 'codex', restricted=True)[0]['state'], 'unknown')

    def test_a_directory_that_cannot_be_read_proves_nothing(self):
        import om_toolchain as tc
        with tempfile.TemporaryDirectory() as d:
            layout = Layout(d)
            with patch.object(tc.os, 'access', return_value=False):
                found, _ = self.observe(layout, 'claude')
            self.assertEqual(found['state'], 'unknown')
            with patch('pathlib.Path.lstat', side_effect=PermissionError(13, 'denied')):
                found, _ = self.observe(layout, 'codex')
            self.assertEqual(found['state'], 'unknown')
            self.assertIn('PermissionError', found['reason'])

    def test_a_restricted_context_never_runs_owner_code(self):
        import om_toolchain as tc
        with tempfile.TemporaryDirectory() as d:
            layout = Layout(d)
            layout.npm_tool('pnpm', '12.6.0')
            found, calls = self.observe(layout, 'pnpm', execute=True, restricted=True)
            # Review: asked to run, a restricted context must not pass its files off as a run.
            self.assertEqual((found['state'], found['value']), ('unknown', None))
            self.assertIn('files show 12.6.0; not executed', found['reason'])
            calls.assert_not_called()
            self.assertEqual(self.observe(layout, 'pnpm', restricted=True)[0]['value'], '12.6.0', 'reading still works')

    def test_execution_must_agree_and_a_failure_is_not_absence(self):
        import om_toolchain as tc
        with tempfile.TemporaryDirectory() as d:
            layout = Layout(d)
            layout.npm_tool('vercel', '60.1.3')
            found, calls = self.observe(layout, 'vercel', execute=True, capture=lambda argv, **kw: (0, 'Vercel CLI 60.1.3'))
            self.assertEqual(found, tc.seen('60.1.3', 'executable'))
            argv = calls.call_args[0][0]
            self.assertEqual(argv[-4:], ['/usr/bin/env', 'PATH=/usr/local/bin:/usr/bin', str(layout.launchers['vercel']),
                                         '--version'], 'a root-owned PATH for #!/usr/bin/env node')
            for answer in ((127, 'TimeoutExpired: timed out'), (1, 'boom'), (0, 'Vercel CLI 61.0.0')):
                with self.subTest(answer):
                    found, _ = self.observe(layout, 'vercel', execute=True, capture=lambda argv, **kw: answer)
                    self.assertEqual(found['state'], 'unknown')

    def test_agy_pins_refuse_in_place_update_and_probe_disables_updater(self):
        import om_toolchain as tc
        kit = pathlib.Path(__file__).resolve().parents[1] / 'kit'
        doc = tc.pins(kit)
        with tempfile.TemporaryDirectory() as directory:
            layout = Layout(directory)
            layout.agy('1.5.22')
            found, calls = self.observe(layout, 'agy', execute=True, capture=lambda argv, **kw: (0, '1.5.24'))
        self.assertEqual(found['state'], 'unknown')
        self.assertIn('AGY_CLI_DISABLE_AUTO_UPDATE=true', calls.call_args.args[0])
        self.assertIn('runs 1.5.24, installed folder says 1.5.22', found['reason'])
        snapshot = {tool: tc.seen(str(pin), 'fixture') for _, tool, pin in tc.pin_entries(doc)}
        snapshot['agy'] = found
        with patch.object(tc, 'observations', return_value=snapshot), \
                patch.object(tc, 'pod_material', return_value=doc['pod']):
            observed, newer, older, errors = tc.inspect_pins(doc)
        self.assertEqual((observed['agy'], newer, older), (None, [], []))
        self.assertEqual(errors, ['agy: ' + found['reason']])

    def test_unknown_is_neither_missing_nor_drift_and_absence_still_is(self):
        import om_toolchain as tc
        import om_machine_update as mu
        pins = tc.pins(ROOT / 'kit')
        blind = lambda tool: tc.unknown('not inspectable here: PermissionError')
        with patch.object(tc, '_metadata', side_effect=blind):
            rows = tc.compare(ROOT / 'kit', installed_kit='2.16.2', reviewed_kit='2.16.2')
        self.assertEqual({r['verdict'] for r in rows if r['tool'] != 'kit'}, {tc.UNKNOWN})
        self.assertEqual(tc.drifted(rows), [])
        self.assertIn('not tested', tc.render(rows))
        with tempfile.TemporaryDirectory() as d:
            lock = pathlib.Path(d) / 'lock.json'
            lock.write_text(json.dumps({'schema_version': 1, 'versions': {'claude': pins['claude'], 'codex': '0.157.1'}}))
            with patch.object(mu, 'LOCK', lock), patch.object(mu, 'package_versions', return_value={}):
                self.assertEqual(mu.lock_status(rows)['status'], 'PARTIAL')
                gone = [dict(r, installed=None, verdict=tc.MISSING) if r['tool'] == 'claude' else r for r in rows]
                self.assertEqual(mu.lock_status(gone)['drift'], ['claude'])
                moved = [dict(r, installed='9.9.9', verdict=tc.DRIFTED) if r['tool'] == 'codex' else r for r in rows]
                self.assertEqual(mu.lock_status(moved)['drift'], ['codex'])

    def test_status_never_executes_what_workers_could_have_written(self):
        import om_toolchain as tc
        commands = []
        with patch.object(tc, 'capture', side_effect=lambda argv, **kw: commands.append(argv) or (0, 'v24.1.0')):
            tc.compare(ROOT / 'kit', installed_kit='x', reviewed_kit='x')
        self.assertEqual(commands, [['/usr/bin/node', '--version']])


class DerivedPinTests(unittest.TestCase):
    """A version is never published without the exact bytes a replay will demand."""

    def test_digests_move_with_their_versions_and_are_checked_first(self):
        import om_toolchain as tc
        import om_machine_update as mu
        import om_orca_update
        doc = {'claude_sha256': 'a' * 64, 'junie_sha256': 'b' * 64, 'orca_sha256': 'c' * 64}
        newer = [{'path': ['claude'], 'candidate': '2.1.290'}, {'path': ['junie_build'], 'candidate': '3500.1'},
                 {'path': ['orca'], 'candidate': 'v1.5.0'}]
        with patch.object(mu, 'claude_digest', return_value='d' * 64), patch.object(mu, '_owner_file_sha256', return_value='d' * 64), \
             patch.object(mu, 'junie_published', return_value={'version': '3500.1', 'sha256': 'e' * 64}) as junie, \
             patch.object(om_orca_update, 'release_by_tag', return_value={'sha256': 'f' * 64, 'size': 3}):
            extra, errors = tc.derived_pins(doc, newer)
        self.assertEqual(errors, [])
        self.assertEqual({p['path'][0]: p['candidate'] for p in extra},
                         {'claude_sha256': 'd' * 64, 'junie_sha256': 'e' * 64, 'orca_sha256': 'f' * 64, 'orca_size': 3})
        junie.assert_called_once_with('3500.1')
        # The installed Claude must be the binary Anthropic publishes, or nothing is offered.
        with patch.object(mu, 'claude_digest', return_value='d' * 64), patch.object(mu, '_owner_file_sha256', return_value='9' * 64):
            extra, errors = tc.derived_pins(doc, newer[:1])
        self.assertEqual(extra, [])
        self.assertIn('not the binary Anthropic publishes', errors[0])
        with patch.object(mu, 'claude_digest', return_value='d' * 64), patch.object(mu, '_owner_file_sha256', return_value=None):
            extra, errors = tc.derived_pins(doc, newer[:1])
        self.assertEqual(extra, [])
        self.assertIn('cannot be read as a regular file of the owner', errors[0])
        self.assertEqual(tc.derived_pins(doc, [{'path': ['npm_packages', 'vercel'], 'candidate': '1'}]), ([], []))

    def test_derived_pins_failure_is_isolated_per_tool(self):
        import om_toolchain as tc
        import om_machine_update as mu
        import om_orca_update
        doc = tc.pins(ROOT / 'kit')
        seen = {name: value for _, name, value in tc.pin_entries(doc)}
        seen['claude'] = '9.9.9'
        seen['agy'] = '9.9.9'
        seen['orca'] = 'v9.9.9'
        snapshot = {name: tc.seen(value, 'test') for name, value in seen.items()}
        pub_agy = {'version': '9.9.10',
                   'url': mu.AGY_URL_PREFIX + '9.9.10-1/linux-x64/cli_linux_x64.tar.gz',
                   'sha512': 'e' * 128}
        with patch.object(tc, 'observations', return_value=snapshot), \
                patch.object(tc, 'pod_material', return_value=doc['pod']), \
                patch.object(mu, 'claude_digest', return_value='d' * 64), \
                patch.object(mu, '_owner_file_sha256', return_value='d' * 64), \
                patch.object(mu, 'agy_published', return_value=pub_agy), \
                patch.object(om_orca_update, 'published_release', return_value={'sha256': 'f' * 64, 'size': 3}):
            observed, newer, older, errors = tc.inspect_pins(doc)
        self.assertEqual(older, [])
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0].startswith('agy: digests: '))
        self.assertIn('Google publishes Antigravity CLI 9.9.10, not 9.9.9', errors[0])
        self.assertTrue(tc.is_tool_digest_error(errors[0]))
        paths = {tuple(pin['path']) for pin in newer}
        self.assertNotIn(('agy',), paths)
        self.assertNotIn(('agy_url',), paths)
        self.assertNotIn(('agy_sha512',), paths)
        self.assertNotIn(('agy_sha256',), paths)
        self.assertTrue({('claude',), ('claude_sha256',), ('orca',), ('orca_sha256',), ('orca_size',)} <= paths)
        rows = {row['tool']: row for row in tc.pin_report(doc, observed, newer, older, errors)}
        self.assertEqual(rows['agy']['state'], 'blocked')
        self.assertIn('Google publishes Antigravity CLI 9.9.10, not 9.9.9', rows['agy']['reason'])
        self.assertEqual(rows['claude']['state'], 'included')
        self.assertEqual(rows['orca']['state'], 'included')
        self.assertEqual(rows['pod']['state'], 'unchanged')

    def test_published_metadata_is_parsed_strictly(self):
        import om_machine_update as mu
        info = '\n'.join(json.dumps(r) for r in (
            {'version': '3419.7', 'platform': 'linux-amd64', 'sha256': '7' * 64},
            {'version': '3420.1', 'platform': 'linux-amd64', 'sha256': '8' * 64},
            {'version': '3421.0', 'platform': 'linux-aarch64', 'sha256': '9' * 64},
            {'version': 'bad', 'platform': 'linux-amd64', 'sha256': '1' * 64})) + '\nnot json\n'
        with patch.object(mu, 'fetch', return_value=info.encode()):
            self.assertEqual(mu.junie_published(), {'version': '3420.1', 'sha256': '8' * 64})
            self.assertEqual(mu.junie_published('3419.7')['sha256'], '7' * 64)
            with self.assertRaisesRegex(ValueError, 'lists no linux-amd64 Junie 1.0'):
                mu.junie_published('1.0')
        manifest = {'platforms': {'linux-x64': {'checksum': '5' * 64}, 'darwin-arm64': {'checksum': '6' * 64}}}
        with patch.object(mu, 'fetch', side_effect=[b'2.1.290\n', json.dumps(manifest).encode()]):
            self.assertEqual(mu.claude_latest(), {'version': '2.1.290', 'sha256': '5' * 64})
        with patch.object(mu, 'fetch', return_value=b'<html>blocked</html>'):
            with self.assertRaisesRegex(ValueError, 'exact latest'):
                mu.claude_latest()
        with patch.object(mu, 'fetch', return_value=json.dumps({'platforms': {}}).encode()):
            with self.assertRaisesRegex(ValueError, 'No published linux-x64'):
                mu.claude_digest('2.1.290')


#: Published Pod 0.23.0 (C1). The tree records the root VERSION and skills/pod at 065f589.
#: Its 41 bundle files match the installed digest. Paths starting with / are repository-relative.
POD_023_COMMIT = '065f589d744a5bf5ce2b1f01cc6be597c1b2ace9'
POD_023_DIGEST = '2c5a77bd97159b76d8a96055f52d4d7bcbe8412bfde3860892d89413feccbbd6'
POD_023_TREE = (
    ('/VERSION', '100644', 'blob', 'ca222b7cf394c7e48e13308f41fb4c49478f6e12'),
    ('/skills', '040000', 'tree', '2745f32783cb7f7542f9af21a98b4783c0420581'),
    ('/skills/pod', '040000', 'tree', '9e3f488b82f32e02020da69d407af07cbaaf0ad3'),
    ('SKILL.md', '100644', 'blob', '064717a139f2a75ad40a8e1e8f93f8c4cc10c0f2'),
    ('VERSION', '120000', 'blob', '558194c5a5a5f9a8073664b7c2b1d0e533058088'),
    ('__init__.py', '100644', 'blob', '169723dabf22a1055223c53a3f4f2cc076b78837'),
    ('__main__.py', '100644', 'blob', 'eb53e2f31b2f703ad32ef64b8a41faa3e7d18e08'),
    ('agents', '040000', 'tree', '70f2a3ebad72a475764116e59405bc4db0920ba6'),
    ('agents/openai.yaml', '100644', 'blob', '1489a294dea8db66c80fcee112beb681a88a9481'),
    ('bundle.py', '100644', 'blob', '172a36521ef9cf2368caacfed9ada5fcc1ed0f9d'),
    ('cleanup.py', '100644', 'blob', '902cd7412d0a1071e05f4bca455199a42c68826b'),
    ('cli.py', '100644', 'blob', 'a52c910a427b8b7b98e9c251a8bff58c538bbdf5'),
    ('commands.py', '100644', 'blob', '36ab5bfaf2ff2e8a8a30f9a29bd6fefeb5d0420f'),
    ('errors.py', '100644', 'blob', 'ec28bed47c73772fe586925e93a5125707d4700e'),
    ('gate.py', '100644', 'blob', 'd0d3777050ed1a0a8d0c8256302501bcc9e0efd5'),
    ('github.py', '100644', 'blob', 'fe9e69a9db9b79df04d61f313a6eb6258870dee0'),
    ('gitio.py', '100644', 'blob', 'e2733fafe431c5a82cdd18be2251ed8659abb890'),
    ('installer.py', '100644', 'blob', 'ca8134adaa99f2ddf73ffc655e9d452e0d97c3c5'),
    ('issue.py', '100644', 'blob', '08a8f2899f880723b10a8b0b4af2e5973a910e55'),
    ('log.py', '100644', 'blob', '9084c85704cfa12791038252b4b17f44b06bcef7'),
    ('maintenance.py', '100644', 'blob', '9e8539e7d17b644a6d79461a61d7ce341e73bded'),
    ('models', '040000', 'tree', '2e21a057a457dd6479db14541fa41c5ab7e0d2c3'),
    ('models/__init__.py', '100644', 'blob', '0ec67a894c3aa4c32098fe2bc9ab71c3cbf8a361'),
    ('models/adapters.py', '100644', 'blob', 'f15b62651efc4459e0450833ee4cba6e984b212c'),
    ('models/cli.py', '100644', 'blob', '96191cfa9ab4183095441eee4f042a1329c8fd3a'),
    ('models/edit.py', '100644', 'blob', '23ceaa23c5dd6e980ff488c97a5bbc5adb5a89c6'),
    ('models/leaderboard.py', '100644', 'blob', 'ae76a43d3076c2955f5f8a9b1a3e9d891119df04'),
    ('models/registry.json', '100644', 'blob', 'e94489aa3879c44851406f8c542f41312f70604c'),
    ('models/registry.py', '100644', 'blob', '7586cb8192b8702ad8eaa27725a6e6aa019bc9fc'),
    ('models/snapshot.py', '100644', 'blob', '5a84b623379645f434fd220e47dcd78c781a0efb'),
    ('models/table.py', '100644', 'blob', '620f374cfb797428be6480c418bea1050de3e85e'),
    ('models/tui.py', '100644', 'blob', '63099c215f2c3ca59a60fdb43a14fd83830e0e59'),
    ('models/view.py', '100644', 'blob', '75cc9b00b2d4d0a20976ac025e86ec986f7ad1a0'),
    ('orca.py', '100644', 'blob', 'ef91b5cfc9b4ed7ee7a77356d1ed03132b264668'),
    ('paths.py', '100644', 'blob', 'd6e7ecb21261ef6723233a349279c44fefe8711a'),
    ('project.py', '100644', 'blob', '5024da002ed52efbbed2013e2996216464e63595'),
    ('proof.py', '100644', 'blob', 'a41cf177758e1254c6e05e80092a9000ea8a36c3'),
    ('references', '040000', 'tree', '0e4ddfc3f3b2cb3c4acb5a2d8238d24fd0e29317'),
    ('references/eel-template.md', '100644', 'blob', '6098d26e7829e0fb65772b8d936bae3df3246c27'),
    ('references/pes-template.md', '100644', 'blob', '22dbd5a555ce44ea30b1be6ca6448fc104ac1357'),
    ('references/seal-template.md', '100644', 'blob', '2ee60f5cd386764a793a1e591c2c620829f4a25a'),
    ('routefile.py', '100644', 'blob', 'c0c5bbd8a4c77954d57ba05d1b7b6bc0274188d4'),
    ('scripts', '040000', 'tree', '449610b2aaf04890d9dada45ca8290863946aa2d'),
    ('scripts/pod.py', '100755', 'blob', 'c5740885cf00a43dd6a7d122d8e204e53a46363b'),
    ('skill_validation.py', '100644', 'blob', '2204bac64e89cdf07cdb5f78d1e3b0c6cee62604'),
    ('state.py', '100644', 'blob', '73318ba5e07c224925f24a9b86c7e5beee9179af'),
    ('verifier.py', '100644', 'blob', '67212ab2cdc0a7cc9b55d9fe327a1eeff6e8d445'),
    ('yamlsubset.py', '100644', 'blob', 'de9ea51b2481beff998ef3911f0e5c3779cad3fd'),
)
POD_022_TREE = POD_023_TREE


class PodPinTests(unittest.TestCase):
    def setUp(self):
        import hashlib
        import om_toolchain as tc
        self.tc = tc
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = pathlib.Path(temporary.name)
        patcher = patch.object(tc, 'HOME', self.home)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = self.home / '.agents/skills/pod'
        # The installed bundle holds the real Pod 0.22.3 file names (POD_022_TREE). Their bytes are placeholders,
        # so no test depends on Pod's source text, and nothing in them may run. Pod's own cache sits beside them.
        self.files = {name: b'placeholder ' + name.encode() + b'\n' for name, _, kind, _ in POD_022_TREE
                      if kind == 'blob' and not name.startswith('/')}
        self.files.update({'VERSION': b'0.8.0\n', 'SKILL.md': b'Fixture skill\n',
                           'bundle.py': b"raise RuntimeError('never execute bundle code')\n",
                           '__init__.py': b"raise RuntimeError('never import Pod')\n", 'scripts/pod.py': b'fixture\n'})
        digest = hashlib.sha256()
        for name, data in sorted(self.files.items()):
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            digest.update(name.encode() + b'\0' + len(data).to_bytes(8, 'big') + data)
        self.digest = digest.hexdigest()
        (self.root / '__pycache__').mkdir()
        (self.root / '__pycache__/cli.cpython-314.pyc').write_bytes(b'compiled cache, never bundle material')
        self.record = self.home / '.local/share/pod/install.json'
        self.record.parent.mkdir(parents=True)
        self.record.write_text(json.dumps({'schema': 'pod-install/v1', 'status': 'installed',
                                          'target': {'version': '0.8.0', 'digest': self.digest}}))
        self.pin = {'repo': 'https://github.com/j3w1/pod.git', 'commit': 'a' * 40,
                    'version': '0.6.6', 'bundle_digest': 'b' * 64}

    def archive(self, files=None, version_link=None, root_version=None):
        import io
        import tarfile
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode='w:gz') as archive:
            for name, data in (self.files if files is None else files).items():
                member = tarfile.TarInfo('published/skills/pod/' + name)
                if name == 'VERSION' and version_link is not None:
                    member.type = tarfile.SYMTYPE
                    member.linkname = version_link
                    archive.addfile(member)
                    continue
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
            if root_version is not None:
                member = tarfile.TarInfo('published/VERSION')
                member.size = len(root_version)
                archive.addfile(member, io.BytesIO(root_version))
        return output.getvalue()

    @staticmethod
    def oid(data):
        import hashlib
        return hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()

    def tree(self, files=None, version_link=False):
        """A published commit's recursive tree holding these bundle files (default: the installed ones); with
        version_link, skills/pod/VERSION is the reviewed ../../VERSION link and the bytes sit in the root VERSION."""
        entries = [{'path': 'skills/pod/' + name, 'sha': self.oid(data), 'type': 'blob', 'mode': '100644'}
                   for name, data in (self.files if files is None else files).items()]
        if version_link:
            version = next(entry for entry in entries if entry['path'] == 'skills/pod/VERSION')
            entries.append(dict(version, path='VERSION'))
            version.update(mode='120000', sha=self.oid(b'../../VERSION'))
        return {'truncated': False, 'tree': entries}

    def github(self, head, trees, histories=None, other=None):
        """A fake GitHub API answering by request: published main's head, each commit's tree (`other` for any
        commit not named), the path histories as {(path, page): [commits]}, and ancestry against main. Any other
        request fails the test. Returns the replacement for om_machine_update._command and the requests seen."""
        import urllib.parse
        requests = []

        def command(argv):
            self.assertEqual(argv[:2], ['gh', 'api'])
            url = argv[2]
            requests.append(url)
            if url == 'repos/j3w1/pod/commits/main':
                return json.dumps({'sha': head})
            if url.startswith('repos/j3w1/pod/git/trees/'):
                commit, _, query = url.removeprefix('repos/j3w1/pod/git/trees/').partition('?')
                self.assertEqual(query, 'recursive=1')
                return json.dumps(trees[commit] if commit in trees or other is None else other)
            if url.startswith('repos/j3w1/pod/commits?'):
                query = urllib.parse.parse_qs(url.partition('?')[2])
                # Every history is read from published main, a page of at most 100 at a time.
                self.assertEqual((query['sha'], query['per_page']), ([head], ['100']))
                key = (query['path'][0], int(query['page'][0]))
                return json.dumps([{'sha': commit} for commit in (histories or {}).get(key, [])])
            if url.startswith('repos/j3w1/pod/compare/'):
                commit, _, target = url.removeprefix('repos/j3w1/pod/compare/').partition('...')
                self.assertEqual(target, 'main')
                return json.dumps({'status': 'identical' if commit == head else 'ahead',
                                   'merge_base_commit': {'sha': commit}})
            raise AssertionError('unexpected GitHub request ' + url)
        return command, requests

    def test_actual_bundle_bytes_are_read_without_execution(self):
        material = self.tc.pod_material()
        self.assertEqual(material['bundle_digest'], self.digest)
        with patch.object(self.tc, 'capture') as execute:
            observation = self.tc.observe('pod', execute=True)
        execute.assert_not_called()
        self.assertEqual((observation['value'], observation['bundle_digest']), ('0.8.0', self.digest))

    def test_a_marker_cannot_hide_changed_bytes_or_a_symlink(self):
        (self.root / 'scripts/pod.py').write_bytes(b'changed')
        self.assertEqual(self.tc.observe('pod')['state'], 'unknown')
        (self.root / 'scripts/pod.py').unlink()
        (self.root / 'scripts/pod.py').symlink_to(self.root / '__init__.py')
        self.assertEqual(self.tc.observe('pod')['state'], 'unknown')

    def installer_digest(self):
        """Pod 0.22's installer.bundle_files and bundle_digest (j3w1/pod 4c5e358), restated over this bundle."""
        import hashlib
        import os
        names = []
        for directory, subdirs, files in os.walk(self.root):
            subdirs[:] = [name for name in subdirs if name != '__pycache__']
            names += [(pathlib.Path(directory) / name).relative_to(self.root).as_posix() for name in files
                      if name == 'VERSION' or name.endswith(('.py', '.md', '.json', '.yaml'))]
        digest = hashlib.sha256()
        for name in sorted(names):
            data = (self.root / name).read_bytes()
            digest.update(name.encode() + b'\0' + len(data).to_bytes(8, 'big') + data)
        return digest.hexdigest()

    def record_installed(self, digest):
        self.record.write_text(json.dumps({'schema': 'pod-install/v1', 'status': 'installed',
                                          'target': {'version': '0.8.0', 'digest': digest}}))

    def test_the_file_list_is_the_one_pods_installer_walks(self):
        """Pod 0.22 lists nothing by hand: the bundle is VERSION and every .py/.md/.json/.yaml file outside
        __pycache__, and its digest is the installer's own formula over exactly those files."""
        material = self.tc.pod_material()
        self.assertEqual(material['bundle_digest'], self.installer_digest())
        self.assertEqual(set(material['blobs']), {'skills/pod/' + name for name in self.files})
        self.assertEqual(len(material['blobs']), 41)
        # What the installer leaves out changes nothing: its caches at any depth and files of other kinds.
        (self.root / 'models/__pycache__').mkdir()
        (self.root / 'models/__pycache__/registry.cpython-314.pyc').write_bytes(b'cache')
        (self.root / 'NOTES.txt').write_bytes(b'not bundle material')
        self.assertEqual(self.tc.pod_material()['bundle_digest'], self.digest)
        # One more bundle file is another bundle, which the native record does not name.
        (self.root / 'references/extra.md').write_bytes(b'one more reference\n')
        self.assertEqual(self.tc.observe('pod')['state'], 'unknown')
        self.record_installed(self.installer_digest())
        self.assertEqual(self.tc.pod_material()['bundle_digest'], self.installer_digest())
        # A bundle without the launcher's script is no Pod bundle, whatever the record says.
        (self.root / 'scripts/pod.py').unlink()
        self.record_installed(self.installer_digest())
        with self.assertRaisesRegex(ValueError, 'unsafe/incomplete Pod bundle names'):
            self.tc.pod_material()

    def test_a_linked_directory_or_cache_in_the_bundle_is_refused(self):
        outside = self.home / 'outside'
        outside.mkdir()
        (outside / 'hidden.py').write_bytes(b'code no digest covers')
        for name in ('models/linked', '__pycache__'):
            with self.subTest(name=name):
                link = self.root / name
                if link.is_dir() and not link.is_symlink():
                    (link / 'cli.cpython-314.pyc').unlink()
                    link.rmdir()
                link.symlink_to(outside, target_is_directory=True)
                with self.assertRaisesRegex(ValueError, 'is a link'):
                    self.tc.pod_material()
                self.assertEqual(self.tc.observe('pod')['state'], 'unknown')
                link.unlink()

    def test_source_pin_moves_atomically_after_exact_published_byte_verification(self):
        import om_machine_update as mu
        commit = 'c' * 40
        command, requests = self.github(commit, {commit: self.tree()})
        with patch.object(mu, '_command', side_effect=command), \
                patch.object(mu, 'fetch', return_value=self.archive()) as fetch:
            result = self.tc.published_pod_pin('0.8.0', self.pin['repo'])
        self.assertEqual(result, dict(self.pin, commit=commit, version='0.8.0', bundle_digest=self.digest))
        self.assertEqual(fetch.call_args.args[0], 'https://codeload.github.com/j3w1/pod/tar.gz/' + commit)
        # Published main holds the bundle itself: no history is walked.
        self.assertEqual(requests, ['repos/j3w1/pod/commits/main', 'repos/j3w1/pod/git/trees/' + commit + '?recursive=1',
                                    'repos/j3w1/pod/compare/' + commit + '...main'])
        doc = self.tc.pins(ROOT / 'kit')
        doc['pod'] = self.pin
        observed = {name: value for _, name, value in self.tc.pin_entries(doc)}
        observed['pod'] = '0.8.0'
        with patch.object(self.tc, 'observations', return_value={name: {'value': value} for name, value in observed.items()}), \
                patch.object(self.tc, 'published_pod_pin', return_value=result), \
                patch.object(self.tc, 'derived_pins', return_value=([], [])):
            _, newer, older, errors = self.tc.inspect_pins(doc)
        self.assertEqual((older, errors), ([], []))
        self.assertEqual(newer, [{'path': ['pod'], 'reviewed': self.pin, 'candidate': result}])
        self.assertEqual(mu.with_pins(doc, newer)['pod'], result)

    def test_proxy_blob_ids_do_not_replace_full_bundle_sha256_verification(self):
        import om_machine_update as mu
        commit = 'c' * 40
        for contents, reason in ((dict(self.files, **{'scripts/pod.py': b'not the installed material'}), 'SHA256 differs'),
                                 ({}, 'published bundle is incomplete')):
            command, requests = self.github(commit, {commit: self.tree()})
            with self.subTest(reason), patch.object(mu, '_command', side_effect=command), \
                    patch.object(mu, 'fetch', return_value=self.archive(contents)):
                with self.assertRaisesRegex(ValueError, reason):
                    self.tc.published_pod_pin('0.8.0', self.pin['repo'])
            # Matching blob ids led to the archive, and its failure ends the lookup: no other candidate, no ancestry.
            self.assertEqual(requests, ['repos/j3w1/pod/commits/main', 'repos/j3w1/pod/git/trees/' + commit + '?recursive=1'])

    def test_published_root_version_link_verifies_the_installed_regular_bundle(self):
        import om_machine_update as mu
        commit = 'c' * 40
        linked = self.tree(version_link=True)
        command, _ = self.github(commit, {commit: linked})
        with patch.object(mu, '_command', side_effect=command), patch.object(mu, 'fetch',
                return_value=self.archive(version_link='../../VERSION', root_version=self.files['VERSION'])):
            pin = self.tc.published_pod_pin('0.8.0', self.pin['repo'])
        self.assertEqual(pin, dict(self.pin, commit=commit, version='0.8.0', bundle_digest=self.digest))

        for root_mode in ('120000', '160000'):
            command, _ = self.github(commit, {commit: dict(linked, tree=[
                dict(entry, mode=root_mode) if entry['path'] == 'VERSION' else entry for entry in linked['tree']])})
            with self.subTest(root_mode=root_mode), patch.object(mu, '_command', side_effect=command), \
                    patch.object(mu, 'fetch') as fetch:
                with self.assertRaisesRegex(ValueError, 'target is not a regular file'):
                    self.tc.published_pod_pin('0.8.0', self.pin['repo'])
                fetch.assert_not_called()

    def test_a_root_version_only_release_at_published_main_is_pinned(self):
        """Pod 0.21.2: the release changed only the root VERSION that skills/pod/VERSION links to, so the bundle's
        own path history lists only older material, and published main is the commit that holds the release."""
        import om_machine_update as mu
        head, older, bump = 'e' * 40, 'f' * 40, 'b' * 40
        previous = dict(self.files, VERSION=b'0.7.9\n')
        trees = {head: self.tree(version_link=True),
                 older: self.tree(previous, version_link=True),
                 # The bump was made beside a bundle change merged from main, so only the merge holds both.
                 bump: self.tree(dict(self.files, **{'SKILL.md': b'Earlier skill\n'}), version_link=True)}
        command, requests = self.github(head, trees, {('skills/pod', 1): [older], ('VERSION', 1): [bump]})
        with patch.object(mu, '_command', side_effect=command), patch.object(mu, 'fetch',
                return_value=self.archive(version_link='../../VERSION', root_version=self.files['VERSION'])) as fetch:
            pin = self.tc.published_pod_pin('0.8.0', self.pin['repo'])
        self.assertEqual(pin, dict(self.pin, commit=head, version='0.8.0', bundle_digest=self.digest))
        fetch.assert_called_once_with('https://codeload.github.com/j3w1/pod/tar.gz/' + head, limit=32 * 1024 * 1024)
        self.assertEqual(requests[-1], 'repos/j3w1/pod/compare/' + head + '...main')

    def test_a_retained_older_release_is_still_found_after_main_moves(self):
        """The installed release is a root-VERSION-only bump that main has since moved past: neither main nor the
        bundle's own history holds it, the root VERSION history does, and each commit is read once."""
        import om_machine_update as mu
        head, newer, older, next_bump, release = 'a1' * 20, 'a2' * 20, 'a3' * 20, 'a4' * 20, 'a5' * 20
        changed = dict(self.files, **{'SKILL.md': b'Next skill\n'}, VERSION=b'0.8.1\n')
        trees = {head: self.tree(changed, version_link=True),
                 newer: self.tree(changed, version_link=True),
                 older: self.tree(dict(self.files, VERSION=b'0.7.9\n'), version_link=True),
                 next_bump: self.tree(dict(self.files, VERSION=b'0.8.1\n'), version_link=True),
                 release: self.tree(version_link=True)}
        histories = {('skills/pod', 1): [head, newer, older], ('VERSION', 1): [next_bump, release, older]}
        command, requests = self.github(head, trees, histories)
        with patch.object(mu, '_command', side_effect=command), patch.object(mu, 'fetch',
                return_value=self.archive(version_link='../../VERSION', root_version=self.files['VERSION'])) as fetch:
            pin = self.tc.published_pod_pin('0.8.0', self.pin['repo'])
        self.assertEqual(pin, dict(self.pin, commit=release, version='0.8.0', bundle_digest=self.digest))
        fetch.assert_called_once_with('https://codeload.github.com/j3w1/pod/tar.gz/' + release, limit=32 * 1024 * 1024)
        trees_read = [url for url in requests if '/git/trees/' in url]
        self.assertEqual(len(trees_read), len(set(trees_read)))
        self.assertEqual(trees_read, ['repos/j3w1/pod/git/trees/' + commit + '?recursive=1'
                                      for commit in (head, next_bump, newer, release)])
        self.assertEqual(requests[-1], 'repos/j3w1/pod/compare/' + release + '...main')

    def test_published_history_stays_inside_its_bounds_and_publishes_nothing_past_them(self):
        import om_machine_update as mu
        head = 'c' * 40
        unrelated = self.tree(dict(self.files, VERSION=b'0.7.9\n'), version_link=True)

        def pages_read(requests):
            listed = [url for url in requests if url.startswith('repos/j3w1/pod/commits?')]
            return {'skills/pod': sum('path=skills%2Fpod&' in url for url in listed),
                    'VERSION': sum('path=VERSION&' in url for url in listed)}
        # Distinct commits: the aggregate cap ends the lookup at 400 inspections, published main included,
        # whether both histories are long or one is.
        for full, pages in ((('skills/pod', 'VERSION'), {'skills/pod': 2, 'VERSION': 2}),
                            (('VERSION',), {'skills/pod': 1, 'VERSION': 4})):
            histories = {(path, page): ['%040x' % (index * 1000 + page * 100 + row) for row in range(100)]
                         for index, path in enumerate(('skills/pod', 'VERSION')) for page in range(1, 6)
                         if path in full}
            command, requests = self.github(head, {}, histories, other=unrelated)
            with self.subTest(full=full), patch.object(mu, '_command', side_effect=command), \
                    patch.object(mu, 'fetch') as fetch:
                with self.assertRaisesRegex(ValueError, 'candidates exceed the bounded inspection coverage of 400 commits'):
                    self.tc.published_pod_pin('0.8.0', self.pin['repo'])
                fetch.assert_not_called()
            self.assertEqual(self.tc.POD_PIN_CANDIDATES, 400)
            self.assertEqual(pages_read(requests), pages)
            self.assertEqual(sum('/git/trees/' in url for url in requests), 400)
            self.assertFalse(any(url.startswith('repos/j3w1/pod/compare/') for url in requests))
        # A history that keeps listing the same commits costs no inspections; its own four-page bound ends it.
        repeated = ['%040x' % (500 + row) for row in range(100)]
        command, requests = self.github(head, {}, {('VERSION', page): repeated for page in range(1, 6)}, other=unrelated)
        with patch.object(mu, '_command', side_effect=command), patch.object(mu, 'fetch') as fetch:
            with self.assertRaisesRegex(ValueError, 'history exceeds the bounded inspection coverage'):
                self.tc.published_pod_pin('0.8.0', self.pin['repo'])
            fetch.assert_not_called()
        self.assertEqual(pages_read(requests), {'skills/pod': 1, 'VERSION': 4})
        self.assertEqual(sum('/git/trees/' in url for url in requests), 101)

    def test_unavailable_or_malformed_published_history_refuses(self):
        import om_machine_update as mu
        head = 'c' * 40
        unrelated = self.tree(dict(self.files, VERSION=b'0.7.9\n'), version_link=True)
        for reply, reason in (({'message': 'Not Found'}, 'coverage is unavailable'),
                              ([{'sha': 'd' * 40}] * 101, 'coverage is unavailable'),
                              ([{'sha': 'd' * 40}, {'sha': 'D' * 40}], 'commit identity is malformed'),
                              ([{'sha': 'd' * 40}, 'e' * 40], 'commit identity is malformed')):
            command, _ = self.github(head, {}, other=unrelated)

            def answer(argv, command=command, reply=reply):
                return json.dumps(reply) if 'path=VERSION&' in argv[2] else command(argv)
            with self.subTest(reason=reason, reply=reply), patch.object(mu, '_command', side_effect=answer), \
                    patch.object(mu, 'fetch') as fetch:
                with self.assertRaisesRegex(ValueError, reason):
                    self.tc.published_pod_pin('0.8.0', self.pin['repo'])
                fetch.assert_not_called()
        command, _ = self.github('C' * 40, {})
        with patch.object(mu, '_command', side_effect=command):
            with self.assertRaisesRegex(ValueError, 'main identity is malformed'):
                self.tc.published_pod_pin('0.8.0', self.pin['repo'])
        command, _ = self.github(head, {}, {('skills/pod', 1): ['d' * 40]}, other=unrelated)
        with patch.object(mu, '_command', side_effect=command), patch.object(mu, 'fetch') as fetch:
            with self.assertRaisesRegex(ValueError, 'do not match a retained published main bundle'):
                self.tc.published_pod_pin('0.8.0', self.pin['repo'])
            fetch.assert_not_called()

    def test_version_link_never_follows_an_arbitrary_target_or_hides_changed_bytes(self):
        material = self.tc.pod_material()
        for target, root_version, reason in (
                ('../../../VERSION', self.files['VERSION'], 'unsafe'),
                ('/etc/passwd', self.files['VERSION'], 'unsafe'),
                ('../../VERSION', None, 'target is missing'),
                ('../../VERSION', b'0.8.1\n', 'SHA256 differs')):
            with self.subTest(target=target, root_version=root_version):
                with self.assertRaisesRegex(ValueError, reason):
                    self.tc.verify_pod_archive(self.archive(version_link=target, root_version=root_version), material)

    def test_version_link_target_cannot_be_a_link_or_duplicate_archive_member(self):
        import io
        import tarfile
        material = self.tc.pod_material()
        original = self.archive(version_link='../../VERSION')
        for kind in ('link', 'duplicate'):
            with self.subTest(kind=kind):
                output = io.BytesIO()
                with tarfile.open(fileobj=io.BytesIO(original), mode='r:gz') as source, \
                        tarfile.open(fileobj=output, mode='w:gz') as archive:
                    for member in source:
                        archive.addfile(member, source.extractfile(member) if member.isfile() else None)
                    member = tarfile.TarInfo('published/VERSION')
                    if kind == 'link':
                        member.type = tarfile.LNKTYPE
                        member.linkname = 'published/skills/pod/VERSION'
                        archive.addfile(member)
                    else:
                        member.size = len(self.files['VERSION'])
                        archive.addfile(member, io.BytesIO(self.files['VERSION']))
                        archive.addfile(member, io.BytesIO(self.files['VERSION']))
                with self.assertRaisesRegex(ValueError, 'unsafe'):
                    self.tc.verify_pod_archive(output.getvalue(), material)

    def test_truncated_source_coverage_and_same_version_changes_block_publication(self):
        import om_machine_update as mu
        head, listed = 'c' * 40, 'd' * 40
        unrelated = self.tree(dict(self.files, VERSION=b'0.7.9\n'), version_link=True)
        # A truncated tree refuses at published main and at a commit from either history alike.
        for trees, histories in (({head: {'truncated': True, 'tree': []}}, None),
                                 ({head: unrelated, listed: dict(self.tree(), truncated=True)},
                                  {('skills/pod', 1): [listed]}),
                                 ({head: unrelated, listed: dict(self.tree(), truncated=True)},
                                  {('VERSION', 1): [listed]})):
            command, _ = self.github(head, trees, histories)
            with self.subTest(histories=histories), patch.object(mu, '_command', side_effect=command), \
                    patch.object(mu, 'fetch') as fetch:
                with self.assertRaisesRegex(ValueError, 'coverage is incomplete'):
                    self.tc.published_pod_pin('0.8.0', self.pin['repo'])
                fetch.assert_not_called()
        doc = self.tc.pins(ROOT / 'kit')
        doc['pod'] = dict(self.pin, version='0.8.0')
        observed = {name: value for _, name, value in self.tc.pin_entries(doc)}
        with patch.object(self.tc, 'observations', return_value={name: {'value': value} for name, value in observed.items()}), \
                patch.object(self.tc, 'derived_pins', return_value=([], [])):
            _, newer, _, errors = self.tc.inspect_pins(doc)
        self.assertEqual(newer, [])
        self.assertIn('same-version Pod bytes differ', errors[0])

    def test_duplicate_and_nonregular_published_members_are_refused(self):
        import om_machine_update as mu
        head, listed = 'c' * 40, 'd' * 40
        tree = self.tree()
        unrelated = self.tree(dict(self.files, VERSION=b'0.7.9\n'), version_link=True)
        for entries, reason in ((tree['tree'] + [tree['tree'][0]], 'duplicated'),
                                ([dict(entry, mode='120000') for entry in tree['tree']], 'not a regular file'),
                                ([dict(entry, sha=self.oid(b'../../../VERSION')) if entry['mode'] == '120000' else entry
                                  for entry in self.tree(version_link=True)['tree']], 'not a regular file')):
            for trees, histories in (({head: dict(tree, tree=entries)}, None),
                                     ({head: unrelated, listed: dict(tree, tree=entries)}, {('VERSION', 1): [listed]})):
                command, _ = self.github(head, trees, histories)
                with self.subTest(reason=reason, histories=histories), \
                        patch.object(mu, '_command', side_effect=command), patch.object(mu, 'fetch') as fetch:
                    with self.assertRaisesRegex(ValueError, reason):
                        self.tc.published_pod_pin('0.8.0', self.pin['repo'])
                    fetch.assert_not_called()

    def test_a_published_commit_with_one_more_bundle_file_holds_another_bundle(self):
        import om_machine_update as mu
        head = 'c' * 40
        more = dict(self.files, **{'references/extra.md': b'one more reference\n'})
        command, _ = self.github(head, {head: self.tree(more)})
        with patch.object(mu, '_command', side_effect=command), patch.object(mu, 'fetch') as fetch:
            with self.assertRaisesRegex(ValueError, 'do not match a retained published main bundle'):
                self.tc.published_pod_pin('0.8.0', self.pin['repo'])
            fetch.assert_not_called()
        # What the installer leaves out is still the installed bundle: a cache, another kind of file, the rest
        # of the repository.
        tree = self.tree()
        tree['tree'] += [{'path': path, 'sha': self.oid(path.encode()), 'type': 'blob', 'mode': '100644'}
                         for path in ('skills/pod/__pycache__/cli.cpython-314.pyc', 'skills/pod/NOTES.txt',
                                      'docs/architecture.md', 'install.sh')]
        command, _ = self.github(head, {head: tree})
        with patch.object(mu, '_command', side_effect=command), patch.object(mu, 'fetch', return_value=self.archive()):
            self.assertEqual(self.tc.published_pod_pin('0.8.0', self.pin['repo'])['commit'], head)
        # The archive is held to the same list.
        material = self.tc.pod_material()
        with self.assertRaisesRegex(ValueError, 'holds a file the installed bundle lacks'):
            self.tc.verify_pod_archive(self.archive(more), material)
        self.tc.verify_pod_archive(self.archive(dict(self.files, **{
            '__pycache__/cli.cpython-314.pyc': b'cache', 'NOTES.txt': b'other'})), material)

    def test_pin_lookup_matches_a_real_published_tree(self):
        """The recorded tree exercises file-list, regular-file, blob-ID and ancestry checks offline."""
        import om_machine_update as mu
        pin = {'repo': 'https://github.com/j3w1/pod.git', 'commit': POD_023_COMMIT,
               'version': '0.23.0', 'bundle_digest': POD_023_DIGEST}
        entries = [{'path': name[1:] if name.startswith('/') else 'skills/pod/' + name, 'mode': mode, 'type': kind,
                    'sha': sha} for name, mode, kind, sha in POD_023_TREE]
        root_version = next(sha for name, _, _, sha in POD_023_TREE if name == '/VERSION')
        installed = {'version': pin['version'], 'bundle_digest': pin['bundle_digest'],
                     'blobs': {'skills/pod/' + name: root_version if name == 'VERSION' else sha
                               for name, _, kind, sha in POD_023_TREE if kind == 'blob' and not name.startswith('/')}}
        self.assertEqual({entry['path'] for entry in entries if entry['type'] == 'blob'
                          and entry['path'].startswith('skills/pod/')
                          and self.tc.pod_bundle_name(entry['path'].removeprefix('skills/pod/'))}, set(installed['blobs']))
        command, requests = self.github(POD_023_COMMIT, {POD_023_COMMIT: {'truncated': False, 'tree': entries}})
        with patch.object(self.tc, 'pod_material', return_value=installed), \
                patch.object(mu, '_command', side_effect=command), \
                patch.object(mu, 'fetch', return_value=b'published archive') as fetch, \
                patch.object(self.tc, 'verify_pod_archive') as archive:
            self.assertEqual(self.tc.published_pod_pin(pin['version'], pin['repo']), pin)
        fetch.assert_called_once_with('https://codeload.github.com/j3w1/pod/tar.gz/' + POD_023_COMMIT,
                                      limit=32 * 1024 * 1024)
        archive.assert_called_once_with(b'published archive', installed)
        self.assertEqual(requests[-1], 'repos/j3w1/pod/compare/' + POD_023_COMMIT + '...main')

    @requires_live
    def test_the_reviewed_pod_pin_is_found_in_its_real_published_tree(self):
        """Read the configured pin and verify its exact published tree and bundle."""
        import base64
        import om_machine_update as mu

        pin = self.tc.pins(ROOT / 'kit')['pod']
        self.tc.verify_pod_published(pin)
        commit = pin['commit']
        repo = 'repos/j3w1/pod'
        tree = json.loads(mu._command(['gh', 'api', f'{repo}/git/trees/{commit}?recursive=1']))
        self.assertIs(tree['truncated'], False)
        blobs = {row['path']: row['sha'] for row in tree['tree'] if row['type'] == 'blob'
                 and row['path'].startswith('skills/pod/')
                 and self.tc.pod_bundle_name(row['path'].removeprefix('skills/pod/'))}
        self.assertIn('skills/pod/VERSION', blobs)
        version = json.loads(mu._command(['gh', 'api', f'{repo}/contents/skills/pod/VERSION?ref={commit}']))
        self.assertEqual(version['encoding'], 'base64')
        self.assertEqual(base64.b64decode(version['content']).decode('ascii').strip(), pin['version'])
        archive = mu.fetch('https://codeload.github.com/j3w1/pod/tar.gz/' + commit, limit=32 * 1024 * 1024)
        self.tc.verify_pod_archive(archive, {'blobs': blobs, 'bundle_digest': pin['bundle_digest']})

    def test_a_source_removed_from_published_main_cannot_be_published(self):
        import om_machine_update as mu
        pin = dict(self.pin, commit='c' * 40)
        for response in ({'status': 'diverged', 'merge_base_commit': {'sha': 'c' * 40}},
                         {'status': 'ahead', 'merge_base_commit': {'sha': 'd' * 40}}, []):
            with self.subTest(response=response), patch.object(mu, '_command', return_value=json.dumps(response)):
                with self.assertRaisesRegex(ValueError, 'not retained'):
                    self.tc.verify_pod_published(pin)

    def test_every_tool_has_one_explicit_pin_comparison(self):
        doc = self.tc.pins(ROOT / 'kit')
        seen = {name: value for _, name, value in self.tc.pin_entries(doc)}
        seen['hermes'] = None
        seen['pod'] = '0.8.0'
        newer = [{'path': ['pod'], 'candidate': {}, 'reviewed': doc['pod']}]
        rows = self.tc.pin_report(doc, seen, newer, [], [])
        by_tool = {row['tool']: row for row in rows}
        self.assertEqual(len(by_tool), len(rows))
        self.assertEqual(by_tool['hermes']['state'], 'skipped')
        self.assertEqual(by_tool['pod']['state'], 'included')
        self.assertEqual(by_tool['codex']['state'], 'unchanged')
        rows = self.tc.pin_report(doc, seen, newer, [], ['pod: exact bundle unavailable'])
        self.assertEqual(next(row for row in rows if row['tool'] == 'pod')['state'], 'blocked')


class InstalledVersionTests(unittest.TestCase):
    def test_numeric_and_prerelease_ordering(self):
        from om_toolchain import version_order
        for old, new in [('1.9.0', '1.10.0'), ('v1.4.9', 'v1.4.10'), ('3419.7', '3419.10'),
                         ('24', '25'), ('1.0.0-rc.2', '1.0.0-rc.10'), ('1.0.0-rc.10', '1.0.0')]:
            with self.subTest(old=old, new=new):
                self.assertEqual(version_order(new, old, 'tool'), 1)
                self.assertEqual(version_order(old, new, 'tool'), -1)
        self.assertEqual(version_order('1.0.0+new', '1.0.0+old', 'tool'), 0)
        for value in (None, 'unknown', '1.0.0-rc..1'):
            with self.assertRaises(ValueError):
                version_order(value, '1.0.0', 'tool')

    def test_probe_retains_prerelease(self):
        import om_toolchain as tc
        with patch.object(tc, '_metadata', return_value=tc.seen('1.2.3-rc.2+build', 'metadata')), \
             patch.object(tc, '_restricted', return_value=False), \
             patch.object(tc, 'capture', return_value=(0, 'codex-cli 1.2.3-rc.2+build')):
            self.assertEqual(tc.observe('codex', execute=True), tc.seen('1.2.3-rc.2+build', 'executable'))

    def test_commit_order_requires_ancestry(self):
        import om_toolchain as tc
        for codes, result in [([0, 1], 1), ([1, 0], -1)]:
            with patch.object(tc, 'capture', side_effect=[(rc, '') for rc in codes]):
                self.assertEqual(tc.version_order('a' * 40, 'b' * 40, 'oh-my-zsh'), result)
        for codes in ([1, 1], [128, 128]):
            with patch.object(tc, 'capture', side_effect=[(rc, '') for rc in codes]):
                with self.assertRaises(ValueError):
                    tc.version_order('a' * 40, 'b' * 40, 'oh-my-zsh')


#: Frozen Pod 0.23.115 source import (#442, part of #260 stage 1).
#: Recorded directly from j3w1/pod at commit 27b88a53a33bd16c5dfcfee460bba7592db54d9e (never derived from kit/lib/pod).
#: Each row is (relative_path, source_mode, dest_mode, sha256, git_blob_sha1) mapping skills/pod/<rel> -> kit/lib/pod/<rel>.
#: Only VERSION changes type: skills/pod/VERSION (120000 -> ../../VERSION) is materialized as a regular 100644 file
#: holding the exact root VERSION bytes (blob b92c33529ef0d165fbe25e45d90df647b417e42a).
POD_IMPORT_REPO = 'https://github.com/j3w1/pod.git'
POD_IMPORT_COMMIT = '27b88a53a33bd16c5dfcfee460bba7592db54d9e'
POD_IMPORT_VERSION = '0.23.115'
POD_IMPORT_DIGEST = '97e4d4abe7db92ff68573ae07f98301ab5aa83f61a55bea4ac0a07aa8bb574c8'
POD_IMPORT_LICENSE_BLOB = 'c564043ce5df2c440ad5e9bce07deff942b21b27'
#: Reviewed OS distribution edits over the frozen 39-file map (#469, #530); the other 34 files remain byte-identical.
POD_MANAGED_SOURCE_DIGEST = '64d19cabdef3299139b6c056b9a793e0bdefd16f59bb6d069958397afb69ebe6'
POD_DISTRIBUTION_EDITS = {
    '__init__.py': (
        '778317a173ea75b9097547fc4ce0734cb489d2802ab01b08f7a523af2a1e1b59',
        '4fe69bfa80048646bca8fa2e67c16a8c823f5514',
        'Acquire shared .runtime.lock on direct import',
    ),
    'cli.py': (
        'bb7fa4ee4f778f4848346ae48b34dbbcb0364448569f789d63d0e04138948db9',
        'c33a9d48b215c91d02f7e9e37b6b716885132220',
        'Point `pod update` CLI help to OS update command',
    ),
    'installer.py': (
        '3add651edefc93cbce72ea6f5fcd96645f79213bebe39b0ad977e973eb921b4e',
        'c50386c982b39358472be4d87ccde57674d20a57',
        'Remove separate-repo download/npx installer and refuse standalone install/update unconditionally with OS repair command',
    ),
    'maintenance.py': (
        'f5a3c5f042bed86808c1f1f6e7245b7bcc2810eca1823e89ea2d4b85ac71436b',
        'b3a0af652b4455957377ba0cfd672e631a6c88cb',
        'Doctor OS repair advice for every carried copy and unconditional OS-only refusal on maintenance.update()',
    ),
    'scripts/pod.py': (
        'debae0a00f0f53a541c80579a68018484b8d439649ffc7712d267f0d706b0d8e',
        '491648ab3e467f050e9d40a470986c9c7b6b5e72',
        'Acquire shared .runtime.lock before first import and emit OS repair advice when managed',
    ),
}
POD_IMPORT_FILES = (
    ('SKILL.md', '100644', '100644', 'd999ad9b26552c44660e6867c38cdbcbe6136f960f60716b64a4a72ba2b9a084', '21b418a972831bcb2b5810b9b98b3609c33449a3'),
    ('VERSION', '120000', '100644', '890354a19195c9a92fbb849bb35cd4759edc014b442bac926a1683b2a2ec18f6', 'b92c33529ef0d165fbe25e45d90df647b417e42a'),
    ('__init__.py', '100644', '100644', '81b3844e176ee711eb233e30c67299bc289122cb636ea0f16fe3d42443c6f408', '169723dabf22a1055223c53a3f4f2cc076b78837'),
    ('__main__.py', '100644', '100644', '935a1c1166b0c1ea35a82256345000bf2c73ded718d77773bc27a71ecce28f7d', 'eb53e2f31b2f703ad32ef64b8a41faa3e7d18e08'),
    ('agents/openai.yaml', '100644', '100644', 'c7659af986585ea733cd9bb80f4b7db1a33765827838c3c88bbebd9bfb28ccc2', '1489a294dea8db66c80fcee112beb681a88a9481'),
    ('bundle.py', '100644', '100644', 'f7ebc7c16433016ec890b8436dfe471df851502189585043acfbd559f916a1fd', '172a36521ef9cf2368caacfed9ada5fcc1ed0f9d'),
    ('capacity.py', '100644', '100644', '28404077c28f9ab8bc4787f7efafda6093f933dfb88d62e30532cf34b4f1d9a6', '191603b1d1b91f9145a62ddaf89cf18513c27aa6'),
    ('cleanup.py', '100644', '100644', 'b0442f32f68d1352621aa520f112e91ffe701c6c4a9d65d3715991f061017da9', 'b162b9a00fae48524631ceb829a2fb77488d8a16'),
    ('cli.py', '100644', '100644', '41e7267786315365a289dbeeb5914d6e364309410d393a103dc5a5f3aac5c11c', '77dfa36b33495829244d0953040c9faf4427e81a'),
    ('commands.py', '100644', '100644', 'b4dd3720da089cc3a82ecc3280a4f88a36c74b8bb003c440792c43e2d71ece70', 'd7d9c4ae9cb79c513bc90f3848d739e4ac1db2c7'),
    ('ending.py', '100644', '100644', 'e313653030e356dbe87096872ddba87a26d4586914d5520997b8a3f4564d200a', 'b421d66b9766b0d5184dd7b88285378514a95d0f'),
    ('errors.py', '100644', '100644', '8d580bab28741047c8e2702a9153f1e13289745635df56ee2da72dcc28e18af4', 'ec28bed47c73772fe586925e93a5125707d4700e'),
    ('gate.py', '100644', '100644', '2ef3a4623682012ec57bc3e68aadc70afe721118a71da06d6d58ff1f9ae89d16', '79238d25dc0c2c8a6e840dc2841a9615ac794e84'),
    ('github.py', '100644', '100644', 'b9d0047863a094966428c173c51320bab1373116f3ff58fd4297d1f8fe8ee1bc', 'e082712ec678ce05f30888067e1149428cd9943a'),
    ('gitio.py', '100644', '100644', '23eb76a11ee5bac7762f9221bea21c318b157d81828aedb8cf24ee332bd82829', '0bda53774cf09ab8946a5083ec51f5e5f3e4bd13'),
    ('installer.py', '100644', '100644', '92bc38842326d35cda211c7e4f7bb68b785116b638bcdf032936db29fac85e5e', '1d561e585c599760ebd234ae80b459d1f80e3c8e'),
    ('issue.py', '100644', '100644', '0e44ba07e05bc69cd42bf28438e9c17f9b213ad3588f8c93b41555425297cb48', '29ad9e564dbb8c73bb1e0db6e3acd281c6a328c4'),
    ('log.py', '100644', '100644', '647bfa667888db51ebb5e0bc4d56bff21cfa9eadc91664d5404449cf13b86a22', '0b48d4911474e8ba5206dec7b86d014b7d567dec'),
    ('maintenance.py', '100644', '100644', '03c78b785295c9147358b6bbd7e2d7ea1f75a342dd89e5a66d3e8c2e4ade634a', '7acf973e4ed9f3c5be73a2f4349b828a18670ca3'),
    ('models/__init__.py', '100644', '100644', '3194de32915c1860c84a2cef7ae8e6f289173b69de1da68d7a8dec036d3a52c7', '98e493986220e46b7a7e59d1d0d7f48adf6d183a'),
    ('models/cli.py', '100644', '100644', '724b939146043859c8b829bba58b08dee69c54c187eabd5c6039d6fda67a3e5a', '8675fd3da1b484209607953a2a6b6c8f29000870'),
    ('models/edit.py', '100644', '100644', 'adb0c4f56c96a57a5c04641a75a95f3bc34cf1665fd69a2e2bc1f46ddfebf09f', '8a04dd193b7571c4b70589c4fd43e35513ddf041'),
    ('models/registry.json', '100644', '100644', '7bf394b6f32e69f3d3f8c1539386a62290edbcf4e14d4a31df330c9aba055872', '6008d66e5da181563deb62e9970cb0df49297bdd'),
    ('models/registry.py', '100644', '100644', '4f37ab229ef6b1fdbcf0a6553ac18772cbfbb7c393e895e95dcb5b97d0aced8e', '44a3008239ac052b7917847ebcd8b6eb69274fde'),
    ('orca.py', '100644', '100644', '44851286b920d2ce1e5e75d39726c2e15b56ec3feca675447117de1075396bbf', '2f6f829c0a717b95bcd859cc3d9723697d7d3999'),
    ('overlays.py', '100644', '100644', '33784569249aa9aaace522ec6d809952eb802f5bd86bb9833aa43d6139aa2aa5', '9419205ec4a0e2ca893d23b90c83a29d192260ae'),
    ('paths.py', '100644', '100644', 'ba432f0801e290700900a96186efb8f41554690422d8021e48b20656539eb305', 'd6e7ecb21261ef6723233a349279c44fefe8711a'),
    ('project.py', '100644', '100644', '3f0bcef2fbb06415e83507b15f88a7bcea4466f6d64377ca8433fbf0d0c33421', '5b543e307bc495be30e34b6bfc9753d726ff8cbf'),
    ('proof.py', '100644', '100644', 'd8ca061983bb12edef6126637b2825da10c5fa6d2c37b456588995599a0ca412', '3d9e137e54eb1dc65c8c68bf5707b07491805e26'),
    ('references/eel-template.md', '100644', '100644', 'c4444caf77f4540250fb01101c9eaed15ac1a79d778617ef0dfa0085d3d05b30', '6098d26e7829e0fb65772b8d936bae3df3246c27'),
    ('references/pes-template.md', '100644', '100644', 'ab97681336fff530f41907c4ff36d7e4fba64b0bb13ca7e4373b5f41f70d85cc', '22dbd5a555ce44ea30b1be6ca6448fc104ac1357'),
    ('references/seal-template.md', '100644', '100644', '7b2ddc94485c20ac2dd8c84390d1bed8aeaabc9d59a5c7df7c998efd5770534a', '2ee60f5cd386764a793a1e591c2c620829f4a25a'),
    ('results.py', '100644', '100644', '625dc55a3fcc46335d0acc2584394ccec738483c582c0eea2bc14602dd30285e', 'a4fa050641bda7a2d8542d00dd9683edf72bbdef'),
    ('routefile.py', '100644', '100644', 'e5382a82eb9af4f1946654700cf9bb7a114469bec4dcc6088900e824e8b775fa', '3ceb16cacb80f167ba8c07e7175dfc96948a16d3'),
    ('scripts/pod.py', '100755', '100755', 'd2f0f864a7dc62485d2d823c5b16357e85212973179b60ceca6661ad3ae5ea92', 'c5740885cf00a43dd6a7d122d8e204e53a46363b'),
    ('skill_validation.py', '100644', '100644', '7ec7d0e1c6aa957816e8b46acf8acaca26315d6608c4b9fe97719c30e15a0020', '2204bac64e89cdf07cdb5f78d1e3b0c6cee62604'),
    ('state.py', '100644', '100644', '59111ce7176b63779c31a16b362a61a6beace0eb7638cc84f3aea8e8d01e6150', '69a18486e2470443cd0695015b50a95b065bc4b0'),
    ('verifier.py', '100644', '100644', 'fdab1f4ed48253657124bb445593e615b2d66a3939cc0dd4d0a582e74c30e6ab', '53ddaa37366c8cf9ca76fc5314d81d455c40d7f6'),
    ('yamlsubset.py', '100644', '100644', '4d957c35ce05e1c5c968928ea87ca6fcb6442c572c5ee9d32b350ca1d78846c2', '3652880243484acd7bbc653acf4be030b5e50f35'),
)


POD_EFFECTIVE_FILES = tuple(
    (rel, src_mode, dst_mode, *POD_DISTRIBUTION_EDITS[rel][:2]) if rel in POD_DISTRIBUTION_EDITS
    else (rel, src_mode, dst_mode, sha256, blob)
    for rel, src_mode, dst_mode, sha256, blob in POD_IMPORT_FILES
)


def _verify_imported_pod_tree(root: pathlib.Path, expected_files, expected_digest: str, expected_version: str) -> None:
    """Compare an imported Pod tree against the frozen manifest without executing or importing it."""
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        root_stat = os.lstat(root)
    except OSError as exc:
        raise ValueError(f'Pod import root unavailable: {exc}') from exc
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        raise ValueError('Pod import root is redirected or not a directory')

    expected = {rel: (dest_mode, sha256, blob) for rel, _, dest_mode, sha256, blob in expected_files}
    expected_dirs = {
        parent.as_posix()
        for rel in expected
        for parent in pathlib.PurePosixPath(rel).parents
        if parent.as_posix() != '.'
    }
    seen_dirs = set()
    contents = {}
    pending = [('', os.open(root, dir_flags))]
    try:
        while pending:
            prefix, fd = pending.pop()
            try:
                with os.scandir(fd) as entries:
                    for entry in entries:
                        rel = prefix + entry.name
                        st = os.lstat(entry.name, dir_fd=fd)
                        if stat.S_ISLNK(st.st_mode):
                            raise ValueError(f'redirected entry (symlink): {rel}')
                        if stat.S_ISDIR(st.st_mode):
                            if entry.name == '__pycache__':
                                continue
                            if rel not in expected_dirs:
                                raise ValueError(f'extra directory: {rel}')
                            seen_dirs.add(rel)
                            pending.append((rel + '/', os.open(entry.name, dir_flags, dir_fd=fd)))
                            continue
                        if not stat.S_ISREG(st.st_mode):
                            raise ValueError(f'non-regular entry: {rel}')
                        if rel not in expected:
                            raise ValueError(f'extra file: {rel}')
                        dest_mode, want_sha256, want_blob = expected[rel]
                        if st.st_mode & 0o7000 or st.st_mode & 0o002:
                            raise ValueError(f'unsafe mode on {rel}: {oct(stat.S_IMODE(st.st_mode))}')
                        if dest_mode == '100755':
                            if not (st.st_mode & 0o100):
                                raise ValueError(f'changed mode on {rel}: expected executable')
                        else:
                            if st.st_mode & 0o111:
                                raise ValueError(f'changed mode on {rel}: unexpected executable bit')
                        ffd = os.open(entry.name, file_flags, dir_fd=fd)
                        try:
                            fst = os.fstat(ffd)
                            if not stat.S_ISREG(fst.st_mode):
                                raise ValueError(f'redirected file: {rel}')
                            with os.fdopen(ffd, 'rb', closefd=False) as stream:
                                data = stream.read()
                        finally:
                            os.close(ffd)
                        got_sha256 = hashlib.sha256(data).hexdigest()
                        if got_sha256 != want_sha256:
                            raise ValueError(f'changed content sha256 on {rel}: {got_sha256} != {want_sha256}')
                        got_blob = hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()
                        if got_blob != want_blob:
                            raise ValueError(f'changed git blob on {rel}: {got_blob} != {want_blob}')
                        contents[rel] = data
            finally:
                os.close(fd)
    finally:
        for _, fd in pending:
            os.close(fd)

    missing = sorted(set(expected) - set(contents))
    if missing:
        raise ValueError('missing files: ' + ', '.join(missing))
    missing_dirs = sorted(expected_dirs - seen_dirs)
    if missing_dirs:
        raise ValueError('missing directories: ' + ', '.join(missing_dirs))
    digest = hashlib.sha256()
    for rel, data in sorted(contents.items()):
        digest.update(rel.encode() + b'\0' + len(data).to_bytes(8, 'big') + data)
    if digest.hexdigest() != expected_digest:
        raise ValueError(f'bundle digest mismatch: {digest.hexdigest()} != {expected_digest}')
    if contents['VERSION'] != (expected_version + '\n').encode('ascii'):
        raise ValueError('VERSION bytes do not match frozen version')


class PodImportTests(unittest.TestCase):
    """Mandatory offline proof for #442: exact inactive Pod 0.23.115 copy, attribution, and zero shadowing."""

    def test_imported_pod_matches_frozen_source_pin_and_notice(self):
        import om_toolchain as tc

        self.assertEqual(len(POD_IMPORT_FILES), 39)
        self.assertEqual([row[0] for row in POD_IMPORT_FILES], sorted({row[0] for row in POD_IMPORT_FILES}))
        version_row = next(row for row in POD_IMPORT_FILES if row[0] == 'VERSION')
        self.assertEqual((version_row[1], version_row[2]), ('120000', '100644'))
        script_row = next(row for row in POD_IMPORT_FILES if row[0] == 'scripts/pod.py')
        self.assertEqual((script_row[1], script_row[2]), ('100755', '100755'))

        pin = tc.pins(ROOT / 'kit')['pod']
        self.assertEqual(pin, {
            'repo': POD_IMPORT_REPO,
            'commit': POD_IMPORT_COMMIT,
            'version': POD_IMPORT_VERSION,
            'bundle_digest': POD_IMPORT_DIGEST,
        })

        _verify_imported_pod_tree(ROOT / 'kit/lib/pod', POD_EFFECTIVE_FILES, POD_MANAGED_SOURCE_DIGEST, POD_IMPORT_VERSION)
        self.assertEqual(set(POD_DISTRIBUTION_EDITS), {'__init__.py', 'cli.py', 'installer.py', 'maintenance.py', 'scripts/pod.py'})
        self.assertEqual(len(POD_IMPORT_FILES) - len(POD_DISTRIBUTION_EDITS), 34)
        self.assertFalse((ROOT / 'kit/lib/pod/VERSION').is_symlink())
        self.assertTrue((ROOT / 'kit/lib/pod/VERSION').is_file())

        notice = (ROOT / 'NOTICE.md').read_text(encoding='utf-8')
        for phrase in ('j3w1/pod', POD_IMPORT_COMMIT, POD_IMPORT_VERSION, 'kit/lib/pod/', 'MIT license',
                       'kit/lib/pod/__init__.py', 'kit/lib/pod/cli.py', 'kit/lib/pod/installer.py',
                       'kit/lib/pod/maintenance.py', 'kit/lib/pod/scripts/pod.py'):
            self.assertIn(phrase, notice)
        license_bytes = (ROOT / 'LICENSE').read_bytes()
        license_blob = hashlib.sha1(b'blob ' + str(len(license_bytes)).encode() + b'\0' + license_bytes).hexdigest()
        self.assertEqual(license_blob, POD_IMPORT_LICENSE_BLOB)

        if (ROOT / '.git').exists():
            proc = subprocess.run(
                ['git', '-C', str(ROOT), 'ls-files', '-s', '-z', '--', 'kit/lib/pod'],
                capture_output=True, check=True, timeout=15,
            )
            tracked = {}
            for rec in proc.stdout.split(b'\0'):
                if not rec:
                    continue
                meta, path_b = rec.split(b'\t', 1)
                mode, blob, _stage = meta.decode('ascii').split(' ')
                rel = path_b.decode('utf-8').removeprefix('kit/lib/pod/')
                tracked[rel] = (mode, blob)
            expected_git = {rel: (dest_mode, blob) for rel, _, dest_mode, _, blob in POD_EFFECTIVE_FILES}
            self.assertEqual(tracked, expected_git)

    def test_imported_pod_comparison_fails_on_extra_missing_changed_mode_or_redirected_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp) / 'pod'
            shutil.copytree(ROOT / 'kit/lib/pod', base, ignore=shutil.ignore_patterns('__pycache__'))
            _verify_imported_pod_tree(base, POD_EFFECTIVE_FILES, POD_MANAGED_SOURCE_DIGEST, POD_IMPORT_VERSION)

            def copy_fresh(name):
                target = pathlib.Path(tmp) / name
                shutil.copytree(base, target)
                return target

            # Extra file
            extra = copy_fresh('extra')
            (extra / 'NOTES.txt').write_text('extra\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'extra file'):
                _verify_imported_pod_tree(extra, POD_EFFECTIVE_FILES, POD_MANAGED_SOURCE_DIGEST, POD_IMPORT_VERSION)

            # Missing file
            missing = copy_fresh('missing')
            (missing / 'bundle.py').unlink()
            with self.assertRaisesRegex(ValueError, 'missing files'):
                _verify_imported_pod_tree(missing, POD_EFFECTIVE_FILES, POD_MANAGED_SOURCE_DIGEST, POD_IMPORT_VERSION)

            # Changed content
            changed = copy_fresh('changed')
            (changed / 'bundle.py').write_bytes((changed / 'bundle.py').read_bytes() + b'\n')
            with self.assertRaisesRegex(ValueError, 'changed content'):
                _verify_imported_pod_tree(changed, POD_EFFECTIVE_FILES, POD_MANAGED_SOURCE_DIGEST, POD_IMPORT_VERSION)

            # Changed mode (removing execute bit on scripts/pod.py and adding execute bit on cli.py)
            no_exec = copy_fresh('no_exec')
            os.chmod(no_exec / 'scripts/pod.py', 0o644)
            with self.assertRaisesRegex(ValueError, 'changed mode'):
                _verify_imported_pod_tree(no_exec, POD_EFFECTIVE_FILES, POD_MANAGED_SOURCE_DIGEST, POD_IMPORT_VERSION)

            added_exec = copy_fresh('added_exec')
            os.chmod(added_exec / 'cli.py', 0o755)
            with self.assertRaisesRegex(ValueError, 'changed mode'):
                _verify_imported_pod_tree(added_exec, POD_EFFECTIVE_FILES, POD_MANAGED_SOURCE_DIGEST, POD_IMPORT_VERSION)

            # Redirected file (symlink pointing to identical bytes)
            outside = pathlib.Path(tmp) / 'outside'
            outside.mkdir()
            (outside / 'VERSION').write_bytes((base / 'VERSION').read_bytes())
            redirected_file = copy_fresh('redirected_file')
            (redirected_file / 'VERSION').unlink()
            (redirected_file / 'VERSION').symlink_to(outside / 'VERSION')
            with self.assertRaisesRegex(ValueError, 'redirected entry'):
                _verify_imported_pod_tree(redirected_file, POD_EFFECTIVE_FILES, POD_MANAGED_SOURCE_DIGEST, POD_IMPORT_VERSION)

            # Redirected directory (symlink pointing to identical directory contents)
            shutil.copytree(base / 'models', outside / 'models')
            redirected_dir = copy_fresh('redirected_dir')
            shutil.rmtree(redirected_dir / 'models')
            (redirected_dir / 'models').symlink_to(outside / 'models', target_is_directory=True)
            with self.assertRaisesRegex(ValueError, 'redirected entry'):
                _verify_imported_pod_tree(redirected_dir, POD_EFFECTIVE_FILES, POD_MANAGED_SOURCE_DIGEST, POD_IMPORT_VERSION)

            # Redirected __pycache__ directory
            redirected_cache = copy_fresh('redirected_cache')
            (redirected_cache / '__pycache__').symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, 'redirected entry'):
                _verify_imported_pod_tree(redirected_cache, POD_EFFECTIVE_FILES, POD_MANAGED_SOURCE_DIGEST, POD_IMPORT_VERSION)

            # Redirected root directory
            redirected_root = pathlib.Path(tmp) / 'redirected_root'
            redirected_root.symlink_to(base, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, 'redirected'):
                _verify_imported_pod_tree(redirected_root, POD_EFFECTIVE_FILES, POD_MANAGED_SOURCE_DIGEST, POD_IMPORT_VERSION)

    def test_existing_launcher_profile_question_and_ordinary_imports_reach_installed_pod(self):
        import om_core
        import om_fallback_drill

        # Nothing in OS (outside kit/lib/pod itself) imports the copied package.
        pod_copy_root = (ROOT / 'kit/lib/pod').resolve()
        os_python_files = [
            p for p in sorted((ROOT / 'kit/lib').rglob('*.py'))
            if '__pycache__' not in p.parts and not p.resolve().is_relative_to(pod_copy_root)
        ] + [p for p in sorted((ROOT / 'kit/bin').iterdir()) if p.is_file()]
        importers = []
        for path in os_python_files:
            text = path.read_text(encoding='utf-8')
            if path.suffix != '.py' and not (text.splitlines()[:1] and 'python' in text.splitlines()[0]):
                continue
            tree = ast.parse(text, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import) and any(a.name == 'pod' or a.name.startswith('pod.') for a in node.names):
                    importers.append(f'{path.relative_to(ROOT)}:{node.lineno}')
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and (
                    node.module == 'pod' or (node.module or '').startswith('pod.')
                ):
                    importers.append(f'{path.relative_to(ROOT)}:{node.lineno}')
        self.assertEqual(importers, [], 'OS source must not import kit/lib/pod: ' + ', '.join(importers))

        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            installed_root = home / '.agents/skills/pod'
            shutil.copytree(ROOT / 'kit/lib/pod', installed_root, ignore=shutil.ignore_patterns('__pycache__'))
            # Distinguish the isolated installed Pod from kit/lib/pod via data files only:
            # 1) distinct VERSION for --version,
            # 2) installed-only model and shipped default review profile in models/registry.json.
            (installed_root / 'VERSION').write_text(POD_IMPORT_VERSION + '-installed\n', encoding='ascii')
            reg_path = installed_root / 'models/registry.json'
            registry = json.loads(reg_path.read_text(encoding='utf-8'))
            registry['models'].append({
                'id': 'installed-sentinel',
                'name': 'Installed Sentinel',
                'agent': 'antigravity',
                'provider': 'Anthropic',
                'pool': 'agy-claude',
                'efforts': ['medium'],
                'wire': 'model-suffix',
            })
            registry['defaults']['profiles']['installed-review'] = (
                'review antigravity/installed-sentinel/medium antigravity/gemini-4-neon/high'
            )
            registry['defaults']['default_profiles']['review'] = 'installed-review'
            reg_path.write_text(json.dumps(registry, indent=2) + '\n', encoding='utf-8')

            config_dir = home / '.config/pod'
            config_dir.mkdir(parents=True)
            config_file = config_dir / 'config.yaml'
            config_file.write_text(
                'schema: pod/v2\n'
                'routes:\n'
                '  antigravity/installed-sentinel/medium: enabled\n'
                '  antigravity/gemini-4-neon/high: enabled\n'
                'profiles:\n'
                '  installed-review: review antigravity/installed-sentinel/medium antigravity/gemini-4-neon/high\n'
                '  review-fast: review antigravity/gemini-4-neon/high\n',
                encoding='utf-8',
            )

            launcher = pathlib.Path(om_core.pod_bin(home))
            self.assertEqual(launcher, home / '.local/bin/pod')
            launcher.parent.mkdir(parents=True)
            installer_spec = importlib.util.spec_from_file_location(
                'pod_fixture_installer', installed_root / 'installer.py',
            )
            self.assertIsNotNone(installer_spec)
            self.assertIsNotNone(installer_spec.loader)
            fixture_installer = importlib.util.module_from_spec(installer_spec)
            installer_spec.loader.exec_module(fixture_installer)
            self.assertNotIn('pod', sys.modules)
            import om_pod_install
            launcher_bytes = om_pod_install.launcher_template(fixture_installer._python(), installed_root)
            self.assertIn(b'# os-pod-launcher/v1\n', launcher_bytes)
            launcher.write_bytes(launcher_bytes)
            os.chmod(launcher, 0o755)

            env = {
                k: v for k, v in os.environ.items()
                if not k.startswith(('POD_', 'XDG_')) and k not in ('CLAUDE_CONFIG_DIR', 'CODEX_HOME')
            }
            env['HOME'] = str(home)
            # Deliberately put kit/lib on PYTHONPATH to verify neither the launcher nor the profile drill is shadowed.
            env['PYTHONPATH'] = str(ROOT / 'kit/lib')

            # 1. Existing launcher (--version and real profile question via `pod config --json`).
            ver = subprocess.run([str(launcher), '--version'], cwd=home, env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(ver.returncode, 0, ver.stderr)
            self.assertEqual(ver.stdout.strip(), POD_IMPORT_VERSION + '-installed')

            cfg = subprocess.run([str(launcher), 'config', '--json'], cwd=home, env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(cfg.returncode, 0, cfg.stderr)
            cfg_data = json.loads(cfg.stdout)
            self.assertEqual(cfg_data['status'], 'ok')
            self.assertEqual(cfg_data['path'], str(config_file))
            self.assertEqual(cfg_data['default_profiles']['review'], 'installed-review')
            self.assertEqual(
                cfg_data['profiles']['installed-review'],
                'review antigravity/installed-sentinel/medium antigravity/gemini-4-neon/high',
            )

            # 2. Real OS profile question (`om_fallback_drill._read_pod_config`).
            with patch.dict(os.environ, env, clear=True), patch.object(om_fallback_drill.c, 'HOME', home):
                drill = om_fallback_drill._read_pod_config()
            self.assertEqual(drill.get('status'), 'ok', drill)
            self.assertEqual(drill.get('path'), str(config_file))
            self.assertEqual(
                drill['profiles']['installed-review'],
                {'role': 'review', 'routes': ['antigravity/installed-sentinel/medium', 'antigravity/gemini-4-neon/high']},
            )
            self.assertIn('antigravity/installed-sentinel/medium', drill['anthropic_routes'])

            # 3. Ordinary imports reach installed Pod (never kit/lib/pod), and ordinary OS imports do not load pod.
            no_pod_env = {k: v for k, v in env.items() if k != 'PYTHONPATH'}
            default_import = subprocess.run(
                [sys.executable, '-I', '-c', 'import pod'],
                cwd=home, env=no_pod_env, capture_output=True, text=True, timeout=20,
            )
            self.assertNotEqual(default_import.returncode, 0)
            self.assertIn('ModuleNotFoundError', default_import.stderr)

            installed_import = subprocess.run(
                [sys.executable, '-IB', '-c',
                 'import pathlib, sys\n'
                 'sys.path.insert(0, sys.argv[1])\n'
                 'import pod\n'
                 'print(pathlib.Path(pod.__file__).resolve())\n',
                 str(home / '.agents/skills')],
                cwd=home, env=env, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(installed_import.returncode, 0, installed_import.stderr)
            self.assertEqual(
                pathlib.Path(installed_import.stdout.strip()),
                (installed_root / '__init__.py').resolve(),
            )

            layered_env = dict(env, PYTHONPATH=str(home / '.agents/skills') + os.pathsep + str(ROOT / 'kit/lib'))
            layered_import = subprocess.run(
                [sys.executable, '-B', '-c',
                 'import pathlib, pod; print(pathlib.Path(pod.__file__).resolve())'],
                cwd=home, env=layered_env, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(layered_import.returncode, 0, layered_import.stderr)
            self.assertEqual(
                pathlib.Path(layered_import.stdout.strip()),
                (installed_root / '__init__.py').resolve(),
            )

            os_imports = subprocess.run(
                [sys.executable, '-IB', '-c',
                 'import sys\n'
                 'sys.path.insert(0, sys.argv[1])\n'
                 'import om_core, om_toolchain, om_pod_reads, om_fallback_drill, omctl.cli\n'
                 'print("pod" in sys.modules)\n',
                 str(ROOT / 'kit/lib')],
                cwd=home, env=no_pod_env, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(os_imports.returncode, 0, os_imports.stderr)
            self.assertEqual(os_imports.stdout.strip(), 'False')


if __name__ == '__main__':
    unittest.main()
