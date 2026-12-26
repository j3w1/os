"""Host-level facts and limits: the /home data disk, and the shared workload slice.

The disk and resource implementations are functions so the command registry can
call them directly without importing a module-level executable.
"""
from __future__ import annotations

import argparse
import pathlib
import shutil

from ce_core import DEV_HOST, VAR, boot_id, capture, meminfo_kib, require_host, run, take_apply
from ce_dev.style import echo
from ce_manage import confirm, managed_write
from ce_policy import slice_text

ROLLBACK = pathlib.Path('/root/home-before-data-disk')
BOOT_MARKER = VAR / 'home-migration-boot'
SLICE = '/etc/systemd/system/ce-workloads.slice'


# ---------- /home ----------

def home_verified() -> tuple:
    """(ok, detail) for the dedicated /home data disk."""
    rc, out = capture(['findmnt', '-n', '-o', 'SOURCE,FSTYPE', '--mountpoint', '/home'])
    ok = rc == 0 and out.endswith('ext4') and shutil.disk_usage('/home').total > 600_000_000_000
    return ok, out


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
    before = ROLLBACK / 'j3w1/.ssh/authorized_keys'
    after = pathlib.Path('/home/j3w1/.ssh/authorized_keys')
    if not before.exists() or before.read_bytes() != after.read_bytes():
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
    rc, out = capture(['systemctl', 'show', 'ce-workloads.slice', '-p', 'MemoryCurrent',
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
