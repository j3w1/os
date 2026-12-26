"""Compare committed paths in registered os task worktrees."""

from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
import subprocess


PROJECT = 'os'
ISSUE = re.compile(r'[1-9][0-9]{0,6}')
TASK_ISSUE = re.compile(r'(?:^|-)([1-9][0-9]{0,6})$')


@dataclass(frozen=True)
class TaskPaths:
    task: str
    issue: int | None
    paths: frozenset[str]
    head: str = ''

    @property
    def label(self):
        return f'#{self.issue} ({self.task})' if self.issue else self.task


def task_issue(task):
    match = TASK_ISSUE.search(task)
    return int(match[1]) if match else None


def declared_paths(body):
    """Read the optional comma-separated literal paths on a Touches line."""
    if not isinstance(body, str):
        return frozenset()
    declarations = [line.removeprefix('Touches:').strip() for line in body.splitlines()
                    if line.startswith('Touches:')]
    if not any(declarations):
        return frozenset()
    paths = [part.strip().removeprefix('`').removesuffix('`')
             for declaration in declarations for part in declaration.split(',')]
    if len(declarations) != 1 or any(
        not path or path == '.' or PurePosixPath(path).is_absolute()
        or PurePosixPath(path).as_posix() != path or '..' in PurePosixPath(path).parts
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
        for path in paths
    ):
        raise ValueError('Touches must list comma-separated literal repository-relative file paths.')
    return frozenset(paths)


def _git(repo, *args):
    env = {name: value for name, value in os.environ.items() if not name.startswith('GIT_')}
    env['GIT_OPTIONAL_LOCKS'] = '0'
    env['GIT_NO_LAZY_FETCH'] = '1'
    try:
        result = subprocess.run(
            ['/usr/bin/git', '--no-replace-objects', '-C', str(repo), *args],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=False,
        )
        if result.returncode == 0:
            return os.fsdecode(result.stdout)
    except (OSError, subprocess.SubprocessError):
        pass
    raise ValueError('Git could not verify paths for the overlap check.')


def changed_paths(git, repo, base, head):
    raw = git(repo, 'diff', '--no-renames', '--name-only', '-z', f'{base}...{head}', '--')
    return frozenset(filter(None, raw.split('\0')))


def open_task_paths(repo, parent, *, issue_bodies=None, git=_git):
    """Pin main and each registered worktree's HEAD from one Git listing."""
    main = git(repo, 'rev-parse', '--verify', 'refs/remotes/origin/main^{commit}').strip()
    raw = git(repo, 'worktree', 'list', '--porcelain', '-z')
    tasks = []
    by_head = {main: frozenset()}
    for row in raw.split('\0\0'):
        fields = dict(field.partition(' ')[::2] for field in row.split('\0') if field)
        path = Path(fields.get('worktree', ''))
        if (path.parent != parent or path.name == 'lead'
                or 'prunable' in fields or not fields.get('branch', '').startswith('refs/heads/')):
            continue
        head = fields.get('HEAD', '')
        if not re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', head):
            raise ValueError(f'Git did not identify the head of task {path.name}.')
        if head not in by_head:
            by_head[head] = changed_paths(git, repo, main, head)
        issue = task_issue(path.name)
        paths = by_head[head] or declared_paths((issue_bodies or {}).get(issue))
        if paths:
            tasks.append(TaskPaths(path.name, issue, paths, head))
    return sorted(tasks, key=lambda item: item.task)


def start_conflict(paths, tasks, *, sequenced_after=None):
    for task in tasks:
        shared = paths & task.paths
        if shared and (sequenced_after is None or task.issue != sequenced_after):
            return f"overlaps {task.label} on {min(shared)!r}"
    return None


def branch_conflicts(tasks):
    for index, left in enumerate(tasks):
        for right in tasks[index + 1:]:
            shared = left.paths & right.paths
            if shared:
                yield left, right, min(shared)


def overlap_report(repo, parent, repository):
    from ce_admin_store import digest

    report = []
    bases = {}
    for left, right, path in branch_conflicts(open_task_paths(repo, parent)):
        heads = tuple(sorted((left.head, right.head)))
        if heads not in bases:
            bases[heads] = _git(repo, 'merge-base', *heads).strip()
        if bases[heads] not in heads:
            report.append({'repository': repository,
                           'objective': 'overlap-' + digest([left.task, right.task])[7:39],
                           'reasons': ['overlap'],
                           'detail': f"{left.label} and {right.label} both change {path!r}"[:320]})
            if len(report) == 128:
                break
    return report


def dependency_blocker(issue):
    """A closed GitHub blocker is enough to start from main; open, incomplete or unreadable blockers refuse."""
    import ce_priority

    dependencies = issue.get('blockedBy')
    if dependencies is None:
        return None
    if not isinstance(dependencies, dict):
        return 'issue dependencies unavailable'
    nodes = dependencies.get('nodes')
    if not isinstance(nodes, list) or dependencies.get('totalCount') != len(nodes):
        return 'issue dependencies unavailable'
    for node in nodes:
        if (not isinstance(node, dict) or type(node.get('number')) is not int
                or not isinstance(node.get('state'), str)
                or node['state'].upper() not in ('OPEN', 'CLOSED')):
            return 'issue dependencies unavailable'
    return ce_priority.blocker(issue)


def reviewed_dependency(number, *, env=None):
    raise ValueError(f'Wait for the merge of dependency #{number} before starting work.')
