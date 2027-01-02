"""Orca maintenance as one durable CE operation (dev.orca.maintain) and its status (dev.orca.status).

Orca has no admission switch of its own, so a maintenance window is six plain steps, in one root
operation unit that outlives the request that started it:

1. hold new scheduled work: pause the Orca automations that are enabled (and remember exactly which;
   one hold governs at a time, so a later maintenance adopts an earlier drain's). New terminals and Pod
   objectives are not blocked: the gate in step 4 reads everything again at the moment Orca stops;
2. inspect: every live terminal, whether it is busy (agent turns, running commands), active Orca
   workers, and Pod objectives CE is still starting; what cannot be read is unknown,
   never "nothing";
3. wait until nothing is busy, re-reading on every tick, honouring a stop or a cancel;
4. restart or update, through a gate that reads everything again at the exact moment Orca stops;
5. verify what runs (version, invocation, readiness, IPC, listener, policy);
6. reopen: the automations this window paused come back, unless the owner changed them meanwhile.

A drain alone stops after step 3 and holds the pause until a fresh resume or the next
maintenance (which adopts it). The monitor reports leftovers but never reopens them. Idle terminals are never closed (closing deletes their resume records); Orca reopens
them after a restart. Busy work is waited for, never killed.
"""
from __future__ import annotations

import collections
import contextlib
import contextvars
import errno
import json
import logging
import os
import pathlib
import re
import uuid
import stat
import subprocess
import time
from contextvars import ContextVar

from om_admin_exec import StepError

ORCA = 'orca-ide'
ACTIONS = ('drain', 'resume', 'restart', 'update')
TARGETS = ('latest', 'reviewed')
WAIT_MINUTES = 30
HOLD_MINUTES = 60
TUI_IDLE_MS = 3000
TICK_S = 15
#: Bounded settle window for short-lived agent probes/helpers (Orca catalog/ACP probes, agy usage) in drain_census.
CENSUS_SETTLE_S = 8.0
CENSUS_SETTLE_POLL_S = 0.25
PAGE = 50
MAX_PAGES = 40
SHELLS = frozenset({'bash', 'zsh', 'sh', 'dash', 'fish', 'ksh', 'tcsh', 'login'})
#: Agent CLIs whose own TUI says whether a turn runs (terminal wait --for tui-idle answers for them).
AGENTS = frozenset({'claude', 'codex', 'hermes', 'node', 'copilot', 'junie', 'opencode', 'gemini', 'qwen', 'cursor-agent',
                    'agy', 'amp', 'aider', 'goose'})
#: Node names its main thread, so a node program's comm is this, never 'node' (Codex runs as `node .../bin/codex`).
NODE_MAIN_THREAD = 'MainThread'
CANCELLED = ('cancel-requested',)
#: One process as /proc/PID/stat shows it (start = start ticks: a reused PID has different ones).
_Row = collections.namedtuple('_Row', 'comm state parent pgrp session tty tpgid start')
_WAIT_BUDGET = ContextVar('orca_maintenance_wait', default=None)


class Busy(Exception):
    """The gate found work that must not end: the restart does not happen."""


class WaitExpired(StepError):
    """The maintenance wait expired before the native lifecycle command."""


class WaitBudget:
    def __init__(self, seconds, clock, report):
        self.clock, self.report = clock, report
        self.end = clock() + seconds
        self.minutes = seconds // 60
        self.detail = 'Reading Orca before maintenance.'
        self.reported = float('-inf')
        self.restarting = False
        self.stop_started = False

    def remaining(self):
        if self.stop_started:
            return float('inf')
        now = self.clock()
        left = self.end - now
        if left <= 0:
            self.expire()
        return left

    def expire(self):
        self.report(phase=None if self.restarting else 'waiting', detail=self.detail)
        raise WaitExpired('blocked', self.detail + ' OS waited ' + str(self.minutes) + ' minutes.',
                          definite=True) from None

    def checkpoint(self, detail=None):
        if self.stop_started:
            return
        if detail is not None:
            self.detail = detail
        self.remaining()
        now = self.clock()
        if detail is not None or now - self.reported >= TICK_S:
            self.report(phase='waiting' if detail is not None and not self.restarting else None, detail=self.detail)
            self.reported = now

    @contextlib.contextmanager
    def scope(self):
        token = _WAIT_BUDGET.set(self)
        try:
            yield
        finally:
            _WAIT_BUDGET.reset(token)


def pre_stop_budget():
    """The current pre-stop probe budget. Crossed or attempted native stops finish under lifecycle rules."""
    from om_orca_window import lifecycle
    grant = lifecycle()
    budget = _WAIT_BUDGET.get() or getattr(grant, 'wait_budget', None)
    if budget is not None and not budget.stop_started and (grant is None or not grant.crossed):
        return budget
    return None


def probe_timeout(limit):
    budget = pre_stop_budget()
    return min(limit, budget.remaining()) if budget is not None else limit


class DrainCensusError(ValueError):
    """Orca's live session census could not be proved complete or reliable."""


def drain_card_binding(census: dict) -> dict:
    """The exact card-schema subset of a drain census snapshot."""
    return {k: census[k] for k in ('down', 'runtime', 'count', 'names', 'digest', *(('rows',) if 'rows' in census else ()))}


def card_endpoint(tab):
    """Only the fields needed to recognize the same agent pane in two inventories."""
    return {k: tab.get(k) for k in (
        'handle', 'incarnationId', 'worktreePath', 'worktreeId', 'agentIdentity', 'ptyId', 'tabId', 'leafId',
        'worktreeInstanceId', 'instanceId', 'lineageWorktreeInstanceId', 'executionHostId', 'connected', 'orphaned')}


ONE_TAP_MAX_S, SAVE_WAIT_MAX_S, SAVE_POLL_S = 2700, 120.0, 5.0


def drain_census_mismatch(binding: dict, census: dict, *, require_reboot_lineage: bool = False) -> str | None:
    """R3.2/R3.3 + condition (d): check live census against sealed binding (row-level when sealed, digest fallback)."""
    if isinstance(binding.get('rows'), list) and isinstance(census.get('rows'), list):
        if census.get('down') != binding.get('down') or census.get('runtime') != binding.get('runtime'):
            return 'Orca runtime changed since the drain card was issued; nothing was stopped. Ask for a new card.'
        return compare_drain_rows(binding['rows'], census['rows'], require_reboot_lineage=require_reboot_lineage)
    return None if census.get('digest') == binding.get('digest') else 'Live Orca sessions changed since the drain card was issued; nothing was stopped. Ask for a new card.'

def compare_drain_rows(sealed_rows, live_rows, *, require_reboot_lineage: bool = False) -> str | None:
    if not isinstance(sealed_rows, list) or not isinstance(live_rows, list): return 'Drain session rows could not be verified; nothing was stopped.'
    by_h = {str(r['handle']): r for r in sealed_rows if isinstance(r, dict) and r.get('handle')}
    convs = {str(r['conversation']) for r in sealed_rows if isinstance(r, dict) and r.get('conversation')}
    wts = {str(r['worktree']) for r in sealed_rows if isinstance(r, dict) and r.get('worktree')}
    for cur in live_rows:
        if not isinstance(cur, dict) or not cur.get('handle'): return 'Malformed live session row; nothing was stopped.'
        h, asleep, inc = str(cur['handle']), cur.get('sleeping') is True, str(cur.get('incarnation') or '').strip() or None
        if not asleep and not inc: return f'New session without known incarnation ({h}); nothing was stopped.'
        if (old := by_h.get(h)) is None: return f'New session opened since the card ({h}); nothing was stopped.'
        if old.get('sleeping') is True and not asleep: return f'Sleeping tab was woken since the card ({h}); nothing was stopped.'
        if old.get('sleeping') is not True and not asleep:
            if not (old_inc := str(old.get('incarnation') or '').strip() or None) or inc != old_inc: return f'Session was replaced since the card ({h}); nothing was stopped.'
            if not old.get('agent') and cur.get('agent'): return f'Agent started in listed shell since the card ({h}); nothing was stopped.'
        if require_reboot_lineage and not asleep:
            plain_shell = not any((old.get(k) or cur.get(k)) for k in ('agent', 'worktree', 'conversation'))
            if not plain_shell and not ((cur.get('conversation') and str(cur['conversation']) in convs) or (cur.get('worktree') and str(cur['worktree']) in wts)):
                return f'Live session ({h}) has neither its conversation nor worktree on the card; no reboot.'
    return None

def _pod_config() -> tuple[int, str]:
    """Read `pod config --json` as the owner (confined observe unit when root)."""
    import om_core as c, om_pod_reads
    budget = pre_stop_budget()
    timeout = min(15, budget.remaining()) if budget is not None else 15
    if os.geteuid() == 0:
        import om_hermes_broker as hb
        if budget is not None and timeout < 0.001:
            budget.expire()
        try:
            rc, out, _ = hb.owner_unit(
                hb.pod_command('config', '--json'),
                _pod_models_props(write=False),
                dict(c.env_values(), PATH=hb.ROOT_PATH),
                timeout=timeout,
                kind='observe',
                bounded_read=budget is not None,
            )
        except (hb.ReadCleanupUnknown, OSError, subprocess.TimeoutExpired, hb.Refusal):
            if budget is not None:
                budget.remaining()
            return 127, ''
        if budget is not None:
            budget.remaining()
        if isinstance(out, (bytes, bytearray)):
            if len(out) > om_pod_reads.LIMIT:
                return 127, ''
            try:
                return rc, out.decode('utf-8')
            except UnicodeDecodeError:
                return 127, ''
        return rc, out if isinstance(out, str) else ''
    try:
        proc = subprocess.run(
            [c.pod_bin(), 'config', '--json'],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
        rc, text = proc.returncode, proc.stdout or ''
    except (OSError, subprocess.TimeoutExpired):
        rc, text = 127, ''
    if budget is not None:
        budget.remaining()
    return rc, text


def _read_pod_implement_hold() -> str | None:
    import om_pod_reads, om_start_ready as sr
    unreadable = 'Pod build hold could not be read.'
    try:
        rc, out = _pod_config()
        if rc != 0 or not isinstance(out, str) or not out.strip() or len(out.encode('utf-8')) > om_pod_reads.LIMIT:
            return unreadable
        cfg = om_pod_reads.loads(out, parse_int=om_pod_reads._bounded_int)
        if not isinstance(cfg, dict) or cfg.get('status') != 'ok':
            return unreadable
        sr._check_pod_role_holds(cfg)
    except sr.StartReadyRefused as exc:
        return exc.message if exc.code == 'pod_implement_held' else unreadable
    except WaitExpired:
        raise
    except Exception:
        return unreadable
    return None

def _check_hermes_blocked(plan=None) -> str | None:
    h = (((plan or {}).get('selected') or {}).get('resolved') or {}).get('hermes') if isinstance(plan, dict) else None
    return str(h.get('detail') or 'Hermes update blocked')[:180] if isinstance(h, dict) and h.get('action') == 'blocked' else None

def preflight_drain_window(store, *, read=None, plan=None, native=None, now=None, census=None) -> dict:
    """R1 pre-card check: existing holds, implement hold, Hermes, /model drift and read-only seat startability."""
    import om_seat_report
    from om_neighbour_restart import restart_blocker
    now_s, blockers, notices = (time.time() if now is None else float(now)), [], []
    try:
        paused, drained = _pod_holds()
        for agent in POD_DRAIN_AGENTS:
            if _independent_hold(paused, drained, agent, now_s): notices.append({'code': 'independent_pool_pause', 'detail': f'{agent} has an independent pool pause'})
            elif any(_hold_active_at(h.get(agent), now_s)[0] for h in (paused, drained)):
                blockers.append({'code': 'existing_pod_hold', 'detail': f'Existing OS maintenance Pod hold on {agent}.'}); break
        if _maint_pod_hold_record(store) is not None and not blockers and _inspect_maint_pod_hold(store, now=now_s).get('state') == 'expired':
            with contextlib.suppress(OSError): _maint_pod_hold_path(store).unlink()
    except (OSError, ValueError, TypeError, _PodHoldError) as e: blockers.append({'code': 'pod_hold_unreadable', 'detail': _clean(str(e), 160)})
    if impl := _read_pod_implement_hold(): notices.append({'code': 'pod_implement_hold', 'detail': _clean(impl, 160)})
    if h_why := _check_hermes_blocked(plan): notices.append({'code': 'hermes_blocked', 'detail': _clean(h_why, 160)})
    try:
        sr = om_seat_report.check_seats_startable(store=store, native=native, census=census)
        blockers.extend({'code': 'seat_unstartable', 'seat': i.get('seat'), 'detail': f"{i.get('seat')}: {i.get('reason')}"} for i in sr.get('unstartable') or ())
        blockers.extend({'code': 'seat_check_error', 'detail': _clean(str(err), 160)} for err in sr.get('errors') or ())
        if sr.get('ok') is not True and not any(b['code'] in ('seat_unstartable', 'seat_check_error') for b in blockers):
            blockers.append({'code': 'seat_check_error', 'detail': 'Seat startability check could not be confirmed.'})
        notices.extend({'code': 'model_drifted', 'seat': i.get('seat'), 'detail': f"{i.get('seat')}: {i.get('detail') or i.get('reason')}"} for i in sr.get('model_drifted') or ())
        notices.extend({'code': 'seat_inactive', 'seat': i['seat'], 'label': i['label'],
                        'detail': f"No running agent in {i['label']}."} for i in sr.get('inactive') or ())
    except Exception as e: blockers.append({'code': 'seat_check_unavailable', 'detail': _clean(str(e), 160)})
    if not blockers and (reason := restart_blocker()):
        blockers.append({'code': 'neighbour', 'detail': reason})
    return {'ok': not blockers, 'blockers': blockers, 'notices': notices}

def check_one_tap_continuation(store, op_id: str, *, started_at: float, boot_id: str, now: float | None = None, current_boot: str | None = None) -> str | None:
    """R4: same run, admin normal + matching epoch, same boot, at most 45 minutes since start."""
    import om_admin_store as st, om_core as c
    if (c.boot_id() if current_boot is None else current_boot) != boot_id: return 'Machine boot changed since the one-tap run started; nothing was rebooted.'
    if (time.time() if now is None else float(now)) - float(started_at) > ONE_TAP_MAX_S: return 'More than 45 minutes passed since the one-tap run started; nothing was rebooted.'
    try: state, op = store.state(), store.read(op_id)
    except (OSError, ValueError, KeyError, st.StoreError): return 'Could not verify operation authority; nothing was rebooted.'
    return 'Administration stopped or operation ended; nothing was rebooted.' if state.get('mode') != 'normal' or state.get('epoch') != op.get('epoch') or op.get('cancel') or op.get('state') in st.TERMINAL else None

def maint_drain_hold_active(store, *, state=None) -> bool:
    import om_admin_store as st
    root = getattr(store, 'root', None)
    try:
        st_d = state if isinstance(state, dict) else ({} if isinstance(root, pathlib.Path) and not (root / 'state.json').exists() else store.state())
        return isinstance(st_d.get('one_tap_window'), dict) or (isinstance(root, pathlib.Path) and _maint_pod_hold_record(store) is not None)
    except (OSError, ValueError, TypeError, st.StoreError): return True

def _live_window_seats(store, *, native=None) -> list[dict]:
    import om_roles_thin as rt, om_seat_report
    by_run = {}
    with contextlib.suppress(Exception):
        by_run = {r['run']: {'run': r['run'], 'label': 'Director' if r.get('role') == 'director' else f"{r.get('project')} lead", 'handle': r.get('terminal')}
                  for r in rt.RoleRecords(store).rows() if r.get('state') == 'running' and r.get('run')}
    with contextlib.suppress(Exception):
        for s in (om_seat_report.build_report(store=store, native=native).get('seats') or ()):
            if isinstance(s, dict) and s.get('run') and s.get('status') not in ('CLOSED', 'RETIRED', 'ABSENT'):
                cur = by_run.get(s['run'])
                if cur is None: by_run[s['run']] = {'run': s['run'], 'label': s.get('label') or s.get('seat') or s['run'], 'handle': s.get('handle')}
                elif not cur.get('handle') and s.get('handle'): cur['handle'] = s['handle']
    return list(by_run.values())

def send_window_mail(store, runs, kind: str, *, op_id: str = 'window', native=None) -> dict:
    """Condition (c): at most one 'save now' or 'free, go on' Orca mail per seat Run; never type into tabs."""
    from om_admin_fam_pod import Native, send_to_run
    adapter = native or Native('os', store=store)
    subj, body = (('Save now (update window)', 'Dev update/reboot window starting: save state now (max 2m). Do not start installs, payments or sends.')
                  if kind == 'save_now' else ('Free, go on (update window ended)', 'The update/reboot window ended. You are free to continue normal work.'))
    sent, failed, seen = [], [], set()
    for run_id in runs or ():
        if isinstance(run_id, str) and run_id and run_id not in seen:
            seen.add(run_id)
            try:
                r = send_to_run(adapter, run_id, subj, body, retry_request=str(uuid.uuid5(uuid.NAMESPACE_URL, f'omctl:one-tap:{op_id}:{kind}:{run_id}')))
                (sent if isinstance(r, dict) and r.get('state') == 'verified' else failed).append(run_id)
            except Exception: failed.append(run_id)
    return {'sent': sent, 'failed': failed}

def _check_never_cut(*, store=None, op_id: str | None = None) -> str | None:
    import om_admin_fam_dev as dev_fam
    if (tx := dev_fam._transaction()).get('status') == 'running': return f"release transaction running ({tx.get('phase')})"
    if dev_fam.PACMAN_LOCK.exists(): return 'pacman transaction lock held'
    if store is not None:
        with contextlib.suppress(Exception):
            for op in store.list(states={'starting', 'running', 'cancel-requested'}):
                if op.get('id') != op_id and op.get('capability') in ('dev.release.install', 'dev.system.maintain'): return f"{op.get('capability')} {op.get('id')} running"
    return None

def wait_for_seats_to_save(store, *, op_id: str, seats: list[dict], check_never_cut, check_seat_idle,
                           clock=time.monotonic, sleep=time.sleep, timeout_s: float = SAVE_WAIT_MAX_S, poll_s: float = SAVE_POLL_S) -> dict:
    """Send 'save now' mail once per seat, wait <=2m; busy seats do not block, installs/payments/sending never cut."""
    t0, runs = clock(), [s['run'] for s in seats if isinstance(s, dict) and s.get('run')]
    if runs: send_window_mail(store, runs, 'save_now', op_id=op_id)
    deadline = t0 + float(timeout_s)
    while True:
        blocker, unanswered = check_never_cut(), [s.get('label') or s.get('run') or s.get('handle') for s in seats if not check_seat_idle(s)]
        if (not unanswered and blocker is None) or (left := deadline - clock()) <= 0: break
        sleep(min(float(poll_s), left))
    blocker = check_never_cut()
    return {'ok': blocker is None, 'blocker': blocker, 'unanswered': unanswered, 'saved_runs': runs, 'seconds': round(max(0.0, clock() - t0), 1)}

def reconcile_one_tap_holds(store, *, read=None, clock=None, force_release: bool = False, in_step: bool = False) -> dict:
    """Condition (a): single place releasing drain hold."""
    import om_admin_store as st, om_core as c
    clock = clock or time.time
    try: state = store.state()
    except (OSError, ValueError, st.StoreError): return {'released': False, 'reason': 'unreadable'}
    if not isinstance(win := state.get('one_tap_window'), dict): return {'released': False, 'reason': 'none'}
    cur_boot, now_s = c.boot_id(), float(clock())
    same_boot, expired = cur_boot == win.get('boot_id'), now_s - float(win.get('started_at') or 0) > ONE_TAP_MAX_S
    if not force_release and not same_boot and win.get('reboot_dispatched') is True and not expired:
        os_row = state.get('orca_start')
        if not isinstance(os_row, dict) or os_row.get('boot_id') != cur_boot or os_row.get('status') in ('running', 'busy'):
            return {'released': False, 'reason': 'waiting_for_recovery'}
    reason = ('forced' if force_release else 'expired_45m' if expired else 'boot_changed' if not same_boot else None)
    if reason is None and win.get('op_id'):
        try: op = store.read(win['op_id']); reason = 'op_ended' if op.get('state') in st.TERMINAL or op.get('cancel') else None
        except (OSError, ValueError, KeyError, st.StoreError): reason = 'op_missing'
    if reason is None: return {'released': False, 'reason': 'active'}
    try:
        rel = release_holds(store, read or owner_reader(), by='reopen', clock=clock)
        holds_ok = isinstance(rel, list) and not any(isinstance(r, dict) and (r.get('failed') or r.get('settled') is False) for r in rel)
    except Exception: holds_ok = False
    if not holds_ok: return {'released': False, 'reason': 'release_failed', 'holds_ok': holds_ok}
    if same_boot and not win.get('reboot_dispatched') and win.get('saved_runs'):
        with contextlib.suppress(Exception): send_window_mail(store, win['saved_runs'], 'free_go_on', op_id=str(win.get('op_id') or 'window'))
    with contextlib.suppress(OSError, ValueError, st.StoreError):
        store.update_state(lambda s: s.pop('one_tap_window', None) if (s.get('one_tap_window') or {}).get('op_id') == win.get('op_id') else None)
    return {'released': True, 'reason': reason, 'unanswered_save_seats': list(win.get('unanswered_save_seats') or ())}

def begin_one_tap_reboot_window(store, *, op_id: str, boot_id: str, started_at: float, sealed_rows: list[dict],
                                drain_binding: dict | None = None, read=None, acquire_hold=None, release_holds_fn=None,
                                check_never_cut=None, check_seat_idle=None,
                                seats: list[dict] | None = None, clock=None, wait_clock=None, sleep=time.sleep,
                                save_timeout_s: float = SAVE_WAIT_MAX_S, save=None) -> dict:
    """Save, finish the relay edit and check local and neighbour work. Release holds on refusal.

    `save` saves the coordinators' conversations and returns its line for the message. It may take a while, so every
    check that decides about the reboot comes after it."""
    clock, wait_clock, reader = (clock or time.time), (wait_clock or time.monotonic), (read or owner_reader())
    if err := check_one_tap_continuation(store, op_id, started_at=started_at, boot_id=boot_id, now=clock()): return {'ok': False, 'code': 'r4_expired', 'reason': err}
    acquire_hold() if callable(acquire_hold) else _acquire_maint_pod_hold(store, op_id, ONE_TAP_MAX_S, clock=clock)
    win = {'op_id': op_id, 'boot_id': boot_id, 'started_at': started_at, 'reboot_dispatched': False, 'saved_runs': [], 'saved_by_label': {}, 'unanswered_save_seats': []}
    save_win = lambda: store.update_state(lambda s: s.__setitem__('one_tap_window', dict(win)))
    def abort(code: str, reason: str):
        if callable(release_holds_fn):
            with contextlib.suppress(Exception): release_holds_fn()
        reconcile_one_tap_holds(store, read=reader, clock=clock, force_release=True, in_step=True)
        return {'ok': False, 'code': code, 'reason': reason}
    save_win()
    nc_fn = check_never_cut or (lambda: _check_never_cut(store=store, op_id=op_id))
    def _default_idle(seat: dict) -> bool:
        if not isinstance(h := seat.get('handle'), str) or not h: return False
        try:
            r = reader('terminal', 'wait', '--terminal', h, '--for', 'tui-idle', '--timeout-ms', '1000')
            w = (r.get('result') or {}).get('wait') if isinstance(r, dict) and r.get('ok') is True else None
            return isinstance(w, dict) and w.get('satisfied') is True and not w.get('blockedReason')
        except Exception: return False
    seat_list = _live_window_seats(store) if seats is None else list(seats)
    save_res = wait_for_seats_to_save(store, op_id=op_id, seats=seat_list, check_never_cut=nc_fn, check_seat_idle=check_seat_idle or _default_idle, clock=wait_clock, sleep=sleep, timeout_s=save_timeout_s)
    win.update(saved_runs=save_res['saved_runs'], unanswered_save_seats=save_res['unanswered'], saved_by_label={str(s['label']): str(s['run']) for s in seat_list if isinstance(s, dict) and s.get('label') and s.get('run')}); save_win()
    if not save_res['ok']: return abort('never_cut', f"Waiting for {save_res['blocker']}; nothing was rebooted.")
    saved = save() if callable(save) else '✅ Everything saved'
    # The relay may block. Finish the edit before the census and the neighbour question.
    # The actual restart marker and alert suppression still begin only at dispatch.
    _emit_restart_progress(store, op_id, title='Preparing to restart dev',
                           steps=['✅ Packages updated', saved], kind='reboot')
    if err := check_one_tap_continuation(store, op_id, started_at=started_at, boot_id=boot_id, now=clock()): return abort('r4_expired', err)
    try: live = drain_census(reader, store=store, sleep=sleep, clock=wait_clock)
    except DrainCensusError as e: return abort('drain_census_unreliable', _clean(str(e), 180))
    binding = drain_binding or {'down': False, 'runtime': live.get('runtime') if not live.get('down') else None, 'rows': sealed_rows}
    if err := drain_census_mismatch(binding, live, require_reboot_lineage=True): return abort('drain_sessions_changed', err)
    if blocker := nc_fn(): return abort('never_cut', f'Waiting for {blocker}; nothing was rebooted.')
    from om_neighbour_restart import restart_blocker
    if reason := restart_blocker():
        return abort('neighbour', reason)
    # A stop, expiry or a new transaction during the reply invalidates an idle answer.
    if err := check_one_tap_continuation(store, op_id, started_at=started_at, boot_id=boot_id, now=clock()):
        return abort('r4_expired', err)
    if blocker := nc_fn():
        return abort('never_cut', f'Waiting for {blocker}; nothing was rebooted.')
    return {'ok': True, 'save_s': save_res['seconds'], 'unanswered_save_seats': save_res['unanswered'], 'saved_runs': save_res['saved_runs']}


DRAIN_LIST_DIR = pathlib.Path('/run/om-admin/om')
_DRAIN_CARD_ID_RE = re.compile(r'[0-9a-f]{64}\Z')
_DRAIN_FOLD_LIMIT = 4096


def classify_drain_sessions(terminals, *, roles=None, workers=None, objectives=None) -> dict:
    """Classify every session in a DRAINED census from role records, active workers and objectives.

    Returns {'counts': {...}, 'names': [...], 'entries': [...]}. Labels follow #1302 R4:
    Director, lead, coordinator, Analyst, worker (naming open tasks), shell, sleeping tab.
    """
    from om_decisions import SLEEPING_TAB

    role_by_handle = {}
    role_by_worktree = {}
    for rec in roles or ():
        if not isinstance(rec, dict) or rec.get('state') in ('retired', 'closed'):
            continue
        if isinstance(rec.get('terminal'), str) and rec['terminal']:
            role_by_handle[rec['terminal']] = rec
        if isinstance(rec.get('worktree'), str) and rec['worktree'] and rec.get('role') in ('director', 'lead'):
            role_by_worktree[rec['worktree']] = rec

    obj_by_handle = {}
    obj_by_worktree = {}
    for obj in objectives or ():
        if not isinstance(obj, dict) or obj.get('state') in ('closed', 'dropped', 'delivered'):
            continue
        if isinstance(obj.get('terminal'), str) and obj['terminal']:
            obj_by_handle[obj['terminal']] = obj
        if isinstance(obj.get('worktree'), str) and obj['worktree']:
            obj_by_worktree[obj['worktree']] = obj

    worker_by_handle = {}
    for w in workers or ():
        if isinstance(w, dict) and isinstance(w.get('agentTerminalHandle'), str) and w['agentTerminalHandle']:
            worker_by_handle[w['agentTerminalHandle']] = w

    counts = {
        'director': 0, 'lead': 0, 'coordinator': 0, 'analyst': 0,
        'worker': 0, 'shell': 0, 'sleeping': 0, 'workers_open': [],
    }
    entries, names = [], []
    for t in sorted((row for row in terminals if isinstance(row, dict)), key=lambda row: str(row.get('handle') or '')):
        handle = str(t.get('handle') or '')
        wt = str(t.get('worktreePath') or '')
        where = pathlib.PurePath(wt).name if wt else '?'
        asleep = t.get('connected') is False
        rec = role_by_handle.get(handle) or role_by_worktree.get(wt)
        worker = worker_by_handle.get(handle)
        obj = obj_by_handle.get(handle) or obj_by_worktree.get(wt)

        if rec is not None:
            r = rec.get('role')
            if r == 'director':
                kind, label = 'director', 'Director'
            elif r == 'lead':
                proj = _clean(rec.get('project') or where, 60)
                kind, label = 'lead', f'{proj} lead'
            elif r == 'analyst':
                topic = _clean(rec.get('topic') or where, 60)
                kind, label = 'analyst', f'Analyst {topic}'
            else:
                kind, label = 'coordinator', f'Coordinator {where}'
        elif worker is not None:
            kind = 'worker'
            task_title = _clean(worker.get('title') or '', 80)
            active = worker.get('state') == 'active' and bool(task_title)
            if active:
                counts['workers_open'].append(task_title)
                label = f'Worker: {task_title}'
            else:
                label = f'Worker in {where}'
        elif obj is not None:
            kind = 'coordinator'
            obj_name = _clean(obj.get('objective') or where, 60)
            label = f'Coordinator {obj_name}'
        elif str(t.get('agentIdentity') or '').strip():
            kind = 'coordinator'
            label = _name(t)
        else:
            kind = 'shell'
            label = f'Shell in {where}'

        if asleep:
            counts['sleeping'] += 1
            label = SLEEPING_TAB + label
        else:
            counts[kind] += 1
        entries.append({'handle': handle, 'kind': 'sleeping' if asleep else kind, 'label': label})
        names.append(label)
    return {'counts': counts, 'names': names, 'entries': entries}


def _drain_list_path(card_id: str, *, directory=None) -> pathlib.Path:
    if not isinstance(card_id, str) or not _DRAIN_CARD_ID_RE.fullmatch(card_id):
        raise ValueError('Invalid drain card identifier.')
    base = DRAIN_LIST_DIR if directory is None else pathlib.Path(directory)
    return base / f'drain-card-{card_id}.json'


def publish_drain_list(card_id: str, binding: dict, *, directory=None) -> pathlib.Path:
    """Atomically write and verify readback of the complete sealed DRAINED name list for the Workboard.

    Fail closed: raises OSError/ValueError if the file cannot be written, synced, made owner-group readable
    (0640, root:j3w1 when root), or verified on readback with the exact digest and every name.
    """
    import om_admin_store as st
    import om_core as c
    if not isinstance(binding, dict) or not isinstance(binding.get('names'), list) or not isinstance(binding.get('digest'), str):
        raise ValueError('Malformed drain card binding.')
    target = _drain_list_path(card_id, directory=directory)
    payload = {
        'schema': 'ce-drain-list/v1',
        'card_id': card_id,
        'count': int(binding.get('count', len(binding['names']))),
        'names': [str(name) for name in binding['names']],
        'digest': binding['digest'],
        'runtime': binding.get('runtime'),
    }
    if binding.get('inactive_seats'):
        payload['inactive_seats'] = binding['inactive_seats']
    raw = st.canonical(payload)
    gid = c.uidgid()[1] if os.geteuid() == 0 else None
    tmp = target.with_name(f'.{target.name}.{os.getpid()}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o640)
    try:
        view = memoryview(raw)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError('Short write publishing drain list.')
            written += n
        if gid is not None:
            os.fchown(fd, 0, gid)
        os.fchmod(fd, 0o640)
        os.fsync(fd)
    except Exception:
        os.close(fd)
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    os.close(fd)
    try:
        os.replace(tmp, target)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    try:
        info = target.stat()
        if (gid is not None and (info.st_gid != gid or not (info.st_mode & 0o040))) or (info.st_mode & 0o007):
            raise OSError('Published drain list has unsafe permissions for the Workboard.')
        loaded = read_drain_list(card_id, directory=directory)
        if loaded != payload:
            raise OSError('Published drain list failed readback verification.')
    except Exception:
        with contextlib.suppress(OSError):
            target.unlink()
        raise
    return target


def _mail_drain_list_failure(store, ident: str, error) -> bool:
    """Mail the os lead (or Director fallback) when a DRAINED Workboard list cannot be published."""
    from om_admin_fam_pod import Native, send_to_run
    from om_roles_thin import RUN, RoleRecords
    targets = []
    try:
        records = RoleRecords(store)
        for role, project in (('lead', 'os'), ('director', None)):
            rec = records.get(role, project, strict=True)
            run_id = (rec or {}).get('run')
            if isinstance(run_id, str) and RUN.fullmatch(run_id) and run_id not in targets:
                targets.append(run_id)
    except Exception:
        return False
    if not targets:
        return False
    subject = 'DRAINED card blocked: complete session list could not be published'
    body = (f'No DRAINED card was sent for {ident}: the complete session list could not be written '
            f'or verified on the Workboard ({type(error).__name__}: {error}).')
    retry = str(uuid.uuid5(uuid.NAMESPACE_URL, f'omctl:drain-list-failed:{ident}'))
    for target in targets:
        try:
            if send_to_run(Native('os', store=store), target, subject, body, retry_request=retry)['state'] == 'verified':
                return True
        except Exception:
            continue
    return False


def read_drain_list(card_id: str, *, directory=None) -> dict | None:
    """Read and validate one published complete DRAINED name list from the Workboard projection directory."""
    try:
        target = _drain_list_path(card_id, directory=directory)
        raw = target.read_bytes()
        data = json.loads(raw.decode('utf-8'))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if (not isinstance(data, dict) or data.get('schema') != 'ce-drain-list/v1'
            or data.get('card_id') != card_id
            or not isinstance(data.get('names'), list)
            or not all(isinstance(n, str) for n in data['names'])
            or not isinstance(data.get('inactive_seats', []), list)
            or not all(isinstance(n, str) for n in data.get('inactive_seats', []))
            or not isinstance(data.get('digest'), str) or not data['digest']
            or type(data.get('count')) is not int or data['count'] != len(data['names'])):
        return None
    return data


def drain_names_need_workboard(row: dict) -> bool:
    """True when a DRAINED confirmation card's complete name list does not fit in one 4,096 UTF-16 Telegram card."""
    import om_decisions as decisions
    import om_telegram_relay as telegram
    if not decisions.is_drain_confirm(row):
        return False
    decision = row['decision']
    binding = decision.get('binding')
    if not isinstance(binding, dict) or binding.get('down') or not (binding.get('names') or binding.get('inactive_seats')):
        return False
    rendered = telegram.Relay._update_restart_card_html(row, include_names_fold=True)
    return telegram._utf16_len(telegram._TelegramHTML(rendered).text) > _DRAIN_FOLD_LIMIT


def _clear_restart_progress(store, op_id: str | None) -> None:
    """Remove restart_progress owned by op_id (or legacy unowned record) when an op exits without restarting Orca."""
    if getattr(store, 'root', None) is None:
        return
    import om_admin_store as st
    with contextlib.suppress(OSError, ValueError, st.StoreError):
        store.update_state(
            lambda state: state.pop('restart_progress', None)
            if isinstance(state.get('restart_progress'), dict)
            and state['restart_progress'].get('op') in (None, op_id) else None
        )


def _item_pre_stop_labels(item: dict) -> set[str]:
    """Primary label plus any same_seat coordinator objective labels represented by this recovery item."""
    label = item.get('label')
    out = {label} if isinstance(label, str) and label else set()
    if isinstance(label, str) and label.startswith('coordinator ') and '/' in label:
        prefix = label.rpartition('/')[0]
        for other in item.get('same_seat') or ():
            if isinstance(other, str) and other:
                out.add(f'{prefix}/{other}')
    return out


class _BoundedNative:
    """Thin wrapper enforcing a shared wall-monotonic deadline on pre_stop_seat_labels Orca reads."""

    def __init__(self, inner, deadline: float):
        self._inner = inner
        self._deadline = deadline

    def orca(self, *words, **kwargs) -> dict:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0.05:
            return {'ok': False, 'code': 'orca_unavailable', 'message': 'pre_stop_seat_labels deadline exceeded'}
        kw = dict(kwargs)
        kw['timeout'] = max(0.5, min(float(kw.get('timeout', 5.0)), remaining))
        return self._inner.orca(*words, **kw)


def pre_stop_seat_labels(store, *, drain_binding=None, native=None, timeout: float = 8.0) -> list[str] | None:
    """Collect active pre-stop seat labels matching recovery_items() labels for #1302 result filtering & Director mail.

    Reads standing roles via RoleRecords.inspect_rows(), live open coordinators from Pod open objectives grouped by
    live Orca Run (skipping ended Runs and collapsing same_seat objectives identically to recover_restored_coordinators),
    and open folder Analysts excluding closed plans (analyst_plan_closed) and closed/dropped Pod folder objectives.
    Returns None (fail safe) if any required source is corrupt or unreadable so seats are never mistakenly dropped.
    """
    if isinstance(drain_binding, dict) and drain_binding.get('down') is False and drain_binding.get('count') == 0:
        return []
    deadline = time.monotonic() + max(0.5, float(timeout))
    labels: list[str] = []
    try:
        import om_roles_thin as rt
        inspected = rt.RoleRecords(store).inspect_rows()
    except Exception:
        return None
    if not isinstance(inspected, dict) or not inspected.get('ok'):
        return None
    for row in inspected.get('rows') or ():
        if not isinstance(row, dict):
            continue
        if row.get('role') in ('director', 'lead') and row.get('state') == 'running':
            labels.append(rt.label(row['role'], row.get('project')))
    try:
        import collections
        from om_admin_fam_pod import Native
        import om_coordinator_launch as launch
        import om_pod_reads
        import om_seat_report as sr
        analysts_wt = str(launch.analysts_root())
        native_client = native if native is not None else Native('os', store=store)
        pod_timeout = max(0.5, min(float(timeout), deadline - time.monotonic()))
        objectives = native_client.pod_objectives(timeout=pod_timeout)
    except Exception:
        return None
    if not isinstance(objectives, list):
        return None
    open_folder_pairs: set[tuple[str, str]] = set()
    open_folder_ids: set[str] = set()
    coord_by_run: dict[object, list] = collections.defaultdict(list)
    for obj in objectives:
        if not isinstance(obj, om_pod_reads.Row) or obj.problem is not None:
            return None
        repo_raw = str(obj.repository or '')
        obj_id = obj.objective
        if not isinstance(obj_id, str) or not obj_id:
            return None
        if om_pod_reads.FOLDER_NAMESPACE.fullmatch(repo_raw) or obj.worktree == analysts_wt:
            open_folder_pairs.add((repo_raw, obj_id))
            open_folder_ids.add(obj_id)
        elif repo_raw:
            coord_by_run[obj.run if obj.run else object()].append(obj)
    if coord_by_run:
        guard = sr._NativeGuard(_BoundedNative(native_client, deadline))
        run_cache: dict = {}
        expected_runtime: str | None = None
        for run_key, jobs in coord_by_run.items():
            if isinstance(run_key, str):
                try:
                    run_info = sr._read_run(guard, run_key, expected_runtime, run_cache)
                except Exception:
                    return None
                if not isinstance(run_info, dict):
                    return None
                state = run_info.get('state')
                code = run_info.get('code')
                if expected_runtime is None and run_info.get('runtime'):
                    expected_runtime = run_info['runtime']
                if state == 'ended' and code != 'run_not_found':
                    continue
                if state not in ('live', 'ended'):
                    return None
                try:
                    primary, _ = launch._coordinator_home(jobs, run_key, run_info.get('coordinator_handle'))
                except Exception:
                    primary = jobs[0]
            else:
                primary = jobs[0]
            repo = primary.repository.rpartition('/')[2]
            labels.append(f'coordinator {repo}/{primary.objective}')
    try:
        scanned = launch.scan_folder_analyst_records()
    except Exception:
        return None
    if not isinstance(scanned, dict) or not scanned.get('ok'):
        return None
    for rec in scanned.get('records') or ():
        if not isinstance(rec, dict):
            continue
        obj_id = rec.get('objective')
        if not isinstance(obj_id, str) or not obj_id:
            continue
        proj_id = rec.get('analysts_project_id')
        folder_repo = f'folder-{proj_id}' if isinstance(proj_id, str) and proj_id else None
        is_open = ((folder_repo, obj_id) in open_folder_pairs) if folder_repo else (obj_id in open_folder_ids)
        if not is_open:
            continue
        try:
            if launch.analyst_plan_closed(rec):
                continue
        except Exception:
            return None
        if rec.get('studied_repo') and rec.get('task_slug'):
            labels.append(f"analyst {rec['studied_repo']}/{rec['task_slug']}")
    if not labels and isinstance(drain_binding, dict) and (drain_binding.get('count') or 0) > 0:
        return None
    return sorted(dict.fromkeys(labels))


RESTART_SUPPRESS_MAX_S = 20 * 60


def record_restart_progress(store, *, message_id, action='update', started_at=None,
                            pre_stop_seats=None, hermes_not_updated=False,
                            op_id=None, suppress_s: float = RESTART_SUPPRESS_MAX_S,
                            units=None, pre_boot_id: str | None = None,
                            pre_orca_invocation: str | None = None) -> dict:
    """Persist the live progress message id, pre-stop seats, and <=20m alert-wait end time (#1302 R2/R5)."""
    import om_admin_store as st
    started = float(started_at) if isinstance(started_at, (int, float)) else time.time()
    wait_s = min(max(0.0, float(suppress_s)), float(RESTART_SUPPRESS_MAX_S))
    boot_id = pre_boot_id
    if boot_id is None:
        with contextlib.suppress(OSError, ValueError):
            boot_id = st.boot_id()
    rec = {
        'message_id': message_id if type(message_id) is int and message_id > 0 else None,
        'action': str(action or 'update'),
        'started_at': started,
        'suppress_until': started + wait_s,
        'pre_stop_seats': [str(s) for s in pre_stop_seats] if isinstance(pre_stop_seats, (list, tuple)) else None,
        'hermes_not_updated': bool(hermes_not_updated),
        **({'op': str(op_id)} if isinstance(op_id, str) and op_id else {}),
        **({'units': [str(u) for u in units]} if isinstance(units, (list, tuple)) and units else {}),
        **({'pre_boot_id': str(boot_id)} if isinstance(boot_id, str) and boot_id else {}),
        **({'pre_orca_invocation': str(pre_orca_invocation)}
           if isinstance(pre_orca_invocation, str) and pre_orca_invocation else {}),
    }
    store.update_state(lambda state: state.__setitem__('restart_progress', rec))
    return rec


def _refresh_restart_progress(store, op_id: str | None, *, now: float | None = None,
                              before_invocation: str | None = None) -> None:
    """Refresh <=20m alert-wait window and record pre-stop Orca InvocationID on entering phase='restarting' (#1302 R5)."""
    if getattr(store, 'root', None) is None:
        return
    import om_admin_store as st
    at = float(now) if isinstance(now, (int, float)) and not isinstance(now, bool) else time.time()

    def _update(state):
        rp = state.get('restart_progress')
        if not isinstance(rp, dict) or rp.get('op') not in (None, op_id):
            return
        rp['restarting_at'] = at
        rp['suppress_until'] = at + float(RESTART_SUPPRESS_MAX_S)
        if isinstance(before_invocation, str) and before_invocation:
            rp['pre_orca_invocation'] = before_invocation

    with contextlib.suppress(OSError, ValueError, st.StoreError):
        store.update_state(_update)


def _china_hhmm(ts: float) -> str:
    """Show the deadline in the deployment time zone."""
    import datetime as dt
    from zoneinfo import ZoneInfo
    import om_core
    tz = ZoneInfo(getattr(om_core, 'TIME_ZONE', None) or om_core._DEPLOY['time_zone'])
    return dt.datetime.fromtimestamp(float(ts), tz).strftime('%H:%M')


def format_restart_progress(title: str, steps: list[str], *, back_by: str | None = None,
                            kind: str = 'reboot') -> str:
    """Format the silent in-place live progress message per card-texts-1302.md (#1302 R2)."""
    import html
    lines = [f'🔄 <b>{html.escape(title)}</b>', '']
    for step in steps:
        lines.append(html.escape(str(step)))
    if back_by:
        lines.append(f'⏳ Restarting, back by {html.escape(str(back_by))}')
        lines.append('')
        not_started = 'The machine did not start.' if kind == 'reboot' else 'Orca did not start.'
        lines.append(f'Nothing by then? {not_started}')
    return '\n'.join(lines)


def update_restart_progress(store, admin, *, message_id: int, title: str, steps: list[str],
                            back_by: str | None = None, kind: str = 'reboot') -> dict:
    """Edit the existing card/progress message in place without a sound."""
    text_html = format_restart_progress(title, steps, back_by=back_by, kind=kind)
    return admin.relay({'v': 1, 'op': 'notice.edit', 'message_id': message_id, 'text_html': text_html})


_UPDATE_RESTART_PROGRESS = update_restart_progress


def _emit_restart_progress(store, op_id: str | None, *, title: str, steps: list[str],
                           back_by_ts: float | None = None, kind: str = 'orca', admin=None) -> bool:
    """Best-effort live progress edit during an update/restart/reboot; a failing edit never stops the run."""
    if store is None or not hasattr(store, 'state'):
        return False
    try:
        st_cur = store.state()
        rp = st_cur.get('restart_progress')
        if not isinstance(rp, dict):
            return False
        if op_id is not None and rp.get('op') not in (None, op_id):
            return False
        mid = rp.get('message_id')
        if type(mid) is not int or mid <= 0:
            return False
        import om_admin as adm_mod
        import om_admin_store as st_mod
        if admin is None:
            on_live_store = getattr(store, 'root', None) == st_mod.ROOT
            relay_fn = adm_mod._relay_control
            default_relay = (
                getattr(relay_fn, '__module__', None) == 'om_admin'
                and getattr(relay_fn, '__name__', None) == '_relay_control'
            )
            if not on_live_store and update_restart_progress is _UPDATE_RESTART_PROGRESS and default_relay:
                # Never dial the live host Telegram relay socket from a non-production/test store.
                return False
            admin = adm_mod.Admin(store=store)
        restart_at = rp.get('restarting_at')
        if kind == 'reboot' and back_by_ts is None:
            # Estimate the return time without recording a dispatch before the last checks.
            restart_at = time.time()
            back_by_ts = restart_at + RESTART_SUPPRESS_MAX_S
        if (isinstance(back_by_ts, (int, float)) and not isinstance(back_by_ts, bool)
                and isinstance(restart_at, (int, float))
                and abs((back_by_ts - restart_at) - RESTART_SUPPRESS_MAX_S) <= 1.0
                and isinstance(last_m := st_cur.get('last_restart_minutes'), dict)
                and type(mins := last_m.get(rp.get('action'))) is int and mins > 0):
            back_by_ts = restart_at + min(20, max(5, 2 * mins)) * 60
        back_by = (_china_hhmm(back_by_ts)
                   if isinstance(back_by_ts, (int, float)) and not isinstance(back_by_ts, bool) else None)
        reply = update_restart_progress(
            store, admin, message_id=mid, title=title, steps=steps,
            back_by=back_by, kind=kind,
        )
        return isinstance(reply, dict) and reply.get('ok') is True
    except Exception:
        return False


def restart_card_facts(store, decision: dict, *, orca_version_path: pathlib.Path | None = None,
                       toolchain_path: pathlib.Path | None = None) -> dict:
    """Read-only real facts for an open update/restart/reboot confirm card (#1302).

    Returns only measured/observed values (installed & reviewed Orca versions, measured duration from a
    prior real run in store state) and never guesses minutes or makes network calls.
    """
    if not isinstance(decision, dict) or decision.get('type') != 'confirm':
        return {}
    cap = decision.get('capability')
    args = decision.get('args') if isinstance(decision.get('args'), dict) else {}
    action = args.get('action')
    if cap == 'dev.reboot':
        action_kind = 'reboot'
    elif cap == 'dev.orca.maintain' and action in ('update', 'restart'):
        action_kind = action
    elif cap == 'dev.system.maintain':
        action_kind = 'system'
    else:
        return {}
    facts: dict = {}
    if store is not None and hasattr(store, 'state'):
        with contextlib.suppress(Exception):
            last = store.state().get('last_restart_minutes')
            if isinstance(last, dict):
                mins = last.get(action_kind)
                if type(mins) is int and mins > 0:
                    facts['measured_minutes'] = mins
    if cap == 'dev.orca.maintain' and action == 'update':
        import om_admin_store as st_mod
        on_live_store = getattr(store, 'root', None) == st_mod.ROOT
        if orca_version_path is not None or on_live_store:
            with contextlib.suppress(Exception):
                import om_orca_update as u
                vpath = pathlib.Path(orca_version_path) if orca_version_path is not None else (u.ROOT / 'VERSION')
                if vpath.is_file():
                    facts['current_version'] = u.version(vpath.read_text().strip())
        if (args.get('target') or 'latest') == 'reviewed' and (toolchain_path is not None or on_live_store):
            with contextlib.suppress(Exception):
                import om_orca_update as u
                tpath = (pathlib.Path(toolchain_path) if toolchain_path is not None
                         else pathlib.Path(u.__file__).parents[1] / 'templates/toolchain.json')
                if tpath.is_file():
                    pins = json.loads(tpath.read_text())
                    if isinstance(pins, dict) and isinstance(pins.get('orca'), str):
                        facts['target_version'] = u.version(pins['orca'].strip())
    elif cap == 'dev.system.maintain' and isinstance(args.get('plan_digest'), str):
        with contextlib.suppress(Exception):
            import om_maintenance_inputs
            ups = (om_maintenance_inputs.load_plan(args['plan_digest'])['plan'] or {}).get('upgrades')
            if isinstance(ups, list):
                if ups: facts['packages'] = len(ups)
                if any(str(u).split(' ', 1)[0] in ('linux', 'linux-lts', 'linux-zen', 'linux-hardened') for u in ups): facts['new_kernel'] = True
    return facts


def _agent_child_pty_sessions(alive, sudo_links, fg_agents, fg_agent_sids) -> set[int]:
    """Child tool PTY sessions spawned directly by a verified live foreground agent (e.g. agy/codex shell tools).

    Excludes any session that itself hosts a foreground agent, requires an intact ancestor chain in the
    parent session up to a live root TTY session (directly or via verified sudo_links), and never attributes
    unlisted panes or daemonized terminal multiplexers.
    """
    child_sids: set[int] = set()
    tty_sessions = {row.session for row in alive.values() if row.tty}
    for sid in sorted(tty_sessions):
        if sid in sudo_links or sid in fg_agent_sids:
            continue
        leader = alive.get(sid)
        if leader is None or leader.session != sid or not leader.tty:
            continue
        parent_pid = leader.parent
        if parent_pid not in fg_agents:
            continue
        parent = alive.get(parent_pid)
        if (parent is None or not parent.tty or parent.tty == leader.tty
                or parent.session == sid or parent.start > leader.start
                or not _in_session_tree(parent_pid, parent.session, alive)):
            continue
        cur = parent.session
        seen = set()
        while cur in sudo_links:
            if cur in seen:
                cur = None
                break
            seen.add(cur)
            cur = sudo_links[cur][1]
        if cur is not None and cur in alive and alive[cur].session == cur and alive[cur].tty:
            child_sids.add(sid)
    return child_sids


def _tty_session_details(alive, tty_sessions, proc) -> dict[int, dict]:
    """Representative pid, command name (never argv), and folder for each live TTY session."""
    members_by_sid: dict[int, list[tuple[int, _Row]]] = collections.defaultdict(list)
    for pid, row in alive.items():
        if row.tty and row.session in tty_sessions:
            members_by_sid[row.session].append((pid, row))
    details = {}
    for sid in sorted(tty_sessions):
        if sid in alive and alive[sid].session == sid and alive[sid].tty:
            rep_pid, rep_row = sid, alive[sid]
        else:
            members = members_by_sid.get(sid)
            if not members:
                continue
            rep_pid, rep_row = min(members, key=lambda item: (item[1].start, item[0]))
        try:
            folder = _clean(os.readlink(pathlib.Path(proc) / str(rep_pid) / 'cwd'), 120) or None
        except OSError:
            folder = None
        details[sid] = {
            'pid': rep_pid,
            'comm': _clean(rep_row.comm, 32) or 'unknown',
            'cwd': folder,
        }
    return details


def _unattributed_tty_summary(cg, awake, pty_roots, read, runtime, *, limit=5) -> str:
    """Name up to `limit` unattributed TTY sessions (pid, comm, folder) without weakening the refusal."""
    from om_orca_restart import _diagnostic_pty_roots

    leaders = cg.get('tty_leaders')
    if not isinstance(leaders, (set, list, tuple)) or not leaders:
        return ''
    known_pids: set[int] = set()
    if pty_roots is not None:
        known_pids = set(pty_roots.values())
    elif awake:
        targets = {row['handle']: row for row in awake
                   if all(isinstance(row.get(k), str) and row[k] for k in ('tabId', 'leafId', 'worktreeId', 'ptyId'))}
        if targets:
            try:
                named = read('diagnostics', 'memory', '--environment', 'local')
                if isinstance(named, dict) and named.get('ok'):
                    known_pids = set(_diagnostic_pty_roots(targets, named, runtime).values())
            except Exception:
                known_pids = set()
    if awake and not known_pids:
        return ''
    unattributed = sorted(sid for sid in leaders if sid not in known_pids)
    if not unattributed:
        return ''
    details = cg.get('tty_session_details') if isinstance(cg.get('tty_session_details'), dict) else {}
    items = []
    for sid in unattributed[:limit]:
        info = details.get(sid)
        if isinstance(info, dict):
            pid = info.get('pid', sid)
            comm = _clean(info.get('comm'), 32) or 'unknown'
            cwd = _clean(info.get('cwd'), 120) if info.get('cwd') else None
            items.append(f'{pid} {comm} ({cwd})' if cwd else f'{pid} {comm} (folder unknown)')
        else:
            items.append(f'pid {sid}')
    extra = len(unattributed) - len(items)
    if extra > 0:
        items.append(f'and {extra} more')
    return ' Unattributed: ' + '; '.join(items) + '.'


def _cgroup_session_census(control_group, proc=pathlib.Path('/proc')) -> dict | None:
    """Service-side cgroup process/session census for exact DRAINED reconciliation.

    Returns {'processes': {pid: start}, 'tty_sessions': int, 'tty_leaders': set of session ids,
    'tty_session_details': {sid: {'pid', 'comm', 'cwd'}}, 'fg_agents': int,
    'detached_agents': list[str]} or None if unreadable/incomplete.
    """
    import om_orca_window
    if not control_group:
        return None
    cgroup = pathlib.Path('/sys/fs/cgroup') / str(control_group).lstrip('/')
    if not (cgroup / 'cgroup.procs').is_file():
        return None
    try:
        pids = om_orca_window.cgroup_tree(cgroup, missing_ok=False)
    except om_orca_window.Unknown:
        return None
    rows = {}
    processes = {}
    for pid in sorted(pids):
        try:
            st_text = om_orca_window.proc_stat(pid, proc)
            if st_text is None:
                continue
            row = _parse(st_text)
            rows[pid] = row
            processes[str(pid)] = row.start
        except (ValueError, IndexError):
            return None
    sudo_links = _sudo_pty_links(rows, proc)
    alive = {pid: row for pid, row in rows.items() if row.state not in ('Z', 'X', 'x')}
    direct_agents = AGENTS - {'node'}
    is_agent_pids = {
        pid for pid, row in alive.items()
        if (row.comm in direct_agents or _claude_binary(pid, proc)
            or (row.comm in (NODE_MAIN_THREAD, 'node') and _node_agent(pid, proc)))
        and not _claude_search(pid, proc)
    }
    fg_leaders: set[int] = set()
    fg_providers: set[int] = set()
    for pid, row in alive.items():
        if not row.tty or row.pgrp != row.tpgid:
            continue
        if pid == row.pgrp and (pid in is_agent_pids or _agent_leader(pid, row, rows, proc)):
            fg_leaders.add(pid)
        elif (pid in is_agent_pids and row.parent == row.pgrp
              and _coordinator_launcher(row.pgrp, rows, proc)
              and _provider(pid, row, row.pgrp, proc)):
            fg_providers.add(pid)
    fg_agent_pids = fg_leaders | fg_providers
    fg_agent_sids = {alive[pid].session for pid in fg_agent_pids}
    child_pty_sids = _agent_child_pty_sessions(alive, sudo_links, fg_agent_pids, fg_agent_sids)
    tty_sessions = set()
    fg_agents = 0
    detached_agents = []
    for pid, row in alive.items():
        is_agent = pid in is_agent_pids
        if row.tty:
            if row.session not in sudo_links and row.session not in child_pty_sids:
                tty_sessions.add(row.session)
            if row.pgrp == row.tpgid:
                if pid in fg_leaders:
                    fg_agents += 1
                elif is_agent and pid not in fg_providers:
                    detached_agents.append(_clean(row.comm, 32) + ':' + str(pid))
                continue
        if is_agent:
            detached_agents.append(_clean(row.comm, 32) + ':' + str(pid))
    return {
        'processes': processes,
        'tty_sessions': len(tty_sessions),
        'tty_leaders': tty_sessions,
        'tty_session_details': _tty_session_details(alive, tty_sessions, proc),
        'fg_agents': fg_agents,
        'detached_agents': detached_agents,
    }


def drain_census(read=None, *, store=None, down=None, include_snapshot=False, include_endpoints=False,
                 settle_s=CENSUS_SETTLE_S, settle_poll_s=CENSUS_SETTLE_POLL_S,
                 sleep=time.sleep, clock=time.monotonic, on_settled=None) -> dict:
    """Exact stable census of every live Orca session that a DRAINED stop ends.

    Runs blocking auxiliary reads (Pod starts, active workers, automations) BEFORE the
    terminal list and cgroup reconciliation so the live terminal/process snapshot is captured
    last under one stable systemd invocation and one Orca runtimeId. Fails closed
    (DrainCensusError) on any unreadable, partial, truncated, uncounted, non-local, malformed,
    orphaned, or unattributed cgroup session (including background Claude sessions). A sleeping tab
    (Orca has no terminal or process for it) is listed by name as sleeping. Then the process Orca names for each
    awake tab must be exactly the TTY sessions of its cgroup, so a terminal session left on a sleeping tab refuses,
    also when an awake tab lost its own and the totals match (#1297).
    """
    import om_admin_store as st
    from om_admin_fam_pod import inventory_handles, is_processless_disconnected_terminal
    from om_decisions import SLEEPING_TAB
    from om_orca_restart import _diagnostic_pty_roots
    import om_orca_window

    if store is not None:
        risk = pod_starts(store)
        if risk['unknown']:
            raise DrainCensusError('OS startup records unreadable: ' + '; '.join(risk['unknown'][:2]))
        if risk['busy']:
            raise DrainCensusError('A Pod objective is still starting: ' + '; '.join(risk['busy'][:2]))

    if down is None:
        try:
            down = not_running()
        except ValueError as error:
            raise DrainCensusError('Orca unit/process state unverified: ' + str(error)) from None
    if down:
        base = {
            'down': True, 'runtime': None, 'count': 0, 'names': [], 'rows': [],
            'digest': st.digest({'down': True, 'runtime': None, 'invocation': None, 'sessions': []}),
        }
        if include_snapshot:
            base.update(invocation=None, control_group=None, processes={}, live_handles=[])
        return base

    read = read or broker_reader()

    def _read_auxiliary(*, check_starts=False):
        if check_starts and store is not None:
            risk = pod_starts(store)
            if risk['unknown']:
                raise DrainCensusError('OS startup records unreadable: ' + '; '.join(risk['unknown'][:2]))
            if risk['busy']:
                raise DrainCensusError('A Pod objective is still starting: ' + '; '.join(risk['busy'][:2]))
        # Blocking auxiliary reads run BEFORE the final terminal + cgroup snapshot.
        runtimes: set[str] = set()
        workers, why = _pages(read, ('orchestration', 'worker-list', '--terminal-state', 'active'), 'workers',
                              runtimes=runtimes)
        if workers is None:
            raise DrainCensusError('Orca workers unavailable: ' + _clean(why, 160))
        if any(not w.get('agentTerminalHandle') for w in workers):
            raise DrainCensusError('Active Orca worker identity unavailable.')
        # A worker killed by an earlier stop stays active in Orca without a tab, so only one Orca calls live counts.
        work_set = {w['agentTerminalHandle'] for w in workers
                    if ((w.get('projection') or {}).get('liveness') or {}).get('verdict') == 'live'}

        autos = read('automations', 'list')
        auto_rows = (autos.get('result') or {}).get('automations') if isinstance(autos, dict) and isinstance(autos.get('result'), dict) else None
        if (not isinstance(autos, dict) or not autos.get('ok') or not isinstance(auto_rows, list)
                or autos['result'].get('truncated') or not _counted(autos['result'], len(auto_rows))
                or not all(_automation_row(a) for a in auto_rows)
                or len({str(a['id']) for a in auto_rows}) != len(auto_rows)):
            raise DrainCensusError('Orca automations list unavailable or partial.')
        auto_rt = ((autos.get('_meta') or {}).get('runtimeId')) if isinstance(autos.get('_meta'), dict) else None
        if om_orca_window._text(auto_rt):
            runtimes.add(auto_rt)
        return work_set, runtimes

    working, seen_runtimes = _read_auxiliary()

    def _take_snapshot():
        # Pin ONE systemd invocation across the final terminal list and cgroup process census.
        svc_before = _service()
        if (svc_before.get('ActiveState') != 'active'
                or not svc_before.get('InvocationID')
                or not str(svc_before.get('MainPID', '')).isdecimal()
                or int(svc_before['MainPID']) <= 1
                or not svc_before.get('ControlGroup')):
            raise DrainCensusError('Orca systemd invocation state is incomplete or not active.')

        reply = read('terminal', 'list', '--limit', '1000')
        if not isinstance(reply, dict) or not reply.get('ok') or not isinstance(reply.get('result'), dict):
            msg = str((reply or {}).get('message') or (reply or {}).get('code') or 'no answer')
            raise DrainCensusError('Orca terminal list unavailable: ' + _clean(msg, 160))
        rt = ((reply.get('_meta') or {}).get('runtimeId')) if isinstance(reply.get('_meta'), dict) else None
        if not om_orca_window._text(rt):
            raise DrainCensusError('Orca listed its terminals without a runtime identity.')
        if seen_runtimes and seen_runtimes != {rt}:
            raise DrainCensusError('Orca runtime identity changed across census reads.')
        result = reply['result']
        try:
            term_handles = inventory_handles(result)
        except (ValueError, TypeError, AttributeError) as error:
            raise DrainCensusError('Orca returned an incomplete or non-local terminal inventory: ' + _clean(str(error), 140)) from None
        term_rows = result['terminals']
        if len(term_handles) != len(term_rows) or len(term_rows) > 1000:
            raise DrainCensusError('Orca returned duplicate or oversized terminal entries.')
        for row in term_rows:
            if (not om_orca_window.HANDLE.fullmatch(row['handle'])
                    or type(row.get('connected')) is not bool
                    or type(row.get('orphaned', False)) is not bool):
                raise DrainCensusError('Orca returned a malformed terminal entry.')
            if row.get('orphaned', False) is True or (
                    row.get('connected') is not True and not is_processless_disconnected_terminal(row)):
                raise DrainCensusError('Orca reports a disconnected or orphaned terminal that cannot be attributed safely: '
                                       + str(row['handle']) + '. Open or close that tab, then ask for a new card.')
        roots = None
        if any(row['connected'] is not True for row in term_rows):
            targets = {row['handle']: row for row in term_rows if row['connected'] is True
                       and all(isinstance(row.get(k), str) and row[k] for k in ('tabId', 'leafId', 'worktreeId', 'ptyId'))}
            named = read('diagnostics', 'memory', '--environment', 'local')
            if not isinstance(named, dict) or not named.get('ok'):
                raise DrainCensusError('Orca could not name the processes of its awake tabs. Ask for a new card.')
            roots = _diagnostic_pty_roots(targets, named, rt)

        census = _cgroup_session_census(svc_before['ControlGroup'])
        if census is None or str(svc_before['MainPID']) not in census['processes']:
            raise DrainCensusError('Orca service cgroup process census could not be verified.')

        svc_after = _service()
        if any(svc_after.get(k) != svc_before.get(k) for k in ('ActiveState', 'InvocationID', 'MainPID', 'ControlGroup')):
            raise DrainCensusError('Orca systemd invocation changed during the session census.')
        return svc_before, rt, term_handles, term_rows, census, roots

    service_before, runtime, handles, terminals, cg, pty_roots = _take_snapshot()
    if cg['detached_agents'] and settle_s > 0:
        # Short-lived Orca/CLI probes (e.g. model/ACP discovery, agy usage) exit within seconds;
        # wait briefly for them to clear and re-pin a fresh clean snapshot, while persistent
        # detached agent sessions still refuse once the settle window expires.
        budget = pre_stop_budget()
        deadline = clock() + float(settle_s)
        poll = max(0.05, float(settle_poll_s))
        max_polls = max(1, int(float(settle_s) / poll) + 2)
        for _ in range(max_polls):
            if not cg['detached_agents']:
                break
            left = deadline - clock()
            if budget is not None:
                left = min(left, budget.remaining())
            if left <= 0:
                break
            sleep(min(poll, left))
            if budget is not None:
                budget.remaining()
            cg_now = _cgroup_session_census(service_before['ControlGroup'])
            if cg_now is None or str(service_before['MainPID']) not in cg_now['processes']:
                raise DrainCensusError('Orca service cgroup process census could not be verified.')
            if not cg_now['detached_agents']:
                if clock() > deadline:
                    break
                if budget is not None:
                    budget.remaining()
                if on_settled is not None:
                    on_settled()
                working, seen_runtimes = _read_auxiliary(check_starts=True)
                service_before, runtime, handles, terminals, cg, pty_roots = _take_snapshot()
                if not cg['detached_agents']:
                    break
            else:
                cg = cg_now

    awake = [t for t in terminals if t['connected'] is True]
    live_handles = sorted(t['handle'] for t in awake)
    if working - set(live_handles):
        raise DrainCensusError('An active Orca worker has no observed live terminal.')
    if cg['detached_agents']:
        raise DrainCensusError('Unattributed background agent session(s) in Orca cgroup cannot be listed on the card: '
                               + ', '.join(cg['detached_agents'][:3]))
    if cg['tty_sessions'] > len(awake):
        detail = _unattributed_tty_summary(cg, awake, pty_roots, read, runtime)
        raise DrainCensusError('Orca cgroup holds more active terminal sessions (' + str(cg['tty_sessions'])
                               + ') than Orca listed (' + str(len(awake)) + ').' + detail)
    if cg['tty_sessions'] < len(awake):
        raise DrainCensusError('Orca listed terminals without a complete cgroup TTY census.')
    if pty_roots is not None and (len(pty_roots) != len(awake) or set(pty_roots.values()) != cg['tty_leaders']):
        raise DrainCensusError('Orca\'s awake tabs could not be matched to its terminal sessions: a sleeping tab may '
                               'still run something, or an awake tab lost its process. Check them, then ask for a new card.')
    agent_terminals = sum(1 for t in awake if str(t.get('agentIdentity') or '').strip())
    if cg['fg_agents'] != agent_terminals:
        raise DrainCensusError('Orca foreground agent groups do not match its listed agent terminals.')

    invocation, sessions, names, rows, conv_by_handle = str(service_before['InvocationID']), [], [], [], {}
    agent_awake = {str(t['handle']): t for t in awake if str(t.get('agentIdentity') or '').strip()
                   and all(isinstance(t.get(k), str) and t[k] for k in ('tabId', 'leafId', 'worktreePath'))}
    if agent_awake and cg.get('processes'):
        with contextlib.suppress(Exception):
            import om_orca_restart as orca_restart
            conv_by_handle = {str(p['terminal']['handle']): str(p['session']) for p in orca_restart._providers(agent_awake, cg['processes'], pty_roots=pty_roots)
                              if p.get('session') and isinstance(p.get('terminal'), dict) and p['terminal'].get('handle')}
    for t in sorted(terminals, key=lambda row: str(row['handle'])):
        handle, asleep = str(t['handle']), t['connected'] is not True
        label = (SLEEPING_TAB if asleep else '') + _name(t)
        inc = str(t.get('incarnationId') or '').strip() or None if not asleep else None
        if not asleep and not inc:
            raise DrainCensusError(f'Orca listed awake terminal {handle} without incarnationId.')
        agent, wt = str(t.get('agentIdentity') or '').strip() or None, str(t.get('worktreePath') or '').strip() or None
        sessions.append({'handle': handle, 'incarnation': inc, 'label': label, 'agent': agent, 'worktree': wt,
                         'host': str(t.get('executionHostId') or '').strip() or None,
                         'tab': str(t.get('tabId') or '').strip() or None, 'leaf': str(t.get('leafId') or '').strip() or None})
        rows.append({'handle': handle, 'incarnation': inc, 'agent': agent, 'worktree': wt,
                     'conversation': conv_by_handle.get(handle), 'sleeping': asleep})
        names.append(label)

    digest = st.digest({'down': False, 'runtime': runtime, 'invocation': invocation, 'sessions': sessions})
    out = {'down': False, 'runtime': runtime, 'count': len(sessions), 'names': names, 'rows': rows, 'digest': digest}
    if include_endpoints:
        # Pre-card comparison only. Never add terminal metadata to the sealed session rows.
        out['endpoints'] = {t['handle']: card_endpoint(t) for t in awake}
    if include_snapshot:
        out.update(invocation=invocation, control_group=service_before['ControlGroup'],
                   processes=cg['processes'], live_handles=live_handles)
    return out


# ---------- reading Orca ----------

def parse(rc, out, err, *, orchestration=False) -> dict:
    """Orca's JSON envelope as {'ok', 'result'[, '_meta']} or {'ok': False, 'code', 'message'}; no envelope at
    all is an outage: Orca did not answer. A successful orchestration answer must carry its request id and
    runtime, or it is orca_contract (#358); a valid runtime id is kept as `_meta`."""
    import om_core as c
    try:
        value = json.loads(out.decode(errors='replace') if isinstance(out, bytes) else out) if out and out.strip() else None
    except (ValueError, RecursionError):
        value = None
    if isinstance(value, dict) and value.get('ok') is True and isinstance(value.get('result'), dict):
        problem = c.orca_envelope_problem(value) if orchestration else None
        if problem:
            return {'ok': False, 'code': 'orca_contract', 'message': problem}
        metadata = value.get('_meta')
        runtime = metadata.get('runtimeId') if isinstance(metadata, dict) else None
        return {'ok': True, 'result': value['result'],
                **({'_meta': {'runtimeId': runtime}} if isinstance(runtime, str)
                   and c.ORCA_RUNTIME_ID.fullmatch(runtime) else {})}
    if isinstance(value, dict) and value.get('ok') is False and isinstance(value.get('error'), dict):
        return {'ok': False, 'code': _clean(value['error'].get('code') or 'runtime_error', 64),
                'message': _clean(value['error'].get('message'))}
    tail = (err.decode(errors='replace') if isinstance(err, bytes) else str(err or '')).strip()[-160:]
    return {'ok': False, 'code': 'orca_unavailable',
            'message': 'Orca did not answer (exit ' + str(rc) + ')' + (': ' + _clean(tail) if tail else '')}


def _clean(value, limit=200) -> str:
    from om_redact import sanitize
    text = ''.join(ch if ch.isprintable() else ' ' for ch in str('' if value is None else value))
    return sanitize(text)[0].strip()[:limit]


def owner_reader(timeout=90):
    """Inside a root operation unit: orca-ide as the owner, confined like a worker (as_owner)."""
    import om_core as c

    def run(argv):
        p = subprocess.run(c.as_owner(argv), capture_output=True, timeout=probe_timeout(timeout),
                           stdin=subprocess.DEVNULL)
        return p.returncode, p.stdout, p.stderr

    def read(*words):
        try:
            return parse(*c.orca_run(run, ORCA, words),  # orchestration: the full record (#358)
                         orchestration=words[:1] == ('orchestration',))
        except (OSError, subprocess.TimeoutExpired) as e:
            return {'ok': False, 'code': 'orca_unavailable', 'message': type(e).__name__}
    return read


def broker_reader(timeout=90):
    """Inside the confined Hermes broker (planners): a transient owner-confined unit, never as_owner."""
    import om_core as c
    import om_hermes_broker as hb

    def read(*words):
        try:
            return parse(*c.orca_run(lambda argv: hb.owner_unit(argv, hb.observe_props(), timeout=timeout,
                                                                kind='observe'), ORCA, words),  # #358
                         orchestration=words[:1] == ('orchestration',))
        except (OSError, subprocess.TimeoutExpired) as e:
            return {'ok': False, 'code': 'orca_unavailable', 'message': type(e).__name__}
    return read


def _pages(read, words, key, *, limit=PAGE, pages=MAX_PAGES, runtimes=None) -> tuple[list | None, str | None]:
    """Every page of a cursor listing; (None, why) when any page cannot be read or the cursor repeats."""
    items, cursor, seen = [], None, set()
    for _ in range(pages):
        reply = read(*words, '--limit', str(limit), *(('--cursor', cursor) if cursor else ()))
        if not reply.get('ok'):
            return None, str(reply.get('message') or reply.get('code'))
        if runtimes is not None:
            rt = ((reply.get('_meta') or {}).get('runtimeId')) if isinstance(reply.get('_meta'), dict) else None
            if isinstance(rt, str) and rt:
                runtimes.add(rt)
        result = reply['result']
        import om_core as c
        # #358: a worker listing proves completeness only with its own cursor and row records.
        problem = (c.orca_worker_page_problem(result, len(items)) if words[:2] == ('orchestration', 'worker-list')
                   else None)
        if problem:
            return None, problem
        metadata, scope = result.get('page') or {}, result.get('hostScope') or {}
        if not isinstance(metadata, dict) or not isinstance(scope, dict) or scope.get('omittedHostIds'):
            return None, 'Orca returned a partial ' + key + ' inventory'
        if words[:2] == ('orchestration', 'worker-list'):
            selection = result.get('scope')
            if not isinstance(selection, dict) or selection.get('source') != 'all':
                return None, 'active worker inventory does not cover all Runs in this owner observation context'
        page = result.get(key)
        if not isinstance(page, list):
            return None, 'Orca answered without ' + key
        if (any(not isinstance(x, dict) for x in page) or result.get('truncated')
                or ((result.get('page') or {}).get('hasMore') and not
                    (result.get('nextCursor') or (result.get('page') or {}).get('nextCursor')))):
            return None, 'Orca returned a partial ' + key + ' inventory'
        items += page
        cursor = result.get('nextCursor') or (result.get('page') or {}).get('nextCursor')
        if not cursor:
            return items, None
        if cursor in seen:
            return None, 'Orca repeated a page cursor'
        seen.add(cursor)
    return None, 'more than ' + str(limit * pages) + ' ' + key


def _name(t) -> str:
    title = _clean(re.sub(r'^[^\w]+', '', str(t.get('title') or '')), 60) or 'untitled'
    where = pathlib.PurePath(str(t.get('worktreePath') or '')).name or '?'
    agent = str(t.get('agentIdentity') or '').strip()
    return (agent.capitalize() + ' in ' if agent else 'a shell in ') + where + ' (' + title + ')'


def orca_cgroup() -> pathlib.Path | None:
    import om_core as c
    rc, out = c.capture(['systemctl', 'show', 'orca-serve.service', '-p', 'ControlGroup', '--value'])
    return pathlib.Path('/sys/fs/cgroup') / out.strip().lstrip('/') if rc == 0 and out.strip() else None


def foreground_jobs(cgroup=None, proc=pathlib.Path('/proc'), *, sessions=None) -> dict | None:
    """What runs in the foreground of the terminals in Orca's service (root only: the host PID view), as
    {'jobs': [...], 'agents': n}: a terminal's own shell at its prompt is the session leader in the
    foreground, so any other foreground process group is a running job (a script run by bash too). Agent
    CLIs are counted, not named: Orca judges an agent terminal's turn itself, and agent-like processes
    beyond the number of agent terminals are jobs in plain shells. None when it cannot be read."""
    import om_orca_window
    cgroup = cgroup or orca_cgroup()
    if cgroup is None or not (cgroup / 'cgroup.procs').is_file():
        return None
    try:
        pids = om_orca_window.cgroup_tree(cgroup, missing_ok=False)
    except om_orca_window.Unknown:
        return None                      # an incomplete census is unknown: BUSY at the gate, never idle
    rows = {}
    for pid in sorted(pids):
        try:
            stat = om_orca_window.proc_stat(pid, proc)
            if stat is None:
                continue                 # a process that ended while we looked: positively gone
            rows[pid] = _parse(stat)
        except (ValueError, IndexError):
            return None                  # unreadable or malformed: unknown, never a process that ended
    sudo_links = _sudo_pty_links(rows, proc)
    alive = {pid: row for pid, row in rows.items() if row.state not in ('Z', 'X', 'x')}
    pgrp_counts = collections.Counter(row.pgrp for row in alive.values())
    sudo_relays = set()
    for child_sid, (outer_pid, _parent_sid) in sudo_links.items():
        if pgrp_counts[outer_pid] != 1:
            continue
        child_row = alive[child_sid]
        monitor = _fresh(child_sid, proc)
        if (monitor is None or monitor.state in ('Z', 'X', 'x') or monitor.comm != child_row.comm
                or monitor.start != child_row.start or monitor.parent != child_row.parent
                or monitor.session != child_sid or monitor.tty != child_row.tty
                or monitor.pgrp != child_row.pgrp or monitor.tpgid != child_row.tpgid):
            continue
        fg_pid = monitor.tpgid
        fg_row = alive.get(fg_pid)
        if (fg_row is None or fg_row.session != child_sid or fg_row.tty != child_row.tty
                or fg_pid != fg_row.pgrp or fg_row.tpgid != fg_pid):
            continue
        live_fg = monitor if fg_pid == child_sid else _fresh(fg_pid, proc)
        if (live_fg is None or live_fg.state in ('Z', 'X', 'x')
                or live_fg.comm != fg_row.comm
                or live_fg.session != child_sid or live_fg.tty != child_row.tty
                or live_fg.pgrp != fg_pid or live_fg.tpgid != fg_pid
                or live_fg.start != fg_row.start):
            continue
        sudo_relays.add(outer_pid)
    jobs, agents = [], 0
    # Keep the same foreground classification for status and the stop gate. Only
    # status asks for the matching outer session of each observed job and agent.
    def record_session(sid, kind):
        if sessions is not None:
            while sid in sudo_links:
                sid = sudo_links[sid][1]
            sessions[kind].append(sid)

    def record_job(sid, name):
        jobs.append(name)
        record_session(sid, 'jobs')

    fg_groups = collections.defaultdict(list)
    for pid, row in alive.items():
        if not row.tty or row.tpgid <= 0 or row.pgrp != row.tpgid:
            continue                     # not a live member of a terminal's foreground process group
        fg_groups[(row.session, row.tty, row.pgrp)].append((pid, row))
    ordered_groups = sorted(fg_groups.items(), key=lambda item: min(pid for pid, _ in item[1]))
    for (session, _tty, pgrp), members in ordered_groups:
        if pgrp in sudo_relays:
            continue                     # outer sudo relaying a verified use_pty session inspected here
        members.sort(key=lambda item: item[0])
        leader = alive.get(pgrp)
        if pgrp == session and leader is not None and leader.comm in SHELLS:
            others = [(pid, row) for pid, row in members if pid != session]
            if not others:
                if _lone_shell_is_idle_prompt(session, leader, proc):
                    continue             # lone sleeping interactive session-leader shell with readable interactive argv
            else:
                if not _lone_shell_is_idle_prompt(session, leader, proc):
                    record_job(session, _clean(leader.comm, 32) + ' (a script)')
                # a10.3: a same-group `set +m` child sharing the session-leader shell's foreground pgrp is
                # always a foreground job (never counted solely as `agents` where an unrelated agent terminal
                # could cancel it out).
                rep = others[0][1]
                record_job(session, _clean(rep.comm, 32) + (' (a script)' if rep.comm in SHELLS else ''))
                continue
        if leader is not None:
            if leader.comm in AGENTS or _agent_leader(pgrp, leader, rows, proc):
                agents += 1
                record_session(session, 'agents')
                # Keep unrelated non-agent pipeline siblings (not descendants of the agent leader) visible.
                siblings = [
                    (pid, row) for pid, row in members
                    if pid != pgrp and not _is_descendant_of(pid, pgrp, alive)
                    and not (row.comm in AGENTS or _agent_leader(pid, row, rows, proc))
                ]
                if siblings:
                    rep = siblings[0][1]
                    record_job(session, _clean(rep.comm, 32) + (' (a script)' if rep.comm in SHELLS else ''))
            else:
                record_job(session, _clean(leader.comm, 32) + (' (a script)' if leader.comm in SHELLS else ''))
        else:
            agent_members, non_agent_members = [], []
            for pid, row in members:
                if row.comm in AGENTS or _agent_leader(pid, row, rows, proc):
                    agent_members.append((pid, row))
                else:
                    non_agent_members.append((pid, row))
            if agent_members:
                agents += 1
                record_session(session, 'agents')
            if non_agent_members:
                rep = non_agent_members[0][1]
                record_job(session, _clean(rep.comm, 32) + (' (a script)' if rep.comm in SHELLS else ''))
    return {'jobs': jobs, 'agents': agents}


def _is_descendant_of(pid: int, ancestor_pid: int, alive: dict) -> bool:
    cur = pid
    seen = set()
    while cur in alive and cur not in seen:
        seen.add(cur)
        parent = alive[cur].parent
        if parent == ancestor_pid:
            return True
        if parent <= 1 or parent == cur:
            return False
        cur = parent
    return False


_IDLE_SHELL_LONG_OPTS = frozenset({
    '--login', '--norc', '--noprofile', '--noediting',
    '--no-rcs', '--norcs', '--no-globalrcs', '--noglobalrcs', '--interactive',
})
_IDLE_SHELL_SHORT_FLAGS = frozenset({'i', 'l', 'f'})


def _shell_cmdline_is_script(pid: int, proc) -> bool:
    """True unless a shell's /proc/PID/cmdline contains only standard zero-operand interactive startup flags.

    Fail-closed allowlist: any command flag (`-c`, `+c`), stdin-script flag (`-s`, `--stdin`), option-taking
    flag (`-o`, `-O`, `+o`, `+O`), end-of-options/negated flag (`+i`, `-b`, `--`), positional script path,
    unknown option, or unreadable/empty cmdline returns True (busy).
    """
    pdir = pathlib.Path(proc) / str(pid)
    real_proc = pathlib.Path(proc) == pathlib.Path('/proc')
    argv = _argv(pid, proc)
    if not argv:
        if not real_proc and not (pdir / 'cmdline').exists():
            return False                 # synthetic fixture without cmdline file
        return True                      # unreadable or empty cmdline fails closed (treat as busy)
    # /proc/PID/cmdline is NUL-terminated; strip only the single trailing terminator.
    if argv[-1] == b'':
        argv = argv[:-1]
    if not argv:
        return True                      # empty cmdline fails closed
    for raw in argv[1:]:
        tok = raw.decode('utf-8', 'replace')
        if tok in _IDLE_SHELL_LONG_OPTS:
            continue
        if tok.startswith('-') and not tok.startswith('--') and len(tok) > 1 and set(tok[1:]) <= _IDLE_SHELL_SHORT_FLAGS:
            continue
        return True                      # any other flag, operand, or positional script path fails closed (busy)
    return False


def _lone_shell_is_idle_prompt(pid: int, row, proc) -> bool:
    """True only when a lone session-leader shell is sleeping (`S`) with a readable interactive startup argv.

    Uses only `/proc/PID/stat` and `/proc/PID/cmdline` (never `wchan` or `fd/*`) so confined admission
    units (`CapabilityBoundingSet=CAP_DAC_READ_SEARCH`, no `CAP_SYS_PTRACE`) see the same result on
    owner shells. Any non-sleeping state (`R`, `D`, `T`, etc.), non-allowlisted argv, or unreadable/empty
    cmdline fails closed (busy).
    """
    return row.state == 'S' and not _shell_cmdline_is_script(pid, proc)


def _sudo_binary() -> str:
    return '/usr/bin/sudo'


def _proc_euid(pid, proc) -> int | None:
    """Effective UID from /proc/PID/status (readable without CAP_SYS_PTRACE)."""
    try:
        text = (pathlib.Path(proc) / str(pid) / 'status').read_bytes().decode('utf-8', 'replace')
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith('Uid:'):
            parts = line.split()
            if len(parts) != 5 or parts[0] != 'Uid:':
                return None
            try:
                return int(parts[2])
            except ValueError:
                return None
    return None


def _sudo_process(pid, row, proc) -> bool:
    """True when pid is a live root sudo process matching its census row.

    Whenever /proc/PID/exe is readable, exact executable identity is proved against the
    installed sudo binary (or its '(deleted)' upgrade path). Inside confined root admission
    units (CapabilityBoundingSet=CAP_DAC_READ_SEARCH, no CAP_SYS_PTRACE), /proc/PID/exe on
    a non-dumpable setuid-root sudo process returns EACCES; that branch falls back to
    inferred root-sudo identity from euid==0 (/proc/PID/status), comm=='sudo', argv[0]
    basename=='sudo', unchanged /proc/PID/stat before and after, and the caller's use_pty
    topology. No unprivileged path can fake euid==0, though another root-owned non-dumpable
    executable matching those visible names and topology whose /proc/PID/exe also returns
    EACCES would pass.
    """
    if row.state in ('Z', 'X', 'x') or row.comm != 'sudo':
        return False

    def same(now):
        return (now is not None and now.state not in ('Z', 'X', 'x') and now.comm == 'sudo'
                and now.start == row.start and now.parent == row.parent
                and now.session == row.session and now.tty == row.tty
                and now.pgrp == row.pgrp and now.tpgid == row.tpgid)

    if not same(_fresh(pid, proc)):
        return False
    if _proc_euid(pid, proc) != 0:
        return False
    argv = _argv(pid, proc)
    if not argv or not argv[0]:
        return False
    if pathlib.PurePosixPath(argv[0].decode('utf-8', 'replace')).name != 'sudo':
        return False
    sudo_bin = _sudo_binary()
    try:
        expected = os.stat(sudo_bin)
        real_sudo = os.path.realpath(sudo_bin)
    except (OSError, ValueError):
        return False
    exe_path = pathlib.Path(proc) / str(pid) / 'exe'
    try:
        actual = exe_path.stat()
    except PermissionError as exc:
        if exc.errno != errno.EACCES:
            return False
        # Inferred root-sudo identity under confinement (CAP_DAC_READ_SEARCH, no CAP_SYS_PTRACE):
        # /proc/PID/exe returns EACCES on non-dumpable setuid-root sudo, so exact binary-inode
        # proof is unavailable; euid==0, comm, argv[0], unchanged stat, and use_pty topology
        # block non-root spoofing (a different root-owned non-dumpable executable matching all
        # of those facts would still pass).
    except FileNotFoundError:
        try:
            target = os.readlink(exe_path)
        except OSError:
            return False
        if target != real_sudo + ' (deleted)':
            return False
    except (OSError, ValueError):
        return False
    else:
        if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
            try:
                target = os.readlink(exe_path)
            except OSError:
                return False
            if target != real_sudo + ' (deleted)':
                return False
    return same(_fresh(pid, proc))


def _in_session_tree(pid, session_sid, alive) -> bool:
    """True when pid's ancestor chain stays alive within session_sid up to its live session leader."""
    cur = pid
    seen = set()
    while cur != session_sid:
        if cur in seen or cur not in alive:
            return False
        seen.add(cur)
        row = alive[cur]
        if row.session != session_sid or row.parent not in alive:
            return False
        parent = alive[row.parent]
        if parent.session != session_sid or parent.start > row.start:
            return False
        cur = row.parent
    leader = alive.get(session_sid)
    return leader is not None and leader.session == session_sid and leader.tty != 0


def _sudo_pty_links(rows, proc) -> dict[int, tuple[int, int]]:
    """Map each verified sudo use_pty child session to (outer_sudo_pid, parent_session).

    A child session is attributed to a parent TTY session only when its leader and direct parent
    are both live verified sudo processes on distinct TTYs (proved via /proc/PID/exe where
    readable, or inferred root-sudo under CAP_DAC_READ_SEARCH confinement on EACCES), the parent
    is in the foreground of an active TTY session whose ancestor chain stays intact up to its
    live session leader, each outer sudo and parent session owns at most one such child session,
    and parent-session links reach an unattributed live root TTY session without cycles.
    """
    alive = {pid: row for pid, row in rows.items() if row.state not in ('Z', 'X', 'x')}
    tty_sessions = {row.session for row in alive.values() if row.tty}
    candidates = {}
    for sid in sorted(tty_sessions):
        leader = alive.get(sid)
        if leader is None or leader.session != sid or not leader.tty or leader.comm != 'sudo':
            continue
        parent_pid = leader.parent
        parent = alive.get(parent_pid)
        if (parent is None or parent.comm != 'sudo' or not parent.tty or parent.tty == leader.tty
                or parent.session == sid or parent.session not in tty_sessions
                or parent.pgrp != parent.tpgid or parent.start > leader.start):
            continue
        parent_leader = alive.get(parent.session)
        if (parent_leader is None or parent_leader.session != parent.session
                or parent_leader.tty != parent.tty
                or not _in_session_tree(parent_pid, parent.session, alive)):
            continue
        if _sudo_process(sid, leader, proc) and _sudo_process(parent_pid, parent, proc):
            candidates[sid] = (parent_pid, parent.session)

    parent_pid_counts = collections.Counter(p_pid for p_pid, _ in candidates.values())
    parent_sid_counts = collections.Counter(p_sid for _, p_sid in candidates.values())
    unique = {
        sid: (p_pid, p_sid)
        for sid, (p_pid, p_sid) in candidates.items()
        if parent_pid_counts[p_pid] == 1 and parent_sid_counts[p_sid] == 1
    }

    resolved = {}
    for sid in unique:
        cur = sid
        seen = set()
        while cur in unique:
            if cur in seen:
                cur = None
                break
            seen.add(cur)
            cur = unique[cur][1]
        if cur is not None and cur in alive and alive[cur].session == cur and alive[cur].tty:
            resolved[sid] = unique[sid]
    return resolved


def _parse(stat) -> _Row:
    comm = stat[stat.index('(') + 1:stat.rindex(')')]
    fields = stat[stat.rindex(')') + 2:].split()
    return _Row(comm, fields[0], *(int(fields[i]) for i in (1, 2, 3, 4, 5, 19)))


def _fresh(pid, proc) -> _Row | None:
    """The process as it is now; None when it ended, cannot be read or is malformed."""
    try:
        return _parse((pathlib.Path(proc) / str(pid) / 'stat').read_bytes().decode('utf-8', 'replace'))
    except (OSError, ValueError, IndexError):
        return None


def _agent_leader(pid, row, rows, proc) -> bool:
    """An agent CLI whose process name is not an agent's (#351), proved from the process itself:
    node running a listed agent CLI (Node names its process 'MainThread'), the installed Claude binary
    (its versioned path makes the version its name), or CE's own coordinator launcher whose provider
    runs as its child in its foreground group. The leader must be the census's own process before and
    after the proof (its start ticks), so the census facts used are its own.
    Anything else, or anything unreadable, is not: it stays a running job, never an idle agent."""
    if _started(pid, proc) != row.start:
        return False
    found = ((row.comm == NODE_MAIN_THREAD and _node_agent(pid, proc)) or _claude_binary(pid, proc)
             or _coordinator_launcher(pid, rows, proc))
    return found and _started(pid, proc) == row.start


def _started(pid, proc) -> int | None:
    now = _fresh(pid, proc)
    return None if now is None else now.start


def _argv(pid, proc) -> list | None:
    try:
        return (pathlib.Path(proc) / str(pid) / 'cmdline').read_bytes().split(b'\0')
    except OSError:
        return None


def _same_file(pid, proc, path) -> bool:
    try:
        actual, expected = (pathlib.Path(proc) / str(pid) / 'exe').stat(), os.stat(path)
    except (OSError, ValueError):
        return False
    return (actual.st_dev, actual.st_ino) == (expected.st_dev, expected.st_ino)


def _node_agent(pid, proc) -> bool:
    """Node itself (its exe, a node upgrade's ' (deleted)' included) running a listed agent as its script
    (argv[1], no options first)."""
    try:
        exe = os.readlink(pathlib.Path(proc) / str(pid) / 'exe')
    except (OSError, ValueError):
        return False
    argv = _argv(pid, proc)
    exe = exe[:-len(' (deleted)')] if exe.endswith(' (deleted)') else exe
    if pathlib.PurePosixPath(exe).name != 'node' or argv is None or len(argv) < 2 or argv[1].startswith(b'-'):
        return False
    script = pathlib.PurePosixPath(argv[1].decode('utf-8', 'replace')).name
    return script != 'node' and script in AGENTS


def _installed_claude() -> str:
    import om_roles_thin as om_roles
    return om_roles.agent_executable('claude')


def _claude_binary(pid, proc) -> bool:
    """The installed Claude CLI, by executable identity (as om_roles.provider_process checks it), whatever
    its name. An older version still running after an update is not proved, so it stays a job."""
    try:
        claude = _installed_claude()
    except (OSError, KeyError, ValueError, ImportError):
        return False
    return _same_file(pid, proc, claude)


def _claude_search(pid, proc) -> bool:
    """Claude's own search tool: the CLI's file started as ugrep, bfs or rg. It ends with its search and is no
    session. A process that cannot be read stays counted (#1297)."""
    from om_roles_thin import runs_provider
    path = pathlib.Path(proc) / str(pid)
    try:
        return '/claude/versions/' in os.readlink(path / 'exe') and not runs_provider(path, in_argv=False)
    except OSError:
        return False


def _launcher_command() -> tuple:
    from om_coordinator_launch import COMMAND
    return COMMAND


def _coordinator_launcher(pid, rows, proc) -> bool:
    """om_coordinator_launch.COMMAND exactly, by its installed interpreter, starting a listed agent CLI that
    runs now as its child in its foreground group: Orca judges that provider's turn on its terminal. Each
    provider the census saw is read again: alive (not a zombie), the same process (start ticks), still the
    leader's child in its group, an agent by its current name or identity, and unchanged afterwards."""
    command = _launcher_command()
    prefix = [part.encode() for part in command]
    argv = _argv(pid, proc)
    if argv is None or len(argv) <= len(prefix) or argv[:len(prefix)] != prefix:
        return False
    agent = pathlib.PurePosixPath(argv[len(prefix)].decode('utf-8', 'replace')).name
    if agent == 'node' or agent not in AGENTS or not _same_file(pid, proc, command[0]):
        return False
    return any(seen.parent == pid and seen.pgrp == pid and child != pid and _provider(child, seen, pid, proc)
               for child, seen in rows.items())


def _provider(child, seen, leader, proc) -> bool:
    def same(now):
        return (now is not None and now.state not in ('Z', 'X', 'x') and now.parent == leader
                and now.pgrp == leader and now.start == seen.start)
    now = _fresh(child, proc)
    if not same(now):
        return False
    agent = (now.comm in AGENTS or (now.comm == NODE_MAIN_THREAD and _node_agent(child, proc))
             or _claude_binary(child, proc))
    after = _fresh(child, proc)
    return agent and same(after) and after.comm == now.comm


def not_running() -> bool:
    """Orca's service runs nothing (stopped, or failed with no process left): nothing in it can be busy.

    MainPID 0 alone proves nothing: a surviving or unreadable process group raises Unknown."""
    import om_orca_window
    service = _service()
    if service.get('ActiveState') not in ('inactive', 'failed') or service.get('MainPID') != '0':
        return False
    try:
        return om_orca_window.service_state(lambda: service)[0] == 'down'
    except ValueError:
        raise om_orca_window.Unknown('Orca reports no main process, but its process group was not proved empty') from None


def _preflight_foreground(read, runtimes, terminals, labels, fg, sessions, inv, unknown):
    """Attribute the observed process groups only through unique, same-runtime pane roots."""
    from om_orca_restart import _diagnostic_pty_roots
    targets = {t['handle']: t for t in terminals
               if t.get('connected') is True and not t.get('orphaned')
               and all(isinstance(t.get(k), str) and t[k]
                       for k in ('tabId', 'leafId', 'worktreeId', 'ptyId'))}
    roots = {}
    if targets and len(runtimes) == 1:
        runtime = next(iter(runtimes))
        diagnostics = read('diagnostics', 'memory', '--environment', 'local')
        roots = _diagnostic_pty_roots(targets, diagnostics, runtime)
    by_session = {sid: handle for handle, sid in roots.items()}
    busy_handles = set()
    for i, job in enumerate(fg['jobs']):
        handle = by_session.get(sessions['jobs'][i]) if i < len(sessions['jobs']) else None
        if handle:
            busy_handles.add(handle)
        else:
            unknown('foreground command pane unproved: ' + job)
        inv['busy'].append((handle or 'a terminal') + ' is running ' + job)
    plain = [by_session[sid] for sid in sessions['agents']
             if sid in by_session and not targets[by_session[sid]].get('agentIdentity')]
    for handle in plain:
        busy_handles.add(handle)
        inv['busy'].append(handle + ' is running an agent in a plain terminal')
    if (len(sessions['agents']) != fg['agents']
            or any(sid not in by_session for sid in sessions['agents'])):
        unknown('foreground agent pane unproved')
    busy_labels = {labels.get(handle) for handle in busy_handles}
    for key in ('idle', 'waiting'):
        inv[key] = [label for label in inv[key] if label not in busy_labels]


def inventory(read, *, probe=True, probe_limit=None, store=None, root_view=False, now=None, down=None,
              requester=None, preflight=False) -> dict:
    """What a restart would end, read through Orca itself. complete is False when anything could not be read.
    When Orca is not running at all (a failed update left it down), nothing in it can be busy."""
    now = time.time() if now is None else now
    inv = {'complete': True, 'unknown': [], 'busy': [], 'waiting': [], 'idle': [], 'terminals': 0,
           'automations': [], 'checked_at': now, 'orca_complete': True, 'ce_unknown': []}
    if preflight:
        inv['active_dispatches'] = []
    if store is not None:
        risk = pod_starts(store)
        for key in ('busy', 'unknown', 'waiting'):
            inv[key] += risk[key]
        if risk['unknown']:
            inv['complete'] = False
            inv['ce_unknown'] = list(risk['unknown'])
    def unknown(what):
        inv['complete'] = False
        inv['orca_complete'] = False
        inv['unknown'].append(_clean(what, 160))

    if down is None:
        try:
            down = not_running()
        except ValueError as error:
            unknown('Orca unit/process state unverified: ' + str(error))
            return inv
    if down:
        inv['down'] = True
        return inv

    # Status is diagnostic only. Never use its earlier observations to authorize a stop.
    if preflight:
        from om_admin_fam_pod import _reply_runtime, inventory_handles
        from om_orca_window import HANDLE
        native_read = read
        runtimes = set()

        def read(*words):
            if len(runtimes) > 1 or None in runtimes:
                return {'ok': False, 'code': 'orca_runtime_unproved'}
            reply = native_read(*words)
            if reply.get('ok'):
                runtimes.add(_reply_runtime(reply))
                if len(runtimes) > 1 or None in runtimes:
                    return {'ok': False, 'code': 'orca_runtime_unproved'}
            return reply

    reply = read('terminal', 'list', '--limit', '1000')
    terminals = []
    if not reply.get('ok'):
        unknown('terminals: ' + str(reply.get('message') or reply.get('code')))
    elif preflight:
        try:
            handles = inventory_handles(reply['result'])
            rows = reply['result']['terminals']
            if (len(handles) != len(rows) or len(rows) > 1000
                    or any(not HANDLE.fullmatch(t['handle']) or t.get('executionHostId') != 'local'
                           for t in rows)):
                raise ValueError('duplicate, oversized, invalid or non-local terminal inventory')
            terminals = rows
        except (ValueError, TypeError, AttributeError) as error:
            unknown('terminals: ' + str(error))
    elif (reply['result'].get('truncated') or not isinstance(reply['result'].get('terminals'), list)
          or any(not isinstance(t, dict) or not t.get('handle') for t in reply['result'].get('terminals', []))
          or (reply['result'].get('hostScope') or {}).get('omittedHostIds')
          or not _counted(reply['result'], len(reply['result']['terminals']))):
        unknown('terminals: Orca returned a partial list')
    else:
        terminals = [t for t in reply['result']['terminals'] if isinstance(t, dict) and t.get('handle')]
    inv['terminals'] = len(terminals)
    terminals_known = inv['orca_complete']
    workers, why = _pages(read, ('orchestration', 'worker-list', '--terminal-state', 'active'), 'workers')
    working = set()
    if workers is None:
        unknown('Orca workers: ' + str(why))
    else:
        if preflight:
            for worker in workers:
                row = {}
                for key in ('dispatchId', 'agentTerminalHandle'):
                    value = worker.get(key)
                    row[key] = value if isinstance(value, str) and HANDLE.fullmatch(value) else None
                inv['active_dispatches'].append(row)
                if not all(row.values()):
                    identity = row['dispatchId'] or row['agentTerminalHandle'] or 'unknown'
                    unknown('active Orca dispatch identity incomplete: ' + identity)
            workers = inv['active_dispatches']
        if any(not w.get('agentTerminalHandle') for w in workers):
            unknown('active Orca worker identity unavailable')
        working = {w.get('agentTerminalHandle') for w in workers if w.get('agentTerminalHandle')}
        for handle in working - {t['handle'] for t in terminals}:
            if preflight and not terminals_known:
                continue
            inv['busy'].append('the active Orca worker resource ' + str(handle) + ' has no observed terminal; inspect its Dispatch')
    agents = sum(1 for t in terminals if t.get('agentIdentity'))
    if probe and probe_limit is not None and agents > probe_limit:
        probe = False
        inv['unprobed'] = agents
    requester_handle = requester['target']['terminal'] if isinstance(requester, dict) else None
    if requester_handle is not None and sum(t['handle'] == requester_handle for t in terminals) != 1:
        unknown('requesting Director missing or ambiguous in the terminal census')
    labels = {}
    for t in terminals:
        handle, name = str(t['handle']), _name(t)
        if preflight:
            name = handle + ' ' + _clean(name)
            if type(t.get('connected')) is not bool or type(t.get('orphaned', False)) is not bool:
                unknown(handle + ': terminal connection state unavailable')
                continue
            if not t['connected'] or t.get('orphaned'):
                inv['busy'].append(name + (': disconnected' if not t['connected'] else ': orphaned'))
                continue
        requesting = handle == requester_handle
        if preflight:
            labels[handle] = name
        if handle in working:
            inv['busy'].append('the active Orca worker resource ' + name)
            continue
        if t.get('agentIdentity') or requesting:
            if not probe:
                inv.setdefault('unchecked', []).append(name)   # the step probes it before anything stops
                continue
            shown = read('terminal', 'show', '--terminal', handle)
            if not shown.get('ok'):
                unknown(name + ': terminal execution observation unavailable')
                continue
            terminal = shown['result'].get('terminal') or shown['result']
            if not isinstance(terminal, dict) or terminal.get('handle') != handle:
                unknown(name + ': terminal execution identity unavailable')
                continue
            if requesting:
                if not _requester_matches(requester, terminal):
                    unknown(name + ': requesting Director identity unverified')
                    continue
                inv['requester_excluded'] = True
                continue
            if terminal.get('agentWait'):
                inv['waiting'].append(name)
                continue
            timeout = probe_timeout(TUI_IDLE_MS / 1000)
            idle = read('terminal', 'wait', '--terminal', handle, '--for', 'tui-idle',
                        '--timeout-ms', str(max(1, int(timeout * 1000))))
            if idle.get('ok'):
                wait = idle['result'].get('wait') or {}
                if not isinstance(wait, dict) or type(wait.get('satisfied')) is not bool:
                    unknown(name + ': terminal turn observation incomplete')
                elif wait.get('blockedReason'):
                    inv['waiting'].append(name)
                elif wait['satisfied']:
                    inv['idle'].append(name)
                else:
                    inv['busy'].append(name + ': a turn has not become idle')
            elif 'timeout' in str(idle.get('code')).lower() or 'timed out' in str(idle.get('message')).lower():
                inv['busy'].append(name + ': a turn is running')
            else:
                unknown(name + ': ' + str(idle.get('message') or idle.get('code')))
            continue
        inv['idle'].append(name)
    if root_view and terminals:
        sessions = {'jobs': [], 'agents': []}
        fg = foreground_jobs(sessions=sessions) if preflight else foreground_jobs()
        if fg is None:
            unknown('running commands in Orca terminals')
        elif preflight and (fg['jobs'] or fg['agents']):
            _preflight_foreground(read, runtimes, terminals, labels, fg, sessions, inv, unknown)
        else:
            inv['busy'] += ['a terminal is running ' + j for j in fg['jobs']]
            extra = fg['agents'] - agents
            if extra > 0:
                inv['busy'].append(str(extra) + ' plain terminal(s) running a program such as node')
    autos = read('automations', 'list')
    rows = (autos.get('result') or {}).get('automations') if isinstance(autos.get('result'), dict) else None
    if not autos.get('ok') or not isinstance(rows, list):
        unknown('Orca automations: ' + str(autos.get('message') or autos.get('code')))
    elif (autos['result'].get('truncated') or not _counted(autos['result'], len(rows))
          or not all(_automation_row(a) for a in rows) or len({str(a['id']) for a in rows}) != len(rows)):
        unknown('Orca automations: Orca returned a partial or malformed list')
    else:
        inv['automations'] = [{'id': a['id'], 'name': _clean(a.get('name', str(a['id'])), 80), 'enabled': a['enabled'],
                               'updatedAt': a.get('updatedAt')} for a in rows]
    return inv


def _requester_matches(caller, terminal) -> bool:
    keys = ('incarnationId', 'executionHostId', 'agentIdentity')
    return (terminal.get('connected') is True and terminal.get('orphaned') is not True
            and terminal.get('worktreePath') == caller['target']['worktree']
            and all(isinstance(caller['identity'].get(key), str) and caller['identity'][key]
                    and terminal.get(key) == caller['identity'][key] for key in keys))


def _counted(result, rows) -> bool:
    """A native list is complete only when any count Orca gives is a number equal to the rows returned."""
    if 'totalCount' not in result or result['totalCount'] is None:
        return True
    return type(result['totalCount']) is int and result['totalCount'] == rows


def _version_value(value) -> bool:
    """A positive mutation version: a non-boolean integer, a FINITE float or a non-empty string."""
    import math
    return (type(value) is int or type(value) is float and math.isfinite(value)
            or type(value) is str and value != '')


def _automation_row(row) -> bool:
    """One automation exactly as Orca reports it: an id, a boolean enabled, and typed optional fields."""
    return (isinstance(row, dict) and type(row.get('id')) in (str, int) and row['id'] != ''
            and type(row.get('enabled')) is bool and (row.get('name') is None or isinstance(row['name'], str))
            and ('updatedAt' not in row or row['updatedAt'] is None or _version_value(row['updatedAt'])))


def pod_starts(store) -> dict:
    """Execution risk from existing CE intents; an open observer/message is not a start."""
    import om_admin_store as st
    out = {'busy': [], 'unknown': [], 'waiting': []}
    try:
        for op in store.open_ops(strict=True):
            cap, pod = op.get('capability'), op.get('pod') or {}
            name = str((op.get('args') or {}).get('objective') or (op.get('args') or {}).get('project') or op.get('id'))
            if cap in ('pod.objective.message', 'pod.objective.redeliver'):
                send = pod.get('send') or {}
                if send.get('attempted_at') and send.get('state') != 'verified':
                    out['unknown'].append('Pod message delivery unresolved: ' + name + '; ask again with the same request to settle '
                                          'it from Orca\'s record')
                continue
            if cap not in ('pod.objective.start', 'pod.objective.continue'):
                continue
            links = pod.get('links') or {}
            worktree, terminal, prompt = (links.get(n) or {} for n in ('worktree', 'terminal', 'prompt'))
            if ((worktree.get('creation_outcome') == 'unknown')
                    or (terminal.get('attempted_at') and terminal.get('state') != 'verified')
                    or (prompt.get('attempted_at') and prompt.get('state') != 'verified') or op.get('state') == 'unknown'):
                out['unknown'].append('Pod startup effects unresolved: ' + name + '; observe/reconcile the same attempt')
            elif (links.get(pod.get('failed_link')) or {}).get('code') in ('coordinator_blocked', 'permission_required',
                                                                                  'coordinator_not_ready'):
                out['waiting'].append('Pod startup waits for the owner/coordinator: ' + name)
            elif op.get('state') in ('starting', 'running', 'cancel-requested'):
                out['busy'].append('the Pod objective ' + name + ' OS is still starting')
            else:
                out['waiting'].append('Pod startup awaits admission: ' + name)
    except (OSError, OverflowError, RecursionError, TypeError, KeyError, AttributeError, ValueError, st.StoreError):
        out['unknown'].append('OS startup/effect records unreadable; inspect OS operations before maintenance')
    return out


def safe(inv) -> bool:
    return inv['complete'] and not inv['busy']


def check_idle_for_stop(*, read=None, store=None, root_view=True) -> dict:
    """Fail-closed Orca idle/stop census check used by /os_recover reboot.

    Returns the verified idle or cleanly-down inventory; raises ValueError when any job is busy
    or the census cannot be proved complete (including foreground/cgroup processes when root_view=True).
    """
    try:
        inv = inventory(read or broker_reader(), probe=True, probe_limit=None, store=store, root_view=root_view)
        if root_view and not inv.get('down') and inv.get('complete') and inv.get('terminals', 0) == 0:
            fg = foreground_jobs()
            if fg is None:
                inv['complete'] = False
                inv['orca_complete'] = False
                inv['unknown'].append('running commands in Orca terminals')
            else:
                inv['busy'] += ['a terminal is running ' + j for j in fg['jobs']]
                if fg['agents'] > 0:
                    inv['busy'].append(str(fg['agents']) + ' plain terminal(s) running a program such as node')
    except Exception as error:
        raise ValueError('Orca session census could not be verified (' + type(error).__name__ + ').') from None
    if not safe(inv) or inv.get('unchecked'):
        raise ValueError(describe(inv))
    return inv


def describe(inv) -> str:
    """The inventory in plain words, for the notice and the progress line."""
    if not inv.get('orca_complete', inv['complete']):
        return 'Orca could not be fully read (' + '; '.join(inv['unknown'][:3]) + '), so OS treats it as busy.'
    hold = ('; OS maintenance remains on hold (' + '; '.join(inv['ce_unknown'][:3]) + ')'
            if inv.get('ce_unknown') else '')
    if inv.get('down'):
        return 'Orca is not running, so nothing in it is busy' + (
            ' (but ' + '; '.join(inv['busy'][:2]) + ')' if inv['busy'] else '') + hold + '.'
    n = inv['terminals']
    parts = [str(n) + ' terminal' + ('' if n == 1 else 's')]
    if inv['busy']:
        parts.append(str(len(inv['busy'])) + ' busy (' + '; '.join(inv['busy'][:3]) + ')')
    if inv['waiting']:
        parts.append(str(len(inv['waiting'])) + ' waiting for your answer')
    if inv['idle']:
        parts.append(str(len(inv['idle'])) + ' idle')
    if inv.get('requester_excluded'):
        parts.append('the requesting Director excluded from the idle census')
    if inv.get('unchecked'):
        parts.append(str(len(inv['unchecked'])) + ' agent terminal(s) checked when OS starts')
    return 'Orca has ' + ', '.join(parts) + hold + '.'


# ---------- holding and reopening new work ----------

POD_DRAIN_AGENTS = ('codex', 'claude', 'antigravity')
POD_DRAIN_OWNER = 'om-drained'
LEGACY_POD_DRAIN_OWNER = 'ce-dev-drained'
POD_DRAIN_OWNERS = (POD_DRAIN_OWNER, LEGACY_POD_DRAIN_OWNER)
POD_MAINT_OWNER = 'om-drain'
LEGACY_POD_MAINT_OWNER = 'ce-dev-drain'
POD_MAINT_OWNERS = (POD_MAINT_OWNER, LEGACY_POD_MAINT_OWNER)


def _group_agents_by_owner(agents, entries, owners):
    """Group agents by their stored Pod hold owner in deterministic owner order."""
    groups = []
    for owner in owners:
        matched = [agent for agent in agents if entries.get(agent, {}).get('owner') == owner]
        if matched:
            groups.append((owner, matched))
    return groups
_POD_HOLD_FAILURE_REASONS = {
    'pod_hold_record': 'pod_hold_record_unreadable',
    'pod_hold_release_prior': 'pod_hold_release_failed',
    'pod_hold_readback_before': 'pod_hold_readback_failed',
    'pod_hold_intent_write': 'pod_hold_intent_write_failed',
    'pod_hold_write': 'pod_hold_write_failed',
    'pod_hold_readback_after': 'pod_hold_readback_failed',
    'pod_hold_verify': 'pod_hold_verify_failed',
    'pod_hold_record_write': 'pod_hold_record_write_failed',
    'card_claim': 'pod_hold_claim_failed',
}


class _PodHoldError(ValueError):
    """Pod dispatch-hold failure carrying a fixed journal reason code and optional exit status."""

    def __init__(self, message, *, reason, rc=None):
        super().__init__(message)
        self.reason = reason
        self.rc = rc


def _pod_hold_log(checkpoint, proof, reason, *, rc=None):
    """Journal a fixed Pod dispatch-hold failure reason; never log request or exception text."""
    suffix = f' rc={rc}' if type(rc) is int else ''
    logging.getLogger(__name__).warning(
        'om-standing-admission: role=relay checkpoint=%s proof=%s reason=%s%s',
        checkpoint, proof, reason, suffix,
    )


def _pod_models_props(*, write: bool) -> list[str]:
    """Worker invariant for Pod hold calls: read-only home, no network, only ~/.config/pod writable on edits."""
    import om_core as c
    from om_policy import invariant_props
    props = [*invariant_props(c.HOME), 'PrivateNetwork=yes']
    if write:
        props.append('ReadWritePaths=' + str(c.HOME / '.config/pod'))
    return props


def _pod_models_argv(words) -> list[str]:
    """Resolve only the owner's Pod launcher inside the confined transient unit."""
    import om_core as c
    script = ('if [ ! -x "$1" ]; then printf \'%s\\n\' '
              '\'{"status":"unavailable","blocker":"pod_executable_missing"}\'; exit 127; fi; exec "$@"')
    return ['/bin/sh', '-c', script, 'om-pod', c.pod_bin(), 'models', *words]


_POD_TASK_UNIT = contextvars.ContextVar('_POD_TASK_UNIT', default=None)
_POD_TASK_DEADLINE = contextvars.ContextVar('_POD_TASK_DEADLINE', default=None)


def _unknown_task_receipt(record) -> bool:
    return (isinstance(record, dict)
            and (record.get('state') == 'task_cleanup_unknown'
                 or (record.get('state') in ('acquiring', 'releasing') and bool(record.get('unit')))))


def pod_models(*words):
    """The fixed owner-side Pod CLI. Its output stays local to the hold readback.

    When invoked as root (including inside om-gov-admission@.service, where RestrictNamespaces=yes,
    CapabilityBoundingSet=CAP_DAC_READ_SEARCH and ProtectHome=read-only block om_core.as_owner and
    home writes), run Pod in a confined transient owner unit via om_hermes_broker.owner_unit.
    """
    import om_core as c
    write = words != ('status', '--json')
    budget = pre_stop_budget() if not write else None
    timeout = min(15, budget.remaining()) if budget is not None else 15
    if os.geteuid() == 0:
        import om_hermes_broker as hb
        if write:
            pod_dir = c.HOME / '.config/pod'
            try:
                info = os.lstat(pod_dir)
            except OSError:
                return 127, 'pod_config_dir_missing'
            if not stat.S_ISDIR(info.st_mode):
                return 127, 'pod_config_dir_missing'
        if budget is not None and timeout < 0.001:
            budget.expire()
        try:
            task_unit = _POD_TASK_UNIT.get() if write else None
            task_deadline = (_POD_TASK_DEADLINE.get() if write else None)
            if write and task_deadline is None:
                task_deadline = time.monotonic_ns() + int(timeout * 1_000_000_000)
            rc, out, err = hb.owner_unit(
                _pod_models_argv(words),
                _pod_models_props(write=write),
                dict(c.env_values(), PATH=hb.ROOT_PATH),
                timeout=timeout,
                kind='task' if write else 'observe',
                bounded_read=budget is not None,
                task_deadline_ns=task_deadline,
                **({'unit': task_unit} if task_unit is not None else {}),
            )
        except hb.ReadCleanupUnknown:
            return 127, 'read_cleanup_unknown'
        except hb.TaskCleanupUnknown as error:
            return 127, 'task_cleanup_unknown:' + error.unit
        except (OSError, subprocess.TimeoutExpired, hb.Refusal) as error:
            if budget is not None:
                budget.remaining()
            return 127, type(error).__name__
        if budget is not None:
            budget.remaining()
        text = out.decode(errors='replace').strip() if isinstance(out, (bytes, bytearray)) else str(out or '').strip()
        if rc != 0 and not text:
            text = err.decode(errors='replace').strip() if isinstance(err, (bytes, bytearray)) else str(err or '').strip()
        return rc, text
    argv = [c.pod_bin(), 'models', *words]
    result = c.capture(argv, timeout=timeout, stdin=subprocess.DEVNULL)
    if budget is not None:
        budget.remaining()
    return result


def _pod_holds():
    rc, raw = pod_models('status', '--json')
    if rc != 0:
        if raw == 'read_cleanup_unknown':
            raise _PodHoldError(
                'Pod dispatch hold readback could not be confirmed stopped (read_cleanup_unknown).',
                reason='read_cleanup_unknown', rc=rc)
        raise _PodHoldError('Pod did not return a complete dispatch hold readback.',
                            reason='pod_hold_status_failed', rc=rc)
    try:
        payload = json.loads(raw)
        preferences = payload['status']['preferences'] if payload['schema'] == 'pod-models/v1' else {}
        paused, drained = preferences['paused_meta'], preferences['soft_drained_meta']
        if (preferences.get('status') == 'ok' and isinstance(paused, dict) and isinstance(drained, dict)
                and all(isinstance(agents, list) and all(isinstance(agent, str) for agent in agents)
                        and set(agents) == holds.keys()
                        and all(isinstance(item, dict) and item.get('agent') == agent
                                for agent, item in holds.items())
                        for agents, holds in ((preferences['paused_agents'], paused),
                                              (preferences['soft_drained_agents'], drained)))):
            return paused, drained
    except (KeyError, TypeError, ValueError):
        pass
    raise _PodHoldError('Pod did not return a complete dispatch hold readback.',
                        reason='pod_hold_readback_invalid')


def _pod_hold_path(store):
    return store.root / 'drain-pod-hold.json'


def _maint_pod_hold_path(store):
    root = getattr(store, 'root', None)
    return None if root is None else root / 'maint-pod-hold.json'


def _maint_pod_hold_record(store):
    import om_admin_store as st
    path = _maint_pod_hold_path(store)
    if path is None:
        return None
    try:
        data = st.read_json(path, strict=True)
    except FileNotFoundError:
        return None
    if not isinstance(data, dict):
        raise ValueError('malformed maint-pod-hold record')
    return data


def _hold_active_at(entry, now_s: float) -> tuple[bool, float | None]:
    """Return (is_active, until_epoch_or_None). Expired or unparseable entries are NOT active."""
    from om_orca_window import _instant
    if not isinstance(entry, dict):
        return False, None
    raw_until = entry.get('until')
    if raw_until is None:
        return True, None
    inst = _instant(raw_until)
    if inst is None:
        return False, None
    return (inst > now_s), inst


def _is_drained_card_hold(entry) -> bool:
    return isinstance(entry, dict) and str(entry.get('reason') or '').startswith('DRAINED card ')


def _acquire_maint_pod_hold(store, op_id: str, ttl: int, *, check_authority=None, now=None,
                            clock=None, required_until: float | None = None) -> dict:
    """Hold Pod coordinator dispatch for a maintenance drain without clobbering active foreign holds.

    Refuses while an active DRAINED confirmation card governs Pod dispatch, refuses partial adoption
    or cross-operation mutation of another drain's live holds, ignores expired foreign entries,
    samples fresh wall time before and after native calls, writes durable intent BEFORE invoking
    pod_models, rechecks authority and deadline both before and after the durable intent write
    (immediately before the native `--drain` edit), verifies effective fresh coverage for every
    provider on readback, and refuses when preserved holds cannot cover `required_until`.
    """
    import math
    import om_core as c
    import om_admin_store as st
    path = _maint_pod_hold_path(store)
    if path is None:
        return {'state': 'skipped', 'agents': []}
    now_fn = clock if callable(clock) else (lambda: float(now) if now is not None else time.time())
    ttl_s = max(60, int(ttl))
    with c.lock(str(store.root / 'drain-pod-hold.lock')):
        existing = _maint_pod_hold_record(store)
        if _unknown_task_receipt(existing):
            raise StepError(
                'hold',
                'An earlier Pod drain task could not be confirmed stopped (task_cleanup_unknown); '
                'run resume to confirm it stopped and reconcile before starting another drain.',
                definite=False,
                data={'pod_hold_uncertain': True, 'task_cleanup_unknown': True},
            )
        try:
            paused, drained = _pod_holds()
        except _PodHoldError as error:
            raise StepError('hold', str(error), definite=True) from None
        now_before = float(now_fn())
        to_drain = []
        drain_owners = {}
        independent = {}
        existing_maint_untils = []
        live_prior_maint_agents = []
        for agent in POD_DRAIN_AGENTS:
            p_active, p_until = _hold_active_at(paused.get(agent), now_before)
            if p_active:
                independent[agent] = (paused[agent], p_until)
                continue
            d_entry = drained.get(agent)
            d_active, d_until = _hold_active_at(d_entry, now_before)
            # a1.1: Refuse standalone drain while an active DRAINED confirmation card governs Pod dispatch.
            if d_active and (_is_drained_card_hold(d_entry) or d_entry.get('owner') in POD_DRAIN_OWNERS):
                raise StepError(
                    'hold',
                    'An active DRAINED confirmation card currently governs Pod coordinator dispatch; '
                    'wait for it to settle before starting a standalone drain.',
                    definite=True,
                )
            if d_active and d_entry.get('owner') not in POD_MAINT_OWNERS:
                independent[agent] = (d_entry, d_until)
                continue
            if d_active and d_entry.get('owner') in POD_MAINT_OWNERS:
                live_prior_maint_agents.append(agent)
                drain_owners[agent] = d_entry['owner']
                if d_until is not None:
                    existing_maint_untils.append(d_until)
            else:
                drain_owners[agent] = POD_MAINT_OWNER
            to_drain.append(agent)
        # Refuse partial adoption or cross-operation mutation of another operation's live om-drain holds:
        # if all 3 providers are already covered by an earlier drain hold for the requested window, preserve
        # it without mutating Pod; otherwise refuse and require resuming the earlier drain hold first.
        other_op_live = bool(live_prior_maint_agents) and (
            not isinstance(existing, dict) or existing.get('op') != op_id
        )
        if other_op_live:
            all_covered_existing = set(live_prior_maint_agents) | set(independent) == set(POD_DRAIN_AGENTS)
            all_untils = [u for u in existing_maint_untils if u is not None] + [
                inst for _entry, inst in independent.values() if inst is not None
            ]
            covered_until = min(all_untils) if all_untils else None
            if not all_covered_existing:
                raise StepError(
                    'hold',
                    'An earlier partial Pod coordinator drain hold is still active; resume it before starting a new drain.',
                    definite=True,
                )
            if required_until is not None and covered_until is not None and covered_until < required_until:
                raise StepError(
                    'hold',
                    'An earlier Pod coordinator drain hold is still active and expires before the requested drain window; '
                    'resume it before starting a new drain.',
                    definite=True,
                )
            return {'state': 'preserved', 'agents': [], 'adopted': True, 'covered_until': covered_until}
        if required_until is not None:
            for agent, (_entry, inst) in independent.items():
                if inst is not None and inst < required_until:
                    raise StepError(
                        'hold',
                        'Existing Pod hold on ' + agent + ' expires before the requested drain hold window.',
                        definite=True,
                    )
        if not to_drain:
            valid_until = [inst for _entry, inst in independent.values() if inst is not None]
            covered_until = min(valid_until) if valid_until else None
            return {'state': 'preserved', 'agents': [], 'adopted': False, 'covered_until': covered_until}
        # Pad for Pod's whole-second `until` truncation (`int(now) + ttl`).
        target_until = now_before + ttl_s
        if required_until is not None and required_until > target_until:
            target_until = required_until
        effective_ttl = max(60, math.ceil(target_until - math.floor(now_before)))
        if callable(check_authority):
            check_authority()
        reason = 'Orca drain ' + op_id
        drain_groups = [
            (owner, [agent for agent in to_drain if drain_owners[agent] == owner])
            for owner in POD_MAINT_OWNERS
        ]
        drain_groups = [(owner, group) for owner, group in drain_groups if group]
        # Durable intent BEFORE native Pod write so abort/resume/status can clear any partial or unverified hold.
        task_unit = ('om-hermes-task-' + uuid.uuid4().hex[:12]) if os.geteuid() == 0 else None
        task_deadline = (time.monotonic_ns() + 15_000_000_000) if task_unit is not None else None
        task_boot = c.boot_id() if task_unit is not None else None
        intent = {
            'op': op_id,
            'agents': to_drain,
            'ttl': effective_ttl,
            'state': 'acquiring',
            'reason': reason,
            **({'unit': task_unit, 'deadline_ns': task_deadline, 'boot_id': task_boot}
               if task_unit is not None else {}),
        }
        st.write_atomic(path, st.canonical(intent))
        if callable(check_authority):
            try:
                check_authority()
            except BaseException:
                # Native pod_models has not run yet: restore prior receipt (same-op refresh) or drop provisional intent.
                try:
                    if isinstance(existing, dict) and existing.get('op') == op_id:
                        st.write_atomic(path, st.canonical(existing))
                    else:
                        path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        rc, out = 0, ''
        for idx, (owner, group) in enumerate(drain_groups):
            if idx > 0 and os.geteuid() == 0:
                task_unit = 'om-hermes-task-' + uuid.uuid4().hex[:12]
                task_deadline = time.monotonic_ns() + 15_000_000_000
                task_boot = c.boot_id()
                intent['unit'] = task_unit
                intent['deadline_ns'] = task_deadline
                intent['boot_id'] = task_boot
                st.write_atomic(path, st.canonical(intent))
            tok_u = _POD_TASK_UNIT.set(task_unit)
            tok_d = _POD_TASK_DEADLINE.set(task_deadline)
            try:
                rc, out = pod_models(
                    *(word for agent in group for word in ('--drain', agent)),
                    '--owner', owner, '--reason', reason, '--ttl', str(effective_ttl),
                )
            finally:
                _POD_TASK_DEADLINE.reset(tok_d)
                _POD_TASK_UNIT.reset(tok_u)
            if out == 'task_cleanup_unknown' or out.startswith('task_cleanup_unknown:'):
                unit = out.split(':', 1)[1] if ':' in out else ''
                intent['state'] = 'task_cleanup_unknown'
                if unit:
                    intent['unit'] = unit
                try:
                    st.write_atomic(path, st.canonical(intent))
                except OSError:
                    pass
                raise StepError(
                    'hold',
                    'Pod drain task could not be confirmed stopped (task_cleanup_unknown); '
                    'run resume or check pod models status.',
                    definite=False,
                    data={'pod_hold_uncertain': True, 'task_cleanup_unknown': True},
                )
            if rc:
                break
        try:
            paused_after, drained_after = _pod_holds()
        except _PodHoldError as error:
            raise StepError('hold', 'Pod drain hold readback failed after write (' + str(error)
                            + '); run resume or check pod models status.', definite=False,
                            data={'pod_hold_uncertain': True}) from None
        now_after = float(now_fn())
        owned_active = [
            agent for agent in to_drain
            if not _hold_active_at(paused_after.get(agent), now_after)[0]
            and drained_after.get(agent, {}).get('owner') == drain_owners[agent]
            and not _is_drained_card_hold(drained_after.get(agent))
            and _hold_active_at(drained_after.get(agent), now_after)[0]
        ]
        if rc or len(owned_active) != len(to_drain):
            any_owned = bool(owned_active)
            if not any_owned:
                path.unlink(missing_ok=True)
            msg = ('Pod did not verify the coordinator drain hold (' + _clean(out, 120) + ').'
                   if rc else 'Pod drain hold readback did not verify fresh coverage for all drained coordinator agents.')
            raise StepError('hold', msg, definite=not any_owned,
                            data=None if not any_owned else {'pod_hold_uncertain': True})
        held_until = []
        for agent in POD_DRAIN_AGENTS:
            if agent in to_drain:
                active, inst = _hold_active_at(drained_after.get(agent), now_after)
            else:
                p_active, p_until = _hold_active_at(paused_after.get(agent), now_after)
                if p_active:
                    active, inst = True, p_until
                else:
                    active, inst = _hold_active_at(drained_after.get(agent), now_after)
            if not active:
                raise StepError('hold', 'Pod drain hold readback lost active coverage for ' + agent + '.',
                                definite=False, data={'pod_hold_uncertain': True})
            if inst is not None:
                held_until.append(inst)
        covered_until = min(held_until) if held_until else None
        if required_until is not None and covered_until is not None and covered_until < required_until:
            raise StepError('hold', 'Pod drain hold readback does not cover the requested hold window.',
                            definite=False, data={'pod_hold_uncertain': True})
        verified_holds = {agent: drained_after[agent] for agent in to_drain}
        st.write_atomic(path, st.canonical({
            'op': op_id,
            'agents': to_drain,
            'ttl': effective_ttl,
            'state': 'held',
            'reason': reason,
            'covered_until': covered_until,
            'holds': verified_holds,
        }))
        return {'state': 'held', 'agents': to_drain, 'adopted': False, 'covered_until': covered_until}


def _release_maint_pod_hold_locked(store, *, op_id: str | None = None, check_authority=None,
                                   now=None, clock=None) -> dict:
    path = _maint_pod_hold_path(store)
    if path is None:
        return {'released': [], 'expired_cleaned': [], 'failed': False, 'had_record': False}
    has_file = path.exists()
    if op_id is not None and not has_file:
        return {'released': [], 'expired_cleaned': [], 'failed': False, 'had_record': False}
    record = _maint_pod_hold_record(store) if has_file else None
    if has_file and not isinstance(record, dict):
        return {'released': [], 'expired_cleaned': [], 'failed': True, 'had_record': True}
    if op_id is not None and record.get('op') != op_id:
        return {'released': [], 'expired_cleaned': [], 'failed': False, 'had_record': False}
    if _unknown_task_receipt(record):
        unit = record.get('unit')
        if not isinstance(unit, str) or not unit or os.geteuid() != 0:
            return {'released': [], 'expired_cleaned': [], 'failed': True, 'had_record': has_file}
        import om_hermes_broker as hb
        try:
            hb.stop_bounded_task(unit, deadline_ns=record.get('deadline_ns'), boot_id=record.get('boot_id'))
        except hb.TaskCleanupUnknown:
            return {'released': [], 'expired_cleaned': [], 'failed': True, 'had_record': has_file}
    paused, drained = _pod_holds()
    to_unpause = [
        agent for agent in POD_DRAIN_AGENTS
        if agent not in paused
        and drained.get(agent, {}).get('owner') in POD_MAINT_OWNERS
        and not _is_drained_card_hold(drained.get(agent))
    ]
    if to_unpause:
        if callable(check_authority):
            check_authority()
        # a3.10: Sample clock AFTER status read and authority check, immediately before native --unpause.
        now_s = float(clock()) if callable(clock) else (float(now) if now is not None else time.time())
        active_owned = [
            agent for agent in to_unpause
            if not _hold_active_at(paused.get(agent), now_s)[0]
            and _hold_active_at(drained.get(agent), now_s)[0]
        ]
        expired_owned = [agent for agent in to_unpause if agent not in active_owned]

        def _retain_native_receipt(reason_text: str):
            if not has_file and active_owned:
                try:
                    import om_admin_store as st
                    retained_op = op_id
                    if not retained_op:
                        open_pod = _open_pod_hold_notices(store)
                        if len(open_pod) == 1:
                            ref_suffix = str(open_pod[0].get('reference') or '').split('notice:orca-pod-hold:', 1)[-1]
                            retained_op = ref_suffix or 'maint-pod-hold'
                        else:
                            retained_op = 'maint-pod-hold'
                    st.write_atomic(path, st.canonical({
                        'op': retained_op,
                        'agents': list(active_owned),
                        'state': 'held',
                        'reason': reason_text,
                    }))
                except OSError:
                    pass

        for owner, group in _group_agents_by_owner(to_unpause, drained, POD_MAINT_OWNERS):
            unpause_unit = ('om-hermes-task-' + uuid.uuid4().hex[:12]) if os.geteuid() == 0 else None
            unpause_deadline = (time.monotonic_ns() + 15_000_000_000) if unpause_unit is not None else None
            unpause_boot = None
            if unpause_unit is not None:
                import om_admin_store as st
                import om_core as c
                unpause_boot = c.boot_id()
                releasing_rec = dict(record) if isinstance(record, dict) else {
                    'op': op_id or 'maint-pod-hold', 'agents': list(active_owned),
                }
                releasing_rec['state'] = 'releasing'
                releasing_rec['unit'] = unpause_unit
                releasing_rec['deadline_ns'] = unpause_deadline
                releasing_rec['boot_id'] = unpause_boot
                st.write_atomic(path, st.canonical(releasing_rec))
                has_file = True
            tok_u = _POD_TASK_UNIT.set(unpause_unit)
            tok_d = _POD_TASK_DEADLINE.set(unpause_deadline)
            try:
                rc, unpause_out = pod_models(
                    *(word for agent in group for word in ('--unpause', agent)), '--owner', owner,
                )
            finally:
                _POD_TASK_DEADLINE.reset(tok_d)
                _POD_TASK_UNIT.reset(tok_u)
            if rc:
                if unpause_out == 'task_cleanup_unknown' or str(unpause_out).startswith('task_cleanup_unknown:'):
                    u = unpause_out.split(':', 1)[1] if ':' in str(unpause_out) else (unpause_unit or '')
                    try:
                        import om_admin_store as st
                        unknown_rec = dict(record) if isinstance(record, dict) else {
                            'op': op_id or 'maint-pod-hold', 'agents': list(active_owned),
                        }
                        unknown_rec['state'] = 'task_cleanup_unknown'
                        if u:
                            unknown_rec['unit'] = u
                        if unpause_deadline is not None:
                            unknown_rec['deadline_ns'] = unpause_deadline
                        if unpause_boot:
                            unknown_rec['boot_id'] = unpause_boot
                        st.write_atomic(path, st.canonical(unknown_rec))
                    except OSError:
                        pass
                    return {'released': [], 'expired_cleaned': [], 'failed': True, 'had_record': True}
                if unpause_unit is not None and isinstance(record, dict):
                    try:
                        import om_admin_store as st
                        st.write_atomic(path, st.canonical(record))
                    except OSError:
                        pass
                else:
                    _retain_native_receipt('retained after failed Pod unpause')
                return {'released': [], 'expired_cleaned': [], 'failed': True, 'had_record': has_file}
        try:
            _, drained_after = _pod_holds()
        except _PodHoldError:
            _retain_native_receipt('retained after unverified Pod unpause')
            raise
        if any(drained_after.get(agent, {}).get('owner') in POD_MAINT_OWNERS
               and not _is_drained_card_hold(drained_after.get(agent)) for agent in to_unpause):
            _retain_native_receipt('retained after failed Pod unpause')
            return {'released': [], 'expired_cleaned': [], 'failed': True, 'had_record': has_file}
    else:
        active_owned, expired_owned = [], []
    if has_file:
        path.unlink(missing_ok=True)
    rec_op = record.get('op') if isinstance(record, dict) else None
    if op_id is None:
        try:
            _close_all_pod_hold_notices(store)
        except (OSError, ValueError, AttributeError):
            pass
        try:
            inv_ops = {h['op'] for h in holds(store)}
        except Exception:
            inv_ops = None
        try:
            _close_settled_combined_pod_notices(store, strict_inventory_ops=inv_ops)
        except (OSError, ValueError, AttributeError):
            pass
    elif isinstance(rec_op, str) and rec_op:
        try:
            _close_pod_hold_notice(store, rec_op)
        except (OSError, ValueError, AttributeError):
            pass
    return {'released': active_owned, 'expired_cleaned': expired_owned, 'failed': False, 'had_record': has_file}


def _release_maint_pod_hold(store, *, op_id: str | None = None, check_authority=None,
                            propagate_authority: bool = False, now=None, clock=None) -> dict:
    import om_core as c
    import om_admin_store as st
    path = _maint_pod_hold_path(store)
    if path is None:
        return {'released': [], 'expired_cleaned': [], 'failed': False, 'had_record': False}
    if op_id is not None and not path.exists():
        return {'released': [], 'expired_cleaned': [], 'failed': False, 'had_record': False}
    with c.lock(str(store.root / 'drain-pod-hold.lock')):
        try:
            return _release_maint_pod_hold_locked(
                store, op_id=op_id, check_authority=check_authority, now=now, clock=clock,
            )
        except StepError:
            if propagate_authority:
                raise
            return {'released': [], 'expired_cleaned': [], 'failed': True, 'had_record': path.exists()}
        except (OSError, KeyError, TypeError, ValueError, st.StoreError, _PodHoldError):
            return {'released': [], 'expired_cleaned': [], 'failed': True, 'had_record': path.exists()}


def _inspect_maint_pod_hold(store, *, now=None, clock=None) -> dict:
    """Inspect maintenance Pod hold receipt + native Pod status, distinguishing active/partial/card/expired/unknown/none.

    Carries observed `covered_until` across every non-unknown state (including preserved foreign holds).
    Samples live wall time AFTER the native Pod read when `now` is not pinned (a5.4).
    """
    import om_admin_store as st
    path = _maint_pod_hold_path(store)
    if path is None:
        return {'state': 'none', 'record': None, 'active_agents': [], 'card_agents': [], 'covered_agents': [],
                'missing_agents': list(POD_DRAIN_AGENTS), 'covered_until': None, 'active_entries': {}}
    try:
        record = _maint_pod_hold_record(store)
    except (OSError, ValueError, TypeError, st.StoreError) as error:
        return {'state': 'unknown', 'record': None, 'active_agents': [], 'card_agents': [], 'covered_agents': [],
                'missing_agents': list(POD_DRAIN_AGENTS), 'covered_until': None, 'active_entries': {},
                'error': _clean(str(error), 160)}
    if record is not None and not isinstance(record, dict):
        return {'state': 'unknown', 'record': None, 'active_agents': [], 'card_agents': [], 'covered_agents': [],
                'missing_agents': list(POD_DRAIN_AGENTS), 'covered_until': None, 'active_entries': {},
                'error': 'malformed maint-pod-hold record'}
    if _unknown_task_receipt(record):
        return {'state': 'unknown', 'record': record, 'active_agents': [], 'card_agents': [], 'covered_agents': [],
                'missing_agents': list(POD_DRAIN_AGENTS), 'covered_until': None, 'active_entries': {},
                'error': 'task_cleanup_unknown', 'task_cleanup_unknown': True}
    try:
        paused, drained = _pod_holds()
    except _PodHoldError as error:
        return {'state': 'unknown', 'record': record, 'active_agents': [], 'card_agents': [], 'covered_agents': [],
                'missing_agents': list(POD_DRAIN_AGENTS), 'covered_until': None, 'active_entries': {},
                'error': _clean(str(error), 160)}
    now_s = float(clock()) if callable(clock) else (time.time() if now is None else float(now))
    active_maint = []
    active_card = []
    active_entries = {}
    covered_agents = []
    untils = []
    for agent in POD_DRAIN_AGENTS:
        p_active, p_until = _hold_active_at(paused.get(agent), now_s)
        d_entry = drained.get(agent)
        d_active, d_until = _hold_active_at(d_entry, now_s)
        if not p_active and d_active and d_entry.get('owner') in POD_MAINT_OWNERS and not _is_drained_card_hold(d_entry):
            active_maint.append(agent)
            active_entries[agent] = d_entry
            covered_agents.append(agent)
            if d_until is not None:
                untils.append(d_until)
        elif not p_active and d_active and (_is_drained_card_hold(d_entry) or d_entry.get('owner') in POD_DRAIN_OWNERS):
            active_card.append(agent)
            covered_agents.append(agent)
            if d_until is not None:
                untils.append(d_until)
        elif p_active:
            covered_agents.append(agent)
            if p_until is not None:
                untils.append(p_until)
        elif d_active:
            covered_agents.append(agent)
            if d_until is not None:
                untils.append(d_until)
    covered_until = min(untils) if untils else None
    missing_agents = [a for a in POD_DRAIN_AGENTS if a not in covered_agents]
    if active_maint:
        state_val = 'partial' if missing_agents else 'active'
        return {'state': state_val, 'record': record, 'active_agents': active_maint, 'card_agents': active_card,
                'covered_agents': covered_agents, 'missing_agents': missing_agents, 'covered_until': covered_until,
                'active_entries': active_entries}
    if active_card:
        return {'state': 'card', 'record': record, 'active_agents': [], 'card_agents': active_card,
                'covered_agents': covered_agents, 'missing_agents': missing_agents, 'covered_until': covered_until,
                'active_entries': active_entries}
    if record is not None:
        return {'state': 'expired', 'record': record, 'active_agents': [], 'card_agents': [],
                'covered_agents': covered_agents, 'missing_agents': missing_agents, 'covered_until': covered_until,
                'active_entries': active_entries}
    return {'state': 'none', 'record': None, 'active_agents': [], 'card_agents': [], 'covered_agents': covered_agents,
            'missing_agents': missing_agents, 'covered_until': covered_until, 'active_entries': active_entries}


def _pod_hold_record(store):
    import om_admin_store as st
    try:
        return st.read_json(_pod_hold_path(store), strict=True)
    except FileNotFoundError:
        return None


def _independent_hold(paused, drained, agent, now):
    """A live hold on this provider that no OS drain owns. It counts as held and is never changed."""
    return any(_hold_active_at(entry, now)[0] and entry.get('owner') not in (*POD_DRAIN_OWNERS, *POD_MAINT_OWNERS)
               and not _is_drained_card_hold(entry) for entry in (paused.get(agent), drained.get(agent)))


def _pod_unheld(record, paused, drained, now):
    """The providers Pod could still dispatch: neither this card's own exact hold nor an independent one is live."""
    from om_orca_window import _instant
    saved = record.get('holds') or {}
    return [agent for agent in POD_DRAIN_AGENTS
            if not _independent_hold(paused, drained, agent, now)
            and not (agent not in paused and agent in saved and drained.get(agent) == saved[agent]
                     and saved[agent].get('owner') in POD_DRAIN_OWNERS
                     and (_instant(saved[agent].get('until')) or 0) > now)]


def _pod_hold_reason(ident):
    return 'DRAINED card ' + ident + ' out'


def _pod_intended_holds(record, drained):
    """A readback after an interrupted acquisition still has to match the durable intent."""
    from om_orca_window import _instant
    ttl = record.get('ttl')
    if type(ttl) is not int or ttl <= 0:
        return {}
    reason = _pod_hold_reason(record['card'])
    return {agent: hold for agent, hold in drained.items()
            if agent in POD_DRAIN_AGENTS and hold.get('owner') in POD_DRAIN_OWNERS
            and hold.get('reason') == reason and hold.get('ttl') == ttl
            and _instant(hold.get('until')) is not None}


def check_pod_drain_hold(store, ident, *, now):
    record = _pod_hold_record(store)
    if not isinstance(record, dict) or record.get('card') != ident:
        raise ValueError('The DRAINED card no longer has its verified Pod dispatch hold.')
    unheld = _pod_unheld(record, *_pod_holds(), now)
    if unheld:
        raise ValueError('Pod can start work again on ' + ', '.join(unheld) + ', because its pause ended before '
                         'the drain did. Ask for a new card.')


def _release_pod_hold(admin, record, *, raise_on_failure=False):
    """Clear only matching holds, with Pod's owner check under its own config lock."""
    if record is None:
        return True
    state = admin.state()
    if (state.get('mode') == 'normal' and state.get('epoch') == record['epoch']
            and admin._active_drain_hold(state, card_id=record['card']) is not None):
        return False
    paused, drained = _pod_holds()
    saved = record['holds'] if 'holds' in record else _pod_intended_holds(record, drained)
    owned = [agent for agent in POD_DRAIN_AGENTS
             if agent not in paused and agent in saved and saved[agent] == drained.get(agent)
             and saved[agent].get('owner') in POD_DRAIN_OWNERS]
    if owned:
        for owner, group in _group_agents_by_owner(owned, saved, POD_DRAIN_OWNERS):
            rc, out = pod_models(*(word for agent in group for word in ('--unpause', agent)), '--owner', owner)
            if rc:
                reason = 'pod_config_dir_missing' if out == 'pod_config_dir_missing' else 'pod_hold_release_failed'
                if raise_on_failure:
                    raise _PodHoldError('Another DRAINED card already holds Pod dispatch.', reason=reason, rc=rc)
                _pod_hold_log('drain_pod_hold_release', 'pod_hold_unpause', reason, rc=rc)
                return False
        if any(agent in _pod_holds()[1] for agent in owned):
            if raise_on_failure:
                raise _PodHoldError('Another DRAINED card already holds Pod dispatch.', reason='pod_hold_release_failed')
            _pod_hold_log('drain_pod_hold_release', 'pod_hold_unpause_verify', 'pod_hold_release_failed')
            return False
    _pod_hold_path(admin.store).unlink()
    return True


def reconcile_pod_drain_hold(admin):
    """The owner-card tick releases settled holds. Pod's own TTL covers an unavailable tick."""
    import om_core as c
    import om_admin_store as st
    try:
        if not _pod_hold_path(admin.store).exists():
            return
        with c.lock(str(admin.store.root / 'drain-pod-hold.lock')):
            _release_pod_hold(admin, _pod_hold_record(admin.store))
    except (OSError, KeyError, TypeError, ValueError, st.StoreError) as error:
        reason = error.reason if isinstance(error, _PodHoldError) else 'pod_hold_reconcile_failed'
        _pod_hold_log('drain_pod_hold_release', 'pod_hold_reconcile', reason,
                      rc=error.rc if isinstance(error, _PodHoldError) else None)
        return


def claim_pod_drain_card(admin, requests, row, *, peer=None, restart_facts=None):
    """Claim an actionable DRAINED card only after native Pod dispatch is verifiably held."""
    import math
    import om_core as c
    import om_admin_store as st
    from om_owner_requests import Refused
    ident = row['id']

    def claimable(current):
        state = admin.state()
        if (current['state'] != 'open' or current['card']['status'] != 'unsent'
                or state['mode'] != 'normal' or current['epoch'] != state['epoch']
                or admin.wall() >= current['expires_at'] or admin.store.foreign()):
            raise Refused('The DRAINED card expired or administration changed.')
        if peer is not None:
            peer.check()

    with c.lock(str(admin.store.root / 'drain-pod-hold.lock')):
        current = requests.get(ident)
        claimable(current)
        proof = 'pod_hold_record'
        try:
            record = _pod_hold_record(admin.store)
            path = _pod_hold_path(admin.store)
            if record is None or record['card'] != ident:
                proof = 'pod_hold_release_prior'
                if not _release_pod_hold(admin, record, raise_on_failure=True):
                    raise _PodHoldError('Another DRAINED card already holds Pod dispatch.',
                                        reason='pod_hold_already_active')
                proof = 'pod_hold_readback_before'
                paused, drained = _pod_holds()
                free = [agent for agent in POD_DRAIN_AGENTS
                        if not _independent_hold(paused, drained, agent, admin.wall())]
                if any(_hold_active_at(held.get(agent), admin.wall())[0] for agent in free for held in (paused, drained)):
                    raise _PodHoldError('Another OS Orca maintenance operation still holds Pod dispatch. '
                                        'Wait until it ends, then ask for a new card.',
                                        reason='pod_hold_existing_provider_hold')
                ttl = math.ceil(current['expires_at'] - admin.wall())
                if ttl <= 0:
                    raise Refused('The DRAINED card expired during the Pod hold readback.')
                proof = 'pod_hold_intent_write'
                record = {'card': ident, 'epoch': current['epoch'], 'ttl': ttl}
                st.write_atomic(path, st.canonical(record))
                proof = 'pod_hold_write'
                rc, out = pod_models(*(word for agent in free for word in ('--drain', agent)),
                                     '--owner', POD_DRAIN_OWNER, '--reason', _pod_hold_reason(ident),
                                     '--ttl', str(ttl)) if free else (0, '')
                if rc:
                    reason = 'pod_config_dir_missing' if out == 'pod_config_dir_missing' else 'pod_hold_write_failed'
                    raise _PodHoldError('Pod did not verify the DRAINED dispatch hold.', reason=reason, rc=rc)
            proof = 'pod_hold_readback_after'
            paused, drained = _pod_holds()
            pending = 'holds' not in record
            if pending:
                record['holds'] = _pod_intended_holds(record, drained)
            proof = 'pod_hold_verify'
            if _pod_unheld(record, paused, drained, admin.wall()):
                raise _PodHoldError('Pod did not verify the DRAINED dispatch hold.', reason='pod_hold_verify_failed')
            if pending:
                proof = 'pod_hold_record_write'
                st.write_atomic(path, st.canonical(record))
            preview = dict(current, restart_facts=restart_facts) if restart_facts else current
            if drain_names_need_workboard(preview):
                from om_owner_requests import workboard_card_id
                proof = 'drain_list_publish'
                publish_drain_list(workboard_card_id(ident), current['decision']['binding'])
            proof = 'card_claim'
            return requests.claim_card(ident, _before_write=claimable)
        except Refused:
            raise
        except (OSError, KeyError, TypeError, ValueError, st.StoreError) as error:
            reason = (error.reason if isinstance(error, _PodHoldError)
                      else _POD_HOLD_FAILURE_REASONS.get(proof, 'drain_list_publish_failed' if proof == 'drain_list_publish' else 'pod_hold_failed'))
            rc = error.rc if isinstance(error, _PodHoldError) else None
            _pod_hold_log('drain_pod_hold', proof, reason, rc=rc)

            def refuse(current):
                if current['state'] == 'open' and current['card']['status'] == 'unsent':
                    current['state'] = 'closed'
                    current['card']['status'] = 'refused'
                    current['delivery'].update(final=True, detail='No DRAINED card was sent: ' + str(error)
                                               + ('' if 'new card' in str(error) else ' Ask for a new card.'))

            requests.update(ident, refuse)
            if proof == 'drain_list_publish':
                with contextlib.suppress(Exception):
                    _release_pod_hold(admin, record, raise_on_failure=False)
                _mail_drain_list_failure(admin.store, ident, error)
            denied = Refused('No DRAINED card was sent: ' + str(error))
            st.refusal_detail(denied, 'drain_pod_hold.' + proof, reason)
            raise denied from None


class PauseFailed(RuntimeError):
    def __init__(self, message, still):
        super().__init__(message)
        self.still = still


def pause(read, automations, *, before=None, after=None, undo_read=None, on_abort=None) -> list[dict]:
    """Disable the enabled automations; returns what was paused, with Orca's updatedAt after the pause so a
    later change by the owner is recognisable. Raises on the first failure after undoing what it paused."""
    paused = []
    for a in automations:
        if not a.get('enabled'):
            continue
        entry = {'id': a['id'], 'name': a['name'], 'updatedAt': None}
        if after is not None:
            after(paused + [entry])
        if before is not None:
            try:
                before()
            except BaseException:
                if on_abort is not None:
                    on_abort(paused)
                raise
        paused.append(entry)
        try:
            reply = read('automations', 'edit', str(a['id']), '--disabled')
        except (OSError, ValueError):
            reply = None
        changed = _shown(reply, a['id'])
        if not isinstance(reply, dict) or reply.get('ok') is not True:
            undone = reopen(undo_read or read, paused)
            raise PauseFailed('Orca did not prove it paused the automation ' + a['name'] + '.', undone['still'])
        # Only the mutation's own positive version proves ownership later.
        if changed is not None and changed['enabled'] is False and changed['updatedAt'] != a.get('updatedAt'):
            entry['updatedAt'] = changed['updatedAt']
        if after is not None:
            after(paused)
    return paused


def reopen(read, paused) -> dict:
    """Re-enable what this window paused, unless the owner changed it since (then it stays as they left it).
    'still' lists the entries that could not be re-enabled, so the hold keeps them for the next attempt."""
    out = {'enabled': [], 'left': [], 'failed': [], 'still': []}
    for a in paused or []:
        shown = read('automations', 'show', str(a['id']))
        current = _shown(shown, a['id'])
        if current is None:              # refused, incomplete or another automation: unknown, so it stays held
            out['failed'].append(a['name'])
            out['still'].append(a)
            continue
        if current.get('enabled') is True or (a.get('updatedAt') and current.get('updatedAt') != a['updatedAt']):
            out['left'].append(a['name'])
            continue
        if not a.get('updatedAt'):
            # An intent without its mutation version does not prove ownership.
            out['failed'].append(a['name'])
            out['still'].append(a)
            continue
        try:
            reply = read('automations', 'edit', str(a['id']), '--enabled')
        except Exception as error:
            from om_admin_exec import StepError
            if not isinstance(error, StepError):
                raise
            out['failed'].append(a['name'])
            out['still'].append(a)
            continue  # authorization was withdrawn; retain the exact owned hold
        if reply.get('ok'):
            out['enabled'].append(a['name'])
        else:
            out['failed'].append(a['name'])
            out['still'].append(a)
    return out


def _shown(reply, ident):
    """The exact automation a show returned, or None: its id, a boolean enabled and a present version."""
    if not isinstance(reply, dict) or not reply.get('ok') or not isinstance(reply.get('result'), dict):
        return None
    current = reply['result'].get('automation', reply['result'])
    if (not isinstance(current, dict) or str(current.get('id')) != str(ident) or type(current.get('id')) is bool
            or type(current.get('enabled')) is not bool or not _version_value(current.get('updatedAt'))):
        return None
    return current


# ---------- the operation record ----------

def _store():
    import om_admin_store as st
    return st.Store()


def progress(store, op_id, **fields):
    """Real activity, written into the operation record for admin_operations; never fails the step."""
    import om_admin_store as st
    fields = {k: v for k, v in fields.items() if v is not None}
    fields['at'] = time.time()
    try:
        store.update(op_id, lambda o: o.update(progress=dict(o.get('progress') or {}, **fields)))
    except (OSError, ValueError, st.StoreError):
        pass


def _assert_no_stage_d_hold(boundary: str) -> None:
    import om_hold
    from om_admin_exec import StepError
    try:
        om_hold.assert_no_hold(boundary)
    except om_hold.StageDHoldError as error:
        raise StepError('stage_d_hold', str(error), definite=True) from None


def live(store, op_id, *, check_epoch=False) -> None:
    """Between ticks: administration still runs and this operation was not cancelled."""
    from om_admin_exec import StepError
    import om_admin_store as st
    _assert_no_stage_d_hold('orca.maintenance')
    try:
        control, operation = store.state(), store.read(op_id)
    except (OSError, ValueError, KeyError, st.StoreError):
        raise StepError('store', 'The operation record could not be read.')
    if control.get('mode') != 'normal':
        raise StepError('stopped', 'OS administration was stopped.')
    state = operation.get('state')
    if state in CANCELLED or (check_epoch and operation.get('cancel') is not None):
        raise StepError('cancelled', 'The operation was cancelled.')
    if check_epoch:
        epoch, current_epoch = operation.get('epoch'), control.get('epoch')
        if type(epoch) is not int or type(current_epoch) is not int or epoch != current_epoch:
            raise StepError('epoch', 'OS administration changed epoch.')
    if state not in ('starting', 'running'):
        raise StepError('state', 'The operation is ' + str(state) + '.')


def check_preparation(store, op_id):
    """Check durable operation fences at a private staging boundary."""
    budget = pre_stop_budget()
    if budget is not None:
        budget.checkpoint()
    live(store, op_id, check_epoch=True)
    if budget is not None:
        budget.remaining()


# ---------- the step ----------

def plan(args, ctx) -> dict:
    """Planner (confined broker): the bound facts are only what the owner asked; the notice says what
    Orca holds now, in plain words. Whatever the inventory says, the step reads it again."""
    from om_admin_families import PlanError
    action = args['action']
    target = args.get('target') or 'latest'
    is_drain = args.get('drain') is True
    if is_drain:
        if action not in ('restart', 'update'):
            raise PlanError('drain', 'drain:true applies only to restart or update.')
        drain_binding = ctx.get('drain_binding')
        if (not isinstance(drain_binding, dict) or not isinstance(drain_binding.get('digest'), str)
                or not drain_binding['digest'].startswith('sha256:')):
            raise PlanError('drain_card', 'dev.orca.maintain with drain:true requires j3w1\'s verified drain confirmation card.')
    if action == 'resume':
        st_store = ctx.get('store')
        try:
            held = holds(st_store)
        except HoldsUnknown as error:
            raise PlanError('holds_unknown', str(error) + ' Nothing was resumed.') from None
        pod_hold = _inspect_maint_pod_hold(st_store)
        if pod_hold['state'] == 'unknown' and not pod_hold.get('task_cleanup_unknown'):
            raise PlanError('holds_unknown', 'OS could not read its Pod coordinator drain hold. Nothing was resumed.')
        pod_unknown_task = bool(pod_hold.get('task_cleanup_unknown'))
        pod_active = pod_hold['state'] in ('active', 'partial')
        pod_expired = pod_hold['state'] == 'expired'
        pod_card = pod_hold['state'] == 'card'
        names = sorted({a['name'] for op in held for a in op['paused']})
        card_note = ' Pod coordinator dispatch is currently held by an active DRAINED confirmation card.' if pod_card else ''
        if names and pod_unknown_task:
            notice = ('Orca resumes its scheduled automations (' + ', '.join(names)
                      + ') and confirms its timed-out Pod drain task stopped before reconciling.')
        elif names and pod_active:
            notice = ('Orca resumes its scheduled automations (' + ', '.join(names)
                      + ') and releases its Pod coordinator drain hold.')
        elif names and pod_expired:
            notice = ('Orca resumes its scheduled automations (' + ', '.join(names)
                      + ') and cleans up an expired Pod coordinator drain receipt.')
        elif names:
            notice = 'Orca resumes its scheduled automations: ' + ', '.join(names) + '.' + card_note
        elif pod_unknown_task:
            notice = ('OS confirms its timed-out Pod drain task stopped and reconciles any Pod coordinator '
                      'drain hold; no scheduled automation was paused.')
        elif pod_active:
            notice = 'Orca releases its Pod coordinator drain hold; no scheduled automation was paused.'
        elif pod_expired:
            notice = ('OS cleans up an expired Pod coordinator drain receipt; no scheduled automation was paused '
                      'and no active Pod hold remains.')
        elif pod_card:
            notice = ('No standalone maintenance hold is active, but Pod coordinator dispatch is currently held by '
                      'an active DRAINED confirmation card.')
        else:
            notice = 'Nothing is held by OS; new Orca work is already open.'
        return {'action': action, 'notice': notice}
    if is_drain:
        from om_decisions import drain_names
        count = len(drain_names(drain_binding)[0])
        what = ('OS pauses Orca\'s scheduled automations, verifies the exact ' + str(count)
                + ' live session(s) at the stop, '
                + ('restarts Orca' if action == 'restart' else 'installs the ' + target + ' Orca release and verifies it')
                + ' (stopping Orca only; role records and receipts stay unchanged) and reopens.')
        facts = {'action': action, 'drain': True, 'drain_digest': drain_binding['digest']}
        if action == 'update':
            facts['target'] = target
        return dict(facts, notice=what + ' No action needed from you.')
    if ctx.get('replan'):
        seen = ''                        # only the notice uses the inventory, and it was sent at admission
    else:
        try:
            seen = describe(inventory(broker_reader(), probe_limit=6, store=ctx.get('store')))
        except Exception as e:           # the step reads it again; the notice says what is known
            seen = 'Orca could not be read just now (' + type(e).__name__ + ').'
    from om_decisions import _SEATS_RETURN

    hold = int(args.get('hold_minutes') or HOLD_MINUTES)
    what = {'drain': 'OS pauses Orca\'s scheduled automations, holds Pod coordinators, and waits until nothing is '
                     'busy; they stay held until a freshly authorized resume or this operation\'s guarded cleanup '
                     '(Pod\'s native TTL governs coordinator hold expiry). The monitor reports, never reopens.',
            'restart': 'OS pauses Orca\'s scheduled automations and restarts Orca only after a complete, idle '
                       'inventory. ' + _SEATS_RETURN + ' After readiness, it tries to re-enable the automations it '
                       'paused.',
            'update': 'If the ' + target + ' Orca release is newer than the installed one, OS pauses Orca\'s scheduled '
                      'automations and installs the update only after a complete, idle inventory. ' + _SEATS_RETURN
                      + ' After readiness, it tries to re-enable the automations it paused.'}[action]
    facts = {'action': action}
    if action == 'update':
        facts['target'] = target
    return dict(facts, notice=(seen + ' ' if seen else '') + what + ' No action needed from you.')


def _unknown_type():
    import om_orca_window
    return om_orca_window.Unknown


class HoldsUnknown(_unknown_type()):
    """Unavailable inventory is never a positive empty-hold observation."""
    def __init__(self, count=1, *, exact=False):
        self.count, self.exact = max(1, count), exact
        amount = str(self.count) if exact else 'at least ' + str(self.count)
        super().__init__('OS cannot read ' + amount + ' maintenance hold records; '
            'Orca automations may still be paused; check with sudo omctl host orca status --json.')


def _number(value) -> bool:
    """A finite JSON number of a sane size, checked without float conversion (a 400-digit int is not a time)."""
    import math
    if type(value) is int:
        return -2 ** 53 <= value <= 2 ** 53
    return type(value) is float and math.isfinite(value)


def _automation_id(value) -> bool:
    return type(value) in (str, int) and value != ''


def _valid_hold(value) -> bool:
    """A hold record in exactly the shapes CE writes (_record_hold, _settle_hold, _keep_adopted, mark_adopted)."""
    import om_admin_store as st
    if value is None:
        return True
    if not isinstance(value, dict) or not isinstance(value.get('paused'), list):
        return False                     # every CE writer records 'paused': without it the hold is unknown
    if (not isinstance(value['paused'], list) or any(
            not isinstance(row, dict) or not _automation_id(row.get('id')) or not isinstance(row.get('name'), str)
            or row.get('updatedAt') is not None and not _version_value(row['updatedAt'])
            for row in value['paused'])):
        return False
    if value.get('until') is not None and not _number(value['until']):
        return False
    released = value.get('released', None)
    if released is not None and not (
            isinstance(released, dict) and released.get('by') in RELEASE_CAUSES and _number(released.get('at'))
            and (released['by'] != 'adopted' or isinstance(released.get('into'), str) and st.OP_ID.fullmatch(released['into']))):
        return False
    if 'adopted' in value and value['adopted'] is not None and (
            not isinstance(value['adopted'], list) or not all(_automation_id(ident) for ident in value['adopted'])):
        return False
    return 'attempts' not in value or isinstance(value['attempts'], list) and all(
        isinstance(row, dict) for row in value['attempts'])


#: The only writers of a hold release: release_holds (resume, reopen), cleanup (abort) and adoption (adopted).
RELEASE_CAUSES = frozenset({'resume', 'reopen', 'abort', 'adopted'})


def _unreleased(op) -> bool:
    """A maintenance hold that still owns paused automations (its record already validated)."""
    hold = op.get('hold') or {}
    return bool(hold.get('paused')) and hold.get('released') is None


def retains(op) -> bool:
    """Store retention keeps a maintenance record while it may still own a pause: an unreleased hold, or one
    whose shape is unknown. Age and a terminal state never end that custody (B12-3)."""
    try:
        if not isinstance(op, dict) or op.get('capability') != 'dev.orca.maintain':
            return False
        return not _valid_hold(op.get('hold')) or _unreleased(op)
    except Exception:
        return True


def _listed_ops(store) -> set:
    """The protected operation ids on disk, from a listing that must succeed: a missing, unreadable or
    non-directory inventory raises HoldsUnknown (a minimum, never a total), it never reads as empty."""
    import om_admin_store as st
    try:
        with os.scandir(store.ops) as listing:
            return {entry.name[:-5] for entry in listing
                    if entry.name.endswith('.json') and st.OP_ID.fullmatch(entry.name[:-5])}
    except (OSError, TypeError, AttributeError, ValueError):
        raise HoldsUnknown(1, exact=False) from None


def _hold_inventory_error(store):
    """Count bad protected operation records with supported read(), never repair."""
    import om_admin_store as st
    import om_orca_window
    count = 0
    try:
        for ident in sorted(_listed_ops(store)):
            try:
                op = store.read(ident)
                if (not isinstance(op, dict) or op.get('id') != ident or op.get('state') not in st.STATES
                        or not isinstance(op.get('capability'), str)
                        or op.get('capability') == 'dev.orca.maintain' and not _valid_hold(op.get('hold'))):
                    count += 1
            except FileNotFoundError:
                continue                 # removed since the listing (retention): positively gone
            except om_orca_window.UNREADABLE:
                count += 1
        if count:
            return HoldsUnknown(count, exact=True)
    except om_orca_window.UNREADABLE:
        pass
    # An inventory-level failure may prevent a complete count. Be explicit
    # that one known failure is a minimum rather than inventing an exact total.
    return HoldsUnknown(1, exact=False)


def holds(store) -> list[dict]:
    """Maintenance operations whose paused automations were never given back (one governs at a time).

    Every read failure, at the inventory or at one record, raises HoldsUnknown; [] means a positively
    readable, complete and empty inventory."""
    import om_orca_window
    if store is None:
        raise HoldsUnknown()
    out = []
    try:
        listed = _listed_ops(store)
        records = store.list(strict=True)
        seen = set()
        for op in records:
            seen.add(op.get('id'))
            if op.get('capability') != 'dev.orca.maintain':
                continue
            if not _valid_hold(op.get('hold')):
                raise HoldsUnknown()
            if _unreleased(op):
                hold = op['hold']
                out.append({'op': op['id'], 'paused': hold['paused'], 'until': hold.get('until'),
                            'adopted': hold.get('adopted') or [], 'state': op.get('state'),
                            'manual': hold_guidance(op['id'])})
        for ident in listed - seen:      # listed but not returned: read through a failed enumeration
            if om_orca_window.present(store.path_of(ident)):
                raise HoldsUnknown()
    except HoldsUnknown as error:
        if error.exact or error.count != 1:
            raise
        raise _hold_inventory_error(store) from None
    except om_orca_window.UNREADABLE:
        raise _hold_inventory_error(store) from None
    return out


def hold_guidance(op_id, *, has_automations: bool = True, has_pod: bool = False):
    """Read-only recovery instructions; this report supplies NO owner authority."""
    shape = {'capability': 'dev.orca.maintain', 'args': {'action': 'resume'},
             'client_ref': 'resume-orca-automations-' + str(op_id), 'authority': None}
    if has_automations and has_pod:
        lead = ('Orca automations and Pod coordinator dispatch are still held after a cancelled or unfinished '
                'maintenance operation. To resume them, ask the Director (for example on Telegram: "resume Orca '
                'automations"); it runs the supported dev.orca.maintain resume with your fresh approval.\n')
    elif has_pod and not has_automations:
        lead = ('Pod coordinator dispatch is still held by OS after a cancelled or unfinished maintenance '
                'operation. To resume it, ask the Director (for example on Telegram: "resume Orca automations"); '
                'it runs the supported dev.orca.maintain resume with your fresh approval.\n')
    else:
        lead = ('Orca automations are still paused after a cancelled or unfinished update. '
                'To resume them, ask the Director (for example on Telegram: "resume Orca automations"); '
                'it runs the supported dev.orca.maintain resume with your fresh approval.\n')
    return (lead
            + 'Inspect: sudo omctl host admin show ' + str(op_id) + ' --json\n'
            + 'Director command: omctl tasks operation request --json\n'
            + 'The Director supplies fresh verified owner authority before submitting. '
            + 'The null below deliberately grants nothing; this is the exact stdin shape only.\n'
            + 'Typed request shape:\n' + json.dumps(shape, sort_keys=True))


def _refresh_notice_question(requests, notice: dict, desired_question: str) -> dict:
    """Update a persisted notice row when its resource-specific guidance changes."""
    if notice.get('question') == desired_question:
        return notice
    from om_admin_store import digest

    def refresh(row):
        old_content = row.get('content')
        orca_hold = (row.get('delivery') or {}).get('orca_hold')
        if isinstance(orca_hold, dict) and 'content' not in orca_hold and old_content:
            orca_hold['content'] = old_content
        row.update(question=desired_question,
                   content=digest({'question': desired_question, 'options': row['options']}))

    return requests.update(notice['id'], refresh)


def _hold_notice(store, held):
    """One existing Requests/relay notice; never an automation release actor."""
    import html
    from om_admin import Admin
    from om_owner_requests import Requests, text as request_text
    admin = Admin(store=store)

    def current():
        op = store.read(held['op'])
        if not isinstance(op, dict) or op.get('id') != held['op'] or op.get('capability') != 'dev.orca.maintain' \
                or not isinstance(op.get('hold'), dict) or not _valid_hold(op['hold']):
            return None                  # listed as a hold: a vanished or malformed one is unknown, never released
        return op
    op = current()
    if op is None:
        return {'state': 'unavailable'}
    if not _unreleased(op):
        return {'state': 'released'}     # released since the inventory: nothing to tell
    requests = Requests(store, clock=admin.wall)
    reference = 'notice:orca-automation-hold:' + op['id']
    prior = [row for row in requests.rows() if row.get('reference') == reference
             and row.get('source', {}).get('op') == op['id'] and row.get('kind') == 'notice']
    if len(prior) > 1:
        return {'state': 'unknown'}
    if prior:
        desired_question = request_text(str(held['manual'])[:1800])
        notice = _refresh_notice_question(requests, prior[0], desired_question)
    else:
        notice = admin._record_notice(op, 'notice', html.escape(held['manual']),
            reference_key='orca-automation-hold:' + op['id'])
    if notice is None:
        return {'state': 'unavailable'}
    again = current()
    if again is None:
        return {'state': 'unavailable'}   # unreadable now: the row stays open, nothing is claimed released
    if not _unreleased(again):
        _close_hold_notice(store, held['op'])   # a validated release raced the notice: close it, send nothing
        return {'state': 'released'}
    return _deliver_hold_notice(admin, requests, notice, reference)


def _deliver_hold_notice(admin, requests, notice, reference, *, until_sent=False, raw_html=None):
    import html
    delivery = notice.get('delivery') or {}
    receipt = delivery.get('orca_hold') or {}
    content_sig = notice.get('content')
    # The relay keeps one bubble per dedupe_key, so a send it never answered can be asked again.
    if (receipt.get('native_returned') is True and receipt.get('content', content_sig) == content_sig
            and (receipt.get('state') in ('sent', 'unclear') or not until_sent)):
        msg_id = (delivery.get('receipt') or {}).get('telegram_message')
        return {'state': receipt['state'], 'request': notice['id'],
                **({'message_id': msg_id} if type(msg_id) is int and msg_id > 0 else {})}
    base_key = reference
    if str(notice.get('revision') or '1') != '1':
        base_key = base_key + ':' + str(notice['revision'])   # a later episode is not the earlier one's duplicate
    # a1.8: Persist an exact content -> dedupe_key binding BEFORE relay I/O so a lost local receipt write
    # followed by a resource-text change never reuses the earlier content's dedupe_key.
    existing_keys = dict(delivery.get('orca_hold_keys') or {}) if isinstance(delivery.get('orca_hold_keys'), dict) else {}
    if until_sent:
        dedupe_key = base_key           # One message, whatever its text says by the time it goes out.
    elif content_sig and content_sig in existing_keys:
        dedupe_key = str(existing_keys[content_sig])
    elif not existing_keys and receipt.get('native_returned') is not True:
        dedupe_key = base_key
    elif content_sig:
        dedupe_key = base_key + ':' + str(content_sig).replace('sha256:', '')[:16]
    else:
        dedupe_key = base_key
    if content_sig and existing_keys.get(content_sig) != dedupe_key:
        def bind_key(row):
            keys = dict((row.get('delivery') or {}).get('orca_hold_keys') or {})
            keys[content_sig] = dedupe_key
            row['delivery']['orca_hold_keys'] = keys
        notice = requests.update(notice['id'], bind_key)
    wire_html = raw_html if isinstance(raw_html, str) and raw_html else html.escape(notice['question'])
    try:
        reply = admin.relay({'v': 1, 'op': 'notice.send', 'text_html': wire_html,
                             'dedupe_key': dedupe_key})
    except (OSError, ValueError):
        reply = None
    sent = (isinstance(reply, dict) and reply.get('ok') is True
            and type(reply.get('message_id')) is int and reply['message_id'] > 0)
    # Telegram may have it: the relay shuts the key for a day, and a later try could then be a second message.
    unclear = until_sent and isinstance(reply, dict) and reply.get('ok') is False and reply.get('sent', False) is None
    state = 'sent' if sent else 'unclear' if unclear else 'unknown'
    def returned(row):
        if row.get('state') != 'closed':
            row['state'] = 'open' if sent else 'unknown'  # stays visible in needs-you until released
        row['delivery'].update(final=True, orca_hold={'native_returned': True, 'state': state, 'content': content_sig})
        if sent: row['delivery']['receipt'] = {'telegram_message': reply['message_id']}
    requests.update(notice['id'], returned)
    return {'state': state, 'request': notice['id'],
            **({'message_id': reply['message_id']} if sent else {})}


def _unknown_hold_notice(store, error):
    """Use the same existing informational Requests/relay channel, no actuator."""
    import html
    from om_admin import Admin
    from om_owner_requests import Requests
    admin = Admin(store=store)
    requests = Requests(store, clock=admin.wall)
    reference = UNKNOWN_HOLDS
    rows = [row for row in requests.rows() if row.get('reference') == reference and row.get('kind') == 'notice']
    prior = [row for row in rows if row.get('state') != 'closed']
    if len(prior) > 1:
        return {'state': 'unknown'}
    question = str(error)
    if prior:
        notice = _refresh_notice_question(requests, prior[0], question)
    else:                                # a new episode after a closed one: a new revision, told again
        notice = requests.create(thread={'project': 'CE', 'task': 'Orca maintenance holds', 'route': 'admin'},
            source={'kind': 'ce'}, reference=reference, kind='notice', question=question, revision=str(len(rows) + 1))
    return _deliver_hold_notice(admin, requests, notice, reference)


UNKNOWN_HOLDS = 'orca-hold-inventory-unknown'


def _close_unknown_hold_notice(store):
    """A strict inventory read healthy again: the global unknown row is factually closed (no release authority)."""
    from om_owner_requests import Requests
    requests = Requests(store)
    for row in requests.rows():
        if row.get('reference') == UNKNOWN_HOLDS and row.get('kind') == 'notice' and row.get('state') != 'closed':
            requests.update(row['id'], lambda item: item.update(state='closed'))


def _close_hold_notice(store, op_id, *, pod_verified_clear: bool = False):
    from om_owner_requests import Requests
    maint_path = _maint_pod_hold_path(store)
    keep_combined = not pod_verified_clear and maint_path is not None and not maint_path.exists()
    requests = Requests(store)
    reference = 'notice:orca-automation-hold:' + op_id
    for row in requests.rows():
        if row.get('reference') == reference and row.get('source', {}).get('op') == op_id:
            if keep_combined and 'Pod coordinator dispatch' in str(row.get('question') or ''):
                continue
            requests.update(row['id'], lambda item: item.update(state='closed'))


def _pod_hold_notice(store, op_id: str, manual: str, *, now=None, clock=None):
    """Emit the existing Requests/relay owner notice and needs-you row for a verified Pod-only leftover."""
    from om_admin import Admin
    import om_admin_store as st
    from om_owner_requests import Requests
    admin = Admin(store=store)
    requests = Requests(store, clock=admin.wall)
    op_str = str(op_id)
    has_op = bool(st.OP_ID.fullmatch(op_str))
    reference = 'notice:orca-pod-hold:' + (op_str if has_op else 'maint-pod-hold')
    rows = [row for row in requests.rows() if row.get('reference') == reference and row.get('kind') == 'notice']
    prior = [row for row in rows if row.get('state') != 'closed']
    if len(prior) > 1:
        return {'state': 'unknown'}
    if prior:
        notice = _refresh_notice_question(requests, prior[0], manual)
    else:
        thread = {'project': 'CE', 'task': 'Orca maintenance holds', 'route': 'admin'}
        source = {'kind': 'ce'}
        if has_op:
            thread['op'] = op_str
            source['op'] = op_str
        notice = requests.create(
            thread=thread,
            source=source,
            reference=reference,
            kind='notice',
            question=manual,
            revision=str(len(rows) + 1),
        )
    # a4.4 / a5.4: Revalidate that the Pod hold is still active using live wall time AFTER the second Pod read;
    # if resume cleared it or its TTL expired meanwhile, close and skip relay delivery.
    again = _inspect_maint_pod_hold(store, now=now, clock=clock)
    if again['state'] not in ('active', 'partial'):
        if again['state'] == 'unknown':
            return {'state': 'unavailable'}
        _close_pod_hold_notice(store, op_str)
        return {'state': 'released'}
    return _deliver_hold_notice(admin, requests, notice, reference)


def _close_pod_hold_notice(store, op_id: str):
    import om_admin_store as st
    from om_owner_requests import Requests
    requests = Requests(store)
    op_str = str(op_id)
    refs = {'notice:orca-pod-hold:' + op_str} if st.OP_ID.fullmatch(op_str) else {'notice:orca-pod-hold:maint-pod-hold'}
    for row in requests.rows():
        if row.get('reference') in refs and row.get('kind') == 'notice':
            requests.update(row['id'], lambda item: item.update(state='closed'))


def _open_pod_hold_notices(store) -> list[dict]:
    if _maint_pod_hold_path(store) is None:
        return []
    from om_owner_requests import Requests
    return [
        row for row in Requests(store).rows()
        if str(row.get('reference') or '').startswith('notice:orca-pod-hold:')
        and row.get('kind') == 'notice' and row.get('state') != 'closed'
    ]


def _has_open_combined_pod_notice(store) -> bool:
    if _maint_pod_hold_path(store) is None:
        return False
    from om_owner_requests import Requests
    return any(
        str(row.get('reference') or '').startswith('notice:orca-automation-hold:')
        and row.get('kind') == 'notice' and row.get('state') != 'closed'
        and 'Pod coordinator dispatch' in str(row.get('question') or '')
        for row in Requests(store).rows()
    )


def _close_settled_combined_pod_notices(store, *, exclude_op=None, strict_inventory_ops=None):
    """Close open combined automation+Pod notices whose automation hold is already released or pruned, after verified Pod clearance or handoff."""
    if _maint_pod_hold_path(store) is None:
        return
    from om_owner_requests import Requests
    requests = Requests(store)
    for row in requests.rows():
        ref = str(row.get('reference') or '')
        if (ref.startswith('notice:orca-automation-hold:') and row.get('kind') == 'notice'
                and row.get('state') != 'closed'
                and 'Pod coordinator dispatch' in str(row.get('question') or '')):
            op_id = (row.get('source') or {}).get('op') or ref.split('notice:orca-automation-hold:', 1)[-1]
            if exclude_op is not None and op_id == exclude_op:
                continue
            try:
                op = store.read(op_id)
            except FileNotFoundError:
                if strict_inventory_ops is not None and op_id not in strict_inventory_ops:
                    requests.update(row['id'], lambda item: item.update(state='closed'))
                continue
            except Exception:
                continue
            if isinstance(op, dict) and not _unreleased(op):
                requests.update(row['id'], lambda item: item.update(state='closed'))


def _close_all_pod_hold_notices(store, *, exclude_id=None):
    from om_owner_requests import Requests
    requests = Requests(store)
    for row in requests.rows():
        ref = str(row.get('reference') or '')
        if (ref.startswith('notice:orca-pod-hold:') and row.get('kind') == 'notice'
                and row.get('state') != 'closed'
                and (exclude_id is None or row.get('id') != exclude_id)):
            requests.update(row['id'], lambda item: item.update(state='closed'))


def _record_hold(store, op_id, paused, until=None, adopted=()):
    """The hold in the operation record, before and after every change to it; raises when it cannot be written."""
    store.update(op_id, lambda o: o.update(hold={'paused': list(paused), 'until': until,
                                                 'adopted': [a['id'] for a in adopted]}))


def adoptable(store, op_id) -> tuple[list[dict], float | None, list[str]]:
    """The holds of earlier maintenance (a drain the owner asked for) this operation takes over, so one hold
    governs: their automations, the latest end any of them had (None: until a resume), and their ops."""
    taken, untils, ops = [], [], []
    for h in holds(store):
        if h['op'] == op_id:
            continue
        taken += [a for a in h['paused'] if a['id'] not in {t['id'] for t in taken}]
        untils.append(h['until'])
        ops.append(h['op'])
    until = None if not untils or None in untils else max(untils)
    return taken, until, ops


def mark_adopted(store, ops, op_id, now):
    """After this operation's hold records them: the earlier holds are its now (reopening twice is harmless)."""
    import om_admin_store as st
    for other in ops:
        try:
            store.update(other, lambda o: o['hold'].update(released={'by': 'adopted', 'into': op_id, 'at': now}))
            try:
                _close_hold_notice(store, other)
            except (OSError, ValueError, AttributeError):
                pass
        except (OSError, ValueError, KeyError, st.StoreError):
            pass


def _settle_hold(store, op_id, result, by, now, keep=(), *, close_notice: bool = True):
    """After a reopen: the hold keeps what could not be re-enabled (and `keep`); released when nothing is left."""
    def mutate(o):
        hold = o.get('hold') or {}
        left = list(keep) + list(result.get('still') or [])
        hold['paused'] = left
        hold.setdefault('attempts', []).append({'by': by, 'at': now, **{k: result[k] for k in ('enabled', 'left', 'failed')}})
        if not left:
            hold['released'] = {'by': by, 'at': now}
        o['hold'] = hold
    store.update(op_id, mutate)
    if close_notice and not (store.read(op_id).get('hold') or {}).get('paused'):
        try:
            _close_hold_notice(store, op_id)
        except (OSError, ValueError, AttributeError):
            pass


def release_holds(store, read, *, only_expired=False, by='resume', now=None,
                  check_authority=None, propagate_authority: bool = False, clock=None) -> list[dict]:
    """Release only through the current guarded operation, never an expiry actor.

    Failed enables remain held for explicit fresh authorization; monitor calls
    with only_expired are deliberately report-only and cannot reach reopen.
    """
    import om_admin_store as st
    # holds() contains only dev.orca.maintain operations. A deferred actor has
    # no current release admission, regardless of expiry or terminal state.
    if only_expired:
        return []
    import om_orca_window
    now = (clock() if callable(clock) else time.time()) if now is None else now
    maint_path = _maint_pod_hold_path(store)
    try:
        defer_combined = (
            maint_path is not None and not maint_path.exists() and _has_open_combined_pod_notice(store)
        )
    except (OSError, ValueError, AttributeError):
        defer_combined = True
    deferred_close_ops = []
    released = []
    for h in holds(store):
        result = reopen(read, h['paused'])
        row = dict({k: result[k] for k in ('enabled', 'left', 'failed')}, op=h['op'])
        try:
            _settle_hold(store, h['op'], result, by, now, close_notice=not defer_combined)
            if defer_combined and not (store.read(h['op']).get('hold') or {}).get('paused'):
                deferred_close_ops.append(h['op'])
        except om_orca_window.UNREADABLE:
            row['settled'] = False       # the native result stands; its record could not be updated
        released.append(row)
    if maint_path is not None and (by == 'resume' or maint_path.exists()):
        pod_rel = _release_maint_pod_hold(
            store, check_authority=check_authority, propagate_authority=propagate_authority, now=now, clock=clock,
        )
        if pod_rel.get('failed') or pod_rel.get('released') or pod_rel.get('expired_cleaned') or pod_rel.get('had_record'):
            released.append({
                'op': 'maint-pod-hold',
                'enabled': [],
                'left': [],
                'failed': ['Pod coordinator drain hold'] if pod_rel.get('failed') else [],
                'pod_hold': pod_rel,
            })
        if deferred_close_ops and (not pod_rel.get('failed') or maint_path.exists()):
            for op_id in deferred_close_ops:
                try:
                    _close_hold_notice(store, op_id, pod_verified_clear=not pod_rel.get('failed'))
                except (OSError, ValueError, AttributeError):
                    pass
    return released


_STEP_CLOCK = []


def root_binding(store, step):
    """Full fail-closed caller verification in the existing governed root unit.

    The credential service can deliver this instruction with records-only
    checks; it cannot launch the native observers in its own sandbox.
    """
    from om_admin import Admin, Refusal
    import om_admin_capabilities as caps
    from om_admin_store import admission_budget
    from om_orca_window import _director_standing_update, check_standing_update_proof
    from om_peer import Refusal as PeerRefusal
    budget = pre_stop_budget()
    try:
        op = store.read(step['op'])
        if (op.get('capability') != 'dev.orca.maintain' or op.get('args') != step.get('args')
                or op.get('plan_digest') != step.get('plan_digest')
                or (op.get('plan') or {}).get('facts') != step.get('facts')):
            raise Refusal('binding', 'The root instruction no longer matches its admitted plan.')
        check_standing_update_proof(op)
        scope = (admission_budget(seconds=budget.remaining(), check=budget.remaining)
                 if budget is not None else contextlib.nullcontext())
        with scope:
            wall = _STEP_CLOCK[-1] if _STEP_CLOCK else None
            Admin(store, **({'wall': wall} if wall is not None else {})).effect_binding(
                op, caps.get('dev.orca.maintain'), replan=True)
    except PeerRefusal as error:
        if budget is not None and error.code == 'admission_deadline':
            budget.expire()
        raise StepError('caller_binding', 'The current maintenance caller/source binding could not be verified.',
                        definite=True) from None
    except (Refusal, OSError, ValueError, KeyError):
        raise StepError('caller_binding', 'The current maintenance caller/source binding could not be verified.',
                        definite=True) from None
    if _director_standing_update(op):
        return op['verified_caller']['caller']
    return None


def automation_binding(store, step, window=None):
    """Last-port guard, including exact owed cleanup after the caller was stopped."""
    from om_admin_exec import StepError
    try:
        if window:
            import om_orca_window
            if om_orca_window.ended(window):
                from om_admin import Admin
                import om_orca_resume
                manifest = om_orca_resume.load(window['id'], root=store.root / 'orca-resume')
                if manifest.get('operation') != step['op']:
                    raise ValueError('The owed window belongs to another operation.')
                wall = _STEP_CLOCK[-1] if _STEP_CLOCK else None
                om_orca_resume.source_binding(Admin(store, **({'wall': wall} if wall is not None else {})), manifest)
                return
        root_binding(store, step)
    except (OSError, ValueError, KeyError) as error:
        raise StepError('caller_binding', 'The current authorization no longer permits an automation edit.',
                        definite=True) from None


def _drain_authorized_handles(window: dict | None, *, op_id: str | None,
                              invocation: str | None) -> frozenset[str] | None:
    """Return the pre-stop drain handles from a verified KillMode=process intent record, or None (fail closed).

    Used by rollback compensation (#1325 a3.6) so surviving terminals already authorized on the drain card do not
    block rollback of a failing replacement Orca release, while any unknown/new handle, same invocation,
    KillMode=mixed stop, or unreadable/tampered intent record still holds."""
    import om_admin_store as st

    if (not isinstance(window, dict)
            or not isinstance(window.get('path'), str) or not window['path']
            or not isinstance(window.get('digest'), str) or not window['digest']
            or not isinstance(window.get('id'), str) or not window['id']
            or not isinstance(op_id, str) or not op_id
            or not isinstance(invocation, str) or not invocation):
        return None
    path = pathlib.Path(window['path'])
    try:
        if path.parent.is_symlink():
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o400 or info.st_size > 1_048_576):
            return None
        with os.fdopen(fd, 'rb') as handle:
            fd = -1
            intent = json.loads(handle.read().decode('utf-8'))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    final_read = intent.get('final_read') if isinstance(intent, dict) else None
    if (not isinstance(intent, dict)
            or st.digest(intent) != window['digest']
            or intent.get('part') != 'intent'
            or intent.get('id') != window['id']
            or intent.get('operation') != op_id
            or intent.get('invocation') != invocation
            or intent.get('agents_survive') is not True
            or not isinstance(final_read, dict)
            or final_read.get('complete') is not True):
        return None
    recorded = intent.get('live_handles')
    if not isinstance(recorded, list) or not all(isinstance(h, str) and bool(h) for h in recorded):
        return None
    return frozenset(recorded)


def maintain_step(step, *, open_=None, read=None, store=None, sleep=time.sleep, clock=None) -> dict:
    """dev.orca.maintain, as root in its operation unit."""
    store = store or _store()
    source = contextlib.nullcontext()
    if (step.get('facts') or {}).get('action') == 'update':
        from om_orca_update import governed_vendor_source
        source = governed_vendor_source(lambda: check_preparation(store, step['op']))
    _STEP_CLOCK.append(clock or time.time)
    try:
        with source:
            return _maintain_step(step, read=read, store=store, sleep=sleep, clock=clock or time.time,
                                  wait_clock=clock or time.monotonic)
    finally:
        _STEP_CLOCK.pop()


def _maintain_step(step, *, read, store, sleep, clock, wait_clock) -> dict:
    from om_admin_exec import dispatch
    import om_admin_store as st
    import om_orca_window
    op_id = step.get('op')
    facts = step.get('facts') or {}
    args = step.get('args') or {}
    action = facts.get('action')
    if action not in ACTIONS or action != args.get('action'):
        _clear_restart_progress(store, op_id)
        raise StepError('plan', 'The plan names no Orca action; nothing was changed.')
    is_drain = args.get('drain') is True
    if is_drain and (action not in ('restart', 'update') or facts.get('drain') is not True):
        _clear_restart_progress(store, op_id)
        raise StepError('plan', 'The plan does not authorize a drained Orca stop; nothing was changed.', definite=True)
    try:
        _assert_no_stage_d_hold('orca.maintenance.' + action)
        original_read = read or owner_reader()
        op_id = step['op']
        boundary = {'crossed': False, 'before': None, 'effect': None, 'window': None, 'initial_window': None}
        budget = None

        def read(*words):
            if words[:2] == ('automations', 'edit'):
                if budget is not None and words[-1] == '--disabled':
                    with budget.scope():
                        automation_binding(store, step, boundary['window'])
                        budget.checkpoint()
                else:
                    automation_binding(store, step, boundary['window'])
            # Finish an issued automation edit with its ordinary receipt timeout.
            reply = original_read(*words)
            if action == 'update' and words[:2] == ('terminal', 'list'):
                grant.status_tabs = om_orca_window.status_tab_snapshot(reply)
            return reply
        requester = root_binding(store, step)
        grant = om_orca_window.LifecycleGrant(store, step)
        live(store, op_id)

        drain_binding = None
        if is_drain:
            op_record = store.read(op_id)
            drain_card = op_record.get('drain_card')
            drain_binding = drain_card.get('binding') if isinstance(drain_card, dict) else None
            if (not isinstance(drain_binding, dict) or not isinstance(drain_binding.get('digest'), str)
                    or drain_binding['digest'] != facts.get('drain_digest')):
                raise StepError('drain_card', 'The drain confirmation card binding is missing or mismatched; nothing was stopped.',
                                definite=True)
    except BaseException:
        _clear_restart_progress(store, op_id)
        raise

    def _compensation_reader():
        """Tightly scoped inverse-edit reader using durable operation-owned pause receipts only."""
        def compensate(*words):
            if words[:2] == ('automations', 'show') and len(words) == 3:
                return original_read(*words)
            if words[:2] == ('automations', 'edit') and len(words) == 4 and words[3] == '--enabled':
                aid = str(words[2])
                try:
                    state = store.state()
                    op = store.read(op_id)
                    hold = op.get('hold') if isinstance(op, dict) else None
                except (OSError, ValueError, KeyError, st.StoreError):
                    raise StepError('caller_binding', 'Could not verify durable pause receipt.', definite=True) from None
                if (state.get('mode') != 'normal' or state.get('epoch') != op.get('epoch')
                        or op.get('capability') != 'dev.orca.maintain'
                        or not isinstance(hold, dict) or not _valid_hold(hold)):
                    raise StepError('caller_binding', 'Administration stopped or epoch changed; inverse edit refused.',
                                    definite=True)
                adopted_ids = {str(x) for x in (hold.get('adopted') or [])}
                owned = [a for a in (hold.get('paused') or [])
                         if str(a['id']) == aid and str(a['id']) not in adopted_ids and _version_value(a.get('updatedAt'))]
                if not owned:
                    raise StepError('caller_binding', 'Automation is not an operation-owned pause receipt.', definite=True)
                return original_read(*words)
            raise StepError('caller_binding', 'Compensation reader permits only inverse --enabled edits of own pause receipts.',
                            definite=True)
        return compensate

    def verify_drain_stop(*, require_empty_replacement=False):
        """Re-verify the sealed drain card, freshness, and exact complete live session snapshot."""
        from om_admin import Admin, Refusal
        import om_admin_capabilities as caps
        from om_decisions import word_tap_fresh
        drain_budget = pre_stop_budget()
        row_box = [None]

        def read_drain_card(*, check_pod_hold=True):
            try:
                current = store.read(op_id)
                if check_pod_hold:
                    check_pod_drain_hold(store, current['drain_card']['id'], now=clock())
                    current = store.read(op_id)
                return Admin(store, wall=clock)._effect_drain_card(current, caps.get('dev.orca.maintain'))
            except (Refusal, OSError, ValueError, KeyError) as error:
                if isinstance(error, _PodHoldError) and error.reason == 'read_cleanup_unknown':
                    raise StepError('drain_card', str(error)[:240], definite=True) from None
                if drain_budget is not None:
                    drain_budget.remaining()
                raise StepError('drain_card', str(error)[:240], definite=True) from None

        def check_lock_free_authority():
            """Final stop-boundary durable revocations that never wait for the Store flock or a subprocess."""
            if drain_budget is not None:
                drain_budget.remaining()
            _assert_no_stage_d_hold('orca.maintenance.gate')
            if not require_empty_replacement:
                live(store, op_id, check_epoch=True)

        def recheck_before_post_settle_snapshot():
            if drain_budget is not None:
                drain_budget.remaining()
            if require_empty_replacement:
                grant.check()
                _assert_no_stage_d_hold('orca.maintenance.gate')
                return
            # Complete all blocking external reads and Store-lock checks strictly BEFORE the closing census snapshot.
            try:
                current = store.read(op_id)
                check_pod_drain_hold(store, current['drain_card']['id'], now=clock())
            except (Refusal, OSError, ValueError, KeyError) as error:
                if isinstance(error, _PodHoldError) and error.reason == 'read_cleanup_unknown':
                    raise StepError('drain_card', str(error)[:240], definite=True) from None
                if drain_budget is not None:
                    drain_budget.remaining()
                raise StepError('drain_card', str(error)[:240], definite=True) from None
            live(store, op_id, check_epoch=True)
            bind_before_stop()
            _assert_no_stage_d_hold('orca.maintenance.gate')
            row_box[0] = read_drain_card(check_pod_hold=False)

        if not require_empty_replacement:
            row_box[0] = read_drain_card(check_pod_hold=True)
        if drain_budget is not None:
            drain_budget.remaining()
        try:
            reader = probe_read if drain_budget is not None else read
            census = drain_census(reader, store=store, include_snapshot=True,
                                  sleep=sleep, clock=wait_clock,
                                  on_settled=recheck_before_post_settle_snapshot)
        except DrainCensusError as error:
            if drain_budget is not None:
                drain_budget.remaining()
            raise StepError('drain_census_unreliable', 'Orca session census could not be verified at the stop ('
                            + _clean(str(error), 180) + '); ask for a new drain card.', definite=True) from None
        # Fence durable revocations (cancel, epoch, admin stop, Maintenance hold) on BOTH clean and settled paths
        # without any blocking native read or Store flock wait after the closing snapshot.
        check_lock_free_authority()
        if require_empty_replacement:
            if not census['down']:
                if not census.get('invocation') or census.get('invocation') == boundary['before']:
                    raise StepError('drain_compensation_blocked',
                                    'The replacement Orca invocation already has live or unverified sessions; '
                                    'a newly authorized stop is required.', definite=True)
                live_handles = census['live_handles']
                if live_handles:
                    allowed = _drain_authorized_handles(
                        boundary.get('initial_window'), op_id=op_id, invocation=boundary['before'])
                    if allowed is None or not all(isinstance(h, str) and h in allowed for h in live_handles):
                        raise StepError('drain_compensation_blocked',
                                        'The replacement Orca invocation already has live or unverified sessions; '
                                        'a newly authorized stop is required.', definite=True)
            return census
        if not word_tap_fresh(row_box[0], clock()):
            raise StepError('drain_card', 'The DRAINED approval expired during the session census.', definite=True)
        if row_err := drain_census_mismatch(drain_binding, census):
            raise StepError('drain_sessions_changed', row_err, definite=True)
        return census

    if action == 'resume':
        def resume_read(*words):
            if words[:2] == ('automations', 'edit'):
                root_binding(store, step)
            return read(*words)

        def resume_guard():
            live(store, op_id, check_epoch=(getattr(store, 'root', None) is not None))
            root_binding(store, step)

        dispatch('orca:resume')
        maint_hold_path = _maint_pod_hold_path(store)
        pre_pod = _inspect_maint_pod_hold(store, now=clock()) if maint_hold_path is not None else {'state': 'none'}
        if pre_pod.get('state') == 'unknown' and not pre_pod.get('task_cleanup_unknown'):
            raise StepError('holds_unknown', 'OS could not read its Pod coordinator drain hold. Nothing was resumed.',
                            definite=True)
        had_maint_pod_hold = bool(
            (maint_hold_path and maint_hold_path.exists())
            or pre_pod.get('state') in ('active', 'partial')
        )
        try:
            released = release_holds(store, resume_read, clock=clock, check_authority=resume_guard, propagate_authority=True)
        except HoldsUnknown as error:   # raised before any reopen: nothing changed
            raise StepError('holds_unknown', str(error) + ' Nothing was resumed.', definite=True) from None
        pod_rows = [row for row in released if row.get('op') == 'maint-pod-hold']
        auto_rows = [row for row in released if row.get('op') != 'maint-pod-hold']
        pod_failed = any(row.get('failed') for row in pod_rows)
        if pod_failed or (had_maint_pod_hold and maint_hold_path and maint_hold_path.exists()):
            raise StepError('hold', 'OS could not release its Pod coordinator drain hold.', definite=True)
        # a3.9 / a4.1 / a7.2: Observe post-release Pod custody using live clock so any hold expiring
        # during the final status read is not reported as active.
        post_pod = _inspect_maint_pod_hold(store, clock=clock) if maint_hold_path is not None else {'state': 'none'}
        progress(store, op_id, phase='resumed')
        pod_released_agents = [a for row in pod_rows for a in ((row.get('pod_hold') or {}).get('released') or ())]
        pod_cleaned_expired = bool(pod_rows) and not pod_released_agents
        card_active = post_pod.get('state') == 'card'
        post_unknown = post_pod.get('state') == 'unknown'
        independent_agents = ([] if (card_active or post_unknown)
                              else [a for a in (post_pod.get('covered_agents') or ())
                                    if a not in (post_pod.get('active_agents') or ())])
        card_payload = {'state': 'card', 'agents': post_pod.get('card_agents') or []}
        unknown_payload = {'state': 'unknown', 'error': post_pod.get('error') or 'Pod hold readback unavailable'}
        if pod_rows:
            pod_detail = dict(pod_rows[-1]['pod_hold'])
            if card_active:
                pod_detail['card_active'] = card_payload
            elif post_unknown:
                pod_detail['post_readback'] = unknown_payload
            elif independent_agents:
                pod_detail['independent_holds'] = independent_agents
            extra_payload = {'pod_hold': pod_detail}
        elif card_active:
            extra_payload = {'pod_hold': card_payload}
        elif post_unknown:
            extra_payload = {'pod_hold': unknown_payload}
        else:
            extra_payload = {}
        if not auto_rows and not pod_rows:
            if card_active:
                return {'verdict': 'No standalone maintenance hold was active; Pod coordinator dispatch remains held by '
                                   'an active DRAINED confirmation card.',
                        'native': dict({'released': []}, **extra_payload),
                        'data': dict({'released': []}, **extra_payload)}
            if post_unknown:
                return {'verdict': 'No standalone maintenance hold was found to release, but final Pod coordinator hold '
                                   'readback was unavailable; check pod models status.',
                        'native': dict({'released': []}, **extra_payload),
                        'data': dict({'released': []}, **extra_payload)}
            return {'verdict': 'Nothing was held by OS; new Orca work is already open.', 'native': {'released': []},
                    'data': {'released': []}}
        if not auto_rows:
            if pod_released_agents:
                if card_active:
                    msg = ('OS released its standalone Pod coordinator drain hold ('
                           + ', '.join(pod_released_agents)
                           + '), but Pod coordinator dispatch remains held by an active DRAINED confirmation card; '
                             'no scheduled automation was paused.')
                elif post_unknown:
                    msg = ('OS released its standalone Pod coordinator drain hold ('
                           + ', '.join(pod_released_agents)
                           + '), but final Pod coordinator hold readback was unavailable; '
                             'no scheduled automation was paused.')
                elif independent_agents:
                    msg = ('OS released its standalone Pod coordinator drain hold ('
                           + ', '.join(pod_released_agents)
                           + '); no scheduled automation was paused, while independent Pod holds remain active ('
                           + ', '.join(independent_agents) + ').')
                else:
                    msg = ('Orca resumed Pod coordinator dispatch (' + ', '.join(pod_released_agents)
                           + '); no scheduled automation was paused.')
            else:
                if card_active:
                    msg = ('OS cleaned up its expired Pod coordinator drain receipt, but Pod coordinator dispatch '
                           'remains held by an active DRAINED confirmation card; no scheduled automation was paused.')
                elif post_unknown:
                    msg = ('OS cleaned up its expired Pod coordinator drain receipt, but final Pod coordinator hold '
                           'readback was unavailable; no scheduled automation was paused.')
                elif independent_agents:
                    msg = ('OS cleaned up its expired Pod coordinator drain receipt; no scheduled automation was '
                           'paused, while independent Pod holds remain active (' + ', '.join(independent_agents) + ').')
                else:
                    msg = ('OS cleaned up its expired Pod coordinator drain receipt; no scheduled automation was paused '
                           'and no active Pod hold remained.')
            return {'verdict': msg,
                    'native': dict({'released': released}, **extra_payload),
                    'data': dict({'released': released}, **extra_payload)}
        summary = merge(auto_rows)
        if pod_released_agents:
            pod_tail = ' and released its Pod coordinator drain hold (' + ', '.join(pod_released_agents) + ')'
        elif pod_cleaned_expired:
            pod_tail = ' and cleaned up its expired Pod coordinator drain receipt'
        else:
            pod_tail = ''
        if card_active:
            pod_tail += '; Pod coordinator dispatch remains held by an active DRAINED confirmation card'
        elif post_unknown:
            pod_tail += '; final Pod coordinator hold readback was unavailable'
        return {'verdict': 'Orca resumed its scheduled automations' + said(summary) + pod_tail + '.',
                'native': dict({'released': released}, **extra_payload),
                'data': dict({'released': released}, **extra_payload)}
    target = facts.get('target') or 'latest'
    if is_drain and interrupted():
        _clear_restart_progress(store, op_id)
        raise StepError('interrupted_recovery_required',
                        'An interrupted earlier Orca update requires separate recovery before a drained maintenance stop; '
                        'nothing was paused or stopped.', definite=True)
    wait_s = 60 * int(args.get('wait_minutes') or WAIT_MINUTES)
    wait_clock = wait_clock if action == 'update' else clock
    started, deadline = wait_clock(), clock() + wait_s
    if action == 'update':
        budget = WaitBudget(wait_s, wait_clock, lambda **fields: progress(store, op_id, deadline=deadline, **fields))
        grant.wait_budget = budget
    budget_scope = budget.scope if budget is not None else contextlib.nullcontext

    def probe_read(*words):
        budget.checkpoint()
        reply = read(*words)
        budget.remaining()
        return reply

    def census(caller):
        if budget is None:
            return inventory(read, probe=not is_drain, store=store, root_view=True)
        with budget.scope():
            budget.remaining()
            seen = inventory(probe_read, probe=not is_drain, store=store, root_view=True, requester=caller)
            budget.detail = describe(seen)
            budget.remaining()
            return seen

    def bind_before_stop():
        if budget is None:
            return root_binding(store, step)
        with budget.scope():
            budget.remaining()
            caller = root_binding(store, step)
            budget.remaining()
            return caller

    def expiry_verified():
        try:
            return not budget.stop_started and not grant.crossed and not interrupted()
        except om_orca_window.UNREADABLE:
            return False

    unrecorded = None                    # (outcome, recovery, passed, error): Orca restarted, acceptance not recorded
    try:
        if budget is not None and not interrupted():
            with budget.scope():
                current = already(target)
                budget.remaining()
            if current:
                _clear_restart_progress(store, op_id)
                return {'verdict': 'Orca is already at ' + current + ', the ' + target + ' release: nothing to install, '
                                   'nothing was paused or restarted.',
                        'native': {'action': 'current', 'version': current}, 'data': {'version': current}}
        if is_drain:
            with budget_scope():
                verify_drain_stop()
        inv = census(requester)
        progress(store, op_id, phase='holding', detail=describe(inv), deadline=deadline)
        bind_before_stop()
        dispatch('orca:hold')
        adopted, adopted_until, earlier = adoptable(store, op_id)
        known = {a['id'] for a in adopted}
        if budget is not None:
            budget.detail = 'Pausing Orca automations before the update.'
            budget.remaining()
    except WaitExpired as error:
        verified = expiry_verified()
        if verified:
            _clear_restart_progress(store, op_id)
        tail = ' Nothing was paused or restarted.' if verified else ''
        raise StepError(error.code, str(error) + tail, definite=verified) from None
    except BaseException:
        _clear_restart_progress(store, op_id)
        raise
    try:
        _record_hold(store, op_id, adopted, adopted_until, adopted)
    except (OSError, ValueError, st.StoreError):
        _clear_restart_progress(store, op_id)
        raise StepError('hold', 'OS could not record the hold, so it paused nothing and restarted nothing.',
                        definite=True) from None
    try:
        mark_adopted(store, earlier, op_id, clock())
    except BaseException:
        _clear_restart_progress(store, op_id)
        raise
    recovered = None
    own = []
    comp_read = _compensation_reader() if is_drain else read
    pause_failed = False
    skip_compensation = False
    has_disk_store = getattr(store, 'root', None) is not None
    own_pod_hold = False
    try:
        try:
            if budget is not None:
                budget.checkpoint()
            own = pause(
                read, [a for a in inv['automations'] if a['id'] not in known],
                before=bind_before_stop,
                after=lambda paused: _record_hold(store, op_id, adopted + paused, adopted_until, adopted),
                undo_read=comp_read,
                on_abort=lambda paused: _record_hold(store, op_id, adopted + paused, adopted_until, adopted),
            )
        except PauseFailed as e:
            pause_failed = True
            _clear_restart_progress(store, op_id)
            if e.still:
                _record_hold(store, op_id, adopted + e.still, adopted_until, adopted)
            else:
                _keep_adopted(store, op_id, adopted, adopted_until)
            tail = ' Nothing was restarted.' if budget is None else ''
            raise StepError('hold', str(e) + tail, definite=not e.still)
        _record_hold(store, op_id, adopted + own, adopted_until, adopted)
        hold_s = 60 * int(args.get('hold_minutes') or HOLD_MINUTES)
        pod_hold = {'state': 'skipped', 'agents': []}

        def write_guard():
            live(store, op_id, check_epoch=has_disk_store)
            bind_before_stop()
            if budget is not None:
                budget.checkpoint()
            elif clock() >= deadline:
                raise StepError('blocked', describe(inv) + ' OS waited ' + str(wait_s // 60) + ' minutes.',
                                definite=True)

        if action == 'drain':
            pod_hold = _acquire_maint_pod_hold(store, op_id, max(wait_s, hold_s) + 300,
                                               check_authority=write_guard, clock=clock,
                                               required_until=deadline)
            own_pod_hold = pod_hold.get('state') == 'held' and not pod_hold.get('adopted')
            # Re-run the busy census AFTER the Pod dispatch hold is active so work started during hold setup is seen.
            inv = census(bind_before_stop())

        prog_title = 'Updating Orca' if action == 'update' else 'Restarting Orca'
        waited_notified = False
        for _attempt in range(3):
            while not is_drain and not safe(inv):
                live(store, op_id)
                if not waited_notified and action in ('restart', 'update'):
                    _emit_restart_progress(store, op_id, title=prog_title,
                                           steps=['⏳ Waiting for running work to finish'], kind='orca')
                    waited_notified = True
                if budget is None:
                    if clock() >= deadline:
                        raise StepError('blocked', describe(inv) + ' OS waited ' + str(wait_s // 60) + ' minutes.',
                                        definite=True)
                    progress(store, op_id, phase='waiting', detail=describe(inv), deadline=deadline)
                    sleep(TICK_S)
                else:
                    budget.checkpoint(describe(inv))
                    sleep(min(TICK_S, budget.remaining()))
                    live(store, op_id)
                inv = census(bind_before_stop())
            if budget is not None:
                budget.remaining()
            if action == 'drain':
                import math
                bind_before_stop()
                now_done = clock()
                until = now_done + hold_s
                if adopted_until is not None and adopted_until > until:
                    until = adopted_until
                # a4.2: Maintain native coverage through at least `max(until, deadline)` while a retry
                # remains possible so a short hold_minutes never lapses during a longer wait_minutes retry.
                refresh_until = max(until, deadline)
                pod_hold = _acquire_maint_pod_hold(
                    store, op_id, max(60, math.ceil(refresh_until - math.floor(now_done))),
                    check_authority=write_guard, clock=clock, required_until=refresh_until,
                )
                if pod_hold.get('state') == 'held' and not pod_hold.get('adopted'):
                    own_pod_hold = True
                # Run the final verified idle census, then reconcile owned native TTL down to `until` when
                # hold_minutes < wait_minutes (a5.3), and serialize the final Pod custody validation + held commit
                # under the card handoff lock (a2.1) so no DRAINED card can take over between read and commit.
                if pod_hold.get('state') != 'skipped':
                    live(store, op_id, check_epoch=has_disk_store)
                    inv = census(bind_before_stop())
                    if not safe(inv):
                        retry_check = _inspect_maint_pod_hold(store, now=clock())
                        retry_cov = retry_check.get('covered_until')
                        if (retry_check.get('state') in ('unknown', 'card')
                                or (retry_check.get('missing_agents') or ())
                                or len(retry_check.get('covered_agents') or ()) != len(POD_DRAIN_AGENTS)
                                or (isinstance(retry_cov, (int, float)) and retry_cov < deadline)):
                            raise StepError('hold', 'Pod coordinator drain hold coverage cannot cover the remaining wait deadline.',
                                            definite=False, data={'pod_hold_uncertain': True})
                        continue
                    if pod_hold.get('state') == 'held' and until < refresh_until:
                        now_reconcile = clock()
                        pod_hold = _acquire_maint_pod_hold(
                            store, op_id, max(60, math.ceil(until - math.floor(now_reconcile))),
                            check_authority=write_guard, clock=clock, required_until=until,
                        )
                        reconcile_cov = pod_hold.get('covered_until')
                        live(store, op_id, check_epoch=has_disk_store)
                        inv = census(bind_before_stop())
                        # a6.1: Fail closed if the shortened native TTL already expired during the second census.
                        if isinstance(reconcile_cov, (int, float)) and clock() >= reconcile_cov:
                            raise StepError('hold', 'Pod coordinator drain hold coverage lapsed during post-reconciliation census.',
                                            definite=False, data={'pod_hold_uncertain': True})
                        if not safe(inv):
                            # a7.1: Enforce reconcile_cov at the native write boundary inside renewal so a hold
                            # expiring during the renewal's Pod status read aborts instead of reacquiring after a gap.
                            def rext_guard():
                                write_guard()
                                if isinstance(reconcile_cov, (int, float)) and clock() >= reconcile_cov:
                                    raise StepError('hold', 'Pod coordinator drain hold coverage lapsed before late-work renewal.',
                                                    definite=False, data={'pod_hold_uncertain': True})

                            now_rext = clock()
                            rext_until = max(until, deadline)
                            pod_hold = _acquire_maint_pod_hold(
                                store, op_id, max(60, math.ceil(rext_until - math.floor(now_rext))),
                                check_authority=rext_guard, clock=clock, required_until=rext_until,
                            )
                            continue
                import om_core as c_lock
                handoff_lock = c_lock.lock(str(store.root / 'drain-pod-hold.lock')) if has_disk_store else contextlib.nullcontext()
                with handoff_lock:
                    final_cov = None
                    if pod_hold.get('state') != 'skipped':
                        live(store, op_id, check_epoch=has_disk_store)
                        bind_before_stop()
                        # a6.1: Pass live clock so expiry is evaluated AFTER the blocking Pod status read.
                        final_check = _inspect_maint_pod_hold(store, clock=clock)
                        final_cov = final_check.get('covered_until')
                        all_three_covered = (
                            final_check.get('state') not in ('unknown', 'card')
                            and not (final_check.get('missing_agents') or ())
                            and len(final_check.get('covered_agents') or ()) == len(POD_DRAIN_AGENTS)
                        )
                        if not all_three_covered or (pod_hold.get('state') == 'held' and final_check.get('state') != 'active'):
                            raise StepError('hold', 'Pod coordinator drain hold coverage is incomplete after final census.',
                                            definite=False, data={'pod_hold_uncertain': True})
                        if isinstance(final_cov, (int, float)) and final_cov < until:
                            raise StepError('hold', 'Pod coordinator drain hold coverage expired before the requested window.',
                                            definite=False, data={'pod_hold_uncertain': True})
                        if pod_hold.get('state') == 'held':
                            rec_now = final_check.get('record')
                            if not isinstance(rec_now, dict) or rec_now.get('op') != op_id:
                                raise StepError('hold', 'Pod coordinator drain hold custody changed before final commit.',
                                                definite=False, data={'pod_hold_uncertain': True})
                    # a1.4 / a6.1: Recheck authority, wait deadline, and proven Pod hold expiry under the Store lock.
                    write_guard()
                    now_held = clock()
                    detail_held = describe(inv)

                    def commit_held(o):
                        if has_disk_store:
                            st_state = store.state()
                            if st_state.get('mode') != 'normal':
                                raise StepError('stopped', 'Administration stopped before recording held phase.', definite=True)
                            if st_state.get('epoch') != o.get('epoch'):
                                raise StepError('epoch', 'Administration epoch changed before recording held phase.', definite=True)
                        if o.get('state') in ('cancel-requested', 'cancelled'):
                            raise StepError('cancelled', 'Cancelled by j3w1 before recording held phase.', definite=True)
                        if budget is not None:
                            budget.remaining()
                        elif clock() >= deadline:
                            raise StepError('blocked', detail_held + ' OS waited ' + str(wait_s // 60) + ' minutes.',
                                            definite=True)
                        now_commit = clock()
                        if pod_hold.get('state') != 'skipped' and (
                                now_commit >= until
                                or (isinstance(final_cov, (int, float)) and now_commit >= final_cov)):
                            raise StepError('hold', 'Pod coordinator drain hold expired before recording held phase.',
                                            definite=False, data={'pod_hold_uncertain': True})
                        o['hold'] = {'paused': list(adopted + own), 'until': until,
                                     'adopted': [a['id'] for a in adopted]}
                        o['progress'] = {'phase': 'held', 'at': now_held, 'detail': detail_held, 'until': until}

                    try:
                        store.update(op_id, commit_held)
                    except StepError:
                        raise
                    except (OSError, ValueError, KeyError, st.StoreError) as error:
                        # a2.6 / a3.6: Prove phase='held' can no longer be read before compensating.
                        # If we cannot confirm or clear a potentially committed 'held' write, skip compensation
                        # so native holds remain consistent with the residual 'held' marker.
                        try:
                            op_after = store.read(op_id)
                        except (OSError, ValueError, KeyError, st.StoreError):
                            skip_compensation = True
                        else:
                            if isinstance(op_after, dict) and (op_after.get('progress') or {}).get('phase') == 'held':
                                try:
                                    store.update(op_id, lambda o: o['progress'].update(phase='aborting')
                                                 if isinstance(o.get('progress'), dict) else None)
                                except (OSError, ValueError, KeyError, st.StoreError):
                                    skip_compensation = True
                        raise StepError('progress', 'OS could not record the held phase (' + _clean(str(error), 120) + ').',
                                        definite=False, data={'pod_hold_uncertain': True}) from None
                names = [a['name'] for a in adopted + own]
                minutes = int(round((until - now_done) / 60))
                return {'verdict': 'Nothing in Orca is busy now. ' + describe(inv) + (
                            ' Its scheduled automations stay paused (' + ', '.join(names[:5]) + ') until you resume. '
                            'The recorded ' + str(minutes) + '-minute hold time does not authorize an automatic release.' if names else
                            ' No scheduled automation was enabled, so nothing needed pausing.'),
                        'native': {'held_until': until, 'paused': names, 'pod_hold': pod_hold},
                        'data': {'inventory': inv, 'paused': adopted + own, 'held_until': until, 'pod_hold': pod_hold}}

            recorded_effect = None

            def record_drain_restart(snapshot):
                nonlocal recorded_effect
                from om_decisions import drain_names
                detail = 'Draining exact ' + str(len(drain_names(snapshot)[0])) + ' live session(s) under verified DRAINED card.'
                boundary['before'] = snapshot.get('invocation') if not snapshot['down'] else _service().get('InvocationID')
                if budget is not None:
                    budget.remaining()
                _required_progress(store, op_id, phase='restarting', detail=detail, before=boundary['before'],
                                   journal_before=_journal_id())
                now_stop = clock()
                _refresh_restart_progress(store, op_id, now=now_stop, before_invocation=boundary['before'])
                pre_steps = ['✅ Everything saved', '✅ Update ready'] if action == 'update' else ['✅ Everything saved']
                _emit_restart_progress(store, op_id, title=prog_title, steps=pre_steps,
                                       back_by_ts=now_stop + RESTART_SUPPRESS_MAX_S, kind='orca')
                boundary['crossed'] = True
                if budget is not None:
                    budget.restarting = True
                    recorded_effect = boundary['effect']

            def gate(*, capture_window=True, final=False):
                """At the exact stop: work is idle or the exact drain census matches."""
                nonlocal recorded_effect
                from om_admin_fam_pod import Native
                from om_orca_resume import capture_coordinators

                if grant.crossed:
                    grant.check()
                    if is_drain:
                        _assert_no_stage_d_hold('orca.maintenance.gate')
                        snapshot = verify_drain_stop(require_empty_replacement=True)
                        if capture_window and boundary['effect']:
                            boundary['window'] = om_orca_window.begin(
                                operation=op_id, effect=boundary['effect'], kind='restart',
                                authorization=om_orca_window.maintenance(store, op_id),
                                snapshot=snapshot, clock=clock)
                            if boundary['window']:
                                grant.seal(boundary['window'])
                            gate.expected_snapshot = snapshot
                        elif final:
                            match_stop_snapshot(snapshot)
                        return boundary['window'] if capture_window else None
                    if capture_window and boundary['effect']:
                        boundary['window'] = om_orca_window.step(
                            lambda: om_orca_window.maintenance(store, op_id), 'restart', op_id, boundary['effect'])
                        if boundary['window']:
                            grant.seal(boundary['window'])
                    return boundary['window'] if capture_window else None
                live(store, op_id)
                if budget is not None:
                    budget.checkpoint('Checking Orca work before the stop.')
                caller = bind_before_stop()
                if is_drain:
                    if not capture_window:
                        _assert_no_stage_d_hold('orca.maintenance.gate')
                        snapshot = verify_drain_stop()
                        if final:
                            match_stop_snapshot(snapshot)
                        elif budget is not None and recorded_effect != boundary['effect']:
                            record_drain_restart(snapshot)
                        return None
                    snapshot = verify_drain_stop()
                    if budget is None or recorded_effect != boundary['effect']:
                        record_drain_restart(snapshot)
                    # Re-check blocking authority BEFORE final terminal+cgroup snapshot, then seal from THAT snapshot.
                    live(store, op_id)
                    bind_before_stop()
                    capture_diagnostics = {} if boundary['effect'] else None
                    lead_settings = (capture_coordinators(Native('os'), diagnostics=capture_diagnostics)
                                     if boundary['effect'] else {})
                    _assert_no_stage_d_hold('orca.maintenance.gate')
                    final_census = verify_drain_stop()
                    if capture_window and boundary['effect'] and not final_census['down']:
                        try:
                            begin_kw = {}
                            if lead_settings:
                                begin_kw['lead_settings'] = lead_settings
                            if capture_diagnostics is not None:
                                begin_kw['capture_diagnostics'] = capture_diagnostics
                            boundary['window'] = om_orca_window.begin(
                                operation=op_id, effect=boundary['effect'], kind='restart',
                                authorization=om_orca_window.maintenance(store, op_id),
                                snapshot=final_census, clock=clock,
                                **begin_kw)
                            if budget is not None:
                                budget.remaining()
                            if not boundary['window']:
                                raise StepError('drain_window', 'Could not seal the exact drain Orca window; nothing was stopped.',
                                                definite=True)
                            if boundary['initial_window'] is None:
                                boundary['initial_window'] = boundary['window']
                            grant.seal(boundary['window'])
                        except Exception as error:
                            if budget is not None and not isinstance(error, WaitExpired):
                                budget.remaining()
                            raise
                        if budget is not None:
                            budget.remaining()
                    gate.expected_snapshot = final_census if not final_census['down'] else None
                    return boundary['window'] if capture_window else None
                again = census(caller)
                if not safe(again):
                    raise Busy(describe(again))
                with budget_scope():
                    # The updater writes 'stopping' after gate.check(), even if Orca is already down.
                    # Later checks for this effect must retain the invocation and journal from before that write.
                    if budget is None or recorded_effect != boundary['effect']:
                        boundary['before'] = _service().get('InvocationID')
                        if budget is not None:
                            budget.remaining()
                        _required_progress(store, op_id, phase='restarting', detail=describe(again),
                                           before=boundary['before'], journal_before=_journal_id())
                        now_stop = clock()
                        _refresh_restart_progress(store, op_id, now=now_stop, before_invocation=boundary['before'])
                        pre_steps = (['✅ Everything saved', '✅ Update ready'] if action == 'update'
                                     else ['✅ Everything saved'])
                        _emit_restart_progress(store, op_id, title=prog_title, steps=pre_steps,
                                               back_by_ts=now_stop + RESTART_SUPPRESS_MAX_S, kind='orca')
                        boundary['crossed'] = True
                        if budget is not None:
                            budget.restarting = True
                            recorded_effect = boundary['effect']
                    if capture_window and boundary['effect']:
                        # Before sealing, the capture and the closing census can still refuse this stop.
                        capture_diagnostics = {}
                        lead_settings = capture_coordinators(Native('os'), diagnostics=capture_diagnostics)
                        with om_orca_window.capture_diagnostics_scope(capture_diagnostics):
                            boundary['window'] = om_orca_window.step(
                                lambda: om_orca_window.maintenance(store, op_id),
                                'restart', op_id, boundary['effect'],
                                **({'lead_settings': lead_settings} if lead_settings else {}))
                        if budget is None and boundary['window']:
                            grant.seal(boundary['window'])
                # Capture/provider reads may block; observe work again after them.
                final = census(caller)
                if not safe(final):
                    raise Busy(describe(final))
                bind_before_stop()
                _assert_no_stage_d_hold('orca.maintenance.gate')
                if budget is not None:
                    budget.remaining()
                    if capture_window and boundary['window']:
                        grant.seal(boundary['window'])
                        budget.remaining()
                return boundary['window'] if capture_window else None

            def match_stop_snapshot(current):
                sealed = gate.expected_snapshot
                if (sealed is None or current['down'] or current['digest'] != sealed['digest']
                        or current['control_group'] != sealed['control_group']):
                    raise StepError('drain_sessions_changed',
                                    'Live Orca sessions changed after sealing the stop manifest; nothing was stopped. '
                                    'Ask for a new card.', definite=True)

            gate.check = lambda: gate(capture_window=False)
            gate.stop_check = lambda: gate(capture_window=False, final=True)
            gate.lifecycle = grant
            gate.window = gate
            gate.drain = is_drain
            gate.expected_snapshot = None

            try:
                if recovered is None and interrupted():
                    boundary['effect'] = 'orca:recover'
                    with budget_scope():
                        recovered = recover(gate)      # CURRENT admission covers the interrupted recovery too
                    if inv.get('down'):
                        # Orca was down when the window opened: pause what is enabled now that it runs again.
                        back = inventory(read, store=store, root_view=True)
                        known = {a['id'] for a in adopted + own}
                        own += pause(read, [a for a in back['automations'] if a['id'] not in known],
                                     before=lambda: automation_binding(store, step, boundary['window']),
                                     after=lambda paused: _record_hold(store, op_id, adopted + own + paused,
                                                                      adopted_until, adopted),
                                     undo_read=comp_read)
                        _record_hold(store, op_id, adopted + own, adopted_until, adopted)
                boundary['effect'] = 'orca:' + action
                if action == 'restart':
                    outcome = (recovered if recovered and recovered.get('restarted', True) else None) or restart(gate)
                else:
                    with budget.scope():
                        budget.checkpoint('Preparing the Orca update before the stop.')
                        _emit_restart_progress(store, op_id, title=prog_title,
                                               steps=['✅ Everything saved', '⏳ Preparing Orca update'], kind='orca')
                        outcome = update(target, gate)
                    if recovered and recovered.get('restarted', True):
                        outcome['recovered_first'] = True
                prune = getattr(grant, 'status_prune', None)
                if isinstance(prune, dict):
                    outcome['status_prune'] = prune
                break
            except Busy as e:
                # Work arrived at the last moment: wait for it again, within the same deadline.
                detail = 'Work started just before the restart: ' + str(e)
                if budget is None:
                    progress(store, op_id, phase='waiting', detail=detail)
                    inv = census(None)
                else:
                    budget.checkpoint(detail)
                    if grant.state() is not None:
                        raise StepError('busy', str(e), definite=True) from None
                    inv = census(bind_before_stop())
        else:
            if action == 'drain':
                raise StepError('busy', 'Orca kept getting new work during the drain hold refresh.', definite=True)
            tail = '; nothing was restarted.' if budget is None else '.'
            raise StepError('busy', 'Orca kept getting new work at the moment of the restart' + tail, definite=True)
        # Orca restarted. Until its acceptance is recorded, no failure may reach the compensating give-back below:
        # each one keeps the hold and is read back after the window closes (D14-A01/B15-1 and its class).
        recovery = passed = None
        try:
            _window_end(boundary['window'])
            recovery = _recovery(boundary['window'])
            if recovery == 'unverified':
                try:
                    _recovery_unknown_notice(store, op_id, boundary['window'])
                except Exception:
                    pass                 # the verdict still says it; the notice is informational
            progress(store, op_id, phase='verifying')
            if not (isinstance(outcome, dict) and outcome.get('action') == 'current' and not outcome.get('recovered_first')):
                post_steps = ['✅ Everything saved', *(('✅ Update ready',) if action == 'update' else ()),
                              '✅ Orca restarted', '⏳ Bringing seats back']
                _emit_restart_progress(store, op_id, title=prog_title, steps=post_steps, kind='orca')
            try:
                verified = verify(outcome)
            except Exception as error:   # final checks that cannot run are a failed acceptance, never compensation
                verified = {'server': 'FAIL: the final checks could not run (' + type(error).__name__ + ')',
                            'policy': None}
            if not isinstance(verified, dict):
                verified = {'server': 'FAIL: the final checks gave no result', 'policy': None}
            passed = accepted(verified)
            if passed:
                _required_progress(store, op_id, phase='accepted')
        except BaseException as error:
            unrecorded = (outcome, recovery, passed, error)
        else:
            if not passed:
                failed_acceptance = (outcome, verified, recovery)
            else:
                def reopen_guard():
                    live(store, op_id, check_epoch=has_disk_store)
                    automation_binding(store, step, boundary['window'])
                try:
                    reopened = merge(release_holds(store, read, by='reopen', check_authority=reopen_guard, clock=clock))
                except HoldsUnknown:
                    reopened = dict(merge([]), unknown=True)
                if isinstance(outcome, dict) and outcome.get('action') == 'current' and not outcome.get('recovered_first'):
                    _clear_restart_progress(store, op_id)
                progress(store, op_id, phase='done')
                return {'verdict': verdict(outcome, verified, reopened, recovery=recovery),
                        'native': dict(outcome, verified=verified),
                        'data': {'outcome': outcome, 'verified': verified, 'reopened': reopened, 'recovery': recovery,
                                 'waited_s': int(wait_clock() - started)}}
    except BaseException as e:
        if pause_failed or skip_compensation:
            raise
        _window_end(boundary['window'])  # recorded only when the stopped invocation is gone
        # The window ends either way: what this operation paused comes back; an adopted drain stays held.
        def comp_guard():
            """Guarded inverse-effect check for this aborting op's own Pod hold (allows cancel-requested ops)."""
            _assert_no_stage_d_hold('orca.maintenance')
            try:
                st_state = store.state()
                op_rec = store.read(op_id)
            except (OSError, ValueError, KeyError, st.StoreError):
                raise StepError('caller_binding', 'Could not verify durable authority for compensation.', definite=True) from None
            if (st_state.get('mode') != 'normal'
                    or (has_disk_store and st_state.get('epoch') != op_rec.get('epoch'))
                    or op_rec.get('capability') != 'dev.orca.maintain'):
                raise StepError('caller_binding', 'Administration stopped or epoch changed; Pod hold release refused.',
                                definite=True)

        pod_task_unknown = isinstance(getattr(e, 'data', None), dict) and e.data.get('task_cleanup_unknown') is True
        release_own_pod = own_pod_hold
        pod_intent_unreadable = False
        if not release_own_pod and not pod_task_unknown and action == 'drain' and has_disk_store:
            try:
                intent_rec = _maint_pod_hold_record(store)
                if isinstance(intent_rec, dict) and intent_rec.get('op') == op_id:
                    release_own_pod = True
                elif intent_rec is not None and not isinstance(intent_rec, dict):
                    pod_intent_unreadable = True
            except (OSError, ValueError, TypeError, st.StoreError):
                pod_intent_unreadable = True
        reopened = _give_back(store, op_id, comp_read, adopted, adopted_until, now=clock(),
                              check_authority=comp_guard, release_pod=release_own_pod, clock=clock)
        if (pod_intent_unreadable or pod_task_unknown) and 'Pod coordinator drain hold' not in reopened['failed']:
            reopened['failed'].append('Pod coordinator drain hold')
        pod_cleanup_uncertain = pod_intent_unreadable or ('Pod coordinator drain hold' in (reopened.get('failed') or ()))
        pod_err_uncertain = isinstance(getattr(e, 'data', None), dict) and e.data.get('pod_hold_uncertain') is True
        pod_uncertain = pod_cleanup_uncertain or (pod_err_uncertain and not release_own_pod)
        expired = isinstance(e, WaitExpired)
        unsettled = isinstance(e, StepError) and e.code == 'journal_unsettled'
        if budget is None:
            before_restart = not boundary['crossed'] or _unchanged(boundary['before'])
        elif expired:
            before_restart = expiry_verified()
        else:
            try:
                before_restart = not unsettled and (not boundary['crossed'] or (
                    not budget.stop_started and not grant.crossed and _unchanged(boundary['before'])))
            except om_orca_window.UNREADABLE:
                before_restart = False
        claim = budget is None or (expired and before_restart)
        tail = _give_back_words(reopened, adopted, claim and action != 'drain')
        if before_restart and not (recovered and recovered.get('restarted', True)):
            _clear_restart_progress(store, op_id)
        if recovered and not unsettled:
            if recovered.get('restarted', True):
                tail = (' An interrupted earlier update was rolled back first, so Orca restarted on '
                        + str(recovered.get('version')) + '; the requested ' + action + ' did not run.'
                        + tail.replace(' Nothing was restarted.', ''))
                if isinstance(e, StepError):
                    raise StepError(e.code, str(e).rstrip('.') + '.' + tail,
                                    definite=(e.definite and not pod_uncertain)) from None
            elif not boundary['crossed'] or before_restart:
                _clear_restart_progress(store, op_id)
                tail = (' An interrupted earlier update that had not stopped Orca was settled on '
                        + str(recovered.get('version')) + ' without restarting it; the requested '
                        + action + ' did not run.' + tail)
                if isinstance(e, StepError):
                    raise StepError(e.code, str(e).rstrip('.') + '.' + tail,
                                    definite=(e.definite and not pod_uncertain)) from None
        if expired or unsettled:
            raise StepError(e.code, str(e).rstrip('.') + '.' + tail,
                            definite=(before_restart and not pod_uncertain)) from None
        if boundary['crossed'] and not before_restart:
            raise                        # The updater's error and readback retain their own certainty.
        if isinstance(e, StepError):
            definite_val = (not pod_uncertain) and (e.code != 'progress' or e.definite)
            raise StepError(e.code, str(e).rstrip('.') + '.' + tail, definite=definite_val) from None
        if isinstance(e, Exception):     # nothing disruptive happened: a definite failure
            raise StepError('failed', _clean(str(e), 240).rstrip('.') + '.' + tail, definite=not pod_uncertain) from None
        raise
    finally:
        grant.close()
    if unrecorded is not None:
        outcome, recovery, passed, error = unrecorded
        if not isinstance(error, Exception):
            raise error                  # an interrupt or exit: the hold stays, nothing was given back
        try:
            head = head_words(outcome)
        except Exception:
            head = 'Orca restarted'
        raise StepError('progress', head + (' and its final checks passed, but OS could not record that' if passed else
                                            ', but OS could not complete its final checks')
                        + ', so the outcome is read back.' + recovery_words(recovery) + ' Its scheduled automations '
                        'stay paused until a freshly authorized resume: ask the Director to "resume Orca automations".',
                        definite=False) from None
    # Otherwise only a failed final acceptance reaches here. Its result is known (the checks failed), so the failure is
    # definite; nothing is reopened, and the hold stays for the monitor's report and a fresh resume.
    outcome, verified, recovery = failed_acceptance
    progress(store, op_id, phase='verify_failed', detail='server: ' + str(verified.get('server')) + '; policy: '
             + str(verified.get('policy')))
    raise StepError('verify_failed', head_words(outcome) + ', but its final checks did not pass (server: '
                    + str(verified.get('server')) + '; policy: ' + str(verified.get('policy'))
                    + '); sudo omctl host orca status shows the details.' + recovery_words(recovery)
                    + ' Its scheduled automations stay paused until a freshly authorized resume: ask the Director to '
                    '"resume Orca automations".', definite=True)


def _window_end(window) -> None:
    """The stopped and after parts of this operation's Orca window, once the stopped invocation is gone."""
    import om_orca_window
    if om_orca_window.stopped(window):
        om_orca_window.after_ready(window)


def _keep_adopted(store, op_id, adopted, until):
    import om_admin_store as st
    try:
        if adopted:
            _record_hold(store, op_id, adopted, until, adopted)
        else:
            store.update(op_id, lambda o: o.update(hold=dict(o.get('hold') or {}, paused=[],
                                                            released={'by': 'abort', 'at': time.time()})))
    except (OSError, ValueError, st.StoreError):
        pass


def _give_back(store, op_id, read, adopted, adopted_until, now, *, check_authority=None,
               release_pod: bool | None = None, clock=None) -> dict:
    """At the end of a failed window: re-enable what this operation paused itself; keep an adopted drain."""
    import om_admin_store as st
    import om_orca_window
    try:
        op = store.read(op_id)
        # The hold was recorded before the first pause: a missing or malformed one is unknown, never 'nothing paused'.
        if not isinstance(op, dict) or not isinstance(op.get('hold'), dict) or not _valid_hold(op['hold']):
            raise ValueError('hold record missing or malformed')
        hold = op.get('hold') or {}
    except om_orca_window.UNREADABLE:
        merged = dict(merge([]), unknown=True)
    else:
        ids = {a['id'] for a in adopted}
        own = [a for a in hold.get('paused') or [] if a['id'] not in ids]
        result = reopen(read, own)
        try:
            _settle_hold(store, op_id, result, 'abort', now, keep=adopted)
            if adopted:
                store.update(op_id, lambda o: o['hold'].update(until=adopted_until))
            store.update(op_id, lambda o: o['progress'].update(phase='aborted')
                         if isinstance(o.get('progress'), dict) and o['progress'].get('phase') in ('held', 'aborting') else None)
        except (OSError, ValueError, KeyError, st.StoreError):
            pass
        merged = merge([result])
    should_release_pod = (not adopted) if release_pod is None else bool(release_pod)
    if should_release_pod:
        pod_rel = _release_maint_pod_hold(store, op_id=op_id, check_authority=check_authority, now=now, clock=clock)
        if pod_rel.get('failed'):
            merged['failed'].append('Pod coordinator drain hold')
    return merged


def _give_back_words(reopened, adopted, nothing_restarted):
    return (' Nothing was restarted.' if nothing_restarted else '') + (
        ' OS could not read its hold, so its automations may still be paused (check with sudo omctl host '
        'orca status --json)' if reopened.get('unknown') else
        ' The earlier drain stays held' if adopted else
        ' Its automations are back' if not reopened['failed'] else ' Its automations are partly back') \
        + said(reopened) + '.'


def _unchanged(before) -> bool:
    """After the gate: Orca still runs the invocation from before it, and no update stopped half way."""
    service = _service()
    return bool(before) and service.get('ActiveState') == 'active' and service.get('InvocationID') == before \
        and not interrupted()


def _journal_id():
    """The updater journal id before the stop; an unreadable journal refuses the stop (X2), never reads as none."""
    import om_orca_update as u
    from om_admin_exec import StepError
    import om_orca_window
    try:
        return (u.read_journal() or {}).get('id')
    except om_orca_window.UNREADABLE:
        raise StepError('journal', 'The Orca update journal could not be read, so nothing was stopped.',
                        definite=True) from None


def _required_progress(store, op_id, **fields):
    """The pre-stop crossing record (B12-10): unlike progress(), a failed write refuses before the stop."""
    import om_orca_window
    from om_admin_exec import StepError
    fields = dict({k: v for k, v in fields.items() if v is not None}, at=time.time())
    try:
        store.update(op_id, lambda o: o.update(progress=dict(o.get('progress') or {}, **fields)))
    except om_orca_window.UNREADABLE:
        raise StepError('progress', 'OS could not record the restart before the stop, so nothing was stopped.',
                        definite=True) from None


def _recovery(window):
    """'known' when this stop's sealed recovery record reads back; 'unverified' when it does not; None without
    a window. Read-only; it never launches or reconstructs anything."""
    if not window:
        return None
    import om_orca_resume
    try:
        om_orca_resume.load(window['id'], root=om_orca_resume.root_folder())
        return 'known'
    except Exception:
        return 'unverified'


def recovery_words(recovery):
    return (' Its session recovery is unverified: OS cannot read this restart\'s manual recovery holds. '
            'The OS notice names the recovery record and the readback '
            '(orca-ide terminal list --json).' if recovery == 'unverified' else '')


def _recovery_unknown_notice(store, op_id, window):
    """One owner-visible row through the existing Requests/relay notice channel (lead ASK 4); never an actuator."""
    import html
    import om_orca_resume
    from om_admin import Admin
    from om_owner_requests import Requests
    admin = Admin(store=store)
    requests = Requests(store, clock=admin.wall)
    reference = 'orca-recovery-unknown:' + str(window['id'])
    prior = [row for row in requests.rows() if row.get('reference') == reference and row.get('kind') == 'notice']
    if len(prior) > 1:
        return {'state': 'unknown'}
    question = ('Orca restarted for maintenance ' + str(op_id) + ', but its session recovery is unverified: OS cannot '
                'read the manual recovery holds for window ' + str(window['id']) + '. Check with '
                'sudo cat ' + str(om_orca_resume._path(window['id'], om_orca_resume.root_folder())) + ', then '
                'orca-ide terminal list --json, and resume what you need with the commands in the Orca maintenance '
                'guide.')
    notice = prior[0] if prior else requests.create(
        thread={'project': 'CE', 'task': 'Orca session recovery', 'route': 'admin'}, source={'kind': 'ce'},
        reference=reference, kind='notice', question=html.escape(question))
    return _deliver_hold_notice(admin, requests, notice, reference)


def accepted(verified) -> bool:
    """Positive final acceptance only: the server checks passed and the running policy is current."""
    return verified.get('server') == 'PASS' and verified.get('policy') == 'CURRENT'


def already(target) -> str | None:
    """The installed version when it is already the requested release; None otherwise (or unknown). A target
    older than what is installed is refused here, before anything is paused."""
    import om_orca_update as u
    from om_admin_exec import StepError
    try:
        wanted = u.select(target)['version']
    except ValueError as e:
        budget = pre_stop_budget()
        if budget is not None:
            budget.remaining()
        raise StepError('select', _clean(str(e), 200) + ' Nothing was paused or restarted.', definite=True) from None
    installed = _version()
    have, want = _numbers(installed), _numbers(wanted)
    if have and want and want < have:
        raise StepError('downgrade', 'The ' + target + ' Orca release is ' + str(wanted) + ', older than the installed '
                        + str(installed) + '; OS does not downgrade Orca. Nothing was paused or restarted.', definite=True)
    return installed if have and have == want else None


def _numbers(version):
    try:
        return tuple(int(x) for x in str(version or '').lstrip('v').split('.'))
    except ValueError:
        return None


def merge(released) -> dict:
    out = {'enabled': [], 'left': [], 'failed': []}
    for r in released or []:
        for key in ('enabled', 'left', 'failed'):
            out[key] += r.get(key) or []
        if r.get('unknown'):
            out['unknown'] = True
        if r.get('settled') is False:
            out.setdefault('unsettled', []).append(r.get('op'))
    return out


def said(summary) -> str:
    return ((': ' + ', '.join(summary['enabled']) + ' re-enabled' if summary['enabled'] else '')
            + ('; left as you set: ' + ', '.join(summary['left']) if summary['left'] else '')
            + ('; still paused (ask the Director for a freshly authorized resume): ' + ', '.join(summary['failed']) if summary['failed'] else '')
            + ('; OS could not record this on ' + ', '.join(map(str, summary['unsettled'])) + ', so sudo omctl host '
               'orca status --json may still list it' if summary.get('unsettled') else ''))


def restart(gate) -> dict:
    """Restart (activating staged policy, if any) under Orca's management lock, after the gate."""
    import om_orca
    from om_admin_exec import StepError
    _assert_no_stage_d_hold('orca.maintenance.restart')
    before = _service()
    pending = om_orca.policy_state().get('state') == 'PENDING_ACTIVATION'
    with om_orca.management():
        om_orca.lifecycle_guard()
        getattr(gate, '__dict__', {}).get('check', gate)()
        try:
            import om_orca_window
            with om_orca_window.control(getattr(gate, '__dict__', {}).get('window', gate)):
                ready = om_orca.activate_now('restart', window=getattr(gate, '__dict__', {}).get('window', gate))
        except (OSError, ValueError) as e:
            raise StepError('restart_failed', 'Orca did not come back as a ready invocation: ' + _clean(str(e), 200)) from None
    return {'action': 'restart', 'activated_policy': pending, 'before': before.get('InvocationID'),
            'runtime_id': ready.get('runtimeId'), 'version': _version()}


def update(target, gate) -> dict:
    import om_orca_update as u
    from om_admin_exec import StepError
    _assert_no_stage_d_hold('orca.maintenance.update')
    before = _service()
    previous = _version()
    try:
        result = u.apply_governed(target, gate)
    except ValueError as e:
        text = _clean(str(e), 240)
        # The updater rolled back and validated the previous release, or failed before it stopped Orca (staging
        # changes nothing that runs): a definite failure. Anything else (a failed rollback) leaves Orca for its
        # journal and the readback to judge.
        definite = 'previous release restored' in text or _unchanged(before.get('InvocationID'))
        raise StepError('update_failed', text, definite=definite) from None
    return {'action': 'update' if result.get('action') == 'updated' else 'current', 'previous': previous,
            'version': result.get('version') or previous, 'before': before.get('InvocationID'),
            'target': target, 'runtime_id': (result.get('runtime') or {}).get('invocation_id')}


def interrupted() -> bool:
    """An earlier Orca update stopped half way: this window recovers it before anything else."""
    import om_orca_update as u
    journal = u.read_journal()
    return bool(journal) and journal.get('phase') not in u.TERMINAL


def recover(gate) -> dict:
    import om_orca_update as u
    from om_admin_exec import StepError
    _assert_no_stage_d_hold('orca.maintenance.recover')
    before = _service()
    try:
        result = u.recover_governed(gate)
    except ValueError as e:
        raise StepError('recovery_failed', _clean(str(e), 240)) from None
    version = _version()
    no_stop = isinstance(result, dict) and result.get('action') == 'no-stop-settled'
    return {'action': 'no-stop-settled' if no_stop else 'recovered', 'restarted': not no_stop,
            'previous': None, 'version': version, 'before': before.get('InvocationID'),
            'runtime_id': (result.get('runtime') or {}).get('invocation_id')}


def _service() -> dict:
    import om_core as c
    budget = pre_stop_budget()
    rc, out = c.capture(['systemctl', 'show', 'orca-serve.service', '-p', 'InvocationID', '-p', 'ActiveState', '-p',
                         'MainPID', '-p', 'ControlGroup'], timeout=min(20, budget.remaining()) if budget is not None else 20)
    if budget is not None:
        budget.remaining()
    return dict(line.split('=', 1) for line in out.splitlines() if '=' in line) if rc == 0 else {}


def _version() -> str | None:
    import om_orca_update as u
    try:
        return u.observed_versions().get('marker')
    except Exception:
        return None


def verify(outcome) -> dict:
    """What actually runs, read back: never the request."""
    import om_orca
    import om_orca_update as u
    out = {'policy': om_orca.policy_state().get('state')}
    try:
        out.update(u.health(outcome['version']))
        out['server'] = 'PASS'
    except (OSError, ValueError, KeyError) as e:
        out['server'] = 'FAIL: ' + _clean(str(e), 160)
    service = _service()
    out['invocation_changed'] = bool(service.get('InvocationID')) and service.get('InvocationID') != outcome.get('before')
    reply = owner_reader(30)('status')
    runtime = (reply.get('result') or {}).get('runtime') or {}
    out['running_version'] = runtime.get('appVersion')
    out['runtime_id'] = runtime.get('runtimeId')
    tabs = owner_reader(30)('terminal', 'list', '--limit', '1000')
    out['terminals_after'] = len((tabs.get('result') or {}).get('terminals') or []) if tabs.get('ok') else None
    return out


def head_words(outcome) -> str:
    return ('An interrupted earlier update was rolled back first. ' if outcome.get('recovered_first') else '') + (
        'Orca updated from ' + str(outcome.get('previous')) + ' to ' + str(outcome.get('version'))
        if outcome['action'] == 'update' else
        'An interrupted earlier update was rolled back; Orca runs ' + str(outcome.get('version'))
        if outcome['action'] == 'recovered' else
        'Orca was already at ' + str(outcome.get('version')) + '; nothing to install'
        if outcome['action'] == 'current' else 'Orca restarted on ' + str(outcome.get('version')))


def _seat_recovery_errors(summary: dict) -> list[str]:
    """Collect any top-level, scan, coordinator, worker, or dead-row errors from seat recovery."""
    errors = []
    if summary.get('error'):
        errors.append(str(summary['error']))
    if summary.get('fenced'):
        errors.append(f"recovery stopped before it finished ({summary['fenced']})")
    for section in ('roles', 'analysts'):
        sec = summary.get(section) or {}
        for err in sec.get('errors') or ():
            if isinstance(err, dict):
                errors.append(f"{section}: {err.get('code') or 'error'} ({err.get('detail') or ''})")
            else:
                errors.append(f'{section}: {err}')
    for section in ('coordinators', 'workers', 'dead_rows', 'manifest_reconcile'):
        sec = summary.get(section) or {}
        sec_errors = sec.get('errors') or ()
        if sec_errors:
            for err in sec_errors:
                errors.append(f'{section}: {err}')
        elif sec.get('ok') is False or sec.get('state') in ('failed', 'error'):
            errors.append(f"{section}: {sec.get('error') or sec.get('state') or 'failed'}")
    return errors


_CLOSED_SEAT_CODES = frozenset({'plan_closed', 'closed', 'retired'})
_RECEIPT_BROKEN_CODES = frozenset({'invalid_launch_receipt', 'non_object_receipt', 'corrupt_receipt', 'receipt_invalid'})


def format_owner_restart_result(summary: dict, *, action: str = 'update', elapsed_minutes: int | None = None,
                                pre_stop_seats: list[str] | None = None,
                                hermes_not_updated: bool = False,
                                orca_down: bool = False) -> str:
    """Format the single short Telegram result message per card-texts-1302.md (#1302 R3).

    Green tick ONLY when every seat that ran before the stop is proved back (no held, no unproved fresh,
    no duplicates, no recovery errors). Closed plans are never counted as missing. Never includes handles,
    codes, digests, operation IDs, JSON, or commands.
    """
    from om_orca_resume import recovery_items

    if orca_down:
        return '❌ <b>Orca did not start</b>\n\nThe dev lead is on it.'
    verb = {'update': 'dev is updated', 'system': 'dev is updated', 'reboot': 'dev is back', 'restart': 'Orca is restarted'}.get(
        action, 'dev is updated')
    check_verb = 'Orca restarted' if action == 'restart' else verb
    extras = []
    if hermes_not_updated:
        extras.append('⏸️ Hermes not updated')
    if isinstance(unanswered := (summary.get('_restart_context') or {}).get('unanswered_save_seats'), list) and unanswered:
        extras.append('⏱️ Did not answer save in 2m: ' + ', '.join(str(x) for x in unanswered[:8]))
    note_str = str(summary.get('note') or '')
    orca_self_resume = bool(summary.get('orca_self_resume')) or 'nativeChatResumeWorkOnRestart is on' in note_str
    note_duplicate = (
        bool(summary.get('saw_duplicate'))
        or 'conversation_runs_twice' in note_str
        or 'still belongs to it' in note_str.lower()
        or 'runs twice' in note_str.lower()
    )
    if orca_self_resume:
        body = ['Orca is set to restore seats itself, so OS did not verify or start them. The dev lead is checking them.',
                *extras]
        return f'⚠️ <b>{check_verb}, needs a check</b>\n\n' + '\n'.join(body)
    raw_items = recovery_items(summary)
    items = [
        item for item in raw_items
        if item.get('status') != 'closed' and item.get('code') not in _CLOSED_SEAT_CODES
    ]
    if pre_stop_seats is not None:
        allowed = set(pre_stop_seats)
        items = [item for item in items if _item_pre_stop_labels(item) & allowed]
    errors = _seat_recovery_errors(summary)
    duplicates = any(item.get('code') == 'conversation_runs_twice' for item in raw_items) or note_duplicate
    if not items and not errors and not pre_stop_seats:
        has_zero_restart = (pre_stop_seats == [] or bool(summary.get('_has_restart_progress')) or bool(note_str))
        if not has_zero_restart:
            return ''
        if duplicates or summary.get('ok') is False:
            reason = 'A seat was seen twice during recovery.' if duplicates else 'Not every seat could be checked.'
            body = [f'{reason} The dev lead is checking them.', *extras]
            return f'⚠️ <b>{check_verb}, needs a check</b>\n\n' + '\n'.join(body)
        took = f' It took {int(elapsed_minutes)} minute{"s" if int(elapsed_minutes) != 1 else ""}.' if isinstance(elapsed_minutes, int) and elapsed_minutes > 0 else ''
        body = [f'No seats were running before the stop.{took}', *extras]
        return f'✅ <b>{verb}</b>\n\n' + '\n'.join(body)

    def _is_normal_fresh_neon(item: dict) -> bool:
        return (
            item.get('status') == 'fresh'
            and item.get('code') == 'fenced_fresh_session'
            and item.get('fenced') is True
            and item.get('associated') is True
        )

    back = [item for item in items if item.get('status') in ('back', 'reused') or _is_normal_fresh_neon(item)]
    fresh = [item for item in items if item.get('status') in ('fresh', 'launched') and not _is_normal_fresh_neon(item)]
    held = [item for item in items if item.get('status') == 'held']
    missing_count = len(held)
    unobserved_pre_stop = 0
    if pre_stop_seats is not None:
        observed_labels: set[str] = set()
        for item in items:
            observed_labels.update(_item_pre_stop_labels(item))
        unobserved_pre_stop = sum(1 for label in pre_stop_seats if label not in observed_labels)
        missing_count += unobserved_pre_stop
    all_ok = (summary.get('ok') is not False and missing_count == 0 and not fresh
              and not errors and not duplicates and len(back) == len(items) and len(back) > 0)
    if all_ok:
        n = len(back)
        noun = 'seat is' if n == 1 else 'seats are'
        took = f' It took {int(elapsed_minutes)} minute{"s" if int(elapsed_minutes) != 1 else ""}.' if isinstance(elapsed_minutes, int) and elapsed_minutes > 0 else ''
        body = [f'All {n} {noun} back.{took}', *extras]
        return f'✅ <b>{verb}</b>\n\n' + '\n'.join(body)
    unproved_reasons = []
    if errors:
        unproved_reasons.append('Not every seat could be checked from Orca.')
    if any(item.get('code') in ('unfenced', 'unassociated') for item in held):
        unproved_reasons.append('Settings could not be checked on every seat.')
    if any(item.get('code') in _RECEIPT_BROKEN_CODES for item in held):
        unproved_reasons.append('A seat launch record could not be read.')
    if fresh:
        f_noun = 'seat started' if len(fresh) == 1 else 'seats started'
        unproved_reasons.append(f'{len(fresh)} {f_noun} fresh instead of returning to the old session.')
    if duplicates:
        unproved_reasons.append('A seat was seen twice.')
    if missing_count > 0:
        noun = 'seat is' if missing_count == 1 else 'seats are'
        pronoun = 'it' if missing_count == 1 else 'them'
        head = f'⚠️ <b>{verb}, {missing_count} missing</b>'
        body = [f'{missing_count} {noun} missing. The dev lead is repairing {pronoun}.', *unproved_reasons, *extras]
        return head + '\n\n' + '\n'.join(body)
    head = f'⚠️ <b>{check_verb}, needs a check</b>'
    first_line = unproved_reasons[0] if unproved_reasons else 'Not every seat could be checked.'
    tail_reasons = unproved_reasons[1:] if unproved_reasons else []
    body = [f'{first_line} The dev lead is checking them.', *tail_reasons, *extras]
    return head + '\n\n' + '\n'.join(body)


def _seat_recovery_notice(store, op_id, summary):
    """Send ONE Telegram seat-recovery result through the existing Requests/relay channel."""
    from om_admin import Admin
    from om_owner_requests import Requests, text as request_text
    import om_telegram_relay as telegram

    ctx = summary.get('_restart_context') if isinstance(summary.get('_restart_context'), dict) else {}
    wire_html = format_owner_restart_result(
        summary,
        action=ctx.get('action') or 'restart',
        elapsed_minutes=ctx.get('elapsed_minutes'),
        pre_stop_seats=ctx.get('pre_stop_seats'),
        hermes_not_updated=bool(ctx.get('hermes_not_updated')),
        orca_down=bool(ctx.get('orca_down')),
    )
    if not wire_html:
        return {'state': 'skipped'}
    plain_text = telegram._TelegramHTML(wire_html).text
    admin = Admin(store=store)
    requests = Requests(store, clock=admin.wall)
    reference = 'orca-seat-recovery:' + str(op_id or 'manual')
    prior = [row for row in requests.rows() if row.get('reference') == reference and row.get('kind') == 'notice']
    if len(prior) > 1:
        return {'state': 'unknown'}
    notice = prior[0] if prior else requests.create(
        thread={'project': 'CE', 'task': 'Orca seat recovery', 'route': 'admin'}, source={'kind': 'ce'},
        reference=reference, kind='notice', question=plain_text)
    if ((notice.get('delivery') or {}).get('orca_hold') or {}).get('state') not in ('sent', 'unclear'):
        notice = _refresh_notice_question(requests, notice, request_text(plain_text))  # An unsent report says what is true now.
    delivery = _deliver_hold_notice(admin, requests, notice, reference, until_sent=True, raw_html=wire_html)
    # Close purely informational all-BACK notices once delivered so needs-you never leaks stale rows.
    if wire_html.startswith('✅') and delivery.get('state') == 'sent':
        try:
            requests.update(notice['id'], lambda row: row.update(state='closed'))
        except Exception:
            pass
    return delivery


def _seat_recovery_outcomes(summary: dict) -> tuple[list[dict], list[dict], list[dict], str]:
    """The proved BACK, FRESH and HELD seats, and the one-line count the report and the verdict both use."""
    from om_orca_resume import recovery_items

    items = recovery_items(summary)
    back = [item for item in items if item['status'] in ('back', 'reused')]
    fresh = [item for item in items if item['status'] in ('fresh', 'launched')]
    held = [item for item in items if item['status'] == 'held']
    errors = _seat_recovery_errors(summary)
    if not fresh and not held and not errors:
        return back, fresh, held, f'all {len(back)} seat(s) BACK.'
    parts = [f'{len(back)} BACK']
    if fresh:
        parts.append(f'{len(fresh)} FRESH')
    if held or errors or not fresh:
        parts.append(f'{len(held)} HELD')
    if errors:
        parts.append(f'{len(errors)} ERROR(s)')
    return back, fresh, held, ', '.join(parts) + '.'


def format_seat_recovery_report(summary: dict, *, max_chars: int = 2200) -> str:
    """Format the single post-restart owner report: every seat BACK, FRESH, or HELD with exact reason."""
    role_items = (summary.get('roles') or {}).get('items') or []
    analyst_items = (summary.get('analysts') or {}).get('items') or []
    coord_items = (summary.get('coordinators') or {}).get('items') or []
    all_items = [*role_items, *analyst_items, *coord_items]
    manual_tabs = [tab for tab in (summary.get('manual_tabs') or ()) if isinstance(tab, dict)]
    errors = _seat_recovery_errors(summary)
    note = summary.get('note')
    if not all_items and not errors and not manual_tabs:
        return 'Orca seat recovery: ' + note if note else ''
    back, fresh, held, counts = _seat_recovery_outcomes(summary)
    from om_seat_report import old_worker_lines

    header = 'Orca seat recovery: ' + (counts if (all_items or errors) else '0 managed seats; manual tabs listed below.')
    lines = [header, *([note] if note else ())]
    # Held seats and errors come first, so a shortened report never drops them.
    for item in held:
        reason = item.get('code') or 'held'
        msg = item.get('message') or ''
        if reason == 'rebind_session_unavailable' and 'waits for an answer in its tab' not in msg.lower():
            msg = (msg + ' ' if msg else '') + 'Waits for an answer in its tab.'
        fb = item.get('fallback') or ''
        tail = f' — {msg}' if msg else ''
        cmd = f' Fix: {fb}' if fb else ''
        lines.append(f"- HELD {item.get('label', 'seat')} ({reason}){tail}{cmd}")
    for tab in manual_tabs:
        title = tab.get('title') or tab.get('handle') or 'tab'
        place = ', '.join(part for part in (tab.get('worktree'), tab.get('handle')) if part)
        where = f' ({place})' if place else ''
        lines.append(f'- MANUAL {title}{where} — not managed by automatic seat recovery')
    for err in errors:
        lines.append(f'- ERROR {err}')
    lines.extend(old_worker_lines((summary.get('coordinators') or {}).get('old_workers')))
    for item in back:
        handle = item.get('handle') or ''
        code = item.get('code') or item.get('status') or 'back'
        evidence = item.get('evidence')
        lines.append(f"- BACK {item.get('label', 'seat')} ({code}{', ' + handle if handle else ''})"
                     + (f' Evidence: {evidence}.' if evidence else '')
                     + (f" {item['message']}" if item.get('message') else ''))
    for item in fresh:
        handle = item.get('handle') or ''
        code = item.get('code') or item.get('status') or 'fresh'
        lines.append(f"- FRESH {item.get('label', 'seat')} ({code}{', ' + handle if handle else ''})")
    rendered = '\n'.join(lines)
    if max_chars and len(rendered) > max_chars:
        kept = [lines[0]]
        footer_reserve = 96
        for idx, line in enumerate(lines[1:], start=1):
            candidate = '\n'.join(kept + [line])
            if len(candidate) + footer_reserve > max_chars:
                omitted = len(lines) - idx
                kept.append(f'... (+{omitted} more; run sudo omctl tasks roles report --json for full readback)')
                break
            kept.append(line)
        rendered = '\n'.join(kept)
    return rendered


def verdict(outcome, verified, reopened, *, recovery=None) -> str:
    ok = accepted(verified)
    head = head_words(outcome)
    checks = ('Running policy is current; readiness, IPC and listener checks passed' if ok else
              'Its checks did not all pass (server: ' + str(verified.get('server')) + '; policy: '
              + str(verified.get('policy')) + '); sudo omctl host orca status shows the details')
    reopen_text = ('OS could not read its holds, so automations may still be paused (check with sudo omctl host '
                   'orca status --json)' if reopened.get('unknown') else
                   ('new work is open again' if not reopened['failed'] else 'new work is partly open') + said(reopened))
    restarted = outcome['action'] != 'current' and verified.get('invocation_changed')
    sessions = ('; Orca reports ' + str(verified['terminals_after']) + ' terminal(s)') \
        if restarted and verified.get('terminals_after') and recovery != 'unverified' else ''
    prune = outcome.get('status_prune')
    status = ''
    if prune:
        status = (' OS removed ' + str(prune['removed']) + ' stale sidebar status rows.' if
                  prune['state'] in ('pruned', 'none') else ' Sidebar status prune ' + prune['state'] + '.')
    return head + '. ' + checks + '; ' + reopen_text + sessions + '.' + recovery_words(recovery) + status


def readback(op) -> str | None:
    """An unknown maintenance, from facts that belong to this operation: succeeded only when what was asked
    runs now and is ready; failed when nothing disruptive happened; None when a person must look."""
    import om_orca
    import om_orca_update as u
    import om_orca_window
    progress_ = op.get('progress') if isinstance(op.get('progress'), dict) else {}
    plan = (op.get('plan') or {}).get('facts') or {}
    phase = progress_.get('phase')
    lifecycle = op.get('orca_lifecycle')
    if plan.get('action') == 'drain':
        # a2.6: An abort receipt overrides phase='held' (e.g. if a post-replace fsync failure triggered compensation).
        hold_rec = op.get('hold') if isinstance(op.get('hold'), dict) else {}
        released_by = (hold_rec.get('released') or {}).get('by') if isinstance(hold_rec.get('released'), dict) else None
        if phase == 'held' and released_by != 'abort':
            return 'succeeded'
        # a1.9: Preserve uncertainty if this drain left a durable maint-pod-hold.json intent/receipt
        # (including acquiring or unreadable records) until the hold and cleanup can be verified.
        st_store = _store()
        maint_path = _maint_pod_hold_path(st_store)
        if maint_path is not None and maint_path.exists():
            op_id = op.get('id')
            try:
                rec = _maint_pod_hold_record(st_store)
            except Exception:
                return None
            if not isinstance(rec, dict):
                return None
            if op_id and rec.get('op') == op_id:
                if rec.get('state') == 'acquiring':
                    return None
                pod_hold = _inspect_maint_pod_hold(st_store)
                if pod_hold['state'] in ('unknown', 'active', 'partial'):
                    return None
        return 'failed'
    if plan.get('action') == 'resume':
        return 'succeeded' if phase == 'resumed' else 'failed'   # a hold not given back stays recorded
    if phase == 'verify_failed':
        return 'failed'                  # its own final acceptance failed: known
    if phase == 'verifying':
        return None                      # final acceptance was not recorded: readiness alone never proves success
    if phase in ('holding', 'waiting', None):
        # The step ended before the stop boundary, unless its own grant records a window: then a stop may have
        # crossed although the best-effort progress was lost (B12-10).
        if lifecycle is not None:
            return None
        if plan.get('action') == 'update':
            try:
                journal = u.read_journal()
                if journal and journal.get('phase') not in u.TERMINAL:
                    return None
            except om_orca_window.UNREADABLE:
                return None
        return 'failed'
    before = progress_.get('before')
    if not isinstance(before, str) or not before:
        return None                      # no recorded old invocation: a present one proves no change (A12-16)
    service = _service()
    if service.get('ActiveState') != 'active' or not service.get('InvocationID'):
        return None                      # Orca down: a person looks; the update journal says why
    changed = service['InvocationID'] != before
    try:
        journal = u.read_journal() or {}
        pending = interrupted()
    except om_orca_window.UNREADABLE:
        return None
    # Ownership comes only from this operation's own sealed grant, never from 'newer than before' (A12-17).
    own = _own_crossing(op, lifecycle, before)
    targets = lifecycle.get('targets') if own and isinstance(lifecycle.get('targets'), dict) else {}
    ours = own and bool(journal.get('id')) and journal.get('id') == targets.get('id')
    if not changed and not own and not pending:
        return 'failed'                  # the same invocation runs: nothing was restarted
    if plan.get('action') == 'update' and ours and journal.get('phase') in ('update-failed', 'rolled-back'):
        return 'failed'                  # the update did not stay: the previous release runs again
    if phase not in ('accepted', 'recovering_seats', 'done'):  # 'recovering_seats': operations before 5.0.580
        return None                      # no recorded final acceptance: never success from readiness alone
    if plan.get('action') == 'update':
        if not (ours and journal.get('phase') == 'accepted' and changed):
            return None
    elif not (changed and own):
        return None
    try:
        om_orca.latest_ready()
    except (OSError, ValueError):
        return None                      # restarted, but not known to be ready
    return 'succeeded'


def _own_crossing(op, lifecycle, before) -> bool:
    """Records-only: this operation's own sealed grant crossed the stop of `before`. Every recorded fact must be
    present and bound to this operation: the crossing, its root and current window, the executor's operation and
    the immutable admission. Incomplete or foreign facts prove nothing (A12-17, D12-A13)."""
    import om_orca_window
    if not isinstance(lifecycle, dict) or lifecycle.get('crossed') is not True or lifecycle.get('pending') is not None:
        return False
    root, current, executor = lifecycle.get('root'), lifecycle.get('current'), lifecycle.get('executor')
    window = om_orca_window.ID
    return bool(isinstance(root, dict) and root.get('invocation') == before and isinstance(root.get('id'), str)
                and window.fullmatch(root['id']) and isinstance(current, dict) and isinstance(current.get('id'), str)
                and window.fullmatch(current['id'])
                and isinstance(executor, dict) and op.get('id') and executor.get('op') == op.get('id')
                and lifecycle.get('admission') == om_orca_window._lifecycle_admission(op))


def status_step(step, *, open_=None) -> dict:
    """dev.orca.status: Orca now, read as root (never changes anything)."""
    import om_orca
    import om_orca_update as u
    inv = inventory(owner_reader(), store=_store(), root_view=True, preflight=True)
    state = om_orca.policy_state()
    pin = None
    try:
        pin = json.loads((pathlib.Path(u.__file__).parents[1] / 'templates/toolchain.json').read_text()).get('orca')
    except (OSError, ValueError):
        pass
    try:
        latest = u.discover(inspect_vendor=False)['version']
    except ValueError:
        latest = None
    pod_hold = {'state': 'none', 'record': None, 'active_agents': [], 'card_agents': [], 'covered_agents': [],
                'missing_agents': list(POD_DRAIN_AGENTS), 'covered_until': None, 'active_entries': {}}
    try:
        st_store = _store()
        held, holds_state, unknown = holds(st_store), None, None
        pod_hold = _inspect_maint_pod_hold(st_store)
        if pod_hold['state'] == 'unknown':
            holds_state = 'unknown'
        elif held or pod_hold['state'] in ('active', 'partial', 'card'):
            holds_state = 'held'
        elif pod_hold['state'] == 'expired':
            holds_state = 'expired'
        else:
            holds_state = 'empty'
    except HoldsUnknown as error:
        held, holds_state, unknown = None, 'unknown', error
    data = {'summary': describe(inv), 'inventory': inv, 'policy': state.get('state'), 'installed': _version(),
            'reviewed_pin': pin, 'latest_stable': latest, 'held': held, 'pod_hold': pod_hold,
            'holds_state': holds_state, 'update_journal': (u.public_state() or {}).get('phase')}
    if unknown is not None:
        data.update(unreadable_count=unknown.count, count_exact=unknown.exact)
    pod_clause = (
        '; Pod coordinator dispatch is held by OS' if pod_hold['state'] == 'active' else
        '; Pod coordinator dispatch is only partially held by OS (missing: '
        + ', '.join(pod_hold.get('missing_agents') or []) + ')' if pod_hold['state'] == 'partial' else
        '; Pod coordinator dispatch is held by an active DRAINED confirmation card' if pod_hold['state'] == 'card' else
        '; OS has an expired Pod coordinator drain receipt (native hold no longer active)' if pod_hold['state'] == 'expired' else
        '; Pod coordinator drain hold state could not be read' if pod_hold['state'] == 'unknown' else
        ''
    )
    return {'verdict': describe(inv) + ' Policy ' + str(state.get('state')) + '; installed ' + str(data['installed'])
                       + ', reviewed pin ' + str(pin) + ', latest stable ' + str(latest or 'not checked')
                       + ('; Orca\'s scheduled automations are paused by OS' if held else '')
                       + pod_clause
                       + ('; ' + str(unknown).rstrip('.') if unknown is not None else '') + '.',
            'native': {'policy': state.get('state'), 'installed': data['installed']}, 'data': data}


def sweep(store=None, read=None, now=None) -> list[dict]:
    """Report-only: never reopen maintenance holds from a deferred actor."""
    store = store or _store()
    now_arg = now
    now = time.time() if now is None else now
    with contextlib.suppress(Exception):
        reconcile_one_tap_holds(store, read=read, clock=lambda: now)
    reported = []
    pod_checked = False
    try:
        inventory = holds(store)
        # Only inspect native Pod holds when a durable maint-pod-hold intent/receipt exists on disk
        # or an open Pod hold notice awaits release/expiry evidence; a normal monitor sweep with no
        # drain hold and no open Pod notice makes zero pod or relay calls.
        maint_rec = _maint_pod_hold_record(store)
        open_pod_notices = _open_pod_hold_notices(store) if maint_rec is None else []
        if maint_rec is None and not open_pod_notices and not _has_open_combined_pod_notice(store):
            pod_hold = {
                'state': 'none', 'record': None, 'active_agents': [], 'card_agents': [],
                'covered_agents': [], 'missing_agents': list(POD_DRAIN_AGENTS),
                'covered_until': None, 'active_entries': {},
            }
        elif maint_rec is not None and maint_rec.get('state') not in ('acquiring', 'held'):
            raise HoldsUnknown(1, exact=False)
        else:
            pod_checked = True
            pod_hold = _inspect_maint_pod_hold(store, now=now_arg)
            if pod_hold['state'] == 'unknown':
                raise HoldsUnknown(1, exact=False)
    except Exception as error:           # any failure of the strict read is unknown, never silence
        if not isinstance(error, HoldsUnknown):
            error = HoldsUnknown(1, exact=False)
        try:
            notice = _unknown_hold_notice(store, error)
        except Exception:
            notice = {'state': 'unavailable'}
        return [{'holds_state': 'unknown', 'unreadable_count': error.count, 'count_exact': error.exact,
                 'manual': str(error), 'notice': notice}]
    try:
        _close_unknown_hold_notice(store)
    except Exception:
        pass                             # the next healthy sweep closes it; nothing is released here
    pod_active = pod_hold['state'] in ('active', 'partial')
    pod_rec = pod_hold.get('record') if isinstance(pod_hold.get('record'), dict) else None
    if pod_rec and pod_rec.get('op'):
        pod_op = str(pod_rec.get('op'))
    elif len(open_pod_notices) == 1:
        ref_suffix = str(open_pod_notices[0].get('reference') or '').split('notice:orca-pod-hold:', 1)[-1]
        pod_op = ref_suffix or 'maint-pod-hold'
    else:
        pod_op = 'maint-pod-hold'
    inventory_ops = {h['op'] for h in inventory}
    if not pod_active:
        try:
            _close_all_pod_hold_notices(store)
            if pod_checked:
                _close_settled_combined_pod_notices(store, strict_inventory_ops=inventory_ops)
        except Exception:
            pass
    # Match Pod hold to its automation hold by exact op ID first, or to the governing automation hold when
    # a subsequent drain adopted the automation hold while retaining the earlier op ID on maint-pod-hold.json.
    exact_match = any(h['op'] == pod_op for h in inventory)
    combined_target_op = pod_op if exact_match else (inventory[0]['op'] if (pod_active and inventory) else None)
    pod_matched_in_inventory = False
    for held in inventory:
        # An active operation owns its normal-end cleanup; report leftovers
        # once it ended, or when its recorded hold time has elapsed.
        combined_pod = pod_active and held['op'] == combined_target_op
        if combined_pod:
            pod_matched_in_inventory = True
        if held['state'] in ('starting', 'running', 'cancel-requested') and (
                held['until'] is None or isinstance(held['until'], (int, float)) and held['until'] > now):
            continue
        item_held = dict(held, manual=hold_guidance(held['op'], has_automations=True, has_pod=True)) if combined_pod else held
        try:
            notice = _hold_notice(store, item_held)
        except Exception:                # one failing notice never drops any hold report
            notice = {'state': 'unavailable'}
        if combined_pod and notice.get('request'):
            try:
                _close_all_pod_hold_notices(store)
                _close_settled_combined_pod_notices(store, exclude_op=held['op'], strict_inventory_ops=inventory_ops)
            except Exception:
                pass
        row = {'op': held['op'], 'held': len(held['paused']), 'manual': item_held['manual'], 'notice': notice}
        if combined_pod:
            row['pod_hold'] = pod_hold
        reported.append(row)
    if pod_active and not pod_matched_in_inventory:
        skip_active_op = False
        if pod_op != 'maint-pod-hold':
            try:
                owner_op = store.read(pod_op)
                owner_until = (owner_op.get('hold') or {}).get('until') if isinstance(owner_op.get('hold'), dict) else None
                if (isinstance(owner_op, dict)
                        and owner_op.get('state') in ('starting', 'running', 'cancel-requested')
                        and (owner_until is None or isinstance(owner_until, (int, float)) and owner_until > now)):
                    skip_active_op = True
            except Exception:
                pass
        if not skip_active_op:
            manual = hold_guidance(pod_op, has_automations=False, has_pod=True)
            try:
                # a5.4: When sweep runs on live time (now_arg is None), let _pod_hold_notice sample live time
                # AFTER its second Pod read so a hold expiring mid-sweep is closed instead of relayed.
                notice = _pod_hold_notice(store, pod_op, manual, now=now_arg)
            except Exception:
                notice = {'state': 'unavailable'}
            if notice.get('request'):
                try:
                    _close_all_pod_hold_notices(store, exclude_id=notice['request'])
                    _close_settled_combined_pod_notices(store, strict_inventory_ops=inventory_ops)
                except Exception:
                    pass
            reported.append({'op': pod_op, 'held': 0, 'pod_hold': pod_hold, 'manual': manual, 'notice': notice})
    return reported
