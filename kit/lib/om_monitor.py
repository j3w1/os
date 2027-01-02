"""The CE monitor: one deterministic sweep, one incident state, one outbox.

om-monitor.timer starts om-monitor.service three minutes after boot and then every five minutes
(± 30 s); om-hermes.service and om-telegram-relay.service start it at once when they fail. It is a
root oneshot whose start condition (`om-monitor active`) is the administrator store's monitoring
state: before setup turns monitoring on, and after any deliberate stop, nothing runs.
The dependent om-projection.{timer,path} units run the oneshot om-projection.service hot
snapshot publisher (`om-monitor project-status`) without running GitHub or Git subprocesses;
om-projection-inputs.timer starts om-projection-inputs.service (`om-monitor refresh-inputs`)
to refresh the cached GitHub and Git inputs on its own 5-minute cadence outside `om.lock`, while
the dependent resident om-comms.service (`om-monitor comms-daemon`, Nice=15, MemoryMax=64M) tails
Orca's WAL into /run/om-admin/om/comms.ndjson.

One sweep:
1. collects facts from the collectors CE already has (host check, update status, the Hermes
   lifecycle, the relay, the operation store, secrets, edge). A collector that cannot
   answer is a blind spot, and a blind spot is an incident of its own;
2. judges them: a deferred target, the owner's CLI hand-back, and a real held lock or a running
   operation suppress; a dominant fault coalesces its dependents;
3. advances one record per stable key (resource/condition, never free text): DNS after two bad
   sweeps, other FAIL notifies at once,
   WARN and UNKNOWN after four sweeps, recovery after four good ones, and flapping is said once;
4. renders what changed once (om_report) into the outbox and sends it through the relay;
5. for an open incident: the accepted routine repair rule through admission as the monitor peer,
   with persisted backoff, and otherwise one coalesced observation notice to the existing Director.

Every request the monitor makes names itself with a client_ref that is new per sweep and target (per
attempt for a repair): admission returns the earlier operation for a reused one.

A healthy sweep imports no Hermes module and sends no message. Escalation is bounded,
model-free data in the existing work records; it grants no authority and never starts a role. Legacy
investigations already recorded as running are reconciled read-only, with their history kept.
"""
from __future__ import annotations

import argparse
import bisect
import concurrent.futures
import contextlib
import copy
import dataclasses
import datetime as dt
import errno
import fcntl
import functools
import hashlib
import heapq
import html
import json
import math
import os
import pathlib
import re
import secrets
import stat as stat_mod
import subprocess
import sys
import tempfile
import threading
import time

import om_admin_store as st
import om_core as c
import om_report as rp

ROOT = c.VAR / 'monitor'
NEON_REFUSAL_FINDINGS = 'neon-refusal-findings.json'
NEON_REFUSAL_SCHEMA = 'ce-neon-refusal-findings/v1'
NEON_REFUSAL_MAX_ENTRIES = 32
NEON_REFUSAL_MAX_BYTES = 32 * 1024
SCHEMA = 1
PROFILE = {'profile': 'om-monitor/1', 'interval_s': 300, 'investigate': True, 'investigations_per_day': 3,
           'anchor': True}
PYTHON = '/usr/bin/python3'
ENTRY = c.INSTALLED / 'bin/omctl'

WARN_SWEEPS = 4                  # same wall-clock intent at the five-minute cadence
RECOVER_SWEEPS = 4               # four consecutive good sweeps
FLAP_WINDOW = 24                 # verdicts kept per key: two hours of sweeps
FLAP_CHANGES = 5                 # this many changes inside the window is flapping
FLAP_SETTLED = 1                 # at most this many changes inside the window: settled again
STALE_POLL_S = 300               # a relay that has not polled Telegram for this long is not known to work
REPAIR_BACKOFF_S = (600, 1800, 5400)
REPAIR_ATTEMPTS = 3
#: Conditions an earlier release reported and no collector reports now. An incident an update leaves open on one
#: is dropped when the state is loaded: nothing can observe it again, so it would otherwise stay open for ever.
RETIRED_KEYS = ('dev/capacity-runtime', 'dev/scratch-sweep', 'dev/codex-quota', 'pod/doctor', 'orca/runs', 'ret/status')
OUTBOX_KEEP = 50
OUTBOX_MAX_AGE_S = 24 * 3600
OUTBOX_RECOVERED_AGE_S = 3600
LEGACY_NOTICE_INCIDENT = re.compile(r' · (inc-[0-9a-f]{8}) · sw-[0-9a-f]{8}</i>\Z')
WATCH_TRIES = 3      # Watch: sweeps an unproved wake/op mail is read back before it is dropped
AFK_LATE_SECONDS = 10 * 60
WATCH_READ_S = 6     # Watch: seconds one GitHub read may take in a sweep
POD_LIST_S = 10      # Watch: one `pod status --all`. The confined runner leaves the command itself less than half (#1292)
WATCH_READS = 3      # Watch: such reads a hanging service can cost a sweep; mail never waits for more
WATCH_BUDGET_S = 150 # Watch: its share of one sweep; the CI-wake turn at its start leaves the last 50 s (#1293)
SEAT_READERS = 4     # Watch: seats the usage-limit search reads at once (#1293)
WATCH_CI_BATCH_LIMIT = 100  # Watch: recent runs read per repo in one `gh run list` call (#1268)
UNKNOWN_WAKE_S = 1800  # Watch: unknown operations wake the Director in one grouped mail, then every 30 minutes (#649)
CHECKOUT_NEWER_HOLD_S = 1800  # Watch: hold CHECKOUT_NEWER for 30 minutes with no active cut/install job before mailing lead (#1102)
BOUNDARY_RERUN_HOLD_S = 1800  # Watch: hold post-install hermes/boundary UNKNOWN for 30 minutes before alerting (#1377)
OM_RETRY_S = 120
OM_INCOMPLETE_RETRY_S = 180
OM_INTERRUPTED_RETRY_S = 180 + OM_RETRY_S  # project-status unit timeout plus the retry delay
UNKNOWN_WAKE_LIST = 15  # Watch: operations one grouped unknown-operation wake names; the rest are counted (#649)
READY_WAKE_LIST = 15    # Bound the findings on a Watch wake.
FORMER_COORDINATOR_TERMINALS = 8  # Watch: the newest former terminals of one running coordinator (#199)
REPLACED_MAIL_BUDGET_S = 10.0  # Watch: total wall-clock seconds spent checking replaced mailboxes in one pass (#176)
WATCH_READY_MAX_BYTES = 256 * 1024
SCRATCH_ROUND = c.SCRATCH_ROUND
_DEFAULT_HOME_AT_IMPORT = c.HOME


def _default_orca_db() -> pathlib.Path:
    if c.HOME != _DEFAULT_HOME_AT_IMPORT:
        return c.HOME / '.config' / 'orca' / 'orchestration.db'
    configured = getattr(c, 'ORCA_DB', None)
    if configured is not None:
        return pathlib.Path(configured)
    return c.HOME / '.config' / 'orca' / 'orchestration.db'


def _truncate_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode('utf-8')
    if len(raw) <= max_bytes:
        return text
    if max_bytes <= 0:
        return ''
    if max_bytes <= 3:
        return raw[:max_bytes].decode('utf-8', errors='ignore')
    cut = raw[:max_bytes - 3].decode('utf-8', errors='ignore')
    return cut + '...'


WATCH_STANDSTILL_CODE = (
    'import json, sys; sys.path.insert(0, sys.argv[1]); '
    'from om_monitor import standstill_logs; '
    'print(json.dumps(standstill_logs(float(sys.argv[2]), json.loads(sys.stdin.buffer.read() or b"null"))))'
)
WATCH_PRIORITY_CODE = (
    'import json, sys; sys.path.insert(0, sys.argv[1]); '
    'from om_priority import watch_priority; '
    'print(json.dumps(watch_priority(int(sys.argv[2]), float(sys.argv[3])), ensure_ascii=False))'
)
WATCH_DELIVERY_PRESSURE_CODE = (
    'import json, sys; sys.path.insert(0, sys.argv[1]); '
    'from om_delivery_admission import observe_watch_pressure; '
    'from om_peer import Refusal; from om_start_ready import StartReadyRefused\n'
    'try:\n'
    '    result = observe_watch_pressure(int(sys.argv[2]), int(sys.argv[3]), tuple(json.loads(sys.argv[4])))\n'
    'except (Refusal, StartReadyRefused) as error:\n'
    '    print(json.dumps({"ok": False, "code": error.code}))\n'
    'except (OSError, ValueError, RecursionError):\n'
    '    print(json.dumps({"ok": False, "code": "pressure_observation_unavailable"}))\n'
    'else:\n'
    '    print(json.dumps({"ok": True, **result}))'
)
WATCH_LOOK_SECONDS = 60             # How long one step may go on looking at one more worktree with a stuck tab.
WATCH_LOOK_AGAIN_SECONDS = 60       # Two looks at the same stuck tab are at least this far apart.
WATCH_STUCK_SECONDS = 24 * 3600     # How long a job with a stuck tab is left out before it is looked for afresh.
WATCH_UNREAD_SECONDS = 1800         # A look that names no tab may be a passing fault of Orca: no mail before this.
WATCH_READY_START_CODE = (
    'import contextlib, json, sys; sys.path.insert(0, sys.argv[1]); '
    'import om_pod_reads as pod_reads; '
    'from om_start_ready import prepare_watch_start, record_watch_start_failure, submit_watch_start; '
    '\nwith contextlib.redirect_stdout(sys.stderr):\n'
    '    try:\n'
    '        if len(sys.argv) in (3, 4, 5):\n'
    '            ext = pod_reads.loads(sys.argv[3], parse_int=pod_reads._bounded_int) if len(sys.argv) > 3 else None\n'
    '            look = json.loads(sys.argv[4]) if len(sys.argv) == 5 else {}\n'
    '            result = prepare_watch_start(sys.argv[2], external_handoff_hops=ext, **look)[1]\n'
    '        elif len(sys.argv) == 6 and sys.argv[3] == "--fail":\n'
    '            result = record_watch_start_failure(int(sys.argv[4]), sys.argv[2], sys.argv[5])\n'
    '        else:\n'
    '            binding = pod_reads.loads(sys.argv[4], parse_int=pod_reads._bounded_int)\n'
    '            result = submit_watch_start(int(sys.argv[3]), sys.argv[2], binding, sys.argv[5])\n'
    '    except (ValueError, RecursionError):\n'
    '        result = {"ok": False, "code": "watch_restart_state_unreadable"}\n'
    'out = dict(result) if result["ok"] else {"ok": False, "code": result["code"]}\n'
    'if not result["ok"] and isinstance(result.get("message"), str):\n'
    '    msg = " ".join("".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in result["message"]).split())[:240]\n'
    '    if msg: out["message"] = msg\n'
    'if not result["ok"] and result.get("damaged"):\n'
    '    out["damaged"] = result["damaged"]\n'
    'if not result["ok"] and result.get("damaged_more"):\n'
    '    out["damaged_more"] = result["damaged_more"]\n'
    'if not result["ok"] and result.get("unseen"):\n'
    '    out["unseen"] = result["unseen"]\n'
    'if type(result.get("eligible")) is int:\n'
    '    out["eligible"] = result["eligible"]\n'
    'if result.get("weekly_error"):\n'
    '    out["weekly_recorded"] = False\n'
    '    out["weekly_error"] = result["weekly_error"]\n'
    '    if "weekly_error_at" in result: out["weekly_error_at"] = result["weekly_error_at"]\n'
    'print(json.dumps(out))'
)
WATCH_RESTART_STOPPED_CODE = (
    'import contextlib, json, sys; sys.path.insert(0, sys.argv[1]); '
    'import om_pod_reads as pod_reads; '
    'from om_resume_stopped import prepare_watch_restart, submit_watch_restart; '
    '\nwith contextlib.redirect_stdout(sys.stderr):\n'
    '    try:\n'
    '        if len(sys.argv) in (3, 4, 5):\n'
    '            ext = pod_reads.loads(sys.argv[3], parse_int=pod_reads._bounded_int) if len(sys.argv) > 3 else None\n'
    '            look = json.loads(sys.argv[4]) if len(sys.argv) == 5 else {}\n'
    '            result = prepare_watch_restart(sys.argv[2], external_handoff_hops=ext, **look)[1]\n'
    '        else:\n'
    '            ext = pod_reads.loads(sys.argv[6], parse_int=pod_reads._bounded_int) if len(sys.argv) == 7 else None\n'
    '            binding = pod_reads.loads(sys.argv[4], parse_int=pod_reads._bounded_int)\n'
    '            result = submit_watch_restart(sys.argv[3], sys.argv[2], binding, sys.argv[5], external_handoff_hops=ext)\n'
    '    except (ValueError, RecursionError):\n'
    '        result = {"ok": False, "code": "watch_restart_state_unreadable"}\n'
    'print(json.dumps(result if result["ok"] else {k: result[k] for k in ("ok", "code", "passed", "never_started", "never_started_more", "unseen") if k in result}))'
)
WATCH_QUOTA_RESUME_CODE = (
    'import contextlib, json, sys; sys.path.insert(0, sys.argv[1]); '
    'import om_coordinator_launch as launch\n'
    'req = json.loads(sys.argv[2])\n'
    'with contextlib.redirect_stdout(sys.stderr):\n'
    '    try:\n'
    '        result = launch.prepare_quota_resume(\n'
    '            req["worktree"], objective=req["objective"],\n'
    '            refused_reason=req["refused_reason"], refused_agent=req["refused_agent"],\n'
    '            prior_handle=req.get("prior_handle"), prior_route=req.get("prior_route"),\n'
    '            reserved_tier=req.get("reserved_tier"),\n'
    '            trigger=req.get("trigger"), run_id=req.get("run_id"),\n'
    '            pod_status_reader=((lambda w: launch._read_worktree_pod_status(w, objective=req["objective"])) if req.get("trigger") == "pane_content_refusal" else None),\n'
    '            pod_config_reader=(lambda: req["holds"]) if "holds" in req else None,\n'
    '            quota_reader=(lambda: req["quota_snapshot"]) if "quota_snapshot" in req else None,\n'
    '            claude_reader=(lambda: req["claude_reading"]) if "claude_reading" in req else None,\n'
    '            now=req.get("now"), seen=req.get("seen", ()),\n'
    '        )\n'
    '    except launch.Refused as exc:\n'
    '        result = {"ok": False, "code": exc.code}\n'
    '        if exc.nothing_started:\n'
    '            result.update(nothing_started=True, detail=exc.detail)\n'
    'print(json.dumps(result, sort_keys=True))'
)
UNKNOWN_WAKE_KEY = 'unknown-wake'  # Watch: the grouped wake's row and its mark (the last confirmed grouped wake)
OVERDUE_ANSWER_PREFIX = 'overdue-answer:'
ORPHANED_ANSWER_PREFIX = 'orphaned-answer:'
FINAL_REFUSED_ANSWER_PREFIX = 'final-refused-answer:'
FOLLOW_UP_PREFIX = 'owed-follow-up:'
OWNER_WAIT_WAKE_PREFIX = 'owner-wait-answer:'
OWNER_WAIT_ANSWER_WAKE_SECONDS = 10 * 60
UNDELIVERED_CARD_PREFIX = 'undelivered-card:'
#: Orca's lasting refusals of a reused retry id (another recipient or text under it; a request held pending since an
#: Orca restart). Every replay is refused again, so an unknown-operation wake counts it as possibly sent (#649).
REPLAY_REFUSED = frozenset({'request_mismatch', 'operation_unknown'})
#: Tiered collector cadences (in sweeps): fast=1 (every sweep), medium=2, slow=6.
COLLECTOR_CADENCE = {
    'relay': 1, 'admin': 1, 'hermes': 1,
    'host-check': 2, 'edge': 2,
    'update-status': 6, 'secrets': 6,
}

#: Conditions that require two consecutive observed bad sweeps before opening an incident.
TWO_SWEEP_CONDITIONS = frozenset({
    ('dev', 'dns'),
    ('dev', 'pressure:memory'),
})
DISK_PATHS = ('/', '/home', '/boot')
DISK_HISTORY_WINDOW_S = 24 * 3600
DISK_HISTORY_MAX_SAMPLES = 288
DISK_FORECAST_MIN_SPAN_S = 3600
DISK_FORECAST_MIN_SAMPLES = 4
DISK_FORECAST_MAX_GAP_S = 1800
DISK_FORECAST_WARN_DAYS = 7.0
DISK_FORECAST_STEADY_BPD = 1024 * 1024
DISK_FORECAST_MAX_DAYS = 3650.0
MOUNTINFO_PATH = pathlib.Path('/proc/self/mountinfo')
MOUNTINFO_MAX_BYTES = 256 * 1024
CHINA_TZ = dt.timezone(dt.timedelta(hours=8))
SPACE_SCAN_ROOT = pathlib.Path('/home') / c.OWNER
SPACE_SCAN_WINDOW_HOURS = (3, 6)
SPACE_SCAN_MAX_DEPTH = 3
SPACE_SCAN_MAX_WALK_DEPTH = 64
SPACE_SCAN_TIME_CAP_S = 15.0
SPACE_SCAN_ENTRY_CAP = 100_000
SPACE_SCAN_INODE_CAP = 50_000
SPACE_SCAN_TOP_FOLDERS = 12
SPACE_SCAN_TOP_CHILDREN = 8
SPACE_SCAN_TOP_GRANDCHILDREN = 4
SPACE_SCAN_TOP_FILES = 10
SPACE_SCAN_STALE_S = 36 * 3600
SPACE_SCAN_WORKER_MAX_OUTPUT_BYTES = 128 * 1024
SPACE_SCAN_ROOT_VIRTUAL_DIRS = frozenset({'proc', 'sys', 'dev', 'run'})
SPACE_SCAN_PODMAN_HOME_REL = '.local/share/containers'
SPACE_SCAN_PODMAN_ROOT_REL = 'var/lib/containers'
SPACE_SCAN_COLLAPSE_REL = {
    '.cache': 'Orca and agent caches',
    '.local/share/orca': 'Orca and agent caches',
    '.gemini': 'Orca and agent caches',
    '.codex': 'Orca and agent caches',
    '.claude': 'Orca and agent caches',
}
PRESSURE_MEMORY_KEY = 'dev/pressure:memory'
PRESSURE_MEMORY_SOME_WARN = 10.0
PRESSURE_FULL_WARN = 1.0
PRESSURE_MEMORY_DIAGNOSTIC_CMD = 'systemd-cgtop -m -b -n1'
PREVIEW_MAX_FILES = 200
PREVIEW_MAX_RECORD_BYTES = 64 * 1024
PREVIEW_MAX_PROBES = 32
PREVIEW_SYSTEMCTL_TIMEOUT_S = 5.0
PREVIEW_PROBE_TIMEOUT_S = 2.0
PREVIEW_PROBE_TOTAL_BUDGET_S = 10.0
PREVIEW_HEALTH_PATH_RE = re.compile(r'/[A-Za-z0-9/_.-]{0,255}\Z')

BAD = ('FAIL', 'WARN', 'UNKNOWN')
GOOD = ('PASS', 'INFO')
KEY = re.compile(r'[a-z][a-z0-9-]{0,31}/[a-z0-9][A-Za-z0-9._:@+/\\-]{0,150}\Z')
INC = re.compile(r'inc-[0-9a-f]{8}\Z')

#: Resources in the order people read them, with their names.
RESOURCES = {'dev': c.DEV_HOST, 'hermes': 'Hermes', 'relay': 'Telegram relay', 'orca': 'Orca',
             'edge': 'ce-edge', 'tailnet': 'Tailscale', 'secrets': 'Secrets',
             'admin': 'OS administrator', 'monitor': 'OS monitor'}
#: Keep the original automatic escalation exclusions, including blind spots.
NOT_INVESTIGABLE = ('hermes', 'relay', 'monitor', 'admin')

#: What people read for a condition; anything else is its own words with dashes as spaces.
LABELS = {'disk:/': 'disk space on /', 'disk:/boot': 'disk space on /boot', 'disk:/home': 'disk space on /home',
          'disk:/tmp': 'disk space on /tmp', 'inodes:/tmp': 'inodes on /tmp',
          'disk-forecast:/': 'disk forecast on /', 'disk-forecast:/boot': 'disk forecast on /boot', 'disk-forecast:/home': 'disk forecast on /home',
          'inodes:/': 'inodes on /', 'inodes:/boot': 'inodes on /boot', 'inodes:/home': 'inodes on /home',
          'memory': 'memory usage', 'pressure:memory': 'memory pressure',
          'browser-memory:browser': 'OM Browser memory',
          'oom': 'out-of-memory kills', 'clock': 'system clock',
          'firewall': 'firewall rules', 'firewall-loader': 'firewall startup', 'sshd-policy': 'SSH security policy',
          'dns': 'DNS lookup', 'failed-units': 'failed system services',
          'boundary': 'Hermes safety check', 'managed-config': 'Hermes settings',
          'listeners': 'Hermes network listeners', 'scheduled-jobs': 'Hermes scheduled jobs',
          'gateway': 'Telegram gateway',
          'nginx-config': 'nginx configuration test', 'nginx': 'nginx service', 'certificate': 'wildcard certificate',
          'tls-renewal': 'certificate renewal timer', 'preview-expiry': 'preview expiry timer',
          'gateway-expiry': 'gateway preview expiry timer',
          'release': 'installed release', 'release-integrity': 'installed release integrity',
          'release-record': 'release record', 'release-transaction': 'last release transaction',
          'config': 'managed configuration', 'toolchain': 'tool pins', 'workspace': 'project workspace',
          'custody': 'bot token custody', 'token': 'Telegram bot token', 'identity': 'Telegram bot identity',
          'upstream': 'Telegram API', 'poll': 'Telegram polling', 'reply-proof': 'Telegram reply proof',
          'backlog': 'messages waiting for Hermes', 'store': 'operation store', 'mode': 'administrator mode',
          'catalog': 'secrets catalog', 'infisical-sign-in': 'Infisical sign-in',
          'infisical-sync': 'Password Manager sync to Infisical', 'reboot-pending': 'reboot for a new kernel',
          'reachable': 'reachability', 'service': 'service status', 'address': 'Tailscale address',
          'state': 'Tailscale connection', 'ipc': 'Orca IPC', 'listener': 'Orca network listener',
          'isolation': 'Orca isolation', 'policy': 'Orca policy', 'enrolled': 'enrolment',
          'activation': 'staged release', 'backup': 'Hermes backup', 'watch': 'Watch alerts',
          'watch-restart-held': 'Watch coordinator restart'}
#: The collectors, named for people (a blind spot says which one could not answer).
COLLECTORS = {'host-check': 'host check', 'update-status': 'update status', 'secrets-status': 'secrets status',
              'secrets-broker': 'Infisical sign-in record',
              'hermes': 'Hermes lifecycle', 'hermes-backup': 'Hermes backup record',
              'relay': 'relay status', 'admin': 'operation store',
              'secrets': 'secrets status', 'edge': 'edge health',
              'pressure': 'host pressure', 'pressure-memory': 'memory pressure'}
#: The one next step the owner takes for a condition CE cannot fix itself.
OWNER_HINTS = {
    'relay/custody': ('Rotate the bot token: BotFather /revoke, then', 'sudo omctl host hermes telegram apply'),
    'relay/identity': ('The bot identity changed; accept it over SSH after checking it is yours.',
                       'sudo omctl host admin status'),
    'relay/token': ('Telegram rejects the bot token; store the current one.', 'sudo omctl host hermes telegram apply'),
    'dev/release': ('The os lead installs it with the next release.', None),
    'dev/browser-memory:browser': ('Close heavy tabs in the OM Browser viewer', None),
    'hermes/backup': ('Make a new copy; it says what stops it.', 'sudo omctl host hermes preserve apply'),
    'admin/store': ('The operation store does not match its anchor; every operation waits for you.',
                    'sudo omctl host admin status'),
}

#: Routine repair rules: condition key -> (class R capability, its inputs): routine upkeep the monitor
#: runs on its own standing authority while CE is set up and running (bounded attempts, then escalation).
REPAIRS = {
    'dev/failed-unit:om-project-audit.service': ('dev.unit.start', {'unit': 'om-project-audit.service'}),
    'dev/failed-unit:om-preview-local-expire.service': ('dev.unit.start', {'unit': 'om-preview-local-expire.service'}),
}

#: Problems an agent has to handle: the Director gets one mail per problem (tell_director, #1351).
AGENT_KEYS = frozenset({'secrets/infisical-sign-in', 'secrets/infisical-sync'})
TOLD_PREFIX = 'director-told:'

#: Suppression scopes (key prefixes). Only a lock the kernel says is held, an operation the store
#: says is running, the owner's verified CLI hand-back or a deferred target suppresses anything.
RELEASE_SCOPE = ('dev/release', 'dev/toolchain', 'dev/config', 'dev/workspace', 'dev/service:', 'dev/timer:',
                 'dev/failed-unit:', 'dev/failed-units', 'hermes/', 'relay/', 'orca/', 'tailnet/')
HERMES_SCOPE = ('hermes/', 'relay/backlog')
OP_SCOPES = {'release:dev': RELEASE_SCOPE, 'pkg:dev': RELEASE_SCOPE, 'hermes': HERMES_SCOPE, 'orca': (
                 'orca/', 'dev/failed-unit:orca-serve.service', 'dev/failed-unit:om-orca-restart-report.service'),
             'edge:nginx': ('edge/nginx',)}
#: R5 (#1302): alert-wait window during an update, restart or reboot (stored end time, at most 20 min).
RESTART_WINDOW_MAX_S = 20 * 60
_ORCA_RESTART_UNITS = (
    'orca/',
    'dev/failed-unit:orca-serve.service',
    'dev/failed-unit:om-orca-restart-report.service',
)
_MAINTENANCE_NEVER_SUPPRESS = (
    'dev/disk:', 'dev/inodes:', 'dev/disk-forecast:',
    'dev/firewall', 'dev/firewall-loader', 'dev/sshd-policy',
    'secrets/', 'relay/custody', 'relay/identity', 'relay/token',
    'admin/', 'backup/', 'dev/backup', 'money/', 'billing/',
)
_RESTART_NEVER_SUPPRESS = _MAINTENANCE_NEVER_SUPPRESS + ('edge/',)
_RESTART_UNITS_BY_ACTION = {
    'restart': _ORCA_RESTART_UNITS,
    'update': _ORCA_RESTART_UNITS,
    'reboot': (
        'orca/',
        'hermes/',
        'relay/',
        'tailnet/',
        'dev/service:',
        'dev/failed-unit:orca-serve.service',
        'dev/failed-unit:om-orca-restart-report.service',
        'dev/failed-unit:om-telegram-relay.service',
        'dev/failed-unit:om-hermes.service',
        'dev/failed-unit:om-browser.service',
        'dev/failed-unit:om-browser-controller.service',
        'dev/failed-unit:om-browser-display.service',
        'dev/failed-unit:om-browser-session.service',
        'dev/failed-unit:om-comms.service',
        'dev/failed-unit:om-projection.service',
        'dev/failed-unit:om-projection-inputs.service',
    ),
}
_RESTART_UNITS_BY_ACTION['system'] = _RESTART_UNITS_BY_ACTION['reboot']
_RESTART_ACTIVE_OP_STATES = frozenset({'starting', 'running', 'cancel-requested', 'succeeded', 'completed-after-cancel'})
#: A dominant fault and the checks it hides (coalesced dependents). Most dominant first.
DOMINANCE = (
    ('secrets/infisical-sign-in', ('secrets/infisical-sync',)),   # one refused sign-in is said once
    ('edge/reachable', ('edge/',)),
    ('relay/service', ('relay/',)),
    ('relay/upstream', ('relay/backlog', 'relay/poll')),
    ('hermes/gateway', ('hermes/', 'relay/backlog')),
    ('orca/service', ('orca/',)),
    ('tailnet/service', ('tailnet/',)),
)


def lock_scopes() -> dict:
    import om_hermes_paths as hp
    return {c.LOCKS['release']: RELEASE_SCOPE, c.LOCKS['orca']: _ORCA_RESTART_UNITS, hp.LOCK: HERMES_SCOPE,
            c.LOCKS['projects']: ('dev/workspace',)}


def iso(epoch) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat(timespec='seconds')


def _ci_attempt(ci):
    """Positive integer attempt from `gh run view --json attempt`, or None when missing/invalid."""
    raw = ci.get('attempt') if isinstance(ci, dict) else None
    return raw if type(raw) is int and raw >= 1 else None


def _ci_wake_mark(key, mark):
    """Exact durable CI completion mark (`wake:<digest>:<attempt>`) for a CI completion row, else None."""
    if not (isinstance(key, str) and key.startswith('wake:') and isinstance(mark, str)):
        return None
    suffix = mark[len(key) + 1:] if mark.startswith(key + ':') else ''
    return mark if re.fullmatch(r'[1-9][0-9]*', suffix) else None


def _sweep_mail_marks(key, mark):
    """Return the confirmed and dropped marks for these receipt-verified Watch rows."""
    if not isinstance(key, str):
        return None, None
    if not isinstance(mark, str) or mark != key:
        return None, None
    if key.startswith('sweep-wake:'):
        return key, 'sweep-wake-dropped:' + key[len('sweep-wake:'):]
    if key.startswith('standstill:'):
        return key, None
    if key.startswith('director-launch:'):
        return key, 'director-launch-dropped:' + key[len('director-launch:'):]
    if key.startswith('lead-mail-hook:'):
        return key, 'lead-mail-hook-dropped:' + key[len('lead-mail-hook:'):]
    if key.startswith('lead-mail-hook-ratio:'):
        return key, 'lead-mail-hook-ratio-dropped:' + key[len('lead-mail-hook-ratio:'):]
    if key.startswith('scratch-round:'):
        return key, 'scratch-round-dropped:' + key[len('scratch-round:'):]
    if key.startswith('edge-result:'):
        return key, 'edge-result-dropped:' + key[len('edge-result:'):]
    if key.startswith(TOLD_PREFIX):
        return key, 'director-told-dropped:' + key[len(TOLD_PREFIX):]
    if key.startswith('checkout-newer:'):
        return key, 'checkout-newer-dropped:' + key[len('checkout-newer:'):]
    if key.startswith('seat-blocked:'):
        return key, 'seat-blocked-dropped:' + key[len('seat-blocked:'):]
    if key.startswith('limit-menu:'):
        return key, 'limit-menu-dropped:' + key[len('limit-menu:'):]
    if key.startswith('pod-afk-select:'):
        return key, 'pod-afk-select-dropped:' + key[len('pod-afk-select:'):]
    if key.startswith('pod-afk-claim:'):
        return key, 'pod-afk-claim-dropped:' + key[len('pod-afk-claim:'):]
    if key.startswith('pod-afk-wait:'):
        return key, 'pod-afk-wait-dropped:' + key[len('pod-afk-wait:'):]
    if key.startswith('afk-reask:'):
        return key, 'afk-reask-dropped:' + key[len('afk-reask:'):]
    if key.startswith(('replaced-mail:', 'unread-action:')):
        return key, None
    return None, None


def _parse_mail_timestamp(value) -> float | None:
    if type(value) in (int, float):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        return ts if ts > 0 else None
    if isinstance(value, str) and value.strip():
        try:
            return dt.datetime.fromisoformat(value.strip().replace('Z', '+00:00')).timestamp()
        except ValueError:
            return None
    return None


def _format_mail_age(timestamps: list[float], now: float) -> str:
    if not timestamps:
        return 'unknown age'
    age = max(0.0, now - min(timestamps))
    if age < 60:
        return '<1m'
    if age < 3600:
        return f'{int(age // 60)}m'
    if age < 86400:
        return f'{int(age // 3600)}h'
    return f'{int(age // 86400)}d'


def _parse_replaced_inbox(reply) -> tuple[list[dict], bool] | None:
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        return None
    result = reply.get('result')
    messages = result.get('messages') if isinstance(result, dict) else None
    if not isinstance(messages, list):
        return None
    hit_cap = len(messages) >= 200
    unread: list[dict] = []
    for item in messages:
        if not isinstance(item, dict):
            return None
        handled = item.get('handled')
        read_flag = item.get('read')
        if not isinstance(handled, bool) and read_flag not in (0, 1):
            return None
        is_unread = (handled is False) if isinstance(handled, bool) else (read_flag == 0)
        if not is_unread:
            continue
        msg_id = item.get('id')
        if not isinstance(msg_id, str) or not msg_id.strip():
            return None
        unread.append({
            'id': msg_id.strip(),
            'ts': _parse_mail_timestamp(item.get('createdAt') or item.get('created_at') or item.get('at')),
        })
    return unread, hit_cap


_BOX_BORDER_CHARS = '╭╮╰╯│┃┌┐└┘─═━┠┨┣┫├┤┼ \t\r'
_BLOCKED_SEAT_HEADER_RE = re.compile(
    r'(?:'
    r'how\s+is\s+[a-z0-9 _.-]{1,40}\s+doing\b'
    r"|how(?:'s|\s+is)\s+the\s+cli\s+experience\b"
    r'|how\s+was\s+(?:this|your)\s+(?:session|response|experience|conversation)\b'
    r'|how\s+satisfied\s+are\s+you\b'
    r'|(?:(?:agent|quick|session|user)\s+)?feedback\s+survey\b'
    r'|rate\s+(?:this|your)\s+(?:session|response|experience|interaction)\b'
    r'|(?:share|give|submit|send)\s+(?:us\s+)?(?:your\s+)?feedback\b'
    r'|help\s+us\s+improve\b'
    r'|would\s+you\s+like\s+to\s+(?:share|give|submit|send)\s+feedback\b'
    r'|do\s+you\s+trust\s+(?:the\s+files\s+in\s+)?this\s+(?:folder|directory|workspace)\b'
    r'|trust\s+this\s+(?:folder|directory|workspace)\b'
    r'|accept\s+(?:the\s+)?(?:terms|license|agreement)\b'
    r'|(?:select|choose)\s+an\s+option\b'
    r')',
    re.I,
)
_BLOCKED_SEAT_CONTROL_RE = re.compile(
    r'(?:'
    r'(?:^|\s)(?:\[[0-9]\]|[0-9][\.\):])\s*(?:bad|fine|good|poor|great|okay|dismiss|skip|not\s+now|yes|no|cancel|'
    r'continue|proceed|exit|allow|deny|accept|decline|very\s+satisfied|satisfied|neutral|dissatisfied)\b'
    r'|\besc(?:ape)?(?:\s+to)?\s+(?:dismiss|cancel|close|skip|exit)\b'
    r'|\bpress\s+(?:esc|enter|[0-9]\s*[-–]\s*[0-9])\b'
    r'|\benter\s+to\s+(?:select|confirm|submit|continue)\b'
    r'|\b(?:use\s+)?(?:arrow\s+keys|↑/↓)\s+to\s+(?:navigate|select|move)\b'
    r'|\[(?:y/n|n/y)\]|\((?:y/n|n/y)\)'
    r')',
    re.I,
)
_BLOCKED_SEAT_CODE_PREFIX_RE = re.compile(r'^(?:>|#|//|def\s|class\s|assert\b|FAIL:|ERROR:|•\s|└\s|├\s)')
_BLOCKED_SEAT_PASSIVE_FOOTER_RE = re.compile(
    r'^(?:'
    r'\?\s+for\s+shortcuts(?:\s+.*)?'
    r'|←\s+for\s+agents(?:\s*·.*)?'
    r'|(?:gpt|gemini|claude|o\d)[\w.\- ]*·.*'
    r'|\d{1,3}%\s+context\s+left.*'
    r'|context\s+\d{1,3}%\s+used.*'
    r')$',
    re.I,
)
WATCH_MAX_PANE_READS = 24
LIMIT_MENU_SETTLE_SECONDS = 1.0      # Claude redraws its screen after the Escape
WATCH_MAX_BLOCKED_SEAT_EPISODES = 128


def extract_blocked_seat_prompt(screen_text) -> str | None:
    """Return bounded, redacted prompt text when a rendered seat screen is actively held by a survey or modal prompt."""
    if not isinstance(screen_text, str) or not screen_text.strip():
        return None
    import om_quota_handoff as qh
    import om_redact

    if qh.extract_content_refusal_banner(screen_text) is not None:
        return None
    raw_lines, skip_mask, _ = qh._strip_screen_and_mask(screen_text)

    # Reject if a normal idle Codex composer prompt is active at the bottom of the screen.
    cursor = len(raw_lines) - 1
    while cursor >= 0 and qh._is_codex_post_prompt_chrome(raw_lines[cursor]):
        cursor -= 1
    if cursor >= 0 and qh._CODEX_IDLE_PROMPT_RE.fullmatch(raw_lines[cursor]) is not None:
        return None

    tail_lines: list[str] = []
    for idx in range(len(raw_lines) - 1, -1, -1):
        if skip_mask[idx]:
            continue
        cleaned = raw_lines[idx].strip(_BOX_BORDER_CHARS)
        if not cleaned:
            continue
        tail_lines.append(cleaned)
        if len(tail_lines) >= 18:
            break
    if not tail_lines:
        return None
    tail_lines.reverse()

    # Strip only passive TUI status/shortcut bars from the very bottom; the modal control must sit at the active bottom.
    while tail_lines and (
        qh._is_codex_post_prompt_chrome(tail_lines[-1])
        or _BLOCKED_SEAT_PASSIVE_FOOTER_RE.fullmatch(tail_lines[-1]) is not None
    ):
        tail_lines.pop()
    if not tail_lines:
        return None

    last_idx = len(tail_lines) - 1
    if (_BLOCKED_SEAT_CODE_PREFIX_RE.match(tail_lines[last_idx])
            or _BLOCKED_SEAT_CONTROL_RE.search(tail_lines[last_idx]) is None):
        return None

    header_pos = None
    for pos in range(last_idx, max(-1, last_idx - 9), -1):
        line = tail_lines[pos]
        if _BLOCKED_SEAT_CODE_PREFIX_RE.match(line):
            continue
        if line.count('`') % 2 == 1 or line.count('"') % 2 == 1:
            continue
        if _BLOCKED_SEAT_HEADER_RE.search(line) is not None:
            header_pos = pos
            break
    if header_pos is None:
        return None

    control_indices = [
        pos for pos in range(header_pos, last_idx + 1)
        if not _BLOCKED_SEAT_CODE_PREFIX_RE.match(tail_lines[pos])
        and _BLOCKED_SEAT_CONTROL_RE.search(tail_lines[pos]) is not None
    ]
    if not control_indices or max(control_indices) != last_idx:
        return None

    snippet_parts: list[str] = []
    for pos in range(header_pos, last_idx + 1):
        if pos == header_pos or pos in control_indices or len(snippet_parts) < 4:
            snippet_parts.append(' '.join(tail_lines[pos].split()))
        if len(snippet_parts) >= 5:
            break
    raw_snippet = ' | '.join(part for part in snippet_parts if part)
    redacted, _ = om_redact.sanitize(raw_snippet)
    collapsed = ' '.join(redacted.split()).strip()
    if not collapsed:
        return None
    return collapsed[:240]


def _wake_dropped_mark(mark):
    return 'wake-dropped:' + mark[5:] if isinstance(mark, str) and mark.startswith('wake:') else None


def _stale_wake_marks(key, row):
    marks = row.get('stale_marks')
    if (key.startswith('wake:') and row.get('state') == 'sending'
            and isinstance(marks, list) and len(marks) <= READY_WAKE_LIST
            and all(isinstance(mark, str) and re.fullmatch(r'sha256:[0-9a-f]{64}', mark) for mark in marks)):
        return marks
    return ()


def _valid_passed_restarts(rows):
    """The restarts Watch's owner unit passed over: objective, code and, for an open old tab, where it is (#1334)."""
    from om_resume_stopped import OBJECTIVE_ID_RE, WATCH_RESTART_TRIES

    def text(value, pattern):
        return isinstance(value, str) and re.fullmatch(pattern, value) is not None

    return (isinstance(rows, list) and 0 < len(rows) <= WATCH_RESTART_TRIES
            and all(isinstance(row, dict) and {'objective', 'code'} <= set(row) <= {'objective', 'code', 'tab'}
                    and isinstance(row['objective'], str) and OBJECTIVE_ID_RE.fullmatch(row['objective'])
                    and text(row['code'], r'[a-z0-9_]{1,48}')
                    and ('tab' not in row or (isinstance(row['tab'], dict) and set(row['tab']) == {'handle', 'worktree'}
                                              and text(row['tab']['handle'], r'term_[A-Za-z0-9_-]{1,80}')
                                              and text(row['tab']['worktree'], r'/[^\x00-\x1f\x7f]{1,400}')))
                    for row in rows))


def _valid_unseen(row):
    """The one worktree that Watch's owner unit asks Watch to look at before it opens a tab there (#1304)."""
    from om_resume_stopped import OBJECTIVE_ID_RE

    return (isinstance(row, dict) and {'job', 'worktree'} <= set(row) <= {'job', 'worktree', 'made'}
            and isinstance(row['job'], str) and OBJECTIVE_ID_RE.fullmatch(row['job']) is not None
            and isinstance(row['worktree'], str) and row.get('made') in (None, True)
            and pathlib.Path(row['worktree']).parent == c.HOME / 'worktrees' / 'os'
            and pathlib.Path(row['worktree']).name not in ('', '.', '..'))


def _valid_more(count):
    return type(count) is int and 0 <= count < 10_000


def _valid_never_started(rows):
    """The jobs without a Run that Watch's owner unit left alone (#1304)."""
    from om_resume_stopped import OBJECTIVE_ID_RE, WATCH_NEVER_STARTED_ROWS

    return (isinstance(rows, list) and 0 < len(rows) <= WATCH_NEVER_STARTED_ROWS
            and all(isinstance(row, str) and OBJECTIVE_ID_RE.fullmatch(row) for row in rows))


def _valid_refusal_message(text):
    return (isinstance(text, str) and 0 < len(text) <= 240
            and all(ord(ch) >= 32 and ord(ch) != 127 for ch in text))


def _valid_damaged_records(rows):
    from om_start_ready import WATCH_DAMAGED_ROWS

    return (isinstance(rows, list) and 0 < len(rows) <= WATCH_DAMAGED_ROWS
            and all(isinstance(row, dict) and set(row) == {'issue', 'record', 'detail'}
                    and type(row['issue']) is int and 1 <= row['issue'] <= 9_999_999
                    and isinstance(row['record'], str)
                    and re.fullmatch(r'(?:[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/)?issue-[1-9][0-9]{0,6}\.json', row['record'])
                    and isinstance(row['detail'], str) and 0 < len(row['detail']) <= 160
                    and all(ord(ch) >= 32 and ord(ch) != 127 for ch in row['detail'])
                    for row in rows))


START_READY_REFUSAL_MAIL_CODES = frozenset({'start_ready_state_unreadable'})
START_READY_ACTIVE_MAX = 64


def _clean_start_ready_active(raw):
    """Sanitize bounded active start-ready refusal/damaged tracking kept outside expiring `seen` marks (#255)."""
    if not isinstance(raw, dict):
        return {}
    cleaned = {}
    for proj, entries in list(raw.items())[:START_READY_ACTIVE_MAX]:
        if not isinstance(proj, str) or not proj or not isinstance(entries, dict):
            continue
        kept = {
            rid: mark
            for rid, mark in list(entries.items())[:START_READY_ACTIVE_MAX]
            if isinstance(rid, str) and rid.startswith(('refusal:', 'damaged:'))
            and isinstance(mark, str)
            and (re.fullmatch(r'[0-9a-f]{32}', mark) is not None or mark.startswith('seat-blocked:'))
        }
        if kept:
            cleaned[proj] = kept
    return cleaned


def watch_change(store, mutate, now=None, *, blocking=True, admission=False, before_replace=None):
    """Watch's one small record, `watch.json` in the admin store under its lock, so the service that takes
    `tasks wake` and the sweep both write it: `since`, `rows` (a waiting wake or a mail being sent; a finished row
    is deleted) and `seen` (when a CI wake fired, or `wake-dropped:` when an attempted CI wake was dropped without
    delivery proof). A malformed row or mark is dropped when the record is read and
    the others are kept. Unreadable as a whole, Watch starts fresh from now. An `unknown:OP` mark is when the
    Director's last wake naming that unknown operation was confirmed sent, and the `unknown-wake` mark when the last
    grouped unknown-operation wake was (#649). An `overdue-answer:CARD` mark settles that card's alert
    after confirmed delivery or suppression as historical, and an `owner-wait-answer:CARD` mark records a
    verified owner-card wake delivered to its waiting seat."""
    path = store.root / 'watch.json'
    aside = path.with_name('watch.json.unreadable')
    marks = {'wake': (int, float), 'wake-dropped': (int, float), 'unknown': (int, float),
             UNKNOWN_WAKE_KEY: (int, float), 'overdue-answer': (int, float), 'orphaned-answer': (int, float),
             'final-refused-answer': (int, float),
             FOLLOW_UP_PREFIX.rstrip(':'): (int, float),
             'sweep-wake': (int, float), 'sweep-wake-dropped': (int, float),
             'standstill': (int, float),
             'director-launch': (int, float), 'director-launch-dropped': (int, float),
             'lead-mail-hook': (int, float), 'lead-mail-hook-dropped': (int, float),
             'lead-mail-hook-ratio': (int, float), 'lead-mail-hook-ratio-dropped': (int, float),
             'lead-ask': (int, float), 'waiting-issues': (int, float), 'lead-place': (int, float),
             'scratch-round': (int, float), 'scratch-round-dropped': (int, float),
             'edge-result': (int, float), 'edge-result-dropped': (int, float),
             'checkout-newer': (int, float), 'checkout-newer-dropped': (int, float),
             'director-told': (int, float), 'director-told-dropped': (int, float),
             'seat-blocked': (int, float), 'seat-blocked-dropped': (int, float),
             'limit-menu': (int, float), 'limit-menu-dropped': (int, float),
             'release-wait-active': (int, float),
             OWNER_WAIT_WAKE_PREFIX.rstrip(':'): (int, float),
             'pod-afk-select': (int, float), 'pod-afk-select-dropped': (int, float),
             'pod-afk-claim': (int, float), 'pod-afk-claim-dropped': (int, float),
             'pod-afk-wait': (int, float), 'pod-afk-wait-dropped': (int, float),
             'afk-reask': (int, float), 'afk-reask-dropped': (int, float), 'afk-summary': (int, float),
             'afk-unreadable': (int, float),
             'unread-action': (int, float),
             'replaced-mail': (int, float), 'replaced-mail-dropped': (int, float)}

    def whole(key, row):
        text = lambda *names: all(isinstance(row.get(name), str) for name in names)
        number = lambda name, absent=None: type(row.get(name, absent)) in (int, float)
        if not isinstance(row, dict) or type(row.get('epoch')) is not int or not number('checked', 0):
            return False
        if row.get('state') == 'sending':
            return (text('to', 'ref', 'subject', 'body') and type(row.get('reads', 0)) is int
                    and isinstance(row.get('send', {}), dict))
        return row.get('state') == 'waiting' and text('run') and (
            number('due') if 'due' in row else
            (text('dispatch') and number('expires')) if 'dispatch' in row else
            text('ci_run', 'repository') and number('expires'))

    lock = st.admission_lock(store) if (admission and blocking) else store.lock(_blocking=blocking)
    with lock:
        try:
            watch = st.read_json(path)
            if (not isinstance(watch, dict) or type(watch.get('since')) not in (int, float)
                    or any(not isinstance(watch.get(name), dict) for name in ('rows', 'seen'))):
                raise ValueError('watch')
            # Watch no longer sends late CI wake mails (#1293), sidebar findings (#1314), unread-worker wakes
            # (#1334), refused-worker wakes (#1334), or bad-address notices (#1322): what an earlier release
            # still had queued for them is never sent and its retired state is dropped cleanly.
            # Retired reports are not live mail or corrupt data. Keep unrelated wakes and receipts.
            for key in ('pending_late_ci_alarms', 'late_ci_wakes', 'empty_queue', 'applied_empty_gaps',
                        'replaced_mail_cursor', 'replaced_mail_run_cursor', 'replaced_mail_next'):
                watch.pop(key, None)
            report = watch.get('stale_waits')
            if isinstance(report, dict):
                for field in ('idle_episodes', 'unready_episodes', 'idle_complete', 'unready_complete',
                              'unready_observed_at', 'idle_episodes_bounded', 'unready_episodes_bounded'):
                    report.pop(field, None)
                if isinstance(report.get('items'), list):
                    from om_release_waits import current_wait_items
                    report['items'] = current_wait_items(report['items'])
            if 'weekly_counters' in watch:
                from om_delivery_admission import validate_weekly_counters
                weekly = validate_weekly_counters(watch['weekly_counters'])
                if weekly is not None:
                    watch['weekly_counters'] = weekly
            if 'start_ready_active' in watch:
                active_sr = _clean_start_ready_active(watch['start_ready_active'])
                if active_sr:
                    watch['start_ready_active'] = active_sr
                else:
                    watch.pop('start_ready_active', None)
            if 'standstill_search' in watch:
                cleaned_search = _clean_standstill_search(watch['standstill_search'])
                if cleaned_search:
                    watch['standstill_search'] = cleaned_search
                else:
                    watch.pop('standstill_search', None)
            if 'cut_release_red' in watch:
                cleaned_cut = _clean_cut_release_red(watch['cut_release_red'])
                if cleaned_cut:
                    watch['cut_release_red'] = cleaned_cut
                else:
                    watch.pop('cut_release_red', None)
            watch.pop('sidebar_placement_scan', None)
            watch.pop('unread_worker_pending_reports', None)
            watch.pop('bad_address_scan', None)
            watch.pop('idle_lead_cursor', None)
            for name in ('rows', 'seen'):
                watch[name] = {key: value for key, value in watch[name].items()
                               if not key.startswith((
                                   'late-ci-wake', 'empty-queue:', 'empty-queue-dropped:', 'sidebar-placement:', 'sidebar-placement-dropped:',
                                   'unread-worker-wake:', 'unread-worker-wake-failed:', 'unread-worker-wake-failed-dropped:',
                                   'worker-refusal:', 'worker-refusal-dropped:',
                                   'bad-address:', 'bad-address-dropped:', 'replaced-mail:unreadable:',
                                   'idle-lead:', 'idle-lead-dropped:', 'idle-check:', 'idle-check-dropped:',
                               ))}
            kept = {'rows': {key: row for key, row in watch['rows'].items() if whole(key, row)},
                    'seen': {key: mark for key, mark in watch['seen'].items()
                             if type(mark) in marks.get(key.split(':')[0], ())}}
            if any(len(kept[name]) != len(watch[name]) for name in kept):
                with contextlib.suppress(OSError):
                    st.write_atomic(aside, st.canonical(watch))
                watch.update(kept)
        except FileNotFoundError:
            watch = {'since': time.time() if now is None else now, 'rows': {}, 'seen': {}}
        except ValueError:
            with contextlib.suppress(OSError):
                os.replace(path, aside)
            watch = {'since': time.time() if now is None else now, 'rows': {}, 'seen': {}}
        result = mutate(watch)
        st.write_atomic(path, st.canonical(watch), before_replace=before_replace)
    return result


def watch_quiet(store, *, data=None, roles=None, epoch=None):
    """(Runs, requests) Watch never mails: a role that is not running (parked, stopped, retired)."""
    from om_roles_thin import RoleRecords
    runs = {r.get('run') for r in (RoleRecords(store).rows() if roles is None else roles) if r.get('state') != 'running'}
    return runs - {None}, set()


def watch_subject(subject, ref):
    return 'OS Watch: ' + subject + ' · ' + ref[:6]


def watch_request(ref):
    """Orca's request number of one Watch mail: sent again under it, the mail arrives once."""
    import uuid
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'ce-watch:' + ref))


def operation_body(op, outcome):
    from om_admin_capabilities import BY_ID, RETIRED
    capability = op.get('capability')
    name = f' ({capability})' if isinstance(capability, str) and (capability in BY_ID or capability in RETIRED) else ''
    return (f"{op['id']}{name} {outcome}. Read the result with "
            f"omctl tasks operation show {op['id']} --json.")


def operation_letter(op, epoch, quiet):
    """The one mail a finished operation still owes the Run that asked, or None.

    The reference follows from the operation, so its own end and Watch send the same request (#1297)."""
    proof, source = op.get('verified_caller') or {}, op.get('source') or {}
    run = ((proof.get('caller') or {}).get('target') or {}).get('run')
    run = run or (source.get('run') if source.get('kind') == 'owner-card' else None)
    if (op.get('watch') is not True or op.get('state') not in st.TERMINAL or op.get('epoch') != epoch
            or not isinstance(run, str) or run in quiet):
        return None
    settlement = st.role_settlement_label(op)
    ref = hashlib.sha256(('op:' + op['id']).encode()).hexdigest()[:12]
    return {'state': 'sending', 'to': 'run:' + run, 'epoch': epoch, 'ref': ref,
            'subject': watch_subject(op['id'] + ' ' + (settlement or op['state']), ref),
            'body': operation_body(op, settlement or 'ended ' + op['state'])}


#: Seconds that one send may take; stopping a send that hangs adds up to five. Watch sends what is not confirmed.
OPERATION_MAIL_S = 10


def mail_operation_end(store, op, *, native=None):
    """Mail the Run that asked as soon as its operation ends (#1297). True only when Orca confirmed the mail.

    Without a confirmation the operation keeps its mark, and Watch sends the same request again."""
    from om_admin_fam_pod import Native, SERVICE_SENDER, send_to_run
    if op.get('watch') is not True:
        return False
    control = store.state()
    if control.get('mode') != 'normal' or not control.get('setup') or store.foreign():
        return False
    letter = operation_letter(op, control['epoch'], watch_quiet(store)[0])
    if letter is None:
        return False
    outcome = send_to_run(native or Native('os', store=store), letter['to'], letter['subject'], letter['body'],
                          retry_request=watch_request(letter['ref']), sender_handle=SERVICE_SENDER,
                          timeout=OPERATION_MAIL_S,
                          task_deadline_ns=time.monotonic_ns() + OPERATION_MAIL_S * 1_000_000_000)
    if outcome.get('state') != 'verified':
        return False
    store.update(op['id'], lambda o: o.update(watch=False))
    return True


_CI_FAILED_CONCLUSIONS = ('failure', 'timed_out', 'startup_failure', 'action_required')
_CI_SHA = re.compile(r'^[0-9a-fA-F]{7,40}$')
_CI_MAX_FAILING_JOBS = 17


def _resolve_wake_project(repository, stored_project=None):
    """Resolve the registered OS project owning `repository`, preferring the admitted project name (#1268).

    Legacy wakes without a stored project require a unique canonical-origin match; never guesses from the
    GitHub repository basename when canonical-origin lookup returns zero matches, multiple matches, or fails.
    """
    if isinstance(stored_project, str) and stored_project:
        return stored_project
    if not isinstance(repository, str) or not repository:
        return None
    try:
        import om_hermes_broker as hb
        registered = [name for name in (c.config().get('repos') or ()) if isinstance(name, str) and c.REPO.fullmatch(name)]
        matches = []
        for name in registered:
            origin = hb.canonical_origin_repository(name)
            if not isinstance(origin, str) or not origin:
                return None  # Unavailable origin evidence prevents proving uniqueness (#1268 a3.6)
            if origin == repository:
                matches.append(name)
        return matches[0] if len(matches) == 1 else None
    except Exception:
        return None


def _ci_updated_at(ci):
    """Epoch timestamp of a GitHub Actions run's `updatedAt`, or None when missing/unparseable."""
    raw = ci.get('updatedAt') if isinstance(ci, dict) else None
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo else None


def watch_ci(native, repository, run, timeout=30):
    """GitHub's status of one Actions run, read as j3w1: {'status', 'conclusion', ...}, or None when unread."""
    rc, raw, _ = native.call(['gh', 'run', 'view', run, '--repo', repository,
                              '--json', 'status,conclusion,databaseId,attempt,updatedAt,headSha'],
                             bounded_read=True, timeout=timeout)
    try:
        found = json.loads(raw) if rc == 0 else None
    except ValueError:
        found = None
    return (found if isinstance(found, dict) and type(found.get('databaseId')) is int
            and str(found['databaseId']) == run and _ci_attempt(found) is not None else None)


def _ci_batch_runs(native, repository, timeout=30, *, limit=WATCH_CI_BATCH_LIMIT):
    """GitHub's status of up to `limit` recent Actions runs for one repository in a single call."""
    rc, raw, _ = native.call(
        ['gh', 'run', 'list', '--repo', repository, '--limit', str(limit),
         '--json', 'status,conclusion,databaseId,attempt,updatedAt,headSha'],
        bounded_read=True, timeout=timeout,
    )
    try:
        found = json.loads(raw) if rc == 0 else None
    except ValueError:
        found = None
    if not isinstance(found, list):
        return None
    by_id = {}
    for item in found:
        if isinstance(item, dict) and type(item.get('databaseId')) is int and _ci_attempt(item) is not None:
            by_id[str(item['databaseId'])] = item
    return by_id


def _ci_sha(ci):
    raw = ci.get('headSha') if isinstance(ci, dict) else None
    return raw.lower() if isinstance(raw, str) and _CI_SHA.fullmatch(raw) else None


def _ci_failing_jobs(native, repository, run, attempt, timeout=30):
    """Best-effort failing job names for one completed Actions run attempt, or None when unread."""
    rc, raw, _ = native.call(
        ['gh', 'run', 'view', run, '--repo', repository, '--attempt', str(attempt), '--json', 'jobs'],
        bounded_read=True, timeout=timeout,
    )
    try:
        found = json.loads(raw) if rc == 0 else None
    except (ValueError, RecursionError):
        return None
    if not isinstance(found, dict):
        return None
    raw_jobs = found.get('jobs')
    if not isinstance(raw_jobs, list):
        return None
    failing = []
    for job in raw_jobs:
        if (isinstance(job, dict) and job.get('conclusion') in _CI_FAILED_CONCLUSIONS
                and isinstance(job.get('name'), str)):
            name = ' '.join(''.join(ch if (ch >= ' ' and ch != '\x7f') else ' ' for ch in job['name']).split())[:80]
            if name:
                failing.append(name)
    return failing


def _ci_completion_text(ci_run, repository, conclusion, sha=None, failing_jobs=None):
    """One concise completion message with run id, repository, conclusion, optional SHA and failing jobs."""
    parts = [f'CI run {ci_run} in {repository} completed: {conclusion}.']
    if sha:
        parts.append(f'SHA: {sha}.')
    if failing_jobs:
        shown = failing_jobs[:_CI_MAX_FAILING_JOBS]
        extra = len(failing_jobs) - len(shown)
        listing = ', '.join(shown) + (f' (+{extra} more)' if extra > 0 else '')
        parts.append(f'Failing jobs: {listing}.')
    elif conclusion in _CI_FAILED_CONCLUSIONS and failing_jobs is None:
        parts.append('Failing jobs: unavailable.')
    return ' '.join(parts)


def standstill_logs(timeout, live_runs=None):
    """Fold Pod logs inside the confined owner observation. Return only ownership and closed seats."""
    import om_pod_reads as pod
    from om_admin_fam_git import GIT_SAFE

    if timeout < .001:
        return {'ok': False, 'code': 'watch_read_budget_exhausted'}

    logs, problems = pod.read_all_objective_logs(pod.pod_objectives_home())
    jobs = []
    for log in logs:
        source = log['source'] or {}
        repo = log['repository']
        if log['closed'] and (not log['run'] or live_runs is not None and log['run'] not in live_runs):
            continue
        issue = source.get('number') if source.get('repository') == repo else None
        head = None
        if not log['closed'] and log['worktree'] and log['branch']:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                head = subprocess.check_output(
                    ['git', '--no-optional-locks', *GIT_SAFE, '-C', log['worktree'], 'rev-parse', '--verify', 'HEAD'],
                    stderr=subprocess.DEVNULL, timeout=1, text=True).strip()
        jobs.append([repo, log['objective'], log['run'], log['closed'], issue, head,
                     len(log['accepted_dispatches']), c._parse_utc_timestamp(log['last_at'])])
    return {'ok': True, 'jobs': sorted(jobs), 'problems': sorted({p['namespace'] for p in problems})}


GITHUB_SEARCH_FAILURE_PHRASES = {
    'timeout': f'no answer within {WATCH_READ_S} s',
    'refused': 'GitHub refused',
    'graphql_error': 'GitHub answered with an error',
    'too_large': 'answer too large',
    'unreadable': 'unreadable answer',
    'page_incomplete': 'page incomplete',
    'no_time_left': 'no time left in this sweep',
    'too_many': 'too many heads',
}
_RETRYABLE_SEARCH_KINDS = frozenset({'timeout', 'refused', 'graphql_error'})
_HEX40 = re.compile(r'^[0-9a-f]{40}$')
_ISSUE_PART_OBJECTIVE = re.compile(r'^issue-([1-9][0-9]*)(?:-|$)')


def _clean_standstill_search(raw):
    if not isinstance(raw, dict):
        return {}
    cleaned = {}
    for project, entry in raw.items():
        if not isinstance(project, str) or not project or not isinstance(entry, dict):
            continue
        kind = entry.get('kind')
        seconds = entry.get('seconds')
        tries = entry.get('tries')
        at = entry.get('at')
        if not (isinstance(kind, str) and kind in GITHUB_SEARCH_FAILURE_PHRASES):
            continue
        if type(tries) is not int or not (0 <= tries <= 2):
            continue
        if type(seconds) not in (int, float) or type(at) not in (int, float):
            continue
        try:
            sec_f = float(seconds)
            at_f = float(at)
        except OverflowError:
            continue
        if math.isfinite(sec_f) and sec_f >= 0 and math.isfinite(at_f):
            cleaned[project] = {'kind': kind, 'seconds': round(sec_f, 3), 'tries': tries, 'at': at}
    return cleaned


def _clean_cut_release_red(raw):
    cleaned = {}
    for p, e in (raw.items() if isinstance(raw, dict) else ()):
        if (isinstance(p, str) and p and isinstance(e, dict)
                and isinstance(e.get('oid'), str) and re.fullmatch(r'[0-9a-f]{40}', e['oid'])
                and type(e.get('at')) in (int, float)
                and isinstance(e.get('text'), str) and 0 < len(e['text']) <= 512):
            try:
                if math.isfinite(float(e['at'])):
                    cleaned[p] = {'oid': e['oid'], 'at': e['at'], 'text': e['text']}
            except OverflowError:
                pass
    return cleaned


def _is_cut_release_workflow(suite) -> bool:
    path = ((suite.get('workflowRun') or {}).get('file') or {}).get('path')
    return isinstance(path, str) and (path == 'cut-release.yml' or path.endswith('/cut-release.yml'))


def _clean_workflow_name(suite) -> str:
    wrun = suite.get('workflowRun') or {}
    path = (wrun.get('file') or {}).get('path')
    for raw in ((wrun.get('workflow') or {}).get('name'),
                path.rsplit('/', 1)[-1] if isinstance(path, str) and path else '',
                (suite.get('app') or {}).get('name')):
        if isinstance(raw, str):
            clean = ' '.join(''.join(' ' if ord(ch) < 32 or ord(ch) == 127 else ch for ch in raw).split())[:80]
            if clean:
                return clean
    return ''


def _clean_run_url(suite, repo) -> str:
    url = (suite.get('workflowRun') or {}).get('url')
    if not (isinstance(url, str) and isinstance(repo, str) and '/' in repo and len(url) <= 200 and url.startswith('https://github.com/')):
        return ''
    tail, prefix = url[19:], repo + '/actions/runs/'
    return url if tail[:len(prefix)].lower() == prefix.lower() and re.fullmatch(r'[0-9]+', tail[len(prefix):]) else ''


def _format_failure_details(failures, running_keys, repo) -> str:
    parts = []
    for s in sorted(failures, key=lambda x: (_clean_workflow_name(x), _ci_updated_at(x))):
        wf_id = ((s.get('workflowRun') or {}).get('workflow') or s.get('app') or s).get('id')
        name, url = _clean_workflow_name(s), _clean_run_url(s, repo)
        part = f'{name} ({url})' if name and url else (name or url)
        if wf_id in running_keys:
            part = f'{part} (being repeated)' if part else 'being repeated'
        if part:
            parts.append(part)
    return '; '.join(parts)


def _eval_cut_release_history(target, branch_name, repo, now, open_cut_red, *, head_red_text=None):
    from om_telegram_relay import format_china_time
    freeze = lambda repeating=False: (
        (open_cut_red, ('red:' + open_cut_red['oid'], open_cut_red['text']), (now - open_cut_red['at'] >= 3600) and not repeating)
        if open_cut_red else (None, None, False))
    history = target.get('history')
    if not isinstance(history, dict) or not isinstance(history.get('nodes'), list):
        return freeze()
    open_oid, saw_incomplete, nodes = (open_cut_red['oid'] if open_cut_red else None), False, [target]
    for n in history['nodes']:
        if not isinstance(n, dict) or not isinstance(n.get('oid'), str):
            saw_incomplete = True
        elif n['oid'] != target['oid']:
            nodes.append(n)
    for cm in nodes:
        oid, cs = cm['oid'], cm.get('checkSuites')
        if not isinstance(cs, dict) or not isinstance(cs.get('nodes'), list) or len(cs['nodes']) != cs.get('totalCount'):
            if open_oid and oid == open_oid:
                return freeze()
            saw_incomplete = True
            continue
        cut_runs = [r for r in cs['nodes'] if (r.get('branch') or {}).get('name') == branch_name
                    and (r.get('checkRuns') or {}).get('totalCount', 0) > 0 and _is_cut_release_workflow(r)]
        cut_finished = [r for r in cut_runs if r.get('status') == 'COMPLETED']
        cut_running = any(r.get('status') != 'COMPLETED' for r in cut_runs)
        if not cut_finished:
            if open_oid and oid == open_oid:
                return freeze(cut_running)
            continue
        latest_cut = max(cut_finished, key=_ci_updated_at)
        conclusion = latest_cut.get('conclusion')
        if conclusion == 'SUCCESS':
            return None, None, False
        if conclusion in ('FAILURE', 'TIMED_OUT'):
            if saw_incomplete and (not open_oid or oid != open_oid):
                return freeze()
            at = _ci_updated_at(latest_cut)
            wf_id = ((latest_cut.get('workflowRun') or {}).get('workflow') or latest_cut.get('app') or latest_cut).get('id')
            details = _format_failure_details([latest_cut], {wf_id} if cut_running else set(), repo)
            if oid == target['oid']:
                text = head_red_text or (f'{branch_name} is red since {format_china_time(at, now)}' + (f' — {details}' if details else ''))
                return {'oid': oid, 'at': at, 'text': text[:512]}, None, False
            text = f'{branch_name} cut-release.yml failed on {oid[:12]} since {format_china_time(at, now)}' + (f' — {details}' if details else '')
            return {'oid': oid, 'at': at, 'text': text[:512]}, ('red:' + oid, text), now - at >= 3600 and not cut_running
        if open_oid and oid == open_oid:
            return freeze(cut_running)
    return freeze()


class _GitHubSearchError(Exception):
    """Fixed-kind failure of Watch's GitHub standstill search; never carries response content."""

    def __init__(self, kind, elapsed_s, *, tries=1):
        if kind not in GITHUB_SEARCH_FAILURE_PHRASES:
            raise ValueError(kind)
        self.kind = kind
        self.elapsed_s = round(max(0.0, float(elapsed_s)), 3)
        self.tries = int(tries)
        super().__init__(kind)

    def message(self):
        phrase = GITHUB_SEARCH_FAILURE_PHRASES[self.kind]
        suffix = ', tried twice' if self.tries >= 2 else ''
        return f'GitHub search: {phrase}{suffix}'

    def state_record(self, now):
        return {'kind': self.kind, 'seconds': self.elapsed_s, 'tries': self.tries, 'at': now}


def _open_work(native, repo, heads, *, owned_prs=(), owned_branches=(), aliases=(), deadline=None, retried=None):
    """Read every page for one repository in two bounded reads (list + needed commit checks).
    Never infer absence from a partial search; never include response content in errors."""
    started = time.monotonic()

    def elapsed():
        return time.monotonic() - started

    owner, name = repo.split('/')
    if len(heads) > 100:
        raise _GitHubSearchError('too_many', elapsed(), tries=0)
    if any(not isinstance(oid, str) or not _HEX40.fullmatch(oid) for oid in heads):
        raise _GitHubSearchError('unreadable', elapsed(), tries=0)
    if deadline is not None and deadline - time.monotonic() < 10 + 2 * WATCH_READ_S:
        raise _GitHubSearchError('no_time_left', elapsed(), tries=0)
    if retried is None:
        retried = set()

    def call_once(argv, *, slurp):
        try:
            rc, raw, err = native.call(argv, timeout=WATCH_READ_S, bounded_read=True)
        except Exception as exc:
            if getattr(exc, 'code', None) == 'admission_deadline':
                raise _GitHubSearchError('no_time_left', elapsed()) from None
            raise _GitHubSearchError('refused', elapsed()) from None
        if rc is None:
            err_text = err.decode('utf-8', errors='replace') if isinstance(err, (bytes, bytearray)) else str(err or '')
            raise _GitHubSearchError('timeout' if 'Timeout' in err_text else 'refused', elapsed())
        if rc != 0:
            if rc == 124:
                raise _GitHubSearchError('timeout', elapsed())
            # `gh api graphql` exits 1 when GitHub returns a GraphQL `errors` envelope on stdout.
            err_bytes = bytes(raw) if isinstance(raw, (bytes, bytearray)) else (raw.encode('utf-8') if isinstance(raw, str) else b'')
            if err_bytes and len(err_bytes) <= WATCH_READY_MAX_BYTES:
                try:
                    err_parsed = json.loads(err_bytes.decode('utf-8', errors='strict'))
                except (UnicodeDecodeError, ValueError, RecursionError):
                    err_parsed = None
                if slurp and isinstance(err_parsed, list) and any(isinstance(p, dict) and p.get('errors') for p in err_parsed):
                    raise _GitHubSearchError('graphql_error', elapsed())
                if not slurp and isinstance(err_parsed, dict) and err_parsed.get('errors'):
                    raise _GitHubSearchError('graphql_error', elapsed())
            raise _GitHubSearchError('refused', elapsed())
        if isinstance(raw, (bytes, bytearray)):
            raw_bytes = bytes(raw)
        elif isinstance(raw, str):
            raw_bytes = raw.encode('utf-8')
        else:
            raise _GitHubSearchError('unreadable', elapsed())
        if len(raw_bytes) > WATCH_READY_MAX_BYTES:
            raise _GitHubSearchError('too_large', elapsed())
        try:
            parsed = json.loads(raw_bytes.decode('utf-8', errors='strict'))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise _GitHubSearchError('unreadable', elapsed()) from None
        if slurp:
            if not isinstance(parsed, list) or any(not isinstance(page, dict) for page in parsed):
                raise _GitHubSearchError('unreadable', elapsed())
            if any(page.get('errors') for page in parsed):
                raise _GitHubSearchError('graphql_error', elapsed())
        else:
            if not isinstance(parsed, dict):
                raise _GitHubSearchError('unreadable', elapsed())
            if parsed.get('errors'):
                raise _GitHubSearchError('graphql_error', elapsed())
        return parsed

    def run_with_retry(step, argv, *, slurp, parse_fn):
        needed_for_retry = 10 + (2 if step == 1 else 1) * WATCH_READ_S
        tries = 0
        while True:
            tries += 1
            try:
                parsed = call_once(argv, slurp=slurp)
                return parse_fn(parsed)
            except _GitHubSearchError as err:
                can_retry = (
                    err.kind in _RETRYABLE_SEARCH_KINDS
                    and tries == 1
                    and repo not in retried
                    and (deadline is None or deadline - time.monotonic() >= needed_for_retry)
                )
                if can_retry:
                    retried.add(repo)
                    continue
                raise _GitHubSearchError(err.kind, elapsed(), tries=tries) from None

    query1 = """query($q:String!, $endCursor:String) {
      search(query:$q,type:ISSUE,first:100,after:$endCursor) {
        issueCount pageInfo { hasNextPage endCursor } nodes { __typename
          ... on Issue { number labels(first:50) { totalCount nodes { name } } }
          ... on PullRequest { number headRefName headRefOid headRepository { nameWithOwner } }
        }
      }
    }"""

    def parse_read1(pages):
        if not pages:
            raise _GitHubSearchError('page_incomplete', elapsed())
        items = {}
        try:
            for page in pages:
                search = page['data']['search']
                for item in search['nodes']:
                    n = item['number']
                    typename = item['__typename']
                    if type(n) is not int or n < 1 or n in items or typename not in ('Issue', 'PullRequest'):
                        raise _GitHubSearchError('unreadable', elapsed())
                    if typename == 'PullRequest':
                        oid = item.get('headRefOid')
                        if not isinstance(oid, str) or not _HEX40.fullmatch(oid):
                            raise _GitHubSearchError('unreadable', elapsed())
                    items[n] = item
            last_search = pages[-1]['data']['search']
            first_search = pages[0]['data']['search']
            has_next = last_search['pageInfo']['hasNextPage']
            issue_count = first_search['issueCount']
        except _GitHubSearchError:
            raise
        except (KeyError, TypeError):
            raise _GitHubSearchError('unreadable', elapsed()) from None
        if has_next is not False or issue_count != len(items):
            raise _GitHubSearchError('page_incomplete', elapsed())
        return items

    argv1 = ['gh', 'api', 'graphql', '--paginate', '--slurp', '-f', 'query=' + query1,
             '-f', 'q=is:open repo:' + repo]
    items = run_with_retry(1, argv1, slurp=True, parse_fn=parse_read1)

    owned = set(owned_prs)
    if owned_branches and aliases:
        branches = {}
        for n, pr in items.items():
            if pr['__typename'] == 'PullRequest' and (pr.get('headRepository') or {}).get('nameWithOwner') in aliases:
                branches.setdefault(pr.get('headRefName'), []).append(n)
        for br in owned_branches:
            links = branches.get(br, ())
            if len(links) == 1:
                owned.add(links[0])
    all_pr_oids = {item['headRefOid'] for item in items.values() if item['__typename'] == 'PullRequest'}
    unowned_pr_heads = {item['headRefOid'] for n, item in items.items()
                        if item['__typename'] == 'PullRequest' and n not in owned}
    needed_oids = set(heads) | unowned_pr_heads
    if len(needed_oids) > 100:
        raise _GitHubSearchError('too_many', elapsed(), tries=0)
    pr_heads = all_pr_oids & needed_oids
    if deadline is not None and deadline - time.monotonic() < 10 + WATCH_READ_S:
        raise _GitHubSearchError('no_time_left', elapsed(), tries=0)

    objects = ' '.join(f'h{oid}:object(oid:"{oid}") {{ ...checks }}' for oid in sorted(needed_oids))
    checks_fragment = ("""
    fragment checks on Commit { oid statusCheckRollup { state
      contexts(first:100) { totalCount nodes { ... on CheckRun { id status completedAt } ... on StatusContext { id state createdAt } } }
    } }""" if needed_oids else '')
    query2 = ("""query($owner:String!, $name:String!) {
      repository(owner:$owner,name:$name) { HEADS defaultBranchRef { name target { ... on Commit {
        oid associatedPullRequests(first:5) { nodes { number mergeCommit { oid } } }
        checkSuites(first:100) { totalCount nodes { id branch { name } status conclusion updatedAt
          workflowRun { url file { path } workflow { id name } } app { id name } checkRuns(first:1) { totalCount } } }
        history(first:20) { nodes { oid
          checkSuites(first:20) { totalCount nodes { id branch { name } status conclusion updatedAt
            workflowRun { url file { path } workflow { id name } } app { id name } checkRuns(first:1) { totalCount } } } } }
      } } } }
    }""" + checks_fragment).replace('HEADS', objects)

    def parse_read2(payload):
        try:
            repository = payload['data']['repository']
            if not isinstance(repository, dict) or 'defaultBranchRef' not in repository:
                raise _GitHubSearchError('unreadable', elapsed())
            default_branch = repository['defaultBranchRef']
            commits = {}
            for oid in needed_oids:
                key = 'h' + oid
                if key not in repository:
                    raise _GitHubSearchError('unreadable', elapsed())
                obj = repository[key]
                if obj is not None and not isinstance(obj, dict):
                    raise _GitHubSearchError('unreadable', elapsed())
                commits[oid] = obj
            return default_branch, commits
        except _GitHubSearchError:
            raise
        except (KeyError, TypeError):
            raise _GitHubSearchError('unreadable', elapsed()) from None

    argv2 = ['gh', 'api', 'graphql', '-f', 'query=' + query2, '-f', 'owner=' + owner, '-f', 'name=' + name]
    default_branch, commits = run_with_retry(2, argv2, slurp=False, parse_fn=parse_read2)
    return items, default_branch, commits, pr_heads


def _held_work(rows, info, cards, now, repo, aliases, seen_loops=()):
    """Follow exact objective and repository-local issue/PR references at most three edges."""
    import itertools
    from om_release_waits import release_target
    from om_telegram_relay import format_china_time

    nodes, owners, people, lines = {}, {}, {}, {}
    for row in sorted(rows, key=lambda r: r.objective):
        name = row.objective
        node_key = ('pr', row.pr) if row.pr is not None else ('obj', name)
        node = nodes.get(node_key)
        if node is None:
            node = nodes[node_key] = {'pr': row.pr, 'objectives': [], 'edges': set(), 'cards': []}
        if name not in node['objectives']:
            node['objectives'].append(name)
        _, issue, *_ = info[name, row.run]
        for key in (name, issue, row.pr):
            if key is not None:
                owners[key] = node if key not in owners or owners[key] is node else None
        targets = node['edges']
        for wait in row.waits:
            if wait.type == 'release':
                target = release_target(wait.value, repo)
                if type(target) is int:
                    targets.add(target)
            elif wait.type in ('parked', 'issue'):
                targets.add(wait.value)
                if wait.type == 'issue' and wait.value.isdecimal():
                    targets.add(int(wait.value))
                for origin, number in re.findall(r'(?:(?:([\w.-]+/[\w.-]+))?#|(?<![\w/])(?:pr|issue)-?)(\d+)', wait.value, re.I):
                    if not origin or origin in aliases:
                        targets.add(int(number))
        unique_run = row.run and sum(x.run == row.run for x in rows) == 1
        for card in cards:
            if (any(card['id'] in w.value for w in row.waits)
                    or unique_run and card['source'].get('answer_run') == row.run):
                kind = 'question' if card.get('kind') == 'question' else 'card'
                entry = (card['id'], kind, card['created_at'])
                people.setdefault(name, []).append(entry)
                if entry not in node['cards']:
                    node['cards'].append(entry)

    def label(node, *, detailed=False):
        if not node['pr']:
            return node['objectives'][0]
        if detailed:
            return f"PR {node['pr']} ({', '.join(node['objectives'])})"
        return f"PR {node['pr']}"

    def loop_key(cycle):
        canonical = 'loop:' + st.digest(sorted(obj for n in cycle for obj in n['objectives']))
        if canonical in seen_loops or not seen_loops:
            return canonical
        for combo in itertools.islice(itertools.product(*(n['objectives'] for n in cycle)), 1024):
            legacy = 'loop:' + st.digest(sorted(combo))
            if legacy in seen_loops:
                return legacy
        return canonical

    def follow(node, path):
        for target in sorted(node['edges'], key=str):
            other = owners.get(target)
            if not other or other is node:
                continue
            chain = path + [other]
            if other in path:
                cycle = path[path.index(other):]
                text = ' is held by '.join(label(n, detailed=True) for n in chain)
                lines[loop_key(cycle)] = text + ' (loop)'
            elif other['cards']:
                text = ' is held by '.join(label(n) for n in chain)
                for ident, kind, since in other['cards']:
                    key = 'held:' + st.digest(ident)
                    if len(path) > lines.get(key, '').count(' is held by '):
                        lines[key] = f'{text}, which waits for a {kind} since {format_china_time(since, now)}. Does it have to be?'
            elif len(chain) <= 3:
                follow(other, chain)
    for node in sorted(nodes.values(), key=lambda n: n['objectives'][0]):
        follow(node, [node])
    return lines, people


def _watch_standstill_logs(native, *, deadline=None, live_runs=None):
    """Keep the Watch owner-unit boundary and timeout for Pod log reads."""
    import om_admin_fam_pod as fam
    import om_pod_reads as pod_reads

    def unavailable(code):
        return {'ok': False, 'code': code}

    try:
        hb = getattr(native, 'hb', None)
        home = hb.HOME if hb is not None and hasattr(hb, 'HOME') else c.HOME
        try:
            pod_extra = fam.pod_state_env(os.environ, home=home)
            pod_objectives_dir = pod_reads.pod_objectives_home(env=os.environ, home=home) if pod_extra else None
        except pod_reads.Problem as exc:
            return unavailable(exc.code)
        if (pod_extra and pod_objectives_dir is not None
                and hb is not None and getattr(native, 'run', None) is hb.owner_unit
                and 'PrivateTmp=yes' in hb.observe_props()):
            norm = os.path.normpath(str(pod_objectives_dir))
            if norm in ('/tmp', '/var/tmp') or norm.startswith(('/tmp/', '/var/tmp/')):
                return unavailable('pod_state_home_inaccessible')

        effective_timeout = float(WATCH_READ_S)
        if deadline is not None:
            remaining = deadline - time.monotonic() - 50
            if remaining < 0.001:
                return unavailable('watch_read_budget_exhausted')
            effective_timeout = min(effective_timeout, remaining)

        argv = [
            '/usr/bin/python3', '-I', '-B', '-c', WATCH_STANDSTILL_CODE,
            str(c.INSTALLED / 'lib'),
            format(effective_timeout, '.3f'),
        ]
        try:
            rc, raw_out, raw_err = native.call(
                argv,
                write=False,
                timeout=effective_timeout,
                cwd=str(home / 'dev' / 'os'),
                bounded_read=True, stdin=st.canonical(live_runs),
                env_extra=pod_extra or None,
            )
        except Exception as exc:
            if getattr(exc, 'code', None) == 'admission_deadline':
                return unavailable('watch_read_budget_exhausted')
            return unavailable('read_failed')

        if rc is None:
            err_text = raw_err.decode('utf-8', errors='replace') if isinstance(raw_err, (bytes, bytearray)) else str(raw_err or '')
            return unavailable('read_timeout' if 'Timeout' in err_text else 'read_failed')
        if rc != 0:
            return unavailable('read_timeout' if rc == 124 else 'read_failed')

        if isinstance(raw_out, (bytes, bytearray)):
            if len(raw_out) > WATCH_READY_MAX_BYTES:
                return unavailable('invalid_standstill_response')
            try:
                out_text = bytes(raw_out).decode('utf-8', errors='strict')
            except UnicodeDecodeError:
                return unavailable('invalid_standstill_response')
        elif isinstance(raw_out, str):
            if len(raw_out.encode('utf-8')) > WATCH_READY_MAX_BYTES:
                return unavailable('invalid_standstill_response')
            out_text = raw_out
        else:
            return unavailable('invalid_standstill_response')

        try:
            payload = pod_reads.loads(out_text, parse_int=pod_reads._bounded_int)
        except (ValueError, RecursionError):
            return unavailable('invalid_standstill_response')

        if not isinstance(payload, dict):
            return unavailable('invalid_standstill_response')

        if payload.get('ok') is False and set(payload) == {'ok', 'code'}:
            code = payload.get('code')
            if isinstance(code, str) and re.fullmatch(r'[a-z0-9_]{1,48}', code):
                return unavailable(code)
            return unavailable('invalid_standstill_response')

        jobs, problems = payload.get('jobs'), payload.get('problems')
        if (payload.get('ok') is not True or set(payload) != {'ok', 'jobs', 'problems'}
                or not isinstance(jobs, list) or not isinstance(problems, list)
                or any(not pod_reads.NAME.fullmatch(ns) for ns in problems)):
            return unavailable('invalid_standstill_response')
        previous = None
        for repo, name, run, closed, issue, head, accepted, last in jobs:
            if (not (pod_reads.SLUG.fullmatch(repo) or pod_reads.NAME.fullmatch(repo))
                    or not pod_reads.NAME.fullmatch(name) or run is not None and not pod_reads.RUN.fullmatch(run)
                    or type(closed) is not bool or issue is not None and (type(issue) is not int or issue <= 0)
                    or head is not None and not re.fullmatch('[0-9a-f]{40}', head)
                    or not pod_reads._bounded_epoch(last) or type(accepted) is not int or accepted < 0
                    or previous and previous >= (repo, name)):
                return unavailable('invalid_standstill_response')
            previous = repo, name
        return payload
    except (TypeError, ValueError):
        return unavailable('invalid_standstill_response')
    except Exception:
        return unavailable('read_failed')


def _wake_project(worktree_path, registered):
    """Exact registered project for a verified local worktree path (canonical checkout or direct task worktree)."""
    if not isinstance(worktree_path, str) or not worktree_path or '\0' in worktree_path:
        return None
    if any(part in ('.', '..') for part in worktree_path.split('/')):
        return None
    place = pathlib.PurePosixPath(worktree_path)
    if not place.is_absolute():
        return None
    projects = [
        name for name in (registered or ())
        if isinstance(name, str) and c.REPO.fullmatch(name) and (
            place == pathlib.PurePosixPath(c.HOME / 'dev' / name)
            or place.parent == pathlib.PurePosixPath(c.HOME / 'worktrees' / name)
        )
    ]
    return projects[0] if len(projects) == 1 else None


def _wake_repository_and_project(req_repo, registered):
    """Resolve an explicit --repo argument to `(canonical_slug, registered_project)` for a registered OS project."""
    import om_hermes_broker as hb
    if not isinstance(req_repo, str) or not req_repo or '\0' in req_repo:
        return None, None
    names = sorted(name for name in (registered or ()) if isinstance(name, str) and c.REPO.fullmatch(name))
    if '/' not in req_repo:
        return (hb.canonical_origin_repository(req_repo), req_repo) if req_repo in names else (None, None)
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}', req_repo):
        return None, None
    for name in names:
        canonical = hb.canonical_origin_repository(name)
        if canonical == req_repo:
            return canonical, name
    return None, None


def _wake_repository(req_repo, registered):
    """Resolve an explicit --repo argument to a canonical GitHub slug for a registered OS project."""
    return _wake_repository_and_project(req_repo, registered)[0]


HELPER_WAKE_CAP = 8
_DISPATCH_ID = re.compile(r'ctx_[A-Za-z0-9_-]{1,96}')
_DID_NOT_START_STAGES = frozenset(('agent_readiness', 'dispatch_input', 'worktree_create'))
_STOPPED_STAGES = frozenset(('process_exited', 'process_stopped', 'abandoned', 'terminal_missing'))


def _watch_dispatch(native, dispatch_id, timeout=WATCH_READ_S):
    """Read one local Orca worker Dispatch. Unreadable or conflicting answers return None."""
    try:
        reply = native.orca('orchestration', 'worker-show', '--environment', 'local',
                            '--dispatch', dispatch_id, timeout=timeout, bounded_read=True)
    except Exception:
        return None
    res = reply.get('result') if isinstance(reply, dict) and reply.get('ok') else None
    if not isinstance(res, dict):
        return None
    disp, worker, proj = (res.get(k) if isinstance(res.get(k), dict) else {} for k in ('dispatch', 'worker', 'projection'))
    if disp.get('id') != dispatch_id:
        return None
    others = [v for v in (worker.get('dispatchId'), proj.get('dispatchId')) if v is not None]
    return res if all(isinstance(v, str) and v == dispatch_id for v in others) else None


def _dispatch_outcome(shown):
    """Classify one helper Dispatch from real Orca worker-show facts only. Active or unproved returns (None, False)."""
    disp = shown.get('dispatch') if isinstance(shown.get('dispatch'), dict) else {}
    worker = shown.get('worker') if isinstance(shown.get('worker'), dict) else None
    proj = shown.get('projection') if isinstance(shown.get('projection'), dict) else {}
    pstage = proj.get('stage') if isinstance(proj.get('stage'), dict) else {}
    ds, ws, stage, outcome = (str(x or '').strip().lower() for x in (
        disp.get('status'), (worker or {}).get('state') or pstage.get('worker'),
        (worker or {}).get('stage') or pstage.get('detail'), proj.get('outcome')))
    lf = disp.get('lastFailure')
    try:
        lf_obj = lf if isinstance(lf, dict) else (json.loads(lf) if isinstance(lf, str) and lf.strip().startswith('{') else None)
    except ValueError:
        lf_obj = None
    if ds not in ('completed', 'failed', 'cancelled', 'expired') and ws not in ('failed', 'stopped', 'abandoned'):
        return (None, False)
    if ds == 'completed' and (ws == 'succeeded' or outcome == 'succeeded' or worker is None):
        return ('done', True)
    if ds == 'failed' and stage == 'settled' and isinstance(lf_obj, dict) and lf_obj.get('provenance') == 'worker_report':
        return ('failed', True)
    if stage in _DID_NOT_START_STAGES:
        return ('did not start', False)
    if ds in ('cancelled', 'expired') or ws in ('stopped', 'abandoned') or stage in _STOPPED_STAGES:
        return ('stopped without a report', False)
    return ('ended, reason unknown', False) if ds in ('completed', 'failed') else (None, False)


def _dispatch_wake_text(row, ended):
    title, disp_id = row.get('title') or row['dispatch'], row['dispatch']
    cmd = f'`orca orchestration worker-show --dispatch {disp_id} --full`'
    nxt = (f'Read the result with {cmd} and accept it.' if ended == 'done' else
           f'Inspect it with {cmd}.' if ended in ('end unknown, look at it', 'ended, reason unknown') else
           f'Inspect it with {cmd} and decide whether to retry.')
    return f'Helper: {title}\nEnded: {ended}\nDispatch: {disp_id}\nNext: {nxt}'


def schedule_wake(admin, req, who, peer, *, native=None):
    """`tasks wake`: one waiting row for the caller's own Run. The pane and its Run are read from Orca, never taken
    from the request; the row goes into Watch's record under the admin store's bounded admission lock, so a running
    sweep never refuses it and lock contention respects the caller's deadline and peer liveness. The reply names the
    row's real state: recorded, already waiting, its mail being sent, fired (that completion of the CI run was
    confirmed mailed), or dropped (an attempted CI wake was dropped without delivery proof, preserving at-most-once;
    a run that completed more than seven days ago is refused, because the fired/dropped marks are kept only a day
    longer than that)."""
    import math
    from om_owner_requests import Refused, verify_sender
    from om_peer import Refusal
    from om_admin_fam_pod import Native
    try:
        c.checked_keys(req, {'v', 'op', 'sender'}, {'at', 'ci_run', 'repo', 'dispatch', 'title'})
    except ValueError as error:
        raise Refused(str(error)) from None
    if type(req['v']) is not int or req['v'] != 1 or req['op'] != 'work.wake':
        raise Refused('Unknown wake protocol.')
    sender = req['sender']
    if (not isinstance(who, dict) or who.get('kind') != 'orca-question' or peer is None
            or sum(k in req for k in ('at', 'ci_run', 'dispatch')) != 1
            or ('repo' in req and 'ci_run' not in req)
            or ('title' in req and ('dispatch' not in req or not isinstance(req['title'], str)))
            or not isinstance(sender, dict) or set(sender) != {'handle', 'pane'}
            or not isinstance(sender.get('pane'), str) or not sender['pane']
            or not isinstance(sender.get('handle'), str)
            or not re.fullmatch(r'term_[A-Za-z0-9-]{1,96}', sender['handle'])):
        raise Refused('A wake needs this agent’s own live Orca pane and exactly one of --at, --ci-run and --dispatch.')
    peer.check()

    def _wake_allowed(control_state, run_id):
        return (control_state.get('mode') == 'normal' and bool(control_state.get('setup'))
                and not admin.store.foreign() and profile(control_state) is not None
                and run_id not in watch_quiet(admin.store)[0])

    result = None
    try:
        with st.admission_budget(seconds=60, check=peer.check):
            native = native or Native('os', store=admin.store)
            pane = verify_sender(sender, native)
            current = native.orca('orchestration', 'run-current', '--from', pane['handle'], bounded_read=True)
            run = (current.get('result') or {}).get('run') if current.get('ok') else None
            if (not isinstance(run, dict) or run.get('coordinator_handle') != pane['handle']
                    or not re.fullmatch(r'run_[A-Za-z0-9_-]{1,96}', str(run.get('id')))):
                # After an Orca restart a Run still names the agent's old terminal, and Orca answers no Run for the new one.
                raise Refused('Only an agent with its own bound Orca Run can set a wake; another Run is never selected. If this '
                              'agent has a Run, bind it to this terminal once with `orca orchestration run-use --id RUN` '
                              '(needed after every Orca restart), then set the wake again.')
            control, now = admin.state(), time.time()
            if not _wake_allowed(control, run['id']):
                raise Refused('No wake was recorded: administration or monitoring is stopped, or this agent is parked, '
                              'stopped or cancelled.')
            row, attempt = {'state': 'waiting', 'run': run['id'], 'epoch': control['epoch']}, None
            if 'at' in req:
                try:
                    due = dt.datetime.fromisoformat(req['at']) if isinstance(req['at'], str) else None
                    row['due'] = due.timestamp() if due and due.tzinfo else None
                except (ValueError, TypeError):
                    row['due'] = None
                if row['due'] is None or not math.isfinite(row['due']) or not now < row['due'] <= now + 7 * 86400:
                    raise Refused('Use an ISO 8601 time with an explicit timezone, in the next seven days.')
            elif 'dispatch' in req:
                dispatch_id = req['dispatch']
                if not isinstance(dispatch_id, str) or not _DISPATCH_ID.fullmatch(dispatch_id):
                    raise Refused('That helper Dispatch ID is invalid (expected ctx_...).')
                shown = _watch_dispatch(native, dispatch_id)
                if shown is None:
                    raise Refused('That helper Dispatch was not found in local Orca.')
                disp = shown.get('dispatch') if isinstance(shown.get('dispatch'), dict) else {}
                worker = shown.get('worker') if isinstance(shown.get('worker'), dict) else {}
                proj = shown.get('projection') if isinstance(shown.get('projection'), dict) else {}
                if _dispatch_outcome(shown)[0] is not None:
                    raw_end = disp.get('completedAt') or worker.get('updatedAt')
                    try:
                        ended_dt = dt.datetime.fromisoformat(raw_end) if isinstance(raw_end, str) else None
                        ended_ts = ended_dt.timestamp() if ended_dt and ended_dt.tzinfo else 0
                    except (TypeError, ValueError):
                        ended_ts = 0
                    if ended_ts <= now - 7 * 86400:
                        raise Refused('That helper Dispatch ended more than seven days ago; no wake was recorded. '
                                      'Read its result yourself.')
                helper_run = disp.get('runId') or proj.get('runId')
                task_id = disp.get('taskId') or proj.get('taskId')
                clean_title = ' '.join(req.get('title', '').split())[:160]
                attempt = ':1'
                row.update(dispatch=dispatch_id, title=clean_title or dispatch_id,
                           expires=now + 7 * 86400, admitted=float(now))
                if isinstance(helper_run, str) and helper_run:
                    row['helper_run'] = helper_run
                if isinstance(task_id, str) and task_id:
                    row['task'] = task_id
            else:
                import om_hermes_broker as hb
                ci_run = req['ci_run']
                has_repo = 'repo' in req
                if not isinstance(ci_run, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', ci_run):
                    raise Refused('That GitHub Actions run ID was not found in the caller’s registered repository.'
                                  if not has_repo else
                                  'That GitHub Actions run ID was not found in that registered repository.')
                if has_repo:
                    repository, project = _wake_repository_and_project(req['repo'], admin.registered)
                    if not repository:
                        raise Refused('That repository is not a registered OS repository.')
                else:
                    project = _wake_project(pane.get('worktreePath'), admin.registered)
                    repository = hb.canonical_origin_repository(project) if project else None
                if not repository or (ci := watch_ci(native, repository, ci_run)) is None:
                    raise Refused('That GitHub Actions run ID was not found in the caller’s registered repository.'
                                  if not has_repo else
                                  'That GitHub Actions run ID was not found in that registered repository.')
                attempt_num = _ci_attempt(ci)
                if attempt_num is None:
                    raise Refused('That GitHub Actions run ID was not found in the caller’s registered repository.')
                attempt = ':' + str(attempt_num)
                if ci.get('status') == 'completed':
                    try:                                    # gh names no completion time: a completed run's updatedAt is it
                        ended_dt = dt.datetime.fromisoformat(ci['updatedAt']) if isinstance(ci.get('updatedAt'), str) else None
                        ended = ended_dt.timestamp() if ended_dt and ended_dt.tzinfo else 0
                    except (KeyError, TypeError, ValueError):
                        ended = 0
                    if ended <= now - 7 * 86400:            # its fired mark may be gone: recorded again, it would mail again
                        raise Refused('That GitHub Actions run completed more than seven days ago; no wake was recorded. '
                                      'Read its result yourself.')
                row.update(ci_run=ci_run, repository=repository, expires=now + 7 * 86400, admitted=float(now))
                if isinstance(project, str) and project:
                    row['project'] = project
            key = ('wake:' + st.digest([run['id'], 'dispatch', row['dispatch']])[7:39]
                   if 'dispatch' in row else
                   'wake:' + st.digest([run['id'], row.get('due'), row.get('ci_run')])[7:39])

            def slots(watch):
                return {k: r for k, r in watch['rows'].items()
                        if r.get('run') == run['id'] and r['state'] == 'waiting'
                        and 'dispatch' not in r and r.get('finished') is not True}

            def dispatch_slots(watch):
                return {k: r for k, r in watch['rows'].items()
                        if r.get('run') == run['id'] and r['state'] == 'waiting' and 'dispatch' in r}

            finished = None                         # keys of this Run's finished CI runs, read only at the cap

            def add(watch):
                st.admission_check()
                latest = admin.state()
                if latest.get('epoch') != control['epoch'] or not _wake_allowed(latest, run['id']):
                    raise Refused('No wake was recorded: administration or monitoring is stopped, or this agent is parked, '
                                  'stopped or cancelled.')
                rows = watch['rows']
                if key in rows:
                    return rows[key]['state']       # the truth about the existing row
                if attempt and key + attempt in watch['seen']:
                    return 'fired'                  # this attempt's completion was mailed; a new attempt records anew
                if attempt and _wake_dropped_mark(key + attempt) in watch['seen']:
                    return 'dropped'                # attempted and dropped without delivery proof; preserve at-most-once
                if 'dispatch' in row:
                    if len(dispatch_slots(watch)) >= HELPER_WAKE_CAP:
                        raise Refused(f'This agent already has {HELPER_WAKE_CAP} waiting helper wakes; no wake was recorded.')
                    rows[key] = row
                    return 'recorded'
                for k in (finished or set()) & slots(watch).keys():
                    rows[k]['finished'] = True
                if len(held := slots(watch)) >= 4:
                    if finished is None:
                        return copy.deepcopy(held)
                    raise Refused('This agent already has four waiting wakes; no wake was recorded.')
                rows[key] = row
                return 'recorded'

            state = watch_change(admin.store, add, now, admission=True, before_replace=st.admission_check)
            if isinstance(state, dict):
                # A finished run keeps its row until its mail is sent, but no longer one of the four slots (#1293).
                finished = {k for k, r in state.items() if 'ci_run' in r and (
                    watch_ci(native, r['repository'], r['ci_run'], WATCH_READ_S) or {}).get('status') == 'completed'}
                state = watch_change(admin.store, add, now, admission=True, before_replace=st.admission_check)
            result = {'ok': True, 'wake': key, 'run': run['id'], 'state': state}
    except (Refusal, Refused):
        if result is not None:
            return result
        raise
    return result


def label(condition) -> str:
    if condition in LABELS:
        return LABELS[condition]
    if condition == 'sidebar-unavailable':
        return 'Orca sidebar check unavailable'
    if condition.startswith('sidebar-gone:'):
        return 'Orca entry missing from disk'
    if condition.startswith('analyst-close:'):
        return 'Analyst ready for Close all'
    if condition.startswith('observed:'):
        name = condition[len('observed:'):]
        return 'not observed (' + COLLECTORS.get(name, name) + ')'
    for prefix, words in (('failed-unit:', 'failed unit '), ('service:', 'service '), ('timer:', 'timer '),
                          ('op:', 'operation '), ('role-exited:', 'exited role tab ')):
        if condition.startswith(prefix):
            return words + condition[len(prefix):]
    return condition.replace('-', ' ')


# ---------- findings ----------

def finding(resource, condition, level, detail='', *, source, investigable=None) -> dict:
    key = resource + '/' + condition
    if not KEY.fullmatch(key) or level not in rp.RANK:
        raise ValueError('Not a monitor finding: ' + repr(key) + ' ' + repr(level))
    return {'key': key, 'resource': resource, 'condition': condition, 'level': level, 'detail': rp.clean(detail, 300),
            'source': source,
            'investigable': (resource not in NOT_INVESTIGABLE) if investigable is None else bool(investigable)}


def blind(resource, collector, why) -> dict:
    """What a collector that could not answer leaves: an UNKNOWN that is an incident of its own."""
    return finding(resource, 'observed:' + collector, 'UNKNOWN', str(why), source=collector, investigable=False)


def _detail(value) -> str:
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)


# ---------- collectors: the ones CE already has, read as data ----------

def run_json(argv, timeout=240):
    """(exit status, parsed JSON or None, a short error) of one root-owned CE command."""
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, None, type(e).__name__
    try:
        return p.returncode, json.loads(p.stdout[:4 * 1024 * 1024].decode('utf-8', 'replace')), ''
    except ValueError:
        return p.returncode, None, 'exit ' + str(p.returncode) + ': ' + p.stderr[-200:].decode('utf-8', 'replace').strip()


HOST_ROWS = {
    'space:/': ('dev', 'disk:/'), 'space:/boot': ('dev', 'disk:/boot'), 'space:/home': ('dev', 'disk:/home'),
    'inodes:/': ('dev', 'inodes:/'), 'inodes:/boot': ('dev', 'inodes:/boot'), 'inodes:/home': ('dev', 'inodes:/home'),
    'space:/tmp': ('dev', 'disk:/tmp'), 'inodes:/tmp': ('dev', 'inodes:/tmp'),
    'browser-memory:browser': ('dev', 'browser-memory:browser'),
    'memory': ('dev', 'memory'), 'workload-oom-events': ('dev', 'oom'), 'clock-synchronized': ('dev', 'clock'),
    'service:sshd': ('dev', 'service:sshd'), 'service:NetworkManager': ('dev', 'service:network'),
    'service:om-preview-local-expire.timer': ('dev', 'timer:preview-expiry'),
    'service:om-project-audit.timer': ('dev', 'timer:project-audit'),
    'firewall': ('dev', 'firewall'), 'firewall-loader': ('dev', 'firewall-loader'), 'sshd-policy': ('dev', 'sshd-policy'),
    'dns-default': ('dev', 'dns'),
    'service:tailscaled': ('tailnet', 'service'), 'tailscale-ip': ('tailnet', 'address'),
    'tailscale-state': ('tailnet', 'state'),
    'service:orca-serve': ('orca', 'service'), 'orca-ipc': ('orca', 'ipc'), 'orca-listener': ('orca', 'listener'),
    'orca-isolation': ('orca', 'isolation'),
    'hermes-boundary': ('hermes', 'boundary'), 'hermes-managed-config': ('hermes', 'managed-config'),
    'hermes-listeners': ('hermes', 'listeners'), 'hermes-scheduled-jobs': ('hermes', 'scheduled-jobs'),
    'edge:firewall': ('edge', 'firewall'),
    'edge:reachable': ('edge', 'reachable'), 'edge:nginx': ('edge', 'nginx-config'), 'edge:nginx-active': ('edge', 'nginx'),
    'edge:tls-renewal': ('edge', 'tls-renewal'), 'edge:expiry': ('edge', 'gateway-expiry'),
    'edge:wildcard-valid-14-days': ('edge', 'certificate'), 'edge:kernel': ('edge', 'reboot-pending'),
}
HOST_LEVEL = {'PASS': 'PASS', 'INFO': 'INFO', 'WARN': 'WARN', 'DRIFT': 'WARN', 'FAIL': 'FAIL', 'NOT_TESTED': 'UNKNOWN'}
FAILED_UNIT = re.compile(r'([A-Za-z0-9@._:\\-]+\.(?:service|timer|socket|mount|path|slice|scope|target|swap|automount))')


def host_check_findings(doc) -> dict:
    """`omctl host check --json`, mapped onto the monitored scope; rows outside it (tool versions,
    allocation sizes) are drift the update status reports, not incidents. ce-edge is collect_edge's."""
    rows = doc['checks']
    out, covers = [], []
    for r in rows:
        name, level = r.get('check'), HOST_LEVEL.get(r.get('level'))
        if level is None:
            continue
        if name == 'failed-units':
            if level == 'UNKNOWN':
                out.append(finding('dev', 'failed-units', 'UNKNOWN', 'systemctl --failed could not be read', source='host check'))
                continue
            covers.append('dev/failed-unit:')
            listed = sorted(set(FAILED_UNIT.findall(_detail(r.get('detail')))))[:20] if level == 'FAIL' else []
            for unit in listed:
                out.append(finding('dev', 'failed-unit:' + unit, 'FAIL', 'systemctl --failed lists it', source='host check'))
            out.append(finding('dev', 'failed-units', 'FAIL' if level == 'FAIL' and not listed else 'PASS',
                               _detail(r.get('detail')) if level == 'FAIL' and not listed else 'answered', source='host check'))
            continue
        target = HOST_ROWS.get(name)
        if target:
            if name == 'dns-default' and isinstance(r.get('detail'), dict) and r['detail'].get('status') == 'TIMEOUT':
                level = 'UNKNOWN'
            out.append(finding(*target, level, _detail(r.get('detail')), source='host check'))
    return {'findings': out, 'covers': covers}


def _disk_key(path: str) -> str:
    text = str(path)
    return text if text.startswith('dev/disk:') else 'dev/disk:' + text


def _read_mount_stat(path: str, *, statvfs=None, stat=None):
    """Read (st_dev, statvfs) from the same open directory fd, or prove st_dev stability for injected hooks."""
    if statvfs is None and stat is None:
        flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_CLOEXEC', 0)
        fd = os.open(path, flags)
        try:
            return os.fstat(fd).st_dev, os.fstatvfs(fd)
        finally:
            os.close(fd)
    stat_fn = os.stat if stat is None else stat
    statvfs_fn = os.statvfs if statvfs is None else statvfs
    for _ in range(2):
        before = stat_fn(path).st_dev
        st_vfs = statvfs_fn(path)
        after = stat_fn(path).st_dev
        if before == after:
            return before, st_vfs
    raise OSError('mount identity changed during statvfs')


def _unescape_mountinfo(token: str) -> str:
    return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m.group(1), 8)), token)


def _parse_mountinfo(text: str) -> list[dict]:
    """Parse Linux /proc/self/mountinfo lines into structured mount records."""
    entries: list[dict] = []
    if not isinstance(text, str):
        return entries
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        before, sep, after = line.partition(' - ')
        if not sep:
            continue
        left = before.split()
        right = after.split()
        if len(left) < 5 or len(right) < 2:
            continue
        try:
            mount_id = int(left[0])
        except ValueError:
            continue
        entries.append({
            'mount_id': mount_id,
            'major_minor': left[2],
            'mount_point': os.path.normpath(_unescape_mountinfo(left[4])),
            'fstype': _unescape_mountinfo(right[0]),
            'source': _unescape_mountinfo(right[1]),
        })
    return entries


def _read_mountinfo(path: pathlib.Path = MOUNTINFO_PATH) -> list[dict] | None:
    try:
        with open(path, 'rb') as fh:
            raw = fh.read(MOUNTINFO_MAX_BYTES)
    except OSError:
        return None
    return _parse_mountinfo(raw.decode('utf-8', errors='replace'))


def _resolve_mount_identity(
    path: str,
    dev_id: int | None,
    *,
    boot_id: str | None,
    mountinfo_entries: list[dict] | None,
) -> dict | None:
    """Bind a mount observation to boot_id + st_dev + trusted mountinfo (mount_id, fstype, source)."""
    if not isinstance(boot_id, str) or not boot_id.strip():
        return None
    if not isinstance(dev_id, int) or isinstance(dev_id, bool) or dev_id < 0:
        return None
    if not isinstance(mountinfo_entries, list) or not mountinfo_entries:
        return None
    norm = os.path.normpath(str(path))
    maj_min = f'{os.major(dev_id)}:{os.minor(dev_id)}'
    best = None
    best_len = -1
    for entry in mountinfo_entries:
        if entry.get('major_minor') != maj_min:
            continue
        mp = entry.get('mount_point') or ''
        if mp == '/':
            matched = norm.startswith('/')
        else:
            matched = (norm == mp) or norm.startswith(mp + '/')
        if not matched:
            continue
        mp_len = len(mp)
        # Prefer longest mount_point prefix; later entries win on overmounts at the same mount_point.
        if mp_len >= best_len:
            best = entry
            best_len = mp_len
    if best is None:
        return None
    boot_clean = boot_id.strip()
    mount_id = int(best['mount_id'])
    fstype = str(best['fstype'])
    source = str(best['source'])
    return {
        'boot_id': boot_clean,
        'dev': int(dev_id),
        'mount_id': mount_id,
        'mount_point': str(best['mount_point']),
        'fstype': fstype,
        'source': source,
        'key': f'{boot_clean}|{int(dev_id)}|{mount_id}|{fstype}|{source}',
    }


def collect_disk_usage(paths=DISK_PATHS, *, warn_percent: float = 80.0, fail_percent: float = 95.0,
                       statvfs=None, stat=None, boot_id: str | None = None,
                       mountinfo_path: pathlib.Path = MOUNTINFO_PATH) -> dict:
    """Every-sweep disk-usage check via one open directory fd per mount (fstat + fstatvfs, #766)."""
    findings, readings, seen_devs, aliases, devices, identities = [], {}, {}, {}, {}, {}
    eff_boot = st.boot_id() if boot_id is None else boot_id
    mountinfo_entries = _read_mountinfo(mountinfo_path)
    for mount in paths:
        path = str(mount)
        key = _disk_key(path)
        try:
            dev_id, st_vfs = _read_mount_stat(path, statvfs=statvfs, stat=stat)
            blocks = getattr(st_vfs, 'f_blocks', 0)
            if blocks <= 0:
                raise OSError('empty statvfs block count')
            bavail = max(0, min(blocks, getattr(st_vfs, 'f_bavail', 0)))
            used_blocks = blocks - bavail
            raw_used_pct = (used_blocks * 100.0) / blocks
            total_bytes = int(blocks * st_vfs.f_frsize)
            free_bytes = int(bavail * st_vfs.f_frsize)
            used_bytes = max(0, total_bytes - free_bytes)
            free_gib = round(free_bytes / (1024 ** 3), 2)
        except OSError as error:
            findings.append(finding('dev', 'disk:' + path, 'UNKNOWN', f'statvfs failed: {type(error).__name__}',
                                    source='disk-statvfs'))
            continue
        devices[key] = dev_id
        ident = _resolve_mount_identity(path, dev_id, boot_id=eff_boot, mountinfo_entries=mountinfo_entries)
        if ident is not None:
            identities[path] = ident
        if dev_id in seen_devs:
            used_pct = round(max(0.0, min(100.0, (1.0 - (bavail / blocks)) * 100.0)), 1)
            readings[path] = {
                'used_percent': used_pct, 'free_gib': free_gib,
                'total_bytes': total_bytes, 'used_bytes': used_bytes, 'free_bytes': free_bytes,
                'dev_id': dev_id, 'alias_of': seen_devs[dev_id],
            }
            aliases[path] = seen_devs[dev_id]
            continue
        seen_devs[dev_id] = path
        if os.path.normpath(path) == '/boot':
            level = ('FAIL' if used_blocks * 100 >= blocks * fail_percent
                     else 'WARN' if used_blocks * 100 >= blocks * warn_percent
                     else 'PASS')
            shown_pct = round(raw_used_pct, 1)
            if level == 'PASS' and shown_pct >= warn_percent:
                shown_pct = math.floor(raw_used_pct * 10) / 10
            elif level == 'WARN' and shown_pct >= fail_percent:
                shown_pct = math.floor(raw_used_pct * 10) / 10
            readings[path] = {
                'used_percent': round(raw_used_pct, 2), 'free_gib': free_gib,
                'total_bytes': total_bytes, 'used_bytes': used_bytes, 'free_bytes': free_bytes,
                'dev_id': dev_id,
            }
        else:
            used_pct = round(max(0.0, min(100.0, (1.0 - (bavail / blocks)) * 100.0)), 1)
            level = 'FAIL' if used_pct >= fail_percent else ('WARN' if used_pct >= warn_percent else 'PASS')
            shown_pct = used_pct
            readings[path] = {
                'used_percent': used_pct, 'free_gib': free_gib,
                'total_bytes': total_bytes, 'used_bytes': used_bytes, 'free_bytes': free_bytes,
                'dev_id': dev_id,
            }
        detail = f'{shown_pct:.1f}% used ({free_gib:.2f} GiB free)'
        findings.append(finding('dev', 'disk:' + path, level, detail, source='disk-statvfs'))
    return {
        'findings': findings, 'covers': [], 'readings': readings,
        'aliases': aliases, 'devices': devices, 'identities': identities,
        'boot_id': eff_boot,
    }


def _merge_disk_findings(findings: list[dict], disk_out: dict) -> list[str]:
    """Let current statvfs own every mount it checks (primary, alias or UNKNOWN); never use host-check without identity."""
    disk_findings = list(disk_out.get('findings') or ())
    aliases = {_disk_key(dup): _disk_key(primary)
               for dup, primary in (disk_out.get('aliases') or {}).items()
               if _disk_key(dup) != _disk_key(primary)}
    owned = {item['key'] for item in disk_findings} | set(aliases)
    findings[:] = [existing for existing in findings if existing['key'] not in owned] + disk_findings
    return list(disk_out.get('covers') or ())


def _reconcile_disk_state(state: dict, disk_out: dict | None, findings: list[dict]) -> tuple[dict[str, str], dict[str, int]]:
    """Reconcile persisted disk records by filesystem identity across mount aliases, replacement, split and rejoin."""
    if not isinstance(disk_out, dict):
        return {}, {}
    aliases = {_disk_key(dup): _disk_key(primary)
               for dup, primary in (disk_out.get('aliases') or {}).items()
               if _disk_key(dup) != _disk_key(primary)}
    devices = {_disk_key(k): v for k, v in (disk_out.get('devices') or {}).items()}
    primaries = {k: dev for k, dev in devices.items() if k not in aliases}
    primary_for_dev = {dev: k for k, dev in primaries.items()}
    keys = state.setdefault('keys', {})
    primary_by_key = {f['key']: f for f in findings if f['key'].startswith('dev/disk:')}

    old_disk = {k: keys.pop(k) for k in list(keys) if k.startswith('dev/disk:') and isinstance(keys[k], dict)}
    placed: dict[str, dict] = {}
    placed_same: set[str] = set()
    unmatched: dict[str, dict] = {}

    def _priority(rec: dict, same_key: bool) -> tuple[int, int]:
        active = 2 if rec.get('phase') in ('open', 'flapping') else 1 if rec.get('phase') == 'pending' else 0
        return (active, 1 if same_key else 0)

    # 1. Still-observed filesystems keep their incident/streak on whichever primary mount observes them now.
    for old_key, rec in old_disk.items():
        prev_dev = rec.get('disk_dev')
        if prev_dev is not None and prev_dev in primary_for_dev:
            target_key = primary_for_dev[prev_dev]
            moved = dict(rec, resource='dev', condition=target_key.split('/', 1)[1], disk_dev=prev_dev)
            moved.pop('collapsed_dev', None)
            existing = placed.get(target_key)
            if existing is None or _priority(moved, target_key == old_key) > _priority(existing, target_key in placed_same):
                placed[target_key] = moved
                if target_key == old_key:
                    placed_same.add(target_key)
                else:
                    placed_same.discard(target_key)
        else:
            unmatched[old_key] = rec

    # 2. Unmatched records: unreadable mounts, replaced/legacy primary mounts, or confirmed aliases of another filesystem.
    for old_key, rec in unmatched.items():
        prev_dev = rec.get('disk_dev')
        if old_key not in devices and old_key not in aliases:
            placed.setdefault(old_key, rec)
            continue

        if old_key in primaries:
            if old_key in placed:
                continue
            current_dev = primaries[old_key]
            if prev_dev is not None and prev_dev != current_dev:
                # Replaced by a different filesystem: drop the vanished filesystem's record so the new
                # identity starts fresh without inheriting pending/open streaks or severity fields.
                continue
            updated = dict(rec, disk_dev=current_dev)
            updated.pop('collapsed_dev', None)
            placed[old_key] = updated
            continue

        primary_key = aliases[old_key]
        alias_phase = rec.get('phase', 'ok')
        primary_rec = placed.get(primary_key)
        primary_active = isinstance(primary_rec, dict) and primary_rec.get('phase') in ('open', 'flapping')
        primary_finding = primary_by_key.get(primary_key)
        primary_dev = devices.get(primary_key)

        if alias_phase not in ('open', 'flapping') or primary_active:
            continue
        if primary_finding is None:
            placed[old_key] = rec
            continue
        if primary_finding['level'] in GOOD:
            updated = dict(rec)
            if prev_dev is not None and primary_dev is not None and prev_dev != primary_dev and updated.get('collapsed_dev') != primary_dev:
                updated['bad'] = 0
                updated['good'] = 0
                updated['recent'] = ''
            if primary_dev is not None:
                updated['collapsed_dev'] = primary_dev
            placed[old_key] = updated
            primary_path = primary_key.split(':', 1)[1]
            findings.append(finding('dev', old_key.split('/', 1)[1], 'PASS',
                                    f'collapsed onto healthy {primary_path}', source='disk-statvfs'))
        elif prev_dev is None and primary_key not in placed:
            migrated = dict(rec, resource='dev', condition=primary_key.split('/', 1)[1])
            migrated.pop('collapsed_dev', None)
            if primary_dev is not None:
                migrated['disk_dev'] = primary_dev
            placed[primary_key] = migrated
        else:
            placed[old_key] = rec

    keys.update(placed)
    return aliases, devices


def _finish_disk_state(state: dict, aliases: dict[str, str], devices: dict[str, int]) -> None:
    """Drop settled/superseded alias records and persist filesystem identity on live disk records."""
    keys = state.get('keys') or {}
    for alias_key, primary_key in aliases.items():
        alias_rec = keys.get(alias_key)
        if not isinstance(alias_rec, dict):
            continue
        primary_active = (keys.get(primary_key) or {}).get('phase') in ('open', 'flapping')
        if alias_rec.get('phase') == 'ok' or primary_active:
            keys.pop(alias_key, None)
    for key, dev_id in devices.items():
        if key not in aliases and isinstance(keys.get(key), dict):
            keys[key]['disk_dev'] = dev_id


def compute_disk_forecast(
    samples: list[list],
    *,
    free_bytes: int,
    total_bytes: int,
    now: float | None = None,
    min_span_s: float = DISK_FORECAST_MIN_SPAN_S,
    min_samples: int = DISK_FORECAST_MIN_SAMPLES,
    max_gap_s: float = DISK_FORECAST_MAX_GAP_S,
    warn_days: float = DISK_FORECAST_WARN_DAYS,
) -> dict:
    """Estimate days until disk full from bounded 24 h (epoch, used_bytes, total_bytes) observations.

    Segments history on capacity (`total_bytes`) changes and gaps (`> max_gap_s`), and caps the window
    at a true 24 hours so resizes or missing sweeps are never bridged.
    """
    valid: list[tuple[float, float, int | None]] = []
    for item in samples or ():
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            ts, used = item[0], item[1]
            tot = item[2] if len(item) >= 3 else None
            if (isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts)
                    and isinstance(used, (int, float)) and not isinstance(used, bool) and math.isfinite(used)):
                tot_int = int(tot) if (isinstance(tot, (int, float)) and not isinstance(tot, bool) and math.isfinite(tot)) else None
                valid.append((float(ts), float(used), tot_int))
    valid.sort(key=lambda row: row[0])

    def _insufficient(count: int, span: float) -> dict:
        return {
            'status': 'insufficient_history',
            'samples': count,
            'span_s': round(span, 1),
            'growth_bytes_per_day': None,
            'days_to_full': None,
            'warn_days': float(warn_days),
        }

    if not valid or total_bytes <= 0:
        return _insufficient(0, 0.0)

    latest_ts, _, latest_tot = valid[-1]
    if now is not None and (float(now) - latest_ts) > max_gap_s:
        return _insufficient(0, 0.0)
    if latest_tot is not None and latest_tot != int(total_bytes):
        return _insufficient(0, 0.0)

    # Walk backwards from the latest observation, keeping only the fresh contiguous same-capacity
    # segment within the true 24 h maximum window.
    segment: list[tuple[float, float]] = [(valid[-1][0], valid[-1][1])]
    for i in range(len(valid) - 2, -1, -1):
        ts, used, tot = valid[i]
        if latest_ts - ts > DISK_HISTORY_WINDOW_S:
            break
        if segment[-1][0] - ts > max_gap_s:
            break
        if tot is not None and tot != int(total_bytes):
            break
        segment.append((ts, used))
    segment.reverse()

    n = len(segment)
    span_s = (segment[-1][0] - segment[0][0]) if n >= 2 else 0.0
    if n < max(2, int(min_samples)) or span_s < min_span_s:
        return _insufficient(n, span_s)

    # Ordinary least squares slope in bytes per day across the contiguous 24 h segment.
    t0 = segment[0][0]
    xs = [(t - t0) / 86400.0 for t, _ in segment]
    ys = [u for _, u in segment]
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    slope_bpd = (sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denom) if denom > 0 else 0.0

    if free_bytes <= 0:
        return {
            'status': 'warn',
            'samples': n,
            'span_s': round(span_s, 1),
            'growth_bytes_per_day': int(round(max(0.0, slope_bpd))),
            'days_to_full': 0.0,
            'warn_days': float(warn_days),
        }
    if slope_bpd < DISK_FORECAST_STEADY_BPD:
        return {
            'status': 'steady',
            'samples': n,
            'span_s': round(span_s, 1),
            'growth_bytes_per_day': int(round(slope_bpd)),
            'days_to_full': None,
            'warn_days': float(warn_days),
        }
    days_to_full = free_bytes / slope_bpd
    if days_to_full > DISK_FORECAST_MAX_DAYS:
        return {
            'status': 'steady',
            'samples': n,
            'span_s': round(span_s, 1),
            'growth_bytes_per_day': int(round(slope_bpd)),
            'days_to_full': None,
            'warn_days': float(warn_days),
        }
    rounded_days = round(days_to_full, 1)
    return {
        'status': 'warn' if days_to_full < warn_days else 'ok',
        'samples': n,
        'span_s': round(span_s, 1),
        'growth_bytes_per_day': int(round(slope_bpd)),
        'days_to_full': rounded_days,
        'warn_days': float(warn_days),
    }


def _valid_mount_identity(ident, *, dev_id: int | None, boot_id: str | None) -> str | None:
    """Return the canonical identity key only when boot_id, st_dev, and trusted mount observation match."""
    if not isinstance(boot_id, str) or not boot_id.strip():
        return None
    if not isinstance(ident, dict):
        return None
    key = ident.get('key')
    if not isinstance(key, str) or not key.strip():
        return None
    if ident.get('boot_id') != boot_id.strip():
        return None
    if dev_id is None or ident.get('dev') != dev_id:
        return None
    return key


def _update_disk_history(
    state: dict,
    disk_out: dict | None,
    now: float,
    *,
    boot_id: str | None = None,
) -> tuple[dict[str, dict], list[dict]]:
    """Append bounded per-mount disk observations, fence by boot+mount identity, segment on resize/gaps."""
    if not isinstance(disk_out, dict):
        return {}, []
    history = state.setdefault('disk_history', {})
    keys = state.setdefault('keys', {})
    readings = disk_out.get('readings') or {}
    aliases = disk_out.get('aliases') or {}
    devices = disk_out.get('devices') or {}
    identities = disk_out.get('identities') or {}
    eff_boot = boot_id if boot_id is not None else disk_out.get('boot_id')
    forecasts: dict[str, dict] = {}
    forecast_findings: list[dict] = []

    for mount in DISK_PATHS:
        forecast_key = f'dev/disk-forecast:{mount}'
        if mount in aliases:
            primary = aliases[mount]
            history.pop(mount, None)
            keys.pop(forecast_key, None)
            forecasts[mount] = {
                'status': 'part_of_root' if primary == '/' else 'shared_mount',
                'alias_of': primary,
            }
            continue

        reading = readings.get(mount)
        dev_id = devices.get(_disk_key(mount))
        if (not isinstance(reading, dict) or dev_id is None
                or reading.get('total_bytes') is None
                or reading.get('used_bytes') is None
                or reading.get('free_bytes') is None):
            forecasts[mount] = {'status': 'unavailable'}
            continue

        ident_key = _valid_mount_identity(identities.get(mount), dev_id=dev_id, boot_id=eff_boot)
        if ident_key is None:
            history.pop(mount, None)
            keys.pop(forecast_key, None)
            forecasts[mount] = {'status': 'unavailable', 'reason': 'unknown_identity'}
            continue

        total_bytes = int(reading['total_bytes'])
        used_bytes = int(reading['used_bytes'])
        free_bytes = int(reading['free_bytes'])

        entry = history.get(mount)
        identity_changed = (
            not isinstance(entry, dict)
            or entry.get('identity_key') != ident_key
            or entry.get('dev') != dev_id
            or entry.get('boot_id') != eff_boot.strip()
        )
        capacity_changed = (not identity_changed) and (entry.get('total_bytes') != total_bytes)
        if identity_changed or capacity_changed:
            # Reboot, remount, reused st_dev, or capacity resize: never blend across boundaries.
            entry = {
                'dev': dev_id,
                'boot_id': eff_boot.strip(),
                'identity_key': ident_key,
                'total_bytes': total_bytes,
                'samples': [],
            }
            history[mount] = entry
            keys.pop(forecast_key, None)

        # True 24 h maximum window.
        cutoff = float(now) - DISK_HISTORY_WINDOW_S
        kept = [
            s for s in (entry.get('samples') or ())
            if isinstance(s, list) and len(s) >= 3
            and isinstance(s[0], (int, float)) and cutoff <= s[0] < float(now)
            and int(s[2]) == total_bytes
        ]
        if kept and (float(now) - float(kept[-1][0])) > DISK_FORECAST_MAX_GAP_S:
            # Gap larger than max allowed cadence gap: segment cleanly instead of bridging.
            kept = []
            keys.pop(forecast_key, None)
        kept.append([round(float(now), 1), used_bytes, total_bytes])
        entry['samples'] = kept[-DISK_HISTORY_MAX_SAMPLES:]

        fc = compute_disk_forecast(
            entry['samples'],
            free_bytes=free_bytes,
            total_bytes=total_bytes,
            now=float(now),
        )
        forecasts[mount] = fc

        if fc['status'] == 'warn':
            days = fc['days_to_full']
            if days is not None and days < 1.0:
                days_txt = 'under 1 day'
            else:
                rounded = max(1, int(round(days or 0)))
                days_txt = f'about {rounded} {"day" if rounded == 1 else "days"}'
            growth_gib = (fc['growth_bytes_per_day'] or 0) / (1024 ** 3)
            free_gib = free_bytes / (1024 ** 3)
            detail = f'full in {days_txt} ({growth_gib:.2f} GiB/day, {free_gib:.2f} GiB free)'
            forecast_findings.append(finding('dev', f'disk-forecast:{mount}', 'WARN', detail, source='disk-forecast'))
        elif fc['status'] in ('ok', 'steady') and forecast_key in keys:
            if fc['status'] == 'steady':
                detail = 'steady · no growth'
            else:
                rounded = max(1, int(round(fc['days_to_full'] or 0)))
                detail = f'full in about {rounded} {"day" if rounded == 1 else "days"}'
            forecast_findings.append(finding('dev', f'disk-forecast:{mount}', 'PASS', detail, source='disk-forecast'))

    return forecasts, forecast_findings


def should_run_space_scan(
    state: dict,
    now: float,
    *,
    window_hours: tuple[int, int] = SPACE_SCAN_WINDOW_HOURS,
) -> bool:
    """True once per China calendar day during the off-peak nightly window (D27)."""
    china_now = dt.datetime.fromtimestamp(float(now), tz=CHINA_TZ)
    start_h, end_h = window_hours
    if not (start_h <= china_now.hour < end_h):
        return False
    prev = state.get('space_scan')
    if isinstance(prev, dict) and prev.get('day') == china_now.strftime('%Y-%m-%d'):
        return False
    return True


def _sanitize_utf8_text(value: str, limit: int = 240) -> str:
    """Sanitize arbitrary filesystem strings (including surrogateescape bytes) into valid UTF-8."""
    if not isinstance(value, str):
        value = str(value)
    # Replace lone surrogates: POSIX surrogateescape (0xDC80..0xDCFF) becomes visible \xHH; others become U+FFFD.
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        out_chars: list[str] = []
        for ch in value:
            code = ord(ch)
            if 0xDC80 <= code <= 0xDCFF:
                out_chars.append(f'\\x{code & 0xFF:02x}')
            elif 0xD800 <= code <= 0xDFFF:
                out_chars.append('\ufffd')
            else:
                out_chars.append(ch)
        value = ''.join(out_chars)
    cleaned = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', value).strip()
    return cleaned[:limit]


def _clean_scan_name(value: str, limit: int = 240) -> str:
    return _sanitize_utf8_text(value, limit)


def _sanitize_storage_obj(obj, *, limit: int = 2048):
    """Recursively sanitize any strings so state persistence and publication never raise UnicodeEncodeError."""
    if isinstance(obj, str):
        return _sanitize_utf8_text(obj, limit)
    if isinstance(obj, list):
        return [_sanitize_storage_obj(v, limit=limit) for v in obj]
    if isinstance(obj, dict):
        return {_sanitize_utf8_text(str(k), 120): _sanitize_storage_obj(v, limit=limit) for k, v in obj.items()}
    return obj


def _owner_can_access(st_info, *, uid: int, gids: set[int], want_exec: bool = False) -> bool:
    """POSIX owner/group/other read(+execute) check as defense-in-depth alongside credential drop."""
    mode = st_info.st_mode
    if st_info.st_uid == uid:
        need = stat_mod.S_IRUSR | (stat_mod.S_IXUSR if want_exec else 0)
    elif st_info.st_gid in gids:
        need = stat_mod.S_IRGRP | (stat_mod.S_IXGRP if want_exec else 0)
    else:
        need = stat_mod.S_IROTH | (stat_mod.S_IXOTH if want_exec else 0)
    return (mode & need) == need


def _allocated_bytes(st_info) -> int:
    """Actual allocated filesystem bytes (512-byte st_blocks), avoiding sparse-file inflation."""
    blocks = getattr(st_info, 'st_blocks', None)
    if isinstance(blocks, int) and not isinstance(blocks, bool) and blocks >= 0:
        return blocks * 512
    size = getattr(st_info, 'st_size', 0)
    return int(size) if isinstance(size, int) and size > 0 else 0


def _scan_single_mount(
    mount_path: pathlib.Path,
    *,
    mount_label: str = '/home',
    owner_home_rel: str | None = '',
    max_group_depth: int = SPACE_SCAN_MAX_DEPTH,
    max_walk_depth: int = SPACE_SCAN_MAX_WALK_DEPTH,
    deadline: float,
    entry_cap: int = SPACE_SCAN_ENTRY_CAP,
    inode_cap: int = SPACE_SCAN_INODE_CAP,
    monotonic=time.monotonic,
    enforce_owner: tuple[int, set[int]] | None = None,
) -> dict:
    """Safe dirfd-based (-x, O_DIRECTORY|O_NOFOLLOW) allocated-block scan of one fixed mount root.

    Traverses arbitrarily deep within budget (up to `max_walk_depth`) while grouping folders up to
    depth `max_group_depth` (3), deduplicating hardlinks by inode within `inode_cap`, preserving
    owner-readable names (UTF-8 sanitized), and skipping only virtual mounts and Podman storage (D27).
    """
    root_path = pathlib.Path(mount_path)
    open_flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        root_fd = os.open(root_path, open_flags)
    except OSError as error:
        reason = 'not_a_directory' if error.errno in (errno.ENOTDIR, errno.ELOOP) else type(error).__name__
        return {
            'available': False,
            'status': 'unavailable',
            'reason': reason,
            'partial': False,
            'reasons': [],
            'mount': mount_label,
            'scope': f'{mount_label} (owner-readable)',
            'folders': [],
            'files': [],
        }

    try:
        root_st = os.fstat(root_fd)
    except OSError as error:
        os.close(root_fd)
        return {
            'available': False,
            'status': 'unavailable',
            'reason': type(error).__name__,
            'partial': False,
            'reasons': [],
            'mount': mount_label,
            'scope': f'{mount_label} (owner-readable)',
            'folders': [],
            'files': [],
        }
    if not stat_mod.S_ISDIR(root_st.st_mode):
        os.close(root_fd)
        return {
            'available': False,
            'status': 'unavailable',
            'reason': 'not_a_directory',
            'partial': False,
            'reasons': [],
            'mount': mount_label,
            'scope': f'{mount_label} (owner-readable)',
            'folders': [],
            'files': [],
        }
    if enforce_owner is not None and not _owner_can_access(root_st, uid=enforce_owner[0], gids=enforce_owner[1], want_exec=True):
        os.close(root_fd)
        return {
            'available': False,
            'status': 'unavailable',
            'reason': 'PermissionError',
            'partial': False,
            'reasons': ['unreadable_entries'],
            'mount': mount_label,
            'scope': f'{mount_label} (owner-readable)',
            'folders': [],
            'files': [],
        }

    root_dev = root_st.st_dev
    home_parts = tuple(p for p in (owner_home_rel or '').split('/') if p) if owner_home_rel is not None else None
    podman_home_rel = (f'{owner_home_rel}/{SPACE_SCAN_PODMAN_HOME_REL}' if owner_home_rel else SPACE_SCAN_PODMAN_HOME_REL) if owner_home_rel is not None else None
    collapse_map: dict[str, str] = {}
    if owner_home_rel is not None:
        for rel_c, grp_name in SPACE_SCAN_COLLAPSE_REL.items():
            full_c = f'{owner_home_rel}/{rel_c}' if owner_home_rel else rel_c
            collapse_map[full_c] = grp_name

    def _display_prefix(parts: tuple[str, ...]) -> str:
        if home_parts is not None:
            if not home_parts:
                return '~/' + '/'.join(parts) if parts else '~'
            if parts[:len(home_parts)] == home_parts:
                sub = parts[len(home_parts):]
                return '~/' + '/'.join(sub) if sub else '~'
        base = '' if mount_label == '/' else mount_label.rstrip('/')
        return (base + '/' + '/'.join(parts)) if parts else mount_label

    def _group_parts_for(rel_parts: tuple[str, ...]) -> tuple[str, str | None, str | None]:
        """Map a file's directory parts to (depth1_label, depth2_label, depth3_label)."""
        dir_parts = rel_parts[:-1]
        # When scanning /home with owner_home_rel == 'j3w1', elevate ~/subdir as depth 1 for readable drill-down.
        if home_parts and dir_parts[:len(home_parts)] == home_parts:
            sub = dir_parts[len(home_parts):]
            if not sub:
                return ('~ (top-level files)', None, None)
            d1 = '~/' + sub[0]
            d2 = ('~/' + '/'.join(sub[:2])) if len(sub) >= 2 and max_group_depth >= 2 else None
            d3 = ('~/' + '/'.join(sub[:3])) if len(sub) >= 3 and max_group_depth >= 3 else None
            return (d1, d2, d3)
        if home_parts == ():
            if not dir_parts:
                return ('~ (top-level files)', None, None)
            d1 = '~/' + dir_parts[0]
            d2 = ('~/' + '/'.join(dir_parts[:2])) if len(dir_parts) >= 2 and max_group_depth >= 2 else None
            d3 = ('~/' + '/'.join(dir_parts[:3])) if len(dir_parts) >= 3 and max_group_depth >= 3 else None
            return (d1, d2, d3)
        base = '' if mount_label == '/' else mount_label.rstrip('/')
        if not dir_parts:
            return (f'{mount_label} (top-level files)', None, None)
        d1 = base + '/' + dir_parts[0]
        d2 = (base + '/' + '/'.join(dir_parts[:2])) if len(dir_parts) >= 2 and max_group_depth >= 2 else None
        d3 = (base + '/' + '/'.join(dir_parts[:3])) if len(dir_parts) >= 3 and max_group_depth >= 3 else None
        return (d1, d2, d3)

    entries = 0
    unreadable = 0
    total_bytes = 0
    reasons: set[str] = set()
    skipped_podman = False
    skipped_virtual = False
    top_totals: dict[str, int] = {}
    child_totals: dict[str, dict[str, int]] = {}
    grandchild_totals: dict[tuple[str, str], dict[str, int]] = {}
    collapsed_totals: dict[str, int] = {}
    file_heap: list[tuple[int, str]] = []
    seen_hardlinks: set[int] = set()
    visited_dir_inos: set[int] = {root_st.st_ino}
    stop_walk = False

    def _record_file(size: int, rel_parts: tuple[str, ...]) -> None:
        if size <= 0:
            return
        display = _clean_scan_name(_display_prefix(rel_parts), 240)
        if not display:
            return
        if len(file_heap) < SPACE_SCAN_TOP_FILES:
            heapq.heappush(file_heap, (size, display))
        elif size > file_heap[0][0]:
            heapq.heappushpop(file_heap, (size, display))

    # Iterative stack of (dir_fd, rel_parts, depth, collapsed_group). Always close all open FDs.
    stack: list[tuple[int, tuple[str, ...], int, str | None]] = [(root_fd, (), 1, None)]
    try:
        while stack and not stop_walk:
            if float(monotonic()) >= deadline:
                reasons.add('time_cap')
                stop_walk = True
                break
            cur_fd, cur_rel, depth, cur_collapsed = stack.pop()
            try:
                try:
                    names = os.listdir(cur_fd)
                except OSError:
                    unreadable += 1
                    continue
                for name in names:
                    entries += 1
                    if entries > entry_cap:
                        reasons.add('entry_cap')
                        stop_walk = True
                        break
                    if (entries & 31) == 0 and float(monotonic()) >= deadline:
                        reasons.add('time_cap')
                        stop_walk = True
                        break
                    rel_parts = cur_rel + (name,)
                    rel = '/'.join(rel_parts)
                    if mount_label == '/' and depth == 1 and name in SPACE_SCAN_ROOT_VIRTUAL_DIRS:
                        skipped_virtual = True
                        continue
                    if (mount_label == '/' and rel == SPACE_SCAN_PODMAN_ROOT_REL) or (podman_home_rel is not None and rel == podman_home_rel):
                        skipped_podman = True
                        continue
                    try:
                        st_entry = os.stat(name, dir_fd=cur_fd, follow_symlinks=False)
                    except OSError:
                        unreadable += 1
                        continue
                    if stat_mod.S_ISLNK(st_entry.st_mode):
                        continue
                    if st_entry.st_dev != root_dev:
                        # Strict -x: never cross into another filesystem mount.
                        continue

                    entry_collapsed = cur_collapsed or collapse_map.get(rel)
                    if stat_mod.S_ISDIR(st_entry.st_mode):
                        if enforce_owner is not None and not _owner_can_access(
                            st_entry, uid=enforce_owner[0], gids=enforce_owner[1], want_exec=True,
                        ):
                            unreadable += 1
                            continue
                        if depth >= max_walk_depth:
                            reasons.add('depth_cap')
                            continue
                        try:
                            child_fd = os.open(name, open_flags, dir_fd=cur_fd)
                        except OSError as error:
                            # Symlink/non-dir replacement race fails safely with ELOOP/ENOTDIR without following.
                            if error.errno not in (errno.ELOOP, errno.ENOTDIR, errno.ENOENT):
                                unreadable += 1
                            continue
                        try:
                            child_st = os.fstat(child_fd)
                        except OSError:
                            os.close(child_fd)
                            unreadable += 1
                            continue
                        if not stat_mod.S_ISDIR(child_st.st_mode) or child_st.st_dev != root_dev:
                            os.close(child_fd)
                            continue
                        if enforce_owner is not None and not _owner_can_access(
                            child_st, uid=enforce_owner[0], gids=enforce_owner[1], want_exec=True,
                        ):
                            os.close(child_fd)
                            unreadable += 1
                            continue
                        if child_st.st_ino in visited_dir_inos:
                            os.close(child_fd)
                            continue
                        if len(visited_dir_inos) < entry_cap:
                            visited_dir_inos.add(child_st.st_ino)
                        stack.append((child_fd, rel_parts, depth + 1, entry_collapsed))
                    elif stat_mod.S_ISREG(st_entry.st_mode):
                        if st_entry.st_nlink > 1:
                            if st_entry.st_ino in seen_hardlinks:
                                continue
                            if len(seen_hardlinks) < inode_cap:
                                seen_hardlinks.add(st_entry.st_ino)
                            else:
                                reasons.add('inode_dedupe_cap')
                        size = _allocated_bytes(st_entry)
                        if size <= 0:
                            continue
                        total_bytes += size
                        if entry_collapsed:
                            collapsed_totals[entry_collapsed] = collapsed_totals.get(entry_collapsed, 0) + size
                        else:
                            d1, d2, d3 = _group_parts_for(rel_parts)
                            top_totals[d1] = top_totals.get(d1, 0) + size
                            if d2 is not None:
                                c_map = child_totals.setdefault(d1, {})
                                c_map[d2] = c_map.get(d2, 0) + size
                                if d3 is not None:
                                    g_map = grandchild_totals.setdefault((d1, d2), {})
                                    g_map[d3] = g_map.get(d3, 0) + size
                            _record_file(size, rel_parts)
            finally:
                os.close(cur_fd)
    finally:
        for leftover_fd, _, _, _ in stack:
            with contextlib.suppress(OSError):
                os.close(leftover_fd)

    if 'time_cap' not in reasons and float(monotonic()) >= deadline:
        reasons.add('time_cap')
    if unreadable > 0:
        reasons.add('unreadable_entries')

    all_top: list[dict] = []
    for raw_key, btotal in top_totals.items():
        if btotal <= 0:
            continue
        clean_lbl = _clean_scan_name(raw_key, 120)
        clean_path = _clean_scan_name(raw_key, 240)
        c_raw = child_totals.get(raw_key) or {}
        c_sorted = sorted(((k, v) for k, v in c_raw.items() if v > 0), key=lambda kv: (-kv[1], kv[0]))
        children: list[dict] = []
        shown_child_bytes = 0
        for c_key, c_bytes in c_sorted[:SPACE_SCAN_TOP_CHILDREN]:
            shown_child_bytes += c_bytes
            g_raw = grandchild_totals.get((raw_key, c_key)) or {}
            g_sorted = sorted(((k, v) for k, v in g_raw.items() if v > 0), key=lambda kv: (-kv[1], kv[0]))
            g_list = [
                {'label': _clean_scan_name(gk.rsplit('/', 1)[-1], 80), 'path': _clean_scan_name(gk, 240), 'bytes': gv}
                for gk, gv in g_sorted[:SPACE_SCAN_TOP_GRANDCHILDREN]
            ]
            c_entry: dict = {
                'label': _clean_scan_name(c_key.rsplit('/', 1)[-1], 100),
                'path': _clean_scan_name(c_key, 240),
                'bytes': c_bytes,
            }
            if g_list:
                c_entry['children'] = g_list
            children.append(c_entry)
        other_bytes = max(0, btotal - shown_child_bytes)
        all_top.append({
            'label': clean_lbl,
            'path': clean_path,
            'bytes': btotal,
            'collapsed': False,
            'children': children,
            'other_bytes': other_bytes,
        })
    for group_label, btotal in collapsed_totals.items():
        if btotal <= 0:
            continue
        clean_lbl = _clean_scan_name(group_label, 120)
        all_top.append({
            'label': clean_lbl,
            'path': clean_lbl,
            'bytes': btotal,
            'collapsed': True,
            'children': [],
            'other_bytes': 0,
        })
    all_top.sort(key=lambda item: (-item['bytes'], item['label']))
    folders = all_top[:SPACE_SCAN_TOP_FOLDERS]
    remainder_folders = all_top[SPACE_SCAN_TOP_FOLDERS:]
    other_folders_bytes = sum(item['bytes'] for item in remainder_folders)
    other_folders_count = len(remainder_folders)

    files = [{'path': path, 'bytes': size} for size, path in sorted(file_heap, key=lambda item: (-item[0], item[1]))]
    reason_list = sorted(reasons)
    partial = bool(reason_list)
    primary_reason = (
        'time_cap' if 'time_cap' in reasons else
        'entry_cap' if 'entry_cap' in reasons else
        'depth_cap' if 'depth_cap' in reasons else
        'inode_dedupe_cap' if 'inode_dedupe_cap' in reasons else
        'unreadable_entries' if 'unreadable_entries' in reasons else
        ''
    )
    return {
        'available': True,
        'status': 'partial' if partial else 'complete',
        'reason': primary_reason,
        'reasons': reason_list,
        'partial': partial,
        'mount': mount_label,
        'scope': f'{mount_label} (owner-readable)',
        'dev': root_dev,
        'entries_scanned': entries,
        'unreadable_entries': unreadable,
        'skipped_podman': skipped_podman,
        'skipped_virtual': skipped_virtual,
        'total_bytes': total_bytes,
        'other_folders_bytes': other_folders_bytes,
        'other_folders_count': other_folders_count,
        'folders': folders,
        'files': files,
    }


def collect_space_scan(
    scan_root: pathlib.Path | None = SPACE_SCAN_ROOT,
    *,
    mount: str = '/home',
    part_of_root: bool = False,
    mount_specs: list[dict] | None = None,
    aliases: dict[str, str] | None = None,
    max_depth: int = SPACE_SCAN_MAX_DEPTH,
    time_cap_s: float = SPACE_SCAN_TIME_CAP_S,
    entry_cap: int = SPACE_SCAN_ENTRY_CAP,
    inode_cap: int = SPACE_SCAN_INODE_CAP,
    now: float | None = None,
    monotonic=time.monotonic,
    enforce_owner: tuple[int, set[int]] | None = None,
) -> dict:
    """Bounded daily off-peak scan across distinct mounts (D27: -x, grouped to depth 3, allocated blocks)."""
    at = float(time.time() if now is None else now)
    china_day = dt.datetime.fromtimestamp(at, tz=CHINA_TZ).strftime('%Y-%m-%d')
    total_cap = max(0.05, float(time_cap_s))
    overall_deadline = float(monotonic()) + total_cap

    if mount_specs is None:
        # Single-root invocation (direct unit tests or single-mount fallback).
        target = pathlib.Path(SPACE_SCAN_ROOT if scan_root is None else scan_root)
        single = _scan_single_mount(
            target,
            mount_label=mount,
            owner_home_rel='' if mount == '/home' or str(target) == str(SPACE_SCAN_ROOT) else None,
            max_group_depth=max_depth,
            deadline=overall_deadline,
            entry_cap=entry_cap,
            inode_cap=inode_cap,
            monotonic=monotonic,
            enforce_owner=enforce_owner,
        )
        single.update({
            'part_of_root': bool(part_of_root),
            'root': '~' if mount == '/home' else mount,
            'day': china_day,
            'scanned_at': round(at, 3),
            'scanned_iso': iso(at),
            'mounts': {mount: dict(single)},
        })
        return _sanitize_storage_obj(single)

    # Multi-mount scan across distinct mounts (e.g. /, /home, /boot), deduplicating shared filesystems.
    mounts_out: dict[str, dict] = {}
    alias_map = dict(aliases or {})
    for alias_m, primary_m in alias_map.items():
        mounts_out[alias_m] = {
            'available': False,
            'status': 'part_of_root' if primary_m == '/' else 'shared_mount',
            'alias_of': primary_m,
            'mount': alias_m,
        }

    # Scan smaller mounts (/boot) first so unused budget carries over to larger mounts (/home, /).
    ordered_specs = sorted(
        mount_specs,
        key=lambda sp: (0 if sp.get('mount') == '/boot' else 1 if sp.get('mount') == '/home' else 2),
    )
    remaining_specs = len(ordered_specs)
    remaining_entries = max(1, int(entry_cap))
    for spec in ordered_specs:
        m_label = str(spec['mount'])
        m_path = pathlib.Path(spec['path'])
        owner_rel = spec.get('owner_home_rel')
        now_m = float(monotonic())
        time_left = max(0.0, overall_deadline - now_m)
        per_mount_budget = (time_left / remaining_specs) if remaining_specs > 1 else time_left
        m_deadline = min(overall_deadline, now_m + max(0.02, per_mount_budget))
        per_mount_entries = max(1, remaining_entries // max(1, remaining_specs))
        res = _scan_single_mount(
            m_path,
            mount_label=m_label,
            owner_home_rel=owner_rel,
            max_group_depth=max_depth,
            deadline=m_deadline,
            entry_cap=per_mount_entries,
            inode_cap=inode_cap,
            monotonic=monotonic,
            enforce_owner=enforce_owner,
        )
        mounts_out[m_label] = res
        remaining_specs -= 1
        remaining_entries = max(1, remaining_entries - int(res.get('entries_scanned') or 0))

    # Pick the primary summary mount (/home if distinct and available, else /, else first available).
    preferred_order = ('/home', '/', '/boot')
    primary_mount = None
    for cand in preferred_order:
        rec = mounts_out.get(cand)
        if isinstance(rec, dict) and rec.get('available') is True:
            primary_mount = cand
            break
    if primary_mount is None:
        first_spec = ordered_specs[0]['mount'] if ordered_specs else '/home'
        primary_rec = mounts_out.get(first_spec) or {'available': False, 'status': 'unavailable', 'reason': 'unavailable'}
        return _sanitize_storage_obj({
            'available': False,
            'status': 'unavailable',
            'reason': primary_rec.get('reason') or 'unavailable',
            'partial': False,
            'reasons': [],
            'mount': first_spec,
            'part_of_root': alias_map.get('/home') == '/',
            'root': first_spec,
            'day': china_day,
            'scanned_at': round(at, 3),
            'scanned_iso': iso(at),
            'mounts': mounts_out,
            'folders': [],
            'files': [],
        })

    prim = mounts_out[primary_mount]
    any_partial = any(
        isinstance(v, dict) and v.get('available') is True and v.get('partial') is True
        for v in mounts_out.values()
    )
    all_reasons = sorted({
        r
        for v in mounts_out.values()
        if isinstance(v, dict) and v.get('available') is True
        for r in (v.get('reasons') or ())
    })
    return _sanitize_storage_obj({
        'available': True,
        'status': 'partial' if any_partial else 'complete',
        'reason': prim.get('reason') or (all_reasons[0] if all_reasons else ''),
        'reasons': all_reasons,
        'partial': any_partial,
        'mount': primary_mount,
        'scope': prim.get('scope') or f'{primary_mount} (owner-readable)',
        'part_of_root': alias_map.get('/home') == '/',
        'root': '~' if primary_mount == '/home' else primary_mount,
        'dev': prim.get('dev'),
        'day': china_day,
        'scanned_at': round(at, 3),
        'scanned_iso': iso(at),
        'entries_scanned': sum(int(v.get('entries_scanned') or 0) for v in mounts_out.values() if isinstance(v, dict) and v.get('available') is True),
        'unreadable_entries': sum(int(v.get('unreadable_entries') or 0) for v in mounts_out.values() if isinstance(v, dict) and v.get('available') is True),
        'skipped_podman': any(bool(v.get('skipped_podman')) for v in mounts_out.values() if isinstance(v, dict)),
        'skipped_virtual': any(bool(v.get('skipped_virtual')) for v in mounts_out.values() if isinstance(v, dict)),
        'total_bytes': prim.get('total_bytes', 0),
        'other_folders_bytes': prim.get('other_folders_bytes', 0),
        'other_folders_count': prim.get('other_folders_count', 0),
        'folders': prim.get('folders') or [],
        'files': prim.get('files') or [],
        'mounts': mounts_out,
    })


def _space_scan_worker_main(argv: list[str]) -> int:
    """Isolated low-priority worker entrypoint executed in a separate subprocess with owner credentials."""
    try:
        os.nice(19)
    except OSError:
        pass
    try:
        raw_cfg = sys.stdin.read(64 * 1024)
        cfg = json.loads(raw_cfg) if raw_cfg.strip() else {}
    except Exception:
        return 2
    if not isinstance(cfg, dict):
        return 2
    result = collect_space_scan(
        scan_root=None,
        mount_specs=cfg.get('mount_specs') or [],
        aliases=cfg.get('aliases') or {},
        max_depth=int(cfg.get('max_depth', SPACE_SCAN_MAX_DEPTH)),
        time_cap_s=float(cfg.get('time_cap_s', SPACE_SCAN_TIME_CAP_S)),
        entry_cap=int(cfg.get('entry_cap', SPACE_SCAN_ENTRY_CAP)),
        inode_cap=int(cfg.get('inode_cap', SPACE_SCAN_INODE_CAP)),
        now=cfg.get('now'),
    )
    out = json.dumps(result, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    if len(out) > SPACE_SCAN_WORKER_MAX_OUTPUT_BYTES:
        fallback = {
            'available': False, 'status': 'oversized', 'reason': 'oversized',
            'day': result.get('day', ''), 'scanned_at': result.get('scanned_at'), 'scanned_iso': result.get('scanned_iso'),
        }
        out = json.dumps(fallback, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    sys.stdout.buffer.write(out)
    sys.stdout.buffer.flush()
    return 0


def run_space_scan_subprocess(
    mount_specs: list[dict],
    *,
    aliases: dict[str, str] | None = None,
    time_cap_s: float = SPACE_SCAN_TIME_CAP_S,
    entry_cap: int = SPACE_SCAN_ENTRY_CAP,
    now: float | None = None,
    owner: str = c.OWNER,
    cmd: list[str] | None = None,
) -> dict:
    """Run the bounded space scan in an isolated low-priority owner-credential subprocess.

    The parent (root) never enumerates owner-writable paths; wall-clock timeout and output bytes are
    hard-enforced so a slow or failing scan can never block the monitor sweep past its budget.
    """
    import select

    at = float(time.time() if now is None else now)
    china_day = dt.datetime.fromtimestamp(at, tz=CHINA_TZ).strftime('%Y-%m-%d')
    wall_cap = max(0.1, float(time_cap_s))
    worker_cap = max(0.05, wall_cap - 0.5) if wall_cap > 1.0 else max(0.05, wall_cap * 0.8)
    lib_dir = str(pathlib.Path(__file__).resolve().parent)
    worker_cmd = cmd if cmd is not None else [
        sys.executable, '-I', '-c',
        'import sys; sys.path.insert(0, sys.argv[1]); import om_monitor; sys.exit(om_monitor._space_scan_worker_main(sys.argv[2:]))',
        lib_dir,
    ]
    payload = json.dumps({
        'mount_specs': mount_specs,
        'aliases': aliases or {},
        'max_depth': SPACE_SCAN_MAX_DEPTH,
        'time_cap_s': worker_cap,
        'entry_cap': int(entry_cap),
        'inode_cap': SPACE_SCAN_INODE_CAP,
        'now': at,
    }, sort_keys=True, separators=(',', ':')).encode('utf-8')

    popen_kw: dict = {
        'stdin': subprocess.PIPE,
        'stdout': subprocess.PIPE,
        'stderr': subprocess.DEVNULL,
        'close_fds': True,
        'start_new_session': True,
    }
    if os.geteuid() == 0:
        import grp
        import pwd
        try:
            pw = pwd.getpwnam(owner)
        except KeyError:
            return {
                'available': False, 'status': 'unavailable', 'reason': 'unknown_owner',
                'day': china_day, 'scanned_at': round(at, 3), 'scanned_iso': iso(at),
            }
        extra_gids = [g.gr_gid for g in grp.getgrall() if owner in g.gr_mem]
        popen_kw.update(user=pw.pw_uid, group=pw.pw_gid, extra_groups=extra_gids)

    def _fail(reason: str) -> dict:
        return {
            'available': False,
            'status': 'unavailable',
            'reason': reason,
            'partial': False,
            'reasons': [reason],
            'day': china_day,
            'scanned_at': round(at, 3),
            'scanned_iso': iso(at),
            'folders': [],
            'files': [],
        }

    try:
        proc = subprocess.Popen(worker_cmd, **popen_kw)
    except OSError as error:
        return _fail(type(error).__name__)

    chunks: list[bytes] = []
    total_read = 0
    timed_out = False
    oversized = False
    deadline = time.monotonic() + wall_cap
    try:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(payload)
            proc.stdin.close()
        except OSError:
            pass
        out_fd = proc.stdout.fileno()
        os.set_blocking(out_fd, False)
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                break
            rlist, _, _ = select.select([out_fd], [], [], min(0.25, rem))
            if rlist:
                try:
                    chunk = os.read(out_fd, 8192)
                except BlockingIOError:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                total_read += len(chunk)
                if total_read > SPACE_SCAN_WORKER_MAX_OUTPUT_BYTES:
                    oversized = True
                    break
                chunks.append(chunk)
            elif proc.poll() is not None:
                # Drain any final buffered bytes after exit.
                try:
                    chunk = os.read(out_fd, 8192)
                    if chunk:
                        total_read += len(chunk)
                        if total_read > SPACE_SCAN_WORKER_MAX_OUTPUT_BYTES:
                            oversized = True
                            break
                        chunks.append(chunk)
                        continue
                except (BlockingIOError, OSError):
                    pass
                break
        if timed_out or oversized:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=2.0)
            return _fail('time_cap' if timed_out else 'oversized')
        try:
            rc = proc.wait(timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=2.0)
            return _fail('time_cap')
    finally:
        with contextlib.suppress(OSError):
            if proc.stdout:
                proc.stdout.close()
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=2.0)

    if rc != 0:
        return _fail(f'worker_exit_{rc}')
    try:
        doc = json.loads(b''.join(chunks).decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return _fail('malformed_worker_output')
    if not isinstance(doc, dict):
        return _fail('malformed_worker_output')
    return _sanitize_storage_obj(doc)


def parse_psi(text: str) -> dict | None:
    """Parse Linux /proc/pressure/memory text into {'some': avg60, 'full': avg60}, or None if invalid."""
    if not isinstance(text, str):
        return None
    parsed: dict[str, float] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        kind = parts[0]
        if kind not in ('some', 'full'):
            continue
        if kind in parsed:
            return None
        avg60 = None
        for token in parts[1:]:
            k, sep, v = token.partition('=')
            if sep and k == 'avg60':
                try:
                    val = float(v)
                except ValueError:
                    return None
                if not math.isfinite(val) or val < 0.0 or val > 100.0:
                    return None
                avg60 = val
                break
        if avg60 is None:
            return None
        parsed[kind] = avg60
    if 'some' not in parsed or 'full' not in parsed:
        return None
    return parsed


def collect_pressure(*, proc_root=pathlib.Path('/proc')) -> dict:
    """Read host /proc/pressure/memory avg60; CPU and I/O never warn (#766)."""
    psi_path = pathlib.Path(proc_root) / 'pressure' / 'memory'
    covers = ['dev/observed:pressure']
    try:
        raw = psi_path.read_text(encoding='utf-8', errors='replace')
    except OSError as error:
        why = f'/proc/pressure/memory unavailable: {type(error).__name__}'
        return {
            'findings': [blind('dev', 'pressure-memory', why)],
            'covers': covers,
            'readings': {'memory': {'state': 'unavailable', 'reason': why}},
        }
    psi = parse_psi(raw)
    if psi is None:
        why = '/proc/pressure/memory unavailable: malformed PSI reading'
        return {
            'findings': [blind('dev', 'pressure-memory', why)],
            'covers': covers,
            'readings': {'memory': {'state': 'unavailable', 'reason': why}},
        }
    some_avg60, full_avg60 = psi['some'], psi['full']
    some_bad = some_avg60 >= PRESSURE_MEMORY_SOME_WARN
    full_bad = full_avg60 > PRESSURE_FULL_WARN
    bad = some_bad or full_bad
    covers.append('dev/observed:pressure-memory')
    reading = {'state': 'warn' if bad else 'ok', 'some_avg60': some_avg60, 'full_avg60': full_avg60}
    if bad:
        reading['command'] = PRESSURE_MEMORY_DIAGNOSTIC_CMD
        detail = f'some avg60={some_avg60:.2f}%, full avg60={full_avg60:.2f}%; check: {PRESSURE_MEMORY_DIAGNOSTIC_CMD}'
        item = finding('dev', 'pressure:memory', 'WARN', detail, source='pressure')
    else:
        detail = f'some avg60={some_avg60:.2f}%, full avg60={full_avg60:.2f}%'
        item = finding('dev', 'pressure:memory', 'PASS', detail, source='pressure')
    item['pressure'] = {'some': some_bad, 'full': full_bad}
    return {'findings': [item], 'covers': covers, 'readings': {'memory': reading}}


MEMORY_TOOLS_MAX_PROCS = 2500
MEMORY_TOOLS_TIME_BUDGET_S = 2.0
MEMORY_TOOLS_STATUS_MAX_BYTES = 4096
MEMORY_TOOLS_MAX_GROUPS = 200
MEMORY_TOOLS_MAX_ITEMS = 16
CGROUP_ROOT = pathlib.Path('/sys/fs/cgroup')
CGROUP_MAX_DIRS = 256
CGROUP_MAX_ENTRIES = 16_384
CGROUP_MAX_DEPTH = 4
CGROUP_TIME_BUDGET_S = 1.0
CGROUP_MEM_MAX_BYTES = 64
MEMORY_SERVICES_MAX_ITEMS = 16
_CGROUP_HEX_ESC = re.compile(r'\\x([0-9a-fA-F]{2})')


def _unescape_cgroup_name(name: str) -> str:
    unescaped = _CGROUP_HEX_ESC.sub(lambda m: chr(int(m.group(1), 16)), name)
    return _sanitize_utf8_text(unescaped, 80) or _sanitize_utf8_text(name, 80) or ''


def _read_cgroup_memory_current(dir_path: str) -> tuple[int | None, bool, bool]:
    """Read one cgroup's memory.current without following symlinks. Returns (bytes, existed, unreadable)."""
    mem_path = os.path.join(dir_path, 'memory.current')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = -1
    try:
        fd = os.open(mem_path, flags)
        st_info = os.fstat(fd)
        if not stat_mod.S_ISREG(st_info.st_mode):
            return None, True, True
        with os.fdopen(fd, 'rb') as fh:
            fd = -1
            raw = fh.read(CGROUP_MEM_MAX_BYTES + 1)
    except OSError as error:
        if error.errno == errno.ENOENT:
            return None, False, False
        return None, True, True
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > CGROUP_MEM_MAX_BYTES:
        return None, True, True
    text = raw.strip()
    if not text or not text.isascii() or not text.isdigit():
        return None, True, True
    return int(text), True, False


def collect_memory_services(
    *,
    cgroup_root: pathlib.Path = CGROUP_ROOT,
    now: float | None = None,
    interval_s: int = PROFILE['interval_s'],
    max_dirs: int = CGROUP_MAX_DIRS,
    max_entries: int | None = None,
    max_depth: int = CGROUP_MAX_DEPTH,
    max_items: int = MEMORY_SERVICES_MAX_ITEMS,
    time_budget_s: float = CGROUP_TIME_BUDGET_S,
    monotonic=time.monotonic,
) -> dict:
    """Bounded independent cgroup v2 memory.current summary without parent+child double-counting (#856)."""
    at = float(time.time() if now is None else now)
    root = pathlib.Path(cgroup_root)
    try:
        root_it = os.scandir(root)
    except OSError as error:
        return {
            'available': False,
            'status': 'unavailable',
            'reason': type(error).__name__,
            'reasons': [],
            'partial': False,
            'metric': 'cgroup_memory_current',
            'cadence_s': int(interval_s),
            'sampled_at': round(at, 3),
            'total_groups': 0,
            'other_bytes': 0,
            'other_count': 0,
            'items': [],
        }

    deadline = float(monotonic()) + max(0.02, float(time_budget_s))
    dir_cap = max(1, int(max_dirs))
    entry_cap = max(1, int(max_entries)) if max_entries is not None else min(CGROUP_MAX_ENTRIES, dir_cap * 64)
    visited_dirs = 0
    scanned_entries = 0
    unreadable = 0
    saw_memory_current = False
    reasons: list[str] = []
    raw_entries: list[tuple[tuple[str, ...], int]] = []

    def _add_reason(code: str) -> None:
        if code not in reasons:
            reasons.append(code)

    def _record_node(dir_path: str, rel_parts: tuple[str, ...]) -> None:
        nonlocal unreadable, saw_memory_current
        val, existed, bad = _read_cgroup_memory_current(dir_path)
        if existed:
            saw_memory_current = True
        if bad:
            unreadable += 1
            return
        if val is not None and val > 0:
            raw_entries.append((rel_parts, val))

    def _scan_iter(it, rel_parts: tuple[str, ...], depth: int) -> tuple[bool, bool]:
        """Stream one scandir iterator under shared dir/entry/time budgets.

        Returns (visited_any_child_dir, stopped_early).
        """
        nonlocal visited_dirs, scanned_entries, unreadable
        visited_any = False
        with it:
            for entry in it:
                if scanned_entries >= entry_cap:
                    _add_reason('dir_cap')
                    return visited_any, True
                if float(monotonic()) >= deadline:
                    _add_reason('time_cap')
                    return visited_any, True
                scanned_entries += 1
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    unreadable += 1
                    continue
                if not is_dir:
                    continue
                if depth > max_depth:
                    _add_reason('depth_cap')
                    return False, False
                if visited_dirs >= dir_cap:
                    _add_reason('dir_cap')
                    return visited_any, True
                visited_dirs += 1
                visited_any = True
                child_rel = rel_parts + (entry.name,)
                if not entry.name.endswith('.slice'):
                    # Unit cgroup (.service, .scope, .mount, .socket): memory.current already includes
                    # internal sub-cgroups, so record it and never descend.
                    _record_node(entry.path, child_rel)
                    continue
                try:
                    child_it = os.scandir(entry.path)
                except OSError:
                    unreadable += 1
                    continue
                child_visited, child_stopped = _scan_iter(child_it, child_rel, depth + 1)
                if not child_visited:
                    # Leaf .slice, max_depth reached before descending, or cap hit before any child visited:
                    # no child was recorded, so recording this slice preserves the no-overlap frontier.
                    if not child_stopped or 'time_cap' not in reasons:
                        _record_node(entry.path, child_rel)
                if child_stopped:
                    return visited_any, True
        return visited_any, False

    _scan_iter(root_it, (), 1)

    if unreadable > 0:
        _add_reason('unreadable')

    if not saw_memory_current and not raw_entries:
        return {
            'available': False,
            'status': 'unavailable',
            'reason': reasons[0] if reasons else ('unreadable' if unreadable > 0 else 'no_memory_controller'),
            'reasons': [],
            'partial': False,
            'metric': 'cgroup_memory_current',
            'cadence_s': int(interval_s),
            'sampled_at': round(at, 3),
            'total_groups': 0,
            'other_bytes': 0,
            'other_count': 0,
            'items': [],
        }

    base_counts: dict[str, int] = {}
    for rel_parts, _ in raw_entries:
        leaf = _unescape_cgroup_name(rel_parts[-1])
        base_counts[leaf] = base_counts.get(leaf, 0) + 1

    named: list[tuple[str, int]] = []
    for rel_parts, val in raw_entries:
        leaf = _unescape_cgroup_name(rel_parts[-1])
        if not leaf:
            continue
        if base_counts.get(leaf, 0) > 1 and len(rel_parts) >= 2:
            parent = _unescape_cgroup_name(rel_parts[-2])
            label_txt = f'{parent}/{leaf}' if parent else leaf
        else:
            label_txt = leaf
        named.append((label_txt[:80], val))

    named.sort(key=lambda pair: (-pair[1], pair[0]))
    top = named[:max_items]
    rest = named[max_items:]
    items = [{'name': name, 'bytes': val} for name, val in top]
    other_bytes = sum(val for _, val in rest)
    other_count = len(rest)
    partial = bool(reasons)
    return {
        'available': True,
        'status': 'partial' if partial else 'complete',
        'reason': reasons[0] if partial else '',
        'reasons': reasons if partial else [],
        'partial': partial,
        'metric': 'cgroup_memory_current',
        'cadence_s': int(interval_s),
        'sampled_at': round(at, 3),
        'total_groups': len(named),
        'other_bytes': other_bytes,
        'other_count': other_count,
        'items': items,
    }


def collect_memory_tools(
    *,
    proc: pathlib.Path = pathlib.Path('/proc'),
    now: float | None = None,
    interval_s: int = PROFILE['interval_s'],
    max_procs: int = MEMORY_TOOLS_MAX_PROCS,
    time_budget_s: float = MEMORY_TOOLS_TIME_BUDGET_S,
    max_groups: int = MEMORY_TOOLS_MAX_GROUPS,
    max_items: int = MEMORY_TOOLS_MAX_ITEMS,
    monotonic=time.monotonic,
) -> dict:
    """Bounded per-program summed RSS summary from /proc/<pid>/status (no cmdline/environ, #856).

    Reads only Name and VmRSS from each numeric PID's status file with strict proc, group, byte,
    and wall-clock caps. Shared pages across processes may overlap in summed RSS and are labeled
    honestly via metric='summed_rss'.
    """
    at = float(time.time() if now is None else now)
    proc_root = pathlib.Path(proc)
    open_flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        entries = os.scandir(proc_root)
    except OSError as error:
        return {
            'available': False,
            'status': 'unavailable',
            'reason': type(error).__name__,
            'reasons': [],
            'partial': False,
            'metric': 'summed_rss',
            'cadence_s': int(interval_s),
            'sampled_at': round(at, 3),
            'items': [],
        }

    deadline = float(monotonic()) + max(0.05, float(time_budget_s))
    groups: dict[str, list[int]] = {}
    procs_scanned = 0
    unreadable_procs = 0
    overflow_bytes = 0
    overflow_procs = 0
    reasons: list[str] = []

    def _add_reason(code: str) -> None:
        if code not in reasons:
            reasons.append(code)

    with entries:
        for entry in entries:
            pid_name = entry.name
            if not pid_name.isascii() or not pid_name.isdigit():
                continue
            if procs_scanned >= max_procs:
                _add_reason('proc_cap')
                break
            if float(monotonic()) >= deadline:
                _add_reason('time_cap')
                break
            procs_scanned += 1
            status_path = os.path.join(entry.path, 'status')
            fd = -1
            try:
                fd = os.open(status_path, open_flags)
                st_info = os.fstat(fd)
                if not stat_mod.S_ISREG(st_info.st_mode):
                    unreadable_procs += 1
                    continue
                with os.fdopen(fd, 'rb') as fh:
                    fd = -1
                    raw = fh.read(MEMORY_TOOLS_STATUS_MAX_BYTES)
            except OSError as error:
                if error.errno not in (errno.ENOENT, errno.ESRCH):
                    unreadable_procs += 1
                continue
            finally:
                if fd >= 0:
                    os.close(fd)

            prog_name: str | None = None
            rss_kib: int | None = None
            for line in raw.splitlines():
                if prog_name is None and line.startswith(b'Name:'):
                    decoded = line[5:].strip().decode('utf-8', 'replace')
                    cleaned = _sanitize_utf8_text(decoded, 32)
                    if cleaned:
                        prog_name = cleaned
                elif line.startswith(b'VmRSS:'):
                    parts = line[6:].split()
                    if parts and parts[0].isascii() and parts[0].isdigit():
                        rss_kib = int(parts[0])
                    break
            if not prog_name or rss_kib is None or rss_kib <= 0:
                continue
            rss_bytes = rss_kib * 1024
            bucket = groups.get(prog_name)
            if bucket is not None:
                bucket[0] += rss_bytes
                bucket[1] += 1
            elif len(groups) < max_groups:
                groups[prog_name] = [rss_bytes, 1]
            else:
                overflow_bytes += rss_bytes
                overflow_procs += 1
                _add_reason('group_cap')

    if unreadable_procs > 0:
        _add_reason('unreadable_procs')

    if procs_scanned == 0 or (not groups and unreadable_procs > 0):
        return {
            'available': False,
            'status': 'unavailable',
            'reason': 'unreadable' if unreadable_procs > 0 else 'no_processes',
            'reasons': [],
            'partial': False,
            'metric': 'summed_rss',
            'cadence_s': int(interval_s),
            'sampled_at': round(at, 3),
            'procs_scanned': procs_scanned,
            'unreadable_procs': unreadable_procs,
            'items': [],
        }

    ranked = sorted(groups.items(), key=lambda kv: (-kv[1][0], kv[0]))
    top = ranked[:max_items]
    rest = ranked[max_items:]
    items = [{'name': name, 'bytes': total_b, 'procs': count} for name, (total_b, count) in top]
    other_bytes = sum(total_b for _, (total_b, _) in rest) + overflow_bytes
    other_procs = sum(count for _, (_, count) in rest) + overflow_procs
    other_count = len(rest)
    partial = bool(reasons)
    return {
        'available': True,
        'status': 'partial' if partial else 'complete',
        'reason': reasons[0] if partial else '',
        'reasons': reasons if partial else [],
        'partial': partial,
        'metric': 'summed_rss',
        'cadence_s': int(interval_s),
        'sampled_at': round(at, 3),
        'procs_scanned': procs_scanned,
        'unreadable_procs': unreadable_procs,
        'total_groups': len(ranked),
        'other_bytes': other_bytes,
        'other_count': other_count,
        'other_procs': other_procs,
        'other_overflow': overflow_procs > 0,
        'items': items,
    }


def collect_host_check(run=None) -> dict:
    if run is None:
        from om_doctor import check_rows
        return host_check_findings({'checks': check_rows(monitor=True)})
    rc, doc, err = run([PYTHON, '-I', str(ENTRY), 'host', 'check', '--json'], 300)
    if not isinstance(doc, dict) or not isinstance(doc.get('checks'), list):
        return {'findings': [blind('dev', 'host-check', err or 'no report')], 'covers': []}
    return host_check_findings(doc)


_WORKSPACE_DOMAIN_LABELS = {
    'layout': 'folder layout',
    'authority': 'folder permissions',
    'runtime_policy': 'Orca policy',
    'advisory': 'advisories',
}


def _workspace_and_policy_verdicts(ws_raw, pol):
    """Map update-status workspace & policy rows to Watch levels and plain-word details (#1377)."""
    pol = pol if isinstance(pol, dict) else {}
    ws = ws_raw if isinstance(ws_raw, dict) else {}
    pol_state = pol.get('state')
    policy_waiting = (pol_state == 'NOT_TESTED' and bool(pol.get('disk')) and not pol.get('detail'))

    if pol_state in ('CURRENT', 'STOPPED', 'N/A'):
        pol_level = 'PASS'
        pol_detail = ('Orca policy is current' if pol_state == 'CURRENT' else
                      'Orca is stopped; policy applies at the next start' if pol_state == 'STOPPED' else
                      'Orca policy not applicable')
    elif pol_state == 'PENDING_ACTIVATION':
        pol_level, pol_detail = 'INFO', 'new Orca policy waits for the next restart'
    elif policy_waiting:
        pol_level, pol_detail = 'INFO', 'Orca policy will be recorded at the next start'
    elif pol_state == 'NOT_TESTED':
        pol_level, pol_detail = 'UNKNOWN', 'could not inspect Orca policy'
    elif pol_state == 'DRIFT':
        pol_level, pol_detail = 'WARN', 'Orca policy on disk differs from expected'
    elif pol_state == 'UNCONFIGURED':
        pol_level, pol_detail = 'WARN', 'Orca policy is not configured'
    else:
        pol_level, pol_detail = 'WARN', 'Orca policy needs attention'

    ws_error = ws.get('detail')
    failing, warning, unknown = [], [], []
    for domain, status in ws.items():
        if domain == 'detail':
            continue
        if domain == 'runtime_policy' and status == 'NOT_TESTED' and policy_waiting and not ws_error:
            continue
        name = _WORKSPACE_DOMAIN_LABELS.get(domain, domain.replace('_', ' '))
        if status == 'FAIL':
            failing.append(name)
        elif status in ('DRIFT', 'WARN'):
            warning.append(name)
        elif status == 'NOT_TESTED':
            unknown.append(name)

    if failing:
        ws_level, ws_detail = 'FAIL', 'failed: ' + ', '.join(failing)
    elif warning:
        ws_level, ws_detail = 'WARN', 'needs attention: ' + ', '.join(warning)
    elif unknown:
        ws_level = 'UNKNOWN'
        ws_detail = ('could not verify project workspace (' + str(ws_error) + ')' if ws_error else
                     'could not verify: ' + ', '.join(unknown))
    else:
        ws_level = 'PASS'
        ws_detail = 'Orca policy will be recorded at the next start' if policy_waiting else 'all workspace checks passed'
    return (ws_level, ws_detail), (pol_level, pol_detail)


def update_status_findings(envelope) -> dict:
    m = envelope['data']
    r, cfg, pol, mt = m['release'], m['config'], m['policy'], m['maintenance']
    src = r.get('source_state')
    (ws_level, ws_detail), (pol_level, pol_detail) = _workspace_and_policy_verdicts(m.get('workspace'), pol)
    from om_release import stopped_before_changes, transaction_reason
    record = m.get('transaction') or {}
    tx, why = record.get('status'), transaction_reason(record)
    stopped = stopped_before_changes(record)
    hermes = m.get('hermes') or {}
    service = hermes.get('service')
    activation = ('PASS', 'no Hermes restart pending')
    if hermes.get('pending'):
        activation = ('INFO', 'a staged release waits for sudo omctl host hermes restart apply')
    elif hermes and (service in (None, 'unknown')
                     or service == 'active' and not (hermes.get('installed') and hermes.get('running'))):
        activation = ('UNKNOWN', hermes.get('detail') or 'Hermes activation state could not be verified')
    elif service == 'active':
        activation = ('PASS', 'running the installed release')
    f = lambda *a: finding(*a, source='update status')     # noqa: E731
    out = [
        f('dev', 'release-integrity', {'PASS': 'PASS', 'FAIL': 'FAIL'}.get(r.get('integrity'), 'UNKNOWN'),
          '; '.join(r.get('failures') or []) or 'installed tree ' + str(r.get('integrity'))),
        f('dev', 'release-record', 'PASS' if r.get('installed_state', 'ok') == 'ok' else 'FAIL',
          str(r.get('installed_detail') or r.get('installed_state'))),
        f('dev', 'release', 'PASS' if src == 'CURRENT' else 'WARN' if src == 'CHECKOUT_NEWER' else
          'UNKNOWN' if src in ('UNKNOWN', 'CHECKOUT_UNVERIFIED') else 'INFO',
          str(src) + ' (installed ' + str(r.get('installed'))
          + (', GitHub release ' if 'release_lookup' in r else ', checkout ')
          + str(r.get('checkout') or r.get('release_lookup')) + ')'),
        f('dev', 'config', {True: 'PASS', False: 'WARN'}.get(cfg.get('reconciled'), 'UNKNOWN'),
          ', '.join(cfg.get('drifted') or []) or 'reconciled ' + str(cfg.get('reconciled'))),
        # A tool that differs from its reviewed pin is the owner's decision (a pin release records it), as the host
        # check says, never a problem (4.1.4: it opened an incident for Orca's own reviewed update).
        f('dev', 'toolchain', 'UNKNOWN' if mt.get('toolchain_error') else 'INFO' if mt.get('toolchain_drift') else 'PASS',
          mt.get('toolchain_error') or ('installed differs from the reviewed pin: ' + ', '.join(mt['toolchain_drift'])
          + ' (your decision: a pin release records it)' if mt.get('toolchain_drift') else 'installed tools match the pins')),
        f('dev', 'release-transaction',
          'INFO' if stopped else 'FAIL' if tx in ('failed', 'refused') else 'PASS',
          ('last transaction stopped before changes' + (' at ' + str(record.get('phase')) + ': ' + why if why else ''))
          if stopped else
          'last transaction ' + str(tx) + (' at ' + str(record.get('phase')) + ': ' + why if why else '')),
        f('dev', 'workspace', ws_level, ws_detail),
        f('orca', 'policy', pol_level, pol_detail),
        f('hermes', 'activation', *activation),
    ]
    reboot = mt.get('reboot_pending')
    if isinstance(reboot, bool):
        out.append(f('dev', 'reboot-pending', 'INFO' if reboot else 'PASS',
                     'a new kernel is installed; reboot when convenient' if reboot else 'running the installed kernel'))
    return {'findings': out, 'covers': [], 'context': {'release': {
        'source_state': src, 'installed': r.get('installed'), 'checkout': r.get('checkout'),
        'checkout_sha': r.get('checkout_sha'), 'checkout_commit': r.get('checkout_commit'),
        'installed_commit': r.get('installed_commit'),
        **({'release_lookup': r['release_lookup']} if 'release_lookup' in r else {}),
    }}}


def collect_update_status(run=run_json) -> dict:
    rc, doc, err = run([PYTHON, '-I', str(ENTRY), 'host', 'update', 'status', '--json'], 180)
    if not isinstance(doc, dict) or not isinstance(doc.get('data'), dict):
        return {'findings': [blind('dev', 'update-status', err or 'no report')], 'covers': []}
    return update_status_findings(doc)


LIFECYCLE = {'gateway': 'PASS', 'interactive': 'PASS', 'transition': 'WARN', 'stopped': 'INFO', 'held': 'WARN',
             'outage': 'FAIL', 'conflict': 'FAIL', 'outage-or-held': 'WARN', 'unknown': 'UNKNOWN'}


def collect_hermes(lifecycle=None) -> dict:
    """Who owns the Hermes home, from PID1 alone (om_hermes_update.lifecycle). A deliberate stop is
    INFO; a chat that will not hand the home back is a WARN."""
    if lifecycle is None:
        import om_hermes_update
        lifecycle = om_hermes_update.lifecycle
    life = lifecycle()
    level = LIFECYCLE.get(life.get('mode'), 'UNKNOWN')
    if life.get('mode') == 'interactive' and life.get('level') != 'PASS':
        level = 'WARN'
    return {'findings': [finding('hermes', 'gateway', level, str(life.get('mode')) + ': ' + str(life.get('detail')),
                                 source='Hermes lifecycle')],
            'covers': [], 'context': {'lifecycle': {k: life.get(k) for k in ('mode', 'level', 'chat', 'gateway')}}}


#: The last good copy of Hermes may be this old; while it stays old it is said again only after a week (#263).
BACKUP_MAX_AGE_S = 3 * 86400
BACKUP_REPEAT_S = 7 * 86400


def backup_words(copy) -> str:
    return ('no good copy exists yet' if copy is None else
            'the last good copy is from ' + dt.datetime.fromtimestamp(copy, CHINA_TZ).strftime('%b %-d'))


def collect_hermes_backup() -> dict:
    """When the state of the last good copy was taken, from the record `preserve apply` keeps. Only where Hermes is
    installed and its copy has a repository and a recovery key. The finding is information: Monitor.backup_notice
    sends the message, outside the incidents, so that no gateway fault or maintenance hides it."""
    import om_hermes_paths as hp
    out = {'findings': [], 'covers': ['monitor/observed:hermes-backup']}
    settings = hp.read_settings()
    if not hp.CURRENT.exists() or not settings['state_repo'] or not settings['age_recipient']:
        return out
    try:
        lines = hp.PRESERVATIONS.read_text().splitlines()
    except FileNotFoundError:
        lines = []
    copy = None
    for line in lines:
        try:
            row = json.loads(line)
            # A row without a branch was written before branches were recorded: it counts for the configured one.
            if ('kind' not in row and row['result'] in ('published', 'no-change') and row['repo'] == settings['state_repo']
                    and row.get('branch', settings['branch']) == settings['branch']):
                # A copy uploaded late holds the state of its own day, not of the upload.
                copy = max(copy or 0, dt.datetime.fromisoformat(row.get('copied_at') or row['at']).timestamp())
        except (ValueError, KeyError, TypeError, AttributeError):
            continue                     # a torn line is no proof of a copy
    out['findings'] = [finding('hermes', 'backup', 'INFO', backup_words(copy), source='Hermes backup record')]
    out['context'] = {'hermes_backup': {'to': settings['state_repo'] + ' ' + settings['branch'], 'copy': copy}}
    return out


def relay_findings(reply, now) -> list:
    import om_telegram_relay as relay
    from om_telegram_results import telegram_update_pair
    f = lambda *a: finding(*a, source='relay status')     # noqa: E731

    def tri(value, good, bad):
        return 'PASS' if value == good else 'FAIL' if value == bad else 'UNKNOWN'
    custody = reply.get('custody')
    backlog, age = int(reply.get('backlog') or 0), int(reply.get('oldest_pending_age_s') or 0)
    out = [f('relay', 'service', 'PASS', 'answering on its control socket'),
           f('relay', 'upstream', tri(reply.get('upstream'), 'ok', 'failing'), 'Telegram API ' + str(reply.get('upstream'))),
           f('relay', 'token', tri(reply.get('token'), 'accepted', 'rejected'), 'bot token ' + str(reply.get('token'))),
           f('relay', 'identity', tri(reply.get('identity', 'ok'), 'ok', 'mismatch'), 'bot identity ' + str(reply.get('identity'))),
           f('relay', 'custody', {'relay-only-unexposed': 'PASS', 'relay-only-previously-exposed': 'WARN',
                                  'direct': 'FAIL'}.get(custody, 'UNKNOWN'), str(custody)),
           f('relay', 'backlog', 'WARN' if backlog >= relay.BACKLOG_WARN or age >= relay.AGE_WARN else 'PASS',
             str(backlog) + ' waiting for Hermes, oldest ' + str(age) + ' s')]
    try:
        last = dt.datetime.fromisoformat(str(reply.get('last_poll_at')).replace('Z', '+00:00')).timestamp()
    except ValueError:
        last = None
    if last is None:
        out.append(f('relay', 'poll', 'UNKNOWN', 'no successful Telegram poll recorded'))
    else:
        stale = now - last > STALE_POLL_S
        out.append(f('relay', 'poll', 'UNKNOWN' if stale else 'PASS',
                     ('stale: last successful poll ' if stale else 'last successful poll ') + iso(last)))
    proof = reply.get('reply_proof')
    uncovered = proof.get('uncovered') if isinstance(proof, dict) and proof.get('state') == 'ok' else None
    if not isinstance(uncovered, list) or not all(telegram_update_pair(pair) and pair[0] < relay.SERVED_BASE
                                                  for pair in uncovered):
        out.append(f('relay', 'reply-proof', 'UNKNOWN', 'proof for handled owner replies is unavailable'))
    elif uncovered:
        first = ', '.join(f'update {uid}, message {mid}' for uid, mid in uncovered[:5])
        out.append(f('relay', 'reply-proof', 'WARN', f'{len(uncovered)} handled without proof ({first})'))
    else:
        out.append(f('relay', 'reply-proof', 'PASS', 'retained handled owner replies have proof'))
    return out


def collect_relay(control=None, now=time.time) -> dict:
    if control is None:
        import om_telegram_relay
        control = om_telegram_relay.control
    try:
        reply = control({'v': 1, 'op': 'status', 'reply_proof': True})
        if reply == {'ok': False, 'error': 'unexpected or missing fields'}:
            reply = control({'v': 1, 'op': 'status'})  # Older relay during a rolling update.
    except (FileNotFoundError, ConnectionRefusedError) as e:
        return {'findings': [finding('relay', 'service', 'FAIL', 'its control socket does not answer (' + type(e).__name__
                                     + ')', source='relay status')], 'covers': [], 'context': {'relay': None}}
    except (OSError, ValueError) as e:
        return {'findings': [finding('relay', 'service', 'UNKNOWN', 'no status (' + type(e).__name__ + ')',
                                     source='relay status')], 'covers': [], 'context': {'relay': None}}
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        return {'findings': [finding('relay', 'service', 'UNKNOWN', 'answered without a status', source='relay status')],
                'covers': [], 'context': {'relay': None}}
    return {'findings': relay_findings(reply, now()), 'covers': [], 'context': {'relay': reply}}


def collect_admin(store, now=time.time) -> dict:
    """The operation store: a foreign store, operations whose outcome is unknown, and work that
    runs far past its unit's own limit."""
    f = lambda *a: finding(*a, source='operation store')     # noqa: E731
    out = [f('admin', 'store', 'FAIL' if store.foreign() else 'PASS', 'restored or copied store' if store.foreign()
             else 'matches its anchor')]
    state = store.state()
    out.append(f('admin', 'mode', 'INFO' if state.get('mode') != 'normal' else 'PASS', 'mode ' + str(state.get('mode'))))
    for op in store.list(states={'unknown', 'starting', 'running', 'cancel-requested'}):
        if op['state'] == 'unknown':
            out.append(f('admin', 'op:' + op['id'], 'WARN', op.get('capability', '?') + ' ended with an unknown outcome: '
                         + str(op.get('verdict') or '')))
            continue
        try:
            started = dt.datetime.fromisoformat(op['created_at']).timestamp()
        except (KeyError, ValueError):
            continue
        # An operation with its own time limit (a two-hour cleanup) is only overdue past that limit.
        minutes = ((op.get('plan') or {}).get('facts') or {}).get('minutes')
        limit = minutes * 60 + 600 if type(minutes) is int and minutes > 0 else 3600
        if now() - started > limit:
            # Stable words: the limit it passed, never a minute count that changes every sweep (SEAL #97 R9).
            out.append(f('admin', 'op:' + op['id'], 'WARN', op.get('capability', '?') + ' is still ' + op['state']
                         + ' past ' + ('its own ' + str(minutes) + '-minute limit' if limit != 3600 else 'an hour')))
    return {'findings': out, 'covers': ['admin/op:']}


def _operation_links(value):
    """Only typed operation-reference fields; never parse free text or command output."""
    refs = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if (key in ('op', 'operation', 'owner_operation', 'parent', 'resume', 'start')
                    and isinstance(item, str) and st.OP_ID.fullmatch(item)):
                refs.add(item)
            if isinstance(item, (dict, list)):
                refs.update(_operation_links(item))
    elif isinstance(value, list):
        for item in value:
            refs.update(_operation_links(item))
    return refs


def start_binding(row) -> bool:
    """A stored Pod start or continuation whose binding a kept reader uses: the coordinator terminal Orca recovery
    matches (om_orca_resume), or the worktree it and presentation (om_cleanup_state) read. Any other shape is none."""
    from om_admin_fam_pod import STARTS, STARTED
    pod = row.get('pod')
    if row.get('capability') not in STARTS or row.get('state') not in STARTED or not isinstance(pod, dict):
        return False
    links = pod.get('links') if isinstance(pod.get('links'), dict) else {}
    terminal = links.get('terminal') if isinstance(links.get('terminal'), dict) else {}
    return any(isinstance(value, str) and bool(value) for value in (terminal.get('handle'), pod.get('worktree')))


def prune_operations(store, *, now=None):
    """Retain record dependencies atomically with the existing store's removal pass.

    The keeper runs under Store.prune's lock, shared by role/work record writes.
    Their locked readers must not reacquire it or make native calls. A failed
    inventory aborts before any deletion, rather than looking like no references.
    """
    from om_roles_thin import RoleRecords
    retained = None

    def keep(op, inventory):
        nonlocal retained
        if retained is None:
            operations = {row['id']: row for row in inventory}
            from om_orca_maintenance import retains
            retained = (set(RoleRecords(store).operation_references_locked())
                        | {ident for ident, row in operations.items()
                           if retains(row) or start_binding(row)})
            from om_lead_tasks import retained_overview
            retained.update(retained_overview(store, operations=inventory)['operation_references'])
            import om_release
            retained.update(
                ident for ident in om_release.retained_broker_operation_ids(operations=operations)
                if ident in operations
            )
            pending = list(retained)
            while pending:
                ident = pending.pop()
                if ident not in operations:
                    raise st.StoreError('A retained record refers to an unavailable operation.')
                row = operations[ident]
                args = row.get('args') if isinstance(row.get('args'), dict) else {}     # a malformed shape names nothing
                links = _operation_links({key: args.get(key) for key in ('op', 'resume')})
                for key in ('work_continuation', 'conditional_maintenance', 'maintenance', 'work', 'cleanup', 'pod'):
                    links.update(_operation_links(row.get(key)))
                pending.extend(links - retained)
                retained.update(links)
        return op['id'] in retained

    return store.prune(now=now, keep_with_inventory=keep)


def infisical_facts():
    """(the last sign-in to Infisical or None, how many accounts' newest sync failed), from the broker's own records.
    Nothing here signs in."""
    import om_password_manager as pm
    unsynced = pm.unsynced()                     # first: a sign-in refused meanwhile is then seen, and covers its sync
    return pm.read_private(pm.SIGN_IN, 1024), unsynced


def collect_secrets(run=run_json, facts=infisical_facts) -> dict:
    rc, doc, err = run([PYTHON, '-I', str(ENTRY), 'secrets', 'status'], 60)
    if not isinstance(doc, dict) or 'configured' not in doc:
        return {'findings': [blind('secrets', 'secrets-status', err or 'refused (exit ' + str(rc) + ')')], 'covers': []}
    found = [finding('secrets', 'catalog', 'PASS' if doc['configured'] else 'WARN',
                     'catalog schema ' + str(doc.get('schema_version')) if doc['configured']
                     else 'no secrets catalog is configured', source='secrets status')]
    covers = ['secrets/observed:secrets-status']      # both blind spots end when their source answers again
    if doc['configured']:
        try:
            signed, unsynced = facts()
            failed = (signed or {}).get('failed')
            found += [finding('secrets', 'infisical-sign-in', 'FAIL' if failed else 'PASS',
                              'the last sign-in to Infisical failed (' + failed + '). Until one works, password changes '
                              'are saved on dev only' if failed
                              else 'the last sign-in worked' if signed else 'no sign-in recorded yet',
                              source='secrets broker'),
                      finding('secrets', 'infisical-sync', 'WARN' if unsynced else 'PASS',
                              'the last sync to Infisical did not finish for ' + str(unsynced) + ' account(s). '
                              'Nothing is lost on dev' if unsynced
                              else 'no unfinished sync', source='secrets broker')]
            covers.append('secrets/observed:secrets-broker')
        except Exception as error:
            found.append(blind('secrets', 'secrets-broker', type(error).__name__))
    return {'findings': found, 'covers': covers}


def observation(capability) -> dict:
    """One governed observation. Its client_ref is new each time: a reused one makes the request a
    duplicate of the first sweep's, which returns that old record and no result."""
    return {'v': 3, 'capability': capability, 'args': {}, 'client_ref': 'ce-monitor:' + secrets.token_hex(8)}


#: Edge failures that are the edge's own condition, not the monitor's blind spot.
EDGE_DOWN = ('gateway',)


def collect_edge(admin_factory, who_factory, *, now=time.time) -> dict:
    """Report only facts observed by the restricted gateway client."""
    edge_cadence_s = int(PROFILE['interval_s']) * int(COLLECTOR_CADENCE.get('edge', 2))

    def _edge_ctx(*, edge_healthy: bool, nginx_ok: bool, routes_doc: dict) -> dict:
        obs = float(now())
        return {
            'edge_preview_routes': {
                'observed_at': iso(obs),
                'observed_epoch': round(obs, 3),
                'cadence_s': edge_cadence_s,
                'edge_healthy': bool(edge_healthy),
                'nginx_ok': nginx_ok,
                'routes_doc': routes_doc,
            },
        }

    admin = admin_factory()
    if not admin.policy.get('edge'):
        return {
            'findings': [finding('edge', 'reachable', 'UNKNOWN', 'not observed: the accepted policy names no ce-edge '
                                 '(sudo omctl host admin setup)', source='edge', investigable=False)],
            'covers': [],
            'context': _edge_ctx(
                edge_healthy=False, nginx_ok=False,
                routes_doc={'available': False, 'status': 'unknown', 'reason': 'not_configured',
                            'observed_at': None, 'routes': [], 'failed_count': 0, 'truncated': False},
            ),
        }

    def ask(capability):
        try:
            reply = admin.request(observation(capability), who_factory())
        except Exception as e:
            return None, str(getattr(e, 'code', '') or type(e).__name__), 'refused: ' + str(getattr(e, 'code', '') or type(e).__name__)
        result = reply.get('result') if isinstance(reply.get('result'), dict) else None
        if result is None or result.get('ok') is not True:
            return None, (result or {}).get('code'), (result or {}).get('verdict') or reply.get('error') or 'no result'
        return result, None, None

    result, code, why = ask('edge.health')
    if result is None:
        level = 'FAIL' if code in EDGE_DOWN else 'UNKNOWN'
        return {
            'findings': [finding('edge', 'reachable', level, ('' if level == 'FAIL' else 'not observed: ') + str(why),
                                 source='edge.health', investigable=level == 'FAIL')],
            'covers': [],
            'context': _edge_ctx(
                edge_healthy=False, nginx_ok=False,
                routes_doc={'available': False, 'status': 'unknown', 'reason': str(code or 'unreachable')[:64],
                            'observed_at': None, 'routes': [], 'failed_count': 0, 'truncated': False},
            ),
        }
    data = result.get('data') if isinstance(result.get('data'), dict) else {}
    checks = data.get('checks') or (result.get('native') or {}).get('checks') or {}
    out = []
    for name, rc in sorted(checks.items()):
        target = HOST_ROWS.get('edge:' + name)
        if target and (type(rc) is not int or rc not in (0, 1)):
            out.append(finding(*target, 'UNKNOWN', 'not observed', source='edge.health', investigable=False))
        elif target == ('edge', 'reboot-pending'):
            out.append(finding(*target, 'PASS' if rc == 0 else 'INFO', 'running the installed kernel' if rc == 0
                               else 'a new kernel is installed; reboot ce-edge when convenient', source='edge.health'))
        elif target:
            out.append(finding(*target, 'PASS' if rc == 0 else 'FAIL', 'answered' if rc == 0 else 'exit ' + str(rc),
                               source='edge.health'))
    if not out:
        out.append(finding('edge', 'reachable', 'UNKNOWN', 'not observed: edge.health answered no checks',
                           source='edge.health', investigable=False))
    raw_routes = data.get('preview_routes')
    routes_doc = raw_routes if isinstance(raw_routes, dict) else {
        'available': False, 'status': 'unknown', 'reason': 'not_reported',
        'observed_at': None, 'routes': [], 'failed_count': 0, 'truncated': False,
    }
    nginx = (checks.get('nginx'), checks.get('nginx-active'))
    nginx_ok = all(rc == 0 for rc in nginx) if all(type(rc) is int and rc in (0, 1) for rc in nginx) else None
    covers = []
    return {
        'findings': out,
        'covers': covers,
        'context': _edge_ctx(
            edge_healthy=bool(data.get('healthy', False)),
            nginx_ok=nginx_ok,
            routes_doc=routes_doc,
        ),
    }


def _read_preview_file(dir_fd: int, filename: str) -> bytes | None:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(filename, flags, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat_mod.S_ISREG(info.st_mode) or info.st_size > PREVIEW_MAX_RECORD_BYTES:
            return None
        chunks = bytearray()
        while len(chunks) <= PREVIEW_MAX_RECORD_BYTES:
            piece = os.read(fd, PREVIEW_MAX_RECORD_BYTES + 1 - len(chunks))
            if not piece:
                break
            chunks.extend(piece)
        if len(chunks) > PREVIEW_MAX_RECORD_BYTES:
            return None
        return bytes(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def _validate_local_preview_for_probe(raw, *, now_dt: dt.datetime) -> dict | None:
    if not isinstance(raw, dict):
        return None
    try:
        ident = c.name(raw.get('id'), c.SLUG)
        hostname = c.preview_hostname(raw.get('hostname'))
        project = c.name(raw.get('project'), c.REPO)
    except (TypeError, ValueError):
        return None
    kind = raw.get('type')
    if not isinstance(kind, str) or kind not in ('ephemeral', 'canary'):
        return None
    port = raw.get('port')
    if type(port) is not int or not (c.PREVIEW_PORTS[0] <= port <= c.PREVIEW_PORTS[1]):
        return None
    if raw.get('access') != 'public':
        return None
    ttl_minutes = raw.get('ttl_minutes')
    if type(ttl_minutes) is not int or not (2 <= ttl_minutes <= c.PREVIEW_MAX_TTL):
        return None
    exp_raw = raw.get('expires_at')
    if not isinstance(exp_raw, str) or not (0 < len(exp_raw) <= 128):
        return None
    try:
        expires_at = c.utc_parse(exp_raw)
    except (TypeError, ValueError, OverflowError):
        return None
    hp = raw.get('health_path')
    if not isinstance(hp, str) or not PREVIEW_HEALTH_PATH_RE.fullmatch(hp) or '..' in hp.split('/'):
        return None
    return {
        'id': ident,
        'project': project,
        'type': kind,
        'hostname': hostname,
        'port': port,
        'access': 'public',
        'ttl_minutes': ttl_minutes,
        'expires_at': expires_at.isoformat(),
        'expired': expires_at <= now_dt,
        'health_path': hp,
    }


def _read_preview_units_batch(unit_names: list[str], *, runner=None) -> tuple[dict[str, dict] | None, str | None]:
    """Read LoadState, ActiveState and SubState for all preview units in one bounded systemctl call."""
    if not unit_names:
        return {}, None
    argv = ['systemctl', 'show', '--no-pager', '-p', 'Id', '-p', 'LoadState', '-p', 'ActiveState', '-p', 'SubState', '--', *unit_names]
    try:
        if runner is not None:
            rc, out = runner(argv, PREVIEW_SYSTEMCTL_TIMEOUT_S)
        else:
            proc = subprocess.run(
                argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=PREVIEW_SYSTEMCTL_TIMEOUT_S, close_fds=True,
            )
            rc, out = proc.returncode, proc.stdout
    except subprocess.TimeoutExpired:
        return None, 'systemctl_timeout'
    except OSError:
        return None, 'systemctl_unavailable'
    if rc != 0 or not isinstance(out, str) or len(out) > 256 * 1024:
        return None, 'systemctl_failed'
    parsed: dict[str, dict] = {}
    for block in out.strip().split('\n\n'):
        props: dict[str, str] = {}
        for line in block.splitlines():
            key, sep, val = line.partition('=')
            if sep:
                props[key.strip()] = val.strip()
        uid = props.get('Id')
        if uid:
            parsed[uid] = props
    return parsed, None


def _map_unit_state(props: dict[str, str] | None) -> tuple[str, str | None]:
    if not isinstance(props, dict) or not props:
        return 'unknown', 'unit_not_reported'
    load = props.get('LoadState', '')
    active = props.get('ActiveState', '')
    if load == 'not-found':
        return 'inactive', 'unit_not_found'
    if load != 'loaded':
        return 'unknown', 'unit_load_' + (load[:24] or 'unknown')
    if active == 'active':
        return 'active', None
    if active in ('activating', 'reloading'):
        return 'starting', None
    if active == 'deactivating':
        return 'stopping', None
    if active == 'failed':
        return 'failed', 'unit_failed'
    if active == 'inactive':
        return 'inactive', 'unit_inactive'
    return 'unknown', 'unit_state_unknown'


def _probe_local_preview_http(*, hostname: str, port: int, health_path: str, timeout: float) -> tuple[str, int | None, str | None]:
    """Fixed-address HTTP GET health probe against DEV_LAN:port with hard wall-clock deadline."""
    if type(port) is not int or not (c.PREVIEW_PORTS[0] <= port <= c.PREVIEW_PORTS[1]):
        return 'unknown', None, 'invalid_port'
    try:
        host = c.preview_hostname(hostname)
    except (TypeError, ValueError):
        return 'unknown', None, 'invalid_host'
    if not isinstance(health_path, str) or not PREVIEW_HEALTH_PATH_RE.fullmatch(health_path) or '..' in health_path.split('/'):
        return 'unknown', None, 'invalid_path'
    try:
        raw_timeout = float(timeout)
    except (TypeError, ValueError):
        raw_timeout = PREVIEW_PROBE_TIMEOUT_S
    if not math.isfinite(raw_timeout):
        raw_timeout = PREVIEW_PROBE_TIMEOUT_S
    if raw_timeout <= 0.0:
        return 'failed', None, 'timeout'
    wall_timeout = min(PREVIEW_PROBE_TIMEOUT_S, max(0.05, raw_timeout))
    deadline_str = f'{wall_timeout:.3f}'
    argv = [
        '/usr/bin/curl',
        '--disable',
        '--noproxy', '*',
        '--proto', '=http',
        '--no-location',
        '--request', 'GET',
        '--silent',
        '--output', '/dev/null',
        '--write-out', '%{http_code}',
        '--connect-timeout', deadline_str,
        '--max-time', deadline_str,
        '--header', f'Host: {host}',
        '--header', 'Connection: close',
        '--',
        f'http://{c.DEV_LAN}:{port}{health_path}',
    ]
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors='replace',
            timeout=wall_timeout,
            close_fds=True,
            env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'},
        )
    except subprocess.TimeoutExpired:
        return 'failed', None, 'timeout'
    except OSError:
        return 'failed', None, 'unreachable'
    if proc.returncode == 28:
        return 'failed', None, 'timeout'
    if proc.returncode != 0:
        return 'failed', None, 'unreachable'
    out = (proc.stdout or '').strip()
    if len(out) != 3 or not out.isascii() or not out.isdigit():
        return 'failed', None, 'unreachable'
    status = int(out)
    if not (100 <= status <= 599):
        return 'failed', None, 'unreachable'
    if 200 <= status < 300:
        return 'ok', status, None
    if 300 <= status < 400:
        return 'failed', status, 'redirect_refused'
    return 'failed', status, f'http_{status}'


def _preview_identity(rec: dict) -> dict:
    return {
        'id': rec['id'],
        'project': rec['project'],
        'type': rec['type'],
        'hostname': rec['hostname'],
        'port': rec['port'],
        'access': rec['access'],
        'ttl_minutes': rec['ttl_minutes'],
        'expires_at': rec['expires_at'],
    }


def _match_edge_route(rec: dict, edge_context: dict | None, *, now_epoch: float) -> dict:
    if not isinstance(edge_context, dict):
        return {'state': 'unknown', 'reason': 'not_observed', 'observed_at': None}
    obs_iso = edge_context.get('observed_at') if isinstance(edge_context.get('observed_at'), str) else None
    obs_epoch = edge_context.get('observed_epoch')
    cadence_s = edge_context.get('cadence_s')
    if (type(obs_epoch) not in (int, float) or not math.isfinite(obs_epoch)
            or type(cadence_s) not in (int, float) or cadence_s <= 0):
        return {'state': 'unknown', 'reason': 'not_observed', 'observed_at': None}
    if now_epoch - float(obs_epoch) > 2.0 * float(cadence_s):
        return {'state': 'stale', 'reason': 'stale', 'observed_at': obs_iso}
    routes_doc = edge_context.get('routes_doc')
    if not isinstance(routes_doc, dict) or routes_doc.get('available') is not True:
        reason = str((routes_doc or {}).get('reason') or 'unavailable')[:64]
        return {'state': 'unknown', 'reason': reason, 'observed_at': obs_iso}
    raw_routes = routes_doc.get('routes')
    if not isinstance(raw_routes, list):
        return {'state': 'unknown', 'reason': 'incompatible', 'observed_at': obs_iso}
    matched = None
    for entry in raw_routes:
        if isinstance(entry, dict) and entry.get('id') == rec['hostname']:
            matched = entry
            break
    if matched is None:
        if routes_doc.get('truncated') or int(routes_doc.get('failed_count') or 0) > 0:
            return {'state': 'unknown', 'reason': 'incomplete_edge_read', 'observed_at': obs_iso}
        return {'state': 'absent', 'reason': 'not_routed', 'observed_at': obs_iso}
    if (matched.get('hostname') != rec['hostname'] or matched.get('kind') != 'preview'
            or matched.get('target') != f"{c.DEV_LAN}:{rec['port']}" or matched.get('visibility') != 'public'
            or matched.get('health_path') != rec.get('health_path') or type(matched.get('expires_at')) is not int):
        return {'state': 'unknown', 'reason': 'identity_mismatch', 'observed_at': obs_iso}
    if matched['expires_at'] <= now_epoch or rec['expired']:
        return {'state': 'expired', 'reason': 'expired', 'observed_at': obs_iso}
    if edge_context.get('nginx_ok') is False:
        return {'state': 'failing', 'reason': 'edge_nginx_unhealthy', 'observed_at': obs_iso}
    if edge_context.get('nginx_ok') is not True or matched.get('tested') is not True:
        return {'state': 'unknown', 'reason': 'not_observed', 'observed_at': obs_iso}
    return {'state': 'active', 'reason': None, 'observed_at': obs_iso}


def collect_preview_health(
    *,
    reg_root: pathlib.Path | None = None,
    edge_context: dict | None = None,
    prev_state: dict | None = None,
    now: float | None = None,
    clock=None,
    monotonic=time.monotonic,
    systemctl_runner=None,
    http_prober=None,
) -> dict:
    """Observe local systemd unit state, fixed-address HTTP health and edge route state per preview."""
    now_epoch = float(time.time() if now is None else now)
    now_dt = dt.datetime.fromtimestamp(now_epoch, tz=dt.timezone.utc)
    obs_clock = (lambda: now_epoch) if clock is None else clock
    local_cadence_s = int(PROFILE['interval_s'])
    edge_cadence_s = int(PROFILE['interval_s']) * int(COLLECTOR_CADENCE.get('edge', 2))
    edge_obs_at = edge_context.get('observed_at') if isinstance(edge_context, dict) else None
    folder = c.LOCAL_REG if reg_root is None else pathlib.Path(reg_root)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
    try:
        dir_fd = os.open(str(folder), dir_flags)
    except OSError:
        return {
            'available': False, 'status': 'unavailable', 'reason': 'registry_unavailable',
            'observed_at': iso(now_epoch), 'cadence_s': local_cadence_s,
            'edge_cadence_s': edge_cadence_s, 'edge_observed_at': edge_obs_at, 'items': {},
        }

    records_list: list[dict] = []
    seen_ids: set[str] = set()
    try:
        names = sorted(name for name in os.listdir(dir_fd) if name.endswith('.json'))[:PREVIEW_MAX_FILES]
        for filename in names:
            raw_bytes = _read_preview_file(dir_fd, filename)
            if raw_bytes is None:
                continue
            try:
                doc = json.loads(raw_bytes.decode('utf-8'))
            except (UnicodeDecodeError, ValueError, RecursionError):
                continue
            rec = _validate_local_preview_for_probe(doc, now_dt=now_dt)
            if rec is None or rec['id'] in seen_ids:
                continue
            seen_ids.add(rec['id'])
            records_list.append(rec)
    except OSError:
        return {
            'available': False, 'status': 'unavailable', 'reason': 'registry_unreadable',
            'observed_at': iso(now_epoch), 'cadence_s': local_cadence_s,
            'edge_cadence_s': edge_cadence_s, 'edge_observed_at': edge_obs_at, 'items': {},
        }
    finally:
        os.close(dir_fd)

    if not records_list:
        return {
            'available': True, 'status': 'none', 'reason': None,
            'observed_at': iso(now_epoch), 'cadence_s': local_cadence_s,
            'edge_cadence_s': edge_cadence_s, 'edge_observed_at': edge_obs_at, 'items': {},
        }

    records_list.sort(key=lambda r: r['id'])
    probed_slice = records_list[:PREVIEW_MAX_PROBES]
    unit_names = [f"om-preview-{rec['id']}.service" for rec in probed_slice]
    units_map, unit_err = _read_preview_units_batch(unit_names, runner=systemctl_runner)
    local_observed_at = iso(float(obs_clock())) if units_map is not None else None

    prev_items = prev_state.get('items') if isinstance(prev_state, dict) and isinstance(prev_state.get('items'), dict) else {}
    probe_fn = _probe_local_preview_http if http_prober is None else http_prober
    probe_start = float(monotonic())
    items_out: dict[str, dict] = {}

    for idx, rec in enumerate(records_list):
        ident = rec['id']
        identity = _preview_identity(rec)
        capped = idx >= PREVIEW_MAX_PROBES

        if capped:
            local_entry = {'state': 'unknown', 'reason': 'capped', 'observed_at': None}
            probe_entry = {'status': 'unknown', 'code': None, 'reason': 'capped', 'observed_at': None}
        elif units_map is None:
            local_entry = {'state': 'unknown', 'reason': unit_err or 'systemctl_failed', 'observed_at': None}
            probe_entry = {'status': 'unknown', 'code': None, 'reason': 'local_unknown', 'observed_at': None}
        else:
            u_name = f'om-preview-{ident}.service'
            l_state, l_reason = _map_unit_state(units_map.get(u_name))
            local_entry = {'state': l_state, 'reason': l_reason, 'observed_at': local_observed_at}
            if rec['expired']:
                probe_entry = {'status': 'skipped', 'code': None, 'reason': 'expired', 'observed_at': None}
            elif l_state == 'starting':
                probe_entry = {'status': 'skipped', 'code': None, 'reason': 'starting', 'observed_at': None}
            elif l_state in ('failed', 'inactive', 'stopping'):
                probe_entry = {'status': 'skipped', 'code': None, 'reason': 'local_' + l_state, 'observed_at': None}
            elif l_state != 'active':
                probe_entry = {'status': 'unknown', 'code': None, 'reason': 'local_unknown', 'observed_at': None}
            else:
                remaining = PREVIEW_PROBE_TOTAL_BUDGET_S - (float(monotonic()) - probe_start)
                if remaining <= 0.05:
                    probe_entry = {'status': 'unknown', 'code': None, 'reason': 'budget_exceeded', 'observed_at': None}
                else:
                    p_status, p_code, p_reason = probe_fn(
                        hostname=rec['hostname'],
                        port=rec['port'],
                        health_path=rec['health_path'],
                        timeout=min(PREVIEW_PROBE_TIMEOUT_S, remaining),
                    )
                    p_obs = iso(float(obs_clock()))
                    probe_entry = {'status': p_status, 'code': p_code, 'reason': p_reason, 'observed_at': p_obs}

        edge_entry = _match_edge_route(rec, edge_context, now_epoch=now_epoch)

        # Overall health verdict: never registry-only healthy.
        if rec['expired']:
            h_state, h_reason = 'expired', 'expired'
        elif local_entry['state'] == 'starting':
            h_state, h_reason = 'starting', None
        elif local_entry['state'] in ('failed', 'inactive', 'stopping'):
            h_state, h_reason = 'failing', 'local_' + local_entry['state']
        elif probe_entry['status'] == 'failed':
            h_state, h_reason = 'failing', probe_entry['reason'] or 'probe_failed'
        elif edge_entry['state'] in ('failing', 'absent'):
            h_state, h_reason = 'failing', edge_entry['reason'] or ('edge_' + edge_entry['state'])
        elif (local_entry['state'] == 'active'
              and probe_entry['status'] == 'ok'
              and edge_entry['state'] == 'active'):
            h_state, h_reason = 'healthy', None
        elif edge_entry['state'] == 'stale':
            h_state, h_reason = 'stale', 'edge_stale'
        else:
            h_state = 'unknown'
            h_reason = local_entry['reason'] or probe_entry['reason'] or edge_entry['reason'] or 'incomplete'

        # Preserve failing_since only when the previous entry matches this exact preview identity.
        failing_since = None
        if h_state == 'failing':
            prev_rec = prev_items.get(ident)
            if (isinstance(prev_rec, dict)
                    and prev_rec.get('identity') == identity
                    and isinstance(prev_rec.get('failing_since'), str)):
                failing_since = prev_rec['failing_since']
            else:
                failing_since = iso(now_epoch)

        obs_candidates = [
            ts for ts in (local_entry['observed_at'], probe_entry['observed_at'], edge_entry['observed_at'])
            if isinstance(ts, str)
        ]
        health_observed_at = min(obs_candidates) if obs_candidates else None

        items_out[ident] = {
            'identity': identity,
            'health': {
                'state': h_state,
                'reason': h_reason,
                'failing_since': failing_since,
                'observed_at': health_observed_at,
            },
            'local': local_entry,
            'probe': probe_entry,
            'edge': edge_entry,
        }

    return {
        'available': True,
        'status': 'ok',
        'reason': None,
        'observed_at': iso(now_epoch),
        'cadence_s': local_cadence_s,
        'edge_cadence_s': edge_cadence_s,
        'edge_observed_at': edge_obs_at,
        'items': items_out,
    }


# ---------- judging: suppression and coalescing ----------

def held_locks(paths, proc=pathlib.Path('/proc/locks')) -> set:
    """The lock files among `paths` that a process holds right now, from /proc/locks (by device and
    inode). Nothing is opened or locked, so the monitor never delays the holder."""
    try:
        text = proc.read_text()
    except OSError:
        return set()
    held = set()
    for line in text.splitlines():
        parts = line.split()
        if '->' in parts:
            continue                     # a waiter, not a holder
        for part in parts[1:]:
            if part.count(':') == 2:
                try:
                    major, minor, inode = part.split(':')
                    held.add((int(major, 16), int(minor, 16), int(inode)))
                except ValueError:
                    pass
                break
    out = set()
    for path in paths:
        try:
            s = os.lstat(path)
        except OSError:
            continue
        if (os.major(s.st_dev), os.minor(s.st_dev), s.st_ino) in held:
            out.add(str(path))
    return out


def _maintenance_never_suppress(key: str) -> bool:
    """Disk, security, backup, money, failed steps and Watch delivery alerts must never be hidden by lock/op maintenance."""
    return (key == 'monitor/watch'
            or key.startswith(_MAINTENANCE_NEVER_SUPPRESS)
            or (key.startswith('dev/failed-unit:') and 'backup' in key.lower()))


def _restart_never_suppress(key: str) -> bool:
    """R5 (#1302): disk, security, backup, money, ce-edge, failed steps and Watch delivery alerts always go out at once."""
    return _maintenance_never_suppress(key) or key.startswith(_RESTART_NEVER_SUPPRESS)


def _scope_matches(key: str, prefixes: tuple[str, ...], *, exact_leaf: bool = False) -> bool:
    for p in prefixes:
        if exact_leaf and not p.endswith(('/', ':')):
            if key == p:
                return True
        elif p.startswith('dev/failed-unit:') and len(p) > len('dev/failed-unit:'):
            if key == p:
                return True
        elif key.startswith(p):
            return True
    return False


def restart_window_suppression(ctx) -> tuple[tuple[str, ...], str] | None:
    """Return (allowed_keys_or_prefixes, ref) while an update/restart/reboot alert-wait window is active (#1302 R5).

    Only units the run restarts, Orca not reachable, and seats down wait; the stored end time is clamped to at most
    20 minutes from restarting_at (or started_at) so the wait releases even if the run died, and a failed/dead or
    completed-with-new-result run releases at once.
    """
    rp = ctx.get('restart_progress')
    if not isinstance(rp, dict):
        return None
    action = str(rp.get('action') or '')
    base_units = _RESTART_UNITS_BY_ACTION.get(action)
    if base_units is None:
        return None
    started_at = rp.get('started_at')
    restarting_at = rp.get('restarting_at')
    anchor = (restarting_at if isinstance(restarting_at, (int, float)) and not isinstance(restarting_at, bool)
              and math.isfinite(restarting_at) else started_at)
    now = ctx.get('now')
    if (not isinstance(anchor, (int, float)) or isinstance(anchor, bool) or not math.isfinite(anchor)
            or not isinstance(now, (int, float)) or isinstance(now, bool) or not math.isfinite(now)):
        return None
    max_end = float(anchor) + RESTART_WINDOW_MAX_S
    stored_until = rp.get('suppress_until')
    if isinstance(stored_until, (int, float)) and not isinstance(stored_until, bool) and math.isfinite(stored_until):
        end_at = min(float(stored_until), max_end)
    else:
        end_at = max_end
    if float(now) >= end_at or float(now) < float(anchor) - 60.0:
        return None
    if ctx.get('restart_run_dead') is True:
        return None
    op = None
    op_id = rp.get('op')
    if isinstance(op_id, str) and op_id:
        op = ctx.get('restart_op')
        if not isinstance(op, dict):
            return None
        op_state = op.get('state')
        if op_state not in _RESTART_ACTIVE_OP_STATES:
            return None
        if (op_state in ('starting', 'running', 'cancel-requested')
                and ((op.get('capability') == 'dev.orca.maintain'
                      and (op.get('progress') or {}).get('phase') not in ('restarting', 'verifying', 'accepted', 'done'))
                     or (op.get('capability') == 'dev.system.maintain' and restarting_at is None))):
            return None
    orca_start = ctx.get('orca_start')
    if isinstance(orca_start, dict) and orca_start.get('sent') is not None:
        sent_at = orca_start.get('at')
        if isinstance(sent_at, (int, float)) and not isinstance(sent_at, bool) and float(sent_at) >= float(anchor):
            pre_boot = rp.get('pre_boot_id')
            if not pre_boot and isinstance(op, dict) and op.get('capability') in ('dev.reboot', 'dev.system.maintain'):
                pre_boot = ((op.get('plan') or {}).get('facts') or {}).get('boot_id')
            pre_inv = rp.get('pre_orca_invocation')
            if not pre_inv and isinstance(op, dict) and op.get('capability') == 'dev.orca.maintain':
                pre_inv = (op.get('progress') or {}).get('before')
            if action in ('reboot', 'system') and isinstance(pre_boot, str) and pre_boot:
                newer = isinstance(orca_start.get('boot_id'), str) and bool(orca_start['boot_id']) and orca_start['boot_id'] != pre_boot
            elif action in ('restart', 'update') and isinstance(pre_inv, str) and pre_inv:
                newer = isinstance(orca_start.get('start'), str) and bool(orca_start['start']) and orca_start['start'] != pre_inv
            else:
                newer = True
            if newer:
                return None
    prefixes = list(base_units)
    extra_units = rp.get('units')
    if isinstance(extra_units, (list, tuple)):
        for unit in extra_units[:32]:
            if isinstance(unit, str) and FAILED_UNIT.fullmatch(unit):
                prefixes.append('dev/failed-unit:' + unit)
                prefixes.append('dev/service:' + unit)
                if unit.endswith('.service'):
                    prefixes.append('dev/service:' + unit[:-8])
    allowed = tuple(dict.fromkeys(p for p in prefixes if not _restart_never_suppress(p)))
    if not allowed:
        return None
    return allowed, f'{action} until {iso(end_at)}'


def suppressors(ctx) -> list:
    """(key prefixes, reason, reference, level) from real state only."""
    out = []
    for path, scope in (ctx.get('lock_scopes') or {}).items():
        if path in (ctx.get('held') or ()):
            out.append((scope, 'lock', path, 'MAINTENANCE'))
    for op in ctx.get('ops') or ():
        if op.get('capability') == 'dev.reboot':
            # R5 (#1302): dev.reboot uses the bounded restart-window allowlist rather than broad RELEASE_SCOPE.
            if not isinstance(ctx.get('restart_progress'), dict):
                out.append((_RESTART_UNITS_BY_ACTION['reboot'], 'operation',
                            op['id'] + ' ' + str(op.get('capability')), 'MAINTENANCE'))
            continue
        if op.get('capability') == 'dev.orca.maintain' and (op.get('progress') or {}).get('phase') not in ('restarting',
                                                                                                         'verifying'):
            continue                     # holding or waiting for busy work: Orca and Pod still run and are watched
        for lock in ((op.get('plan') or {}).get('locks') or ()):
            if lock in OP_SCOPES:
                out.append((OP_SCOPES[lock], 'operation', op['id'] + ' ' + str(op.get('capability')), 'MAINTENANCE'))
    rw = restart_window_suppression(ctx)
    if rw is not None:
        out.append((rw[0], 'restart-window', rw[1], 'MAINTENANCE'))
    if ctx.get('investigation'):
        out.append((HERMES_SCOPE, 'operation', 'investigation ' + ctx['investigation'], 'MAINTENANCE'))
    life = ctx.get('lifecycle') or {}
    if life.get('mode') == 'interactive' and life.get('level') == 'PASS':
        out.append((HERMES_SCOPE, 'handback', str(life.get('chat') or 'owner chat'), 'PAUSED'))
    return out


_GIT_REF_RE = re.compile(r'[0-9a-f]{7,40}')


def _git_is_ancestor(ancestor: str, descendant: str) -> tuple[bool, bool]:
    """Return (is_ancestor, verified). Non-0/1 exit or OSError is unverified (False, False)."""
    if not (_GIT_REF_RE.fullmatch(ancestor) and _GIT_REF_RE.fullmatch(descendant)):
        return False, False
    repo = c.HOME / 'dev' / 'os'
    try:
        rc, _ = c.capture(c.as_owner(['git', '-C', str(repo), 'merge-base', '--is-ancestor', ancestor, descendant]))
    except Exception:
        return False, False
    if rc == 0:
        return True, True
    if rc == 1:
        return False, True
    return False, False


def _active_release_job(release_info, release_queue, install_jobs=None, *,
                        live_gate=None, sources_verified: bool = True, is_ancestor=None) -> tuple[dict | None, bool]:
    """Return (job, verified). `verified` is False when gate, install or ancestry reads were incomplete."""
    if not isinstance(release_info, dict):
        return None, False
    checkout_ref = release_info.get('checkout_commit') or release_info.get('checkout_sha')
    if not isinstance(checkout_ref, str) or not _GIT_REF_RE.fullmatch(checkout_ref):
        return None, False
    verified = bool(sources_verified)
    candidates = []
    rq = release_queue if isinstance(release_queue, dict) else {}
    for gate in (live_gate, rq.get('gate')):
        if isinstance(gate, dict) and gate.get('state') == 'running':
            commit = gate.get('commit')
            if isinstance(commit, str) and _GIT_REF_RE.fullmatch(commit):
                candidates.append({'kind': 'gate', 'phase': 'gating', 'commit': commit,
                                   'version': gate.get('version') if isinstance(gate.get('version'), str) else None})
    for source in (rq.get('jobs'), install_jobs):
        if not isinstance(source, list):
            continue
        for job in source:
            if not isinstance(job, dict):
                continue
            if job.get('unit_state') == 'unavailable':
                verified = False
                continue
            kind = job.get('kind')
            state = job.get('state')
            commit = job.get('commit')
            if kind in ('focus', 'gate', 'install') and state in ('starting', 'running') and isinstance(commit, str) and _GIT_REF_RE.fullmatch(commit):
                candidates.append({'kind': kind, 'phase': 'installing' if kind == 'install' else 'gating',
                                   'commit': commit,
                                   'version': job.get('version') if isinstance(job.get('version'), str) else None})
    if not candidates:
        return None, verified
    # Prefer an active install job over a gate/focus job when both are present.
    candidates.sort(key=lambda item: (0 if item['kind'] == 'install' else 1))
    check_ancestor = is_ancestor or _git_is_ancestor
    for job in candidates:
        commit = job['commit']
        if 'release_lookup' in release_info:
            # A different commit, even a descendant, is not the advertised release.
            if len(commit) == 40 and commit == checkout_ref:
                return job, True
            continue
        if commit == checkout_ref or commit.startswith(checkout_ref) or checkout_ref.startswith(commit):
            return job, True
        try:
            res = check_ancestor(checkout_ref, commit)
        except Exception:
            verified = False
            continue
        if isinstance(res, tuple):
            matched, ok = bool(res[0]), bool(res[1])
            if not ok:
                verified = False
                continue
            if matched:
                return job, True
        elif res:
            return job, True
    return None, verified


def _release_waiting_hint_text(release_job=None) -> str:
    if isinstance(release_job, dict) and release_job.get('phase'):
        if release_job.get('version'):
            return f"The os lead installs it with the next release ({release_job['version']}, {release_job['phase']})."
        return f"The os lead installs it with the next release ({release_job['phase']})."
    return OWNER_HINTS['dev/release'][0]


def _is_lead_only_record(key: str, rec) -> bool:
    if not isinstance(rec, dict):
        return False
    if rec.get('lead_only'):
        return True
    return (key == 'dev/release' and rec.get('level') == 'WARN'
            and str(rec.get('detail') or '').startswith('CHECKOUT_NEWER'))


def _retire_unsent_checkout_newer_rows(watch: dict) -> None:
    """Remove unattempted zero-read checkout-newer rows while retaining attempted or budgeted rows."""
    rows = watch.get('rows')
    if not isinstance(rows, dict):
        return
    for key in [k for k in rows if k.startswith('checkout-newer:')]:
        row = rows.get(key)
        send = row.get('send') if isinstance(row, dict) else None
        reads = row.get('reads', 0) if isinstance(row, dict) and isinstance(row.get('reads'), int) else 0
        if isinstance(send, dict) and send.get('retry_request'):
            row['retained_for_receipt'] = True
        elif reads > 0:
            row['retained_for_receipt'] = True
        else:
            rows.pop(key, None)


def _is_legacy_release_waiting_notice(entry) -> bool:
    if not isinstance(entry, dict) or entry.get('state') != 'pending' or entry.get('message_id'):
        return False
    text = str(entry.get('text_html') or '')
    return ('sudo omctl host update plan' in text
            and ('CHECKOUT_NEWER' in text or 'A reviewed release is waiting to be installed' in text))


def judge(findings, ctx) -> list:
    """Each finding with its effective level: suppressed (only by the CLI hand-back, a held lock or a running operation) or coalesced into a dominant fault."""
    holds = suppressors(ctx)
    release_job = ctx.get('release_job') if isinstance(ctx.get('release_job'), dict) else None
    out = []
    for f in findings:
        f = dict(f, effective=f['level'], suppressed=None, coalesced_into=None)
        if f['key'] == 'hermes/gateway' and (ctx.get('lifecycle') or {}).get('mode') == 'interactive' \
                and f['level'] == 'PASS':
            f.update(effective='PAUSED', suppressed={'reason': 'handback', 'ref': str(ctx['lifecycle'].get('chat'))})
        elif (f['key'] == 'dev/release' and f['level'] == 'WARN'
              and str(f.get('detail') or '').startswith('CHECKOUT_NEWER') and release_job):
            ref = f"{release_job.get('kind', 'job')} {str(release_job.get('commit') or '')[:12]}".strip()
            f.update(effective='MAINTENANCE', suppressed={'reason': 'release-job', 'ref': ref})
        elif f['level'] in BAD:
            for prefixes, reason, ref, level in holds:
                if reason == 'restart-window':
                    if _restart_never_suppress(f['key']):
                        continue
                    matched = _scope_matches(f['key'], prefixes, exact_leaf=True)
                elif reason in ('lock', 'operation'):
                    if _maintenance_never_suppress(f['key']):
                        continue
                    matched = _scope_matches(f['key'], prefixes, exact_leaf=False)
                else:
                    matched = f['key'].startswith(prefixes)
                if matched:
                    f.update(effective=level, suppressed={'reason': reason, 'ref': ref})
                    break
        out.append(f)
    by_key = {f['key']: f for f in out}
    for dominant, dependents in DOMINANCE:
        d = by_key.get(dominant)
        if not d or d['effective'] not in BAD or d['coalesced_into']:
            continue
        for f in out:
            if f is not d and f['effective'] in BAD and not f['coalesced_into'] and f['key'].startswith(dependents):
                f['coalesced_into'] = dominant
    return out


# ---------- the incident state machine ----------

def _changes(recent) -> int:
    return sum(1 for a, b in zip(recent, recent[1:]) if a != b)


def step(rec, verdict, level, now, *, pressure=None) -> list:
    """Advance one record by one verdict ('b' bad, 'g' good); the events it causes."""
    rec['recent'] = (rec.get('recent', '') + verdict)[-FLAP_WINDOW:]
    changes = _changes(rec['recent'])
    key_pair = (rec.get('resource'), rec.get('condition'))
    is_pressure = f"{rec.get('resource')}/{rec.get('condition')}" == PRESSURE_MEMORY_KEY
    two_sweep = is_pressure or key_pair in TWO_SWEEP_CONDITIONS
    if verdict == 'b':
        if is_pressure and isinstance(pressure, dict):
            rec['some_bad'] = rec.get('some_bad', 0) + 1 if pressure.get('some') else 0
            rec['full_bad'] = rec.get('full_bad', 0) + 1 if pressure.get('full') else 0
            rec['bad'] = max(rec['some_bad'], rec['full_bad'])
        else:
            rec['bad'] = rec.get('bad', 0) + 1
            if is_pressure:
                rec['some_bad'] = rec['bad']
                rec['full_bad'] = rec['bad']
        rec['good'] = 0
        if rec['bad'] == 1:
            rec['since'] = iso(now)
        rec['level'] = level
    else:
        rec['bad'], rec['good'] = 0, rec.get('good', 0) + 1
        if is_pressure:
            rec['some_bad'] = 0
            rec['full_bad'] = 0
    phase = rec.get('phase', 'ok')

    def open_():
        if not rec.get('incident'):
            rec.update(incident='inc-' + secrets.token_hex(4), opened_at=iso(now))
    if is_pressure and phase == 'flapping':
        phase = 'open'
        rec['phase'] = 'open'
    if phase == 'flapping':
        if changes > FLAP_SETTLED:
            return []
        if verdict == 'g':
            rec['phase'] = 'ok'
            return ['settled']
        rec.update(phase='open', notified=level)
        return ['settled-bad']
    if not is_pressure and changes >= FLAP_CHANGES and (not two_sweep or phase == 'open' or rec.get('bad', 0) >= 2):
        open_()
        rec['phase'] = 'flapping'
        return ['flapping']
    if verdict == 'b':
        if phase in ('ok', 'pending'):
            if rec['bad'] >= (2 if two_sweep else 1 if level == 'FAIL' else WARN_SWEEPS):
                open_()
                rec.update(phase='open', notified=level)
                return ['detected']
            if rec['bad'] > 0:
                rec['phase'] = 'pending'
        elif phase == 'open' and rp.RANK[level] > rp.RANK.get(rec.get('notified'), 0):
            rec['notified'] = level
            return ['worsened']
        return []
    if phase == 'pending':
        rec['phase'] = 'ok'
    elif phase == 'open' and rec['good'] >= RECOVER_SWEEPS:
        rec['phase'] = 'ok'
        return ['recovered']
    return []


def _pressure_unavailable(rec: dict) -> None:
    """Unavailable pressure samples never bridge a pending two-sweep streak or clear an active alert."""
    rec['some_bad'] = 0
    rec['full_bad'] = 0
    rec['good'] = 0
    rec['unobserved'] = rec.get('unobserved', 0) + 1
    if rec.get('phase') == 'pending':
        rec['bad'] = 0
        rec['phase'] = 'ok'


def _reset_pressure_on_boot_change(state: dict, current_boot: str) -> None:
    """Reset memory warning state on boot_id change without inventing a recovery."""
    keys = state.get('keys') or {}
    rec = keys.get(PRESSURE_MEMORY_KEY)
    if not isinstance(rec, dict):
        return
    rec_boot = rec.get('boot_id') or (state.get('last_sweep') or {}).get('boot_id')
    if not current_boot or rec_boot != current_boot:
        keys.pop(PRESSURE_MEMORY_KEY, None)


def advance(state, judged, covers, now, *, boot_id=None) -> list:
    """Every record advanced by this sweep's verdicts; the events, in key order."""
    keys = state.setdefault('keys', {})
    events = []

    def emit(rec, key, names):
        for name in names:
            ev = {'event': name, 'key': key, 'resource': rec['resource'], 'condition': rec['condition'],
                  'level': 'PASS' if name in ('recovered', 'settled') else rec.get('level', 'WARN'),
                  'detail': rec.get('detail', ''), 'incident': rec.get('incident'), 'at': iso(now),
                  'opened_at': rec.get('opened_at')}
            if rec.get('lead_only'):
                ev['lead_only'] = True
            events.append(ev)
    seen = set()
    for f in judged:
        key = f['key']
        seen.add(key)
        if f.get('cached'):
            # One remembered collector answer counts as one round, however often it is replayed.
            continue
        rec = keys.setdefault(key, {'resource': f['resource'], 'condition': f['condition'], 'phase': 'ok'})
        is_pressure = key == PRESSURE_MEMORY_KEY
        if is_pressure and boot_id:
            rec['boot_id'] = boot_id
        unavailable_pressure = is_pressure and f['effective'] == 'UNKNOWN'
        rec.update(seen_at=iso(now), source=f['source'], investigable=f['investigable'], held=f['suppressed'],
                   coalesced_into=f['coalesced_into'])
        if unavailable_pressure:
            _pressure_unavailable(rec)
            continue
        rec['unobserved'] = 0
        if f['effective'] in GOOD:
            rec.pop('rerun_hold_since', None)
            emit(rec, key, step(rec, 'g', f['effective'], now))
        elif f['effective'] in BAD and not f['coalesced_into']:
            rec['detail'] = f['detail']
            if key == 'dev/release':
                rec['lead_only'] = (f['effective'] == 'WARN'
                                    and str(f.get('detail') or '').startswith('CHECKOUT_NEWER'))
            if _is_boundary_rerun_pending(key, f['effective'], f['detail']):
                if rec.get('phase', 'ok') in ('ok', 'pending'):
                    hold_since = rec.get('rerun_hold_since')
                    if not isinstance(hold_since, (int, float)):
                        hold_since = float(now)
                        rec['rerun_hold_since'] = hold_since
                    if now - hold_since < BOUNDARY_RERUN_HOLD_S:
                        rec['bad'] = max(rec.get('bad', 0), 1)
                        rec['good'] = 0
                        rec['level'] = f['effective']
                        rec['phase'] = 'pending'
                        if not rec.get('since'):
                            rec['since'] = iso(now)
                        continue
            else:
                rec.pop('rerun_hold_since', None)
            evs = step(rec, 'b', f['effective'], now, pressure=f.get('pressure'))
            if is_pressure and rec.get('phase') == 'open':
                rec['cause_detail'] = f['detail']
                rec['cause_sweeps'] = max(2, int(rec.get('bad') or 0), int(rec.get('cause_sweeps') or 0))
                rec['cause_at'] = iso(now)
            emit(rec, key, evs)
        # Suppressed, coalesced or deferred: frozen. Nothing opens and nothing recovers on it.
    for key, rec in keys.items():
        if key in seen:
            continue
        if any(key.startswith(p) for p in covers):
            # The collector that owns this list answered without it: it is gone, which is good.
            rec.update(held=None, coalesced_into=None)
            emit(rec, key, step(rec, 'g', 'PASS', now))
        elif key == PRESSURE_MEMORY_KEY:
            if boot_id:
                rec['boot_id'] = boot_id
            _pressure_unavailable(rec)
        else:
            rec['unobserved'] = rec.get('unobserved', 0) + 1
    for key, rec in list(keys.items()):
        if rec.get('phase') == 'ok':
            for field in ('incident', 'opened_at', 'notified', 'repair', 'investigation', 'investigation_wait',
                          'observation', 'observation_wait', 'some_bad', 'full_bad',
                          'cause_detail', 'cause_sweeps', 'cause_at', 'lead_only', 'rerun_hold_since'):
                rec.pop(field, None)
            # A frozen fault (held or coalesced) stays visible; a deferred target never needs a record.
            frozen = rec.get('coalesced_into') or (rec.get('held') or {}).get('reason') not in (None, 'deferred')
            if 'b' not in rec.get('recent', '') and not frozen:
                del keys[key]
    return events


# ---------- notices ----------

def event_item(ev, dependents=0) -> dict:
    name = RESOURCES.get(ev['resource'], ev['resource'])
    what = label(ev['condition'])
    text = {'detected': what + (': ' + ev['detail'] if ev['detail'] else ''),
            'worsened': what + ' is worse: ' + ev['detail'],
            'recovered': what + ' recovered',
            'flapping': what + ' is flapping; reported once until it settles',
            'settled': what + ' is stable again',
            'settled-bad': what + ' stopped flapping and is still failing: ' + ev['detail'],
            'escalated': what + ': routine repair failed ' + str(REPAIR_ATTEMPTS) + ' times; OS stopped retrying',
            }.get(ev['event'], what)
    if dependents and 'told' not in ev:
        text += ' (and ' + str(dependents) + ' dependent check' + ('s' if dependents > 1 else '') + ')'
    level = 'WARN' if ev['event'] == 'flapping' else 'FAIL' if ev['event'] == 'escalated' else ev['level']
    return rp.item(name, level, text, key=ev['key'])


def compose(events, judged, state, now, *, doing=(), sweep_id=None) -> dict | None:
    """One notice for everything that changed in this sweep, worst first; None when nothing did."""
    if not events:
        return None
    dependents = {}
    for f in judged:
        if f['coalesced_into']:
            dependents[f['coalesced_into']] = dependents.get(f['coalesced_into'], 0) + 1
    events = sorted(events, key=lambda e: (-rp.RANK[event_item(e)['level']], e['key']))
    items = [event_item(e, dependents.get(e['key'], 0)) for e in events]
    bad = [e for e in events if e['event'] in ('detected', 'worsened', 'flapping', 'settled-bad', 'escalated')]
    good = [e for e in events if e['event'] in ('recovered', 'settled')]
    still = sorted(k for k, r in state.get('keys', {}).items() if r.get('phase') in ('open', 'flapping')
                   and not _is_lead_only_record(k, r)
                   and k not in {e['key'] for e in events})
    parts = []
    if bad:
        parts.append(str(len(bad)) + (' problem' if len(bad) == 1 else ' problems') + ' found')
    if good:
        parts.append(str(len(good)) + ' recovered')
    if still:
        parts.append(str(len(still)) + ' still open')
    escalated = [e for e in events if e['event'] == 'escalated']
    hints = [OWNER_HINTS[e['key']] for e in bad if e['key'] in OWNER_HINTS
             and (OWNER_HINTS[e['key']][1] or e['key'].startswith('dev/browser-memory:'))]
    if escalated:
        act = rp.action('Routine repair stopped after ' + str(REPAIR_ATTEMPTS) + ' failed attempts on '
                        + label(escalated[0]['condition']) + '; look at it yourself.', 'sudo omctl host check')
    elif hints:
        act = rp.action(hints[0][0] if hints[0][1] else '. '.join(text for text, command in hints if not command), hints[0][1])
    elif any(e.get('told') is False for e in bad):
        act = rp.action('Forward this message to the Director')
    else:
        act = rp.action('Nothing yet; OS reports again when this changes.', needed=False)
    doing = list(doing)
    if any(e['key'] == 'dev/release' and str(e.get('detail') or '').startswith('CHECKOUT_NEWER') for e in bad):
        doing.append(OWNER_HINTS['dev/release'][0])
    if any(e['key'] == 'dev/release-transaction' for e in bad):
        doing.append('An agent owns the release transaction incident.')
    if not doing and (bad or still):
        doing.append('Watching; OS checks again in about 5 minutes.')
    level = rp.worst(i['level'] for i in items)
    refs = {'sweep': sweep_id}
    incidents = {e['incident'] for e in events if e.get('incident')}
    if len(incidents) == 1:
        refs['incident'] = next(iter(incidents))
    blind_spots = [label(r['condition']) + ' (' + RESOURCES.get(r['resource'], r['resource']) + ')'
                   for r in state.get('keys', {}).values()
                   if r.get('phase') in ('open', 'flapping') and r.get('level') == 'UNKNOWN']
    return rp.build('incident' if bad else 'recovery', rp.NETWORK_TITLE, summary=', '.join(parts).capitalize() + '.',
                    level=level, items=items, doing=' '.join(doing), action=act, refs=refs, checked_at=iso(now),
                    limitations=(['Cannot confirm healthy yet: ' + ', '.join(blind_spots[:5])] if blind_spots else []))


_RAW_STATUS_LIST = re.compile(
    r'(?::\s*)?\b(?:PASS|INFO|WARN|DRIFT|FAIL|NOT_TESTED|UNKNOWN)'
    r'(?:\s*,\s*(?:PASS|INFO|WARN|DRIFT|FAIL|NOT_TESTED|UNKNOWN))+\b'
)
_INTERNAL_TERM_SUBS = (
    (re.compile(r'\bboundary\b', re.IGNORECASE), 'Hermes safety check'),
    (re.compile(r'\bbroker\b', re.IGNORECASE), 'Hermes service'),
    (re.compile(r'\bprobe\b', re.IGNORECASE), 'check'),
    (re.compile(r'\bsweep\b', re.IGNORECASE), 'check'),
    (re.compile(r'\bNOT_TESTED\b'), 'not yet checked'),
)


def _plain_words(text: str) -> str:
    """Replace monitor-internal terms and raw status lists with plain words for owner-facing network alerts (#951, #1377)."""
    out = _RAW_STATUS_LIST.sub('', str(text or ''))
    for pattern, repl in _INTERNAL_TERM_SUBS:
        out = pattern.sub(repl, out)
    return out


def _one_line(text: str) -> str:
    return ' '.join(str(text or '').split())


def _alert_escape(text: str) -> str:
    return html.escape(str(text), quote=False)


def _plain_check_name(resource: str, condition: str) -> str:
    what = label(condition)
    res = RESOURCES.get(resource, resource)
    if resource != 'dev' and res.lower() not in what.lower():
        what = res + ' · ' + what
    return _plain_words(what)


def _is_boundary_rerun_pending(key: str, level: str, detail: str) -> bool:
    d = (detail or '').lower()
    return (key == 'hermes/boundary'
            and level == 'UNKNOWN'
            and 'changed after the last probe' in d)


def _is_boundary_rerun(ev: dict) -> bool:
    detail = (ev.get('detail') or '').lower()
    return (ev.get('condition') == 'boundary'
            and ev.get('event') in ('detected', 'worsened', 'settled-bad')
            and ('after the last probe' in detail or 'broker, policy, unit' in detail or ev.get('level') == 'UNKNOWN'))


def _alert_headline(ev: dict) -> str:
    if _is_boundary_rerun(ev):
        return 'Hermes safety check needs a re-run'
    what = label(ev['condition'])
    ev_name = ev['event']
    if ev_name == 'recovered':
        title = what + ' recovered'
    elif ev_name == 'settled':
        title = what + ' is stable again'
    elif ev_name == 'flapping':
        title = what + ' is flapping'
    else:
        title = what
    res = RESOURCES.get(ev['resource'], ev['resource'])
    if ev['resource'] != 'dev' and res.lower() not in title.lower():
        title = res + ' · ' + title
    return _one_line(_plain_words(title))


def _event_sentence(ev: dict, dependents: int) -> str:
    if _is_boundary_rerun(ev):
        return 'Hermes settings changed since the last safety check, so OS cannot confirm it is healthy yet.'
    ev_name = ev['event']
    what = label(ev['condition'])
    if ev_name == 'recovered':
        return _one_line(_plain_words(what + ' recovered and is healthy again.'))
    if ev_name == 'settled':
        return _one_line(_plain_words(what + ' is stable again.'))
    text = _one_line(_plain_words(event_item(ev, dependents)['text'])).rstrip(': ')
    if not text.endswith('.'):
        text += '.'
    if ev.get('level') == 'UNKNOWN' and 'cannot confirm' not in text.lower():
        text += ' OS cannot confirm it is healthy yet.'
    return text


def _alert_meaning_html(events: list, dependents: dict, act: dict, *, limit: int = 1200) -> str:
    if act['needed']:
        step = _one_line(_plain_words(act['text'])).rstrip('.')
        action_html = (_alert_escape(step) + ': <code>' + _alert_escape(act['command']) + '</code>'
                       if act.get('command') else _alert_escape(step + '.'))
        if len(events) == 1 and events[0]['event'] == 'escalated':
            summary = _event_sentence(events[0], dependents.get(events[0]['key'], 0))
            short_step = ('Look at it yourself: <code>' + _alert_escape(act['command']) + '</code>'
                          if act.get('command') else 'Look at it yourself.')
            return _alert_escape(summary) + ' ' + short_step
        summary = '; '.join(_event_sentence(ev, dependents.get(ev['key'], 0)).rstrip('.') for ev in events) + '.'
        summary = rp.clip(summary, max(120, limit - len(action_html) - 1))
        return _alert_escape(summary) + ' ' + action_html
    summary = ' '.join(_event_sentence(ev, dependents.get(ev['key'], 0)) for ev in events)
    suffix = ' Nothing for you to do.'
    summary = rp.clip(summary, max(120, limit - len(suffix)))
    return _alert_escape(summary) + suffix


def render_network_alert_html(events, judged, state, now, *, doing=(), sweep_id=None, report=None) -> str:
    """Render a monitor incident or recovery alert in the HERMES.md#network-alert form (<=8 lines, #951)."""
    report = report if report is not None else compose(events, judged, state, now, doing=doing, sweep_id=sweep_id)
    if not report:
        return ''
    dependents = {}
    for f in judged:
        if f['coalesced_into']:
            dependents[f['coalesced_into']] = dependents.get(f['coalesced_into'], 0) + 1
    ordered = sorted(events, key=lambda e: (-rp.RANK[event_item(e)['level']], e['key']))
    primary = ordered[0]
    level = report['level']
    mark = rp.MARKS.get(level, '⚠️')
    headline = _alert_escape(rp.clip(_alert_headline(primary), 200))
    line1 = f'{mark} <b>{headline}</b>'

    event_keys = {e['key'] for e in ordered}
    still_keys = sorted(k for k, r in state.get('keys', {}).items()
                        if r.get('phase') in ('open', 'flapping')
                        and not _is_lead_only_record(k, r)
                        and k not in event_keys)
    still_names = []
    for key in still_keys:
        rec = state['keys'][key]
        name = _one_line(_plain_check_name(rec['resource'], rec['condition']))
        if name not in still_names:
            still_names.append(name)

    doing_text = _one_line(_plain_words(report.get('doing') or ''))
    refs = report.get('refs') or {}
    footer_parts = ['Checked ' + rp.when(report['checked_at'], short_china=True)]
    if refs.get('incident'):
        footer_parts.append(refs['incident'])
    if refs.get('sweep'):
        footer_parts.append(refs['sweep'])
    footer_line = '<i>' + _alert_escape(' · '.join(footer_parts)) + '</i>'

    act = report['action'] or rp.action('Nothing for you to do.', needed=False)
    for meaning_limit, open_limit in ((1200, 600), (600, 300), (300, 140), (160, 0)):
        meaning_line = _alert_meaning_html(ordered, dependents, act, limit=meaning_limit)
        middle_lines = []
        if doing_text:
            middle_lines.append(_alert_escape(rp.clip(doing_text, 400)))
        if still_names and open_limit:
            open_text = rp.clip(', '.join(still_names), open_limit)
            middle_lines.append('Also open: ' + _alert_escape(open_text) + '.')
        blocks = [line1, meaning_line]
        if middle_lines:
            blocks.append('\n'.join(middle_lines))
        blocks.append(footer_line)
        rendered = '\n\n'.join(blocks)
        if rp.utf16_len(rendered) <= rp.TELEGRAM_LIMIT:
            return rendered
    return '\n\n'.join([line1, _alert_escape('Nothing for you to do.'), footer_line])


def _warn_network_alert(text_html: str) -> list[str]:
    """Run --post-kind-style warnings on generated network alerts (#951); log to stderr, never refuse."""
    try:
        from om_telegram_results import STYLE_HINTS, network_alert_warnings, style_warnings
    except Exception:
        return []
    warnings = []
    for note in style_warnings(text_html):
        warnings.append(STYLE_HINTS[note] + ' (docs/agents/HERMES.md#telegram-text-standard)')
    warnings.extend(network_alert_warnings(text_html))
    for warning in warnings:
        print('Telegram style: ' + warning, file=sys.stderr)
    return warnings


def health_view(judged, now, *, since=None) -> dict:
    """One line per resource: the readiness view for the CLI and the pinned Telegram anchor. Words
    come from condition labels, never from changing details, so an unchanged state renders the same."""
    by_resource = {}
    for f in judged:
        by_resource.setdefault(f['resource'], []).append(f)
    items = []
    for resource, name in RESOURCES.items():
        everything = by_resource.get(resource)
        if not everything:
            continue
        # A dependent behind a dominant fault is not known on its own; the dominant speaks for it.
        found = [f for f in everything if not f['coalesced_into']]
        hidden = len(everything) - len(found)
        level = rp.worst(f['effective'] for f in found)
        if level in ('PASS', 'INFO'):
            text = 'Healthy'
        elif level == 'PAUSED':
            text = 'Paused · the owner\'s chat holds the Hermes home'
        elif level == 'MAINTENANCE':
            refs = sorted({f['suppressed']['ref'] if f['suppressed'] else label(f['condition'])
                           for f in found if f['effective'] == 'MAINTENANCE'})
            text = 'Maintenance · ' + ', '.join(refs)[:120]
        else:
            worst = sorted({label(f['condition']) for f in found if f['effective'] == level})
            text = rp.WORDS[level] + ' · ' + ', '.join(worst[:3]) + (' +' + str(len(worst) - 3) if len(worst) > 3 else '')
            if hidden:
                text += ' (' + str(hidden) + ' more behind it)'
        items.append(rp.item(name, level, text))
    problems = [i for i in items if i['level'] in BAD]
    summary = ('All monitored checks pass.' if not problems else
               str(len(problems)) + (' area needs' if len(problems) == 1 else ' areas need') + ' attention.')
    if since:
        summary += ' Unchanged since ' + rp.when(since, short_china=True) + '. OS checks every 5 minutes.'
    return rp.build('readiness', rp.NETWORK_TITLE, summary=summary, items=items, checked_at=iso(now))


def _systemctl(argv):
    return c.capture(['systemctl', *argv], timeout=30)


# ---------- the monitoring profile in the administrator store ----------

def enable(store, *, by) -> dict:
    """Turn monitoring on (the last phase of setup's bring-up). Idempotent: setting up again changes nothing."""
    def mutate(state):
        current = state.get('monitoring') or {}
        if current.get('state') == 'active' and current.get('profile') == PROFILE['profile']:
            return
        state['monitoring'] = dict(PROFILE, state='active', since=c.iso_now().isoformat(), by=str(by)[:40])
        state.setdefault('history', []).append({'at': c.iso_now().isoformat(), 'field': 'monitoring', 'to': 'active',
                                                'by': str(by)[:40]})
    return store.update_state(mutate)


def disable(store, *, by, reason='') -> dict:
    def mutate(state):
        if (state.get('monitoring') or {}).get('state') == 'inactive':
            return
        state['monitoring'] = {'state': 'inactive', 'since': c.iso_now().isoformat(), 'by': str(by)[:40],
                               'reason': str(reason)[:200]}
        state.setdefault('history', []).append({'at': c.iso_now().isoformat(), 'field': 'monitoring', 'to': 'inactive',
                                                'by': str(by)[:40]})
    return store.update_state(mutate)


def profile(admin_state) -> dict | None:
    m = admin_state.get('monitoring') or {}
    return dict(PROFILE, **{k: v for k, v in m.items() if k in PROFILE and k != 'interval_s'}) if m.get('state') == 'active' else None


def monitor_peer():
    """The monitor as admission sees it: the kernel's facts of this process (om_admin.internal_caller).
    Run anywhere but om-monitor.service as root, it is refused."""
    import pwd
    import om_admin
    import om_peer
    try:
        relay_uid = pwd.getpwnam('om-telegram').pw_uid
    except KeyError:
        relay_uid = -1
    return om_admin.internal_caller(om_peer.proc_facts(os.getpid()), os.getuid(), relay_uid)


# ---------- the sweep ----------


class Monitor:
    def __init__(self, *, root=ROOT, store=None, collectors=None, relay=None, admin=None, who=None,
                 systemctl=None, clock=time.time, held=None, status_refresh=None,
                 watch_upkeep=None, quota_upkeep=None, coordinator_fallback_sweep=None,
                 disk_check=None, pressure_check=None,
                 exited_tab_check=None, agy_hold_runner=None, pod_config_reader=None, overlay_end_runner=None,
                 space_scan_runner=None, memory_services_collector=None,
                 memory_tools_collector=None, preview_health_collector=None,
                 release_file=None, pod_objectives_dir=None,
                 release_job_reader=None, gate_reader=None, commit_is_ancestor=None,
                 watch_pane_checks=None):
        self.root = pathlib.Path(root)
        self.store = store or st.Store()
        self.collectors = collectors
        self.relay = relay
        self._admin_factory = admin
        self._admin = None
        self._admin_lock = threading.Lock()      # collectors run in threads; one Admin per sweep
        self.who = who or monitor_peer
        self.systemctl = systemctl or _systemctl
        self.clock = clock
        self.held = held or (lambda paths: held_locks(paths))
        self._status_refresh = status_refresh
        self._watch_upkeep = watch_upkeep or self.watch
        self._quota_upkeep = quota_upkeep
        self._coordinator_fallback_sweep = coordinator_fallback_sweep
        self._disk_check = disk_check
        self._pressure_check = pressure_check
        self._exited_tab_check = exited_tab_check
        self._agy_hold_runner = agy_hold_runner
        self._pod_config_reader = pod_config_reader
        self._overlay_end_runner = overlay_end_runner
        self._space_scan_runner = space_scan_runner
        self._memory_services_collector = memory_services_collector
        self._memory_tools_collector = memory_tools_collector
        self._preview_health_collector = preview_health_collector
        self._release_file = pathlib.Path(release_file) if release_file is not None else None
        self._pod_objectives_dir = pathlib.Path(pod_objectives_dir) if pod_objectives_dir is not None else None
        self._release_job_reader = release_job_reader
        self._gate_reader = gate_reader
        self._commit_is_ancestor = commit_is_ancestor
        self._watch_pane_checks = watch_pane_checks
        self.state_path = self.root / 'state.json'

    # ---- dependencies, made only when needed ----

    def admin(self):
        with self._admin_lock:
            if self._admin is None:
                if self._admin_factory is not None:
                    self._admin = self._admin_factory()
                else:
                    import om_admin
                    self._admin = om_admin.Admin(self.store)
            return self._admin

    def control(self, req):
        if self.relay is None:
            import om_telegram_relay
            self.relay = om_telegram_relay.control
        return self.relay(req)

    def collect_sidebar(self):
        from om_admin_fam_pod import Native
        from om_orca_names import ORCA_SNAPSHOT_LIMIT
        from om_work import orca_sidebar

        native = Native('os', store=self.store)
        args = ('--environment', 'local', '--limit', str(ORCA_SNAPSHOT_LIMIT))
        try:
            worktrees = native.orca('worktree', 'list', *args, timeout=5, bounded_read=True)
            terminals = native.orca('terminal', 'list', *args, timeout=5, bounded_read=True)
            observed = orca_sidebar.observe(worktrees, terminals, st.boot_id())
        except (OSError, ValueError, TimeoutError):
            return {'findings': [finding('orca', 'sidebar-unavailable', 'INFO',
                                         source='Orca sidebar', investigable=False)]}
        return {'context': {'orca_sidebar_observation': observed}}

    def collect_analyst_closure(self):
        from om_admin_fam_pod import Native
        from om_work import analyst_plans

        plans = analyst_plans.read_open_plans(c.HOME / 'evidence', owner_uid=c.uidgid()[0])
        native = Native('os', store=self.store)
        live = analyst_plans.live_analyst_plans(native.orca)
        if live is None:
            return {'findings': []}
        refs = (
            ref for plan in plans
            if plan.status_complete and plan.touches_complete and (plan.project, plan.slug) in live
            for ref in plan.touches
        )
        states = analyst_plans.github_issue_states(refs, native.call)
        ready = analyst_plans.close_all_plans(plans, states.get, live_plans=live)
        findings = []
        for plan in ready:
            label = f'{plan.project}/{plan.slug}'
            digest = hashlib.sha256(label.encode('ascii')).hexdigest()[:16]
            findings.append(finding('dev', 'analyst-close:' + digest, 'INFO', label,
                                    source='analyst plans', investigable=False))
        return {'findings': findings}

    def default_collectors(self) -> dict:
        return {'host-check': collect_host_check, 'update-status': collect_update_status, 'hermes': collect_hermes,
                'hermes-backup': collect_hermes_backup,
                'relay': lambda: collect_relay(self.control, self.clock), 'admin': lambda: collect_admin(self.store, self.clock),
                'secrets': collect_secrets,
                'orca-sidebar': self.collect_sidebar, 'analyst-closure': self.collect_analyst_closure,
                'edge': lambda: collect_edge(self.admin, self.who, now=self.clock)}

    # ---- state ----

    def load(self) -> dict:
        try:
            state = st.read_json(self.state_path)
            if not isinstance(state, dict) or state.get('schema') != SCHEMA:
                raise ValueError('schema')
        except FileNotFoundError:
            state = {}
        except (ValueError, st.StoreError):
            # Only malformed content is set aside. A failed read must leave pending notices in place.
            with contextlib.suppress(OSError):
                os.replace(self.state_path, self.state_path.with_name('state.json.unreadable-' + str(int(self.clock()))))
            state = {}
        state.setdefault('schema', SCHEMA)
        state.setdefault('keys', {})
        for key in RETIRED_KEYS:
            state['keys'].pop(key, None)
        for key in [key for key in state['keys'] if key.startswith('pod/objective:')]:
            state['keys'].pop(key)          # the removed objective trackers' findings (#403)
        # The removed scratch sweep's request state, the removed Codex quota guard's state, the removed objective
        # trackers' state (#403), and the removed #636 implementation-quota pause state (#655).
        for key in ('scratch_daily', 'scratch_upkeep', 'codex_guard', 'objectives', 'objective_cursor',
                    'objective_upkeep', 'implementation_quota_last', 'empty_queue_pending_gaps'):
            state.pop(key, None)
        if isinstance(state.get('watch'), dict):
            state['watch'].pop('empty_queue', None)
        if isinstance(state.get('quota_handoff'), dict):
            for key in ('implementation', 'implementation_resume'):
                state['quota_handoff'].pop(key, None)
        state.setdefault('outbox', [])
        state.setdefault('investigations', {'launched': [], 'running': None, 'history': []})
        state.setdefault('counters', {'sweeps': 0, 'model_launches': 0, 'notices_sent': 0, 'repairs_requested': 0})
        state.setdefault('history', [])
        return state

    def save(self, state):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        st.write_atomic(self.state_path, st.canonical(state))

    @contextlib.contextmanager
    def exclusive(self, name='sweep'):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        fd = os.open(self.root / (name + '.lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        active = False
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            active = True
            yield lambda: active
        finally:
            active = False
            os.close(fd)

    # ---- one sweep ----

    def _watch_control_active(self, epoch=None) -> tuple[bool, dict]:
        control = self.store.state()
        ok = (
            control.get('mode') == 'normal'
            and bool(control.get('setup'))
            and not self.store.foreign()
            and (epoch is None or (type(epoch) is int and control.get('epoch') == epoch))
        )
        return ok, control

    def _watch_ext_handoff_args(self, quota_state) -> tuple[str, ...]:
        import om_quota_handoff

        ext_hops = (
            om_quota_handoff.active_sweep_handoff_hops(quota_state, now=float(self.clock()))
            if isinstance(quota_state, dict) else {}
        )
        return (json.dumps(ext_hops, sort_keys=True),) if ext_hops else ()

    def watch(self, now, *, ci_only=False):
        """Streamlined Watch (R2): delivers finished operation replies and `tasks wake` (--at / --ci-run) mail
        without Watch-agent polling, Silence couriers, or `CE relay · Watch` popup spam. When a recipient is
        stopped, parked, retired or cancelled, or administration was stopped since, the event is dropped.
        `ci_only` is the second look at the waiting GitHub runs at the end of a round (#1334), and nothing else."""
        from om_admin_fam_pod import Native
        from om_admin_store import admission_deadline
        active, control = self._watch_control_active()
        if not active:
            return {'status': 'stopped'}
        native, epoch = Native('os', store=self.store), control['epoch']
        watch = watch_change(self.store, lambda w: w, now)
        rows, done = watch['rows'], {'status': 'ran', 'mailed': 0, 'dropped': 0}

        def note_problem(detail):
            done.setdefault('problem', detail)

        def save(section, key, value=None, mark=None, stale_marks=(), *, before_replace=None):
            stored = copy.deepcopy(value) if value is not None else None
            mark_names = [mark] if isinstance(mark, str) else list(mark or ())

            def mutate(w):
                bucket = w.setdefault(section, {})
                previous = bucket.pop(key, None)
                if stored is not None:
                    bucket[key] = copy.deepcopy(stored)
                    if section == 'rows' and key.startswith('unread-action:') and not previous:
                        for item in stored['replaced_mail_marks']:
                            w['seen'][item + ':queued'] = stored['epoch']
                elif section in ('standstill_search', 'cut_release_red') and not bucket:
                    w.pop(section, None)
                if previous and mark == key and key.startswith('standstill:'):
                    for item in previous.get('standstill_marks', ()):
                        w['seen'][item] = now
                if previous and mark == key and key.startswith(('replaced-mail:', 'unread-action:')):
                    for item in previous.get('replaced_mail_marks', ()):
                        w['seen'][item] = now
                if previous and mark == key and key.startswith('waiting-issues:'):
                    for item, val in (previous.get('waiting_marks') or {}).items():
                        w['seen'][item] = val
                for name in mark_names:
                    if name != key or not key.startswith(('unread-action:', 'waiting-issues:blocker:')):
                        w['seen'][name] = now       # Batch keys group delivery. Only individual IDs suppress new mail.
                # Keep a MiB free below the store's 4 MiB read limit for receipts and other Watch work.
                if (w is not watch and stored is not None and previous is None and key.startswith('unread-action:')
                        and len(st.canonical(w)) > 3 * 1024 * 1024):
                    note_problem('unread request capacity reached')
                    raise st.StoreError('Unread notice would exceed Watch capacity.')
                if stale_marks and previous and previous.get('epoch') == epoch:
                    report = w.get('stale_waits')
                    if not isinstance(report, dict) or report.get('epoch') != epoch:
                        report = w['stale_waits'] = {'observed_at': now, 'epoch': epoch, 'items': []}
                    notified = report.get('notified')
                    prior = {m for m in notified if isinstance(m, str)} if isinstance(notified, list) else set()
                    report['notified'] = sorted(prior.union(stale_marks))

            watch_change(self.store, mutate, now, before_replace=before_replace)
            mutate(watch)

        def letter(run, subject, body, ref=None):
            ref = ref or secrets.token_hex(6)
            return {'state': 'sending', 'to': 'run:' + run, 'epoch': epoch, 'ref': ref,
                    'subject': watch_subject(subject, ref), 'body': body}

        quiet, requests = watch_quiet(self.store)

        def mail(key, run, subject, body):
            save('rows', key, letter(run, subject, body))

        def gone(row):
            # Read recipient quiet state FIRST, then serialize mode/epoch+witness under store.lock() (#1268 a7.1, a8.1).
            to = str(row.get('to') or '')
            quiet_run = to[4:] in watch_quiet(self.store)[0] if to.startswith('run:') else False
            with self.store.lock():
                control = self.store.state()
            return (control.get('mode') != 'normal' or row.get('epoch') != control.get('epoch')
                    or quiet_run)

        def same_waiting_ci(current, expected):
            return (isinstance(current, dict) and current.get('state') == 'waiting'
                    and current.get('epoch') == expected['epoch'] and current.get('run') == expected['run']
                    and current.get('ci_run') == expected['ci_run']
                    and current.get('repository') == expected['repository']
                    and current.get('expires') == expected['expires'])

        def same_waiting_dispatch(current, expected):
            return (isinstance(current, dict) and current.get('state') == 'waiting'
                    and current.get('epoch') == expected['epoch'] and current.get('run') == expected['run']
                    and current.get('dispatch') == expected['dispatch']
                    and current.get('expires') == expected['expires'])

        def timed_wake_text(row):
            return 'Your one-shot wake for ' + iso(row['due']) + ' is due.'

        # CI-wake reads get their own turn at the START of Watch, before slow watchers can eat the sweep budget (#1268).
        early_deadline = admission_deadline()
        ci_reads, ci_reads_made = WATCH_READS, 0        # failed reads still allowed; reads made
        ci_results = {}

        early_attempted_keys = set()
        early_lead_run = None
        early_lead_checked = False

        def get_early_lead_run():
            nonlocal early_lead_run, early_lead_checked
            if not early_lead_checked:
                early_lead_run = self._dev_os_lead_run()
                early_lead_checked = True
            return early_lead_run

        def deliver_early_keys(keys):
            for sk in keys:
                if sk in early_attempted_keys:
                    continue
                srow = rows.get(sk)
                if (not isinstance(srow, dict) or srow.get('state') != 'sending'
                        or early_deadline and early_deadline - time.monotonic() < 50):
                    continue
                # Bound each early courier send & receipt check; never charge a try if <=2s remain to start a send (a4.2).
                send_dl = time.monotonic() + float(WATCH_READ_S) + 2.0
                if early_deadline is not None:
                    send_dl = min(send_dl, early_deadline - 48.0)
                if send_dl - time.monotonic() <= 2.0:
                    continue
                early_attempted_keys.add(sk)
                srow = copy.deepcopy(srow)
                try:
                    final = srow.get('reads', 0) >= WATCH_TRIES or gone(srow)
                    sent = self.watch_mail(native, sk, srow, save, final, gone,
                                           deadline=send_dl, charge_before_send=True)
                except Exception as error:
                    sent = None
                    note_problem('mail ' + type(error).__name__)
                disposition = srow.get('send', {}).get('disposition') if isinstance(srow.get('send'), dict) else None
                if disposition:
                    done.setdefault('unproved', {})[sk] = disposition
                if sent is not None:
                    done['mailed' if sent else 'dropped'] += 1

        def deliver_pod_afk(key):
            """Send one AFK command mail, or keep it for the next pass when a read stays unproved."""
            if (rows[key]['state'] != 'sending' or key in early_attempted_keys
                    or early_deadline and early_deadline - time.monotonic() < 50):
                return
            early_attempted_keys.add(key)
            row = copy.deepcopy(rows[key])
            prior_reads = row.get('reads', 0)
            from om_peer import Refusal

            class _PodAfkUnknown(Exception):
                pass

            def reconcile_pod_afk():
                send = row.get('send') or {}
                if send.get('retry_request'):
                    try:
                        delivered = self.answer_alert_receipt(native, row, send) is True
                    except Exception as error:
                        note_problem('mail ' + type(error).__name__)
                    else:
                        if delivered:
                            try:
                                save('rows', key, mark=key)
                            except Exception as error:
                                note_problem('mail ' + type(error).__name__)
                            else:
                                done['mailed'] += 1

            held = (row.get('afk_meta') or {}).get('card') in pod_afk.get('held', ())
            if (held or not pod_afk.get('checked')) and not gone(row):
                reconcile_pod_afk()
                return
            valid = (False if (gone(row) or pod_afk['rows'].get(key) != row['to'])
                     else self._pod_afk_mail_still_valid(native, row, epoch=epoch, quiet=quiet,
                                                         deadline=early_deadline))
            if valid is None:
                reconcile_pod_afk()
                return
            final = prior_reads >= WATCH_TRIES

            def pod_afk_gone(mail):
                if gone(mail) or pod_afk['rows'].get(key) != mail['to']:
                    return True
                live = self._pod_afk_mail_still_valid(
                    native, mail, epoch=epoch, quiet=quiet, deadline=early_deadline)
                if live is None:
                    raise _PodAfkUnknown()
                return not live

            new_alert = (row.get('afk_meta') or {}).get('late') and not row.get('send')
            try:
                sent = self.watch_mail(native, key, row, save, final or not valid, pod_afk_gone)
            except _PodAfkUnknown:
                # The last validation can defer after saving intent but before calling Orca.
                # Only this new intent is known unsent. Keep earlier attempts for reconciliation.
                if new_alert and row.pop('send', None):
                    save('rows', key, row)
                else:
                    reconcile_pod_afk()
                return
            except (OSError, st.StoreError, Refusal) as error:
                note_problem('mail ' + type(error).__name__)
                return
            disposition = row.get('send', {}).get('disposition') if isinstance(row.get('send'), dict) else None
            if disposition:
                done.setdefault('unproved', {})[key] = disposition
            if sent is not None:
                done['mailed' if sent else 'dropped'] += 1

        if not ci_only:
            # Due timed wakes go before every GitHub read, so a slow or failed read never holds them back (#1293). The
            # standing os lead's wake can carry overlap and duplicate findings from later in the round.
            try:
                timed = [k for k, r in sorted(rows.items(), key=lambda item: (item[1].get('due', 0), item[0]))
                         if k.startswith('wake:') and r.get('epoch') == epoch and r.get('wake') is not True
                         and (r.get('state') == 'sending'
                              or r.get('state') == 'waiting' and 'due' in r and r['due'] <= now and r['run'] not in quiet)]
                for k in timed:
                    row, lead = rows[k], get_early_lead_run()
                    if lead is not None and lead in (row.get('run'), str(row.get('to') or '').removeprefix('run:')):
                        continue
                    if row['state'] == 'waiting':
                        mail(k, row['run'], 'your wake', timed_wake_text(row))
                    deliver_early_keys([k])
            except Exception as error:
                note_problem('wake ' + type(error).__name__)

            # AFK answers and their command mails go before every GitHub read (#1292). At the end of the turn there was no
            # time left to send them.
            pod_afk = {'checked': False, 'rows': {}}
            try:
                from om_owner_requests import Requests
                owner_cards = Requests(self.store)
                self._wake_pod_afk_cards(
                    native, watch, save, letter, now, epoch, owner_cards, quiet,
                    lambda: min(POD_LIST_S, early_deadline - time.monotonic() - 50) if early_deadline else POD_LIST_S,
                    active=pod_afk)
                # Commands precede Director escalations, which also need GitHub hold evidence.
                afk_keys = (k for k in rows if k.startswith(('pod-afk-select:', 'pod-afk-claim:')))
                for key in sorted(afk_keys, key=lambda k: (bool((rows[k].get('afk_meta') or {}).get('late')), k)):
                    deliver_pod_afk(key)
                    if key in pod_afk['rows'] and key in rows and not rows[key]['afk_meta'].get('late'):
                        owner_cards.note_afk_wait(rows[key]['afk_meta']['card'], 'OS could not confirm the mail this answer needs.')
                deliver_early_keys(sorted(k for k in rows if k.startswith(('afk-reask:', 'pod-afk-wait:'))))
                if owner_cards._directory(create=False):
                    self._confirm_pod_afk_records(
                        native, owner_cards, now,
                        lambda: min(15, early_deadline - time.monotonic() - 50) if early_deadline else 15)
            except Exception as error:
                note_problem('AFK cards ' + type(error).__name__)

        def wake_age_key(r):
            return r['checked'] if 'checked' in r else r.get('admitted', 0)

        try:
            waiting_ci = [
                (k, r) for k, r in sorted(rows.items(), key=lambda item: (wake_age_key(item[1]), item[0]))
                if (r.get('state') == 'waiting' and r.get('epoch') == epoch and r.get('run') not in quiet
                    and 'ci_run' in r and r.get('expires', 0) > now)
            ]
            by_repo = {}
            for k, r in waiting_ci:
                by_repo.setdefault(r['repository'], []).append((k, r))
            # One `gh run list` answers for most of a repository's wakes, so every batch goes before any single read
            # and holds all of that repository's wakes, also those an earlier batch missed (#1293).
            batches = [(repo, items) for repo, items in by_repo.items() if len(items) >= 2]
            singles = [items[0] for items in by_repo.values() if len(items) == 1]

            def ci_read_allowed():
                return ci_reads > 0 and not (early_deadline and early_deadline - time.monotonic() < 50 + WATCH_READ_S)

            for repo, repo_items in batches:
                if not ci_read_allowed():
                    break
                if ci_reads == 1:
                    singles.extend(repo_items)      # two reads failed: the last one goes to a single run
                    continue
                ci_reads_made += 1
                batch = _ci_batch_runs(native, repo, WATCH_READ_S)
                if batch is None:
                    ci_reads -= 1
                    singles.extend(repo_items)
                    continue

                def settle_batch(w, items=repo_items, found_map=batch):
                    updated_map, missed = {}, []
                    for k_i, expected in items:
                        current = w['rows'].get(k_i)
                        if same_waiting_ci(current, expected):
                            if current['ci_run'] in found_map:
                                w['rows'][k_i] = current = dict(current, checked=now)
                            else:
                                missed.append((k_i, copy.deepcopy(current)))
                        updated_map[k_i] = copy.deepcopy(current)
                    return updated_map, missed

                updated_map, missed = watch_change(self.store, settle_batch, now)
                singles.extend(missed)              # older than the newest runs GitHub listed
                missed_keys = {k_i for k_i, _row in missed}
                for (k_i, expected) in repo_items:
                    updated = updated_map[k_i]
                    if updated is None:
                        watch['rows'].pop(k_i, None)
                        continue
                    watch['rows'][k_i] = updated
                    if k_i not in missed_keys and same_waiting_ci(updated, expected):
                        ci_results[k_i] = batch[updated['ci_run']]
            # A read that fails is charged; one that answers is not, but past the first WATCH_READS single reads stop
            # at half of this turn, so the mail they give rise to still fits in it.
            half = (time.monotonic() + (early_deadline - 50 - time.monotonic()) / 2) if early_deadline else None
            for k_i, r_i in sorted(singles, key=lambda item: (wake_age_key(item[1]), item[0])):
                if not ci_read_allowed() or (ci_reads_made >= WATCH_READS and half and time.monotonic() >= half):
                    break

                def mark_one_checked(w, key_i=k_i, expected=r_i):
                    current = w['rows'].get(key_i)
                    if not same_waiting_ci(current, expected):
                        return False, copy.deepcopy(current)
                    w['rows'][key_i] = dict(current, checked=now)
                    return True, copy.deepcopy(w['rows'][key_i])

                same, current_row = watch_change(self.store, mark_one_checked, now)
                if current_row is None:
                    watch['rows'].pop(k_i, None)
                else:
                    watch['rows'][k_i] = current_row
                if not same:
                    continue
                ci_reads_made += 1
                ci = watch_ci(native, r_i['repository'], r_i['ci_run'], WATCH_READ_S)
                if ci is None:
                    ci_reads -= 1
                else:
                    ci_results[k_i] = ci
        except Exception as error:
            note_problem('wake ' + type(error).__name__)

        # Deliver completed CI wakes (including pre-existing standing-lead sending retries)
        # right away so slow watchers cannot starve them (#1268). Freshly completed standing os lead CI
        # wakes stay in ci_results until release_wait_watch computes pending_stale, then deliver before pane watchers.
        # Prioritize pre-existing sending CI retries AHEAD of newly queued completions
        # so brand-new mail can never starve an older retry (#1268 a2.2, a4.5).
        existing_early_keys = []
        for k, r in sorted(rows.items()):
            if not isinstance(r, dict) or r.get('state') != 'sending':
                continue
            if k.startswith('wake:') and r.get('wake') is True and not ci_only:      # one try a round
                existing_early_keys.append(k)
        new_early_keys = []
        detail_reads = max(0, WATCH_READS - ci_reads_made)     # failing-job names are extra: only inside WATCH_READS
        if ci_results:
            el_run = get_early_lead_run()
            try:
                early_pending_ops = sum(1 for op in self.store.list(states=st.TERMINAL) if op.get('watch') is True)
            except Exception:
                early_pending_ops = 0
            early_pending_mail = early_pending_ops + sum(
                1 for k, r in rows.items()
                if r.get('state') == 'sending' and not k.startswith(('checkout-newer:', TOLD_PREFIX))
            )
            for k in list(ci_results):
                row = rows.get(k)
                if not isinstance(row, dict) or row.get('state') != 'waiting':
                    ci_results.pop(k, None)
                    continue
                if el_run is not None and row.get('run') == el_run:
                    # Keep freshly completed standing-lead CI wakes for post-release_wait_watch pending_stale (#1268 a5.7).
                    continue
                ci = ci_results.pop(k)
                attempt_num = _ci_attempt(ci) if ci and ci.get('status') == 'completed' else None
                if attempt_num is None:
                    continue
                try:
                    seen_mark = k + ':' + str(attempt_num)
                    dropped_mark = _wake_dropped_mark(seen_mark)
                    already_settled = (
                        seen_mark in watch['seen']
                        or (dropped_mark and dropped_mark in watch['seen'])
                    )
                    sha = _ci_sha(ci)
                    conclusion = ci.get('conclusion')
                    failing_jobs = None
                    if (not already_settled and conclusion in _CI_FAILED_CONCLUSIONS
                            and detail_reads > 0 and early_pending_mail == 0
                            and not (early_deadline and early_deadline - time.monotonic() < 50 + WATCH_READ_S)):
                        detail_reads -= 1
                        try:
                            failing_jobs = _ci_failing_jobs(
                                native, row['repository'], row['ci_run'], attempt_num, WATCH_READ_S)
                        except Exception:
                            failing_jobs = None
                    text = _ci_completion_text(
                        row['ci_run'], row['repository'], conclusion, sha, failing_jobs)
                    mail_row = letter(row['run'], 'your wake', text)
                    mail_row['mark'] = seen_mark
                    mail_row['wake'] = True
                    mail_row['ci_run'] = row['ci_run']
                    mail_row['repository'] = row['repository']
                    mail_row['run'] = row['run']
                    mail_row['attempt'] = int(attempt_num)
                    if isinstance(row.get('project'), str) and row['project']:
                        mail_row['project'] = row['project']

                    def queue_early_ci(w, key_i=k, expected=row, sm=seen_mark, dm=dropped_mark, mr=mail_row):
                        current = w['rows'].get(key_i)
                        if not same_waiting_ci(current, expected):
                            return ('changed', copy.deepcopy(current), None)
                        if sm in w['seen'] or (dm and dm in w['seen']):
                            w['rows'].pop(key_i, None)
                            seen_copy = {m: w['seen'][m] for m in (sm, dm) if m and m in w['seen']}
                            return ('suppressed', None, seen_copy)
                        stored = copy.deepcopy(mr)
                        w['rows'][key_i] = stored
                        return ('queued', copy.deepcopy(stored), None)

                    queued, updated_row, synced_seen = watch_change(self.store, queue_early_ci, now)
                    if updated_row is None:
                        watch['rows'].pop(k, None)
                    else:
                        watch['rows'][k] = updated_row
                    if synced_seen:
                        watch['seen'].update(synced_seen)
                    if queued == 'queued':
                        new_early_keys.append(k)
                except Exception as error:
                    note_problem('wake ' + type(error).__name__)
        early_send_keys = existing_early_keys + [k for k in new_early_keys if k not in existing_early_keys]
        deliver_early_keys(early_send_keys)
        if ci_only:
            return done

        director_launch = None
        try:
            director_launch = self.director_launch_watch(native, watch, save, letter, quiet)
        except Exception as error:
            note_problem('Director launch ' + type(error).__name__)
        lead_launch = None
        lead_hook_ratio = {}
        try:
            lead_launch = self.lead_mail_hook_watch(watch, save, letter, quiet, now=now, ratio_state=lead_hook_ratio)
        except Exception as error:
            note_problem('Lead mail hook ' + type(error).__name__)
        try:
            self.scratch_round_watch(watch, save, letter, quiet, now)
        except Exception as error:
            note_problem('scratch round ' + type(error).__name__)
        try:
            self.lead_asks_watch(watch, save, letter, now, quiet)
        except Exception as error:
            note_problem('Lead asks ' + type(error).__name__)
        former = {}
        try:
            former = self._former_coordinator_terminals(native)
        except Exception as error:
            note_problem('Former coordinator mail ' + type(error).__name__)
        try:
            if problem := self.replaced_seat_mail_watch(native, watch, save, letter, quiet, now=now, former_coordinators=former):
                note_problem(problem)
        except Exception as error:
            note_problem('Replaced seat mail ' + type(error).__name__)

        # Existing pending notifications cannot prove a gateway installation.
        edge_lead, current_edge_notice, edge_checked = None, None, False
        operations = self.store.list(states=st.TERMINAL)

        for op in operations:
            if op.get('state') not in st.TERMINAL:
                continue
            ident = op.get('id')
            if not isinstance(ident, str):
                continue
            key = 'op:' + ident
            pending = rows.get(key)
            if op.get('watch') is not True and pending is None:
                continue
            settlement = st.role_settlement_label(op)
            subject = ident + ' ' + (settlement or op['state'])
            if (settlement and pending and pending['state'] == 'sending' and pending['epoch'] == op.get('epoch') == epoch
                    and not pending.get('send')
                    and pending['subject'] == watch_subject(ident + ' ' + op['state'], pending['ref'])):
                pending = dict(pending, subject=watch_subject(subject, pending['ref']), body=operation_body(op, settlement))
                pending.pop('send', None)
                save('rows', key, pending)
            if op.get('watch') is not True:
                continue
            owed = operation_letter(op, epoch, quiet)
            if (key not in rows and owed is not None
                    and ((op.get('verified_caller') or {}).get('authority') or {}).get('request') not in requests):
                save('rows', key, owed)
            self.store.update(ident, lambda o: o.update(watch=False))
        try:
            self.unknown_wakes(watch, save, letter, now)
        except Exception as error:
            note_problem('unknown ' + type(error).__name__)
        deferred_answers = set()
        try:
            done['mailed'] += self.overdue_answer_alerts(
                native, watch, save, letter, now, epoch, deferred_answers, quiet=quiet)
        except Exception as error:
            note_problem('owner answers ' + type(error).__name__)
            deferred_answers.update(key for key in rows if key.startswith((OVERDUE_ANSWER_PREFIX, ORPHANED_ANSWER_PREFIX, FINAL_REFUSED_ANSWER_PREFIX)))
        release_waits = {'rows': None}
        pending_stale = {}
        try:
            release_waits, report = self.release_wait_watch(native, watch, save, letter, now, quiet)
            if report is not None:
                done['release_waits'] = report
                items = self._stale_waits(native, watch, release_waits, now, epoch)
                repository = f'{c.OWNER}/os'
                items.extend(release_waits.get('unbound_duplicates', ()))
                if 'installed' in release_waits:
                    items.extend(self._overlap_wait_entries(native, watch, now, repository))
                by_mark, notified = self._save_stale_waits_record(self.store, watch, now, epoch, items)
                in_flight = {mark for key, row in rows.items() if row.get('epoch') == epoch
                             for mark in _stale_wake_marks(key, row)}
                pending_stale = {
                    mark: item for mark, item in by_mark.items()
                    if item['repository'] == repository and mark not in notified and mark not in in_flight
                    and item.get('reasons') in (['overlap'], ['unbound_duplicate'])
                }
        except Exception as error:
            note_problem('release waits ' + type(error).__name__)
        active_owner_waits = None
        try:
            active_owner_waits = self.undelivered_owner_card_checks(native, watch, save, letter, now, epoch, deferred_answers)
        except Exception as error:
            note_problem('owner cards ' + type(error).__name__)
            deferred_answers.update(key for key in rows if key.startswith(UNDELIVERED_CARD_PREFIX))
        deadline, reads, helper_reads = admission_deadline(), detail_reads, WATCH_READS
        for key in [k for k, at in watch['seen'].items()
                    if k.startswith(('wake:', 'wake-dropped:',
                                      'seat-blocked:', 'seat-blocked-dropped:', 'limit-menu:', 'limit-menu-dropped:',
                                      'pod-afk-select:', 'pod-afk-select-dropped:',
                                      'pod-afk-claim:', 'pod-afk-claim-dropped:',
                                      'pod-afk-wait:', 'pod-afk-wait-dropped:',
                                      'afk-reask:', 'afk-reask-dropped:', 'afk-summary:', 'waiting-issues:'))
                    and not k.startswith('waiting-issues:closed:')
                    and at <= now - 8 * 86400]:
            save('seen', key)

        lead_run = None
        lead_checked = False
        stale_attached = False
        standing_lead_ci_keys = []
        pending_mail = sum(
            1 for k, r in rows.items()
            if r.get('state') == 'sending' and k not in deferred_answers
            and not k.startswith(('checkout-newer:', TOLD_PREFIX))
        )

        for key, row in sorted(rows.items(), key=lambda item: (wake_age_key(item[1]), item[0])):
            if row['state'] != 'waiting':
                continue
            try:
                text, seen_mark = None, None
                if row['epoch'] != epoch or row['run'] in quiet:
                    save('rows', key)
                elif 'due' in row:
                    text = timed_wake_text(row) if row['due'] <= now else None
                elif 'dispatch' in row:
                    if row['expires'] <= now:
                        seen_mark = key + ':1'
                        text = _dispatch_wake_text(row, 'end unknown, look at it')
                    elif helper_reads > 0 and not (deadline and deadline - time.monotonic() < 50 + WATCH_READ_S):
                        helper_reads -= 1
                        shown = _watch_dispatch(native, row['dispatch'], WATCH_READ_S)
                        ended, has_report = _dispatch_outcome(shown) if shown is not None else (None, False)
                        if ended is None:
                            save('rows', key, {**row, 'checked': now})
                        else:
                            seen_mark = key + ':1'
                            if row.get('helper_run') == row['run'] and ended in ('done', 'failed') and has_report:
                                save('rows', key, mark=seen_mark)
                            else:
                                text = _dispatch_wake_text(row, ended)
                elif row['expires'] <= now:
                    text = 'Your CI wake for run ' + row['ci_run'] + ' expired after seven days without a completed result.'
                elif key in ci_results:
                    ci = ci_results.pop(key)
                    attempt_num = _ci_attempt(ci) if ci and ci.get('status') == 'completed' else None
                    if attempt_num is not None:
                        seen_mark = key + ':' + str(attempt_num)
                        already_settled = (
                            seen_mark in watch['seen']
                            or ((dm := _wake_dropped_mark(seen_mark)) and dm in watch['seen'])
                        )
                        sha = _ci_sha(ci)
                        conclusion = ci.get('conclusion')
                        failing_jobs = None
                        if (not already_settled and conclusion in _CI_FAILED_CONCLUSIONS
                                and reads > 0 and pending_mail == 0
                                and not (deadline and deadline - time.monotonic() < 50 + WATCH_READ_S)):
                            reads -= 1
                            try:
                                failing_jobs = _ci_failing_jobs(
                                    native, row['repository'], row['ci_run'], attempt_num, WATCH_READ_S)
                            except Exception:
                                failing_jobs = None
                        text = _ci_completion_text(
                            row['ci_run'], row['repository'], conclusion, sha, failing_jobs)
                if text:
                    stale_marks = ()
                    suppressed_ci = bool(
                        seen_mark and (
                            seen_mark in watch['seen']
                            or ((dm := _wake_dropped_mark(seen_mark)) and dm in watch['seen'])
                        )
                    )
                    if not suppressed_ci and 'dispatch' not in row:
                        if not lead_checked:
                            lead_run = self._dev_os_lead_run()
                            lead_checked = True
                        if lead_run is not None and row['run'] == lead_run:
                            if pending_stale and not stale_attached:
                                from om_release_waits import stale_entry_detail
                                stale_marks = tuple(pending_stale)[:READY_WAKE_LIST]
                                listing = [stale_entry_detail(item) if item.get('detail')
                                    else item['objective'] + ' — ' + stale_entry_detail(item)
                                    for item in (pending_stale[mark] for mark in stale_marks)]
                                if len(pending_stale) > READY_WAKE_LIST:
                                    listing.append(f'{len(pending_stale) - READY_WAKE_LIST} more on Workboard')
                                text += '\nStale waits\n' + '\n'.join(listing)
                    mail_row = letter(row['run'], 'helper ended' if 'dispatch' in row else 'your wake', text)
                    if stale_marks:
                        mail_row['stale_marks'] = list(stale_marks)
                    if seen_mark:
                        mail_row['mark'] = seen_mark
                        mail_row['wake'] = True
                        mail_row['run'] = row['run']
                        if 'dispatch' in row:
                            mail_row['dispatch'] = row['dispatch']
                        else:
                            mail_row['ci_run'] = row['ci_run']
                            mail_row['repository'] = row['repository']
                            mail_row['attempt'] = int(attempt_num)
                            if isinstance(row.get('project'), str) and row['project']:
                                mail_row['project'] = row['project']
                        dropped_mark = _wake_dropped_mark(seen_mark)
                        same_row = same_waiting_dispatch if 'dispatch' in row else same_waiting_ci

                        def queue_ci(w):
                            current = w['rows'].get(key)
                            if not same_row(current, row):
                                return ('changed', copy.deepcopy(current), None)
                            if seen_mark in w['seen'] or (dropped_mark and dropped_mark in w['seen']):
                                w['rows'].pop(key, None)
                                seen_copy = {m: w['seen'][m] for m in (seen_mark, dropped_mark)
                                             if m and m in w['seen']}
                                return ('suppressed', None, seen_copy)
                            stored = copy.deepcopy(mail_row)
                            w['rows'][key] = stored
                            return ('queued', copy.deepcopy(stored), None)

                        queued, updated_row, synced_seen = watch_change(self.store, queue_ci, now)
                        stale_attached |= queued == 'queued' and bool(stale_marks)
                        if updated_row is None:
                            watch['rows'].pop(key, None)
                        else:
                            watch['rows'][key] = updated_row
                        if synced_seen:
                            watch['seen'].update(synced_seen)
                        if queued == 'queued':
                            if lead_run is not None and row.get('run') == lead_run:
                                standing_lead_ci_keys.append(key)
                    else:
                        save('rows', key, mail_row)
                        stale_attached |= bool(stale_marks)
            except (KeyError, TypeError):
                save('rows', key)
            except Exception as error:
                note_problem('wake ' + type(error).__name__)
        # Deliver freshly completed standing-lead CI wakes (now carrying pending_stale) before pane watchers (#1268 a5.7).
        for sk in standing_lead_ci_keys:
            if sk in early_attempted_keys:
                continue
            srow = rows.get(sk)
            if (not isinstance(srow, dict) or srow.get('state') != 'sending'
                    or deadline and deadline - time.monotonic() < 50):
                continue
            send_dl = time.monotonic() + float(WATCH_READ_S) + 2.0
            if deadline is not None:
                send_dl = min(send_dl, deadline - 48.0)
            if send_dl - time.monotonic() <= 2.0:
                continue
            early_attempted_keys.add(sk)
            srow = copy.deepcopy(srow)
            final = srow.get('reads', 0) >= WATCH_TRIES or gone(srow)
            try:
                sent = self.watch_mail(native, sk, srow, save, final, gone,
                                       deadline=send_dl, charge_before_send=True)
            except Exception as error:
                sent = None
                note_problem('mail ' + type(error).__name__)
            disposition = srow.get('send', {}).get('disposition') if isinstance(srow.get('send'), dict) else None
            if disposition:
                done.setdefault('unproved', {})[sk] = disposition
            if sent is not None:
                done['mailed' if sent else 'dropped'] += 1
        follow_ups = None
        try:
            follow_ups = self.owed_follow_up_alerts(watch, save, letter, now)
        except Exception as error:
            note_problem('owed follow-ups ' + type(error).__name__)
        skipped = set()

        def send_owed():
            """One try for each owed mail not tried this round; `skipped` keeps those the last 50 s leave out."""
            for key, row in sorted(rows.items()):
                if (row['state'] != 'sending' or key in deferred_answers or key in early_attempted_keys
                        or key.startswith(('checkout-newer:', TOLD_PREFIX))):
                    continue
                if deadline and deadline - time.monotonic() < 50:
                    skipped.add(key)
                    continue
                skipped.discard(key)
                owed_follow_up = key.startswith(FOLLOW_UP_PREFIX)
                if owed_follow_up and follow_ups is None:
                    continue
                if key.startswith(('standstill:', 'unread-action:')):
                    continue  # Each group needs a fresh read before retry.
                launch_alert = key.startswith(('director-launch:', 'lead-mail-hook:'))
                launch = director_launch if key.startswith('director-launch:') else lead_launch
                if launch_alert and launch is None and not gone(row):
                    continue  # Resume the frozen send only on positive observation of its process.
                edge_result = key.startswith('edge-result:')
                if edge_result and not gone(row) and (
                        not edge_checked or (key == current_edge_notice
                                             and (edge_lead is None or row['to'] != 'run:' + edge_lead))):
                    continue  # Readback or a safe retarget is still pending.
                row = copy.deepcopy(row)
                prior_reads = row.get('reads', 0)
                row['reads'] = prior_reads + 1
                if not key.startswith(('pod-afk-select:', 'pod-afk-claim:')):      # deliver_pod_afk marks its own
                    early_attempted_keys.add(key)      # one try a round, whichever pass makes it
                overdue_answer = key.startswith(OVERDUE_ANSWER_PREFIX)
                orphaned_answer = key.startswith(ORPHANED_ANSWER_PREFIX)
                final_refused_answer = key.startswith(FINAL_REFUSED_ANSWER_PREFIX)
                undelivered_card = key.startswith(UNDELIVERED_CARD_PREFIX)
                lead_ask_alert = key.startswith('lead-ask:')
                director_alert = overdue_answer or orphaned_answer or final_refused_answer or undelivered_card or owed_follow_up or lead_ask_alert
                final = False
                try:
                    release_valid = True
                    if key.startswith('sweep-wake:') and row['epoch'] == epoch:
                        release_valid = self._release_wait_still_valid(native, row, release_waits, now)
                        if release_valid is None:
                            # Reconcile a possible prior effect without spending another send attempt.
                            send = row.get('send') or {}
                            if send.get('retry_request') and self.answer_alert_receipt(native, row, send) is True:
                                save('rows', key, mark=key)
                                done['mailed'] += 1
                            continue
                    if key.startswith(('pod-afk-select:', 'pod-afk-claim:')):
                        deliver_pod_afk(key)
                        continue
                    final = not director_alert and row['reads'] > WATCH_TRIES
                    save('rows', key, row)
                    if lead_ask_alert:
                        valid = False if gone(row) else self.lead_ask_notice_valid(key, row, watch, now)
                        if valid is None:
                            intent = row.get('send') or {}
                            if intent.get('retry_request') and self.answer_alert_receipt(native, row, intent) is True:
                                save('rows', key, mark=key)
                                done['mailed'] += 1
                            continue
                        def lead_ask_gone(mail):
                            if gone(mail):
                                return True
                            # Check again after watch_mail persists its intent, immediately before delivery.
                            target = self._lead_ask_routes(watch)[2]
                            return target is None or mail['to'] != 'run:' + target

                        sent = self.watch_mail(native, key, row, save, not valid, lead_ask_gone)
                    elif overdue_answer:
                        card_id = key.removeprefix(OVERDUE_ANSWER_PREFIX)
                        def answer_gone(mail):
                            return (gone(mail) or mail['to'] != self.answer_alert_target()
                                    or not self.answer_still_overdue(card_id, epoch, now))
                        sent = self.watch_mail(native, key, row, save, False, answer_gone,
                                               cancel_on_uncertain=lambda: self.answer_ended(card_id))
                    elif orphaned_answer:
                        card_id = key.removeprefix(ORPHANED_ANSWER_PREFIX)
                        def orphan_gone(mail):
                            return (gone(mail) or mail['to'] != self.answer_alert_target()
                                    or not self.answer_still_orphaned(card_id, epoch, now))
                        sent = self.watch_mail(native, key, row, save, False, orphan_gone,
                                               cancel_on_uncertain=lambda: not self.answer_still_orphaned(card_id, epoch, now))
                    elif final_refused_answer:
                        card_id = key.removeprefix(FINAL_REFUSED_ANSWER_PREFIX)
                        def final_refused_gone(mail):
                            return (gone(mail) or mail['to'] != self.answer_alert_target()
                                    or not self.answer_still_final_refused(card_id, epoch))
                        sent = self.watch_mail(native, key, row, save, False, final_refused_gone,
                                               cancel_on_uncertain=lambda: not self.answer_still_final_refused(card_id, epoch))
                    elif owed_follow_up:
                        def follow_up_gone(mail):
                            return (gone(mail) or mail['to'] != self.answer_alert_target()
                                    or key.removeprefix(FOLLOW_UP_PREFIX) not in follow_ups)
                        sent = self.watch_mail(native, key, row, save, False, follow_up_gone)
                    elif key.startswith('sweep-wake:'):
                        def sweep_wake_gone(mail):
                            return not release_valid or gone(mail)
                        final = final or sweep_wake_gone(row)
                        sent = self.watch_mail(native, key, row, save, final, sweep_wake_gone)
                    elif undelivered_card:
                        card_id = key.removeprefix(UNDELIVERED_CARD_PREFIX)
                        def card_gone(mail):
                            return (gone(mail) or mail['to'] != self.answer_alert_target()
                                    or (active_owner_waits is not None and card_id not in active_owner_waits)
                                    or not self.card_retry_still_failed(card_id, epoch, now))
                        sent = self.watch_mail(native, key, row, save, False, card_gone)
                    elif launch_alert:
                        final = final or gone(row) or launch != (key.split(':')[1], True)
                        sent = self.watch_mail(native, key, row, save, final, gone)
                    elif key.startswith('lead-mail-hook-ratio:'):
                        if not lead_hook_ratio.get('checked') and not gone(row):
                            send = row.get('send') or {}
                            if send.get('retry_request') and self.answer_alert_receipt(native, row, send) is True:
                                save('rows', key, mark=key)
                                done['mailed'] += 1
                            continue
                        def ratio_gone(mail):
                            active = lead_hook_ratio.get('active')
                            return (gone(mail) or active is None
                                    or active != (key, mail['to'].removeprefix('run:')))
                        final = final or ratio_gone(row)
                        sent = self.watch_mail(native, key, row, save, final, ratio_gone)
                    elif edge_result:
                        def edge_result_gone(mail):
                            return key != current_edge_notice or gone(mail)
                        final = final or edge_result_gone(row)
                        sent = self.watch_mail(native, key, row, save, final, edge_result_gone)
                    else:
                        final = final or gone(row)
                        sent = self.watch_mail(native, key, row, save, final, gone)
                except Exception as error:
                    sent = None
                    note_problem('mail ' + type(error).__name__)
                    if final:
                        durable = watch['rows'].get(key)
                        attempted = (isinstance(durable, dict) and isinstance(durable.get('send'), dict)
                                     and bool(durable['send'].get('retry_request')))
                        wake_mark = _ci_wake_mark(key, row.get('mark'))
                        dropped_mark = _wake_dropped_mark(wake_mark) if (wake_mark and attempted) else None
                        if dropped_mark is None and attempted:
                            _, sweep_drop = _sweep_mail_marks(key, row.get('mark'))
                            dropped_mark = sweep_drop
                        save('rows', key, mark=dropped_mark)
                        sent = False
                disposition = row.get('send', {}).get('disposition') if isinstance(row.get('send'), dict) else None
                if disposition:
                    done.setdefault('unproved', {})[key] = disposition
                if sent is not None:
                    done['mailed' if sent else 'dropped'] += 1

        send_owed()      # what Watch owes goes before the slow tab checks; what they add goes after them (#1293)
        if self._watch_pane_checks is True or (self._watch_pane_checks is None and self._in_monitor_service()):
            try:
                self.unread_action_watch(native, watch, save, letter, now, gone, done, deadline, note_problem)
            except Exception:
                done['unread_requests'] = 'unknown'
                note_problem('unread requests unknown')
            try:
                self.standstill_watch(native, watch, save, letter, now, gone, done, deadline=deadline)
            except Exception as error:
                note_problem('standstill ' + type(error).__name__)
            try:
                self.waiting_issue_watch(native, watch, save, letter, now, quiet, deadline=deadline)
            except Exception as error:
                note_problem('waiting issues ' + type(error).__name__)
            try:
                self.limit_menu_watch(native, watch, save, letter, now, quiet, deadline=deadline)
            except Exception as error:
                note_problem('limit menu ' + type(error).__name__)
            try:
                self.refusal_and_blocked_seat_watch(native, watch, save, letter, now, quiet, deadline=deadline)
            except Exception as error:
                note_problem('refusal/seat watch ' + type(error).__name__)
        send_owed()
        if skipped:
            print(f'om-monitor: Watch left {len(skipped)} owed mail(s) for the next round, '
                  f'{deadline - time.monotonic():.0f} s left', file=sys.stderr)
        return dict(done, waiting=sum(r['state'] == 'waiting' for r in rows.values()),
                    sending=sum(r['state'] == 'sending' for r in rows.values()))

    @staticmethod
    def _in_monitor_service() -> bool:
        if os.geteuid() != 0:
            return False
        try:
            cgroup = pathlib.Path('/proc/self/cgroup').read_text(encoding='utf-8', errors='replace').splitlines()
        except OSError:
            return False
        return '0::/system.slice/om-monitor.service' in cgroup

    def _standstill_items(self, project, repo, jobs, logs, github, panes, conn, cards, now, seen, *, github_error=None,
                          open_cut_red=None, cut_release_updates=None):
        import om_pod_reads as pod
        from om_release_waits import bound_run_panes
        from om_telegram_relay import format_china_time

        aliases = {repo, f'{c.OWNER}/{project}'}
        aliases.update(pod.key(r) for r in list(aliases))
        rows = [row for row in jobs if row.repository in aliases]
        records = {(name, run): info for r, name, run, *info in logs['jobs'] if r in aliases}
        if (aliases.intersection(logs['problems']) or any(r.problem or r.waits is None
                or records.get((r.objective, r.run), (True,))[0] for r in rows)):
            return {}, 'Pod logs or waits'
        owned, owned_part_issues, errors, by_head, commits = set(), set(), set(), {}, {}
        pr_heads = set()
        items = {}
        if github is None:
            errors.add(github_error.message() if github_error is not None else 'GitHub search')
        else:
            github, branch, commits, *rest = github
            commits = dict(commits)
            pr_heads = set(rest[0]) if rest else set()
            if branch:
                target, name = branch['target'], branch['name']
                suites = target['checkSuites']
                if len(suites['nodes']) != suites['totalCount']:
                    errors.add('GitHub default branch')
                    if open_cut_red:
                        items['red:' + open_cut_red['oid']] = open_cut_red['text']
                        if now - open_cut_red['at'] >= 3600:
                            items['list:red:' + open_cut_red['oid']] = open_cut_red['text']
                else:
                    runs = [r for r in suites['nodes'] if (r['branch'] or {}).get('name') == name
                            and r['checkRuns']['totalCount'] > 0]
                    finished = [r for r in runs if r['status'] == 'COMPLETED']
                    running_keys = {((r.get('workflowRun') or {}).get('workflow') or r.get('app') or r)['id']
                                    for r in runs if r['status'] != 'COMPLETED'}
                    latest = {}
                    for suite in sorted(finished, key=_ci_updated_at):
                        workflow = (suite.get('workflowRun') or {}).get('workflow')
                        latest[(workflow or suite.get('app') or suite)['id']] = suite
                    failures = [s for s in latest.values() if s['conclusion'] in ('FAILURE', 'TIMED_OUT')]
                    if failures:
                        key, at = 'red:' + target['oid'], min(map(_ci_updated_at, failures))
                        pr = next((p['number'] for p in target['associatedPullRequests']['nodes']
                                   if (p['mergeCommit'] or {}).get('oid') == target['oid']), None)
                        details = _format_failure_details(failures, running_keys, repo)
                        text = (f'{name} is red since {format_china_time(at, now)}'
                                + (f', after PR {pr} was merged' if pr else '')
                                + (f' — {details}' if details else ''))
                        items[key] = text
                        if now - at >= 3600 and len(runs) == len(finished):
                            items['list:' + key] = text
                    new_cut, cut_item, cut_escalate = _eval_cut_release_history(
                        target, name, repo, now, open_cut_red,
                        head_red_text=items.get('red:' + target['oid']))
                    if cut_release_updates is not None:
                        cut_release_updates[project] = new_cut
                    if cut_item:
                        items.setdefault(cut_item[0], cut_item[1])
                        if cut_escalate:
                            items.setdefault('list:' + cut_item[0], cut_item[1])
        for item in (github or {}).values():
            if item['__typename'] == 'PullRequest' and 'commits' in item:
                commit_obj = item['commits']['nodes'][0]['commit']
                commits[item['headRefOid']] = commit_obj
                if commit_obj is None:
                    pr_heads.add(item['headRefOid'])
        for oid in pr_heads:
            if oid not in commits:
                errors.add('GitHub head')
        for oid, commit in commits.items():
            if commit is None:
                if oid in pr_heads:  # Between-reads missing object or unreachable fork PR head is unknown, never no checks.
                    errors.add('GitHub head')
                    by_head[oid] = None
                else:  # An error-free lookup of an unpushed local head has no hosted checks.
                    by_head[oid] = []
                continue
            if commit['oid'] != oid:
                errors.add('GitHub head')
                continue
            rollup = commit['statusCheckRollup']
            contexts = rollup['contexts'] if rollup else {'nodes': [], 'totalCount': 0}
            checks = contexts['nodes']
            if len(checks) != contexts['totalCount']:
                errors.add('GitHub checks')
                checks = None
            elif (rollup and rollup['state'] in ('PENDING', 'EXPECTED')) or any(
                    c.get('status') != 'COMPLETED' and c.get('state') not in ('SUCCESS', 'ERROR', 'FAILURE')
                    for c in checks):
                checks = None
            by_head[oid] = None if checks is None else sorted(
                (c['id'], c.get('completedAt') or c.get('createdAt')) for c in checks)
        # A PR can precede its Pod number. Infer it only for one unique local branch in both directions.
        branches = {}
        for n, pr in (github or {}).items():
            if (pr.get('headRepository') or {}).get('nameWithOwner') in aliases:
                branches.setdefault(pr['headRefName'], []).append(n)
        for i, row in enumerate(rows):
            links = branches.get(row.branch, ())
            if not row.pr and len(links) == 1 and sum(r.branch == row.branch for r in rows) == 1:
                rows[i] = dataclasses.replace(row, pr=links[0])
        prefix = f'standstill:{project}:item:'
        seen_loops = {k[len(prefix):] for k in seen if k.startswith(prefix + 'loop:')}
        held, people = _held_work(rows, records, cards, now, repo, aliases, seen_loops=seen_loops)
        items.update(held)
        for row in rows:
            _, issue, head, accepted, last = records[row.objective, row.run]
            owned.update((row.pr, issue))
            if match := _ISSUE_PART_OBJECTIVE.match(row.objective):
                owned_part_issues.add(int(match.group(1)))
            if now - last < 3600 or row.objective in people:
                continue
            if row.run:
                running = {r[0] for r in conn.execute("""SELECT d.id FROM dispatch_contexts d
                    JOIN worker_dispatches w ON w.dispatch_id=d.id WHERE d.run_id=? AND w.state='running'""", (row.run,))}
                # Unknown assignments conservatively cover the Run. Proven siblings cover only their own job.
                siblings = {d for r in jobs if r.run == row.run and r.objective != row.objective
                            for _, _, d in r.unaccepted}
                if running - siblings or running.intersection(d for _, _, d in row.unaccepted):
                    continue
            if row.branch and not head:
                errors.add('Git head')
                continue
            checks = by_head.get(head) if head else []
            if checks is None:
                continue
            job = st.digest([row.objective, row.opened, accepted, row.events])[7:39]
            base = f'list:quiet:{job}:'
            key = base + st.digest([head, checks])[7:39]
            # Sharing is not progress. Reuse this job's existing receipt while the head is ambiguous.
            if sum(r.worktree == row.worktree for r in jobs) > 1:
                prefix = f'standstill:{project}:item:'
                key = next((k[len(prefix):] for k in seen if k.startswith(prefix + base)), key)
            waits = ', '.join(f'{w.type}:{w.value}' for w in row.waits) or 'no recorded wait'
            items[key] = f'{row.objective} · last Pod record {format_china_time(last, now)} · {waits}'

        live = {t['handle']: t['worktreePath'] for t in panes[1] if t.get('executionHostId') == 'local'}
        active = {row.run for row in jobs}
        standing_seats = {str(c.HOME / 'worktrees' / project / role) for role in ('lead', 'director')}
        holders = {run: live[h] for run, h in conn.execute('SELECT id, coordinator_handle FROM runs WHERE legacy=0')
                   if h in live and run not in active and self._valid_project_worktree(live[h], project)
                   and live[h] not in standing_seats}
        closed = {(run, holders[run]): name for (name, run), (ended, *_, last) in records.items()
                  if ended and run in holders and now - last >= 600}
        for seat in bound_run_panes(closed, *panes, conn):
            items['list:' + st.digest([seat[0], closed[seat]])] = f'Finished, still open — {closed[seat]}'
        for number, item in (github or {}).items():
            if number in owned:
                continue
            if item['__typename'] == 'PullRequest':
                checks = by_head.get(item['headRefOid'])
                if checks is not None:
                    key = 'pr:' if checks else 'list:pr:'
                    items[key + str(number) + ':' + item['headRefOid']] = f"Nobody on it — PR #{number}"
            else:
                if number in owned_part_issues:
                    continue
                labels = item['labels']
                names = {label['name'] for label in labels['nodes']}
                if len(names) != labels['totalCount']:
                    errors.add('GitHub labels')
                    continue
                if not any(n.startswith(('wait:', 'on-hold:')) for n in names) and not (rows and 'priority:later' in names):
                    items[f'list:issue:{number}'] = f'Nobody on it — issue #{number}'
        return items, ', '.join(sorted(errors))

    def _standstill_read(self, native, now, deadline, seen, only=None, *, retried=None, search_failures=None,
                         search_ok=None, retired_projects=None, cut_release_red=None, cut_release_updates=None):
        from om_core import _open_orca_db_ro
        from om_hermes_broker import canonical_origin_repository
        from om_owner_requests import Requests, effective_state
        from om_pod_reads import SLUG, key as pod_key
        from om_release_waits import bound_run_panes
        from om_roles_thin import RUN, RoleRecords, _exact_role_pane, placement

        inventory = RoleRecords(self.store).inspect_rows()
        roles = inventory['rows']
        leads = {}
        retired = set()
        for role in roles:
            run, project = role.get('run'), role.get('project')
            if (role['role'] == 'lead' and role['state'] == 'parked'
                    and not any(role.get(k) for k in ('pending', 'retire_close', 'session_conflict'))
                    and not any(e.get('project') == project for e in inventory['errors'])
                    and role.get('worktree') == placement('lead', project)['worktree']):
                leads[project] = role
            if (role['role'] == 'lead' and role['state'] == 'retired'
                    and not any(role.get(k) for k in ('pending', 'retire_close', 'session_conflict'))
                    and not any(e.get('project') in (None, project) for e in inventory['errors'])
                    and role.get('worktree') == placement('lead', project)['worktree']):
                retired.add(project)
            if (role['role'] == 'lead' and role['state'] == 'running'
                    and not any(role.get(k) for k in ('pending', 'exit_proof', 'retire_close', 'session_conflict'))
                    and isinstance(run, str) and RUN.fullmatch(run)
                    and sum(other.get('run') == run for other in roles) == 1
                    and SLUG.fullmatch(f'{c.OWNER}/{project}')
                    and role.get('worktree') == placement('lead', project)['worktree']):
                leads[project] = role
        known = {k.split(':')[1] for k in seen if k.startswith('standstill:') and k.endswith((':complete', ':since'))}
        known.update(e['project'] for e in inventory['errors'] if e.get('project'))
        known.update(r['project'] for r in roles if r['role'] == 'lead' and r['state'] == 'running')
        known.update(r['project'] for r in roles
                     if r['role'] == 'lead' and r['state'] == 'retired' and r['project'] not in retired)
        if only is not None:
            leads = {p: lead for p, lead in leads.items() if p in only}
            retired = {p for p in retired if p in only}
            known = {p for p in known if p in only}
        result = {p: (None, {}, 'missing lead') for p in known - leads.keys() - retired}
        proved, checked_retired = set(), set()
        source = 'Orca'
        try:
            if leads:
                panes = self._watch_pane_inventory(native)
                with contextlib.closing(_open_orca_db_ro(_default_orca_db())) as conn:
                    running = {p: r for p, r in leads.items() if r['state'] == 'running'}
                    seats = bound_run_panes([(r['run'], r['worktree']) for r in running.values()], *panes, conn)
                    proved = {p for p, r in running.items() if _exact_role_pane(
                        seats.get((r['run'], r['worktree']), (None,))[0], r)}
                    handles = {t['handle'] for t in panes[1] if t.get('executionHostId') == 'local'}
                    live_runs = [run for run, h in conn.execute(
                        'SELECT id, coordinator_handle FROM runs WHERE legacy=0') if h in handles]
            source = 'time budget'
            if deadline is not None and deadline - time.monotonic() < 50:
                raise TimeoutError
            source = 'Pod'
            jobs = native.pod_objectives(timeout=POD_LIST_S)
            for project in sorted(retired):
                own = {f'{c.OWNER}/{project}'}
                repo = canonical_origin_repository(project)
                if repo:
                    own.add(repo)
                own.update(pod_key(slug) for slug in list(own))
                if any(row.repository in own or pod_key(row.repository) in own for row in jobs):
                    result[project] = None, {}, 'missing lead'
                elif retired_projects is not None:
                    retired_projects.add(project)
                checked_retired.add(project)
            # A Pod repository name alone does not prove a local project (origins can be renamed).
            if only is None:
                for slug in {row.repository for row in jobs} - {f'{c.OWNER}/{p}' for p in known | retired}:
                    if (project := _resolve_wake_project(slug)) and project not in leads and project not in retired:
                        result[project] = None, {}, 'missing lead'
            if not leads:
                return result
            logs = _watch_standstill_logs(native, deadline=deadline, live_runs=live_runs)
            if not logs['ok']:
                source += ' ' + logs['code']
                raise ValueError
            source = 'owner cards'
            epoch = self.store.state()['epoch']
            cards = [card for card in Requests(self.store).rows() if card.get('epoch') == epoch
                     and card.get('kind') in ('question', 'decision') and effective_state(card, now) == 'open' and isinstance(card.get('source'), dict)]
            source = 'Orca'
            with contextlib.closing(_open_orca_db_ro(_default_orca_db())) as conn:
                for project, lead in leads.items():
                    run = '' if lead['state'] == 'parked' else lead['run']
                    if run and project not in proved:
                        result[project] = None, {}, 'lead binding'
                        continue
                    try:
                        source = 'time budget'
                        if deadline is not None and deadline - time.monotonic() < 10:
                            raise TimeoutError
                        source = 'repository origin'
                        repo = canonical_origin_repository(project)
                        if not repo or not SLUG.fullmatch(repo):
                            raise ValueError
                        github_error = None
                        try:
                            from om_pod_reads import key
                            own = {repo, f'{c.OWNER}/{project}'}
                            own.update(key(slug) for slug in list(own))
                            project_rows = [row for row in jobs if row.repository in own]
                            if not run and not project_rows and not own.intersection(logs['problems']):
                                result[project] = run, {}, None
                                continue
                            owned_prs = {row.pr for row in project_rows if row.pr}
                            owned_branches = {
                                row.branch for row in project_rows
                                if not row.pr and row.branch and sum(r.branch == row.branch for r in project_rows) == 1
                            }
                            heads = {head for slug, _, _, closed, _, head, _, last in logs['jobs']
                                     if slug in own and not closed and head and now - last >= 3600}
                            github = _open_work(
                                native, repo, heads,
                                owned_prs=owned_prs, owned_branches=owned_branches, aliases=own,
                                deadline=deadline, retried=retried,
                            )
                        except _GitHubSearchError as err:
                            github = None
                            github_error = err
                        except Exception:
                            github = None
                            github_error = _GitHubSearchError('refused', 0.0, tries=1)
                        if search_failures is not None:
                            if github_error is not None:
                                search_failures[project] = github_error.state_record(now)
                            else:
                                search_failures.pop(project, None)
                        if search_ok is not None and github_error is None:
                            search_ok.add(project)
                        source = 'Pod, Orca or GitHub'
                        items, error = self._standstill_items(
                            project, repo, jobs, logs, github, panes, conn, cards, now, seen,
                            github_error=github_error,
                            open_cut_red=(cut_release_red or {}).get(project),
                            cut_release_updates=cut_release_updates,
                        )
                        if deadline is not None and time.monotonic() >= deadline:
                            items, error = {}, 'time budget'
                        if not run:
                            items = {k: v for k, v in items.items() if k.startswith(('list:quiet:', 'loop:', 'held:'))}
                        result[project] = run, items, error
                    except Exception:
                        result[project] = run, {}, source
        except Exception:
            for project, lead in leads.items():
                result.setdefault(project, (lead['run'] if project in proved else None, {}, source))
            for project in (retired - checked_retired) & known:
                result.setdefault(project, (None, {}, source))
        return result

    def standstill_watch(self, native, watch, save, letter, now, gone, done, *, deadline):
        """Only a confirmed receipt advances the hourly list or settles a health notice."""
        from om_telegram_relay import format_china_time

        seen = watch['seen']
        try:
            director = self.answer_alert_target()
        except (OSError, ValueError, st.StoreError):
            director = None

        def notices(project, reading):
            lead, items, problem = reading
            prefix = 'standstill:' + project + ':'
            last = seen.get(prefix + 'complete')
            failed = problem and now - (last or seen.get(prefix + 'since', now)) >= 3600
            for role, target in (('lead', lead), ('director', director and director[4:])):
                # Keep the same item group across parking. Only the address changes.
                delegated = role == 'lead' and lead == ''
                if delegated:
                    target = director and director[4:]
                if not target:
                    continue
                key = prefix + role
                lines, marks = [], []
                failure, recovery = key + ':failure', key + ':recovery'
                notified = seen.get(failure, 0) > seen.get(recovery, 0)
                if not delegated and failed and not notified:
                    detail = problem if ':' in problem else f'{problem} unknown'
                    lines.append(f"Check failed — {detail}. Last complete check "
                                 + (format_china_time(last, now) if last else 'unavailable'))
                    marks.append(failure)
                elif not delegated and not problem and notified:
                    lines.append('Check recovered at ' + format_china_time(now, now))
                    marks.append(recovery)
                if role == 'lead':
                    hourly = prefix + 'hourly'
                    for identity, text in sorted(items.items(), key=lambda pair: pair[0].startswith('list:')):
                        mark = prefix + 'item:' + identity
                        if mark in seen:
                            continue
                        if identity.startswith('list:'):
                            if identity.startswith('list:red:') and prefix + 'item:' + identity[5:] not in seen:
                                continue
                            if now - seen.get(hourly, 0) < 3600:
                                continue
                            if hourly not in marks:
                                marks.append(hourly)
                        lines.append(_truncate_utf8(text, 1024))
                        marks.append(mark)
                        if sum(len(line.encode()) for line in lines) >= 12000:
                            break
                    if lines and problem and (not failed or notified):
                        lines.append('Unknown — ' + problem)
                if lines:
                    yield key, (target, marks, '\n'.join(lines))

        retried = set()
        search_failures = {}
        search_ok = set()
        retired_projects = set()
        cut_release_updates = {}
        readings = self._standstill_read(native, now, deadline, seen, retried=retried,
                                         search_failures=search_failures, search_ok=search_ok,
                                         retired_projects=retired_projects,
                                         cut_release_red=watch.get('cut_release_red', {}),
                                         cut_release_updates=cut_release_updates)
        pending = [key for key in watch['rows'] if key.startswith('standstill:')]
        affected = {p for p, r in readings.items() if dict(notices(p, r))}
        affected.update(k.split(':')[1] for k in pending)
        if affected:
            fresh_failures = {}
            fresh_ok = set()
            fresh_retired = set()
            fresh_cut = {}
            fresh = self._standstill_read(native, now, deadline, seen, only=affected, retried=retried,
                                          search_failures=fresh_failures, search_ok=fresh_ok,
                                          retired_projects=fresh_retired,
                                          cut_release_red=watch.get('cut_release_red', {}),
                                          cut_release_updates=fresh_cut)
            if director:
                try:
                    director = director if director == self.answer_alert_target() else None
                except (ValueError, OSError, st.StoreError):
                    director = None
            for p in list(affected & readings.keys()):
                if p in fresh_retired:
                    readings.pop(p, None)
                    search_failures.pop(p, None)
                    search_ok.discard(p)
                    cut_release_updates.pop(p, None)
                    retired_projects.add(p)
                    continue
                if p in fresh_cut:
                    cut_release_updates[p] = fresh_cut[p]
                lead, items, prev_problem = readings[p]
                current_lead, current, problem = fresh.get(p, (None, {}, 'lead binding'))
                if p in fresh_failures:
                    rec = dict(fresh_failures[p])
                    prev = search_failures.get(p)
                    if prev and prev['kind'] == rec['kind'] and prev['tries'] > rec['tries']:
                        old_msg = _GitHubSearchError(rec['kind'], rec['seconds'], tries=rec['tries']).message()
                        rec['tries'] = prev['tries']
                        new_msg = _GitHubSearchError(rec['kind'], rec['seconds'], tries=rec['tries']).message()
                        if problem:
                            problem = problem.replace(old_msg, new_msg)
                    search_failures[p] = rec
                    search_ok.discard(p)
                elif p in fresh_ok:
                    search_failures.pop(p, None)
                    search_ok.add(p)
                elif p in search_failures and problem == 'time budget' and prev_problem:
                    # The reread stopped before reaching GitHub; keep pass 1's specific GitHub diagnostic.
                    problem = prev_problem
                # The reread determines health. Only a lead proved on both reads may receive mail.
                target = lead if current_lead == lead else None
                readings[p] = target, {k: v for k, v in current.items() if k in items}, problem
            for p in list(retired_projects & affected):
                if p not in fresh_retired:
                    retired_projects.discard(p)
                    if p in fresh_failures:
                        search_failures[p] = dict(fresh_failures[p])
                        search_ok.discard(p)
                    elif p in fresh_ok:
                        search_failures.pop(p, None)
                        search_ok.add(p)
                    if p in fresh:
                        readings[p] = None, {}, fresh[p][2]
        for project in sorted(retired_projects):
            prefix = 'standstill:' + project + ':'
            for key in [k for k in watch['seen'] if k.startswith(prefix)]:
                save('seen', key)
            for key in [k for k in watch['rows'] if k.startswith(prefix)]:
                save('rows', key)
            if project in watch.get('standstill_search', {}):
                save('standstill_search', project)
            if project in watch.get('cut_release_red', {}):
                save('cut_release_red', project)
        if retired_projects:
            pending = [key for key in pending if key.split(':')[1] not in retired_projects]
        for project, (_, _, problem) in readings.items():
            prefix = 'standstill:' + project + ':'
            if not problem:
                save('seen', prefix + 'complete', now)
            elif prefix + 'since' not in seen:
                save('seen', prefix + 'since', now)
            if project in search_failures:
                save('standstill_search', project, search_failures[project])
            elif project in search_ok and project in watch.get('standstill_search', {}):
                save('standstill_search', project)
            if project in cut_release_updates:
                updated_cut = cut_release_updates[project]
                if updated_cut is None and project in watch.get('cut_release_red', {}):
                    save('cut_release_red', project)
                elif updated_cut is not None and updated_cut != watch.get('cut_release_red', {}).get(project):
                    save('cut_release_red', project, updated_cut)
        desired = {k: v for p, r in readings.items() for k, v in notices(p, r)}
        for key in sorted(set(pending) | desired.keys(), reverse=True):
            row = watch['rows'].get(key)
            target, marks, body = desired.get(key, (None, [], ''))
            if row and row.get('send') and 'checked' not in row:
                row = dict(row, checked=now)
                save('rows', key, row)
            expired = row and row.get('send') and now - row['checked'] >= 86400
            if row and (expired or row['to'] != 'run:' + str(target) or row.get('standstill_marks') != marks
                        or row['body'] != body or gone(row)):
                receipt = self.watch_mail(native, key, copy.deepcopy(row), save, True, gone, deadline=deadline)
                if receipt is None and expired:
                    save('rows', key)  # After one day prefer a possible repeat to permanent silence.
                elif receipt is not False:
                    continue
                row = None
            if target:
                if not row:
                    row = dict(letter(target, 'Standstill · ' + key.split(':')[1], body),
                               mark=key, standstill_marks=marks, wake=True)
                    save('rows', key, row)
                sent = self.watch_mail(native, key, copy.deepcopy(row), save, False, gone, deadline=deadline)
                if sent is not None:
                    done['mailed' if sent else 'dropped'] += 1

    def limit_menu_watch(self, native, watch, save, letter, now, quiet, *, deadline=None):
        """After a reset, close Claude's limit menu with one Escape and wake the seat (#1304).

        An Escape stops a working Claude and another key could choose an option that costs money. So only a proven seat
        gets it, once per stop, when its tab is quiet and its screen, read directly before, ends in exactly this menu.
        """
        import om_coordinator_launch as launch
        import om_quota_handoff as qh
        from om_admin_fam_pod import bound_runs
        from om_orca_maintenance import _pages

        def has_time():
            return deadline is None or deadline - time.monotonic() >= 60

        def ask(*words):
            reply = native.orca(*words, timeout=5, bounded_read=True) if has_time() else {}
            same = reply.get('ok') is True and (reply.get('_meta') or {}).get('runtimeId') == runtime
            return reply if same else {'ok': False, 'code': 'unread', 'message': 'not read'}

        def list_page(*words):
            """The Run list and the active workers, each read once for all tabs of this pass."""
            if words not in pages:
                pages[words] = ask(*words)
            return pages[words]

        def seat_address(handle):
            """The one Run this tab holds, else its running worker. Any other tab is no seat: nobody types there."""
            held = bound_runs(native, handle, read=list_page)
            if held.get('ok') is not True or len(held['runs']) > 1:
                return None
            if held['runs']:
                return None if held['runs'][0] in quiet else 'run:' + held['runs'][0]
            rows, _ = _pages(list_page, ('orchestration', 'worker-list', '--environment', 'local', '--terminal-state',
                                         'active'), 'workers', limit=100, pages=5)
            jobs = [row['dispatchId'] for row in rows or () if row.get('agentTerminalHandle') == handle]
            return 'dispatch:' + jobs[0] if len(jobs) == 1 else None

        def screen_now(term):
            """Whether the tab shows the menu (None: unread) and when it last printed, both read now."""
            at = ('--environment', 'local', '--terminal', term['handle'])
            shown = (ask('terminal', 'show', *at).get('result') or {}).get('terminal') or {}
            text = launch._parse_terminal_screen_reply(
                ask('terminal', 'read', *at, '--screen', '--limit', '2000').get('result'), term['handle'])
            if text is None or shown.get('incarnationId') != term.get('incarnationId'):
                return None, None
            return qh.claude_limit_menu(text), shown.get('lastOutputAt')

        def remember():
            watch_change(self.store, lambda w: w.update(limit_menus=copy.deepcopy(stops)), now)
            watch['limit_menus'] = copy.deepcopy(stops)

        pages, runtime = {}, None
        panes = native.orca('terminal', 'list', '--environment', 'local', '--limit', '1000', timeout=5, bounded_read=True)
        runtime = (panes.get('_meta') or {}).get('runtimeId')
        terms = (panes.get('result') or {}).get('terminals') if panes.get('ok') is True and runtime else None
        if not isinstance(terms, list):
            return
        tabs = {f"{term['handle']}:{term.get('incarnationId')}": term for term in terms}
        menus = {slot: term for slot, term in tabs.items()
                 if term.get('agentIdentity') == 'claude' and term.get('executionHostId') == 'local'
                 and term.get('connected') is True and term.get('orphaned') is not True
                 and qh.CLAUDE_LIMIT_MENU_LINE in str(term.get('preview'))}
        before = watch.get('limit_menus') or {}
        # A menu that is gone was closed, also by a pass that stopped right after its key.
        stops = {slot: dict(stop, closed=stop['closed'] or slot not in menus) for slot, stop in before.items() if slot in tabs}
        if stops != before:
            remember()
        claude = (((self.load().get('quota_handoff_last') if menus else None) or {}).get('assessments') or {}).get('claude')
        read_at = (claude or {}).get('observed_at')
        if not qh.claude_has_quota(claude) or type(read_at) not in (int, float) or not 0 <= now - read_at <= 600:
            return
        for slot, term in menus.items():
            handle, last, stop = term['handle'], term.get('lastOutputAt'), stops.get(slot)
            if stop and not stop['closed']:             # Its one key is spent.
                key, lead = 'limit-menu:' + st.digest([slot, stop['at'], 'open'])[7:39], self._dev_os_lead_run()
                to = 'run:' + str(lead) if lead and seat_address(handle) != 'run:' + lead else self.answer_alert_target()
                if to and key not in watch['rows'] and key not in watch['seen']:
                    save('rows', key, dict(letter('', 'limit menu still open', (
                        f'Tab {handle} ({term.get("worktreePath")}) still shows the menu of the reached Claude limit after '
                        'one Escape. Watch sends no second key.')), to=to, mark=key, wake=True))
                continue
            # A reading from before the stop still says there is quota left. Only a later one proves the reset.
            if type(last) is not int or last >= read_at * 1000 or now * 1000 - last < launch.QUOTA_PANE_QUIET_MS:
                continue
            to = seat_address(handle)
            if to is None or not has_time():
                continue
            # Mail and claim stand before the key: a pass that stops here neither forgets the seat nor sends a second key.
            key = 'limit-menu:' + st.digest([slot, last])[7:39]
            save('rows', key, dict(letter('', 'the Claude limit is healthy again, please continue', (
                'Your tab stood on the menu of the reached Claude limit. Watch closes it and chooses no option. Go on.')),
                to=to, mark=key, wake=True))
            stops[slot] = {'at': now, 'closed': False}
            remember()
            if screen_now(term) != (True, last):
                save('rows', key)
                stops.pop(slot) if stop is None else stops.update({slot: stop})
                remember()
                continue
            native.orca('terminal', 'send', '--environment', 'local', '--terminal', handle, '--text', '\x1b',
                        write=True, timeout=10)
            time.sleep(LIMIT_MENU_SETTLE_SECONDS)
            if screen_now(term)[0] is False:
                stops[slot]['closed'] = True
                remember()

    def refusal_and_blocked_seat_watch(self, native, watch, save, letter, now, quiet, *, deadline=None):
        """Wake leads on survey/modal-blocked seats (#1124)."""
        import om_coordinator_launch as launch
        import om_pod_reads as pod_reads
        from om_admin_fam_pod import pod_state_env
        from om_hermes_broker import pod_command
        from om_roles_thin import RUN, RecordError, RoleRecords

        def has_budget():
            return not (deadline and deadline - time.monotonic() < 55)

        if not has_budget():
            return

        panes = native.orca('terminal', 'list', '--environment', 'local', '--limit', '1000',
                            timeout=5, bounded_read=True)
        runtime = (panes.get('_meta') or {}).get('runtimeId') if isinstance(panes, dict) else None
        raw_terms = ((panes.get('result') or {}).get('terminals')
                     if isinstance(panes, dict) and panes.get('ok') is True else None)
        if not isinstance(runtime, str) or not runtime or not isinstance(raw_terms, list):
            return
        live_terms: dict[str, dict] = {}
        for term in raw_terms:
            if (isinstance(term, dict)
                    and isinstance(term.get('handle'), str) and term['handle']
                    and term.get('executionHostId') in (None, 'local')
                    and term.get('connected') is True
                    and term.get('orphaned') is not True):
                live_terms[term['handle']] = term
        if not live_terms:
            return

        screen_cache: dict[str, str | None] = {}

        def read_screen(handle: str, budget: list[int], budget_check=has_budget) -> str | None:
            if handle in screen_cache:
                return screen_cache[handle]
            if budget[0] <= 0 or not budget_check():
                return None
            budget[0] -= 1
            reply = native.orca('terminal', 'read', '--environment', 'local',
                                '--terminal', handle, '--screen', '--limit', '2000',
                                timeout=5, bounded_read=True)
            if (not isinstance(reply, dict) or reply.get('ok') is not True
                    or (reply.get('_meta') or {}).get('runtimeId') != runtime):
                screen_cache[handle] = None
                return None
            text = launch._parse_terminal_screen_reply(reply.get('result'), handle)
            screen_cache[handle] = text
            return text

        objectives: list[dict] = []
        if has_budget():
            try:
                rc, raw, _ = native.call(
                    pod_command('status', '--all', '--json'), timeout=15, bounded_read=True,
                    env_extra=pod_state_env(home=c.HOME),
                )
                if rc == 0 and isinstance(raw, bytes) and raw and len(raw) <= pod_reads.LIMIT:
                    payload = pod_reads.loads(raw, parse_int=pod_reads._bounded_int)
                    if (isinstance(payload, dict)
                            and ('schema' not in payload or payload.get('schema') == pod_reads.SCHEMA)
                            and isinstance(payload.get('objectives'), list)):
                        objectives = [row for row in payload['objectives'] if isinstance(row, dict)]
            except Exception:
                objectives = []

        raw_cursor = watch.get('pane_cursor') if isinstance(watch.get('pane_cursor'), dict) else {}
        seat_cursor = raw_cursor.get('seat') if type(raw_cursor.get('seat')) is int and raw_cursor['seat'] >= 0 else 0
        coord_cursor = raw_cursor.get('coord') if type(raw_cursor.get('coord')) is int and raw_cursor['coord'] >= 0 else 0

        # Seats held by an agent feedback survey or modal prompt wake their lead once per episode.
        try:
            role_rows = RoleRecords(self.store).rows()
        except (RecordError, OSError, ValueError, st.StoreError):
            role_rows = []
        lead_by_project: dict[str, str] = {}
        director_run: str | None = None
        for rrow in role_rows:
            if (not isinstance(rrow, dict) or rrow.get('state') != 'running'
                    or rrow.get('pending') or rrow.get('exit_proof')):
                continue
            rrun = rrow.get('run')
            if not isinstance(rrun, str) or not RUN.fullmatch(rrun):
                continue
            if rrow.get('role') == 'director':
                director_run = rrun
            elif rrow.get('role') == 'lead' and isinstance(rrow.get('project'), str) and rrow['project']:
                lead_by_project[rrow['project']] = rrun

        seat_by_handle: dict[str, tuple[str, str | None, str, str]] = {}
        for rrow in role_rows:
            if not isinstance(rrow, dict) or rrow.get('state') != 'running':
                continue
            handle = rrow.get('terminal')
            if not isinstance(handle, str) or handle not in live_terms or handle in seat_by_handle:
                continue
            rname = str(rrow.get('role') or 'seat')
            project = rrow.get('project') if isinstance(rrow.get('project'), str) and rrow['project'] else None
            seat_run = rrow.get('run') if isinstance(rrow.get('run'), str) else None
            target_lead = lead_by_project.get('os') if rname == 'director' else director_run
            if not target_lead or target_lead in quiet or target_lead == seat_run:
                continue
            label = f'{rname} ({project})' if rname == 'lead' and project else rname
            seat_by_handle[handle] = (label, seat_run, handle, target_lead)

        seat_budget = [WATCH_MAX_PANE_READS]
        coord_candidates: list[tuple[str, str, str | None, str]] = []
        for obj in objectives:
            obj_id = obj.get('objective')
            obj_run = obj.get('run')
            if not isinstance(obj_id, str) or not obj_id or not isinstance(obj_run, str) or not RUN.fullmatch(obj_run):
                continue
            repo = obj.get('repository')
            project = repo.rsplit('/', 1)[-1] if isinstance(repo, str) and '/' in repo else None
            target_lead = (lead_by_project.get(project) if project else None) or director_run or lead_by_project.get('os')
            if not target_lead or target_lead in quiet or target_lead == obj_run:
                continue
            coord_candidates.append((obj_id, obj_run, project, target_lead))
        coord_candidates.sort(key=lambda row: (row[0], row[1]))

        coord_discover_limit = max(1, seat_budget[0] - len(seat_by_handle))
        coord_deadline = None
        if deadline is not None:
            remaining = deadline - time.monotonic() - 55
            if remaining > 0:
                coord_deadline = time.monotonic() + remaining / 2

        def has_coord_budget():
            if not has_budget():
                return False
            return coord_deadline is None or time.monotonic() < coord_deadline

        next_coord_cursor = 0
        if coord_candidates:
            start_c = coord_cursor % len(coord_candidates)
            ordered_coords = coord_candidates[start_c:] + coord_candidates[:start_c]
            discovered_coords = 0
            for obj_id, obj_run, project, target_lead in ordered_coords:
                if discovered_coords >= coord_discover_limit or not has_coord_budget():
                    break
                discovered_coords += 1
                shown = native.orca('orchestration', 'run-show', '--environment', 'local',
                                    '--id', obj_run, '--full', timeout=5, bounded_read=True)
                if (not isinstance(shown, dict) or shown.get('ok') is not True
                        or (shown.get('_meta') or {}).get('runtimeId') != runtime):
                    continue
                run_doc = (shown.get('result') or {}).get('run') if isinstance(shown.get('result'), dict) else None
                handle = run_doc.get('coordinator_handle') if isinstance(run_doc, dict) else None
                if not isinstance(handle, str) or handle not in live_terms or handle in seat_by_handle:
                    continue
                label = f'coordinator {obj_id} ({project})' if project else f'coordinator {obj_id}'
                seat_by_handle[handle] = (label, obj_run, handle, target_lead)
            next_coord_cursor = (start_c + discovered_coords) % len(coord_candidates)

        seat_candidates = sorted(seat_by_handle.values(), key=lambda row: (row[2], row[0]))
        raw_eps = watch.get('blocked_seat_episodes') if isinstance(watch.get('blocked_seat_episodes'), dict) else {}
        episodes: dict[str, dict] = {
            slot: dict(entry)
            for slot, entry in raw_eps.items()
            if (isinstance(slot, str) and isinstance(entry, dict)
                and isinstance(entry.get('active'), bool)
                and type(entry.get('episode')) is int and entry['episode'] >= 0)
        }
        raw_seq = watch.get('blocked_seat_episode_seq')
        ep_seq = raw_seq if type(raw_seq) is int and raw_seq >= 0 else 0
        if episodes:
            ep_seq = max(ep_seq, max(entry['episode'] for entry in episodes.values()))
        episodes_changed = False
        next_seat_cursor = 0
        if seat_candidates:
            start_s = seat_cursor % len(seat_candidates)
            ordered_seats = seat_candidates[start_s:] + seat_candidates[:start_s]
            inspected_seats = 0
            for seat_label, seat_run, handle, target_lead in ordered_seats:
                if seat_budget[0] <= 0 or not has_budget():
                    break
                inspected_seats += 1
                screen_text = read_screen(handle, seat_budget)
                if screen_text is None:
                    continue
                incarnation = str(live_terms[handle].get('incarnationId') or '')
                slot = f'{handle}:{incarnation}'
                prev_ep = episodes.get(slot)
                prompt_text = extract_blocked_seat_prompt(screen_text)
                if prompt_text is None:
                    if prev_ep is not None and prev_ep.get('active') is True:
                        episodes[slot] = {
                            'active': False,
                            'episode': prev_ep['episode'],
                            'prompt_hash': str(prev_ep.get('prompt_hash') or ''),
                            'updated_at': float(now),
                        }
                        episodes_changed = True
                    continue
                p_hash = st.digest(prompt_text)[7:23]
                if prev_ep is None or prev_ep.get('active') is not True or prev_ep.get('prompt_hash') != p_hash:
                    while True:
                        ep_seq += 1
                        ep_num = ep_seq
                        key = 'seat-blocked:' + st.digest([target_lead, handle, incarnation, ep_num, prompt_text])[7:39]
                        _, dropped = _sweep_mail_marks(key, key)
                        if key not in watch['rows'] and key not in watch['seen'] and dropped not in watch['seen']:
                            break
                    episodes[slot] = {
                        'active': True,
                        'episode': ep_num,
                        'prompt_hash': p_hash,
                        'updated_at': float(now),
                    }
                    episodes_changed = True
                else:
                    ep_num = prev_ep['episode']
                    key = 'seat-blocked:' + st.digest([target_lead, handle, incarnation, ep_num, prompt_text])[7:39]
                    _, dropped = _sweep_mail_marks(key, key)
                    if key in watch['rows'] or key in watch['seen'] or dropped in watch['seen']:
                        continue
                ref = st.digest([key, target_lead])[7:19]
                subject = f'seat blocked by prompt ({seat_label})'
                body = (
                    f'Seat {seat_label} (run {seat_run or "unknown"}, pane {handle}) is held by an interactive '
                    f'prompt that blocks Orca mail delivery.\n'
                    f'Prompt text: {prompt_text}'
                )
                row = letter(target_lead, subject, body, ref=ref)
                row['mark'] = key
                row['wake'] = True
                save('rows', key, row)
            next_seat_cursor = (start_s + inspected_seats) % len(seat_candidates)

        new_cursor = {'seat': next_seat_cursor, 'coord': next_coord_cursor}
        if new_cursor != raw_cursor or episodes_changed or (ep_seq > 0 and ep_seq != raw_seq):
            if len(episodes) > WATCH_MAX_BLOCKED_SEAT_EPISODES:
                keep = sorted(episodes.items(), key=lambda item: float(item[1].get('updated_at', 0)), reverse=True)
                episodes = dict(keep[:WATCH_MAX_BLOCKED_SEAT_EPISODES])

            def _save_pane_state(w):
                w['pane_cursor'] = dict(new_cursor)
                if ep_seq > 0:
                    w['blocked_seat_episode_seq'] = ep_seq
                if episodes:
                    w['blocked_seat_episodes'] = copy.deepcopy(episodes)
                else:
                    w.pop('blocked_seat_episodes', None)

            watch_change(self.store, _save_pane_state, now)
            _save_pane_state(watch)

    def director_launch_watch(self, native, watch, save, letter, quiet):
        from om_roles_thin import RoleProblem, RoleRecords, director_launch_observation

        try:
            launch = director_launch_observation(RoleRecords(self.store), native)
        except RoleProblem:
            return  # An idle shell or unproved provider is not a proven incomplete launch.
        if launch is None:
            return
        process = st.digest(launch['process'])[7:39]
        for mark in list(watch['seen']):
            if (mark.startswith(('director-launch:', 'director-launch-dropped:'))
                    and mark.split(':')[1] != process):
                save('seen', mark)
        if not launch['missing']:
            return process, False
        body = ('The live Director Claude launch is missing ' + ' and '.join(launch['missing'])
                + '. Exit Claude normally and leave the shell open. In that pane, j3w1 runs this command.\n'
                + 'director_launch=$(sudo omctl tasks roles director relaunch-in-pane apply) '
                + '&& eval "$director_launch"')
        recipients = {'director': launch['run'], 'lead': self._dev_os_lead_run()}
        for role, run in recipients.items():
            if not run or run in quiet or (role == 'lead' and run == launch['run']):
                continue
            key = f'director-launch:{process}:{role}'
            _, dropped = _sweep_mail_marks(key, key)
            if key not in watch['rows'] and key not in watch['seen'] and dropped not in watch['seen']:
                ref = st.digest([key, run])[7:39]
                row = letter(run, 'Director launch settings missing', body, ref=ref)
                save('rows', key, dict(row, mark=key))
        return process, True

    def lead_mail_hook_watch(self, watch, save, letter, quiet, now=None, *, ratio_state=None):
        from om_lead_mail import hook_health, role_binding
        from om_roles_thin import RoleRecords

        ts = time.time() if now is None else now
        binding = role_binding(RoleRecords(self.store))
        launch = None
        if binding is not None and binding['provider_process']:
            run = binding['run']
            process = st.digest([run, binding['orca_runtime'], binding['terminal'], binding['provider_process']])[7:39]
            for mark in list(watch['seen']):
                if mark.startswith(('lead-mail-hook:', 'lead-mail-hook-dropped:')) and mark.split(':')[1] != process:
                    save('seen', mark)
            missing = binding['lead_mail_hook_missing'] is True
            if missing and run not in quiet:
                key = f'lead-mail-hook:{process}'
                _, dropped = _sweep_mail_marks(key, key)
                if key not in watch['rows'] and key not in watch['seen'] and dropped not in watch['seen']:
                    body = ('The restored os lead is missing the mail preview hooks. '
                            'Read Run mail with the ordinary check on each Orca wake until the lead is relaunched.')
                    row = letter(run, 'Lead mail preview unavailable', body, ref=process)
                    save('rows', key, dict(row, mark=key))
            launch = (process, missing)

        health = hook_health(ts)
        if health is not None:
            if ratio_state is not None:
                ratio_state['checked'] = True
                ratio_state['active'] = None
            if not health['degraded']:
                for mark in list(watch['seen']):
                    if mark.startswith(('lead-mail-hook-ratio:', 'lead-mail-hook-ratio-dropped:')):
                        save('seen', mark)
            else:
                reason = health['dominant_reason'] or 'unknown'
                target = binding['run'] if binding is not None else self._dev_os_lead_run()
                if not target:
                    _, target = self._director_mail_runs()
                if target and target not in quiet:
                    key = f'lead-mail-hook-ratio:{target}:{reason}'
                    if ratio_state is not None:
                        ratio_state['active'] = (key, target)
                    _, dropped = _sweep_mail_marks(key, key)
                    for mark in list(watch['seen']):
                        if mark.startswith(('lead-mail-hook-ratio:', 'lead-mail-hook-ratio-dropped:')):
                            seen_at = watch['seen'].get(mark)
                            if (mark not in (key, dropped)
                                    or (isinstance(seen_at, (int, float)) and ts - seen_at >= 3600)):
                                save('seen', mark)
                    if key not in watch['rows'] and key not in watch['seen'] and dropped not in watch['seen']:
                        peeks, batches, ratio = health['peeks'], health['batches'], health['ratio']
                        body = (f'The os lead mail hook peeked on {peeks} of {batches} tool batches '
                                f'({ratio:.0%}) over the last hour. Dominant early-exit reason: {reason}. '
                                'Check ~/.cache/om/lead-mail/hook.log and reconcile the lead role if needed.')
                        ref = st.digest([key, int(ts // 3600)])[7:39]
                        row = letter(target, 'Lead mail hook degraded', body, ref=ref)
                        save('rows', key, dict(row, mark=key))
        return launch

    def scratch_round_watch(self, watch, save, letter, quiet, now):
        """Mail a lead once when the hourly clean-up frees no session scratch, or ended early, although old folders are there (#1281)."""
        try:
            facts = json.loads(SCRATCH_ROUND.read_text())
        except FileNotFoundError:
            return
        if not 0 <= now - facts['at'] < 3 * 3600:
            return
        pid, started = facts['pid'], facts['started']
        key = None
        if facts['left'] >= 10:         # a few folders may well stay for a day
            if facts['removed'] and not facts['reason']:
                return                  # some went: no new fault, and a known one is not over
            if pid is None:
                key = 'scratch-round:stuck'
            elif started is None or facts['at'] - started >= 600:      # a tab that just opens has no record yet
                key = f"scratch-round:{pid}-{facts['ticks'] or 0}"
        _, dropped = _sweep_mail_marks(key, key)
        for old in [k for k in watch['rows'] if k.startswith('scratch-round:') and k != key]:
            save('rows', old)
        for mark in [k for k in watch['seen'] if k.startswith(('scratch-round:', 'scratch-round-dropped:'))]:
            if mark not in (key, dropped):
                save('seen', mark)
        if key is None or key in watch['rows'] or key in watch['seen'] or dropped in watch['seen']:
            return
        folder = facts['folder'] or ''
        place = re.match(rf'{re.escape(str(c.HOME))}/(?:worktrees|dev)/([A-Za-z0-9._-]+)(?:/|$)', folder)
        run = (self._project_lead_run(place[1]) if place else None) or self._dev_os_lead_run()
        if not run or run in quiet:
            return
        did = f"removed {facts['removed']} session folders and then ended early" if facts['removed'] else 'freed no session scratch'
        body = f"The hourly clean-up {did}; {facts['left']} old folders stay.\n"
        if pid is None:
            body += ((facts['reason'] or 'No single session held them when the round began.') + ' The journal of om-root-hygiene.service names each folder and why; '
                     'look for a fault in the clean-up (os #1281).')
        else:
            body += (f"{facts['reason']}\nIt runs in {folder or 'an unknown folder'}, tab {facts['tab'] or 'unknown'}. Until it "
                     'ends or gets a record, no ended session on this host is cleaned up. If its work is done, close that tab; '
                     'if not, it can go on, and closing it later is enough. A new conversation without a first message '
                     'settles by itself with that message.')
        ref = st.digest([key, run, int(facts['at'])])[7:39]         # Orca replays an old request number: one per fault
        save('rows', key, dict(letter(run, 'Clean-up ended early' if facts['removed'] else 'Clean-up freed nothing', body, ref=ref), mark=key))

    @staticmethod
    def _mail_role_available(role):
        return role.get('state') == 'running' and not any(role.get(k) is not None for k in
            ('pending', 'exit_proof', 'retire_close', 'session_conflict'))

    def _unread_actions(self, native, watch, now, unclear, note_problem, *, baseline=None, outstanding=None):
        """Read exact Run deliveries in a single Orca snapshot. No body or subject enters a notice."""
        import om_lead_asks as asks
        from om_admin_fam_git import repo_of
        from om_admin_fam_pod import SERVICE_SENDERS
        from om_pod_reads import _in
        from om_release_waits import bound_run_panes
        from om_resume_stopped import _holder_runs_elsewhere
        from om_roles_thin import RoleRecords, _exact_role_pane

        runtime, trees, tabs = self._watch_pane_inventory_with_runtime(native) or (None, (), ())
        local = {t['handle']: t for t in tabs if t['executionHostId'] == 'local'}
        if not runtime or len(local) != len(tabs):
            return None
        jobs = self._release_wait_rows(native)
        roles = RoleRecords(self.store).inspect_rows()
        if jobs is None or not roles['ok'] or roles.get('errors'):
            return None
        epoch = self.store.state()['epoch']
        names, projects = {}, {}
        registered = {r['project'] for r in roles['rows'] if r['role'] == 'lead'}
        for job in jobs.values():
            if job.run:
                names.setdefault(job.run, []).append(job.objective)
                projects[job.run] = next((p for p in registered if _in(job, repo_of(p))), None)
        standing = {r['run']: r for r in roles['rows'] if r.get('run')}
        for run, role in standing.items():
            names.setdefault(run, [role['project'] + ' lead' if role['role'] == 'lead' else role['role']])
        lead, director, fallback = self._lead_ask_routes(watch)
        with contextlib.closing(c._open_orca_db_ro(_default_orca_db())) as db:
            db.execute('BEGIN')
            unread = [dict(m) for run in names for m in db.execute(
                "SELECT id, run_id, from_handle, type, created_at FROM messages WHERE run_id=? AND to_handle=? "
                "AND delivery_contract='current_delivery' AND read=0 AND from_handle NOT IN (?, ?) ORDER BY sequence",
                (run, 'run:' + run, *SERVICE_SENDERS))]
            if not unread:
                return {}
            holders = dict(db.execute('SELECT id, coordinator_handle FROM runs WHERE legacy=0'))
            active = {h: _holder_runs_elsewhere(h, tabs) for h in local}
            # Lab Analysts share a path. Resolve the exact workspace before checking the pane.
            workspaces, readers = {}, {}
            for tree in trees:
                if tree.get('hostId') == 'local':
                    workspaces.setdefault((tree.get('worktreeId'), tree.get('path')), []).append(tree)
            for run, handle in holders.items():
                if not active.get(handle):
                    continue
                tab = local[handle]
                path = tab['worktreePath']
                matches = workspaces.get((tab.get('worktreeId'), path), ())
                if len(matches) != 1 or not bound_run_panes([(run, path)], matches, [tab], db):
                    continue
                if run not in standing or (self._mail_role_available(standing[run]) and _exact_role_pane(tab, standing[run])):
                    readers[run] = (runtime, handle, tab['incarnationId'])
            watched = {q['id'] for q in asks.project(db, lead, director, live_terminals=set(local))
                       if not q['director'] or q['state'] != 'open'} if lead else set()
            groups, leads, batches = {}, {}, {}
            pending = {m: k for k, row in watch['rows'].items() if k.startswith('unread-action:')
                       for m in row.get('replaced_mail_marks', ())}
            for msg in unread:
                run, ident, sender = msg['run_id'], msg['id'], msg['from_handle']
                msg['mark'] = 'unread-action:' + st.digest([run, 'message', ident])[7:39]
                if outstanding is not None:
                    outstanding.add(msg['mark'])
                if ident in watched:
                    continue
                msg['created_at'] = c._parse_utc_timestamp(msg['created_at'])
                if run not in holders or not msg['created_at'] or not ident or not sender or not msg['type']:
                    unclear.add(msg['mark'])
                    continue
                if not c.unread_mail_age([msg], now)[1]:
                    continue
                if baseline is not None:
                    baseline.append(msg['mark'])
                    continue
                if msg['mark'] in watch['seen'] or watch['seen'].get(msg['mark'] + ':queued', epoch) != epoch:
                    continue
                live = active.get(holders[run], False)
                if live is None or live and run not in readers and run not in standing:
                    unclear.add(msg['mark'])
                    continue
                vacant = run in projects and not live
                if not vacant and msg['type'] not in ('question', 'handoff', 'dispatch', 'decision_gate',
                                                       'worker_done', 'escalation'):
                    continue
                # Keep the original batch frozen. Group only newly due messages by Run and sender.
                key = pending.get(msg['mark'])
                if key is None:
                    key = batches.setdefault((run, sender), msg['mark']) if vacant else msg['mark']
                senders = asks._sender_runs(db, sender)
                targets = (senders & readers.keys()) - {run}
                target = next(iter(targets)) if len(targets) == 1 else None
                if not target:
                    project = projects.get(next(iter(senders))) if len(senders) == 1 else None
                    project = project or projects.get(run)
                    if project and project not in leads:
                        leads[project] = self._project_lead_state(project)
                    if project and leads[project] is None:
                        unclear.add(msg['mark'])
                        continue
                    target = leads.get(project)
                    if target not in readers or target == run:
                        target = fallback
                if target in readers and target != run:
                    label = _truncate_utf8(', '.join(names[run]), 512)
                    groups.setdefault(key, (target, label, [], readers[target]))[2].append(msg)
                else:
                    unclear.add(msg['mark'])
                    note_problem('unread request has no available recipient')
            return groups

    def unread_action_watch(self, native, watch, save, letter, now, gone, done, deadline, note_problem):
        """Revalidate before sending and retain uncertain receipts across sweeps."""
        if deadline and deadline - time.monotonic() < 50:
            return
        first = 'unread-action:initialized'
        baseline = [] if first not in watch['seen'] else None
        outstanding, unclear = set(), set()
        groups = self._unread_actions(native, watch, now, unclear, note_problem, baseline=baseline, outstanding=outstanding)
        if groups is None or unclear:
            done['unread_requests'] = 'unknown'
        if groups is None:
            note_problem('unread requests unknown')
            return
        retired = {k for k in watch['seen'] if k.startswith('unread-action:') and k != first
                   and k.removesuffix(':queued') not in outstanding}
        if retired:
            def prune(record):
                for k in retired:
                    record['seen'].pop(k, None)
            watch_change(self.store, prune, now)
            prune(watch)
        if baseline is not None:
            save('seen', first, now, mark=baseline)
            return
        pending = {k for k in watch['rows'] if k.startswith('unread-action:')}
        old_keys = sorted(pending, key=lambda k: (watch['rows'][k].get('checked', 0), k))
        new_keys = sorted(groups.keys() - pending)
        old_limit = min(len(old_keys), max(READY_WAKE_LIST - len(new_keys), READY_WAKE_LIST // 2))
        for key in old_keys[:old_limit] + new_keys[:READY_WAKE_LIST - old_limit]:
            if deadline and deadline - time.monotonic() < 50:
                break
            row = watch['rows'].get(key)
            group = groups.get(key)
            if row:
                row = dict(row, checked=now)
                save('rows', key, row)
                if not unclear.isdisjoint(row['replaced_mail_marks']):
                    continue
                if (not group or gone(row) or row['to'] != 'run:' + group[0]
                        or row['replaced_mail_marks'] != [m['mark'] for m in group[2]]):
                    if outstanding.isdisjoint(row['replaced_mail_marks']):
                        save('rows', key)  # Complete read: no message remains on an open job.
                    else:
                        self.watch_mail(native, key, copy.deepcopy(row), save, True, gone, deadline=deadline)
                    continue
            else:
                target, name, batch, _ = group
                age = c.unread_mail_age(batch, now)[0]
                body = f"{name} · {batch[0]['run_id']} · {len(batch)} unread · oldest {age}m · {batch[0]['id']}"
                row = dict(letter(target, 'Unread request', body), mark=key, checked=now,
                           replaced_mail_marks=[m['mark'] for m in batch])
                try:
                    save('rows', key, row)
                except st.StoreError as err:
                    if 'Watch capacity' in str(err):
                        done['unread_requests'] = 'unknown'
                        continue
                    raise

            def still_due():
                fresh = self._unread_actions(native, watch, now, unclear, note_problem)
                if fresh is None:
                    note_problem('unread requests unknown')
                return fresh is not None and fresh.get(key) == group

            sent = self.watch_mail(native, key, copy.deepcopy(row), save, False, gone,
                                   deadline=deadline, still_due=still_due)
            if sent is not None:
                done['mailed' if sent else 'dropped'] += 1

    def _lead_ask_lead_run(self):
        """Return the os lead's recorded Orca Run in any state, without failing on inventory errors."""
        from om_roles_thin import RUN, RecordError, RoleRecords

        lead = self._dev_os_lead_run()
        if isinstance(lead, str) and RUN.fullmatch(lead):
            return lead
        try:
            row = RoleRecords(self.store).get('lead', 'os', include_unstarted=True, strict=True)
        except (RecordError, OSError, ValueError, st.StoreError):
            return None
        if (not isinstance(row, dict)
                or row.get('role') != 'lead'
                or row.get('project') != 'os'):
            return None
        run = row.get('run')
        return run if isinstance(run, str) and RUN.fullmatch(run) else None

    def _lead_ask_routes(self, watch):
        from om_roles_thin import RUN, RecordError

        lead = self._lead_ask_lead_run()
        remembered_lead = watch.get('lead_ask_lead')
        if lead is None and isinstance(remembered_lead, str) and RUN.fullmatch(remembered_lead):
            lead = remembered_lead
        try:
            director, target = self._director_mail_runs()
        except (RecordError, OSError, ValueError, st.StoreError):
            director, target = None, None
        remembered = watch.get('lead_ask_director')
        if director is None and isinstance(remembered, str) and RUN.fullmatch(remembered):
            director = remembered
        return lead, director, target

    def lead_asks_watch(self, watch, save, letter, now, quiet):
        """Remind the available Director once of each seat question the lead left past its deadline."""
        from om_lead_asks import listing, overdue, read
        from om_lead_mail import shown_at

        lead, director, target = self._lead_ask_routes(watch)
        route_updates = {}
        if lead and lead != watch.get('lead_ask_lead'):
            route_updates['lead_ask_lead'] = lead
        if director and director != watch.get('lead_ask_director'):
            route_updates['lead_ask_director'] = director
        if route_updates:
            watch_change(self.store, lambda record: record.update(route_updates), now)
            watch.update(route_updates)
        rows = read(lead, director) if lead and director else None
        if rows is None:
            return lead, None
        if target is not None and target not in quiet:
            shown = shown_at(lead)
            owed = [row for row in overdue(rows, shown, now)
                    if not {'lead-ask:overdue:' + row['id']} & (watch['rows'].keys() | watch['seen'].keys())]
            for row in owed[:READY_WAKE_LIST]:
                key = 'lead-ask:overdue:' + row['id']
                body = (f"Read {row['id']} in the read-only inbox of run:{lead}. Reply to the original ask "
                        'within standing decisions, tell the lead, and ask j3w1 by card for a new decision.\n'
                        + listing([row], now, shown))
                save('rows', key, letter(target, 'Lead ask past its reply deadline', body,
                                         ref=st.digest([key, target])[7:39]))
        return lead, rows

    def lead_ask_notice_valid(self, key, mail, watch, now):
        """True while the question is still owed to this Director, False once it is not, None when unproved."""
        from om_lead_asks import overdue, read
        from om_lead_mail import shown_at

        routes = self._lead_ask_routes(watch)
        lead, director, target = routes
        if not lead or not director or target is None:
            return None
        if mail['to'] != 'run:' + target:
            return False
        rows = read(lead, director, ask_id=key.split(':', 2)[2])
        if rows is None or any(r.get('sender_unverified') for r in rows) or self._lead_ask_routes(watch) != routes:
            return None
        return bool(overdue(rows, shown_at(lead), now))

    @staticmethod
    def _coordinator_starts(folder):
        """{terminal: (objective, time)} of every readable launch receipt of one worktree (#199).

        Watch is root and the receipts belong to the owner: the folder is opened once without following a link, and one
        receipt that is damaged or just gone costs no other."""
        import om_coordinator_launch as launch
        import om_roles_thin as roles

        started = {}
        directory = roles.status_directory(launch.coordinator_status_path(folder, 'term_any').parent)
        try:
            for name in os.listdir(directory):
                if name.endswith('.coordinator'):
                    with contextlib.suppress(OSError, ValueError, RecursionError):
                        record = roles.read_status_entry(directory, name)
                        if launch._valid_coordinator_record(record) and record['terminal']['worktreePath'] == folder:
                            at = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mtime
                            started[record['terminal']['handle']] = record.get('objective'), at
        finally:
            os.close(directory)
        return started

    @staticmethod
    def _former_coordinator_terminals(native):
        """{former terminal: Run} of the running coordinators, from the launch receipts beside their own (#199).

        A former one was started in the same folder for the same job, and its tab is gone. The receipt can name no Run or
        an earlier one, so the Run is the one that Orca names for the open tab. Orca is asked only when some folder holds
        two receipts: with one there is no former terminal."""
        import sqlite3
        import om_roles_thin as roles
        from om_coordinator_launch import Refused
        from om_core import _open_orca_db_ro
        from om_installed_release import SweepRefused
        from om_peer import Refusal
        from om_release_waits import bound_run_panes

        try:
            base = roles.status_directory(roles.CLAUDE_STATUS_DIR)
            try:
                if not any(sum(name.endswith('.coordinator') for name in names) > 1
                           for _, _, names, _ in os.fwalk('.', dir_fd=base)):
                    return {}
            finally:
                os.close(base)
            observed = Monitor._watch_pane_inventory(native)
            if observed is None:
                return {}
            folders = {row.get('handle'): row.get('worktreePath') for row in observed[1]}
            with contextlib.closing(_open_orca_db_ro(_default_orca_db())) as conn:
                runs = conn.execute('SELECT id, coordinator_handle FROM runs WHERE legacy = 0 ORDER BY created_at, rowid')
                seats = [(run, folders[handle]) for run, handle in runs.fetchall()
                         if folders.get(handle) and isinstance(run, str) and roles.RUN.fullmatch(run)]
                bound = bound_run_panes(seats, *observed, conn)
        except (OSError, ValueError, KeyError, sqlite3.Error, SweepRefused, Refusal):       # KeyError: no owner account.
            return {}
        former = {}
        for handle, (run, folder) in {pane['handle']: seat for seat, (pane, _) in bound.items()}.items():   # Its newest Run.
            try:
                started = Monitor._coordinator_starts(folder)
            except (OSError, ValueError, Refused):
                continue                                # A standing seat's folder holds no coordinator.
            job = started.get(handle, (None,))[0]
            gone = [old for old, (objective, _) in started.items() if job and objective == job and old not in folders]
            gone.sort(key=lambda old: started[old][1], reverse=True)
            for old in gone[:FORMER_COORDINATOR_TERMINALS]:
                former.setdefault(old, run)
        return former

    def replaced_seat_mail_watch(self, native, watch, save, letter, quiet, now=None, *, former_coordinators=None):
        """Report unread mail left in former mailboxes of replaced or re-bound standing seats (#176), and after them in
        the former terminals of running coordinators (#199).

        Read-only: uses `orca orchestration inbox`, never moves, answers, deletes or marks mail read,
        never includes mail text, emits at most one report per mailbox, and skips living seat mailboxes.
        """
        from om_roles_thin import HANDLE, RUN, RecordError, RoleRecords

        now = time.time() if now is None else float(now)
        try:
            inventory = RoleRecords(self.store).inspect_rows()
        except (RecordError, OSError, ValueError, st.StoreError):
            inventory = None
        if not isinstance(inventory, dict) or inventory.get('ok') is not True:
            inventory, former_coordinators = {}, None  # Skip new reads but retain recent failures.
        rows = [r for r in (inventory.get('rows') or ()) if isinstance(r, dict)]

        living_mailboxes: set[str] = set()
        for row in rows:
            if row.get('state') in ('running', 'starting', 'unknown'):
                r_run = row.get('run')
                if isinstance(r_run, str) and RUN.fullmatch(r_run):
                    living_mailboxes.add('run:' + r_run)
                r_term = row.get('terminal')
                if isinstance(r_term, str) and HANDLE.fullmatch(r_term):
                    living_mailboxes.add(r_term)

        try:
            _, director_target = self._director_mail_runs()
        except (RecordError, OSError, ValueError, st.StoreError):
            director_target = None

        run_candidates: dict[str, str] = {}
        term_candidates: dict[str, str] = {}
        for row in rows:
            if row.get('role') not in ('director', 'lead', 'analyst'):
                continue
            r_run = row.get('run')
            recipient = (
                r_run
                if (row.get('state') == 'running' and isinstance(r_run, str) and RUN.fullmatch(r_run))
                else director_target
            )
            if not isinstance(recipient, str) or not RUN.fullmatch(recipient) or recipient in quiet:
                continue
            for entry in reversed(row.get('runtime_history') or ()):
                if not isinstance(entry, dict):
                    continue
                for sub in (entry.get('prior'), entry.get('previous'), entry):
                    if not isinstance(sub, dict):
                        continue
                    old_run = sub.get('run')
                    if isinstance(old_run, str) and RUN.fullmatch(old_run):
                        mailbox = 'run:' + old_run
                        if mailbox not in living_mailboxes and mailbox not in run_candidates:
                            run_candidates[mailbox] = recipient
                    old_term = sub.get('terminal')
                    if isinstance(old_term, str) and HANDLE.fullmatch(old_term):
                        if old_term not in living_mailboxes and old_term not in term_candidates:
                            term_candidates[old_term] = recipient

        for old_term, run in (former_coordinators or {}).items():
            if run not in quiet and old_term not in living_mailboxes:
                term_candidates.setdefault(old_term, run)

        ordered_runs = list(run_candidates.items())
        ordered_terms = list(term_candidates.items())
        in_flight_marks: set[str] = set()
        for queued_row in watch['rows'].values():
            if isinstance(queued_row, dict):
                for item in queued_row.get('replaced_mail_marks') or ():
                    if isinstance(item, str):
                        in_flight_marks.add(item)

        # One least-recently-read order. Break ties for new addresses with a slot for a terminal.
        addresses = (ordered_runs[:READY_WAKE_LIST - 1] + ordered_terms[:1]
                     + ordered_runs[READY_WAKE_LIST - 1:] + ordered_terms[1:])
        previous = watch.get('replaced_mail_reads', {})
        reads = {box: v for box, v in previous.items()
                 if isinstance(v, list) and len(v) == 3 and type(v[0]) in (float, int) and now - 7 * 86400 < v[0] < now + 1
                 and type(v[1]) is int and v[1] >= 0 and v[2] in ('', 'unknown form', 'Orca error', 'time limit')
                 } if isinstance(previous, dict) else {}
        to_check = sorted(addresses, key=lambda entry: reads.get(entry[0], [0])[0])[:READY_WAKE_LIST]
        last = max(now, max((v[0] for v in reads.values()), default=0))
        deadline = time.monotonic() + REPLACED_MAIL_BUDGET_S
        try:
            for mailbox, recipient in to_check:
                remaining = deadline - time.monotonic()
                if remaining < 2:
                    break
                call_timeout = min(5, int(remaining))
                reply = native.orca(
                    'orchestration', 'inbox', '--terminal', mailbox, '--limit', '200', '--full',
                    timeout=call_timeout, bounded_read=True,
                )
                parsed = _parse_replaced_inbox(reply)
                last = math.nextafter(last, math.inf)
                if parsed is None:
                    cause = 'unknown form'
                    if isinstance(reply, dict) and reply.get('ok') is False:
                        code = reply.get('code') or reply.get('error')
                        cause = 'unknown form' if code == 'orca_contract' else 'Orca error'
                        if re.search(r'timeout|timed out|time limit', f"{code} {reply.get('message', '')}", re.I):
                            cause = 'time limit'
                    reads[mailbox] = [last, reads.get(mailbox, [0, 0])[1] + 1, cause]
                    continue
                reads[mailbox] = [last, 0, '']
                unread, hit_cap = parsed
                new_unread = [
                    item for item in unread
                    if (f"replaced-mail:msg:{mailbox}:{item['id']}" not in watch['seen']
                        and f"replaced-mail:msg:{mailbox}:{item['id']}" not in in_flight_marks)
                ]
                if not new_unread:
                    continue

                new_ids = sorted({item['id'] for item in new_unread})
                count_text = '200 or more' if (hit_cap or len(unread) >= 200) else str(len(new_ids))
                age_text = _format_mail_age([item['ts'] for item in new_unread if item['ts'] is not None], now)
                batch_key = f"replaced-mail:{mailbox}:{st.digest([mailbox, *new_ids])[7:23]}"
                if batch_key in watch['rows'] or batch_key in watch['seen']:
                    continue
                msg_marks = [f'replaced-mail:msg:{mailbox}:{mid}' for mid in new_ids]
                body = (
                    f'Replaced mailbox {mailbox} has {count_text} unread message(s) '
                    f'(oldest {age_text}). '
                    f'Inspect read-only with: orca orchestration inbox --terminal {mailbox}'
                )
                mail_row = dict(
                    letter(recipient, f'Unread mail in replaced mailbox {mailbox}', body,
                           ref=st.digest([batch_key, recipient])[7:39]),
                    mark=batch_key,
                    replaced_mail_marks=msg_marks,
                )
                save('rows', batch_key, mail_row)
                in_flight_marks.update(msg_marks)
        finally:
            if reads != previous:
                watch_change(self.store, lambda w: w.update(replaced_mail_reads=reads), now)
                watch['replaced_mail_reads'] = reads
        return next((f'mailbox {box} unreadable three times ({cause})'
                     for box, (at, count, cause) in reads.items() if count >= 3 and at > now - 3600), None)

    def waiting_issue_watch(self, native, watch, save, letter, now, quiet, *, deadline=None):
        """Daily from 09:00 China for recheck dates (#1317), hourly day and night for closed blockers (#489)."""
        from om_hermes_broker import canonical_origin_repository
        from om_peer import Refusal
        from om_priority import (
            WAITING_CROSS_REPO_LIMIT, WAITING_ISSUES_JQ, WAITING_ISSUES_LIMIT,
            _wait_refs, epoch, hold_or_wait_labels, waiting_issue_blocker_states, waiting_issue_findings,
        )
        from om_roles_thin import RecordError, RoleRecords

        local_day = dt.datetime.fromtimestamp(now, CHINA_TZ)
        day_str = f'{local_day:%Y-%m-%d}'
        try:
            projects = sorted({r['project'] for r in RoleRecords(self.store).rows() if r.get('role') == 'lead' and r.get('project')})
        except (RecordError, OSError, ValueError, st.StoreError):
            return
        read_errors = (OSError, ValueError, RecursionError, Refusal, subprocess.TimeoutExpired)
        due_projects = []
        for project in projects:
            daily_key, hourly_key = f'waiting-issues:{project}:{day_str}', f'waiting-issues:hourly:{project}'
            in_flight_daily = daily_key in watch['rows']
            in_flight_blocker = any(k.startswith(f'waiting-issues:blocker:{project}:') for k in watch['rows'])
            daily_due = local_day.hour >= 9 and daily_key not in watch['seen'] and not in_flight_daily
            hourly_due = ((last := watch['seen'].get(hourly_key)) is None or now - last >= 3600) and not in_flight_daily and not in_flight_blocker
            if not daily_due and not hourly_due:
                continue
            if deadline is not None and deadline - time.monotonic() < 70:
                break       # the mail Watch owes keeps its 50 s
            run = self._project_lead_run(project)
            if run is None or run in quiet:
                continue
            repository, issues, initial = canonical_origin_repository(project), None, None
            if repository is not None:
                try:
                    rc, raw, _ = native.call(
                        ['gh', 'issue', 'list', '--repo', repository, '--state', 'open', '--limit', str(WAITING_ISSUES_LIMIT),
                         '--json', 'number,title,labels,body,createdAt,comments', '--jq', WAITING_ISSUES_JQ],
                        timeout=20, bounded_read=True)
                    if rc == 0:
                        parsed = json.loads(raw)
                        initial, issues = waiting_issue_blocker_states(parsed, repository=repository), parsed
                except read_errors:
                    issues = None
            if issues is None:
                if daily_due:
                    body = (f'Watch could not read the open issues of {repository or project} today, so it does not know '
                            'which waiting issues need a look. Check them yourself; Watch reads again tomorrow.')
                    save('rows', daily_key, letter(run, 'waiting issues to look at', body),
                         mark=[daily_key] + ([hourly_key] if hourly_due else []))
                elif hourly_due:
                    save('seen', hourly_key, now)
                continue
            due_projects.append((project, run, repository, issues, initial, daily_key, hourly_key, daily_due, hourly_due))
        cross_cache, cross_reads = {}, 0
        all_targets = sorted(
            {ref for _, _, _, _, initial, _, _, _, h_due in due_projects if h_due for item in initial for ref in item['cross_refs']},
            key=lambda ref: (watch['seen'].get(f'waiting-issues:xread:{ref[0]}#{ref[1]}', 0), ref[0], ref[1]))
        for repo, num in all_targets:
            if cross_reads >= WAITING_CROSS_REPO_LIMIT or (deadline is not None and deadline - time.monotonic() < 60):
                break
            cross_reads += 1
            save('seen', f'waiting-issues:xread:{repo}#{num}', now)
            try:
                rc, raw, _ = native.call(['gh', 'issue', 'view', str(num), '--repo', repo, '--json', 'number,state,closedAt'],
                                         timeout=6, bounded_read=True)
                data = json.loads(raw) if rc == 0 and len(raw) <= 64 * 1024 else None
                cross_cache[(repo, num)] = (
                    (('closed', epoch(data.get('closedAt'))) if data['state'] == 'CLOSED' else ('open', None))
                    if isinstance(data, dict) and data.get('number') == num and data.get('state') in ('OPEN', 'CLOSED')
                    else ('unreadable', None))
            except read_errors:
                cross_cache[(repo, num)] = ('unreadable', None)
        for project, run, repository, issues, initial, daily_key, hourly_key, daily_due, hourly_due in due_projects:
            c_pref, u_pref = f'waiting-issues:closed:{project}:', f'waiting-issues:unreadable:{project}:'
            reported_closed, reported_unreadable = {}, set()
            for key, val in list(watch['seen'].items()):
                if key.startswith(c_pref) and (p := key[len(c_pref):].partition(':'))[1] and p[0].isdigit():
                    reported_closed[(int(p[0]), p[2])] = val
                elif key.startswith(u_pref):
                    rest = key[len(u_pref):]
                    if rest.endswith(':' + day_str) and (p := rest[:-(len(day_str) + 1)].partition(':'))[1] and p[0].isdigit():
                        reported_unreadable.add((int(p[0]), p[2]))
                    elif not rest.endswith(':' + day_str):
                        save('seen', key)
            states = waiting_issue_blocker_states(issues, repository=repository, external=cross_cache) if cross_cache else initial
            skip_closed, closed_marks, simple_marks = {}, {}, ([daily_key] if daily_due else []) + ([hourly_key] if hourly_due else [])
            if hourly_due:
                active = {(i['number'], ref) for i in states for ref in i['all_refs']}
                opened = {(i['number'], ref) for i in states for ref in i['open']}
                for num, ref in [k for k in reported_closed if k not in active or k in opened]:
                    save('seen', f'{c_pref}{num}:{ref}')
                    reported_closed.pop((num, ref), None)
                repo_key = repository.lower()
                for item in states:
                    num = item['number']
                    fresh = [(ref, ts) for ref, ts in item['closed']
                             if (num, ref) not in reported_closed or (ts is not None and reported_closed.get((num, ref)) != ts)]
                    if fresh and (deadline is None or deadline - time.monotonic() >= 60):
                        try:
                            rc, raw, _ = native.call(
                                ['gh', 'issue', 'view', str(num), '--repo', repository, '--json', 'number,state,labels,body,createdAt,comments'],
                                timeout=6, bounded_read=True)
                            live = json.loads(raw) if rc == 0 and len(raw) <= 256 * 1024 else None
                            if isinstance(live, dict) and live.get('number') == num:
                                if live.get('state') != 'OPEN' or not hold_or_wait_labels(live.get('labels') or ()):
                                    skip_closed.update({(num, ref): (ts if ts is not None else now) for ref, ts in fresh})
                                else:
                                    texts = [{'at': live.get('createdAt'), 'body': live.get('body') or ''}] + [
                                        {'at': c.get('createdAt'), 'body': c.get('body') or ''} for c in (live.get('comments') or ()) if isinstance(c, dict)]
                                    _, loc, crs = _wait_refs(texts, repo_key)
                                    live_refs = {f'#{n}' for n in loc} | {f'{r}#{n}' for r, n in crs}
                                    skip_closed.update({(num, ref): (ts if ts is not None else now) for ref, ts in fresh if ref not in live_refs})
                        except read_errors:
                            pass
                    closed_marks.update({f'{c_pref}{num}:{ref}': (ts if ts is not None else now) for ref, ts in fresh if (num, ref) not in skip_closed})
                    simple_marks.extend(f'{u_pref}{num}:{ref}:{day_str}' for ref in item['unreadable'] if (num, ref) not in reported_unreadable)
            findings = waiting_issue_findings(
                issues, now, repository=repository, external=cross_cache,
                reported_closed={**reported_closed, **skip_closed},
                reported_unreadable=reported_unreadable, include_dates=daily_due, include_blockers=hourly_due)
            if not findings:
                for mark in simple_marks:
                    save('seen', mark, now)
                continue
            row_key = daily_key if daily_due else f'waiting-issues:blocker:{project}:{int(now)}'
            waiting_marks = {**{m: now for m in simple_marks if m != hourly_key}, **closed_marks}
            lead_in = 'These waiting issues need a look. ' if daily_due else 'These waiting issues have a blocker update. '
            row = {**letter(run, 'waiting issues to look at' if daily_due else 'waiting issue blockers',
                            lead_in + 'Do the check, then write a new Recheck date or remove the wait label.\n' + '\n'.join(findings)),
                   'mark': row_key, 'waiting_marks': waiting_marks}
            save('rows', row_key, row, mark=hourly_key if hourly_due else None)

    def unknown_wakes(self, watch, save, letter, now):
        """Operations that end `unknown` wake the running Director (#649) in ONE grouped mail, never one per
        operation: the mail names every unsettled unknown operation (at most UNKNOWN_WAKE_LIST, then a count and the
        listing command), its command, its reason and its settle route. It is due when an operation was never named
        in a confirmed wake (a newly unknown one wakes the Director at once, and the 30 minutes count again from that
        mail) or UNKNOWN_WAKE_S after the last confirmed grouped wake. It is one Watch mail row (`unknown-wake`); its
        marks, the `unknown-wake` slot mark and one `unknown:OP` mark per operation it names, are written with the
        row's removal, in one atomic write, only after Orca confirmed the send, so a crash or a failed send retries
        and a confirmed one is never sent again. The row's ref, and so its Orca retry request, is derived from the
        slot (the last confirmed grouped wake), a digest of the operation set and the Director Run: a row re-created
        after a send that may have gone out repeats the same request, which Orca answers with its first receipt; a
        changed set or a Director under a new Run gets a new request, never request_mismatch for a different body.
        A pending row whose set no longer matches the unsettled operations is replaced unsent. A lasting refusal of
        the reused request (REPLAY_REFUSED) also writes the marks, so the next slot sends a fresh one: reminders
        never stop for good. A settled operation's mark is removed, and with nothing unsettled the row and slot mark
        too. Per-operation rows of 5.0.101 (`unknown:OP:SLOT`) are replaced by the grouped row."""
        from om_roles_thin import RoleRecords, classify_settlement
        unknown = {op['id']: op for op in self.store.list(states={'unknown'}) if isinstance(op.get('id'), str)}
        for key in [k for k in watch['seen'] if k.startswith('unknown:') and k[8:] not in unknown]:
            save('seen', key)
        for key in [k for k in watch['rows'] if k.startswith('unknown:')]:
            save('rows', key)                   # a 5.0.101 per-operation row: the grouped wake names it
        ids = sorted(unknown)
        digest = hashlib.sha256('\n'.join(ids).encode()).hexdigest()[:16]
        pending = watch['rows'].get(UNKNOWN_WAKE_KEY)
        if pending is not None and (not ids or pending.get('ops') != digest):
            save('rows', UNKNOWN_WAKE_KEY)      # its set changed or was settled: replaced unsent below
            pending = None
        if not ids:
            if UNKNOWN_WAKE_KEY in watch['seen']:
                save('seen', UNKNOWN_WAKE_KEY)
            return
        if pending is not None:
            return                              # still being sent
        last = watch['seen'].get(UNKNOWN_WAKE_KEY)
        new = [ident for ident in ids if 'unknown:' + ident not in watch['seen']]
        if not new and last is not None and now - last < UNKNOWN_WAKE_S:
            return                              # not due
        director = next((row.get('run') for row in RoleRecords(self.store).rows()
                         if row.get('role') == 'director' and row.get('state') == 'running'
                         and isinstance(row.get('run'), str) and row.get('run')), None)
        if director is None:
            return                              # nobody to wake: the next sweep tries again
        lines, card, ssh = [], False, False
        for number, ident in enumerate(sorted(ids, key=lambda i: (i not in new, i))[:UNKNOWN_WAKE_LIST], 1):
            op = unknown[ident]
            capability = op.get('capability') if isinstance(op.get('capability'), str) else '?'
            command = capability + ' ' + json.dumps(op.get('args') or {}, sort_keys=True, separators=(',', ':'),
                                                    default=str)
            try:                                # only an ordinary unknown outcome is settled by a card
                by_card = classify_settlement(op, {'caller_authorized': False}, 'failed',
                                              'preview').action == 'resolve_without_role'
            except Exception:
                by_card = False
            card, ssh = card or by_card, ssh or not by_card
            reason = rp.clean(op['verdict'], 160) if isinstance(op.get('verdict'), str) and op['verdict'] else '?'
            lines.append(str(number) + '. ' + ident + (' (new)' if ident in new else '') + ': '
                         + rp.clean(command, 200) + '. Reason: ' + reason + '. Settle: '
                         + ('admin.resolve card.' if by_card
                            else 'sudo omctl host admin resolve ' + ident + ' succeeded|failed apply.'))
        if len(ids) > UNKNOWN_WAKE_LIST:
            lines.append('And ' + str(len(ids) - UNKNOWN_WAKE_LIST) + ' more: sudo omctl host admin status lists '
                         'every unknown outcome.')
        routes = []
        if card:
            routes.append('For an admin.resolve card, ask j3w1 for one confirmation card per operation with omctl '
                          'tasks operation request --json ' + json.dumps({
                              'capability': 'admin.resolve',
                              'args': {'op': 'OP', 'outcome': 'succeeded|failed', 'evidence': 'what you checked'},
                              'client_ref': 'resolve-OP', 'authority': {'card': 'Verified the native outcome'}},
                              separators=(',', ':'))
                          + ' (OP is the operation id). A lead\'s card for another repository\'s operation is '
                          'refused with card_scope.')
        if ssh:
            routes.append('For a sudo omctl host admin resolve line, ask j3w1 to run it over SSH: a card does not '
                          'settle that operation.')
        body = (str(len(ids)) + ' operation' + ('s have' if len(ids) != 1 else ' has') + ' an unknown outcome'
                + (' (' + str(len(new)) + ' new)' if new and len(new) != len(ids) else '')
                + '. Check each native outcome (omctl tasks operation show OP --json), then settle it.\n'
                + '\n'.join(lines) + '\n' + ' '.join(routes)
                + ' This wake repeats every 30 minutes while any of them stays unsettled.')
        slot = UNKNOWN_WAKE_KEY + ':' + str(int(last or 0)) + ':' + digest
        row = letter(director, 'unknown operations (' + str(len(ids)) + ')', body,
                     ref=hashlib.sha256((slot + ':' + director).encode()).hexdigest()[:12])
        row['mark'], row['ops'] = [UNKNOWN_WAKE_KEY] + ['unknown:' + ident for ident in ids], digest
        save('rows', UNKNOWN_WAKE_KEY, row)

    def _dev_release_for_waits(self):
        from om_installed_release import SweepEnv, completed_dev_release

        installed = self._read_installed_release()
        if installed is None:
            return None
        record = completed_dev_release(SweepEnv(), installed)
        completed = self._parse_iso_epoch(record.get('completed_at')) if record else None
        return (installed, completed) if completed is not None else None

    @staticmethod
    def _release_wait_rows(native):
        """Every open objective. One whose own waits are unknown (`waits` None) wakes nobody and silences no other."""
        import om_pod_reads as pod_reads

        rows = native.pod_objectives(timeout=POD_LIST_S)
        if any(row.problem for row in rows):
            return None
        return {(row.repository, row.objective): row for row in rows}

    @staticmethod
    def _release_wait_git(native, *args, stdin=None):
        from om_admin_fam_git import GIT_SAFE

        return native.call(['/usr/bin/git', '--no-optional-locks', '--no-replace-objects', *GIT_SAFE, *args],
                           cwd=str(c.HOME / 'dev/os'), timeout=4, bounded_read=True,
                           stdin=stdin, env_extra={'GIT_NO_LAZY_FETCH': '1'})

    @staticmethod
    def _release_wait_issue_unheld(native, repository, issue):
        from om_start_ready import HOLD_LABEL, hold_or_wait_labels

        if issue is None:
            return True
        rc, raw, _ = native.call(['gh', 'issue', 'view', str(issue), '--repo', repository, '--json', 'number,labels'],
                                 timeout=4, bounded_read=True)
        if rc or len(raw) > 64 * 1024:
            return None
        result = json.loads(raw)
        labels = result.get('labels') if isinstance(result, dict) else None
        if (not isinstance(labels, list) or result.get('number') != issue
                or any(not isinstance(label, dict) or not isinstance(label.get('name'), str) for label in labels)):
            return None
        if isinstance(repository, str) and repository.casefold() == f'{c.OWNER}/os'.casefold():
            return not hold_or_wait_labels(labels)
        return all(label['name'] != HOLD_LABEL for label in labels)

    def _release_wait_branch_landed(self, native, row, installed):
        if not row.branch:
            return False
        rc, *_ = self._release_wait_git(native, 'merge-base', '--is-ancestor',
                                       'refs/heads/' + row.branch, installed['source_commit'])
        return (rc == 0) if rc in (0, 1) else None

    def _owner_wait_answer_met_at(self, row, wait, card, epoch, now):
        from om_owner_requests import verified_answer_evidence

        if not card or card.get('epoch') != epoch or card.get('state') != 'delivered':
            return None
        delivery, updated = card.get('delivery'), card.get('updated_at')
        if (isinstance(delivery, dict) and (delivery.get('receipt') is not None or delivery.get('afk_confirmed') is True)
                and verified_answer_evidence(card)
                and self._owner_wait_recipient_matches(row, card, quiet=set(), now=now, allow_different_worktree=True)
                and type(updated) in (int, float) and wait.at <= card['answered_at'] <= updated <= now):
            return updated
        return None

    @staticmethod
    def _closed_wait_issue(native, repository, number, cache):
        from om_priority import epoch

        if number is None:
            return None
        key = (repository, number)
        if key not in cache:
            rc, raw, _ = native.call(
                ['gh', 'issue', 'view', str(number), '--repo', repository, '--json', 'number,state,closedAt'],
                timeout=4, bounded_read=True,
            )
            result = json.loads(raw) if rc == 0 and len(raw) <= 64 * 1024 else None
            if (not isinstance(result, dict) or result.get('number') != number
                    or result.get('state') not in ('OPEN', 'CLOSED')):
                raise ValueError('Issue close evidence unavailable.')
            closed = epoch(result.get('closedAt'))
            if result['state'] == 'CLOSED' and closed is None:
                raise ValueError('Issue close time unavailable.')
            cache[key] = closed if result['state'] == 'CLOSED' else None
        return cache[key]

    @classmethod
    def _release_commit_live(cls, native, commit, context):
        """Is a named os commit part of the installed release? None when Git cannot tell."""
        from om_release_waits import commit_in_release

        read = context.setdefault('commits', {})
        if commit not in read:
            met, reason = commit_in_release(
                commit, context['installed'].get('source_commit'),
                lambda *args: cls._release_wait_git(native, *args),
            )
            read[commit] = met
            if reason is not None:
                context.setdefault('commit_reasons', {})[commit] = reason
        return read[commit]

    @classmethod
    def _release_issue_live(cls, native, repository, number, context):
        """Is the merge closing `repository#number` contained in the installed release? None when unproved."""
        from om_release_waits import issue_in_release

        read = context.setdefault('issues', {})
        key = (repository, number)
        if key not in read:
            met, reason = issue_in_release(
                repository, number, context['installed'].get('source_commit'),
                run_gh=lambda args: native.call(args, timeout=4, bounded_read=True),
                run_git=lambda *args: cls._release_wait_git(native, *args),
            )
            read[key] = met
            if reason is not None:
                context.setdefault('issue_reasons', {})[key] = reason
        return read[key]

    def _release_wait_ready(self, native, row, context, epoch, *, issue_trigger=False):
        import om_pod_reads as pod_reads
        from om_owner_requests import IDENT, Requests
        from om_peer import Refusal
        from om_release_waits import (
            RETIRED_RELEASE_TARGETS, RETIRED_RELEASE_WAIT_REASON,
            issue_number, ready, release_target,
        )
        from om_installed_release import _expected_owner_uid

        trigger_type = 'issue' if issue_trigger else 'release'
        if (not pod_reads.SLUG.fullmatch(row.repository) or not row.waits
                or not any(wait.type == trigger_type for wait in row.waits)):
            return False
        installed_at = context['dev_at']
        if installed_at is None:
            return None
        retired = [wait for wait in row.waits if wait.type == 'release' and wait.value in RETIRED_RELEASE_TARGETS]
        if retired:
            for wait in retired:
                context.setdefault('unproved', {})[
                    (row.repository, row.objective, f'release:{wait.value}')
                ] = RETIRED_RELEASE_WAIT_REASON
            return False

        def owner_answer(wait):
            if not IDENT.fullmatch(wait.value):
                return False
            requests = Requests(self.store)
            if not requests._directory(create=False):
                return False
            with self.store.lock():
                try:
                    record = requests._read(wait.value, strict=True)
                except FileNotFoundError:
                    return False
            cutoff = context['now'] if issue_trigger else installed_at
            return self._owner_wait_answer_met_at(row, wait, record, epoch, cutoff) is not None

        def commit_live(commit):
            live = self._release_commit_live(native, commit, context)
            if live is None:
                reason = context.get('commit_reasons', {}).get(commit, 'release_commit_unproved')
                context.setdefault('unproved', {})[(row.repository, row.objective, f'release:{commit}')] = reason
                raise ValueError('named commit is unreadable')
            return live

        repo_slug = f'{c.OWNER}/os'
        dev_repo = pod_reads._in(row, repo_slug)
        release_issue_waits = {
            target for wait in row.waits
            if wait.type == 'release' and type(target := release_target(wait.value, row.repository)) is int
        }

        def issue_live(number):
            if not dev_repo:
                return False
            live = self._release_issue_live(native, repo_slug, number, context)
            if live is None:
                if number in release_issue_waits:
                    reason = context.get('issue_reasons', {}).get((repo_slug, number), 'release_issue_evidence_unavailable')
                    context.setdefault('unproved', {})[(row.repository, row.objective, f'release:#{number}')] = reason
                raise ValueError('named release issue is unreadable')
            return live

        try:
            _, issue = pod_reads.objective_title_context(row, home=c.HOME, owner_uid=_expected_owner_uid())
            own_issue_wait = dev_repo and issue is not None and any(
                wait.type == 'issue' and issue_number(wait.value, row.repository) == issue
                for wait in row.waits
            )
            if not issue_trigger and own_issue_wait and self._release_issue_live(native, repo_slug, issue, context) is True:
                landed = self._release_wait_branch_landed(native, row, context['installed'])
                if landed is not True:
                    return landed
                context.setdefault('landed', set()).add((row.repository, row.objective))
            issue_options = ({
                'issue_closed_at': lambda number: self._closed_wait_issue(
                    native, row.repository, number, context['closed_issues']),
                'observed_at': context['now'],
            } if issue_trigger else {})
            version = context['installed']['version']
            return (ready(row, version, installed_at, own_issue=issue,
                          owner_answer=owner_answer, commit_live=commit_live, issue_live=issue_live, **issue_options)
                    and self._release_wait_issue_unheld(native, row.repository, issue))
        except (OSError, ValueError, st.StoreError, pod_reads.Problem, Refusal):
            return None

    @staticmethod
    def _release_wait_recipient(native, row):
        """The objective's own Run names its coordinator; one seat may hold objectives of several worktrees (#1293)."""
        shown = native.orca('orchestration', 'run-show', '--id', row.run, timeout=4, bounded_read=True)
        run = (shown.get('result') or {}).get('run') if shown.get('ok') else None
        handle = run.get('coordinator_handle') if isinstance(run, dict) and run.get('id') == row.run else None
        if not isinstance(handle, str) or not handle:
            return None
        shown = native.orca('terminal', 'show', '--terminal', handle, timeout=4, bounded_read=True)
        term = (shown.get('result') or {}).get('terminal') if shown.get('ok') else None
        if (not isinstance(term, dict) or term.get('handle') != handle or term.get('connected') is not True
                or not isinstance(term.get('worktreePath'), str)):
            return None
        return term.get('executionHostId') in (None, 'local')

    @staticmethod
    def _watch_pane_inventory_with_runtime(native):
        from om_installed_release import _validate_local_orca_list

        activity = native.orca('worktree', 'ps', '--limit', '1000', timeout=5, bounded_read=True)
        panes = native.orca('terminal', 'list', '--limit', '1000', timeout=5, bounded_read=True)
        runtime = (activity.get('_meta') or {}).get('runtimeId')
        if (activity.get('ok') is not True or panes.get('ok') is not True or not isinstance(runtime, str)
                or not runtime or runtime != (panes.get('_meta') or {}).get('runtimeId')):
            return None
        return (runtime,
                _validate_local_orca_list(activity.get('result') or {}, 'worktrees', 'worktree ps'),
                _validate_local_orca_list(panes.get('result') or {}, 'terminals', 'terminal list'))

    @staticmethod
    def _watch_pane_inventory(native):
        observed = Monitor._watch_pane_inventory_with_runtime(native)
        return (observed[1], observed[2]) if observed is not None else None

    @staticmethod
    def _duplicate_tabs(native, rows, blocked_runs):
        import sqlite3
        from om_core import _open_orca_db_ro
        from om_installed_release import SweepRefused
        from om_peer import Refusal
        from om_release_waits import bound_coordinators, unbound_duplicates

        if rows:
            try:
                observed = Monitor._watch_pane_inventory(native)
                if observed is not None:
                    with contextlib.closing(_open_orca_db_ro(_default_orca_db())) as conn:
                        bound = bound_coordinators(rows, *observed, conn, blocked_runs=blocked_runs)
                        return list(unbound_duplicates(rows, bound, *observed, conn))
            except (OSError, ValueError, sqlite3.Error, SweepRefused, Refusal):
                pass
        return []

    def _overlap_wait_entries(self, native, watch, now, repository):
        from om_release_waits import read_stale_entries
        from om_peer import Refusal

        code = """
import json, sys
sys.path.insert(0, sys.argv[1])
from om_work_overlap import PROJECT, overlap_report
from om_worktree import roots
print(json.dumps(overlap_report(*roots(PROJECT), sys.argv[2])))
"""
        try:
            rc, raw, _ = native.call([PYTHON, '-I', '-B', '-c', code, str(c.INSTALLED / 'lib'), repository],
                                     timeout=8, bounded_read=True)
            if rc == 0 and isinstance(raw, bytes) and len(raw) <= 96 * 1024:
                items = json.loads(raw)
                validated = read_stale_entries({'observed_at': now, 'items': items}, now)
                if isinstance(items, list) and len(items) == len(validated):
                    return validated
        except (OSError, ValueError, Refusal):
            pass
        return [row for row in read_stale_entries(watch.get('stale_waits'), now)
                if row['reasons'] == ['overlap']]

    @staticmethod
    def _save_stale_waits_record(store, watch, now, epoch, items):
        """Keep the current findings and receipt marks for overlap and duplicate notifications."""
        bounded_items = list(items[:128])
        by_mark = {st.digest([item['repository'], item['objective'], item['reasons']]
                             if item.get('detail') else item): item for item in bounded_items}
        previous = watch.get('stale_waits')
        notified = set()
        if (isinstance(previous, dict) and previous.get('epoch') == epoch
                and isinstance(previous.get('notified'), list)):
            notified = {mark for mark in previous['notified'] if isinstance(mark, str) and mark in by_mark}
        record = {'observed_at': now, 'epoch': epoch, 'items': bounded_items, 'notified': sorted(notified)}
        watch_change(store, lambda state: state.update(stale_waits=record), now)
        watch['stale_waits'] = copy.deepcopy(record)
        return by_mark, notified

    def _stale_waits(self, native, watch, context, now, epoch):
        import om_pod_reads as pod_reads
        from om_owner_requests import IDENT, Requests, card_delivery_state, verified_answer_evidence
        from om_peer import Refusal
        from om_release_waits import (ISSUE, accepted_candidates, designer_met_at,
                                      issue_number, release_target, stale_entries)
        from om_installed_release import _expected_owner_uid

        repository = f'{c.OWNER}/os'
        repo_key = pod_reads.key(repository)
        rows = [dataclasses.replace(row, repository=repository) if row.repository == repo_key else row
                for row in context['rows'].values() if row.waits is not None]
        queue = accepted_candidates(watch.get('release_queue'), now)
        arrivals = {row['objective']: row['arrived_at'] for row in queue}
        candidates = {(row.repository, row.objective): arrivals[row.objective] for row in rows
                      if row.repository == repository and row.objective in arrivals}
        accepted_issues = {int(row['work'][1:]): row['arrived_at'] for row in queue
                           if isinstance(row.get('work'), str) and row['work'].startswith('#')
                           and ISSUE.fullmatch(row['work'][1:])}
        requests = Requests(self.store)
        cards = {}
        for row in rows:
            for wait in row.waits:
                if wait.type != 'owner' or not IDENT.fullmatch(wait.value) or wait.value in cards:
                    continue
                try:
                    with self.store.lock():
                        cards[wait.value] = requests._read(wait.value, strict=True)
                except (OSError, ValueError, st.StoreError):
                    cards[wait.value] = None

        def owner(row, wait):
            card = cards.get(wait.value)
            return card if (card and card.get('epoch') == epoch
                            and self._owner_wait_recipient_matches(row, card, quiet=set(), now=now,
                                                                   allow_different_worktree=True)) else None

        def owner_warning(row, wait):
            card = owner(row, wait)
            if card is None:
                return None
            if card_delivery_state(card, now) == 'undelivered':
                return 'undelivered'
            if card.get('state') in ('answered', 'delivered') and not verified_answer_evidence(card):
                return 'unverified'
            return None

        def met_at(row, wait):
            if wait.type == 'designer':
                return designer_met_at(row, wait, now)
            if wait.type == 'owner':
                return self._owner_wait_answer_met_at(row, wait, cards.get(wait.value), epoch, now)
            if wait.type == 'release':
                installed_at = context['dev_at']
                target = release_target(wait.value, row.repository)
                if isinstance(target, tuple):
                    version = tuple(map(int, context['installed']['version'].split('.')))
                    return installed_at if target <= version else None
                if isinstance(target, str):
                    return installed_at if self._release_commit_live(native, target, context) else None
                if row.repository == repository and type(target) is int:
                    return installed_at if self._release_issue_live(native, row.repository, target, context) else None
            if wait.type == 'issue' and row.repository == repository:
                number = issue_number(wait.value, repository)
                return (context['dev_at'] if (number is not None
                        and self._release_issue_live(native, repository, number, context) is True)
                        else accepted_issues.get(number))
            if wait.type == 'issue':        # what the wake check read this round; an unread issue is not met (#1293)
                return context.get('closed_issues', {}).get((row.repository, issue_number(wait.value, row.repository)))
            return None

        if 'installed' in context:
            open_cards = {row.get('source', {}).get('answer_run') for row in requests.rows()
                          if row.get('state') == 'open' and isinstance(row.get('source'), dict)}
            survey_rows = [row for row in rows if row.repository == repository and row.run and row.worktree
                           and row.run not in context.get('quiet', ())]
            context['unbound_duplicates'] = self._duplicate_tabs(native, survey_rows, open_cards)
        return stale_entries(rows, now, met_at=met_at, owner_warning=owner_warning,
                             candidates=candidates, include_untyped='installed' not in context,
                             unknown_commits={commit for commit, live in context.get('commits', {}).items() if live is None},
                             unknown_issues={key for key, live in context.get('issues', {}).items() if live is None})

    def release_wait_watch(self, native, watch, save, letter, now, quiet):
        import om_pod_reads as pod_reads
        from om_release_waits import names_live_release, release_target

        dev = self._dev_release_for_waits()
        if dev is None or dev[1] > now:
            return None, None
        installed, dev_at = dev
        rows = self._release_wait_rows(native)
        context = {'rows': rows, 'installed': installed, 'quiet': quiet}
        if rows is None:
            return context, None
        version, commit = installed['version'], installed['source_commit']
        targets = [row for row in rows.values() if row.run and row.run not in quiet and row.waits]
        context.update(dev_at=dev_at, now=now, closed_issues={}, issues={}, commits={}, unproved={})
        epoch = self.store.state()['epoch']
        eligible = [row for row in targets if self._release_wait_ready(native, row, context, epoch)
                    and self._release_wait_recipient(native, row)]
        issue_targets = [
            row for row in targets if row not in eligible
            and self._release_wait_ready(native, row, context, epoch, issue_trigger=True)
            and self._release_wait_recipient(native, row)
        ]
        list_only = 'release-wait-active' not in watch['seen']
        context['active'] = not list_only
        for row in ([] if list_only else [*eligible, *issue_targets]):
            waits = [[wait.type, wait.value, wait.at] for wait in row.waits]
            if any(wait.type == 'issue' for wait in row.waits):
                identity = ['issue', row.repository, row.objective, waits]
            else:
                identity = [version, commit, row.objective]
                if not pod_reads._in(row, f'{c.OWNER}/os'):
                    identity.append(row.repository)
            key = 'sweep-wake:' + st.digest(identity)[7:39]
            late = False
            releases = [wait for wait in row.waits if wait.type == 'release']
            if row in eligible and all(names_live_release(wait, row.repository) for wait in releases):
                # A named release, issue or commit stays live: the same waits get one wake, not one per later install (#1293).
                # The key of a row with an issue wait is made from its waits already.
                named_key = (key if any(wait.type == 'issue' for wait in row.waits) else
                             'sweep-wake:' + st.digest(['named', row.repository, row.objective, waits])[7:39])
                new = any(release_target(wait.value, row.repository) == tuple(map(int, version.split('.')))
                          and wait.at <= dev_at for wait in releases)
                mailed = watch['seen'].get(key)
                late = not new or (mailed is not None and any(wait.at > mailed for wait in row.waits))
                if late:
                    key = named_key
                elif mailed is not None and named_key not in watch['seen']:
                    save('seen', named_key, now)
            _, dropped = _sweep_mail_marks(key, key)
            ref = hashlib.sha256(f'{key}:{row.run}:release-wait:dev'.encode()).hexdigest()[:12]
            subject = ('Recorded issue wait met' if row in issue_targets else
                       f'{"Recorded release wait met: " if late else ""}OS {version} installed on dev')
            body = f'{subject}. Recheck the recorded waits for {row.objective} and continue the work that is ready.'
            desired = letter(row.run, subject, body, ref=ref)
            desired.update(mark=key, release_wait={
                'commit': commit, 'repository': row.repository, 'objective': row.objective,
                'worktree': row.worktree, 'waits': waits,
                **({'trigger': 'issue'} if row in issue_targets else {'trigger': 'named'} if late else {}),
            })
            self._reconcile_or_retarget_sweep_row(native, watch, save, key, dropped, desired)
        unproved = [
            {'repository': repo, 'objective': obj, 'wait': wait_label, 'reason': reason}
            for (repo, obj, wait_label), reason in sorted(context.get('unproved', {}).items())
        ]
        report = {'version': version, 'source_commit': commit, 'mode': 'list-only' if list_only else 'wake',
                  'eligible': [{'repository': row.repository, 'objective': row.objective}
                               for row in [*eligible, *issue_targets]],
                  **({'unproved': unproved} if unproved else {})}
        return context, report

    def activate_release_wakes(self, version, now):
        active, _ = self._watch_control_active()
        if not active:
            return False
        dev = self._dev_release_for_waits()
        if dev is None or dev[0]['version'] != version or dev[1] > now:
            return False
        watch_report = self.load().get('watch') or {}
        report = watch_report.get('release_waits') or {}

        def activate(watch):
            if 'release-wait-active' in watch['seen']:
                return True
            if ((report.get('mode'), report.get('version'), report.get('source_commit'))
                    != ('list-only', version, dev[0]['source_commit'])):
                return False
            watch['seen']['release-wait-active'] = now
            return True

        return watch_change(self.store, activate, now)

    def _release_wait_still_valid(self, native, mail, context, now):
        """False for a changed intent, None when a required observation is unavailable."""
        import om_pod_reads as pod_reads
        from om_peer import Refusal

        meta = mail.get('release_wait')
        if not isinstance(meta, dict):
            return False
        installed = (context or {}).get('installed') or self._read_installed_release()
        if installed is None:
            return None
        issue_trigger = meta.get('trigger') == 'issue'
        if not issue_trigger and meta.get('trigger') != 'named' and meta.get('commit') != installed['source_commit']:
            return False
        active = (context or {}).get('active')
        if active is not True:
            return active
        try:
            dev = self._dev_release_for_waits()
            if dev != (installed, context['dev_at']):
                return None
            rows = self._release_wait_rows(native)
            if rows is None:
                return None
            row = rows.get((meta.get('repository'), meta.get('objective')))
            if row is not None and row.waits is None:
                return None
            if (row is None or row.worktree != meta.get('worktree')
                    or [[w.type, w.value, w.at] for w in row.waits] != meta.get('waits')):
                return False
            if mail['to'] != 'run:' + str(row.run):
                return None  # A changed Run waits for reconciliation of the old send.
            if mail['body'].startswith(f'OS {installed["version"]} installed on dev and edge.'):
                return None  # Reconcile a pre-upgrade send without replaying the old wording.
            if issue_trigger:
                context = {**context, 'now': now, 'closed_issues': {}}
            return ((self._release_wait_ready(native, row, context, mail['epoch'], issue_trigger=True)
                     if issue_trigger else self._release_wait_ready(native, row, context, mail['epoch']))
                    and self._release_wait_recipient(native, row))
        except (OSError, ValueError, pod_reads.Problem, Refusal):
            return None

    def _read_installed_release(self):
        import om_pod_reads as pod_reads
        import om_installed_release as sw
        rel_path = self._release_file if self._release_file is not None else (c.INSTALLED / c.RELEASE_FILE)
        try:
            rel_data = pod_reads.loads(rel_path.read_text(encoding='utf-8'), parse_int=pod_reads._bounded_int)
        except (OSError, ValueError, RecursionError):
            return None
        if not isinstance(rel_data, dict):
            return None
        version = rel_data.get('version')
        source_commit = rel_data.get('source_commit')
        source_tree = rel_data.get('source_tree')
        if (not isinstance(version, str) or not sw.VERSION_RE.fullmatch(version)
                or not isinstance(source_commit, str) or not sw.SHA40_RE.fullmatch(source_commit)):
            return None
        if source_tree is not None and (not isinstance(source_tree, str) or not sw.SHA40_RE.fullmatch(source_tree)):
            return None
        return {'version': version, 'source_commit': source_commit, 'source_tree': source_tree}

    @staticmethod
    def _parse_iso_epoch(raw) -> float | None:
        if not isinstance(raw, str) or not raw:
            return None
        try:
            parsed = dt.datetime.fromisoformat(raw.replace('Z', '+00:00'))
            if parsed.tzinfo is None:
                return None
            ts = parsed.timestamp()
            return ts if math.isfinite(ts) and ts > 0 else None
        except (ValueError, TypeError, OverflowError):
            return None

    def _reconcile_or_retarget_sweep_row(self, native, watch, save, key: str, dropped_key: str,
                                         desired_row: dict) -> None:
        """Enqueue, align, or safely retarget a logical-intent Watch sweep row without replaying ambiguous sends.

        Implements a4.13 & a4.15:
          - If already settled (`key` or `dropped_key` in `watch['seen']`): never re-enqueue.
          - If no pending row: enqueue `desired_row`.
          - If pending row matches `(to, subject, body)`: keep as-is.
          - If pending row has NOT been attempted yet (`no retry_request`): replace cleanly with `desired_row`.
          - If pending row HAS been attempted (`retry_request` present): reconcile via `answer_alert_receipt`:
              * `True` (delivered): settle immediately with `mark=key` (never send a duplicate!).
              * `False` (explicitly absent): proven unsent -> safe to replace with `desired_row` (new `ref`).
              * `None` (ambiguous/pending): keep existing row for reconciliation (never replay!).
        """
        if key in watch['seen'] or dropped_key in watch['seen']:
            return
        existing = watch['rows'].get(key)
        if existing is None:
            save('rows', key, desired_row)
            return
        if (existing.get('to') == desired_row['to']
                and existing.get('subject') == desired_row['subject']
                and existing.get('body') == desired_row['body']
                and existing.get('release_wait') == desired_row.get('release_wait')):
            return
        send = existing.get('send')
        attempted = isinstance(send, dict) and isinstance(send.get('retry_request'), str) and bool(send['retry_request'])
        if not attempted:
            save('rows', key, desired_row)
            return
        receipt = self.answer_alert_receipt(native, existing, send)
        if receipt is True:
            save('rows', key, mark=key)
            return
        if receipt is False:
            save('rows', key, desired_row)
            return
        # Ambiguous/pending send: never overwrite or retarget with a second request ID.

    def _dev_os_lead_run(self):
        return self._project_lead_run('os')

    def _project_lead_state(self, project):
        """Single-observation lead check: running Run str, False when proved absent/invalid, None when unreadable."""
        from om_roles_thin import RUN, RecordError, RoleRecords, placement

        records = RoleRecords(self.store)
        try:
            inventory = records.inspect_rows()
            if not isinstance(inventory, dict) or inventory.get('ok') is not True or inventory.get('errors'):
                return None
            lead = records.get('lead', project, strict=True)
        except (RecordError, OSError, ValueError, st.StoreError):
            return None
        if (not isinstance(lead, dict)
                or lead.get('role') != 'lead'
                or lead.get('project') != project
                or lead.get('state') != 'running'
                or lead.get('pending')
                or lead.get('exit_proof')
                or lead.get('worktree') != placement('lead', project)['worktree']):
            return False
        run = lead.get('run')
        if not isinstance(run, str) or not RUN.fullmatch(run):
            return False
        for other in inventory.get('rows') or ():
            if (other.get('role'), other.get('project')) != ('lead', project) and other.get('run') == run:
                return False
        return run

    def _project_lead_run(self, project):
        """Return the recorded running lead's Run, or None on an unproved seat."""
        state = self._project_lead_state(project)
        return state if isinstance(state, str) else None

    def _watch_ready_unit(self, code, *args, timeout, task_deadline_ns=None, native=None):
        from om_admin_fam_pod import Native, pod_state_env
        from om_peer import Refusal
        import om_pod_reads as pod_reads

        try:
            extra = pod_state_env(home=c.HOME)
            state_dir = pod_reads.pod_objectives_home(home=c.HOME)
            resolved_dir = state_dir.resolve()
        except (OSError, RuntimeError, pod_reads.Problem):
            return {'ok': False, 'code': 'pod_state_home_invalid'}
        # PrivateTmp and the owner unit's hidden paths must never turn an
        # existing Pod objective into an apparently empty objective list.
        hidden = ('/tmp', '/var/tmp', '/run/user', '/run/dbus', '/root', c.HOME / '.ssh')
        if any(state_dir.is_relative_to(path) or resolved_dir.is_relative_to(path) for path in hidden):
            return {'ok': False, 'code': 'pod_state_home_inaccessible'}

        native = native if native is not None else Native('os', store=self.store)
        argv = [PYTHON, '-I', '-B', '-c', code, str(c.INSTALLED / 'lib'), *args]
        unknown = {'ok': False, 'code': 'reservation_unknown'}
        try:
            rc, raw, _ = native.call(argv, write=True, timeout=timeout,
                                     cwd=str(c.HOME / 'dev' / 'os'), env_extra=extra,
                                     **({'task_deadline_ns': task_deadline_ns} if task_deadline_ns is not None else {}))
            if rc != 0 or not isinstance(raw, bytes) or len(raw) > 4096:
                return unknown
            result = pod_reads.loads(raw, parse_int=pod_reads._bounded_int)
        except (OSError, ValueError, TypeError, RecursionError, subprocess.TimeoutExpired, Refusal):
            return unknown
        if isinstance(result, dict) and result.get('ok') is True:
            if (('damaged' not in result or _valid_damaged_records(result['damaged']))
                    and _valid_more(result.get('damaged_more', 0))):
                return result
            return unknown
        if (isinstance(result, dict)
                and {'ok', 'code'}.issubset(result)
                and set(result).issubset({'ok', 'code', 'message', 'damaged', 'damaged_more', 'eligible',
                                           'weekly_recorded', 'weekly_error', 'weekly_error_at', 'passed',
                                           'never_started', 'never_started_more', 'unseen'})
                and _valid_more(result.get('never_started_more', 0))
                and _valid_more(result.get('damaged_more', 0))
                and ('message' not in result or _valid_refusal_message(result['message']))
                and ('damaged' not in result or _valid_damaged_records(result['damaged']))
                and ('unseen' not in result or _valid_unseen(result['unseen']))
                and ('passed' not in result or _valid_passed_restarts(result['passed']))
                and ('never_started' not in result or _valid_never_started(result['never_started']))
                and result['ok'] is False
                and isinstance(result['code'], str) and re.fullmatch(r'[a-z0-9_]{1,48}', result['code'])
                and ('eligible' not in result or (type(result['eligible']) is int and result['eligible'] >= 0))
                and ('weekly_recorded' not in result or type(result['weekly_recorded']) is bool)
                and ('weekly_error' not in result or (isinstance(result['weekly_error'], str)
                                                      and re.fullmatch(r'[A-Za-z0-9_]{1,48}', result['weekly_error'])))):
            return result
        return unknown

    def _watch_install_mail(self):
        from om_release_jobs import reconcile_mail

        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
            reconcile_mail('install')

    POD_WAIT_UNKNOWN_MAX_TRIES = 5
    POD_WAIT_UNKNOWN_MAX_AGE_S = 86400

    @staticmethod
    def _pending_pod_error_notice(exc: Exception, now) -> dict:
        raw_msg = ' '.join(str(exc).split())
        cleaned = re.sub(r'(?:~?/(?:[^\s\'",;:)\]]+))+', '<path>', raw_msg)[:120]
        err_text = f'{type(exc).__name__}: {cleaned}' if cleaned else type(exc).__name__
        key_msg = re.sub(
            r'0x[0-9a-fA-F]+|(?<![0-9A-Za-z])[0-9a-fA-F]{8,}(?:-[0-9a-fA-F]{4,}){0,4}(?![0-9A-Za-z])|\d+',
            '<n>', cleaned,
        )
        key = st.digest(['pending-pod-error', type(exc).__name__, key_msg])[7:39]
        subject = f'OS Watch: Pod retry error ({type(exc).__name__})'
        body = '\n'.join((
            'Release lane Pod retry raised an error during the monitor sweep.',
            f'Error: {err_text}.',
            'Next try: automatic retry on the next monitor sweep.',
            'Inspect per docs/run/MAINTAIN.md.',
        ))
        return {'key': key, 'subject': subject, 'body': body, 'cooldown': 86400, 'queued_at': now}

    @staticmethod
    def _pending_pod_result_notice(res: dict) -> dict | None:
        code = res.get('code')
        if code in ('pod_place_disabled', 'no_pending_pod', 'lock_busy', 'pod_superseded'):
            return None
        pod = res.get('pod') if isinstance(res.get('pod'), dict) else {}
        pstate = str(pod.get('state') or '')
        is_failed = (pstate == 'failed' or res.get('status') == 'FAILED' or code == 'pod_restore_failed')
        is_unfinished = (not is_failed and bool(pod.get('pending')) and pstate == 'unfinished')
        is_waiting = (not is_failed and not is_unfinished and bool(pod.get('pending')) and bool(pod.get('escalate_to_lead')))
        if not (is_failed or is_unfinished or is_waiting):
            return None
        tx_id = str(res.get('transaction_id') or '')
        tx_short = tx_id[:12] or 'unknown'
        phase = str(pod.get('phase') or ('restore' if code == 'pod_restore_failed' else ''))
        action = 'restore' if phase == 'restore' else 'placement'
        blocker = pod.get('blocker') if isinstance(pod.get('blocker'), dict) else {}
        detail = ' '.join(p for p in (
            str(blocker.get('kind') or ''),
            str(blocker.get('name') or ''),
            f'pid {blocker["pid"]}' if blocker.get('pid') is not None else '',
        ) if p)
        status_note = str(pod.get('status_text') or res.get('reason') or code or pstate or 'pending')
        reason = f'{status_note} ({detail})' if detail else status_note
        if is_failed:
            key = st.digest(['pending-pod', tx_id, phase, 'failed', status_note])[7:39]
            subject = f'OS Watch: Pod {action} failed (tx {tx_short})'
            lines = [
                f'Release lane Pod state: failed (phase: {phase or "unknown"}, transaction: {tx_id or "unknown"}).',
                f'Reason: {reason}.',
                'No further automatic retry will run for this transaction; inspect per docs/run/MAINTAIN.md.',
            ]
            return {'key': key, 'subject': subject, 'body': '\n'.join(lines), 'cooldown': None}
        kind = 'unfinished' if is_unfinished else 'waiting'
        first_at = str(pod.get('first_deferred_at') or '')
        key = st.digest(['pending-pod', tx_id, phase, kind, first_at])[7:39]
        wait_s = int(pod.get('wait_seconds') or 0)
        next_try = str(pod.get('next_try') or 'automatic retry on the next monitor sweep')
        bypass_cmd = pod.get('urgent_bypass_command')
        subject = (f'OS Watch: Pod {action} unfinished (tx {tx_short})'
                   if is_unfinished
                   else f'OS Watch: Pod waiting {wait_s}s ({pstate}, tx {tx_short})')
        lines = [
            f'Release lane Pod state: {pstate} (phase: {phase or "unknown"}, transaction: {tx_id or "unknown"}).',
            f'Reason: {reason}.',
            f'Wait duration: {wait_s}s.',
            f'Next try: {next_try}.',
        ]
        if isinstance(bypass_cmd, str) and bypass_cmd.strip():
            lines.append(f'Urgent repair bypass (OS lead word only): {bypass_cmd.strip()}')
        else:
            lines.append('Urgent bypass is not directly available for this state; inspect per docs/run/MAINTAIN.md.')
        return {'key': key, 'subject': subject, 'body': '\n'.join(lines), 'cooldown': None}

    def _queue_pending_pod_notice(self, state, notice: dict, now) -> bool:
        key = notice['key']
        pending = state.get('pod_wait_pending')
        if isinstance(pending, dict) and key in pending:
            return False
        reported = state.get('pod_wait_reported')
        if isinstance(reported, dict) and key in reported:
            last_at = reported[key]
            cooldown = notice.get('cooldown')
            if cooldown is None or (isinstance(last_at, (int, float)) and now - last_at < cooldown):
                return False
        if not isinstance(pending, dict):
            pending = {}
            state['pod_wait_pending'] = pending
        pending[key] = {
            'ref': secrets.token_hex(8),
            'subject': notice['subject'],
            'body': notice['body'],
            'queued_at': notice.get('queued_at', now),
        }
        while len(pending) > 16:
            del pending[min(pending, key=lambda k: (pending[k].get('queued_at', 0) if isinstance(pending[k], dict) else 0))]
        with contextlib.suppress(OSError, st.StoreError):
            self.save(state)
        return True

    def _flush_pending_pod_notices(self, state, now, *, native=None):
        pending = state.get('pod_wait_pending')
        if not isinstance(pending, dict) or not pending:
            return None
        control = self.store.state()
        if control.get('mode') != 'normal' or not control.get('setup') or self.store.foreign():
            return {'status': 'control_inactive'}
        quiet, _ = watch_quiet(self.store)
        lead_run = self._dev_os_lead_run()
        if not lead_run or lead_run in quiet:
            return {'status': 'no_lead'}
        from om_admin_fam_pod import Native, SERVICE_SENDER, send_to_run
        runner = native or Native('os', store=self.store)
        sent_keys, settled_keys, changed = [], [], False

        def _mark_settled(notice_key):
            pending.pop(notice_key, None)
            marks = state.get('pod_wait_reported')
            if not isinstance(marks, dict):
                marks = {}
                state['pod_wait_reported'] = marks
            marks[notice_key] = now
            while len(marks) > 32:
                del marks[min(marks, key=lambda k: marks[k] if isinstance(marks[k], (int, float)) else 0)]

        for key in list(pending):
            entry = pending.get(key)
            if not isinstance(entry, dict) or not isinstance(entry.get('subject'), str) or not isinstance(entry.get('body'), str):
                pending.pop(key, None)
                changed = True
                continue
            ref = str(entry.get('ref') or key)
            outcome = send_to_run(
                runner, lead_run, entry['subject'], entry['body'],
                retry_request=watch_request('pending-pod:' + ref + ':' + lead_run),
                sender_handle=SERVICE_SENDER, wake=True, timeout=OPERATION_MAIL_S,
                task_deadline_ns=time.monotonic_ns() + OPERATION_MAIL_S * 1_000_000_000,
            )
            if outcome.get('state') == 'verified' or outcome.get('code') == 'request_mismatch':
                _mark_settled(key)
                sent_keys.append(key)
                changed = True
            elif outcome.get('code') == 'operation_unknown':
                if entry.get('ref_rotated'):
                    _mark_settled(key)
                    settled_keys.append(key)
                else:
                    tries = (entry.get('unknown_tries') if isinstance(entry.get('unknown_tries'), int) else 0) + 1
                    since = entry.get('unknown_since') if isinstance(entry.get('unknown_since'), (int, float)) else now
                    entry['unknown_tries'] = tries
                    entry['unknown_since'] = since
                    if tries >= self.POD_WAIT_UNKNOWN_MAX_TRIES or now - since >= self.POD_WAIT_UNKNOWN_MAX_AGE_S:
                        entry['ref'] = secrets.token_hex(8)
                        entry['ref_rotated'] = True
                        entry['unknown_tries'] = 0
                changed = True
        if not pending:
            state.pop('pod_wait_pending', None)
        if changed:
            with contextlib.suppress(OSError, st.StoreError):
                self.save(state)
        status = 'reported' if sent_keys else ('settled' if settled_keys else 'send_failed')
        return {'status': status, 'keys': sent_keys, 'to': lead_run}

    def _watch_pending_pod(self, state, now, *, native=None):
        """Retry a pending Pod placement/restore via om_release_lane.resume_pod() and alert the OS lead."""
        import om_release_lane as lane
        if not lane.POD_PLACE_ENABLED:
            return None
        notice, res = None, None
        try:
            res = lane.resume_pod()
        except Exception as exc:
            notice = self._pending_pod_error_notice(exc, now)
        if notice is None and isinstance(res, dict):
            notice = self._pending_pod_result_notice(res)
        if notice is not None:
            self._queue_pending_pod_notice(state, notice, now)
        if state.get('pod_wait_pending'):
            return self._flush_pending_pod_notices(state, now, native=native)
        return None

    def _watch_delivery_pressure(self, epoch):
        import pwd

        from om_delivery_admission import commit_watch_pressure, watch_pressure_witness
        from om_delivery_policy import read_policy
        from om_peer import Refusal
        from om_start_ready import StartReadyEnv, StartReadyRefused

        try:
            with st.admission_budget(seconds=10):
                witness = watch_pressure_witness(self.store, epoch)
                if witness is None:
                    return {'ok': False, 'code': 'watch_inactive'}
                started = time.monotonic_ns()
                deadline = min(started + 8_000_000_000, int(st.admission_deadline() * 1_000_000_000))
                result = self._watch_ready_unit(WATCH_DELIVERY_PRESSURE_CODE, str(epoch), str(deadline),
                                                json.dumps(witness, separators=(',', ':')),
                                                timeout=8, task_deadline_ns=deadline)
                if time.monotonic_ns() >= deadline:
                    return {'ok': False, 'code': 'admission_deadline'}
                proposal = result.pop('proposal', None)
                if result.get('ok') is True and proposal is not None:
                    owner = pwd.getpwnam(c.OWNER)
                    commit_watch_pressure(self.store, StartReadyEnv().resolved_state_dir(), proposal, epoch=epoch,
                                          started_ns=started, deadline_ns=deadline, witness=witness,
                                          owner=owner.pw_uid, group=owner.pw_gid,
                                          policy=read_policy(), boot=c.boot_id())
                return result
        except Refusal as error:
            return {'ok': False, 'code': error.code}
        except StartReadyRefused as error:
            return {'ok': False, 'code': error.code}
        except (OSError, ValueError, st.StoreError):
            return {'ok': False, 'code': 'watch_control_unavailable'}

    def _watch_start_ready(self, epoch, *, quota_state=None, on_accounting_gap=None, project='os'):
        """Start at most one ready coordinator under the monitor service and its existing owner unit."""
        from om_admin_fam_pod import Native
        import om_coordinator_launch as launch
        from om_start_ready import (
            PREPARED_REFUSALS,
            _default_codex_route,
            _is_permanent_coordinator_route,
            watch_lead_worktree,
            watch_receipt_digest,
        )

        def active():
            return self._watch_control_active(epoch)[0]

        def mark_accounting_gap(at=None):
            from om_pod_reads import _bounded_epoch
            now = self.clock()
            if not _bounded_epoch(at) or at > now:
                at = now  # Older owner replies have no observation time.
            if on_accounting_gap is not None:
                on_accounting_gap(at)
                return
            with contextlib.suppress(Exception):
                self._record_watch_pass(at, gap=True, count_pass=False)

        def owner_reply(code, lead, *args, timeout):
            reply = self._watch_ready_unit(code, lead, *args, timeout=timeout)
            if (reply.get('weekly_recorded') is False or reply.get('weekly_error')
                    or (args[:1] == ('--fail',) and reply.get('ok') is not True)):
                mark_accounting_gap(reply.get('weekly_error_at'))
            return reply

        ok_ctl, ctl = self._watch_control_active(epoch)
        if not ok_ctl:
            return {'ok': False, 'code': 'watch_inactive'}
        if self.store is not None:
            import om_orca_maintenance as om
            if om.maint_drain_hold_active(self.store, state=ctl):
                return {'ok': False, 'code': 'maint_drain_hold_active'}
        lead_run = self._dev_os_lead_run() if project == 'os' else self._project_lead_run(project)
        if lead_run is None:
            return {'ok': False, 'code': 'lead_run_unknown'}
        ext_args = self._watch_ext_handoff_args(quota_state)
        prepared, _ = self._prepare_after_look(
            WATCH_READY_START_CODE, lead_run, ext_args, epoch, unit=owner_reply, project=project,
        )
        damaged = prepared.pop('damaged', None)
        damaged_more = prepared.pop('damaged_more', 0)
        valid_damaged = damaged if _valid_damaged_records(damaged) else ()
        valid_more = damaged_more if _valid_more(damaged_more) else 0
        if prepared.get('ok') is False:
            self._name_held_restarts(
                (), (), lead_run, epoch,
                damaged=valid_damaged,
                damaged_more=valid_more,
                start_refusal=prepared,
                project=project,
            )
            return prepared
        if prepared.get('ok') is True and prepared.get('state') == 'none':
            self._name_held_restarts(
                (), (), lead_run, epoch,
                damaged=valid_damaged,
                damaged_more=valid_more,
                clear_start_refusal=True,
                clear_damaged=(valid_more == 0),
                project=project,
            )
            return prepared
        self._name_held_restarts(
            (), (), lead_run, epoch,
            damaged=valid_damaged,
            damaged_more=valid_more,
            clear_damaged=(valid_more == 0),
            project=project,
        )
        issue, terminal = prepared.get('issue'), prepared.get('terminal')
        route = prepared.get('route')
        recorded_tier = prepared.get('recorded_tier')
        if route is None:
            route = _default_codex_route()
        finalized = False

        def finalize_failure(fail_issue, fail_code):
            nonlocal finalized
            if finalized:
                return
            finalized = True
            if type(fail_issue) is int and 1 <= fail_issue <= 9_999_999:
                try:
                    owner_reply(WATCH_READY_START_CODE, lead_run, '--fail', str(fail_issue), str(fail_code), timeout=30)
                    return
                except Exception:
                    pass
            mark_accounting_gap()

        if (prepared.get('state') != 'prepared' or type(issue) is not int or not 1 <= issue <= 9_999_999
                or not launch.valid_coordinator_binding(terminal)
                or not _is_permanent_coordinator_route(route, recorded_tier=recorded_tier)):
            if prepared.get('state') == 'prepared':
                finalize_failure(issue, 'watch_launch_unconfirmed')
            return {'ok': False, 'code': 'watch_launch_unconfirmed'}
        path = c.HOME / 'worktrees' / 'os' / f'issue-{issue}'
        if terminal['worktreePath'] != str(path):
            finalize_failure(issue, 'watch_launch_unconfirmed')
            return {'ok': False, 'code': 'watch_launch_unconfirmed', 'issue': issue}

        try:
            native = Native('os', store=self.store)
            runtime = None

            def local_orca(*words, timeout=None):
                nonlocal runtime
                reply = native.orca(*words, '--environment', 'local', timeout=timeout, bounded_read=True)
                observed = reply.get('_meta', {}).get('runtimeId')
                if not reply.get('ok') or not observed or runtime not in (None, observed):
                    raise launch.Refused('watch_orca_unproved')
                runtime = observed
                return reply['result']

            receipt, error = launch._verify_coordinator_replacement(
                path, terminal, route, native=local_orca,
                deadline=time.monotonic() + launch.COORDINATOR_RECEIPT_TIMEOUT, parent_path=watch_lead_worktree(),
                **({'expected_reserved_tier': recorded_tier} if recorded_tier == 'complex' else {}),
            )
            if receipt is None:
                finalize_failure(issue, error)
                return {'ok': False, 'code': error, 'issue': issue}
            if not active() or self._dev_os_lead_run() != lead_run:
                finalize_failure(issue, 'watch_start_context_changed')
                return {'ok': False, 'code': 'watch_start_context_changed', 'issue': issue}
            terminal_json = json.dumps(terminal)
            receipt_digest = watch_receipt_digest(receipt)
        except Exception as exc:
            finalize_failure(
                issue,
                'watch_start_context_changed' if isinstance(exc, (OSError, ValueError, st.StoreError))
                else 'watch_launch_unconfirmed',
            )
            raise
        result = owner_reply(WATCH_READY_START_CODE, lead_run, str(issue), terminal_json, receipt_digest, timeout=50)
        expected = {'ok': True, 'issue': issue, 'state': 'started'}
        if (isinstance(result, dict) and result.get('ok') is True
                and result.get('issue') == issue and result.get('state') == 'started'
                and type(result.get('issue')) is int):
            self._name_held_restarts((), (), lead_run, epoch, clear_start_refusal=True, project=project)
            return expected
        fail_code = (
            result.get('code')
            if isinstance(result, dict) and result.get('code') in (launch.COORDINATOR_PROMPT_DISTINCT_CODES | PREPARED_REFUSALS)
            else 'watch_launch_unconfirmed'
        )
        if fail_code in START_READY_REFUSAL_MAIL_CODES:
            msg = result.get('message') if isinstance(result, dict) else None
            self._name_held_restarts(
                (), (), lead_run, epoch,
                start_refusal={'ok': False, 'code': fail_code, **({'message': msg} if isinstance(msg, str) else {})},
                project=project,
            )
        return {'ok': False, 'code': fail_code, 'issue': issue}

    def _begin_watch_pass(self, state, now):
        """Persist the latest observation while retaining the loaded marks for the locked write."""
        import om_delivery_admission as admission

        raw = state.get('pending_watch_gaps')
        pending = {}
        if isinstance(raw, dict):
            for week in admission._recent_china_weeks(now, admission.WEEKLY_MAX_WEEKS):
                at = raw.get(week)
                if type(at) in (int, float) and 0 < at <= now and admission.china_iso_week(at) == week:
                    pending[week] = at
        # An older mark may already be committed. It must not hide this sweep if writes fail.
        state['pending_watch_gaps'] = {**pending, admission.china_iso_week(now): now}
        try:
            self.save(state)
        except (OSError, st.StoreError):
            self._record_watch_pass(now, gap=True, pending=pending)
            raise  # The flushed outbox must be durable before Watch proceeds.
        return pending

    def _record_watch_pass(self, now, *, gap=False, count_pass=True, pending=None):
        """Reconcile interrupted observations and this pass in the same locked weekly write."""
        import om_delivery_admission as admission

        def update(w):
            counters = admission.validate_weekly_counters(w.get('weekly_counters'))
            for week, at in (pending or {}).items():
                bucket = counters['weeks'].get(week, {}) if counters else {}
                # A failed replace may have committed. Never replay a pass or a launch.
                if (bucket.get('last_pass_at') or 0) < at:
                    counters = admission.record_weekly_pass(counters, now=at, gap=True)
            current = counters['weeks'].get(admission.china_iso_week(now), {}) if counters else {}
            if gap is not None and (not count_pass or (current.get('last_pass_at') or 0) < now):
                counters = admission.record_weekly_pass(counters, now=now, gap=gap, count_pass=count_pass)
            w['weekly_counters'] = counters

        try:
            watch_change(self.store, update, now)
            return True
        except (OSError, ValueError, st.StoreError):
            print('om-monitor: weekly delivery counters unavailable', file=sys.stderr)
            return False

    def _finish_watch_pass(self, state, now, pending, gap):
        # A stopped Watch or a sweep outside the monitor service has no current observation.
        # Reconcile earlier failures even when this sweep has no automatic start to measure.
        if gap is None:
            state['pending_watch_gaps'] = pending
        if gap is not None or pending:
            if not self._record_watch_pass(now, gap=gap, pending=pending):
                return False
        state.pop('pending_watch_gaps', None)
        return True

    def _watch_restart_stopped(self, epoch, *, quota_state=None):
        """Restart at most one stopped coordinator; `passed` names the ones refused before it (#1334)."""
        passed = []
        result = self._watch_restart_next(epoch, passed, quota_state=quota_state)
        return {**result, 'passed': passed} if passed else result

    def _look_for_old_tabs(self, worktree, project, epoch=None, *, beside=None):
        """Watch's own look at `worktree` before its owner unit may open a coordinator tab there (#1304 R1.10).

        That unit sees no process of another seat, so it cannot prove that a tab ended. Here every old coordinator tab is
        closed with that proof, or it stays, and then nothing opens. `beside` is the live seat that the start replaces.
        `tabs` names every tab that was looked at. With `code` and `detail`, which say why nothing may open, it names only
        the tabs that stand in the way; none are named when the look itself failed."""
        import om_coordinator_launch as launch
        from om_admin_fam_pod import Native
        from om_orca_names import ORCA_SNAPSHOT_LIMIT, _rows
        from om_peer import Refusal
        from om_roles_thin import RoleProblem

        native, tabs = Native(project, store=self.store), []
        here = ('terminal', 'list', '--worktree', 'path:' + str(worktree))

        def local_orca(*words, timeout=None):
            # Orca refuses the path of a removed folder, so the tabs of this one are picked from the whole list.
            asked = ('terminal', 'list', '--limit', str(ORCA_SNAPSHOT_LIMIT)) if words == here else words
            reply = native.orca(*asked, '--environment', 'local', timeout=timeout or 30, bounded_read=True)
            if not reply.get('ok'):
                raise launch.Refused('watch_orca_unproved')
            if words != here:
                return reply['result']
            rows = [row for row in _rows(reply['result'], 'terminals') if row.get('worktreePath') == str(worktree)]
            return dict(reply['result'], terminals=rows, totalCount=len(rows))

        def still_on():
            if not self._watch_control_active(epoch)[0]:
                raise launch.Refused('watch_inactive')

        try:
            rows = local_orca(*here)['terminals']
            tabs = [row['handle'] for row in rows]
            live = next((row for row in rows if row['handle'] == beside and row.get('connected') is True), None)
            if any(row is not live for row in rows):
                launch._close_old_coordinator_tabs(pathlib.Path(worktree), project, local_orca, adapter=native, beside=live,
                                                   effect_check=still_on)
        except (launch.Refused, RoleProblem, Refusal, OSError, ValueError, KeyError, TypeError,
                subprocess.SubprocessError) as error:
            detail = str(getattr(error, 'detail', None) or error)
            return {'tabs': [tab for tab in tabs if tab != beside and tab in detail],
                    'code': getattr(error, 'code', None) or type(error).__name__, 'detail': detail[:400]}
        return {'tabs': tabs}

    def _stuck_jobs(self, change=lambda kept: None):
        """The jobs that Watch leaves out because an old tab stays open, kept between sweeps for at most a day.

        After that day the job is found again if it still waits, so one that is done does not stay here."""
        now = self.clock()

        def mutate(watch):
            kept = watch.get('stuck_tabs')
            kept = {job: row for job, row in (kept.items() if isinstance(kept, dict) else ())
                    if isinstance(row, dict) and _valid_unseen({'job': job, 'worktree': row.get('worktree')})
                    and all(type(row.get(name)) in (int, float) for name in ('since', 'looked', *({'unread'} & set(row))))
                    and 0 <= now - row['since'] < WATCH_STUCK_SECONDS}
            change(kept)
            watch['stuck_tabs'] = kept
            if not kept:
                del watch['stuck_tabs']
            return copy.deepcopy(kept)

        with contextlib.suppress(OSError, ValueError, st.StoreError):
            return watch_change(self.store, mutate, now)
        return {}

    def _look_at_stuck_jobs(self, epoch):
        """Look again at the jobs left out before, the longest unseen first. Returns them all, and those to name in a mail.

        A live coordinator there needs no start, and somebody may have started it after the first mail. So its job stays
        left out without another mail, until that tab ends or the day is over."""
        began, still = time.monotonic(), {}
        for job, row in sorted(self._stuck_jobs().items(), key=lambda item: item[1]['looked']):
            if self.clock() - row['looked'] < WATCH_LOOK_AGAIN_SECONDS or time.monotonic() - began > WATCH_LOOK_AGAIN_SECONDS / 4:
                break
            found = self._look_for_old_tabs(row['worktree'], 'os', epoch)
            if found.get('code') == 'watch_inactive':
                break
            if 'code' in found:
                now = self.clock()
                unread = now if found['tabs'] else row.get('unread', now)      # The first failed look in a row.
                if found['code'] not in ('coordinator_active', 'coordinator_tab_waking'):
                    still[job] = {**found, 'job': job, 'worktree': row['worktree'], 'made': False, 'since': unread}
                seen = {'worktree': row['worktree'], 'since': row['since'], 'looked': now,
                        **({} if found['tabs'] else {'unread': unread})}
                self._stuck_jobs(lambda kept: kept.update({job: seen}))
            else:
                self._stuck_jobs(lambda kept: kept.pop(job, None))
        return sorted(self._stuck_jobs()), list(still.values())

    def _prepare_after_look(self, code, lead_run, ext_args, epoch, *, unit=None, project='os'):
        """Ask the owner unit to prepare one coordinator; look at each worktree it names, then ask again.

        A job whose old tab stays open is left out, here and in the next sweeps, until a look finds that tab gone. So
        one stuck tab stops nobody else. Returns the unit's last answer and the jobs newly left out."""
        began = time.monotonic()
        skip, again = self._look_at_stuck_jobs(epoch)
        look, looked, stuck = {'seen': [], 'skip': skip}, set(), []

        def ask():
            words = (*(ext_args or ('null',)), json.dumps(look)) if look['seen'] or look['skip'] else ext_args
            left = 180 - (time.monotonic() - began)
            return dict((unit or self._watch_ready_unit)(code, lead_run, *words, timeout=int(min(120, max(60, left)))))

        answer = ask()
        while answer.get('ok') is False and (unseen := answer.pop('unseen', None)):
            job, worktree = unseen['job'], unseen['worktree']
            if job in looked or unseen.get('made'):
                found = {'tabs': [], 'code': 'coordinator_tabs_unseen', 'detail': 'A new tab opened there during the start.'}
            else:
                found = self._look_for_old_tabs(worktree, project, epoch)
            looked.add(job)
            if found.get('code') == 'watch_inactive':
                answer = {'ok': False, 'code': 'watch_inactive'}
                break
            if 'code' in found:
                now = self.clock()
                stuck.append({**found, 'job': job, 'worktree': worktree, 'made': unseen.get('made') is True, 'since': now})
                look['skip'].append(job)
                if not unseen.get('made'):
                    seen = {'worktree': worktree, 'since': now, 'looked': now, **({} if found['tabs'] else {'unread': now})}
                    self._stuck_jobs(lambda kept: kept.update({job: seen}))
            else:
                look['seen'].extend(found['tabs'])
            # The first look is always used. After that a stuck job may wait: the next sweep goes on behind it.
            if len(looked) > 1 and time.monotonic() - began >= WATCH_LOOK_SECONDS * (1 if 'code' in found else 2):
                break
            earlier = answer.get('passed') or []
            answer = ask()
            if earlier := [row for row in earlier if row not in (answer.get('passed') or [])]:
                answer['passed'] = [*earlier, *(answer.get('passed') or [])]
        self._name_held_restarts((), (), lead_run, epoch, stuck=[*again, *stuck])
        return answer, stuck

    def _name_held_restarts(self, passed, never_started, lead_run, epoch, *, stuck=(), more=0,
                            damaged=(), damaged_more=0, start_refusal=None,
                            clear_start_refusal=False, clear_damaged=False, project='os'):
        """Tell the lead why a coordinator is not started; the next sweep sends it.

        An old tab is still open, or the job has no Run and no launch record that lets Watch start it (#1304, once in
        eight days). Damaged start-ready records and allowlisted start-ready refusals (#255) are also tracked as active
        reasons outside the expiring delivery marks so an unchanged reason never repeats after eight days."""
        persistent_mails: list[tuple[str, tuple[str, ...], str, str]] = []
        for row in damaged:
            persistent_mails.append((
                f"damaged:{row['record']}",
                ('damaged-record', project, row['record'], 'damaged_record'),
                f"issue-{row['issue']} skipped: damaged start-ready record",
                f"Watch skipped issue-{row['issue']} in {project} because start-ready record "
                f"{row['record']} is damaged ({row['detail']}). That issue will not be started "
                f"twice; other ready issues still start."
                + (f" {damaged_more} more damaged start-ready records are not named." if damaged_more else ''),
            ))
        if isinstance(start_refusal, dict) and start_refusal.get('ok') is False:
            code = start_refusal.get('code')
            if isinstance(code, str) and code in START_READY_REFUSAL_MAIL_CODES:
                reason = start_refusal.get('message')
                reason_text = reason.strip() if isinstance(reason, str) and reason.strip() else code
                persistent_mails.append((
                    f'refusal:{code}',
                    ('start-ready-refused', project, code, 'state_dir_unreadable'),
                    f'automatic starts stopped for {project}: {code}',
                    f'Watch could not run automatic ready-issue starts for {project} ({code}): '
                    f'{reason_text}. Automatic starts remain refused until this is fixed.',
                ))
        if persistent_mails or clear_start_refusal or clear_damaged:
            def sync_persistent(watch):
                all_active = _clean_start_ready_active(watch.get('start_ready_active'))
                proj_active = dict(all_active.get(project) or {})
                active_ids = {rid for rid, _, _, _ in persistent_mails}
                if clear_start_refusal:
                    for rid in [k for k in proj_active if k.startswith('refusal:') and k not in active_ids]:
                        proj_active.pop(rid, None)
                if clear_damaged:
                    for rid in [k for k in proj_active if k.startswith('damaged:') and k not in active_ids]:
                        proj_active.pop(rid, None)
                for rid, named, subject, body in persistent_mails:
                    active_id = st.digest(list(named))[7:39]
                    if proj_active.get(rid) == active_id:
                        continue
                    proj_active[rid] = active_id
                    key = 'seat-blocked:' + st.digest([lead_run, *named])[7:39]
                    _, dropped = _sweep_mail_marks(key, key)
                    if key not in watch['rows'] and key not in watch['seen'] and dropped not in watch['seen']:
                        ref = st.digest([key, lead_run])[7:19]
                        watch['rows'][key] = {
                            'state': 'sending', 'to': 'run:' + lead_run, 'epoch': epoch, 'ref': ref,
                            'mark': key, 'wake': True,
                            'subject': f'OS Watch: {subject} · {ref[:6]}', 'body': body,
                        }
                if proj_active:
                    all_active[project] = dict(list(proj_active.items())[-START_READY_ACTIVE_MAX:])
                else:
                    all_active.pop(project, None)
                if all_active:
                    watch['start_ready_active'] = dict(list(all_active.items())[-START_READY_ACTIVE_MAX:])
                else:
                    watch.pop('start_ready_active', None)

            with contextlib.suppress(OSError, ValueError, TypeError, st.StoreError):
                watch_change(self.store, sync_persistent, self.clock())

        mails = []
        for row in stuck:
            if not row['tabs'] and not row['made'] and self.clock() - row['since'] < WATCH_UNREAD_SECONDS:
                continue
            tabs = ', '.join(row['tabs']) or 'none could be named'
            mails.append(((row['job'], 'stuck tab', row['worktree'], *sorted(row['tabs'])),
                          f"{row['job']} has no new coordinator: a tab stands in the way",
                          f"Watch started no coordinator for {row['job']}, so there is never a second one. "
                          f"Tab in the way in {row['worktree']}: {tabs}. Reason: {row['detail']} ({row['code']}). "
                          + ('Watch had just made this folder and starts nothing in a folder that exists. If nobody works '
                             'there, remove the folder; Watch then starts the job by itself.' if row['made'] else
                             'Look at the tab. If nobody works in it, close it; Watch looks again in the next sweeps '
                             'and then starts the coordinator by itself.')))
        for row in passed:
            if tab := row.get('tab'):
                mails.append(((row['objective'], tab['handle'], 'exited tab'),
                              f"{row['objective']} cannot restart: an old tab is open",
                              f"The coordinator of {row['objective']} has stopped: no agent runs in its tab {tab['handle']}. "
                              f"That tab is still open in {tab['worktree']}, so Watch does not start a new one "
                              f"({row['code']}). Look at the tab. If nothing runs in it, close it; "
                              'Watch then restarts the coordinator by itself.'))
        for objective in never_started:
            mails.append(((objective, 'never started'), f'{objective} has no Run, so Watch starts no coordinator',
                          f'The open job {objective} has no Run, so nothing says which coordinator holds it. One may work '
                          'on it from another folder. Watch therefore starts none now (restart_never_started). '
                          'If a coordinator holds it, its first `pod dispatch` gives the job its Run. If nobody does, '
                          'start one there or drop the job.'
                          + (f' {more} more open jobs without a Run are not named in these mails.' if more else '')))
        for named, subject, body in mails:
            key = 'seat-blocked:' + st.digest([lead_run, *named])[7:39]
            _, dropped = _sweep_mail_marks(key, key)
            ref = st.digest([key, lead_run])[7:19]
            mail = {'state': 'sending', 'to': 'run:' + lead_run, 'epoch': epoch, 'ref': ref, 'mark': key, 'wake': True,
                    'subject': f'OS Watch: {subject} · {ref[:6]}', 'body': body}

            def add(watch, key=key, dropped=dropped, mail=mail):
                if key not in watch['rows'] and key not in watch['seen'] and dropped not in watch['seen']:
                    watch['rows'][key] = mail

            with contextlib.suppress(OSError, ValueError, TypeError, st.StoreError):
                watch_change(self.store, add, self.clock())

    def _watch_restart_next(self, epoch, passed, *, quota_state=None):
        """Restart at most one dead or absent refused coordinator under the monitor service and its existing owner unit."""
        from om_admin_fam_pod import Native
        import om_coordinator_launch as launch
        from om_resume_stopped import OBJECTIVE_ID_RE
        from om_start_ready import (
            PREPARED_REFUSALS,
            _default_codex_route,
            _is_permanent_coordinator_route,
            watch_receipt_digest,
        )

        def active():
            return self._watch_control_active(epoch)[0]

        ok_ctl, ctl = self._watch_control_active(epoch)
        if not ok_ctl:
            return {'ok': False, 'code': 'watch_inactive'}
        if self.store is not None:
            import om_orca_maintenance as om
            if om.maint_drain_hold_active(self.store, state=ctl):
                return {'ok': False, 'code': 'maint_drain_hold_active'}
        lead_run = self._dev_os_lead_run()
        if lead_run is None:
            return {'ok': False, 'code': 'lead_run_unknown'}
        ext_args = self._watch_ext_handoff_args(quota_state)
        prepared, stuck = self._prepare_after_look(WATCH_RESTART_STOPPED_CODE, lead_run, ext_args, epoch)
        refused_before = prepared.pop('passed', None)
        never_started, more = prepared.pop('never_started', None), prepared.pop('never_started_more', 0)
        if isinstance(refused_before, list):        # More than one answer may be joined here, so each row is checked alone.
            passed.extend(row for row in refused_before if _valid_passed_restarts([row]))
        self._name_held_restarts(passed, never_started if _valid_never_started(never_started) else (), lead_run, epoch,
                                 more=more if _valid_more(more) else 0)
        passed.extend({'objective': row['job'], 'code': row['code']} for row in stuck)
        if prepared.get('ok') is False or prepared == {'ok': True, 'state': 'none'}:
            return prepared
        objective = prepared.get('objective')
        raw_worktree = prepared.get('worktree')
        terminal = prepared.get('terminal')
        route = prepared.get('route')
        if route is None:
            route = _default_codex_route()
        worktrees_parent = c.HOME / 'worktrees' / 'os'
        path = pathlib.Path(raw_worktree) if isinstance(raw_worktree, str) and raw_worktree.startswith('/') else None
        expected_reserved = prepared.get('reserved_tier')
        recorded_tier = prepared.get('recorded_tier')
        route_ok = _is_permanent_coordinator_route(route, recorded_tier=recorded_tier)
        if not route_ok and launch.valid_coordinator_route(route) and expected_reserved in ('standard', 'complex') and path is not None:
            stored_prev = launch._latest_stored_coordinator_receipt_route(path)
            if (stored_prev is not None and dict(stored_prev) == dict(route)
                    and launch._route_approved_out_of_chain(stored_prev)
                    and launch._route_reserved_tier(stored_prev) == expected_reserved):
                route_ok = True
        if (prepared.get('state') != 'prepared'
                or not isinstance(objective, str) or not OBJECTIVE_ID_RE.fullmatch(objective)
                or path is None or path.parent != worktrees_parent or not path.name or path.name in ('.', '..')
                or not launch.valid_coordinator_binding(terminal)
                or terminal['worktreePath'] != str(path)
                or not route_ok):
            return {'ok': False, 'code': 'watch_restart_unconfirmed'}

        native = Native('os', store=self.store)
        runtime = None

        def local_orca(*words, timeout=None):
            nonlocal runtime
            reply = native.orca(*words, '--environment', 'local', timeout=timeout, bounded_read=True)
            observed = reply.get('_meta', {}).get('runtimeId')
            if not reply.get('ok') or not observed or runtime not in (None, observed):
                raise launch.Refused('watch_orca_unproved')
            runtime = observed
            return reply['result']

        expected_reserved = (
            prepared.get('reserved_tier')
            if prepared.get('reserved_tier') in ('standard', 'complex')
            else 'complex' if recorded_tier == 'complex' else None
        )
        receipt, error = launch._verify_coordinator_replacement(
            path, terminal, route, native=local_orca,
            deadline=time.monotonic() + launch.COORDINATOR_RECEIPT_TIMEOUT,
            **({'expected_reserved_tier': expected_reserved} if expected_reserved is not None else {}),
        )
        if receipt is None:
            return {'ok': False, 'code': error, 'objective': objective}
        if not active() or self._dev_os_lead_run() != lead_run:
            return {'ok': False, 'code': 'watch_restart_context_changed', 'objective': objective}
        result = self._watch_ready_unit(
            WATCH_RESTART_STOPPED_CODE, lead_run, objective, json.dumps(terminal),
            watch_receipt_digest(receipt), *ext_args, timeout=50,
        )
        expected = {'ok': True, 'objective': objective, 'state': 'restarted'}
        if result == expected and result['ok'] is True:
            return expected
        fail_code = (
            result.get('code')
            if isinstance(result, dict) and result.get('code') in (
                launch.COORDINATOR_PROMPT_DISTINCT_CODES | PREPARED_REFUSALS
                | {'max_auto_handoffs_reached', 'watch_restart_state_unreadable'}
            )
            else 'watch_restart_unconfirmed'
        )
        return {'ok': False, 'code': fail_code, 'objective': objective}

    def _director_mail_runs(self):
        from om_roles_thin import RUN, RoleRecords

        director = RoleRecords(self.store).get('director', strict=True)
        run = director.get('run') if director else None
        if not isinstance(run, str) or not RUN.fullmatch(run):
            return None, None
        return run, run if self._mail_role_available(director) else None

    def answer_alert_target(self):
        _, target = self._director_mail_runs()
        return 'run:' + target if target else None

    def owed_follow_up_alerts(self, watch, save, letter, now):
        from om_telegram_results import ResultStore

        overdue = ResultStore(self.store.root / 'telegram-results').overdue_follow_ups(now)
        for key in list(watch['seen']):
            if key.startswith(FOLLOW_UP_PREFIX) and key.removeprefix(FOLLOW_UP_PREFIX) not in overdue:
                save('seen', key)
        pending = [(ident, thread) for ident, thread in overdue.items()
                   if FOLLOW_UP_PREFIX + ident not in watch['seen'] and FOLLOW_UP_PREFIX + ident not in watch['rows']]
        if pending and (target := self.answer_alert_target()):
            for ident, thread in pending:
                body = (f'A follow-up to Telegram message {thread} is overdue. Send the next completed part '
                        f'with --reply-to {thread}. Keep --follow-up-owed if more is still due.')
                save('rows', FOLLOW_UP_PREFIX + ident, letter(target.removeprefix('run:'), 'follow-up overdue', body))
        return overdue

    _DEFINITIVE_REFUSAL_REASONS = {
        'sender_changed': 'recorded agent identity changed',
        'run_moved_to_other_terminal': 'recorded asking Run moved to a different terminal',
        'pane_mismatch': 'sender terminal pane does not match current Run',
        'worktree_outside_roots': 'sender worktree is outside registered roots',
        'repository_unregistered': 'sender repository is not registered',
        'repository_mismatch': 'sender repository does not match recorded seat',
        'objective_mismatch': 'sender objective does not match recorded seat',
        'thread_seat_mismatch': 'recorded thread does not match live sender terminal',
        'role_mismatch': 'sender role seat does not match recorded seat',
        'role_conflict': 'current Run belongs to a different role seat',
        'role_not_running': 'recorded role seat is not running',
        'role_moved': 'recorded role seat moved to a different terminal',
        'recipient_changed': 'current Run moved before send',
    }

    @classmethod
    def final_refused_answer(cls, row, epoch):
        from om_owner_requests import is_orphaned_answer, ordinary_asked_card, verified_answer_evidence

        answered_at = row.get('answered_at')
        delivery = row.get('delivery') or {}
        if not (row.get('epoch') == epoch and row.get('answer') is not None and not row.get('compacted_at')
                and not delivery.get('invalidated') and delivery.get('receipt') is None
                and not row.get('orphan_retirement') and not delivery.get('orphaned')
                and delivery.get('final') is True
                and type(answered_at) in (int, float)
                and verified_answer_evidence(row) and ordinary_asked_card(row) and not is_orphaned_answer(row)):
            return False
        return (row.get('state') in ('answered', 'unknown')
                or (row.get('state') == 'superseded' and bool(delivery.get('send_refused'))))

    def answer_still_final_refused(self, ident, epoch):
        from om_owner_requests import Requests

        requests = Requests(self.store)
        with self.store.lock():
            try:
                row = requests._read(ident, strict=True)
            except FileNotFoundError:
                return False
        return row.get('id') == ident and self.final_refused_answer(row, epoch)

    @classmethod
    def overdue_answer(cls, row, epoch, now):
        from om_work.status import ANSWER_OVERDUE_SECONDS
        from om_owner_requests import is_orphaned_answer, ordinary_asked_card, recipient_retry_at, verified_answer_evidence

        if cls.final_refused_answer(row, epoch):
            return False
        answered_at = row.get('answered_at')
        delivery = row.get('delivery') or {}
        if not (row.get('epoch') == epoch and row.get('state') in ('answered', 'unknown')
                and row.get('answer') is not None and not row.get('compacted_at')
                and not delivery.get('invalidated') and delivery.get('receipt') is None
                and not row.get('orphan_retirement')
                and type(answered_at) in (int, float) and answered_at <= now - ANSWER_OVERDUE_SECONDS
                and verified_answer_evidence(row) and ordinary_asked_card(row) and not is_orphaned_answer(row)):
            return False
        scheduled = recipient_retry_at(delivery)
        if scheduled is None or delivery.get('final'):
            return True
        # Give the scheduled identity retry time to run, with a fixed cap on the delay.
        return now >= min(scheduled, answered_at + 2 * ANSWER_OVERDUE_SECONDS) + 60

    @staticmethod
    def orphaned_answer_alertable(row, epoch):
        from om_owner_requests import is_orphaned_answer, ordinary_asked_card, verified_answer_evidence

        answered_at = row.get('answered_at')
        return (row.get('epoch') == epoch and is_orphaned_answer(row)
                and row.get('answer') is not None and not row.get('compacted_at')
                and verified_answer_evidence(row) and ordinary_asked_card(row)
                and type(answered_at) in (int, float))

    def answer_still_overdue(self, ident, epoch, now):
        from om_owner_requests import Requests

        requests = Requests(self.store)
        with self.store.lock():
            try:
                row = requests._read(ident, strict=True)
            except FileNotFoundError:
                return False
        return row.get('id') == ident and self.overdue_answer(row, epoch, now)

    def answer_still_orphaned(self, ident, epoch, now):
        from om_owner_requests import Requests

        requests = Requests(self.store)
        with self.store.lock():
            try:
                row = requests._read(ident, strict=True)
            except FileNotFoundError:
                return False
        return row.get('id') == ident and self.orphaned_answer_alertable(row, epoch)

    def answer_ended(self, ident):
        from om_owner_requests import SETTLED, Requests

        requests = Requests(self.store)
        with self.store.lock():
            try:
                row = requests._read(ident, strict=True)
            except FileNotFoundError:
                return True
        if row.get('id') != ident or row.get('state') not in SETTLED:
            return False
        if row.get('state') == 'superseded':
            delivery = row.get('delivery') or {}
            if (delivery.get('final') is True and bool(delivery.get('send_refused'))
                    and delivery.get('receipt') is None and not delivery.get('orphaned')
                    and not delivery.get('invalidated') and not row.get('orphan_retirement')
                    and row.get('answer') is not None):
                return False
        return True

    @staticmethod
    def verified_owner_wait_answer(row, epoch, now):
        from om_owner_requests import consulting, ordinary_asked_card, reply_source_valid

        media = row.get('answer_media_paths') if isinstance(row, dict) else None
        has_media = (isinstance(media, list) and bool(media)
                     and all(isinstance(p, str) and bool(p.strip()) for p in media))
        if (not isinstance(row, dict) or type(epoch) is not int
                or type(row.get('epoch')) is not int or row.get('epoch') != epoch
                or row.get('state') not in ('answered', 'unknown') or not isinstance(row.get('answer'), str)
                or (not row['answer'].strip() and not has_media)
                or row.get('compacted_at') or consulting(row)
                or row.get('decision_origin') or row.get('decision_seal')
                or not ordinary_asked_card(row)):
            return False
        delivery = row.get('delivery')
        if (not isinstance(delivery, dict) or delivery.get('invalidated')
                or delivery.get('final') or delivery.get('receipt') is not None):
            return False
        answer_source = row.get('answer_source')
        if not reply_source_valid(answer_source):
            return False
        card = row.get('card')
        if (not isinstance(card, dict) or card.get('status') != 'sent'
                or not isinstance(card.get('nonce'), str)
                or not re.fullmatch(r'[A-Za-z0-9_-]{22}', card['nonce'])
                or type(card.get('message_id')) is not int or card['message_id'] <= 0
                or type(card.get('owner')) is not int or card['owner'] <= 0
                or answer_source['message_id'] < card['message_id']):
            return False
        if (answer_source['message_id'] == card['message_id']
                and (not isinstance(row.get('options'), list) or row['answer'] not in row['options'])):
            return False
        created_at, answered_at = row.get('created_at'), row.get('answered_at')
        return (type(created_at) in (int, float) and math.isfinite(created_at)
                and type(answered_at) in (int, float) and math.isfinite(answered_at)
                and 0 < created_at <= answered_at <= now
                and answered_at <= now - OWNER_WAIT_ANSWER_WAKE_SECONDS)

    @staticmethod
    def _valid_project_worktree(worktree, project):
        if not isinstance(worktree, str) or not worktree.startswith('/') or '\x00' in worktree:
            return False
        path = pathlib.PurePosixPath(worktree)
        if str(path) != worktree or '..' in path.parts or '.' in path.parts:
            return False
        dev_root = pathlib.PurePosixPath(str(c.HOME / 'dev' / project))
        worktrees_root = pathlib.PurePosixPath(str(c.HOME / 'worktrees' / project))
        return path == dev_root or (path.parent == worktrees_root and bool(path.name))

    @staticmethod
    def _owner_wait_recipient_matches(pod_row, card_row, *, quiet, now, allow_different_worktree=False):
        from om_admin_fam_git import repo_of
        from om_owner_requests import HANDLE
        import om_pod_reads as pod_reads

        ident = card_row.get('id')
        if (not isinstance(pod_row, pod_reads.Row) or pod_row.problem is not None
                or not isinstance(pod_row.waits, tuple)
                or not isinstance(pod_row.run, str) or not pod_reads.RUN.fullmatch(pod_row.run)
                or pod_row.run in quiet
                or not isinstance(pod_row.worktree, str) or not pod_row.worktree.startswith('/')):
            return False
        has_wait = any(
            isinstance(wait, pod_reads.Wait) and wait.objective == pod_row.objective
            and wait.type == 'owner' and wait.value == ident
            and type(wait.at) in (int, float) and math.isfinite(wait.at) and 0 < wait.at <= now
            for wait in pod_row.waits
        )
        if not has_wait:
            return False
        thread = card_row.get('thread')
        source = card_row.get('source')
        if not isinstance(thread, dict) or not isinstance(source, dict):
            return False
        project = thread.get('project')
        if not isinstance(project, str) or not c.REPO.fullmatch(project) or thread.get('host') != 'local':
            return False
        recorded_run = source.get('answer_run')
        if not isinstance(recorded_run, str) or not pod_reads.RUN.fullmatch(recorded_run) or pod_row.run != recorded_run:
            return False
        observed = source.get('observed')
        if not isinstance(observed, dict):
            return False
        handle = observed.get('handle')
        incarnation = observed.get('incarnationId')
        worktree = observed.get('worktreePath')
        worktree_ok = (
            Monitor._valid_project_worktree(pod_row.worktree, project)
            if allow_different_worktree
            else pod_row.worktree == worktree
        )
        if (not isinstance(handle, str) or not HANDLE.fullmatch(handle)
                or not isinstance(incarnation, str) or not incarnation
                or not isinstance(worktree, str) or not worktree.startswith('/')
                or observed.get('executionHostId') != 'local'
                or thread.get('terminal') != handle or thread.get('incarnation') != incarnation
                or not worktree_ok):
            return False
        try:
            expected_repo = repo_of(project)
        except Exception:
            return False
        return pod_reads._in(pod_row, expected_repo)

    def _wake_waiting_owner_answers(self, native, watch, save, now, epoch, requests, quiet, read_time):
        from om_admin_fam_pod import Native
        from om_owner_requests import IDENT, Service
        from om_peer import Refusal
        import om_pod_reads as pod_reads

        candidates = [
            row for row in requests.rows()
            if (isinstance(row.get('id'), str) and IDENT.fullmatch(row['id'])
                and (OWNER_WAIT_WAKE_PREFIX + row['id']) not in watch['seen']
                and self.verified_owner_wait_answer(row, epoch, now))
        ]
        if not candidates:
            return 0
        timeout = read_time()
        if timeout < 0.001:
            return 0
        try:
            pod_rows = native.pod_objectives(timeout=timeout)
        except (pod_reads.Problem, Refusal, OSError, ValueError, TimeoutError):
            return 0
        if (not isinstance(pod_rows, list)
                or any(not isinstance(r, pod_reads.Row) or r.problem is not None for r in pod_rows)
                or len({(r.repository, r.objective) for r in pod_rows}) != len(pod_rows)):
            return 0
        waiters = {}      # The reader gives a wait only to the one objective it belongs to; one in doubt has none.
        for pod_row in pod_rows:
            for wait in pod_row.waits or ():
                if isinstance(wait, pod_reads.Wait) and wait.type == 'owner':
                    waiters.setdefault(wait.value, []).append(pod_row)
        woken = 0
        for row in candidates:
            if read_time() < 0.001:
                break
            ident = row['id']
            matched = waiters.get(ident) or []
            if len(matched) != 1:
                continue
            if not self._owner_wait_recipient_matches(matched[0], row, quiet=quiet, now=now,
                                                      allow_different_worktree=True):
                continue
            project = row['thread']['project']
            try:
                observer = native if project == 'os' else Native(project, store=self.store)
                result = Service(self.admin(), native=observer, clock=lambda: now).deliver(ident)
            except Exception:
                continue
            if (isinstance(result, dict) and result.get('state') == 'delivered'
                    and isinstance(result.get('delivery'), dict)
                    and result['delivery'].get('receipt') is not None):
                save('seen', OWNER_WAIT_WAKE_PREFIX + ident, now)
                woken += 1
        return woken

    def _pod_afk_quiet_runs(self):
        """Return non-running role Runs from a verified role inventory, or None when unreadable."""
        from om_roles_thin import RecordError, RoleRecords

        try:
            inventory = RoleRecords(self.store).inspect_rows()
        except (RecordError, OSError, ValueError, st.StoreError):
            return None
        if not isinstance(inventory, dict) or inventory.get('ok') is not True or inventory.get('errors'):
            return None
        return {r.get('run') for r in (inventory.get('rows') or ()) if r.get('state') != 'running'} - {None}

    def _pod_afk_lead_state(self, project):
        """Return running lead Run str, False when role store is readable with no valid lead, or None when unreadable."""
        if '_project_lead_run' in self.__dict__ or type(self)._project_lead_run is not Monitor._project_lead_run:
            run = self._project_lead_run(project)
            if run is not None:
                return run
            return None if self._pod_afk_quiet_runs() is None else False
        return self._project_lead_state(project)

    _LEAD_STATE_UNSET = object()

    def _pod_afk_select_target(self, project, asker_run, quiet, lead_state=_LEAD_STATE_UNSET):
        """Return (target_run, role) for AFK select, (False, None) when none can select, or (None, None) when unreadable."""
        from om_peer import Refusal
        from om_roles_thin import RecordError

        lead = self._pod_afk_lead_state(project) if lead_state is self._LEAD_STATE_UNSET else lead_state
        if lead is None:
            return None, None
        if lead and lead not in quiet and lead != asker_run:
            return lead, 'lead'
        try:
            director = self.answer_alert_target()
        except (RecordError, OSError, ValueError, st.StoreError, Refusal):
            return None, None
        director_run = director.removeprefix('run:') if isinstance(director, str) and director.startswith('run:') else None
        if director_run and director_run not in quiet and director_run != asker_run:
            return director_run, 'director'
        return False, None

    def _afk_step_late(self, row, window, objective, phase, now):
        from om_owner_requests import POD_AFK_DELAY

        wait = next(w for w in objective.waits if w.type == 'owner' and w.value == row['id'])
        start = max(row['created_at'] + POD_AFK_DELAY, self._parse_iso_epoch(window['started_at']), wait.at)
        if phase == 'claim':
            # Old selections have no timestamp. Their claim or last update is a conservative bound.
            start = max(start, row['afk_selection'].get('at') or row.get('afk_claimed_at') or row['updated_at'])
        return now - start >= AFK_LATE_SECONDS

    def _pod_afk_mail_still_valid(self, native, mail, *, epoch, quiet, deadline=None):
        """Return True when valid, False when proved invalid, or None on unreadable/timed-out reads."""
        from om_afk import delegated_window_locked
        from om_owner_requests import Requests, Unavailable, afk_question_holds, pod_afk_card, pod_afk_selection
        from om_peer import Refusal
        from om_roles_thin import RecordError
        import om_pod_reads as pod_reads

        meta = mail.get('afk_meta')
        if not isinstance(meta, dict):
            return False
        late = meta.get('late') is True
        requests = Requests(self.store)
        try:
            if not requests._directory(create=False):
                return False
        except (OSError, st.StoreError, Unavailable):
            return None

        def local_check():
            try:
                with self.store.lock():
                    state = self.store.state()
                    if state.get('mode') != 'normal' or state.get('epoch') != epoch:
                        return False
                    current = time.time()
                    window = delegated_window_locked(self.store, clock=lambda: current, raise_io=True)
                    if window is None or window['id'] != meta.get('window'):
                        return False
                    try:
                        row = requests._read(meta['card'], strict=True)
                    except FileNotFoundError:
                        return False
                    except (OSError, ValueError, st.StoreError, Unavailable):
                        return None
                    card = pod_afk_card(row, epoch=epoch, now=current, allow_claimed=late)
                    if (card is None or card['revision'] != meta.get('revision')
                            or card['content'] != meta.get('content') or row.get('afk_recorded_at')
                            or late and afk_question_holds(row, requests._rows(), now=current - AFK_LATE_SECONDS)):
                        return False
                    phase = 'claim' if pod_afk_selection(row, card, window) is not None else 'select'
                    if phase != meta.get('phase'):
                        return False
                    return row, card, phase, current, window
            except (OSError, st.StoreError, ValueError, Unavailable):
                return None

        checked = local_check()
        if checked is None:
            return None
        if checked is False:
            return False
        row, card, phase, current, window = checked
        if phase == 'select':
            target, _ = self._pod_afk_select_target(card['project'], card['run'], quiet)
        else:
            target = card['run']
        if target is None:
            return None
        if (not late and (target is False or target in quiet or (phase == 'select' and target == card['run']))
                or mail.get('to') != (self.answer_alert_target() if late else 'run:' + target)):
            return False
        timeout = min(POD_LIST_S, deadline - time.monotonic() - 50) if deadline else POD_LIST_S
        if timeout < 0.001:
            return None
        try:
            objectives = native.pod_objectives(timeout=timeout)
        except (pod_reads.Problem, Refusal, OSError, ValueError, TimeoutError):
            return None
        if (not isinstance(objectives, list)
                or any(not isinstance(obj, pod_reads.Row) or obj.problem is not None
                       or obj.waits is None and obj.objective == card['objective'] for obj in objectives)):
            return None
        matched = [obj for obj in objectives if obj.objective == card['objective']
                   and self._owner_wait_recipient_matches(obj, row, quiet=quiet, now=current,
                                                          allow_different_worktree=True)]
        if len(matched) != 1:
            return False
        if late:
            if not self._afk_step_late(row, window, matched[0], phase, current):
                return False
            from om_admin_fam_git import repo_of
            from om_installed_release import _expected_owner_uid
            if deadline and deadline - time.monotonic() < 54:
                return None
            try:
                _, issue = pod_reads.objective_title_context(matched[0], home=c.HOME, owner_uid=_expected_owner_uid())
                unheld = self._release_wait_issue_unheld(native, repo_of(card['project']), issue)
            except (OSError, ValueError, pod_reads.Problem, Refusal):
                return None
            if unheld is not True:
                return unheld
            if row.get('afk_claim'):
                timeout = min(15, deadline - time.monotonic() - 50) if deadline else 15
                if timeout < 0.001:
                    return None
                recorded = self._read_pod_afk_record(native, row['afk_claim'], timeout)
                if recorded is None:
                    return None
                if recorded:
                    return False
        # Recheck live administration epoch, quiet state, AFK state, card, phase and destination after the external Pod read.
        rechecked = local_check()
        if rechecked is None:
            return None
        if rechecked is False:
            return False
        _, rechecked_card, rechecked_phase, _, _ = rechecked
        fresh_quiet = self._pod_afk_quiet_runs()
        if fresh_quiet is None:
            return None
        live_quiet = quiet | fresh_quiet
        if rechecked_phase == 'select':
            rechecked_target, _ = self._pod_afk_select_target(
                rechecked_card['project'], rechecked_card['run'], live_quiet)
        else:
            rechecked_target = rechecked_card['run']
        if rechecked_target is None:
            return None
        if (rechecked_card['run'] in live_quiet
                or not late and (rechecked_target is False or rechecked_target in live_quiet
                                 or rechecked_phase == 'select' and rechecked_target == rechecked_card['run'])
                or mail.get('to') != (self.answer_alert_target() if late else 'run:' + rechecked_target)):
            return False
        # Re-verify live administration authority after potentially blocking lead/quiet lookups.
        final_checked = local_check()
        if final_checked is None:
            return None
        return final_checked is not False and (not late or final_checked[0].get('afk_claim') == row.get('afk_claim'))

    def _read_pod_afk_record(self, native, claim, timeout):
        from om_admin_fam_pod import Native
        from om_owner_requests import pod_afk_recorded

        project = claim['card']['project']
        return pod_afk_recorded(native if project == 'os' else Native(project, store=self.store), claim, timeout)

    def _confirm_pod_afk_records(self, native, requests, now, read_time):
        """Confirm against Pod, backing off after the first few reads if its write was delayed."""
        from om_owner_requests import recorded_afk_review

        for row in requests.rows():
            claim = row.get('afk_claim')
            if (not claim or row.get('afk_recorded_at') or row['state'] != 'open'
                    or row.get('afk_record_reads', 0) >= WATCH_TRIES
                    and now - row.get('afk_record_checked_at', 0) < AFK_LATE_SECONDS):
                continue
            if (timeout := read_time()) < 0.001:
                return
            recorded = self._read_pod_afk_record(native, claim, timeout)

            def confirm(item):
                if item['state'] != 'open' or item.get('afk_claim') != claim or item.get('afk_recorded_at'):
                    return
                if not recorded:
                    item.update(afk_record_reads=item.get('afk_record_reads', 0) + 1, afk_record_checked_at=now)
                    return
                control = self.store.state()
                if control.get('mode') != 'normal' or control.get('epoch') != item.get('epoch'):
                    return
                # A holder can claim in response to a wake sent earlier in this sweep.
                confirmed = self.clock()
                claimed = item.get('afk_claimed_at')
                if claimed is not None and (type(claimed) not in (int, float) or not 0 < claimed <= confirmed):
                    return
                item['afk_recorded_at'] = confirmed
                if recorded_afk_review(item, epoch=control['epoch'], now=confirmed, rows=requests._rows):
                    requests._retire(item, 'closed')

            requests.update(row['id'], confirm, strict=True)

    def _wake_pod_afk_cards(self, native, watch, save, letter, now, epoch, requests, quiet, read_time, active=None):
        from shlex import join

        from om_afk import delegated_window_locked, ended_window_locked, unreadable_key_locked, unreadable_notice
        from om_owner_requests import (afk_needs_reask, afk_question_holds, afk_summary, ordinary_afk_choice,
                                       pod_afk_card, pod_afk_selection)
        from om_peer import Refusal
        import om_pod_reads as pod_reads

        if active is not None:
            active['checked'] = False
            active['rows'] = {}
        has_cards = requests._directory(create=False)
        with self.store.lock():
            window = delegated_window_locked(self.store, clock=lambda: now, raise_io=True)
            ended = ended_window_locked(self.store, clock=lambda: now) if window is None else None
            if ended is not None and (key := 'afk-summary:' + ended['id'][7:39]) in watch['seen']:
                ended = None
            unreadable = None
            if window is None and ended is None:
                candidate = unreadable_key_locked(self.store, clock=lambda: now)
                if candidate is not None and candidate not in watch['seen']:
                    unreadable = candidate
            rows = requests._rows() if has_cards and (window is not None or ended is not None) else []
        if window is None:
            if active is not None:
                active['checked'] = True
            if ended is not None:
                # The relay sends one key once, so an unproved send is safe to try again next pass.
                if self.send(afk_summary(rows, ended, epoch=epoch, now=now), key)[0] == 'sent':
                    save('seen', key, now)
            elif unreadable is not None:
                if self.send(unreadable_notice(), unreadable)[0] == 'sent':
                    save('seen', unreadable, now)
            return

        def waits(row, reason):
            try:
                requests.note_afk_wait(row['id'], reason)
            except (OSError, ValueError, st.StoreError):
                pass                # the card still waits; only its reason is missing

        def all_wait(reason):
            for row, _ in cards:
                waits(row, reason)

        cards = [(row, card) for row in rows if not row.get('afk_recorded_at')
                 and row.get('afk_delegated_window') in (None, window['id'])
                 and (card := pod_afk_card(row, epoch=epoch, now=now, allow_claimed=True))
                 and not afk_question_holds(row, rows, now=now)]
        for row in rows:
            if ordinary_afk_choice(row, epoch=epoch, now=now) is not None:
                # The relay's courier delivers the answer, as it delivers a tap.
                try:
                    requests.apply_afk(row['id'], epoch=epoch)
                except (OSError, ValueError, st.StoreError):
                    waits(row, 'OS could not record the Delegated answer.')     # tried again next pass
        for row in rows:
            run = row['source'].get('answer_run')
            if not afk_needs_reask(row, epoch=epoch, now=now) or run in quiet or afk_question_holds(row, rows, now=now):
                continue
            waits(row, 'AFK could not read its types or bind it to Pod. Its asker was told to ask again.')
            key = 'afk-reask:' + st.digest([row['logical'], window['id']])[7:39]     # once, for every revision
            if key not in watch['rows'] and not any(mark in watch['seen'] for mark in _sweep_mail_marks(key, key)):
                save('rows', key, dict(letter(
                    run, 'Ask card ' + row['id'] + ' again', 'AFK mode is on and cannot answer your open card '
                    + row['id'] + ' (' + row['reference'] + '). Run the same omctl tasks ask command with the next --revision, '
                    '--option-types (one type per option, in order) and --afk-exclusions none, or its flags. A decision '
                    'on failed reviews needs --kind review-cap, --plain-summary, --revision and --afk-exclusions. The new card replaces this one. Never do this once j3w1 has '
                    'answered.', ref=key[-32:]), mark=key, wake=True))
        if not cards:
            if active is not None:
                active['checked'] = True
            return
        if (timeout := read_time()) < 0.001:
            return all_wait('Watch had no time left to read Pod for this card.')
        try:
            objectives = native.pod_objectives(timeout=timeout)
        except (pod_reads.Problem, Refusal, OSError, ValueError, TimeoutError):
            return all_wait('Watch could not read Pod, which records what this card decides.')
        if (not isinstance(objectives, list)
                or any(not isinstance(row, pod_reads.Row) or row.problem is not None for row in objectives)):
            return all_wait('Watch could not read Pod, which records what this card decides.')
        unknown = {row.objective for row in objectives if row.waits is None}
        fresh_quiet = self._pod_afk_quiet_runs()
        if fresh_quiet is None:
            return all_wait('Watch could not read which leads are running.')
        quiet = quiet | fresh_quiet
        lead_for = functools.cache(self._pod_afk_lead_state)
        active_rows = {}
        planned = []
        for row, card in cards:
            if card['objective'] in unknown:
                waits(row, 'Pod does not say for certain what its objective waits for.')
                continue
            matched = [objective for objective in objectives if objective.objective == card['objective']
                       and self._owner_wait_recipient_matches(objective, row, quiet=quiet, now=now,
                                                              allow_different_worktree=True)]
            if len(matched) != 1:
                waits(row, 'Its Pod objective does not record a wait on this card, or its Run changed.')
                continue
            if pod_afk_selection(row, card, window) is None:
                phase = 'select'
                target, selector_role = self._pod_afk_select_target(
                    card['project'], card['run'], quiet, lead_state=lead_for(card['project']))
                if target is None:
                    return all_wait('Watch could not read which leads are running.')
                command = ['omctl', 'tasks', 'afk', 'select', '--card', card['id'],
                           '--revision=' + card['revision'], '--window', window['id'], '--json']
            else:
                phase, target, selector_role = 'claim', card['run'], None
                command = ['pod', 'record', '--delegated', card['kind'], '--card', card['id']]
                if card['kind'] == 'scope':
                    command.extend(['--scope', card['option']])
                command.append('--json')
            # A tap or question from j3w1 makes the broker refuse an earlier command, so the seat needs a new letter after it.
            mode = row['card'].get('followup') or {}
            taps = [mode[key]['update_id'] for key in ('tap', 'answer_source') if key in mode]
            taps += sorted(item['id'] for item in rows if item.get('followup_of') == row['id'])
            ref = st.digest([card['id'], card['revision'], card['content'], window['id'], phase, target, *taps])[7:39]
            prefix = 'pod-afk-' + phase + ':'
            afk_meta = {'card': card['id'], 'revision': card['revision'], 'content': card['content'],
                        'window': window['id'], 'phase': phase}
            # A step must have been eligible for ten minutes, including after a question or tap.
            if (self._afk_step_late(row, window, matched[0], phase, now)
                    and not afk_question_holds(row, rows, now=now - AFK_LATE_SECONDS)
                    and (director := self.answer_alert_target())):
                alert_ref = st.digest(['late', afk_meta])[7:39]
                alert = prefix + alert_ref
                active_rows[alert] = director
                if alert not in watch['rows'] and not any(k in watch['seen'] for k in _sweep_mail_marks(alert, alert)):
                    step = (('selection by the Director' if selector_role == 'director' else 'selection by the lead')
                            if phase == 'select' else 'recording by the asker')
                    body = (f"{card['project']} {card['objective']} is waiting for {step} on {card['id']} "
                            "after ten minutes. Check the responsible seat.")
                    mail = letter(director[4:], 'Pod AFK late ' + phase, body, ref=alert_ref)
                    planned.append((alert, dict(mail, mark=alert, wake=True, afk_meta=dict(afk_meta, late=True))))
            if not target or target in quiet or (phase == 'select' and target == card['run']):
                waits(row, 'No other running lead or Director could select this answer.' if phase == 'select'
                      else 'The asking Run is stopped.')
                if phase == 'select' and card['run'] and card['run'] not in quiet and row.get('afk_delegated_window') is None:
                    wait_ref = st.digest(['wait', card['id'], card['revision'], card['content'], window['id']])[7:39]
                    wait_key = 'pod-afk-wait:' + wait_ref
                    _, dropped_wait = _sweep_mail_marks(wait_key, wait_key)
                    if wait_key not in watch['rows'] and wait_key not in watch['seen'] and dropped_wait not in watch['seen']:
                        wait_body = f"AFK card {card['id']} is waiting: no other running lead or Director can select its answer."
                        planned.append((wait_key, dict(letter(card['run'], 'Pod AFK waiting', wait_body, ref=wait_ref),
                                                       mark=wait_key, wake=True)))
                continue
            if row.get('afk_delegated_window') is not None:
                continue
            key = prefix + ref
            active_rows[key] = 'run:' + target
            if phase == 'select':
                waits(row, 'The Director had not selected its answer yet.' if selector_role == 'director'
                      else 'The OS lead had not selected its answer yet.')
            else:
                waits(row, 'The asking agent had not recorded its answer yet.')
            _, dropped = _sweep_mail_marks(key, key)
            if key not in watch['rows'] and key not in watch['seen'] and dropped not in watch['seen']:
                if phase == 'select':
                    body = ('Select the recorded AFK recommendation as the verified Director. Run: '
                            if selector_role == 'director'
                            else 'Select the recorded AFK recommendation as the verified lead. Run: ')
                else:
                    body = 'Record the verified AFK selection as the current objective Run holder. Run: '
                mail = letter(target, 'Pod AFK ' + phase, body + join(command), ref=ref)
                planned.append((key, dict(mail, mark=key, wake=True, afk_meta=afk_meta)))
        if active is not None:
            active['rows'] = active_rows
            active['held'] = {card['id'] for _, card in cards if card['objective'] in unknown}
            active['checked'] = True
        for key, mail_row in planned:
            save('rows', key, mail_row)

    def overdue_answer_alerts(self, native, watch, save, letter, now, epoch, deferred, *, quiet=None):
        from om_admin_fam_git import repo_of
        from om_admin_fam_pod import Native
        from om_admin_store import admission_deadline
        from om_owner_requests import IDENT, Requests
        from om_pod_reads import NAME, RUN, successful_status
        from om_roles_thin import _terminal_exit_kind

        deadline = admission_deadline()

        def read_time(most=3):
            return min(most, deadline - time.monotonic() - 50) if deadline else most

        @functools.cache
        def asker_gone(handle, incarnation):
            timeout = read_time()
            if timeout <= 0:
                return None
            shown = native.orca('terminal', 'show', '--terminal', handle, timeout=timeout, bounded_read=True)
            if not shown.get('ok'):
                absent = shown.get('outage') is not True and shown.get('code') in (
                    'terminal_handle_stale', 'terminal_not_found', 'terminal_gone')
                return True if absent else None
            terminal = shown['result'].get('terminal')
            if not isinstance(terminal, dict) or terminal.get('handle') != handle:
                return None
            current = terminal.get('incarnationId')
            if not isinstance(current, str) or not current or type(terminal.get('connected')) is not bool:
                return None
            if current != incarnation:
                return True
            if terminal['connected']:
                return False
            # The operator closed the pane that could receive the answer. This does not
            # assert that its provider process has exited, which role retirement also needs.
            cause = terminal.get('exitCause')
            operator_closed = isinstance(cause, dict) and cause.get('kind') == 'operator_close'
            return True if operator_closed or _terminal_exit_kind(terminal) else None

        @functools.cache
        def github_closed(project, kind, number):
            timeout = read_time()
            if timeout <= 0:
                return None
            rc, raw, _ = native.call(['gh', kind, 'view', number, '--repo', repo_of(project), '--json', 'number,state'],
                                     timeout=timeout, bounded_read=True)
            info = successful_status(rc, raw)
            if not info or type(info.get('number')) is not int or str(info['number']) != number:
                return None
            state = info.get('state')
            if state == 'OPEN':
                return False
            return True if state == 'CLOSED' or (kind == 'pr' and state == 'MERGED') else None

        @functools.cache
        def objective_closed(project, task, run):
            timeout = read_time()
            if timeout <= 0:
                return None
            observer = native if project == 'os' else Native(project, store=self.store)
            result = observer.pod_objective(task, timeout=timeout, local=True)
            return (isinstance(result, dict) and result.get('objective') == task and result.get('run') == run
                    and result.get('state') in ('closed', 'dropped'))

        def work_closed(row):
            thread = row['thread']
            project, task = thread.get('project'), thread.get('task')
            if not isinstance(project, str) or not c.REPO.fullmatch(project) or not isinstance(task, str) or not NAME.fullmatch(task):
                return False
            sender = row['source'].get('observed') or {}
            if sender.get('worktreePath') != str(c.WORKTREES / project / task):
                return False
            # A PR card pairs an explicit PR mention with the same number in its reference.
            # A bare mention may merely refer to other work.
            prs = set(re.findall(r'\bPR +#([1-9][0-9]{0,8})\b', row.get('question') or '', re.IGNORECASE))
            if len(prs) == 1:
                number = prs.pop()
                if row['reference'].endswith('-' + number):
                    return github_closed(project, 'pr', number)
            issue = re.fullmatch(r'[a-z][a-z0-9-]*-([1-9][0-9]{0,8})', task)
            if issue:
                return github_closed(project, 'issue', issue[1])
            run = row['source'].get('answer_run')
            return objective_closed(project, task, run) if isinstance(run, str) and RUN.fullmatch(run) else False

        requests = Requests(self.store)
        if not requests._directory(create=False):
            return 0
        quiet_runs = watch_quiet(self.store)[0] if quiet is None else quiet
        woken = self._wake_waiting_owner_answers(native, watch, save, now, epoch, requests, quiet_runs,
                                                 lambda: read_time(POD_LIST_S))
        target = self.answer_alert_target()
        if target is None:
            return woken
        for row in requests.rows():
            ident = row.get('id')
            if not isinstance(ident, str) or not IDENT.fullmatch(ident):
                continue
            if self.orphaned_answer_alertable(row, epoch):
                generic_key = OVERDUE_ANSWER_PREFIX + ident
                if generic_key in watch['rows']:
                    pending = watch['rows'][generic_key]
                    send = pending.get('send') if isinstance(pending, dict) else None
                    if isinstance(send, dict) and send.get('retry_request'):
                        confirmed = self.answer_alert_receipt(native, pending, send)
                        if confirmed is True:
                            save('rows', generic_key, mark=generic_key)
                            woken += 1
                        elif confirmed is False:
                            save('rows', generic_key)
                        else:
                            save('rows', generic_key)
                    else:
                        save('rows', generic_key)
                key = ORPHANED_ANSWER_PREFIX + ident
                if key in watch['seen']:
                    continue
                if key not in watch['rows']:
                    subject = 'orphaned answer ' + ident
                    body = (f'Owner card {ident} has an orphaned answer (recorded sender terminal is gone). '
                            f'Take it over from a verified successor seat (`omctl tasks resolve-request {ident} --takeover --json`) '
                            f'or retire it as Director (`omctl tasks resolve-request {ident} --reason "..." --json`).')
                    save('rows', key, letter(target.removeprefix('run:'), subject, body))
                continue
            if self.final_refused_answer(row, epoch):
                generic_key = OVERDUE_ANSWER_PREFIX + ident
                if generic_key in watch['rows']:
                    pending = watch['rows'][generic_key]
                    send = pending.get('send') if isinstance(pending, dict) else None
                    if isinstance(send, dict) and send.get('retry_request'):
                        confirmed = self.answer_alert_receipt(native, pending, send)
                        if confirmed is True:
                            save('rows', generic_key, mark=generic_key)
                            woken += 1
                        else:
                            save('rows', generic_key)
                    else:
                        save('rows', generic_key)
                key = FINAL_REFUSED_ANSWER_PREFIX + ident
                if key in watch['seen']:
                    continue
                if key not in watch['rows']:
                    delivery = row.get('delivery') or {}
                    code = delivery.get('send_refused')
                    reason = self._DEFINITIVE_REFUSAL_REASONS.get(code) if isinstance(code, str) else None
                    if reason and not delivery.get('attempted_at'):
                        body = f'Owner card {ident} could not be delivered ({reason}). Inspect the card record and relay the answer manually.'
                    elif code == 'run_not_found':
                        body = f'Owner card {ident} hit asking Run not found; delivery is unconfirmed. Reconcile the receipt or wait for automatic recovery if the sender terminal is live.'
                    else:
                        body = f'Owner card {ident} has an unconfirmed final delivery receipt. Reconcile the receipt before relaying.'
                    save('rows', key, letter(target.removeprefix('run:'), 'undelivered answer ' + ident, body))
                continue
            key = OVERDUE_ANSWER_PREFIX + ident
            if key in watch['seen'] or not self.overdue_answer(row, epoch, now):
                continue
            thread = row['thread']
            handle, incarnation = thread.get('terminal'), thread.get('incarnation')
            gone = asker_gone(handle, incarnation) if isinstance(handle, str) and isinstance(incarnation, str) else False
            historical = work_closed(row) if gone is True else gone
            if historical is None:
                deferred.add(key)
            elif historical:
                save('rows', key, mark=key)
            elif key not in watch['rows']:
                body = f'Owner card {ident} has an overdue answer with no confirmed delivery. Check Workboard Needs you.'
                save('rows', key, letter(target.removeprefix('run:'), 'undelivered answer ' + ident, body))
        return woken

    def card_retry_still_failed(self, ident, epoch, now):
        from om_owner_requests import Requests, card_retry_failed

        requests = Requests(self.store)
        if not requests._directory(create=False):
            return False
        with self.store.lock():
            try:
                row = requests._read(ident, strict=True)
            except FileNotFoundError:
                return False
        return row.get('id') == ident and card_retry_failed(row, now, epoch=epoch)

    def _refresh_relay_owner_requests(self):
        try:
            self.control({'v': 1, 'op': 'owner.requests.refresh'})
        except Exception:
            pass

    def undelivered_owner_card_checks(self, native, watch, save, letter, now, epoch, deferred):
        """Check owner-request cards named by active Pod `owner:` waits (#891).

        Retry a failed or undelivered card once at the same revision. After a failed retry,
        notify the Director once (Workboard surfaces `card not delivered` from the same record).
        """
        from om_admin_store import admission_deadline
        from om_owner_requests import IDENT, Requests, card_failure_detail
        import om_pod_reads as pod_reads

        requests = Requests(self.store)
        if not requests._directory(create=False):
            return set()
        deadline = admission_deadline()
        timeout = min(POD_LIST_S, deadline - time.monotonic() - 50) if deadline else POD_LIST_S
        if timeout <= 0:
            deferred.update(key for key in watch['rows'] if key.startswith(UNDELIVERED_CARD_PREFIX))
            return None
        try:
            pod_rows = native.pod_objectives(timeout=timeout)
        except (OSError, subprocess.TimeoutExpired, pod_reads.Problem):
            deferred.update(key for key in watch['rows'] if key.startswith(UNDELIVERED_CARD_PREFIX))
            return None
        if (not isinstance(pod_rows, list)
                or any(not isinstance(row, pod_reads.Row) or row.problem is not None for row in pod_rows)):
            deferred.update(key for key in watch['rows'] if key.startswith(UNDELIVERED_CARD_PREFIX))
            return None
        owner_waits = {}
        unknown = any(row.waits is None for row in pod_rows)
        for pod_row in pod_rows:
            for wait in pod_row.waits or ():
                if (isinstance(wait, pod_reads.Wait) and wait.type == 'owner'
                        and isinstance(wait.value, str) and IDENT.fullmatch(wait.value)):
                    owner_waits.setdefault(wait.value, set()).add(wait.objective)
        if unknown:             # an alert that no known wait names may belong to the objective in doubt: keep it, unsent
            deferred.update(key for key in watch['rows'] if key.startswith(UNDELIVERED_CARD_PREFIX)
                            and key.removeprefix(UNDELIVERED_CARD_PREFIX) not in owner_waits)
        if not owner_waits:
            return None if unknown else set()
        target = None
        target_checked = False
        retried = False
        for ident, objectives in sorted(owner_waits.items()):
            result = requests.retry_undelivered_card(ident, epoch=epoch, now=now)
            status = result['status']
            if status == 'retried':
                retried = True
            elif status == 'retry_failed':
                key = UNDELIVERED_CARD_PREFIX + ident
                if key in watch['seen'] or key in watch['rows']:
                    continue
                if not target_checked:
                    target = self.answer_alert_target()
                    target_checked = True
                if target is None:
                    continue
                row = result['row']
                detail = card_failure_detail(row['card'])
                objs = ', '.join(sorted(objectives))
                body = (f'Owner card {ident} ({row["reference"]} revision {row["revision"]}) for {objs} '
                        f'was retried once at the same revision and is still not delivered. {detail} '
                        'Shown as card not delivered on Workboard.')
                save('rows', key, letter(target.removeprefix('run:'), 'card not delivered ' + ident, body))
        if retried:
            self._refresh_relay_owner_requests()
        return None if unknown else set(owner_waits)

    @staticmethod
    def answer_alert_receipt(native, row, send, *, deadline=None):
        """Reconcile the exact frozen Watch send before allowing a different destination."""
        from om_admin_fam_pod import SERVICE_SENDERS, _sha

        rid = send['retry_request']
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                return None
            shown = native.orca('orchestration', 'request-show', '--request', rid,
                                timeout=min(float(WATCH_READ_S), remaining),
                                deadline=deadline, min_timeout=0.05, bounded_read=True)
        else:
            shown = native.orca('orchestration', 'request-show', '--request', rid)
        result = shown.get('result') if shown.get('ok') else None
        if not isinstance(result, dict) or result.get('requestId') != rid:
            return None
        if result.get('state') == 'absent':
            # A timed-out unread notice can still land, or its receipt may have been pruned.
            return None if str(row.get('mark')).startswith('unread-action:') else False
        if (result.get('state') == 'failed' and result.get('method') == 'orchestration.send'
                and result.get('message') is None):
            receipt = result.get('receipt')
            err = result.get('error')
            err_code = err.get('code') if isinstance(err, dict) else result.get('code')
            if (not (isinstance(receipt, dict) and receipt.get('message') is not None)
                    and err_code == 'run_not_found'):
                return False
        if (result.get('state') != 'completed' or result.get('method') != 'orchestration.send'
                or result.get('missing_mail')):
            return None
        receipt = result.get('receipt')
        message = receipt.get('message') if isinstance(receipt, dict) else None
        if not isinstance(message, dict):
            return None
        expected_run_ok = (message.get('run_id') in (None, row['to'].removeprefix('run:'))
                           if row['to'].startswith('run:') else True)
        if (isinstance(message.get('id'), str) and message['id'].strip()
                and message.get('from_handle') in SERVICE_SENDERS and message.get('to_handle') == row['to']
                and expected_run_ok
                and message.get('subject') == row['subject'] and isinstance(message.get('body'), str)
                and _sha(message['body']) == send['text_sha256']):
            return True
        return None

    def watch_mail(self, native, key, row, save, final, gone, *, cancel_on_uncertain=False, deadline=None,
                   charge_before_send=False, still_due=None):
        """One step for one `sending` wake/op mail row through direct root -> Run send (R3)."""
        from om_admin_fam_pod import OUTAGE, SERVICE_SENDER, SERVICE_SENDERS, _sha, send_to_run

        expected_rid = watch_request(row['ref']) if isinstance(row.get('ref'), str) and row['ref'] else None
        existing = row.get('send')
        director_alert = key.startswith((OVERDUE_ANSWER_PREFIX, ORPHANED_ANSWER_PREFIX, FINAL_REFUSED_ANSWER_PREFIX, UNDELIVERED_CARD_PREFIX, FOLLOW_UP_PREFIX, 'lead-ask:'))
        pod_afk_wake = key.startswith(('pod-afk-select:', 'pod-afk-claim:'))
        mark = row.get('mark')
        wake_mark = _ci_wake_mark(key, mark)
        sweep_mark, sweep_dropped = _sweep_mail_marks(key, mark)
        stale_marks = _stale_wake_marks(key, row)
        receipt_wake = wake_mark is not None or sweep_mark is not None or bool(stale_marks)
        confirmed_mark = wake_mark if wake_mark is not None else sweep_mark
        dropped_mark = _wake_dropped_mark(wake_mark) if wake_mark is not None else sweep_dropped
        if isinstance(existing, dict) and existing:
            if existing.get('sender') not in SERVICE_SENDERS:
                # Pre-#590 legacy intent (no explicit service sender): read-only reconciliation by the same
                # request ID. Changing --from changes Orca's request hash, so never replay or send anew.
                rid = existing.get('retry_request')
                expected_to = existing.get('to')
                expected_subject = existing.get('subject')
                expected_hash = existing.get('text_sha256')
                row_gone = gone(row)
                if not final:
                    final = row_gone
                if (not isinstance(rid, str) or not rid
                        or expected_to != row['to'] or expected_subject != row['subject']
                        or expected_hash != _sha(row['body'])):
                    existing['disposition'] = 'legacy_receipt_mismatch'
                    save('rows', key)
                    return False
                if row_gone:
                    existing.setdefault('disposition', 'legacy_unproved')
                    save('rows', key)
                    return False
                shown = native.orca('orchestration', 'request-show', '--request', rid)
                saved = shown.get('result') if shown.get('ok') and isinstance(shown.get('result'), dict) else None
                if saved is None:
                    existing['disposition'] = 'legacy_receipt_unreadable'
                    if final:
                        save('rows', key)
                        return False
                    save('rows', key, row)
                    return None
                if saved.get('requestId') != rid:
                    existing['disposition'] = 'legacy_receipt_mismatch'
                    save('rows', key)
                    return False
                state = saved.get('state')
                if state == 'pending':
                    existing['disposition'] = 'legacy_receipt_pending'
                    if final:
                        save('rows', key)
                        return False
                    save('rows', key, row)
                    return None
                if state == 'absent':
                    existing['disposition'] = 'legacy_receipt_absent'
                    save('rows', key)
                    return False
                if state == 'completed' and saved.get('method') == 'orchestration.send':
                    receipt = saved.get('receipt')
                    msg = receipt.get('message') if isinstance(receipt, dict) else None
                    msg_id = msg.get('id') if isinstance(msg, dict) else None
                    expected_run = expected_to[4:] if isinstance(expected_to, str) and expected_to.startswith('run:') else None
                    msg_run = msg.get('run_id') if isinstance(msg, dict) else None
                    if (isinstance(msg, dict) and isinstance(msg_id, str) and bool(msg_id.strip())
                            and msg.get('to_handle') == expected_to
                            and (msg_run is None or msg_run == expected_run)
                            and msg.get('subject') == expected_subject
                            and isinstance(msg.get('body'), str) and _sha(msg['body']) == expected_hash):
                        existing.pop('disposition', None)
                        save('rows', key)
                        return True
                existing['disposition'] = 'legacy_receipt_mismatch'
                save('rows', key)
                return False
            send = existing
            if (not expected_rid or send.get('retry_request') != expected_rid
                    or send.get('to') != row['to'] or send.get('subject') != row['subject']
                    or send.get('text_sha256') != _sha(row['body'])):
                send['disposition'] = 'send_intent_invalid'
                save('rows', key)
                return False
        else:
            if (director_alert or receipt_wake) and (final or gone(row)):
                save('rows', key)
                return False
            if (deadline is not None and key.startswith(('standstill:', 'unread-action:', 'wake:'))
                    and deadline - time.monotonic() <= 2):
                return None  # Known pre-send budget deferral must not leave an unattempted send intent (#1268 a6.2).
            if not expected_rid:
                row['send'] = {'disposition': 'send_intent_invalid'}
                save('rows', key)
                return False
            send = {
                'v': 2,
                'to': row['to'],
                'subject': row['subject'],
                'text_sha256': _sha(row['body']),
                'retry_request': expected_rid,
                'sender': SERVICE_SENDER,
            }
            if not charge_before_send:
                row['send'] = send
                if key.startswith('standstill:'):
                    row['checked'] = self.clock()
                save('rows', key, row)

        def save_confirmed():
            save('rows', key, mark=confirmed_mark, stale_marks=stale_marks)

        def check_receipt():
            return self.answer_alert_receipt(native, row, send, deadline=deadline)

        reconcile_unknown = pod_afk_wake or key.startswith(('standstill:', 'unread-action:'))
        if not final:
            final = gone(row)
        if final:
            if director_alert and existing:
                confirmed = self.answer_alert_receipt(native, row, send)
                if confirmed is not None:
                    save('rows', key, mark=key if confirmed else None)
                    return confirmed
                if cancel_on_uncertain() if callable(cancel_on_uncertain) else cancel_on_uncertain:
                    save('rows', key)
                    return False
                return None
            if receipt_wake and existing:
                confirmed = check_receipt()
                if confirmed is True:
                    save_confirmed()
                    return True
                if reconcile_unknown and (confirmed is None or not pod_afk_wake and send.get('disposition') == 'operation_unknown'):
                    return None
                if confirmed is None and deadline is not None and deadline - time.monotonic() <= 0.05:
                    return None
                send['disposition'] = 'wake_unproved'
                save('rows', key, mark=dropped_mark)
                return False
            delivered = False
            if key.startswith('wake:') and existing:     # an unanswered timed wake: read it back before it is given up
                delivered = self.answer_alert_receipt(native, row, send, deadline=deadline) is True
                if not delivered:
                    send['disposition'] = 'wake_unproved'
            save('rows', key)
            return delivered
        if reconcile_unknown and existing and send.get('disposition') == 'operation_unknown':
            receipt_ok = self.answer_alert_receipt(native, row, send, deadline=deadline)
            if receipt_ok is True:
                save('rows', key, mark=confirmed_mark, stale_marks=stale_marks)
                return True
            # Keep frozen disposition on pending/unreadable/absent (absent can mean pruned; never replay blindly).
            return None
        # The intent is on disk. Do not reuse another message's snapshot while sending a batch.
        if still_due is not None:
            try:
                due = still_due() and not gone(row)
            except Exception:
                if not existing:
                    row.pop('send', None)
                    save('rows', key, row)
                raise
            if not due:
                if not existing:
                    row.pop('send', None)
                    save('rows', key, row)
                return None
        send_timeout = None
        send_deadline_ns = None
        had_reads = 'reads' in row
        prior_reads = row.get('reads', 0)
        if charge_before_send:
            # Check gone() and budget BEFORE writing any new send intent or reads charge, then fence atomically
            # under store.lock() via before_replace so a Stop or budget cutoff leaves disk untouched without needing
            # a rollback write (#1268 a8.1, a8.2).
            def _restore_unsent_row():
                if had_reads:
                    row['reads'] = prior_reads
                else:
                    row.pop('reads', None)
                if not existing:
                    row.pop('send', None)

            def _rollback_unsent_charge():
                _restore_unsent_row()
                with contextlib.suppress(OSError):
                    save('rows', key, row)

            def _handle_gone(*, charged=False):
                if not existing:
                    _restore_unsent_row()
                    with contextlib.suppress(OSError):
                        save('rows', key)
                    return False
                confirmed = check_receipt()
                if confirmed is True:
                    save_confirmed()
                    return True
                if confirmed is None and deadline is not None and deadline - time.monotonic() <= 0.05:
                    if charged:
                        _rollback_unsent_charge()
                    return None
                send['disposition'] = 'wake_unproved'
                save('rows', key, mark=dropped_mark)
                return False

            if gone(row):
                return _handle_gone()
            budgeted = deadline is not None and key.startswith(('standstill:', 'unread-action:', 'wake:'))
            if budgeted and deadline - time.monotonic() <= 2:
                return None

            class _PreSendAbort(Exception):
                def __init__(self, reason):
                    self.reason = reason

            def _pre_send_fence():
                # Fence recipient quiet, Store.state() (mode/epoch), and budget ALL inside
                # before_replace under store.lock() BEFORE os.replace commits reads/send to disk (#1268 a11.1, a11.2, a11.4, a12.1).
                to_target = str(row.get('to') or '')
                if to_target.startswith('run:') and to_target[4:] in watch_quiet(self.store)[0]:
                    raise _PreSendAbort('gone')
                control = self.store.state()
                if control.get('mode') != 'normal' or row.get('epoch') != control.get('epoch'):
                    raise _PreSendAbort('gone')
                if budgeted and deadline - time.monotonic() <= 2:
                    raise _PreSendAbort('budget')

            if not existing:
                row['send'] = send
            row['reads'] = prior_reads + 1
            try:
                save('rows', key, row, before_replace=_pre_send_fence)
            except _PreSendAbort as abort:
                _restore_unsent_row()
                if abort.reason == 'budget':
                    return None
                return _handle_gone(charged=False)
            except OSError:
                # If write_atomic replaced watch.json and then failed on directory fsync (EIO), send_to_run was
                # never called; roll back the unsent charge and intent. If rollback I/O also fails, the committed
                # retry_request conservative is the single-file crash-safety boundary (#1268 a14.1).
                _rollback_unsent_charge()
                raise
            except BaseException:
                # Non-OSError from _pre_send_fence (e.g. ControlStateError from store.state()) aborted before
                # os.replace. Restore the in-memory row.
                _restore_unsent_row()
                raise
            # Post-save fence: check phase budget, atomic locked snapshot (quiet/mode/epoch/lead/budget), custom
            # gone(), and final deadline; any unexpected exception before send_to_run rolls back the unsent charge
            # before the next attempt (#1268 a13.1, a13.3, a14.2).
            from om_peer import Refusal
            post_abort = None
            try:
                if budgeted and deadline - time.monotonic() <= 2.0:
                    post_abort = 'budget'
                else:
                    try:
                        with st.admission_lock(self.store):
                            to_target = str(row.get('to') or '')
                            if to_target.startswith('run:') and to_target[4:] in watch_quiet(self.store)[0]:
                                post_abort = 'gone'
                            else:
                                control = self.store.state()
                                if control.get('mode') != 'normal' or row.get('epoch') != control.get('epoch'):
                                    post_abort = 'gone'
                            if post_abort is None and budgeted and deadline - time.monotonic() <= 2.0:
                                post_abort = 'budget'
                    except Refusal as exc:
                        if exc.code == 'admission_deadline':
                            post_abort = 'budget'
                        else:
                            raise
                    if post_abort is None and gone(row):
                        post_abort = 'gone'
                    if post_abort is None and budgeted:
                        remaining = deadline - time.monotonic()
                        if remaining <= 2.0:
                            post_abort = 'budget'
                        else:
                            cap_s = float(WATCH_READ_S) if key.startswith('wake:') else 90.0
                            budget = min(cap_s, remaining - 2.0)
                            send_timeout = max(1, int(budget))
                            send_deadline_ns = min(
                                int((deadline - 2.0) * 1_000_000_000),
                                time.monotonic_ns() + int(budget * 1_000_000_000),
                            )
            except BaseException:
                _rollback_unsent_charge()
                raise
            if post_abort == 'budget':
                _rollback_unsent_charge()
                return None
            if post_abort == 'gone':
                return _handle_gone(charged=True)
        elif deadline is not None and key.startswith(('standstill:', 'unread-action:', 'wake:')):
            remaining = deadline - time.monotonic()
            reserve = 50.0 if key.startswith('unread-action:') else 2.0
            if remaining <= reserve:
                if not existing:
                    row.pop('send', None)
                    if key.startswith('standstill:'):
                        row.pop('checked', None)
                    save('rows', key, row)
                return None
            cap_s = float(WATCH_READ_S) if key.startswith('wake:') else 90.0
            budget = min(cap_s, remaining - reserve)
            send_timeout = max(1, int(budget))
            send_deadline_ns = min(
                int((deadline - reserve) * 1_000_000_000),
                time.monotonic_ns() + int(budget * 1_000_000_000),
            )
        wake_handoff = (
            row.get('wake') is True
            or 'release_wait' in row
            or key.startswith((FOLLOW_UP_PREFIX, 'lead-ask:'))
        )
        outcome = send_to_run(native, row['to'], row['subject'], row['body'], retry_request=send['retry_request'],
                              sender_handle=send['sender'],
                              **({'wake': True} if wake_handoff else {}),
                              **({'require_message_receipt': True} if (director_alert or receipt_wake) else {}),
                              **({'timeout': send_timeout} if send_timeout is not None else {}),
                              **({'task_deadline_ns': send_deadline_ns} if send_deadline_ns is not None else {}))
        if director_alert:
            message = outcome.get('message')
            confirmed = (outcome.get('state') == 'verified' and isinstance(message, str) and bool(message.strip()))
            if not confirmed:
                confirmed = self.answer_alert_receipt(native, row, send) is True
            if confirmed:
                save('rows', key, mark=key)
                return True
            if cancel_on_uncertain() if callable(cancel_on_uncertain) else cancel_on_uncertain:
                save('rows', key)
                return False
            return None
        if receipt_wake:
            def record_pod_afk_attempt():
                if pod_afk_wake:
                    row['reads'] = row.get('reads', 0) + 1
                    save('rows', key, row)

            if outcome.get('state') in ('uncertain', 'recover'):
                record_pod_afk_attempt()
                return None
            if outcome.get('state') == 'verified':
                message = outcome.get('message')
                confirmed = isinstance(message, str) and bool(message.strip())
                if not confirmed:
                    confirmed = check_receipt() is True
                if confirmed:
                    save_confirmed()
                    return True
                record_pod_afk_attempt()
                return None
            code = outcome.get('code')
            if code in OUTAGE or code == 'orca_contract' or outcome.get('outage') is True:
                record_pod_afk_attempt()
                return None
            if reconcile_unknown and (code == 'operation_unknown' or not pod_afk_wake and code == 'request_mismatch'):
                send['disposition'] = 'operation_unknown'
                row['reads'] = row.get('reads', 0) + 1
                save('rows', key, row)
                if check_receipt() is True:
                    save_confirmed()
                    return True
                return None
            if code in REPLAY_REFUSED:
                send['disposition'] = code
                save('rows', key, mark=dropped_mark)
                return False
            if existing:
                confirmed = check_receipt()
                if confirmed is True:
                    save_confirmed()
                    return True
                if reconcile_unknown and confirmed is None:
                    record_pod_afk_attempt()
                    return None
                if confirmed is None and deadline is not None and deadline - time.monotonic() <= 0.05:
                    return None
                send['disposition'] = 'wake_unproved'
                save('rows', key, mark=dropped_mark)
                return False
            save('rows', key)
            return False
        if outcome['state'] in ('uncertain', 'recover'):
            return None
        if key.startswith('wake:') and outcome['state'] != 'verified':
            # A timed wake or CI expiry notice outlives an Orca restart: the same request goes again next round (#1293).
            if outcome.get('code') in OUTAGE or outcome.get('outage') is True:
                return None
            if existing:         # an earlier try may have reached Orca before this refusal
                if self.answer_alert_receipt(native, row, send, deadline=deadline) is True:
                    save('rows', key)
                    return True
                if outcome.get('code') == 'operation_unknown':
                    return None
                send['disposition'] = 'wake_unproved'
        verified = outcome['state'] == 'verified'
        if (isinstance(mark, str) or isinstance(mark, list) and mark and all(isinstance(m, str) for m in mark)) and (
                verified or outcome.get('code') in REPLAY_REFUSED):
            save('rows', key, mark=mark)            # only Watch's own rows carry a mark (#649)
        else:
            save('rows', key)
        return verified

    def check_exited_tabs(self, state, now) -> list[dict]:
        """Silent, latched, non-LLM exited-tab stall alert for running roles.

        Inspects live Orca terminal state (via injected `exited_tab_check` callback or optional Orca read).
        Latches once per `(role_key, terminal)` so an exited role tab emits a single WARN finding until the
        terminal becomes live again. Never launches any LLM or PTY courier.
        """
        latched = state.setdefault('exited_tabs', {})
        findings: list[dict] = []
        if self._exited_tab_check is None:
            return findings
        try:
            entries = self._exited_tab_check() or ()
        except Exception:
            return findings
        active_exited: dict[str, dict] = {}
        for item in entries:
            if not isinstance(item, dict):
                continue
            role_key = str(item.get('key') or item.get('role') or '')
            terminal = str(item.get('terminal') or '')
            if not role_key or not terminal:
                continue
            if item.get('exited'):
                active_exited[role_key] = {'terminal': terminal, 'title': str(item.get('title') or role_key),
                                           'reason': str(item.get('reason') or 'exited')}
        for role_key in list(latched):
            if role_key not in active_exited or latched[role_key].get('terminal') != active_exited[role_key]['terminal']:
                latched.pop(role_key, None)
        for role_key, info in sorted(active_exited.items()):
            entry = latched.get(role_key)
            if entry is None:
                latched[role_key] = {'terminal': info['terminal'], 'at': iso(now), 'reason': info['reason']}
            cond = 'role-exited:' + re.sub(r'[^A-Za-z0-9._:-]+', '-', role_key)[:64]
            findings.append(finding('orca', cond, 'WARN',
                                    f"{info['title']} terminal {info['terminal']} exited ({info['reason']})",
                                    source='exited-tabs'))
        return findings

    def _om_publish_path(self) -> pathlib.Path:
        from om_work import projection
        return (projection.PUBLISH_PATH
                if self.root == (c.VAR / 'monitor') else self.root / 'om.json')

    def _om_roster_path(self) -> pathlib.Path:
        from om_work import live_feed
        return (live_feed.ROSTER_PATH
                if self.root == (c.VAR / 'monitor') else self.root / 'roster.json')

    def _om_wake_path(self) -> pathlib.Path:
        from om_work import wake
        return (wake.WAKE_PENDING_PATH
                if self.root == (c.VAR / 'monitor') else self.root / wake.WAKE_PENDING_NAME)

    def _om_refresh_path(self) -> pathlib.Path:
        from om_work import projection
        return (projection.REFRESH_REQUEST_PATH
                if self.root == (c.VAR / 'monitor') else self.root / 'refresh.req')

    def refresh_status(self, state, now, *, force_refresh: bool = False, telemetry: dict | None = None):
        stages = {
            'fingerprint': 0.0,
            'inputs_load': 0.0,
            'native_refresh': 0.0,
            'publish': 0.0,
        }
        try:
            from om_work.status import coordinator_title_refresh, refresh
            if self._status_refresh is not None:
                t_ref = time.monotonic()
                try:
                    state['om_status'] = self._status_refresh(self.admin, now=now)
                finally:
                    stages['native_refresh'] = round(time.monotonic() - t_ref, 4)
            else:
                from om_work import slow_inputs as inputs
                from om_work import projection
                pub_path = self._om_publish_path()
                roster_path = self._om_roster_path()
                t_in = time.monotonic()
                try:
                    slow_inputs = inputs.load_checked(self.root)
                finally:
                    stages['inputs_load'] = round(time.monotonic() - t_in, 4)
                t_fp = time.monotonic()
                try:
                    unchanged, fingerprint_parts = projection.fingerprint_check(
                        self.admin, publish_path=pub_path, state_dir=self.root, now=now,
                        roster_path=roster_path, slow_inputs=slow_inputs,
                    )
                finally:
                    stages['fingerprint'] = round(time.monotonic() - t_fp, 4)
                if not force_refresh and unchanged is not None:
                    state['om_status'] = {
                        'status': 'unchanged',
                        'skipped': True,
                        'as_of': unchanged.get('as_of'),
                    }
                    return
                with inputs.hot_cache(slow_inputs.data):
                    t_ref = time.monotonic()
                    try:
                        with coordinator_title_refresh():
                            status_result = refresh(self.admin, now=now, root=self.root)
                    finally:
                        stages['native_refresh'] = round(time.monotonic() - t_ref, 4)
                    state['om_status'] = status_result
                    pub_kwargs = {}
                    if isinstance(status_result, dict) and status_result.get('native_halted'):
                        pub_kwargs['native_halted'] = True
                        if status_result.get('native_halt_unit'):
                            pub_kwargs['native_halt_unit'] = status_result['native_halt_unit']
                    t_pub = time.monotonic()
                    try:
                        pub_res = projection.publish(
                            self.admin, publish_path=pub_path, state_dir=self.root, now=now,
                            roster_path=roster_path, refresh_status=False, force=True,
                            fingerprint_parts=fingerprint_parts, **pub_kwargs,
                        )
                    finally:
                        stages['publish'] = round(time.monotonic() - t_pub, 4)
                    if isinstance(pub_res, dict) and pub_res.get('native_halted') and isinstance(state.get('om_status'), dict):
                        updated = dict(state['om_status'], native_halted=True)
                        if pub_res.get('native_halt_unit') and not updated.get('native_halt_unit'):
                            updated['native_halt_unit'] = pub_res['native_halt_unit']
                        state['om_status'] = updated
                    if telemetry is not None:
                        telemetry['fingerprint_incomplete'] = bool(fingerprint_parts.incomplete)
        except Exception as error:
            state['om_status'] = {'status': 'unknown', 'reason': type(error).__name__}
        finally:
            if telemetry is not None:
                telemetry['stages_s'] = stages

    def project_status(self) -> dict:
        """Publish the shared /om status snapshot (hot path: live native reads + cached slow inputs)."""
        with self.exclusive('om') as mine:
            if not mine:
                return {'skipped': 'another projection is running'}
            from om_work import wake
            wake_path = self._om_wake_path()
            refresh_path = self._om_refresh_path()
            retry_path = wake_path.with_name('projection-retry.json')
            started = time.monotonic()
            retry_record_recovered = False
            try:
                retry_at = st.read_json(retry_path, strict=True)
                if type(retry_at) not in (int, float) or not 0 <= retry_at <= started + OM_INTERRUPTED_RETRY_S:
                    raise ValueError('Invalid projection retry deadline')
            except FileNotFoundError:
                retry_at = None
            except (ValueError, st.StoreError):
                retry_at = started
                retry_record_recovered = True
            deferred = retry_at is not None and retry_at > started

            if not deferred:
                # Persist the retry before consuming requests. If the write fails, the
                # request is still present. If this attempt dies, the timer will retry it.
                st.write_atomic(retry_path, st.canonical(started + OM_INTERRUPTED_RETRY_S))
            # Consume each latch once under lock. Later arrivals remain pending through exit.
            latches = wake.clear_wake_latches(wake_path=wake_path, refresh_path=refresh_path)
            try:
                active = profile(self.store.state()) is not None
            except (OSError, ValueError, st.StoreError) as error:
                if not deferred:
                    retry_at = time.monotonic() + OM_RETRY_S
                    st.write_atomic(retry_path, st.canonical(retry_at))
                return {'om_status': {'status': 'unknown', 'reason': type(error).__name__,
                                      'retry_in_s': round(max(0, retry_at - time.monotonic()), 3)}}
            if not active:
                retry_path.unlink(missing_ok=True)
                return {'skipped': 'monitoring is not active'}
            if deferred:
                return {'om_status': {'status': 'deferred', 'retry_in_s': round(retry_at - started, 3)}}

            local = {}
            telemetry: dict = {}
            now = self.clock()
            # A deferred explicit request is covered by the next retry, even if inputs recover meanwhile.
            self.refresh_status(local, now, force_refresh=bool(latches['refresh'] or retry_at is not None),
                                telemetry=telemetry)
            status = local['om_status']
            incomplete = telemetry.get('fingerprint_incomplete')
            failed = status.get('native_halted') or status['status'] == 'unknown'
            if incomplete or failed:
                retry_s = OM_RETRY_S if failed else OM_INCOMPLETE_RETRY_S
                st.write_atomic(retry_path, st.canonical(time.monotonic() + retry_s))
                status = dict(status, retry_in_s=retry_s)
                if incomplete:
                    status['fingerprint_incomplete'] = True
            else:
                retry_path.unlink()
            if retry_record_recovered:
                status = dict(status, retry_record_recovered=True)
            return {
                'om_status': status,
                'projection_wall_s': round(time.monotonic() - started, 3),
                'stages_s': telemetry.get('stages_s', {
                    'fingerprint': 0.0, 'inputs_load': 0.0, 'native_refresh': 0.0, 'publish': 0.0,
                }),
            }

    def refresh_inputs(self, *, force: bool = False) -> dict:
        """Refresh slow /om inputs (GitHub open/closed searches & Git) outside the hot `om` lock."""
        with self.exclusive('om-inputs') as mine:
            if not mine:
                return {'skipped': 'another slow refresh is running'}
            control = self.store.state()
            if profile(control) is None:
                return {'skipped': 'monitoring is not active'}
            started = time.monotonic()
            from om_work import slow_inputs as inputs
            from om_work import wake
            result = inputs.refresh(self.admin, self.root, clock=self.clock, force=force)
            if result.get('changed') and profile(self.store.state()) is not None:
                wake.request_wake(self._om_wake_path(), reason='slow-inputs')
            return {'om_inputs': result, 'inputs_wall_s': round(time.monotonic() - started, 3)}

    def _run_coordinator_quota_fallback(self, relay_admin, records, *, quota_snapshot=None,
                                        claude_reading=None, now=None) -> dict:
        """Detect usage-limit / out-of-credits coordinator panes and resume on the next #863 step (#915)."""
        import om_coordinator_launch as launch
        import om_pod_reads as pod_reads
        import om_quota_handoff
        from om_admin_fam_pod import Native, RELAY_PROJECT, pod_state_env
        from om_hermes_broker import pod_command

        def _make_local_orca(project):
            native = Native(project, store=self.store)
            runtime = None

            def local_orca(*words, timeout=None):
                nonlocal runtime
                write = words[:2] in (('terminal', 'create'), ('terminal', 'close'), ('terminal', 'send'), ('terminal', 'rename'))
                is_wait = words[:2] == ('terminal', 'wait')
                reply = native.orca(
                    *words, '--environment', 'local', write=write, timeout=timeout or 30,
                    bounded_read=not write and not is_wait,
                )
                observed = reply.get('_meta', {}).get('runtimeId')
                if not reply.get('ok') or not observed or runtime not in (None, observed):
                    raise launch.Refused('coordinator_launch_unproved')
                runtime = observed
                return reply['result']

            return native, local_orca

        def _objectives_reader():
            native = Native(RELAY_PROJECT, store=self.store)
            rc, raw, _ = native.call(
                pod_command('status', '--all', '--json'), timeout=20, bounded_read=True,
                env_extra=pod_state_env(home=c.HOME),
            )
            if rc != 0 or not isinstance(raw, bytes) or not raw or len(raw) > pod_reads.LIMIT:
                return {'objectives': [], 'coordinator_refusals': []}
            try:
                payload = pod_reads.loads(raw, parse_int=pod_reads._bounded_int)
            except (ValueError, RecursionError):
                return {'objectives': [], 'coordinator_refusals': []}
            if not isinstance(payload, dict):
                return {'objectives': [], 'coordinator_refusals': []}
            if 'schema' in payload and payload.get('schema') != pod_reads.SCHEMA:
                return {'objectives': [], 'coordinator_refusals': []}
            return {
                'objectives': payload.get('objectives') if isinstance(payload.get('objectives'), list) else [],
                'coordinator_refusals': (
                    payload.get('coordinator_refusals')
                    if isinstance(payload.get('coordinator_refusals'), list) else []
                ),
            }

        def _panes_reader(worktree, *, run_id=None, **shared):
            try:
                project, _ = launch.direct_worktree(worktree)
            except (ValueError, KeyError, TypeError):
                return []
            if not launch._is_registered_repo(project):
                return []
            _, local_orca = _make_local_orca(project)
            return launch._worktree_coordinator_panes(worktree, native=local_orca, run_id=run_id, include_screen=True,
                                                      **shared)

        def _candidates_reader(seats):
            """Every seat's panes from one shared worktree and terminal list, a few seats at a time (#1293)."""
            from om_orca_names import ORCA_SNAPSHOT_LIMIT, _rows

            _, shared = _make_local_orca(RELAY_PROJECT)
            inventory = launch._local_call(shared, 'worktree', 'ps', '--limit', str(ORCA_SNAPSHOT_LIMIT), timeout=10)
            terminals = _rows(launch._local_call(
                shared, 'terminal', 'list', '--limit', str(ORCA_SNAPSHOT_LIMIT), timeout=10), 'terminals')
            live = {row.get('worktreePath') for row in terminals if row.get('connected') is True}

            def read(seat):
                worktree, run_id = seat
                if worktree not in live:
                    return []
                try:
                    return _panes_reader(worktree, run_id=run_id, inventory=inventory, terminals=terminals)
                except Exception as error:
                    return error

            with concurrent.futures.ThreadPoolExecutor(max_workers=SEAT_READERS) as pool:
                return list(pool.map(read, seats))

        def _resumer(worktree, *, objective, refused_reason, refused_agent, prior_handle=None,
                     prior_route=None, trigger=None, run_id=None, pod_config_reader=None,
                     quota_snapshot=None, claude_reading=None, now=None,
                     before_send=None, release_send=None):
            try:
                project, _ = launch.direct_worktree(worktree)
            except (ValueError, KeyError, TypeError):
                return {'ok': False, 'code': 'coordinator_launch_unproved'}
            if not launch._is_registered_repo(project):
                return {'ok': False, 'code': 'coordinator_launch_unproved'}
            cfg_reader = pod_config_reader or self._pod_config_reader or om_quota_handoff._default_agy_config_reader
            try:
                raw_cfg = cfg_reader()
            except Exception:
                return {'ok': False, 'code': 'pod_config_unreadable'}
            holds = (
                raw_cfg
                if isinstance(raw_cfg, dict) and isinstance(raw_cfg.get('ok'), bool) and 'paused_agents' in raw_cfg
                else om_quota_handoff.parse_pod_config_holds(raw_cfg, now=now)
            )
            native, local_orca = _make_local_orca(project)
            prior_reserved = launch._route_reserved_tier(prior_route)
            if prior_reserved is None:
                try:
                    wt_path = pathlib.Path(worktree)
                    stored_prior = (
                        launch._stored_coordinator_receipt_route(wt_path, prior_handle)
                        if prior_handle is not None else None
                    )
                    if stored_prior is None:
                        latest_prior = launch._latest_stored_coordinator_receipt_route(wt_path)
                        if latest_prior is not None and (prior_route is None or (isinstance(prior_route, dict) and dict(latest_prior) == dict(prior_route))):
                            stored_prior = latest_prior
                    prior_reserved = launch._route_reserved_tier(stored_prior)
                except (OSError, ValueError, TypeError):
                    prior_reserved = None
            req_payload = {
                'worktree': str(worktree),
                'objective': objective,
                'refused_reason': refused_reason,
                'refused_agent': refused_agent,
                'prior_handle': prior_handle,
                'prior_route': dict(prior_route) if isinstance(prior_route, dict) else prior_route,
                'holds': holds,
                'quota_snapshot': quota_snapshot,
                'claude_reading': claude_reading,
                'now': now,
            }
            if prior_reserved in ('standard', 'complex'):
                req_payload['reserved_tier'] = prior_reserved
            if trigger in ('pane_banner', 'recorded_refusal', 'codex_quota_exhausted',
                           'agy_quota_exhausted', 'pane_content_refusal'):
                req_payload['trigger'] = trigger
            if isinstance(run_id, str) and pod_reads.RUN.fullmatch(run_id):
                req_payload['run_id'] = run_id
            looked = self._look_for_old_tabs(worktree, project, beside=prior_handle)
            if 'code' not in looked:
                req_payload['seen'] = looked['tabs']
            elif looked['code'] == 'watch_inactive':
                return {'ok': False, 'code': 'watch_inactive', 'nothing_started': True}
            else:       # The seat stays as it is; the next sweep looks again.
                if lead := self._project_lead_run(project):
                    self._name_held_restarts((), (), lead, self.store.state().get('epoch'), stuck=[
                        {**looked, 'job': objective, 'worktree': str(worktree), 'made': False, 'since': self.clock()}])
                return {'ok': False, 'code': 'coordinator_old_tab_open', 'nothing_started': True, 'detail': looked['detail']}
            req = json.dumps(req_payload, sort_keys=True)
            rc, raw, _ = native.call(
                [PYTHON, '-I', '-B', '-c', WATCH_QUOTA_RESUME_CODE, str(c.INSTALLED / 'lib'), req],
                write=True, timeout=60, cwd=str(c.HOME / 'dev' / project),
                env_extra=pod_state_env(home=c.HOME),
            )
            if rc != 0 or not isinstance(raw, bytes) or not raw or len(raw) > 65536:
                return {'ok': False, 'code': 'quota_resume_prepare_failed'}
            try:
                prepared = pod_reads.loads(raw, parse_int=pod_reads._bounded_int)
            except (ValueError, RecursionError):
                return {'ok': False, 'code': 'quota_resume_prepare_failed'}
            if not isinstance(prepared, dict) or prepared.get('ok') is not True:
                raw_code = prepared.get('code') if isinstance(prepared, dict) else None
                code = (
                    raw_code
                    if isinstance(raw_code, str) and re.fullmatch(r'[a-z0-9_]{1,48}', raw_code)
                    else 'quota_resume_prepare_failed'
                )
                if isinstance(prepared, dict) and prepared.get('nothing_started') is True:
                    # A tab opened after the look. Nothing was closed or started, so the next sweep tries again.
                    return {'ok': False, 'code': 'coordinator_old_tab_open', 'nothing_started': True,
                            'detail': str(prepared.get('detail'))[:300]}
                return {'ok': False, 'code': code}
            from om_roles_thin import COORDINATOR_ROUTES_BY_TIER, coordinator_route_tier

            new_binding = prepared.get('terminal')
            selected_route = prepared.get('route')
            raw_selection = prepared.get('selection') if isinstance(prepared.get('selection'), dict) else {}
            prepared_reserved = prepared.get('reserved_tier')
            if prepared_reserved is None:
                prepared_reserved = raw_selection.get('reserved_tier')
            if prepared_reserved is not None and prepared_reserved not in ('standard', 'complex'):
                return {'ok': False, 'code': 'coordinator_resume_unconfirmed'}
            prior_tier = prior_reserved or (coordinator_route_tier(prior_route, recorded=True) if isinstance(prior_route, dict) else None)
            selected_tier = coordinator_route_tier(selected_route) if isinstance(selected_route, dict) else None
            chain = COORDINATOR_ROUTES_BY_TIER[prior_tier or selected_tier or 'standard']
            is_content_handoff = (
                trigger == 'pane_content_refusal'
                or prepared.get('handoff_reason') == 'content_refusal'
            )
            refused_idx = next(
                (idx for idx, step in enumerate(chain) if step['agent'] == refused_agent),
                None,
            )
            selected_idx = (
                next(
                    (idx for idx, step in enumerate(chain)
                     if step['agent'] == selected_route.get('agent')
                     and step['model'] == selected_route.get('model')
                     and step['effort'] == selected_route.get('effort')),
                    None,
                )
                if isinstance(selected_route, dict) else None
            )
            if (not launch.valid_coordinator_binding(new_binding)
                    or new_binding['worktreePath'] != str(worktree)
                    or new_binding['handle'] == prior_handle
                    or not launch.valid_coordinator_route(selected_route)
                    or (prior_tier is not None and selected_tier != prior_tier)
                    or (prior_tier is not None and prepared_reserved is not None and prepared_reserved != prior_tier)
                    or selected_route['agent'] == refused_agent
                    or (is_content_handoff and refused_idx is not None and (selected_idx is None or selected_idx <= refused_idx))):
                return {'ok': False, 'code': 'coordinator_resume_unconfirmed'}

            max_step = len(chain)
            step_index = (selected_idx + 1) if selected_idx is not None else 1
            safe_skips = []
            raw_skips = raw_selection.get('skips')
            if isinstance(raw_skips, list):
                for item in raw_skips[:max_step]:
                    if not isinstance(item, dict):
                        continue
                    item_route = item.get('route')
                    item_reasons = item.get('reasons')
                    if not launch.valid_coordinator_route(item_route):
                        continue
                    valid_reasons = [
                        r for r in (item_reasons if isinstance(item_reasons, list) else [])[:8]
                        if isinstance(r, str) and re.fullmatch(r'[a-z0-9_]{1,48}', r)
                    ]
                    safe_skips.append({'route': dict(item_route), 'reasons': valid_reasons or ['unavailable']})
            effective_reserved = prior_tier or prepared_reserved
            safe_selection = {
                'step_index': step_index,
                'skips': safe_skips,
                **({'reserved_tier': effective_reserved} if effective_reserved in ('standard', 'complex') else {}),
            }
            base_result = {
                'terminal': dict(new_binding),
                'route': dict(selected_route),
            }
            new_handle = new_binding['handle']
            wait_budget_ms = launch.COORDINATOR_RESUME_WAIT_MS
            confirm_deadline = time.monotonic() + wait_budget_ms / 1000.0 + launch.COORDINATOR_RECEIPT_TIMEOUT
            wait_satisfied = False
            with contextlib.suppress(Exception):
                waited = local_orca(
                    'terminal', 'wait', '--terminal', new_handle, '--for', 'tui-idle',
                    '--timeout-ms', str(wait_budget_ms),
                    timeout=min(wait_budget_ms / 1000.0 + 5.0, max(1.0, confirm_deadline - time.monotonic())),
                )
                wait_row = waited.get('wait') if isinstance(waited, dict) else None
                wait_satisfied = isinstance(wait_row, dict) and wait_row.get('satisfied') is True and not wait_row.get('blockedReason')
            receipt, error = launch._verify_coordinator_replacement(
                pathlib.Path(worktree), new_binding, selected_route, native=local_orca, deadline=confirm_deadline,
            )
            if receipt is None:
                return {
                    **base_result,
                    'ok': False,
                    'confirmed': False,
                    'receipt_verified': False,
                    'action': 'resume_unconfirmed',
                    'code': error or 'coordinator_resume_unconfirmed',
                }
            prompt_sent = False
            prompt_err = None
            if wait_satisfied:
                handoff_reason = (
                    prepared.get('handoff_reason')
                    if prepared.get('handoff_reason') in ('quota_refusal', 'content_refusal')
                    else (om_quota_handoff.classify_coordinator_refusal(refused_reason) or 'quota_refusal')
                )
                prompt_text = launch._coordinator_resume_prompt(
                    objective, selected_route, safe_selection,
                    prior_route=prior_route, handoff_reason=handoff_reason,
                    refusal_reason=refused_reason,
                    handover_commands=launch.recorded_route_switch_handovers(worktree, objective, run_id),
                )
                prompt_deadline = max(confirm_deadline, time.monotonic() + launch.COORDINATOR_PROMPT_SUBMIT_TIMEOUT)
                if callable(before_send):
                    before_send(new_handle)
                prompt_sent, prompt_err = launch._send_coordinator_prompt(
                    new_handle, prompt_text, agent=selected_route['agent'],
                    call_orca=local_orca, deadline=prompt_deadline,
                )
            if not prompt_sent:
                fail_code = (
                    prompt_err if prompt_err in launch.COORDINATOR_PROMPT_DISTINCT_CODES
                    else 'coordinator_prompt_unconfirmed'
                )
                if fail_code == 'prompt_not_taken' and callable(release_send):
                    release_send(new_handle)
                return {
                    **base_result,
                    'ok': False,
                    'confirmed': False,
                    'receipt_verified': True,
                    'action': 'prompt_not_taken' if fail_code == 'prompt_not_taken' else 'prompt_unconfirmed',
                    'code': fail_code,
                    'prompt_sent': False,
                }
            return {
                **base_result,
                'ok': True,
                'confirmed': True,
                'receipt_verified': True,
                'action': 'resumed',
                'prompt_sent': True,
            }

        sweep_now = float(self.clock() if now is None else now)

        def _shared_handoff_reader():
            import om_resume_stopped as rs
            import om_start_ready as sr

            try:
                uid = c.uidgid()[0]
            except KeyError:
                if os.geteuid() != 0:
                    return {}
                raise
            return rs.read_watch_restart_handoffs_readonly(
                sr.StartReadyEnv(owner_uid=uid, now=sweep_now), now=sweep_now,
            )

        return om_quota_handoff.sweep_coordinator_quota_fallbacks(
            relay_admin,
            records,
            quota_snapshot=quota_snapshot,
            claude_reading=claude_reading,
            pod_config_reader=self._pod_config_reader,
            objectives_reader=_objectives_reader,
            panes_reader=_panes_reader,
            candidates_reader=_candidates_reader,
            resumer=_resumer,
            shared_handoff_reader=_shared_handoff_reader,
            woken={slot.rsplit(':', 1)[0] for slot in self._read_watch_state().get('limit_menus') or {}},
            unclassified_refusal_observer=self._record_neon_refusal_finding,
            now=sweep_now,
        )

    def _record_neon_refusal_finding(self, finding: dict) -> bool:
        """Best-effort bounded, redacted capture of unclassified Antigravity/Neon refusal-shaped stops."""
        import om_redact

        try:
            if not isinstance(finding, dict):
                return False
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = self.root / NEON_REFUSAL_FINDINGS
            rows = []
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
                with os.fdopen(fd, 'rb') as stream:
                    info = os.fstat(stream.fileno())
                    if stat_mod.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        raw = stream.read(NEON_REFUSAL_MAX_BYTES + 1)
                        if len(raw) <= NEON_REFUSAL_MAX_BYTES:
                            parsed = json.loads(raw)
                            if (isinstance(parsed, dict) and parsed.get('schema') == NEON_REFUSAL_SCHEMA
                                    and isinstance(parsed.get('findings'), list)):
                                rows = [item for item in parsed['findings'] if isinstance(item, dict)]
            except (FileNotFoundError, OSError, ValueError, RecursionError):
                rows = []

            clean = om_redact.scrub_json(finding)
            if not isinstance(clean, dict):
                return False
            key = (clean.get('objective'), clean.get('terminal'), clean.get('matched_source'), clean.get('banner_excerpt'))
            existing = next(
                (item for item in reversed(rows)
                 if (item.get('objective'), item.get('terminal'), item.get('matched_source'), item.get('banner_excerpt')) == key),
                None,
            )
            if existing is not None:
                rows.remove(existing)
                existing['last_seen_at'] = clean.get('last_seen_at', clean.get('observed_at'))
                existing['observations'] = (existing.get('observations') if type(existing.get('observations')) is int else 1) + 1
                rows.append(existing)
            else:
                rows.append(clean)
            rows = rows[-NEON_REFUSAL_MAX_ENTRIES:]

            doc = {'schema': NEON_REFUSAL_SCHEMA, 'findings': rows}
            payload = st.canonical(doc)
            while len(payload) > NEON_REFUSAL_MAX_BYTES and len(rows) > 1:
                rows = rows[1:]
                doc = {'schema': NEON_REFUSAL_SCHEMA, 'findings': rows}
                payload = st.canonical(doc)
            if len(payload) > NEON_REFUSAL_MAX_BYTES and rows:
                rows[-1] = {**rows[-1], 'banner_excerpt': str(rows[-1].get('banner_excerpt') or '')[:200]}
                payload = st.canonical({'schema': NEON_REFUSAL_SCHEMA, 'findings': rows})
            if len(payload) > NEON_REFUSAL_MAX_BYTES:
                return False
            st.write_atomic(path, payload, 0o600)
            return True
        except Exception:
            return False

    def _load_sweep_state(self):
        try:
            return self.load()
        except OSError:
            # A persistent read failure prevents the normal failed-unit check and outbox flush.
            # The relay keeps the same notice key for 24 hours, including across monitor restarts.
            with contextlib.suppress(Exception):
                self._record_watch_pass(self.clock(), gap=True)
            with contextlib.suppress(Exception):
                self.send('⚠️ <b>Watch cannot read its state file</b>\n\n'
                          'Other monitor alerts must wait until Watch can read '
                          f'<code>{html.escape(str(self.state_path))}</code> again.\n\n'
                          'Check the service with <code>systemctl status om-monitor.service</code>.\n'
                          '<i>The monitor will retry on the next sweep.</i>',
                          'ce-monitor:state-unreadable')
            raise

    def sweep(self) -> dict:
        with self.exclusive() as mine:
            if not mine:
                return {'skipped': 'another sweep is running'}
            try:
                admin_state = self.store.state()
            except Exception:
                state, now = self._load_sweep_state(), self.clock()
                pending = self._begin_watch_pass(state, now)
                if self._finish_watch_pass(state, now, pending, True):
                    self.save(state)
                raise
            prof = profile(admin_state)
            if prof is None:
                return {'skipped': 'monitoring is not active'}
            state = self._load_sweep_state()
            now = self.clock()
            sweep_id = 'sw-' + secrets.token_hex(4)
            try:            # seats come back in their own service (#1304); the sweep only starts it when some are owed
                if admin_state.get('setup'):
                    import om_orca_restart
                    seats = om_orca_restart.wake_owed(self.store)
                    if seats.get('status') != 'noop':
                        state['boot_resume'] = seats
            except Exception as error:
                state['boot_resume'] = {'status': 'error', 'error': type(error).__name__}
            steps, step_from = [], time.monotonic()
            round_ends = step_from + PROFILE['interval_s']

            def step_done(name):
                nonlocal step_from
                step_at = time.monotonic()
                steps.append(f'{name}={step_at - step_from:.0f}')
                step_from = step_at

            try:
                self.flush(state)                  # anything the last sweep could not deliver goes first
            except (OSError, st.StoreError):
                self._record_watch_pass(now, gap=True)
                raise  # Never send past a failed outbox migration fence.
            pending = self._begin_watch_pass(state, now)  # also saves the flushed outbox before Watch
            gap = None
            try:
                from om_admin_store import admission_budget
                from om_peer import Refusal
                with admission_budget(seconds=WATCH_BUDGET_S):     # as a deadline the shorter default would win (#1293)
                    state['watch'] = self._watch_upkeep(now)
            except Exception as error:
                gap = True
                state['watch'] = {'status': 'failed', 'problem': type(error).__name__}
            step_done('watch')
            if state['watch'].get('status') == 'ran' and os.geteuid() == 0:
                try:
                    cgroup = pathlib.Path('/proc/self/cgroup').read_text().splitlines()
                    in_monitor_service = '0::/system.slice/om-monitor.service' in cgroup
                except Exception as error:
                    in_monitor_service = False
                    state['watch']['coordinator_start'] = {'ok': False, 'code': type(error).__name__}
                    state['watch']['coordinator_restart'] = {'ok': False, 'code': type(error).__name__}
                    gap = True
                if in_monitor_service:
                    import om_delivery_admission as admission
                    owner_gap_week = None

                    def note_accounting_gap(at):
                        nonlocal owner_gap_week
                        owner_gap_week = admission.china_iso_week(at)
                        if self._record_watch_pass(at, gap=True, pending=pending):
                            pending.clear()
                            return
                        week = owner_gap_week
                        pending[week] = max(at, pending.get(week, 0))
                        marks = state['pending_watch_gaps']
                        marks[week] = max(pending[week], marks.get(week, 0))
                        if len(marks) > admission.WEEKLY_MAX_WEEKS:
                            del marks[min(marks)]
                        try:
                            self.save(state)
                        except (OSError, st.StoreError):
                            print('om-monitor: weekly gap could not be saved in either store', file=sys.stderr)

                    try:
                        with admission_budget(seconds=180):
                            state['watch']['coordinator_start'] = self._watch_start_ready(
                                admin_state.get('epoch'), quota_state=state.get('quota_handoff'),
                                on_accounting_gap=note_accounting_gap,
                            )
                    except Exception as error:
                        state['watch']['coordinator_start'] = {'ok': False, 'code': type(error).__name__}
                    self._record_delivery_turn(state['watch']['coordinator_start'])
                    step_done('start')
                    try:
                        with admission_budget(seconds=180):
                            state['watch']['coordinator_restart'] = self._watch_restart_stopped(
                                admin_state.get('epoch'), quota_state=state.get('quota_handoff'),
                            )
                    except Exception as error:
                        state['watch']['coordinator_restart'] = {'ok': False, 'code': type(error).__name__}
                    self._record_delivery_turn(state['watch']['coordinator_restart'])
                    step_done('restart')
                    from om_start_ready import _classify_refusal_non_start
                    start = state['watch']['coordinator_start']
                    if owner_gap_week is not None:
                        # The immediate write covered its week. Only a distinct sweep week still needs a pass.
                        gap = None if owner_gap_week == admission.china_iso_week(now) else False
                    else:
                        gap = (start.get('queue_state') == 'unavailable' or
                               (not start.get('ok') and _classify_refusal_non_start(start.get('code')) == 'unavailable'))
                    try:
                        state['watch']['delivery_pressure'] = self._watch_delivery_pressure(admin_state.get('epoch'))
                    except Exception as error:
                        state['watch']['delivery_pressure'] = {'ok': False, 'code': type(error).__name__}
                    try:
                        with admission_budget(seconds=60), st.admission_phase('priority_queue'):
                            epoch_id = admin_state.get('epoch')
                            if not self._watch_control_active(epoch_id)[0]:
                                epoch_id = -1
                            # The owner unit spends the same 45-second command allowance on
                            # one snapshot and optional ageing, including its fresh write proof.
                            deadline = min(time.monotonic() + 45, st.admission_deadline())
                            observed = self._watch_ready_unit(WATCH_PRIORITY_CODE, str(epoch_id),
                                                              str(deadline), timeout=45)
                            if observed.get('ok') is True and isinstance(observed.get('rows'), list):
                                ageing = observed.get('ageing')
                                if isinstance(ageing, dict) and ageing.get('ok') is False:
                                    state['watch']['priority_ageing'] = ageing
                                watch_change(self.store, lambda watch: watch.update(
                                    priority_queue={'rows': observed['rows'], 'observed_at': now,
                                                    'omitted': observed.get('omitted', 0)}), now,
                                    admission=True, before_replace=st.admission_check)
                            elif observed.get('ok') is False:
                                state['watch']['priority_observe'] = observed
                    except Refusal as error:
                        if error.code != 'admission_deadline':
                            raise
                        state['watch']['priority_observe'] = {'ok': False, 'code': error.code}
                    except (OSError, ValueError, st.StoreError):
                        pass  # Keep the last complete snapshot, which expires in the projection.
                    try:
                        self._watch_install_mail()
                    except (OSError, ValueError, st.StoreError):
                        pass
                    step_done('queues')
            if not self._finish_watch_pass(state, now, pending, gap):
                state['watch'].setdefault('problem', 'weekly counters unavailable')
            if state['watch'].get('status') == 'failed':
                with contextlib.suppress(Exception):
                    self.save(state)
            try:
                self._watch_pending_pod(state, now)
            except Exception:
                pass
            current_boot = st.boot_id()
            findings, covers, extra = self.collect(state)
            step_done('checks')
            disk_out = None
            disk_forecasts: dict[str, dict] = {}
            if self._disk_check is not None or self.collectors is None:
                try:
                    disk_out = (self._disk_check or collect_disk_usage)()
                    state['disk_usage'] = disk_out.get('readings') or {}
                    covers = covers + _merge_disk_findings(findings, disk_out)
                    disk_forecasts, forecast_findings = _update_disk_history(state, disk_out, now, boot_id=current_boot)
                    findings.extend(forecast_findings)
                except Exception as error:
                    disk_out = None
                    state['disk_usage'] = {'error': type(error).__name__}
            if self._pressure_check is not None or self.collectors is None:
                try:
                    pressure_out = (self._pressure_check or collect_pressure)()
                    state['pressure'] = pressure_out.get('readings') or {}
                    findings.extend(pressure_out.get('findings') or ())
                    covers = covers + list(pressure_out.get('covers') or ())
                except Exception as error:
                    state['pressure'] = {'error': type(error).__name__}
                    findings.append(blind('dev', 'pressure', f'{type(error).__name__}: {str(error)[:160]}'))
            exited_findings = self.check_exited_tabs(state, now)
            if exited_findings:
                findings.extend(exited_findings)
                covers = covers + ['orca/role-exited:']
            covers = covers + ['monitor/watch', 'monitor/watch-restart-held']
            if state['watch'].get('problem') or state['watch'].get('dropped'):
                findings.append(finding('monitor', 'watch', 'WARN', 'Watch could not deliver: '
                    + str(state['watch'].get('problem') or str(state['watch']['dropped']) + ' mail dropped without proof')
                    + '. Later events are still mailed; see docs/run/ADMIN.md, Watch.', source='watch'))
            restart_res = state['watch'].get('coordinator_restart')
            if isinstance(restart_res, dict) and restart_res.get('code') == 'restart_held_sleeping_session':
                findings.append(finding(
                    'monitor', 'watch-restart-held', 'WARN',
                    'Watch held coordinator restart (restart_held_sleeping_session): Orca lists a sleeping or '
                    'non-dead agent session in the worktree; no duplicate pane was created. See docs/run/ADMIN.md, Watch.',
                    source='watch',
                ))
            _reset_pressure_on_boot_change(state, current_boot)
            disk_aliases, disk_devices = _reconcile_disk_state(state, disk_out, findings)
            ctx = self.context(admin_state, extra, state, now=now)
            judged = judge(findings, ctx)
            self._record_checkout_newer(judged, ctx, now)
            if state['watch'].get('status') == 'ran' and self._watch_upkeep == self.watch:
                try:
                    cn_done = self._deliver_checkout_newer_mail(now)
                    if cn_done:
                        state['watch']['mailed'] = state['watch'].get('mailed', 0) + cn_done.get('mailed', 0)
                        state['watch']['dropped'] = state['watch'].get('dropped', 0) + cn_done.get('dropped', 0)
                        if cn_done.get('problem') and not state['watch'].get('problem'):
                            state['watch']['problem'] = cn_done['problem']
                except Exception as error:
                    if not state['watch'].get('problem'):
                        state['watch']['problem'] = 'checkout newer ' + type(error).__name__
                if ((state['watch'].get('problem') or state['watch'].get('dropped'))
                        and not any(f.get('key') == 'monitor/watch' for f in judged)):
                    watch_f = finding('monitor', 'watch', 'WARN', 'Watch could not deliver: '
                        + str(state['watch'].get('problem') or str(state['watch']['dropped']) + ' mail dropped without proof')
                        + '. Later events are still mailed; see docs/run/ADMIN.md, Watch.', source='watch')
                    findings.append(watch_f)
                    judged.extend(judge([watch_f], ctx))
            events = advance(state, judged, covers, now, boot_id=current_boot)
            _finish_disk_state(state, disk_aliases, disk_devices)
            doing = self.repairs(state, events, admin_state, now)
            self.tell_director(state, events, judged, now)
            owner_events = [e for e in events if not e.get('lead_only')]
            notice = compose(owner_events, judged, state, now, doing=doing, sweep_id=sweep_id)
            if notice:
                alert_html = render_network_alert_html(owner_events, judged, state, now, doing=doing, sweep_id=sweep_id,
                                                       report=notice)
                self.enqueue(state, notice, silent=notice['kind'] == 'recovery', text_html=alert_html, events=owner_events)
            self.backup_notice(state, extra.get('hermes_backup'), now, sweep_id)
            if state['outbox']:
                self.save(state)
                self.flush(state)
                self.save(state)
            # Reconcile Claude weekly holds and pause AGY dispatches at observed weekly or 5-hour zero.
            step_done('notices')
            quota_records = None
            quota_snapshot = None
            claude_reading = None
            relay_admin = None
            try:
                import types
                quota_state = state.setdefault('quota_handoff', {})
                relay_admin = types.SimpleNamespace(relay=self.control)

                class _QuotaRecords:
                    def snapshot(self_rec):
                        return quota_state

                    def _change(self_rec, fn):
                        fn(quota_state)
                        self.save(state)

                quota_records = _QuotaRecords()
                if self._quota_upkeep is not None:
                    state['quota_handoff_last'] = self._quota_upkeep(relay_admin, quota_state, None, now=self.clock())
                else:
                    import om_orca_quota
                    import om_quota_handoff
                    from om_claude_usage import tick as _claude_tick

                    try:
                        claude_reading = _claude_tick()
                    except Exception:
                        claude_reading = None
                    try:
                        quota_snapshot = om_orca_quota.read_quota(
                            now=None if self.clock is time.time else self.clock(),
                            state_dir=self.root,
                        )
                    except Exception:
                        quota_snapshot = None

                    state['quota_handoff_last'] = om_quota_handoff.upkeep(
                        relay_admin, quota_records, claude_reading, clock=self.clock,
                        agy_hold_runner=self._agy_hold_runner,
                        pod_config_reader=self._pod_config_reader,
                        agy_usage=quota_snapshot,
                        agy_reader=lambda: quota_snapshot,
                        overlay_end_runner=self._overlay_end_runner,
                        agy_log_dir=om_quota_handoff.AGY_LOG_DIR if self.clock is time.time else None,
                    )
            except Exception as error:
                state['quota_handoff_last'] = {'status': 'unknown', 'error': type(error).__name__}
            # Auto-resume idle quota-exhausted coordinators on the next #863 step (#915) without overwriting upkeep status.
            step_done('quota')
            if quota_records is not None and isinstance(state.get('quota_handoff_last'), dict):
                try:
                    if self._coordinator_fallback_sweep is not None:
                        state['quota_handoff_last']['coordinator_fallbacks'] = self._coordinator_fallback_sweep(
                            relay_admin, quota_records,
                            quota_snapshot=quota_snapshot, claude_reading=claude_reading, now=self.clock(),
                        )
                    elif (os.geteuid() == 0 and admin_state.get('mode') == 'normal'
                          and not self.store.foreign()):
                        try:
                            cgroup = pathlib.Path('/proc/self/cgroup').read_text(encoding='utf-8', errors='replace')
                        except OSError:
                            cgroup = ''
                        if '0::/system.slice/om-monitor.service' in cgroup.splitlines():
                            state['quota_handoff_last']['coordinator_fallbacks'] = self._run_coordinator_quota_fallback(
                                relay_admin, quota_records,
                                quota_snapshot=quota_snapshot, claude_reading=claude_reading, now=self.clock(),
                            )
                except Exception as error:
                    state['quota_handoff_last']['coordinator_fallbacks'] = {
                        'status': 'unknown', 'error': type(error).__name__,
                    }
            step_done('seat-search')
            view = health_view(judged, now)
            state['view'] = view
            counters = state['counters']
            counters['sweeps'] += 1
            state['last_sweep'] = {'id': sweep_id, 'at': iso(now), 'boot_id': current_boot,
                                   'findings': len(judged), 'events': len(events),
                                   'blind': sorted(f['key'] for f in judged if f['condition'].startswith('observed:'))}
            self.save(state)
            if prof.get('anchor'):
                self.anchor(state, judged, now)
            self.save(state)
            try:            # every sweep makes observation records; finished ones do not stay forever
                prune_operations(self.store)
            except Exception:
                pass
            try:            # an unknown effect is read back natively before anything retries it
                if admin_state.get('setup') and self.store.list(states={'unknown'}):
                    self.admin().reconcile()
            except Exception:
                pass
            try:            # Orca maintenance holds are reported (notice + needs-you); the sweep never releases them
                if admin_state.get('setup'):
                    import om_orca_maintenance
                    om_orca_maintenance.sweep(self.store)
            except Exception:
                pass
            try:
                if admin_state.get('setup') and admin_state.get('mode') == 'normal':
                    from om_roles_thin import repair_missing_sidebar_parents

                    for repair in repair_missing_sidebar_parents(self.store):
                        print('Sidebar: ' + repair, file=sys.stderr)
            except Exception as error:
                print('Sidebar repair unavailable: ' + type(error).__name__, file=sys.stderr)
            try:            # a completion notice the relay did not take (a restart, Telegram away)
                import om_admin
                if admin_state.get('setup') and any(om_admin.needs_announcement(o) for o in self.store.list()):
                    self.admin().announce_pending()
            except Exception:
                pass
            try:            # one cleanup failure never skips existing expiry/compaction
                from om_owner_requests import Requests
                requests = Requests(self.store, clock=self.clock)
                notice_settlement = requests.settle_notices()
            except Exception:
                notice_settlement = {'operation': None, 'route': None, 'role': None, 'settled': None}
            try:            # retain every live inbox obligation; compact only settled, presented outcomes
                from om_owner_requests import Requests
                requests = Requests(self.store, clock=self.clock)
                requests.expire()
                requests.compact(now - 30 * 86400)
            except Exception:
                pass  # Applied notice settlements keep their count even if later maintenance failed.
            self._publish_findings(judged, sweep_id=sweep_id, state=state, release_job=ctx.get('release_job'))
            try:
                space_scan = self._resolve_space_scan(state, disk_out, now, boot_id=current_boot)
            except Exception as error:
                space_scan = {
                    'available': False, 'status': 'unavailable', 'reason': type(error).__name__,
                    'day': dt.datetime.fromtimestamp(float(now), tz=CHINA_TZ).strftime('%Y-%m-%d'),
                    'scanned_at': round(float(now), 3), 'scanned_iso': iso(now),
                }
            if space_scan is not None and state.get('space_scan') is space_scan:
                try:
                    self.save(state)
                except Exception as error:
                    print(f'om-monitor: post-scan state save failed ({type(error).__name__})', file=sys.stderr)
            ms_now = self.clock()
            try:
                memory_services = (
                    self._memory_services_collector(ms_now)
                    if self._memory_services_collector is not None
                    else collect_memory_services(now=ms_now)
                )
            except Exception as error:
                memory_services = {
                    'available': False, 'status': 'unavailable', 'reason': type(error).__name__,
                    'reasons': [], 'partial': False, 'metric': 'cgroup_memory_current',
                    'cadence_s': int(PROFILE['interval_s']), 'sampled_at': round(float(ms_now), 3), 'items': [],
                }
            mt_now = self.clock()
            try:
                memory_tools = (
                    self._memory_tools_collector(mt_now)
                    if self._memory_tools_collector is not None
                    else collect_memory_tools(now=mt_now)
                )
            except Exception as error:
                memory_tools = {
                    'available': False, 'status': 'unavailable', 'reason': type(error).__name__,
                    'reasons': [], 'partial': False, 'metric': 'summed_rss',
                    'cadence_s': int(PROFILE['interval_s']), 'sampled_at': round(float(mt_now), 3), 'items': [],
                }
            ph_now = self.clock()
            edge_preview_ctx = extra.get('edge_preview_routes') if isinstance(extra, dict) else None
            try:
                if self._preview_health_collector is not None:
                    preview_health = self._preview_health_collector(
                        ph_now, edge_preview_ctx, state.get('preview_health'),
                    )
                else:
                    preview_health = collect_preview_health(
                        edge_context=edge_preview_ctx,
                        prev_state=state.get('preview_health'),
                        now=ph_now,
                        clock=self.clock,
                    )
            except Exception as error:
                preview_health = {
                    'available': False, 'status': 'unavailable', 'reason': type(error).__name__,
                    'observed_at': iso(ph_now), 'cadence_s': int(PROFILE['interval_s']),
                    'edge_cadence_s': int(PROFILE['interval_s']) * int(COLLECTOR_CADENCE.get('edge', 2)),
                    'edge_observed_at': edge_preview_ctx.get('observed_at') if isinstance(edge_preview_ctx, dict) else None,
                    'items': {},
                }
            if isinstance(preview_health, dict) and isinstance(preview_health.get('items'), dict):
                failing_tracker = {
                    pid: {
                        'identity': entry['identity'],
                        'failing_since': entry['health']['failing_since'],
                    }
                    for pid, entry in preview_health['items'].items()
                    if isinstance(entry, dict)
                    and isinstance(entry.get('identity'), dict)
                    and isinstance(entry.get('health'), dict)
                    and isinstance(entry['health'].get('failing_since'), str)
                }
                if state.get('preview_health') != {'items': failing_tracker}:
                    state['preview_health'] = {'items': failing_tracker}
                    try:
                        self.save(state)
                    except Exception as error:
                        print(f'om-monitor: preview health state save failed ({type(error).__name__})', file=sys.stderr)
            self._publish_storage(
                disk_forecasts, space_scan,
                memory_services=memory_services, memory_tools=memory_tools,
                preview_health=preview_health, sweep_id=sweep_id,
            )
            step_done('upkeep')
            left = min(WATCH_BUDGET_S, round_ends - time.monotonic())       # later, the next round looks first anyway
            if state['watch'].get('status') == 'ran' and self._watch_upkeep == self.watch and left > 50 + WATCH_READ_S:
                try:
                    with st.admission_budget(seconds=left):
                        done = self.watch(self.clock(), ci_only=True)
                    problem = done.get('problem') or done.get('dropped') and f"{done['dropped']} mail dropped without proof"
                except Exception as error:
                    problem = type(error).__name__
                if problem:
                    print(f'om-monitor: second look at GitHub runs: {problem}', file=sys.stderr)
                step_done('github')
            print(f'om-monitor: {sweep_id} seconds: ' + ' '.join(steps), file=sys.stderr)      # one line a round (#1293)
            return {'sweep': sweep_id, 'findings': len(judged), 'events': [e['event'] + ' ' + e['key'] for e in events],
                    'open': sorted(k for k, r in state['keys'].items() if r.get('phase') in ('open', 'flapping')),
                    'investigation': None, 'observation': None, 'notice_settlement': notice_settlement}

    def _installed_release_stamp(self) -> list | None:
        rel = self._read_installed_release()
        if not isinstance(rel, dict):
            return None
        return [rel.get('version'), rel.get('source_commit'), rel.get('source_tree')]

    def collect(self, state=None):
        defaults = self.collectors is None
        collectors = self.default_collectors() if defaults else self.collectors
        publication = st.PublicationReader(self.store) if defaults else None
        findings, covers, extra = [], [], {}
        cache = state.setdefault('collector_cache', {}) if (defaults and isinstance(state, dict)) else None
        sweep_num = int((state or {}).get('counters', {}).get('sweeps', 0)) if isinstance(state, dict) else 0
        release_stamp = self._installed_release_stamp() if (cache is not None and 'update-status' in collectors) else None

        to_run = {}
        for name, fn in collectors.items():
            cadence = COLLECTOR_CADENCE.get(name, 1) if cache is not None else 1
            if cache is not None and cadence > 1 and (sweep_num % cadence != 0) and name in cache:
                cached = cache[name]
                if name == 'update-status' and (
                    'installed_stamp' not in cached or cached.get('installed_stamp') != release_stamp
                ):
                    to_run[name] = fn
                    continue
                findings += [dict(item, cached=True) for item in cached.get('findings', ())]
                extra.update(cached.get('context') or {})
                if name == 'update-status':
                    extra['release_cached'] = True
            else:
                to_run[name] = fn

        def guarded(name, fn):
            try:
                if publication is not None and name == 'edge':
                    with publication.bound():
                        return fn()
                return fn()
            except Exception as e:          # one broken collector is a blind spot, never a crashed sweep
                resource = {'host-check': 'dev', 'update-status': 'dev', 'secrets': 'secrets'}.get(name, name)
                resource = resource if resource in RESOURCES else 'monitor'
                return {'findings': [blind(resource, name, type(e).__name__ + ': ' + str(e)[:160])], 'covers': []}
        if to_run:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(8, len(to_run)))) as pool:
                futures = {name: pool.submit(guarded, name, fn) for name, fn in to_run.items()}
                for name in to_run:
                    out = futures[name].result()
                    if name == 'orca-sidebar' and cache is not None:
                        current = (out.get('context') or {}).get('orca_sidebar_observation')
                        previous = (cache.get(name, {}).get('context') or {}).get('orca_sidebar_observation')
                        if current is not None:
                            from om_work import orca_sidebar

                            for path in orca_sidebar.confirmed(current, previous):
                                digest = hashlib.sha256(os.fsencode(path)).hexdigest()[:16]
                                findings.append(finding('orca', 'sidebar-gone:' + digest, 'INFO', path,
                                                        source='Orca sidebar', investigable=False))
                    if cache is not None:
                        entry = {'findings': list(out.get('findings', ())),
                                 'covers': list(out.get('covers', ())),
                                 'context': dict(out.get('context') or {})}
                        if name == 'update-status':
                            entry['installed_stamp'] = release_stamp
                        cache[name] = entry
                    findings += out.get('findings', [])
                    covers += out.get('covers', [])
                    extra.update(out.get('context') or {})
        return findings, covers, extra

    def _read_watch_state(self) -> dict:
        try:
            data = st.read_json(self.store.root / 'watch.json')
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError, TypeError, AttributeError, st.StoreError):
            return {}

    def _active_release_job_for(self, release_info, release_queue=None) -> tuple[dict | None, bool]:
        if release_queue is None:
            release_queue = self._read_watch_state().get('release_queue')
        sources_verified = True
        if self._gate_reader is not None:
            try:
                live_gate = self._gate_reader()
            except Exception:
                live_gate = None
                sources_verified = False
        else:
            live_gate = None
        if self._release_job_reader is not None:
            try:
                install_jobs = self._release_job_reader()
            except Exception:
                install_jobs = []
                sources_verified = False
        else:
            try:
                import om_release_jobs
                install_jobs = om_release_jobs.status(kinds=('install',))
            except Exception:
                install_jobs = []
                sources_verified = False
        return _active_release_job(release_info, release_queue, install_jobs,
                                   live_gate=live_gate, sources_verified=sources_verified,
                                   is_ancestor=self._commit_is_ancestor)

    def _record_checkout_newer(self, judged, ctx, now) -> None:
        # Even when update-status came from collector_cache, a live verified matching job clears the hold.
        if ctx.get('release_job'):
            prev_watch = self._read_watch_state()
            has_pending = 'checkout_newer' in prev_watch or any(
                k.startswith('checkout-newer:') for k in (prev_watch.get('rows') or ())
            )
            if has_pending:
                def clear_for_job(watch):
                    watch.pop('checkout_newer', None)
                    _retire_unsent_checkout_newer_rows(watch)

                try:
                    watch_change(self.store, clear_for_job, now)
                except (OSError, ValueError, st.StoreError):
                    pass
            return
        if ctx.get('release_fresh') is False:
            # Cached update-status reading with no live matching job: do not stamp seen_at=now or authorize delivery.
            return
        rel_finding = next((f for f in judged if f.get('key') == 'dev/release'), None)
        if rel_finding is None:
            # Unobserved release status (e.g. collector timeout): continuity is unproved, so reset the hold.
            prev_watch = self._read_watch_state()
            has_pending = 'checkout_newer' in prev_watch or any(
                k.startswith('checkout-newer:') for k in (prev_watch.get('rows') or ())
            )
            if not has_pending:
                return

            def clear_unproved(watch):
                watch.pop('checkout_newer', None)
                _retire_unsent_checkout_newer_rows(watch)

            try:
                watch_change(self.store, clear_unproved, now)
            except (OSError, ValueError, st.StoreError):
                pass
            return
        detail = str(rel_finding.get('detail') or '')
        is_ahead = rel_finding.get('effective') == 'WARN' and detail.startswith('CHECKOUT_NEWER')
        if is_ahead and not ctx.get('release_job') and ctx.get('release_job_verified') is False:
            # Verification of gate/install/ancestry was incomplete: defer without stamping seen_at=now.
            return
        is_unheld = is_ahead and not ctx.get('release_job') and ctx.get('release_job_verified', True)
        if not is_unheld:
            prev_watch = self._read_watch_state()
            has_pending = 'checkout_newer' in prev_watch or any(
                k.startswith('checkout-newer:') for k in (prev_watch.get('rows') or ())
            )
            if not has_pending:
                return
        rel_info = ctx.get('release') if isinstance(ctx.get('release'), dict) else {}
        installed = rel_info.get('installed')
        checkout = rel_info.get('checkout')
        checkout_sha = rel_info.get('checkout_sha')
        checkout_commit = rel_info.get('checkout_commit')

        def mutate(watch):
            if not is_unheld:
                watch.pop('checkout_newer', None)
                _retire_unsent_checkout_newer_rows(watch)
                return
            prev = watch.get('checkout_newer')
            same = (isinstance(prev, dict)
                    and prev.get('installed') == installed
                    and prev.get('checkout') == checkout
                    and prev.get('checkout_sha') == checkout_sha
                    and prev.get('checkout_commit') == checkout_commit
                    and prev.get('release_lookup') == rel_info.get('release_lookup')
                    and isinstance(prev.get('first_seen'), (int, float)))
            first_seen = prev['first_seen'] if same else now
            watch['checkout_newer'] = {
                'installed': installed,
                'checkout': checkout,
                'checkout_sha': checkout_sha,
                'checkout_commit': checkout_commit,
                **({'release_lookup': rel_info['release_lookup']} if 'release_lookup' in rel_info else {}),
                'detail': detail,
                'first_seen': first_seen,
                'seen_at': now,
            }
            if not same:
                sha = checkout_commit or checkout_sha or ''
                current_key = 'checkout-newer:' + st.digest(
                    ['checkout-newer', str(installed or 'unknown'), str(checkout or 'unknown'), str(sha)]
                )[7:39]
                for key in [k for k in watch.get('rows', {}) if k.startswith('checkout-newer:') and k != current_key]:
                    existing_row = watch['rows'].get(key)
                    if not (isinstance(existing_row, dict) and isinstance(existing_row.get('send'), dict)
                            and existing_row['send'].get('retry_request')):
                        watch['rows'].pop(key, None)

        try:
            watch_change(self.store, mutate, now)
        except (OSError, ValueError, st.StoreError):
            pass

    def _deliver_checkout_newer_mail(self, now) -> dict:
        """Queue and deliver lead mail for prolonged CHECKOUT_NEWER only after a fresh verified ahead reading."""
        done = {'mailed': 0, 'dropped': 0, 'problem': None}
        active, control = self._watch_control_active()
        if not active:
            return done
        epoch = control['epoch']
        watch = watch_change(self.store, lambda w: copy.deepcopy(w), now)
        rec = watch.get('checkout_newer')
        if not isinstance(rec, dict) or rec.get('seen_at') != now:
            return done
        active_job, verified = self._active_release_job_for(rec, watch.get('release_queue'))
        if active_job is not None:
            watch_change(self.store, lambda w: (
                w.pop('checkout_newer', None),
                _retire_unsent_checkout_newer_rows(w),
            ), now)
            return done
        if not verified:
            return done
        first_seen = rec.get('first_seen')
        if not isinstance(first_seen, (int, float)) or now - first_seen < CHECKOUT_NEWER_HOLD_S:
            return done
        quiet, _ = watch_quiet(self.store)
        lead_run = self._dev_os_lead_run()
        if not lead_run or lead_run in quiet:
            return done

        def save(section, key, value=None, mark=None, stale_marks=()):
            mark_names = (mark,) if isinstance(mark, str) else tuple(mark or ())

            def mutate(w):
                if value is None:
                    w[section].pop(key, None)
                else:
                    w[section][key] = copy.deepcopy(value)
                for name in mark_names:
                    w['seen'][name] = now
            watch_change(self.store, mutate, now)
            mutate(watch)

        def letter(run, subject, body, ref=None):
            ref = ref or secrets.token_hex(6)
            return {'state': 'sending', 'to': 'run:' + run, 'epoch': epoch, 'ref': ref,
                    'subject': 'OS Watch: ' + subject + ' · ' + ref[:6], 'body': body}

        from om_admin_fam_pod import Native
        native = Native('os', store=self.store)

        installed = str(rec.get('installed') or 'unknown')
        checkout = str(rec.get('checkout') or 'unknown')
        sha = rec.get('checkout_commit') or rec.get('checkout_sha') or ''
        digest = st.digest(['checkout-newer', installed, checkout, str(sha)])[7:39]
        current_key = 'checkout-newer:' + digest
        current_dropped = 'checkout-newer-dropped:' + digest

        # Settle or retire any superseded checkout-newer rows from an earlier checkout identity.
        for old_key in [k for k in sorted(watch['rows']) if k.startswith('checkout-newer:') and k != current_key]:
            old_row = watch['rows'][old_key]
            send = old_row.get('send') if isinstance(old_row, dict) else None
            if isinstance(send, dict) and send.get('retry_request'):
                receipt = self.answer_alert_receipt(native, old_row, send)
                if receipt is True:
                    save('rows', old_key, mark=old_key)
                elif receipt is False:
                    save('rows', old_key)
            else:
                save('rows', old_key)

        short_sha = f' ({str(sha)[:12]})' if sha else ''
        source = 'GitHub release' if 'release_lookup' in rec else 'checkout'
        subject = f'{source[0].upper() + source[1:]} ahead of installed release ({installed} -> {checkout})'
        body = (f'Installed release {installed} is behind {source} {checkout}{short_sha} '
                f'with no active install job. '
                f'The os lead owns installing it with the next release.')
        prior_row = watch['rows'].get(current_key)
        # Preserve an active replacement ref for the same logical notice and lead Run across sweeps.
        if (isinstance(prior_row, dict) and not prior_row.get('retained_for_receipt')
                and prior_row.get('to') == 'run:' + lead_run
                and isinstance(prior_row.get('ref'), str) and prior_row['ref']):
            ref = prior_row['ref']
        else:
            ref = hashlib.sha256((current_key + ':' + lead_run).encode()).hexdigest()[:12]
        desired = letter(lead_run, subject, body, ref=ref)
        desired['mark'] = current_key

        # Phase 1: finish all read-only receipt lookups BEFORE the final live gate read; stage any
        # replacement in memory without mutating watch['rows'] until the final gate read authorizes sending.
        if current_key in watch['seen'] or current_dropped in watch['seen']:
            return done
        staged_row = None
        if isinstance(prior_row, dict):
            prior_send = prior_row.get('send')
            prior_attempted = (isinstance(prior_send, dict)
                               and isinstance(prior_send.get('retry_request'), str)
                               and bool(prior_send['retry_request']))
            prior_reads = prior_row.get('reads', 0) if isinstance(prior_row.get('reads'), int) else 0
            same_content = (not prior_row.get('retained_for_receipt')
                            and prior_row.get('to') == desired['to']
                            and prior_row.get('subject') == desired['subject']
                            and prior_row.get('body') == desired['body'])
            if same_content:
                staged_row = copy.deepcopy(prior_row)
            else:
                if prior_attempted:
                    receipt = self.answer_alert_receipt(native, prior_row, prior_send)
                    if receipt is True:
                        save('rows', current_key, mark=current_key)
                        done['mailed'] += 1
                        return done
                    if receipt is None:
                        # Still check the final live gate read so a matching gate started during lookup clears the hold.
                        defer_job, _ = self._active_release_job_for(rec, watch.get('release_queue'))
                        if defer_job is not None:
                            watch_change(self.store, lambda w: (
                                w.pop('checkout_newer', None),
                                _retire_unsent_checkout_newer_rows(w),
                            ), now)
                        return done
                # Explicitly absent (or unattempted retained/retargeted row): exhaust if budget spent, else stage fresh ref.
                if prior_reads >= WATCH_TRIES:
                    save('rows', current_key, mark=current_dropped)
                    done['dropped'] += 1
                    return done
                if prior_row.get('retained_for_receipt'):
                    fresh_ref = hashlib.sha256((current_key + ':' + lead_run + ':' + str(prior_reads)).encode()).hexdigest()[:12]
                    staged_row = letter(lead_run, subject, body, ref=fresh_ref)
                else:
                    staged_row = copy.deepcopy(desired)
                staged_row['mark'] = current_key
                if prior_reads:
                    staged_row['reads'] = prior_reads
        else:
            staged_row = copy.deepcopy(desired)

        # Phase 2: final live gate read AFTER all receipt lookups; clear on proven matching job,
        # defer on unknown without persisting staged_row or consuming a retry.
        pre_job, pre_verified = self._active_release_job_for(rec, watch.get('release_queue'))
        if pre_job is not None:
            watch_change(self.store, lambda w: (
                w.pop('checkout_newer', None),
                _retire_unsent_checkout_newer_rows(w),
            ), now)
            return done
        if not pre_verified:
            return done

        # Phase 3: final gate read authorized sending — persist staged row, increment reads, and send.
        row = copy.deepcopy(staged_row)
        if not isinstance(row, dict) or row.get('state') != 'sending' or row.get('to') != 'run:' + lead_run:
            return done

        def gone(mail):
            cur_control = self.store.state()
            cur = watch.get('checkout_newer')
            return (cur_control.get('mode') != 'normal' or mail.get('epoch') != cur_control.get('epoch')
                    or str(mail.get('to'))[4:] in watch_quiet(self.store)[0]
                    or not isinstance(cur, dict) or cur.get('seen_at') != now)

        row['reads'] = row.get('reads', 0) + 1
        final = row['reads'] > WATCH_TRIES or gone(row)
        save('rows', current_key, row)
        try:
            sent = self.watch_mail(native, current_key, row, save, final, gone)
        except Exception as error:
            sent, done['problem'] = None, 'mail ' + type(error).__name__
            if final:
                durable = watch['rows'].get(current_key)
                attempted = (isinstance(durable, dict) and isinstance(durable.get('send'), dict)
                             and bool(durable['send'].get('retry_request')))
                save('rows', current_key, mark=current_dropped if attempted else None)
                sent = False
        if sent is not None:
            done['mailed' if sent else 'dropped'] += 1
        return done

    def tell_director(self, state, events, judged, now) -> None:
        """One mail to the Director's Run per AGENT_KEYS problem, tried before the Telegram notice so that the notice
        says only what happened."""
        told = {}
        try:
            active, control = self._watch_control_active()
            active = active and state['watch'].get('status') == 'ran' and self._watch_upkeep == self.watch
            good = {f['key'] for f in judged if f['effective'] in GOOD}
            told = self._director_mails(state, good, active, control.get('epoch'), now)
        except Exception as error:
            state['watch']['problem'] = state['watch'].get('problem') or 'director mail ' + type(error).__name__
        for ev in events:
            if ev['key'] in AGENT_KEYS and ev['event'] not in ('recovered', 'settled'):
                ev['told'] = told.get(ev['key'], False)
                ev['detail'] += ('. The Director has been told' if ev['told']
                                 else '. OS could not confirm that the Director was told')

    def _director_mails(self, state, good, active, epoch, now) -> dict:
        """{key: whether its mail was accepted}. The mail is named after the problem, not after the incident, which a
        sweep that is stopped before it saves its state loses: the next one finds the row or the mark in Watch's
        journal and sends no second mail. The marks go when the problem is over, by a good
        reading: a record that is only missing proves nothing."""
        watch, told = watch_change(self.store, copy.deepcopy, now), {}

        def save(section, key, value=None, mark=None, stale_marks=()):
            def mutate(w):
                w[section].pop(key, None)
                if value is not None:
                    w[section][key] = copy.deepcopy(value)
                if mark:
                    w['seen'][mark] = now
            watch_change(self.store, mutate, now)
            mutate(watch)

        for key in sorted(AGENT_KEYS):
            rec, target = state['keys'].get(key) or {}, self.answer_alert_target()
            mark = TOLD_PREFIX + key
            marks = [m for m in _sweep_mail_marks(mark, mark) if m in watch['seen']]
            if key in good and rec.get('phase') not in ('open', 'flapping', 'pending'):
                for old in marks:
                    save('seen', old)
                marks = []
            told[key] = mark in marks
            due = (rec.get('phase') in ('open', 'flapping') and not rec.get('good')      # a good reading: no new mail
                   and not rec.get('coalesced_into') and not rec.get('held'))
            row = copy.deepcopy(watch['rows'].get(mark))
            if not active or marks or (row is None and not (due and target)):
                continue
            if row is None:
                ref = secrets.token_hex(6)
                row = {'state': 'sending', 'to': target, 'epoch': epoch, 'ref': ref, 'mark': mark,
                       'subject': 'OS Watch: ' + label(rec['condition']) + ' needs an agent · ' + ref[:6],
                       'body': label(rec['condition']) + ': ' + str(rec.get('detail')) + '. An agent has to handle this. '
                               'This mail comes once for this problem. See docs/run/ADMIN.md, Observation routing.'}

            def gone(mail, due=due):
                control = self.store.state()
                return (not due or control.get('mode') != 'normal' or mail.get('epoch') != control.get('epoch')
                        or mail['to'] != self.answer_alert_target())

            row['reads'] = row.get('reads', 0) + 1
            save('rows', mark, row)
            from om_admin_fam_pod import Native
            told[key] = self.watch_mail(Native('os', store=self.store), mark, row, save,
                                        row['reads'] > WATCH_TRIES or gone(row), gone) is True
        return told

    def context(self, admin_state, extra, state, *, now=None) -> dict:
        scopes = lock_scopes()
        running = state['investigations'].get('running') or {}
        release_info = extra.get('release') if isinstance(extra.get('release'), dict) else None
        release_fresh = not bool(extra.get('release_cached'))
        if release_info and release_info.get('source_state') == 'CHECKOUT_NEWER':
            release_job, release_job_verified = self._active_release_job_for(release_info)
        else:
            release_job, release_job_verified = None, True
        rp = admin_state.get('restart_progress') if isinstance(admin_state, dict) else None
        restart_op = None
        if isinstance(rp, dict) and isinstance(rp.get('op'), str) and rp['op']:
            try:
                restart_op = self.store.read(rp['op'])
            except Exception:
                restart_op = None
        return {'ready': bool(admin_state.get('setup')), 'mode': admin_state.get('mode'),
                'lifecycle': extra.get('lifecycle'), 'relay': extra.get('relay'), 'lock_scopes': scopes,
                'held': self.held(list(scopes)),
                'ops': self.store.list(states={'starting', 'running', 'cancel-requested'}),
                'investigation': running.get('unit'),
                'now': self.clock() if now is None else now,
                'restart_progress': rp if isinstance(rp, dict) else None,
                'restart_op': restart_op,
                'orca_start': admin_state.get('orca_start') if isinstance(admin_state, dict) else None,
                'release': release_info, 'release_fresh': release_fresh,
                'release_job': release_job, 'release_job_verified': release_job_verified}

    # ---- routine repair ----

    def repairs(self, state, events, admin_state, now) -> list:
        """Request the accepted repair rule for each open incident that has one, with backoff, and
        escalate after REPAIR_ATTEMPTS. A notification retry never comes through here."""
        doing = []
        for key, rec in sorted(state['keys'].items()):
            if rec.get('phase') != 'open' or key not in REPAIRS or rec.get('held') or rec.get('coalesced_into'):
                continue
            if rec.get('good'):
                continue                         # recovering: the last repair may have worked
            cap, args = REPAIRS[key]
            r = rec.setdefault('repair', {'capability': cap, 'attempts': 0})
            if r.get('escalated'):
                continue
            if r.get('op'):
                try:
                    op_state = self.store.read(r['op']).get('state')
                except (OSError, ValueError, st.StoreError):
                    op_state = 'unknown'
                if op_state not in st.TERMINAL and op_state != 'unknown':
                    continue                     # in flight: its settle decides
                r.update(last_state=op_state, op=None)
            if r['attempts'] >= REPAIR_ATTEMPTS:
                r['escalated'] = iso(now)
                events.append({'event': 'escalated', 'key': key, 'resource': rec['resource'], 'condition': rec['condition'],
                               'level': 'FAIL', 'detail': rec.get('detail', ''), 'incident': rec.get('incident'),
                               'at': iso(now), 'opened_at': rec.get('opened_at')})
                continue
            if now < r.get('next_at', 0):
                continue
            if not admin_state.get('setup') or admin_state.get('mode') != 'normal':
                r['waiting'] = 'the administrator is ' + ('not set up' if not admin_state.get('setup')
                                                          else admin_state.get('mode'))
                continue
            try:
                admin = self.admin()
                # One name per attempt: the next attempt is a new action, never the last one's record. A
                # refusal is no attempt, so it keeps the name; so does a sweep that crashed after asking.
                reply = admin.request({'v': 3, 'capability': cap, 'args': args,
                                       'client_ref': 'ce-monitor:' + str(rec.get('incident')) + ':'
                                       + str(r['attempts'] + 1)}, self.who())
            except Exception as e:
                code = getattr(e, 'code', None)
                if code:                         # admission refused: nothing ran, so it is not an attempt
                    r.update(refused=code, next_at=now + REPAIR_BACKOFF_S[0], waiting='refused: ' + str(code))
                    continue
                r['attempts'] += 1
                r.update(error=type(e).__name__, last_at=iso(now),
                         next_at=now + REPAIR_BACKOFF_S[min(r['attempts'] - 1, len(REPAIR_BACKOFF_S) - 1)])
                continue
            op = (reply.get('op') or {}).get('id')
            r['attempts'] += 1
            r.update(op=op, last_at=iso(now), waiting=None, refused=None,
                     next_at=now + REPAIR_BACKOFF_S[min(r['attempts'] - 1, len(REPAIR_BACKOFF_S) - 1)])
            state['counters']['repairs_requested'] += 1
            doing.append('Routine repair requested for ' + label(rec['condition']) + ' (' + cap + ', ' + str(op) + ').')
        return doing

    @staticmethod
    def settle_backup(state):
        """Return an outstanding notice, or remember when it may have arrived before compaction."""
        mem = state.get('hermes_backup')
        if isinstance(mem, dict) and mem.get('notice'):
            entry = next((e for e in state['outbox'] if e['dedupe_key'] == mem['notice']), None)
            if entry and entry['state'] == 'pending':
                return entry
            if entry and entry['state'] in ('sent', 'uncertain'):
                mem['said'] = dt.datetime.fromisoformat(entry['last_at']).timestamp()
            mem['notice'] = None

    def backup_notice(self, state, facts, now, sweep_id):
        """One message when the last good copy of Hermes is too old, and the next only after a newer copy grew old
        too or a week after the delivery. What was said is tied to the copy it was about, so neither a pause of the
        monitor nor settings that are missing for a while change it."""
        notice = self.settle_backup(state)
        if not isinstance(facts, dict):
            if notice:
                notice['state'] = 'superseded'
            return
        mem = state.setdefault('hermes_backup', {})
        switched = mem.get('to') != facts['to']
        if switched or (facts['copy'] is not None and facts['copy'] != mem['copy']):
            if notice:
                notice['state'] = 'superseded'
            if switched:
                mem.update(to=facts['to'], since=now)
            mem.update(copy=facts['copy'], said=None, notice=None)
        elif notice:
            return
        old = now - (mem['since'] if mem['copy'] is None else mem['copy']) > BACKUP_MAX_AGE_S
        if not old or (mem.get('said') is not None and now - mem['said'] < BACKUP_REPEAT_S):
            return
        event = {'event': 'detected', 'key': 'hermes/backup', 'resource': 'hermes', 'condition': 'backup', 'level': 'WARN',
                 'detail': backup_words(mem['copy']), 'incident': None, 'at': iso(now), 'opened_at': None}
        report = compose([event], [], state, now, sweep_id=sweep_id)
        mem['notice'] = 'hermes-backup:' + secrets.token_hex(6)
        self.enqueue(state, report, dedupe_key=mem['notice'], events=[event],
                     text_html=render_network_alert_html([event], [], state, now, sweep_id=sweep_id, report=report))

    # ---- the outbox ----

    def enqueue(self, state, report, *, silent=False, dedupe_key=None, text_html=None, events=()):
        """Render once; the stored text is what every attempt sends."""
        ident = secrets.token_hex(6)
        rendered = text_html if text_html is not None else rp.render_html(report)
        if text_html is not None:
            _warn_network_alert(rendered)
        entry = {'id': 'n-' + ident, 'dedupe_key': dedupe_key or 'ce-monitor:' + ident, 'kind': report['kind'],
                 'text_html': rendered, 'created': self.clock(), 'created_at': iso(self.clock()),
                 'state': 'pending', 'attempts': 0, 'resend': False, 'silent': bool(silent)}
        if events:
            entry['incidents'] = sorted({e['incident'] for e in events}) if all(e.get('incident') for e in events) else []
            entry['recoveries'] = sorted({e['incident'] for e in events
                                          if e.get('incident') and e['event'] in ('recovered', 'settled')})
        state['outbox'].append(entry)

    @staticmethod
    def notice_incidents(entry):
        """Read explicit IDs, or the single incident ID in a pre-upgrade alert footer."""
        if 'incidents' in entry:
            return set(entry['incidents']), set(entry['recoveries'])
        match = LEGACY_NOTICE_INCIDENT.search(entry['text_html'])
        incidents = {match[1]} if match else set()
        return incidents, incidents if entry['kind'] == 'recovery' else set()

    def send(self, text, key, silent=False):
        try:
            reply = self.control({'v': 1, 'op': 'notice.send', 'text_html': text, 'dedupe_key': key, 'silent': silent})
        except (FileNotFoundError, ConnectionRefusedError) as e:
            return 'failed', {'error': type(e).__name__}              # never connected: nothing was sent
        except (OSError, ValueError) as e:
            return 'uncertain', {'error': type(e).__name__}           # it may have gone out before the break
        if isinstance(reply, dict) and reply.get('ok') is True and type(reply.get('message_id')) is int:
            return 'sent', reply
        if (isinstance(reply, dict) and reply.get('ok') is False
                and reply.get('error') != 'Telegram is unreachable'
                and ('sent' not in reply or reply['sent'] is False)):
            return 'failed', reply                                    # Telegram or the relay said no
        return 'uncertain', reply if isinstance(reply, dict) else {'error': 'malformed reply'}

    def flush(self, state):
        """Skip stale, resolved notices and deliver the rest in order using their saved text."""
        now = self.clock()
        entries = [(e, *self.notice_incidents(e)) for e in state['outbox']]
        recovered = {incident for _, _, recoveries in entries for incident in recoveries}
        open_incidents = {rec.get('incident') for rec in state.get('keys', {}).values()
                          if rec.get('phase') in ('open', 'flapping')}
        recovered.difference_update(open_incidents)
        # Pass 1: apply expiry and recovery supersession to clean pending entries before deciding which
        # incidents are still covered by a deliverable clean notice.
        for e, incidents, _ in entries:
            if e['state'] != 'pending' or _is_legacy_release_waiting_notice(e):
                continue
            # Keep the proof with the pending notice when compaction drops the recovery row.
            confirmed = (incidents & recovered) | set(e.get('confirmed_recoveries', ()))
            if confirmed:
                e['confirmed_recoveries'] = sorted(confirmed)
            age = now - e['created']
            if (age >= OUTBOX_RECOVERED_AGE_S and incidents
                    and incidents <= confirmed and incidents.isdisjoint(open_incidents)):
                e['state'] = 'superseded'
            elif age > OUTBOX_MAX_AGE_S:
                e['state'] = 'undelivered'
        # Pass 2: retire legacy waiting-release pending notices and carry any open unrelated incidents
        # that have no surviving clean pending notice into a replacement notice, persisted before send.
        other_pending_incidents = {
            inc for entry, incs, _ in entries
            if entry.get('state') == 'pending' and not _is_legacy_release_waiting_notice(entry)
            for inc in incs
        }
        migrated_notices = []
        legacy_retired = False
        for e, incidents, _ in entries:
            if e['state'] != 'pending' or not _is_legacy_release_waiting_notice(e):
                continue
            e['state'] = 'superseded'
            legacy_retired = True
            carry_events = []
            for key, rec in sorted((state.get('keys') or {}).items()):
                if not isinstance(rec, dict) or _is_lead_only_record(key, rec):
                    continue
                inc = rec.get('incident')
                if (inc and inc in incidents and inc not in other_pending_incidents
                        and rec.get('phase') in ('open', 'flapping')):
                    carry_events.append({
                        'event': 'flapping' if rec.get('phase') == 'flapping' else 'detected',
                        'key': key,
                        'resource': rec.get('resource') or key.split('/', 1)[0],
                        'condition': rec.get('condition') or (key.split('/', 1)[1] if '/' in key else key),
                        'level': rec.get('level', 'WARN'),
                        'detail': rec.get('detail', ''),
                        'incident': inc,
                        'at': rec.get('opened_at') or iso(now),
                        'opened_at': rec.get('opened_at'),
                    })
            if carry_events:
                replacement = compose(carry_events, [], state, now)
                if replacement:
                    html_text = render_network_alert_html(carry_events, [], state, now, report=replacement)
                    migrated_notices.append((replacement, html_text, e['dedupe_key'] + ':migrated', carry_events))
                    other_pending_incidents.update(ev['incident'] for ev in carry_events)
        for replacement, html_text, dedupe_key, carry_events in migrated_notices:
            self.enqueue(state, replacement, silent=False, dedupe_key=dedupe_key,
                         text_html=html_text, events=carry_events)
        if legacy_retired:
            self.save(state)
        for e in state['outbox']:
            if e['state'] != 'pending':
                continue
            # The relay uses the original payload fingerprint to resume a delivery under this key.
            outcome, reply = self.send(e['text_html'], e['dedupe_key'], e.get('silent', False))
            e['attempts'] += 1
            e['last_at'] = iso(now)
            if outcome == 'sent':
                e.update(state='sent', message_id=reply['message_id'], deduped=bool(reply.get('deduped')))
                state['counters']['notices_sent'] += 1
                continue
            e['last_error'] = str(reply.get('error') or reply.get('description') or '')[:120]
            if outcome == 'uncertain':
                if e['resend'] or reply.get('sent', False) is None:
                    # The retry also lost its reply, or the relay fenced this key.
                    e['state'] = 'uncertain'
                    continue
                e['resend'] = True
                break                            # settle the ambiguous delivery before trying later notices
        self.settle_backup(state)
        # Every pending notice stays; of the rest, keep the last few for diagnosis.
        state['outbox'] = ([e for e in state['outbox'] if e['state'] != 'pending'][-OUTBOX_KEEP:]
                           + [e for e in state['outbox'] if e['state'] == 'pending'])

    def anchor(self, state, judged, now):
        """The pinned status message: edited only when the readiness lines change."""
        plain = health_view(judged, now)
        digest = hashlib.sha256(st.canonical([[i['name'], i['level'], i['text']] for i in plain['items']])).hexdigest()
        if digest == state.get('anchor', {}).get('digest'):
            return
        view = health_view(judged, now, since=iso(now))
        try:
            reply = self.control({'v': 1, 'op': 'anchor.update', 'text_html': rp.render_html(view)})
        except (OSError, ValueError):
            return
        if isinstance(reply, dict) and reply.get('ok') is True:
            state['anchor'] = {'digest': digest, 'since': iso(now), 'message_id': reply.get('message_id')}

    def _findings_publish_path(self) -> pathlib.Path:
        return (FINDINGS_PUBLISH_PATH
                if self.root == (c.VAR / 'monitor') else self.root / 'monitor-findings.json')

    def _record_delivery_turn(self, result):
        if not isinstance(result, dict) or result.get('ok') is not True or result.get('state') not in ('started', 'restarted'):
            return
        # The owner-unit verdict has already been received and its admission deadline has ended.
        with contextlib.suppress(OSError, ValueError, TypeError):
            from om_delivery_admission import TURN_HISTORY, TURN_PATH, read_turn_history

            observed = time.monotonic_ns()
            boot = c.boot_id()
            path = TURN_PATH if self.root == (c.VAR / 'monitor') else self.root / TURN_PATH.name
            previous = read_turn_history(path, owner_uid=os.geteuid())
            turns = previous['turns'] if previous and previous['boot_id'] == boot else []
            payload = {'boot_id': boot, 'turns': sorted([*turns, observed])[-TURN_HISTORY:]}
            _publish_owner_snapshot(path, st.canonical(payload))

    def _storage_publish_path(self) -> pathlib.Path:
        return (STORAGE_PUBLISH_PATH
                if self.root == (c.VAR / 'monitor') else self.root / 'monitor-storage.json')

    def _resolve_space_scan(
        self,
        state: dict,
        disk_out: dict | None,
        now: float,
        *,
        boot_id: str | None = None,
    ) -> dict:
        """Run the daily off-peak isolated owner-credential space scan when due, or return fenced cached scan."""
        aliases = dict((disk_out.get('aliases') or {}) if isinstance(disk_out, dict) else {})
        devices = dict((disk_out.get('devices') or {}) if isinstance(disk_out, dict) else {})
        identities = dict((disk_out.get('identities') or {}) if isinstance(disk_out, dict) else {})
        eff_boot = boot_id if boot_id is not None else (disk_out.get('boot_id') if isinstance(disk_out, dict) else None)
        part_of_root = aliases.get('/home') == '/'
        home_mount = '/' if part_of_root else '/home'

        # Build trusted identity map for every distinct primary mount we observe.
        distinct_mounts = [m for m in DISK_PATHS if m not in aliases]
        current_ident_keys: dict[str, str] = {}
        identity_known = bool(isinstance(eff_boot, str) and eff_boot.strip())
        for m in distinct_mounts:
            dev_id = devices.get(_disk_key(m))
            ikey = _valid_mount_identity(identities.get(m), dev_id=dev_id, boot_id=eff_boot)
            if ikey is None:
                identity_known = False
                break
            current_ident_keys[m] = ikey

        # Build mount_specs covering distinct /, /home, /boot (deduplicating shared filesystems).
        mount_specs: list[dict] = []
        for m in distinct_mounts:
            if m == '/home':
                owner_rel = c.OWNER
            elif m == '/' and part_of_root:
                owner_rel = f'home/{c.OWNER}'
            else:
                owner_rel = None
            mount_specs.append({'mount': m, 'path': m, 'owner_home_rel': owner_rel})

        if (self._space_scan_runner is not None or self.collectors is None) and should_run_space_scan(state, now):
            if not identity_known and self._space_scan_runner is None:
                return {
                    'available': False, 'status': 'unavailable', 'reason': 'unknown_identity',
                    'mount': home_mount, 'part_of_root': part_of_root,
                }
            try:
                if self._space_scan_runner is not None:
                    result = self._space_scan_runner(
                        mount=home_mount, part_of_root=part_of_root, now=now,
                        mount_specs=mount_specs, aliases=aliases,
                    )
                else:
                    result = run_space_scan_subprocess(mount_specs, aliases=aliases, now=now)
                if isinstance(result, dict):
                    result = _sanitize_storage_obj(result)
                    if identity_known:
                        result['boot_id'] = eff_boot.strip()
                        result['identities'] = dict(current_ident_keys)
                    state['space_scan'] = result
                    return result
            except Exception as error:
                failed = {
                    'available': False, 'status': 'unavailable', 'reason': type(error).__name__,
                    'mount': home_mount, 'part_of_root': part_of_root,
                    'day': dt.datetime.fromtimestamp(float(now), tz=CHINA_TZ).strftime('%Y-%m-%d'),
                    'scanned_at': round(float(now), 3), 'scanned_iso': iso(now),
                }
                state['space_scan'] = failed
                return failed

        cached = state.get('space_scan')
        if isinstance(cached, dict) and cached.get('available') is True:
            if not identity_known:
                return {
                    'available': False, 'status': 'unavailable', 'reason': 'unknown_identity',
                    'mount': home_mount, 'part_of_root': part_of_root,
                }
            cached_boot = cached.get('boot_id')
            cached_idents = cached.get('identities')
            if (not isinstance(cached_boot, str) or cached_boot != eff_boot.strip()
                    or not isinstance(cached_idents, dict) or cached_idents != current_ident_keys):
                return {
                    'available': False, 'status': 'unavailable', 'reason': 'filesystem_changed',
                    'mount': home_mount, 'part_of_root': part_of_root,
                }
            return cached
        if isinstance(cached, dict) and cached.get('status') == 'unavailable':
            return cached
        return {
            'available': False,
            'status': 'pending',
            'reason': 'awaiting_nightly_window',
            'mount': home_mount,
            'part_of_root': part_of_root,
            'next_window': '03:00-06:00 China time',
        }

    def _publish_findings(self, judged, *, sweep_id=None, state=None, release_job=None) -> None:
        try:
            publish_monitor_findings(
                self._findings_publish_path(), judged,
                sweep_id=sweep_id, completed_at=self.clock(), state=state,
                release_job=release_job,
            )
        except OSError as error:
            print(f'om-monitor: findings publication failed ({type(error).__name__}, errno {error.errno})',
                  file=sys.stderr)

    def _publish_storage(self, disk_forecast, space_scan, *, memory_services=None, memory_tools=None,
                         preview_health=None, sweep_id=None) -> None:
        try:
            publish_monitor_storage(
                self._storage_publish_path(), disk_forecast, space_scan,
                memory_services=memory_services, memory_tools=memory_tools,
                preview_health=preview_health,
                sweep_id=sweep_id, completed_at=self.clock(),
            )
        except OSError as error:
            print(f'om-monitor: storage publication failed ({type(error).__name__}, errno {error.errno})',
                  file=sys.stderr)


# ---------- published sweep findings (#791 R4) ----------

FINDINGS_SCHEMA = 'ce-monitor-findings/v1'
FINDINGS_PUBLISH_PATH = pathlib.Path('/run/om-admin/om/monitor-findings.json')
FINDINGS_MAX_BYTES = 16 * 1024
STORAGE_SCHEMA = 'ce-monitor-storage/v1'
STORAGE_PUBLISH_PATH = pathlib.Path('/run/om-admin/om/monitor-storage.json')
STORAGE_MAX_BYTES = 64 * 1024


def _finding_owner_hint(key: str, level: str, detail: str, *, release_job=None) -> tuple[str, str | None] | None:
    """Return OWNER_HINTS only when the effective verdict warrants the hint."""
    hint = OWNER_HINTS.get(key)
    if hint is None:
        return None
    if key == 'dev/release':
        # Release waiting applies only to CHECKOUT_NEWER (om_release.py:326-333).
        head = detail.split(None, 1)[0] if detail else ''
        if head != 'CHECKOUT_NEWER':
            return None
        if level == 'WARN' or (level == 'MAINTENANCE' and isinstance(release_job, dict)):
            return (_release_waiting_hint_text(release_job), None)
        return None
    if level not in ('WARN', 'FAIL'):
        return None
    return hint


def _dedupe_judged_findings(judged) -> list[dict]:
    """Keep the strongest verdict per key after the sweep resolves disk aliases and dominance."""
    by_key: dict[str, dict] = {}
    for raw in judged or ():
        if not isinstance(raw, dict) or raw.get('coalesced_into'):
            continue
        key = raw.get('key')
        if not isinstance(key, str) or not key:
            continue
        eff = str(raw.get('effective') or raw.get('level') or 'UNKNOWN').upper()
        prev = by_key.get(key)
        if prev is None or rp.RANK.get(eff, 0) > rp.RANK.get(prev['effective'], 0):
            by_key[key] = {
                'key': key,
                'condition': str(raw.get('condition') or (key.split('/', 1)[1] if '/' in key else key)),
                'effective': eff,
                'detail': str(raw.get('detail') or ''),
            }

    return sorted(by_key.values(), key=lambda f: (-rp.RANK.get(f['effective'], 0), f['key']))


def build_monitor_findings(
    judged,
    *,
    sweep_id=None,
    completed_at=None,
    interval_s: int = PROFILE['interval_s'],
    max_bytes: int = FINDINGS_MAX_BYTES,
    state: dict | None = None,
    release_job: dict | None = None,
) -> tuple[dict, bytes]:
    """Build the scrubbed, size-capped R4 findings envelope for one completed sweep."""
    from om_redact import scrub_json

    at = float(time.time() if completed_at is None else completed_at)
    at_iso = iso(at)
    state_keys = state.get('keys') if isinstance(state, dict) and isinstance(state.get('keys'), dict) else {}
    items = []
    seen_keys: set[str] = set()
    for entry in _dedupe_judged_findings(judged):
        key = entry['key']
        seen_keys.add(key)
        level = entry['effective']
        detail = rp.clean(entry['detail'], 240)
        what = label(entry['condition'])
        words = rp.clean(f'{what} · {detail}' if detail else what, 280)
        row = {
            'key': key,
            'level': level,
            'detail': detail,
            'words': words,
            'judged_at': at_iso,
        }
        if key == PRESSURE_MEMORY_KEY:
            rec = state_keys.get(PRESSURE_MEMORY_KEY)
            if isinstance(rec, dict):
                phase = str(rec.get('phase') or 'ok')
                if phase not in ('ok', 'pending', 'open'):
                    phase = 'ok'
                sustained = phase == 'open'
                good_sweeps = rec.get('good')
                good_count = int(good_sweeps) if isinstance(good_sweeps, int) and good_sweeps >= 0 else 0
                raw_bad = rec.get('bad')
                bad_count = int(raw_bad) if isinstance(raw_bad, int) and raw_bad >= 0 else 0
                cause_sweeps = rec.get('cause_sweeps')
                retained_sweeps = (
                    int(cause_sweeps) if isinstance(cause_sweeps, int) and cause_sweeps >= 2
                    else max(2, bad_count)
                )
                retained_cause = rp.clean(str(rec.get('cause_detail') or rec.get('detail') or detail), 200)
                row['phase'] = phase
                row['sustained'] = sustained
                row['recover_sweeps'] = RECOVER_SWEEPS
                row['good_sweeps'] = good_count
                if sustained:
                    row['level'] = str(rec.get('level') or 'WARN').upper()
                    row['bad_sweeps'] = retained_sweeps
                    row['cause_detail'] = retained_cause
                    if level == 'PASS':
                        row['sample_state'] = 'recovering'
                        row['current_detail'] = detail
                        combined = rp.clean(
                            f'{retained_cause} (recovering {good_count}/{RECOVER_SWEEPS}; current: {detail})',
                            240,
                        )
                        row['detail'] = combined
                        row['words'] = rp.clean(f'{what} · {combined}', 280)
                    elif level == 'UNKNOWN':
                        row['sample_state'] = 'unobserved'
                        row['current_detail'] = 'not observed'
                        combined = rp.clean(f'{retained_cause} (current reading not observed)', 240)
                        row['detail'] = combined
                        row['words'] = rp.clean(f'{what} · {combined}', 280)
                    else:
                        row['sample_state'] = 'active'
                        row['current_detail'] = detail
                else:
                    row['bad_sweeps'] = bad_count
                    row['sample_state'] = 'pending' if phase == 'pending' else 'ok'
                    row['current_detail'] = detail
                if phase in ('pending', 'open') and isinstance(rec.get('since'), str) and rec['since']:
                    row['since'] = rec['since']
                if sustained and isinstance(rec.get('opened_at'), str) and rec['opened_at']:
                    row['opened_at'] = rec['opened_at']
        hint = _finding_owner_hint(key, row['level'], row['detail'], release_job=release_job)
        if hint is not None:
            row['hint'] = rp.clean(hint[0], 240)
            if hint[1]:
                row['command'] = rp.clean(hint[1], 160)
        items.append(row)

    # If dev/pressure:memory is open in state but unobserved on this sweep (e.g. PSI blind spot),
    # publish the retained open incident explicitly as unobserved rather than dropping it.
    if PRESSURE_MEMORY_KEY not in seen_keys:
        rec = state_keys.get(PRESSURE_MEMORY_KEY)
        if isinstance(rec, dict) and rec.get('phase') == 'open':
            what = label('pressure:memory')
            retained_cause = rp.clean(str(rec.get('cause_detail') or rec.get('detail') or 'sustained memory pressure'), 200)
            cause_sweeps = rec.get('cause_sweeps')
            retained_sweeps = int(cause_sweeps) if isinstance(cause_sweeps, int) and cause_sweeps >= 2 else 2
            combined = rp.clean(f'{retained_cause} (current reading not observed)', 240)
            row = {
                'key': PRESSURE_MEMORY_KEY,
                'level': str(rec.get('level') or 'WARN').upper(),
                'detail': combined,
                'words': rp.clean(f'{what} · {combined}', 280),
                'judged_at': at_iso,
                'phase': 'open',
                'sustained': True,
                'sample_state': 'unobserved',
                'bad_sweeps': retained_sweeps,
                'good_sweeps': 0,
                'recover_sweeps': RECOVER_SWEEPS,
                'cause_detail': retained_cause,
                'current_detail': 'not observed',
            }
            if isinstance(rec.get('since'), str) and rec['since']:
                row['since'] = rec['since']
            if isinstance(rec.get('opened_at'), str) and rec['opened_at']:
                row['opened_at'] = rec['opened_at']
            items.append(row)

    payload = scrub_json({
        'schema': FINDINGS_SCHEMA,
        'sweep_id': str(sweep_id or ''),
        'completed_at': round(at, 3),
        'sweep_at': at_iso,
        'interval_s': int(interval_s),
        'complete': True,
        'incomplete': False,
        'omitted': 0,
        'total': len(items),
        'items': items,
    })
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    if len(raw) > max_bytes:
        # Over the cap: emit an explicit incomplete marker instead of truncating the list.
        payload = scrub_json({
            'schema': FINDINGS_SCHEMA,
            'sweep_id': str(sweep_id or ''),
            'completed_at': round(at, 3),
            'sweep_at': at_iso,
            'interval_s': int(interval_s),
            'complete': False,
            'incomplete': True,
            'reason': 'oversized',
            'omitted': len(items),
            'total': len(items),
            'items': [],
        })
        raw = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return payload, raw


def publish_monitor_findings(
    path,
    judged,
    *,
    sweep_id=None,
    completed_at=None,
    interval_s: int = PROFILE['interval_s'],
    max_bytes: int = FINDINGS_MAX_BYTES,
    state: dict | None = None,
    release_job: dict | None = None,
) -> dict:
    """Atomically write completed sweep findings to `path` (root:j3w1 mode 0640, 16 KiB cap)."""
    payload, raw = build_monitor_findings(
        judged, sweep_id=sweep_id, completed_at=completed_at,
        interval_s=interval_s, max_bytes=max_bytes, state=state,
        release_job=release_job,
    )
    _publish_owner_snapshot(path, raw)
    return payload


def _publish_owner_snapshot(path, raw):
    import pwd

    target = pathlib.Path(path)
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    gid = None
    if os.geteuid() == 0:
        try:
            gid = pwd.getpwnam(c.OWNER).pw_gid
        except KeyError:
            gid = None
        if gid is not None:
            os.chown(parent, 0, gid)
            os.chmod(parent, 0o750)
    fd, tmp = tempfile.mkstemp(prefix=f'.{target.name}.tmp.', dir=parent)
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(raw)
            fh.flush()
            if gid is not None:
                os.fchown(fh.fileno(), 0, gid)
            os.fchmod(fh.fileno(), 0o640)
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def build_monitor_storage(
    disk_forecast: dict | None,
    space_scan: dict | None,
    *,
    memory_services: dict | None = None,
    memory_tools: dict | None = None,
    preview_health: dict | None = None,
    sweep_id=None,
    completed_at=None,
    interval_s: int = PROFILE['interval_s'],
    max_bytes: int = STORAGE_MAX_BYTES,
) -> tuple[dict, bytes]:
    """Build the size-capped storage envelope (disk forecast, space scan, memory services/tools) for one completed sweep."""
    at = float(time.time() if completed_at is None else completed_at)
    at_iso = iso(at)
    forecasts_out: dict[str, dict] = {}
    if isinstance(disk_forecast, dict):
        for mount in DISK_PATHS:
            entry = disk_forecast.get(mount)
            if isinstance(entry, dict):
                forecasts_out[mount] = dict(entry)

    scan_out: dict
    if isinstance(space_scan, dict):
        scan_out = _sanitize_storage_obj({
            k: space_scan[k]
            for k in (
                'available', 'status', 'reason', 'reasons', 'partial', 'mount', 'scope',
                'part_of_root', 'root', 'day', 'scanned_at', 'scanned_iso', 'entries_scanned',
                'unreadable_entries', 'skipped_podman', 'skipped_virtual', 'next_window',
                'total_bytes', 'other_folders_bytes', 'other_folders_count',
                'folders', 'files', 'mounts',
            )
            if k in space_scan
        })
    else:
        scan_out = {'available': False, 'status': 'unavailable', 'reason': 'missing'}

    services_out: dict | None = None
    if isinstance(memory_services, dict):
        services_out = _sanitize_storage_obj({
            k: memory_services[k]
            for k in (
                'available', 'status', 'reason', 'reasons', 'partial', 'metric',
                'cadence_s', 'sampled_at', 'total_groups', 'other_bytes', 'other_count', 'items',
            )
            if k in memory_services
        })

    tools_out: dict | None = None
    if isinstance(memory_tools, dict):
        tools_out = _sanitize_storage_obj({
            k: memory_tools[k]
            for k in (
                'available', 'status', 'reason', 'reasons', 'partial', 'metric',
                'cadence_s', 'sampled_at', 'procs_scanned', 'unreadable_procs',
                'total_groups', 'other_bytes', 'other_count', 'other_procs', 'other_overflow', 'items',
            )
            if k in memory_tools
        })

    preview_out: dict | None = None
    if isinstance(preview_health, dict):
        preview_out = _sanitize_storage_obj({
            k: preview_health[k]
            for k in (
                'available', 'status', 'reason', 'observed_at', 'cadence_s',
                'edge_cadence_s', 'edge_observed_at', 'items',
            )
            if k in preview_health
        })

    base_payload: dict = {
        'schema': STORAGE_SCHEMA,
        'sweep_id': str(sweep_id or ''),
        'completed_at': round(at, 3),
        'sweep_at': at_iso,
        'interval_s': int(interval_s),
        'disk_forecast': forecasts_out,
        'space_scan': scan_out,
    }
    if services_out is not None:
        base_payload['memory_services'] = services_out
    if tools_out is not None:
        base_payload['memory_tools'] = tools_out
    if preview_out is not None:
        base_payload['preview_health'] = preview_out
    payload = _sanitize_storage_obj(base_payload)
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    if len(raw) > max_bytes:
        fallback: dict = {
            'schema': STORAGE_SCHEMA,
            'sweep_id': str(sweep_id or ''),
            'completed_at': round(at, 3),
            'sweep_at': at_iso,
            'interval_s': int(interval_s),
            'disk_forecast': forecasts_out,
            'space_scan': {'available': False, 'status': 'oversized', 'reason': 'oversized'},
        }
        if services_out is not None:
            fallback['memory_services'] = {'available': False, 'status': 'oversized', 'reason': 'oversized', 'items': []}
        if tools_out is not None:
            fallback['memory_tools'] = {'available': False, 'status': 'oversized', 'reason': 'oversized', 'items': []}
        if preview_out is not None:
            fallback['preview_health'] = {'available': False, 'status': 'oversized', 'reason': 'oversized', 'items': {}}
        payload = fallback
        raw = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return payload, raw


def publish_monitor_storage(
    path,
    disk_forecast: dict | None,
    space_scan: dict | None,
    *,
    memory_services: dict | None = None,
    memory_tools: dict | None = None,
    preview_health: dict | None = None,
    sweep_id=None,
    completed_at=None,
    interval_s: int = PROFILE['interval_s'],
    max_bytes: int = STORAGE_MAX_BYTES,
) -> dict:
    """Atomically write completed sweep storage summary to `path` (root:j3w1 mode 0640, 64 KiB cap)."""
    payload, raw = build_monitor_storage(
        disk_forecast, space_scan,
        memory_services=memory_services, memory_tools=memory_tools,
        preview_health=preview_health,
        sweep_id=sweep_id, completed_at=completed_at,
        interval_s=interval_s, max_bytes=max_bytes,
    )
    _publish_owner_snapshot(path, raw)
    return payload


# ---------- the command ----------

def status(state) -> dict:
    keys = state.get('keys', {})
    return {'schema': SCHEMA, 'last_sweep': state.get('last_sweep'), 'view': state.get('view'),
            'incidents': [{'key': k, 'phase': r.get('phase'), 'level': r.get('level'), 'incident': r.get('incident'),
                           'opened_at': r.get('opened_at'), 'detail': r.get('detail'), 'held': r.get('held'),
                           'repair': r.get('repair'), 'investigation': r.get('investigation'),
                           'observation': r.get('observation'), 'observation_wait': r.get('observation_wait'),
                           'waiting': r.get('investigation_wait')}
                          for k, r in sorted(keys.items()) if r.get('phase') in ('open', 'flapping', 'pending')],
            'outbox': {s: sum(1 for e in state.get('outbox', []) if e['state'] == s)
                       for s in ('pending', 'sent', 'uncertain', 'undelivered', 'superseded')},
            'investigations': state.get('investigations'), 'counters': state.get('counters'),
            'watch': state.get('watch'), 'boot_resume': state.get('boot_resume')}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='om-monitor', description='The OS monitor: one deterministic health sweep.')
    ap.add_argument('action', choices=('active', 'sweep', 'project-status', 'refresh-inputs', 'comms-daemon', 'status',
                                       'activate-release-wakes'))
    ap.add_argument('version', nargs='?', help='installed version for activate-release-wakes')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--force', action='store_true')
    a = ap.parse_args(argv)
    if (a.action == 'activate-release-wakes') != (a.version is not None):
        ap.error('VERSION is required for activate-release-wakes and is only used by that action')
    if os.geteuid() != 0:
        print('om-monitor: it runs as root, in om-monitor.service (or under sudo for status).', file=sys.stderr)
        return 3
    store = st.Store()
    if a.action == 'activate-release-wakes':
        try:
            if Monitor(store=store).activate_release_wakes(a.version, time.time()):
                print('Release wait wakes are active.')
                return 0
        except (OSError, ValueError, st.StoreError) as error:
            print('Release wait activation failed (' + type(error).__name__ + ').', file=sys.stderr)
            return 1
        print('Release wait activation requires the current dev and edge install and its list-only report.',
              file=sys.stderr)
        return 1
    if a.action == 'active':
        # ExecCondition: 0 runs the sweep; 1 skips it without a failed unit.
        try:
            return 0 if profile(store.state()) else 1
        except (OSError, ValueError) as e:
            print('om-monitor: the administrator store is unreadable (' + type(e).__name__ + '); not sweeping.',
                  file=sys.stderr)
            return 1
    if a.action == 'comms-daemon':
        import asyncio
        from om_work import live_feed
        try:
            asyncio.run(live_feed.run_comms_daemon())
        except KeyboardInterrupt:
            return 0
        except Exception as error:
            print('om-monitor: the live comms daemon failed: ' + type(error).__name__, file=sys.stderr)
            return 1
        return 0
    if a.action == 'project-status':
        try:
            result = Monitor(store=store).project_status()
        except Exception as error:
            print('om-monitor: the projection failed: ' + type(error).__name__, file=sys.stderr)
            return 1
        print(json.dumps(result, sort_keys=True))
        return 1 if result.get('om_status', {}).get('status') == 'unknown' else 0
    if a.action == 'refresh-inputs':
        try:
            result = Monitor(store=store).refresh_inputs(force=a.force)
        except Exception as error:
            print('om-monitor: the slow inputs refresh failed: ' + type(error).__name__, file=sys.stderr)
            return 1
        print(json.dumps(result, sort_keys=True))
        return 0
    if a.action == 'sweep':
        try:
            from om_admin_fam_pod import Native

            native = Native('os', store=store)
            report = Monitor(store=store, overlay_end_runner=native.pod_overlay_end).sweep()
            print(json.dumps(report, sort_keys=True))
        except Exception as e:       # the unit fails, and the next sweep reports the failed unit
            print('om-monitor: the sweep failed: ' + type(e).__name__ + ': ' + str(e)[:200], file=sys.stderr)
            return 1
        return 0
    try:
        state = st.read_json(ROOT / 'state.json')
    except FileNotFoundError:
        state = {}
    out = status(state)
    out['monitoring'] = (store.state().get('monitoring') or {'state': 'inactive'})
    if a.json:
        print(json.dumps(out, indent=2, sort_keys=True))
        return 0
    from omctl import style
    view = out['view'] or rp.build('readiness', rp.NETWORK_TITLE, summary='No sweep has run yet (monitoring '
                                   + str(out['monitoring'].get('state')) + ').', level='UNKNOWN')
    print(rp.render_text(view, style.stdout()))
    return 0
