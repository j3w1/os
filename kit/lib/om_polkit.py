"""Polkit checks for confined processes, including processes in private PID namespaces."""
import contextlib
import ctypes
import re
import subprocess


@contextlib.contextmanager
def system_bus_name():
    """Keep our own unique system-bus name alive until polkit has resolved its credentials.

    A namespace-local PID means a different process to the host polkit daemon. The bus
    resolves this connection's actual identity instead. libsystemd is part of the base OS;
    using its bus client needs no Python package or hand-written D-Bus protocol.
    """
    lib = ctypes.CDLL('libsystemd.so.0')
    lib.sd_bus_open_system.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
    lib.sd_bus_open_system.restype = ctypes.c_int
    lib.sd_bus_get_unique_name.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_char_p)]
    lib.sd_bus_get_unique_name.restype = ctypes.c_int
    lib.sd_bus_close_unref.argtypes = [ctypes.c_void_p]
    lib.sd_bus_close_unref.restype = ctypes.c_void_p
    bus, name = ctypes.c_void_p(), ctypes.c_char_p()
    try:
        if lib.sd_bus_open_system(ctypes.byref(bus)) < 0:
            raise OSError('Cannot connect to the system bus.')
        if lib.sd_bus_get_unique_name(bus, ctypes.byref(name)) < 0 or not name.value:
            raise OSError('Cannot identify our system-bus connection.')
        unique = name.value.decode('ascii')
        if not re.fullmatch(r':[0-9]+\.[0-9]+', unique):
            raise ValueError('Invalid unique system-bus name.')
        yield unique
    finally:
        if bus.value:
            lib.sd_bus_close_unref(bus)


def unit_management_denied() -> bool:
    """Only an explicit denial or an unavailable password (pkcheck 1/2) passes."""
    try:
        with system_bus_name() as name:
            rc = subprocess.run(['/usr/bin/pkcheck', '--action-id', 'org.freedesktop.systemd1.manage-units',
                                 '--system-bus-name', name], capture_output=True, timeout=15,
                                stdin=subprocess.DEVNULL).returncode
        return rc in (1, 2)
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return False
