"""The one automatic start of OS's seats after a native Orca start, and a read-only account of what runs then."""
from __future__ import annotations

from collections import Counter, defaultdict
import contextlib
import json
import os
import pathlib
import re
import signal
import subprocess
import time
import uuid

import om_admin_store as st
import om_agents
import om_core as c
from om_orca_proc import PROC, UUID, _processes, _service
from om_roles_thin import RUN, RoleRecords, process_stat

SUDO_BIN = pathlib.Path('/usr/bin/sudo')
INVOCATION = re.compile(r'[0-9a-f]{32}\Z')
HANDLE = re.compile(r'term_[A-Za-z0-9-]{1,96}\Z')
UNIT = 'om-orca-restart-report.service'
TRIES, PAUSE_S = 10, 20
BUDGET_S = 14 * 60  # The unit stops at 15 minutes.
WAIT_S = 60 * 60    # One Orca start: no try begins later than this after the first one.
#: Another tab is just starting, so Orca's list is not complete yet. That wait uses up no try, only time.
STARTING = ('terminal_list_incomplete', 'terminal_inventory_unavailable', 'rebind_inventory_unavailable')
#: Held reasons that waiting cannot change. Every other reason keeps its tries.
PERMANENT_HOLDS = frozenset({
    'coordinator_session_unproved',  # om_coordinator_launch._recover_coordinator (no saved provider_session in receipt)
    'reserved_role_worktree',        # om_coordinator_launch._recover_coordinator (objective lives in a standing-role worktree)
    'analyst_session_unproved',      # om_coordinator_launch._analyst_lineage (Claude Analyst lacks saved session / valid lineage)
})
MAX_ARGV = 65536
MAX_ENV = 1024 * 1024


def _bounded_words(path, limit):
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit or not raw.endswith(b'\0'):
        raise ValueError('Unproved process arguments or environment.')
    return [os.fsdecode(word) for word in raw[:-1].split(b'\0')]


def _session(agent, argv):
    flags = ('--conversation',) if agent == 'antigravity' else ('--resume', '--session-id')
    values = []
    for i, word in enumerate(argv[1:], start=1):
        flag, sep, value = word.partition('=')
        # Orca puts the Codex resume command after its provider options.
        if flag not in flags and not (agent == 'codex' and word == 'resume'):
            continue
        if not sep:
            value = argv[i + 1] if i + 1 < len(argv) else ''
        values.append(value)
    return values[0] if len(values) == 1 and UUID.fullmatch(values[0]) else None


def _current_claude_session(process, worktree):
    """Read a private Claude session record bound to this live PID, start and workspace."""
    from om_roles_thin import read_status_file

    pid = process['pid']
    directory = pathlib.Path(c.env_values()['CLAUDE_CONFIG_DIR'])
    try:
        try:
            row = read_status_file(directory / 'sessions' / f'{pid}.json')
        except FileNotFoundError:
            row = read_status_file(c.HOME / '.claude' / 'sessions' / f'{pid}.json')
    except (OSError, ValueError, RecursionError):
        return None
    if (not isinstance(row, dict) or type(row.get('pid')) is not int or row['pid'] != pid
            or str(row.get('procStart', '')) != process['start_ticks'] or row.get('cwd') != worktree
            or row.get('kind') != 'interactive'):
        return None
    session = row.get('sessionId')
    return session if isinstance(session, str) and UUID.fullmatch(session) else None


def _sudo_pty_chain(before, root, processes, *, proc=PROC, owner=None, sudo_id=None):
    """Verify a two-sudo use_pty ancestry from `before` back to `root`'s controlling tty and session."""
    if sudo_id is None:
        return None
    if owner is None:
        owner = c.uidgid()[0]
    chain = []
    seen = {before['pid']}
    current = before
    saw_inner = False
    crossed = False
    for _ in range(4):
        parent_pid = current.get('parent')
        if type(parent_pid) is not int or parent_pid <= 1 or parent_pid in seen or str(parent_pid) not in processes:
            return None
        seen.add(parent_pid)
        try:
            parent = process_stat(parent_pid, proc=proc, include_session=True)
        except (OSError, ValueError):
            return None
        if parent['start_ticks'] != str(processes[str(parent_pid)]):
            return None
        if parent['uid'] == 0:
            try:
                exe = (proc / str(parent_pid) / 'exe').stat()
            except OSError:
                return None
            if (exe.st_dev, exe.st_ino) != sudo_id:
                return None
            if not crossed and parent['tty'] == before['tty'] and parent['session'] == before['session']:
                saw_inner = True
                chain.append((parent, True))
                current = parent
                continue
            if saw_inner and parent['tty'] == root['tty'] and parent['session'] == root['session']:
                crossed = True
                chain.append((parent, True))
                current = parent
                continue
            return None
        if crossed and parent['uid'] == owner and parent['tty'] == root['tty'] and parent['session'] == root['session']:
            chain.append((parent, False))
            return chain
        return None
    return None


def _sudo_pty_chain_stable(sudo_chain, *, proc=PROC, sudo_id=None):
    for step, is_sudo in sudo_chain:
        if process_stat(step['pid'], proc=proc, include_session=True) != step:
            return False
        if is_sudo:
            exe = (proc / str(step['pid']) / 'exe').stat()
            if (exe.st_dev, exe.st_ino) != sudo_id:
                return False
    return True


def _providers(terminals, processes, *, proc=PROC, pty_roots=None):
    from om_coordinator_launch import Refused, codex_runtime_paths
    from om_roles_thin import agent_executable
    from om_toolchain import agy_version_path

    owner = c.uidgid()[0]
    try:
        sudo_stat = SUDO_BIN.stat()
        sudo_id = (sudo_stat.st_dev, sudo_stat.st_ino)
    except OSError:
        sudo_id = None
    executables = {}
    for agent in {om_agents.normalize(row['agentIdentity']) for row in terminals.values()}:
        try:
            launcher = agent_executable(agent)
            binary = codex_runtime_paths(launcher)[1] if agent == 'codex' else pathlib.Path(launcher).resolve(strict=True)
            if agent == 'antigravity' and binary.name == 'launch-agy' and agy_version_path(binary):
                binary = binary.with_name('agy')
                if binary.resolve(strict=True) != binary:
                    continue
            info = binary.stat()
            executables[info.st_dev, info.st_ino] = agent
        except (OSError, ValueError, Refused):
            continue
    found = defaultdict(list)
    for pid, start in processes.items():
        path = proc / str(pid)
        try:
            info = (path / 'exe').stat()
            agent = executables.get((info.st_dev, info.st_ino))
            if not agent:
                continue
            before = process_stat(int(pid), proc=proc, include_session=True)
            if (before['uid'] != owner or before['start_ticks'] != str(start)
                    or before['tty'] <= 0 or before['group'] != before['foreground']):
                continue
            env = defaultdict(list)
            for word in _bounded_words(path / 'environ', MAX_ENV):
                key, sep, value = word.partition('=')
                if sep and key in ('ORCA_TERMINAL_HANDLE', 'ORCA_PANE_KEY', 'OM_OWNER_SESSION', 'OM_BROWSER_SCOPE'):
                    env[key].append(value)
            handles = env['ORCA_TERMINAL_HANDLE']
            term = terminals.get(handles[0]) if len(handles) == 1 else None
            if (term is None or agent != om_agents.normalize(term['agentIdentity'])
                    or env['ORCA_PANE_KEY'] != [term['tabId'] + ':' + term['leafId']]
                    or len(env['OM_OWNER_SESSION']) > 1
                    or os.readlink(path / 'cwd') != term['worktreePath']):
                continue
            sudo_chain = None
            if pty_roots is not None:
                root_pid = pty_roots.get(term['handle'])
                if str(root_pid) not in processes:
                    continue
                root = process_stat(root_pid, proc=proc, include_session=True)
                if root['uid'] != owner or root['start_ticks'] != str(processes[str(root_pid)]):
                    continue
                if root['tty'] != before['tty'] or root['session'] != before['session']:
                    sudo_chain = _sudo_pty_chain(before, root, processes, proc=proc, owner=owner, sudo_id=sudo_id)
                    if sudo_chain is None:
                        continue
            argv = _bounded_words(path / 'cmdline', MAX_ARGV)
            if '--' in argv:
                argv = argv[:argv.index('--')]
            if pty_roots is not None and agent == 'claude':
                options = claude_launch_options(argv)
                requested = [options[flag] for flag in ('--resume', '-r', '--session-id') if flag in (options or {})]
                session = _current_claude_session(before, term['worktreePath'])
                if options is None or (requested and requested != [session]):
                    session = None
                if root != process_stat(root_pid, proc=proc, include_session=True):
                    continue
                if sudo_chain is not None and not _sudo_pty_chain_stable(sudo_chain, proc=proc, sudo_id=sudo_id):
                    continue
            else:
                session = _session(agent, argv)
            if not argv or before != process_stat(int(pid), proc=proc, include_session=True):
                continue
            found[term['handle']].append({
                'terminal': term, 'agent': agent, 'argv': argv, 'session': session,
                'owner': env['OM_OWNER_SESSION'] == ['1'], 'scope': env['OM_BROWSER_SCOPE'],
                'process': {'pid': before['pid'], 'start_ticks': before['start_ticks']} if pty_roots is not None else None,
            })
        except (OSError, ValueError):
            continue
    return [rows[0] for rows in found.values() if len(rows) == 1 and not rows[0]['owner']]


def _diagnostic_pty_roots(targets, reply, runtime):
    from om_admin_fam_pod import _reply_runtime

    if not isinstance(reply, dict) or reply.get('ok') is not True or _reply_runtime(reply) != runtime:
        return {}
    result = reply.get('result')
    worktrees = result.get('worktrees') if isinstance(result, dict) else None
    if not isinstance(worktrees, list) or result.get('truncated') is True:
        return {}
    by_session = defaultdict(list)
    for tree in worktrees:
        if not isinstance(tree, dict) or not isinstance(tree.get('worktreeId'), str) or not isinstance(tree.get('sessions'), list):
            return {}
        for session in tree['sessions']:
            if not isinstance(session, dict) or not isinstance(session.get('sessionId'), str):
                continue
            by_session[tree['worktreeId'], session['sessionId']].append((session.get('paneKey'), session.get('pid')))
    roots = {}
    for handle, term in targets.items():
        pane_key = term['tabId'] + ':' + term['leafId']
        rows = by_session[term['worktreeId'], term['ptyId']]
        if len(rows) != 1:
            continue
        seen_pane_key, pid = rows[0]
        if seen_pane_key not in (None, pane_key):
            continue
        if type(pid) is int and pid > 1 and term.get('paneKey') in (None, pane_key):
            roots[handle] = pid
    counts = Counter(roots.values())
    return {handle: pid for handle, pid in roots.items() if counts[pid] == 1}


def live_claude_launches(terminals, *, orca, runtime):
    """Observe verified foreground Claude launches in one Orca service invocation."""
    terminals = [term for term in terminals if isinstance(term, dict) and isinstance(term.get('handle'), str)]
    handles = [term['handle'] for term in terminals]
    if len(handles) != len(set(handles)):
        return {}
    targets = {term['handle']: term for term in terminals
               if term.get('agentIdentity') == 'claude'
               and term.get('executionHostId') == 'local' and term.get('connected') is True
               and not term.get('orphaned') and all(isinstance(term.get(key), str) and term[key]
                                                   for key in ('tabId', 'leafId', 'worktreePath', 'worktreeId', 'ptyId'))}
    if not targets or not runtime:
        return {}
    try:
        before = _service()
        if before.get('ActiveState') != 'active' or not INVOCATION.fullmatch(before.get('InvocationID', '')):
            return {}
        processes = _processes(before.get('ControlGroup'))
        if not processes or before.get('MainPID') not in processes:
            return {}
        reply = orca('diagnostics', 'memory', '--environment', 'local', timeout=8, bounded_read=True)
        roots = _diagnostic_pty_roots(targets, reply, runtime)
        if not roots:
            return {}
        observed = _providers(targets, processes, pty_roots=roots)
        if _service() != before:
            return {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    return {row['terminal']['handle']: row for row in observed if row['session'] is not None}


def claude_launch_options(argv):
    """Read known Claude option forms without treating option values as flags."""
    switches = {'--strict-mcp-config', '--dangerously-skip-permissions'}
    valued = {'--model', '--effort', '--name', '--resume', '-r', '--session-id', '--settings',
              '--autocompact', '--mcp-config', '--disallowed-tools', '--plugin-dir'}
    options = {}
    args = iter(argv[1:])
    for word in args:
        flag, equals, value = word.partition('=')
        if flag in options:
            return None
        if flag in switches and not equals:
            options[flag] = None
        elif flag in valued:
            value = value if equals else next(args, '')
            if not value or value.startswith('-'):
                return None
            if flag != '--plugin-dir':
                options[flag] = value
        elif word.startswith('-'):
            return None
        else:
            break  # The trailing interactive prompt cannot carry launch options.
    return options


def _unique_settings(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate setting.')
    return result


def claude_inline_settings(options):
    try:
        settings = json.loads(options.get('--settings', '{}'), object_pairs_hook=_unique_settings)
    except (ValueError, RecursionError):
        return None
    if not isinstance(settings, dict):
        return None
    # A seat started before #1289 may still carry this retired setting. It ends at the seat's next start.
    settings.pop('advisorModel', None)
    return settings


def _ready(invocation):
    command = ['journalctl', '--no-pager', '--follow', '--lines=all', '--output=cat',
               '--grep', r'"type"\s*:\s*"orca_server_ready"', '_SYSTEMD_INVOCATION_ID=' + invocation]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as journal:
        try:
            for raw in iter(lambda: journal.stdout.readline(65537), b''):
                if len(raw) > 65536:
                    break
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get('type') == 'orca_server_ready' and type(event.get('schemaVersion')) is int and event['schemaVersion'] == 1:
                    return
        finally:
            if journal.poll() is None:
                journal.terminate()
    raise ValueError('No readiness record for the current Orca invocation.')


def run(native=None, roles=None, *, service=None, ready=None, on_ready=None):
    """Wait for Orca's ready event for the current invocation, then trigger seat recovery."""
    service = _service if service is None else service
    ready = _ready if ready is None else ready
    before = service()
    invocation = before.get('InvocationID', '')
    if before.get('ActiveState') != 'active' or not isinstance(invocation, str) or not INVOCATION.fullmatch(invocation):
        raise ValueError('The Orca service invocation is unavailable.')
    ready(invocation)
    if callable(on_ready):
        on_ready()
    return None


def start_result(store, start):
    """What the service saved for this Orca start (its InvocationID, in this boot), or None."""
    row = store.state().get('orca_start')
    return row if isinstance(row, dict) and (row.get('boot_id'), row.get('start')) == (st.boot_id(), start) else None


def _pass_result(start, out, prior):
    """One pass as (the row saved for this Orca start, its summary, its seats). `again` marks what a later try can pass.

    `prior` is the row of the pass before it: what was sent, and since when this Orca start is worked on."""
    import om_orca_resume
    from om_orca_maintenance import _seat_recovery_errors

    summary = om_orca_resume.receipt_summary(out)
    status = out.get('status') or 'unreported'
    unfinished = status not in ('completed', 'already_ran', 'noop', 'waiting')
    if unfinished:
        summary['error'] = f"{status}: {out.get('reason') or 'no reason given'}"
    elif (out.get('manifest_reconcile') or {}).get('ok') is False:
        summary['manifest_reconcile'] = out['manifest_reconcile']
    items = om_orca_resume.recovery_items(summary)
    held = [item for item in items if item['status'] == 'held']
    now, prior = time.time(), prior or {}
    seats = ({item['label']: {key: item.get(key) for key in ('status', 'code', 'seconds')} for item in items}
             if items else dict(prior.get('seats') or {}))
    return {'boot_id': st.boot_id(), 'start': start, 'status': status, 'sent': prior.get('sent'), 'at': now,
            'since': prior.get('since') or prior.get('at') or now,
            'seats': seats,
            'owed': [{key: item.get(key) for key in ('label', 'code')} for item in held],
            'errors': _seat_recovery_errors(summary),
            'again': bool(unfinished or out.get('waiting_seats') or (out.get('coordinators') or {}).get('waiting')
                          or any(item.get('waiting') for item in held)),
            }, summary, items


_CARRY_KEYS = ('result_message_id', 'progress_deleted', 'progress_message_id',
               'pre_stop_seats', 'pre_stop_sig', 'director_notified_sig', 'director_result_sent',
               'one_tap_op', 'unanswered_save_seats', 'saved_by_label', 'free_sent_runs')


def record_pass(start, out, store=None):
    """The hand command's pass: it answers on the terminal, and the next sweep sees what is still owed."""
    import om_orca_window

    store = om_orca_window._default_store() if store is None else store
    prior = start_result(store, start) or {}
    row = _pass_result(start, out, prior)[0]
    for carry in _CARRY_KEYS:
        if carry in prior:
            row[carry] = prior[carry]
    store.update_state(lambda state: state.__setitem__('orca_start', row))


def _attempt(store, *, start, retry, before_coordinators=None, deadline=None, skip_labels=frozenset()):
    import om_orca_resume

    def settled(item):
        """Save this seat's outcome now, so a killed service still shows how far it came. Never costs a seat."""
        def save(state):
            row = state.get('orca_start')
            if isinstance(row, dict) and row.get('start') == start:
                row.setdefault('seats', {})[item['label']] = {key: item.get(key) for key in ('status', 'code', 'seconds')}

        with contextlib.suppress(OSError, ValueError, st.StoreError):
            store.update_state(save)

    return om_orca_resume.resume_boot_owed(store, retry=retry, start=start, manifest_root=store.root / 'orca-resume',
                                           boundary='orca.ready-resume', on_item=settled,
                                           before_coordinators=before_coordinators, deadline=deadline,
                                           skip_labels=skip_labels)


def _notify(store, reference, summary):
    import om_orca_maintenance

    return om_orca_maintenance._seat_recovery_notice(store, reference, summary)


def _delete_progress_message(store, message_id, result_message_id) -> str:
    """Delete the in-place progress message after the result message is saved.

    Returns 'deleted' when gone, 'refused' on a definite client refusal (do not retry endlessly),
    or 'retry' on a transient transport/5xx failure.
    """
    from om_admin import Admin
    if type(message_id) is not int or message_id <= 0:
        return 'deleted'
    if type(result_message_id) is not int or result_message_id <= 0 or result_message_id == message_id:
        return 'refused'
    try:
        reply = Admin(store=store).relay({
            'v': 1, 'op': 'notice.delete', 'message_id': message_id, 'result_message_id': result_message_id,
        })
    except (OSError, ValueError):
        return 'retry'
    if isinstance(reply, dict) and reply.get('ok') is True:
        return 'deleted'
    if isinstance(reply, dict) and reply.get('ok') is False and not reply.get('retryable'):
        return 'refused'
    return 'retry'


def _mail_director_change(store, subject, body, retry_key) -> bool:
    """Mail the Director's Run about a later change to a seat that ran before the stop."""
    from om_admin_fam_pod import Native, send_to_run
    try:
        target = (RoleRecords(store).get('director', strict=True) or {}).get('run')
    except (OSError, ValueError, st.StoreError):
        return False
    if not isinstance(target, str) or not RUN.fullmatch(target):
        return False
    try:
        return send_to_run(Native('os', store=store), target, subject, body,
                           retry_request=retry_key, wake=True)['state'] == 'verified'
    except (OSError, ValueError, st.StoreError, subprocess.SubprocessError):
        return False


def _pre_stop_snapshot(items, pre_stop_seats):
    """State rows for seats that ran before the stop, excluding closed plans and newly started seats."""
    if not pre_stop_seats:
        return []
    import om_orca_maintenance as om
    allowed = set(pre_stop_seats)
    return sorted(
        [item['label'], item['status'], str(item.get('code'))]
        for item in items
        if (om._item_pre_stop_labels(item) & allowed)
        and item.get('status') != 'closed' and item.get('code') != 'plan_closed'
    )


def return_seats(store, start, *, attempt=_attempt, setting=None, notify=_notify, sleep=time.sleep,
                 clock=time.monotonic, wall_clock=time.time) -> bool:
    """Bring the seats back after one Orca start: True when none is still owed.

    Up to ten tries, twenty seconds apart. Each try takes and releases the management lock itself, and one that finds
    it busy is not counted. An Orca start that already has a result gets one try, because only the sweep asks again.
    The result is saved after every try, so a killed service loses nothing. j3w1 gets one message per Orca start
    (sent as a new message with sound, its id saved, then the progress message deleted); later changes to a seat that
    ran before the stop go by mail to the Director."""
    from om_orca_status_prune import RESTART_SETTING, orca_resumes_work
    import om_orca_maintenance as om

    until, prior = clock() + BUDGET_S, start_result(store, start)
    st_now = store.state()
    progress = st_now.get('restart_progress') if isinstance(st_now.get('restart_progress'), dict) else {}
    one_tap = st_now.get('one_tap_window') if isinstance(st_now.get('one_tap_window'), dict) else None
    one_tap_released = False
    def _release_one_tap():
        nonlocal one_tap_released
        if one_tap is not None and not one_tap_released:
            with contextlib.suppress(Exception):
                if om.reconcile_one_tap_holds(store, force_release=True).get('released') is True:
                    one_tap_released = True
    carried = {key: prior[key] for key in _CARRY_KEYS if prior and key in prior}
    if one_tap is not None:
        carried.setdefault('one_tap_op', str(one_tap.get('op_id') or start))
        if 'unanswered_save_seats' not in carried and isinstance(one_tap.get('unanswered_save_seats'), list):
            carried['unanswered_save_seats'] = list(one_tap['unanswered_save_seats'])
        if 'saved_by_label' not in carried and isinstance(one_tap.get('saved_by_label'), dict):
            carried['saved_by_label'] = dict(one_tap['saved_by_label'])
    if 'progress_message_id' not in carried and type(progress.get('message_id')) is int and progress['message_id'] > 0:
        carried['progress_message_id'] = progress['message_id']
    if 'pre_stop_seats' not in carried and isinstance(progress.get('pre_stop_seats'), list):
        carried['pre_stop_seats'] = list(progress['pre_stop_seats'])
    itself = (setting or orca_resumes_work)()
    row, summary, items = _pass_result(start, {'status': 'noop'}, prior)
    row.update(carried)
    left, first, twice = 1 if prior else TRIES, True, {}
    note = {True: f'Orca setting {RESTART_SETTING} is on, so OS started nothing.',
            None: f'Orca setting {RESTART_SETTING} could not be read, so OS started the seats.'}.get(itself)

    def save():
        store.update_state(lambda state: state.__setitem__('orca_start', row))

    try_num = 0
    permanent_labels: set[str] = {
        seat['label'] for seat in (prior or {}).get('owed') or () if seat.get('code') in PERMANENT_HOLDS
    }
    if itself is not True and prior is None:  # Killed in its first try, this start is still known as owed.
        store.update_state(lambda state: state.__setitem__(
            'orca_start', dict(row, status='running', running=True, **{'pass': 1}, again=True)))
    while itself is not True:
        try_num += 1
        try:
            out = attempt(
                store, start=start, retry=bool(prior) or not first,
                **({'before_coordinators': _release_one_tap} if one_tap is not None else {}),
                deadline=until, skip_labels=frozenset(permanent_labels),
            )
        except Exception as error:  # One failed try never costs the next one, or the message.
            out = {'status': 'error', 'reason': f'{type(error).__name__}: {error}'[:200]}
        row, summary, items = _pass_result(start, out, row)
        row.update(carried)
        row['running'] = True
        row['pass'] = try_num
        permanent_labels.update(seat['label'] for seat in row['owed'] if seat.get('code') in PERMANENT_HOLDS)
        twice.update({item['label']: f"{item['label']}: {item.get('message')}" for item in items
                      if item.get('code') == 'conversation_runs_twice'})  # A later try finds that seat back and says no more.
        starting = not prior and any(seat['code'] in STARTING for seat in row['owed'])
        if out['status'] != 'busy':
            left, first = left - (not starting), False
        retryable_owed = [seat for seat in row['owed'] if seat.get('code') not in PERMANENT_HOLDS]
        save()
        if not (retryable_owed or row['again'] or row['errors']) or left <= 0 or clock() + PAUSE_S >= until:
            break
        sleep(PAUSE_S)
    row['running'] = False
    for item in items:
        print(f"seat {json.dumps(item['label'])} {item['status']} {item.get('code') or 'none'} "
              f"{round(item.get('seconds') or 0)} s", flush=True)
    if note := ' '.join(filter(None, (note, *twice.values()))):
        summary['note'] = note
    if itself is True:
        summary['orca_self_resume'] = True
    if twice:
        summary['saw_duplicate'] = True
    pre_stop_seats = (row.get('pre_stop_seats') if isinstance(row.get('pre_stop_seats'), list)
                      else progress.get('pre_stop_seats') if isinstance(progress.get('pre_stop_seats'), list)
                      else None)
    if progress or pre_stop_seats is not None:
        started_at = progress.get('started_at')
        elapsed = None
        if isinstance(started_at, (int, float)):
            wall = wall_clock()
            if wall >= started_at:
                elapsed = max(1, round((wall - started_at) / 60))
        summary['_has_restart_progress'] = bool(progress)
        summary['_restart_context'] = {
            'action': progress.get('action') or 'restart',
            'elapsed_minutes': elapsed,
            'pre_stop_seats': pre_stop_seats,
            'hermes_not_updated': bool(progress.get('hermes_not_updated')),
            **({'unanswered_save_seats': list(carried['unanswered_save_seats'])} if carried.get('unanswered_save_seats') else {}),
        }
    said = st.digest([note, row['errors'],
                      sorted([item['label'], item['status'], str(item.get('code'))] for item in items)])
    pre_stop_rows = _pre_stop_snapshot(items, pre_stop_seats)
    pre_stop_sig = st.digest(pre_stop_rows) if pre_stop_seats else None
    was_sent_before = row['sent'] is not None
    if row['sent'] is None:
        reference = start[:12]          # The same for every try, so an unclear delivery is never repeated as a new one.
        while True:
            try:
                reply = notify(store, reference, summary)
                state = reply['state'] if isinstance(reply, dict) else 'unknown'
            except Exception as error:
                reply, state = {}, type(error).__name__
            if state in ('sent', 'unclear', 'skipped'):
                row['sent'] = said if state != 'skipped' else None  # Nothing to say yet: a later pass may have.
                if state == 'sent':
                    mid = reply.get('message_id') if isinstance(reply, dict) else None
                    if type(mid) is int and mid > 0:
                        row['result_message_id'] = mid
                    row['progress_deleted'] = False if row.get('progress_message_id') else True
                    if pre_stop_sig is not None:
                        row['pre_stop_sig'] = pre_stop_sig
                    save()  # Save the sent result id BEFORE deleting the progress message.
                    ctx_sent = summary.get('_restart_context')
                    if (isinstance(ctx_sent, dict) and type(ctx_sent.get('elapsed_minutes')) is int
                            and ctx_sent['elapsed_minutes'] > 0):
                        act_key = str(ctx_sent.get('action') or 'restart')
                        mins_val = int(ctx_sent['elapsed_minutes'])
                        with contextlib.suppress(OSError, ValueError, st.StoreError):
                            def _save_measured(state):
                                prev = state.get('last_restart_minutes')
                                updated = dict(prev) if isinstance(prev, dict) else {}
                                updated[act_key] = mins_val
                                state['last_restart_minutes'] = updated
                            store.update_state(_save_measured)
                elif state == 'unclear':
                    print('The seat result was perhaps delivered: Telegram gave no clear answer. It is not sent again.',
                          flush=True)
                break
            if clock() + PAUSE_S >= until:
                print(f'The seat result was not delivered ({state}).', flush=True)
                row['again'] = True
                break
            sleep(PAUSE_S)
    # Delete the progress message ONLY after the result message was sent and saved.
    # A failed delete is not an error for the recovery; transient failures retry on the next sweep,
    # while a definite client refusal stops retrying and clears restart_progress.
    delete_pending = False
    progress_mid = row.get('progress_message_id')
    result_mid = row.get('result_message_id')
    if (row['sent'] is not None and result_mid
            and progress_mid and not row.get('progress_deleted')):
        outcome = _delete_progress_message(store, progress_mid, result_mid)
        if outcome in ('deleted', 'refused'):
            row['progress_deleted'] = True
            store.update_state(lambda state: state.pop('restart_progress', None)
                               if (state.get('restart_progress') or {}).get('message_id') == progress_mid else None)
        else:
            delete_pending = True
            row['only_message'] = not row['again']      # No seat waits: `wake_owed` then names none.
            row['again'] = True
    # When recovery ends, or finds the Director back, mail the Director once: who is back, who is not and why.
    director_back = any(item.get('role') == 'director' and item.get('status') in ('back', 'reused', 'fresh', 'launched')
                        for item in items)
    recovery_ended = not (row['again'] and not delete_pending)
    if not row.get('director_result_sent') and (recovery_ended or director_back):
        director_body = om.format_seat_recovery_report(summary)
        if director_body:
            result_key = str(uuid.uuid5(uuid.NAMESPACE_URL, f'omctl:seat-result:{start}'))
            if _mail_director_change(store, 'Seat recovery result after Orca start', director_body, result_key):
                row['director_result_sent'] = True
                if pre_stop_sig is not None:
                    row['pre_stop_sig'] = pre_stop_sig
                    row['director_notified_sig'] = pre_stop_sig
    # Later changes of a seat that ran before the stop go by mail to the Director, never a second Telegram message.
    elif (was_sent_before and pre_stop_sig is not None
            and pre_stop_sig != row.get('pre_stop_sig')
            and pre_stop_sig != row.get('director_notified_sig')):
        allowed = set(pre_stop_seats)
        changed_summary = {
            'roles': {'items': [i for i in (summary.get('roles') or {}).get('items') or () if i.get('label') in allowed]},
            'analysts': {'items': [i for i in (summary.get('analysts') or {}).get('items') or () if i.get('label') in allowed]},
            'coordinators': {'items': [i for i in (summary.get('coordinators') or {}).get('items') or ()
                                       if om._item_pre_stop_labels(i) & allowed]},
        }
        body = om.format_seat_recovery_report(changed_summary)
        retry_key = str(uuid.uuid5(uuid.NAMESPACE_URL, f'omctl:seat-change:{start}:{pre_stop_sig}'))
        if body and _mail_director_change(store, 'Seat recovery update after Orca start', body, retry_key):
            row['pre_stop_sig'] = pre_stop_sig
            row['director_notified_sig'] = pre_stop_sig
    if one_tap is not None:
        _release_one_tap()
    if one_tap_op := carried.get('one_tap_op'):
        already, by_label = set(carried.get('free_sent_runs') or ()), carried.get('saved_by_label') or {}
        targets = list(dict.fromkeys(
            rid for i in items if i.get('status') in ('back', 'reused', 'fresh', 'launched')
            and isinstance(rid := (i.get('run') or (by_label.get(i.get('label')) if isinstance(by_label, dict) else None)), str)
            and rid and rid not in already))
        if targets:
            with contextlib.suppress(Exception):
                res = om.send_window_mail(store, targets, 'free_go_on', op_id=one_tap_op)
                if isinstance(res, dict) and res.get('sent'):
                    carried['free_sent_runs'] = row['free_sent_runs'] = list(dict.fromkeys([*already, *res['sent']]))
    save()
    non_delete_again = row['again'] and not delete_pending
    return not (row['owed'] or non_delete_again or row['errors'])


def older_than_release(start, *, release=None, capture=None):
    """Whether this Orca start came before the installed release; None when either time is not proved."""
    rc, out = (c.capture if capture is None else capture)(
        ['systemctl', 'show', 'orca-serve.service', '--timestamp=unix', '-p', 'InvocationID', '-p', 'ActiveEnterTimestamp'])
    facts = dict(line.split('=', 1) for line in out.splitlines() if '=' in line) if rc == 0 else {}
    began = re.fullmatch(r'@([0-9]+)', facts.get('ActiveEnterTimestamp', ''))
    try:
        installed = (c.INSTALLED / c.RELEASE_FILE if release is None else release).stat().st_mtime
    except OSError:
        return None
    return int(began[1]) <= installed if began and facts.get('InvocationID') == start else None


def baseline_row(store):
    """The health check's row for an Orca start that was running before this service came, or None."""
    row = store.state().get('orca_start')
    if not isinstance(row, dict) or row.get('status') != 'baseline' or row.get('boot_id') != st.boot_id():
        return None
    why = ('is older than the installed release' if row.get('proved')
           else 'has no result and its age could not be proved')
    return ('INFO' if row.get('proved') else 'WARN', 'orca-seats-return',
            f'This Orca start {why}: not recovered by {UNIT}, nothing was started. '
            'A seat that is still missing: sudo omctl host orca resume-owed apply')


def service_gap(store, *, service=None, clock=None) -> str | None:
    """The seat report's line when the service gave this running Orca start no result, or stopped halfway."""
    now = time.time if clock is None else clock
    facts = (_service if service is None else service)()
    start = facts.get('InvocationID', '')
    if facts.get('ActiveState') != 'active' or not INVOCATION.fullmatch(start):
        return None
    row = start_result(store, start)
    in_progress = row is not None and (row.get('status') == 'running' or row.get('running') is True)
    if row is not None and (not in_progress or now() - row['at'] <= BUDGET_S):
        return None
    return (f"{UNIT} {'has no result for this Orca start' if row is None else 'stopped before it was done'}. "
            'If no seats come back within five minutes: sudo omctl host orca resume-owed apply')


def recovery_status(store, *, service=None, clock=None) -> str | None:
    """The ordinary status line for this Orca start: any service gap, or live progress while recovery runs."""
    now = time.time if clock is None else clock
    facts = (_service if service is None else service)()
    gap = service_gap(store, service=lambda: facts, clock=now)
    if gap is not None:
        return gap
    start = facts.get('InvocationID', '')
    if facts.get('ActiveState') != 'active' or not INVOCATION.fullmatch(start):
        return None
    row = start_result(store, start)
    if not isinstance(row, dict):
        return None
    since = row.get('since') or row.get('at') or now()
    elapsed_min = max(0, round((now() - since) / 60))
    if row.get('running') is True or row.get('status') == 'running':
        seats = row.get('seats') if isinstance(row.get('seats'), dict) else {}
        back = sum(1 for item in seats.values()
                   if isinstance(item, dict) and item.get('status') in ('back', 'fresh', 'reused', 'launched'))
        owed = len(row.get('owed') or ()) or sum(
            1 for item in seats.values() if isinstance(item, dict) and item.get('status') == 'held')
        try_num = row.get('pass') or 1
        return f'recovery running (try {try_num}/{TRIES}, {back} back, {owed} owed, {elapsed_min}m elapsed)'
    if row.get('again') is True:
        owed = len(row.get('owed') or ())
        return f'recovery waiting for next pass ({owed} owed, {elapsed_min}m since Orca start)'
    return None


def wake_owed(store, *, service=None, runner=None, older=older_than_release) -> dict:
    """The sweep's one line: start the service when this Orca start has no result, or a seat waits for what can pass.

    An Orca start from before the installed release is only noted: its seats are live, and no pass runs over them.
    One hour after the first try the waiting ends, and the seats that still wait are named as an error."""
    facts = (_service if service is None else service)()
    start = facts.get('InvocationID', '')
    if facts.get('ActiveState') != 'active' or not INVOCATION.fullmatch(start):
        return {'status': 'noop'}
    row = start_result(store, start)
    if row is None and (before := older(start)) is not False:
        row = {'boot_id': st.boot_id(), 'start': start, 'status': 'baseline', 'proved': before is True, 'sent': None,
               'at': time.time(), 'owed': [], 'errors': [], 'again': False}
        store.update_state(lambda state: state.__setitem__('orca_start', row))
    if row and row.get('again') and time.time() - (row.get('since') or row['at']) > WAIT_S:
        left = ', '.join(seat['label'] for seat in row['owed']) or 'no seat was named'
        row = dict(row, again=False, errors=row['errors'] if row.get('only_message') else [
            *row['errors'], f'Not back one hour after this Orca start, no more tries ({left}): '
                            'sudo omctl host orca resume-owed apply'])

        def end(state):
            state['orca_start'] = row       # Its progress note ends with it: a later Orca start must not tell of it.
            if (mid := row.get('progress_message_id')) and (state.get('restart_progress') or {}).get('message_id') == mid:
                del state['restart_progress']
        store.update_state(end)
    if row is None or row.get('again'):
        (c.capture if runner is None else runner)(['systemctl', 'start', '--no-block', UNIT])
    return row or {'status': 'started', 'boot_id': st.boot_id(), 'start': start}


def _trigger_ready_recovery(store=None):
    """The seats of the current Orca start. None when OS is not set up here."""
    store = st.Store() if store is None else store
    if not store.state().get('setup'):
        return None
    return return_seats(store, _service()['InvocationID'])


def _notify_orca_down(store=None):
    """Tell j3w1 at once when Orca fails to start or become ready (#1302 R3)."""
    try:
        store = st.Store() if store is None else store
        state = store.state()
        if not state.get('setup'):
            return None
        ref = f"orca-down-{st.boot_id()[:12]}"
        reply = _notify(store, ref, {'_restart_context': {'orca_down': True}})
        progress = state.get('restart_progress')
        mid = progress.get('message_id') if isinstance(progress, dict) else None
        result_mid = reply.get('message_id') if isinstance(reply, dict) else None
        if (isinstance(reply, dict) and reply.get('state') == 'sent'
                and type(result_mid) is int and result_mid > 0
                and type(mid) is int and mid > 0):
            if _delete_progress_message(store, mid, result_mid) in ('deleted', 'refused'):
                store.update_state(lambda s: s.pop('restart_progress', None)
                                   if (s.get('restart_progress') or {}).get('message_id') == mid else None)
        return reply
    except (OSError, ValueError, KeyError, st.StoreError):
        return None


class _RecoveryStopped(BaseException):
    """Raised on SIGTERM so a stopped recovery clears its running flag and exits cleanly."""


def _clear_running_state(store=None):
    try:
        store = st.Store() if store is None else store
        def _clear(state):
            row = state.get('orca_start')
            if isinstance(row, dict) and row.get('running') is True:
                row['running'] = False
                if row.get('status') == 'running':
                    row['status'] = 'stopped'
        store.update_state(_clear)
    except (OSError, ValueError, st.StoreError):
        pass


def main():
    rc = 0
    triggered = False

    def _on_term(_signum, _frame):
        raise _RecoveryStopped()

    previous_sigterm = signal.signal(signal.SIGTERM, _on_term)

    def _on_ready():
        nonlocal triggered, rc
        if not triggered:
            triggered = True
            try:
                _trigger_ready_recovery()
            except (OSError, ValueError, KeyError, st.StoreError) as error:
                print(f'Seat recovery failed: {type(error).__name__}: {error}', flush=True)
                rc = 1

    try:
        run(on_ready=_on_ready)
    except _RecoveryStopped:
        _clear_running_state()
        return 0
    except (OSError, ValueError, st.StoreError) as error:
        print(str(error))
        if not triggered:
            _notify_orca_down()
        rc = 1
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
    return rc
