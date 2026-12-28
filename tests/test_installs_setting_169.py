"""Tests for os#169 B1: administrator store setting 'installs by itself'."""
import contextlib
import io
import json
import math
import os
import pathlib
import tempfile
import threading
import unittest
from unittest.mock import patch

import support  # noqa: F401
import om_admin
import om_admin_cli as acli
import om_admin_setup
import om_admin_store as st
from omctl.model import Refused

OWNER = {'kind': 'owner', 'peer': 'owner', 'session': '7', 'tty': '/dev/pts/1'}


class InstallsSettingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = pathlib.Path(self._tmp.name)
        self.store = st.Store(root=root / 'admin', anchor=root / 'anchor' / 'instance')
        self.store.init()
        self.admin = om_admin.Admin(store=self.store, registered={})

    def _run_cli(self, argv, *, root_uid=True, owner_ssh=True):
        buf = io.StringIO()
        uid_patch = patch('os.geteuid', return_value=0 if root_uid else 1000)
        if owner_ssh:
            princ_patch = patch.object(acli, 'principal', return_value=OWNER)
        else:
            princ_patch = patch.object(acli, 'principal', side_effect=Refused('Owner SSH session required.'))
        with (uid_patch, princ_patch,
              patch.object(acli, '_store', return_value=self.store),
              patch.object(acli, '_admin', return_value=self.admin),
              contextlib.redirect_stdout(buf)):
            code = acli.main(argv)
        return code, buf.getvalue()

    def test_missing_default_and_unreadable_are_off(self):
        # Missing: fresh store has no 'installs' key -> off.
        state = self.store.state()
        self.assertNotIn('installs', state)
        self.assertFalse(st.installs_on(state))
        self.assertEqual(st.installs_display(state), 'off')
        self.assertFalse(st.installs_on({'mode': 'normal', 'installs': None}))
        self.assertFalse(st.installs_on(None))
        self.assertFalse(st.installs_on([]))

        # Unreadable / malformed state.json fails closed.
        self.store.state_path.write_bytes(b'{not-json')
        with self.assertRaises(st.ControlStateError):
            self.store.state()

    def test_wrong_type_and_unknown_state_are_off(self):
        bad_values = [
            'on',
            True,
            ['on'],
            {'state': 'ON', 'since': 100, 'by': 'owner-ssh'},
            {'state': 'true', 'since': 100, 'by': 'owner-ssh'},
            {'state': 'enabled', 'since': 100, 'by': 'owner-ssh'},
            {'state': True, 'since': 100, 'by': 'owner-ssh'},
            {'state': '', 'since': 100, 'by': 'owner-ssh'},
            {'state': 'on', 'since': True, 'by': 'owner-ssh'},
            {'state': 'on', 'since': -1, 'by': 'owner-ssh'},
            {'state': 'on', 'since': float('inf'), 'by': 'owner-ssh'},
            {'state': 'on', 'since': float('nan'), 'by': 'owner-ssh'},
            {'state': 'on', 'since': '100', 'by': 'owner-ssh'},
            {'state': 'on', 'since': 100, 'by': 123},
            {'state': 'on', 'since': 100, 'by': 'owner-ssh', 'extra': 1},
        ]
        for bad in bad_values:
            with self.subTest(bad=bad):
                self.assertFalse(st.installs_on({'mode': 'normal', 'installs': bad}))
                self.assertEqual(st.installs_display({'mode': 'normal', 'installs': bad}), 'off')

        with self.assertRaises(st.StoreError):
            self.store.set_installs('enabled', by='owner-ssh')

    def test_switch_on_requires_owner_ssh_root_apply_and_normal_mode(self):
        # Non-root refused.
        with self.assertRaises(Refused):
            self._run_cli(['installs', 'on', 'apply'], root_uid=False, owner_ssh=True)

        # Plan without apply changes nothing.
        code, out = self._run_cli(['installs', 'on'], root_uid=True, owner_ssh=False)
        self.assertEqual(code, 0)
        self.assertIn('Would: turn automatic installs on', out)
        self.assertFalse(st.installs_on(self.store.state()))

        # Root without owner SSH session refused on apply.
        with self.assertRaises(Refused):
            self._run_cli(['installs', 'on', 'apply'], root_uid=True, owner_ssh=False)
        self.assertFalse(st.installs_on(self.store.state()))

        # Root WITH owner SSH session succeeds; 'by' is a fixed short proof word (no name/address/session).
        code, out = self._run_cli(['installs', 'on', 'apply'], root_uid=True, owner_ssh=True)
        self.assertEqual(code, 0)
        self.assertIn('Automatic installs on', out)
        state = self.store.state()
        self.assertTrue(st.installs_on(state))
        rec = state['installs']
        self.assertEqual(set(rec), {'state', 'since', 'by'})
        self.assertEqual(rec['state'], 'on')
        self.assertEqual(rec['by'], 'owner-ssh')
        self.assertNotIn('j3w1', rec['by'])
        self.assertNotIn('7', rec['by'])
        self.assertIsInstance(rec['since'], (int, float))
        self.assertTrue(math.isfinite(rec['since']) and rec['since'] >= 0)

    def test_switch_off_is_always_easy_even_without_ssh_or_when_stopped(self):
        self.store.set_installs('on', by='owner-ssh', now=1_700_000_000.0)
        self.store.set_mode('stopped', by='root', reason='stop')
        # Any root (no owner SSH session) can switch off even while stopped.
        code, out = self._run_cli(['installs', 'off', 'apply'], root_uid=True, owner_ssh=False)
        self.assertEqual(code, 0)
        self.assertIn('Automatic installs off', out)
        state = self.store.state()
        self.assertEqual(state['installs']['state'], 'off')
        self.assertEqual(state['installs']['by'], 'root')
        self.assertFalse(st.installs_on(state))

        # Switching on while stopped is refused.
        with self.assertRaises(Refused):
            self._run_cli(['installs', 'on', 'apply'], root_uid=True, owner_ssh=True)
        with self.assertRaises(st.StoreError):
            self.store.set_installs('on', by='owner-ssh')

    def test_stop_and_resume_preserve_setting_and_status_shows_paused_by_stop(self):
        self._run_cli(['installs', 'on', 'apply'], root_uid=True, owner_ssh=True)
        self.store.set_mode('stopped', by='root', reason='stop')
        state = self.store.state()
        self.assertFalse(st.installs_on(state))
        self.assertEqual(st.installs_display(state), 'on, paused by Stop')

        # Both root status and public status view show 'on, paused by Stop'.
        _, root_status = self._run_cli(['status'], root_uid=True)
        self.assertIn('on, paused by Stop', root_status)
        _, pub_status = self._run_cli(['status'], root_uid=False)
        self.assertIn('on, paused by Stop', pub_status)

        # After resume, installs_on is True again and status shows 'on'.
        self.store.set_mode('normal', by='owner-ssh', reason='resume')
        self.assertTrue(st.installs_on(self.store.state()))
        _, resumed_status = self._run_cli(['status'], root_uid=True)
        self.assertIn('Installs             on', resumed_status)
        self.assertNotIn('paused by Stop', resumed_status)

    def test_control_repair_resets_to_off_and_says_so_in_output(self):
        self.store.set_installs('on', by='owner-ssh', now=1_700_000_000.0)
        self.store.state_path.write_bytes(b'{corrupt')
        plan_buf = io.StringIO()
        apply_buf = io.StringIO()
        with (patch.object(om_admin_setup, 'store', return_value=self.store),
              contextlib.redirect_stdout(plan_buf)):
            self.assertEqual(om_admin_setup.run(False, registered={}), 0)
        self.assertIn('installs=off', plan_buf.getvalue())

        with (patch.object(om_admin_setup, 'store', return_value=self.store),
              contextlib.redirect_stdout(apply_buf)):
            self.assertEqual(om_admin_setup.run(True, registered={}), 0)
        self.assertIn('installs: off', apply_buf.getvalue())
        self.assertFalse(st.installs_on(self.store.state()))

    def test_older_version_store_and_witness_preserve_key_safely(self):
        # Store written by an older version (no 'installs' key) reads cleanly as off.
        raw = json.loads(self.store.state_path.read_text(encoding='utf-8'))
        raw.pop('installs', None)
        st.write_atomic(self.store.state_path, st.canonical(raw))
        self.assertFalse(st.installs_on(self.store.state()))

        # Older pub/status.json without 'installs' is read as 'off' by the public CLI status model.
        pub_path = self.store.pub / 'status.json'
        pub_path.parent.mkdir(parents=True, exist_ok=True)
        st.write_atomic(pub_path, st.canonical({'schema': st.SCHEMA, 'mode': 'normal', 'epoch': 1, 'ready': True}), mode=0o644)
        with patch.object(acli, '_store', return_value=self.store), \
                patch.object(acli.os, 'geteuid', return_value=os.getuid() or 1):
            pub_model = acli.status_model()
        self.assertEqual(pub_model['installs'], 'off')

        # After setting 'on', unrelated state updates and witness checks preserve 'installs',
        # and pub/status.json exposes only the status word (no reason, no names).
        self.store.set_installs('on', by='owner-ssh', reason='PRIVATE-REASON-NEVER-PUBLIC', now=1_700_000_000.0)
        pub_text = pub_path.read_text()
        self.assertEqual(json.loads(pub_text)['installs'], 'on')
        self.assertNotIn('PRIVATE-REASON-NEVER-PUBLIC', pub_text)
        self.assertNotIn('owner-ssh', pub_text)
        self.store.bump_epoch(by='root', reason='other-update')
        state = self.store.state()
        self.assertTrue(st.installs_on(state))
        self.assertEqual(state['installs']['state'], 'on')
        self.assertEqual(state['installs']['by'], 'owner-ssh')

    def test_two_writers_serialized_under_store_lock(self):
        errors = []

        def toggle_loop():
            try:
                for i in range(10):
                    self.store.set_installs('on' if i % 2 == 0 else 'off', by='owner-ssh', now=1_700_000_000.0 + i)
            except st.StoreError:
                pass  # Expected if stop races an 'on' write.
            except Exception as exc:
                errors.append(exc)

        def stop_writer():
            try:
                self.store.set_mode('stopped', by='root', reason='concurrent stop')
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=toggle_loop)
        t2 = threading.Thread(target=stop_writer)
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        self.assertEqual(errors, [])
        # State and witness are valid JSON, mode is stopped, and installs_on is False.
        state = self.store.state()
        self.assertEqual(state['mode'], 'stopped')
        self.assertFalse(st.installs_on(state))


if __name__ == '__main__':
    unittest.main()
