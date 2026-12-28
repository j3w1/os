"""Time limits for tests that count waiting, not a busy host (#1319).

A fixed limit on wall time also counts the time a process stands in the queue for a processor, so on a busy host it
fails tests of code that works. These limits count only the time in which nothing under test was running, ready to run
or reading a disk. Code that hangs (a deadlock, a lost wake-up, an answer that never comes) is idle and still fails
after the same number of seconds. Code that spins, in any thread or living child, fails at the processor limit.
"""
import asyncio
import contextlib
import os
import pathlib
import subprocess
import threading
import time
from collections import deque

TICK = 0.05
_HERTZ = os.sysconf('SC_CLK_TCK')


def _stat(path, *, children=True):
    """(state, processor seconds) of one /proc stat file, or None when it is gone."""
    try:
        fields = path.read_bytes().rpartition(b') ')[2].split()
        return fields[0], sum(map(int, fields[11:15 if children else 13])) / _HERTZ
    except (OSError, IndexError, ValueError):
        return None


def _threads(pid):
    try:
        return list(pathlib.Path('/proc', str(pid), 'task').iterdir())
    except OSError:
        return []


def tree(pid):
    """pid and its living descendants."""
    found, pending = [], [pid]
    while pending:
        current = pending.pop()
        found.append(current)
        for thread in _threads(current):
            try:
                pending.extend(map(int, (thread / 'children').read_text().split()))
            except OSError:
                pass  # The thread ended.
    return found


def working(pids, skip=None):
    """Whether any thread of these processes runs, waits for a processor or waits for a disk."""
    return any((stat := _stat(thread / 'stat')) is not None and stat[0] in (b'R', b'D')
               for pid in pids for thread in _threads(pid) if thread.name != str(skip))


class _Spent:
    """Processor seconds the process tree of pid used since this was made, its living children included."""

    def __init__(self, pid, skip=None):
        self.pid, self.skip = pid, skip
        self.most = 0.0
        self.other_most = 0.0
        self.start, self.other_start = self._read_pair()

    def read(self):
        stats = (_stat(pathlib.Path('/proc', str(pid), 'stat')) for pid in tree(self.pid))
        return sum(stat[1] for stat in stats if stat is not None)

    def _read_pair(self):
        total = self.read()
        own = 0.0
        if self.skip is not None:
            own_stat = _stat(pathlib.Path('/proc', str(self.pid), 'task', str(self.skip), 'stat'), children=False)
            if own_stat is not None:
                own = own_stat[1]
        return total, max(0.0, total - own)

    def seconds(self):
        # The highest reading: a child that left the tree takes its time with it, and one read may miss a child.
        total, _ = self._read_pair()
        self.most = max(self.most, total - self.start)
        return self.most

    def step(self):
        """Return (cumulative tree CPU seconds, non-negative other-work CPU progress since the last step)."""
        total, other = self._read_pair()
        self.most = max(self.most, total - self.start)
        prev_other = self.other_most
        self.other_most = max(self.other_most, other - self.other_start)
        return self.most, self.other_most - prev_other


def run(argv, *, idle, cpu=None, input=None, check=False, **options):
    """subprocess.run with captured output; TimeoutExpired after `idle` seconds in which its whole process tree only
    waited, or once that tree has used `cpu` seconds of processor time (default: the same number)."""
    process = subprocess.Popen(argv, stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
    waited, spent = 0.0, _Spent(process.pid)
    cpu_limit = idle if cpu is None else cpu
    with process:
        try:
            while True:
                try:
                    stdout, stderr = process.communicate(input, timeout=TICK)
                    break
                except subprocess.TimeoutExpired as expired:
                    input = None  # communicate keeps what it has not sent yet.
                    busy = working(tree(process.pid))
                    total_cpu, progress = spent.step()
                    if not busy:
                        waited += max(0.0, TICK - progress)
                    if waited >= idle or total_cpu >= cpu_limit:
                        raise subprocess.TimeoutExpired(argv, idle, expired.output, expired.stderr) from None
        except BaseException:
            for pid in tree(process.pid)[1:]:
                try:
                    os.kill(pid, 9)
                except ProcessLookupError:
                    pass
            process.kill()
            raise
    result = subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
    if check:
        result.check_returncode()
    return result


class _ThreadClock:
    """How long the calling thread itself waited: wall time less its processor time and its time in the queue."""

    def __init__(self):
        self.path = pathlib.Path('/proc/self/task', str(threading.get_native_id()), 'schedstat')
        self.last = self.read()

    def read(self):
        ran, queued, _ = map(int, self.path.read_text().split())
        return time.monotonic_ns(), ran + queued

    def waited(self):
        (then, busy_then), self.last = self.last, self.read()
        return max(0, self.last[0] - then - (self.last[1] - busy_then)) / 1e9


async def wait_for(awaitable, timeout, cpu=120):
    """asyncio.wait_for whose limit counts only the time in which this process and its children waited; it also ends
    once they have used `cpu` seconds of processor time."""
    own = threading.get_native_id()
    loop, clock, spent, waited = asyncio.get_running_loop(), _ThreadClock(), _Spent(os.getpid(), skip=own), 0.0
    samples = deque(maxlen=10)
    limit = None

    def tick():
        nonlocal limit, waited, timer
        alone = clock.waited()
        busy = working(tree(os.getpid()), skip=own)
        total_cpu, progress = spent.step()
        if not busy:
            waited += max(0.0, alone - progress)
        expired = waited >= timeout or total_cpu >= cpu
        samples.append((round(alone, 3), busy, round(total_cpu, 3)))
        if expired:
            limit = 'idle' if waited >= timeout else 'CPU'
            scope.reschedule(loop.time())
        else:
            timer = loop.call_later(TICK, tick)

    try:
        async with asyncio.timeout(None) as scope:
            timer = loop.call_later(TICK, tick)
            try:
                return await awaitable
            finally:
                timer.cancel()
    except TimeoutError as error:
        if scope.expired():
            error.add_note(
                f'Idle clock reached its {limit} limit. '
                f'Idle {waited:.3f}/{timeout:g} s, last sampled CPU {spent.most:.3f}/{cpu:g} s. '
                f'Recent samples (event-loop wait seconds, other work seen, cumulative CPU seconds): {list(samples)}'
            )
        raise


@contextlib.contextmanager
def asleep(loop):
    """While this holds, the clock of the running loop moves only when the loop sleeps, and by no more than the sleep it
    asked for. Deadlines of the code under test keep their numbers, but neither its own work nor a busy host uses them up;
    code that polls until its deadline still reaches it."""
    selector, now = loop._selector, loop.time()
    select = selector.select

    def sleep(timeout=None):
        nonlocal now
        began = time.monotonic()
        events = select(timeout)
        slept = time.monotonic() - began
        # A turn without a sleep moves the clock too, so that code which only yields cannot wait for ever.
        now += max(1e-6, slept if timeout is None else min(slept, timeout))
        return events

    selector.select, loop.time = sleep, lambda: now
    try:
        yield
    finally:
        del selector.select, loop.time


def when_stalled(idle, action, cpu=120):
    """Call action once, from a daemon thread, after every other thread and child only waited for `idle` seconds in
    all, or once this process and its children have used `cpu` seconds of processor time. Returns a function that ends
    the watch."""
    ended = threading.Event()

    def watch():
        own = threading.get_native_id()
        waited, spent = 0.0, _Spent(os.getpid(), skip=own)
        while not ended.wait(TICK):
            busy = working(tree(os.getpid()), skip=own)
            total_cpu, progress = spent.step()
            if not busy:
                waited += max(0.0, TICK - progress)
            if waited >= idle or total_cpu >= cpu:
                return action()

    def end():
        ended.set()
        thread.join()

    thread = threading.Thread(target=watch, name='idle-clock', daemon=True)
    thread.start()
    return end
