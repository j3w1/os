"""What remains of the lead task adapter: the never-a-coordinator rule. Mocked; no host, Pod or root commands."""
import unittest

import support  # noqa: F401  (puts kit/lib on the path)
import om_lead_tasks as lead


class ExcludedFamilyTests(unittest.TestCase):
    def test_the_excluded_families_are_exact(self):
        for agent, model in (('claude', 'claude-haiku-5-5'), ('claude', 'gpt-6-luna'),
                             ('claude', 'gpt-6.2-sol'), ('codex', 'claude-opus-5-5'),
                             ('codex', 'claude-haiku-5-5'), ('codex', 'gpt-6-luna'), ('hermes', 'gpt-6.2-sol')):
            self.assertTrue(lead.excluded(agent, model), (agent, model))
        for agent, model in (('claude', 'claude-opus-5-5'), ('claude', 'claude-fable-5-2'),
                             ('claude', 'claude-sonnet-5-5')):
            self.assertFalse(lead.excluded(agent, model), (agent, model))
        for model in ('gpt-6.1-sol', 'gpt-6.2-astra', 'lunar-1'):
            self.assertFalse(lead.excluded('codex', model), model)


if __name__ == '__main__':
    unittest.main()
