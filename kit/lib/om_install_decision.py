"""Decide from data alone whether a release may be installed without the owner's card.

Pure: no network, no writing, nothing is started. The caller passes the installed release's own
card list and both SHA256SUMS files, each with the digest its release record names. That file
covers the whole package, including the workflows. Anything missing or unreadable asks.

Passed deep reviews can stand in for the card, file by file. They must lead from the installed
content to the new content without a gap: the same final content alone does not show that every
change on the way was reviewed. The review records are ordinary files of the owner's account, so
this protects against mistakes and not against an agent that writes a false record.
"""
from fnmatch import fnmatchcase
import hashlib
import pathlib
import re
from typing import NamedTuple

CARD_LIST = 'kit/install-card-paths.txt'
LIST_FILE = pathlib.Path(__file__).resolve().parents[1] / 'install-card-paths.txt'

# A list that does not cover these files is damaged, whatever else it says.
CORE = frozenset({
    CARD_LIST, 'kit/lib/om_install_decision.py', '.github/workflows/cut-release.yml', 'install.sh',
    'kit/lib/om_install.py', 'kit/lib/om_kit.py', 'kit/lib/om_protected_tree.py', 'kit/lib/om_release.py',
    'kit/lib/om_release_jobs.py', 'kit/lib/om_release_lane.py', 'kit/lib/om_admin.py', 'kit/lib/om_admin_exec.py',
    'kit/lib/om_secrets.py', 'kit/lib/om_vault.py', 'kit/lib/om_pm_store.py', 'tools/build-release.py',
})
GROUP = re.compile(r'\[([A-Za-z][A-Za-z ]*)\]')
PATTERN = re.compile(r'[A-Za-z0-9._@+*-]+(?:/[A-Za-z0-9._@+*-]+)*')
DIGEST = re.compile(r'[0-9a-f]{64}')
SUM_LINE = re.compile(r'([0-9a-f]{64})  (\S.*)')
PATH_PART = re.compile(r'[A-Za-z0-9._@+-][A-Za-z0-9._@+ -]{0,254}')   # the names om_protected_tree unpacks
IDENTITY = ('VERSION', 'RELEASE.json')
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
            'list_differs': 'the card list is not the one of the installed release',
            'files_unreadable': f'the file list of the {self.subject} release cannot be read',
            'pattern_without_file': f'the card list names files that the {self.subject} release does not have: {names}',
            'protected_changed': f'{self.subject} changed: {names}',
        }[self.kind]


class Review(NamedTuple):
    """One review as its record gives it. A step is the SHA-256 before and after; None is no file."""
    ident: str
    role: str
    profile: str
    verdict: str
    finished: bool
    open_required: int
    steps: dict[str, tuple[str | None, str | None]]


class Row(NamedTuple):
    path: str
    group: str
    reviews: tuple[str, ...]

    @property
    def covered(self) -> bool:
        return bool(self.reviews)


class Decision(NamedTuple):
    reasons: tuple[Reason, ...]
    rows: tuple[Row, ...] = ()

    @property
    def asks(self) -> bool:
        return bool(self.reasons)

    def __str__(self) -> str:
        return 'ask, because ' + '; '.join(map(str, self.reasons)) if self.reasons else 'install'

    def table(self) -> str:
        """Every changed file of the card list, for the release check."""
        rows = [f"| {row.path} | {row.group} | {', '.join(row.reviews) or 'none'} | {'yes' if row.covered else 'no'} |"
                for row in self.rows]
        return '\n'.join(['| File | Group | Review | Covered |', '|---|---|---|---|', *rows]) if rows else ''


class Files(NamedTuple):
    """One release's SHA256SUMS bytes and the digest its own record gives for them."""
    sums: bytes | None
    digest: str | None


def read_list(text: str) -> dict[str, tuple[str, ...]]:
    """The patterns by group, or Unreadable."""
    if not isinstance(text, str):
        raise Unreadable('not text')
    groups: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        if not line or line.startswith('#'):
            continue
        if head := GROUP.fullmatch(line):
            if head[1] in groups:
                raise Unreadable('group named twice')
            current = groups[head[1]] = []
        elif current is None or not PATTERN.fullmatch(line) or not {'.', '..'}.isdisjoint(line.split('/')):
            raise Unreadable('invalid line')
        else:
            current.append(line)
    patterns = [pattern for found in groups.values() for pattern in found]
    if not all(groups.values()) or len(patterns) != len(set(patterns)):
        raise Unreadable('empty group or repeated pattern')
    if any(not any(fnmatchcase(path, pattern) for pattern in patterns) for path in CORE):
        raise Unreadable('the fixed core is not covered')
    return {name: tuple(found) for name, found in groups.items()}


def read_files(files: Files) -> dict[str, str]:
    """Path to digest for one release, only when the bytes are the ones its record names."""
    if (not isinstance(files, Files) or not isinstance(files.sums, bytes) or not isinstance(files.digest, str)
            or hashlib.sha256(files.sums).hexdigest() != files.digest):
        raise Unreadable('missing or different SHA256SUMS')
    found: dict[str, str] = {}
    for line in files.sums.decode('utf-8').splitlines():
        entry = SUM_LINE.fullmatch(line)
        if not entry or entry[2] in found or any(
                not PATH_PART.fullmatch(part) or part in ('.', '..', '.git') for part in entry[2].split('/')):
            raise Unreadable('invalid SHA256SUMS line')
        found[entry[2]] = entry[1]
    if any(name not in found for name in IDENTITY):
        raise Unreadable('missing version or release identity')
    return found


def _counts(review) -> bool:
    return (isinstance(review, Review) and isinstance(review.ident, str) and bool(review.ident)
            and review.role == 'review' and review.profile == 'review-deep' and review.verdict == 'pass'
            and review.finished is True and type(review.open_required) is int and review.open_required == 0
            and isinstance(review.steps, dict))


def _way(path: str, before: str | None, after: str | None, reviews) -> tuple[str, ...]:
    """The reviews that lead from the installed to the new content, or nothing."""
    steps = [(review.ident, review.steps[path]) for review in reviews if path in review.steps]
    steps = [(ident, step) for ident, step in steps if isinstance(step, tuple) and len(step) == 2
             and all(digest is None or isinstance(digest, str) and DIGEST.fullmatch(digest) for digest in step)]
    ways: dict[str | None, tuple[str, ...]] = {before: ()}
    waiting = [before]
    for content in waiting:
        for ident, (start, end) in steps:
            if start == content and end not in ways:
                ways[end] = (*ways[content], ident)
                waiting.append(end)
    return ways.get(after, ())


def decide(card_list: str | None, installed: Files, new: Files, reviews=None) -> Decision:
    """Install only when every input is readable and every protected change is covered.

    Without `reviews`, or when their records cannot be read (None), every protected change asks."""
    reasons, releases = [], {}
    try:
        groups = read_list(card_list)
    except ValueError:
        reasons.append(Reason('list_unreadable', ''))
    for name, files in (('installed', installed), ('new', new)):
        try:
            releases[name] = read_files(files)
        except ValueError:
            reasons.append(Reason('files_unreadable', name))
    if reasons:
        return Decision(tuple(reasons))

    # A lost line leaves a readable list, so the list must be the very one that was installed.
    if hashlib.sha256(card_list.encode('utf-8')).hexdigest() != releases['installed'].get(CARD_LIST):
        return Decision((Reason('list_differs', ''),))

    # A renamed file leaves its pattern without a file, so an old list never passes over it.
    for name, paths in releases.items():
        empty = tuple(pattern for patterns in groups.values() for pattern in patterns
                      if not any(fnmatchcase(path, pattern) for path in paths))
        if empty:
            reasons.append(Reason('pattern_without_file', name, empty))
    old, target = releases['installed'], releases['new']
    changed = sorted(path for path in old.keys() | target.keys() if old.get(path) != target.get(path))
    counted = [review for review in (reviews if isinstance(reviews, (list, tuple)) else ()) if _counts(review)]
    rows = tuple(Row(path, group, _way(path, old.get(path), target.get(path), counted))
                 for group, patterns in groups.items() for path in changed
                 if any(fnmatchcase(path, pattern) for pattern in patterns))
    for group in groups:
        if missing := tuple(row.path for row in rows if row.group == group and not row.covered):
            reasons.append(Reason('protected_changed', group, missing))
    return Decision(tuple(reasons), rows)
