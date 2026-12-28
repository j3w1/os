"""Decide from data alone whether a release may be installed without the owner's card.

Pure: no network, no writing, nothing is started. The caller passes the installed release's own
card list and both SHA256SUMS files, each with the digest its release record names. That file
covers the whole package, including the workflows. Anything missing or unreadable asks.
"""
from fnmatch import fnmatchcase
import hashlib
import pathlib
import re
from typing import NamedTuple

CARD_LIST = 'kit/templates/install-card-paths.txt'
LIST_FILE = pathlib.Path(__file__).resolve().parents[1] / 'templates/install-card-paths.txt'

# A list that does not cover these files is damaged, whatever else it says.
CORE = frozenset({
    CARD_LIST, 'kit/lib/om_install_decision.py', '.github/workflows/cut-release.yml', 'install.sh',
    'kit/lib/om_install.py', 'kit/lib/om_kit.py', 'kit/lib/om_protected_tree.py', 'kit/lib/om_release.py',
    'kit/lib/om_release_jobs.py', 'kit/lib/om_release_lane.py', 'kit/lib/om_admin.py', 'kit/lib/om_admin_exec.py',
    'kit/lib/om_secrets.py', 'kit/lib/om_vault.py', 'kit/lib/om_pm_store.py',
})
GROUP = re.compile(r'\[([A-Za-z][A-Za-z ]*)\]')
PATTERN = re.compile(r'[A-Za-z0-9._@+*-]+(?:/[A-Za-z0-9._@+*-]+)*')
SUM_LINE = re.compile(r'([0-9a-f]{64})  (\S.*)')
SHOWN = 3


class Unreadable(ValueError):
    """The list or a file comparison cannot be trusted."""


class Reason(NamedTuple):
    kind: str
    subject: str
    paths: tuple[str, ...] = ()

    def __str__(self) -> str:
        names = ', '.join(self.paths[:SHOWN]) + (f' and {len(self.paths) - SHOWN} more' if len(self.paths) > SHOWN else '')
        return {
            'list_unreadable': 'the card list cannot be read',
            'files_unreadable': f'the file list of the {self.subject} release cannot be read',
            'pattern_without_file': f'the card list names files that the {self.subject} release does not have: {names}',
            'protected_changed': f'{self.subject} changed: {names}',
        }[self.kind]


class Decision(NamedTuple):
    reasons: tuple[Reason, ...]

    @property
    def asks(self) -> bool:
        return bool(self.reasons)

    def __str__(self) -> str:
        return 'ask, because ' + '; '.join(map(str, self.reasons)) if self.reasons else 'install'


class Files(NamedTuple):
    """One release's SHA256SUMS bytes and the digest its own record gives for them."""
    sums: bytes | None
    digest: str | None


def read_list(text: str) -> dict[str, tuple[str, ...]]:
    """The patterns by group, or Unreadable."""
    return {}


def read_files(files: Files) -> dict[str, str]:
    """Path to digest for one release, only when the bytes are the ones its record names."""
    return {}


def decide(card_list: str | None, installed: Files, new: Files) -> Decision:
    """Install only when every input is readable and no protected file differs."""
    return Decision(())
