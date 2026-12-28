"""Static AST guard forbidding Linux OWNER in GitHub repo names or identity checks (os#2 PR 7)."""
from __future__ import annotations

import ast
import unittest

import support  # noqa: F401
from support import ROOT

KIT_LIB = ROOT / 'kit/lib'
_GH_HOSTS_FNS = frozenset({'gh_token', '_gh_hosts_case_mismatch'})


def _is_str_const(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _unwrap_str_norm(node: ast.AST) -> ast.AST:
    """Unwrap .lower() / .casefold() / .strip() and re.escape(...) around an expression."""
    while isinstance(node, ast.Call):
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in ('lower', 'casefold', 'strip')
            and not node.args
            and not node.keywords
        ):
            node = node.func.value
            continue
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == 'escape'
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == 're'
            and len(node.args) == 1
            and not node.keywords
        ):
            node = node.args[0]
            continue
        break
    return node


def _is_owner_expr(node: ast.AST) -> bool:
    """Return True if node directly references Linux OWNER (or .lower()/.casefold()/.strip()/re.escape of it)."""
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


def _is_linux_home_prefix(text: str) -> bool:
    return text.endswith('/home/') or text == 'home/'


def _is_github_login_or_repo_owner(node: ast.AST, *, fn_name: str | None) -> bool:
    inner = _unwrap_str_norm(node)
    if isinstance(inner, ast.Name):
        if inner.id == 'login':
            return True
        if fn_name in _GH_HOSTS_FNS and inner.id == 'user':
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
                    prev_str = vals[idx - 1].value if idx > 0 and _is_str_const(vals[idx - 1]) else ''
                    if idx + 1 < len(vals) and _is_str_const(vals[idx + 1]):
                        nxt = vals[idx + 1].value
                        if nxt.startswith('--') or (nxt.startswith('/') and not _is_linux_home_prefix(prev_str)):
                            findings.add((label, node.lineno, 'f-string joins Linux OWNER with repo/Pod separator'))
                    if prev_str.endswith('github.com/') or prev_str.endswith('user:'):
                        findings.add((label, node.lineno, 'f-string embeds Linux OWNER in GitHub URL/query'))

        # 2. '+' string concatenation joining OWNER with '/', '--', 'github.com/', or 'user:'
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            parts = _flatten_add(node)
            for idx, part in enumerate(parts):
                if _is_owner_expr(part):
                    prev_str = parts[idx - 1].value if idx > 0 and _is_str_const(parts[idx - 1]) else ''
                    if idx + 1 < len(parts) and _is_str_const(parts[idx + 1]):
                        nxt = parts[idx + 1].value
                        if nxt.startswith('--') or (nxt.startswith('/') and not _is_linux_home_prefix(prev_str)):
                            findings.add((label, node.lineno, 'string concat joins Linux OWNER with repo/Pod separator'))
                    if prev_str.endswith('github.com/') or prev_str.endswith('user:'):
                        findings.add((label, node.lineno, 'string concat embeds Linux OWNER in GitHub URL/query'))

        # 3. CLI list/tuple passing ['--owner', OWNER] (e.g. gh search issues --owner)
        if isinstance(node, (ast.List, ast.Tuple)):
            elts = node.elts
            for idx in range(len(elts) - 1):
                if _is_str_const(elts[idx]) and elts[idx].value == '--owner' and _is_owner_expr(elts[idx + 1]):
                    findings.add((label, node.lineno, 'CLI --owner flag uses Linux OWNER instead of GITHUB_USER'))

        # 4. GITHUB_OWNER = OWNER or GITHUB_OWNER: str = OWNER assignment
        if isinstance(node, ast.Assign) and _is_owner_expr(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == 'GITHUB_OWNER':
                    findings.add((label, node.lineno, 'GITHUB_OWNER assigned from Linux OWNER'))
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == 'GITHUB_OWNER'
            and node.value is not None
            and _is_owner_expr(node.value)
        ):
            findings.add((label, node.lineno, 'GITHUB_OWNER assigned from Linux OWNER'))

        # 5. Calls: expected_identity=OWNER, age_waiting(..., owner=OWNER), identity(..., OWNER / owner=OWNER)
        if isinstance(node, ast.Call):
            callee = _call_name(node.func)
            for kw in node.keywords:
                if kw.arg == 'expected_identity' and _is_owner_expr(kw.value):
                    findings.add((label, node.lineno, 'expected_identity uses Linux OWNER'))
                if callee == 'age_waiting' and kw.arg == 'owner' and _is_owner_expr(kw.value):
                    findings.add((label, node.lineno, 'age_waiting owner uses Linux OWNER'))
                if callee == 'identity' and kw.arg == 'owner' and _contains_owner_in_boolop(kw.value):
                    findings.add((label, node.lineno, 'GitHub identity() check uses Linux OWNER'))
            if callee == 'identity' and any(_contains_owner_in_boolop(arg) for arg in node.args):
                findings.add((label, node.lineno, 'GitHub identity() check uses Linux OWNER'))

        # 6. Comparisons between OWNER and a GitHub login or repo.split('/')[0] (or gh hosts user)
        if isinstance(node, ast.Compare):
            sides = [node.left, *node.comparators]
            if any(_is_owner_expr(s) for s in sides) and any(
                _is_github_login_or_repo_owner(s, fn_name=fn_name) for s in sides
            ):
                findings.add((label, node.lineno, 'GitHub login/owner comparison uses Linux OWNER'))

        # 7. gh_token / _gh_hosts_case_mismatch users - {OWNER}
        if (
            fn_name in _GH_HOSTS_FNS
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
            ("f-string repo slug", "slug = f'{c.OWNER}/os'\n", 'f-string joins Linux OWNER'),
            ("f-string pod key", "key = f'{c.OWNER.lower()}--os'\n", 'f-string joins Linux OWNER'),
            ("concat repo slug", "slug = c.OWNER + '/' + project\n", 'string concat joins Linux OWNER'),
            ("regex escaped owner slug", "pat = re.escape(OWNER) + r'/[a-z]+'\n", 'string concat joins Linux OWNER'),
            ("removeprefix owner", "name = repo.removeprefix(c.OWNER + '/')\n", 'string concat joins Linux OWNER'),
            ("concat pod key", "name = slug.removeprefix(c.OWNER + '--')\n", 'string concat joins Linux OWNER'),
            ("github url f-string", "url = f'https://github.com/{c.OWNER}'\n", 'f-string embeds Linux OWNER'),
            ("github url concat", "url = 'https://github.com/' + c.OWNER\n", 'string concat embeds Linux OWNER'),
            ("github search query f-string", "q = f'q=user:{c.OWNER} type:issue'\n", 'f-string embeds Linux OWNER'),
            ("github search query concat", "q = 'q=user:' + c.OWNER\n", 'string concat embeds Linux OWNER'),
            ("gh search --owner", "cmd = ['gh', 'search', 'issues', '--owner', c.OWNER]\n", 'CLI --owner flag'),
            ("GITHUB_OWNER alias", "GITHUB_OWNER = OWNER\n", 'GITHUB_OWNER assigned'),
            ("GITHUB_OWNER annotated alias", "GITHUB_OWNER: str = OWNER\n", 'GITHUB_OWNER assigned'),
            ("expected_identity kwarg", "Provider('github', expected_identity=OWNER)\n", 'expected_identity'),
            ("age_waiting owner kwarg", "age_waiting(repo, row, now, run=run, owner=core.OWNER, admitted=admitted, eligible=elig)\n", 'age_waiting owner'),
            ("login comparison", "bad = value.get('login') != c.OWNER\n", 'GitHub login/owner comparison'),
            ("policy login subscript", "bad = owner['login'] != c.OWNER\n", 'GitHub login/owner comparison'),
            ("repo split owner", "owned = repo.split('/')[0].casefold() == c.OWNER.casefold()\n", 'GitHub login/owner comparison'),
            ("identity positional fallback", "identity(token, op.get('owner') or om_core.OWNER)\n", 'GitHub identity() check'),
            ("identity keyword fallback", "identity(token, owner=op.get('owner') or om_core.OWNER)\n", 'GitHub identity() check'),
            ("gh_token user check", "def gh_token(data):\n    return user != c.OWNER\n", 'GitHub login/owner comparison'),
            ("gh_token users set check", "def gh_token(data):\n    return bool(users - {c.OWNER})\n", 'gh_token users set check'),
            ("gh_hosts_case_mismatch check", "def _gh_hosts_case_mismatch(data):\n    return user != c.OWNER and user.casefold() == c.OWNER.casefold()\n", 'GitHub login/owner comparison'),
        ]
        for label, snippet, expected_reason in bad_snippets:
            with self.subTest(case=label):
                hits = scan_source(snippet, label)
                self.assertTrue(
                    any(expected_reason in reason for _, _, reason in hits),
                    f'Guard failed to catch synthetic violation ({expected_reason}): {label}: {hits!r}',
                )

    def test_guard_allows_legitimate_linux_owner_uses(self):
        good_snippets = [
            ("linux home path", "p = pathlib.Path('/home') / c.OWNER / '.cache'\n"),
            ("linux home f-string", "p = f'/home/{c.OWNER}/.cache'\n"),
            ("linux home concat", "p = '/home/' + c.OWNER + '/.cache'\n"),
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
