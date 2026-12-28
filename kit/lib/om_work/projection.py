"""Unified pre-warmed /om Workboard projector (FB-13, FB-19, FB-9).

Writer (`publish()`):
  - Driven by the oneshot `om-projection.service` via `om-projection.timer` (120s) and
    `om-projection.path` (`PathExists=` on `/run/om-admin/om/wake.pending` and
    `/run/om-admin/om-refresh/refresh.req`).
    Live Orca WAL tailing and resident input watching run in the lightweight resident
    `om-comms.service` (`om_work/live_feed.py`, Nice=15, MemoryMax=64M) so snapshot subprocesses
    never run under a 64M cap and the hot publisher never opens Orca's SQLite database.
  - First computes a bounded local `input_fingerprint()` (file stats, semantic roster generation,
    observed quota tokens, and slow-inputs cache). When inputs are complete, unchanged, and the published
    snapshot is still fresh, skips rebuild completely (0 subprocesses).
  - Reads expensive `gh` and `sleeping_work_summary()` (FF-4) results from the separate slow-inputs
    cache (`om_work/slow_inputs.py`, refreshed independently) on the hot path, with a 10-minute in-writer
    fallback for standalone callers.
  - Publishes one versioned JSON atomically to `/run/om-admin/om/om.json` (`root:j3w1 0750/0640`).
  - Carries explicit `agent`, `model`, `effort`, and `pool` fields on every agent row (FB-19),
    effort-preserving `model_chip()` and normalized Orca quota.

Reader (`read_published()`):
  - Called directly by `om_browser_ui/server.py` for `/api/om*` reads (zero socket hop, zero Popen,
    zero root Python spawn) with `ETag` / `304 Not Modified` support and live staleness computation.
"""
from __future__ import annotations

from copy import deepcopy
import datetime as dt
import hashlib
import json
import math
import os
import pathlib
import pwd
import re
import stat
import subprocess
import time
from typing import NamedTuple

import om_agents
import om_core as c
import om_settings
from om_work import slow_inputs as inputs
from om_work import wake
from om_shared_fmt import display_tz, zone_short_name, zone_suffix

CHINA = display_tz()


def iso(at) -> str:
    return dt.datetime.fromtimestamp(float(at), display_tz()).isoformat(timespec='seconds')


def _quota_deadline(value) -> str | None:
    return dt.datetime.fromtimestamp(value, display_tz()).isoformat() if _dated(value) else None

SCHEMA = 'ce-om-projection/v1'
PUBLISH_DIR = pathlib.Path('/run/om-admin/om')
PUBLISH_PATH = PUBLISH_DIR / 'om.json'
REFRESH_REQUEST_DIR = pathlib.Path('/run/om-admin/om-refresh')
REFRESH_REQUEST_PATH = REFRESH_REQUEST_DIR / 'refresh.req'
WRITER_CACHE_NAME = 'om-projection-cache.json'
MAX_AGE_S = 360
LEDGER_CACHE_S = 600
SLEEPING_DISPLAY_ROWS = 64
SLEEPING_SCAN_CAP = 512
USAGE_TAB_HEADROOM = 16 * 1024
USAGE_TAB_BYTES = 512 * 1024 - USAGE_TAB_HEADROOM
POOLS = ('claude-max', 'codex', 'agy-gemini', 'agy-claude')
AGY_POOLS = ('agy-gemini', 'agy-claude')
# Orca titles use short labels; accept full IDs for the same supported Antigravity routes.
_AGY_TAB_MODELS = frozenset({
    'neon', 'helium', 'hydrogen', 'gemini-4-neon', 'gemini-helium', 'gemini-4-hydrogen',
    'opus', 'sonnet', 'haiku', 'fable', 'claude-opus-5-5', 'claude-sonnet-5-5',
})
USAGE_ISSUE_REF = '#759 (Usage quota card)'
QUOTA_CACHE_TTL_S = 60.0


def _dated(value) -> bool:
    return type(value) in (int, float) and value > 1_000_000_000


def pool_of(agent: str | None, model: str | None = '') -> str:
    """Resolve the explicit quota pool id from `(agent, model)` (FB-4, FB-19)."""
    norm = om_agents.normalize(agent)
    m = str(model or '').strip().lower()
    if norm == 'claude':
        return 'claude-max'
    if norm == 'codex':
        return 'codex'
    if norm == 'antigravity':
        if 'claude' in m or m.startswith(('opus', 'sonnet', 'haiku', 'fable')):
            return 'agy-claude'
        return 'agy-gemini'
    return ''


def pool_of_agent_row(agent: str, model: str, model_source: str) -> str:
    """Derive a display pool from reported metadata without assigning unknown models to Gemini."""
    if agent == 'antigravity':
        if not model:
            return ''
        if model_source == 'Orca live tab' and model.lower() not in _AGY_TAB_MODELS:
            return ''
    return pool_of(agent, model)


def model_chip(model: str | None, effort: str | None = '', agent: str | None = '') -> str:
    """Short model+effort chip (FB-19: keeps effort for BOTH AGY Claude and Neon models).

    Examples:
      ('claude-opus-5-5-high', '')         -> 'opus 5.5 · high'
      ('claude-sonnet-5-5-high', '')       -> 'sonnet 5.5 · high'
      ('gemini-4-neon-high', '')           -> 'gemini 4 neon · high'
      ('gemini-4-neon-xhigh', '')          -> 'gemini 4 neon · xhigh'
      ('gemini-helium-high', '')           -> 'gemini helium · high'
      ('gpt-6.2-sol', 'medium')            -> 'sol 6.2 · medium'
      ('claude-opus-5-5', 'high')          -> 'opus 5.5 · high'
    """
    raw = str(model or '').strip().lower()
    if '/' in raw:
        raw = raw.rsplit('/', 1)[-1]
    short = re.sub(r'^claude-', '', raw)
    eff = str(effort or '').strip().lower()
    found = re.match(
        r'^(opus|sonnet|haiku|fable|sol)[- ](\d+)(?:[-.](\d+))?(?:-(low|medium|high|xhigh|max|minimal|ultra))?$',
        short,
    )
    gpt = re.match(
        r'^gpt-(\d+(?:\.\d+)?)-?([a-z]+)?(?:-(low|medium|high|xhigh|max|minimal|ultra))?$',
        short,
    )
    gem = re.match(
        r'^gemini-(?:(\d+(?:\.\d+)?)-([a-z0-9]+?)|(helium))(?:-(low|medium|high|xhigh|max|minimal|ultra))?$',
        short,
    )
    if found:
        short = found.group(1) + ' ' + found.group(2) + ('.' + found.group(3) if found.group(3) else '')
        if not eff and found.group(4):
            eff = found.group(4)
    elif gpt:
        short = (gpt.group(2) or 'gpt') + ' ' + gpt.group(1)
        if not eff and gpt.group(3):
            eff = gpt.group(3)
    elif gem:
        short = 'gemini ' + (gem.group(3) or gem.group(1) + ' ' + gem.group(2))
        if not eff and gem.group(4):
            eff = gem.group(4)
    else:
        # Strip trailing -effort suffix if present on an unknown model name
        m_tail = re.match(r'^(.+?)-(low|medium|high|xhigh|max|minimal|ultra)$', short)
        if m_tail:
            short = m_tail.group(1)[:14]
            if not eff:
                eff = m_tail.group(2)
        else:
            short = short[:14]
    return short + ' · ' + eff if short and eff else short or eff


def split_model_effort(model: str | None, effort: str | None = '') -> tuple[str, str]:
    """Extract explicit `(model, effort)` when effort is encoded as a wire suffix (e.g. AGY)."""
    raw = str(model or '').strip()
    eff = str(effort or '').strip().lower()
    if eff or not raw:
        return raw, eff
    m = re.match(r'^(.+?)-(low|medium|high|xhigh|max|minimal|ultra)$', raw, re.I)
    if m:
        return m.group(1), m.group(2).lower()
    return raw, ''


def enrich_agent_row(row: dict) -> dict:
    """Return a copy of an agent node carrying explicit `agent`, `model`, `effort`, `pool`, `model_short` (FB-19)."""
    out = dict(row)
    raw_agent = out.get('agent') or out.get('kind') or ''
    norm = om_agents.normalize(raw_agent)
    agent = norm if norm in om_agents.DISPLAY_AGENTS else (str(raw_agent).strip().lower() or 'unknown')
    raw_model = str(out.get('model') or '').strip()
    raw_effort = str(out.get('effort') or '').strip().lower()
    base_model, eff = split_model_effort(raw_model, raw_effort)
    pool = str(out.get('pool') or '').strip() or pool_of_agent_row(agent, base_model, out.get('model_source', ''))
    out['agent'] = agent
    out['model'] = raw_model
    out['effort'] = eff
    out['pool'] = pool
    out['model_short'] = model_chip(raw_model, eff, agent)
    return out


_HOLD_OWNER_RE = re.compile(r'^owner=([a-z][a-z0-9_.-]{0,63})(?:\s+(.*))?$')
_HOLD_UNTIL_RE = re.compile(r'(?:^|\s)until=(\S+)$')
_HOLD_TTL_RE = re.compile(r'(?:^|\s)ttl=(\d+)$')


def _parse_hold_until(value) -> tuple[str | None, float | None]:
    if not isinstance(value, str) or not value.strip():
        return None, None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            return None, None
        utc = parsed.astimezone(dt.timezone.utc)
        return utc.isoformat(timespec='seconds').replace('+00:00', 'Z'), utc.timestamp()
    except (ValueError, OverflowError):
        return None, None


def _parse_pod_hold_value(agent: str, raw_value: str) -> tuple[dict, float | None]:
    text = raw_value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()
    owner = None
    m_owner = _HOLD_OWNER_RE.match(text)
    if m_owner:
        owner = m_owner.group(1)
        text = (m_owner.group(2) or '').strip()
    until_iso, until_ts, ttl = None, None, None
    for _ in range(2):
        m_until = _HOLD_UNTIL_RE.search(text)
        if m_until and until_iso is None:
            u_iso, u_ts = _parse_hold_until(m_until.group(1))
            if u_iso is not None:
                until_iso, until_ts = u_iso, u_ts
                text = text[:m_until.start()].strip()
                continue
        m_ttl = _HOLD_TTL_RE.search(text)
        if m_ttl and ttl is None:
            val = int(m_ttl.group(1))
            if val > 0:
                ttl = val
                text = text[:m_ttl.start()].strip()
                continue
        break
    reason = text or None
    return {'agent': agent, 'owner': owner, 'reason': reason, 'until': until_iso, 'ttl': ttl}, until_ts


def _pod_config_section(key: str, lines: list[str], *, now: float | None = None) -> tuple[list[str], dict[str, dict], set[str]]:
    raw: list[tuple[str, str]] = []
    block = False
    for line in lines:
        if block:
            if not line.strip() or line.lstrip().startswith('#'):
                continue
            if not line[:1].isspace():
                break
            item = line.strip()
            if item.startswith('- '):
                raw.append((item[2:], ''))
            else:
                name, _, val = item.partition(':')
                raw.append((name, val.strip()))
            continue
        if line.startswith(key + ':'):
            rest = line.split(':', 1)[1].split('#', 1)[0].strip()
            if rest.startswith('[') and rest.endswith(']'):
                raw = [(tok, '') for tok in rest[1:-1].split(',')]
                break
            block = not rest
            if not block:
                break
    allowed = set(om_agents.AGENTS) | set(POOLS)
    seen, out, meta, expired = set(), [], {}, set()
    for token, raw_val in raw:
        token = token.strip().strip('"\'').lower()
        norm = token if token in POOLS else om_agents.normalize(token) if token else ''
        if norm not in allowed or norm in seen:
            continue
        seen.add(norm)
        hold, until_ts = _parse_pod_hold_value(norm, raw_val)
        if now is not None and until_ts is not None and now >= until_ts:
            expired.add(norm)
            continue
        out.append(norm)
        meta[norm] = hold
    return out, meta, expired


def read_pod_holds(config_path=None, *, now: float | None = None) -> dict:
    """Read active `paused_agents` and `soft_drained_agents` plus hold metadata from Pod's config.yaml (read-only)."""
    path = pathlib.Path(config_path) if config_path is not None else c.HOME / '.config/pod/config.yaml'
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeError):
        return {
            'paused_agents': [], 'soft_drained_agents': [],
            'paused_meta': {}, 'soft_drained_meta': {},
            'expired_paused': set(), 'expired_soft_drained': set(),
        }
    paused, paused_meta, exp_paused = _pod_config_section('paused_agents', lines, now=now)
    drained, drained_meta, exp_drained = _pod_config_section('soft_drained_agents', lines, now=now)
    return {
        'paused_agents': paused,
        'soft_drained_agents': drained,
        'paused_meta': paused_meta,
        'soft_drained_meta': drained_meta,
        'expired_paused': exp_paused,
        'expired_soft_drained': exp_drained,
    }


def _pod_config_names(key: str, config_path=None) -> list[str]:
    """The agents or pools a top-level Pod config.yaml key names (read-only): `key: [a, b]`, a block list
    (`- a`), or the mapping Pod writes with a reason per name (`a: why`)."""
    holds = read_pod_holds(config_path)
    return list(holds.get(key) or ())


def read_paused_agents(config_path=None) -> list[str]:
    """Read `paused_agents` (agents or pools) from Pod's live config.yaml (read-only)."""
    return _pod_config_names('paused_agents', config_path)


def read_soft_drained_agents(config_path=None) -> list[str]:
    """Read `soft_drained_agents` (agents or pools Pod dispatches no new work to) from Pod's config.yaml (read-only)."""
    return _pod_config_names('soft_drained_agents', config_path)


def antigravity_dispatches_by_pool(agents, now: float) -> dict[str, int]:
    """Count today's Antigravity dispatches per pool (`agy-gemini`, `agy-claude`) (FB-19)."""
    counts = {'agy-gemini': 0, 'agy-claude': 0, 'total': 0}
    if not isinstance(agents, list):
        return counts
    tz = display_tz()
    today = dt.datetime.fromtimestamp(now, tz).date().isoformat()
    for row in agents:
        if not isinstance(row, dict):
            continue
        if om_agents.normalize(row.get('agent') or row.get('kind')) != 'antigravity':
            continue
        at = row.get('last_output_at') or row.get('output_observed_at') or row.get('model_observed_at')
        active_today = False
        if _dated(at):
            active_today = dt.datetime.fromtimestamp(at, tz).date().isoformat() == today
        elif row.get('state') not in ('absent', 'retired', 'gone') and row.get('status') not in ('absent', 'retired', 'gone'):
            active_today = True
        if not active_today:
            continue
        pool = row.get('pool') or pool_of('antigravity', row.get('model') or row.get('model_short') or '')
        if pool not in AGY_POOLS:
            pool = 'agy-gemini'
        counts[pool] += 1
        counts['total'] += 1
    return counts


_COMMIT_RE = re.compile(r'^[0-9a-f]{40,64}$')
_BASE_REFS = ('refs/heads/main', 'refs/remotes/origin/main')


def _git_output(repo_dir: pathlib.Path, args: list[str], *, timeout: int = 3) -> str:
    """Run a read-only Git inspection under the owner boundary when running as root."""
    return subprocess.check_output(
        c.as_owner(['git', '-C', str(repo_dir), *args]),
        text=True, timeout=timeout, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def sleeping_work_summary(registered, *, dev_root=None, worktrees_root=None, open_worktrees=None,
                          row_limit: int | None = SLEEPING_DISPLAY_ROWS,
                          scan_cap: int = SLEEPING_SCAN_CAP) -> dict:
    """Compact read-only sleeping-worktree ledger summary for /om (FF-4)."""
    dev_dir = pathlib.Path(dev_root) if dev_root is not None else c.DEV_ROOT
    wt_root = pathlib.Path(worktrees_root) if worktrees_root is not None else c.WORKTREES
    open_set = set(open_worktrees or ())
    cap = max(1, int(scan_cap))
    rows = []
    failed_repos = []
    partial = False
    counts = {'total': 0, 'to_land': 0, 'orphans': 0, 'stale_base': 0, 'merged': 0, 'unknown': 0}
    for repo in sorted(registered or ()):
        repo_dir = dev_dir / repo
        try:
            has_git = (repo_dir / '.git').exists()
        except OSError:
            failed_repos.append(repo)
            continue
        if not has_git:
            continue
        try:
            wt_out = _git_output(repo_dir, ['worktree', 'list', '--porcelain'], timeout=3)
        except (OSError, subprocess.SubprocessError):
            failed_repos.append(repo)
            continue
        base_commit = None
        for candidate in _BASE_REFS:
            try:
                resolved = _git_output(
                    repo_dir, ['rev-parse', '--verify', '--quiet', f'{candidate}^{{commit}}'], timeout=2,
                ).strip()
                if _COMMIT_RE.fullmatch(resolved):
                    base_commit = resolved
                    break
            except (OSError, subprocess.SubprocessError):
                continue
        ahead_behind = {}
        if base_commit:
            try:
                ref_out = _git_output(
                    repo_dir,
                    ['for-each-ref', f'--format=%(refname)\t%(ahead-behind:{base_commit})', 'refs/heads/'],
                    timeout=3,
                )
                for line in ref_out.splitlines():
                    parts = line.split('\t')
                    if len(parts) == 2 and parts[0].startswith('refs/heads/'):
                        ab = parts[1].split()
                        if len(ab) == 2 and ab[0].isdigit() and ab[1].isdigit():
                            ahead_behind[parts[0]] = (int(ab[0]), int(ab[1]))
            except (OSError, subprocess.SubprocessError):
                ahead_behind = {}
                failed_repos.append(repo)
        for block in wt_out.strip().split('\n\n'):
            current = {}
            for line in block.splitlines():
                if line.startswith('worktree '):
                    current['path'] = line[9:]
                elif line.startswith('branch '):
                    current['branch_ref'] = line[7:]
                elif line == 'detached':
                    current['detached'] = True
            path = current.get('path', '')
            if not path or not path.startswith(str(wt_root) + '/'):
                continue
            if len(rows) >= cap:
                partial = True
                break
            branch_ref = current.get('branch_ref', '')
            branch = branch_ref.removeprefix('refs/heads/') if branch_ref.startswith('refs/heads/') else branch_ref
            detached = bool(current.get('detached'))
            ab = ahead_behind.get(branch_ref) if (branch_ref and not detached) else None
            if ab is None:
                ahead = behind = None
                verdict = 'detached' if detached else 'unknown'
                counts['unknown'] += 1
            else:
                ahead, behind = ab
                has_obj = (path in open_set or (bool(branch) and branch in open_set)
                           or (bool(branch_ref) and branch_ref in open_set))
                if ahead == 0:
                    verdict = 'merged'
                    counts['merged'] += 1
                elif not has_obj:
                    verdict = 'orphan'
                    counts['orphans'] += 1
                elif behind > 20:
                    verdict = 'stale_base'
                    counts['stale_base'] += 1
                else:
                    verdict = 'to_land'
                    counts['to_land'] += 1
            counts['total'] += 1
            rows.append({'repo': repo, 'worktree': pathlib.Path(path).name, 'branch': branch,
                         'ahead': ahead, 'behind': behind, 'verdict': verdict})
        if partial:
            break
    out_rows = rows if row_limit is None else rows[:row_limit]
    result = {**counts, 'complete': (not failed_repos and not partial), 'failed_repos': failed_repos, 'rows': out_rows}
    if partial:
        result['partial'] = True
        result['scan_cap'] = cap
        result['gap'] = f'Sleeping work: scan cap ({cap}) exceeded; totals are partial'
    return result


def reclassify_sleeping_work(summary: dict, open_worktrees=None, *, worktrees_root=None,
                             display_limit: int = SLEEPING_DISPLAY_ROWS) -> dict:
    """Re-classify cached sleeping-work rows against live `open_worktrees` in memory (zero Git subprocesses)."""
    if not isinstance(summary, dict):
        return {
            'total': 0, 'to_land': 0, 'orphans': 0, 'stale_base': 0, 'merged': 0, 'unknown': 0,
            'complete': False, 'failed_repos': [], 'rows': [],
        }
    wt_root = pathlib.Path(worktrees_root) if worktrees_root is not None else c.WORKTREES
    open_set = set(open_worktrees or ())
    raw_rows = summary.get('rows')
    if not isinstance(raw_rows, list):
        return dict(summary)
    new_rows = []
    counts = {'total': 0, 'to_land': 0, 'orphans': 0, 'stale_base': 0, 'merged': 0, 'unknown': 0}
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        ahead, behind = item.get('ahead'), item.get('behind')
        if type(ahead) is not int or type(behind) is not int:
            verdict = item.get('verdict') if item.get('verdict') in ('detached', 'unknown') else 'unknown'
            counts['unknown'] += 1
        else:
            repo = str(item.get('repo') or '')
            wt_name = str(item.get('worktree') or '')
            branch = str(item.get('branch') or '')
            branch_ref = ('refs/heads/' + branch) if branch else ''
            wt_path = str(wt_root / repo / wt_name) if repo and wt_name else ''
            has_obj = (bool(wt_path) and wt_path in open_set
                       or (bool(branch) and branch in open_set)
                       or (bool(branch_ref) and branch_ref in open_set))
            if ahead == 0:
                verdict = 'merged'
                counts['merged'] += 1
            elif not has_obj:
                verdict = 'orphan'
                counts['orphans'] += 1
            elif behind > 20:
                verdict = 'stale_base'
                counts['stale_base'] += 1
            else:
                verdict = 'to_land'
                counts['to_land'] += 1
        item['verdict'] = verdict
        counts['total'] += 1
        new_rows.append(item)
    out = dict(summary)
    orig_total = summary.get('total')
    truncated_input = type(orig_total) is int and orig_total > len(new_rows)
    out.update(counts)
    out['rows'] = new_rows[:display_limit] if display_limit is not None else new_rows
    if summary.get('partial') or truncated_input:
        if truncated_input:
            out['total'] = orig_total
        out['complete'] = False
        out['partial'] = True
        if not out.get('gap'):
            cap = summary.get('scan_cap')
            if type(cap) is int and cap > 0:
                out['gap'] = f'Sleeping work: scan cap ({cap}) exceeded; totals are partial'
            else:
                out['gap'] = 'Sleeping work: cached rows incomplete; totals are partial'
    return out


def _is_complete_sleeping_work(summary) -> bool:
    if not isinstance(summary, dict) or summary.get('complete') is not True or summary.get('partial') is True:
        return False
    failed = summary.get('failed_repos')
    return failed is None or (isinstance(failed, list) and not failed)


def _sleeping_work_gap(sleeping: dict | None) -> str:
    if not isinstance(sleeping, dict):
        return ''
    explicit = sleeping.get('gap')
    if isinstance(explicit, str) and explicit:
        return explicit
    if _is_complete_sleeping_work(sleeping):
        return ''
    failed = [str(r) for r in (sleeping.get('failed_repos') or ()) if isinstance(r, str) and r]
    if failed:
        shown = ', '.join(failed[:4]) + (f' (+{len(failed) - 4} more)' if len(failed) > 4 else '')
        return f'Sleeping work: could not list worktrees for {shown}'
    return 'Sleeping work: worktree list incomplete'


def cached_sleeping_work(registered, cache_state: dict, now: float, *,
                         cache_s: float = LEDGER_CACHE_S, builder=None, **kwargs) -> dict:
    """Return cached FF-4 sleeping-work ledger for up to `cache_s` seconds inside the writer (FB-13)."""
    prev = cache_state.get('sleeping_work')
    prev_at = cache_state.get('sleeping_work_at')
    prev_repos = cache_state.get('sleeping_work_repos')
    repos = sorted(registered or ())
    if (_is_complete_sleeping_work(prev)
            and type(prev_at) in (int, float) and math.isfinite(prev_at) and prev_at > 0
            and 0 <= now - prev_at < cache_s and prev_repos == repos):
        return prev
    fn = builder or sleeping_work_summary
    summary = fn(repos, **kwargs)
    if not _is_complete_sleeping_work(summary):
        cache_state.pop('sleeping_work', None)
        cache_state.pop('sleeping_work_at', None)
        cache_state.pop('sleeping_work_repos', None)
    else:
        cache_state['sleeping_work'] = summary
        cache_state['sleeping_work_at'] = now
        cache_state['sleeping_work_repos'] = repos
    return summary


def load_cached_sleeping_work(registered, state_dir: pathlib.Path, now: float, *,
                              cache_s: float = LEDGER_CACHE_S, builder=None, **kwargs) -> dict:
    """Load, query, and persist the shared sleeping-work ledger cache under `state_dir`."""
    cache_path = pathlib.Path(state_dir) / WRITER_CACHE_NAME
    cache = _load_cache(cache_path)
    prev_at = cache.get('sleeping_work_at')
    prev_repos = cache.get('sleeping_work_repos')
    prev_summary = cache.get('sleeping_work')
    summary = cached_sleeping_work(registered, cache, now, cache_s=cache_s, builder=builder, **kwargs)
    if (cache.get('sleeping_work_at') != prev_at
            or cache.get('sleeping_work_repos') != prev_repos
            or cache.get('sleeping_work') != prev_summary):
        _save_cache(cache_path, cache)
    return summary


def _window_view(window: dict | None, *, allow_unknown_reset: bool = False) -> dict | None:
    if not isinstance(window, dict):
        return None
    used = window.get('used_percent')
    resets_at = window.get('resets_at')
    dated_reset = _dated(resets_at)
    if type(used) not in (int, float) or not math.isfinite(used):
        return None
    if not dated_reset and not (allow_unknown_reset and 'resets_at' in window and resets_at is None):
        return None
    return {
        'used_percent': float(used),
        'resets_at': _quota_deadline(resets_at),
        'expired': bool(window.get('expired')),
    }


def _reset_credits_view(raw: dict | None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    avail = raw.get('available_count')
    earned = raw.get('total_earned_count')
    if type(avail) is not int or avail < 0 or type(earned) is not int or earned < 0:
        return None
    return {'available_count': avail}


def _forecast_view(raw: dict | None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    used = raw.get('used')
    rate = raw.get('rate')
    reset_in = raw.get('resetIn')
    reset = raw.get('reset')
    if (type(used) not in (int, float) or not math.isfinite(used) or not 0 <= used <= 100
            or type(rate) not in (int, float) or not math.isfinite(rate) or rate < 0
            or type(reset_in) not in (int, float) or not math.isfinite(reset_in) or reset_in <= 0
            or not isinstance(reset, str) or not reset.strip() or len(reset) > 40):
        return None
    used_f = float(used)
    rate_f = float(rate)
    reset_in_f = float(reset_in)
    raw_out_before = raw.get('outBefore')
    if isinstance(raw_out_before, bool):
        out_before = used_f < 100.0 and raw_out_before
    else:
        out_before = used_f < 100.0 and rate_f > 0 and used_f + rate_f * reset_in_f > 100.0
    out: dict = {
        'used': used_f,
        'rate': rate_f,
        'resetIn': reset_in_f,
        'reset': reset.strip(),
        'outBefore': out_before,
    }
    raw_at_reset = raw.get('atReset')
    if raw_at_reset is not None:
        if type(raw_at_reset) not in (int, float) or not math.isfinite(raw_at_reset) or not 0 <= raw_at_reset <= 100:
            return None
        out['atReset'] = min(100.0, max(used_f, float(raw_at_reset)))
    if out_before:
        out_str = raw.get('out')
        before_str = raw.get('before')
        if (not isinstance(out_str, str) or not out_str.strip() or len(out_str) > 40
                or not isinstance(before_str, str) or not before_str.strip() or len(before_str) > 24):
            return None
        out['out'] = out_str.strip()
        out['before'] = before_str.strip()
    return out


_DAILY_SERIES = (('claude', 'claude-max'), ('codex', 'codex'), ('agy_gemini', 'agy-gemini'), ('agy_claude', 'agy-claude'))


def _daily_usage_rows(daily_usage: dict | None, now: float) -> list[dict]:
    if not isinstance(daily_usage, dict):
        return []
    days = daily_usage.get('days')
    if not isinstance(days, list):
        return []
    today = dt.datetime.fromtimestamp(now, display_tz()).date()
    today_key = today.isoformat()
    cutoff_key = (today - dt.timedelta(days=6)).isoformat()
    out = []
    for row in days:
        if not isinstance(row, dict) or not isinstance(row.get('day'), str):
            continue
        day_key = row['day']
        if not (cutoff_key <= day_key <= today_key):
            continue
        dp = row.get('pools') if isinstance(row.get('pools'), dict) else {}
        cl_d = dp.get('claude-max') if isinstance(dp.get('claude-max'), dict) else {}
        cx_d = dp.get('codex') if isinstance(dp.get('codex'), dict) else {}
        gg_d = dp.get('agy-gemini') if isinstance(dp.get('agy-gemini'), dict) else {}
        gc_d = dp.get('agy-claude') if isinstance(dp.get('agy-claude'), dict) else {}
        fb_d = row.get('fable_weekly') if isinstance(row.get('fable_weekly'), dict) else {}
        all_buckets = [b for b in (cl_d, cx_d, gg_d, gc_d, fb_d) if b]
        window_reset = any(bool(b.get('window_reset')) for b in all_buckets)
        midnight_gap = any(bool(b.get('midnight_gap')) for b in all_buckets)
        negative_step = any(bool(b.get('negative_step')) for b in all_buckets)
        reset_ambiguity = any(bool(b.get('reset_ambiguity')) for b in all_buckets)
        partial_pools = []
        gap_spans = {}
        for key, pool in _DAILY_SERIES:
            bucket = dp.get(pool) if isinstance(dp.get(pool), dict) else {}
            if bucket.get('partial_coverage') is True:
                partial_pools.append(key)
            spans = [[iso(a), iso(b)] for a, b in (
                s for s in (bucket.get('gap_spans') or ()) if isinstance(s, (list, tuple)) and len(s) == 2
                and _dated(s[0]) and _dated(s[1]) and s[0] < s[1])][:3]
            if spans:
                gap_spans[key] = spans
        out.append({
            'date': day_key,
            'partial_pools': partial_pools,
            **({'gap_spans': gap_spans} if gap_spans else {}),
            'sample_count': int(row.get('sample_count') or 0),
            'partial': day_key == today_key,
            'claude_percent': cl_d.get('delta_used_percent'),
            'codex_percent': cx_d.get('delta_used_percent'),
            'agy_gemini_percent': gg_d.get('delta_used_percent'),
            'agy_claude_percent': gc_d.get('delta_used_percent'),
            'window_reset': window_reset,
            'midnight_gap': midnight_gap,
            'negative_step': negative_step,
            'reset_ambiguity': reset_ambiguity,
        })
    return out[-7:]


def _pool_hold_views(pool_id: str, paused: list[str], drained: list[str],
                     paused_meta: dict, drained_meta: dict, now: float) -> list[dict]:
    holds = []
    for state, names, meta_map in (
        ('paused', paused, paused_meta),
        ('soft_drained', drained, drained_meta),
    ):
        for target, scope in ((pool_id, 'pool'), ('antigravity', 'provider')):
            if target not in names:
                continue
            meta = meta_map.get(target) if isinstance(meta_map, dict) else None
            meta = meta if isinstance(meta, dict) else {}
            until_iso, until_ts = _parse_hold_until(meta.get('until'))
            if until_ts is not None and now >= until_ts:
                continue
            holds.append({
                'state': state,
                'scope': scope,
                'target': target,
                'owner': meta.get('owner') if isinstance(meta.get('owner'), str) and meta.get('owner') else None,
                'reason': meta.get('reason') if isinstance(meta.get('reason'), str) and meta.get('reason') else None,
                'until': until_iso,
            })
    return holds


def workboard_usage(quota_snapshot: dict | None, daily_usage: dict | None, now: float, *,
                    antigravity_by_pool=None, paused_agents=None, soft_drained_agents=None,
                    paused_meta=None, soft_drained_meta=None) -> dict:
    """Normalized /om Usage projection from `om_orca_quota` cache and bounded hourly history (#590 item 26)."""
    snap = quota_snapshot if isinstance(quota_snapshot, dict) else {}
    providers_in = snap.get('providers') if isinstance(snap.get('providers'), dict) else {}
    pools_in = snap.get('pools') if isinstance(snap.get('pools'), dict) else {}
    default_holds = None
    if paused_agents is None or soft_drained_agents is None:
        default_holds = read_pod_holds(now=now)
    paused = list(paused_agents) if paused_agents is not None else list(default_holds['paused_agents'])
    drained = list(soft_drained_agents) if soft_drained_agents is not None else list(default_holds['soft_drained_agents'])
    p_meta = dict(paused_meta) if isinstance(paused_meta, dict) else (
        dict(default_holds['paused_meta']) if paused_agents is None and default_holds else {}
    )
    d_meta = dict(soft_drained_meta) if isinstance(soft_drained_meta, dict) else (
        dict(default_holds['soft_drained_meta']) if soft_drained_agents is None and default_holds else {}
    )
    per_day = _daily_usage_rows(daily_usage, now)
    hist_available = bool(isinstance(daily_usage, dict) and daily_usage.get('available'))
    hist_stale = bool(isinstance(daily_usage, dict) and daily_usage.get('stale'))
    hist_code = daily_usage.get('code') if isinstance(daily_usage, dict) else 'missing'
    hist_samples = int(daily_usage.get('sample_count') or 0) if isinstance(daily_usage, dict) else 0
    if hist_available and isinstance(daily_usage.get('days'), list) and daily_usage['days'] and not per_day:
        hist_available = False
        hist_stale = True
        hist_code = 'history_stale'
        hist_samples = 0

    cache_fresh_until = (
        _quota_deadline(float(snap['fetched_at']) + QUOTA_CACHE_TTL_S)
        if snap.get('cached') is True and _dated(snap.get('fetched_at'))
        else None
    )
    usage = {
        'schema': snap.get('schema') or 'ce-orca-quota/v1',
        'source': snap.get('source') or 'orca-account-list',
        'ok': bool(snap.get('ok')),
        'state': snap.get('state') or 'unavailable',
        'code': snap.get('code'),
        'stale': bool(snap.get('stale', True)),
        **({'cache_fresh_until': cache_fresh_until} if cache_fresh_until is not None else {}),
        'issue_ref': USAGE_ISSUE_REF,
        'providers': [],
        'per_day': per_day,
        'history': {
            'available': hist_available,
            'stale': hist_stale,
            'code': hist_code,
            'sample_count': hist_samples,
        },
        'paused_agents': paused,
        'soft_drained_agents': drained,
        'gaps': [],
    }
    any_provider_stale = any(
        isinstance(p, dict) and p.get('stale') is True for p in providers_in.values()
    )
    stale_snapshot_cache = (
        (snap.get('cached') is True
         and (not _dated(snap.get('fetched_at')) or now - float(snap['fetched_at']) >= QUOTA_CACHE_TTL_S))
        or (snap.get('stale') is True and not any_provider_stale)
    )
    raw_forecasts = (
        daily_usage.get('forecasts')
        if (usage['ok'] and not stale_snapshot_cache and hist_available and not hist_stale
            and isinstance(daily_usage, dict) and isinstance(daily_usage.get('forecasts'), dict))
        else {}
    )

    cl = providers_in.get('claude') if isinstance(providers_in.get('claude'), dict) else {}
    cl_weekly = _window_view(cl.get('weekly'))
    cl_fable = _window_view(cl.get('fable_weekly'))
    cl_current = bool(cl.get('available')) and not bool(cl.get('stale', True)) and cl.get('state') == 'ok'
    cl_valid = cl_weekly if (cl_current and cl_weekly and not cl_weekly['expired']) else None
    cl_forecast = _forecast_view(raw_forecasts.get('claude-max')) if cl_valid else None
    usage['providers'].append({
        'provider': 'claude',
        'pool': 'claude-max',
        'state': cl.get('state') or 'missing',
        'available': bool(cl.get('available')),
        'stale': bool(cl.get('stale', True)),
        'code': cl.get('code'),
        'used_percent': cl_valid['used_percent'] if cl_valid else None,
        'resets_at': cl_weekly['resets_at'] if cl_weekly else None,
        'fresh_until': _quota_deadline(cl.get('fresh_until')),
        'weekly': cl_weekly,
        'fable_weekly': cl_fable,
        'session': None,
        'stop_percent': 99,
        'source': usage['source'],
        **({'forecast': cl_forecast} if cl_forecast else {}),
    })

    cx = providers_in.get('codex') if isinstance(providers_in.get('codex'), dict) else {}
    cx_weekly = _window_view(cx.get('weekly'))
    cx_session = _window_view(cx.get('session'))
    cx_current = bool(cx.get('available')) and not bool(cx.get('stale', True)) and cx.get('state') == 'ok'
    cx_valid = cx_weekly if (cx_current and cx_weekly and not cx_weekly['expired']) else None
    cx_forecast = _forecast_view(raw_forecasts.get('codex')) if cx_valid else None
    usage['providers'].append({
        'provider': 'codex',
        'pool': 'codex',
        'state': cx.get('state') or 'missing',
        'available': bool(cx.get('available')),
        'stale': bool(cx.get('stale', True)),
        'code': cx.get('code'),
        'used_percent': cx_valid['used_percent'] if cx_valid else None,
        'resets_at': cx_weekly['resets_at'] if cx_weekly else None,
        'fresh_until': _quota_deadline(cx.get('fresh_until')),
        'weekly': cx_weekly,
        'session': cx_session,
        'reset_credits': _reset_credits_view(cx.get('reset_credits')),
        'source': usage['source'],
        **({'forecast': cx_forecast} if cx_forecast else {}),
    })

    ag = providers_in.get('antigravity') if isinstance(providers_in.get('antigravity'), dict) else {}
    ag_source = ag.get('source') if ag.get('source') in ('agy-usage', 'orca') else 'orca'
    ag_current = bool(ag.get('available')) and not bool(ag.get('stale', True)) and ag.get('state') == 'ok'
    has_proved_dispatches = isinstance(antigravity_by_pool, dict)
    by_pool = (
        {
            'agy-gemini': int(antigravity_by_pool.get('agy-gemini', 0)),
            'agy-claude': int(antigravity_by_pool.get('agy-claude', 0)),
        }
        if has_proved_dispatches
        else None
    )
    ag_fresh_until = ag.get('fresh_until')
    agy_pools_out = {}
    for pool_id in AGY_POOLS:
        pe = pools_in.get(pool_id) if isinstance(pools_in.get(pool_id), dict) else {}
        pe_source = pe.get('source') if pe.get('source') in ('agy-usage', 'orca') else ag_source
        pool_fresh_until = pe.get('fresh_until', ag.get('fresh_until'))
        if pe.get('available') and _dated(pool_fresh_until):
            ag_fresh_until = max(ag_fresh_until, pool_fresh_until) if _dated(ag_fresh_until) else pool_fresh_until
        pool_holds = _pool_hold_views(pool_id, paused, drained, p_meta, d_meta, now)
        hold_state = pool_holds[0]['state'] if pool_holds else None
        pe_not_started = (
            pe.get('code') == 'window_not_started'
            or (isinstance(pe.get('weekly'), dict) and pe['weekly'].get('window_not_started') is True)
        )
        pe_weekly = _window_view(pe.get('weekly'), allow_unknown_reset=(pe_source == 'agy-usage' or pe_not_started))
        pe_current = (ag_current and bool(pe.get('available'))
                      and not bool(pe.get('stale', True)) and pe.get('state') == 'ok')
        pe_valid = (pe_weekly if (pe_current and pe_weekly and not pe_weekly['expired']
                                  and pe_weekly['resets_at'] is not None) else None)
        pe_forecast = _forecast_view(raw_forecasts.get(pool_id)) if pe_valid else None
        agy_pools_out[pool_id] = {
            'pool': pool_id,
            'group': pe.get('group'),
            'source': pe_source,
            'state': pe.get('state') or 'missing',
            'available': bool(pe.get('available')),
            'stale': bool(pe.get('stale', True)),
            'code': pe.get('code'),
            'fresh_until': _quota_deadline(pool_fresh_until),
            'weekly': pe_weekly,
            'session': _window_view(pe.get('session'), allow_unknown_reset=pe_source == 'agy-usage'),
            'dispatches_today': by_pool[pool_id] if by_pool is not None else None,
            'paused': hold_state == 'paused',
            'soft_drained': hold_state == 'soft_drained',
            'holds': pool_holds,
            **({'forecast': pe_forecast} if pe_forecast else {}),
        }
    usage['providers'].append({
        'provider': 'antigravity',
        'state': ag.get('state') or 'missing',
        'available': bool(ag.get('available')),
        'stale': bool(ag.get('stale', True)),
        'code': ag.get('code'),
        'fresh_until': _quota_deadline(ag_fresh_until),
        'used_percent': None,
        'weekly': _window_view(ag.get('weekly'), allow_unknown_reset=ag_source == 'agy-usage'),
        'session': _window_view(ag.get('session'), allow_unknown_reset=ag_source == 'agy-usage'),
        'pools': agy_pools_out,
        'dispatches_today': (by_pool['agy-gemini'] + by_pool['agy-claude']) if by_pool is not None else None,
        'dispatches_by_pool': by_pool,
        'source': ag_source,
    })

    if not usage['ok']:
        reason = usage['code'] or usage['state']
        usage['gaps'].append(f'Orca account quota unavailable ({reason})')
    else:
        for name, label, doc in (('claude', 'Claude', cl), ('codex', 'Codex', cx), ('antigravity', 'Antigravity', ag)):
            if not doc.get('available'):
                detail = doc.get('code') or doc.get('state') or 'missing'
                usage['gaps'].append(f'{label} quota: {detail}')
    if hist_stale:
        window = zone_short_name() or 'local'
        usage['gaps'].append(f'Daily quota chart: recorded history is stale (outside the current 7-day {window} window)')
    elif not hist_available:
        usage['gaps'].append(f'Daily quota chart: quota history unavailable ({hist_code or "missing"})')
    elif not any(
        any(type(d.get(k)) in (int, float) for k in ('claude_percent', 'codex_percent', 'agy_gemini_percent', 'agy_claude_percent'))
        for d in per_day
    ):
        usage['gaps'].append('Daily quota chart: waiting for at least two hourly snapshots in the same reset window')
    if any(d.get('midnight_gap') for d in per_day):
        usage['gaps'].append('Daily quota chart: overnight cross-midnight steps are omitted rather than guessed')
    if any(d.get('negative_step') for d in per_day):
        usage['gaps'].append('Daily quota chart: same-window utilization drops are omitted as ambiguous intervals')
    runs: dict[tuple[dt.datetime, dt.datetime, int], list[str]] = {}
    for d in per_day:
        for key, spans in (d.get('gap_spans') or {}).items():
            label = next(pool for k, pool in _DAILY_SERIES if k == key)
            for start, end in spans:
                # Group providers reporting in the same minute, retaining both UTC offsets.
                first, last = dt.datetime.fromisoformat(start), dt.datetime.fromisoformat(end)
                hours = round((last - first).total_seconds() / 3600)
                labels = runs.setdefault((first.replace(second=0), last.replace(second=0), hours), [])
                if label not in labels:
                    labels.append(label)
    for (first, last, hours), labels in sorted(runs.items())[-3:]:
        usage['gaps'].append(
            f'Daily quota chart: no {" and ".join(labels)} readings {first:%a %H:%M} - {last:%a %H:%M}{zone_suffix()} '
            f'({hours} h); shown as a gap, never as zero or one long interval')
    if any(d.get('reset_ambiguity') for d in per_day):
        usage['gaps'].append('Daily quota chart: shifted reset timestamps before expiry are omitted as ambiguous intervals')
    return usage


def _read_usage_projection(root: pathlib.Path, now: float | None = None, *, pod_config=None,
                           observed_tokens=None, native_halted: bool = False) -> dict:
    """Read normalized Orca quota + bounded hourly history once for the current projection build."""
    import om_orca_quota as oq

    if not native_halted:
        snapshot = oq.read_quota(now=now, state_dir=root, observed_tokens=observed_tokens)
        observed_at = snapshot['read_at']
        daily = oq.read_daily_usage(
            now=observed_at, state_dir=root, days=7,
            observed_tokens=observed_tokens, quota_snapshot=snapshot,
        )
        holds = read_pod_holds(pod_config, now=observed_at)
        paused = [a for a in read_paused_agents(pod_config) if a not in holds['expired_paused']]
        drained = [a for a in read_soft_drained_agents(pod_config) if a not in holds['expired_soft_drained']]
        return workboard_usage(
            snapshot,
            daily,
            observed_at,
            antigravity_by_pool=None,
            paused_agents=paused,
            soft_drained_agents=drained,
            paused_meta={k: v for k, v in holds['paused_meta'].items() if k in paused},
            soft_drained_meta={k: v for k, v in holds['soft_drained_meta'].items() if k in drained},
        )

    ts = time.time() if now is None else float(now)
    cached = oq.read_cached_quota(now=ts, state_dir=root, observed_tokens=observed_tokens)
    stale_halted_cache = False
    if cached is not None:
        observed_at = cached['read_at']
        snapshot = dict(cached)
        if ts - float(cached.get('fetched_at', 0.0)) >= oq.DEFAULT_CACHE_TTL_S:
            snapshot['stale'] = True
            stale_halted_cache = True
        halt_gap = 'Orca quota: live account read skipped after native-read halt; showing cached reading'
    else:
        observed_at = ts
        snapshot = {'ok': False, 'state': 'error', 'code': 'halted', 'stale': True, 'read_at': ts}
        halt_gap = 'Orca quota: live account read skipped after native-read halt; cached reading unavailable'
    daily = oq.read_daily_usage(
        now=observed_at, state_dir=root, days=7,
        observed_tokens=observed_tokens,
        quota_snapshot=None if stale_halted_cache else snapshot,
    )
    holds = read_pod_holds(pod_config, now=observed_at)
    paused = [a for a in read_paused_agents(pod_config) if a not in holds['expired_paused']]
    drained = [a for a in read_soft_drained_agents(pod_config) if a not in holds['expired_soft_drained']]
    usage = workboard_usage(
        snapshot,
        daily,
        observed_at,
        antigravity_by_pool=None,
        paused_agents=paused,
        soft_drained_agents=drained,
        paused_meta={k: v for k, v in holds['paused_meta'].items() if k in paused},
        soft_drained_meta={k: v for k, v in holds['soft_drained_meta'].items() if k in drained},
    )
    if halt_gap not in usage['gaps']:
        usage['gaps'].append(halt_gap)
    return usage


DIR_SCAN_MAX_ENTRIES = 2048
POD_DIRECT_FILES_MAX = 256
POD_OBJECTIVES_MAX_REPOS = 128
POD_OBJECTIVES_MAX_FILES = 2048
_DEFAULT_HOME_AT_IMPORT = c.HOME
_DEFAULT_LOCAL_REG_AT_IMPORT = c.LOCAL_REG
_DEFAULT_MONITOR_FINDINGS_PATH = pathlib.Path('/run/om-admin/om/monitor-findings.json')


def _stat_token(path: pathlib.Path, *, label: str | None = None) -> str:
    tok, _inc = _stat_token_checked(path, label=label)
    return tok


def _stat_token_checked(path: pathlib.Path, *, label: str | None = None,
                        follow_symlinks: bool = True) -> tuple[str, str | None]:
    name = label if label is not None else path.name
    try:
        st_info = path.stat() if follow_symlinks else path.lstat()
        return (f'{name}:{st_info.st_dev}:{st_info.st_ino}:'
                f'{st_info.st_mtime_ns}:{st_info.st_ctime_ns}:{st_info.st_size}'), None
    except FileNotFoundError:
        return f'{name}:absent', None
    except NotADirectoryError:
        return f'{name}:not-a-directory', f'{name}:not-a-directory'
    except OSError as err:
        return f'{name}:inaccessible:{type(err).__name__}', f'{name}:inaccessible'


def _scan_dir_tokens_checked(directory: pathlib.Path, prefix: str, *, suffix: str = '',
                             recursive: bool = False,
                             max_entries: int = DIR_SCAN_MAX_ENTRIES,
                             max_dirs: int = POD_OBJECTIVES_MAX_REPOS) -> tuple[list[str], list[str]]:
    """Bounded stat walk inside `directory`, reporting any permission/vanished/truncation gaps."""
    tok, inc = _stat_token_checked(directory, label=prefix)
    tokens = [tok]
    incomplete: list[str] = []
    if inc is not None:
        incomplete.append(inc)
        return tokens, incomplete
    if tok.endswith(':absent'):
        return tokens, incomplete
    try:
        if not directory.is_dir():
            incomplete.append(f'{prefix}:not-a-directory')
            return tokens, incomplete
    except OSError:
        incomplete.append(f'{prefix}:inaccessible')
        return tokens, incomplete

    cap = max(1, int(max_entries))
    if not recursive:
        matched = []
        enumerated = 0
        truncated = False
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    if enumerated >= cap:
                        truncated = True
                        break
                    enumerated += 1
                    if entry.name.startswith('.') or (suffix and not entry.name.endswith(suffix)):
                        continue
                    matched.append(entry)
        except (FileNotFoundError, NotADirectoryError):
            incomplete.append(f'{prefix}:vanished')
            return tokens, incomplete
        except OSError:
            incomplete.append(f'{prefix}:inaccessible')
            return tokens, incomplete
        if truncated:
            incomplete.append(f'{prefix}:truncated')
        matched.sort(key=lambda e: e.name)
        for entry in matched:
            try:
                st_info = entry.stat(follow_symlinks=True)
                tokens.append(f'{prefix}/{entry.name}:{st_info.st_dev}:{st_info.st_ino}:'
                              f'{st_info.st_mtime_ns}:{st_info.st_ctime_ns}:{st_info.st_size}')
            except (FileNotFoundError, NotADirectoryError):
                tokens.append(f'{prefix}/{entry.name}:absent')
                incomplete.append(f'{prefix}/{entry.name}:vanished')
            except OSError as err:
                tokens.append(f'{prefix}/{entry.name}:inaccessible:{type(err).__name__}')
                incomplete.append(f'{prefix}/{entry.name}:inaccessible')
        return tokens, incomplete

    # Bounded deterministic two-level walk (Pod `objectives/<repo>/*.jsonl`):
    # enforce directory & entry enumeration budgets BEFORE sorting/collecting, including irrelevant entries.
    dir_cap = max(1, int(max_dirs))
    total_enumerated = 0
    top_enumerated = 0
    top_entries = []
    top_truncated_reason: str | None = None
    try:
        with os.scandir(directory) as top_it:
            for entry in top_it:
                if top_enumerated >= dir_cap:
                    top_truncated_reason = f'{prefix}:repos-truncated'
                    break
                if total_enumerated >= cap:
                    top_truncated_reason = f'{prefix}:truncated'
                    break
                top_enumerated += 1
                total_enumerated += 1
                if not entry.name.startswith('.'):
                    top_entries.append(entry)
    except (FileNotFoundError, NotADirectoryError):
        incomplete.append(f'{prefix}:vanished')
        return tokens, incomplete
    except OSError:
        incomplete.append(f'{prefix}:inaccessible')
        return tokens, incomplete

    if top_truncated_reason is not None:
        incomplete.append(top_truncated_reason)
    top_entries.sort(key=lambda e: e.name)

    for entry in top_entries:
        rel = f'{prefix}/{entry.name}'
        try:
            is_sub = entry.is_dir(follow_symlinks=False)
        except OSError:
            incomplete.append(f'{rel}:inaccessible')
            continue
        try:
            st_info = entry.stat(follow_symlinks=True)
            tokens.append(f'{rel}:{st_info.st_dev}:{st_info.st_ino}:'
                          f'{st_info.st_mtime_ns}:{st_info.st_ctime_ns}:{st_info.st_size}')
        except (FileNotFoundError, NotADirectoryError):
            tokens.append(f'{rel}:absent')
            incomplete.append(f'{rel}:vanished')
            continue
        except OSError as err:
            tokens.append(f'{rel}:inaccessible:{type(err).__name__}')
            incomplete.append(f'{rel}:inaccessible')
            continue
        if is_sub:
            raw_children = []
            sub_truncated = False
            try:
                with os.scandir(entry.path) as sub_it:
                    for ch in sub_it:
                        if total_enumerated >= cap:
                            sub_truncated = True
                            break
                        total_enumerated += 1
                        if not ch.name.startswith('.'):
                            raw_children.append(ch)
            except (FileNotFoundError, NotADirectoryError):
                incomplete.append(f'{rel}:vanished')
                continue
            except OSError:
                incomplete.append(f'{rel}:inaccessible')
                continue
            if sub_truncated and f'{prefix}:truncated' not in incomplete:
                incomplete.append(f'{prefix}:truncated')
            raw_children.sort(key=lambda ch: ch.name)
            for child in raw_children:
                crel = f'{rel}/{child.name}'
                try:
                    child_is_dir = child.is_dir(follow_symlinks=False)
                except OSError:
                    incomplete.append(f'{crel}:inaccessible')
                    continue
                if child_is_dir:
                    incomplete.append(f'{crel}:nested-dir')
                    continue
                if suffix and not child.name.endswith(suffix):
                    continue
                try:
                    cst = child.stat(follow_symlinks=True)
                    tokens.append(f'{crel}:{cst.st_dev}:{cst.st_ino}:'
                                  f'{cst.st_mtime_ns}:{cst.st_ctime_ns}:{cst.st_size}')
                except (FileNotFoundError, NotADirectoryError):
                    tokens.append(f'{crel}:absent')
                    incomplete.append(f'{crel}:vanished')
                except OSError as err:
                    tokens.append(f'{crel}:inaccessible:{type(err).__name__}')
                    incomplete.append(f'{crel}:inaccessible')
            if sub_truncated:
                break
    return tokens, incomplete


def _default_orca_db() -> pathlib.Path:
    try:
        from om_work import live_feed
        expected_import = _DEFAULT_HOME_AT_IMPORT / '.config/orca/orchestration.db'
        if pathlib.Path(live_feed.ORCA_DB_PATH) != expected_import:
            return pathlib.Path(live_feed.ORCA_DB_PATH)
    except Exception:
        pass
    return c.HOME / '.config/orca/orchestration.db'


def _default_roster_path(*, publish_path: pathlib.Path | None = None,
                         monitor_dir: pathlib.Path | None = None) -> pathlib.Path:
    if publish_path is not None and pathlib.Path(publish_path) != PUBLISH_PATH:
        return pathlib.Path(publish_path).with_name('roster.json')
    if monitor_dir is not None and pathlib.Path(monitor_dir) != (c.VAR / 'monitor'):
        return pathlib.Path(monitor_dir) / 'roster.json'
    return PUBLISH_DIR / 'roster.json'


def _default_previews_root() -> pathlib.Path:
    from om_browser_ui import previews

    if pathlib.Path(previews.LOCAL_REG) != _DEFAULT_LOCAL_REG_AT_IMPORT:
        return pathlib.Path(previews.LOCAL_REG)
    return pathlib.Path(c.LOCAL_REG)


def _default_monitor_findings_path(*, publish_path: pathlib.Path | None = None,
                                   monitor_dir: pathlib.Path | None = None) -> pathlib.Path:
    from om_browser_ui import system_view

    if pathlib.Path(system_view.MONITOR_FINDINGS_PATH) != _DEFAULT_MONITOR_FINDINGS_PATH:
        return pathlib.Path(system_view.MONITOR_FINDINGS_PATH)
    if publish_path is not None and pathlib.Path(publish_path) != PUBLISH_PATH:
        return pathlib.Path(publish_path).with_name('monitor-findings.json')
    if monitor_dir is not None and pathlib.Path(monitor_dir) != (c.VAR / 'monitor'):
        return pathlib.Path(monitor_dir) / 'monitor-findings.json'
    return PUBLISH_DIR / 'monitor-findings.json'


def _read_previews_count(previews_root: pathlib.Path | None = None, *, now: float | None = None) -> int | None:
    """Return validated local preview count matching the Previews tab, or None when unknown/partial."""
    from om_browser_ui import previews

    root = _default_previews_root() if previews_root is None else pathlib.Path(previews_root)
    moment = (
        dt.datetime.fromtimestamp(float(now), dt.timezone.utc)
        if now is not None
        else c.iso_now()
    )
    snap = previews.read_registry(root, now=moment)
    if not isinstance(snap, dict) or snap.get('available') is not True:
        return None
    if snap.get('truncated') is True or (snap.get('omitted') or 0) > 0 or (snap.get('failed_count') or 0) > 0:
        return None
    count = snap.get('count')
    return count if type(count) is int and count >= 0 else None


def _is_actionable_system_finding(item: dict) -> bool:
    """Match System tab's 'Needs a look' filter (kit/browser/ui/static/om-system.js)."""
    level = item.get('level')
    if level in ('PASS', 'DEFERRED'):
        return False
    if item.get('key') == 'dev/pressure:memory' and item.get('sustained') is False:
        return False
    return True


def _read_system_count(findings_path: pathlib.Path | None = None, *, now: float | None = None,
                       publish_path: pathlib.Path | None = None,
                       monitor_dir: pathlib.Path | None = None) -> tuple[int | None, float | None]:
    """Return validated System 'Needs a look' count and freshness deadline, or (None, None)."""
    from om_browser_ui import system_view

    target = (
        pathlib.Path(findings_path)
        if findings_path is not None
        else _default_monitor_findings_path(publish_path=publish_path, monitor_dir=monitor_dir)
    )
    parsed = system_view.read_monitor_findings(target, now=now, include_fresh_until=True)
    if (not isinstance(parsed, dict) or parsed.get('available') is not True
            or parsed.get('status') != 'complete' or parsed.get('incomplete') is True
            or (parsed.get('omitted') or 0) > 0):
        return None, None
    items = parsed.get('items')
    if not isinstance(items, list) or not items:
        return None, None
    count = sum(1 for item in items if isinstance(item, dict) and _is_actionable_system_finding(item))
    return count, parsed['fresh_until']


def _previews_fingerprint_tokens(directory: pathlib.Path, *,
                                 max_entries: int = DIR_SCAN_MAX_ENTRIES) -> tuple[list[str], list[str]]:
    """Bounded lstat fingerprint of the local preview registry (never follows symlinks)."""
    tok, inc = _stat_token_checked(directory, label='previews', follow_symlinks=False)
    tokens = [tok]
    incomplete: list[str] = []
    if inc is not None:
        incomplete.append(inc)
        return tokens, incomplete
    if tok.endswith(':absent'):
        return tokens, incomplete
    try:
        st_info = directory.lstat()
    except FileNotFoundError:
        return ['previews:absent'], []
    except OSError:
        incomplete.append('previews:inaccessible')
        return tokens, incomplete
    if not stat.S_ISDIR(st_info.st_mode):
        tokens.append(f'previews:non-dir:{st_info.st_mode}')
        return tokens, incomplete
    cap = max(1, int(max_entries))
    matched = []
    enumerated = 0
    truncated = False
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if enumerated >= cap:
                    truncated = True
                    break
                enumerated += 1
                if not entry.name.endswith('.json'):
                    continue
                matched.append(entry)
    except (FileNotFoundError, NotADirectoryError):
        incomplete.append('previews:vanished')
        return tokens, incomplete
    except OSError:
        incomplete.append('previews:inaccessible')
        return tokens, incomplete
    if truncated:
        incomplete.append('previews:truncated')
    matched.sort(key=lambda e: e.name)
    for entry in matched:
        try:
            est = entry.stat(follow_symlinks=False)
            tokens.append(f'previews/{entry.name}:{est.st_dev}:{est.st_ino}:'
                          f'{est.st_mode}:{est.st_mtime_ns}:{est.st_ctime_ns}:{est.st_size}')
        except (FileNotFoundError, NotADirectoryError):
            tokens.append(f'previews/{entry.name}:absent')
            incomplete.append(f'previews/{entry.name}:vanished')
        except OSError as err:
            tokens.append(f'previews/{entry.name}:inaccessible:{type(err).__name__}')
            incomplete.append(f'previews/{entry.name}:inaccessible')
    return tokens, incomplete


def _lab_status_tokens(max_entries: int) -> tuple[list[str], list[str]]:
    """Fingerprint direct native Lab status directories without reading seat receipts."""
    from om_coordinator_launch import analyst_workspace_status_root

    prefix = 'lab-status'
    incomplete: list[str] = []
    tokens: list[str] = []
    root_token = prefix
    cap = max(1, int(max_entries))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    directory = None
    try:
        directory = os.open('/', flags)
        try:
            for part in analyst_workspace_status_root().parts[1:]:
                child = os.open(part, flags, dir_fd=directory)
                os.close(directory)
                directory = child
        except FileNotFoundError:
            return [f'{prefix}:absent'], []
        before = os.fstat(directory)
        root_token = f'{prefix}:{before.st_dev}:{before.st_ino}:{before.st_uid}:{before.st_mode}'
        with os.scandir(directory) as entries:
            for i, entry in enumerate(entries):
                if i >= cap:
                    incomplete.append(f'{prefix}:truncated')
                    break
                if re.fullmatch(r'ws-[0-9a-f]{32}', entry.name) is None:
                    continue
                label = f'{prefix}/{entry.name}'
                try:
                    info = os.stat(entry.name, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    incomplete.append(f'{label}:vanished')
                    continue
                except OSError:
                    incomplete.append(f'{label}:inaccessible')
                    continue
                if stat.S_ISDIR(info.st_mode):
                    tokens.append(f'{label}:{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}:{info.st_ctime_ns}')
        after = os.fstat(directory)
        if (before.st_mtime_ns, before.st_ctime_ns) != (after.st_mtime_ns, after.st_ctime_ns):
            incomplete.append(f'{prefix}:changed')
    except OSError:
        incomplete.append(f'{prefix}:inaccessible')
    finally:
        if directory is not None:
            os.close(directory)
    return [root_token, *sorted(tokens)], incomplete


def _input_fingerprint_parts(store=None, *, pod_dir=None, monitor_dir=None, pod_config=None,
                             orca_db=None, roster_path=None, publish_path=None,
                             release_file=None, release_receipt=None,
                             previews_root=None, monitor_findings_path=None,
                             extra_paths=(), now: float | None = None,
                             slow_inputs: inputs.CacheSnapshot | None = None,
                             max_entries: int | None = None,
                             pod_direct_max: int | None = None,
                             pod_max_repos: int | None = None,
                             pod_max_files: int | None = None) -> tuple[list[str], dict[str, str], list[str]]:
    """Authoritative local input fingerprint (zero subprocesses, zero SQLite connections).

    Covers bounded real files and generations for:
      - Admin store (`state.json`, `board.json`, `steps.json`, `watch.json`, `roles/`, `ops/`,
        `owner-requests/`, `requests/`, `orca-resume/`)
      - Pod state (bounded direct files under `pod_dir` and `objectives/<repo>/*.jsonl`) and `pod/config.yaml`
      - Existing bounded Orca live worker/route producer (`roster.json`, filtering volatile `said`/`said_at`;
        zero root SQLite connection and zero `-shm` creation)
      - Direct native Lab status directory metadata for atomic seat receipt updates
      - The Telegram threads with overdue Director follow-ups (IDs only)
      - Installed dev release (`release.json`) and release update receipt (`release-update-status.json`)
      - Local calendar day for daily statistics
      - Content and effective freshness of the atomic slow-inputs cache (`om-inputs-cache.json`)
        and observed Orca Usage quota cache/history
        (excluding unrelated monitor `state.json` sweep updates)

    Returns `(non_quota_tokens, quota_tokens, incomplete_reasons)`. Any non-empty `incomplete_reasons`
    (missing/inaccessible/malformed/truncated metadata or capped/inaccessible scan) refuses authoritative skip.
    """
    from om_admin_store import StoreError
    from om_telegram_results import FOLLOW_UP_READ_GAP, ResultStore
    import om_orca_quota as oq

    # Republish a still-fresh pre-queue, pre-waits, or pre-tab-counts Board on the first producer pass after an upgrade.
    tokens = ['board:pod-queue-coverage', 'board:pod-waits-v1', 'board:owner-wait-answer-v1', 'board:tab-counts-v1']
    incomplete: list[str] = []
    eff_max_entries = DIR_SCAN_MAX_ENTRIES if max_entries is None else max_entries
    eff_pod_direct_max = POD_DIRECT_FILES_MAX if pod_direct_max is None else pod_direct_max
    eff_pod_max_repos = POD_OBJECTIVES_MAX_REPOS if pod_max_repos is None else pod_max_repos
    eff_pod_max_files = POD_OBJECTIVES_MAX_FILES if pod_max_files is None else pod_max_files

    def add_stat(path: pathlib.Path, label: str) -> None:
        tok, inc = _stat_token_checked(path, label=label)
        tokens.append(tok)
        if inc is not None:
            incomplete.append(inc)

    if store is not None:
        root = pathlib.Path(store.root)
        for rel in ('state.json', 'board.json', 'steps.json', 'watch.json'):
            add_stat(root / rel, 'store:' + rel)
        add_stat(root / 'telegram-results' / 'plan-so-far-posts.json', 'store:plan-so-far-posts')
        try:
            overdue = ResultStore(root / 'telegram-results').overdue_follow_ups(time.time() if now is None else now)
        except (OSError, ValueError, StoreError):
            incomplete.append(FOLLOW_UP_READ_GAP)
        else:
            tokens.append(f'store:owed-follow-ups:{sorted(overdue.values())}')
        for rel in ('roles', 'ops', 'owner-requests', 'requests', 'orca-resume'):
            dtoks, dinc = _scan_dir_tokens_checked(root / rel, 'store:' + rel, max_entries=eff_max_entries)
            tokens.extend(dtoks)
            incomplete.extend(dinc)

    lab_tokens, lab_incomplete = _lab_status_tokens(eff_max_entries)
    tokens.extend(lab_tokens)
    incomplete.extend(lab_incomplete)

    pdir = pathlib.Path(pod_dir) if pod_dir is not None else c.HOME / '.local/state/pod'
    pdir_tok, pdir_inc = _stat_token_checked(pdir, label='pod-dir')
    tokens.append(pdir_tok)
    if pdir_inc is not None:
        incomplete.append(pdir_inc)
    elif not pdir_tok.endswith(':absent'):
        try:
            is_pdir = pdir.is_dir()
        except OSError:
            is_pdir = False
            incomplete.append('pod-dir:inaccessible')
        else:
            if not is_pdir:
                incomplete.append('pod-dir:not-a-directory')
        if is_pdir:
            dcap = max(1, int(eff_pod_direct_max))
            direct_files = []
            enumerated = 0
            truncated = False
            try:
                with os.scandir(pdir) as it:
                    for entry in it:
                        if enumerated >= dcap:
                            truncated = True
                            break
                        enumerated += 1
                        if entry.name.startswith('.'):
                            continue
                        try:
                            if entry.is_file(follow_symlinks=True):
                                direct_files.append(entry)
                        except OSError:
                            incomplete.append(f'pod-file/{entry.name}:inaccessible')
            except (FileNotFoundError, NotADirectoryError):
                direct_files = []
                incomplete.append('pod-dir:vanished')
            except OSError:
                direct_files = []
                incomplete.append('pod-dir:inaccessible')
            if truncated:
                incomplete.append('pod-dir:truncated')
            direct_files.sort(key=lambda e: e.name)
            for entry in direct_files:
                try:
                    st_info = entry.stat(follow_symlinks=True)
                    tokens.append(f'pod-file/{entry.name}:{st_info.st_dev}:{st_info.st_ino}:'
                                  f'{st_info.st_mtime_ns}:{st_info.st_ctime_ns}:{st_info.st_size}')
                except (FileNotFoundError, NotADirectoryError):
                    tokens.append(f'pod-file/{entry.name}:absent')
                    incomplete.append(f'pod-file/{entry.name}:vanished')
                except OSError as err:
                    tokens.append(f'pod-file/{entry.name}:inaccessible:{type(err).__name__}')
                    incomplete.append(f'pod-file/{entry.name}:inaccessible')

    otoks, oinc = _scan_dir_tokens_checked(
        pdir / 'objectives', 'pod-objectives', suffix='.jsonl', recursive=True,
        max_entries=eff_pod_max_files, max_dirs=eff_pod_max_repos,
    )
    tokens.extend(otoks)
    incomplete.extend(oinc)

    pcfg = pathlib.Path(pod_config) if pod_config is not None else c.HOME / '.config/pod/config.yaml'
    add_stat(pcfg, 'pod-config')

    odb = pathlib.Path(orca_db) if orca_db is not None else _default_orca_db()
    mdir = pathlib.Path(monitor_dir) if monitor_dir is not None else c.VAR / 'monitor'
    rpath = (pathlib.Path(roster_path) if roster_path is not None
             else _default_roster_path(publish_path=publish_path, monitor_dir=mdir))
    roster_tok, roster_inc = wake.roster_metadata_token(rpath, orca_db=odb)
    tokens.append(roster_tok)
    if roster_inc is not None:
        incomplete.append(roster_inc)

    rel_file = pathlib.Path(release_file) if release_file is not None else (c.INSTALLED / c.RELEASE_FILE)
    rel_receipt = (pathlib.Path(release_receipt) if release_receipt is not None
                   else (c.VAR / 'release-update-status.json'))
    add_stat(rel_file, 'release:installed')
    add_stat(rel_receipt, 'release:update-status')
    now = time.time() if now is None else now
    tokens.append('day:' + dt.datetime.fromtimestamp(now, display_tz()).date().isoformat())
    proot = _default_previews_root() if previews_root is None else pathlib.Path(previews_root)
    ptoks, pinc = _previews_fingerprint_tokens(proot, max_entries=eff_max_entries)
    tokens.extend(ptoks)
    incomplete.extend(pinc)
    mf_path = (pathlib.Path(monitor_findings_path) if monitor_findings_path is not None
               else _default_monitor_findings_path(publish_path=publish_path, monitor_dir=mdir))
    mf_tok, mf_inc = _stat_token_checked(mf_path, label='monitor-findings', follow_symlinks=False)
    tokens.append(mf_tok)
    if mf_inc is not None:
        incomplete.append(mf_inc)
    sys_count, _sys_until = _read_system_count(mf_path, now=now)
    tokens.append(f'monitor-findings:state:{"fresh" if sys_count is not None else "unavailable"}')
    slow = inputs.load_checked(mdir) if slow_inputs is None else slow_inputs
    slow_label = 'monitor:' + inputs.CACHE_NAME
    tokens.append(f'{slow_label}:{slow.signature.token(now)}')
    if slow.issue not in (None, 'absent'):
        incomplete.append(f'{slow_label}:{slow.issue}')
    for path in extra_paths:
        p = pathlib.Path(path)
        add_stat(p, 'extra:' + str(p))
    quota = {name: oq.record_token(mdir / name) for name in (oq.CACHE_NAME, oq.HISTORY_NAME)}
    return tokens, quota, incomplete


def _hash_fingerprint_tokens(tokens: list[str]) -> str:
    return 'sha256:' + hashlib.sha256('\n'.join(tokens).encode()).hexdigest()


def input_fingerprint(store=None, *, pod_dir=None, monitor_dir=None, pod_config=None,
                      orca_db=None, roster_path=None, publish_path=None,
                      previews_root=None, monitor_findings_path=None, extra_paths=()) -> str:
    """Fingerprint local records and quota observations without subprocesses or SQLite connections."""
    non_quota, quota, incomplete = _input_fingerprint_parts(
        store, pod_dir=pod_dir, monitor_dir=monitor_dir, pod_config=pod_config,
        orca_db=orca_db, roster_path=roster_path, publish_path=publish_path,
        previews_root=previews_root, monitor_findings_path=monitor_findings_path,
        extra_paths=extra_paths,
    )
    digest = _hash_fingerprint_tokens(non_quota + list(quota.values()))
    return ('incomplete:' + digest) if incomplete else digest


def _owner_gid() -> int | None:
    try:
        return pwd.getpwnam(c.OWNER).pw_gid
    except KeyError:
        return None


def _atomic_publish(path: pathlib.Path, payload: dict) -> str:
    """Publish `om.json` atomically as 0640, with a root:j3w1 0750 directory when root (FB-13)."""
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    gid = _owner_gid() if os.geteuid() == 0 else None
    if gid is not None:
        os.chown(parent, 0, gid)
        os.chmod(parent, 0o750)
    data = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
    etag = '"' + hashlib.sha256(data).hexdigest()[:32] + '"'
    tmp = parent / ('.' + path.name + f'.tmp.{os.getpid()}')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o640)
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(data)
            fh.flush()
            if gid is not None:
                os.fchown(fh.fileno(), 0, gid)
            os.fchmod(fh.fileno(), 0o640)
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return etag


def _load_cache(cache_path: pathlib.Path) -> dict:
    try:
        data = json.loads(cache_path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(cache_path: pathlib.Path, cache: dict) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_name('.' + cache_path.name + f'.tmp.{os.getpid()}')
        tmp.write_text(json.dumps(cache, sort_keys=True), encoding='utf-8')
        os.replace(tmp, cache_path)
    except OSError:
        pass


def _enrich_payload_agents(payload: dict) -> None:
    """Guarantee explicit `agent`, `model`, `effort`, `pool` on every agent row in board & tabs (FB-19)."""
    board = payload.get('board')
    if isinstance(board, dict) and isinstance(board.get('agents'), list):
        board['agents'] = [enrich_agent_row(r) if isinstance(r, dict) else r for r in board['agents']]
    tabs = payload.get('tabs')
    if isinstance(tabs, dict):
        ag_tab = tabs.get('agents')
        if isinstance(ag_tab, dict) and isinstance(ag_tab.get('agents'), list):
            ag_tab['agents'] = [enrich_agent_row(r) if isinstance(r, dict) else r for r in ag_tab['agents']]


_READBACK_AGE_SAMPLE = 99999999.9
_READBACK_HEADROOM = len(json.dumps({'stale': False, 'age_s': _READBACK_AGE_SAMPLE}))


def _readback_growth(section: dict, *, compact: bool = False) -> int:
    """Bytes readback can add apart from the age and stale fields."""
    from om_work import board as ob

    build = section.get('build')
    if isinstance(build, list):
        build = build[0] if build else None
    if not isinstance(build, dict):
        return 0
    return (ob._bound_step_growth(section, ob._bound_step_ids(build))
            + max(ob._release_history_growth(build, compact=compact),
                  _usage_readback_growth(build.get('usage'), compact=compact)))


def _append_build_gap(section: dict | None, gap: str, *, budget: int | None = None, compact: bool = False) -> None:
    """Append a deduplicated reading gap to `section['build']`, honoring `budget` with readback fields if set."""
    if not gap or not isinstance(section, dict):
        return
    build = section.get('build')
    if isinstance(build, list) and build and isinstance(build[0], dict):
        target = build[0]
        gaps = list(target.get('gaps')) if isinstance(target.get('gaps'), list) else []
        if gap in gaps:
            return
        updated = dict(target, gaps=[*gaps, gap])
        if budget is not None:
            from om_work import board as ob
            probe = {**section, 'build': [dict(updated, stale=False, age_s=_READBACK_AGE_SAMPLE), *build[1:]]}
            if ob._wire(probe, compact=compact) + _readback_growth(probe, compact=compact) > budget:
                return
        build[0] = updated
    elif isinstance(build, dict):
        gaps = list(build.get('gaps')) if isinstance(build.get('gaps'), list) else []
        if gap in gaps:
            return
        updated = dict(build, gaps=[*gaps, gap])
        if budget is not None:
            from om_work import board as ob
            probe = {**section, 'build': dict(updated, stale=False, age_s=_READBACK_AGE_SAMPLE)}
            if ob._wire(probe, compact=compact) + _readback_growth(probe, compact=compact) > budget:
                return
        section['build'] = updated


def _fit_sleeping_for_budget(section: dict, sleeping: dict, budget: int, *, compact: bool, mirror: bool) -> dict | None:
    """Fit one sleeping-work ledger copy into `section['build']` within `budget` readback wire bytes."""
    from om_work import board as ob

    build = section.get('build')
    if isinstance(build, list) and build and isinstance(build[0], dict):
        probe_base = {**section, 'build': [dict(build[0]), *build[1:]]}
        target_build = probe_base['build'][0]
    elif isinstance(build, dict):
        probe_base = {**section, 'build': dict(build)}
        target_build = probe_base['build']
    else:
        return None
    target_build.pop('sleeping_work', None)
    if mirror:
        probe_base.pop('sleeping_work', None)
    # Account for live readback fields (`stale`, `age_s`) injected by `read_published()`.
    target_build['stale'] = False
    target_build['age_s'] = _READBACK_AGE_SAMPLE
    budget -= _readback_growth(probe_base, compact=compact)
    if ob._wire(probe_base, compact=compact) >= budget:
        return None

    def fits(candidate):
        target_build['sleeping_work'] = candidate
        if mirror:
            probe_base['sleeping_work'] = candidate
        return ob._wire(probe_base, compact=compact) <= budget

    if fits(sleeping):
        return sleeping
    rows = sleeping.get('rows')
    if not isinstance(rows, list):
        return None
    skeleton = {k: v for k, v in sleeping.items() if k != 'rows'}
    skeleton['rows'] = []
    if not fits(skeleton):
        return None
    lo, hi = 0, len(rows)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(dict(skeleton, rows=rows[:mid])):
            lo = mid
        else:
            hi = mid - 1
    return dict(skeleton, rows=rows[:lo])


def _attach_sleeping_work(section: dict | None, sleeping: dict | None, *,
                          budget: int | None = None, overwrite: bool = True, compact: bool = False,
                          mirror: bool = False) -> None:
    """Attach `sleeping_work` onto `section['build']` (list[0] or dict) as consumed by Workboard."""
    if not isinstance(section, dict) or not isinstance(sleeping, dict):
        return
    build = section.get('build')
    target = (build[0] if build else None) if isinstance(build, list) else build
    if not isinstance(target, dict) or not overwrite and 'sleeping_work' in target:
        return
    fitted = sleeping if budget is None else _fit_sleeping_for_budget(section, sleeping, budget,
                                                                    compact=compact, mirror=mirror)
    if fitted is None:
        return
    updated = dict(target, sleeping_work=fitted)
    if isinstance(build, list):
        build[0] = updated
    else:
        section['build'] = updated
    if mirror:
        section['sleeping_work'] = fitted


def _attach_tab_counts(section: dict | None, *, previews_count: int | None = None,
                       system_count: int | None = None, budget: int | None = None,
                       compact: bool = False) -> bool:
    """Attach validated `previews_count` / `system_count` onto `section['build']` within `budget`."""
    if not isinstance(section, dict):
        return False
    build = section.get('build')
    target = (build[0] if build else None) if isinstance(build, list) else build
    if not isinstance(target, dict) or target.get('stale') is True:
        return False
    updated = dict(target)
    changed = False
    attached_system = False
    for key, value in (('previews_count', previews_count), ('system_count', system_count)):
        if type(value) is not int or value < 0:
            continue
        candidate = dict(updated, **{key: value})
        if budget is not None:
            from om_work import board as ob
            probe_build = dict(candidate, stale=False, age_s=_READBACK_AGE_SAMPLE)
            probe = (
                {**section, 'build': [probe_build, *build[1:]]}
                if isinstance(build, list)
                else {**section, 'build': probe_build}
            )
            if ob._wire(probe, compact=compact) + _readback_growth(probe, compact=compact) > budget:
                continue
        updated = candidate
        changed = True
        if key == 'system_count':
            attached_system = True
    if changed:
        if isinstance(build, list):
            build[0] = updated
        else:
            section['build'] = updated
    return attached_system


def _nonneg_int(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _usage_tab_badge(usage: dict | None) -> dict | None:
    """Compact provider badge for the shared Workboard Usage tab count (#997)."""
    if not isinstance(usage, dict):
        return None
    providers = usage.get('providers')
    if not isinstance(providers, list):
        return None
    claude = next((p for p in providers if isinstance(p, dict) and p.get('provider') == 'claude'), None)
    if claude is not None:
        selected = claude
    else:
        selected = next((
            p for p in providers
            if isinstance(p, dict)
            and p.get('stale') is not True
            and p.get('available') is not False
            and not (isinstance(p.get('weekly'), dict) and p['weekly'].get('expired') is True)
            and type(p.get('used_percent')) in (int, float)
            and 0 <= p['used_percent'] <= 100
        ), None)
    if selected is None:
        return None
    badge = {k: selected[k] for k in ('provider', 'used_percent', 'stale', 'available', 'resets_at', 'fresh_until')
             if selected.get(k) is not None}
    weekly = selected.get('weekly')
    if isinstance(weekly, dict):
        w = {k: weekly[k] for k in ('expired', 'resets_at') if weekly.get(k) is not None}
        if w:
            badge['weekly'] = w
    return {'providers': [badge]}


def _build_fitted_now(page_data: dict, now: float, *, budget: int) -> dict:
    """Build Now via `om_work.board.now_page`, preserving header release rows within `budget`."""
    from om_work import board as ob

    build_list = page_data.get('build')
    if not isinstance(build_list, list) or not build_list or not isinstance(build_list[0], dict):
        return ob.now_page(page_data, now)

    usage = build_list[0].get('usage')
    claude = next((p for p in usage.get('providers', ())
                   if isinstance(p, dict) and p.get('provider') == 'claude'), {}) if isinstance(usage, dict) else {}
    deadlines = {k: claude[k] for k in ('resets_at', 'fresh_until') if claude.get(k) is not None}

    def _project_now(source: dict) -> dict:
        projected = ob.now_page(source, now)
        if projected is not source and deadlines:
            badge = projected['build'][0]['usage']['providers'][0]
            badge.update(deadlines)
        return projected

    def _add_page_omission(gaps: list, name: str, extra: int) -> list:
        if extra <= 0:
            return gaps
        out = list(gaps)
        pat = re.compile(rf'Board page: (\d+) {re.escape(name)} omitted to fit the reply')
        for i, g in enumerate(out):
            match = pat.fullmatch(g) if isinstance(g, str) else None
            if match:
                out[i] = f'Board page: {int(match.group(1)) + extra} {name} omitted to fit the reply'
                return out
        out.append(f'Board page: {extra} {name} omitted to fit the reply')
        return out

    def _source_copy(work_rows, catalog_rows, *, catalog_omitted: int = 0, extra_work_omitted: int = 0,
                     folded_rows=None, extra_folded_omitted: int = 0) -> dict:
        b0 = dict(build_list[0])
        if isinstance(b0.get('gaps'), list):
            b0['gaps'] = list(b0['gaps'])
        if catalog_rows is not None:
            b0['release_rows'] = list(catalog_rows)
            if catalog_omitted > 0:
                b0['release_rows_omitted'] = catalog_omitted
                gaps = list(b0.get('gaps') or ())
                gap = 'Release catalog: rows omitted to fit the reply'
                if gap not in gaps:
                    gaps.append(gap)
                b0['gaps'] = gaps
            else:
                b0.pop('release_rows_omitted', None)
                if isinstance(b0.get('gaps'), list):
                    b0['gaps'] = [g for g in b0['gaps'] if g != 'Release catalog: rows omitted to fit the reply']
        elif catalog_omitted > 0 and isinstance(b0.get('release_rows'), list):
            b0['release_rows_omitted'] = catalog_omitted
            gaps = list(b0.get('gaps') or ())
            gap = 'Release catalog: rows omitted to fit the reply'
            if gap not in gaps:
                gaps.append(gap)
            b0['gaps'] = gaps
        if folded_rows is not None:
            b0['folded_operations'] = list(folded_rows)
        if extra_folded_omitted > 0:
            b0['gaps'] = _add_page_omission(list(b0.get('gaps') or ()), 'folded role operations', extra_folded_omitted)
        if extra_work_omitted > 0:
            b0['gaps'] = _add_page_omission(list(b0.get('gaps') or ()), 'work', extra_work_omitted)
        return {**page_data, 'work': work_rows, 'build': [b0, *build_list[1:]]}

    def _fits_now(source: dict) -> dict | None:
        projected = _project_now(source)
        if projected is source:
            return None
        return projected if ob._wire(projected) + _readback_growth(projected) <= budget else None

    work_all = list(page_data.get('work') or ())
    catalog_work = build_list[0].get('release_rows') if isinstance(build_list[0].get('release_rows'), list) else None
    base_omitted = _nonneg_int(build_list[0].get('release_rows_omitted')) or 0
    if isinstance(catalog_work, list):
        catalog_total = len(catalog_work) + base_omitted
        initial_omitted = base_omitted
    else:
        catalog_total = 0
        initial_omitted = 0

    fitted = _fits_now(_source_copy(work_all, None, catalog_omitted=initial_omitted))
    if fitted is not None:
        return fitted

    folded_all = (list(build_list[0].get('folded_operations'))
                  if isinstance(build_list[0].get('folded_operations'), list) else None)
    kept_folded = None
    folded_omitted = 0
    if folded_all:
        best_folded = _fits_now(_source_copy(
            work_all, None, catalog_omitted=initial_omitted,
            folded_rows=[], extra_folded_omitted=len(folded_all),
        ))
        if best_folded is not None:
            lo, hi = 0, len(folded_all)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                cand = _source_copy(
                    work_all, None, catalog_omitted=initial_omitted,
                    folded_rows=folded_all[:mid], extra_folded_omitted=len(folded_all) - mid,
                )
                res = _fits_now(cand)
                if res is not None:
                    best_folded = res
                    lo = mid
                else:
                    hi = mid - 1
            return best_folded
        kept_folded = []
        folded_omitted = len(folded_all)

    seed_catalog = catalog_work
    catalog_omitted = initial_omitted
    if isinstance(catalog_work, list) and catalog_work:
        lo, hi = 0, len(catalog_work)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            cand = _source_copy(
                work_all, catalog_work[:mid], catalog_omitted=catalog_total - mid,
                folded_rows=kept_folded, extra_folded_omitted=folded_omitted,
            )
            if _fits_now(cand) is not None:
                lo = mid
            else:
                hi = mid - 1
        seed_catalog = catalog_work[:lo]
        catalog_omitted = catalog_total - lo
        fitted = _fits_now(_source_copy(
            work_all, seed_catalog, catalog_omitted=catalog_omitted,
            folded_rows=kept_folded, extra_folded_omitted=folded_omitted,
        ))
        if fitted is not None:
            return fitted

    now_indices = [
        i for i, r in enumerate(work_all)
        if isinstance(r, dict)
        and not re.match(r'^(page-)?gap:', str(r.get('id') or ''))
        and ('done' if r.get('disposition') == 'superseded' else r.get('stage')) in ('working', 'idle', 'paused', 'you')
    ]
    if now_indices:
        lo, hi = 0, len(now_indices)
        best = None
        while lo < hi:
            mid = (lo + hi + 1) // 2
            drop_set = set(now_indices[mid:])
            trimmed_work = [r for i, r in enumerate(work_all) if i not in drop_set]
            cand = _source_copy(
                trimmed_work, seed_catalog,
                catalog_omitted=catalog_omitted, extra_work_omitted=len(drop_set),
                folded_rows=kept_folded, extra_folded_omitted=folded_omitted,
            )
            res = _fits_now(cand)
            if res is not None:
                best = res
                lo = mid
            else:
                hi = mid - 1
        if best is None:
            drop_set = set(now_indices)
            trimmed_work = [r for i, r in enumerate(work_all) if i not in drop_set]
            best = _fits_now(_source_copy(
                trimmed_work, seed_catalog,
                catalog_omitted=catalog_omitted, extra_work_omitted=len(drop_set),
                folded_rows=kept_folded, extra_folded_omitted=folded_omitted,
            ))
        if best is not None:
            return best
    projected = _project_now(page_data)
    if projected is not page_data and ob._wire(projected) + _readback_growth(projected) > budget:
        projected['build'][0].pop('usage', None)
    return projected


_UNSET = object()
_STANDING_ROLES = frozenset({'director', 'lead', 'concierge'})
_POD_DETAIL_WORKTREE_RE = re.compile(
    r'^Pod 0\.22 objective \S+ in (~/worktrees/[A-Za-z0-9][A-Za-z0-9_.-]{0,95}/[A-Za-z0-9][A-Za-z0-9_.-]{0,95})\Z',
)
_WORK_ISSUE_ID_RE = re.compile(r'^([A-Za-z0-9][A-Za-z0-9_.-]{0,95})#([1-9][0-9]{0,8})\Z')


def _read_status_board(root: pathlib.Path, admin) -> dict | None:
    """Read the existing unfitted `om-status.json` board section once if present."""
    import om_admin_store as st_store

    candidates = [root / 'om-status.json']
    store = getattr(admin, 'store', None)
    store_root = getattr(store, 'root', None)
    if store_root is not None:
        alt = pathlib.Path(store_root).parent / 'monitor' / 'om-status.json'
        if alt != candidates[0]:
            candidates.append(alt)
    for path in candidates:
        try:
            doc = st_store.read_json(path)
        except (OSError, ValueError, st_store.StoreError):
            continue
        board = doc.get('board') if isinstance(doc, dict) else None
        if isinstance(board, dict) and isinstance(board.get('work'), list):
            return board
    return None


def _full_open_worktrees(root: pathlib.Path, admin, page_data: dict, *,
                         status_board=_UNSET) -> set[str]:
    """Collect live worktree bindings from the full unfitted status snapshot before display fitting."""
    open_wts: set[str] = set()
    board = _read_status_board(root, admin) if status_board is _UNSET else status_board
    if isinstance(board, dict):
        for row in board.get('work') or ():
            if isinstance(row, dict) and isinstance(row.get('worktree'), str) and row['worktree']:
                open_wts.add(row['worktree'])
    for row in (page_data.get('work') or ()) if isinstance(page_data, dict) else ():
        if isinstance(row, dict) and isinstance(row.get('worktree'), str) and row['worktree']:
            open_wts.add(row['worktree'])
    return open_wts


def _worktree_usage_metadata(status_board: dict | None, page_data: dict | None, home: pathlib.Path, *,
                             stale: bool, agents_tab: dict | None = None) -> dict[str, dict]:
    """Reuse already-loaded Workboard work/detail/agent/role/timeline metadata for Usage attribution."""
    from om_work import token_usage

    def _build_head(doc: dict | None) -> dict | None:
        if not isinstance(doc, dict):
            return None
        pb = doc.get('build')
        if isinstance(pb, list) and pb and isinstance(pb[0], dict):
            return pb[0]
        return pb if isinstance(pb, dict) else None

    b0 = _build_head(page_data)
    standing: set[str] = set()
    for role_source in (
        status_board.get('roles') if isinstance(status_board, dict) else None,
        b0.get('roles') if isinstance(b0, dict) else None,
    ):
        if isinstance(role_source, list):
            for rec in role_source:
                if isinstance(rec, dict) and str(rec.get('role') or '').lower() in _STANDING_ROLES:
                    wt_key = token_usage._worktree_key(rec.get('worktree'), home)
                    if wt_key:
                        standing.add(wt_key)

    work_by_id: dict[str, dict] = {}
    for source in (status_board, page_data):
        if not isinstance(source, dict):
            continue
        for row in source.get('work') or ():
            if not isinstance(row, dict):
                continue
            wid = row.get('id')
            if isinstance(wid, str) and wid.startswith('role:'):
                wt_key = token_usage._worktree_key(row.get('worktree'), home)
                if wt_key:
                    standing.add(wt_key)
                continue
            if isinstance(wid, str) and wid and wid not in work_by_id:
                work_by_id[wid] = row

    for source in (status_board, page_data, agents_tab):
        if not isinstance(source, dict):
            continue
        for agent in source.get('agents') or ():
            if not isinstance(agent, dict):
                continue
            is_standing = (
                str(agent.get('id') or '').startswith('role:')
                or str(agent.get('node') or '').startswith('role:')
                or str(agent.get('role') or '').lower() in _STANDING_ROLES
                or str(agent.get('assigned_role') or '').lower() in _STANDING_ROLES
            )
            if is_standing:
                wt_key = (token_usage._worktree_key(agent.get('path'), home)
                          or token_usage._worktree_key(agent.get('worktree'), home)
                          or token_usage._worktree_key(agent.get('group'), home))
                if wt_key:
                    standing.add(wt_key)

    timeline_by_id: dict[str, dict] = {}
    for tl in (
        status_board.get('timeline') if isinstance(status_board, dict) else None,
        b0.get('timeline') if isinstance(b0, dict) else None,
    ):
        if isinstance(tl, dict) and isinstance(tl.get('work'), dict):
            for wid, entry in tl['work'].items():
                if isinstance(wid, str) and isinstance(entry, dict) and wid not in timeline_by_id:
                    timeline_by_id[wid] = entry

    details_by_id: dict[str, dict] = {}
    if isinstance(status_board, dict):
        for detail in status_board.get('details') or ():
            if isinstance(detail, dict) and isinstance(detail.get('id'), str) and detail['id']:
                details_by_id.setdefault(detail['id'], detail)

    def _has_verified_issue_source(wid: str, row: dict) -> bool:
        if 'issue_why' in row:
            return True
        detail = details_by_id.get(wid)
        if isinstance(detail, dict) and isinstance(detail.get('record'), str) and detail['record'].startswith('GitHub:'):
            return True
        tl = timeline_by_id.get(wid)
        if isinstance(tl, dict):
            for ev in tl.get('events') or ():
                if isinstance(ev, dict) and ev.get('source') == 'github':
                    return True
        return False

    bindings: dict[str, dict] = {}
    ambiguous: set[str] = set()
    work_ids: dict[str, set[str]] = {}
    issue_numbers: dict[str, set[int]] = {}

    def bind(wt_key: str, *, work_id: str | None = None, issue=None, title=None,
             title_verified: bool = False) -> None:
        if wt_key in standing or wt_key == 'os/director':
            return
        wt_repo = wt_key.split('/', 1)[0]
        if isinstance(work_id, str):
            m = _WORK_ISSUE_ID_RE.fullmatch(work_id)
            if m:
                if m.group(1) != wt_repo:
                    return
                if issue is None:
                    issue = int(m.group(2))
        clean_issue = token_usage._clean_issue(issue)
        if work_id:
            work_ids.setdefault(wt_key, set()).add(work_id)
        if clean_issue is not None:
            issue_numbers.setdefault(wt_key, set()).add(clean_issue)
        if wt_key in ambiguous:
            return
        clean_title = (token_usage._clean_title(title, verified=title_verified)
                       if clean_issue is not None else None)
        cur = bindings.get(wt_key)
        if cur is not None:
            if work_id and cur.get('work_id') and cur['work_id'] != work_id:
                ambiguous.add(wt_key)
                bindings.pop(wt_key, None)
                return
            if clean_issue is not None and cur.get('issue') is not None and cur['issue'] != clean_issue:
                ambiguous.add(wt_key)
                bindings.pop(wt_key, None)
                return
        else:
            cur = bindings[wt_key] = {}
        if work_id and 'work_id' not in cur:
            cur['work_id'] = work_id
        if clean_issue is not None and 'issue' not in cur:
            cur['issue'] = clean_issue
        if clean_title is not None and 'title' not in cur:
            cur['title'] = clean_title
            if title_verified:
                cur['title_verified'] = True

    for wid, row in work_by_id.items():
        wt_key = token_usage._worktree_key(row.get('worktree'), home)
        if wt_key:
            bind(wt_key, work_id=wid, issue=row.get('number'), title=row.get('title') or row.get('item'),
                 title_verified=_has_verified_issue_source(wid, row))

    if isinstance(status_board, dict):
        for detail in status_board.get('details') or ():
            if not isinstance(detail, dict):
                continue
            wid = detail.get('id')
            rec = detail.get('record')
            if not isinstance(wid, str) or not wid or not isinstance(rec, str):
                continue
            match = _POD_DETAIL_WORKTREE_RE.fullmatch(rec)
            if not match:
                continue
            wt_key = token_usage._worktree_key(match.group(1), home)
            if not wt_key:
                continue
            row = work_by_id.get(wid) or {}
            bind(wt_key, work_id=wid, issue=row.get('number'), title=row.get('title') or row.get('item'),
                 title_verified=_has_verified_issue_source(wid, row))

    for source in (status_board, page_data):
        if not isinstance(source, dict):
            continue
        for agent in source.get('agents') or ():
            if not isinstance(agent, dict):
                continue
            wt_key = (token_usage._worktree_key(agent.get('group'), home)
                      or token_usage._worktree_key(agent.get('path'), home))
            if not wt_key:
                continue
            issue_ref = agent.get('issue')
            match = _WORK_ISSUE_ID_RE.fullmatch(issue_ref) if isinstance(issue_ref, str) else None
            if not match or match.group(1) != wt_key.split('/', 1)[0]:
                continue
            row = work_by_id.get(issue_ref) or {}
            verified = _has_verified_issue_source(issue_ref, row)
            row_title = row.get('title') or row.get('item')
            title = row_title or agent.get('issue_title')
            bind(wt_key, work_id=issue_ref, issue=int(match.group(2)), title=title,
                 title_verified=bool(verified and row_title))

    out: dict[str, dict] = {wt_key: {'standing': True} for wt_key in standing}
    exact_tasks = {}
    if not stale:
        for wid, entry in timeline_by_id.items():
            row = work_by_id.get(wid, {})
            wt_key = token_usage._worktree_key(entry.get('task_worktree'), home)
            if (row.get('id') == wid and type(row.get('number')) is int
                    and wid == f"{row.get('repo')}#{row['number']}" and wt_key
                    and wt_key.split('/', 1)[0] == row.get('repo')):
                events = entry.get('events')
                if not isinstance(events, list):
                    continue
                opened = [e.get('at') for e in events if isinstance(e, dict)
                          and e.get('source') == 'pod' and e.get('kind') == 'opened']
                if len(opened) == 1:
                    exact_tasks.setdefault(wt_key, []).append((wid, opened[0]))
                    bind(wt_key, work_id=wid, issue=row['number'], title=row.get('title'))
    for wt_key in ambiguous:
        if wt_key not in standing and wt_key != 'os/director':
            out[wt_key] = {'task': True, 'issue_ambiguous': True,
                           'issue_candidates': issue_numbers.get(wt_key, set()),
                           'work_aliases': work_ids.get(wt_key, set())}
    for wt_key, entry in bindings.items():
        meta: dict = {'task': True}
        if 'issue' in entry:
            meta['issue'] = entry['issue']
        if 'title' in entry:
            meta['title'] = entry['title']
            if entry.get('title_verified'):
                meta['title_verified'] = True
        if not stale and 'work_id' in entry:
            tl = timeline_by_id.get(entry['work_id'])
            if (isinstance(tl, dict) and not tl.get('omitted_assignments')
                    and isinstance(tl.get('assignments'), list)):
                meta['assignments'] = tl['assignments']
            exact = exact_tasks.get(wt_key, ())
            if len(exact) == 1 and exact[0][0] == entry['work_id']:
                meta['task_id'], meta['task_opened_at'] = exact[0]
        out[wt_key] = meta
    return out


def _label_historical_usage_worktrees(rows, current, objectives, *, home, owner_uid):
    """Label priced rows from exact Workboard and Pod records, even after delivery."""
    import om_pod_reads as pod
    from om_work import token_usage

    priced = {row['worktree'] for row in rows}
    try:
        records, problems = pod.read_all_objective_logs(objectives, owner_uid=owner_uid)
    except pod.Problem:
        records, problems = (), ()
    incomplete = {problem['namespace'] for problem in problems}
    matches: dict[str, dict[int, set[str]]] = {}
    confirmed_aliases: dict[str, set[str]] = {}
    for record in records:
        source = record['source']
        if not source or source['kind'] != 'issue' or record['namespace'] in incomplete:
            continue
        key = token_usage._worktree_key(record['worktree'], home)
        if key not in priced or record['worktree'] != str(home / 'worktrees' / key):
            continue
        project = key.split('/', 1)[0]
        repo = c.owner_repo(project)
        if (source['repository'] != repo or record['repository'] != repo
                or record['namespace'] != pod.key(repo)):
            continue
        number = token_usage._clean_issue(source['number'])
        if number is None:
            continue
        confirmed_aliases.setdefault(key, set()).update(
            (f'{project}#{number}', f"pod:{project}/{record['objective']}"),
        )
        titles = matches.setdefault(key, {}).setdefault(number, set())
        title = token_usage._clean_title(source.get('title'), verified=True)
        if title:
            titles.add(title)
    for row in rows:
        key = row['worktree']
        meta = current.get(key, {})
        board_issue = meta.get('issue')
        row_issue = row.get('issue')
        bound = matches.get(key, {})
        for number in (board_issue, row_issue, *meta.get('issue_candidates', ())):
            if number is not None:
                bound.setdefault(number, set())
        aliases = meta.get('work_aliases')
        # An issue label can be shared across objectives even when their chronology is ambiguous.
        label_proved = not meta.get('issue_ambiguous') or (
            aliases and aliases <= confirmed_aliases.get(key, set())
        )
        if len(bound) > 1:
            row.pop('issue', None)
            row.pop('title', None)
            row['issues'] = sorted(bound)
        elif len(bound) == 1 and label_proved:
            (number, titles), = bound.items()
            row['issue'] = number
            if board_issue == number and meta.get('title'):
                row['title'] = meta['title']
            elif not row.get('title') and len(titles) == 1:
                row['title'], = titles


def _attach_board_task_usage(page, usage, budget):
    """Fit only task estimates when the Workboard has no room for the entire Usage tab."""
    from om_work import board as ob

    build = page['build'][0]
    timeline = build.get('timeline', {}).get('work', {})
    rows = {row['worktree']: row['task_cost'] for row in usage.get('by_worktree', ())
            if isinstance(row.get('task_cost'), dict)}
    fitted = []
    build['task_usage'] = {'by_worktree': fitted}
    room = budget - ob._wire(page, compact=True) - _READBACK_HEADROOM - _readback_growth(page, compact=True)
    for ident, entry in timeline.items():
        worktree = entry.get('task_worktree')
        cost = rows.get(worktree)
        if cost is None or cost['work_id'] != ident:
            continue
        row = {'worktree': worktree, 'task_cost': cost}
        size = len(json.dumps(row, separators=(',', ':'))) + bool(fitted)
        if size <= room:
            fitted.append(row)
            room -= size
    if not fitted:
        build.pop('task_usage')


def _fit_priority_queue(view, *, field, compact=False, headroom=0, budget=None):
    from om_work import board as ob

    queue = view.get('priority_queue') if isinstance(view, dict) else None
    if not isinstance(queue, dict) or not isinstance(queue.get('rows'), list):
        return
    budget = ob.REPLY_BYTES if budget is None else budget
    rows = list(queue['rows'])
    omitted = queue.get('omitted', 0)
    fitted = {**queue, 'rows': rows, 'omitted': omitted if type(omitted) is int and omitted >= 0 else 0}
    view['priority_queue'] = fitted
    while ob._wire(view, field=field, compact=compact) + headroom > budget:
        if not rows:
            view.pop('priority_queue')
            return
        rows.pop()
        fitted['omitted'] += 1


def _truncate_json_str(text: str, max_json_bytes: int) -> tuple[str, bool]:
    """Truncate `text` so `json.dumps(result)` fits within `max_json_bytes` ASCII bytes."""
    if not isinstance(text, str) or len(json.dumps(text)) <= max_json_bytes:
        return text, False
    suffix = '...'
    if len(json.dumps(suffix)) > max_json_bytes:
        return '', True
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(json.dumps(text[:mid] + suffix)) <= max_json_bytes:
            lo = mid
        else:
            hi = mid - 1
    return (text[:lo] + suffix) if lo > 0 else suffix, True


def _bound_provider_holds(providers, *, reason_max_bytes: int | None,
                          drop_holds: bool = False) -> tuple[list, int]:
    """Return a copy of `providers` with oversized hold reasons/entries bounded, plus trimmed count."""
    if not isinstance(providers, list):
        return providers, 0
    trimmed = 0
    out = []

    def _trim_holds(raw_holds):
        nonlocal trimmed
        if not isinstance(raw_holds, list):
            return raw_holds
        if drop_holds:
            if raw_holds:
                trimmed += len(raw_holds)
            return []
        new_holds = []
        for hold in raw_holds:
            if not isinstance(hold, dict):
                new_holds.append(hold)
                continue
            nh = dict(hold)
            reason = nh.get('reason')
            if isinstance(reason, str) and reason:
                if reason_max_bytes == 0:
                    nh['reason'] = None
                    trimmed += 1
                elif reason_max_bytes is not None:
                    bounded, changed = _truncate_json_str(reason, reason_max_bytes)
                    if changed:
                        nh['reason'] = bounded
                        trimmed += 1
            new_holds.append(nh)
        return new_holds

    for prov in providers:
        if not isinstance(prov, dict):
            out.append(prov)
            continue
        np = dict(prov)
        if 'holds' in np:
            np['holds'] = _trim_holds(np.get('holds'))
        pools = np.get('pools')
        if isinstance(pools, dict):
            new_pools = {}
            for pool_id, pool in pools.items():
                if isinstance(pool, dict) and 'holds' in pool:
                    new_pools[pool_id] = dict(pool, holds=_trim_holds(pool.get('holds')))
                else:
                    new_pools[pool_id] = pool
            np['pools'] = new_pools
        out.append(np)
    return out, trimmed


def _fit_usage_tab(usage_observation: dict, usage: dict, *, budget: int = USAGE_TAB_BYTES) -> dict:
    """Fit the dedicated Usage tab within `budget` serialized bytes including envelope and readback growth.

    Keeps required scalar totals (`api_value`, `providers`, `worktree_summary`), `daily` counts, and the
    10 top rows (`top_worktrees`, plus top `by_worktree` rows when they fit). Drops least valuable new
    per-task detail first, then trims per-model tails (including duplicated `unpriced` tails where needed),
    then `by_project` tails, and finally bounds remaining variable-length details (idle projects, quota hold
    reasons/entries, gaps, chart spans) so the published fallback is verified to fit `budget`.
    """
    from om_work import board as ob
    from om_work import token_usage

    if not isinstance(usage, dict):
        return usage
    quota_subset = {
        k: usage[k] for k in ('schema', 'source', 'ok', 'state', 'code', 'stale', 'providers') if k in usage
    }
    base_growth = _usage_readback_growth(quota_subset, compact=False)

    def _wire_with_growth(cand: dict, *, exact: bool = False) -> int:
        probe = {
            'build': {
                **usage_observation,
                'stale': False,
                'age_s': _READBACK_AGE_SAMPLE,
                'usage': cand,
            },
        }
        growth = _usage_readback_growth(cand, compact=False) if exact else base_growth
        return ob._wire(probe, field='tab', compact=False) + growth

    def _fits(cand: dict, *, exact: bool = False) -> bool:
        return _wire_with_growth(cand, exact=exact) <= budget

    if _fits(usage) and _fits(usage, exact=True):
        return usage

    orig_api = usage.get('api_value') if isinstance(usage.get('api_value'), dict) else None
    orig_api_provs = list(orig_api.get('providers') or ()) if (
        orig_api is not None and isinstance(orig_api.get('providers'), list)
    ) else []

    def _candidate(by_wt, *, omitted_wt: int = 0, rounds_omitted: bool = False,
                   model_cap: int | None = None, unpriced_cap: int | None = None,
                   by_proj=None, omitted_proj: int = 0) -> dict:
        cand = dict(usage)
        cand['by_worktree'] = by_wt
        if omitted_wt > 0:
            cand['by_worktree_omitted'] = omitted_wt
        else:
            cand.pop('by_worktree_omitted', None)
        if rounds_omitted:
            cand['rounds_omitted'] = True
        else:
            cand.pop('rounds_omitted', None)
        omitted_models = 0
        omitted_unpriced = 0
        if orig_api is not None and (model_cap is not None or unpriced_cap is not None):
            new_provs = []
            for p in orig_api_provs:
                if not isinstance(p, dict):
                    new_provs.append(p)
                    continue
                np = dict(p)
                if model_cap is not None and isinstance(p.get('models'), list) and len(p['models']) > model_cap:
                    cut_m = len(p['models']) - model_cap
                    np['models'] = p['models'][:model_cap]
                    np['models_omitted'] = cut_m
                    omitted_models += cut_m
                if unpriced_cap is not None and isinstance(p.get('unpriced'), list) and len(p['unpriced']) > unpriced_cap:
                    cut_u = len(p['unpriced']) - unpriced_cap
                    np['unpriced'] = p['unpriced'][:unpriced_cap]
                    np['unpriced_omitted'] = cut_u
                    omitted_unpriced += cut_u
                new_provs.append(np)
            cand['api_value'] = dict(orig_api, providers=new_provs)
        if omitted_models > 0:
            cand['models_omitted'] = omitted_models
        else:
            cand.pop('models_omitted', None)
        if omitted_unpriced > 0:
            cand['unpriced_omitted'] = omitted_unpriced
        else:
            cand.pop('unpriced_omitted', None)
        if by_proj is not None:
            cand['by_project'] = by_proj
        if omitted_proj > 0:
            cand['by_project_omitted'] = omitted_proj
        else:
            cand.pop('by_project_omitted', None)
        gaps = list(usage.get('gaps') or ())
        for flag, msg in (
            (omitted_wt > 0, f'Usage: {omitted_wt} task breakdowns omitted to fit the reply'),
            (rounds_omitted, 'Usage: review round breakdowns omitted to fit the reply'),
            (omitted_models > 0, f'Usage: {omitted_models} model breakdowns omitted to fit the reply'),
            (omitted_unpriced > 0, f'Usage: {omitted_unpriced} unpriced model details omitted to fit the reply'),
            (omitted_proj > 0, f'Usage: {omitted_proj} project breakdowns omitted to fit the reply'),
        ):
            if flag and msg not in gaps:
                gaps.append(msg)
        cand['gaps'] = gaps
        return cand

    def _add_gap(cand: dict, msg: str) -> None:
        gaps = list(cand.get('gaps') or ())
        if msg not in gaps:
            gaps.append(msg)
        cand['gaps'] = gaps

    def _finalize(cand: dict, step_down=None) -> dict | None:
        while not _fits(cand, exact=True):
            nxt = step_down(cand) if step_down else None
            if nxt is None:
                return None
            cand = nxt
        return cand

    all_wt = list(usage.get('by_worktree') or ()) if isinstance(usage.get('by_worktree'), list) else []
    min_top = min(token_usage.TOP_WORKTREES, len(all_wt))
    if all_wt:
        # Stage 1: trim tail of by_worktree while keeping all required totals and >= 10 top rows intact.
        floor_cand = _candidate(all_wt[:min_top], omitted_wt=len(all_wt) - min_top)
        if _fits(floor_cand):
            lo, hi = min_top, len(all_wt) - 1
            best = floor_cand
            while lo < hi:
                mid = (lo + hi + 1) // 2
                cand = _candidate(all_wt[:mid], omitted_wt=len(all_wt) - mid)
                if _fits(cand):
                    best = cand
                    lo = mid
                else:
                    hi = mid - 1
            res = _finalize(
                best,
                lambda c: (
                    _candidate(c['by_worktree'][:-1], omitted_wt=len(all_wt) - len(c['by_worktree']) + 1)
                    if c.get('by_worktree') else None
                ),
            )
            if res is not None:
                return res

        # Stage 2: drop nested review rounds from by_worktree rows, then trim by_worktree rows down to 0
        # while keeping top_worktrees (10 top rows) and all required totals intact.
        has_rounds = any(isinstance(r, dict) and r.get('rounds') is not None for r in all_wt)
        stripped = [dict(r, rounds=None, **(
            {'task_cost': dict(r['task_cost'], rounds=None, partial=True)}
            if isinstance(r.get('task_cost'), dict) and r['task_cost'].get('rounds') else {}
        )) if isinstance(r, dict) else r for r in all_wt]
        if has_rounds:
            floor_nr = _candidate(stripped[:min_top], omitted_wt=len(all_wt) - min_top, rounds_omitted=True)
            if _fits(floor_nr):
                lo, hi = min_top, len(all_wt)
                best = floor_nr
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    cand = _candidate(stripped[:mid], omitted_wt=len(all_wt) - mid, rounds_omitted=True)
                    if _fits(cand):
                        best = cand
                        lo = mid
                    else:
                        hi = mid - 1
                res = _finalize(
                    best,
                    lambda c: (
                        _candidate(c['by_worktree'][:-1], omitted_wt=len(all_wt) - len(c['by_worktree']) + 1,
                                   rounds_omitted=bool(len(c['by_worktree']) > 1))
                        if c.get('by_worktree') else None
                    ),
                )
                if res is not None:
                    return res

        empty_wt = _candidate([], omitted_wt=len(all_wt))
        if _fits(empty_wt):
            rows_src = stripped if has_rounds else all_wt
            lo, hi = 0, min_top - 1
            best = empty_wt
            while lo < hi:
                mid = (lo + hi + 1) // 2
                cand = _candidate(
                    rows_src[:mid], omitted_wt=len(all_wt) - mid,
                    rounds_omitted=bool(has_rounds and mid > 0),
                )
                if _fits(cand):
                    best = cand
                    lo = mid
                else:
                    hi = mid - 1
            res = _finalize(
                best,
                lambda c: (
                    _candidate(c['by_worktree'][:-1], omitted_wt=len(all_wt) - len(c['by_worktree']) + 1,
                               rounds_omitted=bool(has_rounds and len(c['by_worktree']) > 1))
                    if c.get('by_worktree') else None
                ),
            )
            if res is not None:
                return res

    # Stage 3: trim provider per-model tails (including duplicated unpriced tails where needed),
    # keeping scalar totals, daily counts, and top_worktrees intact.
    base_omitted_wt = len(all_wt)
    max_model_tail = max(
        (max(len(p.get('models') or ()), len(p.get('unpriced') or ()))
         for p in orig_api_provs if isinstance(p, dict)),
        default=0,
    )
    if max_model_tail > 0:
        zero_models = _candidate([], omitted_wt=base_omitted_wt, model_cap=0, unpriced_cap=0)
        if _fits(zero_models):
            lo, hi = 0, max_model_tail
            best = zero_models
            best_cap = 0
            while lo < hi:
                mid = (lo + hi + 1) // 2
                cand = _candidate([], omitted_wt=base_omitted_wt, model_cap=mid, unpriced_cap=mid)
                if _fits(cand):
                    best = cand
                    best_cap = mid
                    lo = mid
                else:
                    hi = mid - 1
            cap_state = [best_cap]

            def _step_models(_c):
                if cap_state[0] <= 0:
                    return None
                cap_state[0] -= 1
                return _candidate([], omitted_wt=base_omitted_wt, model_cap=cap_state[0], unpriced_cap=cap_state[0])

            res = _finalize(best, _step_models)
            if res is not None:
                return res

    # Stage 4: extreme budget where even by_worktree=[] and trimmed models/unpriced overflow —
    # trim by_project tail, keeping totals, daily counts, and top 10.
    all_proj = list(usage.get('by_project') or ()) if isinstance(usage.get('by_project'), list) else []
    mcap = 0 if max_model_tail > 0 else None
    if all_proj:
        empty_proj = _candidate([], omitted_wt=base_omitted_wt, model_cap=mcap, unpriced_cap=mcap,
                                by_proj=[], omitted_proj=len(all_proj))
        if _fits(empty_proj):
            lo, hi = 0, len(all_proj)
            best = empty_proj
            while lo < hi:
                mid = (lo + hi + 1) // 2
                cand = _candidate([], omitted_wt=base_omitted_wt, model_cap=mcap, unpriced_cap=mcap,
                                  by_proj=all_proj[:mid], omitted_proj=len(all_proj) - mid)
                if _fits(cand):
                    best = cand
                    lo = mid
                else:
                    hi = mid - 1
            res = _finalize(
                best,
                lambda c: (
                    _candidate([], omitted_wt=base_omitted_wt, model_cap=mcap, unpriced_cap=mcap,
                               by_proj=c['by_project'][:-1],
                               omitted_proj=len(all_proj) - len(c['by_project']) + 1)
                    if c.get('by_project') else None
                ),
            )
            if res is not None:
                return res
        cur = empty_proj
    else:
        cur = _candidate([], omitted_wt=base_omitted_wt, model_cap=mcap, unpriced_cap=mcap) if (
            all_wt or max_model_tail > 0
        ) else dict(usage)
        if _fits(cur, exact=True):
            return cur

    # Stage 5: bound remaining variable-length details (idle projects, quota hold reasons/entries,
    # gap strings, chart spans, and any unexpected bloat) until the envelope + readback growth fit.
    all_idle = list(cur.get('idle_projects') or ()) if isinstance(cur.get('idle_projects'), list) else []
    if all_idle:
        empty_idle = dict(cur, idle_projects=[], idle_projects_omitted=len(all_idle))
        _add_gap(empty_idle, f'Usage: {len(all_idle)} idle projects omitted to fit the reply')
        if _fits(empty_idle):
            lo, hi = 0, len(all_idle)
            best = empty_idle
            while lo < hi:
                mid = (lo + hi + 1) // 2
                omitted = len(all_idle) - mid
                cand = dict(cur, idle_projects=all_idle[:mid])
                if omitted > 0:
                    cand['idle_projects_omitted'] = omitted
                    _add_gap(cand, f'Usage: {omitted} idle projects omitted to fit the reply')
                if _fits(cand):
                    best = cand
                    lo = mid
                else:
                    hi = mid - 1

            def _step_idle(c):
                if not c.get('idle_projects'):
                    return None
                kept = c['idle_projects'][:-1]
                omitted = len(all_idle) - len(kept)
                nxt = dict(cur, idle_projects=kept, idle_projects_omitted=omitted)
                _add_gap(nxt, f'Usage: {omitted} idle projects omitted to fit the reply')
                return nxt

            res = _finalize(best, _step_idle)
            if res is not None:
                return res
        cur = empty_idle

    base_before_holds = cur
    orig_quota_provs = base_before_holds.get('providers')
    if isinstance(orig_quota_provs, list):
        for rmax, drop_h, verb in ((256, False, 'trimmed'), (0, False, 'trimmed'), (None, True, 'omitted')):
            bounded_provs, trimmed_h = _bound_provider_holds(
                orig_quota_provs, reason_max_bytes=rmax, drop_holds=drop_h,
            )
            if trimmed_h <= 0:
                continue
            cand = dict(base_before_holds, providers=bounded_provs, hold_details_omitted=trimmed_h)
            _add_gap(cand, f'Usage: {trimmed_h} quota hold details {verb} to fit the reply')
            if _fits(cand, exact=True):
                return cand
            cur = cand

    raw_gaps = list(cur.get('gaps') or ()) if isinstance(cur.get('gaps'), list) else []
    if raw_gaps:
        omission_gaps = [g for g in raw_gaps if isinstance(g, str) and g.startswith('Usage: ')]
        other_gaps = [g for g in raw_gaps if not (isinstance(g, str) and g.startswith('Usage: '))]
        bounded_gaps = []
        gaps_trimmed = 0
        for g in [*omission_gaps, *other_gaps[:max(0, 16 - len(omission_gaps))]]:
            if isinstance(g, str):
                bg, changed = _truncate_json_str(g, 256)
                if changed:
                    gaps_trimmed += 1
                bounded_gaps.append(bg)
        dropped_gaps = max(0, len(other_gaps) - max(0, 16 - len(omission_gaps)))
        if gaps_trimmed or dropped_gaps:
            cand = dict(cur, gaps=bounded_gaps, gaps_omitted=gaps_trimmed + dropped_gaps)
            _add_gap(cand, 'Usage: additional reading gaps omitted to fit the reply')
            if _fits(cand, exact=True):
                return cand
            cur = cand

    per_day = list(cur.get('per_day') or ()) if isinstance(cur.get('per_day'), list) else []
    if per_day:
        no_spans = [
            {k: v for k, v in row.items() if k != 'gap_spans'} if isinstance(row, dict) else row
            for row in per_day
        ]
        cand = dict(cur, per_day=no_spans)
        if _fits(cand, exact=True):
            return cand
        cand = dict(cur, per_day=[], per_day_omitted=len(per_day))
        _add_gap(cand, 'Usage: daily quota chart details omitted to fit the reply')
        if _fits(cand, exact=True):
            return cand
        cur = cand

    # Final verified core fallback: retain only core scalar totals, daily counts, top_worktrees,
    # quota providers, and visible omissions, bounding top_worktrees titles only if still needed.
    core_keys = (
        'schema', 'source', 'ok', 'state', 'code', 'stale', 'cache_fresh_until', 'issue_ref', 'providers', 'history',
        'paused_agents', 'soft_drained_agents', 'api_value', 'daily', 'top_worktrees',
        'worktree_summary', 'by_worktree', 'by_project', 'idle_projects', 'per_day',
        'prices_as_of', 'gaps',
    )
    core = {k: cur[k] for k in core_keys if k in cur}
    for k, v in cur.items():
        if k.endswith('_omitted') or k == 'rounds_omitted':
            core[k] = v
    if _fits(core, exact=True):
        return core
    if isinstance(core.get('top_worktrees'), list):
        trimmed_top = []
        changed_top = False
        for row in core['top_worktrees']:
            if isinstance(row, dict) and isinstance(row.get('title'), str):
                bt, changed = _truncate_json_str(row['title'], 160)
                if changed:
                    changed_top = True
                    trimmed_top.append(dict(row, title=bt))
                    continue
            trimmed_top.append(row)
        if changed_top:
            core['top_worktrees'] = trimmed_top
            if _fits(core, exact=True):
                return core
    return core


def _default_build(admin, cache: dict, now: float, *, monitor_dir: pathlib.Path | None = None,
                   refresh_status: bool = True, cached_inputs: dict | None = None,
                   native_halted: bool = False, native_halt_unit: str | None = None,
                   roster_path: pathlib.Path | None = None,
                   orca_db: pathlib.Path | None = None,
                   comms_path: pathlib.Path | None = None, last_follow_up_threads=()) -> dict:
    """Build full /om projection payload using collapsed om_work.status + om_work.board helpers."""
    from om_work import board as ob
    from om_work import slow_inputs as inputs
    from om_work import status as st_mod
    from om_work import token_usage

    root = pathlib.Path(monitor_dir) if monitor_dir is not None else (c.VAR / 'monitor')
    effective_cache = cached_inputs if cached_inputs is not None else inputs.current_cache()
    halted = bool(native_halted)
    halt_unit = native_halt_unit
    if refresh_status:
        if effective_cache is not None:
            st_res = st_mod.refresh(lambda: admin, now=now, root=root, cached_inputs=effective_cache)
        else:
            st_res = st_mod.refresh(lambda: admin, now=now, root=root)
            cache.clear()
            cache.update(_load_cache(root / WRITER_CACHE_NAME))
        if isinstance(st_res, dict) and st_res.get('native_halted'):
            halted = True
            halt_unit = halt_unit or st_res.get('native_halt_unit')
    text = st_mod.read_text(root, now=now)
    clock = lambda: now
    halt_state = {'halted': halted, 'unit': halt_unit}
    page_extra = {'halt_state': halt_state, 'headroom': _READBACK_HEADROOM}
    if halted:
        page_extra['native_halted'] = True
    if last_follow_up_threads:
        page_extra['last_follow_up_threads'] = last_follow_up_threads
    page_data = ob._page_read(admin, clock, initial=False, tab_observation=True, **page_extra)
    if halt_state.get('halted'):
        halted = True
        halt_unit = halt_unit or halt_state.get('unit')
    if halted:
        _append_build_gap(page_data, st_mod._cleanup_unknown_gap(halt_unit), budget=ob.REPLY_BYTES, compact=True)
    status_board = _read_status_board(root, admin)
    open_wts = _full_open_worktrees(root, admin, page_data, status_board=status_board)
    if effective_cache is not None:
        sleeping = inputs.sleeping_work_for(
            effective_cache, getattr(admin, 'registered', ()), now, open_worktrees=open_wts,
        )
    elif halted:
        repos = sorted(getattr(admin, 'registered', ()) or ())
        prev_sw = cache.get('sleeping_work')
        if _is_complete_sleeping_work(prev_sw) and cache.get('sleeping_work_repos') == repos:
            sleeping = reclassify_sleeping_work(prev_sw, open_worktrees=open_wts)
            sleeping['stale'] = True
            sleeping['gap'] = 'Sleeping work: Git scan skipped after native-read halt; showing cached reading'
        else:
            sleeping = {
                'total': 0, 'to_land': 0, 'orphans': 0, 'stale_base': 0, 'merged': 0, 'unknown': 0,
                'complete': False, 'failed_repos': [], 'unavailable': True,
                'gap': 'Sleeping work: Git scan skipped after native-read halt; cached reading unavailable',
                'rows': [],
            }
    else:
        sleeping = cached_sleeping_work(getattr(admin, 'registered', ()), cache, now, open_worktrees=open_wts)
    gap = _sleeping_work_gap(sleeping)
    if gap:
        _append_build_gap(page_data, gap, budget=ob.REPLY_BYTES, compact=True)
    first_data = ob.first_work_view(admin, now)
    tab_kwargs = {}
    if halted:
        tab_kwargs['native_halted'] = True
    if roster_path is not None:
        tab_kwargs['roster_path'] = roster_path
    if orca_db is not None:
        tab_kwargs['orca_db'] = orca_db
    if comms_path is not None:
        tab_kwargs['comms_path'] = comms_path
    tabs = {
        'agents': ob.tab_page(admin, clock, 'agents', **tab_kwargs),
    }
    observed_quota = {}
    try:
        if halted:
            projected_usage = _read_usage_projection(root, now, observed_tokens=observed_quota, native_halted=True)
        else:
            projected_usage = _read_usage_projection(root, observed_tokens=observed_quota)
    except Exception as error:
        projected_usage = workboard_usage(
            {'ok': False, 'state': 'error', 'code': type(error).__name__, 'stale': True, 'read_at': now},
            None,
            now,
        )
    board_stale = True
    usage_observation = {'stale': True}
    if isinstance(page_data, dict):
        pb = page_data.get('build')
        if isinstance(pb, list) and pb and isinstance(pb[0], dict):
            board_stale = bool(pb[0].get('stale'))
            usage_observation = {k: pb[0][k] for k in ('snapshot_at', 'stale') if k in pb[0]}
            usage_observation.setdefault('stale', False)
    worktree_meta = _worktree_usage_metadata(
        status_board, page_data, c.HOME, stale=board_stale, agents_tab=tabs.get('agents'),
    )
    projected_usage.update(token_usage.snapshot(
        root, now, getattr(admin, 'registered', ()) or (), worktrees=worktree_meta,
        role_store=getattr(admin, 'store', None), orca_db=None if halted else orca_db or _default_orca_db(),
    ))
    if not halted and projected_usage.get('top_worktrees'):
        import om_pod_reads as pod

        try:
            objectives = pod.pod_objectives_home(home=c.HOME)
            uid, _ = c.uidgid()
        except (KeyError, pod.Problem):
            pass
        else:
            _label_historical_usage_worktrees(projected_usage['top_worktrees'], worktree_meta, objectives,
                                              home=c.HOME, owner_uid=uid)
    fitted_usage = _fit_usage_tab(
        usage_observation, projected_usage,
        budget=min(ob.REPLY_BYTES, USAGE_TAB_BYTES),
    )
    if isinstance(page_data, dict):
        pb = page_data.get('build')
        if isinstance(pb, list) and pb and isinstance(pb[0], dict):
            pb[0] = dict(pb[0], usage=fitted_usage)
    tabs['usage'] = {'build': {**usage_observation, 'usage': fitted_usage}}
    # Fit Now BEFORE attaching sleeping_work to page_data so Now keeps now_only and readback headroom within REPLY_BYTES.
    now_data = _build_fitted_now(
        page_data, now,
        budget=ob.REPLY_BYTES - _READBACK_HEADROOM,
    )
    if now_data is page_data and isinstance(page_data, dict):
        now_data = dict(page_data)
        if isinstance(page_data.get('build'), list):
            now_data['build'] = [dict(page_data['build'][0]), *page_data['build'][1:]] if page_data['build'] else []
    _attach_sleeping_work(now_data, sleeping, budget=ob.REPLY_BYTES)
    if ob._wire(page_data, compact=True) + _READBACK_HEADROOM + _readback_growth(page_data, compact=True) > ob.REPLY_BYTES:
        badge = _usage_tab_badge(fitted_usage)
        if badge is not None:
            page_data['build'][0]['usage'] = badge
        else:
            page_data['build'][0].pop('usage', None)
        if ob._wire(page_data, compact=True) + _READBACK_HEADROOM + _readback_growth(page_data, compact=True) > ob.REPLY_BYTES:
            page_data['build'][0].pop('usage', None)
            _append_build_gap(page_data, 'Usage: omitted to fit the reply', budget=ob.REPLY_BYTES, compact=True)
    out = {
        'text': text,
        'board': page_data,
        'now': now_data,
        'first': first_data,
        'tabs': tabs,
        'sleeping_work': sleeping,
        'observed_quota': observed_quota,
        'task_usage_source': projected_usage,
    }
    if halted:
        out['native_halted'] = True
        if halt_unit:
            out['native_halt_unit'] = halt_unit
    return out


class FingerprintSample(NamedTuple):
    non_quota: list[str]
    quota: dict[str, str]
    incomplete: list[str]
    slow_inputs: inputs.CacheSnapshot


def fingerprint_check(admin_factory, *, publish_path: pathlib.Path = PUBLISH_PATH,
                      state_dir: pathlib.Path | None = None, now: float | None = None,
                      pod_dir=None, pod_config=None, orca_db=None, roster_path=None,
                      previews_root=None, monitor_findings_path=None,
                      extra_paths=(), slow_inputs: inputs.CacheSnapshot | None = None,
                      ) -> tuple[dict | None, FingerprintSample]:
    """Compute the authoritative pre-build fingerprint once and check whether the published snapshot can skip."""
    ts = time.time() if now is None else float(now)
    publish_path = pathlib.Path(publish_path)
    cache_dir = pathlib.Path(state_dir) if state_dir is not None else (c.VAR / 'monitor')
    admin = admin_factory() if callable(admin_factory) else admin_factory
    store = getattr(admin, 'store', None)
    if slow_inputs is None:
        slow_inputs = inputs.load_checked(cache_dir)
    non_quota, quota, incomplete = _input_fingerprint_parts(
        store, pod_dir=pod_dir, monitor_dir=cache_dir, pod_config=pod_config,
        orca_db=orca_db, roster_path=roster_path, publish_path=publish_path,
        previews_root=previews_root, monitor_findings_path=monitor_findings_path,
        extra_paths=extra_paths, now=ts, slow_inputs=slow_inputs,
    )
    parts = FingerprintSample(non_quota, quota, incomplete, slow_inputs)
    if incomplete:
        return None, parts
    fp = _hash_fingerprint_tokens(non_quota + list(quota.values()))
    existing = read_published(publish_path, now=ts)
    if existing is not None and not existing.get('stale') and existing.get('fingerprint') == fp:
        return {
            'status': 'unchanged',
            'skipped': True,
            'fingerprint': fp,
            'etag': existing.get('etag'),
            'as_of': existing.get('as_of'),
        }, parts
    return None, parts


def check_unchanged(admin_factory, *, publish_path: pathlib.Path = PUBLISH_PATH,
                    state_dir: pathlib.Path | None = None, now: float | None = None,
                    pod_dir=None, pod_config=None, orca_db=None, roster_path=None,
                    previews_root=None, monitor_findings_path=None,
                    extra_paths=()) -> dict | None:
    """Return unchanged status when inputs haven't changed and the published snapshot is fresh."""
    unchanged, _fp = fingerprint_check(
        admin_factory, publish_path=publish_path, state_dir=state_dir, now=now,
        pod_dir=pod_dir, pod_config=pod_config, orca_db=orca_db, roster_path=roster_path,
        previews_root=previews_root, monitor_findings_path=monitor_findings_path,
        extra_paths=extra_paths,
    )
    return unchanged


def publish(admin_factory, *, publish_path: pathlib.Path = PUBLISH_PATH, state_dir: pathlib.Path | None = None,
            now: float | None = None, force: bool = False, builder=None, pod_dir=None, pod_config=None,
            orca_db=None, roster_path=None, comms_path=None, previews_root=None, monitor_findings_path=None,
            extra_paths=(), refresh_status: bool = True,
            fingerprint_parts: tuple | None = None,
            cached_inputs: dict | None = None,
            native_halted: bool = False, native_halt_unit: str | None = None) -> dict:
    """Pre-warm and atomically publish `/run/om-admin/om/om.json` (FB-13).

    Checks `input_fingerprint()` first; when inputs are unchanged, complete, and the published file is
    still fresh (`<= MAX_AGE_S`), returns immediately with 0 rebuild and 0 subprocesses.
    """
    ts = time.time() if now is None else float(now)
    publish_path = pathlib.Path(publish_path)
    cache_dir = pathlib.Path(state_dir) if state_dir is not None else (c.VAR / 'monitor')
    bound_cache = inputs.current_cache()
    effective_cache = cached_inputs if cached_inputs is not None else bound_cache
    if isinstance(fingerprint_parts, FingerprintSample):
        slow_inputs = fingerprint_parts.slow_inputs
    elif effective_cache is not None:
        slow_inputs = inputs.CacheSnapshot(effective_cache, inputs.content_signature(effective_cache))
    else:
        slow_inputs = inputs.load_checked(cache_dir)
    # Standalone callers keep their native fallback when the disk cache is unusable.
    # A hot pass binds even an empty cache and uses its sample throughout the build.
    if effective_cache is not None or slow_inputs.issue is None:
        effective_cache = slow_inputs.data
    cache_path = cache_dir / WRITER_CACHE_NAME
    cache = {} if effective_cache is not None else _load_cache(cache_path)

    admin = admin_factory() if callable(admin_factory) else admin_factory
    store = getattr(admin, 'store', None)
    if fingerprint_parts is not None:
        if len(fingerprint_parts) >= 3:
            non_quota_tokens, quota_tokens_before, incomplete = fingerprint_parts[:3]
        else:
            non_quota_tokens, quota_tokens_before = fingerprint_parts
            incomplete = []
    else:
        non_quota_tokens, quota_tokens_before, incomplete = _input_fingerprint_parts(
            store, pod_dir=pod_dir, monitor_dir=cache_dir, pod_config=pod_config,
            orca_db=orca_db, roster_path=roster_path, publish_path=publish_path,
            previews_root=previews_root, monitor_findings_path=monitor_findings_path,
            extra_paths=extra_paths, now=ts, slow_inputs=slow_inputs,
        )
    fp = _hash_fingerprint_tokens(non_quota_tokens + list(quota_tokens_before.values()))

    existing = read_published(publish_path, now=ts)
    if (not force and not incomplete and existing is not None and not existing.get('stale')
            and existing.get('fingerprint') == fp):
        return {
            'status': 'unchanged',
            'skipped': True,
            'fingerprint': fp,
            'etag': existing.get('etag'),
            'as_of': existing.get('as_of'),
        }

    halt_kwargs = {}
    if native_halted:
        halt_kwargs['native_halted'] = True
        if native_halt_unit:
            halt_kwargs['native_halt_unit'] = native_halt_unit
    rpath = (pathlib.Path(roster_path) if roster_path is not None
             else _default_roster_path(publish_path=publish_path, monitor_dir=cache_dir))
    odb = pathlib.Path(orca_db) if orca_db is not None else _default_orca_db()
    proot = _default_previews_root() if previews_root is None else pathlib.Path(previews_root)
    mfpath = (pathlib.Path(monitor_findings_path) if monitor_findings_path is not None
              else _default_monitor_findings_path(publish_path=publish_path, monitor_dir=cache_dir))
    if comms_path is not None:
        halt_kwargs['comms_path'] = pathlib.Path(comms_path)
    if builder is None and existing:
        from om_work.board import FOLLOW_UP_ROW_PREFIX

        last_threads = []
        for row in (existing.get('board') or {}).get('work', ()):
            ident = row.get('id') if isinstance(row, dict) else None
            if isinstance(ident, str) and ident.startswith(FOLLOW_UP_ROW_PREFIX):
                thread = ident.removeprefix(FOLLOW_UP_ROW_PREFIX)
                if re.fullmatch(r'[1-9][0-9]*', thread):
                    last_threads.append(thread)
        if last_threads:
            halt_kwargs['last_follow_up_threads'] = tuple(last_threads)
    if builder is not None:
        built = builder(admin, cache, ts)
    elif effective_cache is not bound_cache:
        built = _default_build(
            admin, cache, ts, monitor_dir=cache_dir, refresh_status=refresh_status,
            cached_inputs=effective_cache, roster_path=rpath, orca_db=odb, **halt_kwargs,
        )
    else:
        built = _default_build(
            admin, cache, ts, monitor_dir=cache_dir, refresh_status=refresh_status,
            roster_path=rpath, orca_db=odb, **halt_kwargs,
        )
    system_fresh_until = None
    if builder is None and isinstance(built, dict):
        from om_work import board as ob

        previews_count = _read_previews_count(proot, now=ts)
        system_count, fresh_until = _read_system_count(mfpath, now=ts)
        board_doc = built.get('board')
        now_doc = built.get('now')
        attached_sys_board = _attach_tab_counts(
            board_doc, previews_count=previews_count, system_count=system_count,
            budget=ob.REPLY_BYTES, compact=True,
        )
        attached_sys_now = (
            False if now_doc is board_doc else _attach_tab_counts(
                now_doc, previews_count=previews_count, system_count=system_count,
                budget=ob.REPLY_BYTES, compact=False,
            )
        )
        if (attached_sys_board or attached_sys_now) and _dated(fresh_until):
            system_fresh_until = fresh_until
    if system_fresh_until is None and isinstance(built, dict) and _dated(built.get('system_count_fresh_until')):
        system_fresh_until = built['system_count_fresh_until']
    build_halted = bool(native_halted or (isinstance(built, dict) and built.get('native_halted')))
    build_halt_unit = native_halt_unit or (built.get('native_halt_unit') if isinstance(built, dict) else None)
    from om_telegram_results import FOLLOW_UP_READ_GAP

    board_build = (built.get('board') or {}).get('build')
    follow_up_unreadable = (isinstance(board_build, list) and board_build and isinstance(board_build[0], dict)
                            and FOLLOW_UP_READ_GAP in (board_build[0].get('gaps') or ()))
    quota_used = quota_tokens_before | built.get('observed_quota', {})
    raw_stored_fp = _hash_fingerprint_tokens(non_quota_tokens + list(quota_used.values()))
    stored_fp = ('incomplete:' + raw_stored_fp) if (incomplete or build_halted or follow_up_unreadable) else raw_stored_fp
    payload = {
        'schema': SCHEMA,
        'status': 'generated',
        'generated_at': ts,
        'as_of': iso(ts),
        'max_age_s': MAX_AGE_S,
        'fingerprint': stored_fp,
        'text': built.get('text') or '',
        'board': built.get('board') or {},
        'now': built.get('now') or built.get('board') or {},
        'first': built.get('first'),
        'tabs': built.get('tabs') or {},
        'sleeping_work': built.get('sleeping_work'),
    }
    if _dated(system_fresh_until):
        payload['system_count_fresh_until'] = float(system_fresh_until)
    _enrich_payload_agents(payload)
    sleeping = payload.get('sleeping_work')
    if isinstance(sleeping, dict):
        from om_work import board as ob

        gap = _sleeping_work_gap(sleeping)
        if gap and builder is not None:
            _append_build_gap(payload.get('board'), gap)
        if gap:
            _append_build_gap(payload.get('now'), gap, budget=ob.REPLY_BYTES)
        if builder is not None:
            _attach_sleeping_work(payload.get('board'), sleeping, overwrite=False)
        _attach_sleeping_work(payload.get('now'), sleeping, budget=ob.REPLY_BYTES, overwrite=False)
    if builder is None:
        from om_work import board as ob

        _attach_sleeping_work(payload['board'], sleeping, budget=ob.REPLY_BYTES, compact=True, mirror=True)
        source = built.get('task_usage_source')
        board_build = payload['board'].get('build')
        if isinstance(source, dict) and isinstance(board_build, list) and board_build:
            fitted = board_build[0].get('usage')
            if not fitted or not isinstance(fitted.get('by_worktree'), list) or fitted.get('by_worktree_omitted') or fitted.get('rounds_omitted'):
                _attach_board_task_usage(payload['board'], source, ob.REPLY_BYTES)
    store_root = getattr(getattr(admin, 'store', None), 'root', None)
    watch = None
    queue = None
    if store_root is not None:
        import om_admin_store as store_io

        try:
            watch = store_io.read_json(pathlib.Path(store_root) / 'watch.json')
            queue = watch.get('priority_queue') if isinstance(watch, dict) else None
        except (OSError, ValueError, store_io.StoreError):
            pass
    if isinstance(queue, dict) and isinstance(queue.get('rows'), list) and _dated(queue.get('observed_at')):
        queue = {**queue, 'stale': not 0 <= ts - queue['observed_at'] <= 900}
        for view in (payload['board'], payload['tabs'].get('agents')):
            if isinstance(view, dict):
                view['priority_queue'] = queue
    for field, view in (('board', payload['board']), ('tab', payload['tabs'].get('agents'))):
        if isinstance(view, dict):
            compact = field == 'board'
            _fit_priority_queue(view, field=field, compact=compact,
                                headroom=_READBACK_HEADROOM + _readback_growth(view, compact=compact))
    etag = _atomic_publish(publish_path, payload)
    if effective_cache is None:
        _save_cache(cache_path, cache)
    result = {
        'status': 'generated',
        'skipped': False,
        'fingerprint': stored_fp,
        'etag': etag,
        'as_of': payload['as_of'],
    }
    if build_halted:
        result['native_halted'] = True
        if build_halt_unit:
            result['native_halt_unit'] = build_halt_unit
    return result


def _deadline_seconds(value) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.fromisoformat(value).timestamp()
    except (ValueError, OSError, OverflowError):
        return None


def _deadline_passed(value, now: float) -> bool:
    deadline = _deadline_seconds(value)
    return deadline is not None and deadline <= now


def _refresh_usage_clock(build: dict, now: float) -> dict | None:
    """Update normalized full Usage and the compact Now badge at their published deadlines."""
    usage = build.get('usage')
    if not isinstance(usage, dict) or not isinstance(usage.get('providers'), list):
        return None
    changed = False

    def apply(entity: dict, **fields):
        nonlocal changed
        if any(entity.get(k) != v for k, v in fields.items()):
            entity.update(fields)
            changed = True

    cache_expired = _deadline_passed(usage.get('cache_fresh_until'), now)

    def refresh(entity: dict, *, antigravity: bool = False):
        windows = [entity[k] for k in ('weekly', 'session', 'fable_weekly') if isinstance(entity.get(k), dict)]
        for window in windows:
            if _deadline_passed(window.get('resets_at'), now):
                apply(window, expired=True)
        if cache_expired and entity.get('forecast') is not None:
            apply(entity, forecast=None)
        if entity.get('state') not in ('ok', 'expired') and entity.get('code') != 'window_missing':
            return
        if _deadline_passed(entity.get('fresh_until'), now):
            apply(entity, state='stale', stale=True, available=False, code='stale')
        elif entity.get('state') == 'ok':
            if antigravity:
                relevant = windows + [
                    p[k] for p in entity['pools'].values() if isinstance(p, dict)
                    for k in ('weekly', 'session') if isinstance(p.get(k), dict)
                ]
                expired = bool(relevant) and all(w.get('expired') for w in relevant)
            else:
                weekly = entity.get('weekly')
                expired = isinstance(weekly, dict) and weekly.get('expired')
            if expired:
                apply(entity, state='expired', available=False, code='window_expired')
        if 'used_percent' in entity and entity.get('available') is False:
            apply(entity, used_percent=None)
        if entity.get('forecast') is not None and entity.get('available') is False:
            apply(entity, forecast=None)
        if antigravity and (entity.get('available') is False or cache_expired):
            for pool in entity['pools'].values():
                if isinstance(pool, dict) and pool.get('forecast') is not None:
                    apply(pool, forecast=None)

    providers = [p for p in usage['providers'] if isinstance(p, dict)]
    if usage.get('source') == 'orca-account-list':
        for provider in providers:
            pools = provider.get('pools')
            if isinstance(pools, dict):
                for pool in pools.values():
                    if isinstance(pool, dict):
                        refresh(pool)
            refresh(provider, antigravity=isinstance(pools, dict))
        if cache_expired and usage.get('stale') is not True:
            apply(usage, stale=True)
        if changed and usage.get('ok'):
            states = [p.get('state') for p in providers]
            available = sum(p.get('available') is True for p in providers)
            state = ('ok' if available == len(providers) else 'partial' if available
                     else 'stale' if all(s == 'stale' for s in states) else 'degraded')
            apply(usage, state=state, stale=any(p.get('stale') for p in providers) or cache_expired)
    else:
        for badge in providers:
            weekly_reset = badge['weekly'].get('resets_at') if isinstance(badge.get('weekly'), dict) else None
            if any(_deadline_passed(v, now) for v in (badge.get('fresh_until'), badge.get('resets_at'), weekly_reset)):
                apply(badge, used_percent=None)
    return usage if changed else None


def _usage_readback_growth(usage, *, compact: bool) -> int:
    if not isinstance(usage, dict):
        return 0

    def deadlines(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in ('resets_at', 'fresh_until', 'cache_fresh_until') and (at := _deadline_seconds(item)) is not None:
                    yield at
                else:
                    yield from deadlines(item)
        elif isinstance(value, list):
            for item in value:
                yield from deadlines(item)

    times = sorted(set(deadlines(usage)))
    if not times:
        return 0
    separators = (',', ':') if compact else None
    before = largest = len(json.dumps(usage, separators=separators))
    for at in times:
        aged = deepcopy(usage)
        if _refresh_usage_clock({'usage': aged}, at) is not None:
            largest = max(largest, len(json.dumps(aged, separators=separators)))
    return largest - before


def _roster_companion_unavailable(roster_path: pathlib.Path) -> str | None:
    """Narrow bounded companion status check for cached Agents readback (no roster/SQLite/proc revalidation)."""
    state_path = wake.roster_state_path(roster_path)
    raw, err = wake._read_bounded_bytes(state_path, wake.ROSTER_STATE_MAX_BYTES)
    if err is not None or raw is None:
        return 'missing-companion'
    try:
        doc = wake._loads_unique_json(raw)
    except ValueError:
        return 'unavailable-companion'
    if not isinstance(doc, dict) or doc.get('status') != 'ok':
        return 'unavailable-companion'
    return None


def read_published(publish_path: pathlib.Path = PUBLISH_PATH, *, now: float | None = None) -> dict | None:
    """Pure file read of `/run/om-admin/om/om.json` with live staleness & ETag (zero sockets/subprocesses)."""
    path = pathlib.Path(publish_path)
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    try:
        doc = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get('schema') != SCHEMA or not _dated(doc.get('generated_at')):
        return None
    ts = time.time() if now is None else float(now)
    age_s = max(0.0, ts - float(doc['generated_at']))
    max_age = doc.get('max_age_s')
    limit = float(max_age) if type(max_age) in (int, float) and max_age > 0 else float(MAX_AGE_S)
    proj_stale = age_s > limit
    etag = hashlib.sha256(raw)
    doc['age_s'] = round(age_s, 3)
    doc['expired'] = proj_stale  # Keep the exact age check separate from source staleness and rounded display age.

    for view in (doc.get('board'), (doc.get('tabs') or {}).get('agents')):
        queue = view.get('priority_queue') if isinstance(view, dict) else None
        if isinstance(queue, dict) and _dated(queue.get('observed_at')):
            queue['stale'] = proj_stale or not 0 <= ts - queue['observed_at'] <= 900
            etag.update(b'priority-stale' if queue['stale'] else b'priority-fresh')

    def refresh_usage(build: dict):
        changed = _refresh_usage_clock(build, ts)
        if changed is not None:
            etag.update(json.dumps(changed, sort_keys=True).encode())

    def expire_releases(build: dict):
        from om_work.board import _release_catalog_rows, _stale_release_history

        if isinstance(build.get('release_rows'), list):
            build['release_rows'] = _release_catalog_rows(build['release_rows'], stale=True)
        if isinstance(build.get('release_history'), dict):
            _stale_release_history(build['release_history'])

    sys_fresh_until = doc.get('system_count_fresh_until')
    system_count_expired = (
        sys_fresh_until is not None
        and not (_dated(sys_fresh_until) and ts <= float(sys_fresh_until))
    )
    system_count_popped = False

    def refresh_page(build: dict, work):
        nonlocal system_count_popped
        if proj_stale:
            expire_releases(build)
            build.pop('usage', None)
            build.pop('task_usage', None)
            build.pop('pod_waits', None)
            build.pop('previews_count', None)
            build.pop('system_count', None)
            build.pop('kpi_sparks', None)
            build.pop('stage_medians_7d', None)
            build.pop('since_events', None)
            if isinstance(build.get('needs_you'), dict):
                build['needs_you'].pop('posts', None)
            if isinstance(build.get('timeline'), dict):
                from om_work.board import _view_timeline

                build['timeline'] = _view_timeline(build['timeline'], work, stale=True)
        else:
            refresh_usage(build)
            if system_count_expired and 'system_count' in build:
                build.pop('system_count', None)
                system_count_popped = True

    def expire_bound_steps(board, now_page):
        from om_work.board import BOUND_RELEASE_BLOCKER, _bound_step_ids, _ready_bound_steps

        # Board and Now share the bounded step IDs published on Board.
        build = board.get('build') if isinstance(board, dict) else None
        if isinstance(build, list):
            build = build[0] if build else None
        bound_ids = _bound_step_ids(build)
        for section in (board, now_page):
            for step in _ready_bound_steps(section, bound_ids):
                step['blocker'] = BOUND_RELEASE_BLOCKER

    any_source_stale = bool(doc.get('stale'))
    for key in ('board', 'now'):
        section = doc.get(key)
        if isinstance(section, dict):
            build = section.get('build')
            if isinstance(build, list) and build and isinstance(build[0], dict):
                sec_stale = bool(build[0].get('stale')) or proj_stale
                any_source_stale = any_source_stale or sec_stale
                build[0] = dict(build[0], stale=sec_stale, age_s=round(age_s, 1))
                refresh_page(build[0], section.get('work') or ())
            elif isinstance(build, dict):
                sec_stale = bool(build.get('stale')) or proj_stale
                any_source_stale = any_source_stale or sec_stale
                section['build'] = dict(build, stale=sec_stale, age_s=round(age_s, 1))
                refresh_page(section['build'], section.get('work') or ())
    tabs = doc.get('tabs')
    if isinstance(tabs, dict):
        for name, tab_doc in tabs.items():
            if isinstance(tab_doc, dict) and isinstance(tab_doc.get('build'), dict):
                tab_stale = bool(tab_doc['build'].get('stale')) or proj_stale
                any_source_stale = any_source_stale or tab_stale
                tab_doc['build'] = dict(tab_doc['build'], stale=tab_stale, age_s=round(age_s, 1))
                if name == 'usage':
                    if proj_stale:
                        tab_doc['build']['usage'] = None
                    else:
                        refresh_usage(tab_doc['build'])
                if name == 'agents':
                    if 'pool_routability' in tab_doc:
                        from om_work import board as ob
                        old_evidence = tab_doc['pool_routability']
                        evidence = None if tab_stale else ob._current_pool_routability(old_evidence, ts)
                        if evidence is None:
                            tab_doc.pop('pool_routability')
                        else:
                            tab_doc['pool_routability'] = evidence
                        if evidence != old_evidence:
                            etag.update(('pool-routability:' + ','.join(sorted((evidence or {}).get('pools', ())))).encode())
                    if tab_stale and 'log' in tab_doc:
                        tab_doc.pop('log', None)
                        etag.update(b'agents-log:stale')
                    agents = tab_doc.get('agents')
                    roster_rows = [row for row in agents
                                   if isinstance(row, dict) and row.get('source') == 'resident roster'
                                   ] if isinstance(agents, list) else []
                    companion_reason = (
                        _roster_companion_unavailable(_default_roster_path(publish_path=path))
                        if roster_rows else None
                    )
                    if companion_reason is not None:
                        # A storage failure or daemon shutdown/failure can leave cached resident rows unproved.
                        for row in roster_rows:
                            row.update(state='unknown', status='unknown')
                        etag.update(f'roster:{companion_reason}'.encode())
                    orig_log = tab_doc.get('log')
                    if isinstance(orig_log, list) and orig_log:
                        from om_work import board as ob
                        kept_log = ob._agents_log_prune_unproved(agents, orig_log)
                        if len(kept_log) != len(orig_log):
                            if kept_log:
                                tab_doc['log'] = kept_log
                            else:
                                tab_doc.pop('log', None)
                            etag.update(f'agents-log:pruned:{len(orig_log) - len(kept_log)}'.encode())
                            if companion_reason is not None:
                                etag.update(f'agents-log:{companion_reason}'.encode())
    first = doc.get('first')
    if isinstance(first, dict):
        first_stale = bool(first.get('stale')) or proj_stale
        any_source_stale = any_source_stale or first_stale
        first['stale'] = first_stale
    doc['stale'] = proj_stale or any_source_stale
    if proj_stale:
        expire_bound_steps(doc.get('board'), doc.get('now'))
        etag.update(b'projection:expired')
    elif system_count_popped:
        etag.update(b'system-count:expired')
    board_view = doc.get('board')
    for field, view in (('board', doc.get('board')), ('tab', (doc.get('tabs') or {}).get('agents'))):
        if isinstance(view, dict) and 'priority_queue' in view:
            _fit_priority_queue(view, field=field, compact=field == 'board')
            queue = view.get('priority_queue') or {}
            etag.update(f"{field}-priority-rows:{len(queue.get('rows', ()))}/{queue.get('omitted', 0)}".encode())
    if not proj_stale and isinstance(tabs, dict):
        tab_usage_doc = tabs.get('usage')
        tab_usage_build = tab_usage_doc.get('build') if isinstance(tab_usage_doc, dict) else None
        tab_usage = (tab_usage_build.get('usage')
                     if isinstance(tab_usage_build, dict) and not tab_usage_build.get('stale') else None)
        board_build = board_view.get('build') if isinstance(board_view, dict) else None
        board_b0 = board_build[0] if isinstance(board_build, list) and board_build and isinstance(board_build[0], dict) else (
            board_build if isinstance(board_build, dict) else None
        )
        if isinstance(tab_usage, dict) and board_b0 is not None and not board_b0.get('stale') and board_b0.get('usage') is None:
            badge = _usage_tab_badge(tab_usage)
            if badge is not None:
                from om_work import board as ob
                board_b0['usage'] = badge
                if ob._wire(board_view, compact=True) > ob.REPLY_BYTES:
                    board_b0.pop('usage', None)
                else:
                    etag.update(json.dumps(badge, sort_keys=True).encode())
    doc['etag'] = '"' + etag.hexdigest()[:32] + '"'
    return doc


def request_refresh(flag_path: pathlib.Path = REFRESH_REQUEST_PATH) -> bool:
    """Non-blocking durable refresh request for `?fresh=1` (never spawns subprocesses or blocks HTTP)."""
    return wake.request_wake(pathlib.Path(flag_path), reason='fresh', mode=0o660)


def render_overview_html(board: dict | None, *, details: bool = False) -> str:
    """Compact Telegram HTML summary rendered from a pre-warmed /om projection board."""
    import html

    if not isinstance(board, dict):
        return '<b>Work overview</b>\nNo current workboard snapshot.'
    lines = ['<b>Work overview</b>']
    needs = [r for r in (board.get('needs_j3w1') or ()) if isinstance(r, dict)]
    if needs:
        owner = html.escape(str(om_settings.core_snapshot()['owner_name']), quote=False)
        lines.append(f'<b>Needs {owner} ({len(needs)})</b>')
        for row in needs[:8 if details else 4]:
            title = html.escape(str(row.get('title') or row.get('kind') or 'item'), quote=False)
            lines.append(f'• {title}')
    work_rows = [r for r in (board.get('work') or ()) if isinstance(r, dict)]
    if work_rows:
        lines.append(f'<b>Active work ({len(work_rows)})</b>')
        for row in work_rows[:12 if details else 6]:
            proj = html.escape(str(row.get('project') or ''), quote=False)
            title = html.escape(str(row.get('title') or row.get('task') or ''), quote=False)
            state = html.escape(str(row.get('state') or row.get('status') or ''), quote=False)
            head = f'{proj}: {title}' if proj and title else (title or proj or 'work')
            lines.append(f'• {head}' + (f' ({state})' if state else ''))
    agents = [a for a in (board.get('agents') or ()) if isinstance(a, dict)]
    if agents and (details or not work_rows):
        lines.append(f'<b>Agents ({len(agents)})</b>')
        for row in agents[:12 if details else 6]:
            who = html.escape(str(row.get('who') or row.get('agent') or 'agent'), quote=False)
            chip = html.escape(str(row.get('model_chip') or model_chip(row.get('model'), row.get('effort'))), quote=False)
            state = html.escape(str(row.get('state') or ''), quote=False)
            tail = ' · '.join(p for p in (chip, state) if p)
            lines.append(f'• {who}' + (f' — {tail}' if tail else ''))
    if len(lines) == 1:
        lines.append('No open work or waiting owner requests.')
    return '\n'.join(lines)
