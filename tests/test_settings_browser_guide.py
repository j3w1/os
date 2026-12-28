"""os#2 browser_guide proof: kit/browser/guide.md renders owner and home via om_settings.render_policy_identity."""
import support

import hashlib
import unittest
from unittest.mock import patch

import om_install
import om_settings as settings
from om_browser_ctl import policy

# Byte-for-byte reference digests computed on fc6b624 under default settings.
DEFAULT_ALL_SHA256 = 'dee7f466b6477477cb957a148527c459ca4f71da6dde01a516fa80cbd33ff4a7'
DEFAULT_INDEX_SHA256 = '577a479fb5bd3f0aec374fb160784cc8def2615e247ef2082cfde644969afe4f'


class BrowserGuideSettingsTests(unittest.TestCase):
    """Proofs that browser_guide renders from settings with one shared function in om_settings."""

    def test_render_policy_identity_is_shared_between_om_settings_and_om_install(self):
        self.assertIs(om_install.render_policy_identity, settings.render_policy_identity)

    def test_browser_guide_matches_default_digest_and_renders_second_owner_preserving_upstream(self):
        raw = (support.ROOT / 'kit/browser/guide.md').read_text(encoding='utf-8')
        default_snap = settings.fallback_values()
        with patch.object(settings, 'core_snapshot', return_value=default_snap):
            all_default = policy.render_guide(raw, 'all')
            idx_default = policy.render_guide(raw, None)
            self.assertEqual(hashlib.sha256(all_default.encode('utf-8')).hexdigest(), DEFAULT_ALL_SHA256)
            self.assertEqual(hashlib.sha256(idx_default.encode('utf-8')).hexdigest(), DEFAULT_INDEX_SHA256)

        alt = dict(
            default_snap,
            owner_name='Alex',
            linux_user='alex',
            github_user='alex-dev',
            home='/srv/alex',
        )
        with patch.object(settings, 'core_snapshot', return_value=alt):
            all_alt = policy.render_guide(raw, 'all')
            idx_alt = policy.render_guide(raw, None)
            self.assertNotIn('j3w1', all_alt)
            self.assertNotIn('/home/j3w1', all_alt)
            self.assertNotIn('j3w1', idx_alt)
            self.assertIn('/srv/alex/worktrees/<project>/<task>/<extension>', all_alt)
            self.assertIn('Alex', all_alt)

            # Upstream program source URLs/slugs must stay untouched.
            sample = 'Upstream https://github.com/j3w1/os and j3w1/pod stay; j3w1 in /home/j3w1/dev changes.'
            rendered_sample = policy.render_guide(sample, 'all')
            self.assertIn('https://github.com/j3w1/os', rendered_sample)
            self.assertIn('j3w1/pod', rendered_sample)
            self.assertIn('Alex in /srv/alex/dev changes.', rendered_sample)


if __name__ == '__main__':
    unittest.main()
