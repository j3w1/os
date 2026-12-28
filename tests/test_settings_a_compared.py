"""os#2 Group A compared/stored owner-name proofs (A1 board/status/projection + A2 auth_heal/orca/telegram)."""
import support

import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import om_settings as settings


class GroupAComparedTests(unittest.TestCase):
    """Proofs for compared and stored owner/user values in board, status, projection, auth_heal, orca, telegram."""

    def test_a1_board_status_projection_follow_owner_name_and_preserve_old_records(self):
        import om_admin_store as st
        from om_work import board, projection, status

        alt = dict(settings.core_snapshot(), owner_name='Alex', linux_user='alex', home='/srv/alex')
        with patch.object(settings, 'core_snapshot', return_value=alt):
            self.assertEqual(board._who('you'), ('', '', 'Alex'))
            self.assertEqual(board._who('alex'), ('', '', 'Alex'))
            self.assertEqual(board._who('J3W1'), ('', '', 'J3W1'))
            self.assertEqual(
                board._agent_wait({'role': 'coordinator', 'status': 'waiting'}, {'lane': 'you'}, False),
                'Alex card',
            )
            with self.assertRaises(board.Refused) as err:
                board.writer(None, {}, {'kind': 'owner'}, None)
            self.assertIn('Alex writes the board', str(err.exception))
            self.assertNotIn('j3w1', str(err.exception))

            with tempfile.TemporaryDirectory() as tmp:
                store = st.Store(Path(tmp))
                old_payload = {
                    'schema': board.SCHEMA,
                    'steps': [
                        {
                            'id': 'old-open',
                            'title': 'Old open step',
                            'why': 'Recorded under previous owner.',
                            'expect': 'Command exits 0.',
                            'from': 'Director',
                            'by': 'j3w1',
                            'created': '2026-11-10T01:00:00Z',
                            'status': 'open',
                            'closed': '',
                            'note': '',
                            'parts': [{'kind': 'command', 'where': 'dev', 'text': 'omctl host check'}],
                        },
                        {
                            'id': 'old-done',
                            'title': 'Old done step',
                            'why': 'Already settled under previous owner.',
                            'expect': 'Done.',
                            'from': 'Director',
                            'by': 'j3w1',
                            'created': '2026-11-09T01:00:00Z',
                            'status': 'done',
                            'closed': '2026-11-09T02:00:00Z',
                            'closed_by': 'j3w1',
                            'note': 'Completed earlier.',
                            'parts': [{'kind': 'instruction', 'text': 'Verify output.'}],
                        },
                    ],
                }
                st.write_atomic(Path(tmp) / 'board.json', st.canonical(old_payload))
                loaded_board = board.Board(store).read()
                self.assertEqual([s['id'] for s in loaded_board['steps']], ['old-open', 'old-done'])
                shown = [board._step_text(s) for s in loaded_board['steps']]
                self.assertIn('open · old-open · Old open step', shown[0])
                self.assertIn('done · old-done · Old done step', shown[1])

                settled = board.apply_owner_command_result(
                    store,
                    command_argv=['omctl', 'host', 'check'],
                    exit_status=0,
                    receipt='ok',
                    now=1_794_531_600.0,
                )
                self.assertEqual(settled['change'], 'done')
                self.assertEqual(settled['step']['by'], 'j3w1')
                self.assertEqual(settled['step']['closed_by'], 'Alex')

            def empty_read(name):
                if name == 'dev':
                    return {'state': 'ok', 'version': '4.6.156'}
                return []

            gen = status.generate(empty_read, now=1_794_531_600.0)
            self.assertIn('Needs Alex: none recorded.', gen['digest'])
            self.assertNotIn('Needs j3w1', gen['digest'])
            self.assertIn('Needs Alex:', gen['text'])
            self.assertNotIn('Needs j3w1', gen['text'])

            html_out = projection.render_overview_html({'needs_j3w1': [{'title': 'Sign off'}]})
            self.assertIn('<b>Needs Alex (1)</b>', html_out)
            self.assertNotIn('Needs j3w1', html_out)

    def test_a2_orca_auth_heal_and_telegram_results_follow_settings(self):
        import om_auth_heal as heal
        import om_orca
        import om_telegram_results as tg_res
        from omctl.model import Refused

        pw_by_uid = {
            1501: SimpleNamespace(pw_name='j3w1'),
            2000: SimpleNamespace(pw_name='alex'),
            3000: SimpleNamespace(pw_name='other'),
        }
        ordinary_ctx = {'cgroup': '0::/user.slice/user-1501.slice/session-1.scope', 'no_new_privileges': 0}

        # Default account ('j3w1') still passes owner check and preserves default refusal/hint text.
        self.enterContext(patch.object(settings, 'core_snapshot', return_value=settings.fallback_values()))
        self.assertEqual(
            heal.owner_terminal_root_refusal(),
            'Run omctl auth heal apply as j3w1, not root and not through sudo.',
        )
        self.assertEqual(tg_res.style_hint('the_owner'), 'write "j3w1", never "the owner"')
        self.assertEqual(tg_res.STYLE_HINTS['the_owner'], 'write "j3w1", never "the owner"')
        with patch('os.getuid', return_value=1501), patch('os.geteuid', return_value=1501), \
                patch('pwd.getpwuid', side_effect=lambda u: pw_by_uid[u]), \
                patch('om_context.inspect', return_value=ordinary_ctx), \
                patch('om_context.classify', return_value='ORDINARY LOGIN SESSION'), \
                patch('sys.stdin.isatty', return_value=True), patch('sys.stdout.isatty', return_value=True):
            heal.require_owner_terminal()

        # Second owner ('alex'): accepts 'alex', refuses root, 'j3w1', and 'other'; maps exact dict key in om_orca.
        alt = dict(settings.core_snapshot(), owner_name='Alex', linux_user='alex', home='/srv/alex')
        with patch.object(settings, 'core_snapshot', return_value=alt):
            self.assertEqual(
                heal.owner_terminal_root_refusal(),
                'Run omctl auth heal apply as alex, not root and not through sudo.',
            )
            with patch('os.getuid', return_value=2000), patch('os.geteuid', return_value=2000), \
                    patch('pwd.getpwuid', side_effect=lambda u: pw_by_uid[u]), \
                    patch('om_context.inspect', return_value=ordinary_ctx), \
                    patch('om_context.classify', return_value='ORDINARY LOGIN SESSION'), \
                    patch('sys.stdin.isatty', return_value=True), patch('sys.stdout.isatty', return_value=True):
                heal.require_owner_terminal()

            for bad_uid in (0, 1501, 3000):
                with self.subTest(bad_uid=bad_uid), \
                        patch('os.getuid', return_value=bad_uid), patch('os.geteuid', return_value=bad_uid), \
                        patch('pwd.getpwuid', side_effect=lambda u: pw_by_uid.get(u, SimpleNamespace(pw_name='root'))):
                    with self.assertRaises(Refused) as heal_err:
                        heal.require_owner_terminal()
                    self.assertEqual(
                        str(heal_err.exception),
                        'Run omctl auth heal apply as alex, not root and not through sudo.',
                    )
                    with self.assertRaises(Refused) as orca_err:
                        om_orca.native_mobile_pair()
                    self.assertEqual(
                        str(orca_err.exception),
                        'omctl host orca pair --mobile requires alex without sudo.',
                    )

            self.assertEqual(tg_res.style_hint('the_owner'), 'write "Alex", never "the owner"')
            self.assertEqual(tg_res.STYLE_HINTS['the_owner'], 'write "Alex", never "the owner"')
            self.assertEqual(tg_res.STYLE_HINTS.get('the_owner'), 'write "Alex", never "the owner"')
            self.assertEqual(dict(tg_res.STYLE_HINTS.items())['the_owner'], 'write "Alex", never "the owner"')
            self.assertIn('write "Alex", never "the owner"', list(tg_res.STYLE_HINTS.values()))
            buf = io.StringIO()
            tg_res._print_result_style_warnings({'style': ['the_owner']}, buf)
            self.assertIn('write "Alex", never "the owner"', buf.getvalue())
            self.assertNotIn('j3w1', buf.getvalue())


if __name__ == '__main__':
    unittest.main()
