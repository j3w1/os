#!/usr/bin/env python3
"""Syntax check: every Python file parses as Python and every shell file as Bash.

Files come from `git ls-files`, so what is checked is exactly what a release ships.
Outside a git checkout (an unpacked release archive) the tree is walked instead.
An extensionless file is checked in kit/bin and kit/orca-terminal, and its language
comes from its first line, never from a guess.
"""
import ast
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SKIP = {'.git', '.venv', '__pycache__', 'dist'}
SUBPROCESS_FUNCS = frozenset({'run', 'Popen', 'call', 'check_call', 'check_output'})
NODE_VAR_NAMES = frozenset({'node', 'node_bin', 'node_exe', 'node_path'})


def _is_node_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value == 'node' or node.value.endswith('/node')
    if isinstance(node, ast.Name):
        return node.id.lower() in NODE_VAR_NAMES
    if isinstance(node, ast.Call):
        fn = node.func
        if isinstance(fn, ast.Attribute) and fn.attr == 'which' and node.args:
            return isinstance(node.args[0], ast.Constant) and node.args[0].value == 'node'
        if isinstance(fn, ast.Name) and fn.id in ('which', 'str') and node.args:
            return _is_node_expr(node.args[0])
    return False


def _seq_elts(node: ast.AST | None, env: dict[str, ast.AST]) -> list[ast.AST]:
    if node is None:
        return []
    if isinstance(node, ast.Name) and node.id in env:
        return _seq_elts(env[node.id], {k: v for k, v in env.items() if k != node.id})
    if isinstance(node, (ast.List, ast.Tuple)):
        return list(node.elts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _seq_elts(node.left, env) + _seq_elts(node.right, env)
    return []


def _has_node_eval(elts: list[ast.AST]) -> bool:
    if not elts or not _is_node_expr(elts[0]):
        return False
    for el in elts[1:]:
        if isinstance(el, ast.Constant) and isinstance(el.value, str):
            if el.value in ('-', '--'):
                return False
            if el.value in ('-e', '--eval') or el.value.startswith('--eval='):
                return True
    return False


def _subprocess_elts(call: ast.Call, env: dict[str, ast.AST]) -> list[ast.AST]:
    fn = call.func
    if isinstance(fn, ast.Attribute):
        if fn.attr in SUBPROCESS_FUNCS and isinstance(fn.value, ast.Name) and fn.value.id == 'subprocess':
            cmd = call.args[0] if call.args else next((kw.value for kw in call.keywords if kw.arg == 'args'), None)
            return _seq_elts(cmd, env)
        if fn.attr == 'create_subprocess_exec':
            return list(call.args)
    elif isinstance(fn, ast.Name):
        if fn.id == 'Popen':
            cmd = call.args[0] if call.args else next((kw.value for kw in call.keywords if kw.arg == 'args'), None)
            return _seq_elts(cmd, env)
        if fn.id == 'create_subprocess_exec':
            return list(call.args)
    return []


def check_node_eval(rel: str, tree: ast.AST) -> list[str]:
    """Reject `node -e` / `--eval` subprocess launches in tests/test_*.py."""
    if not (rel.startswith('tests/test_') and rel.endswith('.py')):
        return []
    errors: list[str] = []

    def walk(node: ast.AST, env: dict[str, ast.AST]) -> None:
        local_env = dict(env)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Assign) and len(child.targets) == 1 and isinstance(child.targets[0], ast.Name):
                local_env[child.targets[0].id] = child.value
            elif isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name) and child.value is not None:
                local_env[child.target.id] = child.value
            if isinstance(child, ast.Call):
                if _has_node_eval(_subprocess_elts(child, local_env)):
                    errors.append(f'{rel}:{child.lineno}: use stdin (`node -`) instead of `node -e` / `--eval` (#1082)')
            walk(child, local_env)

    walk(tree, {})
    return errors


def tracked_files():
    """Repository-relative paths git tracks, or every file when this is not a checkout."""
    rc = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z'], capture_output=True, text=True)
    if rc.returncode == 0 and rc.stdout:
        return sorted(p for p in rc.stdout.split('\0') if p)
    return sorted(str(p.relative_to(ROOT)) for p in ROOT.rglob('*')
                  if p.is_file() and not SKIP & set(p.relative_to(ROOT).parts))


def main() -> int:
    counts = {'python': 0, 'shell': 0}
    errors = []
    for rel in tracked_files():
        path = ROOT / rel
        if not path.is_file() or (path.suffix not in ('.py', '.sh') and not rel.startswith(('kit/bin/','kit/orca-terminal/'))):
            continue
        text = path.read_text()
        first = text.splitlines()[0] if text else ''
        try:
            if path.suffix == '.py' or (first.startswith('#!') and 'python' in first):
                tree = ast.parse(text, filename=rel)
                counts['python'] += 1
                errors.extend(check_node_eval(rel, tree))
            elif path.suffix == '.sh' or (first.startswith('#!') and ('bash' in first or first == '#!/bin/sh')):
                subprocess.run(['bash', '-n', str(path)], check=True, capture_output=True)
                counts['shell'] += 1
            else:
                raise ValueError('unrecognized script language')
        except (SyntaxError, ValueError, subprocess.CalledProcessError) as e:
            errors.append(rel + ': ' + str(e))
    if errors:
        print('FAIL syntax: ' + str(len(errors)) + ' issue(s) found.')
        for line in errors:
            print('  ' + line)
        return 1
    print('PASS syntax: ' + str(counts['python']) + ' Python and ' + str(counts['shell']) + ' shell files parse.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
