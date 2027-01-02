"""The release transaction: install and reconcile one reviewed OS release.

`sudo omctl host update apply` installs a release without touching packages,
developer tools or the running Orca, so a small change never costs a package
transaction or a drained service. The phases:

    plan -> workspace-contract preflight -> promote source ->
    reconcile generated configuration -> migrate the administrator -> stage Orca policy ->
    integrity -> restart the Telegram relay -> stage Hermes -> OM Browser's engine -> record

Nothing here stops, starts or restarts Orca, changes packages, or runs a
vendor installer or the upstream Orca updater. The release verifies relay startup
digests and refreshes eligible resident services after source and configuration are installed.
`run_maintenance()` is the one place
that composes the machine transaction after an accepted release, and it exists so
`--system`, `--orca` and `--all` are separate decisions rather than a side effect.
`--missing` is the other: after the release, `om_machine_update.apply_missing` installs
declared components that are absent, and nothing else.

A transaction record under VAR says which phase a run reached.
Resumption is state-based: a rerun recomputes the plan, and a phase whose
postcondition already holds (the manifest matches, the file is current) is
simply not needed again. There is no rollback command; replaced source stays
under ROLLBACK.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import pathlib
import pwd
import re
import stat
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime

from om_core import (CONFIG, ETC, HOME, HOSTS, ORCA_UNIT, VAR, as_owner, atomic, capture,
                     env_values, iso_now, uidgid, update_progress, visible_memory_gib)
from om_manage import managed_diff, managed_retire_diff
from omctl.style import echo
from om_machine_update import ORCA, SYSTEM, for_role, scope_name
import om_install as inst
import om_browser_instances as instances
import om_release_lane as lane
import om_telegram_relay_inputs as relay_inputs
from om_install import KIT, require_host
from om_shared_fmt import CHINA

RECORD = VAR / 'release-update-status.json'
RECORD_LIMIT = 1024 * 1024
SWEEP_READY_NAME = 'release-sweep-ready.json'
SWEEP_HISTORY_LIMIT = 1024
SWEEP_READY_BYTES = 256 * 1024
# Checked as data by the installed updater before automatic handover.
LOCKED_RELEASE_BASE = True
INSTALL_LAYOUT = 'om'
ROLES = ('dev',)
SOURCE, GENERATED_CONFIG, RUNTIME_POLICY, HERMES, MAINTENANCE = (
    'SOURCE', 'GENERATED_CONFIG', 'RUNTIME_POLICY', 'HERMES', 'MAINTENANCE')
CLASSES = (SOURCE, GENERATED_CONFIG, RUNTIME_POLICY, HERMES, MAINTENANCE)
PHASES = ('contract-preflight', 'promote-source', 'reconcile-config', 'admin-migrate', 'stage-policy',
          'integrity', 'relay-restart', 'hermes-stage', 'browser-engine', 'record', 'maintenance')
HERMES_RESTART = 'sudo omctl host hermes restart apply'
RELAY_UNIT = relay_inputs.UNIT
RELAY_RESTART_TIMEOUT = 90
RELAY_RESTART = 'sudo systemctl restart ' + RELAY_UNIT
OM_COMMS_UNIT = 'om-comms.service'
OM_COMMS_RESTART_TIMEOUT = 30
OM_COMMS_RESTART = 'sudo systemctl try-restart ' + OM_COMMS_UNIT
#: Source paths loaded by the resident OM live-comms tailer (`om-comms.service`).
OM_COMMS_AFFECTING = frozenset({
    'templates/om-comms.service',
    'bin/om-monitor',
    'lib/om_monitor.py',
    'lib/om_peer.py',
    'lib/om_work/__init__.py',
    'lib/om_work/link_latency.py',
    'lib/om_work/live_feed.py',
    'lib/om_work/projection.py',
    'lib/om_orca_quota.py',
    'lib/om_browser_ui/system_view.py',
    'lib/om_roles_thin.py',
    'lib/om_admin_store.py',
    'lib/om_redact.py',
})
OM_COMMS_CODE = (
    inst.DEST / 'bin/om-monitor',
    inst.DEST / 'lib/om_monitor.py',
    inst.DEST / 'lib/om_peer.py',
    inst.DEST / 'lib/om_work/__init__.py',
    inst.DEST / 'lib/om_work/link_latency.py',
    inst.DEST / 'lib/om_work/live_feed.py',
    inst.DEST / 'lib/om_work/projection.py',
    inst.DEST / 'lib/om_orca_quota.py',
    inst.DEST / 'lib/om_browser_ui/system_view.py',
    inst.DEST / 'lib/om_roles_thin.py',
    inst.DEST / 'lib/om_admin_store.py',
    inst.DEST / 'lib/om_redact.py',
    pathlib.Path('/etc/systemd/system') / OM_COMMS_UNIT,
)
ACTIVATE = 'sudo omctl host orca activate apply'
#: OM Browser's units, in the order a restart names them.
BROWSER_UNITS = ('om-browser-display.service', 'om-browser-session.service', 'om-browser.service',
                 'om-browser-controller.socket', 'om-browser-ui.socket', 'om-browser-ui-tls.socket',
                 'om-browser-controller.service', 'om-browser-tls.socket', 'om-browser-tls.service',
                 'om-browser-tls-renew.service', 'om-browser-tls-renew.timer')
_DISPLAY, _SESSION, _BROWSER, _API_SOCKET, _UI_SOCKET, _UI_TLS_SOCKET, _CONTROLLER, _TLS_SOCKET, _TLS, _RENEW, _TIMER = BROWSER_UNITS
#: Source paths a running OM Browser unit loaded when it started, and the units that keep running them until they
#: restart (the first matching pattern decides): the launcher of the display, the key store and the browser with its
#: bridge; the extension and the native host Chromium runs (the controller imports the native host's module too, for
#: the reserved CE id); the sockets; the controller with its UI, its engine and the kit modules it imports directly. A
#: release can restart a quiet controller, which only reconnects its engine. Restarting Chromium closes the owner's
#: pages and requires separate activation. Left out on purpose: what the units import only lazily or indirectly
#: (omctl and the like, which nearly every release changes), the agents'
#: MCP adapter (Hermes: om_install.HERMES_AFFECTING), and the native-messaging manifest.
#: Chromium reloads policy itself. Its rendered viewer address also tracks the name loaded
#: by the controller and TLS terminator, even when no kit source changed.
#: The terminator follows the same rule: restarting it disconnects every viewer. Certificate changes
#: reload themselves; a source/unit change names a try-restart for the owner's next convenient moment.
#: The terminator imports om_core's fixed listener address and the validated UI settings directly.
#: The Controller uses om_core for the host role and reads Workboard status through om_owner_requests,
#: which imports om_admin_store.
BROWSER_LOADED = (
    ('lib/om_browser_launch.py', (_DISPLAY, _SESSION, _BROWSER, _CONTROLLER)),
    ('lib/om_browser_instances.py', (_DISPLAY, _SESSION, _BROWSER, _CONTROLLER, _TLS)),
    ('lib/om_phone_cards.py', (_CONTROLLER,)),
    ('lib/om_ws.py', (_DISPLAY, _SESSION, _BROWSER, _CONTROLLER)),
    ('bin/om-browser-launch', (_DISPLAY, _SESSION, _BROWSER)),
    ('templates/om-browser-display.service', (_DISPLAY,)), ('templates/om-browser-openbox.xml', (_DISPLAY,)),
    ('templates/om-browser-session.service', (_SESSION,)), ('templates/om-browser-bus.conf', (_SESSION,)),
    ('templates/om-browser.service', (_BROWSER,)), ('browser/extension/*', (_BROWSER,)),
    ('bin/om-browser-native', (_BROWSER,)), ('lib/om_browser_native.py', (_BROWSER, _CONTROLLER)),
    ('templates/om-browser-controller.socket', (_API_SOCKET, _CONTROLLER)),
    ('templates/om-browser-ui.socket', (_UI_SOCKET, _CONTROLLER)),
    ('templates/om-browser-ui-tls.socket', (_UI_TLS_SOCKET, _CONTROLLER)),
    ('templates/om-browser-tls.socket', (_TLS_SOCKET, _TLS)),
    ('templates/om-browser-tls.service', (_TLS,)), ('bin/om-browser-tls', (_TLS,)),
    ('lib/om_browser_tls.py', (_TLS,)), ('lib/om_browser_certs.py', (_TLS,)),
    ('lib/om_core.py', (_CONTROLLER, _TLS)),
    ('lib/om_settings.py', (_DISPLAY, _SESSION, _BROWSER, _CONTROLLER, _TLS)),
    (str(inst.BROWSER_POLICY), (_CONTROLLER, _TLS)),
    ('lib/om_roles_thin.py', (_CONTROLLER,)),
    ('lib/om_tailnet.py', (_CONTROLLER,)),
    ('lib/om_admin_store.py', (_CONTROLLER,)),
    ('templates/om-browser-tls-renew.service', (_RENEW,)), ('templates/om-browser-tls-renew.timer', (_TIMER,)),
    ('templates/om-browser-controller.service', (_CONTROLLER,)), ('bin/om-browser-controller', (_CONTROLLER,)),
    ('lib/om_browser_ui/settings.py', (_CONTROLLER, _TLS)),
    ('lib/om_browser_ui/__init__.py', (_CONTROLLER, _TLS)),
    ('lib/om_browser_agents.py', ()),  # Host CLI registration and status
    ('lib/om_browser_download_cap.py', (_BROWSER, _CONTROLLER)),
    ('lib/om_browser*.py', (_CONTROLLER,)), ('lib/om_browser_ctl/*', (_CONTROLLER,)),
    ('lib/om_browser_ui/*', (_CONTROLLER,)), ('lib/om_context.py', (_CONTROLLER,)), ('lib/om_peer.py', (_CONTROLLER,)),
    ('lib/om_owner_requests.py', (_CONTROLLER,)), ('lib/om_telegram_relay.py', (_CONTROLLER,)),
    ('lib/om_work/*', (_CONTROLLER,)),
    ('lib/om_orca_maintenance.py', (_CONTROLLER,)),     # The page with a DRAINED card's names
    ('lib/om_shared_fmt.py', (_CONTROLLER,)),
    ('lib/om_password_manager.py', (_CONTROLLER,)), ('lib/om_secrets.py', (_CONTROLLER,)),
    ('lib/om_pm_api.py', (_CONTROLLER,)), ('lib/om_redact.py', (_CONTROLLER,)), ('lib/om_evidence.py', (_CONTROLLER,)),
    ('browser/*', (_CONTROLLER,)),
)
ENGINE_RERUN = 'sudo omctl host update apply'


@dataclass
class Change:
    cls: str
    subject: str
    action: str          # install | remove | rewrite | new | reconcile | stage | apply | conflict
    detail: str = ''
    requires: tuple = ()


@dataclass
class ReleasePlan:
    role: str
    from_version: str | None
    to_version: str
    source_sha: str | None
    changes: list
    findings: list
    orca_active: bool
    policy: dict
    missing_packages: list = field(default_factory=list)
    maintenance: dict | None = None
    toolchain_drift: list = field(default_factory=list)
    pin_review_pending: bool = False
    resume_of: str | None = None
    scope: frozenset = frozenset()
    missing_components: dict = field(default_factory=dict)
    browser_engine: dict = field(default_factory=dict)
    browser: dict | None = None
    browsers: dict = field(default_factory=dict)  # per-instance reports; browser retains main's existing interface

    def by_class(self, cls):
        return [c for c in self.changes if c.cls == cls]

    def required_capabilities(self) -> tuple:
        return tuple(sorted({cap for c in self.changes for cap in c.requires}))

    def blocking(self) -> list:
        import om_project_contract as contract
        out, seen = [], set()
        for cap in self.required_capabilities():
            for f in contract.blockers(self.findings, cap):
                if f.id + f.subject not in seen:
                    seen.add(f.id + f.subject); out.append(f)
        return out

    def restarts_orca(self) -> bool:
        """Only the Orca part ends live sessions, and only when there are some to end."""
        from om_machine_update import ORCA
        return ORCA in self.scope and self.orca_active

    def policy_pending_after_apply(self) -> bool:
        # A run that restarts Orca also activates whatever this release stages.
        return self.orca_active and not self.restarts_orca() and (
            bool(self.by_class(RUNTIME_POLICY)) or self.policy.get('state') == 'PENDING_ACTIVATION')

    def as_dict(self) -> dict:
        import om_project_contract as contract
        counts = {}
        for c in self.changes:
            counts[c.cls] = counts.get(c.cls, 0) + 1
        return {
            'schema': 1, 'mode': 'maintenance' if self.scope else 'release', 'role': self.role,
            'release': {'installed': self.from_version, 'candidate': self.to_version, 'source_sha': self.source_sha},
            'changes': [{'class': cls, 'count': n} for cls, n in sorted(counts.items())],
            'items': [asdict(c) for c in self.changes],
            'workspace': {'summary': contract.summary(self.findings),
                          'required_capabilities': list(self.required_capabilities()),
                          'blocking': [f.as_dict() for f in self.blocking()]},
            'maintenance': {'requested': bool(self.scope), 'scope': scope_name(self.scope),
                            **({'plan': self.maintenance} if self.maintenance else {}),
                            'missing_packages': self.missing_packages,
                            'missing_components': self.missing_components,
                            'toolchain_drift': self.toolchain_drift,
                            'pin_review_pending': self.pin_review_pending},
            'orca': {'running': self.orca_active, 'restart_during_apply': self.restarts_orca(),
                     'pending_activation_after_apply': self.policy_pending_after_apply(),
                     'policy_state': self.policy.get('state')},
            'browser_engine': self.browser_engine,
            'browser': self.browser,
            'browsers': self.browsers,
        }


# ---------- the record ----------

@dataclass
class Transaction:
    id: str
    role: str
    started_at: str
    status: str = 'running'           # running | complete | failed | refused | stopped
    phase: str = ''
    phases: list = field(default_factory=list)
    from_version: str | None = None
    to_version: str | None = None
    source_sha: str | None = None
    source_commit: str | None = None
    manifest_sha256: str | None = None
    changes: dict = field(default_factory=dict)
    config_reconciled: bool | None = None
    runtime_policy_staged: bool | None = None
    runtime_policy_generation: str | None = None
    pending_activation: bool = False
    pending_activation_unknown: bool = False
    workspace_preflight: dict = field(default_factory=dict)
    maintenance: str | None = None
    maintenance_scope: str | None = None
    hermes: dict | None = None
    relay: dict | None = None
    om_comms: dict | None = None
    browser_engine: dict | None = None
    browser: dict | None = None
    error: dict | None = None
    resume_of: str | None = None
    completed_at: str | None = None
    installed_release_changed: bool = False
    install_receipt_at: str | None = None
    schema_version: int = 1
    browsers: dict = field(default_factory=dict)
    browser_controllers: dict = field(default_factory=dict)
    services: dict = field(default_factory=dict)
    seat_admission: dict | None = None
    seat_admission_peer: dict | None = None
    rollback_retention: dict | None = None
    relay_transition: dict | None = None

    @classmethod
    def load(cls, path=None):
        path = path or RECORD
        try:
            d = json.loads(path.read_text())
            return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})
        except (OSError, ValueError, TypeError):
            return None

    def save(self, path=None):
        d = asdict(self); d['updated_at'] = iso_now().isoformat()
        atomic(path or RECORD, json.dumps(d, indent=2) + '\n', 0o644)

    def begin(self, name):
        self.phase = name
        self.phases.append({'name': name, 'status': 'running', 'started_at': iso_now().isoformat()})
        self.save()

    def done(self, status='done', detail=''):
        self.phases[-1].update(status=status, finished_at=iso_now().isoformat(), detail=detail)
        self.save()

    def fail(self, error):
        from om_redact import sanitize
        self.status = 'failed'
        self.error = {'type': type(error).__name__, 'detail': sanitize(str(error))[0][:240]}
        if self.phases and self.phases[-1]['status'] == 'running':
            self.phases[-1].update(status='failed', finished_at=iso_now().isoformat())
        self.save()

    def stop_before_changes(self, error):
        from om_redact import sanitize
        self.status = 'stopped'
        self.error = {'type': type(error).__name__, 'detail': sanitize(str(error))[0][:240]}
        if self.phases and self.phases[-1]['status'] == 'running':
            self.phases[-1].update(status='stopped', finished_at=iso_now().isoformat())
        self.save()


# ---------- planning ----------

def checkout_version():
    p = KIT.parent / 'VERSION'
    return p.read_text().strip() if p.is_file() else 'source'


def source_sha(root=None):
    import om_kit
    protected = om_kit.protected_identity(root or KIT.parent)
    if protected is not None:          # a protected copy (#62 F-1): its record names the commit
        return protected['commit'][:12]
    folder = root or KIT.parent
    if (folder / 'RELEASE.json').is_file() and not (folder / '.git').exists():
        return om_kit._archive_identity(folder)['commit'][:12]
    rc, out = capture(as_owner(['git', '-C', str(folder), 'rev-parse', '--short=12', 'HEAD']))
    return out.strip() if rc == 0 and out.strip() else None


# ---------- the lifecycle dashboard ----------

# How a source difference is named. Only a checkout that is genuinely ahead of the installed
# release is an update waiting to be installed; every other difference is a state to look at,
# not a button to press.
_GRADE = {'ahead': 'CHECKOUT_NEWER', 'behind': 'CHECKOUT_OLDER', 'divergent': 'CHECKOUT_DIVERGED',
          'matches-head-dirty-worktree': 'CHECKOUT_DIRTY',
          # Kept apart from a known difference: a tree without a release record and an archive
          # install (no commit identity) cannot be compared, which is not the same as differing.
          'unknown': 'CHECKOUT_UNVERIFIED'}


def _source_grade(pending_source, stands, *, worktree_verified=True) -> str:
    """Grade the checkout against the installed release, from what was actually established.

    The file comparison says whether anything would be promoted; the relation says which way
    the two trees stand. Neither answers alone: a tree can differ in files while its commit
    is an ancestor, and a probe that could not run must not be read as either.
    """
    if pending_source is None:
        return 'UNKNOWN'
    if not worktree_verified or stands == 'matches-worktree-unverified':
        return 'CHECKOUT_UNVERIFIED'
    if not pending_source:
        return 'CURRENT'
    return _GRADE.get(stands, 'CHECKOUT_DIFFERS')


NOT_APPLICABLE = 'N/A'
ROLE_HOSTS = {role: HOSTS[role] for role in ROLES}


def status_model(kit=None, role=None) -> dict:
    """Report installed state and available release without a package database sync."""
    import om_core, om_inventory, om_kit, om_toolchain, om_machine_update, om_orca
    import om_project_contract as contract
    if role is None:
        from omctl.cli import detect_role
        role = detect_role()
    if role not in ROLES:
        raise ValueError('Unsupported release role.')
    kit = pathlib.Path(kit) if kit else KIT
    root = kit.parent
    installed = om_kit.installed_release()
    published = kit == om_kit.INSTALLED
    try:
        failures, partial = om_kit.integrity()
    except OSError as e:
        failures, partial = ['Installed tree not inspectable: ' + type(e).__name__], True
    managed = [f for f in failures if f.startswith('Managed configuration changed')]
    source_bad = [f for f in failures if f not in managed]
    source = om_kit.published_source() if published else om_kit.source_state(root)
    stands = om_kit.relation(installed, source)
    checkout = source.get('version')
    if published:
        short_sha = (source['commit'] or '')[:12] or None
        pending_source = None if stands == 'unknown' else stands != 'matches'
    else:
        short_sha = source_sha(root)
        try:
            paths = inst.changed_paths(kit)
            pending_source = bool(paths['new'] or paths['changed'] or paths['removed'])
        except OSError:
            pending_source = None
    try:
        policy = om_orca.policy_state()
    except Exception as e:
        policy = {'state': 'NOT_TESTED', 'detail': type(e).__name__, 'disk': None, 'running': {}, 'pending_marker': None}
    try:
        workspace = contract.summary(contract.inspect(policy=policy, batch_worktrees=True))
    except Exception as e:
        workspace = {d: 'NOT_TESTED' for d in contract.DOMAINS}; workspace['detail'] = type(e).__name__
    pins_root = om_kit.INSTALLED
    hermes = hermes_summary(pins_root)
    source_state = _source_grade(pending_source, stands, worktree_verified=(
        source.get('kind') != 'git' or source.get('clean') is not None))
    # Pins come from the release that is installed, never from a checkout that may propose
    # different ones: judging the machine's tools against an unreviewed proposal is what let
    # an unreleased pin bump read as `current`.
    pin_error = {}
    try:
        rows = om_toolchain.compare(pins_root, installed_kit=installed['version'],
                                    reviewed_kit=checkout, profile_drift=True)
    except (OSError, ValueError, AttributeError, TypeError, KeyError) as e:
        rows = []
        pin_error['toolchain_error'] = 'Installed pins cannot be read (' + type(e).__name__ + ')'
    else:
        covered = {row['tool'] for row in rows if row['verdict'] != om_toolchain.UNKNOWN
                   and (row['tool'] != 'node' or str(row.get('reviewed')).isdecimal())}
        missing = sorted(name for name, tool in om_inventory.TOOLS.items()
                         if tool['need'] == om_inventory.REQUIRED and name not in covered)
        if missing:
            pin_error['toolchain_error'] = 'Installed pin comparison is unverified for ' + ', '.join(missing)
    lock = om_machine_update.lock_status(rows)
    try:
        last = json.loads(om_machine_update.STATE.read_text()) if om_machine_update.STATE.is_file() else None
    except (OSError, ValueError):
        last = None
    tx = Transaction.load()
    candidate = om_machine_update.candidate_state()
    import om_retention
    return {
        'schema': 1,
        'role': role,
        'release': {'installed': installed['version'], 'checkout': checkout, 'checkout_sha': short_sha,
                    **({'release_lookup': source['state']} if published else {}),
                    'checkout_commit': source.get('head') or source.get('commit'),
                    'source_state': source_state, 'integrity': 'FAIL' if source_bad else 'PARTIAL' if partial else 'PASS',
                    'failures': source_bad[:10], 'installed_state': installed['state'],
                    'installed_commit': installed['source_commit'], 'installed_detail': installed['detail'],
                    'relation': stands, 'pending_source': pending_source},
        'config': {'reconciled': None if partial and not managed else not managed, 'drifted': managed[:10]},
        'workspace': workspace,
        'policy': {'state': policy.get('state'), 'disk': policy.get('disk'),
                   'running': (policy.get('running') or {}).get('generation'),
                   'basis': (policy.get('running') or {}).get('basis'),
                   'pending_marker': bool(policy.get('pending_marker'))},
        'maintenance': {'machine_lock': lock, 'pins': rows, 'pins_read_from': str(pins_root), 'toolchain_drift': [r['tool'] for r in om_toolchain.drifted(rows)],
                        'reboot_pending': om_core.reboot_pending(),
                        'release_review_pending': bool(candidate and candidate['pending']),
                        'candidate': _candidate_summary(candidate), 'last': last, **pin_error},
        'hermes': hermes,
        'retention': om_retention.status(),
        'transaction': asdict(tx) if tx else None,
    }


def hermes_summary(pins_root) -> dict | None:
    """Read installed, running and staged Hermes independently of the reviewed pin."""
    try:
        import om_hermes_paths, om_hermes_update
        try:
            pin = om_hermes_paths.pin_of(json.loads((pathlib.Path(pins_root) / 'templates/toolchain.json').read_text()))
        except (OSError, ValueError) as e:
            return {**om_hermes_update.summary(None), 'pin_detail': 'Installed Hermes pin cannot be read (' +
                    type(e).__name__ + ')'}
        return om_hermes_update.summary(pin)
    except (ImportError, OSError, ValueError) as e:
        return {'pin': None, 'installed': None, 'running': None, 'staged': None, 'service': None,
                'pending': False, 'detail': 'not inspectable: ' + type(e).__name__}


def _candidate_summary(state):
    """The machine-verified candidate as the dashboard shows it; None when there is none."""
    if state is None:
        return None
    import om_machine_update
    record = state['record']
    return {'id': record.get('id'), 'created_at': record.get('created_at'), 'scope': record.get('scope'),
            'pending': state['pending'], 'detail': state['detail'],
            'pins': [{'tool': om_machine_update.pin_label(p['path']), 'path': p['path'],
                      'reviewed': p.get('reviewed'), 'candidate': p.get('candidate'),
                      'state': p.get('state', 'pending')} for p in state['pins']]}


def status_exit(m) -> int:
    r, c, p, mt = m['release'], m['config'], m['policy'], m['maintenance']
    attention = (r['source_state'] != 'CURRENT' or r['integrity'] != 'PASS' or c['reconciled'] is not True
                 or r.get('installed_state', 'ok') != 'ok'
                 or p['state'] not in ('CURRENT', 'STOPPED', NOT_APPLICABLE)
                 or mt['machine_lock']['status'] in ('DRIFTED', 'PARTIAL') or mt.get('toolchain_error')
                 or mt['release_review_pending'] or mt.get('reboot_pending') is True
                 or ((m['transaction'] or {}).get('status') in ('failed', 'refused')
                     and not stopped_before_changes(m['transaction']))
                 or (mt.get('last') or {}).get('phase') == 'deferred'
                 or bool((m.get('hermes') or {}).get('pending'))
                 or any(v in ('FAIL', 'DRIFT') for k, v in m['workspace'].items() if k != 'detail'))
    return 1 if attention else 0


def pin_display(value) -> str:
    from om_machine_update import pin_display as show
    return show(value)


def _pins_line(mt) -> str:
    candidate = mt.get('candidate')
    if not mt['release_review_pending'] or not candidate:
        return 'no machine-verified candidate waiting'
    waiting = [p for p in candidate['pins'] if p['state'] == 'pending']
    if not waiting:
        return 'candidate waiting: ' + str(candidate.get('detail'))
    return ('candidate waiting for a release: '
            + ', '.join(p['tool'] + ' ' + pin_display(p['reviewed'])[:26] + ' -> ' + pin_display(p['candidate'])[:26]
                        for p in waiting))


def stopped_before_changes(tx) -> bool:
    """True when a transaction stopped at interactive confirmation before promote-source changed anything."""
    if not isinstance(tx, dict):
        return False
    if tx.get('status') == 'stopped':
        return True
    # Older releases recorded an unambiguous non-interactive INSTALL confirmation stop before
    # promote-source as status='failed'. Keep ambiguous legacy cancellation records failed.
    if (tx.get('status') == 'failed' and tx.get('phase') == 'promote-source'
            and not tx.get('installed_release_changed')):
        detail = str((tx.get('error') or {}).get('detail') or '')
        if 'Replace non-symlink command' in detail:
            return False
        if 'Replace installed kit SOURCE' in detail and 'interactive confirmation required' in detail:
            return True
    return False


class ControlStopError(ValueError):
    """Administrator Stop (mode != normal or epoch changed) halted apply before any change."""


def _read_control_stop():
    try:
        import om_admin_setup
        st = om_admin_setup.store().state()
    except Exception as error:
        raise ControlStopError(f'Administrator control state unreadable ({error}); nothing was changed.') from None
    if isinstance(st, dict) and isinstance(st.get('mode'), str) and isinstance(st.get('epoch'), int):
        return st['mode'], st['epoch']
    raise ControlStopError('Administrator control state has an unexpected format; nothing was changed.')


def _is_confirmation_stop_before_changes(tx, error) -> bool:
    if isinstance(error, ControlStopError) and not tx.installed_release_changed:
        return True
    if tx.phase != 'promote-source' or tx.installed_release_changed:
        return False
    from om_manage import ConfirmationRequired
    if isinstance(error, ConfirmationRequired):
        return error.phrase == 'INSTALL'
    msg = str(error)
    return (isinstance(error, ValueError) and 'Replace non-symlink command' not in msg
            and 'Replace installed kit SOURCE' in msg and 'interactive confirmation required' in msg)


def transaction_reason(tx) -> str:
    """Why a failed, refused or stopped transaction ended, as its record says it (sanitized when it was written)."""
    if not tx or tx.get('status') not in ('failed', 'refused', 'stopped'):
        return ''
    return str((tx.get('error') or {}).get('detail') or '')[:240]


def render_status(m, style=None) -> str:
    """The dashboard as text; plain unless a styled `style` is given."""
    import om_toolchain
    from om_core import local_time
    from omctl.style import PLAIN, decorate
    style = style or PLAIN
    r, c, w, p, mt, tx = m['release'], m['config'], m['workspace'], m['policy'], m['maintenance'], m['transaction']
    role = m.get('role', 'dev')
    relation = r.get('relation') or 'unknown'
    relation = 'matches the release archive (SHA256SUMS)' if relation == 'matches-release-archive' else relation
    label = r['source_state'].lower().replace('_', ' ')
    if 'release_lookup' in r:
        label = {'CHECKOUT_NEWER': 'newer release available', 'CHECKOUT_OLDER': 'installed version is newer',
                 'CHECKOUT_DIVERGED': 'release commit differs', 'UNKNOWN': 'not checked'}.get(r['source_state'], label)
    lines = ['OS UPDATE STATUS', '', 'Release',
             _row('Role', ROLE_HOSTS.get(role, role)),
             _row('GitHub release' if 'release_lookup' in r else 'Checkout',
                  str(r['checkout'] or r.get('release_lookup') or 'unknown') + (' @ ' + r['checkout_sha'] if r['checkout_sha'] else '')),
             _row('Installed', str(r['installed'] or 'unknown') + ('' if r['source_state'] == 'CURRENT' else '  (' + label + ')')),
             _row('Integrity', r['integrity'].lower() + ('; ' + '; '.join(r['failures'][:3]) if r['failures'] else '')),
             _row('Record', str(r.get('installed_state') or 'unknown')
                  + (' @ ' + r['installed_commit'][:12] if r.get('installed_commit') else '')
                  + ('; ' + r['installed_detail'] if r.get('installed_detail') else '')
                  + '; source ' + relation)]
    lines += ['', 'Configuration',
              _row('State', 'reconciled' if c['reconciled'] else 'NOT_TESTED (root-only metadata)' if c['reconciled'] is None
                   else 'drifted: ' + ', '.join(c['drifted'][:3]))]
    lines += ['', 'Workspace contract', _row('Layout', str(w.get('layout'))), _row('Authority', str(w.get('authority')))]
    retention = m.get('retention')
    if retention:
        lines += ['', 'Retention', _row('Orca', retention['orca']), _row('Test roots', retention['test_roots'])]
        if retention.get('last_orca_update'):
            lines.append(_row('Last Orca prune', json.dumps(retention['last_orca_update'], sort_keys=True)))
    lines += ['', 'Runtime policy', _row('Disk', str(p['disk'] or 'none')),
              _row('Running', str(p['running'] or 'NOT_TESTED') + (' (' + p['basis'] + ')' if p.get('basis') else '')),
              _row('State', 'PENDING ACTIVATION' if p['state'] == 'PENDING_ACTIVATION' else str(p['state']))]
    if p['state'] == 'PENDING_ACTIVATION':
        lines.append(_row('Activate', ACTIVATE))
    last = mt['last'] or {}
    lines += ['', 'Machine maintenance',
              _row('Last', str(last.get('phase')) + ' ' + local_time(last.get('updated_at'))
                   + (' (' + last['scope'] + ')' if last.get('scope') else '') if last else 'none recorded'),
              _row('Lock', mt['machine_lock']['status'].lower()
                   + (': ' + ', '.join(mt['machine_lock'].get('drift', [])[:4]) if mt['machine_lock'].get('drift') else '')
                   + ('; not comparable: ' + ', '.join(mt['machine_lock']['unreadable'][:4])
                      if mt['machine_lock'].get('unreadable') else '')),
              _row('Pins', _pins_line(mt))]
    if mt.get('toolchain_error'):
        lines.append(_row('Pin coverage', mt['toolchain_error']))
    if mt.get('reboot_pending'):
        lines.append(_row('Reboot', 'your decision: a new kernel is installed; reboot when convenient'))
    if mt['release_review_pending']:
        from omctl.registry import PINS_UNAVAILABLE
        lines.append(_row('Next', PINS_UNAVAILABLE))
    h = m.get('hermes')
    if h:
        lines += ['', 'OM Hermes',
                  _row('Pin', str(h.get('pin') or 'none').split('+')[0]),
                  _row('Installed', str(h.get('installed') or 'none').split('+')[0]),
                  _row('Running', str(h.get('running') or '-').split('+')[0] + ' ('
                       + (h['mode'] + ', gateway ' if h.get('mode') else '') + str(h.get('service')) + ')'),
                  _row('Staged', str(h.get('staged') or 'none').split('+')[0]),
                  _row('Action', 'ACTIVATION PENDING: ' + HERMES_RESTART if h.get('pending') else 'none')]
        if h.get('detail'):
            lines.append(_row('Note', h['detail']))
        if h.get('pin_detail'):
            lines.append(_row('Pin coverage', h['pin_detail']))
    lines += ['', 'Previous transaction',
              _row('Result', ('stopped before changes' if stopped_before_changes(tx) else tx['status'])
                   + ' (' + str(tx.get('from_version')) + ' -> ' + str(tx.get('to_version')) + ', phase ' + str(tx.get('phase')) + ')'
                   if tx else 'none recorded')]
    why = transaction_reason(tx)
    if why:
        lines.append(_row('Why', why))
    ret = tx.get('rollback_retention') if isinstance(tx, dict) else None
    if isinstance(ret, dict) and ret.get('blocked'):
        n = len(ret.get('removed') or ())
        lines.append(_row('Rollback', f"{f'partial ({n} removed; held: ' if n else 'held ('}{_format_rollback_holds(ret['blocked'], limit=2)})"))
    table = '\n'.join('  ' + line if line else line for line in om_toolchain.render(mt['pins'], style).split('\n'))
    return decorate('\n'.join(lines), style) + '\n\n' + style.paint('Toolchain', 'heading') + '\n' + table


def generated_documents(role) -> dict:
    """The generated files whose content can be rendered without writing anything.

    A subset on purpose: the PHP extension list and the Codex seed depend on
    commands run at apply time and are reported as reconciled then.
    """
    templates = KIT / 'templates'
    docs = {path: inst.STATIC_DOCUMENTS[path] for path in
            ('/etc/sudoers.d/10-om-editor', '/etc/profile.d/om-editor.sh', '/etc/sudoers.d/20-om-owner')}
    from omctl.completion import script
    docs['/usr/local/share/zsh/site-functions/_omctl'] = script('zsh')
    docs['/etc/bash_completion.d/omctl'] = script('bash')
    docs[inst.THEME_PROFILE] = (templates / 'om-theme.sh').read_text()
    if role == 'dev':
        from om_core import env_values
        from om_policy import slice_text
        env = env_values()
        docs[str(ETC / 'environment')] = '\n'.join(k + '="' + v + '"' for k, v in env.items()) + '\n'
        docs['/etc/profile.d/om.sh'] = inst.profile_text(env)
        docs[str(ETC / 'AGENTS.md')] = inst.render_agent_policy((templates / 'AGENTS.md').read_text())
        docs[str(ETC / 'PROFILES.md')] = inst.render_policy_identity((templates / 'PROFILES.md').read_text())
        docs[str(HOME / '.zshrc')] = (templates / 'zshrc').read_text()
        for path in ('/etc/systemd/journald.conf.d/om.conf', '/etc/sysctl.d/60-om.conf'):
            docs[path] = inst.STATIC_DOCUMENTS[path]
        try:
            docs['/etc/systemd/system/om-workloads.slice'] = slice_text(visible_memory_gib())
        except (OSError, ValueError):
            pass
        for stem in ('om-preview-local-expire', 'om-project-audit', 'om-disk-hygiene', 'om-root-hygiene'):
            for ext in ('service', 'timer'):
                docs['/etc/systemd/system/' + stem + '.' + ext] = (templates / (stem + '.' + ext)).read_text()
        docs['/etc/systemd/system/' + inst.RELEASE_RECOVERY_UNIT] = (templates / inst.RELEASE_RECOVERY_UNIT).read_text()
        docs.update(inst.hermes_documents(templates))
        docs.update(inst.secrets_documents(templates))
        docs.update(inst.admin_documents(templates))
        try:
            visible = visible_memory_gib()
        except (OSError, ValueError):
            visible = None              # the slice is left out of the plan, as om-workloads.slice is
        docs.update(inst.browser_documents(templates, visible))
    else:
        raise ValueError('Unsupported release role.')
    return docs


def active_managed_paths(role, *, ledger=()) -> frozenset[str]:
    """Every path that any active managed-file writer for `role` may record in the drift ledger.

    Broader than generated_documents(role), which is a partial planning preview: includes
    apply-time writers (PHP INI, /etc/shells, cert-window), memory-sized slices even when
    host memory is unreadable, and optional/external writers sharing om_manage.STATE
    (Hermes, optional dev units, Orca unit and active retired Orca drop-ins handled by stage-policy).
    """
    if role not in ROLES:
        raise ValueError('Unknown machine role: ' + role)
    paths = set(generated_documents(role))
    if role == 'dev':
        import om_browser_launch as launch
        import om_hermes_paths as hp
        import om_orca
        templates = KIT / 'templates'
        paths.update({
            '/etc/shells',
            '/etc/php/conf.d/60-om.ini',
            '/etc/systemd/system/om-workloads.slice',
            str(inst.CERT_WINDOW),
            str(hp.MANAGED),
            str(hp.MANAGED_ENV),
            str(om_orca.UNIT),
        })
        paths.update('/etc/systemd/system/' + unit for unit in inst.OPTIONAL_DEV_UNITS)
        # Include memory-sized browser slices even if visible_memory_gib() failed in generated_documents().
        paths.update(inst.browser_documents(templates, visible_gib=16))
        # A retained browser.json can select the native host from an earlier release.
        native_dir = inst.NATIVE_MESSAGING_HOSTS
        try:
            with instances.selected(instances.MAIN):
                native_host = launch.read_settings(instances.MAIN.settings)['native_host']
        except (launch.Refusal, OSError):
            # Without a trusted selection, none of this directory's recorded files are safe to retire.
            paths.update(path for path in ledger if pathlib.Path(path).parent == native_dir)
        else:
            if native_host is not None:
                paths.add(str(native_dir / (native_host + '.json')))
        # Retired Orca drop-ins still on disk (or uninspectable) belong to stage-policy's own fenced cleanup.
        for name in om_orca.RETIRED_ORCA_DROPINS:
            dropin = om_orca.DROP / name
            try:
                os.lstat(dropin)
            except FileNotFoundError:
                continue
            except OSError:
                paths.add(str(dropin))
            else:
                paths.add(str(dropin))
    return frozenset(paths)


def _reserved_retirement_file(role, path):
    # Only the separate host retirement may remove these files.
    return role == 'dev' and path == inst.RETIRED_DOCKER_DAEMON


def _docker_retirement_complete():
    return (managed_retire_diff(inst.RETIRED_DOCKER_DAEMON, None) == 'forget'
            and inst.docker_package_absent()
            and managed_retire_diff(inst.RETIRED_DOCKER_DAEMON, None) == 'forget')


def config_changes(role, *, ledger=None) -> list:
    """GENERATED_CONFIG changes, judged against the drift ledger without writing."""
    import om_manage
    out = []
    if role == 'dev':
        prospective = inst.dev_config_document()
        current = json.dumps(inst.config(), indent=2) + '\n' if CONFIG.exists() else None
        wanted = json.dumps(prospective, indent=2) + '\n'
        if current != wanted:
            out.append(Change(GENERATED_CONFIG, str(CONFIG), 'rewrite' if current else 'new',
                              'registry/profile document', ('workspace_policy_generation',)))
    detail = {'conflict': 'hand-edited; REPLACE will be asked at a terminal',
              'not_tested': 'not inspectable from this context; plan in an owner shell to see it'}
    for path, text in generated_documents(role).items():
        verdict = managed_diff(path, text, ledger=ledger)
        if verdict != 'unchanged':
            out.append(Change(GENERATED_CONFIG, path, verdict, detail.get(verdict, '')))
    if ledger is None:
        try:
            ledger = json.loads(om_manage.STATE.read_text()) if om_manage.STATE.exists() else {}
        except (OSError, ValueError):
            ledger = None
    if isinstance(ledger, dict) and ledger:
        active = active_managed_paths(role, ledger=ledger)
        retire_detail = {
            'forget': 'retired; already absent (drop record)',
            'remove': 'retired generated file',
            'conflict': 'retired; hand-edited; REPLACE will be asked at a terminal',
            'not_tested': 'not inspectable from this context; plan in an owner shell to see it',
        }
        reserved = {path for path in ledger if _reserved_retirement_file(role, path)}
        retired = bool(reserved) and _docker_retirement_complete()
        for path, known in sorted(ledger.items()):
            if path in reserved:
                if not retired:
                    continue
            elif path in active:
                continue
            verdict = managed_retire_diff(path, known)
            if path in reserved and verdict != 'forget':
                continue
            action = 'remove' if verdict in ('remove', 'forget') else verdict
            out.append(Change(GENERATED_CONFIG, path, action, retire_detail[verdict]))
    return out


def source_changes() -> list:
    paths = inst.changed_paths()
    out = []
    for action, rels in (('install', paths['new']), ('rewrite', paths['changed']), ('remove', paths['removed'])):
        for rel in rels:
            cls = RUNTIME_POLICY if rel in inst.ORCA_AFFECTING else SOURCE
            out.append(Change(cls, rel, action))
    return out


def hermes_changes(changes) -> list:
    """What this release does for Hermes: stage the reviewed pin, or ask for a restart when the
    running gateway loaded files this release changes. Never an activation."""
    try:
        import om_hermes_paths as hp, om_hermes_update as upd
        pin = hp.pin_of(json.loads((KIT / 'templates/toolchain.json').read_text()))
    except (ImportError, OSError, ValueError) as e:
        return [Change(HERMES, 'hermes', 'blocked', 'pin not readable: ' + type(e).__name__)]
    if pin is None:
        return []
    try:
        current, now = upd.installed(), upd.running()
    except (OSError, ValueError) as e:
        current, now = None, {'state': 'unknown', 'detail': str(e)}
    active = now.get('state') == 'active'
    out = []
    try:
        waiting = upd.staged()
    except (OSError, ValueError):
        waiting = None
    if current and current['identity'] != hp.identity(pin) and upd.older(pin, current['pin'], reviewed=pin):
        out.append(Change(HERMES, hp.display(pin), 'keep', 'installed ' + current['pin']['tag']
                          + ' is newer. No version is staged.'))
    elif waiting and upd.outdated(current, pin) and (not upd.outdated(waiting, pin)
                                                   or upd.older(pin, waiting['pin'], reviewed=pin)):
        out.append(Change(HERMES, hp.display(waiting['pin']), 'keep', 'already staged; ' + upd.ACTIVATE_HINT))
    elif upd.outdated(current, pin):
        rebuilt = current is not None and current['identity'] == hp.identity(pin)
        detail = ('rebuilt side by side with build recipe ' + str(hp.BUILD) + ' for the Telegram adapter'
                  if rebuilt else 'built side by side')
        detail += ' if the system Node and pnpm meet the upstream build engines, checked during apply'
        if current is None:
            detail += '. First release stays stopped' if upd.account() else '. Staging requires the om-hermes account'
        out.append(Change(HERMES, hp.display(pin), 'stage', detail))
    loaded = sorted(c.subject for c in changes if c.subject in inst.HERMES_AFFECTING)
    if active and loaded and not out:
        out.append(Change(HERMES, 'om-hermes.service', 'restart', 'loads changed ' + ', '.join(loaded[:3])
                          + (' …' if len(loaded) > 3 else '') + ' at its next restart (' + HERMES_RESTART + ')'))
    return out


def stage_hermes(changed) -> dict:
    """The hermes-stage phase: build and stage the installed release's Hermes pin, render its
    managed configuration when Hermes is set up. Never starts, stops or restarts anything,
    and a failure leaves the release complete and says so."""
    from om_redact import sanitize
    from om_manage import DetachedConfirmationRequired
    try:
        import om_hermes_paths as hp, om_hermes_update as upd
        import om_kit
        pin = hp.pin_of(json.loads((om_kit.INSTALLED / 'templates/toolchain.json').read_text()))
        result = upd.stage(pin)
        result['managed_changed'] = None
    except DetachedConfirmationRequired:
        raise
    except Exception as e:           # a Hermes failure never fails the release
        return {'state': 'failed', 'pending': False, 'detail': sanitize(type(e).__name__ + ': ' + str(e))[0][:300]}
    except KeyboardInterrupt:        # the build unit is stopped by build(); the release stays complete
        return {'state': 'failed', 'pending': False, 'detail': 'interrupted; rerun sudo omctl host update apply'}
    try:
        if pin and upd.account() and hp.MANAGED.exists():
            import om_hermes
            # The activation state decides relay mode. Without it, a release would write the direct
            # Telegram endpoints back over an active administrator's configuration.
            result['managed_changed'] = om_hermes.write_managed(om_hermes.ensure_settings(), hp.read_admin_state())
        loaded = sorted(set(changed) & inst.HERMES_AFFECTING)
        if loaded and result.get('state') != 'blocked' and not result.get('pending') and upd.running().get('state') == 'active':
            result.update(pending=True, detail='the running gateway loads changed ' + ', '.join(loaded[:3])
                          + ' at its next restart')
    except DetachedConfirmationRequired:
        raise
    except Exception as e:           # the stage itself stands; say what else did not happen
        result['managed_error'] = sanitize(type(e).__name__ + ': ' + str(e))[0][:300]
        result['detail'] = (str(result.get('detail') or '') + '; managed configuration not rewritten: '
                            + result['managed_error']).lstrip('; ')
    return result


def install_browser_engine() -> dict:
    """The browser-engine phase: OM Browser's engine dependencies from the installed release's lock,
    installed only when the lock changed (om_machine_update.install_browser_engine). Never starts or
    restarts anything, and a failure leaves the release complete and says so: the engine's code was promoted
    with the release, its dependencies stay the previous ones, and the engine refuses to start while they are
    not the versions its package.json names."""
    from om_redact import sanitize
    try:
        import om_kit, om_machine_update
        return om_machine_update.install_browser_engine(om_kit.INSTALLED)
    except Exception as e:           # an engine failure never fails the release
        return {'state': 'failed', 'detail': sanitize(type(e).__name__ + ': ' + str(e))[0][:300]}
    except KeyboardInterrupt:
        return {'state': 'failed', 'detail': 'interrupted'}


def browser_units(instance=instances.MAIN) -> tuple:
    """Unit names from the registry; the main list and its ordering retain their existing meaning."""
    instances.resolve(instance)
    return BROWSER_UNITS


def browser_loaded(paths, instance=instances.MAIN) -> dict:
    """Map changed source paths to the browser units that loaded them."""
    instances.resolve(instance)
    mapping = BROWSER_LOADED
    out = {}
    for path in paths:
        units = next((units for pattern, units in mapping if fnmatch.fnmatchcase(path, pattern)), None)
        if units:
            out[path] = units
    return out


def browser_affected(paths, instance=instances.MAIN) -> list:
    """The changed source paths a running OM Browser unit loaded when it started."""
    return sorted(browser_loaded(paths, instance))


def browser_running(instance=instances.MAIN) -> list | None:
    """The OM Browser units that run now; None when systemd cannot say."""
    units = browser_units(instance)
    rc, out = capture(['systemctl', 'is-active', *units])
    states = out.split()
    if len(states) != len(units):
        return None
    return [unit for unit, state in zip(units, states) if state in ('active', 'activating', 'reloading')]


def browser_download_cap_blocks_restart() -> bool:
    """True only when main's 2 GB download staging cap is committed or unsafe/interrupted and not verified.

    Genuinely unmigrated hosts return False so ordinary browser/controller restarts continue on existing staging.
    """
    import om_browser_download_cap as download_cap
    try:
        res = download_cap.status_summary()
        return bool(res.get('activated')) and not bool(res.get('ok'))
    except Exception:
        return False


def _browser_restart_units(units, instance=instances.MAIN) -> list:
    # om-browser.service Requires= display and session: restarting either propagates the restart to
    # om-browser.service, but `systemctl try-restart` returns as soon as the named units finish
    # unless om-browser.service is listed too — coming back before Chromium is ready. Listing it
    # awaits a running browser until ready while try-restart still leaves a stopped browser stopped.
    out = [unit for unit in units if unit != instance.slice]
    if (_DISPLAY in out or _SESSION in out) and _BROWSER not in out:
        out = [unit for unit in browser_units(instance) if unit in out or unit == _BROWSER]
    return out


def _browser_restart_command(units, instance=instances.MAIN):
    expanded = _browser_restart_units(units, instance)
    return 'sudo systemctl try-restart ' + ' '.join(expanded) if expanded else None


def browser_restart(changed, instance=instances.MAIN) -> dict | None:
    """What a release that changes OM Browser's code leaves running: {'state': 'pending' | 'not-running' |
    'unknown', 'loaded', 'units', 'running', 'command', 'detail'}, or None when it changes none of it. The command
    restarts the units that loaded a changed path (plus om-browser.service when display or session is restarted so
    try-restart waits until Chromium is ready), and with try-restart only those that run, so a stopped browser stays
    stopped. Never restarts anything itself."""
    instance = instances.resolve(instance)
    loaded = browser_loaded(changed, instance)
    if not loaded:
        return None
    units = [unit for unit in browser_units(instance) if any(unit in used for used in loaded.values())]
    try:
        running = browser_running()
    except Exception:                # a status problem never fails the release
        running = None
    restart = _browser_restart_units(units, instance)
    command = _browser_restart_command(restart, instance)
    out = {'loaded': sorted(loaded), 'units': units, 'command': command,
           'running': None if running is None else [unit for unit in running if unit in units]}
    if out['running'] == []:
        return dict(out, state='not-running', detail='not running; it loads the installed code when it starts')
    detail = ('runs' if running else 'may run') + ' the previous code until it restarts: ' + command
    import om_browser_download_cap as download_cap
    if any(u in download_cap.MAIN_BOUND_UNITS for u in restart) and browser_download_cap_blocks_restart():
        out['download_cap_blocked'] = True
        detail += (
            '; committed 2 GB download staging mount is not verified — recover or complete setup at a quiet point first ('
            + download_cap.QUIET_STOP_COMMAND + '; ' + download_cap.QUIET_PLAN_COMMAND + '; '
            + download_cap.QUIET_MIGRATE_COMMAND + '; ' + download_cap.QUIET_START_COMMAND + ')'
        )
    return dict(out, state='pending' if running else 'unknown', detail=detail)


def browser_restarts(changed) -> dict:
    """Report browser activation without changing running services."""
    report = browser_restart(changed)
    return {instances.MAIN.name: report} if report is not None else {}


def browser_controller_restart(instance, facts) -> dict:
    """Read-only controller age, independent of this install's diff or last transaction.

    A controller older than a mapped input or its promotion needs a quiet, explicit restart.
    The installed directory's ctime fences a start between staging and promotion. This is
    conservative: identical inputs, including identity-only promotions, can leave a restart pending.
    """
    instance = instances.resolve(instance)
    out = {'instance': instance.name, 'title': instance.title, 'unit': instance.unit('-controller'),
           'command': instance.command('restart --controller')}
    active, started = facts.get('active'), facts.get('started_at_unix')
    if active in ('inactive', 'failed'):
        return dict(out, state='not-running', detail='not running; the next start loads the installed inputs')
    def _with_cap_notice(report: dict) -> dict:
        if instance == instances.MAIN and report.get('state') in ('pending', 'unknown') and browser_download_cap_blocks_restart():
            report['download_cap_blocked'] = True
            report['detail'] = report['detail'] + '; committed 2 GB download staging mount is not verified — recover at a quiet point before restarting'
        return report
    if active != 'active' or not isinstance(started, (int, float)) or not math.isfinite(started) or started <= 0:
        return _with_cap_notice(dict(out, state='unknown', detail='controller process start time is unavailable'))
    try:
        # Required inputs missing from a damaged installation must never produce "current".
        for name in ('bin/om-browser-controller', 'lib/om_browser_ctl/server.py', 'browser/engine/engine.js'):
            if not (inst.DEST / name).is_file():
                raise ValueError('required controller input missing: ' + name)
        paths = [str(p.relative_to(inst.DEST)) for p in inst.DEST.rglob('*')
                 if '__pycache__' not in p.parts and p.is_file()]
        loaded = browser_loaded(paths, instance)
        inputs = [((inst.DEST / name).stat().st_mtime, name) for name, units in loaded.items()
                  if out['unit'] in units]
        if instance == instances.MAIN:
            policy = inst.BROWSER_POLICY
            policy_stat = policy.stat()
            if not stat.S_ISREG(policy_stat.st_mode):
                raise ValueError('installed browser policy is not a regular file')
            inputs.append((policy_stat.st_mtime, str(policy)))
        written, latest = max(inputs)
        promoted = inst.DEST.stat().st_ctime
        if not all(math.isfinite(t) for t in (written, promoted)):
            raise ValueError('invalid controller input timestamp')
    except (OSError, ValueError) as error:
        return _with_cap_notice(dict(out, state='unknown', detail='installed controller inputs unavailable (' + type(error).__name__ + ')'))
    pending = started < max(written, promoted)
    return _with_cap_notice(dict(out, state='pending' if pending else 'current', started_at_unix=started,
                inputs_written_at_unix=written, source_promoted_at_unix=promoted, latest_input=latest,
                detail='running controller predates installed inputs or their source promotion' if pending else
                       'running controller started after installed inputs and source promotion'))


def browser_controller_restarts() -> dict:
    """Main browser, using process timestamps from systemd; never connects to or restarts a controller."""
    try:
        import om_browser
        facts = om_browser.unit_facts([i.unit('-controller') for i in instances.INSTANCES.values()])
    except Exception:                # a status read must not fail a completed install
        facts = {}
    return {i.name: browser_controller_restart(i, facts.get(i.unit('-controller'), {}))
            for i in instances.INSTANCES.values()}


def browser_changes(changes, previous=None) -> list:
    """Include rendered viewer policy and inputs already promoted by a failed run."""
    paths = [c.subject for c in changes if c.cls in (SOURCE, RUNTIME_POLICY)
             or (c.cls == GENERATED_CONFIG and c.subject == str(inst.BROWSER_POLICY))]
    prior = (previous.changes if previous else None) or {}
    for cls in (SOURCE, RUNTIME_POLICY):
        paths.extend(prior.get(cls) or [])
    if str(inst.BROWSER_POLICY) in (prior.get(GENERATED_CONFIG) or []):
        paths.append(str(inst.BROWSER_POLICY))
    return paths


CONTROLLER_UNITS = {i.unit('-controller'): i for i in instances.INSTANCES.values()}


def _service_inputs(role, paths):
    """Source paths mapped to resident services and their activation owners."""
    if role != 'dev':
        return {}
    affected = {}
    for instance in instances.INSTANCES.values():
        for path, units in browser_loaded(paths, instance).items():
            for unit in units:
                if unit.endswith('.service'):
                    affected.setdefault(unit, set()).add(path)
    for unit, inputs in ((ORCA_UNIT, inst.ORCA_AFFECTING), ('om-hermes.service', inst.HERMES_AFFECTING),
                         (RELAY_UNIT, relay_inputs.KIT_INPUTS), (OM_COMMS_UNIT, OM_COMMS_AFFECTING)):
        matched = set(paths).intersection(inputs)
        if matched:
            affected[unit] = matched
    return {unit: sorted(inputs) for unit, inputs in affected.items()}


def _service_inventory(role):
    """Installed kit services for `role`, including those with their own activation procedure."""
    inventory = {name for name in inst.managed_units(role, templates=KIT / 'templates') if name.endswith('.service')}
    if role == 'dev':
        inventory.update((ORCA_UNIT, 'om-phone.service', 'om-orca-restart-report.service'))
    return inventory


def _service_facts(role):
    """Observe installed kit services, including the ones with their own activation procedure."""
    import om_browser
    inventory = _service_inventory(role)
    try:
        names = lane._observed_units(inventory)
    except lane.Unreadable:
        names = sorted(name for name in inventory if not name.endswith('@.service'))
    return om_browser.unit_facts(names)


def _controller_restart_status(instance):
    import om_browser

    socket_path = om_browser.paths().CONTROL_SOCKET if instances.current() == instance else instance.control_socket
    return om_browser.controller_status(path=socket_path)


def _controller_status_deferral(status, *, facts=None):
    try:
        control = status['control']
        if (status['source'] != 'socket' or 'unreachable' in status
                or (facts is not None and (not facts.get('main_pid')
                                           or status['controller']['pid'] != facts['main_pid']))):
            return 'live controller status unavailable'
        mode = control['mode']
        if mode != 'agents':
            return 'the controller is busy'
        if (control['lease'] is not None or control['credential_flow'] is not None
                or control.get('takeover_waiting') or control.get('resuming')
                or any(row['state'] == 'pending' for row in control['requests'])
                or any(row['state'] == 'pending' for row in status['auth_waits'])
                or status['downloads']['in_progress'] != 0):
            return 'the controller is busy'
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return 'live controller status unavailable'
    return None


def _controller_deferral(instance, facts):
    try:
        if instance == instances.MAIN:
            import om_browser_download_cap
            if not om_browser_download_cap.check_startup_mount(mountpoint=instance.downloads)['ok']:
                return 'the committed download staging mount is unavailable'
        status = _controller_restart_status(instance)
        return _controller_status_deferral(status, facts=facts)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return 'live controller status unavailable'


def _process_start(facts):
    started = facts.get('started_at_unix')
    return started if type(started) in (int, float) and math.isfinite(started) and started > 0 else None


def _carried_service_restarts(previous, role, resumed, *, tx_id=None, fresh_inputs=None):
    if previous is None or previous.role != role or not previous.services:
        return {}
    inventory = _service_inventory(role)
    carried = {}
    resumed_id = getattr(resumed, 'id', None) if resumed and not isinstance(resumed, bool) else None
    fresh_set = set(fresh_inputs) if fresh_inputs else set()
    for unit, result in previous.services.items():
        if not isinstance(unit, str) or not isinstance(result, dict) or not lane._in_inventory(unit, inventory):
            continue
        state = result.get('state')
        if resumed and state == 'restarted':
            state = 'current'
        since = result.get('required_since')
        if (state in ('deferred', 'failed', 'pending', 'manual')
                or (resumed and state in ('current', 'not-running'))) \
                and type(since) in (int, float) and math.isfinite(since):
            entry = {
                key: result[key]
                for key in ('inputs', 'previous_pid', 'staged_tx')
                if key in result
            }
            entry.update(state=state, required_since=since)
            if (tx_id and resumed_id and unit not in fresh_set
                    and entry.get('staged_tx') == resumed_id):
                # Persist inherited staging proof before the retry's first durable receipt when
                # no fresh inputs invalidate it.
                entry['staged_tx'] = tx_id
            carried[unit] = entry
    return carried


def _service_is_current(result, facts, started):
    since = result['required_since']
    earlier_pid = result.get('previous_pid')
    return started >= since or (earlier_pid and facts.get('main_pid') and facts['main_pid'] != earlier_pid
                                and started >= int(since))


def retained_broker_operation_ids(path=None, operations=None) -> set[str]:
    """Return broker operation IDs still referenced by an active release transaction receipt (#1177 a25.4, a26.2)."""
    import om_admin_store as st

    target = pathlib.Path(path) if path is not None else RECORD
    if not target.exists():
        return set()
    try:
        doc = json.loads(target.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return set()
    except (OSError, ValueError) as error:
        raise st.StoreError(f'release transaction receipt could not be read: {error}') from error
    if not isinstance(doc, dict):
        raise st.StoreError('release transaction receipt is malformed.')
    services = doc.get('services')
    if not isinstance(services, dict):
        return set()
    out: set[str] = set()
    pending_reqs: set[tuple[str, str]] = set()
    for svc in services.values():
        if not isinstance(svc, dict):
            continue
        op_id = svc.get('release_restart_op')
        if isinstance(op_id, str) and op_id.strip():
            out.add(op_id.strip())
        req = svc.get('release_restart_req')
        if isinstance(req, dict):
            tx_id = req.get('tx_id')
            attempt = req.get('attempt')
            if (isinstance(tx_id, str) and tx_id.strip()
                    and isinstance(attempt, int) and not isinstance(attempt, bool) and attempt > 0):
                pending_reqs.add((tx_id.strip(), f'attempt-{attempt}'))
    if pending_reqs and isinstance(operations, dict):
        for ident, row in operations.items():
            if not isinstance(row, dict):
                continue
            src = row.get('source')
            if not isinstance(src, dict) or src.get('kind') != 'release-install':
                continue
            if (src.get('id'), src.get('unit')) in pending_reqs:
                out.add(ident)
    return out


def activate_changed_services(tx, changes, resumed, *, only=None):
    """Keep deferred or failed changes in the existing transaction receipt across installs."""
    import om_browser
    cutoff = iso_now().timestamp()
    if only is None:
        resumed_inputs = _service_inputs(tx.role, browser_changes([], resumed))
        fresh_inputs = _service_inputs(tx.role, browser_changes(changes))
        resumed_id = getattr(resumed, 'id', None) or None
        resumed_services = getattr(resumed, 'services', None) or {}

        def _stage_entry(unit_name, unit_inputs):
            entry = {'state': 'pending', 'required_since': cutoff, 'inputs': list(unit_inputs), 'staged_tx': tx.id}
            tx.services[unit_name] = entry

        for unit, inputs in resumed_inputs.items():
            prev = tx.services.get(unit)
            resumed_entry = resumed_services.get(unit)
            resumed_staged = (
                isinstance(resumed_entry, dict)
                and bool(resumed_id)
                and resumed_entry.get('staged_tx') == resumed_id
            )
            if prev is None or not resumed_staged:
                _stage_entry(unit, inputs)
            else:
                # Stamp inherited staged entry with this retry's tx.id before saving so a
                # subsequent retry after a late record-phase failure preserves the cutoff (a3.2).
                prev['staged_tx'] = tx.id
        for unit, inputs in fresh_inputs.items():
            merged_inputs = sorted(set(resumed_inputs.get(unit, ())).union(inputs))
            _stage_entry(unit, merged_inputs)
    owners = CONTROLLER_UNITS
    if tx.services:
        tx.save()
    try:
        facts = _service_facts(tx.role)
    except (OSError, ValueError):
        facts = {}

    for unit in owners:
        result = tx.services.get(unit)
        if (result is None or (only is not None and unit not in only)
                or result.get('state') in ('restarted', 'current', 'not-running')
                or type(result.get('required_since')) not in (int, float)):
            continue
        before = facts.get(unit, {})
        started = _process_start(before)
        instance = owners[unit]
        if before.get('active') in ('inactive', 'failed') or before.get('load') == 'not-found':
            result.update(state='not-running')
            tx.save()
            continue
        if before.get('active') != 'active' or started is None or not before.get('main_pid'):
            result.update(state='deferred', detail='service process could not be verified')
            tx.save()
            continue
        if _service_is_current(result, before, started):
            result.pop('detail', None)
            result.update(state='current')
        elif tx.config_reconciled is False:
            result.update(state='deferred', detail='managed configuration has drift')
        elif reason := _controller_deferral(instance, facts.get(instance.unit('-controller'), {})):
            result.update(state='deferred', detail=reason)
        else:
            # Record possible effects before asking systemd.
            attempted = [unit]
            tx.phases[-1].setdefault('restarted_units', []).extend(attempted)
            result['previous_pid'] = before['main_pid']
            tx.save()
            rc, _ = capture(['systemctl', 'try-restart', unit], timeout=180)
            try:
                observed = om_browser.unit_facts(attempted)
            except (OSError, ValueError):
                observed = {}
            facts.update(observed)
            after = observed.get(unit, {})
            if (rc == 0 and after.get('active') == 'active' and after.get('main_pid')
                    and after['main_pid'] != before['main_pid'] and _process_start(after) is not None):
                result.pop('detail', None)
                result.update(state='restarted')
            else:
                result.update(state='failed', detail='restart could not be verified')
        tx.save()

    if only is not None:
        return
    # Relay, comms, Hermes and Orca use separate activation procedures.
    # Report other mapped browser services that still need their separate activation.
    delegated = {RELAY_UNIT, OM_COMMS_UNIT, ORCA_UNIT, 'om-hermes.service'}
    for unit in tx.services.keys() - owners.keys():
        result = tx.services[unit]
        observation = facts.get(unit, {})
        started = _process_start(observation)
        if unit in delegated:
            result['state'] = 'separate'
        elif observation.get('active') in ('inactive', 'failed') or observation.get('load') == 'not-found':
            result['state'] = 'not-running'
        elif started is not None and _service_is_current(result, observation, started):
            result['state'] = 'current'
        else:
            import om_browser_download_cap as download_cap
            if unit in download_cap.MAIN_BOUND_UNITS and browser_download_cap_blocks_restart():
                detail = 'recover the download staging mount at a quiet point before activation'
            else:
                detail = 'at a quiet point run ' + _browser_restart_command([unit])
            result.update(state='manual', detail=detail)
            if observation.get('main_pid'):
                result.setdefault('previous_pid', observation['main_pid'])

    install_started = datetime.fromisoformat(tx.started_at).timestamp()
    for unit, observation in facts.items():
        if observation.get('active') in ('active', 'activating', 'reloading'):
            started = _process_start(observation)
            tx.services.setdefault(unit, {})['stale'] = None if started is None else started < int(install_started)


def _record_controller_activation(tx, *, only=None):
    for unit, instance in CONTROLLER_UNITS.items():
        if only is not None and unit not in only:
            continue
        service = tx.services.get(unit, {})
        controller = tx.browser_controllers.get(instance.name)
        if service.get('state') != 'restarted':
            continue
        if controller:
            controller.update(state='current', detail='release verified a new controller process')
        browser = tx.browsers.get(instance.name)
        if not browser or browser.get('state') not in ('pending', 'unknown'):
            continue
        remaining = [name for name in browser.get('restart_units', browser['units']) if name != unit]
        browser.update(restart_units=remaining, command=_browser_restart_command(remaining, instance))
        if not set(remaining).intersection(browser['running'] if browser['running'] is not None else remaining):
            browser.update(state='restarted', detail='release verified a new controller process')


def _service_lines(tx):
    lines = []
    for unit, service in sorted(tx.services.items()):
        if service.get('state') == 'restarted':
            lines.append('✓ Restarted service ' + unit)
        if service.get('state') in ('deferred', 'failed', 'pending'):
            lines.append('⚠ Service restart ' + service['state'].upper() + ' ' + unit
                         + (' (' + service['detail'] + ')' if service.get('detail') else ''))
        if service.get('state') == 'manual':
            lines.append('⚠ Service activation pending ' + unit + ' (' + service['detail'] + ')')
        if service.get('stale'):
            lines.append('⚠ Stale service ' + unit + ' (started before this install)')
        elif 'stale' in service and service['stale'] is None:
            lines.append('⚠ Service start time UNKNOWN ' + unit)
    return lines


def _relay_properties() -> dict:
    rc, out = capture(['systemctl', 'show', '--all',
                       '--property=ActiveState,SubState,InvocationID,MainPID,ExecMainStartTimestampMonotonic,'
                       'FragmentPath,DropInPaths,NeedDaemonReload', RELAY_UNIT])
    if rc:
        raise ValueError('systemd could not report the relay unit')
    return dict(line.split('=', 1) for line in out.splitlines() if '=' in line)


def _relay_fragment_loaded(props) -> None:
    if props.get('FragmentPath') != str(relay_inputs.UNIT_FILE):
        raise ValueError('systemd did not report the installed relay unit as its loaded fragment')
    if props.get('DropInPaths') != '':
        raise ValueError('systemd could not confirm the relay unit has no overrides')
    if props.get('NeedDaemonReload') != 'no':
        raise ValueError('systemd could not confirm the installed relay unit is loaded'
                         ' (run sudo systemctl daemon-reload first)')


def _relay_preflight(previous) -> dict:
    """Keep the pre-mutation identity even if a promotion or reload is interrupted."""
    prior = previous.relay_transition if previous and previous.role == 'dev' else None
    if prior is not None and (not isinstance(prior, dict) or 'fence' not in prior):
        return {'before': None, 'changed': False, 'uncertain': True, 'fence': None}
    prior = prior or {}
    try:
        before = relay_inputs.digest(inst.DEST, relay_inputs.UNIT_FILE)
    except (OSError, ValueError):
        before = None
    uncertain = before is None or prior.get('uncertain', False)
    if before is not None:
        try:
            _relay_fragment_loaded(_relay_properties())
        except (OSError, ValueError):
            uncertain = True
    earlier = prior.get('before')
    # Two known digests establish a change even if a retry installs the first one again.
    changed = prior.get('changed', False) or (earlier is not None and before is not None and earlier != before)
    return {'before': before or earlier, 'changed': changed, 'uncertain': uncertain, 'fence': prior.get('fence')}


def _close_relay_transition(tx, installed) -> tuple[int, bool]:
    """Return the latest untrusted start time on this boot, in systemd's clock."""
    boot = lane._boot_id()
    transition = tx.relay_transition
    fence = transition['fence']
    if fence is not None and (not isinstance(fence, dict) or type(fence.get('monotonic_us')) is not int
                              or not relay_inputs.valid_invocation(str(fence.get('boot_id')))
                              or type(fence.get('changed')) is not bool or fence['monotonic_us'] <= 0):
        transition['uncertain'] = True
    before = transition['before']
    changed = transition['changed'] or (before is not None and before != installed)
    if changed or transition['uncertain']:
        # Promotion and the synchronous daemon-reload are now complete. The
        # manager timestamps ExecStart before forking the Type=simple main process.
        fence = {'boot_id': boot, 'monotonic_us': time.monotonic_ns() // 1000, 'changed': changed}
    tx.relay_transition = {'fence': fence}
    tx.save()
    return (fence['monotonic_us'], fence['changed']) if fence and fence['boot_id'] == boot else (0, False)


def _relay_invocation() -> tuple[str, str, int] | None:
    props = _relay_properties()
    if props.get('ActiveState') == 'inactive' and props.get('MainPID') == '0':
        return None
    _relay_fragment_loaded(props)
    invocation, pid = props.get('InvocationID', ''), props.get('MainPID', '')
    started = props.get('ExecMainStartTimestampMonotonic', '')
    if (props.get('ActiveState') != 'active' or props.get('SubState') != 'running'
            or not relay_inputs.valid_invocation(invocation)
            or any(not value.isascii() or not value.isdecimal() or value.startswith('0')
                   for value in (pid, started))):
        raise ValueError('systemd did not report the current relay process and start time')
    return invocation, pid, int(started)


def _relay_startup(uid, invocation) -> str | None:
    startup = relay_inputs.read_startup(relay_inputs.RUNTIME, uid, *invocation[:2])
    if _relay_invocation() != invocation:
        raise ValueError('the relay process changed during startup evidence readback')
    return startup


def relay_retry(tx):
    """Retry the exact Cut even when another release has appeared."""
    import om_kit
    if str(tx.to_version).startswith('0.'):
        if om_kit.RELEASE_TAG_RE.fullmatch('v' + tx.to_version) and om_kit.SHA1.fullmatch(str(tx.source_commit)):
            return f'sudo omctl host update apply --tag v{tx.to_version} --commit {tx.source_commit}'
        return 'omctl host update status to identify the release before retrying'
    return 'sudo omctl host update apply --no-pull'


def restart_relay(tx) -> dict:
    """Compare verified installed inputs with those observed by the active invocation at startup."""
    from om_redact import sanitize
    stopped = {'state': 'not-running', 'detail': 'not running; it loads the installed code when it starts'}
    accepted = False
    try:
        rc, out = capture(['systemctl', 'is-active', RELAY_UNIT])
        inactive = (rc, out) in ((3, 'inactive'), (3, 'failed'), (4, 'unknown'))
        if rc and not inactive:
            raise ValueError('systemd could not determine whether the relay is running')
        try:
            installed = relay_inputs.digest(inst.DEST, relay_inputs.UNIT_FILE)
            cutoff, changed = _close_relay_transition(tx, installed)
        except (OSError, ValueError):
            if not inactive:
                raise
        if inactive:
            return stopped
        invocation = _relay_invocation()
        if invocation is None:
            return stopped
        uid = pwd.getpwnam('om-telegram').pw_uid
        startup = _relay_startup(uid, invocation)
        if startup is None:
            why = 'adopting relay startup evidence'
        elif startup != installed:
            why = 'installed relay inputs differ from startup'
        elif invocation[2] > cutoff:
            return {'state': 'current', 'detail': 'already runs the installed relay inputs'}
        elif changed:
            why = 'relay startup crossed an installed-input transition'
        else:
            raise ValueError('could not verify when the relay started relative to an unverified install transition')
        # The lane needs to undo a possible forward effect even if readback is missed.
        tx.phases[-1]['restarted_units'] = [RELAY_UNIT]
        tx.save()
        # If the unit stopped meanwhile, try-restart leaves it stopped.
        rc, out = capture(['systemctl', 'try-restart', RELAY_UNIT], timeout=RELAY_RESTART_TIMEOUT)
        if rc:
            raise ValueError('the restart failed (' + (out.splitlines() or [''])[0][:160] + ')')
        accepted = True
        # Type=simple completes the job at fork. Allow one short startup grace
        # before checking for a new process and its atomically published receipt.
        time.sleep(0.25)
        after = _relay_invocation()
        if after is None:
            return stopped
        if after[0] == invocation[0] or after[2] <= max(invocation[2], cutoff):
            raise ValueError('systemd has not shown a new relay invocation')
        if _relay_startup(uid, after) != installed:
            raise ValueError('the new relay invocation has no matching startup evidence yet')
        return {'state': 'restarted', 'detail': why}
    except Exception as error:          # A relay problem never fails the release.
        state, action = ('pending', relay_retry(tx)) if accepted else ('failed', RELAY_RESTART)
        return {'state': state, 'detail': sanitize(str(error)[:160] + '; run ' + action)[0]}


def _unit_started(unit: str) -> float | None:
    rc, out = capture(['systemctl', 'show', '--property=ActiveEnterTimestamp', '--value', '--timestamp=unix', unit])
    out = out.strip()
    if rc != 0 or not out.startswith('@'):
        return None
    try:
        return float(out[1:])
    except ValueError:
        return None


def _paths_written(paths) -> float | None:
    times = []
    for path in paths:
        try:
            times.append(path.stat().st_mtime)
        except OSError:
            pass
    return max(times) if times else None


def restart_om_comms(changed, *, upgraded=False, resumed=False) -> dict:
    """Try-restart a running resident `om-comms.service` after daemon-reload when its code or unit changed.

    Never starts a stopped unit and never fails the release; seeds its cursor from the existing
    `comms.ndjson` ring on restart so no events are duplicated or lost.
    """
    from om_redact import sanitize
    try:
        if capture(['systemctl', 'is-active', OM_COMMS_UNIT])[0] != 0:
            return {'state': 'not-running', 'detail': 'not running; it loads the installed code when it starts'}
        started, written = _unit_started(OM_COMMS_UNIT), _paths_written(OM_COMMS_CODE)
        touched = sorted(set(changed) & OM_COMMS_AFFECTING)
        if started is not None and written is not None:
            stale, why = started < written, 'it started before the installed comms tailer code was written'
        else:
            stale = bool(touched or resumed)
            why = ('this release changed ' + ', '.join(touched) if touched else
                   'this run resumes a failed release')
        if not stale:
            return {'state': 'current', 'detail': 'already runs the installed code'}
        rc, out = capture(['systemctl', 'try-restart', OM_COMMS_UNIT], timeout=OM_COMMS_RESTART_TIMEOUT)
        if rc != 0:
            return {'state': 'failed', 'detail': sanitize('the restart failed (' + (out.splitlines() or [''])[0][:160]
                                                          + '); run ' + OM_COMMS_RESTART)[0]}
        return {'state': 'restarted', 'detail': why}
    except Exception as e:
        return {'state': 'failed', 'detail': sanitize(type(e).__name__ + ': ' + str(e)[:160] + '; run '
                                                      + OM_COMMS_RESTART)[0]}


def plan(role, *, scope=frozenset()) -> ReleasePlan:
    """Everything `apply` would do, computed without changing the machine.

    The default plan is local: its package facts come from the local pacman database
    and the current sync database (pacman -T, -S --print, -Qu), never a refresh. Network discovery of the newest tool and
    Orca versions belongs to a selected maintenance part, and each part asks only
    about what it would install.
    """
    inst.require_docker_free_kit(KIT, role)
    scope = for_role(scope, role)
    import om_kit
    import om_orca
    import om_project_contract as contract
    changes = source_changes()
    orca_active = capture(['systemctl', 'is-active', ORCA_UNIT])[0] == 0 if role == 'dev' else False
    policy, findings = {}, []
    if role == 'dev':
        changes += config_changes(role)
        prospective = inst.dev_config_document()
        try:
            policy = om_orca.policy_state(prospective)
        except (OSError, ValueError, KeyError) as e:
            policy = {'state': 'NOT_TESTED', 'detail': type(e).__name__}
        # Against the policy this release will write, so a config-derived change is
        # visible in the plan and staged on the same run that introduces it.
        if inst.dropins_drifted(prospective) and not any(c.cls == RUNTIME_POLICY for c in changes):
            changes.append(Change(RUNTIME_POLICY, 'orca-serve.service.d', 'reconcile',
                                  'generated drop-ins differ from the policy this release writes',
                                  ('workspace_policy_reconcile',)))
        try:
            findings = contract.inspect(policy=policy)
        except (OSError, ValueError, KeyError) as e:
            findings = [contract.finding('workspace', contract.NOT_TESTED, 'contract not inspectable: ' + type(e).__name__)]
    for c in changes:
        if c.cls == RUNTIME_POLICY and c.action in ('install', 'rewrite', 'remove'):
            c.requires = ('workspace_policy_generation',)
    import om_machine_update
    # Local facts only: the current sync database and the tools' own files.
    try:
        found = om_machine_update.missing_components(KIT, role)
    except (OSError, ValueError) as e:
        # Unknown, never "nothing missing": the plan says so and --missing installs nothing.
        found = {'packages': [], 'targets': [], 'tools': [], 'conflicts': [], 'package_blocked': None,
                 'not_inspectable': ['the declared components (' + str(e)[:160] + ')']}
    missing = found['packages']
    resolved = None
    drift = []
    if scope:
        resolved = om_machine_update.plan(KIT, role, strict=False, scope=scope)
        if role == 'dev':
            import om_toolchain
            owned = ((om_machine_update.SYSTEM_TOOLS if SYSTEM in scope else ())
                     + (om_machine_update.ORCA_TOOLS if ORCA in scope else ()))
            drift = [r for r in om_toolchain.drifted(om_toolchain.compare(
                KIT, installed_kit=om_kit.installed_release()['version'])) if r['tool'] in owned]
        if SYSTEM in scope:
            changes.append(Change(MAINTENANCE, 'pacman -Syu --needed', 'apply',
                                  str(len(resolved['packages'])) + ' role packages'))
        for tool, version in resolved['tools'].items():
            changes.append(Change(MAINTENANCE, tool, 'apply', str(version)))
        for part, detail in sorted(resolved.get('blocked', {}).items()):
            changes.append(Change(MAINTENANCE, part, 'blocked', detail))
    engine, browser, browsers = {}, None, {}
    if role == 'dev':
        changes += hermes_changes(changes)
        try:
            engine = om_machine_update.browser_engine_state(KIT)
        except (OSError, ValueError) as e:
            engine = {'state': 'unknown', 'detail': type(e).__name__}
    if scope and resolved and resolved.get('hermes') and resolved['hermes'].get('action') not in ('update',):
        changes.append(Change(MAINTENANCE, 'hermes', resolved['hermes'].get('action', 'skip'),
                              str(resolved['hermes'].get('detail') or '')))
    pending = om_machine_update.release_pending()
    previous = Transaction.load()
    version, commit = checkout_version(), source_sha()
    resume = (
        previous.id
        if previous and previous.role == role and previous.status in ('failed', 'running') and previous.to_version == version
        else None
    )
    if role == 'dev':
        paths = browser_changes(changes, previous if resume else None)
        browsers = browser_restarts(paths)
        browser = browsers.get(instances.MAIN.name)
    return ReleasePlan(role, om_kit.installed_release()['version'], version, commit, changes, findings,
                       orca_active, policy, missing, resolved, drift, pending, resume, scope, missing_components=found,
                       browser_engine=engine, browser=browser, browsers=browsers)


CLASS_NAMES = {SOURCE: 'Source', GENERATED_CONFIG: 'Generated config', RUNTIME_POLICY: 'Runtime policy',
               HERMES: 'OM Hermes', MAINTENANCE: 'Maintenance'}
# Every section of the plan puts its values in one column, so the eye can run down it.
_VALUE_AT = 21
# More files than this sharing one action are listed as one wrapped run of names.
_LISTED = 8


def _row(label, value, indent=2) -> str:
    return ' ' * indent + label.ljust(_VALUE_AT) + ' ' + value


def _change_lines(rows, width=96) -> list:
    """The changes of one class: one line each, or, when many files share an action and
    none carries a detail, that action once and the names wrapped under each other, to
    the terminal's width when styled (so the report is not folded a second time)."""
    import textwrap
    out = []
    for action in dict.fromkeys(c.action for c in rows):
        same = [c for c in rows if c.action == action]
        if len(same) > _LISTED and not any(c.detail for c in same):
            names = '  '.join(c.subject for c in same)
            head = '    ' + (action + ' (' + str(len(same)) + ')').ljust(14)
            out += textwrap.wrap(names, width=width, initial_indent=head, subsequent_indent=' ' * len(head),
                                 break_long_words=False, break_on_hyphens=False)
            continue
        out += ['    ' + c.action.ljust(12) + '  ' + c.subject + ('  (' + c.detail + ')' if c.detail else '')
                for c in same]
    return out


def render_plan(p: ReleasePlan, applying=False, style=None) -> str:
    """The plan as text. `applying` is the copy `apply` prints before it starts, which
    drops the read-only footer instead of editing it out of the finished text."""
    import om_project_contract as contract
    from omctl.style import PLAIN, decorate
    lines = ['OS RELEASE PLAN' + (' (with machine maintenance: ' + scope_name(p.scope) + ')' if p.scope else ''), '',
             'Checkout', _row('Installed', str(p.from_version or 'unknown')),
             _row('Candidate', p.to_version + (' @ ' + p.source_sha if p.source_sha else '')), '', 'Changes']
    for cls in CLASSES:
        rows = p.by_class(cls)
        if cls == MAINTENANCE and not p.scope:
            lines.append(_row(CLASS_NAMES[cls], 'not requested')); continue
        if not rows:
            lines.append(_row(CLASS_NAMES[cls], 'unchanged')); continue
        lines.append(_row(CLASS_NAMES[cls], str(len(rows)) + (' change' if len(rows) == 1 else ' changes')))
        lines += _change_lines(rows, style.width if style and not style.plain else 96)
    mc = p.missing_components or {}
    if mc.get('packages') or mc.get('tools') or mc.get('conflicts') or mc.get('not_inspectable'):
        if mc.get('packages'):
            lines.append('  missing packages: ' + ' '.join(mc['packages'])
                         + (' (' + mc['package_blocked'] + ')' if mc.get('package_blocked') else
                            ' (installs ' + ', '.join(mc.get('targets') or []) + '; nothing installed changes)'))
        if mc.get('tools'):
            lines.append('  missing tools: ' + ', '.join(mc['tools']) + ' (at the reviewed pins)')
        for line in mc.get('conflicts') or []:
            lines.append('  not installed: ' + line)
        for line in mc.get('not_inspectable') or []:
            lines.append('  not inspectable: ' + line)
        if (mc.get('packages') and not mc.get('package_blocked')) or mc.get('tools'):
            lines.append('  install them: sudo omctl host update apply --missing')
    if p.pin_review_pending:
        from omctl.registry import PINS_UNAVAILABLE
        lines.append('  ' + PINS_UNAVAILABLE)
    if p.role == 'dev':
        s = contract.summary(p.findings)
        blocking = p.blocking()
        lines += ['', 'Workspace contract',
                  _row('Layout', s['layout']), _row('Authority', s['authority']),
                  _row('Runtime policy', s['runtime_policy']),
                  _row('Blocking findings', str(len(blocking)) if blocking else 'none for this transaction')]
        for f in blocking:
            lines.append('    ' + f.status + ' ' + f.id + ': ' + f.detail)
        lines += ['', 'Runtime', _row('Orca', 'running' if p.orca_active else 'not running'),
                  _row('Restart during apply', 'YES (the Orca part; DRAINED)' if p.restarts_orca() else 'NO'),
                  _row('Policy after apply', 'PENDING ACTIVATION' if p.policy_pending_after_apply()
                       else 'current' if p.policy.get('state') in ('CURRENT', 'STOPPED', None)
                       else str(p.policy.get('state')))]
        engine = p.browser_engine or {}
        if engine.get('state') in ('install', 'current', 'unknown'):
            lines.append(_row('Browser engine', {'install': 'install ' + str(engine.get('ident')) + ' (its lock changed; '
                                                 'a clean install of the lock as the owner, no scripts, no dev dependencies)',
                                                 'current': 'current (' + str(engine.get('ident')) + ')'}
                              .get(engine['state'], 'not inspectable (' + str(engine.get('detail')) + ')')))
        browser = p.browser or {}
        if browser.get('state') in ('pending', 'unknown'):
            loaded = browser.get('loaded') or []
            lines.append(_row('OM Browser', ('runs' if browser['state'] == 'pending' else 'may run')
                              + ' the previous code after apply until it restarts (it loaded '
                              + ', '.join(loaded[:3]) + (' …' if len(loaded) > 3 else '') + '); nothing restarts it'))
            if browser.get('download_cap_blocked'):
                import om_browser_download_cap as download_cap
                lines.append(_row('', 'recover committed 2 GB download staging mount first at a quiet point: '
                                  + download_cap.QUIET_STOP_COMMAND + '; ' + download_cap.QUIET_PLAN_COMMAND
                                  + '; ' + download_cap.QUIET_MIGRATE_COMMAND + '; '
                                  + download_cap.QUIET_START_COMMAND))
            else:
                lines.append(_row('', 'when ready: ' + browser['command']))
    if p.scope:
        lines += ['', 'MACHINE MAINTENANCE (after the release): ' + scope_name(p.scope)]
        for tool, version in p.maintenance['tools'].items():
            lines.append('  ' + tool.ljust(12) + str(version))
        for part, detail in sorted(p.maintenance.get('blocked', {}).items()):
            lines.append('  ' + part.ljust(12) + 'BLOCKED: ' + detail)
        for r in p.toolchain_drift:
            lines.append('  ' + r['tool'].ljust(12) + 'installed ' + str(r['installed'] or 'absent') + ', reviewed ' + str(r['reviewed']))
        if ORCA in p.scope:
            lines.append('  Orca drain required: ' + ('YES (DRAINED)' if p.orca_active else 'no, service not running'))
        elif p.role == 'dev':
            lines.append('  Orca keeps running: new sessions resolve the updated owner tools.')
    if p.resume_of:
        lines += ['', 'Previous release transaction ' + p.resume_of + ' did not complete; apply resumes reconciliation.']
    if not applying:
        lines += ['', 'No changes made.']
    return decorate('\n'.join(lines), style or PLAIN)


# ---------- applying ----------

def transaction_lock(role):
    """One lock for release application, maintenance and recovery.

    On dev that is Orca's management lock, so a release cannot interleave with a
    lifecycle change or the protected Orca updater; it is reentrant within the
    process, so the composed maintenance re-enters it. Taken after every re-exec:
    om_core.lock's descriptor does not survive an execv.
    """
    if role == 'dev':
        from om_orca_update import management
        return management()
    raise ValueError('Unsupported release role.')


def _format_rollback_holds(blocked, *, limit: int = 3) -> str:
    items = [i for i in blocked if isinstance(i, dict)] if isinstance(blocked, list) else []
    parts = [(f"{p}: {r}" if (p := str(i.get('path') or '').strip()) else r)
             for i in items[:limit] for r in (' '.join(str(i.get('reason') or 'held').split()),)]
    return '; '.join(parts + ([f'+{len(items) - limit} more'] if len(items) > limit else [])) or 'held'


def _incomplete_rollback_holds(retention) -> list:
    blocked = retention.get('blocked') if isinstance(retention, dict) else None
    return [dict(i) for i in blocked if isinstance(i, dict) and i.get('incomplete') and i.get('path')] if isinstance(blocked, list) else []


def record_rollback_retention(tx, installed, rollback, *, save_tx=True):
    """Post-acceptance cleanup under the caller's release lock."""
    import om_retention
    try:
        report = om_retention.prune_rollbacks(tx, installed, rollback)
        result = {
            'removed': [row['path'] for row in report['removed']],
            'bytes_removed': report['bytes_removed'],
            'blocked': report['blocked'],
        }
    except (Exception, KeyboardInterrupt) as error:
        result = {'removed': [], 'bytes_removed': 0,
                  'blocked': _incomplete_rollback_holds(tx.rollback_retention) + [{'reason': type(error).__name__}]}
    attempts = tx.rollback_retention
    tx.rollback_retention = result
    msgs = []
    if save_tx:
        try:
            tx.save()
        except (Exception, KeyboardInterrupt) as error:
            tx.rollback_retention = attempts
            msgs.append('⚠ Could not record rollback retention (' + type(error).__name__ + ').')
    if result['blocked']:
        n = len(result['removed'])
        msgs.append('⚠ ' + (f'Rollback retention partially held ({n} removed): ' if n else 'Rollback retention held: ')
                    + _format_rollback_holds(result['blocked']))
    for msg in msgs:
        try:
            echo(msg, file=sys.stderr)
        except Exception:
            pass


def reconcile_retired_config(role, *, candidates=None) -> dict:
    """Reconcile ledger entries the current kit no longer generates for `role`.

    Unedited files are removed and forgotten; already-absent entries are forgotten;
    hand-edited files are offered under owner-terminal REPLACE as removals and kept
    (both file and ledger entry) on decline.
    """
    import om_manage
    if not om_manage.STATE.exists():
        return {'removed': [], 'forgotten': [], 'retained': []}
    ledger = json.loads(om_manage.STATE.read_text())
    if not isinstance(ledger, dict) or not ledger:
        return {'removed': [], 'forgotten': [], 'retained': []}
    active = active_managed_paths(role, ledger=ledger)
    results = {'removed': [], 'forgotten': [], 'retained': []}
    reserved = {path for path in ledger if _reserved_retirement_file(role, path)
                and (candidates is None or path in candidates)}
    retired = bool(reserved) and _docker_retirement_complete()
    for path in sorted(ledger):
        if candidates is not None and path not in candidates:
            continue
        if path in reserved:
            if retired and managed_retire_diff(inst.RETIRED_DOCKER_DAEMON, None) == 'forget':
                outcome = om_manage.managed_retire(path, absent_only=True)
                if outcome in results:
                    results[outcome].append(path)
            continue
        if path in active:
            continue
        outcome = om_manage.managed_retire(path)
        if outcome in results:
            results[outcome].append(path)
    return results


def reconcile_config(role, *, effect=None):
    """Generated configuration, through the drift-aware managed writers."""
    import om_manage
    if role not in ROLES:
        raise ValueError('Unknown machine role: ' + role)
    # The plan omits apply-time writers, and even equal content can be rewritten.
    # Until every writer reports its effects, completion cannot prove no change.
    if effect is not None:
        effect.update(known=False, changed=True)
    # Snapshot ledger keys before active writers run so a path freshly written during
    # this pass is never mistaken for a retired entry.
    pre_existing = set(json.loads(om_manage.STATE.read_text())) if om_manage.STATE.exists() else set()
    inst.configure_editor()
    inst.configure_theme()
    inst.write_sudoers('/etc/sudoers.d/20-om-owner')
    handled = set()
    prev_handled = inst._STALE_HANDLED
    inst._STALE_HANDLED = handled
    try:
        inst.dev_configure()
    finally:
        inst._STALE_HANDLED = prev_handled
    remaining = pre_existing - handled
    if remaining:
        return reconcile_retired_config(role, candidates=remaining)


def installed_pod_capacity_drift():
    """Read back caps as the Pod owner after releasing the installed delivery policy."""
    from om_browser_agents import bounded_output
    from om_core import pod_bin
    from om_delivery_policy import pod_capacity_drift, read_policy
    from om_pod_reads import LIMIT, successful_status

    try:
        policy = read_policy(inst.DEST / 'templates/delivery-policy.json')
    except (OSError, ValueError, RecursionError):
        return 'Installed delivery policy unavailable or invalid'
    command = as_owner(['/usr/bin/env', '-i', 'HOME=' + str(HOME), 'PATH=/usr/local/bin:/usr/bin',
                        pod_bin(HOME), 'config', '--json'])
    try:
        rc, output, _ = bounded_output(command, limit=LIMIT, timeout=5)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 'Effective Pod configuration unavailable'
    return pod_capacity_drift(policy, successful_status(rc, output))


class ReplaceBatchError(ValueError):
    """Structured REPLACE batch failure carrying exact per-path applied/rollback/effect receipts."""
    def __init__(self, code: str, message: str, *, applied=(), rollbacks=None, native_effects=None,
                 required_effects=(), intents=None, partial: bool = False):
        super().__init__(message)
        self.code = code
        self.applied = list(applied)
        self.rollbacks = dict(rollbacks or {})
        self.native_effects = dict(native_effects or {})
        self.intents = dict(intents or {})
        self.required_effects = list(required_effects)
        self.partial = bool(partial)


def _replace_targets(role: str, ledger: dict) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Read-only exact managed-file targets factored from the real REPLACE writers for `role`."""
    docs = generated_documents(role)
    orca_retired: dict[str, set[str]] = {}
    if role == 'dev':
        import om_hermes
        import om_orca
        # Fail closed if host memory cannot be read for a managed slice that is tracked on disk.
        try:
            visible_memory_gib()
        except (OSError, ValueError) as error:
            templates = KIT / 'templates'
            slice_paths = {'/etc/systemd/system/om-workloads.slice'} | {
                p for p in inst.browser_documents(templates, visible_gib=16) if p.endswith('.slice')
            }
            tracked = [p for p in sorted(slice_paths) if p in ledger or pathlib.Path(p).exists()]
            if tracked:
                raise ValueError('Managed memory slice target(s) cannot be rendered safely ('
                                 + str(error) + '): ' + ', '.join(tracked)) from None
        docs.update(inst.shells_target())
        ini_path, ini_text = inst.php_ini_target()
        docs[str(ini_path)] = ini_text
        docs.update(om_hermes.managed_targets(ledger))
        orca_docs, orca_retired = om_orca.replace_targets(ledger)
        docs.update(orca_docs)
    return docs, orca_retired


def _live_effects_for_entries(entries: list[dict], role: str) -> tuple[list[str], list[str]]:
    """Deterministic (human live_effects, machine required_effect_keys) disclosed on the REPLACE card."""
    import om_orca
    effects: list[str] = []
    required: list[str] = []

    def add(label: str, key: str | None = None):
        if label not in effects:
            effects.append(label)
        if key and key not in required:
            required.append(key)

    orca_unit = str(om_orca.UNIT) if role == 'dev' else None
    orca_drop_dir = om_orca.DROP if role == 'dev' else None
    need_daemon_reload = False
    need_udev_reload = False
    need_orca_verify = False
    for entry in entries:
        path, kind = entry['path'], entry['kind']
        target_path = pathlib.Path(path)
        if kind == 'replace':
            if path in ('/etc/sudoers.d/10-om-editor', '/etc/sudoers.d/20-om-owner'):
                add('validate ' + path + ' with visudo', 'visudo:' + path)
            elif path == inst.SYSCTL:
                add('apply sysctl keys from ' + path + ' (scoped --load)', 'sysctl:' + path)
            elif orca_unit is not None and path == orca_unit:
                need_daemon_reload = True
                need_orca_verify = True
            elif path.startswith(str(inst.SYSTEMD_DIR) + '/'):
                need_daemon_reload = True
            elif path.startswith('/etc/udev/rules.d/'):
                need_udev_reload = True
        elif kind == 'retire':
            if orca_drop_dir is not None and target_path.parent == orca_drop_dir and target_path.name in om_orca.RETIRED_ORCA_DROPINS:
                need_daemon_reload = True
                need_orca_verify = True
            elif (target_path.parent == inst.SYSTEMD_DIR
                  and target_path.name.startswith('om-')
                  and target_path.name.endswith(inst.STALE_UNIT_SUFFIXES)):
                suffix = ' (including all template instances)' if '@.' in target_path.name else ''
                add('stop and disable retired unit ' + target_path.name + suffix,
                    'unit-stop-disable:' + target_path.name)
                need_daemon_reload = True
            elif path.startswith(str(inst.SYSTEMD_DIR) + '/'):
                need_daemon_reload = True
            elif path.startswith('/etc/udev/rules.d/'):
                need_udev_reload = True
    if need_daemon_reload:
        add('systemctl daemon-reload', 'daemon-reload')
    if need_udev_reload:
        add('udevadm control --reload-rules', 'udev-reload')
    if need_orca_verify and orca_unit is not None:
        add('systemd-analyze verify ' + orca_unit, 'systemd-analyze-verify:' + orca_unit)
    return effects, required


def _screen_replace_source(path: str, raw: bytes) -> str:
    """Validate bounded UTF-8 source bytes and run credential screening before diff generation."""
    import om_delivery
    if b'\x00' in raw:
        raise ValueError('Hand-edited managed file contains NUL bytes and cannot be replaced via card: ' + path)
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError as error:
        raise ValueError('Hand-edited managed file is not valid UTF-8 (' + path + '): ' + str(error)) from None
    findings = om_delivery.secret_findings(raw)
    if findings:
        kinds = sorted(set(f for f in findings if not f.startswith('line ')))
        raise ValueError('Hand-edited managed file holds credential-shaped values (' + ', '.join(kinds)
                         + ') and cannot be attached to a REPLACE card: ' + path)
    return text


def replace_plan_data(role: str = 'dev') -> dict:
    """Read-only exact REPLACE diff plan for hand-edited managed files and retired entries.

    Uses one bounded descriptor-relative stable read per file (never hangs on FIFOs and never
    normalizes CRLF), screens source bytes and enforces size limits before diff generation,
    factors targets from all actual REPLACE writers (including /etc/shells, PHP INI, Hermes
    managed files, Orca unit, and retired Orca drop-ins), discloses necessary live effects,
    and fails closed whenever ANY unsupported drifted path exists.
    """
    import om_delivery
    import om_kit
    import om_manage
    if role not in ROLES:
        raise ValueError('Unknown machine role: ' + role)
    try:
        ledger = json.loads(om_manage.STATE.read_text()) if om_manage.STATE.exists() else {}
    except (OSError, ValueError) as error:
        raise ValueError('Managed file ledger is unreadable: ' + str(error)) from None
    if not isinstance(ledger, dict):
        raise ValueError('Managed file ledger is malformed.')
    docs, orca_retired = _replace_targets(role, ledger)
    active = active_managed_paths(role, ledger=ledger)
    entries, diffs, unsupported = [], {}, []
    total_raw = 0
    total_diff = 0
    max_raw_budget = om_delivery.MAX_BYTES // 4

    for path in sorted(docs):
        text = docs[path]
        try:
            info, raw = om_manage.read_regular_stable(path, max_bytes=om_manage.MAX_MANAGED_BYTES,
                                                      require_single_link=True)
        except (OSError, ValueError) as error:
            raise ValueError('Managed configuration file cannot be inspected safely for REPLACE ('
                             + path + '): ' + str(error)) from None
        if info is None:
            continue
        target_bytes = text.encode('utf-8')
        if raw == target_bytes:
            continue
        current_sha = hashlib.sha256(raw).hexdigest()
        if current_sha == ledger.get(path):
            continue
        total_raw += len(raw)
        if total_raw > max_raw_budget:
            raise ValueError('Hand-edited managed files exceed the REPLACE card size limit; resolve at a terminal.')
        current = _screen_replace_source(path, raw)
        target_sha = hashlib.sha256(target_bytes).hexdigest()
        diff = om_manage.unified_diff_text(current, text, path, kind='replace')
        if not diff:
            raise ValueError('Could not render byte-exact REPLACE diff for ' + path)
        total_diff += len(diff.encode('utf-8'))
        if total_diff > om_delivery.MAX_BYTES:
            raise ValueError('Combined REPLACE diff exceeds Telegram file size limit; resolve at a terminal.')
        diff_lines, added, removed = om_manage.diff_counts(diff)
        entries.append({
            'path': path, 'kind': 'replace', 'current_sha256': current_sha, 'target_sha256': target_sha,
            'diff_lines': max(1, diff_lines), 'added': added, 'removed': removed,
        })
        diffs[path] = diff

    for path, known_hashes in sorted(orca_retired.items()):
        try:
            info, raw = om_manage.read_regular_stable(path, max_bytes=om_manage.MAX_MANAGED_BYTES,
                                                      require_single_link=True)
        except (OSError, ValueError) as error:
            raise ValueError('Retired Orca policy file cannot be inspected safely for REPLACE ('
                             + path + '): ' + str(error)) from None
        if info is None:
            continue
        current_sha = hashlib.sha256(raw).hexdigest()
        if current_sha in known_hashes:
            continue
        total_raw += len(raw)
        if total_raw > max_raw_budget:
            raise ValueError('Hand-edited managed files exceed the REPLACE card size limit; resolve at a terminal.')
        current = _screen_replace_source(path, raw)
        diff = om_manage.unified_diff_text(current, '', path, tofile='/dev/null', kind='retire')
        total_diff += len(diff.encode('utf-8'))
        if total_diff > om_delivery.MAX_BYTES:
            raise ValueError('Combined REPLACE diff exceeds Telegram file size limit; resolve at a terminal.')
        diff_lines, added, removed = om_manage.diff_counts(diff)
        entries.append({
            'path': path, 'kind': 'retire', 'current_sha256': current_sha, 'target_sha256': None,
            'diff_lines': max(1, diff_lines), 'added': added, 'removed': removed,
        })
        diffs[path] = diff

    for path, known in sorted(ledger.items()):
        if path in docs or path in orca_retired or _reserved_retirement_file(role, path):
            continue
        if path in active:
            try:
                info, raw = om_manage.read_regular_stable(path, max_bytes=om_manage.MAX_MANAGED_BYTES,
                                                          require_single_link=True)
            except (OSError, ValueError):
                unsupported.append(path)
            else:
                if info is None or hashlib.sha256(raw).hexdigest() != known:
                    unsupported.append(path)
            continue
        try:
            info, raw = om_manage.read_regular_stable(path, max_bytes=om_manage.MAX_MANAGED_BYTES,
                                                      require_single_link=True)
        except (OSError, ValueError) as error:
            raise ValueError('Hand-edited retired managed file cannot be inspected safely for REPLACE ('
                             + path + '): ' + str(error)) from None
        if info is None:
            continue
        current_sha = hashlib.sha256(raw).hexdigest()
        if current_sha == known:
            continue
        total_raw += len(raw)
        if total_raw > max_raw_budget:
            raise ValueError('Hand-edited managed files exceed the REPLACE card size limit; resolve at a terminal.')
        current = _screen_replace_source(path, raw)
        diff = om_manage.unified_diff_text(current, '', path, tofile='/dev/null', kind='retire')
        total_diff += len(diff.encode('utf-8'))
        if total_diff > om_delivery.MAX_BYTES:
            raise ValueError('Combined REPLACE diff exceeds Telegram file size limit; resolve at a terminal.')
        diff_lines, added, removed = om_manage.diff_counts(diff)
        entries.append({
            'path': path, 'kind': 'retire', 'current_sha256': current_sha, 'target_sha256': None,
            'diff_lines': max(1, diff_lines), 'added': added, 'removed': removed,
        })
        diffs[path] = diff

    if role == 'dev':
        unsupported.extend(inst.non_symlink_aliases())

    # Fail closed whenever ANY unsupported drifted path exists (never omit it alongside other conflicts).
    if unsupported:
        raise ValueError('replace_unsupported: hand-edited managed path(s) require a terminal '
                         '(sudo omctl host update apply): ' + ', '.join(sorted(set(unsupported))))
    entries.sort(key=lambda item: item['path'])
    if not entries:
        raise ValueError('no_drift: no hand-edited managed configuration files need REPLACE.')
    diff_text = ''.join(diffs[item['path']] for item in entries)
    diff_bytes = diff_text.encode('utf-8')
    diff_sha256 = 'sha256:' + hashlib.sha256(diff_bytes).hexdigest()
    live_effects, _ = _live_effects_for_entries(entries, role)
    try:
        installed_commit = om_kit.installed_release().get('source_commit')
    except (OSError, ValueError):
        installed_commit = None
    return {
        'diff_bytes': diff_bytes, 'diff_sha256': diff_sha256, 'entries': entries,
        'live_effects': live_effects, 'installed_commit': installed_commit, 'unsupported': [],
    }


def apply_replace_plan(entries, *, check=None, role: str = 'dev', on_progress=None) -> dict:
    """Apply an exact, verified REPLACE plan through guarded descriptor-pinned writers.

    Preserves stale-unit timer/path/socket-before-service ordering, scopes sysctl to the
    exact reviewed file (--load), revalidates `check` at every final stop/unlink/reload/verify
    port, and emits durable per-path applied/rollback/native-effect progress receipts.
    """
    import om_manage
    if role not in ROLES:
        raise ValueError('Unknown machine role: ' + role)
    if not isinstance(entries, list) or not entries:
        raise ReplaceBatchError('replace_diff_changed', 'replace_diff_changed: empty REPLACE plan.')
    ordered_by_path = sorted(entries, key=lambda item: item['path'])
    if role == 'dev':
        import om_hold
        om_hold.assert_no_hold('release.replace')
    with transaction_lock(role):
        if role == 'dev':
            import om_hold
            om_hold.assert_no_hold('release.replace')
        try:
            ledger = json.loads(om_manage.STATE.read_text()) if om_manage.STATE.exists() else {}
        except (OSError, ValueError) as error:
            raise ReplaceBatchError('replace_failed', 'Managed file ledger is unreadable: ' + str(error)) from None
        if not isinstance(ledger, dict):
            raise ReplaceBatchError('replace_failed', 'Managed file ledger is malformed.')
        docs, orca_retired = _replace_targets(role, ledger)
        active = active_managed_paths(role, ledger=ledger)
        _, required_effects = _live_effects_for_entries(ordered_by_path, role)
        # Re-verify every target and on-disk file BEFORE touching the first file.
        for item in ordered_by_path:
            path, kind = item['path'], item['kind']
            try:
                info, raw = om_manage.read_regular_stable(path, max_bytes=om_manage.MAX_MANAGED_BYTES,
                                                          require_single_link=True)
            except (OSError, ValueError) as error:
                raise ReplaceBatchError('replace_diff_changed', 'replace_diff_changed: ' + str(error)) from None
            if info is None or hashlib.sha256(raw).hexdigest() != item['current_sha256']:
                raise ReplaceBatchError('replace_diff_changed',
                                        'replace_diff_changed: managed file changed since the REPLACE card was issued: ' + path)
            if kind == 'replace':
                if path not in docs:
                    raise ReplaceBatchError('replace_diff_changed',
                                            'replace_diff_changed: managed target is no longer generated: ' + path)
                if hashlib.sha256(docs[path].encode('utf-8')).hexdigest() != item['target_sha256']:
                    raise ReplaceBatchError('replace_diff_changed',
                                            'replace_diff_changed: proposed managed content changed since the REPLACE card was issued: ' + path)
            elif kind == 'retire':
                if path in orca_retired:
                    if hashlib.sha256(raw).hexdigest() in orca_retired[path]:
                        raise ReplaceBatchError('replace_diff_changed',
                                                'replace_diff_changed: retired Orca drop-in is no longer hand-edited: ' + path)
                elif path in active or path not in ledger or _reserved_retirement_file(role, path):
                    raise ReplaceBatchError('replace_diff_changed',
                                            'replace_diff_changed: retired managed path changed state since the REPLACE card was issued: ' + path)
            else:
                raise ReplaceBatchError('replace_diff_changed',
                                        'replace_diff_changed: unknown REPLACE entry kind: ' + str(kind))

        hermes_paths = set()
        hermes_gid = None
        if role == 'dev':
            import om_hermes_paths as hp
            hermes_paths = {str(hp.MANAGED), str(hp.MANAGED_ENV)}
            if any(item['path'] in hermes_paths for item in ordered_by_path):
                import pwd
                try:
                    hermes_gid = pwd.getpwnam(hp.USER).pw_gid
                except KeyError as error:
                    raise ReplaceBatchError('replace_failed', 'Hermes service group unavailable: ' + str(error)) from None

        if check is not None:
            try:
                check()
            except ValueError as error:
                text = str(error)
                code = 'replace_card' if text.startswith('replace_card:') else 'replace_failed'
                raise ReplaceBatchError(code, text) from None

        # Execution order: replaces first, then stale systemd units (timer/path/socket before service), then other retires.
        def _exec_key(item):
            path, kind = item['path'], item['kind']
            if kind == 'replace':
                return (0, 0, path)
            tp = pathlib.Path(path)
            if tp.parent == inst.SYSTEMD_DIR and tp.name.startswith('om-') and tp.name.endswith(inst.STALE_UNIT_SUFFIXES):
                return (1, inst._stale_unit_rank(tp.name), tp.name)
            return (2, 0, path)

        exec_order = sorted(ordered_by_path, key=_exec_key)
        progress = {
            'applied': [], 'rollbacks': {}, 'intents': {}, 'native_effects': {},
            'required_effects': list(required_effects), 'complete': False,
        }

        def emit():
            if on_progress is not None:
                on_progress({
                    'applied': list(progress['applied']),
                    'rollbacks': dict(progress['rollbacks']),
                    'intents': dict(progress['intents']),
                    'native_effects': dict(progress['native_effects']),
                    'required_effects': list(progress['required_effects']),
                    'complete': progress['complete'],
                })

        def managed_progress(approval):
            progress.update(applied=sorted(approval.applied), rollbacks=dict(approval.rollbacks),
                            intents=dict(approval.intents))
            emit()

        def native_effect(key, action):
            progress['native_effects'][key] = 'intent'
            emit()
            if check is not None:
                check()
            progress['native_effects'][key] = 'unknown'
            action()
            progress['native_effects'][key] = 'ok'
            emit()

        import om_orca
        orca_unit = str(om_orca.UNIT) if role == 'dev' else None
        try:
            emit()
            with om_manage.replace_approval(ordered_by_path, check=check, on_progress=managed_progress) as approval:
                for item in exec_order:
                    path, kind = item['path'], item['kind']
                    if kind == 'replace':
                        text = docs[path]
                        if path in ('/etc/sudoers.d/10-om-editor', '/etc/sudoers.d/20-om-owner'):
                            if check is not None:
                                check()
                            tmp = pathlib.Path(path).with_name('.om-sudoers-check')
                            inst.atomic(tmp, text, 0o440)
                            try:
                                inst.quiet(['visudo', '-cf', str(tmp)])
                            finally:
                                tmp.unlink(missing_ok=True)
                            progress['native_effects']['visudo:' + path] = 'ok'
                            om_manage.managed_write(path, text, 0o440)
                        elif path == str(inst.HOME / '.zshrc'):
                            om_manage.managed_owner_write(path, text, 0o644)
                        elif path in hermes_paths:
                            import om_hermes_paths as hp
                            hp.MANAGED_DIR.mkdir(mode=0o750, exist_ok=True)
                            om_manage.managed_write(path, text, 0o640, uid=0, gid=hermes_gid)
                        elif path == inst.SYSCTL:
                            om_manage.managed_write(path, text)
                            native_effect('sysctl:' + path, lambda: inst.apply_sysctl_file(
                                path, text, identity=approval.identities[path], check=check))
                        else:
                            om_manage.managed_write(path, text)
                    else:
                        target_path = pathlib.Path(path)
                        is_orca_dropin = path in orca_retired
                        is_stale_unit = (target_path.parent == inst.SYSTEMD_DIR
                                         and target_path.name.startswith('om-')
                                         and target_path.name.endswith(inst.STALE_UNIT_SUFFIXES))
                        if is_orca_dropin:
                            outcome = om_manage.managed_retire(
                                path, known=orca_retired[path], allow_untracked=True)
                        elif is_stale_unit:
                            def _stop_unit(n=target_path.name):
                                native_effect('unit-stop-disable:' + n,
                                              lambda: inst._stop_and_disable_unit(n, check=check, verify=True))
                            outcome = om_manage.managed_retire(path, before_unlink=_stop_unit)
                        else:
                            outcome = om_manage.managed_retire(path)
                        if outcome != 'removed':
                            raise ValueError('replace_diff_changed: retired managed file was not removed ('
                                             + str(outcome) + '): ' + path)
            if 'daemon-reload' in required_effects:
                native_effect('daemon-reload', lambda: inst.run(['systemctl', 'daemon-reload']))
            if 'udev-reload' in required_effects:
                native_effect('udev-reload', inst.reload_udev_rules)
            if orca_unit is not None and ('systemd-analyze-verify:' + orca_unit) in required_effects:
                native_effect('systemd-analyze-verify:' + orca_unit,
                              lambda: inst.run(['systemd-analyze', 'verify', orca_unit]))
            expected_paths = {item['path'] for item in ordered_by_path}
            if set(progress['applied']) != expected_paths:
                raise ValueError('replace_diff_changed: applied managed paths differed from the reviewed REPLACE plan.')
            progress['complete'] = True
            emit()
            return {
                'applied': list(progress['applied']),
                'rollbacks': dict(progress['rollbacks']),
                'native_effects': dict(progress['native_effects']),
                'required_effects': list(progress['required_effects']),
                'complete': True,
                'systemd_reloaded': 'daemon-reload' in required_effects,
            }
        except Exception as error:
            progress['complete'] = False
            try:
                emit()
            except Exception:
                pass  # the durable pre-effect receipt remains if final persistence is unavailable
            text = str(error)[:260]
            code = ('replace_card' if text.startswith('replace_card:')
                    else 'replace_diff_changed' if text.startswith('replace_diff_changed:')
                    else 'replace_failed')
            partial = bool(progress['applied'] or progress['intents'] or progress['native_effects'])
            raise ReplaceBatchError(
                code, text, applied=progress['applied'], rollbacks=progress['rollbacks'],
                native_effects=progress['native_effects'], required_effects=progress['required_effects'],
                intents=progress['intents'], partial=partial,
            ) from None


def stage_policy(orca_active):
    """Write and verify the new Orca policy. Never restarts the service."""
    import om_orca
    if orca_active:
        return om_orca.stage()
    om_orca.reconcile(apply=True)
    return om_orca.disk_generation()


def reconcile_orca_lock():
    """Hold the machine lock's Orca entry to the release Orca runs. Through 4.1.7 Hermes's Orca updates did not
    write it, so a lock could name an older Orca than the one running. Read only from Orca's own release identity;
    Orca is never touched. A problem is skipped, never a failed release."""
    try:
        import om_machine_update, om_orca_update
        if om_orca_update.incomplete():
            return None
        lock = om_machine_update._read_lock() or {}
        was = (lock.get('versions') or {}).get('orca')
        now = om_orca_update.installed()['version']
        if om_machine_update.record_tool_version('orca', now):
            echo('✓ Machine lock now records Orca ' + str(now) + ' (it said ' + str(was) + ')')
            return now
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def reconcile_pod_lock(pod_state=None):
    """Record OS-supplied Pod in the machine lock only when installed bytes match the installed OS release."""
    import om_kit, om_machine_update, om_pod_install, om_toolchain
    try:
        lock = om_machine_update._read_lock()
        if not lock or 'pod' not in lock['versions']:
            return None
        expected = om_pod_install.verify_release_source(om_kit.INSTALLED)
        material = om_toolchain.pod_material()
        if material.get('managed_by') != 'os':
            state = pod_state
            if state is None and lane.POD_PLACE_ENABLED:
                lstate, live = lane.read_record()
                if lstate == 'good' and isinstance(live.get('pod'), dict):
                    state = live['pod'].get('state')
            if not lane.POD_PLACE_ENABLED or state in ('waiting_place', 'unfinished'):
                ver = str(material.get('version') or 'unknown')
                why = ('waiting for placement' if state == 'waiting_place'
                       else 'placement unfinished' if state == 'unfinished'
                       else 'placement is off')
                echo(f'Pod machine lock left unchanged: standalone Pod {ver} is still in use ({why}).')
                return None
            echo('⚠ Pod machine lock not reconciled: installed Pod does not match the installed OS release.')
            return None
        if (material.get('version') != expected['version']
                or material.get('bundle_digest') != expected['bundle_digest']
                or material.get('os_release') != expected['os_release']):
            echo('⚠ Pod machine lock not reconciled: installed Pod does not match the installed OS release.')
            return None
        if om_machine_update.record_tool_version('pod', material['version']):
            echo('✓ Machine lock now records OS-supplied Pod ' + material['version']
                 + ' (it said ' + str(lock['versions']['pod']) + '); bundle bytes verified.')
            return material['version']
    except (OSError, ValueError, KeyError, TypeError) as error:
        echo('⚠ Pod machine lock not reconciled: ' + str(error)[:200])
    return None


def _pod_lane_context():
    import om_core, om_machine_update
    owner_env = env_values() if HOME == om_core.HOME else {}
    owner_uid, owner_gid = uidgid() if os.geteuid() == 0 else (None, None)
    try:
        lock = om_machine_update._read_lock()
        lock_ver = (lock.get('versions') or {}).get('pod') if isinstance(lock, dict) else None
    except (OSError, ValueError, TypeError):
        lock_ver = None
    return owner_env, owner_uid, owner_gid, lock_ver


def _place_pod_in_apply(lane_prepared) -> dict:
    """Place candidate Pod from inst.DEST after OS verification; deferrals never fail OS install."""
    res = lane.place_pod(lane_prepared[0], inst.DEST)
    code = res.get('code') or ''
    pstate = (res.get('pod') or {}).get('state')
    if code == 'pod_superseded':
        raise ValueError('OS-supplied Pod placement was superseded before commit.')
    if pstate == 'placed':
        pres = res.get('pod_result') or {}
        ver = pres.get('version') or ''
        act = pres.get('action') or 'placed'
        echo(f'✓ Pod {act} from OS release {ver}.' if ver else f'✓ Pod {act} from OS release.')
        return res
    if pstate == 'waiting_place':
        pod_info = res.get('pod') or {}
        blk = pod_info.get('blocker') or {}
        parts = [str(blk[k]) for k in ('kind', 'name', 'pid') if blk.get(k) is not None]
        detail = ' (' + ' '.join(parts) + ')' if parts else ''
        next_try = pod_info.get('next_try') or lane.POD_RETRY_NEXT_TRY
        echo(f'⚠ {lane.POD_STATUS_WAITING_PLACE}{detail}; OS release installed cleanly. Next try: {next_try}')
        return res
    if pstate == 'unfinished':
        next_try = (res.get('pod') or {}).get('next_try') or lane.POD_RETRY_NEXT_TRY
        echo(f'⚠ Pod placement unfinished; OS release installed and Pod will retry automatically ({next_try}).')
        return res
    raise ValueError(f'OS-supplied Pod placement failed ({code or pstate or "unknown"}); '
                     'inspect Pod files and rerun sudo omctl host update apply.')


def run_maintenance(role, resolved, scope):
    """The machine transaction, after an accepted release. The only caller of
    om_machine_update.apply, so the default release path cannot reach a pacman upgrade;
    only the explicit --missing selector installs absent declared packages.

    A plan whose lookup could not finish is looked up again, strictly, for exactly the
    parts selected: the scope reaches the machine update unchanged."""
    import om_machine_update
    if resolved is None or not om_machine_update.resolved_for(resolved, scope):
        resolved = om_machine_update.plan(KIT, role, strict=True, scope=scope)
    om_machine_update.apply(KIT, role, resolved, scope)
    return resolved


def _blocked_report(p, blocking):
    lines = ['', 'OS RELEASE UPDATE BLOCKED', '', 'Release:', '  ' + p.to_version, '', 'Project contract:']
    for f in blocking:
        lines.append('  ' + f.status + ' ' + f.id + (' ' + f.subject if f.subject else ''))
        if f.repairable_by:
            lines.append('    repair: ' + f.repairable_by)
    lines += ['', 'This release requires:'] + ['  ' + c for c in p.required_capabilities()]
    lines += ['', 'No source or configuration changes were made.', '', 'Inspect:', '  omctl projects check']
    return '\n'.join(lines)


def _report(p, tx, maint_requested):
    tick, dash, warn = '✓', '—', '⚠'
    src = p.by_class(SOURCE) + p.by_class(RUNTIME_POLICY)
    lines = ['', 'OS RELEASE UPDATE', '',
             tick + ' Checkout             ' + p.to_version + (' @ ' + p.source_sha if p.source_sha else ''),
             tick + ' Release              ' + ((p.from_version or 'unknown') + ' -> ' + p.to_version if p.from_version != p.to_version
                                                else p.to_version + ' already installed'),
             tick + ' Source               ' + ('promoted atomically' if any(c.action != 'reconcile' for c in src) else 'unchanged'),
             (tick if tx.config_reconciled else warn) + ' Configuration        '
             + ('reconciled' if tx.config_reconciled else 'drift retained (REPLACE declined); review and rerun'),
             tick + ' Runtime policy       ' + ('staged and verified' if tx.runtime_policy_staged else 'unchanged'),
             tick + ' Integrity            PASS',
             *_relay_line(tx),
             _hermes_line(tx),
             *_engine_line(tx),
             *_browser_line(tx),
             *browser_controller_lines(tx.browser_controllers),
             *_service_lines(tx),
             (tick if tx.maintenance == 'accepted' else dash) + ' Machine maintenance  '
             + ({'accepted': 'complete', 'requested': 'starting', 'failed': 'FAILED',
                 'deferred': 'pending required service enablement'}.get(tx.maintenance) or 'not requested')
             + (' (' + tx.maintenance_scope + ')' if tx.maintenance_scope else '')]
    if tx.seat_admission is not None:
        from om_owner_requests import SEAT_ADMISSION_REASONS

        check = tx.seat_admission
        for seat in check['seats']:
            result = 'PASS' if seat['passed'] else 'REFUSED'
            if not seat['passed']:
                reason = seat.get('reason', 'binding_unverified')
                result += f' ({SEAT_ADMISSION_REASONS[reason]})'
            lines.append(f"  Seat admission        {seat['seat']}: {result}")
        if not check['inventory_complete']:
            lines.append(warn + ' Seat admission        incomplete or unavailable')
        elif not check['seats']:
            lines.append(dash + ' Seat admission        no running Claude role seats')
        if seat_admission_incomplete(check):
            lines += ['', warn + ' SEAT ADMISSION INCOMPLETE',
                      'Check the affected Claude seats with omctl tasks operation capabilities.',
                      'Fix the admission refusal or unavailable check, then reapply this exact release on dev.']
    if (tx.relay or {}).get('state') in ('failed', 'pending'):
        lines += ['', warn + ' TELEGRAM RELAY RESTART PENDING', '', tx.relay['detail'], '']
        if tx.relay['state'] == 'pending':
            lines += ['Reapply the same reviewed release to verify the current invocation:',
                      '  ' + relay_retry(tx)]
        else:
            lines += ['Run:', '  ' + RELAY_RESTART]
    migrated = next((ph for ph in tx.phases if ph['name'] == 'admin-migrate'), None)
    if migrated and migrated.get('status') == 'warning':
        lines += ['', warn + ' ADMINISTRATOR MIGRATION INCOMPLETE', '', migrated.get('detail') or '',
                  'The release itself is installed.']
    if (tx.browser_engine or {}).get('state') == 'failed':
        lines += ['', warn + ' OM Browser ENGINE DEPENDENCIES NOT INSTALLED', '',
                  'The engine\'s code is this release\'s; its dependencies are still the previous ones. The engine',
                  'refuses to start while they are not the versions its package.json names.', '', 'Rerun:',
                  '  ' + ENGINE_RERUN]
    if (tx.browser or {}).get('state') in ('pending', 'unknown'):
        if tx.browser.get('download_cap_blocked'):
            import om_browser_download_cap as download_cap
            lines += ['', warn + ' OM Browser RUNS THE PREVIOUS CODE', '',
                      'This release changed what OM Browser loaded when it started; nothing was restarted.',
                      'Main OM Browser\'s committed 2 GB download staging mount is not verified; do not run a routine',
                      'try-restart first or the browser/controller will fail closed on startup.', '',
                      'At a quiet point, inspect/recover the download staging mount and start again:',
                      '  ' + download_cap.QUIET_STOP_COMMAND,
                      '  ' + download_cap.QUIET_PLAN_COMMAND,
                      '  ' + download_cap.QUIET_MIGRATE_COMMAND,
                      '  ' + download_cap.QUIET_START_COMMAND]
        else:
            lines += ['', warn + ' OM Browser RUNS THE PREVIOUS CODE', '',
                      'This release changed what OM Browser loaded when it started; nothing was restarted. Restarting the',
                      'browser closes it over its pipe (the session is saved) and starts it again; the controller only',
                      'reconnects.', '', 'When ready:', '  ' + tx.browser['command']]
    if (tx.hermes or {}).get('pending'):
        lines += ['', warn + ' HERMES ACTIVATION PENDING', '',
                  'Hermes keeps running its current release; nothing was restarted.', '', 'When ready:',
                  '  ' + HERMES_RESTART]
    if tx.pending_activation:
        lines += ['', warn + ' ORCA ACTIVATION PENDING', '',
                  'Generated policy is current. Running Orca still uses the previous generation.',
                  'No live terminals or agents were interrupted.', '', 'When ready:', '  ' + ACTIVATE]
    if tx.pending_activation_unknown:
        lines += ['', warn + ' ORCA ACTIVATION STATE UNKNOWN', '', ACTIVATION_UNKNOWN]
    elif not maint_requested and not tx.pending_activation and not tx.pending_activation_unknown:
        lines += ['', tick + ' Update complete']
    return '\n'.join(lines)


def seat_admission_incomplete(check):
    return not check['inventory_complete'] or any(not seat['passed'] for seat in check['seats'])


def _seat_admission_peer(pid):
    from om_core import boot_id
    from om_roles_thin import process_stat

    return {'pid': pid, 'start_ticks': process_stat(pid)['start_ticks'], 'boot_id': boot_id()}


def require_seat_admission_peer(pid):
    """Verify the root installer pin and return its transaction or bound lead check."""
    from om_peer import Refusal

    refusal = Refusal('caller', 'The caller is not the live installer for the seat admission check.')
    record = read_release_receipt(RECORD, expected_uid=0, limit=RECORD_LIMIT)
    if record is None or record.get('role') != 'dev' or record.get('phase') != 'record':
        raise refusal
    transaction = record.get('id')
    pin = record.get('seat_admission_peer')
    if (not isinstance(transaction, str) or not re.fullmatch(r'[0-9a-f]{32}', transaction)
            or not isinstance(pin, dict) or pin.get('pid') != pid):
        raise refusal
    try:
        live = _seat_admission_peer(pid)
    except (OSError, ValueError):
        raise refusal from None
    if record.get('status') == 'running' and pin == live:
        return transaction
    run = pin.get('lead_run')
    if (record.get('status') == 'complete' and isinstance(run, str)
            and re.fullmatch(r'run_[A-Za-z0-9_-]{1,96}', run) and pin == {**live, 'lead_run': run}):
        return {'transaction': transaction, 'run': run}
    raise refusal


def _check_release_seats(tx):
    # The transaction lock is already held. Publish the pin before connecting
    # and clear it as soon as the fixed read-only exchange has returned.
    tx.seat_admission_peer = _seat_admission_peer(os.getpid())
    try:
        tx.save()
        tx.seat_admission = check_seat_admission()
    finally:
        tx.seat_admission_peer = None
    tx.save()


def _installer_output_pipe():
    from om_owner_requests import output_pipe_identity
    from om_roles_thin import RecordError, process_stat

    # Under sudo's use_pty policy the installer's stdout can be a PTY while
    # the outer sudo process still owns the write end of the shell pipeline.
    proc = pathlib.Path('/proc')
    source = os.getpid()
    sudo_chain = []
    try:
        sudo = pathlib.Path('/usr/bin/sudo').stat()
        parent = os.getppid()
        for _ in range(8):
            row = process_stat(parent)
            binary = (proc / str(parent) / 'exe').stat()
            if (binary.st_dev, binary.st_ino) != (sudo.st_dev, sudo.st_ino):
                break
            sudo_chain.append(row)
            source = parent
            parent = row['parent']
        else:
            return None
        path = proc / str(source) / 'fd/1'
        pipe = output_pipe_identity(path, writable=True)
        if any(process_stat(row['pid']) != row for row in sudo_chain):
            return None
        return pipe if output_pipe_identity(path, writable=True) == pipe else None
    except (OSError, RecordError, ValueError):
        return None


def check_seat_admission():
    from om_owner_requests import SEAT_ADMISSION_REASONS, SOCKET
    from om_telegram_relay import exchange

    unavailable = {'inventory_complete': False, 'seats': []}
    request = {'v': 1, 'op': 'roles.admission-check'}
    pipe = _installer_output_pipe()
    if pipe is not None:
        request['output_pipe'] = pipe
    try:
        reply = exchange(SOCKET, request, timeout=60)
    except (OSError, ValueError):
        return unavailable
    seats = reply.get('seats')
    if (reply.get('ok') is not True or type(reply.get('inventory_complete')) is not bool
            or not isinstance(seats, list)
            or any(not isinstance(seat, dict) or not isinstance(seat.get('seat'), str)
                   or not seat['seat'].isprintable() or type(seat.get('passed')) is not bool
                   or ('reason' in seat
                       and (seat['passed'] or not isinstance(seat['reason'], str)
                            or seat['reason'] not in SEAT_ADMISSION_REASONS))
                   or set(seat) - {'seat', 'passed', 'reason'} for seat in seats)):
        return unavailable
    return {'inventory_complete': reply['inventory_complete'], 'seats': seats}


ACTIVATION_UNKNOWN = ('OS cannot read the pending Orca activation marker, so it cannot say whether running Orca '
                      'uses the current policy. The update itself was applied. Check with sudo omctl host orca '
                      'status --json.')


def maintenance_done_line(tx) -> str:
    """The closing maintenance line, naming a pending or unknown Orca activation state exactly like the report."""
    return ('\n✓ Machine maintenance complete.'
            + ('' if not tx.pending_activation else '\n⚠ Orca activation still pending: ' + ACTIVATE)
            + ('' if not tx.pending_activation_unknown else '\n⚠ ORCA ACTIVATION STATE UNKNOWN: ' + ACTIVATION_UNKNOWN))


def activation_pending(role):
    """(pending, unknown) for the staged Orca activation after an applied update. An unreadable or malformed marker
    is unknown: never 'nothing pending', and never a reason to record the applied transaction failed (#322/#323 S1)."""
    if role not in ROLES:
        raise ValueError('Unsupported release role.')
    import om_orca
    view = om_orca.pending_view()
    unknown = isinstance(view, dict) and view.get('state') == 'unknown'
    return (bool(view) and not unknown), unknown


def _relay_line(tx) -> list:
    """One report line on dev, none where there is no relay."""
    r = tx.relay
    if r is None:
        return []
    text = {'restarted': 'restarted (' + str(r.get('detail')) + ')', 'current': 'runs the installed code',
            'not-running': 'not running', 'failed': 'restart pending',
            'pending': 'restart unverified'}.get(r.get('state'), str(r.get('state')))
    return [('⚠' if r.get('state') in ('failed', 'pending') else '✓' if r.get('state') in ('restarted', 'current') else '—')
            + ' Telegram relay       ' + text]


def _engine_line(tx) -> list:
    """One report line on dev, none where there is no OM Browser."""
    e = tx.browser_engine
    if e is None:
        return []
    state = e.get('state')
    text = {'absent': 'not in this release', 'current': 'current (' + str(e.get('ident')) + ')',
            'installed': 'installed ' + str(e.get('ident')) + ' from the reviewed lock',
            'failed': 'install FAILED (' + str(e.get('detail')) + '): the engine code is new, its dependencies are '
                      'the previous ones; rerun ' + ENGINE_RERUN}.get(state, str(state))
    return [('⚠' if state == 'failed' else '✓' if state in ('current', 'installed') else '—')
            + ' Browser engine       ' + text]


def _browser_line(tx) -> list:
    """One report line when this release changed OM Browser's code, none otherwise."""
    b = tx.browser
    if not b or b.get('state') is None:
        return []
    state = b['state']
    text = {'pending': 'runs the previous code until it restarts', 'unknown': 'may run the previous code',
            'restarted': 'controller restarted with the installed code',
            'not-running': 'not running; it loads the installed code when it starts'}.get(state, str(state))
    return [('⚠' if state in ('pending', 'unknown') else '—') + ' ' + 'OM Browser'.ljust(20) + ' ' + text]


def browser_controller_lines(reports) -> list:
    """Actionable pending/unknown lines shared by the install result and host browser status."""
    import om_browser_download_cap as download_cap
    out = []
    for r in reports.values():
        if r.get('state') not in ('pending', 'unknown'):
            continue
        action = (
            'recover committed 2 GB download staging mount first at a quiet point (' + download_cap.QUIET_STOP_COMMAND
            + '; ' + download_cap.QUIET_PLAN_COMMAND + '; ' + download_cap.QUIET_MIGRATE_COMMAND
            + '; ' + download_cap.QUIET_START_COMMAND + '), then ' + r['command']
            if r.get('download_cap_blocked') else 'when quiet: ' + r['command']
        )
        out.append('⚠ ' + r['title'] + ' controller restart ' + ('PENDING' if r['state'] == 'pending' else 'UNKNOWN')
                   + ': ' + r['detail'] + '; ' + action)
    return out


def _hermes_line(tx) -> str:
    h = tx.hermes or {}
    state = h.get('state')
    if state in (None, 'not-pinned'):
        return '— OM Hermes        not in this release'
    text = {'current': 'current', 'staged': 'staged beside the installed release', 'promoted': 'installed, not started',
            'newer-installed': 'installed release is newer than the pin', 'not-installed': 'account not created yet',
            'blocked': 'BLOCKED', 'failed': 'stage FAILED'}.get(state, state)
    mark = '⚠' if state in ('failed', 'blocked') else '✓'
    return mark + ' OM Hermes        ' + text + (' (' + h['detail'] + ')' if h.get('detail') and state in
                                                   ('failed', 'blocked', 'promoted', 'staged', 'newer-installed') else '')


def _stopped_report(tx, error):
    lines = ['', 'OS RELEASE UPDATE STOPPED BEFORE CHANGES', '', 'Phase:', '  ' + tx.phase,
             '', 'Nothing was replaced.', 'Installed source is retained.', 'No machine maintenance was started.',
             'Orca was not restarted.', '', 'Reason: ' + str(error).splitlines()[0][:240]]
    return '\n'.join(lines)


def _failure_report(tx, error):
    done = [ph['name'] for ph in tx.phases if ph['status'] == 'done']
    remaining = [n for n in PHASES if n not in done and n != tx.phase and n != 'maintenance']
    lines = ['', 'OS RELEASE UPDATE FAILED', '', 'Phase:', '  ' + tx.phase, '', 'Completed:']
    lines += ['  ' + n for n in done] or ['  none']
    lines += ['', 'Not completed:'] + ['  ' + n for n in remaining]
    lines += ['', 'Installed source is retained.', 'No machine maintenance was started.', 'Orca was not restarted.',
              *browser_controller_lines(tx.browser_controllers), *_service_lines(tx),
              '', 'Error: ' + str(error).splitlines()[0][:240], '',
              'Correct the reported problem and rerun:', '  sudo omctl host update apply']
    return '\n'.join(lines)


def recovery(role) -> int:
    """`install.sh ROLE recovery`: repair a broken control plane, nothing more.

    For when omctl itself cannot run: the entry point is missing, the installed
    tree is damaged, or its integrity is badly broken. Verifies the checkout,
    promotes source, restores the entry point and completion, and verifies the
    result. No package transaction, no tools, no configuration reconcile, no cloud
    action; the ordinary release apply does the rest once omctl works again."""
    inst.require_docker_free_kit(KIT, role, required=True)
    if role == 'dev':
        import om_hold
        om_hold.assert_no_hold('release.recovery')
    echo('Verifying the checkout before repairing the control plane:')
    if not inst.verified_source(KIT.parent):
        raise ValueError('Source checkout failed release verification; nothing repaired.')
    require_host(HOSTS[role])
    with transaction_lock(role):
        import om_kit
        prior_installed = om_kit.installed_release() if role == 'dev' else None
        if role == 'dev':
            import om_hold
            om_hold.assert_no_hold('release.recovery')
        inst.sync_source(role)
        inst.write_completions()
        failures, partial = om_kit.integrity()
        source_bad = [f for f in failures if not f.startswith('Managed configuration changed')]
        if source_bad:
            raise ValueError('Control plane still fails integrity: ' + '; '.join(source_bad[:5]))
        if role == 'dev':
            import om_release_jobs as rj
            if rj.BLOCKED_VERSIONS_PATH.parent.exists() and os.access(rj.BLOCKED_VERSIONS_PATH.parent, os.W_OK):
                after_installed = om_kit.installed_release()
                note = rj.reconcile_ordinary_blocked_versions(
                    (prior_installed or {}).get('version'), (after_installed or {}).get('version'),
                    prior_commit=(prior_installed or {}).get('source_commit') or '',
                    path=rj.BLOCKED_VERSIONS_PATH, expected_uid=os.geteuid())
                if note:
                    echo(note)
    echo('\n✓ Control plane repaired.\n\nRun:\n  sudo omctl host update apply\n\nfor ordinary reconciliation.')
    if role == 'dev':
        for line in browser_controller_lines(browser_controller_restarts()):
            echo(line)
    return 0


def recovery_main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog='install.sh ROLE recovery')
    ap.add_argument('role', choices=ROLES)
    ap.add_argument('--yes', action='store_true', help='pre-answer INSTALL')
    a = ap.parse_args(argv)
    if a.yes:
        from om_manage import authorize
        authorize('INSTALL')
    return recovery(a.role)


#: How om_admin_setup.migrate() marks a sub-step it could not finish.
WARNING = 'warning:'


def _migration_effect(target, *, known, changed, count=None, units=()):
    if target is not None:
        target.clear()
        target.update(known=known, changed=changed, change_count=count,
                      restarted_units=list(units))


def _migration_summary(effects):
    known = all(isinstance(e, dict) and e.get('known') is True for e in effects)
    changed = not known or any(e.get('changed') is not False for e in effects)
    return {'known': known, 'changed': changed,
            'change_count': sum(e.get('change_count') or 0 for e in effects) if known else None,
            'restarted_units': sorted({u for e in effects if isinstance(e, dict)
                                      for u in e.get('restarted_units', ())})}


def migrate_admin(*, effect=None) -> tuple[str, str]:
    """The administrator's state in this release's shape (om_admin_setup.migrate): idempotent, and a
    problem is reported, never a failed release. Nothing is reinstalled or reset.

    migrate() returns what it changed; a sub-step that could not finish is an entry starting
    'warning: ' that names the owner's fix, and makes the phase a warning that keeps the fix."""
    from om_redact import sanitize
    # A partial or failed migration cannot prove that it left durable state unchanged.
    _migration_effect(effect, known=False, changed=True)
    try:
        import om_admin_setup
        changed = [str(c) for c in om_admin_setup.migrate()]
    except Exception as e:      # the release is installed; the next setup or release finishes this
        return 'warning', sanitize('administrator migration: ' + type(e).__name__ + ': ' + str(e)[:200])[0]
    warnings = [c[len(WARNING):].lstrip()[:200] for c in changed if c.startswith(WARNING)]
    done = [c for c in changed if not c.startswith(WARNING)]
    if warnings:
        detail = 'administrator migration: ' + '; '.join(warnings)
        if done:
            detail += ' (migrated ' + ', '.join(done) + ')'
        return 'warning', sanitize(detail)[0][:600]
    _migration_effect(effect, known=True, changed=bool(changed), count=len(changed))
    return 'done', ('migrated ' + ', '.join(done)) if done else 'already current'


def migrate_password_manager(*, catalog=None, store=None, run=None, effect=None):
    """The Password Manager's part of the migration on dev (PES #149): the relay's confirmation socket where the
    broker socket is enabled, then adoption of the bound Infisical environments when no store exists yet, or, over an
    existing store, the notes of synced accounts that Infisical does not hold yet (#1252). None when
    there is nothing to do; else (state, detail), and a failure is a warning, never a failed release. Values never
    pass through here: adoption records its result in the store, and this reads its counts."""
    from om_redact import sanitize
    import om_secrets as s
    import om_pm_store
    run = run or capture
    _migration_effect(effect, known=False, changed=True)
    try:
        notes = []
        broker = run(['systemctl', 'is-enabled', '--quiet', 'om-secrets-broker.socket'])[0]
        relay = run(['systemctl', 'is-enabled', '--quiet', 'om-secrets-relay.socket'])[0] if broker == 0 else None
        observed = broker in (0, 1, 4) and (broker != 0 or relay in (0, 1, 4))
        if broker == 0 and relay != 0:
            code, _ = run(['systemctl', 'enable', '--now', 'om-secrets-relay.socket'])
            if code != 0:
                return 'warning', 'password manager: the relay confirmation socket did not start ' \
                                  '(sudo systemctl enable --now om-secrets-relay.socket)'
            notes.append('relay confirmation socket enabled')
        if catalog is None:
            try:
                catalog = s.checked_catalog(s.protected_json(s.CONFIG))
            except FileNotFoundError:
                catalog = {}
        binding = catalog.get('password_manager') if catalog.get('schema_version') in (4, 5) else None
        store = store or om_pm_store.Store()
        waiting = len(om_pm_store.notes_unsynced(store.body())) if binding and store.initialized() else 0
        if waiting:
            run(['/usr/bin/python3', '-I', str(inst.DEST / 'bin/om-secrets-broker'), 'sync-notes'], timeout=1000)
            left = len(om_pm_store.notes_unsynced(store.body()))
            text = 'password manager: ' + ', '.join(notes + [str(waiting - left) + ' note(s) synced to Infisical'])
            _migration_effect(effect, known=True, changed=True, count=len(notes) + waiting - left)
            return ('done', text) if not left else (
                'warning', text + ', ' + str(left) + ' not: omctl secrets sync now ALIAS ACCOUNT apply')
        if not binding or store.initialized():
            _migration_effect(effect, known=observed, changed=bool(notes) or not observed, count=len(notes))
            return ('done', 'password manager: ' + ', '.join(notes)) if notes else None
        code, _ = run(['systemctl', 'start', 'om-pm-adopt.service'], timeout=1000)
        body = store.body() if code == 0 else None
    except Exception as e:      # the release is installed; sudo omctl secrets adopt apply finishes this
        return 'warning', sanitize('password manager adoption: ' + type(e).__name__ + ': ' + str(e)[:200])[0]
    if body is None:
        return 'warning', 'password manager adoption did not run (exit ' + str(code) + '): ' \
                          'sudo omctl secrets adopt apply'
    states = {remote_env: body['partitions'][om_pm_store.PARTITION_OF[alias]]['adoption']
              for alias, remote_env in s.pm_aliases(binding).items()}
    done = ', '.join(env + ' ' + a['state'] + ' (' + str(a['adopted']) + ' adopted, ' + str(len(a['failed']))
                     + ' not adopted)' for env, a in states.items())
    if any(a['state'] != 'complete' for a in states.values()):
        return 'warning', 'password manager adoption incomplete: ' + done + ': sudo omctl secrets adopt apply'
    _migration_effect(effect, known=True, changed=True, count=1 + len(notes))
    return 'done', 'password manager adopted: ' + done + (' and ' + ', '.join(notes) if notes else '')


#: The certificate window's guard (PES #149 PR B review B6), with OM Browser's units.
CERT_WINDOW_GUARD = 'om-browser-cert-window.service'


def migrate_cert_window_guard(*, run=None, effect=None):
    """Where OM Browser is set up, its certificate window guard is enabled and restarted: a machine set up before the
    guard existed gets it, and it runs this release's code (a restart closes nothing the owner sees). None where CE
    Browser is not set up (browser setup enables it with the other units); a failure is a warning."""
    run = run or capture
    _migration_effect(effect, known=False, changed=True)
    try:
        browser = run(['systemctl', 'is-enabled', '--quiet', 'om-browser.service'])[0]
        if browser != 0:
            _migration_effect(effect, known=browser in (1, 4), changed=browser not in (1, 4), count=0)
            return None
        previous = run(['systemctl', 'is-enabled', '--quiet', CERT_WINDOW_GUARD])[0] if effect is not None else 0
        if run(['systemctl', 'enable', CERT_WINDOW_GUARD])[0] != 0 or run(['systemctl', 'restart', CERT_WINDOW_GUARD])[0] != 0:
            return 'warning', 'the certificate window guard did not start (sudo systemctl enable --now ' + CERT_WINDOW_GUARD + ')'
        _migration_effect(effect, known=previous in (0, 1, 4), changed=previous != 0,
                          count=0 if previous == 0 else 1, units=(CERT_WINDOW_GUARD,))
        return 'done', 'certificate window guard running'
    except Exception as e:
        return 'warning', 'certificate window guard: ' + type(e).__name__


STAGING_RESERVE_BYTES = 32 * 1024 * 1024
JOURNAL_RESERVE_BYTES = 8 * 1024 * 1024


def _tree_bytes(root: pathlib.Path) -> int:
    total = 0
    for current, dirs, files in os.walk(root, onerror=inst._raise_walk_error, followlinks=False):
        dirs[:] = [d for d in dirs if d != '__pycache__']
        cur = pathlib.Path(current)
        for name_ in files:
            info = (cur / name_).lstat()
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def _existing_ancestor(path: pathlib.Path) -> pathlib.Path:
    cur = pathlib.Path(path)
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    return cur


def _leftover_stages(parent: pathlib.Path) -> list[str]:
    found = []
    try:
        with os.scandir(parent) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                if entry.name.startswith('.om-stage-') and entry.is_dir(follow_symlinks=False):
                    try:
                        mib = max(1, (_tree_bytes(pathlib.Path(entry.path)) + 1024 * 1024 - 1) // (1024 * 1024))
                        found.append(f'{entry.name} (~{mib} MiB)')
                    except OSError:
                        found.append(entry.name)
    except OSError:
        return []
    return found


def _check_peak_space(kit: pathlib.Path, dest: pathlib.Path, rollback: pathlib.Path,
                      record: pathlib.Path) -> tuple[dict, list[str]]:
    kit_bytes = _tree_bytes(kit)
    dest_anchor, rb_anchor, rec_anchor = _existing_ancestor(dest.parent), _existing_ancestor(rollback), _existing_ancestor(record.parent)
    dest_dev, rb_dev, rec_dev = os.stat(dest_anchor).st_dev, os.stat(rb_anchor).st_dev, os.stat(rec_anchor).st_dev
    peaks = {dest_dev: (dest_anchor, int(kit_bytes * 1.5) + STAGING_RESERVE_BYTES)}
    if rb_dev != dest_dev:
        dest_bytes = _tree_bytes(dest) if dest.is_dir() else 0
        peaks[rb_dev] = (rb_anchor, dest_bytes + STAGING_RESERVE_BYTES)
    peaks.setdefault(rec_dev, (rec_anchor, JOURNAL_RESERVE_BYTES))
    space, refusals = {}, []
    for dev, (anchor, need) in peaks.items():
        st = os.statvfs(anchor)
        avail = st.f_frsize * st.f_bavail
        space[str(anchor)] = {'device': dev, 'need_bytes': need, 'available_bytes': avail}
        if avail < need:
            need_mib = max(1, (need + 1024 * 1024 - 1) // (1024 * 1024))
            extra = ''
            if dev == dest_dev:
                left = _leftover_stages(dest.parent)
                if left:
                    extra = ' Leftover staging folders found: ' + ', '.join(left[:4]) + '.'
            refusals.append(f'Not enough free disk space on {anchor} (need {need_mib} MiB, have {avail // (1024 * 1024)} MiB); free space there and try again.{extra}')
    return space, refusals


def retired_preflight(check=None, migrate=None, *, effect=None, read_only=False):
    """Readers no longer accept the 3.x administrator keys (4.1.0), so none may remain when this release
    installs: the idempotent migration removes them first, and an install that still finds one refuses
    and names it, changing nothing."""
    import om_admin_setup
    check = check or om_admin_setup.retired_keys
    _migration_effect(effect, known=False, changed=True)
    keys = check()
    if not keys:
        _migration_effect(effect, known=isinstance(keys, list), changed=not isinstance(keys, list), count=0)
        if read_only and not isinstance(keys, list):
            raise ValueError('Could not verify retired 3.x settings; run sudo omctl host admin setup apply and try again.')
        return
    if read_only:
        raise ValueError('Retired 3.x settings remain (' + '; '.join(keys)[:200] + '); run sudo omctl host admin setup apply before installing.')
    if effect is not None and migrate is None:
        migrate_admin(effect=effect)
    else:
        (migrate or migrate_admin)()
    left = check()
    if left:
        raise ValueError('Retired 3.x settings remain (' + '; '.join(left)[:300] + '); nothing was installed. '
                         'Run sudo omctl host admin setup apply, which removes them, then install again.')


def _note_permission_gap(label: str, refusal: str, errors: list[str], unverified: list[str]) -> None:
    if os.geteuid() == 0:
        errors.append(refusal)
    else:
        unverified.append(label)


def _read_managed_ledger(errors: list[str], unverified: list[str]) -> tuple[dict, bool]:
    import om_manage
    try:
        parsed = json.loads(om_manage.STATE.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}, True
    except PermissionError:
        _note_permission_gap(
            'Managed file ledger',
            'Could not read managed file ledger (permission denied); fix permissions before installing.',
            errors, unverified,
        )
        return {}, False
    except (OSError, ValueError, UnicodeError) as error:
        errors.append(f'Could not read managed file ledger ({error}); fix it before installing.')
        return {}, False
    if not isinstance(parsed, dict):
        errors.append('Managed file ledger has an unexpected format; repair it before installing.')
        return {}, False
    return parsed, True


def _note_unreadable_managed(path, errors: list[str], unverified: list[str]) -> None:
    p = pathlib.Path(path)
    err = None
    try:
        os.lstat(p)
        p.read_bytes()
    except FileNotFoundError:
        try:
            os.stat(p.parent)
            return
        except FileNotFoundError:
            return
        except OSError as error:
            err = error
    except OSError as error:
        err = error
    detail = f' ({err})' if err else ''
    msg = f'Could not inspect managed file {path}{detail}; fix unreadable managed files before installing.'
    if isinstance(err, PermissionError):
        _note_permission_gap(f'Managed file {path}', msg, errors, unverified)
    else:
        errors.append(msg)


def _check_retired_managed(retired: dict, edits: list[str], errors: list[str], unverified: list[str]) -> None:
    import om_manage
    for path, known_hashes in sorted(retired.items()):
        try:
            info, raw = om_manage.read_regular_stable(
                path, max_bytes=om_manage.MAX_MANAGED_BYTES, require_single_link=True,
            )
        except PermissionError:
            _note_permission_gap(
                f'Managed file {path}',
                f'Could not inspect retired managed file {path} (permission denied); fix permissions before installing.',
                errors, unverified,
            )
        except (OSError, ValueError) as error:
            errors.append(f'Could not inspect retired managed file {path} ({error}); fix unreadable managed files before installing.')
        else:
            if info is not None and hashlib.sha256(raw).hexdigest() not in known_hashes and path not in edits:
                edits.append(path)


def _preflight_hand_edits(role: str) -> tuple[list[str], list[str], list[str]]:
    import om_manage
    edits, errors, unverified, changes = [], [], [], []
    ledger, ledger_ok = _read_managed_ledger(errors, unverified)
    try:
        aliases = inst.non_symlink_aliases(kit=KIT)
    except (OSError, ValueError) as error:
        aliases = []
        errors.append(f'Could not inspect command alias path ({error}); fix permissions before installing.')
    if ledger_ok:
        try:
            changes = config_changes(role, ledger=ledger)
        except (OSError, ValueError, UnicodeError) as error:
            errors.append(f'Could not inspect managed configuration files ({error}); fix unreadable files before installing.')
        for c in changes:
            if getattr(c, 'action', None) == 'not_tested':
                _note_unreadable_managed(c.subject, errors, unverified)
    edits = om_manage.hand_edit_conflicts(changes, aliases)
    if ledger_ok:
        try:
            targets, retired = _replace_targets(role, ledger)
        except (OSError, ValueError, UnicodeError) as error:
            targets, retired = {}, {}
            errors.append(f'Could not inspect managed writer targets ({error}); fix unreadable managed files before installing.')
        for path, text in targets.items():
            try:
                verdict = managed_diff(path, text, ledger=ledger)
            except (OSError, ValueError, UnicodeError) as error:
                errors.append(f'Could not inspect managed file {path} ({error}); fix unreadable managed files before installing.')
                continue
            if verdict in ('conflict', 'unmanaged') and path not in edits:
                edits.append(path)
            elif verdict == 'not_tested':
                _note_unreadable_managed(path, errors, unverified)
        _check_retired_managed(retired, edits, errors, unverified)
    return edits, errors, unverified


def preflight_apply(role, *, scope=frozenset(), candidate_layout=None, check=False) -> dict:
    """Read-only check before any install change: layout, peak space per disk, hand edits, migrations and conflicts."""
    refusals, conflicts, unverified, space = [], [], [], {}
    if candidate_layout is not None and candidate_layout != INSTALL_LAYOUT:
        refusals.append(f'Release layout {candidate_layout!r} does not match this host layout {INSTALL_LAYOUT!r}; use a matching migration release instead.')
    try:
        space, space_refusals = _check_peak_space(KIT, inst.DEST, inst.ROLLBACK, RECORD)
        refusals.extend(space_refusals)
    except OSError as error:
        refusals.append(f'Could not read free disk space ({error.strerror or type(error).__name__}); check disk health and retry.')
    hand_edits, edit_errors, edit_unverified = _preflight_hand_edits(role)
    refusals.extend(edit_errors)
    unverified.extend(edit_unverified)
    if hand_edits:
        refusals.append('Hand-edited managed files block an automatic install (' + ', '.join(hand_edits[:4]) + '); review and reconcile them interactively before installing.')
    if role == 'dev':
        try:
            retired_preflight(read_only=True)
        except ValueError as error:
            refusals.append(str(error))
        import om_hold
        hold_active = False
        try:
            om_hold.assert_no_hold('release.apply')
        except Exception as error:
            hold_active = True
            conflicts.append(f'A maintenance hold is active ({error}); clear the hold before installing.')
        from om_orca_update import TERMINAL, incomplete, lifecycle_guard, public_state
        try:
            orca_incomplete = incomplete()
        except PermissionError:
            orca_incomplete = False
            if os.geteuid() != 0:
                try:
                    st = public_state()
                except (OSError, ValueError) as error:
                    conflicts.append(f'Could not read public Orca update state ({error}); inspect Orca maintenance before installing.')
                else:
                    orca_incomplete = isinstance(st, dict) and st.get('phase') not in TERMINAL
            else:
                conflicts.append('Could not read Orca update state (permission denied); inspect Orca maintenance before installing.')
        except Exception as error:
            orca_incomplete = False
            conflicts.append(f'Could not read Orca update state ({error}); inspect Orca maintenance before installing.')
        if orca_incomplete:
            try:
                policy_touched = bool(scope) or any(c.cls == RUNTIME_POLICY for c in source_changes()) or inst.dropins_drifted(inst.dev_config_document())
            except Exception as error:
                policy_touched = False
                conflicts.append(f'Could not inspect Orca policy changes ({error}); inspect Orca maintenance before installing.')
            if policy_touched:
                conflicts.append('An Orca update is incomplete and this release touches Orca policy; run sudo omctl host orca update-recover apply first.')
        elif not hold_active:
            try:
                lifecycle_guard()
            except PermissionError:
                _note_permission_gap(
                    'Orca maintenance',
                    'Conflicting Orca maintenance is unreadable (permission denied); inspect Orca before installing.',
                    conflicts, unverified,
                )
            except Exception as error:
                conflicts.append(f'Conflicting Orca maintenance is active ({error}); wait for it to finish before installing.')
        try:
            import om_admin_store, om_orca_restart
            seat_gap = om_orca_restart.recovery_status(om_admin_store.Store())
        except Exception as error:
            seat_gap = None
            conflicts.append(f'Could not read Orca seat recovery state ({error}); inspect the administrator store before installing.')
        if seat_gap:
            conflicts.append(f'Orca seat recovery is not settled: {seat_gap}. If it is still running, wait; otherwise resolve it before installing.')
        refusals.extend(conflicts)
    report = {'ok': not refusals, 'refusals': refusals, 'space': space, 'hand_edits': hand_edits, 'conflicts': conflicts, 'unverified': unverified}
    if check and refusals:
        raise ValueError(refusals[0])
    return report


def read_release_receipt(path, *, expected_uid, limit):
    """Read a bounded protected receipt without following links."""
    import om_pod_reads as pod_reads

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != expected_uid or info.st_mode & 0o022
                    or not 0 < info.st_size <= limit):
                return None
            raw = stream.read(limit + 1)
            record = pod_reads.loads(raw, parse_int=pod_reads._bounded_int) if len(raw) <= limit else None
    except (OSError, ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def read_sweep_ready(path=None, *, expected_uid=None):
    from om_kit import INSTALLED_OWNER

    marker = read_release_receipt(path or RECORD.with_name(SWEEP_READY_NAME),
                                  expected_uid=INSTALLED_OWNER if expected_uid is None else expected_uid,
                                  limit=SWEEP_READY_BYTES)
    if (marker is None or marker.get('schema_version') != 1
            or set(marker) - {'schema_version', 'version', 'source_commit', 'history', 'review_depth_cutover_at'}
            or not isinstance(marker.get('history', []), list)
            or len(marker.get('history', [])) > SWEEP_HISTORY_LIMIT):
        return None
    return marker


def _should_write_sweep_ready_in_apply(tx, *, code: int, role: str, lane_prepared=None, pending_recover=None) -> bool:
    """Gate release-sweep-ready.json behind the unified verdict (detached defers when lane is enabled)."""
    if code != 0 or role != 'dev' or tx.status != 'complete' or tx.pending_activation_unknown or not tx.source_commit:
        return False
    if lane_prepared is None and not lane.INSTALL_LANE_ENABLED:
        return True
    if os.environ.get('OM_DETACHED_RELEASE') == '1':
        return False
    seat_check = lambda: lane.seat_admission_check(tx)
    if lane_prepared is not None:
        settled = lane.evaluate_and_settle(lane_prepared[0], tx=tx, check_admission=seat_check)
        if pending_recover is not None and settled.get('recovery') == 'restore_intent_recorded':
            pending_recover.append(settled)
        return settled.get('status') == 'COMPLETE'
    res = lane.verify_installed(tx, check_admission=seat_check)
    return res.get('outcome') == 'pass'


def write_sweep_ready(tx, *, save_tx=True):
    """Publish the completion marker and dated install history together after the dev install succeeds."""
    marker = read_sweep_ready() or {}
    identity = {'schema_version': 1, 'version': tx.to_version, 'source_commit': tx.source_commit}
    same_release = all(marker.get(name) == value for name, value in identity.items())
    history = marker.get('history', [])
    if tx.installed_release_changed and not same_release:
        if tx.install_receipt_at is None:
            tx.install_receipt_at = tx.completed_at
            if save_tx:
                tx.save()
        at = datetime.fromisoformat(tx.install_receipt_at).astimezone(CHINA).isoformat(timespec='seconds')
        history = [*history, {'version': tx.to_version, 'source_commit': tx.source_commit, 'completed_at': at}]
        # Forward-only rollout. Only this writer's first changed install starts enforcement.
        # Neither retries nor eviction from the bounded cleanup history move that boundary.
        marker.setdefault('review_depth_cutover_at', at)
    receipt = dict(identity, history=history[-SWEEP_HISTORY_LIMIT:])
    if 'review_depth_cutover_at' in marker:
        receipt['review_depth_cutover_at'] = marker['review_depth_cutover_at']
    raw = json.dumps(receipt, separators=(',', ':')) + '\n'
    if len(raw.encode()) > SWEEP_READY_BYTES:
        raise ValueError('Oversize release completion marker')
    atomic(RECORD.with_name(SWEEP_READY_NAME), raw, 0o644)


def _read_unattended_browser_busy():
    """No live non-blocking browser-busy reader exists yet; returns UNKNOWN (fail-closed) until Piece C2."""
    import om_auto_install as ai
    return ai.UNKNOWN


def _read_unattended_cut_in_progress():
    """Release cuts run in GitHub Actions (outside om_admin_store); returns UNKNOWN (fail-closed) until Piece C2."""
    import om_auto_install as ai
    return ai.UNKNOWN


def _read_unattended_hermes_backup_busy():
    """Hermes backups run outside om_admin_store (under /run/om-hermes-management.lock); returns UNKNOWN until Piece C2."""
    import om_auto_install as ai
    return ai.UNKNOWN


def _unattended_in_lock_facts(p, tx, protected_source, job, *, orca_recovery: bool = False, store=None) -> dict:
    import shutil
    import om_admin_store as st
    import om_auto_install as ai
    import om_core
    import om_neighbour_restart as nr
    import om_release_jobs as rj

    verified = bool(protected_source and protected_source.get('origin') == 'github-release'
                    and protected_source.get('state') == 'verified')
    hand_edited = tuple(c.subject for c in p.by_class(GENERATED_CONFIG)
                        if c.action in ('conflict', 'not_tested'))
    try:
        disk_ok: object = shutil.disk_usage(inst.DEST.parent).free >= 256 * 1024 * 1024
    except OSError:
        disk_ok = ai.UNKNOWN

    # Release-property facts come from the verified unattended job record;
    # missing or non-bool values become UNKNOWN and fail closed.
    rel_facts = rj._extract_release_facts(job.get('release_facts') if isinstance(job, dict) else None)

    # Dynamic runtime facts read live under lock; strict=True fails closed on any corrupt op record.
    try:
        s = st.Store() if store is None else store
        ops = s.list(states={'starting', 'running', 'cancel-requested', 'unknown'}, strict=True)
        if not isinstance(ops, list):
            raise ValueError('unreadable ops')
        maint_busy: object = bool(p.maintenance or tx.maintenance
                                  or any(o.get('capability') in ('dev.system.maintain', 'dev.orca.maintain')
                                         for o in ops))
        reboot_op = any(o.get('capability') == 'dev.reboot' for o in ops)
    except Exception:
        maint_busy = ai.UNKNOWN
        reboot_op = None

    try:
        cut_busy: object = _read_unattended_cut_in_progress()
    except Exception:
        cut_busy = ai.UNKNOWN

    try:
        backup_busy: object = _read_unattended_hermes_backup_busy()
    except Exception:
        backup_busy = ai.UNKNOWN

    try:
        pend = om_core.reboot_pending()
        if reboot_op is None or pend is None:
            reboot_busy: object = ai.UNKNOWN
        else:
            reboot_busy = bool(reboot_op or pend)
    except Exception:
        reboot_busy = ai.UNKNOWN

    try:
        neighbour: object = nr.restart_blocker()
    except Exception:
        neighbour = ai.UNKNOWN

    try:
        browser_busy: object = _read_unattended_browser_busy()
    except Exception:
        browser_busy = ai.UNKNOWN

    return {
        'hold_active': False,             # proven: om_hold.assert_no_hold('release.promote') just succeeded under lock
        'cut_origin_verified': verified,
        'archive_verified': verified,
        'disk_space_ok': disk_ok,
        'hand_edited_files': hand_edited,
        'install_in_progress': False,     # proven: this process holds transaction_lock('dev') as the active install job
        'cut_in_progress': cut_busy,
        'hermes_backup_in_progress': backup_busy,
        'maintenance_in_progress': maint_busy,
        'reboot_in_progress': reboot_busy,
        'recovery_in_progress': bool(orca_recovery or p.resume_of),  # proven: checked orca_recovery & resume_of under lock
        'neighbour_blocker': neighbour,
        'browser_busy': browser_busy,
        'hermes_restart_needed': bool(p.by_class(HERMES)),
        **rel_facts,
    }


def _clear_unattended_started(version: str | None, commit: str | None) -> None:
    import om_release_jobs as rj
    if version and rj.BLOCKED_VERSIONS_PATH.parent.exists() and os.access(rj.BLOCKED_VERSIONS_PATH.parent, os.W_OK):
        try:
            cleared = rj.settle_blocked_version(
                version, succeeded=True, commit=commit or '',
                path=rj.BLOCKED_VERSIONS_PATH, expected_uid=os.geteuid())
            if not cleared:
                echo(f'Blocked-versions record {rj.BLOCKED_VERSIONS_PATH} could not clear started entry; version {version} stays blocked.')
        except (ValueError, OSError):
            echo(f'Blocked-versions record {rj.BLOCKED_VERSIONS_PATH} could not clear started entry; version {version} stays blocked.')


def _unattended_pre_exchange_check(version: str | None, commit: str | None, *, clear: bool = True) -> None:
    import om_release_jobs as rj
    ok, code = rj.check_unattended_lock()
    if ok:
        return
    if clear:
        _clear_unattended_started(version, commit)
    raise ControlStopError(f'Unattended install stopped before exchange ({code}); nothing was changed.')


def apply(role, *, scope=frozenset(), activate=False, missing=False, preflight=False, unattended=False) -> int:
    """Install and reconcile the reviewed release; compose maintenance only on request."""
    scope = for_role(scope, role)
    maintenance = bool(scope)
    if unattended:
        if role != 'dev' or maintenance or missing:
            raise ValueError('Unattended install supports dev release updates only (no maintenance or missing tools).')
        import om_release_jobs as rj
        ok, code = rj.check_unattended_lock()
        if not ok:
            raise ValueError(f'Unattended install refused ({code}); nothing was changed.')
    if role == 'dev':
        import om_hold
        om_hold.assert_no_hold('release.apply')
    inst.require_docker_free_kit(KIT, role, required=True)
    require_host(HOSTS[role])
    inst.owner_and_mount(role, maintenance=False)
    import om_orca
    start_stop = _read_control_stop() if role == 'dev' and lane.INSTALL_LANE_ENABLED else None
    if start_stop is not None and start_stop[0] != 'normal':
        raise ControlStopError(f'Administrator control mode is {start_stop[0]!r}; nothing was changed.')
    import om_kit
    pending_recover = []
    with transaction_lock(role):
        protected_source = om_kit.protected_identity(KIT.parent)
        om_kit.require_release_base(protected_source)
        inst.require_docker_free_kit(KIT, role, required=True)
        orca_recovery = False
        retired_effect = None
        if role == 'dev':
            import om_hold
            om_hold.assert_no_hold('release.apply')
            if preflight and lane.INSTALL_LANE_ENABLED:
                preflight_apply(role, scope=scope, check=True)
            from om_orca_update import incomplete, lifecycle_guard
            # A stuck Orca update must not lock out the release that fixes the updater: a release that leaves
            # Orca's runtime policy as it is installs, and the recovery runs afterwards with the fixed code.
            orca_recovery = incomplete()
            if not orca_recovery:
                lifecycle_guard()
            if lane.INSTALL_LANE_ENABLED:
                lane.check_previous()
                retired_effect = {}
                retired_preflight(effect=retired_effect)
            else:
                retired_preflight()
        p = plan(role, scope=scope)
        # Read before this run's record replaces it: a resumed run's source may already be promoted.
        previous = Transaction.load()
        resumed = previous if p.resume_of else None
        if orca_recovery:
            if maintenance or p.by_class(RUNTIME_POLICY):
                raise ValueError('An Orca update is incomplete, and this ' + ('maintenance' if maintenance else
                                 'release changes Orca\'s runtime policy') + ', so nothing was installed: recover Orca '
                                 'first (sudo omctl host orca update-recover apply).')
            echo('⚠ An Orca update is incomplete. This release leaves Orca\'s runtime policy as it is, so it installs '
                 'now; recover Orca afterwards: ask OM Hermes to update Orca, or sudo omctl host orca '
                 'update-recover apply.')
        tx_id = uuid.uuid4().hex
        fresh_service_inputs = _service_inputs(role, browser_changes(p.changes)) if resumed else None
        tx = Transaction(tx_id, role, iso_now().isoformat(), from_version=p.from_version,
                         to_version=p.to_version, source_sha=p.source_sha, resume_of=p.resume_of,
                         source_commit=protected_source['commit'] if protected_source is not None else None,
                         services=_carried_service_restarts(
                             previous, role, resumed,
                             tx_id=tx_id, fresh_inputs=fresh_service_inputs,
                         ),
                         maintenance='requested' if maintenance else None,
                         maintenance_scope=scope_name(scope))
        manifest = KIT.parent / 'SHA256SUMS'
        tx.manifest_sha256 = hashlib.sha256(manifest.read_bytes()).hexdigest() if manifest.is_file() else None
        if (previous and previous.installed_release_changed and previous.role == role == 'dev'
                and tx.source_commit and previous.source_commit == tx.source_commit and previous.to_version == tx.to_version
                and previous.manifest_sha256 == tx.manifest_sha256):
            tx.installed_release_changed = True
            tx.install_receipt_at = previous.install_receipt_at
        if previous and previous.role == role and (prior_incomplete := _incomplete_rollback_holds(previous.rollback_retention)):
            tx.rollback_retention = {'removed': [], 'bytes_removed': 0, 'blocked': prior_incomplete}
        tx.changes = {cls: [c.subject for c in p.by_class(cls)] for cls in CLASSES if p.by_class(cls)}
        if resumed:
            # Source may already be promoted. A retry that fails before activation must
            # still leave the next retry enough information to reconcile those units.
            for cls in (SOURCE, RUNTIME_POLICY, GENERATED_CONFIG):
                prior_paths = resumed.changes.get(cls, ())
                if cls == GENERATED_CONFIG:
                    prior_paths = [path for path in prior_paths if path == str(inst.BROWSER_POLICY)]
                if prior_paths:
                    tx.changes[cls] = sorted(set(prior_paths).union(tx.changes.get(cls, ())))
        if p.resume_of:
            echo('⚠ Previous release transaction did not complete.')
            echo('Resuming reconciliation from the verified release.')
        echo('\n' + render_plan(p, applying=True))
        if role == 'dev':
            import om_hold
            om_hold.assert_no_hold('release.apply')
        lane_prepared = None
        prior_installed = om_kit.installed_release() if role == 'dev' else None
        unattended_job = None
        if unattended:
            import om_release_jobs as rj
            unattended_job = rj.verify_unattended_job(tx.source_commit, tx.to_version)
        try:
            try:
                if role == 'dev':
                    tx.relay_transition = _relay_preflight(previous)
                tx.begin('contract-preflight')
                import om_project_contract as contract
                blocking = p.blocking()
                tx.workspace_preflight = {'summary': contract.summary(p.findings) if p.findings else {},
                                          'required': list(p.required_capabilities()),
                                          'blocking': [f.id for f in blocking]}
                if blocking:
                    tx.status = 'refused'; tx.done('refused'); tx.save()
                    echo(_blocked_report(p, blocking))
                    from omctl.model import Refused
                    raise Refused('Workspace contract blocks this release; nothing was installed.')
                tx.done()

                if role == 'dev':
                    import om_hold
                    om_hold.assert_no_hold('release.promote')
                prev_highest = lane.highest_attempted() if role == 'dev' and lane.INSTALL_LANE_ENABLED else None
                lane_prepared = lane.prepare(tx) if role == 'dev' and lane.INSTALL_LANE_ENABLED else None
                if unattended:
                    import om_release_jobs as rj
                    prior_commit = (prior_installed or {}).get('source_commit') or ''
                    try:
                        in_proof = rj.collect_unattended_proof(prior_commit, tx.source_commit or '')
                        rj.verify_unattended_in_lock(
                            unattended_job,
                            installed_version=(prior_installed or {}).get('version') or '',
                            target_version=tx.to_version or '',
                            target_commit=tx.source_commit or '',
                            in_proof=in_proof,
                            facts=_unattended_in_lock_facts(p, tx, protected_source, unattended_job,
                                                            orca_recovery=orca_recovery),
                        )
                    except BaseException:
                        if lane_prepared is not None:
                            lane.abort_before_exchange(lane_prepared, prev_highest)
                        raise
                before_exchange = None
                if lane_prepared is not None or unattended:
                    def before_exchange(stage=None):
                        import om_hold
                        if lane_prepared is not None and stage is not None:
                            lane.record_candidate(lane_prepared, stage)
                        try:
                            om_hold.assert_no_hold('release.promote')
                            if lane_prepared is not None:
                                now_stop = _read_control_stop()
                                if now_stop[0] != 'normal' or now_stop[1] != start_stop[1]:
                                    raise ControlStopError('Administrator control state stopped or epoch changed before exchange; nothing was changed.')
                            if unattended:
                                _unattended_pre_exchange_check(tx.to_version, tx.source_commit, clear=False)
                        except (ControlStopError, om_hold.StageDHoldError):
                            if unattended:
                                _clear_unattended_started(tx.to_version, tx.source_commit)
                            if lane_prepared is not None:
                                lane.abort_before_exchange(lane_prepared, prev_highest)
                            raise
                    before_exchange()
                    if lane_prepared is not None and lane.POD_PLACE_ENABLED:
                        owner_env, owner_uid, owner_gid, lock_ver = _pod_lane_context()
                        try:
                            lane.snapshot_pod_prior(
                                lane_prepared[0], home=HOME, current_release_root=inst.DEST, env=owner_env,
                                owner_uid=owner_uid, owner_gid=owner_gid, machine_lock_version=lock_ver,
                            )
                        except BaseException:
                            try:
                                lane_prepared[0]['restorable'] = False
                                lane.settle_hold(lane_prepared[0], 'pod_snapshot_failed')
                            except Exception:
                                pass
                            raise
                tx.begin('promote-source')
                if any(c.action != 'reconcile' for c in p.by_class(SOURCE) + p.by_class(RUNTIME_POLICY)):
                    sync_kw = {'before_exchange': before_exchange} if before_exchange is not None else {}
                    inst.sync_source(role, orca_recovery=orca_recovery, **sync_kw)
                    tx.installed_release_changed = role == 'dev' and bool(tx.source_commit)
                    tx.done()
                elif inst.sync_release_identity(role, orca_recovery=orca_recovery,
                                                **({'before_exchange': before_exchange} if before_exchange is not None else {})):
                    tx.installed_release_changed = role == 'dev' and bool(tx.source_commit)
                    tx.done('done', 'release identity updated; unchanged installed source retained')
                else:
                    tx.done('skipped', 'installed source and release identity already match the checkout')

                if lane_prepared is not None:
                    lane.bind(lane_prepared)
                if (protected_source and protected_source.get('origin') == 'github-release'
                        and not om_kit.release_matches(protected_source, om_kit.installed_release())):
                    raise ValueError('Installed release differs from the verified archive.')

                tx.begin('reconcile-config')
                # The retired projects drop-in was generated from this registry, before
                # a release adds default repos/profiles. Keep exact output in the existing
                # drift ledger so a retry after config reconciliation recognises it too.
                if role=='dev' and (p.by_class(RUNTIME_POLICY) or p.policy.get('state')=='DRIFT') and CONFIG.exists():
                    om_orca.remember_legacy_project_policy(inst.config())
                if lane_prepared is not None:
                    config_effect = {}
                    tx.phases[-1]['effect'] = config_effect
                    retirements = reconcile_config(role, effect=config_effect)
                else:
                    retirements = reconcile_config(role)
                if retirements:
                    forgotten = [path for path in retirements['forgotten'] if _reserved_retirement_file(role, path)]
                    if forgotten:
                        tx.phases[-1]['retirements'] = forgotten
                if role == 'dev' and lane_prepared is not None and any(str(inst.OM_COMMS_SERVICE) == c.subject for c in p.changes):
                    if ((lane_prepared[0].get('unit_baseline') or {}).get('states') or {}).get(OM_COMMS_UNIT) == 'active':
                        tx.phases[-1].setdefault('restarted_units', []).append(OM_COMMS_UNIT)
                tx.done()

                tx.begin('admin-migrate')
                if role == 'dev':
                    effects = [retired_effect] if lane_prepared is not None else None
                    if effects is not None:
                        admin_effect, pm_effect, cert_effect = {}, {}, {}
                        state, detail = migrate_admin(effect=admin_effect)
                        steps = (migrate_password_manager(effect=pm_effect), migrate_cert_window_guard(effect=cert_effect))
                        effects += [admin_effect, pm_effect, cert_effect]
                    else:
                        state, detail = migrate_admin()
                        steps = (migrate_password_manager(), migrate_cert_window_guard())
                    for step in steps:
                        if step is not None:
                            state = 'warning' if 'warning' in (state, step[0]) else state
                            detail = (detail + '; ' + step[1])[:900]
                    if effects is not None:
                        tx.phases[-1]['effect'] = _migration_summary(effects)
                    tx.done(state, detail)

                tx.begin('stage-policy')
                if role == 'dev' and (p.by_class(RUNTIME_POLICY) or p.policy.get('state') == 'DRIFT'):
                    tx.runtime_policy_generation = stage_policy(p.orca_active)
                    tx.runtime_policy_staged = True
                    tx.done()
                else:
                    tx.runtime_policy_staged = False
                    tx.done('skipped', 'policy unchanged')

                tx.begin('integrity')
                import om_kit
                failures, partial = om_kit.integrity()
                source_bad = [f for f in failures if not f.startswith('Managed configuration changed')]
                if source_bad:
                    raise ValueError('Installed source failed integrity: ' + '; '.join(source_bad[:5]))
                tx.config_reconciled = not [f for f in failures if f.startswith('Managed configuration changed')]
                if role == 'dev':
                    pod_drift = installed_pod_capacity_drift()
                    tx.phases[-1]['delivery_policy'] = {'status': 'drift' if pod_drift else 'match', 'detail': pod_drift}
                    if pod_drift:
                        echo('Delivery policy: ' + pod_drift)
                tx.done('done' if tx.config_reconciled else 'drift', '; '.join(failures)[:400])

                tx.begin('relay-restart')
                if role == 'dev':
                    changed_subjects = [c.subject for c in p.changes]
                    # A retry can need startup verification even when the kit is already installed.
                    tx.relay = restart_relay(tx)
                    tx.om_comms = restart_om_comms(changed_subjects, upgraded=p.from_version != p.to_version,
                                                   resumed=bool(p.resume_of))
                    tx.done({'restarted': 'done', 'failed': 'warning', 'pending': 'warning'}.get(tx.relay['state'], 'skipped'),
                            tx.relay['detail'])

                tx.begin('hermes-stage')
                if role == 'dev':
                    with update_progress('Hermes (release staging)') as progress:
                        tx.hermes = stage_hermes([c.subject for c in p.changes])
                        progress['result'] = tx.hermes.get('state', 'unknown')
                    tx.done('warning' if tx.hermes.get('state') in ('failed', 'blocked') else 'done',
                            str(tx.hermes.get('detail') or ''))

                tx.begin('browser-engine')
                if role == 'dev':
                    tx.browsers = browser_restarts(browser_changes(p.changes, resumed))
                    tx.browser = tx.browsers.get(instances.MAIN.name)
                    tx.browser_engine = install_browser_engine()
                    state = tx.browser_engine.get('state')
                    tx.done({'failed': 'warning', 'installed': 'done'}.get(state, 'skipped'),
                            str(tx.browser_engine.get('detail') or tx.browser_engine.get('ident') or state))

                tx.begin('record')
                activate_changed_services(tx, p.changes, resumed)
                if role == 'dev':
                    tx.browser_controllers = browser_controller_restarts()
                    _record_controller_activation(tx)
                import om_machine_update
                om_machine_update.release_pending(clear=True)
                om_machine_update.note_release()
                if role == 'dev':
                    pod_place_res = None
                    if lane_prepared is not None and lane.POD_PLACE_ENABLED:
                        pod_place_res = _place_pod_in_apply(lane_prepared)
                    reconcile_orca_lock()
                    pod_state = ((pod_place_res or {}).get('pod') or {}).get('state')
                    if pod_state is not None:
                        reconcile_pod_lock(pod_state=pod_state)
                    else:
                        reconcile_pod_lock()
                    _check_release_seats(tx)
                tx.pending_activation, tx.pending_activation_unknown = activation_pending(role)
                tx.status = 'complete'; tx.completed_at = iso_now().isoformat()
                tx.done()
            except BaseException as error:
                # A full or read-only filesystem must not replace the real failure with
                # the failure to write it down: the operator needs the first one.
                if tx.status != 'refused':
                    try:
                        if _is_confirmation_stop_before_changes(tx, error):
                            tx.stop_before_changes(error)
                            echo(_stopped_report(tx, error))
                        else:
                            tx.fail(error)
                            if role == 'dev' and any(ph['name'] == 'promote-source' for ph in tx.phases):
                                tx.browser_controllers = browser_controller_restarts()
                                _record_controller_activation(tx)
                                tx.save()
                            echo(_failure_report(tx, error))
                    except BaseException as recording:
                        echo('⚠ Could not finish the failure report (' + type(recording).__name__
                              + '); the error below is the original one.', file=sys.stderr)
                raise
            echo(_report(p, tx, maintenance))
            code = 0 if tx.config_reconciled and not tx.pending_activation_unknown else 1
            if missing:
                if lane_prepared is not None:
                    # Intent precedes package/tool effects, including an interrupted
                    # or unanswered attempt. Kit-only restore cannot undo maintenance.
                    tx.maintenance = 'requested'
                    tx.save()
                # After the release, so the reviewed pins and installers it names are the installed ones.
                import om_machine_update
                missing_code = om_machine_update.apply_missing(KIT, role)
                if lane_prepared is not None:
                    tx.maintenance = 'accepted' if missing_code == 0 else 'failed'
                    tx.save()
                code = max(code, missing_code)
            if maintenance:
                tx.begin('maintenance')
                try:
                    run_maintenance(role, p.maintenance, scope)
                except BaseException as error:
                    tx.maintenance = 'failed'
                    try:
                        tx.fail(error)
                    except BaseException:
                        pass          # om_machine_update keeps its own phase record
                    raise
                tx.maintenance = 'accepted'
                tx.pending_activation, tx.pending_activation_unknown = activation_pending(role)
                tx.done()
                tx.save()
            if maintenance:
                echo(maintenance_done_line(tx))
            if code == 0 and not tx.pending_activation_unknown and lane_prepared is None:
                record_rollback_retention(tx, inst.DEST, inst.ROLLBACK)
            if lane_prepared is not None and os.environ.get('OM_DETACHED_RELEASE') != '1' and (code != 0 or tx.pending_activation_unknown):
                reason = ('pending_activation_unknown' if tx.pending_activation_unknown
                          else 'config_drift' if not tx.config_reconciled else 'apply_nonzero')
                lane.settle_hold(lane_prepared[0], reason)
            if code == 0 and role == 'dev' and tx.status == 'complete' and not tx.pending_activation_unknown and tx.source_commit:
                if _should_write_sweep_ready_in_apply(tx, code=code, role=role, lane_prepared=lane_prepared,
                                                      pending_recover=pending_recover):
                    # The completion marker, written once after the unified verdict passes.
                    if lane_prepared is not None:
                        record_rollback_retention(tx, inst.DEST, inst.ROLLBACK)
                    write_sweep_ready(tx)
                elif not pending_recover and not (os.environ.get('OM_DETACHED_RELEASE') == '1' and (lane_prepared is not None or lane.INSTALL_LANE_ENABLED)):
                    echo('Unified release verdict did not pass; release-sweep-ready.json was not written. '
                         'After fixing the cause, re-run sudo omctl host update apply '
                         '(re-runs the verdict on the installed candidate with no second exchange).')
                    code = max(code, 1)
            result_code = max(code, 1) if tx.pending_activation_unknown else code
            deferred_verdict = (os.environ.get('OM_DETACHED_RELEASE') == '1'
                                and (lane_prepared is not None or lane.INSTALL_LANE_ENABLED))
            if (role == 'dev' and result_code == 0 and tx.status == 'complete'
                    and not tx.pending_activation_unknown and not pending_recover and not deferred_verdict
                    and not unattended):
                import om_release_jobs as rj
                if rj.BLOCKED_VERSIONS_PATH.parent.exists() and os.access(rj.BLOCKED_VERSIONS_PATH.parent, os.W_OK):
                    note = rj.reconcile_ordinary_blocked_versions(
                        (prior_installed or {}).get('version'), tx.to_version,
                        prior_commit=(prior_installed or {}).get('source_commit') or '',
                        path=rj.BLOCKED_VERSIONS_PATH, expected_uid=os.geteuid())
                    if note:
                        echo(note)
        except BaseException:
            if lane_prepared is not None and os.environ.get('OM_DETACHED_RELEASE') != '1':
                try:
                    lstate, live = lane.read_record()
                    if lstate == 'good':
                        if live.get('transaction_id') == lane_prepared[0].get('transaction_id'):
                            if live.get('snapshot') is None and live.get('restorable') is None:
                                live['restorable'] = False
                            lane.settle_hold(live, 'apply_exception')
                    elif lstate == 'missing':
                        if lane_prepared[0].get('snapshot') is None and lane_prepared[0].get('restorable') is None:
                            lane_prepared[0]['restorable'] = False
                        lane.settle_hold(lane_prepared[0], 'apply_exception')
                except Exception:
                    pass
            raise
    if pending_recover:
        res = lane.run_pending_recover(pending_recover[0])
        if res.get('status') == 'FAILED_RESTORED':
            echo(f"Automatic return restored prior version {((res.get('record') or {}).get('prior') or {}).get('version') or 'unknown'}.")
            if role == 'dev' and tx.to_version:
                import om_release_jobs as rj
                if rj.BLOCKED_VERSIONS_PATH.parent.exists() and os.access(rj.BLOCKED_VERSIONS_PATH.parent, os.W_OK):
                    try:
                        with transaction_lock(role):
                            settled = rj.settle_blocked_version(
                                tx.to_version, succeeded=False,
                                commit=tx.source_commit or '', reason='automatic_return',
                                path=rj.BLOCKED_VERSIONS_PATH, expected_uid=os.geteuid())
                        if not settled:
                            echo(f'Blocked-versions record {rj.BLOCKED_VERSIONS_PATH} is unreadable; failed version {tx.to_version} remains unsettled.')
                    except (ValueError, OSError):
                        echo(f'Blocked-versions record {rj.BLOCKED_VERSIONS_PATH} could not be updated; failed version {tx.to_version} remains unsettled.')
        elif res.get('status') == 'RESTORE':
            echo(f"Automatic return left in RESTORE ({res.get('code') or 'recovery_incomplete'}). Recovery command: {res.get('recovery_command') or ''}")
        else:
            echo(f"Automatic return settled {res.get('status')}: {res.get('reason') or ''}")
        return max(result_code, 1)
    return result_code
