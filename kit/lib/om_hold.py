"""Fixed read-only Maintenance hold fence for /var/lib/om-hold/hold.

Pins the native root-owned ancestor chain (/ -> var -> lib -> om-hold)
without following symlinks using O_PATH|O_DIRECTORY|O_NOFOLLOW and probes
``hold`` inside the pinned parent descriptor. Any present entry (regular file,
empty or corrupt record, symlink, dangling symlink, directory, or special file)
or any missing /var or /var/lib, foreign, group/world-writable, symlinked, or
unsearchable/unreadable ancestor refuses admission. Only confirmed absence of
``hold`` under the pinned dedicated directory—or first-upgrade absence of
``om-hold`` itself proven under a pinned trusted ``/var/lib``—permits
admission.

This module is strictly read-only and has no production path override, no
environment override, no payload exception, no publisher, and no clear command.
"""
from __future__ import annotations

from dataclasses import dataclass
import errno
import os
import pathlib
import stat

from om_core import HOME
from omctl.model import Refused

HOLD_ROOT = pathlib.Path('/')
HOLD_ANCESTORS = ('var', 'lib', 'om-hold')
HOLD_NAME = 'hold'
HOLD_PATH = HOLD_ROOT.joinpath(*HOLD_ANCESTORS, HOLD_NAME)
CUSTODY_UID = 0
_UNSET = object()


def _validated_home(home=_UNSET) -> pathlib.Path:
    import om_settings
    raw = HOME if home is _UNSET else home
    home_str = str(raw) if raw is not None else ''
    err = om_settings._check_value(om_settings._BY_SECTION['']['home'], home_str)
    if err:
        raise ValueError(err)
    return pathlib.Path(home_str)


_CANONICAL_HOME = _validated_home()
RECORDS_HOME = _CANONICAL_HOME

_DIR_FLAGS = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_ENTRY_FLAGS = os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC


@dataclass(frozen=True)
class HoldState:
    admitted: bool
    reason: str


class StageDHoldError(Refused):
    """Public-safe refusal when the fixed Maintenance hold is active or custody is unproved."""

    def __init__(self, reason: str, *, boundary: str = ''):
        self.reason = reason
        self.boundary = boundary
        where = f' ({boundary})' if boundary else ''
        super().__init__(
            f'Maintenance hold blocks this action{where}: {reason} ({HOLD_PATH}).'
        )


def _valid_segment(name: object) -> bool:
    return (type(name) is str and bool(name) and name not in ('.', '..')
            and '/' not in name and '\0' not in name)


def _custody_failure(info: os.stat_result, expected_uid: int) -> str | None:
    if not stat.S_ISDIR(info.st_mode):
        return 'non-directory-ancestor'
    if info.st_nlink <= 0:
        return 'unlinked-parent'
    if info.st_uid != expected_uid:
        return 'foreign-custody'
    if stat.S_IMODE(info.st_mode) & 0o022:
        return 'writable-custody'
    return None


def _errno_reason(code: int | None, *, missing: str = 'missing-parent') -> str:
    if code == errno.ENOENT:
        return missing
    if code == errno.ELOOP:
        return 'symlink-ancestor'
    if code == errno.ENOTDIR:
        return 'non-directory-ancestor'
    return 'unreadable-custody'


def probe() -> HoldState:
    """Probe the fixed Maintenance hold path read-only without following symlinks."""
    root = HOLD_ROOT
    ancestors = HOLD_ANCESTORS
    name = HOLD_NAME
    expected_uid = CUSTODY_UID

    if (not isinstance(root, pathlib.Path) or not root.is_absolute()
            or not isinstance(ancestors, tuple) or not ancestors
            or not all(_valid_segment(part) for part in ancestors)
            or not _valid_segment(name)
            or type(expected_uid) is not int or expected_uid < 0):
        return HoldState(False, 'unsafe-custody')

    try:
        fd = os.open(root, _DIR_FLAGS)
    except OSError as exc:
        return HoldState(False, _errno_reason(exc.errno))

    try:
        try:
            failure = _custody_failure(os.fstat(fd), expected_uid)
        except OSError as exc:
            return HoldState(False, _errno_reason(exc.errno))
        if failure is not None:
            return HoldState(False, failure)

        last_idx = len(ancestors) - 1
        for idx, part in enumerate(ancestors):
            try:
                child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except OSError as exc:
                if idx == last_idx and exc.errno == errno.ENOENT:
                    # First-upgrade absence of the dedicated directory is admitted only
                    # when ENOENT is observed under a pinned, custody-verified /var/lib.
                    try:
                        failure = _custody_failure(os.fstat(fd), expected_uid)
                    except OSError as stat_exc:
                        return HoldState(False, _errno_reason(stat_exc.errno))
                    if failure is not None:
                        return HoldState(False, failure)
                    return HoldState(True, 'absent-parent')
                if exc.errno == errno.ENOTDIR:
                    try:
                        if stat.S_ISLNK(os.stat(part, dir_fd=fd, follow_symlinks=False).st_mode):
                            return HoldState(False, 'symlink-ancestor')
                    except OSError:
                        return HoldState(False, 'unreadable-custody')
                return HoldState(False, _errno_reason(exc.errno))
            os.close(fd)
            fd = child
            try:
                failure = _custody_failure(os.fstat(fd), expected_uid)
            except OSError as exc:
                return HoldState(False, _errno_reason(exc.errno))
            if failure is not None:
                return HoldState(False, failure)

        try:
            entry_fd = os.open(name, _ENTRY_FLAGS, dir_fd=fd)
        except FileNotFoundError:
            try:
                failure = _custody_failure(os.fstat(fd), expected_uid)
            except OSError as exc:
                return HoldState(False, _errno_reason(exc.errno))
            if failure is not None:
                return HoldState(False, failure)
            return HoldState(True, 'absent')
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return HoldState(False, 'hold-symlink')
            return HoldState(False, 'unreadable-custody')

        try:
            info = os.fstat(entry_fd)
            if stat.S_ISLNK(info.st_mode):
                return HoldState(False, 'hold-symlink')
            return HoldState(False, 'hold-present')
        except OSError:
            return HoldState(False, 'unreadable-custody')
        finally:
            os.close(entry_fd)
    finally:
        os.close(fd)


def hold_active() -> bool:
    """Return True whenever admission is refused (present hold or unproved custody)."""
    return not probe().admitted


def assert_no_hold(boundary: str = '') -> None:
    """Refuse unless the fixed Maintenance hold is positively absent under its pinned parent."""
    state = probe()
    if not state.admitted:
        raise StageDHoldError(state.reason, boundary=boundary)


def _check_endpoint_custody(
    endpoint: pathlib.Path,
    *,
    home_root: pathlib.Path,
    expected_uid: int,
    boundary: str,
) -> None:
    if not isinstance(endpoint, pathlib.Path) or not endpoint.is_absolute():
        raise StageDHoldError('records-endpoint-unsafe-path', boundary=boundary)
    if endpoint.is_relative_to(home_root):
        base = home_root
        rel_parts = endpoint.relative_to(home_root).parts
    else:
        base = endpoint.parent
        rel_parts = (endpoint.name,) if endpoint.name else ()
    if not rel_parts or not all(_valid_segment(part) for part in rel_parts):
        raise StageDHoldError('records-endpoint-unsafe-path', boundary=boundary)

    try:
        fd = os.open(base, _ENTRY_FLAGS)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise StageDHoldError('records-endpoint-' + _errno_reason(exc.errno), boundary=boundary) from None

    try:
        try:
            base_info = os.fstat(fd)
        except OSError as exc:
            raise StageDHoldError('records-endpoint-' + _errno_reason(exc.errno), boundary=boundary) from None
        if stat.S_ISLNK(base_info.st_mode):
            raise StageDHoldError('records-endpoint-symlink', boundary=boundary)
        if not stat.S_ISDIR(base_info.st_mode):
            raise StageDHoldError('records-endpoint-non-directory', boundary=boundary)
        if base == home_root:
            if base_info.st_uid not in (0, expected_uid):
                raise StageDHoldError('records-endpoint-foreign-custody', boundary=boundary)
            if stat.S_IMODE(base_info.st_mode) & 0o022:
                raise StageDHoldError('records-endpoint-writable-custody', boundary=boundary)

        last_idx = len(rel_parts) - 1
        for idx, part in enumerate(rel_parts):
            try:
                child = os.open(part, _ENTRY_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                return
            except OSError as exc:
                raise StageDHoldError('records-endpoint-' + _errno_reason(exc.errno), boundary=boundary) from None
            os.close(fd)
            fd = child
            try:
                info = os.fstat(fd)
            except OSError as exc:
                raise StageDHoldError('records-endpoint-' + _errno_reason(exc.errno), boundary=boundary) from None
            if stat.S_ISLNK(info.st_mode):
                raise StageDHoldError('records-endpoint-symlink', boundary=boundary)
            if not stat.S_ISDIR(info.st_mode):
                raise StageDHoldError('records-endpoint-non-directory', boundary=boundary)
            if info.st_nlink <= 0:
                raise StageDHoldError('records-endpoint-unlinked', boundary=boundary)
            if idx == last_idx:
                if info.st_uid != expected_uid:
                    raise StageDHoldError('records-endpoint-foreign-custody', boundary=boundary)
            elif info.st_uid not in (0, expected_uid):
                raise StageDHoldError('records-endpoint-foreign-custody', boundary=boundary)
            if stat.S_IMODE(info.st_mode) & 0o022:
                raise StageDHoldError('records-endpoint-writable-custody', boundary=boundary)
    finally:
        os.close(fd)


def assert_records_endpoints_custody(
    records_root: pathlib.Path | None,
    records_state: pathlib.Path | None,
    *,
    boundary: str = '',
    owner_uid: int | None = None,
    home_root: pathlib.Path | None = None,
) -> None:
    """Refuse if any present records/state endpoint or ancestor is a symlink, foreign-owned, or writable."""
    expected_uid = os.geteuid() if owner_uid is None else owner_uid
    if type(expected_uid) is not int or expected_uid < 0:
        raise StageDHoldError('records-endpoint-unsafe-custody', boundary=boundary)
    root = RECORDS_HOME if home_root is None else home_root
    for endpoint in (records_root, records_state):
        if endpoint is not None:
            target = endpoint
            if (home_root is None and root != _CANONICAL_HOME
                    and isinstance(endpoint, pathlib.Path) and endpoint.is_relative_to(_CANONICAL_HOME)):
                target = root / endpoint.relative_to(_CANONICAL_HOME)
            _check_endpoint_custody(target, home_root=root, expected_uid=expected_uid, boundary=boundary)
