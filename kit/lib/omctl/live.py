"""What actually exists on this machine, for help and completion.

Deliberately lazy and deliberately forgiving. These values are read when a
command line is already wrong, or when the shell asks for a completion, so a
registry that cannot be read, a systemd bus that refuses, or a directory that is
not there must degrade to "no suggestions" rather than turn a helpful message
into a traceback. Every lookup returns a tuple and never raises.

Nothing here is authorisation. The domain code re-validates whatever the user
picked; a name appearing in a suggestion list means only that it was visible.
"""
from __future__ import annotations


_CACHE: dict = {}
KEYS = ('projects', 'worktrees', 'agent_units', 'previews')


def _projects() -> tuple:
    from om_core import config
    return tuple(config()['repos'])


def _worktrees() -> tuple:
    from om_core import WORKTREES
    root = WORKTREES
    out = []
    for repo in sorted(p for p in root.iterdir() if p.is_dir()):
        # A dot-directory (Orca's .orca-worktree-trash) is somebody's bookkeeping, not a task.
        out += [t.name for t in sorted(repo.iterdir()) if t.is_dir() and not t.name.startswith('.')]
    return tuple(dict.fromkeys(out))


def _agent_units() -> tuple:
    from om_core import list_agent_units
    rc, _, units = list_agent_units()
    return () if rc else tuple(units)


def _previews() -> tuple:
    from om_core import LOCAL_REG
    return tuple(sorted(p.stem for p in LOCAL_REG.glob('*.json')))


_LOOKUPS = {'projects': _projects, 'worktrees': _worktrees,
            'agent_units': _agent_units, 'previews': _previews}


def values(key: str) -> tuple:
    """Live values for a registry ``ArgSpec.live`` key. Never raises, never empty-fails."""
    if not key:
        return ()
    if key in _CACHE:
        return _CACHE[key]
    fn = _LOOKUPS.get(key)
    if fn is None:
        return ()
    try:
        result = tuple(fn())
    except Exception:      # a refusal, a missing path, an unreadable registry
        result = ()
    _CACHE[key] = result
    return result


def suggest(word: str, options, limit: int = 3) -> tuple:
    """Deterministic near-matches. difflib, never a model."""
    import difflib
    if not word or not options:
        return ()
    return tuple(difflib.get_close_matches(word, list(options), n=limit, cutoff=0.6))

