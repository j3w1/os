"""Lean Orca maintenance-window resume manifest & hold helper (R4).

Preserves the exact on-disk manifest seal/schema (`ce-orca-resume/v1`) and the
full window/batch/hold/source_binding contract required by `om_orca_update.py`,
`om_orca_window.py`, `om_orca_maintenance.py`, `om_machine_update.py`,
`om_work/status.py`, and `om_orca.py`, without the deleted 1,800-LOC provider
screen-scraping recovery state machine.
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import hashlib
import json
import os
import pathlib
import re
import stat
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

import om_admin_store as st
import om_core as c
from om_orca_proc import Hold

SCHEMA = 'ce-orca-resume/v1'
ROOT = st.ROOT / 'orca-resume'
LIMIT = 8 * 1024 * 1024
WINDOW = re.compile(r'win-[0-9a-f]{12}\Z')
HANDLE = re.compile(r'term_[A-Za-z0-9-]{1,96}\Z')
ROLE_KINDS = frozenset({'director', 'lead'})
FENCE_CODES = frozenset({
    'stage_d_hold', 'administration_stopped', 'store_foreign',
    'administration_unavailable', 'identity_epoch_changed', 'identity_epoch_invalid',
})
IMMUTABLE = (
    'id', 'handle', 'incarnation', 'title', 'worktree', 'project', 'kind',
    'agent', 'model', 'effort', 'session', 'session_file', 'process',
    'binding', 'reference', 'provider_flags',
)
_BATCH: list[dict] = []
_OWNER_UID: int = 0


def _plain(value, limit: int = 512) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable() and '\0' not in value


def _entry_binding(item: dict) -> dict:
    return {key: item.get(key) for key in IMMUTABLE}


def coordinator_binding(item: dict) -> bool:
    """Return True when a manifest entry carries a complete captured Pod join."""
    binding = item.get('binding') or {}
    objective = binding.get('objective')
    return (
        item.get('kind') == 'coordinator'
        and isinstance(objective, dict)
        and set(objective) == {'repository', 'objective', 'worktree', 'branch', 'run'}
        and all(_plain(value) for value in objective.values())
        and objective['repository'] == c.OWNER + '/' + str(item.get('project'))
        and objective['worktree'] == item.get('worktree')
        and objective['run'] == binding.get('run')
        and not binding.get('classification_unknown')
    )


def _unique(pairs):
    if len({key for key, _ in pairs}) != len(pairs):
        raise Hold('record_duplicate_key')
    return dict(pairs)


def _directory(root, *, owner: int | None = None) -> int:
    owner = _OWNER_UID if owner is None else owner
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in pathlib.Path(root).parts[1:]:
            following = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = following
            info = os.fstat(fd)
            if info.st_uid != owner or info.st_mode & 0o022:
                raise Hold('record_parent_untrusted')
        return fd
    except BaseException:
        os.close(fd)
        raise


def root_folder() -> pathlib.Path:
    import om_orca_window
    return pathlib.Path(om_orca_window.ROOT).parent / 'orca-resume'


def _path(ident: str, root=None) -> pathlib.Path:
    if not isinstance(ident, str) or not WINDOW.fullmatch(ident):
        raise Hold('record_id_invalid')
    return pathlib.Path(root or root_folder()) / (ident + '.json')


def load(ident: str, *, root=None) -> dict:
    path = _path(ident, root)
    directory = _directory(path.parent)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != _OWNER_UID or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o600 or not 0 < info.st_size <= LIMIT):
                raise Hold('record_untrusted')
            raw = os.read(fd, LIMIT + 1)
        finally:
            os.close(fd)
    finally:
        os.close(directory)
    value = json.loads(raw, object_pairs_hook=_unique)
    if (value.get('schema') != SCHEMA or value.get('id') != ident
            or not isinstance(value.get('entries'), list) or len(value['entries']) > 1000
            or len({row['id'] for row in value['entries']}) != len(value['entries'])
            or value.get('seal') != st.digest([_entry_binding(row) for row in value['entries']])):
        raise Hold('record_invalid')
    if 'retirement' in value:
        receipt = value['retirement']
        import om_orca_window
        if (not isinstance(receipt, dict) or receipt.get('manifest') != ident
                or receipt.get('seal') != value['seal'] or receipt.get('handles') != _handles(value)
                or om_orca_window._instant(receipt.get('at')) is None
                or not _plain(receipt.get('runtime')) or not _plain(receipt.get('invocation'))
                or not isinstance(receipt.get('operator'), dict)
                or receipt['operator'].get('kind') not in ('owner', 'director', 'lead')):
            raise Hold('retirement_receipt_invalid')
    return value


def save(manifest: dict, *, root=None) -> None:
    path = _path(manifest['id'], root)
    fd = _directory(path.parent)
    os.close(fd)
    raw = st.canonical(manifest)
    if len(raw) > LIMIT:
        raise Hold('record_oversize')
    st.write_atomic(path, raw, mode=0o600)


def withdraw(operation: str, boot: str | None = None) -> None:
    """Remove what this reboot operation, or an earlier one that never ended this boot, saved about its seats.

    A version before `reboot_from` would read it, and after a later reboot it would tell of seats closed since. Found by
    its content, so a record whose writer failed after publishing it goes as well. `boot` is this boot as the step's
    plan recorded it, for when it cannot be read now."""
    root = root_folder()
    with contextlib.suppress(OSError):
        boot = st.boot_id() or boot
    for path in sorted(root.glob('win-*.json')):
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):     # Another record's fault is not ours.
            manifest = load(path.stem, root=root)
            if 'reboot_from' in manifest and (manifest.get('operation') == operation
                                              or boot and manifest['reboot_from'] == boot):
                path.unlink(missing_ok=True)


def _reboot_happened(manifest: dict) -> bool:
    """What a reboot saved says nothing until both boots are known and differ: its seats may still run."""
    if 'reboot_from' not in manifest:
        return True
    try:
        now = st.boot_id()
    except OSError:
        return False
    return bool(now and manifest['reboot_from']) and now != manifest['reboot_from']


def _manifests(root) -> list[dict]:
    import om_orca_window
    if not om_orca_window.present(root):
        return []
    directory = _directory(root)
    try:
        names = sorted(name for name in os.listdir(directory) if name.endswith('.json'))
    finally:
        os.close(directory)
    if len(names) > 1000:
        raise Hold('recovery_inventory_limit')
    return [manifest for name in names if _reboot_happened(manifest := load(name[:-5], root=root))]


def _manual_hold(item: dict) -> bool:
    return item.get('state') == 'held' and item.get('reason') == 'manual_resume'


def _entry_owed(item: dict) -> bool:
    return (
        item.get('state') not in ('verified', 'left_to_coordinator')
        and item.get('disposition') != 'duplicate'
        and not _manual_hold(item)
    )


def owed(manifest: dict) -> bool:
    return 'retirement' not in manifest and (
        manifest.get('ready') is None
        or bool(manifest.get('capture_error'))
        or any(_entry_owed(item) for item in manifest.get('entries') or ())
    )


def _handles(manifest: dict) -> list[str]:
    handles = [row.get('handle') for row in manifest['entries']]
    if any(not isinstance(handle, str) or not HANDLE.fullmatch(handle) for handle in handles):
        raise Hold('retirement_handle_invalid')
    return sorted(set(handles))


def _retirement_operator():
    import om_admin
    import om_admin_callers as callers
    import om_context
    import om_roles_thin as roles

    ctx = om_context.inspect(os.getpid())
    if ctx.get('euid') != 0 or ctx.get('no_new_privileges') != 0 or 'error' in ctx:
        raise Hold('retirement_caller_unverified')
    if ctx['mode'] != om_context.ORCA_OWNER:
        return dict(om_admin.owner_principal(), user=c.OWNER)

    records = roles.RoleRecords(st.Store())
    for row in records.rows():
        if row['role'] not in ROLE_KINDS or row['state'] != 'running' or not roles.settled_standing_role(row):
            continue
        try:
            observed = callers._verified_standing_caller(row, peer_pid=os.getpid(), checkpoint='retirement')
        except callers.Refused:
            continue
        if records.get(row['role'], row.get('project')) == row:
            return {'kind': row['role'], 'project': row.get('project'), 'run': row['run'],
                    'process': observed['process']}
    raise Hold('retirement_requires_owner_director_or_lead')


@contextlib.contextmanager
def _recovery_lock(root, *, create: bool, blocking: bool = False):
    directory = _directory(root)
    flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        try:
            fd = os.open('recovery.lock', flags | (os.O_CREAT if create else 0), 0o600, dir_fd=directory)
        except FileNotFoundError:
            if create:
                raise
            yield
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def retire_manifest(ident: str, *, apply: bool) -> str:
    """Preview or persist retirement using a fresh complete Orca terminal inventory."""
    import om_hold
    import om_orca_update as update
    import om_orca_window as windows

    root = root_folder()
    _path(ident, root)
    boundary = 'host.orca.retire-resume'
    with update.management() if apply else contextlib.nullcontext():
        operator = _retirement_operator()
        om_hold.assert_no_hold(boundary)
        if update.incomplete():
            raise Hold('retirement_update_in_progress')
        try:
            with _recovery_lock(root, create=apply):
                manifest = load(ident, root=root)
                if 'retirement' in manifest:
                    if apply:
                        directory = _directory(root)
                        try:
                            os.fsync(directory)
                        finally:
                            os.close(directory)
                    return 'already retired'
                events = [event for event in windows._events(windows.ROOT) if _window_id_hint(event) == ident]
                if len(events) != 1 or events[0]['bad'] or events[0]['stopped'] is None or events[0]['settled']:
                    raise Hold('retirement_requires_stopped_sealed_window')
                event = events[0]
                intent = event['intent']
                handles = _handles(manifest)
                captured_at = windows._instant(intent.get('captured_at'))
                stopped_at = windows._instant(event['stopped'].get('stopped_at'))
                live_handles = intent.get('live_handles')
                if (not windows._sealed_manifest(manifest, windows.event_handle(event))
                        or captured_at is None or stopped_at is None or stopped_at < captured_at
                        or (event['after'] is not None and windows.closed_window_times(event) is None)
                        or (intent.get('final_read') or {}).get('complete') is not True
                        or not isinstance(live_handles, list)
                        or (intent.get('agents_survive') is not True and any(handle not in handles for handle in live_handles))
                        or manifest.get('capture_error')
                        or any(row.get('state') == 'launching' for row in manifest['entries'])):
                    raise Hold('retirement_manifest_unverified')
                state, before = windows.service_state()
                status = windows._orca('status', '--environment', 'local')
                state_after, after = windows.service_state()
                runtime = windows._runtime(status)
                if (state != 'up' or state_after != 'up' or before != after
                        or status.get('ok') is not True or runtime is None or runtime == intent.get('old_runtime')):
                    raise Hold('retirement_runtime_unverified')
                om_hold.assert_no_hold(boundary)
                reply = windows._orca('terminal', 'list', '--environment', 'local',
                                      '--limit', str(windows.MAX_HANDLES))
                result = reply.get('result')
                if (reply.get('ok') is not True or windows._runtime(reply) != runtime
                        or not isinstance(result, dict) or not windows._complete(result)):
                    raise Hold('retirement_snapshot_incomplete')
                at = windows.utc(time.time())
                connected = {row['handle'] for row in result['terminals'] if row['connected']}
                if connected.intersection(handles):
                    raise Hold('retirement_handle_connected')
                if not apply:
                    return 'eligible (plan only)'
                manifest['retirement'] = {
                    'manifest': ident, 'seal': manifest['seal'], 'handles': handles, 'at': at,
                    'runtime': runtime, 'invocation': before['InvocationID'], 'operator': operator,
                }
                save(manifest, root=root)
                return 'retired'
        except BlockingIOError:
            raise Hold('retirement_manifest_write_in_progress') from None


def _window_id_hint(event: dict) -> str:
    intent = event.get('intent')
    if isinstance(intent, dict) and _plain(intent.get('id')):
        return intent['id']
    parts = pathlib.Path(str(event.get('path') or '')).name.split('.')
    if len(parts) == 4 and WINDOW.fullmatch(parts[1]):
        return parts[1]
    return 'unknown'


def _absent_in(parent: pathlib.Path, name: str) -> bool:
    try:
        fd = _directory(parent)
    except (OSError, Hold):
        return False
    try:
        os.lstat(name, dir_fd=fd)
        return False
    except FileNotFoundError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def _manifest_genuinely_absent(manifest_path: pathlib.Path) -> bool:
    """Return True only when the trusted store proves the manifest file does not exist."""
    try:
        info = os.lstat(manifest_path.parent)
    except FileNotFoundError:
        return _absent_in(manifest_path.parent.parent, manifest_path.parent.name)
    except OSError:
        return False
    return (not stat.S_ISLNK(info.st_mode) and stat.S_ISDIR(info.st_mode)
            and _absent_in(manifest_path.parent, manifest_path.name))


def _verified_successor_times(event: dict, manifest: dict | None):
    """Return closed_window_times(event) only when event is sealed to its own actual complete recovery manifest."""
    import om_orca_window
    if manifest is None or event.get('settled') is not None:
        return None
    times = om_orca_window.closed_window_times(event)
    if times is None:
        return None
    intent = event['intent']
    final_read = intent.get('final_read')
    if (not isinstance(final_read, dict) or final_read.get('complete') is not True
            or not isinstance(intent.get('live_handles'), list)):
        return None
    if (not om_orca_window._sealed_manifest(manifest, om_orca_window.event_handle(event))
            or manifest.get('capture_error') or manifest.get('recovery_owed')
            or not om_orca_window._text(manifest.get('ready'))
            or manifest.get('ready') == intent.get('old_runtime')):
        return None
    return times


def _valid_superseded_settlement(event: dict, events_by_id: dict, manifests_by_id: dict) -> bool:
    """Verify an existing settled part against its live verified closed successor and actual sealed manifest."""
    import om_orca_window
    settled, old_times = event.get('settled'), om_orca_window.closed_window_times(event)
    if (settled is None or old_times is None
            or not om_orca_window._valid_settled_record(settled, event['intent'], event['stopped'], event['after'])):
        return False
    succ_id = settled['superseded_by']
    succ_event, succ_manifest = events_by_id.get(succ_id), manifests_by_id.get(succ_id)
    succ_times = _verified_successor_times(succ_event, succ_manifest) if succ_event is not None else None
    return (succ_times is not None and old_times[2] < succ_times[0]
            and settled['successor'] == om_orca_window.successor_proof(succ_event, succ_manifest))


def _successor_for(event: dict, events_by_id: dict, manifests_by_id: dict):
    """Return the latest verified closed complete successor (event, manifest) strictly after event, or None."""
    import om_orca_window
    old_times = om_orca_window.closed_window_times(event)
    if old_times is None:
        return None
    old_id, best = event['intent']['id'], None
    for succ_id, succ_event in events_by_id.items():
        if succ_id == old_id:
            continue
        succ_manifest = manifests_by_id.get(succ_id)
        succ_times = _verified_successor_times(succ_event, succ_manifest)
        if succ_times is not None and old_times[2] < succ_times[0]:
            key = (succ_times[2], succ_times[0], succ_id)
            if best is None or key > best[0]:
                best = (key, succ_event, succ_manifest)
    return (best[1], best[2]) if best is not None else None


def _inspect_companions(events, manifests, *, root=None, allow_plan: bool = False, clock=time.time) -> list:
    """Verify the entire companion history and, when allow_plan is True, preflight all settled candidates."""
    import om_orca_window
    root = pathlib.Path(root or root_folder())
    manifests_by_id: dict[str, dict] = {}
    for manifest in manifests:
        if not isinstance(manifest, dict) or not _plain(manifest.get('id')) or manifest['id'] in manifests_by_id:
            raise om_orca_window.Unknown(f'Session recovery is unverified or ambiguous in {root}.')
        manifests_by_id[manifest['id']] = manifest
    events_by_id: dict[str, dict] = {}
    for event in events:
        path, ident = str(event.get('path') or om_orca_window.ROOT), _window_id_hint(event)
        intent = event.get('intent')
        win_id = intent.get('id') if isinstance(intent, dict) else None
        if event.get('bad') or not isinstance(win_id, str) or not WINDOW.fullmatch(win_id):
            raise om_orca_window.Unknown(
                f'Session recovery for Orca window {ident} is unverified: its recorded window part '
                f'is unreadable or malformed. Check with sudo ls -la {path} and sudo cat {path}, '
                'then orca-ide terminal list --json.'
            )
        if win_id in events_by_id:
            raise om_orca_window.Unknown(
                f'Session recovery for Orca window {win_id} is ambiguous: duplicate window records exist. '
                f'Check with sudo ls -la {path}, then orca-ide terminal list --json.'
            )
        events_by_id[win_id] = event
    now, planned = (clock() if allow_plan else None), []
    for event in events:
        path, ident = str(event.get('path') or om_orca_window.ROOT), _window_id_hint(event)
        if event.get('stopped') is None and event.get('after') is None:
            if event.get('settled') is not None:
                raise om_orca_window.Unknown(
                    f'Session recovery for Orca window {ident} is ambiguous: an unstopped window carries a settled record.'
                )
            continue
        if event.get('stopped') is None:
            raise om_orca_window.Unknown(
                f'Session recovery for Orca window {ident} is unverified: its stop record is missing. '
                f'Check with sudo ls -la {path}, then orca-ide terminal list --json.'
            )
        handle = om_orca_window.event_handle(event)
        manifest, manifest_path = manifests_by_id.get(handle['id']), _path(handle['id'], root)
        if manifest is not None:
            if not om_orca_window._sealed_manifest(manifest, handle):
                raise om_orca_window.Unknown(
                    f'Session recovery for Orca window {handle["id"]} is unverified: its recovery manifest '
                    f'does not match the sealed window record. Check with sudo cat {path} and '
                    f'sudo cat {manifest_path}, then orca-ide terminal list --json.'
                )
            if event.get('settled') is not None:
                raise om_orca_window.Unknown(
                    f'Session recovery for Orca window {handle["id"]} is ambiguous: both a settled record '
                    f'and a recovery manifest exist. Check with sudo ls -la {path} {manifest_path}.'
                )
            continue
        if event.get('settled') is not None:
            if (_manifest_genuinely_absent(manifest_path)
                    and _valid_superseded_settlement(event, events_by_id, manifests_by_id)):
                continue
            raise om_orca_window.Unknown(
                f'Session recovery for Orca window {handle["id"]} is unverified: its settled record '
                f'is not backed by a verified later closed window with a complete recovery manifest. '
                f'Check with sudo ls -la {path} {manifest_path}, then orca-ide terminal list --json.'
            )
        if allow_plan and _manifest_genuinely_absent(manifest_path):
            successor = _successor_for(event, events_by_id, manifests_by_id)
            if successor is not None:
                planned.append(
                    om_orca_window.prepare_settled_record(event, successor[0], successor[1], clock=lambda: now)
                )
                continue
        raise om_orca_window.Unknown(
            f'Session recovery for Orca window {handle["id"]} is unverified: its required sealed '
            f'recovery manifest is missing. Check with sudo ls -la {path} {manifest_path} and '
            f'sudo cat {manifest_path}, then orca-ide terminal list --json.'
        )
    return planned


def verify_window_companions(events, manifests, *, root=None) -> None:
    """Fail closed unless every stopped or completed window has its exact sealed companion.

    Every stopped or completed window must bind to its readable, sealed companion manifest unless
    `resume-owed apply` recorded a valid write-once `settled` window part binding a closed older
    window (with a genuinely absent manifest) to a later verified closed window sealed to its own
    actual complete recovery manifest. Only intent-only records (stopped is None and after is None,
    where no stop happened) have no compulsory companion.
    """
    _inspect_companions(events, manifests, root=root, allow_plan=False)


def has_owed(*, events=None) -> bool:
    """Whether any protected manifest still needs a verified recovery outcome."""
    root = root_folder()
    manifests = _manifests(root)
    if events is not None:
        verify_window_companions(events, manifests, root=root)
    return any(owed(manifest) for manifest in manifests)


def recovery_unknown(window: dict, root=None):
    import om_orca_window
    return om_orca_window.Unknown(
        'Session recovery for Orca window ' + str(window.get('id')) + ' is unverified: its '
        'recovery record is missing or unreadable. Check with sudo cat '
        + str(_path(window.get('id'), root or ROOT)) + ', then orca-ide terminal list --json.'
    )


def capture_coordinators(native, *, diagnostics=None, reboot=False):
    """What the coming stop's manifest seals about live seats: {terminal: each open objective's Coordinator, Run, session}.

    Director and leads need nothing sealed; they come back from their role records. When `diagnostics` (a dict) is
    supplied, it records why nothing was captured. A `reboot` also refuses a launch record that is not clearly the seat's."""
    import om_coordinator_launch as launch

    found = None if diagnostics is None else diagnostics.setdefault('coordinators', {})
    try:
        captured = launch.sealed_coordinator_evidence(native, diagnostics=found, **({'strict': True} if reboot else {}))
        if found is not None and not found:
            if captured:
                found.update(status='ok', captured=len(captured))
            else:
                found.update(status='empty', reason='no_sealed_coordinators', captured=0)
        return captured
    except (AttributeError, KeyError, OSError, TypeError, ValueError, st.StoreError) as error:
        if found is not None:
            found.update(status='error', reason=f'{type(error).__name__}: {error}', captured=0)
        return {}


def capture(window: dict | None, intent: dict, *, native=None, root=None, lead_settings=None,
            capture_diagnostics=None, terminal_meta=None) -> str | None:
    """Seal a minimal maintenance-window manifest at the authorized stop boundary."""
    if window is None:
        return None
    if intent.get('effect') == 'reboot' and not intent.get('boot_id'):
        raise Hold('reboot_boot_unknown')       # Nothing could tell later whether that reboot has happened.
    root = pathlib.Path(root or root_folder())
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = _directory(root)
    os.close(fd)
    handles = [] if intent.get('agents_survive') is True else (intent.get('live_handles') or [])
    entries = []
    for handle in handles:
        meta = (terminal_meta or {}).get(handle)
        meta = meta if isinstance(meta, dict) else {}
        entries.append({
            'id': hashlib.sha256(str(handle).encode()).hexdigest()[:24],
            'handle': handle,
            'incarnation': None,
            'title': meta['title'] if _plain(meta.get('title')) else str(handle),
            'worktree': meta['worktree'] if _plain(meta.get('worktree')) else None,
            'project': None,
            'kind': 'agent',
            'agent': None,
            'model': None,
            'effort': None,
            'session': None,
            'session_file': None,
            'process': None,
            'binding': {},
            'provider_flags': [],
            'reference': 'orca-' + str(intent.get('id', 'win'))[4:] + '-' + hashlib.sha256(str(handle).encode()).hexdigest()[:16],
            'state': 'held',
            'attempts': 0,
            'launch': None,
            'send': None,
            'reason': 'manual_resume',
        })
    for entry in entries:
        evidence = (lead_settings or {}).get(entry['handle'])
        if evidence:
            process = evidence['process']
            started = (intent.get('processes') or {}).get(str(process['pid']))
            if (intent.get('final_read', {}).get('complete') is True and started is not None
                    and str(started) == process['start_ticks']
                    and evidence['binding']['runtime']['orca_runtime'] == intent.get('old_runtime')):
                entry.update(evidence)
    manifest = {
        'schema': SCHEMA,
        'id': window['id'],
        'window': dict(window),
        'authorization': intent.get('authorization'),
        'operation': intent.get('operation'),
        'store_instance': intent.get('store_instance'),
        'epoch': (intent.get('authorization') or {}).get('epoch'),
        'entries': entries,
        'notice': None,
        'captured_at': time.time(),
        'ready': None,
    }
    if intent.get('effect') == 'reboot':
        manifest['reboot_from'] = intent['boot_id']
    if capture_diagnostics is not None:
        manifest['capture_diagnostics'] = copy.deepcopy(capture_diagnostics)
    manifest['seal'] = st.digest([_entry_binding(row) for row in manifest['entries']])
    save(manifest, root=root)
    return manifest['id']


def defer(window, runtime) -> bool:
    if not _BATCH:
        return False
    _BATCH[0][window['id'] if window is not None else 'owed'] = (copy.deepcopy(window), runtime)
    return True


@contextlib.contextmanager
def batch(*, host_operation=None):
    outer = not _BATCH
    if outer:
        _BATCH.append({})
    try:
        yield
    finally:
        if outer:
            pending = _BATCH.pop()
            if pending:
                import om_orca
                import om_orca_window
                try:
                    if host_operation:
                        import om_orca_update

                        state, before = om_orca_window.service_state()
                        if state != 'up' or om_orca_update.incomplete():
                            raise Hold('runtime_unverified')
                    runtime = om_orca.latest_ready()['runtimeId']
                    status = om_orca.status(allow_pending=False)
                    if not status.get('inspected') or status.get('errors') or status.get('limitations'):
                        raise Hold('runtime_unverified')
                    if host_operation:
                        state, after = om_orca_window.service_state()
                        if state != 'up' or after['InvocationID'] != before['InvocationID']:
                            raise Hold('runtime_unverified')
                    for window, _ in pending.values():
                        if window is None:
                            continue
                        if not om_orca_window.after(window, runtime) and host_operation:
                            raise Hold('window_readiness_unverified')
                    if 'owed' in pending:
                        om_orca_window.settle_start(runtime)
                except Exception:
                    hold_owed('final_runtime_unverified')


def restore_owed(window, runtime, *, native=None, root=None):
    """Mark sealed maintenance-window manifests ready once Orca restarts cleanly."""
    import om_orca_window
    root = pathlib.Path(root or root_folder())
    if not om_orca_window.present(root):
        if window:
            raise recovery_unknown(window, root)
        return None
    # Readiness writes must survive a concurrent retirement proof of another window.
    with _recovery_lock(root, create=True, blocking=True):
        manifests = sorted(
            (value for value in _manifests(root)
             if (window and value['id'] == window['id']) or owed(value)),
            key=lambda value: (value.get('captured_at', 0), value['id']),
        )
        if window and not any(value['id'] == window['id'] for value in manifests):
            raise recovery_unknown(window, root)
        manifests = [value for value in manifests if 'retirement' not in value]
        if not manifests:
            return None
        for manifest in manifests:
            manifest['ready'] = runtime
            manifest.pop('recovery_owed', None)
            save(manifest, root=root)
        return next((m for m in manifests if window and m['id'] == window['id']), manifests[-1])


def restore(window, runtime, *, native=None, root=None):
    return restore_owed(window, runtime, native=native, root=root)


def hold_owed(reason: str, *, native=None, root=None) -> None:
    """Record per-manifest recovery owed when stop-only or activation failed."""
    import om_orca_window
    root = pathlib.Path(root or root_folder())
    if not om_orca_window.present(root):
        return None
    with _recovery_lock(root, create=True, blocking=True):
        records = sorted((value for value in _manifests(root) if 'retirement' not in value),
                         key=lambda value: (value.get('captured_at', 0), value['id']))
        manifests = [m for m in records if owed(m)]
        current_stop = records[-1]['id'] if records else None
        for manifest in manifests:
            manifest.update(ready=None, recovery_owed=True, recovery_stop=current_stop)
            for item in manifest.get('entries') or ():
                if item.get('state') not in ('verified', 'unknown', 'launching') and not _manual_hold(item):
                    item.update(state='held', reason=reason)
            save(manifest, root=root)


def _manifest_path_hint(manifest: dict, root: pathlib.Path) -> str:
    ident = manifest.get('id')
    if _plain(ident):
        return str(root / f'{ident}.json')
    return str(root)


def _entry_next_step(manifest: dict, item: dict, root: pathlib.Path) -> str:
    kind = item.get('kind')
    if kind == 'director':
        return 'sudo omctl tasks roles director bring-back apply --json'
    if kind == 'lead' and _plain(item.get('project')):
        return f"sudo omctl tasks roles lead {item['project']} bring-back apply --json"
    return f"inspect {_manifest_path_hint(manifest, root)} (see docs/agents/ROLES.md#orca-restart-and-reboot-recovery)"


def manifest_binding_state(manifests: list[dict]) -> str:
    """Classify unsettled protected resume manifests as 'empty', 'bindingless', or 'bound' without mutating them."""
    active = [m for m in manifests if owed(m)]
    if not active or all(not (m.get('entries') or ()) for m in active):
        return 'empty'
    for manifest in active:
        for item in manifest.get('entries') or ():
            binding = item.get('binding')
            if item.get('kind') in ROLE_KINDS and isinstance(binding, dict) and bool(binding):
                return 'bound'
    return 'bindingless'


def _role_command(role: str, project: str | None, action: str = 'bring-back') -> str:
    if role == 'director':
        return f'sudo omctl tasks roles director {action} apply --json'
    return f'sudo omctl tasks roles lead {project} {action} apply --json'


def _satisfied_prior_role_handles(store) -> set[tuple[str, str | None]]:
    """Prior-boot role handles whose standing role record is already verified running on the current boot."""
    from om_roles_thin import RoleRecords
    current_boot = st.boot_id()
    satisfied: set[tuple[str, str | None]] = set()
    try:
        rows = RoleRecords(store).rows()
    except (OSError, ValueError, st.StoreError):
        return satisfied
    for row in rows:
        if row.get('state') != 'running' or row.get('boot_id') != current_boot:
            continue
        for entry in row.get('runtime_history') or ():
            if not isinstance(entry, dict):
                continue
            prior = entry.get('prior') if isinstance(entry.get('prior'), dict) else {}
            handle = prior.get('terminal')
            prior_boot = prior.get('boot_id')
            if isinstance(handle, str) and HANDLE.fullmatch(handle) and prior_boot and prior_boot != current_boot:
                satisfied.add((handle, prior.get('orca_runtime')))
    return satisfied


def _entry_satisfied_by_boot_role(manifest: dict, item: dict, satisfied: set[tuple[str, str | None]]) -> bool:
    """Read-only check: True only for a pre-boot bindingless handle matching an already-resumed standing role."""
    binding = item.get('binding')
    if not satisfied or (isinstance(binding, dict) and bool(binding)):
        return False
    handle = item.get('handle')
    if not isinstance(handle, str):
        return False
    window = manifest.get('window') if isinstance(manifest.get('window'), dict) else {}
    current_boot = st.boot_id()
    if manifest.get('boot_id') == current_boot or window.get('boot_id') == current_boot:
        return False
    old_rt = window.get('old_runtime')
    for prior_handle, prior_rt in satisfied:
        if prior_handle != handle:
            continue
        if old_rt and prior_rt and old_rt != prior_rt:
            continue
        return True
    return False


def _deferred_from(manifests: list[dict], root: pathlib.Path, *, store=None) -> list[tuple[str, str]]:
    role_store = store or st.Store(root.parent)
    satisfied = _satisfied_prior_role_handles(role_store) if manifests else set()
    left = []
    for manifest in manifests:
        if not owed(manifest):
            continue
        path_hint = _manifest_path_hint(manifest, root)
        ident = manifest.get('id') if _plain(manifest.get('id')) else 'window'
        if manifest.get('capture_error'):
            left.append((f"{ident} (capture_error: {manifest['capture_error']})", f"inspect {path_hint}"))
        if manifest.get('ready') is None:
            left.append((f"{ident} (readiness_pending)", f"inspect {path_hint}"))
        bindingless = manifest_binding_state([manifest]) == 'bindingless'
        for item in manifest.get('entries') or ():
            if _entry_owed(item):
                if bindingless and _entry_satisfied_by_boot_role(manifest, item, satisfied):
                    continue
                title = f"{item.get('title') or item.get('handle') or item.get('id') or 'entry'} ({item.get('reason') or item.get('state') or 'held'})"
                left.append((title, _entry_next_step(manifest, item, root)))
    return left


def _manual_holds_from(manifests: list[dict], root: pathlib.Path) -> list[tuple[str, str]]:
    held = []
    for manifest in manifests:
        if 'retirement' in manifest:
            continue
        path_hint = _manifest_path_hint(manifest, root)
        for item in manifest.get('entries') or ():
            if item.get('disposition') != 'duplicate' and _manual_hold(item):
                title = f"{item.get('title') or item.get('handle') or item.get('id') or 'entry'} (manual_resume)"
                held.append((title, path_hint))
    return held


def settlement(*, root=None, window_root=None, settle: bool = False, settled: list | None = None,
               clock=time.time, store=None) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Read one snapshot of windows and manifests, preflight/settle superseded absent manifests if requested, and verify."""
    import om_orca_window
    root = pathlib.Path(root or root_folder())
    window_root = pathlib.Path(window_root or om_orca_window.ROOT)
    events = om_orca_window._events(window_root)
    manifests = _manifests(root)
    planned = _inspect_companions(events, manifests, root=root, allow_plan=settle, clock=clock)
    if planned:
        for handle, settled_path, fields, record in planned:
            om_orca_window.write_settled_record(handle, fields)
            if settled is not None:
                settled.append({
                    'id': record['id'],
                    'superseded_by': record['superseded_by'],
                    'reason': record['reason'],
                    'path': str(settled_path),
                    'record': record,
                })
        events = om_orca_window._events(window_root)
        verify_window_companions(events, manifests, root=root)
    return _deferred_from(manifests, root, store=store), _manual_holds_from(manifests, root)


def _check_stage_d_fence(boundary):
    import om_hold
    try:
        om_hold.assert_no_hold(boundary)
    except Exception:
        raise Hold('stage_d_hold') from None


def _check_boot_effect_fence(store, *, admin=None, expected_epoch: int | None = None,
                             require_admin: bool = True, boundary: str = 'host.orca.resume-owed') -> int | None:
    """Enforce Maintenance hold and administrator store readiness/mode/epoch before boot-resume effects."""
    _check_stage_d_fence(boundary)
    if not require_admin:
        return None
    if store.foreign():
        raise Hold('store_foreign')
    if admin is not None and not admin.ready():
        raise Hold('administration_unavailable')
    state = store.state()
    if state.get('mode') != 'normal':
        raise Hold('administration_stopped')
    epoch = state.get('epoch')
    if type(epoch) is not int or epoch <= 0:
        raise Hold('identity_epoch_invalid')
    if expected_epoch is not None and epoch != expected_epoch:
        raise Hold('identity_epoch_changed')
    return epoch


def check_no_restored_role_session(adapter, worktree: str, *, readable: bool = False) -> None:
    """Reuse #883's `orca agent list --worktree path:<wt> --json` check so boot resume never launches beside a restored/sleeping session.

    With `readable` only the list itself must be whole, whatever it names: asked before a tab of the seat is touched."""
    import om_resume_stopped as rs
    from om_roles_thin import RoleProblem

    listed = False

    def _run_cmd(argv: list[str], timeout: int = 10) -> tuple[int, str, str]:
        nonlocal listed
        words = [arg for arg in argv[1:] if arg != '--json']
        try:
            reply = adapter.orca(*words)
        except Exception as exc:
            return (1, '', str(exc))
        if not isinstance(reply, dict):
            return (1, '', 'invalid_orca_reply')
        listed = reply.get('ok') is True
        return (0 if listed else 1, json.dumps(reply), '')

    env = rs.ResumeStoppedEnv(run_cmd=_run_cmd)
    try:
        rs._check_worktree_agent_sessions_dead(pathlib.Path(worktree), env)
    except rs.ResumeStoppedRefused as refused:
        if refused.code == 'restart_held_sleeping_session':
            if readable:
                return
            sid = (refused.detail or {}).get('session_id') or 'session'
            state = (refused.detail or {}).get('state') or 'asleep'
            raise RoleProblem(
                'held', 'restored_session_present',
                f'Orca already has a restored or sleeping session ({sid}, state={state}) in {worktree}; '
                'never launching beside it. Inspect or wake the existing session instead.',
            ) from None
        # An incomplete list is complete a moment later, so the next pass looks again. A refusal stays an answer.
        raise RoleProblem(
            'waiting' if listed and refused.code == 'orca_agent_list_unavailable' else 'held', 'restored_session_check_unverified',
            f'Could not verify Orca agent sessions for {worktree} before boot bring-back ({refused.code}).',
        ) from None


def _begun_coordinators(store, start) -> dict:
    """The Runs whose waiting coordinator an earlier try after this Orca start had begun with, and how to save one.

    It is saved before the first close and stays until the seat is back, whatever stops a try. Without it the next try
    would take the tab that the recovery closed itself for one that somebody closed."""
    if not start:
        return {}
    this = {'boot_id': st.boot_id(), 'start': start}

    def runs(state):
        saved = state.get('coordinators_begun')
        same = isinstance(saved, dict) and {key: saved.get(key) for key in this} == this
        return set(saved['runs']) if same and isinstance(saved.get('runs'), list) else set()

    def note(run, *, back=False):
        store.update_state(lambda state: state.update(coordinators_begun=dict(
            this, runs=sorted(runs(state) - {run} if back else runs(state) | {run}))))

    return {'begun': runs(store.state()), 'note_begun': note}


def _item_handles(item: dict) -> set[str]:
    return {handle for handle in (item.get('old_handle'), item.get('handle')) if isinstance(handle, str) and handle}


def recovery_items(summary: dict) -> list[dict]:
    """Every recovered seat with the outcome OS can stand behind, for the report and the manifests alike.

    A seat that needs proof (each standing role, each Coordinator said to be back, and any other seat that reports
    `fenced` or `associated`) is BACK or FRESH only with both, so an older receipt row that never recorded them is held. One terminal cannot bring two seats back, so a shared handle holds them. An outcome nobody
    defined is held too. Skipped seats are left out."""
    rows = [(bucket == 'roles' or bucket == 'coordinators' and item.get('status') in ('back', 'reused')
             or 'fenced' in item or 'associated' in item, item)
            for bucket in ('roles', 'analysts', 'coordinators')
            for item in (summary.get(bucket) or {}).get('items') or ()
            if isinstance(item, dict) and item.get('status') != 'skipped']
    claims: dict[str, int] = {}
    for _, item in rows:
        for handle in _item_handles(item):
            claims[handle] = claims.get(handle, 0) + 1
    settled = []
    for needs_proof, item in rows:
        item, status = dict(item, needs_proof=needs_proof), item.get('status')
        if status != 'held':
            if any(claims[handle] > 1 for handle in _item_handles(item)):
                item.update(status='held', code='ambiguous_handle',
                            message='Two recovered seats claim the same terminal.')
            elif status not in ('back', 'reused', 'fresh', 'launched'):
                item.update(status='held', code=item.get('code') or str(status or 'outcome_unknown'))
            elif needs_proof and not (item.get('fenced') is True and item.get('associated') is True):
                item.update(status='held', code='unassociated' if item.get('fenced') is True else 'unfenced')
        settled.append(item)
    return settled


def _hold_entry(entry: dict, code: str, detail: str) -> bool:
    """Record why a captured seat is not back, keeping its manual_resume disposition. True when that changed it.

    Verifying an entry replaced that disposition, and every captured entry starts with it, so a demotion restores it."""
    before = dict(entry)
    if entry.get('state') == 'verified':
        entry['reason'] = 'manual_resume'
    entry.update({'state': 'held', 'hold_reason' if entry.get('reason') == 'manual_resume' else 'reason': code},
                 **({'detail': detail} if detail else {}))
    for settled in ('recovered_handle', 'disposition'):
        entry.pop(settled, None)
    return entry != before


def reconcile_manifest_entries(summary: dict, *, root=None, manifest_id: str | None = None) -> dict:
    """Update exact matching ready, unretired manifest entries with BACK/FRESH/HELD outcomes.

    An item with a `capture` answers only for that manifest: a later capture of the same terminal is not its own."""
    import om_orca_window

    m_root = pathlib.Path(root or root_folder())
    if not om_orca_window.present(m_root):
        return {'ok': True, 'updated': 0}
    claims: dict[str, list[dict]] = {}
    for item in recovery_items(summary):
        for handle in _item_handles(item):
            claims.setdefault(handle, []).append(item)
    updated = 0
    with _recovery_lock(m_root, create=True, blocking=True):
        manifests = [
            m for m in sorted(_manifests(m_root), key=lambda m: (m.get('captured_at', 0), m['id']), reverse=True)
            if 'retirement' not in m and m.get('ready')
            and (manifest_id is None or m['id'] == manifest_id)
        ]
        settled_handles: set[str] = set()
        for manifest in manifests:
            changes = 0
            for entry in manifest.get('entries') or ():
                handle = entry.get('handle')
                if not isinstance(handle, str) or handle in settled_handles:
                    continue
                claimed = claims.get(handle, [])
                # A seat answers for the terminal it had before recovery. Two claims on one terminal answer for neither.
                item = claimed[0] if len(claimed) == 1 and handle == (
                    claimed[0].get('old_handle') or claimed[0].get('handle')) and (
                    claimed[0].get('capture', manifest['id']) == manifest['id']) else None
                shared = len(claimed) > 1
                verified = entry.get('state') == 'verified'
                if shared:
                    changes += _hold_entry(entry, 'ambiguous_handle', 'Two recovered seats claim this terminal.')
                elif verified and not (item and item['needs_proof'] and item['status'] == 'held'):
                    continue
                elif item and item['status'] == 'held':
                    changes += _hold_entry(entry, item.get('code') or 'held', item.get('message') or '')
                elif item:
                    entry.update(state='verified', reason=item.get('code') or item['status'],
                                 **({'recovered_handle': item['handle']} if item.get('handle') else {}))
                    for stale in ('hold_reason', 'detail'):
                        entry.pop(stale, None)
                    changes += 1
                else:
                    continue
                settled_handles.add(handle)
            if changes:
                save(manifest, root=m_root)
                updated += changes
    return {'ok': True, 'updated': updated}


def _role_key(row: dict) -> tuple[str | None, str | None]:
    role = row.get('role')
    return role, row.get('project') or ('os' if role == 'director' else None)


def _boot_role_row(role: str, project: str | None, record: dict, proof: dict, code: str, old_handle) -> dict:
    """One role that is back, for this boot's receipt."""
    return {'role': role, 'project': project, 'code': code, 'terminal': record.get('terminal'),
            'run': record.get('run'), 'old_handle': old_handle,
            'fenced': proof['fenced'], 'associated': proof['associated']}


def _capture_order(manifest: dict) -> tuple:
    return manifest.get('captured_at', 0), manifest['id']


def _captured_in(handle, manifests: list[dict]) -> str | None:
    """The manifest whose entry for this terminal a recovery settles: the newest usable one, ready before unready."""
    found = [manifest for manifest in manifests if handle and 'retirement' not in manifest
             and any(entry.get('handle') == handle for entry in manifest.get('entries') or ())]
    return max(found, key=lambda manifest: (bool(manifest.get('ready')), *_capture_order(manifest)))['id'] if found else None


def _recovered_from(row: dict, earlier: dict | None, manifests: list[dict]) -> tuple[str | None, str | None]:
    """The terminal a role's recovery started from, and the manifest that captured it. Its outcome goes to that entry.

    The first pass moves the role's record to a new terminal, so a later pass reads the old one from what the first
    saved. A pass that was killed before it could save leaves it in the record's own history."""
    import om_roles_thin as rt

    handle = row.get('terminal')
    if capture := _captured_in(handle, manifests):
        return handle, capture
    if earlier and earlier.get('old_handle'):
        return earlier['old_handle'], earlier['capture'] if 'capture' in earlier else _captured_in(
            earlier['old_handle'], manifests)
    former = [before['terminal'] for before in rt._former_terminals(row)[-1:]]
    capture = _captured_in(former[0], manifests) if former else None
    return (former[0], capture) if capture else (handle, None)


def _boot_role_item(row: dict, *, owed: bool) -> dict:
    """A boot receipt row as a seat recovery item."""
    import om_roles_thin as rt

    return {'role': row['role'], 'project': row.get('project'), 'label': rt.label(row['role'], row.get('project')),
            'status': 'held' if owed else 'back', 'code': row.get('code') or ('owed' if owed else 'resumed'),
            'old_handle': row.get('old_handle'),
            **{key: row[key] for key in ('fenced', 'associated', 'seconds', 'run') if key in row},
            **({'handle': row['terminal']} if row.get('terminal') else {}),
            **({'message': row.get('message') or '', 'fallback': row.get('command') or ''} if owed else {})}


def _unrecovered_manual_tabs(m_root: pathlib.Path, *, claimed_handles: set[str]) -> list[dict]:
    """Read-only list of unrecovered manual_resume tabs from the latest ready manifest, named by title/worktree."""
    import om_orca_window

    if not om_orca_window.present(m_root):
        return []
    try:
        manifests = [m for m in sorted(_manifests(m_root), key=_capture_order, reverse=True)
                     if 'retirement' not in m and m.get('ready')]
    except (Hold, OSError, ValueError):
        return []
    if not manifests:
        return []
    tabs = []
    for entry in manifests[0].get('entries') or ():
        handle = entry.get('handle')
        if (not isinstance(handle, str) or handle in claimed_handles
                or not _manual_hold(entry) or entry.get('disposition') == 'duplicate'
                or entry.get('hold_reason')):
            continue
        title = entry.get('title') if _plain(entry.get('title')) else handle
        worktree = entry.get('worktree') if _plain(entry.get('worktree')) else None
        tabs.append({'handle': handle, 'title': title, **({'worktree': worktree} if worktree else {})})
    return tabs


def receipt_summary(receipt: dict) -> dict:
    """A receipt, or a pass's reply, as the summary the report, the message and the manifests read."""
    parts = {key: receipt.get(key) or {} for key in ('analysts', 'coordinators')}
    back, owed = receipt.get('resumed') or (), receipt.get('owed') or ()
    out = dict(parts, ok=not owed and all(part.get('ok', True) for part in parts.values()), roles={
        'ok': not owed, 'errors': [], 'items': [*(_boot_role_item(row, owed=False) for row in back),
                                                *(_boot_role_item(row, owed=True) for row in owed)]})
    if receipt.get('manual_tabs'):
        out['manual_tabs'] = list(receipt['manual_tabs'])
    return out


def _window_manifest_state(m_root: pathlib.Path) -> tuple[list[dict], list[dict], bool]:
    """Return (ready_held, unready_held, manifest_error) for unretired stop manifests holding entries."""
    ready_held, unready_held = [], []
    try:
        manifests = _manifests(m_root)
    except (Hold, OSError, ValueError):
        return [], [], True
    for manifest in manifests:
        if 'retirement' in manifest:
            continue
        if not any(e.get('state') == 'held' for e in (manifest.get('entries') or ())):
            continue
        if manifest.get('ready'):
            ready_held.append(manifest)
        else:
            unready_held.append(manifest)
    return ready_held, unready_held, False


def _same_boot_manifest_contexts(rows: list[dict], ready_held: list[dict], current_boot: str) -> dict[tuple, dict]:
    """Build guarded standing-role recovery contexts for same-boot roles captured by a ready stop manifest."""
    contexts: dict[tuple, dict] = {}
    ordered = sorted(ready_held, key=lambda m: (m.get('captured_at', 0), m.get('id', '')), reverse=True)
    for row in rows:
        if row.get('state') != 'running' or row.get('boot_id') != current_boot:
            continue
        role, project = _role_key(row)
        if role not in ('director', 'lead'):
            continue
        handle, old_rt = row.get('terminal'), row.get('orca_runtime')
        for manifest in ordered:
            new_rt = manifest.get('ready')
            if not new_rt or old_rt == new_rt:
                continue
            win_old_rt = (manifest.get('window') or {}).get('old_runtime')
            captured = any(entry.get('state') == 'held' and handle and entry.get('handle') == handle
                           for entry in manifest.get('entries') or ())
            if not captured and (not old_rt or win_old_rt != old_rt):
                continue
            contexts[(role, project)] = {'role': role, 'project': project, 'runtime': new_rt}
            break
    return contexts


def resume_boot_owed(store=None, *, admin=None, native=None, retry: bool = False, manifest_root=None,
                     use_management_lock: bool = True, boundary: str = 'host.orca.resume-owed', start=None,
                     on_item=None, before_coordinators=None, deadline=None, skip_labels=frozenset()) -> dict:
    """Bring every running seat back after an Orca start, named by its InvocationID (`start`).

    The Director comes first, then the leads one by one, then the Analysts one by one and beside them the coordinators,
    four at once (om_coordinator_launch). Each kind has one way back, and every pass takes it for every seat: a seat
    whose own process runs with our settings and holds its Run is only read, any other one is started. What an earlier
    pass saved never decides that. No other tab is closed, a seat that cannot be proved is held and named, and no
    seat is invented. `on_item` hears of each seat as soon as it is settled.

    `retry` runs again after a finished pass. Only by hand may a role get a second /exit in one Orca start."""
    import om_admin
    import om_coordinator_launch as coord_mod
    import om_orca_maintenance as om_mod
    import om_orca_update
    import om_roles_thin as rt
    from om_admin_fam_pod import Native as PodNative

    m_root = pathlib.Path(manifest_root) if manifest_root is not None else root_folder()
    if store is None:
        resolved_admin = admin() if callable(admin) else admin
        store = resolved_admin.store if resolved_admin is not None else st.Store(m_root.parent, anchor=st.ANCHOR)
    else:
        resolved_admin = None if callable(admin) else admin
    current_boot, trigger = st.boot_id(), None
    resumed, owed_rows, skipped, waiting_seats = [], [], [], []

    def _reply(status: str, reason: str | None = None, **more) -> dict:
        return dict({'status': status, 'boot_id': current_boot, 'trigger': trigger, 'resumed': list(resumed),
                     'owed': list(owed_rows), 'skipped': list(skipped)},
                    **({'reason': reason} if reason is not None else {}), **more)

    def finished_pass(rows) -> tuple[dict, dict | None]:
        """(What earlier passes of this Orca start saved, the reply when they leave nothing to do)."""
        saved = store.state().get('boot_resume')
        if not isinstance(saved, dict) or (saved.get('boot_id'), saved.get('start')) != (current_boot, start):
            saved = {}
        ready_held, unready_held, unreadable = _window_manifest_state(m_root)
        if (retry or saved.get('completed') is not True or ready_held
                or any(rt._pending_fence(row) for row in rows)):
            return saved, None      # An unreadable captured file stops no seat: its own record names it.
        if unreadable:
            return saved, _reply('deferred', 'manifest_unavailable')
        return saved, _reply('deferred', 'manifest_ready_pending') if unready_held else dict(saved, status='already_ran')

    records = rt.RoleRecords(store)
    try:
        _check_boot_effect_fence(store, require_admin=False, boundary=boundary)
        # This first read only decides whether there is anything to do. The one under the management lock is the authority.
        with contextlib.suppress(OSError, ValueError, st.StoreError):
            rows = records.rows()
            if store.foreign():     # Administration is not set up here. A role that runs all the same is refused below.
                if not any(row.get('state') == 'running' for row in rows):
                    return _reply('noop')
            elif done := finished_pass(rows)[1]:
                return done
        if resolved_admin is None and callable(admin):
            resolved_admin = admin()
        epoch = _check_boot_effect_fence(store, admin=resolved_admin, require_admin=True, boundary=boundary)
    except Hold as err:
        return _reply('fenced', getattr(err, 'reason', str(err)))

    def _effect_check():
        try:
            _check_boot_effect_fence(store, admin=resolved_admin, expected_epoch=epoch, require_admin=True,
                                     boundary=boundary)
        except Hold as fence_err:
            code = getattr(fence_err, 'reason', str(fence_err))
            raise om_admin.Refusal(code, f'Boot resume fenced: {code}.') from None

    by_hand = retry and boundary == 'host.orca.resume-owed'

    def recover_role(row, context, earlier):
        role, project = _role_key(row)
        adapter = rt.answers_noted(native(project) if callable(native) else (native or rt.Native(project)))
        began = time.monotonic()
        try:
            result = rt.recover_standing_roles(
                store, adapter, effect_check=_effect_check, fence_in_place=True, expected_runtime=context.get('runtime'),
                only=(role, project), start=start, by_hand=by_hand,
                bind_unproved=not retry and (earlier or {}).get('bind_unproved') is True, deadline=deadline)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            result = {'items': [{'status': 'held', 'code': 'role_recovery_error',  # It costs no later seat its turn.
                                 'message': f'{type(error).__name__}: {error}'[:200]}]}
        if result.get('fenced'):
            raise om_admin.Refusal(result['fenced'], 'Standing role recovery lost its authority.')
        item = next(iter(result.get('items') or ()), {})
        if item.get('status') == 'held' and adapter.unanswered:
            item = dict(item, waiting=True)
        if item.get('code') in FENCE_CODES:
            raise om_admin.Refusal(item['code'], 'Standing role recovery lost its authority.')
        seconds = time.monotonic() - began
        if on_item:
            on_item(dict(label=rt.label(role, project), status=item.get('status', 'held'),
                         code=item.get('code', 'role_readback_unverified'), seconds=seconds))
        old_handle, found = _recovered_from(row, earlier, manifests)
        capture = {'capture': found} if captured_read else {}       # Unread, a later pass still looks for it.
        if item.get('status') == 'back' and item.get('associated') and item.get('fenced'):
            saved = records.get(role, project, strict=True)
            resumed.append(dict(_boot_role_row(role, project, saved, item, item['code'], old_handle),
                                seconds=seconds, **capture))
            return
        if item.get('waiting') or not item:
            waiting_seats.append(context)
        present = item.get('waiting') or item.get('fenced') is True or row.get('pending')
        without_run = item.get('fenced') is True and item.get('associated') is False
        running = 'The provider is running, but its retained Run is unverified. '
        owed_rows.append(dict(
            role=role, project=project, code=item.get('code', 'role_readback_unverified'),
            message=(running if without_run and str(item.get('code')).startswith('run_') else '') + item.get('message', ''),
            seconds=seconds, old_handle=old_handle, **capture,
            command=_role_command(role, project, 'reconcile' if present else 'bring-back'),
            **({key: item[key] for key in ('fenced', 'associated', 'bind_unproved') if key in item}
               if without_run else {})))

    try:
        with om_orca_update.management() if use_management_lock else contextlib.nullcontext():
            _effect_check()
            # The first read may have failed, or another pass may have finished since. A failure here stops the pass.
            rows = sorted(records.rows(), key=lambda r: (0 if r.get('role') == 'director' else 1, str(r.get('project') or '')))
            saved_pass, done = finished_pass(rows)
            if done:
                return done
            try:
                manifests, captured_read = _manifests(m_root), True
            except (Hold, OSError, ValueError):
                manifests, captured_read = [], False
            trigger = manifest_binding_state(manifests)
            if native is None:
                import om_orca
                try:
                    om_orca.latest_ready()
                except om_orca.NoReadiness:
                    if retry:
                        raise
                    return _reply('deferred', 'orca_not_ready')

            earlier = {_role_key(row): row for bucket in ('resumed', 'owed') for row in saved_pass.get(bucket) or ()}
            waited = {_role_key(item): item for item in saved_pass.get('waiting_seats') or ()}
            queued = {key: context for key, context in _same_boot_manifest_contexts(
                rows, _window_manifest_state(m_root)[0], current_boot).items() if key not in earlier}
            queued.update(waited)
            for row in rows:  # The Director first, then the leads one by one, each from its own record.
                key, role, project = _role_key(row), row.get('role'), row.get('project')
                if role not in rt.ROLES:
                    continue
                # Only a start that the recovery began in this Orca start, and still waits for, is finished here.
                if row.get('state') != 'running' and not (key in waited and rt.begun_recovery(row)):
                    begun = rt.begun_recovery(row)
                    # Never silent: its tab may run while its Run is not taken. So also when a person started it meanwhile.
                    if begun or key in waited and row.get('state') == 'starting':
                        owed_rows.append(dict(
                            role=role, project=project, code='role_start_unfinished', old_handle=row.get('terminal'),
                            message=('The recovery' if begun else 'Someone') + (
                                ' created a tab for this role and did not finish its start.'),
                            command=_role_command(role, project, 'reconcile')))
                        continue
                    skipped.append({'role': role, 'project': project, 'reason': str(row.get('state') or 'unknown')})
                    continue
                seat_label = rt.label(role, project)
                if seat_label in skip_labels and key in earlier and earlier[key] in (saved_pass.get('owed') or ()):
                    owed_rows.append(dict(earlier[key]))
                    continue
                if deadline is not None and time.monotonic() >= deadline:
                    waiting_seats.append(queued.get(key) or dict(role=role, project=project))
                    if on_item:
                        on_item({'label': seat_label, 'status': 'held', 'code': 'recovery_time_limit', 'seconds': 0.0})
                    owed_rows.append(dict(
                        role=role, project=project, code='recovery_time_limit', old_handle=row.get('terminal'),
                        message='Recovery reached its time limit before this seat was checked.',
                        seconds=0.0, command=_role_command(role, project, 'reconcile')))
                    continue
                recover_role(row, queued.get(key) or dict(role=role, project=project), earlier.get(key))
            _effect_check()

            rec_adapter = native('os') if callable(native) else (native or PodNative('os'))
            analyst_groups: dict[str, list[dict]] = {}
            for r in coord_mod.scan_folder_analyst_records().get('records') or ():
                if isinstance(r, dict) and r.get('workspace_instance_id'):
                    analyst_groups.setdefault(r['workspace_instance_id'], []).append(r)
            _effect_check()
            if callable(before_coordinators):
                before_coordinators()
            prior_analysts = (saved_pass.get('analysts') or {}).get('items') or ()
            prior_coords = (saved_pass.get('coordinators') or {}).get('items') or ()
            # Analysts one by one and, beside them, the coordinators. A step that breaks never costs the other one.
            with ThreadPoolExecutor(max_workers=1) as beside:
                running = beside.submit(coord_mod.recover_restored_coordinators, rec_adapter, on_item=on_item,
                                        effect_check=_effect_check, deadline=deadline, skip_labels=skip_labels,
                                        prior_items=prior_coords, **_begun_coordinators(store, start))
                try:
                    analyst_res = coord_mod.relink_restored_analysts(
                        native=rec_adapter, effect_check=_effect_check, on_item=on_item,
                        deadline=deadline, skip_labels=skip_labels, prior_items=prior_analysts)
                except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                    analyst_res = {'ok': False, 'items': [], 'errors': [
                        {'code': 'analyst_recovery_error', 'detail': f'{type(error).__name__}: {error}'[:200]}]}
                try:
                    coord_res = running.result()
                except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                    coord_res = {'ok': False, 'state': 'failed', 'items': [],
                                 'errors': [f'{type(error).__name__}: {error}'[:200]]}
            seats = {'analysts': analyst_res, 'coordinators': coord_res}
            if stopped := analyst_res.get('fenced') or coord_res.get('fenced'):
                return _reply('fenced', stopped, **seats)
            for item in analyst_res.get('items') or ():
                if item.get('waiting'):
                    waiting_seats.append(dict(role='analyst', project=item.get('workspace_instance_id')))
                group = analyst_groups.get(item.get('workspace_instance_id')) or ()
                if len(group) == 1 and item.get('code') != 'conflicting_analyst_records':
                    _name_analyst_command(item, group[0])
            # An incomplete list cannot retire a seat whose turn we have not observed on this pass.
            incomplete = any(isinstance(error, dict) and error.get('code') == 'terminal_list_incomplete'
                             for error in analyst_res.get('errors') or ())
            if incomplete:
                observed = ({_role_key(row) for row in (*resumed, *owed_rows, *waiting_seats, *skipped)}
                            | {('analyst', item.get('workspace_instance_id')) for item in analyst_res.get('items') or ()})
                waiting_seats.extend(seat for key, seat in queued.items() if key not in observed)
            role_items = [_boot_role_item(row, owed=False) for row in resumed] + [
                _boot_role_item(row, owed=True) for row in owed_rows]
            summary = {'ok': bool(not incomplete and not owed_rows and analyst_res.get('ok', True) and coord_res.get('ok', True)),
                       'roles': {'ok': not owed_rows, 'items': role_items, 'errors': []}, **seats}
            _effect_check()
            try:
                summary['manifest_reconcile'] = reconcile_manifest_entries(
                    {'roles': {'items': [dict(item, **{key: row[key] for key in ('capture',) if key in row}) for item, row in zip(
                        role_items, (*resumed, *owed_rows))]}, **seats}, root=m_root)
            except Exception as exc:
                summary.update(ok=False, manifest_reconcile={'ok': False, 'updated': 0, 'error': type(exc).__name__})
            claimed = {h for item in recovery_items(summary) for h in _item_handles(item)}
            if manual_tabs := _unrecovered_manual_tabs(m_root, claimed_handles=claimed):
                summary['manual_tabs'] = seats['manual_tabs'] = manual_tabs
            seats['report'] = om_mod.format_seat_recovery_report(summary)
            _effect_check()
            completed = not (incomplete or waiting_seats or any('associated' in row for row in owed_rows))
            store.update_state(lambda state: state.__setitem__('boot_resume', {
                'boot_id': current_boot, 'start': start, 'completed': completed,
                'pending_full_recovery': incomplete or bool(waiting_seats), 'waiting_seats': waiting_seats,
                'ran_at': time.time(), 'trigger': trigger, 'resumed': resumed, 'owed': owed_rows, 'skipped': skipped,
                **seats}))
            if incomplete:
                return _reply('deferred', 'orca_not_ready', manifest_reconcile=summary['manifest_reconcile'], **seats)
            unnamed = summary['manifest_reconcile']     # The seats are back without it, but the file needs a person.
            return _reply('waiting' if waiting_seats else 'completed', **seats,
                          **({'manifest_reconcile': unnamed} if unnamed.get('ok') is False else {}),
                          **({'waiting_seats': waiting_seats} if waiting_seats else {}))
    except om_admin.Refusal as refused:
        # The authority to write is gone. What was settled before that is still named.
        return _reply('fenced', refused.code)
    except ValueError as err:
        if isinstance(err, c.LockBusy) or 'Another operation holds' in str(err):
            return _reply('busy', 'management_lock_busy')
        raise


def _name_analyst_command(item: dict, rec: dict) -> None:
    """Add the terminal a captured Analyst had, and for a held one the command that starts it by hand."""
    import om_coordinator_launch as coord_mod

    item.setdefault('old_handle', (rec.get('terminal') or {}).get('handle'))
    route = rec.get('route') or {}
    if (item.get('status') == 'held' and item.get('code') != 'run_not_found' and not item.get('fallback')
            and route.get('agent') == 'claude' and coord_mod._analyst_record_session(rec)):
        item['fallback'] = (
            f"{c.INSTALLED}/bin/om-coordinator-launch start --role analyst "
            f"--repo {rec['studied_repo']} --task {rec['task_slug']} "
            f"--dispatcher {rec.get('dispatcher_role') or 'director'} "
            f"--analyst-scope {rec.get('analyst_scope') or coord_mod.DEFAULT_ANALYST_SCOPE} "
            f"--resume claude {route['model']} {route['effort']}")


def source_binding(admin, manifest: dict, item=None, *, notice: bool = False) -> dict:
    """Verify protected window authorization and manifest seal under store lock."""
    import om_orca_window as window
    with admin.store.lock():
        if not admin.ready() or admin.store.foreign() or admin.state().get('mode') != 'normal':
            raise Hold('administration_unavailable')
        epoch = admin.state().get('epoch')
        if type(epoch) is not int or epoch <= 0:
            raise Hold('identity_epoch_invalid')
        saved = load(manifest['id'], root=admin.store.root / 'orca-resume')
        if saved.get('epoch') != epoch:
            raise Hold('identity_epoch_changed')
        if (saved.get('seal') != manifest.get('seal') or saved.get('window') != manifest.get('window')
                or saved.get('store_instance') != admin.store.meta()['instance']):
            raise Hold('window_binding_changed')
        if saved.get('conditional_owner') is not None:
            raise Hold('conditional_source_changed')
        events = [event for event in window._events(window.folder(admin.store)) if event['intent']['id'] == manifest['id']]
        if (len(events) != 1 or events[0]['bad'] or events[0]['stopped'] is None
                or (not notice and events[0]['after'] is None)
                or window._authority(events[0]['intent'], admin, admin.state()) is not None
                or st.digest(events[0]['intent']) != manifest['window']['digest']):
            raise Hold('window_authority_unverified')
        if item is not None:
            originals = [row for row in saved['entries'] if row['id'] == item['id']]
            if len(originals) != 1 or _entry_binding(originals[0]) != _entry_binding(item):
                raise Hold('entry_binding_changed')
        return saved
