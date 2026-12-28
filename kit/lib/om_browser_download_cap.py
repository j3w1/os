"""Fixed-size 2,000,000,000-byte download staging filesystem for main OM Browser (#681).

Only the authorized main OM Browser instance (`instances.MAIN`) uses this capped ext4 loop mount
at `/home/j3w1/Downloads/om-browser`. Profiles and logins remain unchanged.

The backing image lives in a root-owned directory on `/home` (`/home/.om-browser-downloads/downloads.img`),
preallocated to exactly 2,000,000,000 bytes (`nodev,nosuid,noexec`, no fallback to uncapped `/home`).
The 2,000,000,000-byte size is aggregate staging capacity: ext4 metadata, existing downloads, staged
uploads (`.om-uploads`) and extension staging copies all consume headroom inside the same filesystem.
"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import math
import os
import pathlib
import pwd
import re
import shutil
import stat
import subprocess
import time

import om_browser_instances as instances
import om_core
import om_settings

#: Exact backing image size in bytes (2 GB decimal; aggregate staging including ext4 metadata).
LIMIT_BYTES = 2_000_000_000
#: Free space headroom required on /home beyond the image when creating a new backing image.
SPACE_MARGIN_BYTES = 512 * 1024 * 1024
#: Minimum conservative ext4 metadata overhead used as an early pre-check before formatting.
MIN_METADATA_HEADROOM = 32 * 1024 * 1024

def _systemd_mount_unit(path: pathlib.Path) -> str:
    """Return the exact systemd .mount unit name for an absolute path (systemd.unit(5) escaping)."""
    raw = str(path).strip('/')
    if not raw:
        raise ValueError('mountpoint must not be root')
    parts = []
    for idx, ch in enumerate(raw):
        if ch == '/':
            parts.append('-')
        elif ch == '.' and idx == 0:
            parts.append('\\x2e')
        elif ch.isascii() and (ch.isalnum() or ch in ('_', ':') or (ch == '.' and idx > 0)):
            parts.append(ch)
        else:
            for byte in ch.encode('utf-8'):
                parts.append(f'\\x{byte:02x}')
    return ''.join(parts) + '.mount'


OWNER = instances.OWNER
MOUNTPOINT = instances.MAIN.downloads
MOUNT_UNIT = _systemd_mount_unit(MOUNTPOINT)
MOUNT_UNIT_PATH = pathlib.Path('/etc/systemd/system') / MOUNT_UNIT
UDEV_RULES_DIR = pathlib.Path('/etc/udev/rules.d')
UDEV_RULE_NAME = '90-om-browser-download-cap.rules'
UDEV_RULE_PATH = UDEV_RULES_DIR / UDEV_RULE_NAME

STATE_PATH = pathlib.Path('/etc/om/browser-download-cap.json')
DROPIN_NAME = 'om-download-cap.conf'
BROWSER_DROPIN_PATH = pathlib.Path('/etc/systemd/system/om-browser.service.d') / DROPIN_NAME
CONTROLLER_DROPIN_PATH = pathlib.Path('/etc/systemd/system/om-browser-controller.service.d') / DROPIN_NAME
DROPIN_PATHS = (BROWSER_DROPIN_PATH, CONTROLLER_DROPIN_PATH)

IMAGE_DIR = pathlib.Path('/home/.om-browser-downloads')
IMAGE_PATH = IMAGE_DIR / 'downloads.img'
STAGE_IMAGE = IMAGE_DIR / '.downloads.img.stage'
STAGE_MOUNT = IMAGE_DIR / '.mount.stage'
PRE_MIGRATION = IMAGE_DIR / 'pre-migration-in-progress'
MIGRATED_PREFIX = 'migrated-originals-'
LOCK_PATH = IMAGE_DIR / '.migration.lock'

REQUIRED_FSTYPE = 'ext4'
REQUIRED_MOUNT_OPTIONS = frozenset(('rw', 'nodev', 'nosuid', 'noexec'))
FSLABEL = 'om-browser-dl'

MAIN_BOUND_UNITS = (instances.MAIN.unit(), instances.MAIN.unit('-controller'))
QUIET_STOP_COMMAND = (
    'sudo systemctl stop om-browser.service om-browser-controller.service '
    'om-browser-controller.socket om-browser-ui.socket om-browser-ui-tls.socket'
)
QUIET_PLAN_COMMAND = 'sudo omctl host browser setup'
QUIET_MIGRATE_COMMAND = 'sudo omctl host browser setup apply'
QUIET_START_COMMAND = instances.MAIN.command('start')

_STATE_KEYS = frozenset((
    'schema', 'kind', 'state', 'limit_bytes',
    'mountpoint', 'image_path', 'mount_unit', 'activated_at_unix',
))
_MAX_STATE_BYTES = 16384

PROC = pathlib.Path('/proc')
SYS_DEV_BLOCK = pathlib.Path('/sys/dev/block')
MKFS_EXT4 = '/usr/bin/mkfs.ext4'
MOUNT_BIN = '/usr/bin/mount'
UMOUNT_BIN = '/usr/bin/umount'
E2FSCK_BIN = '/usr/bin/e2fsck'

_LOOP_DEV = re.compile(r'/dev/loop\d+\Z')
_LOOP_MAJOR_MINOR = re.compile(r'7:\d+\Z')
_LOOP_SYSFS_NAME = re.compile(r'loop\d+\Z')
_OCTAL = re.compile(r'\\([0-7]{3})')
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class CapError(Exception):
    """Structured failure or safe refusal of download staging verification or migration."""

    def __init__(self, state: str, message: str):
        super().__init__(message)
        self.state = state


def _configured_home() -> pathlib.Path:
    """Return the validated owner home folder from settings at call time."""
    return om_core.validated_home(om_settings.core_snapshot()['home'])


def mount_unit_text(*, image_path=None, mountpoint=None) -> str:
    """Render the root-managed systemd .mount unit for main OM Browser's capped staging."""
    image = pathlib.Path(image_path or IMAGE_PATH)
    configured_home = _configured_home()
    target = pathlib.Path(mountpoint) if mountpoint is not None else (configured_home / 'Downloads/om-browser')
    home_dir = target.parents[1] if len(target.parents) >= 2 else configured_home
    downloads_parent = target.parent
    return (
        '[Unit]\n'
        'Description=OM Browser 2 GB capped download staging mount (managed by omctl)\n'
        'RequiresMountsFor=/home\n'
        'After=home.mount\n'
        f'AssertPathIsSymbolicLink=!{image.parent}\n'
        f'AssertPathIsSymbolicLink=!{image}\n'
        f'AssertFileNotEmpty={image}\n'
        f'AssertPathIsSymbolicLink=!{home_dir}\n'
        f'AssertPathIsSymbolicLink=!{downloads_parent}\n'
        f'AssertPathIsSymbolicLink=!{target}\n'
        f'AssertPathIsDirectory={target}\n'
        f'AssertDirectoryNotEmpty=!{target}\n'
        '\n'
        '[Mount]\n'
        f'What={image}\n'
        f'Where={target}\n'
        f'Type={REQUIRED_FSTYPE}\n'
        'Options=loop,rw,nodev,nosuid,noexec,nodiscard\n'
        '\n'
        '[Install]\n'
        'WantedBy=multi-user.target\n'
    )


def udev_rule_text(*, image_path=None, stage_image_path=None) -> str:
    """Render the root-managed udev rule disabling block discard on main's download staging loop queue.

    Matches only exact kernel-reported loop backing_file paths at offset 0 for main OM Browser's
    download staging image (and its staging file during setup/migration), leaving unrelated loop
    devices and global fstrim policy unchanged. Setting queue/discard_max_bytes=0 (0644) leaves
    read-only queue/write_zeroes_max_bytes (0444) untouched; the advertised write-zeroes limit can
    remain nonzero in sysfs while the loop driver rejects backing fallocate passthrough.
    """
    image = pathlib.Path(os.path.abspath(image_path or IMAGE_PATH))
    stage = pathlib.Path(os.path.abspath(stage_image_path or (image.parent / STAGE_IMAGE.name)))
    return (
        '# Managed by omctl: disable block discard on main OM Browser 2 GB download staging loop device\n'
        f'ACTION=="add|change", SUBSYSTEM=="block", KERNEL=="loop[0-9]*", ENV{{DEVTYPE}}=="disk", '
        f'ATTR{{loop/backing_file}}=="{image}", ATTR{{loop/offset}}=="0", '
        'ATTR{queue/discard_max_bytes}="0"\n'
        f'ACTION=="add|change", SUBSYSTEM=="block", KERNEL=="loop[0-9]*", ENV{{DEVTYPE}}=="disk", '
        f'ATTR{{loop/backing_file}}=="{stage}", ATTR{{loop/offset}}=="0", '
        'ATTR{queue/discard_max_bytes}="0"\n'
    )


def dropin_text(*, mountpoint=None, mount_unit=None) -> str:
    """Render the root-managed systemd drop-in enforcing main's 2 GB download staging mount."""
    target = pathlib.Path(mountpoint or MOUNTPOINT)
    unit = mount_unit or MOUNT_UNIT
    return (
        '# Managed by omctl: main OM Browser 2 GB download staging cap (committed)\n'
        '[Unit]\n'
        f'Requires={unit}\n'
        f'After={unit}\n'
        f'RequiresMountsFor={target}\n'
    )


def _unescape_mountinfo(text: str) -> str:
    return _OCTAL.sub(lambda m: chr(int(m.group(1), 8)), text)


def parse_mountinfo(text: str) -> list[dict]:
    """Parse Linux /proc/self/mountinfo lines without losing field boundaries."""
    entries = []
    for line in text.splitlines():
        if not line:
            continue
        fields = line.split(' ')
        try:
            sep = fields.index('-', 6)
        except ValueError:
            continue
        if len(fields) < sep + 4:
            continue
        entries.append({
            'mount_id': fields[0],
            'parent_id': fields[1],
            'major_minor': fields[2],
            'root': _unescape_mountinfo(fields[3]),
            'mountpoint': _unescape_mountinfo(fields[4]),
            'mount_options': frozenset(o for o in fields[5].split(',') if o),
            'fstype': _unescape_mountinfo(fields[sep + 1]),
            'source': _unescape_mountinfo(fields[sep + 2]),
            'super_options': frozenset(o for o in fields[sep + 3].split(',') if o),
        })
    return entries


def _mountinfo_entry(mountpoint: pathlib.Path, proc: pathlib.Path) -> dict | None:
    target = str(mountpoint)
    found = None
    for entry in parse_mountinfo((proc / 'self/mountinfo').read_text()):
        if entry['mountpoint'] == target:
            found = entry
    return found


def _owner_ids(owner_uid=None, owner_gid=None) -> tuple[int, int]:
    if owner_uid is not None and owner_gid is not None:
        return int(owner_uid), int(owner_gid)
    account = pwd.getpwnam(OWNER)
    return (account.pw_uid if owner_uid is None else int(owner_uid),
            account.pw_gid if owner_gid is None else int(owner_gid))


def _chain_parts(path: pathlib.Path, boundary: pathlib.Path | None = None) -> list[pathlib.Path]:
    target = pathlib.Path(os.path.abspath(path))
    if boundary is None:
        parts = list(reversed(target.parents)) + [target]
        return parts
    stop = pathlib.Path(os.path.abspath(boundary))
    out = [target]
    for parent in target.parents:
        out.append(parent)
        if parent == stop:
            break
    out.reverse()
    return out


def _check_backing_dir(parent: pathlib.Path, *, trusted_uid: int = 0,
                       boundary: pathlib.Path | None = None) -> tuple[str, str]:
    """Verify the root-only 0700 backing directory and every ancestor up to boundary (default /)."""
    parent = pathlib.Path(os.path.abspath(parent))
    for part in _chain_parts(parent, boundary):
        try:
            st = os.lstat(part)
        except FileNotFoundError:
            return 'missing', f'backing directory {part} is missing'
        except OSError as error:
            return 'unsafe-backing', f'backing directory {part} cannot be inspected ({error.strerror or type(error).__name__})'
        if stat.S_ISLNK(st.st_mode):
            return 'unsafe-backing', f'backing directory {part} must not be a symlink'
        if not stat.S_ISDIR(st.st_mode):
            return 'unsafe-backing', f'backing directory {part} is not a directory'
        if st.st_uid != trusted_uid or (st.st_mode & 0o022):
            return 'unsafe-backing', f'backing directory {part} must be root-owned and not group/world-writable'
    pst = os.lstat(parent)
    if pst.st_mode & 0o077:
        return 'unsafe-backing', f'backing directory {parent} must be mode 0700 (root only)'
    return 'ok', 'ok'


def _check_backing_image(image_path: pathlib.Path, *, trusted_uid: int = 0,
                         limit_bytes: int = LIMIT_BYTES, boundary: pathlib.Path | None = None) -> tuple[str, str, os.stat_result | None]:
    """Verify the root-owned backing image and every ancestor directory up to boundary (default /)."""
    image_path = pathlib.Path(os.path.abspath(image_path))
    dir_state, dir_detail = _check_backing_dir(image_path.parent, trusted_uid=trusted_uid, boundary=boundary)
    if dir_state != 'ok':
        return dir_state, dir_detail, None
    try:
        st = os.lstat(image_path)
    except FileNotFoundError:
        return 'missing', f'backing image {image_path} is missing', None
    except OSError as error:
        return 'unsafe-backing', f'backing image {image_path} cannot be inspected ({error.strerror or type(error).__name__})', None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return 'unsafe-backing', f'backing image {image_path} must be a regular file (never a symlink)', None
    if st.st_uid != trusted_uid or (st.st_mode & 0o077):
        return 'unsafe-backing', f'backing image {image_path} must be root-owned with mode 0600', None
    if st.st_nlink != 1:
        return 'unsafe-backing', f'backing image {image_path} must not have hardlinks (nlink={st.st_nlink})', None
    if st.st_size > limit_bytes:
        return 'oversized', f'backing image {image_path} is {st.st_size} bytes, exceeding the exact {limit_bytes}-byte limit', st
    if st.st_size != limit_bytes:
        return 'unsafe-backing', f'backing image {image_path} is {st.st_size} bytes, expected exactly {limit_bytes} bytes', st
    if st.st_blocks * 512 < limit_bytes:
        return 'unsafe-backing', (
            f'backing image {image_path} is not fully preallocated '
            f'({st.st_blocks * 512} allocated bytes < {limit_bytes})'
        ), st
    return 'ok', 'ok', st


def _check_mountpoint_chain(mountpoint: pathlib.Path, *, trusted_uid: int = 0, owner_uid: int,
                            owner_gid: int, require_leaf: bool = True,
                            allow_absent_parent: bool = False,
                            boundary: pathlib.Path | None = None) -> tuple[str, str, os.stat_result | None, os.stat_result | None]:
    """Verify mountpoint and all parents have no symlinks, safe owners, and 0700 leaf."""
    mountpoint = pathlib.Path(os.path.abspath(mountpoint))
    parts = _chain_parts(mountpoint, boundary)
    owner_home = mountpoint.parents[1] if len(mountpoint.parents) >= 2 else mountpoint.parent
    ancestors = parts[:-1]
    parent_stat = None
    for part in ancestors:
        try:
            st = os.lstat(part)
        except FileNotFoundError:
            if (allow_absent_parent and not require_leaf
                    and part == mountpoint.parent and part != owner_home and owner_home in part.parents):
                return 'absent-parent', f'mountpoint parent {part} does not exist yet', None, None
            return 'missing', f'mountpoint parent {part} is missing', None, None
        except OSError as error:
            return 'unsafe-path', f'mountpoint parent {part} cannot be inspected ({error.strerror or type(error).__name__})', None, None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return 'unsafe-path', f'mountpoint parent {part} must be a plain directory (no symlinks)', None, None
        in_home = (part == owner_home or owner_home in part.parents)
        allowed_uids = (owner_uid,) if in_home else (trusted_uid,)
        if st.st_uid not in allowed_uids or (st.st_mode & 0o022):
            return 'unsafe-path', f'mountpoint parent {part} has unsafe owner or group/world write bits', None, None
        if part == mountpoint.parent:
            parent_stat = st
    try:
        leaf = os.lstat(mountpoint)
    except FileNotFoundError:
        if not require_leaf:
            return 'absent', 'mountpoint does not exist yet', None, parent_stat
        return 'missing', f'mountpoint {mountpoint} is missing', None, parent_stat
    except OSError as error:
        return 'unsafe-path', f'mountpoint {mountpoint} cannot be inspected ({error.strerror or type(error).__name__})', None, parent_stat
    if stat.S_ISLNK(leaf.st_mode) or not stat.S_ISDIR(leaf.st_mode):
        return 'unsafe-path', f'mountpoint {mountpoint} must be a plain directory (no symlinks)', None, parent_stat
    if leaf.st_uid != owner_uid or leaf.st_gid != owner_gid or (leaf.st_mode & 0o077):
        return 'unsafe-path', f'mountpoint {mountpoint} must be owned by {OWNER} with mode 0700', leaf, parent_stat
    return 'ok', 'ok', leaf, parent_stat


def _check_mount_entry(entry: dict, mountpoint: pathlib.Path, mp_stat: os.stat_result,
                       parent_stat: os.stat_result | None, *, limit_bytes: int = LIMIT_BYTES,
                       statvfs_fn=None) -> tuple[str, str, dict]:
    """Validate kernel mountinfo flags, fstype, loop source and mounted filesystem capacity."""
    if parent_stat is not None and mp_stat.st_dev == parent_stat.st_dev:
        return 'missing', f'{mountpoint} shares device with {mountpoint.parent} (uncapped /home, not mounted)', {}
    dev_id = f'{os.major(mp_stat.st_dev)}:{os.minor(mp_stat.st_dev)}'
    if entry['major_minor'] != dev_id:
        return 'wrong-mount', f'{mountpoint} device {dev_id} disagrees with mountinfo {entry["major_minor"]}', {}
    if entry['fstype'] != REQUIRED_FSTYPE:
        return 'wrong-mount', f'{mountpoint} filesystem is {entry["fstype"]!r}, expected {REQUIRED_FSTYPE!r}', {}
    if entry['root'] != '/':
        return 'wrong-mount', f'{mountpoint} mount root is {entry["root"]!r}, expected whole-filesystem "/"', {}
    if not _LOOP_DEV.fullmatch(entry['source']):
        return 'wrong-mount', f'{mountpoint} source is {entry["source"]!r}, expected a loop block device', {}
    missing_opts = sorted(REQUIRED_MOUNT_OPTIONS - entry['mount_options'])
    if missing_opts or 'ro' in entry['mount_options'] or 'ro' in entry['super_options'] or 'rw' not in entry['super_options']:
        return 'wrong-mount', (
            f'{mountpoint} mount options {sorted(entry["mount_options"])} do not enforce '
            f'rw,nodev,nosuid,noexec (missing {missing_opts or ["rw"]})'
        ), {}
    if 'discard' in entry['mount_options'] or 'discard' in entry['super_options']:
        return 'wrong-mount', (
            f'{mountpoint} mount options enable discard (must mount with nodiscard)'
        ), {}
    try:
        vfs = (statvfs_fn or os.statvfs)(mountpoint)
    except OSError as error:
        return 'unverified', f'statvfs({mountpoint}) failed ({error.strerror or type(error).__name__})', {}
    total = vfs.f_blocks * vfs.f_frsize
    avail = vfs.f_bavail * vfs.f_frsize
    free = vfs.f_bfree * vfs.f_frsize
    if total <= 0:
        return 'wrong-mount', f'{mountpoint} reported zero filesystem capacity', {}
    if total > limit_bytes:
        return 'oversized', f'{mountpoint} filesystem capacity {total} bytes exceeds {limit_bytes}-byte limit', {}
    return 'ok', 'ok', {
        'total_bytes': total,
        'available_bytes': avail,
        'used_bytes': max(0, total - free),
        'source': entry['source'],
        'fstype': entry['fstype'],
        'options': sorted(entry['mount_options']),
        'major_minor': dev_id,
    }


def _verify_loop_sysfs(major_minor: str, image_path: pathlib.Path, *, sys_dev_block: pathlib.Path,
                       limit_bytes: int = LIMIT_BYTES) -> tuple[str, str, str | None]:
    """Prove the kernel loop block device backs the exact image with no offset or oversized geometry."""
    dev_dir = sys_dev_block / major_minor
    try:
        backing = (dev_dir / 'loop/backing_file').read_text().strip()
        offset = (dev_dir / 'loop/offset').read_text().strip()
        sizelimit = (dev_dir / 'loop/sizelimit').read_text().strip()
        sectors_raw = (dev_dir / 'size').read_text().strip()
    except OSError as error:
        return 'unverified', f'loop device sysfs facts for {major_minor} are unavailable ({error.strerror or type(error).__name__})', None
    expected_image = str(pathlib.Path(os.path.abspath(image_path)))
    if backing != expected_image:
        return 'wrong-mount', f'loop backing file is {backing!r}, expected {expected_image!r}', backing
    if offset != '0':
        return 'wrong-mount', f'loop device offset is {offset!r}, expected "0"', backing
    if sizelimit not in ('0', str(limit_bytes)):
        return 'wrong-mount', f'loop device sizelimit is {sizelimit!r}, expected "0" or "{limit_bytes}"', backing
    if not sectors_raw.isdecimal():
        return 'unverified', f'loop device sector size {sectors_raw!r} is invalid', backing
    loop_bytes = int(sectors_raw) * 512
    if loop_bytes > limit_bytes:
        return 'oversized', f'loop device size {loop_bytes} bytes exceeds {limit_bytes}-byte limit', backing
    if loop_bytes != limit_bytes:
        return 'wrong-mount', f'loop device size {loop_bytes} bytes does not match {limit_bytes} bytes', backing
    return 'ok', 'ok', backing


def _read_sysfs_attr(dir_fd: int, name: str, *, max_bytes: int = 4096) -> str:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f'sysfs attribute {name} is not a regular file')
        return os.read(fd, max_bytes).decode('utf-8', 'replace').strip()
    finally:
        os.close(fd)


def _read_loop_discard_max_bytes(major_minor: str, sys_dev_block: pathlib.Path) -> int | None:
    try:
        raw = (sys_dev_block / major_minor / 'queue/discard_max_bytes').read_text().strip()
    except OSError:
        return None
    return int(raw) if raw.isdecimal() else None


def _verify_loop_fd_identity(dev_fd: int, expected_image: str, *, limit_bytes: int) -> tuple[str, str]:
    """Re-verify exact loop backing_file, offset, sizelimit and size through a pinned sysfs dev_fd."""
    try:
        loop_fd = os.open('loop', _DIR_FLAGS, dir_fd=dev_fd)
    except OSError as error:
        return 'unverified', f'loop sysfs directory unavailable ({error.strerror or type(error).__name__})'
    try:
        backing = _read_sysfs_attr(loop_fd, 'backing_file')
        offset = _read_sysfs_attr(loop_fd, 'offset')
        sizelimit = _read_sysfs_attr(loop_fd, 'sizelimit')
    except OSError as error:
        return 'unverified', f'loop sysfs attributes unavailable ({error.strerror or type(error).__name__})'
    finally:
        os.close(loop_fd)
    try:
        sectors_raw = _read_sysfs_attr(dev_fd, 'size')
    except OSError as error:
        return 'unverified', f'loop size attribute unavailable ({error.strerror or type(error).__name__})'
    if backing != expected_image:
        return 'wrong-mount', f'loop backing file is {backing!r}, expected {expected_image!r}'
    if offset != '0':
        return 'wrong-mount', f'loop device offset is {offset!r}, expected "0"'
    if sizelimit not in ('0', str(limit_bytes)):
        return 'wrong-mount', f'loop device sizelimit is {sizelimit!r}, expected "0" or "{limit_bytes}"'
    if not sectors_raw.isdecimal():
        return 'unverified', f'loop device sector size {sectors_raw!r} is invalid'
    loop_bytes = int(sectors_raw) * 512
    if loop_bytes != limit_bytes:
        return 'wrong-mount', f'loop device size {loop_bytes} bytes does not match {limit_bytes} bytes'
    return 'ok', 'ok'


def _disable_loop_queue_discard(major_minor: str, image_path: pathlib.Path, *,
                                sys_dev_block: pathlib.Path,
                                limit_bytes: int = LIMIT_BYTES,
                                boundary: pathlib.Path | None = None) -> dict:
    """Identity-guarded scoped write of 0 to queue/discard_max_bytes for one proven loop device."""
    if not _LOOP_MAJOR_MINOR.fullmatch(major_minor):
        return {
            'state': 'wrong-mount', 'changed': False, 'major_minor': major_minor,
            'detail': f'refusing non-loop block device {major_minor!r}',
        }
    expected_image = str(pathlib.Path(os.path.abspath(image_path)))
    dev_dir = sys_dev_block / major_minor
    real_dev = os.path.realpath(dev_dir)
    if sys_dev_block == SYS_DEV_BLOCK:
        real_path = pathlib.Path(real_dev)
        if (real_path.parent != pathlib.Path('/sys/devices/virtual/block')
                or not _LOOP_SYSFS_NAME.fullmatch(real_path.name)):
            return {
                'state': 'wrong-mount', 'changed': False, 'major_minor': major_minor,
                'detail': f'sysfs device {dev_dir} resolved to unexpected path {real_dev!r}',
            }
    elif boundary is not None:
        real_boundary = os.path.realpath(boundary)
        if real_dev != real_boundary and not real_dev.startswith(real_boundary.rstrip(os.sep) + os.sep):
            return {
                'state': 'wrong-mount', 'changed': False, 'major_minor': major_minor,
                'detail': f'sysfs device {dev_dir} escaped boundary {real_boundary!r}',
            }
    try:
        dev_fd = os.open(dev_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except FileNotFoundError:
        return {
            'state': 'unavailable', 'changed': False, 'major_minor': major_minor,
            'detail': f'loop sysfs directory {dev_dir} is not present',
        }
    except OSError as error:
        return {
            'state': 'failed', 'changed': False, 'major_minor': major_minor,
            'detail': f'loop sysfs directory {dev_dir} cannot be opened ({error.strerror or type(error).__name__})',
        }
    try:
        id_state, id_detail = _verify_loop_fd_identity(dev_fd, expected_image, limit_bytes=limit_bytes)
        if id_state != 'ok':
            return {'state': id_state, 'changed': False, 'major_minor': major_minor, 'detail': id_detail}
        try:
            queue_fd = os.open('queue', _DIR_FLAGS, dir_fd=dev_fd)
        except FileNotFoundError:
            return {
                'state': 'unavailable', 'changed': False, 'major_minor': major_minor,
                'detail': f'loop {major_minor} queue directory is not present',
            }
        except OSError as error:
            return {
                'state': 'failed', 'changed': False, 'major_minor': major_minor,
                'detail': f'loop {major_minor} queue directory cannot be opened ({error.strerror or type(error).__name__})',
            }
        try:
            try:
                before = _read_sysfs_attr(queue_fd, 'discard_max_bytes', max_bytes=64)
            except FileNotFoundError:
                return {
                    'state': 'unavailable', 'changed': False, 'major_minor': major_minor,
                    'detail': f'loop {major_minor} queue/discard_max_bytes is not present',
                }
            except OSError as error:
                return {
                    'state': 'failed', 'changed': False, 'major_minor': major_minor,
                    'detail': f'loop {major_minor} queue/discard_max_bytes cannot be read ({error.strerror or type(error).__name__})',
                }
            if before == '0':
                return {
                    'state': 'ok', 'changed': False, 'major_minor': major_minor,
                    'discard_max_bytes': 0,
                    'detail': f'loop {major_minor} queue/discard_max_bytes already 0',
                }
            # Re-verify backing identity immediately before writing.
            re_state, re_detail = _verify_loop_fd_identity(dev_fd, expected_image, limit_bytes=limit_bytes)
            if re_state != 'ok':
                return {'state': re_state, 'changed': False, 'major_minor': major_minor, 'detail': re_detail}
            try:
                wfd = os.open('discard_max_bytes', os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC,
                              dir_fd=queue_fd)
            except OSError as error:
                return {
                    'state': 'failed', 'changed': False, 'major_minor': major_minor,
                    'detail': f'loop {major_minor} queue/discard_max_bytes cannot be opened for write ({error.strerror or type(error).__name__})',
                }
            try:
                wst = os.fstat(wfd)
                if not stat.S_ISREG(wst.st_mode):
                    return {
                        'state': 'failed', 'changed': False, 'major_minor': major_minor,
                        'detail': f'loop {major_minor} queue/discard_max_bytes is not a regular file',
                    }
                os.write(wfd, b'0\n')
            except OSError as error:
                return {
                    'state': 'failed', 'changed': False, 'major_minor': major_minor,
                    'detail': f'writing 0 to loop {major_minor} queue/discard_max_bytes failed ({error.strerror or type(error).__name__})',
                }
            finally:
                os.close(wfd)
            try:
                after = _read_sysfs_attr(queue_fd, 'discard_max_bytes', max_bytes=64)
            except OSError as error:
                return {
                    'state': 'failed', 'changed': True, 'major_minor': major_minor,
                    'detail': f'loop {major_minor} queue/discard_max_bytes readback failed ({error.strerror or type(error).__name__})',
                }
            post_state, post_detail = _verify_loop_fd_identity(dev_fd, expected_image, limit_bytes=limit_bytes)
            if post_state != 'ok':
                return {'state': post_state, 'changed': True, 'major_minor': major_minor, 'detail': post_detail}
            if after != '0':
                return {
                    'state': 'failed', 'changed': True, 'major_minor': major_minor,
                    'detail': f'loop {major_minor} queue/discard_max_bytes readback is {after!r}, expected "0"',
                }
            return {
                'state': 'ok', 'changed': True, 'major_minor': major_minor,
                'before_discard_max_bytes': int(before) if before.isdecimal() else before,
                'discard_max_bytes': 0,
                'detail': f'disabled block discard on loop {major_minor} ({expected_image})',
            }
        finally:
            os.close(queue_fd)
    finally:
        os.close(dev_fd)


def disable_mounted_loop_discard(*, mountpoint=None, image_path=None, proc=None, sys_dev_block=None,
                                 trusted_uid: int = 0, owner_uid: int | None = None,
                                 owner_gid: int | None = None, limit_bytes: int = LIMIT_BYTES,
                                 boundary: pathlib.Path | None = None,
                                 require_owner_mountpoint: bool = True) -> dict:
    """Disable block discard strictly on the proven mounted loop device backing main's staging image.

    Safe no-op when unmounted or unprivileged; refuses without touching sysfs if mountpoint,
    backing image, or loop device identity do not prove an exact match. Never affects other loop
    devices or global fstrim policy.
    """
    mp = pathlib.Path(os.path.abspath(mountpoint or MOUNTPOINT))
    img = pathlib.Path(os.path.abspath(image_path or IMAGE_PATH))
    proc_path = pathlib.Path(proc or PROC)
    sys_path = pathlib.Path(sys_dev_block or SYS_DEV_BLOCK)
    if sys_path == SYS_DEV_BLOCK and (trusted_uid != 0 or os.geteuid() != 0):
        return {'state': 'not-root', 'changed': False, 'detail': 'requires root to update loop sysfs queue'}

    if require_owner_mountpoint:
        try:
            uid, gid = _owner_ids(owner_uid, owner_gid)
        except (KeyError, OSError) as error:
            return {'state': 'unverified', 'changed': False, 'detail': f'owner identity {OWNER!r} unavailable ({error})'}
        mp_state, mp_detail, mp_stat, parent_stat = _check_mountpoint_chain(
            mp, trusted_uid=trusted_uid, owner_uid=uid, owner_gid=gid, boundary=boundary,
        )
        if mp_state != 'ok':
            return {
                'state': 'not-mounted' if mp_state == 'missing' else mp_state,
                'changed': False, 'detail': mp_detail,
            }
    else:
        dir_state, dir_detail = _check_backing_dir(mp.parent, trusted_uid=trusted_uid, boundary=boundary)
        if dir_state != 'ok':
            return {'state': dir_state, 'changed': False, 'detail': dir_detail}
        try:
            mp_stat = os.lstat(mp)
            parent_stat = os.lstat(mp.parent)
        except FileNotFoundError:
            return {'state': 'not-mounted', 'changed': False, 'detail': f'{mp} is missing'}
        except OSError as error:
            return {'state': 'unsafe-path', 'changed': False, 'detail': f'{mp} cannot be inspected ({error.strerror or type(error).__name__})'}
        if stat.S_ISLNK(mp_stat.st_mode) or not stat.S_ISDIR(mp_stat.st_mode):
            return {'state': 'unsafe-path', 'changed': False, 'detail': f'{mp} must be a plain directory'}

    try:
        entry = _mountinfo_entry(mp, proc_path)
    except OSError as error:
        return {'state': 'unverified', 'changed': False, 'detail': f'mountinfo cannot be read ({error.strerror or type(error).__name__})'}
    if entry is None:
        return {'state': 'not-mounted', 'changed': False, 'detail': f'{mp} is not mounted'}

    if parent_stat is not None and mp_stat.st_dev == parent_stat.st_dev:
        return {'state': 'not-mounted', 'changed': False, 'detail': f'{mp} shares device with {mp.parent}'}
    dev_id = f'{os.major(mp_stat.st_dev)}:{os.minor(mp_stat.st_dev)}'
    if entry['major_minor'] != dev_id or entry['fstype'] != REQUIRED_FSTYPE or entry['root'] != '/':
        return {'state': 'wrong-mount', 'changed': False, 'detail': f'{mp} mount entry does not match capped ext4 mount'}
    if not _LOOP_DEV.fullmatch(entry['source']) or not _LOOP_MAJOR_MINOR.fullmatch(dev_id):
        return {'state': 'wrong-mount', 'changed': False, 'detail': f'{mp} source {entry["source"]!r} ({dev_id}) is not a loop block device'}

    # Verify backing image identity (exact path, root-owned 0600, regular file, nlink=1, exact size)
    # even if backing blocks are temporarily sparse so a degraded live loop still gets discard disabled.
    dir_state, dir_detail = _check_backing_dir(img.parent, trusted_uid=trusted_uid, boundary=boundary)
    if dir_state != 'ok':
        return {'state': dir_state, 'changed': False, 'detail': dir_detail}
    try:
        ist = os.lstat(img)
    except FileNotFoundError:
        return {'state': 'missing', 'changed': False, 'detail': f'backing image {img} is missing'}
    except OSError as error:
        return {'state': 'unsafe-backing', 'changed': False, 'detail': f'backing image {img} cannot be inspected ({error.strerror or type(error).__name__})'}
    if (stat.S_ISLNK(ist.st_mode) or not stat.S_ISREG(ist.st_mode)
            or ist.st_uid != trusted_uid or (ist.st_mode & 0o077)
            or ist.st_nlink != 1 or ist.st_size != limit_bytes):
        return {'state': 'unsafe-backing', 'changed': False, 'detail': f'backing image {img} failed identity/size verification'}

    return _disable_loop_queue_discard(
        dev_id, img, sys_dev_block=sys_path, limit_bytes=limit_bytes, boundary=boundary,
    )


def verify_mount(*, mountpoint=None, image_path=None, proc=None, sys_dev_block=None,
                 trusted_uid: int = 0, owner_uid: int | None = None, owner_gid: int | None = None,
                 limit_bytes: int = LIMIT_BYTES, boundary: pathlib.Path | None = None,
                 statvfs_fn=None) -> dict:
    """Read-only host-namespace proof that main's download staging mount is exact, safe and capped.

    Never creates a mount, mutates files, or falls back to uncapped /home.
    """
    mp = pathlib.Path(os.path.abspath(mountpoint or MOUNTPOINT))
    img = pathlib.Path(os.path.abspath(image_path or IMAGE_PATH))
    proc_path = pathlib.Path(proc or PROC)
    sys_path = pathlib.Path(sys_dev_block or SYS_DEV_BLOCK)
    base = {'ok': False, 'mountpoint': str(mp), 'image_path': str(img), 'limit_bytes': limit_bytes}
    try:
        uid, gid = _owner_ids(owner_uid, owner_gid)
    except (KeyError, OSError) as error:
        return dict(base, state='unverified', detail=f'owner identity {OWNER!r} unavailable ({error})')

    mp_state, mp_detail, mp_stat, parent_stat = _check_mountpoint_chain(
        mp, trusted_uid=trusted_uid, owner_uid=uid, owner_gid=gid, boundary=boundary,
    )
    if mp_state != 'ok':
        return dict(base, state=mp_state, detail=mp_detail)

    try:
        entry = _mountinfo_entry(mp, proc_path)
    except OSError as error:
        return dict(base, state='unverified', detail=f'mountinfo cannot be read ({error.strerror or type(error).__name__})')
    if entry is None:
        return dict(base, state='missing', detail=f'{mp} is not mounted (refusing uncapped /home fallback)')

    m_state, m_detail, facts = _check_mount_entry(
        entry, mp, mp_stat, parent_stat, limit_bytes=limit_bytes, statvfs_fn=statvfs_fn,
    )
    if m_state != 'ok':
        return dict(base, state=m_state, detail=m_detail)

    img_state, img_detail, _ = _check_backing_image(
        img, trusted_uid=trusted_uid, limit_bytes=limit_bytes, boundary=boundary,
    )
    if img_state != 'ok':
        return dict(base, state=img_state, detail=img_detail)

    l_state, l_detail, backing = _verify_loop_sysfs(
        facts['major_minor'], img, sys_dev_block=sys_path, limit_bytes=limit_bytes,
    )
    if l_state != 'ok':
        return dict(base, state=l_state, detail=l_detail)

    discard_max = _read_loop_discard_max_bytes(facts['major_minor'], sys_path)
    return dict(
        base,
        ok=True,
        state='ok',
        detail=(
            f'{mp} mounted from {img} ({limit_bytes:,} bytes image, '
            f'{facts["available_bytes"]:,} bytes free of {facts["total_bytes"]:,} bytes filesystem, '
            f'{",".join(facts["options"])})'
        ),
        backing_file=backing,
        **({'loop_discard_max_bytes': discard_max} if discard_max is not None else {}),
        **facts,
    )


def verify_in_unit_mount(*, mountpoint=None, proc=None, limit_bytes: int = LIMIT_BYTES,
                         statvfs_fn=None) -> dict:
    """Read-only defense-in-depth proof inside a sandboxed service unit (ProtectHome=tmpfs).

    Inside om-browser.service, /home/.om-browser-downloads is hidden by ProtectHome=tmpfs, so the
    unprivileged launcher verifies the bound mountpoint itself from mountinfo + statvfs. The full
    root backing-image proof runs beforehand in ExecStartPre=+ download-mount-check.
    """
    mp = pathlib.Path(os.path.abspath(mountpoint or MOUNTPOINT))
    proc_path = pathlib.Path(proc or PROC)
    base = {'ok': False, 'mountpoint': str(mp), 'limit_bytes': limit_bytes}
    try:
        mp_stat = os.lstat(mp)
        parent_stat = os.lstat(mp.parent)
    except FileNotFoundError:
        return dict(base, state='missing', detail=f'{mp} is missing inside the browser sandbox')
    except OSError as error:
        return dict(base, state='unverified', detail=f'{mp} cannot be inspected ({error.strerror or type(error).__name__})')
    if stat.S_ISLNK(mp_stat.st_mode) or not stat.S_ISDIR(mp_stat.st_mode):
        return dict(base, state='unsafe-path', detail=f'{mp} must be a plain directory (no symlinks)')
    if mp_stat.st_mode & 0o077:
        return dict(base, state='unsafe-path', detail=f'{mp} must be mode 0700 (owner only)')
    try:
        entry = _mountinfo_entry(mp, proc_path)
    except OSError as error:
        return dict(base, state='unverified', detail=f'mountinfo cannot be read ({error.strerror or type(error).__name__})')
    if entry is None:
        return dict(base, state='missing', detail=f'{mp} is not mounted as the capped staging filesystem')
    m_state, m_detail, facts = _check_mount_entry(
        entry, mp, mp_stat, parent_stat, limit_bytes=limit_bytes, statvfs_fn=statvfs_fn,
    )
    if m_state != 'ok':
        return dict(base, state=m_state, detail=m_detail)
    return dict(
        base,
        ok=True,
        state='ok',
        detail=f'{mp} mounted ({facts["source"]}, {facts["fstype"]}, {",".join(facts["options"])})',
        **facts,
    )


def _check_root_ancestors(parent: pathlib.Path, *, trusted_uid: int = 0,
                          boundary: pathlib.Path | None = None,
                          allow_missing: bool = False) -> tuple[str, str]:
    """Verify every existing ancestor up to parent is a root-owned non-symlink non-group/world-writable dir."""
    parent = pathlib.Path(os.path.abspath(parent))
    for part in _chain_parts(parent, boundary):
        try:
            st = os.lstat(part)
        except FileNotFoundError:
            if allow_missing:
                return 'missing', f'directory {part} does not exist yet'
            return 'unsafe-state', f'directory {part} is missing'
        except OSError as error:
            return 'unsafe-state', f'directory {part} cannot be inspected ({error.strerror or type(error).__name__})'
        if stat.S_ISLNK(st.st_mode):
            return 'unsafe-state', f'directory {part} must not be a symlink'
        if not stat.S_ISDIR(st.st_mode):
            return 'unsafe-state', f'directory {part} is not a directory'
        if st.st_uid != trusted_uid or (st.st_mode & 0o022):
            return 'unsafe-state', f'directory {part} must be root-owned and not group/world-writable'
    return 'ok', 'ok'


def _inspect_dropins(dropins: tuple[pathlib.Path, ...], *, expected_text: str,
                     state_present: bool, trusted_uid: int = 0,
                     boundary: pathlib.Path | None = None) -> tuple[str, str, bool]:
    """Verify managed systemd drop-ins agree with persisted activation state.

    Returns (state, detail, repairable_incomplete). Unsafe symlinks, wrong owners, write bits,
    or drop-ins present without a committed activation state are never repairable and fail closed.
    """
    incomplete = False
    for dp in dropins:
        anc_state, anc_detail = _check_root_ancestors(
            dp.parent, trusted_uid=trusted_uid, boundary=boundary, allow_missing=True,
        )
        if anc_state == 'unsafe-state':
            return 'unsafe-state', f'managed drop-in {dp}: {anc_detail}', False
        if anc_state == 'missing':
            if state_present:
                incomplete = True
            continue
        try:
            fd = os.open(dp, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            if state_present:
                incomplete = True
            continue
        except OSError as error:
            return (
                'unsafe-state',
                f'managed drop-in {dp} cannot be safely opened ({error.strerror or type(error).__name__})',
                False,
            )
        try:
            st = os.fstat(fd)
            if not state_present:
                return (
                    'unsafe-state',
                    f'managed drop-in {dp} exists without committed activation state',
                    False,
                )
            if not stat.S_ISREG(st.st_mode) or st.st_uid != trusted_uid or (st.st_mode & 0o022):
                return (
                    'unsafe-state',
                    f'managed drop-in {dp} must be a root-owned regular file not writable by group or others',
                    False,
                )
            if st.st_nlink != 1:
                return 'unsafe-state', f'managed drop-in {dp} must not be hardlinked (nlink={st.st_nlink})', False
            if st.st_size > _MAX_STATE_BYTES:
                return 'unsafe-state', f'managed drop-in {dp} exceeds maximum size', False
            raw = os.read(fd, _MAX_STATE_BYTES + 1)
            if len(raw) > _MAX_STATE_BYTES:
                return 'unsafe-state', f'managed drop-in {dp} exceeds maximum size', False
        finally:
            os.close(fd)
        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError:
            return 'unsafe-state', f'managed drop-in {dp} is not valid UTF-8', False
        if text != expected_text:
            incomplete = True
    if state_present and incomplete:
        return (
            'unsafe-state',
            'committed download-cap activation is missing or out of sync with managed systemd drop-ins',
            True,
        )
    return 'ok', 'ok', False


def read_activation_state(*, state_path=None, dropin_paths=None, mountpoint=None,
                          image_path=None, limit_bytes: int = LIMIT_BYTES,
                          trusted_uid: int = 0, boundary: pathlib.Path | None = None,
                          check_dropins: bool = True,
                          check_pre_migration: bool = False) -> dict:
    """Read and strictly validate the root-owned persisted download-cap activation state.

    Returns one of:
    - state='unmigrated', activated=False: genuinely unmigrated (no state file, no drop-ins, no interrupted switch).
    - state='active', activated=True: explicit migration committed with intact managed drop-ins.
    - state='interrupted-migration', activated=True: interrupted prior switch left pre-migration-in-progress.
    - state='unsafe-state', activated=True: corrupt, symlinked, wrong-owner, writable, or partial activation state.
    """
    sp = pathlib.Path(os.path.abspath(state_path or STATE_PATH))
    mp = pathlib.Path(os.path.abspath(mountpoint or MOUNTPOINT))
    img = pathlib.Path(os.path.abspath(image_path or IMAGE_PATH))
    dropins = tuple(
        pathlib.Path(os.path.abspath(p))
        for p in (DROPIN_PATHS if dropin_paths is None else dropin_paths)
    )
    base = {
        'state_path': str(sp),
        'record': None,
        'activated_at_unix': None,
        'dropins_incomplete': False,
    }

    anc_state, anc_detail = _check_root_ancestors(
        sp.parent, trusted_uid=trusted_uid, boundary=boundary, allow_missing=True,
    )
    if anc_state == 'unsafe-state':
        return dict(base, state='unsafe-state', activated=True,
                    detail=f'activation state {sp}: {anc_detail}')

    state_present = False
    record = None
    if anc_state == 'ok':
        try:
            fd = os.open(sp, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            state_present = False
        except OSError as error:
            return dict(
                base, state='unsafe-state', activated=True,
                detail=f'activation state {sp} cannot be safely opened ({error.strerror or type(error).__name__})',
            )
        else:
            state_present = True
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_uid != trusted_uid or (st.st_mode & 0o022):
                    return dict(
                        base, state='unsafe-state', activated=True,
                        detail=f'activation state {sp} must be a root-owned regular file not writable by group or others',
                    )
                if st.st_nlink != 1:
                    return dict(
                        base, state='unsafe-state', activated=True,
                        detail=f'activation state {sp} must not be hardlinked (nlink={st.st_nlink})',
                    )
                if st.st_size > _MAX_STATE_BYTES:
                    return dict(base, state='unsafe-state', activated=True,
                                detail=f'activation state {sp} exceeds maximum size')
                raw = os.read(fd, _MAX_STATE_BYTES + 1)
                if len(raw) > _MAX_STATE_BYTES:
                    return dict(base, state='unsafe-state', activated=True,
                                detail=f'activation state {sp} exceeds maximum size')
            finally:
                os.close(fd)
            try:
                data = json.loads(raw.decode('utf-8'))
            except (UnicodeDecodeError, ValueError):
                return dict(base, state='unsafe-state', activated=True,
                            detail=f'activation state {sp} is corrupt or not valid JSON')
            if not isinstance(data, dict) or set(data.keys()) != _STATE_KEYS:
                return dict(base, state='unsafe-state', activated=True,
                            detail=f'activation state {sp} has invalid schema or unexpected keys')
            ts = data.get('activated_at_unix')
            valid = (
                type(data.get('schema')) is int and data['schema'] == 1
                and data.get('kind') == 'om-browser-download-cap'
                and data.get('state') == 'active'
                and type(data.get('limit_bytes')) is int and data['limit_bytes'] == limit_bytes
                and data.get('mountpoint') == str(mp)
                and data.get('image_path') == str(img)
                and data.get('mount_unit') == MOUNT_UNIT
                and isinstance(ts, (int, float)) and not isinstance(ts, bool)
                and math.isfinite(ts) and ts > 0
            )
            if not valid:
                return dict(base, state='unsafe-state', activated=True,
                            detail=f'activation state {sp} failed field validation')
            record = data

    if check_pre_migration:
        pre_mig = img.parent / PRE_MIGRATION.name
        if os.path.lexists(img.parent):
            dir_state, dir_detail = _check_backing_dir(
                img.parent, trusted_uid=trusted_uid, boundary=boundary,
            )
            if dir_state != 'ok':
                return dict(base, state='unsafe-state', activated=True, detail=dir_detail)
            if os.path.lexists(pre_mig):
                return dict(
                    base, state='interrupted-migration', activated=True,
                    record=record,
                    activated_at_unix=float(record['activated_at_unix']) if record else None,
                    detail=(
                        f'previous migration left preserved originals at {pre_mig}; recover '
                        'before starting main OM Browser (see docs/run/MAINTAIN.md#download-staging-recovery)'
                    ),
                )

    if check_dropins:
        expected_dp = dropin_text(mountpoint=mp, mount_unit=MOUNT_UNIT)
        dp_state, dp_detail, incomplete = _inspect_dropins(
            dropins, expected_text=expected_dp, state_present=state_present,
            trusted_uid=trusted_uid, boundary=boundary,
        )
        if dp_state != 'ok':
            return dict(
                base, state='unsafe-state', activated=True,
                dropins_incomplete=incomplete,
                record=record,
                activated_at_unix=float(record['activated_at_unix']) if record else None,
                detail=dp_detail,
            )

    if state_present:
        return dict(
            base, state='active', activated=True, record=record,
            activated_at_unix=float(record['activated_at_unix']),
            detail='download staging cap activation committed',
        )
    return dict(
        base, state='unmigrated', activated=False,
        detail='download staging cap migration has not been committed yet',
    )


def _pre_migration_active_units(units: dict, activated_at_unix: float) -> list[str]:
    """Return active/transitioning main bound units that cannot prove start >= activated_at_unix."""
    stale = []
    for unit_name in MAIN_BOUND_UNITS:
        facts = units.get(unit_name)
        if not isinstance(facts, dict):
            continue
        if facts.get('active') in ('inactive', 'failed'):
            continue
        started = facts.get('started_at_unix')
        if (not isinstance(started, (int, float)) or isinstance(started, bool)
                or not math.isfinite(started) or started < activated_at_unix):
            stale.append(unit_name)
    return stale


def check_startup_mount(*, mountpoint=None, image_path=None, state_path=None, dropin_paths=None,
                        proc=None, sys_dev_block=None, trusted_uid: int = 0,
                        owner_uid: int | None = None, owner_gid: int | None = None,
                        limit_bytes: int = LIMIT_BYTES, boundary: pathlib.Path | None = None,
                        statvfs_fn=None) -> dict:
    """Privileged host-namespace startup/pre-stop check gated on trusted persisted activation state.

    When genuinely unmigrated, allows ordinary startup/restart on existing staging (ok=True, enforced=False).
    Once committed, or when activation state is corrupt/unsafe/interrupted, requires the verified 2 GB
    mount and fails closed with no fallback to uncapped /home.
    """
    mp = pathlib.Path(os.path.abspath(mountpoint or MOUNTPOINT))
    img = pathlib.Path(os.path.abspath(image_path or IMAGE_PATH))
    act = read_activation_state(
        state_path=state_path, dropin_paths=dropin_paths, mountpoint=mp, image_path=img,
        limit_bytes=limit_bytes, trusted_uid=trusted_uid, boundary=boundary,
        check_dropins=True, check_pre_migration=True,
    )
    if act['state'] == 'unmigrated':
        return {
            'ok': True, 'enforced': False, 'activated': False, 'state': 'unmigrated',
            'mountpoint': str(mp), 'image_path': str(img), 'limit_bytes': limit_bytes,
            'detail': act['detail'],
        }
    if act['state'] != 'active':
        return {
            'ok': False, 'enforced': True, 'activated': True, 'state': act['state'],
            'mountpoint': str(mp), 'image_path': str(img), 'limit_bytes': limit_bytes,
            'detail': act['detail'],
        }
    res = verify_mount(
        mountpoint=mp, image_path=img, proc=proc, sys_dev_block=sys_dev_block,
        trusted_uid=trusted_uid, owner_uid=owner_uid, owner_gid=owner_gid,
        limit_bytes=limit_bytes, boundary=boundary, statvfs_fn=statvfs_fn,
    )
    return dict(res, enforced=True, activated=True, activated_at_unix=act['activated_at_unix'])


def check_in_unit_mount(*, mountpoint=None, image_path=None, state_path=None, dropin_paths=None,
                        proc=None, trusted_uid: int = 0, limit_bytes: int = LIMIT_BYTES,
                        boundary: pathlib.Path | None = None, statvfs_fn=None) -> dict:
    """Sandboxed browser launcher preflight check gated on trusted persisted activation state.

    Reads the root-owned activation record and proves the mount inside the sandbox after activation.
    The privileged manager entry verifies the systemd drop-ins, whose directories may be root-only.
    """
    mp = pathlib.Path(os.path.abspath(mountpoint or MOUNTPOINT))
    img = pathlib.Path(os.path.abspath(image_path or IMAGE_PATH))
    act = read_activation_state(
        state_path=state_path, dropin_paths=dropin_paths, mountpoint=mp, image_path=img,
        limit_bytes=limit_bytes, trusted_uid=trusted_uid, boundary=boundary,
        check_dropins=False, check_pre_migration=False,
    )
    if act['state'] == 'unmigrated':
        return {
            'ok': True, 'enforced': False, 'activated': False, 'state': 'unmigrated',
            'mountpoint': str(mp), 'limit_bytes': limit_bytes,
            'detail': act['detail'],
        }
    if act['state'] != 'active':
        return {
            'ok': False, 'enforced': True, 'activated': True, 'state': act['state'],
            'mountpoint': str(mp), 'limit_bytes': limit_bytes,
            'detail': act['detail'],
        }
    res = verify_in_unit_mount(
        mountpoint=mp, proc=proc, limit_bytes=limit_bytes, statvfs_fn=statvfs_fn,
    )
    return dict(res, enforced=True, activated=True, activated_at_unix=act['activated_at_unix'])


def status_summary(*, mountpoint=None, image_path=None, state_path=None, dropin_paths=None,
                   proc=None, sys_dev_block=None, trusted_uid: int = 0,
                   owner_uid: int | None = None, owner_gid: int | None = None,
                   limit_bytes: int = LIMIT_BYTES, boundary: pathlib.Path | None = None,
                   statvfs_fn=None, units: dict | None = None,
                   privileged: bool | None = None) -> dict:
    """Read-only status summary for `host browser status` and `doctor` (root or unprivileged).

    `ok` requires a committed activation record, a verified 2 GB mount and no active main service
    predating activation. Only the privileged readback inspects the systemd drop-ins and backing image.
    """
    mp = pathlib.Path(os.path.abspath(mountpoint or MOUNTPOINT))
    img = pathlib.Path(os.path.abspath(image_path or IMAGE_PATH))
    is_priv = (os.geteuid() == 0 or trusted_uid != 0) if privileged is None else privileged
    act = read_activation_state(
        state_path=state_path, dropin_paths=dropin_paths, mountpoint=mp, image_path=img,
        limit_bytes=limit_bytes, trusted_uid=trusted_uid, boundary=boundary,
        check_dropins=is_priv, check_pre_migration=is_priv,
    )
    extras = {}
    if is_priv:
        extras['preserved_originals'] = _preserved_originals(img.parent)
        extras['interrupted_migration'] = (img.parent / PRE_MIGRATION.name).exists()

    if act['state'] == 'unmigrated':
        return dict(
            ok=False,
            activated=False,
            state='unmigrated',
            mountpoint=str(mp),
            image_path=str(img),
            limit_bytes=limit_bytes,
            detail=(
                f'{mp} is not migrated to the {limit_bytes:,}-byte staging mount yet '
                f'(uncapped ordinary browser use may continue; share-link downloads stay refused '
                f'until quiet-point `{QUIET_PLAN_COMMAND}` and `{QUIET_MIGRATE_COMMAND}`)'
            ),
            **extras,
        )
    if act['state'] != 'active':
        return dict(
            ok=False,
            activated=True,
            state=act['state'],
            mountpoint=str(mp),
            image_path=str(img),
            limit_bytes=limit_bytes,
            detail=act['detail'],
            **extras,
        )

    if is_priv:
        res = verify_mount(
            mountpoint=mp, image_path=img, proc=proc, sys_dev_block=sys_dev_block,
            trusted_uid=trusted_uid, owner_uid=owner_uid, owner_gid=owner_gid,
            limit_bytes=limit_bytes, boundary=boundary, statvfs_fn=statvfs_fn,
        )
    else:
        in_unit = verify_in_unit_mount(
            mountpoint=mp, proc=proc, limit_bytes=limit_bytes, statvfs_fn=statvfs_fn,
        )
        if not in_unit['ok']:
            res = dict(in_unit, image_path=str(img))
        else:
            res = dict(
                in_unit,
                ok=True,
                state='not-inspectable',
                image_path=str(img),
                detail=in_unit['detail'] + '; run with sudo to verify the root-owned backing image',
            )

    res = dict(res, activated=True, activated_at_unix=act['activated_at_unix'], **extras)
    if res['ok'] and units is not None:
        stale_units = _pre_migration_active_units(units, act['activated_at_unix'])
        if stale_units:
            res = dict(
                res,
                ok=False,
                state='pre-migration-process',
                pre_migration_units=stale_units,
                detail=(
                    f'active main browser unit(s) {", ".join(stale_units)} predates committed '
                    'download-cap activation (or has unknown start time); restart before capped use'
                ),
            )
    return res


def _preserved_originals(image_dir: pathlib.Path) -> list[str]:
    try:
        return sorted(
            str(image_dir / name)
            for name in os.listdir(image_dir)
            if name.startswith(MIGRATED_PREFIX)
        )
    except OSError:
        return []


# ---------- safe tree scan, copy and verification ----------

def _sha256_fd(fd: int) -> str:
    digest = hashlib.sha256()
    while True:
        chunk = os.read(fd, 1 << 20)
        if not chunk:
            return digest.hexdigest()
        digest.update(chunk)


def scan_tree(root_path: pathlib.Path, *, ignore_root_lost_found: bool = False,
              compute_hash: bool = True) -> dict[str, dict]:
    """Walk a directory tree via O_NOFOLLOW descriptors, refusing symlinks, hardlinks and special files."""
    root_path = pathlib.Path(root_path)
    out: dict[str, dict] = {}
    try:
        root_fd = os.open(root_path, _DIR_FLAGS)
    except OSError as error:
        raise CapError('unsafe-path', f'{root_path} cannot be opened safely ({error.strerror or type(error).__name__})') from None
    try:
        _scan_dir(root_fd, '', out, ignore_root_lost_found=ignore_root_lost_found, compute_hash=compute_hash)
    finally:
        os.close(root_fd)
    return out


def _scan_dir(dir_fd: int, prefix: str, out: dict[str, dict], *, ignore_root_lost_found: bool,
              compute_hash: bool = True) -> None:
    for name in sorted(os.listdir(dir_fd)):
        rel = prefix + name
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if stat.S_ISLNK(st.st_mode):
            raise CapError('unsafe-content', f'refusing to migrate symlink {rel!r} inside download staging')
        if stat.S_ISDIR(st.st_mode):
            child_fd = os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
            try:
                cst = os.fstat(child_fd)
                if not os.path.samestat(cst, st):
                    raise CapError('source-changed', f'directory {rel!r} changed during scan')
                if ignore_root_lost_found and not prefix and name == 'lost+found':
                    if os.listdir(child_fd):
                        raise CapError('verification-failed', 'mounted image lost+found is not empty')
                    continue
                out[rel] = {
                    'kind': 'dir',
                    'mode': stat.S_IMODE(cst.st_mode),
                    'uid': cst.st_uid,
                    'gid': cst.st_gid,
                    'mtime_ns': cst.st_mtime_ns,
                    'dev': cst.st_dev,
                    'ino': cst.st_ino,
                }
                _scan_dir(child_fd, rel + '/', out, ignore_root_lost_found=False, compute_hash=compute_hash)
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(st.st_mode):
            if st.st_nlink != 1:
                raise CapError('unsafe-content', f'refusing to migrate hardlinked file {rel!r} (nlink={st.st_nlink})')
            file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
            try:
                fst = os.fstat(file_fd)
                if not stat.S_ISREG(fst.st_mode) or not os.path.samestat(fst, st):
                    raise CapError('source-changed', f'file {rel!r} changed during scan')
                entry = {
                    'kind': 'file',
                    'mode': stat.S_IMODE(fst.st_mode),
                    'uid': fst.st_uid,
                    'gid': fst.st_gid,
                    'size': fst.st_size,
                    'mtime_ns': fst.st_mtime_ns,
                    'dev': fst.st_dev,
                    'ino': fst.st_ino,
                }
                if compute_hash:
                    entry['sha256'] = _sha256_fd(file_fd)
                out[rel] = entry
            finally:
                os.close(file_fd)
        else:
            raise CapError('unsafe-content', f'refusing to migrate special file {rel!r} inside download staging')


def _estimated_disk_bytes(snapshot: dict[str, dict], block_size: int = 4096) -> int:
    total = 0
    for item in snapshot.values():
        if item['kind'] == 'file':
            size = item['size']
            total += ((size + block_size - 1) // block_size) * block_size if size else 0
        else:
            total += block_size
    return total


def _copy_fd(src_fd: int, dst_fd: int) -> str:
    digest = hashlib.sha256()
    while True:
        chunk = os.read(src_fd, 1 << 20)
        if not chunk:
            return digest.hexdigest()
        digest.update(chunk)
        view = memoryview(chunk)
        while view:
            written = os.write(dst_fd, view)
            view = view[written:]


def _open_rel_dir(root_fd: int, parts: tuple[str, ...]) -> int:
    fd = os.dup(root_fd)
    try:
        for part in parts:
            nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def copy_tree(src_root: pathlib.Path, dst_root: pathlib.Path, snapshot: dict[str, dict], *,
              chown_enabled: bool = True) -> None:
    """Copy a scanned tree into dst_root via O_NOFOLLOW descriptors at every component."""
    dirs = [(rel, meta) for rel, meta in sorted(snapshot.items()) if meta['kind'] == 'dir']
    files = [(rel, meta) for rel, meta in sorted(snapshot.items()) if meta['kind'] == 'file']
    src_root_fd = os.open(src_root, _DIR_FLAGS)
    try:
        dst_root_fd = os.open(dst_root, _DIR_FLAGS)
        try:
            for rel, _ in dirs:
                parts = pathlib.PurePosixPath(rel).parts
                parent_fd = _open_rel_dir(dst_root_fd, parts[:-1])
                try:
                    os.mkdir(parts[-1], 0o700, dir_fd=parent_fd)
                finally:
                    os.close(parent_fd)
            for rel, meta in files:
                parts = pathlib.PurePosixPath(rel).parts
                sp_fd = _open_rel_dir(src_root_fd, parts[:-1])
                try:
                    dp_fd = _open_rel_dir(dst_root_fd, parts[:-1])
                    try:
                        src_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                                         dir_fd=sp_fd)
                        try:
                            st = os.fstat(src_fd)
                            if not stat.S_ISREG(st.st_mode) or st.st_dev != meta['dev'] or st.st_ino != meta['ino']:
                                raise CapError('source-changed', f'file {rel!r} changed before copy')
                            dst_fd = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                             0o600, dir_fd=dp_fd)
                            try:
                                digest = _copy_fd(src_fd, dst_fd)
                                if digest != meta['sha256']:
                                    raise CapError('source-changed', f'file {rel!r} content changed during copy')
                                if chown_enabled:
                                    os.fchown(dst_fd, meta['uid'], meta['gid'])
                                os.fchmod(dst_fd, meta['mode'])
                                os.utime(dst_fd, ns=(st.st_atime_ns, meta['mtime_ns']))
                                os.fsync(dst_fd)
                            finally:
                                os.close(dst_fd)
                        finally:
                            os.close(src_fd)
                    finally:
                        os.close(dp_fd)
                finally:
                    os.close(sp_fd)
            # Restore directory permissions/owners bottom-up so read-only dirs do not block populating children.
            for rel, meta in reversed(dirs):
                parts = pathlib.PurePosixPath(rel).parts
                dfd = _open_rel_dir(dst_root_fd, parts)
                try:
                    if chown_enabled:
                        os.fchown(dfd, meta['uid'], meta['gid'])
                    os.fchmod(dfd, meta['mode'])
                    os.utime(dfd, ns=(meta['mtime_ns'], meta['mtime_ns']))
                finally:
                    os.close(dfd)
        finally:
            os.close(dst_root_fd)
    finally:
        os.close(src_root_fd)


def verify_tree_matches(expected: dict[str, dict], actual: dict[str, dict]) -> None:
    """Prove every file and directory matches expected bytes, SHA-256, mode and owner."""
    if set(expected) != set(actual):
        missing = sorted(set(expected) - set(actual))
        extra = sorted(set(actual) - set(expected))
        raise CapError('verification-failed', f'migrated tree mismatch (missing={missing[:5]}, extra={extra[:5]})')
    for rel, want in sorted(expected.items()):
        got = actual[rel]
        if got['kind'] != want['kind']:
            raise CapError('verification-failed', f'entry {rel!r} kind mismatch ({got["kind"]} != {want["kind"]})')
        if (got['mode'], got['uid'], got['gid']) != (want['mode'], want['uid'], want['gid']):
            raise CapError('verification-failed', f'entry {rel!r} permission/owner mismatch')
        if want['kind'] == 'file' and (got['size'] != want['size'] or got['sha256'] != want['sha256']):
            raise CapError('verification-failed', f'file {rel!r} byte/SHA-256 mismatch after copy')


def verify_source_unchanged(before: dict[str, dict], after: dict[str, dict]) -> None:
    """Prove source download staging did not change while migration copied it."""
    if set(before) != set(after):
        raise CapError('source-changed', 'source downloads changed during migration; originals left untouched')
    for rel, want in before.items():
        got = after[rel]
        keys = ('kind', 'mode', 'uid', 'gid', 'mtime_ns', 'dev', 'ino') + (('size', 'sha256') if want['kind'] == 'file' else ())
        if any(got.get(k) != want.get(k) for k in keys):
            raise CapError('source-changed', f'source entry {rel!r} changed during migration; originals left untouched')


# ---------- provisioning and safe migration ----------

def preallocate_image(path: pathlib.Path, *, limit_bytes: int = LIMIT_BYTES,
                      require_allocated: bool = True) -> None:
    """Create a root-only 0600 regular file preallocated to exact limit_bytes (never sparse)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        allocated = False
        if hasattr(os, 'posix_fallocate'):
            try:
                os.posix_fallocate(fd, 0, limit_bytes)
                allocated = True
            except OSError as error:
                if error.errno not in (errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL):
                    raise
        if not allocated:
            zero = b'\x00' * (1 << 20)
            remaining = limit_bytes
            while remaining > 0:
                chunk = zero if remaining >= len(zero) else zero[:remaining]
                written = os.write(fd, chunk)
                remaining -= written
        os.fsync(fd)
        st = os.fstat(fd)
        if st.st_size != limit_bytes:
            raise CapError('failed', f'preallocated image size {st.st_size} != {limit_bytes}')
        if require_allocated and st.st_blocks * 512 < limit_bytes:
            raise CapError('failed', f'backing image is sparse ({st.st_blocks * 512} < {limit_bytes})')
    except BaseException:
        os.close(fd)
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    os.close(fd)


def _default_run(argv: list[str], timeout: int = 120) -> tuple[int, str]:
    p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout + p.stderr).strip()


def active_bound_units(run_cmd=None) -> tuple[list[str], bool]:
    """Return (active_or_transitioning_units, state_known) for main browser and controller."""
    runner = run_cmd or _default_run
    try:
        rc, out = runner(['systemctl', 'is-active', *MAIN_BOUND_UNITS])
    except OSError:
        return list(MAIN_BOUND_UNITS), False
    states = out.split()
    if len(states) != len(MAIN_BOUND_UNITS):
        return list(MAIN_BOUND_UNITS), False
    if rc not in (0, 3, 4):
        return list(MAIN_BOUND_UNITS), False
    live = [unit for unit, state in zip(MAIN_BOUND_UNITS, states) if state not in ('inactive', 'failed')]
    return live, True


def _ensure_image_dir(image_dir: pathlib.Path, *, trusted_uid: int = 0, boundary: pathlib.Path | None = None) -> None:
    if not os.path.lexists(image_dir):
        os.mkdir(image_dir, 0o700)
        if os.geteuid() == 0:
            os.chown(image_dir, trusted_uid, trusted_uid)
    for part in _chain_parts(image_dir, boundary):
        st = os.lstat(part)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise CapError('unsafe-backing', f'backing directory {part} must be a plain directory')
        if st.st_uid != trusted_uid or (st.st_mode & 0o022):
            raise CapError('unsafe-backing', f'backing directory {part} must be root-owned and not group/world-writable')
    if os.lstat(image_dir).st_mode & 0o077:
        raise CapError('unsafe-backing', f'backing directory {image_dir} must be mode 0700 (root only)')


def _dir_entries(path: pathlib.Path) -> list[str]:
    fd = os.open(path, _DIR_FLAGS)
    try:
        return sorted(os.listdir(fd))
    finally:
        os.close(fd)


def _disk_free(path: pathlib.Path) -> int:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free


def ensure_full_allocation(path: pathlib.Path, *, trusted_uid: int = 0,
                           limit_bytes: int = LIMIT_BYTES,
                           boundary: pathlib.Path | None = None,
                           require_allocated: bool = True,
                           phase: str = '',
                           fallocate_fn=None) -> dict:
    """Verify a pinned, root-owned, exact-size backing image is fully allocated.

    If backing blocks became sparse (e.g. from mkfs zeroout on a regular file or kernel loop
    REQ_OP_WRITE_ZEROES hole punching), repairs ONLY missing block allocations using allocate-only
    posix_fallocate(fd, 0, limit_bytes) on the pinned existing descriptor (never O_CREAT, never
    O_TRUNC, never writing zeros over existing ext4 blocks), calls fsync, and re-verifies identity,
    exact size, and full block allocation.
    """
    target = pathlib.Path(os.path.abspath(path))
    suffix = f' {phase}' if phase else ''
    dir_state, dir_detail = _check_backing_dir(target.parent, trusted_uid=trusted_uid, boundary=boundary)
    if dir_state != 'ok':
        raise CapError('unsafe-backing', f'{dir_detail}{suffix}')
    parent_fd = _open_dir_nofollow(target.parent, boundary=boundary)
    try:
        try:
            fd = os.open(target.name, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
        except FileNotFoundError:
            raise CapError('missing', f'backing image {target} is missing{suffix}') from None
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise CapError('unsafe-backing', f'backing image {target} must not be a symlink{suffix}') from None
            raise CapError(
                'unsafe-backing',
                f'backing image {target} cannot be opened safely{suffix} ({error.strerror or type(error).__name__})',
            ) from None
        try:
            st = os.fstat(fd)
            lst = os.stat(target.name, dir_fd=parent_fd, follow_symlinks=False)
            if not os.path.samestat(st, lst):
                raise CapError('unsafe-backing', f'backing image {target} changed during open{suffix}')
            if not stat.S_ISREG(st.st_mode):
                raise CapError('unsafe-backing', f'backing image {target} must be a regular file{suffix}')
            if st.st_uid != trusted_uid or (st.st_mode & 0o077):
                raise CapError('unsafe-backing', f'backing image {target} must be root-owned with mode 0600{suffix}')
            if st.st_nlink != 1:
                raise CapError(
                    'unsafe-backing',
                    f'backing image {target} must not have hardlinks (nlink={st.st_nlink}){suffix}',
                )
            if st.st_size != limit_bytes:
                raise CapError(
                    'failed',
                    f'backing image {target} size is {st.st_size} bytes{suffix}, expected {limit_bytes}',
                )
            allocated_before = st.st_blocks * 512
            if not require_allocated or allocated_before >= limit_bytes:
                return {
                    'ok': True, 'repaired': False, 'size': st.st_size,
                    'allocated_bytes': allocated_before,
                }
            # Allocate-only repair: posix_fallocate allocates extents for holes in [0, limit_bytes)
            # without truncating, zeroing existing blocks, or altering ext4 content.
            fallocate = fallocate_fn or getattr(os, 'posix_fallocate', None)
            if fallocate is None:
                raise CapError(
                    'failed',
                    f'backing image {target} became sparse{suffix} '
                    f'({allocated_before} allocated bytes < {limit_bytes}) and posix_fallocate is unavailable',
                )
            try:
                fallocate(fd, 0, limit_bytes)
                os.fsync(fd)
            except OSError as error:
                raise CapError(
                    'failed',
                    f'backing image {target} became sparse{suffix} '
                    f'({allocated_before} allocated bytes < {limit_bytes}) and allocate-only posix_fallocate '
                    f'failed ({error.strerror or type(error).__name__})',
                ) from None
            after = os.fstat(fd)
            after_l = os.stat(target.name, dir_fd=parent_fd, follow_symlinks=False)
            if not os.path.samestat(after, after_l) or not os.path.samestat(after, st):
                raise CapError(
                    'unsafe-backing',
                    f'backing image {target} identity changed during allocation repair{suffix}',
                )
            if (not stat.S_ISREG(after.st_mode) or after.st_uid != trusted_uid
                    or (after.st_mode & 0o077) or after.st_nlink != 1):
                raise CapError(
                    'unsafe-backing',
                    f'backing image {target} permissions or link count changed during allocation repair{suffix}',
                )
            if after.st_size != limit_bytes:
                raise CapError(
                    'failed',
                    f'backing image {target} size changed to {after.st_size} bytes{suffix}, expected {limit_bytes}',
                )
            allocated_after = after.st_blocks * 512
            if allocated_after < limit_bytes:
                raise CapError(
                    'failed',
                    f'backing image {target} remained sparse{suffix} after allocate-only posix_fallocate '
                    f'({allocated_after} allocated bytes < {limit_bytes})',
                )
            return {
                'ok': True, 'repaired': True, 'size': after.st_size,
                'before_allocated_bytes': allocated_before,
                'allocated_bytes': allocated_after,
            }
        finally:
            os.close(fd)
    finally:
        os.close(parent_fd)


def _is_interrupted_stage_link(img: pathlib.Path, stage_img: pathlib.Path, *, mp: pathlib.Path,
                               stage_mnt: pathlib.Path, pre_mig: pathlib.Path, proc_path: pathlib.Path,
                               trusted_uid: int = 0, boundary: pathlib.Path | None = None) -> bool:
    """True only when a crash between os.link(stage, img) and os.unlink(stage) left one unmounted inode (nlink=2)."""
    if os.path.lexists(pre_mig):
        return False
    dir_state, _ = _check_backing_dir(img.parent, trusted_uid=trusted_uid, boundary=boundary)
    if dir_state != 'ok':
        return False
    try:
        if _mountinfo_entry(mp, proc_path) is not None or _mountinfo_entry(stage_mnt, proc_path) is not None:
            return False
        ist = os.lstat(img)
        sst = os.lstat(stage_img)
    except OSError:
        return False
    if stat.S_ISLNK(ist.st_mode) or not stat.S_ISREG(ist.st_mode):
        return False
    if stat.S_ISLNK(sst.st_mode) or not stat.S_ISREG(sst.st_mode):
        return False
    if ist.st_uid != trusted_uid or (ist.st_mode & 0o077):
        return False
    if sst.st_uid != trusted_uid or (sst.st_mode & 0o077):
        return False
    return ist.st_nlink == 2 and os.path.samestat(ist, sst)


def _open_dir_nofollow(path: pathlib.Path, *, boundary: pathlib.Path | None = None) -> int:
    parts = _chain_parts(path, boundary)
    fd = os.open(parts[0], _DIR_FLAGS)
    try:
        for part in parts[1:]:
            nxt = os.open(part.name, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def _create_mountpoint_dirs(mp: pathlib.Path, *, mp_state: str, owner_uid: int, owner_gid: int,
                            do_chown: bool, trusted_uid: int, boundary: pathlib.Path | None = None) -> None:
    """Create absent ~/Downloads (if needed) and ~/Downloads/om-browser strictly via O_NOFOLLOW descriptors."""
    owner_home = mp.parents[1] if len(mp.parents) >= 2 else mp.parent
    home_fd = _open_dir_nofollow(owner_home, boundary=boundary)
    try:
        parent_name = mp.parent.name
        parent_created = False
        if mp_state == 'absent-parent':
            try:
                os.mkdir(parent_name, 0o755, dir_fd=home_fd)
                parent_created = True
            except FileExistsError:
                pass
        parent_fd = os.open(parent_name, _DIR_FLAGS, dir_fd=home_fd)
        try:
            pst = os.fstat(parent_fd)
            if parent_created:
                if pst.st_uid != os.geteuid() or os.listdir(parent_fd):
                    raise CapError('unsafe-path', f'mountpoint parent {mp.parent} changed during creation')
                if do_chown:
                    os.fchown(parent_fd, owner_uid, owner_gid)
                os.fchmod(parent_fd, 0o755)
            elif pst.st_uid != owner_uid or (pst.st_mode & 0o022):
                raise CapError('unsafe-path', f'mountpoint parent {mp.parent} has unsafe owner or write bits')
            os.mkdir(mp.name, 0o700, dir_fd=parent_fd)
            mp_fd = os.open(mp.name, _DIR_FLAGS, dir_fd=parent_fd)
            try:
                mst = os.fstat(mp_fd)
                if mst.st_uid != os.geteuid() or os.listdir(mp_fd):
                    raise CapError('unsafe-path', f'mountpoint {mp} changed during creation')
                if do_chown:
                    os.fchown(mp_fd, owner_uid, owner_gid)
                os.fchmod(mp_fd, 0o700)
            finally:
                os.close(mp_fd)
        finally:
            os.close(parent_fd)
    finally:
        os.close(home_fd)


def _ensure_root_dir(dir_path: pathlib.Path, *, mode: int = 0o755, trusted_uid: int = 0,
                     do_chown: bool = False, boundary: pathlib.Path | None = None) -> None:
    """Create missing tail root-owned directories safely after verifying existing ancestors."""
    dir_path = pathlib.Path(os.path.abspath(dir_path))
    parts = _chain_parts(dir_path, boundary)
    for part in parts:
        try:
            st = os.lstat(part)
        except FileNotFoundError:
            os.mkdir(part, mode)
            if do_chown:
                os.chown(part, trusted_uid, trusted_uid)
            os.chmod(part, mode)
            st = os.lstat(part)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise CapError('unsafe-state', f'directory {part} must be a plain directory (no symlinks)')
        if st.st_uid != trusted_uid or (st.st_mode & 0o022):
            raise CapError('unsafe-state', f'directory {part} must be root-owned and not group/world-writable')


def _write_root_file_atomic(path: pathlib.Path, content: str, *, mode: int = 0o644,
                            trusted_uid: int = 0, do_chown: bool = False,
                            boundary: pathlib.Path | None = None) -> None:
    """Atomically write a root-owned regular file without following symlinks at any component."""
    path = pathlib.Path(os.path.abspath(path))
    _ensure_root_dir(path.parent, mode=0o755, trusted_uid=trusted_uid, do_chown=do_chown, boundary=boundary)
    parent_fd = os.open(path.parent, _DIR_FLAGS)
    try:
        try:
            existing = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if (stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode)
                    or existing.st_uid != trusted_uid or (existing.st_mode & 0o022)
                    or existing.st_nlink != 1):
                raise CapError('unsafe-state', f'{path} is not a safe root-owned regular file')
        tmp_name = f'.{path.name}.tmp.{os.getpid()}.{time.time_ns()}'
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     mode, dir_fd=parent_fd)
        try:
            data = content.encode('utf-8')
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            if do_chown:
                os.fchown(fd, trusted_uid, trusted_uid)
            os.fchmod(fd, mode)
            os.fsync(fd)
        except BaseException:
            os.close(fd)
            try:
                os.unlink(tmp_name, dir_fd=parent_fd)
            except OSError:
                pass
            raise
        os.close(fd)
        try:
            os.replace(tmp_name, path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            os.fsync(parent_fd)
        except BaseException:
            try:
                os.unlink(tmp_name, dir_fd=parent_fd)
            except OSError:
                pass
            raise
    finally:
        os.close(parent_fd)


def _commit_activation(*, state_path: pathlib.Path, dropin_paths: tuple[pathlib.Path, ...],
                       mp: pathlib.Path, img: pathlib.Path, limit_bytes: int,
                       runner, trusted_uid: int, do_chown: bool,
                       boundary: pathlib.Path | None,
                       enable_mount: bool = False) -> None:
    """Commit root-owned activation state and managed systemd drop-ins atomically.

    Order: enable mount unit (when requested) -> write drop-ins -> daemon-reload -> write state file.
    On failure before state commit on a previously unmigrated host, removes newly written drop-ins
    and disables the mount unit so rollback returns cleanly to unmigrated.
    """
    had_state = os.path.lexists(state_path)
    prev_dropin_exists = {dp: os.path.lexists(dp) for dp in dropin_paths}
    enabled_now = False
    written_dropins: list[pathlib.Path] = []
    expected_dp = dropin_text(mountpoint=mp, mount_unit=MOUNT_UNIT)
    try:
        if enable_mount:
            rc_en, out_en = runner(['systemctl', 'enable', MOUNT_UNIT])
            if rc_en != 0:
                raise CapError('mount-enable-failed', f'systemctl enable {MOUNT_UNIT} failed ({out_en[:200]})')
            enabled_now = True
        for dp in dropin_paths:
            _write_root_file_atomic(
                dp, expected_dp, mode=0o644, trusted_uid=trusted_uid,
                do_chown=do_chown, boundary=boundary,
            )
            written_dropins.append(dp)
        rc_rel, out_rel = runner(['systemctl', 'daemon-reload'])
        if rc_rel != 0:
            raise CapError('daemon-reload-failed', f'systemctl daemon-reload failed ({out_rel[:200]})')
        record = {
            'schema': 1,
            'kind': 'om-browser-download-cap',
            'state': 'active',
            'limit_bytes': limit_bytes,
            'mountpoint': str(mp),
            'image_path': str(img),
            'mount_unit': MOUNT_UNIT,
            'activated_at_unix': time.time(),
        }
        _write_root_file_atomic(
            state_path, json.dumps(record, indent=2, sort_keys=True) + '\n',
            mode=0o644, trusted_uid=trusted_uid, do_chown=do_chown, boundary=boundary,
        )
    except BaseException:
        if not had_state:
            for dp in written_dropins:
                if not prev_dropin_exists.get(dp):
                    try:
                        os.unlink(dp)
                    except OSError:
                        pass
            if enabled_now:
                try:
                    runner(['systemctl', 'disable', MOUNT_UNIT])
                except OSError:
                    pass
            if written_dropins or enabled_now:
                try:
                    runner(['systemctl', 'daemon-reload'])
                except OSError:
                    pass
        raise


def plan_migration(*, mountpoint=None, image_path=None, state_path=None, dropin_paths=None,
                   home_mount=None, proc=None, sys_dev_block=None, run_cmd=None,
                   trusted_uid: int = 0, owner_uid: int | None = None, owner_gid: int | None = None,
                   limit_bytes: int = LIMIT_BYTES, space_margin: int = SPACE_MARGIN_BYTES,
                   min_headroom: int = MIN_METADATA_HEADROOM, boundary: pathlib.Path | None = None,
                   verify_fn=None, statvfs_fn=None, privileged: bool | None = None) -> dict:
    """Read-only migration plan: current | complete-activation | fresh | mount-existing | migrate | deferred | refused."""
    mp = pathlib.Path(os.path.abspath(mountpoint or MOUNTPOINT))
    img = pathlib.Path(os.path.abspath(image_path or IMAGE_PATH))
    sp = pathlib.Path(os.path.abspath(state_path or STATE_PATH))
    dropins = tuple(
        pathlib.Path(os.path.abspath(p))
        for p in (DROPIN_PATHS if dropin_paths is None else dropin_paths)
    )
    img_dir = img.parent
    stage_img = img_dir / STAGE_IMAGE.name
    stage_mnt = img_dir / STAGE_MOUNT.name
    pre_mig = img_dir / PRE_MIGRATION.name
    home_probe = pathlib.Path(home_mount) if home_mount is not None else img_dir.parent
    proc_path = pathlib.Path(proc or PROC)
    sys_path = pathlib.Path(sys_dev_block or SYS_DEV_BLOCK)
    is_priv = (os.geteuid() == 0 or trusted_uid != 0) if privileged is None else privileged

    if not is_priv:
        act = read_activation_state(
            state_path=sp, dropin_paths=dropins, mountpoint=mp, image_path=img,
            limit_bytes=limit_bytes, trusted_uid=trusted_uid, boundary=boundary,
            check_dropins=True, check_pre_migration=False,
        )
        if act['state'] == 'unsafe-state' and not act.get('dropins_incomplete'):
            return {'state': 'refused', 'reason': 'unsafe-state', 'detail': act['detail'],
                    'existing_files': 0, 'existing_bytes': 0}
        if act['state'] == 'active':
            in_unit = verify_in_unit_mount(mountpoint=mp, proc=proc_path, limit_bytes=limit_bytes, statvfs_fn=statvfs_fn)
            if in_unit['ok']:
                return {'state': 'current', 'detail': in_unit['detail'], 'existing_files': 0, 'existing_bytes': 0}
        return {'state': 'not-inspectable', 'detail': 'run with sudo to inspect and prepare the 2 GB download staging mount',
                'existing_files': 0, 'existing_bytes': 0}

    act = read_activation_state(
        state_path=sp, dropin_paths=dropins, mountpoint=mp, image_path=img,
        limit_bytes=limit_bytes, trusted_uid=trusted_uid, boundary=boundary,
        check_dropins=True, check_pre_migration=True,
    )
    if act['state'] == 'interrupted-migration':
        return {
            'state': 'refused', 'reason': 'interrupted-migration',
            'detail': (
                f'previous migration left preserved originals at {pre_mig}; inspect and recover '
                'without deleting unverified files (see docs/run/MAINTAIN.md#download-staging-recovery)'
            ),
            'existing_files': 0, 'existing_bytes': 0,
        }
    if act['state'] == 'unsafe-state' and not act.get('dropins_incomplete'):
        return {'state': 'refused', 'reason': 'unsafe-state', 'detail': act['detail'],
                'existing_files': 0, 'existing_bytes': 0}

    if verify_fn is not None:
        live = verify_fn()
    else:
        live = verify_mount(
            mountpoint=mp, image_path=img, proc=proc_path, sys_dev_block=sys_path,
            trusted_uid=trusted_uid, owner_uid=owner_uid, owner_gid=owner_gid,
            limit_bytes=limit_bytes, boundary=boundary, statvfs_fn=statvfs_fn,
        )
    if live['ok']:
        if act['state'] == 'active':
            return {'state': 'current', 'detail': live['detail'], 'existing_files': 0, 'existing_bytes': 0}
        active, known = active_bound_units(run_cmd)
        if not known or active:
            who = ', '.join(active) if known else 'om-browser.service / om-browser-controller.service (state unknown)'
            return {
                'state': 'deferred', 'reason': 'browser-active',
                'detail': (
                    f'cannot commit download staging activation while {who} is active; at a quiet point run '
                    f'`{QUIET_STOP_COMMAND}`, then `{QUIET_PLAN_COMMAND}` (plan), `{QUIET_MIGRATE_COMMAND}`, '
                    f'and `{QUIET_START_COMMAND}`'
                ),
                'existing_files': 0, 'existing_bytes': 0,
            }
        return {
            'state': 'complete-activation',
            'detail': f'2 GB download staging mount at {mp} is live; commit activation state and unit drop-ins',
            'existing_files': 0, 'existing_bytes': 0,
        }

    if os.path.lexists(pre_mig):
        return {
            'state': 'refused', 'reason': 'interrupted-migration',
            'detail': (
                f'previous migration left preserved originals at {pre_mig}; inspect and recover '
                'without deleting unverified files (see docs/run/MAINTAIN.md#download-staging-recovery)'
            ),
            'existing_files': 0, 'existing_bytes': 0,
        }

    if live['state'] in ('wrong-mount', 'oversized', 'unsafe-path'):
        return {'state': 'refused', 'reason': live['state'], 'detail': live['detail'],
                'existing_files': 0, 'existing_bytes': 0}

    uid, gid = _owner_ids(owner_uid, owner_gid)
    mp_state, mp_detail, _, _ = _check_mountpoint_chain(
        mp, trusted_uid=trusted_uid, owner_uid=uid, owner_gid=gid,
        require_leaf=False, allow_absent_parent=True, boundary=boundary,
    )
    if mp_state not in ('ok', 'absent', 'absent-parent'):
        return {'state': 'refused', 'reason': mp_state, 'detail': mp_detail,
                'existing_files': 0, 'existing_bytes': 0}

    existing_files = existing_bytes = 0
    if mp_state == 'ok':
        try:
            snap = scan_tree(mp, compute_hash=False)
        except CapError as error:
            return {'state': 'refused', 'reason': error.state, 'detail': str(error),
                    'existing_files': 0, 'existing_bytes': 0}
        existing_files = sum(1 for item in snap.values() if item['kind'] == 'file')
        existing_bytes = sum(item['size'] for item in snap.values() if item['kind'] == 'file')
        if existing_bytes > max(0, limit_bytes - min_headroom):
            return {
                'state': 'refused', 'reason': 'oversized',
                'detail': (
                    f'existing {mp} holds {existing_bytes:,} bytes ({existing_files} file(s)), which does not fit '
                    f'inside the {limit_bytes:,}-byte staging image with ext4 metadata headroom; move files out first'
                ),
                'existing_files': existing_files, 'existing_bytes': existing_bytes,
            }

    active, known = active_bound_units(run_cmd)
    if not known or active:
        who = ', '.join(active) if known else 'om-browser.service / om-browser-controller.service (state unknown)'
        return {
            'state': 'deferred', 'reason': 'browser-active',
            'detail': (
                f'cannot migrate {mp} while {who} is active; at a quiet point run `{QUIET_STOP_COMMAND}`, '
                f'then `{QUIET_PLAN_COMMAND}` (plan), `{QUIET_MIGRATE_COMMAND}`, and `{QUIET_START_COMMAND}`'
            ),
            'existing_files': existing_files, 'existing_bytes': existing_bytes,
        }

    if os.path.lexists(img) and not _is_interrupted_stage_link(
        img, stage_img, mp=mp, stage_mnt=stage_mnt, pre_mig=pre_mig,
        proc_path=proc_path, trusted_uid=trusted_uid, boundary=boundary,
    ):
        img_state, img_detail, _ = _check_backing_image(
            img, trusted_uid=trusted_uid, limit_bytes=limit_bytes, boundary=boundary,
        )
        if img_state != 'ok':
            return {'state': 'refused', 'reason': img_state, 'detail': img_detail,
                    'existing_files': existing_files, 'existing_bytes': existing_bytes}
        if mp_state == 'ok' and _dir_entries(mp):
            return {
                'state': 'refused', 'reason': 'nonempty-mountpoint-with-existing-image',
                'detail': (
                    f'{mp} is non-empty ({existing_files} file(s)) while backing image {img} already exists; '
                    'refusing to overlay or overwrite existing files (inspect both read-only per '
                    'docs/run/MAINTAIN.md#download-staging-recovery)'
                ),
                'existing_files': existing_files, 'existing_bytes': existing_bytes,
            }
        return {
            'state': 'mount-existing',
            'detail': f'existing {limit_bytes:,}-byte image {img} ready to mount at {mp}',
            'existing_files': 0, 'existing_bytes': 0,
        }

    free_home = _disk_free(home_probe)
    need_home = limit_bytes + space_margin
    if free_home < need_home:
        return {
            'state': 'refused', 'reason': 'insufficient-space',
            'detail': (
                f'insufficient free space on {home_probe}: need {need_home:,} bytes '
                f'({limit_bytes:,} image + {space_margin:,} margin), only {free_home:,} bytes free'
            ),
            'existing_files': existing_files, 'existing_bytes': existing_bytes,
        }

    if existing_files or (mp_state == 'ok' and _dir_entries(mp)):
        return {
            'state': 'migrate',
            'detail': (
                f'create {limit_bytes:,}-byte preallocated image {img}, migrate and verify '
                f'{existing_files} file(s) ({existing_bytes:,} bytes) from {mp}, preserve originals, and mount'
            ),
            'existing_files': existing_files, 'existing_bytes': existing_bytes,
        }
    return {
        'state': 'fresh',
        'detail': f'create {limit_bytes:,}-byte preallocated ext4 image {img} for {mp}',
        'existing_files': 0, 'existing_bytes': 0,
    }


def _cleanup_staging(stage_image: pathlib.Path, stage_mount: pathlib.Path, *,
                     mounted: bool, umount_fn) -> None:
    if mounted:
        umount_fn(stage_mount)
    if stage_mount.exists():
        try:
            os.rmdir(stage_mount)
        except OSError:
            pass
    if os.path.lexists(stage_image):
        try:
            os.unlink(stage_image)
        except OSError:
            pass


def ensure_migrated(*, activate: bool = True, mountpoint=None, image_path=None, state_path=None,
                    dropin_paths=None, home_mount=None, proc=None, sys_dev_block=None,
                    run_cmd=None, trusted_uid: int = 0, owner_uid: int | None = None,
                    owner_gid: int | None = None, limit_bytes: int = LIMIT_BYTES,
                    space_margin: int = SPACE_MARGIN_BYTES,
                    min_headroom: int = MIN_METADATA_HEADROOM, boundary: pathlib.Path | None = None,
                    verify_fn=None, statvfs_fn=None, preallocate_fn=None, fallocate_fn=None,
                    mkfs_fn=None, fsck_fn=None, mount_stage_fn=None, umount_stage_fn=None,
                    require_allocated: bool = True, chown_enabled: bool | None = None) -> dict:
    """Safely provision or migrate main OM Browser's 2 GB download staging filesystem.

    Invariants:
    - Never stops or restarts a live browser or controller.
    - Never overlays or hides existing files at the mountpoint.
    - Never deletes owner files (originals are rolled back on failure, or preserved on success).
    - Commits root-owned activation state and managed systemd drop-ins atomically once ready.
    - Never falls back to uncapped /home on failure.
    """
    mp = pathlib.Path(os.path.abspath(mountpoint or MOUNTPOINT))
    img = pathlib.Path(os.path.abspath(image_path or IMAGE_PATH))
    sp = pathlib.Path(os.path.abspath(state_path or STATE_PATH))
    dropins = tuple(
        pathlib.Path(os.path.abspath(p))
        for p in (DROPIN_PATHS if dropin_paths is None else dropin_paths)
    )
    img_dir = img.parent
    stage_img = img_dir / STAGE_IMAGE.name
    stage_mnt = img_dir / STAGE_MOUNT.name
    pre_mig = img_dir / PRE_MIGRATION.name
    lock_file = img_dir / LOCK_PATH.name
    home_probe = pathlib.Path(home_mount) if home_mount is not None else img_dir.parent
    proc_path = pathlib.Path(proc or PROC)
    sys_path = pathlib.Path(sys_dev_block or SYS_DEV_BLOCK)
    runner = run_cmd or _default_run
    do_chown = (os.geteuid() == 0) if chown_enabled is None else chown_enabled

    def do_verify():
        if verify_fn is not None:
            return verify_fn()
        return verify_mount(
            mountpoint=mp, image_path=img, proc=proc_path, sys_dev_block=sys_path,
            trusted_uid=trusted_uid, owner_uid=owner_uid, owner_gid=owner_gid,
            limit_bytes=limit_bytes, boundary=boundary, statvfs_fn=statvfs_fn,
        )

    uid, gid = _owner_ids(owner_uid, owner_gid)

    # Fast read-only check before creating any directory or lock file: current only when mount AND
    # committed activation state AND managed drop-ins are all verified intact.
    act = read_activation_state(
        state_path=sp, dropin_paths=dropins, mountpoint=mp, image_path=img,
        limit_bytes=limit_bytes, trusted_uid=trusted_uid, boundary=boundary,
        check_dropins=True, check_pre_migration=True,
    )
    live = do_verify()
    if live['ok'] and act['state'] == 'active':
        return {'state': 'current', 'detail': live['detail'], 'mutated': False}

    # Pre-check path safety, activation state and active services before touching IMAGE_DIR.
    pre_plan = plan_migration(
        mountpoint=mp, image_path=img, state_path=sp, dropin_paths=dropins,
        home_mount=home_probe, proc=proc_path, sys_dev_block=sys_path, run_cmd=runner,
        trusted_uid=trusted_uid, owner_uid=uid, owner_gid=gid, limit_bytes=limit_bytes,
        space_margin=space_margin, min_headroom=min_headroom, boundary=boundary,
        verify_fn=do_verify, statvfs_fn=statvfs_fn,
    )
    if pre_plan['state'] in ('current', 'deferred', 'refused', 'not-inspectable'):
        return dict(pre_plan, mutated=False)

    try:
        _ensure_image_dir(img_dir, trusted_uid=trusted_uid, boundary=boundary)
    except CapError as error:
        return {'state': 'refused', 'reason': error.state, 'detail': str(error), 'mutated': False}

    lfd = os.open(lock_file, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(lfd, fcntl.LOCK_EX)
        return _ensure_migrated_locked(
            activate=activate, mp=mp, img=img, img_dir=img_dir, sp=sp, dropins=dropins,
            stage_img=stage_img, stage_mnt=stage_mnt, pre_mig=pre_mig, home_probe=home_probe,
            proc_path=proc_path, sys_path=sys_path, runner=runner, trusted_uid=trusted_uid,
            uid=uid, gid=gid, limit_bytes=limit_bytes, space_margin=space_margin,
            min_headroom=min_headroom, boundary=boundary, do_verify=do_verify,
            statvfs_fn=statvfs_fn, preallocate_fn=preallocate_fn, fallocate_fn=fallocate_fn,
            mkfs_fn=mkfs_fn, fsck_fn=fsck_fn, mount_stage_fn=mount_stage_fn,
            umount_stage_fn=umount_stage_fn, require_allocated=require_allocated, do_chown=do_chown,
        )
    finally:
        try:
            fcntl.flock(lfd, fcntl.LOCK_UN)
        finally:
            os.close(lfd)


def _ensure_migrated_locked(*, activate, mp, img, img_dir, sp, dropins, stage_img, stage_mnt, pre_mig,
                            home_probe, proc_path, sys_path, runner, trusted_uid, uid, gid, limit_bytes,
                            space_margin, min_headroom, boundary, do_verify, statvfs_fn,
                            preallocate_fn, fallocate_fn, mkfs_fn, fsck_fn, mount_stage_fn,
                            umount_stage_fn, require_allocated, do_chown) -> dict:
    def _ensure_alloc(target: pathlib.Path, phase: str) -> dict:
        return ensure_full_allocation(
            target,
            trusted_uid=trusted_uid,
            limit_bytes=limit_bytes,
            boundary=boundary,
            require_allocated=require_allocated,
            phase=phase,
            fallocate_fn=fallocate_fn,
        )

    def _guard_loop_discard(target_mp: pathlib.Path, target_img: pathlib.Path, *,
                            require_owner_mountpoint: bool = True) -> None:
        res = disable_mounted_loop_discard(
            mountpoint=target_mp, image_path=target_img, proc=proc_path, sys_dev_block=sys_path,
            trusted_uid=trusted_uid, owner_uid=uid, owner_gid=gid,
            limit_bytes=limit_bytes, boundary=boundary,
            require_owner_mountpoint=require_owner_mountpoint,
        )
        if res['state'] == 'failed':
            raise CapError('failed', f'loop discard guard failed: {res["detail"]}')
    act = read_activation_state(
        state_path=sp, dropin_paths=dropins, mountpoint=mp, image_path=img,
        limit_bytes=limit_bytes, trusted_uid=trusted_uid, boundary=boundary,
        check_dropins=True, check_pre_migration=True,
    )
    if act['state'] == 'interrupted-migration':
        return {
            'state': 'refused', 'reason': 'interrupted-migration', 'mutated': False,
            'detail': (
                f'previous migration left preserved originals at {pre_mig}; inspect and recover '
                'without deleting unverified files (see docs/run/MAINTAIN.md#download-staging-recovery)'
            ),
        }
    if act['state'] == 'unsafe-state' and not act.get('dropins_incomplete'):
        return {'state': 'refused', 'reason': 'unsafe-state', 'detail': act['detail'], 'mutated': False}

    live = do_verify()
    if live['ok'] and act['state'] == 'active':
        return {'state': 'current', 'detail': live['detail'], 'mutated': False}

    if os.path.lexists(pre_mig):
        return {
            'state': 'refused', 'reason': 'interrupted-migration', 'mutated': False,
            'detail': (
                f'previous migration left preserved originals at {pre_mig}; inspect and recover '
                'without deleting unverified files (see docs/run/MAINTAIN.md#download-staging-recovery)'
            ),
        }

    active, known = active_bound_units(runner)
    if not known or active:
        who = ', '.join(active) if known else 'om-browser.service / om-browser-controller.service (state unknown)'
        return {
            'state': 'deferred', 'reason': 'browser-active', 'mutated': False,
            'detail': (
                f'cannot migrate {mp} while {who} is active; at a quiet point run `{QUIET_STOP_COMMAND}`, '
                f'then `{QUIET_PLAN_COMMAND}` (plan), `{QUIET_MIGRATE_COMMAND}`, and `{QUIET_START_COMMAND}`'
            ),
        }

    # Case 0: Mount is already live and verified; enforce loop discard guard, verify allocation, and commit.
    if live['ok']:
        try:
            _guard_loop_discard(mp, img, require_owner_mountpoint=True)
            if os.path.lexists(img):
                _ensure_alloc(img, 'before commit')
            _commit_activation(
                state_path=sp, dropin_paths=dropins, mp=mp, img=img, limit_bytes=limit_bytes,
                runner=runner, trusted_uid=trusted_uid, do_chown=do_chown,
                boundary=boundary, enable_mount=activate,
            )
        except (CapError, OSError) as error:
            reason = error.state if isinstance(error, CapError) else 'os-error'
            return {'state': 'refused' if reason == 'unsafe-state' else 'failed', 'reason': reason,
                    'detail': str(error), 'mutated': False}
        return {
            'state': 'activated', 'mutated': True,
            'detail': f'committed 2 GB download staging activation state and unit drop-ins for {mp}',
        }

    mp_state, mp_detail, _, _ = _check_mountpoint_chain(
        mp, trusted_uid=trusted_uid, owner_uid=uid, owner_gid=gid,
        require_leaf=False, allow_absent_parent=True, boundary=boundary,
    )
    if mp_state not in ('ok', 'absent', 'absent-parent'):
        return {'state': 'refused', 'reason': mp_state, 'detail': mp_detail, 'mutated': False}

    # Recover only our own interrupted link(stage_img, img) before unlink(stage_img): originals at mp are untouched.
    if os.path.lexists(img) and _is_interrupted_stage_link(
        img, stage_img, mp=mp, stage_mnt=stage_mnt, pre_mig=pre_mig,
        proc_path=proc_path, trusted_uid=trusted_uid, boundary=boundary,
    ):
        os.unlink(img)
        os.unlink(stage_img)

    # Case A: Backing image already exists (e.g. previously prepared or unmounted).
    if os.path.lexists(img):
        img_state, img_detail, _ = _check_backing_image(
            img, trusted_uid=trusted_uid, limit_bytes=limit_bytes, boundary=boundary,
        )
        if img_state != 'ok':
            return {'state': 'refused', 'reason': img_state, 'detail': img_detail, 'mutated': False}
        if mp_state == 'ok' and _dir_entries(mp):
            return {
                'state': 'refused', 'reason': 'nonempty-mountpoint-with-existing-image', 'mutated': False,
                'detail': (
                    f'{mp} is non-empty while backing image {img} already exists; refusing to overlay files '
                    '(inspect both read-only per docs/run/MAINTAIN.md#download-staging-recovery)'
                ),
            }
        if mp_state in ('absent', 'absent-parent'):
            try:
                _create_mountpoint_dirs(
                    mp, mp_state=mp_state, owner_uid=uid, owner_gid=gid,
                    do_chown=do_chown, trusted_uid=trusted_uid, boundary=boundary,
                )
            except (CapError, OSError) as error:
                reason = error.state if isinstance(error, CapError) else 'os-error'
                return {'state': 'refused' if reason == 'unsafe-path' else 'failed', 'reason': reason,
                        'detail': str(error), 'mutated': False}
        if not activate:
            try:
                _ensure_alloc(img, 'before commit')
                _commit_activation(
                    state_path=sp, dropin_paths=dropins, mp=mp, img=img, limit_bytes=limit_bytes,
                    runner=runner, trusted_uid=trusted_uid, do_chown=do_chown,
                    boundary=boundary, enable_mount=False,
                )
            except (CapError, OSError) as error:
                reason = error.state if isinstance(error, CapError) else 'os-error'
                return {'state': 'refused' if reason == 'unsafe-state' else 'failed', 'reason': reason,
                        'detail': str(error), 'mutated': False}
            return {'state': 'prepared', 'detail': f'existing image {img} ready for {MOUNT_UNIT}', 'mutated': True}
        rc, out = runner(['systemctl', 'start', MOUNT_UNIT])
        if rc != 0:
            return {'state': 'failed', 'reason': 'mount-start-failed', 'mutated': False,
                    'detail': f'systemctl start {MOUNT_UNIT} failed ({out[:200]})'}
        try:
            _guard_loop_discard(mp, img, require_owner_mountpoint=True)
            _ensure_alloc(img, 'after final mount')
            after = do_verify()
            if not after['ok']:
                raise CapError(after['state'], f'mounted {mp} failed post-mount verification: {after["detail"]}')
            _ensure_alloc(img, 'before commit')
            _commit_activation(
                state_path=sp, dropin_paths=dropins, mp=mp, img=img, limit_bytes=limit_bytes,
                runner=runner, trusted_uid=trusted_uid, do_chown=do_chown,
                boundary=boundary, enable_mount=True,
            )
        except (CapError, OSError) as error:
            runner(['systemctl', 'stop', MOUNT_UNIT])
            reason = error.state if isinstance(error, CapError) else 'os-error'
            return {'state': 'refused' if reason == 'unsafe-state' else 'failed', 'reason': reason,
                    'detail': str(error), 'mutated': False}
        return {'state': 'mounted', 'detail': after['detail'], 'mutated': True}

    # Case B: Fresh image creation or non-empty migration.
    snapshot: dict[str, dict] = {}
    if mp_state == 'ok':
        try:
            snapshot = scan_tree(mp)
        except CapError as error:
            return {'state': 'refused', 'reason': error.state, 'detail': str(error), 'mutated': False}
    existing_files = sum(1 for item in snapshot.values() if item['kind'] == 'file')
    existing_bytes = sum(item['size'] for item in snapshot.values() if item['kind'] == 'file')
    has_entries = bool(snapshot)
    if existing_bytes > max(0, limit_bytes - min_headroom):
        return {
            'state': 'refused', 'reason': 'oversized', 'mutated': False,
            'detail': (
                f'existing {mp} holds {existing_bytes:,} bytes ({existing_files} file(s)), exceeding the '
                f'{limit_bytes:,}-byte staging cap after ext4 metadata headroom; move files out first'
            ),
        }

    free_home = _disk_free(home_probe)
    need_home = limit_bytes + space_margin
    if free_home < need_home:
        return {
            'state': 'refused', 'reason': 'insufficient-space', 'mutated': False,
            'detail': f'insufficient free space on {home_probe}: need {need_home:,} bytes, {free_home:,} bytes free',
        }

    def default_mkfs(target_img: pathlib.Path):
        rc, out = runner([
            MKFS_EXT4, '-F', '-q', '-m', '0', '-L', FSLABEL,
            '-E', f'nodiscard,lazy_itable_init=0,lazy_journal_init=0,root_owner={uid}:{gid}',
            str(target_img),
        ])
        if rc != 0:
            raise CapError('failed', f'mkfs.ext4 failed ({out[:200]})')

    def default_fsck(target_img: pathlib.Path):
        rc, out = runner([E2FSCK_BIN, '-fn', '-E', 'nodiscard', str(target_img)])
        if rc != 0:
            raise CapError('failed', f'e2fsck -fn -E nodiscard failed ({out[:200]})')

    def default_mount_stage(target_img: pathlib.Path, target_mnt: pathlib.Path):
        rc, out = runner([MOUNT_BIN, '-t', REQUIRED_FSTYPE, '-o', 'loop,rw,nodev,nosuid,noexec,nodiscard',
                          str(target_img), str(target_mnt)])
        if rc != 0:
            raise CapError('failed', f'staging mount failed ({out[:200]})')

    def default_umount_stage(target_mnt: pathlib.Path):
        rc, out = runner([UMOUNT_BIN, str(target_mnt)])
        if rc != 0:
            raise CapError('failed', f'staging umount failed ({out[:200]})')

    do_mkfs = mkfs_fn or default_mkfs
    do_fsck = fsck_fn or default_fsck
    do_mount_stage = mount_stage_fn or default_mount_stage
    do_umount_stage = umount_stage_fn or default_umount_stage

    # Clean only stale staging artifacts from an earlier aborted prep inside root-owned IMAGE_DIR.
    if os.path.lexists(stage_mnt):
        if _mountinfo_entry(stage_mnt, proc_path) is not None:
            return {'state': 'refused', 'reason': 'interrupted-staging-mount', 'mutated': False,
                    'detail': f'stale staging mount {stage_mnt} is still mounted; unmount and inspect first'}
        try:
            os.rmdir(stage_mnt)
        except OSError as error:
            return {'state': 'refused', 'reason': 'interrupted-staging-mount', 'mutated': False,
                    'detail': f'stale staging directory {stage_mnt} could not be cleared ({error.strerror})'}
    if os.path.lexists(stage_img):
        os.unlink(stage_img)

    stage_mounted = False
    try:
        if preallocate_fn is not None:
            preallocate_fn(stage_img, limit_bytes)
        else:
            preallocate_image(stage_img, limit_bytes=limit_bytes, require_allocated=require_allocated)
        do_mkfs(stage_img)
        _ensure_alloc(stage_img, 'after mkfs.ext4')
        os.mkdir(stage_mnt, 0o700)
        do_mount_stage(stage_img, stage_mnt)
        stage_mounted = True
        _guard_loop_discard(stage_mnt, stage_img, require_owner_mountpoint=False)
        if do_chown:
            os.chown(stage_mnt, uid, gid)
        os.chmod(stage_mnt, 0o700)

        if has_entries:
            vfs = (statvfs_fn or os.statvfs)(stage_mnt)
            avail = vfs.f_bavail * vfs.f_frsize
            block_size = vfs.f_frsize or 4096
            needed = _estimated_disk_bytes(snapshot, block_size=block_size)
            if needed > avail:
                raise CapError(
                    'oversized',
                    f'existing downloads need {needed:,} bytes on ext4, exceeding {avail:,} bytes available '
                    f'in the {limit_bytes:,}-byte staging image; originals untouched',
                )
            copy_tree(mp, stage_mnt, snapshot, chown_enabled=do_chown)
            copied = scan_tree(stage_mnt, ignore_root_lost_found=True)
            verify_tree_matches(snapshot, copied)
            verify_source_unchanged(snapshot, scan_tree(mp))

        os.sync()
        do_umount_stage(stage_mnt)
        stage_mounted = False
        os.rmdir(stage_mnt)
        _ensure_alloc(stage_img, 'after staging copy and unmount')
        do_fsck(stage_img)
        _ensure_alloc(stage_img, 'after e2fsck')
    except CapError as error:
        _cleanup_staging(stage_img, stage_mnt, mounted=stage_mounted, umount_fn=do_umount_stage)
        state = 'refused' if error.state in ('oversized', 'unsafe-content', 'unsafe-path', 'source-changed') else 'failed'
        return {'state': state, 'reason': error.state, 'detail': str(error), 'mutated': False}
    except OSError as error:
        _cleanup_staging(stage_img, stage_mnt, mounted=stage_mounted, umount_fn=do_umount_stage)
        return {'state': 'failed', 'reason': 'os-error',
                'detail': f'staging failed ({error.strerror or type(error).__name__}); originals untouched',
                'mutated': False}

    # Re-verify bound services did not start while staging ran.
    active, known = active_bound_units(runner)
    if not known or active:
        _cleanup_staging(stage_img, stage_mnt, mounted=False, umount_fn=do_umount_stage)
        return {'state': 'deferred', 'reason': 'browser-active', 'mutated': False,
                'detail': 'browser/controller became active during staging; aborted before switch, originals untouched'}

    # Fresh empty setup with activate=False: promote image, commit activation state/drop-ins without starting units.
    if not has_entries and not activate:
        if mp_state == 'ok':
            try:
                if _dir_entries(mp):
                    _cleanup_staging(stage_img, stage_mnt, mounted=False, umount_fn=do_umount_stage)
                    return {
                        'state': 'refused', 'reason': 'source-changed', 'mutated': False,
                        'detail': f'{mp} gained files during staging; aborted before promoting image, originals untouched',
                    }
            except OSError as error:
                _cleanup_staging(stage_img, stage_mnt, mounted=False, umount_fn=do_umount_stage)
                return {'state': 'failed', 'reason': 'os-error',
                        'detail': f'mountpoint check before promote failed ({error.strerror or type(error).__name__})',
                        'mutated': False}
        if mp_state in ('absent', 'absent-parent'):
            try:
                _create_mountpoint_dirs(
                    mp, mp_state=mp_state, owner_uid=uid, owner_gid=gid,
                    do_chown=do_chown, trusted_uid=trusted_uid, boundary=boundary,
                )
            except (CapError, OSError) as error:
                _cleanup_staging(stage_img, stage_mnt, mounted=False, umount_fn=do_umount_stage)
                reason = error.state if isinstance(error, CapError) else 'os-error'
                return {'state': 'refused' if reason == 'unsafe-path' else 'failed', 'reason': reason,
                        'detail': str(error), 'mutated': False}
        os.link(stage_img, img)
        os.unlink(stage_img)
        try:
            _ensure_alloc(img, 'after promotion')
            _commit_activation(
                state_path=sp, dropin_paths=dropins, mp=mp, img=img, limit_bytes=limit_bytes,
                runner=runner, trusted_uid=trusted_uid, do_chown=do_chown,
                boundary=boundary, enable_mount=False,
            )
        except (CapError, OSError) as error:
            try:
                os.unlink(img)
            except OSError:
                pass
            reason = error.state if isinstance(error, CapError) else 'os-error'
            return {'state': 'refused' if reason == 'unsafe-state' else 'failed', 'reason': reason,
                    'detail': str(error), 'mutated': False}
        return {
            'state': 'prepared', 'mutated': True, 'files': 0, 'bytes': 0,
            'detail': f'prepared {limit_bytes:,}-byte preallocated ext4 image {img} for {mp}',
        }

    # Controlled switch: promote image, move originals aside atomically, re-verify moved originals,
    # mount, verify live tree, then commit activation state and managed drop-ins atomically.
    promoted = False
    moved_originals = False
    created_mp = False
    try:
        os.link(stage_img, img)
        os.unlink(stage_img)
        promoted = True
        _ensure_alloc(img, 'after promotion')
        if mp_state == 'ok':
            os.rename(mp, pre_mig)
            moved_originals = True
            # Recheck moved originals inside root-only IMAGE_DIR so no late write before rename can be hidden.
            verify_source_unchanged(snapshot, scan_tree(pre_mig))
        _create_mountpoint_dirs(
            mp, mp_state='absent' if mp_state == 'ok' else mp_state, owner_uid=uid, owner_gid=gid,
            do_chown=do_chown, trusted_uid=trusted_uid, boundary=boundary,
        )
        created_mp = True

        rc, out = runner(['systemctl', 'start', MOUNT_UNIT])
        if rc != 0:
            raise CapError('mount-start-failed', f'systemctl start {MOUNT_UNIT} failed ({out[:200]})')
        _guard_loop_discard(mp, img, require_owner_mountpoint=True)
        _ensure_alloc(img, 'after final mount')
        after = do_verify()
        if not after['ok']:
            runner(['systemctl', 'stop', MOUNT_UNIT])
            raise CapError(after['state'], f'live mount verification failed: {after["detail"]}')
        if has_entries:
            live_tree = scan_tree(mp, ignore_root_lost_found=True)
            verify_tree_matches(snapshot, live_tree)
        _ensure_alloc(img, 'before commit')
        after_commit = do_verify()
        if not after_commit['ok']:
            runner(['systemctl', 'stop', MOUNT_UNIT])
            raise CapError(after_commit['state'], f'pre-commit mount verification failed: {after_commit["detail"]}')
        _commit_activation(
            state_path=sp, dropin_paths=dropins, mp=mp, img=img, limit_bytes=limit_bytes,
            runner=runner, trusted_uid=trusted_uid, do_chown=do_chown,
            boundary=boundary, enable_mount=True,
        )
    except (CapError, OSError) as error:
        rolled_back = _rollback_switch(
            mp=mp, img=img, pre_mig=pre_mig, moved_originals=moved_originals,
            created_mp=created_mp, promoted=promoted, proc_path=proc_path, runner=runner,
        )
        detail = str(error)
        if rolled_back:
            detail += f'; restored original {mp} intact'
        else:
            detail += f'; originals preserved at {pre_mig} (manual inspection required)'
        reason = error.state if isinstance(error, CapError) else 'os-error'
        out_state = 'refused' if (rolled_back and reason in ('source-changed', 'unsafe-content', 'unsafe-path', 'unsafe-state')) else 'failed'
        return {
            'state': out_state,
            'reason': reason,
            'detail': detail,
            'rolled_back': rolled_back,
            'mutated': not rolled_back,
        }

    preserved = None
    if moved_originals:
        if has_entries:
            stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
            target = img_dir / (MIGRATED_PREFIX + stamp)
            suffix = 1
            while os.path.lexists(target):
                suffix += 1
                target = img_dir / f'{MIGRATED_PREFIX}{stamp}-{suffix}'
            os.rename(pre_mig, target)
            preserved = str(target)
        else:
            os.rmdir(pre_mig)

    return {
        'state': 'migrated',
        'mutated': True,
        'files': existing_files,
        'bytes': existing_bytes,
        'preserved_originals': preserved,
        'detail': (
            f'migrated {existing_files} file(s) ({existing_bytes:,} bytes) into {limit_bytes:,}-byte '
            f'staging mount {mp}' + (f'; originals preserved at {preserved}' if preserved else '')
        ),
    }


def _rollback_switch(*, mp: pathlib.Path, img: pathlib.Path, pre_mig: pathlib.Path,
                     moved_originals: bool, created_mp: bool, promoted: bool,
                     proc_path: pathlib.Path, runner) -> bool:
    """Restore original mountpoint directory on switch failure; never delete owner files."""
    try:
        if _mountinfo_entry(mp, proc_path) is not None:
            rc, _ = runner(['systemctl', 'stop', MOUNT_UNIT])
            if rc != 0 or _mountinfo_entry(mp, proc_path) is not None:
                return False
        if created_mp and mp.is_dir() and not _dir_entries(mp):
            os.rmdir(mp)
        if moved_originals and os.path.lexists(pre_mig) and not os.path.lexists(mp):
            os.rename(pre_mig, mp)
        if promoted and os.path.lexists(img) and _mountinfo_entry(mp, proc_path) is None:
            os.unlink(img)
        return not os.path.lexists(pre_mig)
    except OSError:
        return False
