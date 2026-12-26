#!/usr/bin/env python3
"""Which checks a change needs, from the files it touches.

  python3 tools/ci-plan.py [--base REF] [--head REF]
  python3 tools/ci-plan.py --release-focus wide|narrow --base REF

Prints `tests=all|docs|selected`, `modules=...` and `tier=...`; --json prints the complete plan.
The one classifier/rule/always-run source is the fixed current installed release. Until R6 exists, only its
root-recorded source_commit/source_tree may anchor a lower tier, when valid and ancestor (Amendment1).
Missing/untrusted machinery, a bad/non-ancestor base or a dirty checkout runs the full suite. Static and release
checks remain required. Public repositories run their checks on hosted CI.
"""
import argparse, importlib.util, json, os, pathlib, re, stat, subprocess, sys, types

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'kit/lib'))

INSTALLED = pathlib.Path('/usr/local/lib/ce-dev')
# ---------- what changed, and which tests read it ----------

def changed(base: str, head: str) -> list[str] | None:
    """Paths changed between the merge base and head, or None when the base cannot be used."""
    if not base or set(base) == {'0'}:
        return None
    p = subprocess.run(['git', '-C', str(ROOT), 'diff', '--name-only', '--no-renames', base + '...' + head],
                       capture_output=True, text=True)
    return [line for line in p.stdout.splitlines() if line] if p.returncode == 0 else None


def trusted_classifier():
    """Load only the fixed current installed classifier, rules and inventory, never checkout code."""
    def protected(path):
        for parent in path.parents:
            meta = parent.lstat()
            if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != 0 or meta.st_mode & 0o022:
                raise ValueError('untrusted installed directory')
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            before = os.fstat(fd)
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0 or before.st_mode & 0o022
                    or before.st_size > 1024 * 1024):
                raise ValueError('untrusted installed classifier input')
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                data = stream.read(1024 * 1024 + 1)
            identity = lambda s: (s.st_dev, s.st_ino, s.st_mode, s.st_uid, s.st_gid,
                                  s.st_size, s.st_mtime_ns, s.st_ctime_ns)
            if (len(data) > 1024 * 1024 or identity(before) != identity(os.fstat(fd))
                    or identity(before) != identity(path.lstat())):
                raise ValueError('installed classifier input changed during read')
            return data
        finally:
            os.close(fd)

    installed_identity = INSTALLED.stat()
    source = INSTALLED / 'lib/ce_ci_plan.py'
    raw = protected(source)
    # The module's defaults point at these installed files. Validate their placement before code runs.
    protected(INSTALLED / 'templates/verification-rules.json')
    protected(INSTALLED / 'lib/ce_inventory.py')
    module = types.ModuleType('ce_installed_ci_plan')
    module.__file__ = str(source)
    exec(compile(raw, str(source), 'exec'), module.__dict__)
    module._installed_identity = (installed_identity.st_dev, installed_identity.st_ino)
    return module


def classified(base='origin/main', head='HEAD'):
    """The local route. Missing installed machinery never selects a partial suite."""
    try:
        classifier = trusted_classifier()
        result = classifier.verification_plan(ROOT, base, head)
        current = INSTALLED.stat()
        if getattr(classifier, '_installed_identity', (current.st_dev, current.st_ino)) != (current.st_dev, current.st_ino):
            raise ValueError('installed release changed during classification')
        if (result.get('schema') != 'ce-verification-plan/v1'
                or result.get('tier') not in ('V0', 'V0r', 'V1', 'V2', 'V3')
                or not isinstance(result.get('selectors'), list)
                or any(not isinstance(s, str) or not re.fullmatch(
                    r'test_[A-Za-z0-9_]+(?:\.[A-Za-z_][A-Za-z0-9_]*)*', s) for s in result['selectors'])
                or result['tier'] in ('V0', 'V0r', 'V1') and not result.get('installed_base')):
            raise ValueError('invalid installed classification')
        # A committed comparison must not conceal uncommitted candidate inputs.
        dirty = subprocess.run(['git', '-C', str(ROOT), 'status', '--porcelain=v1'], capture_output=True, text=True)
        if dirty.returncode or dirty.stdout:
            if result['tier'] in ('V0', 'V0r', 'V1'):
                result = dict(result, tier='V2', selectors=modules_at(),
                              reasons=result['reasons'] + ['candidate worktree is not clean'])
        return result
    except Exception as e:
        return {'schema': 'ce-verification-plan/v1', 'tier': 'V2', 'paths': [], 'installed_base': None,
                'certificate_base': None, 'selectors': modules_at(),
                'reasons': ['installed classifier unavailable: ' + str(e)],
                'steps': ['static', 'release', 'tests'], 'certificate': False}


def selection(detail):
    tier = detail['tier']
    if tier in ('V2', 'V3'):
        return {'tests': 'all', 'modules': ''}
    return {'tests': 'docs' if tier == 'V0' else 'selected', 'modules': ','.join(detail['selectors'])}


def plan(base='origin/main', head='HEAD') -> dict:
    return selection(classified(base, head))


def release_focus(base, head, mode):
    """Preview modules for a committed branch comparison from this local checkout."""
    spec = importlib.util.spec_from_file_location('ce_ci_plan', ROOT / 'kit/lib/ce_ci_plan.py')
    classifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(classifier)
    base, head = classifier.commit(ROOT, base), classifier.commit(ROOT, head)
    if git('rev-parse', 'HEAD').strip() != head or git('status', '--porcelain', '--untracked-files=all'):
        raise ValueError('Release focus needs a clean checkout at the requested head')
    paths = classifier.changed(ROOT, base, head)
    modules = classifier.release_focus_modules(ROOT, paths, narrow=mode == 'narrow')
    return {'base': base, 'head': head, 'mode': mode, 'modules': modules}


def modules_at() -> list[str]:
    return sorted(p.stem for p in (ROOT / 'tests').glob('test_*.py'))


def git(*args) -> str:
    p = subprocess.run(['git', '-C', str(ROOT), *args], capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else ''


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--base', default='origin/main')
    ap.add_argument('--head', default='HEAD')
    ap.add_argument('--json', action='store_true', help='print the local verification plan as JSON (not a certificate)')
    ap.add_argument('--release-focus', choices=('wide', 'narrow'), help='preview the focused modules for a release')
    a = ap.parse_args(argv)
    if a.release_focus:
        try:
            detail = release_focus(a.base, a.head, a.release_focus)
        except (OSError, SyntaxError, ValueError) as error:
            ap.error(str(error))
        print(json.dumps(detail, sort_keys=True) if a.json else 'modules=' + ','.join(detail['modules']))
        return 0
    detail = classified(a.base, a.head)
    if a.json:
        print(json.dumps(detail, sort_keys=True))
        return 0
    outputs = {**selection(detail), 'tier': detail['tier']}
    for key, value in outputs.items():
        print(f'{key}={value}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
