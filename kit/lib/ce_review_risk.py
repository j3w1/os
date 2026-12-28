"""Check a committed candidate against the installed review-cap risk paths.

With --pod it is the project's review_risk command: it answers which review Pod's gate demands. Pod runs the copy
of the target base, and both path lists come from there too, so a change never judges itself:
    python3 -I -c "$(git --no-replace-objects cat-file blob "$POD_BASE:kit/lib/ce_review_risk.py")" --pod
"""

import argparse
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
import subprocess
import sys


FAST_CHECK_PYTHON = '/usr/bin/python3'
FAST_CHECKER = '/usr/local/lib/ce-dev/lib/ce_review_risk.py'
# Read from Git and run with -c, this program has no file of its own.
POLICY = Path(globals().get('__file__', FAST_CHECKER)).resolve().parents[1] / 'docs/agents/ROLES.md'
DEEP_PATHS = '.pod/deep-review-paths.txt'
HEADING = re.compile(r'\[[A-Z][A-Za-z ]*\]')
PATTERN = re.compile(r'[A-Za-z0-9._@+*-]+(?:/[A-Za-z0-9._@+*-]+)*')
COMMIT = re.compile(r'[0-9a-f]{40}')


def risk_paths(policy):
    blocks = policy.split('```review-risk-paths\n')
    if len(blocks) != 2:
        raise ValueError('expected one review-risk-paths block in ROLES.md')
    block, closing, _ = blocks[1].partition('\n```\n')
    patterns = [line for line in block.splitlines() if line and not line.startswith('#')]
    if not closing or not patterns:
        raise ValueError('review-risk-paths block is incomplete or empty')
    return patterns


def deep_paths(text):
    """The patterns by heading. A list with one wrong line is no list."""
    groups = {}
    current = None
    for line in text.splitlines():
        if not line or line.startswith('#'):
            continue
        if HEADING.fullmatch(line) and line[1:-1] not in groups:
            current = groups[line[1:-1]] = []
        elif current is None or not PATTERN.fullmatch(line) or not {'.', '..'}.isdisjoint(line.split('/')):
            raise ValueError('invalid line in ' + DEEP_PATHS)
        else:
            current.append(line)
    patterns = [pattern for found in groups.values() for pattern in found]
    if not groups or not all(groups.values()) or len(patterns) != len(set(patterns)):
        raise ValueError('empty or repeated part in ' + DEEP_PATHS)
    return groups


def git(*args, cwd=None):
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    return subprocess.run(
        ['/usr/bin/git', '--no-replace-objects', *args], cwd=cwd, env=env,
        check=True, capture_output=True, timeout=10,
    ).stdout


def train_comparison_args(candidate, train):
    """Match Pod's candidate-first choice when Git has tied merge bases."""
    return ('merge-base', candidate, train)


def diff_path_args(base, candidate):
    """Use the same committed path comparison for review proof and cut attribution."""
    return ('diff', '--name-only', '-z', '--no-renames', '--no-relative', '--ignore-submodules=none',
            base, candidate, '--')


def diff_paths(base, candidate, *, cwd=None):
    paths = git(*diff_path_args(base, candidate), cwd=cwd)
    return [os.fsdecode(path) for path in paths.split(b'\0') if path]


def changed_paths(base, candidate, *, cwd=None):
    base, candidate = (
        git('rev-parse', '--verify', '--end-of-options', f'{rev}^{{commit}}', cwd=cwd).strip().decode('ascii')
        for rev in (base, candidate)
    )
    git('merge-base', '--is-ancestor', base, candidate, cwd=cwd)
    return diff_paths(base, candidate, cwd=cwd)


def matching_paths(paths, patterns):
    return [path for path in paths if any(fnmatchcase(path, pattern) for pattern in patterns)]


def first_review_profile(base, candidate, *, issue_tier=None):
    if issue_tier != 'standard':
        return 'review-deep'
    try:
        paths = changed_paths(base, candidate)
        patterns = risk_paths(POLICY.read_text(encoding='utf-8'))
    except (OSError, ValueError, subprocess.SubprocessError):
        return 'review-deep'
    return 'review-deep' if len(paths) >= 10 or matching_paths(paths, patterns) else 'review-fast'


def pod_answer(base, candidate):
    """review-fast only when both lists and the whole change could be read and nothing in it needs more."""
    try:
        if not COMMIT.fullmatch(base) or not COMMIT.fullmatch(candidate):
            raise ValueError('Pod names both commits in full')
        policy, listed = (git('cat-file', 'blob', f'{base}:{path}').decode('utf-8')
                          for path in ('docs/agents/ROLES.md', DEEP_PATHS))
        patterns = risk_paths(policy) + [pattern for found in deep_paths(listed).values() for pattern in found]
        paths = changed_paths(base, candidate)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 'review-deep'
    return 'review-deep' if len(paths) >= 10 or matching_paths(paths, patterns) else 'review-fast'


def main():
    if sys.argv[1:] == ['--pod']:
        print(pod_answer(os.environ.get('POD_BASE', ''), os.environ.get('POD_COMMIT', '')))
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('base', help='target base commit')
    parser.add_argument('candidate', help='candidate commit')
    parser.add_argument('--first-review', choices=('standard', 'complex', 'unproved', 'prove-fast'),
                        help='print the first review profile, or prove fast on the actual train merge base')
    args = parser.parse_args()
    if args.first_review == 'prove-fast':
        if any(not re.fullmatch(r'[0-9a-f]{40}', rev) for rev in (args.base, args.candidate)):
            parser.error('prove-fast needs the full train merge base and candidate commit IDs')
        try:
            bases = git('merge-base', '--all', 'refs/heads/train', args.candidate).decode('ascii').splitlines()
        except (OSError, ValueError, subprocess.SubprocessError):
            return 2
        if bases != [args.base] or first_review_profile(args.base, args.candidate, issue_tier='standard') != 'review-fast':
            return 1
        print(f'review-fast {args.base} {args.candidate}')
        return 0
    if args.first_review:
        print(first_review_profile(args.base, args.candidate, issue_tier=args.first_review))
        return 0
    try:
        patterns = risk_paths(POLICY.read_text(encoding='utf-8'))
        matches = matching_paths(changed_paths(args.base, args.candidate), patterns)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f'Review risk paths unverified: {exc}', file=sys.stderr)
        return 2
    if matches:
        print('Owner decision card required for matched paths: ' + json.dumps(matches))
        return 1
    print('Review risk path check passed. Continue checking eligibility.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
