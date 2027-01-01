"""The operations journal: one JSON line per operation in ~/.local/state/om-browser/journal.jsonl,
bounded (two files of at most LIMIT bytes). Nonsecret by construction: it records who (principal,
session), what (tool or operation), where (the page origin when the call names one), the epoch and
the outcome, never arguments, typed text, codes or page content.

An outcome is ok, refused:<code>, failed:<reason> or unknown: an input call whose result was lost
(the engine restarted or the call timed out). After unknown, the session must observe the page
before it acts again; it never assumes the action did or did not happen.
"""
from __future__ import annotations

import json
import os
import pathlib
import time
import urllib.parse

from .control import iso

LIMIT = 512 * 1024
FIELDS = ('principal', 'session', 'tool', 'op', 'origin', 'outcome', 'epoch', 'request_id', 'kind', 'detail')


def origin_of(url) -> str | None:
    """scheme://host[:port] of a URL argument, or None. Paths and queries can carry tokens; they are dropped."""
    if not isinstance(url, str):
        return None
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return None
    try:
        port = parts.port
    except ValueError:          # a port out of range
        return None
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        return None
    return parts.scheme + '://' + parts.hostname + (':' + str(port) if port else '')


class Journal:
    def __init__(self, path: pathlib.Path, wall=time.time, limit: int = LIMIT):
        self.path, self.wall, self.limit = pathlib.Path(path), wall, limit

    def __call__(self, **record):
        entry = {'at': iso(self.wall())}
        for key in FIELDS:
            value = record.get(key)
            if value is not None:
                entry[key] = value if isinstance(value, (int, bool)) else str(value)[:200]
        line = (json.dumps(entry) + '\n').encode()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                if self.path.stat().st_size + len(line) > self.limit:
                    os.replace(self.path, self.path.with_name(self.path.stem + '.1.jsonl'))
            except FileNotFoundError:
                pass
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)
        except OSError:
            pass                    # the journal never stops an operation

    def tail(self, n: int = 50) -> list:
        try:
            lines = self.path.read_text().splitlines()[-n:]
        except OSError:
            return []
        out = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out
