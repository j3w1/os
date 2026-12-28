"""Show unread lead questions in Claude without taking delivery from Orca."""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import math
import os
import pathlib
import re
import stat
import subprocess
import sys
import time

import om_admin_store as store
import om_core as core
import om_lead_asks as asks
import om_roles_thin as roles
from om_shared_fmt import display_tz

PROJECT = 'os'
EVENTS = ('PostToolBatch', 'UserPromptSubmit', 'SessionStart', 'Stop')
HOOK = 'exec /usr/bin/python3 -I /usr/local/lib/om/bin/om-lead-mail-hook'
WAKE = re.compile(
    r'You have (1 orchestration message|(?:[2-9]|[1-9][0-9]+) orchestration messages)\. '
    r'Run `(?:orca|orca-ide) orchestration check(?: --run (run_[A-Za-z0-9-]+))? '
    r'--terminal (term_[A-Za-z0-9-]+)`\.'
)
ISSUE = re.compile(r'(?<!\w)#([1-9][0-9]*)\b')
MAX_BATCH = 50
ORCA_PEEK_LIMIT = 100
OVERFLOW_HISTORY_LIMIT = 1000
MAX_EVENT = 8 * 1024 * 1024
LOG_INTERVAL = 3600
LOG_MAX_BYTES = 256 * 1024
TELEMETRY_WINDOW = 3600
TELEMETRY_RETAIN = 7200
TELEMETRY_MAX_BYTES = 128 * 1024
MAX_TELEMETRY_EVENTS = 2000
RATIO_MIN_BATCHES = 4
RATIO_THRESHOLD = 0.5
CHINA = display_tz()


def hook_settings():
    # PostToolBatch is available on the pinned Claude Code and runs once per tool round.
    return {
        event: [{**({'matcher': 'compact|resume'} if event == 'SessionStart' else {}),
                 'hooks': [{'type': 'command', 'command': HOOK, 'timeout': 8}]}]
        for event in EVENTS
    }


def launch_has_hooks(argv):
    from om_orca_restart import claude_inline_settings, claude_launch_options

    options = claude_launch_options(argv)
    settings = claude_inline_settings(options) if options is not None else None
    hooks = settings.get('hooks') if settings else None
    return isinstance(hooks, dict) and all(hooks.get(event) == spec for event, spec in hook_settings().items())


def role_binding_reason(records):
    """Project the current protected lead record and return (binding, reason) without scanning provider processes."""
    inventory = records.inspect_rows()
    if inventory['ok'] is not True:
        return None, 'no_inventory'
    rows = inventory['rows']
    leads = [row for row in rows if (row['role'], row['project']) == ('lead', PROJECT)]
    if len(leads) != 1:
        return None, f'lead_rows={len(leads)}'
    lead = leads[0]
    if lead.get('state') != 'running':
        return None, 'not_running'
    if not roles.settled_standing_role(lead):
        return None, 'not_settled'
    if lead.get('exit_proof'):
        return None, 'exit_proof'
    if (lead.get('effective_route') or {}).get('agent') != 'claude':
        return None, 'route_not_claude'
    if lead.get('boot_id') != store.boot_id():
        return None, 'boot_mismatch'
    identity = ('run', 'terminal', 'provider_session')
    if any(other is not lead and any(lead.get(key) and lead[key] == other.get(key) for key in identity)
           for other in rows if other.get('state') in ('running', 'starting', 'unknown')):
        return None, 'identity_shared'
    binding = {key: lead.get(key) for key in (*identity, 'pane_key', 'provider_process', 'orca_runtime',
                                             'run_generation', 'worktree')}
    binding['lead_mail_hook_missing'] = lead.get('lead_mail_hook_missing') == store.digest(roles.runtime_binding(lead))
    director = next((row for row in rows if row['role'] == 'director' and row['state'] == 'running'
                     and roles.settled_standing_role(row) and row.get('run')), None)
    if director:
        binding.update(director_run=director['run'], director_terminal=director['terminal'])
    return binding, None


def role_binding(records):
    """Project the current protected lead record without scanning provider processes."""
    binding, _ = role_binding_reason(records)
    return binding


def _binding(*, stop=False, with_reason=False):
    from om_owner_requests import SOCKET
    from om_telegram_relay import exchange

    try:
        reply = exchange(SOCKET, {'v': 1, 'op': 'roles.status', 'view': 'mail-stop' if stop else 'mail-peek',
                                  'role': 'lead', 'project': PROJECT}, timeout=1)
        if reply.get('ok') is True:
            binding = reply.get('binding')
            reason = None if binding else (reply.get('reason') or 'binding_unavailable')
        else:
            binding, reason = None, 'binding_unavailable'
    except (OSError, ValueError):
        binding, reason = None, 'socket_error'
    return (binding, reason) if with_reason else binding


def _orca(*words):
    cli = core.HOME / '.local/bin/orca-ide'
    result = subprocess.run([cli, 'orchestration', *words, '--environment', 'local', '--full', '--json'],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=2, check=True)
    reply = json.loads(result.stdout)
    if reply.get('ok') is not True:
        raise ValueError('Orca did not verify the read.')
    return reply['_meta']['runtimeId'], reply['result']


def _native_binding_reason(binding):
    terminal, run = binding['terminal'], binding['run']
    runtime, result = _orca('run-current', '--from', terminal)
    current = result.get('run')
    generation = binding['run_generation']
    if runtime != binding['orca_runtime']:
        return 'runtime_mismatch'
    if type(generation) is not int:
        return 'generation_invalid'
    bound = roles._role_run_binding(current, run)
    if bound is None:
        return 'native_run_mismatch'
    if bound[0] != terminal:
        return 'native_terminal_mismatch'
    if bound[1] != generation:
        return 'run_generation_mismatch'
    if current.get('coordinator_pane_key') not in (None, binding['pane_key']):
        return 'native_pane_mismatch'
    return None


def _native_binding(binding):
    return _native_binding_reason(binding) is None


def _unread_count(rows, binding):
    if len(rows) < ORCA_PEEK_LIMIT:
        return len(rows), True
    # Orca caps the Run peek at 100. A bounded history read can count the rest
    # when it reaches the oldest row from the peek. Both calls leave mail unread.
    mailbox = 'run:' + binding['run']
    try:
        runtime, history = _orca('inbox', '--terminal', mailbox, '--limit', str(OVERFLOW_HISTORY_LIMIT))
        unread = {row['id'] for row in history['messages'] if row.get('run_id') == binding['run']
                  and row.get('to_handle') == mailbox and row.get('delivery_contract') == 'current_delivery'
                  and row.get('read') in (False, 0)}
        if runtime == binding['orca_runtime'] and {row['id'] for row in rows} <= unread:
            return len(unread), True
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        pass
    return len(rows), False


def _message_context(rows, seen, now, count, exact, projected=None):
    lines = []
    shown = set()
    for row in rows[:MAX_BATCH]:  # Orca supplies its unread rows in FIFO order.
        ident = row['id']
        if (projected is None and row.get('type') != 'question'
                or projected is not None and ident not in projected):
            continue
        if ident in seen or ident in shown:
            continue
        if projected is not None and projected[ident]['state'] == 'answered':
            lines.append(f"- {ident} · {projected[ident]['state']}")
            shown.add(ident)
            continue
        subject, body = row.get('subject') or '', row.get('body') or ''
        issue = ISSUE.search(subject) or ISSUE.search(body)
        created = dt.datetime.fromisoformat(row['created_at'])
        age = max(0, int((now - created).total_seconds() // 60))
        lines.append(f"- {ident} · {row['from_handle']} · {'#' + issue[1] if issue else 'issue unlisted'} · {age}m ago"
                     f"\n  {subject}\n  {body}")
        shown.add(ident)
    rest = count - MAX_BATCH
    if rest > 0:
        label = str(rest) if exact else f'At least {rest}'
        lines.append(f'{label} more unread Orca messages are available through the ordinary check.')
    return lines, shown


def _read_state(directory, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, 'r') as state:
            return json.load(state)
    except FileNotFoundError:
        return {}


def shown_at(run):
    try:
        directory = roles.status_directory(core.HOME / '.cache/om/lead-mail' / run)
        try:
            return _read_state(directory, 'asks.json').get('shown', {})
        finally:
            os.close(directory)
    except (OSError, ValueError, store.StoreError):
        return {}


def _append_hook_log(directory, folder, line):
    raw = (line + '\n').encode('utf-8')
    fd = os.open('hook.log', os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC,
                 0o600, dir_fd=directory)
    try:
        os.write(fd, raw)
        size = os.fstat(fd).st_size
    finally:
        os.close(fd)
    if size > LOG_MAX_BYTES:
        rfd = os.open('hook.log', os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
        try:
            data = os.fdopen(rfd, 'rb').read()
        except BaseException:
            os.close(rfd)
            raise
        tail = data[-(LOG_MAX_BYTES // 2):]
        cut = tail.find(b'\n')
        trimmed = tail[cut + 1:] if cut != -1 else tail
        store.write_atomic(folder / 'hook.log', trimmed, mode=0o600)


def _finite_float(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _valid_events(raw_events, min_ts, max_ts):
    if not isinstance(raw_events, list):
        return []
    events = []
    for item in raw_events:
        if isinstance(item, list) and len(item) == 2 and (item[1] is None or isinstance(item[1], str)):
            ts = _finite_float(item[0])
            if ts is not None and min_ts <= ts <= max_ts:
                events.append([ts, item[1]])
    return events


def _record_hook_event(event, *, peeked=False, reason=None, now=None):
    try:
        folder = core.HOME / '.cache/om/lead-mail'
        directory = roles.status_directory(folder, create=True)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            try:
                state = _read_state(directory, 'telemetry.json')
            except ValueError:
                state = {}
            if not isinstance(state, dict):
                state = {}
            tz = display_tz()
            ts = dt.datetime.now(tz) if now is None else now
            if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                epoch = float(ts)
                stamp = dt.datetime.fromtimestamp(epoch, tz).isoformat(timespec='seconds')
            else:
                epoch = ts.timestamp()
                stamp = ts.astimezone(tz).isoformat(timespec='seconds')
            events = _valid_events(state.get('events'), epoch - TELEMETRY_RETAIN, epoch + 60)
            if event == 'PostToolBatch':
                events.append([epoch, None if peeked else (reason or 'unknown')])
                if len(events) > MAX_TELEMETRY_EVENTS:
                    events = events[-MAX_TELEMETRY_EVENTS:]
            raw_logged = state.get('last_logged')
            last_logged = {}
            if isinstance(raw_logged, dict):
                for k, v in raw_logged.items():
                    logged_ts = _finite_float(v)
                    if isinstance(k, str) and logged_ts is not None and epoch - logged_ts < 86400:
                        last_logged[k] = logged_ts
            if reason:
                prev = last_logged.get(reason)
                if prev is None or epoch - prev >= LOG_INTERVAL or epoch < prev:
                    _append_hook_log(directory, folder, f'{stamp} event={event} reason={reason}')
                    last_logged[reason] = epoch
            store.write_atomic(folder / 'telemetry.json',
                               store.canonical({'last_logged': last_logged, 'events': events}), mode=0o600)
        finally:
            os.close(directory)
    except (OSError, ValueError, TypeError, AttributeError, OverflowError, store.StoreError):
        pass


def hook_health(now=None, *, window=TELEMETRY_WINDOW, min_batches=RATIO_MIN_BATCHES, ratio_threshold=RATIO_THRESHOLD):
    """Summarize recent PostToolBatch peek/batch ratio and dominant early-exit reason from private hook telemetry."""
    try:
        folder = core.HOME / '.cache/om/lead-mail'
        directory = roles.status_directory(folder)
        try:
            fd = os.open('telemetry.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != core.uidgid()[0] or info.st_mode & 0o077
                        or info.st_nlink != 1 or info.st_size > TELEMETRY_MAX_BYTES):
                    return None
                state = json.loads(stream.read(TELEMETRY_MAX_BYTES + 1))
        finally:
            os.close(directory)
    except (OSError, ValueError, store.StoreError):
        return None
    if not isinstance(state, dict):
        return None
    raw_events = state.get('events')
    if not isinstance(raw_events, list):
        return None
    epoch = time.time() if now is None else float(now)
    events = _valid_events(raw_events, epoch - window, epoch)
    batches = len(events)
    peeks = 0
    reasons = {}
    for _, item_reason in events:
        if item_reason is None:
            peeks += 1
        elif item_reason:
            reasons[item_reason] = reasons.get(item_reason, 0) + 1
    ratio = (peeks / batches) if batches > 0 else 1.0
    dominant = min(reasons, key=lambda r: (-reasons[r], r)) if reasons else None
    return {
        'batches': batches,
        'peeks': peeks,
        'ratio': ratio,
        'reasons': reasons,
        'dominant_reason': dominant,
        'degraded': batches >= min_batches and ratio < ratio_threshold,
        'window_seconds': window,
    }


def _stop(data, binding, out, rows, state, now):
    if rows is None or type(data.get('stop_hook_active')) is not bool:
        return
    shown = state.get('shown', {})
    open_rows = [row for row in rows if row['state'] == 'open']
    if data['stop_hook_active']:
        prompted = state.pop('prompted', {}).get(binding['provider_session'], [])
        misses = state.setdefault('misses', {})
        misses.update({row['id']: now for row in open_rows if row['id'] in prompted})
        return
    state.pop('prompted', None)
    assistant_message = data.get('last_assistant_message')
    if isinstance(assistant_message, str) and any(card in assistant_message for card in binding.get('recent_cards', ())):
        return
    # Once its tab is closed, a seat without a Run cannot be answered: name its ask once; it stays in the list.
    due = [row for row in open_rows
           if (row.get('has_run', True) or row['id'] not in state.get('misses', {}))
           and (at := asks.exposed_at(row, shown)) is not None and now - at >= 120]
    if due:
        reason = ('Reply using orca orchestration reply --id ASK. Use Held: and give the concrete wait '
                  'condition if an answer must wait.\n' + asks.listing(due, now, shown))
        out.write(json.dumps({'decision': 'block', 'reason': reason}) + '\n')
        out.flush()
        state['prompted'] = {binding['provider_session']: [row['id'] for row in due[:15]]}


def _preview(event, binding, out, folder, data):
    # The private directory is run-specific, so unrelated Runs never share locks or dedup state.
    directory = roles.status_directory(folder, create=True)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        native_reason = _native_binding_reason(binding)
        if native_reason is not None:
            return native_reason
        name = binding['provider_session'] + '.json'
        state = _read_state(directory, 'asks.json')
        now = dt.datetime.now(display_tz())
        if event == 'Stop':
            projected = asks.read(binding['run'], binding.get('director_run'))
            _stop(data, binding, out, projected, state, now.timestamp())
            store.write_atomic(folder / 'asks.json', store.canonical(state), mode=0o600)
            return None
        runtime, result = _orca('check', '--terminal', binding['terminal'], '--run', binding['run'], '--peek')
        rows = result['messages']
        if runtime != binding['orca_runtime'] or result['runId'] != binding['run'] or not isinstance(rows, list):
            return 'peek_mismatch'
        rows = [row for row in rows if row.get('run_id') == binding['run']
                and row.get('to_handle') == 'run:' + binding['run']]
        projected = (asks.read(binding['run'], binding.get('director_run'))
                     if rows or event == 'UserPromptSubmit' else None)
        saved = _read_state(directory, name)
        seen = set() if event == 'SessionStart' else set(saved.get('seen', []))
        by_id = {row['id']: row for row in projected} if projected is not None else None
        observed = state.get('shown', {})
        lines, shown = _message_context(rows, seen, now, *_unread_count(rows, binding), by_id)
        if lines:
            lines.insert(0, 'Unread Orca questions (preview only). On an Orca wake, run the ordinary check as usual.')
        if data.get('hook_event_name') == 'UserPromptSubmit' and projected is not None:
            actionable = asks.unanswered(projected)
            if actionable:
                lines.insert(0, asks.listing(actionable, now.timestamp(), observed))
        context = '\n'.join(lines)
        if context:
            out.write(json.dumps({'hookSpecificOutput': {'hookEventName': event, 'additionalContext': context}}) + '\n')
            out.flush()
        # Keep an additive cost readback without saving mail bodies or sending diagnostics to the model.
        day = now.date().isoformat()
        totals = saved.get('totals', {})
        counters = totals.setdefault(day, {'peek_calls': 0, 'shown_questions': 0, 'context_bytes': 0})
        counters['peek_calls'] += 1
        counters['shown_questions'] += len(shown)
        counters['context_bytes'] += len(context.encode())
        store.write_atomic(folder / name, store.canonical({'seen': sorted(seen | shown), 'totals': totals}), mode=0o600)
        observed = state.setdefault('shown', {})
        for ident in shown:
            observed.setdefault(ident, now.timestamp())
        if shown:
            store.write_atomic(folder / 'asks.json', store.canonical(state), mode=0o600)
        return None
    finally:
        os.close(directory)


def _binding_mismatch_reason(binding, handle, pane, worktree, session, process, wake):
    if binding['terminal'] != handle:
        return 'terminal_mismatch'
    if binding['pane_key'] != pane:
        return 'pane_mismatch'
    if binding['worktree'] != worktree:
        return 'worktree_mismatch'
    if binding['provider_session'] != session:
        return 'session_mismatch'
    if binding['provider_process'] != process:
        return 'process_mismatch'
    if not roles.RUN.fullmatch(binding['run']):
        return 'invalid_run'
    if wake and wake[2] not in (None, binding['run']):
        return 'wake_run_mismatch'
    return None


def hook_main(*, stdin=None, stdout=None, environ=None):
    env = os.environ if environ is None else environ
    handle, pane = env.get('ORCA_TERMINAL_HANDLE', ''), env.get('ORCA_PANE_KEY', '')
    if env.get('OM_OWNER_SESSION') == '1' or not roles.HANDLE.fullmatch(handle) or not pane:
        return 0
    in_scope = False
    event = None
    try:
        raw = (sys.stdin if stdin is None else stdin).read(MAX_EVENT + 1)
        if len(raw) > MAX_EVENT:
            return 0
        data = json.loads(raw)
        event, session = data.get('hook_event_name'), data.get('session_id', '')
        if event not in EVENTS or 'agent_id' in data or not roles.SESSION.fullmatch(session):
            return 0
        wake = WAKE.fullmatch(data.get('prompt', '')) if event == 'UserPromptSubmit' else None
        if event == 'UserPromptSubmit' and (wake is None or wake[3] != handle):
            return 0
        if event == 'SessionStart' and data.get('source') not in ('compact', 'resume'):
            return 0
        worktree = roles.placement('lead', PROJECT)['worktree']
        if not pathlib.Path(data['cwd']).resolve().is_relative_to(worktree):
            return 0
        in_scope = True
        # exec in the configured hook leaves a direct child of Claude. Inherited pane env alone is insufficient.
        process = roles.provider_process(os.getppid())
        if not process:
            _record_hook_event(event, reason='no_provider_process')
            return 0
        fetched = _binding(stop=event == 'Stop', with_reason=True)
        binding, reason = (fetched if isinstance(fetched, tuple)
                           else (fetched, None if fetched else 'binding_unavailable'))
        if not binding:
            _record_hook_event(event, reason=reason or 'binding_unavailable')
            return 0
        mismatch = _binding_mismatch_reason(binding, handle, pane, worktree, session, process, wake)
        if mismatch is not None:
            _record_hook_event(event, reason=mismatch)
            return 0
        out = sys.stdout if stdout is None else stdout
        preview_reason = _preview(event, binding, out, core.HOME / '.cache/om/lead-mail' / binding['run'], data)
        if preview_reason is not None:
            _record_hook_event(event, reason=preview_reason)
        else:
            _record_hook_event(event, peeked=(event != 'Stop'))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError,
            subprocess.SubprocessError, store.StoreError) as exc:
        # Errors add no context or blocking decision. Orca keeps every message unread.
        if in_scope and event:
            _record_hook_event(event, reason='orca_error' if isinstance(exc, subprocess.SubprocessError) else 'hook_error')
    return 0


def director_wake(event, out, env):
    handle = env.get('ORCA_TERMINAL_HANDLE')
    wake = WAKE.fullmatch(event.get('prompt', ''))
    if not wake or wake[3] != handle or 'agent_id' in event or env.get('OM_OWNER_SESSION') == '1':
        return
    binding = _binding()
    if not binding or binding.get('director_terminal') != handle:
        return
    director = binding['director_run']
    if wake[2] not in (None, director):
        return
    rows = asks.read(binding['run'], director)
    if rows is None:
        return
    now = dt.datetime.now(display_tz()).timestamp()
    lines = [f"Your ask open {max(0, int((now - row['sent']) // 60))}m · {row['id']}"
             for row in rows if row['director'] and row['state'] in ('open', 'held')]
    if lines:
        context = '\n'.join(lines[:MAX_BATCH])
        if len(lines) > MAX_BATCH:
            context += f'\n{len(lines) - MAX_BATCH} more open asks.'
        out.write(json.dumps({'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit',
                                                    'additionalContext': context}}) + '\n')
