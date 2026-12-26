"""Stopped coordinator restart list and lead-only guarded resume (`omctl tasks resume-stopped`, PES #894)."""
from __future__ import annotations

import contextlib
import dataclasses
import json
import math
import os
import pathlib
import re
import secrets
import stat
import subprocess
import sys
import time
from typing import Any, Callable

import ce_agents
import ce_coordinator_launch as launch
import ce_core as c
import ce_pod_reads as pod_reads
import ce_quota_handoff as qh
import ce_start_ready as sr
import ce_priority as priority
import ce_installed_release as release

RELEASE_VER_RE = re.compile(r'v?([0-9]+\.[0-9]+\.[0-9]+)\Z')
SAFE_CODE_RE = re.compile(r'[a-z0-9_]{1,48}\Z')
OBJECTIVE_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z')
RESTART_RECORD_FILE_RE = re.compile(r'restart-([A-Za-z0-9][A-Za-z0-9._-]{0,127})\.json\Z')
WATCH_RESTART_RECORD_SCHEMA = 1
WATCH_RESTART_COOLDOWN_SECONDS = 120
STALLED_MAIL_MINUTES = 15


class ResumeStoppedRefused(sr.StartReadyRefused):
    """Fail-closed refusal when preconditions or Pod/Orca/GitHub/release reads fail."""


@dataclasses.dataclass
class ResumeStoppedEnv:
    """Injectable runtime boundary for Pod, Orca, GitHub, release evidence, lead proof, and resumer."""

    project: str = sr.DEFAULT_PROJECT
    repo_slug: str = f'{c.OWNER}/{sr.DEFAULT_PROJECT}'
    pod_objectives_dir: pathlib.Path | None = None
    release_json_path: pathlib.Path | None = None
    repo_checkout: pathlib.Path | None = None
    run_cmd: Callable[..., tuple[int, str, str]] | None = None
    owner_uid: int | None = None
    euid: int | None = None
    verify_lead: Callable[[str], str] | None = None
    resume_coordinator: Callable[..., dict[str, Any]] | None = None
    prepare_restart_pane: Callable[..., dict[str, Any]] | None = None
    installed_version_reader: Callable[[], str | None] | None = None
    installed_issues_reader: Callable[[], set[int] | frozenset[int] | None] | None = None
    edge_release_reader: Callable[[], dict[str, Any] | None] | None = None
    issue_reader: Callable[[int], dict[str, Any] | None] | None = None
    seat_observer: Callable[[pod_reads.Row, list[dict[str, Any]]], dict[str, Any]] | None = None
    prune_dead_sidebar_row: Callable[[dict[str, Any]], bool] | None = None
    stalled_mail_minutes: int = STALLED_MAIL_MINUTES
    now: float | None = None
    admission_env: sr.StartReadyEnv | None = None

    def delivery_admission(self):
        if self.admission_env is not None:
            return self.admission_env
        return sr.StartReadyEnv(project=self.project, repo_slug=self.repo_slug, owner_uid=self.owner_uid,
                                euid=self.euid, now=self.now)

    def effective_uid(self) -> int:
        return os.geteuid() if self.euid is None else self.euid

    def expected_owner_uid(self) -> int:
        return os.getuid() if self.owner_uid is None else self.owner_uid

    def resolved_pod_objectives_dir(self) -> pathlib.Path:
        if self.pod_objectives_dir is not None:
            return self.pod_objectives_dir
        try:
            return pod_reads.pod_objectives_home()
        except pod_reads.Problem as exc:
            raise ResumeStoppedRefused('pod_state_home_invalid', f'Pod objectives path is invalid: {exc}') from None

    def exec(self, args: list[str], *, timeout: int = 30) -> tuple[int, str, str]:
        if self.run_cmd is not None:
            return self.run_cmd(args, timeout=timeout)
        try:
            proc = subprocess.run(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=timeout, check=False,
            )
            return proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired:
            return 124, '', 'timeout'
        except OSError as exc:
            return 127, '', f'{type(exc).__name__}: {exc}'


def _parse_ver(raw: str | None) -> tuple[int, int, int] | None:
    m = RELEASE_VER_RE.fullmatch(raw.strip()) if isinstance(raw, str) else None
    return tuple(int(p) for p in m.group(1).split('.')) if m else None


def _extract_quota_refusal(preview: Any) -> str | None:
    """Return the matching quota/credit-exhaustion line from a terminal preview (handles >1024-char previews)."""
    if not isinstance(preview, str) or not preview.strip():
        return None
    for line in reversed(preview.splitlines()):
        cleaned = ' '.join(line.split()).strip()[:240]
        if cleaned and qh.is_quota_refusal(cleaned):
            return cleaned
    compact = ' '.join(preview.split()).strip()
    if len(compact) <= 1024 and qh.is_quota_refusal(compact):
        return compact[:240]
    return None


def _norm_agent(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    norm = ce_agents.normalize(value.strip())
    return norm if ce_agents.is_agent(norm) else None


def _read_installed_release_info(env: ResumeStoppedEnv) -> dict[str, Any] | None:
    path = env.release_json_path or (c.INSTALLED / c.RELEASE_FILE)
    try:
        return release.read_installed_release(path)
    except (release.SweepRefused, OSError, ValueError):
        return None


def _read_installed_issues(env: ResumeStoppedEnv, release_info: dict[str, Any] | None) -> set[int] | None:
    if callable(env.installed_issues_reader):
        val = env.installed_issues_reader()
        return set(val) if val is not None else None
    commit = release_info.get('source_commit') if isinstance(release_info, dict) else None
    if not commit:
        return None
    repo_dir = env.repo_checkout or (c.HOME / 'dev' / env.project)
    rc, out, _ = env.exec(['git', '-C', str(repo_dir), 'show', f'{commit}:CHANGELOG.md'], timeout=10)
    if rc != 0 or not out:
        return None
    return {int(m.group(1)) for m in re.finditer(r'(?<!\d)#([1-9][0-9]{0,6})(?!\d)', out)}


def _fetch_issue(num: int, env: ResumeStoppedEnv, cache: dict[int, dict[str, Any] | None]) -> dict[str, Any] | None:
    if num in cache:
        return cache[num]
    if callable(env.issue_reader):
        val = env.issue_reader(num)
        cache[num] = val if isinstance(val, dict) else None
        return cache[num]
    rc, out, _ = env.exec(['gh', 'issue', 'view', str(num), '--repo', env.repo_slug, '--json', priority.ISSUE_FIELDS], timeout=15)
    if rc != 0 or not out:
        cache[num] = None
        return None
    try:
        data = pod_reads.loads(out, parse_int=pod_reads._bounded_int)
    except (ValueError, RecursionError):
        data = None
    cache[num] = data if isinstance(data, dict) else None
    return cache[num]


def _edge_wait_verified(env, installed):
    if not installed:
        return False
    from ce_work.board import _release_evidence
    from ce_work.projection import read_published

    if env.edge_release_reader:
        edge = env.edge_release_reader()
    else:
        snapshot = read_published()
        if not snapshot or snapshot.get('stale'):
            return False
        build = ((snapshot.get('board') or {}).get('build') or [{}])[0]
        edge = ((build.get('release_history') or {}).get('current') or {}).get('edge')
    try:
        fact = _release_evidence(edge, 'edge')
    except (TypeError, ValueError, KeyError):
        return False
    return (fact['state'] == 'verified' and fact['commit'] == installed['source_commit']
            and fact['version'] == installed['version'])


def _evaluate_waits(
    row: pod_reads.Row,
    env: ResumeStoppedEnv,
    issue_cache: dict[int, dict[str, Any] | None],
    rel_cache: dict[str, Any],
) -> tuple[str, str | None]:
    from ce_release_waits import designer_met_at, issue_number, release_target

    """Return (state, detail) where state in {'no_waits', 'all_met', 'unmet', 'unknown'}."""
    if row.waits is None:
        return 'unknown', 'unknown_waits'
    if not row.waits:
        return 'no_waits', None

    has_unknown: str | None = None
    for wait in row.waits:
        if wait.type == 'designer' and designer_met_at(row, wait, env.now or time.time()) is not None:
            continue
        if wait.type in ('parked', 'owner', 'designer'):
            return 'unmet', f'wait:{wait.type}:{wait.value}'
        if wait.type == 'issue':
            issue = issue_number(wait.value, env.repo_slug)
            if issue is None:
                has_unknown = has_unknown or f'unknown_wait:issue:{wait.value}'
                continue
            info = _fetch_issue(issue, env, issue_cache)
            state = info.get('state') if isinstance(info, dict) else None
            if state == 'CLOSED':
                continue
            if state == 'OPEN':
                return 'unmet', f'wait:issue:{wait.value}'
            has_unknown = has_unknown or f'issue_evidence_unavailable:{issue}'
        elif wait.type == 'release':
            target = release_target(wait.value, env.repo_slug)
            if isinstance(target, tuple):
                if 'ver' not in rel_cache:
                    raw_ver = env.installed_version_reader() if callable(env.installed_version_reader) else (
                        (rel_cache.setdefault('info', _read_installed_release_info(env)) or {}).get('version')
                    )
                    rel_cache['ver'] = _parse_ver(raw_ver)
                if rel_cache['ver'] is None:
                    has_unknown = has_unknown or 'installed_version_unavailable'
                elif rel_cache['ver'] < target:
                    return 'unmet', f'wait:release:{wait.value}'
                continue
            if target in ('train', 'edge'):
                mode = target
                if mode == 'edge':
                    if 'edge_verified' not in rel_cache:
                        if 'info' not in rel_cache:
                            rel_cache['info'] = _read_installed_release_info(env)
                        rel_cache['edge_verified'] = _edge_wait_verified(env, rel_cache['info'])
                    if not rel_cache['edge_verified']:
                        has_unknown = has_unknown or 'installed_edge_evidence_unavailable'
                        continue
                try:
                    target = sr._objective_issue_number(row, env.repo_slug, objectives_dir=env.resolved_pod_objectives_dir(),
                                                        owner_uid=env.expected_owner_uid())
                except sr.StartReadyRefused:
                    target = None
                if target is None:
                    has_unknown = has_unknown or 'release_issue_binding_unavailable'
                    continue
            if type(target) is int:
                if 'issues' not in rel_cache:
                    if 'info' not in rel_cache:
                        rel_cache['info'] = _read_installed_release_info(env)
                    info = rel_cache['info']
                    rel_cache['issues'] = _read_installed_issues(env, info)
                if rel_cache['issues'] is None:
                    has_unknown = has_unknown or 'installed_release_evidence_unavailable'
                elif target not in rel_cache['issues']:
                    return 'unmet', f'wait:release:{wait.value}'
                continue
            has_unknown = has_unknown or f'unknown_wait:release:{wait.value}'
        else:
            has_unknown = has_unknown or f'unknown_wait:{wait.type}'
    if has_unknown is not None:
        return 'unknown', has_unknown
    return 'all_met', None


def _orca_json(env: ResumeStoppedEnv, args: list[str], *, timeout: int = 10) -> dict[str, Any] | None:
    rc, out, err = env.exec(args, timeout=timeout)
    try:
        return sr._parse_orca_envelope(rc, out, err, code='orca_unavailable', label=' '.join(args[:3]))
    except sr.StartReadyRefused:
        return None


def _unoccupied_objective_seat(row, refusals, run_holder):
    ref = launch._latest_objective_refusal(refusals, objective_id=row.objective, run_id=row.run, handle=run_holder)
    why = ref.get('why') if isinstance(ref, dict) and isinstance(ref.get('why'), str) else None
    why_bounded = ' '.join(why.split()).strip()[:1024] if why else None
    refusal_kind = qh.classify_coordinator_refusal(why_bounded) if why_bounded else None
    if refusal_kind == 'quota_refusal':
        agent = (
            launch._stored_coordinator_receipt_agent(row.worktree, ref.get('terminal'))
            or _norm_agent(ref.get('agent') or (ref.get('route') or {}).get('agent'))
        )
        return {
            'state': 'stopped_quota',
            'seat_absent': True,
            'refusal_kind': 'quota_refusal',
            'refused_reason': why_bounded,
            'refused_agent': agent,
            'prior_terminal': ref.get('terminal'),
        }
    if refusal_kind == 'content_refusal':
        if not row.run or not run_holder:
            return {'state': 'dead'}
        content_prov = qh.content_refusal_provider(why_bounded)
        if content_prov is None:
            return {'state': 'dead'}
        agent = (
            launch._stored_coordinator_receipt_agent(row.worktree, ref.get('terminal'))
            or _norm_agent(ref.get('agent') or (ref.get('route') or {}).get('agent'))
        )
        if agent is not None and agent != content_prov:
            return {'state': 'unknown', 'reason': 'coordinator_refused_provider_mismatch'}
        return {
            'state': 'stopped_quota',
            'seat_absent': True,
            'refusal_kind': 'content_refusal',
            'refused_reason': why_bounded,
            'refused_agent': agent,
            'prior_terminal': ref.get('terminal'),
        }
    return {'state': 'dead'}


RESTARTABLE_SEATS = ('dead', 'stopped_quota', 'restored_idle')


def _read_terminal_rows(env: ResumeStoppedEnv, *scope: str) -> list[Any] | None:
    """One complete local `orca terminal list`, or None when it is unreadable, cut short or from another host."""
    listed = _orca_json(env, ['orca', 'terminal', 'list', *scope, '--json'])
    if listed is None or not isinstance(listed.get('terminals'), list):
        return None
    if (not _valid_inventory_paging(listed, listed['terminals'])
            or ('hostScope' in listed and not _valid_local_host_scope(listed['hostScope']))):
        return None
    return listed['terminals']


def _all_terminal_rows(env: ResumeStoppedEnv) -> list[dict[str, Any]] | None:
    """Every local tab, or None unless the whole list is readable. Only a complete list proves that a tab is gone."""
    rows = _read_terminal_rows(env, '--environment', 'local', '--limit', '1000')
    if rows is None or any(not isinstance(item, dict) or not isinstance(item.get('handle'), str)
                           or not isinstance(item.get('worktreePath', False), (str, type(None))) for item in rows):
        return None
    return rows


def _holder_runs_elsewhere(holder: str, rows: list[dict[str, Any]] | None) -> bool | None:
    """Whether the Run's holder is a connected tab running an agent; None when Orca does not say (#1334).

    Asked only when the objective's own worktree has no coordinator tab: one seat may hold several objectives.
    """
    if rows is None:
        return None
    term = next((item for item in rows if item['handle'] == holder), None)
    if term is None or term.get('connected') is False or term.get('orphaned') is True:
        return False
    if term.get('connected') is not True or term.get('executionHostId') != 'local':
        return None
    if term.get('agentIdentity') is None:
        return False                                    # its agent has exited, or it is a plain shell
    return True if _norm_agent(term['agentIdentity']) is not None else None


def _observe_seat(
    row: pod_reads.Row,
    refusals: list[dict[str, Any]],
    env: ResumeStoppedEnv,
    ps_inv: dict[str, Any] | None,
    shared: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Look at one seat. `shared` holds answers kept for one look; a caller about to act passes none."""
    if callable(env.seat_observer):
        return env.seat_observer(row, refusals)
    wt_root = (
        env.admission_env.resolved_worktrees_root()
        if env.admission_env is not None else c.HOME / 'worktrees'
    )
    reserved_detail = launch.reserved_role_worktree_reason(
        row.worktree, branch=row.branch, worktrees_root=wt_root, check_git=True,
    )
    if reserved_detail is not None:
        return {'state': 'reserved_role_worktree', 'reason': 'reserved_role_worktree', 'detail': reserved_detail}
    if ps_inv is None or not row.worktree:
        return {'state': 'unknown', 'reason': 'seat_evidence_unavailable'}

    run_holder: str | None = None
    run_holder_observed = False
    if row.run:
        kept_runs = {} if shared is None else shared['runs']
        run_res = kept_runs.get(row.run)
        if run_res is None:
            run_res = _orca_json(env, ['orca', 'orchestration', 'run-show', '--id', row.run, '--full', '--json'])
        if run_res is not None:
            kept_runs[row.run] = run_res
        if run_res is None:
            return {'state': 'unknown', 'reason': 'orca_run_show_failed'}
        run_obj = run_res.get('run')
        if not isinstance(run_obj, dict) or run_obj.get('id') != row.run:
            return {'state': 'unknown', 'reason': 'orca_run_show_failed'}
        if label := launch.standing_seat_run_label(run_obj):
            return {'state': 'standing_seat_run', 'reason': 'coordinator_run_standing',
                    'detail': launch.standing_seat_run_detail(row.run, label)}
        holder = run_obj.get('coordinator_handle')
        if isinstance(holder, str) and launch.HANDLE.fullmatch(holder):
            run_holder = holder
        elif holder is not None:
            return {'state': 'unknown', 'reason': 'orca_run_show_failed'}
        run_holder_observed = 'coordinator_handle' in run_obj

    kept_terms = None if shared is None else shared['terminals']
    if kept_terms is not None:
        raw_terms = [item for item in kept_terms if item.get('worktreePath') == row.worktree]
    else:
        raw_terms = _read_terminal_rows(env, '--worktree', 'path:' + row.worktree)
        if raw_terms is None:
            return {'state': 'unknown', 'reason': 'orca_terminal_list_failed'}

    panes: list[dict[str, Any]] = []
    seen: set[str] = set()
    worker_handles: set[str] | None = None
    for item in raw_terms:
        handle = item.get('handle') if isinstance(item, dict) else None
        if not isinstance(handle, str) or not launch.HANDLE.fullmatch(handle) or handle in seen:
            continue
        seen.add(handle)
        show_res = ({'terminal': item} if kept_terms is not None
                    else _orca_json(env, ['orca', 'terminal', 'show', '--terminal', handle, '--json']))
        if show_res is None or not isinstance(show_res.get('terminal'), dict):
            return {'state': 'unknown', 'reason': 'orca_terminal_show_failed'}
        term = show_res['terminal']
        if 'handle' in term and term.get('handle') != handle:
            return {'state': 'unknown', 'reason': 'orca_terminal_show_failed'}
        if (term.get('executionHostId') != 'local' or term.get('connected') is not True
                or term.get('orphaned') is True or term.get('worktreePath') != row.worktree
                or launch.reserved_role_worktree_reason(
                    term.get('worktreePath'), branch=term.get('branch'), worktrees_root=wt_root,
                ) is not None):
            continue
        _, placement = launch.coordinator_workspace(term, ps_inv)
        receipt = launch.read_coordinator_launch(term, placement) if placement is not None else None
        handoff = launch._read_active_coordinator_handoff(row.worktree, term) if receipt is None else None
        booting_rcpt = (
            launch._read_booting_coordinator_receipt(row.worktree, term, placement)
            if (receipt is None and handoff is None and placement is not None) else None
        )
        is_holder = (run_holder is not None and handle == run_holder)
        restored = False
        if receipt is None and handoff is None and booting_rcpt is None and not is_holder:
            norm_agent = _norm_agent(term.get('agentIdentity'))
            if norm_agent is None:
                continue
            if worker_handles is None:
                worker_handles = set()
                cursor: str | None = None
                seen_cursors: set[str] = set()
                for _ in range(20):
                    w_args = ['orca', 'orchestration', 'worker-list', '--full', '--limit', '100']
                    if row.run:
                        w_args.extend(['--run', row.run])
                    if cursor is not None:
                        w_args.extend(['--cursor', cursor])
                    w_args.append('--json')
                    w_res = _orca_json(env, w_args)
                    if not isinstance(w_res, dict):
                        break
                    worker_handles.update(launch._extract_worker_handles(w_res.get('workers')))
                    w_page = w_res.get('page') if isinstance(w_res.get('page'), dict) else {}
                    next_cur = w_res.get('nextCursor') or w_page.get('nextCursor')
                    if not isinstance(next_cur, str) or not next_cur or next_cur in seen_cursors:
                        break
                    seen_cursors.add(next_cur)
                    cursor = next_cur
            if launch._is_worker_terminal(term, active_worker_handles=worker_handles):
                continue
            restored = not launch._is_coordinator_adopted(row.worktree, term, row.objective)
        elif receipt is None and handoff is None and booting_rcpt is None and is_holder:
            if (launch._stored_coordinator_receipt_route(row.worktree, handle) is not None
                    and not launch._is_coordinator_adopted(row.worktree, term, row.objective)):
                restored = True
        route = (receipt or handoff or booting_rcpt or {}).get('route')
        agent = _norm_agent((route or {}).get('agent') if isinstance(route, dict) else None) or _norm_agent(term.get('agentIdentity'))
        panes.append({
            'handle': handle, 'term': term, 'agent': agent,
            'booting': (handoff is not None or booting_rcpt is not None),
            'restored': restored,
        })

    if not panes:
        if run_holder is not None:
            all_rows = _all_terminal_rows(env) if kept_terms is None else kept_terms
            elsewhere = _holder_runs_elsewhere(run_holder, all_rows)
            if elsewhere is None:
                return {'state': 'unknown', 'reason': 'run_holder_unreadable', 'run_holder': run_holder}
            if elsewhere:
                return {'state': 'live_elsewhere', 'handle': run_holder, 'run_holder': run_holder}
            # Its agent has exited, but the tab is still open: the check before a launch may refuse because of it.
            exited_tab = next(({'handle': run_holder, 'worktree': item['worktreePath']} for item in all_rows
                               if item['handle'] == run_holder and item.get('connected') is True
                               and item.get('orphaned') is not True and item.get('worktreePath')), None)
        seat = _unoccupied_objective_seat(row, refusals, run_holder)
        if run_holder_observed:
            seat['run_holder'] = run_holder
        if run_holder is not None and exited_tab is not None:
            seat['exited_tab'] = exited_tab
        return seat

    if len(panes) == 1:
        pane = panes[0]
        handle, term = pane['handle'], pane['term']
        preview_quota = _extract_quota_refusal(term.get('preview'))
        ref = launch._latest_objective_refusal(refusals, objective_id=row.objective, run_id=row.run, handle=handle)
        ref_why = ref.get('why') if isinstance(ref, dict) and isinstance(ref.get('why'), str) else None
        quota_why = preview_quota or (ref_why[:240] if ref_why and qh.is_quota_refusal(ref_why) else None)
        if quota_why:
            agent = (
                pane['agent']
                or launch._stored_coordinator_receipt_agent(row.worktree, handle)
                or (_norm_agent(ref.get('agent') or (ref.get('route') or {}).get('agent')) if isinstance(ref, dict) else None)
            )
            return {'state': 'stopped_quota', 'handle': handle, 'refused_reason': quota_why, 'refused_agent': agent}
        if pane['booting']:
            return {'state': 'booting', 'handle': handle}
        aw = term.get('agentWait')
        if isinstance(aw, dict) and str(aw.get('state') or '').lower() in ('running', 'working', 'busy'):
            return {'state': 'live_busy', 'handle': handle}
        wait_rc, wait_out, wait_err = env.exec(
            ['orca', 'terminal', 'wait', '--terminal', handle, '--for', 'tui-idle', '--timeout-ms', '1', '--json'],
            timeout=10,
        )
        try:
            wait_res = sr._parse_orca_envelope(wait_rc, wait_out, wait_err, code='orca_unavailable', label='orca terminal wait')
        except sr.StartReadyRefused:
            # A 1ms tui-idle wait on a busy live pane exits non-zero on timeout; treat timeout as live_busy.
            low_err = (wait_err + ' ' + wait_out).lower()
            if 'timed out' in low_err or 'timeout' in low_err or 'not satisfied' in low_err:
                return {'state': 'live_busy', 'handle': handle}
            return {'state': 'unknown', 'reason': 'orca_terminal_wait_failed'}
        w = wait_res.get('wait')
        if isinstance(w, dict) and w.get('satisfied') is True and not w.get('blockedReason'):
            idle = {'state': 'restored_idle' if pane.get('restored') else 'live_idle', 'handle': handle}
            if pane.get('restored'):
                idle['agent'] = pane['agent']
            if run_holder_observed:
                idle['run_holder'] = run_holder
            return idle
        return {'state': 'live_busy', 'handle': handle}

    return {'state': 'multiple', 'handle': panes[0]['handle'], 'handles': [p['handle'] for p in panes]}


def _read_pod_snapshot(env: ResumeStoppedEnv, *, pod_reply=None) -> tuple[list[pod_reads.Row], list[dict[str, Any]]]:
    rc, out, err = env.exec(['pod', 'status', '--all', '--json'], timeout=30) if pod_reply is None else pod_reply
    try:
        rows = pod_reads.objectives(rc, out)
        payload = pod_reads.loads(out, parse_int=pod_reads._bounded_int)
    except (pod_reads.Problem, ValueError, RecursionError) as exc:
        code = exc.code if isinstance(exc, pod_reads.Problem) else 'pod_unavailable'
        raise ResumeStoppedRefused('pod_unavailable' if code == 'pod_unavailable' else code, f'Pod status could not be read: {exc}') from None
    repo_key = pod_reads.key(env.repo_slug)
    try:
        listed = pod_reads.listed(rows, env.repo_slug)
    except pod_reads.Problem as exc:
        raise ResumeStoppedRefused('pod_incomplete', f'Pod status for {env.repo_slug} is incomplete: {exc}') from None
    seen = {r.objective for r in listed}
    repo_rows = list(listed)
    for r in rows:
        if r.problem is None and r.objective not in seen and pod_reads.key(r.repository) == repo_key:
            seen.add(r.objective)
            repo_rows.append(r)
    refusals = payload.get('coordinator_refusals', []) if isinstance(payload, dict) else []
    return sorted(repo_rows, key=lambda r: r.objective), refusals


def _read_pod_role_hold(env: ResumeStoppedEnv) -> str | None:
    rc, out, _ = env.exec(['pod', 'config', '--json'], timeout=15)
    if rc != 0 or not out:
        raise ResumeStoppedRefused('pod_config_unreadable', 'Could not read `pod config --json`.')
    try:
        cfg = pod_reads.loads(out, parse_int=pod_reads._bounded_int)
    except (ValueError, RecursionError):
        raise ResumeStoppedRefused('pod_config_unreadable', 'Pod config JSON is malformed.') from None
    if not isinstance(cfg, dict):
        raise ResumeStoppedRefused('pod_config_unreadable', 'Pod config JSON is not an object.')
    try:
        sr._check_pod_role_holds(cfg)
    except sr.StartReadyRefused as exc:
        if exc.code == 'pod_implement_held':
            return exc.message
        raise ResumeStoppedRefused(exc.code, exc.message, exc.detail) from None
    return None


_READ_POD_HOLD = object()


def classify_objectives(*, env: ResumeStoppedEnv | None = None, repair_issue=None,
                        observed_hold=_READ_POD_HOLD, pod_snapshot=None, require_open_issue=False) -> dict[str, Any]:
    """Classify every open `os` Pod objective for restartability (strictly read-only)."""
    env = env or ResumeStoppedEnv()
    if env.effective_uid() == 0:
        raise ResumeStoppedRefused('root_forbidden', 'omctl tasks resume-stopped runs as j3w1, never as root.')
    repo_rows, refusals = _read_pod_snapshot(env) if pod_snapshot is None else pod_snapshot
    pod_hold = _read_pod_role_hold(env) if observed_hold is _READ_POD_HOLD else observed_hold
    restartable, actionable, stale, excluded = [], [], [], []
    if not repo_rows:
        return {'repository': env.repo_slug, 'restartable': [], 'actionable': [], 'stale': [], 'excluded': []}

    objectives_dir = env.resolved_pod_objectives_dir()
    owner_uid = env.expected_owner_uid()
    wt_root = (
        env.admission_env.resolved_worktrees_root()
        if env.admission_env is not None else c.HOME / 'worktrees'
    )
    ps_inv = None if callable(env.seat_observer) else _orca_json(env, ['orca', 'worktree', 'ps', '--limit', '500', '--json'])
    issue_cache: dict[int, dict[str, Any] | None] = {}
    rel_cache: dict[str, Any] = {}
    shared = None
    if require_open_issue and not callable(env.issue_reader):
        # One list for every open issue (#1334); a closed or unlisted one is still read by itself.
        with contextlib.suppress(sr.StartReadyRefused):
            sr._list_open_github_issues(env, issue_cache=issue_cache)  # type: ignore[arg-type]

    for row in repo_rows:
        reserved_detail = launch.reserved_role_worktree_reason(
            row.worktree, branch=row.branch, worktrees_root=wt_root, check_git=True,
        )
        if reserved_detail is not None:
            excluded.append({
                'objective': row.objective,
                'worktree': row.worktree,
                'run': row.run,
                'seat': 'reserved_role_worktree',
                'wait_state': 'no_waits',
                'priority': 'later',
                'number': None,
                'created_at': None,
                'position': None,
                'status': 'held',
                'reason': 'reserved_role_worktree',
                'detail': reserved_detail,
            })
            continue
        hold_reason: str | None = pod_hold
        hold_unknown: str | None = None
        issue_num = None
        info = None
        if hold_reason is None:
            try:
                issue_num = sr._objective_issue_number(row, env.repo_slug, objectives_dir=objectives_dir, owner_uid=owner_uid)
            except sr.StartReadyRefused as exc:
                issue_num = None
                hold_unknown = exc.code
            if issue_num is not None:
                info = _fetch_issue(issue_num, env, issue_cache)
                if info is None or not isinstance(info.get('labels'), list):
                    hold_unknown = 'github_unavailable'
                elif (hold_labels := sr.hold_or_wait_labels(info['labels'])):
                    hold_reason = sr.HOLD_LABEL if sr.HOLD_LABEL in hold_labels else hold_labels[0]
                elif require_open_issue and info.get('state') == 'CLOSED':
                    hold_reason = 'source_issue_closed'
                elif require_open_issue and info.get('state') != 'OPEN':
                    hold_unknown = 'github_unavailable'

        level = priority.resolve(info, env.repo_slug, lambda number: _fetch_issue(number, env, issue_cache)) if issue_num else 'later'
        if level == 'unknown' and hold_unknown is None and (issue_num is None or issue_num != repair_issue):
            hold_unknown = 'priority_unavailable'

        wait_state, wait_detail = _evaluate_waits(row, env, issue_cache, rel_cache)
        blocker = priority.blocker(info) if info else None
        if require_open_issue and (hold_reason is not None or hold_unknown is not None or blocker
                                   or wait_state in ('unmet', 'unknown')):
            seat = {'state': 'not_checked'}         # its seat cannot change this result
        else:
            if require_open_issue and shared is None and not callable(env.seat_observer):
                shared = {'terminals': _all_terminal_rows(env), 'runs': {}}     # kept for this look only
            seat = _observe_seat(row, refusals, env, ps_inv, shared)
            if shared is not None and shared['terminals'] is not None and seat.get('state') in RESTARTABLE_SEATS:
                seat = _observe_seat(row, refusals, env, ps_inv)    # kept answers alone never make a seat restartable
        seat_state = seat.get('state', 'unknown')
        entry: dict[str, Any] = {
            'objective': row.objective,
            'worktree': row.worktree,
            'run': row.run,
            'seat': seat_state,
            'wait_state': wait_state,
            'priority': level,
            'number': issue_num,
            'created_at': priority.epoch(info.get('createdAt')) if info else None,
            'position': None,
        }
        if seat.get('refused_reason'):
            entry['refused_reason'] = seat['refused_reason']
        if seat.get('refused_agent'):
            entry['refused_agent'] = seat['refused_agent']
        if seat.get('refusal_kind'):
            entry['refusal_kind'] = seat['refusal_kind']
        if seat.get('seat_absent'):
            entry['seat_absent'] = True
        if seat.get('prior_terminal'):
            entry['prior_terminal'] = seat['prior_terminal']
        if require_open_issue and 'run_holder' in seat:
            entry['run_holder'] = seat['run_holder']
        if require_open_issue and seat.get('exited_tab'):
            entry['exited_tab'] = seat['exited_tab']

        if hold_reason is not None:
            excluded.append({**entry, 'status': 'held', 'reason': hold_reason})
        elif hold_unknown is not None:
            excluded.append({**entry, 'status': 'unknown', 'reason': hold_unknown})
        elif blocker:
            excluded.append({**entry, 'status': 'waiting', 'reason': blocker})
        elif wait_state == 'unmet':
            excluded.append({**entry, 'status': 'waiting', 'reason': wait_detail or 'waits_unmet'})
        elif wait_state == 'unknown':
            excluded.append({**entry, 'status': 'unknown', 'reason': wait_detail or 'unknown_waits'})
        elif seat_state == 'unknown':
            excluded.append({**entry, 'status': 'unknown', 'reason': seat.get('reason') or 'seat_evidence_unavailable'})
        elif seat_state == 'standing_seat_run':
            excluded.append({**entry, 'status': 'held', 'reason': seat['reason'], 'detail': seat['detail']})
        elif seat_state in RESTARTABLE_SEATS:
            restartable.append({**entry, 'status': 'restartable', 'reason': 'waiting for slot'})
        elif seat_state == 'live_idle' and wait_state == 'no_waits':
            stale.append({**entry, 'status': 'stale'})
        elif seat_state == 'live_idle' and wait_state == 'all_met':
            actionable.append({**entry, 'status': 'actionable'})
        else:
            excluded.append({**entry, 'status': 'active', 'reason': f'seat_{seat_state}'})

    restartable.sort(key=lambda item: priority.key(item, resumable=True))
    for position, item in enumerate(restartable, 1):
        item['position'] = position

    return {
        'repository': env.repo_slug,
        'restartable': restartable,
        'actionable': actionable,
        'stale': stale,
        'excluded': excluded,
    }


def _restart_seat_unchanged(chosen: dict[str, Any], env: ResumeStoppedEnv) -> bool:
    """Read one chosen seat again, without kept answers, right before Watch reserves its restart (#1334)."""
    rows, refusals = _read_pod_snapshot(env)
    row = next((row for row in rows if row.objective == chosen['objective']), None)
    if (row is None or row.worktree != chosen['worktree'] or row.run != chosen['run']
            or _evaluate_waits(row, env, {}, {})[0] != chosen['wait_state']):
        return False
    ps_inv = None if callable(env.seat_observer) else _orca_json(env, ['orca', 'worktree', 'ps', '--limit', '500', '--json'])
    seat = _observe_seat(row, refusals, env, ps_inv)
    return (seat.get('state') == chosen['seat']
            and all(seat.get(key) == chosen.get(key) for key in ('refused_reason', 'prior_terminal', 'run_holder'))
            and bool(seat.get('seat_absent')) == bool(chosen.get('seat_absent')))


def run_dry_run(*, env: ResumeStoppedEnv | None = None) -> tuple[int, dict[str, Any]]:
    env = env or ResumeStoppedEnv()
    try:
        classified = classify_objectives(env=env)
        return 0, {'ok': True, 'dry_run': True, **classified}
    except ResumeStoppedRefused as exc:
        return 3, {'ok': False, 'refused': True, 'code': exc.code, 'repository': env.repo_slug, 'message': exc.message, 'detail': exc.detail}


def run_resume_objective(objective_id: str, *, env: ResumeStoppedEnv | None = None) -> tuple[int, dict[str, Any]]:
    env = env or ResumeStoppedEnv()
    try:
        if env.effective_uid() == 0:
            raise ResumeStoppedRefused('root_forbidden', 'omctl tasks resume-stopped runs as j3w1, never as root.')
        try:
            lead_run = sr._verify_dev_os_lead(env)  # type: ignore[arg-type]
        except sr.StartReadyRefused as exc:
            raise ResumeStoppedRefused(exc.code, exc.message, exc.detail) from None

        sr_env = env.delivery_admission()
        with sr._admission_attempt(sr_env, 'manual_restart', objective_id) as (fd, attempt):
            _check_watch_restart_claim(fd, objective_id, sr_env)
            classified = classify_objectives(env=env)
            by_id = {
                item['objective']: item
                for bucket in ('restartable', 'actionable', 'stale', 'excluded')
                for item in classified[bucket]
            }
            item = by_id.get(objective_id)
            if item is None:
                raise ResumeStoppedRefused('objective_not_found', f'Open objective {objective_id} was not found in {env.repo_slug}.')
            status = item['status']
            if status in ('stale', 'actionable', 'active'):
                raise ResumeStoppedRefused('seat_already_live', f'Objective {objective_id} already has a live coordinator seat ({status}).')
            if status == 'held':
                reason = item.get('reason', 'held')
                if reason == 'reserved_role_worktree':
                    raise ResumeStoppedRefused(
                        'reserved_role_worktree',
                        item.get('detail') or f'Objective {objective_id} is in a reserved role worktree.',
                    )
                raise ResumeStoppedRefused('objective_held', f'Objective {objective_id} is held ({reason}).')
            if status == 'waiting':
                raise ResumeStoppedRefused('waits_unmet', f'Objective {objective_id} has unmet waits ({item.get("reason", "unmet")}).')
            if status != 'restartable':
                raise ResumeStoppedRefused('evidence_unavailable', f'Objective {objective_id} cannot be verified ({item.get("reason", "unknown")}).')

            resumer = env.resume_coordinator if callable(env.resume_coordinator) else launch.resume_coordinator
            sr._check_memory(sr_env)
            sr._check_pressure(sr_env, dir_fd=fd)
            try:
                resumed = resumer(
                    item['worktree'],
                    objective=objective_id,
                    refused_reason=item.get('refused_reason'),
                    refused_agent=item.get('refused_agent'),
                )
            except launch.Refused as exc:
                raise ResumeStoppedRefused(exc.code, exc.detail or exc.code, {'objective': objective_id}) from None
            attempt.admitted = True
        if not isinstance(resumed, dict) or resumed.get('ok') is not True:
            raise ResumeStoppedRefused('resume_unconfirmed', f'Coordinator resume for {objective_id} was not confirmed.')
        return 0, {
            'ok': True,
            'dry_run': False,
            'repository': env.repo_slug,
            'objective': resumed.get('objective') or objective_id,
            'run': resumed.get('run') or item.get('run'),
            'worktree': resumed.get('worktree') or item['worktree'],
            'route': resumed.get('route') or {},
            'terminal': resumed.get('terminal') or {},
            'action': resumed.get('action') or 'resumed',
            'handoff_reason': resumed.get('handoff_reason'),
            'lead_run': lead_run,
        }
    except sr.StartReadyRefused as exc:
        return 3, {'ok': False, 'refused': True, 'code': exc.code, 'repository': env.repo_slug, 'message': exc.message, 'detail': exc.detail}


def observe_restartable_objectives(
    *,
    env: ResumeStoppedEnv | None = None,
    pod_command: Callable[..., list[str]] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Bounded owner-side observation for Watch lead wakes; returns {'ok': True, 'objectives': [...]} or {'ok': False, 'code': ...}."""
    deadline: float | None = None
    if timeout is not None:
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0.001:
            return {'ok': False, 'code': 'watch_read_budget_exhausted'}
        deadline = time.monotonic() + float(timeout)
    try:
        if env is None:
            from ce_admin_fam_pod import ORCA
            if pod_command is None:
                import ce_hermes_broker as hb
                pod_cmd = hb.pod_command
            else:
                pod_cmd = pod_command

            def run_cmd(args: list[str], *, timeout: int = 30) -> tuple[int, str, str]:
                eff = float(timeout)
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem < 0.001:
                        return 124, '', 'watch_read_budget_exhausted'
                    eff = min(eff, rem)
                if args and args[0] == 'pod':
                    cmd = list(pod_cmd(*args[1:]))
                elif args and args[0] == 'orca':
                    cmd = [ORCA, *args[1:]]
                elif args and args[0] in ('gh', 'git'):
                    cmd = list(args)
                else:
                    return 126, '', 'unexpected_watch_restart_command'
                try:
                    proc = subprocess.run(
                        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        text=True, timeout=eff, check=False,
                    )
                    return proc.returncode, proc.stdout, proc.stderr
                except subprocess.TimeoutExpired:
                    return 124, '', 'timeout'
                except OSError as exc:
                    return 127, '', f'{type(exc).__name__}: {exc}'

            env = ResumeStoppedEnv(run_cmd=run_cmd)

        classified = classify_objectives(env=env)
        if deadline is not None and time.monotonic() >= deadline:
            return {'ok': False, 'code': 'watch_read_budget_exhausted'}
        restartable = sorted(item['objective'] for item in classified['restartable']
                             if _proved_there_before(item, pathlib.Path(item.get('worktree') or '/'), None))
        if not restartable:
            unknown = next((item for item in classified['excluded'] if item.get('status') == 'unknown'), None)
            if unknown is not None:
                raw_code = str(unknown.get('reason') or 'evidence_unavailable').split(':', 1)[0]
                code = raw_code if SAFE_CODE_RE.fullmatch(raw_code) else 'evidence_unavailable'
                return {'ok': False, 'code': code}
        return {'ok': True, 'objectives': restartable}
    except ResumeStoppedRefused as exc:
        code = exc.code if SAFE_CODE_RE.fullmatch(exc.code) else 'unavailable'
        return {'ok': False, 'code': code}
    except Exception:
        return {'ok': False, 'code': 'read_failed'}


def _watch_restart_run_cmd(pod_command: Callable[..., list[str]] | None = None) -> Callable[..., tuple[int, str, str]]:
    """Build confined owner-unit command runner for Watch dead-coordinator restart."""
    from ce_admin_fam_pod import ORCA
    if pod_command is None:
        import ce_hermes_broker as hb
        pod_cmd = hb.pod_command
    else:
        pod_cmd = pod_command

    def run_cmd(args: list[str], *, timeout: int = 30) -> tuple[int, str, str]:
        if args and args[0] == 'pod':
            cmd = list(pod_cmd(*args[1:]))
        elif args and args[0] == 'orca':
            cmd = [ORCA, *args[1:]]
        elif args and args[0] in ('gh', 'git'):
            cmd = list(args)
        else:
            return 126, '', 'unexpected_watch_restart_command'
        try:
            proc = subprocess.run(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=float(timeout), check=False,
            )
            return proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired:
            return 124, '', 'timeout'
        except OSError as exc:
            return 127, '', f'{type(exc).__name__}: {exc}'

    return run_cmd


def _read_watch_restart_records(dir_fd: int, *, env: sr.StartReadyEnv) -> dict[str, dict[str, Any]]:
    """Read and validate `restart-<objective>.json` records from the start-ready state directory."""
    owner_uid = env.expected_owner_uid()
    try:
        names = sorted(os.listdir(dir_fd))
    except OSError as exc:
        raise ResumeStoppedRefused('watch_restart_state_unreadable', f'Could not list Watch restart state directory: {exc}') from None
    if len(names) > sr.MAX_STATE_FILES:
        raise ResumeStoppedRefused('watch_restart_state_unreadable', 'Watch restart state directory exceeds file bound.')

    records: dict[str, dict[str, Any]] = {}
    for name in names:
        match = RESTART_RECORD_FILE_RE.fullmatch(name)
        if match is None:
            continue
        expected_obj = match.group(1)
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != owner_uid
                    or (info.st_mode & 0o077)
                    or info.st_nlink != 1
                    or info.st_size > sr.MAX_STATE_FILE_BYTES
                ):
                    raise ResumeStoppedRefused(
                        'watch_restart_state_unreadable',
                        f'Watch restart record {name} has unsafe ownership, permissions, or size.',
                        {'record': name},
                    )
                raw = stream.read(sr.MAX_STATE_FILE_BYTES + 1)
            if len(raw) > sr.MAX_STATE_FILE_BYTES:
                raise ResumeStoppedRefused(
                    'watch_restart_state_unreadable',
                    f'Watch restart record {name} exceeds size bound.',
                    {'record': name},
                )
            rec = sr._parse_json_strict(raw.decode('utf-8', errors='strict'))
        except ResumeStoppedRefused:
            raise
        except (OSError, UnicodeDecodeError, ValueError, RecursionError, sr.StartReadyRefused) as exc:
            raise ResumeStoppedRefused(
                'watch_restart_state_unreadable',
                f'Watch restart record {name} is unreadable or corrupt: {exc}',
                {'record': name},
            ) from None
        if (
            not isinstance(rec, dict)
            or rec.get('schema') != WATCH_RESTART_RECORD_SCHEMA
            or rec.get('objective') != expected_obj
            or rec.get('state') not in ('reserved', 'launched', 'unknown', 'failed_no_effect')
            or not isinstance(rec.get('worktree'), str)
            or not rec['worktree'].startswith('/')
            or ('handoff_reason' in rec and rec['handoff_reason'] not in ('fresh_resume', 'quota_refusal', 'content_refusal'))
            or ('refusal_reason' in rec and rec['refusal_reason'] is not None and not isinstance(rec['refusal_reason'], str))
            or ('prior_route' in rec and rec['prior_route'] is not None and not isinstance(rec['prior_route'], dict))
            or ('prior_terminal' in rec and rec['prior_terminal'] is not None
                and (not isinstance(rec['prior_terminal'], str) or not launch.HANDLE.fullmatch(rec['prior_terminal'])))
            or ('reserved_tier' in rec and rec['reserved_tier'] is not None
                and rec['reserved_tier'] not in ('standard', 'complex'))
        ):
            raise ResumeStoppedRefused(
                'watch_restart_state_unreadable',
                f'Watch restart record {name} is malformed.',
                {'record': name},
            )
        if 'handoff_events' in rec:
            try:
                qh.prune_handoff_events(rec['handoff_events'], now=env.current_time(), strict=True)
            except ValueError as exc:
                raise ResumeStoppedRefused(
                    'watch_restart_state_unreadable',
                    f'Watch restart record {name} has malformed handoff_events: {exc}',
                    {'record': name},
                ) from None
        records[expected_obj] = rec
    return records


def read_watch_restart_records_readonly(env):
    fd = sr._open_state_dir(env.resolved_state_dir(), owner_uid=env.expected_owner_uid(), create=False)
    if fd is None:
        return {}
    try:
        return _read_watch_restart_records(fd, env=env)
    finally:
        os.close(fd)


def read_watch_restart_handoffs_readonly(env, *, now: float | None = None) -> dict[str, list[dict[str, Any]]]:
    """Read active (<6h) Watch refusal handoff events keyed by repository-qualified objective identity."""
    check_now = env.current_time() if now is None else float(now)
    records = read_watch_restart_records_readonly(env)
    result: dict[str, list[dict[str, Any]]] = {}
    for obj_id, rec in records.items():
        raw_events = rec.get('handoff_events')
        if raw_events is None:
            continue
        pruned = qh.prune_handoff_events(raw_events, now=check_now, strict=True)
        if pruned:
            hop_key = qh.handoff_objective_key(
                obj_id,
                repository=rec.get('repository') if isinstance(rec.get('repository'), str) else env.repo_slug,
                worktree=rec.get('worktree') if isinstance(rec.get('worktree'), str) else None,
            )
            result[hop_key] = pruned
    return result


def _write_watch_restart_record(dir_fd: int, objective_id: str, record: dict[str, Any]) -> None:
    """Atomically persist `restart-<objective>.json` in `dir_fd` with mode 0600."""
    if not isinstance(objective_id, str) or not OBJECTIVE_ID_RE.fullmatch(objective_id):
        raise ResumeStoppedRefused('watch_restart_state_unreadable', f'Invalid objective id for restart record: {objective_id!r}.')
    filename = f'restart-{objective_id}.json'
    tmp_name = f'.tmp-{filename}-{secrets.token_hex(8)}'
    payload = (json.dumps(record, sort_keys=True, indent=2) + '\n').encode('utf-8')
    fd = None
    try:
        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=dir_fd,
        )
        with os.fdopen(fd, 'wb') as stream:
            fd = None
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except OSError as exc:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_name, dir_fd=dir_fd)
        raise ResumeStoppedRefused(
            'watch_restart_state_unreadable',
            f'Could not persist Watch restart record for {objective_id}: {exc}',
            {'objective': objective_id},
        ) from None


def _restart_record_blocks(
    rec: dict[str, Any] | None,
    *,
    live_terminals: dict[str, dict[str, Any]],
    now: float,
) -> bool:
    """Return True when an existing Watch restart record blocks starting another restart for the objective."""
    if not isinstance(rec, dict):
        return False
    state = rec.get('state')
    if state in ('reserved', 'unknown'):
        return True
    if state == 'failed_no_effect':
        return False
    # state == 'launched': block if its pane is still live or within crash-loop cooldown.
    if sr._record_has_live_coordinator_pane(rec, live_terminals):
        return True
    started_at = rec.get('started_at')
    if type(started_at) in (int, float) and math.isfinite(started_at) and (now - float(started_at)) < WATCH_RESTART_COOLDOWN_SECONDS:
        return True
    return False


def _check_watch_restart_claim(dir_fd, objective, sr_env):
    record = _read_watch_restart_records(dir_fd, env=sr_env).get(objective, {})
    claimed = record.get('prepared') is True or (record.get('source') == 'watch' and record.get('state') == 'reserved')
    if claimed and _restart_record_blocks(record, live_terminals={}, now=sr_env.current_time()):
        raise ResumeStoppedRefused('watch_restart_reserved', 'Watch holds the restart submission claim for this objective.')


def _valid_watch_restart_worktree(raw_worktree: Any, *, worktrees_root: pathlib.Path, project: str) -> pathlib.Path | None:
    """Verify `raw_worktree` is a real directory directly under `<worktrees_root>/<project>/`."""
    if not isinstance(raw_worktree, str) or not raw_worktree.startswith('/'):
        return None
    wt = pathlib.Path(raw_worktree)
    expected_parent = worktrees_root / project
    if (wt.parent != expected_parent or not wt.name or wt.name in ('.', '..')
            or wt.name in launch.RESERVED_ROLE_TASKS):
        return None
    try:
        info = os.lstat(wt)
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return None
    if launch.reserved_role_worktree_reason(str(wt), worktrees_root=worktrees_root, check_git=True) is not None:
        return None
    return wt


_valid_local_host_scope = sr._valid_local_host_scope
_valid_inventory_paging = sr._valid_inventory_paging


def _worktree_id_matches(worktree_id: Any, worktree: pathlib.Path) -> bool:
    if not isinstance(worktree_id, str) or not worktree_id:
        return False
    if '::' not in worktree_id:
        return True
    wt_path = worktree_id.split('::', 1)[1]
    return bool(wt_path) and os.path.normpath(wt_path) == os.path.normpath(str(worktree))


def _valid_agent_show_dead(row: dict[str, Any], shown: Any, *, worktree: pathlib.Path | None = None) -> bool:
    """Accept `orca agent show` as empty-places dead only when identity, kind, scope and state agree."""
    sid = row.get('orcaSessionId')
    if (not isinstance(shown, dict)
            or not isinstance(sid, str) or not sid
            or shown.get('orcaSessionId') != sid
            or shown.get('kind') != 'terminal'
            or shown.get('hostId', 'local') != 'local'
            or shown.get('places') != []):
        return False
    if 'hostScope' in shown and not _valid_local_host_scope(shown['hostScope']):
        return False
    if 'truncated' in shown and shown['truncated'] is not False:
        return False
    partial = shown.get('partialHostErrors')
    if partial is not None and (not isinstance(partial, list) or len(partial) > 0):
        return False
    if 'state' in shown and shown['state'] != 'done':
        return False
    if 'worktreeId' in shown:
        row_wt = row.get('worktreeId')
        if row_wt is not None and shown['worktreeId'] != row_wt:
            return False
        if worktree is not None and not _worktree_id_matches(shown['worktreeId'], worktree):
            return False
    return True


def _local_agent_inventory(answer: dict | None) -> list[dict]:
    """Validate scope and completeness of Orca's published agent rows before using them."""
    refused = ResumeStoppedRefused('orca_agent_list_unavailable', 'The local Orca session list is incomplete or unverified.')
    if not isinstance(answer, dict) or answer.get('truncated') is not False:
        raise refused
    agents = answer.get('agents')
    if (not _valid_local_host_scope(answer.get('hostScope'))
            or not isinstance(agents, list)
            or not _valid_inventory_paging(answer, agents)):
        raise refused
    return agents


def _check_worktree_agent_sessions_dead(worktree: pathlib.Path, env: ResumeStoppedEnv, *, agents=None) -> None:
    """Hold Watch restart if `orca agent list --worktree path:<wt> --json` reports any non-proven-dead session."""
    if agents is None:
        listed = _orca_json(env, ['orca', 'agent', 'list', '--worktree', 'path:' + str(worktree),
                                  '--environment', 'local', '--json'], timeout=10)
        agents = _local_agent_inventory(listed)
    for row in agents:
        if not isinstance(row, dict):
            raise ResumeStoppedRefused(
                'restart_held_sleeping_session',
                f'Orca listed an unreadable agent session in {worktree}; holding Watch restart to avoid duplicate panes.',
                {'worktree': str(worktree)},
            )
        sid = row.get('orcaSessionId')
        wt_ok = 'worktreeId' not in row or _worktree_id_matches(row.get('worktreeId'), worktree)
        if (
            wt_ok
            and row.get('kind') == 'terminal'
            and row.get('state') == 'done'
            and row.get('hostId') == 'local'
            and isinstance(sid, str) and bool(sid)
        ):
            shown = _orca_json(env, ['orca', 'agent', 'show', sid, '--environment', 'local', '--json'], timeout=10)
            if _valid_agent_show_dead(row, shown, worktree=worktree):
                continue
        raise ResumeStoppedRefused(
            'restart_held_sleeping_session',
            f'Orca still lists a non-dead or sleeping agent session in {worktree}; holding Watch restart to avoid duplicate panes.',
            {
                'worktree': str(worktree),
                'session_id': sid if isinstance(sid, str) else None,
                'state': row.get('state'),
            },
        )


def _validate_external_handoff_hops(raw: Any, *, now: float) -> dict[str, list[dict[str, Any]]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ResumeStoppedRefused('watch_restart_state_unreadable', 'External handoff history must be a JSON object.')
    validated: dict[str, list[dict[str, Any]]] = {}
    for hop_key, raw_events in raw.items():
        if not qh.is_valid_handoff_key(hop_key):
            raise ResumeStoppedRefused('watch_restart_state_unreadable', 'External handoff history has an invalid objective key.')
        try:
            pruned = qh.prune_handoff_events(raw_events, now=now, strict=True)
        except ValueError as exc:
            raise ResumeStoppedRefused('watch_restart_state_unreadable', f'External handoff history is malformed: {exc}') from None
        if pruned:
            validated[qh.canonicalize_handoff_key(hop_key)] = qh.prune_handoff_events(
                [*(validated.get(qh.canonicalize_handoff_key(hop_key)) or ()), *pruned],
                now=now,
            )
    return validated


def _merged_handoff_count(
    obj: str,
    rec: dict[str, Any] | None,
    external_hops: dict[str, list[dict[str, Any]]],
    *,
    now: float,
    repo_slug: str | None = None,
    worktree: str | None = None,
) -> int:
    combined: list[dict[str, Any]] = []
    if isinstance(rec, dict) and isinstance(rec.get('handoff_events'), list):
        combined.extend(rec['handoff_events'])
    hop_key = qh.handoff_objective_key(
        obj,
        repository=repo_slug or (rec.get('repository') if isinstance(rec, dict) and isinstance(rec.get('repository'), str) else None),
        worktree=worktree or (rec.get('worktree') if isinstance(rec, dict) and isinstance(rec.get('worktree'), str) else None),
    )
    if hop_key in external_hops:
        combined.extend(external_hops[hop_key])
    if hop_key != obj and obj in external_hops:
        combined.extend(external_hops[obj])
    return len(qh.prune_handoff_events(combined, now=now))


def _watch_restart_tier(number, env, reserved):
    if number is None:
        return reserved
    issue = _fetch_issue(number, env, {})
    if (not issue or issue.get('state') != 'OPEN' or not priority.valid_labels(issue.get('labels'))
            or sr.hold_or_wait_labels(issue['labels'])):
        raise sr.StartReadyRefused('github_unreadable', 'Could not confirm the open restart issue.')
    return sr._fresh_issue_tier(issue, env.project, reserved=reserved)


def _watch_restart_route(item, path, env):
    """A holder receipt may predate Run binding. Archived jobs need both identifiers."""
    from ce_roles_thin import coordinator_route_tier

    scope = dict(objective=item['objective'], run=item.get('run'))
    holder = item.get('prior_terminal') or item.get('run_holder')
    term_route = launch._stored_coordinator_receipt_route(path, holder, watch_holder=True, **scope) if holder else None
    route = term_route
    if launch._route_reserved_tier(route) is None:
        route = launch._latest_stored_coordinator_receipt_route(path, **scope) or route
    if route is None and not holder:
        route = launch._latest_stored_coordinator_receipt_route(path, legacy_only=True)
    reserved = launch._route_reserved_tier(route) or coordinator_route_tier(route, recorded=True)
    return term_route, route, _watch_restart_tier(item.get('number'), env, reserved)


def _resolve_absent_refusal_route(
    item: dict[str, Any],
    wt: pathlib.Path,
    *,
    sr_env: sr.StartReadyEnv,
    now: float,
    pod_config_cache: dict[str, Any],
    recovery=None,
    raise_on_error: bool = False,
) -> dict[str, Any] | None:
    """Return a valid forward recovery selection for an absent refused seat, or None/raise when unroutable."""
    from ce_roles_thin import COORDINATOR_ROUTES_BY_TIER, coordinator_route_tier

    def _fail(code: str, msg: str) -> None:
        if raise_on_error:
            raise ResumeStoppedRefused(code, msg)
        return None

    prior_term = item.get('prior_terminal')
    if recovery is None:
        env = ResumeStoppedEnv(project=sr_env.project, repo_slug=sr_env.repo_slug, run_cmd=sr_env.exec)
        recovery = _watch_restart_route(item, wt, env)
    term_route, stored_route, reserved_tier = recovery
    refusal_reason_full = ' '.join(str(item.get('refused_reason') or '').split()).strip()[:1024]
    refusal_kind = qh.classify_coordinator_refusal(refusal_reason_full) if refusal_reason_full else None
    fallback_agent = (
        (_norm_agent(term_route.get('agent')) if isinstance(term_route, dict) else None)
        if (refusal_kind == 'content_refusal' and isinstance(prior_term, str))
        else (_norm_agent(stored_route.get('agent')) if isinstance(stored_route, dict) else None)
    )
    ref_agent = _norm_agent(item.get('refused_agent')) or fallback_agent
    if refusal_kind is None:
        return _fail('coordinator_non_quota_failure', f'Absent-seat refusal for {item["objective"]} is not a supported quota or content refusal.')
    if not ref_agent:
        return _fail('coordinator_refused_provider_unknown', f'Absent-seat refusal for {item["objective"]} could not identify the refused provider.')
    inferred = (
        qh.content_refusal_provider(refusal_reason_full)
        if refusal_kind == 'content_refusal'
        else launch._infer_refusal_reason_provider(refusal_reason_full)
    )
    if inferred is not None and inferred != ref_agent:
        return _fail('coordinator_refused_provider_mismatch', f'Absent-seat refusal provider {ref_agent} contradicts refusal reason for {inferred}.')
    if 'pod_config' not in pod_config_cache:
        try:
            cfg = sr._read_pod_config(sr_env)
        except (sr.StartReadyRefused, OSError, ValueError):
            if raise_on_error:
                raise
            pod_config_cache['pod_config'] = None
        else:
            holds = qh.parse_pod_config_holds(cfg, now=now)
            pod_config_cache['pod_config'] = cfg if (isinstance(holds, dict) and holds.get('ok') is True) else None
    pod_config = pod_config_cache['pod_config']
    if pod_config is None:
        return _fail('pod_config_unreadable', 'Pod pause/drain holds could not be verified.')
    try:
        route_selection = launch.select_coordinator_recovery_route(
            stored_route,
            reserved_tier=reserved_tier,
            refused_agents=(ref_agent,),
            refusal_kind=refusal_kind,
            pod_config_reader=lambda: pod_config,
            quota_reader=sr_env.quota_reader,
            claude_reader=sr_env.claude_reader,
            now=now,
        )
    except launch.Refused as exc:
        return _fail(exc.code, exc.detail or launch.REFUSAL_HINTS.get(exc.code, exc.code))
    selected = route_selection.get('selected') if isinstance(route_selection, dict) else None
    if not isinstance(selected, dict) or selected.get('agent') == ref_agent:
        return _fail('coordinator_no_eligible_route', f'Refusing to restart refused provider {ref_agent}.')
    if refusal_kind == 'content_refusal':
        tier = (
            reserved_tier
            or (coordinator_route_tier(stored_route, recorded=True) if isinstance(stored_route, dict) else None)
            or coordinator_route_tier(selected)
        )
        chain = COORDINATOR_ROUTES_BY_TIER[tier or 'standard']
        ref_idx = next((i for i, s in enumerate(chain) if s['agent'] == ref_agent), None)
        sel_idx = next((i for i, s in enumerate(chain) if s == selected), None)
        if ref_idx is not None and (sel_idx is None or sel_idx <= ref_idx):
            return _fail('coordinator_no_eligible_route', f'Content refusal must advance forward past {ref_agent}.')
    return {
        'selection': route_selection,
        'stored_route': stored_route,
        'reserved_tier': reserved_tier,
        'refusal_kind': refusal_kind,
        'refusal_reason': refusal_reason_full[:240],
        'ref_agent': ref_agent,
    }


def _proved_there_before(item, worktree, record) -> bool:
    """Watch restarts only a coordinator that was there: the job's Run or a launch record in its folder says so (#1304).

    A job without a Run may be held by a coordinator in another folder, and nothing tells which. So Watch starts at most
    one for it: after a start of its own only a Run counts."""
    if item.get('run'):
        return True
    if isinstance(record, dict) and (record.get('state') != 'failed_no_effect' or record.get('settled_reason') == 'no_tab'):
        return False
    try:
        receipts = launch._coordinator_receipts(worktree, '.coordinator')
    except (OSError, ValueError):       # A folder that OS did not make holds no launch record.
        return False
    return any(launch._valid_coordinator_record(receipt) and receipt.get('objective') == item['objective']
               for _, receipt in receipts)


def watch_restart_candidates(
    env,
    sr_env,
    state_dir_fd,
    live_terminals,
    classified,
    *,
    sessions=None,
    external_handoff_hops=None,
    include_absent_refusals: bool = False,
    held_out: list[str] | None = None,
    never_started: list[str] | None = None,
):
    records = _read_watch_restart_records(state_dir_fd, env=sr_env)
    now = sr_env.current_time()
    ext_hops = _validate_external_handoff_hops(external_handoff_hops, now=now)
    pod_config_cache: dict[str, Any] = {}
    for item in classified['restartable']:
        obj = item['objective']
        is_absent_refusal = (item.get('seat') == 'stopped_quota' and item.get('seat_absent') is True)
        if not OBJECTIVE_ID_RE.fullmatch(obj):
            continue
        if is_absent_refusal:
            if not include_absent_refusals:
                continue
        elif item.get('seat') != 'dead':
            continue
        prior_rec = records.get(obj)
        if _restart_record_blocks(prior_rec, live_terminals=live_terminals, now=now):
            continue
        if is_absent_refusal and not qh.can_auto_handoff(_merged_handoff_count(
            obj, prior_rec, ext_hops, now=now, repo_slug=sr_env.repo_slug, worktree=item.get('worktree'),
        )):
            continue
        path = _valid_watch_restart_worktree(item.get('worktree'), worktrees_root=sr_env.resolved_worktrees_root(),
                                            project=sr_env.project)
        if path is None:
            continue
        if not _proved_there_before(item, path, prior_rec):     # No candidate: it takes no try and holds no slot.
            if never_started is not None and obj not in never_started:
                never_started.append(obj)
            continue
        try:
            recovery = _watch_restart_route(item, path, env)
        except sr.StartReadyRefused as exc:
            if exc.code not in sr.PREPARED_REFUSALS:
                yield item, None, ResumeStoppedRefused(exc.code, exc.message)
            elif held_out is not None:
                held_out.append(exc.code)
            continue
        if is_absent_refusal and _resolve_absent_refusal_route(
            item, path, sr_env=sr_env, now=now, pod_config_cache=pod_config_cache, recovery=recovery,
        ) is None:
            continue
        try:
            number = item['number']
            if number is not None:      # Also without any live tab: a sleeping coordinator holds its issue too.
                seated = sr._seated_issue_reasons(
                    sr_env, {number}, live_terminals=live_terminals, own_worktree=path,
                )
                if number in seated:
                    raise ResumeStoppedRefused(
                        'restart_held_competing_coordinator', f'GitHub issue #{number}: {seated[number]}.',
                    )
            _check_worktree_agent_sessions_dead(path, env, agents=None if sessions is None else sessions.get(str(path), []))
        except ResumeStoppedRefused as error:
            yield item, None, error
            continue
        yield item, path, None


def _eligible_prepared_restarts(
    env,
    sr_env,
    classified,
    records,
    live_terminals,
    lead_run,
    *,
    external_handoff_hops=None,
    held_reasons: list[str] | None = None,
):
    config = None
    now = sr_env.current_time()
    ext_hops = _validate_external_handoff_hops(external_handoff_hops, now=now)
    for bucket in ('restartable', 'actionable', 'stale'):
        for item in classified[bucket]:
            if launch.reserved_role_worktree_reason(
                item.get('worktree'), worktrees_root=sr_env.resolved_worktrees_root(), check_git=True,
            ) is not None:
                continue
            pending = records.get(item['objective'], {})
            if (not sr._prepared_watch_pane(pending, sr_env, lead_run, allow_approved_restart=True)
                    or item['worktree'] != pending.get('worktree')
                    or item.get('run') != pending.get('run') or item['seat'] not in ('live_idle', 'restored_idle')
                    or not sr._prepared_pane_live(pending, live_terminals)):
                continue
            if pending.get('handoff_reason') in ('quota_refusal', 'content_refusal'):
                if not qh.can_auto_handoff(_merged_handoff_count(
                    item['objective'], pending, ext_hops, now=now,
                    repo_slug=sr_env.repo_slug, worktree=item.get('worktree'),
                )):
                    continue
                if pending.get('prior_terminal') and item.get('run_holder') != pending['prior_terminal']:
                    continue
            number = item['number']
            if number is not None and number in sr._seated_issue_reasons(
                sr_env, {number}, live_terminals=live_terminals, own_worktree=pathlib.Path(item['worktree']),
            ):
                continue
            handle = pending['terminal']['handle']
            terminal = live_terminals[handle]
            if item['run'] and ('run_holder' not in item or item['run_holder'] == handle):
                continue
            if launch._is_coordinator_adopted(pathlib.Path(item['worktree']), terminal, item['objective']):
                continue
            if config is None:
                config = sr._read_pod_config(sr_env)
            try:
                _watch_restart_tier(number, env, pending.get('reserved_tier') or pending.get('tier', 'standard'))
                sr._check_prepared_route(sr_env, pending['route'], config, reserved_tier=pending.get('reserved_tier'))
            except sr.StartReadyRefused as exc:
                if exc.code in ('prepared_route_held',
                                'coordinator_complex_label_required', 'coordinator_tier_conflict'):
                    if held_reasons is not None:
                        held_reasons.append(exc.code)
                    continue
                raise
            yield item, pending


def watch_restart_candidate(
    env,
    sr_env,
    state_dir_fd,
    live_terminals,
    *,
    report_unproved=True,
    classified=None,
    lead_run=None,
    external_handoff_hops=None,
    held_out: list[str] | None = None,
    never_started: list[str] | None = None,
):
    classified = classify_objectives(env=env, require_open_issue=True) if classified is None else classified
    prepared = []
    if lead_run is not None:
        records = _read_watch_restart_records(state_dir_fd, env=sr_env)
        prepared = list(_eligible_prepared_restarts(
            env, sr_env, classified, records, live_terminals, lead_run,
            external_handoff_hops=external_handoff_hops,
            held_reasons=held_out,
        ))
    chosen = None
    chosen_wt = None
    unproved = None
    candidates = watch_restart_candidates(
        env, sr_env, state_dir_fd, live_terminals, classified,
        external_handoff_hops=external_handoff_hops,
        include_absent_refusals=True,
        held_out=held_out,
        never_started=never_started,
    )
    for item, path, error in candidates:
        if path is not None:
            chosen, chosen_wt = item, path
            break
        unproved = unproved or error
    if prepared:
        item, _ = min(prepared, key=lambda pair: priority.key(pair[0], resumable=True))
        if chosen is None or priority.key(item, resumable=True) <= priority.key(chosen, resumable=True):
            return item, pathlib.Path(item['worktree'])
    if chosen is not None:
        return chosen, chosen_wt
    if report_unproved and unproved:
        raise unproved
    return None, None


def _settle_obsolete_watch_restarts(
    dir_fd: int,
    records: dict[str, dict[str, Any]],
    pod_rows: list[pod_reads.Row],
    live_terminals: dict[str, dict[str, Any]],
    *,
    sr_env: sr.StartReadyEnv,
    live_terminals_loaded: bool = True,
) -> None:
    """Settle conclusively obsolete, unsubmitted prepared Watch restart reservations once their pane is proved gone."""
    if not live_terminals_loaded or not records or any(r.problem is not None for r in pod_rows):
        return
    repo_key = pod_reads.key(sr_env.repo_slug)
    open_by_obj = {
        r.objective: r for r in pod_rows
        if r.problem is None and (r.repository == sr_env.repo_slug or pod_reads.key(r.repository) == repo_key)
    }
    for obj_id, rec in list(records.items()):
        if (rec.get('source') != 'watch'
                or rec.get('state') != 'unknown'
                or rec.get('prepared') is not True
                or rec.get('prompt_attempted')):
            continue
        if sr._prepared_pane_live(rec, live_terminals):
            continue
        live_row = open_by_obj.get(obj_id)
        if live_row is not None and live_row.run == rec.get('run'):
            continue
        settled = dict(rec)
        settled['state'] = 'failed_no_effect'
        settled['settled_reason'] = 'objective_closed_or_dropped' if live_row is None else 'objective_run_changed'
        settled['detail'] = 'Unsubmitted prepared Watch restart became obsolete after its pane exited.'
        _write_watch_restart_record(dir_fd, obj_id, settled)
        records[obj_id] = settled


def _settle_lost_watch_restarts(dir_fd, records, lost) -> None:
    """Let go of the restarts that `ce_start_ready._start_left_no_tab` proved to have no tab (#1304)."""
    for obj_id, rec in list(records.items()):
        if any(rec is row for row in lost):
            records[obj_id] = settled = dict(
                rec, state='failed_no_effect', settled_reason='no_tab',
                detail='The Watch restart ended without a result and Orca lists no tab for it.')
            _write_watch_restart_record(dir_fd, obj_id, settled)


# Refusals that concern one objective and changed nothing: the next stopped coordinator may still be restarted (#1334).
PASSED_RESTART_REFUSALS = frozenset({
    'coordinator_active', 'coordinator_lock_busy', 'coordinator_no_eligible_route',
    'max_auto_handoffs_reached', 'restart_seat_changed',
})
WATCH_RESTART_TRIES = 3
WATCH_NEVER_STARTED_ROWS = 12       # the owner unit's answer has 4096 bytes
WATCH_RESTART_RETRY_SECONDS = 25    # one try can take about 90 of the 120 seconds that Watch's owner unit has


def prepare_watch_restart(lead_run: str, *, skip=(), **options: Any) -> tuple[int, dict[str, Any]]:
    """Prepare at most one Watch restart; a candidate refused without any effect does not stop the next one.

    `never_started` in the result names jobs without a Run that Watch leaves alone (#1304). `unseen` names the one job
    whose worktree has a tab that Watch has not looked at: it looks, then calls again with those tabs in `seen`, or with
    the job in `skip` when an old tab there stays open.
    Every try looks afresh. `passed` in the result names each refused candidate. When the last try finds nothing to
    restart or is passed over too, the first refusal stands; any other refusal is returned as it is.
    """
    began, passed, first, never = time.monotonic(), [], None, []
    while True:
        tried: dict[str, Any] = {}
        code, result = _prepare_watch_restart_once(
            lead_run, tried=tried, skip=frozenset((*skip, *(row['objective'] for row in passed))),
            never_started=never, **options)
        refused = (bool(tried) and result.get('refused') is True and result.get('code') in PASSED_RESTART_REFUSALS
                   and tried.get('may_have_effect') is not True)
        if refused:
            first = first or (code, result)
            passed.append({'objective': tried['objective'], 'code': result['code'],
                           **({'tab': tried['exited_tab']} if result['code'] == 'coordinator_active'
                              and tried.get('exited_tab') else {})})
            if len(passed) < WATCH_RESTART_TRIES and time.monotonic() - began < WATCH_RESTART_RETRY_SECONDS:
                continue
        if first is not None and (refused or result == {'ok': True, 'state': 'none'}):
            code, result = first
        detail = result.get('detail')
        return code, {**result, **({'passed': passed} if passed else {}),
                      **({'unseen': detail['unseen']} if isinstance(detail, dict) and detail.get('unseen') else {}),
                      **({'never_started': never[:WATCH_NEVER_STARTED_ROWS]} if never else {}),
                      **({'never_started_more': more} if (more := len(never) - WATCH_NEVER_STARTED_ROWS) > 0 else {})}


def _prepare_watch_restart_once(
    lead_run: str,
    *,
    tried: dict[str, Any],
    skip: frozenset[str],
    never_started: list[str] | None = None,
    seen=(),
    env: ResumeStoppedEnv | None = None,
    sr_env: sr.StartReadyEnv | None = None,
    external_handoff_hops: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Reserve and prepare one restart for a dead or absent refused coordinator without submitting its prompt."""
    from ce_roles_thin import coordinator_route_tier

    caller_env = env
    if env is None:
        env = ResumeStoppedEnv(owner_uid=c.uidgid()[0], run_cmd=_watch_restart_run_cmd())
    if sr_env is None:
        sr_env = sr.StartReadyEnv(
            project=env.project,
            repo_slug=env.repo_slug,
            pod_objectives_dir=env.pod_objectives_dir,
            run_cmd=caller_env.run_cmd if caller_env is not None else None,
            owner_uid=env.owner_uid if env.owner_uid is not None else c.uidgid()[0],
            euid=env.euid,
            now=env.now,
            watch_reservation=True,
        )
    try:
        if env.effective_uid() == 0 or sr_env.effective_uid() == 0:
            raise ResumeStoppedRefused('root_forbidden', 'Watch restart runs as j3w1, never as root.')
        if env.effective_uid() != env.expected_owner_uid():
            raise ResumeStoppedRefused('owner_required', 'Watch must restart coordinators as the repository owner.')
        if not isinstance(lead_run, str) or not pod_reads.RUN.fullmatch(lead_run):
            raise ResumeStoppedRefused('lead_run_unknown', 'Watch could not verify the protected lead Run.')

        with sr._admission_attempt(sr_env, 'watch_restart') as (state_dir_fd, attempt):
            pod_rows, open_by_issue = sr._list_open_pod_objectives_and_issues(sr_env)
            start_records = sr._read_state_records(state_dir_fd, env=sr_env)
            live_terminals = sr._list_live_local_terminals(sr_env)
            now = sr_env.current_time()
            ext_hops = _validate_external_handoff_hops(external_handoff_hops, now=now)
            classified = classify_objectives(env=env, require_open_issue=True)
            pending_records = _read_watch_restart_records(state_dir_fd, env=sr_env)
            _settle_obsolete_watch_restarts(
                state_dir_fd, pending_records, pod_rows, live_terminals, sr_env=sr_env,
            )
            _settle_lost_watch_restarts(state_dir_fd, pending_records, sr._lost_starts(pending_records.values(), sr_env))
            eligible = [item for bucket in ('restartable', 'actionable', 'stale') for item in classified[bucket]]
            # Unknown eligibility cannot establish that a refusal period ended.
            attempt.eligible = {item['objective'] for item in eligible}
            attempt.eligible.update(item['objective'] for item in classified['excluded'] if item.get('status') == 'unknown')
            classified['restartable'] = [item for item in classified['restartable'] if item['objective'] not in skip]
            active_records = [
                rec for rec in start_records
                if sr._record_is_live(rec, live_terminals=live_terminals, open_by_issue=open_by_issue)
            ]
            held = list(_eligible_prepared_restarts(
                env, sr_env, classified, pending_records, live_terminals, lead_run,
                external_handoff_hops=ext_hops,
            ))
            chosen, chosen_wt = watch_restart_candidate(
                env, sr_env, state_dir_fd, live_terminals,
                report_unproved=not held, classified=classified,
                external_handoff_hops=ext_hops,
                never_started=never_started,
            )
            pending = None
            if held:
                item, record = min(held, key=lambda pair: priority.key(pair[0], resumable=True))
                if chosen is None or priority.key(item, resumable=True) <= priority.key(chosen, resumable=True):
                    chosen, chosen_wt, pending = item, pathlib.Path(item['worktree']), record

            if chosen is None or chosen_wt is None:
                return 0, {'ok': True, 'state': 'none'}
            attempt.candidate = chosen['objective']
            tried.update(chosen)

            if sr_env.watch_reservation:
                issues = sr._list_open_github_issues(sr_env)
                dependencies = {record['issue']: record['code_dependency'] for record in start_records
                                if record.get('code_dependency')}
                start, _ = sr._watch_start_offer(issues, open_by_issue, active_records, live_terminals,
                                                  sr_env, lead_run, dependencies=dependencies,
                                                  skip=skip)
                if start and priority.rank(start['priority']) < priority.rank(chosen['priority']):
                    return 0, {'ok': True, 'state': 'none'}
            if pending is not None:
                _watch_restart_tier(chosen.get('number'), env, pending.get('reserved_tier') or pending.get('tier', 'standard'))
                sr._recheck_reserved_capacity(sr_env, pending, pod_rows, dir_fd=state_dir_fd)
                return 0, {
                    'ok': True, 'state': 'prepared', 'objective': chosen['objective'], 'worktree': str(chosen_wt),
                    'run': chosen['run'], 'terminal': pending['terminal'], 'route': pending['route'],
                    **({'reserved_tier': pending['reserved_tier']} if pending.get('reserved_tier') in ('standard', 'complex') else {}),
                    **({'recorded_tier': 'complex'} if pending.get('tier') == 'complex'
                       and not sr._is_permanent_coordinator_route(pending['route']) else {}),
                }
            pod_config = sr._read_pod_config(sr_env)
            holds = qh.parse_pod_config_holds(pod_config, now=now)
            if not isinstance(holds, dict) or holds.get('ok') is not True:
                raise ResumeStoppedRefused('pod_config_unreadable', 'Pod pause/drain holds could not be verified.')
            objective_id = chosen['objective']
            prior_rec = pending_records.get(objective_id)
            is_absent_refusal = (chosen.get('seat') == 'stopped_quota' and chosen.get('seat_absent') is True)
            watch_refusal_reason: str | None = None
            watch_handoff_reason = 'fresh_resume'
            recovery = _watch_restart_route(chosen, chosen_wt, env)
            _, stored_route, rec_reserved_tier = recovery
            if is_absent_refusal:
                if not qh.can_auto_handoff(_merged_handoff_count(
                    objective_id, prior_rec, ext_hops, now=now,
                    repo_slug=sr_env.repo_slug, worktree=str(chosen_wt),
                )):
                    raise ResumeStoppedRefused(
                        'max_auto_handoffs_reached',
                        f'Absent-seat refusal handoff cap reached for {objective_id}.',
                    )
                resolved = _resolve_absent_refusal_route(
                    chosen, chosen_wt, sr_env=sr_env, now=now,
                    pod_config_cache={'pod_config': pod_config}, recovery=recovery, raise_on_error=True,
                )
                assert resolved is not None
                route_selection = resolved['selection']
                stored_route = resolved['stored_route']
                rec_reserved_tier = resolved.get('reserved_tier')
                watch_handoff_reason = resolved['refusal_kind']
                watch_refusal_reason = resolved['refusal_reason']
            else:
                try:
                    route_selection = launch.select_coordinator_recovery_route(
                        stored_route,
                        reserved_tier=rec_reserved_tier,
                        pod_config_reader=lambda: pod_config,
                        quota_reader=sr_env.quota_reader,
                        claude_reader=sr_env.claude_reader,
                        now=now,
                    )
                except launch.Refused as exc:
                    raise ResumeStoppedRefused(exc.code, exc.detail or launch.REFUSAL_HINTS.get(exc.code, exc.code)) from None
            selected_route = dict(route_selection['selected'])
            launch_reserved_tier = (
                rec_reserved_tier
                if (rec_reserved_tier in ('standard', 'complex')
                    and rec_reserved_tier != coordinator_route_tier(selected_route))
                else None
            )

            sr._check_pod_role_holds(pod_config)
            sr._check_pod_build_slots(pod_config, pod_rows, env=sr_env)
            sr._check_memory(sr_env)
            sr._check_pressure(sr_env, dir_fd=state_dir_fd)
            if not _restart_seat_unchanged(chosen, env):
                raise ResumeStoppedRefused('restart_seat_changed',
                                           f"The seat of {chosen['objective']} changed since the look; the next round looks again.")

            run_id = chosen.get('run') if isinstance(chosen.get('run'), str) and pod_reads.RUN.fullmatch(chosen['run']) else None
            selection_summary = {
                'step_index': route_selection.get('step_index', 1),
                'skips': list(route_selection.get('skips') or ()),
                **({'kept_route': True} if route_selection.get('kept_route') else {}),
                **({'reserved_tier': rec_reserved_tier} if rec_reserved_tier in ('standard', 'complex') else {}),
            }
            carried_events = (
                qh.prune_handoff_events(prior_rec.get('handoff_events'), now=now)
                if isinstance(prior_rec, dict) and isinstance(prior_rec.get('handoff_events'), list)
                else []
            )
            record: dict[str, Any] = {
                'schema': WATCH_RESTART_RECORD_SCHEMA,
                'source': 'watch',
                'project': sr_env.project,
                'repository': sr_env.repo_slug,
                'objective': objective_id,
                'worktree': str(chosen_wt),
                'run': run_id,
                'state': 'reserved',
                'boot_id': sr_env.current_boot_id(),
                'started_at': now,
                'route': dict(selected_route),
                'tier': coordinator_route_tier(selected_route),
                'selection': selection_summary,
                'handoff_reason': watch_handoff_reason,
                'refusal_reason': watch_refusal_reason,
                'prior_route': dict(stored_route) if isinstance(stored_route, dict) else None,
                'prior_terminal': (
                    chosen.get('prior_terminal')
                    if is_absent_refusal and isinstance(chosen.get('prior_terminal'), str)
                    and launch.HANDLE.fullmatch(chosen['prior_terminal'])
                    else None
                ),
                'terminal_handle': None,
                'incarnation_id': None,
                'lead_run': lead_run,
            }
            if carried_events:
                record['handoff_events'] = carried_events
            if launch_reserved_tier is not None:
                record['reserved_tier'] = launch_reserved_tier
            tried['may_have_effect'] = True
            _write_watch_restart_record(state_dir_fd, objective_id, record)
            attempt.admitted = True

            preparer = (
                env.prepare_restart_pane
                if callable(env.prepare_restart_pane)
                else launch.prepare_watch_restart_pane
            )
            try:
                launched = preparer(
                    chosen_wt,
                    dict(selected_route),
                    objective=objective_id,
                    run_id=run_id,
                    **({'reserved_tier': launch_reserved_tier} if launch_reserved_tier is not None else {}),
                    **({'seen': seen} if seen else {}),
                )
            except launch.Refused as exc:
                unseen = exc.code == 'coordinator_tabs_unseen' and exc.nothing_started
                if unseen or exc.code in ('coordinator_active', 'coordinator_lock_busy'):
                    record['state'] = 'failed_no_effect'
                    record['detail'] = exc.detail or exc.code
                    _write_watch_restart_record(state_dir_fd, objective_id, record)
                    tried['may_have_effect'] = False
                    raise ResumeStoppedRefused(exc.code, exc.detail or exc.code, {
                        'objective': objective_id,
                        **({'unseen': {'job': objective_id, 'worktree': str(chosen_wt)}}
                           if unseen else {}),
                    }) from None
                record['state'] = 'unknown'
                record['detail'] = exc.detail or exc.code
                _write_watch_restart_record(state_dir_fd, objective_id, record)
                raise ResumeStoppedRefused(
                    'restart_unknown',
                    f'Watch restart for {objective_id} failed ({exc.code}); state retained for diagnosis.',
                    {'objective': objective_id, 'code': exc.code},
                ) from None
            except Exception as exc:
                record['state'] = 'unknown'
                record['detail'] = f'{type(exc).__name__}: {exc}'
                _write_watch_restart_record(state_dir_fd, objective_id, record)
                raise ResumeStoppedRefused(
                    'restart_unknown',
                    f'Watch restart for {objective_id} ended with unknown state ({type(exc).__name__}); retained for diagnosis.',
                    {'objective': objective_id},
                ) from None

            term_info = launched.get('terminal') if isinstance(launched, dict) and isinstance(launched.get('terminal'), dict) else {}
            record['terminal_handle'] = term_info.get('handle')
            record['incarnation_id'] = term_info.get('incarnationId')
            if not isinstance(launched, dict) or launched.get('ok') is not True:
                code = str(launched.get('code') if isinstance(launched, dict) and launched.get('code') else 'restart_unconfirmed')
                safe_code = code if SAFE_CODE_RE.fullmatch(code) else 'restart_unconfirmed'
                record['state'] = 'unknown'
                record['detail'] = f'Watch restart pane for {objective_id} was not confirmed ({safe_code}); retained for diagnosis.'
                _write_watch_restart_record(state_dir_fd, objective_id, record)
                raise ResumeStoppedRefused(safe_code, record['detail'], {'objective': objective_id})

            record.update(
                state='unknown',
                prepared=True,
                detail='Watch prepared a restart pane; receipt and prompt are unconfirmed.',
                terminal=term_info,
            )
            _write_watch_restart_record(state_dir_fd, objective_id, record)
            return 0, {
                'ok': True,
                'state': 'prepared',
                'objective': objective_id,
                'worktree': str(chosen_wt),
                'run': run_id,
                'terminal': term_info,
                'route': dict(selected_route),
                **({'reserved_tier': launch_reserved_tier} if launch_reserved_tier is not None else {}),
            }
    except sr.StartReadyRefused as exc:
        return 3, {'ok': False, 'refused': True, 'code': exc.code, 'repository': env.repo_slug, 'message': exc.message, 'detail': exc.detail}


def submit_watch_restart(
    objective_id: str,
    lead_run: str,
    binding: dict[str, Any],
    receipt_digest: str,
    *,
    sr_env: sr.StartReadyEnv | None = None,
    native=None,
    external_handoff_hops: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Submit the `pod resume` prompt once after Watch's host-side proof of the prepared restart pane."""
    from ce_orca_names import ORCA_SNAPSHOT_LIMIT
    from ce_roles_thin import RecordError, coordinator_route_tier, read_status_file

    sr_env = sr_env if sr_env is not None else sr.StartReadyEnv(owner_uid=c.uidgid()[0], watch_reservation=True)
    fail = {'ok': False, 'code': 'watch_restart_unconfirmed'}
    if (
        sr_env.effective_uid() == 0
        or sr_env.effective_uid() != sr_env.expected_owner_uid()
        or not isinstance(objective_id, str) or not OBJECTIVE_ID_RE.fullmatch(objective_id)
        or not isinstance(lead_run, str) or not pod_reads.RUN.fullmatch(lead_run)
        or not launch.valid_coordinator_binding(binding)
    ):
        return fail
    handle = binding['handle']
    try:
        with sr._admission_attempt(sr_env, 'watch_restart', objective_id) as (fd, attempt):
            record = _read_watch_restart_records(fd, env=sr_env).get(objective_id, {})
            route = record.get('route')
            recorded_tier = record.get('tier', 'standard')
            wt = _valid_watch_restart_worktree(
                record.get('worktree'),
                worktrees_root=sr_env.resolved_worktrees_root(),
                project=sr_env.project,
            )
            if (
                wt is None
                or record.get('source') != 'watch'
                or record.get('state') != 'unknown'
                or record.get('prompt_attempted')
                or record.get('lead_run') != lead_run
                or record.get('boot_id') != sr_env.current_boot_id()
                or record.get('terminal') != binding
                or binding['worktreePath'] != str(wt)
                # An approved route outside the current chains is recorded without a tier.
                or recorded_tier not in (coordinator_route_tier(route), coordinator_route_tier(route, recorded=True))
            ):
                return fail
            terminal = launch._local_call(native, 'terminal', 'show', '--terminal', handle, timeout=5).get('terminal')
            receipt = read_status_file(launch.coordinator_status_path(wt, handle))
            if (
                launch.coordinator_terminal_binding(terminal) != binding
                or ce_agents.normalize(terminal.get('agentIdentity')) != route['agent']
                or ('tier' in record and (receipt.get('tier') != record['tier'] or receipt.get('route') != route))
                or ('reserved_tier' in record and receipt.get('reserved_tier') != record['reserved_tier'])
                or sr.watch_receipt_digest(receipt) != receipt_digest
            ):
                return fail
            inventory = launch._local_call(native, 'worktree', 'ps', '--limit', str(ORCA_SNAPSHOT_LIMIT), timeout=5)
            tree, placement = launch.coordinator_workspace(terminal, inventory)
            if tree is None or tree.get('unverifiableTerminalCount') not in (None, 0) or receipt.get('placement') != placement:
                return fail
            if (launch._is_coordinator_adopted(wt, terminal, objective_id)
                    or (record.get('run') and launch._run_coordinator_holder(record['run'], native=native) == handle)):
                raise ResumeStoppedRefused('restart_already_adopted', 'The prepared pane already holds the objective.')
            handoff_reason = (
                record.get('handoff_reason')
                if record.get('handoff_reason') in ('fresh_resume', 'quota_refusal', 'content_refusal')
                else 'fresh_resume'
            )
            is_refusal_handoff = handoff_reason in ('quota_refusal', 'content_refusal')
            if is_refusal_handoff:
                submit_now = sr_env.current_time()
                try:
                    ext_hops = _validate_external_handoff_hops(external_handoff_hops, now=submit_now)
                except ResumeStoppedRefused:
                    return {'ok': False, 'code': 'watch_restart_state_unreadable'}
                if not qh.can_auto_handoff(_merged_handoff_count(
                    objective_id, record, ext_hops, now=submit_now,
                    repo_slug=sr_env.repo_slug, worktree=str(wt),
                )):
                    return {'ok': False, 'code': 'max_auto_handoffs_reached'}
            sr._check_prepared_route(sr_env, route, sr._read_pod_config(sr_env), reserved_tier=record.get('reserved_tier'))
            sr._check_memory(sr_env)
            sr._check_pressure(sr_env, dir_fd=fd)
            wait_env = ResumeStoppedEnv(
                project=sr_env.project, repo_slug=sr_env.repo_slug,
                pod_objectives_dir=sr_env.pod_objectives_dir, run_cmd=sr_env.exec,
                owner_uid=sr_env.owner_uid, euid=sr_env.euid, now=sr_env.now,
            )
            live_row = None
            if is_refusal_handoff:
                # Final admission boundary right before marking prompt_attempted=True:
                # revalidate open objective, waits, recorded Run, live holder, and matched refusal entry.
                pod_rc, pod_out, _ = sr_env.exec(['pod', 'status', '--all', '--json'], timeout=15)
                try:
                    live_rows = pod_reads.objectives(pod_rc, pod_out)
                    live_payload = pod_reads.loads(pod_out, parse_int=pod_reads._bounded_int)
                except (pod_reads.Problem, ValueError, RecursionError):
                    return fail
                repo_k = pod_reads.key(sr_env.repo_slug)
                live_row = next(
                    (
                        r for r in live_rows
                        if r.problem is None and r.objective == objective_id
                        and pod_reads.key(r.repository) == repo_k
                    ),
                    None,
                )
                if (live_row is None or live_row.worktree != str(wt)
                        or live_row.run != record.get('run')
                        or (handoff_reason == 'content_refusal' and not live_row.run)):
                    return fail
                wait_state, _ = _evaluate_waits(live_row, wait_env, {}, {})
                if wait_state not in ('no_waits', 'all_met'):
                    return fail
                cur_holder = launch._run_coordinator_holder(record['run'], native=native) if record.get('run') else None
                expected_prior = record.get('prior_terminal')
                if expected_prior and cur_holder != expected_prior:
                    return fail
                if handoff_reason == 'content_refusal' and not cur_holder:
                    return fail
                live_refusals = live_payload.get('coordinator_refusals', []) if isinstance(live_payload, dict) else []
                live_ref = launch._latest_objective_refusal(
                    live_refusals, objective_id=objective_id, run_id=record.get('run'), handle=cur_holder,
                )
                live_why = live_ref.get('why') if isinstance(live_ref, dict) and isinstance(live_ref.get('why'), str) else None
                if not live_why or qh.classify_coordinator_refusal(' '.join(live_why.split()).strip()[:1024]) != handoff_reason:
                    return fail
            # Final admission boundary: recheck current source-issue labels for fresh restarts and refusal handoffs.
            if live_row is None:
                pod_rc, pod_out, _ = sr_env.exec(['pod', 'status', '--all', '--json'], timeout=15)
                try:
                    live_rows = pod_reads.objectives(pod_rc, pod_out)
                except (pod_reads.Problem, ValueError, RecursionError):
                    return fail
                repo_k = pod_reads.key(sr_env.repo_slug)
                live_row = next(
                    (
                        r for r in live_rows
                        if r.problem is None and r.objective == objective_id
                        and pod_reads.key(r.repository) == repo_k
                    ),
                    None,
                )
                if live_row is None or live_row.worktree != str(wt) or live_row.run != record.get('run'):
                    return fail
            try:
                issue_num = sr._objective_issue_number(
                    live_row, sr_env.repo_slug,
                    objectives_dir=sr_env.resolved_pod_objectives_dir(),
                    owner_uid=sr_env.expected_owner_uid(),
                )
            except sr.StartReadyRefused:
                return fail
            if issue_num is not None:
                _watch_restart_tier(issue_num, wait_env, record.get('reserved_tier') or recorded_tier)
            attempt.admitted = True
            record.update(prompt_attempted=True, detail='Watch restart prompt submission is unconfirmed.')
            if is_refusal_handoff:
                attempted_at = sr_env.current_time()
                existing_events = record.get('handoff_events') if isinstance(record.get('handoff_events'), list) else []
                record['handoff_events'] = qh.prune_handoff_events(
                    [*existing_events, {'at': attempted_at, 'source': 'watch', 'terminal': handle}],
                    now=attempted_at,
                )
            _write_watch_restart_record(fd, objective_id, record)
            raw_selection = record.get('selection') if isinstance(record.get('selection'), dict) else {}
            rec_reserved = record.get('reserved_tier') if record.get('reserved_tier') in ('standard', 'complex') else None
            if rec_reserved is None and raw_selection.get('reserved_tier') in ('standard', 'complex'):
                rec_reserved = raw_selection['reserved_tier']
            selection = {
                'step_index': raw_selection.get('step_index', 1),
                'skips': list(raw_selection.get('skips') or ()),
                **({'kept_route': True} if raw_selection.get('kept_route') else {}),
                **({'reserved_tier': rec_reserved} if rec_reserved is not None else {}),
            }
            prompt = launch._coordinator_resume_prompt(
                objective_id,
                route,
                selection,
                prior_route=record.get('prior_route') if isinstance(record.get('prior_route'), dict) else None,
                handoff_reason=handoff_reason,
                refusal_reason=record.get('refusal_reason') if isinstance(record.get('refusal_reason'), str) else None,
                run_id=record.get('run'),
                handover_commands=launch.recorded_route_switch_handovers(wt, objective_id, record.get('run')),
            )
            prompt_ok, prompt_err = launch._send_coordinator_prompt(
                handle, prompt, agent=route['agent'], native=native, terminal_raw=terminal,
            )
            if not prompt_ok:
                if prompt_err in launch.COORDINATOR_PROMPT_DISTINCT_CODES:
                    return {'ok': False, 'code': prompt_err}
                return fail
            record.update(state='launched', confirmed=True, prompt_sent=True)
            record.pop('detail', None)
            _write_watch_restart_record(fd, objective_id, record)
            return {'ok': True, 'objective': objective_id, 'state': 'restarted'}
    except sr.StartReadyRefused as exc:
        if exc.code == 'watch_restart_state_unreadable':
            return {'ok': False, 'code': exc.code, 'detail': exc.detail}
        return {'ok': False, 'code': exc.code, 'detail': exc.detail} if exc.code in sr.PREPARED_REFUSALS else fail
    except (OSError, ValueError, TypeError, KeyError, RecordError, launch.Refused, subprocess.SubprocessError):
        return fail


def render_text(result: dict[str, Any]) -> str:
    if result.get('refused'):
        return f"Refused ({result.get('code', 'refused')}): {result.get('message', '')}"
    if not result.get('dry_run'):
        route = result.get('route') or {}
        route_str = f"{route.get('agent', '?')}/{route.get('model', '?')}/{route.get('effort', '?')}"
        handle = (result.get('terminal') or {}).get('handle') or 'unknown'
        return '\n'.join([
            f"resume-stopped {result['repository']} [{result.get('action', 'resumed')}]",
            f"  objective: {result['objective']}",
            f"  run: {result.get('run') or 'none'}",
            f"  worktree: {result.get('worktree', '')}",
            f"  route: {route_str}",
            f"  terminal: {handle}",
        ])
    lines = [f"resume-stopped {result['repository']} [dry-run]"]
    for label in ('restartable', 'actionable', 'stale', 'excluded'):
        items = result.get(label) or ()
        lines.append(f'  {label}: {len(items)}')
        for row in items:
            extra = f" [{row.get('status')}: {row['reason']}]" if label == 'excluded' else f" [{row['seat']}, {row['wait_state']}]"
            position = f", position {row['position']}, {row['reason']}" if row.get('position') else ''
            lines.append(f"    - {row['objective']}{extra} [priority:{row['priority']}{position}]")
    return '\n'.join(lines)


def parse_args(argv: list[str] | None) -> tuple[str | None, str | None, str | None]:
    tokens = list(sys.argv[1:] if argv is None else argv)
    dry_run = False
    obj_raw: str | None = None
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == '--dry-run':
            if dry_run:
                return None, None, 'Duplicate flag: --dry-run'
            dry_run = True
            idx += 1
        elif tok == '--objective':
            if obj_raw is not None:
                return None, None, 'Duplicate flag: --objective'
            if idx + 1 >= len(tokens):
                return None, None, 'Missing value for --objective.'
            obj_raw = tokens[idx + 1]
            idx += 2
        elif tok.startswith('--objective='):
            if obj_raw is not None:
                return None, None, 'Duplicate flag: --objective'
            obj_raw = tok.split('=', 1)[1]
            idx += 1
        else:
            return None, None, f'Unsupported argument: {tok} (only --dry-run or --objective <id> is supported)'
    if dry_run and obj_raw is not None:
        return None, None, '--dry-run and --objective cannot be combined.'
    if not dry_run and obj_raw is None:
        return None, None, 'Usage: omctl tasks resume-stopped (--dry-run | --objective <id>)'
    if dry_run:
        return 'dry_run', None, None
    assert obj_raw is not None
    if not pod_reads.NAME.fullmatch(obj_raw):
        return None, None, f'Invalid --objective value {obj_raw!r}.'
    return 'resume', obj_raw, None


def main(argv: list[str] | None = None, *, env: ResumeStoppedEnv | None = None) -> int:
    mode, obj_id, err = parse_args(argv)
    if err is not None:
        print(f'Error: {err}', file=sys.stderr)
        return 2
    code, result = run_dry_run(env=env) if mode == 'dry_run' else run_resume_objective(obj_id or '', env=env)
    print(render_text(result), file=sys.stderr if code >= 2 else sys.stdout)
    return code


_parse_mail_timestamp = c.parse_mail_timestamp


def _peek_unread_run_mail(run_id: str | None, env: ResumeStoppedEnv) -> dict[str, Any]:
    """Non-consuming peek of unread Run mail (`--peek --full`); never marks messages read.

    A read that fails is `unreadable`: it never says that there is no mail.
    Outside the folder of the tab that holds the Run, Orca answers only when that tab is named."""
    empty = {'unread_count': 0, 'oldest_unread_minutes': None, 'stalled': False, 'holder': None}
    if not isinstance(run_id, str) or not run_id:
        return empty
    shown = _orca_json(env, ['orca', 'orchestration', 'run-show', '--id', run_id, '--full', '--json'], timeout=10)
    run = shown.get('run') if isinstance(shown, dict) else None
    if not isinstance(run, dict):
        return dict(empty, unreadable=True)
    holder = run.get('coordinator_handle')
    named = ['--terminal', holder] if isinstance(holder, str) and holder else []
    res = _orca_json(env, ['orca', 'orchestration', 'check', '--run', run_id, *named, '--peek', '--full', '--json'], timeout=10)
    msgs = res.get('messages') if isinstance(res, dict) else None
    if not isinstance(msgs, list):
        return dict(empty, unreadable=True)
    if not msgs:
        return empty
    now_ts = time.time() if env.now is None else float(env.now)
    oldest_age: float | None = None
    for msg in msgs:
        if not isinstance(msg, dict):
            continue
        ts = _parse_mail_timestamp(msg.get('created_at') or msg.get('createdAt') or msg.get('at'))
        if ts is not None:
            age = max(0.0, now_ts - ts)
            if oldest_age is None or age > oldest_age:
                oldest_age = age
    oldest_min = int(oldest_age // 60) if oldest_age is not None else None
    stalled = bool(oldest_age is not None and oldest_age >= env.stalled_mail_minutes * 60)
    return {
        'unread_count': len(msgs),
        'oldest_unread_minutes': oldest_min,
        'stalled': stalled,
        'holder': holder,
    }


def _list_live_terminals_for_worktree(env: ResumeStoppedEnv, wt_path: str) -> list[dict[str, Any]] | None:
    if not wt_path:
        return None
    res = _orca_json(env, ['orca', 'terminal', 'list', '--worktree', 'path:' + wt_path, '--json'], timeout=10)
    if (isinstance(res, dict)
            and isinstance(res.get('terminals'), list)
            and _valid_inventory_paging(res, res['terminals'])
            and ('hostScope' not in res or _valid_local_host_scope(res['hostScope']))):
        return [t for t in res['terminals'] if isinstance(t, dict)]
    return None


def prune_dead_sidebar_rows(
    *,
    worktrees: set[str],
    dry_run: bool = False,
    env: ResumeStoppedEnv | None = None,
) -> dict[str, Any]:
    """Detect sleeping/dead Orca sidebar rows using `orca terminal list` + `orca agent list`, and report them."""
    env = env or ResumeStoppedEnv()
    listed = _orca_json(env, ['orca', 'agent', 'list', '--json'], timeout=10)
    if (not isinstance(listed, dict)
            or not isinstance(listed.get('agents'), list)
            or not _valid_inventory_paging(listed, listed['agents'])
            or ('hostScope' in listed and not _valid_local_host_scope(listed['hostScope']))):
        return {'available': False, 'count': 0, 'pruned': [], 'remaining': [], 'unsupported_reason': None}

    candidate_rows: list[tuple[dict[str, Any], str]] = []
    candidate_wts: set[str] = set()
    for row in listed['agents']:
        if not isinstance(row, dict):
            continue
        if row.get('kind') != 'terminal' or row.get('hostId') not in (None, 'local'):
            continue
        wt_id = str(row.get('worktreeId') or '')
        wt_path = wt_id.split('::', 1)[1] if '::' in wt_id else ''
        if row.get('repo') != env.project and wt_path not in worktrees:
            continue
        sid = row.get('orcaSessionId')
        if not isinstance(sid, str) or not sid:
            continue
        if launch.is_worker_title(row.get('title')):
            continue
        candidate_rows.append((row, wt_path))
        if wt_path:
            candidate_wts.add(wt_path)

    live_terms_by_wt: dict[str, list[dict[str, Any]]] = {}
    for wt_path in sorted(candidate_wts):
        terms = _list_live_terminals_for_worktree(env, wt_path)
        if terms is not None:
            live_terms_by_wt[wt_path] = terms

    dead: list[dict[str, Any]] = []
    for row, wt_path in candidate_rows:
        sid = row['orcaSessionId']
        raw_pk = row.get('paneKey')
        pk = raw_pk.strip() if isinstance(raw_pk, str) and raw_pk.strip() else None
        if wt_path in live_terms_by_wt:
            sleeping = launch._find_sleeping_terminal_agents(
                [row], live_terms_by_wt[wt_path],
                agent_show_reader=lambda sid: _orca_json(env, ['orca', 'agent', 'show', sid, '--json'], timeout=10),
            )
            if not sleeping:
                continue
            dead.append({key: sleeping[0][key] for key in (
                'orcaSessionId', 'workspace', 'worktree', 'paneKey', 'places_empty', 'title',
            )})
        else:
            if row.get('state') != 'done':
                continue
            shown = _orca_json(env, ['orca', 'agent', 'show', sid, '--json'], timeout=10)
            if _valid_agent_show_dead(row, shown):
                dead.append({
                    'orcaSessionId': sid,
                    'workspace': row.get('workspace') or '',
                    'worktree': wt_path,
                    'paneKey': pk,
                    'places_empty': True,
                    'title': row.get('title') or '',
                })

    pruned: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []
    unsupported_reason: str | None = None
    if dead:
        if callable(env.prune_dead_sidebar_row) and not dry_run:
            for item in dead:
                if env.prune_dead_sidebar_row(item):
                    pruned.append(item)
                else:
                    remaining.append(item)
        else:
            remaining = list(dead)
            if not callable(env.prune_dead_sidebar_row):
                unsupported_reason = 'orca_cli_no_dead_agent_prune'

    return {
        'available': True,
        'count': len(dead),
        'pruned': pruned,
        'remaining': remaining,
        'unsupported_reason': unsupported_reason,
    }


def _settle_manual_restart_period(env, objective, *, dry_run):
    if not dry_run:
        with contextlib.suppress(sr.StartReadyRefused), sr._admission_attempt(
            env.delivery_admission(), 'manual_restart', objective,
        ) as (_, attempt):
            attempt.admitted = True  # A conclusive hold or wait ends the earlier admission-refusal period.


def run_resume_all(*, dry_run: bool = False, env: ResumeStoppedEnv | None = None) -> tuple[int, dict[str, Any]]:
    """Resume every open coordinator after an Orca update or drain (reuses restored/live panes, never duplicates)."""
    env = env or ResumeStoppedEnv()
    try:
        if env.effective_uid() == 0:
            raise ResumeStoppedRefused('root_forbidden', 'omctl tasks coordinators resume-all runs as j3w1, never as root.')
        lead_run: str | None = None
        if not dry_run:
            try:
                lead_run = sr._verify_dev_os_lead(env)  # type: ignore[arg-type]
            except sr.StartReadyRefused as exc:
                raise ResumeStoppedRefused(exc.code, exc.message, exc.detail) from None

        repo_rows, refusals = _read_pod_snapshot(env)
        pod_hold = _read_pod_role_hold(env)
        results: list[dict[str, Any]] = []
        if not repo_rows:
            return 0, {
                'ok': True,
                'dry_run': dry_run,
                'repository': env.repo_slug,
                'lead_run': lead_run,
                'results': results,
            }

        objectives_dir = env.resolved_pod_objectives_dir()
        owner_uid = env.expected_owner_uid()
        wt_root = (
            env.admission_env.resolved_worktrees_root()
            if env.admission_env is not None else c.HOME / 'worktrees'
        )
        ps_inv = (
            None if (not dry_run or callable(env.seat_observer))
            else _orca_json(env, ['orca', 'worktree', 'ps', '--limit', '500', '--json'])
        )
        issue_cache: dict[int, dict[str, Any] | None] = {}
        rel_cache: dict[str, Any] = {}
        resumer = env.resume_coordinator if callable(env.resume_coordinator) else launch.resume_coordinator

        for row in repo_rows:
            base: dict[str, Any] = {
                'objective': row.objective,
                'worktree': row.worktree,
                'run': row.run,
            }
            reserved_detail = launch.reserved_role_worktree_reason(
                row.worktree, branch=row.branch, worktrees_root=wt_root, check_git=True,
            )
            if reserved_detail is not None:
                _settle_manual_restart_period(env, row.objective, dry_run=dry_run)
                results.append({**base, 'outcome': 'held', 'reason': 'reserved_role_worktree', 'detail': reserved_detail})
                continue
            hold_reason: str | None = pod_hold
            hold_unknown: str | None = None
            if hold_reason is None:
                try:
                    issue_num = sr._objective_issue_number(
                        row, env.repo_slug, objectives_dir=objectives_dir, owner_uid=owner_uid,
                    )
                except sr.StartReadyRefused as exc:
                    issue_num = None
                    hold_unknown = exc.code
                if issue_num is not None:
                    info = _fetch_issue(issue_num, env, issue_cache)
                    if info is None or not isinstance(info.get('labels'), list):
                        hold_unknown = 'github_unavailable'
                    elif (hold_labels := sr.hold_or_wait_labels(info['labels'])):
                        hold_reason = sr.HOLD_LABEL if sr.HOLD_LABEL in hold_labels else hold_labels[0]

            if hold_reason is not None:
                _settle_manual_restart_period(env, row.objective, dry_run=dry_run)
                results.append({**base, 'outcome': 'held', 'reason': hold_reason})
                continue
            if hold_unknown is not None:
                results.append({**base, 'outcome': 'held', 'reason': hold_unknown})
                continue

            wait_state, wait_detail = _evaluate_waits(row, env, issue_cache, rel_cache)
            if wait_state == 'unmet':
                _settle_manual_restart_period(env, row.objective, dry_run=dry_run)
                results.append({**base, 'outcome': 'held', 'reason': wait_detail or 'waits_unmet'})
                continue
            if wait_state == 'unknown':
                results.append({**base, 'outcome': 'held', 'reason': wait_detail or 'unknown_waits'})
                continue
            if not row.worktree:
                results.append({**base, 'outcome': 'held', 'reason': 'worktree_missing'})
                continue

            if dry_run:
                seat = _observe_seat(row, refusals, env, ps_inv)
                seat_state = seat.get('state', 'unknown')
                handle = seat.get('handle')
                if seat_state == 'restored_idle':
                    results.append({**base, 'outcome': 'reused', 'reason': 'restored_pane_to_adopt', 'terminal': handle})
                elif seat_state == 'live_idle':
                    results.append({**base, 'outcome': 'reused', 'reason': 'already_live_idle', 'terminal': handle})
                elif seat_state in ('live_busy', 'booting'):
                    results.append({**base, 'outcome': 'reused', 'reason': f'already_{seat_state}', 'terminal': handle})
                elif seat_state == 'live_elsewhere':    # the real run refuses it too: coordinator_active
                    results.append({**base, 'outcome': 'held', 'reason': 'coordinator_active_elsewhere', 'terminal': handle,
                                    'detail': f'{handle} holds this Run and works in another worktree; nothing to resume.'})
                elif seat_state == 'dead':
                    sleeping_match = None
                    ag_res = _orca_json(
                        env, ['orca', 'agent', 'list', '--worktree', 'path:' + row.worktree, '--json'], timeout=10,
                    )
                    tm_res = _list_live_terminals_for_worktree(env, row.worktree)
                    ag_ok = (isinstance(ag_res, dict)
                             and isinstance(ag_res.get('agents'), list)
                             and _valid_inventory_paging(ag_res, ag_res['agents'])
                             and ('hostScope' not in ag_res or _valid_local_host_scope(ag_res['hostScope'])))
                    if ag_res is not None and not ag_ok:
                        results.append({**base, 'outcome': 'held', 'reason': 'orca_agent_list_unavailable'})
                        continue
                    if ag_ok and tm_res is not None:
                        run_holder_id, run_pk = None, None
                        if row.run:
                            rr = _orca_json(env, ['orca', 'orchestration', 'run-show', '--id', row.run, '--full', '--json'])
                            ro = rr.get('run') if isinstance(rr, dict) else None
                            if isinstance(ro, dict):
                                run_holder_id = ro.get('coordinator_handle')
                                run_pk = ro.get('coordinator_pane_key')
                        try:
                            sleeping = launch._find_sleeping_terminal_agents(
                                ag_res['agents'],
                                tm_res,
                                worktree=row.worktree,
                                agent_show_reader=lambda sid: _orca_json(env, ['orca', 'agent', 'show', sid, '--json'], timeout=10),
                                exclude_empty_places=True,
                            )
                        except launch.Refused as exc:
                            results.append({**base, 'outcome': 'held', 'reason': exc.code, 'detail': exc.detail})
                            continue
                        sleeping_match = launch._match_pod_recorded_sleeping_session(
                            sleeping, worktree=row.worktree, run_holder=run_holder_id, run_pane_key=run_pk,
                        )
                    if sleeping_match is not None:
                        results.append({
                            **base,
                            'outcome': 'held',
                            'reason': 'coordinator_asleep',
                            'detail': launch.COORDINATOR_ASLEEP_HINT,
                            'sleeping_session_id': sleeping_match.get('orcaSessionId'),
                        })
                    else:
                        results.append({**base, 'outcome': 'launched', 'reason': 'would_launch_dead'})
                elif seat_state == 'stopped_quota':
                    results.append({**base, 'outcome': 'launched', 'reason': 'would_launch_stopped_quota'})
                elif seat_state == 'multiple':
                    results.append({**base, 'outcome': 'held', 'reason': 'multiple_coordinator_panes'})
                else:
                    results.append({**base, 'outcome': 'held', 'reason': seat.get('reason') or 'seat_evidence_unavailable',
                                    **({'detail': seat['detail']} if seat.get('detail') else {})})
                continue

            try:
                sr_env = env.delivery_admission()
                with sr._admission_attempt(sr_env, 'manual_restart', row.objective) as (fd, attempt):
                    _check_watch_restart_claim(fd, row.objective, sr_env)
                    sr._check_memory(sr_env)
                    sr._check_pressure(sr_env, dir_fd=fd)
                    resumed = resumer(row.worktree, objective=row.objective)
                    attempt.admitted = True
            except sr.StartReadyRefused as exc:
                results.append({**base, 'outcome': 'held', 'reason': exc.code, 'detail': exc.detail})
                continue
            except launch.Refused as exc:
                detail = str(exc.detail or '')
                if exc.code == 'coordinator_active' and ('booting' in detail or 'still working' in detail):
                    reason = 'already_booting' if 'booting' in detail else 'already_active'
                    results.append({**base, 'outcome': 'reused', 'reason': reason, 'detail': detail or None})
                else:
                    results.append({**base, 'outcome': 'held', 'reason': exc.code, 'detail': detail or None})
                continue

            if not isinstance(resumed, dict) or resumed.get('ok') is not True:
                code = str(resumed.get('code') or 'resume_unconfirmed') if isinstance(resumed, dict) else 'resume_unconfirmed'
                detail = resumed.get('detail') if isinstance(resumed, dict) else None
                results.append({**base, 'outcome': 'held', 'reason': code, 'detail': detail})
                continue

            action = str(resumed.get('action') or 'resumed')
            term = resumed.get('terminal') if isinstance(resumed.get('terminal'), dict) else {}
            handle = term.get('handle')
            route = resumed.get('route') if isinstance(resumed.get('route'), dict) else None
            closed_shells = list(resumed.get('closed_bare_shells') or ())
            if action == 'reuse_restored':
                outcome = 'reused'
                reason = 'restored_pane_adopted'
            elif action == 'reuse_idle':
                outcome = 'reused'
                reason = 'already_live_idle'
            else:
                outcome = 'launched'
                reason = str(resumed.get('handoff_reason') or action)
            item_out: dict[str, Any] = {
                **base,
                'outcome': outcome,
                'reason': reason,
                'action': action,
                'route': route,
                'terminal': handle,
                'prompt_sent': bool(resumed.get('prompt_sent')),
                'closed_bare_shells': closed_shells,
            }
            results.append(item_out)

        # c7: Check unread Run mail on resumed/reused coordinators; wake idle bound panes and flag stalled seats.
        for item in results:
            run_id = item.get('run')
            handle = item.get('terminal')
            if not run_id or item.get('outcome') not in ('reused', 'launched'):
                continue
            mail = _peek_unread_run_mail(run_id, env)
            if mail.get('unreadable'):
                item['unread_mail'] = 'unreadable'
            if mail['unread_count'] > 0:
                item['unread_mail_count'] = mail['unread_count']
                item['oldest_unread_minutes'] = mail['oldest_unread_minutes']
                item['stalled'] = mail['stalled']
                if (not dry_run and item.get('outcome') == 'reused'
                        and item.get('reason') == 'already_live_idle'
                        and isinstance(handle, str) and launch.HANDLE.fullmatch(handle) and mail['holder'] == handle):
                    wake_text = (
                        f"You have {mail['unread_count']} orchestration message(s). "
                        f"Run `orca orchestration check --run {run_id} --terminal {handle}`."
                    )
                    send_res = _orca_json(
                        env, ['orca', 'terminal', 'send', '--terminal', handle, '--text', wake_text, '--enter', '--json'],
                    )
                    send_row = send_res.get('send') if isinstance(send_res, dict) else None
                    item['mail_wake_sent'] = isinstance(send_row, dict) and send_row.get('accepted') is True

        # c6/c8b: Inspect sleeping Orca sidebar rows using `orca terminal list` + `orca agent list`.
        known_worktrees = {
            row.worktree for row in repo_rows
            if row.worktree and launch.reserved_role_worktree_reason(
                row.worktree, branch=row.branch, worktrees_root=wt_root, check_git=True,
            ) is None
        }
        dead_sidebar = prune_dead_sidebar_rows(
            worktrees=known_worktrees,
            dry_run=dry_run,
            env=env,
        )

        return 0, {
            'ok': True,
            'dry_run': dry_run,
            'repository': env.repo_slug,
            'lead_run': lead_run,
            'results': results,
            'dead_sidebar_rows': dead_sidebar,
        }
    except ResumeStoppedRefused as exc:
        return 3, {
            'ok': False,
            'refused': True,
            'code': exc.code,
            'repository': env.repo_slug,
            'message': exc.message,
            'detail': exc.detail,
        }


def render_resume_all_text(result: dict[str, Any]) -> str:
    if result.get('refused'):
        return f"Refused ({result.get('code', 'refused')}): {result.get('message', '')}"
    header = f"coordinators resume-all {result['repository']}" + (' [dry-run]' if result.get('dry_run') else '')
    rows = result.get('results') or ()
    if not rows:
        return f'{header}: no open objectives.'
    lines = [header]
    for row in rows:
        parts = [str(row.get('reason') or '')]
        route = row.get('route')
        if isinstance(route, dict) and route.get('agent'):
            parts.append(f"{route.get('agent')}/{route.get('model', '?')}/{route.get('effort', '?')}")
        if row.get('terminal'):
            parts.append(str(row['terminal']))
        if row.get('mail_wake_sent'):
            parts.append('mail_wake_sent')
        if row.get('stalled'):
            mins = row.get('oldest_unread_minutes')
            parts.append(f'STALLED unread mail {mins}m')
        if row.get('unread_mail'):
            parts.append(f"unread_mail={row['unread_mail']}")
        meta = '; '.join(p for p in parts if p)
        lines.append(f"{row['objective']}: {row['outcome']} ({meta})")
    dead = result.get('dead_sidebar_rows')
    if isinstance(dead, dict) and dead.get('count', 0) > 0:
        pruned_n = len(dead.get('pruned') or ())
        rem_n = len(dead.get('remaining') or ())
        note = f" [{dead['unsupported_reason']}]" if dead.get('unsupported_reason') else ''
        lines.append(f"dead_sidebar_rows: {dead['count']} found, {pruned_n} pruned, {rem_n} remaining{note}")
    return '\n'.join(lines)


def parse_resume_all_args(argv: list[str] | None) -> tuple[bool, bool, str | None]:
    tokens = list(sys.argv[1:] if argv is None else argv)
    dry_run = False
    as_json = False
    for tok in tokens:
        if tok == '--dry-run':
            if dry_run:
                return False, False, 'Duplicate flag: --dry-run'
            dry_run = True
        elif tok == '--json':
            if as_json:
                return False, False, 'Duplicate flag: --json'
            as_json = True
        else:
            return False, False, f'Unsupported argument: {tok} (only --dry-run and --json are supported)'
    return dry_run, as_json, None


def resume_all_main(argv: list[str] | None = None, *, env: ResumeStoppedEnv | None = None) -> int:
    dry_run, as_json, err = parse_resume_all_args(argv)
    if err is not None:
        print(f'Error: {err}', file=sys.stderr)
        return 2
    code, result = run_resume_all(dry_run=dry_run, env=env)
    if as_json:
        print(json.dumps(result, sort_keys=True), file=sys.stderr if code >= 2 else sys.stdout)
    else:
        print(render_resume_all_text(result), file=sys.stderr if code >= 2 else sys.stdout)
    return code
