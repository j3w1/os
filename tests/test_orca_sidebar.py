"""Gone Orca entries use filesystem fixtures and complete, mocked local lists."""
from pathlib import Path
import tempfile
import unittest

import support
from ce_work import orca_sidebar


def envelope(kind, rows, *, runtime='r1'):
    return {'ok': True, '_meta': {'runtimeId': runtime}, 'result': {
        kind: rows, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
        'totalCount': len(rows), 'truncated': False}}


class SidebarTests(unittest.TestCase):
    def test_only_the_second_matching_observation_confirms_a_gone_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'present').mkdir()
            rows = [{'id': f'repo::{root / name}', 'path': str(root / name), 'hostId': 'local',
                     'instanceId': name, 'isMainWorktree': False} for name in ('present', 'gone', 'live')]
            terms = [{'worktreeId': rows[2]['id'], 'worktreePath': rows[2]['path'], 'executionHostId': 'local',
                      'handle': 'live-handle', 'incarnationId': 'live-incarnation'}]
            worktrees, terminals = envelope('worktrees', rows), envelope('terminals', terms)
            first = orca_sidebar.observe(worktrees, terminals, 'boot')
            self.assertEqual(orca_sidebar.confirmed(first, None), [])
            second = orca_sidebar.observe(worktrees, terminals, 'boot')
            self.assertEqual(orca_sidebar.confirmed(second, first), [str(root / 'gone')])
            self.assertEqual(orca_sidebar.confirmed(second, dict(first, runtime='old')), [])
            self.assertEqual(orca_sidebar.confirmed(second, dict(first, boot='old')), [])
            rows[1]['instanceId'] = 'replacement'
            replacement = orca_sidebar.observe(worktrees, terminals, 'boot')
            self.assertEqual(orca_sidebar.confirmed(replacement, second), [])
            with self.assertRaises(ValueError):
                orca_sidebar.observe(worktrees, envelope('terminals', terms, runtime='other'), 'boot')


if __name__ == "__main__":
    unittest.main()
