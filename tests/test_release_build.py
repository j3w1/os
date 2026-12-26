"""Tests for tools/build-release.py and the hosted Cut release / Ship workflows."""
from __future__ import annotations

import io
import json
import os
import pathlib
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import yaml

import support  # noqa: F401
from support import ROOT, tool

build_release = tool('build-release')

SHA_A = 'a' * 40
SHA_B = 'b' * 40
SHA_C = 'c' * 40
TREE_A = '1' * 40
TREE_B = '2' * 40


def _full_jobs():
    return [
        {'name': 'static', 'status': 'completed', 'conclusion': 'success'},
        {'name': 'Tests 1 of 8', 'status': 'completed', 'conclusion': 'success'},
        {'name': 'Tests 2 of 8', 'status': 'completed', 'conclusion': 'success'},
        {'name': 'Check the full test inventory', 'status': 'completed', 'conclusion': 'success'},
    ]


def _git(repo: pathlib.Path, *args: str) -> str:
    env = {
        'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
        'GIT_AUTHOR_NAME': 'Test',
        'GIT_AUTHOR_EMAIL': 'test@example.invalid',
        'GIT_COMMITTER_NAME': 'Test',
        'GIT_COMMITTER_EMAIL': 'test@example.invalid',
        'GIT_CONFIG_NOSYSTEM': '1',
        'GIT_CONFIG_GLOBAL': '/dev/null',
    }
    proc = subprocess.run(
        ['git', '-C', str(repo), '-c', 'commit.gpgsign=false', *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return proc.stdout.strip()


class SelectGreenCommitTests(unittest.TestCase):
    def test_selects_newest_green_main_commit_starting_at_630(self):
        runs = [
            {
                'id': 102,
                'head_sha': SHA_C,
                'head_branch': 'main',
                'event': 'push',
                'status': 'completed',
                'conclusion': 'failure',
                'html_url': 'https://github.com/j3w1/os/actions/runs/102',
            },
            {
                'id': 101,
                'head_sha': SHA_B,
                'head_branch': 'main',
                'event': 'push',
                'status': 'completed',
                'conclusion': 'success',
                'html_url': 'https://github.com/j3w1/os/actions/runs/101',
            },
        ]
        result = build_release.select_green_commit(
            main_commits=[SHA_C, SHA_B, SHA_A],
            runs=runs,
            jobs_for_run=lambda run_id: _full_jobs() if run_id == 101 else [],
            existing_tags={},
            existing_releases=[],
            is_ancestor=lambda _a, _b: False,
            tree_for_commit=lambda _sha: TREE_B,
        )
        self.assertEqual(result['sha'], SHA_B)
        self.assertEqual(result['tree'], TREE_B)
        self.assertEqual(result['version'], '0.6.630')
        self.assertEqual(result['tag'], 'v0.6.630')
        self.assertEqual(result['prev_tag'], '')
        self.assertEqual(result['prev_version'], '')
        self.assertEqual(result['run_id'], '101')

    def test_rejects_pull_request_and_partial_runs(self):
        runs = [
            {
                'id': 201,
                'head_sha': SHA_B,
                'head_branch': 'main',
                'event': 'pull_request',
                'status': 'completed',
                'conclusion': 'success',
            },
            {
                'id': 202,
                'head_sha': SHA_B,
                'head_branch': 'main',
                'event': 'workflow_call',
                'status': 'completed',
                'conclusion': 'success',
            },
            {
                'id': 203,
                'head_sha': SHA_B,
                'head_branch': 'main',
                'event': 'push',
                'status': 'completed',
                'conclusion': 'success',
            },
        ]
        # Run 203 is missing 'Check the full test inventory' (partial run).
        partial_jobs = [
            {'name': 'static', 'status': 'completed', 'conclusion': 'success'},
            {'name': 'Tests 1 of 1', 'status': 'completed', 'conclusion': 'success'},
        ]
        with self.assertRaisesRegex(build_release.ReleaseError, 'No main commit'):
            build_release.select_green_commit(
                main_commits=[SHA_B],
                runs=runs,
                jobs_for_run=lambda run_id: partial_jobs if run_id == 203 else _full_jobs(),
                existing_tags={},
                existing_releases=[],
                is_ancestor=lambda _a, _b: False,
                tree_for_commit=lambda _sha: TREE_B,
            )

    def test_increments_version_and_picks_previous_published_release(self):
        runs = [
            {
                'id': 301,
                'head_sha': SHA_C,
                'head_branch': 'main',
                'event': 'workflow_dispatch',
                'status': 'completed',
                'conclusion': 'success',
                'html_url': 'https://github.com/j3w1/os/actions/runs/301',
            },
        ]
        releases = [
            {
                'tag_name': 'v0.6.630',
                'draft': False,
                'prerelease': False,
                'assets': [{'name': 'os-0.6.630.tar.gz'}],
            },
            {
                'tag_name': 'v0.6.631',
                'draft': False,
                'prerelease': True,
                'assets': [{'name': 'os-0.6.631.tar.gz'}],
            },
        ]
        result = build_release.select_green_commit(
            main_commits=[SHA_C, SHA_B, SHA_A],
            runs=runs,
            jobs_for_run=lambda _id: _full_jobs(),
            existing_tags={'v0.6.630': SHA_A, 'v0.6.631': SHA_B},
            existing_releases=releases,
            is_ancestor=lambda older, newer: (older, newer) in {(SHA_A, SHA_B), (SHA_B, SHA_C)},
            tree_for_commit=lambda _sha: TREE_A,
        )
        self.assertEqual(result['version'], '0.6.632')
        self.assertEqual(result['tag'], 'v0.6.632')
        self.assertEqual(result['prev_tag'], 'v0.6.630')
        self.assertEqual(result['prev_version'], '0.6.630')

    def test_refuses_already_released_or_older_commit(self):
        runs = [
            {
                'id': 401,
                'head_sha': SHA_A,
                'head_branch': 'main',
                'event': 'push',
                'status': 'completed',
                'conclusion': 'success',
            },
        ]
        with self.assertRaisesRegex(build_release.ReleaseError, 'already released'):
            build_release.select_green_commit(
                main_commits=[SHA_B, SHA_A],
                runs=runs,
                jobs_for_run=lambda _id: _full_jobs(),
                existing_tags={'v0.6.630': SHA_A},
                existing_releases=[],
                is_ancestor=lambda _a, _b: False,
                tree_for_commit=lambda _sha: TREE_A,
            )

        with self.assertRaisesRegex(build_release.ReleaseError, 'not newer'):
            build_release.select_green_commit(
                main_commits=[SHA_B, SHA_A],
                runs=runs,
                jobs_for_run=lambda _id: _full_jobs(),
                existing_tags={'v0.6.630': SHA_B},
                existing_releases=[],
                is_ancestor=lambda older, newer: older == SHA_A and newer == SHA_B,
                tree_for_commit=lambda _sha: TREE_A,
            )

    def test_refuses_previous_release_missing_archive_asset(self):
        runs = [
            {
                'id': 501,
                'head_sha': SHA_B,
                'head_branch': 'main',
                'event': 'push',
                'status': 'completed',
                'conclusion': 'success',
            },
        ]
        releases = [
            {
                'tag_name': 'v0.6.630',
                'draft': False,
                'prerelease': False,
                'assets': [],
            },
        ]
        with self.assertRaisesRegex(build_release.ReleaseError, 'missing required archive asset'):
            build_release.select_green_commit(
                main_commits=[SHA_B, SHA_A],
                runs=runs,
                jobs_for_run=lambda _id: _full_jobs(),
                existing_tags={'v0.6.630': SHA_A},
                existing_releases=releases,
                is_ancestor=lambda _a, _b: False,
                tree_for_commit=lambda _sha: TREE_B,
            )


class BuildArchiveTests(unittest.TestCase):
    def _make_repo(self, base: pathlib.Path, *, claude_symlink: bool = False) -> tuple[pathlib.Path, str]:
        repo = base / 'repo'
        repo.mkdir()
        _git(repo, 'init', '-q')
        (repo / 'AGENTS.md').write_text('# Agents\n', encoding='utf-8')
        if claude_symlink:
            os.symlink('AGENTS.md', repo / 'CLAUDE.md')
        else:
            (repo / 'CLAUDE.md').write_text('@AGENTS.md\n', encoding='utf-8')
        (repo / 'VERSION').write_text('5.0.630\n', encoding='utf-8')
        (repo / 'kit').mkdir()
        script = repo / 'kit' / 'run.sh'
        script.write_text('#!/usr/bin/env bash\necho ok\n', encoding='utf-8')
        os.chmod(script, 0o755)
        (repo / 'tools').mkdir()
        if claude_symlink:
            # Minimal verifier matching the CLAUDE.md -> AGENTS.md allowance.
            (repo / 'tools' / 'verify-release.py').write_text(
                'import hashlib, os, pathlib, sys\n'
                'root = pathlib.Path(__file__).resolve().parents[1]\n'
                'listed = {}\n'
                'for line in (root / "SHA256SUMS").read_text().splitlines():\n'
                '    h, rel = line.split("  ", 1)\n'
                '    listed[rel] = h\n'
                'for rel, h in listed.items():\n'
                '    p = root / rel\n'
                '    assert not p.is_symlink() and p.is_file()\n'
                '    assert hashlib.sha256(p.read_bytes()).hexdigest() == h\n'
                'link = root / "CLAUDE.md"\n'
                'assert link.is_symlink() and os.readlink(link) == "AGENTS.md"\n'
                'print("PASS")\n',
                encoding='utf-8',
            )
        else:
            shutil.copyfile(ROOT / 'tools' / 'verify-release.py', repo / 'tools' / 'verify-release.py')
        _git(repo, 'add', '-A')
        _git(repo, 'commit', '-q', '-m', 'Initial fixture')
        commit = _git(repo, 'rev-parse', 'HEAD')
        return repo, commit

    def test_builds_deterministic_archive_ignoring_dirty_and_untracked_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            repo, commit = self._make_repo(base)
            # Dirty working tree + untracked file must never enter the release archive.
            (repo / 'UNTRACKED.txt').write_text('secret-junk\n', encoding='utf-8')
            (repo / 'AGENTS.md').write_text('dirty edit\n', encoding='utf-8')

            out1 = base / 'out1' / 'os-0.6.630.tar.gz'
            out2 = base / 'out2' / 'os-0.6.630.tar.gz'
            res1 = build_release.build_archive(repo, commit, '0.6.630', out1)
            res2 = build_release.build_archive(repo, commit, '0.6.630', out2)

            self.assertEqual(res1['sha256'], res2['sha256'])
            self.assertEqual(out1.read_bytes(), out2.read_bytes())
            # Repository VERSION stays untouched on disk (nothing committed to main).
            self.assertEqual((repo / 'VERSION').read_text(encoding='utf-8').strip(), '5.0.630')

            verified = build_release.verify_archive(out1, expected_version='0.6.630', expected_commit=commit)
            self.assertEqual(verified['commit'], commit)
            self.assertEqual(verified['version'], '0.6.630')

            with tarfile.open(out1, mode='r:gz') as tar:
                names = set(tar.getnames())
                self.assertNotIn('os-0.6.630/UNTRACKED.txt', names)
                self.assertIn('os-0.6.630/VERSION', names)
                self.assertIn('os-0.6.630/RELEASE.json', names)
                self.assertIn('os-0.6.630/SHA256SUMS', names)
                agents = tar.extractfile('os-0.6.630/AGENTS.md').read().decode('utf-8')
                self.assertEqual(agents, '# Agents\n')
                meta = json.loads(tar.extractfile('os-0.6.630/RELEASE.json').read().decode('utf-8'))
                self.assertEqual(
                    meta,
                    {
                        'schema_version': 1,
                        'version': '0.6.630',
                        'commit': commit,
                        'tree': _git(repo, 'rev-parse', f'{commit}^{{tree}}'),
                    },
                )
                run_sh = tar.getmember('os-0.6.630/kit/run.sh')
                self.assertEqual(run_sh.mode, 0o755)

    def test_preserves_claude_md_symlink_and_rejects_other_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            repo, commit = self._make_repo(base, claude_symlink=True)
            out = base / 'os-0.6.630.tar.gz'
            res = build_release.build_archive(repo, commit, '0.6.630', out)
            self.assertEqual(res['symlinks'], {'CLAUDE.md': 'AGENTS.md'})

            with tarfile.open(out, mode='r:gz') as tar:
                member = tar.getmember('os-0.6.630/CLAUDE.md')
                self.assertTrue(member.issym())
                self.assertEqual(member.linkname, 'AGENTS.md')

            verified = build_release.verify_archive(out, expected_version='0.6.630', expected_commit=commit)
            self.assertEqual(verified['symlinks'], {'CLAUDE.md': 'AGENTS.md'})

            # Any other symlink in the commit must be refused.
            os.symlink('AGENTS.md', repo / 'OTHER.md')
            _git(repo, 'add', 'OTHER.md')
            _git(repo, 'commit', '-q', '-m', 'Add disallowed symlink')
            bad_commit = _git(repo, 'rev-parse', 'HEAD')
            with self.assertRaisesRegex(build_release.ReleaseError, 'disallowed symlink'):
                build_release.build_archive(repo, bad_commit, '0.6.631', base / 'os-0.6.631.tar.gz')

    def test_verify_archive_rejects_tampered_file_and_unsafe_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            repo, commit = self._make_repo(base)
            good = base / 'os-0.6.630.tar.gz'
            build_release.build_archive(repo, commit, '0.6.630', good)

            # Rebuild a tampered copy with AGENTS.md modified after SHA256SUMS was written.
            tampered = base / 'tampered' / 'os-0.6.630.tar.gz'
            tampered.parent.mkdir()
            with tarfile.open(good, 'r:gz') as src, tarfile.open(tampered, 'w:gz') as dst:
                for member in src.getmembers():
                    if member.name == 'os-0.6.630/AGENTS.md':
                        payload = b'tampered\n'
                        member.size = len(payload)
                        dst.addfile(member, io.BytesIO(payload))
                    elif member.isreg():
                        dst.addfile(member, src.extractfile(member))
                    else:
                        dst.addfile(member)

            with self.assertRaisesRegex(build_release.ReleaseError, 'verify-release.py failed'):
                build_release.verify_archive(tampered, expected_version='0.6.630', expected_commit=commit)

            # Unsafe traversal entry is refused before running anything.
            escape = base / 'escape' / 'os-0.6.630.tar.gz'
            escape.parent.mkdir()
            with tarfile.open(escape, 'w:gz') as dst:
                info = tarfile.TarInfo('os-0.6.630/../evil.txt')
                data = b'bad'
                info.size = len(data)
                dst.addfile(info, io.BytesIO(data))
            with self.assertRaisesRegex(build_release.ReleaseError, 'Unsafe archive path'):
                build_release.verify_archive(escape)


class ShipAndNotesTests(unittest.TestCase):
    def test_select_ship_release_rules(self):
        releases = [
            {
                'tag_name': 'v0.6.630',
                'draft': False,
                'prerelease': False,
                'assets': [{'name': 'os-0.6.630.tar.gz'}],
            },
            {
                'tag_name': 'v0.6.631',
                'draft': False,
                'prerelease': True,
                'assets': [{'name': 'os-0.6.631.tar.gz'}],
            },
        ]
        chosen = build_release.select_ship_release(releases)
        self.assertEqual(chosen, {
            'tag': 'v0.6.631',
            'version': '0.6.631',
            'asset': 'os-0.6.631.tar.gz',
            'prev_tag': 'v0.6.630',
        })

        # Already shipped release is refused.
        with self.assertRaisesRegex(build_release.ReleaseError, 'already shipped'):
            build_release.select_ship_release(releases, requested_tag='v0.6.630')

        # Multiple pre-releases without explicit tag are refused.
        releases.append({
            'tag_name': 'v0.6.632',
            'draft': False,
            'prerelease': True,
            'assets': [{'name': 'os-0.6.632.tar.gz'}],
        })
        with self.assertRaisesRegex(build_release.ReleaseError, 'Multiple open pre-releases'):
            build_release.select_ship_release(releases)

        # Extra asset on pre-release is refused.
        bad_assets = [
            {
                'tag_name': 'v0.6.633',
                'draft': False,
                'prerelease': True,
                'assets': [{'name': 'os-0.6.633.tar.gz'}, {'name': 'extra.txt'}],
            },
        ]
        with self.assertRaisesRegex(build_release.ReleaseError, 'exactly one asset'):
            build_release.select_ship_release(bad_assets, requested_tag='v0.6.633')

    def test_render_notes_keeps_exact_agreed_order(self):
        prs = [
            {
                'number': 12,
                'title': 'Releases: add one-button cut and ship workflows',
                'user': {'login': 'alex'},
                'labels': [{'name': 'feature'}, {'name': 'releases'}],
                'body': '## ELI5\nTest.\n\n## Release note\n<!-- comment -->\nOne-button release cuts and Ship promotion.\n\n## AI assistance\nNone\n',
            },
            {
                'number': 15,
                'title': 'Browser: fix stale socket cleanup',
                'user': {'login': 'sam'},
                'labels': [{'name': 'bug'}],
                'body': '',
            },
            {
                'number': 18,
                'title': 'Settings: fix missing hostname check',
                'user': {'login': 'alex'},
                'labels': [{'name': 'fix'}, {'name': 'area:settings'}],
                'body': '',
            },
        ]
        notes = build_release.render_notes(
            repo='j3w1/os',
            tag='v0.6.631',
            prev_tag='v0.6.630',
            commit=SHA_B,
            prs=prs,
            headline='One-button releases and key bug fixes.',
        )

        # Verify exact agreed order:
        # 1. Link to previous version -> 2. Headline -> 3. New -> 4. Fixes by topic -> 5. Every PR with author & number
        idx_prev = notes.index('https://github.com/j3w1/os/releases/tag/v0.6.630')
        idx_compare = notes.index('https://github.com/j3w1/os/compare/v0.6.630...v0.6.631')
        idx_headline = notes.index('One-button releases and key bug fixes.')
        idx_new = notes.index('## New')
        idx_new_item = notes.index('One-button release cuts and Ship promotion. (#12)')
        idx_fixes = notes.index('## Fixes')
        idx_topic_browser = notes.index('### Browser')
        idx_topic_settings = notes.index('### Settings')
        idx_prs = notes.index('## Pull requests')
        idx_pr12 = notes.index('- Releases: add one-button cut and ship workflows by @alex in #12')
        idx_pr15 = notes.index('- Browser: fix stale socket cleanup by @sam in #15')
        idx_pr18 = notes.index('- Settings: fix missing hostname check by @alex in #18')

        self.assertLess(idx_prev, idx_compare)
        self.assertLess(idx_compare, idx_headline)
        self.assertLess(idx_headline, idx_new)
        self.assertLess(idx_new, idx_new_item)
        self.assertLess(idx_new_item, idx_fixes)
        self.assertLess(idx_fixes, idx_topic_browser)
        self.assertLess(idx_topic_browser, idx_topic_settings)
        self.assertLess(idx_topic_settings, idx_prs)
        self.assertLess(idx_prs, idx_pr12)
        self.assertLess(idx_pr12, idx_pr15)
        self.assertLess(idx_pr15, idx_pr18)

    def test_render_notes_first_release_has_all_sections_in_order(self):
        notes = build_release.render_notes(
            repo='j3w1/os',
            tag='v0.6.630',
            prev_tag='',
            commit=SHA_A,
            prs=[],
        )
        self.assertIn('First public release of OS', notes)
        self.assertLess(notes.index('First public release of OS'), notes.index('## New'))
        self.assertLess(notes.index('## New'), notes.index('## Fixes'))
        self.assertLess(notes.index('## Fixes'), notes.index('## Pull requests'))


class ReleaseWorkflowPolicyTests(unittest.TestCase):
    def _load_workflow(self, name: str) -> dict:
        path = ROOT / '.github' / 'workflows' / name
        self.assertTrue(path.is_file(), f'Missing workflow {path}')
        data = yaml.safe_load(path.read_text(encoding='utf-8'))
        self.assertIsInstance(data, dict)
        return data

    def _on_block(self, data: dict):
        return data[True] if True in data else data['on']

    def _iter_uses(self, data: dict) -> list[str]:
        found = []
        for job in (data.get('jobs') or {}).values():
            if not isinstance(job, dict):
                continue
            for step in job.get('steps') or ():
                if isinstance(step, dict) and 'uses' in step:
                    found.append(str(step['uses']))
        return found

    def test_cut_release_workflow_permissions_and_gating(self):
        wf = self._load_workflow('cut-release.yml')
        self.assertEqual(set(self._on_block(wf).keys()), {'workflow_dispatch'})
        self.assertEqual(wf.get('permissions'), {'contents': 'read'})

        jobs = wf['jobs']
        self.assertEqual(jobs['trial_update']['name'], 'Update in a container')
        self.assertEqual(jobs['trial_recovery']['name'], 'Recovery install in a container')

        for readonly_job in ('resolve', 'build', 'trial_update', 'trial_recovery', 'gate'):
            perms = jobs[readonly_job].get('permissions') or {}
            self.assertTrue(all(v == 'read' for v in perms.values()), f'{readonly_job} must be read-only: {perms}')

        publish = jobs['publish']
        needs = publish['needs'] if isinstance(publish['needs'], list) else [publish['needs']]
        for required in ('resolve', 'build', 'trial_update', 'trial_recovery', 'gate'):
            self.assertIn(required, needs)
        self.assertEqual(
            publish['permissions'],
            {'contents': 'write', 'id-token': 'write', 'attestations': 'write'},
        )

        uses = self._iter_uses(wf)
        self.assertTrue(any(u.startswith('actions/attest-build-provenance@') for u in uses))
        for ref in uses:
            self.assertRegex(ref, r'^[^@]+@[0-9a-f]{40}$', f'Action not pinned by 40-hex SHA: {ref}')

        raw = (ROOT / '.github/workflows/cut-release.yml').read_text(encoding='utf-8')
        self.assertIn('refs/heads/main', raw)
        self.assertIn('Recovery install in a container', raw)
        self.assertIn('Update in a container', raw)
        self.assertNotIn('empty machine', raw.lower())
        self.assertNotIn('clean install', raw.lower())
        self.assertIn('check-publish-gate', raw)
        self.assertIn('--prerelease', raw)
        self.assertIn('--latest=false', raw)

    def test_ship_release_workflow_permissions_and_attestation_check(self):
        wf = self._load_workflow('ship-release.yml')
        self.assertEqual(set(self._on_block(wf).keys()), {'workflow_dispatch'})
        self.assertEqual(wf.get('permissions'), {'contents': 'read'})

        jobs = wf['jobs']
        prepare_perms = jobs['prepare'].get('permissions') or {}
        self.assertTrue(all(v == 'read' for v in prepare_perms.values()))
        self.assertEqual(jobs['ship']['needs'], 'prepare')
        self.assertEqual(jobs['ship']['permissions'], {'contents': 'write'})

        for ref in self._iter_uses(wf):
            self.assertRegex(ref, r'^[^@]+@[0-9a-f]{40}$', f'Action not pinned by 40-hex SHA: {ref}')

        raw = (ROOT / '.github/workflows/ship-release.yml').read_text(encoding='utf-8')
        self.assertIn('gh attestation verify', raw)
        self.assertIn('--deny-self-hosted-runners', raw)
        self.assertIn('--prerelease=false', raw)
        self.assertIn('--latest', raw)


class InstallerFilesAndPublishGateTests(unittest.TestCase):
    def test_installer_file_list_covers_inventory_install_sensitive(self):
        import ce_inventory

        for pattern in ce_inventory.INSTALL_SENSITIVE:
            sample = pattern[:-3] + '/example.py' if pattern.endswith('/**') else pattern
            self.assertTrue(
                build_release.is_installer_file(sample),
                f'INSTALLER_FILE_PATTERNS must cover ce_inventory.INSTALL_SENSITIVE entry {pattern!r}',
            )
        for extra in ('tools/verify-release.py', 'tools/build-release.py', 'settings.example.toml', 'machines/windows/a.ps1'):
            self.assertTrue(build_release.is_installer_file(extra), f'Expected installer file: {extra}')
        for non_installer in ('README.md', 'tests/test_release_build.py', '.github/workflows/main.yml', 'docs/build/NETWORK.md'):
            self.assertFalse(build_release.is_installer_file(non_installer), f'Unexpected installer file: {non_installer}')

    def test_detect_installer_changes_changed_not_changed_unreadable_and_first_release(self):
        # 1. Installer files changed -> recovery install runs.
        changed = build_release.detect_installer_changes(
            prev_tag='v0.6.630',
            selected_sha=SHA_B,
            changed_files_fn=lambda _p, _s: ['README.md', 'kit/lib/ce_install.py'],
        )
        self.assertTrue(changed['installer_files_changed'])
        self.assertTrue(changed['recovery_install_required'])
        self.assertEqual(changed['recovery_install_reason'], 'installer-files-changed')
        self.assertEqual(changed['matched_files'], ['kit/lib/ce_install.py'])

        # 2. Installer files not changed -> recovery install may skip.
        unchanged = build_release.detect_installer_changes(
            prev_tag='v0.6.630',
            selected_sha=SHA_B,
            changed_files_fn=lambda _p, _s: ['README.md', 'tests/test_release_build.py'],
        )
        self.assertFalse(unchanged['installer_files_changed'])
        self.assertFalse(unchanged['recovery_install_required'])
        self.assertEqual(unchanged['recovery_install_reason'], 'no-installer-files-changed')
        self.assertEqual(unchanged['matched_files'], [])

        # 3. Unreadable diff list (None or exception) -> fail closed, recovery install runs.
        unreadable_none = build_release.detect_installer_changes(
            prev_tag='v0.6.630',
            selected_sha=SHA_B,
            changed_files_fn=lambda _p, _s: None,
        )
        self.assertTrue(unreadable_none['installer_files_changed'])
        self.assertTrue(unreadable_none['recovery_install_required'])
        self.assertEqual(unreadable_none['recovery_install_reason'], 'unreadable-diff')

        def boom(_p, _s):
            raise OSError('git unreadable')

        unreadable_err = build_release.detect_installer_changes(
            prev_tag='v0.6.630',
            selected_sha=SHA_B,
            changed_files_fn=boom,
        )
        self.assertTrue(unreadable_err['recovery_install_required'])
        self.assertEqual(unreadable_err['recovery_install_reason'], 'unreadable-diff')

        # 4. First release (no prev_tag) -> recovery install runs.
        first = build_release.detect_installer_changes(
            prev_tag='',
            selected_sha=SHA_A,
            changed_files_fn=lambda _p, _s: [],
        )
        self.assertTrue(first['installer_files_changed'])
        self.assertTrue(first['recovery_install_required'])
        self.assertEqual(first['recovery_install_reason'], 'first-release')

    def test_publish_gate_allows_valid_pass_and_proved_skip(self):
        # First release: update skipped, recovery succeeded.
        first = build_release.check_publish_gate(
            resolve_result='success',
            build_result='success',
            update_result='skipped',
            recovery_result='success',
            prev_tag='',
            installer_files_changed='true',
            recovery_install_required='true',
        )
        self.assertTrue(first['ok'])
        self.assertTrue(first['first_release'])

        # Subsequent release with installer files changed: both jobs succeeded.
        both = build_release.check_publish_gate(
            resolve_result='success',
            build_result='success',
            update_result='success',
            recovery_result='success',
            prev_tag='v0.6.630',
            installer_files_changed='true',
            recovery_install_required='true',
        )
        self.assertTrue(both['ok'])
        self.assertEqual(both['recovery_verdict'], 'ran-and-passed')

        # Subsequent release with installer files NOT changed: update succeeded, recovery proved-skipped.
        skipped_ok = build_release.check_publish_gate(
            resolve_result='success',
            build_result='success',
            update_result='success',
            recovery_result='skipped',
            prev_tag='v0.6.630',
            installer_files_changed='false',
            recovery_install_required='false',
        )
        self.assertTrue(skipped_ok['ok'])
        self.assertEqual(skipped_ok['recovery_verdict'], 'skipped-not-changed')

    def test_publish_gate_stops_on_failed_cancelled_and_wrongly_skipped(self):
        cases = [
            # Recovery failed or cancelled
            dict(resolve_result='success', build_result='success', update_result='success',
                 recovery_result='failure', prev_tag='v0.6.630',
                 installer_files_changed='true', recovery_install_required='true'),
            dict(resolve_result='success', build_result='success', update_result='success',
                 recovery_result='cancelled', prev_tag='v0.6.630',
                 installer_files_changed='true', recovery_install_required='true'),
            # Recovery wrongly skipped when installer files changed
            dict(resolve_result='success', build_result='success', update_result='success',
                 recovery_result='skipped', prev_tag='v0.6.630',
                 installer_files_changed='true', recovery_install_required='true'),
            # Recovery wrongly skipped on first release
            dict(resolve_result='success', build_result='success', update_result='skipped',
                 recovery_result='skipped', prev_tag='',
                 installer_files_changed='true', recovery_install_required='true'),
            # Recovery wrongly skipped when comparison output is unreadable / missing
            dict(resolve_result='success', build_result='success', update_result='success',
                 recovery_result='skipped', prev_tag='v0.6.630',
                 installer_files_changed='', recovery_install_required='false'),
            # Recovery skipped when resolve job itself did not succeed
            dict(resolve_result='failure', build_result='success', update_result='success',
                 recovery_result='skipped', prev_tag='v0.6.630',
                 installer_files_changed='false', recovery_install_required='false'),
            # Update failed, cancelled, or wrongly skipped on a non-first release
            dict(resolve_result='success', build_result='success', update_result='failure',
                 recovery_result='success', prev_tag='v0.6.630',
                 installer_files_changed='true', recovery_install_required='true'),
            dict(resolve_result='success', build_result='success', update_result='cancelled',
                 recovery_result='success', prev_tag='v0.6.630',
                 installer_files_changed='true', recovery_install_required='true'),
            dict(resolve_result='success', build_result='success', update_result='skipped',
                 recovery_result='success', prev_tag='v0.6.630',
                 installer_files_changed='true', recovery_install_required='true'),
            # Update failed or cancelled on first release
            dict(resolve_result='success', build_result='success', update_result='failure',
                 recovery_result='success', prev_tag='',
                 installer_files_changed='true', recovery_install_required='true'),
            dict(resolve_result='success', build_result='success', update_result='cancelled',
                 recovery_result='success', prev_tag='',
                 installer_files_changed='true', recovery_install_required='true'),
            # Build did not succeed
            dict(resolve_result='success', build_result='failure', update_result='success',
                 recovery_result='success', prev_tag='v0.6.630',
                 installer_files_changed='true', recovery_install_required='true'),
        ]
        for idx, kwargs in enumerate(cases):
            with self.subTest(case=idx, **kwargs):
                with self.assertRaises(build_release.ReleaseError):
                    build_release.check_publish_gate(**kwargs)


class RunTrialOrchestrationTests(unittest.TestCase):
    def _make_tiny_archive(self, path: pathlib.Path, version: str, *, with_settings: bool = False) -> None:
        with tarfile.open(path, 'w:gz') as tar:
            if with_settings:
                raw = b'owner = "alex"\ndomain = "example.com"\n\n[dev]\nhostname = "forge"\n'
                info = tarfile.TarInfo(f'os-{version}/settings.example.toml')
                info.size = len(raw)
                tar.addfile(info, io.BytesIO(raw))

    def test_run_trial_fresh_runs_systemd_readback_negative_control_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = pathlib.Path(tmp) / 'os-0.6.630.tar.gz'
            self._make_tiny_archive(archive, '0.6.630', with_settings=True)
            calls: list[list[str]] = []

            def fake_run(argv, **kwargs):
                calls.append(list(argv))
                if argv[:2] == ['docker', 'exec']:
                    inner = argv[3:]
                    if inner == ['cat', '/proc/1/comm']:
                        return subprocess.CompletedProcess(argv, 0, 'systemd\n', '')
                    if inner == ['systemctl', 'is-system-running']:
                        return subprocess.CompletedProcess(argv, 0, 'running\n', '')
                    if inner[:2] == ['python3', '-c']:
                        payload = json.dumps({
                            'version': '0.6.630',
                            'release_json': {'version': '0.6.630'},
                            'archive_meta': {'commit': SHA_A},
                            'owner': 'alex',
                            'dev_host': 'forge',
                            'domain': 'example.com',
                            'settings_toml_checked': True,
                            'rollback_count': 0,
                            'unit_templates_count': 4,
                            'systemd_units_installed': [],
                        })
                        return subprocess.CompletedProcess(argv, 0, payload, '')
                    if inner == ['/usr/local/bin/omctl', 'host', 'update', 'integrity']:
                        return subprocess.CompletedProcess(argv, 0, 'PASS installed source and managed configuration checked.\n', '')
                    if inner == ['bash', '/opt/release-trial/tampered/os-0.6.630/install.sh', 'dev', 'recovery', '--yes']:
                        return subprocess.CompletedProcess(argv, 1, 'FAIL release manifest\n', '')
                    if inner == ['cat', '/usr/local/lib/ce-dev/VERSION']:
                        return subprocess.CompletedProcess(argv, 0, '0.6.630\n', '')
                return subprocess.CompletedProcess(argv, 0, '', '')

            with patch.object(build_release.shutil, 'which', return_value='/usr/bin/docker'), \
                 patch.object(build_release, '_run', side_effect=fake_run):
                result = build_release.run_trial(archive, version='0.6.630', commit=SHA_A)

            self.assertEqual(result['mode'], 'fresh')
            self.assertEqual(result['pid1'], 'systemd')
            self.assertEqual(result['negative_control']['tampered_exit_code'], 1)
            self.assertTrue(result['negative_control']['installed_tree_intact'])
            self.assertEqual(calls[0][:3], ['docker', 'run', '-d'])
            self.assertIn('/usr/lib/systemd/systemd', calls[0])
            self.assertEqual(calls[-1][:3], ['docker', 'rm', '-f'])

    def test_run_trial_fails_closed_if_tampered_install_succeeds_and_still_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = pathlib.Path(tmp) / 'os-0.6.630.tar.gz'
            self._make_tiny_archive(archive, '0.6.630', with_settings=False)
            calls: list[list[str]] = []

            def fake_run(argv, **kwargs):
                calls.append(list(argv))
                if argv[:2] == ['docker', 'exec']:
                    inner = argv[3:]
                    if inner == ['cat', '/proc/1/comm']:
                        return subprocess.CompletedProcess(argv, 0, 'systemd\n', '')
                    if inner == ['systemctl', 'is-system-running']:
                        return subprocess.CompletedProcess(argv, 0, 'degraded\n', '')
                    if inner[:2] == ['python3', '-c']:
                        payload = json.dumps({
                            'version': '0.6.630',
                            'release_json': {'version': '0.6.630'},
                            'archive_meta': {'commit': SHA_A},
                            'owner': 'j3w1',
                            'dev_host': 'forge',
                            'domain': 'example.com',
                            'settings_toml_checked': None,
                            'rollback_count': 0,
                            'unit_templates_count': 4,
                            'systemd_units_installed': [],
                        })
                        return subprocess.CompletedProcess(argv, 0, payload, '')
                    if inner == ['/usr/local/bin/omctl', 'host', 'update', 'integrity']:
                        return subprocess.CompletedProcess(argv, 0, 'PASS\n', '')
                return subprocess.CompletedProcess(argv, 0, '', '')

            with patch.object(build_release.shutil, 'which', return_value='/usr/bin/docker'), \
                 patch.object(build_release, '_run', side_effect=fake_run):
                with self.assertRaisesRegex(build_release.ReleaseError, 'Negative control FAILED'):
                    build_release.run_trial(archive, version='0.6.630', commit=SHA_A)

            self.assertEqual(calls[-1][:3], ['docker', 'rm', '-f'])


if __name__ == '__main__':
    unittest.main()
