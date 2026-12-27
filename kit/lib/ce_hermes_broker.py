"""CE's Concierge broker and the fixed installed front adapters it shares with typed callers.

Socket-activated per connection (ce-hermes-broker@.service), it reads one bounded JSON
request and answers with one JSON object. It is the only way the ce-hermes account reaches
anything of the owner's:

- Authorization comes from the peer, never from arguments: SO_PEERCRED must be ce-hermes, and
  the peer's cgroup must be ce-hermes.service (the gateway, Telegram) or an owner-launched
  ce-hermes-chat-HEX unit, whose (project, task) scope root recorded when the owner started it.
- Nothing runs as j3w1 outside a transient unit with fixed confinement. There is no runuser,
  and git always runs with GIT_DIR taken from the broker's own ledger and configuration,
  hooks and fsmonitor switched off, so a task cannot plant code the next git run executes.
- No action publishes, pushes, opens a pull request, merges, deploys or deletes.
- A refusal is an answer: the process exits 0, so refusals never fill failed-units.

Public Hermes requests are limited to handover, explanation and record reads.
The scheduled OS shim can trigger the fixed owner digest in its due slot.
Legacy task/probe helpers remain internal integrations; dispatch never exposes
them. Typed native callers reuse run_admitted after their own bound admission.
"""
from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
import fcntl
import json
import math
import os
import pathlib
import re
import shlex
import socket
import struct
import subprocess
import time
import sys
import uuid

import ce_core
import ce_hermes_paths as hp
from ce_settings import INVENTED_VALUES
from ce_core import HOME, INSTALLED, SLUG, REPO, env_values, iso_now, pod_bin

OWNER = 'j3w1'
TASK_TIMEOUT = 900
OWNER_UNIT_COLLECTION_SECONDS = 60


def _digest_id(key):
    value = ce_core._DEPLOY['telegram'][key]
    return '' if value in INVENTED_VALUES else value


OM_DIGEST_JOB = _digest_id('digest_job')
OM_PREVIOUS_DIGEST_JOB = _digest_id('previous_digest_job')
OM_DIGEST_NAME = 'OS OM 09:00'
OM_DIGEST_SCRIPT = 'ce-om-digest.py'


class Refusal(Exception):
    def __init__(self, code, message, *, conflict=None):
        super().__init__(message)
        self.code = code
        self.conflict = conflict


# ---------- who is asking ----------

def peer(sock) -> tuple[int, int, int]:
    pid, uid, gid = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
    return pid, uid, gid


def unit_of(pid: int, proc=pathlib.Path('/proc')) -> str:
    """The systemd unit a process belongs to, only when it sits directly in ce-hermes.slice."""
    for line in (proc / str(pid) / 'cgroup').read_text().splitlines():
        if line.startswith('0::'):
            path = line[3:]
            if path.startswith(hp.CGROUP_PREFIX) and '/' not in path[len(hp.CGROUP_PREFIX):]:
                return path[len(hp.CGROUP_PREFIX):]
            raise Refusal('caller', 'The caller is not the Hermes gateway or an owner-launched chat.')
    raise Refusal('caller', 'The caller cgroup cannot be read.')


def unit_scope(unit: str, show=None) -> tuple[str, str] | None:
    """The (project, task) root set on an owner-launched chat unit; read from PID1, never the caller."""
    show = show or (lambda args: subprocess.run(args, capture_output=True, text=True, timeout=20))
    p = show(['systemctl', 'show', unit, '-p', 'User', '-p', 'Environment', '-p', 'ActiveState'])
    props = dict(line.split('=', 1) for line in p.stdout.splitlines() if '=' in line)
    if props.get('User') != hp.USER or props.get('ActiveState') != 'active':
        raise Refusal('caller', 'The chat unit is not a live ce-hermes chat.')
    for item in props.get('Environment', '').split():
        if item.startswith('CE_HERMES_SCOPE='):
            project, _, task = item.split('=', 1)[1].partition('/')
            return project, task
    return None


def caller(pid: int, uid: int, hermes_uid: int, show=None) -> dict:
    if uid != hermes_uid:
        raise Refusal('caller', 'Only the ce-hermes account may use this broker.')
    unit = unit_of(pid)
    if unit == hp.UNIT:
        return {'kind': 'gateway', 'unit': unit, 'scope': None}
    if hp.CHAT_UNIT.fullmatch(unit):
        return {'kind': 'chat', 'unit': unit, 'scope': unit_scope(unit, show)}
    if hp.INVESTIGATE_UNIT.fullmatch(unit):
        return {'kind': 'investigation', 'unit': unit, 'scope': None}
    raise Refusal('caller', 'The caller is not the Hermes gateway or an owner-launched chat.')


def authorize(who: dict, action: str, req: dict, settings: dict, repos) -> None:
    """Raise a Refusal with an actionable explanation; a missing scope never widens access."""
    if action not in hp.ACTIONS:
        raise Refusal('unknown_action', 'Unknown action ' + repr(action) + '; the broker has a fixed table.')
    if who['kind'] == 'investigation' and not action.startswith('observe.'):
        raise Refusal('observe_only', 'A monitor investigation observes only; ' + action + ' is not an observation.')
    if action.startswith('observe.'):
        if 'project' in req:
            _project(req, repos)
        return
    project = _project(req, repos)
    task = _task(req)
    if who['kind'] == 'chat' and who['scope'] is not None and who['scope'] != (project, task):
        # A chat the owner opened for one task works in that task: the owner chose its scope at launch.
        verb = SCOPE_VERBS.get(action, 'Working in')
        raise Refusal('scope', verb + ' ' + project + '/' + task + ' is outside this chat, which was opened for '
                      + '/'.join(who['scope']) + '. Open another chat for it, or ask from Telegram.')


#: What a refused task action was about to do, so a read is never reported as an edit (D5).
SCOPE_VERBS = {'task.ensure': 'Opening the task', 'task.run': 'Running commands in', 'task.read_file': 'Reading files in',
               'task.write_file': 'Editing', 'task.git_commit': 'Committing in'}


def _project(req, repos) -> str:
    project = req.get('project')
    if not isinstance(project, str) or not REPO.fullmatch(project) or project not in repos:
        raise Refusal('project', 'project must name a registered OS project (see observe_projects).')
    return project


def _task(req) -> str:
    task = req.get('task')
    if not isinstance(task, str) or not SLUG.fullmatch(task):
        raise Refusal('task', 'task must be a short slug: lowercase letters, digits and hyphens.')
    if task.startswith('pod-coord-'):
        raise Refusal('coordinator_worktree', 'pod-coord-* is reserved for Pod coordinators; Hermes task actions '
                      'never create, adopt or edit those worktrees.')
    return task


# ---------- running as the owner, always inside a unit ----------

# Fixed code in the existing runner, executed as the confined owner, not a new launcher file.
# ExecCondition runs before PTY preparation: an expired queued unit must execute no native read.
READ_CONDITION = 'import sys,time;sys.exit(255 if time.monotonic_ns()>=int(sys.argv[1]) else 0)'
READ_COMMAND = (
    'import subprocess,sys,time;'
    'now=time.monotonic_ns();end=min(int(sys.argv[1]),now+int(float(sys.argv[2])*1000000000));'
    'sys.exit(124) if end<=now else None;'
    'p=subprocess.run(["/usr/bin/timeout","--signal=KILL","--",str((end-now)/1000000000),*sys.argv[4:]]);'
    'status=str(p.returncode) if p.returncode>=0 and time.monotonic_ns()<end else "expired";'
    'print("\\nce-read-complete:"+sys.argv[3]+":"+status,file=sys.stderr,flush=True);'
    'sys.exit(0)')


class ReadCleanupUnknown(Refusal):
    def __init__(self, unit):
        self.unit = unit
        super().__init__('read_cleanup_unknown', 'The bounded observation ' + unit +
                         ' could not be confirmed stopped; inspect only that unit before any startup effect.')


class TaskCleanupUnknown(Refusal):
    def __init__(self, unit):
        self.unit = unit
        super().__init__('task_cleanup_unknown', 'The bounded task ' + unit +
                         ' could not be confirmed stopped; preserve intent and reconcile before retrying.')


def stop_bounded_read(unit, remaining):
    """Cancel only this runner's queued/active observation, reserving time inside its caller budget."""
    if not re.fullmatch(re.escape(hp.PREFIX['observe']) + r'[0-9a-f]{12}', unit) or remaining < 0.001:
        raise ReadCleanupUnknown(unit)
    try:
        p = subprocess.run(['/usr/bin/systemctl', 'stop', '--', unit + '.service'],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=remaining,
                           env={'PATH': ROOT_PATH, 'LANG': 'C', 'LC_ALL': 'C'})
    except (OSError, subprocess.TimeoutExpired):
        raise ReadCleanupUnknown(unit) from None
    if p.returncode != 0:
        raise ReadCleanupUnknown(unit)


def stop_bounded_task(unit, timeout=5, *, deadline_ns=None, boot_id=None):
    """Synchronously stop a timed-out deadline task unit so callers reconcile only after termination.

    When `systemctl stop` fails because the transient unit does not exist (`LoadState=not-found`,
    e.g., crash before launch or already removed by `--collect`), recovery succeeds only once the
    recorded `boot_id` differs from the current boot or `time.monotonic_ns() >= deadline_ns`
    (so `ExecCondition` guarantees a delayed launch can no longer run).
    """
    if not re.fullmatch(re.escape(hp.PREFIX['task']) + r'[0-9a-f]{12}', unit) or timeout < 0.001:
        raise TaskCleanupUnknown(unit)
    if isinstance(boot_id, str) and boot_id:
        from ce_core import boot_id as current_boot_id
        current = current_boot_id()
        if current and current != boot_id:
            return
    env = {'PATH': ROOT_PATH, 'LANG': 'C', 'LC_ALL': 'C'}
    try:
        p = subprocess.run(['/usr/bin/systemctl', 'stop', '--', unit + '.service'],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired):
        raise TaskCleanupUnknown(unit) from None
    if p.returncode == 0:
        return
    if type(deadline_ns) is int and 0 < deadline_ns < 2**63 and time.monotonic_ns() >= deadline_ns:
        try:
            show = subprocess.run(['/usr/bin/systemctl', 'show', '--property=LoadState', '--value',
                                   '--', unit + '.service'],
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, env=env)
        except (OSError, subprocess.TimeoutExpired):
            raise TaskCleanupUnknown(unit) from None
        if show.returncode == 0 and show.stdout.strip() == 'not-found':
            return
    raise TaskCleanupUnknown(unit)


_REQUIRE_RESULT_SUMMARY = contextvars.ContextVar('ce_hermes_broker_require_result_summary', default=False)


def _unit_request(argv, timeout, started, unit, resolved, environment, *, cwd, bounded_read, task_deadline_ns=None,
                  require_result_summary=False):
    """The systemd-run words for one unit: every timer and the absolute read end come from (timeout, started)."""
    stop = read_deadline = None
    # --expand-environment=no: PID1 must not rewrite $ in words the broker passes (prompts, scripts).
    # Result-summary reads omit --quiet so systemd-run prints the final post-teardown Result table.
    args = ['systemd-run', *(() if require_result_summary else ('--quiet',)), '--wait', '--collect', '--pipe',
            '--expand-environment=no', '--unit=' + unit,
            '--uid=' + OWNER, '--gid=' + OWNER, '--slice=ce-workloads.slice', '--service-type=exec',
            '--property=RuntimeMaxSec=' + (format(timeout, '.6f') if bounded_read else str(timeout + 30))]
    if bounded_read:
        # v262 advertises JobTimeoutSec but rejects its transient setter. Relative activation
        # limits cannot cover queue time; both guards carry this caller's absolute deadline.
        stop = min(1, timeout / 3)
        phase = (timeout - stop) / 2
        # Round down to systemd's microseconds; rounding up could exceed a fractional remainder.
        phase_text = format(int(phase * 1_000_000) / 1_000_000, '.6f')
        stop_text = format(int(stop * 500_000) / 1_000_000, '.6f')
        read_deadline = str(int((started + timeout - stop) * 1_000_000_000))
        args[-1] = '--property=RuntimeMaxSec=' + phase_text
        args += ['--property=TimeoutStartSec=' + phase_text,
                 '--property=TimeoutStopSec=' + stop_text,
                 '--property=TimeoutStopFailureMode=kill', '--property=KillMode=control-group',
                 '--property=SendSIGKILL=yes',
                 '--property=ExecCondition=' + shlex.join(['/usr/bin/python3', '-I', '-c', READ_CONDITION, read_deadline])]
        argv = ['/usr/bin/python3', '-I', '-c', READ_COMMAND, read_deadline, phase_text, unit, *argv]
    elif task_deadline_ns is not None:
        phase_text = format(int(timeout * 1_000_000) / 1_000_000, '.6f')
        stop_text = format(max(1, int(min(1, timeout / 3) * 500_000)) / 1_000_000, '.6f')
        args[-1] = '--property=RuntimeMaxSec=' + phase_text
        args += ['--property=TimeoutStartSec=' + phase_text,
                 '--property=TimeoutStopSec=' + stop_text,
                 '--property=TimeoutStopFailureMode=kill', '--property=KillMode=control-group',
                 '--property=KillSignal=SIGKILL', '--property=SendSIGKILL=yes',
                 '--property=ExecCondition=' + shlex.join(
                     ['/usr/bin/python3', '-I', '-c', READ_CONDITION, str(task_deadline_ns)])]
    if cwd:
        args.append('--working-directory=' + str(cwd))
    for prop in resolved:
        args.append('--property=' + prop)
    for key, value in environment:
        args.append('--setenv=' + key + '=' + value)
    return args, argv, stop, read_deadline


def owner_unit(argv, props, env=None, *, stdin=None, timeout=300, kind='observe', cwd=None, bounded_read=False,
               task_deadline_ns=None, unit=None, read_deadline_monotonic=None, require_result_summary=False):
    require_result_summary = bool(require_result_summary or (bounded_read and _REQUIRE_RESULT_SUMMARY.get()))
    """(rc, stdout, stderr) of argv as j3w1 in a transient confined unit.

    A discovery read can spend only its remaining deadline, including caller/startup time.
    The ordinary lifecycle path keeps its existing runtime and collection grace.
    `task_deadline_ns` is best-effort cgroup termination (ExecCondition, RuntimeMaxSec,
    TimeoutStartSec, KillMode=control-group, KillSignal=SIGKILL, SendSIGKILL=yes,
    TimeoutStopSec): no userspace timer, PID 1 included, can guarantee no effect after the
    deadline. On subprocess timeout, `owner_unit` synchronously stops the unit (raising
    TaskCleanupUnknown if termination cannot be confirmed) so callers reconcile only after
    the unit is dead or preserve uncertainty when cleanup is unknown. Every mutating caller
    must fence at the mutation boundary or reconcile an unknown in-flight result:
    - ce_monitor._watch_delivery_pressure computes a read-only proposal and fences the write
      at commit_watch_pressure(..., deadline_ns=...).
    - ce_orca_maintenance.pod_models writes an intent receipt before the unit and reconciles
      via _pod_holds() readback after confirmed stop, or preserves the intent receipt and
      uncertainty on task_cleanup_unknown.
    """
    if bounded_read and (kind != 'observe' or type(timeout) not in (int, float) or not 0.001 <= timeout <= 300):
        raise Refusal('observe_timeout', 'Strict timeouts need an observation and a finite 0.001..300 second budget.')
    if task_deadline_ns is not None:
        if (kind != 'task' or bounded_read or type(task_deadline_ns) is not int or not 0 < task_deadline_ns < 2**63
                or type(timeout) not in (float, int) or not .001 <= timeout <= 300):
            raise Refusal('admission_budget', 'A task deadline must be an absolute monotonic nanosecond integer.')
        now_ns = time.monotonic_ns()
        task_deadline_ns = min(task_deadline_ns, now_ns + int(timeout * 1_000_000_000))
        timeout = (task_deadline_ns - now_ns) / 1_000_000_000
        if timeout < .001:
            raise subprocess.TimeoutExpired('owner task', timeout)
    diagnostic_started = time.monotonic_ns()
    pod_timeout = None
    prefix = pod_command('admission', '--batch')
    if bounded_read and list(argv[:len(prefix)]) == prefix:
        tail = argv[len(prefix):]
        try:
            requested = float(tail[tail.index('--timeout') + 1])
            if math.isfinite(requested) and 0 < requested <= 30:
                pod_timeout = requested
        except (ValueError, IndexError, TypeError):
            pass
    started = time.monotonic()
    effective_timeout = timeout
    if bounded_read and read_deadline_monotonic is not None:
        if type(read_deadline_monotonic) not in (int, float) or not math.isfinite(read_deadline_monotonic):
            raise Refusal('observe_timeout', 'Strict timeouts need a finite monotonic deadline.')
        effective_timeout = min(timeout, read_deadline_monotonic - started)
        if effective_timeout < 0.001:
            raise subprocess.TimeoutExpired(unit or 'bounded observation', timeout)
    if unit is not None:
        if not isinstance(unit, str) or not re.fullmatch(re.escape(hp.PREFIX[kind]) + r'[0-9a-f]{12}', unit):
            raise Refusal('unit', 'An explicit owner unit name must match its fixed kind prefix.')
    else:
        unit = hp.PREFIX[kind] + uuid.uuid4().hex[:12]
    # A transient unit gets the literal name: systemd expands %n only in unit files.
    from ce_owner_pts import resolve_properties
    resolved = list(resolve_properties(props, unit))
    environment = list((env or env_values()).items())
    args, argv, stop, read_deadline = _unit_request(argv, effective_timeout, started, unit, resolved, environment, cwd=cwd,
                                                    bounded_read=bounded_read, task_deadline_ns=task_deadline_ns,
                                                    require_result_summary=require_result_summary)
    # Always a pipe: the broker's own stdin is the connection to Hermes, never the unit's.
    remaining = effective_timeout - stop - (time.monotonic() - started) if bounded_read else timeout + OWNER_UNIT_COLLECTION_SECONDS
    if bounded_read and read_deadline_monotonic is not None:
        remaining = min(remaining, read_deadline_monotonic - stop - time.monotonic())
    if task_deadline_ns is not None:
        remaining = (task_deadline_ns - time.monotonic_ns()) / 1_000_000_000
    if (bounded_read or task_deadline_ns is not None) and remaining < 0.001:
        raise subprocess.TimeoutExpired(unit, timeout)
    diagnostic_rc, diagnostic_timeout = None, False
    try:
        p = subprocess.run(args + ['--', *argv], input=stdin if stdin is not None else b'', capture_output=True,
                           timeout=remaining)
        diagnostic_rc = p.returncode
    except subprocess.TimeoutExpired:
        diagnostic_timeout = True
        if bounded_read:
            cleanup_budget = effective_timeout - (time.monotonic() - started)
            if read_deadline_monotonic is not None:
                cleanup_budget = min(cleanup_budget, read_deadline_monotonic - time.monotonic())
            stop_bounded_read(unit, cleanup_budget)
            raise subprocess.TimeoutExpired(unit, timeout) from None
        if task_deadline_ns is not None:
            stop_bounded_task(unit)
            raise subprocess.TimeoutExpired(unit, timeout) from None
        raise
    finally:
        if pod_timeout is not None:
            from ce_admin_store import admission_diagnostic
            finished = time.monotonic_ns()
            # PID1 already journals this exact unit's activation/exit. The id
            # joins those native timestamps without another service read here.
            admission_diagnostic('unit_wrapper', unit=unit, start_ns=diagnostic_started,
                end_ns=finished, elapsed_s=(finished - diagnostic_started) / 1_000_000_000,
                pod_timeout_s=pod_timeout, transport_returncode=diagnostic_rc,
                transport_timed_out=diagnostic_timeout)
    # Reject even a valid late marker/output: a lingering PID1 fallback is never a source of usable facts.
    if bounded_read and time.monotonic() >= min(
            started + effective_timeout,
            read_deadline_monotonic if read_deadline_monotonic is not None else float('inf')):
        raise subprocess.TimeoutExpired(unit, timeout)
    if task_deadline_ns is not None and time.monotonic_ns() >= task_deadline_ns:
        raise subprocess.TimeoutExpired(unit, timeout)
    if bounded_read:
        # A tool may print valid JSON then hang. Only natural completion of the guarded read
        # and its unit can supply a usable reply; timeout/activation/teardown failure cannot.
        prefix = ('\nce-read-complete:' + unit + ':').encode()
        before, marker, after = p.stderr.rpartition(prefix)
        status_line, _, trailer_rest = after.partition(b'\n')
        status = status_line.strip()
        unit_banner_body = (
            rb'Running as unit: ' + re.escape(unit.encode())
            + rb'\.service(?:; invocation ID: [0-9a-f]{32})?\r?(?:\n|\Z)'
        )
        unit_banner_before = re.compile(rb'(?:^|\n)' + unit_banner_body)
        unit_banner_after = re.compile(rb'\A' + unit_banner_body)
        unit_banner_prefix = b'Running as unit: ' + unit.encode() + b'.service'
        if require_result_summary:
            # systemd-run --wait can print the launch banner before the marker or at the start of the trailer.
            # Any same-unit banner candidate in before must match one of the two exact v262.2 forms.
            cleaned_before = unit_banner_before.sub(
                lambda m: b'\n' if m.group(0).startswith(b'\n') else b'', before, count=1,
            )
            malformed_before_banner = unit_banner_prefix in cleaned_before
            footer_rest = unit_banner_after.sub(b'', trailer_rest, count=1)
            # systemd v262 formats the result summary as a right-aligned vertical table of fixed accounting labels.
            summary_label = (
                rb'(?:Main processes terminated with|Service runtime|CPU time consumed'
                rb'|Memory peak|IP Traffic|IO Bytes)'
            )
            summary_row = rb'[ \t]*' + summary_label + rb':[ \t]+[^\x00-\x1f\x7f]*\r?\n'
            valid_footer = (
                not malformed_before_banner
                and bool(re.fullmatch(
                    rb'[ \t]*Finished with result:[ \t]+success\r?\n(?:' + summary_row + rb')*',
                    footer_rest,
                ))
            )
        else:
            cleaned_before = before
            footer_rest = trailer_rest
            valid_footer = not trailer_rest.strip()
        if (not marker or not valid_footer or not status.isdigit()
                or len(status) > 3 or int(status) > 255 or p.returncode != 0):
            result_source = footer_rest if marker else p.stderr
            pid1_timeout = (
                p.returncode != 0
                and (bool(re.search(rb'(?:^|\n)[ \t]*Finished with result:[ \t]+timeout(?:\r?\n|\Z)', result_source))
                     or b'timeout was exceeded' in result_source.lower())
            )
            timed_out = (
                (marker and (status == b'expired' or (status.startswith(b'-') and status[1:].isdigit())))
                or p.returncode == 124 or p.returncode < 0 or p.returncode > 128
                or pid1_timeout
            )
            tail = ' timed out' if timed_out else ' did not complete its command and unit'
            return p.returncode or 1, b'', (before if marker else p.stderr) + \
                ('\nbounded observation ' + unit + tail).encode()
        return int(status), p.stdout, cleaned_before
    return p.returncode, p.stdout, p.stderr


def pod_command(*words):
    """Resolve only the owner's Pod launcher, inside the bus-hidden owner confinement.

    The unit resolves only system-managed guard/shell binaries, never an owner PATH command. The shell checks the explicit launcher;
    system-managed commands keep ROOT_PATH and their existing trust boundary.
    """
    script = ('if [ ! -x "$1" ]; then printf \'%s\\n\' '
              '\'{"status":"unavailable","blocker":"pod_executable_missing"}\'; exit 127; fi; exec "$@"')
    return ['/bin/sh', '-c', script, 'ce-pod', pod_bin(HOME), *words]


ORIGIN_CONFIG_LIMIT = 65536
_REPO_NAME = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}')
# A deliberately small subset of Git's config grammar: ASCII space and tab only, no quoting, escapes or
# continuations anywhere, one record per newline. Anything else is a parse doubt (RD-01). No pattern
# here has two repetitions that can share characters, so every check is linear in the file (RD2-01).
_CONFIG_SECTION = re.compile(r'\[([A-Za-z0-9-]+)(?:[ \t]+"([^"\\]*)")?\]')
_CONFIG_NAME = re.compile(r'[A-Za-z][A-Za-z0-9-]*')
_CONFIG_CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f]')


def _owner_uid():
    import pwd
    try:
        return pwd.getpwnam(OWNER).pw_uid
    except KeyError:
        return None


def _origin_name(url):
    for prefix, suffix in (('https://github.com/' + OWNER + '/', ''), ('git@github.com:' + OWNER + '/', '.git')):
        if url.startswith(prefix):
            name = url[len(prefix):]
            if name.endswith('.git'):
                name = name[:-4]
            elif suffix:
                return None
            if _REPO_NAME.fullmatch(name) and not name.endswith('.git'):
                return name
    return None


def canonical_origin_repository(project):
    """The repository the project's own canonical checkout names as its origin, or None.

    Pod names a worktree's repository from its origin URL, so a repository renamed upstream before its
    CE project is renamed (O34) reports the new name. This reads /home/j3w1/dev/PROJECT/.git/config
    strictly as a file, never through git: root- or owner-owned folders and an owner-owned regular
    config, none writable by group or others and no symlink; exactly one [remote "origin"] url, a
    github.com/j3w1/NAME repository. Only a small subset of Git's grammar is read: records end at a
    newline, whitespace is a space or tab, and no value anywhere may be quoted, escaped or continued, so
    the file is never read differently from Git. An include, a URL rewrite, a control character or any
    other doubt answers None, so the caller keeps the project-name rule."""
    import stat
    owner = _owner_uid()
    if not isinstance(project, str) or not _REPO_NAME.fullmatch(project):
        return None
    fds = []
    try:
        fds.append(os.open(str(HOME / 'dev'), os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC))
        for part in (project, '.git'):
            fds.append(os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fds[-1]))
        for fd in fds:
            st = os.fstat(fd)
            if st.st_uid not in (0, owner) or st.st_mode & 0o022:
                return None
        fds.append(os.open('config', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fds[-1]))
        st = os.fstat(fds[-1])
        if not stat.S_ISREG(st.st_mode) or st.st_uid != owner or st.st_mode & 0o022:
            return None
        raw = os.read(fds[-1], ORIGIN_CONFIG_LIMIT + 1)
        text = raw.decode('utf-8')
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        for fd in fds:
            os.close(fd)
    if len(raw) > ORIGIN_CONFIG_LIMIT:
        return None
    return _origin_from_config(text)


def _origin_from_config(text):
    """The repository the single [remote "origin"] url of a config text names, read as the strict subset, or None."""
    if _CONFIG_CONTROL.search(text):
        return None
    urls, section = [], None
    for line in text.split('\n'):
        line = line.strip(' \t')
        if not line or line[0] in '#;':
            continue
        if line.startswith('['):
            match = _CONFIG_SECTION.fullmatch(line)
            if not match or match.group(1).lower() in ('include', 'includeif', 'url'):
                return None
            section = (match.group(1).lower(), match.group(2))
            continue
        if section is None or '"' in line or '\\' in line:
            return None
        key, _, value = line.partition('=')
        key = key.rstrip(' \t')
        if not _CONFIG_NAME.fullmatch(key):
            return None
        if section == ('remote', 'origin') and key.lower() == 'url':
            urls.append(value.lstrip(' \t'))  # a bare `url` adds '', which names no repository
    if len(urls) != 1:
        return None
    name = _origin_name(urls[0])
    return OWNER + '/' + name if name else None


def pod_context_problem(report, project, *, run=None, objective=None, worktree=None):
    """Validate public Pod context fields without repairing or reading private state."""
    if not isinstance(report, dict) or report.get('status') not in ('observed', 'selection_required', 'blocked',
                                                                     'unavailable'):
        return 'pod_report_unreadable'
    if run and (report.get('status') in ('observed', 'selection_required') or report.get('run') is not None) \
            and report.get('run') != run:
        return 'pod_run_mismatch'
    if objective and report.get('status') == 'observed' and report.get('objective') != objective:
        return 'pod_objective_mismatch'
    context = report.get('repository_context')
    if context is not None:
        if not isinstance(context, str):
            return 'pod_context_unreadable'
        if pathlib.Path(context) != pathlib.Path(worktree or HOME / 'dev' / project):
            return 'pod_repository_mismatch'
    selected = report.get('selected_worktree')
    if selected is not None:
        if not isinstance(selected, dict) or not isinstance(selected.get('path'), str):
            return 'pod_context_unreadable'
        path = pathlib.Path(selected['path'])
        if not path.is_absolute():
            return 'pod_context_unreadable'
        if (worktree and path != pathlib.Path(worktree)) or (not worktree and path != HOME / 'dev' / project
                and not path.is_relative_to(HOME / 'worktrees' / project)):
            return 'pod_worktree_mismatch'
        # A repository renamed upstream before its CE rename (O34) also belongs to the project when
        # its own canonical checkout names it as origin; read only after the usual name fails.
        if selected.get('repository') not in (None, 'j3w1/' + project) \
                and selected.get('repository') != canonical_origin_repository(project):
            return 'pod_repository_mismatch'
    return None


def observe_props(bus=False):
    """The worker invariant. With bus=True the system bus stays visible, so `systemctl show`
    can say whether Orca and Hermes run; only observations whose code is all root-owned get
    it (see OBSERVE). Hermes itself, its chats and its task units never see the bus."""
    from ce_policy import invariant_props
    props = invariant_props(HOME)
    if not bus:
        return props
    return [' '.join(w for w in p.split(' ') if w != '-/run/dbus') if p.startswith('InaccessiblePaths=') else p
            for p in props]


def _exact_process(process):
    return (isinstance(process, dict) and set(process) == {'pid', 'start_ticks'}
            and type(process['pid']) is int and process['pid'] > 1
            and isinstance(process['start_ticks'], str) and bool(re.fullmatch(r'[0-9]{1,32}', process['start_ticks'])))


def _exact_place(worktree, orca_pid):
    return (type(orca_pid) is int and orca_pid > 1 and isinstance(worktree, str) and 1 <= len(worktree) <= 4096
            and pathlib.Path(worktree).is_absolute() and '\0' not in worktree)


def role_provider_read(*, timeout=5, process=None, worktree=None, orca_pid=None, fork=None):
    """Fixed Claude inventory and kernel joins, in the host PID namespace.

    Keep the generic worker reader unchanged. This fixed read accepts no argv or
    profile override, retains the bus/home/capability/private-PTY protections, and
    uses the bounded observation's activation, command and teardown deadline.
    """
    from ce_toolchain import LAUNCHERS
    if type(timeout) not in (int, float) or not 0.001 <= timeout <= 5:
        raise ValueError('A role provider read needs a finite 0.001..5 second budget.')
    argv, stdin = [str(LAUNCHERS['claude']), 'agents', '--json'], None
    if any(value is not None for value in (process, worktree, orca_pid, fork)):
        if not _exact_process(process) or not _exact_place(worktree, orca_pid):
            raise ValueError('A provider kernel read needs an exact process, worktree and Orca PID.')
        bootstrap = ("import json, sys; sys.path.insert(0, '/usr/local/lib/ce-dev/lib'); "
                     "import ce_roles_thin as ce_roles; print(json.dumps({'reason': ce_roles.provider_kernel_check(*json.load(sys.stdin))}))")
        argv = ['/usr/bin/python3', '-I', '-c', bootstrap]
        if fork is not None:
            from ce_roles_thin import HANDLE, SESSION
            if (not isinstance(fork, dict) or set(fork) != {'prior_process', 'prior_session', 'session', 'terminal', 'other_pids'}
                    or not _exact_process(fork['prior_process']) or not all(isinstance(fork[k], str)
                    and SESSION.fullmatch(fork[k]) for k in ('session', 'prior_session'))
                    or not isinstance(fork['terminal'], dict) or set(fork['terminal']) != {'handle', 'tabId', 'leafId'}
                    or not all(isinstance(v, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', v)
                               for v in fork['terminal'].values()) or not HANDLE.fullmatch(fork['terminal']['handle'])
                    or not isinstance(fork['other_pids'], list) or len(fork['other_pids']) > 256
                    or not all(type(pid) is int and pid > 1 for pid in fork['other_pids'])):
                raise ValueError('A fork read needs exact provider and terminal identities.')
        stdin = json.dumps([process, worktree, orca_pid] + ([fork] if fork is not None else [])).encode()
    return _role_provider_observation(argv, stdin, timeout)


def _role_provider_observation(argv, stdin, timeout, *, deadline=None):
    props = ['PrivatePIDs=no' if prop == 'PrivatePIDs=yes' else prop for prop in observe_props()]
    return owner_unit(argv, props, dict(env_values(), PATH=ROOT_PATH),
                      **({'stdin': stdin} if stdin is not None else {}),
                      timeout=timeout, kind='observe', bounded_read=True,
                      **({'read_deadline_monotonic': deadline} if deadline is not None else {}))


STANDING_ROLE_READ_MAX_SECONDS = 30
STANDING_ROLE_REFUSALS = frozenset({
    b'launcher_inventory_unknown', b'rebind_process_unverified', b'rebind_launch_unverified',
    b'rebind_session_mismatch', b'rebind_route_mismatch', b'role_process_duplicate',
    b'role_session_live_elsewhere',
})


def _standing_user_manager(deadline):
    from ce_core import uidgid
    from ce_roles_thin import process_stat

    if os.geteuid() != 0:
        return None
    uid = uidgid()[0]
    try:
        timeout = min(0.25, deadline - time.monotonic())
        if timeout < 0.001:
            return None
        reply = subprocess.run(
            ['/usr/bin/systemctl', 'show', '--property=MainPID', '--value', '--', f'user@{uid}.service'],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
            env={'PATH': '/usr/bin', 'LC_ALL': 'C'},
        )
        main_pid = reply.stdout.strip()
        if reply.returncode != 0 or not re.fullmatch(rb'[1-9][0-9]{0,9}', main_pid) or main_pid == b'1':
            return None
        row = process_stat(int(main_pid))
        if row['uid'] == uid and row['parent'] == 1:
            return {key: row[key] for key in ('pid', 'start_ticks')}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def _standing_ssh_sessions(deadline):
    from ce_core import uidgid
    from ce_roles_thin import process_stat

    if os.geteuid() != 0:
        return {}
    uid = uidgid()[0]

    def loginctl(*args):
        timeout = min(0.25, deadline - time.monotonic())
        if timeout < 0.001:
            return ''
        reply = subprocess.run(['/usr/bin/loginctl', *args], stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=timeout, env={'PATH': '/usr/bin', 'LC_ALL': 'C'})
        return reply.stdout.decode('ascii', errors='replace').strip() if reply.returncode == 0 else ''

    try:
        sessions = loginctl('show-user', '--property=Sessions', '--value', '--', str(uid)).split()
        if not sessions or len(sessions) > 32 or not all(re.fullmatch(r'[A-Za-z0-9]{1,24}', s) for s in sessions):
            return {}
        reply = loginctl('show-session', '-p', 'Leader', '-p', 'User', '-p', 'Remote',
                         '-p', 'Service', '-p', 'Scope', '--', *sessions)
    except (OSError, subprocess.TimeoutExpired):
        return {}

    pinned = {}
    for block in reply.split('\n\n'):
        lines = [line.partition('=') for line in block.splitlines()]
        fields = {key: value for key, separator, value in lines if separator}
        if (len(lines) != len(fields) or fields.get('User') != str(uid) or fields.get('Remote') != 'yes'
                or fields.get('Service') != 'sshd' or fields.get('Scope') not in
                {f'session-{session}.scope' for session in sessions}
                or not re.fullmatch(r'[1-9][0-9]{0,9}', fields.get('Leader', ''))):
            continue
        pid = int(fields['Leader'])
        try:
            row = process_stat(pid, include_session=True)
        except (ValueError, OSError):
            continue
        if pid > 1 and row['uid'] == 0 and row['session'] == row['group'] == pid:
            pinned[str(pid)] = {'start_ticks': row['start_ticks'], 'scope': fields['Scope']}
    return pinned


def standing_role_read(record, *, timeout, installer_process=None, deadline=None):
    """Use the fixed owner observation to prove a standing role on the host."""
    from ce_peer import Refusal as PeerRefusal, no_duplicates
    from ce_roles_thin import HANDLE, _installer_identity, settled_standing_role, standing_refusal_detail

    if (type(timeout) not in (int, float) or not 0.001 <= timeout <= STANDING_ROLE_READ_MAX_SECONDS
            or not settled_standing_role(record)
            or (installer_process is not None and not _installer_identity(installer_process))):
        raise ValueError('A standing-role read needs a settled binding and a bounded deadline.')
    started = time.monotonic()
    effective_deadline = started + timeout
    if deadline is not None:
        effective_deadline = min(effective_deadline, deadline)
    if effective_deadline - started < 0.001:
        raise subprocess.TimeoutExpired('standing role observation', timeout)
    fields = ('role', 'project', 'worktree', 'branch', 'boot_id', 'terminal', 'pane_key', 'status_nonce', 'provider_process',
              'provider_session', 'requested_provider_session', 'requested_route', 'effective_route',
              'session_reuse')
    projection = {key: record[key] for key in fields if key in record}
    if installer_process is not None:
        projection['installer_process'] = installer_process
    def pins():
        return _standing_user_manager(effective_deadline), _standing_ssh_sessions(effective_deadline)

    infrastructure = pins()
    bootstrap = (
        "import json, sys\n"
        "sys.path.insert(0, '/usr/local/lib/ce-dev/lib')\n"
        "from ce_roles_thin import RoleProblem, standing_role_process\n"
        "try:\n"
        "    record = json.load(sys.stdin)\n"
        "    scan_deadline = record.pop('scan_deadline', None)\n"
        "    scan_seconds = record.pop('scan_seconds', None)\n"
        "    proof = standing_role_process(record, user_manager=record.pop('user_manager'),\n"
        "                                  ssh_sessions=record.pop('ssh_sessions'),\n"
        "                                  installer_process=record.pop('installer_process', None),\n"
        "                                  deadline=scan_deadline, scan_seconds=scan_seconds)\n"
        "except RoleProblem as error:\n"
        "    print(error.code + (' ' + error.conflict if error.conflict else ''))\n"
        "    sys.exit(1)\n"
        "print(json.dumps(None if proof is None else {key: proof[key] for key in ('process', 'pane_key', 'handle')}))"
    )
    def observe(infra):
        manager, sessions = infra
        remaining = effective_deadline - time.monotonic()
        if remaining < 0.001:
            raise subprocess.TimeoutExpired('standing role observation', timeout)
        payload = {
            **projection,
            'user_manager': manager,
            'ssh_sessions': sessions,
            'scan_deadline': effective_deadline,
            'scan_seconds': min(STANDING_ROLE_READ_MAX_SECONDS, remaining),
        }
        token = _REQUIRE_RESULT_SUMMARY.set(True)
        try:
            return _role_provider_observation(
                ['/usr/bin/python3', '-I', '-c', bootstrap],
                json.dumps(payload).encode(),
                remaining,
                **({'deadline': effective_deadline} if deadline is not None else {}),
            )
        finally:
            _REQUIRE_RESULT_SUMMARY.reset(token)

    rc, stdout, stderr = observe(infrastructure)
    if (rc == 1 and len(stdout) <= 128 and stdout.startswith(b'rebind_process_unverified ')
            and stdout.strip().endswith(b' cause=permission_denied')):
        # A login can start or replace the manager after the first pin. Re-observe
        # only for a new PID1-backed identity, using the original deadline.
        current = pins()
        if current != infrastructure and effective_deadline - time.monotonic() >= 0.001:
            rc, stdout, stderr = observe(current)
    if rc or len(stdout) > 4096:
        # The observer can report only a known reason on an already-refused read.
        reason, _, detail = stdout.strip().partition(b' ')
        if rc == 1 and len(stdout) <= 128 and reason in STANDING_ROLE_REFUSALS:
            code = reason.decode('ascii')
            detail = detail.decode('ascii', errors='replace')
            raise Refusal(code, 'The bounded standing-role observation refused.',
                          conflict=standing_refusal_detail(code, detail))
        if (rc < 0 or rc == 124 or rc > 128
                or (b'bounded observation ' in stderr and stderr.rstrip().endswith(b' timed out'))
                or time.monotonic() >= effective_deadline):
            elapsed = max(0.0, time.monotonic() - started)
            raise Refusal('observe_timeout',
                          f'The bounded standing-role observation timed out after {elapsed:.2f}s.')
        raise Refusal('standing_role_unverified', 'The bounded standing-role observation did not complete.')
    if deadline is not None and time.monotonic() >= effective_deadline:
        elapsed = max(0.0, time.monotonic() - started)
        raise Refusal('observe_timeout',
                      f'The bounded standing-role observation timed out after {elapsed:.2f}s.')
    try:
        result = json.loads(stdout, object_pairs_hook=no_duplicates)
    except (ValueError, RecursionError, PeerRefusal):
        raise ValueError('The standing-role observation returned invalid JSON.') from None
    if result is None:
        return None
    fields = {'process', 'pane_key'}
    if (not isinstance(result, dict) or set(result) not in (fields, fields | {'handle'})
            or not _exact_process(result['process'])
            or (result.get('handle') is not None and not HANDLE.fullmatch(str(result['handle'])))
            or (result['pane_key'] is not None and (
                not isinstance(result['pane_key'], str) or len(result['pane_key']) > 200))):
        raise ValueError('The standing-role observation returned invalid process evidence.')
    return result


def project_props(project):
    """The certified one-project worker boundary (omctl agents run)."""
    from ce_core import config, sandbox_props
    return sandbox_props(config(), project)


# Root-owned directories only: the owner's PATH starts with ~/.local/share/pnpm, which
# sandboxed workers can write, and `#!/usr/bin/env python3` would take a python3 from there.
ROOT_PATH = '/usr/local/bin:/usr/bin'
# One fixed read-only command per observation, the output it promises ('json': an object or
# array; 'text': non-empty text; 'orca': host orca status), and whether it reads systemd. Only
# orca and host check see the bus: their code is all root-owned under ROOT_PATH (host check
# skips owner-installed tools there). update and net status run git in worktrees that workers
# can configure, so they keep the plain worker invariant.
OBSERVE = {
    'observe.update_status': (['omctl', 'host', 'update', 'status', '--json'], 'json', False),
    'observe.projects': (['omctl', 'projects', 'list', '--json'], 'json', False),
    'observe.tasks': (['omctl', 'tasks', 'list', '{project}'], 'text', False),
    'observe.previews': (None, 'previews', False),
    'observe.evidence': (['omctl', 'evidence', 'list', '--json'], 'json', False),
    'observe.orca': (['omctl', 'host', 'orca', 'status', '--json'], 'orca', True),
    'observe.host_check': (['omctl', 'host', 'check', '--json'], 'json', True),
    'observe.net': (['omctl', 'net', 'status', '--json'], 'json', False),
}
# CE reports exit 0 (ok), 1 (warn) or 2 (a FAIL row), but 2 is also a usage or operation
# error that prints no report: a status needs the command's own exit and its promised output.
STATUS = {0: 'ok', 1: 'attention', 2: 'fail'}
# A fixed trailer, not a shell for requests: it runs the table's argv as given and exits with
# 100 plus that command's status (0-2; anything else is 3, named on stderr). PID1 reports it to
# systemd-run, so no pipe carries it. systemd-run's own codes are 0 when a service dies of a
# signal systemd counts as clean, 255 for other signals, and 1 for a timeout or a unit that
# never started; with --service-type=exec PID1's own setup failures also end as 1.
TRAILER = '"$@" </dev/null; s=$?; [ "$s" -le 2 ] || { echo "ce-observe: exited $s" >&2; s=3; }; exit $((100 + s))'
EXIT_BASE = 100
# Where the bus is visible, every run first asks polkit whether this unit could manage units;
# only "no" (1) or "needs a password nobody can type here" (2) lets the command run. This asks
# about unit management in general, not about a named unit; a rule keyed on one unit is not
# seen here.
BUS_GUARD = ('/usr/bin/python3 -I ' + str(INSTALLED / 'bin/ce-hermes-probe')
             + ' observe-guard </dev/null >/dev/null 2>&1; case $? in 0) ;; *) echo "polkit does not refuse unit '
             'management here; nothing was run" >&2; exit 0;; esac; ')
DETAIL = 300
# What an observation cannot see by design, and the owner command that does see it. Hermes read
# these NOT_TESTED rows as "cannot certify"; each result now says why and what checks them.
CONTEXT_LIMITS = {
    'observe.host_check': ('checks that need root (the Hermes boundary record, managed configuration and bridge '
                           'firewall; the access and firewall policy) and the owner\'s developer tools read '
                           'NOT_TESTED here by design; admin_request dev.host.check runs them all as root',
                           ['admin_request dev.host.check']),
    'observe.net': ('Some local checks require root. Check the gateway separately with edge.health.',
                    ['omctl net status', 'admin_request edge.health']),
    'observe.update_status': ('the integrity of root-only configuration reads PARTIAL here by design',
                              ['sudo omctl host update integrity']),
}


LOCAL_PREVIEWS = pathlib.Path('/var/lib/ce-preview-local')
PREVIEW_KEYS = ('id', 'project', 'type', 'hostname', 'port', 'expires_at', 'health_path', 'access')


def local_previews(root=None) -> dict:
    """D2: the local preview records, read by the broker itself. They are root-owned and world-readable,
    so no sudo is needed; an empty folder is a valid, empty inventory, and a missing one is distinct."""
    from ce_redact import scrub_json
    root = LOCAL_PREVIEWS if root is None else root
    base = {'source': str(root), 'observed_at': iso_now().isoformat(), 'scope': 'os', 'freshness': 'live'}
    if not root.is_dir():
        return dict(base, status='unavailable', result=None, owner_checks=['omctl preview list'],
                    limitations=['the local preview registry does not exist on this machine'])
    rows, broken = [], []
    for path in sorted(root.glob('*.json'))[:200]:
        try:
            if path.is_symlink() or path.stat().st_size > 64 * 1024:
                raise ValueError('unexpected file')
            data = json.loads(path.read_text())
            rows.append({k: data.get(k) for k in PREVIEW_KEYS if k in data})
        except (OSError, ValueError):
            broken.append(path.name)
    status = 'attention' if broken else 'ok'
    limitations = ['Gateway routes require a separate edge.preview.list observation.']
    if broken:
        limitations.append('unreadable records: ' + ', '.join(broken[:5]))
    return dict(base, status=status, result=scrub_json({'local': rows, 'count': len(rows)}), owner_checks=['omctl preview list'],
                limitations=limitations)


def observe(action, req, runner=owner_unit) -> dict:
    if action == 'observe.previews':
        return local_previews()
    words, promise, systemd = OBSERVE[action]
    argv = [w.replace('{project}', req.get('project', '')) for w in words]
    from ce_redact import sanitize, scrub_json
    heavy = action in ('observe.host_check', 'observe.net')
    base = {'source': ' '.join(argv), 'observed_at': iso_now().isoformat(),
            'scope': req.get('project') or 'os', 'freshness': 'live'}

    def unavailable(why, err=b''):
        detail = sanitize(err.decode(errors='replace'))[0].strip()
        return dict(base, status='unavailable', result=None,
                    limitations=[sanitize(why)[0][:DETAIL] + (': ' + detail[-DETAIL:] if detail else '')])

    env = dict(env_values(), PATH=ROOT_PATH)
    try:
        rc, out, err = runner(['/bin/sh', '-c', (BUS_GUARD if systemd else '') + TRAILER, 'ce-observe', *argv],
                              observe_props(bus=systemd), env, timeout=300 if heavy else 90)
    except (OSError, subprocess.TimeoutExpired) as e:
        return unavailable('the observation did not complete: ' + type(e).__name__)
    if not EXIT_BASE <= rc <= EXIT_BASE + 3:
        return unavailable('the observation unit did not run the command to its end (systemd-run exit '
                           + str(rc) + ')', err)
    code = rc - EXIT_BASE
    if code not in STATUS or (promise == 'text' and code == 2):
        return unavailable(base['source'] + (' failed' if code == 3 else ' exited ' + str(code)), err)
    if len(out) > 2 * hp.REPLY_LIMIT:
        return unavailable('the output (' + str(len(out)) + ' bytes) exceeds the reply limit')
    text = out.decode(errors='replace')
    status = STATUS[code]
    if promise == 'text':
        result = sanitize(text)[0].strip()
        if not result:
            return unavailable(base['source'] + ' exited ' + str(code) + ' with no output', err)
    else:
        try:
            result = json.loads(text)
            result = scrub_json(result) if isinstance(result, (dict, list)) else None
        except (ValueError, RecursionError):
            result = None
        if result is None:
            return unavailable(base['source'] + ' exited ' + str(code) + ' without the JSON it promises', err)
        if promise == 'orca' and (not isinstance(result, dict) or result.get('inspected') is not True):
            # host orca status exits 1 exactly when it could not read the service.
            return unavailable('Orca was not inspected: ' + str(result.get('detail') if isinstance(result, dict) else '')[:200])
        if isinstance(result, dict) and {'schema_version', 'command', 'exit_code'} <= result.keys() \
                and (type(result['exit_code']) is not int or result['exit_code'] != code):
            return unavailable('the report says exit ' + repr(result['exit_code'])[:20] + ', the command exited '
                               + str(code))
    if len(json.dumps(result)) > hp.REPLY_LIMIT - 16 * 1024:
        return unavailable('the output exceeds the reply limit')
    limit, owner_checks = CONTEXT_LIMITS.get(action, (None, []))
    return dict(base, status=status, result=result, owner_checks=list(owner_checks),
                limitations=['run as j3w1 in a confined unit without sudo: checks that need root report NOT_TESTED'
                             + ('' if systemd else '; systemd state is not visible here')] + ([limit] if limit else []))


# ---------- the task ledger ----------

@contextlib.contextmanager
def ledger():
    hp.STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(hp.STATE / 'ledger.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(hp.LEDGER.read_text()) if hp.LEDGER.exists() else {'tasks': {}}
        except ValueError:
            raise Refusal('ledger', 'The Hermes task ledger is unreadable; the owner inspects ' + str(hp.LEDGER))
        yield data
        from ce_core import atomic
        atomic(hp.LEDGER, json.dumps(data, indent=2) + '\n', 0o600)


def entry(data, project, task) -> dict:
    row = data['tasks'].get(project + '/' + task)
    if not row:
        raise Refusal('task', 'No Hermes task ' + project + '/' + task + ' yet; call task_ensure first.')
    if row.get('cleanup_pending'):
        raise Refusal('cleanup_pending', 'This task is being retired; finish native cleanup before using it again.')
    return row


HANDLERS = {}


def strict(action, req):
    """Legacy actions take exactly their table's inputs: an unknown key is refused, never ignored."""
    allowed = set(hp.ACTIONS[action][1])
    unknown = set(req) - allowed
    if unknown:
        raise Refusal('unknown_key', 'Unknown input for ' + action + ': ' + ', '.join(sorted(unknown)[:5]) + '.')


#: Governed capabilities the broker itself runs once admission allowed them, by the legacy action that runs them.
FRONT = {'ce.update_status': 'observe.update_status', 'ce.projects': 'observe.projects', 'ce.tasks': 'observe.tasks',
         'ce.previews': 'observe.previews', 'ce.evidence': 'observe.evidence', 'ce.orca': 'observe.orca',
         'ce.host_check': 'observe.host_check', 'ce.net': 'observe.net'}


#: Legacy tool -> governed capability, used once the administrator is active.
LEGACY = {action: cap for cap, action in FRONT.items()}


def administrator_active(state_file=None) -> bool:
    """True once the administrator is set up (its root-only state records it)."""
    import ce_admin_store as st
    path = state_file or (st.ROOT / 'state.json')
    try:
        return bool(st.read_json(path).get('setup'))
    except (OSError, ValueError, st.StoreError):
        return False


def admin_who(who) -> dict:
    return {'kind': 'hermes-' + who['kind'], 'peer': 'hermes', 'unit': who['unit'], 'scope': who['scope']}


def _om_digest_schedule(jobs):
    """Read the one approved job and its scheduler-owned next run."""
    from ce_work.status import CHINA

    if not OM_DIGEST_JOB:
        return 'disabled', None
    unknown = ('unknown', None)
    if not isinstance(jobs, list) or any(not isinstance(job, dict) for job in jobs):
        return unknown
    matches = [job for job in jobs if job.get('id') == OM_DIGEST_JOB or job.get('name') == OM_DIGEST_NAME]
    if len(matches) != 1:
        return unknown
    job, = matches
    if (job.get('id') != OM_DIGEST_JOB or job.get('name') != OM_DIGEST_NAME
            or job.get('no_agent') is not True or job.get('enabled') is not True
            or job.get('script') != OM_DIGEST_SCRIPT or job.get('state') != 'scheduled'):
        return unknown
    schedule = job.get('schedule')
    if not isinstance(schedule, dict) or schedule.get('kind') != 'cron':
        return unknown
    if (job.get('deliver') != 'local' or schedule.get('expr') not in ('0 8,20 * * *', '0 9,21 * * *')
            or any(other is not job and other.get('enabled') is True
                   and (other.get('script') == OM_DIGEST_SCRIPT or other.get('name') == 'OS OM 21:00'
                        or (OM_PREVIOUS_DIGEST_JOB and other.get('id') == OM_PREVIOUS_DIGEST_JOB))
                   for other in jobs)):
        return unknown
    try:
        upcoming = dt.datetime.fromisoformat(job.get('next_run_at'))
        if upcoming.tzinfo is None:
            return unknown
        upcoming = upcoming.astimezone(CHINA)
    except (OverflowError, OSError, TypeError, ValueError):
        return unknown
    if upcoming.hour not in (9, 21) or any((upcoming.minute, upcoming.second, upcoming.microsecond)):
        return unknown
    return 'local', upcoming


def om_digest_slot(jobs, now):
    """Use the approved job's current 09:00 or 21:00 China slot for dispatch."""
    from ce_work.status import CHINA

    mode, _upcoming = _om_digest_schedule(jobs)
    if mode != 'local':
        return mode, None
    try:
        current = dt.datetime.fromtimestamp(now, CHINA)
    except (OverflowError, OSError, TypeError, ValueError):
        return 'unknown', None
    if current.hour not in (9, 21) or current.minute >= 10:
        return 'local', None
    return 'local', current.replace(minute=0, second=0, microsecond=0)


def _read_om_digest_jobs(uid):
    from ce_hermes_state import read_user_env

    try:
        stored = read_user_env(hp.HERMES_HOME / 'cron/jobs.json', uid, limit=1024 * 1024)
        data = json.loads(stored)
    except (OSError, ValueError, TypeError, RecursionError):
        return None
    return data.get('jobs') if isinstance(data, dict) else data


def read_om_digest_job(uid, now):
    if not OM_DIGEST_JOB:
        return 'disabled', None
    return om_digest_slot(_read_om_digest_jobs(uid), now)


def read_next_om_digest(uid, now):
    if not OM_DIGEST_JOB:
        return None
    mode, upcoming = _om_digest_schedule(_read_om_digest_jobs(uid))
    return upcoming if mode == 'local' and 0 < upcoming.timestamp() - now <= 86400 else None


def send_om_digest(req, who, peer):
    """The gateway can request only the code-rendered owner notice, once per due slot."""
    import ce_admin
    import ce_admin_store as st
    import ce_peer
    from ce_work.status import scheduled_digest

    if req != {'action': 'om.digest'} or who.get('kind') != 'gateway' or peer is None:
        raise Refusal('scope', 'Only the pinned Hermes gateway can request the fixed digest.')
    peer.check()
    now = time.time()
    mode, slot = read_om_digest_job(peer.uid, now)
    if mode == 'disabled':
        return {'ok': True, 'mode': mode, 'state': 'digest_disabled'}
    if slot is None:
        return {'ok': True, 'mode': mode, 'state': 'no_due_slot'}
    admin = ce_admin.Admin()
    control = admin.store.state()
    if control.get('mode') != 'normal' or not control.get('setup') or admin.store.foreign():
        return {'ok': True, 'mode': mode, 'state': 'administration_stopped'}
    text = scheduled_digest(admin, slot, now)
    key = 'ce-om-digest:' + slot.strftime('%Y-%m-%dT%H:%M')
    request = {'v': 1, 'op': 'notice.send', 'text_html': text, 'dedupe_key': key}
    parts_sent = 0
    state = 'delivery_refused'
    for attempt in range(2):
        try:
            if (admin.store.state() != control or admin.store.foreign()
                    or read_om_digest_job(peer.uid, time.time()) != (mode, slot)):
                state = 'schedule_changed'
                break
            peer.check()
        except (ce_peer.Refusal, OSError, TypeError, ValueError, st.StoreError):
            if not parts_sent:
                raise
            state = 'proof_unavailable'
            break
        try:
            reply = admin.relay(request)
        except OSError as error:
            # exchange marks this only when connect failed, before any request bytes left.
            reply = {'ok': False, 'sent': False} if getattr(error, 'unsent', False) is True else {}
        except ValueError:
            reply = {}
        if isinstance(reply, dict) and reply.get('ok') is True and type(reply.get('message_id')) is int:
            return {'ok': True, 'mode': mode, 'state': 'sent', 'message_id': reply['message_id']}
        if isinstance(reply, dict) and reply.get('ok') is False:
            ids = reply.get('message_ids')
            if isinstance(ids, list) and all(type(ident) is int and ident > 0 for ident in ids):
                parts_sent = max(parts_sent, len(ids))
        if not isinstance(reply, dict) or reply.get('ok') is not False or reply.get('sent') is not False:
            state = 'delivery_unverified'
            break
        delay = reply.get('retry_after', 2)
        if attempt or type(delay) is not int or not 0 <= delay <= 12:
            break
        # Two ten-second relay calls and at most twelve seconds of backoff fit the shim's 45-second read.
        time.sleep(delay)
    result = {'ok': True, 'mode': mode, 'state': state}
    if parts_sent:
        result['parts_sent'] = parts_sent
    return result


def dispatch(req, who, peer=None) -> dict:
    """One parsed request from a pinned Hermes caller."""
    if not isinstance(req, dict):
        raise Refusal('request', 'A request is one JSON object.')
    if 'v' in req:
        return governed(req, who, peer)
    if not isinstance(req.get('action'), str):
        raise Refusal('request', 'A request is one JSON object with an action.')
    action = req['action']
    if action == 'om.digest':
        return send_om_digest(req, who, peer)
    if action not in hp.ACTIONS:
        raise Refusal('unknown_action', 'Unknown action ' + repr(action)[:60] + '; the broker has a fixed table.')
    # Even pre-setup legacy observations start native probes. None is a
    # Concierge record read; internal monitor readers still call observe().
    raise Refusal('concierge_only', 'Hermes hands over owner requests and reads or explains OS records; use the bounded record tools.')


def governed(req, who, peer=None) -> dict:
    """A request for one row of the capability table, run by the admission core."""
    import ce_admin
    import ce_admin_capabilities as caps
    if req.get('capability') not in caps.HERMES_CAPABILITIES:
        raise Refusal('concierge_only', 'Hermes hands over owner requests and reads or explains OS records; it starts no operation.')
    admin = ce_admin.Admin()
    try:
        reply = admin.request(req, admin_who(who))
    except ce_admin.Refusal as e:
        raise Refusal(e.code, str(e))
    result = run_admitted(admin, req['capability'], dict(req.get('args') or {}), who, reply, peer=peer)
    return {'ok': True, 'caller': who['kind'], 'capability': req['capability'], 'result': result}


def run_admitted(admin, capability, args, who, reply, *, peer=None):
    """The existing front of an admitted row; no public request can select this integration."""
    import ce_admin
    family = family_front(capability, reply)       # a family's own front settles its operation
    if family is not None:
        if peer is not None:
            peer.check()
        try:
            result = family(reply.get('op') or {}, dict(args), who, admin=admin)
        except ce_admin.Refusal as e:
            raise Refusal(e.code, str(e))
        return result
    if reply.get('run') != 'front':
        return reply
    action = FRONT.get(capability)
    args = dict(args)
    if action is None:          # broker-read rows answered from the administrator's own records
        result = admin_read(admin, capability, args, who)
    else:
        if action.startswith('task.') and who.get('kind') != 'typed-caller':
            from ce_core import config
            repos = config()['repos']
            authorize(who, action, args, hp.read_settings(repos), repos)
        if peer is not None:
            peer.check()
        if who.get('kind') == 'typed-caller':
            import ce_admin_capabilities as caps
            current = admin.store.read(reply['op']['id'])
            if not current.get('verified_caller'):
                raise Refusal('caller_binding', 'The typed front has no admitted native caller binding.')
            admin.effect_binding(current, caps.get(capability), replan=True)
        result = observe(action, args) if action.startswith('observe.') else HANDLERS[action](args)
    op = reply.get('op') or {}
    if op.get('id'):
        status = result.get('status') if isinstance(result, dict) else None
        admin.complete(op['id'], status != 'unavailable', capability + ' ' + str(status or 'done'),
                       result if isinstance(result, dict) else {'value': result})
    return result


#: States in which a change resumes in its family front when the same request arrives again.
RESUME_STATES = frozenset({'starting', 'running', 'cancel-requested', 'unknown'})


def family_front(capability, reply):
    """The family front that runs this reply, or None. A fresh front start runs it; the same request
    sent again resumes an open change from its durable record (an observation never runs twice for one
    operation)."""
    import ce_admin_capabilities as caps
    import ce_admin_families as families
    # Handover/explanation delivery belongs to its independent family-front unit. Duplicates read that
    # admission; they never take another model turn or delivery wait.
    if capability in ('work.handover', 'work.how_decided'):
        return None
    front = families.front(capability)
    if front is None or reply.get('run') == 'front':
        return front
    op = reply.get('op') or {}
    if reply.get('duplicate') and caps.get(capability).cls != 'O' and op.get('state') in RESUME_STATES:
        return front
    return None


OPEN_STATUS = frozenset({'queued', 'running', 'waiting', 'cancel-requested', 'unknown'})


def admin_ops(admin, args, *, sleep=time.sleep, clock=time.monotonic) -> dict:
    """Operations any Hermes surface started (the Telegram gateway and a chat are the same assistant): status,
    progress and, for one operation, its stored result. With wait_seconds, one operation is watched until
    its status or progress changes, so Hermes waits here instead of polling."""
    import ce_admin_store as st

    def mine():
        return [o for o in admin.store.list() if
                str((o.get('initiator') or {}).get('kind', '')).startswith('hermes-')
                or (o.get('initiator') or {}).get('kind') in
                ('typed-caller', 'admitted-continuation', 'completed-task-upkeep', 'owner-request', 'admission')]
    wanted = args.get('op')
    ops = [admin.view(o) for o in mine() if not wanted or o['id'] == wanted]
    if wanted and ops and args.get('wait_seconds'):
        seen, deadline = (ops[0]['status'], ops[0].get('progress')), clock() + args['wait_seconds']
        while clock() < deadline and (ops[0]['status'], ops[0].get('progress')) == seen \
                and ops[0]['status'] in OPEN_STATUS:
            sleep(2)
            ops = [admin.view(o) for o in mine() if o['id'] == wanted] or ops
    if args.get('open'):
        ops = [o for o in ops if o['status'] in OPEN_STATUS]
    out = {'operations': ops[-50:]}
    if wanted and ops:
        op = admin.store.read(wanted)
        steps = op.get('steps') or []
        if steps:
            try:
                out['result'] = admin.result(wanted, len(steps))
            except (OSError, ValueError, st.StoreError):
                out['result'] = None
    return out


def admin_read(admin, capability, args, who) -> dict:
    import ce_admin_capabilities as caps
    if capability == 'admin.capabilities':
        state = admin.state()
        return {'ready': bool(state.get('setup')), 'mode': state.get('mode'), 'epoch': state.get('epoch'),
                'note': 'Hermes records and hands over requests, reads OS records and explains them.',
                'capabilities': [{'id': r['id'], 'class': r['class'], 'status': r['status'], 'implemented': r['implemented'],
                                  'summary': r['summary'], 'notice': r['notice'], 'inputs': r['inputs']}
                                 for r in caps.table() if r['id'] in caps.HERMES_CAPABILITIES]}
    if capability == 'admin.ops':
        return admin_ops(admin, args)
    raise Refusal('not_implemented', capability + ' has no reader.')


def handle(request: bytes, pid: int, uid: int, hermes_uid: int, show=None) -> dict:
    """A request from an unpinned caller (tests and the legacy path): classify, then dispatch."""
    try:
        req = json.loads(request)
        if not isinstance(req, dict):
            raise Refusal('request', 'A request is one JSON object with an action.')
        if 'v' not in req and not isinstance(req.get('action'), str):
            raise Refusal('request', 'A request is one JSON object with an action.')
        who = caller(pid, uid, hermes_uid, show)
        return dispatch(req, who)
    except Refusal as r:
        return {'ok': False, 'error': r.code, 'message': str(r)}
    except ValueError as e:
        return {'ok': False, 'error': 'invalid', 'message': str(e)[:400]}
    except Exception as e:
        return {'ok': False, 'error': 'internal', 'message': type(e).__name__}


def pinned_facts(hermes_uid):
    """The connector's kernel facts, read again before each effect (ce_peer.Peer.check)."""
    import ce_peer

    def facts(pid, uid):
        f = ce_peer.proc_facts(pid)
        if uid != hermes_uid or f['uids'] != [uid] * 4:
            raise ce_peer.Refusal('caller', 'Only the ce-hermes account may use this broker.')
        if f['no_new_privileges'] != 1:
            raise ce_peer.Refusal('caller', 'The caller is not confined.')
        return f
    return facts


def serve() -> int:
    """ce-hermes-broker: stdin and stdout are the accepted connection.

    The connector is pinned by its pidfd for the whole request, and every message must carry its
    own credentials (ce_peer), so a recycled pid or a passed descriptor cannot borrow a chat's scope."""
    import pwd
    import resource
    import ce_peer
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    conn = ce_peer.accepted()
    peer = None
    try:
        hermes_uid = pwd.getpwnam(hp.USER).pw_uid
        peer = ce_peer.Peer(conn, pinned_facts(hermes_uid))
        raw = ce_peer.receive(conn, peer, hp.REQUEST_LIMIT)
        try:
            req = json.loads(raw, object_pairs_hook=ce_peer.no_duplicates)
        except (ValueError, RecursionError):
            raise Refusal('request', 'A request is one JSON object.')
        who = caller(peer.pid, peer.uid, hermes_uid)
        peer.check()
        reply = dispatch(req, who, peer)
    except (Refusal, ce_peer.Refusal) as r:
        reply = {'ok': False, 'error': r.code, 'message': str(r)}
    except ValueError as e:
        reply = {'ok': False, 'error': 'invalid', 'message': str(e)[:400]}
    except Exception as e:
        reply = {'ok': False, 'error': 'internal', 'message': type(e).__name__}
    finally:
        if peer is not None:
            peer.close()
    text = json.dumps(reply)
    if len(text) > hp.REPLY_LIMIT:
        text = json.dumps({'ok': False, 'error': 'reply', 'message': 'The result exceeded the reply limit; narrow the request.'})
    try:
        conn.sendall((text + '\n').encode())
    except OSError:
        pass
    conn.close()
    return 0
