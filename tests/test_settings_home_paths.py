"""Tests that owner home folder paths come from settings at call time, never /home/<user> (os#2)."""
from __future__ import annotations

import copy
import pathlib
import re
import unittest
from unittest.mock import patch

import support  # noqa: F401
import om_browser_download_cap as dl_cap
import om_browser_ui.system_view as system_view
import om_settings
import om_work.status as work_status


def _second_owner() -> dict:
    snap = copy.deepcopy(om_settings.fallback_values())
    snap.update(
        machine_name='anvil',
        owner_name='Alex',
        linux_user='alex',
        github_user='alex-dev',
        home='/srv/alex',
    )
    snap['gateway']['enabled'] = True
    snap['gateway']['host'] = 'gate-1'
    return snap


def _card_row(question: str) -> dict:
    return {
        'question': question,
        'card': {'nonce': 'nonce-1', 'owner': 999999999},
        'delivery': {'retry_id': 'retry-1'},
        'source': {'observed': {}},
    }


#: Constructed /home/<name> patterns in kit/lib that indicate hardcoded owner-home assumptions.
_HOME_JOIN_RE = re.compile(
    r'''(?:pathlib\.)?Path\(\s*['"]/home['"]\s*\)\s*/'''
    r'''|['"]/home/['"]\s*\+'''
    r'''|f['"]/home/\{'''
)

#: Short site-specific allowlist for remaining /home/<name> sites tracked for follow-up PRs.
#: Keyed by (relative_path, exact_stripped_line) so adding any second site in those files fails.
_HOME_JOIN_ALLOWLIST: dict[tuple[str, str], str] = {
    ('kit/lib/om_monitor.py', "SPACE_SCAN_ROOT = pathlib.Path('/home') / c.OWNER"):
        'Pending om_monitor.py home-folder PR after PR 6 on om/settings-line.',
    ('kit/lib/om_start_ready.py', "canonical_claude_dir = pathlib.Path('/home') / c.OWNER / '.cache/om/claude-status'"):
        'Deferred until os#255 (PR #270) merges into the settings line.',
}


class HomeFolderFromSettingsTests(unittest.TestCase):
    def test_download_cap_mount_unit_uses_configured_home_at_call_time(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()):
            unit_text = dl_cap.mount_unit_text()
            shallow_text = dl_cap.mount_unit_text(mountpoint='/staging')
        self.assertIn('Where=/srv/alex/Downloads/om-browser\n', unit_text)
        self.assertIn('AssertPathIsSymbolicLink=!/srv/alex\n', unit_text)
        self.assertIn('AssertPathIsSymbolicLink=!/srv/alex/Downloads\n', unit_text)
        self.assertIn('AssertPathIsSymbolicLink=!/srv/alex\n', shallow_text)
        self.assertNotIn('/home/alex', unit_text)
        self.assertNotIn('/home/alex', shallow_text)

    def test_system_view_classify_home_bind_reads_configured_home_at_call_time(self):
        mountinfo = (
            '20 1 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n'
            '21 20 8:1 /srv/alex/dev /srv/alex/dev rw,relatime - ext4 /dev/sda1 rw\n'
        )
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()):
            kind = system_view.classify_home_bind(mountinfo)
        self.assertEqual(kind, 'part_of_root')

    def test_work_status_private_card_text_catches_configured_home_at_call_time(self):
        question = 'Check /srv/alex/worktrees/os/demo before merging?'
        row = _card_row(question)
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()):
            with self.assertRaises(ValueError):
                work_status._owner_card_title(row, {'type': 'ask'})
            with self.assertRaises(ValueError):
                work_status._owner_answer_text(row, 'Look in /srv/alex/dev/os please')
            # /home/<any name>/ stays recognised alongside the configured home.
            with self.assertRaises(ValueError):
                work_status._owner_card_title(
                    _card_row('Check /home/someone/worktrees/os/demo before merging?'),
                    {'type': 'ask'},
                )
        # Configured home is regex-escaped: a dot in the home path matches only a literal dot.
        dotted_owner = _second_owner()
        dotted_owner['home'] = '/srv/alex.1'
        with patch.object(om_settings, 'core_snapshot', return_value=dotted_owner):
            with self.assertRaises(ValueError):
                work_status._owner_answer_text(row, 'Look in /srv/alex.1/dev/os please')
            ok = work_status._owner_answer_text(row, 'Look in /srv/alexX1/dev/os please')
            self.assertEqual(ok, 'Look in /srv/alexX1/dev/os please')

    def test_default_machine_outputs_stay_byte_for_byte_identical(self):
        default_snap = om_settings.fallback_values()
        default_home = pathlib.Path(default_snap['home'])
        rel = default_home.relative_to('/home')
        with patch.object(om_settings, 'core_snapshot', return_value=default_snap):
            unit_text = dl_cap.mount_unit_text()
            own_mountinfo = (
                '20 1 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n'
                f'21 20 8:16 /{rel}/dev {default_home}/dev rw,relatime - ext4 /dev/sdb rw\n'
            )
            kind = system_view.classify_home_bind(own_mountinfo)
            with self.assertRaises(ValueError):
                work_status._owner_card_title(
                    _card_row(f'Check {default_home}/worktrees/os/demo?'),
                    {'type': 'ask'},
                )
        expected_unit = (
            '[Unit]\n'
            'Description=OM Browser 2 GB capped download staging mount (managed by omctl)\n'
            'RequiresMountsFor=/home\n'
            'After=home.mount\n'
            f'AssertPathIsSymbolicLink=!{dl_cap.IMAGE_PATH.parent}\n'
            f'AssertPathIsSymbolicLink=!{dl_cap.IMAGE_PATH}\n'
            f'AssertFileNotEmpty={dl_cap.IMAGE_PATH}\n'
            f'AssertPathIsSymbolicLink=!{default_home}\n'
            f'AssertPathIsSymbolicLink=!{default_home / "Downloads"}\n'
            f'AssertPathIsSymbolicLink=!{default_home / "Downloads/om-browser"}\n'
            f'AssertPathIsDirectory={default_home / "Downloads/om-browser"}\n'
            f'AssertDirectoryNotEmpty=!{default_home / "Downloads/om-browser"}\n'
            '\n'
            '[Mount]\n'
            f'What={dl_cap.IMAGE_PATH}\n'
            f'Where={default_home / "Downloads/om-browser"}\n'
            f'Type={dl_cap.REQUIRED_FSTYPE}\n'
            'Options=loop,rw,nodev,nosuid,noexec,nodiscard\n'
            '\n'
            '[Install]\n'
            'WantedBy=multi-user.target\n'
        )
        self.assertEqual(unit_text, expected_unit)
        self.assertEqual(kind, 'own_fs')

    def test_static_guard_rejects_new_hardcoded_home_joins_in_kit_lib(self):
        root = support.ROOT
        lib_dir = root / 'kit' / 'lib'
        remaining = dict(_HOME_JOIN_ALLOWLIST)
        unexpected: list[str] = []
        for path in sorted(lib_dir.rglob('*.py')):
            rel = path.relative_to(root).as_posix()
            for lineno, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith('#'):
                    continue
                if _HOME_JOIN_RE.search(line):
                    key = (rel, stripped)
                    if key in remaining:
                        del remaining[key]
                    else:
                        unexpected.append(f'{rel}:{lineno}: {stripped}')
        self.assertEqual(unexpected, [], f'Unexpected /home/<name> construction in kit/lib: {unexpected}')
        self.assertEqual(sorted(remaining), [], f'Remove stale entries from _HOME_JOIN_ALLOWLIST: {sorted(remaining)}')


if __name__ == '__main__':
    unittest.main()
