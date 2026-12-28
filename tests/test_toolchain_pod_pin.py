"""Pod's reviewed upstream is independent of the machine owner's repositories."""
import support  # noqa: F401
from support import ROOT
import json
import pathlib
import tempfile
import unittest
from unittest.mock import call, patch

import om_core
import om_machine_update as mu
import om_toolchain as tc


class PodUpstreamTests(unittest.TestCase):
    def assert_lookup(self, repo, slug):
        head, commit, oid = 'a' * 40, 'b' * 40, 'c' * 40
        path = 'skills/pod/VERSION'
        material = {'version': '1.0.0', 'bundle_digest': 'd' * 64, 'blobs': {path: oid}}
        comparison = {'status': 'ahead', 'merge_base_commit': {'sha': commit}}
        # Force both history queries before finding the release at an older commit.
        replies = [
            {'sha': head},
            {'truncated': False, 'tree': []},
            [], [{'sha': commit}],
            {'truncated': False, 'tree': [{'path': path, 'type': 'blob', 'mode': '100644', 'sha': oid}]},
            comparison, comparison,
        ]
        with patch.object(tc, 'pod_material', return_value=material), \
                patch.object(mu, '_command', side_effect=map(json.dumps, replies)) as command, \
                patch.object(mu, 'fetch', return_value=b'archive') as fetch, \
                patch.object(tc, 'verify_pod_archive') as archive:
            pin = tc.published_pod_pin('1.0.0', repo)
            self.assertEqual(pin, {'repo': repo, 'version': '1.0.0', 'commit': commit,
                                   'bundle_digest': material['bundle_digest']})
            tc.verify_pod_published(pin)
        endpoints = [
            'commits/main',
            f'git/trees/{head}?recursive=1',
            f'commits?sha={head}&path=skills%2Fpod&per_page=100&page=1',
            f'commits?sha={head}&path=VERSION&per_page=100&page=1',
            f'git/trees/{commit}?recursive=1',
            f'compare/{commit}...main',
            f'compare/{commit}...main',
        ]
        self.assertEqual(command.call_args_list, [call(['gh', 'api', f'repos/{slug}/{end}']) for end in endpoints])
        fetch.assert_called_once_with(f'https://codeload.github.com/{slug}/tar.gz/{commit}', limit=32 * 1024 * 1024)
        archive.assert_called_once_with(b'archive', material)

    def assert_refused(self, repo):
        with patch.object(mu, '_command') as command, patch.object(mu, 'fetch') as fetch, \
                patch.object(tc, 'pod_material') as material:
            with self.assertRaisesRegex(ValueError, 'Pod pin repository'):
                tc.published_pod_pin('1.0.0', repo)
            with self.assertRaisesRegex(ValueError, 'Pod publication identity is malformed'):
                tc.verify_pod_published({'repo': repo, 'commit': 'b' * 40})
            material.assert_not_called()
            command.assert_not_called()
            fetch.assert_not_called()

    def test_shipped_upstream_for_both_machine_owners(self):
        repo = tc.pins(ROOT / 'kit')['pod']['repo']
        self.assertEqual(repo, 'https://github.com/j3w1/pod.git')
        for owner, github in (('j3w1', 'j3w1'), ('alex', 'alex-dev')):
            with self.subTest(owner=owner), patch.multiple(om_core, OWNER=owner, GITHUB_USER=github):
                self.assert_lookup(repo, 'j3w1/pod')
                for other in ('https://github.com/alex-dev/pod.git', 'https://github.com/evil/pod.git',
                              'https://evil.example/j3w1/pod.git', 'https://github.com/j3w1/other.git',
                              'https://github.com/j3w1/../pod.git', repo + '?ref=main',
                              'git@github.com:j3w1/pod.git', repo.removesuffix('.git'), None, 42):
                    with self.subTest(other=other):
                        self.assert_refused(other)

    def test_custom_upstream_controls_every_request(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(tc, 'KIT', pathlib.Path(directory)):
            template = tc.KIT / 'templates/toolchain.json'
            template.parent.mkdir()
            for suffix in ('.git', ''):
                repo = 'https://github.com/upstream-org/pod-tool' + suffix
                template.write_text(json.dumps({'pod': {'repo': repo}}))
                self.assert_lookup(repo, 'upstream-org/pod-tool')
                self.assert_refused('https://github.com/j3w1/pod.git')

    def test_even_a_matching_malformed_pin_is_refused(self):
        for repo in ('http://github.com/org/pod', 'https://evil.example/org/pod',
                     'https://user@github.com/org/pod', 'https://github.com/-org/pod',
                     'https://github.com/org/..', 'https://github.com/org/../pod',
                     'https://github.com/org/pod?ref=main', 'https://github.com/org/pod#main',
                     'https://github.com/org/pod.git\n',
                     'https://github.com/' + 'a' * 40 + '/pod.git',
                     'https://github.com/org/' + 'b' * 101 + '.git', None, 42):
            with self.subTest(repo=repo), patch.object(tc, 'pins', return_value={'pod': {'repo': repo}}):
                self.assert_refused(repo)

    def test_owner_and_repo_length_limits_accept_exact_maximums(self):
        max_owner = 'a' * 39
        max_repo = 'b' * 100
        repo = f'https://github.com/{max_owner}/{max_repo}.git'
        with patch.object(tc, 'pins', return_value={'pod': {'repo': repo}}):
            self.assert_lookup(repo, f'{max_owner}/{max_repo}')

    def test_malformed_commit_is_refused_before_comparison(self):
        pin = tc.pins(ROOT / 'kit')['pod']
        with patch.object(mu, '_command') as command:
            for commit in (None, 'bad', 10 ** 39):
                with self.assertRaisesRegex(ValueError, 'Pod publication identity is malformed'):
                    tc.verify_pod_published(dict(pin, commit=commit))
            command.assert_not_called()


if __name__ == '__main__':
    unittest.main()
