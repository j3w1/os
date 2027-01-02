"""CE's typed admission core: native callers act on bound owner requests or their own duties.

Requests arrive through the existing integrations:

- the Hermes broker socket (om-hermes-broker.socket): the permanent Hermes process and the
  owner-launched chats, pinned by pidfd and per-message credentials (om_peer);
- the admission socket (om-gov-admission.socket): the Telegram relay's /os_* commands, protected
  owner input, and controller peer classification. The monitor calls this module in process.
- the owner's own terminal: `sudo omctl host admin …`, checked in process (owner_principal).
- the owner-request socket: exact native Director, repository lead and Analyst
  callers, verified by om_admin_callers with Flow and protected role/work records.

Hermes only hands over verified owner requests, reads records and explains them.
Its historical operation records remain readable; new typed effects belong to
the verified callers. The relay and monitor retain their private integrations.

A change Hermes asks for names the owner instruction it acts on (`source`): a message the relay
received in the owner's Telegram DM, GitHub content GitHub attributes to the owner's numeric
account id, or the owner's own chat. Admission verifies that reference with the integration that
saw it and never trusts text the model wrote. A verified request runs at once; there is no
approval step. A disruptive row (class D), or a command that states a consequence, first sends the
owner one line.

What remains is reliability: plans that bind exact commits and native facts, locks that serialize
conflicting work, durable records, deduplication by instruction (a retried or redelivered
instruction finds its first operation), executor units outside the caller's lifetime, and outcomes
that are never assumed (unknown until native readback).

Owner-level work (owner.exec) runs with the owner's authority and sudo. It is not a sandbox, and a
verified source is not a correct interpretation: a caller can misread an instruction it attributed
correctly. Credentials never pass through this module.

Ephemeral values (4.5.0, PES #149 PoD#18; om_admin_capabilities says which rows take them). A request may
carry `ephemeral`, the values a row declares beside its args (a password the owner gave Hermes, a note). They
are checked, then exist only in this process's memory and in one sealed memory file the root step reads on its
stdin: never in the operation, its digests, plan, result, notices or anything this module writes. The other
way, a row's step may hand back an ephemeral output (a value Hermes asked to read, a proposal's old and new
passwords). Such a row always runs with --wait --pipe, the executor prints the output on that pipe, and
launch_step returns it in this one reply as `ephemeral`; it is parsed from the step's stdout and kept nowhere.
A reply that is lost loses it, and a duplicate request never gets it again.
"""
from __future__ import annotations

import contextlib
import copy
import errno
import fcntl
import hashlib
import html
import json
import logging
import os
import pathlib
import re
import secrets
import socket
import sqlite3
import stat
import struct
import subprocess
import time

import om_admin_capabilities as caps
import om_admin_families as families
import om_admin_store as st
import om_core as c

INSTALLED = c.INSTALLED
POLICY = c.ETC / 'admin.json'
RUN = pathlib.Path('/run/om-admin')
ADMISSION_SOCKET = RUN / 'admission.sock'
CREDENTIAL_SOCKET = RUN / 'credential.sock'
EXEC_BIN = INSTALLED / 'bin/om-admin-exec'
SETTLE_BIN = INSTALLED / 'bin/om-admin-settle'
PYTHON = '/usr/bin/python3'
NSENTER = '/usr/bin/nsenter'
GOVX = 'om-govx-'
#: Root executor units (profile root): CE's own root operations.
GOVR = 'om-govr-'
#: A family front started in its own unit (a waiting operation whose blocker settled): root, one operation.
GOVF = 'om-govf-'
#: Owner-level units (profile owner): owner.exec and the owner-run rows, as the owner with sudo.
OWNER_UNIT = 'om-admin-'
#: Held by pacman for a package transaction: a stop or a cancel never ends a run holding it.
PACMAN_LOCK = pathlib.Path('/var/lib/pacman/db.lck')
#: Owner-level runs a stop or a cancel ends (systemctl stop): arbitrary commands, never a release.
STOPPABLE = frozenset({'owner.exec'})
GOVX_UNIT = re.compile(r'om-gov[xr]-([0-9a-f]{12})-([1-9][0-9]?)\.service\Z')
#: How long a settlement write waits for the store lock. Other OS processes hold it for up to about 0.5 s.
SETTLEMENT_LOCK_WAIT_S = 5.0
#: Where each executor kind leaves its result for settle (StateDirectory=; DynamicUser's is private).
RESULT_ROOTS = {GOVX: pathlib.Path('/var/lib/private/om-govx'), GOVR: pathlib.Path('/var/lib/om-govr')}
RELAY_UNIT = 'om-telegram-relay.service'
MONITOR_UNIT = 'om-monitor.service'
REQUEST_LIMIT = 1024 * 1024
REPLY_LIMIT = 512 * 1024
OWNER_HINT = 'sudo omctl host admin'
#: States that hold an operation's resources. An unknown outcome keeps them until it is reconciled:
#: a second change on the same resource must not race an effect nobody can see.
RESERVING = frozenset({'starting', 'running', 'cancel-requested', 'unknown'})
# Native transactions finish at their own safe boundary; only probes have wrapper deadlines.
TRANSACTION_ROWS = frozenset({'dev.release.install', 'dev.system.maintain', 'dev.pins.publish',
                              'dev.hermes.restart', 'dev.orca.maintain',
                              'dev.hermes.configure'})
SOURCE_KINDS = ('telegram', 'github', 'chat')
#: Rows that wait for the owner's protected input in Telegram (a password reply), consumed by a root step that
#: reads it from a sealed memory file on its stdin; the relay delivers it to admission (pm.input.deliver).
INPUT_ROWS = frozenset({'secrets.pm.password', 'secrets.input'})
#: Password Manager protected input stays at 4096 UTF-8 bytes; ordinary inputs use om_vault_api.MAX_VALUE.
MAX_INPUT_BYTES = 4096
#: How long the root step that consumes it may run: well inside the admission instance's own 300 s limit.
INPUT_STEP_S = 150
#: Persisted verdict when an uncertain read-only probe is automatically settled as failed (#590).
READONLY_PROBE_VERDICT = 'read-only probe; no effect; retried by the next probe'


def is_readonly_probe(op) -> bool:
    """True only when the authoritative live capability declares class O (read-only) and the record explicitly records class O."""
    if not isinstance(op, dict):
        return False
    cap_id = op.get('capability')
    if not isinstance(cap_id, str):
        return False
    cap = caps.BY_ID.get(cap_id)
    if cap is None or cap.cls != 'O' or cap.profile == 'internal' or cap.family == 'A':
        return False
    return op.get('class') == 'O'


def _same_operation_identity(current, inspected) -> bool:
    """True when current still names the same operation record as inspected."""
    return (isinstance(current, dict) and isinstance(inspected, dict)
            and current.get('id') == inspected.get('id')
            and current.get('capability') == inspected.get('capability')
            and current.get('class') == inspected.get('class')
            and current.get('created_at') == inspected.get('created_at'))


def _same_front_context(current, inspected) -> bool:
    """True when current still matches inspected's operation identity, claims, history, and work."""
    return (_same_operation_identity(current, inspected)
            and current.get('history') == inspected.get('history')
            and current.get('front_claimed') == inspected.get('front_claimed')
            and current.get('launch_claimed') == inspected.get('launch_claimed')
            and current.get('launch_intent') == inspected.get('launch_intent')
            and current.get('launch_handoff') == inspected.get('launch_handoff')
            and current.get('launch_attempts') == inspected.get('launch_attempts')
            and current.get('work') == inspected.get('work'))


_UNIT_ENDED_STATES = frozenset({'inactive', 'failed'})
_UNIT_SHOW_KEYS = frozenset({'ActiveState', 'InvocationID', 'LoadState'})


def _unit_show_properties(out_text, keys):
    if isinstance(out_text, bytes):
        text = out_text.decode('utf-8', errors='replace')
    elif isinstance(out_text, str):
        text = out_text
    else:
        return {}
    props = {}
    for line in text.splitlines():
        if '=' not in line:
            return {}
        k, v = line.split('=', 1)
        if k not in keys or k in props:
            return {}
        props[k] = v.strip()
    return props


def _unit_ended_evidence(rc, out_text, *, allow_collected=False) -> tuple[bool, str | None]:
    """Recognize an ended invocation, or explicit collection when the caller already has exit evidence."""
    return _ended_invocation(rc, _unit_show_properties(out_text, _UNIT_SHOW_KEYS), allow_collected=allow_collected)


def _ended_invocation(rc, props, *, allow_collected=False) -> tuple[bool, str | None]:
    invocation = props.get('InvocationID', '')
    if props.get('LoadState') == 'not-found':
        collected = props.get('ActiveState') == 'inactive' and 'InvocationID' in props and not invocation
        return (True, '') if allow_collected and collected else (False, None)
    if rc or props.get('ActiveState') not in _UNIT_ENDED_STATES:
        return False, None
    if 'LoadState' in props and (props['LoadState'] != 'loaded' or not invocation):
        return False, None
    return True, invocation


def _same_step_identity(current, inspected, observed_invocation=None) -> bool:
    """True when current matches inspected's step identity fields and any native invocation observation."""
    if not isinstance(current, dict) or not isinstance(inspected, dict):
        return False
    if (current.get('n') != inspected.get('n')
            or current.get('unit') != inspected.get('unit')
            or current.get('invocation_id') != inspected.get('invocation_id')
            or current.get('started_at') != inspected.get('started_at')
            or current.get('kind') != inspected.get('kind')):
        return False
    if observed_invocation is not None:
        recorded = current.get('invocation_id')
        if recorded and (not isinstance(observed_invocation, str) or not observed_invocation or observed_invocation != recorded):
            return False
    return True


def _same_open_step(op, inspected_step, observed_invocation=None) -> bool:
    """True when op's current last step still matches the unlocked inspected step and remains open."""
    steps = op.get('steps')
    if not isinstance(steps, list) or not steps:
        return False
    current = steps[-1]
    if not _same_step_identity(current, inspected_step, observed_invocation):
        return False
    return current.get('state') in ('starting', 'running', 'unknown', None) and not current.get('settled_at')


def _fail_open_step(op) -> None:
    """Mark an unsettled final step failed when settling an uncertain read-only probe."""
    steps = op.get('steps')
    if isinstance(steps, list) and steps:
        last = steps[-1]
        if isinstance(last, dict) and last.get('state') in ('starting', 'running', 'unknown', None):
            last['state'] = 'failed'
            last.setdefault('settled_at', c.iso_now().isoformat())


class Refusal(Exception):
    def __init__(self, code, message, *, control_error=None, reason=None):
        super().__init__(message)
        self.code = code
        self.control_error = control_error
        self.reason = reason


CONTROL_REFUSAL_CODES = frozenset({'control_state_unavailable', 'control_state_needs_check'})
CALLER_REFUSALS = frozenset({('om_owner_requests', 'Refused'), ('om_owner_requests', 'SenderChanged'),
                             ('om_admin_callers', 'DirectorCensusRefused')})
#: #1335: every field of a planned record whose start left no trace. Any other field, such as a card, an intent, a
#: claim, a wait or an owed check, keeps the record open.
UNSTARTED_FIELDS = frozenset({
    'id', 'schema', 'store_instance', 'created_at', 'updated_at', 'history', 'state', 'steps', 'request_digest',
    'inputs_digest', 'initiator', 'client_ref', 'source', 'once', 'capability', 'class', 'args', 'plan', 'plan_digest',
    'epoch', 'notices', 'notice', 'verified_caller', 'watch'})
STRANDED_AFTER_S = 300
LAUNCH_GENERATION_ENV = 'OM_ADMIN_LAUNCH_GENERATION'


def _is_control_fault(error) -> bool:
    return (isinstance(error, st.ControlStateError)
            or isinstance(error, Refusal) and error.code in CONTROL_REFUSAL_CODES)


def _definite_refusal(error) -> bool:
    """A refusal that proves the start did nothing. A typed caller's or continuation's own refusal (exactly
    om_owner_requests.Refused or SenderChanged, or the Director's process census, #1335) is definite too; an
    Unavailable read, any other subclass or error is not. Matched by type name, so a start never needs those
    modules importable."""
    return ((type(error).__module__, type(error).__name__) in CALLER_REFUSALS
            or (isinstance(error, Refusal) and error.code not in CONTROL_REFUSAL_CODES))


def _retryable_control_read(error) -> bool:
    control = error.control_error if isinstance(error, Refusal) else error
    return isinstance(control, st.ControlStateError) and control.retryable_read


# ---------- the accepted policy ----------

POLICY_DEFAULT = {
    'schema_version': 1,
    # The owner as GitHub knows them: {login, github_id}. Bound by `host admin setup` from the owner's
    # own gh login; GitHub sources are verified against the numeric id. Unset: nothing runs.
    'owner': None,
    # ce-edge as the owner accepted it: {address, host_key ("ssh-ed25519 …"), user}. Unset: no E family.
    'edge': None,
    # Optional owner SSH login for governed gateway release install: {user}. Reuses edge.address and edge.host_key.
    'edge_release': None,
}
#: Retired policy keys. The release migration drops them (om_admin_setup.migrate_policy); a
#: release refuses to install while one remains (om_admin_setup.retired_keys).
RETIRED_POLICY_KEYS = ('repos', 'extra_repos', 'routine_repair', 'objective_projects', 'card_ttl_minutes',
                       'envelope_max_hours', 'ret')
EDGE_HOST_KEY = re.compile(r'ssh-ed25519 [A-Za-z0-9+/]{68}\Z')


def ed25519_host_key(text) -> bool:
    """An OpenSSH ed25519 public key that decodes to its 51-byte wire form, not merely its shape."""
    import base64
    if not EDGE_HOST_KEY.fullmatch(str(text)):
        return False
    try:
        blob = base64.b64decode(str(text)[len('ssh-ed25519 '):], validate=True)     # 68 chars: 51 bytes, no padding
    except ValueError:
        return False
    return len(blob) == 51 and blob[:15] == b'\0\0\0\x0bssh-ed25519' and blob[15:19] == b'\0\0\0\x20'


def validate_policy(data, registered) -> dict:
    if not isinstance(data, dict):
        raise Refusal('policy', str(POLICY) + ' must hold a JSON object.')
    unknown = set(data) - set(POLICY_DEFAULT)
    if unknown:
        raise Refusal('policy', str(POLICY) + ': unknown keys ' + ', '.join(sorted(unknown)))
    d = {**POLICY_DEFAULT, **data}
    if d['schema_version'] != 1:
        raise Refusal('policy', str(POLICY) + ': schema_version must be 1.')
    owner = d['owner']
    if owner is not None and not (isinstance(owner, dict) and set(owner) == {'login', 'github_id'}
                                  and owner['login'] == c.OWNER and type(owner['github_id']) is int
                                  and owner['github_id'] > 0):
        raise Refusal('policy', str(POLICY) + ': owner holds exactly login (' + c.OWNER + ') and github_id (a number).')
    if d['edge'] is not None:
        import ipaddress
        edge = d['edge']
        try:
            ok = (isinstance(edge, dict) and set(edge) == {'address', 'host_key', 'user'}
                  and ipaddress.ip_address(edge['address']) is not None and ed25519_host_key(edge['host_key'])
                  and bool(re.fullmatch(r'[a-z_][a-z0-9_-]{0,31}', str(edge['user']))))
        except ValueError:
            ok = False
        if not ok:
            raise Refusal('policy', str(POLICY) + ': edge holds exactly address (an IP), host_key ("ssh-ed25519 …") and user.')
    if d['edge_release'] is not None:
        er = d['edge_release']
        ok = (d['edge'] is not None and isinstance(er, dict) and set(er) == {'user'}
              and bool(re.fullmatch(r'[a-z_][a-z0-9_-]{0,31}', str(er['user']))))
        if not ok:
            raise Refusal('policy', str(POLICY) + ': edge_release holds exactly user and requires edge.')
    return d


def read_policy(registered) -> dict:
    try:
        text = POLICY.read_text()
    except FileNotFoundError:
        return dict(POLICY_DEFAULT)
    return validate_policy(json.loads(text), registered)


@contextlib.contextmanager
def policy_lock():
    """One writer of the accepted policy at a time (`host admin setup`): a lock on
    the folder that holds it, so no lock file of its own is ever left behind."""
    fd = os.open(POLICY.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def plan_digest(plan) -> str:
    """What a plan binds: everything but its notice, which is told to the owner and may change."""
    return st.digest({k: v for k, v in plan.items() if k != 'notice'})


#: A capability's description of its targets and effect: prose for people. It stays in plan_digest, so every
#: recorded digest keeps its meaning, but rewording it alone never makes an admitted operation's plan different
#: (#398 B: 4.6.137's OS rename stranded an operation admitted earlier).
PLAN_PROSE = ('targets', 'effect')
#: The exceptions: a string some code compared, which is therefore exact. Pod's start and continue compared the
#: stored effect with their legacy effect to choose their resource naming. Both are retired (#403); a plan they
#: recorded keeps this binding. No code compares any capability's targets.
PLAN_SEMANTIC = {'pod.objective.start': ('effect',), 'pod.objective.continue': ('effect',)}

#: The family each capability had when plans did not yet record one (4.6.137 and earlier; review a1 F3). A plan
#: recorded without a family binds this one; a capability missing here never admitted such a plan. Never edit it:
#: a later family change is bound by the family each new plan records.
_RELEASED_FAMILIES = {
    'A': (
        'admin.op.cancel', 'admin.resolve', 'admin.resume', 'admin.stop'),
    'D': (
        'dev.hermes.configure', 'dev.hermes.restart', 'dev.host.check', 'dev.maintenance.conditional',
        'dev.orca.maintain', 'dev.orca.status', 'dev.pins.publish', 'dev.preview.down',
        'dev.projects.cleanup', 'dev.projects.cleanup.plan_read', 'dev.reboot', 'dev.release.install',
        'dev.release.plan', 'dev.scratch.sweep',
        'dev.system.maintain', 'dev.unit.start'),
    'E': (
        'edge.health', 'edge.preview.list', 'edge.preview.remove'),
    'G': (
        'github.actions.rerun_failed', 'github.attribution', 'github.identity', 'github.issue.comment',
        'github.issue.create', 'github.issue.edit', 'github.main', 'github.pr.create', 'github.pr.merge',
        'github.read'),
    'O': (
        'admin.capabilities', 'admin.ops', 'ce.evidence', 'ce.host_check', 'ce.net', 'ce.orca',
        'ce.previews', 'ce.projects', 'ce.tasks', 'ce.update_status', 'dev.journal', 'pod.status'),
    'P': (
        'pod.objective.continue', 'pod.objective.followup', 'pod.objective.message',
        'pod.objective.observe', 'pod.objective.reconcile', 'pod.objective.recovery',
        'pod.objective.redeliver', 'pod.objective.retire', 'pod.objective.start'),
    'R': (
        'dev.quota.continue', 'dev.roles.park', 'dev.roles.park_account', 'dev.roles.park_idle',
        'dev.roles.reconcile', 'dev.roles.reestablish', 'dev.roles.resume', 'dev.roles.resume_account',
        'dev.roles.retire', 'dev.roles.start', 'dev.roles.status'),
    'S': (
        'ret.check_stopped', 'ret.drain', 'ret.lifecycle_pin', 'ret.resume', 'ret.status'),
    'T': (
        'task.ensure', 'task.git_commit', 'task.read_file', 'task.run', 'task.write_file'),
    'W': (
        'work.decisions', 'work.handover', 'work.how_decided', 'work.one_off', 'work.overview',
        'work.safe_point', 'work.yolo'),
    'X': (
        'owner.exec', 'owner.file.send', 'secrets.delete', 'secrets.input', 'secrets.plan',
        'secrets.pm.account.add', 'secrets.pm.account.edit', 'secrets.pm.account.move',
        'secrets.pm.account.remove', 'secrets.pm.audit', 'secrets.pm.cert.list', 'secrets.pm.cert.revoke',
        'secrets.pm.default.propose', 'secrets.pm.entry.add', 'secrets.pm.entry.remove',
        'secrets.pm.field.remove', 'secrets.pm.import', 'secrets.pm.note', 'secrets.pm.password',
        'secrets.pm.proposal', 'secrets.pm.removed', 'secrets.pm.restore', 'secrets.pm.search',
        'secrets.pm.show', 'secrets.pm.sync', 'secrets.pm.tree', 'secrets.pm.value', 'secrets.recovery',
        'secrets.restore', 'secrets.reveal', 'secrets.tree'),
    'git': ('git.push',),
}
RELEASED_FAMILY = {capability: family for family, ids in _RELEASED_FAMILIES.items() for capability in ids}


def same_plan(op, fresh) -> bool:
    """The fresh plan is the operation's admitted plan.

    The stored plan must still hash to the stored digest, before anything else. Then the fresh plan matches it
    exactly, or differs from it only in the PLAN_PROSE strings that no code compares. Capability, class, family,
    args, locks, audience and planner facts must all be equal, so a real change of what the operation does refuses.
    A stored plan recorded before plans carried a family binds its capability's RELEASED_FAMILY; its digest and
    its record are unchanged. Admin.plan always records the family; only a substituted planner (a fixture) builds
    a fresh plan without one, and that is compared exactly as before.
    """
    stored, digest = op.get('plan'), op.get('plan_digest')
    if (not isinstance(stored, dict) or not isinstance(fresh, dict) or not isinstance(digest, str)
            or plan_digest(stored) != digest):
        return False
    if 'family' in fresh and 'family' not in stored:
        if fresh['family'] is None or fresh['family'] != RELEASED_FAMILY.get(fresh.get('capability')):
            return False
        fresh = {k: v for k, v in fresh.items() if k != 'family'}
    if plan_digest(fresh) == digest:
        return True
    prose = tuple(k for k in PLAN_PROSE if k not in PLAN_SEMANTIC.get(fresh.get('capability'), ()))
    material = lambda plan: st.canonical({k: v for k, v in plan.items() if k not in ('notice', *prose)})
    return (all(isinstance(plan.get(k), str) for plan in (stored, fresh) for k in prose)
            and material(stored) == material(fresh))


#: The code an executor step runs, bound into the boundary probe's evidence.
EXECUTOR_FILES = ('lib/om_admin.py', 'lib/om_admin_store.py', 'lib/om_admin_capabilities.py', 'lib/om_admin_exec.py',
                  'lib/om_redact.py', 'lib/om_browser_instances.py', 'lib/om_browser.py',
                  'lib/om_delivery.py',
                  'lib/om_admin_callers.py', 'lib/om_hermes_broker.py',
                  'lib/om_owner_requests.py', 'lib/om_decisions.py', 'lib/om_roles_thin.py',
                  'lib/om_orca_names.py', 'lib/om_work/__init__.py', 'lib/om_work/parts.py', 'lib/om_work/projection.py', 'lib/om_work/live_feed.py',
                                    'lib/om_lead_tasks.py',
                  'lib/om_admin_credential.py', 'lib/om_peer.py', 'bin/om-admin-exec', 'bin/om-admin-settle',
                  'bin/om-admin-credential', 'lib/om_admin_families.py', 'lib/om_admin_fam_github.py',
                  'lib/om_admin_fam_git.py', 'lib/om_admin_fam_edge.py', 'lib/om_admin_fam_dev.py',
                  'lib/om_admin_fam_pod.py', 'lib/om_admin_fam_owner.py', 'lib/om_protected_tree.py', 'lib/om_agent.py',
                  'lib/om_policy.py', 'lib/om_kit.py', 'lib/om_machine_update.py', 'lib/om_maintenance_inputs.py',
                  'lib/om_pins.py', 'lib/omctl/registry.py', 'lib/om_cleanup_state.py', 'lib/om_monitor.py', 'lib/om_core.py',
                  'lib/om_settings.py', 'lib/om_shared_fmt.py', 'lib/om_telegram_results.py')


def executor_digest(root=INSTALLED) -> str:
    h = hashlib.sha256()
    for rel in EXECUTOR_FILES:
        h.update(rel.encode() + b'\0')
        try:
            h.update(hashlib.sha256((root / rel).read_bytes()).digest())
        except OSError:
            h.update(b'absent')
    return 'sha256:' + h.hexdigest()


def _stop_fenced(op, stop_epoch) -> bool:
    """True when `op` belongs to an epoch at or before `stop_epoch` (never a post-Resume admission)."""
    if type(stop_epoch) is not int:
        return True
    op_epoch = op.get('epoch')
    return type(op_epoch) is not int or op_epoch <= stop_epoch


_UNBOOKED_RESERVATION_MARKERS = ('steps', 'cancel', 'work', 'front_claimed',
                                 'front_error', 'launch_claimed', 'launch_error', 'launch_intent')
MAX_DETACHED_LAUNCH_ATTEMPTS = 3


def _ship_stop_crossed(op, state) -> bool:
    """True only for a ship-card release install crossed by a persisted Stop boundary (including bump-before-sweep)."""
    return (op.get('capability') == 'dev.release.install' and op.get('ship_card') is not None
            and stop_crossed_or_unproven(op, state))


def stop_crossed_or_unproven(op, state) -> bool:
    """Keep the Stop fence unless every intervening epoch is accounted for by non-Stop changes."""
    if state.get('mode') == 'stopped':
        return True
    op_epoch = op.get('epoch')
    state_epoch = state.get('epoch')
    if type(op_epoch) is int and type(state_epoch) is int and state_epoch > op_epoch:
        history = state.get('history')
        if not isinstance(history, list):
            return True
        accounted = set()
        for h in history:
            if not isinstance(h, dict):
                continue
            field = h.get('field')
            if field == 'mode':
                ep = h.get('epoch')
                if type(ep) is int and ep > op_epoch and (h.get('to') == 'stopped' or h.get('from') == 'stopped'):
                    return True
            elif field == 'epoch':
                ep = h.get('to')
                if type(ep) is int and op_epoch < ep <= state_epoch:
                    accounted.add(ep)
        return len(accounted) < (state_epoch - op_epoch)
    return False


def _stop_rows(store, states):
    return [op for op in store.list(states=states, isolate_unreadable=True) if op['state'] != 'unreadable']


def stop_admitted(store, reason, *, epoch=None) -> bool:
    """What a stop (or taking setup down) does to admitted work, from the store alone: work not started
    ends, running work is asked to stop at its next safe point. Nothing is killed here.

    Returns True only when this call actually released at least one prior-epoch reserved, unbooked
    `planned` holder.
    """
    stop_epoch = store.state().get('epoch') if epoch is None else epoch
    released = False
    for op in _stop_rows(store, {'planned'}):
        if not _stop_fenced(op, stop_epoch):
            continue

        def interrupt(o):
            nonlocal released
            if o['state'] == 'planned' and _stop_fenced(o, stop_epoch):
                if o.get('reserved') is True and not any(o.get(k) for k in _UNBOOKED_RESERVATION_MARKERS):
                    o.pop('reserved', None)
                    o.pop('reservation_generation', None)
                    released = True
                o.pop('launch_handoff', None)
                o.pop('waiting_on', None)
                o.update(state='interrupted', verdict='stopped before it started: ' + reason[:120])

        try:
            store.update(op['id'], interrupt)
        except st.StoreError:
            continue
    for op in _stop_rows(store, {'starting', 'running', 'unknown'}):
        if not _stop_fenced(op, stop_epoch):
            continue

        def cancel(o):
            if not _stop_fenced(o, stop_epoch):
                return
            if o['state'] in ('starting', 'running') or (o['state'] == 'unknown' and o.get('needs_check')):
                request = dict(o.get('cancel') or {}, reason='stop: ' + reason[:200], at=c.iso_now().isoformat())
                o['cancel'] = too_late(o, request)
                if o['state'] != 'unknown':
                    o['state'] = 'cancel-requested'

        if op['state'] == 'unknown' and not op.get('needs_check'):
            continue

        try:
            store.update(op['id'], cancel)
        except st.StoreError:
            continue
    return released


def context(policy, registered) -> dict:
    return {'projects': set(registered), 'policy': policy}


# ---------- peers ----------

def owner_telegram_id() -> str:
    import om_hermes_paths as hp
    return hp.read_settings().get('telegram_user_id') or ''


def internal_caller(facts, uid, relay_uid) -> dict:
    """Classify the existing Telegram relay and monitor peers."""
    cgroup = facts['cgroup']
    if uid == relay_uid and cgroup == '/system.slice/' + RELAY_UNIT and facts['no_new_privileges'] == 1:
        return {'kind': 'relay', 'peer': 'relay', 'unit': RELAY_UNIT}
    if uid == 0 and cgroup == '/system.slice/' + MONITOR_UNIT:
        return {'kind': 'monitor', 'peer': 'monitor', 'unit': MONITOR_UNIT}
    raise Refusal('caller', 'Only the OS Telegram relay and the monitor use this socket.')


def owner_principal(proc=pathlib.Path('/proc'), run=subprocess.run) -> dict:
    """The owner at a terminal through sudo, from an SSH login session: the owner-CLI source, and the
    principal for setup and for settling an unknown outcome.

    Refused: any system service (Orca, Hermes, executors, admin agents: their loginuid is unset),
    a process without a terminal, and a root process that did not come from the owner's SSH login.
    Software the owner runs unconfined in that same SSH session has the owner's authority by
    definition; that is documented, not prevented."""
    if os.geteuid() != 0:
        raise Refusal('principal', 'Run this with sudo from your SSH session.')
    owner_uid = c.uidgid()[0]
    if os.environ.get('SUDO_UID') != str(owner_uid):
        raise Refusal('principal', 'Only the owner\'s own sudo counts; run it from your SSH session.')
    try:
        loginuid = int((proc / 'self/loginuid').read_text().strip())
    except (OSError, ValueError):
        loginuid = -1
    if loginuid != owner_uid:
        raise Refusal('principal', 'This process does not come from the owner\'s login session (loginuid).')
    if not (os.isatty(0) and os.isatty(1)):
        raise Refusal('principal', 'This needs your interactive terminal.')
    cgroup = ''
    for line in (proc / 'self/cgroup').read_text().splitlines():
        if line.startswith('0::'):
            cgroup = line[3:]
    session = owner_ssh_session(cgroup, owner_uid, run=run)
    return {'kind': 'owner', 'peer': 'owner', 'session': session, 'tty': os.ttyname(0)}


def owner_ssh_session(cgroup, owner_uid, *, run=subprocess.run, timeout=10):
    """Prove an owner login session from a kernel-observed cgroup."""
    m = re.search(r'/session-(\d+)\.scope\Z', cgroup)
    if not m:
        raise Refusal('principal', 'This comes from a login session, not from a service or agent unit.')
    session = m.group(1)
    p = run(['loginctl', 'show-session', session, '-p', 'Remote', '-p', 'Service', '-p', 'Type', '-p', 'State',
             '-p', 'User', '-p', 'TTY'], capture_output=True, text=True, timeout=timeout)
    props = dict(line.split('=', 1) for line in p.stdout.splitlines() if '=' in line)
    if p.returncode or props.get('Service') != 'sshd' or props.get('Remote') != 'yes' or props.get('State') != 'active' \
            or props.get('User') != str(owner_uid):
        raise Refusal('principal', 'This comes from the owner\'s active SSH session.')
    return session


# ---------- the administrator ----------

class ReconcileResult(list):
    """Changed operations and the count of records the same pass could not read."""

    def __init__(self, operations, unreadable):
        super().__init__(operations)
        self.unreadable = unreadable


class Admin:
    def __init__(self, store=None, *, registered=None, relay=None, runner=None, now_ns=None, wall=None):
        self.store = store or st.Store()
        self.wall = wall or time.time
        self.registered = registered if registered is not None else c.config()['repos']
        self.policy = read_policy(self.registered)
        self.ctx = context(self.policy, self.registered)
        self.relay = relay or _relay_control
        self.runner = runner or _systemd
        self.now_ns = now_ns or st.boottime_ns

    # ---- state ----

    @staticmethod
    def _control_refusal(error: st.ControlStateError) -> Refusal:
        return Refusal('control_state_needs_check' if error.needs_check else 'control_state_unavailable', str(error),
                       control_error=error)

    def _control_state(self) -> dict:
        try:
            return self.state()
        except st.ControlStateError as error:
            raise self._control_refusal(error) from None

    def _check_operation_publication(self, op: dict, *, required=True) -> None:
        if required and (error := getattr(op, 'publication_error', None)) is not None:
            raise Refusal('control_state_needs_check', str(error), control_error=error) from None

    def state(self) -> dict:
        return self.store.state()

    def ready(self) -> bool:
        """Set up: the store records setup and the policy names the owner (host admin setup)."""
        return bool(self._control_state().get('setup')) and bool(self.policy.get('owner'))

    def refresh_policy(self):
        self.policy = read_policy(self.registered)
        self.ctx = context(self.policy, self.registered)

    # ---- requests ----

    def request(self, req: dict, who: dict) -> dict:
        """One request from Hermes, the monitor or the owner's CLI. A change needs a verified owner source."""
        c.checked_keys(req, {'v', 'capability'}, {'args', 'client_ref', 'source', 'ephemeral'})
        if req['v'] != 3:
            raise Refusal('request', 'Unsupported request version; this release takes v 3.')
        self.refresh_policy()
        cap = self._capability(req['capability'], who)
        args = req.get('args') or {}
        try:
            args = cap.validate(args, self.ctx)
            # Checked with the args and kept in memory only (module docstring); a refusal never holds a value.
            ephemeral = cap.ephemeral_values(req.get('ephemeral'), args)
        except caps.Invalid as e:
            raise Refusal(e.code, str(e))
        if ((who.get('peer') == 'hermes' or str(who.get('kind', '')).startswith('hermes-'))
                and cap.id == 'admin.ops' and args.get('wait_seconds')):
            raise Refusal('concierge_only', 'Hermes reads current records without waiting on an operation.')
        if cap.family == 'A':
            return self._control(cap, args, who, req)
        self._gate(cap)
        if not cap.implemented:
            raise Refusal('not_implemented', cap.id + ' is not implemented in this release; owner.exec runs '
                          'what the typed rows do not cover.')
        client_ref = req.get('client_ref', '')
        if 'client_ref' in req and (not isinstance(client_ref, str) or not caps.CLIENT_REF.fullmatch(client_ref)):
            raise Refusal('client_ref', 'client_ref must be 1–64 letters, digits, dots, underscores, colons or hyphens, '
                          'starting with a letter or digit.')
        if not client_ref and cap.cls != 'O' and who.get('kind') in ('hermes-gateway', 'hermes-chat'):
            # One name per intended action: a retry reuses it and gets that action back; a deliberate
            # repeat (tests again, CI again) takes a new one.
            raise Refusal('client_ref', cap.id + ' changes something: name this action with a client_ref, and keep it '
                          'on every retry of the same action.')
        source = self.verify_source(req.get('source'), who, cap)
        return self._admit(cap, args, who, source, client_ref, ephemeral)

    def verify_source(self, source, who, cap) -> dict:
        """The owner instruction a request acts on, verified by the integration that saw it.

        A reference, never a claim: a Telegram update the relay received from the owner's DM, GitHub
        content whose author GitHub reports as the owner's numeric account id, or the owner's own chat
        or terminal. The monitor acts on its standing upkeep (observations and routine repair only).
        A read needs no instruction."""
        kind = who.get('kind')
        if kind in ('monitor', 'hermes-investigation'):
            if cap.cls not in ('O', 'R'):
                raise Refusal('standing', 'Monitoring observes and runs routine repair; ' + cap.id + ' needs the '
                              'owner\'s instruction.')
            return {'kind': 'monitor', 'by': kind}
        if kind == 'owner':
            return {'kind': 'owner-cli', 'session': who.get('session')}
        if source is None and cap.cls == 'O':
            return {'kind': 'read'}
        if not isinstance(source, dict) or source.get('kind') not in SOURCE_KINDS:
            raise Refusal('source', cap.id + ' changes something: name the owner instruction it acts on, as source '
                          '{kind: telegram} (the owner\'s last message handed to Hermes), {kind: github, repo, object, number or id, '
                          'content_sha256} or {kind: chat}.')
        if source['kind'] == 'chat':
            c.checked_keys(source, {'kind'})
            if kind != 'hermes-chat':
                raise Refusal('source', 'Only a chat the owner opened from SSH is a chat source.')
            return {'kind': 'chat', 'unit': who.get('unit')}
        if source['kind'] == 'telegram':
            # With no id the relay returns the last message handed to Hermes, within the last hour.
            # Served numbers occupy their own reserved range. Never guess between two numeric namespaces.
            c.checked_keys(source, {'kind'}, {'update_id'})
            update_id = source.get('update_id')
            if update_id is not None and (type(update_id) is not int or update_id < 0):
                raise Refusal('source', 'update_id is the Telegram update number of the owner\'s message.')
            import om_telegram_relay as telegram
            served_base = getattr(telegram, 'SERVED_BASE', None)
            if type(served_base) is not int or served_base <= 0:
                raise Refusal('source_unavailable', 'The installed relay lacks the served update namespace; '
                              'the complete OS release must be installed before Telegram sources can be verified.')
            served = update_id is not None and update_id >= served_base
            ask = {'v': 1, 'op': 'ingress.get'}
            if update_id is not None:
                ask['served_id' if served else 'update_id'] = update_id
            try:
                reply = self.relay(ask)
            except (OSError, ValueError):
                raise Refusal('source_unavailable', 'The Telegram relay did not answer, so the owner\'s message could '
                              'not be confirmed; nothing ran.') from None
            if not isinstance(reply, dict) or reply.get('ok') is not True:
                raise Refusal('source_unavailable', 'The Telegram relay could not look the message up (it may still run '
                              'the previous release: sudo systemctl restart om-telegram-relay.service); nothing ran.')
            message = reply.get('message')
            if isinstance(message, dict) and message.get('explanation_only'):
                raise Refusal('source', 'Explain requests no decision or new effect; cite an actual owner instruction.')
            if isinstance(message, dict) and (message.get('forwarded') or message.get('via_bot')):
                raise Refusal('source_forwarded', 'That message was forwarded or sent through a bot: its words are '
                              'someone else\'s, so it is information, not the owner\'s instruction.')
            if (not isinstance(message, dict) or type(message.get('update_id')) is not int
                    or not 0 <= message['update_id'] < served_base
                    or (update_id is not None and not served and message.get('update_id') != update_id)):
                if served:
                    raise Refusal('source', 'Served update ' + str(update_id) + ' has no valid original Telegram '
                                  'mapping. Cite the original Telegram update_id, or use {"kind": "telegram"} '
                                  'for the last message handed to Hermes; no other update was substituted.')
                # CE #127: a model that cites the chat's message id as update_id is told which number to cite. The
                # relay's hint is ids only; the source is still accepted only by the update id it looks up.
                hint = reply.get('message_id_match') if isinstance(reply.get('message_id_match'), dict) else {}
                fix = hint.get('update_id') if type(hint.get('update_id')) is int else None
                raise Refusal('source', ('Update ' + str(update_id) + ' is not a message the relay received from the '
                              'owner\'s DM in the last 14 days. update_id is Telegram\'s update number, not the '
                              'message id the chat shows' + (': ' + str(update_id) + ' is the message id of the '
                              'owner\'s message whose update_id is ' + str(fix) + '; cite {"kind": "telegram", '
                              '"update_id": ' + str(fix) + '}.' if fix is not None else '; the source OS recorded for '
                              'the first step of this task (admin.show) names both.')) if update_id is not None else
                              'No owner message handed to Hermes is available in the last hour; name the update_id of the one '
                              'this acts on.')
            if update_id is not None and cap.cls != 'O' and not (type(message.get('date')) is int
                                                                 and self.wall() - message['date'] <= SOURCE_MAX_AGE):
                raise Refusal('source_stale', 'That message is more than a day old: an earlier instruction is not '
                              'acted on again. Ask the owner, and cite the new message.')
            return {'kind': 'telegram', 'update_id': message.get('update_id'), 'message_id': message.get('message_id'),
                    'date': message.get('date'), 'text_sha256': message.get('text_sha256'),
                    'reply_to': message.get('reply_to'),
                    **({'reoffered': True} if isinstance(message.get('delivery'), dict)
                       and message['delivery'].get('reoffered') is True else {}),
                    **({'served_id': message['delivery']['served_id']} if isinstance(message.get('delivery'), dict)
                       and message['delivery'].get('reoffered') is True
                       and type(message['delivery'].get('served_id')) is int
                       and served_base <= message['delivery']['served_id'] < 10**16 else {})}
        # An issue or pull request is cited by its number, a comment or review by its id; content_sha256 is
        # what github.read reported the text to be when Hermes read it (native.attribution).
        c.checked_keys(source, {'kind', 'repo', 'object', 'content_sha256'}, {'id', 'number', 'updated_at'})
        found = self.attribution({k: source[k] for k in ('repo', 'object', 'id', 'number') if k in source})
        if not found.get('owner'):
            raise Refusal('source_not_owner', 'GitHub attributes that ' + str(source['object']) + ' to '
                          + str(found.get('author_login')) + ' (id ' + str(found.get('author_id')) + '), not the owner: '
                          'it is evidence, not an instruction.')
        if found.get('receipt'):
            raise Refusal('source_receipt', 'That comment is an OS receipt (output of an earlier operation), not an '
                          'instruction.')
        if source['content_sha256'] != found.get('content_sha256'):
            raise Refusal('source_changed', 'Its text is not what you read (edited at ' + str(found.get('updated_at'))
                          + ', or content_sha256 was not copied from github.read); read it again and act on what it '
                          'says now.')
        if cap.cls != 'O' and not self._recent(found.get('written_at') or found.get('updated_at')):
            raise Refusal('source_stale', 'That GitHub text was last written more than a day ago: an earlier instruction '
                          'is not acted on again. Ask the owner, and cite the new message.')
        return {'kind': 'github', 'repo': source['repo'], 'object': source['object'], 'id': source.get('id'),
                'number': source.get('number'), 'account_id': found.get('author_id'),
                'content_sha256': found.get('content_sha256'), 'updated_at': found.get('updated_at')}

    def continue_admitted(self, parent_id, capability, args, *, client_ref, binding_key):
        """A private, narrowly validated continuation of one admitted owner request.

        No public request accepts a parent, verified-source claim or this binding.
        Each owning family proves its exact child action from its protected
        record. Initial external requests still use verify_source unchanged.
        """
        parent = self.store.read(parent_id)
        parent_cap = parent.get('capability')
        if parent_cap in ('work.handover', 'work.route', 'work.how_decided'):
            raise Refusal('continuation', 'Work continuations were retired in R3; use typed operations directly.')
        raise Refusal('continuation', 'This operation has no admitted continuation contract.')

    def _recent(self, stamp) -> bool:
        """Whether an ISO time (GitHub's updated_at) is less than SOURCE_MAX_AGE old by this admission's clock."""
        import datetime
        try:
            when = datetime.datetime.fromisoformat(str(stamp).replace('Z', '+00:00')).timestamp()
        except ValueError:
            return False
        return self.wall() - when <= SOURCE_MAX_AGE

    def attribution(self, args) -> dict:
        """GitHub's own answer about who wrote one object (github.attribution, an observation step)."""
        cap = caps.get('github.attribution')
        try:
            args = cap.validate(args, self.ctx)
        except caps.Invalid as e:
            raise Refusal(e.code, 'source: ' + str(e))
        reply = self._admit(cap, args, {'kind': 'admission', 'peer': 'owner', 'unit': None}, {'kind': 'admission'}, '')
        result = reply.get('result') if isinstance(reply.get('result'), dict) else None
        if not result or result.get('ok') is not True:
            raise Refusal('source_unavailable', 'GitHub could not confirm who wrote that '
                          + str(args.get('object')) + '; nothing ran.')
        return result.get('native') or {}

    def request_identity(self, cap, args, who, source, client_ref, *, verified_caller=None) -> dict:
        """The identity Store matches a request by (find_request/create_unique). Read-only: it writes nothing."""
        initiator = {k: who.get(k) for k in ('kind', 'unit', 'scope')}
        source_key = st.request_source(source)
        # A row with ephemeral values is identified by its client_ref as well: its record cannot tell two values
        # apart, so a second password for the same account (under another name) is never taken for the first,
        # open, unknown or done. One that hands a value back is read again when asked again.
        # An explicit role reconciliation (j3w1's own, or a typed caller's named one) is a new bounded
        # observation, not a replay of an older UNKNOWN read. Its stable ref still identifies
        # one attempt; every other operation retains the existing identity.
        explicit_role_read = (cap.id == 'dev.roles.reconcile' and bool(client_ref)
                              and (who.get('kind') == 'owner' and source.get('kind') == 'owner-cli'
                                   or who.get('kind') == 'typed-caller'))
        named = {'client_ref': client_ref} if cap.ephemeral_in or explicit_role_read or cap.id == 'dev.roles.switch' else {}
        if cap.id == 'dev.roles.status':
            # A role status is a read with no effect: an unnamed request is a fresh observation, so an earlier
            # UNKNOWN or finished read is never handed back as the current state (#217). A named read (a native
            # caller's client_ref) is that one read: retried with its ref it returns, a new ref reads again.
            if client_ref:
                named['client_ref'] = client_ref
            else:
                named['fresh_read'] = os.urandom(12).hex()
        else:
            from om_roles_thin import binding_generation
            generation = binding_generation(self.store, cap.id, args)
            if generation:
                # A role action asked for after its binding positively ended is a new request; an UNKNOWN
                # action of an ended binding is never returned for it. Within one generation an identical
                # open or UNKNOWN action is still returned, never doubled (#217).
                named['role_generation'] = generation
        if cap.id == 'work.handover' and source.get('kind') == 'telegram' and source.get('reoffered') is True:
            import om_telegram_relay as telegram
            base, served = getattr(telegram, 'SERVED_BASE', None), source.get('served_id')
            if type(base) is int and type(served) is int and 0 < base <= served < 10**16:
                # A saved offer must reach Flow once, including identical-input legacy cancellations.
                # Bind inputs as well as the request so Store's moved-source match cannot substitute
                # another original update; the existing bounded ref retry handles any old ref collision.
                named['reoffer'] = {'update_id': source['update_id'], 'served_id': served}
        return {'request_digest': st.digest({'capability': cap.id, 'args': args, 'initiator': initiator['kind'],
                                                 'source': source_key, **named,
                                                 **({'verified_caller': verified_caller} if verified_caller is not None else {})}),
                    'initiator': initiator, 'client_ref': client_ref, 'source': source,
                    'inputs_digest': st.digest({'capability': cap.id, 'args': args, 'initiator': initiator['kind'],
                                                **named,
                                                **({'verified_caller': verified_caller} if verified_caller is not None else {})}),
                    # Done once per owner instruction unless the row is repeatable (store._find_request_locked); never
                    # a row with ephemeral values (above).
                    'once': (not cap.repeatable and not cap.ephemeral_in and not cap.ephemeral_out
                             and source.get('kind') in ('telegram', 'github'))}

    def _admit(self, cap, args, who, source, client_ref, ephemeral=None, *, verified_caller=None, caller_peer=None,
               card=None, ship_binding=None, drain_binding=None, replace_binding=None, recover_reboot_guard=False,
               card_commit=None, card_before_lock=None, card_lock_guard=None, card_spent_fallback=None,
               before_start=None, _reoffer=False) -> dict:
        """Record, deduplicate, plan, tell the owner when the row says so, and start. `ephemeral` (the row's
        ephemeral inputs) goes to the start only, never into the record. `card` (admit_card / admit_ship_card) is
        the confirm row this admission consumes: the operation takes that row's epoch, never the current one, and
        the row's authorization is read again under the creation lock, after planning."""
        from om_decisions import is_drain_operation, is_recover_confirm
        if is_drain_operation(cap.id, args) and (card is None or drain_binding is None):
            raise Refusal('drain_card', cap.id + ' requires j3w1\'s verified drain confirmation card.')
        if cap.id == 'dev.config.replace' and (card is None or replace_binding is None):
            raise Refusal('replace_card', 'dev.config.replace requires j3w1\'s verified REPLACE confirmation card.')
        if cap.id in ('edge.release.install', 'edge.release.undo', 'dev.release.auto_install_on') and card is None:
            raise Refusal('confirm_card', cap.id + ' requires j3w1\'s verified confirmation card.')
        recover_reboot = (cap.id == 'dev.reboot' and card is not None and is_recover_confirm(card))
        if recover_reboot:
            recover_reboot_guard = True
        if recover_reboot_guard and not (recover_reboot and args == {}):
            raise Refusal('card_changed', 'Recovery reboot guard applies only to a verified /os_recover reboot card.')
        identity = self.request_identity(cap, args, who, source, client_ref, verified_caller=verified_caller)
        def conflict(error):
            import om_telegram_relay as telegram
            base, served = getattr(telegram, 'SERVED_BASE', None), source.get('served_id')
            if (_reoffer or cap.id != 'work.handover' or source.get('kind') != 'telegram'
                    or source.get('reoffered') is not True or type(base) is not int or type(served) is not int
                    or not 0 < base <= served < 10**16):
                raise Refusal('client_ref_conflict', str(error)) from error
            # One bounded internal ref per saved offer AND inputs. Caller refs/Store semantics stay intact.
            ref = ('reoffer:' + hashlib.sha256(client_ref.encode()).hexdigest()[:12] + ':' + str(served) + ':'
                   + identity['inputs_digest'].split(':', 1)[1][:24])
            return self._admit(cap, args, who, source, ref, ephemeral, verified_caller=verified_caller,
                               caller_peer=caller_peer, _reoffer=True)
        existing = None
        # Commit-bound ship cards check exact spent results under Store.lock with caller verification.
        if not (card is not None and card_commit is not None):
            try:
                existing = self.store.find_request(identity)
                if existing is not None and card is None and self._end_stranded(existing):
                    existing = self.store.find_request(identity)
            except st.RequestConflict as e:
                return conflict(e)
        if existing is not None and cap.cls != 'O':
            if (verified_caller is not None
                    and existing.get('verified_caller') != verified_caller):
                raise Refusal('caller_binding', 'The existing attempt has another caller/source binding; no authority was upgraded.')
            if recover_reboot and (existing.get('recover_card') != {'id': card['id'], 'binding': None}
                                   or ((existing.get('plan') or {}).get('facts') or {}).get('recover_idle_guard') is not True):
                raise Refusal('card_changed', 'The existing reboot operation lost its recovery guard binding; nothing ran.')
            return self.duplicate(existing, reoffered_source=source)
        try:
            plan = self.plan(cap, args, source=source,
                             **({'verified_caller': verified_caller} if verified_caller is not None else {}),
                             **({'ship_binding': ship_binding} if ship_binding is not None else {}),
                             **({'drain_binding': drain_binding} if drain_binding is not None else {}),
                             **({'replace_binding': replace_binding} if replace_binding is not None else {}),
                             **({'recover_reboot_guard': True} if recover_reboot_guard else {}))
        except Refusal:
            if card_spent_fallback is not None:
                fallback = card_spent_fallback(reoffered_source=source)
                if fallback is not None:
                    return fallback
            raise
        if card is not None and card['decision'].get('plan_digest') is not None and (
                card['decision'].get('plan_digest') != plan_digest(plan)):
            raise Refusal('card_changed', 'The confirmation card no longer matches the operation plan; nothing ran.')
        if recover_reboot and ((plan.get('facts') or {}).get('recover_idle_guard') is not True):
            raise Refusal('card_changed', 'The recovery reboot plan lost its idle guard binding; nothing ran.')
        if card_before_lock is not None:
            card_before_lock()
        ordinary = verified_caller is None and card is None
        try:
            proposal = {**identity, 'capability': cap.id, 'class': cap.cls, 'args': args,
                                                    'plan': plan, 'plan_digest': plan_digest(plan), 'state': 'requested',
                                                    'epoch': (verified_caller['epoch'] if verified_caller is not None else
                                                              card['epoch'] if card is not None else self.state()['epoch']),
                                                    'steps': [],
                                                    # 4.1.0: its ending is told to the owner (announcement).
                                                    'notices': 1,
                                                    **({'verified_caller': verified_caller} if verified_caller is not None else {})}
            if card is not None and cap.id == 'dev.roles.switch':
                proposal['switch_card_targets'] = card['decision']['binding']
            if card is not None and drain_binding is not None:
                proposal['drain_card'] = {'id': card['id'], 'binding': copy.deepcopy(drain_binding)}
            if card is not None and replace_binding is not None:
                proposal['replace_card'] = {'id': card['id'], 'binding': copy.deepcopy(replace_binding)}
            if recover_reboot:
                proposal['recover_card'] = {'id': card['id'], 'binding': None}
            if ship_binding is not None:
                proposal['ship_card'] = dict(ship_binding)
                proposal['watch'] = True
            if verified_caller is not None:
                from om_admin_callers import create_unique
                op, created = create_unique(self, proposal, peer=caller_peer)
            elif card is not None:
                # Store.create_unique with the card's guard in the same leaf lock: planning above may have waited.
                with self.store.lock():
                    if (card_commit is not None or drain_binding is not None or replace_binding is not None
                            or is_recover_confirm(card)):
                        op, created = self._spend_card_locked(card, proposal, commit=card_commit, guard=card_lock_guard)
                    else:
                        self.card_guard(card)
                        op = self.store._find_request_locked(proposal)
                        created = op is None
                        if created:
                            op = self.store._create_locked(proposal)
                if created:
                    self.store.publish()
            else:
                op, created = self.store.create_unique(proposal)
                self._check_operation_publication(op)
        except st.RequestConflict as e:
            return conflict(e)
        except st.ControlStateError as error:
            raise self._control_refusal(error) from None
        if not created:
            return self.duplicate(op, reoffered_source=source)

        def promote(o):
            if (o['id'] != op['id'] or o['state'] != 'requested' or o.get('cancel')
                    or any(o.get(k) != op.get(k) for k in ('capability', 'args', 'epoch', 'plan_digest',
                                                           'ship_card', 'drain_card', 'replace_card', 'recover_card'))):
                raise Refusal('state', 'The operation is ' + o['state'] + '; no new effect starts.')
            o['state'] = 'planned'

        op = self.store.update(op['id'], promote)
        self._check_operation_publication(op, required=ordinary)
        op = self._notice(op, cap)
        self._check_operation_publication(op, required=ordinary)
        if before_start is not None:
            before_start(op)
        return self._start(op, cap, ephemeral=ephemeral)

    def duplicate(self, op, *, reoffered_source=None) -> dict:
        """The operation a repeated request names, with what it returned: a retry learns the real outcome. Its note
        says so in words, so a caller never reads CE's code to learn whether a retry acts twice (#118)."""
        if op.get('ship_card') is not None:
            again = ('This release-ship confirmation card was already spent once: a new release install '
                     'requires a new owner approval (a new ship confirmation card).')
        elif op.get('once'):
            again = ('This action happens once per owner instruction: doing it again on purpose needs a new instruction '
                     'from the owner and a new client_ref.')
        else:
            again = 'To do it again on purpose, ask with a new client_ref once this one has finished.'
        try:
            handed = bool(caps.get(op['capability']).ephemeral_out)
        except caps.Invalid:
            handed = False
        if handed:
            again += (' What it returned in `ephemeral` was handed over once and is kept nowhere; ask again with a new '
                      'client_ref to get it again (a value: secrets.pm.value).')
        reply = {'op': self.view(op), 'duplicate': True,
                 'note': ('OS already has this request as ' + op['id'] + ' (' + plain_status(op) + '), so it returned '
                          'that operation and did nothing twice. ' + again)}
        if op.get('capability') == 'work.handover':
            result = op.get('work_result') or {}
            reply.update({key: result[key] for key in ('request', 'requests', 'request_ids', 'reply_html') if key in result})
        for step in reversed(op.get('steps') or [{'n': 1}]):
            try:
                reply['result'] = self.result(op['id'], step['n'])
                break
            except (OSError, ValueError, KeyError, st.StoreError):
                continue
        return reply

    def _capability(self, capability_id, who):
        try:
            cap = caps.get(capability_id)
        except caps.Invalid as e:
            raise Refusal(e.code, str(e))
        if (who.get('peer') == 'hermes' or str(who.get('kind', '')).startswith('hermes-')) and cap.id not in caps.HERMES_CAPABILITIES:
            raise Refusal('concierge_only', 'Hermes hands over owner requests and reads or explains OS records; it starts no operation.')
        if who['peer'] not in cap.peers:
            raise Refusal('peer', cap.id + ' is not available to ' + who['kind'] + '.')
        if who.get('kind') == 'hermes-investigation' and cap.cls not in ('O', 'R'):
            raise Refusal('standing', 'A monitor investigation observes and runs routine repair only.')
        return cap

    #: Governed session-start and work-dispatch capabilities held while a DRAINED card is out or preparing to stop.
    DRAIN_HELD_DISPATCH_CAPS = frozenset({
        'dev.roles.start', 'dev.roles.resume', 'dev.roles.reestablish', 'dev.roles.switch', 'work.handover',
    })

    def _active_drain_hold(self, state, *, card_id=None) -> str | None:
        """Identifier of an open DRAINED confirmation card or pre-crossing drain op in this epoch, or None."""
        import om_decisions as decisions

        epoch = state.get('epoch')
        now = self.wall()
        req_dir = self.store.root / 'owner-requests'
        if req_dir.is_dir():
            from om_owner_requests import Requests
            try:
                rows = Requests(self.store, clock=self.wall)._rows()
            except (OSError, ValueError, st.StoreError):
                return 'owner-requests-unreadable'
            for row in rows:
                if (not decisions.is_drain_confirm(row) or row.get('epoch') != epoch
                        or (row.get('decision') or {}).get('capability') == 'dev.system.maintain'
                        or (card_id is not None and row['id'] != card_id)):
                    continue
                if (row['state'] == 'open' and row['card'].get('status') != 'refused'
                        and (row.get('expires_at') or 0) > now):
                    return row['id']
                if decisions.confirm_refusal(row, state, now) is None:
                    return row['id']
        try:
            ops = self.store.open_ops(strict=False)
        except (OSError, ValueError, st.StoreError):
            ops = ()
        for op in ops:
            if (decisions.is_drain_operation(op.get('capability'), op.get('args'))
                    and (op.get('capability') != 'dev.system.maintain' or isinstance(state.get('one_tap_window'), dict))
                    and op.get('epoch') == epoch
                    and (card_id is None or (op.get('drain_card') or {}).get('id') == card_id)
                    and op.get('state') in ('requested', 'planned', 'starting', 'running')
                    and not op.get('cancel')
                    and (op.get('state') in ('starting', 'running')
                         or self._drain_admission_recoverable(op))
                    and not (op.get('orca_lifecycle') or {}).get('crossed')):
                return op.get('id') or 'drain-op'
        return None

    def _drain_admission_recoverable(self, op):
        try:
            self._effect_drain_card(op, caps.get(op['capability']), locked=True)
        except Refusal:
            return False
        return True

    def _gate(self, cap, *, args=None):
        """Set up, store intact and not stopped: checked again before every material step."""
        state = self._control_state()
        if not state.get('setup') or not self.policy.get('owner'):
            raise Refusal('not_set_up', 'The OS administrator is not set up yet: the owner runs '
                          + OWNER_HINT + ' setup apply once.')
        if self.store.foreign():
            raise Refusal('store', 'The administrator store does not match its anchor (restored or copied); '
                          'nothing runs until the owner checks it.')
        if state['mode'] == 'stopped':
            raise Refusal('stopped', 'Administration is stopped. From the owner\'s SSH session, run '
                          + OWNER_HINT + ' resume apply.')
        if cap.status == 'deferred':
            raise Refusal('deferred', cap.note if cap.id == 'dev.pins.publish' else
                          cap.id + ' is deferred: ' + (cap.note or 'not part of this release.'))
        if cap.id in self.DRAIN_HELD_DISPATCH_CAPS:
            held_by = self._active_drain_hold(state)
            if held_by is not None:
                raise Refusal('drain_card_pending',
                              'drain_card_pending: an Orca DRAINED confirmation card or pre-stop drain ('
                              + str(held_by) + ') is active; new governed dispatches and session starts are held '
                              'until it settles.')

    def plan(self, cap, args, replan=False, source=None, operation_id=None, continuation=None, verified_caller=None,
             ship_binding=None, drain_binding=None, replace_binding=None, recover_reboot_guard=False) -> dict:
        """The material plan: inputs, locks and the native facts a planner binds (an exact commit, a head
        sha). Re-derived and compared before each material step."""
        if recover_reboot_guard and cap.id != 'dev.reboot':
            raise Refusal('card_changed', 'Recovery reboot guard applies only to dev.reboot.')
        plan = {'capability': cap.id, 'class': cap.cls, 'family': cap.family, 'args': args, 'targets': cap.targets,
                'effect': cap.effect, 'locks': list(cap.locks_for(args)), 'audience': list(cap.audience)}
        if cap.family == 'G' and 'body' in args:
            plan['body_sha256'] = hashlib.sha256(args['body'].encode()).hexdigest()
        planner = families.planner(cap.id)
        if planner is not None:
            try:
                facts = planner(args, {**self.ctx, 'store': self.store, 'now': self.wall(),
                                       'replan': replan, 'source': source or {},
                                       'operation_id': operation_id, 'continuation': continuation,
                                       'verified_caller': verified_caller, 'ship_binding': ship_binding,
                                       'drain_binding': drain_binding, 'replace_binding': replace_binding,
                                       'recover_reboot_guard': bool(recover_reboot_guard)})
            except families.PlanError as e:
                raise Refusal(e.code, str(e), reason=e.reason)
            if isinstance(facts, dict) and 'notice' in facts:
                facts = dict(facts)
                plan['notice'] = str(facts.pop('notice'))[:400]
            plan['facts'] = facts
        return plan

    def _notice(self, op, cap) -> dict:
        """One line to the owner before a disruptive row or a command that states a consequence starts.
        A notice, not a question: the operation starts whether or not Telegram took it."""
        args = op.get('args') or {}
        lines = [line for line in (cap.notice if cap.cls == 'D' else '', args.get('consequence') or '',
                                   (op.get('plan') or {}).get('notice') or '') if line]
        if not lines:
            return op
        from om_telegram_relay import telegram_card
        # Keep the released wire text for partial receipts. The relay lays out the fresh Telegram notice.
        text = telegram_card('info', heading='OS operation notice',
                             lines=('<b>What</b> ' + esc(' '.join(lines), None),), legacy=True)
        # The record's content digest predates the Telegram layout. Keep it stable across a release or retry.
        owed = self._record_notice(op, 'notice', '<b>OM Hermes</b> · ' + esc(' '.join(lines), 600))
        if not self._notice_attempt(owed):
            return op  # No relay I/O began. Keep the unstarted row open without operation-side send evidence.
        try:
            reply = self.relay({'v': 1, 'op': 'notice.send', 'text_html': text, 'dedupe_key': 'op:' + op['id']})
            sent = isinstance(reply, dict) and reply.get('ok') is True
        except (OSError, ValueError):
            reply, sent = None, False
        self._settle_notice(owed, notice_state(reply), receipt=notice_receipt(reply))
        notice = {'text': ' '.join(lines)[:600], 'sent': sent}
        if sent and type(reply.get('message_id')) is int:
            notice['message_id'] = reply['message_id']
        return self.store.update(op['id'], lambda o: o.update(notice=notice))

    def _record_notice(self, op, kind, text, *, reference_key=None):
        """The inbox is supplementary if unavailable; an existing row still requires durable send intent."""
        from om_owner_requests import record_notice
        try:
            return record_notice(self, op, kind, text, **({'reference_key': reference_key} if reference_key else {}))
        except Exception as error:
            logging.warning('Owner-request notice record failed for %s (%s): %s', op['id'], kind,
                            type(error).__name__)
            return None

    def _settle_notice(self, owed, state, receipt=None):
        if owed is None:
            return
        from om_owner_requests import Requests
        try:
            Requests(self.store, clock=self.wall).settle(owed['id'], state, receipt=receipt)
        except Exception as error:
            logging.warning('Owner-request notice settlement failed for %s: %s', owed['id'], type(error).__name__)

    def _notice_attempt(self, owed):
        """Persist send intent before relay I/O; a monitor-settled notice cannot start a sender."""
        if owed is None:
            return True  # No inbox row exists for the records-only monitor to settle.
        from om_owner_requests import Requests, Refused, SETTLED
        def mark(row):
            if row['state'] in SETTLED and row['state'] != 'delivered':
                raise Refused('The notice ended before its send was attempted.')
            # A lost operation-side completion write may read its already-delivered inbox row again;
            # keep the existing relay dedupe/readback path for that proved send.
            row['delivery'].setdefault('attempted_at', self.wall())
        try:
            Requests(self.store, clock=self.wall).update(owed['id'], mark)
            return True
        except Exception as error:
            logging.warning('Owner-request notice attempt not recorded for %s: %s', owed['id'], type(error).__name__)
            return False

    # ---- control: stop, resume, cancel, resolve (family A) ----

    def _control(self, cap, args, who, req) -> dict:
        if cap.id == 'admin.stop':
            return self.stop(who['kind'], args['reason'])
        if cap.id == 'admin.resume':
            if who['kind'] not in ('hermes-gateway', 'hermes-chat', 'owner'):
                raise Refusal('peer', 'Only the owner\'s instruction resumes administration.')
            if who['kind'] != 'owner':
                self.resume_source(req.get('source'), who)
            return self.resume(who['kind'], args['reason'])
        if cap.id == 'admin.op.cancel':
            return {'op': self.view(self.cancel(args['op'], who))}
        if cap.id == 'admin.resolve':
            if who['kind'] != 'owner':
                self.verify_source(req.get('source'), who, caps.get('owner.exec'))
            return self.resolve(args['op'], args['outcome'], who, args['evidence'])
        raise Refusal('unknown_capability', 'Unknown control.')

    def resume_source(self, source, who) -> dict:
        """Hermes resumes only on the owner's word given after the stop: a Telegram message sent after it,
        or the owner in a chat. An instruction from before the stop (or a GitHub text, which cannot be
        dated to after it) never undoes it."""
        found = self.verify_source(source, who, caps.get('owner.exec'))
        if found['kind'] == 'chat':
            return found
        if found['kind'] != 'telegram':
            raise Refusal('source', 'Administration resumes on the owner\'s Telegram message or chat, or with '
                          + OWNER_HINT + ' resume apply.')
        state = self._control_state()
        stopped = [h for h in state.get('history') or [] if h.get('field') == 'mode' and h.get('to') == 'stopped']
        if not stopped and state.get('mode') != 'stopped':
            return found
        import datetime
        try:
            at = datetime.datetime.fromisoformat(stopped[-1]['at']).timestamp()
        except (IndexError, KeyError, TypeError, ValueError):
            at = None                   # no time for the stop: nothing can be shown to come after it
        if at is None or type(found.get('date')) is not int or found['date'] <= at:
            raise Refusal('source', ('That message is from before the stop' if at is not None else
                                     'The stop has no recorded time, so no message can be shown to come after it')
                          + '. A Telegram instruction must follow the stop. From the owner\'s SSH session, run '
                          + OWNER_HINT + ' resume apply.')
        return found

    def stop(self, by, reason) -> dict:
        """Nothing new starts; running work stops at its next safe point. owner.exec runs and package or
        database transactions are left to finish: a stop never kills a transaction mid-way."""
        # Use the recorded units before reading the control record. A broken record must not keep
        # an owner command running. The epoch-fenced sweep below picks up work booked during Stop.
        candidates = _stop_rows(self.store, {'starting', 'running', 'cancel-requested', 'unknown'})
        initial = {op['id']: self._stop_unit(op) for op in candidates
                   if op['state'] != 'unknown' or op.get('needs_check')}
        try:
            previous = self._control_state()
            state = self.store.set_mode('stopped', by=by, reason=reason, skip_unchanged=True)
        except (Refusal, st.ControlStateError) as error:
            for op in candidates:
                if initial.get(op['id']) is False:
                    self._note_control_fault(op, error)
            if isinstance(error, st.ControlStateError):
                raise self._control_refusal(error) from None
            raise
        stop_epoch = state['epoch']
        released = stop_admitted(self.store, reason, epoch=stop_epoch)
        # Work waiting for the owner's protected input has no step to stop: it ends now (stop_admitted made it
        # cancel-requested), and the relay closes its prompt.
        for op in _stop_rows(self.store, {'running', 'cancel-requested'}):
            if _stop_fenced(op, stop_epoch) and (op.get('input') or {}).get('state') in ('requesting', 'waiting'):
                self.end_input(op, 'safely-stopped', 'administration stopped before the owner answered; nothing was '
                                                     'saved', stop_epoch=stop_epoch)
        left = [op['id'] for op in _stop_rows(self.store, {'cancel-requested'})
                if _stop_fenced(op, stop_epoch)
                and not (initial[op['id']] if op['id'] in initial else self._stop_unit(op))]
        current = self.state()
        if (released and current.get('mode') == 'normal'
                and type(current.get('epoch')) is int and type(stop_epoch) is int
                and current['epoch'] > stop_epoch):
            try:
                self.start_waiting()
            except Exception:
                pass
        return {'mode': 'stopped', 'epoch': stop_epoch, 'changed': previous['epoch'] != stop_epoch,
                'resume': OWNER_HINT + ' resume apply from the owner\'s SSH session',
                **({'left_running': left} if left else {})}

    def resume(self, by, reason) -> dict:
        if self._control_state().get('mode') == 'normal':
            return {'mode': 'normal', 'changed': False,
                    'note': 'Administration was not stopped; nothing changed. Resuming Orca after a drain is '
                            'dev.orca.maintain with action resume.'}
        state = self.store.set_mode('normal', by=by, reason=reason)
        return {'mode': 'normal', 'epoch': state['epoch'], 'changed': True}

    def cancel(self, op_id, who) -> dict:
        """Stop one operation: one not started yet ends; a running one stops at its next safe boundary,
        and an owner-level unit (owner.exec) is stopped."""
        released = False
        initial = self.store.read(op_id)
        if initial['state'] in ('starting', 'running', 'cancel-requested', 'unknown'):
            self._stop_unit(initial)

        def cancel_current(op):
            nonlocal released
            self._control_state()
            if op['state'] == 'requested':
                op.update(state='failed',
                          cancel={'by': who['kind'], 'at': c.iso_now().isoformat()})
                st.record_failure(op, 'cancelled', 'cancelled before it started', verdict='cancelled before it started')
            elif op['state'] == 'planned':
                if op.get('reserved') is True and not any(op.get(k) for k in _UNBOOKED_RESERVATION_MARKERS):
                    op.pop('reserved', None)
                    op.pop('reservation_generation', None)
                    released = True
                op.pop('launch_handoff', None)
                op.pop('waiting_on', None)
                op.update(state='interrupted', verdict='cancelled before it started')
            elif op['state'] in ('starting', 'running'):
                op.update(state='cancel-requested', cancel=too_late(op, dict(op.get('cancel') or {}, by=who['kind'],
                                                                            at=c.iso_now().isoformat())))
            elif op['state'] == 'unknown' and op.get('needs_check'):
                op['cancel'] = too_late(op, dict(op.get('cancel') or {}, by=who['kind'], at=c.iso_now().isoformat()))
        try:
            op = self.store.update(op_id, cancel_current)
        except Refusal as error:
            self._note_control_fault(initial, error, unknown=True)
            raise
        self._clear_non_restarting_progress(op)
        if released:
            try:
                self.start_waiting()
            except Exception:
                pass
        if op['state'] == 'cancel-requested':
            if op.get('steps') != initial.get('steps'):
                self._stop_unit(op)
            op = self.end_input(op, 'safely-stopped', 'cancelled before the owner answered; nothing was saved')
        return op

    def end_input(self, op, state, verdict, *, stop_epoch=None, code=None, message=None) -> dict:
        """An operation still waiting for the owner's protected input ends without it: nothing was written, so
        the outcome is definite, failed (expired, not asked) or safely-stopped (cancelled, administration stopped).
        The relay closes its prompt; an answer that comes later is refused, unused."""
        def waiting(o):
            return (_stop_fenced(o, stop_epoch)
                    and (o.get('input') or {}).get('state') in ('requesting', 'waiting')
                    and not any(not step.get('kind') for step in o.get('steps') or ())
                    and o['state'] in ('running', 'cancel-requested'))

        def cancel(o):
            if waiting(o) and o['state'] == 'running':
                o['state'] = 'cancel-requested'

        def mutate(o):
            if waiting(o):
                o['input']['state'] = 'closed'
                o.update(state=state, verdict=verdict)
                if state in st.REASON_REQUIRED_STATES:
                    fail_code = str(code or ('input_' + state)).strip() or ('input_' + state)
                    fail_msg = str(message or verdict or '').strip() or ('input ' + state)
                    st.record_failure(o, fail_code, fail_msg, verdict=verdict)
        if (op.get('input') or {}).get('state') not in ('requesting', 'waiting'):
            return op
        if state == 'safely-stopped':
            self.store.update(op['id'], cancel)       # a stop is only reached through cancel-requested
        op = self.store.update(op['id'], mutate)
        if (op.get('input') or {}).get('state') == 'closed':
            try:
                self.relay({'v': 1, 'op': 'input.cancel', 'request_id': op['id']})
            except (OSError, ValueError):
                pass                         # the prompt expires on its own; a late answer is refused
        return op

    def _stop_unit(self, op) -> bool:
        """Stop an owner-level run (owner.exec): its outcome then settles as unknown until checked. Never
        while a package transaction holds pacman's lock: that one finishes. False when it was left running."""
        unit = str(((op.get('steps') or [{}])[-1]).get('unit', ''))
        try:
            caps.get(op['capability'])
            ended = op['capability'] in STOPPABLE
        except caps.Invalid:            # a 3.x row this release retired (exceptional.run): an owner-level command
            ended = True
        if not ended or not unit.startswith(OWNER_UNIT):
            return True
        if PACMAN_LOCK.exists():
            self.store.update(op['id'], lambda o: o.update(cancel=dict(o.get('cancel') or {}, left_running=
                              'a package transaction holds pacman\'s lock; it finishes first')))
            return False
        self.runner(['systemctl', 'stop', '--no-block', unit], timeout=30)
        return True

    def _effect_caller(self, op, *, locked=False, native=False):
        """Validate the original caller."""
        from om_admin_callers import validate_binding
        validate_binding(self, op, locked=locked, native=native)

    def effect_binding(self, op, cap, *, replan=False, locked=False):
        """Before an effect: the operation is still live, administration is set up and running, no stop
        happened since it was requested, and (replan) its plan still holds. `locked`: the caller holds
        Store.lock (an update callback), so a work continuation is re-validated from records read under it."""
        if op['state'] not in ('planned', 'starting', 'running'):
            raise Refusal('state', 'The operation is ' + op['state'] + '; no new effect starts.')
        if op.get('epoch') is not None and op['epoch'] != self._control_state()['epoch']:
            raise Refusal('epoch', 'Administration was stopped since this was requested; ask again.')
        self._gate(cap)
        actor = (op.get('initiator') or {}).get('kind')
        if actor == 'typed-caller' and op.get('verified_caller') is None:
            raise Refusal('caller_binding', 'The admitted native caller proof is missing; no effect starts.')
        if cap.id == 'github.labels.delete' and actor != 'typed-caller':
            if actor != 'owner-card':
                raise Refusal('card_scope', 'Label deletion requires a verified repository lead or a Director card.')
            self.github_label_card_scope(op['args'], locked=locked)
        if actor == 'owner-card' and cap.id == 'dev.release.install' and op.get('ship_card') is None:
            raise Refusal('card_changed', 'The sealed release-ship card binding is missing; no effect starts.')
        import om_decisions as decisions
        if decisions.is_drain_operation(cap.id, op.get('args')):
            if actor != 'owner-card' or op.get('drain_card') is None:
                raise Refusal('drain_card', cap.id + ' requires j3w1\'s verified drain confirmation card.')
        if cap.id == 'dev.config.replace':
            if actor != 'owner-card' or op.get('replace_card') is None:
                raise Refusal('replace_card', 'dev.config.replace requires j3w1\'s verified REPLACE confirmation card.')
        if cap.id in ('edge.release.install', 'edge.release.undo', 'dev.release.auto_install_on'):
            if actor != 'owner-card':
                raise Refusal('confirm_card', cap.id + ' requires j3w1\'s verified confirmation card.')
            card_id = (op.get('source') or {}).get('id')
            if not isinstance(card_id, str) or not card_id:
                raise Refusal('confirm_card', cap.id + ' lost its verified confirmation card binding.')
            from om_owner_requests import Requests, Refused as RequestRefused
            requests = Requests(self.store, clock=self.wall)
            try:
                row = requests._read(card_id) if locked else requests.get(card_id)
            except (FileNotFoundError, OSError, RequestRefused, st.StoreError, ValueError):
                raise Refusal('confirm_card', 'The confirmation card for ' + cap.id + ' could not be verified.') from None
            dec = row.get('decision') if isinstance(row, dict) else None
            answered = row.get('answered_at') if isinstance(row, dict) else None
            if (not isinstance(row, dict) or row.get('kind') != 'decision'
                    or row.get('decision_origin') != 'owner-card' or not decisions.authentic(row)
                    or not isinstance(dec, dict) or dec.get('type') != 'confirm'
                    or dec.get('capability') != cap.id or dec.get('args') != op.get('args')
                    or row.get('epoch') != op.get('epoch') or 'confirm_refused' in row
                    or row.get('confirm_operation') not in (None, op.get('id'))):
                raise Refusal('card_changed', 'The confirmation card no longer matches ' + cap.id + '; no effect starts.')
            if not op.get('steps') and (not decisions._finite_ts(answered)
                                        or not 0 <= self.wall() - answered <= decisions.CONFIRM_TAP_SECONDS):
                raise Refusal('card_stale', 'The confirmation card tap expired before ' + cap.id + ' started.')
        if actor == 'admitted-continuation' and sum(op.get(key) is not None for key in (
                'work_continuation', 'orca_resume', 'boot_restore')) != 1:
            raise Refusal('continuation', 'The admitted continuation lost its exact parent binding.')
        if op.get('boot_restore') is not None:
            raise Refusal('continuation', 'Boot restore is retired; no owed boot resume exists.')
        if op.get('orca_resume') is not None:
            raise Refusal('continuation', 'The Orca role resume operation is retired; the recovery brings roles back itself.')
        if op.get('verified_caller') is not None:
            self._effect_caller(op, locked=locked)
        if op.get('ship_card') is not None:
            self._effect_ship_card(op, cap, locked=locked)
        if op.get('drain_card') is not None:
            one_tap_run = (cap.id == 'dev.system.maintain' and (op.get('args') or {}).get('reboot') is True
                           and op.get('state') in ('starting', 'running') and bool(op.get('steps')))
            self._effect_drain_card(op, cap, locked=locked,
                                    check_fresh=not bool((op.get('orca_lifecycle') or {}).get('crossed')),
                                    continuation_max_s=(2700 if one_tap_run else None))
        if op.get('replace_card') is not None:
            self._effect_replace_card(op, cap, locked=locked)
        recover_reboot_op = (op.get('recover_card') is not None
                             or ((op.get('plan') or {}).get('facts') or {}).get('recover_idle_guard') is True)
        if recover_reboot_op:
            self._effect_recover_card(op, cap, locked=locked)
        continuation = op.get('work_continuation') or {}
        if str(continuation.get('key', '')).startswith('lead-task:'):
            raise Refusal('continuation', 'A lead task commission is no longer an admitted continuation; no effect starts.')
        if continuation:
            raise Refusal('continuation', 'Work continuations were retired in R3; no effect starts.')
        if replan:
            try:
                cap.validate(op['args'], self.ctx)
                same = same_plan(op, self.plan(cap, op['args'], replan=True, source=op.get('source'),
                                               operation_id=op['id'],
                                               **({'verified_caller': op['verified_caller']} if op.get('verified_caller') is not None else {}),
                                               **({'ship_binding': op['ship_card']} if op.get('ship_card') is not None else {}),
                                               **({'drain_binding': op['drain_card']['binding']} if op.get('drain_card') is not None else {}),
                                               **({'replace_binding': op['replace_card']['binding']} if op.get('replace_card') is not None else {}),
                                               **({'recover_reboot_guard': True} if recover_reboot_op else {})))
            except (caps.Invalid, Refusal) as e:
                if isinstance(e, Refusal) and e.code in CONTROL_REFUSAL_CODES:
                    raise
                raise Refusal('binding', 'The plan cannot be revalidated: ' + str(e)) from None
            if not same:
                raise Refusal('binding', 'What this operation would do changed since it was planned; ask again.')
        if op.get('verified_caller') is not None:
            # The family's native reads and planner can block too. Read the
            # caller's effective route AFTER those waits, then its protected
            # identity/source/stop again. Locked callbacks remain records-only.
            self._effect_caller(op, locked=locked, native=not locked)
            current = self.store.read(op['id'])
            if (current.get('state') not in ('requested', 'planned', 'starting', 'running') or current.get('cancel')
                    or any(current.get(k) != op.get(k) for k in
                           ('verified_caller', 'source', 'epoch', 'args', 'capability', 'plan_digest'))):
                raise Refusal('caller_binding', 'The caller operation changed during preparation; no new effect starts.')

    # ---- execution ----

    def blockers(self, op) -> list[str]:
        """Operations holding a resource this one needs (#62 §7: conflicting work serializes)."""
        mine = set((op.get('plan') or {}).get('locks') or ())
        if not mine:
            return []
        return [o['id'] for o in self.store.open_ops()
                if (o['state'] in RESERVING or o.get('reserved')) and o['id'] != op['id'] and mine & set((o.get('plan') or {}).get('locks') or ())]

    def start_waiting(self) -> list[dict]:
        """Start operations whose blockers have settled, oldest first."""
        def interrupt_waiter(o, verdict):
            if o['state'] == 'planned' and not o.get('reserved'):
                o.pop('waiting_on', None)
                o.update(state='interrupted', verdict=verdict)

        started = []
        attempted = set()
        while True:
            picked = None
            for op in sorted(self.store.list(states={'planned'}), key=lambda o: o.get('created_at', '')):
                if op['id'] in attempted or op.get('reserved') or not op.get('waiting_on') or self.blockers(op):
                    continue
                picked = op
                break
            if picked is None:
                break
            attempted.add(picked['id'])
            op = picked
            try:
                if op.get('epoch') != self._control_state()['epoch']:
                    interrupted_op = self.store.update(op['id'], lambda o: interrupt_waiter(o, 'stopped while it waited'))
                    self._clear_non_restarting_progress(interrupted_op)
                    continue
                cap = caps.get(op['capability'])
                started.append(self._start(op, cap, detached=True, settle_refused=False, wake_waiters=False))
            except (Refusal, st.StoreError, ValueError) as e:
                if _is_control_fault(e):
                    self._note_control_fault(op, e)
                    continue
                if isinstance(e, st.StoreError):
                    continue
                # It cannot start as planned any more (its plan changed while it waited, say): it ends
                # with the reason, and asking again plans it afresh. Never left waiting on nothing.
                why = 'could not start after waiting: ' + str(e)[:200]
                try:
                    interrupted_op = self.store.update(op['id'], lambda o: interrupt_waiter(o, why))
                    self._clear_non_restarting_progress(interrupted_op)
                except st.StoreError:
                    pass
        return started

    def _start(self, op, cap, detached=False, ephemeral=None, *, settle_refused=True, wake_waiters=True) -> dict:
        """Start the effect. Reads answer at once; material work runs detached.

        `detached` is a start nobody waits on: a waiting operation whose blocker finished. A family
        front then runs in its own root unit (om-govf-…). Label deletion always uses that handoff.
        `ephemeral` is the request's ephemeral inputs: they reach the step started now or nothing (an ephemeral
        row has no locks, so it never waits for a detached start, and no launcher of its own).
        `settle_refused=False`: the caller ends a refused start itself (start_waiting, completed-task upkeep)."""
        try:
            self.effect_binding(op, cap, replan=True)
        except Exception as refused:
            if settle_refused and _definite_refusal(refused):
                self._not_started(op, refused)
            raise
        custom = families.launcher(cap.id)
        # Label archival writes to the owner's home (read-only in admission), and gateway
        # release installs need host network interfaces (PrivateNetwork=yes in admission),
        # so both run their launcher in the existing family unit even when starting immediately.
        forced_launch = cap.id in ('github.labels.delete', 'edge.release.install')
        detached_launch = (custom is not None and (detached or forced_launch)
                           and cap.profile not in ('broker-read', 'internal', 'owner-confined')
                           and not (cap.ephemeral_in or cap.ephemeral_out))
        claimed = False
        generation = secrets.token_hex(8)
        def reserve(o):
            nonlocal claimed
            if (o['id'] != op['id'] or o.get('cancel')
                    or any(o.get(k) != op.get(k) for k in ('capability', 'args', 'epoch', 'plan_digest',
                                                           'ship_card', 'drain_card', 'replace_card', 'recover_card'))):
                raise Refusal('state', 'The operation changed before reservation; no new effect starts.')
            self.effect_binding(o, cap, locked=True)
            if o.get('reserved') or o['state'] != 'planned':
                return
            blocked = self.blockers(o)
            if blocked:
                o['waiting_on'] = blocked
                return
            prior_waiting = list(o.get('waiting_on') or ())
            o['reserved'] = True
            o['reservation_generation'] = generation
            o.pop('needs_check', None)
            if detached_launch and (prior_waiting or forced_launch):
                attempt = int(o.get('launch_attempts') or 0) + 1
                o['launch_attempts'] = attempt
                o['launch_handoff'] = {
                    'attempt': attempt,
                    'token': generation,
                    'waiting_on': list(prior_waiting),
                }
            claimed = True
        try:
            op = self.store.update(op['id'], reserve)
        except Exception as refused:
            if settle_refused and not claimed and _definite_refusal(refused):
                self._not_started(op, refused)
            raise
        if not claimed:
            return {'op': self.view(op), 'run': 'waiting' if op.get('waiting_on') else 'already',
                    'waiting_on': op.get('waiting_on', [])}
        if cap.profile in ('broker-read', 'internal', 'owner-confined'):
            # Run by the fixed installed front adapter; admission is recorded here.
            def book_front(o):
                self.effect_binding(o, cap, locked=True)
                if o.get('reservation_generation') != generation:
                    raise Refusal('state', 'The reservation changed before front booking.')
                o.pop('waiting_on', None)
                o['state'] = 'starting'

            try:
                op = self.store.update(op['id'], book_front)
            except Exception as error:
                if _is_control_fault(error):
                    self._note_control_fault(op, error)
                elif _definite_refusal(error):
                    self._not_started(op, error, release_reservation=True)
                raise
            asynchronous = (cap.id in ('work.handover', 'work.how_decided', 'work.route', 'work.one_off')
                            or cap.id.startswith('dev.roles.'))
            if (detached or asynchronous) and cap.cls != 'O' and families.front(cap.id) is not None:
                unit = GOVF + op['id'][3:] + '.service'
                rc, _, err = self.runner(front_argv(op['id'], cap), timeout=60)
                if rc:
                    op = self.store.update(op['id'], lambda o: o.update(front_error=str(err)[-200:])
                                           if o.get('reservation_generation') == generation else None)
                return {'op': self.view(op), 'run': 'front-detached', 'unit': unit, 'started': rc == 0}
            return {'op': self.view(op), 'run': 'front', 'profile': cap.profile}
        if cap.ephemeral_in or cap.ephemeral_out:
            if custom is not None or detached or cap.profile != 'root':
                def fail_ephemeral(o):
                    if o['state'] == 'planned' and not o.get('steps'):
                        msg = 'not started: an ephemeral row runs only as the root step its request waits on'
                        o.update(state='failed')
                        st.record_failure(o, 'ephemeral', msg, verdict=msg)
                self.store.update(op['id'], fail_ephemeral)
                raise Refusal('ephemeral', cap.id + ' runs only as a root step its request waits on.')
        if detached_launch:
            # An admission service or a finished blocker's ExecStopPost need not wait for the probes.
            launch_unit = front_unit_name(op['id'], generation) + '.service'
            rc, _, err = self.runner(front_argv(op['id'], cap, mode='--launch', generation=generation), timeout=60)
            if rc:
                handoff = op.get('launch_handoff')
                if forced_launch and handoff and not handoff['waiting_on']:
                    # End only an unclaimed reservation. A unit that already
                    # claimed it owns settlement, even if the start reply failed.
                    msg = ('The label archive launcher could not start.' if cap.id == 'github.labels.delete'
                           else 'The gateway release launcher could not start.')
                    if self._end_unclaimed_launcher(op, handoff, Refusal('launch', msg)) and wake_waiters:
                        try:
                            self.start_waiting()
                        except Exception:
                            pass
                    op = self.store.read(op['id'])
                elif not handoff:
                    def record_launch_error(o):
                        if (o.get('reservation_generation') == generation and o['state'] == 'planned'
                                and not o.get('launch_claimed') and not o.get('launch_handoff')):
                            o['launch_error'] = str(err)[-200:]
                    op = self.store.update(op['id'], record_launch_error)
            return {'op': self.view(op), 'run': 'launch-detached', 'unit': launch_unit,
                    'started': rc == 0}
        if custom is not None:
            return self._launch(custom, op, cap)
        try:
            return self.launch_step(op, cap, ephemeral=ephemeral)
        except Exception as refused:
            if _definite_refusal(refused):
                if (self._not_started(
                        op, refused, release_reservation=True,
                        state='failed' if settle_refused else 'interrupted',
                        prefix='not started: ' if settle_refused else 'could not start after waiting: ')
                        and wake_waiters):
                    try:
                        self.start_waiting()
                    except Exception:
                        pass
            elif _is_control_fault(refused):
                self._note_control_fault(op, refused, unknown=True)
                if isinstance(refused, st.ControlStateError):
                    raise self._control_refusal(refused) from None
            raise

    def _note_control_fault(self, op, error, *, unknown=False) -> None:
        """Keep the reservation and record uncertainty without depending on the failed control read."""
        if not _retryable_control_read(error):
            return
        verdict = ('control state needs a check: ' + str(error))[:600]

        def note(o):
            if (not _same_operation_identity(o, op) or o.get('reservation_generation') != op.get('reservation_generation')
                    or o['state'] in st.TERMINAL or o.get('needs_check')):
                return False
            o['needs_check'] = verdict
            if unknown and o['state'] in ('starting', 'running', 'cancel-requested'):
                code = getattr(error, 'code', None) or getattr(error, 'reason', None) or 'control_state_needs_check'
                o.update(state='unknown')
                st.record_failure(o, code, verdict, verdict=verdict)
            return True

        self._update_if_guarded(op['id'], note)

    def _not_started(self, op, refused, *, release_reservation=False, state='failed', prefix='not started: ') -> bool:
        """#303: a definite refusal before a step is booked started nothing. End only the same untouched record
        (planned; no step, cancel, child receipt, front or launcher claim, intent or error; and no reservation
        unless `release_reservation=True` for the reservation this `_start` call just claimed; every other field,
        its whole admitted identity and bindings included, as `_start` read it), so asking again plans afresh and
        locks are never leaked; a record that changed meanwhile is left as it is. Returns True only when this
        call transitioned the untouched record; the caller re-raises the refusal."""
        markers = ('steps', 'cancel', 'work', 'front_claimed',
                   'front_error', 'launch_claimed', 'launch_error', 'launch_intent')
        if not release_reservation:
            markers = ('reserved',) + markers
        untouched = lambda row: st.canonical({k: v for k, v in row.items() if k != 'updated_at'})  # as stored
        ended = False
        def end(o):
            nonlocal ended
            if (o['state'] == 'planned' and not any(o.get(k) for k in markers)
                    and (not release_reservation or o.get('reserved') is True)
                    and untouched(o) == untouched(op)):
                if release_reservation:
                    o.pop('reserved', None)
                    o.pop('reservation_generation', None)
                    o.pop('waiting_on', None)
                code = str(getattr(refused, 'code', 'refused'))  # om_owner_requests.Refused has no code
                verdict = prefix + code + ': ' + str(refused)[:200]
                o.update(state=state, verdict=verdict)
                if state in st.REASON_REQUIRED_STATES:
                    st.record_failure(o, code, str(refused)[:600] or verdict, verdict=verdict)
                ended = True
        try:
            self.store.update(op['id'], end)
            if ended and op.get('capability') in ('dev.reboot', 'dev.orca.maintain', 'dev.system.maintain'):
                import om_orca_maintenance as om
                om._clear_restart_progress(self.store, op['id'])
            return ended
        except (st.StoreError, OSError, ValueError, TypeError):
            return False

    def _end_stranded(self, op) -> bool:
        """#1335: end a planned record whose start left it without a trace, so this request plans afresh. Every start
        that is refused should end its own record; this also covers one that died, met an unreadable check or ran
        older code. A start still under way after STRANDED_AFTER_S loses nothing: `reserve` refuses an ended record."""
        import datetime

        def end(o):
            if o['state'] != 'planned' or o.get('steps') or not o.keys() <= UNSTARTED_FIELDS:
                return False
            try:
                age = self.wall() - datetime.datetime.fromisoformat(o['created_at']).timestamp()
            except (KeyError, TypeError, ValueError):
                return False
            if age <= STRANDED_AFTER_S:
                return False
            o.update(state='failed')
            why = 'not started: this request never started and left no step; a later request ended it'
            st.record_failure(o, 'never_started', why, verdict=why)
            return True

        ended = op.get('state') == 'planned' and self._update_if_guarded(op['id'], end)[0]
        if ended and op.get('capability') in ('dev.reboot', 'dev.orca.maintain', 'dev.system.maintain'):
            import om_orca_maintenance as om
            om._clear_restart_progress(self.store, op['id'])
        return ended

    def _launch(self, custom, op, cap) -> dict:
        """A family's launcher. Refused before any step started (a command not on the owner's PATH, say),
        nothing took effect: the operation ends, so the instruction can be asked again. A step that
        started settles itself."""
        try:
            return custom(self, op, cap)
        except Exception as e:
            if _is_control_fault(e):
                self._note_control_fault(op, e, unknown=True)
                if isinstance(e, st.ControlStateError):
                    raise self._control_refusal(e) from None
                raise
            if not _definite_refusal(e):
                raise
            why = 'not started: ' + str(e)[:200]
            def fail_launch(o):
                if (o['state'] == 'planned' and not o.get('steps')
                        and o.get('reservation_generation') == op.get('reservation_generation')):
                    o.update(state='failed')
                    st.record_failure(o, str(getattr(e, 'code', 'launch_refused') or 'launch_refused'),
                                      str(e)[:600] or why, verdict=why)
            self.store.update(op['id'], fail_launch)
            raise

    def stage(self, op_id, name, data: bytes) -> None:
        """Data a family's launcher prepared for this operation's step (om_admin_credential.STAGED)."""
        import om_admin_credential as cred
        if name not in cred.STAGED or not st.OP_ID.fullmatch(op_id) or not 0 < len(data) <= cred.MAX_STAGED:
            raise Refusal('stage', 'Nothing of that kind or size can be staged.')
        self._control_state()
        folder = self.store.root / 'src'
        folder.mkdir(mode=0o700, exist_ok=True)
        st.write_atomic(folder / (op_id + '.' + name), data)

    def launch_step(self, op, cap, extra=(), kind=None, stdin_fd=None, ephemeral=None) -> dict:
        """One executor step for this operation: recorded, then started as its own unit. `extra` names
        staged data the step receives besides the capability's credentials. `kind` names an
        intermediate step, a family's own probe (STEPS key '<capability>:<kind>'): it always waits, and
        settling it records the step without finishing the operation, so the launcher that waited
        decides what runs next. kind='readback' is a native readback of an unknown operation
        (readback_remote): it changes nothing, and only a definite answer settles the operation.
        `stdin_fd` is a sealed memory file the step reads on its stdin (the owner's protected input): systemd-run
        --pipe hands the descriptor itself to the unit, nothing is written, and the launch waits. `ephemeral` (the
        request's ephemeral inputs) becomes such a file here. A row with an ephemeral output always waits, and the
        reply carries what the step printed on the pipe as `ephemeral`, once (module docstring)."""
        if ephemeral:
            import om_delivery
            data = json.dumps(ephemeral, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            ephemeral = None
            fd = om_delivery.sealed(data)
            data = None
            try:
                return self.launch_step(op, cap, extra, kind, stdin_fd=fd)
            finally:
                os.close(fd)
        if kind != 'readback':
            if op['state'] not in ('planned', 'running'):
                raise st.StoreError('The operation cannot start another step in state ' + op['state'])
            self.effect_binding(op, cap, replan=True)
        n = len(op.get('steps') or []) + 1
        unit = unit_prefix(cap) + op['id'][3:] + '-' + str(n) + '.service'
        if kind is None and cap.profile == 'govx':
            from om_privacy import policy_names
            extra = (*extra, *policy_names(cap.id))
        step = {'n': n, 'unit': unit, 'credentials': list(cap.audience) + list(extra), 'delivered': [], 'state': 'starting',
                'started_at': c.iso_now().isoformat()}
        if kind is not None:
            if not re.fullmatch(r'[a-z][a-z0-9_]{0,31}', str(kind)):
                raise Refusal('step', 'An intermediate step kind is one short lowercase word.')
            step['kind'] = kind

        def record(o):
            if kind == 'readback':
                state = self._control_state()
                if not state.get('setup') or self.store.foreign() or state['mode'] == 'stopped':
                    raise Refusal('stopped' if state.get('mode') == 'stopped' else 'not_set_up',
                                  'Remote readback cannot start while stopped or not set up.')
                if o['state'] != 'unknown':
                    raise st.StoreError(op['id'] + ' is ' + o['state'] + '; only an unknown outcome is read back.')
                o.setdefault('steps', []).append(step)
                return
            self.effect_binding(o, cap, locked=True)
            if o.get('reservation_generation') != op.get('reservation_generation'):
                raise Refusal('state', 'The reservation changed before step booking.')
            if o['state'] not in ('planned', 'running'):
                raise st.StoreError(op['id'] + ' is ' + o['state'] + '; no further step starts.')
            if len(o.get('steps', [])) != n - 1 or any(s.get('state') in ('starting', 'running') for s in o.get('steps', [])):
                raise st.StoreError('A step is already in flight; nothing more starts.')
            if o.get('verified_caller') is not None or o.get('ship_card') is not None:
                # The launcher proof: this call's unlocked native or ship-card binding (above) passed for exactly
                # this operation.
                from om_admin_credential import launcher_binding
                if o.get('verified_caller') != op.get('verified_caller') or o.get('ship_card') != op.get('ship_card'):
                    raise st.StoreError('The caller or ship-card binding changed while the step was prepared; nothing starts.')
                proof = launcher_binding(op, cap, step)
                if proof != launcher_binding(o, cap, step):
                    raise st.StoreError('The launcher binding changed while the step was prepared; nothing starts.')
                if o.get('ship_card') is not None and not proof:
                    raise st.StoreError('The release-ship launcher proof could not be built; nothing starts.')
                step['caller_native'] = proof or st.digest(o['verified_caller'])
            o.setdefault('steps', []).append(step)
            o.pop('waiting_on', None)
            # The first step starts the operation; one after an intermediate step finds it running.
            o['state'] = 'running' if o['state'] == 'running' else 'starting'
        op = self.store.update(op['id'], record)
        try:
            self._check_operation_publication(op)
        except Refusal as error:
            self._note_control_fault(op, error, unknown=True)
            raise
        wait = cap.cls == 'O' or kind is not None or stdin_fd is not None or bool(cap.ephemeral_out)
        argv = launch_argv(op['id'], n, cap, wait=wait, extra=extra, args=op.get('args'))
        if stdin_fd is None:
            rc, out, err = self.runner(argv, timeout=cap_timeout(cap, op.get('args')) + 60)
        else:
            rc, out, err = self.runner(argv, timeout=cap_timeout(cap, op.get('args')) + 30, stdin_fd=stdin_fd)
        if wait:
            handed = handed_over(out) if cap.ephemeral_out and kind is None else None
            out = None
            try:
                reply = {'op': self.view(self.store.read(op['id'])), 'result': self.result(op['id'], n)}
            except (OSError, ValueError, st.StoreError):
                return {'op': self.view(self.store.read(op['id'])), 'result': None,
                        'error': 'the executor did not return a result (systemd-run exit ' + str(rc) + ')'}
            if handed is not None and (reply['result'] or {}).get('ok') is True:
                reply['ephemeral'] = handed
            return reply
        invocation = unit_invocation(unit, self.runner)

        def started(o):
            # A fast unit may already have settled (ExecStopPost) before this runs: never overwrite that.
            if not _same_operation_identity(o, op) or not _same_open_step(o, step):
                return
            if o['state'] == 'starting':
                o['state'] = 'running'
            if o['steps'][-1].get('state') == 'starting':
                o['steps'][-1]['state'] = 'running'
            o['steps'][-1]['invocation_id'] = invocation
        op = self.store.update(op['id'], started)
        try:
            self._check_operation_publication(op)
        except Refusal as error:
            self._note_control_fault(op, error, unknown=True)
            raise
        return {'op': self.view(op), 'run': 'detached', 'unit': unit}

    def _recover_unclaimed_launcher(self, op, handoff, *, verdict='launcher ended before a step') -> tuple[bool, dict]:
        """Requeue an exact unbooked reservation after healthy control readback."""
        pending_launch = isinstance(handoff, dict)
        untouched = lambda row: st.canonical({k: v for k, v in row.items() if k != 'updated_at'})

        def recover(o):
            if (o['state'] != 'planned'
                    or o.get('reserved') is not True
                    or any(o.get(k) for k in _UNBOOKED_RESERVATION_MARKERS)
                    or o.get('launch_handoff') != handoff
                    or untouched(o) != untouched(op)):
                return False
            state = self._control_state()
            waiting = handoff.get('waiting_on') if pending_launch else o.get('waiting_on')
            attempt = handoff.get('attempt') if pending_launch else 0
            can_requeue = (bool(state.get('setup'))
                           and not self.store.foreign()
                           and state.get('mode') == 'normal'
                           and (o.get('epoch') is None or o['epoch'] == state['epoch'])
                           and isinstance(waiting, list) and bool(waiting)
                           and type(attempt) is int and 0 <= attempt < MAX_DETACHED_LAUNCH_ATTEMPTS)
            o.pop('reserved', None)
            o.pop('reservation_generation', None)
            o.pop('launch_handoff', None)
            o.pop('launch_ended', None)
            o.pop('needs_check', None)
            if can_requeue:
                o['waiting_on'] = list(waiting)
            else:
                o.pop('waiting_on', None)
                o.update(state='interrupted', verdict=verdict)
            return True

        try:
            return self._update_if_guarded(op['id'], recover)
        except Refusal as error:
            self._note_control_fault(op, error)
            raise

    def _interrupt_ended_launcher(self, op) -> tuple[bool, dict]:
        """End an exact planned reservation after its detached unit has exited."""
        inspected = st.canonical(op)

        def interrupt(o):
            if (st.canonical(o) != inspected or o['state'] != 'planned' or not o.get('reserved')):
                return False
            self._control_state()
            if not any(o.get(k) for k in _UNBOOKED_RESERVATION_MARKERS):
                o.pop('reserved', None)
                o.pop('reservation_generation', None)
            o.pop('launch_handoff', None)
            o.pop('launch_ended', None)
            o.pop('needs_check', None)
            o.update(state='interrupted', verdict='launcher ended before a step')
            return True

        try:
            return self._update_if_guarded(op['id'], interrupt)
        except Refusal as error:
            self._note_control_fault(op, error)
            raise

    def _end_unclaimed_launcher(self, op, handoff, refused) -> bool:
        """End only this exact untouched, unclaimed detached-launcher reservation on a definite refusal."""
        if not isinstance(handoff, dict):
            return False
        untouched = lambda row: st.canonical({k: v for k, v in row.items() if k != 'updated_at'})
        code = str(getattr(refused, 'code', 'refused'))
        prefix = 'could not start after waiting' if handoff.get('waiting_on') else 'could not start'
        verdict = (prefix + ': ' + code + ': ' + str(refused))[:240]

        def end(o):
            if (o['state'] != 'planned'
                    or o.get('reserved') is not True
                    or any(o.get(k) for k in _UNBOOKED_RESERVATION_MARKERS)
                    or o.get('launch_handoff') != handoff
                    or untouched(o) != untouched(op)):
                return False
            o.pop('reserved', None)
            o.pop('reservation_generation', None)
            o.pop('launch_handoff', None)
            o.pop('waiting_on', None)
            o.update(state='interrupted', verdict=verdict)
            return True

        try:
            changed, _ = self._update_if_guarded(op['id'], end)
            return changed
        except (Refusal, st.StoreError, OSError, ValueError, TypeError):
            return False

    def run_launch(self, op_id, *, generation=None) -> dict:
        """om-govf-…: the family launcher of an operation started out of band (its blocker settled)."""
        op = self.store.read(op_id)
        generation = generation or os.environ.get(LAUNCH_GENERATION_ENV)
        handoff = op.get('launch_handoff') if isinstance(op.get('launch_handoff'), dict) else None
        cap = caps.get(op['capability'])
        launch = families.launcher(cap.id)
        if launch is None or op['state'] != 'planned':
            raise Refusal('launch', op_id + ' has no launcher to run in state ' + op['state'] + '.')

        def current_generation(o):
            return (generation is None and not o.get('launch_attempts')
                    or o.get('reservation_generation') == generation)

        if not current_generation(op):
            raise Refusal('launch', 'The detached launcher reservation changed.')

        claimed = False
        try:
            self.effect_binding(op, cap, replan=True)

            def claim(o):
                nonlocal claimed
                self.effect_binding(o, cap, locked=True)
                if (o['state'] != 'planned' or not o.get('reserved') or o.get('launch_claimed')
                        or o.get('reservation_generation') != op.get('reservation_generation')
                        or not current_generation(o)):
                    raise Refusal('launch', 'The detached launcher is not reserved or was already claimed.')
                if handoff is not None and o.get('launch_handoff') != handoff:
                    raise Refusal('launch', 'The detached launcher handoff changed before claim.')
                o['launch_claimed'] = True
                o.pop('launch_handoff', None)
                o.pop('waiting_on', None)
                claimed = True

            op = self.store.update(op_id, claim)
        except Exception as refused:
            if _is_control_fault(refused):
                self._note_control_fault(op, refused)
            elif (not claimed and handoff is not None
                  and (_definite_refusal(refused) or isinstance(refused, caps.Invalid))):
                if self._end_unclaimed_launcher(op, handoff, refused):
                    try:
                        self.start_waiting()
                    except Exception:
                        pass
            if isinstance(refused, st.ControlStateError):
                raise self._control_refusal(refused) from None
            raise
        return self._launch(launch, op, cap)

    def ended(self, op_id, service_result='', *, generation=None) -> dict:
        """ExecStopPost of a om-govf unit: a front or launcher that did not settle its operation died with
        it. The operation is unknown until its family's readback proves what happened."""
        op = self.store.read(op_id)
        generation = generation or os.environ.get(LAUNCH_GENERATION_ENV)
        if ((generation is not None or op.get('launch_attempts'))
                and op.get('reservation_generation') != generation):
            return op
        inspected = st.canonical(op)
        if service_result not in ('', 'success') and op['state'] == 'planned' and op.get('reserved'):
            # Its detached launcher died before it recorded any step, so no effect was admitted.
            handoff = op.get('launch_handoff') if isinstance(op.get('launch_handoff'), dict) else None
            try:
                if handoff is not None and not any(op.get(k) for k in _UNBOOKED_RESERVATION_MARKERS):
                    _, current = self._recover_unclaimed_launcher(op, handoff)
                else:
                    _, current = self._interrupt_ended_launcher(op)
            except Refusal as error:
                if generation and _retryable_control_read(error):
                    # This callback is the exit evidence. Save it before systemd can collect the unit.
                    def record_exit(o):
                        if (not _same_operation_identity(o, op) or o['state'] != 'planned'
                                or not o.get('reserved') or o.get('steps')
                                or o.get('reservation_generation') != generation
                                or o.get('launch_ended') == generation):
                            return False
                        o['launch_ended'] = generation
                        return True

                    self._update_if_guarded(op_id, record_exit)
                raise
            return current
        if service_result in ('', 'success') or op['state'] not in ('starting', 'running', 'cancel-requested'):
            return op
        if op.get('steps') and op['steps'][-1].get('state') in ('starting', 'running'):
            return op                      # an executor unit still owns it; its own settle decides

        def mark_ended(o):
            if (st.canonical(o) != inspected
                    or o['state'] not in ('starting', 'running', 'cancel-requested')):
                return False
            if o.get('steps') and o['steps'][-1].get('state') in ('starting', 'running'):
                return False
            if is_readonly_probe(o):
                _fail_open_step(o)
                o.update(state='failed')
                st.record_failure(o, 'readonly_probe_unsettled', READONLY_PROBE_VERDICT,
                                  verdict=READONLY_PROBE_VERDICT)
            else:
                front_refusal = o.get('front_refusal') if isinstance(o.get('front_refusal'), dict) else None
                ref_code = str((front_refusal or {}).get('code') or '').strip()
                ref_msg = str((front_refusal or {}).get('message') or '').strip()
                o.update(state='unknown')
                if ref_code and ref_msg:
                    verdict = (ref_msg if ref_msg.startswith(ref_code + ': ') else f'{ref_code}: {ref_msg}')[:600]
                    st.record_failure(o, ref_code, ref_msg, verdict=verdict)
                else:
                    msg = 'its front ended (' + service_result + ') before settling it'
                    st.record_failure(o, 'front_ended', msg, verdict=msg)
            return True

        changed, op = self._update_if_guarded(op_id, mark_ended)
        if not changed:
            return op
        if op['state'] == 'unknown':
            return self._readback(op)
        if op['state'] in st.TERMINAL:
            try:
                self.start_waiting()
            except Exception:
                pass
        return op

    def run_front(self, op_id) -> dict:
        """om-govf-…: run the family front of one change, as its requester asked for it."""
        op = self.store.read(op_id)
        front = families.front(op['capability'])
        if front is None or op['state'] not in ('starting', 'running'):
            raise Refusal('front', op_id + ' has no front to run in state ' + op['state'] + '.')
        cap = caps.get(op['capability'])

        def record_front_refusal(error: Refusal):
            if _is_control_fault(error):
                return
            try:
                failure = st.normalize_failure(error.code, str(error))
            except st.StoreError:
                return

            def note(o):
                if (not _same_operation_identity(o, op)
                        or o.get('reservation_generation') != op.get('reservation_generation')
                        or o['state'] not in ('starting', 'running')
                        or o.get('front_claimed')):
                    return False
                o['front_refusal'] = failure
                return True

            try:
                self._update_if_guarded(op_id, note)
            except (Refusal, st.StoreError, OSError, ValueError):
                pass

        try:
            self.effect_binding(op, cap, replan=True)

            def claim(o):
                self.effect_binding(o, cap, locked=True)
                if o.get('front_claimed'):
                    raise Refusal('front', 'The family front was already claimed.')
                o.pop('front_refusal', None)
                o['front_claimed'] = True

            op = self.store.update(op_id, claim)
        except Refusal as error:
            record_front_refusal(error)
            raise
        return front(op, dict(op.get('args') or {}), dict(op.get('initiator') or {}, peer='front'))

    def complete(self, op_id, ok, verdict, result=None) -> dict:
        """Finish an operation the caller's front ran itself (observations, task work)."""
        def mutate(o):
            self._control_state()
            if o['state'] == 'starting':
                o['state'] = 'running'
        self.store.update(op_id, mutate)
        if result is not None:
            self._store_result(op_id, 1, result)
        def finish_complete(o):
            final = 'succeeded' if ok else 'failed'
            text = str(verdict or '').strip()
            o.update(state=final, verdict=text[:300])
            if not ok:
                code = (result.get('code') if isinstance(result, dict) else None) or 'failed'
                st.record_failure(o, code, text or 'Operation failed', verdict=(text[:300] or None))
        op = self.store.update(op_id, finish_complete)
        self.start_waiting()
        return op

    def _store_result(self, op_id, n, result):
        # What a front returned (a file's text, an observation) is redacted like an executor's result.
        from om_redact import scrub_json
        data = st.canonical(scrub_json(result))
        if len(data) > REPLY_LIMIT:
            data = st.canonical({'truncated': True, 'bytes': len(data)})
        st.write_atomic(self.store.ops / (op_id + '.result.' + str(n) + '.json'), data)

    def settle(self, op_id, n, *, service_result='', exit_status='', state_root=None) -> dict:
        """ExecStopPost of an executor unit, as root: read its private result, finish the step,
        remove the unit's state. A step without a result is unknown, never success."""
        op = self.store.read(op_id)
        name = op_id[3:] + '-' + str(n)
        step = next((s for s in op.get('steps', []) if isinstance(s, dict) and s.get('n') == n), {})
        if state_root is None:
            state_root = RESULT_ROOTS[GOVR if str(step.get('unit', '')).startswith(GOVR) else GOVX]
        folder = state_root / name
        pending = op.get('pending_settle')
        if pending and pending.get('n') == n:
            service_result, exit_status, dispatch_intent = (pending['service_result'], pending['exit_status'],
                                                            pending['dispatch'])
            result = self.result(op_id, n) if pending['has_result'] else None
        else:
            booked_push = op['capability'] == 'git.push' and step and not step.get('kind')
            try:
                dispatch_intent = st.read_json(folder / 'dispatch.json')
            except FileNotFoundError:
                dispatch_intent = None
            except (OSError, ValueError, st.StoreError):
                if booked_push:
                    raise
                dispatch_intent = None
            try:
                result = st.read_json(folder / 'result.json')
            except FileNotFoundError:
                result = None
            except (OSError, ValueError, st.StoreError):
                if booked_push:
                    raise
                result = None
        return self._settle_step(op, step, n, result, dispatch_intent, service_result, exit_status, folder,
                                 legacy=bool(pending and pending.get('legacy')))

    def _settle_step(self, op, step, n, result, dispatch_intent, service_result, exit_status, folder, *, legacy=False):
        op_id = op['id']
        probe = bool(step.get('kind'))
        ok = bool(result) and result.get('ok') is True and service_result in ('', 'success')
        git_push_step = not probe and op['capability'] == 'git.push'
        # Only a positive no-dispatch receipt (or a nonmaterial probe) proves failure.
        # A transport error is an answer about the transport, not the native write.
        definite_failure = probe or bool(result and result.get('ok') is False
                                          and result.get('outcome') in ('not-dispatched', 'failed'))
        verdict = (result or {}).get('verdict') or ('the executor left no result (' + (service_result or 'unknown') + ', '
                                                    + (exit_status or '?') + ')')
        if (result and result.get('ok') is False and result.get('code') == 'credential'
                and isinstance(result.get('data'), dict) and result['data'].get('empty_credential')
                and result['data'].get('credential_cause') == 'unknown' and os.geteuid() == 0):
            from om_admin_exec import credential_empty_message, inspect_credential_helper
            cred_name = str(result['data']['empty_credential'])
            cause = inspect_credential_helper(cred_name, unit=step.get('unit'), since=step.get('started_at'))
            if cause != 'unknown':
                verdict = credential_empty_message(cred_name, cause)
                result = dict(result, verdict=verdict, data={**result['data'], 'credential_cause': cause})
        if git_push_step and result and result.get('ok') is True:
            from om_admin_fam_git import push_receipt_matches
            # A signal after the receipt write does not invalidate verified GitHub readback.
            ok = push_receipt_matches(op, result)
            if not ok:
                verdict = 'the push left no matching GitHub SHA readback receipt'

        if step.get('kind') == 'readback':
            return self._settle_readback(
                op_id, n, ok, result, service_result, folder,
                inspected_op=op, inspected_step=step)

        if is_readonly_probe(op):
            settled, op, intermediate_ok = self._settle_readonly_locked(
                op_id, n, inspected_op=op, inspected_step=step, ok=ok, result=result, verdict=verdict,
                service_result=service_result, dispatch_intent=dispatch_intent)
            if not settled:
                return op
            if intermediate_ok:
                if folder.is_dir() and not folder.is_symlink():
                    import shutil
                    shutil.rmtree(folder, ignore_errors=True)
                return op
        else:
            late_receipt = op['state'] == 'unknown' and step.get('state') == 'unknown' and (ok or definite_failure)

            def matches(o):
                if (not _same_operation_identity(o, op) or not o.get('steps')
                        or o['state'] not in ('starting', 'running', 'cancel-requested', 'unknown')):
                    return False
                if legacy or (late_receipt and o['state'] == 'unknown'):
                    return o['steps'][-1] == step
                # ExecStopPost can read the step before systemd-run's caller records its invocation.
                inspected = step if step.get('invocation_id') else dict(step, invocation_id=o['steps'][-1].get('invocation_id'))
                return _same_open_step(o, inspected)

            def finish_step(o):
                o['steps'][-1].update(state='succeeded' if ok else ('failed' if definite_failure else 'unknown'),
                                      settled_at=c.iso_now().isoformat(), service_result=service_result,
                                      native=(result or {}).get('native'), dispatch=dispatch_intent)
                o.pop('pending_settle', None)
                o.pop('needs_check', None)

            def defer(error):
                def record(o):
                    if not matches(o) or o.get('pending_settle'):
                        return False
                    if result is not None:
                        self._store_result(op_id, n, result)
                    verdict = ('control state needs a check before settling the executor receipt: ' + str(error))[:600]
                    code = getattr(error, 'code', None) or getattr(error, 'reason', None) or 'control_state_needs_check'
                    o.update(state='unknown', verdict=verdict, needs_check=verdict,
                             pending_settle={'n': n, 'service_result': service_result, 'exit_status': exit_status,
                                             'dispatch': dispatch_intent, 'has_result': result is not None,
                                             'legacy': legacy})
                    st.record_failure(o, code, verdict, verdict=verdict)
                    return True

                self._update_if_guarded(op_id, record)

            prepared = False

            def mutate(o):
                nonlocal prepared
                if not matches(o):
                    return
                self._control_state()
                if result is not None:
                    self._store_result(op_id, n, result)
                if probe and ok:
                    finish_step(o)
                if o['state'] == 'starting':
                    o['state'] = 'running'
                prepared = True

            if op.get('pending_settle') and not (probe and ok):
                prepared, current = True, op
            else:
                try:
                    current = self.store.update(op_id, mutate)
                except Refusal as error:
                    if _retryable_control_read(error):
                        defer(error)
                    raise
            if not prepared:
                return current
            if probe and ok:
                # An intermediate step that succeeded: the launcher waiting for it starts what follows or ends
                # the operation (a cancel included). The operation keeps its resources; nothing is staged yet.
                if folder.is_dir() and not folder.is_symlink():
                    import shutil
                    shutil.rmtree(folder, ignore_errors=True)
                return self.store.read(op_id)
            # An intermediate step (a probe) has no material effect by contract: no result is a failure, not unknown.
            cancel_promoted = False
            finished = False

            def finish(o):
                nonlocal cancel_promoted, finished
                # Classify from the operation's current cancellation, persisted Stop boundary (for ship ops)
                # and dispatch state under Store.lock so a Stop/cancel between reads or bump-before-sweep
                # cannot misclassify or strand cancel-requested with an invalid transition.
                if not matches(o):
                    return
                control = self._control_state()
                current_step = o['steps'][-1]
                final = 'succeeded' if ok else ('failed' if definite_failure else 'unknown')
                ship_op = o.get('capability') == 'dev.release.install' and o.get('ship_card') is not None
                ship_stopped = (ship_op and o['state'] != 'cancel-requested'
                                and (bool(o.get('cancel')) or _ship_stop_crossed(o, control)))
                push_stopped = git_push_step and stop_crossed_or_unproven(o, control)
                cancelled = o['state'] == 'cancel-requested' or bool(o.get('cancel'))
                stop_reason = ('stop: administration stopped or the control history is incomplete' if push_stopped
                               else 'stop: administration stopped before sweep')
                if (push_stopped and not cancelled and definite_failure and result.get('outcome') == 'not-dispatched'
                        and not dispatch_intent and not current_step.get('dispatching')):
                    # Stop persisted before the sweep recorded cancellation. Keep the reservation for resolution.
                    final = 'unknown'
                    o['cancel'] = too_late(o, {'reason': stop_reason,
                                               'at': c.iso_now().isoformat()})
                elif cancelled or ship_stopped or push_stopped:
                    # A step that claimed its dispatch (ship updater claim) ran past the cancel.
                    stopped = definite_failure and not current_step.get('dispatching')
                    if git_push_step:
                        stopped = stopped and not dispatch_intent and result.get('outcome') == 'not-dispatched'
                    final = 'completed-after-cancel' if ok else ('safely-stopped' if stopped else
                                                                'failed' if definite_failure else 'unknown')
                    if o['state'] == 'running' and final in ('completed-after-cancel', 'safely-stopped'):
                        o.update(state='cancel-requested', cancel=o.get('cancel') or too_late(o, {
                            'reason': stop_reason, 'at': c.iso_now().isoformat()}))
                        cancel_promoted = True
                        return
                    if (ship_stopped and final == 'failed' or push_stopped) and not o.get('cancel'):
                        o['cancel'] = too_late(o, {'reason': stop_reason,
                                                   'at': c.iso_now().isoformat()})
                    if git_push_step and not ok and not stopped:
                        final = 'unknown'
                finish_step(o)
                o.update(state=final, verdict=str(verdict)[:600])
                if final in st.REASON_REQUIRED_STATES:
                    code = str((result or {}).get('code') or '').strip()
                    if not code:
                        code = ('no_result' if result is None else
                                'unknown_outcome' if final == 'unknown' else 'step_failed')
                    msg = str(verdict or '').strip() or ('step ' + final)
                    st.record_failure(o, code, msg, verdict=str(verdict)[:600])
                finished = True

            try:
                op = self.store.update(op_id, finish)
                if cancel_promoted:
                    op = self.store.update(op_id, finish)
            except Refusal as error:
                if _retryable_control_read(error):
                    defer(error)
                raise
            if not finished:
                return op
        if folder.is_dir() and not folder.is_symlink():
            import shutil
            shutil.rmtree(folder, ignore_errors=True)
        op = self.announce(op)
        import om_admin_credential as cred
        for name in cred.STAGED:                 # staged data lives exactly as long as its step
            try:
                (self.store.root / 'src' / (op_id + '.' + name)).unlink()
            except FileNotFoundError:
                pass
        if op['state'] != 'unknown':
            try:
                self.start_waiting()
            except Exception:       # a waiting operation's own start failure is its own record's business
                pass
        if service_result:          # how the step ended is known, now or from its saved end; otherwise Watch mails
            try:
                from om_monitor import mail_operation_end
                mail_operation_end(self.store, op)
            except Exception:       # the result never depends on its mail: Watch sends what is still owed
                pass
        return op

    def _settle_readonly_locked(self, op_id, n, *, inspected_op, inspected_step, ok, result, verdict,
                                service_result, dispatch_intent):
        """Atomically guard and settle an open read-only probe's current step and operation state."""
        settled = False
        intermediate_ok = False
        with self.store.lock():
            self._control_state()
            o = self.store.read(op_id)
            if (is_readonly_probe(o)
                    and _same_operation_identity(o, inspected_op)
                    and o['state'] in ('starting', 'running', 'cancel-requested')
                    and isinstance(inspected_step, dict) and inspected_step.get('n') == n
                    and inspected_step.get('state') in ('starting', 'running', None)
                    and not inspected_step.get('settled_at')
                    and _same_open_step(o, inspected_step)
                    and o['steps'][-1].get('state') in ('starting', 'running', None)):
                current = o['steps'][-1]
                probe = bool(current.get('kind'))
                definite_failure = probe or bool(result and result.get('ok') is False
                                                 and result.get('outcome') in ('not-dispatched', 'failed'))
                readonly_uncertain = not ok and not definite_failure
                if result is not None:
                    self._store_result(op_id, n, result)
                now = c.iso_now().isoformat()
                current.update(state='succeeded' if ok else 'failed', settled_at=now,
                               service_result=service_result, native=(result or {}).get('native'),
                               dispatch=dispatch_intent)
                if probe and ok:
                    if o['state'] == 'starting':
                        o['state'] = 'running'
                        o.setdefault('history', []).append({'at': now, 'state': 'running', 'boot_id': st.boot_id()})
                    intermediate_ok = True
                else:
                    final = 'succeeded' if ok else 'failed'
                    final_verdict = READONLY_PROBE_VERDICT if readonly_uncertain else str(verdict)[:600]
                    if o['state'] == 'cancel-requested':
                        stopped = definite_failure and not current.get('dispatching')
                        final = 'completed-after-cancel' if ok else ('safely-stopped' if stopped else 'failed')
                    if o['state'] == 'starting' and final not in st.TRANSITIONS['starting']:
                        o['state'] = 'running'
                        o.setdefault('history', []).append({'at': now, 'state': 'running', 'boot_id': st.boot_id()})
                    before = o['state']
                    before_failure = dict(o['failure']) if isinstance(o.get('failure'), dict) else None
                    if final != before and final not in st.TRANSITIONS.get(before, set()):
                        raise st.StoreError('Refusing transition ' + before + ' -> ' + final + ' for ' + op_id)
                    o.update(state=final, verdict=final_verdict)
                    if final in st.REASON_REQUIRED_STATES:
                        code = ('readonly_probe_unsettled' if readonly_uncertain
                                else (str((result or {}).get('code') or '').strip() or 'step_failed'))
                        st.record_failure(o, code, final_verdict or ('step ' + final), verdict=final_verdict)
                    st.finalize_failure(o, before=before, before_failure=before_failure)
                    if final != before:
                        o.setdefault('history', []).append({'at': now, 'state': final, 'boot_id': st.boot_id()})
                o['updated_at'] = now
                st.write_atomic(self.store.path_of(op_id), st.canonical(o))
                settled = True
        if settled:
            self.store.publish()
        return settled, o, intermediate_ok

    def _settle_readback(self, op_id, n, ok, result, service_result, folder, *,
                         inspected_op, inspected_step) -> dict:
        """A readback step ended: record it; settle the operation only on 'succeeded' or 'failed'."""
        outcome = ((result or {}).get('data') or {}).get('outcome') if ok else None

        def mutate(o):
            if (not _same_operation_identity(o, inspected_op)
                    or o['state'] != 'unknown'
                    or not isinstance(inspected_step, dict)
                    or inspected_step.get('n') != n
                    or inspected_step.get('kind') != 'readback'
                    or inspected_step.get('state') not in ('starting', 'running', None)
                    or inspected_step.get('settled_at')
                    or not _same_open_step(o, inspected_step)
                    or o['steps'][-1].get('state') not in ('starting', 'running', None)):
                return False
            self._control_state()
            observed = outcome
            if result is not None:
                self._store_result(op_id, n, result)
            if o.get('capability') == 'git.push':  # A released ref-only step cannot prove this push.
                observed = None
            current = o['steps'][-1]
            current.update(state='succeeded' if ok else 'failed', settled_at=c.iso_now().isoformat(),
                           service_result=service_result, outcome=observed)
            if o['state'] == 'unknown' and observed in ('succeeded', 'failed'):
                o['state'] = 'completed-after-cancel' if observed == 'succeeded' and o.get('cancel') else observed
                o['verdict'] = 'reconciled from native readback: ' + observed
                if o['state'] == 'failed':
                    rb_code = (str(((result or {}).get('data') or {}).get('reason')
                                   or (result or {}).get('code') or '').strip() or 'readback_failed')
                    rb_msg = str(o['verdict']).strip()
                    st.record_failure(o, rb_code, rb_msg, verdict=o['verdict'])
            return True

        changed, op = self._update_if_guarded(op_id, mutate)
        if not changed:
            return op
        if folder.is_dir() and not folder.is_symlink():
            import shutil
            shutil.rmtree(folder, ignore_errors=True)
        op = self.announce(op)
        if op['state'] in st.TERMINAL:
            try:
                self.start_waiting()
            except Exception:
                pass
        return op

    # ---- completion notices: CE's own words, replying to the owner's message ----

    def _clear_non_restarting_progress(self, op) -> None:
        """Clear restart_progress owned by op when it settled without restarting Orca or rebooting (#1302)."""
        if not isinstance(op, dict):
            return
        cap_id = op.get('capability')
        state = op.get('state')
        if cap_id not in ('dev.reboot', 'dev.orca.maintain', 'dev.system.maintain'):
            return
        last_step = (op.get('steps') or [{}])[-1] if op.get('steps') else {}
        last_native = last_step.get('native') if isinstance(last_step, dict) else None
        no_restart_current = (
            isinstance(last_native, dict)
            and ((last_native.get('action') == 'current' and not last_native.get('recovered_first'))
                 or (cap_id == 'dev.system.maintain' and last_native.get('rebooted') is False))
        )
        no_restart = (
            state in ('expired', 'rejected')
            or (state in ('interrupted', 'safely-stopped') and (cap_id in ('dev.reboot', 'dev.system.maintain') or not op.get('steps')))
            or (cap_id in ('dev.reboot', 'dev.system.maintain') and state == 'failed')
            or (cap_id == 'dev.orca.maintain' and state == 'failed' and not op.get('steps'))
            or (cap_id in ('dev.orca.maintain', 'dev.system.maintain') and state in ('succeeded', 'completed-after-cancel')
                and no_restart_current)
        )
        if no_restart:
            import om_orca_maintenance as om
            om._clear_restart_progress(self.store, op.get('id'))

    def announce(self, op) -> dict:
        """Tell the owner how an operation Hermes started ended, without the model: a long row in any
        state, any other change that failed, was stopped or has an unknown outcome (unless Hermes got that
        answer in its own reply). Once per state; an undelivered notice is retried by the monitor sweep."""
        try:
            self._clear_non_restarting_progress(op)
            text = announcement(op)
            key = announcement_key(op)
            if text is None or key is None or key in (op.get('announced') or {}):
                return op
            owed_request = self._record_notice(op, 'notice' if key.startswith('held:') else 'result_owed',
                                               announcement(op, render=False), reference_key=key)
            source = op.get('source') or {}
            request = {'v': 1, 'op': 'notice.send', 'text_html': text, 'dedupe_key': 'done:' + op['id'] + ':' + key}
            if source.get('kind') in ('telegram', 'owner-card') and type(source.get('message_id')) is int:
                request['reply_to'] = source['message_id']      # j3w1's message, or the confirm card they tapped
            if not self._notice_attempt(owed_request):
                # No relay I/O began; retain the open row and the existing announcement retry.
                since = op.get('announce_since') or c.iso_now().isoformat()
                return self.store.update(op['id'], lambda o: o.update(announce_pending=key, announce_since=since))
            try:
                reply = self.relay(request)
                if reply == {'ok': False, 'error': 'dedupe_key already identifies a different multipart notice'}:
                    # The relay refused the changed text before sending. Offer the released copy
                    # under the same key so the existing receipt continues to govern the send.
                    reply = self.relay(dict(request, text_html=announcement(op, released=True)))
            except (OSError, ValueError):
                reply = None
            state = key
            if isinstance(reply, dict) and reply.get('ok') is True:
                self._settle_notice(owed_request, 'delivered', receipt=notice_receipt(reply))
                def done(o):
                    o.setdefault('announced', {})[state] = reply.get('message_id')
                    o.pop('announce_pending', None)
                    o.pop('announce_since', None)
                return self.store.update(op['id'], done)
            self._settle_notice(owed_request, notice_state(reply), receipt=notice_receipt(reply))
            since = op.get('announce_since') or c.iso_now().isoformat()
            return self.store.update(op['id'], lambda o: o.update(announce_pending=state, announce_since=since))
        except Exception:       # a notice never changes how the operation settled
            return op

    def announce_pending(self, now=None) -> int:
        """The monitor sweep: notices not yet sent (the relay was restarting, Telegram away, or the settle
        ended before it could send), for a day from the first attempt or from when the operation ended."""
        sent = 0
        now = now or c.iso_now()
        for op in self.store.list():
            if not needs_announcement(op, now):
                continue
            after = self.announce(op)
            sent += int(not after.get('announce_pending'))
        return sent

    READBACK_EVERY_S = 900

    def readback_remote(self, op_id, *, force=False) -> dict:
        """An unknown operation whose native readback needs the network or the owner's login (GitHub,
        git, or the gateway): one readback step in a unit of its own capability. It never runs when
        stopped, at most every 15 minutes per operation unless forced, and settles the operation only
        on a definite native answer."""
        op = self.store.read(op_id)
        cap = caps.BY_ID.get(op['capability'])
        if cap is None:
            return {'op': self.view(op), 'readback': 'not applicable'}
        state = self._control_state()
        if (op['state'] != 'unknown' or cap.profile != 'govx'
                or families.readback(cap.id) is None):
            return {'op': self.view(op), 'readback': 'not applicable'}
        if not state.get('setup') or self.store.foreign() or state['mode'] == 'stopped':
            return {'op': self.view(op), 'readback': 'not now (' + ('stopped' if state.get('mode') == 'stopped'
                                                                    else 'not set up or store foreign') + ')'}
        last = max((s.get('started_at') or '' for s in op.get('steps', []) if s.get('kind') == 'readback'), default='')
        if last and not force:
            import datetime
            try:
                age = (c.iso_now() - datetime.datetime.fromisoformat(last)).total_seconds()
            except ValueError:
                age = self.READBACK_EVERY_S
            if age < self.READBACK_EVERY_S:
                return {'op': self.view(op), 'readback': 'read back ' + str(int(age)) + ' s ago'}
        try:
            reply = self.launch_step(op, cap, kind='readback')
        except (Refusal, st.StoreError) as e:
            return {'op': self.view(self.store.read(op_id)), 'readback': 'not started: ' + str(e)[:120]}
        return dict(reply, readback='ran')

    @contextlib.contextmanager
    def _settlement_leaf(self):
        """Store.lock after a short, bounded wait. Every proof is read again by the caller once the lock is held."""
        deadline = time.monotonic() + SETTLEMENT_LOCK_WAIT_S
        with contextlib.ExitStack() as leaf:
            while True:
                try:
                    leaf.enter_context(self.store.lock(_blocking=False))
                    break
                except st.LockBusy:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.02)
            yield

    def _settlement_update(self, expected, mutate, *, before_write=None):
        """Private settlement CAS: the exact expected record and the owner's proof are checked under the lock.

        Keep Store.update's state/history/durability rules, with an exact expected
        record and a bounded wait for the leaf. No general store transition is widened.
        """
        with contextlib.ExitStack() as leaf:
            try:
                leaf.enter_context(self._settlement_leaf())
            except st.LockBusy:
                raise Refusal('settlement_busy', 'The settlement store is busy; the requested write was refused.') from None
            current = self.store.read(expected['id'])
            if st.canonical(current) != st.canonical(expected):
                raise Refusal('settlement_binding_changed', 'The settlement record changed.')
            before = current['state']
            before_failure = dict(current['failure']) if isinstance(current.get('failure'), dict) else None
            mutate(current)
            after = current['state']
            if (after != before or after == 'running') and after not in st.TRANSITIONS.get(before, set()):
                raise st.StoreError('Refusing settlement transition ' + before + ' -> ' + after)
            st.finalize_failure(current, before=before, before_failure=before_failure)
            if after != before:
                current.setdefault('history', []).append(dict(at=c.iso_now().isoformat(), state=after,
                                                              boot_id=st.boot_id()))
            current['updated_at'] = c.iso_now().isoformat()
            if before_write is not None:
                before_write()
            st.write_atomic(self.store.path_of(expected['id']), st.canonical(current))
        return current

    def preview_resolution(self, op_id, outcome) -> dict:
        from om_roles_thin import preview_settlement
        return preview_settlement(self, op_id, outcome)

    def _settlement_confirm(self, expected):
        """Confirm a read-back intent's directory durability without rewriting it."""
        try:
            with self._settlement_leaf():
                if st.canonical(self.store.read(expected['id'])) != st.canonical(expected):
                    raise Refusal('settlement_binding_changed', 'The settlement receipt changed during confirmation.')
                fd = os.open(self.store.ops, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        except st.LockBusy:
            raise Refusal('settlement_busy', 'The settlement store is busy; confirmation was refused.') from None

    def resolve(self, op_id, outcome, who, evidence='', *, expected=None, guard=None) -> dict:
        """One typed outcome for every settlement; provider effects are never executed. `guard` (admit_card
        only) runs with the store lock held inside the settlement write; its refusal records nothing."""
        from om_roles_thin import apply_settlement
        control_refusal = None

        def check_control():
            # Receipt replay bypasses this guard. Keep the existing settlement readback for write failures.
            nonlocal control_refusal
            try:
                self._control_state()
            except Refusal as error:
                control_refusal = error
                raise
            if guard is not None:
                guard()

        result = apply_settlement(self, op_id, outcome, who, evidence, expected=expected, guard=check_control)
        if control_refusal is not None:
            raise control_refusal from None
        return result

    def _update_if_guarded(self, op_id, mutate) -> tuple[bool, dict]:
        """Apply mutate under Store.lock only when it returns True; no write or publish on no-op."""
        changed = False
        with self.store.lock():
            o = self.store.read(op_id)
            before = o['state']
            before_failure = dict(o['failure']) if isinstance(o.get('failure'), dict) else None
            if mutate(o):
                after = o['state']
                if after != before or after == 'running':
                    if after not in st.TRANSITIONS.get(before, set()) and not (after == before == 'running'):
                        raise st.StoreError('Refusing transition ' + before + ' -> ' + after + ' for ' + op_id)
                st.finalize_failure(o, before=before, before_failure=before_failure)
                now = c.iso_now().isoformat()
                if after != before:
                    o.setdefault('history', []).append({'at': now, 'state': after, 'boot_id': st.boot_id()})
                o['updated_at'] = now
                st.write_atomic(self.store.path_of(op_id), st.canonical(o))
                changed = True
        if changed:
            self.store.publish()
        return changed, o

    def _recover_git_receipt(self, op, runner):
        """Finish from a booked step's own receipt after its settlement callback was interrupted."""
        from om_admin_fam_git import push_receipt_matches, settle_noop

        step = op['steps'][-1]
        n = step['n']
        base_settled = step.get('kind') == 'base' and step.get('state') == 'succeeded'
        name = op['id'][3:] + '-' + str(n)
        previous_unknown = op['state'] == 'unknown' and step.get('state') == 'unknown'
        legacy_partial = bool(step.get('settled_at')) and 'service_result' in step
        legacy_unfinished = legacy_partial and op['state'] != 'unknown'
        if not base_settled and (step.get('kind') or step.get('unit') != GOVX + name + '.service'
                                 or not (_same_open_step(op, step) or previous_unknown or legacy_partial)):
            return None
        try:
            receipt = self.result(op['id'], n)
        except FileNotFoundError:
            receipt = None
        except (OSError, ValueError, st.StoreError):
            return None
        if base_settled:
            changed, current = settle_noop(self, op, receipt)
            return current if changed else None
        copied = receipt is not None
        rc, output, _ = runner(['systemctl', 'show', step['unit'], '--all', '-p', 'ActiveState', '-p', 'InvocationID',
                                '-p', 'LoadState'], timeout=20)
        props = _unit_show_properties(output, _UNIT_SHOW_KEYS)
        ended, invocation = _ended_invocation(rc, props, allow_collected=copied or legacy_unfinished)
        if not ended or (not invocation and props.get('LoadState') != 'not-found'):
            return None
        if invocation and step.get('invocation_id') not in (None, invocation):
            return None
        folder = RESULT_ROOTS[GOVX] / name
        try:
            if not copied and invocation:
                try:
                    receipt = st.read_json(folder / 'result.json')
                except FileNotFoundError:
                    pass
            legacy_failure = (legacy_unfinished and copied
                              and isinstance(receipt, dict) and receipt.get('ok') is False)
            if not legacy_failure and not push_receipt_matches(op, receipt):
                if not legacy_unfinished:
                    return None

                def mark_unknown(o):
                    if (not _same_operation_identity(o, op)
                            or o['state'] not in ('starting', 'running', 'cancel-requested')
                            or not o.get('steps') or o['steps'][-1] != step or o.get('pending_settle')):
                        return False
                    self._control_state()
                    msg = 'the ended push left no matching GitHub SHA readback receipt'
                    o.update(state='unknown')
                    st.record_failure(o, 'push_receipt_missing', msg, verdict=msg)
                    return True

                changed, current = self._update_if_guarded(op['id'], mark_unknown)
                return current if changed else None
            try:
                dispatch = st.read_json(folder / 'dispatch.json')
            except FileNotFoundError:
                dispatch = step.get('dispatch')
        except (OSError, ValueError, st.StoreError):
            return None
        service_result = step.get('service_result') or 'receipt recovered'
        current = self._settle_step(op, step, n, receipt, dispatch, service_result, '', folder, legacy=True)
        return current if current != op else None

    def _launcher_attempt_ended(self, op_id, generation, runner):
        if not isinstance(generation, str) or not re.fullmatch(r'[0-9a-f]{16}', generation):
            return False
        show = ['systemctl', 'show']
        properties = ['--all', '-p', 'ActiveState', '-p', 'InvocationID', '-p', 'LoadState']
        unit = front_unit_name(op_id, generation) + '.service'
        rc, output, _ = runner(show + [unit] + properties, timeout=20)
        props = _unit_show_properties(output, _UNIT_SHOW_KEYS)
        ended, invocation = _ended_invocation(rc, props, allow_collected=True)
        if not ended or invocation:
            return ended
        if props.get('LoadState') != 'not-found':
            return False
        # Older launchers used a shared unit name. Its retained environment must bind this attempt.
        unit = front_unit_name(op_id) + '.service'
        rc, output, _ = runner(show + [unit] + properties + ['-p', 'Environment'], timeout=20)
        props = _unit_show_properties(output, _UNIT_SHOW_KEYS | {'Environment'})
        ended, invocation = _ended_invocation(rc, props)
        if not ended or not invocation:
            return False
        import shlex
        try:
            environment = shlex.split(props.get('Environment', ''))
        except ValueError:
            return False
        prefix = LAUNCH_GENERATION_ENV + '='
        return [item for item in environment if item.startswith(prefix)] == [prefix + generation]

    def reconcile(self, runner=None) -> ReconcileResult:
        """At boot and on demand: every operation whose unit is gone without a settled result is
        unknown until native readback (per capability) proves what happened."""
        from om_roles_thin import (SUPERSEDABLE, reconcile_verifications, settle_reconcile_verified,
                                   settle_superseded, superseding_bindings)

        self._control_state()
        runner = runner or self.runner
        out = []
        stale_ids = set()
        foreign = self.store.foreign()
        operations = self.store.list(isolate_unreadable=True)
        role_bindings = verified_reconciles = None
        unreadable = 0
        for op in operations:
            if op['state'] == 'unreadable':
                unreadable += 1
                continue
            if op['state'] in st.TERMINAL:
                continue
            if op['state'] == 'unknown' and op['capability'] not in caps.BY_ID:
                # Keep unknown capability records for the owner without interrupting this pass.
                continue
            if foreign:
                if op['state'] in ('starting', 'running', 'cancel-requested'):
                    def mark_foreign(o):
                        o.update(state='unknown')
                        st.record_failure(o, 'store_foreign', 'store restored or copied',
                                          verdict='store restored or copied')
                    op = self.store.update(op['id'], mark_foreign)
                elif op['state'] == 'planned':
                    op = self.store.update(op['id'], lambda o: o.update(state='interrupted', verdict='store restored or copied'))
                out.append(op)
                continue
            if op['state'] == 'planned':
                last = (op.get('history') or [{}])[-1]
                if last.get('boot_id') and last['boot_id'] != st.boot_id():
                    op = self.store.update(op['id'], lambda o: o.update(state='interrupted',
                                                                       verdict='requested before a reboot; ask again'))
                    out.append(op)
                elif op.get('reserved'):
                    handoff = op.get('launch_handoff')
                    markers = {k for k in _UNBOOKED_RESERVATION_MARKERS if op.get(k)}
                    claimed = markers == {'launch_claimed'} and op.get('needs_check')
                    if markers and not claimed:
                        continue
                    generation = op.get('reservation_generation')
                    callback_ended = bool(generation and op.get('launch_ended') == generation)
                    if (handoff or claimed) and not callback_ended:
                        if not self._launcher_attempt_ended(op['id'], generation, runner):
                            continue
                    elif not callback_ended and not op.get('needs_check'):
                        continue
                    if claimed:
                        changed, settled_op = self._interrupt_ended_launcher(op)
                    else:
                        changed, settled_op = self._recover_unclaimed_launcher(op, handoff)
                    if changed and settled_op['state'] != 'planned':
                        out.append(settled_op)
                continue
            if pending := op.get('pending_settle'):
                op = self.settle(op['id'], pending['n'])
                out.append(op)
                if op['state'] != 'unknown':
                    continue
            if (op['capability'] == 'git.push' and op.get('steps')
                    and op['state'] in ('starting', 'running', 'cancel-requested', 'unknown')):
                recovered = self._recover_git_receipt(op, runner)
                if recovered is not None:
                    out.append(recovered)
                    continue
            if op['state'] in ('starting', 'running', 'cancel-requested') and op.get('steps'):
                step = op['steps'][-1]
                rc, out_text, _ = runner(['systemctl', 'show', step['unit'], '-p', 'ActiveState', '-p', 'InvocationID'],
                                         timeout=20)
                if is_readonly_probe(op):
                    ended, observed_invocation = _unit_ended_evidence(rc, out_text)
                    if not ended or (step.get('invocation_id') and observed_invocation != step['invocation_id']):
                        continue

                    def mark_gone(o):
                        if (not _same_operation_identity(o, op)
                                or not is_readonly_probe(o)
                                or o['state'] not in ('starting', 'running', 'cancel-requested')
                                or not _same_open_step(o, step, observed_invocation)):
                            return False
                        _fail_open_step(o)
                        o.update(state='failed')
                        st.record_failure(o, 'readonly_probe_unsettled', READONLY_PROBE_VERDICT,
                                          verdict=READONLY_PROBE_VERDICT)
                        return True
                else:
                    if (op['capability'] != 'git.push' and not step.get('kind')
                            and step.get('settled_at') and 'service_result' in step
                            and _unit_ended_evidence(rc, out_text)[0]):
                        # Older settles wrote the step before finishing the operation. Its own result survived.
                        try:
                            receipt = self.result(op['id'], step['n'])
                        except FileNotFoundError:
                            receipt = None
                        root = RESULT_ROOTS[GOVR if step['unit'].startswith(GOVR) else GOVX]
                        folder = root / (op['id'][3:] + '-' + str(step['n']))
                        current = self._settle_step(op, step, step['n'], receipt, step.get('dispatch'),
                                                    step['service_result'], '', folder, legacy=True)
                        if current['state'] != op['state']:
                            out.append(current)
                        continue
                    raw_text = (out_text.decode('utf-8', errors='replace') if isinstance(out_text, bytes)
                                else (out_text if isinstance(out_text, str) else ''))
                    props = dict(line.split('=', 1) for line in raw_text.splitlines() if '=' in line)
                    if props.get('ActiveState') in ('active', 'activating', 'deactivating', 'reloading'):
                        continue

                    def mark_gone(o):
                        if (not _same_operation_identity(o, op)
                                or is_readonly_probe(o)
                                or o['state'] not in ('starting', 'running', 'cancel-requested')
                                or not _same_open_step(o, step)):
                            return False
                        msg = 'the executor unit is gone without a settled result'
                        o.update(state='unknown')
                        st.record_failure(o, 'executor_gone', msg, verdict=msg)
                        return True

                changed, op = self._update_if_guarded(op['id'], mark_gone)
                if changed:
                    out.append(op)
                else:
                    continue
            elif (op.get('input') or {}).get('state') in ('requesting', 'waiting'):
                # Waiting for the owner's protected input: nothing was written, so a request whose time is up (or
                # one from before a reboot) fails definitely; the relay refuses a late answer.
                last = (op.get('history') or [{}])[-1]
                rebooted = bool(last.get('boot_id')) and last['boot_id'] != st.boot_id()
                if rebooted or self.wall() > (op['input'].get('expires_at') or 0) + 60:
                    op = self.end_input(op, 'failed', 'the owner did not answer in time; nothing was saved',
                                        code='input_expired')
                    out.append(op)
            elif op['state'] in ('starting', 'running', 'cancel-requested'):
                # A family front runs in a process (the broker's or om-govf-…); one from an earlier boot
                # died with it, whatever it had done.
                current_boot = st.boot_id()
                last = (op.get('history') or [{}])[-1]
                if last.get('boot_id') and last['boot_id'] != current_boot:
                    def mark_rebooted(o):
                        locked_last = (o.get('history') or [{}])[-1]
                        if (not _same_front_context(o, op)
                                or o['state'] != op['state']
                                or o['state'] not in ('starting', 'running', 'cancel-requested')
                                or o.get('steps')
                                or (o.get('input') or {}).get('state') in ('requesting', 'waiting')
                                or not locked_last.get('boot_id')
                                or locked_last['boot_id'] == current_boot):
                            return False
                        if is_readonly_probe(o):
                            o.update(state='failed')
                            st.record_failure(o, 'readonly_probe_unsettled', READONLY_PROBE_VERDICT,
                                              verdict=READONLY_PROBE_VERDICT)
                        else:
                            msg = 'its front ended with a reboot'
                            o.update(state='unknown')
                            st.record_failure(o, 'front_rebooted', msg, verdict=msg)
                        return True

                    changed, op = self._update_if_guarded(op['id'], mark_rebooted)
                    if changed:
                        out.append(op)
                    else:
                        continue
            if op['state'] == 'unknown':
                cap = caps.BY_ID.get(op['capability'])
                if cap is None:
                    continue
                steps = op.get('steps') or []
                if op.get('needs_check') and steps and _same_open_step(op, steps[-1]):
                    rc, out_text, _ = runner(['systemctl', 'show', steps[-1]['unit'], '-p', 'ActiveState',
                                              '-p', 'InvocationID'], timeout=20)
                    ended, _ = _unit_ended_evidence(rc, out_text)
                    if not ended:
                        continue
                if op['capability'] == 'git.push' and op.get('steps'):
                    continue
                if is_readonly_probe(op):
                    changed, settled = self._settle_readonly_unknown_locked(op, runner=runner)
                    if changed:
                        out.append(settled)
                    continue
                status, settled = self._readback_locked(op)
                if status == 'stale':
                    stale_ids.add(op['id'])
                    continue
                if status == 'unchanged' and op['capability'] in SUPERSEDABLE:
                    if role_bindings is None:
                        role_bindings = superseding_bindings(operations, self.store.meta()['instance'])
                    settled = settle_superseded(self.store, op, role_bindings)
                elif status == 'unchanged' and op['capability'] == 'dev.roles.reconcile':
                    if verified_reconciles is None:     # a later reconcile verified the role healthy (#649)
                        verified_reconciles = reconcile_verifications(operations, self.store.meta()['instance'])
                    settled = settle_reconcile_verified(self.store, op, verified_reconciles)
                if status == 'settled' or settled is not op:
                    out.append(settled)
                elif cap.profile == 'govx':
                    reply = self.readback_remote(op['id'])
                    if reply.get('readback') == 'ran':
                        out.append(self.store.read(op['id']))
        last = {}
        for o in out:                    # one notice per operation: what it ended as in this pass
            if o['id'] not in stale_ids:
                last[o['id']] = o
        out = [self.announce(self.store.read(i)) for i in last]
        if not foreign:
            planned_now = [o for o in self.store.list(states={'planned'}, isolate_unreadable=True)
                           if o.get('state') == 'planned']
            has_waiter = False
            if planned_now:
                try:
                    has_waiter = any(o.get('waiting_on') and not o.get('reserved') and not self.blockers(o)
                                     for o in planned_now)
                except (OSError, ValueError, st.StoreError):
                    has_waiter = False
            if any(o['state'] in st.TERMINAL for o in out) or has_waiter:
                before_planned = {o['id']: (o['state'], bool(o.get('reserved'))) for o in planned_now}
                try:
                    self.start_waiting()
                except Exception:       # a waiting operation's own start failure is its own record's business
                    pass
                for op_id, (before_state, before_reserved) in sorted(before_planned.items()):
                    if op_id in last or op_id in stale_ids:
                        continue
                    try:
                        current = self.store.read(op_id)
                    except (OSError, ValueError, st.StoreError):
                        continue
                    if current.get('state') != before_state or bool(current.get('reserved')) != before_reserved:
                        out.append(self.announce(current))
        return ReconcileResult(out, unreadable)

    def _settle_readonly_unknown_locked(self, op, *, runner=None) -> tuple[bool, dict]:
        """Settle an unchanged unknown read-only probe as failed without clobbering live/replaced steps."""
        if not is_readonly_probe(op) or op.get('state') != 'unknown':
            return False, self.store.read(op['id']) if isinstance(op, dict) and op.get('id') else op
        inspected_steps = op.get('steps') if isinstance(op.get('steps'), list) else []
        inspected_step = inspected_steps[-1] if inspected_steps else None
        observed_invocation = None
        if inspected_step is not None:
            if not isinstance(inspected_step, dict):
                return False, self.store.read(op['id'])
            historical_settled = (bool(inspected_step.get('settled_at'))
                                  and inspected_step.get('state') in ('unknown', 'failed', 'succeeded'))
            if not historical_settled:
                if (inspected_step.get('kind') == 'readback'
                        and inspected_step.get('state') in ('starting', 'running', None)
                        and not inspected_step.get('settled_at')):
                    return False, self.store.read(op['id'])
                unit = inspected_step.get('unit')
                if not isinstance(unit, str) or not unit.strip():
                    return False, self.store.read(op['id'])
                rc, out_text, _ = (runner or self.runner)(
                    ['systemctl', 'show', unit, '-p', 'ActiveState', '-p', 'InvocationID'], timeout=20)
                ended, observed_invocation = _unit_ended_evidence(rc, out_text)
                if not ended or (inspected_step.get('invocation_id')
                                 and observed_invocation != inspected_step['invocation_id']):
                    return False, self.store.read(op['id'])

        def settle_probe(o):
            if (o['state'] != 'unknown'
                    or not is_readonly_probe(o)
                    or not _same_front_context(o, op)):
                return False
            current_steps = o.get('steps') if isinstance(o.get('steps'), list) else []
            if len(current_steps) != len(inspected_steps):
                return False
            if inspected_step is not None:
                current_step = current_steps[-1]
                if (not _same_step_identity(current_step, inspected_step, observed_invocation)
                        or current_step.get('state') != inspected_step.get('state')
                        or current_step.get('settled_at') != inspected_step.get('settled_at')
                        or (current_step.get('kind') == 'readback'
                            and current_step.get('state') in ('starting', 'running', None)
                            and not current_step.get('settled_at'))):
                    return False
            _fail_open_step(o)
            o.update(state='failed')
            st.record_failure(o, 'readonly_probe_unsettled', READONLY_PROBE_VERDICT,
                              verdict=READONLY_PROBE_VERDICT)
            return True

        return self._update_if_guarded(op['id'], settle_probe)

    def _settle_readonly_unknown(self, op) -> dict:
        """Settle an open unknown read-only probe as failed under a guarded Store transaction."""
        _, current = self._settle_readonly_unknown_locked(op)
        return current

    def _readback_locked(self, op) -> tuple[str, dict]:
        """Settle an unchanged unknown operation from native family readback under Store.lock.

        Returns ('settled', current) when a native result committed, ('stale', current) when the
        stored record changed before the lock was taken, or ('unchanged', op) when no native
        settlement applied.
        """
        if is_readonly_probe(op):
            changed, current = self._settle_readonly_unknown_locked(op)
            return ('settled' if changed else 'stale'), current
        if (not isinstance(op, dict) or op.get('state') != 'unknown'
                or op.get('capability') not in caps.BY_ID):
            return 'unchanged', op
        if op.get('capability') == 'dev.release.install' and op.get('ship_card') is not None:
            # Release transaction files do not bind a ship-card operation id; an uncertain ship install
            # stays unknown and spent unless operation-specific proof names the original operation.
            return 'unchanged', op
        inspected = st.canonical(op)
        inspected_op = json.loads(inspected)
        inspected_cancel = bool(inspected_op.get('cancel'))
        readback = families.readback(inspected_op['capability'])
        if readback is None:
            return 'unchanged', op

        def matches_inspected(o):
            return (st.canonical(o) == inspected
                    and _same_front_context(o, inspected_op)
                    and not is_readonly_probe(o)
                    and o.get('state') == 'unknown'
                    and o.get('steps') == inspected_op.get('steps')
                    and bool(o.get('cancel')) == inspected_cancel
                    and not (o.get('capability') == 'dev.release.install' and o.get('ship_card') is not None))

        def revalidate_unchanged():
            _, current = self._update_if_guarded(inspected_op['id'], lambda o: False)
            return ('unchanged', op) if matches_inspected(current) else ('stale', current)

        try:
            outcome = readback(op)
        except Exception:
            return revalidate_unchanged()
        # A family whose history is read against its proof returns it with success: one update keeps both.
        outcome, proof = outcome if isinstance(outcome, tuple) and len(outcome) == 2 else (outcome, None)
        if outcome not in ('succeeded', 'failed') or (proof is not None and (not callable(proof) or outcome != 'succeeded')):
            return revalidate_unchanged()
        final = 'completed-after-cancel' if outcome == 'succeeded' and inspected_cancel else outcome

        def settled(o):
            if not matches_inspected(o):
                return False
            if proof is not None:
                proof(o)
            verdict = 'reconciled from native readback: ' + outcome
            o.update(state=final, verdict=verdict)
            if final == 'failed':
                st.record_failure(o, 'readback_failed', verdict, verdict=verdict)
            return True

        try:
            changed, current = self._update_if_guarded(inspected_op['id'], settled)
        except Exception:
            if proof is None:
                raise
            return revalidate_unchanged()
        return ('settled' if changed else 'stale'), current

    def _readback(self, op) -> dict:
        """An unknown outcome, settled only by the family's native readback (a marker, a ref, a
        receipt, a release record). No answer, an error or anything but succeeded/failed leaves it
        unknown; nothing is ever assumed. Readbacks that need the network or a credential answer
        None here (reconcile has neither) and stay unknown."""
        _, current = self._readback_locked(op)
        return current

    def result(self, op_id, n) -> dict:
        path = self.store.ops / (op_id + '.result.' + str(n) + '.json')
        return st.read_json(path)

    # ---- the internal socket: the relay's commands ----

    def internal(self, req: dict, who: dict, peer=None, fds=()) -> dict:
        if str(req.get('op', '')).startswith('operation.'):
            if fds or who.get('kind') != 'orca-question':
                with st.refusal_field('peer'):
                    raise Refusal('peer', 'Typed operations require the verified native caller channel and no descriptors.')
            from om_admin_callers import operation_internal
            from om_owner_requests import Refused as CallerRefused
            try:
                return operation_internal(self, req, who, peer)
            except caps.Invalid as error:
                raise Refusal(error.code, str(error)) from None
            except (CallerRefused, ValueError, KeyError, OSError) as error:
                raise Refusal('caller_binding', str(error)[:300]) from None
        if req.get('op') == 'roles.status':
            if fds or who.get('kind') not in ('orca-question', 'owner-question-view'):
                raise Refusal('peer', 'Role status requires the existing verified native or owner read channel.')
            from om_roles_thin import status_internal
            return status_internal(self, req, who, peer)
        if req.get('op') == 'work.wake':
            if fds:
                raise Refusal('request', 'Wakes never carry protected-input descriptors.')
            if who.get('kind') != 'orca-question' or peer is None:
                raise Refusal('peer', 'A wake requires the verified native Orca caller channel.')
            from om_monitor import schedule_wake
            return schedule_wake(self, req, who, peer)
        if str(req.get('op', '')).startswith('work.') or req.get('op') == 'relay.work':
            allow_media_fd = (who.get('kind') == 'relay' and req.get('op') == 'relay.work'
                              and req.get('action') == 'prefix' and len(fds) == 1)
            if fds and not allow_media_fd:
                raise Refusal('request', 'Work records never carry protected-input descriptors.')
            from om_telegram_results import work_internal, relay_work
            if req.get('op') == 'relay.work':
                if who.get('kind') != 'relay':
                    raise Refusal('peer', 'Only the authenticated relay handles a Telegram work intent.')
                return relay_work(self, req, who, peer, fds=fds)
            if who.get('kind') not in ('orca-question', 'owner-question-view'):
                raise Refusal('peer', 'This endpoint only serves verified work records and their read-only view.')
            return work_internal(self, req, who, peer)
        if str(req.get('op', '')).startswith('relay.recover.'):
            if fds or who.get('kind') != 'relay':
                raise Refusal('peer', 'Only the authenticated Telegram relay handles /os_recover.')
            if peer is not None:
                peer.check()
            if req['op'] == 'relay.recover.open':
                return self.recover_open(req, peer=peer)
            if req['op'] == 'relay.recover.bind':
                return self.recover_bind(req, peer=peer)
            if req['op'] == 'relay.recover.propose':
                return self.recover_propose(req, peer=peer)
            raise Refusal('request', 'Unsupported recovery request on the admission socket.')
        if str(req.get('op', '')).startswith('owner.') or who['kind'] in ('orca-question', 'owner-question-view'):
            from om_owner_requests import Service, Refused as RequestRefused, Unavailable as RequestUnavailable
            if fds:
                raise Refusal('request', 'Ordinary owner requests carry no protected input descriptors.')
            try:
                return Service(self).internal(req, who, peer)
            except RequestUnavailable as error:
                raise Refusal('owner_request_unavailable', str(error)) from None
            except RequestRefused as error:
                raise Refusal('owner_request', str(error)) from None
        if who['kind'] == 'relay' and req.get('op') == 'peer.classify':
            c.checked_keys(req, {'v', 'op'})
            if len(fds) != 1:
                raise Refusal('request', 'peer.classify carries exactly one pidfd.')
            if peer is not None:
                peer.check()
            return {'ok': True, **classify_pidfd(fds[0])}
        if who['kind'] == 'relay' and req.get('op') == 'pm.input.deliver':
            return self.input_deliver(req, fds, peer)
        if fds:
            raise Refusal('request', 'Only pm.input.deliver and peer.classify carry a descriptor.')
        if who['kind'] == 'relay' and req.get('op') == 'pm.input.closed':
            c.checked_keys(req, {'v', 'op', 'request_id', 'state'})
            if req['state'] not in ('expired', 'cancelled') or not st.OP_ID.fullmatch(str(req['request_id'])):
                raise Refusal('request', 'pm.input.closed names an operation and expired or cancelled.')
            op = self.store.read(req['request_id'])
            if op['capability'] in INPUT_ROWS:
                self.end_input(op, 'failed' if req['state'] == 'expired' else 'safely-stopped',
                               ('the owner did not answer in time' if req['state'] == 'expired' else
                                'the owner cancelled the request') + '; nothing was saved')
            return {'ok': True}
        if who['kind'] == 'relay' and req.get('op') == 'relay.command':
            if peer is not None:
                peer.check()
            return {'ok': True, 'reply_html': self.command(req)}
        if who['kind'] == 'relay' and req.get('op') == 'hermes.busy':
            c.checked_keys(req, {'v', 'op'})
            if peer is not None:
                peer.check()
            return {'ok': True, 'busy': hermes_busy()}
        if who['kind'] == 'relay' and req.get('op') == 'hermes.runtime':
            c.checked_keys(req, {'v', 'op'})
            if peer is not None:
                peer.check()
            return {'ok': True, 'runtime': hermes_runtime()}
        if who['kind'] == 'relay' and req.get('op') == 'hermes.confirm':
            # The relay attests its own managed-bot identity state here. This caller is pinned to the relay unit
            # (internal_caller, peer.check): the same process that would answer a status callback, which this
            # capped unit cannot reach (no om-admin group) and which would wait on the Relay lock its caller holds.
            c.checked_keys(req, {'v', 'op', 'messages'}, {'identity'})
            if fds or type(req['v']) is not int or req['v'] != 1:
                raise Refusal('request', 'hermes.confirm accepts version 1 and no descriptors.')
            if type(req.get('identity', '')) is not str or len(req.get('identity', '')) > 32:
                raise Refusal('request', 'hermes.confirm takes the relay identity state as a short word.')
            messages = req['messages']
            if not isinstance(messages, list) or not 1 <= len(messages) <= 50:
                raise Refusal('request', 'hermes.confirm takes 1 to 50 message ids and dates.')
            for message in messages:
                if (not isinstance(message, dict) or set(message) != {'message_id', 'date'}
                        or type(message['message_id']) is not int or not 0 < message['message_id'] < 10**16
                        or type(message['date']) is not int or not 0 <= message['date'] < 2**32):
                    raise Refusal('request', 'Each message needs a bounded numeric message_id and Telegram date.')
            if len({(m['message_id'], m['date']) for m in messages}) != len({m['message_id'] for m in messages}):
                raise Refusal('request', 'Each message_id has one Telegram date in a confirmation read.')
            messages = list({m['message_id']: m for m in messages}.values())
            if peer is not None:
                peer.check()
            if req.get('identity') != 'ok':      # absent (an older relay not yet restarted), unknown or mismatch
                return {'ok': True, 'store': {'state': 'unknown', 'reason': 'managed bot identity is unavailable'}}
            return {'ok': True, 'store': hermes_confirm(messages, owner=owner_telegram_id())}
        raise Refusal('request', 'Unsupported request on the admission socket.')

    def card_settlement(self, args) -> tuple[dict, dict]:
        """What an `admin.resolve` confirm card may settle, read now: (the live preview, the binding the card seals).

        The preview must select `resolve_without_role`. The sealed binding covers the operation's unchanging
        identity, capability and settlement class. A readback step added later must not spend j3w1's approval."""
        preview = self.preview_resolution(args['op'], args['outcome'])
        if preview['outcome'] != 'preview' or preview['reason']['action'] != 'resolve_without_role':
            raise Refusal('card_settlement', 'card_settlement: the preview does not select a settlement eligible for a card. '
                          'Check the result with j3w1\'s SSH command (' + str(preview['reason']['code']) + ').')
        target = self.store.read(args['op'])
        identity = st.digest({key: target.get(key) for key in ('id', 'capability', 'args', 'created_at', 'store_instance')})
        return preview, {'operation': identity, 'capability': target['capability'], 'class': preview['class']}

    def card_operation(self, row):
        """The operation already recorded for one confirm card, or None. A record fact, read only.

        An ordinary card's operation carries client_ref `card:<row id>` and the `owner-card` initiator; a
        settlement card's is the operation it settled, whose `resolved` names this row. Only admit_card writes
        either, after it authenticated the row."""
        value = row.get('decision') if isinstance(row.get('decision'), dict) else {}
        if value.get('capability') == 'admin.resolve':
            try:
                target = self.store.read((value.get('args') or {}).get('op'))
            except (OSError, ValueError, KeyError, TypeError, st.StoreError):
                return None
            done = target.get('resolved') or {}
            return target if done.get('by') == 'owner-card' and done.get('session') == row['id'] else None
        return next((op for op in self.store.list() if op.get('client_ref') == 'card:' + row['id']
                     and (op.get('initiator') or {}).get('kind') == 'owner-card'), None)

    def _effect_ship_card(self, op, cap, *, locked=False):
        """Re-verify the sealed release-ship card and spend marker before any effect or credential delivery."""
        import math
        import om_decisions as decisions
        from om_owner_requests import Requests
        ship = op.get('ship_card')
        args = op.get('args') or {}
        source = op.get('source') or {}
        if (not decisions.valid_ship_card_keys(ship)
                or type(ship.get('answered_at')) not in (int, float)
                or not math.isfinite(ship['answered_at']) or ship['answered_at'] <= 0
                or type(ship.get('answer_date')) is not int or ship['answer_date'] <= 0
                or cap.id != decisions.SHIP_CAPABILITY or op.get('capability') != decisions.SHIP_CAPABILITY
                or (op.get('initiator') or {}).get('kind') != 'owner-card'
                or source.get('kind') != 'owner-card' or source.get('id') != ship['id']
                or op.get('client_ref') != 'card:' + ship['id']
                or set(args) != {'sha'} or not isinstance(args.get('sha'), str)
                or decisions._SHA.fullmatch(args['sha']) is None
                or ('merge' in ship and ship['merge'] != args['sha'])
                or (decisions.is_ship_release_binding(ship) and ship['commit'] != args['sha'])):
            raise Refusal('card_changed', 'The sealed release-ship card binding is malformed; no effect starts.')
        if op.get('cancel'):
            raise Refusal('stopped', 'Administration was stopped or the operation was cancelled; no effect starts.')
        requests = Requests(self.store, clock=self.wall)
        try:
            row = requests._read(ship['id']) if locked else requests.get(ship['id'])
        except (OSError, ValueError, st.StoreError):
            raise Refusal('card_changed', 'The sealed release-ship card could not be read; no effect starts.') from None
        state = self.store.state() if locked else self.state()
        if (not decisions.is_ship_confirm(row) or not decisions.authentic_receipt(row)
                or str(row['card'].get('owner')) != str(owner_telegram_id())
                or row.get('answered_at') != ship['answered_at']
                or (row.get('answer_source') or {}).get('date') != ship['answer_date']
                or (row.get('decision') or {}).get('binding') != {
                    key: ship[key] for key in ship.keys() - decisions.SHIP_RECEIPT_FIELDS}
                or row.get('confirm_operation') != op.get('id')
                or row.get('confirm_commit') != {'capability': cap.id, 'sha': args['sha'], 'operation': op.get('id')}):
            raise Refusal('card_changed', 'The sealed release-ship card approval no longer holds; no effect starts.')
        if state.get('mode') != 'normal':
            raise Refusal('stopped', 'Administration is stopped; no effect starts.')
        if row.get('epoch') != op.get('epoch') or state.get('epoch') != op.get('epoch'):
            raise Refusal('epoch', 'Administration was stopped since this was requested; no effect starts.')
        disposition = (row.get('delivery') or {}).get('invalidated') or row.get('state')
        if disposition == 'closed':
            raise Refusal('card_changed', 'The release-ship confirmation card was withdrawn; no effect starts.')
        if disposition == 'superseded':
            raise Refusal('card_changed', 'The release-ship confirmation card was superseded; no effect starts.')
        if not decisions.authentic(row) or row.get('state') not in ('answered', 'unknown', 'delivered'):
            raise Refusal('card_changed', 'The sealed release-ship card approval no longer holds; no effect starts.')
        if not decisions.ship_tap_fresh(row, self.wall()):
            raise Refusal('card_stale', 'The Ship it approval is older than 24 hours; no effect starts. Ask again.')

    def _effect_word_card(self, op, cap, field, *, locked=False, check_fresh=True, continuation_max_s=None):
        """Shared owner-card effect-time verification for sealed DRAINED and REPLACE confirmation cards."""
        import om_decisions as decisions
        from om_owner_requests import Requests, Refused as RequestRefused
        card_ref = op.get(field)
        source = op.get('source') or {}
        if (not isinstance(card_ref, dict) or set(card_ref) != {'id', 'binding'}
                or not isinstance(card_ref.get('id'), str)
                or (op.get('initiator') or {}).get('kind') != 'owner-card'
                or source.get('kind') != 'owner-card' or source.get('id') != card_ref['id']
                or op.get('client_ref') != 'card:' + card_ref['id']
                or op.get('capability') != cap.id):
            raise Refusal('card_changed', 'The sealed confirmation card binding is malformed; no effect starts.')
        if op.get('cancel'):
            raise Refusal('stopped', 'Administration was stopped or the operation was cancelled; no effect starts.')
        requests = Requests(self.store, clock=self.wall)
        try:
            row = requests._read(card_ref['id']) if locked else requests.get(card_ref['id'])
        except (OSError, ValueError, st.StoreError):
            raise Refusal('card_changed', 'The sealed confirmation card could not be read; no effect starts.') from None
        state = self.store.state() if locked else self.state()
        if state.get('mode') != 'normal':
            raise Refusal('stopped', 'Administration is stopped; no effect starts.')
        if row.get('epoch') != op.get('epoch') or state.get('epoch') != op.get('epoch'):
            raise Refusal('epoch', 'Administration was stopped since this card was issued; no effect starts.')
        value = row.get('decision')
        if (row.get('kind') != 'decision' or row.get('decision_origin') != 'owner-card'
                or not decisions.authentic(row)
                or str((row.get('card') or {}).get('owner')) != str(owner_telegram_id())
                or not isinstance(value, dict) or value.get('type') != 'confirm'
                or value.get('capability') != cap.id or value.get('args') != op.get('args')
                or value.get('binding') != card_ref['binding']
                or not same_plan(op, op.get('plan'))
                or value.get('plan_digest') != op.get('plan_digest')
                or 'confirm_refused' in row
                or row.get('confirm_operation') != op.get('id')):
            raise Refusal('card_changed', 'The sealed confirmation card approval no longer holds; no effect starts.')
        try:
            decisions.validate(value)
        except RequestRefused:
            raise Refusal('card_changed', 'The sealed confirmation card no longer validates; no effect starts.') from None
        if check_fresh:
            now_s = self.wall()
            if not decisions.word_tap_fresh(row, now_s):
                card = row.get('card') if isinstance(row.get('card'), dict) else {}
                t_card = [t for t in (row.get('created_at'), card.get('sent_at'), card.get('message_date')) if decisions._finite_ts(t)]
                t_ans, t_src = row.get('answered_at'), (row.get('answer_source') or {}).get('date')
                if not (continuation_max_s is not None and decisions.word_tap_fresh(row, t_ans) and t_card
                        and all(decisions._finite_ts(t) and 0 <= now_s - t <= continuation_max_s for t in (t_ans, t_src, min(t_card)))):
                    raise Refusal('card_stale', 'The approval is older than 15 minutes; nothing ran. Ask again.')
        return row

    def _effect_drain_card(self, op, cap, *, locked=False, check_fresh=True, continuation_max_s=None):
        import om_decisions as decisions
        if not decisions.is_drain_operation(cap.id, op.get('args')):
            raise Refusal('drain_card', 'Malformed Orca drain card binding; no effect starts.')
        return self._effect_word_card(op, cap, 'drain_card', locked=locked, check_fresh=check_fresh, continuation_max_s=continuation_max_s)

    def _effect_replace_card(self, op, cap, *, locked=False):
        if cap.id != 'dev.config.replace' or op.get('args') != {}:
            raise Refusal('replace_card', 'Malformed REPLACE card binding; no effect starts.')
        return self._effect_word_card(op, cap, 'replace_card', locked=locked, check_fresh=True)

    def _effect_recover_card(self, op, cap, *, locked=False):
        import om_decisions as decisions
        if (cap.id != 'dev.reboot' or op.get('args') != {}
                or ((op.get('plan') or {}).get('facts') or {}).get('recover_idle_guard') is not True):
            raise Refusal('card_changed', 'Malformed recovery reboot card binding; no effect starts.')
        row = self._effect_word_card(op, cap, 'recover_card', locked=locked, check_fresh=True)
        if not decisions.is_recover_confirm(row):
            raise Refusal('card_changed', 'The sealed recovery reboot card no longer matches /os_recover; no effect starts.')
        return row

    def github_label_card_scope(self, args, *, locked=False):
        """A Director card may delegate one registered repository with no assigned lead."""
        from om_roles_thin import RoleRecords

        project = args['repo'].removeprefix(c.OWNER + '/')
        if project not in self.registered:
            raise Refusal('card_scope', 'A label deletion card requires an exact registered repository.')
        roles = RoleRecords(self.store)
        read = roles.get_locked if locked else roles.get
        try:
            lead = read('lead', project, include_unstarted=True, strict=True)
        except (OSError, ValueError, st.StoreError):
            raise Refusal('card_scope', 'OS could not verify whether this repository has a lead.') from None
        if lead is not None:
            raise Refusal('card_scope', 'This repository has an assigned lead. Its lead uses the own-repository duty.')

    def card_guard(self, row, *, commit=None, recovering=None):
        """The confirm row's authorization, read again with Store.lock HELD at the write that consumes it (the
        operation's creation, or the settlement). Records only. `row` is what admit_card / admit_ship_card
        authenticated before it planned or previewed; a Stop or a new epoch, a withdrawal, a supersession, a
        changed list or the tap window passing during that wait refuse here, and so does any change of the row."""
        import om_decisions as decisions
        from om_owner_requests import Requests
        now = Requests(self.store, clock=self.wall)._read(row['id'])
        state = self.store.state()
        if decisions.is_ship_confirm(now):
            if state.get('mode') == 'stopped':
                raise Refusal('stopped', 'Administration is stopped; nothing ran.')
            refusal = decisions.ship_confirm_refusal(now, state, self.wall())
            if refusal is None and (not self.ready() or self.store.foreign()
                                    or str(now['card'].get('owner')) != str(owner_telegram_id())
                                    or now.get('question') != decisions.render(
                                        now['decision'], task=now['thread'].get('task'), issue=now['thread'].get('issue'))):
                refusal = 'card_changed: the release ship card no longer matches root state; nothing ran.'
        else:
            refusal = decisions.confirm_refusal(now, state, self.wall(), recovering=recovering)
        if refusal is None and (now.get('decision_seal') != row.get('decision_seal') or now.get('epoch') != row['epoch']
                                or state.get('epoch') != row['epoch'] or now.get('answer_source') != row.get('answer_source')
                                or (now.get('decision') or {}).get('binding') != (row.get('decision') or {}).get('binding')):
            refusal = 'card_changed: the operation or the card list changed since this card; nothing ran.'
        if refusal is None and now['decision']['capability'] == 'dev.roles.switch':
            from om_roles_thin import switch_card_targets
            binding = now['decision']['binding']
            if binding is None or switch_card_targets(self.store, now['decision']['args']) != binding:
                refusal = 'card_changed: a target role binding changed since this switch card; nothing ran.'
        if refusal is not None:
            raise Refusal(refusal.split(':', 1)[0], refusal)
        if now['decision']['capability'] == 'github.labels.delete':
            self.github_label_card_scope(now['decision']['args'], locked=True)

    def _mark_card_spent_locked(self, requests, row, op, *, commit=None):
        """Under Store.lock: durably bind the card's single-use spend marker to `op` (and exact `commit` when given)."""
        changed = False
        if row.get('confirm_operation') != op['id']:
            row['confirm_operation'] = op['id']
            changed = True
        if commit is not None:
            marker = {'capability': op['capability'], 'sha': commit, 'operation': op['id']}
            if row.get('confirm_commit') != marker:
                row['confirm_commit'] = marker
                changed = True
        if changed:
            row['card'].pop('edited_state', None)
            row['card'].pop('edited_view', None)
            requests._save(row)

    def _spent_card_operation_locked(self, row, proposal, *, commit=None):
        """Under Store.lock: return the existing operation for an exact retry of a spent card, refuse a mismatch, or None."""
        if 'confirm_refused' in row:
            raise Refusal('card_changed', 'card_changed: this confirmation card was already refused; nothing ran again.')
        recorded = None
        op_id = row.get('confirm_operation')
        if op_id is None:
            recorded = self.card_operation(row)
            op_id = recorded['id'] if recorded is not None else None
        if op_id is None:
            return None
        spent = row.get('confirm_commit')
        if commit is not None and 'confirm_commit' in row:
            if (not isinstance(spent, dict)
                    or spent.get('capability') != proposal['capability'] or spent.get('sha') != commit
                    or spent.get('operation') != op_id):
                raise Refusal('card_changed', 'card_changed: this confirmation card was already spent on another '
                              'operation or commit; nothing ran again.')
        try:
            op = recorded if recorded is not None else self.store.read(op_id)
        except (OSError, ValueError, st.StoreError):
            raise Refusal('card_changed', 'card_changed: this confirmation card was already used; nothing ran again.') from None
        if (op.get('capability') != proposal['capability'] or op.get('args') != proposal['args']
                or (op.get('source') or {}).get('id') != row['id']
                or (row.get('epoch') is not None and op.get('epoch') != row['epoch'])):
            raise Refusal('card_changed', 'card_changed: this confirmation card was already used for another '
                          'operation or commit; nothing ran again.')
        if proposal.get('recover_card') is not None and (
                op.get('recover_card') != proposal['recover_card']
                or ((op.get('plan') or {}).get('facts') or {}).get('recover_idle_guard') is not True):
            raise Refusal('card_changed', 'card_changed: this recovery confirmation card binding changed; '
                          'nothing ran again.')
        return op

    def _spent_ship_operation_locked(self, requests, ident, capability_id, args, commit, *,
                                     expected_card=None, ship_binding=None, check_caller=None):
        """Under Store.lock: centralized read-only lookup of an already-spent ship card's original operation.

        Distinguishes historical receipt authenticity (`decisions.authentic_receipt`) from active new-effect
        eligibility (`decisions.authentic`): an already-spent card's original operation stays readable by the
        authorized Director for the exact same authentic card, capability and SHA across retirement/replacement,
        Stop and expiry, without mutating the card or granting eligibility for any new effect. Unspent cards
        return `(current, None)`; mismatched or refused cards raise `card_changed`; caller drift raises
        `caller_binding` via `check_caller`.
        """
        import om_decisions as decisions
        if self.store.foreign():
            raise Refusal('store', 'The administrator store does not match its anchor (restored or copied); '
                          'nothing runs until the owner checks it.')
        current = requests._read(ident)
        if 'confirm_refused' in current:
            raise Refusal('card_changed', 'card_changed: this confirmation card was already refused; nothing ran again.')
        recorded = None
        op_id = current.get('confirm_operation')
        if op_id is None:
            recorded = self.card_operation(current)
            op_id = recorded['id'] if recorded is not None else None
        if op_id is None:
            return current, None
        changed = Refusal('card_changed', 'card_changed: this confirmation card was already used for another '
                          'operation or commit; nothing ran again.')
        if (not decisions.is_ship_confirm(current) or not decisions.authentic_receipt(current)
                or str(current['card'].get('owner')) != str(owner_telegram_id())):
            raise changed
        value = current['decision']
        proposer = value.get('proposer') if isinstance(value, dict) else None
        if (not isinstance(proposer, dict) or proposer.get('role') != 'director'
                or proposer.get('project') != 'os' or not isinstance(value.get('binding'), dict)):
            raise changed
        if expected_card is not None and (
                current.get('decision_seal') != expected_card.get('decision_seal')
                or current.get('epoch') != expected_card.get('epoch')):
            raise changed
        marker = {'capability': capability_id, 'sha': commit, 'operation': op_id}
        if 'confirm_commit' in current or current.get('confirm_operation') is not None:
            if current.get('confirm_commit') != marker:
                raise Refusal('card_changed', 'card_changed: this confirmation card was already spent on another '
                              'operation or commit; nothing ran again.')
        try:
            op = recorded if recorded is not None else self.store.read(op_id)
        except (OSError, ValueError, st.StoreError):
            raise changed from None
        expected_ship = {'id': current['id'], **(value['binding']),
                         'answered_at': current['answered_at'], 'answer_date': current['answer_source']['date']}
        if (op.get('capability') != capability_id or op.get('args') != args
                or (op.get('initiator') or {}).get('kind') != 'owner-card'
                or (op.get('source') or {}).get('kind') != 'owner-card'
                or (op.get('source') or {}).get('id') != current['id']
                or op.get('client_ref') != 'card:' + current['id']
                or current.get('epoch') is None or op.get('epoch') != current.get('epoch')
                or op.get('ship_card') != expected_ship
                or (ship_binding is not None and op.get('ship_card') != ship_binding)):
            raise changed
        if check_caller is not None:
            check_caller()
        return current, op

    def _spent_ship_reply(self, requests, ident, capability_id, args, commit, *,
                          expected_card=None, ship_binding=None, before_lock=None, lock_guard=None,
                          reoffered_source=None):
        """Read-only exact return of an already-spent ship card's original operation under Store.lock, or None."""
        with self.store.lock():
            _, spent = self._spent_ship_operation_locked(
                requests, ident, capability_id, args, commit,
                expected_card=expected_card, ship_binding=ship_binding, check_caller=lock_guard)
        if spent is None:
            return None
        if before_lock is not None:
            before_lock()
            with self.store.lock():
                _, spent = self._spent_ship_operation_locked(
                    requests, ident, capability_id, args, commit,
                    expected_card=expected_card, ship_binding=ship_binding, check_caller=lock_guard)
            if spent is None:
                return None
        return self.duplicate(spent, reoffered_source=reoffered_source)

    def _spend_card_locked(self, card, proposal, *, commit=None, guard=None):
        """Under Store.lock: dedupe exact retry, guard, create the operation and mark the card spent."""
        import om_decisions as decisions
        from om_owner_requests import Requests
        requests = Requests(self.store, clock=self.wall)
        if commit is not None and decisions.is_ship_confirm(card):
            now, existing = self._spent_ship_operation_locked(
                requests, card['id'], proposal['capability'], proposal['args'], commit,
                expected_card=card, ship_binding=proposal.get('ship_card'), check_caller=guard)
            if existing is not None:
                return existing, False
        else:
            now = requests._read(card['id'])
            existing = self._spent_card_operation_locked(now, proposal, commit=commit)
            if existing is not None:
                self._mark_card_spent_locked(requests, now, existing, commit=commit)
                return existing, False
        if guard is not None:
            guard()
        self.card_guard(card, commit=commit)
        op = self.store._find_request_locked(proposal)
        if op is not None:
            if (op.get('capability') != proposal['capability'] or op.get('args') != proposal['args']
                    or (op.get('source') or {}).get('id') != card['id']):
                raise Refusal('card_changed', 'card_changed: this confirmation card already names another operation; '
                              'nothing ran again.')
            self._mark_card_spent_locked(requests, now, op, commit=commit)
            return op, False
        op = self.store._create_locked(proposal)
        self._mark_card_spent_locked(requests, now, op, commit=commit)
        return op, True

    def admit_card(self, ident, *, ship_args=None, binding=None, sender=None, peer=None, flow=None):
        """Admit the operation of one confirm card after j3w1's tap (OS status); returns the operation id
        (or the full admission reply dict when called with `ship_args` for a post-merge release-ship card).

        The ONLY place an `owner-card` initiator or source is made. Ordinary confirm cards enter through
        om_owner_requests.Service.deliver (with `ship_args=None`); a release-ship card (`dev.release.install`)
        refuses tap-time delivery and enters only with explicit post-merge `ship_args={'sha': <merged SHA>}`
        from a verified Director caller. Every authority fact is read again here from root's own records:
          - the stored row is j3w1's authentic owner-card Approve (or Ship it) of this epoch, within its tap
            window, unused, bound to the current owner account;
          - its sealed decision still validates against today's confirmation list and capability table, so a
            list or row changed by a release admits nothing;
          - a lead's settlement is still its own repository's, and still an ordinary unknown outcome.
        Planning and the settlement preview can wait, so the approval is read once more, with the store lock
        held, at the write that consumes it (card_guard): the operation's creation, which pins the card's epoch,
        or the settlement write. For commit-bound ship cards, the card spend marker (`confirm_operation` and
        `confirm_commit`) is written atomically under Store.lock with operation creation before `om-govr-…` runs.
        A Refusal means this call ran nothing and the card is spent. Single use: an operation already recorded
        for this card is returned as it stands, never admitted again; that covers a crash between admission and
        the row's own outcome write. An untouched switch left in `requested` or `planned` is settled as failed
        and returned for readback, even after the tap expires. Resuming it could start a switch whose expiry
        verdict was lost before a clock rollback. An exact retry of a stored ship install always returns its
        recorded state without mutating a live creator or starting a second effect. Other untouched operations
        take the ordinary transition and start under the same checks, with Admin._start's reservation claiming a
        start once. Anything else raised is not an answer: the caller retries, within the 15 minutes."""
        import om_decisions as decisions
        from om_owner_requests import Requests, Refused as RequestRefused
        changed = Refusal('card_changed', 'card_changed: the operation or the card list changed since this card; '
                                          'nothing ran.')
        requests = Requests(self.store, clock=self.wall)

        def unstarted(op):
            return (op is not None and op['state'] in ('requested', 'planned')
                    and not op.get('reserved') and not op.get('waiting_on') and not op.get('steps'))

        if ship_args is not None:
            if binding is not None and (binding.get('role') != 'director'
                                        or (binding.get('target') or {}).get('project') != 'os'):
                raise Refusal('director_scope_refused', 'Only the registered Director can request a ship release install.')
            if (not isinstance(ship_args, dict) or set(ship_args) != {'sha'}
                    or not isinstance(ship_args.get('sha'), str)
                    or decisions._SHA.fullmatch(ship_args['sha']) is None):
                raise Refusal('ship_args', 'A ship release install requires only the exact merged 40-hex commit sha; '
                              'implicit latest main and check overrides are refused.')
            try:
                row = requests.get(ident)
            except (FileNotFoundError, OSError, RequestRefused, st.StoreError):
                raise Refusal('card_changed', 'card_changed: the release ship card is not valid for this install; '
                              'nothing ran.') from None
            if not decisions.is_ship_confirm(row):
                raise Refusal('card_changed', 'card_changed: this is not a sealed release-ship confirmation card; '
                              'nothing ran.')
            value = row['decision']
            proposer = value.get('proposer') if isinstance(value, dict) else None
            if not isinstance(proposer, dict) or proposer.get('role') != 'director' or proposer.get('project') != 'os':
                raise changed
            ship_args_copy = dict(ship_args)

            def before_lock():
                if binding is not None:
                    import om_admin_callers as callers
                    try:
                        callers._native_check(self, binding, flow=flow, sender=sender, peer=peer)
                    except RequestRefused as error:
                        raise Refusal('caller_binding', str(error)) from None
                if peer is not None:
                    peer.check()

            def lock_guard():
                if binding is not None:
                    import om_admin_callers as callers
                    try:
                        if callers.recipient_binding(self, binding['target'], locked=True, flow=flow) != binding:
                            raise Refusal('caller_binding', 'The Director caller identity changed during preparation; nothing ran.')
                    except RequestRefused as error:
                        raise Refusal('caller_binding', str(error)) from None
                if peer is not None:
                    peer.check()

            def spent_reply(*, expected_card=None, ship_binding=None, verify_native=False, reoffered_source=None):
                return self._spent_ship_reply(
                    requests, ident, decisions.SHIP_CAPABILITY, ship_args_copy, ship_args_copy['sha'],
                    expected_card=expected_card, ship_binding=ship_binding,
                    before_lock=before_lock if verify_native else None, lock_guard=lock_guard,
                    reoffered_source=reoffered_source)

            initial_spent = spent_reply()
            if initial_spent is not None:
                return initial_spent

            try:
                self.refresh_policy()
                cap = caps.get(decisions.SHIP_CAPABILITY)
                self._gate(cap)
                refusal = decisions.ship_confirm_refusal(row, self.state(), self.wall())
                if refusal is not None:
                    raise Refusal(refusal.split(':', 1)[0], refusal)
                if not self.ready() or self.store.foreign() or str(row['card'].get('owner')) != str(owner_telegram_id()):
                    raise changed
                try:
                    decisions.validate(value)
                except RequestRefused:
                    raise changed from None
                if row.get('question') != decisions.render(value, task=row['thread'].get('task'), issue=row['thread'].get('issue')):
                    raise changed
            except Refusal:
                fallback = spent_reply(expected_card=row, verify_native=True)
                if fallback is not None:
                    return fallback
                raise
            ship_binding = {'id': row['id'], **value['binding'],
                            'answered_at': row['answered_at'], 'answer_date': row['answer_source']['date']}
            source = {'kind': 'owner-card', 'id': row['id'], 'update_id': row['answer_source']['update_id'],
                      'message_id': row['card']['message_id'], 'run': proposer['run']}
            try:
                reply = self._admit(
                    cap, ship_args_copy, {'kind': 'owner-card', 'peer': 'owner', 'unit': None, 'scope': None},
                    source, 'card:' + row['id'], card=row, ship_binding=ship_binding,
                    card_commit=ship_args_copy['sha'], card_before_lock=before_lock, card_lock_guard=lock_guard,
                    card_spent_fallback=lambda *, reoffered_source=None: spent_reply(
                        expected_card=row, ship_binding=ship_binding, verify_native=True,
                        reoffered_source=reoffered_source))
            except RequestRefused as error:
                if type(error) is RequestRefused:
                    raise Refusal('refused', str(error)) from None
                raise
            if not reply.get('duplicate'):
                try:
                    self.relay({'v': 1, 'op': 'owner.requests.refresh'})
                except (OSError, ValueError):
                    pass
            return reply

        row = requests.get(ident)
        if decisions.is_ship_confirm(row):
            raise Refusal('card_changed', 'card_changed: a release ship card grants no effect on tap; request '
                          'dev.release.install after merge with the exact merged SHA.')
        recorded = self.card_operation(row)

        if recorded is not None and not unstarted(recorded):
            return self._card_result_owed(recorded['id'], row)   # what already happened for this card; nothing new runs
        self.refresh_policy()
        recovering_word = unstarted(recorded) and decisions.is_word_confirm(row)
        recovering_recover = unstarted(recorded) and decisions.is_recover_confirm(row)
        refusal = decisions.confirm_refusal(row, self.state(), self.wall(),
                                            recovering=recorded['id'] if (recovering_word or recovering_recover) else None)
        if refusal is not None and not (refusal.startswith('card_stale:') and unstarted(recorded)
                                        and recorded['capability'] == row['decision']['capability'] == 'dev.roles.switch'):
            raise Refusal(refusal.split(':', 1)[0], refusal)
        if not self.ready() or self.store.foreign() or str(row['card'].get('owner')) != str(owner_telegram_id()):
            raise changed
        value = row['decision']
        try:
            decisions.validate(value)
            cap = caps.get(value['capability'])
            args = cap.validate(copy.deepcopy(value['args']), self.ctx)
        except (RequestRefused, caps.Invalid):
            raise changed from None
        if args != value['args'] or not cap.implemented:
            raise changed
        proposer = value['proposer']
        if cap.id == 'github.labels.delete':
            self.github_label_card_scope(args)
        try:
            self._gate(cap)
        except Refusal as error:
            if refusal is None or error.code != 'stopped':
                raise
            # Recovery only settles the exact untouched operation. Its locked check reads Stop again.
        if cap.id == 'admin.resolve':
            # Family A: no operation is created; the settlement record itself is the single use.
            preview, binding = self.card_settlement(args)
            if binding != value['binding'] or (proposer['role'] == 'lead'
                                               and operation_project(self.store.read(args['op'])) != proposer['project']):
                raise changed
            result = self.resolve(args['op'], args['outcome'], {'kind': 'owner-card', 'peer': 'owner', 'session': row['id']},
                                  args['evidence'], expected=preview['reason']['binding'],
                                  guard=lambda: self.card_guard(row))
            if self.card_operation(row) is None:
                if result['reason']['code'] == 'settlement_busy':
                    # Nothing was recorded and nothing changed: no answer yet, so the tap is kept and tried again.
                    raise st.LockBusy(errno.EAGAIN, 'the settlement store is busy; the approval is tried again')
                raise Refusal('card_changed', 'card_changed: the settlement was refused ('
                              + str(result['reason']['code']) + '); nothing was recorded.')
            return args['op']
        if unstarted(recorded):
            if recovering_word:
                with self.store.lock():
                    self.card_guard(row, recovering=recorded['id'])
                    current = requests._read(ident)
                    self._mark_card_spent_locked(requests, current, recorded)
                    if recorded.get('drain_card'):
                        self._effect_drain_card(recorded, cap, locked=True)
                    else:
                        self._effect_replace_card(recorded, cap, locked=True)
            elif recovering_recover and cap.id != 'dev.roles.switch':
                with self.store.lock():
                    self.card_guard(row, recovering=recorded['id'])
                    current = requests._read(ident)
                    self._mark_card_spent_locked(requests, current, recorded)
                    if cap.id == 'dev.reboot':
                        self._effect_recover_card(recorded, cap, locked=True)
            if cap.id == 'dev.roles.switch':
                locked_refusal = None

                def settle_switch(o):
                    nonlocal locked_refusal
                    if not unstarted(o):
                        return
                    if (o['capability'] != cap.id or o['args'] != args or o['epoch'] != row['epoch']
                            or (o.get('source') or {}).get('id') != ident
                            or o.get('switch_card_targets') != value['binding']):
                        raise changed
                    if refusal is not None:
                        current = Requests(self.store, clock=self.wall)._read(ident)
                        disposition = current['delivery'].get('invalidated') or current['state']
                        if self.state()['mode'] == 'stopped':
                            locked_refusal = Refusal('stopped', 'administration stopped before the switch began; nothing ran.')
                        elif disposition in ('closed', 'superseded'):
                            reason = 'withdrawn' if disposition == 'closed' else 'replaced'
                            locked_refusal = Refusal('card_changed', 'card_changed: the confirmation card was '
                                                     + reason + '; nothing ran.')
                        verdict = str(locked_refusal) if locked_refusal else refusal
                        if locked_refusal is not None:
                            code, fail_msg = locked_refusal.code, str(locked_refusal)
                        else:
                            match = st._FAILURE_CODE_PREFIX.match(str(refusal or '').strip())
                            if match:
                                code, fail_msg = match.group(1), match.group(2)
                            else:
                                code, fail_msg = 'switch_refused', str(refusal or '').strip() or 'switch refused'
                    else:
                        verdict = 'not started: admission stopped before the switch began. Ask again with a new card.'
                        code, fail_msg = 'switch_not_started', verdict
                        try:
                            self.card_guard(row)
                        except Refusal as error:
                            verdict = str(error)
                            code, fail_msg = error.code, verdict
                    o.update(state='failed')
                    st.record_failure(o, code, fail_msg, verdict=verdict)

                recorded = self.store.update(recorded['id'], settle_switch)
                if locked_refusal is not None:
                    # The operation is already failed. The card shows the refusal instead of an admission.
                    raise locked_refusal
                return self._card_result_owed(recorded['id'], row)
            # _admit's own tail for other cards: requested -> planned, the notice, the start.
            if recorded['state'] == 'requested':
                recorded = self.store.update(recorded['id'], lambda o: o.update(state='planned')
                                             if o['state'] == 'requested' and not o.get('cancel') else None)
            if 'notice' not in recorded:
                recorded = self._notice(recorded, cap)
            if (cap.id == 'dev.reboot'
                    or (cap.id == 'dev.orca.maintain' and args.get('action') in ('restart', 'update'))
                    or (cap.id == 'dev.system.maintain' and args.get('reboot') is True)):
                import om_orca_maintenance as om
                with contextlib.suppress(OSError, ValueError, st.StoreError):
                    existing_rp = self.store.state().get('restart_progress')
                    if not (isinstance(existing_rp, dict) and existing_rp.get('op') == recorded['id']):
                        action_kind = ('reboot' if cap.id == 'dev.reboot'
                                       else 'system' if cap.id == 'dev.system.maintain'
                                       else 'update' if args.get('action') == 'update'
                                       else 'restart')
                        flow_native = getattr(getattr(self, '_caller_flow', None), 'native', None)
                        rec_drain = (recorded.get('drain_card') or {}).get('binding')
                        om.record_restart_progress(
                            self.store,
                            message_id=(row.get('card') or {}).get('message_id'),
                            action=action_kind,
                            started_at=self.wall(),
                            pre_stop_seats=om.pre_stop_seat_labels(
                                self.store, drain_binding=rec_drain, native=flow_native,
                            ),
                            op_id=recorded['id'],
                        )
            self._start(recorded, cap)
            return self._card_result_owed(recorded['id'], row)
        drain_binding = None
        replace_binding = None
        if decisions.is_drain_operation(cap.id, args):
            import om_orca_maintenance as om
            try:
                census = om.drain_census(store=self.store)
            except om.DrainCensusError as error:
                raise Refusal('card_changed', 'card_changed: Orca live sessions could not be verified ('
                              + str(error)[:180] + '); nothing ran. Ask for a new card.') from None
            if om.drain_census_mismatch(value['binding'], census) is not None:
                raise Refusal('card_changed', 'card_changed: live Orca sessions changed since the drain card was '
                              'issued; nothing ran. Ask for a new card.')
            drain_binding = value['binding']
        elif cap.id == 'dev.config.replace':
            import om_release
            try:
                plan_data = om_release.replace_plan_data('dev')
            except ValueError as error:
                raise Refusal('card_changed', 'card_changed: hand-edited managed files could not be verified ('
                              + str(error)[:180] + '); nothing ran. Ask for a new card.') from None
            if (plan_data['diff_sha256'] != value['binding']['diff_sha256']
                    or plan_data['entries'] != value['binding']['entries']
                    or plan_data['live_effects'] != value['binding']['live_effects']
                    or plan_data['installed_commit'] != value['binding']['installed_commit']):
                raise Refusal('card_changed', 'card_changed: hand-edited managed files changed since the REPLACE '
                              'card was issued; nothing ran. Ask for a new card.')
            replace_binding = value['binding']
        recover_reboot_guard = (cap.id == 'dev.reboot' and decisions.is_recover_confirm(row))
        source = {'kind': 'owner-card', 'id': row['id'], 'update_id': row['answer_source']['update_id'],
                  'message_id': row['card']['message_id'],
                  **({'run': proposer['run']} if proposer.get('role') != decisions.RECOVER_PROPOSER else {})}
        before_start = None
        if (cap.id == 'dev.reboot'
                or (cap.id == 'dev.orca.maintain' and args.get('action') in ('restart', 'update'))
                or (cap.id == 'dev.system.maintain' and args.get('reboot') is True)):
            import om_orca_maintenance as om
            action_kind = ('reboot' if cap.id == 'dev.reboot'
                           else 'system' if cap.id == 'dev.system.maintain'
                           else 'update' if args.get('action') == 'update'
                           else 'restart')

            def before_start(admitted_op):
                with contextlib.suppress(OSError, ValueError, st.StoreError):
                    flow_native = getattr(getattr(self, '_caller_flow', None), 'native', None)
                    om.record_restart_progress(
                        self.store,
                        message_id=(row.get('card') or {}).get('message_id'),
                        action=action_kind,
                        started_at=self.wall(),
                        pre_stop_seats=om.pre_stop_seat_labels(
                            self.store, drain_binding=drain_binding, native=flow_native,
                        ),
                        op_id=admitted_op['id'],
                    )
        try:
            reply = self._admit(cap, args, {'kind': 'owner-card', 'peer': 'owner', 'unit': None, 'scope': None},
                                source, 'card:' + row['id'], card=row,
                                drain_binding=drain_binding, replace_binding=replace_binding,
                                recover_reboot_guard=recover_reboot_guard, before_start=before_start)
            return self._card_result_owed(reply['op']['id'], row)
        except RequestRefused as error:
            if type(error) is RequestRefused:
                raise Refusal('refused', str(error)) from None      # a family's own definite refusal: nothing ran
            raise

    def _card_result_owed(self, op_id, row):
        """Watch (#403) mails the asking Run (source.run) when a card's operation ends. The `watch` key follows the
        contract in om_admin_callers.operation_internal: written only while it is absent and the operation has not
        ended, so an admission cut off before this line is marked by its retry and a marked or mailed operation is
        never rewritten. Only this card's own operation is ever marked."""
        op = self.store.read(op_id)
        if ('watch' not in op and op['state'] not in st.TERMINAL
                and (op.get('source') or {}).get('kind') == 'owner-card' and op['source'].get('id') == row['id']
                and op['source'].get('run')):
            self.store.update(op_id, lambda o: o.setdefault('watch', True) if o['state'] not in st.TERMINAL else None)
        return op_id

    def admit_ship_card(self, ident, args, *, binding=None, sender=None, peer=None, flow=None) -> dict:
        """Delegate post-merge dev.release.install ship-card admission to the single owner-card boundary."""
        return self.admit_card(ident, ship_args=args, binding=binding, sender=sender, peer=peer, flow=flow)

    def input_deliver(self, req, fds, peer=None) -> dict:
        """The owner's protected input (a password reply) from the relay, as a sealed memory file this process
        never reads: checked against the operation waiting for it, then handed to that operation's root step on
        its stdin. The answer says whether it was used, never what it was."""
        def unused(code, message):
            return {'ok': False, 'used': False, 'error': code, 'message': message}
        try:
            c.checked_keys(req, {'v', 'op', 'request_id', 'update_id', 'prompt_message_id'})
        except ValueError:
            return unused('request', 'The answer did not come as OS sends it.')
        if len(fds) != 1:
            return unused('request', 'The answer must come as one sealed file.')
        op_id = req['request_id']
        if not isinstance(op_id, str) or not st.OP_ID.fullmatch(op_id) or type(req['update_id']) is not int:
            return unused('request', 'The answer names no operation.')
        try:
            op = self.store.read(op_id)
        except (OSError, ValueError, st.StoreError):
            return unused('op', 'OS has no such request.')
        inp = op.get('input') or {}
        if op.get('capability') not in INPUT_ROWS or op['state'] != 'running' or inp.get('state') != 'waiting' \
                or any(not step.get('kind') for step in op.get('steps') or ()):
            return unused('state', 'That request is no longer waiting for an answer.')
        if inp.get('prompt') != req['prompt_message_id']:
            return unused('prompt', 'That reply answers another message.')
        if self.wall() > (inp.get('expires_at') or 0):
            return unused('expired', 'That request had expired.')
        try:
            info = os.fstat(fds[0])
            seals = fcntl.fcntl(fds[0], fcntl.F_GET_SEALS)
        except (OSError, AttributeError):
            info, seals = None, 0
        import om_vault_api
        input_limit = om_vault_api.MAX_VALUE if op['capability'] == 'secrets.input' else MAX_INPUT_BYTES
        needed = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW
        if info is None or not stat.S_ISREG(info.st_mode) or seals & needed != needed \
                or not 0 < info.st_size <= input_limit:
            return unused('file', 'The answer is empty, exceeds this operation\'s input limit, or '
                                  'not a sealed file.')
        cap = caps.get(op['capability'])
        try:
            self.effect_binding(op, cap, replan=True)
        except Refusal as e:
            return unused(e.code, str(e)[:300])

        def claim(o):
            self._control_state()
            if (o.get('input') or {}).get('state') != 'waiting' or any(
                    not step.get('kind') for step in o.get('steps') or ()):
                raise st.StoreError('already answered')
            o['input'].update(state='received', update_id=req['update_id'])
        try:
            op = self.store.update(op_id, claim)
        except Refusal as refusal:
            return unused(refusal.code, str(refusal)[:300])
        except st.StoreError:
            return unused('state', 'That request already has its answer.')
        if peer is not None:
            peer.check()
        reply = self.launch_step(op, cap, stdin_fd=fds[0])
        op = self.store.read(op_id)
        verdict = str(op.get('verdict') or (reply.get('result') or {}).get('verdict') or '')[:300]
        outcome = {'succeeded': 'saved', 'failed': 'refused'}.get(op['state'], 'unknown')
        return {'ok': True, 'used': True, 'outcome': outcome, 'message': verdict, 'op': op_id}

    def command(self, req) -> str:
        """The owner's /os_* commands on Telegram: a model-free stop and resume, and the status."""
        c.checked_keys(req, {'v', 'op', 'update_id', 'from_id', 'chat_id', 'message_id', 'command', 'received_at'},
                       {'operation_id'})
        owner = owner_telegram_id()
        if not owner or str(req['from_id']) != owner or str(req['chat_id']) != owner:
            raise Refusal('caller', 'Commands come from the owner\'s direct messages only.')
        from om_telegram_relay import telegram_card
        command = req['command']
        if command == 'os_stop':
            out = self.stop('telegram-owner', '/os_stop')
            left = out.get('left_running') or []
            lines = ['Nothing new starts; running work stops at its next safe point.']
            if left:
                lines.append('Left running while a package transaction finishes: ' + esc(', '.join(left), 200) + '.')
            lines.append('From your SSH session, run ' + OWNER_HINT + ' resume apply.')
            return telegram_card('blocked', heading='Administration stopped', lines=lines)
        if command in ('om_resume', 'ce_resume', 'os_resume'):
            out = self.resume('telegram-owner', '/' + command)
            return (telegram_card('done', heading='Administration resumed') if out.get('changed') else
                    telegram_card('done', heading='Administration running',
                                  lines=('OS administration was not stopped; nothing changed.',)))
        if command == 'os_status':
            selected = req.get('operation_id')
            if selected is not None and (not isinstance(selected, str) or not st.OP_ID.fullmatch(selected)):
                raise Refusal('request', 'Invalid operation identity.')
            operations = self.store.list()
            if selected is not None:
                operations = [op for op in operations if op['id'] == selected]
                if not operations:
                    return telegram_card('info', heading='OS status',
                                         lines=('No readable operation ' + esc(selected) + '.',))
            return status_html(self.state(), operations, runtime=hermes_runtime(runner=self.runner),
                               paused=paused_agents())
        raise Refusal('request', 'Unknown command.')

    # ---- /os_recover: model-free owner recovery card (#684) ----

    RECOVER_CARD_RETENTION = 86400
    RECOVER_CARD_MAX_RETAINED = 64

    def _recover_dir(self, *, create=True) -> pathlib.Path:
        root = self.store.root / 'recover-cards'
        if create:
            root.mkdir(mode=0o700, exist_ok=True)
        try:
            info = root.lstat()
        except FileNotFoundError:
            return root
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise Refusal('store', 'The recovery card directory must belong to the service and be private.')
        return root

    def _recover_path(self, ident: str) -> pathlib.Path:
        if not isinstance(ident, str) or re.fullmatch(r'rec-[0-9a-f]{24}', ident) is None:
            raise Refusal('request', 'Unknown recovery card identifier.')
        return self._recover_dir(create=False) / (ident + '.json')

    @staticmethod
    def _recover_card_time(row: dict) -> float | None:
        import math
        times = [t for t in (row.get('expires_at'), row.get('created_at'), row.get('sent_at'))
                 if type(t) in (int, float) and math.isfinite(t)]
        return max(times) if times else None

    def _recover_entries_locked(self) -> list[tuple[pathlib.Path, dict]]:
        root = self._recover_dir(create=False)
        if not root.is_dir():
            return []
        entries = []
        for path in sorted(root.glob('rec-*.json')):
            try:
                row = st.read_json(path, strict=True)
                if isinstance(row, dict) and isinstance(row.get('id'), str):
                    entries.append((path, row))
            except (OSError, ValueError, st.StoreError):
                continue
        return entries

    def _recover_rows_locked(self) -> list[dict]:
        return [row for _, row in self._recover_entries_locked()]

    def _find_recover_by_nonce_locked(self, nonce: str) -> dict | None:
        root = self._recover_dir(create=False)
        if not root.is_dir():
            return None
        for path in sorted(root.glob('rec-*.json')):
            try:
                row = st.read_json(path, strict=True)
            except (OSError, ValueError, st.StoreError):
                continue
            if (isinstance(row, dict) and isinstance(row.get('id'), str)
                    and secrets.compare_digest(str(row.get('nonce', '')), nonce)):
                return row
        return None

    def _prune_recover_cards_locked(self, now: float, *, entries=None) -> list[str]:
        """Prune non-open recovery cards older than RECOVER_CARD_RETENTION or beyond RECOVER_CARD_MAX_RETAINED.

        Preserves every open/in-flight card and any record whose timestamp cannot be read.
        """
        entries = self._recover_entries_locked() if entries is None else list(entries)
        cutoff = now - self.RECOVER_CARD_RETENTION
        removed, retained_closed = [], []
        for path, row in entries:
            if row.get('state') == 'open':
                continue
            ts = self._recover_card_time(row)
            if ts is None:
                continue
            if ts <= cutoff:
                try:
                    path.unlink(missing_ok=True)
                    removed.append(row['id'])
                except OSError:
                    pass
            else:
                retained_closed.append((ts, path, row))
        if len(retained_closed) > self.RECOVER_CARD_MAX_RETAINED:
            retained_closed.sort(key=lambda item: item[0], reverse=True)
            for _ts, path, row in retained_closed[self.RECOVER_CARD_MAX_RETAINED:]:
                try:
                    path.unlink(missing_ok=True)
                    removed.append(row['id'])
                except OSError:
                    pass
        return removed

    def _recover_seat_report(self) -> dict:
        import om_seat_report
        try:
            return om_seat_report.build_report(store=self.store)
        except Exception as error:
            return {
                'schema': om_seat_report.SCHEMA,
                'read_only': True,
                'ok': False,
                'complete': False,
                'runtime': None,
                'counts': {s: 0 for s in om_seat_report.STATUSES},
                'sources': {'report': {'ok': False, 'code': 'unavailable', 'detail': type(error).__name__}},
                'seats': [],
            }

    def recover_open(self, req, peer=None) -> dict:
        """Open ONE model-free /os_recover card with the read-only seat report first and fixed actions."""
        import om_decisions as decisions
        c.checked_keys(req, {'v', 'op', 'update_id', 'from_id', 'chat_id', 'message_id', 'received_at'})
        if req.get('v') != 1:
            raise Refusal('request', 'Unsupported recovery request version.')
        owner = owner_telegram_id()
        if not owner or str(req['from_id']) != owner or str(req['chat_id']) != owner:
            raise Refusal('caller', '/os_recover is accepted only from the owner\'s private Telegram account.')
        if (type(req['update_id']) is not int or req['update_id'] <= 0
                or type(req['message_id']) is not int or req['message_id'] <= 0):
            raise Refusal('request', 'Malformed Telegram command identity.')
        if not self.ready() or self.store.foreign():
            raise Refusal('setup', 'OS administration is not ready on this host.')
        seat_report = self._recover_seat_report()
        if peer is not None:
            peer.check()
        state = self.state()
        if state.get('mode') != 'normal':
            return {'ok': True, 'reply_html': recover_card_html(seat_report, stopped=True), 'card': None}
        now = self.wall()
        with self.store.lock():
            state = self.store.state()
            if state.get('mode') != 'normal':
                return {'ok': True, 'reply_html': recover_card_html(seat_report, stopped=True), 'card': None}
            epoch = state['epoch']
            root = self._recover_dir(create=True)
            entries = self._recover_entries_locked()
            existing = next((r for _, r in entries if r.get('epoch') == epoch
                             and r.get('command_update_id') == req['update_id']
                             and r.get('state') == 'open'), None)
            if existing is not None:
                self._prune_recover_cards_locked(now, entries=entries)
                rec = existing
            else:
                for path, old in entries:
                    if old.get('state') == 'open':
                        old['state'] = 'superseded'
                        st.write_atomic(path, st.canonical(old))
                self._prune_recover_cards_locked(now, entries=entries)
                ident = 'rec-' + hashlib.sha256(
                    f'{epoch}:{req["update_id"]}:{req["message_id"]}:{secrets.token_hex(8)}'.encode()
                ).hexdigest()[:24]
                rec = {
                    'schema': 1,
                    'id': ident,
                    'nonce': secrets.token_hex(11),
                    'state': 'open',
                    'epoch': epoch,
                    'owner': int(owner),
                    'chat': int(owner),
                    'command_update_id': req['update_id'],
                    'command_message_id': req['message_id'],
                    'created_at': now,
                    'expires_at': now + decisions.CONFIRM_TAP_SECONDS,
                    'status': 'unsent',
                    'message_id': None,
                    'message_date': None,
                    'sent_at': None,
                    'seat_report_complete': bool(seat_report.get('complete')),
                    'taps': {},
                }
                st.write_atomic(root / (ident + '.json'), st.canonical(rec))
        reply_html = recover_card_html(seat_report, stopped=False,
                                       created_at=rec['created_at'], expires_at=rec['expires_at'])
        return {'ok': True, 'reply_html': reply_html,
                'card': {'id': rec['id'], 'nonce': rec['nonce'], 'expires_at': rec['expires_at']}}

    def recover_bind(self, req, peer=None) -> dict:
        """Record the Telegram send receipt of one /os_recover card."""
        c.checked_keys(req, {'v', 'op', 'id', 'nonce', 'status'}, {'message_id', 'message_date', 'owner'})
        if req.get('v') != 1 or req['status'] not in ('sent', 'refused', 'unknown'):
            raise Refusal('request', 'Malformed recovery card bind request.')
        owner = owner_telegram_id()
        if not owner or (req.get('owner') is not None and str(req['owner']) != owner):
            raise Refusal('caller', 'Wrong owner for recovery card.')
        if 'message_id' in req and (type(req['message_id']) is not int or req['message_id'] <= 0):
            raise Refusal('request', 'Invalid Telegram message id.')
        if 'message_date' in req and (type(req['message_date']) is not int or req['message_date'] <= 0):
            raise Refusal('request', 'Invalid Telegram message date.')
        path = self._recover_path(req['id'])
        with self.store.lock():
            try:
                rec = st.read_json(path, strict=True)
            except (FileNotFoundError, OSError, ValueError, st.StoreError):
                raise Refusal('card_changed', 'Recovery card not found.') from None
            if not isinstance(rec, dict) or not secrets.compare_digest(str(rec.get('nonce', '')), str(req['nonce'])):
                raise Refusal('card_changed', 'Recovery card nonce does not match.')
            if req['status'] == 'sent':
                mid = req.get('message_id')
                if mid is None or (rec.get('message_id') is not None and rec['message_id'] != mid):
                    raise Refusal('card_changed', 'Recovery card message binding mismatch.')
                rec['message_id'] = mid
                rec['sent_at'] = rec.get('sent_at') or self.wall()
                if 'message_date' in req:
                    prev = rec.get('message_date')
                    rec['message_date'] = min(prev, req['message_date']) if type(prev) is int else req['message_date']
            rec['status'] = req['status']
            st.write_atomic(path, st.canonical(rec))
        return {'ok': True, 'card': {'id': rec['id'], 'status': rec['status'], 'message_id': rec.get('message_id')}}

    def recover_propose(self, req, peer=None) -> dict:
        """Handle one verified owner button tap on /os_recover by proposing the existing CONFIRM card."""
        import om_decisions as decisions
        from om_owner_requests import Requests, Refused as RequestRefused
        c.checked_keys(req, {'v', 'op', 'nonce', 'action', 'owner', 'chat', 'message_id', 'card_date',
                             'update_id', 'observed_at'})
        if req.get('v') != 1:
            raise Refusal('request', 'Unsupported recovery request version.')
        action = req['action']
        if action not in decisions.RECOVER_ACTIONS:
            raise Refusal('request', 'Unknown recovery action.')
        owner = owner_telegram_id()
        if not owner or str(req['owner']) != owner or str(req['chat']) != owner:
            raise Refusal('caller', 'Recovery actions come from the owner\'s private Telegram account only.')
        if (not isinstance(req['nonce'], str) or re.fullmatch(r'[0-9a-f]{22}', req['nonce']) is None
                or any(type(req[k]) is not int or req[k] <= 0
                       for k in ('message_id', 'card_date', 'update_id', 'observed_at'))):
            raise Refusal('request', 'Malformed recovery callback payload.')
        if not self.ready() or self.store.foreign():
            raise Refusal('setup', 'OS administration is not ready on this host.')
        state = self.state()
        if state.get('mode') != 'normal':
            raise Refusal('stopped', 'Administration is stopped; resume before running recovery actions.')
        epoch = state['epoch']

        def check_rec_locked(current):
            now = self.wall()
            st_now = self.store.state()
            if st_now.get('mode') != 'normal' or st_now.get('epoch') != epoch:
                raise Refusal('stopped', 'Administration changed; run /os_recover again.')
            if current.get('state') != 'open' or current.get('epoch') != epoch or current.get('owner') != req['owner']:
                raise Refusal('card_changed', 'This /os_recover card is no longer open; run /os_recover again.')
            if current.get('message_id') != req['message_id']:
                raise Refusal('card_changed', 'This /os_recover card does not match the recorded message.')
            times = [t for t in (current.get('created_at'), current.get('sent_at'),
                                 current.get('message_date'), req['card_date']) if type(t) in (int, float)]
            if (not times or now >= current['expires_at']
                    or not (0 <= now - min(times) <= decisions.CONFIRM_TAP_SECONDS)
                    or not (0 <= now - req['observed_at'] <= decisions.CONFIRM_TAP_SECONDS)):
                current['state'] = 'expired'
                st.write_atomic(self._recover_path(current['id']), st.canonical(current))
                raise Refusal('card_stale', 'This /os_recover card expired (15-minute limit); run /os_recover again.')

        with self.store.lock():
            rec = self._find_recover_by_nonce_locked(req['nonce'])
            if rec is None:
                raise Refusal('card_changed', 'This /os_recover card is not recognized; run /os_recover again.')
            if (rec.get('state') == 'open' and rec.get('epoch') == epoch and rec.get('owner') == req['owner']
                    and rec.get('message_id') is None and rec.get('status') in ('unsent', 'unknown')):
                rec['message_id'] = req['message_id']
                rec['status'] = 'sent'
                rec['sent_at'] = rec.get('sent_at') or self.wall()
                rec['message_date'] = req['card_date']
                st.write_atomic(self._recover_path(rec['id']), st.canonical(rec))
            check_rec_locked(rec)
            tap_key = str(req['update_id'])
            prior = (rec.get('taps') or {}).get(tap_key)
            if prior is not None:
                if prior.get('action') == action and isinstance(prior.get('card'), str):
                    return {'ok': True, 'card': prior['card'], 'action': action, 'duplicate': True}
                raise Refusal('card_changed', 'That recovery tap already belongs to another action.')
            rec_id = rec['id']

        specs = {
            'director': ('dev.roles.switch', {'targets': [{'role': 'director', 'action': 'bring-back'}]},
                         'Owner requested Director bring-back via /os_recover.'),
            'restart_idle': ('dev.orca.maintain', {'action': 'restart'},
                             'Owner requested idle Orca restart via /os_recover.'),
            'drain_restart': ('dev.orca.maintain', {'action': 'restart', 'drain': True},
                              'Owner requested drained Orca restart via /os_recover.'),
            'reboot': ('dev.reboot', {}, 'Owner requested host reboot via /os_recover.'),
        }
        cap_id, raw_args, reason = specs[action]
        self.refresh_policy()
        cap = caps.get(cap_id)
        args = cap.validate(copy.deepcopy(raw_args), self.ctx)
        listed = decisions.confirm_row(cap.id, args)
        if listed is None or listed[1] is None or not cap.implemented:
            raise Refusal('card_not_listed', 'This recovery operation is not on the confirmation list.')
        self._gate(cap)

        settled = None
        if action == 'director':
            from om_roles_thin import switch_card_targets
            plan = self.plan(cap, args)
            sealed_plan = plan_digest(plan)
            with self.store.lock():
                settled = switch_card_targets(self.store, args)
            if settled is None:
                raise Refusal('card_plan', 'The Director has no saved role record to bring back.')
        elif action == 'restart_idle':
            plan = self.plan(cap, args)
            sealed_plan = plan_digest(plan)
        elif action == 'drain_restart':
            import om_orca_maintenance as om
            try:
                settled = om.drain_card_binding(om.drain_census(store=self.store))
            except om.DrainCensusError as error:
                raise Refusal('drain_census_unreliable', str(error)[:240]) from None
            if settled['down']:
                raise Refusal('drain_census_unreliable', 'Orca is down. A DRAINED card requires a live invocation.')
            plan = self.plan(cap, args, drain_binding=settled)
            sealed_plan = plan_digest(plan)
        else:
            plan = self.plan(cap, args, recover_reboot_guard=True)
            sealed_plan = plan_digest(plan)

        proposer = {
            'role': decisions.RECOVER_PROPOSER,
            'project': 'os',
            'run': 'ce-recover:' + rec_id,
            'terminal': 'telegram-relay',
            'worktree': 'none',
        }
        value = {
            'type': 'confirm',
            'capability': cap.id,
            'args': args,
            'effect': listed[1],
            'reason': reason,
            'proposer': proposer,
            'binding': settled,
            'plan_digest': sealed_plan,
        }
        try:
            decisions.validate(value)
        except RequestRefused as error:
            raise Refusal('card_plan', str(error)[:280]) from None

        requests = Requests(self.store, clock=self.wall)
        requests.expire()
        path = self._recover_path(rec_id)

        def still_valid():
            try:
                current_rec = st.read_json(path, strict=True)
            except (FileNotFoundError, OSError, ValueError, st.StoreError):
                raise RequestRefused('This /os_recover card is no longer available.') from None
            try:
                check_rec_locked(current_rec)
            except Refusal as error:
                raise RequestRefused(str(error)) from None
            if action == 'director':
                from om_roles_thin import switch_card_targets
                if switch_card_targets(self.store, args) != settled:
                    raise RequestRefused('The Director role binding changed while preparing the bring-back card.')
            if peer is not None:
                peer.check()

        try:
            row = requests.create(
                thread={'project': 'os', 'route': 'admin', 'task': 'Recovery'},
                source={'kind': 'relay', 'recover_card': rec_id,
                        'update_id': req['update_id'], 'message_id': req['message_id']},
                kind='decision', decision=value,
                reference='confirm:recover:' + action,
                revision=rec_id + ':' + str(req['update_id']),
                question='confirm', options=['Approve', 'Decline'],
                expires_in_s=decisions.CONFIRM_TAP_SECONDS, epoch=epoch,
                _before_write=still_valid,
            )
        except RequestRefused as error:
            raise Refusal('card_plan', str(error)[:280]) from None

        with self.store.lock():
            try:
                current_rec = st.read_json(path, strict=True)
                if isinstance(current_rec, dict):
                    taps = current_rec.setdefault('taps', {})
                    taps[str(req['update_id'])] = {'action': action, 'card': row['id']}
                    st.write_atomic(path, st.canonical(current_rec))
            except (OSError, ValueError, st.StoreError):
                pass
        return {'ok': True, 'card': row['id'], 'action': action, 'expires_at': row['expires_at']}

    # ---- views ----

    def view(self, op) -> dict:
        """What the requester sees: state, source and outcome; no plan internals beyond the digest."""
        source = op.get('source') or {}
        return {'id': op['id'], 'capability': op['capability'], 'class': op.get('class'), 'state': op['state'],
                'plan_digest': op.get('plan_digest', '')[:19], 'source': {k: source.get(k) for k in
                                                                          ('kind', 'update_id', 'repo', 'object', 'id')
                                                                          if source.get(k) is not None},
                'notice': (op.get('notice') or {}).get('text'), 'verdict': op.get('verdict'),
                'updated_at': op.get('updated_at'), 'waiting_on': op.get('waiting_on'),
                'status': plain_status(op), 'progress': op.get('progress'),
                **({'needs_check': op['needs_check']} if op.get('needs_check') else {}),
                **({'failure': failure} if (failure := st.op_failure(op)) else {}),
                **({'role_result': op['role_result']} if op.get('capability') in ('dev.roles.switch', 'dev.roles.park')
                   and 'role_result' in op else {}),
                **({'input': {k: op['input'].get(k) for k in ('state', 'prompt', 'expires_at')}}
                   if isinstance(op.get('input'), dict) else {})}


#: A change acts on a named older Telegram message for a day at most: a loop or a scheduled turn can
#: observe and report, never act again on an old instruction. Undelivered notices are retried as long.
SOURCE_MAX_AGE = 86400
#: Rows whose launcher waits up to a minute and hands Hermes the result itself.
WAITED_ROWS = frozenset({'owner.exec', 'owner.file.send'})
WAITED_S = 60
#: How completion notices name an operation, in the owner's words (other rows use their summary).
NOTICE_LABELS = {'dev.orca.maintain': 'Orca maintenance', 'dev.release.install': 'The OS release install',
                 'dev.system.maintain': 'Package maintenance',
                 'dev.config.replace': 'Managed file replacement',
                 'dev.hermes.restart': 'The Hermes restart', 'dev.hermes.configure': 'The Hermes setting change',
                 'owner.exec': 'Your command', 'owner.file.send': 'The file'}
ENDED_WORDS = {'succeeded': 'completed', 'failed': 'failed', 'unknown': 'ended with an unknown outcome (OS does not '
               'repeat it; Hermes checks the real state first)', 'safely-stopped': 'was stopped safely',
               'completed-after-cancel': 'completed before the cancel took effect', 'interrupted': 'was interrupted',
               'expired': 'expired', 'rejected': 'was refused'}


def operation_project(op):
    """The registered project one operation acts on, from its own recorded args; None when it names none."""
    args = op.get('args') or {}
    if isinstance(args.get('repo'), str):
        return args['repo'].removeprefix(c.OWNER + '/')
    return args.get('project') if isinstance(args.get('project'), str) else None


def needs_announcement(op, now=None) -> bool:
    """An ended operation whose notice was never sent, ended or first tried less than a day ago. Cheap
    enough for every monitor sweep; nothing here is sent."""
    import datetime
    if announcement(op) is None or announcement_key(op) in (op.get('announced') or {}):
        return False
    steps = [s for s in op.get('steps') or [] if s.get('settled_at')]
    start = op.get('announce_since') or (steps[-1]['settled_at'] if steps else op.get('updated_at'))
    try:
        age = ((now or c.iso_now()) - datetime.datetime.fromisoformat(start)).total_seconds()
    except (TypeError, ValueError):
        return False
    return age <= SOURCE_MAX_AGE


def announcement_key(op):
    return op.get('state')


def notice_state(reply):
    if isinstance(reply, dict) and reply.get('ok') is True:
        return 'delivered'
    return 'unknown' if reply is None or isinstance(reply, dict) and reply.get('sent', False) is None else 'open'


def notice_receipt(reply):
    if not isinstance(reply, dict):
        return None
    receipt = {'telegram_message': reply.get('message_id')} if reply.get('ok') is True else {}
    if ids := reply.get('message_ids'):
        receipt['telegram_messages'] = ids
    return receipt or None


def _announcement_time(op) -> str | None:
    """The short China time the operation reached its current state, only when its record proves it."""
    from om_report import when

    state = op['state']
    history = op.get('history') or []
    steps = op.get('steps') or []
    # A later readback or failed probe can settle without changing the operation's state.
    at = None
    if isinstance(history, list) and history:
        transition = history[-1]
        if isinstance(transition, dict) and transition.get('state') == state:
            at = transition.get('at')
    elif not history and isinstance(steps, list) and steps:
        step = steps[-1]
        if isinstance(step, dict) and not step.get('kind') and step.get('state') == state:
            at = step.get('settled_at')
    if isinstance(at, str) and 'T' in at:
        shown = when(at, short_china=True)
        if shown != 'unknown':
            return shown
    return None


def _announcement_outcome(state, ended, verdict) -> str:
    """The result line of a notice, every word of the verdict kept. The title already says Failed, so a
    failure's verdict reads as its reason instead of repeating the ending."""
    if state == 'failed' and verdict:
        return '<b>Why</b> ' + esc(verdict, None)
    return '<b>Result</b> ' + esc(ended[:1].upper() + ended[1:] + (': ' + str(verdict) if verdict else '.'), None)


def _announcement_card(op, status, name, line, *, sender):
    """The card style j3w1 approved in #635: the outcome as the title, the operation's readable name in
    **What** (it rarely fits a phone title), the result, and one small line with who tells and the proved
    change time. The released copy (`announcement(released=True)`) keeps its own shape, so a retry can match
    a receipt that copy left."""
    from om_telegram_relay import telegram_card

    shown = _announcement_time(op)
    footer = sender + (' · Changed ' + shown if shown else '')
    return telegram_card(status, lines=('<b>What</b> ' + esc(name, None), line, ''), footer=footer, legacy=True)


def _released_card(op, status, title, line):
    from om_telegram_relay import telegram_card, telegram_code

    return telegram_card(status, title, lines=(line, '<b>Operation</b> ' + telegram_code(op['id'])), legacy=True)


def announcement(op, *, render=True, released=False) -> str | None:
    """The owner's completion notice for one operation, or None when there is nothing to say.

    `render=False` is the stored request body and `released=True` the copy sent before #635; both stay
    byte for byte as released, so a retry under the same dedupe key can still match its first receipt."""
    try:
        cap = caps.recorded(op['capability'])
    except caps.Invalid:
        return None
    kind = str((op.get('initiator') or {}).get('kind', ''))
    state = op.get('state')
    status = {'succeeded': 'done', 'completed-after-cancel': 'done', 'failed': 'failed',
              'unknown': 'unavailable', 'expired': 'expired', 'rejected': 'declined'}.get(state, 'info')
    if kind == 'owner-card':
        # j3w1 approved this on a confirm card and nobody waits on its reply: every ending is told, as a reply to
        # that card, in OS's own words (none of the "Hermes had the answer" cases below applies).
        if cap.cls == 'O' or state not in ENDED_WORDS or not op.get('notices'):
            return None
        # Orca restarts/updates and reboots send one seat-recovery result message instead of a separate
        # "Delivered" announcement; non-restarting actions (dev.system.maintain, drain, resume, or an update
        # that returned native.action == 'current' without restarting) and all failures/unknown outcomes keep
        # their own announcement (#1302).
        last_step = (op.get('steps') or [{}])[-1] if op.get('steps') else {}
        last_native = last_step.get('native') if isinstance(last_step, dict) else None
        no_restart_current = (
            isinstance(last_native, dict)
            and last_native.get('action') == 'current'
            and not last_native.get('recovered_first')
        )
        restarts_orca = (
            cap.id == 'dev.reboot'
            or (cap.id == 'dev.orca.maintain' and (op.get('args') or {}).get('action') in ('restart', 'update') and not no_restart_current)
            or (cap.id == 'dev.system.maintain' and (op.get('args') or {}).get('reboot') is True
                and not (isinstance(last_native, dict) and last_native.get('rebooted') is False))
        )
        if restarts_orca and state in ('succeeded', 'completed-after-cancel'):
            return None
        ended = 'ended with an unknown outcome (OS does not repeat it)' if state == 'unknown' else ENDED_WORDS[state]
        if render and not released:
            return _announcement_card(op, status, notice_label(cap, op.get('args')),
                                      _announcement_outcome(state, ended, op.get('verdict')), sender='OS')
        words = ('The confirmed operation ' + cap.id + ' (' + op['id'] + ') ' + ended
                 + (': ' + str(op['verdict']) if op.get('verdict') else '.'))
        if not render:
            return '<b>OS</b> · ' + esc(words, 900)
        return _released_card(op, status, notice_label(cap, op.get('args')), '<b>Result</b> ' + esc(words, None))
    owner_work = kind.startswith('hermes-') or kind in {
        'typed-caller', 'admitted-continuation', 'completed-task-upkeep', 'owner-request', 'admission'}
    if cap.cls == 'O' or not owner_work or state not in ENDED_WORDS or not op.get('notices'):
        return None                      # (an operation admitted before 4.1.0 is never announced afterwards)
    if cap.id in ('dev.roles.switch', 'dev.roles.park') and kind == 'typed-caller':
        if render and not released:
            return _announcement_card(op, status, notice_label(cap, op.get('args')),
                                      _announcement_outcome(state, ENDED_WORDS[state], op.get('verdict')), sender='OS')
        label = 'Role ' + cap.id.removeprefix('dev.roles.')
        words = label + ' ' + op['id'] + ' ' + ENDED_WORDS[state] + '. ' + str(op.get('verdict') or '')
        if not render:
            return '<b>OS</b> · ' + esc(words, 900)
        return _released_card(op, status, label, '<b>Result</b> ' + esc(words, None))
    if not [s for s in op.get('steps') or [] if not s.get('kind')]:
        return None                      # it ended before any step ran: Hermes had that answer in its reply
    long = cap.id in LONG_ROWS or cap.id in TRANSACTION_ROWS
    if not long and cap.id in WAITED_ROWS and state != 'unknown' and _quick(op):
        return None                       # Hermes had the answer in its own reply
    if state == 'succeeded' and not long and not (cap.id in WAITED_ROWS and not _quick(op)):
        return None
    label = notice_label(cap, op.get('args'))
    if render and not released:
        return _announcement_card(op, status, label, _announcement_outcome(state, ENDED_WORDS[state], op.get('verdict')),
                                  sender='OM Hermes')
    words = label + ' ' + ENDED_WORDS[state] + ': ' + str(op.get('verdict') or '')
    if not render:
        return '<b>OM Hermes</b> · ' + esc(words, 900)
    return _released_card(op, status, None, '<b>OM Hermes</b> · ' + esc(words, None))


def fixed_label(capability, args=None):
    """The NOTICE_LABELS name of an operation; `setting` picks the switch one operation can change."""
    setting = (args or {}).get('setting')
    return (NOTICE_LABELS.get(f'{capability}/{setting}') if isinstance(setting, str) else None) or NOTICE_LABELS.get(capability)


def notice_label(cap, args=None) -> str:
    """How the owner reads an operation's name: NOTICE_LABELS, else its summary, with an action argument."""
    action = (args or {}).get('action')
    label = fixed_label(cap.id, args) or cap.summary.split(':')[0].rstrip('.')
    if isinstance(action, str):
        label += ' (' + action + ')'
    return label


def _quick(op) -> bool:
    import datetime
    steps = [s for s in op.get('steps') or [] if not s.get('kind')]
    try:
        start = datetime.datetime.fromisoformat(steps[0]['started_at'])
        end = datetime.datetime.fromisoformat(steps[-1]['settled_at'])
    except (IndexError, KeyError, TypeError, ValueError):
        return False
    return (end - start).total_seconds() < WAITED_S


def plain_status(op) -> str:
    """An operation's state in the words people use: queued, running, waiting, blocked, cancel-requested,
    stopped, refused, unknown, completed or failed."""
    state, phase = op.get('state'), (op.get('progress') or {}).get('phase')
    if state in ('requested', 'planned'):
        return 'queued'
    if state in ('starting', 'running'):
        if (op.get('pod') or {}).get('state') == 'incomplete':
            return 'blocked'
        if (op.get('input') or {}).get('state') in ('requesting', 'waiting'):
            return 'waiting'
        return 'waiting' if phase in ('holding', 'waiting') else 'running'
    if state in ('succeeded', 'completed-after-cancel'):
        return 'completed'
    if state == 'failed':
        return 'blocked' if str(op.get('verdict') or '').startswith(('Orca has', 'Orca could not')) or phase == 'blocked' \
            else 'failed'
    return {'cancel-requested': 'cancel-requested', 'interrupted': 'stopped', 'safely-stopped': 'stopped',
            'expired': 'stopped', 'rejected': 'refused', 'unknown': 'unknown'}.get(state, str(state))


#: Current-process heartbeat and native activity snapshot; never mutation authority.
GATEWAY_STATE = 'gateway_state.json'


def hermes_confirm(messages, *, owner, home=None, uid=None):
    """Counts only, from the managed store. Never import Hermes, recover a journal or create sidecars.

    Every caller must hold a read-only mount of the directory and each store file. SQLite's mode=ro
    alone still permits root's WAL open to touch ctime via fchown on a writable mount. readonly_shm
    also prevents SQLite's usual writable WAL-index mapping.
    """
    import pwd
    import om_hermes_paths as hp
    unknown = lambda reason: {'state': 'unknown', 'reason': reason}
    class DirectoryEntriesChanged(OSError):
        pass
    class StoreContentsChanged(OSError):
        pass
    def read_once():
        with contextlib.ExitStack() as stack:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            directory = os.open('/', flags | os.O_DIRECTORY)
            stack.callback(os.close, directory)
            for part in home.parts[1:]:
                directory = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
                stack.callback(os.close, directory)
                if os.fstat(directory).st_uid not in (0, uid):
                    return unknown('unsafe managed store directory')
            info = os.fstat(directory)
            if info.st_uid != uid or info.st_mode & 0o022:
                return unknown('unsafe managed store directory')
            if not os.fstatvfs(directory).f_flag & os.ST_RDONLY:
                return unknown('managed store is not read-only')
            def identity(info):
                # Access time may change when read. Identity fields must hold; content changes
                # invalidate the entire snapshot, even when SQLite returned counts successfully.
                return (info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode, info.st_nlink,
                        info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            directory_identity = identity(info)
            files = {}
            names = ('state.db', 'state.db-wal', 'state.db-shm', 'state.db-journal')
            for name in names:
                try:
                    fd = os.open(name, flags, dir_fd=directory)
                except FileNotFoundError:
                    if name == 'state.db':
                        return unknown('managed store is missing')
                    continue
                stack.callback(os.close, fd)
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_nlink != 1
                        or not info.st_mode & stat.S_IRUSR or info.st_mode & 0o022):
                    return unknown('unsafe or unreadable managed store file')
                if not os.fstatvfs(fd).f_flag & os.ST_RDONLY:
                    return unknown('managed store file is not read-only')
                files[name] = (fd, info)
            header = os.pread(files['state.db'][0], 100, 0)
            if len(header) != 100 or header[:16] != b'SQLite format 3\0' or header[18:20] not in (b'\1\1', b'\2\2'):
                return unknown('managed store schema is unavailable')
            if header[18:20] == b'\2\2' and not {'state.db-wal', 'state.db-shm'} <= files.keys():
                return unknown('WAL read requires existing WAL and shared-memory files')
            def unchanged_paths():
                # SQLite reopens names. Check every identity and mount before distinguishing a
                # content-only race; a different inode, unsafe path or view is never retried.
                current_directory = identity(os.fstat(directory))
                directory_changed = current_directory != directory_identity
                if (current_directory[:6] != directory_identity[:6]
                        or (directory_changed and (current_directory[-2] == directory_identity[-2]
                                                   or current_directory[-1] == directory_identity[-1]))):
                    raise OSError('managed store directory changed')
                if not os.fstatvfs(directory).f_flag & os.ST_RDONLY:
                    raise OSError('managed store mount changed')
                contents_changed = False
                for name in names:
                    try:
                        after = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    except FileNotFoundError:
                        if name not in files:
                            continue
                        raise
                    if name not in files:
                        raise OSError('managed store sidecar appeared')
                    fd, before = files[name]
                    original, current, held = identity(before), identity(after), identity(os.fstat(fd))
                    if original[:6] != current[:6] or original[:6] != held[:6]:
                        raise OSError('managed store path changed')
                    if original != current or original != held:
                        if name == 'state.db-journal':
                            raise OSError('managed store journal changed')
                        contents_changed = True
                    if not os.fstatvfs(fd).f_flag & os.ST_RDONLY:
                        raise OSError('managed store file mount changed')
                if contents_changed:
                    # The profile owner can write these files already. Content metadata (including
                    # ctime after a fully restored same-inode name) proves no count from this read.
                    raise StoreContentsChanged()
                if directory_changed:
                    # An unrelated entry can change directory size/times. It still proves no count;
                    # distinguish it only after every full named-file identity and mount check passes.
                    raise DirectoryEntriesChanged()
            unchanged_paths()
            # Anchor the directory we opened without following any home component.
            uri = 'file:/proc/self/fd/' + str(directory) + '/state.db?mode=ro&readonly_shm=1&cache=private'
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return unknown('managed store schema, lock or read is unavailable')
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=min(2, remaining))) as db:
                db.execute('PRAGMA query_only=ON')
                db.execute('PRAGMA trusted_schema=OFF')
                db.execute('PRAGMA temp_store=MEMORY')
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return unknown('managed store schema, lock or read is unavailable')
                db.execute('PRAGMA busy_timeout=' + str(max(1, int(min(2, remaining) * 1000))))
                db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
                db.execute('BEGIN')
                if dict(db.execute("SELECT name, type FROM sqlite_schema WHERE name IN ('messages', 'sessions')")) != {
                        'messages': 'table', 'sessions': 'table'}:
                    return unknown('managed store schema is unavailable')
                counts = {str(m['message_id']): 0 for m in messages}
                values = ','.join('(?,?)' for _ in messages)
                args = [value for m in messages for value in (str(m['message_id']), m['date'] - 600)]
                counts.update(db.execute(
                    'WITH wanted(mid, oldest) AS (VALUES ' + values + ') '
                    'SELECT w.mid, COUNT(DISTINCT m.message_uid) FROM wanted AS w '
                    'JOIN messages AS m ON m.platform_message_id = w.mid AND m.timestamp >= w.oldest '
                    'JOIN sessions AS s ON s.id = m.session_id '
                    "WHERE m.role = 'user' AND s.source = 'telegram' AND s.chat_id = ? AND s.user_id = ? "
                    'GROUP BY w.mid', [*args, str(owner), str(owner)]))
                unchanged_paths()
            unchanged_paths()
            if time.monotonic() >= deadline:
                return unknown('managed store schema, lock or read is unavailable')
            return {'state': 'ok', 'counts': counts}
    try:
        uid = pwd.getpwnam(hp.USER).pw_uid if uid is None else uid
        home = pathlib.Path(home or hp.HERMES_HOME)
        if not home.is_absolute() or '..' in home.parts or not re.fullmatch(r'[1-9][0-9]{0,15}', str(owner)):
            return unknown('managed store identity is unavailable')
        # One fresh read may resolve entry/content churn; both attempts share the existing
        # five-second query budget. Unsafe identity changes never reach this retry.
        deadline = time.monotonic() + 5
        for attempt in range(2):
            try:
                return read_once()
            except (DirectoryEntriesChanged, StoreContentsChanged) as error:
                if attempt or time.monotonic() >= deadline:
                    return unknown('managed store contents changed during read' if isinstance(error, StoreContentsChanged)
                                   else 'managed store directory entries changed during read')
    except sqlite3.Error:
        return unknown('managed store schema, lock or read is unavailable')
    except (OSError, ValueError, KeyError):
        return unknown('managed store files are unsafe or unreadable')


def hermes_runtime(home=None, *, runner=None, wall=None):
    """Current gateway incarnation and turn state; an unverifiable record is never idle."""
    import om_hermes_paths as hp
    path = (home or hp.HERMES_HOME) / GATEWAY_STATE
    unknown = {'busy': None, 'phase': 'unknown', 'detail': 'gateway turn state is unavailable',
               'reason': 'status_unavailable'}
    try:
        # Hermes owns this path: root never follows a link, never waits on a FIFO or device, reads at most 64 KiB.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, 'rb') as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return unknown
            data = f.read(65537)
        doc = json.loads(data) if len(data) <= 65536 else None
    except (OSError, ValueError, RecursionError):
        return unknown
    if not isinstance(doc, dict):
        return unknown
    if doc.get('gateway_state') != 'running':
        return dict(unknown, reason='not_running')
    if type(doc.get('active_agents')) is not int or doc['active_agents'] < 0:
        return dict(unknown, reason='active_agents_invalid')
    rc, out, _ = (runner or _systemd)(['systemctl', 'show', 'om-hermes.service', '-p', 'LoadState',
                                      '-p', 'ActiveState', '-p', 'MainPID', '-p', 'InvocationID'], timeout=10)
    text = out.decode(errors='replace') if isinstance(out, bytes) else str(out)
    props = dict(line.split('=', 1) for line in text.splitlines() if '=' in line)
    if (rc or props.get('LoadState') != 'loaded' or props.get('ActiveState') != 'active'
            or not props.get('InvocationID') or type(doc.get('pid')) is not int
            or str(doc['pid']) != props.get('MainPID')):
        return dict(unknown, detail='gateway record does not match the loaded active invocation', reason='service_mismatch')
    try:
        ticks = int(pathlib.Path('/proc/' + str(doc['pid']) + '/stat').read_text().rsplit(') ', 1)[1].split()[19])
        if type(doc.get('start_time')) is not int or doc['start_time'] != ticks:
            return dict(unknown, detail='gateway process incarnation changed', reason='start_mismatch')
        started_at = (wall or time.time)() - time.clock_gettime(time.CLOCK_BOOTTIME) + ticks / os.sysconf('SC_CLK_TCK')
        from datetime import datetime, timezone
        updated = datetime.fromisoformat(doc['updated_at'].replace('Z', '+00:00'))
        if updated.tzinfo is None:
            raise ValueError('no timezone')
        age = (wall or time.time)() - updated.timestamp()
        if not 0 <= age <= 300:
            return dict(unknown, detail='gateway turn record is stale', activity_age_s=max(0, int(age)),
                        reason='freshness_invalid')
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return dict(unknown, detail='gateway record lacks current process/freshness evidence', reason='freshness_invalid')
    busy = doc['active_agents'] > 0
    phase, no_activity, provider_wait = 'model turn active' if busy else 'idle', None, None
    request_message_id, turn_elapsed = None, None
    steer_context_ids = []
    work = doc.get('active_work')
    if busy and isinstance(work, list) and len(work) == doc['active_agents'] and len(work) <= 100:
        allowed = {'compression', 'compression recovery', 'tool execution', 'provider wait', 'provider streaming', 'turn active'}
        phases = {row['ce_phase'] for row in work if isinstance(row, dict)
                  and isinstance(row.get('ce_phase'), str) and row['ce_phase'] in allowed}
        if len(phases) == 1 and all(isinstance(row, dict) and isinstance(row.get('ce_phase'), str)
                                   and row['ce_phase'] in allowed for row in work):
            phase = next(iter(phases))
        elapsed = [row.get('idle_s') for row in work if isinstance(row, dict)]
        if elapsed and len(elapsed) == len(work) \
                and all(type(value) in (int, float) and 0 <= value <= 86400 for value in elapsed):
            no_activity = int(min(elapsed))
        waits = [row.get('ce_wait_s') for row in work if isinstance(row, dict)]
        if phase == 'provider wait' and all(type(value) is int and 0 <= value <= 86400 for value in waits):
            provider_wait = min(waits)
        if len(work) == 1 and isinstance(work[0], dict) and work[0].get('kind') == 'chat':
            mid, elapsed = work[0].get('ce_request_message_id'), work[0].get('elapsed_s')
            if type(mid) is int and 0 < mid < 10**16:
                request_message_id = mid
                ids = work[0].get('ce_context_steer_ids')
                if isinstance(ids, list) and len(ids) <= 32 and all(type(value) is int and 0 < value < 10**16 for value in ids):
                    steer_context_ids = list(dict.fromkeys(ids))
            if type(elapsed) in (int, float) and 0 <= elapsed <= 86400:
                turn_elapsed = int(elapsed)
    return {'busy': busy, 'phase': phase, 'activity_age_s': int(age), 'no_activity_s': no_activity,
            'pid': doc['pid'], 'start_time': ticks, 'started_at': started_at,
            'active_agents': doc['active_agents'], 'pristine_code': 'ce_delivery' not in doc,
            'code_sha': doc.get('code_sha') if isinstance(doc.get('code_sha'), str)
                and re.fullmatch('[a-fA-F0-9]{40}', doc['code_sha']) else None,
            'ce_delivery_binds_record': isinstance(doc.get('ce_delivery'), dict)
                and type(doc['ce_delivery'].get('pid')) is int and doc['ce_delivery']['pid'] == doc['pid']
                and type(doc['ce_delivery'].get('start_time')) is int and doc['ce_delivery']['start_time'] == ticks,
            'delivery_supported': bool(doc.get('start_time')) and doc.get('ce_delivery') == {
                'v': 1, 'pid': doc['pid'], 'start_time': doc.get('start_time')},
            'provider_wait_s': provider_wait,
            'request_message_id': request_message_id, 'turn_elapsed_s': turn_elapsed,
            'steer_context_message_ids': steer_context_ids,
            'updated_at': updated.astimezone(timezone.utc).isoformat(), 'invocation_id': props['InvocationID'],
            'detail': 'gateway observation, not proof that a queued/steered message was processed'}


def hermes_busy(home=None) -> bool | None:
    return hermes_runtime(home)['busy']


# ---------- status for people ----------

_PAUSED_AGENT = re.compile(r'[a-z][a-z0-9_-]{0,31}\Z')


def paused_agents(config_path=None) -> list[str]:
    """Read top-level `paused_agents` from Pod's config.yaml without invoking Pod (FF-1 / UX-5)."""
    path = pathlib.Path(config_path) if config_path is not None else (c.HOME / '.config' / 'pod' / 'config.yaml')
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeError):
        return []
    found, in_block = [], False
    for raw in lines:
        line = raw.split('#', 1)[0].rstrip()
        if not line.strip():
            continue
        if in_block:
            if raw[0:1] in (' ', '\t') and line.lstrip().startswith('- '):
                item = line.lstrip()[2:].strip().strip('\'"')
                if _PAUSED_AGENT.fullmatch(item) and item not in found:
                    found.append(item)
                continue
            in_block = False
        if not raw[0:1].isspace() and line.startswith('paused_agents:'):
            rest = line.partition(':')[2].strip()
            if not rest:
                in_block = True
                continue
            if rest.startswith('[') and rest.endswith(']'):
                for part in rest[1:-1].split(','):
                    item = part.strip().strip('\'"')
                    if _PAUSED_AGENT.fullmatch(item) and item not in found:
                        found.append(item)
            break
    return found


def status_html(state, ops, *, runtime=None, paused=None) -> str:
    from om_telegram_relay import telegram_card
    if not state.get('setup'):
        return telegram_card('info', heading='Administration not set up',
                             lines=('The owner runs ' + esc(OWNER_HINT + ' setup apply') + ' once.',))
    counts = {}
    for op in ops:
        counts[op.get('state')] = counts.get(op.get('state'), 0) + 1
    mode = state['mode']
    status, heading = {'normal': ('done', 'Administration running'),
                       'stopped': ('blocked', 'Administration stopped')}.get(mode, ('info', 'Administration status'))
    sections = ['Running: ' + str(counts.get('running', 0) + counts.get('starting', 0)) + ' · waiting: '
             + str(counts.get('planned', 0)) + ' · unknown: ' + str(counts.get('unknown', 0)),
             'Monitoring: ' + esc((state.get('monitoring') or {}).get('state', 'inactive')) + ' · epoch '
             + str(state.get('epoch'))]
    if paused is not None:
        sections.append('Paused providers: ' + (esc(', '.join(paused), 200) if paused else 'none'))
    if mode not in ('normal', 'stopped'):
        sections.insert(0, 'Mode: ' + esc(mode))
    if mode != 'normal':
        sections.append('From your SSH session, run ' + OWNER_HINT + ' resume apply.')
    if runtime is not None:
        lines = ['Hermes: ' + esc(runtime['phase']) + ' · ' + esc(runtime['detail'])]
        if runtime.get('activity_age_s') is not None:
            lines.append('Last gateway state update: ' + str(runtime['activity_age_s']) + 's ago.')
        if runtime.get('no_activity_s') is not None:
            lines.append('No native activity observed for at least ' + str(runtime['no_activity_s']) + 's.')
        if runtime.get('provider_wait_s') is not None:
            lines.append('Native provider response wait: at least ' + str(runtime['provider_wait_s']) + 's.')
        if runtime.get('steer_context_message_ids'):
            lines.append('Steers added to the running turn context: '
                         + ', '.join(str(mid) for mid in runtime['steer_context_message_ids'])
                         + '. This is not proof of a provider response or a completed operation.')
        sections.append('\n'.join(lines))
    for op in sorted(ops, key=lambda row: row.get('updated_at') or '', reverse=True)[:6]:
        progress = op.get('progress') or {}
        pod = op.get('pod') or {}
        detail = progress.get('phase') or ('incomplete at ' + str(pod.get('failed_link'))
                                         if pod.get('state') == 'incomplete' else op.get('verdict'))
        source = op.get('source') or {}
        correlation = ' · request update ' + str(source['update_id']) if source.get('update_id') else ''
        lines = ['<code>' + esc(op['id']) + '</code> · ' + esc(op['capability']) + ' · '
                 + esc(plain_status(op)) + correlation]
        if detail:
            lines.append(esc(detail, 240))
        if op.get('updated_at'):
            lines.append('Recorded: ' + esc(op['updated_at']))
        sections.append('\n'.join(lines))
    return telegram_card(status, heading=heading, lines=sections)


def recover_card_html(seat_report: dict, *, stopped: bool = False,
                      created_at: float | None = None, expires_at: float | None = None) -> str:
    """Render the single /os_recover card HTML: read-only seat report first, post-boot report link, and actions."""
    from om_owner_requests import expiry_words
    from om_seat_report import UNPROVEN_BACK_LABEL
    from om_telegram_relay import WORKBOARD, telegram_card, telegram_link

    counts = seat_report.get('counts') or {}
    statuses = ('BACK', 'OWED', 'DUPLICATE', 'TWIN', 'HELD', 'CLOSED', 'UNKNOWN')
    summary = ' · '.join(f'{name} {counts.get(name, 0)}' for name in statuses)
    runtime = seat_report.get('runtime') or 'unknown'
    complete = bool(seat_report.get('complete'))
    report_lines = [f'<b>Seat report</b> (runtime <code>{esc(runtime, 80)}</code>)', esc(summary, 200)]
    if not complete:
        bad = [f'{name}: {src.get("code") or "unavailable"}'
               for name, src in (seat_report.get('sources') or {}).items()
               if isinstance(src, dict) and not src.get('ok')]
        note = '; '.join(bad[:4]) if bad else 'incomplete or UNKNOWN seat evidence'
        report_lines.append('⚠️ Incomplete report (' + esc(note, 200) + ')')
    seats = list(seat_report.get('seats') or ())
    visible_seats, extra_seats = [], []
    for idx, seat in enumerate(seats):
        label = esc(seat.get('label') or seat.get('seat') or 'seat', 80)
        unproven_back = seat.get('status') == 'BACK' and seat.get('launch_settings') == 'unknown'
        st_name = UNPROVEN_BACK_LABEL if unproven_back else esc(seat.get('status') or 'UNKNOWN', 20)
        suffix = ''
        if seat.get('status') == 'BACK' and seat.get('handle'):
            suffix = ' · ' + esc(seat['handle'], 48)
        elif seat.get('reason'):
            suffix = ' · ' + esc(seat['reason'], 80)
        line = f'• <b>{label}</b>: {st_name}{suffix}' if seat.get('kind') == 'director' else f'• {label}: {st_name}{suffix}'
        (visible_seats if idx < 8 else extra_seats).append(line)
    if visible_seats:
        report_lines.extend(visible_seats)
    else:
        report_lines.append('No recorded seats found.')

    post_boot = 'CLI: <code>sudo omctl tasks roles report</code>'
    if WORKBOARD:
        post_boot = telegram_link(WORKBOARD + 'agents', 'Post-boot seat report (Agent Map)') + ' · ' + post_boot
    sections = [
        '\n'.join(report_lines),
        'Seats come back by themselves after an Orca start. The Director brings back only a seat this report still names, '
        'such as a coordinator without a launch record.\n'
        + post_boot,
    ]
    if stopped:
        sections.append('<b>Administration stopped.</b> Run <code>' + OWNER_HINT
                        + ' resume apply</code> over SSH before taking recovery actions.')
    else:
        tail = 'Tap an action below to open its 15-minute confirmation card.'
        if created_at is not None and expires_at is not None:
            tail += ' <b>' + esc(expiry_words({'created_at': created_at, 'expires_at': expires_at}), 60) + '</b>'
        sections.append(tail)
    detail = None
    if extra_seats:
        shown_extra = extra_seats[:24]
        if len(extra_seats) > 24:
            shown_extra.append(f'… and {len(extra_seats) - 24} more (open Agent Map or run roles report)')
        detail = '\n'.join(shown_extra)
    return telegram_card('blocked' if stopped else 'info', heading='OS recovery', lines=sections, detail=detail)


#: Path classes an internal OS failure names: a class, never the path itself.
PATH_CLASSES = (('/run/om-telegram/', 'the Telegram relay socket'), ('/run/om-admin/', 'an administration socket'),
                ('/var/lib/om/admin/', 'the administration store'), ('/etc/om/admin/', 'the administration policy'),
                ('/run/user/', 'a user runtime folder'), ('/root/', "root's home"), ('/home/', 'a home folder'),
                ('/usr/local/lib/om/', 'the installed kit'), ('/var/lib/', 'another service state folder'),
                ('/run/', 'another runtime folder'), ('/tmp/', 'a temporary folder'))


def path_class(name):
    if not isinstance(name, (str, bytes)):
        return 'no named path'
    name = os.fsdecode(name)
    return next((label for prefix, label in PATH_CLASSES if name == prefix.rstrip('/') or name.startswith(prefix)),
                'another path')


def operation_label(req):
    """The request's own fixed op/method/action words, never caller text."""
    words = [req.get(k) for k in ('op', 'method', 'action')] if isinstance(req, dict) else []
    return ' '.join(w for w in words if isinstance(w, str) and re.fullmatch(r'[a-z][a-z0-9_.]{0,63}', w))


def internal_refusal(error, req=None):
    """The reply for a refusal raised behind the internal socket, with its own code and CE's fixed message.

    om_owner_requests.Refused (work board, work records, role status) is not this module's Refusal; without this
    it reached callers as a bare {'error': 'internal', 'message': 'Refused'} and lost its reason (#217). An OS
    failure stays 'internal' and names its errno, path class and operation (R50), never the path or other text."""
    import om_peer
    from om_owner_requests import Refused as OwnerRefused, SenderChanged, Unavailable
    st.journal_refusal(error, 'request')
    if isinstance(error, st.ControlStateError):
        error = Admin._control_refusal(error)
    if isinstance(error, (om_peer.Refusal, Refusal)):
        return {'ok': False, 'error': error.code, 'message': str(error)[:300]}
    if isinstance(error, OwnerRefused):
        code = 'sender_changed' if isinstance(error, SenderChanged) else 'unavailable' if isinstance(error, Unavailable) else 'refused'
        return {'ok': False, 'error': code, 'message': str(error)[:300]}
    # Internal sockets keep their sanitized reply. The unit's journal gets the
    # exception types and all frame locations, never values, source lines,
    # locals, request contents or environment (including chained exceptions).
    try:
        import sys
        current, seen = error, set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            print('OS internal ' + type(current).__name__ + ' traceback:', file=sys.stderr)
            trace = current.__traceback__
            while trace is not None:
                code = trace.tb_frame.f_code
                print('  File ' + repr(code.co_filename) + ', line ' + str(trace.tb_lineno)
                      + ', in ' + code.co_name, file=sys.stderr)
                trace = trace.tb_next
            cause = current.__cause__
            current = cause if cause is not None else (None if current.__suppress_context__ else current.__context__)
    except (OSError, ValueError):
        pass  # A journal write failure must not replace the original reply.
    if isinstance(error, OSError):
        import errno
        name = errno.errorcode.get(error.errno, 'no errno') if isinstance(error.errno, int) else 'no errno'
        operation = operation_label(req)
        return {'ok': False, 'error': 'internal', 'message': (type(error).__name__ + ' (' + name + ') at '
                + path_class(error.filename) + (' during ' + operation if operation else ''))[:300]}
    return {'ok': False, 'error': 'internal', 'message': type(error).__name__}


def serve_internal() -> int:
    """Serve one request on the appropriate kernel-pinned admission socket."""
    import pwd
    import resource
    import om_peer
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    conn = om_peer.accepted()
    peer, fds, req = None, [], None
    try:
        try:
            relay_uid = pwd.getpwnam('om-telegram').pw_uid
        except KeyError:
            relay_uid = -1

        def facts(pid, uid):
            from om_owner_requests import SOCKET, caller_facts
            if conn.getsockname() == str(SOCKET):
                if uid == 0:
                    from om_release import require_seat_admission_peer

                    f = om_peer.proc_facts(pid)
                    if f['uids'] != [0] * 4:
                        raise om_peer.Refusal('caller', 'Inconsistent root caller credentials.')
                    transaction = require_seat_admission_peer(pid)
                    who = ({'kind': 'release-lead-check', **transaction} if isinstance(transaction, dict) else
                           {'kind': 'release-seat-check', 'transaction': transaction})
                    return {'who': who, 'cgroup': f['cgroup'],
                            'nnp': f['no_new_privileges']}
                return caller_facts(pid, uid)
            f = om_peer.proc_facts(pid)
            if f['uids'] != [uid] * 4:
                raise om_peer.Refusal('caller', 'Inconsistent caller credentials.')
            try:
                who = internal_caller(f, uid, relay_uid)
            except Refusal as e:
                raise om_peer.Refusal(e.code, str(e))
            return {'who': who, 'cgroup': f['cgroup'], 'nnp': f['no_new_privileges']}
        with st.refusal_field('peer'):
            peer = om_peer.Peer(conn, facts)
        raw, fds = receive_internal(conn, peer, REQUEST_LIMIT)
        try:
            req = json.loads(raw, object_pairs_hook=om_peer.no_duplicates)
        except (ValueError, RecursionError):
            raise om_peer.Refusal('request', 'A request is one JSON object.') from None
        if not isinstance(req, dict):
            raise om_peer.Refusal('request', 'A request is one JSON object.')
        who = peer.initial['who']
        if who['kind'] == 'release-lead-check':
            from om_admin_callers import release_lead_capabilities

            if fds or req != {'v': 1, 'op': 'operation.capabilities'} or type(req['v']) is not int:
                raise om_peer.Refusal('request', 'The detached installer may only read its bound lead capabilities.')
            peer.check()
            reply = release_lead_capabilities(Admin(), who['run'])
            peer.check()
        elif who['kind'] == 'release-seat-check':
            from om_owner_requests import valid_output_pipe

            has_pipe = 'output_pipe' in req
            pipe = req.pop('output_pipe', None)
            if (fds or req != {'v': 1, 'op': 'roles.admission-check'} or type(req['v']) is not int
                    or (has_pipe and not valid_output_pipe(pipe))):
                raise om_peer.Refusal('request', 'The installer may only request the fixed seat admission check.')
            from om_admin_callers import release_seat_admission
            reply = release_seat_admission(Admin(), peer=peer, output_pipe=pipe)
            peer.check()
        elif 'again' in req:
            raise om_peer.Refusal('request', 'Only one request per connection is allowed.')
        else:
            reply = Admin().internal(req, who, peer, fds)
    except Exception as e:
        reply = internal_refusal(e, req)
    finally:
        for fd in fds:
            with contextlib.suppress(OSError):
                os.close(fd)
        if peer is not None:
            peer.close()
    try:
        om_peer.send_json(conn, reply, REPLY_LIMIT)
    except OSError:
        pass
    conn.close()
    return 0


def receive_internal(conn, peer, limit, maxfds=1):
    """om_peer.receive for the admission socket, which also takes at most `maxfds` descriptors with the request
    (SCM_RIGHTS: a sealed answer, a peer's pidfd). Every message still carries exactly the connector's
    credentials; on any refusal the descriptors received so far are closed."""
    import array
    import om_peer
    chunks, total, fds = [], 0, []
    space = socket.CMSG_SPACE(om_peer.CREDENTIALS) + socket.CMSG_SPACE(maxfds * array.array('i').itemsize)
    try:
        while True:
            data, ancillary, flags, _ = conn.recvmsg(min(65536, limit + 1 - total), space)
            credentials = []
            for level, kind, value in ancillary:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    got = array.array('i')
                    got.frombytes(value[:len(value) - len(value) % got.itemsize])
                    fds.extend(got)
                elif level == socket.SOL_SOCKET and kind == socket.SCM_CREDENTIALS:
                    credentials.append(value)
                else:
                    raise om_peer.Refusal('request', 'Unexpected ancillary data.')
            if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or len(fds) > maxfds:
                raise om_peer.Refusal('request', 'Truncated request or too many descriptors.')
            if not data:
                break
            if len(credentials) != 1 or len(credentials[0]) != om_peer.CREDENTIALS:
                raise om_peer.Refusal('request', 'Missing or extra sender credentials.')
            if struct.unpack('3i', credentials[0]) != peer.credentials:
                raise om_peer.Refusal('request', 'Sender differs from connector.')
            total += len(data)
            if total > limit:
                raise om_peer.Refusal('request', 'Request exceeds limit.')
            chunks.append(data)
            if data.endswith(b'\n'):
                break
        peer.check()
    except BaseException:
        for fd in fds:
            with contextlib.suppress(OSError):
                os.close(fd)
        raise
    return b''.join(chunks), fds


def classify_pidfd(fd, proc=pathlib.Path('/proc')) -> dict:
    """The context of the process a pidfd pins, for the relay (which cannot read another user's /proc): its pid
    from this process's fdinfo, its uids, NoNewPrivileges and cgroup, then om_context.classify. Refused when the
    descriptor is not a live pidfd or the process exited while it was read."""
    import select
    import om_context
    import om_peer
    pid = None
    try:
        for line in (proc / 'self/fdinfo' / str(fd)).read_text().splitlines():
            if line.startswith('Pid:'):
                pid = int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pid = None
    if pid is None or pid <= 0:
        raise Refusal('request', 'Not a pidfd of a live process.')
    poller = select.poll()
    poller.register(fd, select.POLLIN)
    try:
        facts = om_peer.proc_facts(pid, proc)
    except (OSError, ValueError, KeyError, om_peer.Refusal):
        raise Refusal('caller', 'The process could not be read.') from None
    if poller.poll(0):
        raise Refusal('caller', 'The process exited while it was read.')
    uids = facts['uids']
    mode = (om_context.classify(facts['cgroup'], facts['no_new_privileges'], uids[0])
            if len(set(uids)) == 1 else 'INCONSISTENT CREDENTIALS')
    return {'mode': mode, 'uid': uids[0], 'cgroup': facts['cgroup']}


def esc(text, limit=400) -> str:
    """Model- or user-provided text for a Telegram HTML message: no control or bidi characters, escaped, bounded."""
    text = ''.join(ch for ch in str(text) if ch in '\n\t' or (ord(ch) >= 32 and ord(ch) != 127
                                                             and not 0x200b <= ord(ch) <= 0x200f
                                                             and not 0x202a <= ord(ch) <= 0x202e
                                                             and not 0x2066 <= ord(ch) <= 0x2069))
    if limit is not None and len(text) > limit:
        text = text[:limit - 1] + '…'
    return html.escape(text, quote=False)


LOCAL_NETWORKS = ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '100.64.0.0/10', '169.254.0.0/16', '127.0.0.0/8',
                  '::1/128', 'fc00::/7', 'fe80::/10')


#: Rows whose native command runs past the default limit.
LONG_ROWS = {'dev.release.install': 3600, 'dev.pins.publish': 3600, 'dev.system.maintain': 5400,
             'dev.orca.status': 300, 'dev.host.check': 600}


def cap_timeout(cap, args=None) -> int:
    if cap.id in INPUT_ROWS:
        return INPUT_STEP_S
    if cap.id == 'secrets.pm.proposal':
        # Its own bounded wait for the owner's answer, then the broker's answer.
        wait = (args or {}).get('wait_seconds')
        return (wait if type(wait) is int else 0) + 60
    if cap.id == 'dev.orca.maintain':
        # Its own wait for busy work, then the download, staging, restart and verification.
        wait = (args or {}).get('wait_minutes')
        return 60 * (wait if type(wait) is int else 30) + 1800
    return LONG_ROWS.get(cap.id) or (120 if cap.cls == 'O' else 900)


def too_late(op, cancel) -> dict:
    """A cancel record; a dispatch claim still counts after the step settles."""
    claimed = [s for s in op.get('steps') or () if s.get('dispatching')]
    if claimed:
        cancel = dict(cancel, too_late='step ' + str(claimed[-1]['n']) + ' had started at ' + str(claimed[-1]['dispatching'])
                      + '; it runs to its own end')
    return cancel


def govx_props(op_id, n, cap, extra=(), args=None) -> list[str]:
    """The confinement of a credentialed executor: its own dynamic uid, nothing of any home, no
    capabilities, credentials only through LoadCredential= (fetched by PID1 from the credential
    service, readable only by this unit's uid)."""
    name = op_id[3:] + '-' + str(n)
    props = ['DynamicUser=yes', 'User=om-x-' + name, 'NoNewPrivileges=yes', 'ProtectSystem=strict', 'ProtectHome=yes',
             'PrivateTmp=yes', 'PrivateDevices=yes', 'PrivateIPC=yes', 'ProtectProc=invisible', 'ProcSubset=pid',
             'ProtectKernelTunables=yes', 'ProtectKernelModules=yes', 'ProtectKernelLogs=yes', 'ProtectControlGroups=yes',
             'ProtectClock=yes', 'ProtectHostname=yes', 'RestrictNamespaces=yes', 'RestrictRealtime=yes',
             'RestrictSUIDSGID=yes', 'LockPersonality=yes', 'MemoryDenyWriteExecute=yes', 'CapabilityBoundingSet=',
             'AmbientCapabilities=', 'SystemCallFilter=@system-service', 'SystemCallArchitectures=native',
             'RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6', 'LimitCORE=0', 'UMask=0077', 'MemoryMax=256M',
             'TasksMax=32', 'RuntimeMaxSec=' + str(cap_timeout(cap, args)), 'StateDirectory=om-govx/' + name,
             'Environment=PATH=/usr/local/bin:/usr/bin', 'Environment=LANG=C.UTF-8',
             'InaccessiblePaths=-/run/dbus -/run/systemd/private -/run/user -/root -/var/lib/om',
             'TemporaryFileSystem=/etc/om:ro',
             'BindReadOnlyPaths=-/etc/om/settings.toml',
             *(('IPAddressDeny=any',
                'IPAddressAllow=' + ' '.join(families.network_allow(cap.id)))
               if cap.id in ('edge.release.install', 'edge.release.undo') else
               ('IPAddressAllow=' + ' '.join(('127.0.0.53',) + families.network_allow(cap.id)),
                'IPAddressDeny=' + ' '.join(LOCAL_NETWORKS))),
             'LoadCredential=step:' + str(CREDENTIAL_SOCKET)]
    for cred in list(cap.audience) + list(extra):
        props.append('LoadCredential=' + cred + ':' + str(CREDENTIAL_SOCKET))
    if cap.id == 'dev.journal':
        props.append('SupplementaryGroups=systemd-journal')
    # The unit's mounts hide the configuration and store even from the privileged
    # post-stop command. Only settlement needs PID 1's view of those paths.
    props.append('ExecStopPost=+' + NSENTER + ' --mount=/proc/1/ns/mnt -- ' + PYTHON + ' -I ' + str(SETTLE_BIN)
                 + ' ' + op_id + ' ' + str(n))
    return props


def front_unit_name(op_id, generation=None) -> str:
    return GOVF + op_id[3:] + ('-' + generation if generation is not None else '')


def front_argv(op_id, cap, mode='--front', *, generation=None) -> list[str]:
    """The family front of an owner-confined change, in its own root unit: the same code the Hermes
    broker runs, which starts its owner-confined units itself and settles its operation."""
    props = ['User=root', 'NoNewPrivileges=yes', 'PrivateTmp=yes', 'UMask=0022', 'LimitCORE=0', 'KillMode=mixed',
             'RuntimeMaxSec=' + str(caps.front_runtime_seconds(cap)), 'Environment=PATH=/usr/local/bin:/usr/bin',
             'Environment=LANG=C.UTF-8',
             # A front or launcher killed by its limit or out of memory is read back, never left holding locks.
             'ExecStopPost=+' + PYTHON + ' -I ' + str(SETTLE_BIN) + ' --ended ' + op_id]
    if generation is not None:
        props.append('Environment=' + LAUNCH_GENERATION_ENV + '=' + generation)
    return (['systemd-run', '--quiet', '--collect', '--no-block', '--unit=' + front_unit_name(op_id, generation),
             '--service-type=exec',
             '--expand-environment=no', '--slice=om-gov.slice'] + ['--property=' + p for p in props]
            + ['--', PYTHON, '-I', str(SETTLE_BIN), mode, op_id])


def unit_prefix(cap) -> str:
    return GOVR if cap.profile == 'root' else GOVX


def root_props(op_id, n, cap, extra=(), args=None) -> list[str]:
    """A root executor: CE's own root operations (releases, maintenance, unit starts).
    Root by necessity, so this is no sandbox: it runs only root-owned code (-I, installed
    tree), only the planned step, with a clean environment, no new privileges, and credentials only
    through LoadCredential=."""
    name = op_id[3:] + '-' + str(n)
    props = ['User=root', 'NoNewPrivileges=yes', 'PrivateTmp=yes', 'UMask=0022', 'LimitCORE=0',
             'KillMode=mixed', 'RuntimeMaxSec=' + ('infinity' if cap.id in TRANSACTION_ROWS else str(cap_timeout(cap, args))),
             'StateDirectory=om-govr/' + name,
             'StateDirectoryMode=0700', 'Environment=PATH=/usr/local/bin:/usr/bin', 'Environment=LANG=C.UTF-8',
             'Environment=HOME=/root', 'LoadCredential=step:' + str(CREDENTIAL_SOCKET)]
    for cred in list(cap.audience) + list(extra):
        props.append('LoadCredential=' + cred + ':' + str(CREDENTIAL_SOCKET))
    props.append('ExecStopPost=+' + PYTHON + ' -I ' + str(SETTLE_BIN) + ' ' + op_id + ' ' + str(n))
    return props


def launch_argv(op_id, n, cap, *, wait, extra=(), args=None) -> list[str]:
    unit = unit_prefix(cap) + op_id[3:] + '-' + str(n)
    argv = ['systemd-run', '--quiet', '--collect', '--unit=' + unit, '--service-type=exec', '--expand-environment=no',
            '--slice=om-gov.slice']
    argv += ['--wait', '--pipe'] if wait else ['--no-block']
    if cap.profile == 'govx':
        props = govx_props(op_id, n, cap, extra, args)
    elif cap.profile == 'root':
        props = root_props(op_id, n, cap, extra, args)
    else:
        raise Refusal('profile', 'No launcher for profile ' + cap.profile + ' in this release.')
    argv += ['--property=' + p for p in props]
    return argv + ['--', PYTHON, '-I', str(EXEC_BIN), op_id, str(n)]


def handed_over(out) -> dict | None:
    """A waited step's ephemeral output: the `ephemeral` object of the last line it printed on the pipe
    systemd-run --pipe gave it (om_admin_exec.main), or None. Nothing here keeps it, and a malformed line is
    dropped without its text."""
    doc = None
    try:
        lines = (out if isinstance(out, bytes) else str(out or '').encode()).decode('utf-8').splitlines()
        last = next((line for line in reversed(lines) if line.strip()), '')
        doc = json.loads(last) if last else None
    except (ValueError, RecursionError):
        doc = None                  # a decode error holds the text: dropped here, never raised or kept
    value = doc.get('ephemeral') if isinstance(doc, dict) else None
    doc = None
    return value if isinstance(value, dict) else None


def unit_invocation(unit, runner) -> str | None:
    rc, out, _ = runner(['systemctl', 'show', unit, '-p', 'InvocationID', '--value'], timeout=20)
    value = out.decode().strip() if isinstance(out, bytes) else str(out).strip()
    return value if rc == 0 and re.fullmatch(r'[0-9a-f]{32}', value) else None


def _systemd(argv, timeout=60, stdin=b'', stdin_fd=None):
    if stdin_fd is not None:
        p = subprocess.run(argv, stdin=stdin_fd, capture_output=True, timeout=timeout)
    else:
        p = subprocess.run(argv, input=stdin, capture_output=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def _relay_control(request):
    import om_telegram_relay
    return om_telegram_relay.control(request)
