"""Inspect installed versions and refuse publication before any side effect."""
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import support  # noqa: F401
import ce_core
import ce_machine_update as mu
import ce_pins
import ce_process_tree
import ce_toolchain as tc
from ce_dev import model

TOOLCHAIN = {'schema_version': 1, 'validated_source_date': '2026-09-23', 'node_major': 24,
             'pnpm': '12.6.0', 'claude': '2.1.280', 'junie_build': '3419.7', 'agy': '1.5.14', 'orca': 'v1.4.209',
             'oh_my_zsh': {'repo': 'https://github.com/ohmyzsh/ohmyzsh.git', 'commit': 'c' * 40},
             'npm_packages': {'pnpm': '12.6.0', '@openai/codex': '0.156.1', 'vercel': '59.25.4'},
             'note': 'reviewed'}


class ReviewedToolchainTests(unittest.TestCase):
    def test_node_and_hermes_use_an_integer_major_and_an_atomic_release_pin(self):
        hermes = {
            'repo': 'https://github.com/NousResearch/hermes-agent.git',
            'tag': 'v0.23.6',
            'commit': 'a6d60eda2aa6d0bf59189a79647ca8e35600a141',
            'version': '0.23.6',
            'python': '3.14.8',
        }
        previous = dict(hermes, tag='v0.22.2', version='0.22.2', commit='d923a5eb487a17c0a68801bba9ef0f56c81040a8')
        reviewed = dict(TOOLCHAIN, hermes=previous)
        observed = {name: str(value) for _, name, value in tc.pin_entries(reviewed)}
        observed.update(node='26', hermes=hermes['tag'] + '+' + hermes['commit'])
        with patch.object(tc, 'observations', return_value={name: {'value': value} for name, value in observed.items()}), \
                patch('ce_hermes_update.installed_pin', return_value=hermes):
            _, newer, older, errors = tc.inspect_pins(reviewed)
        self.assertEqual((older, errors), ([], []))
        self.assertEqual(newer, [
            {'path': ['node_major'], 'reviewed': 24, 'candidate': 26},
            {'path': ['hermes'], 'reviewed': previous, 'candidate': hermes},
        ])
        self.assertEqual(mu.with_pins(reviewed, newer), dict(TOOLCHAIN, node_major=26, hermes=hermes))


class PinsTests(unittest.TestCase):
    def test_main_refuses_before_fetch_or_write(self):
        # Catch commands and file changes even through aliases or short-lived files.
        probe = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'probe'
        attempted = []
        guarding = True

        def guard(event, args):
            if not guarding:
                return
            if event == 'open':
                if not args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                    return
            elif not event.startswith(('subprocess.', 'os.', 'shutil.')):
                return
            attempted.append(event)
            raise AssertionError(event)

        sys.addaudithook(guard)
        try:
            with self.assertRaisesRegex(AssertionError, '^open$'):
                probe.write_bytes(b'probe')
            attempted.clear()
            # Writes to an already-open descriptor do not emit an open event.
            with (patch.object(os, 'write', side_effect=AssertionError('os.write')),
                  patch.object(os, 'writev', side_effect=AssertionError('os.writev')),
                  patch.object(os, 'pwrite', side_effect=AssertionError('os.pwrite')),
                  self.assertRaises(model.Refused) as caught):
                ce_pins.main([])
        finally:
            guarding = False
        self.assertEqual(attempted, [])
        self.assertEqual(str(caught.exception), ce_pins.PINS_UNAVAILABLE)


class ProcessTreeTests(unittest.TestCase):
    def test_a_process_whose_parent_has_exited_ends_with_its_group(self):
        """A group's leader is in the tree; its member's own parent is gone, so only the group leads to it."""
        pid = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'orphan'
        script = f"setsid bash -c 'bash -c \"sleep 300 & echo \\$! >{pid}.new; mv {pid}.new {pid}\"; sleep 300' & wait"

        class AtLimit(subprocess.Popen):
            def wait(self, timeout=None):
                if timeout is not None:
                    deadline = time.monotonic() + 60
                    while not pid.exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    raise subprocess.TimeoutExpired(self.args, timeout)
                return super().wait()

        with patch.object(ce_process_tree.subprocess, 'Popen', AtLimit), self.assertRaises(subprocess.TimeoutExpired):
            ce_core.run(['bash', '-c', script], timeout=60, whole_tree=True)
        orphan = int(pid.read_text())
        state = ce_process_tree.proc_stat(orphan)
        if state is not None and state.state != b'Z':
            os.kill(orphan, signal.SIGKILL)
            self.fail('the orphan went on after the time limit')


if __name__ == '__main__':
    unittest.main()
