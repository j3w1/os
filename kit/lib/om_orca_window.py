"""Owner-authorized, session-ending Orca windows (#224).

Every Orca stop or restart ends every live terminal. When the owner authorized it (DRAINED at an owner
admin shell, or an admitted dev.orca.maintain restart or update), CE records the step as one window
event: what stopped, under which authorization, and which terminals were live at that moment.

An event is up to three write-once parts in CE's root admin store (orca-windows/):

  intent   after the owner's authorization, immediately before the stop: the step, its authorization,
           the runtime it stops (Orca's _meta.runtimeId) and every terminal handle Orca reports live at
           this final read (null when that read failed or was partial: the stop still goes ahead);
  stopped  only once systemd shows the stopped invocation gone;
  after    the runtime of the next ready server, once CE knows it.

Each part is created once, by link(2) of an fsynced temporary file, and never rewritten or removed. A
stop of an Orca that is not running ends no session and writes nothing.
"""
from __future__ import annotations

import datetime as dt
import contextlib
import contextvars
import hashlib
import json
import os
import pathlib
import re
import secrets
import stat
import subprocess
import time

import om_admin_store as st
import om_orca_proc
from om_orca_proc import (
    Unknown,
    _service as _proc_service,
    _start as _proc_start,
    cgroup_pids as _proc_cgroup_pids,
    cgroup_tree,
    proc_stat as _proc_stat,
)

PART = 'ce-orca-window-part/v1'
FOLDER = 'orca-windows'
ROOT = st.ROOT / FOLDER
ORCA = 'orca-ide'
KINDS = ('stop', 'restart')
#: The bound of every recorded id.
TEXT = 512
MAX_HANDLES = 1000
MAX_PROCESSES = 4096
READ_TIMEOUT = 15
PROC = pathlib.Path('/proc')
CGROUP = pathlib.Path('/sys/fs/cgroup')
#: A maintenance operation the owner (or Root) cancelled or stopped does not stand behind its window.
CANCELLED = frozenset({'cancel-requested', 'completed-after-cancel', 'safely-stopped'})
ID = re.compile(r'win-[0-9a-f]{12}\Z')
STEP = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}\Z')
HANDLE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}\Z')
#: What a capture step may meet on a damaged machine: it records less (or nothing), never stops the owner's stop.
SOFT = (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError, st.StoreError,
        subprocess.SubprocessError)
#: Every failure a read boundary meets on damaged state, huge numbers included: each one is unknown.
UNREADABLE = SOFT + (OverflowError,)
#: A cgroup tree deeper or wider than this is not read completely: unknown.
MAX_CGROUPS = 4096
SUPERSEDED_MISSING_MANIFEST_REASON = 'superseded_by_closed_window'
_DIGEST = re.compile(r'sha256:[0-9a-f]{64}\Z')


def present(path) -> bool:
    """True or False only when the filesystem answered: a missing path is absent; any other error is Unknown."""
    try:
        os.stat(path)
    except FileNotFoundError:
        return False
    except OSError as error:
        raise Unknown('OS cannot read ' + str(path) + ' (' + type(error).__name__ + ').') from None
    return True


def cgroup_pids(control_group) -> set:
    """PIDs in a systemd ControlGroup; a group that does not exist holds none."""
    return _proc_cgroup_pids(control_group, cgroup=CGROUP)


def proc_stat(pid, proc=None) -> str | None:
    """A process's /proc stat text; None only when that process no longer exists, otherwise Unknown."""
    return _proc_stat(pid, proc=PROC if proc is None else proc)


#: One record id per host command: its steps (an activation restart, then an update) share it.
_COMMAND = []
#: host update's one DRAINED, as recorded when the run was given it: its later steps carry that decision.
_RUN = []
_CONTROL = []
UNIT = 'orca-serve.service'


@contextlib.contextmanager
def control(capture):
    """The caller's existing admission, re-read for EVERY actual session-ending effect."""
    state = {'capture': capture, 'windows': []}
    _CONTROL.append(state)
    try:
        yield state
    finally:
        _CONTROL.pop()


def service_state(observe=None):
    """Only complete native unit/process facts prove down; an outage never does."""
    facts = (observe or _service)()
    if (facts.get('ActiveState') == 'active' and facts.get('InvocationID')
            and str(facts.get('MainPID', '')).isdecimal() and int(facts['MainPID']) > 1):
        return 'up', facts
    if facts.get('ActiveState') in ('inactive', 'failed') and facts.get('MainPID') == '0' and 'ControlGroup' in facts:
        if facts.get('KillMode') == 'process':
            if not om_orca_proc.database_open():
                return 'down', facts
        elif facts['ControlGroup'] == '' or _processes(facts['ControlGroup']) == {}:
            return 'down', facts
    raise ValueError('Orca unit/process state is unverified; no lifecycle effect was authorized by absence.')


def _sealed_manifest(manifest, handle) -> bool:
    """Whether an already-loaded manifest matches handle and carries a valid entry seal."""
    import om_orca_resume as resume
    return (
        isinstance(manifest, dict)
        and manifest.get('window') == handle
        and isinstance(manifest.get('entries'), list)
        and manifest.get('seal') == st.digest([resume._entry_binding(row) for row in manifest['entries']])
    )


def sealed(handle):
    """A window alone is insufficient: its protected companion must already be sealed."""
    import om_orca_resume as resume
    try:
        manifest = resume.load(handle['id'])
        return _sealed_manifest(manifest, handle)
    except (KeyError, OSError, ValueError, TypeError, st.StoreError):
        return False



LIFECYCLE_EFFECTS = frozenset({'start', 'acceptance', 'rollback', 'final-stop', 'prior-release-restore'})


def executor_identity(store, op_id):
    """Native root cgroup + PID1 invocation, never caller-supplied environment."""
    if os.geteuid() != 0:
        raise ValueError('lifecycle_executor_unknown')
    op = store.read(op_id)
    rows = pathlib.Path('/proc/self/cgroup').read_text().splitlines()
    groups = [row[3:] for row in rows if row.startswith('0::')]
    units = {row.get('unit') for row in op.get('steps', []) if isinstance(row, dict)}
    if op.get('front_claimed') is True:
        units.add('om-govf-' + op_id[3:] + '.service')
    matched = [unit for unit in units if isinstance(unit, str) and re.fullmatch(r'om-gov(?:r-' + re.escape(op_id[3:]) + r'-[1-9][0-9]?|f-' + re.escape(op_id[3:]) + r')\.service', unit)
               and len(groups) == 1 and unit in pathlib.PurePosixPath(groups[0]).parts]
    if len(matched) != 1:
        raise ValueError('lifecycle_executor_unknown')
    unit = matched[0]
    result = subprocess.run(['systemctl', 'show', unit, '-p', 'ActiveState', '-p', 'InvocationID', '-p', 'ControlGroup'],
                            capture_output=True, text=True, timeout=10)
    facts = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    group = facts.get('ControlGroup')
    if (result.returncode or facts.get('ActiveState') != 'active' or not group
            or not (groups[0] == group or groups[0].startswith(group + '/'))
            or not re.fullmatch(r'[0-9a-f]{32}', facts.get('InvocationID', ''))):
        raise ValueError('lifecycle_executor_unknown')
    return {'uid': 0, 'op': op_id, 'unit': unit, 'invocation': facts['InvocationID'], 'boot': _boot_id()}


def _lifecycle_admission(op):
    data = {key: op.get(key) for key in ('id', 'capability', 'args', 'plan', 'plan_digest', 'source', 'epoch',
        'verified_caller', 'conditional_maintenance', 'initiator', 'store_instance')}
    if 'drain_card' in op:
        data['drain_card'] = op.get('drain_card')
    return data


def _lifecycle_targets(op):
    if (op.get('args') or {}).get('action') != 'update':
        return None
    import om_orca_update
    journal=om_orca_update.read_journal()
    if not isinstance(journal,dict) or not journal.get('id'):
        raise ValueError('lifecycle_target_unknown')
    return {key:journal.get(key) for key in ('id','selected','previous','policy','launchers','allow_pending')}


def _lifecycle_part(handle, name):
    path=pathlib.Path(handle['path'][:-len('intent.json')]+name+'.json')
    info=path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1
            or stat.S_IMODE(info.st_mode)!=0o400):
        raise ValueError('lifecycle_seal_untrusted')
    return _read(path)


class LifecycleGrant:
    """One private finite grant rooted in a LIVE-checked sealed first window.

    The operation record holds intents and current-window selection. Immutable
    parts bind the original admission and definite own command return. Neither
    an intent nor unrelated process death proves that this executor crossed.
    """
    def __init__(self, store, step):
        self.store, self.step, self.active = store, dict(step), []
        self.status_tabs = self.status_prune = None
        self.local_dispatch = False
        self.pre_admission = st.digest(_lifecycle_admission(store.read(step['op'])))
        self.pre_executor = None

    def before_stop(self):
        """A negative preparation fence, never a redeemed post-stop grant."""
        op = self.store.read(self.step['op'])
        self._record(op, op.get('orca_lifecycle'))
        if st.digest(_lifecycle_admission(op)) != self.pre_admission:
            raise ValueError('lifecycle_source_changed')
        executor = executor_identity(self.store, op['id'])
        if executor.get('uid') != 0 or executor.get('op') != op['id']:
            raise ValueError('lifecycle_executor_unknown')
        if self.pre_executor is None:
            self.pre_executor = executor
        elif executor != self.pre_executor:
            raise ValueError('lifecycle_executor_changed')
        from om_orca_maintenance import root_binding
        root_binding(self.store, self.step)  # full LIVE native admission remains last
        latest = self.store.read(op['id'])
        self._record(latest, latest.get('orca_lifecycle'))
        if st.digest(_lifecycle_admission(latest)) != self.pre_admission:
            raise ValueError('lifecycle_source_changed')

    def state(self):
        return self.store.read(self.step['op']).get('orca_lifecycle')

    @property
    def crossed(self):
        return bool((self.state() or {}).get('crossed'))

    def _record(self, op, value):
        from om_admin import plan_digest

        state = self.store.state()
        if (op.get('capability') != 'dev.orca.maintain' or op.get('args') != self.step.get('args')
                or op.get('plan_digest') != self.step.get('plan_digest')
                or (op.get('plan') or {}).get('facts') != self.step.get('facts')
                or op.get('state') not in ('planned', 'starting', 'running') or op.get('cancel') is not None
                or state.get('mode') != 'normal' or state.get('epoch') != op.get('epoch')
                or plan_digest(op.get('plan') or {}) != op.get('plan_digest')):
            raise ValueError('lifecycle_source_changed')
        check_standing_update_proof(op)
        if value and (not isinstance(value.get('claims'),dict) or set(value['claims'])-LIFECYCLE_EFFECTS):
            raise ValueError('lifecycle_effect_set_changed')
        if value and (value.get('closed') or value.get('admission') != _lifecycle_admission(op)):
            raise ValueError('lifecycle_grant_closed')

    def seal(self, handle):
        op = self.store.read(self.step['op'])
        value = op.get('orca_lifecycle')
        self._record(op, value)
        if value:
            self.check()
            if not self.active or self.active[-1] not in ('rollback', 'final-stop'):
                raise ValueError('lifecycle_stop_out_of_set')
            return
        if not sealed(handle):
            raise ValueError('lifecycle_window_unsealed')
        executor = executor_identity(self.store, op['id'])
        if executor.get('uid') != 0 or executor.get('op') != op['id']:
            raise ValueError('lifecycle_executor_unknown')
        if self.pre_executor is not None and executor != self.pre_executor:
            raise ValueError('lifecycle_executor_changed')
        value = {'root': dict(handle), 'current': dict(handle), 'executor': executor,
                 'admission': _lifecycle_admission(op), 'targets':_lifecycle_targets(op),
                 'claims': ({self.active[-1]:{'state':'intent','window':handle['id']}} if self.active else {}),
                 'pending': None, 'crossed': False, 'closed': False}
        _part(handle, 'lifecycle_admission', {'operation': op['id'], 'executor': executor,
             'admission': st.digest(value['admission']), 'targets':st.digest(value['targets']), 'effects': sorted(LIFECYCLE_EFFECTS)})
        def change(current):
            self._record(current, None)
            if current.get('orca_lifecycle') is not None:
                raise ValueError('lifecycle_grant_exists')
            current['orca_lifecycle'] = value
        self.store.update(op['id'], change)
        if self.active:
            self._claim_part(self.active[-1],handle)

    def _claim_part(self,name,handle):
        value=self.state()
        try:
            _part(value['root'],'lifecycle_claim-'+name,{'operation':self.step['op'],
                'executor':value['executor'],'effect':name,'window':handle['id'],'targets':st.digest(value.get('targets'))})
        except FileExistsError:
            raise ValueError('lifecycle_effect_already_claimed') from None

    def dispatch(self, handle, action='stop'):
        value = self.state()
        if value is None:
            raise ValueError('lifecycle_grant_missing')
        if value['crossed']:
            self.check()
        if value.get('pending') is not None:
            raise ValueError('lifecycle_crossing_unknown')
        if action=='restart':
            self._claim_part('start',handle)
        def change(op):
            self._record(op, op['orca_lifecycle'])
            op['orca_lifecycle']['pending'] = dict(handle)
            if action == 'restart':
                if 'start' in op['orca_lifecycle']['claims']:
                    raise ValueError('lifecycle_effect_already_claimed')
                op['orca_lifecycle']['claims']['start'] = {'state':'intent','window':handle['id']}
        self.store.update(self.step['op'], change)
        self.local_dispatch = True

    def cross(self, handle):
        value = self.state()
        if not value or value.get('pending') != handle or not stopped(handle):
            raise ValueError('lifecycle_crossing_unknown')
        executor = executor_identity(self.store, self.step['op'])
        if executor != value['executor']:
            raise ValueError('lifecycle_executor_changed')
        _part(handle, 'lifecycle_crossed', {'operation': self.step['op'], 'executor': executor,
                                          'root': value['root']['id'], 'command_returned': True})
        def change(op):
            self._record(op, op['orca_lifecycle'])
            op['orca_lifecycle'].update(current=dict(handle), pending=None, crossed=True)
            if (op['orca_lifecycle']['claims'].get('start') or {}).get('window') == handle['id']:
                op['orca_lifecycle']['claims']['start']['state'] = 'done'
        self.store.update(self.step['op'], change)

    def check(self, *, window=None, target=UNIT):
        value = self.state()
        op = self.store.read(self.step['op'])
        self._record(op, value)
        if not value or not value['crossed'] or target != UNIT or (value.get('pending') is not None and not self.active):
            raise ValueError('lifecycle_window_unknown')
        if window is not None and window != value['current']['id']:
            raise ValueError('lifecycle_old_window')
        if executor_identity(self.store, op['id']) != value['executor']:
            raise ValueError('lifecycle_executor_changed')
        root = value['root']
        if pathlib.Path(root['path']).parent!=folder(self.store):
            raise ValueError('lifecycle_window_changed')
        admission = _lifecycle_part(root,'lifecycle_admission')
        if (admission.get('intent') != root['digest'] or admission.get('operation') != op['id']
                or admission.get('executor') != value['executor']
                or admission.get('admission') != st.digest(value['admission'])
                or admission.get('targets') != st.digest(value.get('targets'))
                or _lifecycle_targets(op) != value.get('targets')
                or admission.get('effects') != sorted(LIFECYCLE_EFFECTS)):
            raise ValueError('lifecycle_seal_changed')
        current = value['current']
        cross = _lifecycle_part(current,'lifecycle_crossed')
        if (cross.get('intent') != current['digest'] or cross.get('operation') != op['id']
                or cross.get('executor') != value['executor'] or cross.get('root') != root['id']
                or cross.get('command_returned') is not True):
            raise ValueError('lifecycle_crossing_unknown')
        events = _events(folder(self.store))
        if len(events) > 1000:
            raise ValueError('lifecycle_history_limit')
        root_event = next((e for e in events if e['intent'].get('id') == root['id']), None)
        if not root_event or root_event['bad']:
            raise ValueError('lifecycle_window_unknown')
        for event in events:
            if (not event['bad'] and event['stopped'] is not None
                    and event['intent'].get('captured_at', '') > root_event['intent'].get('captured_at', '')
                    and event['intent'].get('operation') != op['id']):
                raise ValueError('lifecycle_foreign_boundary')
        for name in LIFECYCLE_EFFECTS:
            try:
                claim=_lifecycle_part(root,'lifecycle_claim-'+name)
            except FileNotFoundError:
                if name in value['claims']:raise ValueError('lifecycle_claim_unverified')
                continue
            if (claim.get('intent')!=root['digest'] or claim.get('operation')!=op['id']
                    or claim.get('effect')!=name or claim.get('executor')!=value['executor']
                    or claim.get('targets')!=st.digest(value.get('targets')) or name not in value['claims']):
                raise ValueError('lifecycle_claim_unknown')
        from om_admin import Admin
        import om_orca_resume
        manifest = om_orca_resume.load(current['id'], root=self.store.root / 'orca-resume')
        om_orca_resume.source_binding(Admin(self.store), manifest, notice=True)
        latest=self.store.read(op['id'])
        final=latest.get('orca_lifecycle')
        self._record(latest,final)  # source/executor observations and leaf acquisition may wait
        if final!=value:
            raise ValueError('lifecycle_grant_changed')
        return value

    def remaining(self):
        value=self.state()
        if value is None:return sorted(LIFECYCLE_EFFECTS)
        used=set(value.get('claims',{}))
        for name in LIFECYCLE_EFFECTS:
            try:_lifecycle_part(value['root'],'lifecycle_claim-'+name)
            except FileNotFoundError:continue
            used.add(name)
        return sorted(LIFECYCLE_EFFECTS-used)

    @contextlib.contextmanager
    def effect(self, name, *, target=UNIT):
        if name not in LIFECYCLE_EFFECTS:
            raise ValueError('lifecycle_effect_not_allowed')
        if not self.crossed:
            # The first live gate still owns this pre-boundary scope (not a
            # redeemed grant); seal records its already-fixed compensation id.
            self.active.append(name)
            try:
                yield
            except BaseException:
                if self.crossed:
                    self.store.update(self.step['op'],lambda op:op['orca_lifecycle']['claims'][name].update(state='unknown'))
                raise
            else:
                if self.crossed:
                    self.store.update(self.step['op'],lambda op:op['orca_lifecycle']['claims'][name].update(state='done'))
            finally:
                self.active.pop()
            return
        self.check(target=target)
        if self.active and self.active[-1] == name:
            yield
            return
        self._claim_part(name,self.state()['current'])
        def claim(op):
            value = op['orca_lifecycle']
            self._record(op, value)
            if name in value['claims']:
                raise ValueError('lifecycle_effect_already_claimed')
            value['claims'][name] = {'state': 'intent', 'window': value['current']['id']}
        self.store.update(self.step['op'], claim)
        self.active.append(name)
        try:
            self.check()
            yield
        except BaseException:
            self.store.update(self.step['op'], lambda op:op['orca_lifecycle']['claims'][name].update(state='unknown'))
            raise
        else:
            self.store.update(self.step['op'], lambda op:op['orca_lifecycle']['claims'][name].update(state='done'))
        finally:
            self.active.pop()

    def close(self):
        if self.state() is not None:
            self.store.update(self.step['op'], lambda op:op['orca_lifecycle'].update(closed=True))


def lifecycle():
    capture = _CONTROL[-1]['capture'] if _CONTROL else None
    return getattr(capture, '__dict__', {}).get('lifecycle') if capture is not None else None


def drain_stop_port(window=None):
    capture = window if callable(window) else (_CONTROL[-1]['capture'] if _CONTROL else None)
    return getattr(capture, '__dict__', {}).get('drain') is True


def lifecycle_check(*, mutating=False):
    if mutating:
        import om_hold
        om_hold.assert_no_hold('orca.lifecycle')
    grant = lifecycle()
    if grant is not None and not grant.crossed:
        if grant.state() is not None and not grant.local_dispatch:
            raise ValueError('lifecycle_crossing_unknown')
        grant.before_stop()
    elif grant is not None:
        grant.check()
        if mutating and not grant.active:
            raise ValueError('lifecycle_effect_scope_missing')


def lifecycle_effect(name):
    grant = lifecycle()
    return grant.effect(name) if grant is not None else contextlib.nullcontext()


def status_tab_snapshot(reply):
    result = reply.get('result') if reply.get('ok') is True else None
    runtime = _runtime(reply)
    if not runtime or not _complete(result):
        return None
    tabs = [row.get('tabId') for row in result['terminals']]
    if all(isinstance(tab, str) and HANDLE.fullmatch(tab) for tab in tabs):
        return runtime, sorted(set(tabs))
    return None


def prune_stopped_status(handle):
    """Only the governed updater's first verified stop can prune status rows."""
    grant = lifecycle()
    if not grant or not handle or not grant.status_tabs or grant.status_prune is not None:
        return
    try:
        value = grant.state()
    except SOFT:
        return
    if not value or value['root'] != handle or grant.status_tabs[0] != handle['old_runtime']:
        return

    def check():
        grant.check(window=handle['id'])
        if service_state()[0] != 'down' or not ended(handle):
            raise ValueError('Orca is not proved stopped')

    from om_orca_status_prune import maintenance_prune
    grant.status_prune = maintenance_prune(handle, grant.status_tabs[1], check)
    try:
        _part(handle, 'status-prune', grant.status_prune)
    except SOFT:
        _warn('OS could not record the sidebar status prune in the Orca window.')


def unit(action, *, runner=None, window=None, observe=None, **kwargs):
    """The sole fixed-unit stop/start/restart port; callers retain policy and readiness checks.

    No executable, unit or privilege is selected by a manifest. A running start is
    a no-op. A stop/restart captures under the CURRENT caller's admission, seals,
    then checks that the captured native invocation still owns this effect.
    """
    if action not in ('stop', 'start', 'restart'):
        raise ValueError('Unsupported Orca unit action.')
    import om_hold
    om_hold.assert_no_hold('orca.unit.' + action)
    state, facts = service_state(observe)
    if action == 'start' and state == 'up':
        return {'changed': False, 'window': None}
    handle = None
    factory = window if callable(window) else (_CONTROL[-1]['capture'] if _CONTROL else None)
    gate = getattr(factory, '__dict__', {}) if factory is not None else {}
    check, grant = gate.get('stop_check', gate.get('check')), gate.get('lifecycle')
    if action in ('stop', 'restart') and state == 'up':
        handle = factory() if factory else window
        if not handle or not sealed(handle):
            raise ValueError('The required sealed Orca resume manifest is missing; Orca was not stopped.')
        final_state, final = service_state(observe)
        if final_state != 'up' or final.get('InvocationID') != handle.get('invocation'):
            raise ValueError('Orca invocation changed after capture; Orca was not stopped.')
        if _CONTROL:
            _CONTROL[-1]['windows'].append(handle)
        expected_snapshot = gate.get('expected_snapshot')
        if drain_stop_port(window) and expected_snapshot is None:
            raise ValueError('The required drain census is missing; Orca was not stopped.')
        if expected_snapshot is not None:
            intent_doc = _read(pathlib.Path(handle['path']))
            import om_orca_resume as resume
            manifest_doc = resume.load(handle['id'])
            manifest_handles = sorted(row['handle'] for row in manifest_doc.get('entries') or ())
            expected_manifest = [] if intent_doc.get('agents_survive') is True else expected_snapshot.get('live_handles')
            if (intent_doc.get('old_runtime') != expected_snapshot.get('runtime')
                    or intent_doc.get('invocation') != expected_snapshot.get('invocation')
                    or intent_doc.get('live_handles') != expected_snapshot.get('live_handles')
                    or manifest_handles != expected_manifest):
                raise ValueError('Orca stop manifest handles diverged from the verified drain census; Orca was not stopped.')
        if grant is not None:
            grant.dispatch(handle, action)
    elif state == 'down':
        if drain_stop_port(window) and action in ('stop', 'restart'):
            raise ValueError('Orca is down; a DRAINED card cannot stop or restart a later invocation.')
        # A positive no-live observation is retained separately from session-ending windows.
        _write_once(ROOT / ('down-' + secrets.token_hex(6) + '.json'),
                    {'schema': PART, 'part': 'no_live_agents', 'action': action, 'at': utc(time.time()),
                     'service': facts, 'live_handles': []})
    import om_core as c
    lifecycle_check(mutating=True)
    run = runner or c.run
    argv = ['systemctl', action, UNIT]
    # All journal, executor and authority reads precede this last live stop check.
    if handle and check is not None:
        check()
    returned = False
    try:
        run(argv, **kwargs)
        returned = True
    finally:
        if handle:
            stopped(handle)
    if handle and returned and grant is not None:
        grant.cross(handle)
    return {'changed': True, 'window': handle}


def utc(stamp: float) -> str:
    """Zoned ISO-8601 UTC, always with microseconds, so recorded times also sort as text."""
    return dt.datetime.fromtimestamp(stamp, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def _instant(value) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    if stamp.tzinfo is None or stamp.utcoffset() != dt.timedelta():
        return None
    return stamp.timestamp()


def _text(value, limit=TEXT) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable()


def command_id() -> str:
    if not _COMMAND:
        _COMMAND.append('host-' + secrets.token_hex(6))
    return _COMMAND[0]


def folder(store=None) -> pathlib.Path:
    return (pathlib.Path(store.root) / FOLDER) if store is not None else ROOT


def _key(runtime) -> str:
    return hashlib.sha256(runtime.encode()).hexdigest()[:24] if _text(runtime) else 'unknown'


# ---------- reading what is about to stop ----------

def _service() -> dict:
    """orca-serve's systemd facts, or {} when systemd did not answer."""
    return _proc_service()


def _orca(*words, timeout=READ_TIMEOUT) -> dict:
    """One read through orca-ide as the owner: Orca's own JSON envelope, _meta included, or an outage."""
    import om_core as c
    from om_orca_maintenance import probe_timeout
    try:
        p = subprocess.run(c.as_owner([ORCA, *words, '--json']), capture_output=True, timeout=probe_timeout(timeout),
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return {'ok': False, 'error': {'code': 'orca_unavailable', 'message': type(e).__name__}}
    try:
        value = json.loads(p.stdout.decode(errors='replace')) if p.stdout.strip() else None
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict):
        return {'ok': False, 'error': {'code': 'orca_unavailable', 'message': 'no JSON envelope (exit '
                                       + str(p.returncode) + ')'}}
    return value


def _start(pid) -> int | None:
    """A process's start time (clock ticks since boot), None only when it no longer exists. Anything else
    (an unreadable or malformed stat) raises: it proves neither presence nor absence."""
    return _proc_start(pid, proc=PROC)


def _processes(control_group) -> dict | None:
    """{pid: start time} of every process in orca-serve's cgroup tree, {} for none, None when unreadable."""
    if not control_group:
        return {}
    try:
        pids = cgroup_pids(control_group)
        out = {str(pid): start for pid in sorted(pids) if (start := _start(pid)) is not None}
    except SOFT:
        return None
    return out if len(out) <= MAX_PROCESSES else None


def _runtime(reply) -> str | None:
    meta = reply.get('_meta') if isinstance(reply, dict) else None
    runtime = meta.get('runtimeId') if isinstance(meta, dict) else None
    return runtime if _text(runtime) else None


def final_read(read=None, clock=time.time) -> dict:
    """The final read before the stop: the runtime it stops and the complete set of live handles.

    Live is what Orca reports connected and not orphaned. A failed, partial or malformed listing leaves
    the set unknown (None) with the reason; the stop still goes ahead."""
    read = read or _orca
    reply = read('terminal', 'list', '--limit', str(MAX_HANDLES))
    runtime = _runtime(reply)
    handles, reason, meta = None, None, {}
    result = reply.get('result') if isinstance(reply, dict) and reply.get('ok') is True else None
    terminals = result.get('terminals') if isinstance(result, dict) else None
    if not isinstance(result, dict):
        error = reply.get('error') if isinstance(reply, dict) else None
        reason = 'Orca did not list its terminals: ' + str((error or {}).get('code') if isinstance(error, dict)
                                                             else 'no answer')
    elif not _complete(result):
        reason = 'Orca returned a partial or malformed terminal list'
    elif runtime is None:
        reason = 'Orca listed its terminals without a runtime identity'
    else:
        live = [t for t in terminals if t.get('connected') is True and t.get('orphaned') is not True]
        handles = sorted({t['handle'] for t in live})
        meta = {t['handle']: {'title': t.get('title'), 'worktree': t.get('worktreePath')} for t in live}
    if runtime is None:
        runtime = _runtime(read('status'))
    return {'old_runtime': runtime, 'live_handles': handles, 'complete': handles is not None,
            'reason': reason, 'at': utc(clock()), 'terminal_meta': meta}


def _complete(result) -> bool:
    """A complete local inventory (CE's existing rule, om_admin_fam_pod.inventory_handles) whose every row
    names one handle once and says whether it is connected and orphaned."""
    from om_admin_fam_pod import inventory_handles
    try:
        handles = inventory_handles(result)
    except (ValueError, TypeError, AttributeError):
        return False
    rows = result['terminals']
    return (len(handles) == len(rows) and len(rows) <= MAX_HANDLES
            and all(HANDLE.fullmatch(t['handle']) and type(t.get('connected')) is bool
                    and type(t.get('orphaned', False)) is bool for t in rows))


# ---------- who authorized it ----------

def _owner_shell() -> bool:
    """The step runs in an owner admin shell: outside Orca and every coding worker (om_orca_update.owner_admin)."""
    try:
        from om_orca_update import owner_admin
        owner_admin()
        return True
    except SOFT:
        return False


def _default_store():
    return st.Store()


def _state(store=None) -> dict:
    """The admin store's mode and epoch now, and which store it is (its anchored instance)."""
    try:
        store = store or _default_store()
        state = store.state()
        return {'mode': state.get('mode'), 'epoch': state.get('epoch'),
                'store_instance': None if store.foreign() else store.meta().get('instance')}
    except SOFT:
        return {}                        # damaged admin records: the authorization is recorded as unproved


def owner_drained(command, *, store=None, clock=time.time) -> dict:
    """The owner's DRAINED for one owner-typed host command, recorded when CE accepted it: typed at the
    terminal, or pre-answered on the owner's own command line (host update --activate, or the run's one
    DRAINED that host update asks first)."""
    import om_manage
    if 'DRAINED' in om_manage.AUTO and _RUN:
        return dict(_RUN[0])       # the run's own DRAINED: its time, epoch and mode, never a later reading
    state = _state(store)
    return {'kind': 'owner_drained', 'command': str(command)[:120],
            'confirmation': 'pre-answered' if 'DRAINED' in om_manage.AUTO else 'typed',
            'owner_shell': _owner_shell(), 'decided_at': utc(clock()),
            'epoch': state.get('epoch'), 'mode': state.get('mode'), 'store_instance': state.get('store_instance')}


def remember_run_drained(command) -> None:
    """host update was given its one DRAINED (typed, or pre-answered by --activate): record that decision
    now, so a step an hour later carries this time, epoch and mode, and an epoch barrier in between is seen."""
    _RUN[:] = [owner_drained(command)]       # owner_drained never raises: it records what it could read


def run_drained(command) -> dict | None:
    """host update's one DRAINED for its steps, or None when this run was given none (Orca was not running
    when it was asked)."""
    import om_manage
    return dict(_RUN[0]) if 'DRAINED' in om_manage.AUTO and _RUN else None


def check_standing_update_proof(op) -> None:
    """Either protected standing marker requires the complete typed binding."""
    if (op.get('args') or {}).get('action') != 'update':
        return
    from om_admin_callers import DIRECTOR_DUTY

    source, proof = op.get('source'), op.get('verified_caller')
    standing = ((isinstance(source, dict) and source.get('by') == DIRECTOR_DUTY)
                or (isinstance(proof, dict) and proof.get('authority') == {'duty': DIRECTOR_DUTY}))
    if standing and not _director_standing_update(op):
        raise ValueError('lifecycle_source_changed')


def _director_standing_update(op) -> bool:
    """Recognize the protected typed binding for the Director's one no-card Orca action."""
    from om_admin_callers import DIRECTOR_DUTY, SCHEMA

    source = {'kind': 'monitor', 'by': DIRECTOR_DUTY}
    args, initiator, proof = (op.get(key) for key in ('args', 'initiator', 'verified_caller'))
    if (op.get('capability') != 'dev.orca.maintain' or not isinstance(args, dict)
            or args.get('action') != 'update' or op.get('source') != source
            or not isinstance(initiator, dict) or initiator.get('kind') != 'typed-caller'
            or not isinstance(proof, dict) or proof.get('schema') != SCHEMA
            or proof.get('authority') != {'duty': DIRECTOR_DUTY}
            or proof.get('source') != source or proof.get('epoch') != op.get('epoch')):
        return False
    caller = proof.get('caller')
    return (isinstance(caller, dict) and caller.get('role') == 'director'
            and initiator.get('scope') == st.digest(caller))


def _owner_card_drain_proof(op) -> dict | None:
    """Narrow exact proof binding an owner-card DRAINED maintenance operation to its tap and digest."""
    if not isinstance(op, dict):
        return None
    args = op.get('args')
    source = op.get('source')
    initiator = op.get('initiator')
    drain_card = op.get('drain_card')
    facts = (op.get('plan') or {}).get('facts') if isinstance(op.get('plan'), dict) else None
    if (op.get('capability') != 'dev.orca.maintain'
            or not isinstance(args, dict) or args.get('action') not in ('restart', 'update')
            or args.get('drain') is not True
            or not isinstance(initiator, dict) or initiator.get('kind') != 'owner-card'
            or not isinstance(source, dict) or source.get('kind') != 'owner-card'
            or not isinstance(drain_card, dict) or set(drain_card) != {'id', 'binding'}
            or not isinstance(drain_card.get('id'), str) or not drain_card['id']
            or source.get('id') != drain_card['id']
            or op.get('client_ref') != 'card:' + drain_card['id']
            or type(source.get('update_id')) is not int or source['update_id'] <= 0
            or type(source.get('message_id')) is not int or source['message_id'] <= 0):
        return None
    binding = drain_card.get('binding')
    digest = binding.get('digest') if isinstance(binding, dict) else None
    if (not isinstance(digest, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', digest)
            or not isinstance(facts, dict) or facts.get('drain_digest') != digest):
        return None
    return {
        'card_id': drain_card['id'],
        'update_id': source['update_id'],
        'message_id': source['message_id'],
        'drain_digest': digest,
        'admission_digest': st.digest(_lifecycle_admission(op)),
    }


def _owner_card_drain_authorized(intent, op, auth, admin, state) -> bool:
    """Verify an owner-card DRAINED window against the recorded tap, operation, sealed stop, and executor."""
    proof = _owner_card_drain_proof(op)
    if (proof is None or intent.get('operation') != op['id']
            or auth.get('capability') != 'dev.orca.maintain'
            or auth.get('source') != 'owner-card'
            or _instant(auth.get('decided_at')) != _instant(op.get('created_at'))
            or auth.get('owner_card_drain') != proof):
        return False
    import om_admin_capabilities as caps
    from om_admin import Refusal
    try:
        row = admin._effect_drain_card(op, caps.get('dev.orca.maintain'), locked=True, check_fresh=False)
    except (Refusal, OSError, ValueError, KeyError, st.StoreError):
        return False
    if (row.get('id') != proof['card_id']
            or (row.get('answer_source') or {}).get('update_id') != proof['update_id']
            or (row.get('card') or {}).get('message_id') != proof['message_id']
            or row.get('confirm_operation') != op['id']):
        return False
    lc = op.get('orca_lifecycle')
    if lc is not None:
        if not isinstance(lc, dict) or not isinstance(lc.get('root'), dict) or not isinstance(lc.get('executor'), dict):
            return False
        root_win = lc['root']
        allowed_ids = {root_win.get('id')}
        for key in ('current', 'pending'):
            part = lc.get(key)
            if isinstance(part, dict) and part.get('id'):
                allowed_ids.add(part['id'])
        if intent.get('id') not in allowed_ids:
            return False
        try:
            admission = _lifecycle_part(root_win, 'lifecycle_admission')
        except (OSError, ValueError, KeyError, TypeError):
            return False
        if (admission.get('intent') != root_win.get('digest')
                or admission.get('operation') != op['id']
                or admission.get('executor') != lc['executor']
                or admission.get('admission') != proof['admission_digest']):
            return False
        if lc.get('crossed') is True and isinstance(lc.get('current'), dict) and intent.get('id') == lc['current'].get('id'):
            try:
                cross = _lifecycle_part(lc['current'], 'lifecycle_crossed')
            except (OSError, ValueError, KeyError, TypeError):
                return False
            if (cross.get('intent') != lc['current'].get('digest')
                    or cross.get('operation') != op['id']
                    or cross.get('executor') != lc['executor']
                    or cross.get('root') != root_win.get('id')
                    or cross.get('command_returned') is not True):
                return False
    return True


def maintenance(store, op_id) -> dict:
    """The owner admission of one dev.orca.maintain operation: CE admitted it, and when."""
    op = store.read(op_id)
    state = _state(store)
    source = op.get('source') if isinstance(op.get('source'), dict) else {}
    caller = op.get('verified_caller') if isinstance(op.get('verified_caller'), dict) else {}
    decided = _instant(op.get('created_at'))
    admission = {'kind': 'owner_admission', 'op': op_id, 'capability': op.get('capability'),
                 'action': (op.get('args') or {}).get('action'),
                 'source': str(source.get('kind') or (op.get('initiator') or {}).get('kind') or 'unknown')[:40],
                 'caller': str(caller.get('role') or caller.get('kind') or '')[:40] or None,
                 'decided_at': utc(decided) if decided is not None else None,
                 'epoch': op.get('epoch'), 'mode': state.get('mode'), 'store_instance': op.get('store_instance')}
    if _director_standing_update(op):
        admission['caller'] = 'director'
        admission['standing_update_digest'] = st.digest(_lifecycle_admission(op))
    else:
        drain_proof = _owner_card_drain_proof(op)
        if drain_proof is not None:
            admission['owner_card_drain'] = drain_proof
    return admission


# ---------- the write-once parts ----------

def _write_once(path: pathlib.Path, value: dict):
    """Create path with value once: an fsynced temporary file linked into place (EEXIST if it exists)."""
    path.parent.mkdir(mode=0o700, exist_ok=True)       # inside the admin store, which setup creates
    if path.parent.is_symlink():
        raise OSError('Refusing a symlinked Orca window folder: ' + str(path.parent))
    tmp = path.parent / ('.' + path.name + '.' + secrets.token_hex(6))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o400)
    try:
        try:
            view = memoryview(st.canonical(value))
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.link(tmp, path)
    finally:
        os.unlink(tmp)
    dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _warn(text):
    try:
        from omctl.style import echo
        echo('WARNING: ' + text)
    except ImportError:
        print('WARNING: ' + text)


_CAPTURE_DIAGNOSTICS = contextvars.ContextVar('om_orca_window_capture_diagnostics', default=None)


@contextlib.contextmanager
def capture_diagnostics_scope(diagnostics):
    token = _CAPTURE_DIAGNOSTICS.set(diagnostics)
    try:
        yield
    finally:
        _CAPTURE_DIAGNOSTICS.reset(token)


def begin(*, operation, effect, kind, authorization, read=None, root=None, clock=time.time, snapshot=None,
          lead_settings=None, capture_diagnostics=None, ends_agents=False) -> dict | None:
    """The intent part, after the owner's authorization and immediately before the stop.

    None, and nothing written, when Orca is not running (nothing to end) or the record cannot be written:
    the stop then goes ahead as before (never a false window). When `snapshot` is provided (from an
    exact drain census), binds the window and sealed resume manifest directly to that verified snapshot
    and fails closed if the running invocation diverged. `ends_agents` is a stop that no agent outlives,
    whatever the unit's KillMode: a reboot."""
    if kind not in KINDS or not STEP.fullmatch(str(operation)) or not STEP.fullmatch(str(effect)):
        raise ValueError('Malformed Orca window step.')
    service = _service()
    if service.get('ActiveState') != 'active' or not service.get('InvocationID'):
        return None
    if snapshot is not None:
        if (not isinstance(snapshot, dict) or snapshot.get('down') is not False
                or not _text(snapshot.get('runtime'))
                or not isinstance(snapshot.get('live_handles'), list)
                or not isinstance(snapshot.get('processes'), dict)
                or not snapshot.get('invocation')
                or service.get('InvocationID') != snapshot.get('invocation')
                or service.get('ControlGroup') != snapshot.get('control_group')
                or str(service.get('MainPID')) not in snapshot['processes']):
            raise ValueError('Orca invocation or session snapshot changed before window seal; Orca was not stopped.')
        final = {
            'old_runtime': snapshot['runtime'],
            'live_handles': sorted(snapshot['live_handles']),
            'complete': True,
            'reason': None,
            'at': utc(clock()),
        }
        processes = dict(snapshot['processes'])
    else:
        for _attempt in range(2):
            # One stable invocation answers the read and owns the processes: systemd before and after agree.
            final = final_read(read, clock)
            processes = _processes(service.get('ControlGroup'))
            again = _service()
            if all(again.get(k) == service.get(k) for k in ('ActiveState', 'InvocationID', 'MainPID', 'ControlGroup')):
                break
            service = again
            if service.get('ActiveState') != 'active' or not service.get('InvocationID'):
                return None
        else:
            final = dict(final, old_runtime=None, live_handles=None, complete=False,
                         reason='Orca\'s invocation changed during the final read')
            service, processes = {}, None
        if processes is not None and (str(service.get('MainPID')) not in processes):
            processes = None                 # not this invocation's process tree: its end cannot be proved
    ident = 'win-' + secrets.token_hex(6)
    kill_mode = service.get('KillMode') if service.get('KillMode') in ('process', 'mixed') else None
    survival = {}
    if kill_mode is not None:
        main_pid = str(service.get('MainPID') or '') or None
        main_start = processes.get(main_pid) if isinstance(processes, dict) and main_pid else None
        agents_survive = False
        if kill_mode == 'process' and not ends_agents:
            try:
                import om_orca
                agents_survive = om_orca.running_kill_mode() == 'process'
            except SOFT:
                agents_survive = False
        survival = {'kill_mode': kill_mode, 'main_pid': main_pid, 'main_start': main_start,
                    'agents_survive': agents_survive}
    intent = {'schema': PART, 'part': 'intent', 'id': ident, 'operation': operation, 'effect': effect, 'kind': kind,
              'authorization': authorization, 'old_runtime': final['old_runtime'],
              'live_handles': final['live_handles'], 'final_read': {k: final[k] for k in ('at', 'complete', 'reason')},
              'invocation': service.get('InvocationID') or None, 'processes': processes,
              'control_group': service.get('ControlGroup') or None,
              'store_instance': (authorization or {}).get('store_instance') if isinstance(authorization, dict) else None,
              'boot_id': _boot_id(), 'captured_at': utc(clock()), **survival}
    path = pathlib.Path(root or ROOT) / (_key(final['old_runtime']) + '.' + ident + '.intent.json')
    try:
        _write_once(path, intent)
    except OSError as e:
        _warn('OS could not record this Orca window (' + type(e).__name__ + '); the stop goes ahead.')
        return None
    if not final['complete']:
        _warn('OS recorded this Orca window, but not which terminals were live (' + str(final['reason']) + ').')
    if processes is None and intent['invocation']:
        _warn('OS recorded this Orca window, but could not read the process tree it stops.')
    handle = {'id': ident, 'path': str(path), 'digest': st.digest(intent), 'invocation': intent['invocation'],
            'processes': processes, 'control_group': intent['control_group'], 'old_runtime': final['old_runtime'],
            'kind': kind, **survival}
    try:
        import om_orca_resume
        capture_kw = {}
        if lead_settings:
            capture_kw['lead_settings'] = lead_settings
        if final.get('terminal_meta'):
            capture_kw['terminal_meta'] = final['terminal_meta']
        diag = _CAPTURE_DIAGNOSTICS.get() if capture_diagnostics is None else capture_diagnostics
        if diag is not None:
            capture_kw['capture_diagnostics'] = diag
        om_orca_resume.capture(handle, intent, **capture_kw)
    except SOFT:
        _warn('OS could not record the Orca session resume manifest; the window remains, and recovery needs inspection.')
        raise RuntimeError('The required Orca resume manifest could not be written; Orca was not stopped.') from None
    return handle


def step(authorization, kind, operation, effect, **kw) -> dict | None:
    """begin() for one owner-authorized step, or None without one. It never fails the stop it records.

    `authorization` is the recorded authorization, or a callable that reads it at this moment (a
    maintenance operation's admission, read at its gate)."""
    if authorization is None:
        return None
    try:
        auth = authorization() if callable(authorization) else authorization
        return begin(operation=operation, effect=effect, kind=kind, authorization=auth, **kw)
    except SOFT as e:
        _warn('OS could not record this Orca window (' + type(e).__name__ + '); the stop goes ahead.')
        return None


def host_update_step(authorization, kind, effect) -> dict | None:
    """Capture the open Coordinators before the owner's final host-update stop census."""
    settings, diagnostics = {}, None
    if (authorization and authorization.get('kind') == 'owner_drained'
            and authorization.get('command') == 'host update apply'
            and authorization.get('owner_shell') is True):
        from om_admin_fam_pod import Native
        from om_orca_resume import capture_coordinators

        diagnostics = {}
        try:
            store = _default_store()
            settings = capture_coordinators(Native('os', store=store), diagnostics=diagnostics)
        except SOFT as error:
            diagnostics = {'status': 'error', 'reason': f'{type(error).__name__}: {error}'}
            _warn('Open Coordinators could not be captured (' + type(error).__name__ + ').')
    with capture_diagnostics_scope(diagnostics):
        return step(authorization, kind, command_id(), effect,
                    **({'lead_settings': settings} if settings else {}))


def after_ready(handle) -> bool:
    """The after part from the current invocation's readiness record, when there is a window to complete."""
    if not handle:
        return False
    try:
        import om_orca
        return after(handle, om_orca.latest_ready().get('runtimeId'))
    except SOFT:
        return False


def _boot_id():
    try:
        return st.boot_id()
    except OSError:
        return None


def _part(handle, name, fields):
    path = pathlib.Path(handle['path'][:-len('intent.json')] + name + '.json')
    _write_once(path, {'schema': PART, 'part': name, 'id': handle['id'], 'intent': handle['digest'], **fields})


def ended(handle) -> bool:
    """Positive proof that the recorded invocation ended: under KillMode=process, systemd no longer runs
    it, its recorded MainPID exited, and when stopped nobody holds Orca's profile database open (survivors
    in the cgroup are allowed). Under KillMode=mixed or unknown, requires the full empty-cgroup proof."""
    processes = handle.get('processes') if handle else None
    if not handle or not handle.get('invocation') or not isinstance(processes, dict) or not processes:
        return False
    try:
        service = _service()
        now_inv = service.get('InvocationID') or None
        if handle.get('kill_mode') == 'process':
            main_pid, main_start = handle.get('main_pid'), handle.get('main_start')
            if not main_pid or main_start is None:
                return False
            if service.get('ActiveState') in ('inactive', 'failed') and service.get('MainPID') == '0':
                if om_orca_proc.database_open():
                    return False
            elif service.get('ActiveState') == 'active' and now_inv and now_inv != handle['invocation']:
                pass
            else:
                return False
            return _start(main_pid) != main_start
        if service.get('ActiveState') in ('inactive', 'failed') and service.get('MainPID') == '0':
            # Nothing runs: CE's clean-stop rule, the unit's cgroup holds no process (the one systemd names now
            # and the one recorded at the final read: an inactive unit may name none).
            from om_orca_update import _live_processes
            if any(_live_processes({'ControlGroup': group or ''})
                   for group in {service.get('ControlGroup'), handle.get('control_group')}):
                return False
        elif service.get('ActiveState') == 'active' and now_inv and now_inv != handle['invocation']:
            # A new invocation runs: nothing in the unit is older than its main process, which systemd
            # started only after the old invocation stopped (a child forked late and left behind is older).
            main_start = _start(service.get('MainPID'))
            current = _processes(service.get('ControlGroup'))
            if main_start is None or not current or any(start < main_start for start in current.values()):
                return False
        else:
            return False
        return not any(_start(pid) == start for pid, start in processes.items())
    except SOFT:
        return False                     # unreadable is unproved, never absence


def stopped(handle, *, clock=time.time) -> bool:
    """The stopped part, only with positive proof that the stopped invocation ended (ended above)."""
    if not ended(handle):
        return False
    service = _service()
    now_inv = service.get('InvocationID') or None
    try:
        _part(handle, 'stopped', {'stopped_at': utc(clock()), 'invocation_now': now_inv})
    except FileExistsError:
        return True
    except SOFT as e:
        _warn('OS could not record that Orca stopped (' + type(e).__name__ + ').')
        return False
    return True


def after(handle, runtime, *, clock=time.time) -> bool:
    """The after part: the runtime of the next ready server."""
    if not handle or not _text(runtime) or runtime == handle.get('old_runtime'):
        return False
    import om_orca_resume
    if om_orca_resume.defer(handle, runtime):
        return True
    try:
        _part(handle, 'after', {'after_runtime': runtime, 'at': utc(clock())})
    except SOFT:
        return False
    try:
        om_orca_resume.restore(handle, runtime)
    except Unknown as error:
        _warn('Orca is ready; its session recovery is unverified: ' + str(error))
    except SOFT:
        _warn('Orca is ready; its session recovery is unverified. The root resume manifest is retained.')
    return True


def settle_start(runtime, *, root=None, clock=time.time) -> bool:
    """Settle every still-owed window at final readiness, retaining each original authorization."""
    try:
        events = _events(pathlib.Path(root or ROOT))
        if not events or any(e['bad'] or _instant(e['intent'].get('captured_at')) is None for e in events):
            return False
        completed = False
        for event in events:
            intent = event['intent']
            if event['stopped'] is None or event['after'] is not None or intent.get('boot_id') != _boot_id():
                continue
            handle = event_handle(event)
            if not _retired_window(event) and ended(handle):
                completed = after(handle, runtime, clock=clock) or completed
        import om_orca_resume
        if not om_orca_resume.defer(None, runtime):
            om_orca_resume.restore(None, runtime)
        return completed
    except SOFT:
        return False                     # Orca has started; damaged history only leaves after_runtime unset


def event_handle(event):
    intent = event['intent']
    extra = {key: intent[key] for key in ('kill_mode', 'main_pid', 'main_start', 'agents_survive') if key in intent}
    return {'id': intent['id'], 'path': event['path'], 'digest': st.digest(intent),
            **{key: intent.get(key) for key in ('old_runtime', 'invocation', 'processes', 'control_group', 'kind')},
            **extra}


def _retired_window(event):
    """A verified retirement settles resume work even for a legacy stop-only window."""
    import om_orca_resume

    if event['bad'] or event['stopped'] is None:
        return False
    handle = event_handle(event)
    try:
        manifest = om_orca_resume.load(handle['id'])
        return 'retirement' in manifest and _sealed_manifest(manifest, handle)
    except UNREADABLE:
        return False


def closed_window_times(event) -> tuple[float, float, float, str] | None:
    """Return (captured_at, stopped_at, ready_at, after_runtime) for a validly closed window, else None."""
    if not isinstance(event, dict) or event.get('bad'):
        return None
    intent, stopped, ready = event.get('intent'), event.get('stopped'), event.get('after')
    if not isinstance(intent, dict) or not isinstance(stopped, dict) or not isinstance(ready, dict):
        return None
    captured_at = _instant(intent.get('captured_at'))
    stopped_at = _instant(stopped.get('stopped_at'))
    ready_at = _instant(ready.get('at'))
    runtime = ready.get('after_runtime')
    if (None in (captured_at, stopped_at, ready_at) or not captured_at <= stopped_at <= ready_at
            or not _text(runtime) or runtime == intent.get('old_runtime')):
        return None
    return captured_at, stopped_at, ready_at, runtime


def successor_proof(event: dict, manifest: dict) -> dict:
    """Durable cryptographic binding to one verified closed successor and its sealed manifest."""
    return {
        'intent': st.digest(event['intent']),
        'stopped': st.digest(event['stopped']),
        'after': st.digest(event['after']),
        'manifest_seal': manifest['seal'],
    }


def _valid_settled_record(settled, intent, stopped, after) -> bool:
    """Validate a write-once settled part bound to one closed window's exact intent, stopped, and after digests."""
    expected = {'schema', 'part', 'id', 'intent', 'stopped', 'after', 'reason', 'superseded_by', 'successor', 'settled_at'}
    if (not isinstance(settled, dict) or set(settled) != expected
            or settled['schema'] != PART or settled['part'] != 'settled'
            or settled['id'] != intent.get('id')
            or settled['intent'] != st.digest(intent)
            or settled['stopped'] != st.digest(stopped)
            or settled['after'] != st.digest(after)
            or settled['reason'] != SUPERSEDED_MISSING_MANIFEST_REASON
            or not isinstance(settled['superseded_by'], str) or not ID.fullmatch(settled['superseded_by'])
            or settled['superseded_by'] == intent.get('id') or _instant(settled['settled_at']) is None
            or closed_window_times({'intent': intent, 'stopped': stopped, 'after': after, 'bad': False}) is None):
        return False
    succ = settled['successor']
    return (isinstance(succ, dict) and set(succ) == {'intent', 'stopped', 'after', 'manifest_seal'}
            and all(isinstance(succ[k], str) and _DIGEST.fullmatch(succ[k]) for k in succ))


def prepare_settled_record(event: dict, successor_event: dict, successor_manifest: dict, *, clock=time.time):
    """Validate and build one write-once settled part bound to a later verified closed successor."""
    old_times, succ_times = closed_window_times(event), closed_window_times(successor_event)
    if old_times is None or succ_times is None or not old_times[2] < succ_times[0]:
        raise Unknown('Orca window chronology does not prove a later closed successor.')
    handle, succ_handle = event_handle(event), event_handle(successor_event)
    if succ_handle['id'] == handle['id'] or not _sealed_manifest(successor_manifest, succ_handle):
        raise Unknown('Successor Orca window is not sealed to its recovery manifest.')
    fields = {
        'stopped': st.digest(event['stopped']),
        'after': st.digest(event['after']),
        'reason': SUPERSEDED_MISSING_MANIFEST_REASON,
        'superseded_by': succ_handle['id'],
        'successor': successor_proof(successor_event, successor_manifest),
        'settled_at': utc(clock()),
    }
    record = {'schema': PART, 'part': 'settled', 'id': handle['id'], 'intent': handle['digest'], **fields}
    path = pathlib.Path(handle['path'][:-len('intent.json')] + 'settled.json')
    if not _valid_settled_record(record, event['intent'], event['stopped'], event['after']) or path.parent.is_symlink():
        raise Unknown('Settled window record failed preflight validation.')
    try:
        os.lstat(path)
    except FileNotFoundError:
        return handle, path, fields, record
    raise Unknown('Settled window record already exists: ' + str(path))


def write_settled_record(handle: dict, fields: dict) -> pathlib.Path:
    """Persist a pre-validated write-once settled part using the trusted window-part writer."""
    _part(handle, 'settled', fields)
    return pathlib.Path(handle['path'][:-len('intent.json')] + 'settled.json')


def _reboot_only(event) -> bool:
    """What a reboot recorded before it: no Orca stop that a start could close. Its manifest is judged by itself."""
    return (not event['bad'] and event['intent'].get('effect') == 'reboot'
            and event['stopped'] is None and event['after'] is None)


def ready_owed():
    """Skip readiness when the existing stop history and recovery manifests are settled."""
    events = _events(ROOT)
    if not events:
        return False
    for event in events:
        if closed_window_times(event) is None and not _retired_window(event) and not _reboot_only(event):
            break
    else:
        import om_orca_resume
        try:
            if not om_orca_resume.has_owed(events=events):
                return False
        except UNREADABLE:
            # The fast path needs positive proof; the normal readiness path handles uncertainty.
            pass
    import om_orca
    return settle_start(om_orca.latest_ready().get('runtimeId'))


# ---------- reading the parts back ----------

def _read(path: pathlib.Path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_size > 256 * 1024:
            raise ValueError('foreign or oversized window part')
        with os.fdopen(fd, 'rb') as f:
            fd = None
            return json.loads(f.read())
    finally:
        if fd is not None:
            os.close(fd)


def _events(root: pathlib.Path) -> list[dict]:
    """Every event, each {'intent', 'stopped', 'after', 'settled', 'bad', 'path'}."""
    try:
        names = sorted(os.listdir(root))
    except FileNotFoundError:
        return []
    out = []
    for name in names:
        parts = name.split('.')
        if len(parts) != 4 or parts[2] != 'intent' or parts[3] != 'json':
            continue
        path = root / name
        event = {'intent': {}, 'stopped': None, 'after': None, 'settled': None, 'bad': False, 'path': str(path)}
        try:
            intent = _read(path)
            if (not isinstance(intent, dict) or intent.get('schema') != PART or intent.get('part') != 'intent'
                    or intent.get('id') != parts[1] or not ID.fullmatch(parts[1])
                    or _key(intent.get('old_runtime')) != parts[0]):
                raise ValueError('malformed intent')
            event['intent'] = intent
            digest = st.digest(intent)
            for part in ('stopped', 'after'):
                other = root / (parts[0] + '.' + parts[1] + '.' + part + '.json')
                try:
                    value = _read(other)
                except FileNotFoundError:
                    continue
                if (not isinstance(value, dict) or value.get('schema') != PART or value.get('part') != part
                        or value.get('id') != parts[1] or value.get('intent') != digest):
                    raise ValueError('malformed ' + part)
                event[part] = value
            settled_path = root / (parts[0] + '.' + parts[1] + '.settled.json')
            try:
                settled = _read(settled_path)
            except FileNotFoundError:
                settled = None
            if settled is not None:
                if (event['stopped'] is None or event['after'] is None
                        or not _valid_settled_record(settled, intent, event['stopped'], event['after'])):
                    raise ValueError('malformed settled')
                event['settled'] = settled
        except (OSError, ValueError, TypeError, RecursionError):
            event['bad'] = True
        out.append(event)
    return out


# ---------- whether an event's authorization still stands ----------

def _authority(intent, admin, state):
    """None when the event's owner authorization is authentic and current, else the denial condition."""
    auth = intent.get('authorization')
    try:
        instance = admin.store.meta().get('instance')
    except (OSError, ValueError, AttributeError, st.StoreError):
        instance = None
    if not isinstance(auth, dict) or auth.get('mode') != 'normal' or type(auth.get('epoch')) is not int \
            or _instant(auth.get('decided_at')) is None or not instance \
            or auth.get('store_instance') != instance or intent.get('store_instance') != instance:
        return 'window_not_authorized'   # never authority imported from another admin store
    if auth.get('kind') == 'owner_drained':
        if auth.get('confirmation') not in ('typed', 'pre-answered') or auth.get('owner_shell') is not True:
            return 'window_not_authorized'
    elif auth.get('kind') == 'owner_admission':
        try:
            op = admin.store.read(auth.get('op'))
        except (OSError, ValueError, TypeError, st.StoreError):
            return 'window_not_authorized'
        from om_admin_fam_pod import owner_source as admitted_owner_source
        if (not isinstance(op, dict) or op.get('id') != auth.get('op') or op.get('capability') != 'dev.orca.maintain'
                or (op.get('args') or {}).get('action') not in ('restart', 'update')
                or (op.get('args') or {}).get('action') != auth.get('action') or op.get('epoch') != auth['epoch']
                or op.get('store_instance') != instance or op.get('state') in ('requested', 'planned', 'rejected')):
            return 'window_not_authorized'
        if 'standing_update_digest' in auth:
            if not (_director_standing_update(op)
                    and intent.get('operation') == op['id'] and auth.get('capability') == op['capability']
                    and auth.get('source') == 'monitor' and auth.get('caller') == 'director'
                    and _instant(auth['decided_at']) == _instant(op.get('created_at'))
                    and auth['standing_update_digest'] == st.digest(_lifecycle_admission(op))):
                return 'window_not_authorized'
        elif 'owner_card_drain' in auth:
            if not _owner_card_drain_authorized(intent, op, auth, admin, state):
                return 'window_not_authorized'
        elif admitted_owner_source(op) is None:
            return 'window_not_authorized'
        if op.get('state') in CANCELLED or op.get('cancel'):
            return 'window_authority_stale'   # a cancel stays recorded whatever the operation settles as
    else:
        return 'window_not_authorized'
    if state.get('mode') != 'normal' or state.get('epoch') != auth['epoch']:
        return 'window_authority_stale'
    return None
