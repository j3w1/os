"""Slow /om inputs cache: GitHub open/closed searches and Git inspections (Priority #590 item 33).

Separates expensive network (`gh search issues`) and Git (`git worktree list`, `git for-each-ref`,
`git log`, `git cat-file`) reads from the hot record-triggered projection publisher (`ce-om-projection.service`).

Writer (`refresh()`):
  - Runs under its own `om-inputs.lock` via `ce-om-projection-inputs.timer` ->
    `ce-om-projection-inputs.service` (`ce-monitor refresh-inputs`), never holding `om.lock`
    and never writing `om-status.json` or `/run/ce-admin/om/om.json`.
  - Refreshes each slow source on its own cadence (GitHub: 300s, sleeping-work Git: 600s),
    retaining the last good observation for every source independently across transient failures.
  - Atomically replaces `/var/lib/ce-dev/monitor/om-inputs-cache.json` (`tmp` + `fsync` + `os.replace`)
    so concurrent hot readers always observe either the complete previous snapshot or the complete new one.

Reader (`load()`, `hot_cache()`):
  - Pure file read with zero locks and zero subprocesses.
  - Surfaces honest stale/unavailable markers when the cache is cold, aged past its freshness bound, or
    retaining a previous good observation after a failed refresh.
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import contextvars
import hashlib
import json
import os
import pathlib
import secrets
import sys
import time
from typing import NamedTuple

import ce_core as c
from ce_shared_fmt import TIME_FORWARD_SKEW

SCHEMA = 'ce-om-inputs/v1'
CACHE_NAME = 'om-inputs-cache.json'
CACHE_MAX_BYTES = 12 * 1024 * 1024
_SOURCES = ('github', 'closed', 'sleeping_work', 'releases')
_SOURCE_TIMES = frozenset({'observed_at', 'attempted_at'})

GITHUB_REFRESH_S = 300.0
# Public release reads share GitHub's anonymous quota with host update status.
RELEASE_REFRESH_S = 600.0
GITHUB_STALE_S = 900.0
SLEEPING_REFRESH_S = 600.0
SLEEPING_STALE_S = 1800.0
_HOT_CACHE: contextvars.ContextVar[dict | None] = contextvars.ContextVar('ce_work_slow_inputs_hot_cache', default=None)


class ContentSignature(NamedTuple):
    digest: str
    observations: tuple[tuple[float | None, float], ...] = ()

    def token(self, now: float) -> str:
        dispositions = (_observation_disposition(obs, now, stale_s) for obs, stale_s in self.observations)
        return ':'.join((self.digest, *dispositions))


class CacheSnapshot(NamedTuple):
    data: dict
    signature: ContentSignature
    issue: str | None = None


def _dated(value) -> bool:
    return type(value) in (int, float) and 0 < value <= sys.float_info.max


def cache_path(root: pathlib.Path | str | None = None) -> pathlib.Path:
    base = pathlib.Path(root) if root is not None else (c.VAR / 'monitor')
    return base / CACHE_NAME


def current_cache() -> dict | None:
    """Return the active immutable slow-inputs snapshot for the current hot publish, or None."""
    return _HOT_CACHE.get()


@contextlib.contextmanager
def hot_cache(snapshot: dict | None):
    """Bind one immutable slow-inputs snapshot for a hot refresh+publish pass."""
    bound = {} if snapshot is None else snapshot
    token = _HOT_CACHE.set(bound)
    try:
        yield bound
    finally:
        _HOT_CACHE.reset(token)


def load(root: pathlib.Path | str | None = None) -> dict:
    """Pure atomic-safe read of `om-inputs-cache.json`; returns empty dict when absent or unreadable."""
    return load_checked(root).data


def load_checked(root: pathlib.Path | str | None = None) -> CacheSnapshot:
    """Read one bounded snapshot and distinguish a cold cache from an unreadable one."""
    from ce_work.wake import _read_bounded_bytes

    raw, issue = _read_bounded_bytes(cache_path(root), CACHE_MAX_BYTES)
    if issue is not None:
        return CacheSnapshot({}, ContentSignature(issue), issue)
    try:
        doc = json.loads(raw.decode('utf-8'))
        del raw
        if isinstance(doc, dict) and doc.get('schema') == SCHEMA:
            # Status also consumes these dates directly. Guard its float conversions.
            for name in _SOURCES:
                entry = _entry(doc, name)
                for field in ('observed_at',):
                    if field in entry and not _dated(entry[field]):
                        entry[field] = None
            return CacheSnapshot(doc, content_signature(doc))
    except (ValueError, RecursionError):
        pass
    return CacheSnapshot({}, ContentSignature('malformed'), 'malformed')


def save_atomic(root: pathlib.Path | str, payload: dict) -> pathlib.Path:
    """Atomically replace `om-inputs-cache.json` with `fsync` + `os.replace` (0600, no symlink follow)."""
    path = cache_path(root)
    data = _canonical(payload)
    if len(data) > CACHE_MAX_BYTES:
        raise ValueError('Slow inputs cache exceeds read bound')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    return path


def _entry(cache: dict | None, key: str) -> dict:
    if not isinstance(cache, dict):
        return {}
    val = cache.get(key)
    return val if isinstance(val, dict) else {}


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode('ascii')


def _observation_disposition(obs: float | None, now: float, stale_s: float) -> str:
    if obs is None:
        return 'unavailable'
    age = now - obs
    if age < -TIME_FORWARD_SKEW:
        return 'future'
    return 'stale' if age > stale_s else 'fresh'


def _observation(entry: dict, *, usable: bool) -> float | None:
    obs = entry.get('observed_at')
    return float(obs) if usable and _dated(obs) else None


def _sleeping_observation(entry: dict) -> float | None:
    from ce_work.projection import _is_complete_sleeping_work

    summary = entry.get('summary')
    partial = (isinstance(summary, dict) and summary.get('partial') is True
               and isinstance(summary.get('rows'), list))
    return _observation(entry, usable=_is_complete_sleeping_work(summary) or partial)


def content_signature(cache: dict) -> ContentSignature:
    """Hash canonical content and retain only the dates needed to evaluate freshness later."""
    content = {key: value for key, value in cache.items() if key != 'updated_at'}
    for name in _SOURCES:
        entry = content.get(name)
        if isinstance(entry, dict):
            content[name] = {key: value for key, value in entry.items() if key not in _SOURCE_TIMES}
    digest = 'sha256:' + hashlib.sha256(_canonical(content)).hexdigest()

    github = _entry(cache, 'github')
    closed = _entry(cache, 'closed')
    releases = _entry(cache, 'releases')
    return ContentSignature(digest, (
        (_observation(github, usable=isinstance(github.get('rows'), list)), GITHUB_STALE_S),
        (_observation(closed, usable=isinstance(closed.get('rows'), list)), GITHUB_STALE_S),
        (_sleeping_observation(_entry(cache, 'sleeping_work')), SLEEPING_STALE_S),
        (_observation(releases, usable=isinstance(releases.get('rows'), list)), GITHUB_STALE_S),
    ))


def _is_due(entry: dict, now: float, refresh_s: float, *, has_value: bool, extra_stale: bool = False) -> bool:
    if not has_value or extra_stale:
        return True
    if entry.get('error'):
        return True
    obs = entry.get('observed_at')
    if not _dated(obs):
        return True
    if obs > now + TIME_FORWARD_SKEW:
        return True
    return (now - float(obs)) >= refresh_s


def _stale_reason(entry: dict, now: float, stale_s: float, label: str) -> str | None:
    obs = _observation(entry, usable=True)
    err = entry.get('error')
    disposition = _observation_disposition(obs, now, stale_s)
    if disposition == 'unavailable':
        return f'{label}: cached reading unavailable'
    if disposition == 'future':
        return f'{label}: cached reading timestamp is in the future'
    if disposition == 'stale':
        age_m = int((now - obs) // 60)
        failure = '; last refresh failed' if err else ''
        return f'{label}: cached reading stale ({age_m}m old{failure})'
    if err:
        return f'{label}: last refresh failed; showing cached reading'
    return None


def read_github(cache: dict | None, now: float) -> tuple[list | None, float | None, str | None]:
    """Return `(rows, observed_at, gap)` for open GitHub issues from slow cache (zero subprocesses)."""
    entry = _entry(cache, 'github')
    rows = entry.get('rows')
    obs = entry.get('observed_at')
    if not isinstance(rows, list) or not _dated(obs):
        return None, None, None
    gap = _stale_reason(entry, now, GITHUB_STALE_S, 'GitHub')
    return rows, float(obs), gap


def read_releases(cache, now):
    entry = _entry(cache, 'releases')
    rows = entry.get('rows')
    if not isinstance(rows, list) or not _dated(entry.get('observed_at')):
        return [], 'Release catalog unavailable. Only installed versions can be shown.'
    gap = _stale_reason(entry, now, GITHUB_STALE_S, 'Release catalog')
    return rows, gap


def read_closed(cache: dict | None, now: float) -> tuple[list | None, float | None, str | None]:
    """Return `(rows, observed_at, gap)` for closed GitHub issues from slow cache (zero subprocesses)."""
    entry = _entry(cache, 'closed')
    rows = entry.get('rows')
    obs = entry.get('observed_at')
    if not isinstance(rows, list) or not _dated(obs):
        return None, None, None
    gaps = (_stale_reason(entry, now, GITHUB_STALE_S, 'GitHub closed issues'), closed_missing_gap(entry.get('missing')))
    return rows, float(obs), '; '.join(filter(None, gaps)) or None


def closed_missing_gap(missing) -> str | None:
    """Say how many of the week's closed issues the bounded list leaves out."""
    return f'GitHub closed issues: {missing} more not listed' if type(missing) is int and missing > 0 else None


def sleeping_work_for(cache: dict | None, registered, now: float, *,
                      open_worktrees=None, worktrees_root=None) -> dict:
    """Read cached sleeping-work ledger for hot publication (zero Git subprocesses)."""
    from ce_work import projection as proj

    repos = sorted(registered or ())
    entry = _entry(cache, 'sleeping_work')
    summary = entry.get('summary')
    obs = _sleeping_observation(entry)
    cached_repos = entry.get('repos')
    if obs is not None:
        reclassified = proj.reclassify_sleeping_work(
            summary, open_worktrees=open_worktrees, worktrees_root=worktrees_root,
        )
        reclassified['observed_at'] = obs
        gap = None
        if cached_repos != repos:
            gap = 'Sleeping work: repository list changed; awaiting slow refresh'
        else:
            recorded_failures = entry.get('last_failed_repos')
            failed = ([r for r in recorded_failures if isinstance(r, str) and r]
                      if isinstance(recorded_failures, list) else [])
            if entry.get('error') and failed:
                shown = ', '.join(failed[:4]) + (f' (+{len(failed) - 4} more)' if len(failed) > 4 else '')
                gap = f'Sleeping work: last refresh failed for {shown}; showing cached reading'
            else:
                gap = _stale_reason(entry, now, SLEEPING_STALE_S, 'Sleeping work')
        if gap:
            reclassified['stale'] = True
            if reclassified.get('partial') and reclassified.get('gap'):
                reclassified['gap'] = f"{reclassified['gap']}; {gap}"
            else:
                reclassified['gap'] = gap
        return reclassified

    # Cold cache or only an incomplete/failed cold scan exists: surface honest unavailable/incomplete status.
    if isinstance(summary, dict) and isinstance(summary.get('rows'), list):
        reclassified = proj.reclassify_sleeping_work(
            summary, open_worktrees=open_worktrees, worktrees_root=worktrees_root,
        )
        reclassified['complete'] = False
        if not reclassified.get('failed_repos') and not reclassified.get('gap'):
            reclassified['gap'] = 'Sleeping work: cached reading unavailable (awaiting slow refresh)'
        return reclassified

    return {
        'total': 0, 'to_land': 0, 'orphans': 0, 'stale_base': 0, 'merged': 0, 'unknown': 0,
        'complete': False, 'failed_repos': [], 'unavailable': True,
        'gap': 'Sleeping work: cached reading unavailable (awaiting slow refresh)',
        'rows': [],
    }


def _refresh_github_source(source, key: str, prev: dict, now: float) -> dict:
    try:
        rows = source(key)
        if not isinstance(rows, list):
            raise ValueError(f'Malformed {key} payload')
        obs = getattr(source, 'github_at', None) if key == 'github' else now
        obs_at = float(obs) if (_dated(obs) and abs(now - float(obs)) <= 60.0) else now
        missing = {'missing': getattr(source, 'closed_missing', 0)} if key == 'closed' else {}
        return {
            'status': 'ok',
            'observed_at': obs_at,
            'attempted_at': now,
            'error': None,
            'rows': rows,
            **missing,
        }
    except Exception as err:
        prev_rows = prev.get('rows')
        prev_obs = prev.get('observed_at')
        if isinstance(prev_rows, list) and _dated(prev_obs):
            return {
                'status': 'stale',
                'observed_at': float(prev_obs),
                'attempted_at': now,
                'error': type(err).__name__,
                'rows': prev_rows,
                **({'missing': prev['missing']} if 'missing' in prev else {}),
            }
        return {
            'status': 'unavailable',
            'observed_at': None,
            'attempted_at': now,
            'error': type(err).__name__,
            'rows': None,
        }


def _refresh_sleeping_source(repos: list[str], prev: dict, now: float, *,
                             sleeping_builder=None, dev_root=None, worktrees_root=None) -> dict:
    from ce_work import projection as proj

    fn = sleeping_builder or proj.sleeping_work_summary
    kwargs = {}
    if sleeping_builder is None:
        kwargs['row_limit'] = None
    if dev_root is not None:
        kwargs['dev_root'] = dev_root
    if worktrees_root is not None:
        kwargs['worktrees_root'] = worktrees_root
    try:
        summary = fn(repos, open_worktrees=(), **kwargs)
        if not isinstance(summary, dict):
            raise ValueError('Malformed sleeping_work summary')
        if proj._is_complete_sleeping_work(summary):
            return {
                'status': 'ok',
                'observed_at': now,
                'attempted_at': now,
                'error': None,
                'last_failed_repos': [],
                'repos': repos,
                'summary': summary,
            }
        failed_repos = [str(r) for r in (summary.get('failed_repos') or ()) if isinstance(r, str) and r]
        if summary.get('partial') is True and not failed_repos and isinstance(summary.get('rows'), list):
            return {
                'status': 'partial',
                'observed_at': now,
                'attempted_at': now,
                'error': None,
                'last_failed_repos': [],
                'repos': repos,
                'summary': summary,
            }
        prev_summary = prev.get('summary')
        prev_obs = prev.get('observed_at')
        prev_usable = (
            proj._is_complete_sleeping_work(prev_summary)
            or (isinstance(prev_summary, dict) and prev_summary.get('partial') is True
                and not prev_summary.get('failed_repos') and isinstance(prev_summary.get('rows'), list))
        )
        if prev_usable and _dated(prev_obs) and prev.get('repos') == repos:
            return {
                'status': 'stale',
                'observed_at': float(prev_obs),
                'attempted_at': now,
                'error': 'incomplete',
                'last_failed_repos': failed_repos,
                'repos': repos,
                'summary': prev_summary,
            }
        return {
            'status': 'unavailable',
            'observed_at': None,
            'attempted_at': now,
            'error': 'incomplete',
            'last_failed_repos': failed_repos,
            'repos': repos,
            'summary': summary,
        }
    except Exception as err:
        prev_summary = prev.get('summary')
        prev_obs = prev.get('observed_at')
        prev_usable = (
            proj._is_complete_sleeping_work(prev_summary)
            or (isinstance(prev_summary, dict) and prev_summary.get('partial') is True
                and not prev_summary.get('failed_repos') and isinstance(prev_summary.get('rows'), list))
        )
        if prev_usable and _dated(prev_obs) and prev.get('repos') == repos:
            return {
                'status': 'stale',
                'observed_at': float(prev_obs),
                'attempted_at': now,
                'error': type(err).__name__,
                'last_failed_repos': [],
                'repos': repos,
                'summary': prev_summary,
            }
        return {
            'status': 'unavailable',
            'observed_at': None,
            'attempted_at': now,
            'error': type(err).__name__,
            'last_failed_repos': [],
            'repos': repos,
            'summary': None,
        }


def refresh(admin, root: pathlib.Path | str | None = None, *, now: float | None = None,
            force: bool = False, source=None, sleeping_builder=None,
            dev_root=None, worktrees_root=None, clock=time.time) -> dict:
    """Refresh due slow inputs (GitHub open/closed, sleeping-work Git) and atomically swap cache.

    Never acquires `om.lock` and never writes `om-status.json` or `/run/ce-admin/om/om.json`.
    """
    from ce_work import projection as proj
    from ce_work import status as om_st

    ts = clock() if now is None else float(now)
    adm = admin() if callable(admin) else admin
    mon_root = pathlib.Path(root) if root is not None else (c.VAR / 'monitor')
    previous = load_checked(mon_root)
    prev = previous.data
    repos = sorted(getattr(adm, 'registered', ()) or ())

    prev_gh = _entry(prev, 'github')
    prev_closed = _entry(prev, 'closed')
    prev_sleep = _entry(prev, 'sleeping_work')
    prev_releases = _entry(prev, 'releases')

    import ce_kit
    due_releases = ce_kit.uses_releases() and (force or _is_due(
        prev_releases, ts, RELEASE_REFRESH_S, has_value=isinstance(prev_releases.get('rows'), list)))
    due_gh = force or _is_due(prev_gh, ts, GITHUB_REFRESH_S, has_value=isinstance(prev_gh.get('rows'), list))
    due_closed = force or _is_due(prev_closed, ts, GITHUB_REFRESH_S, has_value=isinstance(prev_closed.get('rows'), list))
    prev_sleep_summary = prev_sleep.get('summary')
    prev_sleep_has_value = (
        proj._is_complete_sleeping_work(prev_sleep_summary)
        or (isinstance(prev_sleep_summary, dict) and prev_sleep_summary.get('partial') is True
            and isinstance(prev_sleep_summary.get('rows'), list))
    )
    due_sleep = force or _is_due(
        prev_sleep, ts, SLEEPING_REFRESH_S,
        has_value=prev_sleep_has_value,
        extra_stale=prev_sleep.get('repos') != repos,
    )
    due_names = [name for name, due in (
        ('github', due_gh), ('closed', due_closed), ('sleeping_work', due_sleep), ('releases', due_releases),
    ) if due]
    if not due_names:
        return {
            'status': 'fresh',
            'skipped': True,
            'changed': False,
            'updated_at': prev.get('updated_at'),
            'refreshed': [],
        }

    src = source if source is not None else om_st.Sources(adm)
    updated = {
        'schema': SCHEMA,
        'updated_at': ts,
        'github': prev_gh,
        'closed': prev_closed,
        'sleeping_work': prev_sleep,
        'releases': prev_releases,
    }

    tasks = {}
    if due_releases:
        tasks['releases'] = lambda: _refresh_github_source(src, 'releases', prev_releases, ts)
    if due_gh:
        tasks['github'] = lambda: _refresh_github_source(src, 'github', prev_gh, ts)
    if due_closed:
        src.closed_known = prev_closed['rows'] if prev_closed.get('missing') == 0 else ()
        tasks['closed'] = lambda: _refresh_github_source(src, 'closed', prev_closed, ts)
    if due_sleep:
        tasks['sleeping_work'] = lambda: _refresh_sleeping_source(
            repos, prev_sleep, ts,
            sleeping_builder=sleeping_builder, dev_root=dev_root, worktrees_root=worktrees_root,
        )
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(tasks))) as pool:
        futures = {name: pool.submit(fn) for name, fn in tasks.items()}
        for name, fut in futures.items():
            updated[name] = fut.result()

    after = content_signature(updated)
    save_atomic(mon_root, updated)
    # Compare both sides at commit time, including recovery after a timer-only stale publication.
    compared_at = clock() if now is None else ts
    return {
        'status': 'refreshed',
        'skipped': False,
        'changed': previous.signature.token(compared_at) != after.token(compared_at),
        'updated_at': ts,
        'refreshed': sorted(tasks),
        'sources': {name: updated[name].get('status') for name in _SOURCES},
    }
