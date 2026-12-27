"""Check the operator sequence that failed in the Dec 17 restart window."""
from pathlib import Path
import unittest

import support  # noqa: F401  (test isolation)


class RestartWindowPlan(unittest.TestCase):
    def test_governed_window_order(self):
        guide = (Path(__file__).resolve().parents[1] / 'docs/run/MAINTAIN.md').read_text()
        _, heading, rest = guide.partition('## Restart window plan\n')
        self.assertTrue(heading, 'missing reusable restart window plan')
        plan = rest.split('\n## ', 1)[0]
        for step in ('Wait for any active gate to finish', 'pending policy', '`restart`', '`update`',
                     '`dev.release.plan`', '`maintenance.plan_digest`',
                     '`dev.system.maintain`', '`dev.reboot`'):
            _, found, plan = plan.partition(step)
            self.assertTrue(found, f'missing or out of order: {step}')

    def test_one_stop_orca_update_and_targets(self):
        guide = (Path(__file__).resolve().parents[1] / 'docs/run/MAINTAIN.md').read_text()
        _, heading, rest = guide.partition('## Restart window plan\n')
        self.assertTrue(heading, 'missing reusable restart window plan')
        plan = rest.split('\n## ', 1)[0]
        self.assertNotIn(
            'The Orca update refuses pending policy. If settings are waiting,\n'
            '   the Director first requests `dev.orca.maintain` with action `restart`.',
            plan,
        )
        for phrase in (
            'one stop',
            '`latest`',
            '`reviewed`',
            'dev.orca.status',
            'sudo omctl host orca update apply',
            'kit/templates/toolchain.json',
        ):
            self.assertIn(phrase, plan, f'missing in Restart window plan: {phrase}')


if __name__ == '__main__':
    unittest.main()
