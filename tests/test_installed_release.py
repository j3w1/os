"""The installed-release reads the release tools, Watch and the coordinator restart share.

The clean and idle checks decide whether a release-cut folder may be removed, so they run against real
temporary Git repositories. Never touches live worktrees, Pod, Orca or GitHub.
"""
from __future__ import annotations

import json
import os
import pathlib
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import support  # noqa: F401 - puts kit/lib on the path

import om_core as c
import om_installed_release as release

class InstalledReleaseTests(unittest.TestCase):
    def test_only_a_whole_release_record_is_read(self):
        good = {'version': '5.0.589', 'source_commit': 'a' * 40, 'source_tree': 'b' * 40}
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'release.json'
            path.write_text(json.dumps(good))
            self.assertEqual(release.read_installed_release(path), good)
            for bad in ({**good, 'version': '5.0'}, {**good, 'source_commit': 'main'}, {**good, 'source_tree': 'x'}, []):
                with self.subTest(bad), self.assertRaises(release.SweepRefused):
                    path.write_text(json.dumps(bad))
                    release.read_installed_release(path)

    def test_issue_references_come_from_this_version_and_repository(self):
        self.assertEqual(release.release_issue_references(
            'j3w1/os', '5.0.2', '## 5.0.2\n- One (#12)\n\n## 5.0.1\n- Old (#11)\n',
            'Release 5.0.2: more (#13), j3w1/pod#14'), {12, 13})

    def test_sweep_env_default_repo_slug_uses_github_user_not_linux_owner_or_upstream(self):
        with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'):
            env = release.SweepEnv()
            self.assertEqual(env.repo_slug, 'alex-dev/os')
            self.assertNotIn(env.repo_slug, ('alex/os', 'j3w1/os'))
            self.assertEqual(release.release_issue_references(
                env.repo_slug, '5.0.2', '## 5.0.2\n- One (#12)\n',
                'Release 5.0.2: j3w1/os#99, alex-dev/os#15'), {12, 15})

    def test_sweep_env_default_repo_slug_parity_when_names_match(self):
        with patch.object(c, 'OWNER', 'j3w1'), patch.object(c, 'GITHUB_USER', 'j3w1'):
            self.assertEqual(release.SweepEnv().repo_slug, 'j3w1/os')

    def test_expected_owner_uid_keeps_linux_owner(self):
        with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'), \
                patch.object(os, 'geteuid', return_value=0), \
                patch.object(release.pwd, 'getpwnam', return_value=SimpleNamespace(pw_uid=1234)) as pwnam:
            self.assertEqual(release._expected_owner_uid(), 1234)
        pwnam.assert_called_once_with('alex')


if __name__ == '__main__':
    unittest.main()
