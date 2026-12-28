"""os#2 Group B2 proofs: decisions, owner-request CLI, and director card follow owner_name."""
import support

import unittest
from unittest.mock import patch

import om_settings as settings


class GroupB2CardsCliTests(unittest.TestCase):
    """Proofs for owner-facing text in om_decisions, om_owner_request_cli, and om_director_card."""

    def test_b2_decisions_owner_request_cli_and_director_card_follow_owner_name(self):
        import om_decisions as dec
        import om_director_card as dcard
        import om_owner_request_cli as req_cli

        default_snap = settings.fallback_values()
        self.assertEqual(dec.SHIP_REPO, 'j3w1/os')
        with patch.object(settings, 'core_snapshot', return_value=default_snap):
            self.assertIn('## Open cards for j3w1', dcard.render_card())

        alt = dict(default_snap, owner_name='Alex', linux_user='alex', home='/srv/alex')
        with patch.object(settings, 'core_snapshot', return_value=alt):
            self.assertEqual(dec.SHIP_REPO, 'j3w1/os')
            _, effect = dec.confirm_row('admin.resolve', {'op': 'op-1', 'outcome': 'done'})
            self.assertIn("on Alex's word", effect)
            self.assertNotIn('j3w1', effect)

            declined = dec.confirm_notice({
                'id': 'oq-1',
                'decision': {'capability': 'dev.reboot', 'args': {}},
                'answer': 'Decline',
                'delivery': {'retry_id': 'r-1'},
            })
            self.assertIn('Alex declined your confirmation card oq-1', declined)
            self.assertNotIn('j3w1', declined)

            self.assertIn('waits for Alex', req_cli._afk_untyped_warning())
            self.assertIn('Alex can no longer answer it', req_cli._replaced_card_note('sent'))
            self.assertNotIn('j3w1', req_cli._replaced_card_note('not_sent'))

            card = dcard.render_card(open_cards=['oq-1'], open_asks=['ask-1'])
            self.assertIn('## Open cards for Alex', card)
            self.assertIn('## Open asks to Alex', card)
            self.assertNotIn('{owner}', card)
            self.assertNotIn('j3w1', card)


if __name__ == '__main__':
    unittest.main()
