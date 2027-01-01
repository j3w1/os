#!/usr/bin/env python3
"""Release build, verification, container trial, and release-notes tool for OS.

Subcommands:
  select-commit   Pick the newest main commit with a passing full Main run
                  and compute the next 0.6.N version (starting at 0.6.630).
  build-archive   Build deterministic os-0.6.N.tar.gz from a commit via `git archive`,
                  embedding VERSION, RELEASE.json and a fresh SHA256SUMS.
  verify-archive  Validate a built os-0.6.N.tar.gz structure, metadata and SHA256SUMS.
  run-trial       Run the throwaway Arch Linux + systemd PID 1 recovery install/upgrade
                  trial (and negative-control failed-install check).
  select-ship     Validate an open v0.6.N pre-release to promote with Ship.
  render-notes    Render release notes in the agreed order: previous release link,
                  headline, supplied text or automatic New and Fixes sections,
                  and every pull request with author and number.
"""
from __future__ import annotations

import argparse
import datetime
import gzip
import hashlib
import io
import json
import os
import pathlib
import re
import runpy
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import unicodedata
import urllib.error
import urllib.request
from typing import Any, Callable

# Use the checked-out settings table, never Python from an archive being inspected.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'kit/lib'))
import om_settings

FIRST_NUMBER = 630
VERSION_RE = re.compile(r'^0\.6\.([0-9]+)$')
TAG_RE = re.compile(r'^v(0\.6\.([0-9]+))$')
ARCHIVE_RE = re.compile(r'^os-(0\.6\.[0-9]+)\.tar\.gz$')
SHA40_RE = re.compile(r'^[0-9a-f]{40}$')

# Only full runs on main count; pull_request and workflow_call short runs never qualify.
MAIN_WORKFLOW_EVENTS = frozenset({'push', 'workflow_dispatch'})
PENDING_RUN_STATUSES = frozenset({'queued', 'in_progress', 'waiting', 'pending', 'requested'})
DEFAULT_WAIT_SECONDS = 480
DEFAULT_POLL_INTERVAL = 15
PLANNED_CUT_SCHEDULE = '19:05 China time (11:05 UTC daily)'
CHINA_TZ = datetime.timezone(datetime.timedelta(hours=8))
ISO8601_TIMESTAMP_RE = re.compile(
    r'\A[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])'
    r'T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]{1,6})?'
    r'(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])\Z'
)
URGENT_LINE_PREFIX = 'Urgent: '
PREV_RELEASE_LINE_PREFIX = 'Previous release: '
FIRST_RELEASE_LINE_PREFIX = 'First public release of OS '
RELEASE_NOTES_LINE0_PREFIXES = (PREV_RELEASE_LINE_PREFIX, FIRST_RELEASE_LINE_PREFIX)
MAX_URGENT_REASON_LEN = 200
URGENT_ALLOWED_PUNCT = frozenset(".,;:!?'\"()/#+-")
# Unicode Default_Ignorable_Code_Point letters and blank hieroglyph Lo code points.
URGENT_IGNORABLE_LETTERS = frozenset('\u115f\u1160\u3164\uffa0\U00013441\U00013442')
URGENT_REASON_RULE = (
    f"Urgent reason must be one plain line (up to {MAX_URGENT_REASON_LEN} characters) "
    "using only letters, digits, spaces, and . , ; : ! ? ' \" ( ) / # + -, "
    "with at least one letter or digit."
)

# Exact allowed symlink in a release archive (CLAUDE.md -> AGENTS.md).
ALLOWED_SYMLINKS = {'CLAUDE.md': 'AGENTS.md'}

# Single authoritative list of installer files: install.sh, the installing/recovery kit,
# release verification/build scripts, settings example, machine assets, and runtime policy
# documents installed into /usr/local/lib/om/docs. When in doubt, a file belongs here.
INSTALLER_FILE_PATTERNS = (
    'install.sh',
    'VERSION',
    '.github/workflows/cut-release.yml',
    '.github/workflows/ship-release.yml',
    '.github/workflows/pr.yml',
    'kit/**',
    'settings.example.toml',
    'machines/**',
    'tools/verify-release.py',
    'tools/make-manifest.py',
    'tools/build-release.py',
    'docs/agents/ROLES.md',
    'docs/run/ADMIN.md',
    'docs/agents/HERMES.md',
    'docs/browser/BROWSER.md',
    'docs/agents/MODEL-STRATEGY.md',
    'docs/run/PROJECTS.md',
    'docs/run/MAINTAIN.md',
    'docs/run/PREVIEWS.md',
    'docs/secure/SECRETS.md',
    'docs/run/TRAPS.md',
    'docs/agents/ORCA.md',
)

FIX_LABELS = frozenset({'bug', 'fix', 'bugfix', 'regression', 'security', 'hotfix'})
NEW_LABELS = frozenset({'feature', 'enhancement', 'new'})
GENERIC_LABELS = frozenset({'bug', 'fix', 'bugfix', 'regression', 'feature', 'enhancement', 'new', 'complex', 'standard'})
FIX_TITLE_RE = re.compile(r'\b(fix|fixes|fixed|repair|repairs|repaired|prevent|prevents|stop|stops|harden|correct|corrects)\b', re.IGNORECASE)
RELEASE_NOTE_HEADING_RE = re.compile(r'(?m)^##\s+Release note\s*$')
NEXT_HEADING_RE = re.compile(r'(?m)^##\s+')
HTML_COMMENT_RE = re.compile(r'<!--.*?-->', re.DOTALL)
# What may stand before a block in a line: blanks, quote signs and list markers, in any mix.
BLOCK_PREFIX_RE = re.compile(r'(?: |>|(?:[-*+]|[0-9]{1,9}[.)])(?= ))*')
CODE_FENCE_RE = re.compile(r'(`{3,})[^`]*$|(~{3,})')
CODE_SPAN_RE = re.compile(r'(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)')
LEFT_OUT_TEXT = '(text left out)'
SITE_PAGES = ('start', 'fix', 'turn', 'reach', 'server', 'parts')
SITE_FOOTER_COMMIT_RE = re.compile(
    r'<div\s+class="docs-footer-meta">\s*<span>Commit\s+([0-9a-f]{40})</span>'
)
SITE_FETCH_MAX_BYTES = 2 * 1024 * 1024
REPO_PART_RE = re.compile(r'^[A-Za-z0-9._-]+$')

LAYOUT_TRANSITION_NOTICE = (
    'Important: This version is not installed by the normal update. '
    'It needs the manual steps in MAINTAIN.md, '
    'after rehearsing with this exact published archive (`REHEARSAL.md`). '
    'Do not offer this release on an ordinary install card.'
)
TRANSITION_REFUSAL_SENTENCE = (
    "Incompatible OS layout. Follow the target release's manual migration steps. "
    "Run no other update meanwhile."
)


class ReleaseError(RuntimeError):
    """Fail-closed release error."""


def _run(argv: list[str], *, cwd: pathlib.Path | None = None, input_bytes: bytes | None = None,
         env: dict[str, str] | None = None, timeout: int | None = 300,
         binary: bool = False) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            argv,
            cwd=str(cwd) if cwd is not None else None,
            input=input_bytes,
            env=env,
            capture_output=True,
            text=not binary,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReleaseError(f'Command failed ({argv[0]}): {type(exc).__name__}: {exc}') from None


def _git(git_dir: pathlib.Path, *args: str, binary: bool = False, timeout: int = 120) -> subprocess.CompletedProcess:
    return _run(['git', '-C', str(git_dir), *args], binary=binary, timeout=timeout)


def _gh_api_request(
    endpoint: str,
    *,
    method: str = 'GET',
    body: dict[str, Any] | None = None,
    input_file: pathlib.Path | None = None,
    content_type: str | None = None,
    accept: str | None = None,
    raw_response: bool = False,
) -> tuple[int, Any]:
    """Execute one GitHub REST API call via `gh api -i`, returning (http_status, parsed_body).

    Never treats a network/CLI/server error as 404: missing HTTP status raises ReleaseError.
    """
    cmd = ['gh', 'api', '-i', '--method', method]
    if content_type:
        cmd.extend(['-H', f'Content-Type: {content_type}'])
    if accept:
        cmd.extend(['-H', f'Accept: {accept}'])
    payload_bytes: bytes | None = None
    if input_file is not None:
        cmd.extend(['--input', str(input_file)])
    elif body is not None:
        cmd.extend(['--input', '-'])
        payload_bytes = json.dumps(body).encode('utf-8')
    cmd.append(endpoint)
    proc = _run(cmd, input_bytes=payload_bytes, binary=True, timeout=180)
    raw = proc.stdout or b''
    if not raw.startswith(b'HTTP/'):
        err = (proc.stderr or raw).decode('utf-8', 'replace').strip().splitlines()
        msg = err[-1][:240] if err else f'exit {proc.returncode}'
        raise ReleaseError(f'GitHub API transport error for {method} {endpoint}: {msg}')

    # Strip one or more HTTP header blocks (e.g. 100 Continue / redirects) to reach the final response.
    rest = raw
    status_code: int | None = None
    while rest.startswith(b'HTTP/'):
        sep_idx = rest.find(b'\r\n\r\n')
        sep_len = 4
        lf_idx = rest.find(b'\n\n')
        if lf_idx != -1 and (sep_idx == -1 or lf_idx < sep_idx):
            sep_idx = lf_idx
            sep_len = 2
        if sep_idx == -1:
            raise ReleaseError(f'Malformed HTTP response headers from GitHub API for {method} {endpoint}.')
        header_block = rest[:sep_idx].decode('iso-8859-1', 'replace')
        first_line = header_block.splitlines()[0] if header_block.splitlines() else ''
        m = re.match(r'^HTTP/[0-9.]+\s+([0-9]{3})\b', first_line)
        if not m:
            raise ReleaseError(f'Unparseable HTTP status line for {method} {endpoint}: {first_line!r}')
        status_code = int(m.group(1))
        rest = rest[sep_idx + sep_len:]
        if status_code not in (100, 301, 302, 303, 307, 308):
            break

    if status_code is None:
        raise ReleaseError(f'Missing HTTP status for {method} {endpoint}.')
    if raw_response:
        return status_code, rest
    if not rest.strip():
        return status_code, None
    try:
        return status_code, json.loads(rest.decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as exc:
        if status_code >= 400:
            return status_code, {'message': rest.decode('utf-8', 'replace')[:240]}
        raise ReleaseError(f'GitHub API returned invalid JSON for {method} {endpoint}: {exc}') from None


def _gh_api_json(endpoint: str, *, paginate: bool = False) -> Any:
    cmd = ['gh', 'api']
    if paginate:
        cmd.extend(['--paginate', '--slurp'])
    cmd.append(endpoint)
    proc = _run(cmd, timeout=120)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or '').strip().splitlines()
        msg = detail[-1][:240] if detail else f'exit {proc.returncode}'
        raise ReleaseError(f'GitHub API failed for {endpoint}: {msg}')
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise ReleaseError(f'GitHub API returned invalid JSON for {endpoint}: {exc}') from None


def _gh_paginated_list(
    endpoint: str,
    *,
    key: str | None = None,
    max_pages: int | None = None,
    strict_items: bool = False,
) -> list[dict]:
    if max_pages is not None:
        items: list[dict] = []
        sep = '&' if '?' in endpoint else '?'
        for page_num in range(1, max_pages + 1):
            page = _gh_api_json(f'{endpoint}{sep}page={page_num}')
            rows = page if key is None else (page.get(key) if isinstance(page, dict) else None)
            if not isinstance(rows, list):
                raise ReleaseError(f'Unexpected GitHub API payload for {endpoint} page {page_num}.')
            if strict_items and any(not isinstance(row, dict) for row in rows):
                raise ReleaseError(f'GitHub returned an unreadable entry for {endpoint} page {page_num}; nothing published.')
            items.extend(row for row in rows if isinstance(row, dict))
            if len(rows) < 100:
                break
        return items
    pages = _gh_api_json(endpoint, paginate=True)
    items = []
    if not isinstance(pages, list):
        raise ReleaseError(f'Unexpected paginated GitHub API payload for {endpoint}.')
    for page in pages:
        if key is None:
            if not isinstance(page, list):
                raise ReleaseError(f'Expected list page for {endpoint}.')
            if strict_items and any(not isinstance(row, dict) for row in page):
                raise ReleaseError(f'GitHub returned an unreadable entry for {endpoint}; nothing published.')
            items.extend(row for row in page if isinstance(row, dict))
        else:
            if not isinstance(page, dict) or not isinstance(page.get(key), list):
                raise ReleaseError(f'Expected object with {key!r} list for {endpoint}.')
            if strict_items and any(not isinstance(row, dict) for row in page[key]):
                raise ReleaseError(f'GitHub returned an unreadable entry for {endpoint}; nothing published.')
            items.extend(row for row in page[key] if isinstance(row, dict))
    return items


def _sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def parse_version_number(version: str) -> int:
    match = VERSION_RE.fullmatch(version or '')
    if not match:
        raise ReleaseError(f'Invalid version {version!r}; expected 0.6.N.')
    return int(match.group(1))


def parse_tag_number(tag: str) -> int | None:
    match = TAG_RE.fullmatch(tag or '')
    return int(match.group(2)) if match else None


def is_full_green_run(jobs: list[dict]) -> bool:
    """Cut requires exactly one successful job per subject, static checks, Pod checks and the inventory."""
    groups = runpy.run_path(str(pathlib.Path(__file__).with_name('ci-groups.py')))['GROUPS']
    expected = {'static', 'Check the full test inventory', 'Pod checks', *groups}
    if not jobs or len(jobs) != 11 or len(expected) != 11:
        return False
    for job in jobs:
        if (not isinstance(job, dict) or job.get('status') != 'completed'
                or job.get('conclusion') != 'success' or not isinstance(job.get('name'), str)
                or job['name'] not in expected):
            return False
        expected.remove(job['name'])
    return not expected


POD_RUNNER_CMD_RE = re.compile(r'^python3\s+-B\s+tests/pod/run_pod_checks\.py(?:\s+--jobs\s+[1-9]\d*)?$')
POD_CI_GATE_CMD_RE = re.compile(r'^python3\s+tools/build-release\.py\s+check-pod-ci$')


def check_pod_ci_workflow(
    repo_root: pathlib.Path | None = None,
    *,
    main_wf: dict[str, Any] | None = None,
    pr_wf: dict[str, Any] | None = None,
) -> list[str]:
    """Independently verify that Main and PR workflows require unconditional full Pod checks."""
    import yaml

    root = pathlib.Path(__file__).resolve().parents[1] if repo_root is None else pathlib.Path(repo_root)
    findings: list[str] = []
    if main_wf is None:
        main_path = root / '.github/workflows/main.yml'
        if not main_path.is_file():
            return ['missing .github/workflows/main.yml']
        main_wf = yaml.safe_load(main_path.read_text(encoding='utf-8'))
    if pr_wf is None:
        pr_path = root / '.github/workflows/pr.yml'
        if not pr_path.is_file():
            return ['missing .github/workflows/pr.yml']
        pr_wf = yaml.safe_load(pr_path.read_text(encoding='utf-8'))

    if not isinstance(main_wf, dict) or not isinstance(main_wf.get('jobs'), dict):
        findings.append('main.yml has no jobs mapping')
    else:
        pod_job = main_wf['jobs'].get('pod')
        if not isinstance(pod_job, dict):
            findings.append('main.yml is missing required `pod` job')
        else:
            if pod_job.get('name') != 'Pod checks':
                findings.append(f"main.yml pod job name must be 'Pod checks' (got {pod_job.get('name')!r})")
            if 'if' in pod_job:
                findings.append('main.yml pod job must not have a conditional `if:`')
            if pod_job.get('continue-on-error'):
                findings.append('main.yml pod job must not set continue-on-error')
            steps = pod_job.get('steps')
            if not isinstance(steps, list) or not steps:
                findings.append('main.yml pod job has no steps')
            else:
                runner_steps = []
                for idx, step in enumerate(steps):
                    if not isinstance(step, dict):
                        findings.append(f'main.yml pod step {idx} is malformed')
                        continue
                    if 'if' in step:
                        findings.append(f'main.yml pod step {idx} must not have a conditional `if:`')
                    if step.get('continue-on-error'):
                        findings.append(f'main.yml pod step {idx} must not set continue-on-error')
                    run_cmd = step.get('run')
                    if isinstance(run_cmd, str) and 'run_pod_checks.py' in run_cmd:
                        runner_steps.append(run_cmd)
                if len(runner_steps) != 1:
                    findings.append(f'main.yml pod job must invoke run_pod_checks.py exactly once (found {len(runner_steps)})')
                else:
                    cmd = runner_steps[0].strip()
                    if '\n' in cmd or not POD_RUNNER_CMD_RE.fullmatch(cmd):
                        findings.append(f'main.yml pod runner invocation must be full and unconditional (got {cmd!r})')

        static_job = main_wf['jobs'].get('static')
        if not isinstance(static_job, dict):
            findings.append('main.yml is missing required `static` job')
        else:
            if 'if' in static_job:
                findings.append('main.yml static job must not have a conditional `if:`')
            if static_job.get('continue-on-error'):
                findings.append('main.yml static job must not set continue-on-error')
            static_steps = static_job.get('steps') or []
            if not any(
                isinstance(s, dict)
                and 'if' not in s
                and not s.get('continue-on-error')
                and isinstance(s.get('run'), str)
                and '\n' not in s['run'].strip()
                and POD_CI_GATE_CMD_RE.fullmatch(s['run'].strip())
                for s in static_steps
            ):
                findings.append('main.yml static job must unconditionally run `python3 tools/build-release.py check-pod-ci`')

    if not isinstance(pr_wf, dict) or not isinstance(pr_wf.get('jobs'), dict):
        findings.append('pr.yml has no jobs mapping')
    else:
        checks_job = pr_wf['jobs'].get('checks')
        if not isinstance(checks_job, dict):
            findings.append('pr.yml is missing required `checks` job')
        else:
            if checks_job.get('uses') != './.github/workflows/main.yml':
                findings.append('pr.yml checks job must call ./.github/workflows/main.yml')
            if 'if' in checks_job:
                findings.append('pr.yml checks job must not have a conditional `if:`')
            if checks_job.get('continue-on-error'):
                findings.append('pr.yml checks job must not set continue-on-error')
        verify_job = pr_wf['jobs'].get('verify')
        if not isinstance(verify_job, dict) or verify_job.get('name') != 'PR checks passed':
            findings.append('pr.yml is missing required `PR checks passed` aggregate job')
        else:
            if verify_job.get('continue-on-error'):
                findings.append('pr.yml verify job must not set continue-on-error')
            needs = verify_job.get('needs')
            needs_list = [needs] if isinstance(needs, str) else list(needs or ())
            if 'checks' not in needs_list:
                findings.append('pr.yml verify job must depend on `checks`')
            verify_steps = verify_job.get('steps') or []
            if not any(
                isinstance(s, dict)
                and not s.get('continue-on-error')
                and 'if' not in s
                and isinstance(s.get('env'), dict)
                and s['env'].get('CHECKS') == '${{ needs.checks.result }}'
                and isinstance(s.get('run'), str)
                and 'test "$CHECKS" = success' in s['run']
                for s in verify_steps
            ):
                findings.append('pr.yml verify job must enforce `test "$CHECKS" = success` without continue-on-error')

    if repo_root is not None or (main_wf is not None and pr_wf is not None):
        if repo_root is not None:
            for rel in ('kit/lib/pod/__init__.py', 'tests/pod/run_pod_checks.py'):
                if not (root / rel).is_file():
                    findings.append(f'missing required Pod CI path: {rel}')
    return findings


def _cmd_check_pod_ci(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.repo).resolve() if args.repo else pathlib.Path(__file__).resolve().parents[1]
    findings = check_pod_ci_workflow(root)
    if findings:
        print('FAIL pod-ci: ' + str(len(findings)) + ' issue(s) found.')
        for line in findings:
            print('  ' + line)
        return 1
    print('PASS pod-ci: unconditional full Pod checks job wired into Main, PR aggregate and Cut.')
    return 0


def select_green_commit(
    *,
    main_commits: list[str],
    runs: list[dict],
    jobs_for_run: Callable[[int], list[dict]],
    existing_tags: dict[str, str],
    existing_releases: list[dict],
    is_ancestor: Callable[[str, str], bool],
    tree_for_commit: Callable[[str], str],
    branch: str = 'main',
    first_number: int = FIRST_NUMBER,
) -> dict[str, Any]:
    """Select the newest main commit with a passing full Main run and next 0.6.N."""
    if not main_commits:
        raise ReleaseError('No commits found on main.')
    for sha in main_commits:
        if not SHA40_RE.fullmatch(sha):
            raise ReleaseError(f'Invalid commit SHA on main: {sha!r}')

    runs_by_sha: dict[str, list[dict]] = {}
    for run in runs:
        if not isinstance(run, dict):
            continue
        sha = str(run.get('head_sha') or '')
        if (
            SHA40_RE.fullmatch(sha)
            and run.get('head_branch') == branch
            and run.get('event') in MAIN_WORKFLOW_EVENTS
            and run.get('status') == 'completed'
            and run.get('conclusion') == 'success'
        ):
            runs_by_sha.setdefault(sha, []).append(run)

    selected_sha: str | None = None
    selected_run: dict | None = None
    for sha in main_commits:
        for run in runs_by_sha.get(sha, ()):
            run_id = run.get('id')
            if not isinstance(run_id, int):
                continue
            if is_full_green_run(jobs_for_run(run_id)):
                selected_sha = sha
                selected_run = run
                break
        if selected_sha is not None:
            break

    if selected_sha is None or selected_run is None:
        raise ReleaseError(
            f'No {branch} commit has a passing full Main run; no release cut.'
        )

    existing_numbers: list[int] = []
    versioned_tags: dict[int, tuple[str, str]] = {}
    for tag_name, tag_sha in existing_tags.items():
        num = parse_tag_number(tag_name)
        if num is not None:
            existing_numbers.append(num)
            versioned_tags[num] = (tag_name, tag_sha)

    release_tags: set[str] = set()
    for rel in existing_releases:
        if not isinstance(rel, dict):
            continue
        tag_name = str(rel.get('tag_name') or '')
        if tag_name:
            release_tags.add(tag_name)
            num = parse_tag_number(tag_name)
            if num is not None:
                existing_numbers.append(num)

    next_number = first_number if not existing_numbers else max(max(existing_numbers) + 1, first_number)
    version = f'0.6.{next_number}'
    tag = f'v{version}'

    if tag in existing_tags or tag in release_tags:
        raise ReleaseError(f'Tag or release {tag} already exists; refusing to overwrite.')

    for _, (old_tag, old_sha) in sorted(versioned_tags.items(), reverse=True):
        if old_sha == selected_sha:
            raise ReleaseError(
                f'Newest green commit {selected_sha} is already released as {old_tag}; nothing new to cut.'
            )

    if versioned_tags:
        highest_num = max(versioned_tags)
        highest_tag, highest_sha = versioned_tags[highest_num]
        if SHA40_RE.fullmatch(highest_sha) and is_ancestor(selected_sha, highest_sha):
            raise ReleaseError(
                f'Newest green commit {selected_sha} is not newer than existing release {highest_tag} ({highest_sha}).'
            )

    # Previous version for the upgrade trial: prefer highest published (non-prerelease) v0.6.N,
    # falling back to highest non-draft pre-release v0.6.N if none has been shipped yet.
    non_draft_versioned: list[tuple[int, dict]] = []
    for rel in existing_releases:
        if not isinstance(rel, dict) or rel.get('draft'):
            continue
        num = parse_tag_number(str(rel.get('tag_name') or ''))
        if num is not None:
            non_draft_versioned.append((num, rel))

    published = [(num, rel) for num, rel in non_draft_versioned if not rel.get('prerelease')]
    candidates = published if published else non_draft_versioned
    prev_tag = ''
    prev_version = ''
    prev_sha = ''
    if candidates:
        prev_num, prev_rel = max(candidates, key=lambda pair: pair[0])
        prev_tag = str(prev_rel['tag_name'])
        prev_version = f'0.6.{prev_num}'
        prev_sha = str(existing_tags.get(prev_tag) or '')
        if not SHA40_RE.fullmatch(prev_sha):
            raise ReleaseError(
                f'Previous release {prev_tag} has no valid commit tag in git; cannot bind upgrade trial.'
            )
        expected_asset = f'os-{prev_version}.tar.gz'
        asset_names = {
            str(a.get('name') or '')
            for a in (prev_rel.get('assets') or ())
            if isinstance(a, dict)
        }
        if expected_asset not in asset_names:
            raise ReleaseError(
                f'Previous release {prev_tag} is missing required archive asset {expected_asset}.'
            )

    tree_sha = tree_for_commit(selected_sha)
    if not SHA40_RE.fullmatch(tree_sha):
        raise ReleaseError(f'Could not resolve tree SHA for {selected_sha}.')

    notes_prev_tag, notes_prev_version, notes_prev_sha = _latest_complete_release(
        existing_tags, existing_releases
    )
    if not notes_prev_tag:
        notes_prev_tag, notes_prev_version, notes_prev_sha = prev_tag, prev_version, prev_sha

    return {
        'sha': selected_sha,
        'tree': tree_sha,
        'version': version,
        'tag': tag,
        'prev_tag': prev_tag,
        'prev_version': prev_version,
        'prev_sha': prev_sha,
        'notes_prev_tag': notes_prev_tag,
        'notes_prev_version': notes_prev_version,
        'notes_prev_sha': notes_prev_sha,
        'run_id': str(selected_run['id']),
        'run_url': str(selected_run.get('html_url') or ''),
    }


def _highest_versioned_tag(existing_tags: dict[str, str]) -> tuple[str, str]:
    versioned: list[tuple[int, str, str]] = []
    for tag_name, tag_sha in existing_tags.items():
        num = parse_tag_number(tag_name)
        if num is not None:
            versioned.append((num, tag_name, tag_sha))
    if not versioned:
        return '', ''
    _, tag_name, tag_sha = max(versioned, key=lambda item: item[0])
    return tag_name, tag_sha


def _latest_complete_release(
    existing_tags: dict[str, str],
    existing_releases: list[dict],
) -> tuple[str, str, str]:
    """Return (tag, version, sha) for the newest complete non-draft v0.6.N release (including pre-releases)."""
    complete: list[tuple[int, str, str, str]] = []
    for rel in existing_releases:
        if not isinstance(rel, dict) or rel.get('draft'):
            continue
        tag_name = str(rel.get('tag_name') or '')
        num = parse_tag_number(tag_name)
        if num is None:
            continue
        version = f'0.6.{num}'
        tag_sha = str(existing_tags.get(tag_name) or '')
        if not SHA40_RE.fullmatch(tag_sha):
            continue
        expected_asset = f'os-{version}.tar.gz'
        asset_names = {
            str(a.get('name') or '')
            for a in (rel.get('assets') or ())
            if isinstance(a, dict)
        }
        if expected_asset not in asset_names:
            continue
        complete.append((num, tag_name, version, tag_sha))
    if not complete:
        return '', '', ''
    _, tag_name, version, tag_sha = max(complete, key=lambda item: item[0])
    return tag_name, version, tag_sha


def _incomplete_release_fault(
    tag: str,
    sha: str,
    existing_releases: list[dict],
) -> str | None:
    """Return a fault message with a safe repair step if reserved `tag` lacks a complete non-draft release."""
    version = tag.removeprefix('v')
    expected_asset = f'os-{version}.tar.gz'
    matching = [
        rel for rel in existing_releases
        if isinstance(rel, dict) and str(rel.get('tag_name') or '') == tag
    ]
    for rel in matching:
        if rel.get('draft'):
            continue
        asset_names = {
            str(a.get('name') or '')
            for a in (rel.get('assets') or ())
            if isinstance(a, dict)
        }
        if expected_asset in asset_names:
            return None
    if any(not rel.get('draft') for rel in matching):
        return (
            f'Version {tag} ({sha[:12]}) is half-finished: release is missing archive {expected_asset}. '
            f'Never delete a published release; verify and upload {expected_asset} to {tag} at {sha[:12]} '
            'or cut the next version from a newer commit.'
        )
    if matching:
        return (
            f'Version {tag} ({sha[:12]}) is half-finished: tag exists with a draft release. '
            f'Verify the original attested archive {expected_asset} and tag {tag} at {sha[:12]} '
            f'(finishing the upload if needed) and complete publication on GitHub Releases '
            f'(only if no routine release has published today (China time) and no Cut is running), or — only if '
            f'the OS lead independently confirms {tag} was never published or downloadable — remove the '
            f'draft and tag {tag} by hand and re-run Cut release.'
        )
    return (
        f'Version {tag} ({sha[:12]}) is half-finished: tag exists without a GitHub release. '
        f'Verify the original attested archive {expected_asset} and finish creating the {tag} release '
        f'at {sha[:12]} on GitHub Releases '
        f'(only if no routine release has published today (China time) and no Cut is running), or — only if '
        f'the OS lead independently confirms {tag} '
        f'was never published or downloadable — remove the tag {tag} by hand and re-run Cut release.'
    )


def _classify_target_runs(
    runs: list[dict],
    *,
    target_sha: str,
    branch: str,
    jobs_for_run: Callable[[int], list[dict]],
) -> tuple[str, dict | None]:
    matching = [
        run for run in runs
        if isinstance(run, dict)
        and str(run.get('head_sha') or '') == target_sha
        and run.get('head_branch') == branch
        and run.get('event') in MAIN_WORKFLOW_EVENTS
    ]
    for run in matching:
        run_id = run.get('id')
        if (
            run.get('status') == 'completed'
            and run.get('conclusion') == 'success'
            and isinstance(run_id, int)
            and is_full_green_run(jobs_for_run(run_id))
        ):
            return 'green', run
    for run in matching:
        if run.get('status') in PENDING_RUN_STATUSES:
            return 'pending', run
    if matching:
        newest = matching[0]
        if newest.get('conclusion') == 'cancelled':
            return 'cancelled', newest
        if newest.get('status') == 'completed' and newest.get('conclusion') == 'success':
            return 'incomplete', newest
        return 'red', newest
    return 'missing', None


def _is_urgent_letter_or_digit(ch: str) -> bool:
    if ch in URGENT_IGNORABLE_LETTERS:
        return False
    cat = unicodedata.category(ch)
    return cat[0] == 'L' or cat == 'Nd'


def clean_urgent_reason(raw: str) -> str:
    """Validate and normalize a single-line plain-text urgent Cut reason, or return '' when empty."""
    if not isinstance(raw, str):
        raise ReleaseError(URGENT_REASON_RULE)
    if raw == '':
        return ''
    if len(raw) > MAX_URGENT_REASON_LEN or not all(
        ch == ' ' or ch in URGENT_ALLOWED_PUNCT or _is_urgent_letter_or_digit(ch) for ch in raw
    ):
        raise ReleaseError(URGENT_REASON_RULE)
    cleaned = ' '.join(part for part in raw.split(' ') if part)
    if not cleaned or not any(_is_urgent_letter_or_digit(ch) for ch in cleaned):
        raise ReleaseError(URGENT_REASON_RULE)
    return cleaned


def extract_urgent_reason(body: Any, *, strict: bool = False) -> str:
    """Return the fixed header 'Urgent: <reason>' at line 2 of render_notes output, or ''."""
    if not isinstance(body, str):
        if strict:
            raise ReleaseError('Release notes body is missing or unreadable.')
        return ''
    if not body:
        return ''
    lines = body.replace('\r\n', '\n').split('\n')
    if (
        len(lines) < 3
        or not lines[0].startswith(RELEASE_NOTES_LINE0_PREFIXES)
        or '<!--' in lines[0]
        or lines[1] != ''
    ):
        return ''
    line2 = lines[2]
    if not line2.casefold().startswith('urgent:'):
        return ''
    if len(lines) < 4 or lines[3] != '' or not line2.startswith(URGENT_LINE_PREFIX):
        if strict:
            raise ReleaseError('Release notes contain a malformed "Urgent:" header line.')
        return ''
    tail = line2[len(URGENT_LINE_PREFIX):]
    try:
        cleaned = clean_urgent_reason(tail)
    except ReleaseError:
        if strict:
            raise
        return ''
    if not cleaned or tail != cleaned:
        if strict:
            raise ReleaseError('Release notes contain a malformed "Urgent:" header line.')
        return ''
    return cleaned


def _parse_china_time(raw: Any, label: str) -> datetime.datetime:
    """Strictly parse an RFC 3339 / ISO-8601 timestamp with explicit offset into China time (UTC+8)."""
    if not isinstance(raw, str) or not raw:
        raise ReleaseError(f'{label} has an unreadable timestamp ({raw!r}); nothing published.')
    if not ISO8601_TIMESTAMP_RE.fullmatch(raw):
        raise ReleaseError(f'{label} has a malformed timestamp ({raw!r}); nothing published.')
    try:
        parsed = datetime.datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ReleaseError(f'{label} has an unreadable timestamp ({raw!r}); nothing published.') from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ReleaseError(f'{label} has a timestamp without valid timezone ({raw!r}); nothing published.')
    return parsed.astimezone(CHINA_TZ)


def _routine_release_today(
    *,
    existing_releases: list[dict],
    today_china: datetime.date,
) -> tuple[str, datetime.datetime] | None:
    """Return (tag, published_china) if any published v0.6.N on today_china has no fixed Urgent: header."""
    validated = _validate_live_release_rows(existing_releases, context='release list')
    matched: list[tuple[int, str, datetime.datetime]] = []
    for rel in validated:
        if rel['draft']:
            continue
        tag = rel['tag_name']
        num = parse_tag_number(tag)
        if num is None:
            continue
        published = _parse_china_time(rel.get('published_at'), f'Release {tag}')
        if published.date() != today_china:
            continue
        body = rel.get('body')
        if not isinstance(body, str) or not body.strip():
            raise ReleaseError(f'Release {tag} has an unreadable release page; nothing published.')
        if extract_urgent_reason(body, strict=False):
            continue
        matched.append((num, tag, published))
    if not matched:
        return None
    _, tag, published = max(matched, key=lambda item: item[0])
    return tag, published


def resolve_cut_commit(
    *,
    target_sha: str,
    main_commits: list[str],
    fetch_runs: Callable[[], list[dict]],
    jobs_for_run: Callable[[int], list[dict]],
    existing_tags: dict[str, str],
    existing_releases: list[dict],
    is_ancestor: Callable[[str, str], bool],
    tree_for_commit: Callable[[str], str],
    live_main_sha: Callable[[], str | None] | None = None,
    is_commit_on_main: Callable[[str, str], bool] | None = None,
    branch: str = 'main',
    first_number: int = FIRST_NUMBER,
    dry_run: bool = False,
    allow_noop: bool = True,
    wait_seconds: int = DEFAULT_WAIT_SECONDS,
    poll_interval: int = DEFAULT_POLL_INTERVAL,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    event_name: str = '',
    urgent_reason: str = '',
    now: Callable[[], datetime.datetime] | None = None,
) -> dict[str, Any]:
    """Resolve the Cut target commit with quiet no-op, China-day ordinary guard, up-to-8m wait, and superseded handling.

    Real Cuts publish only `target_sha` (the exact commit GitHub attests), even if `main` moved
    forward while waiting for `target_sha`'s Main run to finish green.
    """
    if not SHA40_RE.fullmatch(target_sha or ''):
        raise ReleaseError(f'Invalid target commit SHA: {target_sha!r}')
    cleaned_urgent = clean_urgent_reason(urgent_reason)
    if event_name == 'schedule' and cleaned_urgent:
        raise ReleaseError('Scheduled Cut cannot set urgent_reason.')
    highest_tag, highest_sha = _highest_versioned_tag(existing_tags)
    if not isinstance(existing_releases, list):
        raise ReleaseError('Could not read GitHub release list; nothing published.')
    if highest_tag and (
        target_sha == highest_sha
        or (SHA40_RE.fullmatch(highest_sha) and is_ancestor(target_sha, highest_sha))
    ):
        fault = _incomplete_release_fault(highest_tag, highest_sha, existing_releases)
        if fault is not None:
            raise ReleaseError(fault)
        if allow_noop:
            return {
                'outcome': 'nothing_new',
                'nothing_new': 'true',
                'sha': '',
                'tree': '',
                'version': '',
                'tag': '',
                'prev_tag': highest_tag,
                'prev_version': highest_tag.removeprefix('v'),
                'prev_sha': highest_sha,
                'notes_prev_tag': '',
                'notes_prev_version': '',
                'notes_prev_sha': '',
                'run_id': '',
                'run_url': '',
                'reason': f'Nothing new merged to {branch} since {highest_tag} ({highest_sha[:12]}).',
            }
        raise ReleaseError(
            f'Commit {target_sha} is already released as or older than {highest_tag}; nothing new to cut.'
        )
    if event_name in ('schedule', 'workflow_dispatch') and not dry_run and not cleaned_urgent:
        current_utc = now() if now is not None else datetime.datetime.now(datetime.timezone.utc)
        if current_utc.tzinfo is None or current_utc.utcoffset() is None:
            raise ReleaseError('Current clock time must be timezone-aware.')
        today_china = current_utc.astimezone(CHINA_TZ).date()
        prior = _routine_release_today(existing_releases=existing_releases, today_china=today_china)
        if prior is not None:
            prior_tag, prior_at = prior
            if event_name == 'schedule':
                return {
                    'outcome': 'already_released_today',
                    'nothing_new': 'true',
                    'sha': '', 'tree': '', 'version': '', 'tag': '',
                    'prev_tag': highest_tag,
                    'prev_version': highest_tag.removeprefix('v') if highest_tag else '',
                    'prev_sha': highest_sha,
                    'notes_prev_tag': '', 'notes_prev_version': '', 'notes_prev_sha': '',
                    'run_id': '', 'run_url': '',
                    'reason': (
                        f'Routine release {prior_tag} already came out at '
                        f'{prior_at.strftime("%H:%M")} China time on {today_china.isoformat()}; ending quietly.'
                    ),
                }
            raise ReleaseError(
                f'Routine release {prior_tag} already came out at '
                f'{prior_at.strftime("%H:%M")} China time on {today_china.isoformat()}; '
                'set urgent_reason for an urgent release, or dry_run=true to test.'
            )

    def _require_live_main_sha() -> str | None:
        if live_main_sha is None:
            return None
        sha = live_main_sha()
        if not sha or not SHA40_RE.fullmatch(sha):
            raise ReleaseError(f'Could not read live {branch} branch head from GitHub; nothing published.')
        return sha

    deadline = monotonic() + max(0, wait_seconds)
    missing_deadline = monotonic() + min(60, max(0, wait_seconds))
    runs: list[dict] = []
    last_run: dict | None = None
    last_state = 'missing'

    while True:
        runs = fetch_runs()
        state, run = _classify_target_runs(
            runs,
            target_sha=target_sha,
            branch=branch,
            jobs_for_run=jobs_for_run,
        )
        last_state, last_run = state, run

        if state == 'green' and run is not None:
            live_sha = _require_live_main_sha()
            if live_sha and live_sha != target_sha:
                on_main = (
                    is_commit_on_main(target_sha, live_sha)
                    if is_commit_on_main is not None
                    else is_ancestor(target_sha, live_sha)
                )
                if not on_main:
                    raise ReleaseError(
                        f'Commit {target_sha} is no longer on {branch} (head is {live_sha}); nothing published.'
                    )
            selected = select_green_commit(
                main_commits=[target_sha],
                runs=[run],
                jobs_for_run=jobs_for_run,
                existing_tags=existing_tags,
                existing_releases=existing_releases,
                is_ancestor=is_ancestor,
                tree_for_commit=tree_for_commit,
                branch=branch,
                first_number=first_number,
            )
            return {
                'outcome': 'cut',
                'nothing_new': 'false',
                'reason': f"Selected {selected['tag']} at {target_sha[:12]}.",
                **selected,
            }

        if dry_run and state != 'pending':
            selected = select_green_commit(
                main_commits=main_commits,
                runs=runs,
                jobs_for_run=jobs_for_run,
                existing_tags=existing_tags,
                existing_releases=existing_releases,
                is_ancestor=is_ancestor,
                tree_for_commit=tree_for_commit,
                branch=branch,
                first_number=first_number,
            )
            return {
                'outcome': 'cut',
                'nothing_new': 'false',
                'reason': f"Dry run selected newest green commit {selected['sha'][:12]}.",
                **selected,
            }

        if state == 'cancelled':
            live_sha = _require_live_main_sha()
            if live_sha and live_sha != target_sha:
                return {
                    'outcome': 'superseded',
                    'nothing_new': 'true',
                    'sha': '',
                    'tree': '',
                    'version': '',
                    'tag': '',
                    'prev_tag': highest_tag,
                    'prev_version': highest_tag.removeprefix('v') if highest_tag else '',
                    'prev_sha': highest_sha,
                    'notes_prev_tag': '',
                    'notes_prev_version': '',
                    'notes_prev_sha': '',
                    'run_id': str(run.get('id') or '') if isinstance(run, dict) else '',
                    'run_url': str(run.get('html_url') or '') if isinstance(run, dict) else '',
                    'reason': (
                        f'Main run for {target_sha[:12]} was superseded by newer {branch} commit '
                        f'{live_sha[:12]}; ending quietly.'
                    ),
                }
            run_url = str(run.get('html_url') or '') if isinstance(run, dict) else ''
            suffix = f' ({run_url})' if run_url else ''
            raise ReleaseError(
                f'Main run for {target_sha[:12]} was cancelled without a newer push{suffix}; nothing published.'
            )

        if state == 'incomplete':
            run_url = str(run.get('html_url') or '') if isinstance(run, dict) else ''
            suffix = f' ({run_url})' if run_url else ''
            raise ReleaseError(
                f'Main checks for {target_sha[:12]} did not contain all ten passing jobs{suffix}; nothing published.'
            )

        if state == 'red':
            run_url = str(run.get('html_url') or '') if isinstance(run, dict) else ''
            conclusion = str(run.get('conclusion') or 'failed') if isinstance(run, dict) else 'failed'
            suffix = f' ({run_url})' if run_url else ''
            raise ReleaseError(
                f'Main checks for {target_sha[:12]} finished {conclusion}{suffix}; nothing published.'
            )

        if state == 'missing':
            live_sha = _require_live_main_sha()
            if live_sha and live_sha != target_sha:
                return {
                    'outcome': 'superseded',
                    'nothing_new': 'true',
                    'sha': '',
                    'tree': '',
                    'version': '',
                    'tag': '',
                    'prev_tag': highest_tag,
                    'prev_version': highest_tag.removeprefix('v') if highest_tag else '',
                    'prev_sha': highest_sha,
                    'notes_prev_tag': '',
                    'notes_prev_version': '',
                    'notes_prev_sha': '',
                    'run_id': '',
                    'run_url': '',
                    'reason': (
                        f'Commit {target_sha[:12]} had no Main run and was superseded by {live_sha[:12]}; '
                        'ending quietly.'
                    ),
                }
            remaining_missing = missing_deadline - monotonic()
            if remaining_missing <= 0:
                raise ReleaseError(
                    f'No Main workflow run found for {target_sha[:12]}; nothing published.'
                )
            sleep(min(poll_interval, remaining_missing))
            continue

        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        sleep(min(poll_interval, remaining))

    if dry_run:
        selected = select_green_commit(
            main_commits=main_commits,
            runs=runs,
            jobs_for_run=jobs_for_run,
            existing_tags=existing_tags,
            existing_releases=existing_releases,
            is_ancestor=is_ancestor,
            tree_for_commit=tree_for_commit,
            branch=branch,
            first_number=first_number,
        )
        return {
            'outcome': 'cut',
            'nothing_new': 'false',
            'reason': f"Dry run selected newest green commit {selected['sha'][:12]}.",
            **selected,
        }

    run_url = str(last_run.get('html_url') or '') if isinstance(last_run, dict) else ''
    suffix = f' ({run_url})' if run_url else ''
    raise ReleaseError(
        f'Main checks for {target_sha[:12]} did not turn green within {wait_seconds}s '
        f'(last state: {last_state}){suffix}; nothing published.'
    )


def build_cut_preview(
    *,
    repo: str,
    branch: str,
    latest_tag: str,
    latest_sha: str,
    main_head: str,
    main_status: str,
    main_run_url: str,
    merged_commits: list[tuple[str, str]] | None,
    open_prs: list[dict] | None,
    checkout_branch: str | None = None,
    release_baseline_unavailable: bool = False,
    schedule: str = PLANNED_CUT_SCHEDULE,
) -> str:
    """Render a plain-word pre-Cut summary: what is in, what is open, and planned Cut time."""
    if release_baseline_unavailable:
        prev_text = 'unavailable'
    elif latest_tag:
        prev_text = f'{latest_tag} (`{latest_sha[:12]}`)'
    else:
        prev_text = 'none yet'
    lines = [
        '## Planned Cut preview',
        '',
        f'- **Planned Cut:** {schedule}',
        f'- **Previous release:** {prev_text}',
    ]
    status_detail = f' ({main_run_url})' if main_run_url else ''
    if checkout_branch and checkout_branch != branch:
        head_label = f'Current checkout (`{checkout_branch}`, not `{branch}`)'
    else:
        head_label = f'Current `{branch}`'
    lines.append(f'- **{head_label}:** `{main_head[:12]}` — Main checks: **{main_status}**{status_detail}')
    lines.extend(['', '### Merged since last release', ''])
    if merged_commits is None:
        lines.append('- Commit list unavailable without the GitHub release baseline.')
    elif merged_commits:
        for sha, subject in merged_commits:
            lines.append(f'- `{sha[:12]}` {subject}')
    else:
        lines.append('- Nothing new merged since the last release.')
    lines.extend(['', '### Still open pull requests', ''])
    if open_prs is None:
        lines.append('- Open pull requests unavailable.')
    elif open_prs:
        for pr in sorted(open_prs, key=lambda item: int(item.get('number') or 0)):
            num = pr.get('number')
            title = ' '.join(str(pr.get('title') or '').strip().split())
            draft = ' (draft)' if pr.get('draft') else ''
            lines.append(f'- #{num} {title}{draft}')
    else:
        lines.append('- No open pull requests.')
    return '\n'.join(lines) + '\n'


def is_installer_file(path: str) -> bool:
    """Return True if a repository-relative POSIX path matches INSTALLER_FILE_PATTERNS."""
    # Preserve the leading dot in .github when matching workflow paths.
    norm = path.strip().removeprefix('./')
    if not norm:
        return False
    for pattern in INSTALLER_FILE_PATTERNS:
        if pattern.endswith('/**'):
            prefix = pattern[:-2]  # keep trailing slash
            if norm.startswith(prefix):
                return True
        elif norm == pattern:
            return True
    return False


def pr_recovery_required(paths: set[str] | None) -> bool:
    """Only skip recovery for a known, nonempty diff outside the installer list."""
    return not paths or any(is_installer_file(path) for path in paths)


def detect_installer_changes(
    *,
    prev_tag: str,
    selected_sha: str,
    changed_files_fn: Callable[[str, str], list[str] | None],
) -> dict[str, Any]:
    """Decide whether `Recovery install in a container` must run for this release.

    Fail-closed: runs on the first release (no prev_tag), when the changed-file list
    cannot be read, or when any changed path matches INSTALLER_FILE_PATTERNS.
    """
    if not prev_tag:
        return {
            'installer_files_changed': True,
            'recovery_install_required': True,
            'recovery_install_reason': 'first-release',
            'matched_files': [],
        }
    try:
        changed = changed_files_fn(prev_tag, selected_sha)
    except Exception:
        changed = None
    if changed is None or not isinstance(changed, list):
        return {
            'installer_files_changed': True,
            'recovery_install_required': True,
            'recovery_install_reason': 'unreadable-diff',
            'matched_files': [],
        }
    matched = sorted({p for p in changed if isinstance(p, str) and is_installer_file(p)})
    if matched:
        return {
            'installer_files_changed': True,
            'recovery_install_required': True,
            'recovery_install_reason': 'installer-files-changed',
            'matched_files': matched,
        }
    return {
        'installer_files_changed': False,
        'recovery_install_required': False,
        'recovery_install_reason': 'no-installer-files-changed',
        'matched_files': [],
    }


def check_publish_gate(
    *,
    resolve_result: str,
    build_result: str,
    update_result: str,
    recovery_result: str,
    prev_tag: str,
    installer_files_changed: str,
    recovery_install_required: str,
    layout_transition: str = 'false',
) -> dict[str, Any]:
    """Fail-closed publish gate verifying both container jobs before anything is published.

    - `resolve` and `build` must succeed.
    - `Update in a container` must succeed on every release except the very first (prev_tag == '').
    - `Recovery install in a container` accepts `success`, or `skipped` ONLY when `resolve`
      succeeded, explicitly proved installer files did not change since `prev_tag`, and this is
      NOT a layout-transition Cut.
      `failure`, `cancelled`, or any wrongful `skipped` stops publishing.
    """
    if resolve_result != 'success':
        raise ReleaseError(f'Resolve job did not succeed ({resolve_result!r}); refusing to publish.')
    if build_result != 'success':
        raise ReleaseError(f'Build job did not succeed ({build_result!r}); refusing to publish.')
    if installer_files_changed not in ('true', 'false'):
        raise ReleaseError(
            f'installer_files_changed output is unreadable ({installer_files_changed!r}); refusing to publish.'
        )
    if recovery_install_required not in ('true', 'false'):
        raise ReleaseError(
            f'recovery_install_required output is unreadable ({recovery_install_required!r}); refusing to publish.'
        )

    is_first = not prev_tag.strip()
    if is_first and update_result == 'skipped' and layout_transition == '':
        lt = 'false'
    else:
        lt = layout_transition
    if lt not in ('true', 'false'):
        raise ReleaseError(
            f'layout_transition output is unreadable ({layout_transition!r}); refusing to publish.'
        )
    is_transition = lt == 'true'
    if is_first and is_transition:
        raise ReleaseError('Layout transition cannot occur on a first release; refusing to publish.')
    if is_first and recovery_install_required != 'true':
        raise ReleaseError('First release requires Recovery install in a container; refusing to publish.')
    if installer_files_changed == 'true' and recovery_install_required != 'true':
        raise ReleaseError('Installer files changed requires Recovery install in a container; refusing to publish.')

    if is_first:
        if update_result not in ('skipped', 'success'):
            raise ReleaseError(
                f'Update in a container ended with {update_result!r} on first release; refusing to publish.'
            )
    else:
        if update_result != 'success':
            raise ReleaseError(
                f'Update in a container did not succeed ({update_result!r}); refusing to publish.'
            )

    if recovery_result == 'success':
        recovery_verdict = 'ran-and-passed'
    elif recovery_result == 'skipped':
        if is_transition:
            raise ReleaseError(
                'Layout transition Cut requires Recovery install in a container to run and pass '
                '(got skipped); refusing to publish.'
            )
        if is_first or installer_files_changed != 'false' or recovery_install_required != 'false':
            raise ReleaseError(
                'Recovery install in a container was skipped without a passing "not changed" comparison; '
                'refusing to publish.'
            )
        recovery_verdict = 'skipped-not-changed'
    else:
        raise ReleaseError(
            f'Recovery install in a container did not pass ({recovery_result!r}); refusing to publish.'
        )

    return {
        'ok': True,
        'first_release': is_first,
        'layout_transition': is_transition,
        'update_result': update_result,
        'recovery_result': recovery_result,
        'recovery_verdict': recovery_verdict,
    }


def _safe_relpath(raw_name: str, *, strip_prefix: str = '') -> str:
    """Validate and normalize a tar member path.

    Returns '' ONLY for the exact root directory entry (`strip_prefix` with or without
    trailing slash, never `./` or `/.` aliases) so the caller can enforce that it is a
    directory and appears at most once. Rejects empty names, absolute paths, `//`, `.` or
    `..` components, NUL bytes, and `.git` at any depth.
    """
    if not raw_name or '\x00' in raw_name or raw_name.startswith('/') or '//' in raw_name:
        raise ReleaseError(f'Unsafe archive path: {raw_name!r}')
    name = raw_name
    if strip_prefix:
        root_name = strip_prefix.rstrip('/')
        if name == root_name or name == strip_prefix:
            return ''
        if not name.startswith(strip_prefix):
            raise ReleaseError(f'Archive entry {raw_name!r} is outside expected prefix {strip_prefix!r}.')
        name = name[len(strip_prefix):]
    name = name.rstrip('/')
    if not name:
        raise ReleaseError(f'Unsafe archive path: {raw_name!r}')
    raw_parts = name.split('/')
    if any(part in ('', '.', '..') for part in raw_parts):
        raise ReleaseError(f'Unsafe archive path: {raw_name!r}')
    if '.git' in raw_parts:
        raise ReleaseError(f'Release archive must not contain .git path: {raw_name!r}')
    return '/'.join(raw_parts)


def _write_sha256sums(root: pathlib.Path) -> int:
    lines: list[str] = []
    for path in sorted(root.rglob('*'), key=lambda p: p.relative_to(root).as_posix()):
        rel = path.relative_to(root).as_posix()
        if rel == 'SHA256SUMS':
            continue
        if path.is_symlink():
            target = os.readlink(path)
            if ALLOWED_SYMLINKS.get(rel) != target:
                raise ReleaseError(f'Unexpected symlink in staged release: {rel} -> {target}')
            continue
        if path.is_dir():
            continue
        if not path.is_file():
            raise ReleaseError(f'Unexpected non-regular file in staged release: {rel}')
        lines.append(f'{hashlib.sha256(path.read_bytes()).hexdigest()}  {rel}')
    if not lines:
        raise ReleaseError('Refusing to write an empty SHA256SUMS manifest.')
    (root / 'SHA256SUMS').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return len(lines)


SHA256_HEX_RE = re.compile(r'^[0-9a-f]{64}$')


def verify_manifest_tree(root: pathlib.Path) -> int:
    """Trusted archive-mode manifest verification: never executes code from the archive.

    Verifies SHA256SUMS format, every listed regular file's SHA-256 digest, and that no
    unlisted files, `.git` entries, or disallowed symlinks exist anywhere under `root`.
    """
    sums_path = root / 'SHA256SUMS'
    if sums_path.is_symlink() or not sums_path.is_file():
        raise ReleaseError('Archive is missing regular file SHA256SUMS.')
    try:
        lines = sums_path.read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise ReleaseError(f'SHA256SUMS cannot be read: {exc}') from None
    if not lines:
        raise ReleaseError('SHA256SUMS is empty.')

    listed: dict[str, str] = {}
    for lineno, line in enumerate(lines, 1):
        digest, sep, rel = line.partition('  ')
        if not sep or not SHA256_HEX_RE.fullmatch(digest):
            raise ReleaseError(f'Malformed SHA256SUMS line {lineno}.')
        norm = _safe_relpath(rel)
        if norm != rel or norm == 'SHA256SUMS':
            raise ReleaseError(f'Unsafe or invalid SHA256SUMS path on line {lineno}: {rel!r}')
        if norm in listed:
            raise ReleaseError(f'Duplicate SHA256SUMS entry: {norm}')
        listed[norm] = digest

    for required in ('VERSION', 'RELEASE.json'):
        if required not in listed:
            raise ReleaseError(f'SHA256SUMS does not list {required}.')

    mismatched: list[str] = []
    for rel, expected_digest in sorted(listed.items()):
        path = root / rel
        try:
            ok = (not path.is_symlink() and path.is_file()
                  and hashlib.sha256(path.read_bytes()).hexdigest() == expected_digest)
        except OSError:
            ok = False
        if not ok:
            mismatched.append(rel)
    if mismatched:
        raise ReleaseError('Manifest checksum mismatch: ' + ', '.join(mismatched[:20]))

    def _walk_err(exc: OSError) -> None:
        raise ReleaseError(f'Unreadable directory in archive: {exc}')

    extra: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=_walk_err):
        here = pathlib.Path(dirpath)
        for name in dirnames + filenames:
            if name == '.git':
                raise ReleaseError('Archive contains forbidden .git entry.')
            path = here / name
            rel = path.relative_to(root).as_posix()
            if path.is_symlink():
                target = os.readlink(path)
                if ALLOWED_SYMLINKS.get(rel) != target:
                    extra.append(f'{rel} -> {target}')
                continue
            if path.is_dir():
                continue
            if rel != 'SHA256SUMS' and rel not in listed:
                extra.append(rel)
    if extra:
        raise ReleaseError('Archive contains unlisted files or disallowed symlinks: ' + ', '.join(sorted(extra)[:20]))
    return len(listed)


def build_archive(
    git_dir: pathlib.Path,
    commit: str,
    version: str,
    out_path: pathlib.Path,
    *,
    run_verifier: bool = True,
    urgent: bool = False,
) -> dict[str, Any]:
    """Build deterministic os-0.6.N.tar.gz from `git archive` of `commit`."""
    if type(urgent) is not bool:
        raise ReleaseError('urgent must be a boolean.')
    if not SHA40_RE.fullmatch(commit or ''):
        raise ReleaseError(f'Expected 40-hex commit SHA, got {commit!r}.')
    parse_version_number(version)
    expected_name = f'os-{version}.tar.gz'
    if out_path.name != expected_name:
        raise ReleaseError(f'Archive file name must be {expected_name}, got {out_path.name!r}.')

    rev_commit = _git(git_dir, 'rev-parse', '--verify', f'{commit}^{{commit}}')
    if rev_commit.returncode != 0:
        raise ReleaseError(f'Commit {commit} not found in {git_dir}.')
    commit_sha = rev_commit.stdout.strip()
    if commit_sha != commit:
        raise ReleaseError(f'Commit mismatch: expected {commit}, resolved {commit_sha}.')

    rev_tree = _git(git_dir, 'rev-parse', '--verify', f'{commit_sha}^{{tree}}')
    if rev_tree.returncode != 0 or not SHA40_RE.fullmatch(rev_tree.stdout.strip()):
        raise ReleaseError(f'Could not resolve tree for {commit_sha}.')
    tree_sha = rev_tree.stdout.strip()

    ts_proc = _git(git_dir, 'show', '-s', '--format=%ct', commit_sha)
    if ts_proc.returncode != 0 or not ts_proc.stdout.strip().isdigit():
        raise ReleaseError(f'Could not read commit timestamp for {commit_sha}.')
    commit_ts = int(ts_proc.stdout.strip())

    arch_proc = _git(git_dir, 'archive', '--format=tar', commit_sha, '--', '.', ':(exclude,top)site',
                     binary=True, timeout=300)
    if arch_proc.returncode != 0:
        err = arch_proc.stderr.decode('utf-8', 'replace').strip()
        raise ReleaseError(f'git archive failed for {commit_sha}: {err}')

    prefix = f'os-{version}'
    with tempfile.TemporaryDirectory(prefix='os-release-build-') as tmp:
        stage_root = pathlib.Path(tmp) / prefix
        stage_root.mkdir(mode=0o755)
        extracted_files = 0
        symlinks: dict[str, str] = {}

        with tarfile.open(fileobj=io.BytesIO(arch_proc.stdout), mode='r:') as tar:
            for member in tar.getmembers():
                if member.name == 'pax_global_header':
                    continue
                rel = _safe_relpath(member.name)
                dest = stage_root / rel
                if member.isdir():
                    dest.mkdir(parents=True, exist_ok=True)
                    os.chmod(dest, 0o755)
                elif member.issym():
                    if ALLOWED_SYMLINKS.get(rel) != member.linkname:
                        raise ReleaseError(
                            f'Refusing disallowed symlink in commit {commit_sha}: {rel} -> {member.linkname}'
                        )
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(member.linkname, dest)
                    symlinks[rel] = member.linkname
                elif member.isreg():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    extracted = tar.extractfile(member)
                    if extracted is None:
                        raise ReleaseError(f'Could not read regular file {rel} from git archive.')
                    dest.write_bytes(extracted.read())
                    os.chmod(dest, 0o755 if (member.mode & 0o111) else 0o644)
                    extracted_files += 1
                else:
                    raise ReleaseError(f'Refusing unsupported tar entry type for {rel}.')

        if extracted_files == 0:
            raise ReleaseError(f'git archive produced no files for {commit_sha}.')

        # Write release version, commit metadata, and regenerated manifest inside the archive only.
        version_file = stage_root / 'VERSION'
        version_file.write_text(f'{version}\n', encoding='utf-8')
        os.chmod(version_file, 0o644)

        release_meta: dict[str, Any] = {
            'schema_version': 1,
            'version': version,
            'commit': commit_sha,
            'tree': tree_sha,
        }
        if urgent:
            release_meta['urgent'] = True
        release_json = stage_root / 'RELEASE.json'
        release_json.write_text(json.dumps(release_meta, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        os.chmod(release_json, 0o644)

        manifest_count = _write_sha256sums(stage_root)
        os.chmod(stage_root / 'SHA256SUMS', 0o644)

        if run_verifier:
            verify_manifest_tree(stage_root)

        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = out_path.with_name(f'.{out_path.name}.{os.getpid()}.tmp')
        try:
            with tmp_out.open('wb') as raw_out:
                with gzip.GzipFile(filename='', mode='wb', fileobj=raw_out, mtime=0) as gz:
                    with tarfile.open(fileobj=gz, mode='w', format=tarfile.PAX_FORMAT) as out_tar:
                        root_info = tarfile.TarInfo(name=prefix)
                        root_info.type = tarfile.DIRTYPE
                        root_info.mode = 0o755
                        root_info.mtime = commit_ts
                        root_info.uid = 0
                        root_info.gid = 0
                        root_info.uname = 'root'
                        root_info.gname = 'root'
                        out_tar.addfile(root_info)

                        entries = sorted(stage_root.rglob('*'), key=lambda p: p.relative_to(stage_root).as_posix())
                        for path in entries:
                            rel = path.relative_to(stage_root).as_posix()
                            arcname = f'{prefix}/{rel}'
                            info = tarfile.TarInfo(name=arcname)
                            info.mtime = commit_ts
                            info.uid = 0
                            info.gid = 0
                            info.uname = 'root'
                            info.gname = 'root'
                            if path.is_symlink():
                                info.type = tarfile.SYMTYPE
                                info.linkname = os.readlink(path)
                                info.mode = 0o777
                                out_tar.addfile(info)
                            elif path.is_dir():
                                info.type = tarfile.DIRTYPE
                                info.mode = 0o755
                                out_tar.addfile(info)
                            elif path.is_file():
                                data = path.read_bytes()
                                info.type = tarfile.REGTYPE
                                info.size = len(data)
                                info.mode = 0o755 if (path.stat().st_mode & 0o111) else 0o644
                                out_tar.addfile(info, io.BytesIO(data))
            os.replace(tmp_out, out_path)
        finally:
            if tmp_out.exists():
                tmp_out.unlink(missing_ok=True)

    return {
        'archive': str(out_path),
        'name': out_path.name,
        'version': version,
        'commit': commit_sha,
        'tree': tree_sha,
        'urgent': urgent,
        'sha256': _sha256_file(out_path),
        'size': out_path.stat().st_size,
        'files': manifest_count,
        'symlinks': symlinks,
    }


def verify_archive(
    archive_path: pathlib.Path,
    *,
    expected_version: str | None = None,
    expected_commit: str | None = None,
    expected_urgent: bool | None = None,
    run_verifier: bool = True,
) -> dict[str, Any]:
    """Safely inspect, unpack to a temp dir, and verify os-0.6.N.tar.gz."""
    if not archive_path.is_file():
        raise ReleaseError(f'Archive not found: {archive_path}')
    match = ARCHIVE_RE.fullmatch(archive_path.name)
    if not match:
        raise ReleaseError(f'Unexpected archive name {archive_path.name!r}; expected os-0.6.N.tar.gz.')
    version = match.group(1)
    if expected_version is not None and version != expected_version:
        raise ReleaseError(f'Archive version {version} does not match expected {expected_version}.')

    prefix = f'os-{version}/'
    seen: set[str] = set()
    saw_root = False
    symlinks: dict[str, str] = {}

    with tempfile.TemporaryDirectory(prefix='os-release-verify-') as tmp:
        stage_root = pathlib.Path(tmp) / f'os-{version}'
        stage_root.mkdir(mode=0o755)
        file_count = 0

        try:
            with tarfile.open(archive_path, mode='r:gz') as tar:
                for member in tar.getmembers():
                    rel = _safe_relpath(member.name, strip_prefix=prefix)
                    if rel == '':
                        if saw_root:
                            raise ReleaseError(f'Duplicate root directory entry in archive: {member.name!r}')
                        if not member.isdir():
                            raise ReleaseError(f'Archive root entry {member.name!r} must be a directory.')
                        saw_root = True
                        continue
                    if rel in seen:
                        raise ReleaseError(f'Duplicate archive member: {rel}')
                    seen.add(rel)
                    dest = stage_root / rel
                    if member.isdir():
                        dest.mkdir(parents=True, exist_ok=True)
                        os.chmod(dest, 0o755)
                    elif member.issym():
                        if ALLOWED_SYMLINKS.get(rel) != member.linkname:
                            raise ReleaseError(f'Disallowed symlink in archive: {rel} -> {member.linkname}')
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        os.symlink(member.linkname, dest)
                        symlinks[rel] = member.linkname
                    elif member.isreg():
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        extracted = tar.extractfile(member)
                        if extracted is None:
                            raise ReleaseError(f'Unreadable archive member: {rel}')
                        dest.write_bytes(extracted.read())
                        os.chmod(dest, 0o755 if (member.mode & 0o111) else 0o644)
                        file_count += 1
                    else:
                        raise ReleaseError(f'Unsupported tar entry in archive: {rel}')
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise ReleaseError(f'Corrupt or unreadable archive {archive_path.name}: {exc}') from None

        version_file = stage_root / 'VERSION'
        if not version_file.is_file() or version_file.is_symlink():
            raise ReleaseError('Archive is missing VERSION.')
        actual_version = version_file.read_text(encoding='utf-8').strip()
        if actual_version != version:
            raise ReleaseError(f'Archive VERSION {actual_version!r} does not match {version!r}.')

        meta_file = stage_root / 'RELEASE.json'
        if not meta_file.is_file() or meta_file.is_symlink():
            raise ReleaseError('Archive is missing RELEASE.json.')
        try:
            meta = json.loads(meta_file.read_text(encoding='utf-8'))
        except ValueError as exc:
            raise ReleaseError(f'RELEASE.json is malformed: {exc}') from None
        required_keys = {'schema_version', 'version', 'commit', 'tree'}
        extra_keys = set(meta) - required_keys if isinstance(meta, dict) else None
        if (
            not isinstance(meta, dict)
            or not required_keys <= set(meta)
            or (extra_keys and (extra_keys != {'urgent'} or meta['urgent'] is not True))
        ):
            raise ReleaseError(
                'RELEASE.json must have exact keys: schema_version, version, commit, tree (and optional urgent: true).'
            )
        if type(meta['schema_version']) is not int or meta['schema_version'] != 1 or meta['version'] != version:
            raise ReleaseError('RELEASE.json schema_version or version mismatch.')
        if not SHA40_RE.fullmatch(str(meta['commit'])) or not SHA40_RE.fullmatch(str(meta['tree'])):
            raise ReleaseError('RELEASE.json commit or tree is not a 40-hex SHA.')
        if expected_commit is not None and meta['commit'] != expected_commit:
            raise ReleaseError(f"RELEASE.json commit {meta['commit']} does not match expected {expected_commit}.")
        actual_urgent = meta.get('urgent') is True
        if expected_urgent is not None and actual_urgent is not expected_urgent:
            raise ReleaseError(
                f'RELEASE.json urgent={actual_urgent!r} does not match expected {expected_urgent!r}.'
            )

        if run_verifier:
            verify_manifest_tree(stage_root)

    return {
        'archive': str(archive_path),
        'version': version,
        'commit': meta['commit'],
        'tree': meta['tree'],
        'urgent': actual_urgent,
        'sha256': _sha256_file(archive_path),
        'size': archive_path.stat().st_size,
        'files': file_count,
        'symlinks': symlinks,
    }


def _read_archive_settings(archive_path: pathlib.Path) -> tuple[dict[str, str], str | None]:
    """Prepare a container-only copy of the archive's generated example."""
    fixed = om_settings.fallback_values()
    defaults = dict(owner=fixed['linux_user'], home=fixed['home'],
                    dev_host=fixed['machine_name'], domain=fixed['domain'])
    match = ARCHIVE_RE.fullmatch(archive_path.name)
    if not match:
        return defaults, None
    target_member = f'os-{match.group(1)}/settings.example.toml'
    with tarfile.open(archive_path, mode='r:gz') as tar:
        try:
            member = tar.getmember(target_member)
        except KeyError:
            return defaults, None
        if not member.isreg():
            raise ReleaseError('Expected a regular settings.example.toml.')
        extracted = tar.extractfile(member)
        if extracted is None:
            raise ReleaseError('Cannot read settings.example.toml.')
        raw = extracted.read().decode('utf-8')
    data = tomllib.loads(raw)
    # These must still agree with the platform's built-in account during migration.
    for name in ('owner_name', 'linux_user', 'home', 'github_user'):
        if name not in data:
            raise ReleaseError(f'Missing trial setting: {name}')
        data[name] = fixed[name]
    # The original loader pins all core values. Its successor requires the gateway
    # and rejects deployment placeholders, even inside a disposable container.
    if hasattr(om_settings, 'check_not_invented'):
        data.update(machine_name='os-trial', domain='trial.invalid', web_address='dev.trial.invalid',
                    workstations=['trial-one', 'trial-two'], dev_lan='198.18.0.10',
                    esxi_lan='198.18.0.11', public_ipv4='203.0.113.10')
        data['preview']['address'] = 'dev.trial.invalid'
        data['tailscale']['login'] = 'operator@trial.invalid'
        data['gateway'].update(enabled=True, lan='198.18.0.12')
        om_settings.check_not_invented(data)
    else:
        data['machine_name'] = fixed['machine_name']
    om_settings.validate(data)
    # Keep the archive's own sections and keys when testing an older version.
    lines = [f'{key} = {json.dumps(value)}' for key, value in data.items() if not isinstance(value, dict)]
    for section, fields in data.items():
        if isinstance(fields, dict):
            lines.append(f'[{section}]')
            lines.extend(f'{key} = {json.dumps(value)}' for key, value in fields.items())
    expected = dict(owner=data['linux_user'], home=data['home'],
                    dev_host=data['machine_name'], domain=data['domain'])
    return expected, '\n'.join(lines) + '\n'


def _trial_offline_repair(dexec, archive: pathlib.Path, version: str, commit: str) -> None:
    """Exercise the guide inside the disposable host, with no network or working omctl."""
    # Use the guide shipped in the candidate. Only the documented placeholders are filled in.
    script = r"""
base=/var/lib/om/release-src
entry=/usr/local/bin/omctl
guide=/opt/release-trial/new/os-$version/docs/run/MAINTAIN.md
python3 -ISB - "$guide" <<'PY'
import pathlib, re, sys
section = pathlib.Path(sys.argv[1]).read_text().split('## When omctl itself is broken\n', 1)[1].split('\n## ', 1)[0]
setup, saved, archive = re.findall(r'^```bash\n(.*?)^```$', section, re.M | re.S)
for name, block in [('setup', setup), ('saved', saved), ('archive', archive)]:
    for key in ('FOLDER', '/PATH/TO/ARCHIVE', 'SHA256', 'FULL_COMMIT', 'VERSION') if name != 'setup' else ():
        block = block.replace(key, '"$' + key.split('/')[-1] + '"')
    pathlib.Path('/root', name).write_text(block)
PY

break_command() {
    rm -- "$entry" /usr/local/lib/om/bin/omctl
    test ! -e "$entry"
}
refuse() {
    if source "$1" >/root/refusal 2>&1; then
        echo "Repair accepted $2" >&2
        exit 1
    fi
    grep -F -- "$2" /root/refusal || { cat /root/refusal >&2; exit 1; }
    test ! -e "$entry"
    test ! -e /root/ran-installer
}
ARCHIVE=$1 FULL_COMMIT=$2 VERSION=$version
break_command
source /root/setup
SHA256=$(printf '%064d' 0)
refuse /root/archive 'Archive checksum mismatch'
test -z "$(ls -A "$base")"
SHA256=$3
source /root/archive
"$entry" host update integrity | grep -F PASS

# Confirm the resulting installed identity and run the updater's own acceptance and cleanup.
python3 -IB - "$FULL_COMMIT" "$ARCHIVE" "$VERSION" <<'PY'
import hashlib, json, pathlib, sys, time
sys.path.insert(0, '/usr/local/lib/om/lib')
import om_kit as kit, om_protected_tree as pt
commit, archive, version = sys.argv[1:]
manual, = kit.PROTECTED.iterdir()
tree = manual / 'tree'
record = kit.protected_identity(tree)
assert record['origin'] == 'manual-archive' and record['commit'] == commit
assert kit.release_matches(record, kit.installed_release())
kit._require_protected_cut(tree, record)
assert kit.verify_tree(tree)[0]
# Keep the current release, an older manual install and a verified but canceled update.
now = time.time_ns()
copies = []
for i, state in enumerate(('installed', 'installed', 'verified')):
    sha = commit if not i else hashlib.sha1(str(i).encode()).hexdigest()
    folder = kit.PROTECTED / (sha[:12] + '-' + str(now + i))
    folder.mkdir()
    target = folder / 'tree'
    pt.unpack_archive(pathlib.Path(archive), target, 'os-' + version)
    target.chmod(0o755)
    meta = kit._archive_identity(target)
    if i:
        meta.update(commit=sha, version='0.6.630' if i == 1 else '0.6.9999', tree=sha[::-1])
        (target/'VERSION').write_text(meta['version'] + '\n')
        (target/'RELEASE.json').write_text(json.dumps(meta))
        if i == 1:
            # The first Cut tracked CLAUDE.md as a regular file.
            (target/'CLAUDE.md').unlink()
            (target/'CLAUDE.md').write_bytes((target/'AGENTS.md').read_bytes())
        sums = target/'SHA256SUMS'
        sums.write_text(''.join(hashlib.sha256(p.read_bytes()).hexdigest() + '  ' +
                                p.relative_to(target).as_posix() + '\n' for p in sorted(target.rglob('*'))
                                if p != sums and not p.is_symlink() and p.is_file()))
    count, digest = pt.verify_manifest_tree(target)
    saved = dict(record, origin='github-release', path=str(target), files=count, commit=sha,
                 manifest_digest=digest, version=meta['version'], source_tree=meta['tree'], state=state)
    if i == 1:
        saved.update(origin='release')
        for field in ('version', 'manifest_digest', 'archive_sha256'):
            del saved[field]
    kit._save(folder, saved)
    copies.append(folder)
assert kit.prune(kit.PROTECTED, now_ns=now + kit.PRUNE_AFTER_S * 10**9 + 1) == [manual.name]

# Only the canceled update fits the count limit. The installed release and the
# older copy locked for rollback each depend on a different retention rule.
current, rollback, canceled = copies
with kit._copy_lock(rollback):
    expired = now + (kit.PRUNE_AFTER_S + 1) * 10**9
    assert kit.prune(kit.PROTECTED, keep=1, now_ns=expired) == []
    assert kit.release_matches(kit.protected_identity(current / 'tree'), kit.installed_release())
    assert kit.protected_identity(rollback / 'tree')['origin'] == 'release'
PY

break_command
source /root/setup > /root/copies
read -r FOLDER listed_version listed_commit state match < /root/copies
test "$listed_version $listed_commit $state $match" = "$VERSION $FULL_COMMIT installed matches-receipt"
copy=$base/$FOLDER
read -r old old_version old_commit _ < <(sed -n '2p' /root/copies)
read -r canceled _ _ canceled_state _ < <(sed -n '3p' /root/copies)
test "$canceled_state" = verified
FOLDER=$canceled refuse /root/saved 'Copy differs from reviewed commit'
chmod g+w "$copy/tree"
refuse /root/saved 'Unsafe owner'
chmod g-w "$copy/tree"
chmod o+w "$copy/tree/install.sh"
refuse /root/saved 'Unsafe owner'
chmod o-w "$copy/tree/install.sh"
mv "$copy/source.json" "$copy/original"
python3 -ISB - "$copy" <<'PY'
import json, pathlib, sys
folder = pathlib.Path(sys.argv[1])
record = json.loads((folder/'original').read_bytes())
record['commit'] = record['commit'][:12] + '0' * 28
(folder/'source.json').write_text(json.dumps(record))
PY
refuse /root/saved 'Release identity mismatch'
for field in version manifest_digest; do
    python3 -ISB - "$copy" "$field" <<'PY'
import json, pathlib, sys
folder = pathlib.Path(sys.argv[1])
record = json.loads((folder/'original').read_bytes())
del record[sys.argv[2]]
(folder/'source.json').write_text(json.dumps(record))
PY
    refuse /root/saved 'Incomplete release record'
done
mv "$copy/original" "$copy/source.json"
touch "$copy/tree/unlisted"
refuse /root/saved 'Unexpected file list'
rm "$copy/tree/unlisted"
mv "$copy/tree/install.sh" "$copy/original"
printf 'touch /root/ran-installer\n' > "$copy/tree/install.sh"
refuse /root/saved 'sha256sum'
mv "$copy/original" "$copy/tree/install.sh"
source /root/saved
"$entry" host update integrity | grep -F PASS

# Recovery changes installed to verified. The matching receipt still wins next time.
break_command
source /root/setup > /root/copies
read -r again _ _ state match < /root/copies
test "$again $state $match" = "$FOLDER verified matches-receipt"
source /root/saved

# The SSH terminal must reach the conflict prompt even through the guide's here-document.
break_command
printf 'broken alias\n' > "$entry"
python3 -ISB - "$FOLDER" "$FULL_COMMIT" <<'PY'
import os, pty, subprocess, sys
master, slave = pty.openpty()
os.write(master, b'cancel\n')
result = subprocess.run(['bash', '-ec', 'source /root/setup; source /root/saved'],
                        env=dict(os.environ, FOLDER=sys.argv[1], FULL_COMMIT=sys.argv[2]),
                        stdin=slave, capture_output=True, text=True, timeout=90)
assert result.returncode and 'Type REPLACE to continue' in result.stdout, (result.stdout, result.stderr)
PY
grep -Fx 'broken alias' "$entry"

# Repair from the original manual record, then from an archive with that same older layout.
break_command
FULL_COMMIT=$old_commit FOLDER=$old VERSION=$old_version
source /root/saved
"$entry" host update integrity | grep -F PASS
break_command
ARCHIVE=/root/older.tar.gz
tar -C "$base/$old" --transform="s,^tree,os-$VERSION," -czf "$ARCHIVE" tree
SHA256=$(sha256sum "$ARCHIVE" | cut -d ' ' -f1)
source /root/archive
"$entry" host update integrity | grep -F PASS
"""
    dexec(['unshare', '--net', 'env', '-i', 'HOME=/root', 'PATH=/usr/bin:/usr/local/bin',
           'version=' + version, '/usr/bin/bash', '--noprofile', '--norc', '-euo', 'pipefail',
           '-c', script, 'trial', '/opt/release-trial/' + archive.name, commit,
           hashlib.sha256(archive.read_bytes()).hexdigest()])


def _install_layout_lines(raw: bytes) -> list[bytes]:
    return [line for line in raw.splitlines() if line.lstrip().startswith(b'INSTALL_LAYOUT')]


def _classify_layout_bytes(om_raw: bytes | None, legacy_raw: bytes | None, *, source: str) -> str:
    """Strictly classify a release tree's install layout from its release marker files.

    Returns 'om' or 'ce-dev'; raises ReleaseError on any missing, conflicting, or unknown marker.
    """
    if om_raw is not None:
        om_lines = _install_layout_lines(om_raw)
        if om_lines != [b"INSTALL_LAYOUT = 'om'"]:
            raise ReleaseError(
                f'{source}: kit/lib/om_release.py must declare exactly INSTALL_LAYOUT = \'om\' '
                f'(got {om_lines!r}).'
            )
        if legacy_raw is not None:
            legacy_lines = _install_layout_lines(legacy_raw)
            if legacy_lines != [b"INSTALL_LAYOUT = 'om'"]:
                raise ReleaseError(
                    f'{source}: kit/lib/ce_release.py shim disagrees with om_release.py '
                    f'(got {legacy_lines!r}).'
                )
        return 'om'

    if legacy_raw is not None:
        legacy_lines = _install_layout_lines(legacy_raw)
        if legacy_lines in ([], [b"INSTALL_LAYOUT = 'ce-dev'"]):
            return 'ce-dev'
        raise ReleaseError(
            f'{source}: kit/lib/ce_release.py has unexpected INSTALL_LAYOUT declaration ({legacy_lines!r}).'
        )

    raise ReleaseError(f'{source}: neither kit/lib/om_release.py nor kit/lib/ce_release.py is present.')


def _archive_layout(archive_path: pathlib.Path) -> str:
    """Read and classify the install layout declared inside a release archive."""
    match = ARCHIVE_RE.fullmatch(archive_path.name)
    if not match:
        raise ReleaseError(f'Invalid release archive name: {archive_path.name!r}.')
    prefix = f'os-{match.group(1)}/'
    want = {
        prefix + 'kit/lib/om_release.py': 'om',
        prefix + 'kit/lib/ce_release.py': 'ce',
    }
    found: dict[str, bytes] = {}
    try:
        with tarfile.open(archive_path, mode='r:gz') as tar:
            for target_name, key in want.items():
                try:
                    member = tar.getmember(target_name)
                except KeyError:
                    continue
                if not member.isreg():
                    raise ReleaseError(f'{archive_path.name}: expected regular file for {target_name}.')
                extracted = tar.extractfile(member)
                if extracted is None:
                    raise ReleaseError(f'{archive_path.name}: cannot read {target_name}.')
                found[key] = extracted.read()
    except ReleaseError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise ReleaseError(f'Corrupt or unreadable archive {archive_path.name}: {exc}') from None
    return _classify_layout_bytes(found.get('om'), found.get('ce'), source=archive_path.name)


def _check_layout_transition(prev_layout: str, new_layout: str) -> bool:
    """Allow only one-way ce-dev -> om transition or normal om -> om upgrade."""
    if new_layout != 'om':
        raise ReleaseError(
            f'Target release must declare om layout (got {new_layout!r} from previous {prev_layout!r}).'
        )
    if prev_layout == 'ce-dev':
        return True
    if prev_layout == 'om':
        return False
    raise ReleaseError(f'Unsupported previous release layout {prev_layout!r}.')


def _is_layout_transition(prev_archive: pathlib.Path, new_archive: pathlib.Path) -> bool:
    return _check_layout_transition(_archive_layout(prev_archive), _archive_layout(new_archive))


def _git_ref_blob(git_dir: pathlib.Path, ref: str, relpath: str) -> bytes | None:
    ls = _git(git_dir, 'ls-tree', '-z', ref, '--', relpath)
    if ls.returncode != 0:
        raise ReleaseError(f'Could not inspect {ref}:{relpath}: {ls.stderr.strip()}')
    entry = ls.stdout.strip('\0')
    if not entry:
        return None
    meta, _, _ = entry.partition('\t')
    parts = meta.split()
    if len(parts) < 3 or parts[1] != 'blob' or parts[0] not in ('100644', '100755'):
        raise ReleaseError(f'Expected a regular file at {ref}:{relpath} (got {meta!r}).')
    blob = _git(git_dir, 'cat-file', 'blob', parts[2], binary=True)
    if blob.returncode != 0:
        raise ReleaseError(f'Could not read {ref}:{relpath}.')
    return blob.stdout


def _is_git_layout_transition(git_dir: pathlib.Path, prev_ref: str, new_ref: str) -> bool:
    prev_layout = _classify_layout_bytes(
        _git_ref_blob(git_dir, prev_ref, 'kit/lib/om_release.py'),
        _git_ref_blob(git_dir, prev_ref, 'kit/lib/ce_release.py'),
        source=prev_ref,
    )
    new_layout = _classify_layout_bytes(
        _git_ref_blob(git_dir, new_ref, 'kit/lib/om_release.py'),
        _git_ref_blob(git_dir, new_ref, 'kit/lib/ce_release.py'),
        source=new_ref,
    )
    return _check_layout_transition(prev_layout, new_layout)


_TRANSITION_SNAPSHOT_SCRIPT = r'''
import fnmatch, hashlib, json, os, pathlib, stat, subprocess, sys

expect_settings = sys.argv[1] == '1'
root_prefix = pathlib.Path(sys.argv[2]) if len(sys.argv) > 2 else pathlib.Path('/')

def p(rel: str) -> pathlib.Path:
    return root_prefix / rel.lstrip('/')

def tree_digest(root: pathlib.Path) -> str:
    if not root.is_dir() or root.is_symlink():
        print(f'missing or unsafe directory: {root}', file=sys.stderr)
        sys.exit(2)
    entries = []
    root_st = os.lstat(root)
    entries.append(['.', 'dir', stat.S_IMODE(root_st.st_mode), root_st.st_uid, root_st.st_gid, ''])
    def _walk_err(exc):
        raise exc
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_walk_err):
        dirnames.sort()
        filenames.sort()
        base = pathlib.Path(dirpath)
        for name in dirnames + filenames:
            full = base / name
            rel = full.relative_to(root).as_posix()
            st = os.lstat(full)
            mode = stat.S_IMODE(st.st_mode)
            if stat.S_ISLNK(st.st_mode):
                entries.append([rel, 'symlink', mode, st.st_uid, st.st_gid, os.readlink(full)])
            elif stat.S_ISDIR(st.st_mode):
                entries.append([rel, 'dir', mode, st.st_uid, st.st_gid, ''])
            elif stat.S_ISREG(st.st_mode):
                entries.append([rel, 'file', mode, st.st_uid, st.st_gid,
                                hashlib.sha256(full.read_bytes()).hexdigest()])
            else:
                entries.append([rel, 'other', mode, st.st_uid, st.st_gid, ''])
    entries.sort(key=lambda item: item[0])
    return hashlib.sha256(json.dumps(entries, separators=(',', ':')).encode('utf-8')).hexdigest()

settings_path = p('/etc/ce-dev/settings.toml')
if expect_settings:
    if settings_path.is_symlink() or not settings_path.is_file():
        print('expected /etc/ce-dev/settings.toml to be a regular file', file=sys.stderr)
        sys.exit(2)
    settings_sha = hashlib.sha256(settings_path.read_bytes()).hexdigest()
elif settings_path.exists() or settings_path.is_symlink():
    settings_sha = hashlib.sha256(settings_path.read_bytes()).hexdigest() if settings_path.is_file() else 'symlink'
else:
    settings_sha = None

def _keep_unit_line(line: str) -> bool:
    parts = line.split()
    if not parts:
        return False
    name = parts[0]
    return (
        name.startswith(('ce-', 'om-', 'orca-'))
        or name in ('ce.slice', 'om.slice')
        or fnmatch.fnmatchcase(name, 'home-*-Downloads-*.mount')
    )

unit_files = subprocess.run(
    ['systemctl', 'list-unit-files', '--no-legend', '--no-pager'],
    capture_output=True, text=True, check=True,
)
units = subprocess.run(
    ['systemctl', 'list-units', '--all', '--plain', '--no-legend', '--no-pager'],
    capture_output=True, text=True, check=True,
)
release_src = p('/var/lib/ce-dev/release-src')
if release_src.is_symlink():
    print(f'unexpected symlink at {release_src}', file=sys.stderr)
    sys.exit(2)
if release_src.exists():
    release_src_present = True
    release_src_digest = tree_digest(release_src)
    release_src_entries = sorted(e.name for e in release_src.iterdir())
else:
    release_src_present = False
    release_src_digest = None
    release_src_entries = []

print(json.dumps({
    'version': p('/usr/local/lib/ce-dev/VERSION').read_text(encoding='utf-8').strip(),
    'lib_digest': tree_digest(p('/usr/local/lib/ce-dev')),
    'etc_digest': tree_digest(p('/etc/ce-dev')),
    'settings_sha256': settings_sha,
    'om_paths_absent': (not os.path.lexists(p('/usr/local/lib/om'))) and (not os.path.lexists(p('/etc/om'))),
    'unit_files': sorted(line.strip() for line in unit_files.stdout.splitlines() if _keep_unit_line(line)),
    'units': sorted(line.strip() for line in units.stdout.splitlines() if _keep_unit_line(line)),
    'release_src_present': release_src_present,
    'release_src_digest': release_src_digest,
    'release_src_entries': release_src_entries,
}, sort_keys=True))
'''

_TRANSITION_REFUSAL_SCRIPT = r'''
import hashlib, pathlib, sys
from unittest.mock import patch

sys.path.insert(0, '/usr/local/lib/ce-dev/lib')
import ce_kit

prev_tree = pathlib.Path(sys.argv[1])
archive_path = pathlib.Path(sys.argv[2])
version = sys.argv[3]
commit = sys.argv[4]

# Positive control: installed updater accepts its own same-layout tree.
ce_kit._require_compatible_installer(prev_tree)

archive_bytes = archive_path.read_bytes()
release_meta = {
    'tag': f'v{version}',
    'version': version,
    'commit': commit,
    'archive_name': archive_path.name,
    'archive_sha256': hashlib.sha256(archive_bytes).hexdigest(),
}

def _no_reexec(*args, **kwargs):
    raise AssertionError('Layout-incompatible update must refuse before reexec.')

with patch.object(ce_kit, '_select_github_release', return_value=release_meta), \
     patch.object(ce_kit, '_public_bytes', return_value=archive_bytes), \
     patch.object(ce_kit, '_verify_provenance', return_value={'verified': True}), \
     patch.object(ce_kit, 'reexec_to_checkout', side_effect=_no_reexec):
    try:
        rc = ce_kit.update_main(['apply', '--tag', f'v{version}', '--commit', commit, '--yes'])
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)
    except BaseException as exc:
        print(f'UNEXPECTED_ERROR: {type(exc).__name__}: {exc}', file=sys.stderr)
        sys.exit(3)

print(f'UNEXPECTED_ACCEPT: exit {rc}', file=sys.stderr)
sys.exit(0)
'''


def _parse_transition_snapshot(
    stdout: str,
    *,
    label: str,
    expected_version: str,
    expect_settings: bool,
) -> dict[str, Any]:
    try:
        snap = json.loads(stdout)
    except ValueError as exc:
        raise ReleaseError(f'Invalid layout-transition {label} snapshot JSON: {exc}') from None
    if not isinstance(snap, dict):
        raise ReleaseError(f'Invalid layout-transition {label} snapshot payload.')
    if snap.get('version') != expected_version:
        raise ReleaseError(
            f'Layout-transition {label} VERSION mismatch: expected {expected_version!r}, '
            f'got {snap.get("version")!r}.'
        )
    if snap.get('om_paths_absent') is not True:
        raise ReleaseError(f'Layout-transition {label} snapshot found unexpected /usr/local/lib/om or /etc/om.')
    for key in ('lib_digest', 'etc_digest'):
        if not SHA256_HEX_RE.fullmatch(str(snap.get(key) or '')):
            raise ReleaseError(f'Layout-transition {label} snapshot missing valid {key}.')
    settings_sha = snap.get('settings_sha256')
    if expect_settings and not SHA256_HEX_RE.fullmatch(str(settings_sha or '')):
        raise ReleaseError(f'Layout-transition {label} snapshot missing valid settings_sha256.')
    for key in ('unit_files', 'units', 'release_src_entries'):
        if not isinstance(snap.get(key), list):
            raise ReleaseError(f'Layout-transition {label} snapshot missing list field {key}.')
    rel_present = snap.get('release_src_present')
    if not isinstance(rel_present, bool):
        raise ReleaseError(f'Layout-transition {label} snapshot missing boolean release_src_present.')
    rel_digest = snap.get('release_src_digest')
    if rel_present:
        if not SHA256_HEX_RE.fullmatch(str(rel_digest or '')):
            raise ReleaseError(f'Layout-transition {label} snapshot missing valid release_src_digest.')
    else:
        if rel_digest is not None or snap['release_src_entries']:
            raise ReleaseError(f'Layout-transition {label} snapshot has inconsistent absent release_src fields.')
    return snap


def _trial_layout_transition(
    *,
    dexec: Callable[..., subprocess.CompletedProcess],
    dcp: Callable[[pathlib.Path, str], None],
    archive_path: pathlib.Path,
    version: str,
    commit: str,
    prev_archive: pathlib.Path,
    prev_version: str,
    prev_settings_raw: str | None,
    image: str,
    pid1: str,
    systemd_state: str,
) -> dict[str, Any]:
    """Prove the one-way ce-dev -> om refusal without altering the installed tree or services."""
    dexec(['mkdir', '-p', '/opt/release-trial', '/etc/ce-dev'])
    if prev_settings_raw is None:
        dexec(['rm', '-f', '/etc/ce-dev/settings.toml'])
    else:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', delete=False) as handle:
            handle.write(prev_settings_raw)
            tmp_path = pathlib.Path(handle.name)
        try:
            dcp(tmp_path, '/etc/ce-dev/settings.toml')
            dexec(['chown', 'root:root', '/etc/ce-dev/settings.toml'])
            dexec(['chmod', '0644', '/etc/ce-dev/settings.toml'])
        finally:
            tmp_path.unlink(missing_ok=True)

    dcp(prev_archive, f'/opt/release-trial/{prev_archive.name}')
    dexec(['mkdir', '-p', '/opt/release-trial/prev'])
    dexec(['tar', '-xzf', f'/opt/release-trial/{prev_archive.name}', '-C', '/opt/release-trial/prev'])
    dexec(['chmod', '-R', 'a+rX', '/opt/release-trial/prev'])
    dexec(['bash', f'/opt/release-trial/prev/os-{prev_version}/install.sh', 'dev', 'recovery', '--yes'])

    got_prev = dexec(['cat', '/usr/local/lib/ce-dev/VERSION']).stdout.strip()
    if got_prev != prev_version:
        raise ReleaseError(f'Previous install VERSION mismatch: expected {prev_version}, got {got_prev}.')
    integrity_before = dexec(['/usr/local/bin/omctl', 'host', 'update', 'integrity'])
    if 'PASS' not in integrity_before.stdout:
        raise ReleaseError(
            f'Pre-refusal omctl host update integrity did not report PASS: {integrity_before.stdout.strip()}'
        )

    # Stage the candidate archive outside the installed tree for the refusal check.
    dcp(archive_path, f'/opt/release-trial/{archive_path.name}')
    expect_settings = prev_settings_raw is not None
    snap_cmd = ['/usr/bin/python3', '-IB', '-c', _TRANSITION_SNAPSHOT_SCRIPT, '1' if expect_settings else '0']
    before = _parse_transition_snapshot(
        dexec(snap_cmd).stdout, label='before', expected_version=prev_version, expect_settings=expect_settings,
    )

    refusal = dexec(
        [
            '/usr/bin/python3', '-IB', '-c', _TRANSITION_REFUSAL_SCRIPT,
            f'/opt/release-trial/prev/os-{prev_version}',
            f'/opt/release-trial/{archive_path.name}',
            version,
            commit,
        ],
        check=False,
    )
    if refusal.returncode == 0:
        raise ReleaseError(
            'Layout transition refusal FAILED: previous updater accepted an om-layout release '
            f'(stdout={refusal.stdout!r}, stderr={refusal.stderr!r}).'
        )
    refusal_lines = [line.strip() for line in (refusal.stderr or '').splitlines() if line.strip()]
    if TRANSITION_REFUSAL_SENTENCE not in refusal_lines:
        raise ReleaseError(
            'Layout transition refusal did not emit the exact expected sentence '
            f'(exit {refusal.returncode}): expected {TRANSITION_REFUSAL_SENTENCE!r}, '
            f'got stderr={refusal.stderr!r}.'
        )

    integrity_after = dexec(['/usr/local/bin/omctl', 'host', 'update', 'integrity'])
    if 'PASS' not in integrity_after.stdout:
        raise ReleaseError(
            f'Post-refusal omctl host update integrity did not report PASS: {integrity_after.stdout.strip()}'
        )
    after = _parse_transition_snapshot(
        dexec(snap_cmd).stdout, label='after', expected_version=prev_version, expect_settings=expect_settings,
    )
    if after != before:
        changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
        raise ReleaseError(
            f'Layout transition refusal modified the installed host state (changed fields: {", ".join(changed)}).'
        )

    return {
        'layout_transition': True,
        'mode': f'layout-transition-refusal:{prev_version}->{version}',
        'image': image,
        'pid1': pid1,
        'systemd_state': systemd_state,
        'prev_version': prev_version,
        'target_version': version,
        'refusal': {
            'exit_code': refusal.returncode,
            'sentence': TRANSITION_REFUSAL_SENTENCE,
            'same_layout_accepted': True,
        },
        'before_after_identical': True,
        'digests': {
            'lib_digest': before['lib_digest'],
            'etc_digest': before['etc_digest'],
            'settings_sha256': before['settings_sha256'],
        },
        'services_unchanged': True,
        'integrity_before': 'PASS',
        'integrity_after': 'PASS',
        'notice': LAYOUT_TRANSITION_NOTICE,
        'does_not_prove': [
            'The layout move itself is proved by the practice round with the exact published archive (REHEARSAL.md).',
        ],
    }


def run_trial(
    archive_path: pathlib.Path,
    *,
    version: str,
    commit: str,
    prev_archive: pathlib.Path | None = None,
    prev_version: str | None = None,
    image: str = 'archlinux:base',
) -> dict[str, Any]:
    """Run the throwaway Arch Linux + systemd PID 1 recovery trial and negative control."""
    if not shutil.which('docker'):
        raise ReleaseError('docker is required to run the throwaway Arch container trial.')

    new_layout = _archive_layout(archive_path)
    if new_layout != 'om':
        raise ReleaseError(f'Target release archive {archive_path.name} must declare om layout (got {new_layout!r}).')
    layout_transition = False
    if prev_archive is not None:
        if not prev_version:
            raise ReleaseError('Upgrade trial requires --prev-version alongside --prev-archive.')
        layout_transition = _is_layout_transition(prev_archive, archive_path)

    new_settings, new_settings_raw = _read_archive_settings(archive_path)
    prev_settings, prev_settings_raw = (
        _read_archive_settings(prev_archive) if prev_archive is not None else (new_settings, None)
    )
    if prev_archive is not None and prev_settings['dev_host'] != new_settings['dev_host']:
        raise ReleaseError(
            f"Upgrade trial dev hostname mismatch: previous={prev_settings['dev_host']!r}, "
            f"new={new_settings['dev_host']!r}."
        )
    dev_host = new_settings['dev_host']
    accounts = {(s['owner'], s['home']) for s in (prev_settings, new_settings)}
    container = f'os-release-trial-{os.getpid()}-{secrets.token_hex(4)}'

    def dexec(cmd: list[str], *, check: bool = True, timeout: int = 300) -> subprocess.CompletedProcess:
        proc = _run(['docker', 'exec', container, *cmd], timeout=timeout)
        if check and proc.returncode != 0:
            raise ReleaseError(
                f'Container step failed ({cmd[0]} exit {proc.returncode}):\n'
                f'stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-2000:]}'
            )
        return proc

    def dcp(src: pathlib.Path, dest: str) -> None:
        proc = _run(['docker', 'cp', str(src), f'{container}:{dest}'], timeout=120)
        if proc.returncode != 0:
            raise ReleaseError(f'docker cp failed for {src}: {proc.stderr.strip()}')

    start = _run(
        [
            'docker', 'run', '-d',
            '--name', container,
            '--hostname', dev_host,
            '--privileged',
            '--cgroupns=private',
            '--tmpfs', '/run',
            '--tmpfs', '/run/lock',
            '--tmpfs', '/tmp',
            '--stop-signal=SIGRTMIN+3',
            image,
            '/usr/lib/systemd/systemd',
        ],
        timeout=180,
    )
    if start.returncode != 0:
        raise ReleaseError(f'Failed to start Arch container ({image}): {start.stderr.strip()}')

    try:
        # 1. Wait for PID 1 systemd to finish booting.
        pid1 = ''
        systemd_state = ''
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            pid1 = dexec(['cat', '/proc/1/comm'], check=False, timeout=10).stdout.strip()
            st = dexec(['systemctl', 'is-system-running'], check=False, timeout=10)
            systemd_state = (st.stdout or st.stderr).strip().splitlines()[0] if (st.stdout or st.stderr).strip() else ''
            if pid1 == 'systemd' and systemd_state in ('running', 'degraded'):
                break
            time.sleep(1)
        if pid1 != 'systemd' or systemd_state not in ('running', 'degraded'):
            raise ReleaseError(f'Container did not boot systemd as PID 1 (pid1={pid1!r}, state={systemd_state!r}).')

        # 2. Install minimal runtime packages and create invented owner account(s).
        upgrading = bool(prev_archive is not None and prev_version)
        normal_upgrade = upgrading and not layout_transition
        packages = ['python']
        if normal_upgrade:
            packages.extend(['e2fsprogs', 'sudo', 'git', 'git-lfs', 'php', 'npm'])
        dexec(['pacman', '-Sy', '--noconfirm', '--needed', *packages], timeout=300)
        if normal_upgrade:
            # Mount a sparse 620-GiB ext4 /home, stage host-hardware stub units, and place a stub
            # /opt/orca/current/AppRun so the real updater (`omctl host update apply --no-pull --yes`)
            # and Orca policy staging run unmodified inside the container.
            dexec([
                'bash', '-ec',
                'truncate -s 620G /var/tmp/trial-home.img && '
                'mkfs.ext4 -q -F /var/tmp/trial-home.img && '
                'mount -o loop /var/tmp/trial-home.img /home',
            ])
            stub_script = (
                'import pathlib\n'
                'root = pathlib.Path("/etc/systemd/system")\n'
                'for name in ("NetworkManager.service", "vmtoolsd.service", "tailscaled.service", "sshd.service", "fstrim.service"):\n'
                '    (root / name).write_text("[Unit]\\nDescription=Trial stub\\n[Service]\\nType=oneshot\\nExecStart=/usr/bin/true\\nRemainAfterExit=yes\\n[Install]\\nWantedBy=multi-user.target\\n")\n'
                '(root / "fstrim.timer").write_text("[Unit]\\nDescription=Trial stub timer\\n[Timer]\\nOnCalendar=weekly\\n[Install]\\nWantedBy=timers.target\\n")\n'
                'orca = pathlib.Path("/opt/orca/current/AppRun")\n'
                'orca.parent.mkdir(parents=True, exist_ok=True)\n'
                'orca.write_text("#!/bin/sh\\nexit 0\\n")\n'
                'orca.chmod(0o755)\n'
            )
            dexec(['python3', '-c', stub_script])
            dexec(['systemctl', 'daemon-reload'])
        for user, home in sorted(accounts):
            dexec(['bash', '-c', 'id -u "$1" >/dev/null 2>&1 || useradd -m -d "$2" -s /bin/bash -- "$1"',
                   'trial', user, home])

        if layout_transition:
            assert prev_archive is not None and prev_version
            return _trial_layout_transition(
                dexec=dexec,
                dcp=dcp,
                archive_path=archive_path,
                version=version,
                commit=commit,
                prev_archive=prev_archive,
                prev_version=prev_version,
                prev_settings_raw=prev_settings_raw,
                image=image,
                pid1=pid1,
                systemd_state=systemd_state,
            )

        dexec(['mkdir', '-p', '/opt/release-trial', '/etc/om'])

        def seed_settings(raw: str | None) -> None:
            if raw is None:
                dexec(['rm', '-f', '/etc/om/settings.toml'])
                return
            with tempfile.NamedTemporaryFile('w', encoding='utf-8', delete=False) as handle:
                handle.write(raw)
                tmp_path = pathlib.Path(handle.name)
            try:
                dcp(tmp_path, '/etc/om/settings.toml')
                dexec(['chown', 'root:root', '/etc/om/settings.toml'])
                dexec(['chmod', '0644', '/etc/om/settings.toml'])
            finally:
                tmp_path.unlink(missing_ok=True)

        # 3. Previous version install when upgrading; fresh install on the very first release.
        mode = 'fresh'
        upgrade_protected_folder = ''
        if upgrading:
            assert prev_archive is not None and prev_version
            mode = f'upgrade:{prev_version}->{version}'
            seed_settings(prev_settings_raw)
            dcp(prev_archive, f'/opt/release-trial/{prev_archive.name}')
            dexec(['mkdir', '-p', '/opt/release-trial/prev'])
            dexec(['tar', '-xzf', f'/opt/release-trial/{prev_archive.name}', '-C', '/opt/release-trial/prev'])
            dexec(['chmod', '-R', 'a+rX', '/opt/release-trial/prev'])
            dexec(['bash', f'/opt/release-trial/prev/os-{prev_version}/install.sh', 'dev', 'recovery', '--yes'])
            got_prev = dexec(['cat', '/usr/local/lib/om/VERSION']).stdout.strip()
            if got_prev != prev_version:
                raise ReleaseError(f'Previous install VERSION mismatch: expected {prev_version}, got {got_prev}.')
            dexec(['/usr/local/bin/omctl', 'host', 'update', 'integrity'])

        # 4. Install / upgrade to the new release archive.
        # On upgrade, keep the previous release's /etc/om/settings.toml untouched and run the
        # real updater from a root-owned protected copy so any required new setting without a default fails.
        dcp(archive_path, f'/opt/release-trial/{archive_path.name}')
        dexec(['mkdir', '-p', '/opt/release-trial/new'])
        dexec(['tar', '-xzf', f'/opt/release-trial/{archive_path.name}', '-C', '/opt/release-trial/new'])
        dexec(['chmod', '-R', 'a+rX', '/opt/release-trial/new'])
        if upgrading:
            upgrade_protected_folder = f'/var/lib/om/release-src/{commit[:12]}-1'
            stage_script = r'''
import hashlib, json, os, pathlib, shutil, sys
folder = pathlib.Path(sys.argv[1])
src = pathlib.Path(sys.argv[2])
commit, version, archive_sha = sys.argv[3], sys.argv[4], sys.argv[5]
folder.parent.mkdir(parents=True, exist_ok=True)
os.chmod(folder.parent, 0o755)
if folder.exists():
    shutil.rmtree(folder)
folder.mkdir(mode=0o700)
tree = folder / 'tree'
shutil.copytree(src, tree, symlinks=True)
os.chmod(tree, 0o755)
for root, dirs, files in os.walk(folder):
    os.lchown(root, 0, 0)
    for name in dirs + files:
        os.lchown(os.path.join(root, name), 0, 0)
meta = json.loads((tree / 'RELEASE.json').read_bytes())
sums = (tree / 'SHA256SUMS').read_bytes()
record = {
    'schema_version': 1, 'commit': commit, 'version': version, 'source_tree': meta['tree'],
    'path': str(tree), 'origin': 'manual-archive', 'archive_sha256': archive_sha,
    'manifest_digest': hashlib.sha256(sums).hexdigest(), 'files': len(sums.decode().splitlines()),
    'subject': 'Upgrade trial', 'checkout': None, 'state': 'verified', 'reason': None,
}
rec_path = folder / 'source.json'
rec_path.write_text(json.dumps(record, sort_keys=True) + '\n', encoding='utf-8')
os.chmod(rec_path, 0o644)
'''
            dexec([
                'python3', '-I', '-B', '-c', stage_script,
                upgrade_protected_folder,
                f'/opt/release-trial/new/os-{version}',
                commit,
                version,
                _sha256_file(archive_path),
            ])
            dexec([
                '/usr/bin/python3', '-I', '-B',
                f'{upgrade_protected_folder}/tree/kit/bin/omctl',
                'host', 'update', 'apply', '--no-pull', '--yes',
            ])
        else:
            seed_settings(new_settings_raw)
            dexec(['bash', f'/opt/release-trial/new/os-{version}/install.sh', 'dev', 'recovery', '--yes'])

        # 5. Read back version, settings, integrity, rollback backup, and systemd/services.
        active_settings = prev_settings if upgrading else new_settings
        expect_settings_toml = (prev_settings_raw if upgrading else new_settings_raw) is not None
        readback_script = r'''
import glob, json, pathlib, subprocess, sys
sys.path.insert(0, '/usr/local/lib/om/lib')
import om_core

version_text = pathlib.Path('/usr/local/lib/om/VERSION').read_text(encoding='utf-8').strip()
release_json = json.loads(pathlib.Path('/usr/local/lib/om/release.json').read_text(encoding='utf-8'))
archive_meta = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))
expect_settings = sys.argv[2] == '1'
rollbacks = sorted(glob.glob('/var/lib/om/rollback/kit-*'))
rollback_versions = []
for rb_dir in rollbacks:
    vpath = pathlib.Path(rb_dir) / 'VERSION'
    if vpath.is_file() and not vpath.is_symlink():
        rollback_versions.append(vpath.read_text(encoding='utf-8').strip())
templates = sorted(
    p.name for p in pathlib.Path('/usr/local/lib/om/templates').iterdir()
    if p.suffix in ('.service', '.timer', '.socket', '.slice')
)
units = subprocess.run(
    ['systemctl', 'list-unit-files', '--no-legend', '--no-pager', 'om-*', 'orca-*'],
    capture_output=True, text=True, check=False,
)
settings_ok = False if expect_settings else None
settings_path = pathlib.Path('/etc/om/settings.toml')
if expect_settings:
    if settings_path.is_symlink() or not settings_path.is_file():
        print('expected /etc/om/settings.toml to be a regular file', file=sys.stderr)
        sys.exit(2)
    try:
        import om_settings
        if not hasattr(om_settings, 'load_core'):
            print('om_settings.load_core is missing', file=sys.stderr)
            sys.exit(2)
        loaded = om_settings.load_core()
        if loaded['home'] != str(om_core.HOME):
            raise ValueError('installed home does not match the settings')
        settings_ok = True
    except Exception as exc:
        print(f'settings check failed: {exc}', file=sys.stderr)
        sys.exit(2)

print(json.dumps({
    'version': version_text,
    'release_json': release_json,
    'archive_meta': archive_meta,
    'owner': om_core.OWNER,
    'dev_host': om_core.DEV_HOST,
    'domain': om_core.DOMAIN,
    'settings_toml_checked': settings_ok,
    'rollback_count': len(rollbacks),
    'rollback_versions': rollback_versions,
    'unit_templates_count': len(templates),
    'systemd_units_installed': [line.strip() for line in units.stdout.splitlines() if line.strip()],
}, sort_keys=True))
'''
        rb = dexec([
            'python3', '-c', readback_script,
            f'/opt/release-trial/new/os-{version}/RELEASE.json',
            '1' if expect_settings_toml else '0',
        ])
        readback = json.loads(rb.stdout)
        if readback['version'] != version:
            raise ReleaseError(f"Installed VERSION {readback['version']!r} != {version!r}.")
        if readback['release_json'].get('version') != version:
            raise ReleaseError(f"release.json version {readback['release_json'].get('version')!r} != {version!r}.")
        if readback['archive_meta'].get('commit') != commit:
            raise ReleaseError(f"RELEASE.json commit {readback['archive_meta'].get('commit')!r} != {commit!r}.")
        if expect_settings_toml and readback.get('settings_toml_checked') is not True:
            raise ReleaseError(
                'Settings readback failed: archive includes settings.example.toml but '
                '/etc/om/settings.toml was not verified through om_settings.'
            )
        if (
            readback['owner'] != active_settings['owner']
            or readback['dev_host'] != active_settings['dev_host']
            or readback['domain'] != active_settings['domain']
        ):
            raise ReleaseError(
                f"Settings readback mismatch: got owner={readback['owner']!r}, host={readback['dev_host']!r}, "
                f"domain={readback['domain']!r}; expected owner={active_settings['owner']!r}, "
                f"host={active_settings['dev_host']!r}, domain={active_settings['domain']!r}."
            )
        if prev_archive is not None and prev_version:
            rb_versions = readback.get('rollback_versions') or []
            if prev_version not in rb_versions:
                raise ReleaseError(
                    f'Upgrade trial expected a rollback snapshot with VERSION {prev_version!r} '
                    f'under /var/lib/om/rollback/kit-*, found {rb_versions!r}.'
                )
        if readback['unit_templates_count'] < 1:
            raise ReleaseError('Installed kit templates contain no systemd unit definitions.')

        integrity = dexec(['/usr/local/bin/omctl', 'host', 'update', 'integrity'])
        if 'PASS' not in integrity.stdout:
            raise ReleaseError(f'omctl host update integrity did not report PASS: {integrity.stdout.strip()}')

        # 6. Negative control: prove a failed install stops on manifest failure for VERSION
        #    and leaves the installed tree intact.
        dexec(['rm', '-rf', '/opt/release-trial/tampered'])
        dexec(['cp', '-a', '/opt/release-trial/new', '/opt/release-trial/tampered'])
        dexec([
            'bash', '-c',
            'printf "tampered\\n" >> "$1"', 'trial',
            f'/opt/release-trial/tampered/os-{version}/VERSION',
        ])
        bad = dexec(
            ['bash', f'/opt/release-trial/tampered/os-{version}/install.sh', 'dev', 'recovery', '--yes'],
            check=False,
        )
        bad_output = (bad.stdout or '') + '\n' + (bad.stderr or '')
        if bad.returncode == 0:
            raise ReleaseError('Negative control FAILED: tampered release archive was accepted by install.sh dev recovery.')
        if bad.returncode != 1 or 'FAIL release manifest' not in bad_output or 'VERSION' not in bad_output:
            raise ReleaseError(
                f'Negative control FAILED: expected manifest failure for VERSION (exit 1), '
                f'got exit {bad.returncode}: {bad_output.strip()[:240]}'
            )
        after_ver = dexec(['cat', '/usr/local/lib/om/VERSION']).stdout.strip()
        if after_ver != version:
            raise ReleaseError(f'Negative control damaged installed VERSION: got {after_ver!r}, expected {version!r}.')
        dexec(['/usr/local/bin/omctl', 'host', 'update', 'integrity'])

        # 7. Run one real om-govx operation under systemd and prove ExecStopPost settles it to "succeeded".
        govx_script = r'''
import json, pathlib, subprocess, sys
sys.path.insert(0, '/usr/local/lib/om/lib')
import om_admin
import om_admin_store as st
import om_core as c

version = sys.argv[1]
templates = pathlib.Path('/usr/local/lib/om/templates')
for unit_name in ('om-gov.slice', 'om-gov-credential.socket', 'om-gov-credential@.service'):
    dest = pathlib.Path('/etc/systemd/system') / unit_name
    dest.write_text((templates / unit_name).read_text(encoding='utf-8'), encoding='utf-8')
subprocess.run(['systemctl', 'daemon-reload'], check=True)
c.atomic(c.CONFIG, json.dumps({'repos': [], 'writable_profiles': []}) + '\n', mode=0o644)
c.atomic(om_admin.POLICY, json.dumps({'schema_version': 1, 'owner': {'login': c.OWNER, 'github_id': 1}}) + '\n', mode=0o644)
subprocess.run(['/usr/bin/python3', '-I', '/usr/local/lib/om/bin/om-admin-settle', '--init'], check=True)
store = st.Store()

def mark_setup(s):
    s['setup'] = {'at': c.iso_now().isoformat(), 'by': 'release-trial', 'journal': 'trial', 'release': version}
    s['mode'] = 'normal'
    s['epoch'] += 1
    s['history'].append({'at': c.iso_now().isoformat(), 'field': 'setup', 'to': 'done', 'by': 'release-trial',
                         'reason': 'set up'})

store.update_state(mark_setup)
subprocess.run(['systemctl', 'start', 'om-gov-credential.socket'], check=True)

reply = om_admin.Admin().request(
    {'v': 3, 'capability': 'dev.journal', 'args': {'unit': 'om-hermes.service', 'lines': 5}},
    {'peer': 'owner', 'kind': 'owner', 'uid': 0},
)
op = reply.get('op') if isinstance(reply, dict) else None
result = reply.get('result') if isinstance(reply, dict) else None
# Admin.view deliberately omits step details. Read the durable record directly,
# before any reconciliation can mask a failed ExecStopPost.
stored = store.read(op['id']) if isinstance(op, dict) and op.get('id') else {}
steps = stored.get('steps')
step = steps[0] if isinstance(steps, list) and steps else {}
unit = str(step.get('unit') or '')

ok = (
    isinstance(op, dict)
    and op.get('state') == 'succeeded'
    and isinstance(result, dict)
    and result.get('ok') is True
    and unit == 'om-govx-' + op['id'][3:] + '-1.service'
    and step.get('state') == 'succeeded'
    and step.get('service_result') == 'success'
    and stored.get('state') == 'succeeded'
)
if not ok:
    print('om-govx trial did not settle to succeeded:', stored.get('state'), step.get('state'),
          step.get('service_result'), stored.get('verdict'), file=sys.stderr)
    journal_cmd = ['journalctl', '--no-pager', '-n', '40', '-u', 'om-gov-credential@*']
    if unit:
        journal_cmd.extend(['-u', unit])
    j = subprocess.run(journal_cmd, capture_output=True, text=True, check=False)
    if j.stdout:
        print(j.stdout, file=sys.stderr)
    if j.stderr:
        print(j.stderr, file=sys.stderr)
    sys.exit(2)

print(json.dumps({'op_id': op['id'], 'state': op['state'], 'unit': unit, 'ok': result['ok']}, sort_keys=True))
'''
        govx_proc = dexec(['/usr/bin/python3', '-I', '-c', govx_script, version])
        try:
            govx_trial = json.loads(govx_proc.stdout)
        except ValueError as error:
            raise ReleaseError('Missing or invalid om-govx trial result.') from error
        if (not isinstance(govx_trial, dict) or govx_trial.get('state') != 'succeeded'
                or govx_trial.get('ok') is not True or not str(govx_trial.get('unit')).startswith('om-govx-')):
            raise ReleaseError('om-govx trial did not settle to succeeded.')

        # 8. Break and repair the command only after testing the original installation.
        if upgrade_protected_folder:
            dexec(['rm', '-rf', upgrade_protected_folder])
        _trial_offline_repair(dexec, archive_path, version, commit)
        return {
            'layout_transition': False,
            'offline_repair': 'saved copy and local archive passed',
            'mode': mode,
            'image': image,
            'pid1': pid1,
            'systemd_state': systemd_state,
            'readback': readback,
            'negative_control': {
                'tampered_exit_code': bad.returncode,
                'installed_tree_intact': True,
            },
            'govx_trial': govx_trial,
            'does_not_prove': (
                [
                    'Update in a container does not prove a full foundation Arch package install (pacman -Syu) or real host hardware services.',
                    'Runs dev_configure() with stubbed host units and Orca AppRun; does not prove Orca, Hermes, or OM Browser runtime activation.',
                    'Does not test server-side release download and build-provenance verification (covered in Part B).',
                ]
                if upgrading
                else [
                    'Recovery install in a container does not prove a full foundation Arch package install (pacman -Syu) on a real host.',
                    'Does not run full dev_configure() service enablement or Orca, Hermes, or OM Browser runtime activation.',
                    'Does not test server-side release download and build-provenance verification (covered in Part B).',
                ]
            ),
        }
    finally:
        _run(['docker', 'rm', '-f', container], timeout=60)


def select_ship_release(
    releases: list[dict],
    *,
    requested_tag: str = '',
) -> dict[str, Any]:
    """Validate and select an open v0.6.N pre-release newer than the highest shipped release."""
    requested = requested_tag.strip()
    if requested and parse_tag_number(requested) is None:
        raise ReleaseError(f'Invalid release tag {requested!r}; expected v0.6.N.')

    non_draft = [r for r in releases if isinstance(r, dict) and not r.get('draft')]
    prereleases: list[tuple[int, dict]] = []
    published: list[tuple[int, dict]] = []
    by_tag: dict[str, dict] = {}
    for rel in non_draft:
        tag_name = str(rel.get('tag_name') or '')
        num = parse_tag_number(tag_name)
        if num is None:
            continue
        by_tag[tag_name] = rel
        if rel.get('prerelease'):
            prereleases.append((num, rel))
        else:
            published.append((num, rel))

    highest_published_num = max((num for num, _ in published), default=None)

    if requested:
        target = by_tag.get(requested)
        if target is None:
            raise ReleaseError(f'Release {requested} does not exist (or is a draft).')
        if not target.get('prerelease'):
            raise ReleaseError(f'Release {requested} is already shipped (not a pre-release).')
        target_num = parse_tag_number(requested)
        assert target_num is not None
        if highest_published_num is not None and target_num <= highest_published_num:
            raise ReleaseError(
                f'Pre-release {requested} is not newer than highest shipped release '
                f'v0.6.{highest_published_num}; refusing downgrade.'
            )
    else:
        eligible = [
            (num, rel) for num, rel in prereleases
            if highest_published_num is None or num > highest_published_num
        ]
        if not eligible:
            if highest_published_num is not None:
                raise ReleaseError(
                    f'No open v0.6.N pre-release newer than highest shipped release '
                    f'v0.6.{highest_published_num} found to ship.'
                )
            raise ReleaseError('No open v0.6.N pre-release found to ship.')
        if len(eligible) > 1:
            names = ', '.join(rel['tag_name'] for _, rel in sorted(eligible))
            raise ReleaseError(
                f'Multiple open pre-releases exist ({names}); specify the tag input explicitly.'
            )
        target_num, target = eligible[0]
        requested = str(target['tag_name'])

    version = f'0.6.{target_num}'
    expected_asset = f'os-{version}.tar.gz'
    raw_assets = [a for a in (target.get('assets') or ()) if isinstance(a, dict)]
    assets = [str(a.get('name') or '') for a in raw_assets]
    if assets != [expected_asset]:
        raise ReleaseError(
            f'Pre-release {requested} must have exactly one asset {expected_asset}, found {assets!r}.'
        )
    release_id = target.get('id')
    asset_id = raw_assets[0].get('id')
    if type(release_id) is not int or release_id <= 0 or type(asset_id) is not int or asset_id <= 0:
        raise ReleaseError(f'Pre-release {requested} is missing valid release or asset IDs.')

    older_published = [(num, rel) for num, rel in published if num < target_num]
    prev_tag = max(older_published, key=lambda pair: pair[0])[1]['tag_name'] if older_published else ''

    return {
        'tag': requested,
        'version': version,
        'asset': expected_asset,
        'release_id': str(release_id),
        'asset_id': str(asset_id),
        'prev_tag': str(prev_tag),
    }


def _resolve_live_tag_commit(
    repo: str,
    tag: str,
    api_request: Callable[..., tuple[int, Any]],
) -> str:
    status, data = api_request(f'repos/{repo}/git/ref/tags/{tag}', method='GET')
    if status != 200 or not isinstance(data, dict):
        raise ReleaseError(f'Could not read tag ref {tag} (HTTP {status}).')
    obj = data.get('object') if isinstance(data.get('object'), dict) else {}
    obj_type = obj.get('type')
    obj_sha = str(obj.get('sha') or '')
    if obj_type == 'commit' and SHA40_RE.fullmatch(obj_sha):
        return obj_sha
    if obj_type == 'tag' and SHA40_RE.fullmatch(obj_sha):
        t_status, t_data = api_request(f'repos/{repo}/git/tags/{obj_sha}', method='GET')
        if t_status == 200 and isinstance(t_data, dict):
            peeled = t_data.get('object') if isinstance(t_data.get('object'), dict) else {}
            peeled_sha = str(peeled.get('sha') or '')
            if peeled.get('type') == 'commit' and SHA40_RE.fullmatch(peeled_sha):
                return peeled_sha
    raise ReleaseError(f'Tag {tag} does not resolve to a valid commit SHA.')


def publish_prerelease(
    *,
    repo: str,
    tag: str,
    version: str,
    sha: str,
    tarball_path: pathlib.Path,
    expected_sha256: str,
    notes: str,
    layout_transition: bool = False,
    enforce_daily_limit: bool = False,
    list_releases: Callable[[], list[dict]] | None = None,
    now: Callable[[], datetime.datetime] | None = None,
    api_request: Callable[..., tuple[int, Any]] = _gh_api_request,
) -> dict[str, Any]:
    """Confirm absence (HTTP 404), atomically reserve the tag, upload to a draft, verify, then publish.

    Never treats a transient API error as absence and never lets `gh release create` reuse an
    existing tag pointing at another commit.
    """
    if layout_transition and LAYOUT_TRANSITION_NOTICE not in notes:
        notes = f'> **{LAYOUT_TRANSITION_NOTICE}**\n\n{notes}' if notes else f'> **{LAYOUT_TRANSITION_NOTICE}**'
    expected_body = notes.replace('\r\n', '\n')
    if parse_tag_number(tag) is None or tag != f'v{version}':
        raise ReleaseError(f'Tag {tag!r} does not match version {version!r}.')
    if not SHA40_RE.fullmatch(sha):
        raise ReleaseError(f'Invalid commit SHA {sha!r}.')
    if not SHA256_HEX_RE.fullmatch(expected_sha256):
        raise ReleaseError(f'Invalid expected SHA-256 {expected_sha256!r}.')
    if not tarball_path.is_file() or tarball_path.name != f'os-{version}.tar.gz':
        raise ReleaseError(f'Missing or misnamed tarball {tarball_path}.')
    actual_sha256 = _sha256_file(tarball_path)
    if actual_sha256 != expected_sha256:
        raise ReleaseError(f'Archive digest mismatch: expected {expected_sha256}, got {actual_sha256}.')

    def _require_no_routine_today(stage_note: str) -> None:
        if not enforce_daily_limit:
            return
        live_releases = list_releases() if list_releases is not None else _gh_paginated_releases_strict(repo)
        current_utc = now() if now is not None else datetime.datetime.now(datetime.timezone.utc)
        if current_utc.tzinfo is None or current_utc.utcoffset() is None:
            raise ReleaseError('Current clock time must be timezone-aware.')
        today_china = current_utc.astimezone(CHINA_TZ).date()
        prior = _routine_release_today(existing_releases=live_releases, today_china=today_china)
        if prior is not None:
            prior_tag, prior_at = prior
            raise ReleaseError(
                f'Routine release {prior_tag} already came out at '
                f'{prior_at.strftime("%H:%M")} China time on {today_china.isoformat()}; {stage_note}'
            )

    # 1. Require confirmed HTTP 404 for both tag ref and release.
    tag_status, _ = api_request(f'repos/{repo}/git/ref/tags/{tag}', method='GET')
    if tag_status == 200:
        raise ReleaseError(f'Tag {tag} already exists; refusing to overwrite.')
    if tag_status != 404:
        raise ReleaseError(f'Could not confirm tag {tag} is absent (HTTP {tag_status}); refusing to publish.')

    rel_status, _ = api_request(f'repos/{repo}/releases/tags/{tag}', method='GET')
    if rel_status == 200:
        raise ReleaseError(f'Release {tag} already exists; refusing to overwrite.')
    if rel_status != 404:
        raise ReleaseError(f'Could not confirm release {tag} is absent (HTTP {rel_status}); refusing to publish.')

    # 1b. Refresh the live daily routine guard immediately before reserving a new tag.
    _require_no_routine_today('refusing to publish a second routine release today.')

    # 2. Atomically create the tag ref on the exact tested commit (create-only; 422 if raced).
    ref_status, ref_data = api_request(
        f'repos/{repo}/git/refs',
        method='POST',
        body={'ref': f'refs/tags/{tag}', 'sha': sha},
    )
    if ref_status != 201 or not isinstance(ref_data, dict):
        raise ReleaseError(f'Create-only tag reservation failed for {tag} (HTTP {ref_status}).')
    created_sha = str(((ref_data.get('object') or {}) if isinstance(ref_data.get('object'), dict) else {}).get('sha') or '')
    if created_sha != sha:
        raise ReleaseError(f'Reserved tag {tag} resolved to {created_sha!r}, expected {sha}.')

    # 3. Create a draft pre-release first so nothing becomes public until upload + verification pass.
    draft_status, draft_data = api_request(
        f'repos/{repo}/releases',
        method='POST',
        body={
            'tag_name': tag,
            'target_commitish': sha,
            'name': tag,
            'body': notes,
            'draft': True,
            'prerelease': True,
            'make_latest': 'false',
        },
    )
    if draft_status != 201 or not isinstance(draft_data, dict) or type(draft_data.get('id')) is not int or draft_data['id'] <= 0:
        raise ReleaseError(f'Draft release creation failed for {tag} (HTTP {draft_status}).')
    release_id = draft_data['id']

    # 4. Upload the single archive asset directly to this exact draft release ID.
    asset_name = f'os-{version}.tar.gz'
    up_status, up_data = api_request(
        f'https://uploads.github.com/repos/{repo}/releases/{release_id}/assets?name={asset_name}',
        method='POST',
        input_file=tarball_path,
        content_type='application/gzip',
    )
    if up_status != 201 or not isinstance(up_data, dict) or type(up_data.get('id')) is not int or up_data['id'] <= 0:
        raise ReleaseError(f'Asset upload failed for draft release {release_id} (HTTP {up_status}).')
    asset_id = up_data['id']

    # 5. Verify draft release, single asset, required SHA-256 digest, and live tag directly before PATCH.
    chk_status, chk_data = api_request(f'repos/{repo}/releases/{release_id}', method='GET')
    if chk_status != 200 or not isinstance(chk_data, dict):
        raise ReleaseError(f'Could not inspect draft release {release_id} (HTTP {chk_status}); release remains a draft.')
    raw_chk_assets = chk_data.get('assets')
    chk_assets = [a for a in raw_chk_assets if isinstance(a, dict)] if isinstance(raw_chk_assets, list) else []
    chk_body = chk_data.get('body')
    if (
        chk_data.get('id') != release_id
        or chk_data.get('draft') is not True
        or chk_data.get('prerelease') is not True
        or chk_data.get('tag_name') != tag
        or not isinstance(chk_body, str)
        or chk_body.replace('\r\n', '\n') != expected_body
        or len(chk_assets) != 1
        or chk_assets[0].get('id') != asset_id
        or chk_assets[0].get('name') != asset_name
    ):
        raise ReleaseError(f'Draft release {release_id} failed pre-publish verification; release remains a draft.')
    reported_digest = chk_assets[0].get('digest')
    if reported_digest != f'sha256:{expected_sha256}':
        raise ReleaseError(
            f'Draft asset digest missing or mismatched ({reported_digest!r} != sha256:{expected_sha256}); '
            f'release {release_id} remains a draft.'
        )

    live_sha = _resolve_live_tag_commit(repo, tag, api_request)
    if live_sha != sha:
        raise ReleaseError(f'Tag {tag} points to {live_sha}, expected {sha}; release {release_id} remains a draft.')

    # 5b. Re-verify daily routine limit directly before PATCH so a release finished during upload leaves this one in draft.
    _require_no_routine_today(f'release {release_id} remains a draft.')

    # 6. Publish the verified draft as a pre-release (never Latest).
    pub_status, pub_data = api_request(
        f'repos/{repo}/releases/{release_id}',
        method='PATCH',
        body={'draft': False, 'prerelease': True, 'make_latest': 'false'},
    )
    if pub_status != 200 or not isinstance(pub_data, dict):
        raise ReleaseError(f'Failed to publish pre-release {release_id} (HTTP {pub_status}).')

    # 7. Post-publish readback of release by ID and public tag ref (detects moved tag; no auto-undo).
    post_status, post_rel = api_request(f'repos/{repo}/releases/{release_id}', method='GET')
    if post_status != 200 or not isinstance(post_rel, dict):
        raise ReleaseError(f'Post-publish readback failed for release {release_id} (HTTP {post_status}).')
    raw_post_assets = post_rel.get('assets')
    post_assets = [a for a in raw_post_assets if isinstance(a, dict)] if isinstance(raw_post_assets, list) else []
    post_body = post_rel.get('body')
    if (
        post_rel.get('id') != release_id
        or post_rel.get('tag_name') != tag
        or post_rel.get('draft') is not False
        or post_rel.get('prerelease') is not True
        or not isinstance(post_body, str)
        or post_body.replace('\r\n', '\n') != expected_body
        or len(post_assets) != 1
        or post_assets[0].get('id') != asset_id
        or post_assets[0].get('name') != asset_name
        or post_assets[0].get('digest') != f'sha256:{expected_sha256}'
    ):
        raise ReleaseError(f'Unexpected post-publish state for release {release_id}.')

    post_sha = _resolve_live_tag_commit(repo, tag, api_request)
    if post_sha != sha:
        raise ReleaseError(
            f'Post-publish tag {tag} points to {post_sha}, expected {sha}; tag moved during publication.'
        )

    return {
        'release_id': release_id,
        'asset_id': asset_id,
        'tag': tag,
        'sha': sha,
        'asset': asset_name,
        'sha256': expected_sha256,
    }


SHIP_RELEASE_LIST_MAX_PAGES = 200


def _validate_live_release_rows(rows: Any, *, context: str) -> list[dict]:
    """Validate that a live GitHub release page is a list of well-formed release dicts."""
    if not isinstance(rows, list):
        raise ReleaseError(f'Unexpected release list payload ({context}).')
    validated: list[dict] = []
    for row in rows:
        if (
            not isinstance(row, dict)
            or type(row.get('draft')) is not bool
            or type(row.get('prerelease')) is not bool
        ):
            raise ReleaseError(f'Unexpected release entry ({context}).')
        tag_name = row.get('tag_name')
        if not row['draft']:
            if not isinstance(tag_name, str) or not tag_name.strip() or tag_name != tag_name.strip():
                raise ReleaseError(f'Release entry is missing a valid tag_name ({context}).')
        elif tag_name is not None and not isinstance(tag_name, str):
            raise ReleaseError(f'Draft release entry has an invalid tag_name ({context}).')
        validated.append(row)
    return validated


def _gh_paginated_releases_strict(repo: str) -> list[dict]:
    """Fetch every release page via `gh api --paginate --slurp` (honoring Link headers) with strict row validation."""
    endpoint = f'repos/{repo}/releases?per_page=100'
    pages = _gh_api_json(endpoint, paginate=True)
    if not isinstance(pages, list):
        raise ReleaseError(f'Unexpected paginated GitHub API payload for {endpoint}.')
    items: list[dict] = []
    for idx, page in enumerate(pages, 1):
        items.extend(_validate_live_release_rows(page, context=f'page {idx}'))
    return items


def _list_live_releases(
    repo: str,
    api_request: Callable[..., tuple[int, Any]],
    *,
    max_pages: int | None = None,
) -> list[dict]:
    """Read the complete paginated GitHub releases list via `api_request`, failing closed on errors or truncation."""
    limit = SHIP_RELEASE_LIST_MAX_PAGES if max_pages is None else max_pages
    items: list[dict] = []
    for page in range(1, limit + 1):
        status, data = api_request(f'repos/{repo}/releases?per_page=100&page={page}', method='GET')
        if status != 200 or not isinstance(data, list):
            raise ReleaseError(f'Could not read release list page {page} (HTTP {status}).')
        items.extend(_validate_live_release_rows(data, context=f'page {page}'))
        if len(data) < 100:
            return items
    raise ReleaseError(f'Release list exceeded {limit} pages; refusing incomplete Ship check.')


def promote_ship_release(
    *,
    repo: str,
    release_id: int,
    asset_id: int,
    tag: str,
    asset_name: str,
    asset_sha256: str,
    commit: str,
    notes: str,
    prev_tag: str = '',
    api_request: Callable[..., tuple[int, Any]] | None = None,
    list_releases: Callable[[str], list[dict]] | None = None,
) -> dict[str, Any]:
    """Re-verify the exact pre-release, single asset digest, Latest==prev_tag, full release list, and tag commit, then promote by ID.

    Reads back the release by ID, `releases/latest` (never unsupported `isLatest`), the paginated release list, and the public tag ref.
    """
    use_default_api = api_request is None
    if api_request is None:
        api_request = _gh_api_request
    if parse_tag_number(tag) is None:
        raise ReleaseError(f'Invalid tag {tag!r}.')
    if prev_tag and parse_tag_number(prev_tag) is None:
        raise ReleaseError(f'Invalid prev_tag {prev_tag!r}.')
    if not SHA40_RE.fullmatch(commit) or not SHA256_HEX_RE.fullmatch(asset_sha256):
        raise ReleaseError('Invalid commit or asset SHA-256 for Ship promotion.')

    # 1. Re-fetch live pre-release by exact release_id and require exact digest (no fallback).
    rel_status, rel = api_request(f'repos/{repo}/releases/{release_id}', method='GET')
    if rel_status != 200 or not isinstance(rel, dict):
        raise ReleaseError(f'Could not read release ID {release_id} (HTTP {rel_status}).')
    if rel.get('id') != release_id or rel.get('tag_name') != tag:
        raise ReleaseError(f'Release ID {release_id} no longer matches expected tag {tag}.')
    if rel.get('draft') is not False or rel.get('prerelease') is not True:
        raise ReleaseError(f'Release {tag} (ID {release_id}) is no longer an open pre-release.')

    raw_assets = rel.get('assets')
    assets = [a for a in raw_assets if isinstance(a, dict)] if isinstance(raw_assets, list) else []
    if len(assets) != 1 or assets[0].get('id') != asset_id or assets[0].get('name') != asset_name:
        raise ReleaseError(
            f'Release {tag} (ID {release_id}) asset changed since prepare; refusing to ship.'
        )
    live_digest = assets[0].get('digest')
    if live_digest != f'sha256:{asset_sha256}':
        raise ReleaseError(
            f'Release {tag} asset digest missing or mismatched ({live_digest!r} != sha256:{asset_sha256}); refusing to ship.'
        )
    expected_urgent = extract_urgent_reason(notes, strict=True)
    if extract_urgent_reason(rel.get('body'), strict=True) != expected_urgent:
        raise ReleaseError(f'Release {tag} urgent header changed between prepare and ship; prepare again.')

    # 2. Directly before PATCH: Latest must still match prepared prev_tag (or 404 for the first release).
    lat_status, lat_data = api_request(f'repos/{repo}/releases/latest', method='GET')
    if not prev_tag:
        if lat_status != 404:
            got = lat_data.get('tag_name') if isinstance(lat_data, dict) and lat_status == 200 else f'HTTP {lat_status}'
            raise ReleaseError(f'Expected no Latest release before first Ship, found {got!r}; prepare again.')
    else:
        if lat_status != 200 or not isinstance(lat_data, dict) or lat_data.get('tag_name') != prev_tag:
            got = lat_data.get('tag_name') if isinstance(lat_data, dict) and lat_status == 200 else f'HTTP {lat_status}'
            raise ReleaseError(f'Latest release is {got!r}, expected {prev_tag!r}; prepare again.')

    # 3. Directly before the final ref check: re-read the complete live release list and re-run selection.
    try:
        if list_releases is not None:
            live_releases = _validate_live_release_rows(
                list_releases(f'repos/{repo}/releases?per_page=100'),
                context='release list',
            )
        elif use_default_api:
            live_releases = _gh_paginated_releases_strict(repo)
        else:
            live_releases = _list_live_releases(repo, api_request)
        selected = select_ship_release(live_releases, requested_tag=tag)
    except ReleaseError as exc:
        msg = str(exc).rstrip('.')
        if 'prepare again' not in msg.lower():
            msg = f'{msg}; prepare again'
        raise ReleaseError(f'{msg}.') from None
    if (
        selected['release_id'] != str(release_id)
        or selected['asset_id'] != str(asset_id)
        or selected['asset'] != asset_name
    ):
        raise ReleaseError(f'Release {tag} selection changed since prepare; prepare again.')
    if selected['prev_tag'] != prev_tag:
        raise ReleaseError(
            f"Previous shipped release is {selected['prev_tag']!r}, expected {prev_tag!r}; prepare again."
        )
    live_body = next((r.get('body') for r in live_releases if str(r.get('id')) == selected['release_id']), None)
    if extract_urgent_reason(live_body, strict=True) != expected_urgent:
        raise ReleaseError(f'Release {tag} urgent header changed between prepare and ship; prepare again.')

    # 4. Directly before PATCH: re-verify live tag still resolves to the exact checked commit.
    live_commit = _resolve_live_tag_commit(repo, tag, api_request)
    if live_commit != commit:
        raise ReleaseError(f'Tag {tag} moved from {commit} to {live_commit}; refusing to ship.')

    # 5. Promote by exact release_id.
    edit_status, _ = api_request(
        f'repos/{repo}/releases/{release_id}',
        method='PATCH',
        body={'prerelease': False, 'make_latest': 'true', 'body': notes},
    )
    if edit_status != 200:
        raise ReleaseError(f'Failed to promote release {release_id} (HTTP {edit_status}).')

    # 6. Verified post-ship readback: release by ID, releases/latest, and public tag ref.
    post_status, post_rel = api_request(f'repos/{repo}/releases/{release_id}', method='GET')
    if post_status != 200 or not isinstance(post_rel, dict):
        raise ReleaseError(f'Post-ship readback failed for release {release_id} (HTTP {post_status}).')
    raw_post_assets = post_rel.get('assets')
    post_assets = [a for a in raw_post_assets if isinstance(a, dict)] if isinstance(raw_post_assets, list) else []
    if (
        post_rel.get('id') != release_id
        or post_rel.get('tag_name') != tag
        or post_rel.get('draft') is not False
        or post_rel.get('prerelease') is not False
        or len(post_assets) != 1
        or post_assets[0].get('id') != asset_id
        or post_assets[0].get('name') != asset_name
        or post_assets[0].get('digest') != f'sha256:{asset_sha256}'
    ):
        raise ReleaseError(f'Unexpected post-ship state for release {release_id}.')
    if extract_urgent_reason(post_rel.get('body'), strict=True) != expected_urgent:
        raise ReleaseError(f'Post-ship release {release_id} urgent header does not match shipped notes.')

    latest_status, latest_rel = api_request(f'repos/{repo}/releases/latest', method='GET')
    if latest_status != 200 or not isinstance(latest_rel, dict):
        raise ReleaseError(f'Post-ship Latest readback failed (HTTP {latest_status}).')
    if latest_rel.get('id') != release_id or latest_rel.get('tag_name') != tag:
        raise ReleaseError(
            f"Latest release is {latest_rel.get('tag_name')!r} (ID {latest_rel.get('id')!r}), "
            f'expected {tag} (ID {release_id}).'
        )
    if extract_urgent_reason(latest_rel.get('body'), strict=True) != expected_urgent:
        raise ReleaseError(f'Post-ship Latest urgent header does not match shipped notes for {tag}.')

    post_commit = _resolve_live_tag_commit(repo, tag, api_request)
    if post_commit != commit:
        raise ReleaseError(
            f'Post-ship tag {tag} points to {post_commit}, expected {commit}; tag moved during promotion.'
        )

    return {
        'release_id': release_id,
        'asset_id': asset_id,
        'tag': tag,
        'asset': asset_name,
        'latest_confirmed': True,
    }


def unclosed_block(text: str) -> tuple[str, int] | None:
    """The first code block or HTML comment that can hide what follows, as (problem, line number).

    This is stricter than Markdown on purpose, so it needs no knowledge of nesting: a code block must close in the
    column where it opened, with no line in between that leaves its list or quote, and a comment in its own line."""
    opened = None
    for number, raw in enumerate(re.split(r'\r\n|\r|\n', text), 1):
        line = raw.expandtabs(4)
        if opened:
            prefix, sign, first = opened
            if '>' in prefix:
                line = re.sub(r'>(?! )', '> ', line)
            if not (line + ' ' * len(prefix)).startswith(prefix):
                break
            rest = line[len(prefix):].rstrip(' ')
            if rest.startswith(sign) and not rest.strip(sign[0]):
                opened = None
            continue
        before = BLOCK_PREFIX_RE.match(line)[0]
        if fence := CODE_FENCE_RE.match(line[len(before):]):
            prefix = re.sub(r'[^ >]', ' ', re.sub(r'>(?! )', '> ', before))
            opened = prefix, fence[1] or fence[2], number
            continue
        if not line.startswith('<!--', len(before)):       # after a comment at the start, backticks are plain text
            line = CODE_SPAN_RE.sub('', line)
        if '<!--' in HTML_COMMENT_RE.sub('', line):
            return 'an HTML comment in line {} and does not close it in that line', number
    return ('a code block in line {} and does not close it in the same column', opened[2]) if opened else None


def _pr_title(pr: dict) -> str:
    return ' '.join(str(pr.get('title') or '').strip().split())


def _collected_text(text: str) -> str:
    """A text taken from a pull request, or a marker for one that would hide the entries below it."""
    return LEFT_OUT_TEXT if unclosed_block(f'- {text}') else text


def _ordered_prs(prs: list[dict]) -> list[dict]:
    unique = {pr['number']: pr for pr in prs if isinstance(pr, dict) and isinstance(pr.get('number'), int)}
    return [unique[number] for number in sorted(unique)]


def _pr_summary(pr: dict) -> str:
    return _extract_release_note_line(str(pr.get('body') or '')) or _pr_title(pr)


def left_out_prs(prs: list[dict], *, automatic: bool) -> list[int]:
    """Numbers of the pull requests with a text that render_notes leaves out; `automatic` without a release text."""
    return [pr['number'] for pr in _ordered_prs(prs)
            if any(_collected_text(text) != text
                   for text in (_pr_title(pr), *([_pr_summary(pr)] if automatic else [])))]


def _extract_release_note_line(body: str) -> str:
    if not body:
        return ''
    match = RELEASE_NOTE_HEADING_RE.search(body)
    if not match:
        return ''
    rest = body[match.end():]
    next_heading = NEXT_HEADING_RE.search(rest)
    section = rest[:next_heading.start()] if next_heading else rest
    section = HTML_COMMENT_RE.sub('', section)
    for raw in section.splitlines():
        line = raw.strip().lstrip('-*').strip()
        if line and line.lower() not in ('none', 'n/a', 'none.'):
            return line
    return ''


def _pr_topic(pr: dict) -> str:
    labels = [
        str(lbl.get('name') if isinstance(lbl, dict) else lbl).strip()
        for lbl in (pr.get('labels') or ())
    ]
    for label in labels:
        low = label.lower()
        for prefix in ('topic:', 'area:'):
            if low.startswith(prefix) and len(label) > len(prefix):
                return label[len(prefix):].strip().capitalize()
    for label in labels:
        low = label.lower()
        if low and low not in GENERIC_LABELS:
            return label.capitalize()
    title = str(pr.get('title') or '').strip()
    if ':' in title:
        head = title.split(':', 1)[0].strip()
        if 1 <= len(head) <= 32 and re.fullmatch(r'[A-Za-z0-9 _/-]+', head):
            return head[:1].upper() + head[1:]
    return 'General'


def _is_fix_pr(pr: dict) -> bool:
    labels = {
        str(lbl.get('name') if isinstance(lbl, dict) else lbl).strip().lower()
        for lbl in (pr.get('labels') or ())
    }
    if labels & FIX_LABELS:
        return True
    if labels & NEW_LABELS:
        return False
    title = str(pr.get('title') or '')
    return bool(FIX_TITLE_RE.search(title))


def _automatic_release_sections(ordered_prs: list[dict]) -> list[str]:
    new_items: list[str] = []
    fixes_by_topic: dict[str, list[str]] = {}
    for pr in ordered_prs:
        number = pr['number']
        summary = _collected_text(_pr_summary(pr))
        entry = f'- {summary} (#{number})'
        if _is_fix_pr(pr):
            topic = _pr_topic(pr)
            fixes_by_topic.setdefault(topic, []).append(entry)
        elif summary.lower().removesuffix('.') != 'no user-facing change':
            new_items.append(entry)

    lines = ['## New', '']
    lines.extend(new_items or ['- No new features in this release.'])
    lines.extend(['', '## Fixes', ''])
    if fixes_by_topic:
        topics = sorted((t for t in fixes_by_topic if t != 'General'), key=str.lower)
        if 'General' in fixes_by_topic:
            topics.append('General')
        for idx, topic in enumerate(topics):
            if idx:
                lines.append('')
            lines.extend([f'### {topic}', ''])
            lines.extend(fixes_by_topic[topic])
    else:
        lines.append('- No bug fixes in this release.')
    return lines


def render_notes(
    *,
    repo: str,
    tag: str,
    commit: str,
    prs: list[dict],
    prev_tag: str = '',
    headline: str = '',
    release_text: str = '',
    layout_transition: bool = False,
    urgent_reason: str = '',
) -> str:
    """Render the release introduction, summary, and full pull request list."""
    cleaned_urgent = clean_urgent_reason(urgent_reason)
    num = parse_tag_number(tag)
    if num is None:
        raise ReleaseError(f'Invalid tag {tag!r}; expected v0.6.N.')
    if not SHA40_RE.fullmatch(commit or ''):
        raise ReleaseError(f'Invalid commit SHA {commit!r}.')
    version = f'0.6.{num}'

    ordered_prs = _ordered_prs(prs)

    if prev_tag:
        prev_line = (
            f'{PREV_RELEASE_LINE_PREFIX}[{prev_tag}](https://github.com/{repo}/releases/tag/{prev_tag}) · '
            f'[Full diff](https://github.com/{repo}/compare/{prev_tag}...{tag}) · '
            f'Commit `{commit}`'
        )
    else:
        prev_line = f'{FIRST_RELEASE_LINE_PREFIX}· Commit `{commit}`'

    clean_headline = ' '.join(headline.strip().split())
    if clean_headline.casefold().startswith('urgent:'):
        raise ReleaseError('Headline must not start with "Urgent:". Ship preserves the reason from the pre-release.')
    if not clean_headline:
        count = len(ordered_prs)
        noun = 'pull request' if count == 1 else 'pull requests'
        clean_headline = f'OS {version} bundles {count} merged {noun}.'

    release_text = release_text.strip()

    lines = [prev_line, '']
    if cleaned_urgent:
        lines.extend([f'{URGENT_LINE_PREFIX}{cleaned_urgent}', ''])
    if layout_transition:
        lines.extend([f'> **{LAYOUT_TRANSITION_NOTICE}**', ''])
    lines.extend([clean_headline, ''])
    lines.extend([release_text] if release_text else _automatic_release_sections(ordered_prs))

    lines.extend(['', '## Pull requests', ''])
    if ordered_prs:
        for pr in ordered_prs:
            number = pr['number']
            title = _collected_text(_pr_title(pr))
            user = pr.get('user')
            author = str(user.get('login') if isinstance(user, dict) else pr.get('author') or 'unknown').strip()
            lines.append(f'- {title} by @{author} in #{number}')
    else:
        lines.append('- Initial release commit (no pull requests in range).')

    return '\n'.join(lines) + '\n'


def _default_site_url(repo: str) -> str:
    owner, sep, name = (repo or '').strip().partition('/')
    if not sep or not REPO_PART_RE.fullmatch(owner) or not REPO_PART_RE.fullmatch(name):
        return ''
    if name.lower() == f'{owner.lower()}.github.io':
        return f'https://{owner}.github.io/'
    return f'https://{owner}.github.io/{name}/'


def _fetch_published_site(url: str) -> str:
    if not url.startswith('https://'):
        raise ValueError('site URL must use https')
    req = urllib.request.Request(
        url,
        headers={'User-Agent': 'os-build-release', 'Accept': 'text/html'},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = resp.read(SITE_FETCH_MAX_BYTES + 1)
    if len(data) > SITE_FETCH_MAX_BYTES:
        raise ValueError('published site response too large')
    return data.decode('utf-8', 'replace')


def extract_published_site_commit(html: str) -> tuple[str | None, str]:
    commits = set(SITE_FOOTER_COMMIT_RE.findall(html or ''))
    if not commits:
        return None, 'published commit footer not found'
    if len(commits) > 1:
        return None, 'published commit footers disagree'
    return next(iter(commits)), ''


def _site_pages_from_sources(raw: str) -> dict[str, set[str]] | None:
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    pages: dict[str, set[str]] = {}
    for page in SITE_PAGES:
        facts = data.get(page)
        if not isinstance(facts, dict) or not facts:
            return None
        paths: set[str] = set()
        for fact_paths in facts.values():
            if not isinstance(fact_paths, list) or not fact_paths:
                return None
            for item in fact_paths:
                if not isinstance(item, str) or not item.strip():
                    return None
                paths.add(item.strip().removeprefix('./'))
        pages[page] = paths
    return pages


def site_pages_reminder(
    *,
    repo: str,
    commit: str,
    git_dir: pathlib.Path | None = None,
    site_url: str = '',
    fetch_site: Callable[[str], str] | None = None,
    read_sources: Callable[[str], str | None] | None = None,
    changed_files_fn: Callable[[str, str], list[str] | None] | None = None,
) -> str:
    """Return one nonblocking line naming docs pages affected since the published commit."""
    def _all_six(reason: str) -> str:
        clean = ' '.join(str(reason).split())[:160] or 'unavailable'
        return f"site: check {', '.join(SITE_PAGES)} ({clean})"

    try:
        if not SHA40_RE.fullmatch(commit or ''):
            return _all_six('invalid release commit')

        url = site_url.strip() or _default_site_url(repo)
        if not url:
            return _all_six('could not derive site URL')

        fetch = fetch_site or _fetch_published_site
        try:
            html = fetch(url)
        except urllib.error.HTTPError as exc:
            return _all_six(f'published site unavailable: HTTP {exc.code}')
        except Exception as exc:
            return _all_six(f'published site unavailable: {exc}')

        published_commit, footer_err = extract_published_site_commit(html)
        if not published_commit:
            return _all_six(footer_err)

        repo_dir = git_dir if git_dir is not None else pathlib.Path('.')
        if read_sources is None:
            src_proc = _git(repo_dir, 'show', f'{commit}:site/sources.json')
            raw_sources = src_proc.stdout if src_proc.returncode == 0 else None
        else:
            raw_sources = read_sources(commit)
        if not isinstance(raw_sources, str):
            return _all_six('site/sources.json unavailable')

        page_paths = _site_pages_from_sources(raw_sources)
        if page_paths is None:
            return _all_six('site/sources.json invalid')

        if published_commit == commit:
            return 'site: nothing to check'

        if changed_files_fn is None:
            exists = _git(repo_dir, 'cat-file', '-e', f'{published_commit}^{{commit}}')
            if exists.returncode != 0:
                return _all_six('published commit not in repository')
            diff_proc = _git(repo_dir, 'diff', '--no-renames', '--name-only', '-z', published_commit, commit)
            changed = [p for p in diff_proc.stdout.split('\0') if p] if diff_proc.returncode == 0 else None
        else:
            changed = changed_files_fn(published_commit, commit)
        if not isinstance(changed, list):
            return _all_six('could not diff published commit')

        changed_set = {p.strip().removeprefix('./') for p in changed if isinstance(p, str) and p.strip()}
        affected = [page for page in SITE_PAGES if page_paths[page] & changed_set]
        if not affected:
            return 'site: nothing to check'
        return f"site: check {', '.join(affected)}"
    except Exception as exc:
        return _all_six(f'{type(exc).__name__}: {exc}')


def _write_github_output(path: pathlib.Path, values: dict[str, str]) -> None:
    with path.open('a', encoding='utf-8') as handle:
        for key, value in values.items():
            if '\n' in str(value) or '\r' in str(value):
                raise ReleaseError(f'GitHub output value for {key!r} must be single-line.')
            handle.write(f'{key}={value}\n')


def _append_summary(path_text: str, markdown: str) -> None:
    if not path_text:
        return
    path = pathlib.Path(path_text)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as handle:
        handle.write(markdown.rstrip() + '\n\n')


def _read_existing_tags(git_dir: pathlib.Path) -> dict[str, str]:
    tag_proc = _git(
        git_dir,
        'for-each-ref',
        '--format=%(refname:short)%09%(*objecttype)%09%(*objectname)%09%(objecttype)%09%(objectname)',
        'refs/tags',
    )
    if tag_proc.returncode != 0:
        raise ReleaseError(f'git for-each-ref failed: {tag_proc.stderr.strip()}')
    existing_tags: dict[str, str] = {}
    for line in tag_proc.stdout.splitlines():
        parts = line.split('\t')
        if len(parts) != 5:
            continue
        tag_name, peeled_type, peeled_sha, obj_type, obj_sha = parts
        if peeled_type == 'commit' and SHA40_RE.fullmatch(peeled_sha):
            existing_tags[tag_name] = peeled_sha
        elif obj_type == 'commit' and SHA40_RE.fullmatch(obj_sha):
            existing_tags[tag_name] = obj_sha
    return existing_tags


def _cmd_select_commit(args: argparse.Namespace) -> int:
    if args.require_main_ref and os.environ.get('GITHUB_REF') != 'refs/heads/main':
        raise ReleaseError(
            f"Cut release must run from refs/heads/main (got {os.environ.get('GITHUB_REF')!r})."
        )
    git_dir = pathlib.Path(args.git_dir)
    rev_list = _git(git_dir, 'rev-list', '--first-parent', '-n', str(args.limit), 'HEAD')
    if rev_list.returncode != 0:
        raise ReleaseError(f'git rev-list failed: {rev_list.stderr.strip()}')
    main_commits = [line.strip() for line in rev_list.stdout.splitlines() if line.strip()]
    existing_tags = _read_existing_tags(git_dir)
    releases = _gh_paginated_list(f'repos/{args.repo}/releases?per_page=100', strict_items=True)

    def fetch_runs() -> list[dict]:
        return _gh_paginated_list(
            f'repos/{args.repo}/actions/workflows/{args.workflow}/runs?branch={args.branch}&per_page=100',
            key='workflow_runs',
            max_pages=3,
        )

    def jobs_for_run(run_id: int) -> list[dict]:
        return _gh_paginated_list(
            f'repos/{args.repo}/actions/runs/{run_id}/jobs?per_page=100',
            key='jobs',
        )

    def is_ancestor(older: str, newer: str) -> bool:
        proc = _git(git_dir, 'merge-base', '--is-ancestor', older, newer)
        if proc.returncode not in (0, 1):
            raise ReleaseError(f'git merge-base failed comparing {older} and {newer}.')
        return proc.returncode == 0

    def tree_for_commit(sha: str) -> str:
        proc = _git(git_dir, 'rev-parse', '--verify', f'{sha}^{{tree}}')
        if proc.returncode != 0:
            raise ReleaseError(f'git rev-parse tree failed for {sha}.')
        return proc.stdout.strip()

    def live_main_sha() -> str:
        status, data = _gh_api_request(f'repos/{args.repo}/git/ref/heads/{args.branch}', method='GET')
        if status != 200 or not isinstance(data, dict):
            raise ReleaseError(
                f'Could not read live {args.branch} branch head from GitHub (HTTP {status}); nothing published.'
            )
        obj = data.get('object') if isinstance(data.get('object'), dict) else {}
        sha = str(obj.get('sha') or '')
        if not SHA40_RE.fullmatch(sha):
            raise ReleaseError(
                f'GitHub returned an unreadable {args.branch} branch head; nothing published.'
            )
        return sha

    def is_commit_on_main(older: str, newer: str) -> bool:
        if older == newer:
            return True
        status, data = _gh_api_request(f'repos/{args.repo}/compare/{older}...{newer}', method='GET')
        if status != 200 or not isinstance(data, dict):
            raise ReleaseError(
                f'Could not verify whether {older[:12]} is still on {args.branch} via GitHub (HTTP {status}); '
                'nothing published.'
            )
        compare_status = data.get('status')
        if compare_status not in ('ahead', 'identical', 'behind', 'diverged'):
            raise ReleaseError(
                f'GitHub returned an unreadable compare status for {older[:12]} on {args.branch}; '
                'nothing published.'
            )
        return compare_status in ('ahead', 'identical')

    if args.target_sha:
        try:
            event_name = os.environ.get('GITHUB_EVENT_NAME', '')
            urgent_reason = args.urgent_reason if args.urgent_reason is not None else os.environ.get('OS_URGENT_REASON', '')
            result = resolve_cut_commit(
                target_sha=args.target_sha,
                main_commits=main_commits,
                fetch_runs=fetch_runs,
                jobs_for_run=jobs_for_run,
                existing_tags=existing_tags,
                existing_releases=releases,
                is_ancestor=is_ancestor,
                tree_for_commit=tree_for_commit,
                live_main_sha=live_main_sha,
                is_commit_on_main=is_commit_on_main,
                branch=args.branch,
                first_number=args.first_number,
                dry_run=args.dry_run,
                allow_noop=args.allow_noop,
                wait_seconds=args.wait_seconds,
                poll_interval=args.poll_interval,
                event_name=event_name,
                urgent_reason=urgent_reason,
            )
        except ReleaseError as exc:
            _append_summary(args.summary_out, f'### Cut stopped\n\n{exc}')
            raise
    else:
        runs = _gh_paginated_list(
            f'repos/{args.repo}/actions/workflows/{args.workflow}/runs?branch={args.branch}&status=completed&per_page=100',
            key='workflow_runs',
            max_pages=3,
        )
        result = {
            'outcome': 'cut',
            'nothing_new': 'false',
            'reason': '',
            **select_green_commit(
                main_commits=main_commits,
                runs=runs,
                jobs_for_run=jobs_for_run,
                existing_tags=existing_tags,
                existing_releases=releases,
                is_ancestor=is_ancestor,
                tree_for_commit=tree_for_commit,
                branch=args.branch,
                first_number=args.first_number,
            ),
        }

    if result['outcome'] != 'cut':
        result['installer_files_changed'] = 'false'
        result['recovery_install_required'] = 'false'
        result['recovery_install_reason'] = result['outcome']
        _append_summary(args.summary_out, f"### Cut skipped ({result['outcome']})\n\n{result['reason']}")
        if args.github_output:
            _write_github_output(pathlib.Path(args.github_output), {k: str(v) for k, v in result.items()})
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            print(result['reason'])
        return 0

    def changed_files(_prev_tag: str, sha: str) -> list[str] | None:
        base_sha = result.get('prev_sha') or ''
        if not SHA40_RE.fullmatch(base_sha):
            return None
        proc = _git(git_dir, 'diff', '--no-renames', '--name-only', '-z', base_sha, sha)
        if proc.returncode != 0:
            return None
        return [p for p in proc.stdout.split('\0') if p]

    installer_check = detect_installer_changes(
        prev_tag=result['prev_tag'],
        selected_sha=result['sha'],
        changed_files_fn=changed_files,
    )
    result['installer_files_changed'] = 'true' if installer_check['installer_files_changed'] else 'false'
    result['recovery_install_required'] = 'true' if installer_check['recovery_install_required'] else 'false'
    result['recovery_install_reason'] = installer_check['recovery_install_reason']

    if args.github_output:
        _write_github_output(pathlib.Path(args.github_output), {k: str(v) for k, v in result.items()})
    if args.json:
        print(json.dumps({**result, 'matched_installer_files': installer_check['matched_files']}, indent=2, sort_keys=True))
    else:
        print(
            f"Selected {result['tag']} at {result['sha']} (run {result['run_id']}, "
            f"recovery_install_required={result['recovery_install_required']}: {result['recovery_install_reason']})"
        )
    return 0


def _cmd_cut_preview(args: argparse.Namespace) -> int:
    git_dir = pathlib.Path(args.git_dir)
    head_proc = _git(git_dir, 'rev-parse', '--verify', 'HEAD^{commit}')
    if head_proc.returncode != 0 or not SHA40_RE.fullmatch(head_proc.stdout.strip()):
        raise ReleaseError('Could not resolve HEAD commit for cut-preview.')
    main_head = head_proc.stdout.strip()
    branch_proc = _git(git_dir, 'rev-parse', '--abbrev-ref', 'HEAD')
    checkout_branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 and branch_proc.stdout.strip() else 'HEAD'
    if checkout_branch == 'HEAD' and os.environ.get('GITHUB_REF') == f'refs/heads/{args.branch}':
        checkout_branch = args.branch
    existing_tags = _read_existing_tags(git_dir)
    release_baseline_unavailable = False
    latest_tag, latest_sha = '', ''
    try:
        releases = _gh_paginated_list(f'repos/{args.repo}/releases?per_page=100')
        latest_tag, _, latest_sha = _latest_complete_release(existing_tags, releases)
    except ReleaseError:
        release_baseline_unavailable = True
    merged_commits: list[tuple[str, str]] | None = None
    if not release_baseline_unavailable:
        rev_range = f'{latest_sha}..{main_head}' if latest_sha else main_head
        log_proc = _git(git_dir, 'log', '--first-parent', '--format=%H%x09%s', '-n', str(args.limit), rev_range)
        if log_proc.returncode != 0:
            raise ReleaseError(f'git log failed for {rev_range}: {log_proc.stderr.strip()}')
        merged_commits = []
        for line in log_proc.stdout.splitlines():
            if '\t' in line:
                sha, subject = line.split('\t', 1)
                merged_commits.append((sha.strip(), subject.strip()))

    main_status = 'unknown'
    main_run_url = ''
    try:
        runs = _gh_paginated_list(
            f'repos/{args.repo}/actions/workflows/{args.workflow}/runs?branch={args.branch}&per_page=20',
            key='workflow_runs',
            max_pages=1,
        )
        matching = [
            r for r in runs
            if isinstance(r, dict)
            and r.get('head_sha') == main_head
            and r.get('head_branch') == args.branch
            and r.get('event') in MAIN_WORKFLOW_EVENTS
        ]
        if matching:
            newest = matching[0]
            main_status = str(newest.get('conclusion') or newest.get('status') or 'unknown')
            main_run_url = str(newest.get('html_url') or '')
        else:
            main_status = 'no run yet'
    except ReleaseError:
        main_status = 'unavailable'

    open_prs: list[dict] | None = None
    try:
        open_prs = _gh_paginated_list(f'repos/{args.repo}/pulls?state=open&per_page=100', max_pages=2)
    except ReleaseError:
        open_prs = None

    text = build_cut_preview(
        repo=args.repo,
        branch=args.branch,
        latest_tag=latest_tag,
        latest_sha=latest_sha,
        main_head=main_head,
        main_status=main_status,
        main_run_url=main_run_url,
        merged_commits=merged_commits,
        open_prs=open_prs,
        checkout_branch=checkout_branch,
        release_baseline_unavailable=release_baseline_unavailable,
    )
    _append_summary(args.summary_out, text)
    sys.stdout.write(text)
    return 0


def _cmd_check_publish_gate(args: argparse.Namespace) -> int:
    verdict = check_publish_gate(
        resolve_result=args.resolve_result,
        build_result=args.build_result,
        update_result=args.update_result,
        recovery_result=args.recovery_result,
        prev_tag=args.prev_tag,
        installer_files_changed=args.installer_files_changed,
        recovery_install_required=args.recovery_install_required,
        layout_transition=args.layout_transition,
    )
    print(json.dumps(verdict, sort_keys=True))
    return 0


def _cmd_build_archive(args: argparse.Namespace) -> int:
    result = build_archive(
        pathlib.Path(args.git_dir),
        args.commit,
        args.version,
        pathlib.Path(args.out),
        run_verifier=not args.no_verify,
        urgent=args.urgent,
    )
    if args.github_output:
        _write_github_output(pathlib.Path(args.github_output), {
            'archive': result['archive'],
            'name': result['name'],
            'sha256': result['sha256'],
            'size': str(result['size']),
        })
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"Built {result['name']} ({result['size']} bytes, sha256={result['sha256']})")
    return 0


def _cmd_verify_archive(args: argparse.Namespace) -> int:
    expected_urgent: bool | None = None
    if args.expected_urgent == 'true':
        expected_urgent = True
    elif args.expected_urgent == 'false':
        expected_urgent = False
    result = verify_archive(
        pathlib.Path(args.archive),
        expected_version=args.expected_version or None,
        expected_commit=args.expected_commit or None,
        expected_urgent=expected_urgent,
        run_verifier=not args.no_verify,
    )
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"PASS archive {result['version']} ({result['commit']}, sha256={result['sha256']})")
    return 0


def _cmd_run_trial(args: argparse.Namespace) -> int:
    result = run_trial(
        pathlib.Path(args.archive),
        version=args.version,
        commit=args.commit,
        prev_archive=pathlib.Path(args.prev_archive) if args.prev_archive else None,
        prev_version=args.prev_version or None,
        image=args.image,
    )
    is_transition = bool(result.get('layout_transition'))
    if args.github_output:
        _write_github_output(
            pathlib.Path(args.github_output),
            {'layout_transition': 'true' if is_transition else 'false'},
        )
    if args.summary_out and is_transition:
        summary_path = pathlib.Path(args.summary_out)
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_block = (
            '## Layout transition release\n\n'
            f'> **{LAYOUT_TRANSITION_NOTICE}**\n\n'
            f"- Previous release `v{result['prev_version']}` refused ordinary update to "
            f"`v{result['target_version']}` (exit `{result['refusal']['exit_code']}`).\n"
            '- `/usr/local/lib/ce-dev`, `/etc/ce-dev`, settings, integrity (`PASS`), and container services '
            'remained identical byte for byte before and after the refused update.\n'
            '- The move itself is proved by the practice round with this exact published archive (`REHEARSAL.md`).\n'
        )
        with summary_path.open('a', encoding='utf-8') as handle:
            handle.write(summary_block)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def _cmd_publish_prerelease(args: argparse.Namespace) -> int:
    if args.require_main_ref and os.environ.get('GITHUB_REF') != 'refs/heads/main':
        raise ReleaseError(
            f"Publish requires refs/heads/main (got {os.environ.get('GITHUB_REF')!r})."
        )
    if args.layout_transition not in ('true', 'false', ''):
        raise ReleaseError(f'Invalid --layout-transition value {args.layout_transition!r}.')
    is_transition = args.layout_transition == 'true'
    if args.notes_file:
        notes_path = pathlib.Path(args.notes_file)
        if not notes_path.is_file():
            raise ReleaseError(f'Missing notes file {notes_path}.')
        if args.expected_notes_sha256:
            actual_notes_sha = _sha256_file(notes_path)
            if actual_notes_sha != args.expected_notes_sha256:
                raise ReleaseError(
                    f'Release notes digest mismatch: expected {args.expected_notes_sha256}, got {actual_notes_sha}.'
                )
        notes_text = notes_path.read_text(encoding='utf-8')
        if is_transition and LAYOUT_TRANSITION_NOTICE not in notes_text:
            raise ReleaseError(
                'Layout transition pre-release notes file is missing the required transition notice.'
            )
    elif args.notes:
        notes_text = args.notes
    else:
        raise ReleaseError('Either --notes or --notes-file is required.')
    event_name = os.environ.get('GITHUB_EVENT_NAME', '')
    urgent_reason = clean_urgent_reason(os.environ.get('OS_URGENT_REASON', ''))
    notes_urgent = extract_urgent_reason(notes_text, strict=True)
    if event_name == 'schedule' and (urgent_reason or notes_urgent):
        raise ReleaseError('Scheduled Cut cannot publish an urgent release.')
    if event_name == 'workflow_dispatch' and urgent_reason != notes_urgent:
        raise ReleaseError('Urgent reason does not match the rendered release notes.')
    enforce_daily_limit = event_name in ('schedule', 'workflow_dispatch') and not urgent_reason and not notes_urgent
    result = publish_prerelease(
        repo=args.repo,
        tag=args.tag,
        version=args.version,
        sha=args.sha,
        tarball_path=pathlib.Path(args.archive),
        expected_sha256=args.expected_sha256,
        notes=notes_text,
        layout_transition=is_transition,
        enforce_daily_limit=enforce_daily_limit,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def _cmd_promote_ship(args: argparse.Namespace) -> int:
    if args.require_main_ref and os.environ.get('GITHUB_REF') != 'refs/heads/main':
        raise ReleaseError(
            f"Ship promotion requires refs/heads/main (got {os.environ.get('GITHUB_REF')!r})."
        )
    notes_path = pathlib.Path(args.notes_file)
    if not notes_path.is_file():
        raise ReleaseError(f'Missing notes file {notes_path}.')
    actual_notes_sha = _sha256_file(notes_path)
    if actual_notes_sha != args.expected_notes_sha256:
        raise ReleaseError(
            f'Release notes digest mismatch: expected {args.expected_notes_sha256}, got {actual_notes_sha}.'
        )
    result = promote_ship_release(
        repo=args.repo,
        release_id=args.release_id,
        asset_id=args.asset_id,
        tag=args.tag,
        asset_name=args.asset,
        asset_sha256=args.asset_sha256,
        commit=args.commit,
        notes=notes_path.read_text(encoding='utf-8'),
        prev_tag=args.prev_tag,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def _cmd_select_ship(args: argparse.Namespace) -> int:
    if args.require_main_ref and os.environ.get('GITHUB_REF') != 'refs/heads/main':
        raise ReleaseError(
            f"Ship must run from refs/heads/main (got {os.environ.get('GITHUB_REF')!r})."
        )
    releases = _gh_paginated_list(f'repos/{args.repo}/releases?per_page=100')
    result = select_ship_release(releases, requested_tag=args.tag)
    git_dir = pathlib.Path(args.git_dir)
    rev = _git(git_dir, 'rev-parse', '--verify', f"refs/tags/{result['tag']}^{{commit}}")
    if rev.returncode != 0 or not SHA40_RE.fullmatch(rev.stdout.strip()):
        raise ReleaseError(f"Could not resolve commit for tag {result['tag']}.")
    commit = rev.stdout.strip()
    anc = _git(git_dir, 'merge-base', '--is-ancestor', commit, 'HEAD')
    if anc.returncode != 0:
        raise ReleaseError(f"Tag {result['tag']} ({commit}) is not on main.")
    result['commit'] = commit
    selected_rel = next((r for r in releases if isinstance(r, dict) and str(r.get('id')) == result['release_id']), None)
    if selected_rel is None:
        raise ReleaseError(f"Selected release {result['tag']} (ID {result['release_id']}) not found in release list.")
    existing_urgent = extract_urgent_reason(selected_rel.get('body'), strict=True)
    result['urgent_reason'] = clean_urgent_reason(existing_urgent) if existing_urgent else ''

    if args.github_output:
        _write_github_output(pathlib.Path(args.github_output), {k: str(v) for k, v in result.items()})
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"Selected pre-release {result['tag']} ({commit})")
    return 0


def _cmd_render_notes(args: argparse.Namespace) -> int:
    release_text = os.environ.get('OS_RELEASE_TEXT', '')
    urgent_reason = args.urgent_reason if args.urgent_reason is not None else os.environ.get('OS_URGENT_REASON', '')
    clean_urgent_reason(urgent_reason)
    # Judge what is published: the text without the blanks around it, the headline in one line.
    skipped = release_text[:len(release_text) - len(release_text.lstrip())]
    release_text = release_text.strip()
    if len(release_text) > 3000:
        raise ReleaseError('Release text must be at most 3000 characters.')
    clean_headline = ' '.join(args.headline.split())
    for name, text, offset in (('headline', clean_headline, 0),
                               ('release text', release_text, len(re.findall(r'\r\n|\r|\n', skipped)))):
        if found := unclosed_block(text):
            raise ReleaseError(f'The {name} opens {found[0].format(found[1] + offset)}.')
    if clean_headline.casefold().startswith('urgent:'):
        raise ReleaseError('Headline must not start with "Urgent:". Ship preserves the reason from the pre-release.')

    git_dir = pathlib.Path(args.git_dir)
    if args.prs_json:
        prs = json.loads(pathlib.Path(args.prs_json).read_text(encoding='utf-8'))
        commit = args.commit
    else:
        rev = _git(git_dir, 'rev-parse', '--verify', f'refs/tags/{args.tag}^{{commit}}')
        if rev.returncode == 0:
            commit = args.commit or rev.stdout.strip()
            end_ref = f'refs/tags/{args.tag}'
        elif args.commit:
            chk = _git(git_dir, 'rev-parse', '--verify', f'{args.commit}^{{commit}}')
            if chk.returncode != 0:
                raise ReleaseError(f'Commit {args.commit} not found locally.')
            commit = chk.stdout.strip()
            end_ref = commit
        else:
            raise ReleaseError(f'Tag {args.tag} not found locally.')
        prev_ref = args.prev_sha or (f'refs/tags/{args.prev_tag}' if args.prev_tag else '')
        rev_range = f'{prev_ref}..{end_ref}' if prev_ref else end_ref
        log_proc = _git(git_dir, 'rev-list', '--first-parent', rev_range)
        if log_proc.returncode != 0:
            raise ReleaseError(f'git rev-list failed for {rev_range}: {log_proc.stderr.strip()}')
        commits = [line.strip() for line in log_proc.stdout.splitlines() if line.strip()]
        prs_by_num: dict[int, dict] = {}
        for sha in commits:
            found = _gh_api_json(f'repos/{args.repo}/commits/{sha}/pulls')
            if isinstance(found, list):
                for pr in found:
                    if isinstance(pr, dict) and isinstance(pr.get('number'), int) and pr.get('merged_at'):
                        prs_by_num[pr['number']] = pr
        prs = [prs_by_num[n] for n in sorted(prs_by_num)]

    layout_transition = bool(args.layout_transition)
    if not layout_transition and not args.prs_json:
        layout_prev_ref = (
            args.trial_prev_sha
            or (f'refs/tags/{args.trial_prev_tag}' if args.trial_prev_tag else '')
            or prev_ref
        )
        if layout_prev_ref:
            layout_transition = _is_git_layout_transition(git_dir, layout_prev_ref, end_ref)

    notes = render_notes(
        repo=args.repo,
        tag=args.tag,
        commit=commit,
        prs=prs,
        prev_tag=args.prev_tag,
        headline=args.headline,
        release_text=release_text,
        layout_transition=layout_transition,
        urgent_reason=urgent_reason,
    )
    if left_out := left_out_prs(prs, automatic=not release_text):
        warning = ('Release notes: a text with an unclosed code block or HTML comment was left out for '
                   + ', '.join(f'#{number}' for number in left_out) + '.')
        print(warning, file=sys.stderr)
        if summary_path := os.environ.get('GITHUB_STEP_SUMMARY'):
            with open(summary_path, 'a', encoding='utf-8') as summary:
                summary.write(warning + '\n')
    if args.out:
        out_path = pathlib.Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(notes, encoding='utf-8')
        if args.github_output:
            _write_github_output(pathlib.Path(args.github_output), {
                'notes_sha256': _sha256_file(out_path),
            })
        print(site_pages_reminder(
            repo=args.repo,
            commit=commit,
            git_dir=git_dir,
            site_url=args.site_url,
        ))
    else:
        sys.stdout.write(notes)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest='command', required=True)

    p_sel = sub.add_parser('select-commit', help='Select newest main commit with a passing full run')
    p_sel.add_argument('--repo', default=os.environ.get('GITHUB_REPOSITORY', 'j3w1/os'))
    p_sel.add_argument('--workflow', default='main.yml')
    p_sel.add_argument('--branch', default='main')
    p_sel.add_argument('--git-dir', default='.')
    p_sel.add_argument('--first-number', type=int, default=FIRST_NUMBER)
    p_sel.add_argument('--limit', type=int, default=100)
    p_sel.add_argument('--require-main-ref', action='store_true')
    p_sel.add_argument('--target-sha', default='')
    p_sel.add_argument('--dry-run', action='store_true')
    p_sel.add_argument('--allow-noop', action='store_true')
    p_sel.add_argument('--wait-seconds', type=int, default=DEFAULT_WAIT_SECONDS)
    p_sel.add_argument('--poll-interval', type=int, default=DEFAULT_POLL_INTERVAL)
    p_sel.add_argument('--urgent-reason', default=None)
    p_sel.add_argument('--summary-out', default='')
    p_sel.add_argument('--github-output', default='')
    p_sel.add_argument('--json', action='store_true')
    p_sel.set_defaults(func=_cmd_select_commit)

    p_prev = sub.add_parser('cut-preview', help='List commits in the next Cut, open PRs, and planned time')
    p_prev.add_argument('--repo', default=os.environ.get('GITHUB_REPOSITORY', 'j3w1/os'))
    p_prev.add_argument('--workflow', default='main.yml')
    p_prev.add_argument('--branch', default='main')
    p_prev.add_argument('--git-dir', default='.')
    p_prev.add_argument('--limit', type=int, default=100)
    p_prev.add_argument('--summary-out', default='')
    p_prev.set_defaults(func=_cmd_cut_preview)

    p_build = sub.add_parser('build-archive', help='Build deterministic os-0.6.N.tar.gz from commit')
    p_build.add_argument('--commit', required=True)
    p_build.add_argument('--version', required=True)
    p_build.add_argument('--out', required=True)
    p_build.add_argument('--git-dir', default='.')
    p_build.add_argument('--urgent', action='store_true')
    p_build.add_argument('--no-verify', action='store_true')
    p_build.add_argument('--github-output', default='')
    p_build.add_argument('--json', action='store_true')
    p_build.set_defaults(func=_cmd_build_archive)

    p_ver = sub.add_parser('verify-archive', help='Verify a built os-0.6.N.tar.gz archive')
    p_ver.add_argument('--archive', required=True)
    p_ver.add_argument('--expected-version', default='')
    p_ver.add_argument('--expected-commit', default='')
    p_ver.add_argument('--expected-urgent', choices=('', 'true', 'false'), default='')
    p_ver.add_argument('--no-verify', action='store_true')
    p_ver.add_argument('--json', action='store_true')
    p_ver.set_defaults(func=_cmd_verify_archive)

    p_trial = sub.add_parser('run-trial', help='Run throwaway Arch Linux + systemd PID 1 trial')
    p_trial.add_argument('--archive', required=True)
    p_trial.add_argument('--version', required=True)
    p_trial.add_argument('--commit', required=True)
    p_trial.add_argument('--prev-archive', default='')
    p_trial.add_argument('--prev-version', default='')
    p_trial.add_argument('--image', default='archlinux:base')
    p_trial.add_argument('--github-output', default='')
    p_trial.add_argument('--summary-out', default='')
    p_trial.set_defaults(func=_cmd_run_trial)

    p_gate = sub.add_parser('check-publish-gate', help='Verify container trial results before publishing')
    p_gate.add_argument('--resolve-result', required=True)
    p_gate.add_argument('--build-result', required=True)
    p_gate.add_argument('--update-result', required=True)
    p_gate.add_argument('--recovery-result', required=True)
    p_gate.add_argument('--prev-tag', default='')
    p_gate.add_argument('--installer-files-changed', default='')
    p_gate.add_argument('--recovery-install-required', default='')
    p_gate.add_argument('--layout-transition', default='false')
    p_gate.set_defaults(func=_cmd_check_publish_gate)

    p_pub = sub.add_parser('publish-prerelease', help='Reserve tag, upload draft, verify, and publish pre-release')
    p_pub.add_argument('--repo', default=os.environ.get('GITHUB_REPOSITORY', 'j3w1/os'))
    p_pub.add_argument('--tag', required=True)
    p_pub.add_argument('--version', required=True)
    p_pub.add_argument('--sha', required=True)
    p_pub.add_argument('--archive', required=True)
    p_pub.add_argument('--expected-sha256', required=True)
    p_pub.add_argument('--notes', default='')
    p_pub.add_argument('--notes-file', default='')
    p_pub.add_argument('--expected-notes-sha256', default='')
    p_pub.add_argument('--layout-transition', default='false')
    p_pub.add_argument('--require-main-ref', action='store_true')
    p_pub.set_defaults(func=_cmd_publish_prerelease)

    p_prom = sub.add_parser('promote-ship', help='Re-verify exact pre-release and promote to Latest by ID')
    p_prom.add_argument('--repo', default=os.environ.get('GITHUB_REPOSITORY', 'j3w1/os'))
    p_prom.add_argument('--release-id', type=int, required=True)
    p_prom.add_argument('--asset-id', type=int, required=True)
    p_prom.add_argument('--tag', required=True)
    p_prom.add_argument('--asset', required=True)
    p_prom.add_argument('--asset-sha256', required=True)
    p_prom.add_argument('--commit', required=True)
    p_prom.add_argument('--prev-tag', default='')
    p_prom.add_argument('--notes-file', required=True)
    p_prom.add_argument('--expected-notes-sha256', required=True)
    p_prom.add_argument('--require-main-ref', action='store_true')
    p_prom.set_defaults(func=_cmd_promote_ship)

    p_ship = sub.add_parser('select-ship', help='Validate and select open pre-release to ship')
    p_ship.add_argument('--repo', default=os.environ.get('GITHUB_REPOSITORY', 'j3w1/os'))
    p_ship.add_argument('--tag', default='')
    p_ship.add_argument('--git-dir', default='.')
    p_ship.add_argument('--require-main-ref', action='store_true')
    p_ship.add_argument('--github-output', default='')
    p_ship.add_argument('--json', action='store_true')
    p_ship.set_defaults(func=_cmd_select_ship)

    p_notes = sub.add_parser('render-notes', help='Render release notes in the agreed order')
    p_notes.add_argument('--repo', default=os.environ.get('GITHUB_REPOSITORY', 'j3w1/os'))
    p_notes.add_argument('--tag', required=True)
    p_notes.add_argument('--prev-tag', default='')
    p_notes.add_argument('--prev-sha', default='')
    p_notes.add_argument('--trial-prev-tag', default='')
    p_notes.add_argument('--trial-prev-sha', default='')
    p_notes.add_argument('--commit', default='')
    p_notes.add_argument('--headline', default='')
    p_notes.add_argument('--urgent-reason', default=None)
    p_notes.add_argument('--git-dir', default='.')
    p_notes.add_argument('--prs-json', default='')
    p_notes.add_argument('--out', default='')
    p_notes.add_argument('--github-output', default='')
    p_notes.add_argument('--site-url', default='')
    p_notes.add_argument('--layout-transition', action='store_true')
    p_notes.set_defaults(func=_cmd_render_notes)

    p_pod_ci = sub.add_parser('check-pod-ci', help='Verify unconditional full Pod checks wiring in Main and PR workflows')
    p_pod_ci.add_argument('--repo', default='')
    p_pod_ci.set_defaults(func=_cmd_check_pod_ci)

    return ap


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ReleaseError as exc:
        print(f'FAIL release: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
