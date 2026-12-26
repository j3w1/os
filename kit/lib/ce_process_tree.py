"""End a command together with everything it started, also children that moved to a group or session of their own."""
from __future__ import annotations

import os
import pathlib
import select
import signal
import subprocess
import time
from collections import defaultdict
from typing import NamedTuple

PAGE_SIZE = os.sysconf('SC_PAGE_SIZE')
#: How long a killed tree may take to be gone, so that its folder is free again.
GONE_SECONDS = 5


class ProcStat(NamedTuple):
    pid: int
    state: bytes
    parent: int
    group: int
    start: int
    rss: int


def proc_stat(pid):
    try:
        # The command name can contain spaces and parentheses. Field 3 starts after its final ") ".
        fields = pathlib.Path('/proc', str(pid), 'stat').read_bytes().rpartition(b') ')[2].split()
        return ProcStat(pid, fields[0], int(fields[1]), int(fields[2]), int(fields[19]),
                        max(int(fields[21]), 0) * PAGE_SIZE)
    except (OSError, IndexError, ValueError):
        return None  # The process exited, is unreadable, or gave an incomplete record.


def worker_tree(root_pid, known=()):
    """Snapshot descendants, previously seen children and every member of a group that one of them leads."""
    children = defaultdict(list)
    groups = defaultdict(list)
    processes = {}
    pending = [root_pid]
    with os.scandir('/proc') as entries:
        for entry in entries:
            if not entry.name.isdecimal():
                continue
            process = proc_stat(int(entry.name))
            if process is None:
                continue
            processes[process.pid] = process
            children[process.parent].append(process.pid)
            groups[process.group].append(process.pid)
    for process in known:
        current = processes.get(process.pid)
        if current is not None and current.start == process.start:
            pending.append(process.pid)
    seen = set()
    while pending:
        pid = pending.pop()
        if pid not in seen:
            seen.add(pid)
            pending.extend(children[pid])
            pending.extend(groups[pid])  # Also a member whose own parent has already exited.
    return [processes[pid] for pid in seen if pid in processes]


def signal_worker_group(pid, sig):
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass  # The group exited between sampling and the signal.


def signal_process(fd, sig):
    try:
        signal.pidfd_send_signal(fd, sig)
    except (ProcessLookupError, PermissionError):
        pass  # It is gone, or it belongs to another user; go on with the others.


def pin_process(process):
    try:
        fd = os.pidfd_open(process.pid)
    except ProcessLookupError:
        return None
    current = proc_stat(process.pid)
    if current is not None and current.start == process.start:
        return fd
    os.close(fd)
    return None


def kill_worker_tree(root_pid, known):
    """Freeze the unreaped worker's group, then pin and stop descendants that may have left it."""
    held = {}
    try:
        signal_worker_group(root_pid, signal.SIGSTOP)
        deadline = time.monotonic() + 0.15
        while True:
            known = worker_tree(root_pid, known)
            running = [p for p in known if p.state not in (b'T', b't', b'Z', b'X')]
            for process in known:
                identity = (process.pid, process.start)
                if process.pid == root_pid or identity in held or process.state in (b'Z', b'X'):
                    continue
                fd = pin_process(process)
                if fd is not None:
                    held[identity] = fd
                    signal_process(fd, signal.SIGSTOP)
            # Rescan while the stop signals take effect so a child forked before a stop is included.
            if not running or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
    finally:
        signal_worker_group(root_pid, signal.SIGKILL)
        for fd in held.values():
            signal_process(fd, signal.SIGKILL)
        deadline = time.monotonic() + GONE_SECONDS
        for fd in held.values():
            ended = select.poll()  # A process descriptor becomes readable when its process has ended.
            ended.register(fd, select.POLLIN)
            ended.poll(max(0, deadline - time.monotonic()) * 1000)
            os.close(fd)


def run(args, *, timeout, **kw):
    """`subprocess.run` for a command that starts others: its time limit, or Ctrl-C, ends them all.

    `subprocess.run` kills only the command itself; the test workers of tests/run.sh then ran on without it (#1340).
    The command stays in the caller's group, so a closed terminal still reaches the command itself.
    """
    with subprocess.Popen(args, **kw) as process:
        try:
            process.wait(timeout=timeout)
        except BaseException:
            if process.returncode is None:
                process.send_signal(signal.SIGSTOP)
                try:
                    if process.returncode is None:  # send_signal notices a command that ended just now.
                        kill_worker_tree(process.pid, ())
                finally:
                    process.kill()
            raise
    return subprocess.CompletedProcess(args, process.returncode)
