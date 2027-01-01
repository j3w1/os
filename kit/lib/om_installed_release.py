"""What is installed: the read-only facts Watch and the coordinator restart
share. Every read fails closed as `SweepRefused`; nothing here deletes or writes."""
from __future__ import annotations

import dataclasses
import os
import pathlib
import pwd
import re
import subprocess
from typing import Any, Callable

import om_core as c
import om_pod_reads as pod_reads

DEFAULT_PROJECT = 'os'
VERSION_RE = re.compile(r'^[0-9]+\.[0-9]+\.[0-9]+$')
SHA40_RE = re.compile(r'^[0-9a-f]{40}$')
ISSUE_REF_IN_TEXT_RE = re.compile(r'(?<![A-Za-z0-9_./-])#([1-9][0-9]{0,8})\b')
QUALIFIED_ISSUE_REF_RE = re.compile(r'\b([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]{0,8})\b')


class SweepRefused(Exception):
    """Fail-closed refusal when preconditions do not hold or inspection is incomplete."""

    def __init__(self, code: str, message: str, detail: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}


@dataclasses.dataclass
class SweepEnv:
    """Injectable runtime boundary for git, pod, orca and the release records."""
    repo_slug: str = f'{c.OWNER}/{DEFAULT_PROJECT}'
    release_status_file: pathlib.Path | None = None
    release_completion_file: pathlib.Path | None = None
    run_cmd: Callable[..., tuple[int, Any, Any]] | None = None

    def exec(self, args: list[str], *, cwd: pathlib.Path | None = None,
             env: dict[str, str] | None = None, timeout: int = 60,
             input_bytes: bytes | None = None, binary: bool = False,
             start_new_session: bool = False) -> tuple[int, Any, Any]:
        if self.run_cmd is not None:
            kwargs: dict[str, Any] = {'cwd': cwd, 'env': env, 'timeout': timeout}
            if input_bytes is not None:
                kwargs['input_bytes'] = input_bytes
            if binary:
                kwargs['binary'] = binary
            if start_new_session:
                kwargs['start_new_session'] = True
            return self.run_cmd(args, **kwargs)
        try:
            proc = subprocess.run(
                args,
                cwd=str(cwd) if cwd is not None else None,
                env=env,
                input=input_bytes if binary else (input_bytes.decode('utf-8') if input_bytes is not None else None),
                stdin=None if input_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=not binary,
                timeout=timeout,
                start_new_session=start_new_session,
                check=False,
            )
            return proc.returncode, proc.stdout, proc.stderr
        except (OSError, subprocess.TimeoutExpired) as exc:
            err = f'{type(exc).__name__}: {exc}'
            return (127, b'', err.encode('utf-8')) if binary else (127, '', err)


def _expected_owner_uid(owner_uid: int | None = None) -> int:
    if owner_uid is not None:
        return owner_uid
    if os.geteuid() == 0:
        try:
            return pwd.getpwnam(c.OWNER).pw_uid
        except KeyError:
            return 0
    return os.geteuid()


def _parse_json_strict(raw: str | bytes) -> Any:
    return pod_reads.loads(raw, parse_int=pod_reads._bounded_int)


def read_installed_release(path: pathlib.Path) -> dict:
    """Read and validate `/usr/local/lib/om/release.json`."""
    try:
        raw = path.read_text(encoding='utf-8')
        data = _parse_json_strict(raw)
    except (OSError, ValueError, RecursionError) as exc:
        raise SweepRefused('release_unreadable', f'Installed release file {path} is unreadable: {exc}') from None
    if not isinstance(data, dict):
        raise SweepRefused('release_malformed', f'Installed release file {path} is not a JSON object.')
    version = data.get('version')
    commit = data.get('source_commit')
    if (not isinstance(version, str) or not VERSION_RE.fullmatch(version)
            or not isinstance(commit, str) or not SHA40_RE.fullmatch(commit)):
        raise SweepRefused('release_malformed',
                           f'Installed release file {path} is missing a valid version or 40-hex source_commit.')
    source_tree = data.get('source_tree')
    if source_tree is not None and (not isinstance(source_tree, str) or not SHA40_RE.fullmatch(source_tree)):
        raise SweepRefused('release_malformed',
                           f'Installed release file {path} has an invalid source_tree.')
    return {'version': version, 'source_commit': commit, 'source_tree': source_tree}


def _completed_dev_tx(env: SweepEnv, installed: dict) -> dict | None:
    from om_release import RECORD, read_release_receipt

    record = read_release_receipt(env.release_status_file or RECORD,
                                  expected_uid=0 if env.release_status_file is None else os.getuid(),
                                  limit=1024 * 1024)
    if (isinstance(record, dict) and record.get('schema_version') == 1
            and record.get('role') == 'dev' and record.get('status') == 'complete'
            and record.get('to_version') == installed['version']
            and record.get('source_commit') == installed['source_commit']
            and record.get('config_reconciled') is True and record.get('pending_activation_unknown') is False
            and bool(record.get('completed_at'))):
        return record
    return None


def release_verdict_state(env: SweepEnv, installed: dict) -> str:
    """Three-way verdict marker state: 'ready', 'pending' (exchanged, awaiting verdict), or 'missing'."""
    from om_release import read_sweep_ready

    record = _completed_dev_tx(env, installed)
    if record is None:
        return 'missing'
    marker = read_sweep_ready(env.release_completion_file,
                              expected_uid=0 if env.release_completion_file is None else os.getuid())
    if marker is not None and all(marker.get(name) == installed[name] for name in ('version', 'source_commit')):
        return 'ready'
    return 'pending'


def completed_dev_release(env: SweepEnv, installed: dict) -> dict | None:
    """Require the protected completion marker and the exact completed dev transaction."""
    if release_verdict_state(env, installed) != 'ready':
        return None
    return _completed_dev_tx(env, installed)


def _validate_local_orca_list(result: dict, list_key: str, label: str) -> list[dict]:
    rows = result.get(list_key)
    scope = result.get('hostScope')
    complete = (
        isinstance(rows, list)
        and result.get('truncated') is False
        and isinstance(scope, dict)
        and isinstance(scope.get('hostIds'), list) and 'local' in scope['hostIds']
        and isinstance(scope.get('omittedHostIds'), list) and 'local' not in scope['omittedHostIds']
    )
    if 'totalCount' in result:
        complete = complete and type(result.get('totalCount')) is int and result['totalCount'] == len(rows)
    if not complete or any(not isinstance(row, dict) for row in (rows or ())):
        raise SweepRefused('orca_incomplete',
                           f'Orca {label} list is incomplete or truncated; refusing sweep.',
                           {'label': label, 'truncated': result.get('truncated')})
    return rows


def release_issue_references(repo_slug: str, version: str, changelog: str, message: str) -> set[int]:
    sections = re.split(r'^## ', changelog, flags=re.MULTILINE)
    matching = [section for section in sections[1:]
                if re.match(re.escape(version) + r'(?![\d.])(?:\s|$)', section)]
    combined = message + ('\n' + matching[0] if len(matching) == 1 else '')
    qualified = {int(num) for repo, num in QUALIFIED_ISSUE_REF_RE.findall(combined)
                 if repo.lower() == repo_slug.lower()}
    bare = ISSUE_REF_IN_TEXT_RE.findall(QUALIFIED_ISSUE_REF_RE.sub('', combined))
    return qualified | set(map(int, bare))
