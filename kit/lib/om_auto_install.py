"""Pure unattended release-install decision function (#169 Piece B).

Takes explicit known or unknown values and returns all refusal, card, and defer
reasons. Every unknown or invalid input fails closed (do not install). Performs
no I/O, subprocess, clock, or environment reads.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re

import om_admin_store as admin_store
import om_core

UNKNOWN = object()

SPECIAL_CHANGE_FACTS = (
    'requires_reboot',
    'irreversible_layout_change',
    'requires_spending',
    'changes_passwords',
    'risks_data_loss',
)
RELEASE_FACT_KEYS = ('layout_compatible', *SPECIAL_CHANGE_FACTS)
_SPECIAL_CHANGE_ID_RE = re.compile(r'\A[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z')
_SPECIAL_CHANGE_MAX_BYTES = 262144
_SPECIAL_CHANGE_SUMMARY_MAX = 200
_SPECIAL_CHANGE_KEYS = frozenset({'id', 'fact', 'summary'})
_SPECIAL_CHANGE_DOC_KEYS = frozenset({'schema_version', 'entries'})

_VERSION_RE = re.compile(r'\A(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z')
_VALID_STAGES = frozenset({'pre_download', 'in_lock', 'after_exchange'})


@dataclass(frozen=True)
class Reason:
    kind: str  # 'refuse', 'card', or 'defer'
    code: str
    message: str


@dataclass(frozen=True)
class InstallDecision:
    action: str  # 'install', 'card', 'defer', or 'refuse'
    reasons: tuple[Reason, ...]
    defer_browser_restart: bool = False
    restart_hermes: bool = False

    @property
    def allow_install(self) -> bool:
        return self.action == 'install'

    def codes(self) -> tuple[str, ...]:
        return tuple(reason.code for reason in self.reasons)


@dataclass(frozen=True)
class InstallInputs:
    stage: object = UNKNOWN
    admin_state: object = UNKNOWN
    store_foreign: object = UNKNOWN
    hold_active: object = UNKNOWN
    cut_origin_verified: object = UNKNOWN
    archive_verified: object = UNKNOWN
    layout_compatible: object = UNKNOWN
    installed_version: object = UNKNOWN
    target_version: object = UNKNOWN
    failed_versions: object = UNKNOWN
    reversed_versions: object = UNKNOWN
    disk_space_ok: object = UNKNOWN
    hand_edited_files: object = UNKNOWN
    requires_reboot: object = UNKNOWN
    irreversible_layout_change: object = UNKNOWN
    requires_spending: object = UNKNOWN
    changes_passwords: object = UNKNOWN
    risks_data_loss: object = UNKNOWN
    changed_files: object = UNKNOWN
    protected_files: object = UNKNOWN
    deep_reviewed_files: object = UNKNOWN
    install_in_progress: object = UNKNOWN
    cut_in_progress: object = UNKNOWN
    hermes_backup_in_progress: object = UNKNOWN
    maintenance_in_progress: object = UNKNOWN
    reboot_in_progress: object = UNKNOWN
    recovery_in_progress: object = UNKNOWN
    neighbour_blocker: object = UNKNOWN
    browser_busy: object = UNKNOWN
    hermes_restart_needed: object = UNKNOWN


def _no_duplicate_keys(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError('duplicate key')
        out[k] = v
    return out


def parse_special_changes(raw_text: str) -> tuple[dict, ...] | None:
    """Strictly parse kit/special-changes.json. Any syntax, schema, duplicate, or control-char error -> None."""
    if not isinstance(raw_text, str) or len(raw_text.encode('utf-8', errors='surrogatepass')) > _SPECIAL_CHANGE_MAX_BYTES:
        return None
    try:
        doc = json.loads(raw_text, object_pairs_hook=_no_duplicate_keys)
    except (ValueError, RecursionError):
        return None
    if not isinstance(doc, dict) or set(doc) != _SPECIAL_CHANGE_DOC_KEYS:
        return None
    if type(doc['schema_version']) is not int or doc['schema_version'] != 1:
        return None
    entries = doc['entries']
    if not isinstance(entries, list):
        return None
    seen_ids: set[str] = set()
    parsed: list[dict] = []
    for item in entries:
        if not isinstance(item, dict) or set(item) != _SPECIAL_CHANGE_KEYS:
            return None
        ident, fact, summary = item['id'], item['fact'], item['summary']
        if not isinstance(ident, str) or not _SPECIAL_CHANGE_ID_RE.fullmatch(ident) or ident in seen_ids:
            return None
        if fact not in SPECIAL_CHANGE_FACTS:
            return None
        if (not isinstance(summary, str) or not (1 <= len(summary) <= _SPECIAL_CHANGE_SUMMARY_MAX)
                or summary != summary.strip()
                or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in summary)):
            return None
        seen_ids.add(ident)
        parsed.append({'id': ident, 'fact': fact, 'summary': summary})
    return tuple(parsed)


def compare_special_changes(installed_entries, target_entries) -> tuple[dict[str, object], tuple[dict, ...]]:
    """Compare installed vs target special-change entries. Missing, malformed, removed, or altered -> UNKNOWN."""
    unknown_facts = {f: UNKNOWN for f in SPECIAL_CHANGE_FACTS}
    if installed_entries is None or target_entries is None:
        return unknown_facts, ()
    target_by_id = {e['id']: e for e in target_entries}
    installed_ids: set[str] = set()
    for entry in installed_entries:
        t_entry = target_by_id.get(entry['id'])
        if t_entry != entry:
            return unknown_facts, ()
        installed_ids.add(entry['id'])
    new_entries = tuple(e for e in target_entries if e['id'] not in installed_ids)
    facts = {f: any(e['fact'] == f for e in new_entries) for f in SPECIAL_CHANGE_FACTS}
    return facts, new_entries


def parse_install_layout(release_py_bytes: bytes) -> str | None:
    """Extract the unique INSTALL_LAYOUT constant from om_release.py bytes, or None if missing/ambiguous."""
    if not isinstance(release_py_bytes, (bytes, bytearray)):
        return None
    matches = [line.strip() for line in release_py_bytes.splitlines() if line.lstrip().startswith(b'INSTALL_LAYOUT')]
    if len(matches) != 1:
        return None
    m = re.fullmatch(rb"INSTALL_LAYOUT\s*=\s*'([^']+)'", matches[0])
    return m.group(1).decode('ascii') if m else None


def parse_version(value) -> tuple[int, ...] | None:
    if not isinstance(value, str) or not _VERSION_RE.fullmatch(value):
        return None
    key = om_core.os_version_key(value)
    return key or None


def _parse_version_set(value) -> set[tuple[int, ...]] | None:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return None
    parsed: set[tuple[int, ...]] = set()
    for item in value:
        ver = parse_version(item)
        if ver is None:
            return None
        parsed.add(ver)
    return parsed


def _is_bool(value) -> bool:
    return type(value) is bool


def _is_str_collection(value) -> bool:
    return (isinstance(value, (list, tuple, set, frozenset))
            and all(isinstance(item, str) and bool(item.strip()) for item in value))


_MODE_OID = re.compile(r'[0-7]{6} [0-9a-f]{40}\Z')


def _is_digest_value(v) -> bool:
    if not isinstance(v, str) or not v or v != v.strip():
        return False
    return _MODE_OID.fullmatch(v) is not None or not any(ch.isspace() for ch in v)


def _is_digest_map(value) -> bool:
    return (isinstance(value, dict)
            and all(isinstance(k, str) and bool(k.strip()) and _is_digest_value(v)
                    for k, v in value.items()))


def _check_required_true(reasons, value, false_code, false_msg, unknown_code, unknown_msg):
    if value is not True:
        reasons.append(Reason('refuse', false_code, false_msg) if value is False
                       else Reason('refuse', unknown_code, unknown_msg))


def _check_flag(reasons, value, true_kind, true_code, true_msg, unknown_code, unknown_msg):
    if value is not False:
        reasons.append(Reason(true_kind, true_code, true_msg) if value is True
                       else Reason('refuse', unknown_code, unknown_msg))


def decide(inputs: InstallInputs) -> InstallDecision:
    """Decide whether an unattended release install may proceed, returning all reasons."""
    if not isinstance(inputs, InstallInputs):
        return InstallDecision(
            action='refuse',
            reasons=(Reason('refuse', 'inputs_invalid', 'Install decision inputs are missing or invalid.'),),
        )

    reasons: list[Reason] = []

    if inputs.stage == 'after_exchange':
        reasons.append(Reason('refuse', 'after_exchange',
                              'Exchange already happened; finish settling or return and start nothing else.'))
    elif not isinstance(inputs.stage, str) or inputs.stage not in _VALID_STAGES:
        reasons.append(Reason('refuse', 'stage_unknown', 'Install check stage is unknown.'))

    _check_flag(reasons, inputs.store_foreign, 'refuse',
                'store_foreign', 'Administrator store is foreign; automatic installs are off.',
                'store_foreign_unknown', 'Administrator store foreign state is unknown.')

    if not isinstance(inputs.admin_state, dict):
        reasons.append(Reason('refuse', 'setting_unknown', 'Automatic-install setting is missing or unreadable.'))
    else:
        mode = inputs.admin_state.get('mode')
        if mode == 'stopped':
            reasons.append(Reason('refuse', 'stop_active', 'Administration Stop is active.'))
        elif mode != 'normal':
            reasons.append(Reason('refuse', 'mode_unknown', 'Administration mode is unknown or invalid.'))
        if not admin_store.installs_on(dict(inputs.admin_state, mode='normal')):
            reasons.append(Reason('refuse', 'setting_off', 'Automatic installs are turned off.'))

    _check_flag(reasons, inputs.hold_active, 'refuse',
                'hold_active', 'Stop hold is active.',
                'hold_unknown', 'Stop hold state is unknown.')

    for field, fc, fm, uc, um in (
        (inputs.cut_origin_verified, 'origin_unverified', 'Release origin on main is not verified.',
         'origin_unknown', 'Release origin verification state is unknown.'),
        (inputs.archive_verified, 'archive_unverified', 'Release archive and base do not match.',
         'archive_unknown', 'Release archive verification state is unknown.'),
        (inputs.layout_compatible, 'layout_incompatible', 'Release layout is not compatible with this host.',
         'layout_unknown', 'Release layout compatibility is unknown.'),
        (inputs.disk_space_ok, 'low_disk_space', 'Not enough staging disk space for the release.',
         'disk_space_unknown', 'Staging disk space state is unknown.'),
    ):
        _check_required_true(reasons, field, fc, fm, uc, um)

    installed_ver = parse_version(inputs.installed_version)
    if installed_ver is None:
        reasons.append(Reason('refuse', 'installed_version_unknown', 'Installed release version is unknown.'))
    target_ver = parse_version(inputs.target_version)
    if target_ver is None:
        reasons.append(Reason('refuse', 'target_version_unknown', 'Target release version is unknown.'))
    if installed_ver is not None and target_ver is not None and target_ver <= installed_ver:
        reasons.append(Reason('refuse', 'not_newer', 'Target release is not newer than the installed release.'))

    failed_set = _parse_version_set(inputs.failed_versions)
    if failed_set is None:
        reasons.append(Reason('refuse', 'failed_versions_unknown', 'Failed release history is unknown.'))
    elif target_ver is not None and target_ver in failed_set:
        reasons.append(Reason('refuse', 'version_already_failed',
                              'Target version failed previously and will not be retried.'))

    reversed_set = _parse_version_set(inputs.reversed_versions)
    if reversed_set is None:
        reasons.append(Reason('refuse', 'reversed_versions_unknown', 'Reversed release history is unknown.'))
    elif target_ver is not None and target_ver in reversed_set:
        reasons.append(Reason('refuse', 'version_manually_reversed',
                              'Target version was reversed by hand and will not be retried.'))

    if not _is_str_collection(inputs.hand_edited_files):
        reasons.append(Reason('refuse', 'hand_edits_unknown', 'Hand-edited file state is unknown.'))
    elif inputs.hand_edited_files:
        listed = ', '.join(sorted(set(inputs.hand_edited_files)))
        reasons.append(Reason('card', 'hand_edited_files',
                              'Hand-edited files require an owner card: ' + listed))

    for field, code, card_msg, unknown_code, unknown_msg in (
        (inputs.requires_reboot, 'reboot_required', 'Install requires a reboot; owner card required.',
         'reboot_unknown', 'Reboot requirement is unknown.'),
        (inputs.irreversible_layout_change, 'irreversible_layout',
         'Install makes an irreversible layout change; owner card required.',
         'irreversible_layout_unknown', 'Irreversible layout change state is unknown.'),
        (inputs.requires_spending, 'spending_required', 'Install incurs spending; owner card required.',
         'spending_unknown', 'Spending impact is unknown.'),
        (inputs.changes_passwords, 'password_change', 'Install changes passwords; owner card required.',
         'password_change_unknown', 'Password change impact is unknown.'),
        (inputs.risks_data_loss, 'data_loss_risk', 'Install risks data loss; owner card required.',
         'data_loss_unknown', 'Data loss risk is unknown.'),
    ):
        _check_flag(reasons, field, 'card', code, card_msg, unknown_code, unknown_msg)

    changed_ok = _is_digest_map(inputs.changed_files)
    if not changed_ok:
        reasons.append(Reason('refuse', 'changed_files_unknown', 'Changed release files are unknown.'))
    protected_ok = _is_str_collection(inputs.protected_files)
    if not protected_ok:
        reasons.append(Reason('refuse', 'protected_files_unknown', 'Protected file list is unknown.'))
    reviewed_ok = _is_digest_map(inputs.deep_reviewed_files)
    if not reviewed_ok:
        reasons.append(Reason('refuse', 'deep_review_unknown', 'Deep-review coverage is missing or unreadable (no proof).'))
    if changed_ok and protected_ok and reviewed_ok:
        uncovered = [
            path for path in sorted(set(inputs.protected_files))
            if path not in inputs.changed_files
            or inputs.deep_reviewed_files.get(path) != inputs.changed_files[path]
        ]
        if uncovered:
            reasons.append(Reason('card', 'uncovered_protected_files',
                                  'Protected files without a passed deep review on exact content require an owner card: '
                                  + ', '.join(uncovered)))

    for field, code, defer_msg, unknown_code, unknown_msg in (
        (inputs.install_in_progress, 'install_in_progress', 'Another installation is in progress.',
         'install_in_progress_unknown', 'Concurrent installation state is unknown.'),
        (inputs.cut_in_progress, 'cut_in_progress', 'A release cut is in progress.',
         'cut_in_progress_unknown', 'Release cut state is unknown.'),
        (inputs.hermes_backup_in_progress, 'hermes_backup_in_progress', 'A Hermes backup is in progress.',
         'hermes_backup_unknown', 'Hermes backup state is unknown.'),
        (inputs.maintenance_in_progress, 'maintenance_in_progress', 'Maintenance is in progress.',
         'maintenance_unknown', 'Maintenance state is unknown.'),
        (inputs.reboot_in_progress, 'reboot_in_progress', 'A reboot is in progress.',
         'reboot_in_progress_unknown', 'Reboot-in-progress state is unknown.'),
        (inputs.recovery_in_progress, 'recovery_in_progress', 'Recovery is in progress.',
         'recovery_unknown', 'Recovery state is unknown.'),
    ):
        _check_flag(reasons, field, 'defer', code, defer_msg, unknown_code, unknown_msg)

    if inputs.neighbour_blocker is None:
        pass
    elif isinstance(inputs.neighbour_blocker, str) and inputs.neighbour_blocker.strip():
        reasons.append(Reason('defer', 'neighbour_busy', inputs.neighbour_blocker.strip()))
    else:
        reasons.append(Reason('refuse', 'neighbour_unknown', 'Neighbour busy state is unknown.'))

    defer_browser_restart = inputs.browser_busy if _is_bool(inputs.browser_busy) else False
    if not _is_bool(inputs.browser_busy):
        reasons.append(Reason('refuse', 'browser_state_unknown', 'Browser busy state is unknown.'))

    restart_hermes = inputs.hermes_restart_needed if _is_bool(inputs.hermes_restart_needed) else False
    if not _is_bool(inputs.hermes_restart_needed):
        reasons.append(Reason('refuse', 'hermes_state_unknown', 'Hermes restart state is unknown.'))

    kinds = {reason.kind for reason in reasons}
    action = next((k for k in ('refuse', 'card', 'defer') if k in kinds), 'install')
    return InstallDecision(action=action, reasons=tuple(reasons),
                           defer_browser_restart=defer_browser_restart, restart_hermes=restart_hermes)
