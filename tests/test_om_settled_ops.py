"""Regression for a settled operation alongside a closed issue on the Dashboard."""
import support  # noqa: F401  (puts kit/lib and tests on the path)
import unittest

from test_om_ui import run_dashboard_chromium


class SettledOperationTests(unittest.TestCase):
    def test_a_settled_operation_has_a_distinct_dashboard_timeline_entry(self):
        run_dashboard_chromium(self, 'settled-operation')


if __name__ == '__main__':
    unittest.main()
