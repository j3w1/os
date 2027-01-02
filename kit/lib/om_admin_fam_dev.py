"""This machine: releases, maintenance, pins, restarts, previews, journals and reboot (family D).

Root steps run CE's own installed code in a om-govr unit. A release is installed only from a
protected copy of one exact commit on GitHub's main (om_kit), never from the checkout's working
tree, by the same command the owner runs: that copy's own `omctl host update apply --no-pull`.
Without a named commit the planner binds main's head: main moves only through reviewed pull
requests with passing checks. Only INSTALL (a release) or PACKAGES (maintenance) is pre-answered,
for that process alone; a hand-edited generated file (REPLACE) stops the run, because overwriting
the owner's edit is the owner's decision.

Orca maintenance (drain, resume, restart, update) is one operation in om_orca_maintenance: it holds new
Orca work, waits until nothing is busy and re-checks at the stop, so no typed word is pre-answered.
dev.reboot refuses while a release or package transaction runs, and its outcome is read back from the
boot id.
"""
from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import math
import os
import pathlib
import re
import signal
import subprocess
import time
import uuid

from om_admin_exec import StepError, dispatch
from om_admin_families import PlanError
from om_kit import RELEASE_REPO

PYTHON = '/usr/bin/python3'
REPO = RELEASE_REPO
SHA = re.compile(r'[0-9a-f]{40}\Z')
ISO_TS = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|([+-])(\d{2}):(\d{2}))\Z')
#: The confirmations an update step pre-answers. REPLACE (a hand-edited generated file) is the owner's.
PREANSWERABLE = frozenset({'INSTALL', 'PACKAGES'})
#: The child process: the protected copy's own entry point, with only the named words authorized.
APPLY = ('import sys; sys.path.insert(0, sys.argv[1] + "/kit/lib"); import om_manage; '
         'om_manage.authorize(*[w for w in sys.argv[2].split(",") if w]); '
         'from omctl.cli import run; sys.exit(run(sys.argv[3:]))')
SHOWN_PATHS = 400
TAIL = 600
JOURNAL_BYTES = 256 * 1024
STEP_ENV = {'PATH': '/usr/local/bin:/usr/bin', 'LANG': 'C.UTF-8', 'HOME': '/root'}


# ---------- running things ----------


def _run(argv, *, timeout, env=None, stdout=subprocess.PIPE):
    """Every command a step runs: no terminal, a fixed environment, bounded time."""
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.STDOUT, timeout=timeout,
                              env=env or STEP_ENV)
    except subprocess.TimeoutExpired:
        raise StepError('timeout', ' '.join(str(a) for a in argv[:6])[:120] + ' did not finish within '
                        + str(timeout) + ' s and was stopped.') from None


def _text(p) -> str:
    return (p.stdout or b'').decode('utf-8', 'replace')


def _tail(text, n=TAIL) -> str:
    from om_redact import sanitize
    return sanitize(text.strip()[-n:])[0]


def _show(unit, *props) -> dict:
    try:
        p = _run(['systemctl', 'show', unit, '--timestamp=unix', *('--property=' + x for x in props)], timeout=30)
    except StepError:
        return {}
    return dict(line.split('=', 1) for line in _text(p).splitlines() if '=' in line) if p.returncode == 0 else {}


def _timeout(cap_id) -> int | None:
    """Bound probes, but never kill an enclosing native transaction on a wrapper deadline."""
    import om_admin
    import om_admin_capabilities as caps
    return None if cap_id in om_admin.TRANSACTION_ROWS else max(60, om_admin.cap_timeout(caps.get(cap_id)) - 60)


def _entry(*words) -> list[str]:
    import om_core as c
    return [PYTHON, '-I', str(c.ENTRY), *words]


def _json(path) -> dict:
    try:
        value = json.loads(pathlib.Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _iso(value) -> float | None:
    import datetime as dt
    try:
        return dt.datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return None


def _since(op) -> float | None:
    """When the operation's last step started."""
    steps = op.get('steps') or []
    return _iso(steps[-1].get('started_at')) if steps else None


def _unix(value) -> float | None:
    m = re.fullmatch(r'@([0-9]+(?:\.[0-9]+)?)', str(value or '').strip())
    return float(m.group(1)) if m else None


def _var(name) -> pathlib.Path:
    import om_core as c
    return c.VAR / name


# ---------- what is installed, what a commit holds ----------

def installed_identity() -> dict:
    """The installed release by its root-owned record (never the checkout)."""
    import om_kit
    r = om_kit.installed_release()
    return {'version': r.get('version'), 'commit': r.get('source_commit'), 'tree': r.get('source_tree')}


def _unreadable():
    import om_protected_tree as pt
    return (pt.Unverified, OSError, ValueError, KeyError, UnicodeDecodeError, subprocess.TimeoutExpired)


def _objects(repo, ids) -> dict:
    import om_kit
    import om_protected_tree as pt
    return pt.fetch(repo, list(ids), None, om_kit._reader_root()) if ids else {}


def _entries(objects, oid, where) -> dict:
    import om_protected_tree as pt
    kind, data = objects[oid]
    if kind != 'tree':
        raise pt.Unverified(where + ' is not a tree')
    return {name: (mode, ident) for mode, name, ident in pt.tree_entries(data)}


def _commit_object(repo, commit) -> tuple[str, list[str]]:
    import om_protected_tree as pt
    kind, data = _objects(repo, [commit])[commit]
    if kind != 'commit':
        raise pt.Unverified(commit[:12] + ' is not a commit')
    return pt.commit_tree(data), pt.commit_parents(data)


def _parse_iso_timestamp(value) -> float:
    """Parse one strict RFC-3339/ISO-8601 timestamp with canonical Z or ±HH:MM (00-23:00-59) offset."""
    match = ISO_TS.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError('malformed ISO-8601 timestamp')
    if match.group(1) is not None:
        off_h, off_m = int(match.group(2)), int(match.group(3))
        if not (0 <= off_h <= 23 and 0 <= off_m <= 59):
            raise ValueError('timezone offset out of range')
    stamp = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('timestamp missing timezone')
    ts = stamp.timestamp()
    if not math.isfinite(ts):
        raise ValueError('non-finite timestamp')
    return ts


def ship_proposal_binding(candidate_sha) -> dict:
    """Seal a verified published release (release hosts) or the main base / exact merge (checkout hosts)."""
    import om_kit
    if not isinstance(candidate_sha, str) or not SHA.fullmatch(candidate_sha):
        raise PlanError('ship_candidate', 'A release ship card requires a full 40-hex candidate commit SHA.')
    if om_kit.release_host():
        out = release_facts(candidate_sha)
        plan = out['plan']
        if out['github_main'] is not True:
            raise PlanError('not_github_main', plan['commit'][:12] + ' is not on GitHub\'s main ('
                            + (out['main'][:12] if out['main'] else 'GitHub could not answer')
                            + '); no ship card was created.')
        if plan['installed'].get('commit') == plan['commit']:
            raise PlanError('current', 'OS ' + str(plan['version']) + ' at ' + plan['commit'][:12] + ' is already installed.')
        rel = plan['release']
        return {'repo': REPO, 'tag': rel['tag'], 'commit': rel['commit'],
                'archive_sha256': rel['archive_sha256'], 'manifest_digest': plan['manifest_digest']}
    checkout = om_kit.source_root()
    try:
        base_sha = om_kit.github_main()
    except ValueError as e:
        raise PlanError('github', 'GitHub\'s main could not be read (' + str(e)[:160] + '); no ship card was created.') from None
    if not SHA.fullmatch(str(base_sha)):
        raise PlanError('github', 'GitHub\'s main did not return a full commit SHA; no ship card was created.')
    if candidate_sha == base_sha:
        raise PlanError('ship_same_commit', 'Candidate ' + candidate_sha[:12] + ' is already GitHub\'s main; nothing to ship.')

    def verify_commits():
        main_tree, parents = _commit_object(checkout, base_sha)
        candidate_tree, _ = _commit_object(checkout, candidate_sha)
        return main_tree, parents, candidate_tree

    try:
        main_tree, parents, candidate_tree = verify_commits()
    except _unreadable() as first:
        try:
            fetch_main(checkout)
            main_tree, parents, candidate_tree = verify_commits()
        except (PlanError, *_unreadable()):
            raise PlanError('commit_unreadable', 'Cannot read verified Git commits for candidate ' + candidate_sha[:12]
                            + ' and base ' + base_sha[:12] + ' (' + str(first)[:120] + ').') from None
    if len(parents) == 2 and parents[1] == candidate_sha:
        if main_tree != candidate_tree:
            raise PlanError('merge_tree_mismatch', base_sha[:12] + ' tree differs from release head '
                            + candidate_sha[:12] + '; no ship card was created.')
        return {'repo': REPO, 'candidate': candidate_sha, 'base': parents[0], 'merge': base_sha}
    return {'repo': REPO, 'candidate': candidate_sha, 'base': base_sha}


def merged_release_pr(sha) -> dict:
    """Verify the single closed, merged non-fork PR into main of j3w1/os for merge commit `sha`."""
    import om_kit
    repo = om_kit.UPSTREAM.split('github.com/', 1)[1]
    gh_api = lambda *words: _read(om_kit.owner_net_argv(['/usr/bin/gh', 'api', *words]), timeout=90)
    try:
        listed = gh_api('--paginate', '--slurp', '-H', 'Accept: application/vnd.github+json',
                        'repos/' + repo + '/commits/' + sha + '/pulls?per_page=100')
    except PlanError:
        raise PlanError('pr_unreadable', 'GitHub pull requests for ' + sha[:12] + ' could not be read.') from None
    if listed.returncode:
        raise PlanError('pr_unreadable', 'GitHub pull requests for ' + sha[:12] + ' could not be read.')
    try:
        pages = json.loads(_text(listed))
    except (ValueError, RecursionError):
        raise PlanError('pr_unreadable', 'GitHub returned malformed pull request JSON for ' + sha[:12] + '.') from None
    if not isinstance(pages, list) or not pages or not all(isinstance(page, list) for page in pages):
        raise PlanError('pr_unreadable', 'GitHub returned an incomplete or unexpected pull request list for ' + sha[:12] + '.')
    pulls = [pr for page in pages for pr in page]
    if any(not isinstance(pr, dict) for pr in pulls):
        raise PlanError('pr_unreadable', 'GitHub returned an unexpected pull request entry for ' + sha[:12] + '.')
    matches = {}
    for pr in pulls:
        if pr.get('merge_commit_sha') == sha:
            num = pr.get('number')
            if type(num) is not int or num <= 0:
                raise PlanError('pr_unreadable', 'GitHub returned a malformed matching pull request for ' + sha[:12] + '.')
            matches[num] = pr
    if not matches:
        raise PlanError('pr_missing', sha[:12] + ' has no merged release pull request in ' + repo + '.')
    if len(matches) != 1:
        raise PlanError('pr_ambiguous', sha[:12] + ' matched multiple pull requests in ' + repo + '.')
    number = next(iter(matches))
    try:
        detail = gh_api('-H', 'Accept: application/vnd.github+json', 'repos/' + repo + '/pulls/' + str(number))
    except PlanError:
        raise PlanError('pr_unreadable', 'GitHub pull request #' + str(number) + ' could not be read.') from None
    if detail.returncode:
        raise PlanError('pr_unreadable', 'GitHub pull request #' + str(number) + ' could not be read.')
    try:
        pr = json.loads(_text(detail))
    except (ValueError, RecursionError):
        raise PlanError('pr_unreadable', 'GitHub pull request #' + str(number) + ' returned malformed JSON.') from None
    base = pr.get('base') if isinstance(pr, dict) else None
    head = pr.get('head') if isinstance(pr, dict) else None
    base_repo = base.get('repo') if isinstance(base, dict) else None
    head_repo = head.get('repo') if isinstance(head, dict) else None
    if (not isinstance(pr, dict) or type(pr.get('number')) is not int or pr.get('number') != number
            or pr.get('state') != 'closed' or pr.get('merged') is not True
            or pr.get('merge_commit_sha') != sha
            or not isinstance(base, dict) or base.get('ref') != 'main'
            or not isinstance(base_repo, dict) or base_repo.get('full_name') != repo
            or not isinstance(head, dict) or not isinstance(head_repo, dict) or head_repo.get('full_name') != repo
            or not isinstance(head.get('sha'), str) or not SHA.fullmatch(head['sha'])):
        raise PlanError('pr_mismatch', 'Pull request #' + str(number) + ' is not a merged ' + repo + ' main release PR for ' + sha[:12] + '.')
    try:
        _parse_iso_timestamp(pr.get('merged_at'))
    except ValueError:
        raise PlanError('pr_mismatch', 'Pull request #' + str(number) + ' has a malformed merged_at timestamp.') from None
    return {'number': number, 'head_sha': head['sha'], 'merge_commit_sha': sha, 'base_ref': 'main',
            'merged_at': pr['merged_at']}


def verify_ship_merge(checkout, merge_sha, ship_binding, *, pr_reader=None) -> dict:
    """Verify the merged PR, approval order and exact two-parent Git ancestry.

    Parents of `merge_sha` must be exactly `[approved_base, approved_release_head]` with `tree(merge) == tree(head)`,
    where the release head must be exactly the approved candidate.
    A card issued after merge binds that exact merge and its direct PR head for install only.
    """
    answered_at = ship_binding.get('answered_at') if isinstance(ship_binding, dict) else None
    answer_date = ship_binding.get('answer_date') if isinstance(ship_binding, dict) else None
    if (not isinstance(ship_binding, dict) or ship_binding.get('repo') != REPO
            or not isinstance(ship_binding.get('base'), str) or not SHA.fullmatch(ship_binding['base'])
            or not isinstance(ship_binding.get('candidate'), str) or not SHA.fullmatch(ship_binding['candidate'])
            or ship_binding['base'] == ship_binding['candidate']
            or type(answered_at) not in (int, float) or not math.isfinite(answered_at) or answered_at <= 0
            or type(answer_date) is not int or answer_date <= 0
            or not isinstance(merge_sha, str) or not SHA.fullmatch(merge_sha)):
        raise PlanError('ship_binding', 'Malformed release ship binding or merge commit SHA.')
    base_sha, candidate_sha = ship_binding['base'], ship_binding['candidate']
    already_merged = 'merge' in ship_binding
    if already_merged and ship_binding['merge'] != merge_sha:
        raise PlanError('merge_mismatch', 'This Ship it card names a different merged main commit; use the exact SHA on the card.')
    try:
        merge_tree, parents = _commit_object(checkout, merge_sha)
    except _unreadable() as e:
        raise PlanError('commit_unreadable', merge_sha[:12] + ' cannot be verified from Git objects: ' + str(e)[:140]) from None
    if len(parents) != 2:
        raise PlanError('merge_parents', merge_sha[:12] + ' is not a two-parent merge commit (found '
                        + str(len(parents)) + ' parents).')
    if parents[0] != base_sha:
        raise PlanError('base_mismatch', merge_sha[:12] + ' first parent ' + parents[0][:12]
                        + ' does not match approved main base ' + base_sha[:12] + '; a moved base requires a new card.')
    head_sha = parents[1]
    if head_sha != candidate_sha:
        raise PlanError('head_mismatch', 'The merged main commit does not have the approved candidate as its second parent.')
    try:
        head_tree, _ = _commit_object(checkout, head_sha)
    except _unreadable() as e:
        raise PlanError('commit_unreadable', head_sha[:12] + ' cannot be verified from Git objects: ' + str(e)[:140]) from None
    if merge_tree != head_tree:
        raise PlanError('merge_tree_mismatch', merge_sha[:12] + ' tree differs from release head ' + head_sha[:12] + '.')
    pr = (pr_reader or merged_release_pr)(merge_sha)
    if (not isinstance(pr, dict) or pr.get('merge_commit_sha') != merge_sha
            or pr.get('head_sha') != head_sha or type(pr.get('number')) is not int or pr['number'] <= 0):
        raise PlanError('pr_mismatch', 'Merged release PR does not match merge ' + merge_sha[:12]
                        + ' and release head ' + head_sha[:12] + '.')
    try:
        merged_ts = _parse_iso_timestamp(pr.get('merged_at'))
    except ValueError:
        raise PlanError('pr_order', 'Merged release PR #' + str(pr['number']) + ' has a malformed merged_at timestamp.') from None
    if already_merged and (merged_ts > answered_at or merged_ts > answer_date):
        raise PlanError('pr_order', 'Pull request #' + str(pr['number']) + ' merged_at (' + pr['merged_at']
                        + ') is later than the authenticated approval to install the merged release.')
    if not already_merged and not (merged_ts > answered_at and merged_ts >= answer_date + 1):
        raise PlanError('pr_order', 'Pull request #' + str(pr['number']) + ' merged_at (' + pr['merged_at']
                        + ') does not strictly follow the authenticated Ship it approval.')
    return {'repo': REPO, 'base': base_sha, 'candidate': candidate_sha, 'head': head_sha,
            'pr': pr['number'], 'merged_at': pr['merged_at']}


def verify_ship_release(plan, ship_binding) -> dict:
    """Verify a published-release ship card binding against the freshly verified release plan."""
    import om_core as c
    import om_decisions as decisions
    import om_kit

    answered_at = ship_binding.get('answered_at') if isinstance(ship_binding, dict) else None
    answer_date = ship_binding.get('answer_date') if isinstance(ship_binding, dict) else None
    if not isinstance(ship_binding, dict) or not isinstance(plan, dict) or not isinstance(plan.get('release'), dict):
        raise PlanError('ship_binding', 'Malformed published-release ship binding or release plan.')
    keys = set(ship_binding) - {'id'}
    expected_keys = decisions.SHIP_RELEASE_BINDING_FIELDS | {'answered_at', 'answer_date'}
    if keys != expected_keys:
        if {'base', 'candidate'} <= set(ship_binding):
            raise PlanError('ship_binding', 'This Ship it card uses the old checkout format and does not bind a '
                            'published release tag, archive checksum and manifest; ask for a new install card.')
        raise PlanError('ship_binding', 'Malformed published-release ship binding.')
    if (ship_binding.get('repo') != REPO
            or not isinstance(ship_binding.get('tag'), str)
            or not om_kit.RELEASE_TAG_RE.fullmatch(ship_binding['tag'])
            or not isinstance(ship_binding.get('commit'), str) or not SHA.fullmatch(ship_binding['commit'])
            or not isinstance(ship_binding.get('archive_sha256'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', ship_binding['archive_sha256'])
            or not isinstance(ship_binding.get('manifest_digest'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', ship_binding['manifest_digest'])
            or type(answered_at) not in (int, float) or not math.isfinite(answered_at) or answered_at <= 0
            or type(answer_date) is not int or answer_date <= 0):
        raise PlanError('ship_binding', 'Malformed published-release ship binding.')
    rel = plan['release']
    if rel.get('tag') != ship_binding['tag']:
        raise PlanError('tag_mismatch', 'The published release tag does not match this Ship it card.')
    if plan.get('commit') != ship_binding['commit'] or rel.get('commit') != ship_binding['commit']:
        raise PlanError('commit_mismatch', 'The published release commit does not match this Ship it card.')
    if rel.get('archive_sha256') != ship_binding['archive_sha256']:
        raise PlanError('archive_mismatch', 'The published release archive checksum does not match this Ship it card.')
    if plan.get('manifest_digest') != ship_binding['manifest_digest']:
        raise PlanError('manifest_mismatch', 'The published release manifest does not match this Ship it card.')
    installed_ver = (plan.get('installed') or {}).get('version')
    inst_key, target_key = c.os_version_key(installed_ver), c.os_version_key(plan.get('version'))
    if inst_key and (not target_key or target_key < inst_key):
        raise PlanError('downgrade', 'Refusing to install an older OS release via ship card.')
    return {'repo': REPO, 'tag': ship_binding['tag'], 'commit': ship_binding['commit'],
            'archive_sha256': ship_binding['archive_sha256'], 'manifest_digest': ship_binding['manifest_digest']}


def _commit_tree(repo, commit) -> str:
    import om_protected_tree as pt
    kind, data = _objects(repo, [commit])[commit]
    if kind != 'commit':
        raise pt.Unverified(commit[:12] + ' is not a commit')
    return pt.commit_tree(data)


def tree_diff(repo, old_tree, new_tree) -> list[dict]:
    """`git diff-tree -r --raw` records between two trees, from verified objects, without git's
    configuration and without rename detection: a rename is a delete and an add, which the
    classifier never judges more mildly. Only subtrees that differ are read."""
    records, level = [], [('', old_tree, new_tree)]
    while level:
        got = _objects(repo, sorted({t for _, a, b in level for t in (a, b) if t}))
        following = []
        for prefix, a, b in level:
            old = _entries(got, a, prefix or 'the old root') if a else {}
            new = _entries(got, b, prefix or 'the new root') if b else {}
            for name in sorted(set(old) | set(new)):
                (om, oo), (nm, no) = old.get(name, ('000000', None)), new.get(name, ('000000', None))
                if (om, oo) == (nm, no):
                    continue
                path, old_dir, new_dir = prefix + name, om == '40000', nm == '40000'
                if old_dir or new_dir:
                    following.append((path + '/', oo if old_dir else None, no if new_dir else None))
                was = (om, oo) if oo and not old_dir else ('000000', None)
                now = (nm, no) if no and not new_dir else ('000000', None)
                if was[1] or now[1]:
                    status = 'A' if not was[1] else 'D' if not now[1] else 'M'
                    records.append({'status': status, 'old_mode': was[0], 'new_mode': now[0], 'path': path,
                                    'old_path': None})
        level = following
    return records


VERSION_TEXT = re.compile(r'[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(?:[-+][0-9A-Za-z.-]{1,32})?\Z')


def release_plan_of(checkout, commit) -> dict:
    """Which commit, over which installed release, path by path: from verified objects and root-owned
    code, with no network. The owner's terminal shows it too (om_kit)."""
    import om_protected_tree as pt
    try:
        new_tree = _commit_tree(checkout, commit)
        mode, blob = _entries(_objects(checkout, [new_tree]), new_tree, 'the commit\'s tree').get('VERSION', (None, None))
        if mode not in ('100644', '100755'):
            raise pt.Unverified('the commit has no VERSION file')
        version = _objects(checkout, [blob])[blob][1].decode('utf-8').strip()
        if not VERSION_TEXT.fullmatch(version):
            raise pt.Unverified('VERSION is not a version number')
    except _unreadable() as e:
        raise PlanError('commit_unreadable', commit[:12] + ' cannot be read from ' + str(checkout) + ' ('
                        + str(e)[:160] + '); fetch it there first.')
    installed, why = installed_identity(), None
    try:
        if not SHA.fullmatch(str(installed['commit'])):
            raise pt.Unverified('the installed release names no commit')
        old_tree = _commit_tree(checkout, installed['commit'])
        if installed['tree'] and installed['tree'] != old_tree:
            raise pt.Unverified('the installed record names another tree than its commit')
        paths = tree_diff(checkout, old_tree, new_tree)
    except _unreadable() as e:
        paths, why = [], 'no diff: ' + str(e)[:200]
    return {'commit': commit, 'version': version, 'installed': installed, 'paths': paths, 'diff_error': why}


def release_identity(commit) -> dict:
    """{version, manifest_digest} of one commit, from verified objects in the canonical checkout (fetched
    once when it is not there yet): its VERSION and the sha256 of its SHA256SUMS, which is what an
    install records as manifest_digest (om_install.release_record)."""
    import hashlib
    import om_kit
    import om_protected_tree as pt
    checkout = om_kit.source_root()

    def read():
        tree = _commit_tree(checkout, commit)
        entries = _entries(_objects(checkout, [tree]), tree, 'the commit\'s tree')
        files = {}
        for name in ('VERSION', 'SHA256SUMS'):
            mode, blob = entries.get(name, (None, None))
            if mode not in ('100644', '100755'):
                raise pt.Unverified('the commit has no ' + name + ' file')
            files[name] = _objects(checkout, [blob])[blob][1]
        version = files['VERSION'].decode('utf-8').strip()
        if not VERSION_TEXT.fullmatch(version):
            raise pt.Unverified('VERSION is not a version number')
        return {'version': version, 'manifest_digest': hashlib.sha256(files['SHA256SUMS']).hexdigest()}
    try:
        return read()
    except _unreadable() as first:
        try:
            fetch_main(checkout)
            return read()
        except (PlanError, *_unreadable()):
            raise PlanError('commit_unreadable', commit[:12] + ' cannot be read from ' + str(checkout) + ' ('
                            + str(first)[:160] + '); fetch it there first.') from None


def _read(argv, *, timeout) -> subprocess.CompletedProcess:
    """A planner's read in its own unit (om_kit.owner_net_argv): stdout kept apart from stderr."""
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                              env={'PATH': '/usr/local/bin:/usr/bin', 'LANG': 'C.UTF-8', 'HOME': '/root'})
    except subprocess.TimeoutExpired:
        raise PlanError('timeout', ' '.join(str(a) for a in argv[-6:])[:120] + ' did not finish within '
                        + str(timeout) + ' s.') from None


def fetch_main(checkout) -> None:
    """GitHub's main into the canonical checkout's origin/main, in the owner's own confined unit (the
    planner runs in the broker, which has no network and cannot become the owner): remote-tracking ref
    only, never the working tree. What it fetched is verified object by object before anything uses it."""
    import om_kit
    p = _read(om_kit.fetch_argv(checkout), timeout=150)
    if p.returncode:
        raise PlanError('fetch', 'origin/main could not be fetched into ' + str(checkout) + ': '
                        + _tail((p.stderr or b'').decode('utf-8', 'replace'))[-160:])


def release_facts(sha=None, *, tag=None) -> dict:
    """The data plan of one release install: which commit, over which installed release, path by
    path, and whether GitHub names it on main. Root-owned code over verified objects; nothing of the
    candidate runs before it is installed."""
    import om_admin_store as st
    import om_kit
    if om_kit.release_host():
        import om_install
        try:
            with om_kit.verified_release(tag, commit=sha, admission=True) as record:
                paths = om_install.changed_paths(pathlib.Path(record['path']) / 'kit')
                release = {key: record[key] for key in ('tag', 'version', 'commit', 'archive_name', 'archive_sha256')}
                plan = dict(commit=record['commit'], version=record['version'], installed=installed_identity(),
                            release=release, manifest_digest=record['manifest_digest'],
                            source_tree=record['source_tree'], diff_error=None,
                            paths=[dict(status=status, path=path) for status, entries in paths.items() for path in entries])
            main = om_kit.release_ref('heads/main')
            on_main = om_kit.commit_on_main(plan['commit'], main=main)
        except (OSError, ValueError) as exc:
            raise PlanError('github', 'Release not checked: ' + str(exc)[:200]) from None
        return dict(plan=plan, plan_digest=st.digest(plan), github_main=on_main,
                    main=main, main_error=None)
    checkout = om_kit.source_root()
    try:
        main, main_error = om_kit.github_main(), None
    except ValueError as e:
        main, main_error = None, str(e)
    commit = sha or main
    if not commit:
        raise PlanError('github', 'GitHub\'s main could not be read (' + str(main_error)[:160] + '); name the commit.')
    try:
        plan = release_plan_of(checkout, commit)
    except PlanError as e:
        if e.code not in ('commit_missing', 'commit_unreadable'):
            raise
        try:
            fetch_main(checkout)           # the commit is on GitHub but not fetched here yet
        except PlanError:
            raise e from None
        plan = release_plan_of(checkout, commit)
    return {'plan': plan, 'plan_digest': st.digest(plan), 'github_main': (main == commit) if main else None,
            'main': main, 'main_error': main_error}


def maintenance_facts(only=None) -> dict:
    """The data plan of --system maintenance: over which installed release, which declared
    packages, the exact package artifacts, tools, dependency lock and Hermes build selection.
    Fresh mirror metadata is isolated; governed apply never refreshes the live sync database."""
    import om_admin_store as st
    import om_core as c
    import om_inventory
    import om_maintenance_inputs
    try:
        selected = om_maintenance_inputs.select(c.INSTALLED, only) if only else om_maintenance_inputs.select(c.INSTALLED)
    except (OSError, ValueError) as e:
        raise PlanError('inputs', 'Exact maintenance inputs could not be selected: ' + str(e)[:200]) from None
    package_inputs = selected.get('packages')
    if not only and (not isinstance(package_inputs, dict) or not isinstance(package_inputs.get('transaction'), list)):
        raise PlanError('inputs', 'Exact maintenance input has no verified package transaction.')
    plan = {'scope': 'system', 'installed': installed_identity(), 'packages': sorted(om_inventory.packages('dev')),
            'upgrades': [] if only else [' '.join(row[:2]) for row in package_inputs['transaction']],
            'selected': selected, **({'only': sorted(only)} if only else {})}
    if (selected.get('packages') or {}).get('snapshot'):
        plan['package_source'] = 'fresh isolated mirror snapshot'
        plan['package_snapshot'] = selected['packages']['snapshot']
    elif not only:
        plan['package_source'] = 'cached local sync database; freshness is not established'
    plan_digest = st.digest(plan)
    try:
        om_maintenance_inputs.save_plan(plan_digest, plan)
    except (OSError, ValueError) as e:
        raise PlanError('inputs', 'Maintenance plan could not be saved: ' + str(e)[:200]) from None
    return {'plan': plan, 'plan_digest': plan_digest}


# ---------- planners: the facts each operation binds ----------

#: Check conclusions that count as passed (GitHub's own words).
CHECKS_PASSED = ('success', 'neutral', 'skipped')


def commit_checks(sha) -> dict:
    """GitHub's checks on one commit of the kit's repository, read with the owner's own gh login:
    {'passed': n, 'failing': [names], 'pending': [names]}. Unreadable is a refusal, never green."""
    import om_kit
    repo = om_kit.UPSTREAM.split('github.com/', 1)[1]
    unreadable = PlanError('checks_unreadable', 'GitHub\'s checks on ' + sha[:12] + ' could not be read with the '
                           'owner\'s gh login; nothing was planned.')
    # In the owner's own confined unit: the planner runs in the broker, which has no network.
    gh = lambda *words: _read(om_kit.owner_net_argv(['/usr/bin/gh', 'api', *words]), timeout=90)
    try:
        runs = gh('--paginate', 'repos/' + repo + '/commits/' + sha + '/check-runs?per_page=100',
                  '--jq', '.check_runs[] | [.name, .status, (.conclusion // "")] | @tsv')
        status = gh('repos/' + repo + '/commits/' + sha + '/status', '--jq', '[.state, (.total_count | tostring)] | @tsv')
    except PlanError:
        raise unreadable from None
    if runs.returncode or status.returncode:
        raise unreadable
    pending, failing, passed = [], [], 0
    for line in _text(runs).splitlines():
        fields = line.split('\t')
        if len(fields) != 3:
            raise unreadable
        name, state, conclusion = fields
        if state != 'completed':
            pending.append(name)
        elif conclusion not in CHECKS_PASSED:
            failing.append(name)
        else:
            passed += 1
    fields = _text(status).strip().split('\t')
    if len(fields) != 2 or not fields[1].isdigit():
        raise unreadable
    if fields[1] != '0':
        if fields[0] == 'pending':
            pending.append('commit status')
        elif fields[0] != 'success':
            failing.append('commit status')
        else:
            passed += 1
    return {'passed': passed, 'failing': sorted(failing), 'pending': sorted(pending)}


def plan_release_install(args, ctx) -> dict:
    """{commit, installed, checks}: a commit on GitHub's main, or main itself when none is named, whose
    checks finished and passed.
    Failed checks install only with the owner's explicit override and its stated consequence; running or
    missing checks never install.

    With a root-sealed `ship_binding`, requires an explicit full merged SHA (no implicit latest or check
    overrides), checked current main, the actual merged release PR, and exact two-parent Git ancestry."""
    ship_binding = (ctx or {}).get('ship_binding')
    release_tag = None
    if ship_binding is not None:
        if set(args) != {'sha'} or not isinstance(args.get('sha'), str) or not SHA.fullmatch(args['sha']):
            raise PlanError('ship_args', 'A ship release install requires only the exact merged 40-hex commit sha; '
                            'implicit latest main and check overrides are refused.')
        import om_kit
        if om_kit.release_host() and isinstance(ship_binding, dict) and {'base', 'candidate'} <= set(ship_binding):
            raise PlanError('ship_binding', 'This Ship it card uses the old checkout format and does not bind a '
                            'published release tag, archive checksum and manifest; ask for a new install card.')
        if isinstance(ship_binding, dict) and isinstance(ship_binding.get('tag'), str):
            release_tag = ship_binding['tag']
    out = release_facts(args.get('sha'), tag=release_tag)
    plan = out['plan']
    if args.get('plan_digest') and out['plan_digest'] != args['plan_digest']:
        raise PlanError('plan_changed', 'The plan for ' + plan['commit'][:12] + ' is now ' + out['plan_digest']
                        + ': the installed release or the commit differs from the plan given. Ask dev.release.plan again.')
    if out['github_main'] is not True:
        raise PlanError('not_github_main', plan['commit'][:12] + ' is not GitHub\'s main ('
                        + (out['main'][:12] if out['main'] else 'GitHub could not answer: ' + str(out['main_error'])[:120])
                        + '). OS installs only a reviewed commit on main.')
    if plan['installed'].get('commit') == plan['commit']:
        raise PlanError('current', 'OS ' + str(plan['version']) + ' at ' + plan['commit'][:12] + ' is already installed.')
    checks = commit_checks(plan['commit'])
    names = lambda items: ', '.join(items[:6]) + (' and ' + str(len(items) - 6) + ' more' if len(items) > 6 else '')
    if checks['pending']:
        raise PlanError('checks_pending', 'Checks are still running on ' + plan['commit'][:12] + ': '
                        + names(checks['pending']) + '. Ask again when they finish.')
    if not checks['passed'] and not checks['failing']:
        raise PlanError('no_checks', 'No GitHub check has run on ' + plan['commit'][:12] + '. Installation requires checks.')
    if checks['failing'] and (ship_binding is not None or not args.get('override_failed_checks')):
        raise PlanError('checks_failing', 'Checks did not pass on ' + plan['commit'][:12] + ': ' + names(checks['failing'])
                        + ('. Ship release installs never override failed checks.' if ship_binding is not None else
                           '. It installs only if the owner asks for it anyway (override_failed_checks with the '
                           'consequence).'))
    ship = None
    if ship_binding is not None:
        if 'release' in plan:
            ship = verify_ship_release(plan, ship_binding)
        else:
            import om_kit
            checkout = om_kit.source_root()
            ship = verify_ship_merge(checkout, plan['commit'], ship_binding)
    return {'commit': plan['commit'], 'version': plan['version'], 'installed': plan['installed'],
            'paths': len(plan['paths']), 'plan_digest': out['plan_digest'],
            'checks': 'passed' if not checks['failing'] else 'failed, installed on the owner\'s override: '
            + names(checks['failing']),
            **({key: plan[key] for key in ('release', 'manifest_digest', 'source_tree')} if 'release' in plan else {}),
            **({'ship': ship} if ship is not None else {})}


def plan_system_maintain(args, ctx) -> dict:
    import om_core as c
    import om_maintenance_inputs
    plan_digest = args['plan_digest']
    try:
        saved = om_maintenance_inputs.load_plan(plan_digest)
    except om_maintenance_inputs.PlanExpiredError as e:
        raise PlanError('plan_expired', str(e)) from None
    except (OSError, ValueError) as e:
        raise PlanError('plan_changed', str(e)) from None
    plan = saved['plan']
    want_only = sorted(args['only']) if args.get('only') else None
    if plan.get('scope') != 'system' or plan.get('only') != want_only:
        raise PlanError('plan_changed', 'The saved maintenance plan does not match this request; ask dev.release.plan again.')
    installed = installed_identity()
    if plan.get('installed') != installed:
        raise PlanError('plan_changed', 'The installed release changed since the maintenance plan was made; ask dev.release.plan again.')
    if not SHA.fullmatch(str(installed['commit'])):
        raise PlanError('installed_unknown', 'The installed release names no commit, so no protected copy of it can '
                        'run the maintenance; the owner installs a release first.')
    selected = plan.get('selected')
    if (not isinstance(selected, dict) or set(selected) != {'resolved', 'packages', 'recipes'}
            or not isinstance(plan.get('upgrades'), list)):
        raise PlanError('plan_changed', 'The saved maintenance plan has no exact maintenance inputs; ask dev.release.plan again.')
    if not want_only and (not isinstance(selected.get('packages'), dict)
                          or not selected['packages'].get('snapshot')):
        raise PlanError('plan_changed', 'The saved maintenance plan has no isolated package snapshot; ask dev.release.plan again.')
    try:
        om_maintenance_inputs.verify(selected, c.INSTALLED)
    except (OSError, ValueError) as e:
        raise PlanError('plan_changed', str(e)) from None
    out = {'scope': 'system', 'installed': plan['installed'], 'upgrades': len(plan['upgrades']),
           'plan_digest': saved['plan_digest'], 'selected': selected, 'only': plan.get('only')}
    if args.get('reboot') is True:
        drain_binding = (ctx or {}).get('drain_binding')
        if not isinstance(drain_binding, dict) or not str(drain_binding.get('digest') or '').startswith('sha256:'):
            raise PlanError('drain_card', 'dev.system.maintain with reboot:true requires j3w1\'s verified drain confirmation card.')
        reboot_expected = c.reboot_pending() or any(
            any(str(u).startswith(p) for p in ('linux', 'systemd', 'glibc', 'intel-ucode', 'amd-ucode'))
            for u in plan.get('upgrades') or ())
        out.update(reboot=True, reboot_expected=reboot_expected, boot_id=c.boot_id(),
                   drain_digest=drain_binding['digest'],
                   notice='Updates packages and tools, then reboots only if the update needs it.')
    return out


def plan_pins(args, ctx):
    from omctl.registry import PINS_UNAVAILABLE
    raise PlanError('pins', PINS_UNAVAILABLE)


# ---------- the protected install ----------

#: `--only`'s value in an update step: known tool names, comma-separated.
ONLY_ARG = re.compile(r'(claude|junie|agy|pnpm|codex|vercel|neonctl|oh-my-zsh|hermes)'
                      r'(,(claude|junie|agy|pnpm|codex|vercel|neonctl|oh-my-zsh|hermes)){0,8}\Z')


def apply_argv(tree, words, extra=()) -> list[str]:
    """The owner's command from a protected copy, with exactly `words` pre-answered."""
    words = tuple(words)
    if not words or not set(words) <= PREANSWERABLE:
        raise StepError('preanswer', 'An update step pre-answers only INSTALL or PACKAGES; REPLACE stays with the owner.')
    extra = tuple(extra)
    tools = extra[1:] if extra[:1] == ('--system',) else extra
    if extra not in ((), ('--system',)) and not (len(tools) == 2 and tools[0] == '--only' and ONLY_ARG.fullmatch(tools[1])):
        raise StepError('scope', 'An update step never selects Orca maintenance; dev.orca.maintain does that.')
    return [PYTHON, '-I', '-B', '-c', APPLY, str(tree), ','.join(words), 'host', 'update', 'apply', *extra, '--no-pull']


def _protected(commit, origin, before_verify=None, *, release=None, maintenance=False, copies=None) -> dict:
    import om_kit
    try:
        if om_kit.release_host():
            if not maintenance and not isinstance(release, dict):
                raise ValueError('Missing release proof. Plan the install again.')
            installed = om_kit.installed_release()
            tag = ('v' + installed['version'] if maintenance and installed.get('version')
                   else release.get('tag') if isinstance(release, dict) else None)
            record = copies.enter_context(om_kit.verified_release(tag, commit=commit, expected=release, persist=True))
            if maintenance and (record['base'] != installed or not om_kit.release_matches(record, installed)):
                raise ValueError('Maintenance requires the exact installed release.')
        else:
            if release is not None:
                raise ValueError('Release source changed after the plan.')
            record = om_kit.materialize_release(om_kit.source_root(), commit, origin)
    except (OSError, ValueError) as e:
        raise StepError('protected_tree', str(e)[:300])
    if before_verify is not None:
        before_verify(record)
    ok, text = om_kit.verify_tree(record['path'])
    if not ok:
        raise StepError('unverified', 'The protected copy of ' + commit[:12] + ' failed release verification; nothing '
                        'was installed. ' + text[:200])
    return om_kit.protected_identity(record['path']) or record


def _check_ship_binding(record, step, *, claim=None, log_out=None):
    """Recheck ship-install binding, Stop/epoch and tap freshness under Store.lock and claim one phase start."""
    import om_admin_credential as delivery
    try:
        delivery.verify_root_launch(step, records_only=True, claim=claim)
    except delivery.Refused as error:
        reason = str(error)
        _note(record, state='refused', reason=reason)
        if log_out is not None:
            try:
                os.write(log_out.fileno(), ('om-admin: ' + reason + '\n').encode())
            except OSError:
                pass
        raise StepError('binding', reason) from None
    if claim == 'dispatching':
        dispatch(step['capability'])


def _apply_from(record, step, words, extra, timeout, *, selected=None, attempt=None) -> tuple[int, str]:
    """Run the copy's update; its whole output stays beside the copy (install.log)."""
    tree = pathlib.Path(record['path'])
    log = tree.parent / 'install.log'
    env = {'PATH': '/usr/local/bin:/usr/bin', 'LANG': 'C.UTF-8', 'HOME': '/root', 'OM_KIT_SOURCE': str(tree),
           'OM_ADMIN_OPERATION': step['op']}
    if attempt is not None:
        env['OM_UPDATE_ATTEMPT'] = attempt
    if selected is not None:
        import om_admin_store as st
        path = tree.parent / 'maintenance.json'
        st.write_atomic(path, st.canonical(selected))
        env['OM_ADMIN_MAINTENANCE_INPUT'] = str(path)
    argv = apply_argv(tree, words, extra)
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'wb') as out:
        if 'caller_native' in step:
            if isinstance((step.get('facts') or {}).get('ship'), dict):
                _check_ship_binding(record, step, claim='dispatching', log_out=out)
            else:
                import om_admin_credential as delivery
                try:
                    delivery.verify_root_launch(step, records_only=True)
                except delivery.Refused as error:
                    reason = str(error)
                    _note(record, state='refused', reason=reason)
                    try:
                        os.write(out.fileno(), ('om-admin: ' + reason + '\n').encode())
                    except OSError:
                        pass
                    raise StepError('binding', reason) from None
                dispatch(step['capability'])
        try:
            rc = _run(argv, timeout=timeout, env=env, stdout=out).returncode
        except StepError as e:
            rc = 124
            out.write(b'\nom-admin: ' + str(e).encode() + b'\n')
    return rc, _tail(log.read_text(errors='replace'))


def _transaction() -> dict:
    d = _json(_var('release-update-status.json'))
    return {k: d.get(k) for k in ('id', 'status', 'phase', 'source_sha', 'to_version', 'started_at', 'completed_at',
                                  'error', 'browser_controllers', 'source_commit', 'manifest_sha256')}


def _matches_planned_release(facts, tx):
    """Older checkout requests predate archive binding and still use the original readback."""
    if 'release' not in facts:
        return True
    import om_kit
    installed = om_kit.installed_release()
    digest = facts.get('manifest_digest')
    return (isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest) is not None
            and SHA.fullmatch(str(facts.get('source_tree'))) is not None and facts.get('version')
            and om_kit.release_matches(facts, installed) and digest == tx.get('manifest_sha256')
            and facts['commit'] == tx.get('source_commit') and facts['version'] == tx.get('to_version'))


def _note(record, **changes):
    import om_kit
    try:
        om_kit.note(record, **changes)
    except OSError:
        pass


# ---------- steps ----------

def release_plan(step, *, open_=None) -> dict:
    try:
        out = release_facts(step['args'].get('sha'))
    except PlanError as e:
        raise StepError(e.code, str(e))
    try:
        only = step['args'].get('only')
        maintenance = maintenance_facts(only) if only else maintenance_facts()
    except PlanError as e:
        maintenance = {'error': str(e)}
    plan = out['plan']
    shown = dict(plan, paths=plan['paths'][:SHOWN_PATHS], paths_total=len(plan['paths']), plan_digest=out['plan_digest'],
                 github_main=out['github_main'], main=out['main'])
    return {'verdict': 'OS ' + str(plan['version']) + ' at ' + plan['commit'][:12] + ': '
                       + str(len(plan['paths'])) + ' paths over ' + str(plan['installed']['version']),
            'native': {'commit': plan['commit'], 'plan_digest': out['plan_digest'], 'github_main': out['github_main']},
            'data': {'release': shown, 'maintenance': maintenance}}


def plan_auto_install_on(args, ctx) -> dict:
    import math
    import om_admin_store as st
    if args != {}:
        raise PlanError('args', 'dev.release.auto_install_on accepts no caller-supplied arguments.')
    now = time.time() if (ctx or {}).get('now') is None else ctx['now']
    if type(now) not in (int, float) or not math.isfinite(float(now)) or now < st.INSTALLS_ON_EARLIEST:
        raise PlanError('too_early', 'Automatic installs cannot be turned on before Jan 11 (China time).')
    store = (ctx or {}).get('store') or st.Store()
    if store.foreign():
        raise PlanError('foreign', 'Store is foreign (restored or copied); installs cannot be turned on.')
    if store.state().get('mode') != 'normal':
        raise PlanError('stopped', 'Administration is stopped; resume before turning installs on.')
    return {'installs': 'on'}


def auto_install_on(step, *, open_=None, store=None, now=None) -> dict:
    import om_admin_store as st
    if step.get('args') not in (None, {}):
        raise StepError('args', 'dev.release.auto_install_on accepts no caller-supplied arguments.', definite=True)
    target_store = store or st.Store()
    try:
        target_store.set_installs('on', by='owner-card', reason='dev.release.auto_install_on ' + str(step.get('op') or ''), now=now)
    except st.StoreError as exc:
        raise StepError('refused', str(exc), definite=True) from None
    return {'verdict': 'automatic OS installs turned on', 'native': {'installs': 'on'}, 'data': {}}


def release_install(step, *, open_=None) -> dict:
    with contextlib.ExitStack() as copies:
        return _release_install(step, copies)


def _release_install(step, copies):
    facts = step.get('facts') or {}
    commit = facts.get('commit')
    if not SHA.fullmatch(str(commit)) or (step['args'].get('sha') and commit != step['args']['sha']):
        raise StepError('facts', 'The plan names no exact commit; nothing was installed.')
    if installed_identity() != facts.get('installed'):
        raise StepError('installed_changed', 'The installed release changed after it was planned; nothing was '
                                             'installed. Plan again.')
    if 'caller_native' in step and isinstance(facts.get('ship'), dict):
        # Claim verification start under Store.lock before candidate code runs (without claiming updater dispatch);
        # _apply_from separately claims updater dispatch under Store.lock after rechecking Stop/epoch/freshness.
        record = _protected(commit, 'planned ' + str(step.get('op')),
                            lambda rec: _check_ship_binding(rec, step, claim='verifying'),
                            release=facts.get('release'), copies=copies)
    else:
        record = _protected(commit, 'planned ' + str(step.get('op')), release=facts.get('release'), copies=copies)
    ship = facts.get('ship')
    if 'release' in facts and (record.get('manifest_digest') != facts.get('manifest_digest')
                               or record.get('source_tree') != facts.get('source_tree')
                               or installed_identity() != facts.get('installed')
                               or (isinstance(ship, dict) and 'tag' in ship and (
                                   record.get('tag') != ship.get('tag')
                                   or record.get('commit') != ship.get('commit')
                                   or record.get('archive_sha256') != ship.get('archive_sha256')
                                   or record.get('manifest_digest') != ship.get('manifest_digest')))):
        raise StepError('plan_changed', 'Release or installed identity changed. Plan again.')
    rc, tail = _apply_from(record, step, ('INSTALL',), (), _timeout('dev.release.install'))
    now, tx = installed_identity(), _transaction()
    if (rc != 0 or now['commit'] != commit or tx.get('status') != 'complete'
            or not _matches_planned_release(facts, tx)
            or ('release' in facts and now['tree'] != record['source_tree'])):
        reason = ('update apply exited ' + str(rc) + '; release.json names ' + str(now['commit'])[:12]
                  + '; transaction ' + str(tx.get('status')) + ' at ' + str(tx.get('phase')))
        _note(record, state='failed', reason=reason)
        raise StepError('install_failed', reason + '. Copy and log: ' + str(pathlib.Path(record['path']).parent)
                        + '. ' + tail[-300:])
    from om_browser_instances import INSTANCES
    verdict = 'installed OS ' + str(now['version']) + ' at ' + commit[:12]
    reports = tx.get('browser_controllers')
    for instance in INSTANCES.values():
        report = reports.get(instance.name) if isinstance(reports, dict) else None
        state = report.get('state') if isinstance(report, dict) else None
        if state in ('pending', 'unknown'):
            verdict += f'. {instance.title} controller restart {state}'
    return {'verdict': verdict,
            'native': {'release': now, 'transaction': tx},
            'data': {'release': now, 'transaction': tx, 'source': str(pathlib.Path(record['path']).parent)}}


def system_maintain(step, *, open_=None) -> dict:
    """--system over a protected copy of the installed release itself: the release part
    changes nothing, the Arch upgrade and the developer tools run, Orca keeps running."""
    with contextlib.ExitStack() as copies:
        return _system_maintain(step, copies)


def _system_maintain(step, copies):
    started_at = time.time()
    facts = step.get('facts') or {}
    installed = installed_identity()
    if installed != facts.get('installed') or not SHA.fullmatch(str(installed['commit'])):
        raise StepError('installed_changed', 'The installed release changed after it was planned; nothing was changed.')
    record = _protected(installed['commit'], 'maintenance ' + str(step.get('op')), maintenance=True, copies=copies)
    import om_maintenance_inputs
    selected = facts.get('selected')
    if not isinstance(selected, dict):
        raise StepError('plan', 'The plan has no exact maintenance inputs; plan again.')
    plan_digest = facts.get('plan_digest')
    if plan_digest is not None:
        try:
            saved = om_maintenance_inputs.load_plan(plan_digest)
        except om_maintenance_inputs.PlanExpiredError as e:
            raise StepError('plan_expired', str(e)) from None
        except (OSError, ValueError) as e:
            raise StepError('plan_changed', str(e)) from None
        if saved['plan'].get('selected') != selected:
            raise StepError('plan_changed', 'The saved maintenance plan differs from the planned inputs; plan again.')
    def _clear_progress():
        if facts.get('reboot') is True and (rp_store := _reboot_store()) is not None:
            import om_orca_maintenance as om; om._clear_restart_progress(rp_store, step.get('op'))
    try:
        om_maintenance_inputs.verify(selected, pathlib.Path(record['path']) / 'kit')
    except (OSError, ValueError) as e:
        _clear_progress()
        raise StepError('plan_changed', str(e)) from None
    only = facts.get('only')
    extra = ('--only', ','.join(only)) if only else ('--system',)
    import secrets
    attempt = secrets.token_hex(16)
    rc, tail = _apply_from(record, step, ('PACKAGES',), extra, _timeout('dev.system.maintain'),
                           selected=selected, attempt=attempt)
    state = _json(_var('machine-update-status.json'))
    if state.get('attempt') != attempt or state.get('operation') != step['op']:
        # The record on file is another run's (or none): its verdict is never read as this one's (SEAL #97 R10).
        reason = ('update apply ' + ' '.join(extra) + ' exited ' + str(rc) + ' and recorded no outcome for this '
                  'attempt; the status on file belongs to another run')
        _note(record, state='failed', reason=reason)
        _clear_progress()
        raise StepError('outcome_unrecorded', reason + '. ' + tail[-300:])
    if rc != 0 or state.get('phase') != 'accepted' or state.get('scope') != 'system':
        failed = state.get('failed_phase') if state.get('phase') == 'failed' else None
        reason = ('update apply ' + ' '.join(extra) + ' exited ' + str(rc) + '; maintenance phase '
                  + str(state.get('phase')) + (' (' + str(failed) + ' failed)' if failed else ''))
        _note(record, state='failed', reason=reason)
        _clear_progress()
        # Discovery, preflight, install and verification failures stay distinct (SEAL #97 R10).
        code = {'discovery': 'discovery_failed', 'preflight': 'preflight_failed', 'install': 'install_failed',
                'verify': 'verify_failed'}.get(failed, 'maintenance_failed')
        raise StepError(code, reason + '. ' + tail[-300:])
    tools = _json(_var('toolchain-lock.json'))
    # A run that found nothing to change says so; "updated" is only ever a run that installed (SEAL #97 R10).
    done = ((', '.join(only) + (' already the newest; nothing changed' if state.get('unchanged') else ' updated'))
            if only else 'system maintenance accepted') + ' on OS '
    # What the run noticed but did not fail on (an unselected tool not working, tools verified from their
    # files only) stays in the readback, never dropped on success.
    warnings = [str(w)[:240] for w in (state.get('warnings') or [])[:8]] if isinstance(state.get('warnings'), list) else []
    shown = ('; warnings: ' + '; '.join(warnings)) if warnings else ''
    step_seconds = dict(state.get('step_seconds') or {}) if isinstance(state.get('step_seconds'), dict) else {}
    data = {'machine': state, 'tools': tools, 'warnings': warnings,
            **({'step_seconds': step_seconds} if step_seconds else {})}
    if facts.get('reboot') is not True:
        return {'verdict': done + str(installed['version']) + shown, 'native': data, 'data': data}
    import om_core as c, om_orca_maintenance as om
    store = _reboot_store()
    if not c.reboot_pending():
        if store is not None:
            om._clear_restart_progress(store, step.get('op'))
        data['rebooted'] = False
        return {'verdict': done + str(installed['version']) + '; no reboot needed' + shown, 'native': data, 'data': data}
    if store is None:
        raise StepError('store', 'Administrator store unavailable before reboot; nothing was rebooted.', definite=True)
    drain_binding = (store.read(step['op']).get('drain_card') or {}).get('binding') or {}
    sealed_rows = drain_binding.get('rows') if isinstance(drain_binding.get('rows'), list) else []
    boot = facts.get('boot_id')
    with _saved_for_reboot(step['op'], boot) as asked:
        gate = om.begin_one_tap_reboot_window(
            store, op_id=step['op'], boot_id=facts.get('boot_id') or c.boot_id(), started_at=started_at,
            sealed_rows=sealed_rows, drain_binding=drain_binding,
            save=lambda: _save_coordinators(store, step['op'], boot))
        if not gate.get('ok'):
            om._clear_restart_progress(store, step.get('op'))
            raise StepError(gate.get('code') or 'reboot_refused', gate.get('reason') or 'Reboot refused.', definite=True)
        step_seconds['save_s'] = gate.get('save_s', 0)
        data.update(step_seconds=step_seconds, unanswered_save_seats=gate.get('unanswered_save_seats') or [])
        try:
            _dispatch_reboot(store, step.get('op'), asked, mark_one_tap=True)
        except StepError:
            store.update_state(lambda s: (s['one_tap_window'].__setitem__('reboot_dispatched', False) if isinstance(s.get('one_tap_window'), dict) else None,
                                          s.pop('last_one_tap_reboot', None) if (s.get('last_one_tap_reboot') or {}).get('op_id') == step.get('op') else None))
            om.reconcile_one_tap_holds(store, force_release=True, in_step=True)
            om._clear_restart_progress(store, step.get('op'))
            raise
    data['rebooted'] = True
    return {'verdict': 'packages updated and reboot requested', 'native': data, 'data': data}


def _hermes_journal() -> dict:
    try:
        import om_hermes_update
        return om_hermes_update.read_journal() or {}
    except (ImportError, OSError, ValueError):
        return {}


def _configure_acceptance(journal, binding) -> str | None:
    if (journal.get('reason') == 'configure' and journal.get('configure') == binding
            and journal.get('phase') == 'accepted'):
        acceptance = journal.get('acceptance')
        if isinstance(acceptance, dict) and acceptance.get('server') == 'PASS':
            invocation = acceptance.get('invocation')
            if isinstance(invocation, str) and invocation:
                return invocation
    return None


def hermes_restart(step, *, open_=None, configure=None) -> dict:
    unit = 'om-hermes.service'
    before = _show(unit, 'InvocationID')
    kwargs = {}
    if configure is not None:
        from om_hermes_update import CONFIGURE_RESTART_ENV
        kwargs['env'] = dict(STEP_ENV, **{CONFIGURE_RESTART_ENV: json.dumps(configure)})
    p = _run(_entry('host', 'hermes', 'restart', 'apply'), timeout=_timeout('dev.hermes.restart'), **kwargs)
    after, journal = _show(unit, 'InvocationID', 'ActiveState'), _hermes_journal()
    tail = _tail(_text(p))
    if p.returncode != 0:
        raise StepError('hermes_restart', 'omctl host hermes restart apply exited ' + str(p.returncode) + ': '
                        + tail[-300:])
    invocation = after.get('InvocationID') or ''
    if after.get('ActiveState') != 'active' or not invocation or invocation == before.get('InvocationID') \
            or journal.get('phase') != 'accepted' or (configure is None and journal.get('reason') == 'configure') \
            or (configure is not None and _configure_acceptance(journal, configure) != invocation):
        raise StepError('readback', 'OM Hermes did not come back as a new, accepted invocation ('
                        + str(after.get('ActiveState')) + ', activation ' + str(journal.get('phase')) + ').')
    native = {'before': before.get('InvocationID'), 'after': invocation, 'activation': journal.get('id'),
              'identity': journal.get('identity')}
    return {'verdict': 'OM Hermes restarted as invocation ' + invocation[:12], 'native': native,
            'data': dict(native, output=tail)}


@contextlib.contextmanager
def _configure_management(*, before_write):
    from om_hermes_update import management
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(management())
        except (ValueError, OSError) as error:
            message = ('Nothing changed.' if before_write else
                       'The settings were written. Wait for Hermes management to finish, then inspect the settings and restart outcome.')
            raise StepError('hermes_management', str(error) + ' ' + message, definite=before_write) from None
        yield


def hermes_configure(step, *, open_=None, restart=None, relay_restart=None, chats=None, journal=None,
                     rerender=None) -> dict:
    """One of the owner's Hermes preferences, written to the root-owned hermes.json and put in force by the
    ordinary restart (which renders and checks the managed configuration); busy_messages then reaches the
    relay, which reads it at start. The same value again changes nothing. A preference back at its default
    leaves hermes.json, so an earlier release still reads the file. A restart that fails puts the previous
    value back."""
    import om_core as c
    import om_hermes_paths as hp
    import om_hermes_update as upd
    setting = step['args']['setting']
    read_journal = journal or upd.read_journal
    with contextlib.ExitStack() as pinned:
        with _configure_management(before_write=True):
            try:
                value = hp.preference_value(setting, step['args']['value'])
                try:
                    _, original = upd.settings_version()
                    text = original.decode('utf-8')
                except FileNotFoundError:
                    text = None
                current = json.loads(text) if text is not None else {}
                if not isinstance(current, dict):
                    raise ValueError('Hermes settings must hold a JSON object.')
                before = current.get(setting, hp.SETTINGS_DEFAULT[setting])
                changed = {k: v for k, v in current.items() if k != setting}
                if value != hp.SETTINGS_DEFAULT[setting]:
                    changed[setting] = value
                hp.validate_settings(changed, c.config()['repos'])
            except (OSError, ValueError) as e:
                raise StepError('setting', str(e)[:300] + ' Nothing changed.', definite=True) from None
            if before == value:
                native = {'setting': setting, 'value': value, 'changed': False}
                return {'verdict': setting + ' is already ' + _word(value) + '; nothing changed', 'native': native, 'data': native}
            open_chats = (chats or upd.chats)()
            if open_chats:
                raise StepError('chat_open', 'A Hermes chat is open (' + ', '.join(open_chats) + '), and Hermes restarts only '
                                'when it ends; nothing changed.', definite=True)
            if hp.STAGED.is_symlink() or hp.STAGED.exists():
                raise StepError('staged', 'A new Hermes release is staged, and a restart would activate it too; activate it '
                                'first (dev.hermes.restart), then change the setting. Nothing changed.', definite=True)
            try:
                before_id = (read_journal() or {}).get('id')
            except (OSError, ValueError) as e:
                raise StepError('hermes_journal', str(e)[:300] + ' Nothing changed.', definite=True) from None
            written = (json.dumps(changed, indent=2) + '\n').encode('utf-8')
            binding = {'operation': step['op'], 'step': step['n'], 'attempt': uuid.uuid4().hex,
                       'settings': pinned.enter_context(upd.publish_settings(written))}
        failure = None
        try:
            restarted = (restart or hermes_restart)(step, configure=binding)
        except StepError as e:
            failure = e
        with _configure_management(before_write=False):
            try:
                owned = upd.settings_version() == (binding['settings'], written)
            except (OSError, ValueError):
                owned = False
            if not owned:
                raise StepError('setting_changed', 'The published Hermes settings are no longer verifiable as this write. '
                                'Review the current settings and restart outcome.') from None
            if failure is not None:
                try:
                    retained = upd.read_journal(upd.configure_journal_id(binding['operation'], binding['step']))
                    if retained is not None and retained.get('configure') != binding:
                        raise ValueError('A retained activation belongs to another configure attempt.')
                    j = retained or read_journal() or {}
                except (OSError, ValueError) as e:
                    raise StepError('hermes_journal', 'The Hermes activation outcome could not be read. '
                                    'Review the settings and activation journal: ' + str(e)[:300]) from None
                if _configure_acceptance(j, binding):
                    raise StepError(failure.code, 'OM Hermes restarted with ' + setting + ' ' + _word(value)
                                    + ', but: ' + str(failure)) from None
                if text is None:
                    hp.SETTINGS.unlink()
                else:
                    c.atomic(hp.SETTINGS, text, 0o600)
                (rerender or _render_managed)()
                rolled = j.get('reason') == 'configure' and j.get('configure') == binding and j.get('phase') == 'rolled-back'
                raise StepError(failure.code, str(failure).rstrip('.') + '. hermes.json is back to ' + setting + ' '
                                + _word(before) + '.'
                                + (' The restart rolled back to the previous runtime, which may run the new value until its '
                                   'next restart: sudo omctl host hermes restart apply.' if rolled else ''),
                                definite=not rolled and j.get('id') == before_id) from None
    if setting == 'busy_messages':
        p = (relay_restart or (lambda: _run(['systemctl', 'restart', 'om-telegram-relay.service'], timeout=120)))()
        if p.returncode != 0:
            raise StepError('relay', 'Hermes runs with ' + setting + ' ' + _word(value) + ', but the Telegram relay did '
                            'not restart, so it still asks the old way: ' + _tail(_text(p))[-200:])
    native = {'setting': setting, 'before': before, 'value': value, 'changed': True, 'restart': restarted['native']}
    return {'verdict': setting + ' changed from ' + _word(before) + ' to ' + _word(value) + '; OM Hermes restarted '
            'with it', 'native': native, 'data': native}


def _render_managed():
    """The managed configuration again, from hermes.json as it is now (after putting a value back)."""
    import om_core as c
    import om_hermes
    import om_hermes_paths as hp
    om_hermes.write_managed(hp.read_settings(c.config()['repos']), hp.read_admin_state())


def readback_hermes_configure(op):
    """The requested value is what hermes.json holds and Hermes restarted with it; failed when the value is
    not there (refused, or put back after a failed restart)."""
    import om_hermes_paths as hp
    import om_hermes_update as upd
    args = op.get('args') or {}
    steps = op.get('steps') or []
    try:
        with upd.management():
            value = hp.preference_value(args.get('setting'), args.get('value'))
            version, data = upd.settings_version()
            held = json.loads(data.decode('utf-8')).get(args['setting'], hp.SETTINGS_DEFAULT[args['setting']])
            if held != value:
                return 'failed'
            if not steps:
                return None
            receipt_id = upd.configure_journal_id(op.get('id'), steps[-1].get('n'))
            j = upd.read_journal(receipt_id) or _hermes_journal()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    since = _since(op)
    started = _iso(j.get('started_at'))
    binding = j.get('configure')
    if (since is None or started is None or started < since or not steps or not op.get('id')
            or not isinstance(binding, dict) or binding.get('operation') != op['id']
            or binding.get('step') != steps[-1].get('n') or not re.fullmatch(r'[0-9a-f]{32}', str(binding.get('attempt')))
            or binding.get('settings') != version or not _configure_acceptance(j, binding)):
        return None
    if args.get('setting') != 'busy_messages':
        return 'succeeded'
    relay = _unix(_show('om-telegram-relay.service', 'ActiveEnterTimestamp').get('ActiveEnterTimestamp'))
    return 'succeeded' if since is not None and relay is not None and relay >= since else None


def _word(value) -> str:
    return 'on' if value is True else 'off' if value is False else str(value)


def host_check(step, *, open_=None, run=None) -> dict:
    """The full host check as root (owner probes run as the owner inside it), so Hermes reports full
    coverage without anyone opening SSH. Its exit status is a verdict, not a failure; details are redacted."""
    from om_redact import sanitize, scrub_json
    p = (run or _run)(_entry('host', 'check', '--json', '--full', '--auth'), timeout=_timeout('dev.host.check'))
    text = _text(p)
    try:
        report, _ = json.JSONDecoder().raw_decode(text[text.index('{'):])
        rows = report['checks']
        summary = report['summary']
    except (ValueError, KeyError, TypeError):
        raise StepError('host_check', 'The host check gave no readable report (exit ' + str(p.returncode) + '): '
                        + _tail(text)[-200:], definite=True) from None

    def clean(row):
        detail = row.get('detail')
        detail = sanitize(detail)[0] if isinstance(detail, str) else scrub_json(detail)
        return {k: v for k, v in dict(row, detail=detail).items() if k != 'id'}
    attention = [clean(r) for r in rows if r.get('category') in ('fault', 'coverage', 'deferred')]
    data = {'generated_at': report.get('generated_at'), 'passed': report.get('passed'), 'summary': summary,
            'scope': report.get('scope'), 'attention': attention}
    items = summary.get('items') or {}
    verdict = ('Host check: ' + str(summary.get('health')) + ', ' + str(items.get('ok', 0)) + ' passed, '
               + str(items.get('fault', 0)) + ' to look at, ' + str(items.get('deferred', 0)) + ' your decisions, '
               + str(items.get('coverage', 0)) + ' not checked')
    return {'verdict': verdict, 'native': {'exit': p.returncode, 'schema_version': report.get('schema_version')},
            'data': data}


def orca_maintain(step, *, open_=None) -> dict:
    import om_orca_maintenance as om
    return om.maintain_step(step)


def orca_status(step, *, open_=None) -> dict:
    import om_orca_maintenance as om
    return om.status_step(step)


def plan_orca_maintain(args, ctx) -> dict:
    import om_orca_maintenance as om
    return om.plan(args, ctx)


#: Held by pacman for the length of a package transaction (anyone's, CE's or the owner's).
PACMAN_LOCK = pathlib.Path('/var/lib/pacman/db.lck')


#: What a reboot step records as its dispatch immediately before it asks systemd. Only a step that
#: reached this point can have rebooted the machine (readback_reboot's operation proof).
REBOOT_EFFECT = 'systemctl reboot'


def _reboot_store():
    import om_admin_store as st
    store = st.Store()
    return store if store.root.is_dir() else None


def _reboot_orca_idle_check(*, store=None, reader=None) -> dict:
    import om_orca_maintenance as om
    return om.check_idle_for_stop(read=reader or om.broker_reader(), store=store, root_view=True)


def plan_reboot(args, ctx) -> dict:
    """A reboot never interrupts a package transaction or a release: those refuse it. Work it would cut
    short (other running CE operations) is the larger impact the owner hears about first:
    it needs the consequence stated, and the notice names it. When planned for an authenticated /os_recover
    CONFIRM card (`ctx['recover_reboot_guard'] is True`), reboot additionally requires Orca to be proved
    idle or stopped and refuses live work without consequence overrides, sealing that guard in plan facts."""
    import om_core as c
    tx = _transaction()
    if tx.get('status') == 'running':
        raise PlanError('busy', 'A release transaction is running (' + str(tx.get('phase')) + '); reboot after it ends.')
    state = _json(_var('machine-update-status.json'))
    if state.get('phase') not in (None, 'accepted', 'failed', 'refused'):
        raise PlanError('busy', 'Machine maintenance is in phase ' + str(state.get('phase')) + '; reboot after it ends.')
    if PACMAN_LOCK.exists():
        raise PlanError('busy', 'A package transaction holds pacman\'s lock; reboot after it ends.')
    recover_guard = ctx.get('recover_reboot_guard') is True
    store = ctx.get('store')
    if recover_guard:
        if args.get('consequence'):
            raise PlanError('busy', 'Recovery reboot does not accept consequence overrides; wait until idle or '
                            'use Drain and restart Orca.')
        try:
            _reboot_orca_idle_check(store=store)
        except ValueError as error:
            raise PlanError('busy', str(error) + ' Recovery reboot requires Orca to be idle or stopped.') from None
    cut = []
    if store is not None:
        cut += [o['capability'] + ' ' + o['id'] for o in store.list(states={'starting', 'running', 'cancel-requested'})
                if o['capability'] != 'dev.reboot']
    from om_neighbour_restart import NO_ANSWER_CONSEQUENCE, is_running_blocker, restart_blocker, split_no_answer_consequence
    has_no_answer, other_consequence = split_no_answer_consequence(args.get('consequence'))
    if cut:
        if recover_guard:
            raise PlanError('busy', 'A reboot now also ends ' + ', '.join(cut[:6])
                            + '; recovery reboot requires live work to finish first.')
        if not other_consequence:
            raise PlanError('consequence', 'A reboot now also ends ' + ', '.join(cut[:6]) + '. Ask the owner; if they '
                            'still want it, say so in consequence' + (' (separate with "; ").' if has_no_answer else '.'))
    if not ctx.get('replan') and (ctx.get('source') or {}).get('kind') != 'owner-card':
        if reason := restart_blocker():
            if is_running_blocker(reason):
                raise PlanError('busy', reason)
            if recover_guard:
                raise PlanError('busy', reason[:115].rstrip() + ' Ask for a reboot card to continue without a neighbour answer.')
            if not has_no_answer:
                raise PlanError('consequence', reason[:140].rstrip() + ' Ask on a fresh card with consequence: ' + NO_ANSWER_CONSEQUENCE)
    return {'boot_id': c.boot_id(), 'reboot_pending': c.reboot_pending(),
            **({'recover_idle_guard': True} if recover_guard else {}),
            **({'notice': 'It also ends ' + ', '.join(cut[:6]) + '.'} if cut else {})}


#: How long saving the coordinators' conversations may hold up a reboot; the reads stop first, so that they can be sealed.
REBOOT_SAVE_S = 60
REBOOT_SAVE_NAMES = 40          # A Telegram message holds no more; the journal names them all.


class _SaveExpired(BaseException):
    """The time to save is over. No handler for ordinary errors on the way takes it for one."""


@contextlib.contextmanager
def _save_deadline(seconds):
    """End whatever runs here after `seconds`, also a call that watches no deadline of its own."""
    def expire(*_):
        raise _SaveExpired

    before = signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


def _save_coordinators(store, op_id, boot) -> str:
    """Save which conversation each coordinator is in, as before an Orca stop. Returns the line for the progress message.

    It runs before the last checks of a reboot, because it may take a while. It never raises: the reboot goes on without
    it, and the line names the seats that were not saved. One with no live tab, or on Antigravity, had nothing to save."""
    found, saved, why = {}, set(), {}
    try:
        with _save_deadline(REBOOT_SAVE_S):
            import om_admin_store as st
            import om_orca_resume
            import om_orca_window
            from om_admin_fam_pod import Native
            om_orca_resume.withdraw(op_id, boot)    # This attempt replaces what one that never ended this boot left.
            with st.admission_budget(seconds=REBOOT_SAVE_S * .75):
                found = om_orca_resume.capture_coordinators(Native('os', store=store), diagnostics=why, reboot=True)
            if found:
                with om_orca_window.capture_diagnostics_scope(why):
                    window = om_orca_window.step(lambda: om_orca_window.maintenance(store, op_id), 'restart', op_id,
                                                 'reboot', lead_settings=found, ends_agents=True)
                if window:
                    saved = {row['handle'] for row in om_orca_resume.load(window['id'])['entries']
                             if row['kind'] == 'coordinator'}
    except (Exception, _SaveExpired) as error:
        print('Saving the coordinators ended early: ' + type(error).__name__)
    read = why.get('coordinators') or {}
    left = [name.rpartition('/')[2].replace(':', '/') for name, reason in (read.get('skipped') or {}).items()
            if reason not in ('pane_unavailable', 'starts_fresh')]
    left += [row['project'] + '/' + row['binding']['objective']['objective'] for handle, row in found.items()
             if handle not in saved]
    if not left and read.get('status', 'error') == 'error':
        left = ['every coordinator']
    if not left:
        return '✅ Everything saved'
    print('Coordinators not saved before the reboot: ' + ', '.join(left))
    more = len(left) - REBOOT_SAVE_NAMES
    return ('⚠️ Not saved, may need a hand after the reboot: ' + ', '.join(name[:60] for name in left[:REBOOT_SAVE_NAMES])
            + (f' and {more} more' if more > 0 else ''))


@contextlib.contextmanager
def _saved_for_reboot(op_id, boot):
    """Take back what was saved when the reboot is refused or fails: its seats run on.

    `asked` turns true once systemd may have accepted the reboot. Then the record stays, whatever fails afterwards; it
    says nothing until the boot has changed."""
    asked = {'maybe': False}
    try:
        yield asked
    except BaseException:
        if not asked['maybe']:
            import om_orca_resume
            with contextlib.suppress(OSError, ValueError):
                om_orca_resume.withdraw(op_id, boot)
        raise


def _dispatch_reboot(store, op_id, asked, *, mark_one_tap: bool = False) -> None:
    """Record the reboot and ask for it at once. Whatever may block, such as the message, came before the last checks."""
    from om_admin_exec import dispatch
    try:
        dispatch(REBOOT_EFFECT)     # the exact effect: everything before it changed nothing
    except OSError:
        raise StepError('dispatch', 'OS could not record the reboot before asking systemd, so it asked nothing.', definite=True) from None
    if mark_one_tap and store is not None:
        import om_core as c
        store.update_state(lambda s: (s['one_tap_window'].__setitem__('reboot_dispatched', True) if isinstance(s.get('one_tap_window'), dict) else None,
                                      s.__setitem__('last_one_tap_reboot', {'op_id': op_id, 'boot_id': c.boot_id()})))
    with contextlib.suppress(Exception):
        import om_orca_maintenance as om
        if store is not None:
            om._refresh_restart_progress(store, op_id, now=time.time())
    asked['maybe'] = True
    try:
        p = _run(['systemctl', 'reboot'], timeout=60)
    except OSError:
        asked['maybe'] = False      # It never started.
        raise
    if p.returncode != 0:
        asked['maybe'] = False
        raise StepError('reboot', 'systemctl reboot exited ' + str(p.returncode) + ': ' + _tail(_text(p))[-200:])


def reboot(step, *, open_=None, store=None, read=None) -> dict:
    """systemctl reboot: save the coordinators, edit the message, repeat the checks of the plan, then reboot at once.
    Only the sealed /os_recover guard (`facts.recover_idle_guard is True`) also needs Orca idle or stopped, and
    accepts no consequence instead of finished work. This unit ends with the machine, so the step's
    result may never be written: reconcile settles the operation by its own dispatch record and the new boot id."""
    op_id, boot = step.get('op'), (step.get('facts') or {}).get('boot_id')
    if store is None and isinstance(op_id, str) and op_id:
        store = _reboot_store()
    with _saved_for_reboot(op_id, boot) as asked:
        if store is not None:
            saved = _save_coordinators(store, op_id, boot)
            with contextlib.suppress(Exception):
                import om_orca_maintenance as om
                om._emit_restart_progress(store, op_id, title='Restarting dev', steps=[saved], kind='reboot')
        try:
            _refuse_busy_reboot(step, store=store, read=read)
        except StepError:
            if store is not None:
                with contextlib.suppress(Exception):
                    import om_orca_maintenance as om
                    om._clear_restart_progress(store, op_id)
            raise
        _dispatch_reboot(store, op_id, asked)
    return {'verdict': 'reboot requested', 'native': {'requested': True}, 'data': {}}


def _refuse_local_reboot_blockers(step, *, store, read, other_consequence: str) -> None:
    facts = step.get('facts') if isinstance(step.get('facts'), dict) else {}
    recovery, accepted = facts.get('recover_idle_guard') is True, (step.get('args') or {}).get('consequence')
    if recovery and accepted:
        raise StepError('busy', 'Recovery reboot does not accept consequence overrides; nothing was rebooted.',
                        definite=True)
    tx = _transaction()
    if tx.get('status') == 'running':
        raise StepError('busy', 'A release transaction is running (' + str(tx.get('phase'))
                        + '); nothing was rebooted.', definite=True)
    state = _json(_var('machine-update-status.json'))
    if state.get('phase') not in (None, 'accepted', 'failed', 'refused'):
        raise StepError('busy', 'Machine maintenance is in phase ' + str(state.get('phase'))
                        + '; nothing was rebooted.', definite=True)
    if PACMAN_LOCK.exists():
        raise StepError('busy', 'A package transaction holds pacman\'s lock; nothing was rebooted.', definite=True)
    if store is not None and not other_consequence:
        try:
            ops = store.list(states={'starting', 'running', 'cancel-requested'})
        except Exception as error:
            raise StepError('busy', 'OS operation state could not be verified (' + type(error).__name__
                            + '); nothing was rebooted.', definite=True) from None
        cut = [o['capability'] + ' ' + o['id'] for o in ops
               if o.get('id') != step.get('op') and o.get('capability') != 'dev.reboot']
        if cut:
            raise StepError('busy', 'Live work is running (' + ', '.join(cut[:6]) + '); nothing was rebooted.',
                            definite=True)
    if recovery:
        import om_orca_maintenance as om
        try:
            _reboot_orca_idle_check(store=store, reader=read or om.owner_reader())
        except ValueError as error:
            raise StepError('busy', str(error) + ' Recovery reboot requires Orca to be idle or stopped; nothing was rebooted.',
                            definite=True) from None


def _refuse_busy_reboot(step, *, store, read) -> None:
    """What `plan_reboot` refuses, once more after the slow save and the message: work may have started meanwhile."""
    import om_neighbour
    from om_neighbour_restart import is_running_blocker, restart_blocker, split_no_answer_consequence

    recovery = (step.get('facts') or {}).get('recover_idle_guard') is True
    has_no_answer, other_consequence = split_no_answer_consequence((step.get('args') or {}).get('consequence'))
    _refuse_local_reboot_blockers(step, store=store, read=read, other_consequence=other_consequence)
    has_neighbour = True
    try:
        om_neighbour.LIST.lstat()
    except FileNotFoundError:
        has_neighbour = False
    except OSError:
        pass
    if (reason := restart_blocker()) and (is_running_blocker(reason) or recovery or not has_no_answer):
        raise StepError('busy', reason, definite=True)
    if has_neighbour:
        if store is not None:
            import om_admin_store as st
            try:
                state, op = store.state(), store.read(step['op'])
            except Exception as error:
                raise StepError('busy', 'Could not verify operation authority (' + type(error).__name__
                                + '); nothing was rebooted.', definite=True) from None
            if (state.get('mode') != 'normal' or state.get('epoch') != op.get('epoch')
                    or op.get('cancel') or op.get('state') in st.TERMINAL):
                raise StepError('busy', 'Administration stopped or operation ended; nothing was rebooted.', definite=True)
        _refuse_local_reboot_blockers(step, store=store, read=read, other_consequence=other_consequence)


def unit_start(step, *, open_=None) -> dict:
    import om_admin_capabilities as caps
    unit = step['args'].get('unit')
    if unit not in caps.START_UNITS:
        raise StepError('unit', 'Only the allowlisted oneshot units start this way.')
    p = _run(['systemctl', 'start', unit], timeout=_timeout('dev.unit.start'))
    props = _show(unit, 'Result', 'ActiveState', 'ExecMainStatus', 'InvocationID')
    if p.returncode != 0 or props.get('Result') != 'success':
        raise StepError('unit_failed', unit + ' ended with Result=' + str(props.get('Result')) + ', status '
                        + str(props.get('ExecMainStatus')) + '.')
    return {'verdict': unit + ' ran: success', 'native': props, 'data': props}


def preview_down(step, *, open_=None) -> dict:
    import om_admin_capabilities as caps
    import om_core as c
    ident = step['args'].get('id')
    if not isinstance(ident, str) or not caps.PREVIEW.fullmatch(ident):
        raise StepError('id', 'Not a preview id.')
    p = _run(_entry('preview', 'local', 'remove', ident), timeout=_timeout('dev.preview.down'))
    unit = _show('om-preview-' + ident + '.service', 'LoadState', 'ActiveState')
    record = (c.LOCAL_REG / (ident + '.json')).exists()
    if p.returncode != 0 or record or unit.get('ActiveState') not in ('inactive', 'failed'):
        raise StepError('preview_down', 'Preview ' + ident + ' is not down (exit ' + str(p.returncode) + ', record '
                        + ('kept' if record else 'gone') + ', unit ' + str(unit.get('ActiveState')) + '). '
                        + _tail(_text(p))[-200:])
    return {'verdict': 'preview ' + ident + ' stopped and its local record removed; the edge route expires on its own',
            'native': {'record': False, 'unit': unit}, 'data': {'id': ident, 'unit': unit}}


def pins_publish(step, token=None, *, open_=None) -> dict:
    from omctl.registry import PINS_UNAVAILABLE
    raise StepError('pins', PINS_UNAVAILABLE, definite=True)


def journal(step, *, open_=None) -> dict:
    import om_admin_capabilities as caps
    from om_redact import sanitize
    a = step['args']
    if a.get('unit') not in caps.JOURNAL_UNITS or type(a.get('lines')) is not int or not 1 <= a['lines'] <= 500:
        raise StepError('args', 'Only the allowlisted units, at most 500 lines.')
    argv = ['/usr/bin/journalctl', '--no-pager', '--quiet', '--output=short-iso', '--unit=' + a['unit'],
            '--lines=' + str(a['lines'])]
    if a.get('since_hours'):
        argv.append('--since=-' + str(int(a['since_hours'])) + 'h')
    p = _run(argv, timeout=60, env={'PATH': '/usr/bin', 'LANG': 'C.UTF-8', 'SYSTEMD_PAGER': ''})
    text = _text(p)[-JOURNAL_BYTES:]
    if p.returncode != 0:
        raise StepError('journal', 'journalctl exited ' + str(p.returncode) + ': ' + _tail(text, 200))
    clean, changed = sanitize(text)
    lines = len(clean.splitlines())
    return {'verdict': str(lines) + ' journal lines of ' + a['unit'] + (', redacted' if changed else ''),
            'native': {'unit': a['unit'], 'lines': lines, 'redacted': bool(changed)},
            'data': {'unit': a['unit'], 'text': clean}}


# ---------- readback for reconcile: native records only, never a guess ----------

def readback_release_install(op):
    facts = (op.get('plan') or {}).get('facts') or {}
    commit, since = facts.get('commit'), _since(op)
    if not SHA.fullmatch(str(commit)) or since is None:
        return None
    tx, now = _transaction(), installed_identity()
    started = _iso(tx.get('started_at'))
    if started is not None and started >= since and commit.startswith(str(tx.get('source_sha') or '-')):
        if tx.get('status') == 'complete' and now['commit'] == commit and _matches_planned_release(facts, tx):
            return 'succeeded'
        return 'failed' if tx.get('status') in ('failed', 'refused', 'stopped') else None
    return None


def readback_system_maintain(op):
    state, since = _json(_var('machine-update-status.json')), _since(op)
    at = _iso(state.get('updated_at'))
    # Only a record this operation's run wrote answers for it.
    if since is None or at is None or at < since or state.get('scope') != 'system' \
            or not isinstance(op.get('id'), str) or state.get('operation') != op['id']:
        return None
    if state.get('phase') == 'failed': return 'failed'
    if state.get('phase') != 'accepted': return None
    if (op.get('args') or {}).get('reboot') is not True: return 'succeeded'
    import om_core as c
    before = ((op.get('plan') or {}).get('facts') or {}).get('boot_id')
    if not before: return None
    if c.boot_id() != before:
        steps = [row for row in op.get('steps') or [] if not row.get('kind')]
        if isinstance(dispatched := (steps[-1].get('dispatch') if steps else None), dict):
            return 'succeeded' if dispatched.get('effect') == REBOOT_EFFECT else None
        with contextlib.suppress(Exception):
            rec = (st_store.state().get('last_one_tap_reboot') if (st_store := _reboot_store()) is not None else None)
            if isinstance(rec, dict) and rec.get('op_id') == op['id'] and rec.get('boot_id') == before: return 'succeeded'
        return None
    return 'succeeded' if not c.reboot_pending() else None


def readback_hermes_restart(op):
    j, since = _hermes_journal(), _since(op)
    started = _iso(j.get('started_at'))
    if since is None or started is None or started < since or j.get('reason') != 'restart':
        return None
    return {'accepted': 'succeeded', 'rolled-back': 'failed'}.get(j.get('phase'))


def readback_unit_start(op):
    unit, since = (op.get('args') or {}).get('unit'), _since(op)
    if since is None or not isinstance(unit, str):
        return None
    props = _show(unit, 'Result', 'ExecMainExitTimestamp')
    ended = _unix(props.get('ExecMainExitTimestamp'))
    if ended is None or ended < since:
        return None
    return 'succeeded' if props.get('Result') == 'success' else 'failed'


def readback_preview_down(op):
    import om_core as c
    ident = (op.get('args') or {}).get('id')
    if not isinstance(ident, str):
        return None
    unit = _show('om-preview-' + ident + '.service', 'LoadState', 'ActiveState')
    if not (c.LOCAL_REG / (ident + '.json')).exists() and unit.get('LoadState') == 'not-found':
        return 'succeeded'
    return None


def readback_orca_maintain(op):
    import om_orca_maintenance as om
    return om.readback(op)


def readback_reboot(op):
    """Succeeded only on this operation's own proof, never on some later boot alone.

    The machine must run another boot than the one the plan recorded. With a settled step, its
    dispatch record must show it reached systemctl; a step that stopped before that point (a
    refused final check, a lost executor) is never certified by a later reboot. Without a settled
    step (the unit ended with the machine), the operation must have run in the planned boot and lost
    its unit only with a later boot, never within the planned one.
    """
    import om_core as c
    before = ((op.get('plan') or {}).get('facts') or {}).get('boot_id')
    if not before or c.boot_id() == before:
        return None
    steps = [row for row in op.get('steps') or [] if not row.get('kind')]
    dispatched = steps[-1].get('dispatch') if steps else None
    if isinstance(dispatched, dict):
        return 'succeeded' if dispatched.get('effect') == REBOOT_EFFECT else None
    history = op.get('history') or []
    ran = any(row.get('state') in ('starting', 'running') and row.get('boot_id') == before for row in history)
    lost = any(row.get('state') == 'unknown' and row.get('boot_id') == before for row in history)
    return 'succeeded' if ran and not lost else None


def plan_config_replace(args, ctx) -> dict:
    """Bind the exact verified REPLACE diff SHA-256, managed paths, and disclosed live effects."""
    if args != {}:
        raise PlanError('args', 'dev.config.replace accepts no caller-supplied arguments.')
    replace_binding = (ctx or {}).get('replace_binding')
    if (not isinstance(replace_binding, dict) or not isinstance(replace_binding.get('diff_sha256'), str)
            or not isinstance(replace_binding.get('entries'), list) or not replace_binding['entries']
            or not isinstance(replace_binding.get('live_effects'), list)):
        raise PlanError('replace_card', 'dev.config.replace requires j3w1\'s verified REPLACE confirmation card.')
    return {
        'diff_sha256': replace_binding['diff_sha256'],
        'paths': [entry['path'] for entry in replace_binding['entries']],
        'live_effects': list(replace_binding['live_effects']),
        'installed_commit': replace_binding.get('installed_commit'),
    }


def config_replace(step, *, open_=None, store=None, clock=None) -> dict:
    """Apply the exact reviewed REPLACE diff through the real guarded managed-file writers."""
    import om_admin
    import om_admin_capabilities as caps
    import om_admin_store as st
    import om_release
    store = store or st.Store()
    op_id = step['op']
    facts = step.get('facts') or {}
    if step.get('args') != {}:
        raise StepError('args', 'dev.config.replace accepts no caller-supplied arguments.', definite=True)
    admin = om_admin.Admin(store, **({'wall': clock} if clock is not None else {}))
    cap = caps.get('dev.config.replace')

    def recheck():
        try:
            current_op = store.read(op_id)
            admin._effect_replace_card(current_op, cap)
        except (om_admin.Refusal, OSError, ValueError, KeyError, st.StoreError) as error:
            raise ValueError('replace_card: ' + str(error)[:240]) from None

    try:
        op = store.read(op_id)
        admin._effect_replace_card(op, cap)
    except (om_admin.Refusal, OSError, ValueError, KeyError, st.StoreError) as error:
        raise StepError('replace_card', str(error)[:260], definite=True) from None
    binding = op['replace_card']['binding']
    if (facts.get('diff_sha256') != binding['diff_sha256']
            or facts.get('paths') != [entry['path'] for entry in binding['entries']]
            or facts.get('live_effects') != binding.get('live_effects')
            or facts.get('installed_commit') != binding.get('installed_commit')):
        raise StepError('plan', 'The admitted REPLACE plan no longer matches its sealed card binding; nothing changed.',
                        definite=True)
    try:
        fresh = om_release.replace_plan_data('dev')
    except ValueError as error:
        raise StepError('replace_diff_changed', str(error)[:260], definite=True) from None
    if (fresh['diff_sha256'] != binding['diff_sha256']
            or fresh['entries'] != binding['entries']
            or fresh['live_effects'] != binding.get('live_effects')
            or fresh['installed_commit'] != binding.get('installed_commit')):
        raise StepError('replace_diff_changed', 'Hand-edited managed files changed since the REPLACE card was issued; '
                        'nothing changed. Ask for a new card.', definite=True)

    def persist_progress(progress):
        store.update(op_id, lambda o: o.update(replace_progress=progress))

    dispatch('config:replace')
    try:
        result = om_release.apply_replace_plan(
            binding['entries'], check=recheck, role='dev', on_progress=persist_progress,
        )
    except om_release.ReplaceBatchError as error:
        if not error.partial:
            raise StepError(error.code, str(error)[:260], definite=True) from None
        parts = [str(error)[:200]]
        if error.applied:
            parts.append('partially applied: ' + ', '.join(error.applied[:6]))
        if error.rollbacks:
            parts.append('rollbacks: ' + ', '.join(k + '->' + v for k, v in sorted(error.rollbacks.items())[:4]))
        if error.intents:
            parts.append('unsettled writes: ' + ', '.join(sorted(error.intents)[:6]))
        if error.native_effects:
            parts.append('effects: ' + ', '.join(k + '=' + str(v) for k, v in sorted(error.native_effects.items())[:4]))
        raise StepError(error.code, '; '.join(parts)[:500], definite=False) from None
    except ValueError as error:
        text = str(error)[:260]
        code = ('replace_card' if text.startswith('replace_card:')
                else 'replace_diff_changed' if text.startswith('replace_diff_changed:')
                else 'replace_failed')
        current_prog = (store.read(op_id).get('replace_progress') or {})
        partial = bool(current_prog.get('applied') or current_prog.get('intents') or current_prog.get('native_effects'))
        raise StepError(code, text, definite=not partial) from None
    applied = result['applied']
    return {
        'verdict': 'Applied exact reviewed REPLACE diff ' + binding['diff_sha256'] + ' to ' + str(len(applied))
                   + ' managed file(s): ' + ', '.join(applied[:6]) + (' ...' if len(applied) > 6 else '')
                   + ' (rollback copies retained).',
        'native': {'diff_sha256': binding['diff_sha256'], 'applied': applied,
                   'document': binding['document'], 'rollbacks': result['rollbacks'],
                   'native_effects': result['native_effects']},
        'data': {'diff_sha256': binding['diff_sha256'], 'applied': applied,
                 'document': binding['document'], 'rollbacks': result['rollbacks'],
                 'native_effects': result['native_effects'],
                 'systemd_reloaded': result['systemd_reloaded']},
    }


def readback_config_replace(op):
    """Succeeded only when durable per-path + native-effect progress proves completion AND
    every reviewed path and managed ledger entry matches the exact target state."""
    import om_manage
    replace_card = op.get('replace_card') if isinstance(op, dict) else None
    binding = replace_card.get('binding') if isinstance(replace_card, dict) else None
    entries = binding.get('entries') if isinstance(binding, dict) else None
    if not isinstance(entries, list) or not entries:
        return None
    progress = op.get('replace_progress') if isinstance(op, dict) else None
    if not isinstance(progress, dict) or progress.get('complete') is not True or progress.get('intents'):
        return None
    expected_paths = {entry.get('path') for entry in entries if isinstance(entry, dict)}
    if set(progress.get('applied') or ()) != expected_paths:
        return None
    required_effects = progress.get('required_effects')
    native_effects = progress.get('native_effects')
    if (not isinstance(required_effects, list) or not isinstance(native_effects, dict)
            or any(native_effects.get(key) != 'ok' for key in required_effects)):
        return None
    try:
        ledger = json.loads(om_manage.STATE.read_text()) if om_manage.STATE.exists() else {}
    except (OSError, ValueError):
        return None
    if not isinstance(ledger, dict):
        return None
    for entry in entries:
        path, kind = entry.get('path'), entry.get('kind')
        if not isinstance(path, str):
            return None
        if kind == 'replace':
            target_sha = entry.get('target_sha256')
            try:
                info, raw = om_manage.read_regular_stable(path, max_bytes=om_manage.MAX_MANAGED_BYTES,
                                                          require_single_link=True)
            except (OSError, ValueError):
                return None
            if info is None or hashlib.sha256(raw).hexdigest() != target_sha or ledger.get(path) != target_sha:
                return None
        elif kind == 'retire':
            if pathlib.Path(path).exists() or pathlib.Path(path).is_symlink() or path in ledger:
                return None
        else:
            return None
    return 'succeeded'


STEPS = {
    'dev.release.plan': (release_plan, None),
    'dev.orca.maintain': (orca_maintain, None),
    'dev.orca.status': (orca_status, None),
    'dev.reboot': (reboot, None),
    'dev.release.install': (release_install, None),
    'dev.release.auto_install_on': (auto_install_on, None),
    'dev.system.maintain': (system_maintain, None),
    'dev.config.replace': (config_replace, None),
    'dev.pins.publish': (pins_publish, None),
    'dev.hermes.restart': (hermes_restart, None),
    'dev.hermes.configure': (hermes_configure, None),
    'dev.host.check': (host_check, None),
    'dev.unit.start': (unit_start, None),
    'dev.preview.down': (preview_down, None),
    'dev.journal': (journal, None),
}
PLANNERS = {
    'dev.release.install': plan_release_install,
    'dev.release.auto_install_on': plan_auto_install_on,
    'dev.system.maintain': plan_system_maintain,
    'dev.config.replace': plan_config_replace,
    'dev.pins.publish': plan_pins,
    'dev.orca.maintain': plan_orca_maintain,
    'dev.reboot': plan_reboot,
}
NETWORK = {}
LAUNCH = {}
FRONT = {}
READBACK = {
    'dev.release.install': readback_release_install,
    'dev.system.maintain': readback_system_maintain,
    'dev.config.replace': readback_config_replace,
    'dev.hermes.restart': readback_hermes_restart,
    'dev.hermes.configure': readback_hermes_configure,
    'dev.unit.start': readback_unit_start,
    'dev.preview.down': readback_preview_down,
    'dev.orca.maintain': readback_orca_maintain,
    'dev.reboot': readback_reboot,
}
