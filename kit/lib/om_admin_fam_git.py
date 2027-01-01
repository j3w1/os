"""git.push: one exact commit, pushed through the owner's existing login from a verified thin bundle (family git).

The commit lives in the coding workers' write set (~/dev/<project> and its task worktrees): a worker
can change its refs, configuration, hooks, fsmonitor, grafts and replace objects. So the work is
split by authority, and nothing trusts the checkout beyond the bytes of objects that hash to their ids:

- PLANNER, root, at request time: the confined, network-less object reader (om_protected_tree)
  reads `sha` from the canonical repository and re-hashes it. The plan binds its tree and
  parents. A missing object or a non-commit is refused before anyone is asked.
- LAUNCH, root, in three moves:
  1. an intermediate govx step (`git.push:base`, the owner's login) asks GitHub's REST API for the
     base: the branch's tip when the branch exists, otherwise the default branch's tip. That is
     GitHub's answer, never the checkout's remote-tracking refs, which a worker can move and which
     a CE push does not update;
  2. an owner-confined unit with no network and a read-only home makes the thin bundle
     `sha ^base`, in a scratch repository of its own that only borrows the canonical repository's
     objects (GIT_ALTERNATE_OBJECT_DIRECTORIES). The checkout's configuration, hooks, refs, grafts
     and shallow file are never read. A base the checkout lacks is refused as "fetch first";
  3. root stages the bundle (1 MiB at most) and starts the push step, which receives it like a
     credential.
- STEP, in the om-govx unit: a private bare repository in the unit's own /tmp, with no Git
  configuration, hooks, fsmonitor, filters or replace objects, and https as the only protocol.
  It fetches the bundle's prerequisites and the branch's current tip from GitHub (depth 1), then
  verifies the bundle, unbundles it, checks the commit's tree and parents against the plan,
  runs fsck, and checks that the branch's tip is an ancestor of `sha`. Only then does it push
  `sha:refs/heads/<branch>`, without `+` and without --force, and read the ref back over REST.
- RECEIPT: the booked push records its own GitHub readback. Reconcile uses that receipt.

The token reaches git only through a credential helper that reads $CREDENTIALS_DIRECTORY, so it
is never in a command line or an environment.
"""
from __future__ import annotations

import hashlib
import os
import pathlib
import re
import shlex
import subprocess
import tempfile
import time
import urllib.parse

import om_admin_capabilities as caps
from om_admin_exec import StepError, _expect, credential, gh, identity
from om_core import GITHUB_USER

GIT = '/usr/bin/git'
SHA = caps.SHA
OWNER_REPO = GITHUB_USER + '/'
LOGIN = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})\Z')
DEFAULT_BRANCH = re.compile(r'(?!.*\.\.)(?!/)[A-Za-z0-9._/-]{1,200}\Z')
#: The one ref a CE bundle carries. Its name never reaches GitHub: the push names the branch.
BUNDLE_REF = 'refs/heads/om-push'
BUNDLE_HEAD = b'# v2 git bundle\n'
#: What the credential service delivers as staged data (om_admin_credential.MAX_STAGED).
MAX_BUNDLE = 1024 * 1024
BUNDLE_TIMEOUT = 120
GIT_TIMEOUT = 300
READBACK_TRIES = 3

#: No configuration but the command line's: no system or global file, no replace objects, no lazy
#: fetch, no prompt, no home.
GIT_ENV = {'PATH': '/usr/bin', 'HOME': '/nonexistent', 'LC_ALL': 'C', 'GIT_CONFIG_NOSYSTEM': '1',
           'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_NO_LAZY_FETCH': '1',
           'GIT_TERMINAL_PROMPT': '0', 'GIT_ATTR_NOSYSTEM': '1'}
#: Configuration every git in this family runs with, whatever a repository says. One pack thread:
#: the units' TasksMax counts threads, and git would start one per CPU.
GIT_SAFE = ('-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null', '-c', 'core.useReplaceRefs=false',
            '-c', 'core.commitGraph=false', '-c', 'core.multiPackIndex=false',
            '-c', 'core.attributesFile=/dev/null', '-c', 'protocol.allow=never', '-c', 'gc.auto=0',
            '-c', 'maintenance.auto=false', '-c', 'submodule.recurse=false', '-c', 'pack.threads=1')


class BundleError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def repo_of(project) -> str:
    return f'{GITHUB_USER}/{project}'


def remote_url(project) -> str:
    return 'https://github.com/' + repo_of(project) + '.git'


def _line(text, limit=200) -> str:
    """The last thing a program said, for a verdict: one line, bounded, scrubbed."""
    if isinstance(text, bytes):
        text = text.decode('utf-8', 'replace')
    lines = [line.strip() for line in (text or '').splitlines() if line.strip()]
    line = lines[-1][:limit] if lines else 'no output'
    try:
        from om_redact import sanitize
        return sanitize(line)[0]
    except ImportError:          # pragma: no cover - om_redact ships with the kit
        return line


def commit_facts(data: bytes) -> dict:
    """tree and parents of a raw commit object, read strictly from its header."""
    head = data.split(b'\n\n', 1)[0].decode('utf-8', 'replace').split('\n')
    if not head[0].startswith('tree ') or not SHA.fullmatch(head[0][5:]):
        raise ValueError('the commit names no tree')
    parents = []
    for line in head[1:]:
        if not line.startswith('parent '):
            break
        if not SHA.fullmatch(line[7:]):
            raise ValueError('the commit names a malformed parent')
        parents.append(line[7:])
    return {'tree': head[0][5:], 'parents': parents}


def bundle_header(data: bytes) -> tuple[list[str], list[tuple[str, str]]]:
    """(prerequisites, refs) of a v2 bundle, or ValueError. Nothing else is accepted."""
    end = data.find(b'\n\n')
    if not data.startswith(BUNDLE_HEAD) or end < 0 or end > 64 * 1024:
        raise ValueError('not a v2 git bundle')
    try:
        lines = data[len(BUNDLE_HEAD):end].decode('ascii').split('\n')
    except UnicodeDecodeError:
        raise ValueError('the bundle header is not ASCII') from None
    prerequisites, refs = [], []
    for line in lines:
        if line.startswith('-'):
            if not SHA.fullmatch(line[1:41]) or line[41:42] not in ('', ' '):
                raise ValueError('a malformed prerequisite')
            prerequisites.append(line[1:41])
        else:
            oid, sep, name = line.partition(' ')
            if not SHA.fullmatch(oid) or not sep or not name:
                raise ValueError('a malformed reference')
            refs.append((oid, name))
    return prerequisites, refs


# ---------- PLANNER (root, at request time) ----------

def _dev() -> pathlib.Path:
    import om_core as c
    return c.HOME / 'dev'


def plan_push(args, ctx) -> dict:
    """The commit's tree and parents, read by the confined reader and re-hashed."""
    import om_admin_families as families
    import om_protected_tree as pt
    project, sha = args['project'], args['sha']
    where = '~/dev/' + project
    try:
        kind, data = pt.fetch(_dev() / project, [sha])[sha]
    except pt.Unverified as e:
        code = 'commit_missing' if 'missing' in str(e) else 'commit_unreadable'
        raise families.PlanError(code, sha[:12] + ' cannot be read from ' + where + ': ' + str(e)[:160]) from None
    if kind != 'commit':
        raise families.PlanError('not_a_commit', sha[:12] + ' is a ' + kind + ' in ' + where + ', not a commit.')
    try:
        return commit_facts(data)
    except ValueError as e:
        raise families.PlanError('not_a_commit', sha[:12] + ' in ' + where + ': ' + str(e) + '.') from None


# ---------- LAUNCH (root) ----------

def _bundle_script() -> str:
    """$1 the borrowed objects, $2 sha, $3 base, $4 the size limit. Exit 3: sha absent, 4: base absent,
    5: too large, 6: nothing new. The scratch repository is the unit's own; the checkout's is never read."""
    g = ' '.join(shlex.quote(word) for word in (GIT, *GIT_SAFE))
    return '\n'.join((
        'set -eu',
        'g() { ' + g + ' "$@"; }',
        't=$(mktemp -d)',
        'trap \'rm -rf "$t"\' EXIT',
        'g init -q --bare --template= -b om-push "$t/r.git"',
        'export GIT_DIR="$t/r.git" GIT_ALTERNATE_OBJECT_DIRECTORIES="$1"',
        'g cat-file -e "$2^{commit}" 2>/dev/null || exit 3',
        'g cat-file -e "$3^{commit}" 2>/dev/null || exit 4',
        'if g merge-base --is-ancestor "$2" "$3"; then exit 6; fi',
        'g update-ref ' + BUNDLE_REF + ' "$2"',
        'g bundle create -q --version=2 "$t/push.bundle" ' + BUNDLE_REF + ' "^$3"',
        'test "$(wc -c < "$t/push.bundle")" -le "$4" || exit 5',
        'cat "$t/push.bundle"',
    ))


def bundle_argv(project, sha, base, *, as_root=True, limit=MAX_BUNDLE, unit=None) -> list[str]:
    """The owner-confined bundle maker: the owner's uid without privileges, no network, nothing of
    the home writable, no ~/.ssh; its stdout is the bundle."""
    objects = str(_dev() / project / '.git' / 'objects')
    command = ['/bin/sh', '-c', _bundle_script(), 'om-git-bundle', objects, sha, base, str(limit)]
    env = [k + '=' + v for k, v in GIT_ENV.items()]
    if not as_root:
        return ['/usr/bin/env', '-i', *env, *command]
    import om_core as c
    import uuid
    from om_policy import owner_terminal_props
    unit = unit or 'om-owner-bundle-' + uuid.uuid4().hex[:12] + '.service'
    props = ['NoNewPrivileges=yes', 'PrivateNetwork=yes', 'ProtectSystem=strict', 'ProtectHome=read-only', 'PrivateTmp=yes',
             'PrivateDevices=yes', 'PrivatePIDs=yes', 'CapabilityBoundingSet=', 'RestrictSUIDSGID=yes', 'LockPersonality=yes',
             'InaccessiblePaths=-' + str(c.HOME / '.ssh') + ' -/run/dbus -/run/user -/root', 'UMask=0077',
             'RuntimeMaxSec=' + str(BUNDLE_TIMEOUT), 'MemoryMax=1G', 'TasksMax=32']
    props += owner_terminal_props(unit)
    return (['systemd-run', '--quiet', '--collect', '--wait', '--pipe', '--service-type=exec', '--expand-environment=no',
             '--uid=' + c.OWNER, '--gid=' + c.OWNER, '--unit=' + unit] + ['--property=' + p for p in props]
            + ['--setenv=' + e for e in env] + ['--', *command])


BUNDLE_EXITS = {
    3: ('commit_missing', 'the commit is no longer in ~/dev/{project}'),
    4: ('fetch_first', '~/dev/{project} lacks the remote base {base12}: fetch first, then ask again'),
    5: ('bundle_too_large', 'the bundle from {base12} to {sha12} exceeds 1 MiB'),
    6: ('nothing_to_push', '{sha12} is already contained in the remote base {base12}'),
}


def make_bundle(project, sha, base, runner, *, as_root=None, limit=MAX_BUNDLE) -> bytes:
    """The thin bundle `sha ^base`, checked here before root stages it."""
    as_root = os.geteuid() == 0 if as_root is None else as_root
    try:
        rc, out, err = runner(bundle_argv(project, sha, base, as_root=as_root, limit=limit), timeout=BUNDLE_TIMEOUT + 60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise BundleError('bundle_failed', 'the bundle unit did not run (' + type(e).__name__ + ').') from None
    if rc in BUNDLE_EXITS:
        code, text = BUNDLE_EXITS[rc]
        raise BundleError(code, text.format(project=project, base12=base[:12], sha12=sha[:12]) + '.')
    if rc != 0:
        raise BundleError('bundle_failed', 'git bundle failed (exit ' + str(rc) + '): ' + _line(err))
    if len(out) > limit:
        raise BundleError('bundle_too_large', 'the bundle exceeds ' + str(limit) + ' bytes.')
    try:
        _, refs = bundle_header(out)
    except ValueError as e:
        raise BundleError('bundle_failed', 'the bundle unit returned no bundle: ' + str(e) + '.') from None
    if refs != [(sha, BUNDLE_REF)]:
        raise BundleError('bundle_failed', 'the bundle does not carry exactly ' + sha[:12] + '.')
    return out


def _stop(admin, op_id, code, verdict) -> dict:
    """End the operation before anything was pushed: failed, or safely stopped after a cancel."""
    import om_admin_store as st
    def mutate(o):
        admin._control_state()
        if o['state'] == 'cancel-requested':
            o['state'] = 'safely-stopped'
        elif o['state'] in ('starting', 'running'):
            o['state'] = 'failed'
        o['verdict'] = (code + ': ' + verdict)[:300]
        if o['state'] == 'failed':
            st.record_failure(o, code, verdict, verdict=o['verdict'])
    op = admin.store.update(op_id, mutate)
    try:
        admin.start_waiting()
    except Exception:           # a waiting operation's own start failure is its own record's business
        pass
    return {'op': admin.view(op), 'run': 'stopped', 'error': code}


def _has_push_step(op) -> bool:
    return isinstance(op, dict) and any(not s.get('kind') for s in op.get('steps') or ())


def launch_push(admin, op, cap) -> dict:
    """Probe the remote base, bundle against it, stage, then start the push step."""
    probe = admin.launch_step(op, cap, kind='base')
    return _launch_push_after_probe(admin, op, cap, probe)


def already_at_sha(op, result) -> bool:
    if not isinstance(result, dict) or not isinstance(data := result.get('data'), dict):
        return False
    args = op['args']
    return (bool(result) and result.get('ok') is True and data.get('branch_exists') is True
            and data.get('base') == args['sha'] and data.get('base_ref') == 'refs/heads/' + args['branch'])


def push_receipt_matches(op, result) -> bool:
    if not isinstance(result, dict) or result.get('ok') is not True:
        return False
    data, native = result.get('data'), result.get('native')
    if not isinstance(data, dict) or not isinstance(native, dict):
        return False
    args = op['args']
    return (data.get('repo') == repo_of(args['project']) and data.get('branch') == args['branch']
            and data.get('sha') == native.get('sha') == args['sha']
            and native.get('ref') == 'refs/heads/' + args['branch']
            and native.get('status') in ('created', 'fast-forward', 'up to date'))


def settle_noop(admin, op, result):
    """Settle from this operation's booked base probe, including a cancel during settlement."""
    import om_core as c
    from om_admin import stop_crossed_or_unproven, too_late

    def settle(o):
        if (o['state'] not in ('running', 'cancel-requested', 'unknown') or o.get('created_at') != op.get('created_at')
                or not o['steps'] or o['steps'] != op['steps'] or o['steps'][-1].get('kind') != 'base'
                or o['steps'][-1].get('state') != 'succeeded' or o.get('pending_settle')
                or _has_push_step(o) or not already_at_sha(o, result)):
            return False
        stopped = stop_crossed_or_unproven(o, admin._control_state())
        cancelled = stopped or o.get('cancel') or o['state'] == 'cancel-requested'
        if stopped and not o.get('cancel'):
            o['cancel'] = too_late(o, {'reason': 'stop: administration stopped or the control history is incomplete',
                                      'at': c.iso_now().isoformat()})
        if cancelled and o['state'] == 'running':
            o['state'] = 'cancel-requested'
            return True
        o.pop('needs_check', None)
        o.update(state='completed-after-cancel' if cancelled else 'succeeded',
                 verdict=o['args']['branch'] + ' already is ' + o['args']['sha'][:12]
                 + ' on GitHub; nothing was pushed')
        return True

    changed, current = admin._update_if_guarded(op['id'], settle)
    if changed and current['state'] == 'cancel-requested':
        return admin._update_if_guarded(op['id'], settle)
    return changed, current


def _launch_push_after_probe(admin, op, cap, probe) -> dict:
    args = op['args']
    op = admin.store.read(op['id'])
    result = probe.get('result') or {}
    if already_at_sha(op, result):
        changed, op = settle_noop(admin, op, result)
        if changed:
            try:
                admin.start_waiting()
            except Exception:
                pass
        if not op.get('pending_settle'):
            return {'op': admin.view(op), 'run': 'already'}
    if op['state'] == 'cancel-requested':
        return _stop(admin, op['id'], 'cancelled', 'cancelled before anything was pushed')
    if op['state'] != 'running':
        # Settle already finished it: the probe failed or left no result.
        return {'op': admin.view(op), 'run': 'stopped', 'error': probe.get('error') or op.get('verdict')}
    if result.get('ok') is not True:
        return _stop(admin, op['id'], 'base_unknown', 'the remote base could not be read: '
                     + str(result.get('verdict') or probe.get('error') or 'no result'))
    data = result.get('data') or {}
    base, exists = str(data.get('base') or ''), data.get('branch_exists') is True
    if not SHA.fullmatch(base):
        return _stop(admin, op['id'], 'base_unknown', 'the probe returned no base commit')
    seen = {'base': base, 'base_ref': str(data.get('base_ref') or '')[:256], 'branch_exists': exists}

    def record_base(o):
        admin._control_state()
        o['bundle'] = seen

    op = admin.store.update(op['id'], record_base)
    admin._check_operation_publication(op)
    try:
        bundle = make_bundle(args['project'], args['sha'], base, admin.runner)
    except BundleError as e:
        return _stop(admin, op['id'], e.code, str(e))

    def record_bundle(o):
        admin._control_state()
        o['bundle'].update(bytes=len(bundle), sha256=hashlib.sha256(bundle).hexdigest())

    op = admin.store.update(op['id'], record_bundle)
    admin._check_operation_publication(op)
    if op['state'] == 'cancel-requested':
        return _stop(admin, op['id'], 'cancelled', 'cancelled before the push started')
    import om_admin as adm
    try:
        admin.stage(op['id'], 'bundle', bundle)
    except adm.Refusal as e:
        if e.code in adm.CONTROL_REFUSAL_CODES:
            raise
        return _stop(admin, op['id'], 'bundle_refused', str(e))
    import om_admin_store as st
    try:
        return admin.launch_step(op, cap, extra=('bundle',))
    except (adm.Refusal, st.StoreError) as e:
        if (isinstance(e, adm.Refusal) and e.code in adm.CONTROL_REFUSAL_CODES) or isinstance(e, st.ControlStateError):
            raise
        # The mode or the store changed since the probe: the push never starts, and its bundle goes.
        try:
            current = admin.store.read(op['id'])
        except (OSError, ValueError, st.StoreError):
            current = None
        if isinstance(current, dict) and not _has_push_step(current):
            (admin.store.root / 'src' / (op['id'] + '.bundle')).unlink(missing_ok=True)
            return _stop(admin, op['id'], getattr(e, 'code', 'cancelled'), str(e))
        raise


# ---------- STEPS (inside the om-govx unit) ----------

def _checked(step) -> tuple[str, str, str, str]:
    """The inputs again, inside the unit: admission validated them, the executor does not assume it."""
    args = step.get('args') or {}
    project, branch, sha, owner = args.get('project'), args.get('branch'), args.get('sha'), step.get('owner')
    if step.get('capability') != 'git.push' or not isinstance(project, str) or not caps.PROJECT.fullmatch(project):
        raise StepError('args', 'The step does not name a project to push to.')
    if not isinstance(branch, str) or not caps.BRANCH.fullmatch(branch):
        raise StepError('branch', 'OS pushes only allowed task branches.')
    if '..' in branch or branch.endswith('.lock'):
        raise StepError('branch', 'git refuses a branch named ' + branch[:80] + '.')
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        raise StepError('args', 'The step does not name a full commit id.')
    if not isinstance(owner, str) or not LOGIN.fullmatch(owner):
        raise StepError('args', 'The step does not name the owner.')
    return project, branch, sha, owner


def remote_ref(token, repo, branch, *, open_=None) -> str | None:
    """The commit refs/heads/<branch> names on GitHub, or None when there is no such branch."""
    status, _, value = gh(token, 'GET', '/repos/' + repo + '/git/ref/heads/' + urllib.parse.quote(branch, safe='/'),
                          open_=open_)
    if status == 404:
        return None
    _expect(status, value)
    target = value.get('object') if isinstance(value, dict) else None
    if not isinstance(target, dict) or value.get('ref') != 'refs/heads/' + branch or target.get('type') != 'commit' \
            or not SHA.fullmatch(str(target.get('sha'))):
        raise StepError('github', 'GitHub answered an unexpected shape for refs/heads/' + branch[:80] + '.')
    return target['sha']


def git_push_base(step, token, *, open_=None):
    """The intermediate probe: the base the bundle is made against, from GitHub itself."""
    project, branch, _, owner = _checked(step)
    repo = repo_of(project)
    who = identity(token, owner, open_=open_)
    tip = remote_ref(token, repo, branch, open_=open_)
    if tip:
        base, base_ref = tip, 'refs/heads/' + branch
    else:
        status, _, value = gh(token, 'GET', '/repos/' + repo, open_=open_)
        _expect(status, value)
        default = value.get('default_branch') if isinstance(value, dict) else None
        if not isinstance(default, str) or not DEFAULT_BRANCH.fullmatch(default):
            raise StepError('github', 'GitHub names no usable default branch for ' + repo + '.')
        base, base_ref = remote_ref(token, repo, default, open_=open_), 'refs/heads/' + default
        if not base:
            raise StepError('github', repo + ' has no ' + default[:80] + ' to branch from.')
    data = {'base': base, 'base_ref': base_ref, 'branch_exists': bool(tip)}
    return {'verdict': 'the base of ' + branch + ' is ' + base_ref + ' at ' + base[:12],
            'native': {'login': who['login'], **data}, 'data': data}


def executor_config(owner) -> tuple:
    """https only, no redirects, fsck on transfer, and the one credential helper: it prints the
    owner's login and the token file the credential service delivered, for github.com only."""
    helper = ('!f() { test "$1" = get || exit 0; echo username=' + owner + '; printf password=; '
              'cat "$CREDENTIALS_DIRECTORY/github-native"; echo; }; f')
    return ('-c', 'protocol.https.allow=always', '-c', 'http.followRedirects=false', '-c', 'transfer.fsckObjects=true',
            '-c', 'fetch.recurseSubmodules=false', '-c', 'push.recurseSubmodules=no', '-c', 'credential.helper=',
            '-c', 'credential.https://github.com.helper=' + helper, '-c', 'credential.interactive=never')


def _run(argv, *, env, cwd, timeout):
    return subprocess.run(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)


class _Git:
    """git in the private repository: the family's fixed configuration, a clean environment."""

    def __init__(self, repo, credentials, owner, run=None):
        self.repo, self.run = repo, run or _run
        self.config = (*GIT_SAFE, *executor_config(owner))
        self.env = dict(GIT_ENV, CREDENTIALS_DIRECTORY=str(credentials))

    def __call__(self, *args, code='git', what=None, check=True):
        argv = [GIT, *self.config, '--git-dir=' + str(self.repo), *args]
        try:
            p = self.run(argv, env=dict(self.env), cwd=str(self.repo.parent), timeout=GIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise StepError('timeout', 'git ' + args[0] + ' did not finish in ' + str(GIT_TIMEOUT) + ' s.') from None
        if check and p.returncode != 0:
            raise StepError(code, (what or 'git ' + args[0] + ' failed') + ' (exit ' + str(p.returncode) + '): '
                            + _line(p.stderr))
        return p


def git_push(step, token, *, open_=None, run=None, credentials=None, sleep=time.sleep):
    """Verify the staged bundle in a private repository, push sha:refs/heads/<branch>, read it back."""
    project, branch, sha, owner = _checked(step)
    facts = step.get('facts')
    if not isinstance(facts, dict) or not SHA.fullmatch(str(facts.get('tree'))) or \
            not isinstance(facts.get('parents'), list) or not all(SHA.fullmatch(str(p)) for p in facts['parents']):
        raise StepError('plan', 'The plan bound no commit facts; nothing was pushed.')
    repo, url = repo_of(project), remote_url(project)
    directory = credentials or os.environ.get('CREDENTIALS_DIRECTORY') or ''
    who = identity(token, owner, open_=open_)
    data = credential('bundle', directory)
    if len(data) > MAX_BUNDLE:
        raise StepError('too_large', 'The staged bundle exceeds ' + str(MAX_BUNDLE) + ' bytes; nothing was pushed.')
    try:
        prerequisites, refs = bundle_header(data)
    except ValueError as e:
        raise StepError('bundle', 'The staged data is not an OS bundle: ' + str(e) + '.') from None
    if refs != [(sha, BUNDLE_REF)]:
        raise StepError('bundle', 'The bundle does not carry exactly the planned commit.')
    tip = remote_ref(token, repo, branch, open_=open_)
    if tip == sha:
        return {'verdict': branch + ' already is ' + sha[:12] + ' on GitHub; nothing was pushed',
                'native': {'login': who['login'], 'ref': 'refs/heads/' + branch, 'sha': sha, 'previous': tip,
                           'status': 'up to date'},
                'data': {'repo': repo, 'branch': branch, 'sha': sha, 'previous': tip, 'created': False}}
    with tempfile.TemporaryDirectory(prefix='om-push-') as tmp:
        private = pathlib.Path(tmp) / 'r.git'
        git = _Git(private, directory, owner, run)
        init = [GIT, *GIT_SAFE, 'init', '-q', '--bare', '--template=', '-b', 'om-push', str(private)]
        p = git.run(init, env=dict(git.env), cwd=tmp, timeout=GIT_TIMEOUT)
        if p.returncode != 0:
            raise StepError('git', 'git init failed: ' + _line(p.stderr))
        path = pathlib.Path(tmp) / 'push.bundle'
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        wanted = sorted(set(prerequisites) | ({tip} if tip else set()))
        if wanted:
            git('fetch', '-q', '--depth=1', '--no-tags', '--no-write-fetch-head', url, *wanted, code='fetch',
                what='The bundle\'s base or the branch\'s tip could not be fetched from GitHub')
        git('bundle', 'verify', '-q', str(path), code='bundle_verify', what='The bundle does not apply to GitHub\'s history')
        git('bundle', 'unbundle', str(path), code='unbundle', what='The bundle could not be unpacked')
        git('update-ref', BUNDLE_REF, sha, code='unbundle', what='The bundle does not hold ' + sha[:12])
        if tip:
            git('update-ref', 'refs/ce/tip', tip)
        try:
            got = commit_facts(git('cat-file', 'commit', sha, code='unbundle').stdout)
        except ValueError as e:
            raise StepError('plan_mismatch', sha[:12] + ' is not a well-formed commit: ' + str(e) + '.') from None
        if got != {'tree': facts['tree'], 'parents': list(facts['parents'])}:
            raise StepError('plan_mismatch', 'The bundled commit\'s tree or parents differ from the plan; '
                            'nothing was pushed.')
        git('fsck', '--no-dangling', '--no-progress', code='fsck', what='fsck refused the bundled objects')
        for base in prerequisites:
            if git('merge-base', '--is-ancestor', base, sha, check=False).returncode != 0:
                raise StepError('bundle', 'The bundle\'s base ' + base[:12] + ' is not an ancestor of ' + sha[:12] + '.')
        if tip and git('merge-base', '--is-ancestor', tip, sha, check=False).returncode != 0:
            raise StepError('non_fast_forward', branch + ' is at ' + tip[:12] + ' on GitHub, which ' + sha[:12]
                            + ' does not descend from; OS never force-pushes. Nothing was pushed.')
        # A pushed workflow runs with its own permissions, on push, before anyone reviews it (the self-hosted
        # runner included). That is a consequence the owner is told first: it needs one, stated in the request.
        if not (step.get('args') or {}).get('consequence'):
            for base in sorted(set(prerequisites) | ({tip} if tip else set())):
                if git('diff-tree', '--quiet', '-r', base, sha, '--', '.github', check=False).returncode != 0:
                    raise StepError('workflow_change', sha[:12] + ' changes .github since ' + base[:12] + ': its '
                                    'workflows run on push, the self-hosted runner too. Say so in consequence and ask '
                                    'again. Nothing was pushed.')
        # No '+', no --force: GitHub and git itself refuse anything but a fast-forward or a new branch.
        from om_admin_exec import dispatch
        from om_admin_fam_github import guard_write
        guard_write(token, repo, open_, {'branch': branch}, directory=directory,
                    push=lambda scan: scan.commits(private, sha, wanted, run=lambda *args: git(*args).stdout))
        dispatch('git:push')
        p = git('push', '--porcelain', '--no-verify', '--recurse-submodules=no', url, sha + ':refs/heads/' + branch,
                check=False)
    status, summary = None, ''
    for line in p.stdout.decode('utf-8', 'replace').splitlines():
        fields = line.split('\t')
        if len(fields) >= 3 and fields[1].endswith(':refs/heads/' + branch):
            status, summary = fields[0], fields[2]
    if status == '!':
        raise StepError('push_rejected', 'GitHub refused the push: ' + _line(summary) + '.')
    if p.returncode != 0 or status not in (' ', '*', '='):
        raise StepError('push', 'git push failed (exit ' + str(p.returncode) + '): ' + _line(p.stderr or summary))
    now = None
    for attempt in range(READBACK_TRIES):
        now = remote_ref(token, repo, branch, open_=open_)
        if now == sha:
            break
        sleep(1 + attempt)
    else:
        raise StepError('readback', 'After the push GitHub shows ' + branch + ' at ' + (now or 'nothing')[:12]
                        + ', not ' + sha[:12] + '.')
    data = {'repo': repo, 'branch': branch, 'sha': now, 'previous': tip, 'created': tip is None}
    return {'verdict': 'pushed ' + sha[:12] + ' to ' + repo + ' ' + branch + (' (new branch)' if tip is None else ''),
            'native': {'login': who['login'], 'ref': 'refs/heads/' + branch, 'sha': now, 'previous': tip,
                       'status': {'*': 'created', ' ': 'fast-forward', '=': 'up to date'}[status]},
            'data': data}


STEPS = {
    'git.push': (git_push, 'github-native'),
    # Intermediate, internal: run only as a step of kind 'base' of a git.push operation.
    'git.push:base': (git_push_base, 'github-native'),
}
PLANNERS = {'git.push': plan_push}
# github.com and api.github.com are public addresses: govx_props denies only local networks.
NETWORK = {}
LAUNCH = {'git.push': launch_push}
FRONT = {}
READBACK = {}
