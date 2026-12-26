"""One result type, so text and JSON can never drift apart.

Every omctl command returns a ``Result``. The human rendering and the
``--json`` envelope are two views of that one object, so the text and the JSON
cannot describe different things.

Exit codes are graded, because a check that could not run is not a check that
failed, and the console depends on telling those apart:

    0  ok
    1  warn or partial: something is drifted, stale, or NOT_TESTED
    2  fail: a check failed, an operation errored, or the command was misused
    3  refused: a precondition stopped the command before it inspected or
       changed anything (wrong host, wrong user, restricted context, a
       confirmation that cannot be asked for on a pipe)

``Refused`` and ``Usage`` subclass ``ValueError``: every ``except ValueError`` in
the kit handles them, and a caller that wants the distinction opts in.
"""
from __future__ import annotations

import dataclasses
import json
import pathlib
import socket
import time
from typing import Any

SCHEMA_VERSION = 1

OK, WARN, FAIL, REFUSED = 'ok', 'warn', 'fail', 'refused'
EXIT = {OK: 0, WARN: 1, FAIL: 2, REFUSED: 3}

class Refused(ValueError):
    """A precondition stopped the command. Nothing was inspected or changed."""


class Usage(ValueError):
    """The command line was wrong, and we can say something useful about it.

    Carries the already-formatted guidance so the CLI prints one thing rather
    than argparse's line plus ours.
    """

    def __init__(self, message: str, guidance: str = ''):
        super().__init__(message)
        self.guidance = guidance


@dataclasses.dataclass(frozen=True)
class Invocation:
    """Execution context supplied to a command handler."""
    role: str = 'dev'


@dataclasses.dataclass
class Result:
    """What a handler returns. ``data`` is the payload shape that already exists.

    Handlers must not invent a new JSON shape for a command that has one: the
    envelope wraps the command's payload verbatim under ``data``.
    """
    status: str = OK
    data: Any = None
    rows: tuple = ()          # (level, name, detail) triples, rendered as text
    text: str | None = None   # explicit human output, when rows do not fit
    note: str = ''

    def exit_code(self) -> int:
        return EXIT.get(self.status, 2)


def kit_version() -> str:
    """The release this code belongs to, whichever tree it is running from.

    A checkout answers from the repository's VERSION (parents[3] of this file is
    the repository root). The installed layout is one level shallower, so the
    installed tree answers from its own release record, release.json, which the
    release transaction writes beside the source. Anything else is 'unknown'.
    """
    try:
        version = (pathlib.Path(__file__).resolve().parents[3] / 'VERSION').read_text().strip()
        if version:
            return version
    except OSError:
        pass
    installed = pathlib.Path(__file__).resolve().parents[2]
    try:
        record = json.loads((installed / 'release.json').read_text())
        version = record.get('version')
        if isinstance(version, str) and version.strip():
            return version.strip()
    except (OSError, ValueError, AttributeError):
        pass
    return 'unknown'


def envelope(result: Result, command: str) -> dict:
    """The versioned wrapper. ``data`` is the command payload, untouched."""
    return {
        'schema_version': SCHEMA_VERSION,
        'command': command,
        'kit_version': kit_version(),
        'host': socket.gethostname().split('.')[0],
        'generated_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'status': result.status,
        'exit_code': result.exit_code(),
        'data': result.data,
    }


def dumps(payload) -> str:
    """JSON output is scrubbed. It goes to a pipe, a report, a paste."""
    from ce_redact import scrub_json
    return json.dumps(scrub_json(payload), indent=2)
