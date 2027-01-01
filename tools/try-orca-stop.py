#!/usr/bin/env python3
"""Try OS's Orca stop against real systemd with a stand-in service (#212). GitHub runners only.

The stand-in is called orca-serve.service, because stop() names that unit. It takes its stop settings from
kit/templates/orca-serve.service, with a short time limit. It is never a real Orca: this refuses to run outside
a GitHub runner, or where such a unit already exists.

Real: systemd, systemctl and the first stop of an update in om_orca_update, with its command check, state reads,
reset, final proof and refusal of a forced end.
Replaced: the sealed Orca window around the stop, and the place of the profile database.
"""
from __future__ import annotations

import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
UNIT = 'orca-serve.service'
UNIT_FILE = pathlib.Path('/etc/systemd/system') / UNIT
LIMIT_S = 5
SETTINGS = ('Type', 'OOMPolicy', 'Restart', 'RestartPreventExitStatus', 'SuccessExitStatus', 'RestartSec', 'KillMode')
#: A change to one of these runs the trial.
PATHS = frozenset({
    'kit/lib/om_orca.py', 'kit/lib/om_orca_maintenance.py', 'kit/lib/om_orca_proc.py', 'kit/lib/om_orca_update.py',
    'kit/lib/om_orca_window.py', 'kit/templates/orca-serve.service', 'tools/try-orca-stop.py',
    '.github/workflows/pr.yml'})
SERVER = '''import pathlib, signal, subprocess, sys, time
mode, folder = sys.argv[1], pathlib.Path(sys.argv[2])
if mode == 'hangs':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
database = open(folder / 'profile-state.db', 'a')
agent = subprocess.Popen(['sleep', '600'], start_new_session=True)
(folder / 'agent').write_text(str(agent.pid))
while True:
    time.sleep(1)
'''


def needed(paths) -> bool:
    """Skip the trial only for a known, nonempty change outside the files that stop Orca."""
    return not paths or bool(PATHS & set(paths))


def unit_text(template: str, mode: str, folder: pathlib.Path) -> str:
    kept = [line for line in template.splitlines() if line.partition('=')[0] in SETTINGS]
    missing = set(SETTINGS) - {line.partition('=')[0] for line in kept}
    if missing:
        raise SystemExit('The Orca service template lost: ' + ', '.join(sorted(missing)))
    return '\n'.join(['[Service]', *kept, f'TimeoutStopSec={LIMIT_S}',
                      f'ExecStart={sys.executable} {folder}/server.py {mode} {folder}', ''])


def systemctl(*words) -> subprocess.CompletedProcess:
    return subprocess.run(['systemctl', *words], capture_output=True, text=True, timeout=60)


def facts() -> dict:
    out = systemctl('show', UNIT, '-pActiveState', '-pSubState', '-pResult', '-pMainPID').stdout
    return dict(line.split('=', 1) for line in out.splitlines() if '=' in line)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def trial(mode: str, folder: pathlib.Path) -> dict:
    sys.path.insert(0, str(ROOT / 'kit/lib'))
    from unittest.mock import patch
    import om_orca_proc
    import om_orca_update as update
    import om_orca_window

    folder.mkdir()
    (folder / 'server.py').write_text(SERVER)
    UNIT_FILE.write_text(unit_text((ROOT / 'kit/templates/orca-serve.service').read_text(), mode, folder))
    systemctl('daemon-reload')
    systemctl('start', UNIT)
    for _ in range(50):
        if (folder / 'agent').exists() and (folder / 'agent').read_text():
            break
        time.sleep(0.1)
    agent = int((folder / 'agent').read_text())
    seen = {'before': facts()}

    def unit(action, *, runner, timeout, **_kwargs):
        started = time.monotonic()
        try:
            runner(['systemctl', action, UNIT], timeout=timeout)
            seen['stop_command'] = 'accepted'
        except ValueError as error:
            seen['stop_command'] = 'refused: ' + str(error)
            raise
        finally:
            seen['seconds'] = round(time.monotonic() - started, 1)
            seen['after_stop_command'] = facts()
        return {'changed': True, 'window': None}

    try:
        with (patch.object(om_orca_window, 'unit', unit),
              patch.object(om_orca_proc, 'profile_database_paths', lambda: [folder / 'profile-state.db'])):
            token = update._STOP_ATTEMPT.set({'first': True})       # as an update marks its first stop
            try:
                try:
                    update.stop()
                    seen['stop'] = 'accepted'
                except ValueError as error:
                    seen['stop'] = 'refused: ' + str(error)
                first = dict(seen)
                update.stop()                                       # the stop on the way back
                seen.update(first, way_back='accepted')
            finally:
                update._STOP_ATTEMPT.reset(token)
    except ValueError as error:
        seen['way_back'] = 'refused: ' + str(error)
    seen.update(after=facts(), agent_alive=alive(agent))
    if seen['agent_alive']:
        os.kill(agent, signal.SIGKILL)
    systemctl('kill', '--signal=KILL', UNIT)
    systemctl('reset-failed', UNIT)
    return seen


def problems(results: dict) -> list[str]:
    """What differs from the facts OS relies on. A forced end must refuse the update (#212)."""
    ended = {'stops': ('inactive', 'success'), 'hangs': ('failed', 'timeout')}
    found = []
    for mode, expected in ended.items():
        seen = results[mode]
        after = seen.get('after_stop_command', {})
        if seen['before'].get('ActiveState') != 'active':
            found.append(mode + ': the stand-in never ran')
        if (after.get('ActiveState'), after.get('Result')) != expected:
            found.append(mode + ': systemd ended it as ' + str(after))
        if not seen['agent_alive']:
            found.append(mode + ': the agent did not survive')
    if results['stops']['stop'] != 'accepted':
        found.append('stops: a clean stop was refused')
    if 'did not stop in time' not in results['hangs']['stop']:
        found.append('hangs: an update would go on after a forced end')
    found += [mode + ': the way back was refused' for mode in ended if results[mode]['way_back'] != 'accepted']
    return found


def main() -> int:
    if os.environ.get('GITHUB_ACTIONS') != 'true' or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted':
        raise SystemExit('Only a GitHub runner may try this; it would stop a real Orca elsewhere.')
    if os.geteuid() != 0:
        raise SystemExit('Run this as root.')
    if systemctl('cat', UNIT).returncode == 0 or pathlib.Path('/opt/orca').exists():
        raise SystemExit('This machine already has an Orca service. Nothing was changed.')
    results = {}
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            for mode in ('stops', 'hangs'):
                results[mode] = trial(mode, pathlib.Path(directory) / mode)
                for key, value in results[mode].items():
                    print(f'{mode}: {key}: {value}', flush=True)
    finally:
        UNIT_FILE.unlink(missing_ok=True)
        systemctl('daemon-reload')
    found = problems(results)
    for problem in found:
        print('FAIL ' + problem)
    return 1 if found else 0


if __name__ == '__main__':
    raise SystemExit(main())
