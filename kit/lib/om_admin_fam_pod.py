"""What remains of the Pod objective family (#403): the native Orca/Pod readers and helpers live code still uses.

OS no longer starts, continues, observes, messages, follows up or retires a Pod objective: the nine
`pod.objective.*` capabilities are retired (om_admin_capabilities.RETIRED), their stored operations load and show
as records only, and Pod 0.22 coordinators run `pod open` themselves. This module is not a family any more
(om_admin_families.MODULES does not list it). What stays has live callers outside it:

  Native            the owner-confined orca and pod CLI calls (#404 keeps `Native(project)` and
                    `orca(*words, write=, timeout=)` exactly), the board's objective reads and Pod's eligible
                    routes for a lead's own Codex route
  relays            the work family's and the monitor's Run mailbox sends through a CE relay terminal
  terminals, Runs   terminal_rows, bound_runs, confirm_run and readiness for the roles,
                    projectless work, Orca recovery and the work board, and bounded_observations, the complete
                    parallel read under one caller deadline
  processes         provider_shell, process_live, shell_idle and launcher_bracket for the roles
  stored starts     STARTS, STARTED and coordinator_launch_spec, which read the start records an earlier
                    release left (Orca recovery)

Every orca and pod command runs as j3w1 in an owner-confined transient unit (om_hermes_broker.owner_unit). Its
output is a claim, kept only as bounded, redacted readback; a terminal's screen preview is never kept.
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import contextvars
import datetime
import hashlib
import json
import math
import os
import pathlib
import re
import stat
import subprocess
import time
import uuid

import om_agents

#: Provider launchers for retained coordinator records.
COORDINATORS = {'claude': ('claude', '/pod'), 'codex': ('codex', '$pod')}
ORCA = 'orca-ide'
NAMESPACE = uuid.UUID('5c0d7f3e-62a0-4e48-8d3a-ce0000062d03')
#: Orca's codes for a runtime that did not answer: an outage, never a refusal or "no objective".
OUTAGE = frozenset({'runtime_unavailable', 'runtime_timeout', 'runtime_access_denied', 'runtime_open_failed',
                    'runtime_open_timeout', 'runtime_serve_failed', 'invalid_runtime_response', 'orca_unavailable'})
#: Operations that start a coordinator: a fresh start, or a successor continuing one whose coordinator is gone.
STARTS = ('pod.objective.start', 'pod.objective.continue')
RELAY_PROJECT = 'os'
INBOX_LIMIT = 1000
#: Orca's Run inventory is read whole, in pages of RUN_PAGE (Orca's own maximum), up to RUN_PAGES pages. Orca keeps
#: every Run it ever made, so the ceiling sits far above real use: 3 pages of 50 refused every start once this
#: machine held 152 Runs (4.3.33). Beyond it the inventory is still refused as incomplete, never guessed.
RUN_PAGE = 100
RUN_PAGES = 50
DETAIL = 240
#: Source kinds admission verified as the owner's own instruction (om_admin.verify_source). Only these let
#: a message speak as the owner; the monitor's standing authority and a bare read never do.
OWNER_SOURCES = ('telegram', 'github', 'chat', 'owner-cli')
POD_HOLD_ACTIONS = frozenset(('drain', 'pause', 'unpause'))
POD_HOLD_TARGETS = frozenset(('agy-gemini', 'agy-claude'))
POD_RESET_POOLS = POD_HOLD_TARGETS | {'codex', 'claude-max'}
_POD_HOLD_OWNER = re.compile(r'[a-z][a-z0-9_.-]{0,63}')
_POD_RESET_SOURCE = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}')


def _validate_pod_hold_reason(reason: str) -> str:
    if not isinstance(reason, str):
        raise ValueError('Pod hold reason must be text.')
    cleaned = ' '.join(reason.split())
    if (not cleaned or len(cleaned) > 160 or not cleaned.isprintable()
            or ("'" in cleaned and '"' in cleaned)
            or any(token.lstrip('\'"([{<').startswith(('owner=', 'until=', 'ttl=')) for token in cleaned.split())):
        raise ValueError('Invalid Pod hold reason.')
    return cleaned


# ---------- small pure helpers ----------

def clean(value, limit=DETAIL) -> str:
    """Native text for a record or a reply: printable, redacted, bounded."""
    from om_redact import sanitize
    text = ''.join(ch if ch.isprintable() else ' ' for ch in str('' if value is None else value))
    return sanitize(text)[0].strip()[:limit]


def words(value, limit) -> str:
    """Native text the owner reads (a coordinator title, a wait): cleaned, then cut at a word with '…', never
    mid-word (AC19 run 2: "…external CE Her", "…to this coordi")."""
    import om_report
    return om_report.clip(' '.join(clean(value, 1000).split()), limit)   # a line break in a request is one space


def _tail(err) -> str:
    text = err.decode(errors='replace') if isinstance(err, bytes) else str(err or '')
    return clean(text[-4 * DETAIL:])[-DETAIL:]


def request_id(op_id, purpose, handle) -> str:
    """One --retry-request identity per operation, purpose and terminal: a retry replays Orca's
    receipt; a different terminal is a different request."""
    seed_handle = REQUEST_ID_SCOPE_SENDER if handle == SERVICE_SENDER else handle
    return str(uuid.uuid5(NAMESPACE, op_id + ':' + purpose + ':' + seed_handle))


def coordinator_launch_spec(route, pod, *, resume=None):
    """One source for the launch argv AND its native-readback projection.

    A request, never effective readback or Pod lifecycle authority. Recovery uses
    this same builder, including the task selector used by the statusLine writer.
    """
    import om_roles_thin as om_roles
    command = COORDINATORS[pod['coordinator']][0]
    selected = dict((route or {}).get('requested') or {})
    selected.setdefault('agent', pod['coordinator'])
    projection = om_roles.provider_launch_projection(dict(pod,
        title=pod.get('title'), worktree=pod.get('worktree'), requested_route=selected,
        status_task=pod.get('task'), status_nonce=pod.get('status_nonce') if selected.get('model') else None,
        boot_id=pod.get('status_boot_id'), run=(((pod.get('links') or {}).get('run') or {}).get('run')
                                             or pod.get('run')),
        requested_provider_session=resume or pod.get('requested_provider_session'),
        session_reuse={'mode': 'resumed', 'session': resume} if resume else {}))
    if not route or not route['requested'].get('model'):
        if pod['coordinator'] == 'claude':
            return {'argv': [command, '--settings', json.dumps(projection['settings'])], 'projection': projection}
        return {'argv': [command], 'projection': projection}
    flags = (['--config', 'model_reasoning_effort="' + selected['effort'] + '"', *om_roles.footer_config_args(include_usage=True)]
             if selected['agent'] == 'codex' else ['--effort', selected['effort'], '--name', projection['title']])
    if selected['agent'] == 'claude':
        if projection['status_nonce']:
            flags += ['--resume' if resume else '--session-id', projection['session']]
        else:
            if resume:
                flags += ['--resume', resume]
        flags += ['--settings', json.dumps(projection['settings'], sort_keys=True)]
    return {'argv': [command, *(['resume', projection['session']] if selected['agent'] == 'codex' and resume else []),
                     '--model', selected['model'], *flags], 'projection': projection}


def _sha(text) -> str:
    return 'sha256:' + hashlib.sha256(text.encode()).hexdigest()


def _same(a, b) -> bool:
    return bool(a) and bool(b) and os.path.normpath(str(a)) == os.path.normpath(str(b))


def verified(**fields) -> dict:
    return dict(fields, state='verified', code=None, detail=None)


def failed(code, detail, **fields) -> dict:
    return dict(fields, state='failed', code=clean(code, 64), detail=clean(detail))


def uncertain(code, detail, **fields) -> dict:
    return dict(fields, state='uncertain', code=clean(code, 64), detail=clean(detail))


# ---------- the native CLIs, each call its own owner-confined unit ----------

def parse_orca(rc, out, err, *, orchestration=False, words=None) -> dict:
    """Orca's JSON envelope as {'ok', 'result'} or {'ok': False, 'code', 'outage', 'message'}.
    No envelope at all is an outage: Orca did not answer. A successful orchestration answer must
    carry its request id and runtime (om_core.orca_envelope_problem), or it is orca_contract (#358)."""
    try:
        value = json.loads(out.decode(errors='replace')) if out and out.strip() else None
    except (ValueError, RecursionError):
        value = None
    if isinstance(value, dict) and value.get('ok') is True and isinstance(value.get('result'), dict):
        if orchestration:
            import om_core
            problem = om_core.orca_envelope_problem(value)
            if problem:
                return {'ok': False, 'code': 'orca_contract', 'outage': False, 'message': problem}
        metadata = value.get('_meta')
        runtime = metadata.get('runtimeId') if isinstance(metadata, dict) else None
        return {'ok': True, 'result': value['result'], **({'_meta': {'runtimeId': runtime}} if isinstance(runtime, str)
                and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,119}', runtime) else {})}
    if isinstance(value, dict) and value.get('ok') is False and isinstance(value.get('error'), dict):
        if orchestration and words is not None and type(rc) is int and rc != 0:
            import om_core
            if om_core.orca_full_refusal(words, value):
                # Exact parse-time refusal of `--full` happens before Orca contacts its runtime, so
                # nothing was executed or sent and a later retry with the same request id cannot send twice.
                # Classify only this exact refusal as `orca_contract` with `outage=True` so no reader treats
                # it as "no Run", "terminal gone", or a final "mail not delivered" (#439).
                return {'ok': False, 'code': 'orca_contract', 'outage': True,
                        'message': clean(value['error'].get('message'))}
        code = clean(value['error'].get('code') or 'runtime_error', 64)
        result = {'ok': False, 'code': code, 'outage': code in OUTAGE, 'message': clean(value['error'].get('message'))}
        raw_code = value['error'].get('code')
        if type(rc) is int and rc != 0 and (
                raw_code in ('terminal_handle_stale', 'terminal_not_found', 'selector_not_found')
                or (orchestration and raw_code == 'run_not_found')):
            from om_core import ORCA_REQUEST_ID, ORCA_RUNTIME_ID
            meta = value.get('_meta')
            runtime = meta.get('runtimeId') if isinstance(meta, dict) else None
            request = value.get('id')
            if (isinstance(runtime, str) and ORCA_RUNTIME_ID.fullmatch(runtime)
                    and isinstance(request, str) and ORCA_REQUEST_ID.fullmatch(request)):
                result['_meta'] = {'runtimeId': runtime}
                if raw_code == 'selector_not_found':
                    data = value['error'].get('data')
                    selector = data.get('selector') if isinstance(data, dict) else None
                    if isinstance(selector, str) and selector:
                        result['selector'] = selector
        return result
    return {'ok': False, 'code': 'orca_unavailable', 'outage': True,
            'message': 'Orca did not answer with its JSON envelope (exit ' + str(rc) + ')' + (': ' + _tail(err) if err else '')}


def pod_state_env(env=None, *, home=None) -> dict[str, str]:
    """Preserve explicit Pod state selection (`POD_STATE_HOME` / `XDG_STATE_HOME`) via om_pod_reads."""
    import om_pod_reads
    source = os.environ if env is None else env
    if 'POD_STATE_HOME' in source:
        raw = source['POD_STATE_HOME']
        if not isinstance(raw, str) or any(ord(ch) < 32 for ch in raw):
            raise om_pod_reads.Problem('pod_state_home_invalid', 'POD_STATE_HOME contains invalid characters.')
        target = om_pod_reads.pod_objectives_home(env=source, home=home)
        return {'POD_STATE_HOME': str(target.parent)}
    if 'XDG_STATE_HOME' in source:
        raw = source['XDG_STATE_HOME']
        if isinstance(raw, str) and raw and any(ord(ch) < 32 for ch in raw):
            raise om_pod_reads.Problem('pod_state_home_invalid', 'XDG_STATE_HOME contains invalid characters.')
        target = om_pod_reads.pod_objectives_home(env=source, home=home)
        default = om_pod_reads.pod_objectives_home(env={}, home=home)
        if target != default:
            return {'XDG_STATE_HOME': str(target.parents[1])}
    return {}


class Native:
    """The orca and pod CLIs as j3w1: reads in the worker invariant, changes in the project's own
    worker boundary, each in a fresh transient unit (the broker's owner_unit)."""

    def __init__(self, project, run=None, *, store=None):
        import om_hermes_broker as hb
        self.hb, self.project, self.run = hb, project, run or hb.owner_unit
        self.store = store

    def _pod_config_props(self, *, end_notices=False):
        """Worker invariant with space for Pod's atomic config and optional notice writes."""
        writable = [self.hb.HOME / '.config/pod']
        if end_notices:
            writable.append(self.hb.HOME / '.local/state/pod')
        return [*self.hb.observe_props(), 'ReadWritePaths=' + ' '.join(map(str, writable))]

    def _run_unit(self, argv, props, *, write=False, timeout=90, cwd=None, bounded_read=False, stdin=None,
                  env_extra=None, host_pids=False, task_deadline_ns=None):
        import om_admin_store as st
        st.admission_check()
        deadline = st.admission_deadline()
        if deadline is not None and not write:
            bounded_read = True
        if bounded_read and write:
            raise ValueError('A bounded discovery read cannot be a mutation.')
        if task_deadline_ns is not None and not write:
            raise ValueError('A task deadline requires a mutation.')
        if host_pids and not bounded_read:
            raise ValueError('Native provider evidence requires a bounded observation.')
        if stdin is not None and (write or not bounded_read or not isinstance(stdin, bytes)
                                  or len(stdin) > 1024 * 1024):
            raise ValueError('Only a bounded observation accepts at most 1 MiB of request bytes.')
        if host_pids:
            props = ['PrivatePIDs=no' if prop == 'PrivatePIDs=yes' else prop for prop in props]
        env = dict(self.hb.env_values(), PATH=self.hb.ROOT_PATH)
        if env_extra:
            env.update(env_extra)
        try:
            st.admission_check()
            if deadline is not None and not write:
                timeout = min(timeout, deadline - time.monotonic())
                if timeout < .001:
                    from om_peer import Refusal
                    raise Refusal('admission_deadline', 'Too little caller budget remains for another confined read.')
            result = self.run(argv, props, env,
                            timeout=timeout, kind='task' if write else 'observe', cwd=cwd,
                            **({'stdin': stdin} if stdin is not None else {}),
                            **({'task_deadline_ns': task_deadline_ns} if task_deadline_ns is not None else {}),
                            **({'bounded_read': True} if bounded_read else {}))
            st.admission_check()
            return result
        except (OSError, subprocess.TimeoutExpired) as e:
            st.admission_check()
            return None, b'', type(e).__name__.encode()

    def call(self, argv, *, write=False, timeout=90, cwd=None, bounded_read=False, stdin=None, env_extra=None,
             host_pids=False, task_deadline_ns=None):
        props = self.hb.project_props(self.project) if write else self.hb.observe_props()
        return self._run_unit(argv, props, write=write, timeout=timeout, cwd=cwd,
                              bounded_read=bounded_read, stdin=stdin, env_extra=env_extra, host_pids=host_pids,
                              **({'task_deadline_ns': task_deadline_ns} if task_deadline_ns is not None else {}))

    def orca(self, *words, write=False, timeout=90, bounded_read=False, full_only=False,
             deadline=None, min_timeout=None, task_deadline_ns=None) -> dict:
        import om_core as c
        # An orchestration command asks for Orca's full record (#358): 1.4.251 prints a concise view by default.
        if write and (deadline is not None or min_timeout is not None):
            raise ValueError('A budgeted Orca read cannot be a mutation.')
        if task_deadline_ns is not None and not write:
            raise ValueError('A task deadline requires a mutation.')
        if deadline is None:
            if min_timeout is not None:
                raise ValueError('A minimum read budget floor requires a deadline.')
            result = self.call(
                c.orca_argv(ORCA, words), write=write, timeout=timeout, bounded_read=bounded_read,
                **({'task_deadline_ns': task_deadline_ns} if task_deadline_ns is not None else {}),
            )
            return parse_orca(*result, orchestration=words[:1] == ('orchestration',), words=words)

        if type(deadline) not in (int, float) or not math.isfinite(deadline):
            raise ValueError('A read deadline must be a finite numeric monotonic timestamp.')
        if type(timeout) not in (int, float) or math.isnan(timeout):
            raise ValueError('A read timeout must be numeric.')
        if min_timeout is None:
            floor = 0.001
        else:
            if type(min_timeout) not in (int, float) or not math.isfinite(min_timeout) or min_timeout < 0:
                raise ValueError('A minimum read budget floor must be finite and non-negative.')
            floor = float(min_timeout)

        remaining = deadline - time.monotonic()
        call_timeout = min(timeout, remaining)
        effective_floor = max(floor, 0.001) if bounded_read else floor
        if not (call_timeout > 0 and call_timeout >= effective_floor):
            result = (None, b'', b'ReadBudgetExhausted')
        else:
            result = self.call(c.orca_argv(ORCA, words), write=write, timeout=call_timeout, bounded_read=bounded_read)
            if time.monotonic() >= deadline:
                result = (None, b'', b'ReadDeadlineExceeded')
        return parse_orca(*result, orchestration=words[:1] == ('orchestration',), words=words)

    def agy_usage(self, *, timeout=20.0) -> dict:
        """Run one fixed bounded ``agy usage --json`` observation as j3w1 (no shell, no prompt)."""
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0.001 <= timeout <= 60:
            raise ValueError('agy_usage timeout must be a finite number in 0.001..60 seconds.')
        argv = [str(self.hb.HOME / '.local/bin/agy'), 'usage', '--json']
        rc, out, err = self.call(argv, write=False, timeout=timeout, bounded_read=True)
        if rc is None:
            err_name = err.decode(errors='replace').strip() if isinstance(err, (bytes, bytearray)) else str(err or '')
            return {'ok': False, 'code': 'timeout' if 'Timeout' in err_name else 'read_failed'}
        if rc != 0:
            return {'ok': False, 'code': 'agy_error'}
        if not out or not out.strip():
            return {'ok': False, 'code': 'bad_response'}
        try:
            payload = json.loads(out.decode(errors='replace'))
        except (ValueError, RecursionError):
            return {'ok': False, 'code': 'bad_response'}
        return payload if isinstance(payload, dict) else {'ok': False, 'code': 'bad_response'}

    def pod_pool_hold(self, action: str, target: str, *, owner: str,
                      reason: str | None = None, ttl: int | None = None, timeout: float = 15.0) -> dict:
        """Run one narrowed ``pod models --drain/--pause/--unpause`` AGY pool hold command as j3w1.

        Restricted to exact AGY pool keys with an explicit ``--owner`` (matching Pod's native owner
        collision check), confining writes strictly to ``~/.config/pod`` and redacting readback text.
        """
        if action not in POD_HOLD_ACTIONS:
            raise ValueError(f'Unsupported Pod pool hold action: {action!r}')
        if target not in POD_HOLD_TARGETS:
            raise ValueError(f'Unsupported Pod pool hold target: {target!r}')
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0.001 <= timeout <= 60:
            raise ValueError('pod_pool_hold timeout must be a finite number in 0.001..60 seconds.')
        if not isinstance(owner, str) or not _POD_HOLD_OWNER.fullmatch(owner):
            raise ValueError(f'Invalid Pod hold owner: {owner!r}')
        clean_reason = None
        if reason is not None:
            if action == 'unpause':
                raise ValueError('pod_pool_hold unpause does not accept a reason.')
            clean_reason = _validate_pod_hold_reason(reason)
        if ttl is not None:
            if action != 'pause':
                raise ValueError('pod_pool_hold ttl is only supported for pause.')
            if type(ttl) is not int or not 1 <= ttl <= 86400 * 14:
                raise ValueError(f'Invalid Pod hold ttl: {ttl!r}')
        words = ['models', '--' + action, target, '--owner', owner]
        if clean_reason is not None:
            words += ['--reason', clean_reason]
        if ttl is not None:
            words += ['--ttl', str(ttl)]
        rc, out, err = self._run_unit(
            self.hb.pod_command(*words), self._pod_config_props(), write=True, timeout=timeout,
        )
        out_text = out.decode(errors='replace') if isinstance(out, (bytes, bytearray)) else str(out or '')
        err_text = err.decode(errors='replace') if isinstance(err, (bytes, bytearray)) else str(err or '')
        return {
            'ok': rc == 0,
            'action': action,
            'target': target,
            'owner': owner,
            'path': str(self.hb.HOME / '.config/pod/config.yaml'),
            'argv': ['pod', *words],
            'rc': rc,
            'stdout': clean(out_text, DETAIL),
            'stderr': clean(err_text, DETAIL),
        }

    def pod_conditional_unpause(self, target: str, *, reason: str, owner: str | None = None,
                                timeout: float = 15.0) -> dict:
        """Unpause one exact pool hold as j3w1 only after re-reading Pod and matching exact reason+owner."""
        import om_quota_handoff as qh

        if target not in POD_RESET_POOLS:
            raise ValueError(f'Unsupported conditional unpause target: {target!r}')
        if qh.parse_conditional_pause_reason(reason) is None:
            raise ValueError('Conditional unpause requires an exact conditional pause reason.')
        if owner is not None and (not isinstance(owner, str) or not _POD_HOLD_OWNER.fullmatch(owner)):
            raise ValueError(f'Invalid Pod hold owner: {owner!r}')
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0.001 <= timeout <= 60:
            raise ValueError('pod_conditional_unpause timeout must be a finite number in 0.001..60 seconds.')
        before = qh.parse_pod_config_holds(
            self.eligible_routes(timeout=timeout, bounded_read=True),
            expected_path=self.hb.HOME / '.config/pod/config.yaml',
        )
        live = (before.get('paused_meta') or {}).get(target) if before.get('ok') else None
        if not (before.get('ok') and target in before['paused_agents']
                and isinstance(live, dict) and live.get('reason') == reason and live.get('owner') == owner):
            return {'ok': False, 'code': 'hold_changed', 'target': target, 'owner': owner}
        words = ['models', '--unpause', target] + (['--owner', owner] if owner else [])
        rc, out, err = self._run_unit(
            self.hb.pod_command(*words), self._pod_config_props(), write=True, timeout=timeout,
        )
        out_text = out.decode(errors='replace') if isinstance(out, (bytes, bytearray)) else str(out or '')
        err_text = err.decode(errors='replace') if isinstance(err, (bytes, bytearray)) else str(err or '')
        return {'ok': rc == 0, 'action': 'unpause', 'target': target, 'owner': owner, 'rc': rc,
                'argv': ['pod', *words], 'stdout': clean(out_text, DETAIL), 'stderr': clean(err_text, DETAIL)}

    def pod_overlay_end(self, pool: str, *, observed_at: float, source: str) -> dict:
        """Run Pod's weekly reset hook as the owner, with a fixed observation cutoff."""
        from om_pod_reads import successful_status

        if pool not in POD_RESET_POOLS:
            raise ValueError('Unsupported Pod reset pool.')
        if not isinstance(source, str) or not _POD_RESET_SOURCE.fullmatch(source):
            raise ValueError('Invalid Pod reset reading ID.')
        if type(observed_at) not in (int, float) or not 0 < observed_at < 253402300800:
            raise ValueError('Invalid Pod reset observation time.')
        at = datetime.datetime.fromtimestamp(observed_at, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        words = ('models', 'overlay', 'end', '--when', 'reset:' + pool, '--at', at, '--source', source, '--json')
        rc, out, _ = self._run_unit(
            self.hb.pod_command(*words), self._pod_config_props(end_notices=True), write=True, timeout=15.0,
        )
        result = successful_status(rc, out)
        if result is not None and isinstance(result.get('ended'), list):
            return {'ok': True}
        return {'ok': False, 'code': 'pod_overlay_end_failed'}

    def pod_status(self, run_id, worktree, *, timeout=120, bounded_read=False) -> dict | None:
        from om_pod_reads import loads, valid_status_decisions

        rc, out, err = self.call(self.hb.pod_command('status', '--run', run_id, '--json'), timeout=timeout,
                                  cwd=worktree, bounded_read=bounded_read)
        try:
            value = loads(out.decode(errors='replace')) if out and out.strip() else None
        except (ValueError, RecursionError):
            value = None
        if not valid_status_decisions(value):
            value = None
        problem = self.hb.pod_context_problem(value, self.project, run=run_id, worktree=worktree)
        if problem:
            return {'status': 'unavailable', 'blocker': problem, '_unreadable': 'exit ' + str(rc)}
        return value

    def pod_objective(self, objective, *, timeout=120, bounded_read=False, local=False) -> dict | None:
        """Pod's status of one recorded objective, asked from the project's canonical checkout: what a settled
        start reads once its own worktree is gone."""
        from om_pod_reads import loads, successful_status, valid_status_decisions

        options = ('--local',) if local else ()
        argv = self.hb.pod_command('status', '--objective', objective, *options, '--json')
        rc, out, err = self.call(argv, timeout=timeout, cwd=str(self.hb.HOME / 'dev' / self.project),
                                  bounded_read=bounded_read or local,
                                  **({'env_extra': pod_state_env(home=self.hb.HOME)} if local else {}))
        if local:
            value = successful_status(rc, out)
        else:
            try:
                value = loads(out.decode(errors='replace')) if out and out.strip() else None
            except (ValueError, RecursionError):
                return None
        return value if valid_status_decisions(value) else None

    def pod_objectives(self, *, timeout=30) -> list:
        """One confined `pod status --all --json` read of every open objective and its batch assignment detail.

        Returns om_pod_reads rows or raises om_pod_reads.Problem. Pod reads only its own files for this call.
        """
        import om_pod_reads
        extra = pod_state_env(os.environ, home=self.hb.HOME)
        if extra and self.run is self.hb.owner_unit and 'PrivateTmp=yes' in self.hb.observe_props():
            target = om_pod_reads.pod_objectives_home(env=os.environ, home=self.hb.HOME)
            norm = os.path.normpath(str(target))
            if norm in ('/tmp', '/var/tmp') or norm.startswith(('/tmp/', '/var/tmp/')):
                raise om_pod_reads.Problem(
                    'pod_state_home_inaccessible',
                    'Configured Pod state home under /tmp is hidden by the confined observer (PrivateTmp=yes).',
                )
        rc, out, _ = self.call(self.hb.pod_command('status', '--all', '--json'), timeout=timeout,
                               cwd=str(self.hb.HOME / 'dev' / self.project), bounded_read=True, env_extra=extra)
        return om_pod_reads.objectives(rc, out)

    def workers(self):
        """All Runs' worker exclusions, retaining the scope of a malformed row when it can be proved."""
        from om_orca_maintenance import _pages
        from om_roles_thin import HANDLE
        rows, why = _pages(self.orca, ('orchestration', 'worker-list'), 'workers', limit=100, pages=200)
        if rows is None:
            raise ValueError('worker inventory unavailable')
        normalized = []
        for row in rows:
            raw_resource = row.get('resource', {})
            resource = raw_resource if isinstance(raw_resource, dict) else {}
            handles = [row[k] for k in ('agentTerminalHandle', 'terminalHandle', 'terminal_handle', 'terminal')
                       if row.get(k) is not None] + ([resource['terminalHandle']] if resource.get('terminalHandle') is not None else [])
            valid = {h for h in handles if isinstance(h, str) and HANDLE.fullmatch(h)}
            if len(valid) == 1 and all(isinstance(h, str) and h in valid for h in handles) and (
                    raw_resource is None or isinstance(raw_resource, dict)):
                normalized.append(dict(row, terminal=handles[0]))
                continue
            if (not handles and {'agentTerminalHandle', 'resource', 'terminalState'} <= row.keys()
                    and raw_resource is None and row['terminalState'] is None
                    and (row.get('dispatchStatus'), row.get('workerState')) in
                    (('completed', 'succeeded'), ('completed', 'unsupervised'),
                     ('failed', 'failed'), ('failed', 'stopped'), ('failed', 'abandoned'))):
                continue  # Native history explicitly describes a finished dispatch with no terminal resource.
            projection = row.get('projection')
            workspace = projection.get('workspace') if isinstance(projection, dict) else None
            ids = [resource.get('worktreeId'), workspace.get('id') if isinstance(workspace, dict) else None]
            scopes = {ident for ident in ids if isinstance(ident, str) and '::/' in ident}
            if len(scopes) != 1 or any(ident is not None and
                    (not isinstance(ident, str) or ident not in scopes) for ident in ids):
                raise ValueError('worker handle and worktree scope are unverified')
            normalized.extend({'terminal': handle} for handle in sorted(valid))
            normalized.append({'unverified_worktree': scopes.pop()})
        return normalized

    def eligible_routes(self, *, timeout=30, bounded_read=False):
        """Pod 0.22's route read, `pod config --json`, as j3w1 in the confined observer: the JSON object Pod printed,
        or None. Pod exits 0 for an absent or invalid preference file too, so callers read it only through
        om_pod_reads.routes (or validated hold readers). A duplicated key at any depth is unreadable, never
        last-key-wins (om_pod_reads.loads). Never `pod config edit`: OS does not open or change j3w1's
        preference file."""
        import om_pod_reads
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0.001 <= timeout <= 60:
            raise ValueError('eligible_routes timeout must be a finite number in 0.001..60 seconds.')
        rc, out, _ = self.call(self.hb.pod_command('config', '--json'), timeout=timeout,
                               cwd=str(self.hb.HOME / 'dev' / self.project),
                               bounded_read=bounded_read)
        if rc != 0 or not isinstance(out, (bytes, str)) or len(out) > om_pod_reads.LIMIT:
            return None
        try:
            value = om_pod_reads.loads(out)
        except (ValueError, RecursionError):
            value = None
        return value if isinstance(value, dict) else None


def _small(path) -> str:
    """A small regular file of the owner's, read as data: never through a link, never large."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        import stat
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError('not a regular file')
        return os.read(fd, 4097)[:4096].decode(errors='replace')
    finally:
        os.close(fd)


def complete_local_scope(scope):
    return (isinstance(scope, dict) and isinstance(scope.get('hostIds'), list)
            and isinstance(scope.get('omittedHostIds'), list) and 'local' in scope['hostIds']
            and not scope['omittedHostIds'])


def worktree_identity(worktree):
    """Local identities retained after the native create succeeded, never a title or a path alone."""
    root = pathlib.Path(worktree)
    admin = pathlib.Path(_small(root / '.git').strip().removeprefix('gitdir: '))
    return [[s.st_dev, s.st_ino] for s in (os.lstat(root), os.lstat(root / '.git'), os.lstat(admin))]


class TerminalInventoryUnavailable(ValueError):
    """An incomplete public read, distinct from positive conflicting identities."""


def terminal_rows(result, worktree):
    if not isinstance(result, dict):
        raise TerminalInventoryUnavailable('Orca terminal inventory is incomplete.')
    rows = result.get('terminals')
    scope = result.get('hostScope') or {}
    if (not isinstance(rows, list) or not complete_local_scope(scope) or result.get('truncated') is not False
            or type(result.get('totalCount')) is not int or result['totalCount'] != len(rows)):
        raise TerminalInventoryUnavailable('Orca terminal inventory is incomplete.')
    selected = []
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get('handle'), str) or not row['handle']
                or not isinstance(row.get('incarnationId'), str) or not row['incarnationId']
                or not isinstance(row.get('worktreePath'), str) or not row['worktreePath']):
            raise TerminalInventoryUnavailable('Orca terminal identity/worktree is incomplete.')
        if not _same(row['worktreePath'], worktree):
            raise ValueError('Orca terminal worktree differs from the requested inventory.')
        selected.append({'handle': row['handle'], 'incarnation_id': row['incarnationId'],
                         'connected': row.get('connected') is True,
                         **{name: row[key] for name, key in (('tab', 'tabId'), ('leaf', 'leafId'))
                            if isinstance(row.get(key), str) and row[key]}})
    if len({row['handle'] for row in selected}) != len(selected):
        raise ValueError('Orca lists duplicate terminal handles.')
    return selected


def is_processless_disconnected_terminal(row) -> bool:
    """True for a restored Orca tab with no process (connected=False, ptyId=None, incarnationId=None)."""
    if not isinstance(row, dict):
        return False
    host = row.get('executionHostId')
    return (isinstance(row.get('handle'), str) and bool(row['handle'])
            and row.get('connected') is False
            and row.get('ptyId') is None
            and row.get('incarnationId') is None
            and row.get('writable') in (None, False)
            and row.get('verdict') in (None, 'exited')
            and (host is None or (isinstance(host, str) and bool(host))))


def inventory_handles(result) -> set:
    """Every handle in a complete local terminal inventory, whatever its worktree; ValueError when the inventory
    is incomplete or a row lacks its identity, so absence is read only from all of it."""
    rows = result.get('terminals') if isinstance(result, dict) else None
    if (not isinstance(rows, list) or not complete_local_scope(result.get('hostScope') or {})
            or result.get('truncated') is not False or type(result.get('totalCount')) is not int
            or result['totalCount'] != len(rows)):
        raise ValueError('Orca terminal inventory is incomplete.')
    if any(not isinstance(row, dict) or not isinstance(row.get('handle'), str) or not row['handle']
           or (not is_processless_disconnected_terminal(row)
               and (not isinstance(row.get('incarnationId'), str) or not row['incarnationId']))
           for row in rows):
        raise ValueError('Orca terminal identity is incomplete.')
    return {row['handle'] for row in rows}


def not_ready(wait_reply) -> dict | None:
    """None when the coordinator TUI is idle; a named failure otherwise. A blocked reason is a
    prompt only the owner answers, so nothing is typed into it."""
    if not wait_reply['ok']:
        return failed(wait_reply['code'], wait_reply['message'])
    wait = wait_reply['result'].get('wait') if isinstance(wait_reply['result'].get('wait'), dict) else {}
    if wait.get('blockedReason'):
        return failed('coordinator_blocked', 'the coordinator waits on ' + clean(wait['blockedReason'], 80)
                      + '; only the owner answers that, in Orca')
    if wait.get('satisfied') is not True:
        return failed('coordinator_not_ready', 'the coordinator did not become idle (' + clean(wait.get('status'), 60) + ')')
    return None


def receipt(sent, rid, handle) -> dict:
    """Orca's prompt receipt read as a link. Anything ambiguous stays replayable by the same id."""
    if not sent['ok']:
        return uncertain(sent['code'], sent['message'] or 'no receipt; the same --retry-request replays it')
    send = sent['result'].get('send') if isinstance(sent['result'].get('send'), dict) else {}
    prompt = send.get('prompt') if isinstance(send.get('prompt'), dict) else {}
    if send.get('accepted') is not True:
        return uncertain('prompt_refused', 'Orca did not confirm delivery: '
                         + clean(send.get('refusedReason') or 'no reason given') + '; reconcile the same request')
    if prompt.get('requestId') != rid:
        return uncertain('receipt_mismatch', 'Orca\'s receipt names another request: ' + clean(prompt.get('requestId'), 64))
    if prompt.get('observation') == 'incarnation_replaced':
        return failed('incarnation_replaced', 'the coordinator process was replaced before delivery was observed')
    if prompt.get('observation') == 'permission':
        return uncertain('permission_required', 'the coordinator asks the owner for permission')
    stages = [clean(s, 32) for s in prompt.get('stages') or []][:6]
    return verified(handle=handle, request_id=rid, stages=stages, observation=clean(prompt.get('observation'), 32),
                    turn_started='turn_started' in stages)


def bounded_observations(items, read, *, deadline, parallelism=8):
    """Complete request-local observation cohort; joins cleanup, never returns partial proof."""
    from om_peer import Refusal
    from om_hermes_broker import ReadCleanupUnknown
    if (not isinstance(items, (list, tuple)) or len(items) > 512
            or type(parallelism) is not int or not 1 <= parallelism <= 16
            or type(deadline) not in (int, float) or not math.isfinite(deadline)
            or not 0 < deadline - time.monotonic() <= 30):
        raise Refusal('inventory_read_budget', 'Complete reads need a finite remaining caller budget.')
    def expired():
        return Refusal('inventory_read_deadline', 'Complete observations exceeded the caller budget; coverage is unknown.')
    if not items:
        return []
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=parallelism)
    pending, submitted, results, errors = {}, {}, {}, []
    iterator = iter(enumerate(items))

    def bounded_read(item):
        if time.monotonic() >= deadline:
            raise expired()
        result = read(item)
        if time.monotonic() >= deadline:
            raise expired()
        return result

    def submit():
        entry = next(iterator, None)
        if entry is None:
            return False
        index, item = entry
        future = pool.submit(contextvars.copy_context().run, bounded_read, item)
        submitted[future] = pending[future] = index
        return True

    try:
        for _ in range(min(parallelism, len(items))):
            submit()
        while pending and not errors:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                errors.append(expired())
                break
            done, _ = concurrent.futures.wait(pending, timeout=remaining,
                                              return_when=concurrent.futures.FIRST_COMPLETED)
            if not done:
                errors.append(expired())
                break
            for future in done:
                item = pending.pop(future)
                try:
                    results[item] = future.result()
                except Exception as error:
                    errors.append(error)
            if not errors:
                for _ in done:
                    if not submit():
                        break
    finally:
        for future in pending:
            future.cancel()
        pool.shutdown(wait=True, cancel_futures=True)
    # A read whose cancellation/cleanup is unknown must never be hidden by another
    # read's deadline or parse failure. Do not manufacture a retry-safe outcome.
    for future in submitted:
        if not future.cancelled():
            error = future.exception()
            if error is not None:
                errors.append(error)
    unknown = next((error for error in errors if isinstance(error, ReadCleanupUnknown)), None)
    if unknown is not None:
        raise unknown
    if errors:
        raise errors[0]
    if len(results) != len(items) or time.monotonic() >= deadline:
        raise expired()
    return [results[item] for item in range(len(items))]


def bound_runs(native, handle, *, read=None) -> dict:
    """A bound Run is unique only when the complete bounded inventory was read."""
    runs, cursor, cursors, identities = [], None, set(), set()
    problem = {'ok': False, 'code': 'orca_contract', 'outage': False,
               'message': 'Run inventory is incomplete, malformed or duplicated; OS cannot prove a unique binding'}
    for _ in range(RUN_PAGES):
        listed = (read or native.orca)('orchestration', 'run-list', '--limit', str(RUN_PAGE),
                                       *(['--cursor', cursor] if cursor else []))
        if not listed['ok']:
            return listed
        import om_core
        if om_core.orca_run_page_problem(listed['result'], RUN_PAGE):   # #358: complete rows and cursor only
            return problem
        rows = listed['result']['runs']
        for row in rows:
            if len(row['id']) > 80 or row['id'] in identities:
                return problem
            identities.add(row['id'])
            if row['coordinator_handle'] == handle and not row['legacy']:
                runs.append(row['id'])
        cursor = listed['result']['nextCursor']
        if cursor is None:
            return {'ok': True, 'runs': runs}
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            return problem
        cursors.add(cursor)
    return problem


def confirm_run(native, run_id, handle, *, read=None) -> dict:
    """run-show, so the binding is Orca's answer about this Run, not a row of a list."""
    shown = (read or native.orca)('orchestration', 'run-show', '--id', run_id)
    if not shown['ok']:
        return failed(shown['code'], shown['message'])
    row = shown['result'].get('run')
    if not isinstance(row, dict) or row.get('id') != run_id:
        return failed('orca_contract', 'run-show did not return Run ' + run_id)
    if row.get('coordinator_handle') != handle:
        return failed('run_not_bound', 'Run ' + run_id + ' is bound to ' + clean(row.get('coordinator_handle'), 80)
                      + ', not to ' + handle)
    generation = row.get('consumer_generation')
    return verified(run=run_id, run_objective=clean(row.get('objective'), 200),
                    consumer_generation=generation if type(generation) is int else None)


# ---------- records ----------


def _refuse(code, message, detail=None):
    import om_admin
    refusal = om_admin.Refusal(code, message)
    if detail is not None:
        refusal.detail = detail
    return refusal


@contextlib.contextmanager
def exclusive(admin, op_id):
    """One pass per operation at a time; a concurrent request reads, never acts."""
    import fcntl
    import om_admin_store as st
    if not isinstance(op_id, str) or not st.OP_ID.fullmatch(op_id):
        raise _refuse('op', 'An operation id is op- and 12 hex digits.')
    folder = admin.store.root / 'locks'
    folder.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(folder / ('pod-' + op_id + '.lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


def finish(admin, op_id, final, verdict) -> dict:
    """Settle the operation by allowed transitions only, then let waiting work start."""
    import om_admin_store as st
    if admin.store.read(op_id)['state'] == 'starting' and final not in ('failed', 'unknown'):
        admin.store.update(op_id, lambda o: o.update(state='running'))
    clean_verdict = clean(verdict, 300)
    def settle_pod(o):
        if final == 'unknown' and o['state'] == 'unknown':
            o.update(verdict=clean_verdict)
        else:
            o.update(state=final, verdict=clean_verdict)
        if final in st.REASON_REQUIRED_STATES:
            msg = clean_verdict or ('pod ' + final)
            st.record_failure(o, 'pod_' + final, msg, verdict=clean_verdict or msg)
    record = admin.store.update(op_id, settle_pod)
    if final in st.TERMINAL:
        try:
            admin.start_waiting()
        except Exception:       # a waiting operation's own start failure is its own record's business
            pass
    return record


# ---------- reading native state, and settling from it ----------


#: Starts native readback already settled as started; their history is kept, not re-proved.
STARTED = ('succeeded', 'completed-after-cancel')


# ---------- Pod's readiness contract (Pod 0.13.0 R114), read as data ----------

#: Pod's public readiness contract. Pod 0.12.0 prints none and another contract is not read: every answer built on
#: it then reads unknown, never safe.
READINESS = 'pod-readiness/v1'
READINESS_STATES = ('working', 'waiting', 'finalizing', 'closed', 'closed_external', 'coordinator_lost', 'retired',
                    'continued', 'unavailable')
#: `lead` (Pod 0.21 R145): a lost coordinator's undelivered work is a task for its repository's project lead.
ACTORS = ('coordinator', 'worker', 'owner', 'user', 'provider', 'third_party', 'successor', 'lead', 'none', 'unknown')
#: Pod's finalization records (pod-finalization/v1, R117), in the order a coordinator records them.
FINALIZATION = ('merge_outcome', 'delivery_record', 'validation_readback', 'report_consumption', 'closure')
LIVENESS = ('live', 'lost', 'exited', 'unknown', 'not_read')
#: `evidence_closure` (Pod 0.21 R145): Pod's own closure of delivered work whose coordinator is gone (`pod sweep`).
ROUTES = ('evidence_closure', 'same_run_resume', 'owner_handoff', 'successor_claim')
ROUTE_STATUSES = ('available', 'blocked', 'unverified')
CLAIM_STATUSES = ('claim_available', 'claim_unavailable')
#: How many records, waits, gates and Runs one readiness answer keeps.
READINESS_ROWS = 16


def _optional_text(value, limit) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError('not text')
    return clean(value, limit) or None


def _ready_rows(value) -> list:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError('not a list of records')
    return value


def _ready_finalization(block) -> tuple:
    """(remaining, records, finished, next_action) of Pod's embedded finalization projection (R117)."""
    found = block.get('finalization')
    if found is None:
        return [], [], None, None
    if not isinstance(found, dict) or type(found.get('finished')) is not bool:
        raise ValueError('finalization')
    remaining = found.get('remaining')
    if (not isinstance(remaining, list) or any(name not in FINALIZATION for name in remaining)
            or len(set(remaining)) != len(remaining)):
        raise ValueError('finalization remaining')
    rows = found.get('records') if found.get('records') is not None else {}
    if not isinstance(rows, dict):
        raise ValueError('finalization records')
    records = []
    for name in remaining:
        for entry in _ready_rows(rows.get(name)):
            if not isinstance(entry.get('record'), str) or not entry['record']:
                raise ValueError('finalization record')
            records.append({'name': name, 'record': clean(entry['record'], 80), 'kind': clean(entry.get('kind'), 40),
                            'state': clean(entry.get('state'), 40)})
    return remaining, records[:READINESS_ROWS], found['finished'], _optional_text(found.get('next_action'), 400)


def _ready_coordinator(value) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or value.get('liveness') not in LIVENESS:
        raise ValueError('coordinator')
    runs = value.get('runs') if value.get('runs') is not None else []
    generation = value.get('generation')
    if (not isinstance(runs, list) or any(not isinstance(run, str) or not run for run in runs)
            or (generation is not None and type(generation) is not int)):
        raise ValueError('coordinator')
    return {'handle': _optional_text(value.get('handle'), 80), 'run': _optional_text(value.get('run'), 80),
            'runs': [clean(run, 80) for run in runs[:READINESS_ROWS]], 'generation': generation,
            'runtime': _optional_text(value.get('runtime'), 80), 'liveness': value['liveness']}


def _ready_waits(block) -> list:
    out = []
    for row in _ready_rows(block.get('waiting_on'))[:READINESS_ROWS]:
        if not isinstance(row.get('obligation'), str):
            raise ValueError('waiting_on')
        wait = {'obligation': clean(row['obligation'], 64), 'party': _optional_text(row.get('party'), 32)}
        if row.get('need') is not None:
            wait['need'] = words(row['need'], 160)
        else:
            wait.update({'class': clean(row.get('class'), 40), 'referent': words(row.get('referent'), 160)})
        out.append(wait)
    return out


def _ready_recovery(value) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError('recovery')
    routes = {}
    for row in _ready_rows(value.get('routes')):
        if row.get('route') not in ROUTES or row.get('status') not in ROUTE_STATUSES or row['route'] in routes:
            raise ValueError('recovery route')
        routes[row['route']] = {'status': row['status'], 'condition': _optional_text(row.get('condition'), 64),
                                'message': _optional_text(row.get('message'), 240)}
    route = value.get('route')
    if route is not None and (not isinstance(route, str) or route not in routes
                              or routes[route]['status'] != 'available'):
        raise ValueError('recovery route')
    return {'routes': routes, 'route': route}


def _ready_claim(value) -> dict | None:
    """Pod's read-only successor-claim facts for a reader that is not the recorded coordinator; None when absent or
    malformed (it never stands in for a claim)."""
    if not isinstance(value, dict) or value.get('status') not in CLAIM_STATUSES:
        return None
    return {'status': value['status'], 'condition': clean(value.get('condition'), 64) or None,
            'message': clean(value.get('message'), 240) or None,
            'next_action': clean(value.get('next_action'), 240) or None}


#: Pod's closure by evidence (Pod 0.21 R145): its record schema, its fixed statement and its preserved-result counts.
EVIDENCE_SCHEMA = 'pod-evidence-closure/v1'
EVIDENCE_STATEMENT = 'closed by evidence, coordinator gone'
EVIDENCE_COUNTS = ('reconciled', 'unknown', 'failed', 'unreported')


def evidence_block(block, objective) -> dict:
    """The `evidence_closure` block of one objective's status, checked for the shape Pod writes; anything else raises
    ValueError. Every typed caller that reads a closure by evidence (readiness, cleanup) uses this one check."""
    import datetime
    counts = block.get('counts') if isinstance(block, dict) else None
    at = block.get('at') if isinstance(block, dict) else None
    try:
        stamp = datetime.datetime.fromisoformat(at) if isinstance(at, str) and at else None
    except ValueError:
        stamp = None
    if (not isinstance(block, dict) or block.get('schema') != EVIDENCE_SCHEMA or block.get('basis') != 'evidence'
            or block.get('statement') != EVIDENCE_STATEMENT or not isinstance(objective, str)
            or block.get('objective') != objective or stamp is None or stamp.tzinfo is None
            or not isinstance(counts, dict)
            or any(type(counts.get(key)) is not int or counts[key] < 0 for key in EVIDENCE_COUNTS)):
        raise ValueError('its closure by evidence is malformed')
    return block


def evidence_claimed(report) -> bool:
    """Whether one objective's status claims Pod's closure by evidence anywhere: its block, its readiness basis or its
    closure basis (Pod 0.21 R145). Such a report reads only through evidence_claim, never as an ordinary closure."""
    if not isinstance(report, dict):
        return False
    ready = report.get('readiness') if isinstance(report.get('readiness'), dict) else {}
    reason = ready.get('reason') if isinstance(ready.get('reason'), dict) else {}
    return (report.get('evidence_closure') is not None or reason.get('basis') == 'evidence'
            or report.get('closure_basis') == 'evidence')


def evidence_claim(report) -> str | None:
    """Pod's closure by evidence of one objective, checked once for every typed caller (readiness, the phase, cleanup):
    None when the report claims none; 'chain' for a continued predecessor Pod ended with its successor chain, whose
    completion that chain decides; 'closed' for the objective Pod closed by evidence, its coordinator gone (R145,
    R146). The block must read as Pod writes it, and the readiness beside a closed one must agree with it: closed on
    the evidence basis at the block's time, finished with nothing left to record, nobody acting next, the coordinator
    neither needed nor live, and no closure record, retirement or successor beside it. Anything else raises
    ValueError, so every caller reads the objective as unavailable. Cleanup adds its own assignment and Run checks."""
    if not evidence_claimed(report):
        return None
    ready = report.get('readiness') if isinstance(report.get('readiness'), dict) else {}
    reason = ready.get('reason') if isinstance(ready.get('reason'), dict) else {}
    block = evidence_block(report.get('evidence_closure'), report.get('objective'))
    if ready.get('state') == 'continued' and reason.get('basis') != 'evidence':
        # A predecessor's own entry, beside its frozen record.
        return 'chain'
    blocker = report.get('blocker')
    blocker = blocker.get('code') if isinstance(blocker, dict) else blocker
    obligations = report.get('obligations') if isinstance(report.get('obligations'), dict) else {}
    succession_block = report.get('succession') if isinstance(report.get('succession'), dict) else {}
    coordinator = ready.get('coordinator') if isinstance(ready.get('coordinator'), dict) else {}
    remaining, _records, finished, _next = _ready_finalization(ready)
    closed_at = reason.get('closed_at')
    if (ready.get('contract') != READINESS or ready.get('state') != 'closed' or reason.get('basis') != 'evidence'
            or not isinstance(ready.get('summary'), str) or ready.get('coordinator_needed') is not False or ready.get('acts_next') != 'none'
            or finished is not True or remaining or blocker != 'objective_closed'
            or (closed_at is not None and closed_at != block['at'])
            or report.get('phase', 'closed') != 'closed' or report.get('closure_basis', 'evidence') != 'evidence'
            or report.get('retirement') is not None or obligations.get('closure') is not None
            or 'continued_by' in succession_block or coordinator.get('liveness') == 'live'):
        # Pod closes by evidence only once it proved the coordinator gone and nothing left; anything else contradicts it.
        raise ValueError('its closure by evidence contradicts its readiness, closure, retirement or succession')
    return 'closed'


def readiness(report) -> dict | None:
    """Pod's readiness answer for one observed objective (Pod 0.13.0 R114, `pod-readiness/v1`), bounded and cleaned:
    {state, summary, coordinator_needed, acts_next, remaining, finished, next_action, records, coordinator,
    waiting_on, external, recovery, reason, successor_claim, digest}. None when Pod gave none (0.12.0), names another
    contract, or gave a malformed one; fields CE does not know are ignored. Its `digest` covers the stable facts only
    (the state, who acts next, whether Pod needs the coordinator, what remains to record, the recorded coordinator
    and the waits), never Pod's wording or the coordinator's liveness, so one unchanged objective keeps one digest."""
    block = report.get('readiness') if isinstance(report, dict) and report.get('status') == 'observed' else None
    if not isinstance(block, dict) or block.get('contract') != READINESS:
        return None
    try:
        state, needed, acts = block.get('state'), block.get('coordinator_needed'), block.get('acts_next')
        if (state not in READINESS_STATES or acts not in ACTORS or (needed is not None and type(needed) is not bool)
                or not isinstance(block.get('summary'), str)):
            raise ValueError('readiness')
        remaining, records, finished, next_action = _ready_finalization(block)
        coordinator = _ready_coordinator(block.get('coordinator'))
        waits = _ready_waits(block)
        external = [{'gate': words(row.get('gate').get('kind') if isinstance(row.get('gate'), dict) else row.get('gate'),
                                   120) or 'a gate', 'party': _optional_text(row.get('party'), 32)}
                    for row in _ready_rows(block.get('external'))[:READINESS_ROWS]]
        recovery = _ready_recovery(block.get('recovery'))
        reason = block.get('reason')
        if reason is not None and not isinstance(reason, dict):
            raise ValueError('reason')
        reason = {key: _optional_text(reason.get(key), 240) for key in ('retired_at', 'reason', 'successor',
                                                                         'succession_state', 'code', 'message',
                                                                         'basis', 'closed_at')
                  if isinstance(reason.get(key), str)} if reason is not None else None
        # Pod 0.21 (R145): a closure by evidence is only as good as its block and the readiness Pod wrote beside it;
        # a claim CE cannot read, or one that contradicts itself, is no readiness.
        evidence_claim(report)
    except ValueError:
        return None
    stable = {'state': state, 'acts_next': acts, 'coordinator_needed': needed, 'remaining': remaining,
              'records': [[row['record'], row['kind'], row['state']] for row in records],
              'coordinator': ([coordinator['handle'], coordinator['run'], coordinator['generation']]
                              if coordinator else None), 'waiting_on': waits}
    return {'state': state, 'summary': clean(block['summary'], 400), 'coordinator_needed': needed, 'acts_next': acts,
            'remaining': remaining, 'finished': finished, 'next_action': next_action, 'records': records,
            'coordinator': coordinator, 'waiting_on': waits, 'external': external, 'recovery': recovery,
            'reason': reason, 'successor_claim': _ready_claim(report.get('successor_claim')),
            'digest': hashlib.sha256(json.dumps(stable, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}


# ---------- terminals and the current coordinator ----------


def terminal_inventory(native) -> tuple:
    """Orca's whole local terminal list, fresh: ([{handle, incarnation_id, connected, worktree, tab, leaf, agent}],
    None), or (None, why) when it is not complete (unanswered, truncated, another host omitted, a count that
    disagrees, a row without its identity), so nothing is ever read from part of it. Orca's list leaves out a
    terminal that exited."""
    rows, _, problem = terminal_topology(native, layouts=False)
    return rows, problem


def _reply_runtime(reply: dict) -> str | None:
    from om_core import ORCA_RUNTIME_ID
    meta = reply.get('_meta') if isinstance(reply, dict) else None
    runtime = meta.get('runtimeId') if isinstance(meta, dict) else None
    return runtime if isinstance(runtime, str) and ORCA_RUNTIME_ID.fullmatch(runtime) else None


def terminal_inventory_snapshot(native) -> tuple:
    """Complete local terminal list with its checked runtimeId: (rows, runtime_id, problem)."""
    listed = native.orca('terminal', 'list', '--environment', 'local', '--limit', '1000')
    if not isinstance(listed, dict) or not listed.get('ok'):
        return None, None, str((listed or {}).get('code') or 'orca_unavailable')
    runtime = _reply_runtime(listed)
    if not runtime:
        return None, None, 'terminal_runtime_missing'
    try:
        handles = inventory_handles(listed['result'])
    except ValueError as error:
        return None, runtime, clean(str(error), 120).rstrip('.')
    terminals = listed['result']['terminals']
    if len(handles) != len(terminals):
        return None, runtime, 'Orca lists duplicate terminal handles'

    def text(value):
        return value if isinstance(value, str) and value else None

    rows = []
    for row in terminals:
        if is_processless_disconnected_terminal(row):
            continue
        host = row.get('executionHostId')
        if host is not None and host != 'local':
            continue
        inst_tokens = tuple(
            row[k] for k in ('worktreeInstanceId', 'instanceId', 'lineageWorktreeInstanceId')
            if row.get(k) is not None
        )
        rows.append({
            'handle': row['handle'],
            'incarnation_id': row['incarnationId'],
            'pty_id': text(row.get('ptyId')),
            'connected': row.get('connected') is True,
            'orphaned': row.get('orphaned') is True,
            'worktree': text(row.get('worktreePath')),
            'worktree_id': text(row.get('worktreeId')),
            'instance_tokens': inst_tokens,
            'tab': text(row.get('tabId')),
            'leaf': text(row.get('leafId')),
            'pane_key': row.get('paneKey'),
            'agent': clean(row.get('agentIdentity'), 40) or None,
            'repo_id': text(row.get('repoId')),
            'is_main': row.get('isMainWorktree'),
            'branch': row.get('branch'),
            'head': row.get('head'),
        })
    return rows, runtime, None


def worktree_inventory_snapshot(native) -> tuple:
    """Complete local worktree/workspace list with its checked runtimeId: (rows, runtime_id, problem)."""
    listed = native.orca('worktree', 'list', '--environment', 'local', '--limit', '1000')
    if not isinstance(listed, dict) or not listed.get('ok'):
        return None, None, str((listed or {}).get('code') or 'orca_unavailable')
    runtime = _reply_runtime(listed)
    if not runtime:
        return None, None, 'worktree_runtime_missing'
    result = listed.get('result')
    raw = result.get('worktrees') if isinstance(result, dict) else None
    if (not isinstance(raw, list) or not complete_local_scope(result.get('hostScope') or {})
            or result.get('truncated') is not False or type(result.get('totalCount')) is not int
            or result['totalCount'] != len(raw)):
        return None, runtime, 'Orca worktree inventory is incomplete'
    rows = []
    for row in raw:
        if (not isinstance(row, dict)
                or not isinstance(row.get('id'), str) or not row['id']
                or not isinstance(row.get('instanceId'), str) or not row['instanceId']):
            return None, runtime, 'Orca worktree identity is incomplete'
        if row.get('worktreeInstanceId') is not None and row['worktreeInstanceId'] != row['instanceId']:
            return None, runtime, 'Orca worktree identity is contradictory'
        rows.append({
            'id': row['id'],
            'instance_id': row['instanceId'],
            'host_id': row.get('hostId'),
            'repo_id': row.get('repoId'),
            'path': row.get('path'),
            'is_main': row.get('isMainWorktree'),
            'is_archived': row.get('isArchived') is True,
            'branch': row.get('branch'),
            'head': row.get('head'),
            'parent_worktree_id': row.get('parentWorktreeId'),
            'raw': row,
        })
    return rows, runtime, None


def terminal_topology(native, *, layouts=True, by_worktree=None, runtime=None) -> tuple:
    """(rows, tabs, problem) from one complete inventory. Tabs is None when topology cannot prove absence; a fresh
    complete pane list still proves an empty tab safe, but only a complete topology proves it gone."""
    scope = ('--environment', 'local') if runtime is not None else ()
    listed = native.orca('terminal', 'list', '--limit', '1000', *(['--include-visual-layouts'] if layouts else []),
                         *scope, **({'timeout': 5} if scope else {}))
    if not listed['ok']:
        return None, None, str(listed.get('code'))
    if runtime is not None and _reply_runtime(listed) != runtime:
        return None, None, 'terminal_runtime_changed'
    try:
        handles = inventory_handles(listed['result'])
    except ValueError as error:
        return None, None, clean(str(error), 120).rstrip('.')
    if len(handles) != len(listed['result']['terminals']):
        return None, None, 'Orca lists duplicate terminal handles'

    def text(value):
        return value if isinstance(value, str) and value else None
    rows = [{'handle': row['handle'], 'incarnation_id': row['incarnationId'], 'connected': row.get('connected') is True,
             'worktree': text(row.get('worktreePath')), 'tab': text(row.get('tabId')), 'leaf': text(row.get('leafId')),
             'agent': clean(row.get('agentIdentity'), 40) or None}
            for row in listed['result']['terminals']
            if not is_processless_disconnected_terminal(row)]
    active_tabs = {row['tab'] for row in rows if row['tab']}
    processless_tabs: dict[str, set[str]] = {}
    for raw_row in listed['result']['terminals']:
        if is_processless_disconnected_terminal(raw_row):
            wt = text(raw_row.get('worktreePath'))
            tid = text(raw_row.get('tabId'))
            if wt and tid and tid not in active_tabs:
                processless_tabs.setdefault(wt, set()).add(tid)
    tabs, grouped = set(), {}

    def group(root):
        if not isinstance(root, dict):
            raise ValueError('no layout root')
        if root.get('type') == 'group':
            if not isinstance(root.get('tabs'), list):
                raise ValueError('no tabs')
            for tab in root['tabs']:
                if not isinstance(tab, dict) or not text(tab.get('tabId')) or tab['tabId'] in tabs:
                    raise ValueError('tab identity')
                tabs.add(tab['tabId'])
        elif root.get('type') == 'split':
            group(root.get('first'))
            group(root.get('second'))
        else:
            raise ValueError('unknown layout')
    try:
        topology = listed['result'].get('visualLayouts')
        if not isinstance(topology, list):
            raise ValueError('no topology')
        for layout in topology:
            if not isinstance(layout, dict) or not text(layout.get('worktreePath')):
                raise ValueError('worktree identity')
            before = set(tabs)
            group(layout.get('root'))
            grouped.setdefault(layout['worktreePath'], set()).update(tabs - before)
        if any(row['tab'] not in tabs for row in rows):
            raise ValueError('topology omits a pane')
        if runtime is not None and any(row['tab'] not in grouped.get(row['worktree'], ()) for row in rows):
            raise ValueError('topology disagrees with pane workspace')
        for wt, dead_tids in processless_tabs.items():
            wt_tabs = grouped.get(wt)
            if wt_tabs:
                removable = wt_tabs & dead_tids
                wt_tabs.difference_update(removable)
                tabs.difference_update(removable)
    except (ValueError, RecursionError):
        tabs = None
    if by_worktree is not None:
        by_worktree.clear()
        if tabs is not None:
            by_worktree.update(grouped)
    return rows, tabs, None


def owner_source(record) -> str | None:
    """The verified owner source kind a request acts under (OWNER_SOURCES), or None: the monitor, an investigation,
    another peer and a bare read never count. Read from the operation's own record, never from a caller."""
    kind = (record.get('source') or {}).get('kind')
    initiator = (record.get('initiator') or {}).get('kind')
    return kind if kind in OWNER_SOURCES and initiator not in ('monitor', 'hermes-investigation') else None


# ---------- thin direct root -> Run sender (replaces Path B PTY relay in R3) ----------


def boottime() -> float:
    """Seconds since this boot on CLOCK_BOOTTIME."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def run_coordinator(native, run_id, *, shown=None) -> tuple:
    """(handle, None) for the coordinator Orca's run-show names for this Run and shows connected now, or (None, why)."""
    shown = shown if shown is not None else native.orca('orchestration', 'run-show', '--id', run_id)
    if not shown['ok']:
        return None, 'Run ' + run_id + ' could not be read (' + str(shown.get('code')) + ')'
    row = shown['result'].get('run')
    if not isinstance(row, dict) or row.get('id') != run_id:
        return None, 'run-show did not answer with Run ' + run_id
    handle = row.get('coordinator_handle')
    if not isinstance(handle, str) or not handle:
        return None, 'Run ' + run_id + ' has no coordinator now'
    listed = native.orca('terminal', 'show', '--terminal', handle)
    terminal = (listed.get('result') or {}).get('terminal') if listed['ok'] else None
    if not isinstance(terminal, dict) or terminal.get('handle') != handle or terminal.get('connected') is not True:
        return None, 'the Run\'s coordinator ' + clean(handle, 80) + ' is not connected'
    return handle, None


#: Fixed OS service attribution label for terminal-less root -> Run sends (#590).
SERVICE_SENDER = 'service:om'
LEGACY_SERVICE_SENDER = 'service:ce-dev'
SERVICE_SENDERS = (SERVICE_SENDER, LEGACY_SERVICE_SENDER)
#: Fixed UUID5 seed for deterministic retry_request IDs across the service:ce-dev -> service:om rename.
#: Never displayed or sent as --from; kept constant so pre-update and post-update replays derive the same ID.
REQUEST_ID_SCOPE_SENDER = LEGACY_SERVICE_SENDER


def send_to_run(native, to_run: str, subject: str, body: str, *, retry_request: str | None = None,
                sender_handle: str | None = SERVICE_SENDER, require_message_receipt: bool = False,
                wake: bool = False, timeout: int | float | None = None,
                task_deadline_ns: int | None = None) -> dict:
    """Thin direct root -> Run sender (R3): sends one orchestration message directly without a PTY courier."""
    # Preserve explicit non-run: prefixes (term_..., dispatch:...) and forward task_deadline_ns to train's broker (#1182, #1225).
    raw_target = str(to_run)
    target = raw_target if (':' in raw_target or raw_target.startswith('term_')) else 'run:' + raw_target
    sender = SERVICE_SENDER if sender_handle is None else sender_handle
    args = ['orchestration', 'send', '--to', target, '--subject', subject, '--body', body]
    if wake:
        args += ['--type', 'handoff']
    if sender:
        args += ['--from', sender]
    if retry_request:
        args += ['--retry-request', retry_request]
    extra = {}
    if timeout is not None:
        extra['timeout'] = timeout
    if task_deadline_ns is not None:
        extra['task_deadline_ns'] = task_deadline_ns
    reply = native.orca(*args, write=True, **extra)
    if reply.get('ok'):
        result = reply.get('result') if isinstance(reply.get('result'), dict) else {}
        msg = result.get('message') if isinstance(result.get('message'), dict) else {}
        if require_message_receipt:
            raw_id = msg.get('id')
            msg_id = (clean(raw_id, 64) or None) if isinstance(raw_id, str) and raw_id.strip() else None
        else:
            msg_id = clean(msg.get('id') or result.get('id') or '', 64) or None
        return verified(to=target, message=msg_id, read=False)
    code = reply.get('code') or 'send_failed'
    detail = reply.get('message') or 'Orca refused direct Run message send.'
    outage = {'outage': True} if reply.get('outage') is True else {}
    return failed(str(code), clean(str(detail), 300), **outage)


# ---------- provider processes (PES #216) ----------

#: An empty composer row (Claude Code 2.1: a bare prompt; Codex 0.163: its fixed placeholder); other text holds.
EMPTY_COMPOSER = {'claude': ('\u276f',), 'codex': ('\u203a', '\u203a Ask Codex to do anything')}


def _hold(code, message, outcome='held'):
    import om_roles_thin as om_roles
    return om_roles.RoleProblem(outcome, code, message)


def _owner_processes(proc=pathlib.Path('/proc')):
    """Live owner processes; vanished, foreign or dead ones are skipped, any other unreadable one raises."""
    import om_roles_thin as om_roles
    for pid in (int(entry.name) for entry in proc.iterdir() if entry.name.isdecimal() and int(entry.name) > 1):
        with contextlib.suppress(FileNotFoundError, om_roles.RecordError):
            yield om_roles.process_stat(pid, proc=proc)


def process_live(identity, proc=pathlib.Path('/proc')):
    """True while this exact process runs; False once it positively ended (gone, dead, pid reused); None unread."""
    import om_roles_thin as om_roles
    try:
        return om_roles.process_stat(identity['pid'], proc=proc)['start_ticks'] == identity['start_ticks']
    except (FileNotFoundError, om_roles.RecordError):
        return False
    except OSError:
        return None


def shell_idle(shell, proc=pathlib.Path('/proc')) -> bool:
    """The recorded shell runs with no child left: its provider ended and it waits at its own prompt."""
    return process_live(shell, proc) is True and all(row['parent'] != shell['pid'] for row in _owner_processes(proc))


_CODEX_NODE = pathlib.Path('/usr/bin/node')


def _proc_text(path, maximum=4096):
    with path.open() as source:
        value = source.read(maximum + 1)
    if len(value) > maximum:
        raise ValueError('oversized process field')
    return value


def _file_pin(path):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('unrecognized executable')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_uid


def _cmdline_prefix(proc, number):
    # Read only argv[0:2] unbuffered, never buffering the provider arguments or their possible private prompt tail.
    value, separators = bytearray(), 0
    with (proc / str(number) / 'cmdline').open('rb', buffering=0) as source:
        for _ in range(4096):
            byte = source.read(1)
            if not byte:
                break
            value.extend(byte)
            separators += byte == b'\0'
            if separators == 2:
                return tuple(bytes(value).split(b'\0')[:2])
    raise ValueError('unrecognized launcher prefix')


def _proc_snapshot(number, *, proc=pathlib.Path('/proc'), read=None, include_pty_inode=False, input_only=False):
    """One owner process on its controlling terminal. `input_only` leaves its output out: Antigravity logs to a file."""
    import om_roles_thin as om_roles
    call = read or (lambda fn, *args, **kwargs: fn(*args, **kwargs))
    row = call(om_roles.process_stat, number, proc=proc)       # Owner UID, live PID and start ticks.
    path = proc / str(number)
    fields = call(_proc_text, path / 'stat').rpartition(')')[2].split()
    if len(fields) < 20 or fields[19] != row['start_ticks'] or int(fields[1]) != row['parent']:
        raise ValueError('process changed')
    descriptors = [call((path / 'fd' / str(fd)).stat) for fd in ((0,) if input_only else (0, 1, 2))]
    tty = descriptors[0].st_rdev
    if (not tty or int(fields[4]) & 0xffffffff != tty or not all(
            stat.S_ISCHR(info.st_mode) and info.st_rdev == tty for info in descriptors)):
        raise ValueError('controlling terminal changed')
    if include_pty_inode and (len({(info.st_dev, info.st_ino) for info in descriptors}) != 1
                              or descriptors[0].st_ino <= 0):
        raise ValueError('controlling terminal changed')
    cwd = call(os.readlink, path / 'cwd')
    if not pathlib.Path(cwd).is_absolute():
        raise ValueError('unrecognized worktree')
    snap = dict(process=row, group=int(fields[2]), session=int(fields[3]), foreground=int(fields[5]),
                tty=tty, cwd=cwd, exe=call(_file_pin, path / 'exe'))
    if include_pty_inode:
        snap.update(tty_dev=descriptors[0].st_dev, tty_ino=descriptors[0].st_ino)
    return snap


def provider_shell(pid, *, proc=pathlib.Path('/proc')) -> dict | None:
    """Prove the controlling shell, through at most the pinned Codex npm Node launcher (63E5).

    This selects no arbitrary ancestor: only a direct controlling parent or the exact vendor -> Node -> shell
    chain, verified in orca-serve.service's exact ControlGroup so surviving agents still verify after an update.
    """
    import om_orca_proc
    import om_roles_thin as om_roles
    budget = LauncherScan()             # The existing five-second deadline; no process inventory scan.
    read = budget.call
    text, pin = _proc_text, _file_pin
    snapshot = lambda number: _proc_snapshot(number, proc=proc, read=read)
    prefix = lambda number: _cmdline_prefix(proc, number)

    try:
        service = read(om_orca_proc.orca_service_group, budget.deadline)
        if not service:
            return None
        main, control_group = service
        provider = snapshot(pid)
        parent = snapshot(provider['process']['parent'])
        shell, pins, launcher_prefix, children = parent, [], None, None
        if parent['session'] != parent['process']['pid'] or parent['group'] != parent['process']['pid']:
            launcher = read(om_roles.agent_executable, 'codex')
            script = pathlib.Path(read(os.path.realpath, launcher))
            if (script.name != 'codex.js' or script.parent.name != 'bin' or script.parents[1].name != 'codex'
                    or script.parents[2].name != '@openai'):
                return None
            vendors = read(om_agents.codex_vendor_binaries, script)
            if len(vendors) != 1:
                return None
            vendor = vendors[0]
            pins = [(path, read(pin, path)) for path in (_CODEX_NODE, script, vendor)]
            if parent['exe'] != pins[0][1] or provider['exe'] != pins[2][1]:
                return None
            # Only the configured alias may stand for the pinned script, with the same file identity.
            alias = pathlib.Path(launcher)
            pins.append((alias, read(pin, alias)))
            if pins[-1][1] != pins[1][1]:
                return None
            launcher_prefix = read(prefix, parent['process']['pid'])
            if not launcher_prefix[0] or launcher_prefix[1] not in (os.fsencode(script), os.fsencode(launcher)):
                return None
            children = proc / str(parent['process']['pid']) / 'task' / str(parent['process']['pid']) / 'children'
            if read(text, children).split() != [str(pid)] or provider['group'] != parent['group']:
                return None
            shell = snapshot(parent['process']['parent'])
        number = shell['process']['pid']
        joined = [provider, shell] if shell is parent else [provider, parent, shell]
        if (number in (pid, main) or shell['group'] != number or shell['session'] != number
                or any(row['session'] != number or row['tty'] != shell['tty'] or row['cwd'] != shell['cwd']
                       for row in joined)):
            return None
        if any(not read(om_orca_proc.in_orca_service_group, row['process']['pid'], control_group, proc=proc)
               for row in joined):
            return None
        # Bracket the service read, exact cgroup membership, process relationships, pins, cwd/TTY and Node prefix/children.
        if read(om_orca_proc.orca_service_group, budget.deadline) != service:
            return None
        if any(snapshot(row['process']['pid']) != row for row in joined):
            return None
        if any(not read(om_orca_proc.in_orca_service_group, row['process']['pid'], control_group, proc=proc)
               for row in joined):
            return None
        if pins and read(os.path.realpath, launcher) != str(script):
            return None
        if any(read(pin, path) != identity for path, identity in pins):
            return None
        if children is not None and (read(prefix, parent['process']['pid']) != launcher_prefix
                or read(text, children).split() != [str(pid)]):
            return None
        if any(read(om_roles.process_stat, row['pid'], proc=proc) != row
               for row in (item['process'] for item in joined)):
            return None
        return {'pid': number, 'start_ticks': shell['process']['start_ticks']}
    except (OSError, ValueError, KeyError, TypeError, IndexError, om_roles.RoleProblem):
        return None


def _start_objective(start):
    recorded = (((start.get('pod') or {}).get('links') or {}).get('pod') or {}).get('pod')
    return recorded.get('objective') if isinstance(recorded, dict) else None


LAUNCHER_SCAN_PROCESSES, LAUNCHER_SCAN_S = 8192, 5.0


class LauncherScan:
    """One direct-discovery pass's process count and absolute monotonic deadline, shared by every call."""

    def __init__(self, *, maximum=LAUNCHER_SCAN_PROCESSES, seconds=LAUNCHER_SCAN_S, clock=None):
        self.clock, self.maximum, self.count = clock or time.monotonic, maximum, 0
        self.deadline = self.clock() + seconds
        self.main = None

    @staticmethod
    def gives_up(message):
        import om_core as c
        c.note_unanswered('process scan')
        return _hold('launcher_inventory_unknown', message)

    def remaining(self):
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            raise self.gives_up('Direct launcher discovery exceeded its shared read budget.')
        return remaining

    def call(self, function, *args, **kwargs):
        self.remaining()
        try:
            return function(*args, **kwargs)
        finally:
            self.remaining()       # failed/late reads consume the same budget as successful ones

    def entry(self):
        self.remaining()
        self.count += 1
        if self.count > self.maximum:
            raise self.gives_up('Direct launcher discovery exceeded its shared process bound.')

    def native(self, adapter):
        budget = self
        class Reads:
            def __getattr__(self, name):
                if name not in ('orca', 'pod_status', 'pod_objective'):
                    raise ValueError('Not a direct-discovery read.')
                def read(*args, **kwargs):
                    if kwargs.get('write'):
                        raise ValueError('Direct discovery is read only.')
                    kwargs.update(timeout=min(kwargs.get('timeout', 120), budget.remaining()), bounded_read=True)
                    return budget.call(getattr(adapter, name), *args, **kwargs)
                return read
        return Reads()


def launcher_bracket(launcher, process=None, *, idle=False, proc=pathlib.Path('/proc')):
    """Fast kernel-only effect fence: exact provider lineage, launcher and its immediate parent's identity.

    Native terminal/Pod reads precede this bracket. Linux's children projection is used only for the final
    child-free proof, after the subreaper launcher has adopted the entire preceding provider lineage.
    """
    import om_roles_thin as om_roles
    try:
        parent = om_roles.process_stat(launcher['pid'], proc=proc)
        if {k: parent[k] for k in ('pid', 'start_ticks')} != launcher:
            return None
        rows = [parent, om_roles.process_stat(parent['parent'], proc=proc)]
        if idle:
            with (proc / str(launcher['pid']) / 'task' / str(launcher['pid']) / 'children').open('rb') as source:
                children = source.read(4097)
            if children.strip():
                return None
        if process is not None:
            child = om_roles.process_stat(process['pid'], proc=proc)
            if {k: child[k] for k in ('pid', 'start_ticks')} != process:
                return None
            for _ in range(64):
                if child['pid'] == launcher['pid']:
                    break
                rows.append(child)
                child = om_roles.process_stat(child['parent'], proc=proc)
            if child != parent or len(rows) == 2:
                return None
        # Catch replacement/reparenting during the bracket itself, including PID reuse of the parent.
        return rows if all(om_roles.process_stat(row['pid'], proc=proc) == row for row in rows) else None
    except (OSError, ValueError, KeyError, TypeError, om_roles.RecordError):
        return None
