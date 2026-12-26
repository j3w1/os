#!/usr/bin/env python3
"""Root's issue #220 synthetic native acceptance; never an installation command.

Run only inside the network/private-home transient unit documented in the fixture.
--self-check checks this packet's helpers without starting Hermes or any server.
Only the final counts/identities report is evidence; the synthetic scratch is private.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import time

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
SCRATCH_ROOT = Path('/home/j3w1/.cache/ce-dev/tasks/os/pes-220-hermes-unpatched')
EVIDENCE_ROOT = Path('/home/j3w1/evidence/os/pes-220-hermes-unpatched')
SYNTHETIC_ROOT = Path('/run/ce220-synthetic')
CONFIRMATION_ROOT = Path('/run/ce220-confirmation')
LEGACY_RELAY = Path('/run/ce220-legacy-relay.py')
LEGACY_RELAY_SHA256 = 'ddb1eedeec02389e094b46fe6249c1ae6dd5334c98e34e989e354a9557714198'
SCENARIOS = (
    'text', 'queue-text', 'text-edit', 'media-edit-no-turn',
    'album-photo-1', 'album-photo-2', 'album-photo-3', 'captionless-photo',
    'voice', 'document', 'location', 'busy-arrivals', 'stop-waiting', 'new-waiting',
    'planned-restart', 'killed-inflight', 'compression-edit', 'duplicate-offer',
    'reoffered-handover', 'implicit-source-held-newer', 'old-relay-queued-and-ask',
)


class Blocked(Exception):
    """A fixed scenario id, never native output or a path containing owner data."""


def require(condition, scenario='preflight'):
    if not condition:
        raise Blocked(scenario)


def plain_path(value, *, directory=True):
    path = Path(value)
    require(path.is_absolute() and '..' not in path.parts)
    for ancestor in reversed((path, *path.parents)):
        require(not ancestor.is_symlink())
    if directory:
        require(path.is_dir())
    return path


def sealed(path):
    """Validate the whole release's ownership and internal-only symlinks, without executing it."""
    path = plain_path(path)
    for current, dirs, files in os.walk(path, followlinks=False):
        for name in ['.', *dirs, *files]:
            entry = Path(current) / name
            info = entry.lstat()
            require(info.st_uid == 0)
            if stat.S_ISLNK(info.st_mode):
                require(entry.resolve(strict=True).is_relative_to(path))
            else:
                require(stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
                require(not info.st_mode & 0o022)
    return path


def preflight(args):
    require(os.geteuid() == 0)
    require(bool(re.fullmatch('[0-9a-f]{40}', args.candidate or '')))
    # No native process is started unless network isolation has already been established by Root.
    # PrivatePIDs=yes makes this direct ExecStart the namespace's init. Native
    # startup/reaper code must never enumerate the host's owner/gateway processes.
    require(os.getpid() == 1)
    require({name for _, name in socket.if_nameindex()} == {'lo'})
    require(not Path('/run/systemd/private').exists() and not Path('/run/dbus/system_bus_socket').exists())
    require(not Path('/run/ce-admin/admission.sock').exists())
    require(not Path('/home/ce-hermes/.hermes').exists())
    scratch = plain_path(args.scratch)
    require(scratch.is_relative_to(SCRATCH_ROOT) and scratch != SCRATCH_ROOT)
    require(not any(scratch.iterdir()) and not scratch.stat().st_mode & 0o077)
    # The real reader permits only root/the profile uid in its ancestor walk. Root's
    # private bind avoids a uid1000 /home ancestor without weakening that check.
    synthetic = plain_path(str(SYNTHETIC_ROOT))
    require(os.path.samefile(synthetic, scratch) and synthetic.stat().st_uid == 0)
    # The native gateway writes through one bind; the Root reader uses the same
    # store through a read-only bind, as the installed admission unit does.
    confirmation = plain_path(str(CONFIRMATION_ROOT))
    require(os.path.samefile(confirmation, scratch) and confirmation.stat().st_uid == 0)
    require(os.statvfs(confirmation).f_flag & os.ST_RDONLY)
    require(not os.statvfs(synthetic).f_flag & os.ST_RDONLY)
    output = plain_path(args.output, directory=False)
    require(output.parent.is_dir() and output.is_relative_to(EVIDENCE_ROOT) and not output.exists())
    release, legacy = sealed(args.release), sealed(args.legacy_release)
    require(release != legacy and not scratch.is_relative_to(release) and not scratch.is_relative_to(legacy))
    # Do not import CE from a mutable checkout in Root's unit. Use its existing
    # object-verified protected-copy record and verify the candidate's manifest.
    sealed(ROOT)
    sys.path.insert(0, str(ROOT / 'kit/lib'))
    import ce_kit
    source = ce_kit.protected_identity(ROOT)
    require(source is not None and source['commit'] == args.candidate
            and source.get('state') in ('copied', 'verified'))
    verified = subprocess.run([sys.executable, '-B', '-I', str(ROOT / 'tools/verify-release.py')],
        cwd='/', env={'PATH': '/nonexistent', 'LANG': 'C.UTF-8'}, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
    require(verified.returncode == 0)
    plain_path(str(LEGACY_RELAY), directory=False)
    info = LEGACY_RELAY.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022)
    require(hashlib.sha256(LEGACY_RELAY.read_bytes()).hexdigest() == LEGACY_RELAY_SHA256)
    import ce_hermes_update as update
    import ce_hermes_paths as paths
    data = update.pristine(release)
    old = update.marker(legacy)
    require(data['build'] == paths.BUILD and old['build'] < data['build'])
    require('ce_patch' in old or (legacy / 'src/.ce-patches.json').is_file())
    reviewed_pin = paths.pin_of(json.loads((ROOT / 'kit/templates/toolchain.json').read_text()))
    require(reviewed_pin is not None and data['pin'] == reviewed_pin and data['pin'] == old['pin'])
    stamp = json.loads((release / 'src/install-stamp.json').read_text())
    require(stamp.get('dirty') is False and stamp.get('commit') == data['pin']['commit'])
    identity = {'candidate': args.candidate, 'tree': source['source_tree'],
                'native_commit': data['pin']['commit'], 'native_build': data['build'],
                'legacy_build': old['build'], 'legacy_ce_commit': '884207769a130ff4960eb312908277d7afdb3d1b'}
    return release, legacy, synthetic, output, identity


def save_report(path, report):
    """No overwrite, no raw exception/log/request serialization."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(report, stream, sort_keys=True, separators=(',', ':'))
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())


def fixture_module():
    spec = importlib.util.spec_from_file_location('ce_pristine_fixture', ROOT / 'tests/hermes_pristine_fixture.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('release', 'legacy-release', 'scratch', 'output', 'candidate'):
        parser.add_argument('--' + name)
    parser.add_argument('--self-check', action='store_true')
    parser.add_argument('--list-scenarios', action='store_true')
    args = parser.parse_args()
    if args.list_scenarios:
        print(json.dumps({'scenarios': SCENARIOS, 'count': len(SCENARIOS)}))
        return 0
    if args.self_check:
        fixture_module().self_check(SCENARIOS)
        print(json.dumps({'scenario': 'packet-self-check', 'checks': 12, 'verdict': 'PASS', 'native_runs': 0}))
        return 0
    if any(getattr(args, name) is None for name in ('release', 'legacy_release', 'scratch', 'output', 'candidate')):
        parser.error('--release, --legacy-release, --scratch, --output and --candidate are required')
    began = time.monotonic()
    output = None
    report = {'verdict': 'BLOCKED', 'native_runs': 0, 'scenarios': []}
    try:
        release, legacy, scratch, output, identity = preflight(args)
        report.update(identity)
        # HTTP/library thread diagnostics can contain request paths. Only the validated report leaves the unit.
        with open(os.devnull, 'w') as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            report['scenarios'] = fixture_module().run(ROOT, release, legacy, scratch, SCENARIOS)
        report['native_runs'] = 1
        report['verdict'] = 'PASS' if all(row['verdict'] == 'PASS' for row in report['scenarios']) else 'FAIL'
    except Exception:
        # Native libraries can put payloads and credentials in exceptions; never print them here.
        report['scenarios'] = [{'scenario': name, 'verdict': 'BLOCKED', 'elapsed_s': 0,
                                'counts': {}} for name in SCENARIOS]
    report['elapsed_s'] = round(time.monotonic() - began, 3)
    if output is not None:
        try:
            save_report(output, report)
        except OSError:
            report.update(verdict='FAIL', evidence_write_failures=1)
    print(json.dumps(report, sort_keys=True, separators=(',', ':')))
    return 0 if report['verdict'] == 'PASS' else 1


if __name__ == '__main__':
    sys.exit(main())
