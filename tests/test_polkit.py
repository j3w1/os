"""Mocked D-Bus and polkit checks: no system bus or service is contacted."""
import contextlib
import ctypes
import subprocess
import unittest
from unittest.mock import Mock, patch

import support  # noqa: F401
import ce_polkit as polkit


class PolkitTests(unittest.TestCase):
    def library(self, *, open_rc=0, name_rc=0, name=b':1.73'):
        lib = Mock()
        def open_bus(pointer):
            pointer._obj.value = 42
            return open_rc
        def get_name(bus, pointer):
            self.assertEqual(bus.value, 42)
            pointer._obj.value = name
            return name_rc
        lib.sd_bus_open_system.side_effect = open_bus
        lib.sd_bus_get_unique_name.side_effect = get_name
        return lib

    def test_private_pid_is_never_sent_to_host_polkit_and_connection_stays_live(self):
        lib = self.library()
        def check(argv, **kw):
            lib.sd_bus_close_unref.assert_not_called()
            self.assertEqual(argv, ['/usr/bin/pkcheck', '--action-id', 'org.freedesktop.systemd1.manage-units',
                                    '--system-bus-name', ':1.73'])
            self.assertEqual(kw['stdin'], subprocess.DEVNULL)
            self.assertEqual(kw['timeout'], 15)
            return subprocess.CompletedProcess(argv, 1)
        with patch.object(polkit.ctypes, 'CDLL', return_value=lib), \
             patch.object(polkit.subprocess, 'run', side_effect=check), \
             patch('os.getpid', return_value=1):
            self.assertTrue(polkit.unit_management_denied())
        lib.sd_bus_close_unref.assert_called_once()
        self.assertEqual(lib.sd_bus_open_system.argtypes, [ctypes.POINTER(ctypes.c_void_p)])

    def test_authorized_or_inconclusive_results_fail_and_only_explicit_denials_pass(self):
        for rc in (0, 1, 2, 3, 4, 126, 127, -9):
            with self.subTest(rc), patch.object(polkit, 'system_bus_name', return_value=contextlib.nullcontext(':1.73')), \
                 patch.object(polkit.subprocess, 'run', return_value=subprocess.CompletedProcess([], rc)):
                self.assertIs(polkit.unit_management_denied(), rc in (1, 2))

    def test_bus_or_subject_errors_never_run_pkcheck_and_close_the_connection(self):
        for params in ({'open_rc': -13}, {'name_rc': -5}, {'name': None}, {'name': b'org.example.Other'},
                       {'name': b':1.73;command'}, {'name': b'\xff'}):
            with self.subTest(params):
                lib = self.library(**params)
                with patch.object(polkit.ctypes, 'CDLL', return_value=lib), patch.object(polkit.subprocess, 'run') as run:
                    self.assertFalse(polkit.unit_management_denied())
                run.assert_not_called()
                lib.sd_bus_close_unref.assert_called_once()

    def test_missing_library_symbol_binary_and_timeout_fail_closed(self):
        with patch.object(polkit.ctypes, 'CDLL', side_effect=OSError('missing')):
            self.assertFalse(polkit.unit_management_denied())
        with patch.object(polkit.ctypes, 'CDLL', return_value=object()):
            self.assertFalse(polkit.unit_management_denied())
        for error in (FileNotFoundError('pkcheck'), subprocess.TimeoutExpired('pkcheck', 15)):
            lib = self.library()
            with self.subTest(error), patch.object(polkit.ctypes, 'CDLL', return_value=lib), \
                 patch.object(polkit.subprocess, 'run', side_effect=error):
                self.assertFalse(polkit.unit_management_denied())
            lib.sd_bus_close_unref.assert_called_once()


if __name__ == '__main__':
    unittest.main()
