"""Static AST guard forbidding Linux OWNER in GitHub repo names or identity checks (os#2 PR 7)."""
from __future__ import annotations

import ast
import pathlib
import unittest

import support  # noqa: F401
from support import ROOT

KIT_LIB = ROOT / 'kit/lib'


def _is_str_const(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _unwrap_str_norm(node: ast.AST) -> ast.AST:
    """Unwrap .lower() / .casefold() / .strip() calls on an expression."""
    while (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ('lower', 'casefold', 'strip')
        and not node.args
        and not node.keywords
    ):
        node = node.func.value
    return node


def _is_owner_expr(node: ast.AST) -> bool:
    """Return True if node directly references Linux OWNER (or .lower()/.casefold()/.strip() of it)."""
    inner = _unwrap_str_norm(node)
    if isinstance(inner, ast.Name) and inner.id == 'OWNER':
        return True
    if isinstance(inner, ast.Attribute) and inner.attr == 'OWNER':
        return True
    return False


def _flatten_add(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _flatten_add(node.left) + _flatten_add(node.right)
    return [node]


def _is_github_login_or_repo_owner(node: ast.AST, *, fn_name: str | None) -> bool:
    inner = _unwrap_str_norm(node)
    if isinstance(inner, ast.Name):
        if inner.id == 'login':
            return True
        if fn_name == 'gh_token' and inner.id == 'user':
            return True
    if (
        isinstance(inner, ast.Call)
        and isinstance(inner.func, ast.Attribute)
        and inner.func.attr == 'get'
        and inner.args
        and _is_str_const(inner.args[0])
        and inner.args[0].value == 'login'
    ):
        return True
    if isinstance(inner, ast.Subscript):
        if _is_str_const(inner.slice) and inner.slice.value == 'login':
            return True
        if (
            isinstance(inner.slice, ast.Constant)
            and inner.slice.value == 0
            and isinstance(inner.value, ast.Call)
            and isinstance(inner.value.func, ast.Attribute)
            and inner.value.func.attr == 'split'
            and inner.value.args
            and _is_str_const(inner.value.args[0])
            and inner.value.args[0].value == '/'
        ):
            return True
    return False


def _contains_owner_in_boolop(node: ast.AST) -> bool:
    if _is_owner_expr(node):
        return True
    if isinstance(node, ast.BoolOp):
        return any(_contains_owner_in_boolop(val) for val in node.values)
    return False


def _call_name(func: ast.AST) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def scan_source(source: str, label: str = '<memory>') -> list[tuple[str, int, str]]:
    """Return sorted unique (label, lineno, reason) violations for Linux OWNER in GitHub positions."""
    tree = ast.parse(source, filename=label)
    findings: set[tuple[str, int, str]] = set()

    def walk(node: ast.AST, fn_name: str | None = None) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_name = node.name

        # 1. f-strings joining OWNER with '/', '--', 'github.com/', or 'user:'
        if isinstance(node, ast.JoinedStr):
            vals = node.values
            for idx, part in enumerate(vals):
                if isinstance(part, ast.FormattedValue) and _is_owner_expr(part.value):
                    if idx + 1 < len(vals) and _is_str_const(vals[idx + 1]):
                        nxt = vals[idx + 1].value
                        if nxt.startswith('/') or nxt.startswith('--'):
                            findings.add((label, node.lineno, 'f-string joins Linux OWNER with repo/Pod separator'))
                    if idx > 0 and _is_str_const(vals[idx - 1]):
                        prv = vals[idx - 1].value
                        if prv.endswith('github.com/') or prv.endswith('user:'):
                            findings.add((label, node.lineno, 'f-string embeds Linux OWNER in GitHub URL/query'))

        # 2. '+' string concatenation joining OWNER with '/', '--', 'github.com/', or 'user:'
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            parts = _flatten_add(node)
            for idx, part in enumerate(parts):
                if _is_owner_expr(part):
                    if idx + 1 < len(parts) and _is_str_const(parts[idx + 1]):
                        nxt = parts[idx + 1].value
                        if nxt.startswith('/') or nxt.startswith('--'):
                            findings.add((label, node.lineno, 'string concat joins Linux OWNER with repo/Pod separator'))
                    if idx > 0 and _is_str_const(parts[idx - 1]):
                        prv = parts[idx - 1].value
                        if prv.endswith('github.com/') or prv.endswith('user:'):
                            findings.add((label, node.lineno, 'string concat embeds Linux OWNER in GitHub URL/query'))

        # 3. CLI list/tuple passing ['--owner', OWNER] (e.g. gh search issues --owner)
        if isinstance(node, (ast.List, ast.Tuple)):
            elts = node.elts
            for idx in range(len(elts) - 1):
                if _is_str_const(elts[idx]) and elts[idx].value == '--owner' and _is_owner_expr(elts[idx + 1]):
                    findings.add((label, node.lineno, 'CLI --owner flag uses Linux OWNER instead of GITHUB_USER'))

        # 4. GITHUB_OWNER = OWNER assignment
        if isinstance(node, ast.Assign) and _is_owner_expr(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == 'GITHUB_OWNER':
                    findings.add((label, node.lineno, 'GITHUB_OWNER assigned from Linux OWNER'))

        # 5. Calls: expected_identity=OWNER, age_waiting(..., owner=OWNER), identity(..., OWNER)
        if isinstance(node, ast.Call):
            callee = _call_name(node.func)
            for kw in node.keywords:
                if kw.arg == 'expected_identity' and _is_owner_expr(kw.value):
                    findings.add((label, node.lineno, 'expected_identity uses Linux OWNER'))
                if callee == 'age_waiting' and kw.arg == 'owner' and _is_owner_expr(kw.value):
                    findings.add((label, node.lineno, 'age_waiting owner uses Linux OWNER'))
            if callee == 'identity' and any(_contains_owner_in_boolop(arg) for arg in node.args):
                findings.add((label, node.lineno, 'GitHub identity() check uses Linux OWNER'))

        # 6. Comparisons between OWNER and a GitHub login or repo.split('/')[0] (or gh_token user)
        if isinstance(node, ast.Compare):
            sides = [node.left, *node.comparators]
            if any(_is_owner_expr(s) for s in sides) and any(
                _is_github_login_or_repo_owner(s, fn_name=fn_name) for s in sides
            ):
                findings.add((label, node.lineno, 'GitHub login/owner comparison uses Linux OWNER'))

        # 7. gh_token users - {OWNER}
        if (
            fn_name == 'gh_token'
            and isinstance(node, ast.BinOp)
            and isinstance(node.op, ast.Sub)
            and isinstance(node.left, ast.Name)
            and node.left.id == 'users'
            and isinstance(node.right, ast.Set)
            and any(_is_owner_expr(elt) for elt in node.right.elts)
        ):
            findings.add((label, node.lineno, 'gh_token users set check uses Linux OWNER'))

        for child in ast.iter_child_nodes(node):
            walk(child, fn_name)

    walk(tree)
    return sorted(findings)


class GithubUserStaticGuardTests(unittest.TestCase):
    def test_kit_lib_has_no_linux_owner_in_github_repo_or_identity_checks(self):
        py_files = sorted(KIT_LIB.rglob('*.py'))
        self.assertGreater(len(py_files), 20, 'expected kit/lib Python modules to scan')
        all_findings: list[str] = []
        for path in py_files:
            rel = str(path.relative_to(ROOT))
            for file_label, lineno, reason in scan_source(path.read_text(encoding='utf-8'), rel):
                all_findings.append(f'{file_label}:{lineno}: {reason}')
        self.assertEqual(all_findings, [], 'Forbidden Linux OWNER use in GitHub context:\n' + '\n'.join(all_findings))

    def test_guard_catches_synthetic_github_owner_violations(self):
        bad_snippets = [
            ("f-string repo slug", "slug = f'{c.OWNER}/os'\n"),
            ("f-string pod key", "key = f'{c.OWNER.lower()}--os'\n"),
            ("concat repo slug", "slug = c.OWNER + '/' + project\n"),
            ("removeprefix owner", "name = repo.removeprefix(c.OWNER + '/')\n"),
            ("concat pod key", "name = slug.removeprefix(c.OWNER + '--')\n"),
            ("github url", "url = f'https://github.com/{c.OWNER}/{project}/issues/1'\n"),
            ("github search query", "q = f'q=user:{c.OWNER} type:issue'\n"),
            ("gh search --owner", "cmd = ['gh', 'search', 'issues', '--owner', c.OWNER]\n"),
            ("GITHUB_OWNER alias", "GITHUB_OWNER = OWNER\n"),
            ("expected_identity kwarg", "Provider('github', expected_identity=OWNER)\n"),
            ("age_waiting owner kwarg", "age_waiting(repo, row, now, run=run, owner=core.OWNER, admitted=admitted, eligible=elig)\n"),
            ("login comparison", "bad = value.get('login') != c.OWNER\n"),
            ("policy login subscript", "bad = owner['login'] != c.OWNER\n"),
            ("repo split owner", "owned = repo.split('/')[0].casefold() == c.OWNER.casefold()\n"),
            ("identity fallback", "identity(token, op.get('owner') or om_core.OWNER)\n"),
            ("gh_token user check", "def gh_token(data):\n    return user != c.OWNER or users - {c.OWNER}\n"),
        ]
        for label, snippet in bad_snippets:
            with self.subTest(case=label):
                hits = scan_source(snippet, label)
                self.assertTrue(hits, f'Guard failed to catch synthetic violation: {label}: {snippet!r}')

    def test_guard_allows_legitimate_linux_owner_uses(self):
        good_snippets = [
            ("linux home path", "p = pathlib.Path('/home') / c.OWNER / '.cache'\n"),
            ("home relative f-string", "owner_rel = f'home/{c.OWNER}'\n"),
            ("pwd lookup", "uid = pwd.getpwnam(c.OWNER).pw_uid\n"),
            ("systemd uid flag", "args = ['--uid=' + OWNER, '--gid=' + OWNER]\n"),
            ("linux file owner kwarg", "chown(path, owner=c.OWNER, group=c.OWNER)\n"),
            ("github helper", "slug = c.owner_repo(project)\n"),
            ("github user f-string", "url = f'https://github.com/{c.GITHUB_USER}/{project}/issues/1'\n"),
            ("ssh root/owner check", "def check_ssh(user):\n    return user in ('root', c.OWNER)\n"),
        ]
        for label, snippet in good_snippets:
            with self.subTest(case=label):
                self.assertEqual(scan_source(snippet, label), [])


if __name__ == '__main__':
    unittest.main()
