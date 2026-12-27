"""Pin inspection and release preparation. Publication requires the future PR workflow."""
from __future__ import annotations

import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import tempfile
import textwrap
import time

from ce_core import DEV_HOST, HOME, iso_now, run
from ce_delivery_policy import read_policy
from ce_dev.style import echo

from ce_dev.model import Refused
from ce_dev.registry import PINS_UNAVAILABLE

REPO = 'os'
TARGETS = ('main',)
PIN_FILE = 'kit/templates/toolchain.json'
NPM_DIR = 'kit/templates/npm-tools'
# The documents tests/test_docs.py::PinCitationTests holds to the pinned Orca release.
ORCA_CITATIONS = ('docs/reference/SOURCES.md', 'docs/agents/ORCA.md', 'docs/reference/COMMANDS.md')
# The document that cites the pinned Hermes release tag, re-cited when it moves.
HERMES_CITATIONS = ('docs/agents/HERMES.md',)
_POLICY = read_policy()
# The runner serializes whole-suite checks.
SUITE = f"--jobs {_POLICY['train_gate_jobs']} --chromium-jobs {_POLICY['train_chromium_jobs']}"
# Standard release gates on either target.
GATES = (('release manifest', [sys.executable, 'tools/verify-release.py']),
         ('static checks', ['bash', 'tests/run.sh', 'static']),
         ('test suite', ['bash', 'tests/run.sh', 'tests', *SUITE.split()]))
TOOL_NAMES = {'claude': 'Claude Code', 'vercel': 'Vercel CLI', 'codex': 'Codex CLI',
              'neonctl': 'Neon CLI', 'pnpm': 'pnpm', 'junie': 'Junie', 'agy': 'Antigravity CLI',
              'orca': 'Orca', 'oh-my-zsh': 'Oh My Zsh', 'node': 'Node.js', 'hermes': 'Hermes Agent', 'pod': 'Pod'}
# All gates together, once per attempt. It is the only limit: this row's unit runs without one (TRANSACTION_ROWS).
GATE_SECONDS = 3000
_SHA_RE = re.compile(r'[0-9a-f]{40}')
_IN_PROGRESS_GIT = ('MERGE_HEAD', 'REBASE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'BISECT_LOG',
                    'BISECT_START', 'rebase-merge', 'rebase-apply')
class TargetMoved(Exception):
    """The selected origin target moved forward after the fetch, so the push was not a fast-forward."""

    def __init__(self, target='main', new_target=None):
        super().__init__(target)
        self.target = target
        self.new_target = new_target or target


MainMoved = TargetMoved


class GateTimeout(ValueError):
    """A gate reached its time limit and was stopped with everything it had started."""


def git(root, *args, input=None, timeout=120):
    """Git as the calling owner, never waiting on prompts and never reading replacement objects."""
    p = run(['env', 'GIT_TERMINAL_PROMPT=0', 'GIT_NO_REPLACE_OBJECTS=1',
             'git', '--no-replace-objects', '-C', str(root), *args], check=False,
            timeout=timeout, input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return p.returncode, p.stdout, p.stderr


def must(root, *args, input=None, timeout=120) -> str:
    rc, out, err = git(root, *args, input=input, timeout=timeout)
    if rc:
        raise ValueError('git ' + ' '.join(args[:2]) + ' failed in ' + str(root) + ': '
                         + (err.strip() or out.strip() or 'exit ' + str(rc))[:300])
    return out


def short(value) -> str:
    from ce_machine_update import pin_display
    value = pin_display(value)
    return value[:12] if _SHA_RE.fullmatch(value) else value


def next_version(version: str, target: str = 'main') -> str:
    m = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)', version.strip())
    if not m:
        raise ValueError('origin/' + target + ' VERSION is not MAJOR.MINOR.PATCH: ' + repr(version.strip()))
    return '%s.%s.%d' % (m[1], m[2], int(m[3]) + 1)


def _write_json_atomic(path: pathlib.Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2) + '\n'
    fd, tmp_name = tempfile.mkstemp(prefix='.' + path.name + '.', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w') as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def verify_repo_integrity(root) -> None:
    """Refuse shallow clones, Git grafts, and Git replacement refs so ancestry and trees are real."""
    from ce_dev.model import Refused
    rc_sh, sh_out, sh_err = git(root, 'rev-parse', '--is-shallow-repository')
    if rc_sh != 0 or sh_out.strip() != 'false':
        raise Refused('Repository at ' + str(root) + ' is shallow or unreadable ('
                      + (sh_err.strip() or sh_out.strip() or 'exit ' + str(rc_sh))[:200]
                      + '); refusing to verify ancestry.')
    replace_prefixes = ['refs/replace']
    extra_replace = os.environ.get('GIT_REPLACE_REF_BASE', '').strip()
    if extra_replace and extra_replace not in replace_prefixes:
        replace_prefixes.append(extra_replace)
    for prefix in replace_prefixes:
        rc_rep, rep_out, rep_err = git(root, 'for-each-ref', '--', prefix)
        if rc_rep != 0:
            raise Refused('Cannot inspect Git replacement refs in ' + str(root) + ': '
                          + (rep_err.strip() or 'exit ' + str(rc_rep))[:200])
        if rep_out.strip():
            raise Refused('Repository at ' + str(root) + ' contains Git replacement refs under '
                          + prefix + '; refusing to read or publish altered objects.')
    rc_gr, gr_out, gr_err = git(root, 'rev-parse', '--git-path', 'info/grafts')
    if rc_gr != 0 or not gr_out.strip():
        raise Refused('Cannot inspect Git grafts path in ' + str(root) + ': '
                      + (gr_err.strip() or 'exit ' + str(rc_gr))[:200])
    graft_path = pathlib.Path(gr_out.strip())
    if not graft_path.is_absolute():
        graft_path = (pathlib.Path(root) / graft_path).resolve()
    if graft_path.exists():
        raise Refused('Repository at ' + str(root) + ' contains Git grafts (' + str(graft_path)
                      + '); refusing to verify ancestry.')
    env_graft = os.environ.get('GIT_GRAFT_FILE', '').strip()
    if env_graft and pathlib.Path(env_graft).exists():
        raise Refused('GIT_GRAFT_FILE (' + env_graft + ') is present; refusing to verify ancestry.')


def _check_no_url_rewrite(root, url: str) -> None:
    """Refuse url.<base>.insteadOf / pushInsteadOf rules that would redirect `url` elsewhere."""
    from ce_dev.model import Refused
    rc, out, err = git(root, 'config', '--null', '--get-regexp', r'^url\..*\.(push)?insteadof$')
    if rc == 1:
        return
    if rc != 0:
        raise Refused('Cannot inspect Git URL rewrite configuration: '
                      + (err.strip() or 'exit ' + str(rc))[:200])
    for entry in out.split('\0'):
        if not entry:
            continue
        key, sep, prefix = entry.partition('\n')
        if not sep or not prefix:
            continue
        lower = key.lower()
        if lower.endswith('.pushinsteadof'):
            base_url = key[4:-len('.pushinsteadof')]
            kind = 'pushInsteadOf'
        elif lower.endswith('.insteadof'):
            base_url = key[4:-len('.insteadof')]
            kind = 'insteadOf'
        else:
            continue
        if url.startswith(prefix):
            rewritten = base_url + url[len(prefix):]
            if rewritten != url:
                raise Refused('Git URL rewrite (' + kind + ') would redirect ' + url + ' to '
                              + rewritten + '; refusing mismatched publication authority.')


def resolve_origin_authority(root) -> str:
    """Resolve and bind origin to one exact authority URL for fetch, push and readback."""
    from ce_dev.model import Refused
    rc_m, m_out, _ = git(root, 'config', '--bool', '--get', 'remote.origin.mirror')
    if rc_m == 0 and m_out.strip() == 'true':
        raise Refused('remote.origin.mirror is enabled; refusing to publish pins to a mirror remote.')
    rc_f, f_out, f_err = git(root, 'remote', 'get-url', '--all', 'origin')
    if rc_f != 0:
        raise Refused('Cannot resolve origin fetch URL: '
                      + (f_err.strip() or f_out.strip() or 'exit ' + str(rc_f))[:200])
    fetch_urls = [line.strip() for line in f_out.splitlines() if line.strip()]
    rc_p, p_out, p_err = git(root, 'remote', 'get-url', '--push', '--all', 'origin')
    if rc_p != 0:
        raise Refused('Cannot resolve origin push URL: '
                      + (p_err.strip() or p_out.strip() or 'exit ' + str(rc_p))[:200])
    push_urls = [line.strip() for line in p_out.splitlines() if line.strip()]
    if len(fetch_urls) != 1 or len(push_urls) != 1:
        raise Refused('origin must resolve to exactly one fetch URL and one push URL (got '
                      + str(len(fetch_urls)) + ' fetch, ' + str(len(push_urls)) + ' push).')
    authority = fetch_urls[0]
    if push_urls[0] != authority:
        raise Refused('origin fetch URL (' + authority + ') and push URL (' + push_urls[0]
                      + ') disagree; refusing mismatched publication authority.')
    if authority.startswith('-'):
        raise Refused('Invalid origin authority URL: ' + repr(authority))
    _check_no_url_rewrite(root, authority)
    return authority


def _delete_snapshot_refs(root, snap_refs: dict[str, str]) -> None:
    for ref in snap_refs.values():
        git(root, 'update-ref', '--no-deref', '-d', ref)


def _fetch_authority_snapshot(root, authority: str) -> dict[str, str]:
    """Fetch origin main into an isolated per-call snapshot and return exact commit OIDs."""
    from ce_dev.model import Refused
    verify_repo_integrity(root)
    snap_id = secrets.token_hex(12)
    snap_refs = {name: 'refs/ce-pins-snap/' + snap_id + '/' + name for name in TARGETS}
    try:
        rc, out, err = git(
            root, 'fetch', '--no-tags', '--no-write-fetch-head', '--atomic', '--porcelain',
            '--', authority,
            '+refs/heads/main:' + snap_refs['main'],
            timeout=180,
        )
        if rc:
            raise Refused('Cannot fetch authoritative origin main refs: '
                          + (err.strip() or out.strip() or 'exit ' + str(rc))[:300])
        reported: dict[str, str] = {}
        for line in out.splitlines():
            parts = line.strip().split(None, 3)
            if len(parts) == 4 and _SHA_RE.fullmatch(parts[2]):
                reported[parts[3]] = parts[2]
        refs = {}
        for name in TARGETS:
            snap_ref = snap_refs[name]
            rc_v, sha, err_v = git(root, 'rev-parse', '--verify', '--quiet', snap_ref + '^{commit}')
            sha = sha.strip()
            if rc_v or not _SHA_RE.fullmatch(sha):
                raise Refused('Cannot verify authoritative origin/' + name + ' commit: '
                              + (err_v.strip() or 'missing or invalid commit ref')[:200])
            if snap_ref not in reported or reported[snap_ref] != sha:
                raise Refused('Authoritative fetch snapshot mismatch for origin/' + name + '.')
            rc_t, obj_type, _ = git(root, 'cat-file', '-t', sha)
            if rc_t or obj_type.strip() != 'commit':
                raise Refused('Authoritative origin/' + name + ' (' + sha[:12] + ') is not a commit object.')
            refs[name] = sha
        return refs
    finally:
        _delete_snapshot_refs(root, snap_refs)


def _select_target_with_authority(root, authority: str | None = None) -> tuple[str, str, str]:
    resolved = resolve_origin_authority(root)
    if authority is not None and resolved != authority:
        from ce_dev.model import Refused
        raise Refused('origin authority changed during preparation (' + authority + ' -> ' + resolved
                      + '); refusing to publish.')
    refs = _fetch_authority_snapshot(root, resolved)
    return 'main', refs['main'], resolved


def select_target(root) -> tuple[str, str]:
    """Fetch authoritative origin main refs into an isolated snapshot and select one target."""
    target, base, _ = _select_target_with_authority(root)
    return target, base


def update_offer(older, target: str = 'main') -> int:
    """An outdated machine takes the maintenance branch, never the publication branch."""
    from ce_manage import offer
    scope = {'orca' if p['path'] == ['orca'] else 'system' for p in older}
    flag = '--all' if len(scope) == 2 else '--' + next(iter(scope))
    echo('Installed tools are older than the reviewed pins on origin/' + target + ':')
    for pin in older:
        echo('  ' + label(pin) + ': installed ' + short(pin['candidate'])
             + '; reviewed ' + short(pin['reviewed']))
    if any(p['path'] == ['pod'] for p in older):
        echo('Pod remains blocked: --system does not upgrade Pod. Install the reviewed Pod bundle through '
             'its native installer, then rerun omctl host update pins. No update or pin release started.')
        return 1
    argv = ['sudo', 'omctl', 'host', 'update', 'apply', flag]
    echo('No pin release will be prepared. Update with: ' + ' '.join(argv))
    if not offer('Run this update now? Its existing confirmations still apply.', 'UPDATE'):
        return 1
    result = run(['omctl', 'host', 'update', 'plan', flag], check=False, timeout=None)
    if result.returncode:
        return result.returncode
    result = run(argv, check=False, timeout=None)
    if result.returncode == 0:
        echo('Update finished. Rerun omctl host update pins to inspect the installed versions again.')
    return result.returncode


def label(pin) -> str:
    from ce_machine_update import pin_label
    return pin_label(pin['path'])


def tool_changes(land) -> list:
    """One display row per tool, retaining distinct old and new values in input order."""
    tools = {}
    for pin in land:
        values = tools.setdefault(label(pin), {'reviewed': [], 'candidate': []})
        for key in values:
            if pin[key] not in values[key]:
                values[key].append(pin[key])
    return [(name, ' / '.join(short(value) for value in values['reviewed']),
             ' / '.join(short(value) for value in values['candidate'])) for name, values in tools.items()]


def changelog_entry(version, record, land, cited, orca, hermes_cited=(), hermes=None, target='main') -> str:
    from ce_core import local_time
    when = local_time(record.get('created_at'))
    lead = ('Live-verified rebuild pins. `omctl host update pins` read these versions from the '
            f'installed tools on {DEV_HOST} at ' + when + ' local time (installed release '
            + str(record.get('installed_release')) + '). Each changed version is newer than the '
            'reviewed pin on origin/' + target + '. This release changes no code.')
    lines = ['## ' + version + ' — ' + iso_now().date().isoformat(), '', textwrap.fill(lead, 96), '',
             '| Tool | Was | Now |', '| --- | --- | --- |']
    lines += ['| ' + name + ' | `' + was + '` | `' + now + '` |' for name, was, now in tool_changes(land)]
    if cited:
        lines += ['', textwrap.fill('The Orca release citations in ' + ', '.join('`' + c + '`' for c in cited)
                                    + ' now name `' + orca + '`. This command did not re-read the upstream '
                                    'documents they link.', 96)]
    if hermes_cited:
        lines += ['', textwrap.fill('The Hermes release citations in ' + ', '.join('`' + c + '`' for c in hermes_cited)
                                    + ' now name `' + str(hermes) + '`.', 96)]
    lines += ['', 'Landed by `omctl host update pins` from live observation `' + str(record.get('id')) + '`.', '']
    return '\n'.join(lines) + '\n'


def commit_message(version, record, land, base, target='main') -> str:
    from ce_core import local_time
    names = [TOOL_NAMES.get(name, name) + ' ' + now for name, _, now in tool_changes(land)]
    subject = 'Pin update ' + version + ': ' + (', '.join(names) if len(names) <= 3
                                                  else str(len(names)) + ' live-verified tool pins')
    gates_note = f'verify-release, tests/run.sh static and tests/run.sh tests {SUITE}'
    body = [f'Live-verified rebuild pins from {DEV_HOST}, landed by `omctl host update pins`.', '']
    body += ['- ' + '.'.join(p['path']) + ': ' + short(p['reviewed']) + ' -> ' + short(p['candidate']) for p in land]
    body += ['', textwrap.fill('Observed live by omctl host update pins at ' + local_time(record.get('created_at'))
                               + ' on installed release ' + str(record.get('installed_release'))
                               + ' (' + short(record.get('installed_commit') or 'unknown') + '), observation '
                               + str(record.get('id')) + '. Base: origin/' + target + ' ' + base[:12]
                               + '. Gates: ' + gates_note + ' passed.', 72)]
    return subject + '\n\n' + '\n'.join(body) + '\n'


def npm_lock_files(packages) -> dict:
    """The exact lock the installed npm tools came from, published with their versions; a set
    installed any other way has no lock to publish, so its versions are not published either."""
    import ce_machine_update as mu
    tree = mu.NPM_TREES / 'current'
    try:
        manifest, lock = (tree / 'package.json').read_text(), (tree / 'package-lock.json').read_text()
        complete = (tree / '.ce-complete').is_file()
    except OSError:
        manifest = lock = None
        complete = False
    problem = mu.npm_tree_problem()
    if problem is not None:
        # Not a version or provenance difference: the tree itself is not a complete locked install.
        raise ValueError('OS\'s npm tool tree is incomplete (' + problem + '); nothing will be published. '
                         'sudo omctl host update apply --only NPM_TOOL, where NPM_TOOL is one of '
                         + ', '.join(mu.NPM_NAMES) + ', rebuilds it from a fresh lock: that tool at its newest, every '
                         'other npm tool at the version it runs. A selection without an npm tool does not touch it. '
                         'Then publish again.')
    if not complete or manifest != mu.npm_manifest(packages):
        try:
            locked = json.loads(manifest)['dependencies'] if manifest else {}
        except (ValueError, KeyError, TypeError):
            locked = {}
        names = {package: name for name, package in mu.NPM_NAMES.items()}
        outside = sorted(names.get(p, p) + ' ' + v for p, v in packages.items() if locked.get(p) != v)
        raise ValueError('The installed npm tools were not installed from a lock for exactly these versions'
                         + (' (' + ', '.join(outside) + ' runs from outside OS\'s lock)' if outside else '')
                         + '; nothing will be published. A selected update of one npm tool brings every npm tool '
                         'into the lock: sudo omctl host update apply --only NPM_TOOL, where NPM_TOOL is one of '
                         + ', '.join(mu.NPM_NAMES) + ', updates that tool and keeps each other npm tool at the version '
                         'it runs. A selection without an npm tool does not touch the lock. Then publish again.')
    return {NPM_DIR + '/package.json': manifest, NPM_DIR + '/package-lock.json': lock}


def release_files(root, base, record, land, target='main') -> tuple[dict, list]:
    """{path: new text} for the pin release on `base`, and the Orca documents it re-cites."""
    from ce_machine_update import with_pins
    doc = json.loads(must(root, 'show', base + ':' + PIN_FILE))
    version = next_version(must(root, 'show', base + ':VERSION'), target=target)
    changelog = must(root, 'show', base + ':CHANGELOG.md')
    head = '# Changelog\n\n'
    if not changelog.startswith(head):
        raise ValueError('CHANGELOG.md on origin/' + target + ' does not start with "# Changelog"; not editing it blind.')
    files = {PIN_FILE: json.dumps(with_pins(doc, land), indent=2) + '\n', 'VERSION': version + '\n'}
    if any(pin['path'][0] == 'npm_packages' for pin in land):
        files.update(npm_lock_files(with_pins(doc, land)['npm_packages']))
    cited, orca, hermes_cited, hermes = [], None, [], None
    for pin in land:
        if pin['path'] == ['hermes']:
            hermes = pin['candidate']['tag']
            moves = [(pin['reviewed']['tag'], hermes),
                     ('v' + pin['reviewed']['version'], 'v' + pin['candidate']['version'])]
            for rel in HERMES_CITATIONS:
                rc, text, _ = git(root, 'show', base + ':' + rel)
                text = files.get(rel, text)
                if rc != 0:
                    continue
                for old, new in moves:
                    text = re.sub(r'(?<![\w.])' + re.escape(old) + r'(?![\w.])', new, text)
                if text != files.get(rel, git(root, 'show', base + ':' + rel)[1]):
                    files[rel] = text
                    hermes_cited.append(rel)
        if pin['path'] == ['orca']:
            orca, old = str(pin['candidate']), str(pin['reviewed'])
            pattern = re.compile(r'(?<![\w.])' + re.escape(old) + r'(?![\w.])')
            for rel in ORCA_CITATIONS:
                rc, text, _ = git(root, 'show', base + ':' + rel)
                text = files.get(rel, text)
                if rc == 0 and pattern.search(text):
                    files[rel] = pattern.sub(orca, text)
                    cited.append(rel)
    files['CHANGELOG.md'] = (head + changelog_entry(version, record, land, cited, orca, hermes_cited, hermes, target=target)
                             + '\n' + changelog[len(head):])
    return files, cited + [c for c in hermes_cited if c not in cited]


def run_gates(tree, log, target='main') -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + GATE_SECONDS
    with open(log, 'a') as out:
        for name, argv in GATES:
            out.write('$ ' + ' '.join(argv) + '\n'); out.flush()
            try:
                rc = run(argv, check=False, timeout=max(1, deadline - time.monotonic()), whole_tree=True, cwd=str(tree), stdout=out,
                         stderr=subprocess.STDOUT).returncode
            except subprocess.TimeoutExpired as error:
                raise GateTimeout('The checks may take ' + str(GATE_SECONDS // 60) + ' minutes together; the ' + name
                                  + ' did not finish in time and was stopped with everything it had started. Nothing '
                                  'was committed or pushed. Log: ' + str(log)) from error
            if rc:
                tail = log.read_text()[-1500:]
                raise ValueError('The ' + name + ' failed in ' + str(tree) + ' (exit ' + str(rc) + '); nothing '
                                 'was committed or pushed. Log: ' + str(log) + '\n' + tail)
            echo('✓ ' + name + ' passed')


def remove_attempt(root, tree, task, expected_oid: str) -> None:
    """Drop only this command's exact clean disposable worktree and branch at `expected_oid`."""
    import ce_worktree
    branch_ref = 'refs/heads/agent/' + task
    if not _SHA_RE.fullmatch(str(expected_oid)):
        raise ValueError('Refusing candidate cleanup without exact expected commit OID.')
    if git(root, 'symbolic-ref', '--quiet', branch_ref)[0] == 0:
        raise ValueError('Candidate branch ' + branch_ref + ' is a symbolic ref; preserving it.')
    rc_br, br_oid, _ = git(root, 'rev-parse', '--verify', '--quiet', branch_ref + '^{commit}')
    if rc_br or br_oid.strip() != expected_oid:
        raise ValueError('Candidate branch ' + branch_ref + ' moved away from ' + expected_oid[:12]
                         + '; preserving worktree and branch.')
    tree_path = pathlib.Path(tree)
    if tree_path.is_symlink():
        raise ValueError('Candidate worktree path ' + str(tree_path) + ' is a symlink; preserving it.')
    if tree_path.exists():
        porcelain = must(root, 'worktree', 'list', '--porcelain')
        resolved_tree = str(tree_path.resolve())
        matched = [w for w in ce_worktree.entries(porcelain)
                   if w.get('worktree') and pathlib.Path(str(w['worktree'])).resolve() == pathlib.Path(resolved_tree)]
        if len(matched) != 1 or matched[0].get('prunable') or matched[0].get('bare'):
            raise ValueError('Candidate worktree ' + str(tree_path) + ' is not a single valid registered worktree.')
        if matched[0].get('branch') != branch_ref or matched[0].get('HEAD') != expected_oid:
            raise ValueError('Candidate worktree ' + str(tree_path) + ' no longer matches ' + branch_ref
                             + ' at ' + expected_oid[:12] + '; preserving it.')
        rc_hs, hsym, _ = git(tree_path, 'symbolic-ref', '--quiet', 'HEAD')
        rc_ho, hoid, _ = git(tree_path, 'rev-parse', '--verify', '--quiet', 'HEAD^{commit}')
        if rc_hs or hsym.strip() != branch_ref or rc_ho or hoid.strip() != expected_oid:
            raise ValueError('Candidate worktree HEAD changed away from ' + expected_oid[:12] + '; preserving it.')
        rc_gd, gd_text, _ = git(tree_path, 'rev-parse', '--git-dir')
        if rc_gd or not gd_text.strip():
            raise ValueError('Cannot inspect git state of candidate worktree ' + str(tree_path) + '; preserving it.')
        wt_gd = pathlib.Path(gd_text.strip())
        if not wt_gd.is_absolute():
            wt_gd = (tree_path / wt_gd).resolve()
        active = [name for name in _IN_PROGRESS_GIT if (wt_gd / name).exists()]
        if active:
            raise ValueError('Candidate worktree ' + str(tree_path) + ' has an in-progress Git operation ('
                             + ', '.join(active) + '); preserving it.')
        rc_st, st_out, st_err = git(tree_path, 'status', '--porcelain', '--untracked-files=all')
        if rc_st or st_out.strip():
            raise ValueError('Candidate worktree ' + str(tree_path) + ' has uncommitted or untracked files'
                             + (': ' + st_err.strip()[:120] if rc_st else '') + '; preserving it.')
        cmd = ce_worktree.plan('remove', REPO, task)
        if cmd:
            ce_worktree.execute(cmd)
    # Delete the candidate branch strictly by CAS on exact expected_oid, never force-deleting a moved tip.
    rc_del, del_out, del_err = git(root, 'update-ref', '--no-deref', '-d', branch_ref, expected_oid)
    if rc_del:
        raise ValueError('Candidate branch ' + branch_ref + ' could not be removed at exact '
                         + expected_oid[:12] + ': ' + (del_err.strip() or del_out.strip() or 'exit ' + str(rc_del))[:200])


def remove_unfinished(root, tree, task, base, expected_tree) -> str:
    """After a gate's time limit: remove the prepared worktree while it still holds only what this command staged."""
    try:
        if (must(tree, 'rev-parse', '--verify', 'HEAD^{commit}').strip() != base
                or must(tree, 'diff', '--name-only').strip() or must(tree, 'write-tree').strip() != expected_tree
                or must(tree, 'ls-files', '--others', '--exclude-standard').strip()):
            raise ValueError('it no longer holds exactly what this command prepared.')
        must(tree, 'reset', '--hard', '--quiet', base)
        remove_attempt(root, tree, task, base)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return 'The prepared worktree ' + str(tree) + ' is kept: ' + str(error)
    return 'The prepared worktree is removed; rerun omctl host update pins.'


def selected_inputs(root, base=None, target=None):
    """Read-only candidate material: exact target, base, versions, artifact pins and generated diff.

    Changelog observation time is a template field; the publication records the real time.
    It is not used as a freshness check. Live versions and bytes are checked again before push.
    """
    import ce_toolchain, ce_machine_update, ce_kit
    verify_repo_integrity(root)
    if base is None or target is None:
        target, base = select_target(root)
    if target not in TARGETS:
        raise ValueError('Invalid pin target: ' + repr(target))
    doc = json.loads(must(root, 'show', base + ':' + PIN_FILE))
    observed, land, older, errors = ce_toolchain.inspect_pins(doc)
    fatal_errors = [err for err in errors if not ce_toolchain.is_tool_digest_error(err)]
    if older or fatal_errors or (errors and not land):
        raise ValueError('Pin candidates cannot be approved: older or unreadable installed versions.')
    installed = ce_kit.installed_release()
    record = {'id': ce_machine_update.candidate_id(land), 'created_at': None,
              'installed_release': installed.get('version'), 'installed_commit': installed.get('source_commit'),
              'pins': land, 'observed': observed, 'source': 'live inspection'}
    files, cited = release_files(root, base, record, land, target=target) if land else ({}, [])
    return {'target': target, 'base': base, 'record': record, 'files': files, 'citations': cited,
            'tools': ce_toolchain.pin_report(doc, observed, land, older, errors)}


def governed_plan():
    raise Refused(PINS_UNAVAILABLE)


def land_once(root, attempt, approved=None):
    raise Refused(PINS_UNAVAILABLE)


def main(argv=None, *, approved=None):
    raise Refused(PINS_UNAVAILABLE)


def _prepare_candidate(root, attempt, approved=None):
    """Retained for the future pull request workflow. No publication or remote writes."""
    import ce_worktree
    import ce_project_contract as contract
    from ce_dev.model import Refused
    from ce_install import unreviewed_changes
    changes = unreviewed_changes(root)
    if changes is None or changes:
        raise Refused('The canonical checkout at ' + str(root) + (' is not a Git checkout.' if changes is None else
                      ' has uncommitted changes:\n' + '\n'.join('  ' + c for c in changes[:5]))
                      + '\nThe canonical checkout must be clean before a pin release is prepared or fast-forwarded: '
                      'commit, stash or remove them, then rerun.')
    echo('Fetching origin as ' + str(HOME.name) + '...')
    target, base, authority = _select_target_with_authority(root)
    if approved is not None:
        if not isinstance(approved, dict) or approved.get('target') not in TARGETS:
            raise ValueError('Approved pin plan names no valid target (main); nothing published. Plan and approve again.')
        if approved.get('target') != target or selected_inputs(root, base, target=target) != approved:
            raise ValueError('Approved pin target, candidates or base changed; nothing published. Plan and approve again.')
    doc = json.loads(must(root, 'show', base + ':' + PIN_FILE))
    import ce_toolchain, ce_machine_update, ce_kit
    observed, land, older, errors = ce_toolchain.inspect_pins(doc)
    for row in ce_toolchain.pin_report(doc, observed, land, older, errors):
        echo('  ' + row['tool'] + ': ' + row['state'] + '; ' + row['reason'])
    if approved is not None and (observed != approved['record']['observed'] or land != approved['record']['pins']):
        raise ValueError('Approved pin observations changed; plan and approve again.')
    if older:
        if errors:
            echo('Other unreadable comparisons: ' + '; '.join(errors))
        return update_offer(older, target=target)
    fatal_errors = [err for err in errors if not ce_toolchain.is_tool_digest_error(err)]
    if fatal_errors:
        raise Refused('Cannot verify every installed pin; nothing will be published. ' + '; '.join(errors))
    if errors and not land:
        raise Refused('No verifiable pin to publish; blocked tool(s): ' + '; '.join(errors))
    if not land:
        echo('Nothing to land: installed tools match the reviewed pins on origin/' + target + ' (' + base[:12]
             + '). Install the kit release with sudo omctl host update apply if it is not installed yet.')
        return 0
    pod_in_land = any(pin['path'] == ['pod'] for pin in land)
    initial_pod_pin = None
    if doc.get('pod'):
        if pod_in_land or observed.get('pod') == doc['pod']['version']:
            initial_pod_pin = ce_machine_update.with_pins(doc, land)['pod']
        else:
            try:
                initial_pod = ce_toolchain.pod_material()
            except (OSError, ValueError) as error:
                raise Refused('Installed Pod material cannot be verified; nothing will be published. ' + str(error)) from error
            if initial_pod['version'] != observed.get('pod'):
                raise Refused('Installed Pod material changed during inspection; nothing will be published.')
            initial_pod_pin = {'version': initial_pod['version'], 'bundle_digest': initial_pod['bundle_digest']}
    installed = ce_kit.installed_release()
    record = {'id': ce_machine_update.candidate_id(land), 'created_at': iso_now().isoformat(),
              'installed_release': installed.get('version'), 'installed_commit': installed.get('source_commit'),
              'pins': land, 'observed': observed, 'source': 'live inspection'}
    task = 'pins-' + str(record['id'])
    tree = HOME / 'worktrees' / REPO / task
    log = HOME / 'evidence' / REPO / task / ('gates-' + str(attempt + 1) + '.log')
    if tree.exists() or git(root, 'show-ref', '--verify', '--quiet', 'refs/heads/agent/' + task)[0] == 0:
        raise Refused('A previous run for this observation left ' + str(tree) + ' (branch agent/' + task + '). '
                      'Its logs are under ' + str(log.parent) + '. Inspect its logs, then remove it with '
                      'omctl tasks remove ' + REPO + ' ' + task + ' apply and '
                      'git -C ' + str(root) + ' branch -D agent/' + task + ', then rerun.')
    files, cited = release_files(root, base, record, land, target=target)
    if approved is not None:
        material = {p: text for p, text in files.items() if p != 'CHANGELOG.md'}
        expected = {p: text for p, text in approved['files'].items() if p != 'CHANGELOG.md'}
        if material != expected or cited != approved['citations']:
            raise ValueError('Approved pin artifact bytes changed; plan and approve again.')
    version = files['VERSION'].strip()
    echo('Preparing pin release ' + version + ' on origin/' + target + ' ' + base[:12] + ':')
    for name, was, now in tool_changes(land):
        echo('  ' + name + ' ' + was + ' -> ' + now)
    cmd = ce_worktree.plan('add', REPO, task, base)
    contract.enforce(contract.WORKTREE_MUTATION)
    ce_worktree.execute(cmd)
    for rel, text in files.items():
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_text(text)
    must(tree, 'add', '--', *files)
    manifest = run([sys.executable, 'tools/make-manifest.py'], check=False, timeout=120, cwd=str(tree),
                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if manifest.returncode:
        raise ValueError('make-manifest failed in ' + str(tree) + ': ' + manifest.stdout.strip()[-400:])
    must(tree, 'add', '--', 'SHA256SUMS')
    # Seal the exact full staged tree (including SHA256SUMS) before gates run.
    if must(tree, 'rev-parse', '--verify', 'HEAD^{commit}').strip() != base:
        raise ValueError('Prepared worktree HEAD does not match selected base ' + base[:12] + '.')
    if must(tree, 'diff', '--name-only').strip() or must(tree, 'ls-files', '--others', '--exclude-standard').strip():
        raise ValueError('Prepared worktree in ' + str(tree) + ' has unstaged or untracked files before gates.')
    expected_tree = must(tree, 'write-tree').strip()
    if not _SHA_RE.fullmatch(expected_tree):
        raise ValueError('Cannot capture staged tree OID in ' + str(tree) + '.')
    staged_changed = set(must(tree, 'diff', '--cached', '--name-only', base).split())
    staged_wrong = [rel for rel, text in files.items() if must(tree, 'show', expected_tree + ':' + rel) != text]
    if staged_changed != set(files) | {'SHA256SUMS'} or staged_wrong:
        raise ValueError('Staged tree in ' + str(tree) + ' does not match the exact pin release before gates.')
    try:
        run_gates(tree, log)
    except GateTimeout as error:
        raise GateTimeout(str(error) + '\n' + remove_unfinished(root, tree, task, base, expected_tree)) from error
    # Verify gates neither altered HEAD, moved the staged tree (including SHA256SUMS), nor left dirt.
    verify_repo_integrity(root)
    if (must(tree, 'symbolic-ref', '--quiet', 'HEAD').strip() != 'refs/heads/agent/' + task
            or must(tree, 'rev-parse', '--verify', 'HEAD^{commit}').strip() != base):
        raise ValueError('The prepared commit in ' + str(tree) + ' is not exactly the pin release '
                         '(HEAD changed during gates). Nothing was pushed.')
    if must(tree, 'diff', '--name-only').strip() or must(tree, 'ls-files', '--others', '--exclude-standard').strip():
        raise ValueError('The prepared commit in ' + str(tree) + ' is not exactly the pin release '
                         '(unstaged or untracked files left by gates). Nothing was pushed.')
    if must(tree, 'write-tree').strip() != expected_tree:
        raise ValueError('The prepared commit in ' + str(tree) + ' is not exactly the pin release '
                         '(staged tree or SHA256SUMS changed during gates). Nothing was pushed.')
    must(tree, 'commit', '-q', '-F', '-', input=commit_message(version, record, land, base, target=target))
    commit = must(tree, 'rev-parse', '--verify', 'HEAD^{commit}').strip()
    parents = must(tree, 'rev-list', '--parents', '-n', '1', commit).strip().split()
    commit_tree = must(tree, 'rev-parse', '--verify', commit + '^{tree}').strip()
    changed = set(must(tree, 'diff', '--name-only', base, commit).split())
    wrong = [rel for rel, text in files.items() if must(tree, 'show', commit + ':' + rel) != text]
    if (parents != [commit, base] or commit_tree != expected_tree
            or changed != set(files) | {'SHA256SUMS'} or wrong or must(tree, 'status', '--porcelain').strip()):
        raise ValueError('The prepared commit in ' + str(tree) + ' is not exactly the pin release (changed: '
                         + ', '.join(sorted(changed)) + (('; differs: ' + ', '.join(wrong)) if wrong else '')
                         + '). Nothing was pushed.')
    if ce_toolchain.installed_versions() != observed:
        raise Refused('Installed tool versions changed during the gates; nothing was pushed. '
                      'The prepared worktree and logs are kept at ' + str(tree) + ' and ' + str(log) + '.')
    if initial_pod_pin is not None:
        try:
            ce_toolchain.verify_pod_pin(initial_pod_pin)
            if pod_in_land:
                ce_toolchain.verify_pod_published(initial_pod_pin)
        except (OSError, ValueError) as error:
            raise Refused('Installed Pod material changed during the gates; nothing was pushed. '
                          + str(error) + '. The prepared worktree and logs are kept at '
                          + str(tree) + ' and ' + str(log) + '.') from error
    # Every attempt (direct owner and governed) reselects fresh authoritative main after gates.
    fresh_target, fresh_base, _ = _select_target_with_authority(root, authority=authority)
    if approved is not None:
        if fresh_target != target or fresh_base != base or selected_inputs(root, base, target=target) != approved:
            raise ValueError('Approved pin target, base or artifacts changed during preparation; nothing published. '
                             'The prepared candidate is retained for inspection at ' + str(tree)
                             + ' (logs: ' + str(log) + '). Plan and approve again after inspecting.')
    elif fresh_target != target or fresh_base != base:
        if git(root, 'merge-base', '--is-ancestor', base, fresh_base)[0] != 0:
            raise Refused('origin/' + target + ' was rewound or replaced during preparation (' + base[:12]
                          + ' is not an ancestor of ' + fresh_base[:12] + '); refusing to retry automatically.')
        remove_attempt(root, tree, task, commit)
        raise TargetMoved(target, new_target=fresh_target)
    return tree, commit
