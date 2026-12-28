"""`projects create` and `projects clone`: plans, authority, failures and repeats.

Every external command goes through one fake that knows GitHub, sudo and Git only as
far as these commands use them. An unexpected command fails the test instead of
reaching this machine, and c.run is never allowed.
"""
import contextlib
import io
import json
import os
import pathlib
import re
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import support
import om_core as c
import om_project_contract as contract
import om_project_create as pc
REAL_ORCA_SYNC = pc.orca_sync    # Base stubs it; OrcaSyncTests exercises the real one with Orca's apply mocked
import om_projects as projects

ABSENT = f"GraphQL: Could not resolve to a Repository with the name '{c.GITHUB_USER}/{{}}'. (repository)"
TOKEN = 'ghp_' + 'A' * 36
HEAD = 'a' * 40
MUTATING = ('projects', 'init', 'commit', 'create', 'push', 'clone', 'delete', 'rm')
ASSIGNMENT = re.compile(r'[A-Z_][A-Z0-9_]*=')


class FakeHost:
    """GitHub, sudo and Git as the create and clone flows see them."""

    def __init__(self, home, config, entry):
        self.home, self.config, self.entry = home, config, entry
        self.login = c.GITHUB_USER
        self.identity = True
        self.sudo = True
        self.remote = {}          # name -> {'name', 'visibility', 'main'}
        self.fail = {}            # key -> (rc, output)
        self.calls = []
        self.raw_calls = []
        self.envs = []            # (command, env assignments, stdin) per call
        self.on_mutation = None   # called with the short verb before a mutating command answers
        self.unexpected = []
        self.git = {}             # repo -> {'head', 'origin', 'init'}

    # ----- helpers -----
    def root(self, repo):
        return self.home / 'dev' / repo

    def _repo_of(self, path):
        return pathlib.Path(path).name

    def injected(self, key):
        return self.fail.get(key)

    def verbs(self):
        """The mutating commands that ran, in order, as short names."""
        out = []
        for args in self.calls:
            if args[:2] == ['sudo', '-n'] and len(args) > 3 and args[3] == 'projects':
                out.append('register')
            elif args[:3] == ['gh', 'repo', 'create']:
                out.append('create')
            elif args[:3] == ['gh', 'repo', 'clone'] or args[:2] == ['git', 'clone']:
                out.append('clone')
            elif args[0] == 'git' and len(args) > 3 and args[3] in ('init', 'add', 'commit', 'push'):
                out.append(args[3])
            elif any(word in args for word in ('delete', 'rm', 'rmdir')):
                out.append('DELETE')
        return out

    # ----- the fake -----
    def capture(self, args, timeout=20, stdin=None):
        args = list(args)
        self.raw_calls.append(list(args))
        assigned = []
        if args[0] == 'env':
            args = args[1:]
            while args and ASSIGNMENT.match(args[0]):
                assigned.append(args.pop(0))
        before = len(self.verbs())
        self.calls.append(args)
        self.envs.append((args, assigned, stdin))
        if args[0] in ('git', 'gh'):
            # Git, gh and ssh must never be able to wait on a prompt the console cannot show.
            self.expect(stdin is subprocess.DEVNULL and set(pc.NONINTERACTIVE) <= set(assigned)
                        and (args[0] == 'git' or 'GH_HOST=github.com' in assigned), args)
        if self.on_mutation and len(self.verbs()) > before:
            self.on_mutation(self.verbs()[-1])
        if args[:3] == ['gh', 'api', 'user']:
            return self.injected('gh-user') or (0, self.login)
        if args[:3] == ['git', 'config', '--get']:
            return (0, 'Tester') if self.identity else (1, '')
        if args[:3] == ['gh', 'repo', 'view']:
            if self.injected('gh-view'): return self.injected('gh-view')
            name = args[3].split('/', 1)[1]
            hit = next((r for k, r in self.remote.items() if k.lower() == name.lower()), None)
            if hit is None: return 1, ABSENT.format(name)
            return 0, json.dumps({'name': hit['name'], 'visibility': hit['visibility'].upper()})
        if args == ['sudo', '-n', 'true']:
            return (0, '') if self.sudo else (1, support.SUDO_NNP)
        if args[:2] == ['sudo', '-n'] and args[2] == str(self.entry):
            self.assert_register(args)
            if self.injected('register'): return self.injected('register')
            cfg = json.loads(self.config.read_text())
            if args[5] not in cfg['repos']:
                cfg['repos'].append(args[5])
                self.config.write_text(json.dumps(cfg))
                for p in projects.directories(args[5]): p.mkdir(parents=True, exist_ok=True)
            return 0, '{"action": "add-repo"}\nRegistration updated.'
        if args[:3] == ['gh', 'repo', 'create']:
            if self.injected('create'): return self.injected('create')
            repo = args[3].split('/', 1)[1]
            vis = '--private' in args and 'private' or 'public'
            self.expect(args[args.index('--source') + 1] == str(self.root(repo))
                        and args[args.index('--remote') + 1] == 'origin', args)
            self.remote[repo] = {'name': repo, 'visibility': (self.injected('visibility') or (0, vis))[1], 'main': None}
            self.git[repo]['origin'] = f'https://github.com/{c.GITHUB_USER}/' + repo + '.git'
            return 0, f'https://github.com/{c.GITHUB_USER}/' + repo
        if args[:3] == ['gh', 'repo', 'clone'] or args[:2] == ['git', 'clone']:
            if self.injected('clone'): return self.injected('clone')
            target = pathlib.Path(args[-1]); repo = target.name
            (target / '.git').mkdir(parents=True)
            self.git[repo] = {'init': True, 'head': HEAD, 'origin': f'git@github.com:{c.GITHUB_USER}/' + repo + '.git'}
            return 0, ''
        if args[0] == 'git' and args[1] == '-C':
            return self.git_c(self._repo_of(args[2]), pathlib.Path(args[2]), args[3:])
        self.expect(False, args)

    def assert_register(self, args):
        self.expect(args == ['sudo', '-n', str(self.entry), 'projects', 'add', args[5], 'apply'], args)

    def expect(self, ok, args):
        """A step swallows exceptions into its report, so a surprise is also kept for tearDown."""
        if not ok:
            self.unexpected.append(args)
            raise AssertionError('unexpected command in a mocked test: ' + ' '.join(map(str, args)))

    def git_c(self, repo, root, args):
        state = self.git.setdefault(repo, {'init': False, 'head': None, 'origin': None})
        verb = args[0]
        if verb == 'init':
            if self.injected('init'): return self.injected('init')
            (root / '.git').mkdir(); state['init'] = True; return 0, ''
        if verb == 'add': return 0, ''
        if verb == 'commit':
            if self.injected('commit'): return self.injected('commit')
            state['head'] = HEAD; return 0, ''
        if verb == 'push':
            if self.injected('push'): return self.injected('push')
            self.remote[repo]['main'] = state['head']; return 0, ''
        if args[:2] == ['remote', 'get-url']:
            return (0, state['origin']) if state['origin'] else (2, 'error: No such remote')
        if args[:2] == ['rev-parse', '--verify']:
            return (0, state['head']) if state['head'] else (128, 'fatal: Needed a single revision')
        if verb == 'ls-remote':
            main = self.remote.get(repo, {}).get('main')
            return 0, (main + '\trefs/heads/main') if main else ''
        if args[:2] == ['symbolic-ref', 'HEAD']:
            return (0, 'refs/heads/main') if state['init'] else (128, 'fatal: not a git repository')
        self.expect(False, ['git', '-C', str(root), *args])


class Base(unittest.TestCase):
    repos = ('demo-intake',)

    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        base = pathlib.Path(self.t.name)
        self.home = base / 'home'
        for d in ('dev', 'worktrees', '.local/state/om'):
            (self.home / d).mkdir(parents=True)
        for r in self.repos:
            for p in ('dev', 'worktrees'): (self.home / p / r).mkdir()
        self.config = base / 'config.json'
        self.config.write_text(json.dumps({'repos': list(self.repos), 'writable_profiles': ['.cache']}))
        self.entry = base / 'installed/bin/omctl'
        self.entry.parent.mkdir(parents=True); self.entry.write_text('#!/bin/sh\n')
        self.host = FakeHost(self.home, self.config, self.entry)
        self.stack = contextlib.ExitStack()
        enter = self.stack.enter_context
        for obj, key, val in ((c, 'HOME', self.home), (c, 'CONFIG', self.config),
                              (c, 'STATE', self.home / '.local/state/om'), (c, 'ENTRY', self.entry),
                              (projects, 'DROPINS', base / 'dropins')):
            enter(patch.object(obj, key, val))
        enter(patch.object(c, 'capture', side_effect=self.host.capture))
        enter(patch.object(c, 'run', side_effect=AssertionError('c.run is not used by create/clone')))
        enter(patch.object(pc, 'orca_sync', return_value='Orca: fixture'))    # #404: never the host's Orca
        enter(patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())))
        self.require_owner = enter(patch.object(c, 'require_owner'))
        self.require_host = enter(patch.object(c, 'require_host'))
        self.context = enter(patch.object(pc.om_context, 'inspect', return_value={'no_new_privileges': 0}))
        self.inspect = enter(patch.object(contract, 'inspect', return_value=[]))

    def tearDown(self):
        self.stack.close()
        self.assertEqual(self.host.unexpected, [])
        self.t.cleanup()

    def step(self, result, sid):
        return next(s for s in result['steps'] if s['id'] == sid)

    def statuses(self, result):
        return {s['id']: s['status'] for s in result['steps']}

    def assert_nothing_changed(self):
        self.assertEqual(self.host.verbs(), [])

    def main(self, *argv, tty=False, answer=None):
        out = io.StringIO()
        tty_stream = type('Tty', (io.StringIO,), {'isatty': lambda self: tty})
        with patch('sys.stdout', new=out), patch('sys.stdin', new=tty_stream()), \
             patch('builtins.input', **({'side_effect': answer} if isinstance(answer, list)
                                        else {'return_value': answer})) as self.asked:
            out.isatty = lambda: tty
            code = pc.main(list(argv))
        return code, out.getvalue()


class CreatePlanTests(Base):
    def test_plan_is_complete_json_and_changes_nothing(self):
        code, out = self.main('create', 'demo-radio', '--private', '--json')
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertEqual(set(result), {'action', 'repo', 'visibility', 'initialize', 'remote', 'path', 'steps',
                                       'status', 'activation_pending'})
        self.assertEqual((result['action'], result['repo'], result['visibility'], result['initialize']),
                         ('create', 'demo-radio', 'private', 'readme'))
        self.assertEqual((result['remote'], result['path']), (f'{c.GITHUB_USER}/demo-radio', str(self.home / 'dev/demo-radio')))
        self.assertEqual(result['status'], 'planned')
        self.assertTrue(result['activation_pending'])
        self.assertEqual([s['id'] for s in result['steps']], [s['id'] for s in pc.stages('create', 'readme')])
        for s in result['steps']:
            self.assertEqual(set(s), {'id', 'label', 'status', 'detail'})
        self.assertEqual({s['status'] for s in result['steps'][:6]}, {'ok'})
        self.assertEqual({s['status'] for s in result['steps'][6:]}, {'planned'})
        self.assert_nothing_changed()
        self.assertFalse((self.home / 'dev/demo-radio').exists())
        self.assertNotIn('demo-radio', json.loads(self.config.read_text())['repos'])

    def test_empty_plan_skips_commit_push_and_git_identity(self):
        self.host.identity = False
        result = pc.plan('create', 'demo-radio', 'public', 'empty')
        self.assertEqual(result['status'], 'planned')
        st = self.statuses(result)
        self.assertNotIn('git-identity', st)
        self.assertEqual((st['readme'], st['push']), ('skipped', 'skipped'))

    def test_registered_empty_project_needs_no_sudo(self):
        self.host.sudo = False
        result = pc.plan('create', 'demo-intake', 'private', 'readme')
        self.assertEqual(result['status'], 'planned')
        self.assertEqual((self.step(result, 'sudo')['status'], self.step(result, 'register')['status']),
                         ('skipped', 'skipped'))
        self.assertFalse(result['activation_pending'])
        self.assertNotIn(['sudo', '-n', 'true'], self.host.calls)

    def test_text_plan_names_every_stage_and_the_apply_word(self):
        code, out = self.main('create', 'demo-radio', '--private')
        self.assertEqual(code, 0)
        for s in pc.stages('create'):
            self.assertIn(s['label'], out)
        self.assertIn('apply', out)
        self.assertIn(pc.ACTIVATE, out)
        self.assertIn('DRAINED', out)


class AuthorityTests(Base):
    """Every refusal is reported by the plan, and the same refusal stops the apply."""

    def refused(self, result, sid, words):
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(self.step(result, sid)['status'], 'failed')
        self.assertIn(words, self.step(result, sid)['detail'])
        for w in pc.WORK:
            if w in self.statuses(result): self.assertEqual(self.statuses(result)[w], 'not-run')
        self.assertFalse(result['activation_pending'])

    def both(self, sid, words, repo='demo-radio'):
        self.refused(pc.plan('create', repo, 'private', 'readme'), sid, words)
        self.refused(pc.execute('create', repo, 'private', 'readme'), sid, words)
        self.assert_nothing_changed()

    def test_root_is_refused(self):
        self.require_owner.side_effect = ValueError('Run omctl projects as j3w1, not root and not through sudo.')
        self.both('owner', 'not root')

    def test_registered_empty_project_cannot_be_created_from_a_sandbox(self):
        self.context.return_value = {'no_new_privileges': 1}
        self.both('owner', 'owner shell', repo='demo-intake')

    def test_refused_preflight_does_not_create_a_lock_or_state_directory(self):
        self.require_owner.side_effect = ValueError('not owner')
        pc.execute('create', 'demo-radio', 'private', 'readme')
        self.assertFalse(pc.lock_path().exists())

    def test_wrong_host_is_refused(self):
        self.require_host.side_effect = ValueError('Refusing: expected forge, found elsewhere')
        self.both('owner', 'expected forge')

    def test_github_signed_in_as_someone_else(self):
        self.host.login = 'someone-else'
        self.both('github', f'someone-else, not {c.GITHUB_USER}')

    def test_github_unreachable_is_not_identity(self):
        self.host.fail['gh-user'] = (1, 'error connecting to api.github.com')
        self.both('github', 'Cannot verify')

    def test_missing_git_identity_for_a_readme_commit(self):
        self.host.identity = False
        self.both('git-identity', 'user.name')

    def test_sudo_refused_in_this_context(self):
        self.host.sudo = False
        self.both('sudo', 'sudo -v')

    def test_missing_installed_entry_point(self):
        self.entry.unlink()
        self.both('sudo', 'installed entry point')

    def test_existing_remote_is_never_created_over(self):
        self.host.remote['demo-radio'] = {'name': 'demo-radio', 'visibility': 'private', 'main': HEAD}
        self.both('remote-free', 'already exists')

    def test_remote_case_variant_counts_as_existing(self):
        self.host.remote['Demo-Radio'] = {'name': 'Demo-Radio', 'visibility': 'public', 'main': HEAD}
        self.both('remote-free', 'already exists')

    def test_failed_lookup_is_not_absence(self):
        self.host.fail['gh-view'] = (1, 'error connecting to api.github.com')
        self.both('remote-free', 'not absence')

    def test_invalid_names(self):
        for bad in ('j3w1/demo-radio', '../x', '-x', 'x.wiki', 'x.git', ''):
            with self.subTest(bad):
                self.refused(pc.plan('create', bad, 'private', 'readme'), 'local', '')
        self.assert_nothing_changed()

    def test_case_conflict_with_a_registered_name(self):
        self.both('local', 'case conflicts', repo='Demo-Intake')

    def test_similar_name_needs_explicit_registration(self):
        self.both('local', '--allow-similar', repo='demo-intakerr')

    def test_unregistered_leftover_directory(self):
        (self.home / 'dev/demo-radio').mkdir()
        self.both('local', 'already exists')

    def test_registered_project_with_data(self):
        (self.home / 'dev/demo-intake/keep').write_text('work')
        self.both('local', 'already holds data', repo='demo-intake')
        self.assertTrue((self.home / 'dev/demo-intake/keep').exists())

    def test_registered_project_missing_its_task_root(self):
        (self.home / 'worktrees/demo-intake').rmdir()
        self.both('local', 'projects check', repo='demo-intake')

    def test_symlinked_root_is_refused(self):
        (self.home / 'dev/demo-intake').rmdir()
        (self.home / 'dev/demo-intake').symlink_to(self.home / 'worktrees')
        self.both('local', 'symlink', repo='demo-intake')

    def test_workspace_contract_blocks_registration(self):
        self.inspect.return_value = [contract.finding('workspace-parent', contract.FAIL, 'dev is group writable')]
        self.both('local', 'workspace-parent')

    def test_apply_revalidates_what_the_plan_saw(self):
        self.assertEqual(pc.plan('create', 'demo-radio', 'private', 'readme')['status'], 'planned')
        self.host.remote['demo-radio'] = {'name': 'demo-radio', 'visibility': 'public', 'main': None}
        result = pc.execute('create', 'demo-radio', 'private', 'readme')
        self.refused(result, 'remote-free', 'already exists')
        self.assert_nothing_changed()

    def test_every_preflight_failure_is_reported_at_once(self):
        self.host.login = 'other'; self.host.sudo = False
        result = pc.plan('create', 'demo-radio', 'private', 'readme')
        self.assertEqual([s['id'] for s in result['steps'] if s['status'] == 'failed'], ['github', 'sudo'])


class CreateApplyTests(Base):
    def test_shell_github_host_cannot_redirect_creation(self):
        with patch.dict(os.environ, {'GH_HOST': 'enterprise.example'}):
            result = pc.execute('create', 'demo-radio', 'private', 'readme')
        self.assertEqual(result['status'], 'complete')
        calls = [(args, env) for args, env, _ in self.host.envs if args[0] == 'gh']
        self.assertTrue(calls)
        self.assertTrue(all('GH_HOST=github.com' in env for _, env in calls))
        self.assertTrue(all(raw[0] == 'env' for raw in self.host.raw_calls if 'gh' in raw))

    def test_git_github_and_ssh_can_never_prompt(self):
        self.host.remote['demo-tagging-app'] = {'name': 'demo-tagging-app', 'visibility': 'private', 'main': HEAD}
        self.assertEqual(pc.execute('create', 'demo-radio', 'private', 'readme')['status'], 'complete')
        self.assertEqual(pc.execute('clone', 'demo-tagging-app')['status'], 'complete')
        tools = [(args, env, stdin) for args, env, stdin in self.host.envs if args[0] in ('git', 'gh')]
        self.assertEqual({args[0] for args, _, _ in tools}, {'git', 'gh'})
        for args, env, stdin in tools:
            self.assertIs(stdin, subprocess.DEVNULL, args)
            for word in ('GIT_TERMINAL_PROMPT=0', 'GIT_ASKPASS=/bin/false', 'SSH_ASKPASS=/bin/false'):
                self.assertIn(word, env, args)
            ssh = next(x for x in env if x.startswith('GIT_SSH_COMMAND='))
            self.assertIn('BatchMode=yes', ssh)
            self.assertIn('StrictHostKeyChecking=yes', ssh)
        # sudo -n never prompts and is not a Git or GitHub operation; its stdin is left alone.
        self.assertTrue(all(stdin is None for args, _, stdin in self.host.envs if args[0] == 'sudo'))

    def test_readme_project_end_to_end(self):
        result = pc.execute('create', 'demo-radio', 'private', 'readme')
        self.assertEqual(result['status'], 'complete', result)
        self.assertEqual(self.host.verbs(), ['register', 'init', 'add', 'commit', 'create', 'push'])
        self.assertEqual({s['status'] for s in result['steps']}, {'ok'})
        self.assertEqual((self.home / 'dev/demo-radio/README.md').read_text(), '# demo-radio\n')
        self.assertIn('demo-radio', json.loads(self.config.read_text())['repos'])
        self.assertEqual(self.host.remote['demo-radio']['main'], HEAD)
        self.assertTrue(result['activation_pending'])
        create = next(a for a in self.host.calls if a[:3] == ['gh', 'repo', 'create'])
        self.assertEqual(create, ['gh', 'repo', 'create', f'{c.GITHUB_USER}/demo-radio', '--private', '--source',
                                  str(self.home / 'dev/demo-radio'), '--remote', 'origin'])
        self.assertNotIn('--push', create)

    def test_empty_public_project(self):
        result = pc.execute('create', 'demo-radio', 'public', 'empty')
        self.assertEqual(result['status'], 'complete', result)
        self.assertEqual(self.host.verbs(), ['register', 'init', 'create'])
        self.assertFalse((self.home / 'dev/demo-radio/README.md').exists())
        self.assertIn('--public', next(a for a in self.host.calls if a[:3] == ['gh', 'repo', 'create']))

    def test_registered_empty_project_is_used_without_sudo(self):
        result = pc.execute('create', 'demo-intake', 'private', 'readme')
        self.assertEqual(result['status'], 'complete', result)
        self.assertEqual(self.host.verbs(), ['init', 'add', 'commit', 'create', 'push'])
        self.assertFalse(result['activation_pending'])

    def test_root_boundary_uses_the_installed_entry_point_only(self):
        pc.execute('create', 'demo-radio', 'private', 'readme')
        registers = [a for a in self.host.calls if a[:2] == ['sudo', '-n'] and a[2] != 'true']
        self.assertEqual(registers, [['sudo', '-n', str(self.entry), 'projects', 'add', 'demo-radio', 'apply']])
        self.assertFalse(any(a[0] == 'omctl' or 'kit/bin' in ' '.join(a) for a in self.host.calls))

    def test_repeat_after_success_is_refused_not_duplicated(self):
        self.assertEqual(pc.execute('create', 'demo-radio', 'private', 'readme')['status'], 'complete')
        before = list(self.host.verbs())
        again = pc.execute('create', 'demo-radio', 'private', 'readme')
        self.assertEqual(again['status'], 'failed')
        self.assertEqual({self.step(again, 'local')['status'], self.step(again, 'remote-free')['status']}, {'failed'})
        self.assertEqual(self.host.verbs(), before)

    def test_concurrent_run_is_refused_before_anything(self):
        with patch.object(c, 'lock', side_effect=ValueError('Another operation holds the lock')):
            with self.assertRaises(ValueError):
                pc.execute('create', 'demo-radio', 'private', 'readme')
        self.assert_nothing_changed()

    def test_lock_lives_in_the_owner_state(self):
        self.assertEqual(pc.lock_path(), self.home / '.local/state/om/projects.lock')
        pc.execute('create', 'demo-radio', 'private', 'empty')
        self.assertTrue(pc.lock_path().exists())


class PartialFailureTests(Base):
    """A failure stops, keeps what exists, deletes nothing and says how to finish."""

    def failed_at(self, key, sid, output='boom', visibility='private', initialize='readme'):
        self.host.fail[key] = output if isinstance(output, tuple) else (1, output)
        result = pc.execute('create', 'demo-radio', visibility, initialize)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(self.step(result, sid)['status'], 'failed')
        after = [s['id'] for s in result['steps']][[s['id'] for s in result['steps']].index(sid) + 1:]
        self.assertEqual({self.statuses(result)[x] for x in after} - {'not-run'}, set())
        self.assertNotIn('DELETE', self.host.verbs())
        return result

    def test_registration_failure_changes_nothing_else(self):
        result = self.failed_at('register', 'register', 'sudo: a password is required')
        self.assertEqual(self.host.verbs(), ['register'])
        self.assertFalse((self.home / 'dev/demo-radio').exists())
        self.assertFalse(result['activation_pending'])

    def test_init_failure_keeps_the_registration(self):
        result = self.failed_at('init', 'init', 'fatal: cannot mkdir')
        self.assertIn('demo-radio', json.loads(self.config.read_text())['repos'])
        self.assertTrue(result['activation_pending'])

    def test_remote_create_failure_keeps_the_local_repository(self):
        result = self.failed_at('create', 'create-remote', 'HTTP 422: name already exists ' + TOKEN)
        self.assertTrue((self.home / 'dev/demo-radio/.git').is_dir())
        self.assertTrue((self.home / 'dev/demo-radio/README.md').is_file())
        detail = self.step(result, 'create-remote')['detail']
        self.assertNotIn(TOKEN, detail)
        self.assertIn('REDACTED', detail)
        self.assertIn(f'gh repo view {c.GITHUB_USER}/demo-radio', detail)

    def test_push_failure_keeps_remote_and_commit(self):
        result = self.failed_at('push', 'push', 'fatal: unable to access')
        self.assertIn('demo-radio', self.host.remote)
        self.assertIn('git -C ' + str(self.home / 'dev/demo-radio') + ' push -u origin main',
                      self.step(result, 'push')['detail'])
        self.assertEqual(self.step(result, 'verify')['status'], 'not-run')

    def test_wrong_visibility_does_not_verify(self):
        result = self.failed_at('visibility', 'verify', 'public')
        self.assertIn('not private', self.step(result, 'verify')['detail'])

    def test_exit_codes_tell_refusal_from_partial_failure(self):
        self.host.fail['push'] = (1, 'fatal')
        self.assertEqual(self.main('create', 'demo-radio', '--private', '--json', 'apply')[0], 2)
        self.host.fail.clear()
        self.assertEqual(self.main('create', 'demo-radio', '--private', '--json', 'apply')[0], 3)

    def test_failure_json_never_carries_a_secret(self):
        self.host.fail['gh-view'] = (1, 'HTTP 401 token ' + TOKEN)
        code, out = self.main('create', 'demo-radio', '--private', '--json')
        self.assertEqual(code, 3)
        self.assertNotIn(TOKEN, out)
        self.assertEqual(json.loads(out)['status'], 'failed')


class ProgressRecordTests(Base):
    """One redacted record per apply attempt: before each change, after its result, and on Ctrl-C."""

    def records(self):
        folder = pc.reports_dir()
        return sorted(folder.glob('project-*.json')) if folder.is_dir() else []

    def only_record(self):
        found = self.records()
        self.assertEqual(len(found), 1, found)
        return found[0], json.loads(found[0].read_text())

    def test_reports_folder_is_the_owner_state_not_repository_evidence(self):
        self.assertEqual(pc.reports_dir(), self.home / '.local/state/om/reports')

    def test_plans_and_refused_preflights_write_nothing(self):
        pc.plan('create', 'demo-radio', 'private', 'readme')
        self.main('create', 'demo-radio', '--private', '--json')
        self.host.login = 'someone-else'
        self.assertEqual(pc.execute('create', 'demo-radio', 'private', 'readme')['status'], 'failed')
        self.assertEqual(self.records(), [])
        self.assertFalse(pc.reports_dir().exists())

    def test_success_leaves_one_final_owner_only_record(self):
        result = pc.execute('create', 'demo-radio', 'private', 'readme')
        path, saved = self.only_record()
        self.assertEqual(saved, result)
        self.assertEqual(saved['status'], 'complete')
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(pc.reports_dir().stat().st_mode), 0o700)
        self.assertTrue(path.name.startswith('project-create-demo-radio-'))

    def test_each_change_is_recorded_before_it_runs(self):
        seen = []

        def snapshot(verb):
            # What a killed process leaves: the record on disk when the command started.
            _, saved = self.only_record()
            running = [s['id'] for s in saved['steps'] if s['status'] == 'running']
            seen.append((verb, saved['status'], running,
                         [s['status'] for s in saved['steps'][:saved['steps'].index(
                             next(s for s in saved['steps'] if s['status'] == 'running'))]]))
        self.host.on_mutation = snapshot
        self.assertEqual(pc.execute('create', 'demo-radio', 'private', 'readme')['status'], 'complete')
        self.assertEqual([(v, st, r) for v, st, r, _ in seen],
                         [('register', 'running', ['register']), ('init', 'running', ['init']),
                          ('add', 'running', ['readme']), ('commit', 'running', ['readme']),
                          ('create', 'running', ['create-remote']), ('push', 'running', ['push'])])
        for _, _, _, before in seen:
            self.assertTrue(set(before) <= {'ok', 'skipped'}, before)

    def test_a_killed_process_leaves_its_running_stage_and_recovery(self):
        kept = {}

        def killed(verb):
            if verb == 'push':
                kept.update(json.loads(self.only_record()[0].read_text()))
        self.host.on_mutation = killed
        pc.execute('create', 'demo-radio', 'private', 'readme')
        push = self.step(kept, 'push')
        self.assertEqual((kept['status'], push['status']), ('running', 'running'))
        self.assertIn('result is unknown', push['detail'])
        self.assertIn('push -u origin main', push['detail'])
        self.assertEqual(self.step(kept, 'create-remote')['status'], 'ok')
        self.assertEqual(self.step(kept, 'verify')['status'], 'planned')

    def test_failure_names_its_record_without_new_keys_or_secrets(self):
        self.host.fail['push'] = (1, 'fatal: unable to access ' + TOKEN)
        code, out = self.main('create', 'demo-radio', '--private', '--json', 'apply')
        result = json.loads(out)
        self.assertEqual(code, 2)
        self.assertEqual(set(result), {'action', 'repo', 'visibility', 'initialize', 'remote', 'path', 'steps',
                                       'status', 'activation_pending'})
        path, saved = self.only_record()
        self.assertIn('Progress record: ' + str(path), self.step(result, 'push')['detail'])
        self.assertEqual(saved, result)
        self.assertNotIn(TOKEN, path.read_text())
        self.assertNotIn(TOKEN, out)
        self.main('create', 'demo-radio', '--private', 'apply')   # a refused repeat writes no new record
        self.assertEqual(len(self.records()), 1)

    def test_every_attempt_gets_its_own_record(self):
        self.host.remote['demo-tagging-app'] = {'name': 'demo-tagging-app', 'visibility': 'private', 'main': HEAD}
        pc.execute('create', 'demo-radio', 'private', 'empty')
        pc.execute('clone', 'demo-tagging-app')
        with patch.object(pc.os, 'getpid', return_value=1):
            a, b = pc.Record('clone', 'x'), pc.Record('clone', 'x')
        self.assertNotEqual(a.path, b.path)
        self.assertEqual(len(self.records()), 4)

    def test_a_record_never_holds_secret_bytes(self):
        record = pc.Record('create', 'demo-radio')
        leaked = {'action': 'create', 'token': TOKEN, 'steps': [{'id': 'push', 'label': 'Push', 'status': 'failed',
                                                                'detail': 'https://j3w1:' + TOKEN + '@github.com x'}]}
        self.assertTrue(record.save(leaked))
        text = record.path.read_text()
        self.assertNotIn(TOKEN, text)
        self.assertIn('REDACTED', text)

    def test_ctrl_c_during_remote_creation_is_uncertain_not_undone(self):
        def interrupt(verb):
            if verb == 'create': raise KeyboardInterrupt
        self.host.on_mutation = interrupt
        code, out = self.main('create', 'demo-radio', '--private', '--json', 'apply')
        self.assertEqual(code, 130)
        result = json.loads(out)
        self.assertEqual(result['status'], 'failed')
        detail = self.step(result, 'create-remote')['detail']
        self.assertEqual(self.step(result, 'create-remote')['status'], 'failed')
        self.assertIn('may or may not have taken effect', detail)
        self.assertIn('nothing was undone', detail)
        self.assertIn(f'gh repo view {c.GITHUB_USER}/demo-radio', detail)
        self.assertEqual((self.step(result, 'push')['status'], self.step(result, 'verify')['status']),
                         ('not-run', 'not-run'))
        path, saved = self.only_record()
        self.assertEqual(saved, result)
        self.assertIn(str(path), detail)
        self.assertNotIn('running', {s['status'] for s in result['steps']})
        self.assertNotIn('DELETE', self.host.verbs())
        self.assertTrue((self.home / 'dev/demo-radio/.git').is_dir())
        self.assertIn('demo-radio', json.loads(self.config.read_text())['repos'])
        self.assertFalse(pc.lock_path().exists() and _locked(pc.lock_path()))

    def test_ctrl_c_text_output_and_the_python_interface(self):
        def interrupt(verb):
            if verb == 'clone': raise KeyboardInterrupt
        self.host.remote['demo-tagging-app'] = {'name': 'demo-tagging-app', 'visibility': 'private', 'main': HEAD}
        self.host.on_mutation = interrupt
        with self.assertRaises(pc.Interrupted) as caught:
            pc.execute('clone', 'demo-tagging-app')
        self.assertIsInstance(caught.exception, KeyboardInterrupt)
        self.assertEqual(self.step(caught.exception.result, 'clone')['status'], 'failed')
        self.assertEqual(self.main('clone', 'demo-radio-missing', 'apply')[0], 3)   # refused: no record
        self.assertEqual(len(self.records()), 1)

    def test_a_record_that_cannot_be_created_refuses_before_any_change(self):
        pc.reports_dir().parent.mkdir(parents=True, exist_ok=True)
        pc.reports_dir().write_text('not a folder')
        with self.assertRaisesRegex(ValueError, 'nothing was changed'):
            pc.execute('create', 'demo-radio', 'private', 'readme')
        self.assert_nothing_changed()

    def test_a_record_that_cannot_be_written_refuses_before_any_change(self):
        with patch.object(c, 'atomic', side_effect=OSError(28, 'No space left on device')):
            with self.assertRaisesRegex(ValueError, 'No space left'):
                pc.execute('create', 'demo-radio', 'private', 'readme')
        self.assert_nothing_changed()
        self.assertEqual(self.records(), [])

    def test_a_record_lost_mid_run_stops_before_the_next_change(self):
        real = pc.Record.save
        calls = []

        def save(record, payload):
            calls.append(payload['status'])
            if self.host.verbs() == ['register', 'init']:
                record.error = 'No space left on device'
                return False
            return real(record, payload)
        with patch.object(pc.Record, 'save', save):
            result = pc.execute('create', 'demo-radio', 'private', 'readme')
        self.assertEqual(self.host.verbs(), ['register', 'init'])
        readme = self.step(result, 'readme')
        self.assertEqual(readme['status'], 'failed')
        self.assertIn('Not started', readme['detail'])
        self.assertIn('could not be updated', readme['detail'])
        self.assertEqual(self.step(result, 'push')['status'], 'not-run')


def _locked(path):
    import fcntl
    with open(path) as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False


class CommandLineTests(Base):
    def test_exactly_one_visibility_without_a_terminal(self):
        from omctl.model import Usage
        with self.assertRaises(Usage):
            self.main('create', 'demo-radio')
        with self.assertRaises(ValueError):
            self.main('create', 'demo-radio', '--private', '--public')
        self.assert_nothing_changed()

    def test_json_never_prompts(self):
        from omctl.model import Usage
        with self.assertRaises(Usage):
            self.main('create', 'demo-radio', '--json', tty=True)
        self.asked.assert_not_called()

    def test_private_is_the_interactive_default(self):
        code, out = self.main('create', 'demo-radio', tty=True, answer='')
        self.assertEqual(code, 0)
        self.assertIn('private', out)
        self.assertEqual(self.asked.call_count, 2)

    def test_interactive_public_and_nonsense(self):
        code, out = self.main('create', 'demo-radio', tty=True, answer=['public', ''])
        self.assertIn('public', out)
        with self.assertRaises(ValueError):
            self.main('create', 'demo-radio', tty=True, answer='secret')

    def test_empty_and_readme_are_exclusive(self):
        with self.assertRaises(ValueError):
            self.main('create', 'demo-radio', '--private', '--empty', '--readme')

    def test_readme_is_the_default(self):
        _, out = self.main('create', 'demo-radio', '--private', '--json')
        self.assertEqual(json.loads(out)['initialize'], 'readme')

    def test_apply_word_runs_and_its_absence_plans(self):
        _, out = self.main('create', 'demo-radio', '--public', '--empty', '--json')
        self.assertEqual(json.loads(out)['status'], 'planned')
        self.assert_nothing_changed()
        code, out = self.main('create', 'demo-radio', '--public', '--empty', '--json', 'apply')
        self.assertEqual((code, json.loads(out)['status']), (0, 'complete'))

    def test_verb_is_required(self):
        with self.assertRaises(SystemExit), patch('sys.stderr', new=io.StringIO()):
            pc.main(['demo-radio', '--private'])

    def test_origin_matching_is_exact(self):
        good = (f'https://github.com/{c.GITHUB_USER}/x.git', f'https://github.com/{c.GITHUB_USER}/x', f'git@github.com:{c.GITHUB_USER}/x.git',
                f'ssh://git@github.com/{c.GITHUB_USER}/x.git')
        bad = (f'https://github.com/{c.GITHUB_USER}/xy.git', 'https://github.com/other/x.git', f'https://evil.example/{c.GITHUB_USER}/x.git',
               f'https://github.com/{c.GITHUB_USER}/x.git.evil', 'file:///tmp/x')
        for url in good: self.assertTrue(pc.origin_matches(url, 'x'), url)
        for url in bad: self.assertFalse(pc.origin_matches(url, 'x'), url)


class OrcaSyncTests(Base):
    """#404 part 2: a complete clone or create adds the checkout to Orca with `host orca repos`'s own apply; the
    registration never fails for it, and a plan or a failure carries no Orca line."""
    def setUp(self):
        super().setUp()
        self.host.remote['demo-tagging-app'] = {'name': 'demo-tagging-app', 'visibility': 'private', 'main': HEAD}
        self.path = str(self.home / 'dev/demo-tagging-app')

    def test_a_complete_clone_reports_its_orca_line_and_a_plan_carries_none(self):
        code, out = self.main('clone', 'demo-tagging-app', '--json', 'apply')
        result = json.loads(out)
        self.assertEqual((code, result['status'], result['orca']), (0, 'complete', 'Orca: fixture'), result)
        planned = json.loads(self.main('clone', 'demo-tagging-app', '--json')[1])
        self.assertNotIn('orca', planned)

    def test_a_successful_orca_add_owes_no_restart_and_an_owed_add_keeps_the_warning(self):
        # Review a1.8: "added" and "visible only after a drained restart" must not be printed together.
        for line, pending in (('Orca: added ' + self.path + '.', False), ('Orca: already lists ' + self.path + '.', False),
                              ('Orca: `omctl host orca repos apply` is owed (stopped).', True)):
            with self.subTest(line=line):
                self.setUp()
                with patch.object(pc, 'orca_sync', return_value=line):
                    code, out = self.main('clone', 'demo-tagging-app', '--json', 'apply')
                result = json.loads(out)
                self.assertEqual((code, result['orca'], result['activation_pending']), (0, line, pending), result)
                self.assertEqual('drained restart' in pc.render(result), pending)

    def test_the_real_hook_uses_the_one_repos_apply_and_never_fails_the_registration(self):
        import om_orca
        cases = {'added': ({'added': [self.path], 'add': []}, 'Orca: added ' + self.path + '.'),
                 'already': ({'added': [], 'add': []}, 'Orca: already lists ' + self.path + '.')}
        for name, (plan, line) in cases.items():
            with self.subTest(case=name), patch.object(os, 'geteuid', return_value=1000), \
                    patch.object(om_orca, 'repos_apply', return_value=plan) as applied:
                self.assertEqual(REAL_ORCA_SYNC('demo-tagging-app'), line)
                applied.assert_called_once_with()
        stopped = ValueError('orca repo list did not answer (connect ENOENT). Is Orca running? sudo omctl host orca status')
        with patch.object(os, 'geteuid', return_value=1000), patch.object(om_orca, 'repos_apply', side_effect=stopped):
            line = REAL_ORCA_SYNC('demo-tagging-app')
        self.assertTrue(line.startswith('Orca: `omctl host orca repos apply` is owed ('), line)
        with patch.object(os, 'geteuid', return_value=0), \
                patch.object(om_orca, 'repos_apply', side_effect=AssertionError('never as root')):
            self.assertIn(f'is owed (run it as {c.OWNER}', REAL_ORCA_SYNC('demo-tagging-app'))


class CloneTests(Base):
    def setUp(self):
        super().setUp()
        self.host.remote['demo-tagging-app'] = {'name': 'demo-tagging-app', 'visibility': 'private', 'main': HEAD}

    def test_plan_changes_nothing(self):
        code, out = self.main('clone', 'demo-tagging-app', '--json')
        result = json.loads(out)
        self.assertEqual((code, result['status'], result['visibility'], result['initialize']),
                         (0, 'planned', 'private', None))
        self.assertEqual([s['id'] for s in result['steps']], [s['id'] for s in pc.stages('clone')])
        self.assert_nothing_changed()

    def test_registers_then_clones(self):
        result = pc.execute('clone', 'demo-tagging-app')
        self.assertEqual(result['status'], 'complete', result)
        self.assertEqual(self.host.verbs(), ['register', 'clone'])
        self.assertIn(['gh', 'repo', 'clone', f'{c.GITHUB_USER}/demo-tagging-app', str(self.home / 'dev/demo-tagging-app')],
                      self.host.calls)
        self.assertTrue(result['activation_pending'])

    def test_registered_empty_project_clones_without_sudo(self):
        self.host.remote['demo-intake'] = {'name': 'demo-intake', 'visibility': 'public', 'main': HEAD}
        self.host.sudo = False
        result = pc.execute('clone', 'demo-intake')
        self.assertEqual(result['status'], 'complete', result)
        self.assertEqual(self.host.verbs(), ['clone'])

    def test_missing_remote_and_failed_lookup_both_refuse(self):
        result = pc.execute('clone', 'nope')
        self.assertIn('does not exist', self.step(result, 'remote-exists')['detail'])
        self.host.fail['gh-view'] = (1, 'error connecting to api.github.com')
        result = pc.execute('clone', 'demo-tagging-app')
        self.assertIn('Cannot prove', self.step(result, 'remote-exists')['detail'])
        self.assert_nothing_changed()

    def test_github_spelling_must_match_exactly(self):
        self.host.remote['demo-tagging-app']['name'] = 'Demo-Tagging-App'
        result = pc.execute('clone', 'demo-tagging-app')
        self.assertIn('Demo-Tagging-App', self.step(result, 'remote-exists')['detail'])
        self.assert_nothing_changed()

    def test_nonempty_checkout_is_never_cloned_over(self):
        self.host.remote['demo-intake'] = {'name': 'demo-intake', 'visibility': 'public', 'main': HEAD}
        (self.home / 'dev/demo-intake/keep').write_text('work')
        result = pc.execute('clone', 'demo-intake')
        self.assertEqual(self.step(result, 'local')['status'], 'failed')
        self.assert_nothing_changed()

    def test_clone_failure_keeps_the_registration(self):
        self.host.fail['clone'] = (128, 'fatal: early EOF')
        result = pc.execute('clone', 'demo-tagging-app')
        self.assertEqual((result['status'], self.step(result, 'clone')['status']), ('failed', 'failed'))
        self.assertIn('demo-tagging-app', json.loads(self.config.read_text())['repos'])
        self.assertTrue((self.home / 'dev/demo-tagging-app').is_dir())
        self.assertNotIn('DELETE', self.host.verbs())

    def test_repeat_after_clone_is_refused(self):
        self.assertEqual(pc.execute('clone', 'demo-tagging-app')['status'], 'complete')
        again = pc.execute('clone', 'demo-tagging-app')
        self.assertEqual(self.step(again, 'local')['status'], 'failed')
        self.assertEqual(self.host.verbs(), ['register', 'clone'])

    def test_wiki_uses_git_clone_with_the_base_visibility(self):
        real = self.host.capture

        def wiki(args, timeout=20, stdin=None):
            if 'ls-remote' in args and '--heads' in args:
                self.host.calls.append(list(args))
                self.assertIn('GIT_TERMINAL_PROMPT=0', args)
                self.assertIs(stdin, subprocess.DEVNULL)
                return 0, HEAD + '\trefs/heads/master'
            return real(args, timeout, stdin=stdin)
        with patch.object(c, 'capture', side_effect=wiki):
            result = pc.execute('clone', 'demo-tagging-app.wiki')
        self.assertEqual((result['status'], result['visibility']), ('complete', 'private'), result)
        self.assertIn(['git', 'clone', '--quiet', f'https://github.com/{c.GITHUB_USER}/demo-tagging-app.wiki.git',
                       str(self.home / 'dev/demo-tagging-app.wiki')], self.host.calls)

    def test_legacy_clone_entry_delegates(self):
        with patch.object(pc, 'main', return_value=0) as delegated:
            self.assertEqual(projects.main(['clone', 'demo-tagging-app', 'apply']), 0)
            projects.main(['clone', 'demo-tagging-app', '--json'])
        self.assertEqual(delegated.call_args_list[0].args[0], ['clone', 'demo-tagging-app', 'apply'])
        self.assertEqual(delegated.call_args_list[1].args[0], ['clone', 'demo-tagging-app', '--json'])


class CloneAllTests(unittest.TestCase):
    """2.25.0: a fresh machine registers every project as an empty folder and cloned them one by one."""

    def run_all(self, states, applied=False, fail=(), half=()):
        seen = []

        def result(action, repo, visibility, initialize):
            seen.append((action, repo))
            steps = [{'id': 'clone', 'status': pc.FAIL, 'detail': 'gh refused'}] if repo in fail else \
                    [{'id': 'clone', 'status': pc.OK if applied else pc.PLAN, 'detail': ''}]
            return {'status': pc.FAILED if repo in fail else (pc.COMPLETE if applied else pc.PLANNED), 'steps': steps}
        with patch.object(c, 'config', return_value={'repos': list(states)}), \
             patch.object(projects, '_root_state', side_effect=lambda path: (states[path.name], None)), \
             patch.object(pc, 'cloned', side_effect=lambda path: path.name not in half), \
             patch.object(pc, 'plan', side_effect=result), patch.object(pc, 'execute', side_effect=result), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            code = pc.main(['clone', '--all', '--json'] + (['apply'] if applied else []))
        return code, seen, json.loads(out.getvalue())['projects']

    def test_only_empty_checkouts_are_cloned_and_dev_os_is_one_of_them(self):
        code, seen, rows = self.run_all({'os': 'empty', 'pod': 'nonempty', 'theme': 'absent'}, applied=True)
        self.assertEqual(code, 0)
        self.assertEqual(seen, [('clone', 'os'), ('clone', 'theme')])
        self.assertEqual({r['project']: r['status'] for r in rows},
                         {'os': pc.COMPLETE, 'pod': pc.SKIP, 'theme': pc.COMPLETE})

    def test_without_apply_it_only_plans_and_one_failure_does_not_stop_the_rest(self):
        code, seen, rows = self.run_all({'a': 'empty', 'b': 'empty', 'c': 'empty'}, fail=('b',))
        self.assertEqual(code, 2)
        self.assertEqual([r for _, r in seen], ['a', 'b', 'c'])
        self.assertEqual(rows[1]['detail'], 'clone: gh refused')

    def test_a_half_finished_clone_is_reported_never_cloned_over_or_skipped(self):
        code, seen, rows = self.run_all({'pod': 'nonempty', 'theme': 'empty'}, applied=True, half=('pod',))
        self.assertEqual(code, 2)
        self.assertEqual(seen, [('clone', 'theme')], 'nothing is written into the half-cloned folder')
        self.assertIn('not a finished clone', rows[0]['detail'])

    def test_ctrl_c_prints_what_was_done(self):
        def interrupted(action, repo, visibility, initialize):
            raise KeyboardInterrupt
        with patch.object(c, 'config', return_value={'repos': ['a', 'b']}), \
             patch.object(projects, '_root_state', side_effect=lambda path: ('empty', None)), \
             patch.object(pc, 'plan', side_effect=interrupted), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(pc.main(['clone', '--all', '--json']), 130)
        self.assertEqual(json.loads(out.getvalue())['projects'], [])

    def test_cloned_reads_files_only(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d) / 'repo'
            (root / '.git/objects').mkdir(parents=True)
            self.assertFalse(pc.cloned(root), 'no HEAD yet')
            (root / '.git/HEAD').write_text('ref: refs/heads/main\n')
            self.assertTrue(pc.cloned(root))

    def test_a_name_and_all_together_or_neither_are_refused(self):
        for argv, text in ((['clone', 'pod', '--all'], 'not both'), (['clone'], 'Name a PROJECT')):
            with patch.object(pc, 'plan', side_effect=AssertionError('ran')), self.assertRaisesRegex(ValueError, text):
                pc.main(argv)


class RemoteNameUsesOwnerRepoTests(unittest.TestCase):
    def test_remote_name_and_origin_match_follow_core_github_user(self):
        with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'):
            self.assertEqual(pc.remote_name('demo'), 'alex-dev/demo')
            self.assertTrue(pc.origin_matches('https://github.com/alex-dev/demo.git', 'demo'))
            self.assertTrue(pc.origin_matches('git@github.com:alex-dev/demo.git', 'demo'))
            self.assertFalse(pc.origin_matches('https://github.com/alex/demo.git', 'demo'))
            self.assertFalse(pc.origin_matches('https://github.com/Alex-Dev/demo.git', 'demo'))

    def test_remote_name_parity_when_linux_and_github_names_match(self):
        with patch.object(c, 'OWNER', 'j3w1'), patch.object(c, 'GITHUB_USER', 'j3w1'):
            self.assertEqual(pc.remote_name('demo'), 'j3w1/demo')


if __name__ == '__main__':
    unittest.main()
