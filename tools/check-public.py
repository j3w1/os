#!/usr/bin/env python3
"""Check a directory before publication, then repeat with --refs for the committed repository.

This full check also uses the extra words on lines prefixed with '#copy '.
The private list must be installed on the machine running the check.
"""
import argparse
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'kit/lib'))
from om_privacy import LIMIT, PATTERNS, WORDS, Refused, Scan, git, guarded, rules


def check(args):
    scan = Scan()
    scan.rules = [('secret', pattern) for pattern in PATTERNS] + rules(
        re.sub(rb'(?m)^#copy ', b'', scan.read(WORDS)))
    if args.refs:
        refs = git(args.root, 'for-each-ref', '--format=%(objectname) %(refname)', 'refs/heads', 'refs/tags')
        if not refs:
            raise Refused('No committed branches or tags.')
        for line in refs.decode().splitlines():
            oid, ref = line.split(' ', 1)
            scan.update(args.root, ref, oid, ref, '')
    else:
        def fail(error):
            raise error
        for folder, dirs, files in os.walk(args.root, onerror=fail):
            if Path(folder) == args.root and '.git' in dirs:
                dirs.remove('.git')
            for name in dirs + files:
                path = Path(folder) / name
                if path.is_symlink():
                    raise Refused('Unreadable export. Symlinks require inspection.')
                if name in files:
                    if not path.is_file():
                        raise Refused('Unreadable export file.')
                    with path.open('rb') as source:
                        scan.file(path.relative_to(args.root).as_posix(), source.read(LIMIT + 1))
                    scan.seen.add(path)
    if not scan.seen:
        raise Refused('Empty export.')
    return scan


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--refs', action='store_true')
    parser.add_argument('--result', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.result.resolve().is_relative_to(args.root.resolve()):
            raise OSError
        with args.result.open('x') as result:
            try:
                scan = guarded(lambda: check(args))
                failed = bool(scan.issues)
                report = scan.report()
                if not failed:
                    report += f' ({len(scan.seen)} file{"s" if len(scan.seen) != 1 else ""} checked)'
            except Refused as error:
                report, failed = 'FAIL ' + str(error), True
            print(report, file=result)
            print(report)
            return int(failed)
    except OSError:
        print('Use a new writable result file outside the export.', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
