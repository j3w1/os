"""Canonical agent/provider registry and alias normalization for OS (FR-1)."""

AGENTS = ('claude', 'codex', 'antigravity')
DISPLAY_AGENTS = ('claude', 'codex', 'antigravity', 'hermes')
ALIASES = {'agy': 'antigravity'}
LIVE_ROUTE_SOURCES = {
    'codex': 'codex-current-footer',
    'claude': 'claude-current-statusLine',
    'antigravity': 'antigravity-current-footer',
}
AGENT_LABELS = {
    'claude': 'Claude',
    'codex': 'OpenAI Codex',
    'antigravity': 'Antigravity',
    'hermes': 'OM Hermes',
}


def normalize(value):
    """Return the canonical lowercase agent ID (mapping 'agy' -> 'antigravity'), or '' if not a string."""
    if not isinstance(value, str):
        return ''
    key = value.strip().lower()
    return ALIASES.get(key, key)


def is_agent(value):
    """Return True when value normalizes to one of the active provider AGENTS."""
    return normalize(value) in AGENTS


def is_display_agent(value):
    """Return True when value normalizes to an agent displayable on /om (including Hermes)."""
    return normalize(value) in DISPLAY_AGENTS


def codex_vendor_binaries(script):
    """Codex native binaries for the npm launcher `.../@openai/codex/bin/codex.js`.

    npm installs the platform package either beside the launcher package
    (@openai/codex-linux-*) or nested inside it (@openai/codex/node_modules/@openai/codex-linux-*),
    depending on how it hoists. Callers require exactly one result.
    """
    import pathlib
    script = pathlib.Path(script)
    pattern = 'codex-linux-*/vendor/*/bin/codex'
    return [*script.parents[2].glob(pattern), *(script.parents[1] / 'node_modules/@openai').glob(pattern)]
