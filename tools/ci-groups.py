#!/usr/bin/env python3
"""Hosted test groups and reports."""
import html
import json
import pathlib
import sys


def summary(row):
    """Keep the test names visible even if the runner returned a failure."""
    failures = [test for unit in row['failed_units'] for test in row['failed_tests'].get(unit) or [unit]]
    skips = [f"{item['id']} — {item['reason']}" for item in row['skipped_tests']]
    times = sorted(row['tests'].items(), key=lambda pair: (-pair[1], pair[0]))[:10]
    slow = [f'{seconds:.3f}s  {test}' for test, seconds in times]
    for heading, lines in [('Failures', failures), ('Skipped', skips), ('Slowest tests', slow)]:
        if lines:
            print(f'### {heading}\n')
            print('<pre>' + html.escape('\n'.join(lines)) + '</pre>\n')


def main():
    summary(json.loads(pathlib.Path(sys.argv[1]).read_text()))


if __name__ == '__main__':
    main()
