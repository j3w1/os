"""Shared verification selection, read from the trusted installed release.

Plans select checks; they are not certificates or permission to install. Until R6 exists, P1
uses only the CURRENT root-recorded installed release as its comparison base (Amendment1).
Missing or invalid metadata keeps selection full; no caller supplies an alternate trusted base.
"""
import ast
import builtins
import fnmatch
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import re
import stat
import subprocess
import types

KIT = pathlib.Path(__file__).resolve().parents[1]
RULES = KIT / 'templates/verification-rules.json'
INVENTORY = KIT / 'lib/ce_inventory.py'
RELEASE = pathlib.Path('/usr/local/lib/ce-dev/release.json')
OBJECT_ID = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})\Z')
TIERS = ('V0', 'V0r', 'V1', 'V2', 'V3')
SELECTOR = re.compile(r'test_[A-Za-z0-9_]+(?:\.[A-Za-z_][A-Za-z0-9_]*)*\Z')
ROOT_NAMES = {'ROOT', 'KIT', 'LIB', 'TESTS', 'DOCS', 'TOOLS'}


def read_rules(path=RULES):
    data = json.loads(path.read_text())
    keys = {'schema', 'metadata', 'machinery', 'guides', 'always_run', 'module_inputs'}
    if set(data) != keys or data['schema'] != 'ce-verification-rules/v2':
        raise ValueError('unrecognized verification rules')
    for key in keys - {'schema', 'module_inputs'}:
        if not isinstance(data[key], list) or not data[key] or not all(
                isinstance(p, str) and p and not p.startswith('/') and '..' not in p.split('/')
                and '\\' not in p for p in data[key]):
            raise ValueError('invalid ' + key)
    if any(not SELECTOR.fullmatch(s) for s in data['always_run']):
        raise ValueError('invalid always-run selector')
    declarations = data['module_inputs']
    if not isinstance(declarations, dict) or any(
            not isinstance(module, str) or not re.fullmatch(r'test_[A-Za-z0-9_]+', module)
            or not isinstance(inputs, list) or any(not isinstance(p, str) or not p or p.startswith('/')
                or '..' in p.split('/') or '\\' in p for p in inputs)
            for module, inputs in declarations.items()):
        raise ValueError('invalid module input declarations')
    return data


def installer_inputs(path=INVENTORY):
    """Read the existing inventory without importing candidate code or redefining its policy."""
    nodes = {n.targets[0].id: n.value for n in ast.parse(path.read_text()).body
             if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)}
    homes = ast.literal_eval(nodes['RUNTIME_POLICY_DOCUMENTS'])
    value = nodes['INSTALL_SENSITIVE']
    if not isinstance(value, ast.Tuple) or not isinstance(homes, tuple):
        raise ValueError('unrecognized installer inventory')
    out = []
    for item in value.elts:
        if isinstance(item, ast.Constant) and isinstance(item.value, str):
            out.append(item.value)
        elif isinstance(item, ast.Starred):
            generator = item.value
            expected = ast.parse("('docs/' + name for name in RUNTIME_POLICY_DOCUMENTS)", mode='eval').body
            if ast.dump(generator) != ast.dump(expected) or not all(isinstance(n, str) for n in homes):
                raise ValueError('unrecognized installer expansion')
            out.extend('docs/' + name for name in homes)
        else:
            raise ValueError('unrecognized installer input')
    if not out:
        raise ValueError('empty installer inventory')
    return tuple(out)


def changed(root, base, head='HEAD'):
    if not base:
        raise ValueError('missing comparison base')
    base, head = commit(root, base), commit(root, head)
    ancestor = subprocess.run(['git', '--no-replace-objects', '-C', str(root), 'merge-base', '--is-ancestor', base, head],
                              capture_output=True, text=True)
    if ancestor.returncode:
        raise ValueError('comparison base is not an ancestor')
    result = subprocess.run(['git', '--no-replace-objects', '-C', str(root), 'diff', '--name-only', '--no-renames', '-z', base, head, '--'],
                            capture_output=True)
    if result.returncode:
        raise ValueError('unreadable comparison')
    return [p.decode('utf-8') for p in result.stdout.split(b'\0') if p]


def matching(path, patterns):
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def path_tier(paths, rules, sensitive):
    """Pure path DATA. A lower proposal is never a certificate or an executable authorization."""
    if not paths:
        return 'V2'
    ranks = []
    for path in paths:
        if not isinstance(path, str) or not path or path.startswith('/') or '..' in path.split('/') or '\\' in path:
            ranks.append('V2')
        elif matching(path, sensitive):
            ranks.append('V3')
        elif matching(path, rules['metadata']):
            ranks.append('V0r')
        elif matching(path, rules['machinery']):
            ranks.append('V2')
        elif path.startswith('tests/'):
            ranks.append('V1')
        elif matching(path, rules['guides']):
            ranks.append('V0')
        else:
            ranks.append('V2')
    return max(ranks, key=TIERS.index)


def _rooted(node, names=ROOT_NAMES):
    return any((isinstance(n, ast.Name) and n.id in names)
               or (isinstance(n, ast.Attribute) and n.attr in ROOT_NAMES) for n in ast.walk(node))


def _scanner(node, names=ROOT_NAMES):
    for call in (n for n in ast.walk(node) if isinstance(n, ast.Call)):
        name = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, 'id', '')
        if name in ('glob', 'rglob', 'iterdir', 'walk', 'source_files', 'guide_tests') and _rooted(call, names):
            return True
        if name in ('run', 'check_output', 'git') and _rooted(call, names) and any(
                isinstance(n, ast.Constant) and n.value in ('ls-files', 'ls-tree') for n in ast.walk(call)):
            return True
    return False


def _root_names(tree):
    names = set(ROOT_NAMES)
    changed = True
    while changed:
        changed = False
        for node in tree.body:
            if isinstance(node, ast.Assign) and _rooted(node.value, names):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id not in names:
                        names.add(target.id)
                        changed = True
    return names


def scanner_gaps(root, selectors):
    """An unregistered repository scanner forces a full run, including a newly added scanner."""
    gaps = []
    for path in sorted((root / 'tests').glob('test_*.py')):
        tree = ast.parse(path.read_text())
        names = _root_names(tree)
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and _scanner(node, names):
                ident = path.stem + '.' + node.name
                if path.stem not in selectors and ident not in selectors:
                    gaps.append(ident)
        # A module-level helper may hide a broad read from each calling test class. Conservatively
        # require the whole module; extra work is preferable to silently missing a scanner.
        if any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and _scanner(n, names) for n in tree.body):
            if path.stem not in selectors:
                gaps.append(path.stem)
    return sorted(set(gaps))


def missing_selectors(root, selectors):
    missing = []
    for selector in selectors:
        module, *parts = selector.split('.')
        path = root / 'tests' / (module + '.py')
        if not path.is_file():
            missing.append(selector)
        elif parts:
            nodes = ast.parse(path.read_text()).body
            for part in parts:
                found = next((n for n in nodes if isinstance(n, (ast.ClassDef, ast.FunctionDef))
                              and n.name == part), None)
                if found is None:
                    missing.append(selector)
                    break
                nodes = found.body
    return missing


# A declaration is selection DATA from the reviewed installed rules, never a certificate.
# The initial proof deliberately supports only pure-data unittest methods. Any file access,
# helper/import/callback or language form outside that small model keeps the whole module.
PURE_CALLS = {'abs', 'all', 'any', 'bool', 'dict', 'enumerate', 'float', 'int', 'len', 'list',
              'max', 'min', 'range', 'reversed', 'round', 'set', 'sorted', 'str', 'sum', 'tuple', 'zip'}
PURE_ASSERTIONS = {'assertEqual', 'assertNotEqual', 'assertTrue', 'assertFalse', 'assertIs',
                   'assertIsNot', 'assertIsNone', 'assertIsNotNone', 'assertIn', 'assertNotIn',
                   'assertLess', 'assertLessEqual', 'assertGreater', 'assertGreaterEqual',
                   'assertAlmostEqual', 'assertNotAlmostEqual', 'assertCountEqual',
                   'assertListEqual', 'assertTupleEqual', 'assertSetEqual', 'assertDictEqual',
                   'assertSequenceEqual', 'assertMultiLineEqual'}


def _single_import_source(path):
    """Reject alternatives to the file being analysed without importing any code.

    The unit runner imports support before loading selectors; support puts
    kit/lib before the tests directory. Check both, and the repository root,
    using this interpreter's source, bytecode and extension suffixes. Even an
    empty same-name directory is an unknown namespace alternative, not proof.
    """
    try:
        # SourceFileLoader can execute a divergent cached body, even with a
        # checked source hash forged into its header. No cache supplies proof.
        caches = {path.parent / '__pycache__',
                  pathlib.Path(importlib.util.cache_from_source(str(path))).parent}
        for cache in caches:
            if cache.is_symlink():
                return False
            if cache.exists() and any(p.name.startswith(path.stem + '.') and p.name.endswith('.pyc')
                                      for p in cache.iterdir()):
                return False
        for directory in (path.parent, path.parent.parent / 'kit/lib', path.parent.parent):
            if directory.is_symlink():
                return False
            alternatives = [directory / path.stem]
            alternatives += [directory / (path.stem + suffix)
                             for suffix in importlib.machinery.all_suffixes()]
            for alternative in alternatives:
                if alternative != path and (alternative.exists() or alternative.is_symlink()):
                    return False
    except (OSError, ValueError, NotImplementedError):
        return False
    return True


def _pure_module(path):
    """Sufficient, deliberately narrow proof of no repository file access; unknown is False."""
    if not _single_import_source(path):
        return False
    # Never assume a candidate module named unittest is the fixed test framework.
    for directory in (path.parent, path.parent.parent, path.parent.parent / 'kit/lib'):
        if any((directory / name).exists() or (directory / name).is_symlink()
               for name in ['unittest'] + ['unittest' + suffix for suffix in importlib.machinery.all_suffixes()]):
            return False
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > 1024 * 1024:
            return False
        raw = os.read(fd, before.st_size + 1)
        identity = lambda value: (value.st_dev, value.st_ino, value.st_mode, value.st_size,
                                  value.st_mtime_ns, value.st_ctime_ns)
        if len(raw) != before.st_size or identity(before) != identity(os.fstat(fd)) or identity(before) != identity(path.lstat()):
            return False
        tree = ast.parse(raw)
    except (OSError, ValueError, SyntaxError, UnicodeError):
        return False
    finally:
        if fd is not None:
            os.close(fd)
    # The fixed runner imports modules; the exact standard direct-script guard does not run.
    guard = ast.parse("if __name__ == '__main__':\n    unittest.main()\n").body[0]
    if tree.body and ast.dump(tree.body[-1]) == ast.dump(guard):
        tree.body.pop()
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    allowed = (ast.Module, ast.Import, ast.alias, ast.ClassDef, ast.FunctionDef, ast.arguments,
               ast.arg, ast.Expr, ast.Constant, ast.Pass, ast.Return, ast.Assert, ast.Assign,
               ast.Name, ast.Load, ast.Store, ast.Call, ast.Attribute, ast.List, ast.Tuple,
               ast.Dict, ast.Set, ast.Subscript, ast.Slice, ast.BinOp, ast.UnaryOp, ast.BoolOp,
               ast.Compare, ast.If, ast.For, ast.comprehension, ast.ListComp, ast.DictComp,
               ast.SetComp, ast.GeneratorExp, ast.keyword, ast.operator, ast.unaryop,
               ast.boolop, ast.cmpop)
    protected = set(dir(builtins)) | {'unittest', 'self', '__builtins__'}
    bound = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    if bound & protected or any(name.startswith('__') for name in bound):
        return False
    for node in ast.walk(tree):
        if not isinstance(node, allowed):
            return False
        if isinstance(node, ast.Import) and any(n.name != 'unittest' or n.asname for n in node.names):
            return False
        if isinstance(node, ast.ClassDef):
            if (not isinstance(parents.get(node), ast.Module) or node.name in protected or node.name.startswith('__')
                    or node.decorator_list or node.keywords or node.type_params or len(node.bases) != 1
                    or ast.dump(node.bases[0]) != ast.dump(ast.parse('unittest.TestCase', mode='eval').body)):
                return False
        if isinstance(node, ast.FunctionDef):
            args = node.args
            if (not isinstance(parents.get(node), ast.ClassDef)
                    or not (node.name.startswith('test_') or node.name in ('setUp', 'tearDown'))
                    or node.decorator_list or node.returns or node.type_params
                    or len(args.posonlyargs + args.args) != 1 or (args.posonlyargs + args.args)[0].arg != 'self'
                    or any(a.annotation for a in args.posonlyargs + args.args)
                    or args.vararg or args.kwarg or args.kwonlyargs or args.defaults or args.kw_defaults):
                return False
        if isinstance(node, ast.Attribute):
            parent = parents.get(node)
            assertion = (isinstance(node.value, ast.Name) and node.value.id == 'self'
                         and node.attr in PURE_ASSERTIONS and isinstance(parent, ast.Call) and parent.func is node)
            base = (isinstance(node.value, ast.Name) and node.value.id == 'unittest' and node.attr == 'TestCase'
                    and isinstance(parent, ast.ClassDef) and node in parent.bases)
            if not isinstance(node.ctx, ast.Load) or not (assertion or base):
                return False
        if isinstance(node, ast.Call):
            if not (isinstance(node.func, ast.Name) and node.func.id in PURE_CALLS
                    or isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == 'self' and node.func.attr in PURE_ASSERTIONS):
                return False
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id.startswith('__') or node.id not in bound | PURE_CALLS | {'self', 'unittest'}:
                return False
            if node.id in ('self', 'unittest') and not isinstance(parents.get(node), ast.Attribute):
                return False
    return True


def guide_tests(root, paths, *, rules=None):
    """Skip only declared modules with a supported no-file-access proof; unknown always runs."""
    rules = read_rules() if rules is None else rules
    declarations = rules.get('module_inputs', {})
    selected = []
    for path in sorted((root / 'tests').glob('test_*.py')):
        inputs = declarations.get(path.stem) if isinstance(declarations, dict) else None
        valid = isinstance(inputs, list) and all(isinstance(p, str) and p and not p.startswith('/')
                    and '..' not in p.split('/') and '\\' not in p for p in inputs)
        touched = valid and any(matching(changed, inputs) or any(
            changed.startswith(p.rstrip('/') + '/') or p == '.' for p in inputs) for changed in paths)
        if not valid or touched or not _pure_module(path):
            selected.append(path.stem)
    return selected


def _imports(tree):
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(n.name.split('.', 1)[0] for n in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or '').split('.', 1)[0])
    return imported


def importing_tests(root, paths):
    if any(p.endswith('.py') and len(pathlib.PurePosixPath(p).parts) != 2 for p in paths):
        raise ValueError('nested test helper needs a proven import mapping')
    modules = {pathlib.PurePosixPath(p).stem for p in paths if p.endswith('.py')}
    selected = {m for m in modules if m.startswith('test_') and (root / 'tests' / (m + '.py')).is_file()}
    changed = True
    trees = {p.stem: ast.parse(p.read_text()) for p in (root / 'tests').glob('test_*.py')}
    imports = {name: _imports(tree) for name, tree in trees.items()}
    while changed:
        changed = False
        for name, imported in imports.items():
            if imported & (modules | selected) and name not in selected:
                selected.add(name)
                changed = True
    if any(not m.startswith('test_') and not any(m in imported for imported in imports.values()) for m in modules):
        raise ValueError('unmapped test helper')
    for fixture in (p for p in paths if not p.endswith('.py')):
        readers = {name for name in trees if pathlib.PurePosixPath(fixture).name in
                   (root / 'tests' / (name + '.py')).read_text()}
        if not readers:
            raise ValueError('unmapped test fixture: ' + fixture)
        selected.update(readers)
    return sorted(selected)


RELEASE_FOCUS_ALWAYS = {'test_tools', 'test_cli', 'test_docs', 'test_inventory'}
RELEASE_FOCUS_AUDITS = {
    'test_browser_ui_s0', 'test_browser_ui_releases', 'test_om_board',
    'test_browser_ui_topbar_more',
}
RELEASE_REFERENCE = re.compile(r'[\w.-]+(?:/[\w.-]+)*')


def _release_aliases(path):
    name = pathlib.PurePosixPath(path)
    aliases = {path, name.name}
    if name.suffix == '.py' and name.stem != '__init__':
        aliases.add(name.stem)
    for prefix in ('kit/lib/', 'tests/'):
        if name.suffix == '.py' and path.startswith(prefix):
            dotted = path.removeprefix(prefix).removesuffix('.py').replace('/', '.')
            aliases.add(dotted.removesuffix('.__init__'))
    return aliases


def _release_references(path):
    source = path.read_text(encoding='utf-8')
    if path.suffix == '.py':
        tree = ast.parse(source, filename=str(path))
        references = _imports(tree)
        nodes = list(ast.walk(tree))
        docstrings = {node.body[0].value for node in nodes
                      if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                      and node.body and isinstance(node.body[0], ast.Expr)
                      and isinstance(node.body[0].value, ast.Constant)}
        for node in nodes:
            if isinstance(node, ast.Import):
                references.update(alias.name.rsplit('.', 1)[-1] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                references.add((node.module or '').rsplit('.', 1)[-1])
                references.update(alias.name for alias in node.names)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in docstrings:
                references.update(RELEASE_REFERENCE.findall(node.value))
    else:
        references = set(RELEASE_REFERENCE.findall(source))
    return references | {reference.rsplit('/', 1)[-1] for reference in references if '/' in reference}


def release_focus_plan(root, paths, *, narrow=False):
    """Map selected modules to the changed paths that selected them."""
    tests = root / 'tests'
    modules = {path.stem: path for path in tests.glob('test_*.py') if path.is_file()}
    required = RELEASE_FOCUS_ALWAYS | (set() if narrow else RELEASE_FOCUS_AUDITS)
    missing = missing_selectors(root, sorted(required))
    if missing:
        raise ValueError('Unknown test modules: ' + ', '.join(missing))
    sources = set(modules.values())
    if not narrow:
        sources.update(path for path in tests.rglob('*') if path.is_file() and not path.is_symlink()
                       and path.suffix in {'.py', '.js', '.cjs', '.mjs', '.sh'})
    references = {path.relative_to(root).as_posix(): _release_references(path) for path in sorted(sources)}
    affected = {path: {path} for path in paths}
    aliases = {}
    for path in affected:
        for alias in _release_aliases(path):
            aliases.setdefault(alias, set()).add(path)
    while True:
        added = {}
        for path, names in references.items():
            matches = set().union(*(aliases[name] for name in names & aliases.keys()))
            new = matches - affected.get(path, set())
            if new:
                added[path] = new
        for path, matches in added.items():
            affected.setdefault(path, set()).update(matches)
        if not added or narrow:
            break
        for path, matches in added.items():
            for alias in _release_aliases(path):
                aliases.setdefault(alias, set()).update(matches)
    selected = {name: affected[path.relative_to(root).as_posix()] for name, path in modules.items()
                if path.relative_to(root).as_posix() in affected}
    return {name: selected.get(name, set()) for name in sorted(required | selected.keys())}


def release_focus_modules(root, paths, *, narrow=False):
    return list(release_focus_plan(root, paths, narrow=narrow))


def proposal(root, paths, *, rules=None, sensitive=None):
    """Selection DATA for one exact path set, with all uncertainty conservatively escalated."""
    rules = read_rules() if rules is None else rules
    sensitive = installer_inputs() if sensitive is None else sensitive
    tier = path_tier(paths, rules, sensitive)
    reasons = []
    gaps = scanner_gaps(root, rules['always_run']) + missing_selectors(root, rules['always_run'])
    if gaps and TIERS.index(tier) < TIERS.index('V2'):
        tier = 'V2'
        reasons.append('unregistered or missing always-run scanner: ' + ', '.join(sorted(set(gaps))))
    selectors = []
    if tier in ('V0', 'V0r'):
        selectors = sorted(set(guide_tests(root, paths, rules=rules)) | set(rules['always_run']))
    elif tier == 'V1':
        try:
            test_paths = [p for p in paths if p.startswith('tests/')]
            guides = [p for p in paths if not p.startswith('tests/')]
            selectors = sorted(set(importing_tests(root, test_paths)) | set(guide_tests(root, guides, rules=rules))
                               | set(rules['always_run']))
        except ValueError as e:
            tier, reasons = 'V2', [str(e)]
    if TIERS.index(tier) >= TIERS.index('V2'):
        selectors = sorted(p.stem for p in (root / 'tests').glob('test_*.py'))
    return {'path_tier': tier, 'selectors': selectors, 'reasons': reasons}


def commit(root, ref):
    if not isinstance(ref, str) or not ref:
        raise ValueError('missing commit')
    result = subprocess.run(['git', '--no-replace-objects', '-C', str(root), 'rev-parse',
                             '--verify', '--end-of-options', ref + '^{commit}'], capture_output=True, text=True)
    value = result.stdout.strip()
    if result.returncode or not OBJECT_ID.fullmatch(value):
        raise ValueError('unreadable commit')
    return value


def protected_bytes(path):
    """Read a bounded regular root-owned file through one stable, non-symlink descriptor."""
    for parent in path.parents:
        meta = parent.lstat()
        if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != 0 or meta.st_mode & 0o022:
            raise ValueError('untrusted installed directory')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0 or before.st_mode & 0o022
                or before.st_size > 1024 * 1024):
            raise ValueError('untrusted installed file')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            raw = stream.read(1024 * 1024 + 1)
        after, current = os.fstat(fd), path.lstat()
        identity = lambda s: (s.st_dev, s.st_ino, s.st_mode, s.st_uid, s.st_gid,
                              s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        if len(raw) > 1024 * 1024 or identity(before) != identity(after) or identity(after) != identity(current):
            raise ValueError('installed file changed during read')
        return raw
    finally:
        os.close(fd)


def installed_ancestor(root, head):
    """Only the fixed current release record; no archive, environment or CLI override."""
    record = json.loads(protected_bytes(RELEASE))
    if (not isinstance(record, dict) or type(record.get('schema_version')) is not int
            or record['schema_version'] != 1):
        raise ValueError('invalid installed release schema')
    base, tree = record.get('source_commit'), record.get('source_tree')
    if not all(isinstance(s, str) and OBJECT_ID.fullmatch(s) for s in (base, tree)):
        raise ValueError('invalid installed source identity')
    if commit(root, base) != base:
        raise ValueError('installed source commit is not exact')
    result = subprocess.run(['git', '--no-replace-objects', '-C', str(root), 'rev-parse',
                             '--verify', base + '^{tree}'], capture_output=True, text=True)
    if result.returncode or result.stdout.strip() != tree:
        raise ValueError('installed source tree mismatch')
    # Reuse the same exact ancestry predicate as changed(); a shallow/unrelated history is unavailable.
    changed(root, base, head)
    return base


def verification_plan(root, base, head='HEAD'):
    root = pathlib.Path(root)
    reasons = []
    anchor = None
    try:
        try:
            anchor = installed_ancestor(root, head)
        except (OSError, ValueError, KeyError, TypeError, UnicodeError) as e:
            reasons.append('no valid current installed ancestor: ' + str(e))
        # The caller's base is diagnostic only when the real base is missing; it can never lower V2.
        paths = changed(root, anchor or base, head)
        result = proposal(root, paths)
        tier = result['path_tier']
        reasons.extend(result['reasons'])
        if anchor is None:
            tier = max(('V2', tier), key=TIERS.index)
    except (OSError, ValueError, SyntaxError, KeyError, TypeError, UnicodeError) as e:
        paths, anchor, tier = [], None, 'V2'
        reasons.append('planner uncertainty: ' + str(e))
        result = {'selectors': []}
    selectors = result['selectors'] if TIERS.index(tier) < TIERS.index('V2') else sorted(
        p.stem for p in (root / 'tests').glob('test_*.py'))
    return {'schema': 'ce-verification-plan/v1', 'tier': tier, 'paths': paths,
            'installed_base': anchor, 'certificate_base': None, 'selectors': selectors, 'reasons': reasons,
            'steps': ['static', 'release', 'tests'], 'certificate': False}
