"""PR release-focus test selection for hosted CI (.github/workflows/pr.yml)."""
import ast
import pathlib
import re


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


def _imports(tree):
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(n.name.split('.', 1)[0] for n in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or '').split('.', 1)[0])
    return imported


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
