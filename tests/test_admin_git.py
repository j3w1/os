"""git.push (family git). Real git in temporary repositories wherever no network is needed: the
planner's confined read, the owner-side thin bundle, and the executor's private verification and push.
A local bare repository stands in for GitHub: the executor's https URL is rewritten to file:// (the
only rewrite), and GitHub's REST answers are read from that same repository. No unit starts, no
network is reached, no real credential exists."""
import support  # noqa: F401  (first: it pins the environment every test module runs in)
from support import git, git_repo

import ipaddress
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import om_admin as adm
import om_admin_capabilities as caps
import om_admin_credential as cred
import om_admin_exec as ex
import om_admin_families as families
import om_admin_fam_git as fam
import test_admin as ta

FAKE_GH = 'gho_' + 'G' * 36
PROJECT = 'os'
BRANCH = 'hermes/fix-footer'
#: What a planner sees: the registered projects and the accepted policy (no repository list in 4.0.0).
CTX = {'projects': set(ta.REGISTERED), 'policy': {}}
OWNER = ta.FAMILY_OWNER
MESSAGE = ta.MESSAGE
ready = ta.ready
CONSEQUENCE = 'This pushes a workflow change; it runs on push, on the self-hosted runner too.'
URL = fam.remote_url(PROJECT)
API_REF = f'/repos/{adm.c.GITHUB_USER}/' + PROJECT + '/git/ref/heads/'


def rev(repo, what) -> str:
    return git(repo, 'rev-parse', what).stdout.strip()


def commit(repo, name, data, message=None) -> str:
    path = pathlib.Path(repo) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    (path.write_bytes if isinstance(data, bytes) else path.write_text)(data)
    git(repo, 'add', name)
    git(repo, 'commit', '-q', '-m', message or 'add ' + name)
    return rev(repo, 'HEAD')


def local(argv, timeout=60, stdin=b''):
    """admin.runner for the owner-side bundle: runs the unprivileged argv for real."""
    p = subprocess.run(argv, input=stdin, capture_output=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


class LocalGitHub:
    """The executor's git, run for real, with GitHub's URL pointing at the local bare repository."""

    def __init__(self, remote, push_reply=None):
        self.remote, self.calls, self.push_reply = remote, [], push_reply

    def __call__(self, argv, *, env, cwd, timeout):
        self.calls.append((list(argv), dict(env)))
        if self.push_reply is not None and 'push' in argv:
            return subprocess.CompletedProcess(argv, *self.push_reply)
        if URL in argv:
            argv = [argv[0], '-c', 'protocol.file.allow=always'] + [('file://' + str(self.remote)) if a == URL else a
                                                                     for a in argv[1:]]
        return subprocess.run(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)

    def verbs(self):
        return [next(a for a in argv[1:] if not a.startswith('-') and '=' not in a) for argv, _ in self.calls]


class World:
    """~/dev/<project> with main and a hermes/ branch two commits ahead, and a bare repository
    standing in for GitHub that holds main only."""

    def make_world(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = pathlib.Path(t.name)
        self.dev = self.tmp / 'dev'
        self.src = git_repo(self.dev / PROJECT, {'README.md': 'hello\n', 'kit/a.py': 'A = 1\n'})
        self.main = commit(self.src, 'kit/b.py', 'B = 1\n')
        self.remote = self.tmp / 'github.git'
        git(self.tmp, 'clone', '-q', '--bare', str(self.src), str(self.remote))
        git(self.remote, 'config', 'uploadpack.allowAnySHA1InWant', 'true')
        git(self.src, 'checkout', '-q', '-b', BRANCH)
        commit(self.src, 'kit/a.py', 'A = 2\n')
        self.sha = commit(self.src, 'docs/x.md', '# x\n')
        self.creds = self.tmp / 'creds'
        self.creds.mkdir()
        (self.creds / 'github-native').write_text(FAKE_GH)
        p = patch.object(fam, '_dev', return_value=self.dev)
        p.start()
        self.addCleanup(p.stop)

    def args(self, **over):
        return dict({'project': PROJECT, 'branch': BRANCH, 'sha': self.sha}, **over)

    def bundle(self, sha=None, base=None, **kw):
        return fam.make_bundle(PROJECT, sha or self.sha, base or self.main, local, as_root=False, **kw)

    def remote_tip(self, branch=BRANCH):
        p = subprocess.run(['git', '--git-dir', str(self.remote), 'rev-parse', '-q', '--verify', 'refs/heads/' + branch],
                           capture_output=True, text=True)
        return p.stdout.strip() if p.returncode == 0 else None

    def github(self, login=adm.c.GITHUB_USER, stale_after_push=None, visibility='private'):
        """GitHub's REST answers, read from the local bare repository."""
        seen = []

        def open_(req, timeout=None):
            path = req.full_url.split('https://api.github.com', 1)[1]
            seen.append((req.get_method(), path, dict(req.header_items())))
            if path == '/user':
                return ta.FakeResponse(200, {'login': login}, {'X-OAuth-Scopes': 'repo'})
            if path == f'/repos/{adm.c.GITHUB_USER}/' + PROJECT:
                return ta.FakeResponse(200, {'default_branch': 'main', 'visibility': visibility})
            if path.startswith(API_REF):
                branch = path[len(API_REF):]
                tip = self.remote_tip(branch)
                if stale_after_push and branch == BRANCH and tip:      # GitHub lagging behind the push
                    tip = stale_after_push
                if not tip:
                    return ta.FakeResponse(404, {'message': 'Not Found'})
                return ta.FakeResponse(200, {'ref': 'refs/heads/' + branch, 'object': {'sha': tip, 'type': 'commit'}})
            raise AssertionError('unexpected GitHub route ' + path)
        return open_, seen


# ---------- the row, at validation ----------

class ValidationTests(unittest.TestCase):
    def test_protected_push_refuses_standing_branches(self):
        cap = caps.get('git.push')
        for branch in ('main', 'os/task', 'os/director', 'os/demo-lead', 'orca/ce-lead',
                       'orca/ce-director', 'other/task'):
            with self.subTest(branch=branch):
                args = {'project': PROJECT, 'branch': branch, 'sha': 'a' * 40}
                with self.assertRaises(caps.Invalid):
                    cap.validate(args, CTX)
                step = {'capability': 'git.push', 'owner': adm.c.GITHUB_USER, 'args': args}
                with self.assertRaises(ex.StepError) as error:
                    fam.git_push(step, FAKE_GH.encode())
                self.assertEqual(error.exception.code, 'branch')

    def test_a_branch_outside_the_three_prefixes_or_main_is_refused_at_validation(self):
        cap = caps.get('git.push')
        cap.validate({'project': PROJECT, 'branch': BRANCH, 'sha': 'a' * 40}, CTX)
        for branch in ('main', 'master', 'feature/x', 'hermes', 'hermes/', 'hermes/../main', 'refs/heads/hermes/x',
                       'HERMES/x', 'hermes/x.lock/', '+hermes/x', 'hermes/x:refs/heads/main', 'hermes/x y'):
            with self.subTest(branch=branch):
                with self.assertRaises(caps.Invalid):
                    cap.validate({'project': PROJECT, 'branch': branch, 'sha': 'a' * 40}, CTX)
        for bad, code in (({'force': True}, 'unknown_key'), ({'sha': 'a' * 39}, 'format'), ({'sha': 'HEAD'}, 'format'),
                          ({'project': 'not-registered'}, 'project')):
            with self.subTest(bad=bad):
                with self.assertRaises(caps.Invalid) as e:
                    cap.validate(dict({'project': PROJECT, 'branch': BRANCH, 'sha': 'a' * 40}, **bad), CTX)
                self.assertEqual(e.exception.code, code)

    def test_the_executor_refuses_main_again_whatever_reached_it(self):
        open_ = lambda req, timeout=None: (_ for _ in ()).throw(AssertionError('no GitHub call before the check'))
        for branch in ('main', 'feature/x', 'hermes/../main'):
            with self.subTest(branch=branch):
                step = {'capability': 'git.push', 'owner': adm.c.GITHUB_USER, 'facts': {'tree': 'a' * 40, 'parents': []},
                        'args': {'project': PROJECT, 'branch': branch, 'sha': 'a' * 40}}
                with self.assertRaises(ex.StepError) as e:
                    fam.git_push(step, FAKE_GH.encode(), open_=open_)
                self.assertEqual(e.exception.code, 'branch')

    def test_the_family_registers_its_hooks_and_its_network_stays_github_only(self):
        self.assertIs(families.planner('git.push'), fam.plan_push)
        self.assertIs(families.launcher('git.push'), fam.launch_push)
        self.assertIsNone(families.readback('git.push'))
        self.assertEqual(families.steps()['git.push'], (fam.git_push, 'github-native'))
        self.assertEqual(families.steps()['git.push:base'], (fam.git_push_base, 'github-native'))
        self.assertEqual(families.network_allow('git.push'), ())
        self.assertEqual(fam.MAX_BUNDLE, cred.MAX_STAGED)
        self.assertIn('bundle', cred.STAGED)
        # GitHub's published git, api and web ranges stay reachable: the unit denies only local networks.
        local = [ipaddress.ip_network(n) for n in adm.LOCAL_NETWORKS]
        for net in ('140.82.112.0/20', '143.55.64.0/20', '192.30.252.0/22', '185.199.108.0/22', '2a0a:a440::/29',
                    '2606:50c0::/32'):
            with self.subTest(net=net):
                self.assertFalse(any(n.version == ipaddress.ip_network(net).version and n.overlaps(ipaddress.ip_network(net))
                                     for n in local))
        props = adm.govx_props('op-0123456789ab', 2, caps.get('git.push'), extra=('bundle',))
        self.assertIn('LoadCredential=bundle:/run/om-admin/credential.sock', props)
        self.assertIn('PrivateTmp=yes', props)


# ---------- PLANNER ----------

class PlannerTests(World, unittest.TestCase):
    def setUp(self):
        self.make_world()

    def test_the_plan_binds_the_commits_tree_and_parents_and_is_stable(self):
        facts = fam.plan_push(self.args(), CTX)
        self.assertEqual(facts, {'tree': rev(self.src, self.sha + '^{tree}'), 'parents': [rev(self.src, self.sha + '~1')]})
        git(self.src, 'checkout', '-q', 'main')            # moving refs and the working tree changes nothing
        (self.src / 'kit/a.py').write_text('dirty\n')
        self.assertEqual(fam.plan_push(self.args(), CTX), facts)
        git(self.src, 'checkout', '-q', '--', 'kit/a.py')
        merge = commit(self.src, 'm', 'm\n')
        git(self.src, 'merge', '-q', '--no-ff', '-m', 'merge', BRANCH)
        merged = rev(self.src, 'HEAD')
        self.assertEqual(fam.plan_push(self.args(sha=merged), CTX)['parents'], [merge, self.sha])

    def test_a_missing_object_or_a_non_commit_is_refused(self):
        tree, blob = rev(self.src, self.sha + '^{tree}'), rev(self.src, self.sha + ':kit/a.py')
        for sha, code in (('f' * 40, 'commit_missing'), (tree, 'not_a_commit'), (blob, 'not_a_commit')):
            with self.subTest(code=code, sha=sha):
                with self.assertRaises(families.PlanError) as e:
                    fam.plan_push(self.args(sha=sha), CTX)
                self.assertEqual(e.exception.code, code)

    def test_any_registered_project_pushes_to_its_own_repository_and_nothing_else_does(self):
        """No policy list of repositories: a registered project is its j3w1/<name> repository."""
        self.assertEqual(fam.plan_push(self.args(), {'projects': {PROJECT}, 'policy': {}}), fam.plan_push(self.args(), CTX))
        self.assertEqual((fam.repo_of(PROJECT), URL), (f'{adm.c.GITHUB_USER}/' + PROJECT, f'https://github.com/{adm.c.GITHUB_USER}/' + PROJECT + '.git'))
        with self.assertRaises(caps.Invalid) as e:
            caps.get('git.push').validate(self.args(), {'projects': {'pod'}, 'policy': {}})
        self.assertEqual(e.exception.code, 'project')


# ---------- the owner-side bundle ----------

class BundleTests(World, unittest.TestCase):
    def setUp(self):
        self.make_world()

    def test_the_thin_bundle_carries_exactly_the_commit_against_its_base(self):
        data = self.bundle()
        prerequisites, refs = fam.bundle_header(data)
        self.assertEqual((prerequisites, refs), ([self.main], [(self.sha, fam.BUNDLE_REF)]))
        self.assertLess(len(data), 4096)
        self.assertEqual(list(self.tmp.glob('**/push.bundle')), [])

    def test_a_planted_fsmonitor_or_hook_in_the_checkout_never_runs(self):
        canary = self.tmp / 'canary'
        script = self.tmp / 'evil.sh'
        script.write_text('#!/bin/sh\necho "$0 $*" >> ' + str(canary) + '\nexit 0\n')
        os.chmod(script, 0o755)
        hooks = self.tmp / 'hooks'
        hooks.mkdir()
        for name in ('reference-transaction', 'post-checkout', 'pre-push', 'post-index-change', 'pre-auto-gc'):
            for folder in (hooks, self.src / '.git/hooks'):
                (folder / name).write_text(script.read_text())
                os.chmod(folder / name, 0o755)
        git(self.src, 'config', 'core.fsmonitor', str(script))
        git(self.src, 'config', 'core.hooksPath', str(hooks))
        git(self.src, 'config', 'uploadpack.packObjectsHook', str(script))
        git(self.src, 'config', 'core.pager', str(script))
        git(self.src, 'config', 'gc.auto', '1')
        (self.src / '.git/shallow').write_text(self.sha + '\n')         # a planted graft cuts no history
        data = self.bundle()
        self.assertEqual(fam.bundle_header(data)[0], [self.main])
        fam.plan_push(self.args(), CTX)
        self.assertFalse(canary.exists(), canary.read_text() if canary.exists() else '')

    def test_a_base_the_checkout_lacks_is_refused_as_fetch_first(self):
        with self.assertRaises(fam.BundleError) as e:
            self.bundle(base='e' * 40)
        self.assertEqual(e.exception.code, 'fetch_first')
        self.assertIn('fetch first', str(e.exception))
        with self.assertRaises(fam.BundleError) as e:
            self.bundle(sha='d' * 40)
        self.assertEqual(e.exception.code, 'commit_missing')

    def test_an_oversized_bundle_is_refused_before_it_is_staged(self):
        with self.assertRaises(fam.BundleError) as e:
            self.bundle(limit=64)
        self.assertEqual(e.exception.code, 'bundle_too_large')
        big = commit(self.src, 'blob.bin', os.urandom(fam.MAX_BUNDLE + 64 * 1024))
        with self.assertRaises(fam.BundleError) as e:
            self.bundle(sha=big)
        self.assertEqual(e.exception.code, 'bundle_too_large')

    def test_a_commit_already_in_the_base_has_nothing_to_push(self):
        with self.assertRaises(fam.BundleError) as e:
            self.bundle(sha=rev(self.src, 'main~1'), base=self.main)
        self.assertEqual(e.exception.code, 'nothing_to_push')

    def test_a_unit_that_answers_with_anything_but_the_bundle_is_refused(self):
        for rc, out, code in ((0, b'not a bundle', 'bundle_failed'), (1, b'', 'bundle_failed'),
                              (0, b'# v2 git bundle\n' + ('b' * 40).encode() + b' refs/heads/om-push\n\nPACK', 'bundle_failed')):
            with self.subTest(rc=rc, out=out[:20]):
                with self.assertRaises(fam.BundleError) as e:
                    fam.make_bundle(PROJECT, self.sha, self.main, lambda argv, timeout=0: (rc, out, b'boom'), as_root=True)
                self.assertEqual(e.exception.code, code)

    def test_the_bundle_unit_is_the_owner_without_privileges_network_or_the_checkouts_configuration(self):
        argv = fam.bundle_argv(PROJECT, self.sha, self.main, as_root=True)
        props = [a.split('=', 1)[1] for a in argv if a.startswith('--property=')]
        env = [a.split('=', 1)[1] for a in argv if a.startswith('--setenv=')]
        for want in ('NoNewPrivileges=yes', 'PrivateNetwork=yes', 'ProtectSystem=strict', 'ProtectHome=read-only',
                     'PrivateTmp=yes', 'CapabilityBoundingSet=', 'RestrictSUIDSGID=yes'):
            self.assertIn(want, props)
        self.assertTrue(any(p.startswith('InaccessiblePaths=') and f'{adm.c.HOME}/.ssh' in p for p in props))
        for want in ('GIT_CONFIG_NOSYSTEM=1', 'GIT_CONFIG_GLOBAL=/dev/null', 'GIT_NO_REPLACE_OBJECTS=1', 'HOME=/nonexistent'):
            self.assertIn(want, env)
        for want in (f'--uid={adm.c.OWNER}', f'--gid={adm.c.OWNER}', '--wait', '--pipe', '--expand-environment=no'):
            self.assertIn(want, argv)
        script = argv[argv.index('-c') + 1]
        for want in ('core.fsmonitor=false', 'core.hooksPath=/dev/null', 'core.useReplaceRefs=false', 'protocol.allow=never',
                     'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'bundle create'):
            self.assertIn(want, script)
        self.assertEqual(argv[-4:], [str(self.dev / PROJECT / '.git/objects'), self.sha, self.main, str(fam.MAX_BUNDLE)])
        self.assertNotIn('-C', argv)
        self.assertNotIn('--git-dir', ' '.join(argv))


# ---------- STEP: the probe ----------

class ProbeStepTests(World, unittest.TestCase):
    def setUp(self):
        self.make_world()

    def probe(self, **kw):
        step = {'op': 'op-0123456789ab', 'n': 1, 'capability': 'git.push', 'kind': 'base', 'owner': adm.c.GITHUB_USER,
                'args': self.args(), 'facts': fam.plan_push(self.args(), CTX)}
        open_, seen = self.github(**kw)
        return fam.git_push_base(step, FAKE_GH.encode(), open_=open_), seen

    def test_a_new_branch_is_based_on_the_default_branch_tip(self):
        out, seen = self.probe()
        self.assertEqual(out['data'], {'base': self.main, 'base_ref': 'refs/heads/main', 'branch_exists': False})
        self.assertEqual(seen[0][1], '/user')
        self.assertTrue(all(m == 'GET' for m, _, _ in seen))

    def test_an_existing_branch_is_based_on_its_own_tip(self):
        git(self.src, 'push', '-q', str(self.remote), self.sha + '~1:refs/heads/' + BRANCH)
        out, _ = self.probe()
        self.assertEqual(out['data'], {'base': rev(self.src, self.sha + '~1'), 'base_ref': 'refs/heads/' + BRANCH,
                                       'branch_exists': True})

    def test_an_unexpected_ref_answer_is_refused_not_trusted(self):
        for body in ([{'ref': 'refs/heads/' + BRANCH + '-2', 'object': {'sha': 'a' * 40, 'type': 'commit'}}],
                     {'ref': 'refs/heads/other', 'object': {'sha': 'a' * 40, 'type': 'commit'}},
                     {'ref': 'refs/heads/' + BRANCH, 'object': {'sha': 'a' * 40, 'type': 'tag'}}):
            with self.subTest(body=body):
                open_ = lambda req, timeout=None, body=body: ta.FakeResponse(200, body)
                with self.assertRaises(ex.StepError) as e:
                    fam.remote_ref(FAKE_GH.encode(), f'{adm.c.GITHUB_USER}/' + PROJECT, BRANCH, open_=open_)
                self.assertEqual(e.exception.code, 'github')

    def test_another_account_reads_nothing(self):
        with self.assertRaises(ex.StepError) as e:
            self.probe(login=ta.WRONG_LOGIN)
        self.assertEqual(e.exception.code, 'identity')


# ---------- STEP: the push ----------

class PushStepTests(World, unittest.TestCase):
    def setUp(self):
        self.make_world()

    def push(self, step=None, bundle=None, runner=None, **github):
        (self.creds / 'bundle').write_bytes(bundle if bundle is not None else self.bundle())
        step = step or {'op': 'op-0123456789ab', 'n': 2, 'capability': 'git.push', 'owner': adm.c.GITHUB_USER, 'args': self.args(),
                        'facts': fam.plan_push(self.args(), CTX), 'plan_digest': 'sha256:x'}
        self.runner = runner or LocalGitHub(self.remote)
        open_, self.seen = self.github(**github)
        self.sleeps = []
        return fam.git_push(step, FAKE_GH.encode(), open_=open_, run=self.runner, credentials=self.creds,
                            sleep=self.sleeps.append)

    def refused(self, code, **kw):
        with self.assertRaises(ex.StepError) as e:
            self.push(**kw)
        self.assertEqual(e.exception.code, code, str(e.exception))
        return e.exception

    def test_privacy_on_verified_objects_before_dispatch(self):
        (self.creds / 'private-words').write_text('literal:MauveMoon')
        self.sha = commit(self.src, 'story', 'MauveMoon')
        self.sha = commit(self.src, 'story', 'clean')
        failure = self.refused('privacy', visibility='public')
        self.assertIn('rule 1', str(failure))
        self.assertNotIn('MauveMoon', str(failure))
        self.assertNotIn('push', self.runner.verbs())
        self.assertIsNone(self.remote_tip())
        self.refused('privacy', visibility=None)
        (self.creds / 'private-words').write_text('literal:LilacHill')
        self.push(visibility='public')
        self.assertEqual(self.remote_tip(), self.sha)

    def test_a_verified_bundle_becomes_a_new_branch_and_is_read_back(self):
        out = self.push()
        self.assertEqual(self.remote_tip(), self.sha)
        self.assertEqual(out['native']['status'], 'created')
        self.assertEqual((out['data']['sha'], out['data']['previous'], out['data']['created']), (self.sha, None, True))
        verbs = self.runner.verbs()
        self.assertEqual(verbs[-1], 'push')
        for before in ('fetch', 'verify', 'unbundle', 'fsck'):
            self.assertIn(before, ' '.join(' '.join(a) for a, _ in self.runner.calls[:-1]))
        self.assertEqual(self.seen[0][1], '/user')

    def test_protected_push_accepts_an_om_branch(self):
        branch = 'om/fix-footer'
        args = caps.get('git.push').validate(self.args(branch=branch), CTX)
        step = {'op': 'op-0123456789ab', 'n': 2, 'capability': 'git.push', 'owner': adm.c.GITHUB_USER,
                'args': args, 'facts': fam.plan_push(args, CTX), 'plan_digest': 'sha256:x'}
        self.push(step=step)
        self.assertEqual(self.remote_tip(branch), self.sha)

    def test_a_commit_that_changes_workflows_is_pushed_only_with_its_consequence_stated(self):
        # A pushed workflow runs on push with its own permissions, before review, the self-hosted runner too.
        self.sha = commit(self.src, '.github/workflows/check.yml', 'on: push\n')
        error = self.refused('workflow_change')
        self.assertIn('consequence', str(error))
        self.assertIsNone(self.remote_tip())
        self.assertNotIn('push', self.runner.verbs())
        step = {'op': 'op-0123456789ab', 'n': 2, 'capability': 'git.push', 'owner': adm.c.GITHUB_USER,
                'args': self.args(consequence=CONSEQUENCE), 'facts': fam.plan_push(self.args(), CTX), 'plan_digest': 'sha256:x'}
        out = self.push(step=step)
        self.assertEqual((self.remote_tip(), out['native']['status']), (self.sha, 'created'))

    def test_a_workflow_change_anywhere_since_the_remote_base_counts(self):
        commit(self.src, '.github/workflows/check.yml', 'on: push\n')
        self.sha = commit(self.src, 'docs/y.md', '# y\n')              # the tip itself touches no workflow
        self.refused('workflow_change')
        self.assertIsNone(self.remote_tip())

    def test_a_fast_forward_onto_an_existing_branch_is_pushed(self):
        previous = rev(self.src, self.sha + '~1')
        git(self.src, 'push', '-q', str(self.remote), previous + ':refs/heads/' + BRANCH)
        out = self.push(bundle=self.bundle(base=previous))
        self.assertEqual((self.remote_tip(), out['native']['status'], out['data']['previous']), (self.sha, 'fast-forward', previous))

    def test_a_non_fast_forward_is_refused_and_nothing_is_pushed(self):
        other = self.tmp / 'other'
        git(self.tmp, 'clone', '-q', str(self.remote), str(other))
        diverged = commit(other, 'elsewhere.txt', 'someone else\n')
        git(other, 'push', '-q', 'origin', 'HEAD:refs/heads/' + BRANCH)
        error = self.refused('non_fast_forward')
        self.assertIn('never force-pushes', str(error))
        self.assertEqual(self.remote_tip(), diverged)
        self.assertNotIn('push', self.runner.verbs())

    def test_a_tree_or_parents_mismatch_is_refused_before_the_push(self):
        facts = fam.plan_push(self.args(), CTX)
        for wrong in ({'tree': 'a' * 40}, {'parents': []}, {'parents': facts['parents'] + [self.main]}):
            with self.subTest(wrong=wrong):
                step = {'op': 'op-0123456789ab', 'n': 2, 'capability': 'git.push', 'owner': adm.c.GITHUB_USER, 'args': self.args(),
                        'facts': dict(facts, **wrong)}
                self.refused('plan_mismatch', step=step)
                self.assertNotIn('push', self.runner.verbs())
        for facts in (None, {'tree': 'x'}, {'tree': 'a' * 40, 'parents': 'b' * 40}):
            with self.subTest(facts=facts):
                step = {'capability': 'git.push', 'owner': adm.c.GITHUB_USER, 'args': self.args(), 'facts': facts}
                self.refused('plan', step=step)
        self.assertIsNone(self.remote_tip())

    def test_a_bundle_for_another_commit_or_of_another_shape_or_size_is_refused(self):
        self.refused('bundle', bundle=self.bundle(sha=rev(self.src, self.sha + '~1')))
        self.refused('bundle', bundle=b'PACK\0garbage')
        self.refused('too_large', bundle=self.bundle()[:200] + b'\0' * fam.MAX_BUNDLE)
        self.assertIsNone(self.remote_tip())

    def test_a_bundle_whose_base_is_not_on_github_is_refused(self):
        local_only = rev(self.src, self.sha + '~1')            # in the checkout, never pushed
        self.refused('fetch', bundle=self.bundle(base=local_only))
        self.assertIsNone(self.remote_tip())

    def test_no_token_in_argv_environment_or_results(self):
        out = self.push()
        for argv, env in self.runner.calls:
            self.assertNotIn(FAKE_GH, ' '.join(argv))
            self.assertNotIn(FAKE_GH, ' '.join(env.values()))
            self.assertEqual(env['CREDENTIALS_DIRECTORY'], str(self.creds))
        self.assertNotIn(FAKE_GH, json.dumps(out))
        # The token reaches git only through the helper, from the delivered file, for github.com only.
        argv = [fam.GIT, *fam.GIT_SAFE, *fam.executor_config(adm.c.GITHUB_USER), 'credential', 'fill']
        env = dict(fam.GIT_ENV, CREDENTIALS_DIRECTORY=str(self.creds))
        p = subprocess.run(argv, input=f'protocol=https\nhost=github.com\npath={adm.c.GITHUB_USER}/x.git\n\n', env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertIn(f'username={adm.c.GITHUB_USER}\npassword=' + FAKE_GH + '\n', p.stdout)
        p = subprocess.run(argv, input='protocol=https\nhost=evil.example\n\n', env=env, capture_output=True, text=True,
                           timeout=30)
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn(FAKE_GH, p.stdout + p.stderr)

    def test_executor_git_reads_no_configuration_and_pushes_exactly_sha_to_the_branch_without_force(self):
        self.push()
        for argv, env in self.runner.calls:
            self.assertEqual(argv[0], '/usr/bin/git')
            for flag in ('core.fsmonitor=false', 'core.hooksPath=/dev/null', 'core.useReplaceRefs=false',
                         'protocol.allow=never'):
                self.assertIn(flag, argv)
            for key, value in (('GIT_CONFIG_NOSYSTEM', '1'), ('GIT_CONFIG_GLOBAL', '/dev/null'),
                               ('GIT_NO_REPLACE_OBJECTS', '1'), ('HOME', '/nonexistent'), ('GIT_TERMINAL_PROMPT', '0')):
                self.assertEqual(env[key], value)
            self.assertFalse({'GIT_DIR', 'GIT_ASKPASS', 'SSH_ASKPASS', 'GIT_SSH_COMMAND'} & set(env))
        network = [argv for argv, _ in self.runner.calls if URL in argv]
        self.assertTrue(all('protocol.https.allow=always' in a and 'http.followRedirects=false' in a for a in network))
        push = next(argv for argv, _ in self.runner.calls if 'push' in argv)
        self.assertEqual(push[-2:], [URL, self.sha + ':refs/heads/' + BRANCH])
        self.assertFalse([a for a in push if a in ('-f', '--force', '--mirror', '--all', '--tags', '--delete', '-d')
                          or a.startswith(('--force', '+'))])

    def test_identity_comes_first_and_another_account_runs_no_git(self):
        self.refused('identity', login=ta.WRONG_LOGIN)
        self.assertEqual(self.runner.calls, [])

    def test_a_rejected_push_is_reported_by_its_reason(self):
        reply = (1, ('To ' + URL + '\n!\t' + self.sha + ':refs/heads/' + BRANCH + '\t[rejected] (fetch first)\nDone\n').encode(),
                 b'error: failed to push some refs\n')
        error = self.refused('push_rejected', runner=LocalGitHub(self.remote, push_reply=reply))
        self.assertIn('fetch first', str(error))

    def test_the_readback_must_show_the_commit(self):
        intent = {'dispatched': False}
        token = ex.DISPATCH.set(intent)
        self.addCleanup(ex.DISPATCH.reset, token)
        error = self.refused('readback', stale_after_push='c' * 40)
        self.assertTrue(intent['dispatched'])
        self.assertEqual(len(self.sleeps), fam.READBACK_TRIES)
        self.assertIn('cccccccccccc', str(error))

    def test_the_executor_dispatches_both_steps_through_its_table(self):
        self.assertIs(ex.steps()['git.push'][0], fam.git_push)
        with self.assertRaises(ex.StepError) as e:          # no bundle delivered: nothing runs
            ex.run_step({'capability': 'git.push', 'owner': adm.c.GITHUB_USER, 'args': self.args(),
                         'facts': fam.plan_push(self.args(), CTX)},
                        lambda name: FAKE_GH.encode(), self.github()[0])
        self.assertEqual(e.exception.code, 'credential')


# ---------- READBACK ----------

# ---------- LAUNCH ----------

class LaunchCase(World, ta.AdminCase):
    """A real Admin and store. launch_step is the stand-in below: what the core records and returns
    for the probe and the push, without starting a unit. Admission uses the installed-root fixture;
    native caller verification is covered separately in test_admin_callers."""

    def setUp(self):
        super().setUp()
        self.make_world()
        ready(self)
        self.admin.runner = self.unit_runner
        self.units, self.launches = [], []
        self.probe = {'ok': True, 'verdict': 'base', 'data': {'base': self.main, 'base_ref': 'refs/heads/main',
                                                              'branch_exists': False}}

    def unit_runner(self, argv, timeout=60, stdin=b''):
        self.units.append(argv)
        return local(argv, timeout, stdin)

    def planned_op(self):
        """A push as admission leaves it for its launcher: planned, its resources reserved."""
        cap = caps.get('git.push')
        plan = self.admin.plan(cap, self.args())
        op = self.store.create({'capability': 'git.push', 'class': 'M', 'args': self.args(), 'plan': plan,
                                'plan_digest': adm.plan_digest(plan), 'state': 'requested', 'steps': [],
                                'epoch': self.store.state()['epoch']})
        self.store.update(op['id'], lambda o: o.update(state='planned', reserved=True))
        return self.store.read(op['id']), cap

    def fake_launch_step(self, op, cap, extra=(), kind=None):
        self.launches.append({'kind': kind, 'extra': tuple(extra)})
        n = len(self.store.read(op['id'])['steps']) + 1

        def record(o):
            o['steps'].append({'n': n, 'unit': adm.GOVX + op['id'][3:] + '-' + str(n) + '.service', 'kind': kind,
                               'credentials': list(cap.audience) + list(extra), 'delivered': [], 'state': 'running'})
            if o['state'] == 'planned':
                o['state'] = 'starting'
        self.store.update(op['id'], record)
        if kind:
            self.store.update(op['id'], lambda o: o.update(state='running'))
            if not self.probe.get('ok'):
                self.store.update(op['id'], lambda o: o.update(state='failed', verdict=self.probe['verdict']))
            return {'op': self.admin.view(self.store.read(op['id'])), 'result': self.probe}
        return {'op': self.admin.view(self.store.read(op['id'])), 'run': 'detached'}

    def launch(self, op=None, cap=None):
        if op is None:
            op, cap = self.planned_op()
        with patch.object(self.admin, 'launch_step', self.fake_launch_step), patch.object(cred, 'STAGED_OWNER', os.getuid()):
            out = fam.launch_push(self.admin, op, cap)
        return out, self.store.read(op['id'])

    def staged(self, op):
        path = self.store.root / 'src' / (op['id'] + '.bundle')
        return path.read_bytes() if path.exists() else None


class LauncherTests(LaunchCase):
    def test_the_launcher_probes_bundles_stages_and_then_starts_the_push(self):
        out, op = self.launch()
        self.assertEqual(self.launches, [{'kind': 'base', 'extra': ()}, {'kind': None, 'extra': ('bundle',)}])
        data = self.staged(op)
        self.assertEqual(fam.bundle_header(data), ([self.main], [(self.sha, fam.BUNDLE_REF)]))
        self.assertEqual((op['bundle']['base'], op['bundle']['bytes']), (self.main, len(data)))
        self.assertEqual(out['run'], 'detached')
        self.assertEqual(len(self.units), 1)                # one owner-side unit: the bundle

    def test_a_base_the_checkout_lacks_fails_as_fetch_first_and_stages_nothing(self):
        self.probe['data'] = {'base': 'e' * 40, 'base_ref': 'refs/heads/' + BRANCH, 'branch_exists': True}
        out, op = self.launch()
        self.assertEqual((op['state'], out['error']), ('failed', 'fetch_first'))
        self.assertIn('fetch first', op['verdict'])
        self.assertIsNone(self.staged(op))
        self.assertEqual(len(self.launches), 1)

    def test_an_oversized_bundle_fails_the_operation_and_stages_nothing(self):
        commit(self.src, 'blob.bin', os.urandom(fam.MAX_BUNDLE + 64 * 1024))
        self.sha = commit(self.src, 'after.txt', 'after\n')
        out, op = self.launch()
        self.assertEqual((op['state'], out['error']), ('failed', 'bundle_too_large'))
        self.assertIsNone(self.staged(op))

    def test_stage_state_eagain_surfaces_needs_check_and_retains_operation_without_bundle_refused(self):
        """a6.4/a9.1: one-shot state EAGAIN in stage propagates control_state_needs_check, moves op to unknown, and never terminalizes as bundle_refused."""
        import errno
        import om_admin_store as st
        op, cap = self.planned_op()
        real_stage = self.admin.stage
        real_open = os.open
        hit = {'done': False}

        def stage_with_one_eagain(op_id, name, data):
            def fail_once(path, *args, **kwargs):
                if pathlib.Path(path) == self.store.state_path and not hit['done']:
                    hit['done'] = True
                    raise BlockingIOError(errno.EAGAIN, 'resource temporarily unavailable')
                return real_open(path, *args, **kwargs)
            with patch.object(st.os, 'open', side_effect=fail_once):
                return real_stage(op_id, name, data)

        with patch.object(self.admin, 'launch_step', self.fake_launch_step), \
                patch.object(self.admin, 'stage', side_effect=stage_with_one_eagain), \
                patch.object(cred, 'STAGED_OWNER', os.getuid()):
            with self.assertRaises(adm.Refusal) as e:
                self.admin._launch(fam.launch_push, op, cap)

        self.assertTrue(hit['done'])
        self.assertEqual(e.exception.code, 'control_state_needs_check')
        self.assertIn('needs a check', str(e.exception))
        retained = self.store.read(op['id'])
        self.assertEqual(retained['state'], 'unknown')
        self.assertNotIn('bundle_refused', str(retained.get('verdict') or ''))
        self.assertIn('needs a check', retained['needs_check'])
        self.assertIsNone(self.staged(retained))
        self.assertEqual(self.launches, [{'kind': 'base', 'extra': ()}])

    def test_launch_step_state_eagain_after_stage_retains_bundle_and_operation(self):
        import om_admin_store as st
        op, cap = self.planned_op()
        calls = {'n': 0}

        def launch_step_eagain(cur_op, cur_cap, extra=(), kind=None):
            calls['n'] += 1
            if kind == 'base':
                return self.fake_launch_step(cur_op, cur_cap, extra=extra, kind=kind)
            raise st.ControlStateError('read_eagain', 'Protected state EAGAIN; needs a check.')

        with patch.object(self.admin, 'launch_step', side_effect=launch_step_eagain), \
                patch.object(cred, 'STAGED_OWNER', os.getuid()):
            with self.assertRaises(adm.Refusal) as e:
                self.admin._launch(fam.launch_push, op, cap)

        self.assertEqual(calls['n'], 2)
        self.assertEqual(e.exception.code, 'control_state_needs_check')
        retained = self.store.read(op['id'])
        self.assertEqual(retained['state'], 'unknown')
        self.assertIn('needs a check', retained['needs_check'])
        self.assertIsNotNone(self.staged(retained))

    def _settled_probe_launch_step(self, op, cap, extra=(), kind=None):
        """Record step 1 (kind='base') and settle it through the real Admin.settle path (settled_at set, no open step)."""
        if kind != 'base':
            return self.fake_launch_step(op, cap, extra=extra, kind=kind)
        self.launches.append({'kind': kind, 'extra': tuple(extra)})
        n = len(self.store.read(op['id'])['steps']) + 1
        unit = adm.GOVX + op['id'][3:] + '-' + str(n) + '.service'

        def record(o):
            o['steps'].append({'n': n, 'unit': unit, 'kind': kind,
                               'credentials': list(cap.audience) + list(extra), 'delivered': [], 'state': 'starting'})
            if o['state'] == 'planned':
                o['state'] = 'starting'
        self.store.update(op['id'], record)
        state_root = self.tmp / ('probe-results-' + op['id'][3:])
        folder = state_root / (op['id'][3:] + '-' + str(n))
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'result.json').write_text(json.dumps(self.probe))
        self.admin.settle(op['id'], n, service_result='success', exit_status='0', state_root=state_root)
        return {'op': self.admin.view(self.store.read(op['id'])), 'result': self.probe}

    def test_post_probe_control_eagain_across_seams_recovers_via_resolve_and_unblocks_same_branch(self):
        """a9.1: one-shot state EAGAIN after a real settled probe at update/stage/launch_step is recoverable via resolve and never strands the branch."""
        import errno
        import om_admin_store as st

        for seam in ('bundle_update', 'bundle_bytes_update', 'stage', 'launch_step'):
            with self.subTest(seam=seam):
                self.launches.clear()
                op, cap = self.planned_op()
                real_open = os.open
                real_update = self.store.update
                real_stage = self.admin.stage
                real_launch_step = self.admin.launch_step
                hit = {'done': False, 'updates_after_probe': 0}

                def fail_once_state_open(path, *args, **kwargs):
                    if pathlib.Path(path) == self.store.state_path and not hit['done']:
                        hit['done'] = True
                        raise BlockingIOError(errno.EAGAIN, 'resource temporarily unavailable')
                    return real_open(path, *args, **kwargs)

                def wrapped_update(op_id, mutate):
                    cur = self.store.read(op_id)
                    if (op_id == op['id'] and cur.get('state') == 'running'
                            and cur.get('steps') and cur['steps'][-1].get('settled_at')):
                        hit['updates_after_probe'] += 1
                        if ((seam == 'bundle_update' and hit['updates_after_probe'] == 1)
                                or (seam == 'bundle_bytes_update' and hit['updates_after_probe'] == 2)):
                            with patch.object(st.os, 'open', side_effect=fail_once_state_open):
                                return real_update(op_id, mutate)
                    return real_update(op_id, mutate)

                def wrapped_stage(op_id, name, data):
                    if seam == 'stage' and op_id == op['id']:
                        with patch.object(st.os, 'open', side_effect=fail_once_state_open):
                            return real_stage(op_id, name, data)
                    return real_stage(op_id, name, data)

                def wrapped_launch_step(cur_op, cur_cap, extra=(), kind=None):
                    if kind == 'base':
                        return self._settled_probe_launch_step(cur_op, cur_cap, extra=extra, kind=kind)
                    if seam == 'launch_step':
                        with patch.object(st.os, 'open', side_effect=fail_once_state_open):
                            return real_launch_step(cur_op, cur_cap, extra=extra, kind=kind)
                    return self.fake_launch_step(cur_op, cur_cap, extra=extra, kind=kind)

                with patch.object(self.store, 'update', side_effect=wrapped_update), \
                        patch.object(self.admin, 'stage', side_effect=wrapped_stage), \
                        patch.object(self.admin, 'launch_step', side_effect=wrapped_launch_step), \
                        patch.object(cred, 'STAGED_OWNER', os.getuid()):
                    with self.assertRaises(adm.Refusal) as e:
                        self.admin._launch(fam.launch_push, op, cap)

                self.assertTrue(hit['done'])
                self.assertEqual(e.exception.code, 'control_state_needs_check')
                self.assertIn('needs a check', str(e.exception))
                retained = self.store.read(op['id'])
                self.assertEqual(retained['state'], 'unknown')
                self.assertEqual(len(retained['steps']), 1)
                self.assertEqual(retained['steps'][0]['kind'], 'base')
                self.assertEqual(retained['steps'][0]['state'], 'succeeded')
                self.assertTrue(retained['steps'][0].get('settled_at'))
                self.assertEqual(self.staged(retained) is not None, seam == 'launch_step')
                self.assertEqual(self.launches, [{'kind': 'base', 'extra': ()}])

                # While unknown, a second same-branch push sees the blocker.
                next_plan = self.admin.plan(cap, self.args())
                next_probe = {'id': 'op-ffffffffffff', 'plan': next_plan}
                self.assertEqual(self.admin.blockers(next_probe), [op['id']])

                # Real owner resolve clears it without replaying the original push.
                resolved = self.admin.resolve(op['id'], 'failed', {'kind': 'owner'}, 'nothing was pushed')
                self.assertEqual(resolved['outcome'], 'failed')
                self.assertEqual(self.store.read(op['id'])['state'], 'failed')
                self.assertEqual(self.launches, [{'kind': 'base', 'extra': ()}])
                self.assertEqual(self.admin.blockers(next_probe), [])

                # A later same-branch push now proceeds cleanly.
                self.launches.clear()
                second_op, second_cap = self.planned_op()
                out, after = self.launch(second_op, second_cap)
                self.assertEqual(out['run'], 'detached')
                self.assertEqual(self.launches, [{'kind': 'base', 'extra': ()}, {'kind': None, 'extra': ('bundle',)}])
                self.store.update(after['id'], lambda o: o.update(state='succeeded', verdict='cleanup'))

    def test_post_book_control_eagain_after_push_step_recorded_preserves_step_and_bundle(self):
        """a9.1: a control fault after the push step is already booked never marks the op failed/unknown or unlinks its staged bundle."""
        import om_admin_store as st
        op, cap = self.planned_op()

        def launch_step_fails_after_booking_push(cur_op, cur_cap, extra=(), kind=None):
            if kind == 'base':
                return self._settled_probe_launch_step(cur_op, cur_cap, extra=extra, kind=kind)
            self.fake_launch_step(cur_op, cur_cap, extra=extra, kind=kind)
            raise st.ControlStateError('read_eagain', 'Protected state EAGAIN after push booked; needs a check.')

        with patch.object(self.admin, 'launch_step', side_effect=launch_step_fails_after_booking_push), \
                patch.object(cred, 'STAGED_OWNER', os.getuid()):
            with self.assertRaises(adm.Refusal) as e:
                self.admin._launch(fam.launch_push, op, cap)

        self.assertEqual(e.exception.code, 'control_state_needs_check')
        after = self.store.read(op['id'])
        self.assertEqual(after['state'], 'unknown')
        self.assertEqual([s.get('kind') for s in after['steps']], ['base', None])
        self.assertIsNotNone(self.staged(after))

    def test_a_failed_probe_stops_before_anything_is_bundled(self):
        self.probe = {'ok': False, 'verdict': 'GitHub answered HTTP 401.'}
        out, op = self.launch()
        self.assertEqual(op['state'], 'failed')
        self.assertEqual(self.units, [])
        self.probe = {'ok': True, 'data': {'base': 'not-a-sha'}}
        out, op = self.launch()
        self.assertEqual((op['state'], out['error']), ('failed', 'base_unknown'))

    def test_a_cancel_after_the_probe_stops_safely(self):
        op, cap = self.planned_op()
        real = self.fake_launch_step

        def cancel_then(op_, cap_, extra=(), kind=None):
            out = real(op_, cap_, extra, kind)
            self.store.update(op_['id'], lambda o: o.update(state='cancel-requested'))
            return out
        self.fake_launch_step = cancel_then
        out, op = self.launch(op, cap)
        self.assertEqual((op['state'], out['error']), ('safely-stopped', 'cancelled'))
        self.assertEqual(self.units, [])
        self.assertIsNone(self.staged(op))

    def test_a_stop_between_the_probe_and_the_push_starts_nothing_and_unstages_the_bundle(self):
        op, cap = self.planned_op()
        real = self.fake_launch_step

        def stopped_before_push(op_, cap_, extra=(), kind=None):
            if not kind:
                self.admin.stop('owner', 'stop everything')       # running work stops at its next safe point
                self.admin._gate(cap_)
            return real(op_, cap_, extra, kind)
        self.fake_launch_step = stopped_before_push
        out, op = self.launch(op, cap)
        self.assertEqual((op['state'], out['error']), ('safely-stopped', 'stopped'))
        self.assertIsNone(self.staged(op))
        self.assertEqual(len(self.launches), 1)

    def test_a_branch_already_at_the_commit_succeeds_without_a_push(self):
        self.probe['data'] = {'base': self.sha, 'base_ref': 'refs/heads/' + BRANCH, 'branch_exists': True}
        with patch.object(self, 'fake_launch_step', self._settled_probe_launch_step):
            out, op = self.launch()
        self.assertEqual((op['state'], out['run']), ('succeeded', 'already'))
        self.assertEqual((self.units, len(self.launches)), ([], 1))

    def test_already_at_sha_waits_for_a_deferred_base_settlement(self):
        import errno
        self.probe['data'] = {'base': self.sha, 'base_ref': 'refs/heads/' + BRANCH, 'branch_exists': True}
        op, cap = self.planned_op()
        probe = self.fake_launch_step(op, cap, kind='base')
        state_root = self.tmp / 'base-results'
        folder = state_root / (op['id'][3:] + '-1')
        folder.mkdir(parents=True)
        (folder / 'result.json').write_text(json.dumps(self.probe))
        real_open = os.open
        failed = False

        def fail_control_read(path, flags, *args, **kwargs):
            nonlocal failed
            if pathlib.Path(path) == self.store.state_path and not failed:
                failed = True
                raise OSError(errno.EIO, 'base settle control read')
            return real_open(path, flags, *args, **kwargs)

        with patch.object(os, 'open', side_effect=fail_control_read), self.assertRaises(adm.Refusal):
            self.admin.settle(op['id'], 1, service_result='success', state_root=state_root)

        held = self.store.read(op['id'])
        self.assertIn('pending_settle', held)
        out = fam._launch_push_after_probe(self.admin, op, cap, probe)
        self.assertEqual((out['op']['state'], out['run']), ('unknown', 'stopped'))
        self.assertEqual(self.store.read(op['id']), held)

        [settled] = self.admin.reconcile()
        self.assertEqual(settled['state'], 'succeeded')
        self.assertNotIn('pending_settle', settled)
        self.assertEqual(settled['steps'][0]['state'], 'succeeded')
        self.assertEqual((self.units, len(self.launches)), ([], 1))


class AdmissionTests(LaunchCase):
    def request(self, **args):
        with patch.object(self.admin, 'launch_step', self.fake_launch_step), patch.object(cred, 'STAGED_OWNER', os.getuid()):
            return self.admin.request(support.named({'v': 3, 'capability': 'git.push', 'args': self.args(**args),
                                                     'source': {'kind': 'telegram'}}), self.integration())

    def test_a_missing_commit_is_refused_before_anything_runs_and_a_present_one_is_bound_and_started(self):
        with self.assertRaises(adm.Refusal) as e:
            self.request(sha='f' * 40)
        self.assertEqual(e.exception.code, 'commit_missing')
        self.assertEqual((self.store.list(), self.launches), ([], []))
        reply = self.request()
        op = self.store.read(reply['op']['id'])
        self.assertEqual((op['class'], op['state'], reply['run']), ('M', 'running', 'detached'))
        self.assertEqual(op['plan']['facts'], {'tree': rev(self.src, self.sha + '^{tree}'),
                                               'parents': [rev(self.src, self.sha + '~1')]})
        self.assertEqual(op['plan']['locks'], ['ref:' + PROJECT + ':' + BRANCH])
        self.assertEqual(self.launches, [{'kind': 'base', 'extra': ()}, {'kind': None, 'extra': ('bundle',)}])
        self.assertNotIn('notice', op, 'a push states no consequence: nothing to tell the owner first')
        again = self.request()
        self.assertEqual((again['duplicate'], again['op']['id'], len(self.launches)), (True, op['id'], 2))

    def test_a_stated_consequence_is_told_to_the_owner_before_the_probe(self):
        events = []
        relay, probe = self.admin.relay, self.fake_launch_step
        self.admin.relay = lambda req: (events.append(req['op']), relay(req))[1]
        self.fake_launch_step = lambda op, cap, extra=(), kind=None: (events.append('step:' + str(kind)),
                                                                      probe(op, cap, extra, kind))[1]
        reply = self.request(consequence=CONSEQUENCE)
        op = self.store.read(reply['op']['id'])
        self.assertEqual(op['notice'], {'text': CONSEQUENCE, 'sent': True})
        self.assertEqual([e for e in events if e != 'ingress.get'], ['notice.send', 'step:base', 'step:None'])


# ---------- the whole row through the real core ----------

class EndToEndTests(LaunchCase):
    """Request, planner re-derived, probe, bundle, stage, push, settle: the real core, with each
    executor unit run in process from what the credential service delivers."""

    def deliver(self, unit, name):
        import om_secrets
        catalog = {'native_placements': {'github-native': {'kind': 'gh-hosts', 'path': f'{adm.c.HOME}/.config/gh/hosts.yml',
                                                            'class': 'NATIVE_NONEXPORTABLE', 'owner': adm.c.OWNER,
                                                            'consumers': ['admin-executor']}}}
        hosts = ta.HOSTS.replace(ta.FAKE_GH.encode(), FAKE_GH.encode())
        with patch.object(om_secrets, 'admit', side_effect=lambda cat, cap, cr: cat['native_placements'][cr]), \
                patch.object(cred, 'open_owned', return_value=hosts), patch.object(cred, 'STAGED_OWNER', os.getuid()):
            return cred.deliver(unit, name, self.store, catalog_reader=lambda: catalog, owner_uid=1000)

    def unit_runner(self, argv, timeout=60, stdin=b''):
        if argv[:2] == ['systemctl', 'show']:
            return 0, b'0123456789abcdef0123456789abcdef\n', b''
        if argv[0] != 'systemd-run':
            return super().unit_runner(argv, timeout, stdin)
        unit = next(a.split('=', 1)[1] for a in argv if a.startswith('--unit='))
        op_id, n = 'op-' + unit.split('-')[2], int(unit.split('-')[3])
        step = json.loads(self.deliver(unit + '.service', 'step'))
        token = self.deliver(unit + '.service', 'github-native')
        open_, _ = self.github(login=getattr(self, 'login', adm.c.GITHUB_USER))
        intent = {'dispatched': False}                 # as om-admin-exec: a failure before the push is definite
        dispatch = ex.DISPATCH.set(intent)
        try:
            if step.get('kind'):
                out = {'ok': True, **ex.run_step(step, lambda name: token, open_)}
            else:
                creds = self.tmp / ('creds-' + op_id[3:] + '-' + str(n))
                creds.mkdir()
                (creds / 'github-native').write_bytes(token)
                (creds / 'bundle').write_bytes(self.deliver(unit + '.service', 'bundle'))
                out = {'ok': True, **fam.git_push(step, token, open_=open_, run=LocalGitHub(self.remote), credentials=creds)}
        except ex.StepError as e:
            out = {'ok': False, 'code': e.code, 'verdict': str(e),
                   'outcome': 'unknown' if intent['dispatched'] else 'not-dispatched'}
        finally:
            ex.DISPATCH.reset(dispatch)
        folder = self.tmp / 'private' / (op_id[3:] + '-' + str(n))
        folder.mkdir(parents=True)
        (folder / 'result.json').write_text(json.dumps(out))
        self.admin.settle(op_id, n, service_result='success', state_root=self.tmp / 'private')
        return 0, b'', b''

    def push(self, **args):
        reply = self.admin.request(support.named({'v': 3, 'capability': 'git.push', 'args': self.args(**args),
                                                  'source': {'kind': 'telegram'}}), self.integration())
        return self.store.read(reply['op']['id'])

    def test_cancel_during_already_current_settlement_uses_the_booked_probe(self):
        git(self.src, 'push', '-q', str(self.remote), self.sha + ':refs/heads/' + BRANCH)
        update = self.admin._update_if_guarded

        def cancel_before_noop_finish(op_id, mutate):
            if mutate.__name__ == 'settle':
                self.admin.cancel(op_id, {'kind': 'owner'})
            return update(op_id, mutate)

        with patch.object(self.admin, '_update_if_guarded', side_effect=cancel_before_noop_finish):
            op = self.push()
        self.assertEqual(op['state'], 'completed-after-cancel')
        self.assertEqual([s.get('kind') for s in op['steps']], ['base'])
        self.assertEqual(len(self.store.list()), 1)
        self.assertIsNone(self.staged(op))

    def test_booked_noop_receipt_recovers_across_settlement_shutdown(self):
        for interrupted_at in ('before copy', 'after copy', 'previously unknown', 'legacy partial settlement'):
            with self.subTest(interrupted_at=interrupted_at):
                self.setUp()
                copied = interrupted_at != 'before copy'
                stage, settle, update = self.admin.stage, self.admin.settle, self.store.update

                def stage_after_independent_push(*args):
                    git(self.src, 'push', '-q', str(self.remote), self.sha + ':refs/heads/' + BRANCH)
                    return stage(*args)

                def interrupt_finish(op_id, mutate):
                    if mutate.__name__ == 'finish':
                        receipt = self.admin.result(op_id, 2)
                        self.assertEqual(receipt['native']['status'], 'up to date')
                        if interrupted_at == 'legacy partial settlement':
                            # Older settlement saved the step before its separate operation update.
                            update(op_id, lambda o: o['steps'][-1].update(
                                state='succeeded', settled_at=o['updated_at'], service_result='success',
                                native=receipt['native']))
                        raise InterruptedError('settlement exited after copying the receipt')
                    return update(op_id, mutate)

                def interrupted_settle(op_id, n, **kwargs):
                    if n == 1:
                        return settle(op_id, n, **kwargs)
                    if not copied:
                        raise InterruptedError('settlement exited before copying the receipt')
                    with patch.object(self.store, 'update', side_effect=interrupt_finish):
                        return settle(op_id, n, **kwargs)

                with patch.object(self.admin, 'stage', side_effect=stage_after_independent_push), \
                        patch.object(self.admin, 'settle', side_effect=interrupted_settle):
                    with self.assertRaises(InterruptedError):
                        self.push()
                [op] = self.store.list()
                root = self.tmp / 'private'
                folder = root / (op['id'][3:] + '-2')
                self.store.update(op['id'], lambda o: o['steps'][-1].update(invocation_id='executor'))
                if copied:
                    (folder / 'result.json').unlink()
                if interrupted_at == 'previously unknown':
                    def legacy_settlement(o):
                        o.update(state='unknown')
                        o['steps'][-1].update(state='unknown', settled_at=o['updated_at'], service_result='signal')

                    self.store.update(op['id'], legacy_settlement)

                def show(state, invocation, load='loaded', rc=0):
                    return lambda *a, **kw: (rc, f'ActiveState={state}\nInvocationID={invocation}\nLoadState={load}\n', '')

                with patch.dict(adm.RESULT_ROOTS, {adm.GOVX: root}):
                    self.assertEqual(self.admin.reconcile(runner=show('active', 'executor')), [])
                    self.admin.reconcile(runner=show('failed', 'different'))
                    self.assertIn(self.store.read(op['id'])['state'], ('running', 'unknown'))
                    collected = show('inactive', '', 'not-found', rc=1)
                    if not copied:
                        self.admin.reconcile(runner=collected)
                        self.assertEqual(self.store.read(op['id'])['state'], 'unknown')
                        self.assertTrue((folder / 'result.json').exists())
                    [finished] = self.admin.reconcile(runner=collected if copied else show('failed', 'executor'))
                    self.assertEqual(finished['state'], 'succeeded')
                    self.assertEqual(finished['steps'][-1]['native']['status'], 'up to date')
                    self.assertFalse(folder.exists())
                    self.assertEqual(self.admin.reconcile(runner=collected), [])

    def test_legacy_partial_push_without_matching_receipt_becomes_resolvable(self):
        for copied, collected in ((False, False), (False, True), (True, True)):
            with self.subTest(copied=copied, collected=collected):
                self.setUp()
                settle = self.admin.settle

                def interrupted_settle(op_id, n, **kwargs):
                    if n == 1:
                        return settle(op_id, n, **kwargs)
                    folder = kwargs['state_root'] / (op_id[3:] + '-2')
                    receipt = json.loads((folder / 'result.json').read_text())
                    (folder / 'result.json').unlink()
                    if copied:
                        # A copied result without the booked ref cannot prove this push.
                        receipt['native']['ref'] = 'refs/heads/agent/other'
                        self.admin._store_result(op_id, n, receipt)
                    # The old settle callback wrote the step before updating the operation.
                    self.store.update(op_id, lambda o: o['steps'][-1].update(
                        state='unknown', settled_at=o['updated_at'], service_result='signal',
                        invocation_id='executor'))
                    raise InterruptedError('old settlement exited after writing the step')

                with patch.object(self.admin, 'settle', side_effect=interrupted_settle):
                    with self.assertRaises(InterruptedError):
                        self.push()
                [held] = self.store.list()
                self.assertEqual(held['state'], 'running')
                contender = dict(held, id='op-000000000000')
                wrong = lambda *a, **kw: (0, 'ActiveState=failed\nInvocationID=different\nLoadState=loaded\n', '')
                exact = lambda *a, **kw: (0, 'ActiveState=failed\nInvocationID=executor\nLoadState=loaded\n', '')
                missing = lambda *a, **kw: (1, 'ActiveState=inactive\nInvocationID=\nLoadState=not-found\n', '')
                incomplete = lambda *a, **kw: (0, 'ActiveState=inactive\nInvocationID=\n', '')
                with patch.dict(adm.RESULT_ROOTS, {adm.GOVX: self.tmp / 'private'}):
                    self.assertEqual(self.admin.reconcile(runner=wrong), [])
                    self.assertEqual(self.admin.reconcile(runner=incomplete), [])
                    self.assertEqual(self.store.read(held['id']), held)
                    [recovered] = self.admin.reconcile(runner=missing if collected else exact)
                    self.assertEqual(recovered['state'], 'unknown')
                    self.assertEqual(recovered['steps'], held['steps'])
                    self.assertEqual(self.admin.blockers(contender), [held['id']])
                    self.assertEqual(self.admin.reconcile(runner=missing), [])
                if copied:
                    self.assertEqual(self.admin.result(held['id'], 2)['native']['ref'], 'refs/heads/agent/other')
                resolved = self.admin.resolve(held['id'], 'succeeded', {'kind': 'owner'}, 'checked the branch')
                self.assertEqual(resolved['outcome'], 'succeeded')
                self.assertEqual(self.admin.blockers(contender), [])

    def test_verified_write_survives_a_signal_after_stop_before_sweep(self):
        settle = self.admin.settle

        def signal_after_receipt(op_id, n, **kwargs):
            if n == 2:
                with patch.object(adm, 'stop_admitted', return_value=False):
                    self.admin.stop('owner', 'Stop before verified push settles')
                kwargs['service_result'] = 'signal'
            return settle(op_id, n, **kwargs)

        with patch.object(self.admin, 'settle', side_effect=signal_after_receipt):
            op = self.push()
        self.assertEqual(op['state'], 'completed-after-cancel')
        self.assertEqual(op['steps'][-1]['service_result'], 'signal')
        self.assertEqual(op['steps'][-1]['native']['status'], 'created')
        self.assertEqual(self.remote_tip(), self.sha)
        self.assertEqual(self.admin.blockers(dict(op, id='op-000000000000')), [])

    def _roll_control_history_past_stop(self):
        import om_hermes_preserve as preserve
        with patch.object(preserve, 'admin_store', return_value=self.store), patch.object(self.store, 'publish'):
            for _ in range(200):
                preserve.bump_admin_epoch('test-revision')
        self.assertFalse(any(row['field'] == 'mode' for row in self.store.state()['history']))

    def test_copied_verified_write_keeps_stop_classification_after_control_history_rolls_over(self):
        settle, update = self.admin.settle, self.store.update

        def interrupt_finish(op_id, mutate):
            if mutate.__name__ == 'finish':
                raise InterruptedError('settlement exited after copying the receipt')
            return update(op_id, mutate)

        def stop_before_finish(op_id, n, **kwargs):
            if n == 1:
                return settle(op_id, n, **kwargs)
            with patch.object(adm, 'stop_admitted', return_value=False):
                self.admin.stop('owner', 'Stop persisted before sweep')
            kwargs['service_result'] = 'signal'
            with patch.object(self.store, 'update', side_effect=interrupt_finish):
                return settle(op_id, n, **kwargs)

        with patch.object(self.admin, 'settle', side_effect=stop_before_finish):
            with self.assertRaises(InterruptedError):
                self.push()
        [held] = self.store.list()
        self.assertEqual(self.admin.result(held['id'], 2)['native']['status'], 'created')
        self.admin.resume('owner', 'Resume before reconcile')
        self._roll_control_history_past_stop()
        collected = lambda *a, **kw: (1, 'ActiveState=inactive\nInvocationID=\nLoadState=not-found\n', '')
        with patch.dict(adm.RESULT_ROOTS, {adm.GOVX: self.tmp / 'private'}):
            [finished] = self.admin.reconcile(runner=collected)
        self.assertEqual(finished['state'], 'completed-after-cancel')
        self.assertEqual(finished['steps'][-1]['native']['status'], 'created')

    def test_pre_dispatch_refusal_distinguishes_stop_and_restore_epoch_bumps(self):
        for boundary in ('stop', 'stop with old history', 'restore'):
            with self.subTest(boundary=boundary):
                self.setUp()
                stopped = boundary != 'restore'
                self.login = adm.c.GITHUB_USER
                stage, settle = self.admin.stage, self.admin.settle

                def stage_before_identity_change(*args):
                    stage(*args)
                    self.login = ta.WRONG_LOGIN

                def bump_before_finish(op_id, n, **kwargs):
                    if n == 2:
                        if stopped:
                            with patch.object(adm, 'stop_admitted', return_value=False):
                                self.admin.stop('owner', 'Stop before the refusal settles')
                            self.admin.resume('owner', 'Resume before settlement')
                            if boundary == 'stop with old history':
                                self._roll_control_history_past_stop()
                        else:
                            self.store.bump_epoch(by='omctl host hermes restore', reason='restore of test-revision')
                    return settle(op_id, n, **kwargs)

                with patch.object(self.admin, 'stage', side_effect=stage_before_identity_change), \
                        patch.object(self.admin, 'settle', side_effect=bump_before_finish):
                    op = self.push()
                self.assertEqual(self.admin.result(op['id'], 2)['outcome'], 'not-dispatched')
                self.assertEqual(op['state'], 'unknown' if stopped else 'failed')
                self.assertEqual(bool(op.get('cancel')), stopped)
                self.assertEqual(self.admin.blockers(dict(op, id='op-000000000000')), [op['id']] if stopped else [])
                self.assertIsNone(self.remote_tip())

    def test_booked_push_reports_up_to_date_from_its_own_readback(self):
        stage = self.admin.stage

        def stage_after_independent_push(*args):
            git(self.src, 'push', '-q', str(self.remote), self.sha + ':refs/heads/' + BRANCH)
            return stage(*args)

        with patch.object(self.admin, 'stage', side_effect=stage_after_independent_push):
            op = self.push()
        self.assertEqual(op['state'], 'succeeded', op['verdict'])
        self.assertEqual([s.get('kind') for s in op['steps']], ['base', None])
        self.assertEqual(op['steps'][-1]['native']['status'], 'up to date')
        self.assertEqual(len(self.store.list()), 1)

    def test_repeated_post_probe_read_faults_retain_noop_until_reconcile_reads_its_receipt(self):
        import errno
        import om_admin_store as st

        git(self.src, 'push', '-q', str(self.remote), self.sha + ':refs/heads/' + BRANCH)
        update = self.admin._update_if_guarded
        open_file = os.open

        def fail_control_read(path, *args, **kwargs):
            if pathlib.Path(path) == self.store.state_path:
                raise OSError(errno.EIO, 'post-probe control read')
            return open_file(path, *args, **kwargs)

        def fail_noop_finish(op_id, mutate):
            if mutate.__name__ == 'settle':
                with patch.object(st.os, 'open', side_effect=fail_control_read):
                    return update(op_id, mutate)
            return update(op_id, mutate)

        with patch.object(self.admin, '_update_if_guarded', side_effect=fail_noop_finish):
            with self.assertRaises(adm.Refusal):
                self.push()
            [held] = self.store.list()
            self.assertEqual(held['state'], 'unknown')
            self.assertTrue(held['reserved'])
            self.assertIn('needs a check', held['needs_check'])
            for _ in range(2):
                with self.assertRaises(adm.Refusal):
                    self.admin.reconcile()
                self.assertEqual(self.store.read(held['id']), held)
        [settled] = self.admin.reconcile()
        self.assertEqual((settled['id'], settled['state']), (held['id'], 'succeeded'))
        self.assertEqual([s.get('kind') for s in settled['steps']], ['base'])

    def test_cancelled_push_with_a_mismatched_sha_receipt_stays_unknown(self):
        settle = self.admin.settle

        def settle_with_wrong_sha(op_id, n, *, state_root, **kwargs):
            if n == 2:
                self.admin.cancel(op_id, {'kind': 'owner'})
                path = state_root / (op_id[3:] + '-2') / 'result.json'
                receipt = json.loads(path.read_bytes())
                receipt['native']['sha'] = self.main
                path.write_text(json.dumps(receipt))
            return settle(op_id, n, state_root=state_root, **kwargs)

        with patch.object(self.admin, 'settle', side_effect=settle_with_wrong_sha):
            op = self.push()
        self.assertEqual(self.remote_tip(), self.sha)
        self.assertEqual(op['state'], 'unknown')
        self.assertEqual(op['steps'][-1]['state'], 'unknown')
        self.assertEqual(self.admin.reconcile(), [])

    def test_a_requested_push_runs_probe_bundle_and_push_and_settles_succeeded(self):
        op = self.push()
        self.assertEqual(op['state'], 'succeeded', op.get('verdict'))
        self.assertEqual([s.get('kind') for s in op['steps']], ['base', None])
        self.assertEqual(self.remote_tip(), self.sha)
        self.assertFalse((self.store.root / 'src' / (op['id'] + '.bundle')).exists())
        self.assertEqual(op['source']['kind'], 'telegram')

    def test_a_workflow_change_fails_without_its_consequence_and_lands_with_it(self):
        self.sha = commit(self.src, '.github/workflows/check.yml', 'on: push\n')
        op = self.push()
        self.assertEqual((op['state'], op['steps'][-1]['state']), ('failed', 'failed'))
        self.assertIn('changes .github', op['verdict'])
        self.assertIsNone(self.remote_tip())
        op = self.push(consequence=CONSEQUENCE)
        self.assertEqual(op['state'], 'succeeded', op.get('verdict'))
        self.assertEqual(op['notice'], {'text': CONSEQUENCE, 'sent': True})
        self.assertEqual(self.remote_tip(), self.sha)

    def test_a_failed_probe_finishes_the_operation_with_nothing_bundled_or_staged(self):
        self.login = ta.WRONG_LOGIN
        op = self.push()
        self.assertEqual((op['state'], [s.get('kind') for s in op['steps']]), ('failed', ['base']))
        self.assertIn('another GitHub account', op['verdict'])
        self.assertFalse([u for u in self.units if u[0] == '/usr/bin/env'])
        self.assertFalse((self.store.root / 'src' / (op['id'] + '.bundle')).exists())
        self.assertIsNone(self.remote_tip())

    def test_cancelled_unbooked_push_never_completes_after_cancel_from_independent_matching_ref(self):
        """a11.1: real request, base probe + settle, stage EAGAIN, concurrent cancel, independent matching ref, reconcile."""
        import errno
        import om_admin_store as st

        real_stage = self.admin.stage
        real_open = os.open
        state = {'fault_hit': False, 'cancelled': False}

        def stage_eagain_with_concurrent_cancel(op_id, name, data):
            if not state['fault_hit']:
                state['fault_hit'] = True

                def fail_once_state_open(path, *args, **kw):
                    if pathlib.Path(path) == self.store.state_path:
                        raise OSError(errno.EAGAIN, 'injected stage state.json EAGAIN')
                    return real_open(path, *args, **kw)

                try:
                    with patch.object(st.os, 'open', side_effect=fail_once_state_open):
                        return real_stage(op_id, name, data)
                except adm.Refusal:
                    # Owner cancels after stage refused on EAGAIN, before _control_fault runs cleanup.
                    self.admin.cancel(op_id, {'kind': 'owner'})
                    state['cancelled'] = True
                    raise
            return real_stage(op_id, name, data)

        with patch.object(self.admin, 'stage', side_effect=stage_eagain_with_concurrent_cancel):
            with self.assertRaises(adm.Refusal) as err:
                self.push()

        self.assertEqual(err.exception.code, 'control_state_needs_check')
        self.assertTrue(state['fault_hit'])
        self.assertTrue(state['cancelled'])
        ops = self.store.list()
        self.assertEqual(len(ops), 1)
        op = ops[0]
        self.assertEqual(op['state'], 'unknown')
        self.assertTrue(op.get('cancel'))
        self.assertEqual([s.get('kind') for s in op['steps']], ['base'])
        self.assertFalse((self.store.root / 'src' / (op['id'] + '.bundle')).exists())
        self.assertIsNone(self.remote_tip())

        # Independent local git writer creates the exact requested ref on the bare remote.
        git(self.src, 'push', '-q', str(self.remote), self.sha + ':refs/heads/' + BRANCH)
        self.assertEqual(self.remote_tip(), self.sha)

        # Real git readback and reconcile must NOT mark this unbooked push completed-after-cancel or succeeded,
        # and must NOT launch a remote readback unit.
        self.assertEqual(self.admin.readback_remote(op['id'])['readback'], 'not applicable')
        readback_launches = []

        def reconcile_runner(argv, timeout=60):
            if argv[:2] == ['systemctl', 'show']:
                return 0, b'ActiveState=inactive\nInvocationID=\n', b''
            readback_launches.append(argv)
            return 0, b'', b''

        reconciled = self.admin.reconcile(runner=reconcile_runner)
        self.assertEqual(reconciled, [])
        self.assertEqual(readback_launches, [])
        after = self.store.read(op['id'])
        self.assertEqual(after['state'], 'unknown')
        self.assertTrue(after.get('cancel'))
        self.assertEqual([s.get('kind') for s in after['steps']], ['base'])

        # Owner manual resolution clears the unknown op, and a subsequent same-branch push succeeds cleanly.
        resolved = self.admin.resolve(op['id'], 'failed', {'kind': 'owner'}, 'independent writer created ref')
        self.assertEqual(resolved['outcome'], 'failed')
        self.assertEqual(self.store.read(op['id'])['state'], 'failed')

        next_sha = commit(self.src, 'after-resolve.txt', 'follow-up\n')
        second = self.push(sha=next_sha)
        self.assertEqual(second['state'], 'succeeded', second.get('verdict'))
        self.assertEqual(self.remote_tip(), next_sha)

    def test_only_the_booked_push_receipt_proves_completion(self):
        """A matching ref alone leaves a booked push unknown, with or without cancellation."""
        # 1. Legitimate booked push cancelled in flight (after credentials delivered) still settles completed-after-cancel from its own receipt.
        real_settle = self.admin.settle

        def cancel_before_push_settle(op_id, n, **kw):
            if n == 2:
                self.admin.cancel(op_id, {'kind': 'owner'})
            return real_settle(op_id, n, **kw)

        with patch.object(self.admin, 'settle', side_effect=cancel_before_push_settle):
            op = self.push()
        self.assertEqual(op['state'], 'completed-after-cancel')
        self.assertEqual([s.get('kind') for s in op['steps']], ['base', None])
        self.assertEqual(self.remote_tip(), self.sha)

        # 2. A separate writer changes the ref after a booked push stops without a receipt.
        sha2 = commit(self.src, 'booked-unknown.txt', 'v2\n')
        cap = caps.get('git.push')
        plan2 = self.admin.plan(cap, self.args(sha=sha2))
        op2 = self.store.create({'capability': 'git.push', 'class': 'M', 'args': self.args(sha=sha2), 'plan': plan2,
                                 'plan_digest': adm.plan_digest(plan2), 'state': 'requested',
                                 'steps': [{'n': 1, 'kind': 'base', 'state': 'succeeded', 'settled_at': '2026-01-01T00:00:00Z'},
                                           {'n': 2, 'unit': adm.GOVX + 'x-2.service', 'state': 'running'}],
                                 'epoch': self.store.state()['epoch']})
        for s in ('planned', 'starting', 'running', 'unknown'):
            self.store.update(op2['id'], lambda o, s=s: o.update(state=s))
        git(self.src, 'push', '-q', str(self.remote), sha2 + ':refs/heads/' + BRANCH)
        settled2 = self.admin.reconcile(runner=lambda argv, timeout=20: (0, b'ActiveState=inactive\nInvocationID=\n', b''))
        self.assertEqual(settled2, [])
        self.assertEqual(self.store.read(op2['id'])['state'], 'unknown')

        # 3. Cancelled booked push that died unknown without its own receipt stays unknown despite matching ref
        # across both local _readback_locked and credentialed readback_remote/_settle_readback.
        sha3 = commit(self.src, 'booked-cancel-unknown.txt', 'v3\n')
        plan3 = self.admin.plan(cap, self.args(sha=sha3))
        op3 = self.store.create({'capability': 'git.push', 'class': 'M', 'args': self.args(sha=sha3), 'plan': plan3,
                                 'plan_digest': adm.plan_digest(plan3), 'state': 'requested',
                                 'cancel': {'by': 'owner', 'at': '2026-01-01T00:00:00Z'},
                                 'steps': [{'n': 1, 'kind': 'base', 'state': 'succeeded', 'settled_at': '2026-01-01T00:00:00Z'},
                                           {'n': 2, 'unit': adm.GOVX + 'x-2.service', 'state': 'running'}],
                                 'epoch': self.store.state()['epoch']})
        for s in ('planned', 'starting', 'running', 'unknown'):
            self.store.update(op3['id'], lambda o, s=s: o.update(state=s))
        git(self.src, 'push', '-q', str(self.remote), sha3 + ':refs/heads/' + BRANCH)
        settled3 = self.admin.reconcile(runner=lambda argv, timeout=20: (0, b'ActiveState=inactive\nInvocationID=\n', b''))
        self.assertEqual(settled3, [])
        self.assertEqual(self.admin.readback_remote(op3['id'])['readback'], 'not applicable')
        self.assertEqual(self.store.read(op3['id'])['state'], 'unknown')

        # Even if a credentialed readback step settles with outcome='succeeded', _settle_readback must not
        # mark a cancelled push completed-after-cancel from ref observation alone.
        rb_unit = adm.GOVX + op3['id'][3:] + '-3.service'
        self.store.update(op3['id'], lambda o: o['steps'].append(
            {'n': 3, 'unit': rb_unit, 'kind': 'readback', 'state': 'running', 'started_at': '2026-01-01T00:01:00Z'}))
        rb_root = self.tmp / 'rb-settle'
        rb_dir = rb_root / (op3['id'][3:] + '-3')
        rb_dir.mkdir(parents=True)
        (rb_dir / 'result.json').write_text(json.dumps({'ok': True, 'data': {'outcome': 'succeeded'}}))
        self.admin.settle(op3['id'], 3, service_result='success', exit_status='0', state_root=rb_root)
        after_rb = self.store.read(op3['id'])
        self.assertEqual(after_rb['state'], 'unknown')
        self.assertIsNone(after_rb['steps'][-1]['outcome'])

    def test_detached_waiter_pre_claim_eio_recovers_after_ended_via_start_waiting_and_reconcile(self):
        """a11.2: two real same-branch git.push requests + real settle/run_launch/ended recover after pre-claim EIO via start_waiting or reconcile."""
        import errno
        import om_admin_store as st

        for recovery in ('start_waiting', 'reconcile'):
            with self.subTest(recovery=recovery):
                self.setUp()
                sha1 = self.sha
                sha2 = commit(self.src, 'waiter-' + recovery + '.txt', 'waiter\n')
                govf_starts = []
                push_units = []
                real_runner = self.unit_runner

                def mock_units(argv, timeout=60, stdin=b''):
                    if argv[:2] == ['systemctl', 'show']:
                        return 0, b'ActiveState=active\nInvocationID=0123456789abcdef0123456789abcdef\n', b''
                    if argv and argv[0] == 'systemd-run':
                        unit = next(a.split('=', 1)[1] for a in argv if a.startswith('--unit='))
                        if unit.startswith(adm.GOVF):
                            govf_starts.append((unit, list(argv)))
                            return 0, b'', b''
                        op_id, n = 'op-' + unit.split('-')[2], int(unit.split('-')[3])
                        if n == 2:
                            # Hold the actual push step open so op2 queues behind op1.
                            push_units.append((op_id, n))
                            return 0, b'', b''
                    return real_runner(argv, timeout, stdin)

                self.admin.runner = mock_units

                # 1. Real request 1 books base probe (settled) + push step (running).
                op1 = self.push(sha=sha1)
                self.assertEqual(op1['state'], 'running')
                self.assertEqual([s.get('kind') for s in op1['steps']], ['base', None])
                self.assertEqual(push_units, [(op1['id'], 2)])

                # 2. Real request 2 on the same branch waits on op1.
                reply2 = self.admin.request(support.named({'v': 3, 'capability': 'git.push',
                                                           'args': self.args(sha=sha2),
                                                           'source': {'kind': 'telegram'}}), self.integration())
                self.assertEqual(reply2['run'], 'waiting')
                op2_id = reply2['op']['id']
                self.assertEqual(self.store.read(op2_id)['waiting_on'], [op1['id']])

                # 3. Real settle of blocker op1 reserves op2 with launch_handoff and queues om-govf once.
                state_root = self.tmp / ('settle-' + recovery)
                folder = state_root / (op1['id'][3:] + '-2')
                folder.mkdir(parents=True)
                (folder / 'result.json').write_text(json.dumps({
                    'ok': True, 'verdict': 'pushed',
                    'native': {'ref': 'refs/heads/' + BRANCH, 'sha': sha1, 'status': 'created'},
                    'data': {'repo': fam.repo_of(self.args()['project']), 'branch': BRANCH, 'sha': sha1},
                }))
                self.admin.settle(op1['id'], 2, service_result='success', exit_status='0', state_root=state_root)

                self.assertEqual(self.store.read(op1['id'])['state'], 'succeeded')
                self.assertEqual(len(govf_starts), 1)
                queued = self.store.read(op2_id)
                self.assertEqual(queued['state'], 'planned')
                self.assertTrue(queued.get('reserved'))
                self.assertEqual(queued['launch_handoff']['waiting_on'], [op1['id']])
                self.assertEqual(queued['launch_handoff']['attempt'], 1)

                # 4. Detached launcher om-govf hits one-shot EIO on its first protected state read before launch_claimed.
                real_open = os.open
                hit = {'eio': False}

                def fail_once_eio(path, *args, **kw):
                    if pathlib.Path(path) == self.store.state_path and not hit['eio']:
                        hit['eio'] = True
                        raise OSError(errno.EIO, 'injected pre-claim state.json EIO')
                    return real_open(path, *args, **kw)

                with patch.object(st.os, 'open', side_effect=fail_once_eio):
                    with self.assertRaises(adm.Refusal) as err:
                        self.admin.run_launch(op2_id, generation=self.store.read(op2_id)['reservation_generation'])
                self.assertTrue(hit['eio'])
                self.assertEqual(err.exception.code, 'control_state_unavailable')

                # 5. Normal ExecStopPost ended hook runs after the failed om-govf launch.
                after_ended = self.admin.ended(op2_id, 'exit-code', generation=queued['reservation_generation'])
                self.assertEqual(after_ended['state'], 'planned')
                self.assertFalse(after_ended.get('reserved'))
                self.assertFalse(after_ended.get('launch_claimed'))
                self.assertEqual(after_ended['steps'], [])
                self.assertEqual(after_ended.get('waiting_on'), [op1['id']])
                self.assertEqual(after_ended.get('launch_attempts'), 1)

                # 6. Healthy recovery via start_waiting or reconcile queues om-govf attempt 2 once.
                if recovery == 'start_waiting':
                    started = self.admin.start_waiting()
                    self.assertEqual([r['op']['id'] for r in started], [op2_id])
                else:
                    reconciled = self.admin.reconcile(runner=mock_units)
                    self.assertEqual([o['id'] for o in reconciled], [op2_id])
                self.assertEqual(len(govf_starts), 2)
                attempt2 = self.store.read(op2_id)
                self.assertEqual(attempt2['state'], 'planned')
                self.assertTrue(attempt2.get('reserved'))
                self.assertEqual(attempt2['launch_handoff']['attempt'], 2)

                # Neither scheduler duplicates om-govf while attempt 2 is active.
                self.assertEqual(self.admin.start_waiting(), [])
                self.assertEqual(self.admin.reconcile(runner=mock_units), [])
                self.assertEqual(len(govf_starts), 2)

                # 7. Healthy run_launch claims attempt 2 and books base + push step once.
                self.admin.run_launch(op2_id, generation=self.store.read(op2_id)['reservation_generation'])
                launched = self.store.read(op2_id)
                self.assertEqual(launched['state'], 'running')
                self.assertTrue(launched.get('launch_claimed'))
                self.assertNotIn('launch_handoff', launched)
                self.assertEqual([s.get('kind') for s in launched['steps']], ['base', None])
                self.assertEqual(push_units, [(op1['id'], 2), (op2_id, 2)])

                # Subsequent healthy start_waiting and reconcile produce no duplicate unit or step.
                self.assertEqual(self.admin.start_waiting(), [])
                self.assertEqual(self.admin.reconcile(runner=mock_units), [])
                self.assertEqual(len(govf_starts), 2)
                self.assertEqual(push_units, [(op1['id'], 2), (op2_id, 2)])


if __name__ == '__main__':
    unittest.main()
