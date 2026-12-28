"""Host-level facts and limits: the /home data disk, and the shared workload slice.

The disk and resource implementations are functions so the command registry can
call them directly without importing a module-level executable.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import pwd
import shutil
import stat

from om_core import DEV_HOST, HOME, VAR, boot_id, capture, meminfo_kib, require_host, run, take_apply, validated_home
import om_settings
from omctl.style import echo
from om_manage import confirm, managed_write
from om_policy import slice_text

ROLLBACK = pathlib.Path('/root/home-before-data-disk')
BOOT_MARKER = VAR / 'home-migration-boot'
SLICE = '/etc/systemd/system/om-workloads.slice'


# ---------- /home ----------

def home_verified() -> tuple:
    """(ok, detail) for the dedicated /home data disk."""
    rc, out = capture(['findmnt', '-n', '-o', 'SOURCE,FSTYPE', '--mountpoint', '/home'])
    ok = rc == 0 and out.endswith('ext4') and shutil.disk_usage('/home').total > 600_000_000_000
    return ok, out


def _configured_home_and_user() -> tuple[pathlib.Path, str]:
    """Return validated (home, linux_user) from settings at call time, or raise ValueError."""
    snap = om_settings.core_snapshot()
    raw_home = snap.get('home') if isinstance(snap, dict) else None
    if not isinstance(raw_home, str) or not raw_home:
        raise ValueError(f'Configured home is missing in settings; inspect {ROLLBACK} manually.')
    raw_user = snap.get('linux_user') if isinstance(snap, dict) else None
    if not isinstance(raw_user, str) or not raw_user:
        raise ValueError(f'Configured linux_user is missing in settings; inspect {ROLLBACK} manually.')
    return validated_home(raw_home), raw_user


def _rollback_authorized_keys(home=None) -> tuple[pathlib.Path, pathlib.Path]:
    h = _configured_home_and_user()[0] if home is None else validated_home(home)
    try:
        rel = h.relative_to('/home')
    except ValueError:
        raise ValueError(
            f'Configured home {h} is not under /home; {ROLLBACK} stays because the finalizer only retires backups from a /home data-disk move.'
        ) from None
    if rel == pathlib.Path('.'):
        raise ValueError(
            f'Configured home {h} is not under /home; {ROLLBACK} stays because the finalizer only retires backups from a /home data-disk move.'
        )
    return ROLLBACK / rel / '.ssh/authorized_keys', h / '.ssh/authorized_keys'


def home_finalize(apply: bool = False) -> int:
    """Retire the migration rollback copy, and only that.

    Four independent facts must hold first: /home is the verified data disk, the
    rollback path is a real directory, a marker proves a *different* boot from the
    one that recorded it, and the SSH authorized_keys in the copy are byte-identical
    to the live ones. Anything less and the rollback data stays.
    """
    ok, _ = home_verified()
    if not ok:
        raise ValueError('/home is not verified. Keep rollback data.')
    if not ROLLBACK.exists():
        echo('No rollback copy remains. Nothing changed.')
        return 0
    if ROLLBACK.is_symlink() or not ROLLBACK.is_dir():
        raise ValueError('Unexpected rollback path type.')
    if not BOOT_MARKER.exists() or BOOT_MARKER.read_text().strip() == boot_id():
        raise ValueError('Reboot and prove fresh SSH access first; no recorded post-reboot boundary.')
    live_home, owner_user = _configured_home_and_user()
    try:
        st = os.lstat(live_home)
    except OSError:
        raise ValueError(f'Configured home {live_home} is missing or unreadable; keep rollback data.') from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError(f'Configured home {live_home} must be a real directory, not a symlink; keep rollback data.')
    try:
        owner_uid = pwd.getpwnam(owner_user).pw_uid
    except KeyError:
        raise ValueError(f'Configured owner {owner_user!r} does not exist; keep rollback data.') from None
    if st.st_uid != owner_uid:
        raise ValueError(f'Configured home {live_home} is not owned by {owner_user}; keep rollback data.')
    before, after = _rollback_authorized_keys(live_home)
    if not before.exists() or not after.exists() or before.read_bytes() != after.read_bytes():
        raise ValueError('SSH key copies differ; inspect before deleting rollback data.')
    echo('PLAN: remove only /root/home-before-data-disk; keep the mounted /home.')
    if apply:
        confirm('Confirm post-reboot key login succeeded from your registered workstation.', 'FINALIZE-HOME')
        shutil.rmtree(ROLLBACK)
        BOOT_MARKER.unlink()
        echo('Migration rollback copy removed.')
    return 0


def home_main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='omctl host disk',
                                 description='Inspect /home; retire only a verified, '
                                             'post-reboot migration rollback copy.')
    ap.add_argument('action', choices=['status', 'finalize'])
    argv, applied = take_apply(argv)
    a = ap.parse_args(argv)
    a.apply = applied
    require_host(DEV_HOST, root=a.action == 'finalize')
    ok, out = home_verified()
    echo(('PASS' if ok else 'FAIL') + ' /home: ' + out)
    if a.action == 'status':
        return 0 if ok else 2
    return home_finalize(a.apply)


# ---------- workload slice ----------

def resources_status() -> tuple:
    rc, out = capture(['systemctl', 'show', 'om-workloads.slice', '-p', 'MemoryCurrent',
                       '-p', 'MemoryHigh', '-p', 'MemoryMax', '-p', 'CPUQuotaPerSecUSec',
                       '-p', 'ControlGroup'])
    return rc, out


def visible_memory_gib() -> float:
    return meminfo_kib() / 1024 ** 2


def resources_main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='omctl host limits',
                                 description='Report aggregate workload limits; explicitly '
                                             'adjust after a VM RAM change.')
    ap.add_argument('action', choices=['status', 'configure'])
    argv, applied = take_apply(argv)
    a = ap.parse_args(argv)
    a.apply = applied
    require_host(DEV_HOST, root=a.apply)
    rc, out = resources_status()
    echo(out)
    if a.action == 'configure':
        text = slice_text(visible_memory_gib())
        echo('PROPOSED:')
        echo(text)
        if a.apply:
            confirm('Drain workloads before changing their shared limits. '
                    'No per-agent CPU cap is introduced.', 'APPLY-LIMITS')
            managed_write(SLICE, text)
            run(['systemctl', 'daemon-reload'])
    return rc
