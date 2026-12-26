"""Give up access to chosen folders, for this process and everything it starts (#1319).

Landlock is part of the Linux kernel. It needs no root and no namespace, so file owners stay as they are. A refused
access fails with "Permission denied"; names, owners and whether a path exists stay visible. It cannot be undone, and
a process under it can neither mount, nor look into processes outside it, nor move a file from another folder directly
into a parent of a refused folder (/, /usr, /etc, /var/lib, ...).

As a program: landlock.py --no-write FOLDER COMMAND... runs COMMAND, which cannot write in FOLDER.
"""
import ctypes
import os
import pathlib
import signal
import struct
import sys

#: What a computer with OS has and a hosted test machine has not.
INSTALLED = ('/usr/local/lib/ce-dev', '/etc/ce-dev', '/var/lib/ce-dev', '/var/lib/ce-dev-stage-d')

#: Set by tools/run-tests.py for everything it starts after hide_installed().
HIDDEN_ENV = 'CE_TEST_INSTALLED_HIDDEN'

EXECUTE, WRITE_FILE, READ_FILE = 1 << 0, 1 << 1, 1 << 2
REMOVE_DIR, REMOVE_FILE, MAKE_DIR, MAKE_REG, MAKE_SOCK, MAKE_FIFO, MAKE_SYM = (1 << n for n in (4, 5, 7, 8, 9, 10, 12))
REFER = 1 << 13                              # moving and linking between folders: always handled, or it is refused
READ = EXECUTE | READ_FILE
WRITE = WRITE_FILE | REMOVE_DIR | REMOVE_FILE | MAKE_DIR | MAKE_REG | MAKE_SOCK | MAKE_FIFO | MAKE_SYM
FOR_A_FILE = EXECUTE | WRITE_FILE | READ_FILE
CREATE_RULESET, ADD_RULE, RESTRICT_SELF = 444, 445, 446
PR_SET_PDEATHSIG, PR_SET_NO_NEW_PRIVS = 1, 38
_libc = ctypes.CDLL(None, use_errno=True)


def _call(number, *args):
    result = _libc.syscall(ctypes.c_long(number), *args)
    if result < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return result


def available() -> bool:
    """Whether the kernel has Landlock with the moving and linking right (its second version)."""
    try:
        return _call(CREATE_RULESET, None, ctypes.c_size_t(0), ctypes.c_uint32(1)) >= 2
    except OSError:
        return False


def refuse(rights: int, folders) -> None:
    """Refuse `rights` in `folders`. Landlock only grants, so everything beside them is granted."""
    refused = {os.path.realpath(folder) for folder in folders}
    parents = {str(parent) for folder in refused for parent in pathlib.Path(folder).parents}
    handled = struct.pack('=Q', rights | REFER)
    ruleset = _call(CREATE_RULESET, handled, ctypes.c_size_t(len(handled)), ctypes.c_uint32(0))

    def grant(path):
        if path in refused or os.path.islink(path):
            return
        if path in parents:
            for name in os.listdir(path):
                grant(os.path.join(path, name))
            return
        try:
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW)
        except FileNotFoundError:
            return                           # removed since it was listed
        try:
            allowed = rights | REFER if os.path.isdir(path) else rights & FOR_A_FILE
            _call(ADD_RULE, ctypes.c_int(ruleset), ctypes.c_int(1), struct.pack('=Qi', allowed, fd), ctypes.c_uint32(0))
        finally:
            os.close(fd)

    try:
        grant('/')
        if _libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0):
            raise OSError(ctypes.get_errno(), 'no_new_privs was refused')
        _call(RESTRICT_SELF, ctypes.c_int(ruleset), ctypes.c_uint32(0))
    finally:
        os.close(ruleset)


def end_with_parent() -> None:
    """The kernel kills this process when the thread that started it ends, so none stays behind a killed runner."""
    if _libc.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0):
        raise OSError(ctypes.get_errno(), 'the parent-death signal was refused')


def hide_installed(folders=INSTALLED) -> bool:
    """Refuse reading the installed OS files. False when none is installed; exits when Landlock is missing."""
    present = [folder for folder in folders if os.path.isdir(folder)]
    if not present:
        return False
    if not available():
        sys.exit('The tests did not start: this computer has OS installed, and its kernel lacks Landlock, which keeps '
                 'the tests from reading those files; start a kernel with landlock in its lsm= list and run them again.')
    refuse(READ, present)
    return True


if __name__ == '__main__':
    if len(sys.argv) < 4 or sys.argv[1] != '--no-write':
        sys.exit('Usage: landlock.py --no-write FOLDER COMMAND...')
    refuse(WRITE, [sys.argv[2]])
    os.execvp(sys.argv[3], sys.argv[3:])
