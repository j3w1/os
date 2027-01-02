"""Startup evidence shared by the Telegram relay launcher and release transaction."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile

UNIT = 'om-telegram-relay.service'
UNIT_FILE = Path('/etc/systemd/system') / UNIT
RUNTIME = Path('/run/om-telegram')
SNAPSHOT = 'startup-inputs'
_HEX_ID = re.compile(r'[0-9a-f]{32}')
_RECORD = re.compile(rb'([0-9a-f]{32}) ([1-9][0-9]{0,9}) ([0-9a-f]{64})\n')
_RECORD_LIMIT = 109

# Only files loaded in the relay process. The owner-request and result modules also
# implement admission-side operations whose lazy imports are outside this inventory.
KIT_INPUTS = (
    'bin/om-telegram-relay',
    'lib/om_telegram_relay_inputs.py',
    'lib/om_telegram_relay.py',
    'lib/om_browser_instances.py',  # browser socket routing
    'lib/om_phone_cards.py',        # phone and owner-card labels
    'lib/om_owner_requests.py',     # owner card and reply validation
    'lib/om_telegram_results.py',   # owner words, aliases, quotes and result rendering
    'lib/om_admin_store.py',        # shared record parsing and digests
    'lib/om_core.py',               # loaded by the store and shared decision/role helpers
    'lib/om_settings.py',           # loaded by om_core
    'lib/om_redact.py',             # credential-literal validation
    'lib/om_decisions.py',          # freshness of an approved ship card (card_view)
    'lib/om_roles_thin.py',         # Run identifier validation (valid_alias_selection)
    'lib/om_agents.py',             # loaded by om_roles_thin
    'lib/om_afk.py',                # AFK card and reply texts
    'lib/om_shared_fmt.py',         # loaded by om_afk
    'lib/om_neighbour_restart.py',  # second-card reboot risk sentence
    'lib/om_quota_handoff.py',      # quota-limit reply and reset parser (detect_quota_limit)
    'lib/om_orca_quota.py',         # loaded by om_quota_handoff
)


def digest(kit: Path, unit: Path) -> str:
    """Hash each logical name and its bytes. An incomplete input set has no digest."""
    aggregate = hashlib.sha256()
    paths = [(name, kit / name) for name in KIT_INPUTS] + [(UNIT, unit)]
    for name, path in paths:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            with os.fdopen(fd, 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError('not a regular file')
                content = hashlib.file_digest(stream, 'sha256').digest()
        except (OSError, ValueError) as error:
            raise ValueError('cannot read installed relay input ' + name) from error
        aggregate.update(name.encode('ascii') + b'\0' + content)
    return aggregate.hexdigest()


def write_startup(kit: Path, unit: Path, runtime: Path, invocation: str) -> None:
    """Record the bytes visible at startup for comparison with the release's start-time fence."""
    if not valid_invocation(invocation):
        raise ValueError('invalid systemd invocation ID')
    data = f'{invocation} {os.getpid()} {digest(kit, unit)}\n'.encode('ascii')
    fd, staged = tempfile.mkstemp(prefix='.' + SNAPSHOT + '-', dir=runtime)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
        os.replace(staged, runtime / SNAPSHOT)
    finally:
        Path(staged).unlink(missing_ok=True)


def valid_invocation(value: str) -> bool:
    return _HEX_ID.fullmatch(value) is not None and value != '0' * 32


def read_startup(runtime: Path, uid: int, invocation: str, pid: str) -> str | None:
    """Read one bounded receipt by descriptor, with /run as its trusted parent."""
    directory = os.open(runtime, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(directory)
        if info.st_uid != uid or info.st_mode & 0o022:
            raise ValueError('unsafe relay runtime directory')
        try:
            fd = os.open(SNAPSHOT, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                         dir_fd=directory)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != uid
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > _RECORD_LIMIT):
                raise ValueError('unsafe relay startup evidence')
            record = _RECORD.fullmatch(stream.read(_RECORD_LIMIT + 1))
        if record is None:
            raise ValueError('invalid relay startup evidence')
        if record.group(1).decode('ascii') != invocation or record.group(2).decode('ascii') != pid:
            raise ValueError('relay startup evidence belongs to another process')
        return record.group(3).decode('ascii')
    finally:
        os.close(directory)
