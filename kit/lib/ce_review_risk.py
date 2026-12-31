"""Check a committed candidate against the installed review-cap risk paths.

With --pod it is the project's review_risk command: it answers which review Pod's gate demands. Pod runs the copy
of the target base, which holds the rule itself, so a change never judges itself:
    python3 -I -c "$(git --no-replace-objects cat-file blob "$POD_BASE^{commit}:kit/lib/ce_review_risk.py")" --pod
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
# Every change needs the deep review, except one that touches only these texts, tests and pictures (#169). No program
# is named here, and a new folder is deep until it is named. A * also matches across folders. A picture or page that
# can hold script (svg, html, js) is program, and so is a guide that agents follow (all other folders of docs).
LIGHT = ('README.md', 'SHA256SUMS', 'docs/build/*.md', 'docs/reference/*.md', 'docs/images/*.png',
         'kit/browser/ui/static/*.css', 'kit/browser/ui/static/*.woff2', 'site/*.css', 'site/*.woff2',
         'tests/test_*.py', 'tests/ui/*.mjs')
# Tests that decide something: those that check a release, an install or a review or that decide what the others
# report, and every test file such a test takes helpers from.
NEVER_LIGHT = (
    'tests/test_ci_*', 'tests/test_deep_review_*', 'tests/test_docs.py', 'tests/test_inventory.py', 'tests/test_tools.py',
    'tests/test_release_*', 'tests/test_*install*', 'tests/test_*update.py', 'tests/test_protected_*',
    'tests/test_*guard.py', 'tests/test_ver*', 'tests/test_browser_engine_suite.py', 'tests/test_claude_link.py',
    'tests/test_confirm_cards.py', 'tests/test_coordinator_launch.py', 'tests/test_orca_maintenance.py',
    'tests/test_retention.py', 'tests/test_admin.py', 'tests/test_admin_callers.py', 'tests/test_admin_edge.py',
    'tests/test_roles_thin.py', 'tests/test_seat_report.py',
    'tests/ui/harness.mjs', 'tests/ui/board-fixture.mjs', 'tests/ui/*check*', 'tests/ui/compact-layout.mjs',
    'tests/ui/live-alignment.mjs')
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


def is_light(path):
    return bool(matching_paths([path], LIGHT)) and not matching_paths([path], NEVER_LIGHT)


def pod_answer(base, candidate):
    """review-fast only for fewer than ten plain files, all light, each new or changed in place."""
    try:
        if not COMMIT.fullmatch(base) or not COMMIT.fullmatch(candidate):
            raise ValueError('Pod names both commits in full')
        git('merge-base', '--is-ancestor', base, candidate)
        # --raw also shows the kind of file. Without rename detection a rename is a deletion and a new file.
        parts = os.fsdecode(git('diff', '--raw', '-z', '--no-abbrev', '--no-renames', '--no-relative',
                                '--ignore-submodules=none', base, candidate, '--')).split('\0')[:-1]
        light = [new == '100644' and old in (':000000', ':100644') and is_light(path)
                 for (old, new, *_), path in zip(map(str.split, parts[::2]), parts[1::2], strict=True)]
    except (OSError, ValueError, subprocess.SubprocessError):
        return 'review-deep'
    return 'review-fast' if 0 < len(light) < 10 and all(light) else 'review-deep'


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
