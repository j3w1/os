"""Tests for tools/build-release.py and the hosted Cut release / Ship workflows."""
from __future__ import annotations

import datetime
import hashlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch
from urllib.error import HTTPError

import support  # noqa: F401
from support import ROOT, tool
import om_settings
import yaml

build_release = tool('build-release')

SHA_A = 'a' * 40
SHA_B = 'b' * 40
SHA_C = 'c' * 40
TREE_A = '1' * 40
TREE_B = '2' * 40


def _full_jobs():
    return [
        {'name': 'static', 'status': 'completed', 'conclusion': 'success'},
        *[{'name': name, 'status': 'completed', 'conclusion': 'success'} for name in tool('ci-groups').GROUPS],
        {'name': 'Pod checks', 'status': 'completed', 'conclusion': 'success'},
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
    def test_cut_needs_each_named_job_once_and_green(self):
        names = ['static', 'Layout & theme', 'Pages & panels', 'Dashboard & system', 'Phone & viewer',
                 'Browser engine & routes', 'Watch, seats & host', 'Telegram, cards & settings',
                 'Install, Windows & tools', 'Pod checks', 'Check the full test inventory']
        jobs = [dict(name=name, status='completed', conclusion='success') for name in names]
        self.assertTrue(build_release.is_full_green_run(jobs))
        for i, name in enumerate(names):
            with self.subTest(job=name):
                rest = jobs[:i] + jobs[i + 1:]
                self.assertFalse(build_release.is_full_green_run(rest))
                self.assertFalse(build_release.is_full_green_run(jobs + [jobs[i]]))
                self.assertFalse(build_release.is_full_green_run(rest + [dict(jobs[i], conclusion='failure')]))
                self.assertFalse(build_release.is_full_green_run(rest + [dict(jobs[i], conclusion='skipped')]))
                self.assertFalse(build_release.is_full_green_run(rest + [dict(jobs[i], name='Affected modules')]))

    def test_check_pod_ci_workflow_rejects_removed_skipped_or_partial_pod_job(self):
        import copy

        self.assertEqual(build_release.check_pod_ci_workflow(ROOT), [])
        main_wf = yaml.safe_load((ROOT / '.github/workflows/main.yml').read_text(encoding='utf-8'))
        pr_wf = yaml.safe_load((ROOT / '.github/workflows/pr.yml').read_text(encoding='utf-8'))
        self.assertEqual(build_release.check_pod_ci_workflow(main_wf=main_wf, pr_wf=pr_wf), [])

        def mutate_main(fn):
            m = copy.deepcopy(main_wf)
            fn(m)
            return build_release.check_pod_ci_workflow(main_wf=m, pr_wf=pr_wf)

        # Removed pod job, wrong name, conditional job, continue-on-error on job.
        self.assertTrue(mutate_main(lambda m: m['jobs'].pop('pod')))
        self.assertTrue(mutate_main(lambda m: m['jobs']['pod'].__setitem__('name', 'Other')))
        self.assertTrue(mutate_main(lambda m: m['jobs']['pod'].__setitem__('if', '${{ !inputs.modules }}')))
        self.assertTrue(mutate_main(lambda m: m['jobs']['pod'].__setitem__('continue-on-error', True)))

        # Conditional step, continue-on-error on step, missing runner step.
        self.assertTrue(mutate_main(lambda m: m['jobs']['pod']['steps'][-1].__setitem__('if', 'false')))
        self.assertTrue(mutate_main(lambda m: m['jobs']['pod']['steps'][-1].__setitem__('continue-on-error', True)))
        self.assertTrue(mutate_main(lambda m: m['jobs']['pod']['steps'].pop()))

        # Partial invocations or failure-swallowing shell commands must all fail.
        for bad_cmd in (
            'python3 -B tests/pod/run_pod_checks.py --suites models --skip-static --skip-smoke',
            'python3 -B tests/pod/run_pod_checks.py --suites models',
            'python3 -B tests/pod/run_pod_checks.py --skip-smoke',
            'python3 -B tests/pod/run_pod_checks.py --skip-static',
            'python3 -B tests/pod/run_pod_checks.py --jobs 4 || true',
            'python3 -B tests/pod/run_pod_checks.py --jobs 4; exit 0',
            'python3 -B tests/pod/run_pod_checks.py --jobs 4\necho ok',
        ):
            with self.subTest(bad_cmd=bad_cmd):
                self.assertTrue(mutate_main(lambda m, c=bad_cmd: m['jobs']['pod']['steps'][-1].__setitem__('run', c)))

        # Removing or weakening the independent static workflow gate must fail.
        self.assertTrue(mutate_main(lambda m: m['jobs']['static']['steps'].pop()))
        self.assertTrue(mutate_main(lambda m: m['jobs']['static']['steps'][-1].__setitem__('if', 'false')))
        self.assertTrue(mutate_main(lambda m: m['jobs']['static']['steps'][-1].__setitem__('continue-on-error', True)))
        self.assertTrue(mutate_main(lambda m: m['jobs']['static'].__setitem__('if', 'false')))

        # PR workflow weakening checks or verify must fail.
        for label, mut in (
            ('checks_if', lambda p: p['jobs']['checks'].__setitem__('if', 'false')),
            ('checks_continue', lambda p: p['jobs']['checks'].__setitem__('continue-on-error', True)),
            ('verify_continue', lambda p: p['jobs']['verify'].__setitem__('continue-on-error', True)),
            ('verify_drops_checks', lambda p: p['jobs']['verify']['needs'].remove('checks')),
        ):
            with self.subTest(pr_mutation=label):
                p = copy.deepcopy(pr_wf)
                mut(p)
                self.assertTrue(build_release.check_pod_ci_workflow(main_wf=main_wf, pr_wf=p))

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
            {'name': 'Affected modules', 'status': 'completed', 'conclusion': 'success'},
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
        self.assertEqual(result['prev_sha'], SHA_A)

    def test_refuses_incomplete_shard_set_and_missing_prev_tag_commit(self):
        # Incomplete shard set (only 2 of 8 shards) must not qualify as a full green run.
        incomplete_jobs = [
            {'name': 'static', 'status': 'completed', 'conclusion': 'success'},
            {'name': 'Layout & theme', 'status': 'completed', 'conclusion': 'success'},
            {'name': 'Pages & panels', 'status': 'completed', 'conclusion': 'success'},
            {'name': 'Check the full test inventory', 'status': 'completed', 'conclusion': 'success'},
        ]
        self.assertFalse(build_release.is_full_green_run(incomplete_jobs))

        # Previous release whose git tag SHA is missing cannot bind the upgrade trial.
        runs = [{
            'id': 302, 'head_sha': SHA_B, 'head_branch': 'main',
            'event': 'push', 'status': 'completed', 'conclusion': 'success',
        }]
        releases = [{
            'tag_name': 'v0.6.630', 'draft': False, 'prerelease': False,
            'assets': [{'name': 'os-0.6.630.tar.gz'}],
        }]
        with self.assertRaisesRegex(build_release.ReleaseError, 'no valid commit tag'):
            build_release.select_green_commit(
                main_commits=[SHA_B, SHA_A],
                runs=runs,
                jobs_for_run=lambda _id: _full_jobs(),
                existing_tags={},
                existing_releases=releases,
                is_ancestor=lambda _a, _b: False,
                tree_for_commit=lambda _sha: TREE_B,
            )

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

    def test_release_excludes_the_website_but_keeps_the_browser_guides(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            repo, _ = self._make_repo(base)
            shutil.copyfile(ROOT / '.gitattributes', repo / '.gitattributes')
            (repo / 'site/pages').mkdir(parents=True)
            (repo / 'site/pages/start.html').write_text('<h1>Start</h1>\n')
            (repo / 'site/package.json').write_text('{}\n')
            (repo / 'docs/browser').mkdir(parents=True)
            (repo / 'docs/browser/BROWSER.md').write_text('# Browser\n')
            _git(repo, 'add', '-A')
            _git(repo, 'commit', '-q', '-m', 'Track both site sources and browser guides')
            commit = _git(repo, 'rev-parse', 'HEAD')
            self.assertEqual(_git(repo, 'ls-tree', '-r', '--name-only', commit, 'site').splitlines(),
                             ['site/package.json', 'site/pages/start.html'])

            archive = base / 'os-0.6.630.tar.gz'
            build_release.build_archive(repo, commit, '0.6.630', archive)
            verified = build_release.verify_archive(archive, expected_version='0.6.630', expected_commit=commit)
            self.assertEqual(verified['commit'], commit)
            with tarfile.open(archive, 'r:gz') as tar:
                members = {name.partition('/')[2] for name in tar.getnames()}
                sums = tar.extractfile('os-0.6.630/SHA256SUMS').read().decode('utf-8')
            listed = {line.split('  ', 1)[1] for line in sums.splitlines()}
            for paths in (members, listed):
                self.assertIn('docs/browser/BROWSER.md', paths)
                self.assertFalse([p for p in paths if p == 'site' or p.startswith('site/')])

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

            with self.assertRaisesRegex(build_release.ReleaseError, 'Manifest checksum mismatch'):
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

    def test_verify_archive_never_executes_archive_verifier_and_catches_tampered_verifier(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            repo, commit = self._make_repo(base)
            good = base / 'os-0.6.630.tar.gz'
            build_release.build_archive(repo, commit, '0.6.630', good)

            marker = base / 'pwned.marker'
            evil_verifier = (
                f'import pathlib\n'
                f'pathlib.Path({str(marker)!r}).write_text("executed")\n'
                f'print("PASS")\n'
            ).encode('utf-8')
            tampered = base / 'evil' / 'os-0.6.630.tar.gz'
            tampered.parent.mkdir()
            with tarfile.open(good, 'r:gz') as src, tarfile.open(tampered, 'w:gz') as dst:
                for member in src.getmembers():
                    if member.name == 'os-0.6.630/AGENTS.md':
                        payload = b'tampered\n'
                        member.size = len(payload)
                        dst.addfile(member, io.BytesIO(payload))
                    elif member.name == 'os-0.6.630/tools/verify-release.py':
                        member.size = len(evil_verifier)
                        dst.addfile(member, io.BytesIO(evil_verifier))
                    elif member.isreg():
                        dst.addfile(member, src.extractfile(member))
                    else:
                        dst.addfile(member)

            with self.assertRaisesRegex(build_release.ReleaseError, 'Manifest checksum mismatch'):
                build_release.verify_archive(tampered, expected_version='0.6.630', expected_commit=commit)
            self.assertFalse(marker.exists(), 'verify_archive must never execute untrusted archive code')

    def test_verify_archive_rejects_root_symlink_hardlink_aliases_and_nested_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            repo, commit = self._make_repo(base)
            good = base / 'os-0.6.630.tar.gz'
            build_release.build_archive(repo, commit, '0.6.630', good)

            def copy_with_extra(name: str, extra: tarfile.TarInfo, *, drop_root: bool = False) -> pathlib.Path:
                out = base / name / 'os-0.6.630.tar.gz'
                out.parent.mkdir()
                with tarfile.open(good, 'r:gz') as src, tarfile.open(out, 'w:gz') as dst:
                    dst.addfile(extra)
                    for member in src.getmembers():
                        if drop_root and member.name.rstrip('/') == 'os-0.6.630':
                            continue
                        if member.isreg():
                            dst.addfile(member, src.extractfile(member))
                        else:
                            dst.addfile(member)
                return out

            root_sym = tarfile.TarInfo('os-0.6.630')
            root_sym.type = tarfile.SYMTYPE
            root_sym.linkname = '/etc'
            with self.assertRaisesRegex(build_release.ReleaseError, 'must be a directory'):
                build_release.verify_archive(copy_with_extra('rootsym', root_sym, drop_root=True))

            root_lnk = tarfile.TarInfo('os-0.6.630')
            root_lnk.type = tarfile.LNKTYPE
            root_lnk.linkname = 'os-0.6.630/AGENTS.md'
            with self.assertRaisesRegex(build_release.ReleaseError, 'must be a directory'):
                build_release.verify_archive(copy_with_extra('rootlnk', root_lnk, drop_root=True))

            dup_root = tarfile.TarInfo('os-0.6.630/')
            dup_root.type = tarfile.DIRTYPE
            with self.assertRaisesRegex(build_release.ReleaseError, 'Duplicate root'):
                build_release.verify_archive(copy_with_extra('duproot', dup_root))

            dot_alias = tarfile.TarInfo('os-0.6.630/.')
            dot_alias.type = tarfile.DIRTYPE
            with self.assertRaisesRegex(build_release.ReleaseError, 'Unsafe archive path'):
                build_release.verify_archive(copy_with_extra('dotalias', dot_alias))

            nested_git = tarfile.TarInfo('os-0.6.630/kit/.git')
            nested_git.type = tarfile.DIRTYPE
            with self.assertRaisesRegex(build_release.ReleaseError, r'\.git'):
                build_release.verify_archive(copy_with_extra('nestedgit', nested_git))

    def test_rebuild_guide_steps_verify_published_archive_and_reject_changed_file(self):
        guide = (ROOT / 'docs/build/REBUILD.md').read_text(encoding='utf-8')
        self.assertIn('https://github.com/j3w1/os/releases/download/vVERSION/os-VERSION.tar.gz', guide)
        self.assertNotIn('https://github.com/j3w1/os/archive/', guide)
        self.assertNotIn('~/dev/os/tools/verify-release.py', guide)
        self.assertIn('Ordinary pull requests leave `SHA256SUMS` alone',
                      (ROOT / 'AGENTS.md').read_text(encoding='utf-8'))

        block = guide.split('## 4. Copy the kit', 1)[1].split('```bash\n', 1)[1].split('```', 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            repo, _ = self._make_repo(base, claude_symlink=True)
            shutil.copyfile(ROOT / 'tools/verify-release.py', repo / 'tools/verify-release.py')
            (repo / 'SHA256SUMS').write_text('0' * 64 + '  kit/run.sh\n', encoding='utf-8')
            _git(repo, 'add', 'tools/verify-release.py', 'SHA256SUMS')
            _git(repo, 'commit', '-q', '-m', 'Add real verifier and stale manifest')
            (repo / 'kit/run.sh').write_text('#!/usr/bin/env bash\necho updated\n', encoding='utf-8')
            _git(repo, 'add', 'kit/run.sh')
            _git(repo, 'commit', '-q', '-m', 'Ordinary PR leaves SHA256SUMS alone')
            commit = _git(repo, 'rev-parse', 'HEAD')

            archive = base / 'os-0.6.641.tar.gz'
            build_release.build_archive(repo, commit, '0.6.641', archive)
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()

            fake_bin = base / 'bin'
            fake_bin.mkdir()
            (fake_bin / 'python3').symlink_to(sys.executable)
            env = {**os.environ, 'PATH': f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"}

            def render_steps(target: pathlib.Path, expected_sha: str) -> str:
                rendered = (
                    block
                    .replace('sudo ', '')
                    .replace('/tmp/os-source.tar.gz', str(archive))
                    .replace('/root/om-bootstrap', str(target))
                    .replace('WORKSTATION_SHA256', expected_sha)
                )
                for forbidden in ('sudo', '/root/om-bootstrap', '/tmp/os-source.tar.gz', 'WORKSTATION_SHA256'):
                    self.assertNotIn(forbidden, rendered)
                return rendered

            bootstrap = base / 'om-bootstrap'
            ok = subprocess.run(['bash', '-euo', 'pipefail', '-c', render_steps(bootstrap, digest)],
                                capture_output=True, text=True, env=env)
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            self.assertIn(f'{bootstrap}/source.tar.gz: OK', ok.stdout)
            self.assertIn('PASS release manifest', ok.stdout)

            verify_cmd = [step.strip() for step in render_steps(bootstrap, digest).split('&&')][-1]
            original = (bootstrap / 'os/kit/run.sh').read_bytes()
            (bootstrap / 'os/kit/run.sh').write_text('#!/usr/bin/env bash\necho tampered\n', encoding='utf-8')
            changed = subprocess.run(['bash', '-euo', 'pipefail', '-c', verify_cmd],
                                     capture_output=True, text=True, env=env)
            self.assertEqual(changed.returncode, 1, changed.stdout + changed.stderr)
            self.assertIn('FAIL release manifest', changed.stdout)
            self.assertIn('kit/run.sh', changed.stdout)

            (bootstrap / 'os/kit/run.sh').write_bytes(original)
            (bootstrap / 'os/unexpected.txt').write_text('extra\n', encoding='utf-8')
            extra = subprocess.run(['bash', '-euo', 'pipefail', '-c', verify_cmd],
                                   capture_output=True, text=True, env=env)
            self.assertEqual(extra.returncode, 1, extra.stdout + extra.stderr)
            self.assertIn('FAIL release manifest', extra.stdout)
            self.assertIn('unexpected.txt', extra.stdout)

            bad_bootstrap = base / 'om-bootstrap-bad'
            bad_sum = subprocess.run(['bash', '-euo', 'pipefail', '-c', render_steps(bad_bootstrap, '0' * 64)],
                                     capture_output=True, text=True, env=env)
            self.assertNotEqual(bad_sum.returncode, 0)
            self.assertFalse((bad_bootstrap / 'os').exists())


class ShipAndNotesTests(unittest.TestCase):
    def test_select_ship_release_rules(self):
        releases = [
            {
                'id': 100,
                'tag_name': 'v0.6.630',
                'draft': False,
                'prerelease': False,
                'assets': [{'id': 200, 'name': 'os-0.6.630.tar.gz'}],
            },
            {
                'id': 101,
                'tag_name': 'v0.6.631',
                'draft': False,
                'prerelease': True,
                'assets': [{'id': 201, 'name': 'os-0.6.631.tar.gz'}],
            },
        ]
        chosen = build_release.select_ship_release(releases)
        self.assertEqual(chosen, {
            'tag': 'v0.6.631',
            'version': '0.6.631',
            'asset': 'os-0.6.631.tar.gz',
            'release_id': '101',
            'asset_id': '201',
            'prev_tag': 'v0.6.630',
        })

        # Already shipped release is refused.
        with self.assertRaisesRegex(build_release.ReleaseError, 'already shipped'):
            build_release.select_ship_release(releases, requested_tag='v0.6.630')

        # Multiple pre-releases without explicit tag are refused.
        releases.append({
            'id': 102,
            'tag_name': 'v0.6.632',
            'draft': False,
            'prerelease': True,
            'assets': [{'id': 202, 'name': 'os-0.6.632.tar.gz'}],
        })
        with self.assertRaisesRegex(build_release.ReleaseError, 'Multiple open pre-releases'):
            build_release.select_ship_release(releases)

        # Extra asset on pre-release is refused.
        bad_assets = [
            {
                'id': 103,
                'tag_name': 'v0.6.633',
                'draft': False,
                'prerelease': True,
                'assets': [
                    {'id': 203, 'name': 'os-0.6.633.tar.gz'},
                    {'id': 204, 'name': 'extra.txt'},
                ],
            },
        ]
        with self.assertRaisesRegex(build_release.ReleaseError, 'exactly one asset'):
            build_release.select_ship_release(bad_assets, requested_tag='v0.6.633')

    def test_select_ship_release_refuses_downgrade_blank_and_explicit(self):
        # v0.6.631 is already shipped; stale v0.6.630 pre-release must never be promoted.
        releases = [
            {
                'id': 100,
                'tag_name': 'v0.6.630',
                'draft': False,
                'prerelease': True,
                'assets': [{'id': 200, 'name': 'os-0.6.630.tar.gz'}],
            },
            {
                'id': 101,
                'tag_name': 'v0.6.631',
                'draft': False,
                'prerelease': False,
                'assets': [{'id': 201, 'name': 'os-0.6.631.tar.gz'}],
            },
        ]
        with self.assertRaisesRegex(build_release.ReleaseError, 'newer than highest shipped'):
            build_release.select_ship_release(releases, requested_tag='')
        with self.assertRaisesRegex(build_release.ReleaseError, 'refusing downgrade'):
            build_release.select_ship_release(releases, requested_tag='v0.6.630')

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


class ShipReleaseTextTests(unittest.TestCase):
    def test_render_notes_uses_multiline_release_text_from_environment(self):
        release_text = 'New for users:\n\n- Faster starts\n- Literal `$(echo example)`\n\nFixes:\n\n- Clearer errors'
        with tempfile.TemporaryDirectory() as tmp:
            prs = pathlib.Path(tmp) / 'prs.json'
            prs.write_text(json.dumps([{'number': 12, 'title': 'Add a feature', 'author': 'alex'}]))
            stdout = io.StringIO()
            with patch.dict(os.environ, {'OS_RELEASE_TEXT': release_text}), redirect_stdout(stdout):
                status = build_release.main([
                    'render-notes', '--repo', 'j3w1/os', '--tag', 'v0.6.631', '--prev-tag', 'v0.6.630',
                    '--commit', SHA_B, '--headline', 'A shorter release page', '--prs-json', str(prs),
                ])
        self.assertEqual(status, 0)
        self.assertEqual(
            stdout.getvalue().split('\n\n', 1)[1],
            f'A shorter release page\n\n{release_text}\n\n## Pull requests\n\n'
            '- Add a feature by @alex in #12\n',
        )
        self.assertIn('https://github.com/j3w1/os/releases/tag/v0.6.630', stdout.getvalue().splitlines()[0])

    def test_oversized_text_is_rejected_before_looking_up_prs_or_writing_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            notes = pathlib.Path(tmp) / 'release-notes.md'
            outputs = pathlib.Path(tmp) / 'github-output'
            stderr = io.StringIO()
            with patch.dict(os.environ, {'OS_RELEASE_TEXT': 'é' * 3001}), redirect_stderr(stderr):
                with patch.object(build_release, '_git') as git:
                    status = build_release.main([
                        'render-notes', '--tag', 'v0.6.631',
                        '--out', str(notes), '--github-output', str(outputs),
                    ])
                git.assert_not_called()
            self.assertEqual(status, 1)
            self.assertIn('3000 characters', stderr.getvalue())
            self.assertFalse(notes.exists())
            self.assertFalse(outputs.exists())

    def test_a_block_that_can_hide_the_list_is_found_with_its_line_146(self):
        for kind, cases in (
                ('a code block', (
                    ('Text\n\n```\ncode', 3), ('~~~ sh\ncode\n```', 1), ('````\ncode\n```', 1), ('```\ncode\n``` end', 1),
                    ('```\ncode\n    ```', 1), ('```\na\n```\n\n```', 5), ('```\rcode', 1), ('```\r\ncode', 1),
                    ('- Item\n  ```\n  code\n```', 2), ('- ```\n  code', 1), ('- ```\ncode\n  ```', 1),
                    ('> ```\n> code\n\nText', 1), ('> ```\n> code\n```', 1), ('- > ```\n  > code\n  ```', 1),
                    ('>```\n>code', 1), ('> > ```\n> > code\n> ```', 1))),
                ('an HTML comment', (
                    ('Text\n<!-- note', 2), ('- <!-- note', 1), ('- > <!-- note', 1), ('10. Item\n    > <!-- note', 2),
                    ('<!-- a --> <!-- b', 1), ('<!-- a --> <!-- b\n-->', 1), ('<!-- a\n-->', 1), ('<details><!-- note', 1),
                    ('```\n```\n<!-- `a`', 3),
                    ('<!-- a --> `<!-- b`', 1), ('- <!-- a --> `<!-- b`', 1)))):
            for text, line in cases:
                with self.subTest(text=text):
                    found = build_release.unclosed_block(text)
                    self.assertIsNotNone(found)
                    self.assertEqual((found[0].startswith(kind), found[1]), (True, line))

    def test_closed_blocks_and_inline_code_pass_146(self):
        for text in ('```\ncode\n```', '```\ncode\n`````', '~~~ sh\n```\n~~~', '```\n<!--\n```', '```\n\n  code\n\n``` ',
                     '- Item\n\n  ```\n  code\n\n  ```\n- Next', '1. ```\n   code\n   ```', '- a\n  - ```\n    code\n    ```',
                     '> ```\n> code\n>\n> ```', '>```\n>code\n>```', '\t```\n\tcode\n\t```', '<!-- a --> Text <!-- b -->',
                     'Use ``` or `<!--` in a line', '``` a ``` in one line', '- `code` and ``two ` code``', ''):
            with self.subTest(text=text):
                self.assertIsNone(build_release.unclosed_block(text))

    def test_a_person_text_that_hides_the_list_is_refused_before_anything_is_written_146(self):
        code = 'opens a code block in line {} and does not close it in the same column.'
        comment = 'opens an HTML comment in line {} and does not close it in that line.'
        for headline, text, reason in (
                ('Fine', 'New:\n\n```\ncode', 'The release text ' + code.format(3)),
                ('Fine', '\n\n    ```\ncode', 'The release text ' + code.format(3)),
                ('Fine', '\t```\n    code\n    ```', 'The release text ' + code.format(1)),
                ('Fine', '\n<!-- note', 'The release text ' + comment.format(2)),
                ('<!-- note', '', 'The headline ' + comment.format(1)),
                ('~~~\nBig\n~~~', '', 'The headline ' + code.format(1))):
            with self.subTest(text=text, headline=headline), tempfile.TemporaryDirectory() as tmp:
                notes, stderr = pathlib.Path(tmp) / 'release-notes.md', io.StringIO()
                with (patch.dict(os.environ, {'OS_RELEASE_TEXT': text}), redirect_stderr(stderr),
                      patch.object(build_release, '_git') as git):
                    status = build_release.main(
                        ['render-notes', '--tag', 'v0.6.631', '--headline', headline, '--out', str(notes)])
                git.assert_not_called()
                self.assertEqual(status, 1)
                self.assertIn(reason, stderr.getvalue())
                self.assertFalse(notes.exists())

    def _render(self, tmp, prs, text=''):
        source, summary = pathlib.Path(tmp) / 'prs.json', pathlib.Path(tmp) / 'summary.md'
        source.write_text(json.dumps(prs))
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, {'OS_RELEASE_TEXT': text, 'GITHUB_STEP_SUMMARY': str(summary)}),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            status = build_release.main(['render-notes', '--repo', 'j3w1/os', '--tag', 'v0.6.631', '--commit', SHA_B,
                                         '--prs-json', str(source)])
        return status, stdout.getvalue(), summary.read_text() if summary.exists() else '', stderr.getvalue()

    def test_the_limit_counts_only_the_text_that_is_published_146(self):
        with tempfile.TemporaryDirectory() as tmp:
            status, notes, _, _ = self._render(tmp, [], '\n ' + 'x' * 3000 + ' \n\n')
            self.assertEqual(status, 0)
            self.assertIn('\n\n' + 'x' * 3000 + '\n\n## Pull requests', notes)
            status, _, _, stderr = self._render(tmp, [], 'x' * 3001)
            self.assertEqual(status, 1)
            self.assertIn('3000 characters', stderr)

    def test_a_collected_text_that_hides_the_list_is_left_out_and_named_146(self):
        prs = [
            {'number': 12, 'title': 'Add a feature', 'author': 'alex', 'body': '## Release note\n<!-- never closed\n'},
            {'number': 13, 'title': '<!-- Fix a crash', 'author': 'sam', 'labels': [{'name': 'fix'}]},
            {'number': 14, 'title': 'Add a page', 'author': 'alex', 'body': '## Release note\n```\ncode\n```\n'},
            {'number': 15, 'title': 'Add a button', 'author': 'alex'},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            status, notes, summary, _ = self._render(tmp, prs)
        self.assertEqual(status, 0)
        self.assertNotIn('<!--', notes)
        self.assertNotIn('```', notes)
        self.assertIn('## New\n\n- (text left out) (#12)\n- (text left out) (#14)\n- Add a button (#15)\n', notes)
        self.assertIn('- Add a feature by @alex in #12\n- (text left out) by @sam in #13\n', notes)
        self.assertIn('left out for #12, #13, #14.', summary)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self._render(tmp, prs[3:])[2], '')

    def test_the_run_summary_names_only_what_the_notes_leave_out_146(self):
        bad_note = {'number': 12, 'title': 'Add a feature', 'author': 'alex', 'body': '## Release note\n> <!-- open\n'}
        bad_title = {'number': 13, 'title': '> <!-- Add a page', 'author': 'sam'}
        for prs, text, named in (([bad_note, bad_title], '', 'for #12, #13.'), ([bad_note, bad_title], 'Text', 'for #13.'),
                                 ([bad_note], 'Text', ''), ([bad_title, dict(bad_title, title='Add a page')], '', '')):
            with self.subTest(named=named, text=text), tempfile.TemporaryDirectory() as tmp:
                status, notes, summary, _ = self._render(tmp, prs, text)
                self.assertEqual(status, 0)
                self.assertNotIn('<!--', notes)
                self.assertEqual('(text left out)' in notes, bool(named))
                self.assertTrue(summary.endswith(named + '\n') if named else summary == '')

    def test_blank_text_uses_automatic_sections_without_no_change_entry_under_new(self):
        prs = [
            {'number': 12, 'title': 'Rename tests', 'author': 'alex',
             'body': '## Release note\n\n- No user-facing change.\n'},
            {'number': 13, 'title': 'Add a feature', 'author': 'alex'},
            {'number': 14, 'title': 'Fix a crash', 'author': 'alex', 'labels': [{'name': 'fix'}]},
        ]
        notes = build_release.render_notes(
            repo='j3w1/os', tag='v0.6.630', commit=SHA_A, prs=prs, release_text=' \n ',
        )
        self.assertTrue(notes.startswith('First public release'))
        self.assertIn('## New\n\n- Add a feature (#13)\n\n## Fixes', notes)
        self.assertIn('- Fix a crash (#14)', notes)
        self.assertIn('## Pull requests\n\n- Rename tests by @alex in #12', notes)


class ShipSiteReminderTests(unittest.TestCase):
    def _footer_html(self, *commits: str) -> str:
        blocks = [
            f'<footer class="docs-footer"><div class="docs-footer-meta"><span>Commit {sha}</span>'
            '<button class="docs-footer-top">Back to top</button></div></footer>'
            for sha in commits
        ]
        return '<!doctype html><html><body>' + ''.join(blocks) + '</body></html>'

    def _minimal_sources(self) -> str:
        return json.dumps({
            'start': {'Intro': ['README.md']},
            'fix': {'Flow': ['docs/agents/ROLES.md']},
            'turn': {'Turn': ['docs/run/ADMIN.md']},
            'reach': {'Preview': ['docs/run/PREVIEWS.md']},
            'server': {'Release': ['docs/run/MAINTAIN.md']},
            'parts': {'Parts': ['docs/reference/COMMANDS.md']},
        })

    def test_affected_pages_named_in_canonical_order(self):
        real_sources = (ROOT / 'site/sources.json').read_text(encoding='utf-8')
        line = build_release.site_pages_reminder(
            repo='j3w1/os',
            commit=SHA_B,
            fetch_site=lambda url: (
                self.assertEqual(url, 'https://j3w1.github.io/os/')
                or self._footer_html(SHA_A, SHA_A)
            ),
            read_sources=lambda commit: real_sources if commit == SHA_B else None,
            changed_files_fn=lambda old, new: (
                ['docs/run/PREVIEWS.md', 'README.md', 'unrelated/file.txt']
                if (old, new) == (SHA_A, SHA_B) else None
            ),
        )
        self.assertEqual(line, 'site: check start, reach, parts')

    def test_nothing_to_check_when_no_listed_guides_changed_or_same_commit(self):
        sources = self._minimal_sources()
        unrelated = build_release.site_pages_reminder(
            repo='j3w1/os',
            commit=SHA_B,
            fetch_site=lambda _url: self._footer_html(SHA_A),
            read_sources=lambda _commit: sources,
            changed_files_fn=lambda _old, _new: ['kit/lib/unrelated.py'],
        )
        self.assertEqual(unrelated, 'site: nothing to check')

        def _should_not_diff(_old, _new):
            raise AssertionError('diff should not run when published commit equals release commit')

        same = build_release.site_pages_reminder(
            repo='j3w1/os',
            commit=SHA_B,
            fetch_site=lambda _url: self._footer_html(SHA_B),
            read_sources=lambda _commit: sources,
            changed_files_fn=_should_not_diff,
        )
        self.assertEqual(same, 'site: nothing to check')

    def test_unavailable_cases_list_all_six_pages_on_one_line_with_reason(self):
        sources = self._minimal_sources()
        prefix = 'site: check start, fix, turn, reach, server, parts ('

        def _http_404(url):
            raise HTTPError(url, 404, 'Not Found', hdrs=None, fp=None)

        def _multiline_err(_url):
            raise OSError('dns\nlookup failed')

        cases = [
            (
                dict(fetch_site=_http_404, read_sources=lambda _c: sources, changed_files_fn=lambda _a, _b: []),
                'HTTP 404',
            ),
            (
                dict(fetch_site=_multiline_err, read_sources=lambda _c: sources, changed_files_fn=lambda _a, _b: []),
                'dns lookup failed',
            ),
            (
                dict(fetch_site=lambda _u: '<html>no footer</html>', read_sources=lambda _c: sources,
                     changed_files_fn=lambda _a, _b: []),
                'published commit footer not found',
            ),
            (
                dict(fetch_site=lambda _u: self._footer_html(SHA_A, SHA_C), read_sources=lambda _c: sources,
                     changed_files_fn=lambda _a, _b: []),
                'published commit footers disagree',
            ),
            (
                dict(fetch_site=lambda _u: self._footer_html(SHA_A), read_sources=lambda _c: None,
                     changed_files_fn=lambda _a, _b: []),
                'site/sources.json unavailable',
            ),
            (
                dict(fetch_site=lambda _u: self._footer_html(SHA_A), read_sources=lambda _c: '{}',
                     changed_files_fn=lambda _a, _b: []),
                'site/sources.json invalid',
            ),
            (
                dict(fetch_site=lambda _u: self._footer_html(SHA_A), read_sources=lambda _c: sources,
                     changed_files_fn=lambda _a, _b: None),
                'could not diff published commit',
            ),
        ]
        for kwargs, expected_reason in cases:
            line = build_release.site_pages_reminder(repo='j3w1/os', commit=SHA_B, **kwargs)
            self.assertNotIn('\n', line)
            self.assertNotIn('\r', line)
            self.assertTrue(line.startswith(prefix), line)
            self.assertTrue(line.endswith(')'), line)
            self.assertIn(expected_reason, line)

        bad_scheme = build_release.site_pages_reminder(
            repo='j3w1/os',
            commit=SHA_B,
            site_url='http://j3w1.github.io/os/',
            read_sources=lambda _c: sources,
            changed_files_fn=lambda _a, _b: [],
        )
        self.assertTrue(bad_scheme.startswith(prefix), bad_scheme)
        self.assertIn('https', bad_scheme)

    def test_extract_published_site_commit_matches_site_build_footer(self):
        html = self._footer_html(*([SHA_A] * 6))
        self.assertEqual(build_release.extract_published_site_commit(html), (SHA_A, ''))

    def test_render_notes_cli_prints_one_nonblocking_line_and_never_fails_ship(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            repo = root / 'repo'
            repo.mkdir()
            _git(repo, 'init', '-b', 'main')
            (repo / 'site').mkdir()
            (repo / 'site/sources.json').write_text(self._minimal_sources(), encoding='utf-8')
            (repo / 'README.md').write_text('v1\n', encoding='utf-8')
            (repo / 'other.txt').write_text('v1\n', encoding='utf-8')
            _git(repo, 'add', '.')
            _git(repo, 'commit', '-m', 'initial')
            commit1 = _git(repo, 'rev-parse', 'HEAD')

            (repo / 'README.md').write_text('v2\n', encoding='utf-8')
            _git(repo, 'add', 'README.md')
            _git(repo, 'commit', '-m', 'update readme')
            commit2 = _git(repo, 'rev-parse', 'HEAD')

            prs = root / 'prs.json'
            prs.write_text(json.dumps([{'number': 12, 'title': 'Update docs', 'author': 'alex'}]), encoding='utf-8')

            for label, fake_fetch, check_line in (
                (
                    'affected',
                    lambda _url: self._footer_html(commit1),
                    lambda s: self.assertEqual(s, 'site: check start'),
                ),
                (
                    'unchanged',
                    lambda _url: self._footer_html(commit2),
                    lambda s: self.assertEqual(s, 'site: nothing to check'),
                ),
                (
                    'unavailable',
                    lambda _url: (_ for _ in ()).throw(OSError('offline')),
                    lambda s: (
                        self.assertTrue(s.startswith('site: check start, fix, turn, reach, server, parts ('), s),
                        self.assertIn('offline', s),
                    ),
                ),
            ):
                notes_path = root / f'notes-{label}.md'
                gh_out = root / f'out-{label}'
                stdout = io.StringIO()
                with patch.object(build_release, '_fetch_published_site', side_effect=fake_fetch):
                    with redirect_stdout(stdout):
                        status = build_release.main([
                            'render-notes', '--repo', 'j3w1/os', '--tag', 'v0.6.631', '--prev-tag', 'v0.6.630',
                            '--commit', commit2, '--git-dir', str(repo), '--prs-json', str(prs),
                            '--out', str(notes_path), '--github-output', str(gh_out),
                        ])
                self.assertEqual(status, 0, label)
                lines = stdout.getvalue().splitlines()
                self.assertEqual(len(lines), 1, (label, lines))
                check_line(lines[0])
                self.assertTrue(notes_path.is_file(), label)
                expected_sha = hashlib.sha256(notes_path.read_bytes()).hexdigest()
                self.assertEqual(gh_out.read_text(encoding='utf-8').strip(), f'notes_sha256={expected_sha}')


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
        self.assertEqual(set(self._on_block(wf).keys()), {'workflow_dispatch', 'schedule'})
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
        self.assertIn('publish-prerelease', raw)
        self.assertIn('--expected-commit "$PREV_SHA"', raw)

    def test_every_trial_requires_a_swap_free_runner_before_docker(self):
        cut = self._load_workflow('cut-release.yml')['jobs']
        pr = self._load_workflow('pr.yml')['jobs']
        guards = []
        for job in (cut['trial_update'], cut['trial_recovery'], pr['recovery']):
            scripts = [s.get('run', '') for s in job['steps']]
            guard = next(s for s in scripts if 'sudo swapoff -a' in s)
            trial = next(s for s in scripts if 'tools/build-release.py run-trial' in s)
            self.assertLess(scripts.index(guard), scripts.index(trial))
            guards.append(guard)
        self.assertEqual(len(set(guards)), 1)
        header = 'Filename Type Size Used Priority\n'
        with tempfile.TemporaryDirectory() as tmp:
            swaps = pathlib.Path(tmp) / 'swaps'
            for command, table, ok in [('true', header, True), ('false', header, False),
                                       ('true', header + '/swapfile file 100 0 -2\n', False),
                                       ('true', '', False), ('true', 'invalid\n', False)]:
                with self.subTest(command=command, table=table):
                    swaps.write_text(table)
                    script = guards[0].replace('sudo swapoff -a', command).replace('/proc/swaps', 'swaps')
                    result = subprocess.run(['bash', '-c', script], cwd=tmp, capture_output=True, text=True)
                    self.assertEqual(result.returncode == 0, ok)
                    self.assertIn('Filename' if ok else '::error::', result.stdout)

    def test_pr_selects_recovery_on_installer_changes_and_unreadable_diff(self):
        plan = self._load_workflow('pr.yml')['jobs']['plan']
        script = next(s['run'] for s in plan['steps'] if s.get('id') == 'select')
        self.assertIn("['pr_recovery_required'](paths)", script)
        self.assertEqual(plan['outputs']['recovery'], '${{ steps.select.outputs.recovery }}')
        self.assertFalse(build_release.pr_recovery_required({'README.md'}))
        self.assertTrue(build_release.pr_recovery_required(None))
        self.assertTrue(build_release.pr_recovery_required(set()))
        for path in ('install.sh', 'settings.example.toml', 'kit/lib/om_settings.py',
                     'tools/build-release.py', '.github/workflows/pr.yml', '.github/workflows/cut-release.yml'):
            with self.subTest(path=path):
                self.assertTrue(build_release.pr_recovery_required({'README.md', path}))

    def test_pr_focus_allows_sha256sums_and_durations_without_weakening_other_paths(self):
        plan = self._load_workflow('pr.yml')['jobs']['plan']
        script = next(s['run'] for s in plan['steps'] if s.get('id') == 'select')
        lines = script.strip().splitlines()
        self.assertEqual(lines[0], "python3 - <<'PY'")
        self.assertEqual(lines[-1], 'PY')
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            select_py = base / 'pr_plan_select.py'
            select_py.write_text('\n'.join(lines[1:-1]) + '\n', encoding='utf-8')
            fake_bin = base / 'bin'
            fake_bin.mkdir()
            fake_git = fake_bin / 'git'
            fake_git.write_text(
                '#!/bin/sh\n'
                'if [ "${FAKE_GIT_FAIL:-}" = "1" ]; then\n'
                '  exit 1\n'
                'fi\n'
                'if [ "$1" = "diff" ] && [ "$2" = "--no-renames" ] && [ "$3" = "--name-only" ] '
                '&& [ "$4" = "-z" ] && [ "$5" = "$BASE" ] && [ "$6" = "HEAD" ] && [ "$#" -eq 6 ]; then\n'
                '  exec "$FAKE_PYTHON" -c \'import os, sys; '
                'p = os.environ.get("FAKE_DIFF_PATHS", ""); '
                'sys.stdout.buffer.write(b"".join(x.encode() + b"\\0" for x in p.splitlines() if x))\'\n'
                'fi\n'
                'echo "unexpected git args: $*" >&2\n'
                'exit 2\n',
                encoding='utf-8',
            )
            os.chmod(fake_git, 0o755)

            count = 0

            def run_select(paths: list[str], *, fail: bool = False) -> dict[str, str]:
                nonlocal count
                count += 1
                out = base / f'github-output-{count}'
                env = {
                    **os.environ,
                    'PATH': f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    'BASE': SHA_A,
                    'GITHUB_OUTPUT': str(out),
                    'FAKE_PYTHON': sys.executable,
                    'FAKE_DIFF_PATHS': '\n'.join(paths),
                    'FAKE_GIT_FAIL': '1' if fail else '0',
                }
                proc = subprocess.run([sys.executable, str(select_py)],
                                      cwd=ROOT, env=env, capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                return dict(line.split('=', 1) for line in out.read_text(encoding='utf-8').splitlines())

            base_change = ['kit/lib/om_rebuild.py', 'tests/test_rebuild.py']
            short = run_select(base_change)
            short_modules = short['modules'].split(',') if short['modules'] else []
            self.assertIn('test_rebuild', short_modules)
            self.assertIn('test_tools', short_modules)
            self.assertEqual(short['recovery'], 'true')

            for extra in (['SHA256SUMS'], ['tests/durations.json'], ['SHA256SUMS', 'tests/durations.json']):
                with self.subTest(short_extra=extra):
                    selected = run_select([*base_change, *extra])
                    self.assertEqual(selected['modules'], short['modules'])
                    self.assertEqual(selected['recovery'], short['recovery'])

            for extra in ('README.md', 'docs/run/MAINTAIN.md', 'tests/support.py',
                          'kit/bin/omctl', '.github/workflows/pr.yml', 'SHA256SUMS.extra'):
                with self.subTest(full_extra=extra):
                    selected = run_select([*base_change, 'SHA256SUMS', extra])
                    self.assertEqual(selected['modules'], '')

            for only in (['SHA256SUMS'], ['tests/durations.json'], ['SHA256SUMS', 'tests/durations.json'], []):
                with self.subTest(only=only):
                    selected = run_select(only)
                    self.assertEqual(selected['modules'], '')

            unreadable = run_select([], fail=True)
            self.assertEqual(unreadable, {
                'modules': '',
                'recovery': 'true',
                'orca_stop': 'true',
                'release_return': 'true',
                'browser_file_dialog': 'true',
                'hermes_windows': 'true',
            })

    def test_pr_runs_and_requires_the_orca_stop_trial_only_for_files_that_stop_orca_212(self):
        import runpy
        trial = runpy.run_path(str(ROOT / 'tools/try-orca-stop.py'))
        jobs = self._load_workflow('pr.yml')['jobs']
        self.assertEqual(jobs['plan']['outputs']['orca_stop'], '${{ steps.select.outputs.orca_stop }}')
        self.assertIn("needs.plan.outputs.orca_stop == 'true'", jobs['orca_stop']['if'])
        self.assertLess(jobs['orca_stop']['timeout-minutes'], 5)
        self.assertNotIn('permissions', jobs['orca_stop'])
        self.assertIn('orca_stop', jobs['verify']['needs'])
        self.assertFalse(trial['needed']({'README.md', 'kit/lib/om_core.py'}))
        for paths in (None, set(), {'README.md', 'kit/lib/om_orca_update.py'}, {'kit/templates/orca-serve.service'}):
            self.assertTrue(trial['needed'](paths), paths)
        for path in trial['PATHS']:
            self.assertTrue((ROOT / path).is_file(), path)
        gate = jobs['verify']['steps'][0]
        self.assertEqual(gate['env']['STOP_REQUIRED'], '${{ needs.plan.outputs.orca_stop }}')
        self.assertEqual(gate['env']['STOP_TRIAL'], '${{ needs.orca_stop.result }}')
        for required in ('true', 'false', ''):
            for result in ('success', 'failure', 'cancelled', 'skipped', ''):
                with self.subTest(required=required, result=result):
                    env = dict(PLAN='success', CHECKS='success', REQUIRED='false', TRIAL='skipped',
                               STOP_REQUIRED=required, STOP_TRIAL=result)
                    done = subprocess.run(['bash', '-c', gate['run']], env=env, capture_output=True)
                    self.assertEqual(done.returncode == 0, (required, result) in {('true', 'success'), ('false', 'skipped')})

    def test_pr_runs_and_requires_the_release_return_trial_only_for_release_return_files_168(self):
        import runpy
        trial = runpy.run_path(str(ROOT / 'tools/try-release-return.py'))
        jobs = self._load_workflow('pr.yml')['jobs']
        self.assertEqual(jobs['plan']['outputs']['release_return'], '${{ steps.select.outputs.release_return }}')
        self.assertIn("needs.plan.outputs.release_return == 'true'", jobs['release_return']['if'])
        self.assertLessEqual(jobs['release_return']['timeout-minutes'], 10)
        self.assertNotIn('permissions', jobs['release_return'])
        self.assertIn('release_return', jobs['verify']['needs'])
        self.assertFalse(trial['needed']({'README.md', 'docs/run/MAINTAIN.md'}))
        expected_triggers = {
            'kit/lib/om_core.py', 'kit/lib/om_install.py', 'kit/lib/om_installed_release.py',
            'kit/lib/om_kit.py', 'kit/lib/om_release.py', 'kit/lib/om_release_jobs.py',
            'kit/lib/om_release_lane.py', 'kit/lib/om_retention.py',
            'kit/templates/om-release-recover.service',
            'tools/try-release-return.py', '.github/workflows/pr.yml',
        }
        self.assertTrue(expected_triggers <= set(trial['PATHS']))
        for paths in (None, set(), {'README.md', 'kit/lib/om_release_jobs.py'}, *({p} for p in sorted(expected_triggers))):
            self.assertTrue(trial['needed'](paths), paths)
        for path in trial['PATHS']:
            self.assertTrue((ROOT / path).is_file(), path)
        gate = jobs['verify']['steps'][0]
        self.assertEqual(gate['env']['RETURN_REQUIRED'], '${{ needs.plan.outputs.release_return }}')
        self.assertEqual(gate['env']['RETURN_TRIAL'], '${{ needs.release_return.result }}')
        for required in ('true', 'false', ''):
            for result in ('success', 'failure', 'cancelled', 'skipped', ''):
                with self.subTest(required=required, result=result):
                    env = dict(PLAN='success', CHECKS='success', REQUIRED='false', TRIAL='skipped',
                               STOP_REQUIRED='false', STOP_TRIAL='skipped',
                               RETURN_REQUIRED=required, RETURN_TRIAL=result)
                    done = subprocess.run(['bash', '-c', gate['run']], env=env, capture_output=True)
                    self.assertEqual(done.returncode == 0, (required, result) in {('true', 'success'), ('false', 'skipped')})

    def test_release_return_trial_refuses_non_hosted_runners_and_unsafe_inner_hosts_168(self):
        # 1. Outer launcher refuses unless BOTH GITHUB_ACTIONS=true and RUNNER_ENVIRONMENT=github-hosted
        for env_extra in (
            {},
            {'GITHUB_ACTIONS': 'true'},
            {'GITHUB_ACTIONS': 'true', 'RUNNER_ENVIRONMENT': 'self-hosted'},
            {'RUNNER_ENVIRONMENT': 'github-hosted'},
            {'GITHUB_ACTIONS': 'false', 'RUNNER_ENVIRONMENT': 'github-hosted'},
        ):
            with self.subTest(outer_env=env_extra):
                env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), **env_extra}
                done = subprocess.run([sys.executable, '-B', str(ROOT / 'tools/try-release-return.py'), '--case', 'box4'],
                                      env=env, capture_output=True, text=True)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn('Refused:', done.stderr)
        # 2. _require_disposable_container() isolates every guard independently
        import runpy
        trial = runpy.run_path(str(ROOT / 'tools/try-release-return.py'))
        guard = trial['_require_disposable_container']
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            dockerenv = base / '.dockerenv'
            marker = base / 'marker'
            existing_inst = base / 'om'
            existing_settings = base / 'settings.toml'
            dockerenv.write_text('')
            marker.write_text('')
            hosted = {'GITHUB_ACTIONS': 'true', 'RUNNER_ENVIRONMENT': 'github-hosted'}
            # Baseline: all prerequisites satisfied -> passes
            with (patch.dict(os.environ, hosted, clear=True),
                  patch('os.geteuid', return_value=0),
                  patch.object(pathlib.Path, 'read_text', return_value='systemd\n')):
                guard(marker=marker, dockerenv=dockerenv, installed=existing_inst, settings=existing_settings)
            # Missing .dockerenv with marker present -> refused
            dockerenv.unlink()
            with (patch.dict(os.environ, hosted, clear=True),
                  patch('os.geteuid', return_value=0),
                  patch.object(pathlib.Path, 'read_text', return_value='systemd\n')):
                with self.assertRaises(SystemExit) as ctx_docker:
                    guard(marker=marker, dockerenv=dockerenv, installed=existing_inst, settings=existing_settings)
                self.assertIn('container marker', str(ctx_docker.exception))
            dockerenv.write_text('')
            # Missing marker with .dockerenv present -> refused
            marker.unlink()
            with (patch.dict(os.environ, hosted, clear=True),
                  patch('os.geteuid', return_value=0),
                  patch.object(pathlib.Path, 'read_text', return_value='systemd\n')):
                with self.assertRaises(SystemExit) as ctx_marker:
                    guard(marker=marker, dockerenv=dockerenv, installed=existing_inst, settings=existing_settings)
                self.assertIn('container marker', str(ctx_marker.exception))
            marker.write_text('')
            # Non-root -> refused
            with (patch.dict(os.environ, hosted, clear=True),
                  patch('os.geteuid', return_value=os.getuid() or 1001),
                  patch.object(pathlib.Path, 'read_text', return_value='systemd\n')):
                with self.assertRaises(SystemExit) as ctx_root:
                    guard(marker=marker, dockerenv=dockerenv, installed=existing_inst, settings=existing_settings)
                self.assertIn('requires root', str(ctx_root.exception))
            # Non-systemd PID 1 -> refused
            with (patch.dict(os.environ, hosted, clear=True),
                  patch('os.geteuid', return_value=0),
                  patch.object(pathlib.Path, 'read_text', return_value='bash\n')):
                with self.assertRaises(SystemExit) as ctx_pid1:
                    guard(marker=marker, dockerenv=dockerenv, installed=existing_inst, settings=existing_settings)
                self.assertIn('systemd as PID 1', str(ctx_pid1.exception))
            # Existing installed dir, dangling installed symlink, existing settings, dangling settings symlink -> refused
            with (patch.dict(os.environ, hosted, clear=True),
                  patch('os.geteuid', return_value=0),
                  patch.object(pathlib.Path, 'read_text', return_value='systemd\n')):
                existing_inst.mkdir()
                with self.assertRaises(SystemExit) as ctx_inst:
                    guard(marker=marker, dockerenv=dockerenv, installed=existing_inst, settings=existing_settings)
                self.assertIn('existing OS installation', str(ctx_inst.exception))
                existing_inst.rmdir()
                existing_inst.symlink_to(base / 'dangling-om')
                with self.assertRaises(SystemExit) as ctx_inst_link:
                    guard(marker=marker, dockerenv=dockerenv, installed=existing_inst, settings=existing_settings)
                self.assertIn('existing OS installation', str(ctx_inst_link.exception))
                existing_inst.unlink()
                existing_settings.write_text('')
                with self.assertRaises(SystemExit) as ctx_set:
                    guard(marker=marker, dockerenv=dockerenv, installed=existing_inst, settings=existing_settings)
                self.assertIn('existing OS installation', str(ctx_set.exception))
                existing_settings.unlink()
                existing_settings.symlink_to(base / 'dangling-settings')
                with self.assertRaises(SystemExit) as ctx_set_link:
                    guard(marker=marker, dockerenv=dockerenv, installed=existing_inst, settings=existing_settings)
                self.assertIn('existing OS installation', str(ctx_set_link.exception))
        # 3. Inner CLI dispatch (main(['--inside-container', ...])) enforces _require_disposable_container
        # (not just _require_hosted_runner) with explicit present /.dockerenv and absent trial marker (a3.1 / a1.6 / a2.3).
        box4_called = []
        hosted_env = {
            'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
            'GITHUB_ACTIONS': 'true',
            'RUNNER_ENVIRONMENT': 'github-hosted',
        }
        orig_exists = pathlib.Path.exists
        orig_is_file = pathlib.Path.is_file

        def fake_exists(p):
            if p == pathlib.Path('/.dockerenv'):
                return True
            return orig_exists(p)

        def fake_is_file(p):
            if p == trial['CONTAINER_MARKER']:
                return False
            return orig_is_file(p)

        with (patch.dict(os.environ, hosted_env, clear=True),
              patch('os.geteuid', return_value=0),
              patch.object(pathlib.Path, 'read_text', return_value='systemd\n'),
              patch.object(pathlib.Path, 'exists', fake_exists),
              patch.object(pathlib.Path, 'is_file', fake_is_file),
              patch.dict(trial['CASES'], {'box4': lambda root: box4_called.append(root)})):
            with self.assertRaises(SystemExit) as ctx_cli:
                trial['main'](['--inside-container', '--case', 'box4'])
            self.assertIn('container marker', str(ctx_cli.exception))
        self.assertEqual(box4_called, [])

    def test_the_orca_stop_trial_uses_the_real_stop_settings_and_never_a_real_orca_212(self):
        import runpy
        trial = runpy.run_path(str(ROOT / 'tools/try-orca-stop.py'))
        template = (ROOT / 'kit/templates/orca-serve.service').read_text()
        unit = trial['unit_text'](template, 'hangs', pathlib.Path('/fixture'))
        self.assertIn('KillMode=process\n', unit)
        self.assertNotIn('orca-serve-start', unit)
        with self.assertRaises(SystemExit):
            trial['unit_text'](template.replace('KillMode=process', ''), 'hangs', pathlib.Path('/fixture'))
        with patch.dict(os.environ), patch.object(subprocess, 'run', side_effect=AssertionError('ran a command')):
            os.environ.pop('GITHUB_ACTIONS', None)
            with self.assertRaises(SystemExit):
                trial['main']()

    def test_pr_gate_requires_the_selected_trial_and_existing_checks(self):
        jobs = self._load_workflow('pr.yml')['jobs']
        self.assertIn('recovery', jobs['verify']['needs'])
        self.assertIn("needs.plan.outputs.recovery == 'true'", jobs['recovery']['if'])
        gate = jobs['verify']['steps'][0]
        self.assertEqual(gate['env']['TRIAL'], '${{ needs.recovery.result }}')
        self.assertEqual(gate['env']['REQUIRED'], '${{ needs.plan.outputs.recovery }}')
        for required in ('true', 'false', ''):
            for trial in ('success', 'failure', 'cancelled', 'skipped', ''):
                for plan, checks in [('success', 'success'), ('failure', 'success'), ('success', 'failure')]:
                    env = dict(PLAN=plan, CHECKS=checks, REQUIRED=required, TRIAL=trial)
                    with self.subTest(**env):
                        result = subprocess.run(['bash', '-c', gate['run']], env=env, capture_output=True)
                        allowed = (plan == checks == 'success' and
                                   (required, trial) in {('true', 'success'), ('false', 'skipped')})
                        self.assertEqual(result.returncode == 0, allowed)

    def test_cut_only_publishes_the_commit_github_will_attest(self):
        steps = self._load_workflow('cut-release.yml')['jobs']['resolve']['steps']
        step = next(s for s in steps if s.get('id') == 'check_provenance')
        self.assertEqual(step['env'], {'SELECTED': '${{ steps.select.outputs.sha }}',
                                       'DRY_RUN': '${{ inputs.dry_run }}'})
        for selected, dry_run, allowed in ((SHA_A, 'false', True), (SHA_B, 'false', False),
                                          (SHA_B, 'true', True), ('', 'false', False)):
            with self.subTest(selected=selected, dry_run=dry_run):
                result = subprocess.run(['bash', '-c', step['run']], text=True, capture_output=True,
                                        env={'GITHUB_SHA': SHA_A, 'SELECTED': selected, 'DRY_RUN': dry_run})
                self.assertEqual(result.returncode == 0, allowed)
                if not allowed:
                    self.assertIn(SHA_A, result.stdout)
                    self.assertIn(selected, result.stdout)
                    self.assertIn('start Cut release again', result.stdout)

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
        self.assertIn('promote-ship', raw)
        self.assertIn('RELEASE_ID', raw)
        self.assertIn('ASSET_ID', raw)
        self.assertIn('ASSET_SHA256', raw)
        self.assertIn('--prev-tag "$PREV_TAG"', raw)
        self.assertNotIn('isLatest', raw)

    def test_ship_passes_optional_release_text_as_data_to_read_only_prepare(self):
        wf = self._load_workflow('ship-release.yml')
        inputs = self._on_block(wf)['workflow_dispatch']['inputs']
        self.assertEqual(inputs['release_text']['type'], 'string')
        self.assertFalse(inputs['release_text']['required'])
        steps = wf['jobs']['prepare']['steps']
        render = next(step for step in steps if step.get('id') == 'notes')
        self.assertIn('render-notes', render['run'])
        self.assertEqual(render['env']['OS_RELEASE_TEXT'], '${{ inputs.release_text }}')
        self.assertNotIn('inputs.release_text', render['run'])


class PublishAndPromoteTests(unittest.TestCase):
    def test_publish_prerelease_reserves_tag_creates_draft_verifies_and_publishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tarball = pathlib.Path(tmp) / 'os-0.6.630.tar.gz'
            tarball.write_bytes(b'archive-bytes')
            digest = hashlib.sha256(b'archive-bytes').hexdigest()

            def make_cut_api(*, draft_digest=f'sha256:{digest}', post_tag_sha=SHA_A):
                state = {'published': False, 'patch_called': False, 'tag_reads': 0}

                def fake_api(endpoint, *, method='GET', body=None, **kwargs):
                    if (method, endpoint) == ('GET', 'repos/j3w1/os/git/ref/tags/v0.6.630'):
                        state['tag_reads'] += 1
                        if state['tag_reads'] == 1:
                            return 404, {'message': 'Not Found'}
                        sha_now = post_tag_sha if state['published'] else SHA_A
                        return 200, {'object': {'type': 'commit', 'sha': sha_now}}
                    if (method, endpoint) == ('GET', 'repos/j3w1/os/releases/tags/v0.6.630'):
                        return 404, {'message': 'Not Found'}
                    if (method, endpoint) == ('POST', 'repos/j3w1/os/git/refs'):
                        return 201, {'object': {'type': 'commit', 'sha': SHA_A}}
                    if (method, endpoint) == ('POST', 'repos/j3w1/os/releases'):
                        self.assertTrue(body['draft'])
                        self.assertTrue(body['prerelease'])
                        return 201, {'id': 500}
                    if method == 'POST' and endpoint.endswith('/releases/500/assets?name=os-0.6.630.tar.gz'):
                        return 201, {'id': 600, 'name': 'os-0.6.630.tar.gz'}
                    if (method, endpoint) == ('GET', 'repos/j3w1/os/releases/500'):
                        return 200, {
                            'id': 500, 'draft': not state['published'], 'prerelease': True, 'tag_name': 'v0.6.630',
                            'body': 'Pre-release',
                            'assets': [{'id': 600, 'name': 'os-0.6.630.tar.gz', 'digest': draft_digest}],
                        }
                    if (method, endpoint) == ('PATCH', 'repos/j3w1/os/releases/500'):
                        self.assertFalse(body['draft'])
                        self.assertTrue(body['prerelease'])
                        state['patch_called'] = True
                        state['published'] = True
                        return 200, {'id': 500, 'draft': False, 'prerelease': True}
                    raise AssertionError(f'Unexpected API call: {method} {endpoint}')

                return fake_api, state

            api, state = make_cut_api()
            res = build_release.publish_prerelease(
                repo='j3w1/os', tag='v0.6.630', version='0.6.630', sha=SHA_A,
                tarball_path=tarball, expected_sha256=digest, notes='Pre-release',
                api_request=api,
            )
            self.assertEqual(res['release_id'], 500)
            self.assertEqual(res['asset_id'], 600)
            self.assertEqual(state['tag_reads'], 3)  # absence + pre-PATCH + post-PATCH

            # a2.1: missing/empty draft asset digest must refuse before PATCH, leaving draft as draft.
            for missing_digest in (None, ''):
                api_missing, st_missing = make_cut_api(draft_digest=missing_digest)
                with self.assertRaisesRegex(build_release.ReleaseError, 'remains a draft'):
                    build_release.publish_prerelease(
                        repo='j3w1/os', tag='v0.6.630', version='0.6.630', sha=SHA_A,
                        tarball_path=tarball, expected_sha256=digest, notes='Pre-release',
                        api_request=api_missing,
                    )
                self.assertFalse(st_missing['patch_called'])

            # a2.3: tag moved between pre-PATCH and post-PATCH readback must fail naming both commits.
            api_moved, _ = make_cut_api(post_tag_sha=SHA_C)
            with self.assertRaisesRegex(build_release.ReleaseError, f'{SHA_C}.*{SHA_A}'):
                build_release.publish_prerelease(
                    repo='j3w1/os', tag='v0.6.630', version='0.6.630', sha=SHA_A,
                    tarball_path=tarball, expected_sha256=digest, notes='Pre-release',
                    api_request=api_moved,
                )

            # Transient 500 on absence probe must refuse, never treat error as 404.
            with self.assertRaisesRegex(build_release.ReleaseError, 'HTTP 500'):
                build_release.publish_prerelease(
                    repo='j3w1/os', tag='v0.6.630', version='0.6.630', sha=SHA_A,
                    tarball_path=tarball, expected_sha256=digest, notes='Pre-release',
                    api_request=lambda ep, **kw: (500, {'message': 'boom'}),
                )

            # Raced create-only ref (422) must stop before creating any release.
            def raced_ref(ep, *, method='GET', **kw):
                if method == 'GET':
                    return 404, {}
                if method == 'POST' and ep.endswith('/git/refs'):
                    return 422, {'message': 'Reference already exists'}
                raise AssertionError(f'Should not reach {method} {ep}')

            with self.assertRaisesRegex(build_release.ReleaseError, 'Create-only tag reservation failed'):
                build_release.publish_prerelease(
                    repo='j3w1/os', tag='v0.6.630', version='0.6.630', sha=SHA_A,
                    tarball_path=tarball, expected_sha256=digest, notes='Pre-release',
                    api_request=raced_ref,
                )

    def test_promote_ship_release_verifies_live_binding_and_latest_readback(self):
        digest = hashlib.sha256(b'payload').hexdigest()

        def make_api(*, asset_id=201, asset_digest=f'sha256:{digest}', pre_tag_sha=SHA_B, post_tag_sha=SHA_B,
                     latest_id=101, latest_tag='v0.6.631', pre_latest_status=200, pre_latest_tag='v0.6.630'):
            state = {'done': False, 'patch_called': False}

            def fake_api(endpoint, *, method='GET', body=None, **kwargs):
                if (method, endpoint) == ('GET', 'repos/j3w1/os/releases/101'):
                    return 200, {
                        'id': 101, 'tag_name': 'v0.6.631', 'draft': False,
                        'prerelease': not state['done'], 'body': '',
                        'assets': [{'id': asset_id, 'name': 'os-0.6.631.tar.gz', 'digest': asset_digest}],
                    }
                if (method, endpoint) == ('GET', 'repos/j3w1/os/git/ref/tags/v0.6.631'):
                    sha_now = post_tag_sha if state['done'] else pre_tag_sha
                    return 200, {'object': {'type': 'commit', 'sha': sha_now}}
                if (method, endpoint) == ('GET', 'repos/j3w1/os/releases/latest'):
                    if not state['done']:
                        if pre_latest_status == 404:
                            return 404, {'message': 'Not Found'}
                        return pre_latest_status, {'id': 100, 'tag_name': pre_latest_tag}
                    return 200, {'id': latest_id, 'tag_name': latest_tag, 'body': 'notes'}
                if (method, endpoint) == ('GET', 'repos/j3w1/os/releases?per_page=100&page=1'):
                    rows = []
                    if pre_latest_status != 404:
                        rows.append({
                            'id': 100, 'tag_name': pre_latest_tag, 'draft': False,
                            'prerelease': False, 'assets': [],
                        })
                    rows.append({
                        'id': 101, 'tag_name': 'v0.6.631', 'draft': False,
                        'prerelease': not state['done'], 'body': '',
                        'assets': [{'id': asset_id, 'name': 'os-0.6.631.tar.gz', 'digest': asset_digest}],
                    })
                    return 200, rows
                if (method, endpoint) == ('PATCH', 'repos/j3w1/os/releases/101'):
                    self.assertFalse(body['prerelease'])
                    self.assertEqual(body['make_latest'], 'true')
                    state['patch_called'] = True
                    state['done'] = True
                    return 200, {'id': 101}
                raise AssertionError(f'Unexpected API call: {method} {endpoint}')
            return fake_api, state

        api_ok, _ = make_api()
        res = build_release.promote_ship_release(
            repo='j3w1/os', release_id=101, asset_id=201, tag='v0.6.631',
            asset_name='os-0.6.631.tar.gz', asset_sha256=digest, commit=SHA_B,
            notes='notes', prev_tag='v0.6.630', api_request=api_ok,
        )
        self.assertTrue(res['latest_confirmed'])

        # First release (prev_tag='') succeeds when Latest returns 404.
        api_first, _ = make_api(pre_latest_status=404)
        res_first = build_release.promote_ship_release(
            repo='j3w1/os', release_id=101, asset_id=201, tag='v0.6.631',
            asset_name='os-0.6.631.tar.gz', asset_sha256=digest, commit=SHA_B,
            notes='notes', prev_tag='', api_request=api_first,
        )
        self.assertTrue(res_first['latest_confirmed'])

        # a2.1: missing/empty asset digest in Ship must refuse before PATCH (no download fallback).
        for missing_digest in (None, ''):
            api_nodig, st_nodig = make_api(asset_digest=missing_digest)
            with self.assertRaisesRegex(build_release.ReleaseError, 'digest missing or mismatched'):
                build_release.promote_ship_release(
                    repo='j3w1/os', release_id=101, asset_id=201, tag='v0.6.631',
                    asset_name='os-0.6.631.tar.gz', asset_sha256=digest, commit=SHA_B,
                    notes='notes', prev_tag='v0.6.630', api_request=api_nodig,
                )
            self.assertFalse(st_nodig['patch_called'])

        # a2.2: stale Ship retry (prepared against v0.6.630, but v0.6.631 is now Latest) must refuse with "prepare again".
        api_stale, st_stale = make_api(pre_latest_tag='v0.6.631')
        with self.assertRaisesRegex(build_release.ReleaseError, 'prepare again'):
            build_release.promote_ship_release(
                repo='j3w1/os', release_id=101, asset_id=201, tag='v0.6.631',
                asset_name='os-0.6.631.tar.gz', asset_sha256=digest, commit=SHA_B,
                notes='notes', prev_tag='v0.6.630', api_request=api_stale,
            )
        self.assertFalse(st_stale['patch_called'])

        # a2.2: first release prepared with prev_tag='' when a Latest exists must refuse with "prepare again".
        api_first_stale, st_first_stale = make_api(pre_latest_status=200, pre_latest_tag='v0.6.630')
        with self.assertRaisesRegex(build_release.ReleaseError, 'prepare again'):
            build_release.promote_ship_release(
                repo='j3w1/os', release_id=101, asset_id=201, tag='v0.6.631',
                asset_name='os-0.6.631.tar.gz', asset_sha256=digest, commit=SHA_B,
                notes='notes', prev_tag='', api_request=api_first_stale,
            )
        self.assertFalse(st_first_stale['patch_called'])

        # a2.3: tag moved after PATCH must fail naming both commits.
        api_post_moved, _ = make_api(post_tag_sha=SHA_C)
        with self.assertRaisesRegex(build_release.ReleaseError, f'{SHA_C}.*{SHA_B}'):
            build_release.promote_ship_release(
                repo='j3w1/os', release_id=101, asset_id=201, tag='v0.6.631',
                asset_name='os-0.6.631.tar.gz', asset_sha256=digest, commit=SHA_B,
                notes='notes', prev_tag='v0.6.630', api_request=api_post_moved,
            )

        # Replaced asset ID must refuse before PATCH.
        api_id, _ = make_api(asset_id=999)
        with self.assertRaisesRegex(build_release.ReleaseError, 'asset changed'):
            build_release.promote_ship_release(
                repo='j3w1/os', release_id=101, asset_id=201, tag='v0.6.631',
                asset_name='os-0.6.631.tar.gz', asset_sha256=digest, commit=SHA_B,
                notes='notes', prev_tag='v0.6.630', api_request=api_id,
            )

        # Changed asset digest must refuse before PATCH.
        api_dig, _ = make_api(asset_digest='sha256:' + '0' * 64)
        with self.assertRaisesRegex(build_release.ReleaseError, 'digest missing or mismatched'):
            build_release.promote_ship_release(
                repo='j3w1/os', release_id=101, asset_id=201, tag='v0.6.631',
                asset_name='os-0.6.631.tar.gz', asset_sha256=digest, commit=SHA_B,
                notes='notes', prev_tag='v0.6.630', api_request=api_dig,
            )

        # Moved tag commit before PATCH must refuse before PATCH.
        api_moved, st_moved = make_api(pre_tag_sha=SHA_C)
        with self.assertRaisesRegex(build_release.ReleaseError, 'moved'):
            build_release.promote_ship_release(
                repo='j3w1/os', release_id=101, asset_id=201, tag='v0.6.631',
                asset_name='os-0.6.631.tar.gz', asset_sha256=digest, commit=SHA_B,
                notes='notes', prev_tag='v0.6.630', api_request=api_moved,
            )
        self.assertFalse(st_moved['patch_called'])

        # Post-ship Latest readback mismatch must fail loudly.
        api_lat, _ = make_api(latest_id=999, latest_tag='v0.6.630')
        with self.assertRaisesRegex(build_release.ReleaseError, 'Latest release is'):
            build_release.promote_ship_release(
                repo='j3w1/os', release_id=101, asset_id=201, tag='v0.6.631',
                asset_name='os-0.6.631.tar.gz', asset_sha256=digest, commit=SHA_B,
                notes='notes', prev_tag='v0.6.630', api_request=api_lat,
            )

    def test_promote_ship_release_rechecks_live_release_list_before_patch(self):
        """#322: promote_ship_release re-reads the paginated live release list before the final ref check."""
        digest = hashlib.sha256(b'payload-632').hexdigest()

        def rel_row(rid, tag, *, prerelease=False, asset_id=None, asset_name=None, asset_digest=None):
            assets = []
            if asset_id is not None:
                assets.append({'id': asset_id, 'name': asset_name, 'digest': asset_digest})
            return {
                'id': rid, 'tag_name': tag, 'draft': False,
                'prerelease': prerelease, 'body': '', 'assets': assets,
            }

        def make_api(*, pages, pre_latest_status=200, pre_latest_tag='v0.6.630',
                     fail_first_ref=False, list_status_by_page=None):
            state = {'done': False, 'patch_called': False, 'calls': [], 'ref_attempts': 0}
            status_map = dict(list_status_by_page or {})

            def fake_api(endpoint, *, method='GET', body=None, **kwargs):
                state['calls'].append((method, endpoint))
                if (method, endpoint) == ('GET', 'repos/j3w1/os/releases/102'):
                    return 200, rel_row(
                        102, 'v0.6.632', prerelease=not state['done'],
                        asset_id=202, asset_name='os-0.6.632.tar.gz',
                        asset_digest=f'sha256:{digest}',
                    )
                if (method, endpoint) == ('GET', 'repos/j3w1/os/releases/latest'):
                    if not state['done']:
                        if pre_latest_status == 404:
                            return 404, {'message': 'Not Found'}
                        return pre_latest_status, {'id': 100, 'tag_name': pre_latest_tag}
                    return 200, {'id': 102, 'tag_name': 'v0.6.632', 'body': 'notes'}
                if method == 'GET' and endpoint.startswith('repos/j3w1/os/releases?per_page=100&page='):
                    page_num = int(endpoint.rsplit('page=', 1)[1])
                    if page_num in status_map:
                        return status_map[page_num]
                    if 1 <= page_num <= len(pages):
                        return 200, pages[page_num - 1]
                    return 200, []
                if (method, endpoint) == ('GET', 'repos/j3w1/os/git/ref/tags/v0.6.632'):
                    state['ref_attempts'] += 1
                    if fail_first_ref and state['ref_attempts'] == 1:
                        return 500, {'message': 'transient error'}
                    return 200, {'object': {'type': 'commit', 'sha': SHA_B}}
                if (method, endpoint) == ('PATCH', 'repos/j3w1/os/releases/102'):
                    state['patch_called'] = True
                    state['done'] = True
                    return 200, {'id': 102}
                raise AssertionError(f'Unexpected API call: {method} {endpoint}')

            return fake_api, state

        rel_630 = rel_row(100, 'v0.6.630', prerelease=False)
        rel_632_pre = rel_row(
            102, 'v0.6.632', prerelease=True,
            asset_id=202, asset_name='os-0.6.632.tar.gz', asset_digest=f'sha256:{digest}',
        )

        # 1. Normal Ship: v0.6.632 prepared over v0.6.630 succeeds and checks release list before tag ref & PATCH.
        api_ok, st_ok = make_api(pages=[[rel_630, rel_632_pre]])
        res = build_release.promote_ship_release(
            repo='j3w1/os', release_id=102, asset_id=202, tag='v0.6.632',
            asset_name='os-0.6.632.tar.gz', asset_sha256=digest, commit=SHA_B,
            notes='notes', prev_tag='v0.6.630', api_request=api_ok,
        )
        self.assertTrue(res['latest_confirmed'])
        self.assertTrue(st_ok['patch_called'])
        list_idx = st_ok['calls'].index(('GET', 'repos/j3w1/os/releases?per_page=100&page=1'))
        ref_idx = st_ok['calls'].index(('GET', 'repos/j3w1/os/git/ref/tags/v0.6.632'))
        patch_idx = st_ok['calls'].index(('PATCH', 'repos/j3w1/os/releases/102'))
        self.assertLess(list_idx, ref_idx)
        self.assertLess(ref_idx, patch_idx)

        # 2. Honest repetition: first attempt fails before PATCH, nothing shipped in between, retry succeeds.
        api_retry, st_retry = make_api(pages=[[rel_630, rel_632_pre]], fail_first_ref=True)
        with self.assertRaisesRegex(build_release.ReleaseError, 'Could not read tag ref'):
            build_release.promote_ship_release(
                repo='j3w1/os', release_id=102, asset_id=202, tag='v0.6.632',
                asset_name='os-0.6.632.tar.gz', asset_sha256=digest, commit=SHA_B,
                notes='notes', prev_tag='v0.6.630', api_request=api_retry,
            )
        self.assertFalse(st_retry['patch_called'])
        res_retry = build_release.promote_ship_release(
            repo='j3w1/os', release_id=102, asset_id=202, tag='v0.6.632',
            asset_name='os-0.6.632.tar.gz', asset_sha256=digest, commit=SHA_B,
            notes='notes', prev_tag='v0.6.630', api_request=api_retry,
        )
        self.assertTrue(res_retry['latest_confirmed'])
        self.assertTrue(st_retry['patch_called'])

        # 3. 632 prepared over 630, then 631 shipped while Latest still says 630 -> refuse before PATCH.
        rel_631 = rel_row(101, 'v0.6.631', prerelease=False)
        api_631, st_631 = make_api(pages=[[rel_630, rel_631, rel_632_pre]])
        with self.assertRaisesRegex(build_release.ReleaseError, 'v0.6.631.*prepare again'):
            build_release.promote_ship_release(
                repo='j3w1/os', release_id=102, asset_id=202, tag='v0.6.632',
                asset_name='os-0.6.632.tar.gz', asset_sha256=digest, commit=SHA_B,
                notes='notes', prev_tag='v0.6.630', api_request=api_631,
            )
        self.assertFalse(st_631['patch_called'])

        # 4. 632 prepared over 630, then 633 shipped while Latest still says 630 -> refuse downgrade before PATCH.
        rel_633 = rel_row(103, 'v0.6.633', prerelease=False)
        api_633, st_633 = make_api(pages=[[rel_630, rel_633, rel_632_pre]])
        with self.assertRaisesRegex(build_release.ReleaseError, 'v0.6.633.*prepare again'):
            build_release.promote_ship_release(
                repo='j3w1/os', release_id=102, asset_id=202, tag='v0.6.632',
                asset_name='os-0.6.632.tar.gz', asset_sha256=digest, commit=SHA_B,
                notes='notes', prev_tag='v0.6.630', api_request=api_633,
            )
        self.assertFalse(st_633['patch_called'])

        # 5. Paginated list: intervening shipped release on page 2 still stops promotion before PATCH.
        filler = [rel_row(1000 + i, f'v0.6.{i}', prerelease=False) for i in range(1, 99)]
        page1 = [rel_630, rel_632_pre, *filler]
        self.assertEqual(len(page1), 100)
        api_paged, st_paged = make_api(pages=[page1, [rel_633]])
        with self.assertRaisesRegex(build_release.ReleaseError, 'v0.6.633.*prepare again'):
            build_release.promote_ship_release(
                repo='j3w1/os', release_id=102, asset_id=202, tag='v0.6.632',
                asset_name='os-0.6.632.tar.gz', asset_sha256=digest, commit=SHA_B,
                notes='notes', prev_tag='v0.6.630', api_request=api_paged,
            )
        self.assertFalse(st_paged['patch_called'])
        self.assertIn(('GET', 'repos/j3w1/os/releases?per_page=100&page=2'), st_paged['calls'])

        # 6. First release (prev_tag='') prepared, then 631 shipped while Latest still 404 -> refuse before PATCH.
        api_first_race, st_first_race = make_api(pages=[[rel_631, rel_632_pre]], pre_latest_status=404)
        with self.assertRaisesRegex(build_release.ReleaseError, 'v0.6.631.*prepare again'):
            build_release.promote_ship_release(
                repo='j3w1/os', release_id=102, asset_id=202, tag='v0.6.632',
                asset_name='os-0.6.632.tar.gz', asset_sha256=digest, commit=SHA_B,
                notes='notes', prev_tag='', api_request=api_first_race,
            )
        self.assertFalse(st_first_race['patch_called'])

        # 7. Release list API failure (page 1 or page 2) fails closed before PATCH with recovery guidance.
        for case_name, pages_in, err_map in (
            ('page 1', [], {1: (500, {'message': 'boom'})}),
            ('page 2', [page1], {2: (500, {'message': 'boom'})}),
        ):
            with self.subTest(case_name):
                api_err, st_err = make_api(pages=pages_in, list_status_by_page=err_map)
                with self.assertRaisesRegex(build_release.ReleaseError, 'HTTP 500.*prepare again'):
                    build_release.promote_ship_release(
                        repo='j3w1/os', release_id=102, asset_id=202, tag='v0.6.632',
                        asset_name='os-0.6.632.tar.gz', asset_sha256=digest, commit=SHA_B,
                        notes='notes', prev_tag='v0.6.630', api_request=api_err,
                    )
                self.assertFalse(st_err['patch_called'])

        # 8. Release identity drift in live list refuses before PATCH.
        rel_632_swapped = rel_row(
            999, 'v0.6.632', prerelease=True,
            asset_id=202, asset_name='os-0.6.632.tar.gz', asset_digest=f'sha256:{digest}',
        )
        api_swap, st_swap = make_api(pages=[[rel_630, rel_632_swapped]])
        with self.assertRaisesRegex(build_release.ReleaseError, 'prepare again'):
            build_release.promote_ship_release(
                repo='j3w1/os', release_id=102, asset_id=202, tag='v0.6.632',
                asset_name='os-0.6.632.tar.gz', asset_sha256=digest, commit=SHA_B,
                notes='notes', prev_tag='v0.6.630', api_request=api_swap,
            )
        self.assertFalse(st_swap['patch_called'])

        # 9. Malformed release rows alongside valid 630/632 rows must stop before PATCH with prepare-again guidance.
        for case_name, bad_row in (
            ('missing tag_name', {'id': 103, 'draft': False, 'prerelease': False, 'assets': []}),
            ('blank tag_name', {'id': 103, 'tag_name': '   ', 'draft': False, 'prerelease': False, 'assets': []}),
            ('string prerelease', {'id': 103, 'tag_name': 'v0.6.633', 'draft': False, 'prerelease': 'false', 'assets': []}),
            ('string draft', {'id': 103, 'tag_name': 'v0.6.633', 'draft': 'false', 'prerelease': False, 'assets': []}),
            ('non-dict entry', 'not-a-dict'),
        ):
            with self.subTest(f'malformed:{case_name}'):
                api_bad, st_bad = make_api(pages=[[rel_630, rel_632_pre, bad_row]])
                with self.assertRaisesRegex(build_release.ReleaseError, 'prepare again'):
                    build_release.promote_ship_release(
                        repo='j3w1/os', release_id=102, asset_id=202, tag='v0.6.632',
                        asset_name='os-0.6.632.tar.gz', asset_sha256=digest, commit=SHA_B,
                        notes='notes', prev_tag='v0.6.630', api_request=api_bad,
                    )
                self.assertFalse(st_bad['patch_called'])

        # 10. Exhausting the page cap fails closed before PATCH with prepare-again guidance.
        page2_full = [rel_row(2000 + i, f'v0.6.{100 + i}', prerelease=False) for i in range(100)]
        self.assertEqual(len(page2_full), 100)
        api_cap, st_cap = make_api(pages=[page1, page2_full])
        with patch.object(build_release, 'SHIP_RELEASE_LIST_MAX_PAGES', 2):
            with self.assertRaisesRegex(build_release.ReleaseError, 'exceeded 2 pages.*prepare again'):
                build_release.promote_ship_release(
                    repo='j3w1/os', release_id=102, asset_id=202, tag='v0.6.632',
                    asset_name='os-0.6.632.tar.gz', asset_sha256=digest, commit=SHA_B,
                    notes='notes', prev_tag='v0.6.630', api_request=api_cap,
                )
        self.assertFalse(st_cap['patch_called'])

        # 11. Live default path uses gh api --paginate --slurp (Link headers), handling short multi-page lists and errors.
        api_live, st_live = make_api(pages=[])
        with patch.object(build_release, '_gh_api_request', side_effect=api_live), \
             patch.object(build_release, '_gh_api_json', return_value=[[rel_630, rel_632_pre], [rel_633]]) as mock_json:
            with self.assertRaisesRegex(build_release.ReleaseError, 'v0.6.633.*prepare again'):
                build_release.promote_ship_release(
                    repo='j3w1/os', release_id=102, asset_id=202, tag='v0.6.632',
                    asset_name='os-0.6.632.tar.gz', asset_sha256=digest, commit=SHA_B,
                    notes='notes', prev_tag='v0.6.630',
                )
        self.assertFalse(st_live['patch_called'])
        mock_json.assert_called_once_with('repos/j3w1/os/releases?per_page=100', paginate=True)

        api_live_err, st_live_err = make_api(pages=[])
        with patch.object(build_release, '_gh_api_request', side_effect=api_live_err), \
             patch.object(build_release, '_gh_api_json', side_effect=build_release.ReleaseError('api boom')):
            with self.assertRaisesRegex(build_release.ReleaseError, 'api boom.*prepare again'):
                build_release.promote_ship_release(
                    repo='j3w1/os', release_id=102, asset_id=202, tag='v0.6.632',
                    asset_name='os-0.6.632.tar.gz', asset_sha256=digest, commit=SHA_B,
                    notes='notes', prev_tag='v0.6.630',
                )
        self.assertFalse(st_live_err['patch_called'])


class InstallerFilesAndPublishGateTests(unittest.TestCase):
    def test_installer_file_list_covers_inventory_install_sensitive(self):
        import om_inventory

        for pattern in om_inventory.INSTALL_SENSITIVE:
            sample = pattern[:-3] + '/example.py' if pattern.endswith('/**') else pattern
            self.assertTrue(
                build_release.is_installer_file(sample),
                f'INSTALLER_FILE_PATTERNS must cover om_inventory.INSTALL_SENSITIVE entry {pattern!r}',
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
            changed_files_fn=lambda _p, _s: ['README.md', 'kit/lib/om_install.py'],
        )
        self.assertTrue(changed['installer_files_changed'])
        self.assertTrue(changed['recovery_install_required'])
        self.assertEqual(changed['recovery_install_reason'], 'installer-files-changed')
        self.assertEqual(changed['matched_files'], ['kit/lib/om_install.py'])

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
    govx_output = json.dumps({'op_id': 'op-0123456789ab', 'state': 'succeeded',
                              'unit': 'om-govx-0123456789ab-1.service', 'ok': True})

    def setUp(self):
        self.trial_keyboards = {}
        self.fixed = om_settings.fallback_values()
        self.accounts = {self.fixed['linux_user']: (1000, self.fixed['home'])}
        migrated = hasattr(om_settings, 'check_not_invented')
        self.host = 'os-trial' if migrated else self.fixed['machine_name']
        self.domain = 'trial.invalid' if migrated else self.fixed['domain']

    def test_trial_seed_passes_the_real_settings_loader_for_both_archives(self):
        example = (ROOT / 'settings.example.toml').read_bytes()
        self.assertEqual(example.decode(), om_settings.render_example())
        with tempfile.TemporaryDirectory() as tmp:
            for version in ('0.6.630', '0.6.631'):
                archive = pathlib.Path(tmp) / f'os-{version}.tar.gz'
                self._make_tiny_archive(archive, version, with_settings=True)
                expected, raw = build_release._read_archive_settings(archive)
                seed = pathlib.Path(tmp) / 'settings.toml'
                seed.write_text(raw, encoding='utf-8')
                seed.chmod(0o644)
                data = om_settings.load(seed, owner_uid=os.getuid(), check_account=True,
                                        machine={'user_info': self.accounts.get})
                self.assertEqual(expected['owner'], data['linux_user'])
                self.assertEqual(expected['home'], data['home'])
                self.assertEqual(expected['dev_host'], data['machine_name'])
                self.assertEqual(expected['domain'], data['domain'])
                self.assertEqual(om_settings.validate(tomllib.loads(raw)), data)
                if hasattr(om_settings, 'check_not_invented'):
                    om_settings.check_not_invented(data)
                    self.assertTrue(data['gateway']['enabled'])
                self.assertEqual(data['machine_name'], self.host)
                self.assertEqual(data['domain'], self.domain)
                with self.assertRaises(om_settings.SettingsError):
                    om_settings.load(seed, owner_uid=os.getuid(), check_account=True,
                                     machine={'user_info': lambda _: (1000, '/wrong-home')})
                with tarfile.open(archive) as tar:
                    self.assertEqual(tar.extractfile(f'os-{version}/settings.example.toml').read(), example)

    def _make_tiny_archive(
        self,
        path: pathlib.Path,
        version: str,
        *,
        with_settings: bool = False,
        layout: str | None = 'om',
    ) -> None:
        with tarfile.open(path, 'w:gz') as tar:
            if with_settings:
                raw = (ROOT / 'settings.example.toml').read_bytes()
                if version in self.trial_keyboards:
                    raw = raw.replace(b'keyboard = "us"', f'keyboard = "{self.trial_keyboards[version]}"'.encode())
                info = tarfile.TarInfo(f'os-{version}/settings.example.toml')
                info.size = len(raw)
                tar.addfile(info, io.BytesIO(raw))
            if layout == 'om':
                for rel in ('kit/lib/om_release.py', 'kit/lib/ce_release.py'):
                    raw = b"INSTALL_LAYOUT = 'om'\n"
                    info = tarfile.TarInfo(f'os-{version}/{rel}')
                    info.size = len(raw)
                    tar.addfile(info, io.BytesIO(raw))
            elif layout == 'om-only':
                raw = b"INSTALL_LAYOUT = 'om'\n"
                info = tarfile.TarInfo(f'os-{version}/kit/lib/om_release.py')
                info.size = len(raw)
                tar.addfile(info, io.BytesIO(raw))
            elif layout == 'ce-dev':
                raw = b"INSTALL_LAYOUT = 'ce-dev'\n"
                info = tarfile.TarInfo(f'os-{version}/kit/lib/ce_release.py')
                info.size = len(raw)
                tar.addfile(info, io.BytesIO(raw))
            elif layout == 'legacy-unmarked':
                raw = b'# legacy release without marker\n'
                info = tarfile.TarInfo(f'os-{version}/kit/lib/ce_release.py')
                info.size = len(raw)
                tar.addfile(info, io.BytesIO(raw))
            elif layout is not None:
                raw = f"INSTALL_LAYOUT = {layout!r}\n".encode('utf-8')
                info = tarfile.TarInfo(f'os-{version}/kit/lib/om_release.py')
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
                            'owner': self.fixed['linux_user'],
                            'dev_host': self.host,
                            'domain': self.domain,
                            'settings_toml_checked': True,
                            'rollback_count': 0,
                            'unit_templates_count': 4,
                            'systemd_units_installed': [],
                        })
                        return subprocess.CompletedProcess(argv, 0, payload, '')
                    if inner == ['/usr/local/bin/omctl', 'host', 'update', 'integrity']:
                        return subprocess.CompletedProcess(argv, 0, 'PASS installed source and managed configuration checked.\n', '')
                    if inner == ['bash', '/opt/release-trial/tampered/os-0.6.630/install.sh', 'dev', 'recovery', '--yes']:
                        return subprocess.CompletedProcess(
                            argv, 1, 'FAIL release manifest: these files do not match SHA256SUMS: VERSION\n', ''
                        )
                    if inner == ['cat', '/usr/local/lib/om/VERSION']:
                        return subprocess.CompletedProcess(argv, 0, '0.6.630\n', '')
                    if inner[:3] == ['/usr/bin/python3', '-I', '-c']:
                        return subprocess.CompletedProcess(argv, 0, self.govx_output, '')
                return subprocess.CompletedProcess(argv, 0, '', '')

            with patch.object(build_release.shutil, 'which', return_value='/usr/bin/docker'), \
                 patch.object(build_release, '_run', side_effect=fake_run):
                result = build_release.run_trial(archive, version='0.6.630', commit=SHA_A)

            self.assertEqual(calls[0][calls[0].index('--hostname') + 1], self.host)
            account = next(c for c in calls if any('useradd ' in word for word in c))
            self.assertEqual(account[-2:], [self.fixed['linux_user'], self.fixed['home']])
            self.assertEqual(result['mode'], 'fresh')
            self.assertEqual(result['pid1'], 'systemd')
            self.assertEqual(result['negative_control']['tampered_exit_code'], 1)
            self.assertTrue(result['negative_control']['installed_tree_intact'])
            self.assertEqual(calls[0][:3], ['docker', 'run', '-d'])
            self.assertIn('/usr/lib/systemd/systemd', calls[0])
            self.assertEqual(calls[-1][:3], ['docker', 'rm', '-f'])

    def test_run_trial_rejects_missing_settings_check_domain_mismatch_and_unrelated_neg_control_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = pathlib.Path(tmp) / 'os-0.6.630.tar.gz'
            self._make_tiny_archive(archive, '0.6.630', with_settings=True)

            def run_with(*, domain=None, settings_checked=True, neg_rc=1,
                         neg_out='FAIL release manifest: these files do not match SHA256SUMS: VERSION\n'):
                def fake_run(argv, **kwargs):
                    if argv[:2] == ['docker', 'exec']:
                        inner = argv[3:]
                        if inner == ['cat', '/proc/1/comm']:
                            return subprocess.CompletedProcess(argv, 0, 'systemd\n', '')
                        if inner == ['systemctl', 'is-system-running']:
                            return subprocess.CompletedProcess(argv, 0, 'running\n', '')
                        if inner[:2] == ['python3', '-c']:
                            return subprocess.CompletedProcess(argv, 0, json.dumps({
                                'version': '0.6.630',
                                'release_json': {'version': '0.6.630'},
                                'archive_meta': {'commit': SHA_A},
                                'owner': self.fixed['linux_user'],
                                'dev_host': self.host,
                                'domain': self.domain if domain is None else domain,
                                'settings_toml_checked': settings_checked,
                                'rollback_count': 0,
                                'rollback_versions': [],
                                'unit_templates_count': 4,
                                'systemd_units_installed': [],
                            }), '')
                        if inner == ['/usr/local/bin/omctl', 'host', 'update', 'integrity']:
                            return subprocess.CompletedProcess(argv, 0, 'PASS\n', '')
                        if inner == ['bash', '/opt/release-trial/tampered/os-0.6.630/install.sh', 'dev', 'recovery', '--yes']:
                            return subprocess.CompletedProcess(argv, neg_rc, neg_out, '')
                        if inner == ['cat', '/usr/local/lib/om/VERSION']:
                            return subprocess.CompletedProcess(argv, 0, '0.6.630\n', '')
                    return subprocess.CompletedProcess(argv, 0, '', '')

                with patch.object(build_release.shutil, 'which', return_value='/usr/bin/docker'), \
                     patch.object(build_release, '_run', side_effect=fake_run):
                    return build_release.run_trial(archive, version='0.6.630', commit=SHA_A)

            with self.assertRaisesRegex(build_release.ReleaseError, 'settings.toml was not verified'):
                run_with(settings_checked=None)
            with self.assertRaisesRegex(build_release.ReleaseError, 'Settings readback mismatch'):
                run_with(domain='wrong.invalid')
            with self.assertRaisesRegex(build_release.ReleaseError, 'expected manifest failure for VERSION'):
                run_with(neg_rc=125, neg_out='docker daemon error\n')
            with self.assertRaisesRegex(build_release.ReleaseError, 'expected manifest failure for VERSION'):
                run_with(neg_rc=1, neg_out='unrelated shell error\n')

    def test_run_trial_upgrade_verifies_previous_install_and_rollback_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            prev_archive = pathlib.Path(tmp) / 'os-0.6.630.tar.gz'
            new_archive = pathlib.Path(tmp) / 'os-0.6.631.tar.gz'
            self.trial_keyboards = {'0.6.630': 'de', '0.6.631': 'fr'}
            self._make_tiny_archive(prev_archive, '0.6.630', with_settings=True)
            self._make_tiny_archive(new_archive, '0.6.631', with_settings=True)

            def run_upgrade(*, rollback_versions):
                installed_ver = {'v': ''}
                seeded = []
                keyboards = []
                updater_calls = []
                tampered_checked = []

                def fake_run(argv, **kwargs):
                    if argv[:2] == ['docker', 'cp'] and argv[3].endswith(':/etc/om/settings.toml'):
                        # docker cp reads a private temporary file. The container sets mode 0644.
                        data = tomllib.loads(pathlib.Path(argv[2]).read_text(encoding='utf-8'))
                        config = om_settings.validate(data, check_account=True,
                                                      machine={'user_info': self.accounts.get})
                        seeded.append(config['machine_name'])
                        keyboards.append(config['keyboard'])
                    if argv[:2] == ['docker', 'exec']:
                        inner = argv[3:]
                        if inner == ['cat', '/proc/1/comm']:
                            return subprocess.CompletedProcess(argv, 0, 'systemd\n', '')
                        if inner == ['systemctl', 'is-system-running']:
                            return subprocess.CompletedProcess(argv, 0, 'running\n', '')
                        if inner == ['bash', '/opt/release-trial/prev/os-0.6.630/install.sh', 'dev', 'recovery', '--yes']:
                            installed_ver['v'] = '0.6.630'
                            return subprocess.CompletedProcess(argv, 0, 'ok\n', '')
                        if inner == [
                            '/usr/bin/python3', '-I', '-B',
                            f'/var/lib/om/release-src/{SHA_B[:12]}-1/tree/kit/bin/omctl',
                            'host', 'update', 'apply', '--no-pull', '--yes',
                        ]:
                            updater_calls.append(inner)
                            installed_ver['v'] = '0.6.631'
                            return subprocess.CompletedProcess(argv, 0, 'ok\n', '')
                        if inner == ['cat', '/usr/local/lib/om/VERSION']:
                            return subprocess.CompletedProcess(argv, 0, installed_ver['v'] + '\n', '')
                        if inner[:3] == ['/usr/bin/python3', '-I', '-c']:
                            return subprocess.CompletedProcess(argv, 0, self.govx_output, '')
                        if inner[:2] == ['python3', '-c'] and len(inner) >= 5:
                            return subprocess.CompletedProcess(argv, 0, json.dumps({
                                'version': '0.6.631',
                                'release_json': {'version': '0.6.631'},
                                'archive_meta': {'commit': SHA_B},
                                'owner': self.fixed['linux_user'],
                                'dev_host': self.host,
                                'domain': self.domain,
                                'settings_toml_checked': True,
                                'rollback_count': 1,
                                'rollback_versions': rollback_versions,
                                'unit_templates_count': 4,
                                'systemd_units_installed': [],
                            }), '')
                        if inner == ['/usr/local/bin/omctl', 'host', 'update', 'integrity']:
                            return subprocess.CompletedProcess(argv, 0, 'PASS\n', '')
                        if inner == ['bash', '/opt/release-trial/tampered/os-0.6.631/install.sh', 'dev', 'recovery', '--yes']:
                            tampered_checked.append(True)
                            return subprocess.CompletedProcess(
                                argv, 1, 'FAIL release manifest: these files do not match SHA256SUMS: VERSION\n', ''
                            )
                    return subprocess.CompletedProcess(argv, 0, '', '')

                with patch.object(build_release.shutil, 'which', return_value='/usr/bin/docker'), \
                     patch.object(build_release, '_run', side_effect=fake_run):
                    result = build_release.run_trial(
                        new_archive, version='0.6.631', commit=SHA_B,
                        prev_archive=prev_archive, prev_version='0.6.630',
                    )
                self.assertEqual(seeded, [self.host])
                self.assertEqual(keyboards, ['de'])
                self.assertEqual(len(updater_calls), 1)
                self.assertEqual(tampered_checked, [True])
                return result

            ok = run_upgrade(rollback_versions=['0.6.630'])
            self.assertEqual(ok['mode'], 'upgrade:0.6.630->0.6.631')
            self.assertIs(ok['layout_transition'], False)
            # Empty kit-* dir (no rollback VERSION matching prev_version) must be refused.
            with self.assertRaisesRegex(build_release.ReleaseError, 'rollback snapshot with VERSION'):
                run_upgrade(rollback_versions=[])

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

    def test_run_trial_runs_govx_systemd_step_and_fails_closed_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = pathlib.Path(tmp) / 'os-0.6.630.tar.gz'
            self._make_tiny_archive(archive, '0.6.630', with_settings=True)

            def run_case(*, govx_rc=0, output=self.govx_output):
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
                            return subprocess.CompletedProcess(argv, 0, json.dumps({
                                'version': '0.6.630',
                                'release_json': {'version': '0.6.630'},
                                'archive_meta': {'commit': SHA_A},
                                'owner': self.fixed['linux_user'],
                                'dev_host': self.host,
                                'domain': self.domain,
                                'settings_toml_checked': True,
                                'rollback_count': 0,
                                'rollback_versions': [],
                                'unit_templates_count': 4,
                                'systemd_units_installed': [],
                            }), '')
                        if inner == ['/usr/local/bin/omctl', 'host', 'update', 'integrity']:
                            return subprocess.CompletedProcess(argv, 0, 'PASS\n', '')
                        if inner == ['bash', '/opt/release-trial/tampered/os-0.6.630/install.sh', 'dev', 'recovery', '--yes']:
                            return subprocess.CompletedProcess(
                                argv, 1, 'FAIL release manifest: these files do not match SHA256SUMS: VERSION\n', ''
                            )
                        if inner == ['cat', '/usr/local/lib/om/VERSION']:
                            return subprocess.CompletedProcess(argv, 0, '0.6.630\n', '')
                        if inner[:3] == ['/usr/bin/python3', '-I', '-c']:
                            if govx_rc != 0:
                                return subprocess.CompletedProcess(
                                    argv, govx_rc, '', 'om-govx trial did not settle to succeeded\n'
                                )
                            return subprocess.CompletedProcess(argv, 0, output, '')
                    return subprocess.CompletedProcess(argv, 0, '', '')

                with patch.object(build_release.shutil, 'which', return_value='/usr/bin/docker'), \
                     patch.object(build_release, '_run', side_effect=fake_run):
                    return build_release.run_trial(archive, version='0.6.630', commit=SHA_A), calls

            ok_result, ok_calls = run_case(govx_rc=0)
            self.assertEqual(ok_result['govx_trial']['state'], 'succeeded')
            self.assertTrue(ok_result['govx_trial']['unit'].startswith('om-govx-'))
            govx_cmds = [c for c in ok_calls if c[:2] == ['docker', 'exec'] and c[3:6] == ['/usr/bin/python3', '-I', '-c']]
            self.assertEqual(len(govx_cmds), 1)
            self.assertIn("'dev.journal'", govx_cmds[0][6])

            with self.assertRaisesRegex(build_release.ReleaseError, 'om-govx trial did not settle'):
                run_case(govx_rc=2)
            for output in ('', '{}', self.govx_output.replace('succeeded', 'starting')):
                with self.subTest(output=output), self.assertRaises(build_release.ReleaseError):
                    run_case(output=output)

    def test_run_trial_upgrade_stages_orca_apprun_stub_and_updates_does_not_prove(self):
        with tempfile.TemporaryDirectory() as tmp:
            prev_archive = pathlib.Path(tmp) / 'os-0.6.630.tar.gz'
            new_archive = pathlib.Path(tmp) / 'os-0.6.631.tar.gz'
            self._make_tiny_archive(prev_archive, '0.6.630', with_settings=True)
            self._make_tiny_archive(new_archive, '0.6.631', with_settings=True)
            stub_scripts: list[str] = []
            installed_ver = {'v': ''}

            def fake_run(argv, **kwargs):
                if argv[:2] == ['docker', 'exec']:
                    inner = argv[3:]
                    if inner == ['cat', '/proc/1/comm']:
                        return subprocess.CompletedProcess(argv, 0, 'systemd\n', '')
                    if inner == ['systemctl', 'is-system-running']:
                        return subprocess.CompletedProcess(argv, 0, 'running\n', '')
                    if inner[:2] == ['python3', '-c'] and len(inner) == 3:
                        stub_scripts.append(inner[2])
                        return subprocess.CompletedProcess(argv, 0, '', '')
                    if inner == ['bash', '/opt/release-trial/prev/os-0.6.630/install.sh', 'dev', 'recovery', '--yes']:
                        installed_ver['v'] = '0.6.630'
                        return subprocess.CompletedProcess(argv, 0, 'ok\n', '')
                    if inner == [
                        '/usr/bin/python3', '-I', '-B',
                        f'/var/lib/om/release-src/{SHA_B[:12]}-1/tree/kit/bin/omctl',
                        'host', 'update', 'apply', '--no-pull', '--yes',
                    ]:
                        installed_ver['v'] = '0.6.631'
                        return subprocess.CompletedProcess(argv, 0, 'ok\n', '')
                    if inner == ['cat', '/usr/local/lib/om/VERSION']:
                        return subprocess.CompletedProcess(argv, 0, installed_ver['v'] + '\n', '')
                    if inner[:3] == ['/usr/bin/python3', '-I', '-c']:
                        return subprocess.CompletedProcess(argv, 0, self.govx_output, '')
                    if inner[:2] == ['python3', '-c'] and len(inner) >= 5:
                        return subprocess.CompletedProcess(argv, 0, json.dumps({
                            'version': '0.6.631',
                            'release_json': {'version': '0.6.631'},
                            'archive_meta': {'commit': SHA_B},
                            'owner': self.fixed['linux_user'],
                            'dev_host': self.host,
                            'domain': self.domain,
                            'settings_toml_checked': True,
                            'rollback_count': 1,
                            'rollback_versions': ['0.6.630'],
                            'unit_templates_count': 4,
                            'systemd_units_installed': [],
                        }), '')
                    if inner == ['/usr/local/bin/omctl', 'host', 'update', 'integrity']:
                        return subprocess.CompletedProcess(argv, 0, 'PASS\n', '')
                    if inner == ['bash', '/opt/release-trial/tampered/os-0.6.631/install.sh', 'dev', 'recovery', '--yes']:
                        return subprocess.CompletedProcess(
                            argv, 1, 'FAIL release manifest: these files do not match SHA256SUMS: VERSION\n', ''
                        )
                return subprocess.CompletedProcess(argv, 0, '', '')

            with patch.object(build_release.shutil, 'which', return_value='/usr/bin/docker'), \
                 patch.object(build_release, '_run', side_effect=fake_run):
                result = build_release.run_trial(
                    new_archive, version='0.6.631', commit=SHA_B,
                    prev_archive=prev_archive, prev_version='0.6.630',
                )
            self.assertTrue(any('/opt/orca/current/AppRun' in s for s in stub_scripts))
            notes = ' '.join(result['does_not_prove'])
            self.assertIn('Runs dev_configure() with stubbed host units and Orca AppRun', notes)
            self.assertNotIn('Does not run full dev_configure()', notes)


class PlannedCutTests(unittest.TestCase):
    def test_schedule_cron_concurrency_no_urgent_input_and_empty_dry_run_is_false(self):
        import yaml
        wf = yaml.safe_load((ROOT / '.github/workflows/cut-release.yml').read_text(encoding='utf-8'))
        on_block = wf.get('on') if 'on' in wf else wf[True]
        self.assertEqual(on_block['schedule'], [{'cron': '5 11 * * *'}])
        self.assertEqual(wf['concurrency'], {'group': 'release-cut', 'cancel-in-progress': False})
        dispatch_inputs = on_block['workflow_dispatch']['inputs']
        self.assertNotIn('urgent', dispatch_inputs)
        self.assertEqual(wf['permissions'], {'contents': 'read'})
        self.assertNotIn('issues', wf['jobs']['publish']['permissions'])

        resolve = wf['jobs']['resolve']
        steps = resolve['steps']
        self.assertTrue(any('cut-preview' in s.get('run', '') for s in steps))
        select = next(s for s in steps if s.get('id') == 'select')
        self.assertIn('--allow-noop', select['run'])
        self.assertIn('--wait-seconds 480', select['run'])
        self.assertIn('--target-sha "$GITHUB_SHA"', select['run'])
        # Execute the real workflow step snippet with a stub python3 to verify DRY_RUN handling.
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / 'bin'
            bin_dir.mkdir()
            stub = bin_dir / 'python3'
            stub.write_text(
                '#!/bin/sh\n'
                'exec "$REAL_PYTHON" -c \'import json, os, pathlib, sys; '
                'pathlib.Path(os.environ["ARGV_OUT"]).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")\' "$@"\n',
                encoding='utf-8',
            )
            stub.chmod(0o755)
            argv_out = pathlib.Path(tmp) / 'argv.json'
            gh_out = pathlib.Path(tmp) / 'gh.out'
            summary_out = pathlib.Path(tmp) / 'summary.md'
            for dry_val, want_flag in (('', False), ('false', False), ('true', True)):
                with self.subTest(dry_val=dry_val):
                    if argv_out.exists():
                        argv_out.unlink()
                    subprocess.run(
                        ['bash', '-c', select['run']],
                        env={
                            'PATH': f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                            'REAL_PYTHON': sys.executable,
                            'GH_TOKEN': 'tok',
                            'GITHUB_REF': 'refs/heads/main',
                            'GITHUB_REPOSITORY': 'j3w1/os',
                            'GITHUB_SHA': SHA_A,
                            'GITHUB_OUTPUT': str(gh_out),
                            'GITHUB_STEP_SUMMARY': str(summary_out),
                            'DRY_RUN': dry_val,
                            'ARGV_OUT': str(argv_out),
                        },
                        text=True,
                        capture_output=True,
                        check=True,
                    )
                    argv = json.loads(argv_out.read_text(encoding='utf-8'))
                    self.assertEqual(argv[:2], ['tools/build-release.py', 'select-commit'])
                    self.assertIn('--allow-noop', argv)
                    self.assertIn('--wait-seconds', argv)
                    self.assertIn('480', argv)
                    self.assertIn('--target-sha', argv)
                    self.assertIn(SHA_A, argv)
                    self.assertEqual('--dry-run' in argv, want_flag)

        prov = next(s for s in steps if s.get('id') == 'check_provenance')
        self.assertEqual(prov['if'], "${{ steps.select.outputs.outcome == 'cut' }}")
        # Scheduled run (empty DRY_RUN) still refuses a mismatched commit.
        res = subprocess.run(
            ['bash', '-c', prov['run']],
            env={'GITHUB_SHA': SHA_A, 'SELECTED': SHA_B, 'DRY_RUN': ''},
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(res.returncode, 0)

        publish_if = wf['jobs']['publish']['if']
        self.assertIn('inputs.dry_run != true', publish_if)
        self.assertIn("needs.resolve.outputs.outcome == 'cut'", publish_if)
        build_steps = wf['jobs']['build']['steps']
        self.assertTrue(any('render-notes' in s.get('run', '') for s in build_steps))
        pub_steps = wf['jobs']['publish']['steps']
        self.assertTrue(any('--notes-file' in s.get('run', '') for s in pub_steps))

    def test_resolve_cut_commit_quiet_noop_when_nothing_new(self):
        called = {'runs': 0}

        def fetch_runs():
            called['runs'] += 1
            return []

        complete_rel = [
            {'tag_name': 'v0.6.633', 'draft': False, 'prerelease': True, 'assets': [{'name': 'os-0.6.633.tar.gz'}]}
        ]
        res = build_release.resolve_cut_commit(
            target_sha=SHA_A,
            main_commits=[SHA_A],
            fetch_runs=fetch_runs,
            jobs_for_run=lambda _id: _full_jobs(),
            existing_tags={'v0.6.633': SHA_A},
            existing_releases=complete_rel,
            is_ancestor=lambda _a, _b: False,
            tree_for_commit=lambda _sha: TREE_A,
            allow_noop=True,
        )
        self.assertEqual(res['outcome'], 'nothing_new')
        self.assertEqual(res['nothing_new'], 'true')
        self.assertEqual(res['sha'], '')
        self.assertEqual(called['runs'], 0)

        older = build_release.resolve_cut_commit(
            target_sha=SHA_A,
            main_commits=[SHA_A],
            fetch_runs=fetch_runs,
            jobs_for_run=lambda _id: _full_jobs(),
            existing_tags={'v0.6.633': SHA_B},
            existing_releases=complete_rel,
            is_ancestor=lambda o, n: o == SHA_A and n == SHA_B,
            tree_for_commit=lambda _sha: TREE_A,
            allow_noop=True,
        )
        self.assertEqual(older['outcome'], 'nothing_new')

    def test_resolve_cut_commit_waits_for_in_progress_main_and_publishes_target_even_if_main_moved(self):
        clock = {'t': 0.0}
        sleeps = []

        def fake_sleep(sec):
            sleeps.append(sec)
            clock['t'] += sec

        responses = [
            [{'id': 901, 'head_sha': SHA_B, 'head_branch': 'main', 'event': 'push', 'status': 'queued', 'conclusion': None}],
            [{'id': 901, 'head_sha': SHA_B, 'head_branch': 'main', 'event': 'push', 'status': 'in_progress', 'conclusion': None}],
            [{'id': 901, 'head_sha': SHA_B, 'head_branch': 'main', 'event': 'push', 'status': 'completed', 'conclusion': 'success', 'html_url': 'https://example/runs/901'}],
        ]
        idx = {'i': 0}

        def fetch_runs():
            out = responses[min(idx['i'], len(responses) - 1)]
            idx['i'] += 1
            return out

        sha_c = 'c' * 40
        prev_rel = [{'tag_name': 'v0.6.633', 'draft': False, 'prerelease': False, 'assets': [{'name': 'os-0.6.633.tar.gz'}]}]
        res = build_release.resolve_cut_commit(
            target_sha=SHA_B,
            main_commits=[SHA_B, SHA_A],
            fetch_runs=fetch_runs,
            jobs_for_run=lambda _id: _full_jobs(),
            existing_tags={'v0.6.633': SHA_A},
            existing_releases=prev_rel,
            is_ancestor=lambda o, n: o == SHA_A and n == SHA_B,
            tree_for_commit=lambda _sha: TREE_B,
            live_main_sha=lambda: sha_c,
            is_commit_on_main=lambda o, n: o == SHA_B and n == sha_c,
            wait_seconds=480,
            poll_interval=15,
            monotonic=lambda: clock['t'],
            sleep=fake_sleep,
        )
        self.assertEqual(res['outcome'], 'cut')
        self.assertEqual(res['sha'], SHA_B)
        self.assertEqual(res['tag'], 'v0.6.634')
        self.assertEqual(sleeps, [15, 15])

        # Force-pushed away (target_sha no longer on main) must refuse.
        idx['i'] = 2
        with self.assertRaisesRegex(build_release.ReleaseError, 'no longer on main'):
            build_release.resolve_cut_commit(
                target_sha=SHA_B,
                main_commits=[SHA_B, SHA_A],
                fetch_runs=fetch_runs,
                jobs_for_run=lambda _id: _full_jobs(),
                existing_tags={'v0.6.633': SHA_A},
                existing_releases=prev_rel,
                is_ancestor=lambda o, n: o == SHA_A and n == SHA_B,
                tree_for_commit=lambda _sha: TREE_B,
                live_main_sha=lambda: sha_c,
                is_commit_on_main=lambda _o, _n: False,
            )

    def test_resolve_cut_commit_superseded_quietly_when_cancelled_by_newer_push(self):
        sha_c = 'c' * 40
        cancelled_runs = [
            {'id': 902, 'head_sha': SHA_B, 'head_branch': 'main', 'event': 'push',
             'status': 'completed', 'conclusion': 'cancelled', 'html_url': 'https://example/runs/902'}
        ]
        res = build_release.resolve_cut_commit(
            target_sha=SHA_B,
            main_commits=[SHA_B, SHA_A],
            fetch_runs=lambda: cancelled_runs,
            jobs_for_run=lambda _id: [],
            existing_tags={'v0.6.633': SHA_A},
            existing_releases=[],
            is_ancestor=lambda o, n: o == SHA_A and n == SHA_B,
            tree_for_commit=lambda _sha: TREE_B,
            live_main_sha=lambda: sha_c,
        )
        self.assertEqual(res['outcome'], 'superseded')
        self.assertEqual(res['nothing_new'], 'true')
        self.assertIn('superseded', res['reason'])

        with self.assertRaisesRegex(build_release.ReleaseError, 'cancelled without a newer push'):
            build_release.resolve_cut_commit(
                target_sha=SHA_B,
                main_commits=[SHA_B, SHA_A],
                fetch_runs=lambda: cancelled_runs,
                jobs_for_run=lambda _id: [],
                existing_tags={'v0.6.633': SHA_A},
                existing_releases=[],
                is_ancestor=lambda o, n: o == SHA_A and n == SHA_B,
                tree_for_commit=lambda _sha: TREE_B,
                live_main_sha=lambda: SHA_B,
            )

    def test_resolve_cut_commit_red_main_and_timeout_refuse_without_publishing(self):
        sleeps = []
        red_runs = [
            {'id': 903, 'head_sha': SHA_B, 'head_branch': 'main', 'event': 'push',
             'status': 'completed', 'conclusion': 'failure', 'html_url': 'https://example/runs/903'}
        ]
        with self.assertRaisesRegex(build_release.ReleaseError, 'finished failure.*runs/903'):
            build_release.resolve_cut_commit(
                target_sha=SHA_B,
                main_commits=[SHA_B, SHA_A],
                fetch_runs=lambda: red_runs,
                jobs_for_run=lambda _id: [],
                existing_tags={'v0.6.633': SHA_A},
                existing_releases=[],
                is_ancestor=lambda o, n: o == SHA_A and n == SHA_B,
                tree_for_commit=lambda _sha: TREE_B,
                sleep=sleeps.append,
            )
        self.assertEqual(sleeps, [])

        clock = {'t': 0.0}

        def fake_sleep(sec):
            sleeps.append(sec)
            clock['t'] += sec

        stuck_runs = [
            {'id': 904, 'head_sha': SHA_B, 'head_branch': 'main', 'event': 'push',
             'status': 'in_progress', 'conclusion': None, 'html_url': 'https://example/runs/904'}
        ]
        with self.assertRaisesRegex(build_release.ReleaseError, 'did not turn green within 60s'):
            build_release.resolve_cut_commit(
                target_sha=SHA_B,
                main_commits=[SHA_B, SHA_A],
                fetch_runs=lambda: stuck_runs,
                jobs_for_run=lambda _id: [],
                existing_tags={'v0.6.633': SHA_A},
                existing_releases=[],
                is_ancestor=lambda o, n: o == SHA_A and n == SHA_B,
                tree_for_commit=lambda _sha: TREE_B,
                wait_seconds=60,
                poll_interval=20,
                monotonic=lambda: clock['t'],
                sleep=fake_sleep,
            )
        self.assertEqual(sum(sleeps), 60)

    def test_resolve_cut_commit_incomplete_success_run_reports_missing_jobs(self):
        runs = [
            {'id': 905, 'head_sha': SHA_B, 'head_branch': 'main', 'event': 'push',
             'status': 'completed', 'conclusion': 'success', 'html_url': 'https://example/runs/905'}
        ]
        with self.assertRaises(build_release.ReleaseError) as ctx:
            build_release.resolve_cut_commit(
                target_sha=SHA_B,
                main_commits=[SHA_B, SHA_A],
                fetch_runs=lambda: runs,
                jobs_for_run=lambda _id: _full_jobs()[:-1],
                existing_tags={'v0.6.633': SHA_A},
                existing_releases=[],
                is_ancestor=lambda o, n: o == SHA_A and n == SHA_B,
                tree_for_commit=lambda _sha: TREE_B,
            )
        msg = str(ctx.exception)
        self.assertIn('did not contain all ten passing jobs', msg)
        self.assertIn('runs/905', msg)
        self.assertNotIn('finished success', msg)

    def test_resolve_cut_commit_dry_run_timeout_falls_back_to_newest_green(self):
        clock = {'t': 0.0}
        sleeps = []

        def fake_sleep(sec):
            sleeps.append(sec)
            clock['t'] += sec

        prev_sha = 'd' * 40
        runs = [
            {'id': 906, 'head_sha': SHA_B, 'head_branch': 'main', 'event': 'push',
             'status': 'in_progress', 'conclusion': None, 'html_url': 'https://example/runs/906'},
            {'id': 907, 'head_sha': SHA_A, 'head_branch': 'main', 'event': 'push',
             'status': 'completed', 'conclusion': 'success', 'html_url': 'https://example/runs/907'},
        ]
        prev_rel = [{'tag_name': 'v0.6.633', 'draft': False, 'prerelease': False, 'assets': [{'name': 'os-0.6.633.tar.gz'}]}]
        res = build_release.resolve_cut_commit(
            target_sha=SHA_B,
            main_commits=[SHA_B, SHA_A, prev_sha],
            fetch_runs=lambda: runs,
            jobs_for_run=lambda rid: _full_jobs() if rid == 907 else [],
            existing_tags={'v0.6.633': prev_sha},
            existing_releases=prev_rel,
            is_ancestor=lambda o, n: (o, n) in {(prev_sha, SHA_A), (prev_sha, SHA_B), (SHA_A, SHA_B)},
            tree_for_commit=lambda s: TREE_A if s == SHA_A else TREE_B,
            dry_run=True,
            wait_seconds=20,
            poll_interval=10,
            monotonic=lambda: clock['t'],
            sleep=fake_sleep,
        )
        self.assertEqual(res['outcome'], 'cut')
        self.assertEqual(res['sha'], SHA_A)
        self.assertEqual(res['tag'], 'v0.6.634')
        self.assertEqual(sum(sleeps), 20)

    def test_resolve_cut_commit_missing_main_run_superseded_and_timeout(self):
        sleeps = []
        res = build_release.resolve_cut_commit(
            target_sha=SHA_B,
            main_commits=[SHA_B, SHA_A],
            fetch_runs=lambda: [],
            jobs_for_run=lambda _id: [],
            existing_tags={'v0.6.633': SHA_A},
            existing_releases=[],
            is_ancestor=lambda o, n: o == SHA_A and n == SHA_B,
            tree_for_commit=lambda _sha: TREE_B,
            live_main_sha=lambda: SHA_C,
            sleep=sleeps.append,
        )
        self.assertEqual(res['outcome'], 'superseded')
        self.assertEqual(res['nothing_new'], 'true')
        self.assertIn('no Main run', res['reason'])
        self.assertEqual(sleeps, [])

        clock = {'t': 0.0}

        def fake_sleep(sec):
            sleeps.append(sec)
            clock['t'] += sec

        with self.assertRaisesRegex(build_release.ReleaseError, 'No Main workflow run found'):
            build_release.resolve_cut_commit(
                target_sha=SHA_B,
                main_commits=[SHA_B, SHA_A],
                fetch_runs=lambda: [],
                jobs_for_run=lambda _id: [],
                existing_tags={'v0.6.633': SHA_A},
                existing_releases=[],
                is_ancestor=lambda o, n: o == SHA_A and n == SHA_B,
                tree_for_commit=lambda _sha: TREE_B,
                live_main_sha=lambda: SHA_B,
                wait_seconds=480,
                poll_interval=20,
                monotonic=lambda: clock['t'],
                sleep=fake_sleep,
            )
        self.assertEqual(sum(sleeps), 60)

    def test_build_and_verify_archive_optional_urgent_mark(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / 'repo'
            repo.mkdir()
            _git(repo, 'init', '-b', 'main')
            (repo / 'README.md').write_text('hello\n', encoding='utf-8')
            _git(repo, 'add', 'README.md')
            _git(repo, 'commit', '-m', 'init')
            sha = _git(repo, 'rev-parse', 'HEAD')

            routine_out = pathlib.Path(tmp) / 'os-0.6.634.tar.gz'
            build_release.build_archive(repo, sha, '0.6.634', routine_out, urgent=False)
            with tarfile.open(routine_out, 'r:gz') as tar:
                meta = json.loads(tar.extractfile('os-0.6.634/RELEASE.json').read().decode('utf-8'))
            self.assertNotIn('urgent', meta)
            self.assertFalse(build_release.verify_archive(routine_out, expected_urgent=False)['urgent'])

            urgent_out = pathlib.Path(tmp) / 'os-0.6.635.tar.gz'
            build_release.build_archive(repo, sha, '0.6.635', urgent_out, urgent=True)
            with tarfile.open(urgent_out, 'r:gz') as tar:
                u_meta = json.loads(tar.extractfile('os-0.6.635/RELEASE.json').read().decode('utf-8'))
            self.assertIs(u_meta['urgent'], True)
            self.assertTrue(build_release.verify_archive(urgent_out, expected_urgent=True)['urgent'])
            with self.assertRaisesRegex(build_release.ReleaseError, 'urgent=True does not match expected False'):
                build_release.verify_archive(urgent_out, expected_urgent=False)

    def test_cut_preview_and_notes_before_tag(self):
        text = build_release.build_cut_preview(
            repo='j3w1/os',
            branch='main',
            latest_tag='v0.6.633',
            latest_sha=SHA_A,
            main_head=SHA_B,
            main_status='success',
            main_run_url='https://example/runs/1',
            merged_commits=[(SHA_B, 'Add planned Cut (#167)')],
            open_prs=[{'number': 170, 'title': 'Follow-up work', 'draft': True}],
        )
        self.assertIn('19:05 China time', text)
        self.assertIn('v0.6.633', text)
        self.assertIn('Add planned Cut (#167)', text)
        self.assertIn('#170 Follow-up work (draft)', text)

        empty = build_release.build_cut_preview(
            repo='j3w1/os',
            branch='main',
            latest_tag='v0.6.633',
            latest_sha=SHA_A,
            main_head=SHA_A,
            main_status='success',
            main_run_url='',
            merged_commits=[],
            open_prs=[],
        )
        self.assertIn('Nothing new merged since the last release.', empty)
        self.assertIn('No open pull requests.', empty)

        unavail = build_release.build_cut_preview(
            repo='j3w1/os',
            branch='main',
            latest_tag='v0.6.633',
            latest_sha=SHA_A,
            main_head=SHA_A,
            main_status='unavailable',
            main_run_url='',
            merged_commits=[],
            open_prs=None,
        )
        self.assertIn('- Open pull requests unavailable.', unavail)
        self.assertNotIn('No open pull requests.', unavail)

    def test_cmd_cut_preview_api_failure_reports_unavailable_instead_of_no_open_prs(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / 'repo'
            repo.mkdir()
            _git(repo, 'init', '-b', 'main')
            (repo / 'a.txt').write_text('1\n', encoding='utf-8')
            _git(repo, 'add', 'a.txt')
            _git(repo, 'commit', '-m', 'first')
            summary = pathlib.Path(tmp) / 'summary.md'
            buf = io.StringIO()
            with patch.object(build_release, '_gh_paginated_list', side_effect=build_release.ReleaseError('api down')), \
                 redirect_stdout(buf):
                rc = build_release.main([
                    'cut-preview', '--repo', 'j3w1/os', '--git-dir', str(repo), '--summary-out', str(summary),
                ])
            self.assertEqual(rc, 0)
            out = summary.read_text(encoding='utf-8')
            self.assertIn('Main checks: **unavailable**', out)
            self.assertIn('- Open pull requests unavailable.', out)
            self.assertNotIn('No open pull requests.', out)

    def test_render_notes_before_tag_and_publish_prerelease_notes_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / 'repo'
            repo.mkdir()
            _git(repo, 'init', '-b', 'main')
            (repo / 'kit/lib').mkdir(parents=True)
            (repo / 'kit/lib/om_release.py').write_text("INSTALL_LAYOUT = 'om'\n", encoding='utf-8')
            (repo / 'a.txt').write_text('1\n', encoding='utf-8')
            _git(repo, 'add', 'a.txt', 'kit/lib/om_release.py')
            _git(repo, 'commit', '-m', 'first')
            first = _git(repo, 'rev-parse', 'HEAD')
            _git(repo, 'tag', 'v0.6.630')
            (repo / 'a.txt').write_text('2\n', encoding='utf-8')
            _git(repo, 'add', 'a.txt')
            _git(repo, 'commit', '-m', 'second')
            second = _git(repo, 'rev-parse', 'HEAD')

            out_md = pathlib.Path(tmp) / 'notes.md'
            gh_out = pathlib.Path(tmp) / 'gh.out'
            prs = [{'number': 167, 'title': 'Planned Cut', 'body': '## Release note\nDaily evening Cut.\n', 'labels': [{'name': 'enhancement'}], 'user': {'login': 'j3w1'}, 'merged_at': '2026-12-27T00:00:00Z'}]
            with patch.object(build_release, '_gh_api_json', return_value=prs), \
                 patch.object(build_release, 'site_pages_reminder', return_value='site: nothing to check'):
                rc = build_release.main([
                    'render-notes', '--repo', 'j3w1/os', '--tag', 'v0.6.631',
                    '--prev-tag', 'v0.6.630', '--prev-sha', first, '--commit', second,
                    '--git-dir', str(repo), '--out', str(out_md), '--github-output', str(gh_out),
                ])
            self.assertEqual(rc, 0)
            body = out_md.read_text(encoding='utf-8')
            self.assertIn('Daily evening Cut. (#167)', body)
            self.assertIn('## Pull requests', body)

            # publish-prerelease verifies --notes-file digest before calling publish_prerelease.
            bad_digest = '0' * 64
            with patch.dict(os.environ, {'GITHUB_REF': 'refs/heads/main'}), \
                 patch.object(build_release, 'publish_prerelease') as pub:
                rc_bad = build_release.main([
                    'publish-prerelease', '--repo', 'j3w1/os', '--tag', 'v0.6.631', '--version', '0.6.631',
                    '--sha', second, '--archive', str(out_md), '--expected-sha256', 'a' * 64,
                    '--notes-file', str(out_md), '--expected-notes-sha256', bad_digest, '--require-main-ref',
                ])
            self.assertEqual(rc_bad, 1)
            pub.assert_not_called()

    def test_new_required_setting_without_default_fails_old_settings_validation(self):
        # Proves that keeping the previous release's settings.toml unchanged catches a new required setting.
        raw = (ROOT / 'settings.example.toml').read_text(encoding='utf-8')
        data = tomllib.loads(raw)
        data.update(machine_name='os-trial', domain='trial.invalid', web_address='dev.trial.invalid',
                    workstations=['trial-one'], dev_lan='198.18.0.10', esxi_lan='198.18.0.11',
                    public_ipv4='203.0.113.10')
        data['preview']['address'] = 'dev.trial.invalid'
        data['tailscale']['login'] = 'operator@trial.invalid'
        data['gateway'].update(enabled=True, lan='198.18.0.12')
        om_settings.validate(data)
        extra_spec = om_settings.Setting('', 'new_required_setting', 'name', 'New required setting.', 'x', 'name')
        with patch.dict(om_settings._BY_SECTION[''], {'new_required_setting': extra_spec}):
            with self.assertRaisesRegex(om_settings.SettingsError, 'Missing setting: new_required_setting'):
                om_settings.validate(data)

    def test_resolve_cut_commit_reports_half_finished_version_with_safe_repair_step(self):
        # Tag reserved without a release object -> fault, not nothing_new.
        with self.assertRaises(build_release.ReleaseError) as ctx_missing:
            build_release.resolve_cut_commit(
                target_sha=SHA_A,
                main_commits=[SHA_A],
                fetch_runs=lambda: [],
                jobs_for_run=lambda _id: [],
                existing_tags={'v0.6.633': SHA_A},
                existing_releases=[],
                is_ancestor=lambda _a, _b: False,
                tree_for_commit=lambda _sha: TREE_A,
                allow_noop=True,
            )
        msg_missing = str(ctx_missing.exception)
        self.assertIn('v0.6.633', msg_missing)
        self.assertIn('half-finished', msg_missing)
        self.assertIn('without a GitHub release', msg_missing)
        self.assertIn('Verify the original attested archive os-0.6.633.tar.gz', msg_missing)
        self.assertIn('only if the OS lead independently confirms v0.6.633 was never published or downloadable', msg_missing)
        self.assertNotIn('only because nothing was published', msg_missing)

        # Tag reserved with a draft release -> verify archive/finish upload first and require independent confirmation before deleting.
        draft_rel = [{'tag_name': 'v0.6.633', 'draft': True, 'prerelease': True, 'assets': [{'name': 'os-0.6.633.tar.gz'}]}]
        with self.assertRaises(build_release.ReleaseError) as ctx_draft:
            build_release.resolve_cut_commit(
                target_sha=SHA_A,
                main_commits=[SHA_A],
                fetch_runs=lambda: [],
                jobs_for_run=lambda _id: [],
                existing_tags={'v0.6.633': SHA_A},
                existing_releases=draft_rel,
                is_ancestor=lambda _a, _b: False,
                tree_for_commit=lambda _sha: TREE_A,
                allow_noop=True,
            )
        msg_draft = str(ctx_draft.exception)
        self.assertIn('v0.6.633', msg_draft)
        self.assertIn('draft release', msg_draft)
        self.assertIn('Verify the original attested archive os-0.6.633.tar.gz', msg_draft)
        self.assertIn('finishing the upload if needed', msg_draft)
        self.assertIn('only if the OS lead independently confirms v0.6.633 was never published or downloadable', msg_draft)
        self.assertNotIn('only because it was never published', msg_draft)

        # Published non-draft release missing its archive -> fault warning NEVER to delete a published release.
        pub_missing_asset = [{'tag_name': 'v0.6.633', 'draft': False, 'prerelease': True, 'assets': []}]
        with self.assertRaises(build_release.ReleaseError) as ctx_pub:
            build_release.resolve_cut_commit(
                target_sha=SHA_A,
                main_commits=[SHA_A],
                fetch_runs=lambda: [],
                jobs_for_run=lambda _id: [],
                existing_tags={'v0.6.633': SHA_A},
                existing_releases=pub_missing_asset,
                is_ancestor=lambda _a, _b: False,
                tree_for_commit=lambda _sha: TREE_A,
                allow_noop=True,
            )
        msg_pub = str(ctx_pub.exception)
        self.assertIn('missing archive os-0.6.633.tar.gz', msg_pub)
        self.assertIn('Never delete a published release', msg_pub)

        # Complete non-draft pre-release with archive -> quiet nothing_new.
        complete_rel = [
            {'tag_name': 'v0.6.633', 'draft': False, 'prerelease': True, 'assets': [{'name': 'os-0.6.633.tar.gz'}]}
        ]
        ok = build_release.resolve_cut_commit(
            target_sha=SHA_A,
            main_commits=[SHA_A],
            fetch_runs=lambda: [],
            jobs_for_run=lambda _id: [],
            existing_tags={'v0.6.633': SHA_A},
            existing_releases=complete_rel,
            is_ancestor=lambda _a, _b: False,
            tree_for_commit=lambda _sha: TREE_A,
            allow_noop=True,
        )
        self.assertEqual(ok['outcome'], 'nothing_new')

    def test_select_commit_stops_on_unreadable_github_main_ref_before_reserving_tag(self):
        green_runs = [
            {'id': 910, 'head_sha': SHA_B, 'head_branch': 'main', 'event': 'push',
             'status': 'completed', 'conclusion': 'success', 'html_url': 'https://example/runs/910'}
        ]
        prev_rel = [{'tag_name': 'v0.6.633', 'draft': False, 'prerelease': False, 'assets': [{'name': 'os-0.6.633.tar.gz'}]}]
        with self.assertRaisesRegex(build_release.ReleaseError, 'Could not read live main branch head'):
            build_release.resolve_cut_commit(
                target_sha=SHA_B,
                main_commits=[SHA_B, SHA_A],
                fetch_runs=lambda: green_runs,
                jobs_for_run=lambda _id: _full_jobs(),
                existing_tags={'v0.6.633': SHA_A},
                existing_releases=prev_rel,
                is_ancestor=lambda o, n: o == SHA_A and n == SHA_B,
                tree_for_commit=lambda _sha: TREE_B,
                live_main_sha=lambda: None,
            )

        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / 'repo'
            repo.mkdir()
            _git(repo, 'init', '-b', 'main')
            (repo / 'a.txt').write_text('1\n', encoding='utf-8')
            _git(repo, 'add', 'a.txt')
            _git(repo, 'commit', '-m', 'first')
            _git(repo, 'tag', 'v0.6.630')
            (repo / 'a.txt').write_text('2\n', encoding='utf-8')
            _git(repo, 'add', 'a.txt')
            _git(repo, 'commit', '-m', 'second')
            second = _git(repo, 'rev-parse', 'HEAD')

            def fake_paginated(path, **kwargs):
                if '/releases?' in path:
                    return [{'tag_name': 'v0.6.630', 'draft': False, 'prerelease': False,
                             'assets': [{'name': 'os-0.6.630.tar.gz'}]}]
                if '/workflows/' in path:
                    return [{'id': 911, 'head_sha': second, 'head_branch': 'main', 'event': 'push',
                             'status': 'completed', 'conclusion': 'success', 'html_url': 'https://example/runs/911'}]
                if '/jobs?' in path:
                    return _full_jobs()
                return []

            # Case 1: HTTP 503 reading live main ref stops in resolve with zero POST (no tag reserved).
            api_calls: list[tuple[str, str]] = []

            def fake_api_503(path, method='GET', **kwargs):
                api_calls.append((path, method))
                return 503, {}

            summary1 = pathlib.Path(tmp) / 'summary1.md'
            err1 = io.StringIO()
            with patch.dict(os.environ, {'GITHUB_REF': 'refs/heads/main'}), \
                 patch.object(build_release, '_gh_paginated_list', side_effect=fake_paginated), \
                 patch.object(build_release, '_gh_api_request', side_effect=fake_api_503), \
                 redirect_stderr(err1):
                rc1 = build_release.main([
                    'select-commit', '--repo', 'j3w1/os', '--git-dir', str(repo),
                    '--require-main-ref', '--target-sha', second, '--allow-noop',
                    '--wait-seconds', '0', '--summary-out', str(summary1),
                ])
            self.assertEqual(rc1, 1)
            self.assertIn('Could not read live main branch head from GitHub (HTTP 503)', summary1.read_text(encoding='utf-8'))
            self.assertEqual([c for c in api_calls if c[1] == 'POST'], [])

            # Case 2: HTTP 502 on compare API stops with plain message and zero POST (no tag reserved).
            api_calls2: list[tuple[str, str]] = []

            def fake_api_compare_502(path, method='GET', **kwargs):
                api_calls2.append((path, method))
                if 'git/ref/heads/main' in path:
                    return 200, {'object': {'sha': SHA_C}}
                return 502, {}

            summary2 = pathlib.Path(tmp) / 'summary2.md'
            err2 = io.StringIO()
            with patch.dict(os.environ, {'GITHUB_REF': 'refs/heads/main'}), \
                 patch.object(build_release, '_gh_paginated_list', side_effect=fake_paginated), \
                 patch.object(build_release, '_gh_api_request', side_effect=fake_api_compare_502), \
                 redirect_stderr(err2):
                rc2 = build_release.main([
                    'select-commit', '--repo', 'j3w1/os', '--git-dir', str(repo),
                    '--require-main-ref', '--target-sha', second, '--allow-noop',
                    '--wait-seconds', '0', '--summary-out', str(summary2),
                ])
            self.assertEqual(rc2, 1)
            out2 = summary2.read_text(encoding='utf-8')
            self.assertIn('Could not verify whether', out2)
            self.assertIn('HTTP 502', out2)
            self.assertEqual([c for c in api_calls2 if c[1] == 'POST'], [])

            # Case 3: Malformed HTTP 200 on live main ref stops with plain message and zero POST.
            api_calls3: list[tuple[str, str]] = []

            def fake_api_bad_ref_200(path, method='GET', **kwargs):
                api_calls3.append((path, method))
                return 200, {'object': {'sha': 'not-a-40-hex-sha'}}

            summary3 = pathlib.Path(tmp) / 'summary3.md'
            err3 = io.StringIO()
            with patch.dict(os.environ, {'GITHUB_REF': 'refs/heads/main'}), \
                 patch.object(build_release, '_gh_paginated_list', side_effect=fake_paginated), \
                 patch.object(build_release, '_gh_api_request', side_effect=fake_api_bad_ref_200), \
                 redirect_stderr(err3):
                rc3 = build_release.main([
                    'select-commit', '--repo', 'j3w1/os', '--git-dir', str(repo),
                    '--require-main-ref', '--target-sha', second, '--allow-noop',
                    '--wait-seconds', '0', '--summary-out', str(summary3),
                ])
            self.assertEqual(rc3, 1)
            self.assertIn('unreadable main branch head', summary3.read_text(encoding='utf-8'))
            self.assertEqual([c for c in api_calls3 if c[1] == 'POST'], [])

            # Case 4: Malformed HTTP 200 compare status stops with plain message and zero POST.
            api_calls4: list[tuple[str, str]] = []

            def fake_api_bad_compare_200(path, method='GET', **kwargs):
                api_calls4.append((path, method))
                if 'git/ref/heads/main' in path:
                    return 200, {'object': {'sha': SHA_C}}
                return 200, {'status': 'unexpected'}

            summary4 = pathlib.Path(tmp) / 'summary4.md'
            err4 = io.StringIO()
            with patch.dict(os.environ, {'GITHUB_REF': 'refs/heads/main'}), \
                 patch.object(build_release, '_gh_paginated_list', side_effect=fake_paginated), \
                 patch.object(build_release, '_gh_api_request', side_effect=fake_api_bad_compare_200), \
                 redirect_stderr(err4):
                rc4 = build_release.main([
                    'select-commit', '--repo', 'j3w1/os', '--git-dir', str(repo),
                    '--require-main-ref', '--target-sha', second, '--allow-noop',
                    '--wait-seconds', '0', '--summary-out', str(summary4),
                ])
            self.assertEqual(rc4, 1)
            self.assertIn('unreadable compare status', summary4.read_text(encoding='utf-8'))
            self.assertEqual([c for c in api_calls4 if c[1] == 'POST'], [])

    def test_cut_preview_labels_real_branch_for_non_main_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / 'repo'
            repo.mkdir()
            _git(repo, 'init', '-b', 'om/feature-branch')
            (repo / 'a.txt').write_text('1\n', encoding='utf-8')
            _git(repo, 'add', 'a.txt')
            _git(repo, 'commit', '-m', 'worktree change')

            summary_branch = pathlib.Path(tmp) / 'branch.md'
            buf = io.StringIO()
            clean_env = dict(os.environ)
            clean_env.pop('GITHUB_REF', None)
            with patch.dict(os.environ, clean_env, clear=True), \
                 patch.object(build_release, '_gh_paginated_list', return_value=[]), \
                 redirect_stdout(buf):
                rc = build_release.main([
                    'cut-preview', '--repo', 'j3w1/os', '--git-dir', str(repo), '--summary-out', str(summary_branch),
                ])
            self.assertEqual(rc, 0)
            out = summary_branch.read_text(encoding='utf-8')
            self.assertIn('Current checkout (`om/feature-branch`, not `main`):', out)
            self.assertNotIn('Current `main`:', out)

            # Detached HEAD in GitHub Actions with GITHUB_REF=refs/heads/main still labels main.
            _git(repo, 'checkout', '--detach', 'HEAD')
            summary_gha = pathlib.Path(tmp) / 'gha.md'
            buf2 = io.StringIO()
            with patch.dict(os.environ, {'GITHUB_REF': 'refs/heads/main'}), \
                 patch.object(build_release, '_gh_paginated_list', return_value=[]), \
                 redirect_stdout(buf2):
                rc2 = build_release.main([
                    'cut-preview', '--repo', 'j3w1/os', '--git-dir', str(repo), '--summary-out', str(summary_gha),
                ])
            self.assertEqual(rc2, 0)
            self.assertIn('Current `main`:', summary_gha.read_text(encoding='utf-8'))

    def test_preview_and_notes_share_latest_complete_prerelease_while_upgrade_trial_keeps_shipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / 'repo'
            repo.mkdir()
            _git(repo, 'init', '-b', 'main')
            (repo / 'kit/lib').mkdir(parents=True)
            (repo / 'kit/lib/om_release.py').write_text("INSTALL_LAYOUT = 'om'\n", encoding='utf-8')
            (repo / 'a.txt').write_text('0\n', encoding='utf-8')
            _git(repo, 'add', 'a.txt', 'kit/lib/om_release.py')
            _git(repo, 'commit', '-m', 'Shipped base')
            c0 = _git(repo, 'rev-parse', 'HEAD')
            _git(repo, 'tag', 'v0.6.633')
            (repo / 'a.txt').write_text('1\n', encoding='utf-8')
            _git(repo, 'add', 'a.txt')
            _git(repo, 'commit', '-m', 'Earlier evening pre-release')
            c1 = _git(repo, 'rev-parse', 'HEAD')
            _git(repo, 'tag', 'v0.6.634')
            (repo / 'a.txt').write_text('2\n', encoding='utf-8')
            _git(repo, 'add', 'a.txt')
            _git(repo, 'commit', '-m', 'Tonight change')
            c2 = _git(repo, 'rev-parse', 'HEAD')

            releases = [
                {'tag_name': 'v0.6.633', 'draft': False, 'prerelease': False,
                 'assets': [{'name': 'os-0.6.633.tar.gz'}]},
                {'tag_name': 'v0.6.634', 'draft': False, 'prerelease': True,
                 'assets': [{'name': 'os-0.6.634.tar.gz'}]},
                {'tag_name': 'v0.6.635', 'draft': True, 'prerelease': True, 'assets': []},
            ]
            selected = build_release.select_green_commit(
                main_commits=[c2, c1, c0],
                runs=[{'id': 920, 'head_sha': c2, 'head_branch': 'main', 'event': 'push',
                       'status': 'completed', 'conclusion': 'success', 'html_url': 'https://example/runs/920'}],
                jobs_for_run=lambda _id: _full_jobs(),
                existing_tags={'v0.6.633': c0, 'v0.6.634': c1},
                existing_releases=releases,
                is_ancestor=lambda o, n: (o, n) in {(c0, c1), (c0, c2), (c1, c2)},
                tree_for_commit=lambda _sha: TREE_B,
            )
            self.assertEqual(selected['prev_tag'], 'v0.6.633')
            self.assertEqual(selected['prev_sha'], c0)
            self.assertEqual(selected['notes_prev_tag'], 'v0.6.634')
            self.assertEqual(selected['notes_prev_sha'], c1)

            def fake_preview_list(path, **kwargs):
                if '/releases?' in path:
                    return releases
                return []

            summary = pathlib.Path(tmp) / 'preview.md'
            buf = io.StringIO()
            with patch.object(build_release, '_gh_paginated_list', side_effect=fake_preview_list), \
                 redirect_stdout(buf):
                rc = build_release.main([
                    'cut-preview', '--repo', 'j3w1/os', '--git-dir', str(repo), '--summary-out', str(summary),
                ])
            self.assertEqual(rc, 0)
            out = summary.read_text(encoding='utf-8')
            self.assertIn('**Previous release:** v0.6.634', out)
            self.assertIn('Tonight change', out)
            self.assertNotIn('Earlier evening pre-release', out)

            wf = yaml.safe_load((ROOT / '.github/workflows/cut-release.yml').read_text(encoding='utf-8'))
            resolve_out = wf['jobs']['resolve']['outputs']
            self.assertEqual(resolve_out['notes_prev_tag'], '${{ steps.select.outputs.notes_prev_tag }}')
            self.assertEqual(resolve_out['notes_prev_sha'], '${{ steps.select.outputs.notes_prev_sha }}')
            notes_step = next(s for s in wf['jobs']['build']['steps'] if s.get('id') == 'notes')
            self.assertEqual(notes_step['env']['PREV_TAG'], '${{ needs.resolve.outputs.notes_prev_tag }}')
            self.assertEqual(notes_step['env']['PREV_SHA'], '${{ needs.resolve.outputs.notes_prev_sha }}')
            trial_update = wf['jobs']['trial_update']
            self.assertIn('needs.resolve.outputs.prev_tag', trial_update['if'])

            # PR #222 unclosed-block guard works together with the shared notes_prev_tag/notes_prev_sha range.
            notes_out = pathlib.Path(tmp) / 'notes.md'
            bad_prs = [{
                'number': 231,
                'title': 'Fix release note ```unclosed',
                'body': '## Release note\nOpen comment <!-- never closed\n',
                'labels': [{'name': 'bug'}],
                'user': {'login': 'j3w1'},
                'merged_at': '2026-12-28T00:00:00Z',
            }]
            err_notes = io.StringIO()
            with patch.object(build_release, '_gh_api_json', return_value=bad_prs), \
                 patch.object(build_release, 'site_pages_reminder', return_value='site: nothing to check'), \
                 redirect_stderr(err_notes):
                rc_notes = build_release.main([
                    'render-notes', '--repo', 'j3w1/os', '--tag', selected['tag'],
                    '--prev-tag', selected['notes_prev_tag'], '--prev-sha', selected['notes_prev_sha'],
                    '--commit', c2, '--git-dir', str(repo), '--out', str(notes_out),
                ])
            self.assertEqual(rc_notes, 0)
            rendered = notes_out.read_text(encoding='utf-8')
            self.assertIn('v0.6.634', rendered)
            self.assertIn('(text left out)', rendered)
            self.assertIn('## Pull requests', rendered)
            self.assertIn('#231', err_notes.getvalue())

    def test_cut_preview_api_failure_does_not_fall_back_to_unverified_local_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / 'repo'
            repo.mkdir()
            _git(repo, 'init', '-b', 'main')
            (repo / 'a.txt').write_text('1\n', encoding='utf-8')
            _git(repo, 'add', 'a.txt')
            _git(repo, 'commit', '-m', 'unreleased commit with reserved tag')
            _git(repo, 'tag', 'v0.6.633')
            summary = pathlib.Path(tmp) / 'preview.md'
            buf = io.StringIO()
            with patch.object(build_release, '_gh_paginated_list', side_effect=build_release.ReleaseError('api down')), \
                 redirect_stdout(buf):
                rc = build_release.main([
                    'cut-preview', '--repo', 'j3w1/os', '--git-dir', str(repo), '--summary-out', str(summary),
                ])
            self.assertEqual(rc, 0)
            out = summary.read_text(encoding='utf-8')
            self.assertIn('**Previous release:** unavailable', out)
            self.assertIn('- Commit list unavailable without the GitHub release baseline.', out)
            self.assertNotIn('v0.6.633', out)
            self.assertNotIn('Nothing new merged since the last release.', out)


class LayoutTransitionTrialTests(unittest.TestCase):
    def _write_archive(self, path: pathlib.Path, version: str, files: dict[str, bytes], *,
                       symlinks: dict[str, str] | None = None, with_settings: bool = True) -> None:
        with tarfile.open(path, 'w:gz') as tar:
            if with_settings:
                raw = (ROOT / 'settings.example.toml').read_bytes()
                info = tarfile.TarInfo(f'os-{version}/settings.example.toml')
                info.size = len(raw)
                tar.addfile(info, io.BytesIO(raw))
            for rel, content in files.items():
                info = tarfile.TarInfo(f'os-{version}/{rel}')
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
            for rel, target in (symlinks or {}).items():
                info = tarfile.TarInfo(f'os-{version}/{rel}')
                info.type = tarfile.SYMTYPE
                info.linkname = target
                tar.addfile(info)

    def test_one_way_layout_detection_accepts_only_legacy_to_om_and_om_to_om(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            unmarked = root / 'os-0.6.631.tar.gz'
            legacy_marked = root / 'os-0.6.634.tar.gz'
            om_with_shim = root / 'os-0.6.635.tar.gz'
            om_only = root / 'os-0.6.636.tar.gz'
            bad_om_unmarked = root / 'os-0.6.637.tar.gz'
            bad_om_unknown = root / 'os-0.6.638.tar.gz'
            bad_shim_conflict = root / 'os-0.6.639.tar.gz'
            bad_legacy_unknown = root / 'os-0.6.640.tar.gz'
            bad_empty = root / 'os-0.6.641.tar.gz'
            bad_symlink = root / 'os-0.6.642.tar.gz'
            bad_corrupt = root / 'os-0.6.643.tar.gz'

            self._write_archive(unmarked, '0.6.631', {'kit/lib/ce_release.py': b'# no marker\n'})
            self._write_archive(legacy_marked, '0.6.634', {'kit/lib/ce_release.py': b"INSTALL_LAYOUT = 'ce-dev'\n"})
            self._write_archive(om_with_shim, '0.6.635', {
                'kit/lib/om_release.py': b"INSTALL_LAYOUT = 'om'\n",
                'kit/lib/ce_release.py': b"INSTALL_LAYOUT = 'om'\n",
            })
            self._write_archive(om_only, '0.6.636', {'kit/lib/om_release.py': b"INSTALL_LAYOUT = 'om'\n"})
            self._write_archive(bad_om_unmarked, '0.6.637', {'kit/lib/om_release.py': b'# missing marker\n'})
            self._write_archive(bad_om_unknown, '0.6.638', {'kit/lib/om_release.py': b"INSTALL_LAYOUT = 'other'\n"})
            self._write_archive(bad_shim_conflict, '0.6.639', {
                'kit/lib/om_release.py': b"INSTALL_LAYOUT = 'om'\n",
                'kit/lib/ce_release.py': b"INSTALL_LAYOUT = 'ce-dev'\n",
            })
            self._write_archive(bad_legacy_unknown, '0.6.640', {'kit/lib/ce_release.py': b"INSTALL_LAYOUT = 'mystery'\n"})
            self._write_archive(bad_empty, '0.6.641', {})
            self._write_archive(bad_symlink, '0.6.642', {}, symlinks={'kit/lib/om_release.py': 'other.py'})
            bad_corrupt.write_bytes(b'not a valid gzip archive')

            # Allowed one-way transitions: legacy (unmarked or ce-dev) -> om.
            self.assertTrue(build_release._is_layout_transition(unmarked, om_with_shim))
            self.assertTrue(build_release._is_layout_transition(legacy_marked, om_with_shim))
            self.assertTrue(build_release._is_layout_transition(legacy_marked, om_only))

            # After the first om release, om -> om runs the normal upgrade path (not transition).
            self.assertFalse(build_release._is_layout_transition(om_with_shim, om_only))
            self.assertFalse(build_release._is_layout_transition(om_only, om_with_shim))

            # Every other combination fails closed.
            refused = [
                (om_with_shim, legacy_marked),
                (om_with_shim, unmarked),
                (legacy_marked, legacy_marked),
                (unmarked, legacy_marked),
                (legacy_marked, bad_om_unmarked),
                (legacy_marked, bad_om_unknown),
                (legacy_marked, bad_shim_conflict),
                (bad_legacy_unknown, om_with_shim),
                (bad_empty, om_with_shim),
                (legacy_marked, bad_empty),
                (legacy_marked, bad_symlink),
                (bad_corrupt, om_with_shim),
                (legacy_marked, bad_corrupt),
            ]
            for prev_arc, new_arc in refused:
                with self.subTest(prev=prev_arc.name, new=new_arc.name):
                    with self.assertRaises(build_release.ReleaseError):
                        build_release._is_layout_transition(prev_arc, new_arc)

    def _transition_snapshot(self, **overrides) -> dict:
        base = {
            'version': '0.6.634',
            'lib_digest': '1' * 64,
            'etc_digest': '2' * 64,
            'settings_sha256': '3' * 64,
            'om_paths_absent': True,
            'unit_files': ['orca-serve.service enabled'],
            'units': ['orca-serve.service loaded inactive dead'],
            'release_src_present': False,
            'release_src_digest': None,
            'release_src_entries': [],
        }
        base.update(overrides)
        return base

    def test_run_trial_layout_transition_proves_refusal_digests_services_and_writes_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            prev_arc = root / 'os-0.6.634.tar.gz'
            new_arc = root / 'os-0.6.635.tar.gz'
            gh_out = root / 'github-output'
            summary = root / 'step-summary.md'
            self._write_archive(prev_arc, '0.6.634', {'kit/lib/ce_release.py': b"INSTALL_LAYOUT = 'ce-dev'\n"})
            self._write_archive(new_arc, '0.6.635', {
                'kit/lib/om_release.py': b"INSTALL_LAYOUT = 'om'\n",
                'kit/lib/ce_release.py': b"INSTALL_LAYOUT = 'om'\n",
            })

            calls: list[list[str]] = []
            snap_payload = json.dumps(self._transition_snapshot())

            def fake_run(argv, **kwargs):
                calls.append(list(argv))
                if argv[:2] == ['docker', 'exec']:
                    inner = argv[3:]
                    if inner == ['cat', '/proc/1/comm']:
                        return subprocess.CompletedProcess(argv, 0, 'systemd\n', '')
                    if inner == ['systemctl', 'is-system-running']:
                        return subprocess.CompletedProcess(argv, 0, 'running\n', '')
                    if inner == ['cat', '/usr/local/lib/ce-dev/VERSION']:
                        return subprocess.CompletedProcess(argv, 0, '0.6.634\n', '')
                    if inner == ['/usr/local/bin/omctl', 'host', 'update', 'integrity']:
                        return subprocess.CompletedProcess(argv, 0, 'PASS installed source checked.\n', '')
                    if inner[:3] == ['/usr/bin/python3', '-IB', '-c']:
                        if inner[3] == build_release._TRANSITION_SNAPSHOT_SCRIPT:
                            return subprocess.CompletedProcess(argv, 0, snap_payload, '')
                        if inner[3] == build_release._TRANSITION_REFUSAL_SCRIPT:
                            return subprocess.CompletedProcess(
                                argv, 2, '', build_release.TRANSITION_REFUSAL_SENTENCE + '\n',
                            )
                return subprocess.CompletedProcess(argv, 0, '', '')

            stdout = io.StringIO()
            with patch.object(build_release.shutil, 'which', return_value='/usr/bin/docker'), \
                 patch.object(build_release, '_run', side_effect=fake_run), \
                 redirect_stdout(stdout):
                rc = build_release.main([
                    'run-trial',
                    '--archive', str(new_arc),
                    '--version', '0.6.635',
                    '--commit', SHA_B,
                    '--prev-archive', str(prev_arc),
                    '--prev-version', '0.6.634',
                    '--github-output', str(gh_out),
                    '--summary-out', str(summary),
                ])

            self.assertEqual(rc, 0)
            result = json.loads(stdout.getvalue())
            self.assertIs(result['layout_transition'], True)
            self.assertEqual(result['mode'], 'layout-transition-refusal:0.6.634->0.6.635')
            self.assertEqual(result['refusal']['exit_code'], 2)
            self.assertEqual(result['refusal']['sentence'], build_release.TRANSITION_REFUSAL_SENTENCE)
            self.assertIs(result['before_after_identical'], True)
            self.assertIs(result['services_unchanged'], True)
            self.assertEqual(result['digests']['lib_digest'], '1' * 64)
            self.assertEqual(result['digests']['etc_digest'], '2' * 64)
            self.assertEqual(result['digests']['settings_sha256'], '3' * 64)
            self.assertIn('REHEARSAL.md', ' '.join(result['does_not_prove']))

            # Seeded settings into /etc/ce-dev, never /etc/om; new installer never ran; integrity ran twice.
            self.assertTrue(any(c[:2] == ['docker', 'cp'] and c[3].endswith(':/etc/ce-dev/settings.toml') for c in calls))
            self.assertFalse(any(c[:2] == ['docker', 'cp'] and '/etc/om/' in c[3] for c in calls))
            self.assertFalse(any('/opt/release-trial/new/' in ' '.join(c) and 'install.sh' in ' '.join(c) for c in calls))
            integrity_calls = [
                c for c in calls
                if c[:2] == ['docker', 'exec'] and c[3:] == ['/usr/local/bin/omctl', 'host', 'update', 'integrity']
            ]
            self.assertEqual(len(integrity_calls), 2)
            self.assertEqual(calls[-1][:3], ['docker', 'rm', '-f'])

            self.assertEqual(gh_out.read_text(encoding='utf-8').strip(), 'layout_transition=true')
            summary_text = summary.read_text(encoding='utf-8')
            self.assertIn(build_release.LAYOUT_TRANSITION_NOTICE, summary_text)
            self.assertIn('REHEARSAL.md', summary_text)

    def test_run_trial_layout_transition_fails_closed_on_accept_wrong_sentence_or_state_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            prev_arc = root / 'os-0.6.634.tar.gz'
            new_arc = root / 'os-0.6.635.tar.gz'
            self._write_archive(prev_arc, '0.6.634', {'kit/lib/ce_release.py': b'# unmarked\n'})
            self._write_archive(new_arc, '0.6.635', {
                'kit/lib/om_release.py': b"INSTALL_LAYOUT = 'om'\n",
                'kit/lib/ce_release.py': b"INSTALL_LAYOUT = 'om'\n",
            })

            def attempt(*, refusal_rc=2, refusal_err=build_release.TRANSITION_REFUSAL_SENTENCE + '\n',
                        after_overrides=None, integrity_after='PASS\n'):
                calls: list[list[str]] = []
                snaps = [
                    json.dumps(self._transition_snapshot()),
                    json.dumps(self._transition_snapshot(**(after_overrides or {}))),
                ]
                integrities = ['PASS\n', integrity_after]

                def fake_run(argv, **kwargs):
                    calls.append(list(argv))
                    if argv[:2] == ['docker', 'exec']:
                        inner = argv[3:]
                        if inner == ['cat', '/proc/1/comm']:
                            return subprocess.CompletedProcess(argv, 0, 'systemd\n', '')
                        if inner == ['systemctl', 'is-system-running']:
                            return subprocess.CompletedProcess(argv, 0, 'running\n', '')
                        if inner == ['cat', '/usr/local/lib/ce-dev/VERSION']:
                            return subprocess.CompletedProcess(argv, 0, '0.6.634\n', '')
                        if inner == ['/usr/local/bin/omctl', 'host', 'update', 'integrity']:
                            return subprocess.CompletedProcess(argv, 0, integrities.pop(0), '')
                        if inner[:3] == ['/usr/bin/python3', '-IB', '-c']:
                            if inner[3] == build_release._TRANSITION_SNAPSHOT_SCRIPT:
                                return subprocess.CompletedProcess(argv, 0, snaps.pop(0), '')
                            if inner[3] == build_release._TRANSITION_REFUSAL_SCRIPT:
                                return subprocess.CompletedProcess(argv, refusal_rc, '', refusal_err)
                    return subprocess.CompletedProcess(argv, 0, '', '')

                with patch.object(build_release.shutil, 'which', return_value='/usr/bin/docker'), \
                     patch.object(build_release, '_run', side_effect=fake_run):
                    try:
                        build_release.run_trial(
                            new_arc, version='0.6.635', commit=SHA_B,
                            prev_archive=prev_arc, prev_version='0.6.634',
                        )
                    finally:
                        self.assertEqual(calls[-1][:3], ['docker', 'rm', '-f'])

            with self.assertRaisesRegex(build_release.ReleaseError, 'refusal FAILED'):
                attempt(refusal_rc=0, refusal_err='UNEXPECTED_ACCEPT\n')
            with self.assertRaisesRegex(build_release.ReleaseError, 'exact expected sentence'):
                attempt(refusal_rc=2, refusal_err='some other error\n')
            with self.assertRaisesRegex(build_release.ReleaseError, 'Post-refusal'):
                attempt(integrity_after='FAIL drift\n')
            for field, bad_overrides in (
                ('lib_digest', {'lib_digest': '9' * 64}),
                ('etc_digest', {'etc_digest': '8' * 64}),
                ('settings_sha256', {'settings_sha256': '7' * 64}),
                ('units', {'units': ['orca-serve.service loaded active running']}),
                ('unit_files', {'unit_files': ['orca-serve.service disabled']}),
                ('release_src_entries', {'release_src_present': True, 'release_src_digest': '4' * 64,
                                         'release_src_entries': ['leaked-copy']}),
                ('release_src_present', {'release_src_present': True, 'release_src_digest': '5' * 64}),
            ):
                with self.subTest(changed=field):
                    with self.assertRaisesRegex(build_release.ReleaseError, field):
                        attempt(after_overrides=bad_overrides)
            with self.assertRaisesRegex(build_release.ReleaseError, '/usr/local/lib/om'):
                attempt(after_overrides={'om_paths_absent': False})

    def test_render_notes_uses_trial_baseline_for_layout_notice_and_refuses_missing_markers(self):
        # R9 mixed case: shipped v0.6.634 (ce-dev), open pre-release v0.6.635 (om), next Cut v0.6.636 (om).
        # Change list stays v0.6.635..v0.6.636 while layout notice is decided against trial baseline v0.6.634..v0.6.636.
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / 'repo'
            repo.mkdir()
            _git(repo, 'init', '-b', 'main')
            (repo / 'kit/lib').mkdir(parents=True)
            (repo / 'kit/lib/ce_release.py').write_text("INSTALL_LAYOUT = 'ce-dev'\n", encoding='utf-8')
            _git(repo, 'add', '.')
            _git(repo, 'commit', '-m', 'Shipped legacy')
            c0 = _git(repo, 'rev-parse', 'HEAD')
            _git(repo, 'tag', 'v0.6.634')

            (repo / 'kit/lib/om_release.py').write_text("INSTALL_LAYOUT = 'om'\n", encoding='utf-8')
            (repo / 'kit/lib/ce_release.py').write_text("INSTALL_LAYOUT = 'om'\n", encoding='utf-8')
            _git(repo, 'add', '.')
            _git(repo, 'commit', '-m', 'Open om pre-release')
            c1 = _git(repo, 'rev-parse', 'HEAD')
            _git(repo, 'tag', 'v0.6.635')

            (repo / 'README.md').write_text('next fix\n', encoding='utf-8')
            _git(repo, 'add', '.')
            _git(repo, 'commit', '-m', 'Next om Cut')
            c2 = _git(repo, 'rev-parse', 'HEAD')

            notes_out = pathlib.Path(tmp) / 'mixed-notes.md'
            seen_commits: list[str] = []

            def fake_pulls(endpoint):
                seen_commits.append(endpoint)
                return [{
                    'number': 999,
                    'title': 'Follow-up fix on om',
                    'body': '## Release note\nFollow-up fix.\n',
                    'labels': [{'name': 'bug'}],
                    'user': {'login': 'j3w1'},
                    'merged_at': '2026-12-28T00:00:00Z',
                }]

            with patch.object(build_release, '_gh_api_json', side_effect=fake_pulls), \
                 patch.object(build_release, 'site_pages_reminder', return_value='site: nothing to check'):
                rc = build_release.main([
                    'render-notes', '--repo', 'j3w1/os', '--tag', 'v0.6.636',
                    '--prev-tag', 'v0.6.635', '--prev-sha', c1,
                    '--trial-prev-tag', 'v0.6.634', '--trial-prev-sha', c0,
                    '--commit', c2, '--git-dir', str(repo), '--out', str(notes_out),
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(seen_commits, [f'repos/j3w1/os/commits/{c2}/pulls'])
            notes_text = notes_out.read_text(encoding='utf-8')
            self.assertIn(build_release.LAYOUT_TRANSITION_NOTICE, notes_text)
            self.assertIn('v0.6.635', notes_text)
            self.assertIn('#999', notes_text)

            # publish-prerelease accepts the rendered notes with --layout-transition true.
            tarball = pathlib.Path(tmp) / 'os-0.6.636.tar.gz'
            tarball.write_bytes(b'arc')
            notes_sha = hashlib.sha256(notes_out.read_bytes()).hexdigest()
            with patch.dict(os.environ, {'GITHUB_REF': 'refs/heads/main'}), \
                 patch.object(build_release, 'publish_prerelease', return_value={'ok': True}) as pub:
                rc_pub = build_release.main([
                    'publish-prerelease', '--repo', 'j3w1/os', '--tag', 'v0.6.636', '--version', '0.6.636',
                    '--sha', c2, '--archive', str(tarball),
                    '--expected-sha256', hashlib.sha256(b'arc').hexdigest(),
                    '--notes-file', str(notes_out), '--expected-notes-sha256', notes_sha,
                    '--layout-transition', 'true', '--require-main-ref',
                ])
            self.assertEqual(rc_pub, 0)
            pub.assert_called_once()

            # cut-release.yml wires trial prev_tag/prev_sha separately from notes_prev_tag/notes_prev_sha.
            wf = yaml.safe_load((ROOT / '.github/workflows/cut-release.yml').read_text(encoding='utf-8'))
            notes_step = next(s for s in wf['jobs']['build']['steps'] if s.get('id') == 'notes')
            self.assertEqual(notes_step['env']['PREV_TAG'], '${{ needs.resolve.outputs.notes_prev_tag }}')
            self.assertEqual(notes_step['env']['PREV_SHA'], '${{ needs.resolve.outputs.notes_prev_sha }}')
            self.assertEqual(notes_step['env']['TRIAL_PREV_TAG'], '${{ needs.resolve.outputs.prev_tag }}')
            self.assertEqual(notes_step['env']['TRIAL_PREV_SHA'], '${{ needs.resolve.outputs.prev_sha }}')
            self.assertIn('--trial-prev-tag "$TRIAL_PREV_TAG"', notes_step['run'])
            self.assertIn('--trial-prev-sha "$TRIAL_PREV_SHA"', notes_step['run'])

            # A2: no silent ordinary notes when both sides lack release marker files.
            empty_repo = pathlib.Path(tmp) / 'empty-repo'
            empty_repo.mkdir()
            _git(empty_repo, 'init', '-b', 'main')
            (empty_repo / 'a.txt').write_text('1\n', encoding='utf-8')
            _git(empty_repo, 'add', 'a.txt')
            _git(empty_repo, 'commit', '-m', 'no markers 1')
            m0 = _git(empty_repo, 'rev-parse', 'HEAD')
            (empty_repo / 'a.txt').write_text('2\n', encoding='utf-8')
            _git(empty_repo, 'add', 'a.txt')
            _git(empty_repo, 'commit', '-m', 'no markers 2')
            m1 = _git(empty_repo, 'rev-parse', 'HEAD')
            empty_out = pathlib.Path(tmp) / 'empty-notes.md'
            err = io.StringIO()
            with patch.object(build_release, '_gh_api_json', return_value=[]), redirect_stderr(err):
                rc_empty = build_release.main([
                    'render-notes', '--repo', 'j3w1/os', '--tag', 'v0.6.636',
                    '--prev-tag', 'v0.6.635', '--prev-sha', m0,
                    '--commit', m1, '--git-dir', str(empty_repo), '--out', str(empty_out),
                ])
            self.assertEqual(rc_empty, 1)
            self.assertFalse(empty_out.exists())

    def test_transition_snapshot_script_fails_on_read_errors_tracks_release_src_and_download_mount(self):
        # R10: exercise the real _TRANSITION_SNAPSHOT_SCRIPT with read failures, nested drift, and Downloads mount.
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / 'fs'
            (root / 'usr/local/lib/ce-dev').mkdir(parents=True)
            (root / 'usr/local/lib/ce-dev/VERSION').write_text('0.6.634\n', encoding='utf-8')
            (root / 'usr/local/lib/ce-dev/file.txt').write_text('ok\n', encoding='utf-8')
            (root / 'etc/ce-dev').mkdir(parents=True)
            (root / 'etc/ce-dev/settings.toml').write_text('owner_name = "demo"\n', encoding='utf-8')
            fake_bin = pathlib.Path(tmp) / 'bin'
            fake_bin.mkdir()
            sc = fake_bin / 'systemctl'
            sc.write_text(
                f'#!{sys.executable}\n'
                'import os, sys\n'
                'fail_cmd = os.environ.get("FAKE_SYSTEMCTL_FAIL", "")\n'
                'if fail_cmd and len(sys.argv) > 1 and sys.argv[1] == fail_cmd:\n'
                '    sys.stderr.write("systemctl failed\\n")\n'
                '    sys.exit(1)\n'
                'if len(sys.argv) > 1 and sys.argv[1] == "list-unit-files":\n'
                '    print("ce-dev.service enabled enabled")\n'
                '    print("home-demo-Downloads-ce\\\\x2dbrowser.mount enabled enabled")\n'
                '    print("sshd.service enabled enabled")\n'
                'elif len(sys.argv) > 1 and sys.argv[1] == "list-units":\n'
                '    print("ce-dev.service loaded active running")\n'
                '    print("home-demo-Downloads-ce\\\\x2dbrowser.mount loaded active mounted")\n'
                '    print("sshd.service loaded active running")\n',
                encoding='utf-8',
            )
            sc.chmod(0o755)

            def run_snap(fail_cmd=''):
                env = {'PATH': f'{fake_bin}:/usr/bin:/bin'}
                if fail_cmd:
                    env['FAKE_SYSTEMCTL_FAIL'] = fail_cmd
                return subprocess.run(
                    [sys.executable, '-IB', '-c', build_release._TRANSITION_SNAPSHOT_SCRIPT, '1', str(root)],
                    capture_output=True, text=True, check=False, env=env,
                )

            # 1) Baseline with release-src absent; Downloads mount included, unrelated sshd excluded.
            p0 = run_snap()
            self.assertEqual(p0.returncode, 0, p0.stderr)
            s0 = build_release._parse_transition_snapshot(
                p0.stdout, label='before', expected_version='0.6.634', expect_settings=True,
            )
            self.assertIs(s0['release_src_present'], False)
            self.assertIsNone(s0['release_src_digest'])
            self.assertEqual(s0['release_src_entries'], [])
            self.assertIn('home-demo-Downloads-ce\\x2dbrowser.mount enabled enabled', s0['unit_files'])
            self.assertIn('home-demo-Downloads-ce\\x2dbrowser.mount loaded active mounted', s0['units'])
            self.assertFalse(any('sshd.service' in line for line in s0['unit_files'] + s0['units']))

            # 2) Absent vs newly created empty release-src must differ.
            rel_src = root / 'var/lib/ce-dev/release-src'
            rel_src.mkdir(parents=True)
            p1 = run_snap()
            self.assertEqual(p1.returncode, 0, p1.stderr)
            s1 = build_release._parse_transition_snapshot(
                p1.stdout, label='after-empty', expected_version='0.6.634', expect_settings=True,
            )
            self.assertIs(s1['release_src_present'], True)
            self.assertTrue(build_release.SHA256_HEX_RE.fullmatch(s1['release_src_digest']))
            self.assertNotEqual(s1, s0)

            # 3) Nested byte modification under an existing release-src entry must change release_src_digest.
            nested = rel_src / 'sub/payload.txt'
            nested.parent.mkdir()
            nested.write_bytes(b'v1')
            s2 = build_release._parse_transition_snapshot(
                run_snap().stdout, label='before-nested', expected_version='0.6.634', expect_settings=True,
            )
            nested.write_bytes(b'v2')
            s3 = build_release._parse_transition_snapshot(
                run_snap().stdout, label='after-nested', expected_version='0.6.634', expect_settings=True,
            )
            self.assertEqual(s2['release_src_entries'], ['sub'])
            self.assertEqual(s3['release_src_entries'], ['sub'])
            self.assertNotEqual(s2['release_src_digest'], s3['release_src_digest'])

            # 4) Failed systemctl reads must fail closed (never produce comparable empty lists).
            self.assertNotEqual(run_snap('list-unit-files').returncode, 0)
            self.assertNotEqual(run_snap('list-units').returncode, 0)

            # 5) Unreadable subdirectory (walk error) must fail closed.
            locked = root / 'etc/ce-dev/locked'
            locked.mkdir()
            locked.chmod(0o000)
            try:
                if os.geteuid() != 0:
                    self.assertNotEqual(run_snap().returncode, 0)
            finally:
                locked.chmod(0o700)

    def test_publish_gate_requires_recovery_install_on_layout_transition(self):
        # Transition Cut with both update (refusal) and recovery install passing -> allowed.
        ok = build_release.check_publish_gate(
            resolve_result='success',
            build_result='success',
            update_result='success',
            recovery_result='success',
            prev_tag='v0.6.634',
            installer_files_changed='true',
            recovery_install_required='true',
            layout_transition='true',
        )
        self.assertTrue(ok['ok'])
        self.assertTrue(ok['layout_transition'])

        # First release with skipped update and blank layout_transition output -> allowed.
        first = build_release.check_publish_gate(
            resolve_result='success',
            build_result='success',
            update_result='skipped',
            recovery_result='success',
            prev_tag='',
            installer_files_changed='true',
            recovery_install_required='true',
            layout_transition='',
        )
        self.assertTrue(first['ok'])
        self.assertFalse(first['layout_transition'])

        # Transition Cut where recovery install was skipped, failed, or cancelled -> publishes nothing.
        refused = [
            dict(resolve_result='success', build_result='success', update_result='success',
                 recovery_result='skipped', prev_tag='v0.6.634',
                 installer_files_changed='false', recovery_install_required='false',
                 layout_transition='true'),
            dict(resolve_result='success', build_result='success', update_result='success',
                 recovery_result='failure', prev_tag='v0.6.634',
                 installer_files_changed='true', recovery_install_required='true',
                 layout_transition='true'),
            dict(resolve_result='success', build_result='success', update_result='success',
                 recovery_result='cancelled', prev_tag='v0.6.634',
                 installer_files_changed='true', recovery_install_required='true',
                 layout_transition='true'),
            # Non-first release with missing or unreadable layout_transition output -> fail closed.
            dict(resolve_result='success', build_result='success', update_result='success',
                 recovery_result='success', prev_tag='v0.6.634',
                 installer_files_changed='true', recovery_install_required='true',
                 layout_transition=''),
            dict(resolve_result='success', build_result='success', update_result='success',
                 recovery_result='success', prev_tag='v0.6.634',
                 installer_files_changed='true', recovery_install_required='true',
                 layout_transition='maybe'),
            # First release cannot be a layout transition.
            dict(resolve_result='success', build_result='success', update_result='skipped',
                 recovery_result='success', prev_tag='',
                 installer_files_changed='true', recovery_install_required='true',
                 layout_transition='true'),
        ]
        for idx, kwargs in enumerate(refused):
            with self.subTest(case=idx, **kwargs):
                with self.assertRaises(build_release.ReleaseError):
                    build_release.check_publish_gate(**kwargs)

    def test_release_pages_git_detection_and_cut_workflow_policy_for_layout_transition(self):
        # 1. Ship release notes include plain-words notice only when layout_transition=True.
        prs = [{'number': 137, 'title': 'Give OS its own inner names', 'author': 'alex'}]
        trans_notes = build_release.render_notes(
            repo='j3w1/os', tag='v0.6.635', prev_tag='v0.6.634', commit=SHA_B, prs=prs,
            layout_transition=True,
        )
        normal_notes = build_release.render_notes(
            repo='j3w1/os', tag='v0.6.636', prev_tag='v0.6.635', commit=SHA_C, prs=prs,
            layout_transition=False,
        )
        self.assertIn(build_release.LAYOUT_TRANSITION_NOTICE, trans_notes)
        self.assertIn('REHEARSAL.md', trans_notes)
        self.assertNotIn(build_release.LAYOUT_TRANSITION_NOTICE, normal_notes)

        # 2. Git-based layout transition detection used by Ship render-notes.
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / 'repo'
            repo.mkdir()
            _git(repo, 'init', '-b', 'main')
            (repo / 'kit/lib').mkdir(parents=True)
            (repo / 'kit/lib/ce_release.py').write_text("INSTALL_LAYOUT = 'ce-dev'\n", encoding='utf-8')
            _git(repo, 'add', '.')
            _git(repo, 'commit', '-m', 'ce-dev')
            _git(repo, 'tag', 'v0.6.634')

            (repo / 'kit/lib/om_release.py').write_text("INSTALL_LAYOUT = 'om'\n", encoding='utf-8')
            (repo / 'kit/lib/ce_release.py').write_text("INSTALL_LAYOUT = 'om'\n", encoding='utf-8')
            _git(repo, 'add', '.')
            _git(repo, 'commit', '-m', 'om first')
            _git(repo, 'tag', 'v0.6.635')

            (repo / 'README.md').write_text('next\n', encoding='utf-8')
            _git(repo, 'add', '.')
            _git(repo, 'commit', '-m', 'om second')
            _git(repo, 'tag', 'v0.6.636')

            self.assertTrue(build_release._is_git_layout_transition(repo, 'refs/tags/v0.6.634', 'refs/tags/v0.6.635'))
            self.assertFalse(build_release._is_git_layout_transition(repo, 'refs/tags/v0.6.635', 'refs/tags/v0.6.636'))

        # 3. Cut pre-release notes include notice when layout_transition=True.
        with tempfile.TemporaryDirectory() as tmp:
            tarball = pathlib.Path(tmp) / 'os-0.6.635.tar.gz'
            tarball.write_bytes(b'archive-bytes')
            digest = hashlib.sha256(b'archive-bytes').hexdigest()
            captured_body = {}
            state = {'published': False, 'tag_reads': 0}

            def fake_api(endpoint, *, method='GET', body=None, **kwargs):
                if (method, endpoint) == ('GET', 'repos/j3w1/os/git/ref/tags/v0.6.635'):
                    state['tag_reads'] += 1
                    return (404, {}) if state['tag_reads'] == 1 else (200, {'object': {'type': 'commit', 'sha': SHA_B}})
                if (method, endpoint) == ('GET', 'repos/j3w1/os/releases/tags/v0.6.635'):
                    return 404, {}
                if (method, endpoint) == ('POST', 'repos/j3w1/os/git/refs'):
                    return 201, {'object': {'type': 'commit', 'sha': SHA_B}}
                if (method, endpoint) == ('POST', 'repos/j3w1/os/releases'):
                    captured_body['text'] = body['body']
                    return 201, {'id': 501}
                if method == 'POST' and endpoint.endswith('/releases/501/assets?name=os-0.6.635.tar.gz'):
                    return 201, {'id': 601, 'name': 'os-0.6.635.tar.gz'}
                if (method, endpoint) == ('GET', 'repos/j3w1/os/releases/501'):
                    return 200, {
                        'id': 501, 'draft': not state['published'], 'prerelease': True, 'tag_name': 'v0.6.635',
                        'body': captured_body['text'],
                        'assets': [{'id': 601, 'name': 'os-0.6.635.tar.gz', 'digest': f'sha256:{digest}'}],
                    }
                if (method, endpoint) == ('PATCH', 'repos/j3w1/os/releases/501'):
                    state['published'] = True
                    return 200, {'id': 501}
                raise AssertionError(f'Unexpected API call: {method} {endpoint}')

            build_release.publish_prerelease(
                repo='j3w1/os', tag='v0.6.635', version='0.6.635', sha=SHA_B,
                tarball_path=tarball, expected_sha256=digest, notes='Pre-release notes',
                layout_transition=True, api_request=fake_api,
            )
            self.assertIn(build_release.LAYOUT_TRANSITION_NOTICE, captured_body['text'])
            self.assertIn('Pre-release notes', captured_body['text'])

        # 4. cut-release.yml wires layout_transition output, summary, gate, publish condition, and pre-release notes.
        wf = yaml.safe_load((ROOT / '.github/workflows/cut-release.yml').read_text(encoding='utf-8'))
        jobs = wf['jobs']
        self.assertEqual(
            jobs['trial_update'].get('outputs', {}).get('layout_transition'),
            '${{ steps.trial.outputs.layout_transition }}',
        )
        trial_step = next(s for s in jobs['trial_update']['steps'] if s.get('id') == 'trial')
        self.assertIn('--github-output "$GITHUB_OUTPUT"', trial_step['run'])
        self.assertIn('--summary-out "$GITHUB_STEP_SUMMARY"', trial_step['run'])
        gate_step = next(s for s in jobs['gate']['steps'] if 'check-publish-gate' in s.get('run', ''))
        self.assertEqual(gate_step['env']['LAYOUT_TRANSITION'], '${{ needs.trial_update.outputs.layout_transition }}')
        self.assertIn('--layout-transition "$LAYOUT_TRANSITION"', gate_step['run'])
        self.assertIn("needs.trial_update.outputs.layout_transition == 'false'", jobs['publish']['if'])
        pub_step = next(s for s in jobs['publish']['steps'] if 'publish-prerelease' in s.get('run', ''))
        self.assertEqual(pub_step['env']['LAYOUT_TRANSITION'], '${{ needs.trial_update.outputs.layout_transition }}')
        self.assertIn('--layout-transition "$LAYOUT_TRANSITION"', pub_step['run'])


class ShipUrgentPreservationTests(unittest.TestCase):
    def test_ship_preserves_cut_urgent_header_and_rejects_forged_or_altered_headers(self):
        # Table of (input, expected_cleaned_or_None_for_error) for the single positive plain-text reason rule.
        reason_table = (
            ('', ''),
            ('Fix lock', 'Fix lock'),
            ('  Fix   lock  ', 'Fix lock'),
            ("Fix #341: v0.6.631 (retry + 'ok' / \"yes\" - now!?;.)", "Fix #341: v0.6.631 (retry + 'ok' / \"yes\" - now!?;.)"),
            ('修复锁问题 2026', '修复锁问题 2026'),
            ('   ', None),
            ('... --- !!!', None),
            ('line1\nline2', None),
            ('fix\u2028lock', None),
            ('fix\u2029lock', None),
            ('fix\tlock', None),
            ('fix\x07now', None),
            (' ' * 195 + 'fix lock', None),
            ('x' * 201, None),
            ('```open', None),
            ('fix <!-- open', None),
            ('<!-- restart required -->', None),
            ('<span></span>', None),
            ('[](https://example.com/a(b))', None),
            ('&nbsp;', None),
            ('&#8203;', None),
            ('&#xFE0F;', None),
            ('**&nbsp;**', None),
            ('Fix *bold*', None),
            ('Fix_lock', None),
            ('Fix & run', None),
            ('Fix\\lock', None),
            ('~tilde~', None),
            ('\u3164', None),
            ('\u115f', None),
            ('\u1160', None),
            ('\uffa0', None),
            ('\U00013441', None),
            ('\U00013442', None),
            ('Fix \u3164 lock', None),
        )
        for raw, expected in reason_table:
            with self.subTest(reason=raw):
                if expected is None:
                    with self.assertRaises(build_release.ReleaseError):
                        build_release.clean_urgent_reason(raw)
                else:
                    self.assertEqual(build_release.clean_urgent_reason(raw), expected)

        urgent_notes = build_release.render_notes(
            repo='j3w1/os', tag='v0.6.631', prev_tag='v0.6.630', commit=SHA_B, prs=[], urgent_reason='Fix lock')
        other_urgent = build_release.render_notes(
            repo='j3w1/os', tag='v0.6.631', prev_tag='v0.6.630', commit=SHA_B, prs=[], urgent_reason='Other fix')
        routine_notes = build_release.render_notes(
            repo='j3w1/os', tag='v0.6.631', prev_tag='v0.6.630', commit=SHA_B, prs=[])
        first_urgent = build_release.render_notes(
            repo='j3w1/os', tag='v0.6.630', prev_tag='', commit=SHA_B, prs=[], urgent_reason='First urgent fix')
        first_routine = build_release.render_notes(
            repo='j3w1/os', tag='v0.6.630', prev_tag='', commit=SHA_B, prs=[])
        prev0 = f'Previous release: [v0.6.630](https://github.com/j3w1/os/releases/tag/v0.6.630) · Commit `{SHA_B}`'
        first0 = f'First public release of OS · Commit `{SHA_B}`'

        # Roundtrip render_notes -> extract_urgent_reason (with/without reason, first release, CRLF)
        # plus every a1-a3 example: always '' or strict refusal, never a wrong reason.
        extract_table = (
            (urgent_notes, 'Fix lock', 'Fix lock'),
            (urgent_notes.replace('\n', '\r\n'), 'Fix lock', 'Fix lock'),
            (routine_notes, '', ''),
            (routine_notes.replace('\n', '\r\n'), '', ''),
            (first_urgent, 'First urgent fix', 'First urgent fix'),
            (first_urgent.replace('\n', '\r\n'), 'First urgent fix', 'First urgent fix'),
            (first_routine, '', ''),
            ('', '', ''),
            # Not in fixed slot (wrong line 0, comment in line 0, non-empty line 1, or Urgent: later in body) -> ''.
            (f'Custom intro\n\nUrgent: fake\n\n## Pull requests', '', ''),
            (f'{prev0} <!-- note -->\n\nUrgent: fake\n\n## Pull requests', '', ''),
            (f'{first0} <!-- note -->\n\nUrgent: fake\n\n## Pull requests', '', ''),
            (f'{prev0}\nUrgent: fake\n\n## Pull requests', '', ''),
            (f'{prev0}\n\nNormal headline\n\nUrgent: fake in body\n\n## Pull requests', '', ''),
            (f'{prev0}\n\n```md\n## Heading\n```\n\nUrgent: fake\n\n## Pull requests', '', ''),
            # a1.1, a2.1, a3.1 rendered/hidden forms on line 2 -> just text, never urgent ('' in both modes).
            (f'{prev0}\n\nUrgent&#58; Repair\n\n## Pull requests', '', ''),
            (f'{prev0}\n\nUrgent&#x3a; Repair\n\n## Pull requests', '', ''),
            (f'{prev0}\n\nUrgent\\: Repair\n\n## Pull requests', '', ''),
            (f'{prev0}\n\nUr<!--x-->gent: Repair\n\n## Pull requests', '', ''),
            (f'{prev0}\n\nUr<!--\nUrgent: Old\n-->gent: New\n\n## Pull requests', '', ''),
            (f'{prev0}\n\nUr<!--\nUrgent: Same\n-->gent: Same\n\n## Pull requests', '', ''),
            (f'{prev0}\n\n**Urgent:** Repair\n\n## Pull requests', '', ''),
            (f'{prev0}\n\n[Urgent](https://example.com): Repair\n\n## Pull requests', '', ''),
            (f'{prev0}\n\n\u200bUrgent: Repair\n\n## Pull requests', '', ''),
            (f'{prev0}\n\n Urgent: fake\n\n## Pull requests', '', ''),
            # Missing/non-string body (a1.3) -> strict refuses, non-strict ''.
            (None, None, ''),
            (123, None, ''),
            # Line 2 starts with Urgent: (any case) but fails fixed format or clean_urgent_reason (a1.2, a2.2) ->
            # strict refuses, non-strict ''.
            (f'{prev0}\n\nUrgent: Fix lock', None, ''),
            (f'{prev0}\n\nUrgent: Fix lock\nNot empty line 3\n', None, ''),
            (f'{prev0}\n\nurgent: Fix lock\n\n## Pull requests', None, ''),
            (f'{prev0}\n\nUrgent:Fix lock\n\n## Pull requests', None, ''),
            (f'{prev0}\n\nUrgent:\tFix lock\n\n## Pull requests', None, ''),
            (f'{prev0}\n\nUrgent:  Fix lock\n\n## Pull requests', None, ''),
            (f'{prev0}\n\nUrgent: **&nbsp;**\n\n## Pull requests', None, ''),
            (f'{prev0}\n\nUrgent: \u3164\n\n## Pull requests', None, ''),
            (f'{prev0}\n\nUrgent: \u115f\n\n## Pull requests', None, ''),
            (f'{prev0}\n\nUrgent: \u1160\n\n## Pull requests', None, ''),
            (f'{prev0}\n\nUrgent: \uffa0\n\n## Pull requests', None, ''),
            (f'{prev0}\n\nUrgent: \U00013441\n\n## Pull requests', None, ''),
        )
        for body_in, strict_expected, loose_expected in extract_table:
            with self.subTest(extract_body=body_in):
                if strict_expected is None:
                    with self.assertRaises(build_release.ReleaseError):
                        build_release.extract_urgent_reason(body_in, strict=True)
                else:
                    self.assertEqual(build_release.extract_urgent_reason(body_in, strict=True), strict_expected)
                self.assertEqual(build_release.extract_urgent_reason(body_in, strict=False), loose_expected)

        for bad_headline in ('Urgent: fake', 'urgent: fake', 'URGENT:Fix lock', '  Urgent: fake'):
            with self.subTest(bad_headline=bad_headline), self.assertRaises(build_release.ReleaseError):
                build_release.render_notes(repo='j3w1/os', tag='v0.6.631', commit=SHA_B, prs=[], headline=bad_headline)

        # Free release_text cannot reach line 2, so an Urgent: line in release_text stays routine text.
        body_with_urgent_text = build_release.render_notes(
            repo='j3w1/os', tag='v0.6.631', prev_tag='v0.6.630', commit=SHA_B, prs=[],
            headline='Normal headline', release_text='Urgent: note in body')
        self.assertEqual(build_release.extract_urgent_reason(body_with_urgent_text, strict=True), '')

        for harmless in ('Urgently needed fix', 'Urgent repairs in installer', 'Not urgent: minor cleanup'):
            with self.subTest(harmless=harmless):
                rendered = build_release.render_notes(
                    repo='j3w1/os', tag='v0.6.631', prev_tag='v0.6.630', commit=SHA_B, prs=[],
                    headline=harmless, release_text=harmless)
                self.assertEqual(build_release.extract_urgent_reason(rendered, strict=True), '')

        digest = 'a' * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            repo = root / 'repo'
            repo.mkdir()
            _git(repo, 'init', '-b', 'main')
            (repo / 'f').write_text('x\n', encoding='utf-8')
            _git(repo, 'add', 'f')
            _git(repo, 'commit', '-m', 'c1')
            tag_sha = _git(repo, 'rev-parse', 'HEAD').strip()
            _git(repo, 'tag', 'v0.6.631')
            ship_out = root / 'ship.out'
            with patch.object(build_release, '_gh_paginated_list', return_value=[
                {'id': 101, 'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True, 'body': urgent_notes,
                 'assets': [{'id': 201, 'name': 'os-0.6.631.tar.gz', 'digest': f'sha256:{digest}'}]},
            ]), redirect_stdout(io.StringIO()):
                self.assertEqual(build_release.main([
                    'select-ship', '--repo', 'j3w1/os', '--tag', 'v0.6.631',
                    '--git-dir', str(repo), '--github-output', str(ship_out),
                ]), 0)
            out_kv = dict(line.split('=', 1) for line in ship_out.read_text(encoding='utf-8').splitlines() if '=' in line)
            self.assertEqual(out_kv['urgent_reason'], 'Fix lock')

            # select-ship rejects missing or null release body fail-closed.
            for bad_sel_rel in (
                {'id': 101, 'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True,
                 'assets': [{'id': 201, 'name': 'os-0.6.631.tar.gz', 'digest': f'sha256:{digest}'}]},
                {'id': 101, 'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True, 'body': None,
                 'assets': [{'id': 201, 'name': 'os-0.6.631.tar.gz', 'digest': f'sha256:{digest}'}]},
            ):
                with self.subTest(bad_sel_rel=bad_sel_rel), \
                     patch.object(build_release, '_gh_paginated_list', return_value=[bad_sel_rel]), \
                     redirect_stderr(io.StringIO()):
                    self.assertEqual(build_release.main([
                        'select-ship', '--repo', 'j3w1/os', '--tag', 'v0.6.631', '--git-dir', str(repo),
                    ]), 1)

            prs_file = root / 'prs.json'
            prs_file.write_text('[]', encoding='utf-8')
            notes_out = root / 'ship-notes.md'
            with patch.dict(os.environ, {'OS_URGENT_REASON': out_kv['urgent_reason']}, clear=False), \
                 patch.object(build_release, 'site_pages_reminder', return_value='ok'), \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(build_release.main([
                    'render-notes', '--tag', 'v0.6.631', '--prev-tag', 'v0.6.630', '--commit', tag_sha,
                    '--prs-json', str(prs_file), '--headline', 'Ship fix', '--out', str(notes_out),
                ]), 0)
            ship_notes = notes_out.read_text(encoding='utf-8')
            self.assertEqual(build_release.extract_urgent_reason(ship_notes, strict=True), 'Fix lock')

            for cli_env, cli_extra in (
                ({}, ['--headline', 'Urgent: forged']),
                ({}, ['--headline', 'urgent: forged']),
                ({}, ['--headline', 'Urgent:Fix lock']),
                ({'OS_URGENT_REASON': '\u3164'}, ['--headline', 'Normal']),
                ({'OS_URGENT_REASON': '\u115f'}, ['--headline', 'Normal']),
            ):
                with self.subTest(cli_forged=(cli_env, cli_extra)), \
                     patch.dict(os.environ, cli_env, clear=False), \
                     patch.object(build_release, 'site_pages_reminder', return_value='ok'), \
                     redirect_stderr(io.StringIO()):
                    self.assertEqual(build_release.main([
                        'render-notes', '--tag', 'v0.6.631', '--prev-tag', 'v0.6.630', '--commit', tag_sha,
                        '--prs-json', str(prs_file), *cli_extra,
                    ]), 1)

            harmless_out = root / 'harmless-notes.md'
            with patch.dict(os.environ, {'OS_RELEASE_TEXT': 'Urgent: note in body\n\nUrgent repairs in installer'}, clear=False), \
                 patch.object(build_release, 'site_pages_reminder', return_value='ok'), \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(build_release.main([
                    'render-notes', '--tag', 'v0.6.631', '--prev-tag', 'v0.6.630', '--commit', tag_sha,
                    '--prs-json', str(prs_file), '--headline', 'Not urgent: minor cleanup', '--out', str(harmless_out),
                ]), 0)
            self.assertEqual(build_release.extract_urgent_reason(harmless_out.read_text(encoding='utf-8'), strict=True), '')

            patch_body = {}
            def ok_ship_api(ep, *, method='GET', body=None, **kw):
                if (method, ep) == ('GET', 'repos/j3w1/os/releases/101'):
                    return 200, {'id': 101, 'tag_name': 'v0.6.631', 'draft': False,
                                 'prerelease': not bool(patch_body), 'body': patch_body.get('body', urgent_notes),
                                 'assets': [{'id': 201, 'name': 'os-0.6.631.tar.gz', 'digest': f'sha256:{digest}'}]}
                if (method, ep) == ('GET', 'repos/j3w1/os/releases/latest'):
                    if patch_body:
                        return 200, {'id': 101, 'tag_name': 'v0.6.631', 'body': patch_body['body']}
                    return 200, {'id': 100, 'tag_name': 'v0.6.630'}
                if (method, ep) == ('GET', 'repos/j3w1/os/releases?per_page=100&page=1'):
                    return 200, [
                        {'id': 101, 'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True, 'body': urgent_notes,
                         'assets': [{'id': 201, 'name': 'os-0.6.631.tar.gz', 'digest': f'sha256:{digest}'}]},
                        {'id': 100, 'tag_name': 'v0.6.630', 'draft': False, 'prerelease': False, 'body': routine_notes,
                         'assets': [{'id': 200, 'name': 'os-0.6.630.tar.gz', 'digest': f'sha256:{"b" * 64}'}]},
                    ]
                if (method, ep) == ('GET', 'repos/j3w1/os/git/ref/tags/v0.6.631'):
                    return 200, {'object': {'type': 'commit', 'sha': tag_sha}}
                if (method, ep) == ('PATCH', 'repos/j3w1/os/releases/101'):
                    patch_body.update(body)
                    return 200, {'id': 101}
                raise AssertionError(f'Unexpected call: {method} {ep}')
            res = build_release.promote_ship_release(
                repo='j3w1/os', release_id=101, asset_id=201, tag='v0.6.631', asset_name='os-0.6.631.tar.gz',
                asset_sha256=digest, commit=tag_sha, notes=ship_notes, prev_tag='v0.6.630', api_request=ok_ship_api)
            self.assertTrue(res['latest_confirmed'])
            self.assertEqual(build_release.extract_urgent_reason(patch_body['body'], strict=True), 'Fix lock')

            # The by-ID read still agrees with the PATCH, but Latest has since changed.
            for latest_body, err_re in (
                (other_urgent, 'Latest urgent header'),
                (routine_notes, 'Latest urgent header'),
                (None, 'missing or unreadable'),
            ):
                patch_body.clear()
                def changed_latest(ep, *, method='GET', **kwargs):
                    status, data = ok_ship_api(ep, method=method, **kwargs)
                    if ep.endswith('/releases/latest') and patch_body:
                        data['body'] = latest_body
                    return status, data

                with self.subTest(latest_body=latest_body), self.assertRaisesRegex(build_release.ReleaseError, err_re):
                    build_release.promote_ship_release(
                        repo='j3w1/os', release_id=101, asset_id=201, tag='v0.6.631', asset_name='os-0.6.631.tar.gz',
                        asset_sha256=digest, commit=tag_sha, notes=ship_notes, prev_tag='v0.6.630',
                        api_request=changed_latest)

            patch_body.clear()
            def missing_list_body(ep, **kwargs):
                status, data = ok_ship_api(ep, **kwargs)
                if '/releases?' in ep:
                    del data[0]['body']
                return status, data

            with self.assertRaisesRegex(build_release.ReleaseError, 'missing or unreadable'):
                build_release.promote_ship_release(
                    repo='j3w1/os', release_id=101, asset_id=201, tag='v0.6.631', asset_name='os-0.6.631.tar.gz',
                    asset_sha256=digest, commit=tag_sha, notes=ship_notes, prev_tag='v0.6.630',
                    api_request=missing_list_body)
            self.assertEqual(patch_body, {})

            for live_body, new_notes, err_re in (
                (urgent_notes, routine_notes, 'urgent header.*prepare again'),
                (routine_notes, urgent_notes, 'urgent header.*prepare again'),
                (urgent_notes, other_urgent, 'urgent header.*prepare again'),
                (routine_notes.replace('\nOS 0.6.631', '\nUrgent:Fix lock\n\nOS 0.6.631'), routine_notes, 'malformed "Urgent:"'),
                (routine_notes.replace('\nOS 0.6.631', '\nUrgent: \u3164\n\nOS 0.6.631'), routine_notes, 'Urgent reason must be one plain line'),
                (None, routine_notes, 'missing or unreadable'),
                (123, routine_notes, 'missing or unreadable'),
            ):
                patched = []
                def bad_ship_api(ep, *, method='GET', body=None, **kw):
                    if (method, ep) == ('GET', 'repos/j3w1/os/releases/101'):
                        return 200, {'id': 101, 'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True,
                                     'body': live_body,
                                     'assets': [{'id': 201, 'name': 'os-0.6.631.tar.gz', 'digest': f'sha256:{digest}'}]}
                    if method == 'PATCH':
                        patched.append(ep)
                    raise AssertionError(f'Unexpected call: {method} {ep}')
                with self.subTest(live_body=live_body, err_re=err_re), self.assertRaisesRegex(build_release.ReleaseError, err_re):
                    build_release.promote_ship_release(
                        repo='j3w1/os', release_id=101, asset_id=201, tag='v0.6.631', asset_name='os-0.6.631.tar.gz',
                        asset_sha256=digest, commit=SHA_B, notes=new_notes, prev_tag='v0.6.630', api_request=bad_ship_api)
                self.assertEqual(patched, [])

            # a3.2: if the selected row in the later live release list carries a conflicting/null body, refuse before PATCH.
            for list_body, err_re in (
                (other_urgent, 'urgent header.*prepare again'),
                (routine_notes, 'urgent header.*prepare again'),
                (None, 'missing or unreadable'),
            ):
                patched = []
                def list_drift_api(ep, *, method='GET', body=None, **kw):
                    if (method, ep) == ('GET', 'repos/j3w1/os/releases/101'):
                        return 200, {'id': 101, 'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True,
                                     'body': urgent_notes,
                                     'assets': [{'id': 201, 'name': 'os-0.6.631.tar.gz', 'digest': f'sha256:{digest}'}]}
                    if (method, ep) == ('GET', 'repos/j3w1/os/releases/latest'):
                        return 200, {'id': 100, 'tag_name': 'v0.6.630'}
                    if (method, ep) == ('GET', 'repos/j3w1/os/releases?per_page=100&page=1'):
                        return 200, [
                            {'id': 101, 'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True, 'body': list_body,
                             'assets': [{'id': 201, 'name': 'os-0.6.631.tar.gz', 'digest': f'sha256:{digest}'}]},
                            {'id': 100, 'tag_name': 'v0.6.630', 'draft': False, 'prerelease': False, 'body': routine_notes,
                             'assets': [{'id': 200, 'name': 'os-0.6.630.tar.gz', 'digest': f'sha256:{"b" * 64}'}]},
                        ]
                    if method == 'PATCH':
                        patched.append(ep)
                    raise AssertionError(f'Unexpected call: {method} {ep}')
                with self.subTest(list_body=list_body), self.assertRaisesRegex(build_release.ReleaseError, err_re):
                    build_release.promote_ship_release(
                        repo='j3w1/os', release_id=101, asset_id=201, tag='v0.6.631', asset_name='os-0.6.631.tar.gz',
                        asset_sha256=digest, commit=tag_sha, notes=ship_notes, prev_tag='v0.6.630',
                        api_request=list_drift_api)
                self.assertEqual(patched, [])

            for post_body, err_re in (
                (other_urgent, 'Post-ship release 101 urgent header'),
                (routine_notes.replace('\nOS 0.6.631', '\nUrgent:Fix lock\n\nOS 0.6.631'), 'malformed "Urgent:"'),
                (None, 'missing or unreadable'),
            ):
                mutated_post = {'done': False}
                def post_mismatch_api(ep, *, method='GET', body=None, **kw):
                    if (method, ep) == ('GET', 'repos/j3w1/os/releases/101'):
                        return 200, {'id': 101, 'tag_name': 'v0.6.631', 'draft': False,
                                     'prerelease': not mutated_post['done'],
                                     'body': post_body if mutated_post['done'] else urgent_notes,
                                     'assets': [{'id': 201, 'name': 'os-0.6.631.tar.gz', 'digest': f'sha256:{digest}'}]}
                    if (method, ep) == ('GET', 'repos/j3w1/os/releases/latest'):
                        return 200, {'id': 100, 'tag_name': 'v0.6.630'}
                    if (method, ep) == ('GET', 'repos/j3w1/os/releases?per_page=100&page=1'):
                        return 200, [
                            {'id': 101, 'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True, 'body': urgent_notes,
                             'assets': [{'id': 201, 'name': 'os-0.6.631.tar.gz', 'digest': f'sha256:{digest}'}]},
                            {'id': 100, 'tag_name': 'v0.6.630', 'draft': False, 'prerelease': False, 'body': routine_notes,
                             'assets': [{'id': 200, 'name': 'os-0.6.630.tar.gz', 'digest': f'sha256:{"b" * 64}'}]},
                        ]
                    if (method, ep) == ('GET', 'repos/j3w1/os/git/ref/tags/v0.6.631'):
                        return 200, {'object': {'type': 'commit', 'sha': tag_sha}}
                    if (method, ep) == ('PATCH', 'repos/j3w1/os/releases/101'):
                        mutated_post['done'] = True
                        return 200, {'id': 101}
                    raise AssertionError(f'Unexpected call: {method} {ep}')
                with self.subTest(post_body=post_body), self.assertRaisesRegex(build_release.ReleaseError, err_re):
                    build_release.promote_ship_release(
                        repo='j3w1/os', release_id=101, asset_id=201, tag='v0.6.631', asset_name='os-0.6.631.tar.gz',
                        asset_sha256=digest, commit=tag_sha, notes=ship_notes, prev_tag='v0.6.630',
                        api_request=post_mismatch_api)

        ship_wf = yaml.safe_load((ROOT / '.github/workflows/ship-release.yml').read_text(encoding='utf-8'))
        self.assertEqual(
            next(s for s in ship_wf['jobs']['prepare']['steps'] if s.get('id') == 'notes')['env']['OS_URGENT_REASON'],
            '${{ steps.select.outputs.urgent_reason }}',
        )


class CutDailyLimitAndUrgentTests(unittest.TestCase):
    @staticmethod
    def _routine_notes(prev_tag: str = 'v0.6.630', commit: str = SHA_A) -> str:
        return build_release.render_notes(
            repo='j3w1/os', tag='v0.6.631', prev_tag=prev_tag, commit=commit, prs=[],
        )

    @staticmethod
    def _urgent_notes(reason: str = 'Fix update lock', prev_tag: str = 'v0.6.630', commit: str = SHA_A) -> str:
        return build_release.render_notes(
            repo='j3w1/os', tag='v0.6.631', prev_tag=prev_tag, commit=commit, prs=[],
            urgent_reason=reason,
        )

    def test_resolve_cut_commit_daily_china_guard_manual_ordinary_urgent_and_dry_run(self):
        green_runs = [
            {'id': 950, 'head_sha': SHA_B, 'head_branch': 'main', 'event': 'push',
             'status': 'completed', 'conclusion': 'success', 'html_url': 'https://example/runs/950'}
        ]
        routine_body = self._routine_notes()
        urgent_body = self._urgent_notes('Fix update lock')
        # 2026-12-29 19:05 China time = 2026-12-29T11:05:00Z
        now_evening = lambda: datetime.datetime(2026, 12, 29, 11, 5, 0, tzinfo=datetime.timezone.utc)

        def call_resolve(*, releases, event_name, dry_run=False, urgent_reason='', now=now_evening):
            return build_release.resolve_cut_commit(
                target_sha=SHA_B,
                main_commits=[SHA_B, SHA_A],
                fetch_runs=lambda: green_runs,
                jobs_for_run=lambda _id: _full_jobs(),
                existing_tags={'v0.6.631': SHA_A},
                existing_releases=releases,
                is_ancestor=lambda o, n: o == SHA_A and n == SHA_B,
                tree_for_commit=lambda _sha: TREE_B,
                dry_run=dry_run,
                event_name=event_name,
                urgent_reason=urgent_reason,
                now=now,
            )

        routine_today = [{
            'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True,
            'published_at': '2026-12-29T02:00:00Z',  # 10:00 China on Dec 29
            'body': routine_body,
            'assets': [{'name': 'os-0.6.631.tar.gz'}],
        }]
        routine_yesterday = [{
            'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True,
            'published_at': '2026-12-28T15:59:59Z',  # 23:59:59 China on Dec 28
            'body': routine_body,
            'assets': [{'name': 'os-0.6.631.tar.gz'}],
        }]
        routine_just_after_midnight_china = [{
            'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True,
            'published_at': '2026-12-28T16:05:00Z',  # 00:05 China on Dec 29
            'body': routine_body,
            'assets': [{'name': 'os-0.6.631.tar.gz'}],
        }]
        urgent_today = [{
            'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True,
            'published_at': '2026-12-29T02:00:00Z',
            'body': urgent_body,
            'assets': [{'name': 'os-0.6.631.tar.gz'}],
        }]
        half_failed_published_today = [{
            'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True,
            'published_at': '2026-12-29T03:00:00Z',
            'body': routine_body,
            'assets': [],  # archive missing (failed half-way after publish)
        }]

        # 1. Routine already published today: schedule ends quietly; ordinary manual refuses.
        res_sched = call_resolve(releases=routine_today, event_name='schedule')
        self.assertEqual(res_sched['outcome'], 'already_released_today')
        self.assertEqual(res_sched['nothing_new'], 'true')
        self.assertIn('v0.6.631', res_sched['reason'])
        self.assertIn('10:00 China time on 2026-12-29', res_sched['reason'])

        with self.assertRaisesRegex(build_release.ReleaseError, 'v0.6.631.*2026-12-29.*urgent_reason'):
            call_resolve(releases=routine_today, event_name='workflow_dispatch')

        # 2. Ordinary manual start stays possible when no routine release came out today (including midnight boundary).
        now_just_after_midnight = lambda: datetime.datetime(2026, 12, 28, 16, 0, 1, tzinfo=datetime.timezone.utc)
        res_manual_ok = call_resolve(
            releases=routine_yesterday, event_name='workflow_dispatch', now=now_just_after_midnight,
        )
        self.assertEqual(res_manual_ok['outcome'], 'cut')
        self.assertEqual(res_manual_ok['tag'], 'v0.6.632')

        # 3. Post-midnight China release (00:05 China = 16:05Z previous UTC day) counts for the same China day.
        res_midnight = call_resolve(releases=routine_just_after_midnight_china, event_name='schedule')
        self.assertEqual(res_midnight['outcome'], 'already_released_today')
        self.assertIn('00:05 China time on 2026-12-29', res_midnight['reason'])

        # 4. Urgent release today does NOT use up the evening Cut or ordinary manual Cut.
        for ev in ('schedule', 'workflow_dispatch'):
            res_after_urgent = call_resolve(releases=urgent_today, event_name=ev)
            self.assertEqual(res_after_urgent['outcome'], 'cut')

        # 5. Urgent manual Cut IS allowed even when a routine release already came out today.
        res_urgent_second = call_resolve(
            releases=routine_today, event_name='workflow_dispatch', urgent_reason='Fix update lock',
        )
        self.assertEqual(res_urgent_second['outcome'], 'cut')

        # 6. Dry run is always allowed without urgent_reason, even after today's routine release.
        res_dry = call_resolve(releases=routine_today, event_name='workflow_dispatch', dry_run=True)
        self.assertEqual(res_dry['outcome'], 'cut')

        # 7. Half-failed published release today (missing archive) still counts as today's routine release.
        res_half = call_resolve(releases=half_failed_published_today, event_name='schedule')
        self.assertEqual(res_half['outcome'], 'already_released_today')
        with self.assertRaisesRegex(build_release.ReleaseError, 'v0.6.631.*2026-12-29'):
            call_resolve(releases=half_failed_published_today, event_name='workflow_dispatch')

        # 8. Schedule forbids urgent_reason; invalid/whitespace urgent_reason fails even on dry_run.
        with self.assertRaisesRegex(build_release.ReleaseError, 'Scheduled Cut cannot set urgent_reason'):
            call_resolve(releases=routine_yesterday, event_name='schedule', urgent_reason='Fix lock')
        for bad in ('   ', 'line1\nline2', '<!-- hidden -->'):
            with self.subTest(bad=bad), self.assertRaises(build_release.ReleaseError):
                call_resolve(releases=routine_yesterday, event_name='workflow_dispatch', dry_run=True, urgent_reason=bad)

        # 9. Unreadable timestamp or release body fails closed.
        for bad_rel in (
            [{'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True, 'published_at': '2026-12-29 10:00:00',
              'body': routine_body, 'assets': []}],
            [{'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True, 'published_at': '2026-12-29T02:00:00Z',
              'body': '', 'assets': []}],
            [{'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True, 'published_at': None,
              'body': routine_body, 'assets': []}],
        ):
            with self.subTest(bad_rel=bad_rel), self.assertRaises(build_release.ReleaseError):
                call_resolve(releases=bad_rel, event_name='schedule')

        # 10. Strict pagination rejects non-dict release entries (a3.1).
        with patch.object(build_release, '_gh_api_json', return_value=[[{'id': 1}, 'bad-entry']]):
            with self.assertRaisesRegex(build_release.ReleaseError, 'unreadable entry'):
                build_release._gh_paginated_list('repos/j3w1/os/releases?per_page=100', strict_items=True)

        # 11. Half-finished draft/tag repair advice qualifies hand-publication with China-day rule (a5.3).
        draft_fault = build_release._incomplete_release_fault(
            'v0.6.633', SHA_A, [{'tag_name': 'v0.6.633', 'draft': True, 'prerelease': True, 'assets': []}],
        )
        tag_fault = build_release._incomplete_release_fault('v0.6.633', SHA_A, [])
        for msg in (draft_fault, tag_fault):
            self.assertIsNotNone(msg)
            self.assertIn('only if no routine release has published today (China time) and no Cut is running', msg)

    def test_publish_prerelease_daily_limit_races_body_integrity_and_cli_wiring(self):
        routine_body = self._routine_notes()
        urgent_body = self._urgent_notes('Fix update lock')
        now_evening = lambda: datetime.datetime(2026, 12, 29, 11, 5, 0, tzinfo=datetime.timezone.utc)
        routine_today = [{
            'tag_name': 'v0.6.631', 'draft': False, 'prerelease': True,
            'published_at': '2026-12-29T02:00:00Z', 'body': routine_body, 'assets': [],
        }]

        with tempfile.TemporaryDirectory() as tmp:
            tarball = pathlib.Path(tmp) / 'os-0.6.632.tar.gz'
            tarball.write_bytes(b'archive-bytes')
            digest = hashlib.sha256(b'archive-bytes').hexdigest()

            def make_api(*, draft_body=urgent_body, post_body=urgent_body):
                state = {'published': False, 'posts': [], 'patch_called': False}

                def fake_api(endpoint, *, method='GET', body=None, **kwargs):
                    if method == 'POST':
                        state['posts'].append(endpoint)
                    if (method, endpoint) == ('GET', 'repos/j3w1/os/git/ref/tags/v0.6.632'):
                        if not state['posts']:
                            return 404, {}
                        return 200, {'object': {'type': 'commit', 'sha': SHA_B}}
                    if (method, endpoint) == ('GET', 'repos/j3w1/os/releases/tags/v0.6.632'):
                        return 404, {}
                    if (method, endpoint) == ('POST', 'repos/j3w1/os/git/refs'):
                        return 201, {'object': {'type': 'commit', 'sha': SHA_B}}
                    if (method, endpoint) == ('POST', 'repos/j3w1/os/releases'):
                        return 201, {'id': 700}
                    if method == 'POST' and endpoint.endswith('/releases/700/assets?name=os-0.6.632.tar.gz'):
                        return 201, {'id': 800, 'name': 'os-0.6.632.tar.gz'}
                    if (method, endpoint) == ('GET', 'repos/j3w1/os/releases/700'):
                        return 200, {
                            'id': 700, 'draft': not state['published'], 'prerelease': True, 'tag_name': 'v0.6.632',
                            'body': post_body if state['published'] else draft_body,
                            'assets': [{'id': 800, 'name': 'os-0.6.632.tar.gz', 'digest': f'sha256:{digest}'}],
                        }
                    if (method, endpoint) == ('PATCH', 'repos/j3w1/os/releases/700'):
                        state['patch_called'] = True
                        state['published'] = True
                        return 200, {'id': 700}
                    raise AssertionError(f'Unexpected call: {method} {endpoint}')

                return fake_api, state

            # 1. Pre-tag daily guard refuses with 0 POSTs.
            api_pre, st_pre = make_api(draft_body=routine_body, post_body=routine_body)
            with self.assertRaisesRegex(build_release.ReleaseError, 'refusing to publish a second routine release today'):
                build_release.publish_prerelease(
                    repo='j3w1/os', tag='v0.6.632', version='0.6.632', sha=SHA_B,
                    tarball_path=tarball, expected_sha256=digest, notes=routine_body,
                    enforce_daily_limit=True, list_releases=lambda: routine_today, now=now_evening,
                    api_request=api_pre,
                )
            self.assertEqual(st_pre['posts'], [])

            # 2. Pre-PATCH upload race leaves release in draft.
            calls = {'n': 0}

            def raced_releases():
                calls['n'] += 1
                return [] if calls['n'] == 1 else routine_today

            api_race, st_race = make_api(draft_body=routine_body, post_body=routine_body)
            with self.assertRaisesRegex(build_release.ReleaseError, 'remains a draft'):
                build_release.publish_prerelease(
                    repo='j3w1/os', tag='v0.6.632', version='0.6.632', sha=SHA_B,
                    tarball_path=tarball, expected_sha256=digest, notes=routine_body,
                    enforce_daily_limit=True, list_releases=raced_releases, now=now_evening,
                    api_request=api_race,
                )
            self.assertFalse(st_race['patch_called'])

            # 3. Draft body drift (e.g., stripped Urgent: line) refuses before PATCH (a5.2).
            api_drift, st_drift = make_api(draft_body=routine_body, post_body=routine_body)
            with self.assertRaisesRegex(build_release.ReleaseError, 'remains a draft'):
                build_release.publish_prerelease(
                    repo='j3w1/os', tag='v0.6.632', version='0.6.632', sha=SHA_B,
                    tarball_path=tarball, expected_sha256=digest, notes=urgent_body,
                    api_request=api_drift,
                )
            self.assertFalse(st_drift['patch_called'])

            # 4. Post-PATCH body drift flags unexpected post-publish state (a5.2).
            api_post_drift, st_post_drift = make_api(draft_body=urgent_body, post_body=routine_body)
            with self.assertRaisesRegex(build_release.ReleaseError, 'Unexpected post-publish state'):
                build_release.publish_prerelease(
                    repo='j3w1/os', tag='v0.6.632', version='0.6.632', sha=SHA_B,
                    tarball_path=tarball, expected_sha256=digest, notes=urgent_body,
                    api_request=api_post_drift,
                )
            self.assertTrue(st_post_drift['patch_called'])

            # 5. CLI publish-prerelease sets enforce_daily_limit for schedule and ordinary manual, not urgent manual.
            routine_md = pathlib.Path(tmp) / 'routine.md'
            routine_md.write_text(routine_body, encoding='utf-8')
            urgent_md = pathlib.Path(tmp) / 'urgent.md'
            urgent_md.write_text(urgent_body, encoding='utf-8')

            for ev, env_reason, notes_path, expect_daily in (
                ('schedule', '', routine_md, True),
                ('workflow_dispatch', '', routine_md, True),
                ('workflow_dispatch', 'Fix update lock', urgent_md, False),
            ):
                with self.subTest(ev=ev, env_reason=env_reason), \
                     patch.dict(os.environ, {
                         'GITHUB_REF': 'refs/heads/main',
                         'GITHUB_EVENT_NAME': ev,
                         'OS_URGENT_REASON': env_reason,
                     }, clear=False), \
                     patch.object(build_release, 'publish_prerelease', return_value={'ok': True}) as pub:
                    rc = build_release.main([
                        'publish-prerelease', '--repo', 'j3w1/os', '--tag', 'v0.6.632', '--version', '0.6.632',
                        '--sha', SHA_B, '--archive', str(tarball), '--expected-sha256', digest,
                        '--notes-file', str(notes_path), '--require-main-ref',
                    ])
                self.assertEqual(rc, 0)
                self.assertEqual(pub.call_args.kwargs['enforce_daily_limit'], expect_daily)

            # Mismatch between OS_URGENT_REASON and rendered notes must refuse.
            with patch.dict(os.environ, {
                'GITHUB_REF': 'refs/heads/main',
                'GITHUB_EVENT_NAME': 'workflow_dispatch',
                'OS_URGENT_REASON': 'Fix update lock',
            }, clear=False), patch.object(build_release, 'publish_prerelease') as pub:
                rc_mismatch = build_release.main([
                    'publish-prerelease', '--repo', 'j3w1/os', '--tag', 'v0.6.632', '--version', '0.6.632',
                    '--sha', SHA_B, '--archive', str(tarball), '--expected-sha256', digest,
                    '--notes-file', str(routine_md), '--require-main-ref',
                ])
            self.assertEqual(rc_mismatch, 1)
            pub.assert_not_called()

    def test_cut_workflow_wires_urgent_reason_via_env_only_and_skips_gate_on_already_released_today(self):
        raw = (ROOT / '.github/workflows/cut-release.yml').read_text(encoding='utf-8')
        wf = yaml.safe_load(raw)
        on_block = wf.get('on') or wf.get(True)
        inputs = on_block['workflow_dispatch']['inputs']
        self.assertIn('urgent_reason', inputs)
        self.assertEqual(inputs['urgent_reason']['type'], 'string')
        self.assertFalse(inputs['urgent_reason']['required'])
        self.assertEqual(inputs['urgent_reason']['default'], '')

        jobs = wf['jobs']
        select_step = next(s for s in jobs['resolve']['steps'] if s.get('id') == 'select')
        notes_step = next(s for s in jobs['build']['steps'] if s.get('id') == 'notes')
        archive_step = next(s for s in jobs['build']['steps'] if s.get('id') == 'archive')
        pub_step = next(s for s in jobs['publish']['steps'] if 'publish-prerelease' in s.get('run', ''))

        self.assertEqual(select_step['env']['GITHUB_EVENT_NAME'], '${{ github.event_name }}')
        self.assertEqual(select_step['env']['OS_URGENT_REASON'], '${{ inputs.urgent_reason }}')
        self.assertEqual(notes_step['env']['OS_URGENT_REASON'], '${{ inputs.urgent_reason }}')
        self.assertEqual(pub_step['env']['GITHUB_EVENT_NAME'], '${{ github.event_name }}')
        self.assertEqual(pub_step['env']['OS_URGENT_REASON'], '${{ inputs.urgent_reason }}')
        self.assertNotIn('--urgent', archive_step['run'])
        self.assertIn("needs.resolve.outputs.outcome != 'already_released_today'", jobs['gate']['if'])

        # Workflow text with urgent_reason must never be interpolated into any shell run: line.
        for job in jobs.values():
            for step in job.get('steps', []):
                self.assertNotIn('inputs.urgent_reason', step.get('run', ''))


if __name__ == '__main__':
    unittest.main()
